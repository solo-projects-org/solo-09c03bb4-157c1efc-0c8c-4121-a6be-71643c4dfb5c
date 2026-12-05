# -*- coding: utf-8 -*-
"""抽卷算法单元测试（纯标准库，可直接 ``python -m unittest``）。"""

import hashlib
import random
import unittest

from app import sampling


ANCHOR_1 = "302fc4f5f9b1ec56b42c6aa8b5901d7101f56cbec9b2b38825dd16a3ff586c0b"
ANCHOR_2 = "c2b4063dbfcc28703792ce84472ac9f8955fba1ce7a18c762425b08ac78a4ad4"

VOLUMES = [f"JUAN-{i:03d}" for i in range(1, 21)]


class DigestTests(unittest.TestCase):
    def test_digest_matches_manual_sha256(self):
        self.assertEqual(sampling.digest_for(42, "JUAN-001"), ANCHOR_1)
        manual = hashlib.sha256("42:JUAN-001".encode("utf-8")).hexdigest()
        self.assertEqual(sampling.digest_for(42, "JUAN-001"), manual)

    def test_negative_seed_uses_plain_integer_concat(self):
        # 负种子直接拼接成 "-7:卷A-001"，UTF-8 编码后哈希。
        self.assertEqual(sampling.digest_for(-7, "卷A-001"), ANCHOR_2)
        manual = hashlib.sha256("-7:卷A-001".encode("utf-8")).hexdigest()
        self.assertEqual(ANCHOR_2, manual)


class SamplingOrderTests(unittest.TestCase):
    def test_order_independent_of_registry_row_order(self):
        rng = random.Random(20261205)
        shuffled = VOLUMES[:]
        rng.shuffle(shuffled)
        self.assertNotEqual(shuffled, VOLUMES)

        sample_a = sampling.expected_sample(VOLUMES, seed=42, quota=8)
        sample_b = sampling.expected_sample(shuffled, seed=42, quota=8)
        self.assertEqual(sample_a, sample_b)
        self.assertEqual(len(sample_a), 8)
        # 每个卷号只出现一次。
        self.assertEqual(len(sample_a), len(set(sample_a)))

    def test_full_ordering_sorted_by_digest_then_volume(self):
        ordered = sampling.sorted_volumes(VOLUMES, seed=42)
        keys = [(sampling.digest_for(42, v), v) for v in ordered]
        self.assertEqual(keys, sorted(keys))
        self.assertEqual(sorted(ordered), sorted(VOLUMES))

    def test_different_seeds_may_differ_but_are_deterministic(self):
        s1 = sampling.expected_sample(VOLUMES, seed=1, quota=10)
        s2 = sampling.expected_sample(VOLUMES, seed=2, quota=10)
        self.assertEqual(s1, sampling.expected_sample(VOLUMES, 1, 10))
        self.assertEqual(len(s1), 10)
        self.assertEqual(len(s2), 10)

    def test_quota_larger_than_registry_returns_all(self):
        sample = sampling.expected_sample(VOLUMES, seed=42, quota=999)
        self.assertEqual(sorted(sample), sorted(VOLUMES))
        self.assertEqual(len(sample), 20)

    def test_quota_zero_returns_empty(self):
        self.assertEqual(sampling.expected_sample(VOLUMES, 42, 0), [])


class CsvParseTests(unittest.TestCase):
    def test_bom_header_blank_and_multicolumn(self):
        raw = (
            "﻿卷号,备注,日期\n"
            "JUAN-001,正常,2026-01-01\n"
            "\n"
            " JUAN-002 ,缺页,\n"
            ",,\n"
            "JUAN-003, ,\n"
        ).encode("utf-8")
        self.assertEqual(
            sampling.parse_volume_csv(raw),
            ["JUAN-001", "JUAN-002", "JUAN-003"],
        )

    def test_english_header_and_whitespace(self):
        raw = b"volume_no,note\nA001,x\n A002 ,y\n"
        self.assertEqual(sampling.parse_volume_csv(raw), ["A001", "A002"])

    def test_no_header_single_column(self):
        raw = "X1\nX2\nX3\n".encode("utf-8")
        self.assertEqual(sampling.parse_volume_csv(raw), ["X1", "X2", "X3"])

    def test_chinese_volume_not_mistaken_for_header(self):
        # 只有第一行才按表头跳过；正文中的“卷”字头数据必须保留。
        raw = "卷-001\n卷-002\n".encode("utf-8")
        self.assertEqual(sampling.parse_volume_csv(raw), ["卷-001", "卷-002"])


