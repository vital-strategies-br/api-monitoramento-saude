import asyncio
from datetime import date
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
from fastapi.testclient import TestClient

from app.core.config import settings
from app.db.repositories.alert_repo import AlertRepository
from app.db.session import get_db
from app.main import app
from app.models.individual_event import IndividualEvent
from app.api.v1.endpoints.relation import service


def make_event(method="modelo_semantica_explicita"):
    return IndividualEvent(
        id=12, individuo_id=7, tipo_evento="violencia",
        metodo_identificacao=method, data_identificacao=date(2026, 10, 1),
        banco_origem_identificacao=None, id_registro_identificacao=None,
        gera_alerta=True,
    )


@pytest.fixture
def setup_request(monkeypatch):
    monkeypatch.setattr(settings, "API_KEYS", "test-api-key")
    monkeypatch.setattr(settings, "REQUIRE_HMAC", False)
    db = AsyncMock()
    monkeypatch.setattr(service._relation_repo, "find_individuals", AsyncMock(return_value=[7]))
    monkeypatch.setattr(service._relation_repo, "find_identification_event", AsyncMock(return_value=make_event()))
    monkeypatch.setattr(service._alert_repo, "record_response", AsyncMock(return_value=uuid4()))
    monkeypatch.setattr(service._metrics_repo, "increment_daily", AsyncMock())

    async def override_db():
        yield db

    app.dependency_overrides[get_db] = override_db
    try:
        yield db, TestClient(app, raise_server_exceptions=False)
    finally:
        app.dependency_overrides.pop(get_db, None)


def request_alert(client):
    return client.post(
        "/api/v1/relacao/violencia",
        json={"identificadores": [
            {"tipo": "cpf", "valor": "123.456.789-01"},
            {"tipo": "cns", "valor": "700000000000000"},
        ]},
        headers={"X-API-Key": "test-api-key"},
    )


@pytest.mark.parametrize("method", [
    "notificacao_sinan", "modelo_semantica_explicita", "modelo_classificacao_provavel",
])
def test_positive_response_is_audited_before_success(setup_request, method):
    db, client = setup_request
    service._relation_repo.find_identification_event.return_value = make_event(method)
    response = request_alert(client)
    assert response.status_code == 200
    assert response.json()["alerta_id"] == str(service._alert_repo.record_response.return_value)
    assert response.json()["metodo_identificacao"] == method
    assert response.json()["data_identificacao"] == "2026-10-01"
    audit = service._alert_repo.record_response.call_args.kwargs
    assert audit["identifier_pairs"] == [("cpf", "12345678901"), ("cns", "700000000000000")]
    assert audit["endpoint"] == "/api/v1/relacao/violencia"
    assert service._metrics_repo.increment_daily.call_args.kwargs["positive"] is True
    db.commit.assert_awaited_once()
    db.rollback.assert_not_awaited()


@pytest.mark.parametrize("known_individual", [True, False])
def test_negative_response_has_no_alert(setup_request, known_individual):
    db, client = setup_request
    service._relation_repo.find_individuals.return_value = [7] if known_individual else []
    service._relation_repo.find_identification_event.return_value = None
    response = request_alert(client)
    assert response.status_code == 200
    assert response.json()["relacionado"] is False
    assert response.json()["alerta_id"] is None
    service._alert_repo.record_response.assert_not_awaited()
    assert service._metrics_repo.increment_daily.call_args.kwargs["positive"] is False
    db.commit.assert_awaited_once()


def test_conflicting_identifiers_returns_409_and_records_metric(setup_request):
    db, client = setup_request
    service._relation_repo.find_individuals.return_value = [1, 2]
    response = request_alert(client)
    assert response.status_code == 409
    assert response.json()["detail"]["code"] == "IDENTIFICADORES_CONFLITANTES"
    service._relation_repo.find_identification_event.assert_not_awaited()
    service._alert_repo.record_response.assert_not_awaited()
    metric = service._metrics_repo.increment_daily.call_args.kwargs
    assert metric["identification_method"] is None
    assert metric["positive"] is False
    db.commit.assert_awaited_once()
    db.rollback.assert_not_awaited()


