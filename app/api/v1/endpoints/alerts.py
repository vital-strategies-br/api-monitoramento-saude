import time
from http import HTTPStatus
from typing import Annotated, cast
from uuid import UUID

from fastapi import APIRouter, Depends, Path, Query, Request
from fastapi.responses import JSONResponse
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.v1.responses import (
    DISPLAY_RESPONSES,
    MANAGEMENT_CREATE_RESPONSES,
    MANAGEMENT_QUERY_RESPONSES,
    REACTIVATE_RESPONSES,
    REMOVE_RESPONSES,
)
from app.core import messages
from app.core.config import settings
from app.core.errors import PlainErrorRoute
from app.core.rate_limit import management_key_limiter, management_query_limiter, management_write_limiter
from app.db.repositories.cycle_repo import CycleRow
from app.db.session import get_db
from app.schemas.alerts import (
    AcaoAlertaRequest,
    AlertaCriadoResponse,
    AlertaReativadoResponse,
    AlertaRemovidoResponse,
    CicloAlerta,
    CriarAlertaRequest,
    ExibicaoRequest,
    ExibicaoResponse,
    HistoricoAlertasResponse,
    MotivoNaoExibir,
    UsuarioId,
)
from app.schemas.common import Cpf, identifier_pairs
from app.services.display_rules import INICIO_CRIACAO_MANUAL, INICIO_REATIVACAO, MOTIVO_REMOVIDO_MANUAL
from app.services.display_service import DisplayAnswer, DisplayQuery, DisplayService
from app.services.management_service import Caller, ManagementService, NewAlert
from app.utils.http import api_key_fingerprint, client_ip_address, error_response

# Domain errors (409 conflicting identifiers, 404 unknown alert, 409 state or duplicate)
# become responses in app.core.errors.domain_exception_handler.
router = APIRouter(tags=["alertas"], route_class=PlainErrorRoute)
display_service = DisplayService()
management_service = ManagementService()

_HOUR = 3600
_MANUAL_ACTIONS = {INICIO_REATIVACAO: "reativacao", INICIO_CRIACAO_MANUAL: "criacao"}


# --- display decision ---------------------------------------------------------

def _display_response(answer: DisplayAnswer) -> ExibicaoResponse:
    cycle = answer.cycle
    if not answer.decision.exibir or cycle is None:
        # With exibir false the alert fields stay null (contract ch. 4).
        return ExibicaoResponse(
            exibir=False, relacionado=False,
            motivo_nao_exibir=cast(MotivoNaoExibir | None, answer.decision.motivo_nao_exibir),
        )
    return ExibicaoResponse(
        exibir=True,
        relacionado=True,
        motivo_nao_exibir=None,
        alerta_id=cycle.state.alerta_id,
        metodo_identificacao=cycle.state.codigo,  # type: ignore[arg-type]
        data_identificacao=cycle.data_identificacao.isoformat(),
        banco_origem_identificacao=cycle.banco_origem_identificacao,
        id_registro_identificacao=cycle.id_registro_identificacao,
    )


@router.post(
    "/alertas/exibicao",
    response_model=ExibicaoResponse,
    summary="Decidir exibição do alerta",
    description=(
        "Retorna a decisão pronta, com as regras de exibição já aplicadas pelo serviço: se o plugin "
        "deve mostrar o alerta **a este profissional, nesta unidade, agora**. Não tem efeito colateral: "
        "só o evento `alerta_exibido` conta como exibição, então repetir a consulta é seguro.\n\n"
        "Com `exibir=false` o plugin não mostra nada e não envia `alerta_exibido`; os demais campos "
        "do alerta vêm nulos. Se a consulta falhar, o plugin não mostra nada e o atendimento segue."
    ),
    responses=DISPLAY_RESPONSES,
)
async def exibicao(
    payload: ExibicaoRequest,
    request: Request,
    db: AsyncSession = Depends(get_db),
) -> ExibicaoResponse:
    answer = await display_service.decide(db, DisplayQuery(
        endpoint=request.url.path,
        identifier_pairs=identifier_pairs(payload.identificadores),
        profissional_id=payload.profissional_id,
        unidade_cnes=payload.unidade_cnes,
        atendimento_id=payload.atendimento_id,
    ))
    return _display_response(answer)


