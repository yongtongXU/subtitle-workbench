#!/usr/bin/env python3
"""Local web console for generating subtitles beside media files."""

import argparse
import base64
from collections import deque
from dataclasses import dataclass, field
from functools import partial
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import math
import os
from pathlib import Path, PurePosixPath
import re
import secrets
import shutil
import signal
import subprocess
import sys
from threading import Condition, Thread
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4


APP_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(APP_DIR.parent))
from generate_subtitles import ASR_MODEL
from online_api import OnlineProfile, OnlineSettings

SCRIPT = APP_DIR.parent / "generate_subtitles.py"
TRANSLATOR = APP_DIR.parent / "translate_subtitles.py"
VIDEO_TYPES = {".mkv", ".mp4", ".mov", ".m4v", ".avi", ".webm", ".wmv", ".ts", ".m2ts", ".mpg", ".mpeg", ".flv"}
LANGUAGES = {"", "Chinese", "Cantonese", "English", "Japanese", "Korean", "French", "German", "Italian", "Portuguese", "Russian", "Spanish"}
PROGRESS = re.compile(r"已处理 (\d+):(\d+):(\d+),(\d+)")
TRANSLATION_PROGRESS = re.compile(r"已翻译 (\d+)/(\d+)")
SUBTITLE_BACKUP = re.compile(r"字幕备份 (\.subtitle-(?:asr|zh)-backup-[a-f0-9]{32}\.srt)")
SUBTITLE_LIMIT = 4 * 1024 * 1024
STATIC = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/app.css": ("app.css", "text/css; charset=utf-8"),
    "/app.js": ("app.js", "text/javascript; charset=utf-8"),
}


class UserError(Exception):
    def __init__(self, message, status=400):
        super().__init__(message)
        self.status = status


