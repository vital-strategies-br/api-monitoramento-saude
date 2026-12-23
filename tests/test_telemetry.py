import hashlib
import hmac
import logging
import time
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import orjson
import pytest
from fastapi.testclient import TestClient

from app.api.v1.endpoints.telemetry import service
from app.core import messages
from app.core.config import settings
from app.core.rate_limit import rate_limiter
from app.db.session import get_db
from app.main import app
from app.schemas.telemetry import EXAMPLE_EVENT
from app.utils.http import api_key_fingerprint

SPEC_MAX_BATCH_SIZE = 200  # contract value from the specification (section 8.6)
PATH = "/api/v1/telemetria/eventos"
API_KEY = "test-api-key"
SECRET = "test-secret"


def make_event(**overrides):
    return {**EXAMPLE_EVENT, "evento_id": str(uuid4()), **overrides}


def make_closure(alerta_id):
    return make_event(evento="alerta_encerrado", alerta_id=alerta_id, motivo_encerramento="negou_explicitamente")


@pytest.fixture
def db(monkeypatch):
    monkeypatch.setattr(settings, "API_KEYS", API_KEY)
    monkeypatch.setattr(settings, "API_SECRET", SECRET)
    monkeypatch.setattr(settings, "REQUIRE_HMAC", False)
    rate_limiter.reset()

    async def insert_all(db, *, events, created_by):
        return {e["evento_id"] for e in events}

    monkeypatch.setattr(service._repo, "insert_new", AsyncMock(side_effect=insert_all))
    monkeypatch.setattr(service._repo, "find_payloads", AsyncMock(return_value={}))
    # The rule fold has its own tests (test_alert_service_db.py); here it only must not fail.
    monkeypatch.setattr(service._cycles, "apply", AsyncMock())
    # Alert types of the batch's alerts: none known unless a test says so.
    monkeypatch.setattr(service._cycle_repo, "methods_of", AsyncMock(return_value={}))
    session = AsyncMock()

    async def override_db():
        yield session

    app.dependency_overrides[get_db] = override_db
    try:
        yield session
    finally:
        app.dependency_overrides.pop(get_db, None)


@pytest.fixture
def client(db):
    return TestClient(app, raise_server_exceptions=False)


def send(client, body):
    return client.post(PATH, json=body, headers={"X-API-Key": API_KEY})


def counts_add_up(body, sent):
    return body["aceitos"] + body["duplicados"] + len(body["rejeitados"]) == sent


# --- envelope -----------------------------------------------------------------

@pytest.mark.parametrize("size", [1, 2, SPEC_MAX_BATCH_SIZE])
def test_valid_batch_is_stored_and_accepted(client, db, size):
    response = send(client, {"eventos": [make_event() for _ in range(size)]})
    assert response.status_code == 200
    assert response.json() == {"aceitos": size, "duplicados": 0, "rejeitados": []}
    stored = service._repo.insert_new.call_args.kwargs
    assert len(stored["events"]) == size
    assert stored["created_by"] == api_key_fingerprint(API_KEY)
    db.commit.assert_awaited_once()


def test_empty_batch_returns_spec_message(client):
    response = send(client, {"eventos": []})
    assert response.status_code == 422
    assert response.json() == {"detail": "Lote vazio: informe ao menos 1 evento"}


def test_batch_over_limit_returns_413_stating_maximum(client):
    response = send(client, {"eventos": [make_event() for _ in range(SPEC_MAX_BATCH_SIZE + 1)]})
    assert response.status_code == 413
    assert response.json() == {
        "detail": messages.BATCH_TOO_LARGE.format(max_eventos=SPEC_MAX_BATCH_SIZE),
    }


def test_default_batch_limit_matches_contract():
    assert type(settings).model_fields["TELEMETRY_MAX_BATCH_SIZE"].default == SPEC_MAX_BATCH_SIZE


def test_batch_limit_is_configurable(client, monkeypatch):
    monkeypatch.setattr(settings, "TELEMETRY_MAX_BATCH_SIZE", 3)
    assert send(client, {"eventos": [make_event() for _ in range(3)]}).status_code == 200
    response = send(client, {"eventos": [make_event() for _ in range(4)]})
    assert response.status_code == 413
    assert "3" in response.json()["detail"]


