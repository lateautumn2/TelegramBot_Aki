"""图片模型选择使用模拟 provider 列表，不进行真实网络或出图请求。"""

from aiogram.methods import EditMessageText

from bot.services.llm import LLMError
from helpers import OWNER
from test_image_config import answer, buttons


async def test_select_remote_image_model_without_enabling_chat_model(h):
    provider, _ = (await h.repo.list_providers())[0]
    await h.repo.add_model(provider.id, "local-model")
    h.llm.models = ["gpt-image-2.5", "remote-chat"]
    calls = []
    original = h.llm.list_models

    async def list_models(base_url, api_key, api_format="chat_completions"):
        calls.append((base_url, api_format))
        return await original(base_url, api_key, api_format)

    h.llm.list_models = list_models
    await h.send(OWNER, "/image")
    await h.click(OWNER, buttons(h)["🖼 配置独立图片"])
    await h.click(OWNER, buttons(h)[provider.name])
    assert "gpt-image-2.5" in buttons(h) and "local-model" in buttons(h)
    await h.click(OWNER, buttons(h)["gpt-image-2.5"])
    image = await h.repo.get_image_model()
    assert (image.provider_id, image.model) == (provider.id, "gpt-image-2.5")
    assert "gpt-image-2.5" not in [m.name for m in await h.repo.list_models(provider.id)]
    assert calls == [(provider.base_url, "chat_completions")]
    assert not h.llm.calls and not h.llm.probes


async def test_long_similar_model_names_remain_distinguishable(h):
    provider, _ = (await h.repo.list_providers())[0]
    names = ["image-" + "x" * 50 + "-first", "image-" + "x" * 50 + "-second"]
    h.llm.models = names
    await h.send(OWNER, "/image")
    await h.click(OWNER, buttons(h)["🖼 配置独立图片"])
    await h.click(OWNER, buttons(h)[provider.name])
    await h.click(OWNER, buttons(h)[names[1]])
    assert (await h.repo.get_image_model()).model == names[1]


async def test_responses_select_remote_model_and_restore_default(h):
    provider = await h.repo.add_provider("responses", "https://invalid.example", "key", "responses")
    h.llm.models = ["tool-image"]
    await h.send(OWNER, "/image")
    await h.click(OWNER, buttons(h)["🧰 配置 Responses 工具"])
    await h.click(OWNER, buttons(h)[provider.name])
    await h.click(OWNER, buttons(h)["tool-image"])
    assert await h.repo.responses_image_model(provider.id) == "tool-image"
    assert not await h.repo.list_models(provider.id)
    await h.click(OWNER, buttons(h)["🧰 配置 Responses 工具"])
    await h.click(OWNER, buttons(h)[provider.name])
    await h.click(OWNER, buttons(h)["使用服务默认"])
    assert await h.repo.responses_image_model(provider.id) is None


async def test_model_fetch_error_allows_local_and_manual(h):
    provider, _ = (await h.repo.list_providers())[0]
    h.llm.models = LLMError("连接失败", kind="connection")
    await h.send(OWNER, "/image")
    await h.click(OWNER, buttons(h)["🖼 配置独立图片"])
    await h.click(OWNER, buttons(h)[provider.name])
    assert "m1" in buttons(h)
    assert "失败" in h.session.of(EditMessageText)[-1].text
    await h.send(OWNER, "manual-image")
    assert (await h.repo.get_image_model()).model == "manual-image"


async def test_paging_and_stale_model_callback(h):
    provider, _ = (await h.repo.list_providers())[0]
    h.llm.models = [f"image-{i:02d}" for i in range(23)]
    await h.send(OWNER, "/image")
    await h.click(OWNER, buttons(h)["🖼 配置独立图片"])
    await h.click(OWNER, buttons(h)[provider.name])
    old = buttons(h)["image-00"]
    await h.click(OWNER, buttons(h)["下一页 »"])
    await h.click(OWNER, old)
    assert answer(h).show_alert and "过期" in answer(h).text
    await h.click(OWNER, buttons(h)["image-10"])
    assert (await h.repo.get_image_model()).model == "image-10"
