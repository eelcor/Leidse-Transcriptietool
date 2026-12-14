"""Opschoontaak: ook niet-afgeronde, mislukte en verweesde opnames verdwijnen na de bewaartermijn."""
import os
from datetime import datetime, timedelta, timezone

import pytest

pytestmark = pytest.mark.asyncio

# Woensdag 12:00 UTC; met 2 werkdagen ligt de grens op maandag 12:00 UTC.
NOW = datetime(2026, 12, 16, 12, 0, tzinfo=timezone.utc)
OLD = NOW - timedelta(days=2, minutes=1)
RECENT = NOW - timedelta(days=2) + timedelta(minutes=1)


async def _session(status, updated_at, expires_at=None, files=True):
    from app import storage
    from app.db import get_sessionmaker
    from app.models import Session
    from app.tokens import new_token

    sid = new_token()
    async with get_sessionmaker()() as db:
        db.add(Session(id=sid, status=status, language="nl", created_at=updated_at,
                       updated_at=updated_at, expires_at=expires_at))
        await db.commit()
    if files:
        storage.append_chunk(sid, b"audio")
    return sid


async def _exists(sid):
    from app import storage
    from app.db import get_sessionmaker
    from app.models import Session

    async with get_sessionmaker()() as db:
        row = await db.get(Session, sid) is not None
    return row, storage.session_dir(sid).exists()


@pytest.mark.parametrize("status", ["created", "failed"])
async def test_unfinished_session_removed_after_retention(client, status):
    from cleanup.cleanup import purge_expired

    old, recent = await _session(status, OLD), await _session(status, RECENT)
    await purge_expired(NOW)
    assert await _exists(old) == (False, False)
    assert await _exists(recent) == (True, True)


async def test_weekend_does_not_count(client):
    from cleanup.cleanup import purge_expired

    monday = datetime(2026, 12, 14, 12, 0, tzinfo=timezone.utc)
    friday = await _session("created", monday - timedelta(days=3))     # nog geen 2 werkdagen
    await purge_expired(monday)
    assert await _exists(friday) == (True, True)
    await purge_expired(monday + timedelta(days=1))
    assert await _exists(friday) == (False, False)


@pytest.mark.parametrize("status", ["queued", "transcribing"])
async def test_pending_work_is_kept(client, status):
    from cleanup.cleanup import purge_expired

    sid = await _session(status, NOW - timedelta(days=30))
    await purge_expired(NOW)
    assert await _exists(sid) == (True, True)


async def test_transcribed_follows_expires_at(client):
    from cleanup.cleanup import purge_expired

    gone = await _session("transcribed", OLD, expires_at=NOW - timedelta(minutes=1))
    kept = await _session("transcribed", OLD, expires_at=NOW + timedelta(minutes=1))
    await purge_expired(NOW)
    assert await _exists(gone) == (False, False)
    assert await _exists(kept) == (True, True)


async def test_orphan_dirs(client):
    from app import storage
    from cleanup.cleanup import purge_orphans

    def age(sid, when):
        for p in (storage.raw_audio_path(sid), storage.session_dir(sid)):
            os.utime(p, (when.timestamp(),) * 2)

    for sid in ("-wees-oud", "wees-nieuw"):
        storage.append_chunk(sid, b"audio")
    age("-wees-oud", OLD)
    age("wees-nieuw", RECENT)
    known = await _session("queued", NOW - timedelta(days=30))
    age(known, NOW - timedelta(days=30))

    await purge_orphans(NOW)
    assert not storage.session_dir("-wees-oud").exists()
    assert storage.session_dir("wees-nieuw").exists()
    assert await _exists(known) == (True, True)


async def test_dry_run_changes_nothing(client):
    from cleanup.cleanup import purge_expired

    sid = await _session("failed", OLD)
    assert await purge_expired(NOW, dry_run=True) >= 1
    assert await _exists(sid) == (True, True)


async def test_late_chunk_does_not_recreate_discarded_session(client):
    """Weggooien terwijl de laatste chunk nog binnenkomt: de map mag niet terugkomen."""
    from app import storage

    sid = (await client.post("/api/sessions", json={"language": "nl"})).json()["id"]
    await client.put(f"/api/sessions/{sid}/audio", content=b"eerste")

    async def body():
        yield b"late "
        assert (await client.delete(f"/api/sessions/{sid}")).status_code == 204
        yield b"chunk"

    r = await client.put(f"/api/sessions/{sid}/audio", content=body())
    assert r.status_code == 404
    assert not storage.session_dir(sid).exists()
