"""Versleutelde opnames van de recorder (*.wav.age): ontsleutelen bij /complete.

Vereist de age-CLI (≥ 1.3, zoals in Dockerfile.api); zonder wordt deze module overgeslagen.
"""
import shutil
import subprocess

import pytest

pytestmark = [
    pytest.mark.asyncio,
    pytest.mark.skipif(shutil.which("age") is None or shutil.which("age-keygen") is None,
                       reason="age-CLI (≥ 1.3) niet geïnstalleerd"),
]

TOKEN = "test-apparaat-token-0123456789"


def _wav(data: bytes) -> bytes:
    """WAV-header zoals de recorder hem schrijft: lengtes onbekend (0xFFFFFFFF)."""
    h = b"RIFF" + (0xFFFFFFFF).to_bytes(4, "little") + b"WAVEfmt "
    h += (16).to_bytes(4, "little") + (1).to_bytes(2, "little") + (2).to_bytes(2, "little")
    h += (16000).to_bytes(4, "little") + (64000).to_bytes(4, "little")
    h += (4).to_bytes(2, "little") + (16).to_bytes(2, "little")
    h += b"data" + (0xFFFFFFFF).to_bytes(4, "little")
    return h + data


@pytest.fixture
def sleutel(tmp_path, monkeypatch):
    from app.config import get_settings

    key = tmp_path / "recorder-age.key"
    subprocess.run(["age-keygen", "-pq", "-o", str(key)], check=True, capture_output=True)
    rec = subprocess.run(["age-keygen", "-y", str(key)], check=True, capture_output=True, text=True).stdout.strip()
    monkeypatch.setenv("DEVICE_UPLOAD_TOKEN", TOKEN)
    monkeypatch.setenv("DEVICE_AGE_IDENTITY", str(key))
    get_settings.cache_clear()
    yield rec
    get_settings.cache_clear()


def _versleutel(rec: str, data: bytes) -> bytes:
    return subprocess.run(["age", "-r", rec], input=data, check=True, capture_output=True).stdout


async def _upload(client, blob: bytes, naam="000001_20261211-101500.wav.age"):
    r = await client.post("/api/sessions", json={"language": "nl"}, headers={"x-device-token": TOKEN})
    sid = r.json()["id"]
    for i in range(0, len(blob), 300_000):
        r = await client.put(f"/api/sessions/{sid}/audio", content=blob[i:i + 300_000],
                             headers={"content-type": "application/octet-stream", "x-filename": naam})
        assert r.status_code == 200, r.text
    return sid, await client.post(f"/api/sessions/{sid}/complete")


async def test_publieke_sleutel(client, sleutel):
    r = await client.get("/api/device/age-recipient")
    assert r.status_code == 200
    j = r.json()
    assert j["recipient"] == sleutel and j["recipient"].startswith("age1pq1")
    assert len(j["fingerprint"]) == 12


async def test_geen_sleutel_geeft_404(client, monkeypatch):
    from app.config import get_settings

    monkeypatch.setenv("DEVICE_AGE_IDENTITY", "/bestaat/niet")
    get_settings.cache_clear()
    r = await client.get("/api/device/age-recipient")
    get_settings.cache_clear()
    assert r.status_code == 404


async def test_ontsleutelt_en_herstelt_header(client, sleutel):
    from app import storage

    audio = bytes(range(256)) * 1000 + b"xy"             # 256002 bytes: geen heel frame
    sid, r = await _upload(client, _versleutel(sleutel, _wav(audio)))
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "queued"
    assert sid in client.enqueued["stt"]
    w = storage.raw_audio_path(sid).read_bytes()
    assert w[:4] == b"RIFF" and len(w) == 44 + 256000
    assert int.from_bytes(w[40:44], "little") == 256000
    assert int.from_bytes(w[4:8], "little") == 256036
    assert w[44:] == audio[:256000]
    g = await client.get(f"/api/sessions/{sid}")
    assert g.status_code == 200


async def test_afgekapt_houdt_wat_klopt(client, sleutel):
    from app import storage

    audio = b"\x01\x02\x03\x04" * (3 * 65536 // 4)
    blob = _versleutel(sleutel, _wav(audio))
    sid, r = await _upload(client, blob[: len(blob) - 70_000])   # laatste blok(ken) weg
    assert r.status_code == 200, r.text
    w = storage.raw_audio_path(sid).read_bytes()
    assert 44 < len(w) < 44 + len(audio)
    assert int.from_bytes(w[40:44], "little") == len(w) - 44


async def test_verkeerde_sleutel_geeft_422(client, sleutel, tmp_path):
    ander = tmp_path / "ander.key"
    subprocess.run(["age-keygen", "-pq", "-o", str(ander)], check=True, capture_output=True)
    rec = subprocess.run(["age-keygen", "-y", str(ander)], check=True, capture_output=True, text=True).stdout.strip()
    sid, r = await _upload(client, _versleutel(rec, _wav(b"\x00" * 1000)))
    assert r.status_code == 422
    assert "niet voor deze server" in r.json()["detail"]
    assert sid not in client.enqueued["stt"]


async def test_browser_age_wordt_niet_ontsleuteld(client, sleutel):
    """Alleen apparaat-sessies worden ontsleuteld; een browser-upload blijft zoals hij is."""
    from app import storage

    blob = _versleutel(sleutel, _wav(b"\x00" * 1000))
    r = await client.post("/api/sessions", json={"language": "nl"})
    sid = r.json()["id"]
    await client.put(f"/api/sessions/{sid}/audio", content=blob, headers={"x-filename": "a.wav.age"})
    r = await client.post(f"/api/sessions/{sid}/complete")
    assert r.status_code == 200
    assert storage.raw_audio_path(sid).read_bytes() == blob
