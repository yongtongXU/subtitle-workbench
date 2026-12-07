#!/usr/bin/env python3
"""Generate a UTF-8 SRT beside a movie with Qwen3-ASR on a Jetson Orin."""

import argparse
from contextlib import closing
from dataclasses import dataclass, replace
import math
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
from types import SimpleNamespace
from unicodedata import east_asian_width
from uuid import uuid4

from orin_online_api import LANGUAGE_CODES, OnlineClient, OnlineProfile

SAMPLE_RATE = 16_000
CHUNK_SECONDS = 30
SUBTITLE_LIMIT = 4 * 1024 * 1024
ASR_MODEL = "Qwen/Qwen3-ASR-1.7B"
ALIGNER = "Qwen/Qwen3-ForcedAligner-0.6B"
ALIGNER_LANGUAGES = {
    **{code: language for language, code in LANGUAGE_CODES.items()},
    "jpn": "Japanese", "kor": "Korean", "cmn": "Chinese", "zho": "Chinese",
}


def audio_chunks(movie, track, *, online=False):
    sample_format, bytes_per_sample = ("s16le", 2) if online else ("f32le", 4)
    command = [
        "ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error", "-xerror",
        "-protocol_whitelist", "file,pipe",
        "-i", str(movie), "-map", f"0:a:{track}",
        "-af", "aresample=16000:async=1:first_pts=0", "-ac", "1",
        "-f", sample_format, "pipe:1",
    ]
    with subprocess.Popen(command, stdout=subprocess.PIPE) as process:
        try:
            while True:
                data = process.stdout.read(CHUNK_SECONDS * SAMPLE_RATE * bytes_per_sample)
                if not data:
                    break
                yield data
            if process.wait() != 0:
                raise RuntimeError("FFmpeg 读取音轨失败，请检查音轨编号和影片文件。")
        finally:
            if process.poll() is None:
                process.terminate()


def east_asian_character(character):
    return "\u3040" <= character <= "\u30ff" or "\u3400" <= character <= "\u9fff"


@dataclass
class TimedWord:
    text: str
    start: float
    end: float


def word_text(text):
    return "".join(character for character in text if character.isalnum())


def restore_punctuation(words, transcript):
    transcript = " ".join(transcript.split())
    offsets = [index for index, character in enumerate(transcript) if character.isalnum()]
    terms = [word_text(word.text) for word in words]
    spoken = "".join(terms)
    if not all(terms) or len(spoken) != len(offsets) or spoken.casefold() != word_text(transcript).casefold():
        for index, (left, right) in enumerate(zip(words, words[1:])):
            if not east_asian_character(left.text[-1]) and not east_asian_character(right.text[0]):
                words[index] = replace(left, text=left.text + " ")
        return words

    from_character = used = 0
    for index, term in enumerate(terms):
        used += len(term)
        to_character = offsets[used] if used < len(offsets) else len(transcript)
        words[index] = replace(words[index], text=transcript[from_character:to_character])
        from_character = to_character
    return words


def timed_words(items, transcript, offset, duration):
    words = []
    for item in items:
        word = " ".join(item.text.split())
        if not word or not math.isfinite(item.start_time) or not math.isfinite(item.end_time):
            continue
        word_start = max(0.0, item.start_time)
        if word_start >= duration:
            continue
        word_end = min(duration, max(word_start + 0.001, item.end_time))
        words.append(TimedWord(word, offset + word_start, offset + word_end))
    return restore_punctuation(words, transcript) if words else words


