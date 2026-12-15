"""Display rules (Vital spec ch. 5), as pure functions. IDs refer to spec ch. 10."""

from uuid import uuid4

import pytest

from app.services.display_rules import (
    ALERT_KINDS,
    PROFESSIONAL_LIMITS,
    RULES_VERSION,
    CycleState,
    Decision,
    choose,
    closure_reason,
    decide,
    method_for,
)

UNIT = "1234567"
OTHER_UNIT = "7654321"


def cycle(codigo, **kw):
    return CycleState(uuid4(), codigo, kw.pop("estado", "ativo"), kw.pop("motivo", None),
                      kw.pop("regras_versao", RULES_VERSION), **kw)


def sinan(**kw):
    return cycle("notificacao_sinan", **kw)


def red(**kw):
    return cycle("modelo_semantica_explicita", **kw)


def yellow(**kw):
    return cycle("modelo_classificacao_provavel", **kw)


def shown(state, *, unit=UNIT, pending=False):
    decision = decide(state, unidade_cnes=unit, extra_display_owed=pending)
    return decision.exibir, decision.motivo_nao_exibir


# --- red SINAN ----------------------------------------------------------------

@pytest.mark.parametrize("answer", [None, "V1.1", "V1.3", "V1.4", "V1.5"])
def test_cv1_sinan_in_another_unit_always_displays(answer):
    assert shown(sinan(ultima_resposta=answer, cnes_registro=OTHER_UNIT,
                       profissionais_vistos=50)) == (True, None)
    assert closure_reason(sinan(ultima_resposta=answer)) is None


def test_cv2_sinan_in_notifying_unit_is_not_displayed():
    assert shown(sinan(cnes_registro=UNIT)) == (False, "unidade_notificadora")


@pytest.mark.parametrize("notifying", [None, "", "123", "abcdefg"])
def test_d7_unknown_notifying_unit_displays(notifying):
    assert shown(sinan(cnes_registro=notifying)) == (True, None)


def test_cv3_sinan_suppressed_by_unit_falls_through_to_yellow():
    blocked = decide(sinan(cnes_registro=UNIT), unidade_cnes=UNIT, extra_display_owed=False)
    second = yellow()
    chosen = choose([blocked, decide(second, unidade_cnes=UNIT, extra_display_owed=False)])
    assert (chosen.alerta_id, chosen.exibir) == (second.alerta_id, True)


# --- red e-SUS APS ------------------------------------------------------------

@pytest.mark.parametrize("answer", [None, "V1.1", "V1.2", "V1.5"])
def test_cv4_cv9_red_esus_without_denial_displays_without_limit(answer):
    assert shown(red(ultima_resposta=answer, profissionais_vistos=40)) == (True, None)


def test_cv5_v13_hides_from_everyone_except_the_owed_extra_display():
    state = red(ultima_resposta="V1.3", profissionais_vistos=1)
    assert shown(state) == (False, "encerrado_regra")
    assert shown(state, pending=True) == (True, None)
    assert closure_reason(state) == "negou_explicitamente"


@pytest.mark.parametrize("seen, expected", [(0, True), (1, True), (2, True), (3, False), (5, False)])
def test_cv6_cv7_v14_limit_of_three_professionals(seen, expected):
    state = red(ultima_resposta="V1.4", profissionais_vistos=seen)
    assert shown(state)[0] is expected
    assert (closure_reason(state) == "limite_de_profissionais") is (not expected)


def test_cv8_v14_extra_display_is_outside_the_count():
    assert shown(red(ultima_resposta="V1.4", profissionais_vistos=3), pending=True) == (True, None)


# --- yellow -------------------------------------------------------------------

def test_cv10_yellow_never_displayed_displays():
    assert shown(yellow()) == (True, None)


def test_cv11_yellow_denied_stops_for_everyone():
    state = yellow(ultima_resposta="A1.3", profissionais_vistos=1)
    assert shown(state) == (False, "encerrado_regra")
    assert closure_reason(state) == "negou_explicitamente"


@pytest.mark.parametrize("answer", ["A1.1", "A1.2"])
def test_cv12_yellow_reported_keeps_displaying_without_limit(answer):
    assert shown(yellow(ultima_resposta=answer, profissionais_vistos=12)) == (True, None)


@pytest.mark.parametrize("answer", [None, "A1.4", "A1.5"])
def test_cv13_cv14_yellow_limit_of_four_professionals(answer):
    assert shown(yellow(ultima_resposta=answer, profissionais_vistos=3)) == (True, None)
    assert shown(yellow(ultima_resposta=answer, profissionais_vistos=4)) == (False, "limite_de_profissionais")


def test_cv15_count_is_professionals_not_displays():
    # One professional with many displays is profissionais_vistos=1.
    assert shown(yellow(ultima_resposta="A1.4", profissionais_vistos=1)) == (True, None)


# --- states and choice ----------------------------------------------------------

@pytest.mark.parametrize("estado, motivo, expected", [
    ("removido_manual", "removido_manual", "sem_alerta"),
    ("substituido", None, "sem_alerta"),
    ("encerrado_regra", "negou_explicitamente", "encerrado_regra"),
    ("encerrado_regra", "limite_de_profissionais", "limite_de_profissionais"),
])
def test_only_active_cycles_display(estado, motivo, expected):
    for factory in (sinan, red, yellow):
        assert shown(factory(estado=estado, motivo=motivo), pending=True) == (False, expected)


def test_no_display_reports_the_highest_priority_reason():
    first = Decision(uuid4(), False, "unidade_notificadora")
    assert choose([first, Decision(uuid4(), False, "limite_de_profissionais")]) == first


def test_no_cycles_is_sem_alerta():
    assert choose([]) == Decision(None, False, "sem_alerta")


# --- type mapping and rule versions (kept in code, design V2) ----------------

def test_alert_kinds_map_type_origin_and_priority():
    assert [(m, k.tipo, k.origem, k.prioridade) for m, k in sorted(ALERT_KINDS.items(), key=lambda i: i[1].prioridade)] == [
        ("notificacao_sinan", "vermelho", "sinan", 1),
        ("modelo_semantica_explicita", "vermelho", "esus_aps", 2),
        ("modelo_classificacao_provavel", "amarelo", "esus_aps", 3),
    ]
    assert method_for("amarelo", "esus_aps") == "modelo_classificacao_provavel"
    assert method_for("amarelo", "sinan") is None


def test_limits_come_from_the_pinned_rules_version(monkeypatch):
    monkeypatch.setitem(PROFESSIONAL_LIMITS, "v-test", {"modelo_classificacao_provavel": 2})
    old = yellow(profissionais_vistos=2)
    new = yellow(profissionais_vistos=2, regras_versao="v-test")
    assert shown(old) == (True, None)
    assert shown(new) == (False, "limite_de_profissionais")


def test_unknown_rules_version_fails_loudly():
    with pytest.raises(ValueError, match="Unknown rules version"):
        closure_reason(yellow(regras_versao="v999"))
