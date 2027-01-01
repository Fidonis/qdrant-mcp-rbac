# qdrant-mcp-rbac — project context

This document provides structural and architectural context for contributors and automated tooling working in this repository.

---

## What this project does

qdrant-mcp-rbac is a FastMCP server that sits in front of a Qdrant vector database and enforces **OIDC-based authentication** and **role-based access control (RBAC)**. Incoming OIDC bearer tokens are validated, the caller's roles are resolved against a runtime-managed ACL, and a scoped Qdrant JWT is derived — all before any tool call reaches Qdrant.

The ACL itself is stored as points inside a dedicated Qdrant collection (`_rbac_acl`), not in config files, so grants can be managed at runtime via MCP admin tools without restarting the server.

---

## Repository layout

```
qdrant-mcp-rbac/
├── src/                    # FastMCP server (uv project, Python 3.12+)
│   ├── main.py             # Entry point; uvicorn startup and logging config
│   ├── config.py           # Pydantic Settings; all env-var configuration
│   ├── auth/
│   │   ├── models.py       # Pydantic models: OIDCClaims, AclEntry, DocPolicy, QdrantToken
│   │   ├── oidc.py         # OIDCValidator: JWKS caching, token validation (PyJWT)
│   │   ├── acl.py          # AclResolver: holder→grant mapping with TTL cache
│   │   ├── holders.py      # Grant holders: roles, group:<path>, user:<sub>
│   │   ├── jwt_builder.py  # QdrantJWTBuilder: derive scoped Qdrant JWTs
│   │   ├── doc_filter.py   # Document-level policy filter building and merging
│   │   ├── identity.py     # Identity filter: points readable per person and group
│   │   ├── personal.py     # Personal collections: name per subject, owner field
│   │   └── data_class.py   # Collection class and route class on the kit's data class scale
│   ├── mcp_app/
│   │   ├── server.py       # FastMCP instance; Starlette app assembly
│   │   ├── tools.py        # MCP tool definitions (data tools + admin tools)
│   │   ├── documents.py    # Text embedded on the server: point ids, batches, class header
│   │   ├── overview.py     # list_my_collections: the items of a start page list
│   │   ├── operations.json # Declared operations of catalog entry qdrant.collections
│   │   ├── operations.py   # Loads them; checks every call against its input schema
│   │   ├── personal.py     # Personal tools: own documents, export and erase by subject
│   │   ├── extract.py      # Files of personal documents: types, magic bytes, size, Tika
│   │   ├── access.py       # describe_access / check_access: the caller's own rights
│   │   ├── retrieval.py    # Paged documents, page citations, hybrid and keyword search, reranking
│   │   ├── audit_ref.py    # Reversible object ids of audit rows (grants, collections)
│   │   ├── client_effects.py # Effects released per calling client (azp)
│   │   ├── middleware.py   # ASGI auth middleware: validate token, derive JWT
│   │   ├── quoting.py      # Quotations compared word for word, outline of a document
│   │   ├── fence.py        # Retrieved text fenced as data, control tokens removed
│   │   ├── result_class.py # Data class a tool result names in _meta
│   │   └── audit.py        # papaia.audit/1 rows through the kit's outbox writer
│   ├── qdrant/
│   │   ├── client.py       # Per-request JWT-scoped async client factory
│   │   ├── collections.py  # Async wrappers for Qdrant collection operations
│   │   ├── names.py        # Collection names that reach Qdrant as written
│   │   └── meta.py         # Read/write helpers for _collection_meta
│   ├── kit.lock            # Vendored papaia kit release and its SHA-256
│   ├── vendor/papaia-kit/  # Its release wheel (path source in pyproject.toml)
│   └── pyproject.toml      # uv project config; ruff, mypy, pytest settings
├── tests/                  # pytest suite (sibling to src/)
│   ├── conftest.py         # The whole app over MCP, with a fake Qdrant
│   ├── fakes/oidc.py       # In-process OIDC issuer: RSA keypair, JWKS, token minting
│   ├── fakes/embeddings.py # Bag-of-words embeddings endpoint for the documents module
│   ├── fakes/files.py      # PDF, DOCX and ODT built in memory
│   ├── test_access.py      # describe_access / check_access
│   ├── test_audit.py       # papaia.audit/1 rows: reads, refusals, grant and class changes
│   ├── test_data_class.py  # Data class per collection against the route class
│   ├── test_doc_filter.py  # Unit tests for document-level filter building
│   ├── test_facet.py       # Faceting (document inventory) tests
│   ├── test_fence.py       # Fenced results: marker per request, control tokens removed
│   ├── test_holders.py     # Grants held by groups and persons
│   ├── test_identity.py    # Identity filter: filter, marker, tools
│   ├── test_identity_qdrant.py # Identity filter against a real Qdrant (skipped without one)
│   ├── test_jwt_builder.py # Qdrant JWT minting from OIDC claims and ACL grants
│   ├── test_kit_lock.py    # kit.lock, the vendored wheel and uv.lock agree
│   ├── test_middleware.py  # Auth middleware: who is admitted, tools without grants
│   ├── test_oidc_validator.py # OIDC token validation against a fake JWKS
│   ├── test_result_class.py # Data class named in the _meta of results
│   ├── test_operations.py  # Declared operations: tools/list, input checks, the tools answer
│   ├── test_role_source.py # Role source and groups of the token, global manage grants
│   └── test_scroll.py      # Scroll-with-filter tests
├── demo/
│   ├── bootstrap/          # uv project: vectorise Markdown files into Qdrant
│   ├── client/             # uv project: OIDC-authenticated demo MCP client
│   └── data/               # Seed Markdown files (one per demo role)
├── docker/
│   ├── Dockerfile          # Multi-stage build: uv sync → slim runtime image
│   ├── docker-compose.yml  # mcp-server + qdrant services
│   └── .env.example        # All required env vars with placeholder values
└── .github/                # Workflows, issue templates, PR template
```

