"""OpenAI-compatible requests for the subtitle workers and web settings."""

from dataclasses import asdict, dataclass, field
import io
import json
import math
import os
from tempfile import NamedTemporaryFile
from threading import Lock
from types import SimpleNamespace
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener
from uuid import uuid4
import wave


PROFILES = ("recognition", "translation")
GPT_TRANSCRIBE = "gpt-transcribe"
LANGUAGE_CODES = {
    "Chinese": "zh", "Cantonese": "yue", "English": "en", "Japanese": "ja", "Korean": "ko",
    "French": "fr", "German": "de", "Italian": "it", "Portuguese": "pt", "Russian": "ru", "Spanish": "es",
}


@dataclass(frozen=True)
class OnlineProfile:
    base_url: str
    model: str
    api_key: str = field(default="", repr=False)

    @property
    def requires_local_alignment(self):
        return self.model == GPT_TRANSCRIBE

    @classmethod
    def parse(cls, data, previous=None):
        if not isinstance(data, dict):
            raise ValueError("API 设置格式无效。")
        values = [data.get(key, "") for key in ("base_url", "model", "api_key")]
        if any(not isinstance(value, str) or len(value) > 1024 or (value and not value.isprintable()) for value in values):
            raise ValueError("API 设置包含无效字符或超出长度限制。")
        base_url, model, api_key = (value.strip() for value in values)
        if not base_url and not model and not api_key:
            return None
        base_url = base_url.rstrip("/")
        try:
            url = urlsplit(base_url)
            port = url.port
        except ValueError:
            raise ValueError("请输入有效的 API Base URL。") from None
        loopback = url.hostname in ("127.0.0.1", "localhost", "::1")
        valid_scheme = url.scheme == "https" or (url.scheme == "http" and loopback)
        if (not valid_scheme or not url.hostname or url.username is not None or url.password is not None
                or "?" in base_url or "#" in base_url or any(char.isspace() for char in base_url)
                or "\\" in base_url or port == 0):
            raise ValueError("Base URL 必须是 HTTPS 地址。本机回环 API 也可使用 HTTP。")
        if url.path.endswith(("/audio/transcriptions", "/chat/completions")) or not model:
            raise ValueError("请填写 Base URL 和模型 ID。Base URL 不需要包含具体接口路径。")
        if not api_key and previous and previous.base_url == base_url:
            api_key = previous.api_key
        if any(not 33 <= ord(char) <= 126 for char in api_key):
            raise ValueError("API Key 的格式无效。")
        return cls(base_url, model, api_key)

    def worker_environment(self):
        return {**os.environ, "SUBTITLE_API_BASE_URL": self.base_url, "SUBTITLE_API_KEY": self.api_key}

    @classmethod
    def from_worker_environment(cls, model):
        profile = cls.parse({
            "base_url": os.environ.get("SUBTITLE_API_BASE_URL", os.environ.get("ORIN_ONLINE_BASE_URL", "")),
            "model": model or "",
            "api_key": os.environ.get("SUBTITLE_API_KEY", os.environ.get("ORIN_ONLINE_API_KEY", "")),
        })
        if profile is None:
            raise ValueError("请先配置在线 API。")
        return profile


class OnlineSettings:
    def __init__(self, path):
        self.path = path
        self.lock = Lock()
        try:
            with path.open("rb") as file:
                limit = 32 * 1024
                raw = file.read(limit + 1)
                if len(raw) > limit:
                    raise ValueError("API 设置文件过大。")
                data = json.loads(raw)
        except FileNotFoundError:
            data = {}
        self.profiles = self.parse(data)

    def parse(self, data, previous=None):
        if not isinstance(data, dict):
            raise ValueError("API 设置格式无效。")
        return {name: OnlineProfile.parse(data.get(name, {}), (previous or {}).get(name)) for name in PROFILES}

    def snapshot(self):
        with self.lock:
            return self.profiles.copy()

    def save(self, data):
        with self.lock:
            profiles = self.parse(data, self.profiles)
            saved = {name: asdict(profile) for name, profile in profiles.items() if profile}
            with NamedTemporaryFile(mode="w", encoding="utf-8", dir=self.path.parent, delete=False) as file:
                staged = self.path.parent / os.path.basename(file.name)
                try:
                    json.dump(saved, file, ensure_ascii=False)
                    file.flush()
                    os.fsync(file.fileno())
                    staged.replace(self.path)
                finally:
                    staged.unlink(missing_ok=True)
            self.profiles = profiles

    def public(self):
        return {
            name: {"base_url": profile.base_url, "model": profile.model, "has_key": bool(profile.api_key)} if profile else {}
            for name, profile in self.snapshot().items()
        }


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


@dataclass(frozen=True)
class OnlineTranscript:
    text: str
    timings: tuple = ()
    languages: tuple = ()


