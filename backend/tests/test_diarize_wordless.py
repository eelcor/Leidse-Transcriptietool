"""Sprekerindeling als (sommige) segmenten geen woordtijden hebben: er mag geen tekst wegvallen."""
from app.diarize.merge import labeled_transcript, merge, pick_speaker_clips
from app.diarize.run import _flatten_words


def _w(start, end, text):
    return {"start": start, "end": end, "text": text, "probability": 0.9}


TURNS = [{"start": 0.0, "end": 5.0, "speaker": "S0"}, {"start": 5.0, "end": 10.0, "speaker": "S1"}]


def test_wordless_segment_in_between_keeps_text_and_speaker():
    segs = [
        {"start": 0.0, "end": 2.0, "text": "een twee", "words": [_w(0, 1, " een"), _w(1, 2, " twee")]},
        {"start": 2.0, "end": 4.0, "text": "zonder tijden"},
        {"start": 5.0, "end": 7.0, "text": "drie vier", "words": [_w(5, 6, " drie"), _w(6, 7, " vier")]},
    ]
    merged = merge(_flatten_words(segs), TURNS)["segments"]
    assert labeled_transcript(merged) == "SPREKER_A: een twee zonder tijden\nSPREKER_B: drie vier"


def test_wordless_tail_outside_turns_goes_to_previous_speaker():
    segs = [
        {"start": 5.0, "end": 7.0, "text": "drie", "words": [_w(5, 7, " drie")]},
        {"start": 30.0, "end": 60.0, "text": "restje"},
    ]
    merged = merge(_flatten_words(segs), TURNS)["segments"]
    assert labeled_transcript(merged) == "SPREKER_A: drie restje"
    # Het luisterfragment komt van echte woorden, niet van het (grove) segment in de stilte.
    assert pick_speaker_clips(merged) == {"SPREKER_A": [5.0, 7.0]}


def test_no_words_at_all_still_labels_per_segment():
    """Na de terugval zonder woordtijden: indelen op segmentniveau i.p.v. helemaal niet."""
    segs = [{"start": 0.0, "end": 4.0, "text": "hallo"}, {"start": 5.0, "end": 9.0, "text": "dag"}]
    merged = merge(_flatten_words(segs), TURNS)["segments"]
    assert labeled_transcript(merged) == "SPREKER_A: hallo\nSPREKER_B: dag"
    assert pick_speaker_clips(merged) == {"SPREKER_A": [0.0, 4.0], "SPREKER_B": [5.0, 9.0]}


def test_empty_segments_add_nothing():
    assert _flatten_words([{"start": 0.0, "end": 1.0, "text": "  "}]) == []
    assert _flatten_words(None) == []
