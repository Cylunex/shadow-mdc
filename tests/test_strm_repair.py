from pathlib import Path

from shadow_mdc.db.models import PanOfflineTask, Work
from shadow_mdc.db.repository import Database, Repository
from shadow_mdc.services.pan import PanSettings, RemoteVideo
from shadow_mdc.services.path_filter import MediaPathFilter
from shadow_mdc.services.strm_export import SIDECAR_NAME, export_work, read_sidecar
from shadow_mdc.services.strm_repair import apply_receipt, plan_receipt


def test_receipt_repair_checks_ownership_changes_backup_and_replay(tmp_path: Path) -> None:
    db = Database(f"sqlite:///{tmp_path / 'test.db'}")
    db.initialize()
    cfg = PanSettings(
        strm_enabled=True,
        strm_output_root=str(tmp_path / "strm"),
        pan_backend="openlist",
        openlist_base_url="http://example.test",
    )
    rules = MediaPathFilter(["promo"])
    with db.session() as session:
        repo = Repository(session)
        work = Work(id="w", primary_code="ABC-123", title="Fixture")
        session.add(work)
        session.flush()
        files = [
            RemoteVideo("/pack/" + n, n, relative_path="/pack/" + n)
            for n in ["promo.mp4", "ABC-123.mp4", "extra.mp4"]
        ]
        export = export_work(settings=cfg, code="ABC-123", videos=files, work=work, source_scope="owner")
        root = export.directory
        entries = read_sidecar(root)
        promo = root / next(e.name for e in entries if "promo" in e.name)
        task = PanOfflineTask(
            id="t",
            work_id="w",
            backend="openlist",
            status="done",
            directory_id="/",
            remote_path="/pack",
            info_hash="a" * 40,
            strm_path=str(promo),
        )
        session.add(task)
        session.flush()
        assert not plan_receipt(task, "ABC-123", cfg, "foreign", rules)
        assert not plan_receipt(task, "ABC-124", cfg, "owner", rules)
        plan = plan_receipt(task, "ABC-123", cfg, "owner", rules)
        assert plan and plan.quarantine == (promo.name,)
        original = promo.read_bytes()
        promo.write_text("manual")
        backup = tmp_path / "backup"
        assert not apply_receipt(plan, repo, cfg, "owner", rules, backup)
        assert not backup.exists()
        promo.write_bytes(original)
        assert apply_receipt(plan, repo, cfg, "owner", rules, backup)
        assert (backup / "t" / promo.name).read_bytes() == original
        assert (backup / "t" / SIDECAR_NAME).is_file()
        assert not promo.exists()
        assert [e.file_id for e in read_sidecar(root)] == ["/pack/ABC-123.mp4", "/pack/extra.mp4"]
        assert task.strm_path == str(plan.primary) and plan.primary.exists()
        assert not plan_receipt(task, "ABC-123", cfg, "owner", rules)
