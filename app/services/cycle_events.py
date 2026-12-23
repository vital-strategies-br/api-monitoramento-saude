"""Applies plugin events to the alert cycles (Vital spec 6.1).

Only alerta_exibido and feedback_enviado change the state: each is recorded as
a row of display or feedback, and then the cycle's closure is checked. Nothing
else is stored: counts, the last answer and extra displays owed are derived
from those rows, so the result does not depend on the order events arrive in.

Runs in the same transaction that stores the events, so the next display query
already sees the new state (CV-18), and only for events stored now: a resent
evento_id changes nothing (CV-19).
"""

import logging
from collections.abc import Sequence
from dataclasses import replace
from datetime import datetime, timezone
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.logging import log_event
from app.db.repositories.cycle_repo import CycleRepository, CycleRow
from app.db.repositories.telemetry_repo import TelemetryEventRepository
from app.schemas.telemetry import DisplayEvent, FeedbackEvent, RuleEvent
from app.services.display_rules import ATIVO, ENCERRADO_REGRA, closure_reason, closure_comes_from_answer

logger = logging.getLogger("app.alertas")


class CycleEventProcessor:
    def __init__(self, repo: CycleRepository | None = None, events: TelemetryEventRepository | None = None) -> None:
        self._repo = repo or CycleRepository()
        self._events = events or TelemetryEventRepository()

    async def apply(self, db: AsyncSession, events: Sequence[RuleEvent]) -> None:
        if not events:
            return
        known = await self._repo.lock_ids(db, alerta_ids={e.alerta_id for e in events})
        # Displays before the feedback given in them, whatever the batch order.
        for event in sorted(events, key=lambda e: (e.ocorrido_em, isinstance(e, FeedbackEvent))):
            if event.alerta_id not in known:
                continue  # Unknown alerta_id: stored in telemetria_evento, no state to change.
            if await self._record(db, event):
                await self.close_if_rule_says(db, alerta_id=event.alerta_id, at=event.ocorrido_em,
                                              cause=event.evento_id)

    async def _record(self, db: AsyncSession, event: RuleEvent) -> bool:
        """Store the display or feedback; False when already recorded."""
        if isinstance(event, DisplayEvent):
            # A display resent under another evento_id keeps its exibicao_id: recorded once.
            return await self._repo.insert_display(db, display=event)
        return await self._repo.insert_feedback(db, feedback=event)

    async def close_if_rule_says(
        self, db: AsyncSession, *, alerta_id: UUID, at: datetime | None, cause: UUID | None = None,
    ) -> CycleRow:
        """Record the closure once, when the rule stops the alert and no extra display is owed.

        Called after each recorded event (`cause` is its evento_id) and by the
        replay script. Returns the cycle as it stands afterwards.
        """
        cycle = (await self._repo.lock_cycles(db, alerta_ids=[alerta_id]))[alerta_id]
        reason = closure_reason(cycle.state) if cycle.state.estado == ATIVO else None
        if reason is None or cycle.extra_display_owed_to_anyone:
            return cycle
        at = at or datetime.now(timezone.utc)
        if not await self._repo.close_cycle(db, alerta_id=alerta_id, estado=ENCERRADO_REGRA, motivo=reason, at=at):
            return cycle
        # The dashboard's alerta_encerrado, with the feedback that caused it when an answer did (CE-6).
        feedback_id = cycle.ultima_resposta_feedback_id if closure_comes_from_answer(cycle.state, reason) else None
        await self._events.record_closure(db, alerta_id=alerta_id, at=at, motivo=reason,
                                          feedback_id=feedback_id, cause=cause)
        log_event(logger, logging.INFO, "alerta_encerrado",
                  alerta_id=alerta_id, motivo_encerramento=reason, evento_id=cause, feedback_id=feedback_id)
        return replace(cycle, state=replace(cycle.state, estado=ENCERRADO_REGRA, motivo_encerramento=reason))
