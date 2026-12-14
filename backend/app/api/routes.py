"""Alle HTTP-endpoints.

Ontwerp-uitgangspunten:
- De sessie-id (hoge-entropie token) is de enige toegangssleutel; wie hem heeft,
  mag de data zien. Er is geen login (anoniem gebruik).
- Minimale logging; nooit transcript-inhoud loggen.
- Zware verwerking gaat via de wachtrij, niet in de request.
"""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import os
import re
import subprocess
import tempfile
from datetime import datetime, timezone

from fastapi import APIRouter, Depends, File, Form, HTTPException, Request, Response, UploadFile
from fastapi.responses import FileResponse, PlainTextResponse, StreamingResponse
from starlette.background import BackgroundTask
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from .. import device_crypto, prompts, queue, stats, storage
from ..config import get_settings
from ..db import get_db
from ..models import Diarization, DiarizationStatus, Report, ReportStatus, Session, SessionStatus
from ..workdays import compute_expires_at
from ..schemas import (
    ConvertRequest,
    CreateReportRequest,
    CreateSessionResponse,
    DiarizationOut,
    DiarizationSegmentOut,
    FeedbackRequest,
    RediarizeRequest,
    ReportOut,
    SegmentOut,
    SessionResultOut,
    SessionStatusOut,
    UpdateReportRequest,
)
from ..tokens import new_token

router = APIRouter(prefix="/api")


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _audio_format(filename: str | None, mime: str | None) -> str | None:
    """Korte, niet-herleidbare formaat-aanduiding (extensie of mime-subtype)."""
    if filename and "." in filename:
        ext = filename.rsplit(".", 1)[-1].lower()
        if 1 <= len(ext) <= 8 and ext.isalnum():
            return ext
    if mime and "/" in mime:
        return mime.split("/")[-1].split(";")[0][:8]
    return None


def _speaker_names_block(speaker_names: dict[str, str] | None) -> str | None:
    """Bouw een hardened 'Sprekers:'-context uit label->naam (alleen SPREKER_*-sleutels).

    Namen worden gesaneerd (nieuwe regels/afbakenings-tokens weg, lengte begrensd) zodat ze de
    context-afbakening (=== BEGIN/EINDE ===) niet kunnen breken. Gebruikt in SPEAKER_NAMES_MODE=direct.
    """
    if not speaker_names or not isinstance(speaker_names, dict):
        return None
    lines: list[str] = []
    for label, name in speaker_names.items():
        if not isinstance(label, str) or not label.startswith("SPREKER_"):
            continue
        clean = (name or "").replace("\n", " ").replace("\r", " ").replace("===", "").strip()[:80]
        if clean:
            lines.append(f"{label} = {clean}")
    if not lines:
        return None
    return "Sprekers (koppeling label → naam):\n" + "\n".join(lines)


def _maybe_create_diarization(
    db: AsyncSession, session_id: str, participants: int | None, now: datetime, requested: bool = True
) -> None:
    """Maak (bij ingeschakelde diarisatie én als deze opname erom vraagt) de diarizations-rij aan
    zodra de transcriptie wordt ingepland — met het gevraagde aantal sprekers. De diarize-worker
    vult 'm later. Geen rij -> de STT-worker slaat diarisatie voor deze sessie over.
    Standaard uit (DIARIZE_BACKEND=none) of `requested=False` -> geen rij, geen job, geen verschil."""
    s = get_settings()
    if s.diarize_backend == "none" or not requested:
        return
    n = participants if (isinstance(participants, int) and participants > 0) else None
    db.add(Diarization(
        id=new_token(),
        session_id=session_id,
        status=DiarizationStatus.QUEUED,
        backend=s.diarize_backend,
        model=s.diarize_model,
        min_speakers=n,
        max_speakers=n,
        created_at=now,
        updated_at=now,
    ))


def _fold_template(template: str | None, custom: str | None, context: str | None) -> tuple[str | None, str | None]:
    """Sjabloon met vragen -> 'beantwoord de vragen'-modus. Zet de vragenlijst-instructie als
    custom_prompt en prepend de vragen als DATA-blok in context (injectie-veilig, net als de
    sprekernamen). Geen sjabloon -> ongewijzigd. Migratie-vrij: alles landt in bestaande velden."""
    if not (template and template.strip()):
        return custom, context
    q_block = ("=== BEGIN VRAGEN (sjabloon, aangeleverd door de gebruiker) ===\n"
               + template.strip() + "\n=== EINDE VRAGEN ===")
    new_context = (q_block + "\n\n" + context).strip() if context else q_block
    return prompts.template_task(), new_context


def _fold_glossary(glossary: str | None, context: str | None) -> str | None:
    """Woordenlijst/jargon als TERMINOLOGIE-DATA-blok vóór in de context (voor de LLM-spelling)."""
    block = prompts.glossary_block(glossary)
    if not block:
        return context
    return (block + "\n\n" + context).strip() if context else block


def _fold_notes(notes: str | None, context: str | None) -> str | None:
    """Eigen aantekeningen van de notulist als DATA-blok vóór in de context. Sturen het verslag
    (belangrijke punten/namen/termen) en gelden als betrouwbare aanvullende bron; zie de
    basis-instructie. Migratie-vrij: landt in de bestaande context-kolom."""
    block = prompts.notes_block(notes)
    if not block:
        return context
    return (block + "\n\n" + context).strip() if context else block


