"""Coverage tests for API routes not exercised by test_api.py.

Together with test_api.py, every route in vowelchemy.api is hit at least once
(align/extract via their no-corpus validation paths — running the real tools
is the smoke suite's job).
"""

import io

import pytest
from fastapi.testclient import TestClient

from vowelchemy.api import app
from vowelchemy.sample_data import make_demo_dataset


@pytest.fixture
def client():
    return TestClient(app)


def H(session):
    return {"X-Vowelchemy-Session": session}


def _demo_csvs(tmp_path):
    tokens, speakers = make_demo_dataset(n_per_cell=1, tokens_per_vowel=8)
    vp = tmp_path / "demo_vowels.csv"
    sp = tmp_path / "demo_speakers.csv"
    tokens.to_csv(vp, index=False)
    speakers.to_csv(sp, index=False)
    return vp, sp, tokens, speakers


def test_corpus_validate(client, tmp_path):
    ok = client.post("/api/corpus/validate", json={"path": str(tmp_path)}).json()
    assert ok["ok"] is True
    bad = client.post("/api/corpus/validate", json={"path": str(tmp_path / "nope")}).json()
    assert bad["ok"] is False and bad["message"]


def test_corpus_scan_and_speakers(client, tmp_path):
    (tmp_path / "s1").mkdir()
    (tmp_path / "s1" / "rec.wav").write_bytes(b"RIFF")
    (tmp_path / "s1" / "rec.lab").write_text("hello")
    _vp, sp, _t, _s = _demo_csvs(tmp_path)
    res = client.post(
        "/api/corpus/scan",
        json={"audio_dir": str(tmp_path), "speakers_path": str(sp)},
        headers=H("cov-scan"),
    ).json()
    assert res["summary"]["paired"] == 1
    assert res["summary"]["needs_alignment"] == 1
    # the demo vowel csv in the same tree is offered for direct loading
    assert any(p.endswith("demo_vowels.csv") for p in res["existing_vowel_csvs"])

    bad = client.post("/api/corpus/scan", json={"audio_dir": str(tmp_path / "nope")},
                      headers=H("cov-scan"))
    assert bad.status_code == 400


def test_voweldata_load_path_and_errors(client, tmp_path):
    vp, _sp, tokens, _s = _demo_csvs(tmp_path)
    res = client.post("/api/voweldata/load", json={"csv_path": str(vp)}, headers=H("cov-load")).json()
    assert res["n_tokens"] == len(tokens)
    bad = client.post("/api/voweldata/load", json={"csv_path": str(tmp_path / "missing.csv")},
                      headers=H("cov-load"))
    assert bad.status_code == 400  # friendly error, not a 500


def test_voweldata_and_demographics_upload_tsv(client, tmp_path):
    vp, sp, tokens, speakers = _demo_csvs(tmp_path)
    # re-serialize as TSV to prove delimiter sniffing on uploads
    tsv = tokens.to_csv(sep="\t", index=False).encode()
    res = client.post("/api/voweldata/upload", files={"file": ("vowels.tsv", io.BytesIO(tsv), "text/tab-separated-values")},
                      headers=H("cov-up")).json()
    assert res["n_tokens"] == len(tokens)
    assert res["schema"]["f1"] == "F1"  # columns split correctly, not one mega-column

    dtsv = speakers.to_csv(sep="\t", index=False).encode()
    dres = client.post("/api/demographics/upload", files={"file": ("spk.tsv", io.BytesIO(dtsv), "text/tab-separated-values")},
                       headers=H("cov-up")).json()
    assert dres["n_speakers"] == len(speakers)
    assert "Age Group" in dres["columns"]


def test_extract_requires_corpus(client):
    assert client.post("/api/extract", json={}, headers=H("cov-noext")).status_code == 400


def test_normalization_methods_listing(client):
    methods = client.get("/api/normalization/methods").json()
    keys = {m["key"] for m in methods}
    assert {"lobanov", "labov_anae", "nearey", "bark", "watt_fabricius", "none"} <= keys


