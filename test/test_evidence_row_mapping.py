"""DEV02 行级证据映射验收测试（纯逻辑，不连 DB、不访问网络）。"""

from __future__ import annotations

from app.services.evidence.coverage import (
    GAP_DUPLICATE_ROWS,
    GAP_MISSING_PARTITION,
    GAP_MISSING_ROWS,
    GAP_UNKNOWN_TOTAL,
)
from app.services.evidence.row_mapping import (
    REASON_ARTIFACT_REF_MISMATCH,
    REASON_ARTIFACT_REF_MISSING,
    REASON_ARTIFACT_REF_NOT_FOUND,
    REASON_ARTIFACT_VERSION_MISMATCH,
    REASON_BATCH_REF_MISSING,
    REASON_DUPLICATE_OBSERVATIONS,
    REASON_EVIDENCE_CONFLICT,
    REASON_EXPECTED_DUPLICATE_ROWS,
    REASON_FAILED_ROWS,
    REASON_IDENTITY_PENDING_ROWS,
    REASON_IDENTITY_RULE_VERSION_MISMATCH,
    REASON_METRIC_MISMATCH,
    REASON_PARTITION_SET_MISMATCH,
    REASON_RAW_ROW_AMBIGUOUS,
    REASON_RAW_ROW_LOCATION_MISMATCH,
    REASON_RAW_ROW_NOT_FOUND,
    REASON_RECORD_REF_MISMATCH,
    REASON_SOURCE_REF_MISMATCH,
    REASON_SOURCE_REF_MISSING,
    REASON_STRUCTURE_VERSION_MISMATCH,
    REASON_TASK_REF_MISMATCH,
    REASON_TASK_REF_MISSING,
    REASON_TASK_REF_NOT_FOUND,
    REASON_TASK_VERSION_MISMATCH,
    REASON_TOTAL_MISMATCH,
    REASON_TRACE_AMBIGUOUS,
    REASON_TRACE_INCOMPLETE_LOCATION,
    REASON_TRACE_QUERY_REQUIRED,
    REASON_TRACE_RECORD_NOT_FOUND,
    REASON_UNATTRIBUTED_DUPLICATE_OBSERVATIONS,
    REASON_UNATTRIBUTED_OBSERVATIONS,
    REASON_UNMAPPED_ROWS,
    ROW_EVIDENCE_CONFLICT,
    ROW_EXPECTED_DUPLICATE,
    ExternalRowReference,
    RawRowRef,
    RowEvidenceRecord,
    reconcile_row_mapping,
    trace_unmapped_record,
    validate_external_row_reference,
)
from app.services.evidence.snapshot import (
    ROW_DUPLICATE,
    ROW_FAILED,
    ROW_IDENTITY_PENDING,
    ROW_MISSING,
    ROW_PROCESSED,
)


def _raw(partition: str, index: int, **overrides: object) -> RawRowRef:
    """构造带完整原始定位的预期输入行。"""
    values: dict[str, object] = {
        "partition": partition,
        "row_key": f"L{index}",
        "source_ref": f"src-{partition}",
        "record_ref": f"{partition}:r{index}",
        "structure_version": "sv-1",
        "identity_rule_version": "ir-1",
        "expected_metric": "ic50",
        "metric_name": "IC50",
    }
    values.update(overrides)
    return RawRowRef(**values)


def _obs(raw: RawRowRef, **overrides: object) -> RowEvidenceRecord:
    """基于预期行构造一条观测到的映射记录。"""
    values: dict[str, object] = {
        "partition": raw.partition,
        "row_key": raw.row_key,
        "candidate_ref": f"cand-{raw.row_key}",
        "metric_code": raw.metric_name,
        "metric_value": 1.0,
        "source_ref": raw.source_ref,
        "record_ref": raw.record_ref,
        "status": ROW_PROCESSED,
        "structure_version": raw.structure_version,
        "identity_rule_version": raw.identity_rule_version,
    }
    values.update(overrides)
    return RowEvidenceRecord(**values)


def test_missing_and_duplicate_rows_do_not_cancel():
    expected = [_raw("a1", index) for index in range(1, 5002)]
    # 观测到 L1..L5000 共 5000 个不同预期行，其中 L1000 有两条来源记录（重复），
    # 最后一行 L5001 未被观测到。
    observed = [_obs(row) for row in expected[:5000]]
    observed.append(
        _obs(
            expected[999],
            source_ref="src-mirror",
            record_ref="a1:r1000-mirror",
            candidate_ref="cand-L1000",
        )
    )

    result = reconcile_row_mapping(
        expected,
        observed,
        expected_partitions=("a1",),
        expected_total=5001,
    )

    assert result.input_rows == 5001
    assert result.missing_rows == 1
    assert result.duplicate_rows == 1
    assert result.missing_rows + result.duplicate_rows == 2
    assert result.partial is True
    assert result.can_claim_full_scan is False
    assert GAP_MISSING_ROWS in result.reasons
    assert GAP_DUPLICATE_ROWS in result.reasons

    missing_keys = {ref.row_key for ref in result.missing_row_refs}
    assert missing_keys == {"L5001"}
    assert "L5001" in missing_keys
    assert result.missing_row_refs[0].record_ref == "a1:r5001"

    entries = {entry.raw_row.row_key: entry for entry in result.rows}
    assert len(result.rows) == 5001
    assert entries["L5001"].status == ROW_MISSING
    assert entries["L5001"].observed_count == 0
    assert entries["L1000"].status == ROW_DUPLICATE
    assert entries["L1000"].observed_count == 2
    assert entries["L1"].status == ROW_PROCESSED


def test_full_coverage_clean_scan_allows_full_scan_claim():
    expected = [_raw("a1", 1), _raw("a1", 2), _raw("a2", 3)]
    observed = [
        _obs(expected[0], candidate_ref="cand-shared"),
        _obs(expected[1], candidate_ref="cand-shared"),
        _obs(expected[2], candidate_ref="cand-other"),
    ]

    result = reconcile_row_mapping(
        expected,
        observed,
        expected_partitions=("a1", "a2"),
        expected_total=3,
    )

    assert result.partial is False
    assert result.can_claim_full_scan is True
    assert result.total_unknown is False
    assert result.reasons == ()
    assert result.missing_rows == 0
    assert result.duplicate_rows == 0
    assert result.unmapped_rows == 0
    assert result.missing_partitions == ()
    assert result.unique_candidates == 2
    assert result.duplicate_sources == 0
    assert result.identity_pending_rows == 0
    assert result.processed_rows == 3
    assert all(entry.status == ROW_PROCESSED for entry in result.rows)
    keys = [(entry.raw_row.partition, entry.raw_row.row_key) for entry in result.rows]
    assert keys == sorted(keys)


def test_metrics_accounting_for_multi_source_identity_pending_and_duplicates():
    row1 = _raw("a1", 1)
    row2 = _raw("a1", 2)
    row3 = _raw("a1", 3)
    row4 = _raw("a1", 4)
    expected = [row1, row2, row3, row4]
    observed = [
        _obs(row1, source_ref="src-1", record_ref="a1:r1-a", candidate_ref="cand-shared"),
        _obs(row1, source_ref="src-2", record_ref="a1:r1-b", candidate_ref="cand-shared"),
        _obs(row2, status=ROW_IDENTITY_PENDING, candidate_ref=None),
        _obs(row3, candidate_ref="cand-shared"),
        _obs(row4, candidate_ref="cand-other"),
    ]

    result = reconcile_row_mapping(
        expected,
        observed,
        expected_partitions=("a1",),
        expected_total=4,
    )

    assert result.unique_candidates == 2
    assert result.duplicate_rows == 1
    assert result.duplicate_sources == 2
    assert result.duplicate_extra_records == 1
    assert result.identity_pending_rows == 1
    assert result.processed_rows == 2
    assert result.partial is True
    assert result.can_claim_full_scan is False
    assert GAP_DUPLICATE_ROWS in result.reasons
    assert REASON_IDENTITY_PENDING_ROWS in result.reasons


def test_missing_partition_marks_partial():
    expected = [_raw("a1", 1), _raw("a1", 2)]
    observed = [_obs(expected[0]), _obs(expected[1])]

    result = reconcile_row_mapping(
        expected,
        observed,
        expected_partitions=("a1", "a2"),
        expected_total=2,
    )

    assert result.missing_partitions == ("a2",)
    assert result.partial is True
    assert result.can_claim_full_scan is False
    assert GAP_MISSING_PARTITION in result.reasons


