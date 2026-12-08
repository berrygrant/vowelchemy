"""Force-alignment via the Montreal Forced Aligner (MFA 3.x).

Vowelchemy does not bundle MFA — it is a large Kaldi-based tool best installed
in its own conda environment (see the README).  This module *detects* an MFA
install and drives it:

* stage a corpus directory when audio and transcripts live in separate folders;
* download the acoustic model + pronunciation dictionary if needed;
* optionally validate the corpus;
* run ``mfa align`` and report where the TextGrids landed.

The canonical MFA 3.x commands used here are::

    mfa model download acoustic  english_us_arpa
    mfa model download dictionary english_us_arpa
    mfa validate <corpus_dir> <dictionary> <acoustic_model>
    mfa align    <corpus_dir> <dictionary> <acoustic_model> <output_dir>

Three things changed across the 3.3 and 3.4 releases (current: 3.4.5), and
this module follows them:

* **Command names.** MFA 3.4 introduced a single-file model format distributed
  on Hugging Face with its own commands (``mfa align_hf <corpus> <model_id>
  <output>``); in MFA 4.0 those take over the plain names, and the
  dictionary-plus-acoustic-model commands above live on as ``align_legacy`` /
  ``validate_legacy``.  The ``_legacy`` spellings already work from 3.4.3, so
  they are used whenever the detected version has them (:func:`mfa_command`) —
  the same call keeps working after an upgrade to 4.0.
* **Cleaning.** Since 3.3.6 MFA wipes its previous run by default, so
  ``clean=False`` now has to say ``--no_clean`` explicitly.
* **Alignment quality.** Every run writes ``alignment_analysis.csv`` next to
  the TextGrids; 3.4 added signal-to-noise ratio, intensity deviation and the
  longest run of minimum-length phones to it, and moved the phone-duration
  deviation to log-duration.  :func:`read_alignment_analysis` and
  :func:`summarize_alignment_analysis` surface it.

MFA expects each ``<basename>.wav`` to sit next to a ``<basename>.lab`` (or
``.txt``) transcript, optionally grouped into per-speaker sub-folders.

Reference: McAuliffe, Socolof, Mihuc, Wagner & Sonderegger (2017), *Montreal
Forced Aligner: Trainable text-speech alignment using Kaldi*, Interspeech —
full citation in ``docs/REFERENCES.md``.
"""

from __future__ import annotations

import os
import re
import shutil
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Optional

import pandas as pd

from .constants import DEFAULT_ACOUSTIC_MODEL, DEFAULT_DICTIONARY
from .corpus import CorpusInventory, textgrid_with_tier_name
from .runners import CommandResult, ToolStatus, probe_version, run_streaming, which

MFA_INSTALL_HINT = (
    "MFA installs through conda/mamba only — pip cannot deliver a working\n"
    "aligner, because its Kaldi bindings are published on conda-forge:\n"
    "  mamba create -n aligner -c conda-forge montreal-forced-aligner\n"
    "  mamba activate aligner\n"
    "  mfa model download acoustic english_us_arpa\n"
    "  mfa model download dictionary english_us_arpa\n"
    "Then use 'Set up tools' in the app to point Vowelchemy at that\n"
    "environment — you never have to activate it again."
)


# First release whose command group accepts the ``_legacy`` spellings.
MFA_LEGACY_ALIAS_VERSION = (3, 4, 3)
# The release this module was last checked against (conda-forge / PyPI).
MFA_CURRENT_VERSION = "3.4.5"
ALIGNMENT_ANALYSIS_FILE = "alignment_analysis.csv"
STAGING_DIR_NAME = "_mfa_corpus"


def parse_mfa_version(text: Optional[str]) -> Optional[tuple[int, ...]]:
    """``(3, 4, 5)`` from ``"3.4.5"``, ``"mfa 3.4.5"`` or ``"3.5.0a1"``; ``None`` if unreadable."""
    match = re.search(r"(\d+)\.(\d+)(?:\.(\d+))?", text or "")
    if not match:
        return None
    return tuple(int(g) for g in match.groups(default="0"))