def test_figure_ridgeline(client):
    h = H("cov-ridge")
    client.post("/api/demo", headers=h)
    fig = client.post("/api/figure/ridgeline",
                      json={"value": "F1_norm", "group": "Age Group"}, headers=h).json()
    assert len(fig["data"]) >= 3  # one density per age group


def test_dropped_folder_is_located_and_native_dialog_is_guarded(client, tmp_path, monkeypatch):
    from vowelchemy import api, corpus

    a = tmp_path / "Desktop" / "MyCorpus"
    a.mkdir(parents=True)
    (a / "r1.wav").write_bytes(b"RIFF")
    b = tmp_path / "Downloads" / "MyCorpus"
    b.mkdir(parents=True)
    monkeypatch.setattr(corpus, "default_search_roots", lambda root=None: [tmp_path])

    res = client.post("/api/locate-folder", json={"name": "MyCorpus alias", "entries": ["r1.wav"]}).json()
    assert res["name"] == "MyCorpus"
    assert [c["path"] for c in res["candidates"]] == [str(a), str(b)]
    assert res["candidates"][0]["score"] == 1.0
    by_file = client.post("/api/locate-folder", json={"name": "r1.wav", "kind": "file"}).json()
    assert by_file["candidates"][0]["file"] == str(a / "r1.wav")
    assert client.post("/api/locate-folder", json={"name": "  "}).status_code == 400

    monkeypatch.setattr(api, "native_dialog_available", lambda: False)
    assert client.post("/api/native-folder-dialog", json={}).status_code == 400
    monkeypatch.setattr(api, "native_dialog_available", lambda: True)
    monkeypatch.setattr(api, "native_folder_dialog", lambda title, start, mode: str(a))
    picked = client.post("/api/native-folder-dialog", json={"start": str(tmp_path)}).json()
    assert picked == {"path": str(a), "cancelled": False}
    monkeypatch.setattr(api, "native_folder_dialog", lambda title, start, mode: None)
    assert client.post("/api/native-folder-dialog", json={}).json()["cancelled"] is True
    assert isinstance(client.get("/api/status").json()["native_dialog"], bool)


def test_combined_group_crosses_factors():
    import numpy as np
    import pandas as pd

    from vowelchemy import analysis

    df = pd.DataFrame({"Sex": ["F", "M", "F", None], "Age Group": ["Older", "Older", "Young", "Young"],
                       "year": [1990, 1991, 1990, 1992]})
    out, name = analysis.combined_group(df, ["Sex", "Age Group"])
    assert name == "Sex × Age Group"
    assert out[name].tolist()[:3] == ["F · Older", "M · Older", "F · Young"]
    assert np.isnan(out[name].iloc[3])  # a missing factor → missing combined label
    out, name = analysis.combined_group(df, ["Age Group", "year"], name="cohort")
    assert name == "cohort" and out["cohort"].iloc[0] == "Older · 1990"
    assert "Sex × Age Group" not in df.columns  # the input frame is untouched
    with pytest.raises(ValueError):
        analysis.combined_group(df, ["nope"])


def test_tools_panel_can_point_at_an_r(client, tmp_path, monkeypatch):
    import stat

    from vowelchemy import phontrast, toolenv

    monkeypatch.setenv("VOWELCHEMY_HOME", str(tmp_path / "state"))
    monkeypatch.delenv("VOWELCHEMY_RSCRIPT", raising=False)
    monkeypatch.setattr(phontrast, "_platform_rscripts", lambda: [])
    monkeypatch.setattr(phontrast, "_conda_rscripts", lambda: [])
    monkeypatch.setattr(toolenv, "resolve", lambda exe: None)
    toolenv.invalidate_caches()
    exe = tmp_path / "R" / "bin" / "Rscript"
    exe.parent.mkdir(parents=True)
    exe.write_text('#!/bin/sh\necho "R 4.4.1"\necho "LIB /x/lib"\necho "PKG phontrast 2.5.0"\n')
    exe.chmod(exe.stat().st_mode | stat.S_IEXEC)

    assert client.post("/api/tools/rscript", json={"path": str(tmp_path / "nowhere")}).status_code == 400
    body = client.post("/api/tools/rscript", json={"path": str(tmp_path / "R")}).json()  # the folder
    assert body["tools"]["phontrast"]["available"] and body["tools"]["phontrast"]["path"] == str(exe)
    assert body["tools"]["phontrast"]["r_version"] == "4.4.1"
    assert body["r"]["selected"] == str(exe) and body["r"]["candidates"][0]["in_use"]
    assert body["install"]["phontrast"]["possible"] is False  # already installed
    status = client.get("/api/status").json()
    assert status["tools"]["phontrast"]["available"] and status["tools"]["phontrast"]["path"] == str(exe)

    body = client.post("/api/tools/rscript", json={"path": None}).json()
    assert body["r"]["selected"] is None and not body["tools"]["phontrast"]["available"]
    assert "cloud.r-project.org" in body["tools"]["phontrast"]["hint"]
    toolenv.invalidate_caches()


