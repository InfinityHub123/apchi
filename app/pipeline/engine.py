"""The real Apply engine.

Walks the Candidate through Validation, Apply, Verification and Commit.

Validation touches nothing but an ephemeral coordinator of its own, which is what
makes it safe to run on its own: the Validate action is this engine's `validate` and
nothing after it.

The ordering that matters most is in `apply`: the Secret is written *before* the DDL
is issued.
"""

import logging
from dataclasses import dataclass

from app import trust
from app.adapters.gateway import GatewayAdapter
from app.adapters.kubernetes import KubernetesAdapter
from app.adapters.trino import Trino
from app.config import Settings
from app.pipeline import checksum, preconditions, raw_files, server_configuration
from app.pipeline.admin_values import AdminStore
from app.pipeline.auto_rollback import declare_incident, restarts_coordinator, restore
from app.pipeline.candidate import CandidateStore
from app.pipeline.drain import Drain, Report
from app.pipeline.files import mount, write
from app.pipeline.impact import sections_needing_rollout
from app.pipeline.maintenance import MaintenanceStore
from app.pipeline.rollout import Restart, roll_out_all
from app.pipeline.snapshots import SnapshotStore
from app.pipeline.validation import validate_candidate
from app.pipeline.verification import CheckResult, VerificationFailed, verify
from app.sections import SectionName
from app.sections.admin import AdminValues
from app.sections.base import Cluster, Resources, SectionPlan, ValidationFailure
from app.sections.registry import REGISTERED
from app.sections.server_configuration import Role

logger = logging.getLogger(__name__)


