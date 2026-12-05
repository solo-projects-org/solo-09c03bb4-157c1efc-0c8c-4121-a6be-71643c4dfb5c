# -*- coding: utf-8 -*-
"""SQLite 持久化：底册各版、卷号、核验记录。"""

from __future__ import annotations

import hashlib
import sqlite3
from typing import Iterable

from . import sampling

SCHEMA = """
CREATE TABLE IF NOT EXISTS registry_versions (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at       TEXT    NOT NULL DEFAULT (datetime('now')),
    volume_count     INTEGER NOT NULL,
    content_sha256   TEXT    NOT NULL,
    content_sha256_v2 TEXT,
    source_filename  TEXT    NOT NULL
);

CREATE TABLE IF NOT EXISTS registry_volumes (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    version_id INTEGER NOT NULL REFERENCES registry_versions(id),
    position   INTEGER NOT NULL,
    volume_no  TEXT    NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_registry_volumes_version
    ON registry_volumes(version_id, position);

CREATE TABLE IF NOT EXISTS verifications (
    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at          TEXT    NOT NULL DEFAULT (datetime('now')),
    selected_version_id INTEGER,
    seed                INTEGER NOT NULL,
    quota               INTEGER NOT NULL,
    source_filename     TEXT    NOT NULL,
    uploaded_count      INTEGER NOT NULL,
    passed              INTEGER NOT NULL,
    duplicates_json     TEXT    NOT NULL,
    missing_json        TEXT    NOT NULL,
    extra_json          TEXT    NOT NULL,
    order_ok            INTEGER NOT NULL,
    matching_versions_json TEXT NOT NULL,
    result_json         TEXT    NOT NULL
);
"""


def get_db(db_path: str) -> sqlite3.Connection:
    conn = sqlite3.connect(db_path)
    # autocommit，事务在业务代码中显式 BEGIN/COMMIT，避免 DDL 隐式提交干扰。
    conn.isolation_level = None
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    # 后台补算与上传并发时短等写锁，而不是立刻报 database is locked。
    conn.execute("PRAGMA busy_timeout = 5000")
    return conn


def init_db(conn: sqlite3.Connection) -> None:
    conn.executescript(SCHEMA)
    _migrate(conn)


def _migrate(conn: sqlite3.Connection) -> None:
    """旧库增量升级：只加列/索引，不动既有版号、卷号与核验记录。

    ``content_sha256_v2`` 为修正后的内容指纹；旧库中该列为 NULL，
    表示“待补算”，由后台补算逐批写回（见 backfill 模块）。
    旧列 ``content_sha256`` 保留原值仅供审计，应用逻辑与页面不再读取。
    """
    cols = {r["name"] for r in conn.execute("PRAGMA table_info(registry_versions)")}
    if "content_sha256_v2" not in cols:
        conn.execute(
            "ALTER TABLE registry_versions ADD COLUMN content_sha256_v2 TEXT"
        )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_registry_versions_hash_v2 "
        "ON registry_versions(content_sha256_v2)"
    )


def content_hash(volumes: Iterable[str]) -> str:
    """整册内容指纹（修正版）：两版逐行卷号及顺序一致，指纹才相同。

    每个卷号先按 ``<UTF-8 字节长度>:<原始字节>`` 定界再入哈希。长度前缀
    让卷号边界无歧义：卷号内部允许出现换行等任意字符，不会被错拼进
    相邻卷号。

    修复前算法直接拼接 ``卷号+换行``：卷号内含换行时（如 CSV 引号内跨行
    字段），其字节流与拆成两行的两个卷号完全相同，导致内容不同的两版
    被误判为相同。
    """
    h = hashlib.sha256()
    for v in volumes:
        data = v.encode("utf-8")
        h.update(str(len(data)).encode("ascii"))
        h.update(b":")
        h.update(data)
    return h.hexdigest()


def latest_version_id(conn: sqlite3.Connection) -> int | None:
    row = conn.execute(
        "SELECT MAX(id) AS m FROM registry_versions"
    ).fetchone()
    return row["m"]


def list_versions(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT * FROM registry_versions ORDER BY id DESC"
    ).fetchall()


def get_version(conn: sqlite3.Connection, version_id: int) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT * FROM registry_versions WHERE id = ?", (version_id,)
    ).fetchone()


def get_volumes(conn: sqlite3.Connection, version_id: int) -> list[str]:
    rows = conn.execute(
        "SELECT volume_no FROM registry_volumes "
        "WHERE version_id = ? ORDER BY position",
        (version_id,),
    ).fetchall()
    return [r["volume_no"] for r in rows]


def effective_version_ids(conn: sqlite3.Connection) -> list[int]:
    """核验开始时已生效（成功入库）的全部版号。"""
    rows = conn.execute(
        "SELECT id FROM registry_versions ORDER BY id"
    ).fetchall()
    return [r["id"] for r in rows]