@pytest.mark.parametrize("body, detail", [
    ({}, "eventos: campo obrigatório ausente"),
    ({"eventos": None}, "eventos: valor nulo não permitido"),
    ({"eventos": "x"}, "eventos: valor deve ser uma lista"),
    ([], "valor deve ser um objeto JSON"),
])
def test_invalid_envelope_returns_422_with_string_detail(client, body, detail):
    response = send(client, body)
    assert response.status_code == 422
    assert response.json() == {"detail": detail}


def test_malformed_json_returns_422_with_string_detail(client):
    response = client.post(
        PATH, content=b"{not json",
        headers={"X-API-Key": API_KEY, "Content-Type": "application/json"},
    )
    assert response.status_code == 422
    assert response.json() == {"detail": "JSON malformado"}


# --- per-event validation -----------------------------------------------------

@pytest.mark.parametrize("event, evento_id, campo, mensagem", [
    (1, None, "eventos[0]", "valor deve ser um objeto JSON"),
    ({"evento": "alerta_exibido"}, None, "evento_id", "campo obrigatório ausente"),
    ({**EXAMPLE_EVENT, "evento_id": "abc"}, "abc", "evento_id", "valor não é um UUID válido"),
    ({**EXAMPLE_EVENT, "alerta_id": "x"}, EXAMPLE_EVENT["evento_id"], "alerta_id", "valor não é um UUID válido"),
    ({**EXAMPLE_EVENT, "evento": "outro"}, EXAMPLE_EVENT["evento_id"], "evento", "valor não permitido"),
    ({**EXAMPLE_EVENT, "paciente_id": "1"}, EXAMPLE_EVENT["evento_id"], "paciente_id", "campo não permitido"),
    ({**EXAMPLE_EVENT, "evento_id": 7}, None, "evento_id", "valor não é um UUID válido"),
])
def test_invalid_event_is_rejected_without_failing_batch(client, event, evento_id, campo, mensagem):
    response = send(client, {"eventos": [event, make_event()]})
    assert response.status_code == 200
    body = response.json()
    assert body["aceitos"] == 1
    assert body["rejeitados"] == [{"evento_id": evento_id, "campo": campo, "mensagem": mensagem}]


def test_all_rejected_batch_does_not_touch_database(client, db):
    response = send(client, {"eventos": [1, {}]})
    assert response.status_code == 200
    assert len(response.json()["rejeitados"]) == 2
    service._repo.insert_new.assert_not_awaited()
    db.commit.assert_not_awaited()


def test_counts_always_add_up(client):
    repeated = make_event()
    alerta = str(uuid4())
    events = [
        repeated, dict(repeated), make_event(), 1, {**EXAMPLE_EVENT, "alerta_tipo": "x"},
        make_closure(alerta), make_closure(alerta),
    ]
    response = send(client, {"eventos": events})
    body = response.json()
    assert counts_add_up(body, len(events))
    assert (body["aceitos"], body["duplicados"], len(body["rejeitados"])) == (3, 1, 3)


# --- duplicates (item 6) ------------------------------------------------------

def test_repeated_evento_id_in_batch_counts_as_duplicate(client, caplog):
    event = make_event()
    with caplog.at_level(logging.WARNING, logger="app.telemetria"):
        response = send(client, {"eventos": [event, dict(event)]})
    assert response.json() == {"aceitos": 1, "duplicados": 1, "rejeitados": []}
    assert "telemetria_duplicado_divergente" not in caplog.text


def test_divergent_duplicate_in_batch_is_logged_without_values(client, caplog):
    event = make_event()
    with caplog.at_level(logging.WARNING, logger="app.telemetria"):
        response = send(client, {"eventos": [event, {**event, "unidade_cnes": "9999999"}]})
    assert response.json()["duplicados"] == 1
    assert "telemetria_duplicado_divergente" in caplog.text
    assert '"campos_divergentes":["unidade_cnes"]' in caplog.text
    assert "9999999" not in caplog.text


