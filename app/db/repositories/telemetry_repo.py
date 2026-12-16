from collections.abc import Collection
from datetime import datetime
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.telemetry_event import ALERT_CLOSED_EVENT, TelemetryEvent


# created_by of the events Vital writes itself (an API key fingerprint for Pitang's).
SERVICE_AUTHOR = "servico_alertas"


class TelemetryEventRepository:
    async def record_closure(
        self,
        db: AsyncSession,
        *,
        alerta_id: UUID,
        at: datetime,
        motivo: str,
        feedback_id: UUID | None = None,
        cause: UUID | None = None,
    ) -> bool:
        """The dashboard's alerta_encerrado, written by Vital (Vital spec 6.1, Final spec 8.3).

        Same payload as the version 1 event: motivo_encerramento and, when an answer
        caused the closure, its feedback_id; plus the evento_id of the event whose
        arrival closed it. The unique index allows one per alert: False when one is
        already there (e.g. Pitang still sent its own).
        """
        payload = {
            "evento_id": str(uuid4()), "evento": ALERT_CLOSED_EVENT, "ocorrido_em": at.isoformat(),
            "alerta_id": str(alerta_id), "motivo_encerramento": motivo,
            "feedback_id": str(feedback_id) if feedback_id else None,
            "evento_causador_id": str(cause) if cause else None,
        }
        inserted = await self.insert_new(db, events=[{
            "evento_id": UUID(payload["evento_id"]), "evento": ALERT_CLOSED_EVENT,
            "alerta_id": alerta_id, "payload": payload,
        }], created_by=SERVICE_AUTHOR)
        return bool(inserted)

    async def insert_new(
        self,
        db: AsyncSession,
        *,
        events: list[dict[str, Any]],
        created_by: str,
    ) -> set[UUID]:
        """Insert events in one statement, skipping any that violate a unique rule.

        Returns the evento_ids actually inserted. Skipped rows are either an
        already stored evento_id or a second alerta_encerrado for the same alert.
        """
        if not events:
            return set()
        statement = (
            insert(TelemetryEvent)
            .values([{**event, "internal_id": uuid4(), "created_by": created_by} for event in events])
            .on_conflict_do_nothing()
            .returning(TelemetryEvent.evento_id)
        )
        result = await db.execute(statement)
        return set(result.scalars().all())

    async def find_payloads(
        self,
        db: AsyncSession,
        *,
        evento_ids: Collection[UUID],
    ) -> dict[UUID, dict[str, Any]]:
        if not evento_ids:
            return {}
        result = await db.execute(
            select(TelemetryEvent.evento_id, TelemetryEvent.payload)
            .where(TelemetryEvent.evento_id.in_(evento_ids))
        )
        return {row.evento_id: row.payload for row in result}
