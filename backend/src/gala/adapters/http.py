"""Fixed loopback routes and a shared deadline, concurrency and response budget."""

import asyncio
import json
import zlib
from datetime import datetime, timezone
from decimal import Decimal
from email.utils import parsedate_to_datetime
from urllib.parse import urlsplit

import httpx

DEFAULT_ENDPOINTS = {
    "prometheus": "http://127.0.0.1:9090",
    "opensearch": "http://127.0.0.1:9200",
    "jaeger": "http://127.0.0.1:8080/jaeger/ui/api/v3",
}
MAX_RESPONSE_BYTES = 50 * 1024 * 1024
IO_TIMEOUT = 10
READ_CHUNK = 64 * 1024


class SourceError(Exception):
    def __init__(self, code: str, *, status: int | None = None):
        super().__init__(code)
        self.code = code
        self.status = status


def validate_endpoint(source: str, value: str) -> str:
    if source not in DEFAULT_ENDPOINTS or not isinstance(value, str):
        raise ValueError("Unknown source or invalid endpoint")
    canonical = DEFAULT_ENDPOINTS[source]
    value = value.removesuffix("/")
    if value not in (canonical, canonical.replace("127.0.0.1", "[::1]")):
        raise ValueError(f"{source} must use its fixed loopback HTTP endpoint")
    return value


def _constant(value):
    raise ValueError("Nonfinite JSON constant")


def _retry_seconds(value: str | None) -> float:
    if value is None:
        return 0
    try:
        if value.isascii() and value.isdecimal():
            return float(value)
        at = parsedate_to_datetime(value)
        return max(0.0, (at - datetime.now(timezone.utc)).total_seconds())
    except (ValueError, TypeError, OverflowError):
        return 0


class BoundedHTTP:
    def __init__(self, endpoints=None, *, deadline=None, response_limit=MAX_RESPONSE_BYTES,
                 transport=None):
        if endpoints is None:
            endpoints = DEFAULT_ENDPOINTS
        if set(endpoints) != set(DEFAULT_ENDPOINTS):
            raise ValueError("Endpoints must specify Prometheus, OpenSearch and Jaeger")
        self.endpoints = {name: validate_endpoint(name, value) for name, value in endpoints.items()}
        self.deadline = deadline
        if type(response_limit) is not int or not 0 < response_limit <= MAX_RESPONSE_BYTES:
            raise ValueError("Invalid response limit")
        normal = response_limit * 2 // 5
        self.capacity = {"baseline": normal, "anomaly": response_limit - normal}
        self.used = dict.fromkeys(self.capacity, 0)
        self.slots = asyncio.Semaphore(2)
        self.client = httpx.AsyncClient(
            timeout=IO_TIMEOUT, follow_redirects=False, trust_env=False, transport=transport,
            headers={"Accept": "application/json", "Accept-Encoding": "identity"},
            limits=httpx.Limits(max_connections=2, max_keepalive_connections=2),
        )

    async def __aenter__(self):
        if self.deadline is None:
            self.deadline = asyncio.get_running_loop().time() + 240
        await self.client.__aenter__()
        return self

    async def __aexit__(self, *exc):
        return await self.client.__aexit__(*exc)

    def remaining(self, segment: str) -> int:
        return self.capacity[segment] - self.used[segment]

    async def request(self, source: str, path: str, *, method="GET", segment="baseline",
                      params=None, body=None, allow_status=()) -> dict:
        parsed = urlsplit(path)
        if (not path.startswith("/") or path.startswith("//") or parsed.scheme
                or parsed.netloc or any(character in path for character in "?#%\\")
                or any(part in (".", "..") for part in parsed.path.split("/"))
                or any(ord(character) < 33 for character in path)
                or method not in {"GET", "POST", "DELETE"}):
            raise ValueError("Invalid adapter HTTP path or method")
        loop = asyncio.get_running_loop()
        for attempt in range(2):
            if loop.time() >= self.deadline:
                raise SourceError("deadline")
            delay = 0.0
            try:
                async with asyncio.timeout_at(self.deadline), self.slots:
                    if not self.remaining(segment):
                        raise SourceError("response_budget")
                    async with self.client.stream(
                        method, self.endpoints[source] + path, params=params, json=body,
                    ) as response:
                        status = response.status_code
                        if 200 <= status < 300 or status in allow_status:
                            return await self._read(response, segment)
                        elif attempt == 0 and (status == 429 or 500 <= status <= 599):
                            delay = _retry_seconds(response.headers.get("Retry-After"))
                        else:
                            raise SourceError(f"http_{status}", status=status)
            except TimeoutError as error:
                raise SourceError("deadline") from error
            except httpx.TransportError as error:
                if attempt:
                    raise SourceError("transport") from error
            if loop.time() + delay >= self.deadline:
                raise SourceError("deadline")
            await asyncio.sleep(delay)
        raise SourceError("transport")

    async def _read(self, response: httpx.Response, segment: str) -> dict:
        encoding = response.headers.get("Content-Encoding", "identity").lower()
        if encoding not in {"identity", "gzip"}:
            raise SourceError("unsupported_content_encoding")
        decoder = zlib.decompressobj(16 + zlib.MAX_WBITS) if encoding == "gzip" else None
        content = bytearray()

        def append(chunk):
            available = self.remaining(segment)
            self.used[segment] += min(available, len(chunk))
            if len(chunk) > available:
                raise SourceError("response_budget")
            content.extend(chunk)

        try:
            if response.is_stream_consumed:
                # Mock transports may provide a response that HTTPX already decoded.
                append(response.content)
            else:
                async for chunk in response.aiter_raw():
                    if decoder:
                        while chunk:
                            append(decoder.decompress(chunk, min(READ_CHUNK, self.remaining(segment) + 1)))
                            chunk = decoder.unconsumed_tail
                            if decoder.unused_data:
                                raise SourceError("invalid_compressed_response")
                    else:
                        append(chunk)
                if decoder and not decoder.eof:
                    raise SourceError("invalid_compressed_response")
            value = json.loads(content, parse_float=Decimal, parse_constant=_constant)
        except (zlib.error, UnicodeError, ValueError, RecursionError) as error:
            raise SourceError("invalid_json") from error
        if not isinstance(value, dict):
            raise SourceError("invalid_response")
        return value
