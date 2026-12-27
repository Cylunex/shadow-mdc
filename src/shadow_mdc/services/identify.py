from pydantic import BaseModel, ConfigDict

from ..db.models import MatchCandidateRow, Work
from ..db.repository import ProviderIdentityConflict, Repository
from ..domain import IdentityHints
from ..enums import MatchDecision, QueryMode
from ..matching import rank_candidates
from ..normalize_code import is_format_equivalent
from ..providers.base import ProviderFailure, ProviderRegistry, SearchBatch


class IdentifyResult(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    asset_id: str
    candidate_ids: tuple[str, ...]
    accepted_work_id: str | None
    failures: tuple[ProviderFailure, ...]


class IdentifyService:
    def __init__(self, repository: Repository, providers: ProviderRegistry):
        self._repository = repository
        self._providers = providers

    async def identify(self, asset_id: str) -> IdentifyResult:
        asset = self._repository.get_asset(asset_id)
        if asset is None:
            raise LookupError(f"asset {asset_id} not found")
        hints = IdentityHints.model_validate(asset.hints)
        if (
            hints.code
            and hints.mode is QueryMode.CODE
            and not hints.possible_volume_code
            and not hints.ambiguous_move
        ):
            existing = self._repository.find_work_by_code(hints.code)
            if existing is not None:
                self._repository.attach_asset_to_work(asset, existing)
                return IdentifyResult(
                    asset_id=asset.id,
                    candidate_ids=(),
                    accepted_work_id=existing.id,
                    failures=(),
                )
        revision = asset.updated_at.replace(tzinfo=None).isoformat()
        batch = await self._providers.search(hints)
        return self.apply_batch(asset_id, batch, expected_revision=revision)

    def apply_batch(
        self,
        asset_id: str,
        batch: SearchBatch,
        *,
        expected_revision: str | None = None,
    ) -> IdentifyResult:
        asset = self._repository.get_asset(asset_id, refresh=expected_revision is not None)
        if asset is None:
            raise LookupError(f"asset {asset_id} not found")
        if expected_revision and asset.updated_at.replace(tzinfo=None).isoformat() != expected_revision:
            raise ProviderIdentityConflict("asset changed during lookup")
        hints = IdentityHints.model_validate(asset.hints)
        ranked = rank_candidates(hints, batch.records)
        if (hints.possible_volume_code or hints.ambiguous_move) and not ranked:
            # A provider miss must leave the two local choices in the inbox.
            return IdentifyResult(
                asset_id=asset.id,
                candidate_ids=tuple(row.id for row in self._repository.list_candidates(asset.id)),
                accepted_work_id=asset.work_id,
                failures=batch.failures,
            )
        rows = self._repository.save_candidates(asset, ranked)
        accepted: Work | None = None
        if ranked and ranked[0].decision is MatchDecision.ACCEPT:
            first_row = _find_row(rows, ranked[0].record.provider, ranked[0].record.external_id)
            if first_row is not None:
                self._repository.provider_import_target(ranked[0].record)
                accepted = self._repository.accept_candidate(first_row.id, ranked_cast=True)
                primary_code = ranked[0].record.code
                if primary_code:
                    for candidate in ranked[1:]:
                        if candidate.decision is not MatchDecision.ACCEPT:
                            continue
                        if not candidate.record.code or not is_format_equivalent(
                            candidate.record.code,
                            primary_code,
                        ):
                            continue
                        if not self._repository.can_merge_provider_record(accepted, candidate.record):
                            continue
                        row = _find_row(
                            rows,
                            candidate.record.provider,
                            candidate.record.external_id,
                        )
                        if row is not None:
                            accepted = self._repository.merge_candidate_into_work(
                                row.id,
                                accepted.id,
                            )
        return IdentifyResult(
            asset_id=asset.id,
            candidate_ids=tuple(row.id for row in rows),
            accepted_work_id=accepted.id if accepted else None,
            failures=batch.failures,
        )


def _find_row(rows: list[MatchCandidateRow], provider: str, external_id: str) -> MatchCandidateRow | None:
    return next(
        (row for row in rows if row.provider == provider and row.external_id == external_id),
        None,
    )
