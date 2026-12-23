from dataclasses import asdict, dataclass
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

_S = "monitoramento"
# Serializes writers so each record hashes the one right before it.
_CHAIN_LOCK = 724_001


@dataclass(frozen=True)
class AuditEntry:
    usuario_id: str
    acao: str
    resultado: str
    cliente: str
    ip_origem: str | None
    alerta_id: UUID | None = None
    individuo_id: int | None = None
    motivo: str | None = None


class AuditRepository:
    async def append(self, db: AsyncSession, *, entry: AuditEntry) -> None:
        """Append one immutable record, chained to the previous one (spec 9.4)."""
        await db.execute(text("SELECT pg_advisory_xact_lock(:lock)"), {"lock": _CHAIN_LOCK})
        await db.execute(
            text(f"""
                INSERT INTO {_S}.audit_log
                    (usuario_id, acao, alerta_id, individuo_id, motivo, resultado,
                     ip_origem, cliente, hash_anterior)
                SELECT :usuario_id, :acao, :alerta_id, :individuo_id, :motivo, :resultado,
                       CAST(:ip_origem AS inet), :cliente,
                       (SELECT sha256(convert_to(row_to_json(a)::text, 'UTF8'))
                        FROM {_S}.audit_log a ORDER BY a.id DESC LIMIT 1)
            """),
            asdict(entry),
        )
