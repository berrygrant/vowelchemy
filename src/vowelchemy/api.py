"""FastAPI backend for the Vowelchemy React app.

This exposes the Vowelchemy *library* (corpus discovery, MFA/new-fave
orchestration, normalization, analysis, metrics, phontrast, visualization) over
a small JSON API that the React front-end drives.  All the real work lives in the
library modules; this file is glue plus a light per-session state store.

Charts are produced by :mod:`vowelchemy.visualization` (Plotly) on the server
and returned as Plotly JSON, so the front-end renders them with plotly.js
without re-implementing any chart logic.

Run with ``vowelchemy app`` (which launches uvicorn) or::

    uvicorn vowelchemy.api:app --reload
"""

from __future__ import annotations

import io
import json
import math
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional, Union

import pandas as pd
from fastapi import FastAPI, File, Header, HTTPException, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from . import (
    alignment,
    analysis,
    extraction,
    metrics,
    normalization,
    phontrast,
    projects,
    ranking,
    sample_data,
    toolenv,
    trajectories,
    visualization as viz,
)
from . import __version__, updates
from .constants import (
    ARPABET_VOWELS,
    DEFAULT_ACOUSTIC_MODEL,
    DEFAULT_DICTIONARY,
    canonical_vowel,
)
from .corpus import (
    SPEAKER_RULES,
    discover_corpus,
    find_vowel_data,
    is_within_root,
    list_directory,
    locate_folder,
    native_dialog_available,
    native_folder_dialog,
    normalize_dropped_name,
    suggest_corpus_layout,
    validate_location,
)
from .glossary import GLOSSARY, REFERENCES, jsd_verdict
from .jobs import JobManager
from .runners import run_streaming
from .schema import ColumnSchema

app = FastAPI(title="Vowelchemy API", version=__version__)
JOBS = JobManager()


@app.on_event("startup")
def _warm_tool_probes() -> None:
    """Probe the external tools once, off the request path.

    Starting MFA/new-fave/R to read a version takes seconds; doing it while the
    first status request waits makes the app feel stuck on exactly the machines
    that have the tools. Warm the cache in the background instead.
    """
    import threading

    threading.Thread(target=_warm_now, daemon=True).start()


def _warm_now() -> None:
    """Fill the version cache by actually running each tool once."""
    for probe in (alignment.mfa_status, extraction.newfave_status, phontrast.phontrast_status):
        try:
            probe(wait=True)
        except Exception:  # a broken tool must never stop the server
            pass
    try:
        updates.cached_update_check(wait=True)  # one anonymous GitHub request, offline-safe
    except Exception:
        pass

# Optional confinement root for the folder browser (local-tool security).
BROWSE_ROOT: Optional[str] = os.environ.get("VOWELCHEMY_BROWSE_ROOT") or None

# The app is a single-user local tool; allow the Vite dev server to call it.
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)


# --------------------------------------------------------------------------- #
# Per-session state
# --------------------------------------------------------------------------- #
@dataclass
class Session:
    audio_dir: str = ""
    transcript_dir: str = ""
    aligned_dir: str = ""
    output_dir: str = ""
    speakers_path: str = ""
    inventory: object = None
    vowel_df: Optional[pd.DataFrame] = None
    schema: Optional[ColumnSchema] = None
    demographics: Optional[pd.DataFrame] = None
    norm_method: str = "lobanov"
    norm_params: dict = field(default_factory=dict)
    remove_outliers: bool = False
    outlier_sd: float = 2.5
    vowel_label_map: Optional[dict] = None
    selected_vowels: list = field(default_factory=list)
    filters: dict = field(default_factory=dict)
    # Last separation-stage settings (vowels, group_by, density, bw, bootstrap …):
    # what the CSV download reproduces and what the recipe records.
    separation: dict = field(default_factory=dict)
    ranking: dict = field(default_factory=dict)  # last speaker-ranking settings, same idea
    tracks_df: Optional[pd.DataFrame] = None
    tracks_schema: Optional[ColumnSchema] = None


_SESSIONS: dict[str, Session] = {}


def session_for(session_id: Optional[str]) -> Session:
    sid = session_id or "default"
    return _SESSIONS.setdefault(sid, Session())


# --------------------------------------------------------------------------- #
# Derived-data helpers (mirror the old Streamlit prepared/filtered views)
# --------------------------------------------------------------------------- #
def prepared(session: Session):
    if session.vowel_df is None or session.schema is None:
        return None, None, None
    out = session.vowel_df
    if session.demographics is not None:
        try:
            out = analysis.join_demographics(out, session.demographics, session.schema)
        except KeyError:
            pass
    out = analysis.add_vowel_labels(out, session.schema, label_map=session.vowel_label_map)
    if session.remove_outliers:
        flagged = analysis.flag_outliers(out, session.schema, n_sd=session.outlier_sd)
        out = flagged[~flagged["is_outlier"]].drop(columns=["is_outlier"])
    result = normalization.normalize(
        out, session.schema, session.norm_method, **(session.norm_params or {})
    )
    return result.data, session.schema, result


def filtered(session: Session):
    """The downloadable dataset: demographic filters + the vowel selection."""
    df, schema, result = explore_base(session)
    if df is None:
        return None, None, None
    if session.selected_vowels:
        df = analysis.select_vowels(df, schema, session.selected_vowels)
    return df, schema, result


def explore_base(session: Session):
    """Demographic-filtered data (all vowels) for the Visualize/Separation stages.

    Vowel selection there is per-stage, so it is *not* baked in here.
    """
    df, schema, result = prepared(session)
    if df is None:
        return None, None, None
    df = analysis.apply_filters(df, session.filters)
    return df, schema, result


def _require_explore(session: Session):
    df, schema, result = explore_base(session)
    if df is None or df.empty:
        raise HTTPException(status_code=400, detail="No vowel data loaded. Load or extract data first.")
    return df, schema, result


NATURAL_ORDER = ["Older", "Middle", "Young", "Old", "Adult", "Child", "Low", "Medium", "High"]


def natural_order(df: pd.DataFrame, col: Optional[str]):
    if not col or col not in df.columns:
        return None
    vals = list(df[col].dropna().astype(str).unique())
    return [k for k in NATURAL_ORDER if k in vals] + [v for v in sorted(vals) if v not in NATURAL_ORDER]


def _as_columns(spec) -> list[str]:
    """A grouping spec (one column, a list of columns, or nothing) as a list."""
    if spec is None:
        return []
    if isinstance(spec, str):
        return [spec] if spec else []
    return [c for c in spec if c]


def _group_column(df: pd.DataFrame, spec) -> tuple[pd.DataFrame, Optional[str], Optional[list]]:
    """Resolve one or several grouping columns to a single column plus level order.

    Several columns become one combined column (``"Sex × Age Group"``, levels
    ``"F · Older"`` …) via :func:`analysis.combined_group`; its level order
    nests the natural order of each factor (Sex within Age Group).
    """
    import itertools

    cols = [c for c in _as_columns(spec) if c in df.columns]
    if not cols:
        return df, None, None
    if len(cols) == 1:
        return df, cols[0], natural_order(df, cols[0])
    orders = [natural_order(df, c) or [] for c in cols]
    out, name = analysis.combined_group(df, cols)
    present = set(out[name].dropna().astype(str))
    order = [analysis.GROUP_SEP.join(combo) for combo in itertools.product(*orders)]
    return out, name, [o for o in order if o in present]