class Engine:
    """One instance per Apply: it carries the state the stages share."""

    def __init__(
        self,
        apply_id: str,
        settings: Settings,
        candidates: CandidateStore,
        snapshots: SnapshotStore,
        trinos: list[Trino],
        kubernetes: KubernetesAdapter,
        maintenance: MaintenanceStore,
        admin: AdminStore,
        gateway: GatewayAdapter | None = None,
        report: Report | None = None,
    ) -> None:
        self._apply_id = apply_id
        self._settings = settings
        self._candidates = candidates
        self._snapshots = snapshots
        self._trinos = dict(zip((m.name for m in settings.clusters), trinos, strict=True))
        self._kubernetes = kubernetes
        self._maintenance = maintenance
        self._admin = admin
        self._desired: dict[SectionName, Resources] = {}
        self._plans: dict[SectionName, SectionPlan] = {}
        self._turns: dict[str, Turn] = {}
        self._delivered = False
        self._warnings: list[ValidationFailure] = []
        self._verification: list[CheckResult] = []
        self._clusters = self._build(AdminValues())
        #: None without Trino Gateway, where a restart ends what is running.
        self._drain = None if gateway is None else Drain(gateway, kubernetes, settings, report)

    def _build(self, admin: AdminValues) -> dict[str, Cluster]:
        return {
            member.name: Cluster(
                trino=self._trinos[member.name],
                kubernetes=self._kubernetes,
                settings=self._settings,
                member=member,
                admin=admin,
            )
            for member in self._settings.clusters
        }

    @property
    def _cluster(self) -> Cluster:
        """The first cluster: the one Validation reads and a rollback restores, because no
        other has been touched before it is verified."""
        return next(iter(self._clusters.values()))

    async def _freeze_admin_values(self) -> None:
        """Read the Admin values once and hold them for the rest of this Apply.

        Loaded here rather than in the constructor because it is I/O, and rebuilt into each
        Cluster because that is what every Section renders against.
        """
        self._clusters = self._build(await self._admin.load())

    def members(self) -> list[str]:
        """The clusters in the order this Apply rolls them out."""
        return list(self._clusters)

    async def validate(self) -> None:
        """Capture the Candidate, plan the change, then prove it against a real Trino.

        Static validation already ran on every request. What is left is the question
        static checks cannot answer: will Trino accept this? Nothing here reaches the
        Cluster, so a failure leaves it exactly as it was.
        """
        await self._assert_preconditions()
        await self._freeze_admin_values()
        # A Raw File at a path Apchi now renders -- one written before Apchi rendered it --
        # would replace Apchi's mount of that file (Kubernetes merges mounts by path, measured
        # on kind). Refused on every Apply until the Admin moves it, rather than converted:
        # splitting an arbitrary file into wiring and Admin keys would be a guess.
        raw_files.refuse_rendered_paths(self._cluster.admin)

        self._desired, current = await self._desired_and_baseline()
        self._plans = {
            section.name: section.plan(
                self._desired.get(section.name, {}), current.get(section.name, {})
            )
            for section in REGISTERED
        }
        logger.info(
            "planned",
            extra={name: plan.summary() for name, plan in self._plans.items()},
        )

        # Every cluster asked now, before anything is delivered: the Secrets are shared, so once
        # the first cluster's turn has written them, the others' would read as unchanged.
        self._turns = {
            name: await _turn(self._plans, self._desired, cluster)
            for name, cluster in self._clusters.items()
        }
        self._warnings = await validate_candidate(
            self._desired,
            self._plans,
            list(self._clusters.values()),
            self._apply_id,
            admin_changed=any(
                turn.raw_files_changed or turn.server_configuration_roles
                for turn in self._turns.values()
            ),
        )

    def warnings(self) -> list[ValidationFailure]:
        """What Validation found worth saying and not worth refusing over.

        Read by the caller after the stage rather than returned from it, for the same
        reason `rollout_needed` is: the runner drives every stage through one uniform
        callable, and a stage that answered differently from the rest would have to be
        special-cased in the loop.
        """
        return list(self._warnings)

    async def _desired_and_baseline(
        self,
    ) -> tuple[dict[SectionName, Resources], dict[SectionName, Resources]]:
        """What this Apply delivers, and what it is a change from.

        An Operator Apply delivers the Candidate, measured against the Snapshot it was
        derived from.
        """
        candidate = await self._candidates.load()
        return dict(candidate.sections), await self._snapshots.sections_of(candidate.base_snapshot)

    async def _assert_preconditions(self) -> None:
        """Before every Apply, not once at startup: a chart change can reintroduce a
        violation silently, and the resulting failure never looks like its cause."""
        # Both logged here and never added to the problems below. A certificate Apchi has
        # not reread is still a working certificate until the destination stops accepting
        # it, so refusing would block an Apply that would have succeeded -- and would do it
        # in the middle of a correct rotation (#193). An approaching expiry is the same:
        # there is nothing wrong with the Cluster, and nothing an Operator could do here.
        # This is where they are said because Apchi has no periodic task to say them on
        # (#196), which leaves a Cluster nobody applies to hearing nothing until a restart.
        trust.log_rotations()
        trust.log_expiring(self._settings.certificate_expiring_within_days)
        for member in self._settings.clusters:
            spec = preconditions.pod_spec(
                await self._kubernetes.deployment_pod_spec(member.coordinator_deployment_name)
            )
            await preconditions.check(
                self._kubernetes,
                spec,
                self._settings,
                member.worker_deployment_name,
                member.coordinator_deployment_name,
            )

    async def apply(self, member: str) -> None:
        """Patch the Secret, then issue the DDL.

        This order is the whole point. A failed DDL leaves a catalog recorded but not
        live -- Apchi knows, because the DDL returned an error, and can retry. The
        reverse order leaves a catalog that works today and silently disappears at
        the next pod restart, possibly weeks later, with nothing connecting the two
        events.

        There is no propagation race: nothing reads the seed mount until the next pod
        start, so the Secret write needs no wait before the DDL.

        The files once, in the first cluster's turn: every cluster reads the same Secrets.
        Then, in each cluster's own turn, what is particular to it -- its mounts, which are on
        its pod template and restart it when they change, and the live changes, issued to its
        coordinator.
        """
        if not self._delivered:
            await self._deliver()
            self._delivered = True
        cluster = self._clusters[member]
        # Before the mounts, which are on the pod template and restart the coordinator when
        # they change.
        if self._drain is not None and await _ends_queries(
            cluster,
            coordinator=self._turns[member].coordinator,
            workers=self._turns[member].workers,
        ):
            await self._drain.take_out(cluster)
        for section in REGISTERED:
            desired = self._desired.get(section.name, {})
            await mount(section, cluster, desired)
            await section.apply(cluster, desired, self._plans[section.name])
        await raw_files.mount(cluster)

    async def _deliver(self) -> None:
        cluster = self._cluster
        for section in REGISTERED:
            await write(section, cluster, self._desired.get(section.name, {}))
        await server_configuration.deliver(cluster)
        # After the Sections, so a raw file an Admin wrote to override something a Section
        # generates lands on top of it -- "Admin wins on conflict" (§14), expressed as
        # ordering rather than as a merge, because Apchi does not parse a raw file and so
        # cannot merge one.
        await raw_files.write(cluster)

    def rollout_needed(self, member: str) -> bool:
        """True when a Section Trino adopts only by restarting actually changed.

        Both halves matter. A Section that needs no restart never causes one, and a
        rollout-required Section that did not change does not either -- otherwise every
        Apply on a Cluster with resource groups configured would terminate every running
        query for nothing.
        """
        return self._turns[member].needed

    async def roll_out(self, member: str) -> None:
        """Restart the roles whose files changed, and only those.

        The coordinator for a Section, a raw file -- raw files are mounted on it alone -- or its
        own server configuration. The workers only for theirs: a catalog or a permission never
        reaches a worker's files (§7.4), and a worker-only change drains rather than ending
        every query.
        """
        turn = self._turns[member]
        await roll_out_all(
            self._kubernetes,
            restarts(
                self._clusters[member],
                self._desired,
                coordinator=turn.coordinator,
                workers=turn.workers,
            ),
            f"apply {self._apply_id} changed {', '.join(turn.changed)}",
        )

    async def verify(self, member: str) -> None:
        """Verification of one cluster, with its per-check results kept whichever way it goes.

        Kept on failure too, and that is the case worth having them: the Apply is about to
        be rolled back, and which check decided that is the question its record has to
        answer afterwards.
        """
        cluster = self._clusters[member]
        try:
            self._verification = await verify(
                cluster,
                self._desired,
                cluster.member.worker_deployment_name,
                self._settings.verification_catalog,
            )
        except VerificationFailed as exc:
            self._verification = exc.checks
            raise
        if self._drain is not None:
            await self._drain.bring_back(member)

    def verification(self) -> list[CheckResult]:
        """How each check came out on the cluster verified last. Empty until Verification
        has run.

        This Apply's own Verification only. Auto Rollback verifies again, against the
        configuration it restored, and that is a different question from whether this
        Apply's configuration was adopted.
        """
        return list(self._verification)

    async def roll_back(self) -> None:
        """Put the Cluster back on the latest Snapshot.

        The latest Snapshot is the one this Apply started from, and the pointer never
        moved: no Snapshot is created here. An Apply that failed before any Snapshot
        existed has nothing to go back to, and restoring an empty configuration is the
        right answer -- it undoes exactly what this Apply did.

        Nothing from this Apply's own plan is passed in. The rollback is a diff between
        two durable records, which is what would let it run after an Apchi restart as
        well as inside the Apply that failed.
        """
        await self._freeze_admin_values()
        latest = await self._snapshots.latest()
        sections = await self._snapshots.sections_of(None if latest is None else latest.number)
        await self._restore_each(sections)

    async def _restore_each(self, sections: dict[SectionName, Resources]) -> None:
        """Every cluster, in rollout order, so the ones verified on this Apply go back before
        the one that failed: if that one cannot come back on the old configuration either, it
        is the cluster that is broken, and the incident leaves the others on one Snapshot.

        A cluster this Apply never reached costs only a Verification: its pods started from
        the files being restored, so nothing restarts it.
        """
        for cluster in self._clusters.values():
            await self._restore(sections, cluster)
        await self._finish_drain()

    async def _restore(self, sections: dict[SectionName, Resources], cluster: Cluster) -> None:
        drained = self._drain is not None and await restarts_coordinator(sections, cluster)
        if drained:
            assert self._drain is not None
            await self._drain.take_out(cluster)
        await restore(sections, cluster)
        if drained:
            assert self._drain is not None
            await self._drain.bring_back(cluster.member.name)

    async def _finish_drain(self) -> None:
        """Every backend this rollout -- or one before it that never finished -- turned off
        is turned back on. Not reached when a cluster could not be put back: its backends stay
        out of routing, and the record with them."""
        if self._drain is not None:
            await self._drain.finish()

    async def declare_incident(self, reason: str) -> None:
        await declare_incident(self._apply_id, reason, self._maintenance, self._settings)

    async def commit(self) -> int | None:
        """Two writes, and the Snapshot goes in first.

        If the second fails the Snapshot still exists and still records a configuration
        that was applied and verified, so it is not rolled back -- what broke was
        MongoDB, and tearing down a healthy Cluster would not fix it. But the Apply that
        produced it is marked failed and never gets to record its number, so the
        Snapshot is left with nothing pointing at it. That is worth an error naming it,
        because it is otherwise only findable by noticing the numbering.
        """
        snapshot = await self._snapshots.commit(self._desired, self._apply_id)
        try:
            # The Candidate is re-derived from the new Snapshot, so its diff is empty.
            await self._candidates.reset(base_snapshot=snapshot.number)
        except Exception:
            logger.error(
                "committed Snapshot %s but could not re-derive the Candidate from it; "
                "the Snapshot is real and is the latest, and this Apply will report "
                "failure without referencing it",
                snapshot.number,
                exc_info=True,
            )
            raise
        logger.info("committed", extra={"snapshot": snapshot.number})
        await self._finish_drain()
        for cluster in self._clusters.values():
            await checksum.record_verified(cluster, snapshot.number)
        # Every Apply delivers the Admin values in force too, so after this one they are what
        # the Cluster has -- and what an Admin Apply's rollback must go back to.
        await self._admin.record_applied(self._cluster.admin)
        return snapshot.number