# --- management -----------------------------------------------------------------

def _caller(request: Request, usuario_id: str) -> Caller:
    # ApiAuthMiddleware has already validated this header.
    return Caller(
        usuario_id=usuario_id,
        cliente=api_key_fingerprint(request.headers["x-api-key"]),
        ip_origem=client_ip_address(request.scope),
    )


def _over_limit(caller: Caller, *, write: bool) -> JSONResponse | None:
    """429 when the API key or the user is over its management limit (Vital spec 9.2), else None.

    Counted per worker process. Calls refused here reach neither the service nor the audit.
    """
    if write:
        user = (management_write_limiter, settings.MANAGEMENT_WRITE_LIMIT_PER_HOUR,
                messages.MANAGEMENT_WRITE_RATE_LIMITED)
    else:
        user = (management_query_limiter, settings.MANAGEMENT_QUERY_LIMIT_PER_HOUR,
                messages.MANAGEMENT_RATE_LIMITED)
    checks = (
        (caller.cliente, management_key_limiter, settings.MANAGEMENT_KEY_LIMIT_PER_HOUR,
         messages.MANAGEMENT_KEY_RATE_LIMITED),
        (caller.usuario_id, *user),
    )
    for who, limiter, limit, message in checks:
        retry_after = limiter.hit(who, limit=limit, window_seconds=_HOUR, now=time.monotonic())
        if retry_after is not None:
            return error_response(HTTPStatus.TOO_MANY_REQUESTS, message.format(segundos=retry_after),
                                  headers={"Retry-After": str(retry_after)})
    return None


def _ciclo(cycle: CycleRow) -> CicloAlerta:
    state = cycle.state
    return CicloAlerta(
        alerta_id=state.alerta_id,
        tipo=cycle.tipo,  # type: ignore[arg-type]
        metodo_identificacao=state.codigo,  # type: ignore[arg-type]
        estado=state.estado,  # type: ignore[arg-type]
        data_identificacao=cycle.data_identificacao,
        criado_em=cycle.criado_em,
        encerrado_em=cycle.encerrado_em,
        motivo_encerramento=state.motivo_encerramento,  # type: ignore[arg-type]
        # Last manual action on the cycle: removal, else how it started.
        acao_manual=("remocao" if state.motivo_encerramento == MOTIVO_REMOVIDO_MANUAL
                     else _MANUAL_ACTIONS.get(cycle.inicio_ciclo)),  # type: ignore[arg-type]
        profissionais_que_viram=state.profissionais_vistos,
        reativado_de=cycle.reativado_de,
    )


@router.get(
    "/alertas",
    response_model=HistoricoAlertasResponse,
    summary="Consultar histórico de alertas de um CPF",
    description=(
        "Histórico dos ciclos de alerta de **um** CPF, do mais recente ao mais antigo. Apenas "
        "identificadores, categorias e contagens. Não conta como exibição e gera registro de auditoria.\n\n"
        "O CPF vai na query string somente nesta rota: o serviço mascara a query string nos logs e "
        "responde com `Cache-Control: no-store`. O cliente não deve registrar a query string nem "
        f"guardar a resposta em cache. Limites: {settings.MANAGEMENT_QUERY_LIMIT_PER_HOUR} "
        f"consultas por hora por `usuario_id` e {settings.MANAGEMENT_KEY_LIMIT_PER_HOUR} chamadas "
        "de gestão por hora por chave."
    ),
    responses=MANAGEMENT_QUERY_RESPONSES,
)
async def consultar(
    request: Request,
    cpf: Annotated[Cpf, Query(description="CPF do paciente, 11 dígitos (pontuação é ignorada).")],
    usuario_id: Annotated[UsuarioId, Query()],
    db: AsyncSession = Depends(get_db),
) -> HistoricoAlertasResponse | JSONResponse:
    # Cache-Control: no-store is set on every response of this path by RequestLoggingMiddleware.
    caller = _caller(request, usuario_id)
    if (limited := _over_limit(caller, write=False)) is not None:
        return limited
    cycles = await management_service.history(db, cpf=cpf, caller=caller)
    return HistoricoAlertasResponse(ciclos=[_ciclo(c) for c in cycles])