def df_payload(df: pd.DataFrame, limit: int = 500) -> dict:
    preview = df.head(limit)
    return {
        "columns": [str(c) for c in df.columns],
        "records": json.loads(preview.to_json(orient="records", date_format="iso")),
        "n_total": int(len(df)),
        "n_shown": int(len(preview)),
    }


def fig_json(fig) -> dict:
    return json.loads(fig.to_json())


# --------------------------------------------------------------------------- #
# Request models
# --------------------------------------------------------------------------- #
class ScanRequest(BaseModel):
    audio_dir: str
    transcript_dir: Optional[str] = None
    aligned_dir: Optional[str] = None
    speakers_path: Optional[str] = None
    # How speakers are identified: auto | folder | file | prefix | chars (corpus.SPEAKER_RULES)
    speaker_from: str = "auto"
    speaker_chars: int = 0


class ValidateRequest(BaseModel):
    path: str


class AutodetectRequest(BaseModel):
    root_dir: str


class LoadCsvRequest(BaseModel):
    csv_path: str


class AlignRequest(BaseModel):
    acoustic_model: str = DEFAULT_ACOUSTIC_MODEL
    dictionary: str = DEFAULT_DICTIONARY
    num_jobs: int = 3
    output_dir: Optional[str] = None
    download_models: bool = False


class ExtractRequest(BaseModel):
    aligned_dir: Optional[str] = None
    output_dir: Optional[str] = None
    exclude_overlaps: bool = True


class SchemaRequest(BaseModel):
    overrides: dict = {}


class NormalizationRequest(BaseModel):
    method: str
    g_value: Optional[float] = None
    corner_high: Optional[str] = None
    corner_low: Optional[str] = None


class DatasetRequest(BaseModel):
    selected_vowels: list[str] = []
    filters: dict[str, list] = {}
    remove_outliers: bool = False
    outlier_sd: float = 2.5


# Grouping fields take one column or several: several are crossed into one
# combined factor ("Sex × Age Group" with levels "F · Older" …).
GroupSpec = Union[str, list[str]]


class FigureCrossRequest(BaseModel):
    formant: str = "F1_norm"
    x: GroupSpec = "Age Group"
    split: Optional[GroupSpec] = "vowel_label"
    facet: Optional[GroupSpec] = None  # one panel per level, e.g. Sex
    kind: str = "violin"
    vowels: Optional[list[str]] = None
    dark: bool = False


class FigureSpaceRequest(BaseModel):
    color: GroupSpec = "vowel_canon"
    show_tokens: bool = True
    vowels: Optional[list[str]] = None
    mode: str = "scatter"  # scatter | contour | ellipse
    max_points: int = 4000
    dark: bool = False


class FigureRidgeRequest(BaseModel):
    value: str = "F1_norm"
    group: GroupSpec = "Age Group"
    vowels: Optional[list[str]] = None
    dark: bool = False


class SeparationRequest(BaseModel):
    vowels: list[str] = []
    group_by: Optional[GroupSpec] = None
    dims: Optional[list[str]] = None
    engine: str = "builtin"  # "builtin" | "phontrast"
    density: str = "kde"  # phontrast `density`: "kde" | "mvnorm"
    bw: str = "scott.diag"  # built-in: scott.diag | scott; R engine: Hpi | Hscv | Hpi.diag | scott.diag
    min_tokens: int = metrics.MIN_TOKENS  # phontrast: minimum total tokens per pair
    bootstrap: int = 0  # n_boot > 0 → bootstrap CIs for every metric
    conf_level: float = 0.95
    permutations: int = 0  # >0 → Pillai permutation p-value (built-in engine)
    plot_metric: str = "jsd"  # which column the charts show
    bw_scale: float = 1.0  # multiplier on the kernel bandwidth (phontrast 2.5.0 `bw_scale`)
    dark: bool = False


class RankingRequest(BaseModel):
    """phontrast 2.5.0's rank_contrasts(): rank speakers on one two-vowel contrast."""

    vowel_a: str
    vowel_b: str
    group_by: Optional[GroupSpec] = None  # the unit to rank; defaults to the speaker column
    dims: Optional[list[str]] = None
    engine: str = "builtin"  # "builtin" | "phontrast"
    margin: float = ranking.DEFAULT_MARGIN
    ceiling: float = ranking.DEFAULT_CEILING
    bw_check: bool = True
    min_tokens: int = ranking.DEFAULT_MIN_TOKENS
    dark: bool = False


class TracksLoadRequest(BaseModel):
    csv_path: str


class TrajectoryFigureRequest(BaseModel):
    kind: str = "space"  # "space" | "time"
    value: str = "F1_norm"
    group_by: Optional[str] = None
    vowels: Optional[list[str]] = None
    n_steps: int = 10
    dark: bool = False


class RecipeRequest(BaseModel):
    recipe: dict


class ProjectRequest(BaseModel):
    name: str


# --------------------------------------------------------------------------- #
# Status
# --------------------------------------------------------------------------- #
@app.get("/api/status")
def status(x_vowelchemy_session: Optional[str] = Header(default=None)):
    s = session_for(x_vowelchemy_session)
    mfa = alignment.mfa_status()
    nf = extraction.newfave_status()
    pj = phontrast.phontrast_status()
    return {
        "tools": {
            "mfa": {"available": mfa.available, "version": mfa.version, "hint": mfa.install_hint},
            "newfave": {"available": nf.available, "version": nf.version, "hint": nf.install_hint},
            "phontrast": {"available": pj.available, "version": pj.version, "hint": pj.install_hint,
                          "path": pj.rscript_path, "r_version": pj.r_version,
                          "supports_ranking": pj.supports_ranking, "outdated": pj.outdated,
                          "current": phontrast.PHONTRAST_CURRENT_VERSION},
        },
        "data": {
            "loaded": s.vowel_df is not None,
            "n_tokens": int(len(s.vowel_df)) if s.vowel_df is not None else 0,
            "n_speakers": int(len(s.demographics)) if s.demographics is not None else 0,
            "norm_method": s.norm_method,
            "schema": s.schema.as_dict() if s.schema else {},
            "tracks_loaded": s.tracks_df is not None,
            "remove_outliers": s.remove_outliers,
            "separation": s.separation or None,
            "ranking": s.ranking or None,
        },
        "browse_confined": BROWSE_ROOT is not None,
        "native_dialog": native_dialog_available(),
        "tool_env": str(toolenv.selected_prefix()) if toolenv.selected_prefix() else None,
        "app": toolenv.app_info(),
        # A tool look-up is still running (R takes a moment at startup); the UI
        # polls quickly until this clears so the sidebar dots settle on their own.
        "probing": pj.probing,
        "update": updates.cached_update_check().as_dict(),
    }


# --------------------------------------------------------------------------- #
# Corpus
# --------------------------------------------------------------------------- #
@app.post("/api/corpus/validate")
def corpus_validate(req: ValidateRequest):
    st = validate_location(req.path)
    return {"ok": st.ok, "message": st.message}


