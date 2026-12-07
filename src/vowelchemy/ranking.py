"""Ranking speakers on one contrast — a Python port of phontrast 2.5.0's ``rank_contrasts()``.

phontrast 2.5.0 packages the measurement protocol recommended by the
simulation study "Estimand or estimator? Comparing vowel overlap measures
against a known ground truth" (Berry, under review, Sec. VII.A) so its steps
and conditions are applied and reported rather than assembled by hand:

1. **Measure** each speaker's contrast three ways on the same tokens:
   Jensen–Shannon distance (``sqrt_jsd``) and shared probability mass from one
   kernel density estimate, and the Pillai trace.
2. **Rank** the speakers on the percentile-rank scale
   ``(average rank − ½) / k``, after setting aside speakers at the √JSD
   ceiling (default 0.99), who are simply "fully separated" and cannot be
   ordered among themselves.
3. **Check** each speaker's √JSD rank against their Pillai rank and flag
   those who differ by ``margin`` (default 0.25 of the ordering) or more.

The study's conditions travel with the result: per-speaker sample-size floors
taken from the *smaller* category's count (``rank_licensed``,
``flag_licensed``, ``rank_basis``), a warning below eight speakers, and a
bandwidth check that recomputes √JSD at half and twice the diagonal Scott
bandwidth (``bw_shift``, ``sign_change``, ``set_aside``).

Column names and semantics follow phontrast.  The one difference is the
kernel at four dimensions or fewer: phontrast recommends the plug-in (``Hpi``)
bandwidth from R's *ks* package there, which has no Python port, so the
built-in engine uses the diagonal Scott bandwidth instead and says so in the
protocol summary.  Run the R engine (``phontrast.run_rank_contrasts``) for the
plug-in bandwidth.  With the estimator set to ``scott.diag`` on both sides the
two engines agree to floating-point precision (``tests/test_smoke_tools.py``).
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Optional, Sequence

import numpy as np
import pandas as pd

from . import metrics
from .analysis import canonical_vowel_series
from .constants import canonical_vowel
from .schema import ColumnSchema

DEFAULT_MARGIN = 0.25
DEFAULT_CEILING = 0.99
DEFAULT_MIN_TOKENS = 10
MIN_USEFUL_SPEAKERS = 8  # the calibration used sets of 32; eight is the smallest useful set

RANKING_COLUMNS = (
    "group", "n_tokens", "n_min", "sqrt_jsd", "pillai", "shared_mass",
    "at_ceiling", "pr_jsd", "pr_pillai", "rank_diff", "flag",
    "rank_licensed", "flag_licensed", "rank_basis",
)
BW_CHECK_COLUMNS = ("sqrt_jsd_half", "sqrt_jsd_double", "bw_shift", "sign_change", "set_aside")


def _check_dimension(d) -> int:
    if isinstance(d, bool) or not isinstance(d, (int, np.integer)) or d < 1:
        raise ValueError("d must be a single positive integer (the number of features)")
    return int(d)


def percentile_rank(x, exclude=None) -> np.ndarray:
    """The protocol's rank scale: ``(average rank − ½) / k`` over the kept values.

    Ties share their average rank.  Values that are missing or masked by
    ``exclude`` (the speakers at the √JSD ceiling) get ``nan`` and do not count
    toward ``k``.
    """
    x = np.asarray(x, dtype=float)
    mask = np.zeros(len(x), dtype=bool) if exclude is None else np.asarray(exclude, dtype=bool)
    if len(mask) != len(x):
        raise ValueError("exclude must be the same length as x")
    keep = ~mask & ~np.isnan(x)
    out = np.full(len(x), np.nan)
    k = int(keep.sum())
    if k:
        out[keep] = (pd.Series(x[keep]).rank(method="average").to_numpy() - 0.5) / k
    return out


def protocol_floors(d: int) -> dict:
    """Tokens per category (the smaller one) from which the ranking and the flag are licensed.

    Ranking: 50 at d = 2, 200 at d = 3–4, 500 at d = 5–8.  The agreement flag:
    100 at d = 2, 200 at d = 3–4, withheld from d = 5.  Above eight dimensions
    the study gives ordering evidence only.
    """
    d = _check_dimension(d)
    inf = math.inf
    if d <= 2:
        return {"d": d, "rank_floor": 50, "flag_floor": 100, "calibrated_at": 2, "ordering_only": False}
    if d <= 4:
        return {"d": d, "rank_floor": 200, "flag_floor": 200, "calibrated_at": 4, "ordering_only": False}
    if d <= 8:
        return {"d": d, "rank_floor": 500, "flag_floor": inf, "calibrated_at": 8, "ordering_only": False}
    return {"d": d, "rank_floor": inf, "flag_floor": inf, "calibrated_at": None, "ordering_only": True}


def recommended_estimator(d: int) -> dict:
    """The kernel settings the study used at each dimensionality (phontrast's table).

    Plug-in bandwidth on all tokens at d ≤ 4; diagonal Scott bandwidth with 200
    evaluation tokens per category from d = 5; no leave-one-out from d = 14.
    """
    d = _check_dimension(d)
    if d <= 4:
        return {"d": d, "tier": "d <= 4", "bw": "Hpi", "engine": "ks", "eval_n": None, "loo": True}
    if d <= 13:
        return {"d": d, "tier": "5 <= d <= 13", "bw": "scott.diag", "engine": "fast_diag",
                "eval_n": 200, "loo": True}
    return {"d": d, "tier": "d >= 14", "bw": "scott.diag", "engine": "fast_diag",
            "eval_n": 200, "loo": False}


def builtin_estimator(d: int) -> dict:
    """:func:`recommended_estimator` as the built-in engine can run it.

    Identical from five dimensions up.  At d ≤ 4 the plug-in bandwidth is
    replaced by the diagonal Scott bandwidth (``substituted`` records it).
    """
    est = recommended_estimator(d)
    if est["bw"] not in metrics.BANDWIDTHS:
        est = {**est, "bw": "scott.diag", "engine": "builtin", "substituted": "Hpi"}
    return est


@dataclass
class RankingResult:
    """The ranking table plus the protocol it was produced under (phontrast's ``attr(x, "protocol")``)."""

    table: pd.DataFrame
    protocol: dict
    warnings: list[str] = field(default_factory=list)

    def summary(self) -> list[str]:
        """The lines phontrast's ``print()`` method writes above the table."""
        p, t = self.protocol, self.table
        est, floors = p["estimator"], p["floors"]
        fmt = lambda f: "none" if math.isinf(f) else f"{f:g}"  # noqa: E731
        n = len(t)
        lines = [
            f"{n} speaker{'' if n == 1 else 's'}, {p['d']} feature{'' if p['d'] == 1 else 's'} "
            f"({', '.join(p['features'])}); contrast {p['vowel_a']}~{p['vowel_b']}.",
            "sqrt(JSD), Pillai, and shared mass from the same tokens; kernel: "
            f"{est['bw']}, {'all tokens' if est.get('eval_n') is None else str(est['eval_n']) + ' evaluation tokens'}, "
            f"leave-one-out {'on' if est['loo'] else 'off'}."
            + (f" (Built-in engine: {est['bw']} in place of phontrast's recommended {est['substituted']}.)"
               if est.get("substituted") else ""),
            f"Ranked: {p['k']}"
            + (f" ({p['n_ceiling']} at ceiling, sqrt(JSD) >= {p['ceiling']:g})" if p["n_ceiling"] else "")
            + f". Floors at d = {p['d']}: rank from {fmt(floors['rank_floor'])}, "
            f"flag from {fmt(floors['flag_floor'])} tokens per category"
            + ("; above eight dimensions: ordering evidence only" if floors["ordering_only"] else "") + ".",
        ]
        flagged = t.loc[t["flag"].map(is_true), "group"].tolist()
        unread = int((t["flag"].isna() & ~t["at_ceiling"]).sum())
        lines.append(
            f"Below rank floor (rank with Pillai): {int((~t['rank_licensed']).sum())}. "
            f"Flag not readable: {unread}. "
            f"Flagged (|rank_diff| >= {p['margin']:g}): {len(flagged)}"
            + (f" -> {', '.join(map(str, flagged))}" if flagged else "") + "."
        )
        if p["bw_check"]:
            aside = t.loc[t["set_aside"].map(is_true), "group"].tolist()
            lines.append(f"Bandwidth check (scott.diag x0.5 / x2): {len(aside)} set aside"
                         + (f" -> {', '.join(map(str, aside))}" if aside else "") + ".")
        else:
            lines.append("Bandwidth check not run.")
        if p["n_dropped"]:
            lines.append("Not measured (too few tokens or not two categories): "
                         f"{p['n_dropped']} -> {', '.join(map(str, p['dropped']))}.")
        return lines


def _sqrt_jsd(a: np.ndarray, b: np.ndarray, bw: str, bw_scale: float, est: dict,
              eval_seed: Optional[int], with_overlap: bool = False) -> tuple[float, float]:
    """√JSD (and optionally shared mass) from one kernel pass; ``nan`` when the estimate fails."""
    try:
        mc = metrics._mc_pair_kde(a, b, bw, bw_scale, eval_n=est.get("eval_n"), eval_seed=eval_seed)
        jsd = metrics._jsd_mc(mc, loo=bool(est["loo"]))
    except (np.linalg.LinAlgError, ValueError, FloatingPointError):
        return float("nan"), float("nan")
    shared = metrics._overlap_mc(mc) if with_overlap else float("nan")
    return (float(math.sqrt(jsd)) if np.isfinite(jsd) else float("nan")), shared


def _tri(values: np.ndarray, readable: np.ndarray) -> pd.Series:
    """Three-valued column: ``True``/``False`` where readable, ``None`` (R's ``NA``) elsewhere.

    Kept as Python objects so a fully readable column does not collapse to a
    plain boolean one and ``None`` stays distinguishable from ``False``.
    """
    return pd.Series([bool(v) if ok else None for v, ok in zip(values, readable)], dtype=object)


def is_true(value) -> bool:
    """``True`` only for a real true — not ``None``/``NaN`` (unreadable) and not ``False``."""
    return isinstance(value, (bool, np.bool_)) and bool(value)


def rank_contrasts(
    df: pd.DataFrame,
    schema: ColumnSchema,
    vowel_a: str,
    vowel_b: str,
    group_by: str,
    dimensions: Optional[Sequence[str]] = None,
    margin: float = DEFAULT_MARGIN,
    ceiling: float = DEFAULT_CEILING,
    bw_check: bool = True,
    estimator: Optional[dict] = None,
    min_tokens: int = DEFAULT_MIN_TOKENS,
    eval_seed: Optional[int] = None,
) -> RankingResult:
    """Rank the levels of ``group_by`` (speakers) on the ``vowel_a``~``vowel_b`` contrast.

    One row per measured speaker, sorted from most to least separated, with
    phontrast's columns: ``group, n_tokens, n_min, sqrt_jsd, pillai,
    shared_mass, at_ceiling, pr_jsd, pr_pillai, rank_diff, flag,
    rank_licensed, flag_licensed, rank_basis`` and, with ``bw_check``,
    ``sqrt_jsd_half, sqrt_jsd_double, bw_shift, sign_change, set_aside``.

    A speaker is measured when both vowels are present with at least
    ``max(min_tokens, d + 1)`` tokens each.  ``flag`` is ``None`` where the
    speaker's smaller category is below the flag floor (the comparison is not
    readable there); ``rank_basis`` says which measure to rank that speaker by
    (``"sqrt_jsd"`` at or above the rank floor, else ``"pillai"``).
    ``estimator`` defaults to :func:`builtin_estimator`.

    Raises ``ValueError`` when fewer than two speakers can be measured.
    """
    for name, value in (("margin", margin), ("ceiling", ceiling)):
        if not (isinstance(value, (int, float)) and math.isfinite(value) and 0 < value <= 1):
            raise ValueError(f"{name} must be a single number in (0, 1]")
    if not group_by or group_by not in df.columns:
        raise ValueError("group_by is required: rank_contrasts() ranks the speakers (or other "
                         "units) named by that column")
    dims = metrics._resolve_dimensions(df, dimensions)
    if not dims:
        raise ValueError("no usable feature columns (expected e.g. F1_norm and F2_norm)")
    d = len(dims)
    est = dict(estimator) if estimator else builtin_estimator(d)
    if est.get("bw") not in metrics.BANDWIDTHS:
        raise ValueError(f"the built-in engine supports bandwidths {metrics.BANDWIDTHS}; "
                         f"got {est.get('bw')!r} (use the R engine for phontrast's plug-in selectors)")
    est.setdefault("eval_n", None)
    est.setdefault("loo", True)
    floors = protocol_floors(d)
    min_per_category = max(int(min_tokens), metrics.kde_min_category_tokens(d))

    va, vb = canonical_vowel(vowel_a), canonical_vowel(vowel_b)
    if va == vb:
        raise ValueError("choose two different vowels to rank a contrast")
    canon = canonical_vowel_series(df, schema)
    complete = df[dims].notna().all(axis=1) & df[group_by].notna()
    sub = df.loc[complete & canon.isin([va, vb])]
    sub_canon = canon.loc[sub.index]

    rows, dropped = [], []
    for level, frame in sub.groupby(group_by, sort=True):
        vow = sub_canon.loc[frame.index]
        a = frame.loc[vow == va, dims].to_numpy(dtype=float)
        b = frame.loc[vow == vb, dims].to_numpy(dtype=float)
        n_min = min(len(a), len(b))
        if n_min < min_per_category:
            dropped.append(str(level))
            continue
        sqrt_jsd, shared = _sqrt_jsd(a, b, est["bw"], 1.0, est, eval_seed, with_overlap=True)
        row = {
            "group": str(level), "n_tokens": len(frame), "n_min": n_min,
            "sqrt_jsd": sqrt_jsd, "pillai": metrics.pillai_score(a, b), "shared_mass": shared,
        }
        if bw_check:
            row["sqrt_jsd_half"] = _sqrt_jsd(a, b, "scott.diag", 0.5, est, eval_seed)[0]
            row["sqrt_jsd_double"] = _sqrt_jsd(a, b, "scott.diag", 2.0, est, eval_seed)[0]
        rows.append(row)

    notes: list[str] = []
    if dropped:
        notes.append(f"{len(dropped)} group(s) with fewer than {min_per_category} tokens in a "
                     f"category, or without both vowels, were not measured: {', '.join(dropped)}.")
    if len(rows) < 2:
        raise ValueError(
            f"rank_contrasts() needs at least two measured groups to rank; got {len(rows)}. "
            + (notes[0] if notes else "One speaker measured once on one contrast gives nothing to rank."))
    out = pd.DataFrame(rows)
    n_failed = int((out["sqrt_jsd"].isna() | out["pillai"].isna()).sum())
    if n_failed:
        notes.append(f"{n_failed} of {len(out)} group(s) could not be fully estimated and carry no value.")

    # Step 2: percentile ranks over the speakers below the ceiling.
    out["at_ceiling"] = out["sqrt_jsd"].notna() & (out["sqrt_jsd"] >= ceiling)
    ceil = out["at_ceiling"].to_numpy()
    out["pr_jsd"] = percentile_rank(out["sqrt_jsd"], ceil)
    out["pr_pillai"] = percentile_rank(out["pillai"], ceil)
    out["rank_diff"] = out["pr_jsd"] - out["pr_pillai"]
    k = int(out["pr_jsd"].notna().sum())

    # Licensing, from the smaller category's count.
    n_min = out["n_min"].to_numpy()
    out["rank_licensed"] = n_min >= floors["rank_floor"]
    # The agreement test is undefined when dimensionality outruns the sample (d >= 2n).
    out["flag_licensed"] = (n_min >= floors["flag_floor"]) & (d < 2 * n_min)
    out["rank_basis"] = np.where(out["rank_licensed"], "sqrt_jsd", "pillai")

    # Step 3: the agreement flag, read only where licensed (and where a rank exists).
    diff = out["rank_diff"].to_numpy()
    licensed = out["flag_licensed"].to_numpy()
    with np.errstate(invalid="ignore"):
        flagged = np.abs(diff) >= margin
    out["flag"] = _tri(flagged, licensed & ~np.isnan(diff))

    if bw_check:
        pr_half = percentile_rank(out["sqrt_jsd_half"], ceil)
        pr_double = percentile_rank(out["sqrt_jsd_double"], ceil)
        pr_pillai = out["pr_pillai"].to_numpy()
        shift = pr_half - pr_double
        out["bw_shift"] = shift
        with np.errstate(invalid="ignore"):
            crosses = (pr_half - pr_pillai) * (pr_double - pr_pillai) < 0
            moved = np.abs(shift) >= margin
        sign_change = out["flag"].map(is_true).to_numpy(dtype=bool) & crosses
        out["sign_change"] = sign_change
        # R's three-valued `NA | x`: a missing shift is "set aside" only via a sign change.
        out["set_aside"] = _tri(moved | sign_change, ~np.isnan(shift) | sign_change)

    if k < MIN_USEFUL_SPEAKERS:
        notes.append(f"Only {k} speakers enter the ranking; eight is the smallest useful set "
                     "(the calibration used sets of 32).")

    out = out.sort_values("sqrt_jsd", ascending=False, na_position="last", kind="stable")
    cols = [*RANKING_COLUMNS, *(c for c in BW_CHECK_COLUMNS if c in out.columns)]
    out = out[cols].reset_index(drop=True)
    protocol = {
        "features": list(dims), "d": d, "vowel_a": va, "vowel_b": vb, "group_col": group_by,
        "k": k, "n_ceiling": int(out["at_ceiling"].sum()), "n_dropped": len(dropped),
        "dropped": dropped, "margin": float(margin), "ceiling": float(ceiling),
        "estimator": est, "bw_check": bool(bw_check), "floors": floors,
        "min_per_category": min_per_category, "eval_seed": eval_seed, "engine": "builtin",
    }
    return RankingResult(table=out, protocol=protocol, warnings=notes)
