"""证据快照冻结占位（DD09，Wave 1 骨架）。

快照记录输入行清单、分区、原始行键、结构版本、身份规则版本与预期数量；
输出失败也保留行。快照内容不可覆盖，只能新建版本。
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

#: 行级处理状态（设计 §8.1 第一、二条）。
ROW_PENDING = "pending"
ROW_PROCESSED = "processed"
ROW_MISSING = "missing"
ROW_DUPLICATE = "duplicate"
ROW_IDENTITY_PENDING = "identity_pending"
ROW_FAILED = "failed"
ROW_INCOMPARABLE = "incomparable"

#: 清单版本常量（占位；真实版本在实现时按契约固定）。
MANIFEST_VERSION = 1


@dataclass(frozen=True)
class SnapshotRow:
    """快照中的单条输入行记录。"""

    row_key: str
    partition: str
    structure_version: str | None = None
    identity_rule_version: str | None = None
    status: str = ROW_PENDING
    source_ref: str | None = None
    record_ref: str | None = None


@dataclass(frozen=True)
class EvidenceSnapshot:
    """冻结后的证据快照；``snapshot_ref`` 一经生成不可变。"""

    snapshot_id: str
    campaign_id: str
    revision: int
    snapshot_ref: str
    manifest_version: int = MANIFEST_VERSION
    protocol_ref: str | None = None
    expected_total: int | None = None
    expected_partitions: tuple[str, ...] = ()
    rows: tuple[SnapshotRow, ...] = ()
    manifest_digest: str = ""
    metadata: Mapping[str, Any] = field(default_factory=dict)


def compute_manifest_digest(rows: Sequence[SnapshotRow]) -> str:
    """对行清单的稳定字段计算摘要，用于核对快照一致性（纯函数）。"""
    payload = [
        {
            "row_key": row.row_key,
            "partition": row.partition,
            "structure_version": row.structure_version,
            "identity_rule_version": row.identity_rule_version,
            "record_ref": row.record_ref,
        }
        for row in sorted(rows, key=lambda item: (item.partition, item.row_key))
    ]
    serialized = json.dumps(
        payload,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(serialized.encode("utf-8")).hexdigest()


class EvidenceSnapshotService:
    """证据快照服务端口（占位，实现留待后续 Wave）。"""

    async def freeze_snapshot(
        self,
        *,
        campaign_id: str,
        revision: int,
        protocol_ref: str | None = None,
        expected_partitions: Sequence[str] = (),
        expected_total: int | None = None,
    ) -> EvidenceSnapshot:
        """冻结输入与比较依据，返回带 ``manifest_digest`` 的不可变快照。

        实现须保留失败行、记录重复来源与身份待定口径，不覆盖既有快照。
        """
        raise NotImplementedError("Wave 1 skeleton: freeze_snapshot")
