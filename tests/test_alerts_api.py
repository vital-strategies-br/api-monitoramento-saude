"""HTTP layer of the alert service routes, with the services mocked (no database).

Covers what Swagger promises for each route (paths, statuses, examples) and
that every documented example is exactly what the route returns. The rules
and the SQL are covered by test_display_rules.py and test_alert_service_db.py.
"""

import re
from datetime import date, datetime, timezone
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
from fastapi.testclient import TestClient

from app.api.v1.endpoints import alerts
from app.core import messages
from app.core.config import settings
from app.db.repositories.cycle_repo import CycleRow
from app.db.session import get_db
from app.main import app
from app.services.display_rules import CycleState, Decision
from app.services.display_service import DisplayAnswer, DisplayQuery
from app.services.exceptions import (
    AlertAlreadyActiveError,
    AlertNotFoundError,
    AlertStateConflictError,
    ConflictingIdentifiersError,
)
from app.utils.http import api_key_fingerprint

API_KEY = "test-api-key"
HEADERS = {"X-API-Key": API_KEY}
EXAMPLE_ALERT = UUID("3f6c2a1e-8b4d-4c2f-9a7e-1d2b3c4d5e6f")
DOC_UUID = UUID("7a1e5c30-9b2d-4f8a-8c64-3d0e1f2a4b55")  # _EXAMPLE_UUID in responses.py
NOW = datetime(2026, 11, 30, 12, 0, tzinfo=timezone.utc)

EXIBICAO = "/api/v1/alertas/exibicao"
ALERTAS = "/api/v1/alertas"

EXIBICAO_BODY = {
    "identificadores": [{"tipo": "cpf", "valor": "043.351.930-41"}],
    "profissional_id": "prof-hash", "unidade_cnes": "1234567", "atendimento_id": "ATD-1",
}
CREATE_BODY = {"cpf": "101.329.604-43", "tipo": "vermelho", "origem": "sinan",
               "unidade_notificadora_cnes": "1234567", "usuario_id": "admin-hash", "motivo": "teste"}
ACTION_BODY = {"usuario_id": "admin-hash", "motivo": "teste"}


def make_cycle(codigo="notificacao_sinan", *, alerta_id=EXAMPLE_ALERT, estado="ativo", motivo=None,
               inicio="carga", anterior=None, vistos=0, **kw) -> CycleRow:
    return CycleRow(
        state=CycleState(alerta_id, codigo, estado, motivo, "v1", profissionais_vistos=vistos),
        individuo_id=7, individuo_evento_id=12, inicio_ciclo=inicio, anterior_id=anterior,
        criado_em=NOW, encerrado_em=kw.get("encerrado_em"),
        data_identificacao=kw.get("data", date(2026, 10, 28)),
        banco_origem_identificacao=kw.get("banco", "Sinan - Violências"),
        id_registro_identificacao=kw.get("registro", "1234567890"),
        source_still_alerts=True,
    )


@pytest.fixture
def services(monkeypatch):
    monkeypatch.setattr(settings, "API_KEYS", API_KEY)
    monkeypatch.setattr(settings, "REQUIRE_HMAC", False)
    mocks = {
        "decide": AsyncMock(return_value=DisplayAnswer(Decision(None, False, "sem_alerta"), None)),
        "history": AsyncMock(return_value=[]),
        "create": AsyncMock(return_value=DOC_UUID),
        "remove": AsyncMock(return_value=None),
        "reactivate": AsyncMock(return_value=DOC_UUID),
    }
    monkeypatch.setattr(alerts.display_service, "decide", mocks["decide"])
    for name in ("history", "create", "remove", "reactivate"):
        monkeypatch.setattr(alerts.management_service, name, mocks[name])

    async def override_db():
        yield AsyncMock()

    app.dependency_overrides[get_db] = override_db
    try:
        yield mocks
    finally:
        app.dependency_overrides.pop(get_db, None)


@pytest.fixture
def client(services):
    return TestClient(app, raise_server_exceptions=False)