class MediaLibrary:
    def __init__(self, root, require_mount=False):
        self.root = root
        self.require_mount = require_mount

    def path(self, name, *, video=False):
        if not self.root.is_dir() or (self.require_mount and not self.root.is_mount()):
            raise UserError("媒体目录不可用，请检查磁盘或 NAS 挂载。", 503)
        if not isinstance(name, str) or "\x00" in name:
            raise UserError("影片路径无效。")
        relative = PurePosixPath(name)
        if relative.is_absolute() or ".." in relative.parts:
            raise UserError("请从媒体目录内选择文件。", 404)
        try:
            path = (self.root / relative).resolve(strict=True)
            path.relative_to(self.root)
        except (OSError, ValueError, RuntimeError):
            raise UserError("找不到目录或影片。", 404) from None
        if video:
            if not path.is_file() or path.suffix.lower() not in VIDEO_TYPES:
                raise UserError("找不到支持的影片。", 404)
        elif not path.is_dir():
            raise UserError("找不到目录。", 404)
        return path

    def directory_entries(self, directory):
        folders, videos, subtitles, preview_stems = [], [], set(), set()
        with os.scandir(directory) as entries:
            for entry in entries:
                if entry.name.startswith("."):
                    continue
                path = Path(entry.path)
                relative = path.relative_to(self.root).as_posix()
                if entry.is_dir(follow_symlinks=False):
                    folders.append({"name": entry.name, "path": relative, "type": "directory"})
                elif entry.is_file(follow_symlinks=False):
                    if path.suffix.lower() in VIDEO_TYPES:
                        videos.append({"name": entry.name, "path": relative, "type": "video"})
                    elif path.suffix.lower() == ".srt":
                        if path.suffix == ".srt":
                            subtitles.add(entry.name)
                        stem = path.stem
                        preview_stems.add(stem)
                        preview_stems.update(stem[:index] for index, character in enumerate(stem) if character == ".")
        for item in videos:
            movie = Path(item["name"])
            item["has_srt"] = movie.with_suffix(".srt").name in subtitles
            item["has_preview"] = movie.stem in preview_stems
            item["has_zh"] = movie.with_suffix(".zh.srt").name in subtitles
        return folders, videos

    def folders(self, name):
        directory = self.path(name)
        with os.scandir(directory) as entries:
            folders = [entry.name for entry in entries if not entry.name.startswith(".") and entry.is_dir(follow_symlinks=False)]
        return {"parts": list(directory.relative_to(self.root).parts), "folders": sorted(folders, key=str.casefold)}

    def browse(self, name, recursive=False):
        directory = self.path(name)
        folders, videos = self.directory_entries(directory)
        skipped = 0
        if recursive:
            pending = folders[:]
            folders = []
            while pending:
                folder = pending.pop()
                try:
                    # Recheck containment each time before opening a NAS directory.
                    more_folders, more_videos = self.directory_entries(self.path(folder["path"]))
                except (OSError, UserError):
                    skipped += 1
                    continue
                pending.extend(more_folders)
                videos.extend(more_videos)
        relative = directory.relative_to(self.root)
        return {
            "parts": list(relative.parts),
            "skipped_dirs": skipped,
            "entries": sorted(folders, key=lambda item: item["name"].casefold())
            + sorted(videos, key=lambda item: item["path"].casefold()),
        }

    def inspect(self, name):
        path = self.path(name, video=True)
        return path, probe(path)

    def subtitle_file(self, movie, selected=None):
        exact = movie.with_suffix(".srt").name
        choices = []
        with os.scandir(movie.parent) as entries:
            for entry in entries:
                candidate = Path(entry.name)
                if candidate.suffix.lower() != ".srt" or not entry.is_file(follow_symlinks=False):
                    continue
                if candidate.stem == movie.stem or candidate.stem.startswith(movie.stem + "."):
                    choices.append(entry.name)
        if not choices:
            raise UserError("这部影片的目录里没有匹配的 SRT 字幕。", 404)
        choices.sort(key=lambda filename: (filename != exact, filename.casefold()))
        selected = selected or choices[0]
        if selected not in choices:
            raise UserError("找不到所选字幕。", 404)
        subtitle = movie.with_name(selected)
        if subtitle.is_symlink():
            raise UserError("找不到所选字幕。", 404)
        return subtitle, choices

    def subtitle(self, name, selected):
        movie = self.path(name, video=True)
        subtitle, choices = self.subtitle_file(movie, selected)
        with subtitle.open("rb") as file:
            data = file.read(SUBTITLE_LIMIT + 1)
        if len(data) > SUBTITLE_LIMIT:
            raise UserError("这份字幕超过 4 MB，无法在网页预览。", 413)
        try:
            content = data.decode("utf-16" if data.startswith((b"\xff\xfe", b"\xfe\xff")) else "utf-8-sig")
        except UnicodeError:
            try:
                content = data.decode("gb18030")
            except UnicodeError:
                raise UserError("无法识别字幕的文字编码。", 422) from None
        chinese = movie.with_suffix(".zh.srt")
        return {"name": subtitle.name, "options": choices, "content": content,
                "has_zh": os.path.lexists(chinese), "is_zh": subtitle == chinese}


def probe(path):
    command = [
        "ffprobe", "-v", "error", "-protocol_whitelist", "file,pipe", "-select_streams", "a",
        "-show_entries", "format=duration:stream=codec_name,channels:stream_tags=language,title:stream_disposition=default",
        "-of", "json", str(path),
    ]
    try:
        result = subprocess.run(command, capture_output=True, text=True, check=True, timeout=20)
        data = json.loads(result.stdout)
    except subprocess.TimeoutExpired:
        raise UserError("读取音轨超时。请检查 NAS 连接后重试。", 504) from None
    except (OSError, ValueError, subprocess.CalledProcessError):
        raise UserError("无法读取影片音轨。请检查文件和 NAS 共享权限。", 422) from None

    tracks = []
    for index, stream in enumerate(data.get("streams", [])):
        tags = stream.get("tags", {})
        tracks.append({
            "index": index,
            "codec": stream.get("codec_name", ""),
            "channels": stream.get("channels"),
            "language": tags.get("language", ""),
            "title": tags.get("title", ""),
            "default": bool(stream.get("disposition", {}).get("default")),
        })
    if not tracks:
        raise UserError("影片没有可识别的音轨。", 422)
    try:
        duration = float(data.get("format", {}).get("duration", 0))
    except (TypeError, ValueError):
        duration = 0
    return {
        "name": path.name,
        "duration": duration if math.isfinite(duration) and duration > 0 else None,
        "tracks": tracks,
        "subtitle": path.with_suffix(".srt").name,
        "has_srt": os.path.lexists(path.with_suffix(".srt")),
    }