def test_evento_id_stored_in_earlier_batch_counts_as_duplicate(client, caplog):
    event = make_event()
    service._repo.insert_new.side_effect = None
    service._repo.insert_new.return_value = set()
    service._repo.find_payloads.return_value = {
        UUID(event["evento_id"]): {**event, "plugin_versao": "0.9.0"},
    }
    with caplog.at_level(logging.WARNING, logger="app.telemetria"):
        response = send(client, {"eventos": [event]})
    assert response.json() == {"aceitos": 0, "duplicados": 1, "rejeitados": []}
    assert '"campos_divergentes":["plugin_versao"]' in caplog.text


# --- one closure per alert (item 13) ------------------------------------------

def test_second_closure_in_same_batch_is_rejected(client, caplog):
    alerta = str(uuid4())
    first, second = make_closure(alerta), make_closure(alerta)
    with caplog.at_level(logging.WARNING, logger="app.telemetria"):
        response = send(client, {"eventos": [first, second]})
    assert response.json() == {
        "aceitos": 1,
        "duplicados": 0,
        "rejeitados": [{
            "evento_id": second["evento_id"],
            "campo": "alerta_id",
            "mensagem": messages.CLOSURE_ALREADY_RECORDED,
        }],
    }
    assert "telemetria_encerramento_repetido" in caplog.text


def test_closure_for_alert_closed_in_earlier_batch_is_rejected(client):
    closure = make_closure(str(uuid4()))
    service._repo.insert_new.side_effect = None
    service._repo.insert_new.return_value = set()  # skipped by the closure unique index
    response = send(client, {"eventos": [closure]})
    assert response.json()["rejeitados"] == [{
        "evento_id": closure["evento_id"],
        "campo": "alerta_id",
        "mensagem": messages.CLOSURE_ALREADY_RECORDED,
    }]


def test_closures_for_different_alerts_are_accepted(client):
    response = send(client, {"eventos": [make_closure(str(uuid4())), make_closure(str(uuid4()))]})
    assert response.json()["aceitos"] == 2


# --- storage failure and auth -------------------------------------------------

def test_storage_failure_returns_500_and_rolls_back(client, db):
    service._repo.insert_new.side_effect = RuntimeError("database unavailable")
    response = send(client, {"eventos": [make_event()]})
    assert response.status_code == 500
    db.rollback.assert_awaited_once()
    db.commit.assert_not_awaited()


def test_missing_api_key_returns_401(client):
    assert client.post(PATH, json={"eventos": [make_event()]}).status_code == 401


@pytest.mark.parametrize("valid_signature", [True, False])
def test_route_is_protected_by_hmac(client, monkeypatch, valid_signature):
    monkeypatch.setattr(settings, "REQUIRE_HMAC", True)
    body = orjson.dumps({"eventos": [make_event()]})
    ts = str(int(time.time()))
    signing = "\n".join([ts, "POST", PATH, "", hashlib.sha256(body).hexdigest()])
    signature = hmac.new(SECRET.encode(), signing.encode(), hashlib.sha256).hexdigest()
    response = client.post(PATH, content=body, headers={
        "X-API-Key": API_KEY,
        "X-Timestamp": ts,
        "X-Signature": signature if valid_signature else "0" * 64,
        "Content-Type": "application/json",
    })
    assert response.status_code == (200 if valid_signature else 401)


# --- unpredictable client values (JS null / undefined / bad text) -------------

def send_raw(client, body: bytes, content_type="application/json"):
    return client.post(PATH, content=body, headers={"X-API-Key": API_KEY, "Content-Type": content_type})


def with_member(event: dict, member: bytes) -> bytes:
    """JSON text of `event` with one raw JSON member appended (e.g. rb'"x": NaN')."""
    return orjson.dumps(event)[:-1] + b", " + member + b"}"


def batch(*events: bytes) -> bytes:
    return b'{"eventos": [' + b", ".join(events) + b"]}"


@pytest.mark.parametrize("body, detail", [
    (b"null", "corpo da requisição ausente"),
    (b"", "corpo da requisição ausente"),
    (b"undefined", "JSON malformado"),
    (b"{'eventos': []}", "JSON malformado"),
    (batch(with_member(EXAMPLE_EVENT, b'"x": ' + b"[" * 100_000 + b"]" * 100_000)), "JSON malformado"),
    (b'{"eventos": ["\xff\xfe"]}', "JSON malformado"),
])
def test_unparseable_or_null_body_returns_422_never_500(client, body, detail):
    response = send_raw(client, body)
    assert response.status_code == 422
    assert response.json() == {"detail": detail}


