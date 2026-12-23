"""Alert service end to end, against a real PostgreSQL (Vital spec ch. 10 scenarios).

Applies every Flyway migration to an empty `monitoramento` schema, then drives
the API over HTTP: management creates the alerts (spec ch. 8), the display
query decides and telemetry events change the state.

Skipped unless TEST_DATABASE_URL points to a disposable database, e.g.
    docker run -d --rm -p 55432:5432 -e POSTGRES_PASSWORD=pg -e POSTGRES_DB=t postgres:16
    TEST_DATABASE_URL=postgresql+psycopg://postgres:pg@localhost:55432/t pytest tests/test_alert_service_db.py
The schema is dropped and recreated: never point it at a real database.
"""

import asyncio
import os
import re
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from uuid import uuid4

import psycopg
import pytest
from fastapi.testclient import TestClient
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from app.core.config import settings
from app.db.session import get_db
from app.main import app

DB_URL = os.getenv("TEST_DATABASE_URL", "")
pytestmark = pytest.mark.skipif(not DB_URL, reason="TEST_DATABASE_URL not set")

MIGRATIONS = Path(__file__).resolve().parents[1] / "db" / "migration"
API_KEY = "test-api-key"
HEADERS = {"X-API-Key": API_KEY}
UNIT = "1234567"
OTHER_UNIT = "7654321"
START = datetime(2026, 11, 1, 10, 0, tzinfo=timezone(timedelta(hours=-3)))


def _sync_dsn() -> str:
    return re.sub(r"^postgresql\+psycopg(_async)?://", "postgresql://", DB_URL)


def _version(path: Path) -> int:
    return int(path.name[1:].split("__")[0])


@pytest.fixture(scope="module")
def migrated():
    if sys.platform == "win32":  # psycopg async needs the selector loop on Windows
        asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())  # type: ignore[attr-defined]
    with psycopg.connect(_sync_dsn(), autocommit=True) as conn:
        conn.execute("DROP SCHEMA IF EXISTS monitoramento CASCADE")
        for path in sorted(MIGRATIONS.glob("V*__*.sql"), key=_version):
            conn.execute(path.read_text(encoding="utf-8"))
    yield


@pytest.fixture
def sql(migrated):
    with psycopg.connect(_sync_dsn(), autocommit=True) as conn:
        def run(query: str, *params):
            cur = conn.execute(query, params or None)
            return cur.fetchall() if cur.description else None
        yield run


@pytest.fixture
def client(migrated, monkeypatch):
    monkeypatch.setattr(settings, "API_KEYS", API_KEY)
    monkeypatch.setattr(settings, "REQUIRE_HMAC", False)
    engine = create_async_engine(DB_URL, poolclass=NullPool)
    sessions = async_sessionmaker(engine, expire_on_commit=False)

    async def override_db():
        async with sessions() as session:
            yield session

    app.dependency_overrides[get_db] = override_db
    try:
        with TestClient(app) as test_client:
            yield test_client
    finally:
        app.dependency_overrides.pop(get_db, None)


def new_cpf() -> str:
    return str(uuid4().int)[:11]


