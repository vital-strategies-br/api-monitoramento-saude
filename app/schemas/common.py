"""Types shared by every route: error body, identifiers, CNES and CPF.

Values from the plugin's JavaScript arrive in three broken shapes, all refused
here with a message that names the field:
* `null` (also what JSON.stringify writes for NaN and undefined array items):
  Pydantic reports it, and app.utils.validation names it "valor nulo".
* a missing key (an `undefined` property): "campo obrigatório ausente".
* the text "undefined", "null" or "NaN", from interpolating an unset variable
  into a string: refused by `Identifier` and `Identificador` as "valor nulo".
"""

from typing import Annotated, Literal

from pydantic import AfterValidator, BaseModel, Field, StringConstraints, ValidationInfo, field_validator
from pydantic_core import PydanticCustomError

from app.core import messages

# What JavaScript writes when an unset value is interpolated into text.
_JS_NULL_TEXTS = frozenset({"undefined", "null", "nan"})
# Identifier types compared as digits only (punctuation is dropped).
_NUMERIC_IDENTIFIERS = frozenset({"cpf", "cns"})


def invalid(message: str) -> PydanticCustomError:
    """A validation error whose message is returned to the client as written."""
    return PydanticCustomError(messages.INVALID_REQUEST_ERROR, message)


def _not_js_null(value: str) -> str:
    if value.lower() in _JS_NULL_TEXTS:
        raise invalid(messages.NULL_VALUE)
    return value


# Hashes and ids chosen by the client (profissional_id, usuario_id, atendimento_id...).
Identifier = Annotated[
    str,
    StringConstraints(strip_whitespace=True, min_length=1, max_length=256),
    AfterValidator(_not_js_null),
]

Cnes = Annotated[str, StringConstraints(pattern=r"^[0-9]{7}$")]

# The identification methods that generate alerts (display_rules.ALERT_KINDS).
IdentificationMethod = Literal["notificacao_sinan", "modelo_semantica_explicita", "modelo_classificacao_provavel"]


def normalize_cpf(value: str) -> str:
    digits = "".join(ch for ch in value if ch.isdigit())
    if len(digits) != 11:
        raise invalid(messages.CPF_INVALID)
    return digits


# CPF with or without punctuation; validated and kept as 11 digits.
Cpf = Annotated[str, AfterValidator(normalize_cpf)]


class ErrorDetail(BaseModel):
    """Body of every error response: one human-readable text under `detail`."""

    detail: str = Field(
        ...,
        description="Mensagem de erro, sempre um único texto (nunca lista ou objeto).",
        examples=["Lote vazio: informe ao menos 1 evento"],
    )


class Identificador(BaseModel):
    """One patient identifier, as the plugin reads it from the e-SUS APS screen."""

    tipo: Annotated[str, StringConstraints(strip_whitespace=True, to_lower=True, min_length=1, max_length=32)] = Field(
        ..., description="Tipo do identificador (ex.: cpf, cns).", examples=["cpf", "cns"],
    )
    valor: Annotated[str, StringConstraints(max_length=128)] = Field(
        ...,
        description=(
            "Valor do identificador. Para `cpf` e `cns`, o valor é normalizado removendo "
            "caracteres não numéricos."
        ),
        examples=["123.456.789-01"],
    )

    @field_validator("valor")
    @classmethod
    def normalize_value(cls, value: str, info: ValidationInfo) -> str:
        if info.data.get("tipo") in _NUMERIC_IDENTIFIERS:
            normalized = "".join(ch for ch in value if ch.isdigit())
        else:
            normalized = _not_js_null(value.strip())
        if not normalized:
            raise invalid(messages.EMPTY_IDENTIFIER)
        return normalized


# 1 to 10 identifiers of one patient per query.
IdentifierList = Annotated[
    list[Identificador],
    Field(min_length=1, max_length=10, description="Identificadores do paciente. Mínimo: 1. Máximo: 10."),
]


def identifier_pairs(identifiers: list[Identificador]) -> list[tuple[str, str]]:
    return [(i.tipo, i.valor) for i in identifiers]