def mfa_command(name: str, version: Optional[str] = None) -> str:
    """The subcommand to run for the dictionary + acoustic-model workflow.

    ``align`` / ``validate`` until the ``_legacy`` spellings exist (3.4.3),
    then ``align_legacy`` / ``validate_legacy``: identical on 3.4, and still
    the dictionary-based commands on 4.0, where the plain names switch to the
    Hugging Face model format.  An unreadable version keeps the plain name.
    """
    parsed = parse_mfa_version(version)
    if parsed is not None and parsed >= MFA_LEGACY_ALIAS_VERSION:
        return f"{name}_legacy"
    return name


def _installed_version(executable: str) -> Optional[str]:
    """MFA's version for choosing command spellings (cached; waits for the first probe)."""
    return probe_version(executable, version_args=("version",), wait=True) if which(executable) else None


def mfa_status(executable: str = "mfa", wait: bool = False) -> ToolStatus:
    """Detect whether MFA is available and grab its version.

    ``wait=False`` (the default, used by the API) never blocks on MFA starting:
    presence is a filesystem check and the version fills in on a later poll.
    """
    path = which(executable)
    version = probe_version(executable, version_args=("version",), wait=wait) if path else None
    return ToolStatus(name="Montreal Forced Aligner", path=path,
                      version=version, install_hint=MFA_INSTALL_HINT)


# --------------------------------------------------------------------------- #
# Corpus staging (handles audio + transcripts in separate folders)
# --------------------------------------------------------------------------- #
@dataclass
class StagingResult:
    corpus_dir: Path
    n_staged: int
    skipped: list[str] = field(default_factory=list)
    linked: bool = True
    retiered: int = 0  # TextGrid transcripts staged with their tier renamed to the speaker


def stage_corpus(
    inventory: CorpusInventory,
    dest_dir: str | os.PathLike,
    link: bool = True,
    per_speaker: bool = True,
) -> StagingResult:
    """Build an MFA-ready corpus directory from a discovered inventory.

    Each pairable recording is placed as ``<dest>/<speaker>/<stem>.wav`` next to
    a ``<stem>.lab`` transcript.  Symlinks are used by default (fast, no copy);
    set ``link=False`` to copy instead (needed for some network filesystems).
    """
    dest = Path(dest_dir).expanduser()
    dest.mkdir(parents=True, exist_ok=True)
    n = retiered = 0
    skipped: list[str] = []

    for item in inventory.items:
        if not item.audio or not (item.transcript or item.textgrid):
            if item.audio or item.transcript or item.textgrid:
                skipped.append(item.stem)
            continue
        target_dir = dest / item.speaker if per_speaker else dest
        target_dir.mkdir(parents=True, exist_ok=True)

        _place(item.audio, target_dir / f"{item.stem}{item.audio.suffix}", link)
        # Prefer a plain-text transcript; MFA reads .lab and .txt.
        transcript = item.transcript
        if transcript is not None:
            suffix = transcript.suffix if transcript.suffix.lower() in {".lab", ".txt"} else ".lab"
            _place(transcript, target_dir / f"{item.stem}{suffix}", link)
        elif item.textgrid is not None:
            # Align directly from an existing (word-only) TextGrid. MFA reads the
            # speaker of a TextGrid from its tier name, so a single-tier
            # transcript is staged as a copy whose tier carries the speaker id.
            target = target_dir / f"{item.stem}.TextGrid"
            renamed = textgrid_with_tier_name(item.textgrid, item.speaker) if per_speaker else None
            if renamed is not None:
                if target.exists() or target.is_symlink():
                    target.unlink()
                target.write_text(renamed, encoding="utf-8")
                retiered += 1
            else:
                _place(item.textgrid, target, link)
        n += 1

    return StagingResult(corpus_dir=dest, n_staged=n, skipped=skipped, linked=link,
                         retiered=retiered)


def _place(src: Path, dst: Path, link: bool) -> None:
    if dst.exists() or dst.is_symlink():
        dst.unlink()
    if link:
        try:
            os.symlink(os.path.abspath(src), dst)
            return
        except (OSError, NotImplementedError):
            pass  # fall back to copy (e.g. Windows without privilege)
    shutil.copy2(src, dst)


