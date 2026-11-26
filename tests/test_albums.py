"""Tests for multi-image / multi-attachment album merging in private and group chats."""

import asyncio

from aiogram.types import Document, MessageEntity, PhotoSize
from helpers import GROUP, MEMBER, OWNER
from test_attachments import PNG
from test_direct_image_chat import fake_image_model

from bot.handlers import chat as chat_handlers
from bot.services.acl import Kind
from bot.services.attachments import MAX_ALBUM_BYTES, MAX_ALBUM_ITEMS


def photo(file_id: str, size: int = len(PNG)) -> PhotoSize:
    return PhotoSize(file_id=file_id, file_unique_id=file_id, width=10, height=10, file_size=size)


async def test_private_multi_photo_album_merges_into_single_request(h, monkeypatch):
    monkeypatch.setattr(chat_handlers, "_ALBUM_WAIT_S", 0.02)
    downloaded = []

    async def download(file, destination):
        downloaded.append(file)
        destination.write(PNG)

    monkeypatch.setattr(h.bot, "download", download)
    m1 = h.message(OWNER, "", photo=[photo("p1")], caption="比较这三张图", media_group_id="alb1").model_copy(update={"text": None})
    m2 = h.message(OWNER, "", photo=[photo("p2")], media_group_id="alb1").model_copy(update={"text": None})
    m3 = h.message(OWNER, "", photo=[photo("p3")], media_group_id="alb1").model_copy(update={"text": None})

    await asyncio.gather(h._feed(message=m1), h._feed(message=m2), h._feed(message=m3))

    assert downloaded == ["p1", "p2", "p3"]
    assert len(h.llm.calls) == 1
    content = h.llm.calls[0][-1]["content"]
    assert content[0]["type"] == "text"
    assert content[0]["text"].startswith("比较这三张图")
    assert "[用户上传了 3 张图片]" in content[0]["text"]
    assert [part["type"] for part in content[1:]] == ["image_url", "image_url", "image_url"]

    session = await h.repo.get_or_create_session(f"p:{OWNER}", 60)
    history = await h.repo.load_history(session.id, 20)
    assert "[用户上传了 3 张图片]" in history[0][1]
    assert "image/png;base64" not in str(history)


async def test_private_album_without_caption_uses_default_prompt(h, monkeypatch):
    monkeypatch.setattr(chat_handlers, "_ALBUM_WAIT_S", 0.02)

    async def download(file, destination):
        destination.write(PNG)

    monkeypatch.setattr(h.bot, "download", download)
    m1 = h.message(OWNER, "", photo=[photo("p1")], media_group_id="alb2").model_copy(update={"text": None})
    m2 = h.message(OWNER, "", photo=[photo("p2")], media_group_id="alb2").model_copy(update={"text": None})

    await asyncio.gather(h._feed(message=m1), h._feed(message=m2))

    assert len(h.llm.calls) == 1
    assert h.llm.calls[0][-1]["content"][0]["text"].startswith("请查看并描述这些图片。")


async def test_group_album_triggers_on_single_caption_and_merges_all_photos(h, monkeypatch):
    monkeypatch.setattr(chat_handlers, "_ALBUM_WAIT_S", 0.02)
    await h.acl.add(Kind.CHAT, GROUP)
    downloaded = []

    async def download(file, destination):
        downloaded.append(file)
        destination.write(PNG)

    monkeypatch.setattr(h.bot, "download", download)
    m1 = h.message(MEMBER, "", GROUP, photo=[photo("g1")], media_group_id="galb1").model_copy(update={"text": None})
    m2 = h.message(
        MEMBER,
        "",
        GROUP,
        photo=[photo("g2")],
        caption="@testbot 总结这两张截图",
        caption_entities=[MessageEntity(type="mention", offset=0, length=8)],
        media_group_id="galb1",
    ).model_copy(update={"text": None})

    await asyncio.gather(h._feed(message=m1), h._feed(message=m2))

    assert downloaded == ["g1", "g2"]
    assert len(h.llm.calls) == 1
    content = h.llm.calls[0][-1]["content"]
    assert content[0]["text"].startswith("总结这两张截图")
    assert len(content) == 3  # text + 2 images


