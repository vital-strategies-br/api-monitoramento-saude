import logging
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any
from uuid import UUID

import orjson
from pydantic import ValidationError
from sqlalchemy.exc import DataError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import messages
from app.core.config import settings
from app.db.repositories.telemetry_repo import TelemetryEventRepository
from app.models.telemetry_event import ALERT_CLOSED_EVENT
from app.db.repositories.cycle_repo import CycleRepository
from app.schemas.telemetry import (
    DisplayEvent,
    EventPayload,
    FeedbackAbandonedEvent,
    FeedbackEvent,
    RejectedEvent,
    RuleEvent,
    TelemetryBatchResponse,
    TelemetryEventIn,
    parse_event,
)
from app.services.cycle_events import CycleEventProcessor
from app.services.display_rules import ALERT_KINDS
from app.services.exceptions import BatchTooLargeError, EmptyBatchError
from app.utils.validation import error_field, error_message, is_storable_text

logger = logging.getLogger("app.telemetria")

_EVENTO_ID = "evento_id"
_ALERTA_ID = "alerta_id"


@dataclass(frozen=True)
class _Candidate:
    event: TelemetryEventIn
    payload: dict[str, Any]
    index: int  # position in the batch, for `eventos[N]` rejections
    parsed: EventPayload  # the payload validated for its event name

    @property
    def rule_event(self) -> RuleEvent | None:
        """Set for the events that change the alert state."""
        return self.parsed if isinstance(self.parsed, (DisplayEvent, FeedbackEvent)) else None

    def to_row(self) -> dict[str, Any]:
        return {
            "evento_id": self.event.evento_id,
            "evento": self.event.evento,
            "alerta_id": self.event.alerta_id,
            "payload": self.payload,
        }


@dataclass
class _BatchOutcome:
    accepted: int = 0
    duplicates: int = 0
    rejected: list[RejectedEvent] = field(default_factory=list)

    def reject(self, raw: Any, campo: str, mensagem: str) -> None:
        self.rejected.append(RejectedEvent(evento_id=_raw_evento_id(raw), campo=campo, mensagem=mensagem))

    def to_response(self) -> TelemetryBatchResponse:
        return TelemetryBatchResponse(
            aceitos=self.accepted, duplicados=self.duplicates, rejeitados=self.rejected,
        )