class Plugin:
    """What the Pitang backend does: query, show, confirm, answer."""

    def __init__(self, client: TestClient, cpf: str) -> None:
        self.client = client
        self.cpf = cpf
        self.clock = START

    def _tick(self) -> str:
        self.clock += timedelta(minutes=1)
        return self.clock.isoformat()

    def decide(self, prof: str, unit: str = UNIT) -> dict:
        response = self.client.post("/api/v1/alertas/exibicao", headers=HEADERS, json={
            "identificadores": [{"tipo": "cpf", "valor": self.cpf}],
            "profissional_id": prof, "unidade_cnes": unit, "atendimento_id": "ATD-1",
        })
        assert response.status_code == 200, response.text
        return response.json()

    def send(self, *events: dict) -> dict:
        response = self.client.post("/api/v1/telemetria/eventos", headers=HEADERS, json={"eventos": list(events)})
        assert response.status_code == 200, response.text
        body = response.json()
        assert body["rejeitados"] == [], body
        return body

    def display_event(self, alerta_id: str, prof: str, unit: str = UNIT, **extra) -> dict:
        return {
            "evento_id": str(uuid4()), "evento": "alerta_exibido", "ocorrido_em": self._tick(),
            "plugin_versao": "1.0.0", "formulario_versao": "1.0.0", "alerta_id": alerta_id,
            "exibicao_id": str(uuid4()), "atendimento_id": "ATD-1", "profissional_id": prof,
            "profissional_categoria": "enfermagem", "unidade_cnes": unit, **extra,
        }

    def show(self, prof: str, unit: str = UNIT) -> dict:
        """Query; when told to display, confirm it. Returns the display event (or {} if not shown)."""
        answer = self.decide(prof, unit)
        if not answer["exibir"]:
            return {}
        event = self.display_event(answer["alerta_id"], prof, unit)
        self.send(event)
        return event

    def answer(self, display: dict, option: str) -> str:
        step2 = {"V1.1": "P2-A", "V1.2": "P2-B", "V1.3": "P2-C", "V1.4": "P2-C", "V1.5": "P2-D",
                 "A1.1": "P2-A", "A1.2": "P2-B", "A1.5": "P2-D"}.get(option)
        feedback_id = str(uuid4())
        self.send({**display, "evento_id": str(uuid4()), "evento": "feedback_enviado", "ocorrido_em": self._tick(),
                   "feedback_id": feedback_id, "etapa1_opcao_id": option, "etapa2_pergunta_id": step2,
                   # P2-D is single choice: exactly one reason (Final spec ch. 4).
                   "etapa2_opcoes_ids": ["P2-D.1"] if step2 == "P2-D" else []})
        return feedback_id


def create(client: TestClient, cpf: str, tipo: str, origem: str, **extra) -> str:
    response = client.post("/api/v1/alertas", headers=HEADERS, json={
        "cpf": cpf, "tipo": tipo, "origem": origem, "usuario_id": "admin-hash", "motivo": "teste", **extra,
    })
    assert response.status_code == 201, response.text
    return response.json()["alerta_id"]


def history(client: TestClient, cpf: str) -> list[dict]:
    response = client.get("/api/v1/alertas", headers=HEADERS, params={"cpf": cpf, "usuario_id": "admin-hash"})
    assert response.status_code == 200, response.text
    assert response.headers["cache-control"] == "no-store"
    return response.json()["ciclos"]


# --- yellow -----------------------------------------------------------------------

def test_yellow_limit_counts_professionals_and_closes_once(client, sql):
    cpf = new_cpf()
    alerta_id = create(client, cpf, "amarelo", "esus_aps")
    plugin = Plugin(client, cpf)

    assert plugin.decide("A")["alerta_id"] == alerta_id                       # CV-10
    for _ in range(3):
        assert plugin.show("A")                                               # CV-15
    assert plugin.show("B") and plugin.show("C")
    assert plugin.decide("D")["exibir"] is True                               # CV-13: fourth sees it
    assert plugin.show("D")
    assert plugin.decide("A") == {**plugin.decide("A"), "exibir": False,
                                  "motivo_nao_exibir": "limite_de_profissionais"}  # CV-14

    [cycle] = history(client, cpf)
    assert (cycle["estado"], cycle["motivo_encerramento"], cycle["profissionais_que_viram"]) == (
        "encerrado_regra", "limite_de_profissionais", 4)
    assert cycle["encerrado_em"] is not None


def test_yellow_denial_closes_for_everyone_and_reports_keep_displaying(client):
    plugin = Plugin(client, new_cpf())
    create(client, plugin.cpf, "amarelo", "esus_aps")
    display = plugin.show("A")
    plugin.answer(display, "A1.1")                                            # CV-12
    for prof in "BCDEF":
        assert plugin.show(prof)
    plugin.answer(plugin.show("G"), "A1.3")                                   # CV-11
    assert plugin.decide("G")["motivo_nao_exibir"] == "encerrado_regra"
    assert plugin.decide("H")["exibir"] is False


# --- red e-SUS APS ------------------------------------------------------------------

def test_v13_gives_only_the_answering_professional_one_extra_display(client):
    plugin = Plugin(client, new_cpf())
    create(client, plugin.cpf, "vermelho", "esus_aps")
    plugin.answer(plugin.show("A"), "V1.3")
    assert plugin.decide("B") == {**plugin.decide("B"), "exibir": False, "motivo_nao_exibir": "encerrado_regra"}
    assert plugin.decide("A")["exibir"] is True                               # CV-5: extra display
    assert plugin.show("A")
    assert plugin.decide("A")["exibir"] is False                              # closed after it
    [cycle] = history(client, plugin.cpf)
    assert (cycle["estado"], cycle["motivo_encerramento"]) == ("encerrado_regra", "negou_explicitamente")


