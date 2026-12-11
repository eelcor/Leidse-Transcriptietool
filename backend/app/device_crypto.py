"""Versleutelde opnames van de hardware-recorder (age, post-quantum).

De recorder versleutelt elke opname als age-bestand (``*.wav.age``) naar een of meer
``age1pq1…``-ontvangers (ML-KEM-768 + X25519). Eén daarvan is deze server, zodat hij een
opname die via WiFi binnenkomt kan transcriberen. De geheime sleutel staat alleen hier, in
het bestand ``DEVICE_AGE_IDENTITY`` (aangemaakt met ``age-keygen -pq``, niet in git).

Ontsleutelen gaat met de officiële ``age``-CLI (≥ 1.3, zie Dockerfile.api). De firmware
schrijft de WAV-header vóór de opname begint en kan hem daarna niet meer bijwerken (hij zit in
het versleutelde deel): de lengtevelden zijn 0xFFFFFFFF. Na het ontsleutelen zetten we de
echte lengtes erin.

Mist het laatste age-blok (de stroom viel weg tijdens de opname), dan schrijft age alle
blokken die wél kloppen en stopt met een fout. Die geverifieerde audio houden we (hooguit
±1 s minder); alleen als er niets te ontsleutelen valt (verkeerde sleutel), weigeren we.
"""
from __future__ import annotations

import hashlib
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path

from .config import get_settings

AGE_MAGIC = b"age-encryption.org/v1\n"


class DecryptError(Exception):
    """De opname kon niet ontsleuteld worden (geen sleutel, verkeerde sleutel, geen age-CLI)."""


def is_age(path: Path) -> bool:
    try:
        with open(path, "rb") as f:
            return f.read(len(AGE_MAGIC)) == AGE_MAGIC
    except OSError:
        return False


def _identity_path() -> Path | None:
    p = get_settings().device_age_identity.strip()
    return Path(p) if p and Path(p).is_file() else None


def recipient() -> str | None:
    """De publieke sleutel (``age1pq1…``) uit het sleutelbestand, of None als er geen is."""
    p = _identity_path()
    if p is None:
        return None
    for line in p.read_text(encoding="utf-8", errors="replace").splitlines():
        line = line.strip()
        if line.lower().startswith("# public key:"):
            r = line.split(":", 1)[1].strip()
            if r.startswith("age1pq1"):
                return r
    # Geen commentaarregel: laat age-keygen het afleiden.
    age_keygen = shutil.which("age-keygen")
    if age_keygen:
        out = subprocess.run([age_keygen, "-y", str(p)], capture_output=True, text=True, timeout=10)
        r = out.stdout.strip()
        if out.returncode == 0 and r.startswith("age1pq1"):
            return r
    return None


_CHARSET = "qpzry9x8gf2tvdw0s3jn54khce6mua7l"


def _bech32_data(s: str) -> bytes | None:
    """Data-deel van een bech32-string zonder lengtegrens (zoals age), na controle van de som."""
    s = s.strip().lower()
    pos = s.rfind("1")
    if pos < 1 or len(s) - pos < 7:
        return None
    hrp, data = s[:pos], s[pos + 1:]
    gen = [0x3B6A57B2, 0x26508E6D, 0x1EA119FA, 0x3D4233DD, 0x2A1462B3]

    def polymod(values):
        chk = 1
        for v in values:
            b = chk >> 25
            chk = (chk & 0x1FFFFFF) << 5 ^ v
            for i in range(5):
                if (b >> i) & 1:
                    chk ^= gen[i]
        return chk

    try:
        vals = [_CHARSET.index(c) for c in data]
    except ValueError:
        return None
    if polymod([ord(c) >> 5 for c in hrp] + [0] + [ord(c) & 31 for c in hrp] + vals) != 1:
        return None
    acc = bits = 0
    out = bytearray()
    for v in vals[:-6]:
        acc = (acc << 5 | v) & 0xFFFF
        bits += 5
        if bits >= 8:
            bits -= 8
            out.append(acc >> bits & 0xFF)
    return bytes(out)


def fingerprint(r: str) -> str | None:
    """Zelfde vingerafdruk als de recorder (``info`` → ``sleutel=``) en de app: de eerste
    12 hex-tekens van SHA-256 over de ruwe publieke sleutel."""
    raw = _bech32_data(r)
    return hashlib.sha256(raw).hexdigest()[:12] if raw else None


@dataclass
class Decrypted:
    bytes: int
    truncated: bool


def fix_wav_header(path: Path) -> int:
    """Zet RIFF- en data-lengte in een WAV met 'onbekende lengte' (0xFFFFFFFF) en kapt een
    half frame af. Een WAV met kloppende lengtes blijft ongemoeid. Geeft de nieuwe grootte."""
    size = path.stat().st_size
    if size < 44:
        return size
    with open(path, "r+b") as f:
        h = f.read(44)
        if h[0:4] != b"RIFF" or h[8:12] != b"WAVE" or h[36:40] != b"data":
            return size
        if int.from_bytes(h[40:44], "little") != 0xFFFFFFFF:
            return size
        block = max(1, int.from_bytes(h[32:34], "little"))
        data = min((size - 44) // block * block, 0xFFFFFFFF - 36)
        f.truncate(44 + data)
        f.seek(4)
        f.write((36 + data).to_bytes(4, "little"))
        f.seek(40)
        f.write(data.to_bytes(4, "little"))
    return 44 + data


def decrypt_wav(src: Path, dst: Path) -> Decrypted:
    """Ontsleutel ``src`` (age) naar ``dst`` (WAV). Gooit DecryptError als er niets bruikbaars uitkomt."""
    ident = _identity_path()
    if ident is None:
        raise DecryptError("Deze server heeft geen sleutel voor versleutelde opnames (DEVICE_AGE_IDENTITY).")
    age = shutil.which("age")
    if age is None:
        raise DecryptError("De age-CLI ontbreekt op de server.")
    dst.unlink(missing_ok=True)
    proc = subprocess.run(
        [age, "--decrypt", "-i", str(ident), "-o", str(dst), str(src)],
        capture_output=True, text=True, timeout=3600,
    )
    got = dst.stat().st_size if dst.exists() else 0
    if proc.returncode != 0 and got <= 44:
        dst.unlink(missing_ok=True)
        if "no identity matched" in proc.stderr:
            raise DecryptError("Deze opname is niet voor deze server versleuteld.")
        raise DecryptError("Ontsleutelen mislukt: " + (proc.stderr.strip().splitlines() or ["onbekende fout"])[0])
    return Decrypted(bytes=fix_wav_header(dst), truncated=proc.returncode != 0)