def test_unknown_total_blocks_full_scan_claim():
    expected = [_raw("a1", 1)]
    observed = [_obs(expected[0])]

    result = reconcile_row_mapping(
        expected,
        observed,
        expected_partitions=("a1",),
        expected_total=None,
    )

    assert result.total_unknown is True
    assert result.partial is True
    assert result.can_claim_full_scan is False
    assert GAP_UNKNOWN_TOTAL in result.reasons


def test_expected_total_mismatch_blocks_full_scan_claim():
    expected = [_raw("a1", 1)]
    observed = [_obs(expected[0])]

    result = reconcile_row_mapping(
        expected,
        observed,
        expected_partitions=("a1",),
        expected_total=2,
    )

    assert result.total_unknown is False
    assert result.partial is True
    assert result.can_claim_full_scan is False
    assert REASON_TOTAL_MISMATCH in result.reasons


def test_unmapped_and_failed_records_can_be_traced_to_raw_row():
    expected = [_raw("a1", 1), _raw("a1", 2)]
    observed = [
        _obs(expected[0]),
        _obs(expected[1], status=ROW_FAILED),
        RowEvidenceRecord(
            partition="a1",
            row_key="L9999",
            candidate_ref="cand-x",
            metric_code="IC50",
            metric_value=0.5,
            source_ref="src-ext",
            record_ref="rec-9999",
            status=ROW_FAILED,
            structure_version="sv-2",
            identity_rule_version="ir-3",
        ),
    ]

    result = reconcile_row_mapping(
        expected,
        observed,
        expected_partitions=("a1",),
        expected_total=2,
    )

    assert result.unmapped_rows == 1
    assert result.partial is True
    assert result.can_claim_full_scan is False
    assert REASON_UNMAPPED_ROWS in result.reasons
    assert REASON_FAILED_ROWS in result.reasons
    assert len(result.unmapped_records) == 1

    trace = trace_unmapped_record(result, record_ref="rec-9999")
    assert trace.found is True
    assert trace.reason is None
    raw = trace.raw_row
    assert raw is not None
    assert raw.partition == "a1"
    assert raw.row_key == "L9999"
    assert raw.source_ref == "src-ext"
    assert raw.record_ref == "rec-9999"
    assert raw.structure_version == "sv-2"
    assert raw.identity_rule_version == "ir-3"

    by_key = trace_unmapped_record(result, row_key="L9999")
    assert by_key.found is True
    assert by_key.raw_row == raw

    failed_trace = trace_unmapped_record(result, record_ref="a1:r2")
    assert failed_trace.found is True
    assert failed_trace.raw_row is not None
    assert failed_trace.raw_row.row_key == "L2"
    assert failed_trace.raw_row.structure_version == "sv-1"
    assert failed_trace.raw_row.identity_rule_version == "ir-1"

    missing_trace = trace_unmapped_record(result, record_ref="rec-unknown")
    assert missing_trace.found is False
    assert missing_trace.raw_row is None
    assert missing_trace.reason == REASON_TRACE_RECORD_NOT_FOUND

    no_query = trace_unmapped_record(result)
    assert no_query.found is False
    assert no_query.raw_row is None
    assert no_query.reason == REASON_TRACE_QUERY_REQUIRED


def test_validate_external_reference_checks_refs_without_fabricating_task():
    known = [
        RawRowRef(
            partition="a1",
            row_key="L1",
            source_ref="src-1",
            record_ref="a1:r1",
            structure_version="sv-1",
            identity_rule_version="ir-1",
        )
    ]
    artifact_refs = ("art-1",)
    task_refs = ("task-1",)

    internal_ref = ExternalRowReference(
        partition="a1",
        row_key="L1",
        source_ref="src-1",
        record_ref="a1:r1",
        structure_version="sv-1",
        identity_rule_version="ir-1",
        artifact_ref="art-1",
        task_ref="task-1",
        external=False,
    )
    ok = validate_external_row_reference(
        internal_ref,
        known_raw_rows=known,
        artifact_refs=artifact_refs,
        task_refs=task_refs,
    )
    assert ok.valid is True
    assert ok.reasons == ()
    assert ok.raw_row == known[0]
    assert ok.task_ref == "task-1"
    assert ok.external is False

    external_ref = ExternalRowReference(
        partition="a1",
        row_key="L1",
        source_ref="src-1",
        record_ref="a1:r1",
        structure_version="sv-1",
        identity_rule_version="ir-1",
        artifact_ref="art-1",
        task_ref=None,
        batch_ref="batch-7",
        external=True,
    )
    ext_ok = validate_external_row_reference(
        external_ref,
        known_raw_rows=known,
        artifact_refs=artifact_refs,
        task_refs=(),
    )
    assert ext_ok.valid is True
    assert ext_ok.reasons == ()
    assert ext_ok.external is True
    assert ext_ok.batch_ref == "batch-7"
    assert ext_ok.task_ref is None

    unknown_row = ExternalRowReference(
        partition="a1",
        row_key="L404",
        source_ref="src-1",
        structure_version="sv-1",
        identity_rule_version="ir-1",
        artifact_ref="art-1",
        task_ref="task-1",
        external=False,
    )
    bad_row = validate_external_row_reference(
        unknown_row,
        known_raw_rows=known,
        artifact_refs=artifact_refs,
        task_refs=task_refs,
    )
    assert bad_row.valid is False
    assert REASON_RAW_ROW_NOT_FOUND in bad_row.reasons

    bad_source = ExternalRowReference(
        partition="a1",
        row_key="L1",
        source_ref="src-X",
        record_ref="a1:r1",
        structure_version="sv-1",
        identity_rule_version="ir-1",
        artifact_ref="art-1",
        task_ref="task-1",
        external=False,
    )
    assert REASON_SOURCE_REF_MISMATCH in validate_external_row_reference(
        bad_source,
        known_raw_rows=known,
        artifact_refs=artifact_refs,
        task_refs=task_refs,
    ).reasons

    bad_record = ExternalRowReference(
        partition="a1",
        row_key="L1",
        source_ref="src-1",
        record_ref="a1:rX",
        structure_version="sv-1",
        identity_rule_version="ir-1",
        artifact_ref="art-1",
        task_ref="task-1",
        external=False,
    )
    assert REASON_RECORD_REF_MISMATCH in validate_external_row_reference(
        bad_record,
        known_raw_rows=known,
        artifact_refs=artifact_refs,
        task_refs=task_refs,
    ).reasons

    bad_version = ExternalRowReference(
        partition="a1",
        row_key="L1",
        source_ref="src-1",
        record_ref="a1:r1",
        structure_version="sv-2",
        identity_rule_version="ir-1",
        artifact_ref="art-1",
        task_ref="task-1",
        external=False,
    )
    assert REASON_STRUCTURE_VERSION_MISMATCH in validate_external_row_reference(
        bad_version,
        known_raw_rows=known,
        artifact_refs=artifact_refs,
        task_refs=task_refs,
    ).reasons

    bad_identity = ExternalRowReference(
        partition="a1",
        row_key="L1",
        source_ref="src-1",
        record_ref="a1:r1",
        structure_version="sv-1",
        identity_rule_version="ir-9",
        artifact_ref="art-1",
        task_ref="task-1",
        external=False,
    )
    assert REASON_IDENTITY_RULE_VERSION_MISMATCH in validate_external_row_reference(
        bad_identity,
        known_raw_rows=known,
        artifact_refs=artifact_refs,
        task_refs=task_refs,
    ).reasons

    bad_artifact = ExternalRowReference(
        partition="a1",
        row_key="L1",
        source_ref="src-1",
        record_ref="a1:r1",
        structure_version="sv-1",
        identity_rule_version="ir-1",
        artifact_ref="art-9",
        task_ref="task-1",
        external=False,
    )
    assert REASON_ARTIFACT_REF_NOT_FOUND in validate_external_row_reference(
        bad_artifact,
        known_raw_rows=known,
        artifact_refs=artifact_refs,
        task_refs=task_refs,
    ).reasons

    missing_artifact = ExternalRowReference(
        partition="a1",
        row_key="L1",
        source_ref="src-1",
        record_ref="a1:r1",
        structure_version="sv-1",
        identity_rule_version="ir-1",
        artifact_ref=None,
        task_ref="task-1",
        external=False,
    )
    assert REASON_ARTIFACT_REF_MISSING in validate_external_row_reference(
        missing_artifact,
        known_raw_rows=known,
        artifact_refs=artifact_refs,
        task_refs=task_refs,
    ).reasons

    missing_task = ExternalRowReference(
        partition="a1",
        row_key="L1",
        source_ref="src-1",
        record_ref="a1:r1",
        structure_version="sv-1",
        identity_rule_version="ir-1",
        artifact_ref="art-1",
        task_ref=None,
        external=False,
    )
    missing_task_result = validate_external_row_reference(
        missing_task,
        known_raw_rows=known,
        artifact_refs=artifact_refs,
        task_refs=task_refs,
    )
    assert missing_task_result.valid is False
    assert REASON_TASK_REF_MISSING in missing_task_result.reasons
    assert missing_task_result.task_ref is None

    external_missing_batch = ExternalRowReference(
        partition="a1",
        row_key="L1",
        source_ref="src-1",
        record_ref="a1:r1",
        structure_version="sv-1",
        identity_rule_version="ir-1",
        artifact_ref="art-1",
        task_ref=None,
        batch_ref=None,
        external=True,
    )
    assert REASON_BATCH_REF_MISSING in validate_external_row_reference(
        external_missing_batch,
        known_raw_rows=known,
        artifact_refs=artifact_refs,
        task_refs=(),
    ).reasons

    external_missing_source = ExternalRowReference(
        partition="a1",
        row_key="L1",
        source_ref=None,
        record_ref="a1:r1",
        structure_version="sv-1",
        identity_rule_version="ir-1",
        artifact_ref="art-1",
        task_ref=None,
        batch_ref="batch-7",
        external=True,
    )
    assert REASON_SOURCE_REF_MISSING in validate_external_row_reference(
        external_missing_source,
        known_raw_rows=known,
        artifact_refs=artifact_refs,
        task_refs=(),
    ).reasons

    unknown_task = ExternalRowReference(
        partition="a1",
        row_key="L1",
        source_ref="src-1",
        record_ref="a1:r1",
        structure_version="sv-1",
        identity_rule_version="ir-1",
        artifact_ref="art-1",
        task_ref="task-404",
        external=False,
    )
    assert REASON_TASK_REF_NOT_FOUND in validate_external_row_reference(
        unknown_task,
        known_raw_rows=known,
        artifact_refs=artifact_refs,
        task_refs=task_refs,
    ).reasons