def test_v14_limit_of_three_with_extra_display_outside_the_count(client):
    plugin = Plugin(client, new_cpf())
    create(client, plugin.cpf, "vermelho", "esus_aps")
    plugin.show("A")
    plugin.show("B")
    display = plugin.show("C")
    plugin.answer(display, "V1.4")                                            # 3 seen: limit reached
    assert plugin.decide("D")["motivo_nao_exibir"] == "limite_de_profissionais"   # CV-7
    assert plugin.decide("C")["exibir"] is True                               # CV-8
    plugin.show("C")
    assert plugin.decide("C")["exibir"] is False
    [cycle] = history(client, plugin.cpf)
    assert (cycle["estado"], cycle["motivo_encerramento"]) == ("encerrado_regra", "limite_de_profissionais")


def test_v14_below_limit_keeps_displaying(client):
    plugin = Plugin(client, new_cpf())
    create(client, plugin.cpf, "vermelho", "esus_aps")
    plugin.answer(plugin.show("A"), "V1.4")
    assert plugin.show("B")
    assert plugin.decide("C")["exibir"] is True                               # CV-6: 2 seen, limit 3
    assert plugin.show("C")
    # 3 seen: closed for everyone but A, who is still owed the extra display.
    assert plugin.decide("D")["motivo_nao_exibir"] == "limite_de_profissionais"
    assert plugin.decide("A")["exibir"] is True


def test_last_answer_applies_v15_then_v11(client):
    plugin = Plugin(client, new_cpf())
    create(client, plugin.cpf, "vermelho", "esus_aps")
    plugin.answer(plugin.show("A"), "V1.5")
    for prof in "BCDE":
        plugin.show(prof)
    plugin.answer(plugin.show("F"), "V1.1")                                   # CV-9
    assert plugin.decide("Z")["exibir"] is True


# --- red SINAN and priority -----------------------------------------------------------

def test_sinan_notifying_unit_falls_through_to_yellow(client):
    plugin = Plugin(client, new_cpf())
    sinan_id = create(client, plugin.cpf, "vermelho", "sinan", unidade_notificadora_cnes=UNIT)
    yellow_id = create(client, plugin.cpf, "amarelo", "esus_aps")
    assert plugin.decide("A", UNIT)["alerta_id"] == yellow_id                 # CV-3
    answer = plugin.decide("A", OTHER_UNIT)                                   # CV-1
    assert (answer["alerta_id"], answer["metodo_identificacao"]) == (sinan_id, "notificacao_sinan")
    assert answer["banco_origem_identificacao"] == "Sinan - Violências"


def test_sinan_alone_in_notifying_unit_is_not_displayed(client):
    plugin = Plugin(client, new_cpf())
    create(client, plugin.cpf, "vermelho", "sinan", unidade_notificadora_cnes=UNIT)
    assert plugin.decide("A", UNIT) == {                                       # CV-2
        "exibir": False, "motivo_nao_exibir": "unidade_notificadora", "relacionado": False,
        "alerta_id": None, "metodo_identificacao": None, "data_identificacao": None,
        "banco_origem_identificacao": None, "id_registro_identificacao": None,
    }


# --- events and queries -----------------------------------------------------------------

def test_query_alone_records_nothing(client, sql):
    plugin = Plugin(client, new_cpf())
    alerta_id = create(client, plugin.cpf, "amarelo", "esus_aps")
    for prof in "ABCDEFG":
        assert plugin.decide(prof)["exibir"] is True                          # CV-17
    assert sql("SELECT count(*) FROM monitoramento.display WHERE alerta_id = %s", alerta_id) == [(0,)]
    # Each decision is an alerta_resposta row (spec 6.2), never with the submitted identifiers.
    rows = sql("""SELECT profissional_id, unidade_cnes, atendimento_id, exibir, motivo_nao_exibir,
                         (SELECT count(*) FROM monitoramento.alerta_resposta_identificador i
                          WHERE i.resposta_id = r.id)
                  FROM monitoramento.alerta_resposta r
                  WHERE alerta_id = %s AND endpoint = '/api/v1/alertas/exibicao' ORDER BY served_at""",
               alerta_id)
    assert [r[0] for r in rows] == list("ABCDEFG")
    assert all(r[1:] == (UNIT, "ATD-1", True, None, 0) for r in rows)


