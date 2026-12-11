"""Hardware-recorder: sessies met een geldige X-Device-Token krijgen een eigen uploadlimiet.

Ruwe WAV van het apparaat is ~10× groter dan de Opus-opname van de browser, dus de
gewone MAX_UPLOAD_MB zou lange vergaderingen weigeren. Het apparaat gebruikt dezelfde
chunked route (POST /sessions, PUT /audio, POST /complete) als de browser.
"""
import pytest

pytestmark = pytest.mark.asyncio

TOKEN = "test-apparaat-token-0123456789"


@pytest.fixture
def settings_env(monkeypatch):
    """Zet env-vars en leeg de settings-cache, ook weer bij afloop."""
    from app.config import get_settings

    def apply(**env):
        for k, v in env.items():
            monkeypatch.setenv(k, str(v))
        get_settings.cache_clear()

    yield apply
    get_settings.cache_clear()


async def _put(client, sid, data):
    return await client.put(
        f"/api/sessions/{sid}/audio", content=data,
        headers={"content-type": "audio/wav", "x-filename": "000001.wav"},
    )


async def test_device_session_gets_device_limit(client, settings_env):
    # Gewone limiet 0 MB (alles te groot), apparaatlimiet 1 MB.
    settings_env(DEVICE_UPLOAD_TOKEN=TOKEN, MAX_UPLOAD_MB=0, DEVICE_MAX_UPLOAD_MB=1)

    r = await client.post("/api/sessions", json={"language": "nl"}, headers={"x-device-token": TOKEN})
    assert r.status_code == 200
    sid = r.json()["id"]

    r = await _put(client, sid, b"RIFF" + b"\x00" * 1000)
    assert r.status_code == 200, r.text

    r = await client.post(f"/api/sessions/{sid}/complete")
    assert r.status_code == 200
    assert r.json()["status"] == "queued"
    assert sid in client.enqueued["stt"]


async def test_browser_session_keeps_normal_limit(client, settings_env):
    settings_env(DEVICE_UPLOAD_TOKEN=TOKEN, MAX_UPLOAD_MB=0, DEVICE_MAX_UPLOAD_MB=1)

    r = await client.post("/api/sessions", json={"language": "nl"})   # geen token
    sid = r.json()["id"]
    r = await _put(client, sid, b"RIFF" + b"\x00" * 1000)
    assert r.status_code == 413


async def test_device_limit_is_enforced(client, settings_env):
    settings_env(DEVICE_UPLOAD_TOKEN=TOKEN, DEVICE_MAX_UPLOAD_MB=0)

    r = await client.post("/api/sessions", json={}, headers={"x-device-token": TOKEN})
    sid = r.json()["id"]
    r = await _put(client, sid, b"RIFF")
    assert r.status_code == 413


async def test_wrong_device_token_is_401(client, settings_env):
    settings_env(DEVICE_UPLOAD_TOKEN=TOKEN)
    r = await client.post("/api/sessions", json={}, headers={"x-device-token": "fout"})
    assert r.status_code == 401


async def test_device_token_without_server_token_is_401(client, settings_env):
    # Server heeft geen token ingesteld: een meegestuurde token mag nooit 'per ongeluk' kloppen.
    settings_env(DEVICE_UPLOAD_TOKEN="")
    r = await client.post("/api/sessions", json={}, headers={"x-device-token": ""})
    assert r.status_code == 401
