"""Section Revert and Full Rollback: staging an earlier Snapshot into the Candidate.

Neither of these touches the Cluster. They stage, and then need an ordinary Apply
like any other edit -- which is what keeps the rule that nothing bypasses the
pipeline, and lets an Operator revert one Section and adjust another before applying
once. Both therefore produce a **new** Snapshot; the one being restored from is never
modified. See section 11.

The distinction worth keeping straight is what the Operator ends up with. A Section
Revert takes one Section back and leaves the others where they are, which is a
combination that has never run anywhere. A Full Rollback takes everything back
together. Neither is "a return to a known-good state", and the effect these functions
return says so in words rather than leaving the UI to imply otherwise.
"""

import logging
from collections.abc import Sequence

from pydantic import BaseModel, ConfigDict, Field

from app.api.errors import NotFound
from app.pipeline.candidate import Candidate, CandidateStore
from app.pipeline.impact import RESTART_WARNING, ApplyCost, cost_of
from app.pipeline.snapshots import SnapshotStore
from app.sections import SectionName
from app.sections.base import Cluster, SectionPlan
from app.sections.catalogs import SECTION as CATALOGS
from app.sections.catalogs import apply as catalog_apply
from app.sections.registry import REGISTERED, SECTIONS

logger = logging.getLogger(__name__)


class RevertRequest(BaseModel):
    """Which Snapshot to go back to. Shared by both recovery actions so the two cannot
    drift into different shapes for the same question."""

    model_config = ConfigDict(extra="forbid", json_schema_extra={"examples": [{"snapshot": 12}]})

    snapshot: int
    dry_run: bool = Field(
        default=False,
        description=(
            "Report what this would do and stage nothing. The answer is the same "
            "`RevertEffect` the real call returns, with `staged` false.\n\n"
            "In the body rather than as a query parameter, and that is a safety property "
            "rather than a style: this model forbids unknown fields, so `dryrun` or "
            "`dry-run` is a 422. A mistyped query parameter would be ignored, and the "
            "request it was meant to make harmless would go through and replace the "
            "Section for real."
        ),
    )


class RevertEffect(BaseModel):
    """What was staged, and what an Apply would then do to the Cluster.

    The catalog lists are the point of this model. A revert is not a paper change:
    applying it issues real DROP CATALOG statements, and "3 catalogs will be dropped"
    is a materially different warning from "the configuration will be rewritten".
    """

    #: A revert that drops a catalog, because that is the case worth seeing before causing
    #: it: `catalogs_dropped` becomes real `DROP CATALOG` statements at the next Apply, and
    #: `summary` is the sentence to put in front of an Operator rather than a field count.
    model_config = ConfigDict(
        json_schema_extra={
            "examples": [
                {
                    "from_snapshot": 12,
                    "staged": True,
                    "sections": ["catalogs"],
                    "other_sections_stay_at": 17,
                    "catalogs_dropped": ["events_clickhouse"],
                    "catalogs_created": [],
                    "catalogs_replaced": ["finance_pg"],
                    "cost": {
                        "restarts_coordinator": False,
                        "rollout_sections": [],
                        "queries_at_risk": None,
                        "warning": None,
                    },
                    "summary": (
                        "catalogs will be restored to Snapshot 12; every other Section stays "
                        "at Snapshot 17. That combination has never run. Applying this will "
                        "drop 1 catalog: events_clickhouse. Snapshot 12 is not modified; "
                        "applying this produces a new Snapshot."
                    ),
                }
            ]
        }
    )

    from_snapshot: int
    staged: bool = Field(
        description=(
            "Whether the Candidate was actually changed. False for a `dry_run`, where "
            "everything else in this response is what *would* have happened. The only field "
            "that distinguishes a preview from the act, so a client that ignores it cannot "
            "tell them apart."
        )
    )
    sections: list[SectionName] = Field(description="The Sections replaced in the Candidate.")
    other_sections_stay_at: int | None = Field(
        default=None,
        description="The Snapshot every other Section remains at. Null for a Full Rollback.",
    )
    catalogs_dropped: list[str] = Field(
        default_factory=list, description="Catalogs an Apply will DROP. Destructive."
    )
    catalogs_created: list[str] = Field(default_factory=list)
    catalogs_replaced: list[str] = Field(default_factory=list)
    cost: ApplyCost = Field(
        description=(
            "What applying this would cost the Cluster. A recovery action that restarts "
            "Trino must say so as loudly as the change that made it necessary."
        )
    )
    summary: str = Field(description="What this does, in words, for an Operator to read.")


async def _snapshot_sections(
    snapshots: SnapshotStore, number: int
) -> dict[SectionName, dict[str, object]]:
    if await snapshots.get(number) is None:
        raise NotFound(f"No Snapshot numbered {number}.")
    return await snapshots.sections_of(number)


