"""Alert services with their repositories mocked: the decisions and records between routes and SQL."""

import asyncio
from dataclasses import replace
from datetime import date, datetime, timezone
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from sqlalchemy.exc import IntegrityError

from app.db.repositories.cycle_repo import CycleRow
from app.schemas.telemetry import NEXT_QUESTION, DisplayEvent, FeedbackEvent
from app.services.cycle_events import CycleEventProcessor
from app.services.display_rules import CycleState
from app.services.display_service import DisplayQuery, DisplayService
from app.services.exceptions import (
    AlertAlreadyActiveError,
    AlertNotFoundError,
    AlertStateConflictError,
    ConflictingIdentifiersError,
)
from app.services.management_service import Caller, ManagementService, NewAlert

UNIT = "1234567"
T0 = datetime(2026, 11, 30, 10, 0, tzinfo=timezone.utc)
QUERY = DisplayQuery(endpoint="/api/v1/alertas/exibicao", identifier_pairs=[("cpf", "04335193041")],
                     profissional_id="A", unidade_cnes=UNIT, atendimento_id="ATD-1")
CALLER = Caller(usuario_id="admin", cliente="key-fp", ip_origem="10.0.0.1")


def run(coro):
    return asyncio.run(coro)


def cycle(codigo, *, estado="ativo", motivo=None, last=None, seen=0, cnes=None, owed=False,
          still_alerts=True, inicio="carga") -> CycleRow:
    return CycleRow(
        state=CycleState(uuid4(), codigo, estado, motivo, "v1", ultima_resposta=last,
                         profissionais_vistos=seen, cnes_registro=cnes),
        individuo_id=7, individuo_evento_id=12, inicio_ciclo=inicio, anterior_id=None,
        criado_em=T0, encerrado_em=None, data_identificacao=date(2026, 10, 1),
        banco_origem_identificacao="e-SUS APS", id_registro_identificacao=None,
        source_still_alerts=still_alerts, extra_display_owed=owed,
    )


# --- display decision ----------------------------------------------------------------------

@pytest.fixture
def display():
    service = DisplayService()
    service._relation_repo = AsyncMock()
    service._relation_repo.find_individuals.return_value = [7]
    service._cycle_repo = AsyncMock()
    service._alert_repo = AsyncMock()
    service._metrics_repo = AsyncMock()
    return service, AsyncMock()


def test_blocked_sinan_falls_through_and_the_shown_alert_is_recorded(display):
    service, db = display
    sinan = cycle("notificacao_sinan", cnes=UNIT)
    yellow = cycle("modelo_classificacao_provavel")
    service._cycle_repo.current_cycles_for_display.return_value = [sinan, yellow]

    answer = run(service.decide(db, QUERY))

    assert (answer.decision.exibir, answer.cycle) == (True, yellow)
    recorded = service._alert_repo.record_display_decision.call_args.kwargs
    assert (recorded["alerta_id"], recorded["exibir"], recorded["motivo_nao_exibir"]) == (
        yellow.state.alerta_id, True, None)
    assert (recorded["profissional_id"], recorded["unidade_cnes"], recorded["atendimento_id"]) == ("A", UNIT, "ATD-1")
    metric = service._metrics_repo.increment_daily.call_args.kwargs
    assert (metric["identification_method"], metric["positive"], metric["reason_not_shown"]) == (
        "modelo_classificacao_provavel", True, None)
    db.commit.assert_awaited_once()


def test_hidden_alert_reports_the_highest_priority_reason(display):
    service, db = display
    red = cycle("modelo_semantica_explicita", last="V1.4", seen=3)
    service._cycle_repo.current_cycles_for_display.return_value = [red]

    answer = run(service.decide(db, QUERY))

    assert (answer.decision.exibir, answer.decision.motivo_nao_exibir, answer.cycle) == (
        False, "limite_de_profissionais", None)
    assert service._alert_repo.record_display_decision.call_args.kwargs["alerta_id"] == red.state.alerta_id
    assert service._metrics_repo.increment_daily.call_args.kwargs["reason_not_shown"] == "limite_de_profissionais"


def test_owed_extra_display_shows_a_hidden_red_alert(display):
    service, db = display
    service._cycle_repo.current_cycles_for_display.return_value = [
        cycle("modelo_semantica_explicita", last="V1.3", seen=1, owed=True)]
    assert run(service.decide(db, QUERY)).decision.exibir is True


