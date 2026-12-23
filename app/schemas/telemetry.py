from typing import Annotated, Any, Literal
from uuid import UUID

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, Strict, model_validator
from pydantic_core import PydanticCustomError

from app.core import messages
from app.core.config import settings
from app.schemas.common import Cnes, Identifier
from app.utils.validation import find_unstorable_value

# Event names of contract version 1 (spec 8.3).
EventName = Literal[
    "alerta_exibido",
    "alerta_aberto",
    "orientacao_etapa_visualizada",
    "orientacao_fechada",
    "botao_acao_clicado",
    "feedback_iniciado",
    "feedback_fechado_sem_envio",
    "feedback_enviado",
    "alerta_encerrado",
]

# Fields an event must never carry (spec CE-11).
FORBIDDEN_FIELDS = frozenset({"alerta_tipo", "alerta_origem", "atualizacao_base_id", "paciente_id"})

EXAMPLE_EVENT: dict[str, Any] = {
    "evento_id": "5d0c9a52-1f7e-4b8a-a3c6-2e4f8b9d0a11",
    "evento": "alerta_exibido",
    "ocorrido_em": "2026-10-30T10:15:00-03:00",
    "plugin_versao": "1.0.0",
    "formulario_versao": "1.0.0",
    "alerta_id": "3f6c2a1e-8b4d-4c2f-9a7e-1d2b3c4d5e6f",
    "exibicao_id": "c41e7b90-6d2a-4e35-9f18-7a0b3c5d6e22",
    "atendimento_id": "ATD-000123",
    "profissional_id": "b7e2f04c9a1d...",
    "profissional_categoria": "enfermagem",
    "unidade_cnes": "0000000",
    "exibicao_numero_alerta": 1,
    "exibicao_numero_profissional": 1,
}


class TelemetryBatchRequest(BaseModel):
    model_config = ConfigDict(
        json_schema_extra={"examples": [{"eventos": [EXAMPLE_EVENT]}]},
    )

    # Items are untyped here so a bad event never fails the whole batch:
    # each one is validated separately with TelemetryEventIn and, if invalid,
    # returned in `rejeitados`.
    eventos: list[Any] = Field(
        ...,
        description=(
            f"Lote de 1 a {settings.TELEMETRY_MAX_BATCH_SIZE} eventos. "
            "Cada evento é um objeto com o payload comum "
            "(`evento_id`, `evento`, `ocorrido_em`, `plugin_versao`, `formulario_versao`, "
            "`alerta_id`, `exibicao_id`, `atendimento_id`, `profissional_id`, "
            "`profissional_categoria`, `unidade_cnes`) mais os campos próprios do evento."
        ),
    )


class TelemetryEventIn(BaseModel):
    """Minimal per-event checks: what storage, dedup and closure uniqueness rely on.

    Other contract fields are kept as received in the stored payload.
    """

    model_config = ConfigDict(extra="allow")

    evento_id: UUID
    evento: EventName
    alerta_id: UUID

    @model_validator(mode="before")
    @classmethod
    def reject_forbidden_fields(cls, data: Any) -> Any:
        forbidden = sorted(FORBIDDEN_FIELDS & data.keys()) if isinstance(data, dict) else []
        if forbidden:
            raise PydanticCustomError(messages.FORBIDDEN_FIELD_ERROR, messages.FORBIDDEN_FIELD, {"campo": forbidden[0]})
        return data

    @model_validator(mode="before")
    @classmethod
    def reject_unstorable_values(cls, data: Any) -> Any:
        # NUL, lone surrogates and NaN/Infinity parse fine but break JSONB storage,
        # logging or the UTF-8 response: reject this event instead of failing the batch.
        problem = find_unstorable_value(data) if isinstance(data, dict) else None
        if problem is not None:
            path, message = problem
            raise PydanticCustomError(messages.UNSTORABLE_VALUE_ERROR, message, {"campo": path})
        return data


# --- Event payloads (contract version 1, spec 8.2 to 8.4) ------------------------------