def test_reconcile_is_deterministic():
    expected = [_raw("a2", 2), _raw("a1", 1), _raw("a2", 1)]
    observed = [
        _obs(expected[0], source_ref="s2"),
        _obs(expected[1], source_ref="s1"),
        _obs(expected[2], source_ref="s3"),
        _obs(expected[0], source_ref="s2-mirror", record_ref="a2:r2-mirror"),
    ]

    first = reconcile_row_mapping(
        expected,
        observed,
        expected_partitions=("a1", "a2"),
        expected_total=3,
    )
    second = reconcile_row_mapping(
        list(reversed(expected)),
        list(reversed(observed)),
        expected_partitions=("a2", "a1"),
        expected_total=3,
    )

    assert first == second
    keys = [(entry.raw_row.partition, entry.raw_row.row_key) for entry in first.rows]
    assert keys == sorted(keys)
    assert keys == [("a1", "L1"), ("a2", "L1"), ("a2", "L2")]


def test_expected_duplicate_rows_keep_independent_entries_and_block_full_scan():
    row_a = _raw("a1", 1, source_ref="src-a", record_ref="a1:r1-a")
    row_b = _raw("a1", 1, source_ref="src-b", record_ref="a1:r1-b")
    row_c = _raw("a1", 2)
    expected = [row_a, row_b, row_c]
    observed = [_obs(row_a), _obs(row_c)]

    result = reconcile_row_mapping(
        expected,
        observed,
        expected_partitions=("a1",),
        expected_total=3,
    )

    assert result.input_rows == 3
    assert len(result.rows) == 3
    assert result.expected_duplicate_rows == 2
    assert result.expected_duplicate_keys == (("a1", "L1"),)
    assert {ref.record_ref for ref in result.expected_duplicate_row_refs} == {
        "a1:r1-a",
        "a1:r1-b",
    }
    duplicate_entries = [entry for entry in result.rows if entry.raw_row.row_key == "L1"]
    assert len(duplicate_entries) == 2
    assert all(entry.status == ROW_EXPECTED_DUPLICATE for entry in duplicate_entries)
    assert {entry.raw_row.record_ref for entry in duplicate_entries} == {
        "a1:r1-a",
        "a1:r1-b",
    }
    # 观测只归属到定位匹配的输入项，不复制整组计数。
    entries_by_record_ref = {
        entry.raw_row.record_ref: entry for entry in duplicate_entries
    }
    assert entries_by_record_ref["a1:r1-a"].observed_count == 1
    assert entries_by_record_ref["a1:r1-a"].record_refs == ("a1:r1-a",)
    assert entries_by_record_ref["a1:r1-b"].observed_count == 0
    assert entries_by_record_ref["a1:r1-b"].record_refs == ()

    unique_entry = next(entry for entry in result.rows if entry.raw_row.row_key == "L2")
    assert unique_entry.status == ROW_PROCESSED
    assert result.processed_rows == 1
    assert result.missing_rows == 0
    assert result.duplicate_rows == 0
    assert result.partial is True
    assert result.can_claim_full_scan is False
    assert REASON_EXPECTED_DUPLICATE_ROWS in result.reasons
    # 每条预期输入行恰好一个处理状态，摘要与行清单自洽。
    assert (
        result.processed_rows
        + result.failed_rows
        + result.incomparable_rows
        + result.identity_pending_rows
        + result.conflict_rows
        + result.missing_rows
        + result.duplicate_rows
        + result.expected_duplicate_rows
    ) == result.input_rows == len(result.rows)


def test_trace_row_key_across_partitions_reports_ambiguity():
    row_a1 = _raw("a1", 1)
    row_a2 = _raw("a2", 1)
    expected = [row_a1, row_a2]
    observed = [
        _obs(row_a1),
        _obs(row_a2),
        RowEvidenceRecord(
            partition="a1",
            row_key="X1",
            candidate_ref="cand-a1",
            source_ref="src-a1",
            record_ref="rec-a1",
            status=ROW_FAILED,
        ),
        RowEvidenceRecord(
            partition="a2",
            row_key="X1",
            candidate_ref="cand-a2",
            source_ref="src-a2",
            record_ref="rec-a2",
            status=ROW_FAILED,
        ),
    ]

    result = reconcile_row_mapping(
        expected,
        observed,
        expected_partitions=("a1", "a2"),
        expected_total=2,
    )

    ambiguous = trace_unmapped_record(result, row_key="X1")
    assert ambiguous.found is False
    assert ambiguous.raw_row is None
    assert ambiguous.record is None
    assert ambiguous.reason == REASON_TRACE_AMBIGUOUS
    assert ambiguous.matched_count == 2
    assert {record.partition for record in ambiguous.candidates} == {"a1", "a2"}

    ambiguous_expected = trace_unmapped_record(result, row_key="L1")
    assert ambiguous_expected.found is False
    assert ambiguous_expected.raw_row is None
    assert ambiguous_expected.reason == REASON_TRACE_AMBIGUOUS
    assert ambiguous_expected.matched_count == 2

    scoped_a1 = trace_unmapped_record(result, row_key="X1", partition="a1")
    assert scoped_a1.found is True
    assert scoped_a1.reason is None
    assert scoped_a1.raw_row is not None
    assert scoped_a1.raw_row.partition == "a1"
    assert scoped_a1.raw_row.record_ref == "rec-a1"

    scoped_l1_a2 = trace_unmapped_record(result, row_key="L1", partition="a2")
    assert scoped_l1_a2.found is True
    assert scoped_l1_a2.raw_row is not None
    assert scoped_l1_a2.raw_row.partition == "a2"
    assert scoped_l1_a2.raw_row.record_ref == "a2:r1"

    by_ref = trace_unmapped_record(result, record_ref="rec-a2")
    assert by_ref.found is True
    assert by_ref.raw_row is not None
    assert by_ref.raw_row.partition == "a2"
    assert by_ref.raw_row.record_ref == "rec-a2"