async def _effect(
    candidate: Candidate,
    snapshots: SnapshotStore,
    clusters: Sequence[Cluster],
    number: int,
    sections: list[SectionName],
    others_stay_at: int | None,
    summary_for: str,
    staged: bool,
) -> RevertEffect:
    """The Apply that would follow, planned but not run.

    Planned with every Section's own planner against the Candidate's base Snapshot,
    because that is what Apply itself plans against -- so this reports the statements and
    the restart an Operator would actually cause, rather than a second reading of the same
    rules that can drift from them.
    """
    baseline = await snapshots.sections_of(candidate.base_snapshot)
    plans: dict[SectionName, SectionPlan] = {
        section.name: section.plan(candidate.sections.get(section.name, {}), baseline[section.name])
        for section in REGISTERED
    }

    catalogs = plans[CATALOGS]
    assert isinstance(catalogs, catalog_apply.CatalogPlan)

    effect = RevertEffect(
        from_snapshot=number,
        staged=staged,
        sections=sections,
        # Stated by the caller, never inferred from how many Sections were replaced: a
        # revert that happens to cover every registered Section is still not a Full
        # Rollback.
        other_sections_stay_at=others_stay_at,
        catalogs_dropped=catalogs.dropped,
        catalogs_created=catalogs.created,
        catalogs_replaced=catalogs.replaced,
        cost=await cost_of(plans, candidate.sections, clusters),
        summary="",
    )
    effect.summary = _summary(effect, summary_for)
    return effect


def _summary(effect: RevertEffect, kind: str) -> str:
    parts = [kind]
    if effect.catalogs_dropped:
        # Named, not counted. An Operator about to lose a catalog should see which one.
        parts.append(
            f"Applying this will drop {len(effect.catalogs_dropped)} "
            f"catalog{'s' if len(effect.catalogs_dropped) > 1 else ''}: "
            f"{', '.join(effect.catalogs_dropped)}."
        )
    else:
        parts.append("Applying this will drop no catalogs.")
    if effect.cost.restarts_coordinator:
        parts.append(RESTART_WARNING)
        if effect.cost.queries_at_risk is not None:
            parts.append(f"{effect.cost.queries_at_risk} are running or queued right now.")
    parts.append(
        f"Snapshot {effect.from_snapshot} is not modified; applying this produces a new Snapshot."
    )
    return " ".join(parts)


async def section_revert(
    candidates: CandidateStore,
    snapshots: SnapshotStore,
    clusters: Sequence[Cluster],
    section: SectionName,
    number: int,
    dry_run: bool = False,
) -> RevertEffect:
    """Replace one Section of the Candidate with its content from an earlier Snapshot.

    `dry_run` plans the same thing and stores nothing. The effect was always computed from
    the Candidate in memory, so the preview is the real answer rather than a second reading
    of the same rules -- what it costs is the save, and skipping the save is the whole of it.

    A dry run also records no audit event, because it changed nothing. The audit is written
    by `candidates.save`, which is exactly the call being skipped.
    """
    restored = await _snapshot_sections(snapshots, number)
    candidate = await candidates.load()
    candidate.sections[section] = dict(restored.get(section, {}))
    if not dry_run:
        # One act on one Section, not the list of resource edits it happens to amount to:
        # what somebody reading the trail wants to know is that this was a revert, and to
        # what.
        await candidates.save(
            candidate,
            category=section,
            action="reverted",
            detail=f"restored from Snapshot {number}",
        )

    effect = await _effect(
        candidate,
        snapshots,
        clusters,
        number,
        [section],
        candidate.base_snapshot,
        f"{section} will be restored to Snapshot {number}; every other Section stays at "
        f"Snapshot {candidate.base_snapshot}. That combination has never run.",
        staged=not dry_run,
    )
    logger.info(
        "section revert planned" if dry_run else "section reverted",
        extra={"section": section, "from_snapshot": number, "drops": len(effect.catalogs_dropped)},
    )
    return effect


async def full_rollback(
    candidates: CandidateStore,
    snapshots: SnapshotStore,
    clusters: Sequence[Cluster],
    number: int,
    dry_run: bool = False,
) -> RevertEffect:
    """Replace the entire Candidate with an earlier Snapshot.

    Reserved for a serious mistake, and never implicit: only an Operator asking for it
    by number gets it -- which is the reason `dry_run` matters more here than anywhere.
    This discards every staged change in every Section, including other people's, and
    before this the only way to see what that amounted to was to do it.
    """
    restored = await _snapshot_sections(snapshots, number)
    candidate = await candidates.load()
    candidate.sections = {name: dict(restored.get(name, {})) for name in SECTIONS}
    if not dry_run:
        # One act on the whole Candidate, not the long list of resource changes it amounts
        # to. A Full Rollback is reserved for a serious mistake and is never implicit, so
        # the trail has to say that is what happened and to which Snapshot -- which a
        # derived diff of every Section would bury.
        await candidates.save(
            candidate,
            category="pipeline",
            action="rolled_back",
            detail=f"the whole Candidate restored from Snapshot {number}",
        )

    effect = await _effect(
        candidate,
        snapshots,
        clusters,
        number,
        list(SECTIONS),
        None,
        f"The entire Candidate will be replaced with Snapshot {number}.",
        staged=not dry_run,
    )
    logger.warning(
        "full rollback planned" if dry_run else "full rollback staged",
        extra={"from_snapshot": number, "drops": len(effect.catalogs_dropped)},
    )
    return effect