def test_separation_csv_download(client):
    h = H("cov-sepcsv")
    client.post("/api/demo", headers=h)
    client.post("/api/dataset", json={"selected_vowels": ["AA", "AO"]}, headers=h)
    res = client.get("/api/separation/csv", headers=h)
    assert res.status_code == 200
    assert b"jsd" in res.content and b"js_distance" in res.content and b"pillai_eq" in res.content
    assert b"verdict" in res.content

    # The download reproduces the last separation settings (grouping, bootstrap …)
    # and the recipe records them (version 2).
    client.post("/api/separation", json={"vowels": ["AA", "AO"], "group_by": "Age Group",
                                         "bootstrap": 20, "density": "mvnorm"}, headers=h)
    res = client.get("/api/separation/csv", headers=h)
    head = res.content.decode().splitlines()[0].split(",")
    assert "jsd_ci_lower" in head and "pillai_eq_fallback_rate" in head
    assert res.content.count(b"Age Group") >= 3  # one row per age group
    recipe = client.get("/api/recipe", headers=h).json()
    assert recipe["version"] == 3
    assert recipe["separation"]["bootstrap"] == 20 and recipe["separation"]["density"] == "mvnorm"
    status = client.get("/api/status", headers=h).json()
    assert status["data"]["separation"]["group_by"] == ["Age Group"]
    assert isinstance(status["probing"], bool)

    # Two grouping columns are crossed: one row per vowel pair × Sex · Age Group.
    crossed = client.post("/api/separation", json={"vowels": ["AA", "AO"],
                                                   "group_by": ["Sex", "Age Group"]}, headers=h).json()
    levels = [r["group_value"] for r in crossed["builtin"]["records"]]
    assert len(levels) == 6 and "F · Older" in levels
    assert crossed["settings"]["group_by"] == ["Sex", "Age Group"]
    csv = client.get("/api/separation/csv", headers=h).content.decode()
    assert "Sex × Age Group" in csv.splitlines()[1] and "M · Young" in csv

    # Loading a recipe restores the settings (unknown keys and nulls tolerated).
    client.post("/api/recipe", json={"recipe": {"version": 2, "separation": {
        "group_by": None, "bootstrap": 0, "bw": "scott", "plot_metric": "pillai_eq", "bogus": 1}}},
                headers=h)
    status = client.get("/api/status", headers=h).json()
    assert status["data"]["separation"]["bw"] == "scott"
    assert status["data"]["separation"]["plot_metric"] == "pillai_eq"
    assert status["data"]["separation"]["group_by"] is None


def test_vowelmap_upload(client):
    h = H("cov-map")
    client.post("/api/demo", headers=h)
    mapping = b"code,label\nIY,i\xcb\x90 (FLEECE)\nEH,\xc9\x9b (DRESS)\n"
    res = client.post("/api/vowelmap/upload",
                      files={"file": ("map.csv", io.BytesIO(mapping), "text/csv")},
                      headers=h).json()
    assert res["n"] == 2
    vowels = client.get("/api/vowels", headers=h).json()
    assert any(v["vowel"] == "IY" for v in vowels)


