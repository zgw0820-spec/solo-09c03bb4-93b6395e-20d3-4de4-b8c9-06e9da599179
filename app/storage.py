"""Storage and domain logic for the video preservation service.

Layout under ``DATA_DIR``::

    ring/seg-000000000001.bin      # circular recording area (newest N)
    preserve/seg-000000000001.bin   # exclusive preserved files (detached on
                                     # rotation / same-number re-upload)
    tmp/                             # upload / export temp files
    state.db                         # SQLite metadata

The recording ring and the preservation store are independent: rotating a
segment out of ``ring/`` never touches the bytes of an accepted order, so
orders remain retrievable forever (within the configured volume).

Preservation shares bytes with the recording ring instead of copying them.
When an order is accepted (or a pending segment arrives), the ring file is
registered as the preserved copy in place (``shared=1``) - no second disk
write. Only when the ring would discard or overwrite those bytes (rotation or
a same-sequence re-upload) is the file atomically moved into ``preserve/``
(a rename, still no rewrite). Legacy volumes that already contain independent
copies keep working unchanged.

Quota is counted as the number of DISTINCT segment sequence numbers covered by
all accepted orders. Overlapping order windows share a segment and therefore
pay the quota only once. Two byte counters are reported:

* ``preserved_bytes_written`` - bytes physically written into ``preserve/``
  by preservation (legacy copies count; shared/moved bytes do not).
* ``preserved_bytes_extra`` - bytes preservation currently occupies on its
  own (exclusive preserve files, including legacy copies); shared ring files
  count as zero.
"""
from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import tempfile
import threading
import uuid
import zipfile
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

from . import config


# --------------------------------------------------------------------------- #
# Domain errors (mapped to HTTP responses by app.main)
# --------------------------------------------------------------------------- #
class StoreError(Exception):
    """Base class for store-level rejections."""


class InvalidAnchor(StoreError):
    def __init__(self, anchor_seq: int, half: int):
        self.anchor_seq = anchor_seq
        self.half = half
        super().__init__(
            f"anchor_seq={anchor_seq} is too small: a preservation window of "
            f"+/-{half} needs anchor_seq >= {half + 1}"
        )


class MissingSegments(StoreError):
    """One or more already-recorded window segments are gone from both the
    recording ring and the preservation store."""

    def __init__(self, missing_seqs: list[int], window: list[int], latest_seq: int | None):
        self.missing_seqs = missing_seqs
        self.window = window
        self.latest_seq = latest_seq
        super().__init__(
            "whole preservation order rejected: recorded segments missing "
            f"(rotated out of the ring and not covered by an earlier order): "
            f"{missing_seqs}"
        )


class QuotaExceeded(StoreError):
    def __init__(
        self,
        *,
        limit: int,
        used: int,
        window: list[int],
        new_unique: list[int],
        would_use: int,
    ):
        self.limit = limit
        self.used = used
        self.window = window
        self.new_unique = new_unique
        self.would_use = would_use
        super().__init__(
            f"preservation quota exceeded: {used}/{limit} segments used, "
            f"this order adds {len(new_unique)} new unique segment(s) -> "
            f"{would_use}/{limit}; order rejected in full"
        )


class OrderNotFound(StoreError):
    def __init__(self, order_id: str):
        self.order_id = order_id
        super().__init__(f"preservation order not found: {order_id}")


class OrderNotReady(StoreError):
    def __init__(self, order_id: str, pending_seqs: list[int]):
        self.order_id = order_id
        self.pending_seqs = pending_seqs
        super().__init__(
            f"order {order_id} is not ready for download; "
            f"segments not yet preserved: {pending_seqs}"
        )


# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #
def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def segment_filename(seq: int) -> str:
    return f"seg-{seq:012d}.bin"


def window_for(anchor_seq: int, half: int = config.WINDOW_HALF) -> list[int]:
    return [anchor_seq + offset for offset in range(-half, half + 1)]