@dataclass(frozen=True)
class Model:
    label: str
    backend: str
    identifier: str
    profile: OnlineProfile = field(default=None, repr=False)


def local_models(backend, default, options):
    choices = {}
    default_label = None
    for option in options:
        label, _, identifier = (part.strip() for part in option.partition("="))
        if not label or not identifier or label in choices:
            raise ValueError("本地模型选项需使用不重复的“显示名称=模型 ID 或目录”。")
        choices[label] = Model(label, backend, identifier)
        if identifier == default and default_label is None:
            default_label = label
    if not backend:
        if choices:
            raise ValueError("添加本地翻译模型时，请配置 --translation-backend。")
        return {}
    if default_label is None:
        name = Path(default).name or default
        default_label = f"默认 · {name}" if name in choices else name
        choices[default_label] = Model(default_label, backend, default)
    return {default_label: choices[default_label], **choices}


@dataclass
class Job:
    path: str
    subtitle: str
    library: str
    output_keys: tuple
    track: int = None
    language: str = ""
    translation_subtitle: str = ""
    translate_only: bool = False
    repair_translation: bool = False
    reprocess: bool = False
    original_ready: bool = False
    translation_ready: bool = False
    backups: list = field(default_factory=list)
    translated: int = 0
    total_cues: int = 0
    id: str = field(default_factory=lambda: uuid4().hex)
    status: str = "queued"
    duration: float = None
    processed: float = 0
    message: str = "等待识别。"
    recognition: Model = field(default=None, repr=False)
    translation: Model = field(default=None, repr=False)

    def snapshot(self):
        data = {key: value for key, value in vars(self).items()
                if key not in ("output_keys", "recognition", "translation")}
        for stage, model in (("recognition", self.recognition), ("translation", self.translation)):
            data[f"{stage}_engine"] = "api" if model and model.profile else "local"
            data[f"{stage}_model"] = model.label if model else ""
        data["backups"] = self.backups[:]
        return data