def _clean_report_config(report: dict | None) -> dict | None:
    """Valideer/normaliseer een verslag-config voor auto-generatie na transcriptie.
    Geeft een schone dict terug, of None als er geen (geldig) verslag/glossary gevraagd is.

    Glossary landt op TWEE plekken (migratie-vrij): ingevouwen in `context` (terminologie voor de
    LLM) én als losse `glossary`-sleutel (rauwe termen, die de STT-worker als hotwords gebruikt)."""
    if not report or not isinstance(report, dict):
        return None
    kinds = report.get("kinds") or None
    custom = (report.get("custom_prompt") or "").strip() or None
    context = (report.get("context") or "").strip() or None
    template = (report.get("template") or "").strip() or None
    glossary = (report.get("glossary") or "").strip() or None
    if kinds:
        valid = set(prompts.SECTIONS.keys())
        kinds = [k for k in kinds if k in valid]
        if not kinds:
            kinds = None
    # Sjabloon vouwt in custom_prompt/context en vervangt het gewone verslag (kinds vervallen dan).
    if template:
        custom, context = _fold_template(template, custom, context)
        kinds = None
    if glossary:
        context = _fold_glossary(glossary, context)
    if not kinds and not custom and not glossary:
        return None
    # Eenvoudig taalniveau (B1): sentinel in kinds, alleen als er echt een verslag gevraagd is.
    if report.get("simple_language") and (kinds or custom):
        kinds = (kinds or []) + [prompts.B1_KIND]
    cfg: dict = {"kinds": kinds, "custom_prompt": custom, "context": context}
    if glossary:
        cfg["glossary"] = glossary   # rauw, los van de context-fold -> voor STT-hotwords
    return cfg


async def _get_session_or_404(db: AsyncSession, session_id: str, with_reports: bool = False) -> Session:
    stmt = select(Session).where(Session.id == session_id)
    if with_reports:
        stmt = stmt.options(selectinload(Session.reports))
    res = await db.execute(stmt)
    obj = res.scalar_one_or_none()
    if obj is None:
        # Zelfde melding voor 'bestaat niet' en 'verlopen' — geen informatielek.
        raise HTTPException(status_code=404, detail="Sessie niet gevonden of verlopen.")
    return obj


# --------------------------------------------------------------------------
# Config & prompts (voor de frontend)
# --------------------------------------------------------------------------
_STT_BACKEND_LABEL = {
    "faster_whisper": "faster-whisper",
    "canary": "NVIDIA Canary",
    "openai": "extern (OpenAI-compatibel)",
}


@router.get("/config")
async def get_config() -> dict:
    s = get_settings()
    backend_label = _STT_BACKEND_LABEL.get(s.stt_backend, s.stt_backend)
    stt_label = f"{backend_label} {s.stt_model}".strip() if s.stt_model else backend_label
    notice_text = _read_notice()
    return {
        "max_upload_mb": s.max_upload_mb,
        "retention_workdays": s.retention_workdays,
        "default_language": s.default_language,
        "word_timestamps": s.stt_word_timestamps,
        "audio_optimize_default": s.audio_optimize_default,
        # Model-namen komen uit de env (STT_BACKEND/STT_MODEL/LLM_MODEL) zodat de
        # frontend de werkelijke modellen toont i.p.v. hardcoded teksten.
        "stt_backend": s.stt_backend,
        "stt_model": s.stt_model,
        "stt_label": stt_label,
        "llm_model": s.llm_model,
        # Diarisatie: laat de frontend het "Sprekers"-blok tonen/verbergen (weg als 'none').
        "diarize_enabled": s.diarize_backend != "none",
        "speaker_names_mode": s.speaker_names_mode,
        # Consent-tekst (markdown) om vóór het opnemen te tonen/voorlezen; leeg -> geen consent-stap.
        "consent_text": _read_consent(),
        # Eenmalige aankondigings-/wijzigingsbanner; leeg -> geen banner. De versie is een korte
        # hash van de inhoud, zodat de frontend weet wanneer een nieuwe melding moet verschijnen.
        "notice_text": notice_text,
        "notice_version": _hash8(notice_text) if notice_text else "",
    }


def _read_consent() -> str:
    try:
        with open(get_settings().consent_file, encoding="utf-8") as f:
            return f.read().strip()
    except OSError:
        return ""


def _read_notice() -> str:
    try:
        with open(get_settings().notice_file, encoding="utf-8") as f:
            return f.read().strip()
    except OSError:
        return ""


def _hash8(text: str) -> str:
    """Korte, stabiele hash van de tekst — dient als banner-versie (wijzigt de tekst, dan de versie)."""
    return hashlib.sha1(text.encode("utf-8")).hexdigest()[:8]


def _glossary_name_from_filename(fn: str) -> str:
    base = fn.rsplit(".", 1)[0]
    base = re.sub(r"^\d+[-_]", "", base)   # leidend volgnummer (bv. '01-') weghalen
    return base.replace("-", " ").replace("_", " ").strip().capitalize()


@router.get("/glossaries")
async def get_glossaries() -> list[dict]:
    """Beschikbare woordenlijsten uit de glossary-map (plugin-structuur). Eén bestand per
    glossary (.txt/.md): bestandsnaam = naam (of eerste regel '# naam: ...'), inhoud = termen
    (lege regels en '#'-commentaar worden genegeerd). Zo kan elke organisatie eigen lijsten
    neerzetten zonder codewijziging (bind-mount de map)."""
    d = get_settings().glossary_dir
    out: list[dict] = []
    try:
        names = sorted(os.listdir(d))
    except OSError:
        return out
    for fn in names:
        if fn.startswith((".", "_")):   # _README.md e.d. overslaan
            continue
        if not fn.lower().endswith((".txt", ".md")):
            continue
        try:
            with open(os.path.join(d, fn), encoding="utf-8") as f:
                raw = f.read()
        except OSError:
            continue
        name = _glossary_name_from_filename(fn)
        # "always": deze lijst wordt altijd meegenomen (bv. algemene eigennamen) en gecombineerd
        # met een gekozen domeinlijst. Markeer met bestandsnaam '00…' of een '# altijd'-regel.
        always = fn.startswith("00")
        terms: list[str] = []
        for line in raw.splitlines():
            s = line.strip()
            if not s:
                continue
            m = re.match(r"#\s*naam:\s*(.+)$", s, re.IGNORECASE)
            if m:
                name = m.group(1).strip()
                continue
            if re.match(r"#\s*(altijd|always)\b", s, re.IGNORECASE):
                always = True
                continue
            if s.startswith("#"):
                continue
            terms.append(s)
        if terms:
            out.append({"name": name, "terms": "\n".join(terms), "always": always})
    return out