def test_resent_events_change_nothing(client, sql):
    plugin = Plugin(client, new_cpf())
    alerta_id = create(client, plugin.cpf, "amarelo", "esus_aps")
    display = plugin.show("A")
    assert plugin.send(display)["duplicados"] == 1                            # CV-19, same evento_id
    plugin.send({**display, "evento_id": str(uuid4())})                       # same exibicao_id
    assert sql("SELECT count(*) FROM monitoramento.display WHERE alerta_id = %s", alerta_id) == [(1,)]


def test_unknown_alerta_id_is_accepted_and_ignored(client):
    plugin = Plugin(client, new_cpf())
    assert plugin.send(plugin.display_event(str(uuid4()), "A"))["aceitos"] == 1


# --- management --------------------------------------------------------------------------

def test_management_lifecycle_and_audit(client, sql):
    cpf = new_cpf()
    plugin = Plugin(client, cpf)
    first = create(client, cpf, "vermelho", "esus_aps")
    body = {"cpf": cpf, "tipo": "vermelho", "origem": "esus_aps", "usuario_id": "admin-hash", "motivo": "x"}

    duplicate = client.post("/api/v1/alertas", headers=HEADERS, json=body)    # CV-22
    assert (duplicate.status_code, duplicate.json()["alerta_id"]) == (409, first)

    removed = client.post(f"/api/v1/alertas/{first}/remover", headers=HEADERS,
                          json={"usuario_id": "admin-hash", "motivo": "teste"})
    assert removed.status_code == 200
    assert plugin.decide("A")["motivo_nao_exibir"] == "sem_alerta"            # CV-23
    again = client.post(f"/api/v1/alertas/{first}/remover", headers=HEADERS,
                        json={"usuario_id": "admin-hash", "motivo": "teste"})
    assert again.status_code == 409

    reactivated = client.post(f"/api/v1/alertas/{first}/reativar", headers=HEADERS,
                              json={"usuario_id": "admin-hash", "motivo": "teste"})
    assert reactivated.status_code == 201                                     # CV-24
    second = reactivated.json()["alerta_id"]
    assert plugin.decide("A")["alerta_id"] == second
    cycles = history(client, cpf)
    assert [(c["alerta_id"], c["estado"], c["reativado_de"], c["acao_manual"]) for c in cycles] == [
        (second, "ativo", first, "reativacao"),
        (first, "substituido", None, "remocao"),
    ]
    superseded = client.post(f"/api/v1/alertas/{first}/reativar", headers=HEADERS,
                             json={"usuario_id": "admin-hash", "motivo": "teste"})
    assert superseded.status_code == 409
    unknown = client.post(f"/api/v1/alertas/{uuid4()}/remover", headers=HEADERS,
                          json={"usuario_id": "admin-hash", "motivo": "teste"})
    assert unknown.status_code == 404

    for missing in ("usuario_id", "motivo"):                                  # CV-25
        response = client.post(f"/api/v1/alertas/{second}/remover", headers=HEADERS,
                               json={"usuario_id": "admin-hash", "motivo": "teste", missing: ""})
        assert response.status_code == 422
        assert isinstance(response.json()["detail"], str)
    assert plugin.decide("A")["alerta_id"] == second

    actions = sql("""SELECT acao, resultado FROM monitoramento.audit_log
                     WHERE alerta_id IN (%s, %s) ORDER BY id""", first, second)
    assert actions == [("criacao", "ok"), ("criacao", "duplicado"), ("remocao", "ok"),
                       ("remocao", "estado_incompativel"), ("reativacao", "ok"),
                       ("reativacao", "estado_incompativel")]


def test_audit_log_is_chained_and_immutable(client, sql):
    create(client, new_cpf(), "amarelo", "esus_aps")
    broken = sql("""
        SELECT count(*) FROM monitoramento.audit_log a
        JOIN monitoramento.audit_log prev ON prev.id = (
            SELECT max(id) FROM monitoramento.audit_log WHERE id < a.id)
        WHERE a.hash_anterior IS DISTINCT FROM sha256(convert_to(row_to_json(prev)::text, 'UTF8'))
    """)
    assert broken == [(0,)]
    with pytest.raises(psycopg.errors.RaiseException):
        sql("UPDATE monitoramento.audit_log SET motivo = 'x'")
    with pytest.raises(psycopg.errors.RaiseException):
        sql("DELETE FROM monitoramento.audit_log")


