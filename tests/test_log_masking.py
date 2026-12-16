"""The management query carries the CPF in the query string: it never reaches a log (CV-28)."""

import logging

import pytest

from app.core.logging import SensitiveQueryFilter, mask_sensitive_query

CPF_URL = "/api/v1/alertas?cpf=10132960443&usuario_id=abc"


@pytest.mark.parametrize("target, expected", [
    (CPF_URL, "/api/v1/alertas?***"),
    ("/api/v1/alertas/?cpf=1", "/api/v1/alertas/?***"),
    (f"GET {CPF_URL} HTTP/1.1", "GET /api/v1/alertas?*** HTTP/1.1"),
    ("/api/v1/alertas", "/api/v1/alertas"),
    ("/api/v1/alertas/exibicao", "/api/v1/alertas/exibicao"),
    ("/api/v1/relacao/violencia?x=1", "/api/v1/relacao/violencia?x=1"),
])
def test_mask_sensitive_query(target, expected):
    assert mask_sensitive_query(target) == expected


def test_uvicorn_access_record_is_masked():
    record = logging.LogRecord("uvicorn.access", logging.INFO, "", 0, '%s - "%s %s HTTP/%s" %d',
                               ("1.2.3.4:5", "GET", CPF_URL, "1.1", 200), None)
    SensitiveQueryFilter().filter(record)
    assert "10132960443" not in record.getMessage()


def test_gunicorn_access_record_is_masked():
    atoms = {"r": f"GET {CPF_URL} HTTP/1.1", "U": "/api/v1/alertas", "q": "cpf=10132960443&usuario_id=abc"}
    record = logging.LogRecord("gunicorn.access", logging.INFO, "", 0, "%(r)s %(q)s", (atoms,), None)
    SensitiveQueryFilter().filter(record)
    assert "10132960443" not in record.getMessage()


def test_filters_are_installed_on_access_loggers():
    from app.core.logging import configure_logging

    configure_logging()
    for name in ("uvicorn.access", "gunicorn.access"):
        assert any(isinstance(f, SensitiveQueryFilter) for f in logging.getLogger(name).filters)
