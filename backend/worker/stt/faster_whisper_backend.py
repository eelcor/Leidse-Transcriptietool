"""faster-whisper backend (default voor snelle/CPU-vriendelijke start).

LET OP (uit BOUWPROMPT): Whisper is bewust NIET de kwaliteits-default vanwege
gedocumenteerde regressies in large-v3. Gebruik daarom large-v2 als STT_MODEL.
Op de krappe dev-GPU (P1000, 4GB) of CPU: STT_DEVICE=cpu, STT_COMPUTE_TYPE=int8.
"""
from __future__ import annotations

import hashlib
import inspect
import logging

from .base import Segment, STTBackend, TranscriptResult, Word

log = logging.getLogger("transcribe.stt.faster_whisper")


def _normalize_words(raw_words) -> list[Word]:
    """Zet faster-whisper's woordobjecten om naar het backend-agnostische Word-schema.

    Pure functie (duck-typed, geen faster-whisper-import) zodat ze zonder model/GPU te
    testen is. faster-whisper levert per woord `.word`, `.start`, `.end`, `.probability`;
    ontbrekende velden worden None. Woorden zonder tekst worden overgeslagen.
    """
    words: list[Word] = []
    for w in raw_words or []:
        text = getattr(w, "word", None)
        if text is None:
            continue
        words.append(
            Word(
                start=getattr(w, "start", None),
                end=getattr(w, "end", None),
                text=text,
                probability=getattr(w, "probability", None),
            )
        )
    return words


# Vingerafdruk van WhisperModel.find_alignment in faster-whisper 1.1.1 t/m 1.2.1 (identiek).
_KNOWN_FIND_ALIGNMENT = "f8ce7e5f8f7fd5c12809de5767fb0d5dd451a17898988268ffb92e088bb012dd"


def _fingerprint(func) -> str | None:
    try:
        return hashlib.sha256(inspect.getsource(func).encode()).hexdigest()
    except (OSError, TypeError):
        return None


class _Overlay:
    """Geeft de meegegeven attributen terug en voor al het andere die van `target`."""

    def __init__(self, target, **overrides):
        self.__dict__.update(overrides, _target=target)

    def __getattr__(self, name):
        return getattr(self._target, name)


def _skip_empty_alignments(model) -> None:
    """Laat een fragment zonder uitlijning alleen zijn eigen woordtijden verliezen.

    Zelfde gedrag als SYSTRAN/faster-whisper#1460, dat nog in geen release zit: geeft CTranslate2
    voor een tekst een lege uitlijning terug, dan krijgt die tekst een lege woordenlijst in plaats
    van een IndexError voor de hele opname. Dat gebeurt o.a. bij een restvenster van 10 ms aan het
    eind (een opname van 30,01 s). De tekst en segmenttijden van het fragment blijven bestaan.

    We draaien de originele find_alignment, maar maken teksten zonder uitlijning leeg zodra align()
    klaar is; voor een lege tekst geeft find_alignment zelf al [] terug. Dat leunt op de opbouw van
    die functie, dus bij een onbekende versie doen we niets en waarschuwen we.
    """
    original = type(model).find_alignment
    if _fingerprint(original) != _KNOWN_FIND_ALIGNMENT:
        import faster_whisper

        log.warning(
            "faster-whisper %s heeft een andere find_alignment dan de bekende versie; onze aanpassing "
            "voor lege uitlijningen staat UIT. Controleer of SYSTRAN/faster-whisper#1460 erin zit en "
            "verwijder dan _skip_empty_alignments.", getattr(faster_whisper, "__version__", "?"))
        return

    def find_alignment(tokenizer, text_tokens, encoder_output, num_frames, *args, **kwargs):
        if num_frames < 2:
            # Geen enkel encoder-frame: CTranslate2 vóór 4.8.1 laat hierop het proces crashen.
            return [[] for _ in text_tokens]
        tokens = list(text_tokens)

        def align(*align_args, **align_kwargs):
            results = model.model.align(*align_args, **align_kwargs)
            for i, result in enumerate(results):
                if not result.alignments:
                    tokens[i] = []
            return results

        overlay = _Overlay(model, model=_Overlay(model.model, align=align))
        return original(overlay, tokenizer, tokens, encoder_output, num_frames, *args, **kwargs)

    model.find_alignment = find_alignment