The repository separates the production server (`src/`), the test suite (`tests/`), and demo material (`demo/`). Each sub-project that uses uv has its own `pyproject.toml` and `.venv` — there is **no** virtual environment at the repository root.

---

## Architecture

### Request flow

```
MCP client
  │  Authorization: Bearer <oidc_token>
  ▼
OIDCAuthMiddleware  (mcp_app/middleware.py)
  │  validates signature, expiry, aud, iss (exp and aud are required)
  │  caches JWKS with configurable TTL
  ▼
QdrantJWTBuilder.build()  (auth/jwt_builder.py)
  │  admin role?  → global-manage Qdrant JWT (ACL bypassed)
  │  otherwise    → AclResolver.get_mapping()
  │                 maps roles, group:<path>, user:<sub> → collection grants
  │                 merges the caller's grants per collection
  ▼
MCP tool call  (mcp_app/tools.py)
  │  receives QdrantToken via request state
  ▼
qdrant_client(token=...)  (qdrant/client.py)
  │  per-request, JWT-scoped, closed after the call
  ▼
Qdrant
```

### System collections (auto-created, do not modify manually)

| Collection | Purpose |
|---|---|
| `_rbac_acl` | Holder (role, group, person) → collection grants; readable only with the service API key |
| `_collection_meta` | Embedding model and data class per user collection |

### Multi-role grant merging

When a user holds multiple roles, per-collection grants are merged:

- **Access level**: most-permissive wins (`rw` beats `ro`)
- **Document policies**: merged with allow-beats-deny semantics (see `auth/doc_filter.py`)
- **Identity filter**: not merged. It applies on identity collections
  (`RBAC_IDENTITY_COLLECTIONS`) and wherever one of the caller's grants carries
  the marker `identity_filter` in its `doc_policy` (`CollectionAccess.identity_required`),
  on top of the merged policy (see `auth/identity.py`)

---

## Engineering conventions

### Branches

| Prefix | Use |
|---|---|
| `feat/<short>` | New user-facing feature |
| `fix/<short>` | Bug fix |
| `docs/<short>` | Documentation only |
| `refactor/<short>` | Refactoring without behaviour change |
| `test/<short>` | Test additions or fixes |
| `ci/<short>` | CI/CD configuration |
| `chore/<short>` | Maintenance |

Never push directly to `main`; always open a pull request.

