import pytest

from vowelchemy.corpus import (
    discover_corpus,
    is_aligned_textgrid,
    sniff_textgrid_tiers,
    validate_location,
)

LONG_ALIGNED = """File type = "ooTextFile"
Object class = "TextGrid"
xmin = 0
xmax = 1
tiers? <exists>
size = 2
item []:
    item [1]:
        class = "IntervalTier"
        name = "words"
        xmin = 0
        xmax = 1
    item [2]:
        class = "IntervalTier"
        name = "phones"
        xmin = 0
        xmax = 1
"""

LONG_WORDS_ONLY = """File type = "ooTextFile"
Object class = "TextGrid"
item []:
    item [1]:
        class = "IntervalTier"
        name = "words"
"""

SHORT_ALIGNED = '''File type = "ooTextFile"
Object class = "TextGrid"
0
1
<exists>
2
"IntervalTier"
"words"
0
1
0
"IntervalTier"
"phones"
0
1
0
'''


def test_sniff_and_alignment_detection(tmp_path):
    aligned = tmp_path / "a.TextGrid"
    aligned.write_text(LONG_ALIGNED)
    assert set(t.lower() for t in sniff_textgrid_tiers(aligned)) == {"words", "phones"}
    assert is_aligned_textgrid(aligned)

    words = tmp_path / "b.TextGrid"
    words.write_text(LONG_WORDS_ONLY)
    assert not is_aligned_textgrid(words)

    short = tmp_path / "c.TextGrid"
    short.write_text(SHORT_ALIGNED)
    assert is_aligned_textgrid(short)


def test_validate_location(tmp_path):
    ok = validate_location(tmp_path)
    assert ok.ok
    missing = validate_location(tmp_path / "nope")
    assert not missing.ok and not missing.exists


def test_discover_same_folder(tmp_path):
    (tmp_path / "s1.wav").write_bytes(b"RIFF")
    (tmp_path / "s1.lab").write_text("hello world")
    (tmp_path / "s2.wav").write_bytes(b"RIFF")  # unpaired audio
    inv = discover_corpus(tmp_path)
    assert inv.summary()["recordings"] == 2
    assert len(inv.paired) == 1
    assert len(inv.audio_without_transcript) == 1
    assert inv.needs_alignment  # paired but no phone tier


def test_discover_separate_folders_and_speakers(tmp_path):
    audio = tmp_path / "audio"
    texts = tmp_path / "texts"
    audio.mkdir()
    texts.mkdir()
    # per-speaker sub-folders
    (audio / "spk1").mkdir()
    (texts / "spk1").mkdir()
    (audio / "spk1" / "rec.wav").write_bytes(b"RIFF")
    (texts / "spk1" / "rec.lab").write_text("word")
    inv = discover_corpus(audio, transcript_dir=texts)
    assert len(inv.paired) == 1
    assert inv.paired[0].speaker == "spk1"


# --------------------------------------------------------------------------- #
# Speakers in a corpus sorted by kind of file (all audio here, all transcripts there)
# --------------------------------------------------------------------------- #
def _flat_corpus(tmp_path, stems):
    audio, text = tmp_path / "audio", tmp_path / "transcripts"
    audio.mkdir()
    text.mkdir()
    for stem in stems:
        (audio / f"{stem}.wav").write_bytes(b"RIFF")
        (text / f"{stem}.txt").write_text("hello there")
    return audio, text


def test_flat_folders_give_one_speaker_per_recording_not_one_for_all(tmp_path):
    from vowelchemy.corpus import discover_corpus

    stems = [f"P{i:02d}" for i in range(1, 36)]
    audio, text = _flat_corpus(tmp_path, stems)
    inv = discover_corpus(audio, transcript_dir=text)
    assert inv.summary()["paired"] == 35
    assert inv.speakers == stems  # 35 speakers, not one "unknown"
    assert not any("one speaker" in w for w in inv.warnings)
    assert inv.speaker_from == "auto"


