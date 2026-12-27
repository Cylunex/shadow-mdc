"""Shared accounting for R18 service and local dump gap fills."""

from dataclasses import dataclass, field

from ..db.models import Work
from ..db.repository import Repository, missing_provider_fields, provider_fill_plan
from ..domain import ProviderRecord


@dataclass
class R18EnrichOutcome:
    candidates: int = 0
    matched: int = 0
    updated: int = 0
    skipped: int = 0
    conflicts: int = 0
    filled: dict[str, int] = field(default_factory=dict)
    planned: int = 0
    would_fill: dict[str, int] = field(default_factory=dict)
    protected: dict[str, int] = field(default_factory=dict)

    def apply_match(
        self,
        repo: Repository,
        work: Work,
        record: ProviderRecord,
        *,
        dry_run: bool,
    ) -> None:
        """Count only fields actually offered by an identity-compatible source."""
        if not repo.can_merge_provider_record(work, record):
            self.conflicts += 1
            return
        plan = provider_fill_plan(work, record)
        for name in sorted(plan.protected):
            self.protected[name] = self.protected.get(name, 0) + 1
        if dry_run:
            self.planned += int(bool(plan.fields))
            for name in sorted(plan.fields):
                self.would_fill[name] = self.would_fill.get(name, 0) + 1
            return

        repo.merge_provider_into_work(work, record, only_missing=True)
        written = plan.fields - missing_provider_fields(work)
        self.updated += int(bool(written))
        for name in sorted(written):
            self.filled[name] = self.filled.get(name, 0) + 1