@app.post("/api/corpus/scan")
def corpus_scan(req: ScanRequest, x_vowelchemy_session: Optional[str] = Header(default=None)):
    s = session_for(x_vowelchemy_session)
    st = validate_location(req.audio_dir)
    if not st.ok:
        raise HTTPException(status_code=400, detail=f"Audio folder problem: {st.message}")
    rule = req.speaker_from if req.speaker_from in SPEAKER_RULES else "auto"
    inv = discover_corpus(req.audio_dir, transcript_dir=req.transcript_dir or None,
                          aligned_dir=req.aligned_dir or None,
                          speaker_from=rule, speaker_chars=max(0, int(req.speaker_chars)))
    s.audio_dir = req.audio_dir
    s.transcript_dir = req.transcript_dir or ""
    s.aligned_dir = req.aligned_dir or ""
    s.inventory = inv
    if req.speakers_path:
        try:
            s.demographics = analysis.load_demographics(req.speakers_path)
            s.speakers_path = req.speakers_path
        except Exception as exc:  # noqa: BLE001
            raise HTTPException(status_code=400, detail=f"Could not read demographics: {exc}")
    items = [
        {
            "stem": i.stem, "speaker": i.speaker,
            "audio": i.audio.name if i.audio else None,
            "transcript": (i.transcript.name if i.transcript else
                           (i.textgrid.name if i.textgrid else None)),
            "aligned": i.aligned,
        }
        for i in inv.items[:500]
    ]
    dirs = [d for d in (s.aligned_dir, s.transcript_dir, s.audio_dir, s.output_dir) if d]
    existing = [str(p) for p in (find_vowel_data(*dirs) if dirs else [])]
    return {
        "summary": inv.summary(),
        "speakers": inv.speakers[:200],
        "pairing_problem": inv.pairing_problem(),
        "speaker_from": inv.speaker_from, "speaker_chars": inv.speaker_chars,
        "fully_aligned": inv.fully_aligned,
        "warnings": inv.warnings,
        "items": items,
        "existing_vowel_csvs": existing,
    }


@app.post("/api/corpus/autodetect")
def corpus_autodetect(req: AutodetectRequest):
    """Given a root directory, fuzzy-detect the audio/transcript/aligned folders."""
    if not is_within_root(req.root_dir, BROWSE_ROOT):
        raise HTTPException(status_code=403, detail="Path is outside the allowed root.")
    st = validate_location(req.root_dir)
    if not st.ok:
        raise HTTPException(status_code=400, detail=f"Root folder problem: {st.message}")
    return suggest_corpus_layout(req.root_dir).to_dict()


@app.get("/api/browse")
def browse(path: Optional[str] = None, exts: Optional[str] = None):
    """List sub-directories (and optional files) for the folder picker."""
    ext_list = [e for e in exts.split(",") if e] if exts else None
    try:
        return list_directory(path, exts=ext_list, root=BROWSE_ROOT)
    except (NotADirectoryError, FileNotFoundError, PermissionError, OSError) as exc:
        raise HTTPException(status_code=400, detail=str(exc))


class LocateFolderRequest(BaseModel):
    name: str  # the dropped item's name (a folder, an alias/shortcut, or a file)
    entries: list[str] = []  # top-level names inside a dropped folder
    kind: str = "directory"  # "directory" | "file"


class NativeDialogRequest(BaseModel):
    start: Optional[str] = None
    mode: str = "dir"  # "dir" | "file"
    title: Optional[str] = None


@app.post("/api/locate-folder")
def locate_dropped_folder(req: LocateFolderRequest):
    """Where does the folder someone dropped on the app live? (Browsers hide the path.)"""
    if not req.name.strip():
        raise HTTPException(status_code=400, detail="Nothing was dropped.")
    kind = "file" if req.kind == "file" else "directory"
    candidates = locate_folder(req.name, req.entries[:500], kind=kind, root=BROWSE_ROOT)
    return {"name": normalize_dropped_name(req.name), "candidates": candidates}


@app.post("/api/native-folder-dialog")
def open_native_dialog(req: NativeDialogRequest):
    """Show this machine's own folder/file chooser and return what was picked."""
    if not native_dialog_available():
        raise HTTPException(status_code=400, detail=(
            "No system folder dialog is available on this machine — drop the folder onto "
            "the field, use Browse…, or type the path."))
    mode = "file" if req.mode == "file" else "dir"
    try:
        path = native_folder_dialog(
            title=req.title or ("Choose a file" if mode == "file" else "Choose a folder"),
            start=req.start, mode=mode,
        )
    except RuntimeError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if path and not is_within_root(path, BROWSE_ROOT):
        raise HTTPException(status_code=403, detail="Path is outside the allowed root.")
    return {"path": path, "cancelled": path is None}


# --------------------------------------------------------------------------- #
# Data loading
# --------------------------------------------------------------------------- #
def _set_vowel_data(s: Session, df: pd.DataFrame, schema: Optional[ColumnSchema] = None):
    s.vowel_df = df
    s.schema = schema or ColumnSchema.detect(df)
    s.selected_vowels = []
    s.filters = {}


@app.post("/api/demo")
def load_demo(x_vowelchemy_session: Optional[str] = Header(default=None)):
    s = session_for(x_vowelchemy_session)
    tokens, speakers = sample_data.make_demo_dataset()
    _set_vowel_data(s, tokens)
    s.demographics = speakers
    return {"n_tokens": int(len(tokens)), "n_speakers": int(len(speakers)),
            "schema": s.schema.as_dict()}


@app.post("/api/voweldata/load")
def load_voweldata(req: LoadCsvRequest, x_vowelchemy_session: Optional[str] = Header(default=None)):
    s = session_for(x_vowelchemy_session)
    try:
        res = extraction.load_existing_vowel_data(req.csv_path)
    except (OSError, pd.errors.ParserError) as exc:
        raise HTTPException(status_code=400, detail=f"Could not read vowel CSV: {exc}")
    _set_vowel_data(s, res.data, res.schema)
    return {"n_tokens": int(len(res.data)), "schema": s.schema.as_dict(), "notes": res.notes}


@app.post("/api/voweldata/upload")
async def upload_voweldata(file: UploadFile = File(...),
                           x_vowelchemy_session: Optional[str] = Header(default=None)):
    s = session_for(x_vowelchemy_session)
    raw = await file.read()
    df = pd.read_csv(io.BytesIO(raw), sep=None, engine="python")  # sniff , vs tab
    _set_vowel_data(s, df)
    return {"n_tokens": int(len(df)), "schema": s.schema.as_dict()}


@app.post("/api/demographics/upload")
async def upload_demographics(file: UploadFile = File(...),
                              x_vowelchemy_session: Optional[str] = Header(default=None)):
    s = session_for(x_vowelchemy_session)
    raw = await file.read()
    s.demographics = pd.read_csv(io.BytesIO(raw), sep=None, engine="python")
    return {"n_speakers": int(len(s.demographics)),
            "columns": [str(c) for c in s.demographics.columns]}


