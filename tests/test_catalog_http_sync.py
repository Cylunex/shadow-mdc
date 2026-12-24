import json
from pathlib import Path
from unittest.mock import patch

import httpx
import pytest

from scripts.sync_catalog_http import SyncSettings, sync
from shadow_mdc.db.repository import Database, Repository
from shadow_mdc.domain import ProviderRecord
from shadow_mdc.services.catalog_export import compute_export_state, save_export_state


def test_http_sync_advances_only_after_matching_receipt_and_readback(tmp_path: Path) -> None:
    path = tmp_path / "shadow-mdc.db"
    db = Database(f"sqlite:///{path}")
    db.initialize()
    state = tmp_path / "export-manifest.json"
    config = tmp_path / "client.json"
    config.write_text('{"transport":"http","owner":"fixture"}')
    config.chmod(0o600)
    settings = SyncSettings.model_validate(
        {
            "catalog_base_url": "https://example.com/mdc",
            "skill_config": config,
            "target_data_dir": "/catalog",
        }
    )
    for code in ("FIX-101", "FIX-102"):
        with db.session() as session:
            Repository(session).upsert_provider_record(
                ProviderRecord(provider="fixture", external_id=code, code=code, title=code), overwrite=True
            )
        if code == "FIX-101":
            save_export_state(state, compute_export_state(data_dir=tmp_path, database=path))
    before = state.read_bytes()
    count = 1
    calls: list[str] = []

    def respond(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/mdc/api/catalog/import/upload"
        assert request.url.params["works_only"] == "true"
        assert b'filename="catalog.zip"' in request.read()
        calls.append(request.url.params["dry_run"])
        return httpx.Response(
            200,
            json={
                "dry_run": calls[-1] == "true",
                "bundle_kind": "export-bundle",
                "formal_works_imported": count,
            },
        )

    real_client = httpx.Client

    def mock_client(**kwargs: object) -> httpx.Client:
        return real_client(transport=httpx.MockTransport(respond))

    with (
        patch("scripts.sync_catalog_http.httpx.Client", side_effect=mock_client),
        patch("scripts.sync_catalog_http._http_call") as read,
    ):
        sync(tmp_path, path, settings, dry_run=True)
        assert state.read_bytes() == before
        read.assert_not_called()
        count = 0
        with pytest.raises(ValueError, match="unexpected catalog receipt"):
            sync(tmp_path, path, settings, dry_run=False)
        assert state.read_bytes() == before
        count = 1
        read.return_value = {"ok": True, "result": []}
        with pytest.raises(ValueError, match="incomplete catalog"):
            sync(tmp_path, path, settings, dry_run=False)
        assert state.read_bytes() == before
        read.return_value = {"ok": True, "result": [{"code": "FIX-102", "status": "matched"}]}
        sync(tmp_path, path, settings, dry_run=False)
        assert json.loads(read.call_args.args[-1])["arguments"]["codes"] == ["FIX-102"]
        assert state.read_bytes() != before
        sync(tmp_path, path, settings, dry_run=False)
        assert calls == ["true", "false", "false", "false"]
