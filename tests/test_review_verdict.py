"""vedetta/review/verdict.py: the arithmetic that decides "not recommended".

Every rule here is ADR-0018 guarantee G6. Each test names the rule it protects and
can go red when that rule is broken. One test, the replacement property over every
combination, holds by construction against correct code and says so in its
docstring; it is kept for the mutations it kills.
"""
from __future__ import annotations

import ast
import dataclasses
import itertools
import os
from fractions import Fraction

import pytest

from vedetta.review import settings, verdict as verdict_module
from vedetta.review.verdict import MARKS, UNSUPPORTED, Mark, Verdict, verdict

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SOURCE = os.path.join(ROOT, "vedetta", "review", "verdict.py")
BAR = settings.DEFAULT_RECOMMEND_AT


def _criteria(*weights, must=()):
    return [{"id": f"c{i}", "weight": w, "must": i in must}
            for i, w in enumerate(weights)]


def _marks(*answers):
    """Each answer is "unstated", or (mark, verified)."""
    out = {}
    for i, answer in enumerate(answers):
        mark, ok = ("unstated", False) if answer == "unstated" else answer
        out[f"c{i}"] = {"mark": mark, "verified": ok, "quote": "x", "why": "y"}
    return out


NM = ("not_met", True)
MET = ("met", True)
U = "unstated"


# ---- the golden scenarios -------------------------------------------------------

def test_golden_one_silence_twice_and_one_verified_miss_is_recommended():
    """Weights 3,3,1; unstated, unstated, verified not_met; bar 60.
    score = 100*(1.5+1.5+0)/7 = 300/7 = 42.86 -> 43; ceiling = 100*(3+3+0)/7 = 85.7
    -> 86. The ceiling is over the bar, so the miss does not turn it down."""
    v = verdict(_criteria(3, 3, 1), _marks(U, U, NM), 60)
    assert (v.score, v.ceiling, v.recommended) == (43, 86, True)
    assert v.exact_score == Fraction(300, 7)
    assert v.exact_ceiling == Fraction(600, 7)


def test_golden_total_silence_scores_fifty_and_is_recommended():
    """Weights 3,3,1; all unstated: score 50, ceiling 100. Recommended on purpose:
    nothing was checked against the posting, and the page shows it under its own
    sub-list. If this became False, silence would count against a posting."""
    v = verdict(_criteria(3, 3, 1), _marks(U, U, U), 60)
    assert (v.score, v.ceiling, v.recommended) == (50, 100, True)
    assert v.against == ()


def test_golden_a_verified_miss_on_a_heavy_criterion_is_not_recommended():
    """Weights 3,3,1; verified not_met on a weight 3, then two unstated; bar 60.
    score = 100*(0+1.5+0.5)/7 = 200/7 = 28.6 -> 29; ceiling = 100*(0+3+1)/7 = 57.1
    -> 57 < 60 with a verified not_met present: not recommended."""
    v = verdict(_criteria(3, 3, 1), _marks(NM, U, U), 60)
    assert (v.score, v.ceiling, v.recommended) == (29, 57, False)
    assert v.ceiling_below_bar is True
    assert v.against == ("c0",)
    assert v.must_against == ()


def test_the_ceiling_not_the_score_decides_at_a_bar_between_them():
    """First golden row at bar 50: score 43 is under it, ceiling 86 is over it, and
    a verified not_met is present. Recommended. A rule that compared the score
    would turn the posting down on the model's silence."""
    v = verdict(_criteria(3, 3, 1), _marks(U, U, NM), 50)
    assert v.exact_score < 50 < v.exact_ceiling
    assert v.recommended is True


def test_the_ceiling_and_the_bar_are_on_the_same_zero_to_one_hundred_scale():
    """The ceiling is 600/7 = 85.7, not 0.857, when held against a bar of 60. On the
    wrong scale 0.857 < 60 would turn the first golden row down. Bar 60 recommends
    it; bar 86, just above the ceiling, turns it down."""
    v = verdict(_criteria(3, 3, 1), _marks(U, U, NM), 60)
    assert 85 < v.exact_ceiling < 86
    assert v.recommended is True and v.ceiling_below_bar is False
    assert verdict(_criteria(3, 3, 1), _marks(U, U, NM), 86).recommended is False


# ---- exactness ------------------------------------------------------------------

