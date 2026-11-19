"""图片配置：SQLite 真存储 + aiogram 模拟事件，不调用外部模型服务。"""

import pytest
from aiogram import Dispatcher
from aiogram.methods import AnswerCallbackQuery, EditMessageText, SendMessage
from sqlalchemy import update

from bot.db.models import Provider
from bot.handlers import admin_image, common
from bot.middlewares.auth import AccessMiddleware
from bot.services.acl import Kind
from helpers import GROUP, MEMBER, OWNER


def buttons(h):
    for request in reversed(h.session.requests):
        if isinstance(request, (SendMessage, EditMessageText)) and request.reply_markup:
            return {b.text: b.callback_data for row in request.reply_markup.inline_keyboard for b in row}
    return {}


def answer(h):
    return h.session.of(AnswerCallbackQuery)[-1]


@pytest.fixture
async def image_h(h):
    # Register only the tested routes in a real dispatcher; application routing is
    # intentionally outside this change's scope. Telegram and LLM stay mocked.
    dp = Dispatcher(repo=h.repo, acl=h.acl, llm=h.llm)
    gate = AccessMiddleware(h.acl, h.repo)
    dp.message.middleware(gate)
    dp.callback_query.middleware(gate)
    dp.include_routers(common.build(), admin_image.build())
    h.dp = dp
    return h


async def test_repository_standalone_and_responses_are_isolated(h):
    repo = h.repo
    a, _ = (await repo.list_providers())[0]
    b = await repo.add_provider("responses-a", "https://a.invalid", "a", "responses")
    c = await repo.add_provider("responses-b", "https://b.invalid", "b", "responses")
    d = await repo.add_provider("anthropic", "https://d.invalid", "d", "anthropic_messages")
    await repo.set_image_config(a.id, "  image-only-v1  ")
    active = await repo.get_image_model()
    assert (active.provider_id, active.model, active.model_id) == (a.id, "image-only-v1", 0)
    assert [m.name for m in await repo.list_models(a.id)] == ["m1"]
    await repo.set_responses_image_model(b.id, "tool-a")
    await repo.set_responses_image_model(c.id, "tool-b")
    assert await repo.responses_image_model(b.id) == "tool-a"
    assert await repo.responses_image_model(c.id) == "tool-b"
    await repo.set_responses_image_model(b.id, None)
    assert await repo.responses_image_model(b.id) is None
    assert await repo.responses_image_model(c.id) == "tool-b"
    with pytest.raises(ValueError):
        await repo.set_image_config(d.id, "no")
    with pytest.raises(ValueError):
        await repo.set_responses_image_model(a.id, "no")
    with pytest.raises(ValueError):
        await repo.set_image_config(a.id, "bad model")
    with pytest.raises(ValueError):
        await repo.set_responses_image_model(999999, "no")
    assert (await repo.get_image_model()).model == "image-only-v1"
    assert h.llm.probes == [] and h.llm.calls == []


async def test_provider_disabled_deleted_changed_and_id_reuse(h):
    repo = h.repo
    p = await repo.add_provider("temporary", "https://p.invalid", "key", "responses")
    await repo.set_image_config(p.id, "img")
    await repo.set_responses_image_model(p.id, "tool")
    async with repo._sessions.begin() as s:
        await s.execute(update(Provider).where(Provider.id == p.id).values(enabled=False))
    assert await repo.get_image_model() is None
    with pytest.raises(ValueError):
        await repo.responses_image_model(p.id)
    with pytest.raises(ValueError):
        await repo.set_image_config(p.id, "new")
    async with repo._sessions.begin() as s:
        await s.execute(update(Provider).where(Provider.id == p.id).values(enabled=True))
    assert (await repo.get_image_model()).model == "img"
    await repo.set_provider_format(p.id, "anthropic_messages")
    assert await repo.get_image_model() is None
    with pytest.raises(ValueError):
        await repo.responses_image_model(p.id)
    await repo.delete_provider(p.id)
    assert await repo.get_image_model() is None
    assert await repo.image_config() is None
    new = await repo.add_provider("replacement", "https://new.invalid", "key", "responses")
    assert new.id == p.id  # SQLite can reuse the highest ID.
    assert await repo.responses_image_model(new.id) is None