def test_management_query_rate_limit_per_user(client, monkeypatch):
    monkeypatch.setattr(settings, "MANAGEMENT_QUERY_LIMIT_PER_HOUR", 2)
    params = {"cpf": new_cpf(), "usuario_id": f"user-{uuid4()}"}
    codes = [client.get("/api/v1/alertas", headers=HEADERS, params=params).status_code for _ in range(3)]
    assert codes == [200, 200, 429]


# --- base update and relation route --------------------------------------------------------

def test_base_update_starts_a_new_cycle_even_after_closure(client, sql):
    cpf = new_cpf()
    individuo = 900_000_000 + int(cpf[:6])
    sql("INSERT INTO monitoramento.individuo (id) VALUES (%s)", individuo)
    sql("""INSERT INTO monitoramento.individuo_identificador (individuo_id, tipo_identificador, valor_identificador)
           VALUES (%s, 'cpf', %s)""", individuo, cpf)
    sql("""INSERT INTO monitoramento.individuo_evento
           (individuo_id, tipo_evento, data_identificacao, metodo_identificacao, gera_alerta)
           VALUES (%s, 'violencia', '2026-10-01', 'modelo_classificacao_provavel', true)""", individuo)
    sql("SELECT monitoramento.sincronizar_ciclos('v1')")
    plugin = Plugin(client, cpf)
    old = plugin.decide("A")["alerta_id"]
    plugin.answer(plugin.show("A"), "A1.3")
    assert plugin.decide("A")["exibir"] is False

    # Same base again: nothing changes.
    assert sql("SELECT monitoramento.sincronizar_ciclos('v1')") == [(0,)]
    # New identification date = new event (dates are immutable): new cycle, shown as new (CV-16).
    sql("""INSERT INTO monitoramento.individuo_evento
           (individuo_id, tipo_evento, data_identificacao, metodo_identificacao, gera_alerta)
           VALUES (%s, 'violencia', '2026-11-20', 'modelo_classificacao_provavel', true)""", individuo)
    sql("SELECT monitoramento.sincronizar_ciclos('v1')")
    answer = plugin.decide("A")
    assert answer["exibir"] is True and answer["alerta_id"] != old
    assert [c["estado"] for c in history(client, cpf)] == ["ativo", "substituido"]

    relation = client.post("/api/v1/relacao/violencia", headers=HEADERS,
                           json={"identificadores": [{"tipo": "cpf", "valor": cpf}]})
    assert relation.json()["alerta_id"] == answer["alerta_id"]


def test_identification_date_is_immutable(sql):
    individuo = 800_000_000 + int(new_cpf()[:6])
    sql("INSERT INTO monitoramento.individuo (id) VALUES (%s)", individuo)
    sql("""INSERT INTO monitoramento.individuo_evento
           (individuo_id, tipo_evento, data_identificacao, metodo_identificacao,
            banco_origem_identificacao, id_registro_identificacao, gera_alerta, cnes_registro)
           VALUES (%s, 'violencia', '2026-10-01', 'notificacao_sinan', 'Sinan - Violências', 'S-1', true, '1234567')""",
        individuo)
    with pytest.raises(psycopg.errors.RaiseException):
        sql("UPDATE monitoramento.individuo_evento SET data_identificacao = '2026-11-01' WHERE individuo_id = %s",
            individuo)
    # Other columns stay updatable (the loader refreshes gera_alerta and cnes_registro).
    sql("UPDATE monitoramento.individuo_evento SET gera_alerta = false, cnes_registro = '7654321' "
        "WHERE individuo_id = %s", individuo)
    # The same source record with another date is a separate event.
    sql("""INSERT INTO monitoramento.individuo_evento
           (individuo_id, tipo_evento, data_identificacao, metodo_identificacao,
            banco_origem_identificacao, id_registro_identificacao, gera_alerta)
           VALUES (%s, 'violencia', '2026-11-01', 'notificacao_sinan', 'Sinan - Violências', 'S-1', true)""",
        individuo)
    assert sql("SELECT count(*) FROM monitoramento.individuo_evento WHERE individuo_id = %s", individuo) == [(2,)]



