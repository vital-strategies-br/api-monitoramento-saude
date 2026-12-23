import logging
import sys
import time
import uuid
from collections.abc import Awaitable, Callable
from typing import Any

import orjson
from fastapi import Request
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.responses import Response


def log_event(logger: logging.Logger, level: int, event: str, *, exc_info: bool = False, **fields: Any) -> None:
    """One structured log line: a JSON object with `event` first.

    Values that are not JSON types (UUID, datetime...) are written as text. Callers
    must never pass personal data (names, CPF, CNS, record text) or secrets.
    """
    if logger.isEnabledFor(level):
        line = orjson.dumps({"event": event, **fields}, default=str).decode()
        logger.log(level, line, exc_info=exc_info)


# Routes whose query string carries personal data (the management query takes the
# CPF there, contract ch. 6): it never reaches a log line.
SENSITIVE_QUERY_PATHS = ("/api/v1/alertas",)
MASK = "***"


def mask_sensitive_query(target: str) -> str:
    """Path (or HTTP request line) with the query string masked on sensitive routes."""
    method, sep, rest = target.partition(" ") if " " in target else ("", "", target)
    url, space, version = rest.partition(" ")
    path, question, _ = url.partition("?")
    if question and path.rstrip("/") in SENSITIVE_QUERY_PATHS:
        url = f"{path}?{MASK}"
    return f"{method}{sep}{url}{space}{version}"


class SensitiveQueryFilter(logging.Filter):
    """Masks sensitive query strings in uvicorn's and gunicorn's access logs."""

    def filter(self, record: logging.LogRecord) -> bool:
        args = record.args
        if isinstance(args, tuple) and len(args) >= 3 and isinstance(args[2], str):
            # uvicorn.access: (client, method, full_path, http_version, status)
            record.args = (*args[:2], mask_sensitive_query(args[2]), *args[3:])
        elif isinstance(args, dict):
            # gunicorn.access atoms: r = request line, q = query string, U = path
            atoms = dict(args)
            if isinstance(atoms.get("r"), str):
                atoms["r"] = mask_sensitive_query(atoms["r"])
            if atoms.get("q") and str(atoms.get("U", "")).rstrip("/") in SENSITIVE_QUERY_PATHS:
                atoms["q"] = MASK
            record.args = atoms
        return True


def configure_logging(level: str = "INFO") -> None:
    logging.basicConfig(
        level=getattr(logging, level.upper(), logging.INFO),
        handlers=[logging.StreamHandler(sys.stdout)],
    )
    for name in ("uvicorn.access", "gunicorn.access"):
        access = logging.getLogger(name)
        if not any(isinstance(f, SensitiveQueryFilter) for f in access.filters):
            access.addFilter(SensitiveQueryFilter())


logger = logging.getLogger("app.request")


class RequestLoggingMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request: Request, call_next: Callable[[Request], Awaitable[Response]]) -> Response:
        request_id = request.headers.get("X-Request-Id") or str(uuid.uuid4())
        start = time.perf_counter()

        try:
            response = await call_next(request)
        except Exception:
            logger.exception(
                orjson.dumps(
                    {
                        "event": "error",
                        "request_id": request_id,
                        "method": request.method,
                        "path": request.url.path,
                    }
                ).decode()
            )
            raise

        duration_ms = (time.perf_counter() - start) * 1000.0
        response.headers["X-Request-Id"] = request_id
        if request.url.path.rstrip("/") in SENSITIVE_QUERY_PATHS:
            # The URL carries the CPF: no response to it may be cached (contract ch. 6),
            # errors from authentication or the rate limit included.
            response.headers["Cache-Control"] = "no-store"

        logger.info(
            orjson.dumps(
                {
                    "event": "request",
                    "request_id": request_id,
                    "method": request.method,
                    "path": request.url.path,
                    "status_code": response.status_code,
                    "duration_ms": round(duration_ms, 2),
                }
            ).decode()
        )
        return response