Work for an upcoming release goes through a long-lived milestone branch
`releases/<x>.<y>.<z>`: pull requests for that release target it and are
squash-merged there. At release time the branch is merged into `main` with a
merge commit, so the per-PR commits stay in `main`'s history, and the release
`v<x>.<y>.<z>` is tagged on that merge commit. Milestone branches are kept after
the release. Version numbers (`server.json`, the image tag in
`docker/docker-compose.yml`, `src/pyproject.toml` with `src/uv.lock`) and the
`CHANGELOG.md` entry are updated by hand in a pull request into the milestone
branch before the merge to `main`.

### PR titles — Conventional Commits

Format: `<type>[(<scope>)][!]: <subject>`

- Subject: lowercase, imperative mood, no trailing period
- `!` suffix marks a breaking change (triggers a major version bump)
- CI enforces this format on every PR via `amannn/action-semantic-pull-request`

Examples: `feat: add revoke_access tool`, `fix(auth): reject expired tokens`, `docs: clarify ACL schema`

### Merge strategy

All PRs are **squash-merged**. The PR title becomes the single commit message on `main`.

Development commits on feature branches may be informal (`wip`, `tmp`, etc.) — they are squashed away.

---

## Code style and local checks

Run all checks locally before pushing:

```bash
# YAML — from the repository root
yamllint .

# Python — from src/ (repeat for demo/client/ and demo/bootstrap/ if changed)
cd src
uv run ruff check .
uv run mypy .
uv run pytest -q
```

- **Python linting**: ruff with rule sets E, F, I, B, UP, N, RET, SIM, ASYNC
- **Type checking**: mypy in strict mode (`--strict`); all public functions must carry explicit type annotations, including `-> None` return types
- **Import style**: absolute imports throughout (`from auth.oidc import OIDCValidator`), not relative; ruff's I rule set enforces ordering
- **YAML**: yamllint with the project `.yamllint` config
- **Python version**: 3.12 minimum (the papaia kit requires it)

---

## Testing

Tests live in `tests/` (sibling to `src/`). Run from `src/`:

```bash
cd src
uv run pytest -q
```

| File | What it covers |
|---|---|
| `tests/test_audit_ref.py` | Object ids of audit rows: reversible encoding of holders and collections, length fallback; `grant_access`/`revoke_access` name the grant encoded, allowed or refused |
| `tests/test_access.py` | `describe_access` / `check_access`: rights per access level, global manage, no grants, unknown and system collections |
| `tests/test_audit.py` | `papaia.audit/1` rows of reads, class refusals, grant and class changes; no query or content in the outbox |
| `tests/test_data_class.py` | Collection and route class, refusal above the route class on every read tool, embedding header, collections without class, `set_collection_class` |
| `tests/test_client_effects.py` | Effects per calling client: one client effect per tool, settings and file formats, reload and fail-closed file, refusals before the input check, a reading client with an admin or `rw` person, unknown clients and strict mode, no configuration |
| `tests/test_doc_filter.py` | Document-level filter building and policy merging |
| `tests/test_facet.py` | Faceting (document inventory via Qdrant facets) |
| `tests/test_fence.py` | Fence: marker per request, control tokens and markers inside documents, fence off |
| `tests/test_holders.py` | Grant holders: prefixes, the stored `holder` marker, matching of groups and `sub`, roles that look like holders, the denylist, the tools over MCP |
| `tests/test_identity.py` | Identity filter: filter building, denied groups, guarded fields, the marker and what earlier releases make of it, the tools over MCP |
| `tests/test_internal_jwks.py` | Signing keys from an internal JWKS or discovery URL, `iss` still the public issuer |
| `tests/test_identity_qdrant.py` | Identity filter against a real Qdrant: per-caller results of every read tool, indexes, refused writes and filters, stored markers |
| `tests/test_retrieval_qdrant.py` | Against a real Qdrant: hybrid fusion with server-side BM25, keyword search and full-text index, `read_document`, `search_my_collections`, each under the identity filter (skipped without one) |
| `tests/test_jwt_builder.py` | Qdrant JWT minting: admin role, ACL grants, multi-grant merging |
| `tests/test_kit_lock.py` | The vendored papaia kit: `kit.lock`, the wheel and `uv.lock` agree |
| `tests/test_middleware.py` | Auth middleware: missing token, `/health`, a person without grants |
| `tests/test_oidc_validator.py` | OIDC validation: signature, expiry, audience, issuer, key rotation, algorithm confusion |
| `tests/test_personal.py` | Personal collections: names, pieces, no generic tool or grant opens one, listings leave them out, the owner filter on every call, export and erase by subject audited |
| `tests/test_documents_qdrant.py` | `upsert_documents` and personal collections against a real Qdrant, including `search_my_collections` finding only the caller's own personal documents (skipped without one) |
| `tests/test_extract.py` | Files for `add_personal_document`: types and magic bytes, size, base64, names, a fake Tika (request, answer codes, unreachable), text files read locally, refusals with stable codes and their audit rows, nothing stored on refusal, the transport body limit |
| `tests/test_extract_tika.py` | PDF, DOCX and ODT against a real Apache Tika server, damaged files (skipped without `TIKA_URL`) |
| `tests/test_operations.py` | Declared operations: `tools/list` against `operations.json`, annotations, unchanged parameters, `invalid_input` refusals, every tool answering |
| `tests/test_hybrid.py` | Hybrid query (rights filter on every prefetch), dense fallback, class header, keyword search, full-text index only for global manage |
| `tests/test_list_my_collections.py` | `list_my_collections`: grants to roles, groups and persons, the empty list, titles and keys, ten items and the total, collections above the route class left out; against a real Qdrant too (skipped without one) |
| `tests/test_my_collections.py` | `search_my_collections`: readable collections only, rights per collection, models, refusals, skips, rank fusion, the caller's own personal collection (owner filter, `personal` marker, skipped above the route class) |
| `tests/test_quoting.py` | `check_quotes` and `outline_document`: what counts as the same words, elisions, chunk borders and gaps, the limited work of one call, rights and classes, no text in the answer |
| `tests/test_result_class.py` | `_meta["papaia/data_class"]`: every read and personal tool with and without a stored class, off-scale values, the highest class over several collections, the fixed class of the collection descriptions, of the answers about one's own rights and of the answers to a change, every other tool on a list with its reason |
| `tests/test_read_document.py` | `read_document`: order, paging, refusal, rights in every filter; page citations on hits |
| `tests/test_rerank.py` | Reranking: order, N candidates to K, class header per request, fallback on errors and bad answers, off by default |
| `tests/test_role_source.py` | `OIDC_ROLE_SOURCE`, `OIDC_ROLE_CLIENTS`, the groups claim, `m` grants only for `*` |
| `tests/test_scroll.py` | Point scrolling with payload filters |
| `tests/test_upsert_documents.py` | `upsert_documents`: embedding with the collection's model and class header, batches, refusals before anything is embedded |