StepOneOption = Literal["V1.1", "V1.2", "V1.3", "V1.4", "V1.5", "A1.1", "A1.2", "A1.3", "A1.4", "A1.5"]
StepTwoQuestion = Literal["P2-A", "P2-B", "P2-C", "P2-D"]
# Question on screen: step 1 (V1 red, A1 yellow) or a step 2 question.
QuestionId = Literal["V1", "A1", "P2-A", "P2-B", "P2-C", "P2-D"]
ProfessionalCategory = Literal["enfermagem", "medicina", "odontologia", "psicologia", "outras"]
ActionButton = Literal[
    "notificar_outras_violencias",
    "notificar_violencia_sexual_tentativa_suicidio",
    "guia_pratico_mulheres_violencia",
]
GuidanceExit = Literal["fechar", "finalizar"]
ClosureReason = Literal["negou_explicitamente", "limite_de_profissionais"]
# Strict: "1" or "true" sent as text are refused, not converted.
Step = Annotated[int, Strict(), Field(ge=1)]
Flag = Annotated[bool, Strict()]

# The modal's routing (Final spec ch. 4): step 1 answer -> step 2 question (None: no step 2).
NEXT_QUESTION: dict[str, str | None] = {
    "V1.1": "P2-A", "V1.2": "P2-B", "V1.3": "P2-C", "V1.4": "P2-C", "V1.5": "P2-D",
    "A1.1": "P2-A", "A1.2": "P2-B", "A1.3": None, "A1.4": None, "A1.5": "P2-D",
}
# Options of each step 2 question: P2-A.1 to P2-A.4, and so on.
QUESTION_OPTIONS: dict[str, frozenset[str]] = {
    question: frozenset(f"{question}.{i}" for i in range(1, count + 1))
    for question, count in {"P2-A": 4, "P2-B": 3, "P2-C": 2, "P2-D": 5}.items()
}
SINGLE_CHOICE_QUESTIONS = frozenset({"P2-D"})


def _refused(campo: str, message: str) -> PydanticCustomError:
    """A rule across fields, reported on `campo` with a message returned as written."""
    return PydanticCustomError(messages.INVALID_REQUEST_ERROR, message, {"campo": campo})


class _Payload(BaseModel):
    """Common payload of every event (spec 8.2). Fields not listed are kept as received."""

    model_config = ConfigDict(frozen=True)

    evento_id: UUID
    evento: EventName
    ocorrido_em: AwareDatetime
    plugin_versao: Identifier
    formulario_versao: Identifier
    alerta_id: UUID
    atendimento_id: Identifier
    unidade_cnes: Cnes


class _DisplayPayload(_Payload):
    """Events of one display to one professional: all but alerta_encerrado (spec 8.2)."""

    exibicao_id: UUID
    profissional_id: Identifier
    profissional_categoria: ProfessionalCategory


class DisplayEvent(_DisplayPayload):
    """`alerta_exibido`: a confirmed display (a row of `display`). The counters are optional:
    the service derives them (contract ch. 5)."""

    exibicao_numero_alerta: Step | None = None
    exibicao_numero_profissional: Step | None = None


class PlainDisplayEvent(_DisplayPayload):
    """`alerta_aberto`, `feedback_iniciado`: no fields of their own."""


class GuidanceStepEvent(_DisplayPayload):
    """`orientacao_etapa_visualizada`."""

    etapa: Step
    painel_de_acoes: Flag


class GuidanceClosedEvent(_DisplayPayload):
    """`orientacao_fechada`."""

    saida: GuidanceExit
    ultima_etapa_vista: Step
    chegou_ao_painel_de_acoes: Flag


class ActionButtonEvent(_DisplayPayload):
    """`botao_acao_clicado`."""

    botao: ActionButton


class FeedbackAbandonedEvent(_DisplayPayload):
    """`feedback_fechado_sem_envio`: the step and the question on screen must agree."""

    etapa_atual: Literal[1, 2]
    pergunta_id: QuestionId

    @model_validator(mode="after")
    def step_matches_question(self) -> "FeedbackAbandonedEvent":
        if (self.etapa_atual == 1) != (self.pergunta_id in ("V1", "A1")):
            raise _refused("pergunta_id", messages.QUESTION_STEP_MISMATCH)
        return self

    @property
    def answer_series(self) -> str | None:
        """V (red) or A (yellow) when the question on screen is the step 1 one."""
        return self.pergunta_id[0] if self.etapa_atual == 1 else None