def most_recent_same_content(conn: sqlite3.Connection,
                             digest: str) -> int | None:
    """找出与给定修正指纹相同的最近一版版号；没有则返回 None。

    已补算的版本直接按保存的指纹查询；尚未补算的旧版实时计算修正
    指纹参与比对，保证补算期间比对结果同样准确。
    """
    row = conn.execute(
        "SELECT MAX(id) AS m FROM registry_versions "
        "WHERE content_sha256_v2 = ?",
        (digest,),
    ).fetchone()
    best = row["m"]
    if best is None:
        pending = conn.execute(
            "SELECT id FROM registry_versions "
            "WHERE content_sha256_v2 IS NULL ORDER BY id DESC"
        ).fetchall()
    else:
        # 只需在比 best 更新的未补算版本里找。
        pending = conn.execute(
            "SELECT id FROM registry_versions "
            "WHERE content_sha256_v2 IS NULL AND id > ? ORDER BY id DESC",
            (best,),
        ).fetchall()
    for r in pending:
        if content_hash(get_volumes(conn, r["id"])) == digest:
            return r["id"]  # 逆序扫描，首个命中即最近一版
    return best


def version_view(conn: sqlite3.Connection,
                 version: sqlite3.Row) -> dict:
    """列表展示用：附上修正指纹；未补算的旧版实时计算（与补算结果一致）。"""
    row = {k: version[k] for k in version.keys()}
    row["hash_pending"] = version["content_sha256_v2"] is None
    row["fingerprint"] = (version["content_sha256_v2"]
                          or content_hash(get_volumes(conn, row["id"])))
    return row


def pending_backfill_ids(conn: sqlite3.Connection,
                         limit: int) -> list[int]:
    """尚未补算修正指纹的版号（升序），供后台补算取用。"""
    rows = conn.execute(
        "SELECT id FROM registry_versions "
        "WHERE content_sha256_v2 IS NULL ORDER BY id LIMIT ?",
        (limit,),
    ).fetchall()
    return [r["id"] for r in rows]


def pending_backfill_count(conn: sqlite3.Connection) -> int:
    row = conn.execute(
        "SELECT COUNT(*) AS c FROM registry_versions "
        "WHERE content_sha256_v2 IS NULL"
    ).fetchone()
    return row["c"]


def backfill_batch(conn: sqlite3.Connection, batch_size: int = 20) -> int:
    """为一批未补算的旧版重算并保存修正指纹，返回本批完成数量。

    每版一个短事务，不长时间占写锁（补算期间上传/核验照常）；
    写入幂等——中断或重启后再次调用会跳过已补算的版接着做，
    多 worker 并发执行也安全（同一版算出的指纹相同）。
    """
    done = 0
    for version_id in pending_backfill_ids(conn, batch_size):
        digest = content_hash(get_volumes(conn, version_id))
        conn.execute("BEGIN IMMEDIATE")
        try:
            conn.execute(
                "UPDATE registry_versions SET content_sha256_v2 = ? "
                "WHERE id = ? AND content_sha256_v2 IS NULL",
                (digest, version_id),
            )
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise
        done += 1
    return done


def insert_version(conn: sqlite3.Connection, volumes: list[str],
                   filename: str) -> int:
    """原子写入一版底册；任何一步失败整体回滚，不留半成品版本。

    返回新版号。修正指纹同时写入 ``content_sha256_v2``（比对/展示用）
    与遗留列 ``content_sha256``（NOT NULL 约束；旧行保留原算法值仅供
    审计，应用不再读取）。
    """
    digest = content_hash(volumes)
    conn.execute("BEGIN IMMEDIATE")
    try:
        cur = conn.execute(
            "INSERT INTO registry_versions "
            "(volume_count, content_sha256, content_sha256_v2, "
            " source_filename) "
            "VALUES (?, ?, ?, ?)",
            (len(volumes), digest, digest, filename),
        )
        version_id = int(cur.lastrowid)
        conn.executemany(
            "INSERT INTO registry_volumes (version_id, position, volume_no) "
            "VALUES (?, ?, ?)",
            [(version_id, i, v) for i, v in enumerate(volumes)],
        )
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise
    return version_id


def insert_verification(conn: sqlite3.Connection, *, selected_version_id,
                        seed, quota, filename, uploaded_count, passed,
                        duplicates, missing, extra, order_ok,
                        matching_versions, result_dict) -> int:
    import json
    conn.execute("BEGIN IMMEDIATE")
    try:
        cur = conn.execute(
            "INSERT INTO verifications (selected_version_id, seed, quota, "
            "source_filename, uploaded_count, passed, duplicates_json, "
            "missing_json, extra_json, order_ok, matching_versions_json, "
            "result_json) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                selected_version_id, seed, quota, filename, uploaded_count,
                1 if passed else 0,
                json.dumps(duplicates, ensure_ascii=False),
                json.dumps(missing, ensure_ascii=False),
                json.dumps(extra, ensure_ascii=False),
                1 if order_ok else 0,
                json.dumps(matching_versions, ensure_ascii=False),
                json.dumps(result_dict, ensure_ascii=False),
            ),
        )
        verification_id = int(cur.lastrowid)
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise
    return verification_id


def list_verifications(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT * FROM verifications ORDER BY id DESC LIMIT 100"
    ).fetchall()


def parse_volumes_from_upload(raw: bytes) -> tuple[list[str], list[str]]:
    """解析上传的底册 CSV，返回 (卷号列表, 重号列表)。"""
    volumes = sampling.parse_volume_csv(raw)
    return volumes, sampling.find_duplicates(volumes)