def test_the_exact_ceiling_decides_not_the_rounded_one():
    """Weights 101 and 149, verified not_met then verified met: ceiling is 149/250 =
    59.6, which round() shows as 60. 59.6 < 60 so not recommended; comparing the
    rounded 60 < 60 would recommend it. The page's number and the rule's differ."""
    v = verdict(_criteria(101, 149), _marks(NM, MET), 60)
    assert v.exact_ceiling == Fraction(298, 5)
    assert v.ceiling == 60
    assert v.recommended is False
    assert v.ceiling_below_bar is True


def test_an_exact_tie_with_the_bar_is_recommended():
    """Weights 2 and 3, verified not_met then verified met: ceiling exactly 3/5 =
    60. The rule is 'below', not 'at or below'."""
    v = verdict(_criteria(2, 3), _marks(NM, MET), 60)
    assert v.exact_ceiling == Fraction(60)
    assert v.recommended is True
    assert v.ceiling_below_bar is False


def test_decimal_weights_mean_what_the_reader_wrote():
    """1.01 and 1.49 in YAML must behave as 101 and 149. Fraction(float) would read
    the binary float nearest to 1.01 and could land on the other side of the bar."""
    a = verdict(_criteria(1.01, 1.49), _marks(NM, MET), 60)
    b = verdict(_criteria(101, 149), _marks(NM, MET), 60)
    assert a.exact_ceiling == b.exact_ceiling == Fraction(298, 5)
    assert a.recommended is b.recommended is False
    assert a.marks[0].weight == Fraction(101, 100)


def test_the_bar_is_read_as_written_too():
    """A bar of 59.6 against a ceiling of exactly 59.6 is a tie: recommended."""
    v = verdict(_criteria(101, 149), _marks(NM, MET), 59.6)
    assert v.recommend_at == Fraction(298, 5)
    assert v.recommended is True


def test_the_printed_score_is_the_exact_fraction_rounded_half_to_even():
    """Weights 23 and 17, verified met then verified not_met, bar 60. Score and
    ceiling are both exactly 23/40 of 100 = 57.5, and half-to-even rounds the exact
    fraction to 58. Float is not a clean discriminator here: multiplying by 100
    first, as the module does, float also reaches 57.5 and 58. 57.49999999999999
    (which rounds to 57) arises only from dividing first. The test's teeth are
    exact_score == Fraction(115, 2) together with the half-to-even 58. The verdict
    (57.5 < 60) is the same either way."""
    v = verdict(_criteria(23, 17), _marks(MET, NM), 60)
    assert v.exact_score == Fraction(115, 2)
    assert v.score == 58
    assert v.recommended is False


# ---- the rule's other branches --------------------------------------------------

def test_a_verified_miss_on_a_must_criterion_turns_it_down_at_any_ceiling():
    """A must criterion with a verified not_met is not recommended even when the
    ceiling is far above the bar."""
    v = verdict(_criteria(1, 9, must=(0,)), _marks(NM, MET), 1)
    assert v.exact_ceiling == 90
    assert v.recommended is False
    assert v.must_against == ("c0",)


def test_a_must_criterion_that_is_not_missed_does_not_decide_anything():
    """must matters only with a verified not_met on that criterion."""
    v = verdict(_criteria(1, 9, must=(0,)), _marks(U, NM), 1)
    assert v.must_against == ()
    assert v.recommended is True


def test_an_unsupported_miss_never_turns_a_posting_down():
    """not_met with no verified quote is unsupported: valued as unstated, never in
    `against`, never turns the posting down even on a must criterion."""
    v = verdict(_criteria(3, 3, 1, must=(0, 1)),
                _marks(("not_met", False), ("not_met", False), ("not_met", False)),
                99)
    assert [m.state for m in v.marks] == [UNSUPPORTED] * 3
    assert all(m.verified is False for m in v.marks)
    assert v.against == () and v.recommended is True
    assert v.exact_score == 50 and v.exact_ceiling == 100


@pytest.mark.parametrize("given", ["met", "partly", "not_met"])
def test_an_unsupported_mark_is_valued_as_unstated(given):
    """Unsupported counts 1/2 in the score and 1 in the ceiling, whatever the model
    claimed."""
    v = verdict(_criteria(1), _marks((given, False)), 60)
    (m,) = v.marks
    assert (m.state, m.value, m.best, m.given) == (
        UNSUPPORTED, Fraction(1, 2), Fraction(1), given)


