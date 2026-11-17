from dataclasses import replace
import io
import json
import zipfile
from datetime import datetime

import httpx
import pytest
from aiogram.types import Document, MessageEntity, PhotoSize

from bot.services.acl import Kind
from bot.services.attachments import AttachmentError, MAX_BYTES, _LimitedBuffer, parse_attachment
from bot.services.llm import _responses_input
from bot.services.settings import BotSettings
from helpers import GROUP, MEMBER, OWNER
from test_image_generation import ACTIVE, make_service

PNG = b"\x89PNG\r\n\x1a\nexample"


def docx(xml):
    output = io.BytesIO()
    with zipfile.ZipFile(output, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("word/document.xml", xml)
    return output.getvalue()


def test_supported_files():
    assert parse_attachment("hello.txt", "你好".encode()).text == "你好"
    assert parse_attachment("readme.md", b"# Hello").text == "# Hello"
    xml = '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"><w:body><w:p><w:r><w:t>Word 内容</w:t></w:r></w:p></w:body></w:document>'
    assert parse_attachment("a.docx", docx(xml)).text == "Word 内容"
    assert parse_attachment("x.png", PNG).part["image_url"]["url"].startswith("data:image/png;base64,")
    assert parse_attachment("x.pdf", b"%PDF-1.4\n").part["file"]["filename"] == "x.pdf"


def test_invalid_files_and_limits():
    for name, data in [("x.exe", b"data"), ("x.png", b"fake"), ("x.pdf", b"fake"), ("x.txt", b"\xff"), ("x.docx", b"bad")]:
        with pytest.raises(AttachmentError):
            parse_attachment(name, data)
    xml = '<!DOCTYPE x [<!ENTITY a "bad">]><x>&a;</x>'
    with pytest.raises(AttachmentError):
        parse_attachment("x.docx", docx(xml))
    with pytest.raises(AttachmentError):
        parse_attachment("x.txt", b"a" * 30001)
    with pytest.raises(AttachmentError):
        _LimitedBuffer().write(b"a" * (MAX_BYTES + 1))


def test_responses_conversion():
    parts = [{"type": "text", "text": "what"}, parse_attachment("p.png", PNG).part, parse_attachment("d.pdf", b"%PDF-1.4\n").part]
    converted = _responses_input([{"role": "user", "content": parts}])[0]["content"]
    assert [item["type"] for item in converted] == ["input_text", "input_image", "input_file"]
    assert converted[2]["filename"] == "d.pdf"


async def test_pdf_is_sent_to_responses_without_image_tool():
    seen = []
    def handler(request):
        seen.append(json.loads(request.content))
        assert request.url.path.endswith("/responses")
        return httpx.Response(200, json={"id": "r", "object": "response", "created_at": 0, "model": "m", "status": "completed", "output": []})
    service = make_service(handler)
    messages = [{"role": "user", "content": [{"type": "text", "text": "read"}, parse_attachment("x.pdf", b"%PDF-1.4\n").part]}]
    assert [x async for x in service.chat(replace(ACTIVE, api_format="responses"), messages, BotSettings(stream=False))] == []
    assert seen[0]["input"][0]["content"][1]["type"] == "input_file"
    assert "tools" not in seen[0]
    await service.close()


async def test_cpa_image_input_uses_responses():
    seen = []
    def handler(request):
        seen.append(json.loads(request.content))
        return httpx.Response(200, json={"id": "r", "object": "response", "created_at": 0, "model": "m", "status": "completed", "output": []})
    service = make_service(handler)
    messages = [{"role": "user", "content": [{"type": "text", "text": "看图"}, parse_attachment("x.png", PNG).part]}]
    assert [x async for x in service.chat(replace(ACTIVE, api_format="responses"), messages, BotSettings(stream=False))] == []
    assert seen[0]["input"][0]["content"][1]["type"] == "input_image"
    assert seen[0]["input"][0]["content"][1]["detail"] == "auto"
    assert "tools" not in seen[0]
    await service.close()


async def test_private_forwarded_photo_with_caption(h, monkeypatch):
    async def download(file, destination):
        assert file == "photo-id"
        destination.write(PNG)
    monkeypatch.setattr(h.bot, "download", download)
    photo = PhotoSize(file_id="photo-id", file_unique_id="u", width=10, height=10, file_size=len(PNG))
    message = h.message(OWNER, "", photo=[photo], caption="这是什么？", forward_origin={"type": "hidden_user", "date": datetime.now(), "sender_user_name": "someone"}).model_copy(update={"text": None})
    await h._feed(message=message)
    content = h.llm.calls[-1][-1]["content"]
    assert content[0]["text"].startswith("这是什么？")
    assert content[1]["type"] == "image_url"
    assert "data:image/png;base64," in content[1]["image_url"]["url"]
    assert "Hi" in h.last_text()


async def test_document_content_not_stored_in_history(h, monkeypatch):
    async def download(file, destination):
        destination.write("秘密文档内容".encode())
    monkeypatch.setattr(h.bot, "download", download)
    document = Document(file_id="doc-id", file_unique_id="u", file_name="x.txt", file_size=18)
    message = h.message(OWNER, "", document=document).model_copy(update={"text": None})
    await h._feed(message=message)
    assert "秘密文档内容" in h.llm.calls[-1][-1]["content"][0]["text"]
    session = await h.repo.get_or_create_session(f"p:{OWNER}", 0)
    history = await h.repo.load_history(session.id, 20)
    assert "秘密文档内容" not in str(history)
    assert "x.txt" in str(history)


async def test_group_mention_in_photo_caption(h, monkeypatch):
    async def download(file, destination):
        destination.write(PNG)
    monkeypatch.setattr(h.bot, "download", download)
    await h.acl.add(Kind.CHAT, GROUP)
    photo = PhotoSize(file_id="p", file_unique_id="u", width=10, height=10)
    message = h.message(MEMBER, "", GROUP, photo=[photo], caption="@testbot 描述图片", caption_entities=[MessageEntity(type="mention", offset=0, length=8)]).model_copy(update={"text": None})
    await h._feed(message=message)
    assert h.llm.calls[-1][-1]["content"][0]["text"].startswith("描述图片")


async def test_attachment_size_rejected_before_download(h, monkeypatch):
    async def download(*args, **kwargs):
        raise AssertionError("must not download oversize file")
    monkeypatch.setattr(h.bot, "download", download)
    document = Document(file_id="doc-id", file_unique_id="u", file_name="x.txt", file_size=MAX_BYTES + 1)
    message = h.message(OWNER, "", document=document).model_copy(update={"text": None})
    await h._feed(message=message)
    assert "10 MB" in h.last_text()
    assert not h.llm.calls
