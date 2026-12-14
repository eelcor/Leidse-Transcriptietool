"""Terugval in de faster-whisper-backend: woordtijden en/of hotwords laten vallen.

Draait zonder model/GPU: een nepmodel bootst na dat faster-whisper LAZY decodeert, dus dat
de fout pas halverwege het itereren komt (en niet al bij de aanroep van transcribe()).
"""
import logging
import sys
from types import SimpleNamespace

import pytest

from worker.stt import faster_whisper_backend as fwb
from worker.stt.faster_whisper_backend import FasterWhisperBackend

# Zoals gezien bij faster-whisper 1.1.1 (find_alignment) op een lege uitlijning.
ALIGN_ERROR = IndexError(
    "boolean index did not match indexed array along axis 0; size of axis is 0 "
    "but size of corresponding boolean axis is 1"
)
HOTWORDS_ERROR = ValueError("maximum decoding length must be > 0")


class _FakeModel:
    """Levert twee segmenten; `fail(word_timestamps, hotwords)` bepaalt of er na het eerste
    segment een fout komt."""

    def __init__(self, fail=lambda wt, hw: None):
        self._fail = fail
        self.calls: list[tuple[bool, str | None]] = []

    def transcribe(self, wav_path, language, word_timestamps, vad_filter, hotwords):
        self.calls.append((word_timestamps, hotwords))
        return self._segments(word_timestamps, hotwords), SimpleNamespace()

    def _segments(self, word_timestamps, hotwords):
        def seg(start, end, text):
            words = [SimpleNamespace(word=text, start=start, end=end, probability=0.9)]
            return SimpleNamespace(start=start, end=end, text=text,
                                   words=words if word_timestamps else None)

        yield seg(0.0, 2.0, " een")
        exc = self._fail(word_timestamps, hotwords)
        if exc is not None:
            raise exc
        yield seg(2.0, 4.0, " twee")


def _run(model, word_timestamps=True, hotwords=None, on_segment=None):
    backend = FasterWhisperBackend("nep", "cpu", "int8")
    backend._model = model
    return backend.transcribe("x.wav", "nl", word_timestamps, hotwords=hotwords, on_segment=on_segment)


def _assert_complete(result, with_words: bool):
    """Elk segment precies één keer (geen resten van een afgebroken poging), met segmenttijden."""
    assert result.text == "een twee"
    assert [(s.start, s.end, s.text) for s in result.segments] == [(0.0, 2.0, "een"), (2.0, 4.0, "twee")]
    assert all(bool(s.words) is with_words for s in result.segments)


def test_no_error_keeps_word_timestamps_and_runs_once():
    model = _FakeModel()
    _assert_complete(_run(model, hotwords="Leiden"), with_words=True)
    assert model.calls == [(True, "Leiden")]


def test_alignment_error_retries_without_word_timestamps(caplog):
    model = _FakeModel(lambda wt, hw: ALIGN_ERROR if wt else None)
    with caplog.at_level(logging.WARNING, logger="transcribe.stt.faster_whisper"):
        result = _run(model)
    _assert_complete(result, with_words=False)
    assert model.calls == [(True, None), (False, None)]
    assert "woordtijden" in caplog.text


def test_alignment_error_keeps_hotwords():
    model = _FakeModel(lambda wt, hw: ALIGN_ERROR if wt else None)
    _assert_complete(_run(model, hotwords="Leiden"), with_words=False)
    assert model.calls == [(True, "Leiden"), (False, "Leiden")]


def test_hotwords_error_keeps_word_timestamps():
    model = _FakeModel(lambda wt, hw: HOTWORDS_ERROR if hw else None)
    _assert_complete(_run(model, hotwords="Leiden"), with_words=True)
    assert model.calls == [(True, "Leiden"), (True, None)]


def test_both_errors_hotwords_first():
    model = _FakeModel(lambda wt, hw: HOTWORDS_ERROR if hw else (ALIGN_ERROR if wt else None))
    _assert_complete(_run(model, hotwords="Leiden"), with_words=False)
    assert model.calls == [(True, "Leiden"), (True, None), (False, None)]


