# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

Release notes are generated automatically by [release-drafter](https://github.com/release-drafter/release-drafter)
based on merged pull requests; this file mirrors the published releases.

## [Unreleased]

<!-- Notable changes are collected here until the next release is cut. -->

### Added
- `list_my_collections`: the collections the caller may read as `items` of
  `title` and `key`, at most ten, with the `total`, for a list on a start page.
  The title is the field `title` of the collection's `_collection_meta` entry,
  else the collection name. A collection above the route class of the request is
  neither listed nor counted.

## [0.8.0] - 2026-12-29

A feature release. Grants, the ACL, the collections and every setting of 0.7.0
are used as they are, and there is no new setting. A client that checks the
declared operations sees two new ones and three in version 2.

### Added
- `check_quotes`: whether quotations stand in a document word for word, with the
  chunk and the pages to cite. Compares text, asks no model and returns no text.
  A number counts as a whole, and a quotation has at most ten parts around `...`.
  The work and the text of one call are limited; quotations it does not reach are
  answered `not_checked`, with `complete: false`.
- `outline_document`: the headings of a document in order (payload field
  `section`), to read a part with `read_document`. The headings are fenced like
  other document text.
- `max_per_document` for `search_collection_by_text` and
  `search_my_collections`, so a long document does not crowd out the others.
- `mode` and `rerank` for `search_collection_by_text` choose how one call is
  searched; the answer names what was used.
- `phrase` for `search_collection_by_keyword`. A full-text index this server
  creates now supports phrases; one that exists is left as it is. A dropped one
  is created again by the next phrase search of a caller with global manage.
- `list_documents` answers with `truncated`.
- A result that carries content of a collection names its data class in
  `_meta["papaia/data_class"]`: the searches, `scroll_collection`,
  `read_document`, `outline_document`, `check_quotes`, `list_documents` and the
  personal reads. The class is the one stored with the collection, the
  highest one where `search_my_collections` searched several, and
  `professional_secret` for a value off the scale. Where a collection has no
  stored class, the result names none.
- `list_collections` and `get_collection_info` name `internal` in
  `_meta["papaia/data_class"]`, whatever the classes of the collections: their
  results describe collections and carry none of their content.
  `describe_access` and `check_access`, which answer with names and rights,
  name it too.
- `upsert_points`, `delete_points`, `upsert_documents`, `grant_access`,
  `revoke_access`, `set_collection_class` and `refresh_acl` name `internal`
  there too, also for a collection without a stored class: they answer with
  status, ids, counts, classes or the grant they were given.
  `add_personal_document` and `delete_personal_document` name the class stored
  with the personal collection, `PERSONAL_DATA_CLASS` where there is none, and
  `erase_personal_data` always the latter. A client that counts a result
  without a class as the highest one no longer does so for these answers.

### Changed
- `search_collection_by_text`, `search_my_collections` and
  `search_collection_by_keyword` are operations of version 2: every new
  parameter is optional, calls without them are answered as before.
- The server builds and checks with papaia-kit 0.6.0.

## [0.7.0] - 2026-12-23

A feature release, the first after 0.5.3; the version 0.6.0 was not released
on its own and is part of it. Grants, the ACL and the collections of 0.5.x are
used as they are. Every new setting is off or keeps the former behaviour until
configured, except the fence around returned text (on by default) and hybrid
search (on by default, only for collections with the sparse vector
`text-sparse`). Two inputs are read more strictly, see `Changed`.

### Added
- Identity filter: on the collections named in `RBAC_IDENTITY_COLLECTIONS`
  (names or glob patterns) a caller without global manage only reads points
  that list the caller (`acl_users`) or one of the caller's groups
  (`acl_groups`), and cannot write them. Grants on such a collection carry the
  marker `identity_filter` in their `doc_policy`
  (`RBAC_IDENTITY_USER_FIELD`, `RBAC_IDENTITY_USER_CLAIM`,
  `RBAC_IDENTITY_GROUP_FIELD`, `RBAC_IDENTITY_GROUP_DENYLIST`) (#94).
- `OIDC_ROLE_SOURCE` (`both` by default, `realm` or `client`) and
  `OIDC_ROLE_CLIENTS` choose the roles of the token that count;
  `OIDC_GROUPS_CLAIM` names the claim with the groups (#95).
- Data class per collection: the field `data_class` of the collection's entry
  in `_collection_meta`, on the scale of the papaia kit (`public` to
  `professional_secret`). A collection without it is `internal`; a value off
  the scale counts as `professional_secret`. `search_collection`,
  `search_collection_by_text`, `scroll_collection` and `list_documents` refuse
  a collection above the route class of the request (`class_exceeded`, naming
  both classes), global manage included. The route class is the header
  `X-Papaia-Route-Class`, else `RBAC_DEFAULT_ROUTE_CLASS` (default `internal`);
  a value off the scale counts as `public`, and `RBAC_MAX_ROUTE_CLASS` caps it.
  The text search sends the class to the embedding endpoint in the header
  `x-papaia-data-class` (#110).
- `set_collection_class(collection, data_class)` (global manage) sets the class,
  merging it into the metadata entry.
- Fenced results: the searches and `scroll_collection` wrap the text fields of
  every hit (`RBAC_FENCE_FIELDS`) in a random marker per request, named in the
  field `fence`, and remove chat template control tokens and marker look-alikes
  from every returned string and payload key. Their descriptions say that
  fenced text is data.
  `RBAC_FENCE_RESULTS=false` turns it off (#111).
- `papaia.audit/1` rows for every read of stored content (with the hit count),
  every refused tool call and every `grant_access`, `revoke_access` and
  `set_collection_class`, without query, filter or content. They go into a
  SQLite outbox (`AUDIT_OUTBOX_PATH`, the image's volume
  `/var/lib/qdrant-mcp-rbac`) and are delivered to `papaia-audit` with the
  certificate in `AUDIT_TLS_DIR` (source `mcp-qdrant`, `AUDIT_SOURCE`).
  Holders and collections are encoded reversibly in the object ids, also where
  a name looks like a token value (#112, #121).
- Grants for groups (`group:<path>`) and persons (`user:<sub>`) next to roles,
  marked with `doc_policy.holder`; `list_acl` and `grant_access` answer with a
  derived `holder_type` (#113).
- `search_my_collections`: one text query over every collection the caller may
  read, the caller's own personal collection included, merged by reciprocal
  rank fusion; a collection whose query cannot be embedded is listed in
  `skipped` (#109, #125).
- Optional reranking of the text searches (`RERANK_MODEL`,
  `RERANK_CANDIDATES`, `RERANK_API_URL`); without an answer the search order
  is kept (#115).
- `read_document` reads one document in order, paged, and hits carry
  `page_start` / `page_end` for citations (#116).
- Hybrid search with rank fusion on collections with the sparse vector
  `text-sparse` (`SEARCH_HYBRID`), and the exact keyword search
  `search_collection_by_keyword` (`SEARCH_TEXT_FIELD`) (#114).
- `OIDC_JWKS_URL` / `OIDC_DISCOVERY_URL` for an internal address of the
  signing keys (#122).
- `upsert_documents` writes documents as text, embedded on the server with the
  collection's model and class; a hybrid collection gets the keyword vector
  too (#118).
- Personal collections keyed on the token subject (`PERSONAL_EMBEDDING_MODEL`,
  `PERSONAL_DATA_CLASS`, `PERSONAL_CHUNK_SIZE`, `PERSONAL_CHUNK_OVERLAP`):
  `add_personal_document`, `list_personal_documents`,
  `search_personal_documents`, `export_personal_documents`,
  `delete_personal_document`, and for global manage `export_personal_data`
  and `erase_personal_data` (#117). `metadata` of a document holds at most
  16384 bytes as JSON.
- `add_personal_document` takes a PDF, DOCX, ODT, text or Markdown file,
  extracted on the server through Apache Tika (`RBAC_EXTRACT_URL`,
  `RBAC_EXTRACT_MAX_BYTES`, `RBAC_EXTRACT_TIMEOUT`); without
  `RBAC_EXTRACT_URL` files are refused.
- Tools per calling client: each tool needs one client effect (`r`, `w`, `d`,
  `manage`), and the calling client (`azp`) may use only the effects released
  for it (`RBAC_CLIENT_EFFECTS`, `RBAC_CLIENT_EFFECTS_FILE`,
  `RBAC_UNKNOWN_CLIENT_EFFECTS`, `RBAC_CLIENT_EFFECTS_STRICT`). Without these
  settings nothing changes (#126).
- The papaia kit 0.4.0, vendored with its SHA-256 (`src/kit.lock`).

### Changed
- `grant_access` refuses `access: "m"` for a collection other than `*`, as
  such a grant always meant global manage. Stored grants of that kind keep
  working and are logged when the ACL loads (#95).
- An entry of the ACL collection with a field other than `role`, `collection`,
  `access` and `doc_policy` is skipped as malformed; 0.5.x ignored such
  fields. Check entries written by other tools before the upgrade.
- Python 3.12 is the minimum (the papaia kit requires it); the image already
  ran 3.12.
- `list_collections` adds `data_classes` and `route_class`;
  `get_collection_info` adds `data_class`. `describe_access` is unchanged.
- Payloads returned by the searches and `scroll_collection` are fenced by
  default, so their `text` fields carry the marker lines.
- The data tools refuse the system collections (ACL grants, metadata) for reads
  as well, global manage included; `list_acl` shows the grants.
- Every tool that takes a collection, and `grant_access`, refuse a name the URL
  of the Qdrant request would change (`/`, `?`, `#`, control characters, `%` with
  two hex digits, `.` and `..`). Such a name reached another collection than the
  one checked.
- A write refused on a system or identity collection leaves an audit row.
- The demo bootstrap merges the metadata entry instead of replacing it, so a
  re-run keeps the data class.
- The license workflow is read-only and no longer pushes a refreshed
  `THIRD_PARTY_LICENSES.md` to a branch of its own after a push to `main`.
  It pins uv 0.13.6 and pip-licenses 5.5.5, fails a pull request whose
  `THIRD_PARTY_LICENSES.md` differs from the list
  `scripts/third-party-licenses.sh` generates, and also runs on pull requests
  into `releases/**`.

### Security
- docutils 0.23.2 replaces 0.22.4, which is affected by CVE-2026-144963 (TeX
  injection in the LaTeX writer, high) and CVE-2026-144966 (XSS in the HTML
  writers, medium). It is a transitive dependency (through `rich-rst`).

### Notes
- After a rollback to 0.5.x, grants carrying the identity marker are skipped,
  so an identity collection serves nothing instead of everything.
- After a rollback to 0.5.x, group and person grants are skipped, not read as
  role names.
- A rollback to 0.5.x drops the protection of personal collections, data classes
  and client effects: global manage can list and read personal collections with
  the generic tools, and classified collections are served. Export or erase the
  personal collections before going back.

## [0.5.3] - 2026-12-16

### Security
- The image raises `login.defs` and `passwd` to exactly 1:4.17.5-0+deb13u1
  (CVE-2026-150246, HIGH; DSA-6714-1). Debian replaced the version pinned
  before in its archive, so 0.5.2 can no longer be built from its source.
- Nothing else changes: the base digest, the dependencies and the other
  package upgrades stay as in 0.5.2.

## [0.5.2] - 2026-12-12

### Security
- The image raises `libc6` and `libc-bin` to exactly 2.41-12+deb13u6, the
  fixed glibc of Debian 13: CVE-2026-136270 (HIGH) and CVE-2026-84243,
  CVE-2026-115819, CVE-2026-121757, CVE-2026-121758, CVE-2026-124024,
  CVE-2026-100290 and CVE-2026-126765 (MEDIUM and LOW).
- The image raises `login.defs` and `passwd` to exactly 1:4.17.4-2+deb13u1
  (CVE-2026-135901, LOW).
- The pinned `python:3.12-slim` base carries 2.41-12+deb13u5 and 1:4.17.4-2,
  and no rebuilt base image exists yet. Nothing else changes: the base
  digest, the dependencies and the OpenSSL and `libzstd1` upgrades stay as
  in 0.5.1.

## [0.5.1] - 2026-12-04

### Security
- The image raises `libssl3t64`, `openssl` and `openssl-provider-legacy` to
  exactly 3.5.10-1~deb13u1 (CVE-2026-107494 and CVE-2026-124709, HIGH;
  DSA-6682-1), the fixed OpenSSL of Debian 13. The `python:3.12-slim` base
  carries 3.5.9-1~deb13u1 and no rebuilt base image exists yet.
- Both stages of the image now pin `python:3.12-slim` by the digest of its
  image index (`sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016`), the index the
  tag pointed to on 2026-12-04, so a rebuild of this release starts from the
  same base. The dependencies and the `libzstd1` upgrade stay as in 0.5.0.

## [0.5.0] - 2026-11-30

### Added
- `describe_access` and `check_access`, the standard operations of the catalog
  entry `qdrant.collections`: the caller's own rights as this server enforces
  them, with collection names, role names and rights only, never points or
  payloads. A grant `r` gives `read` on its collection, `rw` gives `read`,
  `write` and `delete`, and global manage (`RBAC_ADMIN_ROLE` or a grant `m`)
  gives all three on every collection and on the grants of every role
  (`acl_grant`). `describe_access` answers `{scopes, as_of}` with one scope per
  set of rights; `check_access` answers one right on up to 100 resources
  (`collection` or `acl_grant`) as `{results}` in the asked order. A collection
  without a grant, one that does not exist and a system collection are all
  absent, or not allowed.
- `src/mcp_app/operations.json`: the 14 operations as papaia declares them for
  this server (`exposes.v1`). `tools/list` reports exactly their input schemas
  and the output schema `{type: object}`, tool annotations follow the declared
  effect and retry class, and every call is checked against its schema before
  Qdrant is called (`invalid_input: <field>: <rule>`, without the value).
  The project context for contributors describes how to regenerate the file
  from the declaration.

### Changed
- A person whose roles carry no grant is no longer refused with HTTP 403
  `no_mapped_roles`. The request is authenticated: `list_collections` returns
  an empty list, every other tool answers `forbidden`, `describe_access`
  answers no scope and `check_access` not allowed.
- Input outside the declared schemas is refused instead of being converted or
  passed on: numbers and booleans sent as strings (for example
  `"limit": "10"`, `"with_payload": "false"` or a vector of strings), a
  collection name that is empty or longer than 255 characters, a role longer
  than 255 characters, an empty `role` filter of `list_acl` (it matched no
  grant before), a `vector` of more than 65536 numbers, a `query` of
  more than 8000 characters, more than 10000 `points` or `point_ids`, a point
  id that is a negative number or a string longer than 64 characters, and a
  `doc_policy` with more than 100 conditions or 1000 values per condition.
  The parameter names and the required parameters of the twelve tools are
  unchanged.
- Calls the tools refused before are refused with `invalid_input` now, for
  example `invalid_input: limit: maximum` instead of `limit must be between 1
  and 1000`. This covers a `limit` out of range, an empty `vector`, `points`
  or `point_ids`, an empty role or collection of `grant_access` and
  `revoke_access`, an invalid `access` or `doc_policy`, missing required
  arguments and arguments the tool does not know.
- `null` for an optional argument counts as left out; `null` for `limit` or
  `with_payload` was refused before.
- The image runs as uid and gid 999 named as numbers, the same user as
  before (hadolint DL3066).
- fastmcp (at least 3.4.10) and jsonschema (at least 4.26.0) are direct
  dependencies. Both versions were locked before; the installed packages are
  unchanged.

### Fixed
- `tools/list` reported input schemas derived from the Python signatures,
  which differ from the catalog declaration (no limits or length bounds,
  defaults and descriptions instead), and no tool annotations, so a client
  that compares the tools with the catalog could not match them.

## [0.4.3] - 2026-11-30

### Security
- The image is built on the current `python:3.12-slim` (Debian 13.8), which
  carries the fixed zlib1g (CVE-2026-85091, high), and raises libzstd1 to the
  Debian security version 1.5.7+dfsg-1+deb13u1 (CVE-2026-124851, high). The
  0.4.2 image carries both findings. No other package is added or upgraded;
  the Python dependencies, the tools and the configuration are unchanged.

## [0.4.2] - 2026-11-15

### Changed
- Dependency updates: opentelemetry-api 1.45.2, dnspython 2.9.2, and the
  GitHub Actions group (cosign-installer 4.1.3, docker/login-action 4.8.0)
  (#82, #84, #85). The tools and the configuration are unchanged.
- `THIRD_PARTY_LICENSES.md` lists only the runtime dependencies of the server,
  as its header states. It had also listed the development tools (pytest, ruff,
  mypy and their dependencies).

### Fixed
- The license check scans only the runtime dependencies. It had also scanned
  the development tools, because `uv run` installed them again after the sync.
  It now recognizes the long license names that Python packages declare (for
  example "GNU General Public License v3 (GPLv3)"), and a package that offers
  several licenses passes when at least one of them is permissive (#83).

## [0.4.1] - 2026-11-07

### Security
- Authlib 1.9.1 replaces 1.7.2, which is affected by CVE-2026-96760 (signature
  verification bypass, critical) (#78).
- certifi 2026.10.19 replaces 2026.4.22, which bundles the compromised emSign
  root CAs (GHSA-6q48-6c7w-9gw2) (#74).

### Changed
- Dependency updates: fastmcp 3.4.10 (from 3.2.4; it brings `fastmcp-slim` and
  no longer needs `importlib_metadata` and `zipp`), mcp 1.30.0, joserfc 1.7.6,
  opentelemetry-api 1.45.1, dnspython 2.9.0, and the GitHub Actions group
  (#73, #75, #76, #77, #79, #80). The tools and the configuration are unchanged.
- `THIRD_PARTY_LICENSES.md` is refreshed for these versions.

## [0.4.0] - 2026-10-11

### Changed
- OIDC bearer-token validation and Qdrant token minting use PyJWT instead of
  python-jose (#62). python-jose, ecdsa, rsa, pyasn1 and six leave the
  dependency set; PyJWT becomes a direct dependency (`pyjwt[crypto]>=2.9`).
- A token without an `exp` or an `aud` claim is now rejected. Both were accepted
  before; tokens issued by Keycloak always carry them. `iat` is still not
  checked, so clock skew against the identity provider does not reject fresh
  tokens.
- PyJWT warns when `QDRANT_JWT_SECRET` is shorter than 32 bytes. The placeholder
  in the `.env.example` files is shorter; use a longer secret.
- Dependency updates: PyJWT 2.15.0, cryptography 50.0.0, mcp 1.28.1,
  joserfc 1.6.8, h2 4.4.1, anyio 4.14.2, urllib3 2.8.0, pydantic-settings 2.14.2,
  and the GitHub Actions group.
- The `THIRD_PARTY_LICENSES.md` refresh opens a pull request instead of pushing
  to `main`, which the branch ruleset rejects (#70).

### Fixed
- Publishing to the MCP registry no longer fails with "OCI packages must not
  have 'version' field" (#48).

### Added
- Tests for OIDC token validation and Qdrant token minting, using an in-process
  JWKS instead of an identity provider (#69).
- A project context and architecture overview for contributors (#50);
  `mypy --strict` passes and is checked in CI (#51).

## [0.3.0] - 2026-06-16

### Added
- `scroll_collection` — pages through raw points with a `next_offset` cursor;
  supports optional `query_filter` and `limit`
- `list_documents` — deduplicated document inventory via Qdrant faceting on the
  `source` payload field; returns one entry per document with chunk count
- Bootstrap (`vectorize.py`) creates keyword payload index on `source` at
  ingest time; server self-heals a missing index on first `list_documents` call

### Fixed
- Agent hallucination of document names (#10): system prompt now directs the
  LLM to use `list_documents` for inventory questions and forbids fabricating
  document names

[Unreleased]: https://github.com/Fidonis/qdrant-mcp-rbac/compare/v0.8.0...main
[0.8.0]: https://github.com/Fidonis/qdrant-mcp-rbac/compare/v0.7.0...v0.8.0
[0.7.0]: https://github.com/Fidonis/qdrant-mcp-rbac/compare/v0.5.3...v0.7.0
[0.5.3]: https://github.com/Fidonis/qdrant-mcp-rbac/compare/v0.5.2...v0.5.3
[0.5.2]: https://github.com/Fidonis/qdrant-mcp-rbac/compare/v0.5.1...v0.5.2
[0.5.1]: https://github.com/Fidonis/qdrant-mcp-rbac/compare/v0.5.0...v0.5.1
[0.5.0]: https://github.com/Fidonis/qdrant-mcp-rbac/compare/v0.4.3...v0.5.0
[0.4.3]: https://github.com/Fidonis/qdrant-mcp-rbac/compare/v0.4.2...v0.4.3
[0.4.2]: https://github.com/Fidonis/qdrant-mcp-rbac/compare/v0.4.1...v0.4.2
[0.4.1]: https://github.com/Fidonis/qdrant-mcp-rbac/compare/v0.4.0...v0.4.1
[0.4.0]: https://github.com/Fidonis/qdrant-mcp-rbac/compare/v0.3.0...v0.4.0
[0.3.0]: https://github.com/Fidonis/qdrant-mcp-rbac/compare/v0.2.0...v0.3.0
