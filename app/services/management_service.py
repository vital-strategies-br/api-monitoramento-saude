"""Alert management for Integra.ai administrators (contract ch. 6, Vital spec ch. 7).

Every call writes an audit record, including the refused ones; none of them
counts as a display.
"""

from collections.abc import Awaitable
from dataclasses import dataclass
from datetime import datetime, timezone
from uuid import UUID, uuid4

from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.repositories.audit_repo import AuditEntry, AuditRepository
from app.db.repositories.cycle_repo import CycleRepository, CycleRow
from app.db.repositories.relation_repo import RelationRepository
from app.db.repositories.telemetry_repo import TelemetryEventRepository
from app.services.display_rules import (
    ALERT_KINDS,
    ATIVO,
    ENCERRADO_REGRA,
    INICIO_CRIACAO_MANUAL,
    INICIO_REATIVACAO,
    MOTIVO_REMOVIDO_MANUAL,
    REMOVIDO_MANUAL,
    RULES_VERSION,
    method_for,
)
from app.services.exceptions import (
    AlertAlreadyActiveError,
    AlertNotFoundError,
    AlertStateConflictError,
    ManagementError,
)

REACTIVATABLE = frozenset({ENCERRADO_REGRA, REMOVIDO_MANUAL})


@dataclass(frozen=True)
class Caller:
    usuario_id: str
    cliente: str          # fingerprint of the API key
    ip_origem: str | None


@dataclass(frozen=True)
class NewAlert:
    cpf: str
    tipo: str
    origem: str
    unidade_notificadora_cnes: str | None
    motivo: str


