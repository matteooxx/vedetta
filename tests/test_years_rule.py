"""The years-of-experience gate, against sentences adverts actually contain.

Several Example Alder postings arrived labelled "asks for more years than you
have: 40". Nobody asks for forty years of anything. Example Alder writes its age -
"40 years of excellence" - into its own boilerplate, and because the rule uses the
largest figure it finds, that one number outranked the real requirement beside it.

It is a `warning`, so it cost attention rather than opportunities - but a warning
that is wrong often enough stops being read, and then a real one goes past unnoticed.

These cases are the sentences, not the pattern. A regex can be rewritten; what must
keep holding is which sentences are requirements.
"""
from __future__ import annotations

import os

import pytest
import yaml

from vedetta.labels.engine import RuleEngine
from vedetta.profile import Profile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


@pytest.fixture(scope="module")
def engine():
    """The shipped rule, not a copy of it: a copy would drift from what runs."""
    with open(os.path.join(ROOT, "config", "rules.example.yaml"),
              encoding="utf-8") as handle:
        doc = yaml.safe_load(handle)
    rule = next(r for r in doc["rules"] if r["id"] == "seniority-threshold")
    return RuleEngine({"profile": {"max_years_experience": 4}, "rules": [rule]})


def _years(engine, text):
    labels = engine.apply(text, title="Software Engineer")
    return labels[0].value if labels else None


@pytest.mark.parametrize("sentence", [
    # The one that started it.
    "Example Alder, after 40 years of excellence, is hiring a Full Stack Engineer.",
    "Celebrating 40 years in business. 3+ years of experience with Go required.",
    "40 years of partnership with our customers.",
    "Our 401(k) plan is generous and vests after 2 years.",
    "The team has delivered for 30 years.",
])
def test_a_number_beside_the_word_years_is_not_a_requirement(engine, sentence):
    assert _years(engine, sentence) is None


@pytest.mark.parametrize("sentence,expected", [
    ("We need 8+ years of experience in distributed systems.", "8"),
    ("Minimum 10 years of relevant professional experience.", "10"),
    ("At least 5 years of hands-on experience with Kubernetes.", "5"),
    ("6 years experience in Python.", "6"),
    # Stated the other way round, which one capture group cannot do alone - hence
    # two patterns rather than one.
    ("Experience: 7+ years building platforms.", "7"),
    ("Experience of 9 years in a similar role.", "9"),
])
def test_a_real_requirement_is_still_caught(engine, expected, sentence):
    assert _years(engine, sentence) == expected


def test_the_requirement_is_read_past_an_unrelated_number(engine):
    """Matches do not overlap, so a false match swallows the true one behind it.
    "30 year old company" used to reach the word experience and report 30, taking
    the 6 with it."""
    assert _years(
        engine, "A 30 year old company seeking 6 years experience in Python.") == "6"


def test_a_range_is_read_at_its_lower_bound(engine):
    """"3-5 years" asks for three. Reading it as five would exclude a posting the
    reader qualifies for, and an exclusion is the expensive direction."""
    assert _years(engine, "3-5 years of experience with Kubernetes.") is None
    assert _years(engine, "6-9 years of experience with Kubernetes.") == "6"


def test_a_requirement_within_reach_produces_nothing(engine):
    """The label means "more than you have", so at or below the profile is silent."""
    assert _years(engine, "2 years of experience is plenty.") is None
    assert _years(engine, "4 years of experience required.") is None
    assert _years(engine, "5 years of experience required.") == "5"


def test_an_implausible_figure_is_dropped_rather_than_compared():
    """The ceiling is the second line of defence, for the next way a pattern turns
    out to be wrong. Tested directly, because the shipped pattern now refuses to
    produce a figure this large in the first place."""
    rule = {"id": "y", "kind": "gate", "severity": "warning", "explain": "years:",
            "extract": r"(\d{1,3})\s*years",
            "compare": {"operator": "gt", "field": "max_years_experience",
                        "ignore_above": 25}}
    engine = RuleEngine({"profile": {"max_years_experience": 4}, "rules": [rule]})
    assert engine.apply("40 years of excellence", title="x") == []
    # And it drops only the implausible one: the real requirement beside it stands.
    labels = engine.apply("40 years of excellence. 7 years of experience.", title="x")
    assert [l.value for l in labels] == ["7"]


