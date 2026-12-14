"""Na elke sprekertaak moet de diarize-worker zijn GPU-cache teruggeven: op de dev-server deelt hij
één kleine kaart met de STT-worker, die anders zonder geheugen komt te zitten."""
import sys
import types

import pytest

from app.diarize.base import DiarizeBackend
from app.diarize.pyannote_backend import PyannoteDiarizeBackend
from worker import diarize_worker


class _Backend(DiarizeBackend):
    name = "nep"

    def __init__(self, calls, release_error=None):
        self.calls, self.release_error = calls, release_error

    def load(self):
        pass

    def diarize(self, wav_path, min_speakers=None, max_speakers=None):
        return []

    def release_memory(self):
        self.calls.append("vrijgeven")
        if self.release_error:
            raise self.release_error


def _patch(monkeypatch, backend, calls, outcome):
    async def run(maker, session_id, diar_id, b):
        calls.append("taak")
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    async def report(diar_id):
        calls.append("verslag")

    monkeypatch.setattr(diarize_worker, "get_sessionmaker", lambda: None)
    monkeypatch.setattr(diarize_worker, "get_diarize_backend", lambda: backend)
    monkeypatch.setattr(diarize_worker, "run_diarization", run)
    monkeypatch.setattr(diarize_worker, "_enqueue_auto_report", report)


@pytest.mark.parametrize("outcome", ["ok", "failed"])
async def test_geheugen_vrij_na_elke_taak(monkeypatch, outcome):
    calls = []
    _patch(monkeypatch, _Backend(calls), calls, outcome)
    assert await diarize_worker.diarize_session({}, "s", "d") == outcome
    assert calls == ["taak", "vrijgeven", "verslag"]


async def test_geheugen_vrij_bij_onverwachte_fout(monkeypatch):
    calls = []
    _patch(monkeypatch, _Backend(calls), calls, RuntimeError("database weg"))
    with pytest.raises(RuntimeError, match="database weg"):
        await diarize_worker.diarize_session({}, "s", "d")
    assert calls == ["taak", "vrijgeven"]


async def test_mislukte_vrijgave_breekt_de_taak_niet(monkeypatch):
    calls = []
    _patch(monkeypatch, _Backend(calls, RuntimeError("cuda")), calls, "ok")
    assert await diarize_worker.diarize_session({}, "s", "d") == "ok"
    assert calls == ["taak", "vrijgeven", "verslag"]


@pytest.mark.parametrize("device, geladen, verwacht", [
    ("cuda", True, 1), ("cpu", True, 0), ("cuda", False, 0),
])
def test_pyannote_leegt_alleen_gpu_cache(monkeypatch, device, geladen, verwacht):
    calls = []
    torch = types.SimpleNamespace(cuda=types.SimpleNamespace(empty_cache=lambda: calls.append(1)))
    monkeypatch.setitem(sys.modules, "torch", torch)
    b = PyannoteDiarizeBackend("m", "", device)
    b._pipeline = object() if geladen else None
    b.release_memory()
    assert len(calls) == verwacht
    assert (b._pipeline is not None) == geladen   # het model blijft geladen
