"""Application settings loaded from environment / .env file."""
from __future__ import annotations

from functools import lru_cache
from pathlib import Path
from typing import Literal

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from auth.data_class import class_ids, is_class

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
    # Internal addresses for the signing keys, used instead of the public
    # issuer URL when the server has no route to it. `iss` is still checked
    # against OIDC_ISSUER_URL. OIDC_JWKS_URL wins over OIDC_DISCOVERY_URL.
    oidc_jwks_url: str = ""
    oidc_discovery_url: str = ""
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

    # Search (mcp_app/retrieval.py). Collections with the sparse vector
    # `text-sparse` are searched hybrid (dense and BM25 fused) unless this is
    # off. The text field is what the keyword search matches.
    search_hybrid: bool = True
    search_text_field: str = Field(default="text", pattern=IDENTITY_FIELD_PATTERN)
    # Optional reranking of the text searches through a `/rerank` route (the
    # gateway's). Off while RERANK_MODEL is empty. URL and key default to the
    # embedding endpoint's. N candidates are fetched, the best `limit` returned.
    rerank_model: str = ""
    rerank_api_url: str = ""
    rerank_api_key: str = ""
    rerank_candidates: int = Field(default=50, ge=1, le=1000)
    rerank_timeout: float = Field(default=10.0, gt=0)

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
    # Personal collections (auth/personal.py). The embedding model a person's
    # collection is created with; empty: no personal collection is created
    # (the other personal tools still answer). An existing collection keeps
    # the model recorded in its metadata entry.
    personal_embedding_model: str = ""
    # Data class recorded for a new personal collection.
    personal_data_class: str = "personal"
    # Characters per piece of a personal document, and the overlap of pieces.
    personal_chunk_size: int = Field(default=2000, ge=200, le=20000)
    personal_chunk_overlap: int = Field(default=200, ge=0, le=10000)
    # Data classes (auth/data_class.py). The route class of a request is the
    # header X-Papaia-Route-Class; without it this default applies. Whatever a
    # caller claims is capped at RBAC_MAX_ROUTE_CLASS. A collection whose class
    # is above the route class serves no content to the request.
    rbac_default_route_class: str = "internal"
    rbac_max_route_class: str = "professional_secret"

    # Fence (mcp_app/fence.py): wrap retrieved text in a per-request marker
    # and strip chat template control tokens from it. On by default.
    rbac_fence_results: bool = True
    # Comma-separated payload fields that hold document text and are wrapped.
    rbac_fence_fields: str = "text,content,page_content"

    # papaia.audit/1 rows (mcp_app/audit.py). Without an outbox path no row
    # is written. The source name is the common name of the certificate
    # papaia-audit knows this server by.
    audit_outbox_path: str | None = None
    audit_source: str = Field(default="mcp-qdrant", pattern=r"^[a-z][a-z0-9-]{0,62}$")
    audit_ingest_url: str = "https://papaia-audit:8443/v1/ingest"
    # Folder holding client.crt, client.key and ca.crt of the source.
    audit_tls_dir: str | None = None

    @field_validator("rbac_default_route_class", "rbac_max_route_class", "personal_data_class")
    @classmethod
    def _known_class(cls, value: str) -> str:
        if not is_class(value):
            raise ValueError(f"must be one of {', '.join(class_ids())}")
        return value

    @field_validator("audit_outbox_path", "audit_tls_dir", mode="before")
    @classmethod
    def _empty_is_none(cls, value: object) -> object:
        return None if isinstance(value, str) and not value.strip() else value

    # Files for personal documents (mcp_app/extract.py). Base URL of the
    # platform's extraction service, an Apache Tika server (`PUT /tika`);
    # empty: `add_personal_document` takes no file, text keeps working.
    rbac_extract_url: str = ""
    # Largest file taken, in bytes (decoded). The ceiling keeps the request
    # within the transport limit derived from it (mcp_app/server.py) and the
    # declared schema (`content_base64` at most 69905068 characters).
    rbac_extract_max_bytes: int = Field(default=10 * 1024 * 1024, ge=1024, le=50 * 1024 * 1024)
    # Seconds the extraction service may take for one file.
    rbac_extract_timeout: float = Field(default=60.0, gt=0, le=600)


def split_list(value: str) -> list[str]:
    """Split a comma-separated setting into its non-empty, stripped items."""
    return [item.strip() for item in value.split(",") if item.strip()]


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Return the cached singleton settings instance."""
    return Settings()  # type: ignore[call-arg]
