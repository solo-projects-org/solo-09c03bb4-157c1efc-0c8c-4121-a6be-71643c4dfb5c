# -*- coding: utf-8 -*-
"""Flask 端到端测试：上传更正、失败回滚、核验全流程、旧版反查、留存记录。"""

import io
import unittest

from app import create_app, db, sampling


def csv_file(rows, name="registry.csv"):
    data = "\n".join(rows).encode("utf-8")
    return (io.BytesIO(data), name)


VOLUMES = [f"JUAN-{i:03d}" for i in range(1, 21)]


class WebFlowTests(unittest.TestCase):
    def setUp(self):
        # 每个用例使用独立临时文件库，互不影响。
        # 关闭后台补算线程：新版上传即写修正指纹，无需补算；
        # 补算逻辑由 test_fingerprint.py 专项覆盖。
        import os
        import tempfile
        fd, self.db_path = tempfile.mkstemp(suffix=".db")
        os.close(fd)
        os.unlink(self.db_path)
        self.app = create_app(db_path=self.db_path, start_backfill=False)
        self.client = self.app.test_client()

    def tearDown(self):
        import os
        self.app = None
        if os.path.exists(self.db_path):
            os.unlink(self.db_path)

    def _upload_registry(self, rows, name="registry.csv"):
        return self.client.post(
            "/upload",
            data={"registry_file": csv_file(rows, name)},
            content_type="multipart/form-data",
            follow_redirects=True,
        )

    def test_full_upload_verify_and_persistence_flow(self):
        # 1) 首版上传（带表头、空行）。
        resp = self._upload_registry(["卷号,备注", ""] + VOLUMES[:10])
        self.assertEqual(resp.status_code, 200)
        with db.get_db(self.db_path) as conn:
            self.assertEqual(db.latest_version_id(conn), 1)
            self.assertEqual(db.get_volumes(conn, 1), VOLUMES[:10])

        # 2) 重号更正被拒绝，仍是一版，旧版可核验。
        resp = self._upload_registry(["JUAN-001", "JUAN-001", "JUAN-002"])
        self.assertIn("重号", resp.get_data(as_text=True))
        with db.get_db(self.db_path) as conn:
            self.assertEqual(db.latest_version_id(conn), 1)
            self.assertEqual(len(db.list_versions(conn)), 1)

        # 3) 空文件更正同样被拒绝。
        resp = self._upload_registry([])
        with db.get_db(self.db_path) as conn:
            self.assertEqual(db.latest_version_id(conn), 1)

        # 4) 第二版：完整 20 卷（行序打乱不影响抽样）。
        shuffled = VOLUMES[:]
        import random
        random.Random(11).shuffle(shuffled)
        resp = self._upload_registry(shuffled, name="registry_v2.csv")
        with db.get_db(self.db_path) as conn:
            self.assertEqual(db.latest_version_id(conn), 2)
            # 入库顺序保留上传行序，抽样算法本身与行序无关。
            self.assertEqual(db.get_volumes(conn, 2), shuffled)

        expected = sampling.expected_sample(VOLUMES, seed=42, quota=7)

        # 5) 正确清单核验通过。
        resp = self.client.post(
            "/verify",
            data={
                "version_id": "2",
                "seed": "42",
                "quota": "7",
                "sample_file": csv_file(expected, "sample_ok.csv"),
            },
            content_type="multipart/form-data",
        )
        text = resp.get_data(as_text=True)
        self.assertEqual(resp.status_code, 200)
        self.assertIn("核验通过", text)

        # 6) 重号清单单独报错。
        dup_list = expected + [expected[0]]
        resp = self.client.post(
            "/verify",
            data={
                "version_id": "2", "seed": "42", "quota": "7",
                "sample_file": csv_file(dup_list, "dup.csv"),
            },
            content_type="multipart/form-data",
        )
        text = resp.get_data(as_text=True)
        self.assertIn("重号报错", text)
        self.assertIn(expected[0], text)

        # 7) 漏抽 + 多抽 + 顺序颠倒。
        bad = expected[2:]
        bad[0], bad[1] = bad[1], bad[0]
        bad += ["JUAN-019"]
        resp = self.client.post(
            "/verify",
            data={
                "version_id": "2", "seed": "42", "quota": "7",
                "sample_file": csv_file(bad, "bad.csv"),
            },
            content_type="multipart/form-data",
        )
        text = resp.get_data(as_text=True)
        self.assertIn("核验不符", text)
        self.assertIn("漏抽卷号", text)
        self.assertIn("多抽卷号", text)
        self.assertIn("JUAN-019", text)
        self.assertIn("不一致", text)

        # 8) 核验记录已留存。
        with db.get_db(self.db_path) as conn:
            rows = db.list_verifications(conn)
            self.assertEqual(len(rows), 3)
            self.assertEqual(rows[0]["selected_version_id"], 2)

    def test_version_mismatch_reports_matching_old_version(self):
        # 第 1 版：10 卷；第 2 版：20 卷。
        self._upload_registry(VOLUMES[:10])
        self._upload_registry(VOLUMES)
        # 外包方实际上按第 1 版抽样，却声称按第 2 版核验。
        uploaded = sampling.expected_sample(VOLUMES[:10], seed=8, quota=6)
        resp = self.client.post(
            "/verify",
            data={
                "version_id": "2", "seed": "8", "quota": "6",
                "sample_file": csv_file(uploaded, "wrong_version.csv"),
            },
            content_type="multipart/form-data",
        )
        text = resp.get_data(as_text=True)
        self.assertIn("核验不符", text)
        self.assertIn("旧版反查", text)
        # 第 1 版应被识别为能按原顺序抽出该清单的版本。
        self.assertIn("第 1 版", text)

    def test_form_validation_errors(self):
        self._upload_registry(VOLUMES[:5])
        # 非整数种子。
        resp = self.client.post(
            "/verify",
            data={
                "version_id": "1", "seed": "abc", "quota": "3",
                "sample_file": csv_file(["X"], "x.csv"),
            },
            content_type="multipart/form-data",
        )
        self.assertEqual(resp.status_code, 400)
        self.assertIn("种子必须是整数", resp.get_data(as_text=True))

        # 名额为 0。
        resp = self.client.post(
            "/verify",
            data={
                "version_id": "1", "seed": "1", "quota": "0",
                "sample_file": csv_file(["X"], "x.csv"),
            },
            content_type="multipart/form-data",
        )
        self.assertEqual(resp.status_code, 400)

        # 不存在的版号。
        resp = self.client.post(
            "/verify",
            data={
                "version_id": "99", "seed": "1", "quota": "3",
                "sample_file": csv_file(["X"], "x.csv"),
            },
            content_type="multipart/form-data",
        )
        self.assertEqual(resp.status_code, 400)
        self.assertIn("不存在或尚未生效", resp.get_data(as_text=True))

    def test_negative_seed_accepted(self):
        self._upload_registry(VOLUMES[:8])
        expected = sampling.expected_sample(VOLUMES[:8], seed=-17, quota=4)
        resp = self.client.post(
            "/verify",
            data={
                "version_id": "1", "seed": "-17", "quota": "4",
                "sample_file": csv_file(expected, "neg.csv"),
            },
            content_type="multipart/form-data",
        )
        self.assertIn("核验通过", resp.get_data(as_text=True))

    def test_non_utf8_and_garbage_uploads_are_rejected(self):
        # GBK 编码且不含 UTF-8 合法序列的字节，应被拒绝且不生成版本。
        gbk_bytes = "卷号\n第一卷\n".encode("gbk")
        resp = self.client.post(
            "/upload",
            data={"registry_file": (io.BytesIO(gbk_bytes), "gbk.csv")},
            content_type="multipart/form-data",
            follow_redirects=True,
        )
        self.assertIn("UTF-8", resp.get_data(as_text=True))
        with db.get_db(self.db_path) as conn:
            self.assertIsNone(db.latest_version_id(conn))

        # 核验清单同样拒绝非 UTF-8 文件。
        self._upload_registry(VOLUMES[:5])
        resp = self.client.post(
            "/verify",
            data={
                "version_id": "1", "seed": "1", "quota": "2",
                "sample_file": (io.BytesIO(gbk_bytes), "gbk.csv"),
            },
            content_type="multipart/form-data",
        )
        self.assertIn("UTF-8", resp.get_data(as_text=True))

    def test_version_detail_page(self):
        self._upload_registry(VOLUMES[:3])
        resp = self.client.get("/versions/1")
        self.assertEqual(resp.status_code, 200)
        self.assertIn("JUAN-001", resp.get_data(as_text=True))
        resp = self.client.get("/versions/999", follow_redirects=True)
        self.assertEqual(resp.status_code, 200)
        self.assertIn("不存在", resp.get_data(as_text=True))


if __name__ == "__main__":
    unittest.main(verbosity=2)