def test_projects_endpoints(client, tmp_path, monkeypatch):
    monkeypatch.setenv("VOWELCHEMY_PROJECTS_DIR", str(tmp_path))
    h = H("cov-proj")
    client.post("/api/demo", headers=h)
    saved = client.post("/api/projects/save", json={"name": "cov study"}, headers=h).json()
    assert any(p["name"] == "cov_study" for p in saved["projects"])
    listed = client.get("/api/projects").json()
    assert any(p["name"] == "cov_study" for p in listed["projects"])
    loaded = client.post("/api/projects/load", json={"name": "cov study"}, headers=H("cov-proj2")).json()
    assert loaded["n_tokens"] > 0
    missing = client.post("/api/projects/load", json={"name": "nope"}, headers=h)
    assert missing.status_code == 404


def test_tracks_load_and_vowels(client, tmp_path):
    from vowelchemy.sample_data import make_demo_tracks

    tracks, _speakers = make_demo_tracks(n_per_cell=1)
    tp = tmp_path / "tracks.csv"
    tracks.to_csv(tp, index=False)
    h = H("cov-tracks")
    res = client.post("/api/tracks/load", json={"csv_path": str(tp)}, headers=h).json()
    assert res["n_tokens"] > 0
    vowels = client.get("/api/tracks/vowels", headers=h).json()
    assert any(v["vowel"] == "AY" and v["keyword"] == "BITE" for v in vowels)
    # a non-tracks CSV is rejected with a helpful 400
    vp, _sp, _t, _s = _demo_csvs(tmp_path)
    bad = client.post("/api/tracks/load", json={"csv_path": str(vp)}, headers=h)
    assert bad.status_code == 400


def test_tools_overview_and_environment_selection(client, tmp_path, monkeypatch):
    import stat

    monkeypatch.setenv("VOWELCHEMY_HOME", str(tmp_path / "state"))
    monkeypatch.delenv("VOWELCHEMY_TOOL_ENV", raising=False)

    overview = client.get("/api/tools").json()
    assert overview["selected"] is None
    # MFA is never offered as a pip install; new-fave may be, depending on Python.
    assert overview["install"]["mfa"]["possible"] is False
    assert "conda" in overview["install"]["mfa"]["reason"].lower()
    assert overview["app"]["version"]

    # a folder with neither tool is refused with a helpful message
    bad = client.post("/api/tools/environment", json={"path": str(tmp_path)})
    assert bad.status_code == 400 and "doesn't contain" in bad.json()["detail"]

    env = tmp_path / "aligner"
    (env / "bin").mkdir(parents=True)
    exe = env / "bin" / "mfa"
    exe.write_text("#!/bin/sh\necho 'mfa 3.4.2'\n")
    exe.chmod(exe.stat().st_mode | stat.S_IEXEC)

    chosen = client.post("/api/tools/environment", json={"path": str(env)}).json()
    assert chosen["selected"] == str(env)
    assert chosen["tools"]["mfa"]["available"] is True
    # the choice shows up in the status the sidebar polls
    assert client.get("/api/status").json()["tool_env"] == str(env)

    # Regression: every tools response must carry the environment list. When the
    # POST omitted it, the UI blanked its list and selecting looked like a no-op.
    assert "environments" in chosen
    assert any(e["path"] == str(env) for e in chosen["environments"])

    cleared = client.post("/api/tools/environment", json={"path": None}).json()
    assert cleared["selected"] is None
    assert "environments" in cleared


def test_install_can_target_the_selected_environment_when_the_app_cannot(
    client, tmp_path, monkeypatch
):
    """The packaged app can't pip into itself, so it offers the chosen env instead."""
    import stat
    import sys

    monkeypatch.setenv("VOWELCHEMY_HOME", str(tmp_path / "state"))
    monkeypatch.delenv("VOWELCHEMY_TOOL_ENV", raising=False)
    env = tmp_path / "extract"
    (env / "bin").mkdir(parents=True)
    py = env / "bin" / "python3"
    py.write_text('#!/bin/sh\ncase "$*" in *version_info*) echo "3 12";; esac\nexit 0\n')
    py.chmod(py.stat().st_mode | stat.S_IEXEC)
    exe = env / "bin" / "fave-extract"
    exe.write_text("#!/bin/sh\necho 1.3.0\n")
    exe.chmod(exe.stat().st_mode | stat.S_IEXEC)

    client.post("/api/tools/environment", json={"path": str(env)})
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    body = client.get("/api/tools").json()
    assert body["install"]["newfave"]["possible"] is True
    assert body["install"]["newfave"]["target"] == "env"
    assert body["install"]["newfave"]["env_name"] == "extract"