def test_external_reference_requires_batch_and_source_even_with_task_ref():
    known = [
        RawRowRef(
            partition="a1",
            row_key="L1",
            source_ref="src-1",
            record_ref="a1:r1",
            structure_version="sv-1",
            identity_rule_version="ir-1",
        )
    ]
    artifact_refs = ("art-1",)
    task_refs = ("task-1",)

    missing_batch = ExternalRowReference(
        partition="a1",
        row_key="L1",
        source_ref="src-1",
        record_ref="a1:r1",
        structure_version="sv-1",
        identity_rule_version="ir-1",
        artifact_ref="art-1",
        task_ref="task-1",
        batch_ref=None,
        external=True,
    )
    missing_batch_result = validate_external_row_reference(
        missing_batch,
        known_raw_rows=known,
        artifact_refs=artifact_refs,
        task_refs=task_refs,
    )
    assert missing_batch_result.valid is False
    assert REASON_BATCH_REF_MISSING in missing_batch_result.reasons

    missing_source = ExternalRowReference(
        partition="a1",
        row_key="L1",
        source_ref=None,
        record_ref="a1:r1",
        structure_version="sv-1",
        identity_rule_version="ir-1",
        artifact_ref="art-1",
        task_ref="task-1",
        batch_ref="batch-7",
        external=True,
    )
    missing_source_result = validate_external_row_reference(
        missing_source,
        known_raw_rows=known,
        artifact_refs=artifact_refs,
        task_refs=task_refs,
    )
    assert missing_source_result.valid is False
    assert REASON_SOURCE_REF_MISSING in missing_source_result.reasons

    complete = ExternalRowReference(
        partition="a1",
        row_key="L1",
        source_ref="src-1",
        record_ref="a1:r1",
        structure_version="sv-1",
        identity_rule_version="ir-1",
        artifact_ref="art-1",
        task_ref="task-1",
        batch_ref="batch-7",
        external=True,
    )
    complete_result = validate_external_row_reference(
        complete,
        known_raw_rows=known,
        artifact_refs=artifact_refs,
        task_refs=task_refs,
    )
    assert complete_result.valid is True
    assert complete_result.reasons == ()
    assert complete_result.external is True
    assert complete_result.batch_ref == "batch-7"
    assert complete_result.task_ref == "task-1"
    assert complete_result.raw_row == known[0]

    unknown_task = ExternalRowReference(
        partition="a1",
        row_key="L1",
        source_ref="src-1",
        record_ref="a1:r1",
        structure_version="sv-1",
        identity_rule_version="ir-1",
        artifact_ref="art-1",
        task_ref="task-404",
        batch_ref="batch-7",
        external=True,
    )
    unknown_task_result = validate_external_row_reference(
        unknown_task,
        known_raw_rows=known,
        artifact_refs=artifact_refs,
        task_refs=task_refs,
    )
    assert unknown_task_result.valid is False
    assert REASON_TASK_REF_NOT_FOUND in unknown_task_result.reasons


def test_full_scan_supports_5001_rows_without_truncation():
    expected = [_raw("a1", index) for index in range(1, 5002)]
    observed = [_obs(row) for row in expected]

    result = reconcile_row_mapping(
        expected,
        observed,
        expected_partitions=("a1",),
        expected_total=5001,
    )

    assert result.input_rows == 5001
    assert result.processed_rows == 5001
    assert result.partial is False
    assert result.can_claim_full_scan is True
    last_entry = next(entry for entry in result.rows if entry.raw_row.row_key == "L5001")
    assert last_entry.status == ROW_PROCESSED
    assert last_entry.raw_row.record_ref == "a1:r5001"


def test_validate_external_reference_checks_artifact_and_task_metadata():
    known = [
        RawRowRef(
            partition="a1",
            row_key="L1",
            source_ref="src-1",
            record_ref="a1:r1",
            structure_version="sv-1",
            identity_rule_version="ir-1",
        )
    ]
    artifact_refs = {
        "art-1": {
            "version": "av-1",
            "partition": "a1",
            "row_key": "L1",
            "record_ref": "a1:r1",
            "source_ref": "src-1",
            "artifact_ref": "art-1",
        }
    }
    task_refs = {
        "task-1": {
            "version": "tv-1",
            "partition": "a1",
            "row_key": "L1",
            "source_ref": "src-1",
            "artifact_ref": "art-1",
            "task_ref": "task-1",
        }
    }
    base_kwargs = {
        "partition": "a1",
        "row_key": "L1",
        "source_ref": "src-1",
        "record_ref": "a1:r1",
        "structure_version": "sv-1",
        "identity_rule_version": "ir-1",
        "artifact_ref": "art-1",
        "task_ref": "task-1",
        "external": False,
    }

    valid = validate_external_row_reference(
        ExternalRowReference(artifact_version="av-1", task_version="tv-1", **base_kwargs),
        known_raw_rows=known,
        artifact_refs=artifact_refs,
        task_refs=task_refs,
    )
    assert valid.valid is True
    assert valid.reasons == ()
    assert valid.raw_row == known[0]
    assert valid.artifact_version == "av-1"
    assert valid.task_version == "tv-1"

    wrong_artifact_version = validate_external_row_reference(
        ExternalRowReference(artifact_version="av-0", task_version="tv-1", **base_kwargs),
        known_raw_rows=known,
        artifact_refs=artifact_refs,
        task_refs=task_refs,
    )
    assert wrong_artifact_version.valid is False
    assert REASON_ARTIFACT_VERSION_MISMATCH in wrong_artifact_version.reasons

    missing_artifact_version = validate_external_row_reference(
        ExternalRowReference(artifact_version=None, task_version="tv-1", **base_kwargs),
        known_raw_rows=known,
        artifact_refs=artifact_refs,
        task_refs=task_refs,
    )
    assert missing_artifact_version.valid is False
    assert REASON_ARTIFACT_VERSION_MISMATCH in missing_artifact_version.reasons

    wrong_task_version = validate_external_row_reference(
        ExternalRowReference(artifact_version="av-1", task_version="tv-0", **base_kwargs),
        known_raw_rows=known,
        artifact_refs=artifact_refs,
        task_refs=task_refs,
    )
    assert wrong_task_version.valid is False
    assert REASON_TASK_VERSION_MISMATCH in wrong_task_version.reasons

    missing_task_version = validate_external_row_reference(
        ExternalRowReference(artifact_version="av-1", task_version=None, **base_kwargs),
        known_raw_rows=known,
        artifact_refs=artifact_refs,
        task_refs=task_refs,
    )
    assert missing_task_version.valid is False
    assert REASON_TASK_VERSION_MISMATCH in missing_task_version.reasons

    unrelated_task_refs = {
        "task-2": {
            "version": "tv-1",
            "partition": "a2",
            "row_key": "L9",
            "artifact_ref": "art-1",
        }
    }
    unrelated_task_kwargs = dict(base_kwargs)
    unrelated_task_kwargs["task_ref"] = "task-2"
    unrelated_task = validate_external_row_reference(
        ExternalRowReference(
            artifact_version="av-1", task_version="tv-1", **unrelated_task_kwargs
        ),
        known_raw_rows=known,
        artifact_refs=artifact_refs,
        task_refs=unrelated_task_refs,
    )
    assert unrelated_task.valid is False
    assert REASON_TASK_REF_MISMATCH in unrelated_task.reasons

    wrong_artifact_owner = {
        "art-1": {"version": "av-1", "partition": "a1", "record_ref": "a1:r2"}
    }
    artifact_mismatch = validate_external_row_reference(
        ExternalRowReference(artifact_version="av-1", task_version="tv-1", **base_kwargs),
        known_raw_rows=known,
        artifact_refs=wrong_artifact_owner,
        task_refs=task_refs,
    )
    assert artifact_mismatch.valid is False
    assert REASON_ARTIFACT_REF_MISMATCH in artifact_mismatch.reasons

    # 序列形态仍兼容：元数据缺失时不校验版本。
    sequence_valid = validate_external_row_reference(
        ExternalRowReference(
            partition="a1",
            row_key="L1",
            source_ref="src-1",
            record_ref="a1:r1",
            structure_version="sv-1",
            identity_rule_version="ir-1",
            artifact_ref="art-1",
            artifact_version="av-ignored-without-metadata",
            task_ref="task-1",
            external=False,
        ),
        known_raw_rows=known,
        artifact_refs=("art-1",),
        task_refs=("task-1",),
    )
    assert sequence_valid.valid is True
    assert sequence_valid.reasons == ()