@pytest.mark.parametrize("found", [
    cycle("modelo_classificacao_provavel", estado="removido_manual", motivo="removido_manual"),
    cycle("modelo_classificacao_provavel", still_alerts=False),
])
def test_removed_alert_or_source_without_alert_is_sem_alerta_without_exposing_the_id(display, found):
    service, db = display
    service._cycle_repo.current_cycles_for_display.return_value = [found]
    answer = run(service.decide(db, QUERY))
    assert (answer.decision.alerta_id, answer.decision.motivo_nao_exibir) == (None, "sem_alerta")
    # Recorded with the id it evaluated, so the history can explain it.
    assert service._alert_repo.record_display_decision.call_args.kwargs["alerta_id"] == found.state.alerta_id


def test_patient_without_alert_is_only_counted(display):
    service, db = display
    service._relation_repo.find_individuals.return_value = []
    answer = run(service.decide(db, QUERY))
    assert (answer.decision.exibir, answer.decision.motivo_nao_exibir) == (False, "sem_alerta")
    service._cycle_repo.current_cycles_for_display.assert_not_awaited()
    service._alert_repo.record_display_decision.assert_not_awaited()
    assert service._metrics_repo.increment_daily.call_args.kwargs["reason_not_shown"] == "sem_alerta"


def test_conflicting_identifiers_raise_without_recording(display):
    service, db = display
    service._relation_repo.find_individuals.return_value = [1, 2]
    with pytest.raises(ConflictingIdentifiersError):
        run(service.decide(db, QUERY))
    service._metrics_repo.increment_daily.assert_not_awaited()
    db.commit.assert_not_awaited()


def test_recording_failure_does_not_fail_the_decision(display):
    service, db = display
    service._cycle_repo.current_cycles_for_display.return_value = [cycle("modelo_classificacao_provavel")]
    service._alert_repo.record_display_decision.side_effect = RuntimeError("db down")
    assert run(service.decide(db, QUERY)).decision.exibir is True
    db.rollback.assert_awaited_once()


# --- management ------------------------------------------------------------------------------

@pytest.fixture
def management():
    service = ManagementService()
    service._cycles = AsyncMock()
    service._individuals = AsyncMock()
    service._individuals.find_individuals.return_value = [7]
    service._cycles.current_cycle_of.return_value = None
    service._cycles.create_manual_event.return_value = 99
    service._events = AsyncMock()
    service._audit = AsyncMock()
    return service, AsyncMock()


def audits(service):
    return [(c.kwargs["entry"].acao, c.kwargs["entry"].resultado) for c in service._audit.append.call_args_list]


NEW_SINAN = NewAlert(cpf="10132960443", tipo="vermelho", origem="sinan", unidade_notificadora_cnes=UNIT, motivo="m")


def test_create_makes_a_manual_event_and_a_cycle(management):
    service, db = management
    alerta_id = run(service.create(db, alert=NEW_SINAN, caller=CALLER))

    event = service._cycles.create_manual_event.call_args.kwargs
    assert (event["metodo"], event["banco_origem"], event["cnes_registro"]) == (
        "notificacao_sinan", "Sinan - Violências", UNIT)
    inserted = service._cycles.insert_cycle.call_args.kwargs["cycle"]
    assert inserted == {
        "alerta_id": alerta_id, "individuo_evento_id": 99, "individuo_id": 7,
        "metodo_identificacao": "notificacao_sinan", "regras_versao": "v1",
        "inicio_ciclo": "criacao_manual", "anterior_id": None,
    }
    assert audits(service) == [("criacao", "ok")]
    db.commit.assert_awaited_once()


def test_create_for_unknown_cpf_creates_the_individual(management):
    service, db = management
    service._individuals.find_individuals.return_value = []
    service._cycles.create_individual.return_value = -1
    run(service.create(db, alert=NEW_SINAN, caller=CALLER))
    assert service._cycles.insert_cycle.call_args.kwargs["cycle"]["individuo_id"] == -1


def test_create_replaces_a_closed_current_cycle(management):
    service, db = management
    closed = uuid4()
    service._cycles.current_cycle_of.return_value = (closed, "encerrado_regra")
    run(service.create(db, alert=NEW_SINAN, caller=CALLER))
    service._cycles.supersede.assert_awaited_once_with(db, alerta_id=closed)
    assert service._cycles.insert_cycle.call_args.kwargs["cycle"]["anterior_id"] == closed


def test_create_with_active_alert_is_refused_and_audited(management):
    service, db = management
    active = uuid4()
    service._cycles.current_cycle_of.return_value = (active, "ativo")
    with pytest.raises(AlertAlreadyActiveError) as exc:
        run(service.create(db, alert=NEW_SINAN, caller=CALLER))
    assert exc.value.alerta_id == active
    service._cycles.create_manual_event.assert_not_awaited()
    db.rollback.assert_awaited_once()
    assert audits(service) == [("criacao", "duplicado")]
    assert service._audit.append.call_args.kwargs["entry"].alerta_id == active