async def test_group_album_without_trigger_is_ignored(h, monkeypatch):
    monkeypatch.setattr(chat_handlers, "_ALBUM_WAIT_S", 0.02)
    await h.acl.add(Kind.CHAT, GROUP)

    async def download(file, destination):
        raise AssertionError("untriggered group album must not download")

    monkeypatch.setattr(h.bot, "download", download)
    m1 = h.message(MEMBER, "", GROUP, photo=[photo("g1")], caption="普通聊天", media_group_id="galb2").model_copy(update={"text": None})
    m2 = h.message(MEMBER, "", GROUP, photo=[photo("g2")], media_group_id="galb2").model_copy(update={"text": None})

    await asyncio.gather(h._feed(message=m1), h._feed(message=m2))
    assert not h.llm.calls


async def test_album_limits_rejected_before_download(h, monkeypatch):
    monkeypatch.setattr(chat_handlers, "_ALBUM_WAIT_S", 0.02)

    async def download(file, destination):
        raise AssertionError("oversized album must not download")

    monkeypatch.setattr(h.bot, "download", download)
    big_size = 9 * 1024 * 1024  # under 10 MB each, 27 MB total > 25 MB album cap
    m1 = h.message(OWNER, "", photo=[photo("b1", size=big_size)], media_group_id="big").model_copy(update={"text": None})
    m2 = h.message(OWNER, "", photo=[photo("b2", size=big_size)], media_group_id="big").model_copy(update={"text": None})
    m3 = h.message(OWNER, "", photo=[photo("b3", size=big_size)], media_group_id="big").model_copy(update={"text": None})
    await asyncio.gather(h._feed(message=m1), h._feed(message=m2), h._feed(message=m3))
    assert "25 MB" in h.last_text()
    assert not h.llm.calls

    # Exceed MAX_ALBUM_ITEMS
    items = [
        h.message(OWNER, "", photo=[photo(f"x{i}")], media_group_id="many").model_copy(update={"text": None})
        for i in range(MAX_ALBUM_ITEMS + 1)
    ]
    await asyncio.gather(*(h._feed(message=m) for m in items))
    assert f"最多支持 {MAX_ALBUM_ITEMS}" in h.last_text()
    assert not h.llm.calls


async def test_multi_document_album_merges_text_without_persisting_contents(h, monkeypatch):
    monkeypatch.setattr(chat_handlers, "_ALBUM_WAIT_S", 0.02)

    async def download(file, destination):
        destination.write(f"secret-content-{file}".encode())

    monkeypatch.setattr(h.bot, "download", download)
    d1 = Document(file_id="d1", file_unique_id="u1", file_name="a.txt", file_size=20)
    d2 = Document(file_id="d2", file_unique_id="u2", file_name="b.md", file_size=20)
    m1 = h.message(OWNER, "", document=d1, caption="对比两个文件", media_group_id="docs1").model_copy(update={"text": None})
    m2 = h.message(OWNER, "", document=d2, media_group_id="docs1").model_copy(update={"text": None})

    await asyncio.gather(h._feed(message=m1), h._feed(message=m2))

    assert len(h.llm.calls) == 1
    prompt_text = h.llm.calls[0][-1]["content"][0]["text"]
    assert "secret-content-d1" in prompt_text
    assert "secret-content-d2" in prompt_text

    session = await h.repo.get_or_create_session(f"p:{OWNER}", 60)
    history = await h.repo.load_history(session.id, 20)
    assert "secret-content-" not in str(history)
    assert "a.txt" in str(history) and "b.md" in str(history)


async def test_image_edit_still_rejects_multi_photo_album(h, monkeypatch):
    monkeypatch.setattr(chat_handlers, "_ALBUM_WAIT_S", 0.02)
    h.repo.get_image_model = fake_image_model
    m1 = h.message(OWNER, "", photo=[photo("e1")], caption="改图：变蓝", media_group_id="edit_alb").model_copy(update={"text": None})
    m2 = h.message(OWNER, "", photo=[photo("e2")], media_group_id="edit_alb").model_copy(update={"text": None})
    await asyncio.gather(h._feed(message=m1), h._feed(message=m2))
    assert "相册" in h.last_text()
    assert not h.llm.calls