async def test_ui_flows_and_service_default(image_h):
    h = image_h
    p, _ = (await h.repo.list_providers())[0]
    q = await h.repo.add_provider("tool provider", "https://q.invalid", "key", "responses")
    await h.send(OWNER, "/image")
    await h.click(OWNER, buttons(h)["🖼 配置独立图片"])
    await h.click(OWNER, buttons(h)[p.name])
    await h.send(OWNER, "bad model")
    assert "不得包含空白" in h.last_text()
    await h.send(OWNER, "image-v1")
    assert (await h.repo.get_image_model()).model == "image-v1"
    assert len(await h.repo.list_models(p.id)) == 1
    await h.click(OWNER, buttons(h)["🧰 配置 Responses 工具"])
    await h.click(OWNER, buttons(h)[q.name])
    await h.send(OWNER, "tool-v1")
    assert await h.repo.responses_image_model(q.id) == "tool-v1"
    await h.click(OWNER, buttons(h)["🧰 配置 Responses 工具"])
    await h.click(OWNER, buttons(h)[q.name])
    await h.click(OWNER, buttons(h)["使用服务默认"])
    assert await h.repo.responses_image_model(q.id) is None
    await h.click(OWNER, buttons(h)["🗑 清除独立图片配置"])
    assert await h.repo.get_image_model() is None
    assert h.llm.probes == [] and h.llm.calls == []


async def test_permissions_cancel_return_and_stale_buttons(image_h):
    h = image_h
    p, _ = (await h.repo.list_providers())[0]
    await h.acl.add(Kind.USER, MEMBER)
    await h.send(MEMBER, "/image")
    assert "仅管理员" in h.last_text()
    await h.send(OWNER, "/image", GROUP)
    assert "只能在私聊" in h.last_text()
    await h.send(OWNER, "/image")
    old = buttons(h)["🖼 配置独立图片"]
    await h.click(MEMBER, old)
    assert answer(h).show_alert and "仅管理员" in answer(h).text
    await h.click(OWNER, old)
    pick = buttons(h)[p.name]
    await h.click(OWNER, buttons(h)["« 返回"])
    await h.click(OWNER, buttons(h)["🖼 配置独立图片"])
    await h.click(OWNER, pick)
    assert answer(h).show_alert and "过期" in answer(h).text
    await h.click(OWNER, buttons(h)[p.name])
    await h.send(OWNER, "/cancel")
    assert "已取消" in h.last_text()
    await h.click(OWNER, old)
    assert answer(h).show_alert and "过期" in answer(h).text
    assert await h.repo.get_image_model() is None


async def test_provider_removed_or_disabled_mid_flow(image_h):
    h = image_h
    p = await h.repo.add_provider("temp", "https://p.invalid", "key", "responses")
    await h.send(OWNER, "/image")
    await h.click(OWNER, buttons(h)["🖼 配置独立图片"])
    pick = buttons(h)[p.name]
    await h.repo.delete_provider(p.id)
    await h.click(OWNER, pick)
    assert answer(h).show_alert and "已删除" in answer(h).text
    p = await h.repo.add_provider("temp2", "https://p.invalid", "key", "responses")
    await h.click(OWNER, pick)  # the reused ID is not the provider in the old menu
    assert answer(h).show_alert and "已删除" in answer(h).text
    await h.send(OWNER, "/image")
    await h.click(OWNER, buttons(h)["🧰 配置 Responses 工具"])
    await h.click(OWNER, buttons(h)[p.name])
    async with h.repo._sessions.begin() as s:
        await s.execute(update(Provider).where(Provider.id == p.id).values(enabled=False))
    await h.send(OWNER, "model")
    assert "停用" in h.last_text()
    assert await h.repo.get_image_model() is None