def test_an_unstated_mark_is_never_verified():
    """'unstated' with verified true has no quote to check: verified is forced off
    and the state stays unstated, so it cannot become a verified anything."""
    marks = {"c0": {"mark": "unstated", "verified": True}}
    v = verdict(_criteria(1), marks, 60)
    (m,) = v.marks
    assert (m.verified, m.state, m.value, m.best) == (
        False, "unstated", Fraction(1, 2), Fraction(1))


@pytest.mark.parametrize("given,value,best", [
    ("met", 1, 1), ("partly", Fraction(1, 2), Fraction(1, 2)),
    ("not_met", 0, 0)])
def test_a_verified_mark_counts_at_its_own_value_in_score_and_ceiling(
        given, value, best):
    """Verified marks are the only ones whose ceiling value is their own."""
    (m,) = verdict(_criteria(1), _marks((given, True)), 60).marks
    assert (m.state, m.value, m.best) == (given, value, best)


def test_marks_carry_the_readers_id_and_the_criteria_order():
    """Ids match ignoring case and spaces; Mark.id is the id as written, stripped,
    and the marks follow the criteria's order, not the stored column's."""
    criteria = [{"id": " Work ", "weight": 2}, {"id": "Level", "weight": 1}]
    marks = {"LEVEL": {"mark": "met", "verified": True},
             "work": {"mark": "partly", "verified": True}}
    v = verdict(criteria, marks, 60)
    assert [m.id for m in v.marks] == ["Work", "Level"]
    assert [m.state for m in v.marks] == ["partly", "met"]
    assert v.weight_total == 3


def test_ask_is_not_required_and_extra_mark_keys_are_ignored():
    """A recomputation depends on weights and bar, not on the question's text or the
    model's sentences, quote or any key this module has never heard of."""
    v = verdict([{"id": "a", "weight": 1, "ask": "Is it?", "note": "n"}],
                {"a": {"mark": "met", "verified": True, "quote": "q", "why": "w",
                       "model_said": "x", "latency_ms": 12}}, 60)
    assert v.score == 100


def test_an_absent_must_means_false_not_true():
    """Two criteria with no must key, verified not_met then verified met, bar 1:
    nothing is a must, so the miss cannot turn the posting down while the ceiling
    (50) is over the bar. If absent meant true, every verified miss would."""
    criteria = [{"id": "c0", "weight": 3}, {"id": "c1", "weight": 3}]
    v = verdict(criteria, _marks(NM, MET), 1)
    assert v.must_against == ()
    assert v.against == ("c0",)
    assert v.recommended is True
    assert all(m.must is False for m in v.marks)


def test_against_lists_verified_misses_in_the_criteria_order():
    """The order is the criteria's own and nothing here re-sorts it. The ids are
    chosen so that ascending, descending and reversed orders all differ from it."""
    criteria = [{"id": "mid", "weight": 1}, {"id": "zeta", "weight": 1},
                {"id": "alpha", "weight": 1, "must": True}]
    marks = {k: {"mark": "not_met", "verified": True} for k in
             ("alpha", "zeta", "mid")}
    v = verdict(criteria, marks, 1)
    assert v.against == ("mid", "zeta", "alpha")
    assert v.must_against == ("alpha",)
    assert [m.id for m in v.marks] == ["mid", "zeta", "alpha"]


# ---- the property tests ---------------------------------------------------------

_COMBOS = [("met", True), ("met", False), ("partly", True), ("partly", False),
           ("not_met", True), ("not_met", False), ("unstated", True),
           ("unstated", False)]


def _all_cases():
    for answers in itertools.product(_COMBOS, repeat=3):
        for must in itertools.product([False, True], repeat=3):
            for bar in (1, 50, 99):
                criteria = [{"id": f"c{i}", "weight": w, "must": must[i]}
                            for i, w in enumerate((3, 3, 1))]
                marks = {f"c{i}": {"mark": a[0], "verified": a[1]}
                         for i, a in enumerate(answers)}
                yield criteria, marks, bar


def test_not_recommended_always_means_a_verified_not_met_exists():
    """G5's arithmetic half over all 8^3 x 2^3 x 3 combinations: a posting is never
    turned down on a score or a ceiling alone."""
    count = 0
    for criteria, marks, bar in _all_cases():
        count += 1
        v = verdict(criteria, marks, bar)
        if not v.recommended:
            assert v.against, (criteria, marks, bar)
            assert any(m.verified and m.state == "not_met" for m in v.marks)
    assert count == 8 ** 3 * 2 ** 3 * 3


