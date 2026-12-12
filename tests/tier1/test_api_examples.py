"""Every example in the contract is a body the model would actually accept.

An example that has drifted from its schema is worse than no example: a reader copies it, gets
a 422, and learns to distrust the reference. Pydantic merges `model_config` across the MRO, so
a response model that subclasses a request model inherits its example, which then describes a
body that model would reject.
"""

from typing import Any

import pydantic
import pytest
from pydantic import BaseModel

import app.main  # noqa: F401 -- imported for the side effect of loading every model


def _models() -> list[type[BaseModel]]:
    """Every Pydantic model the app has loaded, by walking the subclass tree.

    Read from the classes rather than from `openapi.json`, so an example is checked against
    the model that declares it. Going via the contract would mean mapping schema names back
    to classes, which is the step that would quietly stop covering something.
    """
    seen: dict[str, type[BaseModel]] = {}

    def walk(cls: type[BaseModel]) -> None:
        for subclass in cls.__subclasses__():
            key = f"{subclass.__module__}.{subclass.__qualname__}"
            if key in seen:
                continue
            seen[key] = subclass
            walk(subclass)

    walk(BaseModel)
    return [model for model in seen.values() if model.__module__.startswith("app.")]


def _declared_examples(model: type[BaseModel]) -> list[Any]:
    extra = model.model_config.get("json_schema_extra")
    if not isinstance(extra, dict):
        return []
    examples = extra.get("examples")
    return list(examples) if isinstance(examples, list) else []


WITH_EXAMPLES = sorted(
    ((model.__name__, model) for model in _models() if _declared_examples(model)),
    key=lambda pair: pair[0],
)


def test_there_are_examples_to_check() -> None:
    """The test below iterates what it finds, so finding nothing would pass silently."""
    assert len(WITH_EXAMPLES) >= 5, [name for name, _ in WITH_EXAMPLES]


@pytest.mark.parametrize(("name", "model"), WITH_EXAMPLES, ids=[n for n, _ in WITH_EXAMPLES])
def test_the_example_is_a_body_the_model_accepts(name: str, model: type[BaseModel]) -> None:
    for index, example in enumerate(_declared_examples(model)):
        try:
            model.model_validate(example)
        except pydantic.ValidationError as invalid:
            raise AssertionError(
                f"{name}'s example {index} is not valid for {name}. If {name} inherits this "
                f"example from a parent model, give it one of its own -- Pydantic merges "
                f"model_config across the MRO, so a response model silently adopts its "
                f"request model's example.\n{invalid}"
            ) from invalid
