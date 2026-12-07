"""phontrast 2.5.0's rank_contrasts() protocol, ported in vowelchemy.ranking."""

import math

import numpy as np
import pandas as pd
import pytest

from vowelchemy import ranking
from vowelchemy.schema import ColumnSchema


def cohort(seps, n=120, seed=3, sd_b=None):
    """One two-vowel speaker per separation value; ``n`` tokens per vowel (int or list)."""
    rng = np.random.default_rng(seed)
    ns = n if isinstance(n, (list, tuple)) else [n] * len(seps)
    rows = []
    for i, (sep, k) in enumerate(zip(seps, ns)):
        spread = (sd_b or {}).get(i, 1.0)
        a = rng.normal(0, 1, (k, 2))
        b = rng.normal(0, spread, (k + 5, 2)) + [sep, 0.0]
        for vowel, pts in (("IY", a), ("IH", b)):
            rows += [{"speaker": f"s{i:02d}", "vowel": vowel, "F1": p[0], "F2": p[1]} for p in pts]
    df = pd.DataFrame(rows)
    return df, ColumnSchema.detect(df)


SEPS = [0.0, 0.3, 0.6, 0.9, 1.2, 1.6, 2.0, 2.5, 3.0, 9.0]


def test_percentile_rank_scale_ties_and_exclusions():
    assert np.allclose(ranking.percentile_rank([10, 30, 20, 40]), [0.125, 0.625, 0.375, 0.875])
    # ties share their average rank
    assert np.allclose(ranking.percentile_rank([1, 1, 2]), [1 / 3, 1 / 3, 5 / 6])
    # masked and missing values get no rank and do not count toward k
    out = ranking.percentile_rank([1.0, np.nan, 3.0, 2.0], exclude=[False, False, True, False])
    assert np.allclose(out[[0, 3]], [0.25, 0.75]) and np.isnan(out[[1, 2]]).all()
    assert np.isnan(ranking.percentile_rank([np.nan])).all()
    with pytest.raises(ValueError):
        ranking.percentile_rank([1, 2], exclude=[True])


def test_protocol_floors_follow_dimensionality():
    assert ranking.protocol_floors(2)["rank_floor"] == 50
    assert ranking.protocol_floors(2)["flag_floor"] == 100
    assert ranking.protocol_floors(4) == {"d": 4, "rank_floor": 200, "flag_floor": 200,
                                          "calibrated_at": 4, "ordering_only": False}
    five = ranking.protocol_floors(5)
    assert five["rank_floor"] == 500 and math.isinf(five["flag_floor"])
    nine = ranking.protocol_floors(9)
    assert math.isinf(nine["rank_floor"]) and nine["ordering_only"]
    for bad in (0, 2.5, True):
        with pytest.raises(ValueError):
            ranking.protocol_floors(bad)


def test_estimator_recommendation_and_builtin_substitution():
    assert ranking.recommended_estimator(2)["bw"] == "Hpi"
    mid = ranking.recommended_estimator(8)
    assert (mid["bw"], mid["eval_n"], mid["loo"]) == ("scott.diag", 200, True)
    assert ranking.recommended_estimator(14)["loo"] is False
    built = ranking.builtin_estimator(2)
    assert built["bw"] == "scott.diag" and built["substituted"] == "Hpi"
    assert "substituted" not in ranking.builtin_estimator(8)


def test_rank_contrasts_orders_speakers_and_sets_the_ceiling_aside():
    df, schema = cohort(SEPS)
    res = ranking.rank_contrasts(df, schema, "IY", "IH", "speaker", dimensions=["F1", "F2"])
    t = res.table
    assert list(t.columns[:14]) == list(ranking.RANKING_COLUMNS)
    assert {"sqrt_jsd_half", "sqrt_jsd_double", "bw_shift", "sign_change", "set_aside"} <= set(t.columns)
    assert len(t) == len(SEPS)
    # sorted from most to least separated; the far-apart speaker sits at the ceiling
    assert t["sqrt_jsd"].is_monotonic_decreasing
    top = t.iloc[0]
    assert top["group"] == "s09" and top["at_ceiling"]
    assert np.isnan(top["pr_jsd"]) and np.isnan(top["pr_pillai"]) and top["flag"] is None
    ranked = t[~t["at_ceiling"]]
    k = len(ranked)
    assert res.protocol["k"] == k == len(SEPS) - 1 and res.protocol["n_ceiling"] == 1
    assert np.allclose(sorted(ranked["pr_jsd"]), (np.arange(1, k + 1) - 0.5) / k)
    assert np.allclose(ranked["rank_diff"], ranked["pr_jsd"] - ranked["pr_pillai"])
    # 120 tokens per vowel at d = 2: rank and flag are both licensed
    assert t["rank_licensed"].all() and t["flag_licensed"].all()
    assert set(t["rank_basis"]) == {"sqrt_jsd"}
    assert res.protocol["estimator"]["bw"] == "scott.diag"
    assert any("in place of" in line for line in res.summary())