@dataclass(frozen=True)
class Turn:
    """What one cluster's turn restarts, decided before any cluster is touched."""

    sections: frozenset[SectionName]
    raw_files_changed: bool
    server_configuration_roles: frozenset[Role]
    behind: frozenset[Role]

    @property
    def coordinator(self) -> bool:
        return (
            bool(self.sections)
            or self.raw_files_changed
            or "coordinator" in self.server_configuration_roles
            or "coordinator" in self.behind
        )

    @property
    def workers(self) -> bool:
        return "worker" in self.server_configuration_roles or "worker" in self.behind

    @property
    def needed(self) -> bool:
        """A Section that needs no restart never causes one, and a rollout-required Section
        that did not change does not either -- otherwise every Apply on a Cluster with resource
        groups configured would terminate every running query for nothing."""
        return self.coordinator or self.workers

    @property
    def changed(self) -> list[str]:
        changed: list[str] = sorted(self.sections)
        if self.server_configuration_roles:
            roles = " and ".join(sorted(self.server_configuration_roles))
            changed.append(f"the {roles} server configuration")
        if self.raw_files_changed:
            changed.append("raw files")
        if self.behind:
            changed.append(f"the files the {' and '.join(sorted(self.behind))} started from")
        return changed


async def _turn(
    plans: dict[SectionName, SectionPlan],
    desired: dict[SectionName, Resources],
    cluster: Cluster,
) -> Turn:
    return Turn(
        sections=frozenset(await sections_needing_rollout(plans, desired, cluster)),
        # Raw files are not a Section and have no plan, so their restart decision comes from
        # the Cluster: what the coordinator is holding against what would be delivered. On an
        # Admin Apply every Section's plan is empty, which makes this the only thing that can
        # ask for a Rollout -- and §14 requires it to, because these values are read once at
        # start and are the class most able to stop Trino booting.
        raw_files_changed=await raw_files.changed(cluster),
        # The same question for Trino's own files, which every Apply renders from the Admin
        # values and the chart's wiring. Either can have moved without any Section moving.
        server_configuration_roles=frozenset(await server_configuration.changed_roles(cluster)),
        # And whether the pods were started from these files at all. A Secret can be new while
        # the pods still run the old ones -- an Apply stopped between writing and restarting,
        # or a cluster a failed Apply never reached -- and comparing Secrets alone would call
        # that Cluster up to date.
        behind=frozenset(await checksum.behind(cluster, desired)),
    )