`tests/conftest.py` drives the whole app over MCP (JSON-RPC over HTTP) with the
OIDC validation, the ACL mapping and Qdrant replaced by fixed answers.

Integration tests that hit Qdrant require `QDRANT_URL` to point at a running
instance and `QDRANT_JWT_SECRET` to equal its `service.api_key`; without both
they are skipped (CI has no Qdrant). Run them before changing the identity
filter:

```bash
docker run -d --name qdrant-it -p 127.0.0.1:6333:6333 \
  -e QDRANT__SERVICE__API_KEY=<secret> -e QDRANT__SERVICE__JWT_RBAC=true \
  qdrant/qdrant:v1.18.1
cd src
QDRANT_URL=http://127.0.0.1:6333 QDRANT_JWT_SECRET=<secret> uv run pytest -q
```

The extraction test needs an Apache Tika server at `TIKA_URL`; run it before
changing `mcp_app/extract.py`:

```bash
docker run -d --name tika-it -p 127.0.0.1:9998:9998 apache/tika:3.2.3.0
cd src
TIKA_URL=http://127.0.0.1:9998 uv run pytest -q ../tests/test_extract_tika.py
```

---

## Key implementation patterns

### Per-request Qdrant client

Never instantiate `QdrantClient` directly in tools. Use the async context manager from `qdrant/client.py`:

```python
async with qdrant_client(token=state.qdrant_token) as client:
    result = await client.search(...)
```

Each request gets a fresh, JWT-scoped client that is closed at the end of the tool call.

### Declared operations