def test_speaker_rules_read_the_file_name(tmp_path):
    from vowelchemy.corpus import discover_corpus, speaker_from_name

    stems = ["S01_interview", "S01_wordlist", "S02_interview", "S03-reading"]
    audio, text = _flat_corpus(tmp_path, stems)
    assert discover_corpus(audio, transcript_dir=text).speakers == sorted(stems)
    assert discover_corpus(audio, transcript_dir=text, speaker_from="prefix").speakers == ["S01", "S02", "S03"]
    by_chars = discover_corpus(audio, transcript_dir=text, speaker_from="chars", speaker_chars=2)
    assert by_chars.speakers == ["S0"] and by_chars.speaker_chars == 2
    assert any("one speaker" in w for w in by_chars.warnings)
    # insisting on folders in a flat corpus is the old behaviour, now with a warning
    old = discover_corpus(audio, transcript_dir=text, speaker_from="folder")
    assert old.speakers == ["unknown"] and any("one speaker" in w for w in old.warnings)
    with pytest.raises(ValueError):
        discover_corpus(audio, speaker_from="nope")
    assert speaker_from_name("S01 interview", "prefix") == "S01"
    assert speaker_from_name("_odd", "prefix") == "_odd"  # never an empty speaker
    assert speaker_from_name("abc", "chars", 0) == "abc"


def test_speaker_folders_still_win_under_auto(tmp_path):
    from vowelchemy.corpus import discover_corpus

    for spk, stem in (("anna", "rec1"), ("anna", "rec2"), ("ben", "rec3")):
        (tmp_path / spk).mkdir(exist_ok=True)
        (tmp_path / spk / f"{stem}.wav").write_bytes(b"RIFF")
        (tmp_path / spk / f"{stem}.lab").write_text("hi")
    assert discover_corpus(tmp_path).speakers == ["anna", "ben"]
    assert discover_corpus(tmp_path, speaker_from="file").speakers == ["rec1", "rec2", "rec3"]


# --------------------------------------------------------------------------- #
# Transcripts named almost, but not exactly, like their recordings
# --------------------------------------------------------------------------- #
def _named(tmp_path, wavs, texts, ext=".TextGrid"):
    audio, text = tmp_path / "audio", tmp_path / "text"
    audio.mkdir()
    text.mkdir()
    for name in wavs:
        (audio / f"{name}.wav").write_bytes(b"RIFF")
    for name in texts:
        (text / f"{name}{ext}").write_text("x")
    return audio, text


def test_near_matching_names_are_paired(tmp_path):
    from vowelchemy.corpus import discover_corpus

    audio, text = _named(tmp_path, ["S01", "S02", "PREP-03", "S10"],
                         ["s01", "S02_anonymized", "prep_03", "transcript_S10"])
    inv = discover_corpus(audio, transcript_dir=text)
    assert inv.summary()["paired"] == 4 and inv.summary()["recordings"] == 4
    assert {i.stem for i in inv.items} == {"S01", "S02", "PREP-03", "S10"}  # recordings keep their names
    assert any("similar, not identical" in w for w in inv.warnings)
    assert inv.pairing_problem() is None


def test_ambiguous_near_matches_are_left_alone(tmp_path):
    from vowelchemy.corpus import discover_corpus

    # S1 must not swallow S10's transcript, and two candidates for one recording pair with neither.
    audio, text = _named(tmp_path, ["S1", "S2"], ["S10", "S2_a", "S2_b"], ext=".txt")
    inv = discover_corpus(audio, transcript_dir=text)
    assert inv.summary()["paired"] == 0
    assert "none share a file name" in inv.pairing_problem()


def test_pairing_problem_says_which_side_is_missing(tmp_path):
    from vowelchemy.corpus import discover_corpus

    audio, text = _named(tmp_path, ["A", "B"], [])
    msg = discover_corpus(audio, transcript_dir=text).pairing_problem()
    assert "2 recording(s)" in msg and "no transcripts" in msg and "A.wav" in msg
    assert "No .wav files" in discover_corpus(text, transcript_dir=text).pairing_problem()
    (text / "A.lab").write_text("hi")
    assert discover_corpus(audio, transcript_dir=text).pairing_problem() is None