class FasterWhisperBackend(STTBackend):
    name = "faster_whisper"

    def __init__(self, model: str, device: str, compute_type: str):
        self._model_name = model
        self._device = device
        self._compute_type = compute_type
        self._model = None

    def load(self) -> None:
        if self._model is not None:
            return
        from faster_whisper import WhisperModel

        log.info("faster-whisper laden: model=%s device=%s compute=%s",
                 self._model_name, self._device, self._compute_type)
        try:
            self._model = WhisperModel(
                self._model_name, device=self._device, compute_type=self._compute_type
            )
        except Exception as exc:  # pragma: no cover - hardware-afhankelijk
            log.warning("Laden op device=%s mislukt (%s); val terug op CPU/int8.",
                        self._device, exc)
            self._model = WhisperModel(self._model_name, device="cpu", compute_type="int8")
        _skip_empty_alignments(self._model)

    def transcribe(self, wav_path: str, language: str, word_timestamps: bool,
                   hotwords: str | None = None, on_segment=None) -> TranscriptResult:
        self.load()

        def _run(hw: str | None, word_ts: bool) -> TranscriptResult:
            # hotwords = woordenlijst/jargon (glossary): stuurt de herkenning naar de juiste
            # schrijfwijze van namen/termen. faster-whisper 1.1+ ondersteunt dit rechtstreeks.
            segments_iter, _info = self._model.transcribe(
                wav_path,
                language=language or None,
                word_timestamps=word_ts,
                vad_filter=False,  # VAD gebeurt optioneel client-side; server houdt audio intact
                hotwords=(hw or None),
            )
            segments: list[Segment] = []
            texts: list[str] = []
            for seg in segments_iter:  # let op: decoding gebeurt LAZY tijdens dit itereren
                text = seg.text.strip()
                segments.append(Segment(
                    start=seg.start, end=seg.end, text=text,
                    words=_normalize_words(getattr(seg, "words", None)),
                ))
                texts.append(text)
                # Voortgang: meld de laatste eind-timestamp zodat de worker de voortgang bijwerkt.
                if on_segment is not None:
                    try:
                        on_segment(float(seg.end))
                    except Exception:
                        pass
            return TranscriptResult(text=" ".join(texts).strip(), segments=segments)

        # Elke poging begint met lege lijsten (geen dubbele segmenten) en laat hooguit één optie
        # vallen, dus dit eindigt na maximaal drie pogingen. De nieuwe poging start bewust BUITEN
        # het except-blok: dan is het GPU-geheugen van de mislukte poging al vrijgegeven.
        hw = hotwords or None
        word_ts = word_timestamps
        while True:
            try:
                return _run(hw, word_ts)
            except Exception as exc:
                if word_ts and isinstance(exc, IndexError):
                    # Vangnet: find_alignment klapt met een IndexError als align() niets teruggeeft.
                    # Normaal vangt _skip_empty_alignments dat per fragment af; lukt dat niet, dan
                    # liever een transcript met alleen segmenttijden dan geen transcript.
                    # Andere fouten (bv. GPU-geheugen) niet hier.
                    log.warning("STT met woordtijden mislukt (%s); opnieuw zonder woordtijden.", exc)
                    word_ts = False
                elif hw:
                    # Een glossary mag STT NOOIT breken (bv. te lange hotwords -> "maximum decoding
                    # length must be > 0"). Bij een fout mét hotwords: opnieuw zonder.
                    log.warning("STT met hotwords mislukt (%s); opnieuw zonder hotwords.", exc)
                    hw = None
                else:
                    raise
            # De voortgang begint opnieuw; meld dat, anders blijft de balk op de oude stand hangen.
            if on_segment is not None:
                try:
                    on_segment(0.0)
                except Exception:
                    pass
