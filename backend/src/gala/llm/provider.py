"""One bounded, structured DeepSeek request per committed ledger permit."""
import asyncio
from dataclasses import dataclass, field
import hashlib
import json
import math
import re
import ssl
import time
from typing import Literal

import httpx
from pydantic import BaseModel, ConfigDict, ValidationError

from ..adapters.http import _retry_seconds
from ..app_config import MODEL_NAME

ENDPOINT = "https://api.deepseek.com/chat/completions"
MAX_RESPONSE_BYTES = 256 * 1024
MAX_INPUT = 6000
MAX_OUTPUT = 1024
PHASE_OFFSETS = {"consolidation": 95, "investigation": 95, "synthesis": 50, "remediation": 5}
RETRYABLE_ERRORS = frozenset({"model_invalid_json", "model_invalid_schema", "model_truncated",
                              "provider_rate_limited", "provider_unavailable", "provider_transport",
                              "provider_timeout"})
HARD_ERRORS = frozenset({"provider_bad_request", "provider_unauthorized", "provider_insufficient_balance",
                         "credentials_unavailable", "provider_tls"})


class ProviderError(Exception):
    def __init__(self, code: str, retry_after: float = 0):
        super().__init__(code)
        self.code = code
        self.retry_after = retry_after
        self.retryable = code in RETRYABLE_ERRORS


def _json_bytes(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), sort_keys=True,
                      allow_nan=False).encode("utf-8")


@dataclass(frozen=True)
class Request:
    phase: str
    prompt: str = field(repr=False)
    payload: dict = field(repr=False)
    max_output: int = MAX_OUTPUT
    body: bytes = field(init=False, repr=False)

    def __post_init__(self):
        if (self.phase not in PHASE_OFFSETS or not isinstance(self.prompt, str) or not self.prompt.strip()
                or not isinstance(self.payload, dict) or type(self.max_output) is not int
                or not 1 <= self.max_output <= MAX_OUTPUT):
            raise ValueError("invalid_model_request")
        object.__setattr__(self, "body", _json_bytes({
            "model": MODEL_NAME, "stream": False, "temperature": 0, "max_tokens": self.max_output,
            "thinking": {"type": "disabled"}, "response_format": {"type": "json_object"},
            "messages": [{"role": "system", "content": self.prompt},
                         {"role": "user", "content": _json_bytes(self.payload).decode("utf-8")}],
        }))

    @property
    def input_estimate(self):
        return len(self.body) + 128

    @property
    def digest(self):
        return hashlib.sha256(self.body).hexdigest()


