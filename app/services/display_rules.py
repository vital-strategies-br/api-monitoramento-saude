"""Display rules of the alert service (Vital spec, chapter 5). Pure functions, no I/O.

The rules, their limits and the alert types live here, not in the database
(design V2). Each cycle pins the RULES_VERSION it started with, so changing a
limit never re-decides alerts already in progress: add a new version instead.

The state they read is derived from the plugin's confirmed displays and
feedback (tables display and feedback). Where the spec leaves a decision open,
the working proposal of chapter 11 applies:
D1 V1.3 gives one extra display only to whoever answered; others stop at once.
D2 V1.4 limit is 3 distinct professionals.
D3 the count is of professionals, not displays.
D4 the last answer sent in the cycle applies, from any professional.
D7 an empty or invalid notifying unit does not block the display.
"""

import re
from collections.abc import Iterable
from dataclasses import dataclass
from uuid import UUID

# Identification methods (individuo_evento.metodo_identificacao) that generate alerts.
RED_SINAN = "notificacao_sinan"
RED_ESUS = "modelo_semantica_explicita"
YELLOW = "modelo_classificacao_provavel"


@dataclass(frozen=True)
class AlertKind:
    tipo: str          # vermelho | amarelo
    origem: str        # sinan | esus_aps (management API)
    prioridade: int    # lower is evaluated first
    banco_origem: str  # banco_origem_identificacao of the source record

    @property
    def answer_series(self) -> str:
        """Prefix of the modal's step 1 answers for this type: V1.x red, A1.x yellow."""
        return "V" if self.tipo == "vermelho" else "A"


ALERT_KINDS: dict[str, AlertKind] = {
    RED_SINAN: AlertKind("vermelho", "sinan", 1, "Sinan - Violências"),
    RED_ESUS: AlertKind("vermelho", "esus_aps", 2, "e-SUS APS"),
    YELLOW: AlertKind("amarelo", "esus_aps", 3, "e-SUS APS"),
}

# Rules version pinned on every new cycle, and the professional limit per version.
RULES_VERSION = "v1"
PROFESSIONAL_LIMITS: dict[str, dict[str, int]] = {
    "v1": {RED_ESUS: 3, YELLOW: 4},
}


def method_for(tipo: str, origem: str) -> str | None:
    """Identification method of an alert type and origin (management API create)."""
    return next((m for m, k in ALERT_KINDS.items() if (k.tipo, k.origem) == (tipo, origem)), None)


# Cycle states.
ATIVO = "ativo"
ENCERRADO_REGRA = "encerrado_regra"
REMOVIDO_MANUAL = "removido_manual"
SUBSTITUIDO = "substituido"

# How a cycle started (alert_cycle.inicio_ciclo).
INICIO_CARGA = "carga"
INICIO_CRIACAO_MANUAL = "criacao_manual"
INICIO_REATIVACAO = "reativacao"

# motivo_nao_exibir values (contract, chapter 4).
SEM_ALERTA = "sem_alerta"
UNIDADE_NOTIFICADORA = "unidade_notificadora"
LIMITE_DE_PROFISSIONAIS = "limite_de_profissionais"
MOTIVO_ENCERRADO_REGRA = "encerrado_regra"

# motivo_encerramento values.
NEGOU_EXPLICITAMENTE = "negou_explicitamente"
MOTIVO_REMOVIDO_MANUAL = "removido_manual"

# Step 1 answers the rules look at.
RED_DENIED = "V1.3"
RED_NOT_REPORTED = "V1.4"
YELLOW_DENIED = "A1.3"
YELLOW_KEEP = frozenset({"A1.1", "A1.2"})
# Answers on a red e-SUS APS alert that owe the answering professional one
# extra display (RV-4, RV-5): owed until that professional's next display.
EXTRA_DISPLAY_ANSWERS = (RED_DENIED, RED_NOT_REPORTED)

_CNES = re.compile(r"^[0-9]{7}$")


def is_valid_cnes(value: str | None) -> bool:
    return value is not None and _CNES.fullmatch(value) is not None


