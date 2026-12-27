"""Batch behavior: frozen selections, receipts, interrupted writes and explicit retry."""

import json
from pathlib import Path

import pytest
from pydantic import JsonValue

from shadow_mdc.skill_batch import check_batch, prepare_batch, run_batch


def test_receipt_resumes_without_replaying_successes_or_silent_failure_retry(tmp_path: Path) -> None:
    manifest = tmp_path / "batch.json"
    receipt = tmp_path / "receipt.json"
    manifest.write_text(
        json.dumps({"calls": [{"arguments": {"code": code}} for code in ("A-001", "B-002", "C-003")]})
    )
    called: list[str] = []

    def call(name: str, arguments: dict[str, JsonValue]) -> JsonValue:
        code = str(arguments["code"])
        called.append(code)
        return {"ok": code != "B-002", "result": {"outcome": "created" if code == "A-001" else "skipped"}}

    result = run_batch(manifest, receipt, call, pace_seconds=0)
    assert result["counts"] == {"created": 1, "failed": 1, "skipped": 1}
    assert receipt.stat().st_mode & 0o077 == 0
    assert run_batch(manifest, receipt, call, pace_seconds=0)["ok"] is False
    assert called == ["A-001", "B-002", "C-003"]
    run_batch(manifest, receipt, call, retry_failed=True, pace_seconds=0)
    assert called == ["A-001", "B-002", "C-003", "B-002"]
    manifest.write_text('{"calls":[{"arguments":{"code":"D-004"}}]}')
    with pytest.raises(ValueError, match="manifest changed"):
        run_batch(manifest, receipt, call, pace_seconds=0)
    assert len(called) == 4


def test_unknown_result_stops_and_requires_reconciliation_before_retry(tmp_path: Path) -> None:
    manifest = tmp_path / "batch.json"
    receipt = tmp_path / "receipt.json"
    manifest.write_text('{"calls":[{"arguments":{"code":"A-001"}},{"arguments":{"code":"B-002"}}]}')
    attempts: list[str] = []

    def disconnected(name: str, arguments: dict[str, JsonValue]) -> JsonValue:
        attempts.append(str(arguments["code"]))
        raise TimeoutError

    with pytest.raises(TimeoutError):
        run_batch(manifest, receipt, disconnected, pace_seconds=0)
    result = run_batch(manifest, receipt, disconnected, pace_seconds=0)
    assert result["counts"] == {"unknown": 1, "pending": 1}
    assert attempts == ["A-001"]

    def reconciled(name: str, arguments: dict[str, JsonValue]) -> JsonValue:
        return {"ok": True, "result": {"outcome": "skipped"}}

    assert run_batch(manifest, receipt, reconciled, retry_unknown=True, pace_seconds=0)["ok"] is True


def test_prepare_freezes_ten_thousand_ids_before_mutation(tmp_path: Path) -> None:
    seen_queries: list[dict[str, JsonValue]] = []

    def query(name: str, arguments: dict[str, JsonValue]) -> JsonValue:
        assert name == "works.query" and arguments["languages"] == ["languages:unknown"]
        seen_queries.append(arguments)
        offset = int(str(arguments.get("cursor", 0)))
        return {
            "ok": True,
            "result": {
                "items": [{"id": f"work-{i}"} for i in range(offset, offset + 100)],
                "next_cursor": str(offset + 100) if offset < 9900 else None,
            },
        }

    output = tmp_path / "manifest.json"
    result = prepare_batch(
        {"languages": ["languages:unknown"], "limit": 100},
        {"languages": ["languages:ja"]},
        "classifications.fill",
        output,
        query,
    )
    assert result["total"] == 10000 and len(seen_queries) == 100
    calls = json.loads(output.read_text())["calls"]
    assert calls[-1]["arguments"] == {"work_id": "work-9999", "languages": ["languages:ja"]}
    assert output.stat().st_mode & 0o077 == 0
    with pytest.raises(ValueError, match="already exists"):
        prepare_batch({}, {}, "classifications.fill", output, query)