class OnlineClient:
    def __init__(self, profile):
        self.profile = profile
        self.opener = build_opener(NoRedirect())

    def post(self, endpoint, payload, content_type="application/json"):
        headers = {"Content-Type": content_type, "Accept": "application/json"}
        if self.profile.api_key:
            headers["Authorization"] = "Bearer " + self.profile.api_key
        request = Request(self.profile.base_url + endpoint, data=payload, headers=headers, method="POST")
        try:
            with self.opener.open(request, timeout=120) as response:
                limit = 4 * 1024 * 1024
                raw = response.read(limit + 1)
                if len(raw) > limit:
                    raise RuntimeError("在线 API 返回的数据过大。")
                result = json.loads(raw)
        except HTTPError as error:
            messages = {
                400: "请检查模型 ID 和接口支持的格式。",
                401: "请检查 API Key。",
                403: "请检查 API Key 和服务权限。",
                404: "请检查 Base URL 和模型 ID。",
                429: "已达到服务的频率或额度限制。",
            }
            hint = messages.get(error.code, "请检查服务状态。")
            raise RuntimeError(f"在线 API 请求失败（HTTP {error.code}）。{hint}") from None
        except (TimeoutError, URLError, OSError):
            raise RuntimeError("无法连接在线 API，或请求超时。") from None
        except ValueError:
            raise RuntimeError("在线 API 未返回有效的 JSON。") from None
        if not isinstance(result, dict) or "error" in result:
            raise RuntimeError("在线 API 返回失败，请检查服务端配置和额度。")
        return result

    def translate(self, messages, limit):
        payload = {"model": self.profile.model, "messages": messages, "stream": False}
        if urlsplit(self.profile.base_url).hostname == "api.openai.com":
            payload["max_completion_tokens"] = limit
            if self.profile.model == "gpt-6-luna":
                payload["reasoning_effort"] = "none"
                payload["messages"] = [
                    {**message, "role": "developer"} if message["role"] == "system" else message
                    for message in messages
                ]
        else:
            payload["max_tokens"] = limit
        payload = json.dumps(payload, ensure_ascii=False).encode()
        result = self.post("/chat/completions", payload)
        try:
            text = result["choices"][0]["message"]["content"]
        except (KeyError, TypeError, IndexError):
            text = None
        if not isinstance(text, str) or not text.strip():
            raise RuntimeError("在线翻译 API 未返回正文，请选择支持 Chat Completions 的文本模型。")
        return text

    def transcribe(self, pcm, sample_rate, language):
        with io.BytesIO() as buffer:
            with wave.open(buffer, "wb") as wav:
                wav.setparams((1, 2, sample_rate, 0, "NONE", "not compressed"))
                wav.writeframes(pcm)
            audio = buffer.getvalue()
        local_alignment = self.profile.requires_local_alignment
        fields = [("model", self.profile.model)]
        if not local_alignment:
            fields.extend((("response_format", "verbose_json"), ("timestamp_granularities[]", "segment"),
                           ("timestamp_granularities[]", "word")))
        if language:
            fields.append(("languages[]" if local_alignment else "language", LANGUAGE_CODES[language]))
        boundary = uuid4().hex
        parts = [
            f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"\r\n\r\n{value}\r\n'.encode()
            for name, value in fields
        ]
        parts.extend((
            f'--{boundary}\r\nContent-Disposition: form-data; name="file"; filename="audio.wav"\r\n'
            'Content-Type: audio/wav\r\n\r\n'.encode(),
            audio, f'\r\n--{boundary}--\r\n'.encode(),
        ))
        result = self.post("/audio/transcriptions", b"".join(parts), f"multipart/form-data; boundary={boundary}")
        transcript = result.get("text")
        if not isinstance(transcript, str):
            raise RuntimeError("在线识别 API 未返回有效的字幕文本。")
        if local_alignment:
            detected = result.get("languages")
            languages = tuple(
                entry["code"] for entry in detected if isinstance(entry, dict) and isinstance(entry.get("code"), str)
            ) if isinstance(detected, list) else ()
            return OnlineTranscript(transcript, languages=languages)
        for group, text_key in (("words", "word"), ("segments", "text")):
            items = result.get(group)
            if not isinstance(items, list) or not items:
                continue
            try:
                timed = [SimpleNamespace(text=item[text_key], start_time=float(item["start"]), end_time=float(item["end"]))
                         for item in items]
            except (KeyError, ValueError, TypeError, OverflowError):
                continue
            if all(isinstance(item.text, str) and math.isfinite(item.start_time) and math.isfinite(item.end_time)
                   and 0 <= item.start_time <= item.end_time for item in timed):
                return OnlineTranscript(transcript, tuple(timed))
        if transcript.strip():
            raise RuntimeError("在线识别 API 未返回时间轴，请选择支持 verbose_json 时间戳的模型。")
        return OnlineTranscript("")
