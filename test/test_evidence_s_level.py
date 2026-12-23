"""S 级 evidence 纯函数与输出校验测试（纯逻辑，不连 DB、不访问网络）。"""

from __future__ import annotations

import asyncio

import pytest

from app.services.analyses import checks
from app.services.evidence import compare, coverage, merge, reviews

# ---------------------------------------------------------------------------
# coverage: evaluate_coverage / can_claim_full_scan
# ---------------------------------------------------------------------------


def test_coverage_complete_when_everything_matches():
    report = coverage.evaluate_coverage(
        snapshot_ref="S1",
        expected_row_keys=[("p1", "r1"), ("p1", "r2")],
        observed_row_keys=[("p1", "r1"), ("p1", "r2")],
        expected_total=2,
    )
    assert report.status == coverage.COVERAGE_COMPLETE
    assert report.partial is False
    assert report.matched_rows == 2
    assert report.missing_rows == 0
    assert report.duplicate_rows == 0
    assert report.reasons == ()
    assert coverage.can_claim_full_scan(report) is True


def test_coverage_missing_and_duplicate_do_not_cancel_out():
    report = coverage.evaluate_coverage(
        snapshot_ref="S1",
        expected_row_keys=[("p1", "r1"), ("p1", "r2"), ("p1", "r3")],
        observed_row_keys=[("p1", "r1"), ("p1", "r1"), ("p1", "r2")],
        expected_total=3,
    )
    assert report.missing_rows == 1
    assert report.duplicate_rows == 1
    assert coverage.GAP_MISSING_ROWS in report.reasons
    assert coverage.GAP_DUPLICATE_ROWS in report.reasons
    assert report.status == coverage.COVERAGE_PARTIAL
    assert report.partial is True
    assert coverage.can_claim_full_scan(report) is False


def test_coverage_missing_partition_and_partition_derivation():
    report = coverage.evaluate_coverage(
        snapshot_ref="S1",
        expected_row_keys=[("p1", "r1"), ("p2", "r2")],
        observed_row_keys=[("p1", "r1")],
        expected_partitions=("p1", "p2"),
        observed_partitions=("p1",),
        expected_total=2,
    )
    assert report.missing_partitions == ("p2",)
    assert coverage.GAP_MISSING_PARTITION in report.reasons
    assert report.status == coverage.COVERAGE_PARTIAL
    assert coverage.can_claim_full_scan(report) is False


def test_coverage_unknown_total_blocks_full_scan_claim():
    report = coverage.evaluate_coverage(snapshot_ref="S1")
    assert report.status == coverage.COVERAGE_UNKNOWN
    assert report.expected_total is None
    assert report.partial is True
    assert coverage.GAP_UNKNOWN_TOTAL in report.reasons
    assert coverage.can_claim_full_scan(report) is False


def test_coverage_unexpected_rows_identity_pending_and_total_mismatch():
    unexpected = coverage.evaluate_coverage(
        snapshot_ref="S1",
        expected_row_keys=[("p1", "r1")],
        observed_row_keys=[("p1", "r1"), ("p1", "r9")],
        expected_total=1,
    )
    assert coverage.GAP_UNEXPECTED_ROWS in unexpected.reasons
    assert coverage.can_claim_full_scan(unexpected) is False

    pending = coverage.evaluate_coverage(
        snapshot_ref="S1",
        expected_row_keys=[("p1", "r1")],
        observed_row_keys=[("p1", "r1")],
        expected_total=1,
        identity_pending_rows=2,
    )
    assert pending.identity_pending_rows == 2
    assert coverage.GAP_IDENTITY_PENDING_ROWS in pending.reasons
    assert pending.partial is True

    mismatch = coverage.evaluate_coverage(
        snapshot_ref="S1",
        expected_row_keys=[("p1", "r1"), ("p1", "r2")],
        observed_row_keys=[("p1", "r1"), ("p1", "r2")],
        expected_total=5,
    )
    assert mismatch.missing_rows == 3
    assert coverage.GAP_EXPECTED_TOTAL_MISMATCH in mismatch.reasons
    assert coverage.can_claim_full_scan(mismatch) is False


