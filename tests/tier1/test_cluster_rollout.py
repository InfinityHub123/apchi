"""An Apply across several clusters goes one cluster at a time, and either reaches every one or
puts every one back.

A cluster after the first that fails its turn gets it once more: the configuration already
works on the clusters before it, so the likeliest cause is that cluster. Failing again, every
cluster is rolled back, so an Apply never leaves them on different Snapshots.
"""

import asyncio
from typing import Any

import pytest
from httpx import ASGITransport, AsyncClient

from app.config import Settings
from app.main import create_app
from app.pipeline.applies import ApplyEngine, Stage
from app.pipeline.verification import CheckResult
from app.sections.base import ValidationFailure

MEMBERS = ["trino-a", "trino-b", "trino-c"]


class ScriptedEngine:
    """Records every call, and fails the stage it is told to on the cluster it is told to."""

    def __init__(self, fail: tuple[str, str] | None = None, times: int = 99) -> None:
        self.fail = fail
        #: How many times the stage fails before it works.
        self.times = times
        self.calls: list[tuple[str, str]] = []
        self.committed = 0
        self.rolled_back = False

    def members(self) -> list[str]:
        return list(MEMBERS)

    async def validate(self) -> None:
        self.calls.append(("validate", ""))

    async def _step(self, stage: str, member: str) -> None:
        self.calls.append((stage, member))
        if self.fail == (stage, member) and self.times > 0:
            self.times -= 1
            raise RuntimeError(f"{stage} failed")

    async def apply(self, member: str) -> None:
        await self._step("apply", member)

    def rollout_needed(self, member: str) -> bool:
        return True

    async def roll_out(self, member: str) -> None:
        await self._step("roll_out", member)

    async def verify(self, member: str) -> None:
        await self._step("verify", member)

    async def commit(self) -> int | None:
        self.committed += 1
        return 7

    def warnings(self) -> list[ValidationFailure]:
        return []

    def verification(self) -> list[CheckResult]:
        return []

    async def roll_back(self) -> None:
        self.rolled_back = True

    async def declare_incident(self, reason: str) -> None: ...


def test_the_scripted_engine_satisfies_the_pipeline_interface() -> None:
    assert isinstance(ScriptedEngine(), ApplyEngine)


async def _run(settings: Settings, engine: ScriptedEngine) -> dict[str, Any]:
    app = create_app(settings)
    async with (
        AsyncClient(transport=ASGITransport(app=app), base_url="https://apchi") as client,
        app.router.lifespan_context(app),
    ):
        app.state.apply_runner._engine_factory = lambda _apply_id: engine
        apply_id = (await client.post("/api/v1/applies")).json()["id"]
        for _ in range(200):
            record: dict[str, Any] = (await client.get(f"/api/v1/applies/{apply_id}")).json()
            if record["stage"] in {Stage.SUCCEEDED, Stage.FAILED, Stage.INCIDENT}:
                return record
            await asyncio.sleep(0.05)
    raise AssertionError("the apply never finished")


def _turns(engine: ScriptedEngine) -> list[tuple[str, str]]:
    return [call for call in engine.calls if call[0] != "validate"]


async def test_each_cluster_is_verified_before_the_next_is_touched(settings: Settings) -> None:
    engine = ScriptedEngine()

    record = await _run(settings, engine)

    assert record["stage"] == Stage.SUCCEEDED
    assert _turns(engine) == [
        (stage, member) for member in MEMBERS for stage in ("apply", "roll_out", "verify")
    ]
    assert engine.committed == 1
    assert record["snapshot"] == 7
    # Each cluster's stages name it, so the history says how far the rollout got.
    named = [(e["stage"], e["detail"]) for e in record["history"] if e["detail"] in MEMBERS]
    assert named[:3] == [
        ("applying", "trino-a"),
        ("rolling_out", "trino-a"),
        ("verifying", "trino-a"),
    ]


@pytest.mark.parametrize("stage", ["apply", "roll_out", "verify"])
async def test_a_later_cluster_that_fails_once_gets_its_turn_again(
    settings: Settings, stage: str
) -> None:
    engine = ScriptedEngine(fail=(stage, "trino-b"), times=1)

    record = await _run(settings, engine)

    assert record["stage"] == Stage.SUCCEEDED, record.get("failure_reason")
    assert not engine.rolled_back and engine.committed == 1
    b = [call for call in _turns(engine) if call[1] == "trino-b"]
    # The whole turn again, from the start.
    assert b.count(("apply", "trino-b")) == 2
    retried = [e["detail"] for e in record["history"] if "retrying" in (e["detail"] or "")]
    assert retried == [f"trino-b: retrying after RuntimeError: {stage} failed"]


@pytest.mark.parametrize("stage", ["apply", "roll_out", "verify"])
async def test_a_later_cluster_that_fails_twice_rolls_every_cluster_back(
    settings: Settings, stage: str
) -> None:
    engine = ScriptedEngine(fail=(stage, "trino-b"))

    record = await _run(settings, engine)

    assert record["stage"] == Stage.FAILED
    assert engine.rolled_back and record["rollback"] == "succeeded"
    assert engine.committed == 0 and record["snapshot"] is None
    assert _turns(engine).count((stage, "trino-b")) == 2
    assert not any(member == "trino-c" for _, member in _turns(engine))
    assert record["failure_reason"].startswith("on cluster trino-b: RuntimeError")


async def test_the_first_cluster_gets_one_try(settings: Settings) -> None:
    """There a failure may be the configuration itself, which a second try would only repeat."""
    engine = ScriptedEngine(fail=("verify", "trino-a"))

    record = await _run(settings, engine)

    assert record["stage"] == Stage.FAILED
    assert engine.rolled_back and record["rollback"] == "succeeded"
    assert engine.committed == 0
    assert _turns(engine).count(("verify", "trino-a")) == 1
    assert not any(member != "trino-a" for _, member in _turns(engine))