@router.get("/prompts")
async def get_prompts() -> dict:
    return {"sections": prompts.available_sections()}


@router.get("/stats")
async def get_stats(db: AsyncSession = Depends(get_db)) -> dict:
    """Publieke, volledig anonieme statistieken voor het dashboard."""
    return await stats.compute_stats(db)


@router.get("/wait")
async def get_wait(db: AsyncSession = Depends(get_db)) -> dict:
    """Actuele geschatte wachttijd (voor de statuspagina)."""
    return await stats.estimate_wait(db)


# --------------------------------------------------------------------------
# Sessie aanmaken + chunked upload
# --------------------------------------------------------------------------
def _is_device_request(request: Request) -> bool:
    """True als het verzoek een geldige X-Device-Token draagt (hardware-recorder).

    Geen header -> False (gewone browser-opname). Een header die niet klopt, of een
    token terwijl er op de server geen is ingesteld -> 401, zodat een verkeerd
    geconfigureerd apparaat niet stil terugvalt op de lage limiet. Bewust een eigen
    header i.p.v. Authorization: een front-proxy met Basic-auth zou die anders raken.
    """
    presented = request.headers.get("x-device-token")
    if presented is None:
        return False
    token = get_settings().device_upload_token
    if not token or not hmac.compare_digest(presented.encode(), token.encode()):
        raise HTTPException(status_code=401, detail="Ongeldige apparaat-token.")
    return True


def _max_upload_bytes_for(obj: Session) -> int:
    s = get_settings()
    return s.device_max_upload_bytes if obj.source == "device" else s.max_upload_bytes


@router.get("/device/age-recipient")
async def device_age_recipient() -> dict:
    """Publieke sleutel waarnaar de recorder opnames versleutelt, zodat deze server ze na een
    WiFi-upload kan ontsleutelen. Openbaar: het is een publieke sleutel. De app zet hem via USB
    op de recorder en toont de vingerafdruk (zelfde berekening als de recorder)."""
    r = device_crypto.recipient()
    if r is None:
        raise HTTPException(status_code=404, detail="Deze server ontvangt geen versleutelde opnames.")
    return {"recipient": r, "fingerprint": device_crypto.fingerprint(r)}


@router.post("/sessions", response_model=CreateSessionResponse)
async def create_session(request: Request, db: AsyncSession = Depends(get_db)) -> CreateSessionResponse:
    is_device = _is_device_request(request)
    body = {}
    try:
        body = await request.json()
    except Exception:
        pass
    s = get_settings()
    language = (body or {}).get("language") or s.default_language
    optimize = (body or {}).get("optimize")
    if optimize is None:
        optimize = s.audio_optimize_default
    auto_report = _clean_report_config((body or {}).get("report"))
    participants = (body or {}).get("participants")
    diarize_req = (body or {}).get("diarize")
    diarize_req = False if diarize_req is None else bool(diarize_req)   # standaard uit; per opname aan te zetten

    now = _now()
    obj = Session(
        id=new_token(),
        status=SessionStatus.CREATED,
        language=language,
        optimize_audio=bool(optimize),
        auto_report=auto_report,
        source="device" if is_device else "record",
        created_at=now,
        updated_at=now,
    )
    db.add(obj)
    # Diarisatie: rij aanmaken als deze opname erom vraagt (toggle) én de server 'm aan heeft.
    _maybe_create_diarization(db, obj.id, participants, now, diarize_req)
    await db.commit()
    return CreateSessionResponse(id=obj.id, status=obj.status)


@router.put("/sessions/{session_id}/audio")
async def upload_chunk(session_id: str, request: Request, db: AsyncSession = Depends(get_db)) -> dict:
    """Voeg een audio-chunk toe (robuuste chunked upload voor lange opnames)."""
    obj = await _get_session_or_404(db, session_id)
    if obj.status not in (SessionStatus.CREATED,):
        raise HTTPException(status_code=409, detail="Upload is al afgerond.")

    max_bytes = _max_upload_bytes_for(obj)
    data = await request.body()
    # Tijdens het ontvangen kan de sessie zijn weggegooid of afgerond. Opnieuw kijken, anders
    # maakt deze late chunk de verwijderde map weer aan en blijft de audio achter.
    status = (await db.execute(select(Session.status).where(Session.id == session_id))).scalar_one_or_none()
    if status is None:
        raise HTTPException(status_code=404, detail="Sessie niet gevonden of verlopen.")
    if status != SessionStatus.CREATED:
        raise HTTPException(status_code=409, detail="Upload is al afgerond.")
    current = storage.raw_audio_path(session_id)
    current_size = current.stat().st_size if current.exists() else 0
    if current_size + len(data) > max_bytes:
        raise HTTPException(status_code=413, detail="Maximale bestandsgrootte overschreden.")

    new_size = storage.append_chunk(session_id, data)
    # Onthoud mime/filename van de eerste chunk als meegegeven.
    if obj.audio_mime is None:
        obj.audio_mime = request.headers.get("content-type")
    fname = request.headers.get("x-filename")
    if fname and obj.audio_filename is None:
        obj.audio_filename = fname
    obj.updated_at = _now()
    await db.commit()
    return {"received_bytes": new_size}