@pytest.fixture(scope="module")
def openapi():
    return app.openapi()


def documented(openapi, path, method, status):
    content = openapi["paths"][path][method]["responses"][str(status)]["content"]["application/json"]
    return {name: ex["value"] for name, ex in content["examples"].items()}


# --- Swagger: every route, with what it can actually return --------------------------

COMMON = {"401", "403", "413", "429", "500"}
ROUTES = {
    ("post", EXIBICAO): ({"200", "409", "422"} | COMMON, "ExibicaoRequest", "ExibicaoResponse"),
    ("get", ALERTAS): ({"200", "422"} | COMMON, None, "HistoricoAlertasResponse"),
    ("post", ALERTAS): ({"201", "409", "422"} | COMMON, "CriarAlertaRequest", "AlertaCriadoResponse"),
    ("post", ALERTAS + "/{alerta_id}/remover"): ({"200", "404", "409", "422"} | COMMON,
                                                  "AcaoAlertaRequest", "AlertaRemovidoResponse"),
    ("post", ALERTAS + "/{alerta_id}/reativar"): ({"201", "404", "409", "422"} | COMMON,
                                                   "AcaoAlertaRequest", "AlertaReativadoResponse"),
}


def test_every_alert_route_is_in_swagger_under_its_tag(openapi):
    routes = {(m, p) for p, ops in openapi["paths"].items() for m, op in ops.items() if op["tags"] == ["alertas"]}
    assert routes == set(ROUTES)
    assert "alertas" in [t["name"] for t in openapi["tags"]]


@pytest.mark.parametrize("method, path", list(ROUTES))
def test_route_documents_exactly_its_statuses_and_schemas(openapi, method, path):
    statuses, request_schema, response_schema = ROUTES[(method, path)]
    op = openapi["paths"][path][method]
    assert op["summary"] and op["description"]
    assert set(op["responses"]) == statuses
    success = next(s for s in ("200", "201") if s in statuses)
    assert op["responses"][success]["content"]["application/json"]["schema"]["$ref"].endswith(response_schema)
    if request_schema:
        assert op["requestBody"]["content"]["application/json"]["schema"]["$ref"].endswith(request_schema)
        assert openapi["components"]["schemas"][request_schema].get("examples"), "request example for Try it out"


def test_management_query_documents_its_parameters_and_no_store(openapi):
    op = openapi["paths"][ALERTAS]["get"]
    params = {p["name"]: p for p in op["parameters"]}
    assert params["cpf"]["in"] == params["usuario_id"]["in"] == "query"
    assert params["cpf"]["required"] and params["usuario_id"]["required"]
    for status in ("200", "422", "429"):
        assert "Cache-Control" in op["responses"][status]["headers"], status
    assert "Retry-After" in op["responses"]["429"]["headers"]


def test_path_parameter_is_a_uuid(openapi):
    for action in ("remover", "reativar"):
        [param] = [p for p in openapi["paths"][f"{ALERTAS}/{{alerta_id}}/{action}"]["post"]["parameters"]
                   if p["in"] == "path"]
        assert (param["name"], param["schema"]["format"]) == ("alerta_id", "uuid")


# --- documented examples are what the routes return ---------------------------------

def test_documented_display_answers(client, services, openapi):
    examples = documented(openapi, EXIBICAO, "post", 200)
    services["decide"].return_value = DisplayAnswer(Decision(EXAMPLE_ALERT, True, None), make_cycle())
    assert client.post(EXIBICAO, json=EXIBICAO_BODY, headers=HEADERS).json() == examples["exibir"]
    services["decide"].return_value = DisplayAnswer(Decision(EXAMPLE_ALERT, False, "limite_de_profissionais"), None)
    assert client.post(EXIBICAO, json=EXIBICAO_BODY, headers=HEADERS).json() == examples["nao_exibir"]


