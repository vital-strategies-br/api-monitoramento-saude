from http import HTTPStatus
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Path, Request
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.session import get_db
from app.schemas.common import IdentificationMethod, IdentifierList, identifier_pairs
from app.services.exceptions import ConflictingIdentifiersError
from app.services.relation_service import RelationService

router = APIRouter(tags=["relacao"])
service = RelationService()

EventType = Literal["violencia"]


class RelacaoRequest(BaseModel):
    identificadores: IdentifierList


class RelacaoResponse(BaseModel):
    model_config = ConfigDict(
        json_schema_extra={
            "examples": [{
                "relacionado": True,
                "alerta_id": "3f6c2a1e-8b4d-4c2f-9a7e-1d2b3c4d5e6f",
                "metodo_identificacao": "notificacao_sinan",
                "data_identificacao": "2026-10-28",
                "banco_origem_identificacao": "Sinan - Violências",
                "id_registro_identificacao": "1234567890",
            }],
        },
    )
    relacionado: bool = Field(
        ...,
        description="Indica se existe ao menos um indivíduo com algum dos identificadores informado e com evento do tipo consultado.",
        examples=[True, False],
    )
    alerta_id: UUID | None = Field(
        None,
        description="Identificador estável do alerta retornado; nulo quando não há relação.",
        examples=["3f6c2a1e-8b4d-4c2f-9a7e-1d2b3c4d5e6f"],
    )
    metodo_identificacao: IdentificationMethod | None = Field(
        None,
        description="Método que foi usado para verificar a relação.",
        examples=["modelo_semantica_explicita", "modelo_classificacao_provavel", "notificacao_sinan"],
    )
    data_identificacao: str | None = Field(
        None,
        description="Data em que o evento foi identificado para o indivíduo relacionado, no formato AAAA-MM-DD.",
        examples=["2026-10-28"],
    )
    banco_origem_identificacao: str | None = Field(
        None,
        description="Banco de origem do registro de identificação do indivíduo.",
        examples=["e-SUS APS", "Sinan - Violências"],
    )
    id_registro_identificacao: str | None = Field(
        None,
        description="Identificador do registro de identificação do indivíduo no banco de origem (para e-SUS APS = co_seq_atendimento).",
        examples=["1234567890"],
    )


@router.post(
    "/relacao/{tipo_evento}",
    response_model=RelacaoResponse,
    # response_model_exclude_none=True,
    summary="Verificar relação",
    description=(
        "Verifica se existe relação entre **qualquer** dos identificadores informados e o `tipo_evento`. "
        "Os identificadores devem pertencer a um mesmo indivíduo para que a relação com um evento seja confirmada ou não. "
        "A resposta é `relacionado=true` quando há pelo menos um registro de evento para o mesmo indivíduo associado."
        "O campo `metodo_identificacao` indica o método utilizado para estabelecer a relação."
    ),
    # 401, 403, 413, 429 and 500 are documented for every route in app/api/v1/responses.py.
    responses={
        HTTPStatus.CONFLICT: {"description": "Identificadores correspondem a mais de um indivíduo."},
        HTTPStatus.UNPROCESSABLE_ENTITY: {"description": "Erro de validação do payload."},
    },
)
async def relacao(
    tipo_evento: Annotated[EventType, Path(description="Tipo do evento que será consultado.", examples=["violencia"])],
    payload: RelacaoRequest,
    request: Request,
    db: AsyncSession = Depends(get_db),
) -> RelacaoResponse:
    try:
        alert = await service.find_related_event(
            db,
            endpoint=request.url.path,
            event_type=tipo_evento,
            identifier_pairs=identifier_pairs(payload.identificadores),
        )
    except ConflictingIdentifiersError as e:
        # This route keeps its original 409 body ({"code", "message"} under detail).
        raise HTTPException(
            status_code=HTTPStatus.CONFLICT,
            detail={"code": "IDENTIFICADORES_CONFLITANTES", "message": str(e)},
        )

    if alert is None:
        return RelacaoResponse(relacionado=False)

    event = alert.event
    return RelacaoResponse(
        alerta_id=alert.alert_id,
        relacionado=True,
        metodo_identificacao=event.metodo_identificacao,
        data_identificacao=str(event.data_identificacao),
        banco_origem_identificacao=event.banco_origem_identificacao,
        # An admin-created alert's event carries a placeholder record id: never expose it.
        id_registro_identificacao=None if event.origem_carga == "manual" else event.id_registro_identificacao,
    )
