"""Display decision: "should this alert appear to this professional now?" (contract ch. 4).

Reads state only: querying records no display and counts no professional
(CV-17). After deciding it records, best effort, one alerta_resposta row when
an alert was evaluated (spec 6.2) and the daily count by reason for every query.
"""

import logging
from dataclasses import dataclass, replace
from datetime import date

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.logging import log_event
from app.db.repositories.alert_repo import AlertRepository
from app.db.repositories.cycle_repo import CycleRepository, CycleRow
from app.db.repositories.metrics_repo import MetricsRepository
from app.db.repositories.relation_repo import RelationRepository
from app.services.display_rules import SEM_ALERTA, Decision, choose, decide
from app.services.exceptions import ConflictingIdentifiersError

logger = logging.getLogger("app.alertas")

EVENT_TYPE = "violencia"


@dataclass(frozen=True)
class DisplayAnswer:
    decision: Decision
    cycle: CycleRow | None  # the cycle to show; None when exibir is false


@dataclass(frozen=True)
class DisplayQuery:
    endpoint: str
    identifier_pairs: list[tuple[str, str]]
    profissional_id: str
    unidade_cnes: str
    atendimento_id: str


class DisplayService:
    def __init__(self) -> None:
        self._relation_repo = RelationRepository()
        self._cycle_repo = CycleRepository()
        self._alert_repo = AlertRepository()
        self._metrics_repo = MetricsRepository()

    async def decide(self, db: AsyncSession, query: DisplayQuery) -> DisplayAnswer:
        individuals = await self._relation_repo.find_individuals(db, identifier_pairs=query.identifier_pairs)
        if len(individuals) > 1:
            raise ConflictingIdentifiersError(individuals)

        cycles = (
            await self._cycle_repo.current_cycles_for_display(
                db, individuo_id=individuals[0], profissional_id=query.profissional_id,
            )
            if individuals else []
        )
        by_id = {c.state.alerta_id: c for c in cycles}
        decision = choose(
            decide(c.state, unidade_cnes=query.unidade_cnes, extra_display_owed=c.extra_display_owed)
            if c.source_still_alerts
            else Decision(c.state.alerta_id, False, SEM_ALERTA)
            for c in cycles
        )
        cycle = by_id.get(decision.alerta_id) if decision.alerta_id else None
        await self._record(db, query, decision, cycle=cycle)
        if not decision.exibir:
            # A removed or superseded alert is "no alert": its id is not exposed.
            hidden = replace(decision, alerta_id=None) if decision.motivo_nao_exibir == SEM_ALERTA else decision
            return DisplayAnswer(hidden, None)
        return DisplayAnswer(decision, cycle)

    async def _record(
        self, db: AsyncSession, query: DisplayQuery, decision: Decision, *, cycle: CycleRow | None,
    ) -> None:
        # The decision is already made: a recording failure must not fail the query.
        try:
            if decision.alerta_id is not None:
                await self._alert_repo.record_display_decision(
                    db, alerta_id=decision.alerta_id, endpoint=query.endpoint,
                    profissional_id=query.profissional_id, unidade_cnes=query.unidade_cnes,
                    atendimento_id=query.atendimento_id, exibir=decision.exibir,
                    motivo_nao_exibir=decision.motivo_nao_exibir,
                )
            await self._metrics_repo.increment_daily(
                db, endpoint=query.endpoint, event_type=EVENT_TYPE,
                identification_method=cycle.state.codigo if cycle else None,
                day=date.today(), positive=decision.exibir,
                reason_not_shown=decision.motivo_nao_exibir,
            )
            await db.commit()
        except Exception:
            await db.rollback()
            log_event(logger, logging.ERROR, "display_decision_record_failed", exc_info=True)