def test_documented_display_errors(client, services, openapi):
    services["decide"].side_effect = ConflictingIdentifiersError([1, 2])
    response = client.post(EXIBICAO, json=EXIBICAO_BODY, headers=HEADERS)
    assert (response.status_code, response.json()) == (409, documented(openapi, EXIBICAO, "post", 409)["conflito"])

    examples = documented(openapi, EXIBICAO, "post", 422)
    bodies = {
        "cnes": {**EXIBICAO_BODY, "unidade_cnes": "12345"},
        "profissional_ausente": {k: v for k, v in EXIBICAO_BODY.items() if k != "profissional_id"},
        "identificadores_vazio": {**EXIBICAO_BODY, "identificadores": []},
    }
    assert examples.keys() == bodies.keys()
    for name, body in bodies.items():
        response = client.post(EXIBICAO, json=body, headers=HEADERS)
        assert (response.status_code, response.json()) == (422, examples[name]), name


def test_documented_query_errors(client, openapi):
    examples = documented(openapi, ALERTAS, "get", 422)
    cases = {"cpf": {"cpf": "123", "usuario_id": "u"}, "usuario_ausente": {"cpf": "10132960443"}}
    assert examples.keys() == cases.keys()
    for name, params in cases.items():
        response = client.get(ALERTAS, params=params, headers=HEADERS)
        assert (response.status_code, response.json()) == (422, examples[name]), name


def test_documented_create_errors(client, services, openapi):
    services["create"].side_effect = AlertAlreadyActiveError(DOC_UUID)
    response = client.post(ALERTAS, json=CREATE_BODY, headers=HEADERS)
    assert (response.status_code, response.json()) == (409, documented(openapi, ALERTAS, "post", 409)["duplicado"])

    examples = documented(openapi, ALERTAS, "post", 422)
    bodies = {
        "cpf": {**CREATE_BODY, "cpf": "123"},
        "amarelo_sinan": {**CREATE_BODY, "tipo": "amarelo", "unidade_notificadora_cnes": None},
        "unidade_sem_sinan": {**CREATE_BODY, "origem": "esus_aps"},
        "motivo_vazio": {**CREATE_BODY, "motivo": "   "},
        "usuario_ausente": {k: v for k, v in CREATE_BODY.items() if k != "usuario_id"},
    }
    assert examples.keys() == bodies.keys()
    for name, body in bodies.items():
        response = client.post(ALERTAS, json=body, headers=HEADERS)
        assert (response.status_code, response.json()) == (422, examples[name]), name


@pytest.mark.parametrize("action, method_name", [("remover", "remove"), ("reativar", "reactivate")])
def test_documented_action_errors(client, services, openapi, action, method_name):
    path = f"{ALERTAS}/{{alerta_id}}/{action}"
    url = f"{ALERTAS}/{uuid4()}/{action}"

    services[method_name].side_effect = AlertNotFoundError()
    response = client.post(url, json=ACTION_BODY, headers=HEADERS)
    assert (response.status_code, response.json()) == (404, documented(openapi, path, "post", 404)["desconhecido"])

    services[method_name].side_effect = AlertStateConflictError("substituido")
    response = client.post(url, json=ACTION_BODY, headers=HEADERS)
    assert (response.status_code, response.json()) == (409, documented(openapi, path, "post", 409)["estado"])

    examples = documented(openapi, path, "post", 422)
    bodies = {
        "motivo_vazio": {**ACTION_BODY, "motivo": ""},
        "motivo_longo": {**ACTION_BODY, "motivo": "x" * 501},
        "usuario_ausente": {"motivo": "teste"},
    }
    assert examples.keys() == bodies.keys()
    for name, body in bodies.items():
        response = client.post(url, json=body, headers=HEADERS)
        assert (response.status_code, response.json()) == (422, examples[name]), name


# --- display query ----------------------------------------------------------------------

