"""OpenAPI documentation of every response, built from the same message constants
the API returns at runtime (app.core.messages), so Swagger and behaviour match.
"""

from http import HTTPStatus
from typing import Any

from app.core import messages
from app.core.config import settings
from app.schemas.alerts import AlertaConflitoResponse
from app.schemas.common import ErrorDetail
from app.utils.openapi import json_examples

# OpenAPI docs are generated once, so they show the limits configured at startup.
MAX_BATCH_SIZE = settings.TELEMETRY_MAX_BATCH_SIZE
MAX_BODY_BYTES = settings.MAX_REQUEST_BODY_BYTES

ResponseDocs = dict[int | str, dict[str, Any]]

_EXAMPLE_UUID = "7a1e5c30-9b2d-4f8a-8c64-3d0e1f2a4b55"
_V = messages.VALIDATION_ERRORS
_V_FORMAT = _V["string_pattern_mismatch"]


def error_doc(description: str, *, headers: dict[str, Any] | None = None, **examples: str) -> dict[str, Any]:
    """Response doc for an `ErrorDetail` body, one named example per `detail` text."""
    doc: dict[str, Any] = {
        "model": ErrorDetail,
        "description": description,
        "content": json_examples(**{
            name: (detail, {"detail": detail}) for name, detail in examples.items()
        }),
    }
    if headers:
        doc["headers"] = headers
    return doc


def _rejection(campo: str, mensagem: str, evento_id: str | None = _EXAMPLE_UUID) -> dict[str, Any]:
    return {"evento_id": evento_id, "campo": campo, "mensagem": mensagem}


# --- Every authenticated route (enforced by middleware) -----------------------

COMMON_RESPONSES: ResponseDocs = {
    HTTPStatus.UNAUTHORIZED: error_doc(
        "Não autorizado: `X-API-Key` ausente ou inválida, ou, com HMAC ativo, "
        "`X-Timestamp`/`X-Signature` ausentes, fora da tolerância ou inválidos. "
        "Mesma resposta da API de consulta (spec 10).",
        api_key=messages.UNAUTHORIZED,
        timestamp_invalido=messages.TIMESTAMP_INVALID,
        timestamp_expirado=messages.TIMESTAMP_STALE,
        assinatura_ausente=messages.SIGNATURE_MISSING,
        assinatura_invalida=messages.SIGNATURE_INVALID,
    ),
    HTTPStatus.FORBIDDEN: error_doc(
        "Chamada de um IP fora da lista da chave (`API_KEY_ALLOWED_IPS`). Somente o backend "
        "da Pitang chama a API (spec Vital 9.1). A rejeição é registrada em log.",
        ip=messages.IP_NOT_ALLOWED,
    ),
    HTTPStatus.REQUEST_ENTITY_TOO_LARGE: error_doc(
        f"Corpo da requisição acima de {MAX_BODY_BYTES} bytes. Verificado antes da autenticação.",
        bytes=messages.BODY_TOO_LARGE.format(max_bytes=MAX_BODY_BYTES),
    ),
    HTTPStatus.TOO_MANY_REQUESTS: error_doc(
        f"Limite de {settings.RATE_LIMIT_REQUESTS} requisições a cada "
        f"{settings.RATE_LIMIT_WINDOW_SECONDS} segundos por IP excedido (quando ativo). "
        "Aguardar os segundos de `Retry-After` e reenviar.",
        headers={"Retry-After": {
            "description": "Segundos até a próxima janela do limite.",
            "schema": {"type": "integer", "minimum": 1},
        }},
        limite=messages.RATE_LIMITED.format(segundos=settings.RATE_LIMIT_WINDOW_SECONDS),
    ),
    HTTPStatus.INTERNAL_SERVER_ERROR: error_doc("Erro interno.", erro_interno=messages.INTERNAL_ERROR),
}


# --- Alert service (POST /alertas/exibicao and management) --------------------

_VALIDATION_422 = "Erro de validação da requisição: `detail` é um único texto `campo: motivo`."
_NO_STORE_HEADER = {"Cache-Control": {
    "description": "Sempre `no-store` nesta rota: a URL contém o CPF.",
    "schema": {"type": "string", "enum": ["no-store"]},
}}