# --------------------------------------------------------------------------- #
# Alignment / extraction (run on a worker thread; poll /api/jobs/{id})
# --------------------------------------------------------------------------- #
@app.post("/api/align")
def align(req: AlignRequest, x_vowelchemy_session: Optional[str] = Header(default=None)):
    s = session_for(x_vowelchemy_session)
    if s.inventory is None:
        raise HTTPException(status_code=400, detail="Scan a corpus first.")
    if not alignment.mfa_status().available:
        raise HTTPException(status_code=400, detail="MFA not detected. " + alignment.MFA_INSTALL_HINT)
    problem = s.inventory.pairing_problem()
    if problem:
        raise HTTPException(status_code=400, detail="Nothing to align. " + problem)
    out_dir = req.output_dir or str(Path(s.inventory.audio_dir).parent / "vowelchemy_aligned")

    n_speakers = len({i.speaker for i in s.inventory.items if i.is_pairable})

    def target(emit):
        if req.download_models:
            alignment.download_models(req.acoustic_model, req.dictionary, on_output=emit)
        res = alignment.align_inventory(
            s.inventory, out_dir, dictionary=req.dictionary, acoustic_model=req.acoustic_model,
            num_jobs=req.num_jobs, on_output=emit,
        )
        if res.ok:
            s.aligned_dir = str(res.output_dir)
            s.output_dir = out_dir
            s.inventory = discover_corpus(s.inventory.audio_dir,
                                          transcript_dir=s.transcript_dir or None,
                                          aligned_dir=str(res.output_dir),
                                          speaker_from=s.inventory.speaker_from,
                                          speaker_chars=s.inventory.speaker_chars)
        return {"ok": res.ok, "n_textgrids": len(res.textgrids), "aligned_dir": str(res.output_dir),
                "n_speakers": n_speakers, "analysis": res.analysis}

    return {"job_id": JOBS.start("align", target).id}


@app.post("/api/extract")
def extract(req: ExtractRequest, x_vowelchemy_session: Optional[str] = Header(default=None)):
    s = session_for(x_vowelchemy_session)
    if s.inventory is None:
        raise HTTPException(status_code=400, detail="Scan a corpus first.")
    if not extraction.newfave_status().available:
        raise HTTPException(status_code=400, detail="new-fave not detected. " + extraction.NEWFAVE_INSTALL_HINT)
    aligned_dir = req.aligned_dir or s.aligned_dir or s.output_dir
    out_dir = req.output_dir or str(Path(s.inventory.audio_dir).parent / "vowelchemy_vowels")

    def target(emit):
        res = extraction.extract_vowels(
            s.inventory.audio_dir, aligned_dir, out_dir,
            speakers_file=s.speakers_path or None, exclude_overlaps=req.exclude_overlaps,
            on_output=emit,
        )
        if res.ok:
            _set_vowel_data(s, res.data, res.schema)
        return {"ok": res.ok,
                "n_tokens": int(len(res.data)) if res.data is not None else 0,
                "csv_path": str(res.csv_path) if res.csv_path else None, "notes": res.notes}

    return {"job_id": JOBS.start("extract", target).id}


# --------------------------------------------------------------------------- #
# Tool environments (borrow MFA / new-fave from conda without activating it)
# --------------------------------------------------------------------------- #
class ToolEnvRequest(BaseModel):
    path: Optional[str] = None  # None clears the selection


class ToolInstallRequest(BaseModel):
    tool: str = "newfave"  # "newfave" (pip) | "phontrast" (CRAN, into the R found)
    prefix: Optional[str] = None  # install into this environment instead of ours


class RscriptRequest(BaseModel):
    path: Optional[str] = None  # Rscript, or the folder R lives in; None clears


# Discovery shells out to conda, so cache it: every tools response carries the
# environment list (a response that omitted it used to blank the list in the UI).
_ENV_CACHE: dict = {"at": 0.0, "envs": []}
_ENV_CACHE_TTL = 120.0


def _environments(force: bool = False) -> list[dict]:
    import time

    if force or not _ENV_CACHE["envs"] or (time.time() - _ENV_CACHE["at"]) > _ENV_CACHE_TTL:
        _ENV_CACHE["envs"] = [e.as_dict() for e in toolenv.discover_environments()]
        _ENV_CACHE["at"] = time.time()
    envs = list(_ENV_CACHE["envs"])
    # A hand-picked environment may sit outside the scanned locations; keep it
    # listed so it can still show as "in use".
    selected = toolenv.selected_prefix()
    if selected and not any(e["path"] == str(selected) for e in envs):
        tools = toolenv.tools_in(selected)
        if tools:
            envs.insert(0, toolenv.ToolEnvironment(path=str(selected), name=selected.name,
                                                   tools=tools, source="chosen").as_dict())
    return envs


def _tools_payload(force_scan: bool = False) -> dict:
    mfa = alignment.mfa_status()
    nf = extraction.newfave_status()
    # A scan waits for the R look-up: the panel is open and a spinner is showing.
    pj = phontrast.phontrast_status(wait=force_scan)
    selected = toolenv.selected_prefix()
    install: dict[str, dict] = {}
    r_cmd, r_reason = phontrast.install_plan(pj.rscript_path)
    install["phontrast"] = {
        "possible": r_cmd is not None and (not pj.available or pj.outdated), "reason": r_reason,
        "target": "r", "path": pj.rscript_path, "r_version": pj.r_version,
    }
    for tool in ("mfa", "newfave"):
        cmd, reason = toolenv.pip_install_plan(tool)
        entry = {"possible": cmd is not None, "reason": reason, "target": "app"}
        if cmd is None and selected is not None:
            # The app can't install it into itself (packaged build, or too old a
            # Python) — but it can equip the environment the user picked.
            env_cmd, env_reason = toolenv.pip_install_plan(tool, prefix=selected)
            if env_cmd is not None:
                entry = {"possible": True, "reason": "", "target": "env",
                         "prefix": str(selected), "env_name": selected.name}
            elif env_reason:
                entry["reason"] = f"{reason} ({env_reason})" if reason else env_reason
        install[tool] = entry
    return {
        "tools": {
            "mfa": {"available": mfa.available, "version": mfa.version,
                    "path": mfa.path, "hint": mfa.install_hint},
            "newfave": {"available": nf.available, "version": nf.version,
                        "path": nf.path, "hint": nf.install_hint},
            "phontrast": {"available": pj.available, "version": pj.version,
                          "path": pj.rscript_path, "hint": pj.install_hint,
                          "r_version": pj.r_version, "library": pj.library,
                          "probing": pj.probing, "supports_ranking": pj.supports_ranking,
                          "outdated": pj.outdated,
                          "current": phontrast.PHONTRAST_CURRENT_VERSION},
        },
        "selected": str(selected) if selected else None,
        "selected_locked": bool(os.environ.get("VOWELCHEMY_TOOL_ENV")),
        "r": {
            "selected": pj.selected,
            "selected_locked": bool(os.environ.get(phontrast.R_ENV_VAR)),
            "candidates": [
                {**c, "supported": phontrast._supported(c), "in_use": c.get("path") == pj.rscript_path}
                for c in pj.candidates
            ],
        },
        "install": install,
        "environments": _environments(force=force_scan),
        "app": toolenv.app_info(),
    }


@app.get("/api/tools")
def tools_overview():
    return _tools_payload()


@app.get("/api/tools/environments")
def tool_environments(refresh: bool = False):
    """Scan for conda/mamba environments that already contain the tools, and for R."""
    if refresh:
        toolenv.invalidate_caches("phontrast::")  # R may have been installed since
    return _tools_payload(force_scan=refresh)


@app.post("/api/tools/rscript")
def set_rscript(req: RscriptRequest):
    """Point Vowelchemy at an R installation (Rscript, or the folder R lives in)."""
    try:
        phontrast.set_selected_rscript(req.path)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return _tools_payload(force_scan=True)


@app.post("/api/tools/environment")
def set_tool_environment(req: ToolEnvRequest):
    import threading

    try:
        toolenv.set_selected_prefix(req.path)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    # Switching environments clears the version cache; refill it off the request
    # path so the click feels instant and versions appear on the next poll.
    threading.Thread(target=_warm_now, daemon=True).start()
    return _tools_payload()