@router.post("/sessions/{session_id}/complete")
async def complete_upload(session_id: str, db: AsyncSession = Depends(get_db)) -> SessionStatusOut:
    """Rond de chunked upload af en zet de transcriptie-job op de wachtrij."""
    obj = await _get_session_or_404(db, session_id)
    if obj.status != SessionStatus.CREATED:
        # Idempotent: al afgerond -> gewoon status teruggeven.
        return _status_out(obj, await _session_queue_position(db, obj))

    raw = storage.raw_audio_path(session_id)
    if not raw.exists() or raw.stat().st_size == 0:
        raise HTTPException(status_code=400, detail="Geen audio ontvangen.")

    # Versleutelde opname van de recorder (*.wav.age): hier ontsleutelen, zodat de rest van de
    # keten (worker, afspelen, download) gewoon de WAV ziet. Alleen voor apparaat-sessies.
    if obj.source == "device" and device_crypto.is_age(raw):
        dec = raw.with_name("raw.dec")
        try:
            res = await asyncio.to_thread(device_crypto.decrypt_wav, raw, dec)
        except device_crypto.DecryptError as e:
            raise HTTPException(status_code=422, detail=str(e))
        os.replace(dec, raw)
        if obj.audio_filename and obj.audio_filename.endswith(".age"):
            obj.audio_filename = obj.audio_filename[: -len(".age")]
        obj.audio_mime = "audio/wav"
        if res.truncated:
            print(f"[device] {session_id}: opname was afgekapt, {res.bytes} bytes behouden", flush=True)

    obj.audio_path = str(raw)
    obj.audio_bytes = raw.stat().st_size
    obj.audio_format = _audio_format(obj.audio_filename, obj.audio_mime)
    obj.status = SessionStatus.QUEUED
    obj.updated_at = _now()
    await stats.record_event(
        db, "created", source=obj.source or "record", audio_format=obj.audio_format,
        audio_bytes=obj.audio_bytes, language=obj.language,
        report_mode=stats.report_mode(obj.auto_report),
    )
    await db.commit()

    await queue.enqueue_transcription(session_id)
    return _status_out(obj, await _session_queue_position(db, obj))


# --------------------------------------------------------------------------
# Single-shot upload van een bestaand bestand
# --------------------------------------------------------------------------
@router.post("/upload", response_model=CreateSessionResponse)
async def upload_file(
    file: UploadFile,
    language: str | None = None,
    optimize: bool | None = None,
    report: str | None = None,
    participants: int | None = None,
    diarize: bool = False,
    db: AsyncSession = Depends(get_db),
) -> CreateSessionResponse:
    s = get_settings()
    now = _now()
    auto_report = None
    if report:
        try:
            auto_report = _clean_report_config(json.loads(report))
        except (ValueError, TypeError):
            auto_report = None
    obj = Session(
        id=new_token(),
        status=SessionStatus.CREATED,
        language=language or s.default_language,
        optimize_audio=s.audio_optimize_default if optimize is None else bool(optimize),
        auto_report=auto_report,
        source="upload",
        audio_format=_audio_format(file.filename, file.content_type),
        audio_filename=file.filename,
        audio_mime=file.content_type,
        created_at=now,
        updated_at=now,
    )
    db.add(obj)
    await db.commit()

    storage.ensure_session_dir(obj.id)
    written = 0
    with open(storage.raw_audio_path(obj.id), "wb") as out:
        while True:
            chunk = await file.read(1024 * 1024)
            if not chunk:
                break
            written += len(chunk)
            if written > s.max_upload_bytes:
                storage.delete_session_files(obj.id)
                await db.delete(obj)
                await db.commit()
                raise HTTPException(status_code=413, detail="Maximale bestandsgrootte overschreden.")
            out.write(chunk)

    if written == 0:
        raise HTTPException(status_code=400, detail="Leeg bestand.")

    obj.audio_path = str(storage.raw_audio_path(obj.id))
    obj.audio_bytes = written
    obj.status = SessionStatus.QUEUED
    obj.updated_at = _now()
    await stats.record_event(
        db, "created", source="upload", audio_format=obj.audio_format,
        audio_bytes=written, language=obj.language,
        report_mode=stats.report_mode(obj.auto_report),
    )
    _maybe_create_diarization(db, obj.id, participants, _now(), diarize)
    await db.commit()

    await queue.enqueue_transcription(obj.id)
    return CreateSessionResponse(id=obj.id, status=obj.status)


# Formaten die we via pandoc (al aanwezig voor de Word-export) naar tekst kunnen lezen.
_PANDOC_TEXT_EXT = {"docx", "odt", "rtf", "doc", "html", "htm", "epub"}


async def _extract_text_from_upload(filename: str | None, raw: bytes) -> str:
    """Lees een geüpload document naar platte tekst/markdown. .txt/.md (en onbekend) direct als
    tekst; .docx/.rtf/.odt/... via pandoc. Geen nieuwe dependency (pandoc draait al)."""
    ext = ""
    if filename and "." in filename:
        ext = filename.rsplit(".", 1)[-1].lower()
    if ext in _PANDOC_TEXT_EXT:
        fd, in_path = tempfile.mkstemp(suffix="." + ext)
        try:
            with os.fdopen(fd, "wb") as f:
                f.write(raw)

            def _convert() -> subprocess.CompletedProcess:
                return subprocess.run(
                    ["pandoc", in_path, "-t", "markdown-raw_html", "--wrap=none"],
                    capture_output=True, text=True,
                )

            proc = await asyncio.to_thread(_convert)
        finally:
            try:
                os.remove(in_path)
            except OSError:
                pass
        if proc.returncode != 0:
            raise HTTPException(status_code=422, detail="Kon dit documentbestand niet lezen.")
        return proc.stdout.strip()
    # Platte tekst/markdown of onbekend: tolerant decoderen.
    for enc in ("utf-8", "utf-8-sig", "latin-1"):
        try:
            return raw.decode(enc).strip()
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="replace").strip()