class Jobs:
    def __init__(self, libraries, models, aligner, alignment_backend):
        self.libraries = libraries
        self.models = models
        self.aligner = aligner
        self.alignment_backend = alignment_backend
        self.condition = Condition()
        self.pending = deque()
        self.history = deque(maxlen=30)
        self.active = None
        self.process = None
        self.closed = False
        self.thread = Thread(target=self.run, daemon=True)
        self.thread.start()

    def list(self):
        with self.condition:
            active = [self.active] if self.active else []
            return [job.snapshot() for job in (*active, *self.pending, *self.history)]

    def enqueue(self, candidates):
        with self.condition:
            if self.closed:
                raise UserError("字幕服务正在关闭。", 503)
            occupied = {key for job in self.pending for key in job.output_keys}
            if self.active:
                occupied.update(self.active.output_keys)
            accepted = []
            for job in candidates:
                if occupied.intersection(job.output_keys):
                    continue
                occupied.update(job.output_keys)
                self.pending.append(job)
                accepted.append(job.snapshot())
            self.condition.notify()
            return accepted

    def run(self):
        while True:
            with self.condition:
                self.condition.wait_for(lambda: self.closed or self.pending)
                if self.closed:
                    return
                job = self.pending.popleft()
                self.active = job
                job.status = "preparing"
                job.message = "正在读取日文字幕。" if job.translate_only else "正在读取音轨。"
            try:
                status, message = self.execute(job)
            except (UserError, OSError, ValueError) as error:
                status, message = "failed", str(error)
            with self.condition:
                if job.status == "cancelling" and status not in ("done", "cancelled"):
                    status, message = "cancelled", "任务已停止。"
                job.status, job.message = status, message
                self.history.appendleft(job)
                self.active = self.process = None

    def execute(self, job):
        library = self.libraries[job.library]
        movie = library.path(job.path, video=True)
        if not job.translate_only:
            status, message = self.recognize(job, movie)
            if status != "done" and not (status == "skipped" and job.translation_subtitle):
                return status, message
        with self.condition:
            job.original_ready = True
            if job.status == "cancelling":
                return "cancelled", "任务已停止。原字幕已保存。"
        if not job.translation_subtitle:
            return "done", "字幕已保存到影片所在目录。"

        destination = movie.with_name(job.translation_subtitle)
        if not (job.repair_translation or job.reprocess) and os.path.lexists(destination):
            with self.condition:
                job.translation_ready = True
            return "done", "中文字幕已存在。"
        try:
            source, _ = library.subtitle_file(movie, job.subtitle)
            model = job.translation
            command = [sys.executable, "-u", str(TRANSLATOR), str(source), str(destination),
                       "--backend", model.backend, "--model", model.identifier]
            if job.repair_translation:
                command.append("--repair")
            elif job.reprocess:
                command.append("--replace")
            message = "正在调用在线翻译 API。" if model.profile else "正在准备本地翻译模型。"
            status, message = self.run_stage(job, command, "translating", message, profile=model.profile)
        except (UserError, OSError, ValueError) as error:
            status, message = "failed", str(error)
        if status == "done":
            with self.condition:
                job.translation_ready = True
            return "done", "简体中文字幕已保存到影片所在目录。"
        if job.reprocess and os.path.lexists(destination):
            return status, f"新版识别字幕已保存，已有中文字幕仍保留。{message}"
        return status, f"原字幕已保存。{message}"

    def recognize(self, job, movie):
        if not job.reprocess and os.path.lexists(movie.with_suffix(".srt")):
            return "skipped", "同名 SRT 已存在。"
        details = probe(movie)
        track = job.track
        if track is None:
            track = next((item["index"] for item in details["tracks"] if item["default"]), 0)
        if not 0 <= track < len(details["tracks"]):
            raise UserError("所选音轨不存在。")
        model = job.recognition
        command = [
            sys.executable, "-u", str(SCRIPT), str(movie), "--audio-track", str(track),
            "--backend", model.backend, "--model", model.identifier,
        ]
        aligns_locally = model.profile is not None and model.profile.requires_local_alignment
        if self.aligner and (not model.profile or aligns_locally):
            command.extend(("--aligner", self.aligner))
        if aligns_locally:
            command.extend(("--alignment-backend", self.alignment_backend))
        if job.language:
            command.extend(("--language", job.language))
        if job.reprocess:
            command.append("--reprocess")
        with self.condition:
            job.track = track
            job.duration = details["duration"]
        if aligns_locally:
            message = "正在调用在线识别 API，并在本机对齐字幕。"
        else:
            message = "正在分段发送音轨到在线识别 API。" if model.profile else "正在准备识别模型，首次运行会下载模型。"
        return self.run_stage(job, command, "running", message, profile=model.profile)

    def run_stage(self, job, command, phase, message, *, profile=None):
        with self.condition:
            if job.status == "cancelling":
                return "cancelled", "任务已停止。"
            self.process = subprocess.Popen(
                command, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                encoding="utf-8", errors="replace",
                env=profile.worker_environment() if profile else None,
            )
            process = self.process
            job.status = phase
            job.message = message
        try:
            return self.watch(job, process)
        finally:
            with self.condition:
                self.process = None

    def watch(self, job, process):
        logs = deque(maxlen=5)
        with process.stdout:
            for raw in process.stdout:
                line = raw.strip()
                match = PROGRESS.fullmatch(line)
                translation = TRANSLATION_PROGRESS.fullmatch(line)
                backup = SUBTITLE_BACKUP.fullmatch(line)
                if match:
                    hours, minutes, seconds, millis = map(int, match.groups())
                    with self.condition:
                        job.processed = hours * 3600 + minutes * 60 + seconds + millis / 1000
                        if job.status == "running":
                            job.message = "正在识别并对齐字幕时间轴。"
                elif translation:
                    with self.condition:
                        job.translated, job.total_cues = map(int, translation.groups())
                        if job.status == "translating":
                            job.message = "正在逐条翻译成简体中文。"
                elif backup:
                    with self.condition:
                        job.backups.append(backup[1])
                elif line:
                    logs.append(line[-360:])
                    print(line, file=sys.stderr)
        code = process.wait()
        if code == 0:
            return "done", "字幕已保存到影片所在目录。"
        if job.status == "cancelling" and code in (130, -signal.SIGINT):
            return "cancelled", "任务已停止。"
        return "failed", "\n".join(logs) or f"识别进程退出（{code}）。"

    def cancel(self, job_id):
        with self.condition:
            if self.active and self.active.id == job_id:
                self.cancel_active()
                return
            waiting = next((job for job in self.pending if job.id == job_id), None)
            if waiting is None:
                raise UserError("此任务已结束。", 409)
            self.pending.remove(waiting)

    def cancel_active(self):
        if self.active and self.active.status != "cancelling":
            self.active.status = "cancelling"
            self.active.message = "正在停止任务并清理临时文件。"
            if self.process:
                self.process.send_signal(signal.SIGINT)

    def close(self):
        with self.condition:
            self.closed = True
            self.cancel_active()
            self.condition.notify()
        self.thread.join()