def test_both_errors_alignment_first():
    model = _FakeModel(lambda wt, hw: ALIGN_ERROR if wt else (HOTWORDS_ERROR if hw else None))
    _assert_complete(_run(model, hotwords="Leiden"), with_words=False)
    assert model.calls == [(True, "Leiden"), (False, "Leiden"), (False, None)]


def test_progress_restarts_on_retry():
    """De voortgang gaat eerlijk terug naar 0 i.p.v. te blijven hangen op de afgebroken poging."""
    seen: list[float] = []
    _run(_FakeModel(lambda wt, hw: ALIGN_ERROR if wt else None), on_segment=seen.append)
    assert seen == [2.0, 0.0, 2.0, 4.0]


def test_other_errors_are_not_hidden():
    oom = RuntimeError("CUDA failed with error out of memory")
    model = _FakeModel(lambda wt, hw: oom if wt else None)   # zou zonder woordtijden 'lukken'
    with pytest.raises(RuntimeError, match="out of memory"):
        _run(model)
    assert model.calls == [(True, None)]


def test_index_error_without_word_timestamps_is_raised():
    """Een IndexError die NIET van de woordtijden komt, blijft zichtbaar (en geeft geen lus)."""
    model = _FakeModel(lambda wt, hw: IndexError("iets anders"))
    with pytest.raises(IndexError, match="iets anders"):
        _run(model, hotwords="Leiden")
    assert model.calls == [(True, "Leiden"), (False, "Leiden"), (False, None)]


# --------------------------------------------------------------------------
# Lege uitlijning: alleen dát fragment verliest zijn woordtijden
# --------------------------------------------------------------------------
class _FakeCT2:
    """Nep-CTranslate2: `align` geeft per tekst een uitlijning; tekst [99] krijgt er geen."""

    def __init__(self):
        self.align_calls = 0

    def align(self, encoder_output, sot_sequence, text_tokens, num_frames, median_filter_width=7):
        self.align_calls += 1
        if encoder_output == "oom":
            raise RuntimeError("CUDA failed with error out of memory")
        return [
            SimpleNamespace(
                alignments=[] if t == [99] else [(i, i * 10) for i in range(len(t) + 1)],
                text_token_probs=[0.9] * len(t),
            )
            for t in text_tokens
        ]


class _FakeWhisperModel:
    """Nabootsing van WhisperModel; find_alignment heeft dezelfde opbouw als 1.1.1 t/m 1.2.1."""

    def __init__(self, *args, **kwargs):
        self.model = _FakeCT2()

    def find_alignment(self, tokenizer, text_tokens, encoder_output, num_frames, median_filter_width=7):
        results = self.model.align(encoder_output, tokenizer.sot_sequence, text_tokens, num_frames,
                                   median_filter_width=median_filter_width)
        out = []
        for result, tokens in zip(results, text_tokens):
            if not tokens:
                out.append([])
                continue
            if not result.alignments:
                raise ALIGN_ERROR
            out.append([SimpleNamespace(word=f" w{t}", start=0.0, end=0.2, probability=0.9) for t in tokens])
        return out

    def transcribe(self, wav_path, language, word_timestamps, vad_filter, hotwords):
        self.attempts = getattr(self, "attempts", 0) + 1
        return self._segments(word_timestamps), SimpleNamespace()

    def _segments(self, word_timestamps):
        for n, (tokens, frames) in enumerate(self.windows):
            words = self.find_alignment(TOKENIZER, [tokens], None, frames)[0] if word_timestamps else None
            yield SimpleNamespace(start=n * 30.0, end=n * 30.0 + 5, text=f" deel{n}", words=words)


TOKENIZER = SimpleNamespace(sot_sequence=[1])


def _load(monkeypatch, known=True):
    monkeypatch.setitem(sys.modules, "faster_whisper",
                        SimpleNamespace(WhisperModel=_FakeWhisperModel, __version__="9.9.9"))
    if known:
        monkeypatch.setattr(fwb, "_KNOWN_FIND_ALIGNMENT", fwb._fingerprint(_FakeWhisperModel.find_alignment))
    backend = FasterWhisperBackend("nep", "cpu", "int8")
    backend.load()
    return backend


