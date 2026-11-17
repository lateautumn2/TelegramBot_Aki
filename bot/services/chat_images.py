"""Extract images returned by OpenAI-compatible chat completions.

Never download remote URLs on the bot host. Data URLs are bounded and decoded
locally; ordinary URLs are handed to Telegram for delivery.
"""
import base64
import binascii
import re
from urllib.parse import urlsplit

from bot.services.llm import GeneratedImage, LLMError

_MAX_ENCODED = 13_300_000  # Telegram's sendPhoto limit is 10 MB.
_MAX_IMAGES = 10
_DATA = re.compile(r"^data:image/(?:png|jpeg|jpg|webp|gif);base64,", re.I)


def image_from_url(url: object) -> GeneratedImage:
    if not isinstance(url, str) or len(url) > _MAX_ENCODED:
        raise LLMError("聊天服务返回的图片无效或过大。")
    if _DATA.match(url):
        try:
            data = base64.b64decode(url.split(",", 1)[1], validate=True)
        except (ValueError, binascii.Error) as exc:
            raise LLMError("聊天服务返回的图片编码无效。") from exc
        if not data or len(data) > 10_000_000:
            raise LLMError("聊天服务返回的图片为空或过大。")
        return GeneratedImage(data, "")
    try:
        parts = urlsplit(url)
        if parts.scheme not in ("http", "https") or not parts.hostname or parts.username or parts.password:
            raise ValueError("invalid URL")
    except ValueError as exc:
        raise LLMError("聊天服务返回的图片地址无效。") from exc
    return GeneratedImage(url, "")


class MarkdownImages:
    """Buffer only potential image markup, so base64 is never streamed as text."""
    def __init__(self) -> None:
        self.pending = ""
        self.count = 0

    def feed(self, text: str, *, final: bool = False) -> list[str | GeneratedImage]:
        self.pending += text
        result: list[str | GeneratedImage] = []
        while self.pending:
            start = self.pending.find("![")
            if start < 0:
                # A chunk may end in '!' and the next begin with '['.
                keep = not final and self.pending.endswith("!")
                visible = self.pending[:-1] if keep else self.pending
                if visible:
                    result.append(visible)
                self.pending = "!" if keep else ""
                break
            if start:
                result.append(self.pending[:start])
                self.pending = self.pending[start:]
            marker = self.pending.find("](")
            if marker < 0:
                if len(self.pending) > 1024 or final:
                    # Do not expose a possibly incomplete data URL on interruption.
                    if "data:image/" in self.pending:
                        raise LLMError("聊天服务返回的图片格式不完整。")
                    result.append(self.pending)
                    self.pending = ""
                break
            end = self.pending.find(")", marker + 2)
            if end < 0:
                if len(self.pending) > _MAX_ENCODED + 1024 or final:
                    raise LLMError("聊天服务返回的图片格式不完整或过大。")
                break
            markup, self.pending = self.pending[:end + 1], self.pending[end + 1:]
            url = markup[marker + 2:-1]
            if url.startswith(("http://", "https://", "data:image/")):
                self.count += 1
                if self.count > _MAX_IMAGES:
                    raise LLMError("聊天服务返回的图片数量过多。")
                result.append(image_from_url(url))
            else:
                result.append(markup)
        return result
