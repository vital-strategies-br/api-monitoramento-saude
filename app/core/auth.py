"""Authentication of every non-public route (Vital spec 9.1).

Layers, in order: API key, source IP allowed for that key, then X-Timestamp and
X-Signature (HMAC-SHA256) when HMAC is on. There is no origin rule and no CORS:
only Pitang's backend calls the API.

Every rejection is logged with the key's fingerprint (never the key) and the
path (never the query string). Several rejections in a row from the same key
log an ERROR that monitoring turns into a notice to the Vital team.
"""

import hashlib
import hmac
import logging
import time
from http import HTTPStatus
from typing import Any, Iterable, Optional

from starlette.middleware.base import BaseHTTPMiddleware, RequestResponseEndpoint
from starlette.requests import Request
from starlette.responses import Response

from app.core import messages
from app.core.config import settings
from app.core.logging import log_event
from app.utils.http import api_key_fingerprint, client_ip, error_response, is_public_request
from app.utils.text import sha256_hex

logger = logging.getLogger("app.auth")

NO_KEY = "sem_chave"


def _normalize_timestamp(ts_raw: str) -> Optional[int]:
    try:
        ts_int = int(ts_raw)
    except Exception:
        return None

    # heuristic: ms timestamps are usually >= 1e12
    if ts_int >= 1_000_000_000_000:
        ts_int = ts_int // 1000
    return ts_int


def _build_signing_string(request: Request, ts_seconds: int, body_hash_hex: str) -> str:
    query = request.url.query
    path = request.url.path
    method = request.method.upper()

    return "\n".join([str(ts_seconds), method, path, query, body_hash_hex])


def _compute_hmac_hex(secret: str, signing_string: str) -> str:
    mac = hmac.new(secret.encode("utf-8"), signing_string.encode("utf-8"), hashlib.sha256)
    return mac.hexdigest()


class RejectionTracker:
    """Counts consecutive rejections per key, in process memory (like the rate limit)."""

    MAX_TRACKED = 10_000  # bounds memory when callers send many random keys

    def __init__(self) -> None:
        self._counts: dict[str, int] = {}

    def rejected(self, client: str) -> int:
        if len(self._counts) >= self.MAX_TRACKED and client not in self._counts:
            self._counts.clear()
        self._counts[client] = self._counts.get(client, 0) + 1
        return self._counts[client]

    def accepted(self, client: str) -> None:
        self._counts.pop(client, None)

    def reset(self) -> None:
        self._counts.clear()


rejections = RejectionTracker()


class ApiAuthMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request: Request, call_next: RequestResponseEndpoint) -> Response:
        if is_public_request(request.method, request.url.path):
            return await call_next(request)

        api_key = request.headers.get("x-api-key")
        valid_keys: Iterable[str] = settings.api_keys_list()
        if not api_key or api_key not in valid_keys:
            return self._reject(request, api_key, HTTPStatus.UNAUTHORIZED, messages.UNAUTHORIZED, "api_key_invalida")

        if not settings.ip_allowed(api_key, client_ip(request.scope)):
            return self._reject(request, api_key, HTTPStatus.FORBIDDEN, messages.IP_NOT_ALLOWED, "ip_nao_permitido")

        if settings.hmac_required:
            refusal = await self._check_signature(request)
            if refusal is not None:
                return self._reject(request, api_key, HTTPStatus.UNAUTHORIZED, *refusal)

        rejections.accepted(api_key_fingerprint(api_key))
        return await call_next(request)

    @staticmethod
    async def _check_signature(request: Request) -> tuple[str, str] | None:
        """(message, log reason) when X-Timestamp or X-Signature is refused, else None."""
        ts_raw = request.headers.get("x-timestamp")
        ts_seconds = _normalize_timestamp(ts_raw) if ts_raw else None
        if ts_seconds is None:
            return messages.TIMESTAMP_INVALID, "timestamp_invalido"

        if abs(int(time.time()) - ts_seconds) > settings.TIMESTAMP_TOLERANCE_SECONDS:
            return messages.TIMESTAMP_STALE, "timestamp_expirado"

        signature = request.headers.get("x-signature")
        if not signature or not settings.API_SECRET:
            return messages.SIGNATURE_MISSING, "assinatura_ausente"

        body_hash = sha256_hex(await request.body())
        expected = _compute_hmac_hex(settings.API_SECRET, _build_signing_string(request, ts_seconds, body_hash))
        if not hmac.compare_digest(signature, expected):
            return messages.SIGNATURE_INVALID, "assinatura_invalida"
        return None

    @staticmethod
    def _reject(request: Request, api_key: str | None, status: HTTPStatus, message: str, reason: str) -> Response:
        client = api_key_fingerprint(api_key) if api_key else NO_KEY
        ip = client_ip(request.scope)
        details: dict[str, Any] = {"motivo": reason, "status": int(status), "cliente": client, "ip": ip,
                   "method": request.method, "path": request.url.path}
        log_event(logger, logging.WARNING, "acesso_rejeitado", **details)
        count = rejections.rejected(client)
        if count % settings.AUTH_REJECTION_ALERT_THRESHOLD == 0:
            log_event(logger, logging.ERROR, "rejeicoes_consecutivas", **details, quantidade=count)
        return error_response(status, message)
