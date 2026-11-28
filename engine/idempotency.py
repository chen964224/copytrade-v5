"""Crash-safe idempotency state for broker write requests."""
from dataclasses import dataclass
from enum import Enum
import hashlib
import json
import uuid
import os
import sqlite3
import time


class ClaimKind(str, Enum):
    NEW = "new"
    REPLAY = "replay"
    IN_PROGRESS = "in_progress"
    UNKNOWN = "unknown"
    CONFLICT = "conflict"
    REJECTED = "rejected"


STATUS_VALUES = ("PROCESSING", "SUCCEEDED", "UNKNOWN", "REJECTED")

# 认领后超过这个秒数、且从未调用券商 ⇒ 允许安全重试一次
RECLAIM_AFTER_S = float(os.environ.get("IDEMPOTENCY_RECLAIM_AFTER_S", "120"))


@dataclass(frozen=True)
class Claim:
    kind: ClaimKind
    result: dict | None = None
    detail: str | None = None
    token: str | None = None


def canonical_request(params):
    return json.dumps(params, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def request_hash(params):
    return hashlib.sha256(canonical_request(params).encode()).hexdigest()


class DurableIdempotencyStore:
    _CREATE_SQL = """CREATE TABLE IF NOT EXISTS idempotency (
        idem_key TEXT PRIMARY KEY,
        request_hash TEXT NOT NULL,
        request_json TEXT NOT NULL,
        status TEXT NOT NULL CHECK(status IN ('PROCESSING','SUCCEEDED','UNKNOWN','REJECTED')),
        result_json TEXT,
        detail TEXT,
        created_at REAL NOT NULL,
        updated_at REAL NOT NULL
    )"""

    def __init__(self, path):
        self.path = os.path.abspath(path)
        os.makedirs(os.path.dirname(self.path), mode=0o700, exist_ok=True)
        try:
            deadline = time.monotonic() + 10
            while True:
                try:
                    with self._connect() as con:
                        con.execute("PRAGMA journal_mode=WAL")
                        con.execute("PRAGMA synchronous=FULL")
                        self._migrate_schema(con)
                        con.execute(self._CREATE_SQL)
                        self._ensure_columns(con)
                    break
                except sqlite3.OperationalError as exc:
                    if "locked" not in str(exc).lower() or time.monotonic() >= deadline:
                        raise
                    time.sleep(0.05)
        except sqlite3.Error as exc:
            raise RuntimeError(f"idempotency database unavailable: {exc}") from exc
        try:
            os.chmod(self.path, 0o600)
        except OSError:
            pass

    @staticmethod
    def _table_sql(con):
        row = con.execute(
            "SELECT sql FROM sqlite_master WHERE type='table' AND name='idempotency'"
        ).fetchone()
        return "" if row is None else str(row[0] or "")

    def _ensure_columns(self, con):
        """2026-11-26：加 broker_called_at —— 区分「认领了但没调券商」与「已调券商」。"""
        cols = {row[1] for row in con.execute("PRAGMA table_info(idempotency)")}
        if "broker_called_at" not in cols:
            # 2026-11-27（审计 D-2）：ALTER 与回填必须原子；否则崩在中间会让存量
            # PROCESSING 行保持 broker_called_at=NULL，120 秒后被当空认领回收 ⇒ 重复下单。
            con.execute("BEGIN IMMEDIATE")
            try:
                con.execute("ALTER TABLE idempotency ADD COLUMN broker_called_at REAL")
                con.execute("UPDATE idempotency SET broker_called_at = created_at"
                            " WHERE status='PROCESSING' AND broker_called_at IS NULL")
                con.commit()
            except Exception:
                con.rollback()
                raise
        if "claim_token" not in cols:
            con.execute("ALTER TABLE idempotency ADD COLUMN claim_token TEXT")

    def _migrate_schema(self, con):
        """Legacy DBs predate the REJECTED terminal status; rebuild in place."""
        table_sql = self._table_sql(con)
        if not table_sql or "REJECTED" in table_sql.upper():
            return
        con.execute("BEGIN IMMEDIATE")
        con.execute("DROP TABLE IF EXISTS idempotency_migration_tmp")
        con.execute(self._CREATE_SQL.replace(
            "idempotency", "idempotency_migration_tmp", 1))
        con.execute("""INSERT INTO idempotency_migration_tmp
            (idem_key, request_hash, request_json, status, result_json, detail, created_at, updated_at)
            SELECT idem_key, request_hash, request_json,
                CASE WHEN status IN ('SUCCEEDED','UNKNOWN') THEN status ELSE 'PROCESSING' END,
                result_json, detail, created_at, updated_at
            FROM idempotency""")
        con.execute("DROP TABLE idempotency")
        con.execute("ALTER TABLE idempotency_migration_tmp RENAME TO idempotency")
        con.commit()

    def _connect(self):
        con = sqlite3.connect(self.path, timeout=10, isolation_level=None)
        con.execute("PRAGMA busy_timeout=10000")
        return con

    def claim(self, key, params, now=None):
        digest = request_hash(params)
        request_json = canonical_request(params)
        now = time.time() if now is None else float(now)
        try:
            with self._connect() as con:
                con.execute("BEGIN IMMEDIATE")
                row = con.execute(
                    "SELECT request_hash,status,result_json,detail,created_at,broker_called_at"
                    " FROM idempotency WHERE idem_key=?",
                    (key,),
                ).fetchone()
                if row is None:
                    token = uuid.uuid4().hex
                    con.execute(
                        "INSERT INTO idempotency(idem_key,request_hash,request_json,status,"
                        "result_json,detail,created_at,updated_at,claim_token)"
                        " VALUES (?,?,?,?,?,?,?,?,?)",
                        (key, digest, request_json, "PROCESSING", None, None, now, now, token),
                    )
                    con.commit()
                    return Claim(ClaimKind.NEW, token=token)
                if row[0] != digest:
                    con.commit()
                    return Claim(ClaimKind.CONFLICT)
                if row[1] == "SUCCEEDED":
                    con.commit()
                    return Claim(ClaimKind.REPLAY, json.loads(row[2]))
                if row[1] == "REJECTED":
                    con.commit()
                    return Claim(ClaimKind.REJECTED, json.loads(row[2]))
                if row[1] == "UNKNOWN":
                    con.commit()
                    return Claim(ClaimKind.UNKNOWN, detail=row[3])
                # PROCESSING：区分「还没调券商」与「已经调了」
                broker_called_at = row[5]
                created_at = row[4] or now
                if broker_called_at is None and (now - float(created_at)) >= RECLAIM_AFTER_S:
                    # CAS：只有「仍 PROCESSING + 未调券商 + created_at 未被别人改」才回收
                    new_token = uuid.uuid4().hex
                    cur = con.execute(
                        "UPDATE idempotency SET created_at=?, updated_at=?, claim_token=?"
                        " WHERE idem_key=? AND status='PROCESSING'"
                        " AND broker_called_at IS NULL AND created_at=?"
                        " AND claim_token IS NOT NULL",
                        (now, now, new_token, key, created_at))
                    con.commit()
                    if cur.rowcount == 1:
                        return Claim(ClaimKind.NEW, detail="reclaimed_stale_processing",
                                     token=new_token)
                    return Claim(ClaimKind.IN_PROGRESS)
                con.commit()
                if broker_called_at is not None and (now - float(created_at)) >= RECLAIM_AFTER_S:
                    # 已调券商、且长时间未落终态 ⇒ 必须人工/自动对账，不能重试
                    return Claim(ClaimKind.IN_PROGRESS,
                                 detail="broker_called_reconcile_required")
                return Claim(ClaimKind.IN_PROGRESS)
        except (sqlite3.Error, ValueError, TypeError) as exc:
            raise RuntimeError(f"idempotency claim failed closed: {exc}") from exc

    def mark_broker_called(self, key, token, now=None):
        """真正调用券商之前落标记；必须与当前认领 token 匹配，否则视为已被回收。"""
        ts = time.time() if now is None else float(now)
        try:
            with self._connect() as con:
                cur = con.execute(
                    "UPDATE idempotency SET broker_called_at=?, updated_at=?"
                    " WHERE idem_key=? AND status='PROCESSING' AND claim_token=?"
                    " AND broker_called_at IS NULL", (ts, ts, key, token))
                if cur.rowcount != 1:
                    raise RuntimeError("claim token no longer valid (reclaimed or already marked)")
        except sqlite3.Error as exc:
            raise RuntimeError(f"idempotency mark_broker_called failed closed: {exc}") from exc

    def mark_succeeded(self, key, result, token=None):
        payload = json.dumps(result, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
        self._transition(key, "SUCCEEDED", payload, None, token=token)

    def mark_rejected(self, key, result, detail=None, token=None):
        """Terminal business rejection (bad params / contract / funds / qty).

        Never used for uncertain broker outcomes: those stay UNKNOWN.
        `result` is the exact error body to replay for duplicate requests."""
        payload = json.dumps(result, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
        self._transition(key, "REJECTED", payload,
                         None if detail is None else str(detail)[:1000], token=token)

    def mark_unknown(self, key, detail, token=None):
        self._transition(key, "UNKNOWN", None, str(detail)[:1000], token=token)

    def lookup(self, key):
        """Read-only single-entry lookup; returns dict or None."""
        try:
            with self._connect() as con:
                row = con.execute(
                    "SELECT idem_key,request_hash,request_json,status,result_json,"
                    "detail,created_at,updated_at FROM idempotency WHERE idem_key=?",
                    (str(key),),
                ).fetchone()
        except sqlite3.Error as exc:
            raise RuntimeError(f"idempotency lookup failed closed: {exc}") from exc
        if row is None:
            return None
        return self._row_to_entry(row)

    def entries(self):
        """Read-only iteration over all entries (remark-scan support)."""
        try:
            with self._connect() as con:
                rows = con.execute(
                    "SELECT idem_key,request_hash,request_json,status,result_json,"
                    "detail,created_at,updated_at FROM idempotency ORDER BY created_at"
                ).fetchall()
        except sqlite3.Error as exc:
            raise RuntimeError(f"idempotency scan failed closed: {exc}") from exc
        for row in rows:
            yield self._row_to_entry(row)

    @staticmethod
    def _row_to_entry(row):
        result = None
        if row[4]:
            try:
                result = json.loads(row[4])
            except ValueError:
                result = {"raw": row[4]}
        return {
            "idem_key": row[0],
            "request_hash": row[1],
            "request": json.loads(row[2]) if row[2] else None,
            "status": row[3],
            "result": result,
            "detail": row[5],
            "created_at": row[6],
            "updated_at": row[7],
        }

    def _transition(self, key, status, result_json, detail, token=None):
        """写终态。

        2026-11-27（acctoken 审计 D-1）：带 token 时只允许从本次认领的 PROCESSING
        迁移，防止「被回收的旧认领者」回来把 SUCCEEDED 覆盖成 REJECTED/UNKNOWN
        （那会造成券商有单、账本说没单）。
        """
        sql = ("UPDATE idempotency SET status=?,result_json=?,detail=?,updated_at=?"
               " WHERE idem_key=?")
        params = [status, result_json, detail, time.time(), key]
        if token is not None:
            sql += " AND status='PROCESSING' AND claim_token=?"
            params.append(token)
        try:
            with self._connect() as con:
                con.execute("BEGIN IMMEDIATE")
                cur = con.execute(sql, tuple(params))
                if cur.rowcount != 1:
                    raise RuntimeError("idempotency transition rejected: "
                                       "not PROCESSING or claim token mismatch")
                con.commit()
        except sqlite3.Error as exc:
            raise RuntimeError(f"idempotency transition failed closed: {exc}") from exc

    def cleanup_succeeded(self, older_than_epoch):
        """Only completed success rows may expire; UNKNOWN is retained for manual reconciliation."""
        try:
            with self._connect() as con:
                con.execute("BEGIN IMMEDIATE")
                # 2026-11-27（审计 D-3）：删除终态行会销毁幂等凭证——同一个 coid
                # 再来一次就会被当成 NEW 重新下单。改为只压缩 result_json 体积，
                # 保留 idem_key/request_hash/status/created_at。
                cur = con.execute(
                    "UPDATE idempotency SET result_json=NULL"
                    " WHERE status='SUCCEEDED' AND updated_at < ?"
                    " AND result_json IS NOT NULL",
                    (float(older_than_epoch),),
                )
                con.commit()
                return cur.rowcount
        except sqlite3.Error as exc:
            raise RuntimeError(f"idempotency cleanup failed closed: {exc}") from exc
