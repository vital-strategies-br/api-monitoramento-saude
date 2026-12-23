"""Alert cycles, their source events and the displays and feedback recorded for them (V13, design V2).

Nothing derived is stored: professionals who saw an alert, its last answer and
the extra display owed are computed here from display and feedback.
"""

from collections.abc import Collection
from dataclasses import dataclass
from datetime import date, datetime
from typing import Any
from uuid import UUID, uuid4

from pydantic import BaseModel
from sqlalchemy import bindparam, text
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.types import Text, Uuid

from app.services.display_rules import (
    ALERT_KINDS,
    EXTRA_DISPLAY_ANSWERS,
    INICIO_CARGA,
    INICIO_REATIVACAO,
    RED_ESUS,
    CycleState,
)

_S = "monitoramento"
_IDS = bindparam("ids", expanding=True, type_=Uuid)
# Columns of the display and feedback tables, primary key first. The rest of an event's
# payload stays in telemetria_evento.
_DISPLAY_COLUMNS = ("exibicao_id", "alerta_id", "profissional_id", "unidade_cnes", "atendimento_id",
                    "ocorrido_em", "evento_id")
_FEEDBACK_COLUMNS = ("feedback_id", "alerta_id", "exibicao_id", "profissional_id", "etapa1_opcao_id",
                     "etapa2_pergunta_id", "etapa2_opcoes_ids", "ocorrido_em", "evento_id")


@dataclass(frozen=True)
class CycleRow:
    """A cycle with what the display query and the management API need from its event."""

    state: CycleState
    individuo_id: int
    individuo_evento_id: int
    inicio_ciclo: str
    anterior_id: UUID | None
    criado_em: datetime
    encerrado_em: datetime | None
    data_identificacao: date
    banco_origem_identificacao: str
    id_registro_identificacao: str | None
    source_still_alerts: bool
    # Extra display owed (RV-4, RV-5): to the professional asking (display query), or to
    # anyone (lock_cycles, which checks whether a closure must wait).
    extra_display_owed: bool = False
    extra_display_owed_to_anyone: bool = False
    ultima_resposta_feedback_id: UUID | None = None  # the feedback holding state.ultima_resposta

    @property
    def tipo(self) -> str:
        return ALERT_KINDS[self.state.codigo].tipo

    @property
    def prioridade(self) -> int:
        return ALERT_KINDS[self.state.codigo].prioridade

    @property
    def reativado_de(self) -> UUID | None:
        return self.anterior_id if self.inicio_ciclo == INICIO_REATIVACAO else None


# The professional limit counts distinct professionals with a confirmed display (D3).
_SEEN = f"(SELECT count(DISTINCT d.profissional_id) FROM {_S}.display d WHERE d.alerta_id = c.alerta_id)"
# The last answer sent in the cycle, from any professional (D4).


def _extra_display_owed(professional_filter: str) -> str:
    """An extra display is owed after a V1.3/V1.4 answer on red e-SUS APS until that
    professional's next confirmed display (RV-4, RV-5). Derived from event times,
    so it does not depend on the order events arrive in."""
    return f"""EXISTS (
        SELECT 1 FROM {_S}.feedback f
        WHERE f.alerta_id = c.alerta_id
          AND c.metodo_identificacao = '{RED_ESUS}'
          AND f.etapa1_opcao_id IN ({", ".join(f"'{a}'" for a in EXTRA_DISPLAY_ANSWERS)})
          {professional_filter}
          AND NOT EXISTS (
              SELECT 1 FROM {_S}.display d
              WHERE d.alerta_id = f.alerta_id
                AND d.profissional_id = f.profissional_id
                AND d.ocorrido_em > f.ocorrido_em
          )
    )"""


_CYCLE_COLUMNS = f"""
    c.alerta_id, c.metodo_identificacao::text AS codigo, c.estado, c.motivo_encerramento,
    c.regras_versao, c.individuo_id, c.individuo_evento_id, c.inicio_ciclo, c.anterior_id,
    c.criado_em, c.encerrado_em,
    ie.data_identificacao, ie.banco_origem_identificacao::text AS banco_origem_identificacao,
    -- An admin-created alert's event carries a placeholder record id: never expose it.
    CASE WHEN ie.origem_carga = 'manual' THEN NULL ELSE ie.id_registro_identificacao END
        AS id_registro_identificacao,
    ie.cnes_registro, ie.gera_alerta AS source_still_alerts,
    last.etapa1_opcao_id AS ultima_resposta, last.feedback_id AS ultima_resposta_feedback_id,
    {_SEEN} AS profissionais_vistos
"""