Every tool is an operation of the catalog entry `qdrant.collections`, which the
papaia core declares for its profile `rag` in `src/ai/rag/exposes.yaml`
(schema `exposes.v1`). `src/mcp_app/operations.json` is generated from that
entry: its `id` as `entry`, its `audience`, and per operation `name`, `version`,
`effect`, `retry`, `input_schema` and `output_schema`, unchanged and in the
declared order, written as JSON with two-space indent and a final newline.
`client_effects` is this server's own: the effect each tool needs from the
calling client (`r`, `w`, `d` or `manage`), kept when the file is regenerated.
Regenerate it from `src/` with the papaia checkout next to this repository:

```bash
cd src
uv run --frozen python - ../../papaia/src/ai/rag/exposes.yaml <<'PY'
import json, sys, yaml
exposes = yaml.safe_load(open(sys.argv[1], encoding="utf-8"))["exposes"]
entry = next(e for e in exposes if e["id"] == "qdrant.collections")
keys = ("name", "version", "effect", "retry", "input_schema", "output_schema")
old = json.load(open("mcp_app/operations.json", encoding="utf-8"))
data = {"entry": entry["id"], "audience": entry["audience"],
        "client_effects": old["client_effects"],
        "operations": [{k: op[k] for k in keys} for op in entry["operations"]]}
with open("mcp_app/operations.json", "w", encoding="utf-8", newline="\n") as f:
    f.write(json.dumps(data, indent=2, ensure_ascii=False) + "\n")
PY
```

`tools/list` reports exactly these schemas and every call is checked against its
input schema before the tool runs (`mcp_app/operations.py`). A new tool is first
declared there; then add its function to `register_tools()` in
`mcp_app/tools.py` and to its `tools` list, where `declared_tool()` registers it
under its declared name. Its parameters must accept everything the declared
schema accepts. Give it a client effect in `client_effects` (`r` for reads, `w`
for writes, `d` for deletes, `manage` for admin tools): the server refuses to
start while a declared operation has none, so no tool is callable by every
client.

### ACL cache invalidation

`AclResolver` caches the role → grant mapping with a TTL (`ACL_CACHE_TTL_SECONDS`). Any write to `_rbac_acl` (grant, revoke) must call `AclResolver.invalidate()` immediately after to force a fresh load on the next request. This is already done in the built-in admin tools; follow the same pattern if adding new admin operations.

### Grant holders

The `role` field of a grant names its holder: a plain role name, `group:<path>`
or `user:<sub>` (`auth/holders.py`). The holder travels in the declared `role`
argument, so the input schemas stay unchanged. Groups are matched after the
identity filter's normalisation (`IdentityFilter.groups_of`: duplicates dropped,
denylist applied, exact comparison), persons by `sub`. Token roles carrying a
holder prefix are dropped before the lookup, so a client role named
`user:<sub>` never passes for that person. `grant_access` marks a group or
person grant with `holder` in its `doc_policy` (like the identity marker), and
`AclEntry` requires the marker to fit the prefix. `AclEntry` of releases up to
0.5.x ignores unknown top-level fields, so the marker must stay inside
`DocPolicy` (`extra="forbid"` in every release), where it makes them skip the
grant. Role grants must keep their exact stored shape (no `holder` key).

### UUID5 point IDs in `_rbac_acl`

Points use `uuid5(NAMESPACE_DNS, f"{role}::{collection}")` as their ID. This makes every grant upsert idempotent: applying the same (role, collection) pair twice updates the existing point rather than creating a duplicate.

### Document-level policies

A grant may carry a `doc_policy` (`auth/models.py`) that injects a Qdrant payload filter into every retrieval for that grant. Filter construction and multi-grant merging happen in `auth/doc_filter.py`. Read the existing tests in `tests/test_doc_filter.py` before modifying the merging logic.

---

## Configuration reference

All settings are loaded via Pydantic Settings in `config.py`. See `docker/.env.example` for the full list with descriptions. The essential variables:

