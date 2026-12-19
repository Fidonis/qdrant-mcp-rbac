"""``papaia.audit/1`` rows for reads of collections and changes of rights.

The server writes one row per read of stored content (searches, scroll,
document list), per refusal of such a read for its data class, and per change
of a grant or of a collection's data class. A row names who acted, the
operation, the collection, the result, the data class and, for reads, the
number of hits. It never carries a query, a filter, a vector, a payload or a
token.

Rows go into a SQLite outbox (``AUDIT_OUTBOX_PATH``) through the kit's
``FileAuditWriter``, each in a transaction of its own right after the effect.
A background thread delivers the outbox to ``papaia-audit`` over mutual TLS
with the source certificate in ``AUDIT_TLS_DIR`` (``client.crt``,
``client.key``, ``ca.crt``) and removes a row only once it is acknowledged;
while the certificate is missing or ``papaia-audit`` cannot be reached the rows
wait. Without ``AUDIT_OUTBOX_PATH`` no row is written, so the server runs on
its own as before.

Recording never fails the call it records: a row that cannot be stored is
logged with the class of the error only.
"""
from __future__ import annotations

import asyncio
import logging
import re
import threading
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

from papaia_kit.audit import AUDIT_FORMAT
from papaia_kit.audit.transport import HttpsIngestTransport, IngestError
from papaia_kit.audit.writer import FileAuditWriter
from papaia_kit.correlation import accept_correlation_id, new_correlation_id

from auth.models import OIDCClaims
from config import Settings

logger = logging.getLogger(__name__)

CATALOG_ID = "qdrant.collections"
CLIENT_FILES = ("client.crt", "client.key", "ca.crt")

Result = Literal["allowed", "denied", "error"]
Effect = Literal["read", "write", "delete", "check"]

# Values the schema admits as an object id and a client id; anything else is
# left out of the row rather than rejected with it.
_OBJECT_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/@+-]{0,255}")
_CLIENT_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,127}")
# Keycloak names the user of a client's service account like this.
_SERVICE_ACCOUNT_PREFIX = "service-account-"
# azp is required in an operation row; a token without it is named so.
UNKNOWN_CLIENT = "unknown"


def timestamp(moment: datetime | None = None) -> str:
    """UTC with milliseconds, the form papaia.audit/1 requires."""
    moment = (moment or datetime.now(UTC)).astimezone(UTC)
    return moment.strftime("%Y-%m-%dT%H:%M:%S.") + f"{moment.microsecond // 1000:03d}Z"


def object_ref(kind: str, value: str) -> dict[str, str] | None:
    """``{type, id}`` when ``value`` fits the schema's id rule, else ``None``."""
    return {"type": kind, "id": value} if _OBJECT_ID.fullmatch(value) else None


def correlation_id(value: str | None) -> str:
    """The caller's correlation id when it is a valid one, else a new one."""
    return new_correlation_id() if value is None else accept_correlation_id(value)


def build_row(
    *,
    writer: str,
    claims: OIDCClaims,
    correlation: str,
    operation: str,
    effect: Effect,
    result: Result,
    ref: Mapping[str, str] | None = None,
    data_class: str | None = None,
    count: int | None = None,
    error_code: str | None = None,
) -> dict[str, Any]:
    """The server's row of one operation."""
    azp = claims.azp if claims.azp and _CLIENT_ID.fullmatch(claims.azp) else UNKNOWN_CLIENT
    service = bool(
        claims.preferred_username
        and claims.preferred_username.startswith(_SERVICE_ACCOUNT_PREFIX)
    )
    row: dict[str, Any] = {
        "format": AUDIT_FORMAT,
        "time": timestamp(),
        "correlation_id": correlation,
        "writer": writer,
        "result": result,
        "event": "operation",
        "role": "server",
        "sub": claims.sub,
        "identity_kind": "service" if service else "person",
        "service_account": azp if service else None,
        "azp": azp,
        "catalog_id": CATALOG_ID,
        "operation": operation,
        "effect": effect,
    }
    if ref is not None:
        row["object_ref"] = dict(ref)
    if data_class is not None:
        row["data_class"] = data_class
    if count is not None:
        row["detail"] = {"count": count}
    if error_code is not None:
        row["error_code"] = error_code
    return row


class _RecordOnly:
    """Transport of the recording writer: it records, the delivery thread sends."""

    def send(self, body: bytes) -> bytes:
        raise IngestError("unreachable", "record_only")


@dataclass
class Delivery:
    thread: threading.Thread
    stop_event: threading.Event

    def stop(self, timeout: float = 15.0) -> None:
        self.stop_event.set()
        self.thread.join(timeout)


class AuditLog:
    """The outbox of this server, or nothing when no outbox is configured."""

    def __init__(self, settings: Settings) -> None:
        self.writer = settings.audit_source
        self._path = Path(settings.audit_outbox_path) if settings.audit_outbox_path else None
        self._settings = settings
        self._outbox: FileAuditWriter | None = None
        self._lock = threading.Lock()
        self.delivery: Delivery | None = None

    @property
    def enabled(self) -> bool:
        return self._path is not None

    def _writer(self) -> FileAuditWriter:
        with self._lock:
            if self._outbox is None:
                assert self._path is not None
                self._outbox = FileAuditWriter(self._path, _RecordOnly(), source=self.writer)
            return self._outbox

    def open(self) -> None:
        """Open the outbox now, so a path the server cannot use stops the start.

        Rows are records: a misconfigured outbox must be loud at start, not
        lose every row quietly afterwards.
        """
        if self._path is not None:
            self._writer()

    def record_sync(self, row: Mapping[str, Any]) -> None:
        """Store one row; never raises."""
        if self._path is None:
            return
        try:
            self._writer().record(row)
        except Exception as exc:  # the call it records has happened; see the module docstring
            logger.error("papaia.audit/1 row not written (%s)", type(exc).__name__)

    async def record(self, row: Mapping[str, Any]) -> None:
        if self._path is None:
            return
        await asyncio.to_thread(self.record_sync, row)

    def start_delivery(self, *, idle_interval: float = 1.0) -> Delivery | None:
        """Start the delivery thread when the outbox and the source certificate exist."""
        if self._path is None or self.delivery is not None:
            return self.delivery
        folder = self._settings.audit_tls_dir
        files = [Path(folder) / name for name in CLIENT_FILES] if folder else []
        if not files or not all(f.is_file() for f in files):
            logger.warning(
                "papaia-audit delivery off: no source certificate in AUDIT_TLS_DIR; "
                "audit rows wait in the outbox"
            )
            return None
        try:
            transport = HttpsIngestTransport(
                cert_file=files[0],
                key_file=files[1],
                ca_file=files[2],
                url=self._settings.audit_ingest_url,
            )
            writer = FileAuditWriter(
                self._path, transport, idle_interval=idle_interval, source=self.writer
            )
        except Exception as exc:  # a broken certificate must not stop the server
            logger.error("papaia-audit delivery not usable (%s)", type(exc).__name__)
            return None
        stop_event = threading.Event()
        thread = threading.Thread(
            target=writer.run, args=(stop_event,), name="papaia-audit-delivery", daemon=True
        )
        thread.start()
        self.delivery = Delivery(thread=thread, stop_event=stop_event)
        return self.delivery