class ManagementService:
    def __init__(self) -> None:
        self._cycles = CycleRepository()
        self._individuals = RelationRepository()
        self._events = TelemetryEventRepository()
        self._audit = AuditRepository()

    async def _individual_of(self, db: AsyncSession, cpf: str) -> int | None:
        # A CPF belongs to one individual (unique identifier): at most one id comes back.
        individuals = await self._individuals.find_individuals(db, identifier_pairs=[("cpf", cpf)])
        return individuals[0] if individuals else None

    async def history(self, db: AsyncSession, *, cpf: str, caller: Caller) -> list[CycleRow]:
        individuo_id = await self._individual_of(db, cpf)
        cycles = [] if individuo_id is None else await self._cycles.cycle_history(db, individuo_id=individuo_id)
        await self._audit.append(db, entry=self._entry(caller, "consulta", "ok", individuo_id=individuo_id))
        await db.commit()
        return cycles

    async def create(self, db: AsyncSession, *, alert: NewAlert, caller: Caller) -> UUID:
        return await self._audited(db, caller, "criacao", alert.motivo, self._create(db, alert, caller))

    async def remove(self, db: AsyncSession, *, alerta_id: UUID, motivo: str, caller: Caller) -> None:
        await self._audited(db, caller, "remocao", motivo, self._remove(db, alerta_id, motivo, caller),
                            alerta_id=alerta_id)

    async def reactivate(self, db: AsyncSession, *, alerta_id: UUID, motivo: str, caller: Caller) -> UUID:
        return await self._audited(db, caller, "reativacao", motivo,
                                   self._reactivate(db, alerta_id, motivo, caller), alerta_id=alerta_id)

    # --- actions (each appends its success record in its own transaction) -------

    async def _create(self, db: AsyncSession, alert: NewAlert, caller: Caller) -> UUID:
        metodo = method_for(alert.tipo, alert.origem)
        if metodo is None:  # schema validation already restricts the combinations
            raise AlertStateConflictError("indisponivel")
        individuo_id = await self._individual_of(db, alert.cpf)
        if individuo_id is None:
            individuo_id = await self._cycles.create_individual(db, cpf=alert.cpf)

        current = await self._cycles.current_cycle_of(db, individuo_id=individuo_id, metodo=metodo)
        if current is not None and current[1] == ATIVO:
            raise AlertAlreadyActiveError(current[0])

        # The alert's source is its own event, so every cycle reads its data the same way.
        evento_id = await self._cycles.create_manual_event(
            db, individuo_id=individuo_id, metodo=metodo, banco_origem=ALERT_KINDS[metodo].banco_origem,
            # The contract's unidade_notificadora_cnes is the record's unit.
            cnes_registro=alert.unidade_notificadora_cnes,
        )
        alerta_id = uuid4()
        if current is not None:
            await self._cycles.supersede(db, alerta_id=current[0])
        try:
            await self._cycles.insert_cycle(db, cycle={
                "alerta_id": alerta_id, "individuo_evento_id": evento_id, "individuo_id": individuo_id,
                "metodo_identificacao": metodo, "regras_versao": RULES_VERSION,
                "inicio_ciclo": INICIO_CRIACAO_MANUAL, "anterior_id": current[0] if current else None,
            })
        except IntegrityError:
            # A concurrent create took the slot first: same answer as a duplicate.
            await db.rollback()
            current = await self._cycles.current_cycle_of(db, individuo_id=individuo_id, metodo=metodo)
            raise AlertAlreadyActiveError(current[0] if current else None)
        await self._audit.append(db, entry=self._entry(
            caller, "criacao", "ok", alerta_id=alerta_id, individuo_id=individuo_id, motivo=alert.motivo,
        ))
        return alerta_id

    async def _remove(self, db: AsyncSession, alerta_id: UUID, motivo: str, caller: Caller) -> None:
        cycle = await self._cycles.get_cycle(db, alerta_id=alerta_id)
        if cycle is None:
            raise AlertNotFoundError()
        if cycle.state.estado != ATIVO:
            raise AlertStateConflictError(cycle.state.estado, individuo_id=cycle.individuo_id)
        at = datetime.now(timezone.utc)
        await self._cycles.close_cycle(
            db, alerta_id=alerta_id, estado=REMOVIDO_MANUAL, motivo=MOTIVO_REMOVIDO_MANUAL, at=at,
        )
        # Removal is a closure with reason removido_manual for the dashboard (Vital 6.1, 7.3).
        await self._events.record_closure(db, alerta_id=alerta_id, at=at, motivo=MOTIVO_REMOVIDO_MANUAL)
        await self._audit.append(db, entry=self._entry(
            caller, "remocao", "ok", alerta_id=alerta_id, individuo_id=cycle.individuo_id, motivo=motivo,
        ))

    async def _reactivate(self, db: AsyncSession, alerta_id: UUID, motivo: str, caller: Caller) -> UUID:
        cycle = await self._cycles.get_cycle(db, alerta_id=alerta_id)
        if cycle is None:
            raise AlertNotFoundError()
        if cycle.state.estado not in REACTIVATABLE:
            raise AlertStateConflictError(cycle.state.estado, individuo_id=cycle.individuo_id)
        new_id = uuid4()
        await self._cycles.supersede(db, alerta_id=alerta_id)
        await self._cycles.insert_cycle(db, cycle={
            "alerta_id": new_id, "individuo_evento_id": cycle.individuo_evento_id,
            "individuo_id": cycle.individuo_id, "metodo_identificacao": cycle.state.codigo,
            # Rules restart from zero, under the version the application runs now (RG-5).
            "regras_versao": RULES_VERSION,
            "inicio_ciclo": INICIO_REATIVACAO, "anterior_id": alerta_id,
        })
        await self._audit.append(db, entry=self._entry(
            caller, "reativacao", "ok", alerta_id=new_id, individuo_id=cycle.individuo_id, motivo=motivo,
        ))
        return new_id

    # --- audit ------------------------------------------------------------------

    async def _audited[T](self, db: AsyncSession, caller: Caller, acao: str, motivo: str,
                          action: Awaitable[T], *, alerta_id: UUID | None = None) -> T:
        """Run an action and commit; on a refusal, roll back and still record the attempt."""
        try:
            result = await action
            await db.commit()
            return result
        except ManagementError as exc:
            await db.rollback()
            await self._audit.append(db, entry=self._entry(
                caller, acao, exc.resultado, alerta_id=exc.alerta_id or alerta_id,
                individuo_id=exc.individuo_id, motivo=motivo,
            ))
            await db.commit()
            raise
        except Exception:
            await db.rollback()
            raise

    @staticmethod
    def _entry(caller: Caller, acao: str, resultado: str, **fields: object) -> AuditEntry:
        return AuditEntry(
            usuario_id=caller.usuario_id, acao=acao, resultado=resultado,
            cliente=caller.cliente, ip_origem=caller.ip_origem, **fields,  # type: ignore[arg-type]
        )