def _install_phontrast() -> dict:
    """Install phontrast from CRAN into the R that was found (as a background job)."""
    status = phontrast.phontrast_status(wait=True)
    cmd, reason = phontrast.install_plan(status.rscript_path)
    if cmd is None:
        raise HTTPException(status_code=400, detail=reason)

    def target(emit):
        emit(f"Installing phontrast from CRAN with R {status.r_version} ({status.rscript_path})…")
        res = run_streaming(cmd, on_output=emit)
        toolenv.invalidate_caches("phontrast::")  # re-probe the R we just equipped
        return {"ok": res.ok, "tool": "phontrast", **_tools_payload(force_scan=True)}

    return {"job_id": JOBS.start("install", target).id}


@app.post("/api/tools/install")
def install_tool(req: ToolInstallRequest):
    """Install new-fave (pip) here or into a chosen environment, or phontrast (CRAN) into R."""
    if req.tool == "phontrast":
        return _install_phontrast()
    prefix = req.prefix or (str(toolenv.selected_prefix() or "") or None
                            if toolenv.pip_install_plan(req.tool)[0] is None else None)
    cmd, reason = toolenv.pip_install_plan(req.tool, prefix=prefix)
    if cmd is None:
        raise HTTPException(status_code=400, detail=reason)

    def target(emit):
        emit(f"Installing into {prefix or 'this app'}…")
        res = run_streaming(cmd, on_output=emit)
        toolenv.invalidate_caches()  # the tool we just installed must be re-probed
        return {"ok": res.ok, "tool": req.tool, **_tools_payload(force_scan=True)}

    return {"job_id": JOBS.start("install", target).id}


@app.get("/api/jobs/{job_id}")
def job_status(job_id: str):
    snap = JOBS.snapshot(job_id)
    if snap is None:
        raise HTTPException(status_code=404, detail="Unknown job id.")
    return snap


# --------------------------------------------------------------------------- #
# Dataset build
# --------------------------------------------------------------------------- #
@app.get("/api/normalization/methods")
def norm_methods():
    return [{"key": m.key, "label": m.label, "description": m.description, "units": m.units}
            for m in normalization.available_methods()]


@app.post("/api/normalization")
def set_normalization(req: NormalizationRequest, x_vowelchemy_session: Optional[str] = Header(default=None)):
    s = session_for(x_vowelchemy_session)
    if req.method not in {m.key for m in normalization.available_methods()}:
        raise HTTPException(status_code=400, detail=f"Unknown method '{req.method}'.")
    s.norm_method = req.method
    params: dict = {}
    if req.g_value is not None:
        params["g_value"] = req.g_value
    if req.corner_high:
        params["corner_high"] = req.corner_high
    if req.corner_low:
        params["corner_low"] = req.corner_low
    s.norm_params = params
    _, _, result = prepared(s)
    return {"method": req.method, "params": params,
            "units": result.units if result else "",
            "notes": result.notes if result else []}


@app.get("/api/schema")
def get_schema(x_vowelchemy_session: Optional[str] = Header(default=None)):
    s = session_for(x_vowelchemy_session)
    if s.vowel_df is None:
        raise HTTPException(status_code=400, detail="No data loaded.")
    return {"schema": s.schema.as_dict(),
            "columns": [str(c) for c in s.vowel_df.columns],
            "missing_required": s.schema.missing_required()}


@app.post("/api/schema")
def set_schema(req: SchemaRequest, x_vowelchemy_session: Optional[str] = Header(default=None)):
    s = session_for(x_vowelchemy_session)
    if s.vowel_df is None:
        raise HTTPException(status_code=400, detail="No data loaded.")
    s.schema = ColumnSchema.detect(s.vowel_df, req.overrides)
    return {"schema": s.schema.as_dict(), "missing_required": s.schema.missing_required()}


@app.get("/api/vowels")
def list_vowels(x_vowelchemy_session: Optional[str] = Header(default=None)):
    s = session_for(x_vowelchemy_session)
    df, schema, _ = prepared(s)
    if df is None:
        raise HTTPException(status_code=400, detail="No data loaded.")
    vt = analysis.list_vowels(df, schema)
    out = []
    for r in vt.itertuples():
        lexset, keyword = ARPABET_VOWELS.get(r.vowel, ("", ""))
        out.append({"vowel": r.vowel, "label": r.label, "keyword": keyword or r.vowel,
                    "lexset": lexset, "n": int(r.n)})
    return out


@app.get("/api/grouping-columns")
def grouping_columns(x_vowelchemy_session: Optional[str] = Header(default=None)):
    s = session_for(x_vowelchemy_session)
    df, schema, _ = prepared(s)
    if df is None:
        raise HTTPException(status_code=400, detail="No data loaded.")
    cols = analysis.candidate_grouping_columns(df, schema)
    values = {c: sorted(df[c].dropna().astype(str).unique().tolist())[:50] for c in cols}
    # Phonetic-context columns (detected via the schema) so the UI can rank
    # sociodemographic factors above pre/fol segment when picking defaults.
    context = [c for c in (schema.preseg, schema.folseg, schema.stress, schema.word) if c]
    return {"columns": cols, "values": values, "context_columns": context,
            "norm_formants": [c for c in ("F1_norm", "F2_norm", "F3_norm") if c in df.columns]}


@app.post("/api/dataset")
def build_dataset(req: DatasetRequest, x_vowelchemy_session: Optional[str] = Header(default=None)):
    s = session_for(x_vowelchemy_session)
    s.selected_vowels = req.selected_vowels
    s.filters = req.filters
    s.remove_outliers = req.remove_outliers
    s.outlier_sd = req.outlier_sd
    df, _, result = filtered(s)
    if df is None:
        raise HTTPException(status_code=400, detail="No data loaded.")
    payload = df_payload(df)
    payload["norm_notes"] = result.notes if result else []
    return payload


@app.get("/api/dataset/csv")
def dataset_csv(x_vowelchemy_session: Optional[str] = Header(default=None)):
    s = session_for(x_vowelchemy_session)
    df, _, _ = filtered(s)
    if df is None:
        raise HTTPException(status_code=400, detail="No data loaded.")
    return Response(
        content=df.to_csv(index=False),
        media_type="text/csv",
        headers={"Content-Disposition": "attachment; filename=vowelchemy_dataset.csv"},
    )


# --------------------------------------------------------------------------- #
# Figures (Plotly JSON)
# --------------------------------------------------------------------------- #
def _apply_vowels(df, schema, vowels):
    if vowels:
        return analysis.select_vowels(df, schema, vowels)
    return df


@app.post("/api/figure/vowel-space")
def figure_vowel_space(req: FigureSpaceRequest, x_vowelchemy_session: Optional[str] = Header(default=None)):
    df, schema, _ = _require_explore(session_for(x_vowelchemy_session))
    df = _apply_vowels(df, schema, req.vowels)
    x = "F2_norm" if "F2_norm" in df.columns else schema.f2
    y = "F1_norm" if "F1_norm" in df.columns else schema.f1
    df, color, order = _group_column(df, req.color)
    if color is None:
        raise HTTPException(status_code=400, detail="Pick at least one column to colour by.")
    combined = len(_as_columns(req.color)) > 1
    fig = viz.vowel_space(df, x=x, y=y, color=color, show_tokens=req.show_tokens,
                          category_order=order if combined else None,
                          mode=req.mode, max_points=req.max_points, dark=req.dark)
    return fig_json(fig)