# The last answer sent in the cycle, from any professional (D4), with its feedback.
_CYCLE_FROM = f"""
    FROM {_S}.alert_cycle c
    JOIN {_S}.individuo_evento ie ON ie.id = c.individuo_evento_id
    LEFT JOIN LATERAL (
        SELECT f.etapa1_opcao_id, f.feedback_id FROM {_S}.feedback f
        WHERE f.alerta_id = c.alerta_id
        ORDER BY f.ocorrido_em DESC, f.feedback_id DESC LIMIT 1
    ) last ON true
"""


def _to_cycle(row: Any, *, extra_display_owed: bool = False, extra_display_owed_to_anyone: bool = False) -> CycleRow:
    return CycleRow(
        state=CycleState(
            alerta_id=row.alerta_id,
            codigo=row.codigo,
            estado=row.estado,
            motivo_encerramento=row.motivo_encerramento,
            regras_versao=row.regras_versao,
            ultima_resposta=row.ultima_resposta,
            profissionais_vistos=row.profissionais_vistos,
            cnes_registro=row.cnes_registro,
        ),
        individuo_id=row.individuo_id,
        individuo_evento_id=row.individuo_evento_id,
        inicio_ciclo=row.inicio_ciclo,
        anterior_id=row.anterior_id,
        criado_em=row.criado_em,
        encerrado_em=row.encerrado_em,
        data_identificacao=row.data_identificacao,
        # Yellow events from the linkage carry no source database; the spec answers e-SUS APS.
        banco_origem_identificacao=row.banco_origem_identificacao or ALERT_KINDS[row.codigo].banco_origem,
        id_registro_identificacao=row.id_registro_identificacao,
        source_still_alerts=row.source_still_alerts,
        extra_display_owed=extra_display_owed,
        extra_display_owed_to_anyone=extra_display_owed_to_anyone,
        ultima_resposta_feedback_id=row.ultima_resposta_feedback_id,
    )


