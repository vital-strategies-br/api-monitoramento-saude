from datetime import datetime
from uuid import UUID

from sqlalchemy import Boolean, DateTime, ForeignKey, Index, Text, Uuid, func
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base


class AlertResponse(Base):
    """Every answer the API gave about an alert cycle (V13).

    /relacao/violencia rows leave the five display columns null. Display
    decisions (/alertas/exibicao) fill them, and are written only when an
    alert was evaluated. The source event is reached through alerta_id.
    """

    __tablename__ = "alerta_resposta"
    __table_args__ = (
        Index("idx_alerta_resposta_alerta_data", "alerta_id", "served_at"),
        {"schema": "monitoramento"},
    )

    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True)
    alerta_id: Mapped[UUID] = mapped_column(ForeignKey("monitoramento.alert_cycle.alerta_id"))
    endpoint: Mapped[str] = mapped_column(Text)
    served_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(),
    )
    profissional_id: Mapped[str | None] = mapped_column(Text)
    unidade_cnes: Mapped[str | None] = mapped_column(Text)
    atendimento_id: Mapped[str | None] = mapped_column(Text)
    exibir: Mapped[bool | None] = mapped_column(Boolean)
    motivo_nao_exibir: Mapped[str | None] = mapped_column(Text)


class AlertResponseIdentifier(Base):
    """Normalized identifiers submitted to /relacao/violencia. Never written for display decisions."""

    __tablename__ = "alerta_resposta_identificador"
    __table_args__ = (
        Index("idx_alerta_resposta_identificador_lookup",
              "tipo_identificador", "valor_identificador"),
        {"schema": "monitoramento"},
    )

    resposta_id: Mapped[UUID] = mapped_column(
        ForeignKey("monitoramento.alerta_resposta.id"), primary_key=True,
    )
    tipo_identificador: Mapped[str] = mapped_column(Text, primary_key=True)
    valor_identificador: Mapped[str] = mapped_column(Text, primary_key=True)
