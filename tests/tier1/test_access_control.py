"""The generated access-control rules: only Apchi's identity may create or drop catalogs."""

import json

from app.sections.permissions.generator import render_rules


def test_apchi_gets_owner_and_everyone_else_gets_all() -> None:
    """checkCanCreateCatalog gates on the owner access mode, so owner is the whole
    point; `all` is full access to existing catalogs without it."""
    rules = json.loads(render_rules("apchi"))

    assert rules["catalogs"] == [
        {"user": "^apchi$", "allow": "owner"},
        {"allow": "all"},
    ]


def test_the_catch_all_rule_is_present() -> None:
    """canAccessCatalog returns false when nothing matches, so omitting the catch-all
    denies every End User access to every catalog."""
    rules = json.loads(render_rules("apchi"))

    catch_all = rules["catalogs"][-1]
    assert catch_all == {"allow": "all"}, "the last rule must match every identity"


def test_apchis_rule_comes_first() -> None:
    """First match wins. Behind the catch-all, Apchi would get `all` and lose the owner
    mode that CREATE CATALOG needs."""
    rules = json.loads(render_rules("apchi"))

    assert "user" in rules["catalogs"][0]


def test_the_identity_is_anchored_so_a_lookalike_does_not_match() -> None:
    """A bare `apchi` already cannot match `notapchi`, but the cost of being wrong is
    handing catalog DDL to anyone whose username contains Apchi's."""
    rules = json.loads(render_rules("apchi"))

    assert rules["catalogs"][0]["user"] == "^apchi$"
