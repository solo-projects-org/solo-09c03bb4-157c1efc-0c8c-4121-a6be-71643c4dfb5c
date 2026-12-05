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
    return conn


def init_db(conn: sqlite3.Connection) -> None:
    conn.executescript(SCHEMA)


def content_hash(volumes: Iterable[str]) -> str:
    """整册内容指纹：逐行 ``卷号\\n`` 拼接后取 SHA-256，便于识别更正是否真有变化。"""
    h = hashlib.sha256()
    for v in volumes:
        h.update(v.encode("utf-8"))
        h.update(b"\n")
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


def insert_version(conn: sqlite3.Connection, volumes: list[str],
                   filename: str) -> int:
    """原子写入一版底册；任何一步失败整体回滚，不留半成品版本。

    返回新版号。
    """
    digest = content_hash(volumes)
    conn.execute("BEGIN IMMEDIATE")
    try:
        cur = conn.execute(
            "INSERT INTO registry_versions "
            "(volume_count, content_sha256, source_filename) "
            "VALUES (?, ?, ?)",
            (len(volumes), digest, filename),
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
