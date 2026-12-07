"""Integration smoke tests for the external tools (R11).

These are *opt-in*: each is skipped unless the relevant tool (MFA / new-fave /
R+phontrast) is installed and on PATH. On a machine that has them — a lab box or a
CI runner with the tools provisioned — they verify Vowelchemy can actually drive
each tool, catching version drift that unit tests can't.
"""

import pytest

import numpy as np
import pandas as pd

from vowelchemy import alignment, extraction, metrics, phontrast, sample_data
from vowelchemy.analysis import add_vowel_labels, join_demographics
from vowelchemy.normalization import normalize
from vowelchemy.schema import ColumnSchema

# wait=True: these tests assert on real version strings, so probe synchronously
_mfa = alignment.mfa_status(wait=True)
_nf = extraction.newfave_status(wait=True)
_pj = phontrast.phontrast_status(wait=True)


@pytest.mark.skipif(not _mfa.available, reason="MFA not installed")
def test_mfa_detected_and_versioned():
    assert _mfa.version  # invokable and reports a version


@pytest.mark.skipif(not _nf.available, reason="new-fave not installed")
def test_newfave_detected_and_versioned():
    assert _nf.version


@pytest.mark.skipif(not _pj.available, reason="R + phontrast not installed")
def test_phontrast_end_to_end(tmp_path):
    tokens, speakers = sample_data.make_demo_dataset(n_per_cell=1, tokens_per_vowel=15)
    schema = ColumnSchema.detect(tokens)
    df = add_vowel_labels(join_demographics(tokens, speakers, schema), schema)
    df = normalize(df, schema, "lobanov").data
    res = phontrast.run_phontrast(
        df, features=["F1_norm", "F2_norm"], category_col="vowel_canon", work_dir=tmp_path,
        bw="scott.diag",  # the bandwidth the Python port implements exactly
    )
    assert res.ok and res.data is not None and not res.data.empty
    for col in ("vowel_a", "vowel_b", "jsd", "js_distance", "pillai", "pillai_p_value",
                "bhatt_affinity", "percent_overlap", "pillai_eq", "pillai_null_p95"):
        assert col in res.data.columns

    # Parity: the built-in engine is a port of phontrast, so with the same
    # bandwidth every metric must agree to floating-point precision. This is
    # the drift alarm for future phontrast releases.
    py = metrics.pairwise_separation(df, schema, bw="scott.diag")
    merged = py.merge(res.data, on=["vowel_a", "vowel_b"], suffixes=("_py", "_r"))
    assert len(merged) == len(res.data)
    for col in ("jsd", "js_distance", "pillai", "pillai_p_value", "pillai_eq", "bhatt_dist",
                "bhatt_affinity", "mahalanobis_dist", "percent_overlap", "pillai_null_p95"):
        a, b = merged[f"{col}_py"].astype(float), merged[f"{col}_r"].astype(float)
        assert np.allclose(a, b, atol=1e-8, equal_nan=True), col


@pytest.mark.skipif(not (_pj.available and _pj.supports_ranking),
                    reason="R + phontrast >= 2.5.0 not installed")
def test_phontrast_2_5_0_metrics_and_bw_scale_match_the_port(tmp_path):
    tokens, speakers = sample_data.make_demo_dataset(n_per_cell=1, tokens_per_vowel=15)
    schema = ColumnSchema.detect(tokens)
    df = add_vowel_labels(join_demographics(tokens, speakers, schema), schema)
    df = normalize(df, schema, "lobanov").data
    for scale in (1.0, 0.5, 2.0):
        res = phontrast.run_phontrast(
            df, features=["F1_norm", "F2_norm"], category_col="vowel_canon",
            work_dir=tmp_path / str(scale), bw="scott.diag", bw_scale=scale,
        )
        assert res.ok, res.notes
        py = metrics.pairwise_separation(df, schema, bw="scott.diag", bw_scale=scale)
        merged = py.merge(res.data, on=["vowel_a", "vowel_b"], suffixes=("_py", "_r"))
        assert len(merged) == len(res.data)
        for col in ("jsd", "js_distance", "percent_overlap", *metrics.EXTRA_METRIC_COLUMNS):
            a, b = merged[f"{col}_py"].astype(float), merged[f"{col}_r"].astype(float)
            if col == "bhatt_kde_dist":
                # -log of a vanishing coefficient. For fully disjoint vowels R's
                # densities underflow to an affinity of exactly 0 (distance Inf)
                # where the port's log-space sums still resolve ~1e-200; both
                # mean "no shared mass", so compare beyond that as equal.
                a, b = a.clip(upper=300.0), b.clip(upper=300.0)
            assert np.allclose(a, b, rtol=1e-6, atol=1e-8, equal_nan=True), (scale, col)