async def _ends_queries(cluster: Cluster, *, coordinator: bool, workers: bool) -> bool:
    """Whether a restart leaves this cluster unable to run queries for a while, which is when
    Trino Gateway must stop sending it any.

    A coordinator restart always does: Trino has one, and its restart ends every query on it. A
    rolling worker restart does not -- a new worker starts before an old one drains -- but one
    the installer made Recreate stops every worker at once.
    """
    if coordinator:
        return True
    return workers and (
        await cluster.kubernetes.deployment_strategy(cluster.member.worker_deployment_name)
        == "Recreate"
    )


def restarts(
    cluster: Cluster,
    sections: dict[SectionName, Resources],
    *,
    coordinator: bool,
    workers: bool,
) -> list[Restart]:
    """The Deployments to restart, each with its own bound and the checksum of the files
    `sections` and the Cluster's Admin values render."""
    settings = cluster.settings
    chosen: list[Restart] = []
    if coordinator:
        chosen.append(
            Restart(
                cluster.member.coordinator_deployment_name,
                settings.rollout_timeout_seconds,
                drains=False,
                checksum=checksum.checksum("coordinator", cluster, sections),
            )
        )
    if workers:
        chosen.append(
            Restart(
                cluster.member.worker_deployment_name,
                settings.worker_rollout_timeout_seconds,
                drains=True,
                checksum=checksum.checksum("worker", cluster, sections),
            )
        )
    return chosen