def test_replacing_silence_with_verified_met_never_turns_a_posting_down():
    """HOLDS BY CONSTRUCTION, and is labelled so: the ceiling already values every
    unstated and unsupported mark at 1, so the replacement changes neither the
    ceiling nor the verified not_met marks, and the recommendation cannot move.
    It is not evidence about the model; it is kept for two mutations it kills: the
    score used in place of the ceiling, and silence valued below 1 in the ceiling."""
    for criteria, marks, bar in _all_cases():
        before = verdict(criteria, marks, bar)
        after_marks = {
            k: ({"mark": "met", "verified": True}
                if (e["mark"] == "unstated" or not e["verified"]) else e)
            for k, e in marks.items()}
        after = verdict(criteria, after_marks, bar)
        if not before.recommended:
            assert not after.recommended, (criteria, marks, bar)


# ---- the refusals ---------------------------------------------------------------

def _one(weight="MISSING"):
    c = {"id": "a"}
    if weight != "MISSING":
        c["weight"] = weight
    return [c]


_OK = {"a": {"mark": "met", "verified": True}}


@pytest.mark.parametrize("weight", [
    0, -1, True, False, None, "3", float("inf"), float("nan")])
def test_a_weight_that_is_not_a_positive_finite_number_is_refused(weight):
    """A zero weight divides by nothing; a bool would silently mean 1."""
    with pytest.raises(ValueError, match=r"criterion 'a': weight must be a positive"):
        verdict(_one(weight), _OK, 60)


def test_a_missing_weight_key_is_refused():
    with pytest.raises(ValueError, match=r"criterion 'a': weight must be a positive"):
        verdict(_one(), _OK, 60)


def test_a_negative_weight_is_refused_and_here_is_why():
    """Weights 3, 3, -1 with marks verified not_met, verified met, unstated: the
    ceiling is (0 + 3 - 1)/5 = 40 and the posting is turned down, while valuing that
    same silence at 0 gives 60 and recommends it. Silence pushing a posting under
    the bar is what the ceiling exists to prevent, so a negative weight is refused.
    Do not delete this test without reading that."""
    with pytest.raises(ValueError, match="inverts the ceiling"):
        verdict(_criteria(3, 3, -1), _marks(NM, MET, U), 60)


@pytest.mark.parametrize("criteria", [[], ()])
def test_no_criteria_is_refused_as_nothing_to_add_up(criteria):
    with pytest.raises(ValueError, match="nothing to add up"):
        verdict(criteria, {}, 60)


@pytest.mark.parametrize("cid", [None, "", "   ", 7, True])
def test_a_missing_empty_or_non_text_id_is_refused(cid):
    with pytest.raises(ValueError, match="missing, empty or non-text id"):
        verdict([{"id": cid, "weight": 1}], {}, 60)


def test_a_missing_id_key_is_refused():
    with pytest.raises(ValueError, match="missing, empty or non-text id"):
        verdict([{"weight": 1}], {}, 60)


def test_two_ids_that_fold_together_are_refused():
    with pytest.raises(ValueError, match="same id as criterion 'Work'"):
        verdict([{"id": "Work", "weight": 1}, {"id": " work", "weight": 1}], {}, 60)


def test_a_criterion_with_no_mark_is_refused_not_scored_as_silence():
    """The reader added a criterion after the review ran: a number for a question
    never asked would be invented."""
    criteria = [{"id": "a", "weight": 1}, {"id": "b", "weight": 1}]
    with pytest.raises(ValueError, match="criterion 'b' has no mark"):
        verdict(criteria, _OK, 60)


def test_a_mark_matching_no_criterion_is_refused():
    marks = dict(_OK, ghost={"mark": "met", "verified": True})
    with pytest.raises(ValueError, match="mark 'ghost' matches no criterion"):
        verdict(_one(1), marks, 60)


def test_two_marks_folding_to_one_id_are_refused():
    marks = {"a": _OK["a"], "A": _OK["a"]}
    with pytest.raises(ValueError, match="two marks share the id"):
        verdict(_one(1), marks, 60)


@pytest.mark.parametrize("entry", [
    {"mark": "excellent", "verified": True}, {"mark": None, "verified": True},
    {"verified": True}, {"mark": "met"}, {"mark": "met", "verified": "yes"},
    {"mark": "met", "verified": 1}, {"mark": "met", "verified": None}, "met", None])
