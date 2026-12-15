"""Domain errors: each one knows the HTTP status and body it becomes.

A single handler (app.core.errors.domain_exception_handler) turns any of them
into a response, so routes do not repeat try/except blocks to map them.
"""

from http import HTTPStatus
from typing import Any
from uuid import UUID

from app.core import messages


class DomainError(Exception):
    """An expected refusal, answered as {"detail": <message>} with `status_code`."""

    status_code: HTTPStatus = HTTPStatus.CONFLICT

    def body(self) -> dict[str, Any]:
        return {"detail": str(self)}


class ConflictingIdentifiersError(DomainError):
    def __init__(self, individual_ids: list[int]) -> None:
        self.individual_ids = individual_ids
        super().__init__(messages.CONFLICTING_IDENTIFIERS)


# --- telemetry batch envelope -----------------------------------------------------------

class InvalidBatchError(DomainError):
    """Telemetry batch envelope violates the batch size contract."""


class EmptyBatchError(InvalidBatchError):
    status_code = HTTPStatus.UNPROCESSABLE_ENTITY

    def __init__(self) -> None:
        super().__init__(messages.EMPTY_BATCH)


class BatchTooLargeError(InvalidBatchError):
    status_code = HTTPStatus.REQUEST_ENTITY_TOO_LARGE

    def __init__(self, max_size: int) -> None:
        self.max_size = max_size
        super().__init__(messages.BATCH_TOO_LARGE.format(max_eventos=max_size))


# --- alert management ------------------------------------------------------------------

class ManagementError(DomainError):
    """A management action refused for a business reason; recorded in the audit log."""

    resultado = "erro"

    def __init__(self, message: str, *, alerta_id: UUID | None = None, individuo_id: int | None = None) -> None:
        self.alerta_id = alerta_id
        self.individuo_id = individuo_id
        super().__init__(message)


class AlertNotFoundError(ManagementError):
    status_code = HTTPStatus.NOT_FOUND
    resultado = "nao_encontrado"

    def __init__(self) -> None:
        super().__init__(messages.ALERT_NOT_FOUND)


class AlertAlreadyActiveError(ManagementError):
    """Create with an active alert of the same type and origin: 409 with the existing alerta_id."""

    resultado = "duplicado"

    def __init__(self, existing: UUID | None) -> None:
        super().__init__(messages.ALERT_ALREADY_ACTIVE, alerta_id=existing)

    def body(self) -> dict[str, Any]:
        return {**super().body(), "alerta_id": str(self.alerta_id) if self.alerta_id else None}


class AlertStateConflictError(ManagementError):
    resultado = "estado_incompativel"

    def __init__(self, estado: str, *, individuo_id: int | None = None) -> None:
        self.estado = estado
        super().__init__(messages.ALERT_STATE_CONFLICT.format(estado=estado), individuo_id=individuo_id)