def test_coverage_service_wrappers():
    service = coverage.CoverageService()
    report = asyncio.run(
        service.evaluate_coverage(
            snapshot_ref="S1",
            expected_row_keys=[("p1", "r1")],
            observed_row_keys=[("p1", "r1")],
            expected_total=1,
        )
    )
    assert report.status == coverage.COVERAGE_COMPLETE
    assert asyncio.run(service.can_claim_full_scan(snapshot_ref="S1", report=report)) is True
    assert asyncio.run(service.can_claim_full_scan(snapshot_ref="S1")) is False


def test_coverage_rejects_bad_inputs():
    with pytest.raises(ValueError):
        coverage.evaluate_coverage(snapshot_ref="S1", expected_total=-1)
    with pytest.raises(ValueError):
        coverage.evaluate_coverage(
            snapshot_ref="S1",
            expected_row_keys=[("p1", "r1"), ("p1", "r1")],
        )


# ---------------------------------------------------------------------------
# compare: check_comparability / compare_protocols
# ---------------------------------------------------------------------------


def _conditions(**overrides):
    base = dict(
        target_ref="T1",
        pocket_or_parent_ref="P1",
        metric_name="score_x",
        unit="1",
        direction=compare.DIRECTION_HIGHER_BETTER,
        tool_version="tool@1.0",
        model_version="model@2.0",
        protocol_ref="proto-A",
        applicable_scope="same-scaffold",
        valid_window="2026-12",
    )
    base.update(overrides)
    return compare.ProtocolConditions(**base)


def test_compare_comparable_and_delta():
    service = compare.ProtocolCompareService()
    left = _conditions()
    right = _conditions()
    result = service.check_comparability(left, right)
    assert result.status == compare.COMPARABILITY_COMPARABLE
    assert result.reasons == ()

    comparison = service.compare_protocols(
        subject_id="O1",
        reference_id="L5001",
        left=left,
        right=right,
        metrics={"x": (82, 85), "y": {"subject": 92, "reference": 80}, "bad": "n/a"},
    )
    assert comparison.comparable is True
    assert comparison.metric_deltas == {"x": -3.0, "y": 12.0}
    assert any("bad" in note for note in comparison.notes)


def test_compare_mismatch_is_incomparable():
    service = compare.ProtocolCompareService()
    left = _conditions()
    right = _conditions(unit="mg", model_version="model@3.0")
    result = service.check_comparability(left, right)
    assert result.status == compare.COMPARABILITY_INCOMPARABLE
    assert result.mismatched_fields == ("unit", "model_version")
    assert result.reasons == ("CONDITION_MISMATCH:unit", "CONDITION_MISMATCH:model_version")

    comparison = service.compare_protocols(
        subject_id="O1",
        reference_id="L5001",
        left=left,
        right=right,
        metrics={"x": (82, 85)},
    )
    assert comparison.comparable is False
    assert comparison.metric_deltas == {}


def test_compare_missing_evidence_needs_evidence():
    service = compare.ProtocolCompareService()
    left = _conditions(protocol_ref=None)
    right = _conditions(pocket_or_parent_ref=None)
    result = service.check_comparability(left, right)
    assert result.status == compare.COMPARABILITY_NEEDS_EVIDENCE
    assert result.mismatched_fields == ()
    assert any("protocol_ref" in reason for reason in result.reasons)
    assert any("pocket_or_parent_ref" in reason for reason in result.reasons)


# ---------------------------------------------------------------------------
# merge: union_sources / compare_protocols / diff
# ---------------------------------------------------------------------------


def test_merge_union_groups_identity_and_keeps_source_edges():
    units = merge.union_sources(
        [
            merge.SourceRecord(
                source_ref="screen:s1",
                candidate_ref="C1",
                protocol_ref="proto-A",
                canonical_molecule_ref="MOL1",
                merge_unit="screen",
                metrics={"x": 80},
            ),
            merge.SourceRecord(
                source_ref="optimize:s2",
                candidate_ref="C1",
                protocol_ref="proto-A",
                canonical_molecule_ref="MOL1",
                merge_unit="screen",
                metrics={"x": 82},
            ),
            {
                "source_ref": "denovo:s3",
                "candidate_ref": "C2",
                "protocol_ref": "proto-A",
                "canonical_molecule_ref": "MOL2",
            },
        ]
    )
    by_key = {unit.merge_unit_key: unit for unit in units}
    grouped = by_key["screen::MOL1"]
    assert grouped.status == merge.MERGE_STATUS_MERGED
    assert grouped.canonical_molecule_ref == "MOL1"
    assert grouped.protocol_ref == "proto-A"
    assert [m.source_ref for m in grouped.members] == ["optimize:s2", "screen:s1"]
    assert len(grouped.members) == 2  # 重复来源只保留来源边，不重复占位
    assert grouped.members[0].metrics == {"x": 82}

    assert "MOL2" in by_key
    assert by_key["MOL2"].status == merge.MERGE_STATUS_MERGED