def test_tools_environments_listing(client, tmp_path, monkeypatch):
    monkeypatch.setenv("VOWELCHEMY_HOME", str(tmp_path / "state"))
    body = client.get("/api/tools/environments").json()
    assert isinstance(body["environments"], list)
    assert "tools" in body and "install" in body


def test_install_endpoint_refuses_mfa(client):
    res = client.post("/api/tools/install", json={"tool": "mfa"})
    assert res.status_code == 400
    assert "pip" in res.json()["detail"].lower()


def test_glossary_includes_references(client):
    body = client.get("/api/glossary").json()
    assert len(body["terms"]) > 5
    assert any("Lobanov" in r["work"] for r in body["references"])


# --------------------------------------------------------------------------- #
# phontrast 2.5.0 / MFA 3.4 additions
# --------------------------------------------------------------------------- #
def test_separation_carries_the_bandwidth_multiplier_and_new_metrics(client):
    h = H("cov-sep250")
    client.post("/api/demo", headers=h)
    res = client.post("/api/separation", json={"vowels": ["AA", "AO"], "bw_scale": 2,
                                               "plot_metric": "hellinger"}, headers=h).json()
    assert res["settings"]["bw_scale"] == 2.0 and res["plot_metric"] == "hellinger"
    assert {"total_variation", "hellinger", "euclidean_dist"} <= set(res["builtin"]["columns"])
    head = res["full_csv"].splitlines()[0].split(",")
    assert {"bw_scale", "bhatt_kde_dist", "bhatt_kde_affinity"} <= set(head)
    base = client.post("/api/separation", json={"vowels": ["AA", "AO"]}, headers=h).json()
    assert base["settings"]["bw_scale"] == 1.0
    assert base["builtin"]["records"][0]["jsd"] != res["builtin"]["records"][0]["jsd"]
    # out-of-range multipliers are clamped, unknown chart metrics fall back
    odd = client.post("/api/separation", json={"vowels": ["AA", "AO"], "bw_scale": 500,
                                               "plot_metric": "nope"}, headers=h).json()
    assert odd["settings"]["bw_scale"] == 10.0 and odd["plot_metric"] == "jsd"


def test_ranking_endpoint_csv_and_recipe(client):
    h = H("cov-rank")
    assert client.get("/api/ranking/csv", headers=h).status_code == 400  # no data yet
    client.post("/api/demo", headers=h)
    assert client.get("/api/ranking/csv", headers=h).status_code == 400  # no ranking run yet
    res = client.post("/api/ranking", json={"vowel_a": "AA", "vowel_b": "AO"}, headers=h)
    assert res.status_code == 200, res.text
    body = res.json()
    cols = body["table"]["columns"]
    assert cols[:6] == ["group", "n_tokens", "n_min", "sqrt_jsd", "pillai", "shared_mass"]
    assert {"pr_jsd", "pr_pillai", "rank_diff", "flag", "rank_basis", "set_aside"} <= set(cols)
    assert body["table"]["n_total"] >= 2 and body["figure"]["data"]
    assert body["summary"] and body["phontrast"] is None
    # the speaker column is the default unit; infinite floors survive JSON as null
    assert body["settings"]["group_by"] and body["protocol"]["group_col"]
    assert body["protocol"]["floors"]["rank_floor"] == 50
    assert "sqrt_jsd_half" in body["full_csv"].splitlines()[0]

    csv = client.get("/api/ranking/csv", headers=h)
    assert csv.status_code == 200 and csv.content.decode().startswith("group,n_tokens,n_min,sqrt_jsd")
    assert client.get("/api/status", headers=h).json()["data"]["ranking"]["vowel_a"] == "AA"

    recipe = client.get("/api/recipe", headers=h).json()
    assert recipe["version"] == 3 and recipe["ranking"]["vowel_b"] == "AO"
    h2 = H("cov-rank-2")
    client.post("/api/demo", headers=h2)
    client.post("/api/recipe", json={"recipe": recipe}, headers=h2)
    assert client.get("/api/status", headers=h2).json()["data"]["ranking"]["margin"] == 0.25

    same = client.post("/api/ranking", json={"vowel_a": "AA", "vowel_b": "AA"}, headers=h)
    assert same.status_code == 400 and "two different vowels" in same.json()["detail"]
    few = client.post("/api/ranking", json={"vowel_a": "AA", "vowel_b": "AO",
                                            "min_tokens": 100000}, headers=h)
    assert few.status_code == 400 and "at least two measured groups" in few.json()["detail"]