class AdminEngine(Engine):
    """An Apply that carries an Admin change and creates no Snapshot.

    Two differences from an Operator Apply, and both follow from what Admin values are.

    It delivers the **latest Snapshot**, not the Candidate. Invariant 2 says what ran on a
    Cluster was the Snapshot merged with the Admin values current at the time, and that is
    exactly what this rebuilds with today's values. Delivering the Candidate instead would
    push an Operator's staged, unreviewed changes to the Cluster on an Admin's authority.

    It commits nothing. Snapshots are the history of Operator-managed configuration, and
    this Apply changed none of it (invariant 9, §14). The Apply record is the history of
    what the Admin did; the Snapshot pointer does not move.

    Everything else is the same pipeline -- validated on the ephemeral coordinator, rolled
    out, verified, rolled back on failure -- because arbitrary low-level values are
    precisely the class of configuration most able to stop Trino booting, and an Admin
    fixing something during an incident cannot be made to wait for an Operator.
    """

    async def _desired_and_baseline(
        self,
    ) -> tuple[dict[SectionName, Resources], dict[SectionName, Resources]]:
        latest = await self._snapshots.latest()
        sections = await self._snapshots.sections_of(None if latest is None else latest.number)
        # The same on both sides: nothing an Operator owns is changing, so every Section's
        # plan is empty and the Rollout decision comes from the Cluster instead.
        return dict(sections), sections

    async def roll_back(self) -> None:
        """Put the Admin values back, and the Cluster with them.

        This is where an Admin Apply differs from an Operator one, and the difference is in
        the spec rather than a choice made here. Invariant 2 says Admin values *survive* a
        rollback -- they are platform state, and an Operator's rollback should not revert
        them. But when the Apply that failed **was** the Admin change, those values are what
        broke the Cluster, and leaving them would redeliver the thing being rolled back.

        There is no Snapshot to restore them from: Admin values never enter one (invariant
        9). The pre-image `AdminStore.save` keeps is the only record of what the Cluster had,
        which is why it exists.

        The document is restored before the Cluster, so what the API reports and what the
        coordinator is running do not disagree in the window between them -- and so that a
        rollback repeated after a restart (§10) restores the same thing rather than a
        different one.
        """
        restored = await self._admin.restore_previous()
        self._clusters = self._build(restored)
        latest = await self._snapshots.latest()
        sections = await self._snapshots.sections_of(None if latest is None else latest.number)
        # Asked before the files are written, because afterwards the answer is always no.
        roles = await server_configuration.changed_roles(self._cluster)
        raw_changed = await raw_files.changed(self._cluster)
        await server_configuration.deliver(self._cluster)
        await raw_files.write(self._cluster)
        # Each coordinator restarted onto those files *before* its Sections are restored: they
        # are what broke it, and restoring a Section talks to Trino -- the catalogs ask it what
        # it holds. Measured on kind with `query.max-run-time=1ms`: restoring first asked the
        # broken coordinator, failed, and declared an incident over a rollback that one restart
        # would have finished.
        #
        # The first cluster restarts whenever the files moved, as a single cluster always has:
        # a pod that restarted for any reason during the Apply started from the new files under
        # the old checksum. After it, only a cluster whose pods started from other files: the
        # shared Secrets were rewritten in the first cluster's turn, so comparing them would
        # restart a cluster this Apply never reached onto the files it already runs.
        first = True
        for cluster in self._clusters.values():
            await raw_files.mount(cluster)
            behind = await checksum.behind(cluster, sections)
            coordinator = "coordinator" in behind or (
                first and (raw_changed or "coordinator" in roles)
            )
            workers = "worker" in behind or (first and "worker" in roles)
            drained = self._drain is not None and await _ends_queries(
                cluster,
                coordinator=coordinator or await restarts_coordinator(sections, cluster),
                workers=workers,
            )
            if drained:
                assert self._drain is not None
                await self._drain.take_out(cluster)
            if coordinator or workers:
                await roll_out_all(
                    self._kubernetes,
                    restarts(cluster, sections, coordinator=coordinator, workers=workers),
                    f"auto rollback of apply {self._apply_id}: the admin's files",
                )
            await restore(sections, cluster)
            if drained:
                assert self._drain is not None
                await self._drain.bring_back(cluster.member.name)
            first = False
        await self._finish_drain()

    async def commit(self) -> int | None:
        logger.info("admin apply committed no snapshot")
        await self._finish_drain()
        await self._admin.record_applied(self._cluster.admin)
        # The latest Snapshot is what this Apply delivered and verified, merged with the
        # Admin values now in force.
        latest = await self._snapshots.latest()
        for cluster in self._clusters.values():
            await checksum.record_verified(cluster, None if latest is None else latest.number)
        return None
