"""Origin of calls (Vital spec 9.1): key, source IP per key, no CORS, logged rejections."""

import hashlib
import hmac
import json
import logging
import time

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from app.core import messages
from app.core.config import Settings, settings
from app.main import app
from app.utils.http import api_key_fingerprint

API_KEY = "test-api-key"
OTHER_KEY = "other-key"
SECRET = "test-secret"
PITANG_IP = "203.0.113.10"
# Any authenticated route works: the middleware answers before the route runs.
PATH = "/api/v1/alertas/exibicao"


@pytest.fixture(autouse=True)
def keys(monkeypatch):
    monkeypatch.setattr(settings, "API_KEYS", f"{API_KEY},{OTHER_KEY}")
    monkeypatch.setattr(settings, "API_SECRET", SECRET)
    monkeypatch.setattr(settings, "REQUIRE_HMAC", False)


def client_from(ip: str) -> TestClient:
    return TestClient(app, raise_server_exceptions=False, client=(ip, 50000))


def call(client: TestClient, key: str | None = API_KEY, **headers: str):
    # An invalid body: a call that passes authentication ends in 422, never touching the database.
    return client.post(PATH, json={}, headers={**({"X-API-Key": key} if key else {}), **headers})


def auth_log(caplog) -> list[dict]:
    return [json.loads(r.getMessage()) for r in caplog.records if r.name == "app.auth"]


# --- 1. source IP allowed per key ------------------------------------------------------------

def test_key_with_ip_list_is_accepted_only_from_those_ips(monkeypatch, caplog):
    monkeypatch.setattr(settings, "API_KEY_ALLOWED_IPS", {API_KEY: [PITANG_IP, "10.20.0.0/16"]})
    caplog.set_level(logging.WARNING, logger="app.auth")

    assert call(client_from(PITANG_IP)).status_code == 422          # authenticated
    assert call(client_from("10.20.30.40")).status_code == 422       # inside the CIDR
    refused = call(client_from("198.51.100.7"))
    assert (refused.status_code, refused.json()) == (403, {"detail": messages.IP_NOT_ALLOWED})  # CV-26

    [entry] = auth_log(caplog)
    assert entry == {
        "event": "acesso_rejeitado", "motivo": "ip_nao_permitido", "status": 403,
        "cliente": api_key_fingerprint(API_KEY), "ip": "198.51.100.7", "method": "POST", "path": PATH,
    }
    assert API_KEY not in caplog.text  # the key itself is never logged


def test_list_of_one_key_does_not_restrict_another(monkeypatch):
    monkeypatch.setattr(settings, "API_KEY_ALLOWED_IPS", {API_KEY: [PITANG_IP]})
    assert call(client_from("198.51.100.7"), key=OTHER_KEY).status_code == 422


def test_required_allowlist_refuses_keys_without_a_list(monkeypatch):
    monkeypatch.setattr(settings, "REQUIRE_IP_ALLOWLIST", True)
    monkeypatch.setattr(settings, "API_KEY_ALLOWED_IPS", {API_KEY: [PITANG_IP]})
    assert call(client_from(PITANG_IP)).status_code == 422
    assert call(client_from(PITANG_IP), key=OTHER_KEY).status_code == 403


def test_ip_is_checked_before_the_signature(monkeypatch):
    monkeypatch.setattr(settings, "REQUIRE_HMAC", True)
    monkeypatch.setattr(settings, "API_KEY_ALLOWED_IPS", {API_KEY: [PITANG_IP]})
    assert call(client_from("198.51.100.7")).status_code == 403


def test_invalid_ip_list_fails_at_startup():
    with pytest.raises(ValidationError):
        Settings(DATABASE_URL="postgresql://x", API_KEY_ALLOWED_IPS={API_KEY: ["not-an-ip"]})


def test_ip_list_is_read_from_json_env(monkeypatch):
    monkeypatch.setenv("API_KEY_ALLOWED_IPS", json.dumps({API_KEY: [PITANG_IP, "10.0.0.0/24"]}))
    loaded = Settings(DATABASE_URL="postgresql://x")
    assert loaded.API_KEY_ALLOWED_IPS == {API_KEY: [PITANG_IP, "10.0.0.0/24"]}
    assert loaded.ip_allowed(API_KEY, "10.0.0.99") and not loaded.ip_allowed(API_KEY, "10.0.1.1")


# --- 2. no CORS and no origin rule -------------------------------------------------------------