# --------------------------------------------------------------------------- #
# Model download / validate / align
# --------------------------------------------------------------------------- #
def download_models(
    acoustic_model: str = DEFAULT_ACOUSTIC_MODEL,
    dictionary: str = DEFAULT_DICTIONARY,
    on_output: Optional[Callable[[str], None]] = None,
    executable: str = "mfa",
) -> list[CommandResult]:
    """Download the acoustic model and dictionary (idempotent in MFA)."""
    results = [
        run_streaming([executable, "model", "download", "acoustic", acoustic_model],
                      on_output=on_output),
        run_streaming([executable, "model", "download", "dictionary", dictionary],
                      on_output=on_output),
    ]
    return results


def validate_corpus(
    corpus_dir: str | os.PathLike,
    dictionary: str = DEFAULT_DICTIONARY,
    acoustic_model: str = DEFAULT_ACOUSTIC_MODEL,
    num_jobs: int = 3,
    on_output: Optional[Callable[[str], None]] = None,
    executable: str = "mfa",
) -> CommandResult:
    command = mfa_command("validate", _installed_version(executable))
    return run_streaming(
        [executable, command, str(corpus_dir), dictionary, acoustic_model,
         "--num_jobs", str(num_jobs), "--clean"],
        on_output=on_output,
    )


@dataclass
class AlignmentResult:
    result: CommandResult
    output_dir: Path
    textgrids: list[Path] = field(default_factory=list)
    analysis: Optional[dict] = None  # summarize_alignment_analysis(), when MFA wrote the file

    @property
    def ok(self) -> bool:
        return self.result.ok and bool(self.textgrids)


# --------------------------------------------------------------------------- #
# alignment_analysis.csv — MFA's per-utterance quality metrics
# --------------------------------------------------------------------------- #
# Lower-is-worse and higher-is-worse columns, by MFA's names.
_LOW_IS_BAD = ("speech_log_likelihood", "snr")
# 3.4 documents the last one in the plural; its database field is singular.
_HIGH_IS_BAD = ("phone_duration_deviation", "intensity_deviation",
                "max_running_short_intervals", "max_running_short_interval")


def read_alignment_analysis(output_dir: str | os.PathLike) -> Optional[pd.DataFrame]:
    """MFA's ``alignment_analysis.csv`` from an alignment output folder, or ``None``.

    One row per utterance (``file``, ``begin``, ``end``, ``speaker``, …) with
    whichever quality columns the installed MFA writes: log-likelihoods and
    ``phone_duration_deviation`` on every 3.x release, plus ``snr``,
    ``intensity_deviation`` and ``max_running_short_intervals`` from 3.4.
    """
    path = Path(output_dir).expanduser() / ALIGNMENT_ANALYSIS_FILE
    if not path.is_file():
        return None
    try:
        return pd.read_csv(path)
    except (OSError, ValueError, pd.errors.ParserError):
        return None


def summarize_alignment_analysis(table: Optional[pd.DataFrame], worst: int = 5) -> Optional[dict]:
    """Medians of each quality metric and the utterances most worth a second look.

    ``metrics`` maps each numeric quality column present to its median and
    5th/95th percentiles; ``review`` lists up to ``worst`` utterances ranked by
    how many metrics put them in the bad 5% tail (ties broken by duration
    deviation).  These are pointers for spot-checking TextGrids in Praat, not
    pass/fail thresholds — MFA documents the metrics as relative diagnostics.
    """
    if table is None or table.empty:
        return None
    present = [c for c in (*_LOW_IS_BAD, *_HIGH_IS_BAD) if c in table.columns]
    numeric = {c: pd.to_numeric(table[c], errors="coerce") for c in present}
    numeric = {c: v for c, v in numeric.items() if v.notna().any()}
    summary: dict = {"n_utterances": int(len(table)), "metrics": {}, "review": []}
    hits = pd.Series(0, index=table.index)
    for col, values in numeric.items():
        lo, mid, hi = (float(q) for q in values.quantile([0.05, 0.5, 0.95]))
        summary["metrics"][col] = {"median": mid, "p05": lo, "p95": hi}
        # Strictly beyond the tail, so a constant column singles nothing out.
        hits = hits + ((values < lo) if col in _LOW_IS_BAD else (values > hi)).astype(int)
    if numeric and hits.max() > 0:
        tiebreak = numeric.get("phone_duration_deviation", hits).fillna(0)
        order = pd.DataFrame({"hits": hits, "tie": tiebreak}).sort_values(
            ["hits", "tie"], ascending=False).index
        keep = [c for c in ("file", "speaker", "begin", "end") if c in table.columns]
        for idx in order[:worst]:
            if hits.loc[idx] == 0:
                break
            row = {c: (table.at[idx, c].item() if hasattr(table.at[idx, c], "item") else table.at[idx, c])
                   for c in keep}
            row["flags"] = int(hits.loc[idx])
            summary["review"].append(row)
    return summary