@router.post(
    "/alertas",
    response_model=AlertaCriadoResponse,
    status_code=HTTPStatus.CREATED,
    summary="Criar alerta",
    description=(
        "Cria um alerta ativo, marcado como criado manualmente. A origem escolhida define as regras "
        "de exibição. Se já existir alerta ativo do mesmo tipo e origem para o CPF: 409 com o "
        "`alerta_id` existente."
    ),
    responses=MANAGEMENT_CREATE_RESPONSES,
)
async def criar(
    payload: CriarAlertaRequest,
    request: Request,
    db: AsyncSession = Depends(get_db),
) -> AlertaCriadoResponse | JSONResponse:
    caller = _caller(request, payload.usuario_id)
    if (limited := _over_limit(caller, write=True)) is not None:
        return limited
    alerta_id = await management_service.create(db, caller=caller, alert=NewAlert(
        cpf=payload.cpf, tipo=payload.tipo, origem=payload.origem,
        unidade_notificadora_cnes=payload.unidade_notificadora_cnes, motivo=payload.motivo,
    ))
    return AlertaCriadoResponse(alerta_id=alerta_id)


AlertaIdPath = Annotated[UUID, Path(description="`alerta_id` do ciclo.")]


@router.post(
    "/alertas/{alerta_id}/remover",
    response_model=AlertaRemovidoResponse,
    summary="Remover alerta",
    description=(
        "Move um alerta `ativo` para `removido_manual`. A consulta de exibição passa a tratá-lo "
        "como `sem_alerta`. Nada é apagado; uma atualização posterior da base pode trazer o alerta "
        "de volta como novo ciclo."
    ),
    responses=REMOVE_RESPONSES,
)
async def remover(
    alerta_id: AlertaIdPath,
    payload: AcaoAlertaRequest,
    request: Request,
    db: AsyncSession = Depends(get_db),
) -> AlertaRemovidoResponse | JSONResponse:
    caller = _caller(request, payload.usuario_id)
    if (limited := _over_limit(caller, write=True)) is not None:
        return limited
    await management_service.remove(db, alerta_id=alerta_id, motivo=payload.motivo, caller=caller)
    return AlertaRemovidoResponse(alerta_id=alerta_id)


@router.post(
    "/alertas/{alerta_id}/reativar",
    response_model=AlertaReativadoResponse,
    status_code=HTTPStatus.CREATED,
    summary="Reativar alerta",
    description=(
        "Cria um novo ciclo (novo `alerta_id`, com `reativado_de`) a partir de um alerta "
        "`encerrado_regra` ou `removido_manual`; as regras recomeçam do zero e o ciclo anterior "
        "passa a `substituido`. Alerta ativo ou substituído: 409."
    ),
    responses=REACTIVATE_RESPONSES,
)
async def reativar(
    alerta_id: AlertaIdPath,
    payload: AcaoAlertaRequest,
    request: Request,
    db: AsyncSession = Depends(get_db),
) -> AlertaReativadoResponse | JSONResponse:
    caller = _caller(request, payload.usuario_id)
    if (limited := _over_limit(caller, write=True)) is not None:
        return limited
    new_id = await management_service.reactivate(db, alerta_id=alerta_id, motivo=payload.motivo, caller=caller)
    return AlertaReativadoResponse(alerta_id=new_id, reativado_de=alerta_id)
