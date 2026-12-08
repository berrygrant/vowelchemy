"""MFA command construction and quality-file reading (no MFA needed)."""

import pandas as pd
import pytest

from vowelchemy import alignment
from vowelchemy.runners import CommandResult


def test_parse_mfa_version():
    assert alignment.parse_mfa_version("3.4.5") == (3, 4, 5)
    assert alignment.parse_mfa_version("mfa 3.3.10\n") == (3, 3, 10)
    assert alignment.parse_mfa_version("4.0.0a1") == (4, 0, 0)
    assert alignment.parse_mfa_version("3.4") == (3, 4, 0)
    assert alignment.parse_mfa_version("unknown") is None
    assert alignment.parse_mfa_version(None) is None


def test_legacy_command_names_from_3_4_3():
    # Before the alias exists, and when the version cannot be read: the plain name.
    assert alignment.mfa_command("align", "3.3.8") == "align"
    assert alignment.mfa_command("align", "3.4.2") == "align"
    assert alignment.mfa_command("align", None) == "align"
    # From 3.4.3 the _legacy spelling works, and on 4.x it is the only one that
    # still means "dictionary + acoustic model".
    assert alignment.mfa_command("align", "3.4.3") == "align_legacy"
    assert alignment.mfa_command("validate", alignment.MFA_CURRENT_VERSION) == "validate_legacy"
    assert alignment.mfa_command("align", "4.0.0") == "align_legacy"


@pytest.fixture
def recorded(monkeypatch):
    calls = []

    def fake_run(args, on_output=None, timeout=None):
        calls.append(list(args))
        return CommandResult(list(args), 0, "", "")

    monkeypatch.setattr(alignment, "run_streaming", fake_run)
    return calls


def test_align_states_the_clean_flag_either_way(recorded, monkeypatch, tmp_path):
    monkeypatch.setattr(alignment, "_installed_version", lambda exe: "3.4.5")
    alignment.align_corpus(tmp_path, tmp_path / "out", clean=True)
    alignment.align_corpus(tmp_path, tmp_path / "out", clean=False, single_speaker=True, beam=100)
    first, second = recorded
    assert first[1] == "align_legacy" and "--clean" in first and "--no_clean" not in first
    # MFA >= 3.3.6 cleans by default, so "keep the previous run" must be explicit.
    assert "--no_clean" in second and "--clean" not in second
    assert "--single_speaker" in second and second[second.index("--beam") + 1] == "100"
    assert first[first.index("--output_format") + 1] == "long_textgrid"


def test_older_mfa_keeps_the_plain_commands(recorded, monkeypatch, tmp_path):
    monkeypatch.setattr(alignment, "_installed_version", lambda exe: "3.2.1")
    alignment.align_corpus(tmp_path, tmp_path / "out")
    alignment.validate_corpus(tmp_path)
    assert [c[1] for c in recorded] == ["align", "validate"]


def test_hugging_face_model_format(recorded, monkeypatch, tmp_path):
    monkeypatch.setattr(alignment, "_installed_version", lambda exe: "3.4.5")
    alignment.align_corpus(tmp_path, tmp_path / "out", hf_model="some-org/english-model")
    cmd = recorded[0]
    assert cmd[1:5] == ["align_hf", str(tmp_path), "some-org/english-model", str(tmp_path / "out")]
    monkeypatch.setattr(alignment, "_installed_version", lambda exe: "3.3.8")
    with pytest.raises(ValueError, match="3.4 or newer"):
        alignment.align_corpus(tmp_path, tmp_path / "out", hf_model="some-org/english-model")


def _analysis_table():
    n = 40
    return pd.DataFrame({
        "file": [f"rec{i:02d}" for i in range(n)],
        "begin": [float(i) for i in range(n)],
        "end": [float(i) + 2.5 for i in range(n)],
        "speaker": ["s1"] * n,
        "speech_log_likelihood": [-50.0] * (n - 1) + [-90.0],
        "phone_duration_deviation": [1.0 + 0.01 * i for i in range(n - 1)] + [9.0],
        "snr": [20.0 + 0.1 * i for i in range(n - 1)] + [1.0],
    })