def test_without_a_ceiling_the_largest_figure_still_wins():
    """Why the ceiling is needed at all: `max` is deliberate - the strictest stated
    requirement is the one that matters - and it is also what lets one stray number
    outrank the real one."""
    rule = {"id": "y", "kind": "gate", "severity": "warning", "explain": "years:",
            "extract": r"(\d{1,3})\s*years",
            "compare": {"operator": "gt", "field": "max_years_experience"}}
    engine = RuleEngine({"profile": {"max_years_experience": 4}, "rules": [rule]})
    assert engine.apply("40 years of excellence. 7 years of experience.",
                        title="x")[0].value == "40"


def test_a_figure_exactly_at_the_ceiling_is_compared_not_dropped():
    """The ceiling discards what is ABOVE it: the filter keeps `v <= ceiling`. A
    figure equal to it is a requirement like any other, and is compared."""
    rule = {"id": "y", "kind": "gate", "severity": "warning", "explain": "years:",
            "extract": r"(\d{1,3})\s*years",
            "compare": {"operator": "gt", "field": "max_years_experience",
                        "ignore_above": 25}}
    engine = RuleEngine({"profile": {"max_years_experience": 4}, "rules": [rule]})
    labels = engine.apply("25 years of experience.", title="x")
    assert [l.value for l in labels] == ["25"]


def test_operator_lt_fires_only_below_the_limit():
    """`operator: lt` is the other direction of the same comparison: a label when
    the figure is below the limit, silence at it and above it."""
    rule = {"id": "y", "kind": "gate", "severity": "warning", "explain": "years:",
            "extract": r"(\d{1,3})\s*years",
            "compare": {"operator": "lt", "field": "max_years_experience"}}
    engine = RuleEngine({"profile": {"max_years_experience": 4}, "rules": [rule]})
    assert [l.value for l in engine.apply("3 years of experience.", title="x")] == ["3"]
    assert engine.apply("4 years of experience.", title="x") == []
    assert engine.apply("5 years of experience.", title="x") == []


def test_compare_value_is_the_limit_when_compare_field_is_absent():
    """Without `compare.field` the limit is `compare.value`, a number written in the
    rule itself. The profile is empty here, so the limit can come from nowhere
    else."""
    rule = {"id": "y", "kind": "gate", "severity": "warning", "explain": "years:",
            "extract": r"(\d{1,3})\s*years",
            "compare": {"operator": "gt", "value": 4}}
    engine = RuleEngine({"profile": {}, "rules": [rule]})
    assert [l.value for l in engine.apply("5 years of experience.", title="x")] == ["5"]
    assert engine.apply("4 years of experience.", title="x") == []


def test_a_nan_ceiling_drops_every_figure():
    """A nan ceiling drops every figure, so the rule never fires: the filter keeps
    `v <= ceiling`, and nothing is `<= nan`. Written `figure > ceiling`, the ceiling
    test would be False for every figure too, and they would all be compared - which
    is why the predicate is spelled as the negation of `<=`, not as `>`."""
    rule = {"id": "y", "kind": "gate", "severity": "warning", "explain": "years:",
            "extract": r"(\d{1,3})\s*years",
            # In practice this arrives as `.nan` in rules.yaml, and nothing validates
            # it: configstore.py:153 whitelists the key name only. Written as
            # float("nan") so the test does not depend on the YAML library's spelling.
            "compare": {"operator": "gt", "field": "max_years_experience",
                        "ignore_above": float("nan")}}
    engine = RuleEngine({"profile": {"max_years_experience": 4}, "rules": [rule]})
    assert engine.apply("7 years of experience required.", title="x") == []


# --- the far-above rule, as shipped ------------------------------------------
#
# A second rule reads the same figure: a warning above `max_years_experience`, and a
# blocking label for 5 to 10 years. Read from the shipped files, so the examples a
# new installation copies are the ones tested.

def _shipped(name):
    with open(os.path.join(ROOT, "config", f"{name}.example.yaml"),
              encoding="utf-8") as handle:
        return yaml.safe_load(handle)


def _rule(rule_id):
    return next(r for r in _shipped("rules")["rules"] if r["id"] == rule_id)


@pytest.fixture(scope="module")
def shipped():
    """Every shipped rule with the shipped profile numbers: both years rules judge
    the same text, as they do in a run."""
    return RuleEngine(_shipped("rules"))