def test_browser_call_gets_no_cors_answer_and_no_origin_rule():
    client = client_from(PITANG_IP)
    response = call(client, Origin="chrome-extension://any-extension")
    assert response.status_code == 422                                 # CV-27: Origin is ignored
    assert not any(h.startswith("access-control-") for h in response.headers)

    preflight = client.options(PATH, headers={
        "Origin": "https://page.example", "Access-Control-Request-Method": "POST",
    })
    assert preflight.status_code == 401                                # no pre-flight exemption
    assert not any(h.startswith("access-control-") for h in preflight.headers)


# --- 4. rejections are logged and repeated ones raise an alert -----------------------------------

def signed(body: bytes, ts: int, signature: str | None = None) -> dict[str, str]:
    signing = "\n".join([str(ts), "POST", PATH, "", hashlib.sha256(body).hexdigest()])
    good = hmac.new(SECRET.encode(), signing.encode(), hashlib.sha256).hexdigest()
    return {"X-Timestamp": str(ts), "X-Signature": signature or good, "Content-Type": "application/json"}


def test_each_rejection_reason_is_logged(monkeypatch, caplog):
    monkeypatch.setattr(settings, "REQUIRE_HMAC", True)
    caplog.set_level(logging.WARNING, logger="app.auth")
    client = client_from(PITANG_IP)
    now = int(time.time())
    call(client, key=None)
    call(client, key="wrong")
    call(client, **{"X-Timestamp": "abc"})
    client.post(PATH, content=b"{}", headers={"X-API-Key": API_KEY, **signed(b"{}", now - 3600)})
    call(client, **{"X-Timestamp": str(now)})
    client.post(PATH, content=b"{}", headers={"X-API-Key": API_KEY, **signed(b"{}", now, "0" * 64)})
    assert [(e["motivo"], e["cliente"]) for e in auth_log(caplog)] == [
        ("api_key_invalida", "sem_chave"),
        ("api_key_invalida", api_key_fingerprint("wrong")),
        ("timestamp_invalido", api_key_fingerprint(API_KEY)),
        ("timestamp_expirado", api_key_fingerprint(API_KEY)),
        ("assinatura_ausente", api_key_fingerprint(API_KEY)),
        ("assinatura_invalida", api_key_fingerprint(API_KEY)),
    ]


def test_consecutive_rejections_from_one_key_raise_an_alert(monkeypatch, caplog):
    monkeypatch.setattr(settings, "REQUIRE_HMAC", True)
    monkeypatch.setattr(settings, "AUTH_REJECTION_ALERT_THRESHOLD", 3)
    caplog.set_level(logging.WARNING, logger="app.auth")
    client = client_from(PITANG_IP)
    now = int(time.time())
    bad = signed(b"{}", now, "0" * 64)

    def alerts():
        return [e for e in auth_log(caplog) if e["event"] == "rejeicoes_consecutivas"]

    for _ in range(2):
        client.post(PATH, content=b"{}", headers={"X-API-Key": API_KEY, **bad})
    assert alerts() == []
    client.post(PATH, content=b"{}", headers={"X-API-Key": API_KEY, **bad})
    [alert] = alerts()
    assert (alert["quantidade"], alert["cliente"], alert["motivo"]) == (3, api_key_fingerprint(API_KEY),
                                                                        "assinatura_invalida")
    assert [r.levelname for r in caplog.records if "rejeicoes_consecutivas" in r.getMessage()] == ["ERROR"]

    # A successful call resets the count: two more failures stay below the threshold.
    assert client.post(PATH, content=b"{}", headers={"X-API-Key": API_KEY, **signed(b"{}", now)}).status_code == 422
    for _ in range(2):
        client.post(PATH, content=b"{}", headers={"X-API-Key": API_KEY, **bad})
    assert len(alerts()) == 1


def test_rejections_of_other_keys_count_separately(monkeypatch, caplog):
    monkeypatch.setattr(settings, "AUTH_REJECTION_ALERT_THRESHOLD", 2)
    monkeypatch.setattr(settings, "API_KEY_ALLOWED_IPS", {API_KEY: [PITANG_IP], OTHER_KEY: [PITANG_IP]})
    caplog.set_level(logging.WARNING, logger="app.auth")
    client = client_from("198.51.100.7")
    call(client, key=API_KEY)
    call(client, key=OTHER_KEY)
    assert not [e for e in auth_log(caplog) if e["event"] == "rejeicoes_consecutivas"]