@router.post("/sessions/text", response_model=CreateSessionResponse)
async def create_text_session(
    file: UploadFile | None = File(default=None),
    text: str | None = Form(default=None),
    language: str | None = Form(default=None),
    report: str | None = Form(default=None),
    source_kind: str = Form(default="notes"),
    db: AsyncSession = Depends(get_db),
) -> CreateSessionResponse:
    """Maak een sessie van AANGELEVERDE TEKST (aantekeningen of een bestaand transcript) — zonder
    audio/STT. De tekst wordt de 'bron' en er wordt meteen een verslag ingepland. Bron: een geüpload
    bestand (.txt/.md/.docx/.rtf/.odt) óf geplakte tekst. `source_kind` stuurt de prompt-framing:
    'notes' = aantekeningen (structureren, niets verzinnen), 'transcript' = woordelijk transcript."""
    s = get_settings()
    src = source_kind if source_kind in ("notes", "transcript") else "notes"

    # Brontekst: geüpload bestand heeft voorrang, anders het tekstveld.
    body_text = ""
    if file is not None:
        raw = await file.read()
        if len(raw) > s.max_upload_bytes:
            raise HTTPException(status_code=413, detail="Maximale bestandsgrootte overschreden.")
        body_text = await _extract_text_from_upload(file.filename, raw)
    elif text:
        body_text = text
    body_text = (body_text or "").strip()
    if not body_text:
        raise HTTPException(status_code=422, detail="Geen tekst gevonden om te verwerken.")
    if len(body_text) > 1_000_000:  # ruime veiligheidsgrens (context is 256K tokens)
        body_text = body_text[:1_000_000]

    auto_report = None
    if report:
        try:
            auto_report = _clean_report_config(json.loads(report))
        except (ValueError, TypeError):
            auto_report = None
    # Tweetraps-flow: standaard GEEN automatisch verslag. De aangeleverde tekst is stap 1 (het
    # 'transcript'); het verslag maak je in stap 2 op het resultaatscherm.

    now = _now()
    obj = Session(
        id=new_token(),
        status=SessionStatus.TRANSCRIBED,   # geen STT: de aangeleverde tekst ís de bron
        language=language or s.default_language,
        optimize_audio=False,
        auto_report=auto_report,
        source=src,                         # 'notes' | 'transcript' -> stuurt prompt-framing
        transcript=body_text,
        created_at=now,
        processing_started_at=now,
        processing_finished_at=now,
        expires_at=compute_expires_at(now, s.retention_workdays),
        updated_at=now,
    )
    db.add(obj)
    # Alleen een verslag inplannen als de caller er expliciet om vroeg (kinds/custom_prompt).
    auto_report_id = None
    if auto_report and (auto_report.get("kinds") or auto_report.get("custom_prompt")):
        auto_report_id = new_token()
        db.add(Report(
            id=auto_report_id, session_id=obj.id,
            kinds=auto_report.get("kinds"), custom_prompt=auto_report.get("custom_prompt"),
            context=auto_report.get("context"), status=ReportStatus.QUEUED,
            created_at=now, updated_at=now,
        ))
    await stats.record_event(
        db, "transcribed", source=src, language=obj.language,
        words=len(body_text.split()), report_mode=stats.report_mode(auto_report),
    )
    await db.commit()
    if auto_report_id:
        await queue.enqueue_report(auto_report_id)
    return CreateSessionResponse(id=obj.id, status=obj.status)


@router.post("/extract-text")
async def extract_text(file: UploadFile = File(...)) -> dict:
    """Stateless: lees een geüpload tekst-/documentbestand (.txt/.md/.docx/.rtf/.odt) naar platte
    tekst. Voor het invullen van een vragen-sjabloon in de browser; niets opgeslagen."""
    raw = await file.read()
    if len(raw) > get_settings().max_upload_bytes:
        raise HTTPException(status_code=413, detail="Bestand te groot.")
    text = await _extract_text_from_upload(file.filename, raw)
    if not text.strip():
        raise HTTPException(status_code=422, detail="Geen tekst gevonden in het bestand.")
    return {"text": text}


# --------------------------------------------------------------------------
# Status & resultaat ophalen
# --------------------------------------------------------------------------
async def _session_queue_position(db: AsyncSession, obj: Session) -> int | None:
    """1-geïndexeerde plek in de transcriptie-wachtrij (aantal 'queued' sessies dat
    niet later is aangemaakt). Alleen zinvol als de sessie zelf 'queued' is."""
    if obj.status != SessionStatus.QUEUED:
        return None
    n = (
        await db.execute(
            select(func.count()).select_from(Session).where(
                Session.status == SessionStatus.QUEUED,
                Session.created_at <= obj.created_at,
            )
        )
    ).scalar_one()
    return int(n)


async def _report_queue_position(db: AsyncSession, r: Report) -> int | None:
    """1-geïndexeerde plek in de verslag-wachtrij. Alleen zinvol als het verslag 'queued' is."""
    if r.status != ReportStatus.QUEUED:
        return None
    n = (
        await db.execute(
            select(func.count()).select_from(Report).where(
                Report.status == ReportStatus.QUEUED,
                Report.created_at <= r.created_at,
            )
        )
    ).scalar_one()
    return int(n)


