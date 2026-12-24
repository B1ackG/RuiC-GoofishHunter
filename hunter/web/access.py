"""Local single-user access, with mandatory authentication for remote listeners."""
import base64
import os
import secrets
from urllib.parse import urlsplit

from starlette.requests import Request
from starlette.responses import JSONResponse

from hunter.config import RUNTIME

LOCAL = {"127.0.0.1", "::1", "localhost"}


class AccessControl:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        request = Request(scope)
        headers = request.headers
        host = headers.get("host", "").lower()
        origin = headers.get("origin")
        password = os.getenv("HUNTER_WEB_PASSWORD", "")
        local_only = RUNTIME.host.lower() in LOCAL
        peer = request.client.host if request.client else ""
        allowed = LOCAL | {RUNTIME.host.lower()}
        allowed.update(v.strip().lower() for v in os.getenv("HUNTER_ALLOWED_HOSTS", "").split(",") if v.strip())
        try:
            parsed = urlsplit("//" + host)
            valid = (parsed.hostname in allowed and parsed.username is None and
                     not (parsed.path or parsed.query or parsed.fragment) and parsed.port != 0)
        except ValueError:
            valid = False

        response = None
        if not valid or len(headers.getlist("host")) != 1:
            response = JSONResponse({"detail": "Host 未获允许"}, 403)
        elif (origin is not None and origin.lower() not in {"http://" + host, "https://" + host}
              or headers.get("sec-fetch-site") == "cross-site" and request.method != "GET"):
            response = JSONResponse({"detail": "拒绝跨站访问"}, 403)
        elif not local_only and len(password) < 16:
            response = JSONResponse({"detail": "远程监听需要至少 16 位 HUNTER_WEB_PASSWORD"}, 503)
        elif not password and peer not in LOCAL:
            response = JSONResponse({"detail": "仅限本机访问"}, 403)
        elif password:
            expected = b"Basic " + base64.b64encode(("hunter:" + password).encode())
            if not secrets.compare_digest(headers.get("authorization", "").encode(), expected):
                response = JSONResponse({"detail": "请登录"}, 401, headers={
                    "WWW-Authenticate": 'Basic realm="Hunter", charset="UTF-8"'})
        if response is not None:
            return await response(scope, receive, send)

        async def secure_send(message):
            if message["type"] == "http.response.start":
                message["headers"].extend([(b"x-frame-options", b"DENY"),
                                           (b"x-content-type-options", b"nosniff"),
                                           (b"referrer-policy", b"no-referrer")])
                if scope["path"].startswith("/api/"):
                    message["headers"].append((b"cache-control", b"no-store"))
            await send(message)

        return await self.app(scope, receive, secure_send)