| Variable | Purpose |
|---|---|
| `QDRANT_URL` | URL of the Qdrant instance |
| `QDRANT_JWT_SECRET` | Secret used to sign scoped Qdrant JWTs and the server's own service token; must equal Qdrant's `service.api_key`; use at least 32 bytes |
| `QDRANT_JWT_TTL` | Lifetime of derived Qdrant JWTs in seconds (default: 3600) |
| `OIDC_ISSUER_URL` | OIDC issuer URL; discovery at `{issuer}/.well-known/openid-configuration` |
| `OIDC_AUDIENCE` | Expected `aud` claim value in incoming tokens |
| `OIDC_JWKS_CACHE_TTL` | How long the discovery document and JWKS are cached, in seconds (default: 3600) |
| `OIDC_JWKS_URL` / `OIDC_DISCOVERY_URL` | Internal addresses of the signing keys or the discovery document; `iss` is still checked against `OIDC_ISSUER_URL` (default: none) |
| `SEARCH_HYBRID` / `SEARCH_TEXT_FIELD` | Hybrid search in collections with the sparse vector `text-sparse` (default on) and the payload field of the chunk text (default `text`) |
| `RERANK_MODEL` / `RERANK_API_URL` / `RERANK_API_KEY` / `RERANK_CANDIDATES` / `RERANK_TIMEOUT` | Optional reranking of the text searches through a `/rerank` route (off without a model) |
| `RBAC_ADMIN_ROLE` | Role that bypasses ACL entirely (default: `qdrant-admin`) |
| `RBAC_ACL_COLLECTION` | Collection holding the role → grant mapping (default: `_rbac_acl`) |
| `RBAC_ACL_CACHE_TTL` | How long the role → grant mapping is cached, in seconds (default: 60) |
| `RBAC_SERVICE_TOKEN_TTL` | Lifetime of the server's own service token, in seconds (default: 300) |
| `OIDC_ROLE_SOURCE` | Roles from `both` (default), `realm` or `client` |
| `OIDC_ROLE_CLIENTS` | Comma-separated clients whose client roles count (default: all) |
| `OIDC_GROUPS_CLAIM` | Claim listing the caller's groups (default: `groups`) |
| `RBAC_IDENTITY_COLLECTIONS` | Collections filtered by identity, names or glob patterns (default: none) |
| `RBAC_IDENTITY_USER_FIELD` / `RBAC_IDENTITY_USER_CLAIM` | Payload field listing the persons and the claim it is matched against (default: `acl_users`, `preferred_username`) |
| `RBAC_IDENTITY_GROUP_FIELD` | Payload field listing the groups (default: `acl_groups`) |
| `RBAC_IDENTITY_GROUP_DENYLIST` | Glob patterns of groups that never count |
| `RBAC_CLIENT_EFFECTS_FILE` | JSON file with the effects per calling client (`azp`), rendered by the platform from its pairings; re-read when replaced |
| `RBAC_CLIENT_EFFECTS` | Clients configured with the server, `client=letters` (e.g. `librechat=rwd,admin-ui=rwdm`); wins over the file |
| `RBAC_UNKNOWN_CLIENT_EFFECTS` | Letters for a client named nowhere and a token without `azp` (default: `r`) |
| `RBAC_CLIENT_EFFECTS_STRICT` | `true`: a client named nowhere gets no effect |
| `PERSONAL_EMBEDDING_MODEL` | Embedding model of new personal collections (empty: none is created) |
| `PERSONAL_DATA_CLASS` | Data class of new personal collections (default: `personal`) |
| `RBAC_EXTRACT_URL` / `RBAC_EXTRACT_MAX_BYTES` / `RBAC_EXTRACT_TIMEOUT` | Extraction service (Apache Tika server) for files of personal documents (empty: no file is taken), largest file (default 10 MiB, at most 50 MiB) and timeout (default 60 s) |
| `RBAC_DEFAULT_ROUTE_CLASS` / `RBAC_MAX_ROUTE_CLASS` | Route class without `X-Papaia-Route-Class`, and the highest a request may claim (default `internal`, `professional_secret`) |
| `RBAC_FENCE_RESULTS` / `RBAC_FENCE_FIELDS` | Fence retrieved text (default on) and the text fields it wraps |
| `AUDIT_OUTBOX_PATH` / `AUDIT_SOURCE` / `AUDIT_TLS_DIR` / `AUDIT_INGEST_URL` | `papaia.audit/1` outbox (none: no rows), source name (`mcp-qdrant`), certificate folder and ingest of `papaia-audit` |

---

## Security boundaries

