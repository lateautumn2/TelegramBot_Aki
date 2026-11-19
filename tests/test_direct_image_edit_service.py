import base64

import httpx
import openai
import pytest

from bot.db.repo import ActiveModel
from bot.services.llm import GeneratedImage, LLMError, LLMService
from bot.services.settings import BotSettings


ACTIVE = ActiveModel(1, "edit-model", 1, "provider", "https://api.test/v1", "secret-key")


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


@pytest.mark.parametrize("mime,filename", [("image/png", "image.png"), ("image/jpeg", "image.jpg"), ("image/webp", "image.webp")])
async def test_edit_image_sends_memory_bytes_as_multipart(mime, filename):
    encoded = base64.b64encode(b"edited image").decode()
    service, requests = make_service(lambda request: httpx.Response(200, json={"created": 0, "data": [{"b64_json": encoded}]}))
    try:
        images = [item async for item in service.edit_image(ACTIVE, "edit prompt", b"original-image-bytes", mime, BotSettings(request_timeout_s=37))]
        assert images == [GeneratedImage(b"edited image", "edit prompt")]
        assert len(requests) == 1
        request = requests[0]
        assert str(request.url) == "https://api.test/v1/images/edits"
        assert request.headers["authorization"] == "Bearer secret-key"
        assert request.headers["content-type"].startswith("multipart/form-data;")
        assert b'name="model"\r\n\r\nedit-model\r\n' in request.content
        assert b'name="prompt"\r\n\r\nedit prompt\r\n' in request.content
        assert f'name="image"; filename="{filename}"\r\nContent-Type: {mime}\r\n\r\n'.encode() in request.content
        assert b"original-image-bytes" in request.content
        assert request.extensions["timeout"]["read"] == 37
    finally:
        await service.close()


async def test_edit_image_returns_url_without_downloading():
    service, requests = make_service(lambda request: httpx.Response(200, json={"created": 0, "data": [{"url": "https://cdn.test/image.png"}]}))
    try:
        images = [item async for item in service.edit_image(ACTIVE, "prompt", b"image", "image/png", BotSettings())]
        assert images == [GeneratedImage("https://cdn.test/image.png", "prompt")]
        assert len(requests) == 1
    finally:
        await service.close()


@pytest.mark.parametrize("data", [None, [], [{}], [{"b64_json": "not-base64!"}], [{"url": "ftp://bad"}], [{"b64_json": "eA=="}] * 11, [{"b64_json": "eA=="}, {}]])
async def test_invalid_response_is_atomic_and_warns_about_cost(data):
    service, requests = make_service(lambda request: httpx.Response(200, json={"created": 0, "data": data}))
    results = []
    try:
        with pytest.raises(LLMError, match="可能已计费"):
            async for item in service.edit_image(ACTIVE, "prompt", b"image", "image/png", BotSettings()):
                results.append(item)
        assert not results
        assert len(requests) == 1
    finally:
        await service.close()


@pytest.mark.parametrize("failure,kind", [(500, "status"), (httpx.ReadTimeout, "timeout"), (httpx.ConnectError, "connection")])
async def test_failures_are_not_retried_and_hide_sensitive_details(failure, kind):
    def handler(request):
        if isinstance(failure, int):
            return httpx.Response(failure, json={"error": {"message": "private prompt original-image-bytes secret-key https://private.test"}})
        raise failure("private prompt original-image-bytes secret-key https://private.test", request=request)

    service, requests = make_service(handler)
    try:
        with pytest.raises(LLMError, match="可能已计费") as error:
            _ = [item async for item in service.edit_image(ACTIVE, "private prompt", b"original-image-bytes", "image/png", BotSettings())]
        assert len(requests) == 1
        assert error.value.kind == kind
        assert error.value.detail == ""
        for secret in ("private", "original-image-bytes", "secret-key"):
            assert secret not in str(error.value)
        assert error.value.__cause__ is None
    finally:
        await service.close()