def test_merge_identity_unresolved_is_deferred():
    units = merge.union_sources(
        [
            merge.SourceRecord(
                source_ref="screen:s1",
                candidate_ref="C1",
                protocol_ref="proto-A",
                canonical_molecule_ref=None,
            ),
            merge.SourceRecord(
                source_ref="screen:s2",
                candidate_ref="C9",
                protocol_ref="proto-A",
                canonical_molecule_ref="MOL9",
                identity_confirmed=False,
            ),
        ]
    )
    assert len(units) == 2
    assert all(unit.status == merge.MERGE_STATUS_DEFERRED for unit in units)
    assert all(unit.canonical_molecule_ref is None for unit in units)
    assert all(merge.IDENTITY_REASON_UNRESOLVED in unit.reasons for unit in units)
    assert all(unit.merge_unit_key.startswith("deferred::") for unit in units)


def test_merge_protocol_mismatch_is_incomparable():
    units = merge.union_sources(
        [
            merge.SourceRecord(
                source_ref="s1",
                candidate_ref="C1",
                protocol_ref="proto-A",
                canonical_molecule_ref="MOL1",
            ),
            merge.SourceRecord(
                source_ref="s2",
                candidate_ref="C1",
                protocol_ref="proto-B",
                canonical_molecule_ref="MOL1",
            ),
        ]
    )
    assert len(units) == 1
    assert units[0].status == merge.MERGE_STATUS_INCOMPARABLE
    assert units[0].protocol_ref is None
    assert merge.INCOMPARABLE_REASON_PROTOCOL_MISMATCH in units[0].reasons
    assert units[0].canonical_molecule_ref == "MOL1"


def test_merge_compare_protocols_mapping():
    ok = merge.compare_protocols(
        {"protocol_ref": "A", "metric_name": "x", "unit": "1"},
        {"protocol_ref": "A", "metric_name": "x", "unit": "1"},
    )
    assert ok.comparable is True
    assert ok.differences == ()
    assert ok.left_protocol == "A"

    bad = merge.compare_protocols(
        {"protocol_ref": "A", "metric_name": "x"},
        {"protocol_ref": "B", "metric_name": "y"},
    )
    assert bad.comparable is False
    assert bad.reason == merge.INCOMPARABLE_REASON_PROTOCOL_MISMATCH
    assert set(bad.differences) == {"protocol_ref", "metric_name"}


def test_merge_diff_added_removed_changed():
    previous = merge.union_sources(
        [
            merge.SourceRecord(
                source_ref="s1",
                candidate_ref="C1",
                protocol_ref="proto-A",
                canonical_molecule_ref="MOL1",
            ),
            merge.SourceRecord(
                source_ref="s2",
                candidate_ref="C2",
                protocol_ref="proto-A",
                canonical_molecule_ref="MOL2",
            ),
        ]
    )
    current = merge.union_sources(
        [
            merge.SourceRecord(
                source_ref="s1",
                candidate_ref="C1",
                protocol_ref="proto-B",
                canonical_molecule_ref="MOL1",
            ),
            merge.SourceRecord(
                source_ref="s3",
                candidate_ref="C3",
                protocol_ref="proto-A",
                canonical_molecule_ref="MOL3",
            ),
        ]
    )
    result = merge.diff(previous, current)
    assert result.added == ("MOL3",)
    assert result.removed == ("MOL2",)
    assert result.changed == ("MOL1",)


# ---------------------------------------------------------------------------
# reviews: file_issue / resolve_issue
# ---------------------------------------------------------------------------