@app.post("/api/figure/cross")
def figure_cross(req: FigureCrossRequest, x_vowelchemy_session: Optional[str] = Header(default=None)):
    df, schema, _ = _require_explore(session_for(x_vowelchemy_session))
    df = _apply_vowels(df, schema, req.vowels)
    df, x, x_order = _group_column(df, req.x)
    if x is None:
        raise HTTPException(status_code=400, detail="Pick at least one column for the x axis.")
    df, split, split_order = _group_column(df, req.split)
    df, facet, facet_order = _group_column(df, req.facet)
    fig = viz.formant_cross(df, formant=req.formant, x=x, color=split, kind=req.kind,
                            facet=facet, dark=req.dark, x_order=x_order,
                            color_order=split_order if len(_as_columns(req.split)) > 1 else None,
                            facet_order=facet_order)
    return fig_json(fig)


@app.post("/api/figure/ridgeline")
def figure_ridgeline(req: FigureRidgeRequest, x_vowelchemy_session: Optional[str] = Header(default=None)):
    df, schema, _ = _require_explore(session_for(x_vowelchemy_session))
    df = _apply_vowels(df, schema, req.vowels)
    df, group, order = _group_column(df, req.group)
    if group is None:
        raise HTTPException(status_code=400, detail="Pick at least one column to group by.")
    fig = viz.ridgeline(df, value=req.value, group=group, dark=req.dark, group_order=order)
    return fig_json(fig)


# --------------------------------------------------------------------------- #
# Separation
# --------------------------------------------------------------------------- #
# Columns shown in the app's results table (the CSV download has everything).
_SEPARATION_SHOW = [
    "group_value", "vowel_a_label", "vowel_b_label", "n_a", "n_b",
    "jsd", "jsd_ci_lower", "jsd_ci_upper", "js_distance",
    "pillai", "pillai_eq", "pillai_eq_fallback_rate", "pillai_p_value", "pillai_perm_p",
    "pillai_null_p95", "bhatt_affinity", "percent_overlap", "mahalanobis_dist",
    "total_variation", "bhatt_kde_affinity", "hellinger", "euclidean_dist", "verdict",
]


def _separation_settings(req: SeparationRequest) -> dict:
    """Validated separation settings — stored on the session and in the recipe."""
    return {
        "vowels": list(req.vowels),
        "group_by": _as_columns(req.group_by) or None,  # several columns are crossed
        "dims": list(req.dims) if req.dims else None,
        "engine": req.engine if req.engine in ("builtin", "phontrast") else "builtin",
        "density": req.density if req.density in metrics.DENSITIES else "kde",
        # The R engine accepts phontrast's selectors; the built-in one its own.
        "bw": req.bw if req.bw in (*metrics.BANDWIDTHS, *phontrast.R_BANDWIDTHS) else "scott.diag",
        "min_tokens": max(4, int(req.min_tokens)),
        "bootstrap": max(0, int(req.bootstrap)),
        "conf_level": min(0.999, max(0.5, float(req.conf_level))),
        "permutations": max(0, int(req.permutations)),
        "plot_metric": req.plot_metric if req.plot_metric in metrics.ALL_METRIC_COLUMNS else "jsd",
        "bw_scale": min(10.0, max(0.1, float(req.bw_scale))) if math.isfinite(req.bw_scale) else 1.0,
    }


def _run_separation(df: pd.DataFrame, schema: ColumnSchema, cfg: dict) -> tuple[pd.DataFrame, pd.DataFrame, Optional[str], Optional[list]]:
    """Built-in engine for the stored settings, with the verdict column added.

    Returns ``(table, frame, group_column, level_order)`` — the frame carries
    the combined grouping column when several were crossed.
    """
    bw = cfg.get("bw", "scott.diag")
    df, group_col, order = _group_column(df, cfg.get("group_by"))
    sep = metrics.pairwise_separation(
        df, schema, vowels=cfg.get("vowels") or None, group_by=group_col,
        dimensions=cfg.get("dims"), density=cfg.get("density", "kde"),
        bw=bw if bw in metrics.BANDWIDTHS else "scott.diag",
        min_tokens=int(cfg.get("min_tokens", metrics.MIN_TOKENS)),
        bootstrap=int(cfg.get("bootstrap", 0)), conf_level=float(cfg.get("conf_level", 0.95)),
        permutations=int(cfg.get("permutations", 0)),
        bw_scale=float(cfg.get("bw_scale", 1.0)),
    )
    if not sep.empty:
        sep = sep.copy()
        sep["verdict"] = sep["jsd"].map(jsd_verdict)
    return sep, df, group_col, order


@app.post("/api/separation")
def separation(req: SeparationRequest, x_vowelchemy_session: Optional[str] = Header(default=None)):
    s = session_for(x_vowelchemy_session)
    df, schema, _ = _require_explore(s)
    cfg = _separation_settings(req)
    s.separation = cfg
    plot_metric = cfg["plot_metric"]
    sep, df, group_col, order = _run_separation(df, schema, cfg)
    out: dict = {"builtin": None, "figure_bar": None, "figure_matrix": None,
                 "phontrast": None, "plot_metric": plot_metric, "settings": cfg}
    if not sep.empty:
        show = [c for c in _SEPARATION_SHOW if c in sep.columns and sep[c].notna().any()]
        out["builtin"] = df_payload(sep[show], limit=1000)
        out["figure_bar"] = fig_json(viz.separation_bar(sep, metric=plot_metric,
                                                        group_order=order, dark=req.dark))
        if group_col and sep["group_value"].notna().any():
            lvl = (order or sorted(sep["group_value"].dropna().astype(str).unique()))[0]
            out["figure_matrix"] = fig_json(viz.separation_matrix(
                sep, metric=plot_metric, group_value=lvl, dark=req.dark))
        out["full_csv"] = sep.to_csv(index=False)

    if cfg["engine"] == "phontrast":
        pj = phontrast.phontrast_status(wait=True)
        if not pj.available:
            out["phontrast"] = {"error": "phontrast/R not available. " + pj.install_hint}
        else:
            feats = cfg["dims"] or [c for c in ("F1_norm", "F2_norm") if c in df.columns]
            subset = analysis.select_vowels(df, schema, cfg["vowels"]) if cfg["vowels"] else df
            log: list[str] = []
            res = phontrast.run_phontrast(
                subset, features=feats, category_col="vowel_canon", group_col=group_col,
                bw=cfg["bw"] if cfg["bw"] in phontrast.R_BANDWIDTHS else "Hpi",
                density=cfg["density"], min_tokens=cfg["min_tokens"], n_boot=cfg["bootstrap"],
                conf_level=cfg["conf_level"], on_output=log.append, bw_scale=cfg["bw_scale"],
            )
            out["phontrast"] = {
                "ok": res.ok, "log": "\n".join(log), "notes": res.notes,
                "table": df_payload(res.data, limit=1000) if res.data is not None else None,
            }
    return out


@app.get("/api/separation/csv")
def separation_csv(x_vowelchemy_session: Optional[str] = Header(default=None)):
    """The full metrics table under the session's last separation settings."""
    s = session_for(x_vowelchemy_session)
    df, schema, _ = _require_explore(s)
    cfg = s.separation or {"vowels": s.selected_vowels}
    sep, _, _, _ = _run_separation(df, schema, cfg)
    return Response(content=sep.to_csv(index=False), media_type="text/csv",
                    headers={"Content-Disposition": "attachment; filename=vowelchemy_separation.csv"})