@pytest.mark.parametrize("event, campo", [
    (None, "eventos[0]"),
    ({**EXAMPLE_EVENT, "evento_id": None}, "evento_id"),
    ({**EXAMPLE_EVENT, "alerta_id": None}, "alerta_id"),
    ({**EXAMPLE_EVENT, "evento": None}, "evento"),
])
def test_null_required_value_is_rejected_by_name(client, event, campo):
    response = send(client, {"eventos": [event, make_event()]})
    assert response.status_code == 200
    body = response.json()
    assert body["aceitos"] == 1
    assert body["rejeitados"][0]["campo"] == campo
    assert body["rejeitados"][0]["mensagem"] == messages.NULL_VALUE


def test_optional_counters_and_unknown_fields_accept_null(client):
    # The display counters are optional (contract ch. 5); fields outside the contract are kept as received.
    event = make_event(exibicao_numero_alerta=None, exibicao_numero_profissional=None, extra=None)
    assert send(client, {"eventos": [event]}).json() == {"aceitos": 1, "duplicados": 0, "rejeitados": []}


FEEDBACK = {
    "evento": "feedback_enviado", "feedback_id": "9b1f3a52-1f7e-4b8a-a3c6-2e4f8b9d0a11",
    "etapa1_opcao_id": "V1.2", "etapa2_pergunta_id": "P2-B", "etapa2_opcoes_ids": ["P2-B.1"],
}


@pytest.mark.parametrize("overrides, campo, mensagem", [
    ({"exibicao_id": None}, "exibicao_id", messages.NULL_VALUE),
    ({"profissional_id": ""}, "profissional_id", "valor vazio não permitido"),
    ({"unidade_cnes": None}, "unidade_cnes", messages.NULL_VALUE),
    ({"ocorrido_em": "2026-10-30T10:15:00"}, "ocorrido_em", "data e hora sem fuso horário"),
    ({**FEEDBACK, "etapa1_opcao_id": "V9"}, "etapa1_opcao_id", "valor não permitido"),
    ({**FEEDBACK, "feedback_id": None}, "feedback_id", messages.NULL_VALUE),
    ({**FEEDBACK, "etapa2_opcoes_ids": None}, "etapa2_opcoes_ids", messages.NULL_VALUE),
])
def test_state_changing_event_without_rule_fields_is_rejected(client, overrides, campo, mensagem):
    response = send(client, {"eventos": [make_event(**overrides)]})
    assert response.json()["rejeitados"] == [{
        "evento_id": response.json()["rejeitados"][0]["evento_id"], "campo": campo, "mensagem": mensagem,
    }]
    assert response.json()["aceitos"] == 0


def test_only_newly_stored_state_events_reach_the_rules(client, db, monkeypatch):
    applied = AsyncMock()
    monkeypatch.setattr(service._cycles, "apply", applied)
    stored_before = make_event()
    new_display = make_event()
    new_feedback = make_event(**FEEDBACK)
    monkeypatch.setattr(service._repo, "find_payloads", AsyncMock(
        return_value={UUID(stored_before["evento_id"]): stored_before},
    ))

    async def insert_all_but_first(db, *, events, created_by):
        return {e["evento_id"] for e in events} - {UUID(stored_before["evento_id"])}

    service._repo.insert_new.side_effect = insert_all_but_first
    body = send(client, {"eventos": [stored_before, new_display, new_feedback, make_event(evento="alerta_aberto")]}).json()

    assert (body["aceitos"], body["duplicados"]) == (3, 1)
    rule_events = applied.call_args.args[1]
    assert {str(e.evento_id) for e in rule_events} == {new_display["evento_id"], new_feedback["evento_id"]}
    feedback = next(e for e in rule_events if str(e.evento_id) == new_feedback["evento_id"])
    assert (feedback.etapa1_opcao_id, feedback.etapa2_opcoes_ids) == ("V1.2", ["P2-B.1"])


def test_text_undefined_is_reported_as_invalid_uuid(client):
    response = send(client, {"eventos": [make_event(evento_id="undefined")]})
    assert response.json()["rejeitados"] == [{
        "evento_id": "undefined", "campo": "evento_id", "mensagem": "valor não é um UUID válido",
    }]


