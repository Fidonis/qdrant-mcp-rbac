# qdrant-mcp-rbac

[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)
Maintained by **Fidonis** · See [TRADEMARK.md](TRADEMARK.md) for the trademark notice.

![Same MCP tool call, two identities, two different result sets — server-side enforcement.](.github/assets/demo.gif)

A FastMCP server that exposes a Qdrant vector database over **streamable HTTP** with
**OIDC-based authentication** (Keycloak-compatible) and **role-based access control**
mapped onto Qdrant's native JWT access rules.

Role grants are **stored as data inside a dedicated Qdrant collection**, not in
configuration files — admins manage them at runtime via MCP tools.

```
┌──────────┐   OIDC Bearer   ┌─────────────────┐   Qdrant JWT    ┌──────────┐
│ MCP host │ ──────────────▶ │ qdrant-mcp-rbac │ ──────────────▶ │  Qdrant  │
│ (client) │                 │   (FastMCP)     │                 │          │
└──────────┘                 └─────────────────┘                 │  ┌─────┐ │
                                     │                           │  │_rbac│ │
                                     ▼                           │  │_acl │ │
                                 Keycloak                        │  └─────┘ │
                                 (JWKS, OIDC discovery)          └──────────┘
```

## Quick start (Docker)

```bash
docker run --rm -p 8000:8000 \
  -e OIDC_ISSUER_URL=https://kc.example.com/realms/myrealm \
  -e OIDC_AUDIENCE=mcp-server \
  -e QDRANT_URL=http://qdrant:6333 \
  -e QDRANT_JWT_SECRET=<same secret as Qdrant's api-key> \
  ghcr.io/fidonis/qdrant-mcp-rbac:latest
```

`/mcp` is the streamable-HTTP endpoint, `/health` is unauthenticated.
See the full [`docker/.env.example`](docker/.env.example) for every variable.

## How it works