DISPLAY_RESPONSES: ResponseDocs = {
    HTTPStatus.OK: {
        "description": (
            "Decisão pronta. Com `exibir=false`, `motivo_nao_exibir` diz por quê (apenas para "
            "registro) e os demais campos do alerta vêm nulos."
        ),
        "content": json_examples(
            exibir=("Mostrar o alerta", {
                "exibir": True, "motivo_nao_exibir": None, "relacionado": True,
                "alerta_id": "3f6c2a1e-8b4d-4c2f-9a7e-1d2b3c4d5e6f",
                "metodo_identificacao": "notificacao_sinan", "data_identificacao": "2026-10-28",
                "banco_origem_identificacao": "Sinan - Violências", "id_registro_identificacao": "1234567890",
            }),
            nao_exibir=("Não mostrar", {
                "exibir": False, "motivo_nao_exibir": "limite_de_profissionais", "relacionado": False,
                "alerta_id": None, "metodo_identificacao": None, "data_identificacao": None,
                "banco_origem_identificacao": None, "id_registro_identificacao": None,
            }),
        ),
    },
    HTTPStatus.CONFLICT: error_doc(
        "Os identificadores pertencem a mais de um indivíduo. O plugin não mostra nada.",
        conflito=messages.CONFLICTING_IDENTIFIERS,
    ),
    HTTPStatus.UNPROCESSABLE_ENTITY: error_doc(
        _VALIDATION_422,
        cnes=f"unidade_cnes: {_V_FORMAT}",
        profissional_ausente=f"profissional_id: {_V['missing']}",
        identificadores_vazio=f"identificadores: {_V['too_short']}",
    ),
}

_RETRY_AFTER_HEADER = {"Retry-After": {
    "description": "Segundos até a próxima janela do limite.",
    "schema": {"type": "integer", "minimum": 1},
}}


def _management_429(user_limit: str, user_message: str, *, extra_headers: dict[str, Any] | None = None
                    ) -> dict[str, Any]:
    """429 of a management route: per user, per API key (spec Vital 9.2) or per IP (when on)."""
    return error_doc(
        f"Limite excedido: {user_limit}, {settings.MANAGEMENT_KEY_LIMIT_PER_HOUR} chamadas de gestão "
        "por hora por chave, ou o limite por IP da API (quando ativo). Aguardar os segundos de "
        "`Retry-After`. A chamada recusada não é executada nem auditada.",
        headers={**(extra_headers or {}), **_RETRY_AFTER_HEADER},
        limite_usuario=user_message.format(segundos=3600),
        limite_chave=messages.MANAGEMENT_KEY_RATE_LIMITED.format(segundos=3600),
        limite_ip=messages.RATE_LIMITED.format(segundos=settings.RATE_LIMIT_WINDOW_SECONDS),
    )


MANAGEMENT_QUERY_RESPONSES: ResponseDocs = {
    HTTPStatus.OK: {
        "description": "Histórico do CPF, do ciclo mais recente ao mais antigo. Lista vazia quando não há alertas.",
        "headers": _NO_STORE_HEADER,
    },
    HTTPStatus.UNPROCESSABLE_ENTITY: error_doc(
        _VALIDATION_422,
        headers=_NO_STORE_HEADER,
        cpf=f"cpf: {messages.CPF_INVALID}",
        usuario_ausente=f"usuario_id: {_V['missing']}",
    ),
    HTTPStatus.TOO_MANY_REQUESTS: _management_429(
        f"{settings.MANAGEMENT_QUERY_LIMIT_PER_HOUR} consultas por hora por `usuario_id`",
        messages.MANAGEMENT_RATE_LIMITED, extra_headers=_NO_STORE_HEADER,
    ),
}

_MANAGEMENT_422 = error_doc(
    _VALIDATION_422 + " Nada é alterado.",
    motivo_vazio=f"motivo: {_V['string_too_short']}",
    motivo_longo=f"motivo: {_V['string_too_long']}",
    usuario_ausente=f"usuario_id: {_V['missing']}",
)

_WRITE_429 = _management_429(
    f"{settings.MANAGEMENT_WRITE_LIMIT_PER_HOUR} ações (criar, remover, reativar) por hora por `usuario_id`",
    messages.MANAGEMENT_WRITE_RATE_LIMITED,
)

MANAGEMENT_CREATE_RESPONSES: ResponseDocs = {
    HTTPStatus.CREATED: {"description": "Alerta criado, `ativo`."},
    HTTPStatus.TOO_MANY_REQUESTS: _WRITE_429,
    HTTPStatus.CONFLICT: {
        "model": AlertaConflitoResponse,
        "description": "Já existe alerta ativo do mesmo tipo e origem para o CPF: o corpo traz o `alerta_id` existente.",
        "content": json_examples(
            duplicado=("Alerta ativo já existe", {
                "detail": messages.ALERT_ALREADY_ACTIVE, "alerta_id": _EXAMPLE_UUID,
            }),
        ),
    },
    HTTPStatus.UNPROCESSABLE_ENTITY: error_doc(
        _VALIDATION_422 + " Nada é alterado.",
        cpf=f"cpf: {messages.CPF_INVALID}",
        amarelo_sinan=messages.YELLOW_ONLY_ESUS,
        unidade_sem_sinan=messages.NOTIFYING_UNIT_ONLY_SINAN,
        motivo_vazio=f"motivo: {_V['string_too_short']}",
        usuario_ausente=f"usuario_id: {_V['missing']}",
    ),
}