@pytest.mark.parametrize("member, campo, mensagem", [
    (rb'"unidade_cnes": "00\u000000"', "unidade_cnes", messages.INVALID_TEXT),
    (rb'"extra": {"lista": ["ok", "\u0000"]}', "extra.lista.1", messages.INVALID_TEXT),
    (rb'"x": "\ud800"', "x", messages.INVALID_TEXT),
    (rb'"a\u0000b": 1', "eventos[0]", messages.INVALID_TEXT),
    (rb'"etapa": NaN', "etapa", messages.INVALID_NUMBER),
    (rb'"etapa": -Infinity', "etapa", messages.INVALID_NUMBER),
    (rb'"extra": [1e400]', "extra.0", messages.INVALID_NUMBER),
])
def test_unstorable_value_rejects_only_that_event(client, member, campo, mensagem):
    good = make_event()
    response = send_raw(client, batch(with_member(make_event(), member), orjson.dumps(good)))
    assert response.status_code == 200
    body = response.json()
    assert body["aceitos"] == 1
    assert body["rejeitados"][0]["campo"] == campo
    assert body["rejeitados"][0]["mensagem"] == mensagem
    stored = service._repo.insert_new.call_args.kwargs["events"]
    assert [str(e["evento_id"]) for e in stored] == [good["evento_id"]]


def test_unencodable_evento_id_is_not_echoed(client):
    event = rb'{"evento_id": "\ud800", "evento": "alerta_aberto", "alerta_id": "%s"}' % (
        EXAMPLE_EVENT["alerta_id"].encode()
    )
    response = send_raw(client, batch(event))
    assert response.status_code == 200
    assert response.json()["rejeitados"] == [{
        "evento_id": None, "campo": "evento_id", "mensagem": messages.INVALID_TEXT,
    }]


def test_non_json_content_type_returns_422(client):
    response = send_raw(client, orjson.dumps({"eventos": [make_event()]}), content_type="text/plain")
    assert response.status_code == 422
    assert isinstance(response.json()["detail"], str)


@pytest.mark.parametrize("field", ["profissional_id", "atendimento_id", "plugin_versao", "formulario_versao"])
@pytest.mark.parametrize("text", ["undefined", "null", "NaN"])
def test_rule_event_with_unset_js_value_as_text_is_rejected(client, field, text):
    body = send(client, {"eventos": [make_event(**{field: text})]}).json()
    assert [(r["campo"], r["mensagem"]) for r in body["rejeitados"]] == [(field, messages.NULL_VALUE)]


def test_feedback_option_list_with_unset_item_is_rejected(client):
    body = send(client, {"eventos": [make_event(**{**FEEDBACK, "etapa2_opcoes_ids": ["P2-B.1", "undefined"]})]}).json()
    assert [(r["campo"], r["mensagem"]) for r in body["rejeitados"]] == [("etapa2_opcoes_ids.1", messages.NULL_VALUE)]


# --- A: common payload of every event (spec 8.2) -----------------------------------------

def rejected(client, *events):
    return [(r["campo"], r["mensagem"]) for r in send(client, {"eventos": list(events)}).json()["rejeitados"]]


def without(event, field):
    return {k: v for k, v in event.items() if k != field}


COMMON_FIELDS = ["ocorrido_em", "plugin_versao", "formulario_versao", "atendimento_id", "unidade_cnes",
                 "exibicao_id", "profissional_id", "profissional_categoria"]


@pytest.mark.parametrize("evento", ["alerta_aberto", "feedback_iniciado", "alerta_exibido"])
@pytest.mark.parametrize("field", COMMON_FIELDS)
def test_every_event_requires_the_common_payload(client, evento, field):
    assert rejected(client, without(make_event(evento=evento), field)) == [(field, messages.VALIDATION_ERRORS["missing"])]


def test_closure_event_does_not_need_display_fields(client):
    closure = make_event(evento="alerta_encerrado", motivo_encerramento="limite_de_profissionais")
    for field in ("exibicao_id", "profissional_id", "profissional_categoria"):
        closure = without(closure, field)
    assert rejected(client, closure) == []
    assert rejected(client, without(closure, "unidade_cnes")) == [("unidade_cnes", messages.VALIDATION_ERRORS["missing"])]