# --------------------------------------------------------------------------- #
# Store
# --------------------------------------------------------------------------- #
class ArchiveStore:
    """Thread-safe metadata + file store.

    A single SQLite connection is serialised by ``_lock``; every mutation runs
    in an explicit ``BEGIN IMMEDIATE`` transaction with rollback on error.
    FastAPI sync route handlers run in a thread pool and the async upload
    handler offloads the commit to a worker thread, so the lock keeps every
    state transition atomic.
    """

    def __init__(self, db_path: Path | None = None) -> None:
        config.ensure_dirs()
        self._lock = threading.RLock()
        self.db_path = db_path or config.DB_PATH
        self.conn = sqlite3.connect(
            str(self.db_path), check_same_thread=False, isolation_level=None
        )
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute("PRAGMA busy_timeout=10000")
        self._init_schema()

    def close(self) -> None:
        with self._lock:
            self.conn.close()

    @contextmanager
    def _tx(self) -> Iterator[None]:
        """Explicit write transaction (autocommit connection)."""
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            yield
            self.conn.execute("COMMIT")
        except Exception:
            self.conn.execute("ROLLBACK")
            raise

    # -- schema / meta ----------------------------------------------------- #
    def _init_schema(self) -> None:
        with self._lock:
            self.conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS meta (
                    key   TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                );

                -- Segments currently present in the circular recording ring.
                CREATE TABLE IF NOT EXISTS segments (
                    seq         INTEGER PRIMARY KEY,
                    size        INTEGER NOT NULL,
                    sha256      TEXT NOT NULL,
                    ingested_at TEXT NOT NULL
                );

                -- One preserved byte source per sequence covered by accepted
                -- orders. ``shared=1`` means the bytes are the live ring file
                -- at ``path`` (no extra copy); ``shared=0`` means an
                -- independent file in preserve/ (legacy copies or files moved
                -- out of the ring on rotation / overwrite).
                CREATE TABLE IF NOT EXISTS preserved_segments (
                    seq          INTEGER PRIMARY KEY,
                    size         INTEGER NOT NULL,
                    sha256       TEXT NOT NULL,
                    path         TEXT NOT NULL,
                    preserved_at TEXT NOT NULL,
                    shared       INTEGER NOT NULL DEFAULT 0,
                    bytes_written INTEGER NOT NULL DEFAULT 0
                );

                CREATE TABLE IF NOT EXISTS orders (
                    id           TEXT PRIMARY KEY,
                    anchor_seq   INTEGER NOT NULL UNIQUE,
                    status       TEXT NOT NULL CHECK (status IN ('accepted', 'complete')),
                    created_at   TEXT NOT NULL,
                    completed_at TEXT
                );

                CREATE TABLE IF NOT EXISTS order_segments (
                    order_id TEXT NOT NULL,
                    seq      INTEGER NOT NULL,
                    offset_  INTEGER NOT NULL,
                    PRIMARY KEY (order_id, seq)
                ) WITHOUT ROWID;

                CREATE INDEX IF NOT EXISTS idx_order_segments_seq
                    ON order_segments(seq);
                """
            )
            self._migrate_schema()

    def _migrate_schema(self) -> None:
        """Bring legacy volumes (pre-shared-byte schema) up to date.

        Old volumes kept an independent copy in preserve/ per covered
        sequence; those become ``shared=0`` / ``bytes_written=size`` legacy
        records and remain fully usable.
        """
        cols = {
            row["name"]
            for row in self.conn.execute("PRAGMA table_info(preserved_segments)")
        }
        if "shared" not in cols:
            self.conn.execute(
                "ALTER TABLE preserved_segments "
                "ADD COLUMN shared INTEGER NOT NULL DEFAULT 0"
            )
        if "bytes_written" not in cols:
            self.conn.execute(
                "ALTER TABLE preserved_segments "
                "ADD COLUMN bytes_written INTEGER NOT NULL DEFAULT 0"
            )
            # Every pre-existing row was a real independent copy.
            self.conn.execute(
                "UPDATE preserved_segments SET bytes_written = size"
            )

    def _meta_get_int(self, key: str) -> int | None:
        row = self.conn.execute(
            "SELECT value FROM meta WHERE key = ?", (key,)
        ).fetchone()
        return int(row["value"]) if row is not None else None

    def _meta_set(self, key: str, value: Any) -> None:
        self.conn.execute(
            "INSERT INTO meta(key, value) VALUES(?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, str(value)),
        )

    # -- path helpers ------------------------------------------------------ #
    @staticmethod
    def ring_path(seq: int) -> Path:
        return config.RING_DIR / segment_filename(seq)

    @staticmethod
    def preserve_path(seq: int) -> Path:
        return config.PRESERVE_DIR / segment_filename(seq)

    def raw_bytes_path(self, seq: int) -> Path | None:
        """Return the best available on-disk path for a segment's bytes.

        A preserved source (shared ring file or exclusive preserve file) wins
        because it is immutable; the ring file is the fallback while present.
        """
        with self._lock:
            row = self.conn.execute(
                "SELECT path FROM preserved_segments WHERE seq = ?", (seq,)
            ).fetchone()
        if row is not None:
            preserved = Path(row["path"])
            if preserved.is_file():
                return preserved
        ring = self.ring_path(seq)
        if ring.is_file():
            return ring
        return None

    # -- ingestion --------------------------------------------------------- #
    def commit_upload(
        self, seq: int, tmp_path: Path, size: int, sha256: str
    ) -> dict[str, Any]:
        """Publish a streamed upload: move into the ring, register pending
        preservation against the same ring file, rotate the ring, refresh
        order statuses."""
        if seq < 1:
            raise StoreError(f"segment seq must be >= 1, got {seq}")
        tmp_path = Path(tmp_path)
        with self._lock:
            # Bytes already preserved must survive a same-number re-upload:
            # detach the old ring file into preserve/ (rename, no rewrite)
            # before the new upload replaces it. Committed separately so the
            # old order stays retrievable even if the upload later fails.
            # Do the same for every preserved ring file this upload rotates
            # away (renames are not transactional).
            latest = self._meta_get_int("latest_seq")
            next_latest = seq if latest is None else max(latest, seq)
            cutoff = next_latest - config.RING_KEEP_SEGMENTS
            evict_seqs = [
                row["seq"]
                for row in self.conn.execute(
                    "SELECT seq FROM segments WHERE seq <= ? ORDER BY seq",
                    (cutoff,),
                ).fetchall()
            ] if cutoff >= 0 else []
            with self._tx():
                try:
                    self._detach_shared_locked(seq)
                    for old_seq in evict_seqs:
                        self._detach_shared_locked(old_seq)
                except OSError as exc:
                    # Could not move preserved bytes out of the ring: abort
                    # before anything can overwrite/delete them.
                    raise StoreError(
                        f"cannot detach preserved segment before upload: {exc}"
                    ) from exc

            with self._tx():
                ring_target = self.ring_path(seq)
                try:
                    os.replace(tmp_path, ring_target)
                except OSError:
                    tmp_path.unlink(missing_ok=True)
                    raise

                ts = now_iso()
                self.conn.execute(
                    "INSERT INTO segments(seq, size, sha256, ingested_at) "
                    "VALUES(?, ?, ?, ?) "
                    "ON CONFLICT(seq) DO UPDATE SET size = excluded.size, "
                    "sha256 = excluded.sha256, ingested_at = excluded.ingested_at",
                    (seq, size, sha256, ts),
                )

                previous_latest = self._meta_get_int("latest_seq")
                latest_seq = seq if previous_latest is None else max(
                    previous_latest, seq
                )
                self._meta_set("latest_seq", latest_seq)

                # A just-arrived segment covered by a waiting order is
                # preserved by registering the ring file in place: zero extra
                # disk writes. Rotation / re-upload later detaches it.
                shared: list[int] = []
                covered = self.conn.execute(
                    "SELECT 1 FROM order_segments WHERE seq = ? LIMIT 1", (seq,)
                ).fetchone()
                if covered is not None and self._register_shared_locked(
                    seq, expected_sha=sha256
                ):
                    shared.append(seq)

                # Circular retention: drop ring segments at or below the cutoff.
                # Preserved shared files were detached above.
                evicted: list[int] = []
                if cutoff >= 0:
                    old_rows = self.conn.execute(
                        "SELECT seq FROM segments WHERE seq <= ? ORDER BY seq",
                        (cutoff,),
                    ).fetchall()
                    for row in old_rows:
                        old_seq = row["seq"]
                        # A shared preservation source that is being rotated
                        # out is moved (renamed) into preserve/ first; the
                        # caller detached preserved seqs in a prior commit.
                        self._detach_shared_locked(old_seq)
                        try:
                            self.ring_path(old_seq).unlink(missing_ok=True)
                        except OSError:
                            pass
                        self.conn.execute(
                            "DELETE FROM segments WHERE seq = ?", (old_seq,)
                        )
                        evicted.append(old_seq)

                # Refresh completeness of every order touching this segment.
                order_ids = [
                    row["order_id"]
                    for row in self.conn.execute(
                        "SELECT DISTINCT order_id FROM order_segments WHERE seq = ?",
                        (seq,),
                    ).fetchall()
                ]
                for order_id in order_ids:
                    self._refresh_order_status_locked(order_id)

                ring_summary = self._ring_summary_locked()
                return {
                    "seq": seq,
                    "size": size,
                    "sha256": sha256,
                    "latest_seq": latest_seq,
                    "evicted_seqs": evicted,
                    "copied_to_preserve": [],
                    "shared_to_preserve": shared,
                    "ring": ring_summary,
                }

    # -- preservation sources --------------------------------------------- #
    def _preserved_row_locked(self, seq: int) -> sqlite3.Row | None:
        return self.conn.execute(
            "SELECT * FROM preserved_segments WHERE seq = ?", (seq,)
        ).fetchone()

    def _register_shared_locked(
        self, seq: int, expected_sha: str | None = None
    ) -> bool:
        """Register the live ring file as the preserved source (no write).

        Returns True when a new preservation record was added. The row is
        exclusive only once rotation or a re-upload moves the file into
        ``preserve/``; until then it shares the ring bytes (zero extra bytes).
        """
        existing = self._preserved_row_locked(seq)
        if existing is not None:
            return False
        src = self.ring_path(seq)
        row = self.conn.execute(
            "SELECT size, sha256 FROM segments WHERE seq = ?", (seq,)
        ).fetchone()
        if row is None or not src.is_file():
            return False
        if src.stat().st_size != row["size"]:
            return False
        if expected_sha is not None and row["sha256"] != expected_sha:
            return False
        self.conn.execute(
            "INSERT INTO preserved_segments"
            "(seq, size, sha256, path, preserved_at, shared, bytes_written) "
            "VALUES(?, ?, ?, ?, ?, 1, 0)",
            (seq, row["size"], row["sha256"], str(src), now_iso()),
        )
        return True

    def _detach_shared_locked(self, seq: int) -> bool:
        """Move a shared preserved ring file into ``preserve/`` (rename only).

        Used before rotation deletes it or a same-number upload overwrites it,
        so the original order keeps the exact preserved bytes. The rename adds
        no bytes written; the file becomes preservation-exclusive afterwards.
        """
        row = self._preserved_row_locked(seq)
        if row is None or not row["shared"]:
            return False
        src = Path(row["path"])
        if not src.is_file():
            # A previous detach may have renamed the file but not committed
            # its DB update. Recover by adopting the deterministic target if
            # it holds the preserved bytes.
            dst = self.preserve_path(seq)
            if dst.is_file():
                self.conn.execute(
                    "UPDATE preserved_segments SET path = ?, shared = 0 "
                    "WHERE seq = ?",
                    (str(dst), seq),
                )
                return True
            return False
        dst = self.preserve_path(seq)
        if dst.exists():
            # Never overwrite a foreign/orphan file; keep the deterministic
            # name for the common case and fall back to a unique one.
            dst = config.PRESERVE_DIR / (
                f"seg-{seq:012d}-{uuid.uuid4().hex}.bin"
            )
        os.replace(src, dst)
        self.conn.execute(
            "UPDATE preserved_segments SET path = ?, shared = 0 WHERE seq = ?",
            (str(dst), seq),
        )
        return True

    # -- orders ------------------------------------------------------------ #
    def create_order(self, anchor_seq: int) -> dict[str, Any]:
        """Validate and accept a preservation order.

        Idempotent on ``anchor_seq``: a repeated submission with the same
        anchor returns the original order (the HTTP layer chooses 200 vs
        201 based on ``replayed``).
        """
        if anchor_seq < config.WINDOW_HALF + 1:
            raise InvalidAnchor(anchor_seq, config.WINDOW_HALF)

        window = window_for(anchor_seq)
        with self._lock, self._tx():
            existing = self.conn.execute(
                "SELECT id FROM orders WHERE anchor_seq = ?", (anchor_seq,)
            ).fetchone()
            if existing is not None:
                return self._order_detail_locked(existing["id"], replayed=True)

            latest_seq = self._meta_get_int("latest_seq")

            # Missing-old check: every window seq that should already have
            # been recorded (seq <= latest) must still have a retrievable
            # byte source. A row alone is not enough: a preserved row whose
            # file is gone or a ring row whose file is gone counts as missing.
            missing: list[int] = []
            for seq in window:
                preserved = self.conn.execute(
                    "SELECT path FROM preserved_segments WHERE seq = ?", (seq,)
                ).fetchone()
                in_ring = self.conn.execute(
                    "SELECT 1 FROM segments WHERE seq = ?", (seq,)
                ).fetchone()
                has_bytes = (
                    (preserved is not None and Path(preserved["path"]).is_file())
                    or (in_ring is not None and self.ring_path(seq).is_file())
                )
                if has_bytes:
                    continue
                if latest_seq is None or seq <= latest_seq:
                    missing.append(seq)
            if missing:
                # Exception rolls back the transaction; nothing was written.
                raise MissingSegments(missing, window, latest_seq)

            # 2) Quota check over the UNION of all accepted orders' windows.
            used_seqs = {
                row["seq"] for row in self.conn.execute("SELECT DISTINCT seq FROM order_segments")
            }
            new_unique = [seq for seq in window if seq not in used_seqs]
            would_use = len(used_seqs) + len(new_unique)
            if would_use > config.PRESERVE_QUOTA_SEGMENTS:
                raise QuotaExceeded(
                    limit=config.PRESERVE_QUOTA_SEGMENTS,
                    used=len(used_seqs),
                    window=window,
                    new_unique=new_unique,
                    would_use=would_use,
                )

            # 3) Accept: persist order + its five segment reservations
            #    (future segments count toward quota immediately).
            order_id = "ORD-" + uuid.uuid4().hex[:12].upper()
            created_at = now_iso()
            self.conn.execute(
                "INSERT INTO orders(id, anchor_seq, status, created_at) "
                "VALUES(?, ?, 'accepted', ?)",
                (order_id, anchor_seq, created_at),
            )
            for offset, seq in zip(
                range(-config.WINDOW_HALF, config.WINDOW_HALF + 1), window
            ):
                self.conn.execute(
                    "INSERT INTO order_segments(order_id, seq, offset_) VALUES(?, ?, ?)",
                    (order_id, seq, offset),
                )

            # 4) Register every already-available window segment as preserved
            #    against the shared ring bytes (no disk write). Future segments
            #    are registered by the upload hook. A segment with no live ring
            #    file must already have an independent preserve source (the
            #    missing-old check above guarantees retrievability).
            for seq in window:
                already = self.conn.execute(
                    "SELECT 1 FROM preserved_segments WHERE seq = ?", (seq,)
                ).fetchone()
                if already is None:
                    self._register_shared_locked(seq)

            self._refresh_order_status_locked(order_id)
            return self._order_detail_locked(order_id, replayed=False)

    def _refresh_order_status_locked(self, order_id: str) -> None:
        row = self.conn.execute(
            "SELECT status FROM orders WHERE id = ?", (order_id,)
        ).fetchone()
        if row is None:
            return
        total = self.conn.execute(
            "SELECT COUNT(*) AS n FROM order_segments WHERE order_id = ?", (order_id,)
        ).fetchone()["n"]
        done = self.conn.execute(
            "SELECT COUNT(*) AS n FROM order_segments os "
            "JOIN preserved_segments ps ON ps.seq = os.seq "
            "WHERE os.order_id = ?",
            (order_id,),
        ).fetchone()["n"]
        if done >= total and row["status"] != "complete":
            self.conn.execute(
                "UPDATE orders SET status = 'complete', completed_at = ? WHERE id = ?",
                (now_iso(), order_id),
            )

    def _order_detail_locked(self, order_id: str, *, replayed: bool) -> dict[str, Any]:
        order = self.conn.execute(
            "SELECT * FROM orders WHERE id = ?", (order_id,)
        ).fetchone()
        if order is None:
            raise OrderNotFound(order_id)
        rows = self.conn.execute(
            "SELECT os.seq AS seq, os.offset_ AS offset_, "
            "ps.size AS size, ps.sha256 AS sha256, ps.preserved_at AS preserved_at, "
            "ps.shared AS shared "
            "FROM order_segments os "
            "LEFT JOIN preserved_segments ps ON ps.seq = os.seq "
            "WHERE os.order_id = ? ORDER BY os.offset_",
            (order_id,),
        ).fetchall()
        segments = [
            {
                "seq": row["seq"],
                "offset": row["offset_"],
                "state": "preserved" if row["size"] is not None else "pending",
                "size": row["size"],
                "sha256": row["sha256"],
                "preserved_at": row["preserved_at"],
                "shared_with_ring": bool(row["shared"]),
            }
            for row in rows
        ]
        pending = [s["seq"] for s in segments if s["state"] == "pending"]
        return {
            "id": order["id"],
            "anchor_seq": order["anchor_seq"],
            "window": [s["seq"] for s in segments],
            "status": order["status"],
            "ready": not pending,
            "replayed": replayed,
            "created_at": order["created_at"],
            "completed_at": order["completed_at"],
            "segments": segments,
            "pending_seqs": pending,
        }

    def get_order(self, order_id: str) -> dict[str, Any]:
        with self._lock:
            return self._order_detail_locked(order_id, replayed=False)

    def list_orders(self) -> list[dict[str, Any]]:
        with self._lock:
            ids = [
                r["id"]
                for r in self.conn.execute(
                    "SELECT id FROM orders ORDER BY created_at, rowid"
                ).fetchall()
            ]
            return [self._order_detail_locked(oid, replayed=False) for oid in ids]

    def order_preserved_files(self, order_id: str) -> list[dict[str, Any]]:
        """Return the actual byte sources backing a ready order."""
        detail = self.get_order(order_id)
        if not detail["ready"]:
            raise OrderNotReady(order_id, detail["pending_seqs"])
        files: list[dict[str, Any]] = []
        for seg in detail["segments"]:
            with self._lock:
                row = self._preserved_row_locked(seg["seq"])
            path = Path(row["path"]) if row is not None else self.preserve_path(seg["seq"])
            if not path.is_file():  # defensive: DB says preserved but file gone
                raise OrderNotReady(order_id, [seg["seq"]])
            files.append(
                {
                    "seq": seg["seq"],
                    "offset": seg["offset"],
                    "path": path,
                    "arcname": f"segments/{segment_filename(seg['seq'])}",
                    "size": seg["size"],
                    "sha256": seg["sha256"],
                }
            )
        return files

    def build_order_zip(self, order_id: str) -> Path:
        """Build a STORED (uncompressed, byte-faithful) ZIP with the five
        original segment files plus a MANIFEST.json. Returns the temp path."""
        files = self.order_preserved_files(order_id)
        detail = self.get_order(order_id)
        fd, tmp_name = tempfile.mkstemp(
            prefix=f"order-{order_id}-", suffix=".zip", dir=str(config.TMP_DIR)
        )
        os.close(fd)
        zip_path = Path(tmp_name)
        manifest = {
            "order_id": order_id,
            "anchor_seq": detail["anchor_seq"],
            "created_at": detail["created_at"],
            "downloaded_at": now_iso(),
            "packaging": "zip/STORED; each segment is the exact uploaded byte stream",
            "segments": [
                {
                    "seq": f["seq"],
                    "offset": f["offset"],
                    "file": f["arcname"],
                    "size": f["size"],
                    "sha256": f["sha256"],
                }
                for f in files
            ],
        }
        try:
            with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_STORED) as zf:
                for item in files:
                    zf.write(item["path"], arcname=item["arcname"])
                zf.writestr(
                    "MANIFEST.json",
                    json.dumps(manifest, ensure_ascii=False, indent=2).encode("utf-8"),
                )
        except OSError:
            zip_path.unlink(missing_ok=True)
            raise
        return zip_path

    # -- queries ----------------------------------------------------------- #
    def latest_seq(self) -> int | None:
        with self._lock:
            return self._meta_get_int("latest_seq")

    def list_ring_segments(self) -> list[dict[str, Any]]:
        with self._lock:
            rows = self.conn.execute(
                "SELECT seq, size, sha256, ingested_at FROM segments ORDER BY seq"
            ).fetchall()
            return [dict(r) for r in rows]

    def segment_meta(self, seq: int) -> dict[str, Any]:
        with self._lock:
            ring = self.conn.execute(
                "SELECT seq, size, sha256, ingested_at FROM segments WHERE seq = ?",
                (seq,),
            ).fetchone()
            preserved = self.conn.execute(
                "SELECT seq, size, sha256, preserved_at, shared, bytes_written "
                "FROM preserved_segments WHERE seq = ?",
                (seq,),
            ).fetchone()
            return {
                "seq": seq,
                "in_ring": ring is not None and self.ring_path(seq).is_file(),
                "preserved": preserved is not None,
                "ring": dict(ring) if ring else None,
                "preserve": dict(preserved) if preserved else None,
                "available_bytes": self.raw_bytes_path(seq) is not None,
            }

    def _ring_summary_locked(self) -> dict[str, Any]:
        row = self.conn.execute(
            "SELECT COUNT(*) AS n, COALESCE(MIN(seq), 0) AS oldest, "
            "COALESCE(MAX(seq), 0) AS newest, COALESCE(SUM(size), 0) AS bytes "
            "FROM segments"
        ).fetchone()
        return {
            "segments": row["n"],
            "oldest_seq": row["oldest"] or None,
            "newest_seq": row["newest"] or None,
            "bytes": row["bytes"],
            "keep_n": config.RING_KEEP_SEGMENTS,
        }

    def stats(self) -> dict[str, Any]:
        with self._lock:
            ring = self._ring_summary_locked()
            used = self.conn.execute(
                "SELECT COUNT(DISTINCT seq) AS n FROM order_segments"
            ).fetchone()["n"]
            reserved_seqs = [
                r["seq"]
                for r in self.conn.execute(
                    "SELECT DISTINCT seq FROM order_segments ORDER BY seq"
                ).fetchall()
            ]
            pres = self.conn.execute(
                "SELECT COUNT(*) AS n, "
                "COALESCE(SUM(CASE WHEN shared = 0 THEN 1 ELSE 0 END), 0) AS exclusive_n, "
                "COALESCE(SUM(bytes_written), 0) AS bytes_written, "
                "COALESCE(SUM(CASE WHEN shared = 0 THEN size ELSE 0 END), 0) AS bytes_extra "
                "FROM preserved_segments"
            ).fetchone()
            orders = self.conn.execute(
                "SELECT COUNT(*) AS total, "
                "SUM(CASE WHEN status = 'complete' THEN 1 ELSE 0 END) AS complete "
                "FROM orders"
            ).fetchone()
            quota = config.PRESERVE_QUOTA_SEGMENTS
            return {
                "service": "conveyor-video-preserve",
                "config": {
                    "data_dir": str(config.DATA_DIR),
                    "ring_keep_segments": config.RING_KEEP_SEGMENTS,
                    "preserve_quota_segments": quota,
                    "window_half": config.WINDOW_HALF,
                },
                "ring": ring,
                "preservation": {
                    "quota_segments": quota,
                    "used_segments": used,
                    "remaining_segments": max(0, quota - used),
                    "reserved_unique_seqs": reserved_seqs,
                    # Preserved sequences include those sharing the ring file.
                    "preserved_segment_count": pres["n"],
                    "preserved_exclusive_count": pres["exclusive_n"],
                    # Bytes physically written into preserve/ by preservation.
                    # Shared ring files cost 0; legacy independent copies and
                    # files detached on rotation count their size.
                    "preserved_bytes_written": pres["bytes_written"],
                    # Bytes preservation currently occupies on its own
                    # (exclusive preserve files only; shared files count 0).
                    "preserved_bytes_extra": pres["bytes_extra"],
                    "orders_total": orders["total"] or 0,
                    "orders_complete": orders["complete"] or 0,
                },
            }

    def health(self) -> dict[str, Any]:
        with self._lock:
            try:
                self.conn.execute("SELECT 1").fetchone()
                db_ok = True
            except sqlite3.Error:
                db_ok = False
            return {
                "status": "ok" if db_ok else "degraded",
                "time": now_iso(),
                "latest_seq": self._meta_get_int("latest_seq"),
            }


# Module-level singleton used by the FastAPI app.
store = ArchiveStore()