1. The MCP client sends a request with an OIDC access token (`Authorization: Bearer …`).
2. The `OIDCAuthMiddleware` validates the token against the OIDC provider's JWKS
   (signature, expiry, audience, issuer; see [Token validation](#token-validation)).
3. The `JWTBuilder` derives a Qdrant JWT for the user:
   - If the user is in the **break-glass admin role** (`RBAC_ADMIN_ROLE`),
     a **global-manage** token is minted directly.
   - Otherwise, the `AclResolver` returns the cached `role -> [grants]`
     mapping built from the **ACL collection** (`RBAC_ACL_COLLECTION`,
     default `_rbac_acl`).
4. The Qdrant JWT is attached to the request scope.
5. Each MCP tool first checks that the calling client (claim `azp`) is released
   for the tool's effect (see [Effects per calling client](#effects-per-calling-client)),
   then the user's effective access for the targeted collection, and forwards
   the request to Qdrant using the derived JWT.

A user whose roles carry no grant is authenticated all the same: the derived
JWT holds no access rule, `list_collections` returns an empty list and every
other tool answers `forbidden`.

### Token validation

Tokens are validated with [PyJWT](https://pyjwt.readthedocs.io/) against the keys
published by the issuer (`{OIDC_ISSUER_URL}/.well-known/openid-configuration`,
then its `jwks_uri`):

- **Signature algorithm** comes from the signing key (its `alg`, or `RS256` /
  `ES256` for an RSA / EC key without one), never from the token header. Only
  `RS256`, `RS384`, `RS512`, `ES256`, `ES384` and `ES512` are accepted; symmetric
  (`HS*`) and `none` tokens are rejected.
- **Required claims**: `exp`, `aud` (must contain `OIDC_AUDIENCE`), `iss` (must
  equal the issuer in the discovery document) and a non-empty `sub`. A token
  without `exp` or `aud` is rejected. `nbf` is enforced when present.
- **`iat` is not checked**, so clock skew between this host and the identity
  provider does not reject freshly issued tokens.
- **Key rotation**: keys are cached for `OIDC_JWKS_CACHE_TTL` seconds. A token
  with an unknown `kid` triggers exactly one JWKS refresh before it is rejected.
- Roles are read from `realm_access.roles` and from every `resource_access.<client>.roles`
  by default. `OIDC_ROLE_SOURCE=realm` reads only the realm roles, `client` only the
  client roles; `OIDC_ROLE_CLIENTS` limits the client roles to the named clients.
  With the default, a client role of another application (for example `admin`)
  matches a grant made for a realm role of the same name, so `realm` is the safer
  choice where grants are made for realm roles.
- Groups are read from the claim `OIDC_GROUPS_CLAIM` (default `groups`) for the
  [identity filter](#identity-filter-per-person-and-group). A missing or malformed
  claim means no groups; it never rejects the token.

### ACL collection schema

Each grant is one point in `_rbac_acl`. The point id is a deterministic
`uuid5(role, collection)`, so re-granting is idempotent. Payload:

```json
{ "role": "data-scientist", "collection": "embeddings_v2", "access": "rw" }
```

`access` is one of:

- `r` – read-only
- `rw` – read & write
- `m` – manage (global; stored for `collection` `"*"`)

`grant_access` refuses `m` for any other collection, since such a grant would read
like manage on one collection but grants manage on all of them. A grant of that
kind stored by an earlier release keeps working and is logged when the ACL loads.

A point whose payload has a field the server does not know is skipped, so a grant
written by a later release is not applied half-understood.

The collection is auto-created on first read by the server using a self-minted
service token.

### Document-level access control (`doc_policy`)

Collection-level access decides whether a role can read a collection at all.
A grant may additionally carry an optional `doc_policy` that restricts which
**individual documents (points)** inside that collection the role can see. The
server translates the policy into a Qdrant payload filter and injects it as a
`must` clause on every read — `search_collection`,
`search_collection_by_text`, `scroll_collection`, and `list_documents`
(faceting only over documents the role may see). Caller-supplied `query_filter`
values are preserved; the doc filter is added alongside, so both apply together.

Grants without `doc_policy` behave exactly as before — every document in the
collection is visible.

#### Schema

```jsonc
{
  "default": "allow" | "deny",
  "conditions": [
    { "field": "<payload field>", "mode": "allow" | "deny", "values": ["<v>", "…"] }
  ]
}
```

- `default: "allow"` — every document is visible by default; `deny`
  conditions hide matching ones.
- `default: "deny"` — no documents are visible by default; `allow`
  conditions expose matching ones.
- `values: ["*"]` — wildcard meaning "all documents". On an `allow`
  condition (default-deny) it cancels the filter, exposing the whole
  collection; on a `deny` condition (default-allow) it returns an empty
  result set.
- `default: "deny"` with no `allow` conditions → empty result set.

Multiple conditions of the same mode are unioned (a document is hidden by
**any** deny condition; a document is exposed by **any** allow condition).

#### Multi-role merge

When a user holds several grants on the same collection (via different
roles), the server merges their policies using the most-permissive rule:

- If any matching grant has no `doc_policy`, the user is unrestricted on
  that collection.
- If any matching grant has `default: "allow"`, the merged policy is
  `default: "allow"` with the union of those grants' deny conditions
  (default-deny grants are ignored).
- Otherwise all grants are `default: "deny"` and their allow conditions
  are unioned.

The [identity filter](#identity-filter-per-person-and-group) is not part of
this merge: it applies on top of the merged policy, and no grant can lift it.

#### Recommended payload field: `acl_tags`

A new optional `acl_tags: list[str]` field is reserved for documents that
need access control. It is never required — documents without `acl_tags`
remain fully functional:

- In default-allow grants, an untagged document is never matched by a
  `deny` condition on `acl_tags` → always visible.
- In default-deny grants, an untagged document never satisfies an
  `allow` condition on `acl_tags` → implicitly hidden.

The bootstrap script `demo/bootstrap/vectorize.py` reads an optional
`demo/data/acl_tags.yml` sidecar mapping each Markdown source (POSIX path
relative to the data directory) to a list of tags applied to every chunk
ingested from that file.

#### Examples

Default-allow, deny confidential documents:

```jsonc
{
  "role": "finance-analyst",
  "collection": "finance",
  "access": "r",
  "doc_policy": {
    "default": "allow",
    "conditions": [
      { "field": "acl_tags", "mode": "deny", "values": ["confidential", "board-only"] }
    ]
  }
}
```

Default-deny, allow only public documents:

```jsonc
{
  "role": "guest",
  "collection": "finance",
  "access": "r",
  "doc_policy": {
    "default": "deny",
    "conditions": [
      { "field": "acl_tags", "mode": "allow", "values": ["public"] }
    ]
  }
}
```

Filtering on the `source` field (no `acl_tags` required):

```jsonc
{
  "role": "junior-analyst",
  "collection": "finance",
  "access": "r",
  "doc_policy": {
    "default": "deny",
    "conditions": [
      { "field": "source", "mode": "allow", "values": ["annual-report.md", "q4-summary.md"] }
    ]
  }
}
```

`grant_access` accepts the same shape:

```jsonc
{
  "tool": "grant_access",
  "args": {
    "role": "guest",
    "collection": "finance",
    "access": "r",
    "doc_policy": {
      "default": "deny",
      "conditions": [
        { "field": "acl_tags", "mode": "allow", "values": ["public"] }
      ]
    }
  }
}
```

### Identity filter (per person and group)

A `doc_policy` is the same for everybody holding the role. Sources such as a file
share grant rights per document and per person instead. For them, the server can
filter by the caller's identity: every point lists the persons and the groups that
may read it, and a caller sees exactly the points that list them.

```jsonc
// payload of a point in an identity collection
{
  "source": "offer-2026.pdf",
  "acl_users": ["alice"],                  // RBAC_IDENTITY_USER_FIELD
  "acl_groups": ["/sales", "/management"]  // RBAC_IDENTITY_GROUP_FIELD
}
```

`RBAC_IDENTITY_COLLECTIONS` names the identity collections, as a comma-separated
list of names or glob patterns (`nextcloud-*`). On these collections, every read
by a caller without global manage (`search_collection`,
`search_collection_by_text`, `scroll_collection`, `list_documents`) only returns
points where

- `acl_users` contains the caller's `preferred_username`
  (`RBAC_IDENTITY_USER_CLAIM`: `preferred_username`, `sub` or `email`; an
  `email` counts only when the token carries `email_verified: true`), or
- `acl_groups` contains one of the caller's groups (claim `OIDC_GROUPS_CLAIM`),
  except groups matching `RBAC_IDENTITY_GROUP_DENYLIST` (glob patterns, for
  example `svc-*`).

Names are compared exactly, upper and lower case included. Choose a claim that
persons cannot change themselves at the identity provider. A collection is
matched by the name used in the grant and in the call, so list a Qdrant alias
as well if grants are made for it.

The filter is added as a further `must` clause to the grant's `doc_policy` and to
the caller's `query_filter`, so all three apply. It does not take part in the
[multi-role merge](#multi-role-merge): a second grant without `doc_policy` does
not lift it. A point listing neither field is visible to nobody, and a caller with
neither a user value nor a group sees nothing. `get_collection_info` still reports
the figures of the whole collection.

What else changes on an identity collection, for callers without global manage:

- `upsert_points` and `delete_points` are refused: the rights of a point are
  written by the ingest, which writes to Qdrant directly. `describe_access` and
  `check_access` accordingly answer with `read` only.
- A `query_filter` that addresses `acl_users` or `acl_groups` (at any depth) is
  refused with `invalid_input: query_filter`.
- `acl_users` and `acl_groups` are removed from returned payloads.

On first use per collection, the server creates keyword payload indexes on both
fields, so Qdrant evaluates the filter by index during the vector search instead
of scanning. Rights changes only change these two fields: the ingest can update
them with `set_payload`, without re-embedding.

**Rollback safety.** `grant_access` marks every grant on an identity collection
with `"identity_filter": "v1"` in its `doc_policy`; a grant without a
`doc_policy` is stored as `{"default": "allow", "identity_filter": "v1"}`. The
marker has two effects:

- This server applies the identity filter to a marked grant even when its
  collection is no longer listed in `RBAC_IDENTITY_COLLECTIONS`.
- Releases 0.2.0 to 0.5.x reject the unknown field and skip the whole grant, so
  after a rollback the collection serves nothing instead of everything. Releases
  0.1.x know no `doc_policy` at all and would serve the collection unfiltered.

Callers cannot set the marker themselves. Grants on an identity collection made
before it was configured are filtered all the same, but a rollback would serve
them unfiltered; the server logs them when the ACL loads, and calling
`grant_access` again for them adds the marker. Writers of the ACL collection
other than this server must keep `doc_policy` as stored.

## Layout

The repo separates the production server (`src/`) from demo material (`demo/`).
`src/` and each project under `demo/` is its own uv project with its own
`pyproject.toml` and `.venv` — there is **no virtual environment in the
repo root**.

```
src/                       # uv project: the FastMCP server
  pyproject.toml
  uv.lock
  .venv/                   # created by `uv sync` (gitignored)
  .env                     # local config (gitignored)
  .env.example             # template for `.env`
  main.py                  # Entry point (uvicorn)
  config.py                # Settings (pydantic-settings, .env)
  auth/
    models.py              # OIDCClaims, CollectionAccess, AclEntry, QdrantToken
    oidc.py                # JWKS-based OIDC token validator (PyJWT)
    acl.py                 # AclResolver: TTL-cached read of the ACL collection
    jwt_builder.py         # Builds Qdrant JWTs from claims + ACL mapping
    doc_filter.py          # doc_policy → Qdrant filter, multi-grant merge
    identity.py            # identity filter: points per person and group
  qdrant/
    client.py              # AsyncQdrantClient factory (per-request, JWT-scoped)
    collections.py         # Thin async wrappers around Qdrant collection operations
    meta.py                # Read/write helpers for the _collection_meta system collection
  mcp_app/                 # named `mcp_app` to avoid shadowing the installed `mcp` SDK
    server.py              # FastMCP instance + Starlette app wiring
    tools.py               # MCP tools: data tools + ACL admin tools
    operations.json        # declared operations: names, effects, input schemas
    operations.py          # loads them; checks every call against its schema
    access.py              # describe_access / check_access: the caller's own rights
    client_effects.py      # effects released per calling client (azp)
    middleware.py          # ASGI auth middleware: OIDC → Qdrant JWT

tests/                     # pytest suite, run from src/ (kept out of the Docker image)
  conftest.py              # The whole app over MCP, with a fake Qdrant
  fakes/oidc.py            # In-process OIDC issuer: RSA key, JWKS, token minting
  test_access.py
  test_doc_filter.py
  test_facet.py
  test_identity.py
  test_identity_qdrant.py  # against a real Qdrant (needs QDRANT_URL, else skipped)
  test_jwt_builder.py
  test_middleware.py
  test_oidc_validator.py
  test_operations.py
  test_role_source.py
  test_scroll.py

demo/                      # everything for the end-to-end demo
  README.md                # Demo quickstart (order of operations)
  bootstrap/               # uv project: vectorize Markdown → Qdrant collections
    pyproject.toml
    uv.lock
    .venv/
    vectorize.py
  client/                  # uv project: OIDC + LLM CLI client
    pyproject.toml
    uv.lock
    .venv/
    client.py
    agent.py
    oidc.py
    config.py
  data/                    # demo seed data (Markdown, collection = file stem up to the first "-")
    finance-2025.md
    finance-2026.md
    finance-aquise.md
    it.md
    sales.md
```

## Setup

### Prerequisites

- Python 3.11+
- [uv](https://docs.astral.sh/uv/) installed
- A reachable OIDC provider (e.g. Keycloak)
- A reachable Qdrant instance with JWT RBAC enabled

### Install

```bash
cd src
uv sync
```

This creates `src/.venv` with all dependencies. The repo root has no
`.venv` of its own.

### Configure

Copy the example env file and adjust values:

```bash
cp src/.env.example src/.env
```

The server reads `src/.env` (resolved relative to `config.py`), so keep
it inside `src/` regardless of the working directory you run from.

Important variables:

| Variable | Purpose |
|---|---|
| `OIDC_ISSUER_URL` | Keycloak realm URL, e.g. `https://kc.example.com/realms/myrealm` |
| `OIDC_AUDIENCE` | Expected `aud` claim, e.g. `mcp-server` |
| `OIDC_JWKS_CACHE_TTL` | Cache TTL of the OIDC discovery document and JWKS (default 3600 s) |
| `OIDC_ROLE_SOURCE` | Roles from `both` (default), `realm` or `client` |
| `OIDC_ROLE_CLIENTS` | Comma-separated clients whose client roles count (default: all) |
| `OIDC_GROUPS_CLAIM` | Claim listing the caller's groups (default `groups`) |
| `QDRANT_URL` | Qdrant HTTP endpoint |
| `QDRANT_JWT_SECRET` | Signing secret — **must equal Qdrant's `service.api_key`**; use at least 32 bytes, PyJWT warns about shorter HS256 keys (e.g. `openssl rand -hex 32`) |
| `QDRANT_JWT_TTL` | Lifetime of the Qdrant JWTs derived per request (default 3600 s, minimum 60) |
| `MCP_HOST` / `MCP_PORT` / `MCP_PATH` | Listen address and path (default `0.0.0.0:8000/mcp`) |
| `LOG_LEVEL` | Log level (default `INFO`) |
| `EMBEDDING_API_URL` | OpenAI-compatible embeddings base URL (default `http://localhost:11434/v1`) |
| `EMBEDDING_API_KEY` | Optional bearer token for the embeddings endpoint |
| `EMBEDDING_META_COLLECTION` | Collection storing per-collection embedding metadata (default `_collection_meta`) |
| `RBAC_ADMIN_ROLE` | OIDC role granting global manage (default `qdrant-admin`) |
| `RBAC_ACL_COLLECTION` | Qdrant collection storing grants (default `_rbac_acl`) |
| `RBAC_ACL_CACHE_TTL` | In-memory ACL cache TTL (default 60 s) |
| `RBAC_SERVICE_TOKEN_TTL` | TTL of server-minted service tokens for ACL reads (default 300 s) |
| `RBAC_IDENTITY_COLLECTIONS` | Collections filtered by identity, names or glob patterns (default: none) |
| `RBAC_IDENTITY_USER_FIELD` | Payload field listing the persons (default `acl_users`) |
| `RBAC_IDENTITY_USER_CLAIM` | Claim matched against it: `preferred_username` (default), `sub`, `email` |
| `RBAC_IDENTITY_GROUP_FIELD` | Payload field listing the groups (default `acl_groups`) |
| `RBAC_IDENTITY_GROUP_DENYLIST` | Glob patterns of groups that never count (default: none) |
| `RBAC_CLIENT_EFFECTS_FILE` | JSON file with the effects released per calling client, re-read when it changes (default: none) |
| `RBAC_CLIENT_EFFECTS` | Clients configured with the server, `client=letters`, comma-separated, e.g. `librechat=rwd,admin-ui=rwdm` (default: none) |
| `RBAC_UNKNOWN_CLIENT_EFFECTS` | Letters released for a client named nowhere and for a token without `azp` (default `r`) |
| `RBAC_CLIENT_EFFECTS_STRICT` | `true`: a client named nowhere gets no effect (default `false`) |

### Run

```bash
cd src
uv run python main.py
```

### Run with Docker

To run the server itself in a container instead of on the host, use the
compose file in `docker/`:

```bash
cp docker/.env.example docker/.env   # then edit secrets and OIDC_ISSUER_URL
docker compose -f docker/docker-compose.yml up -d
```

This builds the image from `docker/Dockerfile` and starts the `mcp-server`
container (published on `:8000`, with a `/health` health-check) alongside
Qdrant. Keycloak is **not** included — point `OIDC_ISSUER_URL` in `docker/.env`
at an external OIDC provider. Every variable is documented in
`docker/.env.example`.

## Bootstrapping access

1. Assign one user the `qdrant-admin` realm role in Keycloak.
2. Start the server.
3. As that user, call the `grant_access` tool to provision other roles:

```jsonc
// MCP tool call
{
  "tool": "grant_access",
  "args": { "role": "data-scientist", "collection": "embeddings_v2", "access": "rw" }
}
```

4. Other users with the `data-scientist` role now get an `rw` JWT scoped to
   `embeddings_v2`.

## Tools

Every tool is an operation of the catalog entry `qdrant.collections` that papaia
declares for this server (`exposes:`, schema `exposes.v1`).
[`src/mcp_app/operations.json`](src/mcp_app/operations.json) holds those
declarations: `tools/list` reports exactly their input schemas (with
`additionalProperties: false`) and the output schema `{type: object}`, and every
call is checked against its schema before anything is sent to Qdrant. A call that
does not fit is answered with `invalid_input: <field>: <rule>`, never with the
value, for example `invalid_input: limit: maximum`. `null` for an optional field
counts as left out. The MCP tool annotations follow the declared effect (`read`,
`write`, `delete`, `check`) and retry class.

### Data tools

| Tool | Required access |
|---|---|
| `list_collections` | (any) — returns only collections the caller can read |
| `get_collection_info` | `r` on the target collection |
| `search_collection` | `r` on the target collection |
| `search_collection_by_text` | `r` on the target collection |
| `scroll_collection` | `r` on the target collection |
| `list_documents` | `r` on the target collection |
| `upsert_points` | `rw` on the target collection |
| `delete_points` | `rw` on the target collection |

`search_collection_by_text` accepts a natural-language query, embeds it via
the configured OpenAI-compatible endpoint using the model recorded at
bootstrap time, and runs the resulting vector search.

`scroll_collection` lists raw **points** (chunks) without a query. It pages
through the collection via the `next_offset` cursor it returns (`null` on the
last page). Use it to inspect the actual stored points.

`list_documents` answers "which / how many documents are in collection X?". It
aggregates points by their `source` payload field server-side (Qdrant faceting)
and returns one **deduplicated** entry per document with its chunk count —
prefer it over `scroll_collection` for inventory questions, since a single
document spans many chunks. Faceting requires a keyword payload index on
`source`; the bootstrap creates it, and the server also creates it on first use
if it is missing, so no manual step is needed.

`upsert_points` and `delete_points` refuse to operate on system collections
(`_rbac_acl`, `_collection_meta`) — use the admin tools or bootstrap instead — and,
without global manage, on [identity collections](#identity-filter-per-person-and-group).

The declared limits: collection names and roles 1 to 255 characters, `limit` 1 to
1000 (`list_documents`: 1 to 10000), a `vector` of 1 to 65536 numbers, a `query`
of 1 to 8000 characters, 1 to 10000 `points` or `point_ids` per call, point ids
as a string of at most 64 characters or an integer from 0. Numbers and booleans
must be sent as such, not as strings.

### ACL admin tools (require global manage)

| Tool | Effect |
|---|---|
| `list_acl(role?)` | Return all grants, optionally filtered by role |
| `grant_access(role, collection, access, doc_policy?)` | Idempotently upsert one grant; `m` only for `*`; marks grants on identity collections |
| `revoke_access(role, collection)` | Remove a grant |
| `refresh_acl()` | Force the in-memory cache to reload |

Mutations invalidate the local cache immediately; out-of-band edits to the ACL
collection (e.g. via the Qdrant API directly) become visible after at most
`RBAC_ACL_CACHE_TTL` seconds.

### Standard operations: your own rights

`describe_access` and `check_access` answer with the rights of the person in the
token, as this server enforces them (roles → grants → collections). They return
collection names, role names and rights only, never points or payloads. A
collection the person holds no grant on, one that does not exist and the system
collections look the same: absent, or not allowed.

| Tool | Answer |
|---|---|
| `describe_access()` | `{scopes, as_of}`; one scope per set of rights: `{resource_type: "collection", ids_or_pattern: [names], rights}`. With global manage also `{resource_type: "acl_grant", ids_or_pattern: "*", rights}`: the grants of every role. A person without grants gets no scope. |
| `check_access(resources, right)` | `{results}`: for 1 to 100 resources `{type, id}` (type `collection` with the collection name, or `acl_grant` with a role) and one right (`read`, `write`, `delete`), one `{type, id, allowed}` per asked resource, in the asked order. |

The rights follow the access level of the person's grant on a collection:

- `r`: `read` (`get_collection_info`, the searches, `scroll_collection`,
  `list_documents`).
- `rw`: `read`, `write` (`upsert_points`) and `delete` (`delete_points`).
- Global manage (`RBAC_ADMIN_ROLE` or a grant with access `m`): all three on every
  collection, and on the grants of every role (`list_acl`, `grant_access`,
  `revoke_access`). Without global manage there is no right on any `acl_grant`.

A `doc_policy` narrows which points a read returns, not the right on the collection.
On an [identity collection](#identity-filter-per-person-and-group), `rw` gives `read`
only, since its write tools need global manage.

Both answer with the person's rights; they do not narrow them to the effects of
the calling client (next section).

### Effects per calling client

A token carries the rights of a person. The client it was issued to (claim
`azp`) can be limited further: a client released for reading gets a token that
reads within the person's rights and nothing else, even when the person holds
`rw` or the admin role. Every tool needs one client effect, declared in
[`operations.json`](src/mcp_app/operations.json) under `client_effects`:

| Effect | Tools |
|---|---|
| `r` | `list_collections`, `get_collection_info`, `search_collection`, `search_collection_by_text`, `scroll_collection`, `list_documents`, `describe_access`, `check_access` |
| `w` | `upsert_points` |
| `d` | `delete_points` |
| `manage` (letter `m`) | `list_acl`, `grant_access`, `revoke_access`, `refresh_acl` |

`manage` does not include `r`, `w` or `d`: an admin client is released for
`rwdm`. The check comes before anything else, the input check included. A
refusal answers

```text
forbidden: the calling client '<azp>' is not released for effect '<effect>', which '<tool>' requires
```

and is logged as `CLIENT.deny sub=… azp=… operation=… effect=… released=…`.
It is also handed to the server's audit hook as a row with `result: denied`,
`error_code: client_effect_denied` and the tool's declared effect. The person's grants still
apply on top: a client released for `rwd` writes only where the person may.

Where a client's effects come from, first match wins:

1. `RBAC_CLIENT_EFFECTS`: clients configured with the server, typically the
   chat client and an admin console, e.g. `librechat=rwd,admin-ui=rwdm`.
2. `RBAC_CLIENT_EFFECTS_FILE`: a file the platform renders from its confirmed
   pairings (format below).
3. Every other client, and a token without `azp`: `RBAC_UNKNOWN_CLIENT_EFFECTS`
   (default `r`, read only), or nothing at all with
   `RBAC_CLIENT_EFFECTS_STRICT=true`.

Without any of these settings nothing is limited, as in earlier releases, and
the server logs a warning at start. Setting only `RBAC_CLIENT_EFFECTS_STRICT=true`
refuses every client that `RBAC_CLIENT_EFFECTS` does not name.

**The file.** UTF-8 JSON, at most 1 MiB, in one of two shapes:

```json
{"flow-engine": ["r"], "papaia-me": ["r", "w", "d"], "admin-ui": ["r", "w", "d", "m"]}
```

or the allow list of the platform, of which only the entry of this server's
`OIDC_AUDIENCE` counts (a file without that entry releases no client):

```json
{
  "version": 1,
  "audiences": {
    "mcp-qdrant": {
      "flow-engine": ["read"],
      "papaia-me": ["read", "write", "delete"]
    }
  }
}
```

- Effects as letters `r`, `w`, `d`, `m` or names `read`, `write`, `delete`,
  `manage`. `x`/`check` is accepted and releases no tool. A client missing from
  the file has no entry, not an empty one; `[]` releases nothing.
- An unknown effect, a client id that is not a non-empty string of at most 255
  characters, unknown top-level keys of the allow list or any other shape make
  the whole file invalid.
- The server checks the file on every call (`stat`) and reads it again once it
  was replaced or changed. Replace it by rename and mount its **folder**
  read-only: a single-file bind mount keeps showing the old file after a rename.
- A missing, unreadable or invalid file releases nothing: its clients get the
  effects of an unknown client until a valid file is in place. The server never
  keeps an earlier list, so a revoked pairing cannot outlive its file. Each
  state of the file is logged once.

## Local development with docker-compose

To start only Qdrant for local server development, use the `qdrant` service
from `docker/docker-compose.yml`. Pass `src/.env` so that Compose can read
`QDRANT_JWT_SECRET`:

```bash
docker compose --env-file src/.env -f docker/docker-compose.yml up -d qdrant
```

This starts:

- Qdrant on `:6333` (with JWT RBAC enabled, signing key from `QDRANT_JWT_SECRET`)

Create a realm, a confidential client with audience `mcp-server`, the
`qdrant-admin` role, and any per-team roles you plan to grant access to.
Assign roles to test users.

## Qdrant JWT setup

`qdrant-mcp-rbac` signs JWTs with `QDRANT_JWT_SECRET` (HS256). Qdrant must be
configured to accept JWTs and use the same secret as its API key:

```yaml
# qdrant config.yaml
service:
  api_key: <same value as QDRANT_JWT_SECRET>
  jwt_rbac: true
```

The derived JWT structure for a non-admin user is:

```json
{
  "exp": 1735689600,
  "access": [
    { "collection": "col_a", "access": "r" },
    { "collection": "col_b", "access": "rw" }
  ]
}
```

For admins (or any grant with `access: "m"`):

```json
{ "exp": 1735689600, "access": "m" }
```

## Calling from an MCP client

Pass the OIDC access token in the `Authorization` header:

```bash
TOKEN=$(curl -s -X POST \
  -d "client_id=mcp-cli" -d "username=alice" -d "password=…" \
  -d "grant_type=password" \
  https://kc.example.com/realms/myrealm/protocol/openid-connect/token | jq -r .access_token)

curl -H "Authorization: Bearer $TOKEN" \
     -H "Accept: text/event-stream" \
     http://localhost:8000/mcp
```

## About Fidonis

`qdrant-mcp-rbac` is built and maintained by **Fidonis**. We help companies run their own AI infrastructure end to end — open source, open standards, no vendor lock-in. This project covers one specific piece of the picture: enforce *who can read what* in your vector store without baking ACLs into config files.

If you are building a similar self-hosted stack and want to talk shop, drop by at [fidonis.de](https://fidonis.de).

## License

`qdrant-mcp-rbac` is released under the [MIT license](LICENSE) — *Copyright (c) 2026 Fidonis GmbH (in Gründung) and contributors.*

- See [`TRADEMARK.md`](TRADEMARK.md) for the trademark notice covering the name "Fidonis" and the project name `qdrant-mcp-rbac`.
- See [`THIRD_PARTY_LICENSES.md`](THIRD_PARTY_LICENSES.md) for the licenses of the third-party Python dependencies bundled with this project.
- See [`CONTRIBUTING.md`](CONTRIBUTING.md) for the *Inbound = Outbound (MIT)* rule and the list of license categories that contributions may not introduce without prior approval.

"Qdrant" is a registered trademark of Qdrant Solutions GmbH. Use of the name in this project is nominative — it describes the upstream component the server is built on and does not imply endorsement.