def _status_out(obj: Session, queue_position: int | None = None,
                progress: float | None = None) -> SessionStatusOut:
    return SessionStatusOut(
        id=obj.id,
        status=obj.status,
        language=obj.language,
        error=obj.error,
        created_at=obj.created_at,
        processing_finished_at=obj.processing_finished_at,
        expires_at=obj.expires_at,
        has_transcript=bool(obj.transcript),
        queue_position=queue_position,
        progress=progress,
    )


async def _read_progress(session_id: str) -> float | None:
    """Transcriptie-voortgang (0..1) die de STT-worker in Redis schrijft. None als er niets staat."""
    try:
        pool = await queue.get_pool()
        v = await pool.get(f"stt:progress:{session_id}")
    except Exception:
        return None
    if v is None:
        return None
    try:
        return float(v.decode() if isinstance(v, (bytes, bytearray)) else v)
    except (ValueError, AttributeError):
        return None


@router.get("/sessions/{session_id}/status", response_model=SessionStatusOut)
async def get_status(session_id: str, db: AsyncSession = Depends(get_db)) -> SessionStatusOut:
    obj = await _get_session_or_404(db, session_id)
    progress = await _read_progress(session_id) if obj.status == SessionStatus.TRANSCRIBING else None
    return _status_out(obj, await _session_queue_position(db, obj), progress)


def _diarization_out(diar: Diarization) -> DiarizationOut:
    """Diarisatie voor de frontend: status + sprekerlabels (op eerste spreekmoment) +
    de hersneden, gelabelde segments (zonder de zware 'words')."""
    speakers: list[str] = []
    segments: list[DiarizationSegmentOut] = []
    for seg in (diar.payload or {}).get("segments", []):
        spk = seg.get("speaker")
        if spk and spk not in speakers:
            speakers.append(spk)
        segments.append(DiarizationSegmentOut(
            start=seg.get("start"), end=seg.get("end"),
            speaker=spk, text=seg.get("text", ""),
        ))
    return DiarizationOut(
        status=diar.status, num_speakers=diar.num_speakers,
        speakers=speakers, segments=segments,
        clips=(diar.payload or {}).get("clips") or {},
    )


@router.get("/sessions/{session_id}", response_model=SessionResultOut)
async def get_result(session_id: str, db: AsyncSession = Depends(get_db)) -> SessionResultOut:
    obj = await _get_session_or_404(db, session_id, with_reports=True)
    segments = None
    if obj.segments:
        # Woord-timestamps (indien aanwezig) blijven server-side; de API geeft {start,end,text}.
        segments = [SegmentOut(start=s.get("start"), end=s.get("end"), text=s.get("text", "")) for s in obj.segments]
    # Laatste diarisatie(-poging) voor deze sessie meesturen (None als er geen is).
    diar = (await db.execute(
        select(Diarization).where(Diarization.session_id == session_id)
        .order_by(Diarization.created_at.desc())
    )).scalars().first()
    return SessionResultOut(
        id=obj.id,
        status=obj.status,
        language=obj.language,
        error=obj.error,
        transcript=obj.transcript,
        segments=segments,
        processing_finished_at=obj.processing_finished_at,
        expires_at=obj.expires_at,
        reports=[
            _report_out(r, await _report_queue_position(db, r))
            for r in sorted(obj.reports, key=lambda r: r.created_at)
        ],
        diarization=_diarization_out(diar) if diar else None,
    )


@router.delete("/sessions/{session_id}", status_code=204)
async def delete_session(session_id: str, db: AsyncSession = Depends(get_db)) -> Response:
    """Verwijder een sessie direct (bestanden + DB-rij). Voor 'weggooien' bij het
    opnemen én als directe privacy-verwijdering door de gebruiker."""
    obj = await _get_session_or_404(db, session_id)
    storage.delete_session_files(session_id)
    await db.delete(obj)
    await db.commit()
    return Response(status_code=204)


@router.post("/sessions/{session_id}/rediarize", response_model=DiarizationOut)
async def rediarize(session_id: str, req: RediarizeRequest, db: AsyncSession = Depends(get_db)) -> DiarizationOut:
    """'Opnieuw indelen': draai ALLEEN de diarisatie + merge opnieuw op het bestaande transcript
    en de bewaarde audio (geen nieuwe STT, geen verslag). Maakt een nieuwe diarizations-rij en
    plant een diarize-job in; de frontend volgt de status via GET /sessions/{id}."""
    obj = await _get_session_or_404(db, session_id)
    if not obj.transcript:
        raise HTTPException(status_code=409, detail="Transcript nog niet beschikbaar.")
    s = get_settings()
    if s.diarize_backend == "none":
        raise HTTPException(status_code=409, detail="Sprekersherkenning staat uit.")
    n = req.participants if (isinstance(req.participants, int) and req.participants > 0) else None
    now = _now()
    diar = Diarization(
        id=new_token(), session_id=session_id, status=DiarizationStatus.QUEUED,
        backend=s.diarize_backend, model=s.diarize_model,
        min_speakers=n, max_speakers=n, created_at=now, updated_at=now,
    )
    db.add(diar)
    await db.commit()
    await queue.enqueue_diarization(session_id, diar.id)
    return _diarization_out(diar)