- **Never log** token values, derived Qdrant JWTs, or `QDRANT_JWT_SECRET`.
- **Keep `_rbac_acl` server-side only.** The Qdrant service API key must never be exposed to MCP clients; only the derived, scoped JWTs reach callers.
- **JWKS cache TTL** (`OIDC_JWKS_CACHE_TTL`) should be short enough to pick up provider key rotation within an acceptable window. An unknown `kid` triggers one immediate JWKS refresh, so a newly added key is picked up without waiting for the TTL; a key that the provider removes stays accepted until the cache expires, so lower the TTL if revoked keys must stop working sooner.
- **Signing algorithm comes from the JWK, never from the token header.** Only RS/ES 256/384/512 are accepted; `exp`, `aud` and `iss` are required. Keep these controls in `auth/oidc.py` when changing the validator.
- **Identity filter is fail-closed.** On an identity collection, no user value
  and no group means no result, a point without rights fields is visible to
  nobody, and a grant marked `identity_filter` keeps the filter even when the
  configuration no longer lists its collection. The marker is what makes
  releases without the filter skip such a grant; `DocPolicy` must therefore stay
  `extra="forbid"`, and a stored `doc_policy` without the marker must keep the
  exact shape earlier releases and other writers of the ACL collection use (no
  `identity_filter` key).
- **Client effects are fail-closed.** The client check runs in
  `DeclaredTool.run()` before the input check and before any shortcut for
  global manage. A missing or invalid client effects file releases nothing and
  is never replaced by an earlier copy; `manage` never implies `r`, `w` or `d`.
- **Personal collections are closed to everyone but their owner.**
  `_require_access` refuses a personal collection name before the global manage
  shortcut, `grant_access` refuses one, and `qdrant.collections.list_collection_names`
  leaves them out, so no tool that takes a collection name or lists collections
  reaches one. The personal tools use the service token and must keep the
  `owner_sub` filter on every query, scroll, count and delete; only
  `export_personal_data` and `erase_personal_data` (global manage, audited)
  take another subject.
- **Files of personal documents stay in memory.** `mcp_app/extract.py` checks
  type, magic bytes and size before anything is sent to the extraction
  service, never writes the file to disk and never puts its name or content
  into a log line, an error message or an audit row. Keep the size ceiling of
  `RBAC_EXTRACT_MAX_BYTES`, the `maxLength` of `content_base64` in
  `operations.json` and `request_body_limit()` in `mcp_app/server.py` in step.
- **Data classes fail closed.** A collection's class comes from its
  `_collection_meta` entry (missing: `internal`, unknown value: the highest
  class); a route class off the scale counts as `public`. Every tool returning
  stored content checks the class after the grant and before Qdrant or the
  embedding endpoint is called, global manage included. A metadata read that
  fails for any reason other than a missing collection or entry refuses the call.
- **A content result names only a stored class.** `_meta["papaia/data_class"]`
  (`mcp_app/result_class.py`) says how sensitive the content of a result is.
  It is set from the class stored with every collection the content comes from,
  never from the `internal` or `PERSONAL_DATA_CLASS` a collection without one is
  checked as. A read of one collection goes through `_audited_read`, which takes
  the stored class from `_guard_class`. Three kinds of results name the
  fixed `DESCRIPTION_CLASS` instead: those that only describe collections
  (`list_collections`, `list_my_collections`, `get_collection_info`), those
  that answer about the caller's own rights (`describe_access`, `check_access`) and those that only
  confirm a change with status, ids, counts, classes or the caller's own grant
  (`upsert_points`, `delete_points`, `upsert_documents`, `grant_access`,
  `revoke_access`, `set_collection_class`, `refresh_acl`). Never give it to a
  result that returns stored content. The answers to a change of personal
  documents (`add_personal_document`, `delete_personal_document`,
  `erase_personal_data`) name the class the collection is checked as,
  `PERSONAL_DATA_CLASS` included. A tool that names no class stands with its
  reason in `UNNAMED` of `tests/test_result_class.py`.
- **Audit rows carry identifiers only.** Never put a query, filter, vector,
  payload or token into a `papaia.audit/1` row; recording never fails the call.
- **The papaia kit is vendored.** `src/kit.lock` names the wheel under
  `src/vendor/papaia-kit/` and its SHA-256; `tests/test_kit_lock.py` holds it to
  `uv.lock`. Change the version only together with all three.
- **Copyleft dependencies are not accepted.** The CI license-check workflow rejects runtime dependencies under GPL, LGPL, AGPL, EUPL, and similar licences; a package offering several licences passes when one of them is permissive. See `CONTRIBUTING.md` for the full list.