@pytest.mark.parametrize("categoria", ["enfermeira", "MEDICINA", ""])
def test_professional_category_is_one_of_the_cbo_groups(client, categoria):
    assert rejected(client, make_event(profissional_categoria=categoria)) == [
        ("profissional_categoria", messages.VALIDATION_ERRORS["literal_error"])]


def test_occurred_at_needs_a_time_zone(client):
    assert rejected(client, make_event(evento="alerta_aberto", ocorrido_em="2026-10-30T10:15:00")) == [
        ("ocorrido_em", messages.VALIDATION_ERRORS["timezone_aware"])]


# --- E: CNES with 7 digits on every event (contract ch. 7) --------------------------------

@pytest.mark.parametrize("cnes", ["123456", "12345678", "123456a", "undefined"])
def test_unit_cnes_has_seven_digits(client, cnes):
    assert rejected(client, make_event(evento="alerta_aberto", unidade_cnes=cnes)) == [
        ("unidade_cnes", messages.VALIDATION_ERRORS["string_pattern_mismatch"])]


# --- B: each event's own fields (spec 8.3, 8.4) ----------------------------------------

@pytest.mark.parametrize("fields", [
    {"evento": "orientacao_etapa_visualizada", "etapa": 1, "painel_de_acoes": False},
    {"evento": "orientacao_fechada", "saida": "finalizar", "ultima_etapa_vista": 3, "chegou_ao_painel_de_acoes": True},
    {"evento": "botao_acao_clicado", "botao": "guia_pratico_mulheres_violencia"},
    {"evento": "feedback_fechado_sem_envio", "etapa_atual": 2, "pergunta_id": "P2-D"},
    {"evento": "feedback_fechado_sem_envio", "etapa_atual": 1, "pergunta_id": "A1"},
    {"evento": "alerta_encerrado", "motivo_encerramento": "negou_explicitamente", "feedback_id": str(uuid4())},
])
def test_valid_own_fields_are_accepted(client, fields):
    assert rejected(client, make_event(**fields)) == []


@pytest.mark.parametrize("fields, campo, mensagem", [
    ({"evento": "orientacao_etapa_visualizada", "etapa": "1", "painel_de_acoes": True}, "etapa", "int_type"),
    ({"evento": "orientacao_etapa_visualizada", "etapa": 0, "painel_de_acoes": True}, "etapa", "greater_than_equal"),
    ({"evento": "orientacao_etapa_visualizada", "etapa": 1, "painel_de_acoes": "true"}, "painel_de_acoes", "bool_type"),
    ({"evento": "orientacao_etapa_visualizada", "etapa": 1}, "painel_de_acoes", "missing"),
    ({"evento": "orientacao_fechada", "saida": "sair", "ultima_etapa_vista": 1, "chegou_ao_painel_de_acoes": False},
     "saida", "literal_error"),
    ({"evento": "botao_acao_clicado", "botao": "registro_de_feedback"}, "botao", "literal_error"),
    ({"evento": "feedback_fechado_sem_envio", "etapa_atual": 3, "pergunta_id": "P2-D"}, "etapa_atual", "literal_error"),
    ({"evento": "alerta_encerrado", "motivo_encerramento": "removido"}, "motivo_encerramento", "literal_error"),
    ({"evento": "alerta_exibido", "exibicao_numero_alerta": 0}, "exibicao_numero_alerta", "greater_than_equal"),
])
def test_invalid_own_fields_are_rejected_by_name(client, fields, campo, mensagem):
    assert rejected(client, make_event(**fields)) == [(campo, messages.VALIDATION_ERRORS[mensagem])]


@pytest.mark.parametrize("etapa, pergunta", [(1, "P2-A"), (2, "V1")])
def test_abandoned_feedback_step_must_match_its_question(client, etapa, pergunta):
    event = make_event(evento="feedback_fechado_sem_envio", etapa_atual=etapa, pergunta_id=pergunta)
    assert rejected(client, event) == [("pergunta_id", messages.QUESTION_STEP_MISMATCH)]


# --- C: feedback the modal can produce (Final spec ch. 4) ---------------------------------

def feedback(option, question, options):
    return make_event(**{**FEEDBACK, "feedback_id": str(uuid4()), "etapa1_opcao_id": option,
                         "etapa2_pergunta_id": question, "etapa2_opcoes_ids": options})