def test_display_query_passes_the_request_to_the_service(client, services):
    client.post(EXIBICAO, json=EXIBICAO_BODY, headers=HEADERS)
    [_, query] = services["decide"].call_args.args
    assert query == DisplayQuery(
        endpoint=EXIBICAO, identifier_pairs=[("cpf", "04335193041")],
        profissional_id="prof-hash", unidade_cnes="1234567", atendimento_id="ATD-1",
    )


def test_yellow_answer_without_source_database_reports_esus_aps(client, services):
    cycle = make_cycle("modelo_classificacao_provavel", banco="e-SUS APS", registro=None)
    services["decide"].return_value = DisplayAnswer(Decision(EXAMPLE_ALERT, True, None), cycle)
    body = client.post(EXIBICAO, json=EXIBICAO_BODY, headers=HEADERS).json()
    assert (body["metodo_identificacao"], body["banco_origem_identificacao"], body["id_registro_identificacao"]) == (
        "modelo_classificacao_provavel", "e-SUS APS", None)


@pytest.mark.parametrize("body", [
    {**EXIBICAO_BODY, "identificadores": [{"tipo": "cpf", "valor": str(i)} for i in range(11)]},
    {**EXIBICAO_BODY, "atendimento_id": ""},
    {**EXIBICAO_BODY, "unidade_cnes": "123456a"},
])
def test_display_query_rejects_invalid_requests(client, services, body):
    response = client.post(EXIBICAO, json=body, headers=HEADERS)
    assert response.status_code == 422 and isinstance(response.json()["detail"], str)
    services["decide"].assert_not_awaited()


# --- management query --------------------------------------------------------------------

def test_history_maps_each_cycle(client, services):
    reactivated, removed, created = uuid4(), uuid4(), uuid4()
    services["history"].return_value = [
        make_cycle("modelo_semantica_explicita", alerta_id=reactivated, inicio="reativacao", anterior=removed, vistos=2),
        make_cycle("modelo_semantica_explicita", alerta_id=removed, estado="substituido", motivo="removido_manual",
                   inicio="criacao_manual", encerrado_em=NOW),
        make_cycle("modelo_classificacao_provavel", alerta_id=created, inicio="carga", anterior=uuid4(),
                   estado="encerrado_regra", motivo="limite_de_profissionais", vistos=4),
    ]
    response = client.get(ALERTAS, params={"cpf": "101.329.604-43", "usuario_id": "admin-hash"}, headers=HEADERS)
    assert response.status_code == 200
    rows = response.json()["ciclos"]
    assert [(r["alerta_id"], r["tipo"], r["estado"], r["acao_manual"], r["reativado_de"], r["profissionais_que_viram"])
            for r in rows] == [
        (str(reactivated), "vermelho", "ativo", "reativacao", str(removed), 2),
        (str(removed), "vermelho", "substituido", "remocao", None, 0),
        # A base update also has anterior_id, but it is not a reactivation.
        (str(created), "amarelo", "encerrado_regra", None, None, 4),
    ]
    assert rows[1]["encerrado_em"] == "2026-11-30T12:00:00Z"
    kwargs = services["history"].call_args.kwargs
    assert kwargs["cpf"] == "10132960443"
    assert (kwargs["caller"].usuario_id, kwargs["caller"].cliente) == ("admin-hash", api_key_fingerprint(API_KEY))


@pytest.mark.parametrize("params, headers, status", [
    ({"cpf": "10132960443", "usuario_id": "u"}, HEADERS, 200),
    ({"cpf": "123", "usuario_id": "u"}, HEADERS, 422),
    ({"cpf": "10132960443"}, HEADERS, 422),
    ({"cpf": "10132960443", "usuario_id": "u"}, {}, 401),
])
def test_every_query_response_is_no_store(client, params, headers, status):
    response = client.get(ALERTAS, params=params, headers=headers)
    assert (response.status_code, response.headers.get("cache-control")) == (status, "no-store")


def test_other_routes_are_not_marked_no_store(client):
    assert "cache-control" not in client.post(EXIBICAO, json=EXIBICAO_BODY, headers=HEADERS).headers