def test_alignment_analysis_summary_points_at_the_worst_utterances(tmp_path):
    assert alignment.read_alignment_analysis(tmp_path) is None
    assert alignment.summarize_alignment_analysis(None) is None
    _analysis_table().to_csv(tmp_path / alignment.ALIGNMENT_ANALYSIS_FILE, index=False)
    table = alignment.read_alignment_analysis(tmp_path)
    summary = alignment.summarize_alignment_analysis(table, worst=3)
    assert summary["n_utterances"] == 40
    # works with the columns the installed MFA writes (no intensity deviation here)
    assert set(summary["metrics"]) == {"speech_log_likelihood", "phone_duration_deviation", "snr"}
    worst = summary["review"][0]
    assert worst["file"] == "rec39" and worst["flags"] == 3 and worst["begin"] == 39.0
    assert len(summary["review"]) <= 3
    lines = alignment.describe_alignment_analysis(summary)
    assert "40 utterance(s)" in lines[0] and any("rec39" in line for line in lines)
    assert alignment.describe_alignment_analysis(None) == []


def test_align_attaches_and_logs_the_analysis(recorded, monkeypatch, tmp_path):
    monkeypatch.setattr(alignment, "_installed_version", lambda exe: "3.4.5")
    out = tmp_path / "out"
    out.mkdir()
    _analysis_table().to_csv(out / alignment.ALIGNMENT_ANALYSIS_FILE, index=False)
    log = []
    res = alignment.align_corpus(tmp_path, out, on_output=log.append)
    assert res.analysis and res.analysis["n_utterances"] == 40
    assert any("Alignment quality" in line for line in log)
    # an unreadable or absent file is not an error
    (out / alignment.ALIGNMENT_ANALYSIS_FILE).unlink()
    assert alignment.align_corpus(tmp_path, out).analysis is None


# --------------------------------------------------------------------------- #
# Staging a corpus sorted by kind of file
# --------------------------------------------------------------------------- #
def _flat(tmp_path, stems):
    audio, text = tmp_path / "audio", tmp_path / "transcripts"
    audio.mkdir()
    text.mkdir()
    for stem in stems:
        (audio / f"{stem}.wav").write_bytes(b"RIFF")
        (text / f"{stem}.txt").write_text("hello")
    return audio, text


def test_flat_corpus_is_staged_one_folder_per_speaker(tmp_path):
    from vowelchemy.corpus import discover_corpus

    stems = [f"P{i:02d}" for i in range(1, 36)]
    audio, text = _flat(tmp_path, stems)
    staged = alignment.stage_corpus(discover_corpus(audio, transcript_dir=text), tmp_path / "stage")
    folders = sorted(p.name for p in staged.corpus_dir.iterdir())
    assert staged.n_staged == 35 and folders == stems  # what MFA reads as 35 speakers
    assert (staged.corpus_dir / "P07" / "P07.wav").exists()
    assert (staged.corpus_dir / "P07" / "P07.txt").exists()


def test_realigning_after_fixing_speakers_leaves_no_trace_of_the_pooled_run(
        recorded, monkeypatch, tmp_path):
    from vowelchemy.corpus import discover_corpus

    monkeypatch.setattr(alignment, "_installed_version", lambda exe: "3.4.5")
    audio, text = _flat(tmp_path, ["P01", "P02", "P03"])
    out = tmp_path / "aligned"

    def fake_mfa(args, on_output=None, timeout=None):
        # MFA mirrors the staged speaker folders into the output folder.
        corpus, dest = args[2], args[5]
        for wav in sorted(__import__("pathlib").Path(corpus).rglob("*.wav")):
            target = __import__("pathlib").Path(dest) / wav.parent.name / f"{wav.stem}.TextGrid"
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text("tg")
        return CommandResult(list(args), 0, "", "")

    monkeypatch.setattr(alignment, "run_streaming", fake_mfa)

    # First run the old way: everyone pooled as "unknown".
    log = []
    pooled = discover_corpus(audio, transcript_dir=text, speaker_from="folder")
    first = alignment.align_inventory(pooled, out, on_output=log.append)
    assert sorted(p.parent.name for p in first.textgrids) == ["unknown"] * 3
    assert any("ONE speaker" in line for line in log)
    assert sorted(p.name for p in (out / alignment.STAGING_DIR_NAME).iterdir()) == ["unknown"]

    # Then with speakers from the file names.
    log.clear()
    res = alignment.align_inventory(discover_corpus(audio, transcript_dir=text), out, on_output=log.append)
    assert any(line.startswith("Speakers: 3") for line in log)
    assert not any("ONE speaker" in line for line in log)
    # the staging folder was rebuilt, so MFA was not handed the "unknown" copies again
    assert sorted(p.name for p in (out / alignment.STAGING_DIR_NAME).iterdir()) == ["P01", "P02", "P03"]
    # and the superseded TextGrids are gone: one per recording, under its speaker
    assert sorted(str(p.relative_to(out)) for p in res.textgrids) == [
        "P01/P01.TextGrid", "P02/P02.TextGrid", "P03/P03.TextGrid"]
    assert not (out / "unknown").exists()
    assert any("Removed 3 TextGrid(s)" in line for line in log)
    # the original recordings are untouched
    assert sorted(p.name for p in audio.iterdir()) == ["P01.wav", "P02.wav", "P03.wav"]