def test_validate_external_reference_known_duplicate_keys_are_ambiguous_or_disambiguated():
    row_a = RawRowRef(
        partition="a1",
        row_key="L1",
        source_ref="src-a",
        record_ref="a1:r1-a",
        structure_version="sv-a",
        identity_rule_version="ir-a",
    )
    row_b = RawRowRef(
        partition="a1",
        row_key="L1",
        source_ref="src-b",
        record_ref="a1:r1-b",
        structure_version="sv-b",
        identity_rule_version="ir-b",
    )
    artifact_refs = ("art-1",)
    task_refs = ("task-1",)
    ambiguous_ref = ExternalRowReference(
        partition="a1",
        row_key="L1",
        artifact_ref="art-1",
        task_ref="task-1",
        external=False,
    )
    for known in ([row_a, row_b], [row_b, row_a]):
        ambiguous = validate_external_row_reference(
            ambiguous_ref,
            known_raw_rows=known,
            artifact_refs=artifact_refs,
            task_refs=task_refs,
        )
        assert ambiguous.valid is False
        assert ambiguous.raw_row is None
        assert REASON_RAW_ROW_AMBIGUOUS in ambiguous.reasons

    disambiguated_ref = ExternalRowReference(
        partition="a1",
        row_key="L1",
        source_ref="src-a",
        record_ref="a1:r1-a",
        structure_version="sv-a",
        identity_rule_version="ir-a",
        artifact_ref="art-1",
        task_ref="task-1",
        external=False,
    )
    first = validate_external_row_reference(
        disambiguated_ref,
        known_raw_rows=[row_a, row_b],
        artifact_refs=artifact_refs,
        task_refs=task_refs,
    )
    second = validate_external_row_reference(
        disambiguated_ref,
        known_raw_rows=[row_b, row_a],
        artifact_refs=artifact_refs,
        task_refs=task_refs,
    )
    assert first == second
    assert first.valid is True
    assert first.reasons == ()
    assert first.raw_row == row_a

    non_matching_ref = ExternalRowReference(
        partition="a1",
        row_key="L1",
        source_ref="src-X",
        record_ref="a1:r1-a",
        structure_version="sv-a",
        identity_rule_version="ir-a",
        artifact_ref="art-1",
        task_ref="task-1",
        external=False,
    )
    non_matching = validate_external_row_reference(
        non_matching_ref,
        known_raw_rows=[row_a, row_b],
        artifact_refs=artifact_refs,
        task_refs=task_refs,
    )
    assert non_matching.valid is False
    assert non_matching.raw_row is None
    assert REASON_RAW_ROW_AMBIGUOUS in non_matching.reasons

    identical = validate_external_row_reference(
        disambiguated_ref,
        known_raw_rows=[row_a, row_a],
        artifact_refs=artifact_refs,
        task_refs=task_refs,
    )
    assert identical.valid is True
    assert identical.raw_row == row_a


def test_trace_duplicate_expected_rows_disambiguates_or_reports_ambiguity():
    row_a = _raw(
        "a1",
        1,
        source_ref="src-a",
        record_ref="a1:r1-a",
        structure_version="sv-a",
        identity_rule_version="ir-a",
    )
    row_b = _raw(
        "a1",
        1,
        source_ref="src-b",
        record_ref="a1:r1-b",
        structure_version="sv-b",
        identity_rule_version="ir-b",
    )
    row_c = _raw(
        "a2",
        1,
        source_ref="src-x",
        record_ref="a2:r1",
        structure_version="sv-1",
        identity_rule_version="ir-1",
    )
    row_d = _raw(
        "a2",
        1,
        source_ref="src-x",
        record_ref="a2:r1",
        structure_version="sv-2",
        identity_rule_version="ir-1",
    )
    ambiguous_record = RowEvidenceRecord(
        partition="a2",
        row_key="L1",
        source_ref="src-x",
        record_ref="a2:r1",
        status=ROW_FAILED,
    )
    result = reconcile_row_mapping(
        [row_a, row_b, row_c, row_d],
        [_obs(row_a), ambiguous_record],
        expected_partitions=("a1", "a2"),
        expected_total=4,
    )

    disambiguated = trace_unmapped_record(result, record_ref="a1:r1-a")
    assert disambiguated.found is True
    assert disambiguated.reason is None
    assert disambiguated.raw_row is not None
    assert disambiguated.raw_row.record_ref == "a1:r1-a"
    assert disambiguated.raw_row.structure_version == "sv-a"
    assert disambiguated.raw_row.identity_rule_version == "ir-a"

    ambiguous = trace_unmapped_record(result, record_ref="a2:r1")
    assert ambiguous.found is False
    assert ambiguous.raw_row is None
    assert ambiguous.reason == REASON_TRACE_AMBIGUOUS


def test_trace_single_expected_row_requires_compatible_location():
    expected = [_raw("a1", 1, structure_version="sv-exp", identity_rule_version="ir-exp")]

    # 兼容：记录自身定位与预期行一致，但缺版本字段 -> 用预期行补全。
    compatible = RowEvidenceRecord(
        partition="a1",
        row_key="L1",
        candidate_ref="cand-compat",
        source_ref="src-a1",
        record_ref="a1:r1",
        status=ROW_FAILED,
    )
    compatible_result = reconcile_row_mapping(
        expected,
        [compatible],
        expected_partitions=("a1",),
        expected_total=1,
    )
    compatible_trace = trace_unmapped_record(compatible_result, row_key="L1")
    assert compatible_trace.found is True
    assert compatible_trace.reason is None
    assert compatible_trace.raw_row is not None
    assert compatible_trace.raw_row.source_ref == "src-a1"
    assert compatible_trace.raw_row.record_ref == "a1:r1"
    assert compatible_trace.raw_row.structure_version == "sv-exp"
    assert compatible_trace.raw_row.identity_rule_version == "ir-exp"

    # 不兼容：同 (partition,row_key) 仅一条预期行，但观测来源/记录/版本不一致。
    for overrides in (
        {
            "source_ref": "src-other",
            "record_ref": "a1:r1",
            "structure_version": "sv-own",
            "identity_rule_version": "ir-own",
        },
        {
            "source_ref": "src-a1",
            "record_ref": "a1:rX",
            "structure_version": "sv-own",
            "identity_rule_version": "ir-own",
        },
        {
            "source_ref": "src-a1",
            "record_ref": "a1:r1",
            "structure_version": "sv-other",
            "identity_rule_version": "ir-own",
        },
        {
            "source_ref": "src-a1",
            "record_ref": "a1:r1",
            "structure_version": "sv-own",
            "identity_rule_version": "ir-other",
        },
    ):
        foreign = _obs(expected[0], status=ROW_FAILED, **overrides)
        result = reconcile_row_mapping(
            expected,
            [foreign],
            expected_partitions=("a1",),
            expected_total=1,
        )
        trace = trace_unmapped_record(result, row_key="L1")
        assert trace.found is True
        assert trace.reason is None
        assert trace.raw_row is not None
        # 只保留观测记录自身定位，不拼接预期行身份/版本。
        assert trace.raw_row.source_ref == overrides["source_ref"]
        assert trace.raw_row.record_ref == overrides["record_ref"]
        assert trace.raw_row.structure_version == overrides["structure_version"]
        assert trace.raw_row.identity_rule_version == overrides["identity_rule_version"]
        assert trace.raw_row.expected_metric is None

    # 不兼容且观测自身缺版本：不得用预期行版本补齐，保持缺失。
    bare_foreign = RowEvidenceRecord(
        partition="a1",
        row_key="L1",
        candidate_ref="cand-foreign",
        source_ref="src-other",
        record_ref="a1:rX",
        status=ROW_FAILED,
    )
    bare_result = reconcile_row_mapping(
        expected,
        [bare_foreign],
        expected_partitions=("a1",),
        expected_total=1,
    )
    bare_trace = trace_unmapped_record(bare_result, row_key="L1")
    assert bare_trace.found is True
    assert bare_trace.raw_row is not None
    assert bare_trace.raw_row.source_ref == "src-other"
    assert bare_trace.raw_row.record_ref == "a1:rX"
    assert bare_trace.raw_row.structure_version is None
    assert bare_trace.raw_row.identity_rule_version is None
    assert bare_trace.raw_row.expected_metric is None


def test_trace_requires_complete_record_location_or_raw_row():
    expected = [_raw("a1", 1)]
    incomplete = RowEvidenceRecord(
        partition="a1",
        row_key="L1",
        status=ROW_FAILED,
    )
    result = reconcile_row_mapping(
        expected,
        [incomplete],
        expected_partitions=("a1",),
        expected_total=1,
    )
    trace = trace_unmapped_record(result, row_key="L1")
    assert trace.found is False
    assert trace.raw_row is None
    assert trace.reason == REASON_TRACE_INCOMPLETE_LOCATION
    assert trace.record == incomplete

    equivalent_raw_row = RowEvidenceRecord(
        partition="a1",
        row_key="L1",
        raw_row=expected[0],
        status=ROW_FAILED,
    )
    result_with_raw = reconcile_row_mapping(
        expected,
        [equivalent_raw_row],
        expected_partitions=("a1",),
        expected_total=1,
    )
    found = trace_unmapped_record(result_with_raw, row_key="L1")
    assert found.found is True
    assert found.reason is None
    assert found.raw_row is not None
    assert found.raw_row.record_ref == "a1:r1"
    assert found.raw_row.source_ref == "src-a1"


