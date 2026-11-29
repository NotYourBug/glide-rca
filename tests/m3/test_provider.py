import asyncio
import json
import time

import httpx
from pydantic import BaseModel, ConfigDict
import pytest

from gala.llm import provider


class Response(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    result: int


class Permit:
    def __init__(self, seconds=10):
        self.seconds = seconds
        self.begun = False
        self.settlement = None

    def begin(self, phase, input_estimate, max_output, *, request_hash):
        assert not self.begun
        assert (phase, input_estimate, max_output, request_hash) == (
            REQUEST.phase, REQUEST.input_estimate, REQUEST.max_output, REQUEST.digest)
        self.begun = True
        return time.monotonic() + self.seconds

    def settle(self, usage, code, elapsed_ms, **metadata):
        self.settlement = (usage, code, metadata)


REQUEST = provider.Request("synthesis", 'Return a JSON object such as {"result":1}.', {"entity": "S001"})
USAGE = {"prompt_tokens": 100, "completion_tokens": 10, "total_tokens": 110,
         "prompt_cache_hit_tokens": 20, "prompt_cache_miss_tokens": 80}


def respond(content='{"result":1}', finish="stop", usage=None, **changes):
    return {"id": "req_123", "model": "deepseek-flash", "system_fingerprint": "fp_123",
            "choices": [{"finish_reason": finish, "message": {"role": "assistant", "content": content,
                         "reasoning_content": "MUST NEVER BE RETAINED"}}],
            "usage": USAGE if usage is None else usage, **changes}


def generate(handler, permit=None, *, key="sk-mock-only"):
    return asyncio.run(provider.generate_json(REQUEST, Response, permit or Permit(), key=key,
                                              transport=httpx.MockTransport(handler)))


def test_structured_single_request_and_sanitized_settlement():
    permit = Permit()

    def handle(http_request):
        assert permit.begun
        assert str(http_request.url) == "https://api.deepseek.com/chat/completions"
        assert http_request.method == "POST"
        assert http_request.headers["Authorization"] == "Bearer sk-mock-only"
        assert http_request.content == REQUEST.body
        body = json.loads(http_request.content)
        assert body == {"model": "deepseek-flash", "stream": False, "temperature": 0, "max_tokens": 1024,
                        "thinking": {"type": "disabled"}, "response_format": {"type": "json_object"},
                        "messages": [{"role": "system", "content": REQUEST.prompt},
                                     {"role": "user", "content": '{"entity":"S001"}'}]}
        return httpx.Response(200, json=respond())

    result = generate(handle, permit)
    assert result.value == Response(result=1)
    assert result.usage == provider.Usage(100, 10, 20)
    assert permit.settlement[0:2] == (result.usage, None)
    assert result.metadata == permit.settlement[2]["metadata"]
    assert result.metadata["fingerprint"] == "fp_123"
    assert "MUST NEVER BE RETAINED" not in str(permit.settlement)
    assert REQUEST.input_estimate > len(REQUEST.body)


@pytest.mark.parametrize(("content", "finish", "code"), [
    ("   ", "stop", "model_invalid_json"),
    ('{"result":1,"result":2}', "stop", "model_invalid_json"),
    ('{"result":1e999}', "stop", "model_invalid_json"),
    ('{"result":' + "[" * 40 + "0" + "]" * 40 + "}", "stop", "model_invalid_json"),
    ('{"result":"1"}', "stop", "model_invalid_schema"),
    ('{"result":1,"extra":1}', "stop", "model_invalid_schema"),
    ('{"result":1}', "length", "model_truncated"),
    ('{"result":1}', "tool_calls", "model_invalid_json"),
])
def test_invalid_output_still_settles_legitimate_usage(content, finish, code):
    permit = Permit()
    with pytest.raises(provider.ProviderError, match=code) as error:
        generate(lambda _: httpx.Response(200, json=respond(content, finish)), permit)
    assert error.value.retryable
    assert permit.settlement[:2] == (provider.Usage(100, 10, 20), code)


def test_bad_usage_and_multiple_choices():
    permit = Permit()
    with pytest.raises(provider.ProviderError, match="model_usage_invalid"):
        generate(lambda _: httpx.Response(200, json=respond(usage=USAGE | {"total_tokens": 1})), permit)
    assert permit.settlement[:2] == (None, "model_usage_invalid")
    permit = Permit()
    with pytest.raises(provider.ProviderError, match="model_invalid_json"):
        generate(lambda _: httpx.Response(200, json=respond(choices=respond()["choices"] * 2)), permit)
    assert permit.settlement[:2] == (provider.Usage(100, 10, 20), "model_invalid_json")


@pytest.mark.parametrize(("status", "code", "retryable"), [
    (400, "provider_bad_request", False), (401, "provider_unauthorized", False),
    (402, "provider_insufficient_balance", False), (429, "provider_rate_limited", True),
    (502, "provider_unavailable", True), (307, "provider_http_error", False),
])
def test_http_errors_are_bounded_to_one_physical_request(status, code, retryable):
    permit = Permit()
    seen = []

    def handle(request):
        seen.append(str(request.url))
        return httpx.Response(status, headers={"Retry-After": "4", "Location": "https://example.invalid/"})

    with pytest.raises(provider.ProviderError, match=code) as error:
        generate(handle, permit)
    assert len(seen) == 1
    assert error.value.retryable is retryable
    assert error.value.retry_after == (4 if retryable else 0)
    assert permit.settlement[:2] == (None, code)


def test_timeout_limit_and_key_gate():
    async def slow(_):
        await asyncio.sleep(0.2)

    cases = [(slow, Permit(0.01), "provider_timeout"),
             (lambda _: httpx.Response(200, content=b"a" * (provider.MAX_RESPONSE_BYTES + 1)),
              Permit(), "model_response_limit")]
    for handler, permit, code in cases:
        with pytest.raises(provider.ProviderError, match=code):
            generate(handler, permit)
        assert permit.settlement[:2] == (None, code)
    permit = Permit()
    with pytest.raises(provider.ProviderError, match="credentials_unavailable"):
        generate(lambda _: pytest.fail("no accepted request expected"), permit, key="key\nsecret")
    assert not permit.begun