def test_concurrent_create_answers_as_duplicate(management):
    service, db = management
    winner = uuid4()
    service._cycles.current_cycle_of.side_effect = [None, (winner, "ativo")]
    service._cycles.insert_cycle.side_effect = IntegrityError("insert", {}, Exception("unique"))
    with pytest.raises(AlertAlreadyActiveError) as exc:
        run(service.create(db, alert=NEW_SINAN, caller=CALLER))
    assert exc.value.alerta_id == winner


def test_remove_only_active_alerts(management):
    service, db = management
    removable = cycle("modelo_classificacao_provavel")
    service._cycles.get_cycle.return_value = removable
    run(service.remove(db, alerta_id=removable.state.alerta_id, motivo="m", caller=CALLER))
    closed = service._cycles.close_cycle.call_args.kwargs
    assert closed["estado"] == "removido_manual"
    # The dashboard gets a closure with reason removido_manual (Vital 6.1, 7.3).
    assert service._events.record_closure.call_args.kwargs == {
        "alerta_id": removable.state.alerta_id, "at": closed["at"], "motivo": "removido_manual"}

    service._cycles.get_cycle.return_value = cycle("modelo_classificacao_provavel", estado="encerrado_regra",
                                                   motivo="negou_explicitamente")
    with pytest.raises(AlertStateConflictError):
        run(service.remove(db, alerta_id=uuid4(), motivo="m", caller=CALLER))
    assert audits(service) == [("remocao", "ok"), ("remocao", "estado_incompativel")]


def test_reactivate_starts_a_new_cycle_on_the_same_event(management):
    service, db = management
    closed = cycle("modelo_semantica_explicita", estado="encerrado_regra", motivo="negou_explicitamente")
    service._cycles.get_cycle.return_value = closed
    new_id = run(service.reactivate(db, alerta_id=closed.state.alerta_id, motivo="m", caller=CALLER))
    service._cycles.supersede.assert_awaited_once_with(db, alerta_id=closed.state.alerta_id)
    assert service._cycles.insert_cycle.call_args.kwargs["cycle"] == {
        "alerta_id": new_id, "individuo_evento_id": 12, "individuo_id": 7,
        "metodo_identificacao": "modelo_semantica_explicita", "regras_versao": "v1",
        "inicio_ciclo": "reativacao", "anterior_id": closed.state.alerta_id,
    }


@pytest.mark.parametrize("estado", ["ativo", "substituido"])
def test_reactivate_refuses_active_or_superseded(management, estado):
    service, db = management
    service._cycles.get_cycle.return_value = cycle("modelo_classificacao_provavel", estado=estado)
    with pytest.raises(AlertStateConflictError):
        run(service.reactivate(db, alerta_id=uuid4(), motivo="m", caller=CALLER))
    service._cycles.insert_cycle.assert_not_awaited()


def test_unknown_alert_is_not_found_and_audited(management):
    service, db = management
    service._cycles.get_cycle.return_value = None
    missing = uuid4()
    with pytest.raises(AlertNotFoundError):
        run(service.reactivate(db, alerta_id=missing, motivo="m", caller=CALLER))
    assert audits(service) == [("reativacao", "nao_encontrado")]
    assert service._audit.append.call_args.kwargs["entry"].alerta_id == missing


def test_history_is_audited_even_without_alerts(management):
    service, db = management
    service._individuals.find_individuals.return_value = []
    assert run(service.history(db, cpf="10132960443", caller=CALLER)) == []
    entry = service._audit.append.call_args.kwargs["entry"]
    assert (entry.acao, entry.resultado, entry.individuo_id, entry.ip_origem) == ("consulta", "ok", None, "10.0.0.1")


# --- events ------------------------------------------------------------------------------------

def common(alerta_id, at, prof, evento):
    return dict(evento_id=uuid4(), evento=evento, alerta_id=alerta_id, ocorrido_em=at, exibicao_id=uuid4(),
                profissional_id=prof, profissional_categoria="enfermagem", unidade_cnes=UNIT,
                atendimento_id="ATD-1", plugin_versao="1.0.0", formulario_versao="1.0.0")


def display_event(alerta_id, at=T0, prof="A"):
    return DisplayEvent(**common(alerta_id, at, prof, "alerta_exibido"))


def feedback_event(alerta_id, option, at=T0, prof="A"):
    question = NEXT_QUESTION[option]
    options = [f"{question}.1"] if question == "P2-D" else []
    return FeedbackEvent(**common(alerta_id, at, prof, "feedback_enviado"), feedback_id=uuid4(),
                         etapa1_opcao_id=option, etapa2_pergunta_id=question, etapa2_opcoes_ids=options)


@pytest.fixture
def processor():
    repo = AsyncMock()
    repo.insert_display.return_value = True
    repo.insert_feedback.return_value = True
    repo.close_cycle.return_value = True
    events = AsyncMock()
    repo.events = events  # the closure events, reachable from the tests
    return CycleEventProcessor(repo, events), repo, AsyncMock()