def test_tiny_window_gets_no_words_and_skips_align(monkeypatch):
    # align() zelf niet aanroepen: CTranslate2 < 4.8.1 laat dan het hele proces crashen.
    model = _load(monkeypatch)._model
    assert model.find_alignment(TOKENIZER, [[1, 2]], None, 1) == [[]]
    assert model.model.align_calls == 0


def test_only_empty_fragment_in_batch_loses_words(monkeypatch):
    model = _load(monkeypatch)._model
    texts = [[1, 2], [99], [3]]
    out = model.find_alignment(TOKENIZER, texts, None, 3000)
    assert [len(words) for words in out] == [2, 0, 1]
    assert texts == [[1, 2], [99], [3]]      # invoer van de aanroeper blijft ongemoeid
    assert model.model.align_calls == 1


@pytest.mark.parametrize("windows, with_words", [
    ([([1], 3000), ([99], 3000), ([2], 3000)], [True, False, True]),   # midden in de opname
    ([([1], 3000), ([2], 3000), ([3], 1)], [True, True, False]),       # restvenster aan het eind
])
def test_rest_of_recording_keeps_words_without_second_run(monkeypatch, caplog, windows, with_words):
    backend = _load(monkeypatch)
    backend._model.windows = windows
    with caplog.at_level(logging.WARNING, logger="transcribe.stt.faster_whisper"):
        result = backend.transcribe("x.wav", "nl", True)
    assert [bool(s.words) for s in result.segments] == with_words
    assert result.text == "deel0 deel1 deel2"
    assert backend._model.attempts == 1
    assert caplog.text == ""


def test_other_align_errors_stay_visible(monkeypatch):
    model = _load(monkeypatch)._model
    with pytest.raises(RuntimeError, match="out of memory"):
        model.find_alignment(TOKENIZER, [[1]], "oom", 3000)


def test_changed_library_is_left_alone_with_warning(monkeypatch, caplog):
    with caplog.at_level(logging.WARNING, logger="transcribe.stt.faster_whisper"):
        backend = _load(monkeypatch, known=False)
    assert "9.9.9" in caplog.text and "find_alignment" in caplog.text
    assert "find_alignment" not in vars(backend._model)
    # Het vangnet blijft dan over: één keer opnieuw, zonder woordtijden.
    backend._model.windows = [([1], 3000), ([99], 3000)]
    result = backend.transcribe("x.wav", "nl", True)
    assert result.text == "deel0 deel1" and backend._model.attempts == 2


# --- Tegen de ECHTE faster-whisper-code (alleen waar die is geïnstalleerd; geen model/GPU) ---
def _real_model():
    fw = pytest.importorskip("faster_whisper")
    model = fw.WhisperModel.__new__(fw.WhisperModel)
    model.model, model.tokens_per_second, model.frames_per_second = _FakeCT2(), 50, 100
    tokenizer = SimpleNamespace(sot_sequence=[1], eot=100, split_to_word_tokens=lambda tokens: (
        [f" w{t}" for t in tokens], [[t] for t in tokens]))
    return model, tokenizer


def test_real_library_is_the_known_version():
    """Faalt na een upgrade die find_alignment wijzigt: kijk dan of onze aanpassing weg kan."""
    fw = pytest.importorskip("faster_whisper")
    assert fwb._fingerprint(fw.WhisperModel.find_alignment) == fwb._KNOWN_FIND_ALIGNMENT


def test_real_library_fails_without_and_works_with_our_patch():
    model, tokenizer = _real_model()
    with pytest.raises(IndexError):
        model.find_alignment(tokenizer, [[1, 2], [99], [3]], None, 3000)
    fwb._skip_empty_alignments(model)
    out = model.find_alignment(tokenizer, [[1, 2], [99], [3]], None, 3000)
    assert [[w["word"] for w in words] for words in out] == [[" w1", " w2"], [], [" w3"]]

    segments = [[{"seek": 0, "start": 0.0, "end": 1.0, "tokens": t}] for t in ([1, 2], [99], [3])]
    model.add_word_timestamps(segments, tokenizer, None, 3000, "", "", last_speech_timestamp=0.0)
    assert [len(s[0]["words"]) for s in segments] == [2, 0, 1]