def test_sinan_response_matches_documented_payload(setup_request):
    _, client = setup_request
    event = make_event("notificacao_sinan")
    event.data_identificacao = date(2026, 10, 28)
    event.banco_origem_identificacao = "Sinan - Violências"
    event.id_registro_identificacao = "1234567890"
    service._relation_repo.find_identification_event.return_value = event
    service._alert_repo.record_response.return_value = UUID(
        "3f6c2a1e-8b4d-4c2f-9a7e-1d2b3c4d5e6f"
    )

    response = request_alert(client)

    assert response.status_code == 200
    assert response.json() == {
        "relacionado": True,
        "alerta_id": "3f6c2a1e-8b4d-4c2f-9a7e-1d2b3c4d5e6f",
        "metodo_identificacao": "notificacao_sinan",
        "data_identificacao": "2026-10-28",
        "banco_origem_identificacao": "Sinan - Violências",
        "id_registro_identificacao": "1234567890",
    }


@pytest.mark.parametrize("failure", ["audit", "metrics", "commit"])
def test_failed_positive_transaction_returns_500(setup_request, failure):
    db, client = setup_request
    target = {
        "audit": service._alert_repo.record_response,
        "metrics": service._metrics_repo.increment_daily,
        "commit": db.commit,
    }[failure]
    target.side_effect = RuntimeError("database unavailable")
    response = request_alert(client)
    assert response.status_code == 500
    db.rollback.assert_awaited_once()
    if failure != "commit":
        db.commit.assert_not_awaited()


def test_repository_records_distinct_identifiers_and_response():
    db = AsyncMock()
    alert_id = uuid4()
    repo = AlertRepository()
    repo._cycles.ensure_current_cycle = AsyncMock(return_value=alert_id)
    result = asyncio.run(repo.record_response(
        db, event=make_event(), endpoint="/api/v1/relacao/violencia",
        identifier_pairs=[("cpf", "123"), ("cpf", "123"), ("cns", "456")],
    ))
    assert result == alert_id
    # The alerta_id is the current cycle of the event's patient and method.
    assert repo._cycles.ensure_current_cycle.call_args.kwargs == {
        "individuo_evento_id": 12, "regras_versao": "v1",
    }
    calls = db.execute.call_args_list
    response = calls[0].args[0].compile().params
    # V13 (design V2): no event snapshot; the event is reached through alerta_id.
    assert (response["alerta_id"], response["endpoint"]) == (alert_id, "/api/v1/relacao/violencia")
    assert "metodo_identificacao" not in response
    identifiers = calls[1].args[1]
    assert sorted((i["tipo_identificador"], i["valor_identificador"]) for i in identifiers) == [
        ("cns", "456"), ("cpf", "123"),
    ]
    assert all(row["resposta_id"] == response["id"] for row in identifiers)
    db.commit.assert_not_awaited()


def test_conflict_log_never_contains_identifier_values(setup_request, caplog):
    _, client = setup_request
    service._relation_repo.find_individuals.return_value = [1, 2]
    with caplog.at_level("WARNING", logger="app.metricas"):
        assert request_alert(client).status_code == 409
    [entry] = [r.getMessage() for r in caplog.records if "identificadores_conflitantes" in r.getMessage()]
    assert "12345678901" not in entry and "700000000000000" not in entry
    assert '"tipos_identificador":["cns","cpf"]' in entry


@pytest.mark.parametrize("valor", ["...", "undefined"])
def test_relation_refuses_identifier_empty_after_normalization(setup_request, valor):
    _, client = setup_request
    response = client.post("/api/v1/relacao/violencia", headers={"X-API-Key": "test-api-key"},
                           json={"identificadores": [{"tipo": "cpf", "valor": valor}]})
    assert response.status_code == 422
    service._relation_repo.find_individuals.assert_not_awaited()
