"""Geplande opschoontaak: verwijdert verlopen sessies hard (bestanden + DB-rijen).

Drie soorten gegevens worden opgeruimd, alle met dezelfde bewaartermijn
(RETENTION_WORKDAYS werkdagen):

1. Verwerkte sessies: zodra `expires_at` voorbij is. Die datum is werkdag-bewust gezet
   toen de verwerking klaar was.
2. Niet-afgeronde (`created`) en mislukte (`failed`) sessies: die krijgen nooit een
   `expires_at`, dus hier telt de laatste activiteit (`updated_at`). Elke chunk van een
   lopende opname werkt `updated_at` bij, dus een opname die nog loopt blijft staan.
3. Sessiemappen zonder DB-rij (bv. door een mislukte verwijdering): op basis van de laatste
   wijziging in de map.

Sessies in de wachtrij of in verwerking (`queued`/`transcribing`) blijven staan: die worden
alsnog verwerkt en krijgen dan een `expires_at`.

Draait als aparte container in een lus (CLEANUP_INTERVAL_SECONDS). Eenmalig bekijken wat er
verwijderd zou worden, zonder iets te wijzigen:  python -m cleanup.cleanup --dry-run
"""
from __future__ import annotations

import asyncio
import logging
import sys
from datetime import datetime, timedelta, timezone

from sqlalchemy import select

from app.config import get_settings
from app.db import get_sessionmaker, init_db
from app.models import Session, SessionStatus
from app.workdays import compute_expires_at
from app import storage

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
log = logging.getLogger("transcribe.cleanup")

# Statussen die nooit een expires_at krijgen.
UNFINISHED = (SessionStatus.CREATED, SessionStatus.FAILED)


def _utc(dt: datetime) -> datetime:
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)  # SQLite geeft naïeve datums


async def purge_expired(now: datetime | None = None, dry_run: bool = False) -> int:
    """Verwijder verlopen, niet-afgeronde en mislukte sessies. Geeft het aantal terug."""
    now = now or datetime.now(timezone.utc)
    workdays = get_settings().retention_workdays
    async with get_sessionmaker()() as db:
        expired = list((await db.execute(
            select(Session).where(Session.expires_at.is_not(None), Session.expires_at <= now)
        )).scalars())
        # Grof filter in SQL (N werkdagen is minstens N kalenderdagen), werkdagen in Python.
        stale = [
            obj for obj in (await db.execute(
                select(Session).where(
                    Session.expires_at.is_(None),
                    Session.status.in_(UNFINISHED),
                    Session.updated_at <= now - timedelta(days=workdays),
                )
            )).scalars()
            if compute_expires_at(_utc(obj.updated_at), workdays) <= now
        ]
        if not dry_run:
            for obj in expired + stale:
                # Eerst bestanden (audio + wav), dan de DB-rij (reports cascade).
                storage.delete_session_files(obj.id)
                await db.delete(obj)
            if expired or stale:
                await db.commit()
    verb = "Zou verwijderen" if dry_run else "Opgeschoond"
    if expired:
        log.info("%s: %d verlopen sessie(s).", verb, len(expired))
    for status in UNFINISHED:
        n = sum(obj.status == status for obj in stale)
        if n:
            log.info("%s: %d sessie(s) met status '%s' zonder verloopdatum.", verb, n, status)
    return len(expired) + len(stale)


async def purge_orphans(now: datetime | None = None, dry_run: bool = False) -> int:
    """Verwijder sessiemappen waar geen DB-rij (meer) bij hoort. Geeft het aantal terug."""
    now = now or datetime.now(timezone.utc)
    workdays = get_settings().retention_workdays
    # Eerst de mappen, dan pas de DB: de rij bestaat altijd eerder dan de map, dus een sessie
    # die nu net wordt aangemaakt kan zo niet als wees worden gezien.
    dirs = storage.list_session_dirs()
    async with get_sessionmaker()() as db:
        known = set((await db.execute(select(Session.id))).scalars())
    orphans = [
        sid for sid, mtime in dirs.items()
        if sid not in known
        and compute_expires_at(datetime.fromtimestamp(mtime, timezone.utc), workdays) <= now
    ]
    if not dry_run:
        for sid in orphans:
            storage.delete_session_files(sid)
    if orphans:
        log.info("%s: %d map(pen) zonder sessie in de database.",
                 "Zou verwijderen" if dry_run else "Opgeschoond", len(orphans))
    return len(orphans)


async def run_once(dry_run: bool = False) -> int:
    return await purge_expired(dry_run=dry_run) + await purge_orphans(dry_run=dry_run)


async def main() -> None:
    if "--dry-run" in sys.argv[1:]:
        log.info("Proefronde: totaal %d, er is niets verwijderd.", await run_once(dry_run=True))
        return
    await init_db()
    interval = get_settings().cleanup_interval_seconds
    log.info("Cleanup-scheduler gestart (interval=%ss).", interval)
    while True:
        try:
            await run_once()
        except Exception:
            log.exception("Opschonen mislukt; probeer opnieuw bij de volgende ronde.")
        await asyncio.sleep(interval)


if __name__ == "__main__":
    asyncio.run(main())
