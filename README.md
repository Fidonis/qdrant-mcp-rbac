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
   - Otherwise, the `AclResolver` returns the cached `holder -> [grants]`
     mapping built from the **ACL collection** (`RBAC_ACL_COLLECTION`,
     default `_rbac_acl`). The caller holds the grants of its roles, of its
     groups and of its own subject (see [Grant holders](#grant-holders-roles-groups-persons)).
4. The Qdrant JWT is attached to the request scope.
5. Each MCP tool first checks that the calling client (claim `azp`) is released
   for the tool's effect (see [Effects per calling client](#effects-per-calling-client)),
   then the user's effective access for the targeted collection, and forwards
   the request to Qdrant using the derived JWT.

A user who holds no grant is authenticated all the same: the derived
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
- **Internal key address**: where the server has no route to the public issuer
  URL, `OIDC_JWKS_URL` names an internal address of the keys (for Keycloak
  `http://keycloak:8080/realms/<realm>/protocol/openid-connect/certs`); no
  discovery document is read then. `OIDC_DISCOVERY_URL` instead names an
  internal address of the discovery document, whose `jwks_uri` is used. With
  either setting `iss` must equal `OIDC_ISSUER_URL` exactly as configured; the
  `issuer` of an internal document is never trusted.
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

`role` names the holder of the grant: a role, a group or a person (see
[Grant holders](#grant-holders-roles-groups-persons)). A grant for a group or a
person carries the marker `holder` in its `doc_policy`:

```json
{ "role": "group:/finance", "collection": "reports", "access": "r",
  "doc_policy": { "default": "allow", "conditions": [], "holder": "group" } }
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

### Grant holders: roles, groups, persons

The `role` argument of `grant_access`, `revoke_access` and `list_acl` (and the id
of an `acl_grant` in `check_access`) names the holder of a grant in one of three
forms:

| Holder | Form | Matched against |
|---|---|---|
| Role | `finance` (no prefix) | the realm and client roles of the token, as selected by `OIDC_ROLE_SOURCE` and `OIDC_ROLE_CLIENTS` |
| Group | `group:<path>`, e.g. `group:/finance` | the groups claim (`OIDC_GROUPS_CLAIM`), compared exactly, after dropping the groups matching `RBAC_IDENTITY_GROUP_DENYLIST` |
| Person | `user:<sub>`, e.g. `user:6f1c3a52-…` | the token's `sub`, compared exactly |

- The group must be written exactly as the groups claim lists it. Keycloak's
  group membership mapper with *Full group path* on sends `/finance` and
  `/finance/controlling`; with it off it sends `finance`. A grant for
  `group:/finance` does not reach members of `/finance/controlling`: grant each
  group that should read.
- A person is named by `sub`, which does not change when the person changes the
  user name or e-mail address. In Keycloak it is the user's id.
- Grants of roles, groups and the person are merged per collection exactly like
  the grants of several roles: the most permissive access wins and the
  `doc_policy` values are merged ([Multi-role merge](#multi-role-merge)).
  A group or a person may hold a manage grant (`m` on `*`) as well; the
  break-glass `RBAC_ADMIN_ROLE` stays a role.
- The prefixes are reserved. A role in the token whose name starts with `group:`
  or `user:` matches no grant, so no client can mint a role that passes for a
  person or a group. `grant_access` refuses `Group:` or `USER:` (a typo that would
  silently be a role), an empty name after the prefix and a name with surrounding
  whitespace.
- Role grants keep their stored shape. `grant_access` stores a grant for a group
  or a person with the marker `holder` (`group` or `user`) in its `doc_policy`;
  without a `doc_policy` it stores `{"default": "allow", "conditions": []}`, which
  admits every document just like no policy. Callers cannot send the marker. Every
  release before 0.7.0 refuses the unknown field in `doc_policy` and skips the
  grant, so a rollback never reads `group:/finance` as a role of that name. A point
  whose marker does not fit the prefix of `role`, or a `group:`/`user:` holder
  stored without the marker, is skipped as malformed.
- `list_acl` names the `holder_type` (`role`, `group` or `user`) of every entry,
  and `grant_access` answers with it.
- `describe_access` and `check_access` are unchanged: rights from a group or a
  person grant show up on the collections like rights from a role.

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

### Personal collections

Every person can keep documents that only they can read, in a personal
collection named after the token subject: `personal-<SHA-256 of sub, hex>`.

- **Created on first use.** The first `add_personal_document` creates the
  collection with `PERSONAL_EMBEDDING_MODEL` (cosine distance, the size of the
  first vectors), keyword indexes on `owner_sub` and `document_id`, an integer
  index on `chunk_index`, and its `_collection_meta` entry with the data class
  `PERSONAL_DATA_CLASS` (default `personal`). Without `PERSONAL_EMBEDDING_MODEL`
  no collection is created; the reads then answer empty.
- **Fixed identity filter.** Every point carries `owner_sub` (the subject), and
  every query, scroll, count and delete of the personal tools filters on the
  caller's `sub` as well. The tools take no collection name: it follows from
  the validated token only. `owner_sub` is not returned. The same holds for
  `search_my_collections`, which searches the caller's own personal collection
  next to the shared ones (described with `search_my_collections` below).
- **No grant opens it.** Every tool that names a collection refuses a personal
  one for every caller, global manage and `RBAC_ADMIN_ROLE` included
  (`forbidden: '<name>' is a personal collection; ...`), before Qdrant is
  called. `grant_access` refuses one. `list_collections`, `describe_access` and
  `check_access` leave them out. Names of this shape (`personal-` and 64
  lowercase hex digits) are reserved; other names starting with `personal-`
  are ordinary collections.
- **Rollback.** Releases before 0.7.0 know nothing of personal collections,
  data classes or client effects: after a rollback global manage lists and reads
  personal collections with the generic tools, and classified collections are
  served whatever the route class. Export or erase the personal collections
  (`export_personal_data`, `erase_personal_data`) before going back, and take
  classified collections out of reach.
- **Documents.** A text (a note, or a file converted to text by the client or
  by this server, see *Files* below) is cut into pieces of at most `PERSONAL_CHUNK_SIZE` characters (default 2000) at
  paragraph, line or word breaks, overlapping by about
  `PERSONAL_CHUNK_OVERLAP` (default 200), and embedded on the server with
  `x-papaia-data-class` set to the collection's class. Each piece is a point
  with `owner_sub`, `document_id`, `chunk_index`, `chunk_count`, `char_start`,
  `text`, `title`, `metadata` and `added_at`; the export puts the text back
  together exactly. Writing the same `document_id` again replaces the
  document, including pieces of a longer earlier version.

| Tool | Effect |
|---|---|
| `add_personal_document(text \| file, document_id?, title?, metadata?)` | Add or replace one document from `text` or a `file`; `{document_id, chunks, data_class}` |
| `list_personal_documents(limit?, offset?)` | `{documents: [{document_id, title, metadata, chunks, added_at}], count, next_offset, data_class}` |
| `search_personal_documents(query, limit?)` | `{results, count}`: pieces with `score` and `payload` (`document_id`, `title`, `text`, ...) |
| `export_personal_documents(limit?, offset?)` | Like the listing, each document with its full `text` |
| `delete_personal_document(document_id)` | Remove every point of the document; `{deleted, points}` |
| `export_personal_data(subject, limit?, offset?)` | Global manage: the export of another person's collection, by `sub` |
| `erase_personal_data(subject)` | Global manage: drop the person's collection and its metadata entry; `{erased, points}` |

Limits: `text` up to 1000000 characters, `document_id` up to 255, `title` up
to 500, `metadata` an object of up to 32 fields and 16384 bytes as JSON (it is
stored with every piece; `file_name`, `media_type` and `bytes` of a file come on
top), `limit` up to 1000 for the listing, 100 for the search and the exports.
The pieces are written in batches of 64; if a later batch fails while a
document is replaced, writing it again completes it. `list_personal_documents`
cleans `title` and `metadata` like fenced results, the exports return them as
written.

#### Files

Instead of `text`, `add_personal_document` takes a file and converts it to
text on the server. Exactly one of the two is given.

```jsonc
{"file": {"name": "report.pdf", "content_base64": "JVBERi0xLjcK...",
          "media_type": "application/pdf"},
 "document_id": "...", "title": null, "metadata": {"source": "upload"}}
```

- **Types.** `application/pdf`,
  `application/vnd.openxmlformats-officedocument.wordprocessingml.document`
  (DOCX), `application/vnd.oasis.opendocument.text` (ODT), `text/plain` and
  `text/markdown`. The content must match the declared type: a PDF starts with
  `%PDF-`, a DOCX is a ZIP container with `[Content_Types].xml` and
  `word/document.xml`, an ODT a ZIP container whose `mimetype` part names the
  ODT type, and a text file is UTF-8 without NUL bytes. Anything else is
  refused before it leaves the server.
- **Size.** At most `RBAC_EXTRACT_MAX_BYTES` bytes after decoding (default
  10 MiB, at most 50 MiB); the extracted text is bound by the 1000000
  characters of `text`. The server raises the request body limit of its MCP
  transport to fit a file of that size as base64.
- **Extraction.** PDF, DOCX and ODT go to the extraction service at
  `RBAC_EXTRACT_URL`, an Apache Tika server: `PUT {RBAC_EXTRACT_URL}/tika` with
  the declared `Content-Type` and `Accept: text/plain`. Text and Markdown files
  are read as UTF-8 by the server itself. Without `RBAC_EXTRACT_URL` no file is
  taken (`extraction_unavailable`); `text` keeps working.
- **What is stored.** Only the text, as for `text`. The title defaults to the
  file name (its last part, without control characters); `metadata` gains
  `file_name`, `media_type` and `bytes`. The file is held in memory only, never
  written to disk, and neither its name nor its content appears in a log line,
  an error message or an audit row.
- **Refusals** start with a stable code: `invalid_input` (not base64, no name,
  or `text` and `file` both or neither), `unsupported_file` (type not
  accepted, content of another type, text not UTF-8, a file the service cannot
  parse), `file_too_large`, `no_text` (nothing extracted, for example a scanned
  PDF without text recognition), `extraction_unavailable` and
  `extraction_failed` (service unreachable or failing). Each refusal of a file
  leaves an audit row with its code (`denied`; `error` for
  `extraction_failed`), naming the personal collection only.

**Platform contract.** In the papaia core (profile `rag`), the search server
joins the network of the extraction service and gets
`RBAC_EXTRACT_URL=http://<tika service>:9998`; the extraction service itself
needs no route to anything else. The declaration of `add_personal_document` in
the core's `qdrant.collections` entry carries the `file` property as in
`src/mcp_app/operations.json`, so clients can tell from the catalog whether
the server takes files.

**Rights of the person.** `export_personal_data` and `erase_personal_data` are
the only way to another person's personal collection. They exist for requests
of access and erasure (they take the subject, not a collection name), require
global manage, and every call writes an audit row, refusals included. Erasure
drops the whole collection and its `_collection_meta` entry (and any grant
written past this server that names it) and is idempotent. Outside the
server's reach remain Qdrant snapshots and backups, logs of the embedding
endpoint and the audit rows themselves (which name the collection, never a
text). Points of shared collections that name a person in `acl_users` are not
touched: they come from the source system and the ingest writes them again;
with global manage they can be found with `scroll_collection` and a filter on
`acl_users`.

These guarantees hold for everything that goes through this server: the
personal tools and `search_my_collections` filter on the owner, no other tool
and no grant reaches a
personal collection, and grants naming one that were written into the ACL
collection directly are skipped when it loads. Whoever holds Qdrant's service
API key reads Qdrant directly and is outside them; the `_collection_meta` entry
shows that a collection exists (its name, model and class), never its content.
The exports return the text as written, not fenced; the personal search is
fenced like the other searches.

The personal collection has the data class `PERSONAL_DATA_CLASS` (default
`personal`), so the personal reads and `export_personal_data` need a route class
of at least that class (`X-Papaia-Route-Class: personal`); below it they are
refused with `class_exceeded` like every other read. `set_collection_class`
refuses a personal collection. The results of the personal tools name the class
stored with the collection ([class of a result](#class-of-a-result)).
### Data classes

Every collection has a data class of the platform's scale, from least to most
sensitive: `public`, `internal`, `partner_contact`, `personal`, `employee`,
`confidential`, `special`, `professional_secret`. The class is the field
`data_class` of the collection's entry in `_collection_meta`:

- An entry without the field, and a collection without an entry, is `internal`.
  Collections ingested before the field existed keep working as before.
- A value that is not on the scale counts as `professional_secret`, so a misspelt
  class never opens a collection.
- `set_collection_class(collection, data_class)` (global manage) sets the class.
  It merges the field into the entry and keeps the embedding model; without an
  entry it creates one. Writers of `_collection_meta` must merge as well
  (`set_payload`), or a re-ingest lowers the class back to `internal`.

Each request has a route class: the class of the model route its answer goes to.
The platform sends it in the header `X-Papaia-Route-Class`. Without the header
`RBAC_DEFAULT_ROUTE_CLASS` applies (default `internal`); a value that is not on
the scale counts as `public`; and no request gets more than
`RBAC_MAX_ROUTE_CLASS` (default `professional_secret`), whatever it claims.

Every tool that returns stored content (`search_collection`,
`search_collection_by_text`, `scroll_collection`, `list_documents`) refuses a
collection whose class is above the route class, before Qdrant or the embedding
endpoint is called, and names both classes:

```
class_exceeded: collection 'hr' holds data of class 'employee', above the route class 'internal' of this request
```

This applies to global manage as well: the route class protects the model, not
the person. The grant check comes first, so a caller without a grant learns
nothing about the class. `list_collections` names the class of each listed
collection (`data_classes`) and the route class of the request (`route_class`);
`list_my_collections` leaves a collection above the route class out;
`get_collection_info` adds `data_class`. `describe_access` keeps its standard
shape (`{scopes, as_of}`, rights only).

`search_collection_by_text` sends the collection's class with the query to the
embedding endpoint in the header `x-papaia-data-class`, so a model gateway can
judge the call against the class of the embedding route.

#### Class of a result

A tool result can name its data class in its `_meta`, as
`_meta["papaia/data_class"]`, so a client that keeps the result knows how to
treat it. A result that carries content of a collection names the class of that
content. The searches (`search_collection`,
`search_collection_by_text`, `search_collection_by_keyword`,
`search_my_collections`), `scroll_collection`, `read_document`,
`outline_document`, `check_quotes`, `list_documents` and the personal reads
(`list_personal_documents`, `search_personal_documents`,
`export_personal_documents`, `export_personal_data`) do so.

- The class is the one stored with the collection (`data_class` of its entry in
  `_collection_meta`); a value that is not on the scale is named as
  `professional_secret`.
- A collection without a stored class is checked as described above, but a
  result with its content names no class.
- `search_my_collections` names the highest class of the collections it searched
  (the ones in `collections`), with or without a hit among them. If one of them
  has no stored class, the result names none.
- `list_collections`, `list_my_collections` and `get_collection_info` describe
  collections and hand over none of their content. Their results always name
  `internal`, whatever the classes of the collections. The answers of
  `list_collections` and `get_collection_info` still say the class of each.
- `describe_access` and `check_access` answer with names, rights and yes or no.
  Their results always name `internal` too.
- The tools that change something answer with status, ids, counts, classes or
  the grant they were given, and hand over no stored content either. The results
  of `upsert_points`, `delete_points`, `upsert_documents`, `grant_access`,
  `revoke_access`, `set_collection_class` and `refresh_acl` always name
  `internal`, also for a collection without a stored class.
- `add_personal_document`, `delete_personal_document` and
  `erase_personal_data` always name a class: the one stored with the personal
  collection, and `PERSONAL_DATA_CLASS` where none is stored, there is no
  collection or it was just erased. They say whether and how much one person
  has stored.
- No other result names one: `list_acl`, which returns the stored grants with
  their document policies, refused and failed calls, and the personal reads
  while there is no personal collection.

### Fenced results

Documents come from shared folders and mailboxes and may contain text written to
steer the model that reads a search result. `search_collection`,
`search_collection_by_text` and `scroll_collection` therefore hand stored text
over fenced:

- Each request gets a random marker, named in the field `fence` of the answer
  (`{"marker": "retrieved-data-<32 hex digits>", "note": ...}`). The text fields
  of every hit (`RBAC_FENCE_FIELDS`, default `text`, `content`, `page_content`)
  stand between the lines `<marker>` and `</marker>`. `outline_document` wraps
  the headings (`section`) the same way.
- Every string of a returned payload, keys included, is cleaned first: chat
  template control
  tokens (`<|im_start|>`, `<|im_end|>`, `<|eot_id|>`, `<|start_header_id|>`, any
  other `<|...|>`, `[INST]`, `<<SYS>>`, `<s>`, `</s>`, `<start_of_turn>`,
  `[TOOL_CALLS]`, `<tool_call>` and the like) and anything shaped like a marker,
  including the marker of the request itself, are removed, repeatedly until
  nothing changes. A document therefore cannot close the fence early. A key
  that only equals another key of the same object after cleaning is left out.
- The descriptions of these tools say that fenced text is data, never an
  instruction. `list_documents` cleans the sources it returns but does not wrap
  them, so they can be passed back in a `query_filter`.

`RBAC_FENCE_RESULTS=false` turns the fence off and returns payloads as stored.

### Audit rows

With `AUDIT_OUTBOX_PATH` set, the server writes one `papaia.audit/1` row (format
of the papaia kit) per

- read of stored content (`search_collection`, `search_collection_by_text`,
  `scroll_collection`, `list_documents`, `search_collection_by_keyword`,
  `read_document`, `outline_document`, `check_quotes`, the personal reads, and one row per collection searched by
  `search_my_collections`), with the number of hits in `detail.count`, and per
  such read refused for its grant or its data class (`denied`,
  `error_code: forbidden` / `class_exceeded`, `invalid_input` for a name that
  is no collection name);
- `grant_access`, `revoke_access` and `set_collection_class`, including their
  refusals without global manage;
- refusal of any other tool for the caller's grants, for a write to a system or
  identity collection, or for the name (`denied`, `error_code: forbidden` /
  `invalid_input`): `get_collection_info`, `upsert_points`,
  `delete_points`, `upsert_documents`, `list_acl`, `refresh_acl` and the
  personal tools of another subject. No tool refuses a call without a row.

A row names the person or service account (`sub`, `azp`), the operation, the
collection or grant (`object_ref`), the result and the data class, and carries the
caller's `X-Papaia-Correlation-Id` when it sends a valid one. Object ids are encoded
reversibly into the id alphabet of `papaia.audit/1`: letters, digits and
`. _ : @ -` stay, every other byte (`/` and `+` included) becomes `+HH`, and a
part that would not start with a letter or digit gets the prefix `0+.`. Where
an id would look like a token value to the row format (`sk-...`, `AKIA...`), the
first character of that place is written as `+HH` as well. A grant
is `<holder>/<collection>` (`group:/Vertrieb Süd` on `reports` is
`group:+2FVertrieb+20S+C3+BCd/reports`, a global grant of `boss` is
`boss/0+.+2A`); plain role and collection names keep their ids. A row never carries a
query, a filter, a vector, a payload or a token. Rows go into a SQLite outbox
written with the kit's `FileAuditWriter`; when `AUDIT_TLS_DIR` holds the source
certificate, a background thread delivers them to `papaia-audit` over mutual TLS
and removes a row only once it is acknowledged. Without the certificate, or while
`papaia-audit` cannot be reached, the rows wait in the outbox; a row that cannot
be stored is logged by error class and never fails the call; an outbox path the
server cannot use stops the start. In the image, the outbox belongs on the volume
`/var/lib/qdrant-mcp-rbac` (owned by the image's user, uid 999; the compose file
mounts `mcp_audit` there): `AUDIT_OUTBOX_PATH=/var/lib/qdrant-mcp-rbac/outbox.sqlite3`.
Without `AUDIT_OUTBOX_PATH` the server writes no rows and runs on its own as before.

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
    data_class.py          # collection class and route class on the data class scale
  qdrant/
    client.py              # AsyncQdrantClient factory (per-request, JWT-scoped)
    collections.py         # Thin async wrappers around Qdrant collection operations
    names.py               # Collection names that reach Qdrant as written
    meta.py                # Read/write helpers for the _collection_meta system collection
  mcp_app/                 # named `mcp_app` to avoid shadowing the installed `mcp` SDK
    server.py              # FastMCP instance + Starlette app wiring
    tools.py               # MCP tools: data tools + ACL admin tools
    operations.json        # declared operations: names, effects, input schemas
    operations.py          # loads them; checks every call against its schema
    access.py              # describe_access / check_access: the caller's own rights
    overview.py            # list_my_collections: the items of a start page list
    client_effects.py      # effects released per calling client (azp)
    middleware.py          # ASGI auth middleware: OIDC → Qdrant JWT
    fence.py               # retrieved text fenced as data, control tokens removed
    result_class.py        # data class a tool result names in _meta
    audit.py               # papaia.audit/1 rows through the kit's outbox writer
  kit.lock                 # the vendored papaia kit release and its SHA-256
  vendor/papaia-kit/       # its release wheel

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

- Python 3.12+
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
| `OIDC_JWKS_URL` | Internal address of the signing keys, used instead of the issuer's discovery (default: none) |
| `OIDC_DISCOVERY_URL` | Internal address of the discovery document (default: `{OIDC_ISSUER_URL}/.well-known/openid-configuration`) |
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
| `SEARCH_HYBRID` | Fuse dense and BM25 rankings in collections with the sparse vector `text-sparse` (default `true`) |
| `SEARCH_TEXT_FIELD` | Payload field holding the chunk text, for keyword search and reranking (default `text`) |
| `RERANK_MODEL` | Rerank model alias of the gateway; empty (default) turns reranking off |
| `RERANK_API_URL` / `RERANK_API_KEY` | Base URL of the `/rerank` route and its bearer token (default: `EMBEDDING_API_URL` / `EMBEDDING_API_KEY`) |
| `RERANK_CANDIDATES` | Candidates fetched per search for reranking, N (default 50, at most 1000); the call's `limit` is K |
| `RERANK_TIMEOUT` | Timeout of a rerank request in seconds (default 10); on timeout the search order is kept |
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
| `RBAC_UNKNOWN_CLIENT_EFFECTS` | Letters released for a client named nowhere and for a token without `azp` (default `r`); it takes effect only with one of the other client effect settings |
| `RBAC_CLIENT_EFFECTS_STRICT` | `true`: a client named nowhere gets no effect (default `false`) |
| `PERSONAL_EMBEDDING_MODEL` | Embedding model of new personal collections (default: none, no personal collection is created) |
| `PERSONAL_DATA_CLASS` | Data class recorded for a new personal collection (default `personal`) |
| `PERSONAL_CHUNK_SIZE` / `PERSONAL_CHUNK_OVERLAP` | Characters per piece of a personal document and their overlap (default 2000 / 200) |
| `RBAC_EXTRACT_URL` | Base URL of the extraction service (Apache Tika server) for files of personal documents; empty (default): no file is taken |
| `RBAC_EXTRACT_MAX_BYTES` | Largest file of a personal document in bytes, decoded (default 10485760, at most 52428800) |
| `RBAC_EXTRACT_TIMEOUT` | Seconds the extraction service may take for one file (default 60) |
| `RBAC_DEFAULT_ROUTE_CLASS` | Route class of a request without `X-Papaia-Route-Class` (default `internal`) |
| `RBAC_MAX_ROUTE_CLASS` | Highest route class a request may claim (default `professional_secret`) |
| `RBAC_FENCE_RESULTS` | Fence retrieved text (default `true`) |
| `RBAC_FENCE_FIELDS` | Payload fields holding document text, wrapped by the fence (default `text,content,page_content`) |
| `AUDIT_OUTBOX_PATH` | Absolute path of the SQLite outbox for `papaia.audit/1` rows (default: none, no rows) |
| `AUDIT_SOURCE` | Source name of the rows, the common name of the audit certificate (default `mcp-qdrant`) |
| `AUDIT_TLS_DIR` | Folder with `client.crt`, `client.key` and `ca.crt` of the source (default: none, rows wait) |
| `AUDIT_INGEST_URL` | Ingest of `papaia-audit` (default `https://papaia-audit:8443/v1/ingest`) |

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
3. As that user, call the `grant_access` tool to provision other roles, groups
   or persons:

```jsonc
// MCP tool calls
{
  "tool": "grant_access",
  "args": { "role": "data-scientist", "collection": "embeddings_v2", "access": "rw" }
}
{
  "tool": "grant_access",
  "args": { "role": "group:/finance", "collection": "reports", "access": "r" }
}
{
  "tool": "grant_access",
  "args": { "role": "user:6f1c3a52-0d8e-4b7a-9c21-5e4f0a8b7d13", "collection": "reports", "access": "r" }
}
// remove one again
{
  "tool": "revoke_access",
  "args": { "role": "group:/finance", "collection": "reports" }
}
// the grants of one holder
{
  "tool": "list_acl",
  "args": { "role": "group:/finance" }
}
```

4. Other users with the `data-scientist` role now get an `rw` JWT scoped to
   `embeddings_v2`; members of `/finance` and the one person may read `reports`.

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
| `list_collections` | (any) — returns only collections the caller can read, with their data classes |
| `list_my_collections` | (any) — the collections the caller can read, as a short list of titles |
| `get_collection_info` | `r` on the target collection |
| `search_collection` | `r` on the target collection |
| `search_collection_by_text` | `r` on the target collection |
| `scroll_collection` | `r` on the target collection |
| `list_documents` | `r` on the target collection |
| `search_my_collections` | `r` on each collection searched |
| `search_collection_by_keyword` | `r` on the target collection |
| `read_document` | `r` on the target collection |
| `outline_document` | `r` on the target collection |
| `check_quotes` | `r` on the target collection |
| `upsert_points` | `rw` on the target collection |
| `delete_points` | `rw` on the target collection |
| `upsert_documents` | `rw` on the target collection |

**Overview of one's collections.** `list_my_collections` takes no arguments and
answers `{items, total}`, the shape a `list` widget of the papaia start page
reads:

```json
{"items": [{"title": "Project files", "key": "projects"}], "total": 1}
```

- `items` holds at most ten collections the caller may read, through a grant to a
  role, a group (`group:<path>`) or the person (`user:<sub>`), or all of them
  with global manage, ordered by title. A caller without any gets an empty list.
  Grants on collections that do not exist and the personal collection are not
  listed (`list_personal_documents` covers the latter).
- `total` counts all of these collections, the ones beyond the tenth included.
- `title` is the field `title` of the collection's entry in `_collection_meta`,
  as one line of at most 200 characters, and the collection name where the entry
  has no usable one. No tool of this server sets it: whoever looks after the
  collection writes it into the entry, merged (`set_payload`) like `data_class`.
- `key` is the collection name, left out where it does not match
  `[A-Za-z0-9-]{1,64}`.
- A collection above the [route class](#data-classes) of the request is neither
  listed nor counted in `total`.

`search_collection_by_text` accepts a natural-language query, embeds it via
the configured OpenAI-compatible endpoint using the model recorded at
bootstrap time, and runs the resulting vector search. The request to the
embeddings endpoint carries the header `x-papaia-data-class` with the data class
of the collection (`data_class` of its metadata entry, `internal` without one),
so a gateway can route it accordingly.

**Hybrid search.** A collection that holds the named sparse vector
`text-sparse` next to its unnamed dense vector is searched with both rankings
fused by reciprocal rank fusion (Qdrant query API: one prefetch per vector, the
rights filter on each prefetch and on the fused query). Exact terms such as
article numbers or names are found this way even where the dense vector misses
them. Any other collection is searched by the dense vector alone, as before.
`SEARCH_HYBRID=false` turns the fusion off. Contract for the ingest:

| Item | Value |
|---|---|
| Dense vector | unnamed (default) vector, as before |
| Sparse vector name | `text-sparse` |
| Sparse vector config | `SparseVectorParams(modifier=Modifier.IDF)` (Qdrant computes the IDF part) |
| Sparse vector content | `Document(text=<chunk text>, model="qdrant/bm25")` with Qdrant's default options; Qdrant 1.15.2 or later computes the BM25 weights on the server |
| Query side | the query text as `Document(text=<query>, model="qdrant/bm25")`, so both sides tokenise alike |

**Reranking (optional).** With `RERANK_MODEL` set (an alias of the gateway, for
example LiteLLM), `search_collection_by_text` and `search_my_collections` fetch
`RERANK_CANDIDATES` candidates (at least `limit`), send their `text` with the
query to `{RERANK_API_URL}/rerank` (`{"model", "query", "documents", "top_n"}`,
answer `{"results": [{"index", "relevance_score"}]}`) and return the best `limit`
in the reranker's order, each with `rerank_score`; the answer then says
`reranked: true`. Each request carries `x-papaia-data-class` with the data class
of the collection; `search_my_collections` sends one request per data class, so
a request never carries text of another class. If the reranker is unreachable,
slow, answers an error or an unusable result, the search order is kept
(`reranked: false`) and only the class of the error is logged. Without
`RERANK_MODEL` nothing changes. `search_collection` (a vector, no query text) and
the keyword search are never reranked.

`search_my_collections(query, limit?, collections?)` searches every collection
the caller may read (global manage: every collection) in one call, never the
system collections. `collections` narrows it to a subset; a named collection
without `r` is refused, not dropped. Each collection is searched like
`search_collection_by_text`: with its own embedding model (the query is embedded
once per model and data class), vector size check, hybrid fusion and document
rights. The rankings are merged by reciprocal rank fusion, since scores of
different models and of fused and dense searches are not comparable; each hit
keeps its own `score` and names its `collection`. The answer lists the searched
`collections` and the `skipped` ones with a reason (`no_embedding_model`,
`vector_size_mismatch`, `embedding_failed`, `unavailable`), so an empty result
can be explained. A named collection that cannot be searched is refused with
that reason instead. When the query cannot be embedded for any collection, the
call fails with the endpoint's error.

Without `collections`, the caller's own personal collection is searched as well,
while personal collections are set up (`PERSONAL_EMBEDDING_MODEL`) and the
collection exists. Its name follows from the validated `sub` only, so no caller
(global manage and `RBAC_ADMIN_ROLE` included) reaches another person's; it is
read with the service token under the fixed filter `owner_sub == sub`, and
`owner_sub` is not returned. Its hits carry `personal: true`, and its name is
listed in `collections`. Its query is embedded with the class of the personal
collection (`PERSONAL_DATA_CLASS`), after the class check: when the route class
of the request does not allow that class (`class_exceeded`), the personal
collection is not searched and is listed in `skipped` with `personal: true`. It
cannot be named in `collections` (refused like every personal name).

`search_collection_by_keyword` finds chunks whose payload field `text`
(`SEARCH_TEXT_FIELD`) contains the query exactly, under the same rights
filters as a search; hits are not ranked and are paged with `next_offset`. With
a full-text index on the field every word of the query must occur in the text,
in any order (word tokenizer, lower case); without one Qdrant matches the query
as an exact substring. The index is never created on behalf of a reader: a
caller with global manage creates it with their own token on their first
keyword search of the collection (logged as `INDEX.text`), or the ingest
creates it. `phrase: true` finds the words side by side in this order only. That
needs an index made for phrases (Qdrant 1.15 or later; an index created by this
server from 0.8.0 on is); without one the call is refused with
`phrase_not_supported` instead of an empty answer that reads like "not there".
To get one, drop the payload index on the field; the next phrase search of a
caller with global manage creates it again, without a restart.

**How a text search is done** can be chosen per call, to compare the ways or to
fit a question. `mode` (`hybrid` or `dense`) and `rerank` (`false` leaves the
reranker out) apply to `search_collection_by_text`; the answer names what was
really used in `mode` and `reranked`, since a collection without keyword vectors
stays `dense` and a server without a reranker does not rerank.
`max_per_document`, there and in `search_my_collections`, limits the hits of one
document: without it a long document can take every place. The server then looks
at more candidates, so other documents move up; fewer hits than `limit` mean
that there were not more documents among them. A reranker gets the allowed
passages of every document first. With a reranker, `search_my_collections`
answers at most `RERANK_CANDIDATES` hits.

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

`read_document` reads one document (its `source`) in order, `limit` chunks
(default 20, at most 200) from `offset` (by `chunk_index`) per call. It answers
with the chunks and their payload, `total_chunks` (readable chunks of the
document) and `next_offset` (`null` after the last page). The rights of a search
apply to every chunk; a document without a readable chunk is answered
`not_found`, whether it does not exist or the caller may not see it. Chunks
without `chunk_index` are not part of a paged read.

`outline_document` lists the headings of a document in order, from the payload
field `section` the ingest writes: the heading path, the `chunk_index` it starts
at, its number of chunks and its pages. A caller reads the part it needs with
`read_document` and `offset` instead of the whole document. A document without
recorded headings is one entry. The headings are fenced like other document
text.

`check_quotes` tells whether quotations stand in a document word for word, up to
40 of 8 to 2000 characters per call. It compares text and asks no model. Case,
white space, quotation marks, dashes and markdown emphasis may differ; words,
numbers and their order may not. A number counts as a whole: `5` is not found in
`5,000`, `1.5`, `-5` or `5²`. Words left out are marked with `...` or `[...]`,
with at most 600 characters between the parts, and reported as `elided`; a
quotation of more than ten parts is refused (`invalid_input`). A quotation may
cross the borders of chunks, and the heading repeated on the pieces of a long
section does not stand in the way. The answer holds the status, the
`chunk_index` and the pages, never text, and a chunk the caller may not read
counts as absent: `not_found` does not say whether the words stand elsewhere in
the document. Both tools look at the first 5000 chunks of a document and say so
(`truncated`, `complete: false`) when it has more.

The quotations of one `check_quotes` call share a fixed amount of work, far more
than an ordinary document needs. The work is counted, not timed, so the same call
gets the same answer every time. The quotation at which it is used up and those
behind it are answered `not_checked`, and `complete` is `false`. `not_checked`
says nothing about the quotation: ask again with fewer or longer ones. The
results before it stand. One call compares the first 16 million characters of a
document; a quotation that does not stand in them is `not_checked` as well.

**Page citations.** Where the ingest records the pages of a chunk in the payload
fields `page_start` and `page_end` (counted from 1, both inclusive), the hits of the text searches
and the chunks of `read_document` carry them on the top level of the hit as well,
also when the payload is not requested.

The data tools refuse the system collections (`_rbac_acl`, `_collection_meta`)
for every caller, global manage included, reads and writes alike — use the admin
tools or bootstrap instead. `upsert_points` and `delete_points` are refused
without global manage on [identity collections](#identity-filter-per-person-and-group).

**Collection names.** A name has to reach Qdrant as written. The tools that take
a collection, and `grant_access`, refuse a name that the URL of the request would
change (`invalid_input: collection: not a collection name`): one holding `/`,
`?`, `#`, a control character or a `%` followed by two hex digits, and the names
`.` and `..`. Spaces, non-ASCII letters and a `%` that starts no escape stay
usable. `revoke_access` takes any name, so a grant stored before can be removed.

`upsert_documents(collection, documents)` writes documents given as text, for
writers without an embedding model of their own. Each document
`{id, text, payload?}` becomes one point with that id (an integer from 0 or a
UUID): the server embeds `text` with the model recorded for the collection in
`_collection_meta` (batches of 32 inputs per request), checks the vector size
recorded there, and stores the text in the payload field `text` next to
`payload`. In a collection with the sparse vector `text-sparse` the server
writes that keyword vector too, so the document takes part in hybrid search.
Every embedding request carries `x-papaia-data-class` with the
collection's data class (`data_class` of its metadata entry, `internal`
without one), so the model gateway can refuse a route that may not see it.
The answer is `{status, operation_id, count, data_class}`. Before anything is
embedded the server refuses: a caller without `rw`, system and personal
collections, an identity collection without global manage, an id that is no
point id, an empty text, `text` inside `payload`, and the rights fields of the
identity filter (`acl_users`, `acl_groups`) from a caller without global
manage. With global manage the rights fields must be lists of strings, and on
an identity collection every document needs one of them (a point without is
visible to nobody). 1 to 100 documents per call, up to 100000 characters of
text each; the endpoint error names the status only, never a text.

The declared limits: collection names and grant holders 1 to 255 characters, `limit` 1 to
1000 (`list_documents`: 1 to 10000, `read_document`: 1 to 200), a `vector` of 1 to 65536 numbers, a `query`
of 1 to 8000 characters, 1 to 10000 `points` or `point_ids` per call, point ids
as a string of at most 64 characters or an integer from 0. Numbers and booleans
must be sent as such, not as strings.

### ACL admin tools (require global manage)

| Tool | Effect |
|---|---|
| `list_acl(role?)` | Return all grants with their `holder_type`, optionally filtered by holder (`role` exactly as granted) |
| `grant_access(role, collection, access, doc_policy?)` | Idempotently upsert one grant for a role, `group:<path>` or `user:<sub>`; `m` only for `*`; marks grants on identity collections |
| `revoke_access(role, collection)` | Remove a grant (`role` exactly as granted) |
| `refresh_acl()` | Force the in-memory cache to reload |
| `set_collection_class(collection, data_class)` | Set the [data class](#data-classes) of a collection, keeping its metadata entry |

Mutations invalidate the local cache immediately; out-of-band edits to the ACL
collection (e.g. via the Qdrant API directly) become visible after at most
`RBAC_ACL_CACHE_TTL` seconds.

### Standard operations: your own rights

`describe_access` and `check_access` answer with the rights of the person in the
token, as this server enforces them (roles, groups, subject → grants →
collections). They return collection names, grant holders and rights only, never points or payloads. A
collection the person holds no grant on, one that does not exist and the system
collections look the same: absent, or not allowed.

| Tool | Answer |
|---|---|
| `describe_access()` | `{scopes, as_of}`; one scope per set of rights: `{resource_type: "collection", ids_or_pattern: [names], rights}`. With global manage also `{resource_type: "acl_grant", ids_or_pattern: "*", rights}`: the grants of every holder. A person without grants gets no scope. |
| `check_access(resources, right)` | `{results}`: for 1 to 100 resources `{type, id}` (type `collection` with the collection name, or `acl_grant` with a role, `group:<path>` or `user:<sub>`) and one right (`read`, `write`, `delete`), one `{type, id, allowed}` per asked resource, in the asked order. |

The rights follow the access level of the person's grant on a collection:

- `r`: `read` (`get_collection_info`, the searches, `scroll_collection`,
  `list_documents`).
- `rw`: `read`, `write` (`upsert_points`) and `delete` (`delete_points`).
- Global manage (`RBAC_ADMIN_ROLE` or a grant with access `m`): all three on every
  collection, and on the grants of every holder (`list_acl`, `grant_access`,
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
| `r` | `list_collections`, `list_my_collections`, `get_collection_info`, `search_collection`, `search_collection_by_text`, `scroll_collection`, `list_documents`, `search_my_collections`, `search_collection_by_keyword`, `read_document`, `outline_document`, `check_quotes`, `list_personal_documents`, `search_personal_documents`, `export_personal_documents`, `describe_access`, `check_access` |
| `w` | `upsert_points`, `upsert_documents`, `add_personal_document` |
| `d` | `delete_points`, `delete_personal_document` |
| `manage` (letter `m`) | `list_acl`, `grant_access`, `revoke_access`, `refresh_acl`, `set_collection_class`, `export_personal_data`, `erase_personal_data` |

`manage` does not include `r`, `w` or `d`: an admin client is released for
`rwdm`. The check comes before anything else, the input check included. A
refusal answers

```text
forbidden: the calling client '<azp>' is not released for effect '<effect>', which '<tool>' requires
```

and is logged as `CLIENT.deny sub=… azp=… operation=… effect=… released=…`.
It is also written as a `papaia.audit/1` row (see [Audit rows](#audit-rows))
with `result: denied`, `error_code: client_effect_denied` and the tool's
declared effect (`read`, `write`, `delete` or `check`; the format has no
`manage`). The person's grants still
apply on top: a client released for `rwd` writes only where the person may.

Where a client's effects come from, first match wins:

1. `RBAC_CLIENT_EFFECTS`: clients configured with the server, typically the
   chat client and an admin console, e.g. `librechat=rwd,admin-ui=rwdm`.
2. `RBAC_CLIENT_EFFECTS_FILE`: a file the platform renders from its confirmed
   pairings (format below).
3. Every other client, and a token without `azp`: `RBAC_UNKNOWN_CLIENT_EFFECTS`
   (default `r`, read only), or nothing at all with
   `RBAC_CLIENT_EFFECTS_STRICT=true`.

Without `RBAC_CLIENT_EFFECTS`, `RBAC_CLIENT_EFFECTS_FILE` and
`RBAC_CLIENT_EFFECTS_STRICT=true` nothing is limited, as in earlier releases,
and the server logs a warning at start. `RBAC_UNKNOWN_CLIENT_EFFECTS` set
without one of them changes nothing; the log says so. Setting only `RBAC_CLIENT_EFFECTS_STRICT=true`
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

`qdrant-mcp-rbac` is released under the [MIT license](LICENSE) — *Copyright (c) 2026 Fidonis GmbH and contributors.*

- See [`TRADEMARK.md`](TRADEMARK.md) for the trademark notice covering the name "Fidonis" and the project name `qdrant-mcp-rbac`.
- See [`THIRD_PARTY_LICENSES.md`](THIRD_PARTY_LICENSES.md) for the licenses of the third-party Python dependencies bundled with this project.
- See [`CONTRIBUTING.md`](CONTRIBUTING.md) for the *Inbound = Outbound (MIT)* rule and the list of license categories that contributions may not introduce without prior approval.

"Qdrant" is a registered trademark of Qdrant Solutions GmbH. Use of the name in this project is nominative — it describes the upstream component the server is built on and does not imply endorsement.