@router.get("/sessions/{session_id}/events")
async def session_events(session_id: str, request: Request, db: AsyncSession = Depends(get_db)):
    """Server-Sent Events: push statusupdates tot een terminale status bereikt is."""
    await _get_session_or_404(db, session_id)  # bestaanscheck

    async def gen():
        last = None
        # Eigen sessie per iteratie zodat we verse data zien.
        from ..db import get_sessionmaker
        maker = get_sessionmaker()
        while True:
            if await request.is_disconnected():
                break
            async with maker() as s:
                res = await s.execute(select(Session).where(Session.id == session_id))
                obj = res.scalar_one_or_none()
            if obj is None:
                yield f"event: gone\ndata: {json.dumps({'id': session_id})}\n\n"
                break
            async with maker() as s:
                pos = await _session_queue_position(s, obj)
            prog = await _read_progress(session_id) if obj.status == SessionStatus.TRANSCRIBING else None
            payload = json.dumps(_status_out(obj, pos, prog).model_dump(mode="json"))
            if payload != last:
                yield f"data: {payload}\n\n"
                last = payload
            if obj.status in SessionStatus.TERMINAL:
                break
            await asyncio.sleep(1.5)

    headers = {"Cache-Control": "no-cache", "X-Accel-Buffering": "no"}
    return StreamingResponse(gen(), media_type="text/event-stream", headers=headers)


# --------------------------------------------------------------------------
# Downloads
# --------------------------------------------------------------------------
@router.get("/sessions/{session_id}/audio")
async def download_audio(session_id: str, db: AsyncSession = Depends(get_db)):
    """Download het (originele) geüploade/opgenomen audiobestand."""
    obj = await _get_session_or_404(db, session_id)
    raw = storage.raw_audio_path(session_id)
    if not raw.exists():
        raise HTTPException(status_code=404, detail="Audio niet (meer) beschikbaar.")
    filename = obj.audio_filename or f"audio-{session_id[:8]}"
    await stats.record_event(db, "download", download_kind="audio")
    await db.commit()
    return FileResponse(
        str(raw),
        media_type=obj.audio_mime or "application/octet-stream",
        filename=filename,
    )


@router.get("/sessions/{session_id}/transcript.txt", response_class=PlainTextResponse)
async def download_transcript(session_id: str, db: AsyncSession = Depends(get_db)) -> Response:
    obj = await _get_session_or_404(db, session_id)
    if not obj.transcript:
        raise HTTPException(status_code=404, detail="Nog geen transcript.")
    await stats.record_event(db, "download", download_kind="transcript")
    await db.commit()
    return PlainTextResponse(
        obj.transcript,
        headers={"Content-Disposition": f'attachment; filename="transcript-{session_id[:8]}.txt"'},
    )


# --------------------------------------------------------------------------
# Verslagen (LLM)
# --------------------------------------------------------------------------
def _report_out(r: Report, queue_position: int | None = None) -> ReportOut:
    return ReportOut(
        id=r.id,
        status=r.status,
        kinds=r.kinds,
        custom_prompt=r.custom_prompt,
        content=r.content,
        error=r.error,
        created_at=r.created_at,
        queue_position=queue_position,
    )


@router.post("/sessions/{session_id}/reports", response_model=ReportOut)
async def create_report(
    session_id: str,
    req: CreateReportRequest,
    db: AsyncSession = Depends(get_db),
) -> ReportOut:
    obj = await _get_session_or_404(db, session_id)
    if not obj.transcript:
        raise HTTPException(status_code=409, detail="Transcript nog niet beschikbaar.")
    template = (req.template or "").strip() or None
    if not req.kinds and not req.custom_prompt and not template:
        raise HTTPException(status_code=422, detail="Geef 'kinds', 'custom_prompt' of 'template' op.")

    valid = set(prompts.SECTIONS.keys())
    if req.kinds and not set(req.kinds).issubset(valid):
        raise HTTPException(status_code=422, detail="Onbekende sectie(s) opgegeven.")

    # Sprekersnamen: per-verslag opt-in. Worden ze meegestuurd, dan vouwen we ze in — óók als de
    # server op 'placeholder' staat. Bewuste keuze: de gebruiker kiest dan expliciet dat de namen in
    # DIT verslag (en dus in de DB) komen. De frontend stuurt ze alleen als de 'namen in verslag'-
    # toggle aan staat; zonder toggle blijft alles anoniem (labels in DB, namen enkel client-side).
    context = req.context
    names_block = _speaker_names_block(req.speaker_names)
    if names_block:
        context = (names_block + "\n\n" + (context or "")).strip()

    # Sjabloon met vragen -> vervangt het verslag (kinds vervallen); vragen als DATA-blok in context.
    kinds = req.kinds
    custom_prompt = req.custom_prompt
    if template:
        custom_prompt, context = _fold_template(template, custom_prompt, context)
        kinds = None
    # Woordenlijst/jargon -> terminologie-DATA-blok in context (juiste spelling in het verslag).
    if (req.glossary or "").strip():
        context = _fold_glossary(req.glossary, context)
    # Eigen aantekeningen van de notulist -> DATA-blok in context (stuurt het verslag + aanvullende bron).
    if (req.notes or "").strip():
        context = _fold_notes(req.notes, context)

    # Eenvoudig taalniveau (B1): migratie-vrij als sentinel in kinds; de worker haalt 'm er weer uit.
    if req.simple_language:
        kinds = (kinds or []) + [prompts.B1_KIND]

    now = _now()
    report = Report(
        id=new_token(),
        session_id=session_id,
        kinds=kinds,
        custom_prompt=custom_prompt,
        context=context,
        status=ReportStatus.QUEUED,
        created_at=now,
        updated_at=now,
    )
    db.add(report)
    await db.commit()

    await queue.enqueue_report(report.id)
    return _report_out(report)