# --- design V2 ------------------------------------------------------------------------------

def test_extra_display_does_not_depend_on_event_arrival_order(client):
    """The display after a V1.3 answer arrives first, the answer later: no display stays owed."""
    plugin = Plugin(client, new_cpf())
    create(client, plugin.cpf, "vermelho", "esus_aps")
    first = plugin.show("A")
    answer_time = plugin._tick()
    later_display = plugin.display_event(first["alerta_id"], "A")             # after the answer
    plugin.send(later_display)
    plugin.send({**first, "evento_id": str(uuid4()), "evento": "feedback_enviado", "ocorrido_em": answer_time,
                 "feedback_id": str(uuid4()), "etapa1_opcao_id": "V1.3", "etapa2_pergunta_id": "P2-C",
                 "etapa2_opcoes_ids": []})
    # The extra display already happened, so the alert closes when the answer arrives.
    assert plugin.decide("A") == {**plugin.decide("A"), "exibir": False, "motivo_nao_exibir": "encerrado_regra"}
    [cycle] = history(client, plugin.cpf)
    assert (cycle["estado"], cycle["motivo_encerramento"]) == ("encerrado_regra", "negou_explicitamente")


def test_admin_alert_has_its_own_manual_event_untouched_by_the_loader(client, sql):
    cpf = new_cpf()
    alerta_id = create(client, cpf, "vermelho", "sinan", unidade_notificadora_cnes=UNIT)
    [event] = sql("""SELECT ie.origem_carga, ie.banco_origem_identificacao::text, ie.cnes_registro,
                            ie.id_registro_identificacao LIKE 'manual-%%', c.inicio_ciclo, c.regras_versao
                     FROM monitoramento.alert_cycle c
                     JOIN monitoramento.individuo_evento ie ON ie.id = c.individuo_evento_id
                     WHERE c.alerta_id = %s""", alerta_id)
    assert event == ("manual", "Sinan - Violências", UNIT, True, "criacao_manual", "v1")
    # A base sync leaves the admin-created alert as it is.
    sql("SELECT monitoramento.sincronizar_ciclos('v1')")
    assert [c["alerta_id"] for c in history(client, cpf)] == [alerta_id]


def test_cycle_must_match_its_event(sql):
    individuo = 700_000_000 + int(new_cpf()[:6])
    sql("INSERT INTO monitoramento.individuo (id) VALUES (%s)", individuo)
    [(evento,)] = sql("""INSERT INTO monitoramento.individuo_evento
                         (individuo_id, tipo_evento, data_identificacao, metodo_identificacao, gera_alerta)
                         VALUES (%s, 'violencia', '2026-10-01', 'modelo_classificacao_provavel', true)
                         RETURNING id""", individuo)
    with pytest.raises(psycopg.errors.ForeignKeyViolation):
        sql("""INSERT INTO monitoramento.alert_cycle
               (alerta_id, individuo_evento_id, individuo_id, metodo_identificacao, regras_versao, inicio_ciclo)
               VALUES (%s, %s, %s, 'notificacao_sinan', 'v1', 'carga')""", uuid4(), evento, individuo)


def test_daily_counts_by_reason_cover_queries_without_alert(client, sql):
    plugin = Plugin(client, new_cpf())
    create(client, plugin.cpf, "vermelho", "sinan", unidade_notificadora_cnes=UNIT)
    before = dict(sql("""SELECT motivo_nao_exibir, sum(total_chamadas) FROM monitoramento.metricas_diarias_endpoint
                 WHERE endpoint = '/api/v1/alertas/exibicao' AND data = current_date
                 GROUP BY motivo_nao_exibir"""))
    plugin.decide("A", UNIT)                                   # unidade_notificadora
    plugin.decide("A", OTHER_UNIT)                             # shown
    Plugin(client, new_cpf()).decide("A")                      # patient without alert: sem_alerta
    after = dict(sql("""SELECT motivo_nao_exibir, sum(total_chamadas) FROM monitoramento.metricas_diarias_endpoint
                 WHERE endpoint = '/api/v1/alertas/exibicao' AND data = current_date
                 GROUP BY motivo_nao_exibir"""))
    delta = {k: after.get(k, 0) - before.get(k, 0) for k in after}
    assert {k: v for k, v in delta.items() if v} == {"unidade_notificadora": 1, "n_a": 1, "sem_alerta": 1}