def describe_alignment_analysis(summary: Optional[dict]) -> list[str]:
    """Human-readable lines for the job log."""
    if not summary:
        return []
    lines = [f"Alignment quality ({ALIGNMENT_ANALYSIS_FILE}): {summary['n_utterances']} utterance(s)."]
    for col, stats in summary["metrics"].items():
        lines.append(f"  {col}: median {stats['median']:.3g} "
                     f"(5th-95th percentile {stats['p05']:.3g} to {stats['p95']:.3g})")
    if summary["review"]:
        lines.append("  Worth checking in Praat first:")
        for row in summary["review"]:
            where = str(row.get("file", "?"))
            if "begin" in row and "end" in row:
                where += f" {float(row['begin']):.2f}-{float(row['end']):.2f}s"
            lines.append(f"    {where} ({row['flags']} metric(s) in the worst 5%)")
    return lines


def align_corpus(
    corpus_dir: str | os.PathLike,
    output_dir: str | os.PathLike,
    dictionary: str = DEFAULT_DICTIONARY,
    acoustic_model: str = DEFAULT_ACOUSTIC_MODEL,
    num_jobs: int = 3,
    beam: Optional[int] = None,
    single_speaker: bool = False,
    clean: bool = True,
    extra_args: Optional[list[str]] = None,
    on_output: Optional[Callable[[str], None]] = None,
    executable: str = "mfa",
    timeout: Optional[float] = None,
    hf_model: Optional[str] = None,
) -> AlignmentResult:
    """Run ``mfa align`` and collect the resulting TextGrids.

    Produces long-format TextGrids (word + phone tiers) under ``output_dir``,
    and attaches a summary of MFA's ``alignment_analysis.csv`` when it is
    written.  ``hf_model`` (a Hugging Face model id in MFA 3.4's single-file
    format) runs ``mfa align_hf <corpus> <model_id> <output>`` instead and
    ignores ``dictionary`` / ``acoustic_model``; it needs MFA 3.4 or newer.
    """
    output_dir = Path(output_dir).expanduser()
    output_dir.mkdir(parents=True, exist_ok=True)
    version = _installed_version(executable)
    if hf_model:
        parsed = parse_mfa_version(version)
        if parsed is not None and parsed < (3, 4):
            raise ValueError(f"Hugging Face-format models need MFA 3.4 or newer (found {version}).")
        args = [executable, "align_hf", str(corpus_dir), hf_model, str(output_dir)]
    else:
        args = [executable, mfa_command("align", version), str(corpus_dir), dictionary,
                acoustic_model, str(output_dir)]
    args += ["--num_jobs", str(num_jobs), "--output_format", "long_textgrid"]
    # Explicit either way: MFA 3.3.6 made cleaning the default.
    args.append("--clean" if clean else "--no_clean")
    if single_speaker:
        args.append("--single_speaker")
    if beam is not None:
        args += ["--beam", str(beam)]
    if extra_args:
        args += list(extra_args)

    result = run_streaming(args, on_output=on_output, timeout=timeout)
    textgrids = sorted(p for p in output_dir.rglob("*.TextGrid") if STAGING_DIR_NAME not in p.parts)
    analysis = summarize_alignment_analysis(read_alignment_analysis(output_dir))
    if on_output:
        for line in describe_alignment_analysis(analysis):
            on_output(line)
    return AlignmentResult(result=result, output_dir=output_dir, textgrids=textgrids,
                           analysis=analysis)


