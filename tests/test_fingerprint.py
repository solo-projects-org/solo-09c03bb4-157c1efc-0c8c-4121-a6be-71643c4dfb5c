# -*- coding: utf-8 -*-
"""内容指纹修复的回归测试。

覆盖：
- 引号内跨行卷号与拆成两行的卷号不再撞指纹（原误报场景）；
- 修正指纹的长度前缀编码与手工 SHA-256 一致、对行序敏感；
- 旧库（无 content_sha256_v2 列）迁移后版号/卷号/核验记录保留；
- 未补算的旧版在上传比对中仍然准确（实时计算修正指纹）；
- 后台补算可中断续算、完成后重启直接读保存的指纹；
- 重复上传仍生成新版，并给出最近一个相同的旧版号。
"""

import hashlib
import io
import os
import sqlite3
import tempfile
import unittest
from unittest import mock

from app import create_app, db, sampling


def legacy_hash(volumes):
    """修复前的旧指纹算法（卷号+换行直接拼接），仅用于模拟旧库数据。"""
    h = hashlib.sha256()
    for v in volumes:
        h.update(v.encode("utf-8"))
        h.update(b"\n")
    return h.hexdigest()


# 一个卷号在引号内跨两行 vs 同一卷号拆成两行（任务描述的误报场景）。
MULTILINE_CSV = '卷号\nJUAN-001\n"JUAN-007\nEXTRA"\nJUAN-008\n'
SPLIT_CSV = "卷号\nJUAN-001\nJUAN-007\nEXTRA\nJUAN-008\n"

MULTILINE_VOLUMES = ["JUAN-001", "JUAN-007\nEXTRA", "JUAN-008"]
SPLIT_VOLUMES = ["JUAN-001", "JUAN-007", "EXTRA", "JUAN-008"]


class ContentHashTests(unittest.TestCase):
    def test_embedded_newline_volume_differs_from_split_volumes(self):
        a = sampling.parse_volume_csv(MULTILINE_CSV.encode("utf-8"))
        b = sampling.parse_volume_csv(SPLIT_CSV.encode("utf-8"))
        self.assertEqual(a, MULTILINE_VOLUMES)
        self.assertEqual(b, SPLIT_VOLUMES)
        # 旧算法撞车（即本次修复的误报根源），新算法必须区分。
        self.assertEqual(legacy_hash(a), legacy_hash(b))
        self.assertNotEqual(db.content_hash(a), db.content_hash(b))

    def test_same_sequence_same_hash_and_order_sensitive(self):
        v = ["A", "B\nC", "D"]
        self.assertEqual(db.content_hash(v), db.content_hash(list(v)))
        self.assertNotEqual(db.content_hash(v),
                            db.content_hash(["A", "D", "B\nC"]))
        self.assertNotEqual(db.content_hash(["AB"]), db.content_hash(["A", "B"]))

    def test_hash_matches_manual_length_prefixed_sha256(self):
        volumes = ["卷A-001", "X\nY", "Z"]
        h = hashlib.sha256()
        for v in volumes:
            data = v.encode("utf-8")
            h.update(str(len(data)).encode("ascii"))
            h.update(b":")
            h.update(data)
        self.assertEqual(db.content_hash(volumes), h.hexdigest())


class UploadComparisonTests(unittest.TestCase):
    """修复后的上传比对：不再误报，重复上传给出最近相同旧版号。"""

    def setUp(self):
        fd, self.db_path = tempfile.mkstemp(suffix=".db")
        os.close(fd)
        os.unlink(self.db_path)
        self.app = create_app(db_path=self.db_path, start_backfill=False)
        self.client = self.app.test_client()

    def tearDown(self):
        if os.path.exists(self.db_path):
            os.unlink(self.db_path)

    def _upload(self, csv_text, name="registry.csv"):
        return self.client.post(
            "/upload",
            data={"registry_file": (io.BytesIO(csv_text.encode("utf-8")), name)},
            content_type="multipart/form-data",
            follow_redirects=True,
        )

    def test_multiline_then_split_upload_not_reported_identical(self):
        resp = self._upload(MULTILINE_CSV, "a.csv")
        self.assertIn("已保存为第 1 版", resp.get_data(as_text=True))

        resp = self._upload(SPLIT_CSV, "b.csv")
        text = resp.get_data(as_text=True)
        self.assertIn("已保存为第 2 版", text)
        self.assertNotIn("完全相同", text)  # 修复前此处误报

        with db.get_db(self.db_path) as conn:
            self.assertEqual(db.get_volumes(conn, 1), MULTILINE_VOLUMES)
            self.assertEqual(db.get_volumes(conn, 2), SPLIT_VOLUMES)
            v1 = db.get_version(conn, 1)
            v2 = db.get_version(conn, 2)
            self.assertNotEqual(v1["content_sha256_v2"],
                                v2["content_sha256_v2"])

    def test_reupload_still_creates_version_and_names_latest_identical(self):
        self._upload(MULTILINE_CSV, "a.csv")
        resp = self._upload(MULTILINE_CSV, "a2.csv")
        text = resp.get_data(as_text=True)
        self.assertIn("已保存为第 2 版", text)
        self.assertIn("与第 1 版完全相同", text)

        # 中间插入一版不同内容后，再次上传仍指向“最近一个”相同旧版。
        self._upload(SPLIT_CSV, "b.csv")
        resp = self._upload(MULTILINE_CSV, "a3.csv")
        text = resp.get_data(as_text=True)
        self.assertIn("已保存为第 4 版", text)
        self.assertIn("与第 2 版完全相同", text)