def test_prepare_discover_deduplicates_and_preserves_intake_options(tmp_path: Path) -> None:
    def query(name: str, arguments: dict[str, JsonValue]) -> JsonValue:
        return {
            "ok": True,
            "result": {"items": [{"provider": "fixture", "external_id": "one", "code": "A-001"}]},
        }

    output = tmp_path / "manifest.json"
    result = prepare_batch(
        {"provider": "fixture"},
        {"tags": ["forum"], "download": True},
        "intake.item",
        output,
        query,
        source_pages=2,
    )
    assert result["total"] == 1
    assert json.loads(output.read_text())["calls"][0]["arguments"] == {
        "code": "A-001",
        "tags": ["forum"],
        "download": True,
    }


def test_remote_connection_error_keeps_receipt_unknown_and_blocks_later_items(tmp_path: Path) -> None:
    manifest = tmp_path / "batch.json"
    receipt = tmp_path / "receipt.jsonl"
    manifest.write_text('{"calls":[{"arguments":{"code":"A-001"}},{"arguments":{"code":"B-002"}}]}')
    calls: list[str] = []

    def call(name: str, arguments: dict[str, JsonValue]) -> JsonValue:
        calls.append(str(arguments["code"]))
        return {"ok": False, "error": {"code": "connection_error"}}

    result = run_batch(manifest, receipt, call, pace_seconds=0)
    assert result["counts"] == {"unknown": 1, "pending": 1} and calls == ["A-001"]
    # A torn final append must not erase the durable unknown checkpoint.
    with receipt.open("ab") as stream:
        stream.write(b'{"index":0,"item":')
    old = receipt.read_bytes()

    def lookup(name: str, target: dict[str, JsonValue]) -> JsonValue:
        assert name == "intake.status"
        assert target == {"code": "A-001"}
        return {"ok": True, "result": {"in_library": True, "magnet": "private"}}

    checked = check_batch(manifest, receipt, lookup)
    assert checked["states"] == {"unknown": 1, "pending": 1}
    unknown = checked["unknown"]
    assert isinstance(unknown, list) and len(unknown) == 1
    item = unknown[0]
    assert isinstance(item, dict)
    assert item["evidence"] == {"in_library": True}
    assert item["state"] == "unknown"
    assert receipt.read_bytes() == old
    assert run_batch(manifest, receipt, call, retry_failed=True, pace_seconds=0)["counts"] == result["counts"]
    assert calls == ["A-001"]


@pytest.mark.parametrize(
    "ambiguous",
    [
        None,
        [],
        {},
        {"ok": "yes"},
        {"ok": True, "capability": "other", "result": {}},
        {"ok": False, "error": {"code": "http_error", "status": 503}},
        {"ok": False, "status": 408},
        {"ok": True, "status": 200},
    ],
)
def test_uncertain_responses_never_advance_or_replay_batch(tmp_path: Path, ambiguous: JsonValue) -> None:
    manifest = tmp_path / "batch.json"
    receipt = tmp_path / "receipt.jsonl"
    manifest.write_text('{"calls":[{"arguments":{"code":"A-001"}},{"arguments":{"code":"B-002"}}]}')
    attempts: list[str] = []

    def call(name: str, arguments: dict[str, JsonValue]) -> JsonValue:
        attempts.append(str(arguments["code"]))
        return ambiguous

    for retry in (False, True):
        result = run_batch(manifest, receipt, call, retry_failed=retry, pace_seconds=0)
        assert result["counts"] == {"unknown": 1, "pending": 1}
    assert attempts == ["A-001"]


