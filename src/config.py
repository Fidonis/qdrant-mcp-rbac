"""Application settings loaded from environment / .env file."""
from __future__ import annotations

from functools import lru_cache
from pathlib import Path
from typing import Literal

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict

_SRC_DIR = Path(__file__).resolve().parent

# The identity filter works on top-level payload fields, never on a path.
IDENTITY_FIELD_PATTERN = r"^[A-Za-z0-9_-]+$"
# Effects of a calling client written as letters: read, write, delete, manage
# and check (check is accepted from pairings but releases no tool).
CLIENT_EFFECT_LETTERS = r"^[rwdmx]*$"


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=str(_SRC_DIR / ".env"),
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore",
    )

    # OIDC / Keycloak
    oidc_issuer_url: str = Field(min_length=1)
    oidc_audience: str = Field(min_length=1)
    oidc_jwks_cache_ttl: int = Field(default=3600, ge=0)
    # Where roles are read from in the token: realm roles (`realm_access`),
    # client roles (`resource_access`) or both. `both` keeps the behaviour of
    # earlier releases; `realm` stops a client role of another application
    # from matching a grant made for a realm role of the same name.
    oidc_role_source: Literal["both", "realm", "client"] = "both"
    # Comma-separated client ids whose client roles count. Empty: every client
    # in the token.
    oidc_role_clients: str = ""
    # Claim listing the caller's groups (identity filter, see below).
    oidc_groups_claim: str = Field(default="groups", min_length=1)

    # Qdrant
    qdrant_url: str = Field(min_length=1)
    qdrant_jwt_secret: str = Field(min_length=1)
    qdrant_jwt_ttl: int = Field(default=3600, ge=60)

    # MCP server
    mcp_host: str = "0.0.0.0"
    mcp_port: int = 8000
    mcp_path: str = "/mcp"

    # Logging
    log_level: str = "INFO"

    # Embeddings — OpenAI-compatible endpoint used to vectorize text queries.
    # The model itself is not configured globally; it's looked up per collection
    # in the ``embedding_meta_collection`` system collection, which bootstrap
    # populates at ingestion time.
    embedding_api_url: str = "http://localhost:11434/v1"
    embedding_api_key: str = ""
    embedding_meta_collection: str = "_collection_meta"

    # RBAC
    # Break-glass admin role that bypasses the ACL lookup. Members of this OIDC
    # role always receive a global-manage Qdrant JWT and can therefore bootstrap
    # / repair the ACL collection.
    rbac_admin_role: str = "qdrant-admin"
    # Name of the Qdrant collection holding role-grants. Auto-created on first
    # access by the AclResolver using a self-minted service token.
    rbac_acl_collection: str = "_rbac_acl"
    # TTL for the in-memory ACL cache in seconds. Admin mutations call
    # ``invalidate()`` on the cache directly so this only affects out-of-band
    # changes (e.g. someone editing the ACL collection via Qdrant directly).
    # A TTL of 0 would degenerate to a Qdrant scroll on every authenticated
    # request, so the minimum is 1 second.
    rbac_acl_cache_ttl: int = Field(default=60, ge=1)
    # TTL for service tokens minted by the server itself for ACL reads.
    # Must comfortably outlast a full ACL scroll under load, otherwise the
    # token can expire mid-load and the in-flight scroll will fail with 401.
    rbac_service_token_ttl: int = Field(default=300, ge=10)

    # Identity filter (auth/identity.py). Comma-separated collection names or
    # glob patterns whose points are visible only to the persons and groups
    # they list. Empty: no collection is filtered by identity, unless one of
    # its grants carries the identity marker.
    rbac_identity_collections: str = ""
    # Payload field listing the persons that may read a point, and the token
    # claim it is matched against. `email` counts only when the token says
    # `email_verified`.
    rbac_identity_user_field: str = Field(default="acl_users", pattern=IDENTITY_FIELD_PATTERN)
    rbac_identity_user_claim: Literal["preferred_username", "sub", "email"] = (
        "preferred_username"
    )
    # Payload field listing the groups that may read a point; matched against
    # the claim OIDC_GROUPS_CLAIM.
    rbac_identity_group_field: str = Field(default="acl_groups", pattern=IDENTITY_FIELD_PATTERN)
    # Comma-separated glob patterns of groups that never count, for example
    # technical groups of service accounts.
    rbac_identity_group_denylist: str = ""

    # Client effects (mcp_app/client_effects.py). A token carries the rights
    # of a person, but the calling client (claim `azp`) may only use the
    # effects released for it: r (read), w (write), d (delete), m (manage).
    # JSON file mapping each client to its effects, rendered by the platform
    # from the confirmed pairings and re-read when it changes. Empty: no file.
    rbac_client_effects_file: str = ""
    # Clients configured here, for example the chat or an admin console:
    # comma-separated `client=letters`, e.g. `librechat=rwd,admin-ui=rwdm`.
    # An entry here replaces the file's entry for the same client.
    rbac_client_effects: str = ""
    # Effects of a client named neither here nor in the file, and of a token
    # without `azp`.
    rbac_unknown_client_effects: str = Field(default="r", pattern=CLIENT_EFFECT_LETTERS)
    # true: a client named neither here nor in the file gets no effect at all.
    rbac_client_effects_strict: bool = False


def split_list(value: str) -> list[str]:
    """Split a comma-separated setting into its non-empty, stripped items."""
    return [item.strip() for item in value.split(",") if item.strip()]


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Return the cached singleton settings instance."""
    return Settings()  # type: ignore[call-arg]