@pytest.mark.parametrize("option, question, options", [
    ("V1.1", "P2-A", ["P2-A.2", "P2-A.4"]),
    ("V1.2", "P2-B", []),
    ("V1.3", "P2-C", ["P2-C.1"]),
    ("V1.5", "P2-D", ["P2-D.3"]),
    ("A1.1", "P2-A", ["P2-A.1"]),   # decided: yellow A1.1 opens P2-A (fix S2)
    ("A1.3", None, []),
    ("A1.4", None, []),
])
def test_feedback_routes_of_the_modal_are_accepted(client, option, question, options):
    assert rejected(client, feedback(option, question, options)) == []


@pytest.mark.parametrize("option, question, options, campo, mensagem", [
    ("V1.2", "P2-A", [], "etapa2_pergunta_id", messages.FEEDBACK_QUESTION_MISMATCH),
    ("A1.3", "P2-C", [], "etapa2_pergunta_id", messages.FEEDBACK_QUESTION_MISMATCH),
    ("V1.5", None, [], "etapa2_pergunta_id", messages.FEEDBACK_QUESTION_MISMATCH),
    ("V1.2", "P2-B", ["P2-A.2"], "etapa2_opcoes_ids", messages.FEEDBACK_OPTION_MISMATCH),   # referral hidden (CA-11)
    ("V1.1", "P2-A", ["P2-A.9"], "etapa2_opcoes_ids", messages.FEEDBACK_OPTION_MISMATCH),
    ("A1.4", None, ["P2-C.1"], "etapa2_opcoes_ids", messages.FEEDBACK_OPTION_MISMATCH),
    ("V1.1", "P2-A", ["P2-A.1", "P2-A.1"], "etapa2_opcoes_ids", messages.FEEDBACK_OPTION_REPEATED),
    ("V1.5", "P2-D", [], "etapa2_opcoes_ids", messages.FEEDBACK_SINGLE_CHOICE),                # CA-13
    ("A1.5", "P2-D", ["P2-D.1", "P2-D.2"], "etapa2_opcoes_ids", messages.FEEDBACK_SINGLE_CHOICE),
])
def test_feedback_the_modal_cannot_produce_is_rejected(client, option, question, options, campo, mensagem):
    assert rejected(client, feedback(option, question, options)) == [(campo, mensagem)]


def test_answers_must_match_the_alert_type(client, monkeypatch):
    red, yellow, unknown = uuid4(), uuid4(), uuid4()
    monkeypatch.setattr(service._cycle_repo, "methods_of", AsyncMock(return_value={
        red: "notificacao_sinan", yellow: "modelo_classificacao_provavel",
    }))
    events = [
        {**feedback("V1.1", "P2-A", []), "alerta_id": str(red)},                    # ok
        {**feedback("A1.3", None, []), "alerta_id": str(red)},                      # yellow answer on red
        {**feedback("V1.3", "P2-C", []), "alerta_id": str(yellow)},                 # red answer on yellow
        {**feedback("V1.3", "P2-C", []), "alerta_id": str(unknown)},                # unknown alert: kept
        make_event(evento="feedback_fechado_sem_envio", etapa_atual=1, pergunta_id="V1", alerta_id=str(yellow)),
        make_event(evento="feedback_fechado_sem_envio", etapa_atual=2, pergunta_id="P2-C", alerta_id=str(yellow)),
    ]
    body = send(client, {"eventos": events}).json()
    assert (body["aceitos"], [(r["evento_id"], r["campo"], r["mensagem"]) for r in body["rejeitados"]]) == (3, [
        (events[1]["evento_id"], "etapa1_opcao_id", messages.FEEDBACK_ALERT_TYPE_MISMATCH),
        (events[2]["evento_id"], "etapa1_opcao_id", messages.FEEDBACK_ALERT_TYPE_MISMATCH),
        (events[4]["evento_id"], "pergunta_id", messages.FEEDBACK_ALERT_TYPE_MISMATCH),
    ])
    assert service._cycle_repo.methods_of.await_count == 1                         # one lookup per batch


def test_batch_without_answers_does_not_look_up_alert_types(client):
    send(client, {"eventos": [make_event(), make_event(evento="alerta_aberto")]})
    service._cycle_repo.methods_of.assert_not_awaited()
