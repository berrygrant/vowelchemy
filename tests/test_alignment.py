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
