# app/presentation/http/middleware.py
"""Ограничение HTTP body до multipart parsing и единые browser security headers."""

import asyncio
import json
import logging

from starlette.exceptions import HTTPException
from starlette.responses import JSONResponse


class SecurityMiddleware:
    """Ограничивает Content-Length и chunked upload; заголовки не содержат секретов."""

    def __init__(
        self,
        app,
        max_bytes: int,
        upload_timeout: int,
        upload_idle_timeout: int,
        json_max_bytes: int = 4 * 1024 * 1024,
    ) -> None:
        """Фиксирует отдельные бюджеты multipart и остальных HTTP body."""
        self.app, self.max_bytes = app, max_bytes
        self.upload_timeout = upload_timeout
        self.upload_idle_timeout = upload_idle_timeout
        self.json_max_bytes = json_max_bytes

    async def __call__(self, scope, receive, send) -> None:
        """Защищает HTTP, сохраняя ASGI streaming и отказ до чтения oversized payload."""
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        count = 0
        headers = dict(scope["headers"])
        file_upload = (
            scope["method"] == "POST"
            and scope["path"].rstrip("/") in {"/api/v1/jobs", "/api/v1/uploads"}
            and headers.get(b"content-type", b"").lower().startswith(b"multipart/form-data")
        )
        body_limit = self.max_bytes if file_upload else min(self.max_bytes, self.json_max_bytes)
        try:
            length = int(headers.get(b"content-length", b"0"))
        except ValueError:
            length = body_limit + 1
        if length > body_limit:
            await JSONResponse(
                {"error": {"code": "upload_limit", "message": "Превышен размер запроса"}},
                status_code=413,
            )(scope, receive, send)
            return

        wait_remaining = self.upload_timeout
        body_complete = scope["method"] not in {"POST", "PUT", "PATCH"}
        loop = asyncio.get_running_loop()

        async def read_body():
            """Считает только ожидание данных от ASGI, исключая обработку полученных частей."""
            nonlocal wait_remaining, body_complete
            started = loop.time()
            idle_first = self.upload_idle_timeout < wait_remaining
            budget = min(wait_remaining, self.upload_idle_timeout)
            timeout = asyncio.timeout_at(started + budget)
            try:
                async with timeout:
                    while True:
                        message = await receive()
                        if message.get("body") or not message.get("more_body"):
                            break
            except TimeoutError as exc:
                if not timeout.expired():
                    raise
                logging.getLogger("intake").warning(
                    json.dumps(
                        {
                            "event": "upload_timeout",
                            "reason": "idle" if idle_first else "total",
                            "body": "multipart" if file_upload else "other",
                            "received_bytes": count,
                            "declared_bytes": length if b"content-length" in headers else None,
                        }
                    )
                )
                detail = (
                    "Передача прервалась: сервер перестал получать данные"
                    if idle_first
                    else "Передача заняла слишком много времени"
                )
                raise HTTPException(status_code=408, detail=detail) from exc
            wait_remaining -= loop.time() - started
            body_complete = not message.get("more_body", False)
            return message

        async def limited_receive():
            """Считает chunked body без доверия заголовку Content-Length."""
            nonlocal count
            message = await receive() if body_complete else await read_body()
            count += len(message.get("body", b""))
            if count > body_limit:
                raise HTTPException(status_code=413, detail="Превышен размер запроса")
            return message

        async def secured_send(message):
            """Добавляет CSP и no-store без логирования request URL/query."""
            if message["type"] == "http.response.start":
                token = scope.get("state", {}).get("renew_session_token")
                if token:
                    root = scope["app"].state.container
                    cookie = JSONResponse({})
                    cookie.set_cookie(
                        "intake_session",
                        token,
                        httponly=True,
                        samesite="strict",
                        secure=root.settings.cookie_secure,
                        max_age=root.settings.session_ttl_seconds,
                    )
                    message["headers"] = list(message["headers"]) + [
                        h for h in cookie.raw_headers if h[0] == b"set-cookie"
                    ]
                message["headers"] = list(message["headers"]) + [
                    (b"x-content-type-options", b"nosniff"),
                    (b"referrer-policy", b"no-referrer"),
                    (b"cache-control", b"no-store"),
                    (b"x-frame-options", b"DENY"),
                    (
                        b"content-security-policy",
                        b"default-src 'self'; script-src 'self'; "
                        b"style-src 'self'; img-src 'self' blob: data:; object-src 'self' blob:; "
                        b"frame-src 'self' blob:; connect-src 'self'; "
                        b"base-uri 'none'; frame-ancestors 'none'",
                    ),
                ]
            await send(message)

        await self.app(scope, limited_receive, secured_send)