class DuplicateTests(unittest.TestCase):
    def test_find_duplicates_reports_each_once_in_order(self):
        self.assertEqual(
            sampling.find_duplicates(["a", "b", "a", "c", "b", "a"]),
            ["a", "b"],
        )
        self.assertEqual(sampling.find_duplicates(["x", "y"]), [])


class VerifyTests(unittest.TestCase):
    def setUp(self):
        self.expected = sampling.expected_sample(VOLUMES, 42, 7)

    def test_exact_match_passes(self):
        r = sampling.verify(VOLUMES, self.expected, 42, 7, version_id=1)
        self.assertTrue(r.passed)
        self.assertEqual(r.missing, [])
        self.assertEqual(r.extra, [])
        self.assertTrue(r.order_ok)
        self.assertEqual(r.duplicates, [])

    def test_missing_and_extra(self):
        # 去掉前两个应抽卷号，再塞两个确定不在名单里的卷号。
        pool = [v for v in VOLUMES if v not in self.expected]
        self.assertGreaterEqual(len(pool), 2)
        extra_a, extra_b = pool[0], pool[1]
        uploaded = self.expected[2:] + [extra_a, extra_b]
        r = sampling.verify(VOLUMES, uploaded, 42, 7, version_id=1)
        self.assertFalse(r.passed)
        self.assertEqual(r.missing, self.expected[:2])
        self.assertEqual(r.extra, [extra_a, extra_b])
        # 共有卷号相对顺序仍一致。
        self.assertTrue(r.order_ok)

    def test_relative_order_inversion_detected(self):
        uploaded = self.expected[:]
        first, second = uploaded[1], uploaded[0]
        uploaded[0], uploaded[1] = first, second
        r = sampling.verify(VOLUMES, uploaded, 42, 7, version_id=1)
        self.assertFalse(r.passed)
        self.assertFalse(r.order_ok)
        # 逆序对以应抽顺序的两个卷号表示。
        self.assertEqual(r.inversions[0], [second, first])
        self.assertEqual(r.missing, [])
        self.assertEqual(r.extra, [])

    def test_duplicate_upload_is_separately_reported(self):
        uploaded = self.expected + [self.expected[0]]
        r = sampling.verify(VOLUMES, uploaded, 42, 7, version_id=1)
        self.assertFalse(r.passed)
        self.assertEqual(r.duplicates, [self.expected[0]])

    def test_quota_exceeds_registry_flag(self):
        r = sampling.verify(VOLUMES, VOLUMES, 42, 999, version_id=1)
        self.assertTrue(r.quota_exceeds_registry)
        self.assertEqual(r.expected, sampling.sorted_volumes(VOLUMES, 42))

    def test_to_dict_is_json_friendly(self):
        r = sampling.verify(VOLUMES, self.expected, 42, 7, version_id=1)
        import json
        payload = json.dumps(r.to_dict(), ensure_ascii=False)
        self.assertIn("passed", json.loads(payload))


class MatchingVersionsTests(unittest.TestCase):
    def test_matches_regardless_of_row_order_and_lists_old_versions(self):
        v1 = VOLUMES[:]
        v2 = VOLUMES[:] + ["JUAN-021"]  # 新版多一卷
        v3 = ["OTHER-1", "OTHER-2", "OTHER-3"]
        shuffled_v1 = VOLUMES[:]
        random.Random(7).shuffle(shuffled_v1)

        uploaded = sampling.expected_sample(v1, seed=99, quota=6)

        matches = sampling.find_matching_versions(
            candidates=[(1, v1), (2, v2), (3, v3), (4, shuffled_v1)],
            uploaded=uploaded, seed=99, quota=6,
        )
        hit_ids = {m["version_id"] for m in matches}
        # v1 与仅换了行序的 v4 都能抽出同一名单；v2/v3 不能。
        self.assertEqual(hit_ids, {1, 4})

    def test_duplicate_upload_matches_nothing(self):
        uploaded = sampling.expected_sample(VOLUMES, 5, 4) + ["X"]
        matches = sampling.find_matching_versions(
            [(1, VOLUMES)], uploaded, seed=5, quota=4,
        )
        self.assertEqual(matches, [])


if __name__ == "__main__":
    unittest.main(verbosity=2)
