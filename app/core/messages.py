"""Client-facing messages: the single source for runtime responses and Swagger examples.

Every error body is {"detail": "<one of these texts>"}; per-event rejections use
the same texts in `rejeitados[].mensagem`. Telemetry texts are Portuguese, as in
the Alert Plugin Final Specification. Limits are interpolated from settings,
never written into the text.
"""

# --- Request-level errors (`detail`) ------------------------------------------
EMPTY_BATCH = "Lote vazio: informe ao menos 1 evento"
BATCH_TOO_LARGE = "Lote acima do limite: envie no máximo {max_eventos} eventos por chamada"
BODY_TOO_LARGE = "Corpo da requisição acima do limite: envie no máximo {max_bytes} bytes por chamada"
BODY_MISSING = "corpo da requisição ausente"
RATE_LIMITED = "Limite de requisições excedido: tente novamente em {segundos} segundos"
INTERNAL_ERROR = "Erro interno"
CONFLICTING_IDENTIFIERS = "Identificadores informados correspondem a mais de um indivíduo."

# Alert management (contract ch. 6)
ALERT_NOT_FOUND = "alerta_id desconhecido"
ALERT_ALREADY_ACTIVE = "Já existe alerta ativo do mesmo tipo e origem para este CPF"
ALERT_STATE_CONFLICT = "Estado do alerta não permite esta ação: {estado}"
MANAGEMENT_RATE_LIMITED = "Limite de consultas por usuário excedido: tente novamente em {segundos} segundos"
MANAGEMENT_WRITE_RATE_LIMITED = "Limite de ações de gestão por usuário excedido: tente novamente em {segundos} segundos"
MANAGEMENT_KEY_RATE_LIMITED = "Limite de chamadas de gestão por chave excedido: tente novamente em {segundos} segundos"
YELLOW_ONLY_ESUS = "origem: alerta amarelo só aceita esus_aps"
CPF_INVALID = "CPF deve ter 11 dígitos"
EMPTY_IDENTIFIER = "valor vazio depois de remover a pontuação"
NOTIFYING_UNIT_ONLY_SINAN = "unidade_notificadora_cnes: só pode ser informada com origem sinan"

# Authentication (ApiAuthMiddleware). Kept in English: the alert query API
# already returns these texts in production, so changing them changes its contract.
UNAUTHORIZED = "Unauthorized"
TIMESTAMP_INVALID = "Missing/invalid X-Timestamp"
TIMESTAMP_STALE = "Stale request"
SIGNATURE_MISSING = "Missing signature/secret"
SIGNATURE_INVALID = "Invalid signature"
IP_NOT_ALLOWED = "IP not allowed"

# --- Per-event rejections (`rejeitados[].mensagem`) ---------------------------
CLOSURE_ALREADY_RECORDED = "alerta_encerrado já registrado para este alerta_id"
FORBIDDEN_FIELD = "campo não permitido"
NULL_VALUE = "valor nulo não permitido"
INVALID_TEXT = "texto com caractere não permitido (\\u0000 ou Unicode inválido)"
INVALID_NUMBER = "número não permitido (NaN, Infinity ou fora do intervalo)"
UNSTORABLE_EVENT = "evento contém valor que o banco de dados não aceita"
INVALID_VALUE = "valor inválido"
# Feedback that the modal (Alert Plugin Final Specification, ch. 4) cannot produce.
FEEDBACK_ALERT_TYPE_MISMATCH = "resposta não corresponde ao tipo do alerta (V1.x para vermelho, A1.x para amarelo)"
FEEDBACK_QUESTION_MISMATCH = "pergunta não corresponde à resposta da etapa 1"
FEEDBACK_OPTION_MISMATCH = "opção não pertence à pergunta da etapa 2"
FEEDBACK_OPTION_REPEATED = "opção repetida"
FEEDBACK_SINGLE_CHOICE = "a pergunta P2-D exige exatamente uma opção"
QUESTION_STEP_MISMATCH = "pergunta não corresponde a etapa_atual"

# Error types raised by our own validators: their message is already one of the texts above.
FORBIDDEN_FIELD_ERROR = "campo_proibido"
UNSTORABLE_VALUE_ERROR = "valor_nao_armazenavel"
INVALID_REQUEST_ERROR = "requisicao_invalida"
OWN_ERROR_TYPES = frozenset({FORBIDDEN_FIELD_ERROR, UNSTORABLE_VALUE_ERROR, INVALID_REQUEST_ERROR})

# Pydantic error type -> message. Any other Pydantic type falls back to INVALID_VALUE,
# so no English text from the library reaches the client.
VALIDATION_ERRORS = {
    "missing": "campo obrigatório ausente",
    "uuid_parsing": "valor não é um UUID válido",
    "uuid_type": "valor não é um UUID válido",
    "literal_error": "valor não permitido",
    "string_type": "valor deve ser texto",
    "list_type": "valor deve ser uma lista",
    "model_type": "valor deve ser um objeto JSON",
    "model_attributes_type": "valor deve ser um objeto JSON",
    "dict_type": "valor deve ser um objeto JSON",
    "json_invalid": "JSON malformado",
    "json_type": "JSON malformado",
    "string_too_short": "valor vazio não permitido",
    "too_short": "quantidade de itens abaixo do mínimo",
    "too_long": "quantidade de itens acima do máximo",
    "string_too_long": "texto acima do tamanho máximo",
    "string_pattern_mismatch": "formato inválido",
    "datetime_parsing": "data e hora inválida (ISO 8601 com fuso horário)",
    "datetime_type": "data e hora inválida (ISO 8601 com fuso horário)",
    "timezone_aware": "data e hora sem fuso horário",
    "int_type": "valor deve ser um número inteiro",
    "int_parsing": "valor deve ser um número inteiro",
    "int_from_float": "valor deve ser um número inteiro",
    "bool_type": "valor deve ser true ou false",
    "bool_parsing": "valor deve ser true ou false",
    "greater_than_equal": "valor abaixo do mínimo",
}

# Every text an event rejection can carry, in a stable order (documented in Swagger).
REJECTION_MESSAGES = tuple(dict.fromkeys([
    VALIDATION_ERRORS["missing"],
    NULL_VALUE,
    VALIDATION_ERRORS["uuid_parsing"],
    VALIDATION_ERRORS["literal_error"],
    VALIDATION_ERRORS["model_type"],
    VALIDATION_ERRORS["string_type"],
    VALIDATION_ERRORS["string_too_short"],
    VALIDATION_ERRORS["string_pattern_mismatch"],
    VALIDATION_ERRORS["list_type"],
    VALIDATION_ERRORS["datetime_parsing"],
    VALIDATION_ERRORS["timezone_aware"],
    VALIDATION_ERRORS["int_type"],
    VALIDATION_ERRORS["bool_type"],
    VALIDATION_ERRORS["greater_than_equal"],
    FEEDBACK_ALERT_TYPE_MISMATCH,
    FEEDBACK_QUESTION_MISMATCH,
    FEEDBACK_OPTION_MISMATCH,
    FEEDBACK_OPTION_REPEATED,
    FEEDBACK_SINGLE_CHOICE,
    QUESTION_STEP_MISMATCH,
    FORBIDDEN_FIELD,
    INVALID_TEXT,
    INVALID_NUMBER,
    CLOSURE_ALREADY_RECORDED,
    UNSTORABLE_EVENT,
    INVALID_VALUE,
]))