def test_query_limit_is_per_user(client, services, monkeypatch):
    monkeypatch.setattr(settings, "MANAGEMENT_QUERY_LIMIT_PER_HOUR", 2)
    first = {"cpf": "10132960443", "usuario_id": "u1"}
    assert [client.get(ALERTAS, params=first, headers=HEADERS).status_code for _ in range(3)] == [200, 200, 429]
    limited = client.get(ALERTAS, params=first, headers=HEADERS)
    assert re.fullmatch(messages.MANAGEMENT_RATE_LIMITED.replace("{segundos}", r"\d+"), limited.json()["detail"])
    assert int(limited.headers["retry-after"]) >= 1
    assert limited.headers["cache-control"] == "no-store"
    assert client.get(ALERTAS, params={**first, "usuario_id": "u2"}, headers=HEADERS).status_code == 200
    assert services["history"].await_count == 3  # refused queries never reach the service


# --- create, remove, reactivate --------------------------------------------------------

def test_create_returns_201_with_the_new_alert(client, services):
    response = client.post(ALERTAS, json=CREATE_BODY, headers=HEADERS)
    assert (response.status_code, response.json()) == (201, {"alerta_id": str(DOC_UUID), "estado": "ativo"})
    alert = services["create"].call_args.kwargs["alert"]
    assert (alert.cpf, alert.tipo, alert.origem, alert.unidade_notificadora_cnes, alert.motivo) == (
        "10132960443", "vermelho", "sinan", "1234567", "teste")


def test_create_accepts_yellow_without_notifying_unit(client, services):
    body = {**CREATE_BODY, "tipo": "amarelo", "origem": "esus_aps", "unidade_notificadora_cnes": None}
    assert client.post(ALERTAS, json=body, headers=HEADERS).status_code == 201


def test_motivo_limit_is_500_characters(client):
    url = f"{ALERTAS}/{uuid4()}/remover"
    assert client.post(url, json={**ACTION_BODY, "motivo": "x" * 500}, headers=HEADERS).status_code == 200
    assert client.post(url, json={**ACTION_BODY, "motivo": "x" * 501}, headers=HEADERS).status_code == 422


def test_remove_and_reactivate_answers(client, services):
    old = uuid4()
    removed = client.post(f"{ALERTAS}/{old}/remover", json=ACTION_BODY, headers=HEADERS)
    assert (removed.status_code, removed.json()) == (200, {"alerta_id": str(old), "estado": "removido_manual"})
    assert services["remove"].call_args.kwargs["alerta_id"] == old

    reactivated = client.post(f"{ALERTAS}/{old}/reativar", json=ACTION_BODY, headers=HEADERS)
    assert (reactivated.status_code, reactivated.json()) == (201, {
        "alerta_id": str(DOC_UUID), "reativado_de": str(old), "estado": "ativo"})


def test_invalid_alert_id_in_path_is_422(client, services):
    response = client.post(f"{ALERTAS}/not-a-uuid/remover", json=ACTION_BODY, headers=HEADERS)
    assert (response.status_code, response.json()) == (422, {"detail": "alerta_id: valor não é um UUID válido"})
    services["remove"].assert_not_awaited()


# --- authentication ------------------------------------------------------------------------

@pytest.mark.parametrize("method, url, body", [
    ("post", EXIBICAO, EXIBICAO_BODY),
    ("get", ALERTAS + "?cpf=10132960443&usuario_id=u", None),
    ("post", ALERTAS, CREATE_BODY),
    ("post", f"{ALERTAS}/{uuid4()}/remover", ACTION_BODY),
    ("post", f"{ALERTAS}/{uuid4()}/reativar", ACTION_BODY),
])
def test_every_alert_route_requires_the_api_key(client, services, method, url, body):
    response = client.request(method.upper(), url, json=body)
    assert (response.status_code, response.json()) == (401, {"detail": messages.UNAUTHORIZED})
    assert not any(m.await_count for m in services.values())


# --- management limits per user and per key (Vital spec 9.2) -------------------------------

