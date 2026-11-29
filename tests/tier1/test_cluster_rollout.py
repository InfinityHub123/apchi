"""An Apply across several clusters goes one cluster at a time and stops at the first failure.

The clusters share one configuration, so a failure after the first is not rolled back: the
clusters before it were verified on what they now run, and the rest wait for another Apply.
"""

import asyncio
from typing import Any

import pytest
from httpx import ASGITransport, AsyncClient

from app.config import Settings
from app.main import create_app
from app.pipeline.applies import ApplyEngine, Stage
from app.sections.base import ValidationFailure

MEMBERS = ["trino-a", "trino-b", "trino-c"]


class ScriptedEngine:
    """Records every call, and fails the stage it is told to on the cluster it is told to."""

    def __init__(self, fail: tuple[str, str] | None = None) -> None:
        self.fail = fail
        self.calls: list[tuple[str, str]] = []
        self.committed: list[list[str]] = []
        self.rolled_back = False

    def members(self) -> list[str]:
        return list(MEMBERS)

    async def validate(self) -> None:
        self.calls.append(("validate", ""))

    async def _step(self, stage: str, member: str) -> None:
        self.calls.append((stage, member))
        if self.fail == (stage, member):
            raise RuntimeError(f"{stage} failed")

    async def apply(self, member: str) -> None:
        await self._step("apply", member)

    def rollout_needed(self, member: str) -> bool:
        return True

    async def roll_out(self, member: str) -> None:
        await self._step("roll_out", member)

    async def verify(self, member: str) -> None:
        await self._step("verify", member)

    async def commit(self, verified: list[str]) -> int | None:
        self.committed.append(list(verified))
        return 7

    def warnings(self) -> list[ValidationFailure]:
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
    assert engine.committed == [MEMBERS]
    assert record["snapshot"] == 7 and record["behind"] == []
    # Each cluster's stages name it, so the history says how far the rollout got.
    named = [(e["stage"], e["detail"]) for e in record["history"] if e["detail"] in MEMBERS]
    assert named[:3] == [
        ("applying", "trino-a"),
        ("rolling_out", "trino-a"),
        ("verifying", "trino-a"),
    ]


@pytest.mark.parametrize("stage", ["apply", "roll_out", "verify"])
async def test_a_failure_after_the_first_cluster_keeps_what_the_first_runs(
    settings: Settings, stage: str
) -> None:
    engine = ScriptedEngine(fail=(stage, "trino-b"))

    record = await _run(settings, engine)

    assert record["stage"] == Stage.FAILED
    assert not engine.rolled_back and record["rollback"] is None
    # Committed as what trino-a runs; trino-c never touched.
    assert engine.committed == [["trino-a"]]
    assert record["snapshot"] == 7
    assert record["behind"] == ["trino-b", "trino-c"]
    assert not any(member == "trino-c" for _, member in _turns(engine))
    assert record["failure_reason"].startswith("on cluster trino-b: RuntimeError")


async def test_a_failure_on_the_first_cluster_rolls_back(settings: Settings) -> None:
    engine = ScriptedEngine(fail=("verify", "trino-a"))

    record = await _run(settings, engine)

    assert record["stage"] == Stage.FAILED
    assert engine.rolled_back and record["rollback"] == "succeeded"
    assert engine.committed == []
    assert record["snapshot"] is None and record["behind"] == []
    assert not any(member != "trino-a" for _, member in _turns(engine))