class Handler(BaseHTTPRequestHandler):
    def __init__(self, *args, libraries, jobs, auth, online, **kwargs):
        self.libraries = libraries
        self.jobs = jobs
        self.auth = auth
        self.online = online
        super().__init__(*args, **kwargs)

    def reply(self, status, content_type, content, headers=()):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", len(content))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Security-Policy", "default-src 'self'; object-src 'none'; base-uri 'none'; frame-ancestors 'none'")
        for name, value in headers:
            self.send_header(name, value)
        self.end_headers()
        self.wfile.write(content)

    def json_reply(self, status, data):
        self.reply(status, "application/json; charset=utf-8", json.dumps(data).encode())

    def authorized(self):
        if self.auth is None or secrets.compare_digest(self.headers.get("Authorization", "").encode(), self.auth):
            return True
        self.reply(401, "text/plain; charset=utf-8", "请输入字幕工作台的账号和密码。".encode(),
                   (("WWW-Authenticate", 'Basic realm="Subtitle Workbench", charset="UTF-8"'),))
        return False

    def payload(self):
        if self.headers.get_content_type() != "application/json":
            raise UserError("请求需要使用 JSON。", 415)
        origin = self.headers.get("Origin")
        if origin and origin != f"http://{self.headers.get('Host', '')}":
            raise UserError("请从当前网页提交任务。", 403)
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if not 0 < length <= 4 * 1024 * 1024:
                raise ValueError
            data = json.loads(self.rfile.read(length))
            if not isinstance(data, dict):
                raise ValueError
        except (ValueError, UnicodeError):
            raise UserError("请求内容无效。") from None
        return data

    def submit(self, data, *, bulk):
        entries = data.get("items") if bulk else [data]
        language = data.get("language", "")
        translate = data.get("translate", False)
        if not isinstance(entries, list) or not entries or not isinstance(language, str) or language not in LANGUAGES:
            raise UserError("请选择影片和有效的原声语言。")
        if not isinstance(translate, bool):
            raise UserError("翻译选项无效。")
        profiles = self.online.snapshot()
        recognition = self.select_model(data, "recognition", profiles)
        translation = None
        if translate:
            translation = self.select_model(data, "translation", profiles)
            if language not in ("", "Japanese"):
                raise UserError("请将原声语言设为日语，再启用中文字幕翻译。")
            language = "Japanese"
        candidates = []
        counts = {"added": 0, "existing": 0, "duplicate": 0, "unavailable": 0}
        for item in entries:
            if not isinstance(item, dict):
                raise UserError("影片参数无效。")
            track = item.get("track")
            library_id = item.get("library", "0")
            reprocess = item.get("reprocess", False)
            if track is not None and (type(track) is not int or track < 0):
                raise UserError("请选择有效的音轨。")
            if not isinstance(reprocess, bool):
                raise UserError("重新识别选项无效。")
            try:
                library = self.media_library(library_id)
                movie = library.path(item.get("path"), video=True)
            except UserError as error:
                if error.status != 404 or not bulk:
                    raise
                counts["unavailable"] += 1
                continue
            subtitle = movie.with_suffix(".srt")
            if not reprocess and os.path.lexists(subtitle):
                counts["existing"] += 1
                continue
            if not bulk and track is not None and track >= len(probe(movie)["tracks"]):
                raise UserError("所选音轨不存在。")
            relative = movie.relative_to(library.root).as_posix()
            translated = movie.with_suffix(".zh.srt")
            outputs = (str(subtitle), str(translated)) if translate else (str(subtitle),)
            candidates.append(Job(relative, subtitle.name, library_id, outputs, track, language,
                                  translation_subtitle=translated.name if translate else "",
                                  recognition=recognition, translation=translation, reprocess=reprocess))

        accepted = self.jobs.enqueue(candidates)
        counts["added"] = len(accepted)
        counts["duplicate"] = len(candidates) - len(accepted)
        if bulk:
            self.json_reply(202, counts)
            return
        if not accepted:
            detail = "同名字幕已存在。" if counts["existing"] else "该影片已在识别队列中。"
            raise UserError(detail, 409)
        self.json_reply(202, accepted[0])

    def select_model(self, data, stage, profiles):
        engine = data.get(f"{stage}_engine", "local")
        label = "识别" if stage == "recognition" else "翻译"
        if engine == "api":
            profile = profiles[stage]
            if not profile:
                raise UserError(f"请先在 API 设置中配置在线{label}。", 409)
            return Model(profile.model, "api", profile.model, profile)
        if engine != "local":
            raise UserError("请选择有效的处理方式。")
        choices = self.jobs.models[stage]
        if not choices:
            raise UserError(f"本机尚未配置{label}模型。", 503)
        selected = data.get(f"{stage}_model", "")
        if selected == "":
            return next(iter(choices.values()))
        if not isinstance(selected, str) or selected not in choices:
            raise UserError(f"请选择工作台中可用的本地{label}模型。")
        return choices[selected]

    def capabilities(self):
        profiles = self.online.snapshot()
        return {"translation": bool(self.jobs.models["translation"]),
                "online_recognition": profiles["recognition"] is not None,
                "online_translation": profiles["translation"] is not None,
                "local_models": {stage: list(models) for stage, models in self.jobs.models.items()},
                "online_models": {stage: profile.model if profile else "" for stage, profile in profiles.items()}}

    def can_edit_api_settings(self):
        host = urlsplit("//" + self.headers.get("Host", "")).hostname
        return self.client_address[0] in ("127.0.0.1", "::1") and host in ("127.0.0.1", "::1", "localhost")

    def submit_translation(self, data):
        translation = self.select_model(data, "translation", self.online.snapshot())
        library_id = data.get("library", "0")
        library = self.media_library(library_id)
        movie = library.path(data.get("path"), video=True)
        selected = data.get("subtitle")
        if not isinstance(selected, str) or not selected:
            raise UserError("请选择要翻译的日文 SRT。")
        source, _ = library.subtitle_file(movie, selected)
        destination = movie.with_suffix(".zh.srt")
        repair = data.get("repair", False)
        if not isinstance(repair, bool):
            raise UserError("补译选项无效。")
        if source == destination:
            raise UserError("请选择对应的日文原字幕。")
        if repair and (destination.is_symlink() or not destination.is_file()):
            raise UserError("找不到可补译的同名简体中文字幕。", 409)
        if not repair and os.path.lexists(destination):
            raise UserError("同名简体中文字幕已存在。", 409)
        job = Job(movie.relative_to(library.root).as_posix(), source.name, library_id, (str(destination),),
                  language="Japanese", translation_subtitle=destination.name,
                  translate_only=True, repair_translation=repair, original_ready=True,
                  message="等待补译。" if repair else "等待翻译。", translation=translation)
        accepted = self.jobs.enqueue([job])
        if not accepted:
            raise UserError("这份中文字幕已在队列中。", 409)
        self.json_reply(202, accepted[0])

    def media_library(self, library_id):
        if not isinstance(library_id, str) or library_id not in self.libraries:
            raise UserError("找不到该媒体来源。", 404)
        return self.libraries[library_id]

    def do_GET(self):
        self.handle_request()

    def do_POST(self):
        self.handle_request()

    def handle_request(self):
        host = self.headers.get("Host", "").split(":", 1)[0].lower()
        if self.server.server_address[0] == "127.0.0.1" and host not in ("127.0.0.1", "localhost"):
            self.json_reply(403, {"error": "请通过本机地址访问。"})
            return
        if not self.authorized():
            return
        try:
            url = urlsplit(self.path)
            path = url.path
            params = parse_qs(url.query)
            name = params.get("path", [""])[0]
            library_id = params.get("library", ["0"])[0]
            if self.command == "GET":
                if path in STATIC:
                    filename, mime = STATIC[path]
                    self.reply(200, mime, (APP_DIR / "static" / filename).read_bytes())
                    return
                if path == "/api/browse":
                    recursive = params.get("recursive") == ["1"]
                    self.json_reply(200, self.media_library(library_id).browse(name, recursive))
                    return
                if path == "/api/libraries":
                    self.json_reply(200, [
                        {"id": key, "name": str(library.root)} for key, library in self.libraries.items()
                    ])
                    return
                if path == "/api/folders":
                    self.json_reply(200, self.media_library(library_id).folders(name))
                    return
                if path == "/api/subtitle":
                    filename = params.get("file", [""])[0]
                    self.json_reply(200, self.media_library(library_id).subtitle(name, filename))
                    return
                if path == "/api/media":
                    _, details = self.media_library(library_id).inspect(name)
                    self.json_reply(200, details)
                    return
                if path == "/api/jobs":
                    self.json_reply(200, self.jobs.list())
                    return
                if path == "/api/capabilities":
                    self.json_reply(200, self.capabilities())
                    return
                if path == "/api/online-settings":
                    editable = self.can_edit_api_settings()
                    self.json_reply(200, {"editable": editable, "profiles": self.online.public() if editable else {}})
                    return
            if self.command == "POST" and path == "/api/online-settings":
                if not self.can_edit_api_settings():
                    raise UserError("请通过本机地址或 SSH 隧道修改 API 设置。", 403)
                try:
                    self.online.save(self.payload())
                except ValueError as error:
                    raise UserError(str(error)) from None
                self.json_reply(200, self.capabilities())
                return
            if self.command == "POST" and path in ("/api/jobs", "/api/batch"):
                self.submit(self.payload(), bulk=path == "/api/batch")
                return
            if self.command == "POST" and path == "/api/cancel":
                self.jobs.cancel(self.payload().get("id"))
                self.json_reply(200, {"ok": True})
                return
            if self.command == "POST" and path == "/api/translate":
                self.submit_translation(self.payload())
                return
            raise UserError("找不到页面或接口。", 404)
        except UserError as error:
            self.json_reply(error.status, {"error": str(error)})
        except (BrokenPipeError, ConnectionResetError):
            pass
        except (OSError, ValueError) as error:
            print(error, file=sys.stderr)
            self.json_reply(500, {"error": "服务无法读取目录或文件，请检查工作台日志。"})

    def log_request(self, code="-", size="-"):
        if str(code).startswith("5"):
            super().log_request(code, size)