def _pattern(message: str) -> str:
    return re.escape(message).replace(re.escape("{segundos}"), r"\d+")


MANAGEMENT_ROUTES = [
    ("get", ALERTAS, None),
    ("post", ALERTAS, CREATE_BODY),
    ("post", ALERTAS + "/{alerta_id}/remover", ACTION_BODY),
    ("post", ALERTAS + "/{alerta_id}/reativar", ACTION_BODY),
]


@pytest.mark.parametrize("method, path, body", MANAGEMENT_ROUTES)
def test_management_429_documents_user_key_and_ip_limits(openapi, method, path, body):
    op = openapi["paths"][path][method]["responses"]["429"]
    assert set(documented(openapi, path, method, 429)) == {"limite_usuario", "limite_chave", "limite_ip"}
    assert "Retry-After" in op["headers"]


def _management_call(client, method, path, body, usuario="u1"):
    url = path.replace("{alerta_id}", str(uuid4()))
    if method == "get":
        return client.get(url, params={"cpf": "10132960443", "usuario_id": usuario}, headers=HEADERS)
    return client.post(url, json={**body, "usuario_id": usuario}, headers=HEADERS)


def test_write_limit_is_per_user_and_separate_from_queries(client, services, monkeypatch, openapi):
    monkeypatch.setattr(settings, "MANAGEMENT_WRITE_LIMIT_PER_HOUR", 2)
    monkeypatch.setattr(settings, "MANAGEMENT_QUERY_LIMIT_PER_HOUR", 1)
    assert _management_call(client, "post", ALERTAS, CREATE_BODY).status_code == 201
    assert _management_call(client, "post", ALERTAS + "/{alerta_id}/remover", ACTION_BODY).status_code == 200
    refused = _management_call(client, "post", ALERTAS + "/{alerta_id}/reativar", ACTION_BODY)
    assert refused.status_code == 429
    assert re.fullmatch(_pattern(messages.MANAGEMENT_WRITE_RATE_LIMITED), refused.json()["detail"])
    assert int(refused.headers["retry-after"]) >= 1
    services["reactivate"].assert_not_awaited()                       # refused before the service
    # Queries and other users have their own counts.
    assert _management_call(client, "get", ALERTAS, None).status_code == 200
    assert _management_call(client, "post", ALERTAS, CREATE_BODY, usuario="u2").status_code == 201


def test_key_limit_covers_every_management_route(client, services, monkeypatch):
    monkeypatch.setattr(settings, "MANAGEMENT_KEY_LIMIT_PER_HOUR", 4)
    statuses = [
        _management_call(client, method, path, body, usuario=f"user-{i}").status_code
        for i, (method, path, body) in enumerate(MANAGEMENT_ROUTES)
    ]
    assert statuses == [200, 201, 200, 201]
    refused = _management_call(client, "get", ALERTAS, None, usuario="fresh-user")
    assert refused.status_code == 429
    assert re.fullmatch(_pattern(messages.MANAGEMENT_KEY_RATE_LIMITED), refused.json()["detail"])
    # The display query and the events are not management calls.
    assert client.post(EXIBICAO, json=EXIBICAO_BODY, headers=HEADERS).status_code == 200


def test_documented_limit_examples_match_the_messages(openapi):
    for method, path, _ in MANAGEMENT_ROUTES:
        examples = documented(openapi, path, method, 429)
        user_message = messages.MANAGEMENT_RATE_LIMITED if method == "get" else messages.MANAGEMENT_WRITE_RATE_LIMITED
        assert re.fullmatch(_pattern(user_message), examples["limite_usuario"]["detail"])
        assert re.fullmatch(_pattern(messages.MANAGEMENT_KEY_RATE_LIMITED), examples["limite_chave"]["detail"])
        assert re.fullmatch(_pattern(messages.RATE_LIMITED), examples["limite_ip"]["detail"])


# --- values from JavaScript: null, missing keys and the text "undefined" ---------------------

