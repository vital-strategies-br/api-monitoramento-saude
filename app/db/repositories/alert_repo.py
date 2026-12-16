from uuid import UUID, uuid4

from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.repositories.cycle_repo import CycleRepository
from app.models.alert import AlertResponse, AlertResponseIdentifier
from app.models.individual_event import IndividualEvent
from app.services.display_rules import RULES_VERSION


class AlertRepository:
    """alerta_resposta: every answer the API gave about an alert cycle."""

    def __init__(self) -> None:
        self._cycles = CycleRepository()

    async def record_response(
        self,
        db: AsyncSession,
        *,
        event: IndividualEvent,
        endpoint: str,
        identifier_pairs: list[tuple[str, str]],
    ) -> UUID:
        """A positive /relacao answer, with the identifiers submitted."""
        # The alerta_id is the current cycle of this patient and method: stable
        # across requests, new after a base update (RG-2). Each request still
        # gets its own response record.
        alert_id = await self._cycles.ensure_current_cycle(
            db, individuo_evento_id=event.id, regras_versao=RULES_VERSION,
        )
        response_id = uuid4()
        await db.execute(insert(AlertResponse).values(id=response_id, alerta_id=alert_id, endpoint=endpoint))
        await db.execute(insert(AlertResponseIdentifier), [
            {"resposta_id": response_id, "tipo_identificador": kind,
             "valor_identificador": value}
            for kind, value in sorted(set(identifier_pairs))
        ])
        return alert_id

    async def record_display_decision(
        self,
        db: AsyncSession,
        *,
        alerta_id: UUID,
        endpoint: str,
        profissional_id: str,
        unidade_cnes: str,
        atendimento_id: str,
        exibir: bool,
        motivo_nao_exibir: str | None,
    ) -> None:
        """A display decision about an evaluated alert (spec 6.2). No identifiers are stored."""
        await db.execute(insert(AlertResponse).values(
            id=uuid4(), alerta_id=alerta_id, endpoint=endpoint,
            profissional_id=profissional_id, unidade_cnes=unidade_cnes, atendimento_id=atendimento_id,
            exibir=exibir, motivo_nao_exibir=motivo_nao_exibir,
        ))