def test_align_refuses_an_unpairable_corpus_with_the_reason(recorded, tmp_path):
    from vowelchemy.corpus import discover_corpus

    audio = tmp_path / "audio"
    audio.mkdir()
    (audio / "A.wav").write_bytes(b"RIFF")
    with pytest.raises(ValueError, match="Nothing to align.*no transcripts"):
        alignment.align_inventory(discover_corpus(audio), tmp_path / "out")
    assert recorded == []  # MFA was never started on an empty corpus


# --------------------------------------------------------------------------- #
# TextGrid transcripts: MFA takes the speaker from the tier name
# --------------------------------------------------------------------------- #
LONG_TG = '''File type = "ooTextFile"
Object class = "TextGrid"

xmin = 0
xmax = 2
tiers? <exists>
size = 1
item []:
    item [1]:
        class = "IntervalTier"
        name = "Speaker"
        xmin = 0
        xmax = 2
        intervals: size = 1
        intervals [1]:
            xmin = 0
            xmax = 2
            text = "she said hello café"
'''
SHORT_TG = '''File type = "ooTextFile"
Object class = "TextGrid"

0
2
<exists>
1
"IntervalTier"
"Speaker"
0
2
1
0
2
"hello there"
'''


def test_single_tier_textgrid_transcripts_are_staged_under_the_speakers_name(tmp_path):
    from vowelchemy.corpus import discover_corpus, sniff_textgrid_tiers

    audio, text = tmp_path / "audio", tmp_path / "textgrids"
    audio.mkdir()
    text.mkdir()
    for stem in ("P01", "P02", "P03"):
        (audio / f"{stem}.wav").write_bytes(b"RIFF")
    (text / "P01.TextGrid").write_text(LONG_TG, encoding="utf-8")
    (text / "P02.TextGrid").write_text(SHORT_TG, encoding="utf-16")  # as Praat saves non-ASCII
    two_tiers = LONG_TG.replace("size = 1\nitem", "size = 2\nitem") + LONG_TG.split("item []:\n")[1].replace(
        "item [1]", "item [2]").replace('"Speaker"', '"Interviewer"')
    (text / "P03.TextGrid").write_text(two_tiers, encoding="utf-8")

    inv = discover_corpus(audio, transcript_dir=text)
    assert inv.summary()["paired"] == 3 and inv.speakers == ["P01", "P02", "P03"]
    staged = alignment.stage_corpus(inv, tmp_path / "stage")
    assert staged.n_staged == 3 and staged.retiered == 2

    one, two, three = (staged.corpus_dir / s / f"{s}.TextGrid" for s in ("P01", "P02", "P03"))
    # every transcript had the tier "Speaker": MFA would have aligned them as one person
    assert sniff_textgrid_tiers(one) == ["P01"] and sniff_textgrid_tiers(two) == ["P02"]
    assert not one.is_symlink() and 'text = "she said hello café"' in one.read_text(encoding="utf-8")
    assert '"hello there"' in two.read_text(encoding="utf-8")
    # a TextGrid that already separates its speakers by tier is passed through untouched
    assert three.is_symlink() and sniff_textgrid_tiers(three) == ["Speaker", "Interviewer"]
    # the originals are unchanged
    assert sniff_textgrid_tiers(text / "P01.TextGrid") == ["Speaker"]
    assert sniff_textgrid_tiers(text / "P02.TextGrid") == ["Speaker"]