def test_a_bad_mark_entry_is_refused(entry):
    with pytest.raises(ValueError, match=r"criterion 'a': (mark|verified|its mark)"):
        verdict(_one(1), {"a": entry}, 60)


@pytest.mark.parametrize("bar", [-1, 100.5, True, None, "60", float("nan"),
                                 float("inf")])
def test_a_bar_that_is_not_a_number_from_0_to_100_is_refused(bar):
    with pytest.raises(ValueError, match="recommend_at must be a number from 0 to 100"):
        verdict(_one(1), _OK, bar)


@pytest.mark.parametrize("bar", [0, 100])
def test_the_ends_of_the_bar_are_accepted(bar):
    assert verdict(_one(1), _OK, bar).recommend_at == bar


@pytest.mark.parametrize("marks", [[], "met", None, 3])
def test_marks_that_are_not_a_mapping_are_refused(marks):
    with pytest.raises(ValueError, match="marks must be a mapping"):
        verdict(_one(1), marks, 60)


@pytest.mark.parametrize("criterion", ["a", ["a", 1], None, 3])
def test_a_criterion_that_is_not_a_mapping_is_refused(criterion):
    with pytest.raises(ValueError, match="criterion 1 is not a mapping"):
        verdict([criterion], _OK, 60)


@pytest.mark.parametrize("key", [1, None, ("a",)])
def test_a_mark_stored_under_a_non_text_key_is_refused(key):
    with pytest.raises(ValueError, match="is not an id"):
        verdict(_one(1), {key: _OK["a"]}, 60)


@pytest.mark.parametrize("criteria", [{"id": "a", "weight": 1}, "a",
                                      (c for c in [{"id": "a", "weight": 1}])])
def test_criteria_that_are_not_a_list_are_refused_as_such(criteria):
    """What arrived is not a list, so that is what the message says. A mapping and a
    generator each hold a criterion, so 'there are no criteria' would be false of
    them. A string holds none, but is refused for its shape: iterating it yields
    characters, so it can never be a list of criteria. In no case is it an empty
    list that arrived."""
    with pytest.raises(ValueError, match="criteria must be a list of criteria"):
        verdict(criteria, _OK, 60)


def test_a_must_that_is_not_true_or_false_is_refused():
    with pytest.raises(ValueError, match="must is 'yes'"):
        verdict([{"id": "a", "weight": 1, "must": "yes"}], _OK, 60)


# ---- the surface ----------------------------------------------------------------

def test_the_vocabulary_is_exactly_four_and_valued_by_the_arithmetic():
    """Values are checked through the arithmetic (verified, one criterion), not
    against a second copy of the table."""
    assert set(MARKS) == {"met", "partly", "not_met", "unstated"}
    assert len(MARKS) == 4 and UNSUPPORTED == "unsupported"
    scores = {m: verdict(_one(1), {"a": {"mark": m, "verified": True}}, 0).exact_score
              for m in MARKS}
    assert scores == {"met": 100, "partly": 50, "unstated": 50, "not_met": 0}


def test_the_module_defines_no_default_bar_of_its_own():
    """settings.DEFAULT_RECOMMEND_AT is the only one; a second could drift from the
    example file."""
    assert not hasattr(verdict_module, "DEFAULT_RECOMMEND_AT")
    assert not any(n.lower().startswith("default") for n in dir(verdict_module))
    assert verdict(_one(1), _OK, BAR).recommend_at == BAR


def test_the_module_imports_only_the_standard_library():
    """A caller that needs a threshold, the worker or the page, will be tempted to
    import settings here for one."""
    with open(SOURCE, encoding="utf-8") as fh:
        tree = ast.parse(fh.read())
    roots = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            roots |= {a.name.split(".")[0] for a in node.names}
        elif isinstance(node, ast.ImportFrom):
            assert node.level == 0, "a relative import reaches into the package"
            roots.add(node.module.split(".")[0])
    assert roots <= {"__future__", "dataclasses", "fractions", "math"}, roots


def test_a_verdict_and_a_mark_are_frozen():
    v = verdict(_one(1), _OK, 60)
    with pytest.raises(dataclasses.FrozenInstanceError):
        v.score = 0
    with pytest.raises(dataclasses.FrozenInstanceError):
        v.marks[0].state = "met"
    assert isinstance(v, Verdict) and isinstance(v.marks[0], Mark)