def align_inventory(
    inventory: CorpusInventory,
    output_dir: str | os.PathLike,
    staging_dir: Optional[str | os.PathLike] = None,
    dictionary: str = DEFAULT_DICTIONARY,
    acoustic_model: str = DEFAULT_ACOUSTIC_MODEL,
    on_output: Optional[Callable[[str], None]] = None,
    link: bool = True,
    **align_kwargs,
) -> AlignmentResult:
    """End-to-end: stage a discovered corpus then align it.

    Convenience wrapper for the common case where audio and transcripts were
    discovered (possibly across separate folders) and need staging before MFA.
    """
    output_dir = Path(output_dir).expanduser()
    problem = inventory.pairing_problem()
    if problem:
        # Nothing to hand MFA; say why instead of running it on an empty folder.
        raise ValueError("Nothing to align. " + problem)
    if staging_dir is None:
        # Our own scratch folder: rebuild it, so recordings staged under a
        # different speaker by an earlier run are not aligned a second time.
        staging = output_dir / STAGING_DIR_NAME
        if staging.is_dir():
            shutil.rmtree(staging)  # removes the links / copies, never the originals
    else:
        staging = Path(staging_dir)
    staged = stage_corpus(inventory, staging, link=link)
    staged_items = [i for i in inventory.items if i.audio and (i.transcript or i.textgrid)]
    speakers = sorted({i.speaker for i in staged_items})
    if on_output:
        how = "symlinked" if staged.linked else "copied"
        on_output(f"Staged ({how}) {staged.n_staged} recording(s) into {staged.corpus_dir}")
        on_output(f"Speakers: {len(speakers)} "
                  f"({', '.join(speakers[:6])}{', …' if len(speakers) > 6 else ''})")
        if staged.retiered:
            on_output(f"{staged.retiered} TextGrid transcript(s) were staged with their tier named "
                      "for the speaker (MFA reads speakers from tier names; originals unchanged).")
        if len(speakers) == 1 and staged.n_staged > 1:
            on_output("WARNING: every recording is being aligned as ONE speaker. If these are "
                      "different people, stop and change how speakers are identified in the "
                      "Corpus stage (or --speaker-from) — MFA adapts to each speaker.")
        if staged.skipped:
            on_output(f"Skipped {len(staged.skipped)} unpaired recording(s).")
    res = align_corpus(
        staged.corpus_dir, output_dir, dictionary=dictionary,
        acoustic_model=acoustic_model, on_output=on_output, **align_kwargs,
    )
    removed = _remove_superseded_textgrids(output_dir, staged_items)
    if removed:
        res.textgrids = sorted(p for p in output_dir.rglob("*.TextGrid")
                               if STAGING_DIR_NAME not in p.parts)
        if on_output:
            on_output(f"Removed {removed} TextGrid(s) left by an earlier alignment of the same "
                      "recordings under a different speaker.")
    return res


def _remove_superseded_textgrids(output_dir: Path, items: list) -> int:
    """Drop older TextGrids for recordings this run re-aligned under another speaker folder.

    MFA writes ``<output>/<speaker>/<stem>.TextGrid`` and never clears the
    output folder, so re-aligning after the speakers changed would leave two
    TextGrids per recording and the stale one could be picked up later.  Only
    recordings whose new TextGrid exists are touched.
    """
    removed = 0
    for item in items:
        fresh = output_dir / item.speaker / f"{item.stem}.TextGrid"
        if not fresh.is_file():
            continue
        for other in list(output_dir.rglob(f"{item.stem}.TextGrid")):
            if other == fresh or STAGING_DIR_NAME in other.parts:
                continue
            other.unlink()
            removed += 1
            try:
                other.parent.rmdir()  # only succeeds when that speaker folder is now empty
            except OSError:
                pass
    return removed
