"""Bounded Telegram attachment loading, without fetching user-supplied URLs."""

import base64
import io
import re
import zipfile
from dataclasses import dataclass
from pathlib import PurePath
from xml.etree import ElementTree

from aiogram import Bot
from aiogram.types import Message

MAX_BYTES = 10 * 1024 * 1024
MAX_ALBUM_ITEMS = 10
MAX_ALBUM_BYTES = 25 * 1024 * 1024
MAX_DOCX_XML = 4 * 1024 * 1024
MAX_TEXT = 30000


class AttachmentError(Exception):
    """An attachment problem that can be safely shown to the user."""


class _LimitedBuffer(io.BytesIO):
    def write(self, data: bytes) -> int:
        if self.tell() + len(data) > MAX_BYTES:
            raise AttachmentError("附件过大，请发送不超过 10 MB 的文件。")
        return super().write(data)


@dataclass
class Attachment:
    label: str
    part: dict | None = None
    text: str = ""
    # Raw bytes remain in memory only; image edits need a multipart upload.
    image_data: bytes | None = None
    image_type: str | None = None


def _image_type(data: bytes) -> str | None:
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if data.startswith(b"RIFF") and data[8:12] == b"WEBP":
        return "image/webp"
    return None


def _docx_text(data: bytes) -> str:
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            info = archive.getinfo("word/document.xml")
            if info.file_size > MAX_DOCX_XML or info.flag_bits & 1:
                raise AttachmentError("Word 文档内容过大或已加密。")
            xml = archive.read(info)
        xml_text = xml.decode("utf-8-sig")
        if re.search(r"<!\s*(?:DOCTYPE|ENTITY)\b", xml_text, re.IGNORECASE):
            raise AttachmentError("Word 文档包含不支持的 XML 内容。")
        root = ElementTree.fromstring(xml_text)
        ns = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
        paragraphs = []
        for paragraph in root.iter(ns + "p"):
            parts = []
            for node in paragraph.iter():
                if node.tag == ns + "t" and node.text:
                    parts.append(node.text)
                elif node.tag == ns + "tab":
                    parts.append("\t")
                elif node.tag in (ns + "br", ns + "cr"):
                    parts.append("\n")
            paragraphs.append("".join(parts))
        return "\n".join(paragraphs)
    except (zipfile.BadZipFile, KeyError, ElementTree.ParseError, RuntimeError, ValueError) as exc:
        raise AttachmentError("无法读取 Word 文档，请确认它是未加密的 DOCX 文件。") from exc


def parse_attachment(filename: str, data: bytes, *, photo: bool = False) -> Attachment:
    if len(data) > MAX_BYTES:
        raise AttachmentError("附件过大，请发送不超过 10 MB 的文件。")
    if not data:
        raise AttachmentError("附件为空，无法读取。")
    name = PurePath(filename.replace("\\", "/")).name[:120] or "附件"
    name = re.sub(r"[\x00-\x1f\x7f]", "_", name)
    suffix = name.rsplit(".", 1)[-1].lower() if "." in name else ""
    image_type = _image_type(data)
    if photo or suffix in {"jpg", "jpeg", "png", "webp"}:
        if not image_type:
            raise AttachmentError("图片格式无效；目前支持 JPG、PNG 和 WebP。")
        encoded = base64.b64encode(data).decode("ascii")
        return Attachment("图片", {"type": "image_url", "image_url": {"url": f"data:{image_type};base64,{encoded}"}}, image_data=data, image_type=image_type)
    if suffix == "pdf":
        if not data.startswith(b"%PDF-"):
            raise AttachmentError("PDF 文件格式无效。")
        encoded = base64.b64encode(data).decode("ascii")
        return Attachment(f"PDF：{name}", {"type": "file", "file": {"filename": name, "file_data": f"data:application/pdf;base64,{encoded}"}})
    if suffix in {"txt", "md", "markdown"}:
        try:
            text = data.decode("utf-8-sig")
        except UnicodeDecodeError as exc:
            raise AttachmentError("文本文件不是 UTF-8 编码，请转换为 UTF-8 后重试。") from exc
    elif suffix == "docx":
        text = _docx_text(data)
    else:
        raise AttachmentError("暂不支持该文件格式；请发送图片、PDF、TXT、Markdown 或 DOCX。")
    if not text.strip():
        raise AttachmentError("文件中没有可读取的文字。")
    if len(text) > MAX_TEXT:
        raise AttachmentError("文件文字超过 3 万字，请拆分后再发送。")
    return Attachment(f"文件：{name}", text=text)


async def load_attachment(bot: Bot, message: Message, *, allow_media_group: bool = False) -> Attachment:
    if message.media_group_id and not allow_media_group:
        raise AttachmentError("请一次发送一张图片或一个文件，暂不支持相册批量处理。")
    if message.photo:
        item = message.photo[-1]
        filename, photo = "photo.jpg", True
    elif message.document:
        item = message.document
        filename, photo = item.file_name or "附件", False
    else:
        raise AttachmentError("没有找到可读取的附件。")
    if item.file_size is not None and item.file_size > MAX_BYTES:
        raise AttachmentError("附件过大，请发送不超过 10 MB 的文件。")
    buffer = _LimitedBuffer()
    try:
        await bot.download(item.file_id, destination=buffer)
    except AttachmentError:
        raise
    except Exception as exc:
        # Network transports may raise their own errors rather than TelegramAPIError.
        raise AttachmentError("下载附件失败，请稍后重试或重新上传。") from exc
    return parse_attachment(filename, buffer.getvalue(), photo=photo)


async def load_attachments(bot: Bot, messages: list[Message]) -> list[Attachment]:
    """Load one or more attachment messages (including multi-photo albums) with total bounds."""
    if not messages:
        raise AttachmentError("没有找到可读取的附件。")
    if len(messages) > MAX_ALBUM_ITEMS:
        raise AttachmentError(f"单次最多支持 {MAX_ALBUM_ITEMS} 个附件。")

    declared_total = 0
    for message in messages:
        item = message.photo[-1] if message.photo else message.document
        if item is None:
            raise AttachmentError("没有找到可读取的附件。")
        if item.file_size is not None:
            if item.file_size > MAX_BYTES:
                raise AttachmentError("附件过大，请发送不超过 10 MB 的文件。")
            declared_total += item.file_size
    if declared_total > MAX_ALBUM_BYTES:
        raise AttachmentError("相册或附件总大小超过 25 MB，请分批发送。")

    attachments: list[Attachment] = []
    downloaded_total = 0
    text_total = 0
    for message in messages:
        item = message.photo[-1] if message.photo else message.document
        filename, is_photo = ("photo.jpg", True) if message.photo else (item.file_name or "附件", False)
        buffer = _LimitedBuffer()
        try:
            await bot.download(item.file_id, destination=buffer)
        except AttachmentError:
            raise
        except Exception as exc:
            raise AttachmentError("下载附件失败，请稍后重试或重新上传。") from exc
        data = buffer.getvalue()
        downloaded_total += len(data)
        if downloaded_total > MAX_ALBUM_BYTES:
            raise AttachmentError("相册或附件总大小超过 25 MB，请分批发送。")
        attachment = parse_attachment(filename, data, photo=is_photo)
        if attachment.text:
            text_total += len(attachment.text)
            if text_total > MAX_TEXT:
                raise AttachmentError("多个文件的文字总计超过 3 万字，请分批发送。")
        attachments.append(attachment)
    return attachments