def _draft(**overrides):
    base = dict(
        campaign_id="C1",
        recommendation_version=2,
        evidence_snapshot_id="SNAP1",
        candidate_ref="O1",
        kind=reviews.ISSUE_KIND_VALUE_CONFLICT,
        blocking_scope="recommendation",
        refs=("ev:r1",),
        reason="数值冲突",
        filed_by="reviewer",
    )
    base.update(overrides)
    return reviews.ReviewIssueDraft(**base)


def test_review_file_issue_and_evidence_pending():
    issue = reviews.file_issue(_draft())
    assert issue.issue_id.startswith("ri-")
    assert issue.status == reviews.ISSUE_STATUS_OPEN
    assert issue.resolution is None
    assert issue.evidence_snapshot_id == "SNAP1"
    # 相同输入产生稳定 ID
    assert reviews.file_issue(_draft()).issue_id == issue.issue_id

    pending = reviews.file_issue(_draft(refs=()))
    assert pending.status == reviews.ISSUE_STATUS_EVIDENCE_PENDING


def test_review_file_issue_validation():
    with pytest.raises(ValueError):
        reviews.file_issue(_draft(evidence_snapshot_id=""))
    with pytest.raises(ValueError):
        reviews.file_issue(_draft(kind="unknown_kind"))
    with pytest.raises(ValueError):
        reviews.file_issue(_draft(recommendation_version=0))


def test_review_resolve_issue_rules():
    issue = reviews.file_issue(_draft())

    resolved = reviews.resolve_issue(
        issue.issue_id,
        reviews.ReviewResolution(
            issue_id=issue.issue_id,
            action=reviews.RESOLUTION_RECALCULATE,
            evidence_refs=("recalc:r1",),
            reason="程序重算",
            resolved_by="reviewer",
        ),
        issue=issue,
    )
    assert resolved.status == reviews.ISSUE_STATUS_RESOLVED
    assert resolved.resolution is not None
    assert resolved.resolution.action == reviews.RESOLUTION_RECALCULATE
    assert resolved.resolution_ref is not None
    assert resolved.candidate_ref == issue.candidate_ref

    pending = reviews.resolve_issue(
        issue.issue_id,
        reviews.ReviewResolution(
            issue_id=issue.issue_id,
            action=reviews.RESOLUTION_REQUEST_EVIDENCE,
            evidence_refs=("req:1",),
        ),
        issue=issue,
    )
    assert pending.status == reviews.ISSUE_STATUS_EVIDENCE_PENDING

    # 原始值冲突禁止 confirm/投票定值
    with pytest.raises(ValueError):
        reviews.resolve_issue(
            issue.issue_id,
            reviews.ReviewResolution(
                issue_id=issue.issue_id,
                action=reviews.RESOLUTION_CONFIRM,
                evidence_refs=("ev:1",),
            ),
            issue=issue,
        )
    # recalculate 必须带证据引用
    with pytest.raises(ValueError):
        reviews.resolve_issue(
            issue.issue_id,
            reviews.ReviewResolution(
                issue_id=issue.issue_id,
                action=reviews.RESOLUTION_RECALCULATE,
            ),
            issue=issue,
        )
    with pytest.raises(ValueError):
        reviews.resolve_issue(
            issue.issue_id,
            reviews.ReviewResolution(issue_id=issue.issue_id, action="vote"),
            issue=issue,
        )


# ---------------------------------------------------------------------------
# analyses.checks: OutputChecker / check_output
# ---------------------------------------------------------------------------


def _write(path, content: str):
    path.write_text(content, encoding="utf-8")
    return str(path)


def test_check_output_passes_for_clean_csv(tmp_path):
    path = tmp_path / "out.csv"
    _write(path, "row_key,score\nr1,0.9\nr2,0.5\n")
    result = asyncio.run(
        checks.check_output(
            output_refs=[str(path)],
            output_schema_ref="schema:v1",
            expected_row_keys=["r1", "r2"],
            known_answers=[{"row_key": "r1", "field": "score", "expected": 0.9}],
        )
    )
    assert result.passed is True
    assert result.usable is True
    assert result.failures == ()
    assert result.quarantine is False