def test_admin_alert_never_exposes_its_placeholder_record_id(client):
    cpf = new_cpf()
    alerta_id = create(client, cpf, "amarelo", "esus_aps")
    shown = Plugin(client, cpf).decide("A")
    assert (shown["alerta_id"], shown["id_registro_identificacao"]) == (alerta_id, None)
    relation = client.post("/api/v1/relacao/violencia", headers=HEADERS,
                           json={"identificadores": [{"tipo": "cpf", "valor": cpf}]}).json()
    assert (relation["alerta_id"], relation["id_registro_identificacao"]) == (alerta_id, None)



def closure_events(sql, alerta_id):
    """The alerta_encerrado rows Vital wrote for an alert (Vital 6.1): (created_by, payload)."""
    return sql("""SELECT created_by, payload FROM monitoramento.telemetria_evento
                  WHERE alerta_id = %s AND evento = 'alerta_encerrado'""", alerta_id)


def test_closure_is_an_event_with_the_feedback_that_caused_it(client, sql):
    """Final spec 8.3 (alerta_encerrado.feedback_id), CE-6, CE-7; Vital 6.1."""
    plugin = Plugin(client, new_cpf())
    alerta_id = create(client, plugin.cpf, "amarelo", "esus_aps")
    denial = plugin.answer(plugin.show("A"), "A1.3")
    [(author, payload)] = closure_events(sql, alerta_id)
    assert author == "servico_alertas"
    assert (payload["motivo_encerramento"], payload["feedback_id"], payload["alerta_id"]) == (
        "negou_explicitamente", denial, alerta_id)
    [(evento,)] = sql("SELECT evento FROM monitoramento.telemetria_evento WHERE evento_id = %s",
                      payload["evento_causador_id"])
    assert evento == "feedback_enviado"

    # A limit reached by displays: caused by the 4th display, with no feedback; written once (CE-7).
    plugin = Plugin(client, new_cpf())
    alerta_id = create(client, plugin.cpf, "amarelo", "esus_aps")
    for prof in "ABCD":
        plugin.show(prof)
    [(_, payload)] = closure_events(sql, alerta_id)
    assert (payload["motivo_encerramento"], payload["feedback_id"]) == ("limite_de_profissionais", None)


def test_manual_removal_is_a_closure_event(client, sql):
    alerta_id = create(client, new_cpf(), "amarelo", "esus_aps")
    client.post(f"/api/v1/alertas/{alerta_id}/remover", headers=HEADERS, json={"usuario_id": "a", "motivo": "m"})
    [(_, payload)] = closure_events(sql, alerta_id)
    assert (payload["motivo_encerramento"], payload["feedback_id"]) == ("removido_manual", None)


DIAGRAM = Path(__file__).resolve().parents[1] / "docs" / "diagrams" / "db-model-v2.mmd"


def diagram_tables() -> dict[str, set[str]]:
    """{table: column names} drawn in the V2 diagram (legend boxes and removed tables left out)."""
    tables: dict[str, set[str]] = {}
    current = None
    for line in DIAGRAM.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if match := re.fullmatch(r"(\w+) \{", line):
            current = match.group(1)
            tables[current] = set()
        elif line == "}":
            current = None
        elif current and line and not line.startswith("%%"):
            tables[current].add(line.split()[1])
    removed = {"alerta"}
    return {t: cols for t, cols in tables.items() if not t.startswith("LEGEND") and t not in removed}


def test_schema_is_exactly_the_v2_diagram(sql):
    """docs/diagrams/db-model-v2.mmd is the source of truth: same tables, same columns."""
    rows = sql("""SELECT c.table_name, c.column_name FROM information_schema.columns c
                  JOIN information_schema.tables t
                    ON t.table_schema = c.table_schema AND t.table_name = c.table_name
                  WHERE c.table_schema = 'monitoramento' AND t.table_type = 'BASE TABLE'""")
    schema: dict[str, set[str]] = {}
    for table, column in rows:
        schema.setdefault(table, set()).add(column)
    schema.pop("flyway_schema_history", None)
    assert schema == diagram_tables()
