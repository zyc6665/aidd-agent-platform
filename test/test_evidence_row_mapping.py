"""DEV02 行级证据映射验收测试（纯逻辑，不连 DB、不访问网络）。"""

from __future__ import annotations

from app.services.evidence.coverage import (
    GAP_DUPLICATE_ROWS,
    GAP_MISSING_PARTITION,
    GAP_MISSING_ROWS,
    GAP_UNKNOWN_TOTAL,
)
from app.services.evidence.row_mapping import (
    REASON_ARTIFACT_REF_MISSING,
    REASON_ARTIFACT_REF_NOT_FOUND,
    REASON_BATCH_REF_MISSING,
    REASON_EXPECTED_DUPLICATE_ROWS,
    REASON_FAILED_ROWS,
    REASON_IDENTITY_PENDING_ROWS,
    REASON_IDENTITY_RULE_VERSION_MISMATCH,
    REASON_RAW_ROW_NOT_FOUND,
    REASON_RECORD_REF_MISMATCH,
    REASON_SOURCE_REF_MISMATCH,
    REASON_SOURCE_REF_MISSING,
    REASON_STRUCTURE_VERSION_MISMATCH,
    REASON_TASK_REF_MISSING,
    REASON_TASK_REF_NOT_FOUND,
    REASON_TOTAL_MISMATCH,
    REASON_TRACE_AMBIGUOUS,
    REASON_TRACE_QUERY_REQUIRED,
    REASON_TRACE_RECORD_NOT_FOUND,
    REASON_UNMAPPED_ROWS,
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
    assert all(entry.observed_count == 1 for entry in duplicate_entries)
    assert all(entry.record_refs == ("a1:r1-a",) for entry in duplicate_entries)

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