@dataclass(frozen=True)
class CycleState:
    """What the rules need to know about one cycle."""

    alerta_id: UUID
    codigo: str  # metodo_identificacao
    estado: str
    motivo_encerramento: str | None
    regras_versao: str
    ultima_resposta: str | None = None
    profissionais_vistos: int = 0
    # CNES of the source record; for red SINAN it is the notifying unit (RV-2).
    cnes_registro: str | None = None

    @property
    def professional_limit(self) -> int | None:
        try:
            limits = PROFESSIONAL_LIMITS[self.regras_versao]
        except KeyError:
            raise ValueError(f"Unknown rules version {self.regras_versao!r} on alert {self.alerta_id}") from None
        return limits.get(self.codigo)


@dataclass(frozen=True)
class Decision:
    alerta_id: UUID | None
    exibir: bool
    motivo_nao_exibir: str | None


def closure_reason(state: CycleState) -> str | None:
    """Reason for which the rule stops the alert for everyone, if any.

    The closure itself is recorded by the event fold, and only once no extra
    display is still owed (RV-4, RV-5); until then only the owed professional sees it.
    """
    last = state.ultima_resposta
    limit = state.professional_limit
    if state.codigo == RED_ESUS:
        if last == RED_DENIED:
            return NEGOU_EXPLICITAMENTE                                  # RV-4
        if last == RED_NOT_REPORTED and limit is not None and state.profissionais_vistos >= limit:
            return LIMITE_DE_PROFISSIONAIS                               # RV-5
        return None                                                      # RV-3, RV-6
    if state.codigo == YELLOW:
        if last == YELLOW_DENIED:
            return NEGOU_EXPLICITAMENTE                                  # RA-2
        if last in YELLOW_KEEP:
            return None                                                  # RA-3
        if limit is not None and state.profissionais_vistos >= limit:
            return LIMITE_DE_PROFISSIONAIS                               # RA-4
        return None                                                      # RA-1, RA-4
    return None                                                          # RV-1: no feedback closes


def closure_comes_from_answer(state: CycleState, reason: str) -> bool:
    """Whether an answer caused the closure: a denial (V1.3, A1.3), or V1.4 reaching the red
    e-SUS APS limit. The yellow limit is reached by displays, with or without an answer."""
    return reason == NEGOU_EXPLICITAMENTE or (reason == LIMITE_DE_PROFISSIONAIS and state.codigo == RED_ESUS)


def decide(state: CycleState, *, unidade_cnes: str, extra_display_owed: bool) -> Decision:
    """Should this cycle be shown to this professional, in this unit, now?"""
    if state.estado in (REMOVIDO_MANUAL, SUBSTITUIDO):
        return Decision(state.alerta_id, False, SEM_ALERTA)
    if state.estado == ENCERRADO_REGRA:
        motivo = (LIMITE_DE_PROFISSIONAIS if state.motivo_encerramento == LIMITE_DE_PROFISSIONAIS
                  else MOTIVO_ENCERRADO_REGRA)
        return Decision(state.alerta_id, False, motivo)

    if state.codigo == RED_SINAN:
        notifying = state.cnes_registro
        if is_valid_cnes(notifying) and notifying == unidade_cnes:
            return Decision(state.alerta_id, False, UNIDADE_NOTIFICADORA)  # RV-2
        return Decision(state.alerta_id, True, None)                       # RV-1

    if extra_display_owed:
        return Decision(state.alerta_id, True, None)
    reason = closure_reason(state)
    if reason == LIMITE_DE_PROFISSIONAIS:
        return Decision(state.alerta_id, False, LIMITE_DE_PROFISSIONAIS)
    if reason is not None:
        return Decision(state.alerta_id, False, MOTIVO_ENCERRADO_REGRA)
    return Decision(state.alerta_id, True, None)


def choose(decisions: Iterable[Decision]) -> Decision:
    """First alert (in priority order) that should appear; else the reason of the highest priority one."""
    first: Decision | None = None
    for decision in decisions:
        if decision.exibir:
            return decision
        first = first or decision
    return first or Decision(None, False, SEM_ALERTA)