class CycleRepository:
    # --- reads ------------------------------------------------------------------

    async def current_cycles_for_display(
        self, db: AsyncSession, *, individuo_id: int, profissional_id: str,
    ) -> list[CycleRow]:
        """Current (not superseded) cycles of a patient, in priority order. Read only."""
        result = await db.execute(
            text(f"""
                SELECT {_CYCLE_COLUMNS},
                       {_extra_display_owed("AND f.profissional_id = :profissional_id")} AS owed
                {_CYCLE_FROM}
                WHERE c.individuo_id = :individuo_id AND c.estado <> 'substituido'
            """),
            {"individuo_id": individuo_id, "profissional_id": profissional_id},
        )
        cycles = [_to_cycle(row, extra_display_owed=row.owed) for row in result]
        return sorted(cycles, key=lambda c: c.prioridade)

    async def cycle_history(self, db: AsyncSession, *, individuo_id: int) -> list[CycleRow]:
        """Every cycle of a patient, newest first (management query)."""
        result = await db.execute(
            text(f"""
                SELECT {_CYCLE_COLUMNS}
                {_CYCLE_FROM}
                WHERE c.individuo_id = :individuo_id
                ORDER BY c.criado_em DESC, c.alerta_id
            """),
            {"individuo_id": individuo_id},
        )
        return [_to_cycle(row) for row in result]

    async def lock_ids(self, db: AsyncSession, *, alerta_ids: Collection[UUID]) -> set[UUID]:
        """Lock the cycles that exist (in a stable order, against deadlocks); return their ids."""
        if not alerta_ids:
            return set()
        result = await db.execute(
            text(f"SELECT alerta_id FROM {_S}.alert_cycle WHERE alerta_id IN :ids ORDER BY alerta_id FOR UPDATE")
            .bindparams(_IDS),
            {"ids": list(alerta_ids)},
        )
        return set(result.scalars().all())

    async def lock_cycles(self, db: AsyncSession, *, alerta_ids: Collection[UUID]) -> dict[UUID, CycleRow]:
        """Lock the cycles and read them, in one query."""
        if not alerta_ids:
            return {}
        result = await db.execute(
            text(f"""
                SELECT {_CYCLE_COLUMNS}, {_extra_display_owed('')} AS owed_any
                {_CYCLE_FROM}
                WHERE c.alerta_id IN :ids
                ORDER BY c.alerta_id
                FOR UPDATE OF c
            """).bindparams(_IDS),
            {"ids": list(alerta_ids)},
        )
        return {row.alerta_id: _to_cycle(row, extra_display_owed_to_anyone=row.owed_any) for row in result}

    async def get_cycle(self, db: AsyncSession, *, alerta_id: UUID) -> CycleRow | None:
        return (await self.lock_cycles(db, alerta_ids=[alerta_id])).get(alerta_id)

    async def methods_of(self, db: AsyncSession, *, alerta_ids: Collection[UUID]) -> dict[UUID, str]:
        """metodo_identificacao of each known cycle (unknown ids are left out)."""
        if not alerta_ids:
            return {}
        result = await db.execute(
            text(f"SELECT alerta_id, metodo_identificacao::text FROM {_S}.alert_cycle WHERE alerta_id IN :ids")
            .bindparams(_IDS),
            {"ids": list(alerta_ids)},
        )
        return {row[0]: row[1] for row in result}

    async def current_cycle_of(
        self, db: AsyncSession, *, individuo_id: int, metodo: str,
    ) -> tuple[UUID, str] | None:
        result = await db.execute(
            text(f"""
                SELECT alerta_id, estado FROM {_S}.alert_cycle
                WHERE individuo_id = :individuo_id AND metodo_identificacao::text = :metodo
                  AND estado <> 'substituido'
                FOR UPDATE
            """),
            {"individuo_id": individuo_id, "metodo": metodo},
        )
        row = result.one_or_none()
        return (row.alerta_id, row.estado) if row else None

    # --- relation route ---------------------------------------------------------

    async def ensure_current_cycle(
        self, db: AsyncSession, *, individuo_evento_id: int, regras_versao: str,
    ) -> UUID:
        """alerta_id of the current cycle for the event's patient and method.

        Normally the loader already created it (sincronizar_ciclos); otherwise it
        is created here, so the relation route always answers with a cycle id.
        """
        await db.execute(
            text(f"""
                INSERT INTO {_S}.alert_cycle
                    (alerta_id, individuo_evento_id, individuo_id, metodo_identificacao,
                     regras_versao, inicio_ciclo)
                SELECT :novo, ie.id, ie.individuo_id, ie.metodo_identificacao, :regras_versao, :inicio
                FROM {_S}.individuo_evento ie
                WHERE ie.id = :evento AND ie.metodo_identificacao <> 'n_a'
                ON CONFLICT DO NOTHING
            """),
            {"novo": uuid4(), "evento": individuo_evento_id, "regras_versao": regras_versao, "inicio": INICIO_CARGA},
        )
        result = await db.execute(
            text(f"""
                SELECT c.alerta_id
                FROM {_S}.individuo_evento ie
                JOIN {_S}.alert_cycle c
                  ON c.individuo_id = ie.individuo_id
                 AND c.metodo_identificacao = ie.metodo_identificacao
                 AND c.estado <> 'substituido'
                WHERE ie.id = :evento
            """),
            {"evento": individuo_evento_id},
        )
        alerta_id: UUID = result.scalar_one()
        return alerta_id

    # --- event fold -------------------------------------------------------------

    async def insert_display(self, db: AsyncSession, *, display: BaseModel) -> bool:
        """Record a confirmed display. False when this exibicao_id was already recorded."""
        return await self._insert_once(db, "display", _DISPLAY_COLUMNS, display)

    async def insert_feedback(self, db: AsyncSession, *, feedback: BaseModel) -> bool:
        """Record a feedback. False when this feedback_id was already recorded."""
        return await self._insert_once(db, "feedback", _FEEDBACK_COLUMNS, feedback)

    @staticmethod
    async def _insert_once(db: AsyncSession, table: str, columns: tuple[str, ...], event: BaseModel) -> bool:
        """Insert the event's fields that are the table's columns; the first column is the key."""
        key = columns[0]
        statement = text(f"""
            INSERT INTO {_S}.{table} ({", ".join(columns)})
            VALUES ({", ".join(f":{c}" for c in columns)})
            ON CONFLICT ({key}) DO NOTHING
            RETURNING {key}
        """)
        if "etapa2_opcoes_ids" in columns:
            statement = statement.bindparams(bindparam("etapa2_opcoes_ids", type_=ARRAY(Text)))
        result = await db.execute(statement, event.model_dump(include=set(columns)))
        return result.scalar_one_or_none() is not None

    async def close_cycle(
        self, db: AsyncSession, *, alerta_id: UUID, estado: str, motivo: str, at: datetime,
    ) -> bool:
        """Close an active cycle once (encerrado_regra or removido_manual)."""
        result = await db.execute(
            text(f"""
                UPDATE {_S}.alert_cycle
                SET estado = :estado, motivo_encerramento = :motivo, encerrado_em = :at
                WHERE alerta_id = :alerta_id AND estado = 'ativo'
                RETURNING alerta_id
            """),
            {"alerta_id": alerta_id, "estado": estado, "motivo": motivo, "at": at},
        )
        return result.scalar_one_or_none() is not None

    # --- management -------------------------------------------------------------

    async def create_individual(self, db: AsyncSession, *, cpf: str) -> int:
        """Individual for a CPF not in the base (negative id: never a linkage id_pessoa)."""
        result = await db.execute(
            text(f"INSERT INTO {_S}.individuo (id) VALUES (nextval('{_S}.individuo_manual_id_seq')) RETURNING id")
        )
        individuo_id: int = result.scalar_one()
        await db.execute(
            text(f"""
                INSERT INTO {_S}.individuo_identificador (individuo_id, tipo_identificador, valor_identificador)
                VALUES (:individuo_id, 'cpf', :cpf)
            """),
            {"individuo_id": individuo_id, "cpf": cpf},
        )
        return individuo_id

    async def create_manual_event(
        self, db: AsyncSession, *, individuo_id: int, metodo: str, banco_origem: str, cnes_registro: str | None,
    ) -> int:
        """Source event of an admin-created alert (origem_carga = manual; the loader never touches it)."""
        result = await db.execute(
            text(f"""
                INSERT INTO {_S}.individuo_evento
                    (individuo_id, tipo_evento, data_identificacao, metodo_identificacao,
                     banco_origem_identificacao, id_registro_identificacao, gera_alerta,
                     cnes_registro, origem_carga)
                VALUES (:individuo_id, 'violencia', current_date,
                        CAST(:metodo AS {_S}.metodo_identificacao_enum),
                        CAST(:banco AS {_S}.banco_origem_identificacao_enum),
                        :id_registro, true, :cnes, 'manual')
                RETURNING id
            """),
            {"individuo_id": individuo_id, "metodo": metodo, "banco": banco_origem,
             "id_registro": f"manual-{uuid4()}", "cnes": cnes_registro},
        )
        evento_id: int = result.scalar_one()
        return evento_id

    async def insert_cycle(self, db: AsyncSession, *, cycle: dict[str, Any]) -> None:
        await db.execute(
            text(f"""
                INSERT INTO {_S}.alert_cycle
                    (alerta_id, individuo_evento_id, individuo_id, metodo_identificacao,
                     regras_versao, inicio_ciclo, anterior_id)
                VALUES (:alerta_id, :individuo_evento_id, :individuo_id,
                        CAST(:metodo_identificacao AS {_S}.metodo_identificacao_enum),
                        :regras_versao, :inicio_ciclo, :anterior_id)
            """),
            cycle,
        )

    async def supersede(self, db: AsyncSession, *, alerta_id: UUID) -> None:
        """Free the current slot of a cycle that a new one replaces."""
        await db.execute(
            text(f"UPDATE {_S}.alert_cycle SET estado = 'substituido' WHERE alerta_id = :alerta_id"),
            {"alerta_id": alerta_id},
        )