@pytest.mark.skipif(not (_pj.available and _pj.supports_ranking),
                    reason="R + phontrast >= 2.5.0 not installed")
def test_rank_contrasts_matches_the_port(tmp_path):
    """Same estimator on both sides → the whole ranking table agrees, flags included."""
    from vowelchemy import ranking

    rng = np.random.default_rng(7)
    seps = [0, .2, .5, .8, 1.2, 1.6, 2, 2.5, 3, 4, 9, 1.0, 0.6, 1.4]
    sizes = [260, 240, 300, 220, 250, 210, 230, 280, 205, 215, 240, 60, 120, 8]
    rows = []
    for i, (sep, n) in enumerate(zip(seps, sizes)):
        spread = 2.5 if i == 5 else 1.0  # one speaker whose contrast is in spread, not means
        a = rng.normal(0, 1, (n, 2))
        b = rng.normal(0, spread, (n + 13, 2)) + [sep, 0.0 if i == 5 else 0.2 * sep]
        for vowel, pts in (("IY", a), ("IH", b)):
            rows += [{"speaker": f"s{i:02d}", "vowel": vowel, "vowel_canon": vowel,
                      "F1_norm": p[0], "F2_norm": p[1]} for p in pts]
    df = pd.DataFrame(rows)
    schema = ColumnSchema.detect(df)

    r = phontrast.run_rank_contrasts(df, ["F1_norm", "F2_norm"], "speaker", bw="scott.diag",
                                     work_dir=tmp_path)
    assert r.ok, r.notes
    assert r.meta["bw"] == "scott.diag" and any("not measured" in n for n in r.notes)
    py = ranking.rank_contrasts(df, schema, "IY", "IH", "speaker",
                                estimator={"bw": "scott.diag", "eval_n": None, "loo": True})
    assert int(r.meta["k"]) == py.protocol["k"]
    assert int(r.meta["n_ceiling"]) == py.protocol["n_ceiling"] == 1
    assert list(py.table["group"]) == list(r.data["group"])
    assert list(py.table.columns) == list(r.data.columns)
    for col in py.table.columns:
        ours, theirs = py.table[col], r.data[col]
        if col in ("group", "rank_basis"):
            assert list(ours) == list(theirs), col
        elif col in ("at_ceiling", "flag", "rank_licensed", "flag_licensed", "sign_change", "set_aside"):
            norm = lambda v: None if v is None or v != v else bool(v)  # noqa: E731
            assert [norm(v) for v in ours] == [norm(v) for v in theirs], col
        else:
            assert np.allclose(ours.astype(float), theirs.astype(float), atol=1e-8, equal_nan=True), col

    # With phontrast's recommended estimator (plug-in bandwidth at d = 2) the
    # values differ slightly but the ordering of well-sampled speakers holds.
    rec = phontrast.run_rank_contrasts(df, ["F1_norm", "F2_norm"], "speaker", work_dir=tmp_path / "hpi")
    assert rec.ok and rec.meta["bw"] == "Hpi"
    both = py.table.merge(rec.data, on="group", suffixes=("_py", "_r"))
    assert np.allclose(both["sqrt_jsd_py"], both["sqrt_jsd_r"], atol=0.05)
