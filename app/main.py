import logging

from fastapi import FastAPI

from app.api.v1.router import api_router
from app.core.auth import ApiAuthMiddleware
from app.core.body_limit import BodySizeLimitMiddleware
from app.core.config import settings
from app.core.errors import domain_exception_handler, internal_exception_handler
from app.core.logging import configure_logging, RequestLoggingMiddleware
from app.core.rate_limit import RateLimitMiddleware
from app.db.session import db_ping
from app.services.exceptions import DomainError
from app.utils.openapi import keep_nulls_in_examples

configure_logging()

app = FastAPI(
    title="API Monitoramento Saúde - Vital Strategies Brasil",
    version="1.0.0",
    description=(
        "API para consulta de relações entre identificadores e eventos de saúde. "
        "Esta API **não** armazena dados pessoais: trabalha com identificadores e eventos "
        "associados a indivíduos anonimizados."
    ),
    openapi_tags=[
        {
            "name": "relacao",
            "description": "Endpoints para verificar se existe relação entre identificadores e um tipo de evento.",
        },
        {
            "name": "alertas",
            "description": (
                "Serviço de alertas: decisão de exibição com as regras já aplicadas e gestão dos "
                "alertas (consultar, criar, remover, reativar) pelos administradores do Integra.aí."
            ),
        },
        {
            "name": "telemetria",
            "description": "Recebimento dos eventos do plugin de alertas: exibição, orientação e feedback dos profissionais.",
        },
        {
            "name": "health",
            "description": "Verificações de disponibilidade da API e do banco de dados.",
        },
    ],
)

# No CORS middleware on purpose (Vital spec 9.1): only Pitang's backend calls the API,
# so no browser page or extension gets a CORS answer.
if settings.ENV == "prod" and not settings.REQUIRE_IP_ALLOWLIST:
    logging.getLogger("app.auth").warning(
        '{"event":"ip_allowlist_desligada","detalhe":"REQUIRE_IP_ALLOWLIST is off in production '
        '(Vital spec 9.1 makes it mandatory once Pitang provides its outbound IP)"}'
    )

# The last middleware added runs first. Request order:
# logging -> rate limit -> body size limit -> auth (key, IP, HMAC; reads the whole body) -> route.
app.add_middleware(ApiAuthMiddleware)
app.add_middleware(BodySizeLimitMiddleware)
app.add_middleware(RateLimitMiddleware)
app.add_middleware(RequestLoggingMiddleware)
app.include_router(api_router, prefix="/api/v1")
app.add_exception_handler(DomainError, domain_exception_handler)
app.add_exception_handler(Exception, internal_exception_handler)
keep_nulls_in_examples(app)


@app.get("/health", tags=["health"])
async def health() -> dict[str, str]:
    return {"status": "ok"}


@app.get("/health/db", tags=["health"])
async def health_db() -> dict[str, str]:
    ok = await db_ping()
    return (
        {"status": "ok", "database": "up"}
        if ok
        else {"status": "degraded", "database": "down"}
    )
