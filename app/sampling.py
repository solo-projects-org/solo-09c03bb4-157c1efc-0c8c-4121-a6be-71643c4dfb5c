# -*- coding: utf-8 -*-
"""档案馆抽卷核验核心算法（不依赖 Flask / 数据库，便于单元测试）。

核验规则（与需求一一对应）：

1. 对底册中每个卷号 v，把 ``种子整数 + ":" + 卷号`` 依次拼接，用 UTF-8
   编码后计算 SHA-256 摘要；
2. 按摘要的十六进制字符串升序排列全部卷号（同摘要再按卷号本身升序，
   保证结果确定、与底册行序无关），取前 N 个即为应抽名单；
3. 核验时把外包方按抽中顺序排列的清单与应抽名单比对，给出漏抽、
   多抽卷号，并核对共有卷号的相对顺序。
"""

from __future__ import annotations

import csv
import hashlib
import io
from dataclasses import dataclass, field, asdict
from typing import Iterable, Sequence

# 第一列若精确命中这些词（或其常见“列名”写法），则视为表头行并跳过。
_HEADER_EXACT = {
    # 中文
    "卷号", "卷", "档案号", "档号", "编号", "文号", "序号",
    "卷宗号", "案卷号", "全宗号",
    # 英文（比较时统一转小写）
    "volume", "vol", "volume_no", "vol_no", "id", "code",
    "serial", "serial_no", "number", "no", "ref", "ref_no",
    "volume id", "volume number",
}


def parse_volume_csv(raw: bytes | str) -> list[str]:
    """解析只含卷号的 CSV，返回去掉首尾空白后的卷号列表。

    - 自动剥离 UTF-8 BOM；
    - 每行取第一个非空单元格作为卷号，完全空白的行跳过；
    - 自动识别并跳过常见的中文/英文表头；
    - 仅去除卷号首尾空白，保留卷号内部字符（不“修正”业务数据）。
    """
    if isinstance(raw, bytes):
        text = raw.decode("utf-8-sig")
    else:
        text = raw.lstrip("﻿")
    reader = csv.reader(io.StringIO(text))
    volumes: list[str] = []
    for row in reader:
        cell = ""
        for candidate in row:
            if candidate and candidate.strip():
                cell = candidate.strip()
                break
        if not cell:
            continue
        if _is_header(cell) and not volumes:
            continue
        volumes.append(cell)
    return volumes


def _is_header(cell: str) -> bool:
    # 精确匹配常见列名；业务卷号（如 “卷-001”“JUAN-001”）不会被误删。
    normalized = cell.strip().lower().replace(" ", "_")
    if normalized in _HEADER_EXACT or cell.strip() in _HEADER_EXACT:
        return True
    return cell.strip().lower() in _HEADER_EXACT


def find_duplicates(items: Sequence[str]) -> list[str]:
    """按重复第二次出现的先后顺序，返回所有出现过多次的值（去重）。"""
    seen: set[str] = set()
    dupes: list[str] = []
    for item in items:
        if item in seen:
            if item not in dupes:
                dupes.append(item)
        else:
            seen.add(item)
    return dupes


def digest_for(seed: int, volume: str) -> str:
    """计算单个卷号的 SHA-256 十六进制摘要。"""
    payload = f"{seed}:{volume}".encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def sorted_volumes(volumes: Iterable[str], seed: int) -> list[str]:
    """返回按摘要升序（同摘要按卷号升序兜底）排列的全部卷号。"""
    return sorted(volumes, key=lambda v: (digest_for(seed, v), v))


def expected_sample(volumes: Iterable[str], seed: int, quota: int) -> list[str]:
    """按规则取足名额，返回应抽卷号（按抽中顺序排列）。"""
    return sorted_volumes(volumes, seed)[:quota]


@dataclass
class VerificationResult:
    """一次核验的完整结果。"""

    version_id: int | None
    seed: int
    quota: int
    uploaded: list[str]
    duplicates: list[str]
    expected: list[str]
    missing: list[str]          # 应抽未抽，按应抽顺序
    extra: list[str]            # 多抽/不在应抽名单，按上传顺序
    common: list[str]           # 双方共有卷号（应抽顺序）
    order_ok: bool
    inversions: list[list[str]] = field(default_factory=list)
    inversion_more: bool = False
    quota_exceeds_registry: bool = False
    registry_size: int = 0

    @property
    def passed(self) -> bool:
        """通过 = 无重号、无漏抽、无多抽、共有卷号相对顺序一致。"""
        return (not self.duplicates and not self.missing and not self.extra
                and self.order_ok)

    def to_dict(self) -> dict:
        data = asdict(self)
        data["passed"] = self.passed
        return data


def verify(volumes: Sequence[str], uploaded: Sequence[str],
           seed: int, quota: int,
           version_id: int | None = None) -> VerificationResult:
    """对指定底册卷号集合与上传清单执行核验。"""
    duplicates = find_duplicates(uploaded)

    registry_size = len(volumes)
    quota_exceeds = quota > registry_size
    expected = expected_sample(volumes, seed, quota)

    uploaded_set = set(uploaded)
    expected_set = set(expected)

    # 漏抽：应抽名单中未出现在上传清单里的卷号，保持应抽顺序。
    missing = [v for v in expected if v not in uploaded_set]
    # 多抽：上传清单中不在应抽名单里的卷号，保持上传出现顺序。
    extra: list[str] = []
    for v in uploaded:
        if v not in expected_set and v not in extra:
            extra.append(v)

    # 共有卷号：以应抽顺序为基准，另取其在上传清单中的位置比较相对顺序。
    common = [v for v in expected if v in uploaded_set]
    position = {v: i for i, v in enumerate(uploaded)}
    inversions: list[list[str]] = []
    order_ok = True
    for a, b in zip(common, common[1:]):
        if position[a] > position[b]:
            order_ok = False
            if len(inversions) < 100:
                inversions.append([a, b])
    inversion_more = not order_ok and len(inversions) >= 100

    return VerificationResult(
        version_id=version_id,
        seed=seed,
        quota=quota,
        uploaded=list(uploaded),
        duplicates=duplicates,
        expected=expected,
        missing=missing,
        extra=extra,
        common=common,
        order_ok=order_ok,
        inversions=inversions,
        inversion_more=inversion_more,
        quota_exceeds_registry=quota_exceeds,
        registry_size=registry_size,
    )


def find_matching_versions(candidates: Sequence[tuple[int, Sequence[str]]],
                           uploaded: Sequence[str], seed: int,
                           quota: int) -> list[dict]:
    """在候选旧版底册中，找出能按原顺序抽出这份清单的版本。

    candidates: (版号, 该版卷号列表) 的序列。
    仅当某版的应抽名单与上传清单**完全相等且顺序一致**时才命中。
    """
    matches: list[dict] = []
    for version_id, volumes in candidates:
        sample = expected_sample(volumes, seed, quota)
        if sample == list(uploaded):
            matches.append({
                "version_id": version_id,
                "registry_size": len(volumes),
                "quota_exceeds_registry": quota > len(volumes),
            })
    return matches