def chinese_word_boundaries(words):
    text = "".join(word.text for word in words)
    han = re.compile(r"[\u3400-\u9fff]+")
    if not han.search(text) or re.search(r"[\u3040-\u30ff]", text):
        yield from words
        return
    try:
        import jieba
        spans = [(start, end) for token, start, end in jieba.tokenize(text) if han.search(token)]
    except ImportError:
        # With no dictionary available, keep uninterrupted Han text together.
        spans = [match.span() for match in han.finditer(text)]

    blocked = {index for start, end in spans for index in range(start + 1, end)}
    subgroup = []
    position = 0
    for word in words:
        subgroup.append(word)
        position += len(word.text)
        if position not in blocked:
            yield TimedWord("".join(item.text for item in subgroup), subgroup[0].start, max(item.end for item in subgroup))
            subgroup.clear()
    if subgroup:
        yield TimedWord("".join(item.text for item in subgroup), subgroup[0].start, max(item.end for item in subgroup))


def display_width(text):
    return sum(2 if east_asian_width(character) in ("F", "W") else 1 for character in text)


def cue(words, next_start=math.inf):
    return words[0].start, min(max(word.end for word in words), next_start), "".join(word.text for word in words).strip()


def subtitle_cues(words):
    line = []
    width = 0
    for word in chinese_word_boundaries(words):
        word_width = display_width(word.text)
        if line and word.start > line[0].start:
            last = line[-1]
            ending = last.text.rstrip().rstrip('”’」』»\"\'')
            complete = ending.endswith(("。", "！", "？", "；", ".", "!", "?")) and last.end - line[0].start >= 0.6
            if complete or word.start - last.end >= 0.7:
                yield cue(line, word.start)
                line, width = [], 0
            elif word.end - line[0].start > 5 or width + word_width > 42:
                split = next((index + 1 for index in range(len(line) - 2, -1, -1)
                              if line[index].text.rstrip().endswith(("，", "、", "：", ",", ":"))
                              and line[index + 1].start - line[0].start >= 1), len(line))
                yield cue(line[:split], line[split].start if split < len(line) else word.start)
                line = line[split:]
                width = sum(display_width(item.text) for item in line)
        line.append(word)
        width += word_width
    if line:
        yield cue(line)


def srt_time(milliseconds):
    seconds, milliseconds = divmod(milliseconds, 1000)
    minutes, seconds = divmod(seconds, 60)
    hours, minutes = divmod(minutes, 60)
    return f"{hours:02}:{minutes:02}:{seconds:02},{milliseconds:03}"


def cuda_options():
    import torch

    if not torch.cuda.is_available():
        raise RuntimeError("当前 PyTorch 未识别 Orin GPU，请安装与 JetPack 匹配的 CUDA 版 PyTorch。")

    dtype = torch.bfloat16 if torch.cuda.is_bf16_supported() else torch.float16
    return {"dtype": dtype, "device_map": "cuda:0"}


def cuda_recognizer(args):
    from qwen_asr import Qwen3ASRModel

    device_options = cuda_options()
    model = Qwen3ASRModel.from_pretrained(
        args.model or ASR_MODEL, **device_options, max_inference_batch_size=1, max_new_tokens=512,
        forced_aligner=args.aligner or ALIGNER, forced_aligner_kwargs=device_options.copy(),
    )

    def recognize(audio):
        result, = model.transcribe(audio=(audio, SAMPLE_RATE), language=args.language, return_time_stamps=True)
        return result.text, result.time_stamps or ()

    return recognize


def mlx_recognizer(args):
    from mlx_qwen3_asr import Session
    from mlx_qwen3_asr.forced_aligner import ForcedAligner

    session = Session(model=args.model or ASR_MODEL)
    aligner = ForcedAligner(args.aligner or ALIGNER)

    def recognize(audio):
        result = session.transcribe(
            (audio, SAMPLE_RATE), language=args.language, return_timestamps=True, forced_aligner=aligner,
        )
        return result.text, (
            SimpleNamespace(text=item["text"], start_time=item["start"], end_time=item["end"])
            for item in result.segments or ()
        )

    return recognize


