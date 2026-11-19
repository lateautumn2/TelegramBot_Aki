"""Model-specific reasoning configuration and native request mapping."""

import json
from dataclasses import replace

import httpx
import pytest
from aiogram.methods import AnswerCallbackQuery, EditMessageText, SendMessage
from helpers import MEMBER, OWNER

from bot.handlers.admin_model import ModelCb
from bot.services.acl import Kind
from bot.services.llm import LLMError
from bot.services.settings import BotSettings
from test_image_generation import ACTIVE, make_service


def buttons(h):
    for request in reversed(h.session.requests):
        if isinstance(request, (SendMessage, EditMessageText)) and request.reply_markup:
            return {b.text: b.callback_data for row in request.reply_markup.inline_keyboard for b in row}
    return {}


async def test_model_effort_ui_and_independent_persistence(h):
    (provider, (first,)), *_ = await h.repo.list_providers()
    second = await h.repo.add_model(provider.id, "second")
    await h.send(OWNER, "/model")
    await h.click(OWNER, buttons(h)["🧠 修改当前模型思考等级"])
    assert "✅ 服务默认" in buttons(h)
    await h.click(OWNER, buttons(h)["⬜ high"])
    assert (await h.repo.get_active_model()).reasoning_effort == "high"
    await h.click(OWNER, buttons(h)["« 返回模型列表"])
    await h.click(OWNER, buttons(h)["second"])
    assert (await h.repo.get_active_model()).reasoning_effort is None
    await h.click(OWNER, buttons(h)["🧠 修改当前模型思考等级"])
    await h.click(OWNER, buttons(h)["⬜ low"])
    assert await h.repo.model_effort(first.id) == "high"
    assert await h.repo.model_effort(second.id) == "low"
    await h.click(OWNER, buttons(h)["⬜ 服务默认"])
    assert await h.repo.model_effort(second.id) is None

    await h.acl.add(Kind.USER, MEMBER)
    await h.click(MEMBER, ModelCb(action="level", id=first.id, page=4).pack())
    assert h.session.of(AnswerCallbackQuery)[-1].show_alert
    assert await h.repo.model_effort(first.id) == "high"
    await h.repo.remove_model(provider.id, first.name)
    assert await h.repo.model_effort(first.id) is None
    await h.click(OWNER, ModelCb(action="level", id=first.id, page=4).pack())
    assert "已被移除" in h.session.of(AnswerCallbackQuery)[-1].text


@pytest.mark.parametrize("fmt", ["chat_completions", "responses", "anthropic_messages"])
@pytest.mark.parametrize("effort", [None, "low", "high"])
async def test_protocol_request_body(fmt, effort):
    seen = []
    def handler(request):
        body = json.loads(request.content)
        seen.append(body)
        if fmt == "chat_completions":
            assert body.get("reasoning_effort") == effort
            return httpx.Response(200, json={"id": "c", "object": "chat.completion", "created": 0, "model": "m", "choices": [{"index": 0, "message": {"role": "assistant", "content": "ok"}, "finish_reason": "stop"}]})
        if fmt == "responses":
            assert body.get("reasoning") == ({"effort": effort} if effort else None)
            return httpx.Response(200, json={"id": "r", "object": "response", "created_at": 0, "model": "m", "status": "completed", "output": []})
        assert body.get("thinking") == ({"type": "adaptive"} if effort else None)
        assert body.get("output_config") == ({"effort": effort} if effort else None)
        assert ("temperature" in body) == (effort is None)
        return httpx.Response(200, json={"content": [{"type": "text", "text": "ok"}]})
    service = make_service(handler)
    try:
        active = replace(ACTIVE, api_format=fmt, reasoning_effort=effort)
        _ = [part async for part in service.chat(active, [{"role": "user", "content": "hello"}], BotSettings(stream=False))]
        assert len(seen) == 1
    finally:
        await service.close()


async def test_stale_format_buttons_and_model_cleanup(h):
    (provider, (model,)), *_ = await h.repo.list_providers()
    await h.send(OWNER, "/model")
    await h.click(OWNER, buttons(h)["🧠 修改当前模型思考等级"])
    stale = buttons(h)["⬜ none"]
    await h.repo.set_provider_format(provider.id, "anthropic_messages")
    await h.click(OWNER, stale)
    assert "过期" in h.session.of(AnswerCallbackQuery)[-1].text
    await h.click(OWNER, ModelCb(action="effort", id=model.id).pack())
    await h.click(OWNER, buttons(h)["⬜ max"])
    assert await h.repo.model_effort(model.id) == "max"
    await h.repo.delete_provider(provider.id)
    assert await h.repo.model_effort(model.id) is None


async def test_incompatible_effort_rejected_locally():
    service = make_service(lambda request: pytest.fail("unexpected request"))
    try:
        for fmt, effort in [("anthropic_messages", "none"), ("responses", "max"), ("chat_completions", "max")]:
            active = replace(ACTIVE, api_format=fmt, reasoning_effort=effort)
            with pytest.raises(LLMError, match="思考等级"):
                _ = [part async for part in service.chat(active, [{"role": "user", "content": "hi"}], BotSettings(stream=False))]
    finally:
        await service.close()
