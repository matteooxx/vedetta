"""H6: every mutant's anchor still occurs exactly once in its file.

Run by `tools/mutation-check.py` only, listed in the table's `paths`, so it is part of
the tool's baseline: a stale anchor makes the baseline red and the tool stops before
any mutant, naming every stale one at once. A mutant whose anchor does not match is
never applied, so without this it would be reported as a test failing for nothing.

Deliberately not collected by a plain `pytest` (the file name does not start with
`test_`): an anchor is a line of product code, and whoever edits that line should not
get a red test for a table they never touched. The table is updated when the mutants
are next run.
"""
from __future__ import annotations

import os
import tomllib

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
TABLE = os.path.join(ROOT, "tests", "mutations", "sitemap_fetch.toml")


def _mutants() -> list[dict]:
    with open(TABLE, "rb") as handle:
        return tomllib.load(handle)["mutant"]


@pytest.mark.parametrize("mutant", _mutants(), ids=lambda m: m["id"])
def test_h6_mutant_anchor_occurs_exactly_once(mutant):
    with open(os.path.join(ROOT, mutant["file"]), encoding="utf-8", newline="") as handle:
        text = handle.read()
    assert text.count(mutant["old"]) == 1, (
        f"{mutant['id']}: anchor occurs {text.count(mutant['old'])} times in "
        f"{mutant['file']}, must be exactly once: {mutant['old']!r}")