def known(repo, *cycles):
    """The repository holds these cycles: lock_ids finds them, lock_cycles reads them."""
    repo.lock_ids.return_value = {c.state.alerta_id for c in cycles}
    repo.lock_cycles.return_value = {c.state.alerta_id: c for c in cycles}


def test_unknown_alert_events_change_nothing(processor):
    service, repo, db = processor
    known(repo)
    run(service.apply(db, [display_event(uuid4())]))
    repo.insert_display.assert_not_awaited()


def test_denial_closes_once_nothing_is_owed_and_records_its_cause(processor):
    service, repo, db = processor
    denial = uuid4()
    red = replace(cycle("modelo_semantica_explicita", last="V1.3", seen=1), ultima_resposta_feedback_id=denial)
    known(repo, red)
    at = T0.replace(minute=5)
    event = feedback_event(red.state.alerta_id, "V1.3", at=at)
    run(service.apply(db, [event]))
    assert repo.close_cycle.call_args.kwargs == {
        "alerta_id": red.state.alerta_id, "estado": "encerrado_regra", "motivo": "negou_explicitamente", "at": at,
    }
    # The dashboard's alerta_encerrado carries the feedback that caused it (spec 8.3, CE-6).
    assert repo.events.record_closure.call_args.kwargs == {
        "alerta_id": red.state.alerta_id, "at": at, "motivo": "negou_explicitamente",
        "feedback_id": denial, "cause": event.evento_id,
    }


@pytest.mark.parametrize("codigo, last, seen, feedback_recorded", [
    ("modelo_semantica_explicita", "V1.4", 3, True),     # the V1.4 answer reached the red limit
    ("modelo_classificacao_provavel", "A1.4", 4, False),  # displays reached the yellow limit
])
def test_limit_closure_names_a_feedback_only_when_an_answer_caused_it(processor, codigo, last, seen, feedback_recorded):
    service, repo, db = processor
    answer = uuid4()
    alert = replace(cycle(codigo, last=last, seen=seen), ultima_resposta_feedback_id=answer)
    known(repo, alert)
    run(service.apply(db, [display_event(alert.state.alerta_id)]))
    closure = repo.events.record_closure.call_args.kwargs
    assert (closure["motivo"], closure["feedback_id"]) == ("limite_de_profissionais", answer if feedback_recorded else None)


def test_owed_extra_display_postpones_closure(processor):
    service, repo, db = processor
    red = replace(cycle("modelo_semantica_explicita", last="V1.3", seen=1), extra_display_owed_to_anyone=True)
    known(repo, red)
    run(service.apply(db, [feedback_event(red.state.alerta_id, "V1.3")]))
    repo.close_cycle.assert_not_awaited()


def test_already_recorded_event_skips_the_closure_check(processor):
    service, repo, db = processor
    yellow = cycle("modelo_classificacao_provavel", last="A1.3", seen=1)
    known(repo, yellow)
    repo.insert_feedback.return_value = False
    run(service.apply(db, [feedback_event(yellow.state.alerta_id, "A1.3")]))
    repo.close_cycle.assert_not_awaited()


def test_displays_are_recorded_before_feedback_at_the_same_instant(processor):
    service, repo, db = processor
    yellow = cycle("modelo_classificacao_provavel")
    known(repo, yellow)
    order = []
    repo.insert_display.side_effect = lambda *a, **k: order.append("display") or True
    repo.insert_feedback.side_effect = lambda *a, **k: order.append("feedback") or True
    alerta = yellow.state.alerta_id
    run(service.apply(db, [feedback_event(alerta, "A1.1"), display_event(alerta)]))
    assert order == ["display", "feedback"]


def test_each_event_is_recorded_in_its_table(processor):
    service, repo, db = processor
    yellow = cycle("modelo_classificacao_provavel")
    known(repo, yellow)
    shown = display_event(yellow.state.alerta_id)
    answered = feedback_event(yellow.state.alerta_id, "A1.1", at=T0.replace(minute=1))
    run(service.apply(db, [shown, answered]))
    assert repo.insert_display.call_args.kwargs["display"] is shown
    assert repo.insert_feedback.call_args.kwargs["feedback"] is answered


def test_no_closure_event_when_the_cycle_was_not_open(processor):
    service, repo, db = processor
    yellow = cycle("modelo_classificacao_provavel", last="A1.3", seen=1)
    known(repo, yellow)
    repo.close_cycle.return_value = False  # closed concurrently: nothing to record
    run(service.apply(db, [feedback_event(yellow.state.alerta_id, "A1.3")]))
    repo.events.record_closure.assert_not_awaited()