LEGACY_SCHEMA = """
CREATE TABLE registry_versions (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at       TEXT    NOT NULL DEFAULT (datetime('now')),
    volume_count     INTEGER NOT NULL,
    content_sha256   TEXT    NOT NULL,
    source_filename  TEXT    NOT NULL
);
CREATE TABLE registry_volumes (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    version_id INTEGER NOT NULL REFERENCES registry_versions(id),
    position   INTEGER NOT NULL,
    volume_no  TEXT    NOT NULL
);
CREATE TABLE verifications (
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

LEGACY_V1 = MULTILINE_VOLUMES          # 含换行卷号的旧版（旧指纹与拆分版撞车）
LEGACY_V2 = ["JUAN-001", "JUAN-009"]


def build_legacy_db(path):
    """手工构造修复前的旧库：两版底册 + 一条核验记录（旧算法指纹）。"""
    conn = sqlite3.connect(path)
    conn.executescript(LEGACY_SCHEMA)
    for i, vols in enumerate([LEGACY_V1, LEGACY_V2], start=1):
        cur = conn.execute(
            "INSERT INTO registry_versions "
            "(volume_count, content_sha256, source_filename) VALUES (?,?,?)",
            (len(vols), legacy_hash(vols), f"legacy_{i}.csv"),
        )
        vid = cur.lastrowid
        conn.executemany(
            "INSERT INTO registry_volumes (version_id, position, volume_no) "
            "VALUES (?,?,?)",
            [(vid, p, v) for p, v in enumerate(vols)],
        )
    conn.execute(
        "INSERT INTO verifications (selected_version_id, seed, quota, "
        "source_filename, uploaded_count, passed, duplicates_json, "
        "missing_json, extra_json, order_ok, matching_versions_json, "
        "result_json) VALUES (1, 7, 2, 'old.csv', 2, 1, '[]', '[]', '[]', "
        "1, '[]', '{}')"
    )
    conn.commit()
    conn.close()


class LegacyDbTests(unittest.TestCase):
    """旧 SQLite 库的迁移、比对准确性与补算续跑。"""

    def setUp(self):
        fd, self.db_path = tempfile.mkstemp(suffix=".db")
        os.close(fd)
        os.unlink(self.db_path)
        build_legacy_db(self.db_path)

    def tearDown(self):
        if os.path.exists(self.db_path):
            os.unlink(self.db_path)

    def _open_app(self, **kwargs):
        kwargs.setdefault("start_backfill", False)
        return create_app(db_path=self.db_path, **kwargs)

    def test_migration_preserves_versions_volumes_and_verifications(self):
        self._open_app()
        with db.get_db(self.db_path) as conn:
            # 迁移加列，但不动既有数据。
            self.assertEqual(db.pending_backfill_count(conn), 2)
            self.assertEqual(db.get_volumes(conn, 1), LEGACY_V1)
            self.assertEqual(db.get_volumes(conn, 2), LEGACY_V2)
            v1 = db.get_version(conn, 1)
            self.assertEqual(v1["content_sha256"], legacy_hash(LEGACY_V1))
            self.assertIsNone(v1["content_sha256_v2"])
            verifications = db.list_verifications(conn)
            self.assertEqual(len(verifications), 1)
            self.assertEqual(verifications[0]["selected_version_id"], 1)

    def test_pending_legacy_versions_compare_accurately_on_upload(self):
        """未补算的旧版也须准确参与比对（实时计算修正指纹）。"""
        client = self._open_app().test_client()

        def upload(csv_text, name):
            return client.post(
                "/upload",
                data={"registry_file": (io.BytesIO(csv_text.encode("utf-8")),
                                        name)},
                content_type="multipart/form-data",
                follow_redirects=True,
            ).get_data(as_text=True)

        # 与旧版 1 内容相同（含换行卷号）：必须识别为相同，指向第 1 版。
        text = upload(MULTILINE_CSV, "again.csv")
        self.assertIn("已保存为第 3 版", text)
        self.assertIn("与第 1 版完全相同", text)

        # 拆行版本：旧算法下与第 1 版撞指纹，修复后不得误报。
        text = upload(SPLIT_CSV, "split.csv")
        self.assertIn("已保存为第 4 版", text)
        self.assertNotIn("完全相同", text)

        # 与旧版 2 相同：同样命中。
        text = upload("JUAN-001\nJUAN-009\n", "v2again.csv")
        self.assertIn("与第 2 版完全相同", text)

        # 全程未跑补算，旧版仍处于待补算状态。
        with db.get_db(self.db_path) as conn:
            self.assertEqual(db.pending_backfill_count(conn), 2)

    def test_backfill_resumes_after_interruption_and_survives_restart(self):
        app = self._open_app()
        client = app.test_client()

        # 第一批只补 1 版后“中断”（直接停掉，模拟进程被杀）。
        with db.get_db(self.db_path) as conn:
            self.assertEqual(db.backfill_batch(conn, batch_size=1), 1)
            self.assertEqual(db.pending_backfill_count(conn), 1)
            v1 = db.get_version(conn, 1)
            self.assertEqual(v1["content_sha256_v2"],
                             db.content_hash(LEGACY_V1))

        # “重启”后补算线程接着做剩余版本。
        app2 = create_app(db_path=self.db_path, start_backfill=True)
        thread = app2.extensions["hash_backfill_thread"]
        thread.join(timeout=15)
        self.assertFalse(thread.is_alive())
        with db.get_db(self.db_path) as conn:
            self.assertEqual(db.pending_backfill_count(conn), 0)
            self.assertEqual(db.get_version(conn, 2)["content_sha256_v2"],
                             db.content_hash(LEGACY_V2))

        # 旧版详情页展示修正后的指纹。
        text = client.get("/versions/1").get_data(as_text=True)
        self.assertIn(db.content_hash(LEGACY_V1), text)

    def test_after_restart_detail_reads_saved_fingerprint_directly(self):
        # 先迁移并补算完成。
        app = self._open_app()
        with db.get_db(self.db_path) as conn:
            while db.backfill_batch(conn, batch_size=2):
                pass
            self.assertEqual(db.pending_backfill_count(conn), 0)

        # “重启”：新应用实例；把 content_hash 换成必然失败的桩，
        # 页面仍正常 -> 证明直接读取了保存的指纹，没有重算。
        expected_fp = db.content_hash(LEGACY_V1)
        app = self._open_app()
        client = app.test_client()
        with mock.patch.object(db, "content_hash",
                               side_effect=AssertionError("不应重算")):
            resp = client.get("/versions/1")
            self.assertEqual(resp.status_code, 200)
            self.assertIn(expected_fp, resp.get_data(as_text=True))
            resp = client.get("/")
            self.assertEqual(resp.status_code, 200)
            self.assertIn(expected_fp[:16], resp.get_data(as_text=True))

        # 保存的指纹值本身正确。
        with db.get_db(self.db_path) as conn:
            self.assertEqual(db.get_version(conn, 1)["content_sha256_v2"],
                             db.content_hash(LEGACY_V1))

    def test_verification_against_pending_legacy_version_still_works(self):
        """补算前，对旧版的抽卷核验与旧版反查不受影响。"""
        client = self._open_app().test_client()
        expected = sampling.expected_sample(LEGACY_V2, seed=5, quota=2)
        resp = client.post(
            "/verify",
            data={
                "version_id": "2", "seed": "5", "quota": "2",
                "sample_file": (io.BytesIO(
                    "\n".join(expected).encode("utf-8")), "s.csv"),
            },
            content_type="multipart/form-data",
        )
        self.assertIn("核验通过", resp.get_data(as_text=True))


if __name__ == "__main__":
    unittest.main(verbosity=2)
