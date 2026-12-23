from datetime import date, datetime
from typing import Annotated, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

from app.core import messages
from app.schemas.common import Cnes, Cpf, IdentificationMethod, Identifier, IdentifierList, invalid

Motivo = Annotated[
    str,
    StringConstraints(strip_whitespace=True, min_length=1, max_length=500),
    Field(description="Motivo da ação, até 500 caracteres. **Não incluir dados clínicos.**"),
]
UsuarioId = Annotated[Identifier, Field(description="Hash estável do usuário do Integra.aí. Nunca o CPF.")]

MotivoNaoExibir = Literal["sem_alerta", "unidade_notificadora", "limite_de_profissionais", "encerrado_regra"]


# --- POST /alertas/exibicao -------------------------------------------------------

class ExibicaoRequest(BaseModel):
    model_config = ConfigDict(json_schema_extra={"examples": [{
        "identificadores": [{"tipo": "cpf", "valor": "04335193041"}],
        "profissional_id": "b7e2f04c9a1d5e3f8a6b2c4d0e1f9a8b7c6d5e4f3a2b1c0d9e8f7a6b5c4d3e2f",
        "unidade_cnes": "0000000",
        "atendimento_id": "ATD-000123",
    }]})

    identificadores: IdentifierList
    profissional_id: Identifier = Field(..., description="Hash estável do profissional no e-SUS APS. Nunca o CPF.")
    unidade_cnes: Cnes = Field(..., description="CNES da unidade do atendimento, 7 dígitos.", examples=["0000000"])
    atendimento_id: Identifier = Field(..., description="Identificador do atendimento no e-SUS APS.")


class ExibicaoResponse(BaseModel):
    model_config = ConfigDict(json_schema_extra={"examples": [
        {
            "exibir": True, "motivo_nao_exibir": None, "relacionado": True,
            "alerta_id": "3f6c2a1e-8b4d-4c2f-9a7e-1d2b3c4d5e6f",
            "metodo_identificacao": "notificacao_sinan", "data_identificacao": "2026-10-28",
            "banco_origem_identificacao": "Sinan - Violências", "id_registro_identificacao": "1234567890",
        },
        {
            "exibir": False, "motivo_nao_exibir": "limite_de_profissionais", "relacionado": False,
            "alerta_id": None, "metodo_identificacao": None, "data_identificacao": None,
            "banco_origem_identificacao": None, "id_registro_identificacao": None,
        },
    ]})

    exibir: bool = Field(..., description="`true` quando o plugin deve mostrar o alerta a este profissional agora.")
    motivo_nao_exibir: MotivoNaoExibir | None = Field(
        None, description="Preenchido quando `exibir` é `false`. Apenas para registro.",
    )
    relacionado: bool = Field(..., description="Igual a `exibir`; mantido pela compatibilidade com a rota de relação.")
    alerta_id: UUID | None = None
    metodo_identificacao: IdentificationMethod | None = None
    data_identificacao: str | None = None
    banco_origem_identificacao: str | None = None
    id_registro_identificacao: str | None = None


# --- management ----------------------------------------------------------------

class CriarAlertaRequest(BaseModel):
    model_config = ConfigDict(json_schema_extra={"examples": [
        {"cpf": "10132960443", "tipo": "vermelho", "origem": "sinan", "unidade_notificadora_cnes": "0000000",
         "usuario_id": "a1b2c3d4e5f6", "motivo": "Teste no ambiente de treinamento"},
        {"cpf": "04335193041", "tipo": "amarelo", "origem": "esus_aps",
         "usuario_id": "a1b2c3d4e5f6", "motivo": "Teste no ambiente de treinamento"},
    ]})

    cpf: Cpf = Field(..., description="CPF do paciente, 11 dígitos (pontuação é ignorada).")
    tipo: Literal["vermelho", "amarelo"]
    origem: Literal["sinan", "esus_aps"] = Field(..., description="`sinan` ou `esus_aps` para vermelho; só `esus_aps` para amarelo.")
    unidade_notificadora_cnes: Cnes | None = Field(
        None,
        description=(
            "CNES da unidade notificadora no SINAN. Opcional, somente com origem `sinan`. "
            "Guardado como `cnes_registro` do alerta (regra RV-2)."
        ),
    )
    usuario_id: UsuarioId
    motivo: Motivo

    @model_validator(mode="after")
    def check_combination(self) -> "CriarAlertaRequest":
        if self.tipo == "amarelo" and self.origem != "esus_aps":
            raise invalid(messages.YELLOW_ONLY_ESUS)
        if self.unidade_notificadora_cnes is not None and self.origem != "sinan":
            raise invalid(messages.NOTIFYING_UNIT_ONLY_SINAN)
        return self


class AcaoAlertaRequest(BaseModel):
    model_config = ConfigDict(json_schema_extra={"examples": [
        {"usuario_id": "a1b2c3d4e5f6", "motivo": "Alerta criado por engano"},
    ]})

    usuario_id: UsuarioId
    motivo: Motivo


class AlertaCriadoResponse(BaseModel):
    alerta_id: UUID
    estado: Literal["ativo"] = "ativo"


class AlertaReativadoResponse(BaseModel):
    alerta_id: UUID = Field(..., description="Novo ciclo.")
    reativado_de: UUID
    estado: Literal["ativo"] = "ativo"


class AlertaRemovidoResponse(BaseModel):
    alerta_id: UUID
    estado: Literal["removido_manual"] = "removido_manual"


class AlertaConflitoResponse(BaseModel):
    detail: str = Field(..., examples=[messages.ALERT_ALREADY_ACTIVE])
    alerta_id: UUID | None = Field(None, description="Alerta ativo já existente (somente na criação).")


class CicloAlerta(BaseModel):
    alerta_id: UUID
    tipo: Literal["vermelho", "amarelo"]
    metodo_identificacao: IdentificationMethod
    estado: Literal["ativo", "encerrado_regra", "removido_manual", "substituido"]
    data_identificacao: date
    criado_em: datetime
    encerrado_em: datetime | None
    motivo_encerramento: Literal["negou_explicitamente", "limite_de_profissionais", "removido_manual"] | None
    acao_manual: Literal["criacao", "reativacao", "remocao"] | None = Field(
        None, description="Última ação manual sobre o ciclo, se houver.",
    )
    profissionais_que_viram: int
    reativado_de: UUID | None


class HistoricoAlertasResponse(BaseModel):
    ciclos: list[CicloAlerta] = Field(..., description="Ciclos do paciente, do mais recente ao mais antigo.")