def test_check_output_detects_path_issues(tmp_path):
    sandbox = tmp_path / "sandbox"
    sandbox.mkdir()
    good = sandbox / "ok.csv"
    _write(good, "row_key\nr1\n")
    outside = tmp_path / "secret.csv"
    _write(outside, "row_key\nr1\n")
    link = sandbox / "link.csv"
    link.symlink_to(outside)

    checker = checks.OutputChecker()
    outside_result = asyncio.run(
        checker.check(
            output_refs=[str(outside)],
            output_schema_ref="schema:v1",
            policy={"workspace_root": str(sandbox)},
        )
    )
    assert checks.CHECK_PATH in outside_result.failures
    assert outside_result.quarantine is True
    assert outside_result.usable is False

    traversal_result = asyncio.run(
        checker.check(
            output_refs=["../secret.csv"],
            output_schema_ref="schema:v1",
            policy={"workspace_root": str(sandbox)},
        )
    )
    assert checks.CHECK_PATH in traversal_result.failures

    symlink_result = asyncio.run(
        checker.check(
            output_refs=[str(link)],
            output_schema_ref="schema:v1",
            policy={"workspace_root": str(sandbox)},
        )
    )
    assert checks.CHECK_PATH in symlink_result.failures

    missing_result = asyncio.run(
        checker.check(
            output_refs=[str(sandbox / "missing.csv")],
            output_schema_ref="schema:v1",
        )
    )
    assert checks.CHECK_PATH in missing_result.failures


def test_check_output_file_type_size_and_unexpected(tmp_path):
    bad_ext = tmp_path / "result.bin"
    _write(bad_ext, "data")
    result = asyncio.run(
        checks.check_output(
            output_refs=[str(bad_ext)],
            output_schema_ref="schema:v1",
        )
    )
    assert checks.CHECK_FILE_TYPE in result.failures

    big = tmp_path / "big.csv"
    _write(big, "row_key,score\nr1," + "9" * 200 + "\n")
    size_result = asyncio.run(
        checks.OutputChecker().check(
            output_refs=[str(big)],
            output_schema_ref="schema:v1",
            policy={"max_bytes": 20},
        )
    )
    assert checks.CHECK_FILE_SIZE in size_result.failures

    a = tmp_path / "a.csv"
    b = tmp_path / "extra.csv"
    _write(a, "row_key\nr1\n")
    _write(b, "row_key\nr2\n")
    extra_result = asyncio.run(
        checks.OutputChecker().check(
            output_refs=[str(a), str(b)],
            output_schema_ref="schema:v1",
            policy={"expected_files": ["a.csv"]},
        )
    )
    assert checks.CHECK_UNEXPECTED_FILES in extra_result.failures


def test_check_output_schema_coverage_range_and_known_answers(tmp_path):
    path = tmp_path / "out.csv"
    _write(path, "row_key,score\nr1,2.5\nr2,0.5\n")

    schema_result = asyncio.run(
        checks.OutputChecker().check(
            output_refs=[str(path)],
            output_schema_ref="schema:v1",
            policy={
                "schemas": {
                    "schema:v1": {"required_columns": ["row_key", "score", "missing_col"]}
                }
            },
        )
    )
    assert checks.CHECK_OUTPUT_SCHEMA in schema_result.failures

    coverage_result = asyncio.run(
        checks.OutputChecker().check(
            output_refs=[str(path)],
            output_schema_ref="schema:v1",
            expected_row_keys=["r1", "r2", "r3"],
            known_answers=[{"row_key": "r1", "field": "score", "expected": 0.5}],
            policy={"numeric_ranges": {"score": {"min": 0, "max": 1}}},
        )
    )
    assert checks.CHECK_ROW_KEY_COVERAGE in coverage_result.failures
    assert checks.CHECK_NUMERIC_RANGE in coverage_result.failures
    assert checks.CHECK_KNOWN_ANSWER in coverage_result.failures
    assert coverage_result.detail is not None
    assert coverage_result.detail["missing_row_keys"] == ["r3"]


def test_check_output_ignores_self_declared_pass(tmp_path):
    path = tmp_path / "out.csv"
    _write(path, "row_key\nr1\n")
    result = asyncio.run(
        checks.OutputChecker().check(
            output_refs=[str(path)],
            output_schema_ref="",
            expected_row_keys=["missing"],
            policy={"passed": True},
        )
    )
    assert result.passed is False
    assert checks.CHECK_OUTPUT_SCHEMA in result.failures
    assert checks.CHECK_ROW_KEY_COVERAGE in result.failures
    assert result.quarantine is True