def local_aligner(backend, model_path):
    if backend == "mlx":
        from mlx_qwen3_asr.forced_aligner import ForcedAligner

        return ForcedAligner(model_path).align

    from qwen_asr import Qwen3ForcedAligner

    model = Qwen3ForcedAligner.from_pretrained(model_path, **cuda_options())

    def align(audio, text, language):
        result, = model.align(audio=(audio, SAMPLE_RATE), text=text, language=language)
        return result

    return align


def alignment_language(requested, detected, transcript):
    if requested:
        return requested
    for code in detected:
        language = ALIGNER_LANGUAGES.get(code.lower().strip().split("-", 1)[0])
        if language:
            return language
    if re.search(r"[\u3041-\u30ff\uff66-\uff9f]", transcript):
        return "Japanese"
    if re.search(r"[\u1100-\u11ff\u3131-\u318e\uac00-\ud7a3]", transcript):
        return "Korean"
    if re.search(r"[\u3400-\u9fff]", transcript):
        return "Chinese"
    return "English"


def online_recognizer(args):
    client = OnlineClient(OnlineProfile.from_worker_environment(args.model))
    if not client.profile.requires_local_alignment:
        def recognize(pcm):
            result = client.transcribe(pcm, SAMPLE_RATE, args.language)
            return result.text, result.timings

        return recognize, False

    import numpy as np

    align = local_aligner(args.alignment_backend, args.aligner or ALIGNER)

    def recognize_with_alignment(pcm):
        result = client.transcribe(pcm, SAMPLE_RATE, args.language)
        if not word_text(result.text):
            return "", ()
        language = alignment_language(args.language, result.languages, result.text)
        audio = np.frombuffer(pcm, dtype="<i2").astype(np.float32) / 32768.0
        return result.text, align(audio, result.text, language)

    return recognize_with_alignment, True


def transcribe(args, movie, output):
    online = args.backend == "api"
    aligning_online_text = False
    if online:
        recognize, aligning_online_text = online_recognizer(args)
    else:
        import numpy as np

        recognize = mlx_recognizer(args) if args.backend == "mlx" else cuda_recognizer(args)
    sample_width = 2 if online else 4
    samples_processed = 0
    words = []
    with closing(audio_chunks(movie, args.audio_track, online=online)) as chunks:
        for data in chunks:
            offset = samples_processed / SAMPLE_RATE
            samples = len(data) // sample_width
            duration = samples / SAMPLE_RATE
            if online:
                transcript, aligned = recognize(data)
            else:
                transcript, aligned = recognize(np.frombuffer(data, dtype="<f4").copy())
            new_words = timed_words(aligned, transcript, offset, duration)
            if aligning_online_text and transcript and not new_words:
                raise RuntimeError(f"从 {srt_time(round(offset * 1000))} 起的识别文本无法对齐到该段音轨。")
            if words and new_words and not words[-1].text[-1].isspace():
                if not east_asian_character(words[-1].text[-1]) and not east_asian_character(new_words[0].text[0]):
                    words[-1] = replace(words[-1], text=words[-1].text + " ")
            words.extend(new_words)
            samples_processed += samples
            print(f"已处理 {srt_time(round(samples_processed * 1000 / SAMPLE_RATE))}", file=sys.stderr)
    cue_count = 0
    for cue_count, (start, end, text) in enumerate(subtitle_cues(words), 1):
        start_ms = round(start * 1000)
        end_ms = max(start_ms + 1, round(end * 1000))
        output.write(f"{cue_count}\n{srt_time(start_ms)} --> {srt_time(end_ms)}\n{text}\n\n")
    return cue_count


def generate(args, movie, destination):
    previous = existing_subtitle(destination) if args.reprocess else None
    return save_subtitle(destination, lambda output: transcribe(args, movie, output), previous=previous)


def existing_subtitle(destination):
    if not os.path.lexists(destination):
        return None
    if not destination.is_file() or destination.is_symlink():
        raise ValueError("只能替换影片旁的普通字幕文件。")
    with destination.open("rb") as file:
        previous = file.read(SUBTITLE_LIMIT + 1)
    if len(previous) > SUBTITLE_LIMIT:
        raise ValueError("旧字幕超过 4 MB，无法安全备份并替换。")
    return previous