def test_single_observation_evidence_conflicts_block_processed_and_full_scan():
    expected = [_raw("a1", 1)]
    cases = (
        ({"source_ref": "src-other"}, REASON_SOURCE_REF_MISMATCH),
        ({"record_ref": "a1:rX"}, REASON_RECORD_REF_MISMATCH),
        ({"structure_version": "sv-2"}, REASON_STRUCTURE_VERSION_MISMATCH),
        ({"identity_rule_version": "ir-9"}, REASON_IDENTITY_RULE_VERSION_MISMATCH),
        ({"metric_code": "Ki"}, REASON_METRIC_MISMATCH),
    )
    for overrides, expected_reason in cases:
        record = _obs(expected[0], **overrides)
        result = reconcile_row_mapping(
            expected,
            [record],
            expected_partitions=("a1",),
            expected_total=1,
        )
        assert result.conflict_rows == 1
        assert result.processed_rows == 0
        assert result.identity_pending_rows == 0
        assert result.failed_rows == 0
        assert result.partial is True
        assert result.can_claim_full_scan is False
        assert result.total_unknown is False
        assert REASON_EVIDENCE_CONFLICT in result.reasons
        assert len(result.rows) == 1
        entry = result.rows[0]
        assert entry.status == ROW_EVIDENCE_CONFLICT
        assert expected_reason in entry.conflict_reasons
        assert result.conflict_row_refs == (expected[0],)
        assert (
            result.processed_rows
            + result.failed_rows
            + result.incomparable_rows
            + result.identity_pending_rows
            + result.conflict_rows
            + result.missing_rows
            + result.duplicate_rows
            + result.expected_duplicate_rows
        ) == result.input_rows == len(result.rows)

    equivalent_metric = reconcile_row_mapping(
        expected,
        [_obs(expected[0], metric_code=" ic-50 ")],
        expected_partitions=("a1",),
        expected_total=1,
    )
    assert equivalent_metric.conflict_rows == 0
    assert equivalent_metric.processed_rows == 1
    assert equivalent_metric.can_claim_full_scan is True
    assert equivalent_metric.reasons == ()


def test_expected_duplicate_group_attributes_observations_and_exposes_duplicates():
    row_a = _raw("a1", 1, source_ref="src-a", record_ref="a1:r1-a")
    row_b = _raw("a1", 1, source_ref="src-b", record_ref="a1:r1-b")
    row_c = _raw("a1", 2)
    unattributed = RowEvidenceRecord(
        partition="a1",
        row_key="L1",
        candidate_ref="cand-x",
        source_ref="src-x",
        record_ref="a1:rX",
        status=ROW_PROCESSED,
        structure_version="sv-1",
        identity_rule_version="ir-1",
    )
    observed = [
        _obs(row_a),
        _obs(row_a, candidate_ref="cand-a-extra"),
        _obs(row_b),
        unattributed,
        _obs(row_c),
    ]
    result = reconcile_row_mapping(
        [row_a, row_b, row_c],
        observed,
        expected_partitions=("a1",),
        expected_total=3,
    )

    duplicate_entries = {
        entry.raw_row.record_ref: entry
        for entry in result.rows
        if entry.status == ROW_EXPECTED_DUPLICATE
    }
    assert duplicate_entries["a1:r1-a"].observed_count == 2
    assert duplicate_entries["a1:r1-a"].record_refs == ("a1:r1-a",)
    assert duplicate_entries["a1:r1-b"].observed_count == 1
    assert duplicate_entries["a1:r1-b"].record_refs == ("a1:r1-b",)

    assert result.unattributed_observations == 1
    assert result.unattributed_records == (unattributed,)
    assert REASON_UNATTRIBUTED_OBSERVATIONS in result.reasons
    assert result.expected_duplicate_extra_records == 1
    assert result.duplicate_extra_records == 1
    assert REASON_DUPLICATE_OBSERVATIONS in result.reasons
    assert GAP_DUPLICATE_ROWS in result.reasons
    assert result.partial is True
    assert result.can_claim_full_scan is False
    assert result.processed_rows == 1
    assert (
        result.processed_rows
        + result.failed_rows
        + result.incomparable_rows
        + result.identity_pending_rows
        + result.conflict_rows
        + result.missing_rows
        + result.duplicate_rows
        + result.expected_duplicate_rows
    ) == result.input_rows == len(result.rows)


def test_partition_set_mismatch_marks_partial_and_blocks_full_scan():
    expected = [_raw("a1", 1), _raw("a1", 2)]
    extra_partition_record = RowEvidenceRecord(
        partition="a2",
        row_key="L9",
        candidate_ref="cand-z",
        metric_code="IC50",
        source_ref="src-a2",
        record_ref="a2:r9",
        status=ROW_PROCESSED,
        structure_version="sv-1",
        identity_rule_version="ir-1",
    )
    result = reconcile_row_mapping(
        expected,
        [_obs(expected[0]), _obs(expected[1]), extra_partition_record],
        expected_partitions=("a1",),
        expected_total=2,
    )
    assert result.missing_partitions == ()
    assert result.unexpected_partitions == ("a2",)
    assert result.partial is True
    assert result.can_claim_full_scan is False
    assert REASON_PARTITION_SET_MISMATCH in result.reasons

    declared_mismatch = reconcile_row_mapping(
        [_raw("a1", 1)],
        [_obs(_raw("a1", 1))],
        expected_partitions=("a1", "a2"),
        expected_total=1,
    )
    assert declared_mismatch.missing_partitions == ("a2",)
    assert GAP_MISSING_PARTITION in declared_mismatch.reasons
    assert REASON_PARTITION_SET_MISMATCH in declared_mismatch.reasons
    assert declared_mismatch.partial is True
    assert declared_mismatch.can_claim_full_scan is False


def test_sort_keys_are_total_order_and_input_order_independent():
    expected_row = _raw("a1", 1)
    record_one = _obs(expected_row, metric_value=1.0, metadata={"z": 1})
    record_two = _obs(expected_row, metric_value=2.0, metadata={"a": 2})
    first = reconcile_row_mapping(
        [expected_row],
        [record_one, record_two],
        expected_partitions=("a1",),
        expected_total=1,
    )
    second = reconcile_row_mapping(
        [expected_row],
        [record_two, record_one],
        expected_partitions=("a1",),
        expected_total=1,
    )
    assert first == second
    assert first.observed_records == (record_one, record_two)
    assert first.rows[0].status == ROW_DUPLICATE

    row_a = _raw(
        "a1",
        1,
        source_ref="src-same",
        record_ref="a1:r1-same",
        metadata={"z": 1},
    )
    row_b = _raw(
        "a1",
        1,
        source_ref="src-same",
        record_ref="a1:r1-same",
        metadata={"a": 2},
    )
    forward = reconcile_row_mapping(
        [row_a, row_b],
        [_obs(row_a)],
        expected_partitions=("a1",),
        expected_total=2,
    )
    reversed_result = reconcile_row_mapping(
        [row_b, row_a],
        [_obs(row_a)],
        expected_partitions=("a1",),
        expected_total=2,
    )
    assert forward == reversed_result
    assert forward.expected_duplicate_row_refs == (row_b, row_a)
    assert forward.unattributed_observations == 1