@router.post("/sessions/{session_id}/feedback")
async def submit_feedback(
    session_id: str, req: FeedbackRequest, db: AsyncSession = Depends(get_db)
) -> dict:
    """Anonieme tevredenheidsscore (1–5 sterren). Slaat alleen de score op, geen inhoud."""
    await _get_session_or_404(db, session_id)  # sessie moet bestaan
    if not (1 <= req.stars <= 5):
        raise HTTPException(status_code=422, detail="stars moet 1..5 zijn.")
    target = req.target if req.target in ("transcript", "verslag") else "resultaat"
    await stats.record_event(db, "feedback", stars=req.stars, target=target)
    await db.commit()
    return {"ok": True}


@router.get("/sessions/{session_id}/reports/{report_id}", response_model=ReportOut)
async def get_report(session_id: str, report_id: str, db: AsyncSession = Depends(get_db)) -> ReportOut:
    res = await db.execute(
        select(Report).where(Report.id == report_id, Report.session_id == session_id)
    )
    r = res.scalar_one_or_none()
    if r is None:
        raise HTTPException(status_code=404, detail="Verslag niet gevonden.")
    return _report_out(r, await _report_queue_position(db, r))


@router.patch("/sessions/{session_id}/reports/{report_id}", response_model=ReportOut)
async def update_report(
    session_id: str, report_id: str, req: UpdateReportRequest, db: AsyncSession = Depends(get_db)
) -> ReportOut:
    """Bewerk de tekst van een afgerond verslag (handmatige correctie in de app)."""
    res = await db.execute(
        select(Report).where(Report.id == report_id, Report.session_id == session_id)
    )
    r = res.scalar_one_or_none()
    if r is None:
        raise HTTPException(status_code=404, detail="Verslag niet gevonden.")
    if r.status != ReportStatus.DONE:
        raise HTTPException(status_code=409, detail="Alleen een afgerond verslag kan bewerkt worden.")
    content = (req.content or "").strip()
    if not content:
        raise HTTPException(status_code=422, detail="Lege inhoud.")
    r.content = content
    r.updated_at = _now()
    await db.commit()
    await db.refresh(r)
    return _report_out(r)


@router.delete("/sessions/{session_id}/reports/{report_id}", status_code=204)
async def delete_report(
    session_id: str, report_id: str, db: AsyncSession = Depends(get_db)
) -> Response:
    """Verwijder één verslag (bijv. een eerdere, overbodige generatie). Idempotent:
    een reeds verwijderd verslag geeft ook 204."""
    res = await db.execute(
        select(Report).where(Report.id == report_id, Report.session_id == session_id)
    )
    r = res.scalar_one_or_none()
    if r is not None:
        await db.delete(r)
        await db.commit()
    return Response(status_code=204)


async def _get_report_content_or_404(db: AsyncSession, session_id: str, report_id: str) -> Report:
    res = await db.execute(
        select(Report).where(Report.id == report_id, Report.session_id == session_id)
    )
    r = res.scalar_one_or_none()
    if r is None or not r.content:
        raise HTTPException(status_code=404, detail="Verslag niet gevonden.")
    return r


# Downloads onder een extra pad-segment zodat ze niet door de generieke
# /reports/{report_id}-route worden opgeslokt (die ving eerder "{id}.md" op).
@router.get("/sessions/{session_id}/reports/{report_id}/download.md", response_class=PlainTextResponse)
async def download_report_md(session_id: str, report_id: str, db: AsyncSession = Depends(get_db)) -> Response:
    r = await _get_report_content_or_404(db, session_id, report_id)
    await stats.record_event(db, "download", download_kind="report_md")
    await db.commit()
    return PlainTextResponse(
        r.content,
        media_type="text/markdown",
        headers={"Content-Disposition": f'attachment; filename="verslag-{report_id[:8]}.md"'},
    )


async def _markdown_to_docx_response(content: str, filename: str):
    """Zet Markdown om naar een docx via pandoc en geef 'm als FileResponse terug (temp opgeruimd)."""
    fd, out_path = tempfile.mkstemp(suffix=".docx")
    os.close(fd)

    def _convert() -> subprocess.CompletedProcess:
        return subprocess.run(
            ["pandoc", "-f", "markdown+hard_line_breaks", "-t", "docx", "-o", out_path],
            input=content, text=True, capture_output=True,
        )

    proc = await asyncio.to_thread(_convert)
    if proc.returncode != 0:
        os.remove(out_path)
        raise HTTPException(status_code=500, detail="Word-conversie mislukt (pandoc).")
    return FileResponse(
        out_path,
        media_type="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        filename=filename,
        background=BackgroundTask(os.remove, out_path),  # temp opruimen na verzenden
    )


@router.get("/sessions/{session_id}/reports/{report_id}/download.docx")
async def download_report_docx(session_id: str, report_id: str, db: AsyncSession = Depends(get_db)):
    """Zet het Markdown-verslag om naar een Word-document via pandoc."""
    r = await _get_report_content_or_404(db, session_id, report_id)
    await stats.record_event(db, "download", download_kind="report_docx")
    await db.commit()
    return await _markdown_to_docx_response(r.content, f"verslag-{report_id[:8]}.docx")


@router.post("/convert/docx")
async def convert_docx(req: ConvertRequest):
    """Stateless Markdown -> docx (niets opgeslagen). Voor client-side export met ingevulde
    sprekernamen in placeholder-modus: de browser vervangt de labels en stuurt de tekst hierheen,
    zodat de namen niet in de database belanden."""
    content = (req.content or "").strip()
    if not content:
        raise HTTPException(status_code=422, detail="Lege inhoud.")
    return await _markdown_to_docx_response(content, "verslag.docx")