@pytest.mark.parametrize("text", ["undefined", "null", "NaN", " Undefined "])
@pytest.mark.parametrize("field", ["profissional_id", "atendimento_id"])
def test_display_query_refuses_unset_js_values_as_text(client, services, field, text):
    response = client.post(EXIBICAO, json={**EXIBICAO_BODY, field: text}, headers=HEADERS)
    assert (response.status_code, response.json()) == (422, {"detail": f"{field}: {messages.NULL_VALUE}"})
    services["decide"].assert_not_awaited()


@pytest.mark.parametrize("field, value, detail", [
    ("profissional_id", None, f"profissional_id: {messages.NULL_VALUE}"),
    ("identificadores", None, f"identificadores: {messages.NULL_VALUE}"),
    ("identificadores", [None], f"identificadores.0: {messages.NULL_VALUE}"),
    ("identificadores", [{"tipo": "cpf", "valor": None}], f"identificadores.0.valor: {messages.NULL_VALUE}"),
    ("identificadores", [{"tipo": "cpf", "valor": "undefined"}],
     f"identificadores.0.valor: {messages.EMPTY_IDENTIFIER}"),
    ("identificadores", [{"tipo": "cns", "valor": "..."}], f"identificadores.0.valor: {messages.EMPTY_IDENTIFIER}"),
    ("identificadores", [{"tipo": "outro", "valor": "null"}], f"identificadores.0.valor: {messages.NULL_VALUE}"),
])
def test_display_query_names_the_null_or_empty_field(client, services, field, value, detail):
    response = client.post(EXIBICAO, json={**EXIBICAO_BODY, field: value}, headers=HEADERS)
    assert (response.status_code, response.json()) == (422, {"detail": detail})


def test_identifier_type_is_case_insensitive(client, services):
    body = {**EXIBICAO_BODY, "identificadores": [{"tipo": " CPF ", "valor": "043.351.930-41"}]}
    assert client.post(EXIBICAO, json=body, headers=HEADERS).status_code == 200
    assert services["decide"].call_args.args[1].identifier_pairs == [("cpf", "04335193041")]


@pytest.mark.parametrize("usuario", ["undefined", "null", ""])
def test_management_query_refuses_unset_usuario_id(client, services, usuario):
    response = client.get(ALERTAS, params={"cpf": "10132960443", "usuario_id": usuario}, headers=HEADERS)
    assert response.status_code == 422 and response.json()["detail"].startswith("usuario_id: ")
    services["history"].assert_not_awaited()


@pytest.mark.parametrize("cpf", ["undefined", "null", ""])
def test_management_query_refuses_unset_cpf(client, cpf):
    response = client.get(ALERTAS, params={"cpf": cpf, "usuario_id": "u"}, headers=HEADERS)
    assert (response.status_code, response.json()) == (422, {"detail": f"cpf: {messages.CPF_INVALID}"})


@pytest.mark.parametrize("body, detail", [
    ({**CREATE_BODY, "usuario_id": "undefined"}, f"usuario_id: {messages.NULL_VALUE}"),
    ({**CREATE_BODY, "motivo": None}, f"motivo: {messages.NULL_VALUE}"),
    ({**CREATE_BODY, "tipo": None}, f"tipo: {messages.NULL_VALUE}"),
    ({**CREATE_BODY, "cpf": None}, f"cpf: {messages.NULL_VALUE}"),
])
def test_create_names_null_and_unset_values(client, services, body, detail):
    response = client.post(ALERTAS, json=body, headers=HEADERS)
    assert (response.status_code, response.json()) == (422, {"detail": detail})
    services["create"].assert_not_awaited()


def test_null_notifying_unit_is_the_same_as_absent(client, services):
    body = {**CREATE_BODY, "unidade_notificadora_cnes": None}
    assert client.post(ALERTAS, json=body, headers=HEADERS).status_code == 201
    assert services["create"].call_args.kwargs["alert"].unidade_notificadora_cnes is None
