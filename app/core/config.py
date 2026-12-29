"""Application settings (environment-driven; no secrets in source)."""

from __future__ import annotations

from functools import lru_cache

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Runtime settings. Dev defaults are local-only; deploy overrides via env/secrets."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False,
    )

    env: str = "dev"
    app_name: str = "inventory-platform"
    api_prefix: str = "/api/v1"
    log_level: str = "INFO"

    database_url: str = "postgresql+asyncpg://inventory:inventory@localhost:5432/inventory"
    redis_url: str = "redis://localhost:6379/0"

    jwt_secret: str = "dev-only-change-me-32-bytes-minimum!!"
    jwt_issuer: str = "inventory-platform"
    jwt_audience: str = "inventory-platform-api"
    access_token_ttl_seconds: int = 900
    refresh_token_ttl_seconds: int = 1209600

    dex_issuer: str = "http://localhost:5556/dex"
    dex_client_id: str = "inventory-platform"
    dex_client_secret: str = "dev-only-change-me"

    s3_endpoint: str = "http://localhost:9000"
    s3_access_key: str = "minio"
    s3_secret_key: str = "minio123"
    s3_bucket: str = "inventory"

    # First-party account creation control. The bootstrap token is the only credential that can
    # create tenants/accounts directly through /api/v1/bootstrap/*; empty disables bootstrap.
    super_admin_token: str = ""
    # Optional API key that gates the runtime OpenAPI document. If unset in production the document
    # is unavailable (fail closed); in dev/test it remains available for tooling and tests.
    openapi_api_key: str = ""
    # When true (recommended for production), the regular tenant-admin account/invitation and
    # tenant-provisioning routes also require the super-admin token, so no tenant admin can create
    # accounts without the operator token.
    account_creation_super_admin_only: bool = False
    # SSO JIT account creation is disabled in hardened deployments; existing connections cannot
    # auto-provision accounts when this is false. Production env sets it false.
    sso_jit_provisioning_enabled: bool = True
    # Phase 0 operator posting freeze (kill switches): comma-separated scope names, e.g.
    # "imports.post,wms.post". Empty (default) = no freeze. Parsed/validated in
    # app/core/posting_freeze.py; see inventory-data-model/phase0/KILL-SWITCHES.md.
    posting_freeze: str = ""

    def public_dict(self) -> dict[str, str]:
        """Non-secret settings suitable for diagnostics."""
        return {
            "env": self.env,
            "app_name": self.app_name,
            "api_prefix": self.api_prefix,
            "database_url": _redact_url(self.database_url),
            "redis_url": _redact_url(self.redis_url),
            "dex_issuer": self.dex_issuer,
            "s3_endpoint": self.s3_endpoint,
        }


def _redact_url(url: str) -> str:
    """Hide credentials embedded in a URL."""
    if "://" not in url:
        return url
    scheme, rest = url.split("://", 1)
    if "@" in rest:
        credentials, host = rest.split("@", 1)
        user = credentials.split(":", 1)[0]
        return f"{scheme}://{user}:***@{host}"
    return url


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()