def main():
    parser = argparse.ArgumentParser(description="启动本地字幕工作台。")
    parser.add_argument("--media-root", type=Path, required=True, help="本地影片目录或 NAS 挂载目录")
    parser.add_argument("--browse-root", type=Path, action="append", default=[], help="可在网页中选择的其他媒体根目录，可重复指定")
    parser.add_argument("--require-mount", action="store_true", help="要求媒体根目录本身是挂载点")
    parser.add_argument("--listen", default="127.0.0.1", help="监听地址，默认仅本机访问")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--password-file", type=Path, help="局域网访问所用的密码文件")
    parser.add_argument("--username", default="orin", help="网页登录用户名")
    parser.add_argument("--backend", choices=("cuda", "mlx"), default="cuda", help="CUDA 或 Apple Silicon MLX")
    parser.add_argument("--model")
    parser.add_argument("--aligner")
    parser.add_argument("--local-recognition-model", action="append", default=[], metavar="名称=模型",
                        help="添加可选的本地识别模型，可重复指定")
    parser.add_argument("--translation-backend", choices=("mlx", "ollama"), help="可选的本地字幕翻译后端")
    parser.add_argument("--translation-model", help="MLX 本地模型目录或 Ollama 模型名称")
    parser.add_argument("--local-translation-model", action="append", default=[], metavar="名称=模型",
                        help="添加可选的本地翻译模型，可重复指定")
    parser.add_argument("--api-config", type=Path, default=APP_DIR / ".online-api.json",
                        help="在线 API 设置文件的位置")
    args = parser.parse_args()
    if not SCRIPT.is_file() or not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        parser.error("请保留部署包目录结构，并安装 FFmpeg。")
    if not TRANSLATOR.is_file():
        parser.error("部署包内缺少字幕翻译脚本。")
    if args.translation_backend == "mlx" and not args.translation_model:
        parser.error("MLX 翻译需要 --translation-model 指向已下载的本地模型目录。")
    if args.listen not in ("127.0.0.1", "localhost") and args.password_file is None:
        parser.error("局域网监听需要 --password-file。也可用默认地址配合 SSH 隧道。")
    auth = None
    if args.password_file is not None:
        if not args.username.strip() or ":" in args.username:
            parser.error("用户名必须有内容且不能包含冒号。")
        try:
            password = args.password_file.expanduser().read_text(encoding="utf-8").strip()
        except (OSError, UnicodeError) as error:
            parser.error(f"无法读取密码文件（{error}）。")
        if not password:
            parser.error("密码文件为空。")
        auth = b"Basic " + base64.b64encode(f"{args.username}:{password}".encode())

    roots = list(dict.fromkeys(path.expanduser().resolve() for path in (args.media_root, *args.browse_root)))
    libraries = {
        str(index): MediaLibrary(root, args.require_mount if index == 0 else False)
        for index, root in enumerate(roots)
    }
    recognition_options = args.local_recognition_model
    if not args.model and not recognition_options:
        recognition_options = [f"Qwen3-ASR-1.7B={ASR_MODEL}", "Qwen3-ASR-0.6B=Qwen/Qwen3-ASR-0.6B"]
    try:
        models = {
            "recognition": local_models(args.backend, args.model or ASR_MODEL, recognition_options),
            "translation": local_models(args.translation_backend, args.translation_model or "qwen3:8b",
                                        args.local_translation_model),
        }
    except ValueError as error:
        parser.error(str(error))
    try:
        online = OnlineSettings(args.api_config.expanduser())
    except (OSError, ValueError):
        parser.error("无法读取在线 API 设置，请检查设置文件和访问权限。")
    jobs = Jobs(libraries, models, args.aligner, args.backend)
    handler = partial(Handler, libraries=libraries, jobs=jobs, auth=auth, online=online)

    def stop(signum, frame):
        raise KeyboardInterrupt

    signal.signal(signal.SIGTERM, stop)
    with ThreadingHTTPServer((args.listen, args.port), handler) as server:
        print(f"字幕工作台 http://{args.listen}:{server.server_port}", flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
        finally:
            jobs.close()


if __name__ == "__main__":
    main()