def _fired(engine, text, title="Software Engineer"):
    return {l.rule_id: l for l in engine.apply(text, title=title)
            if l.rule_id in ("seniority-threshold", "seniority-far-above")}


def test_five_years_fires_the_far_above_rule_and_four_does_not(shipped):
    fired = _fired(shipped, "We look for 5 years of experience with cloud tooling.")
    assert fired["seniority-far-above"].value == "5"
    assert fired["seniority-far-above"].severity == "blocking"
    # A gate, not a cluster: a cluster label counts as a target-track match.
    assert fired["seniority-far-above"].kind == "gate"
    # The text the digest shows for this label.
    assert fired["seniority-far-above"].explain == (
        "asks for 5 or more years of experience - figure read:")
    assert "seniority-far-above" not in _fired(
        shipped, "We look for 4 years of experience with cloud tooling.")
    # A range is read at its lower bound: three, which is within reach.
    assert "seniority-far-above" not in _fired(
        shipped, "We look for 3-5 years of experience with cloud tooling.")
    # The rule reads the body: a figure in the title alone is not a requirement.
    assert "seniority-far-above" not in _fired(
        shipped, "Join a friendly team.", title="Engineer, 6 years of experience")


def test_twelve_years_is_a_warning_only(shipped):
    fired = _fired(shipped, "Applicants need 12 years of experience in networking.")
    assert "seniority-far-above" not in fired
    assert fired["seniority-threshold"].value == "12"
    # Eleven is still under the blocking rule's ceiling of 10 plus one: warning only.
    assert list(_fired(
        shipped, "Applicants need 11 years of experience in networking.")) == ["seniority-threshold"]
    # The ceiling itself is compared, not dropped.
    assert "seniority-far-above" in _fired(
        shipped, "Applicants need 10 years of experience in networking.")


def test_twenty_five_years_fires_neither_and_fifteen_is_a_warning(shipped):
    assert _fired(shipped, "Applicants need 25 years of experience in networking.") == {}
    fired = _fired(shipped, "Applicants need 15 years of experience in networking.")
    assert list(fired) == ["seniority-threshold"]
    assert fired["seniority-threshold"].value == "15"
    # Sixteen is above the warning's ceiling: dropped, nothing fires.
    assert _fired(shipped, "Applicants need 16 years of experience in networking.") == {}


def test_the_two_years_rules_read_with_the_same_patterns():
    """One figure, two thresholds. Patterns that drifted apart would let the
    blocking rule read a figure the warning does not, or the other way round."""
    assert _rule("seniority-far-above")["extract"] == _rule("seniority-threshold")["extract"]
    assert len(_rule("seniority-far-above")["extract"]) == 2


def test_the_far_above_label_does_not_fold_a_posting_until_listed(shipped):
    """The shipped profile leaves the id commented out: the label is seen first,
    and only listing it under exclude_if makes the posting unworkable."""
    profile_doc = _shipped("profile")
    profile = Profile.from_dict(profile_doc)
    title = "Cloud Engineer"
    labels = shipped.apply("We look for 6 years of experience with Terraform.",
                           title=title)
    labels = labels + profile.labels_for(title, None)
    track = profile.track_label(labels)
    if track is not None:
        labels = labels + [track]
    assert "seniority-far-above" in {l.rule_id for l in labels}
    assert "seniority-far-above" not in profile.exclude_if
    assert profile.is_workable(labels)
    # And listing it does fold the same posting, so the check above is not vacuous.
    listed = Profile.from_dict(
        {**profile_doc, "exclude_if": profile.exclude_if + ["seniority-far-above"]})
    assert [l.rule_id for l in listed.blocked_by(labels)] == ["seniority-far-above"]


def test_the_far_above_label_is_not_a_track_match(shipped):
    """An off-track title stays folded by no-target-track: the far-above label is a
    gate, and a cluster label would count as the right kind of work."""
    profile = Profile.from_dict(_shipped("profile"))
    title = "Payroll Administrator"
    labels = shipped.apply("We look for 6 years of experience with payroll software.",
                           title=title)
    labels = labels + profile.labels_for(title, None)
    assert "seniority-far-above" in {l.rule_id for l in labels}
    track = profile.track_label(labels)
    assert track is not None and track.rule_id == "no-target-track"
    assert [l.rule_id for l in profile.blocked_by(labels)] == ["no-target-track"]