class ProbeResponse(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    result: Literal["ok"]


def probe_request():
    return Request("consolidation", 'Return exactly the JSON object {"result":"ok"}.',
                   {"operation": "synthetic_model_probe"}, max_output=128)


@dataclass(frozen=True)
class Usage:
    input_tokens: int
    output_tokens: int
    cached_input_tokens: int | None


@dataclass(frozen=True)
class Result:
    value: object
    usage: Usage
    metadata: dict


def valid_key(value):
    return isinstance(value, str) and re.fullmatch(r"[!-~]{1,512}", value) is not None


def _unique(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON key")
        result[key] = value
    return result


def _finite(value):
    number = float(value)
    if not math.isfinite(number):
        raise ValueError("nonfinite JSON number")
    return number


def _object(value):
    decoded = json.loads(value, object_pairs_hook=_unique, parse_float=_finite, parse_constant=_finite)
    if not isinstance(decoded, dict):
        raise ValueError("expected JSON object")
    stack = [(decoded, 0)]
    while stack:
        item, depth = stack.pop()
        if depth > 32:
            raise ValueError("JSON nesting limit")
        if isinstance(item, (dict, list)):
            stack.extend((child, depth + 1) for child in (item.values() if isinstance(item, dict) else item))
    return decoded


def _usage(data):
    if not isinstance(data, dict):
        raise ValueError("invalid model usage")
    counts = [data.get(name) for name in ("prompt_tokens", "completion_tokens", "total_tokens")]
    if any(type(count) is not int or not 0 <= count <= 100_000_000 for count in counts):
        raise ValueError("invalid model usage")
    prompt, completion, total = counts
    if prompt == 0 or prompt + completion != total:
        raise ValueError("invalid model usage")
    split_keys = ("prompt_cache_hit_tokens", "prompt_cache_miss_tokens")
    cached = None
    if any(key in data for key in split_keys):
        cached, uncached = (data.get(key) for key in split_keys)
        if (type(cached) is not int or type(uncached) is not int or min(cached, uncached) < 0
                or cached + uncached != prompt):
            raise ValueError("invalid model cache usage")
    return Usage(prompt, completion, cached)


def _identifier(value):
    if isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9_.:-]{1,128}", value):
        return value
    return None


def _status_error(status, retry_header):
    code = {400: "provider_bad_request", 401: "provider_unauthorized", 402: "provider_insufficient_balance",
            429: "provider_rate_limited"}.get(status, "provider_http_error")
    if 500 <= status <= 599:
        code = "provider_unavailable"
    delay = max(0.5, _retry_seconds(retry_header)) if code in RETRYABLE_ERRORS else 0
    return ProviderError(code, delay)


async def _response_bytes(response):
    if response.headers.get("Content-Encoding", "identity").lower() != "identity":
        raise ProviderError("model_invalid_response")
    if response.is_stream_consumed:
        if len(response.content) > MAX_RESPONSE_BYTES:
            raise ProviderError("model_response_limit")
        return response.content
    content = bytearray()
    async for chunk in response.aiter_raw(chunk_size=16384):
        if len(content) + len(chunk) > MAX_RESPONSE_BYTES:
            raise ProviderError("model_response_limit")
        content.extend(chunk)
    return content


def _validate_choice(outer, response_schema):
    choices = outer.get("choices")
    if not isinstance(choices, list) or len(choices) != 1 or not isinstance(choices[0], dict):
        raise ProviderError("model_invalid_json")
    choice = choices[0]
    if choice.get("finish_reason") == "length":
        raise ProviderError("model_truncated")
    message = choice.get("message")
    if (choice.get("finish_reason") != "stop" or not isinstance(message, dict)
            or message.get("role") != "assistant" or message.get("tool_calls") or message.get("function_call")):
        raise ProviderError("model_invalid_json")
    content = message.get("content")
    if not isinstance(content, str) or not content.strip():
        raise ProviderError("model_invalid_json")
    try:
        _object(content)
    except (ValueError, RecursionError, UnicodeError):
        raise ProviderError("model_invalid_json") from None
    try:
        return response_schema.model_validate_json(content, strict=True)
    except (ValidationError, ValueError, RecursionError, UnicodeError):
        raise ProviderError("model_invalid_schema") from None


def _transport_code(error):
    cause = error
    while cause is not None:
        if isinstance(cause, ssl.SSLError):
            return "provider_tls"
        cause = cause.__cause__
    return "provider_transport"


async def generate_json(request, response_schema, permit, *, key, transport=None):
    """Settle legal usage even if output is rejected. Callers explicitly reserve any retry."""
    started = time.monotonic()
    usage = None
    failure = None
    dispatched = False
    metadata = {"request_model": MODEL_NAME, "prompt_hash": hashlib.sha256(request.prompt.encode()).hexdigest(),
                "schema_hash": hashlib.sha256(_json_bytes(response_schema.model_json_schema())).hexdigest()}
    try:
        if not valid_key(key):
            raise ProviderError("credentials_unavailable")
        if request.input_estimate > MAX_INPUT:
            raise ProviderError("model_input_limit")
        deadline = permit.begin(request.phase, request.input_estimate, request.max_output, request_hash=request.digest)
        dispatched = True
        remaining = min(45, deadline - time.monotonic())
        if remaining <= 0:
            raise ProviderError("provider_timeout", 0.5)
        loop_deadline = asyncio.get_running_loop().time() + remaining
        transport = transport if transport is not None else httpx.AsyncHTTPTransport(
            verify=True, retries=0, trust_env=False)
        async with asyncio.timeout_at(loop_deadline), httpx.AsyncClient(
                timeout=remaining, follow_redirects=False, trust_env=False, transport=transport,
                headers={"Accept": "application/json", "Accept-Encoding": "identity",
                         "Authorization": "Bearer " + key, "Content-Type": "application/json"}) as client:
            if time.monotonic() >= deadline:
                raise ProviderError("provider_timeout", 0.5)
            async with client.stream("POST", ENDPOINT, content=request.body) as response:
                status = response.status_code
                if (request_id := _identifier(response.headers.get("x-request-id"))) is not None:
                    metadata["request_id"] = request_id
                status_error = None if status == 200 else _status_error(status, response.headers.get("Retry-After"))
                try:
                    outer = _object((await _response_bytes(response)).decode("utf-8"))
                except (ValueError, RecursionError, UnicodeError, ProviderError) as exc:
                    if status_error is not None:
                        raise status_error from None
                    if isinstance(exc, ProviderError):
                        raise
                    raise ProviderError("model_invalid_json") from None
                for field_name, value in (("response_model", outer.get("model")), ("request_id", outer.get("id")),
                                          ("fingerprint", outer.get("system_fingerprint"))):
                    if (identifier := _identifier(value)) is not None:
                        metadata[field_name] = identifier
                try:
                    usage = _usage(outer.get("usage"))
                except ValueError:
                    raise status_error or ProviderError("model_usage_invalid") from None
                if status_error is not None:
                    raise status_error
                if "response_model" not in metadata:
                    raise ProviderError("model_invalid_response")
                value = _validate_choice(outer, response_schema)
                if time.monotonic() >= deadline:
                    raise ProviderError("provider_timeout", 0.5)
                return Result(value, usage, metadata)
    except ProviderError as exc:
        failure = exc
        raise
    except (TimeoutError, httpx.TimeoutException):
        failure = ProviderError("provider_timeout", 0.5)
        raise failure from None
    except httpx.TransportError as exc:
        failure = ProviderError(_transport_code(exc), 0.5)
        raise failure from None
    finally:
        if dispatched:
            error = permit.settle(usage, failure.code if failure else None, int((time.monotonic() - started) * 1000),
                                  retry_after=failure.retry_after if failure else 0, metadata=metadata)
            if error == "model_release_changed" and failure is None:
                raise ProviderError(error)