class FeedbackEvent(_DisplayPayload):
    """`feedback_enviado` (a row of `feedback`): only combinations the modal can produce."""

    feedback_id: UUID
    etapa1_opcao_id: StepOneOption
    etapa2_pergunta_id: StepTwoQuestion | None
    etapa2_opcoes_ids: list[Identifier]

    @model_validator(mode="after")
    def follows_the_modal(self) -> "FeedbackEvent":
        question = NEXT_QUESTION[self.etapa1_opcao_id]
        if self.etapa2_pergunta_id != question:
            raise _refused("etapa2_pergunta_id", messages.FEEDBACK_QUESTION_MISMATCH)
        options = self.etapa2_opcoes_ids
        if not set(options) <= (QUESTION_OPTIONS[question] if question else frozenset()):
            raise _refused("etapa2_opcoes_ids", messages.FEEDBACK_OPTION_MISMATCH)
        if len(set(options)) != len(options):
            raise _refused("etapa2_opcoes_ids", messages.FEEDBACK_OPTION_REPEATED)
        if question in SINGLE_CHOICE_QUESTIONS and len(options) != 1:
            raise _refused("etapa2_opcoes_ids", messages.FEEDBACK_SINGLE_CHOICE)
        return self

    @property
    def answer_series(self) -> str:
        """V (red) or A (yellow): must match the alert's type."""
        return self.etapa1_opcao_id[0]


class ClosureEvent(_Payload):
    """`alerta_encerrado`: still accepted (contract ch. 5 keeps version 1), no longer needed."""

    motivo_encerramento: ClosureReason
    feedback_id: UUID | None = None


EventPayload = (DisplayEvent | PlainDisplayEvent | GuidanceStepEvent | GuidanceClosedEvent
                | ActionButtonEvent | FeedbackAbandonedEvent | FeedbackEvent | ClosureEvent)

EVENT_MODELS: dict[str, type[EventPayload]] = {
    "alerta_exibido": DisplayEvent,
    "alerta_aberto": PlainDisplayEvent,
    "orientacao_etapa_visualizada": GuidanceStepEvent,
    "orientacao_fechada": GuidanceClosedEvent,
    "botao_acao_clicado": ActionButtonEvent,
    "feedback_iniciado": PlainDisplayEvent,
    "feedback_fechado_sem_envio": FeedbackAbandonedEvent,
    "feedback_enviado": FeedbackEvent,
    "alerta_encerrado": ClosureEvent,
}

# Events that change the alert state (rows of display and feedback).
RuleEvent = DisplayEvent | FeedbackEvent


def parse_event(evento: str, raw: Any) -> EventPayload:
    """Validate the event's payload for its name; raises ValidationError naming the field."""
    return EVENT_MODELS[evento].model_validate(raw)


_REJECTION_LIST ="\n".join(f"- `{m}`" for m in messages.REJECTION_MESSAGES)


class RejectedEvent(BaseModel):
    """One event that was not accepted. Fix it and resend only this event."""

    evento_id: str | None = Field(
        ...,
        description=(
            "`evento_id` do evento rejeitado, como enviado. Nulo quando o evento não tem "
            "`evento_id` em texto (ausente, nulo, outro tipo ou texto não representável)."
        ),
        examples=["7a1e5c30-9b2d-4f8a-8c64-3d0e1f2a4b55"],
    )
    campo: str = Field(
        ...,
        description=(
            "Caminho do valor inválido dentro do evento: o nome do campo (`alerta_id`), "
            "um caminho com pontos para valores aninhados (`extra.lista.1`), ou "
            "`eventos[N]` (posição no lote, a partir de 0) quando o problema é o evento "
            "inteiro ou o nome de um campo."
        ),
        examples=["alerta_id", "extra.lista.1", "eventos[3]"],
    )
    mensagem: str = Field(
        ...,
        description="Motivo da rejeição, sempre um destes textos:\n" + _REJECTION_LIST,
        examples=[messages.VALIDATION_ERRORS["uuid_parsing"]],
    )


class TelemetryBatchResponse(BaseModel):
    """Receipt for a batch: `aceitos + duplicados + len(rejeitados)` equals the events sent."""

    aceitos: int = Field(..., ge=0, description="Quantidade de eventos armazenados.", examples=[1])
    duplicados: int = Field(
        ..., ge=0,
        description="Quantidade de eventos ignorados por `evento_id` já recebido (vale o primeiro).",
        examples=[0],
    )
    rejeitados: list[RejectedEvent] = Field(
        ...,
        description="Eventos inválidos, não aceitos, um item por evento. Reenviar somente estes, corrigidos.",
    )