def test_record_top_level_matching_raw_row_conflict_blocks_processed_and_full_scan():
    expected = [_raw("a1", 1)]
    raw_conflicts = (
        (
            RawRowRef(
                partition="a1",
                row_key="L1",
                source_ref="src-other",
                record_ref="a1:r1",
                structure_version="sv-1",
                identity_rule_version="ir-1",
                metric_name="IC50",
            ),
            REASON_SOURCE_REF_MISMATCH,
        ),
        (
            RawRowRef(
                partition="a1",
                row_key="L1",
                source_ref="src-a1",
                record_ref="a1:rX",
                structure_version="sv-1",
                identity_rule_version="ir-1",
                metric_name="IC50",
            ),
            REASON_RECORD_REF_MISMATCH,
        ),
        (
            RawRowRef(
                partition="a1",
                row_key="L1",
                source_ref="src-a1",
                record_ref="a1:r1",
                structure_version="sv-2",
                identity_rule_version="ir-1",
                metric_name="IC50",
            ),
            REASON_STRUCTURE_VERSION_MISMATCH,
        ),
        (
            RawRowRef(
                partition="a1",
                row_key="L1",
                source_ref="src-a1",
                record_ref="a1:r1",
                structure_version="sv-1",
                identity_rule_version="ir-9",
                metric_name="IC50",
            ),
            REASON_IDENTITY_RULE_VERSION_MISMATCH,
        ),
        (
            RawRowRef(
                partition="a1",
                row_key="L1",
                source_ref="src-a1",
                record_ref="a1:r1",
                structure_version="sv-1",
                identity_rule_version="ir-1",
                metric_name="Ki",
            ),
            REASON_METRIC_MISMATCH,
        ),
        (
            RawRowRef(
                partition="a2",
                row_key="L2",
                source_ref="src-a2",
                record_ref="a2:r2",
                structure_version="sv-1",
                identity_rule_version="ir-1",
                metric_name="IC50",
            ),
            REASON_RAW_ROW_LOCATION_MISMATCH,
        ),
    )
    for raw_row, expected_reason in raw_conflicts:
        record = _obs(expected[0], raw_row=raw_row)
        result = reconcile_row_mapping(
            expected,
            [record],
            expected_partitions=("a1",),
            expected_total=1,
        )
        assert result.conflict_rows == 1
        assert result.processed_rows == 0
        assert result.partial is True
        assert result.can_claim_full_scan is False
        assert REASON_EVIDENCE_CONFLICT in result.reasons
        entry = result.rows[0]
        assert entry.status == ROW_EVIDENCE_CONFLICT
        assert expected_reason in entry.conflict_reasons

    # 顶层与 raw_row 仅写法等价的指标不视为冲突。
    equivalent = _obs(
        expected[0],
        raw_row=RawRowRef(
            partition="a1",
            row_key="L1",
            source_ref="src-a1",
            record_ref="a1:r1",
            structure_version="sv-1",
            identity_rule_version="ir-1",
            metric_name="ic-50",
        ),
    )
    equivalent_result = reconcile_row_mapping(
        expected,
        [equivalent],
        expected_partitions=("a1",),
        expected_total=1,
    )
    assert equivalent_result.conflict_rows == 0
    assert equivalent_result.processed_rows == 1
    assert equivalent_result.can_claim_full_scan is True


def test_validate_external_reference_metadata_basis_and_cross_versions():
    known = [
        RawRowRef(
            partition="a1",
            row_key="L1",
            source_ref="src-1",
            record_ref="a1:r1",
            structure_version="sv-1",
            identity_rule_version="ir-1",
        )
    ]
    base_kwargs = {
        "partition": "a1",
        "row_key": "L1",
        "source_ref": "src-1",
        "record_ref": "a1:r1",
        "structure_version": "sv-1",
        "identity_rule_version": "ir-1",
    }

    # 现象 A：artifact 元数据声明 task_ref，但引用 task_ref=None 且无其它依据。
    undeclared_task = ExternalRowReference(
        artifact_ref="art-1",
        artifact_version="av-1",
        task_ref=None,
        batch_ref="batch-7",
        external=True,
        **base_kwargs,
    )
    unverified = validate_external_row_reference(
        undeclared_task,
        known_raw_rows=known,
        artifact_refs={"art-1": {"version": "av-1", "task_ref": "task-other"}},
        task_refs={},
    )
    assert unverified.valid is False
    assert REASON_ARTIFACT_REF_MISMATCH in unverified.reasons
    assert REASON_TASK_REF_MISMATCH in unverified.reasons

    # 外部导入未声明 task_ref 时仍合法。
    external_ok = validate_external_row_reference(
        undeclared_task,
        known_raw_rows=known,
        artifact_refs={"art-1": {"version": "av-1"}},
        task_refs={},
    )
    assert external_ok.valid is True
    assert external_ok.reasons == ()

    # 现象 B：artifact 元数据 task_version 与 task 元数据 version 交叉冲突。
    ref = ExternalRowReference(
        artifact_ref="art-1",
        artifact_version="av-1",
        task_ref="task-1",
        task_version="tv-1",
        external=False,
        **base_kwargs,
    )
    artifact_task_version_conflict = validate_external_row_reference(
        ref,
        known_raw_rows=known,
        artifact_refs={"art-1": {"version": "av-1", "task_version": "tv-2"}},
        task_refs={"task-1": {"version": "tv-1"}},
    )
    assert artifact_task_version_conflict.valid is False
    assert REASON_TASK_VERSION_MISMATCH in artifact_task_version_conflict.reasons

    # 现象 B：task 元数据 artifact_version 与 artifact 元数据 version 交叉冲突。
    task_artifact_version_conflict = validate_external_row_reference(
        ref,
        known_raw_rows=known,
        artifact_refs={"art-1": {"version": "av-1"}},
        task_refs={"task-1": {"version": "tv-1", "artifact_version": "av-2"}},
    )
    assert task_artifact_version_conflict.valid is False
    assert REASON_ARTIFACT_VERSION_MISMATCH in task_artifact_version_conflict.reasons

    # artifact 元数据声明 task_version 而无任何可核验依据也应拒绝。
    no_task_basis = ExternalRowReference(
        artifact_ref="art-1",
        artifact_version="av-1",
        task_ref=None,
        batch_ref="batch-7",
        external=True,
        **base_kwargs,
    )
    unverifiable_version = validate_external_row_reference(
        no_task_basis,
        known_raw_rows=known,
        artifact_refs={"art-1": {"version": "av-1", "task_version": "tv-1"}},
        task_refs={},
    )
    assert unverifiable_version.valid is False
    assert REASON_TASK_VERSION_MISMATCH in unverifiable_version.reasons

    # 交叉版本一致时通过。
    matching = validate_external_row_reference(
        ref,
        known_raw_rows=known,
        artifact_refs={"art-1": {"version": "av-1", "task_version": "tv-1"}},
        task_refs={"task-1": {"version": "tv-1", "artifact_version": "av-1"}},
    )
    assert matching.valid is True
    assert matching.reasons == ()


def test_unattributed_duplicate_observations_are_explicit_and_not_double_counted():
    row_a = _raw("a1", 1, source_ref="src-a", record_ref="a1:r1-a")
    row_b = _raw("a1", 1, source_ref="src-b", record_ref="a1:r1-b")
    unmatched = RowEvidenceRecord(
        partition="a1",
        row_key="L1",
        candidate_ref="cand-x",
        source_ref="src-x",
        record_ref="a1:rX",
        status=ROW_PROCESSED,
        structure_version="sv-1",
        identity_rule_version="ir-1",
    )
    first = reconcile_row_mapping(
        [row_a, row_b],
        [unmatched, unmatched],
        expected_partitions=("a1",),
        expected_total=2,
    )
    assert first.unattributed_observations == 2
    assert first.unattributed_duplicate_rows == 1
    assert first.unattributed_duplicate_keys == (("a1", "L1"),)
    assert first.unattributed_duplicate_extra_records == 1
    assert REASON_UNATTRIBUTED_OBSERVATIONS in first.reasons
    assert REASON_UNATTRIBUTED_DUPLICATE_OBSERVATIONS in first.reasons
    assert GAP_DUPLICATE_ROWS in first.reasons
    assert first.duplicate_rows == 0
    assert first.duplicate_extra_records == 0
    assert first.expected_duplicate_extra_records == 0
    assert first.can_claim_full_scan is False

    identical_row = _raw("a1", 1, source_ref="src-a", record_ref="a1:r1-a")
    identical_obs = _obs(identical_row)
    second = reconcile_row_mapping(
        [identical_row, identical_row],
        [identical_obs, identical_obs, identical_obs],
        expected_partitions=("a1",),
        expected_total=2,
    )
    assert second.expected_duplicate_rows == 2
    assert second.expected_duplicate_extra_records == 0
    assert second.unattributed_observations == 3
    assert second.unattributed_duplicate_rows == 1
    assert second.unattributed_duplicate_keys == (("a1", "L1"),)
    assert second.unattributed_duplicate_extra_records == 2
    assert REASON_UNATTRIBUTED_DUPLICATE_OBSERVATIONS in second.reasons
    assert GAP_DUPLICATE_ROWS in second.reasons
    assert second.duplicate_extra_records == 0

    # 已归属重复与未归属重复各自独立统计，不双计数。
    third = reconcile_row_mapping(
        [row_a, row_b],
        [_obs(row_a), _obs(row_a, candidate_ref="cand-a-extra"), unmatched, unmatched],
        expected_partitions=("a1",),
        expected_total=2,
    )
    assert third.expected_duplicate_extra_records == 1
    assert third.duplicate_extra_records == 1
    assert third.unattributed_duplicate_rows == 1
    assert third.unattributed_duplicate_extra_records == 1
    assert third.unattributed_observations == 2


