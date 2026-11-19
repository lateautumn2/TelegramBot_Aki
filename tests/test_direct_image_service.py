import base64
import json
from dataclasses import replace

import httpx
import openai
import pytest

from bot.db.repo import ActiveModel
from bot.services.llm import GeneratedImage, LLMError, LLMService, normalize_base_url
from bot.services.settings import BotSettings


ACTIVE = ActiveModel(1, "image-model", 1, "provider", "https://api.test/v1", "secret-key")


def make_service(handler):
    requests = []

    def record(request):
        requests.append(request)
        return handler(request)

    service = LLMService()
    service._clients[(ACTIVE.base_url, ACTIVE.api_key)] = openai.AsyncOpenAI(
        base_url=ACTIVE.base_url,
        api_key=ACTIVE.api_key,
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(record)),
        max_retries=2,
    )
    return service, requests


@pytest.mark.parametrize("suffix", ["images/generations", "images/edits"])
def test_normalize_image_endpoints(suffix):
    assert normalize_base_url(f"https://api.test/v1/{suffix}/") == "https://api.test/v1"


@pytest.mark.parametrize("item,expected", [
    ({"b64_json": base64.b64encode(b"image").decode()}, b"image"),
    ({"url": "https://cdn.test/image.png"}, "https://cdn.test/image.png"),
])
async def test_generate_image(item, expected):
    service, requests = make_service(lambda request: httpx.Response(200, json={"created": 0, "data": [item]}))
    try:
        assert [x async for x in service.generate_image(ACTIVE, "画一只猫", BotSettings(request_timeout_s=37))] == [GeneratedImage(expected, "画一只猫")]
        assert len(requests) == 1
        request = requests[0]
        assert str(request.url) == "https://api.test/v1/images/generations"
        assert request.headers["authorization"] == "Bearer secret-key"
        assert json.loads(request.content) == {"model": "image-model", "prompt": "画一只猫"}
        assert request.extensions["timeout"]["read"] == 37
    finally:
        await service.close()


@pytest.mark.parametrize("data", [None, [], [{}], [{"b64_json": "", "url": ""}], [{"b64_json": "not-base64!"}], [{"url": "ftp://bad"}], [{"b64_json": "eA=="}] * 11, [{"b64_json": "eA=="}, {}]])
async def test_invalid_response_is_atomic_and_warns_about_cost(data):
    service, requests = make_service(lambda request: httpx.Response(200, json={"created": 0, "data": data}))
    results = []
    try:
        with pytest.raises(LLMError, match="可能已计费"):
            async for item in service.generate_image(ACTIVE, "prompt", BotSettings()):
                results.append(item)
        assert not results
        assert len(requests) == 1
    finally:
        await service.close()


async def test_error_is_not_retried_and_hides_sensitive_details():
    service, requests = make_service(lambda request: httpx.Response(500, json={"error": {"message": "private prompt secret-key https://private.test"}}))
    try:
        with pytest.raises(LLMError, match="可能已计费") as error:
            _ = [x async for x in service.generate_image(ACTIVE, "private prompt", BotSettings())]
        assert len(requests) == 1
        assert not error.value.detail
        assert "private" not in str(error.value)
        assert "secret-key" not in str(error.value)
    finally:
        await service.close()


@pytest.mark.parametrize("exception,kind", [(httpx.ReadTimeout, "timeout"), (httpx.ConnectError, "connection")])
async def test_transport_errors_are_not_retried(exception, kind):
    def handler(request):
        raise exception("private prompt secret-key", request=request)

    service, requests = make_service(handler)
    try:
        with pytest.raises(LLMError, match="可能已计费") as error:
            _ = [x async for x in service.generate_image(ACTIVE, "private prompt", BotSettings())]
        assert error.value.kind == kind
        assert error.value.detail == ""
        assert len(requests) == 1
    finally:
        await service.close()


@pytest.mark.parametrize("image_model,expected", [("configured-image", [{"type": "image_generation", "model": "configured-image"}]), ("", [{"type": "image_generation"}])])
async def test_responses_image_model_only_on_image_tool(image_model, expected):
    body = {"id": "r", "object": "response", "created_at": 0, "model": "m", "status": "completed", "output": []}
    service, requests = make_service(lambda request: httpx.Response(200, json=body))
    settings = BotSettings(stream=False)
    settings.responses_image_model = image_model
    active = replace(ACTIVE, api_format="responses")
    try:
        _ = [x async for x in service.chat(active, [{"role": "user", "content": "画一张猫"}], settings)]
        _ = [x async for x in service.chat(active, [{"role": "user", "content": "你好"}], settings)]
        assert json.loads(requests[0].content)["model"] == ACTIVE.model
        assert json.loads(requests[0].content)["tools"] == expected
        assert "tools" not in json.loads(requests[1].content)
    finally:
        await service.close()
