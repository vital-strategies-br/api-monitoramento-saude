import ipaddress
from typing import List, Literal, Optional
from pydantic_settings import BaseSettings, SettingsConfigDict
from pydantic import Field, field_validator

from app.utils.text import split_csv


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_ignore_empty=True,
        extra="ignore",
    )

    # Environment
    ENV: Literal["dev", "prod"] = "dev"

    # DB (pre-existing)
    DATABASE_URL: str
    DATABASE_POOL_SIZE: int = 5
    DATABASE_MAX_OVERFLOW: int = 5
    DATABASE_POOL_TIMEOUT: int = 60  # seconds

    # Auth
    # Comma-separated list of keys: "key1,key2,key3"
    API_KEYS: str = ""
    API_SECRET: str = ""

    # HMAC / Timestamp
    REQUIRE_HMAC: Optional[bool] = None
    TIMESTAMP_TOLERANCE_SECONDS: int = 300

    # Source IP allowlist per API key (Vital spec 9.1): only Pitang's backend calls the API.
    # JSON object: {"<api-key>": ["203.0.113.10", "10.0.0.0/24"]}. A key with a list is
    # accepted only from those IPs (CIDR allowed); any other IP gets 403 and is logged.
    API_KEY_ALLOWED_IPS: dict[str, list[str]] = Field(default_factory=dict)
    # When true, a key without a list is refused too. Mandatory in production (spec 9.1):
    # turn it on once Pitang's outbound IP is in API_KEY_ALLOWED_IPS.
    REQUIRE_IP_ALLOWLIST: bool = False

    # Rejected calls (bad key, IP, timestamp or signature) are logged; after this many
    # in a row from the same key an ERROR "rejeicoes_consecutivas" is logged for alerting.
    AUTH_REJECTION_ALERT_THRESHOLD: int = Field(default=5, gt=0)

    # Telemetry: maximum events per POST /api/v1/telemetria/eventos batch
    TELEMETRY_MAX_BATCH_SIZE: int = Field(default=200, gt=0)

    # Maximum request body, in bytes, for every authenticated route.
    # Checked before authentication reads the body.
    MAX_REQUEST_BODY_BYTES: int = Field(default=1_048_576, gt=0)

    # Rate limit per client IP on authenticated routes (fixed window, per worker process).
    # Client IP comes from X-Forwarded-For only for proxies listed in FORWARDED_ALLOW_IPS.
    RATE_LIMIT_ENABLED: bool = False
    RATE_LIMIT_REQUESTS: int = Field(default=120, gt=0)
    RATE_LIMIT_WINDOW_SECONDS: int = Field(default=60, gt=0)
    # Comma-separated client IPs never rate limited (e.g. the Pitang backend outbound IP)
    RATE_LIMIT_EXEMPT_IPS: str = ""

    # Alert management: queries (GET /api/v1/alertas) per usuario_id per hour (contract ch. 6).
    # Counted per worker process, like the IP rate limit.
    MANAGEMENT_QUERY_LIMIT_PER_HOUR: int = Field(default=30, gt=0)
    # Create, remove and reactivate calls per usuario_id per hour.
    MANAGEMENT_WRITE_LIMIT_PER_HOUR: int = Field(default=30, gt=0)
    # Every management call (query and writes) per API key per hour (Vital spec 9.2).
    MANAGEMENT_KEY_LIMIT_PER_HOUR: int = Field(default=600, gt=0)

    @field_validator("API_KEYS")
    @classmethod
    def _strip_api_keys(cls, v: str) -> str:
        return v.strip()

    def api_keys_list(self) -> List[str]:
        return split_csv(self.API_KEYS)

    @field_validator("API_KEY_ALLOWED_IPS")
    @classmethod
    def _check_allowed_ips(cls, v: dict[str, list[str]]) -> dict[str, list[str]]:
        for networks in v.values():
            for network in networks:
                ipaddress.ip_network(network, strict=False)  # invalid entries fail at startup
        return v

    def ip_allowed(self, api_key: str, ip: str) -> bool:
        """Whether this key may be used from this client IP."""
        networks = self.API_KEY_ALLOWED_IPS.get(api_key)
        if networks is None:
            return not self.REQUIRE_IP_ALLOWLIST
        try:
            address = ipaddress.ip_address(ip)
        except ValueError:
            return False
        return any(address in ipaddress.ip_network(n, strict=False) for n in networks)

    def rate_limit_exempt_ips_list(self) -> List[str]:
        return split_csv(self.RATE_LIMIT_EXEMPT_IPS)

    @property
    def hmac_required(self) -> bool:
        if self.REQUIRE_HMAC is not None:
            return self.REQUIRE_HMAC

        return self.ENV == "prod"


settings = Settings()