@pytest.mark.parametrize(
    ("operation", "lookup", "field", "value"),
    [
        ("works.want", "works.detail", "want_list", False),
        ("works.tags", "works.detail", "tags", ["test"]),
        ("classifications.fill", "classifications.work", "languages", ["languages:ja"]),
    ],
)
def test_batch_check_reads_work_evidence_only(
    tmp_path: Path,
    operation: str,
    lookup: str,
    field: str,
    value: JsonValue,
) -> None:
    manifest = tmp_path / "batch.json"
    receipt = tmp_path / "receipt.jsonl"
    manifest.write_text(json.dumps({"calls": [{"name": operation, "arguments": {"work_id": "one"}}]}))
    run_batch(manifest, receipt, lambda *_: {"status": 503, "ok": False}, pace_seconds=0)
    before = receipt.read_bytes()

    def read(name: str, arguments: dict[str, JsonValue]) -> JsonValue:
        assert name == lookup and arguments == {"work_id": "one"}
        return {"ok": True, "result": {field: value, "magnets": ["private"], "assets": ["private"]}}

    rows = check_batch(manifest, receipt, read)["unknown"]
    assert isinstance(rows, list) and len(rows) == 1 and isinstance(rows[0], dict)
    assert rows[0]["evidence"] == {field: value}
    assert rows[0]["state"] == "unknown" and receipt.read_bytes() == before


def test_prepare_collapses_code_spellings_without_merging_editions(tmp_path: Path) -> None:
    def query(name: str, arguments: dict[str, JsonValue]) -> JsonValue:
        codes = ["abc–001", "ＡＢＣ＿００１", "abc001", "ABC-001A", "ABC-01"]  # noqa: RUF001
        return {"ok": True, "result": {"items": [{"code": code} for code in codes]}}

    output = tmp_path / "manifest.json"
    prepare_batch({}, {}, "intake.item", output, query, source_pages=1)
    assert [row["arguments"]["code"] for row in json.loads(output.read_text())["calls"]] == [
        "ABC-001",
        "ABC-001A",
        "ABC-01",
    ]


def test_receipt_streaming_and_symlinks(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    manifest = tmp_path / "batch.json"
    receipt = tmp_path / "receipt.jsonl"
    manifest.write_text('{"calls":[{"arguments":{"code":"A-001"}}]}')
    run_batch(manifest, receipt, lambda *_: {"ok": True, "result": {"data": "x" * 10000}}, pace_seconds=0)
    with receipt.open("ab") as stream:
        stream.write(b'{"index":')
    alias = tmp_path / "alias"
    alias.symlink_to(receipt)
    with pytest.raises(ValueError, match="regular file"):
        run_batch(manifest, alias, lambda *_: pytest.fail("unexpected replay"), pace_seconds=0)
    assert receipt.read_bytes().endswith(b'{"index":')
    monkeypatch.setattr(Path, "read_bytes", lambda *_: pytest.fail("loaded full history"))
    result = run_batch(manifest, receipt, lambda *_: pytest.fail("unexpected replay"), pace_seconds=0)
    assert result["ok"] and receipt.read_text().endswith("\n")


def test_batch_check_recovers_magnet_evidence_via_receipts(tmp_path: Path) -> None:
    digest = "A" * 40
    manifest = tmp_path / "batch.json"
    receipt = tmp_path / "receipt.jsonl"
    manifest.write_text(
        json.dumps(
            {
                "calls": [
                    {"name": "intake.magnet.submit", "arguments": {"magnet": f"magnet:?xt=urn:btih:{digest}"}}
                ]
            }
        )
    )
    run_batch(manifest, receipt, lambda *_: {"status": 503, "ok": False}, pace_seconds=0)

    def read(name: str, arguments: dict[str, JsonValue]) -> JsonValue:
        assert name == "intake.receipts" and arguments == {"info_hashes": [digest]}
        return {
            "ok": True,
            "result": [
                {
                    "info_hash": digest,
                    "job_id": "job-1",
                    "work_id": "work-1",
                    "stage": "in_library",
                    "exported": True,
                }
            ],
        }

    rows = check_batch(manifest, receipt, read)["unknown"]
    assert isinstance(rows, list) and len(rows) == 1 and isinstance(rows[0], dict)
    assert rows[0]["lookup"] == "intake.receipts"
    assert rows[0]["evidence"] == {
        "info_hash": digest,
        "job_id": "job-1",
        "work_id": "work-1",
        "stage": "in_library",
        "exported": True,
    }