def test_licensing_uses_the_smaller_category_and_withholds_the_flag():
    # 30 tokens: below the rank floor (50). 70: ranked by sqrt(JSD), flag unreadable (< 100).
    df, schema = cohort([0.2, 0.8, 1.4, 2.0], n=[30, 70, 120, 120])
    t = ranking.rank_contrasts(df, schema, "IY", "IH", "speaker", dimensions=["F1", "F2"]).table
    by = t.set_index("group")
    assert by.loc["s00", "n_min"] == 30 and not by.loc["s00", "rank_licensed"]
    assert by.loc["s00", "rank_basis"] == "pillai" and by.loc["s00", "flag"] is None
    assert by.loc["s01", "rank_licensed"] and not by.loc["s01", "flag_licensed"]
    assert by.loc["s01", "flag"] is None
    assert by.loc["s02", "flag"] in (True, False)


def test_a_planted_disagreement_is_flagged():
    # Same means, very different spread: Pillai sees no contrast, sqrt(JSD) sees a clear one.
    seps = [0.3, 0.6, 0.9, 1.2, 1.5, 1.8, 2.1, 2.4, 0.0]
    df, schema = cohort(seps, n=150, sd_b={8: 6.0})
    res = ranking.rank_contrasts(df, schema, "IY", "IH", "speaker", dimensions=["F1", "F2"])
    row = res.table.set_index("group").loc["s08"]
    assert row["pr_pillai"] < 0.2 and row["rank_diff"] >= 0.25
    assert row["flag"] is True
    assert "s08" in " ".join(res.summary())


def test_unmeasured_speakers_small_sets_and_bad_input():
    df, schema = cohort([0.5, 1.0, 1.5], n=[60, 60, 4])
    res = ranking.rank_contrasts(df, schema, "IY", "IH", "speaker", dimensions=["F1", "F2"],
                                 bw_check=False)
    assert list(res.table["group"]) == ["s01", "s00"]  # s02 has 4 tokens of one vowel
    assert res.protocol["dropped"] == ["s02"] and res.protocol["n_dropped"] == 1
    assert "sqrt_jsd_half" not in res.table.columns and "set_aside" not in res.table.columns
    notes = " ".join(res.warnings)
    assert "were not measured: s02" in notes and "Only 2 speakers" in notes
    assert "Bandwidth check not run." in res.summary()

    one, schema1 = cohort([1.0], n=60)
    with pytest.raises(ValueError, match="at least two measured groups"):
        ranking.rank_contrasts(one, schema1, "IY", "IH", "speaker", dimensions=["F1", "F2"])
    with pytest.raises(ValueError, match="two different vowels"):
        ranking.rank_contrasts(df, schema, "IY", "IY", "speaker", dimensions=["F1", "F2"])
    with pytest.raises(ValueError, match="group_by is required"):
        ranking.rank_contrasts(df, schema, "IY", "IH", "nope", dimensions=["F1", "F2"])
    with pytest.raises(ValueError, match="margin"):
        ranking.rank_contrasts(df, schema, "IY", "IH", "speaker", dimensions=["F1", "F2"], margin=0)
    with pytest.raises(ValueError, match="built-in engine supports"):
        ranking.rank_contrasts(df, schema, "IY", "IH", "speaker", dimensions=["F1", "F2"],
                               estimator={"bw": "Hpi", "loo": True})


def test_evaluation_subsample_is_reproducible_and_close_to_the_full_estimate():
    df, schema = cohort([0.4, 0.9, 1.4, 1.9], n=400)
    full = ranking.rank_contrasts(df, schema, "IY", "IH", "speaker", dimensions=["F1", "F2"],
                                  estimator={"bw": "scott.diag", "eval_n": None, "loo": True})
    sub = {"bw": "scott.diag", "eval_n": 200, "loo": True}
    a = ranking.rank_contrasts(df, schema, "IY", "IH", "speaker", dimensions=["F1", "F2"],
                               estimator=sub, eval_seed=1)
    b = ranking.rank_contrasts(df, schema, "IY", "IH", "speaker", dimensions=["F1", "F2"],
                               estimator=sub, eval_seed=1)
    assert a.table.equals(b.table)
    merged = full.table.merge(a.table, on="group", suffixes=("_full", "_sub"))
    assert np.allclose(merged["sqrt_jsd_full"], merged["sqrt_jsd_sub"], atol=0.08)
    assert not np.allclose(merged["sqrt_jsd_full"], merged["sqrt_jsd_sub"], atol=1e-12)