def test_ranking_with_r_engine_unavailable_reports_it(client, monkeypatch):
    from vowelchemy import phontrast as pj

    monkeypatch.setattr(pj, "phontrast_status", lambda *a, **k: pj.PhontrastStatus(rscript_path=None))
    h = H("cov-rank-r")
    client.post("/api/demo", headers=h)
    body = client.post("/api/ranking", json={"vowel_a": "AA", "vowel_b": "AO",
                                             "engine": "phontrast"}, headers=h).json()
    assert body["table"]["n_total"] >= 2  # the built-in ranking is still returned
    assert "not available" in body["phontrast"]["error"]


def test_tools_payload_offers_the_phontrast_update(client, monkeypatch):
    from vowelchemy import phontrast as pj

    old = pj.PhontrastStatus(rscript_path="/usr/bin/Rscript", package="phontrast",
                             version="2.4.1", r_version="4.4.1")
    monkeypatch.setattr(pj, "phontrast_status", lambda *a, **k: old)
    tools = client.get("/api/tools/environments").json()
    info = tools["tools"]["phontrast"]
    assert info["available"] and info["outdated"] and not info["supports_ranking"]
    assert info["current"] == pj.PHONTRAST_CURRENT_VERSION
    assert tools["install"]["phontrast"]["possible"] is True
    status = client.get("/api/status").json()["tools"]["phontrast"]
    assert status["outdated"] and status["supports_ranking"] is False


def test_scan_identifies_speakers_in_a_corpus_sorted_by_file_kind(client, tmp_path):
    audio, text = tmp_path / "audio", tmp_path / "transcripts"
    audio.mkdir()
    text.mkdir()
    for stem in ("S01_a", "S01_b", "S02_a"):
        (audio / f"{stem}.wav").write_bytes(b"RIFF")
        (text / f"{stem}.txt").write_text("hello")
    h = H("cov-flat")
    body = {"audio_dir": str(audio), "transcript_dir": str(text)}
    res = client.post("/api/corpus/scan", json=body, headers=h).json()
    assert res["summary"]["paired"] == 3 and res["summary"]["speakers"] == 3
    assert res["speakers"] == ["S01_a", "S01_b", "S02_a"] and res["speaker_from"] == "auto"
    res = client.post("/api/corpus/scan", json={**body, "speaker_from": "prefix"}, headers=h).json()
    assert res["speakers"] == ["S01", "S02"]
    assert {i["speaker"] for i in res["items"]} == {"S01", "S02"}
    assert client.get("/api/recipe", headers=h).json()["corpus"]["speaker_from"] == "prefix"
    res = client.post("/api/corpus/scan", json={**body, "speaker_from": "chars", "speaker_chars": 1},
                      headers=h).json()
    assert res["summary"]["speakers"] == 1 and any("one speaker" in w for w in res["warnings"])
    # an unknown rule falls back to automatic
    res = client.post("/api/corpus/scan", json={**body, "speaker_from": "nope"}, headers=h).json()
    assert res["speaker_from"] == "auto" and res["summary"]["speakers"] == 3