def test_expected_duplicate_group_internal_conflict_records_are_registered_as_evidence_conflict():
    row_a = _raw("a1", 1, source_ref="src-a", record_ref="a1:r1-a")
    row_b = _raw("a1", 1, source_ref="src-b", record_ref="a1:r1-b")
    row_c = _raw("a1", 2)
    # 顶层字段看似匹配 row_a / row_b，但 raw_row 内字段与之矛盾。
    conflict_a = _obs(
        row_a,
        candidate_ref="cand-conflict-a",
        raw_row=RawRowRef(
            partition="a1",
            row_key="L1",
            source_ref="src-raw-other",
            record_ref="a1:r1-a",
            structure_version="sv-1",
            identity_rule_version="ir-1",
            metric_name="IC50",
        ),
    )
    conflict_b = _obs(
        row_b,
        candidate_ref="cand-conflict-b",
        raw_row=RawRowRef(
            partition="a1",
            row_key="L1",
            source_ref="src-b",
            record_ref="a1:r1-raw-other",
            structure_version="sv-1",
            identity_rule_version="ir-1",
            metric_name="IC50",
        ),
    )
    observed = [conflict_a, _obs(row_a), conflict_b, _obs(row_c)]
    result = reconcile_row_mapping(
        [row_a, row_b, row_c],
        observed,
        expected_partitions=("a1",),
        expected_total=3,
    )

    assert result.conflict_rows == 2
    assert result.conflict_row_refs == tuple(
        sorted(
            (
                RawRowRef(
                    partition="a1",
                    row_key="L1",
                    source_ref="src-a",
                    record_ref="a1:r1-a",
                    structure_version="sv-1",
                    identity_rule_version="ir-1",
                    metric_name="IC50",
                ),
                RawRowRef(
                    partition="a1",
                    row_key="L1",
                    source_ref="src-b",
                    record_ref="a1:r1-b",
                    structure_version="sv-1",
                    identity_rule_version="ir-1",
                    metric_name="IC50",
                ),
            ),
            key=lambda row: (
                row.partition,
                row.row_key,
                row.source_ref or "",
                row.record_ref or "",
                row.structure_version or "",
                row.identity_rule_version or "",
                row.expected_metric or "",
                row.metric_name or "",
            ),
        )
    )
    assert REASON_EVIDENCE_CONFLICT in result.reasons
    assert result.partial is True
    assert result.can_claim_full_scan is False
    # 冲突观测不归属到任何预期输入项，也不混入 unattributed / 重复统计。
    assert result.unattributed_observations == 0
    assert result.unattributed_records == ()
    assert REASON_UNATTRIBUTED_OBSERVATIONS not in result.reasons
    assert result.expected_duplicate_extra_records == 0
    assert result.duplicate_extra_records == 0
    entries_by_record_ref = {
        entry.raw_row.record_ref: entry
        for entry in result.rows
        if entry.status == ROW_EXPECTED_DUPLICATE
    }
    assert entries_by_record_ref["a1:r1-a"].observed_count == 1
    assert entries_by_record_ref["a1:r1-a"].record_refs == ("a1:r1-a",)
    assert entries_by_record_ref["a1:r1-b"].observed_count == 0
    assert entries_by_record_ref["a1:r1-b"].record_refs == ()
    assert result.processed_rows == 1
    # conflict_rows 在该分支统计冲突观测条数，不参与行状态求和。
    assert (
        result.processed_rows
        + result.failed_rows
        + result.incomparable_rows
        + result.identity_pending_rows
        + result.missing_rows
        + result.duplicate_rows
        + result.expected_duplicate_rows
    ) == result.input_rows == len(result.rows) == 3

    # 输入顺序无关。
    reversed_result = reconcile_row_mapping(
        [row_c, row_b, row_a],
        list(reversed(observed)),
        expected_partitions=("a1",),
        expected_total=3,
    )
    assert reversed_result == result


def test_trace_matches_raw_row_location_and_rejects_top_level_conflict():
    expected = [_raw("a1", 1), _raw("a2", 1)]
    raw_only = RowEvidenceRecord(
        partition="a1",
        row_key="X1",
        candidate_ref="cand-raw",
        status=ROW_FAILED,
        raw_row=RawRowRef(
            partition="a1",
            row_key="X1",
            source_ref="src-raw",
            record_ref="rec-raw",
            structure_version="sv-raw",
            identity_rule_version="ir-raw",
        ),
    )
    shared_a1 = RowEvidenceRecord(
        partition="a1",
        row_key="X2",
        candidate_ref="cand-a1",
        status=ROW_FAILED,
        raw_row=RawRowRef(
            partition="a1",
            row_key="X2",
            source_ref="src-a1",
            record_ref="rec-shared",
            structure_version="sv-1",
            identity_rule_version="ir-1",
        ),
    )
    shared_a2 = RowEvidenceRecord(
        partition="a2",
        row_key="X2",
        candidate_ref="cand-a2",
        status=ROW_FAILED,
        raw_row=RawRowRef(
            partition="a2",
            row_key="X2",
            source_ref="src-a2",
            record_ref="rec-shared",
            structure_version="sv-1",
            identity_rule_version="ir-1",
        ),
    )
    result = reconcile_row_mapping(
        expected,
        [_obs(expected[0]), _obs(expected[1]), raw_only, shared_a1, shared_a2],
        expected_partitions=("a1", "a2"),
        expected_total=2,
    )

    by_record_ref = trace_unmapped_record(result, record_ref="rec-raw")
    assert by_record_ref.found is True
    assert by_record_ref.reason is None
    assert by_record_ref.raw_row is not None
    assert by_record_ref.raw_row.partition == "a1"
    assert by_record_ref.raw_row.row_key == "X1"
    assert by_record_ref.raw_row.source_ref == "src-raw"
    assert by_record_ref.raw_row.record_ref == "rec-raw"
    assert by_record_ref.raw_row.structure_version == "sv-raw"
    assert by_record_ref.raw_row.identity_rule_version == "ir-raw"

    by_source_ref = trace_unmapped_record(result, source_ref="src-raw")
    assert by_source_ref.found is True
    assert by_source_ref.raw_row == by_record_ref.raw_row

    cross_partition = trace_unmapped_record(result, record_ref="rec-shared")
    assert cross_partition.found is False
    assert cross_partition.raw_row is None
    assert cross_partition.reason == REASON_TRACE_AMBIGUOUS
    assert cross_partition.matched_count == 2

    # 记录顶层与 raw_row 定位冲突：不任取一方。
    conflicting = RowEvidenceRecord(
        partition="a1",
        row_key="L1",
        candidate_ref="cand-conflict",
        source_ref="src-top",
        record_ref="rec-top",
        status=ROW_PROCESSED,
        structure_version="sv-1",
        identity_rule_version="ir-1",
        raw_row=RawRowRef(
            partition="a1",
            row_key="L1",
            source_ref="src-raw",
            record_ref="rec-raw",
            structure_version="sv-1",
            identity_rule_version="ir-1",
        ),
    )
    conflict_result = reconcile_row_mapping(
        expected,
        [_obs(expected[0]), _obs(expected[1]), conflicting],
        expected_partitions=("a1", "a2"),
        expected_total=2,
    )
    for query in ("rec-top", "rec-raw"):
        conflict_trace = trace_unmapped_record(conflict_result, record_ref=query)
        assert conflict_trace.found is False
        assert conflict_trace.raw_row is None
        assert conflict_trace.reason == REASON_TRACE_AMBIGUOUS


def test_sort_keys_distinguish_types_for_input_order_independence():
    row_none = _raw(
        "a1",
        1,
        source_ref="src-same",
        record_ref="a1:r1-same",
        metric_name=None,
        metadata={"v": [1, 2]},
    )
    row_empty = _raw(
        "a1",
        1,
        source_ref="src-same",
        record_ref="a1:r1-same",
        metric_name="",
        metadata={"v": (1, 2)},
    )
    forward = reconcile_row_mapping(
        [row_none, row_empty],
        [],
        expected_partitions=("a1",),
        expected_total=2,
    )
    reversed_result = reconcile_row_mapping(
        [row_empty, row_none],
        [],
        expected_partitions=("a1",),
        expected_total=2,
    )
    assert forward == reversed_result
    assert forward.expected_duplicate_row_refs == reversed_result.expected_duplicate_row_refs

    expected = [_raw("a1", 1)]
    record_list = _obs(expected[0], metric_value=None, metadata={"v": [1, 2]})
    record_tuple = _obs(expected[0], metric_value="", metadata={"v": (1, 2)})
    first = reconcile_row_mapping(
        expected,
        [record_list, record_tuple],
        expected_partitions=("a1",),
        expected_total=1,
    )
    second = reconcile_row_mapping(
        expected,
        [record_tuple, record_list],
        expected_partitions=("a1",),
        expected_total=1,
    )
    assert first == second
    assert first.rows[0].status == ROW_DUPLICATE
    assert first.observed_records == (record_list, record_tuple)
