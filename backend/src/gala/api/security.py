"""Loopback request policy and bounded ASGI body handling."""
from hmac import compare_digest
import time
from uuid import uuid4

from starlette.responses import JSONResponse

from ..storage.db import log_event

CSP = ("default-src 'none'; script-src 'self'; style-src 'self' 'unsafe-inline'; "
       "img-src 'self' data:; connect-src 'self'; font-src 'self'; "
       "frame-ancestors 'none'; base-uri 'none'; form-action 'self'")


def error(request_id, code, status, details=None):
    return JSONResponse({"code": code, "message": code, "request_id": request_id,
                         "retryable": status == 503, "details": details or {}}, status_code=status)


class LocalOnly:
    def __init__(self, app, config):
        self.app = app
        self.config = config

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        ticket = uuid4().hex
        started = time.monotonic()
        scope.setdefault("state", {})["request_id"] = ticket
        path = scope["path"]
        api = path.startswith("/api/")
        webhook = path == "/api/v1/webhooks/alertmanager"
        headers = scope.get("headers", [])
        origin = [value.decode("latin1") for key, value in headers if key == b"origin"]
        host = [value.decode("latin1") for key, value in headers if key == b"host"]
        allowed_hosts = {f"{name}:{self.config.port}" for name in ("127.0.0.1", "localhost")}
        if self.config.development:
            allowed_hosts.add("127.0.0.1:5173")
        allowed = {"http://" + host[0]} if len(host) == 1 else set()
        if self.config.development:
            allowed.add("http://127.0.0.1:5173")

        async def reply(message):
            if message["type"] == "http.response.start":
                if api:
                    log_event(request_id=ticket, http_status=message["status"],
                              elapsed_seconds=round(time.monotonic() - started, 5))
                message["headers"] = [*message.get("headers", []),
                                      (b"x-request-id", ticket.encode()),
                                      (b"content-security-policy", CSP.encode()),
                                      (b"x-content-type-options", b"nosniff"),
                                      (b"x-frame-options", b"DENY")]
                if api:
                    message["headers"].append((b"cache-control", b"no-store"))
            await send(message)

        async def deny(code, status):
            await error(ticket, code, status)(scope, receive, reply)

        if len(host) != 1 or host[0] not in allowed_hosts:
            return await deny("host_denied", 403)
        if api:
            client = scope.get("client")
            if client and client[0] not in ("127.0.0.1", "::1", "testclient"):
                return await deny("local_client_required", 403)
            cross_site = any(key == b"sec-fetch-site" and value == b"cross-site" for key, value in headers)
            if webhook:
                tokens = [value for key, value in headers if key == b"authorization"]
                token = self.config.webhook_token
                if origin or cross_site or not token or len(tokens) != 1 or not compare_digest(
                        tokens[0], b"Bearer " + token.encode()) or scope.get("query_string"):
                    return await deny("webhook_unauthorized", 401)
            elif (cross_site or len(origin) > 1 or (origin and origin[0] not in allowed)
                  or (scope["method"] in ("POST", "PUT", "PATCH", "DELETE") and not origin)):
                return await deny("origin_denied", 403)
            if scope["method"] in ("POST", "PUT", "PATCH", "DELETE"):
                budget = 1024**2 if webhook else 65536
                body = bytearray()
                while True:
                    message = await receive()
                    if message["type"] == "http.disconnect":
                        return
                    chunk = message.get("body", b"")
                    if len(chunk) > budget - len(body):
                        return await deny("body_too_large", 413)
                    body.extend(chunk)
                    if not message.get("more_body"):
                        break
                original = receive
                sent = False

                async def bounded_receive():
                    nonlocal sent
                    if not sent:
                        sent = True
                        return {"type": "http.request", "body": bytes(body), "more_body": False}
                    return await original()

                receive = bounded_receive
        await self.app(scope, receive, reply)