# --------------------------------------------------------------------------- #
# Ranking speakers on one contrast (phontrast 2.5.0 rank_contrasts)
# --------------------------------------------------------------------------- #
_RANKING_SHOW = [
    "group", "n_tokens", "n_min", "sqrt_jsd", "pillai", "shared_mass", "at_ceiling",
    "pr_jsd", "pr_pillai", "rank_diff", "flag", "rank_basis", "bw_shift", "set_aside",
]


def _ranking_settings(req: RankingRequest, default_group: Optional[str]) -> dict:
    return {
        "vowel_a": req.vowel_a, "vowel_b": req.vowel_b,
        "group_by": _as_columns(req.group_by) or ([default_group] if default_group else None),
        "dims": list(req.dims) if req.dims else None,
        "engine": req.engine if req.engine in ("builtin", "phontrast") else "builtin",
        "margin": min(1.0, max(0.01, float(req.margin))),
        "ceiling": min(1.0, max(0.5, float(req.ceiling))),
        "bw_check": bool(req.bw_check),
        "min_tokens": max(2, int(req.min_tokens)),
    }


def _run_ranking(df: pd.DataFrame, schema: ColumnSchema, cfg: dict) -> "ranking.RankingResult":
    df, group_col, _ = _group_column(df, cfg.get("group_by"))
    if not group_col:
        raise HTTPException(status_code=400, detail="Choose the column that names the speakers to rank.")
    try:
        return ranking.rank_contrasts(
            df, schema, cfg["vowel_a"], cfg["vowel_b"], group_col, dimensions=cfg.get("dims"),
            margin=cfg["margin"], ceiling=cfg["ceiling"], bw_check=cfg["bw_check"],
            min_tokens=cfg["min_tokens"], eval_seed=0,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


def _json_safe(value):
    """Protocol dicts hold ``inf`` floors; JSON has no infinity."""
    if isinstance(value, dict):
        return {k: _json_safe(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_safe(v) for v in value]
    if isinstance(value, float) and not math.isfinite(value):
        return None
    return value


@app.post("/api/ranking")
def ranking_endpoint(req: RankingRequest, x_vowelchemy_session: Optional[str] = Header(default=None)):
    """Rank speakers on one contrast by √JSD and check the ranking against Pillai."""
    s = session_for(x_vowelchemy_session)
    df, schema, _ = _require_explore(s)
    cfg = _ranking_settings(req, schema.speaker if schema.speaker in df.columns else None)
    res = _run_ranking(df, schema, cfg)
    s.ranking = cfg
    table = res.table
    show = [c for c in _RANKING_SHOW if c in table.columns]
    out: dict = {
        "table": df_payload(table[show], limit=1000),
        "summary": res.summary(), "warnings": res.warnings,
        "protocol": _json_safe(res.protocol), "settings": cfg,
        "full_csv": table.to_csv(index=False),
        "figure": fig_json(viz.rank_agreement(table, margin=cfg["margin"], dark=req.dark)),
        "phontrast": None,
    }
    if cfg["engine"] == "phontrast":
        pj = phontrast.phontrast_status(wait=True)
        if not pj.available:
            out["phontrast"] = {"error": "phontrast/R not available. " + pj.install_hint}
        else:
            frame, group_col, _ = _group_column(df, cfg["group_by"])
            feats = res.protocol["features"]
            canon = analysis.canonical_vowel_series(frame, schema)
            pair = [res.protocol["vowel_a"], res.protocol["vowel_b"]]
            subset = frame.loc[canon.isin(pair)].assign(vowel_canon=canon)
            log: list[str] = []
            r = phontrast.run_rank_contrasts(
                subset, features=feats, group_col=group_col, margin=cfg["margin"],
                ceiling=cfg["ceiling"], bw_check=cfg["bw_check"], min_tokens=cfg["min_tokens"],
                eval_seed=0, on_output=log.append,
            )
            payload = {"ok": r.ok, "log": "\n".join(log), "notes": r.notes, "meta": r.meta,
                       "table": None, "figure": None}
            if r.data is not None and not r.data.empty:
                payload["table"] = df_payload(r.data[[c for c in _RANKING_SHOW if c in r.data.columns]],
                                              limit=1000)
                payload["figure"] = fig_json(viz.rank_agreement(r.data, margin=cfg["margin"],
                                                                dark=req.dark))
            out["phontrast"] = payload
    return out


@app.get("/api/ranking/csv")
def ranking_csv(x_vowelchemy_session: Optional[str] = Header(default=None)):
    """The full ranking table (built-in engine) under the session's last ranking settings."""
    s = session_for(x_vowelchemy_session)
    df, schema, _ = _require_explore(s)
    if not s.ranking:
        raise HTTPException(status_code=400, detail="Run a ranking first.")
    res = _run_ranking(df, schema, s.ranking)
    return Response(content=res.table.to_csv(index=False), media_type="text/csv",
                    headers={"Content-Disposition": "attachment; filename=vowelchemy_ranking.csv"})


# --------------------------------------------------------------------------- #
# Reproducible analysis recipe (R1)
# --------------------------------------------------------------------------- #
def build_recipe(s: Session) -> dict:
    return {
        "version": 3,  # 2: separation settings; 3: speaker-ranking settings (older recipes still load)
        "corpus": {"audio_dir": s.audio_dir, "transcript_dir": s.transcript_dir,
                   "aligned_dir": s.aligned_dir, "speakers_path": s.speakers_path,
                   "speaker_from": s.inventory.speaker_from if s.inventory else "auto",
                   "speaker_chars": s.inventory.speaker_chars if s.inventory else 0},
        "normalization": {"method": s.norm_method, "params": s.norm_params},
        "outliers": {"remove": s.remove_outliers, "sd": s.outlier_sd},
        "selected_vowels": s.selected_vowels,
        "filters": s.filters,
        "vowel_label_map": s.vowel_label_map,
        "separation": s.separation or None,
        "ranking": s.ranking or None,
    }


def apply_recipe(s: Session, r: dict) -> None:
    c = r.get("corpus", {})
    s.audio_dir = c.get("audio_dir", s.audio_dir) or ""
    s.transcript_dir = c.get("transcript_dir", s.transcript_dir) or ""
    s.aligned_dir = c.get("aligned_dir", s.aligned_dir) or ""
    s.speakers_path = c.get("speakers_path", s.speakers_path) or ""
    n = r.get("normalization", {})
    if n.get("method"):
        s.norm_method = n["method"]
    s.norm_params = n.get("params") or {}
    o = r.get("outliers", {})
    s.remove_outliers = bool(o.get("remove", s.remove_outliers))
    s.outlier_sd = float(o.get("sd", s.outlier_sd))
    s.selected_vowels = r.get("selected_vowels", s.selected_vowels)
    s.filters = r.get("filters", s.filters)
    s.vowel_label_map = r.get("vowel_label_map", s.vowel_label_map)
    sep = r.get("separation")
    if isinstance(sep, dict):
        s.separation = _separation_settings(SeparationRequest(**{
            k: v for k, v in sep.items() if k in SeparationRequest.model_fields and v is not None
        }))
    rank = r.get("ranking")
    if isinstance(rank, dict) and rank.get("vowel_a") and rank.get("vowel_b"):
        s.ranking = _ranking_settings(RankingRequest(**{
            k: v for k, v in rank.items() if k in RankingRequest.model_fields and v is not None
        }), None)


@app.get("/api/recipe")
def get_recipe(x_vowelchemy_session: Optional[str] = Header(default=None)):
    return build_recipe(session_for(x_vowelchemy_session))


@app.post("/api/recipe")
def post_recipe(req: RecipeRequest, x_vowelchemy_session: Optional[str] = Header(default=None)):
    s = session_for(x_vowelchemy_session)
    apply_recipe(s, req.recipe or {})
    return {"applied": True, "recipe": build_recipe(s)}


# --------------------------------------------------------------------------- #
# Custom vowel-label map (R6) and glossary (U2)
# --------------------------------------------------------------------------- #
@app.post("/api/vowelmap/upload")
async def upload_vowelmap(file: UploadFile = File(...),
                          x_vowelchemy_session: Optional[str] = Header(default=None)):
    s = session_for(x_vowelchemy_session)
    m = pd.read_csv(io.BytesIO(await file.read()), sep=None, engine="python")
    if m.shape[1] < 2:
        raise HTTPException(status_code=400, detail="Vowel map needs two columns: code,label.")
    code_col, label_col = m.columns[0], m.columns[1]
    s.vowel_label_map = {canonical_vowel(str(k)): str(v) for k, v in zip(m[code_col], m[label_col])}
    return {"n": len(s.vowel_label_map)}


@app.get("/api/glossary")
def glossary():
    return {"terms": GLOSSARY, "references": REFERENCES}


# --------------------------------------------------------------------------- #
# Persistent named projects (R10)
# --------------------------------------------------------------------------- #
@app.get("/api/projects")
def api_list_projects():
    return {"projects": projects.list_projects()}


@app.post("/api/projects/save")
def api_save_project(req: ProjectRequest, x_vowelchemy_session: Optional[str] = Header(default=None)):
    s = session_for(x_vowelchemy_session)
    path = projects.save_project(req.name, build_recipe(s), s.vowel_df, s.demographics, s.tracks_df)
    return {"saved": str(path), "projects": projects.list_projects()}


@app.post("/api/projects/load")
def api_load_project(req: ProjectRequest, x_vowelchemy_session: Optional[str] = Header(default=None)):
    s = session_for(x_vowelchemy_session)
    try:
        data = projects.load_project(req.name)
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    if data["vowel_df"] is not None:
        s.vowel_df = data["vowel_df"]
        s.schema = ColumnSchema.detect(data["vowel_df"])
    if data["demographics"] is not None:
        s.demographics = data["demographics"]
    if data["tracks_df"] is not None:
        s.tracks_df = data["tracks_df"]
        s.tracks_schema = ColumnSchema.detect(data["tracks_df"])
    apply_recipe(s, data["recipe"])  # applied last so vowels/filters/norm win
    return {"loaded": req.name, "recipe": build_recipe(s),
            "n_tokens": int(len(s.vowel_df)) if s.vowel_df is not None else 0}


# --------------------------------------------------------------------------- #
# Formant trajectories (R4)
# --------------------------------------------------------------------------- #
def tracks_prepared(s: Session):
    if s.tracks_df is None or s.tracks_schema is None:
        return None, None
    out = s.tracks_df
    if s.demographics is not None:
        try:
            out = analysis.join_demographics(out, s.demographics, s.tracks_schema)
        except KeyError:
            pass
    out = analysis.add_vowel_labels(out, s.tracks_schema, label_map=s.vowel_label_map)
    out = normalization.normalize(out, s.tracks_schema, s.norm_method, **(s.norm_params or {})).data
    return out, s.tracks_schema


@app.post("/api/tracks/demo")
def load_tracks_demo(x_vowelchemy_session: Optional[str] = Header(default=None)):
    s = session_for(x_vowelchemy_session)
    tracks, speakers = sample_data.make_demo_tracks()
    s.tracks_df = tracks
    s.tracks_schema = ColumnSchema.detect(tracks)
    if s.demographics is None:
        s.demographics = speakers
    return {"n_rows": int(len(tracks)),
            "n_tokens": int(tracks[s.tracks_schema.token_id].nunique())}


@app.post("/api/tracks/load")
def load_tracks(req: TracksLoadRequest, x_vowelchemy_session: Optional[str] = Header(default=None)):
    s = session_for(x_vowelchemy_session)
    try:
        df = analysis.read_table(Path(req.csv_path).expanduser())
    except (OSError, pd.errors.ParserError) as exc:
        raise HTTPException(status_code=400, detail=f"Could not read tracks CSV: {exc}")
    schema = ColumnSchema.detect(df)
    if not trajectories.is_trajectory_data(df, schema):
        raise HTTPException(
            status_code=400,
            detail="That CSV doesn't look like formant tracks — it needs a token-id column "
                   "and a time column with multiple rows per token.",
        )
    s.tracks_df = df
    s.tracks_schema = schema
    return {"n_rows": int(len(df)), "n_tokens": int(df[schema.token_id].nunique())}


@app.get("/api/tracks/vowels")
def tracks_vowels(x_vowelchemy_session: Optional[str] = Header(default=None)):
    s = session_for(x_vowelchemy_session)
    if s.tracks_df is None or s.tracks_schema is None:
        return []
    vcol = s.tracks_schema.require("vowel")
    canon = s.tracks_df[vcol].map(canonical_vowel)
    out = []
    for v, n in canon.value_counts().items():
        _lex, kw = ARPABET_VOWELS.get(v, ("", ""))
        out.append({"vowel": v, "keyword": kw or v, "n": int(n)})
    return out


@app.post("/api/figure/trajectory")
def figure_trajectory(req: TrajectoryFigureRequest, x_vowelchemy_session: Optional[str] = Header(default=None)):
    s = session_for(x_vowelchemy_session)
    df, schema = tracks_prepared(s)
    if df is None:
        raise HTTPException(status_code=400, detail="No trajectory (tracks) data loaded.")
    track = trajectories.TrackSchema.detect(df, schema)
    if track is None:
        raise HTTPException(status_code=400, detail="Loaded data has no usable token/time columns.")
    if req.vowels:
        df = analysis.select_vowels(df, schema, req.vowels)
    f1 = "F1_norm" if "F1_norm" in df.columns else schema.require("f1")
    f2 = "F2_norm" if "F2_norm" in df.columns else schema.require("f2")
    mean_df = trajectories.mean_trajectories(
        df, schema, track, group_by=req.group_by, n_steps=req.n_steps, formants=[f1, f2]
    )
    if req.kind == "time":
        val = req.value if req.value in mean_df.columns else f1
        fig = viz.trajectory_time(mean_df, value=val, dark=req.dark)
    else:
        fig = viz.trajectory_space(mean_df, f1=f1, f2=f2, dark=req.dark)
    return fig_json(fig)


@app.get("/api/health")
def health():
    return {"status": "ok"}


# --------------------------------------------------------------------------- #
# Serve the built React front-end (frontend/dist) when present. This mount must
# be registered LAST so it only catches paths the API routes did not handle.
# --------------------------------------------------------------------------- #
def _mount_frontend() -> None:
    from . import webui_dir

    ui = webui_dir()
    if ui is not None:
        app.mount("/", StaticFiles(directory=str(ui), html=True), name="frontend")


_mount_frontend()