class TelemetryService:
    """Receives batches of alert plugin events from the plugin backend (spec section 8).

    Every event ends in exactly one bucket, so
    aceitos + duplicados + len(rejeitados) == number of events sent.
    """

    def __init__(self) -> None:
        self._repo = TelemetryEventRepository()
        self._cycle_repo = CycleRepository()
        self._cycles = CycleEventProcessor()

    async def receive_batch(
        self,
        db: AsyncSession,
        *,
        events: Sequence[Any],
        created_by: str,
    ) -> TelemetryBatchResponse:
        self._validate_batch_size(len(events))
        outcome = _BatchOutcome()
        candidates = self._select_candidates(events, outcome)

        if candidates:
            try:
                await self._reject_answers_of_other_alert_type(db, candidates, outcome)
                inserted = await self._store(db, candidates, outcome, created_by=created_by)
                # Same transaction: the next display query already sees the new state.
                await self._cycles.apply(db, [
                    c.rule_event for c in candidates.values()
                    if c.rule_event is not None and c.event.evento_id in inserted
                ])
                await db.commit()
            except Exception:
                await db.rollback()
                raise

        self._log_batch(len(events), outcome)
        return outcome.to_response()

    @staticmethod
    def _validate_batch_size(size: int) -> None:
        max_size = settings.TELEMETRY_MAX_BATCH_SIZE
        if size == 0:
            raise EmptyBatchError()
        if size > max_size:
            raise BatchTooLargeError(max_size)

    def _select_candidates(self, events: Sequence[Any], outcome: _BatchOutcome) -> dict[UUID, _Candidate]:
        """Validate each event and resolve repeats inside the batch (first one wins)."""
        candidates: dict[UUID, _Candidate] = {}
        closed_alerts: set[UUID] = set()

        for index, raw in enumerate(events):
            try:
                event = TelemetryEventIn.model_validate(raw)
                parsed = parse_event(event.evento, raw)
            except ValidationError as exc:
                error = exc.errors()[0]
                outcome.reject(raw, error_field(error) or f"eventos[{index}]", error_message(error))
                continue

            first = candidates.get(event.evento_id)
            if first is not None:
                outcome.duplicates += 1
                _log_if_divergent(event, stored=first.payload, received=raw)
                continue

            if event.evento == ALERT_CLOSED_EVENT:
                if event.alerta_id in closed_alerts:
                    _reject_repeated_closure(outcome, raw, event)
                    continue
                closed_alerts.add(event.alerta_id)

            candidates[event.evento_id] = _Candidate(event=event, payload=raw, index=index, parsed=parsed)
        return candidates

    async def _reject_answers_of_other_alert_type(
        self, db: AsyncSession, candidates: dict[UUID, _Candidate], outcome: _BatchOutcome,
    ) -> None:
        """A V1.x answer belongs to a red alert and an A1.x to a yellow one (Final spec ch. 4).

        Needs the alert's type, so it runs against the database, once per batch. An
        unknown alerta_id is not a reason to reject (spec 8.6): its answers are kept.
        """
        answers = {
            evento_id: series for evento_id, c in candidates.items()
            if isinstance(c.parsed, (FeedbackEvent, FeedbackAbandonedEvent))
            and (series := c.parsed.answer_series) is not None
        }
        if not answers:
            return
        methods = await self._cycle_repo.methods_of(
            db, alerta_ids={candidates[e].event.alerta_id for e in answers},
        )
        for evento_id, series in answers.items():
            candidate = candidates[evento_id]
            method = methods.get(candidate.event.alerta_id)
            if method is not None and series != ALERT_KINDS[method].answer_series:
                field = "etapa1_opcao_id" if isinstance(candidate.parsed, FeedbackEvent) else "pergunta_id"
                outcome.reject(candidate.payload, field, messages.FEEDBACK_ALERT_TYPE_MISMATCH)
                del candidates[evento_id]

    async def _store(
        self,
        db: AsyncSession,
        candidates: dict[UUID, _Candidate],
        outcome: _BatchOutcome,
        *,
        created_by: str,
    ) -> set[UUID]:
        """Insert new events; classify the skipped ones as duplicate or repeated closure.

        Returns the evento_ids stored by this call.
        """
        refused: list[_Candidate] = []
        try:
            inserted = await self._repo.insert_new(
                db, events=[c.to_row() for c in candidates.values()], created_by=created_by,
            )
        except DataError as exc:
            # A value validation did not foresee was refused by PostgreSQL (e.g. in
            # the JSONB payload). The bulk insert is the transaction's first statement,
            # so rolling back loses nothing; retry event by event to isolate the culprit.
            await db.rollback()
            _log(logging.WARNING, {"event": "telemetria_lote_reprocessado", "erro": _db_error(exc)})
            inserted, refused = await self._insert_each(db, candidates, created_by=created_by)
        outcome.accepted += len(inserted)
        for candidate in refused:
            outcome.reject(candidate.payload, f"eventos[{candidate.index}]", messages.UNSTORABLE_EVENT)

        skipped = candidates.keys() - inserted - {c.event.evento_id for c in refused}
        stored = await self._repo.find_payloads(db, evento_ids=skipped)
        for evento_id in skipped:
            candidate = candidates[evento_id]
            if evento_id in stored:
                outcome.duplicates += 1
                _log_if_divergent(candidate.event, stored=stored[evento_id], received=candidate.payload)
            else:
                # Not stored under its own evento_id, so the closure index rejected it.
                _reject_repeated_closure(outcome, candidate.payload, candidate.event)
        return inserted

    async def _insert_each(
        self,
        db: AsyncSession,
        candidates: dict[UUID, _Candidate],
        *,
        created_by: str,
    ) -> tuple[set[UUID], list[_Candidate]]:
        """Insert events one by one, each in a savepoint; return (inserted ids, refused events).

        A refused event only rolls back its own savepoint, so the rest of the batch
        still commits together.
        """
        inserted: set[UUID] = set()
        refused: list[_Candidate] = []
        for candidate in candidates.values():
            try:
                async with db.begin_nested():
                    inserted |= await self._repo.insert_new(
                        db, events=[candidate.to_row()], created_by=created_by,
                    )
            except DataError as exc:
                refused.append(candidate)
                _log(logging.WARNING, {
                    "event": "telemetria_evento_nao_armazenavel",
                    "evento_id": str(candidate.event.evento_id),
                    "evento": candidate.event.evento,
                    "erro": _db_error(exc),
                })
        return inserted, refused

    @staticmethod
    def _log_batch(total: int, outcome: _BatchOutcome) -> None:
        _log(logging.INFO, {
            "event": "telemetria_lote_recebido",
            "total": total,
            "aceitos": outcome.accepted,
            "duplicados": outcome.duplicates,
            "rejeitados": [
                {"evento_id": r.evento_id, "campo": r.campo, "mensagem": r.mensagem}
                for r in outcome.rejected
            ],
        })


def _raw_evento_id(raw: Any) -> str | None:
    """The client's evento_id, echoed only when it is text that can be safely returned."""
    value = raw.get(_EVENTO_ID) if isinstance(raw, dict) else None
    return value if isinstance(value, str) and is_storable_text(value) else None


def _reject_repeated_closure(outcome: _BatchOutcome, raw: Any, event: TelemetryEventIn) -> None:
    outcome.reject(raw, _ALERTA_ID, messages.CLOSURE_ALREADY_RECORDED)
    _log(logging.WARNING, {
        "event": "telemetria_encerramento_repetido",
        "evento_id": str(event.evento_id),
        "alerta_id": str(event.alerta_id),
    })


def _log_if_divergent(event: TelemetryEventIn, *, stored: dict[str, Any], received: dict[str, Any]) -> None:
    """A repeated evento_id with different content points to a client bug.

    Logs only field names, never values: payloads may carry identifiers.
    """
    differing = sorted(k for k in stored.keys() | received.keys() if stored.get(k) != received.get(k))
    if differing:
        _log(logging.WARNING, {
            "event": "telemetria_duplicado_divergente",
            "evento_id": str(event.evento_id),
            "evento": event.evento,
            "campos_divergentes": differing,
        })


def _db_error(exc: DataError) -> str:
    """Name of the driver error (e.g. UntranslatableCharacter); never its text, which can echo values."""
    return type(exc.orig).__name__


def _log(level: int, entry: dict[str, Any]) -> None:
    logger.log(level, orjson.dumps(entry).decode())