MANAGEMENT_ACTION_RESPONSES: ResponseDocs = {
    HTTPStatus.NOT_FOUND: error_doc("`alerta_id` desconhecido.", desconhecido=messages.ALERT_NOT_FOUND),
    HTTPStatus.CONFLICT: error_doc(
        "O estado do alerta não permite a ação.",
        estado=messages.ALERT_STATE_CONFLICT.format(estado="substituido"),
    ),
    HTTPStatus.UNPROCESSABLE_ENTITY: _MANAGEMENT_422,
    HTTPStatus.TOO_MANY_REQUESTS: _WRITE_429,
}

REMOVE_RESPONSES: ResponseDocs = {
    HTTPStatus.OK: {"description": "Alerta movido para `removido_manual`."},
    **MANAGEMENT_ACTION_RESPONSES,
}

REACTIVATE_RESPONSES: ResponseDocs = {
    HTTPStatus.CREATED: {"description": "Novo ciclo `ativo`, com `reativado_de`."},
    **MANAGEMENT_ACTION_RESPONSES,
}


# --- POST /api/v1/telemetria/eventos ------------------------------------------


TELEMETRY_RESPONSES: ResponseDocs = {
    HTTPStatus.OK: {
        "description": (
            "Lote recebido. `aceitos + duplicados + len(rejeitados)` é igual ao total enviado. "
            "Reenviar somente os eventos de `rejeitados`, corrigidos."
        ),
        "content": json_examples(
            lote_aceito=("Lote aceito", {"aceitos": 1, "duplicados": 0, "rejeitados": []}),
            lote_com_duplicado=("Lote com evento já recebido", {"aceitos": 1, "duplicados": 1, "rejeitados": []}),
            rejeicoes=(
                "Um exemplo de cada tipo de rejeição",
                {
                    "aceitos": 1,
                    "duplicados": 0,
                    "rejeitados": [
                        _rejection("evento_id", _V["missing"], evento_id=None),
                        _rejection("alerta_id", messages.NULL_VALUE),
                        _rejection("alerta_id", _V["uuid_parsing"]),
                        _rejection("evento", _V["literal_error"]),
                        _rejection("eventos[4]", _V["model_type"], evento_id=None),
                        _rejection("eventos[5]", messages.NULL_VALUE, evento_id=None),
                        _rejection("paciente_id", messages.FORBIDDEN_FIELD),
                        _rejection("extra.lista.1", messages.INVALID_TEXT),
                        _rejection("etapa", messages.INVALID_NUMBER),
                        _rejection("alerta_id", messages.CLOSURE_ALREADY_RECORDED),
                    ],
                },
            ),
        ),
    },
    HTTPStatus.REQUEST_ENTITY_TOO_LARGE: error_doc(
        "Lote acima do limite de eventos ou de bytes. Dividir em lotes menores e reenviar "
        "com os mesmos `evento_id`.",
        eventos=messages.BATCH_TOO_LARGE.format(max_eventos=MAX_BATCH_SIZE),
        bytes=messages.BODY_TOO_LARGE.format(max_bytes=MAX_BODY_BYTES),
    ),
    HTTPStatus.UNPROCESSABLE_ENTITY: error_doc(
        "Chamada inválida (o lote inteiro). Corrigir o cliente; não reenviar automaticamente. "
        "Problemas em eventos individuais não geram 422: voltam em `rejeitados` com status 200.",
        lote_vazio=messages.EMPTY_BATCH,
        corpo_ausente=messages.BODY_MISSING,
        json_malformado=_V["json_invalid"],
        corpo_nao_objeto=_V["model_attributes_type"],
        eventos_ausente=f"eventos: {_V['missing']}",
        eventos_nulo=f"eventos: {messages.NULL_VALUE}",
        eventos_nao_lista=f"eventos: {_V['list_type']}",
    ),
    HTTPStatus.INTERNAL_SERVER_ERROR: error_doc(
        "Erro interno: nada do lote foi armazenado. Reenviar o mesmo lote, com os mesmos "
        "`evento_id`, com espera crescente.",
        erro_interno=messages.INTERNAL_ERROR,
    ),
}