def check_subtitle_destination(destination, previous):
    if previous is None:
        if os.path.lexists(destination):
            raise FileExistsError(f"字幕已存在，保留原文件 {destination}")
        return
    if destination.is_file() and not destination.is_symlink():
        with destination.open("rb") as file:
            if file.read(len(previous) + 1) == previous:
                return
    raise FileExistsError("字幕在处理期间已被更改，请重新提交。")


def save_subtitle(destination, write_cues, *, previous=None):
    lock = destination.with_name(f".{destination.name}.lock")
    try:
        lock.touch(exist_ok=False)
    except FileExistsError:
        raise RuntimeError(f"此字幕正在生成。若确认上次任务已退出，可移除锁文件 {lock}") from None

    staged = None
    try:
        check_subtitle_destination(destination, previous)
        temporary = destination.with_name(f".orin-asr-{uuid4().hex}.tmp")
        with temporary.open("x", encoding="utf-8", newline="\n") as output:
            staged = temporary
            count = write_cues(output)
            if not count:
                raise RuntimeError("所选音轨没有生成带时间轴的字幕，检查音轨和语言。")
            output.flush()
            os.fsync(output.fileno())
        check_subtitle_destination(destination, previous)
        if previous is not None:
            kind = "zh" if destination.name.endswith(".zh.srt") else "asr"
            backup = destination.with_name(f".orin-{kind}-backup-{uuid4().hex}.srt")
            with backup.open("xb") as file:
                file.write(previous)
                file.flush()
                os.fsync(file.fileno())
            print(f"字幕备份 {backup.name}", flush=True)
            check_subtitle_destination(destination, previous)
        os.replace(staged, destination)
        print(f"已保存 {destination}（{count} 条）")
    finally:
        if staged is not None:
            staged.unlink(missing_ok=True)
        lock.unlink(missing_ok=True)


def main():
    parser = argparse.ArgumentParser(description="在 Orin 上为 NAS 影片生成同名外挂 SRT。")
    parser.add_argument("movie", type=Path, help="本机或已挂载 NAS 上的影片路径")
    parser.add_argument("--audio-track", type=int, default=0, help="从 0 开始的音轨编号，默认 0")
    parser.add_argument("--language", help="原声语言（例如 English 或 Japanese），默认自动识别")
    parser.add_argument("--backend", choices=("cuda", "mlx", "api"), default="cuda", help="Jetson CUDA、Apple Silicon MLX 或在线 API")
    parser.add_argument("--model", help="识别模型名称或本地路径")
    parser.add_argument("--aligner", help="对齐模型名称或本地路径")
    parser.add_argument("--alignment-backend", choices=("cuda", "mlx"), default="cuda",
                        help="在线识别需要本地时间对齐时使用的后端")
    parser.add_argument("--reprocess", action="store_true", help="重新识别，成功时备份并替换已有字幕")
    args = parser.parse_args()
    movie = args.movie.expanduser().absolute()
    if not movie.is_file() or movie.suffix.lower() == ".srt":
        parser.error(f"请指定可读取的影片文件 {movie}")
    if args.audio_track < 0:
        parser.error("音轨编号从 0 开始。")
    if args.backend == "api" and args.language and args.language not in LANGUAGE_CODES:
        parser.error("在线识别的原声语言不受支持。")
    if shutil.which("ffmpeg") is None:
        parser.error("找不到 FFmpeg，请先安装 ffmpeg。")

    try:
        generate(args, movie, movie.with_suffix(".srt"))
    except (ImportError, OSError, RuntimeError, ValueError) as error:
        parser.exit(1, f"字幕生成失败：{error}\n")
    except KeyboardInterrupt:
        parser.exit(130, "已取消生成。\n")


if __name__ == "__main__":
    main()
