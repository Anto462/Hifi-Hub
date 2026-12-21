"""Ripear un CD de audio a FLAC verificado y añadirlo a la biblioteca.

Motor: cyanrip (herramientas/cyanrip.exe, LGPL-2.1. ejecutable estático que solo
usa DLL de Windows). Lleva dentro libcdio con cd-paranoia —relee lo dudoso y
corrige el desplazamiento de la unidad— y calcula los CRC de EAC y AccurateRip v1
y v2, que comparan tu copia con las de miles de personas que ripearon el mismo
disco.

Reparto del trabajo:
- La app lee el TOC y calcula el Disc ID (audio/cdrom.py) y consulta MusicBrainz
  por su cuenta, para que el usuario elija la edición ANTES de ripear.
- cyanrip ripea en una carpeta temporal con esa edición (-R) y el offset de la
  unidad (-s). Su salida se interpreta aquí (formato leído de su código fuente,
  v0.9.3.1): una línea de progreso por sector y un bloque por pista con el CRC y
  el veredicto de AccurateRip.
- Al terminar, los FLAC se colocan en la biblioteca con su convención
  (Artista/Álbum/NN - Título; «D-NN» en los discos múltiples), el .log y el .cue
  junto a ellos (el CUE reescrito con los nombres finales), ReplayGain con rsgain
  como el resto de la biblioteca, y alta en la biblioteca.
- Cada ripeo deja un INFORME de diagnóstico (unidad, TOC, tiempos, velocidad, CPU,
  AccurateRip y el log completo) para poder revisar un ripeo hecho en otro equipo.

La PORTADA la descarga HiFi Hub, no cyanrip: su ejecutable estático lleva libcurl
SIN TLS (no incluye ninguna biblioteca de cifrado), así que habla con MusicBrainz
y AccurateRip por HTTP, pero el Cover Art Archive redirige la imagen a HTTPS en
archive.org. Se baja con requests y se le pasa con -C. De igual manera el user puede
colocar su propia imagen.

SIN CONEXIÓN el ripeo es igual de exacto (leer, cd-paranoia, FLAC, ReplayGain y la
biblioteca no usan la red); lo que falta son los datos de MusicBrainz, la portada y
la verificación de AccurateRip. Para no perderlo, cada ripeo deja junto al álbum
«hifihub-ripeo.json» con el TOC, el Disc ID y los CRC de AccurateRip de cada
pista, y si quedó incompleto entra en «Pendientes». Con conexión, complete_rip()
pone los datos y la portada, renombra, y verifica con AccurateRip DESPUÉS: los CRC
se calcularon al ripear y el audio no cambia, así que la comprobación vale igual
(probado con un CD real: mismas confianzas que dio cyanrip).

Los títulos que escribe el usuario (o los de la edición, si MusicBrainz cae a
mitad) los pone la app con mutagen, no cyanrip: sus opciones -a/-t separan con «:»
y su parser rompe los «:» escapados.
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import sys
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from hifihub import paths
from hifihub.audio.cdrom import FRAMES_PER_SECOND, Toc

EventCallback = Callable[[str, dict[str, Any]], None]
_FLAGS = 0x08000000 if sys.platform == "win32" else 0        # sin ventana de consola
MB_AGENT = ("HiFiHub", "0.1", "https://github.com/local/hifihub")
COVER_SIZE = 1200          # portada de Cover Art Archive (px); -1 sería sin límite
CAA = "https://coverartarchive.org"
AR_BASE = "http://www.accuraterip.com/accuraterip"
SIDECAR = "hifihub-ripeo.json"   # junto al álbum: TOC, CRC y estado (para completarlo después)
COVER_FILE = "cover.jpg"   # en la carpeta temporal (relativa: cwd de cyanrip) y junto al álbum


class RipError(RuntimeError):
    pass


class OfflineError(RipError):
    """No hay conexión (o el servicio no responde): el ripeo sigue, limitado."""


# --- MusicBrainz: ediciones que corresponden al disco -----------------------------------


def lookup(toc: Toc) -> dict[str, Any]:
    """Ediciones de MusicBrainz para este disco (solo se envía el Disc ID y el TOC).

    Primero por Disc ID exacto; si el disco aún no está asociado a ninguna edición,
    MusicBrainz también busca por TOC (duraciones), que suele acertar igual.
    """
    import musicbrainzngs as mb # Se importa

    mb.set_useragent(*MB_AGENT)
    discid = toc.disc_id()
    out: dict[str, Any] = {"discid": discid, "releases": [], "stub": None, "fuzzy": False}
    try:
        res = mb.get_releases_by_discid(discid, toc=toc.mb_toc(),
                                        includes=["artists", "labels", "release-groups", "recordings"])
    except mb.ResponseError as e:
        if "404" in str(e):
            return out
        raise RipError(f"MusicBrainz no respondió: {e}") from e
    except mb.NetworkError as e:
        raise OfflineError("Sin conexión con MusicBrainz.") from e
    if res.get("cdstub"):
        stub = res["cdstub"]
        out["stub"] = {"title": stub.get("title"), "artist": stub.get("artist")}
    releases = (res.get("disc") or {}).get("release-list") or res.get("release-list") or []
    out["fuzzy"] = "disc" not in res and bool(releases)
    for r in releases:
        media = r.get("medium-list") or []
        labels = r.get("label-info-list") or []
        # El disco de la edición que corresponde a ESTE CD (en un álbum doble, el
        # que lleva su Disc ID; si no, el que tiene las mismas pistas).
        cds = [m for m in media if "CD" in (m.get("format") or "CD").upper()]
        medium = next((m for m in media if any(d.get("id") == discid for d in m.get("disc-list") or [])),
                      None) or next((m for m in media if int(m.get("track-count") or 0) == len(toc.audio)),
                                    media[0] if media else {})
        out["releases"].append({
            "id": r["id"],
            "title": r.get("title"),
            "artist": r.get("artist-credit-phrase"),
            "date": r.get("date") or "",
            "country": r.get("country") or "",
            "disambiguation": r.get("disambiguation") or "",
            "barcode": r.get("barcode") or "",
            "label": ", ".join(sorted({(li.get("label") or {}).get("name", "") for li in labels} - {""})),
            "catalog": ", ".join(sorted({li.get("catalog-number", "") for li in labels} - {""})),
            "discs": len(media) or 1,
            "format": " + ".join(m.get("format", "") for m in media if m.get("format")),
            "cover": f"https://coverartarchive.org/release/{r['id']}/front-250",
            "group": (r.get("release-group") or {}).get("id") or "",
            "medium": int(medium.get("position") or 1) if medium else 1,
            # Solo los CD cuentan para el prefijo «D-NN»: muchas ediciones traen un
            # DVD o un Blu-ray en la caja y MusicBrainz los cuenta como discos.
            "cds": len(cds) or 1,
            "cd_number": (cds.index(medium) + 1) if medium in cds else 1,
            "titles": [t.get("title") or (t.get("recording") or {}).get("title") or ""
                       for t in (medium or {}).get("track-list") or []],
        })
    return out


# --- Portada -----------------------------------------------------------------------------


def fetch_cover(release: dict[str, Any] | None, dest: Path) -> str | None:
    """Portada frontal de la edición (o, si no tiene, la de su grupo de ediciones)
    a `dest`. Devuelve de dónde salió, o None si no hay ninguna."""
    import requests

    rid = (release or {}).get("id")
    if not rid:
        return None
    candidates = [(f"{CAA}/release/{rid}/front-{COVER_SIZE}", "la edición"),
                  (f"{CAA}/release/{rid}/front", "la edición")]
    if (release or {}).get("group"):
        candidates.append((f"{CAA}/release-group/{release['group']}/front-{COVER_SIZE}",
                           "otra edición del mismo álbum"))
    for url, source in candidates:
        try:
            r = requests.get(url, timeout=20, allow_redirects=True,
                             headers={"User-Agent": f"{MB_AGENT[0]}/{MB_AGENT[1]} ({MB_AGENT[2]})"})
        except requests.RequestException:
            continue
        if r.ok and r.headers.get("content-type", "").startswith("image/") and len(r.content) > 1000:
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(r.content)
            return source
    return None


# --- Offset de la unidad ---------------------------------------------------------------
# Cada modelo de lector desplaza el audio unas muestras: sin corregirlo, la copia
# es buena pero AccurateRip no puede confirmarlo. Se guarda por MODELO de unidad.


def _offsets_file() -> Path:
    return paths.CONFIG_DIR / "cd_drives.json"


def get_offset(model: str) -> dict[str, Any] | None:
    try:
        data = json.loads(_offsets_file().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data.get(model or "?")


def set_offset(model: str, offset: int, source: str, confidence: int | None = None) -> None:
    f = _offsets_file()
    try:
        data = json.loads(f.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        data = {}
    data[model or "?"] = {"offset": int(offset), "source": source, "confidence": confidence,
                          "updated": int(time.time())}
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")


# --- Línea de comandos de cyanrip ------------------------------------------------------------


def build_command(drive: str, *, offset: int = 0, release_id: str | None = None,
                  manual: dict[str, str] | None = None, eject: bool = False,
                  cover: str | None = None) -> list[str]:
    """Comando de ripeo. Se ejecuta con la carpeta temporal como directorio actual
    y nombres relativos: así no hay que pasar «C:» por el esquema de nombres."""
    cmd = [str(paths.cyanrip_exe()), "-d", drive.rstrip("\\/"), "-s", str(int(offset)),
           "-o", "flac",
           "-D", "rip", "-F", "{track} - {title}",
           "-T", "os_unicode",             # nombres válidos en Windows
           "-K",                           # ReplayGain lo pone rsgain, como al resto
           "-m", str(COVER_SIZE)]
    if release_id:
        cmd += ["-R", release_id]
    else:
        cmd += ["-N"]                      # sin MusicBrainz: los datos los pone la app (retag)
        # A cyanrip solo le sirven para nombrar su .log y su .cue: «:» y «=» son sus
        # separadores y no admite escaparlos, así que se quitan. Las etiquetas de
        # verdad las escribe la app después (retag), con el texto exacto.
        meta = {k: re.sub(r"[:=\\]", " ", str(v)).strip()
                for k, v in (manual or {}).items() if k in ("album", "album_artist") and v}
        meta = {k: v for k, v in meta.items() if v}
        if meta:
            cmd += ["-a", ":".join(f"{k}={v}" for k, v in meta.items())]
    if cover:
        cmd += ["-C", f"Front={cover}"]     # la descargada por la app (ver fetch_cover)
    if eject:
        cmd += ["-Q"]
    return cmd


# --- Lectura de la salida de cyanrip -----------------------------------------------------

_PROGRESS = re.compile(r"Ripping(?: and encoding)? track (\d+), progress - ([\d.]+)%"
                       r"(?:, ETA - ([^,\r\n]+?))?(?:, errors - (\d+))?\s*$")
_TRACK_OK = re.compile(r"^Track (\d+) ripped and encoded successfully!")
_CRC = re.compile(r"^\s*EAC CRC32:\s+([0-9A-F]{8})")
_AR_DB = re.compile(r"^\s*Accurip:\s+(disc found in database|not found|disabled)"
                    r"(?: \(max confidence: (\d+)\))?")
_AR_V = re.compile(r"^\s*Accurip v([12]):\s+([0-9A-F]{8})(?: \((accurately ripped, confidence (\d+)|"
                   r"not found[^)]*)\))?")
_AR_450 = re.compile(r"^\s*Accurip 450:.*partially accurately ripped")
_SUMMARY = re.compile(r"^Tracks ripped accurately: (\d+)/(\d+)")
_ERRORS = re.compile(r"^Ripping errors: (\d+)")
_OFFSET_FOUND = re.compile(r"Drive offset of ([+-])(\d+) found \(confidence: (\d+)\)")
_AR_HEADER = re.compile(r"^AccurateRip:\s+(found|not found|error|mismatch|disabled)")
# MusicBrainz cayó al empezar (cyanrip vuelve a consultarlo con -R): se reintenta sin él.
_MB_DOWN = ("Connection failed, try again", "MusicBrainz query failed")
_AR_NET = "Unable to get AccuRIP DB data:"
_FATAL = ("Unable to open device", "Unable to init", "Invalid number of tracks", "could not read TOC",
          "Drive media changed", "Stopping, ripping incomplete",
          "Unable to find release info", "Multiple releases found")


def decode(raw: bytes) -> str:
    """La salida de cyanrip: UTF-8 (títulos de MusicBrainz), salvo los mensajes del
    sistema de Windows, que llegan en la página de códigos del sistema (cp1252)."""
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        return raw.decode("cp1252", "replace")


@dataclass
class TrackResult:
    number: int
    crc: str = ""
    ar_db: str = ""                 # "found" | "not found" | "disabled"
    ar_max: int | None = None       # confianza máxima en la base de datos
    v1: int | None = None           # confianza si coincide (None = no coincide)
    v2: int | None = None
    partial: bool = False
    seconds: float | None = None    # lo que tardó en ripearse
    crc_v1: str = ""                # CRC de AccurateRip v1 y v2 de la copia: con ellos
    crc_v2: str = ""                # se puede verificar más tarde (verify_later)

    @property
    def verdict(self) -> str:
        """«exacto» (coincide con AccurateRip), «parcial», «no-coincide» o
        «sin-verificar» (el disco no está en AccurateRip)."""
        if self.v1 or self.v2:
            return "exacto"
        if self.partial:
            return "parcial"
        if self.ar_db == "found":
            return "no-coincide"
        return "sin-verificar"

    @property
    def confidence(self) -> int:
        return max(self.v1 or 0, self.v2 or 0)


@dataclass
class RipParser:
    """Interpreta la salida de cyanrip a medida que llega (o un .log completo)."""
    tracks: dict[int, TrackResult] = field(default_factory=dict)
    current: int | None = None       # pista cuyo bloque de resultados se está leyendo
    accurate: tuple[int, int] | None = None
    errors: int | None = None
    fatal: list[str] = field(default_factory=list)
    offset_found: tuple[int, int] | None = None
    console: list[str] = field(default_factory=list)   # líneas que no son progreso
    ar_status: str = ""              # cabecera del log: found / not found / error / …
    mb_down: bool = False            # MusicBrainz no respondió
    ar_net: bool = False             # AccurateRip no respondió
    _buf: str = ""

    def feed(self, text: str) -> list[tuple[str, dict[str, Any]]]:
        """Devuelve los eventos que salen de este trozo de texto."""
        self._buf += text
        parts = re.split(r"[\r\n]", self._buf)
        self._buf = parts.pop()               # lo último puede estar a medias
        events: list[tuple[str, dict[str, Any]]] = []
        last_progress = None
        for line in parts:
            if not line.strip():
                continue
            ev = self.line(line)
            if ev is None:
                continue
            if ev[0] == "progress":
                last_progress = ev             # una por sector: solo cuenta la última
            else:
                if last_progress:
                    events.append(last_progress)
                    last_progress = None
                events.append(ev)
        if last_progress:
            events.append(last_progress)
        m = _PROGRESS.search(self._buf)       # la línea en curso (sin \r todavía)
        if m and not events:
            events.append(self._progress(m))
        return events

    def _progress(self, m: re.Match) -> tuple[str, dict[str, Any]]:
        return ("progress", {"track": int(m.group(1)), "pct": float(m.group(2)),
                             "eta": (m.group(3) or "").strip(), "errors": int(m.group(4) or 0)})

    def line(self, line: str) -> tuple[str, dict[str, Any]] | None:
        m = _PROGRESS.search(line)
        if m:
            return self._progress(m)
        if line.strip():
            # Lo que cyanrip dice ANTES de abrir su .log (p. ej. la portada) solo
            # sale por consola: se guarda para el informe.
            self.console = (self.console + [line.rstrip()])[-300:]
        m = _TRACK_OK.match(line)
        if m:
            n = int(m.group(1))
            self.current = n
            self.tracks.setdefault(n, TrackResult(n))
            return ("track_done", {"track": n})
        if self.current is not None:
            t = self.tracks[self.current]
            if m := _CRC.match(line):
                t.crc = m.group(1)
                return None
            if m := _AR_DB.match(line):
                t.ar_db = {"disc found in database": "found"}.get(m.group(1), m.group(1))
                t.ar_max = int(m.group(2)) if m.group(2) else None
                return None
            if m := _AR_V.match(line):
                conf = int(m.group(4)) if m.group(4) else None
                setattr(t, "v" + m.group(1), conf)
                setattr(t, "crc_v" + m.group(1), m.group(2))
                if m.group(1) == "2":                    # último dato del bloque
                    return ("track_result", self.result(t))
                return None
            if _AR_450.match(line):
                t.partial = True
                return ("track_result", self.result(t))
        if m := _SUMMARY.match(line):
            self.accurate = (int(m.group(1)), int(m.group(2)))
            return None
        if m := _AR_HEADER.match(line):
            self.ar_status = m.group(1)
            return None
        if any(f in line for f in _MB_DOWN):
            self.mb_down = True
            self.fatal.append(line.strip())
            return ("problem", {"text": line.strip()})
        if _AR_NET in line and "missing entry" not in line:
            self.ar_net = True
            return None
        if m := _ERRORS.match(line):
            self.errors = int(m.group(1))
            return None
        if m := _OFFSET_FOUND.search(line):
            sign = -1 if m.group(1) == "-" else 1
            self.offset_found = (sign * int(m.group(2)), int(m.group(3)))
            return ("offset", {"offset": self.offset_found[0], "confidence": self.offset_found[1]})
        if any(f in line for f in _FATAL):
            self.fatal.append(line.strip())
            return ("problem", {"text": line.strip()})
        return None

    @staticmethod
    def result(t: TrackResult) -> dict[str, Any]:
        return {"track": t.number, "crc": t.crc, "verdict": t.verdict,
                "confidence": t.confidence, "ar_max": t.ar_max}


# --- AccurateRip a posteriori ---------------------------------------------------------------


def accuraterip_url(toc: Toc) -> str:
    """URL del registro del disco en AccurateRip (dBAR), como la forma cyanrip."""
    n, id1, id2, cddb = toc.accuraterip_ids()
    s = f"{id1:08x}"
    return f"{AR_BASE}/{s[7]}/{s[6]}/{s[5]}/dBAR-{n:03d}-{s}-{id2:08x}-{cddb:08x}.bin"


def parse_dbar(data: bytes) -> list[list[tuple[int, int, int]]]:
    """Bloques del dBAR: cada uno, por pista, (confianza, CRC, CRC del fotograma 450).

    Formato: cabecera de 13 bytes (pistas, id1, id2, cddb; little-endian) y 9 bytes
    por pista. Hay un bloque por cada prensado distinto del disco.
    """
    import struct

    out, o = [], 0
    while o + 13 <= len(data):
        n = data[o]
        o += 13
        if o + 9 * n > len(data):
            break
        out.append([struct.unpack_from("<BII", data, o + 9 * i) for i in range(n)])
        o += 9 * n
    return out


def fetch_accuraterip(toc: Toc) -> list[list[tuple[int, int, int]]] | None:
    """El registro del disco en AccurateRip; None si el disco no está.
    OfflineError si no se puede consultar."""
    import requests

    try:
        r = requests.get(accuraterip_url(toc), timeout=20,
                         headers={"User-Agent": f"{MB_AGENT[0]}/{MB_AGENT[1]} ({MB_AGENT[2]})"})
    except requests.RequestException as e:
        raise OfflineError("Sin conexión con AccurateRip.") from e
    if r.status_code == 404:
        return None
    if not r.ok:
        raise OfflineError(f"AccurateRip respondió {r.status_code}.")
    return parse_dbar(r.content) or None


def verify_later(toc: Toc, crcs: dict[int, tuple[str, str]]) -> dict[int, dict[str, Any]]:
    """Veredicto de cada pista comparando sus CRC (calculados al ripear) con
    AccurateRip. Mismo criterio que cyanrip: coincide el v1 o el v2."""
    chunks = fetch_accuraterip(toc)
    audio = [t.number for t in toc.audio]
    out: dict[int, dict[str, Any]] = {}
    for n, (v1, v2) in crcs.items():
        if chunks is None:
            out[n] = {"verdict": "sin-verificar", "confidence": 0}
            continue
        i = audio.index(n) if n in audio else -1
        mine = {int(c, 16) for c in (v1, v2) if c}
        rows = [ch[i] for ch in chunks if 0 <= i < len(ch)]
        conf = max([r[0] for r in rows if r[1] in mine] or [0])
        out[n] = {"verdict": "exacto" if conf else "no-coincide", "confidence": conf}
    return out


def ar_summary(tracks: list[dict[str, Any]], status: str) -> str:
    """Estado de AccurateRip del álbum para su ficha: verificado, no-coincide,
    no-en-db (el disco no está), sin-conexion o sin-verificar."""
    if status in ("error", "sin-conexion"):
        return "sin-conexion"
    if status in ("not found", "no-en-db"):
        return "no-en-db"
    verdicts = {t.get("verdict") for t in tracks}
    if verdicts and verdicts <= {"exacto"}:
        return "verificado"
    if "no-coincide" in verdicts or "parcial" in verdicts:
        return "no-coincide"
    return "sin-verificar"


# --- Etiquetas que pone la app (sin MusicBrainz o si MusicBrainz cae) -------------------------


def meta_from_release(release: dict[str, Any]) -> dict[str, Any]:
    return {"album": release.get("title") or "", "album_artist": release.get("artist") or "",
            "artist": release.get("artist") or "", "date": release.get("date") or "",
            "release_id": release.get("id") or "", "titles": list(release.get("titles") or [])}


def retag(flacs: list[Path], meta: dict[str, Any], first: int = 1,
          discs: tuple[int, int] | None = None) -> None:
    """Escribe álbum, artista y títulos (los que falten: «Pista NN»). Conserva el
    resto de etiquetas de cyanrip (ISRC, Disc ID…)."""
    from hifihub.metadata import tagger

    titles = meta.get("titles") or []
    total = len(flacs)
    for idx, f in enumerate(sorted(flacs)):
        n = tagger.read_common_tags(f).track_number or (first + idx)
        title = (titles[n - first] if 0 <= n - first < len(titles) else "") or f"Pista {n:02d}"
        tagger.write_tags(f, tagger.TrackTags(
            title=str(title).strip(), artist=meta.get("artist") or meta.get("album_artist") or None,
            album=meta.get("album") or None, album_artist=meta.get("album_artist") or meta.get("artist") or None,
            date=meta.get("date") or None, track_number=n, total_tracks=total,
            musicbrainz_albumid=meta.get("release_id") or None))
        if discs:
            from mutagen.flac import FLAC

            audio = FLAC(str(f))
            audio["discnumber"], audio["disctotal"] = [str(discs[0])], [str(discs[1])]
            audio.save()


# --- Ripeos por completar ------------------------------------------------------------------------


def _pending_file() -> Path:
    return paths.CONFIG_DIR / "cdrip" / "pendientes.json"


def list_pending() -> list[dict[str, Any]]:
    """Ripeos incompletos (sin datos, sin portada o sin verificar por falta de red)."""
    try:
        items = json.loads(_pending_file().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        items = []
    out = []
    for path in items:
        try:
            data = json.loads(Path(path).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue                        # el álbum se movió o se borró
        out.append({"sidecar": path, "album": data.get("album") or "Sin título",
                    "artist": data.get("album_artist") or "", "mode": data.get("mode"),
                    "accuraterip": data.get("accuraterip"), "cover": bool(data.get("cover")),
                    "tracks": len(data.get("tracks") or []), "ripped": data.get("ripped")})
    return out


def _set_pending(path: Path, pending: bool, old: Path | None = None) -> None:
    f = _pending_file()
    try:
        items = json.loads(f.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        items = []
    items = [p for p in items if p not in (str(path), str(old or ""))]
    if pending:
        items.append(str(path))
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text(json.dumps(items, ensure_ascii=False, indent=1), encoding="utf-8")


def is_complete(data: dict[str, Any]) -> bool:
    return data.get("mode") == "musicbrainz" and data.get("accuraterip") != "sin-conexion"


# --- Colocación en la biblioteca -----------------------------------------------------------


def _disc_info(path: Path) -> tuple[int, int]:
    """(disco, total de discos) de las etiquetas que escribe cyanrip."""
    try:
        from mutagen.flac import FLAC

        tags = {k.lower(): v for k, v in (FLAC(str(path)).tags or {}).items()}
    except Exception:  # noqa: BLE001
        return 1, 1

    def num(*keys: str) -> int:
        for k in keys:
            v = tags.get(k)
            if v:
                m = re.match(r"\d+", str(v[0]))
                if m:
                    return int(m.group())
        return 0

    disc = num("discnumber", "disc") or 1
    total = num("disctotal", "totaldiscs") or 1
    if "/" in str((tags.get("discnumber") or [""])[0]):
        total = max(total, int(str(tags["discnumber"][0]).split("/")[1] or 1))
    return disc, max(total, disc)


def organize(staging: Path, dest_dir: Path, discs: tuple[int, int] | None = None) -> dict[str, Any]:
    """Mueve lo ripeado a Artista/Álbum de la biblioteca con sus nombres de siempre,
    y deja el .log y el .cue al lado (el CUE apuntando a los nombres nuevos).

    `discs` = (número de CD, total de CD) de la edición elegida: el prefijo «D-»
    solo se pone si hay más de un CD. Sin edición se usan las etiquetas."""
    from hifihub.engine.importer import _san, _unique
    from hifihub.metadata import tagger

    flacs = sorted(staging.rglob("*.flac"))
    if not flacs:
        raise RipError("cyanrip no generó ningún FLAC.")
    renames: dict[str, str] = {}
    moved: list[Path] = []
    album_dir: Path | None = None
    for src in flacs:
        tags = tagger.read_common_tags(src)
        disc, total = discs if discs else _disc_info(src)
        artist = _san(tags.album_artist or tags.artist, "Sin artista")
        album = _san(tags.album, "Sin álbum")
        title = _san(tags.title, src.stem)
        num = f"{int(tags.track_number):02d}" if tags.track_number else ""
        if num and total > 1:
            num = f"{disc}-{num}"
        name = f"{num} - {title}.flac" if num else f"{title}.flac"
        dst = Path(dest_dir) / artist / album / name
        if dst.exists() and dst.resolve() == src.resolve():
            # Ya está en su sitio (al completar un ripeo que no cambia de nombre).
            renames[src.name] = dst.name
            moved.append(dst)
            album_dir = dst.parent
            continue
        dst = _unique(dst)
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(src), str(dst))
        renames[src.name] = dst.name
        moved.append(dst)
        album_dir = dst.parent
    extras: list[Path] = []
    cover = staging / COVER_FILE
    if cover.exists() and album_dir is not None:
        # Si algún FLAC salió sin portada incrustada, se incrusta aquí.
        from hifihub.metadata import artwork

        data = cover.read_bytes()
        for dst in moved:
            try:
                if not tagger.extract_cover(dst):
                    artwork.embed_from_bytes(dst, data)
            except Exception:  # noqa: BLE001 — sin portada el audio sigue intacto
                pass
        target = album_dir / COVER_FILE
        if target.resolve() != cover.resolve():
            shutil.copy2(cover, target)
            extras.append(target)
    for f in sorted(staging.rglob("*")):
        if f.suffix.lower() not in (".log", ".cue") and f.name != SIDECAR or album_dir is None:
            continue
        same = f.parent.resolve() == album_dir.resolve()
        dst = f if same else _unique(album_dir / f.name)
        if f.suffix.lower() == ".cue":
            text = f.read_text(encoding="utf-8", errors="replace")
            for old, new in renames.items():
                text = text.replace(f'"{old}"', f'"{new}"')
            dst.write_text(text, encoding="utf-8")
            if not same:
                f.unlink()
        elif not same:
            shutil.move(str(f), str(dst))
        extras.append(dst)
    return {"files": moved, "folder": album_dir, "extras": extras}


# --- El workflow completo -------------------------------------------------------------------------


class RipJob:
    """Ripea el disco de `drive` en un hilo, emitiendo eventos cdrip:*.

    Eventos: cdrip:status {phase, text}, cdrip:progress {track, total, pct, overall,
    eta, errors}, cdrip:track {track, crc, verdict, confidence, ar_max, seconds},
    cdrip:complete {ok, error?, accurate, tracks, folder, imported, report}.
    """

    def __init__(self, drive: str, toc: Toc, *, model: str, offset: int, offset_source: str,
                 dest_dir: Path, release: dict[str, Any] | None = None,
                 manual: dict[str, str] | None = None, eject: bool = False,
                 on_event: EventCallback | None = None, db_path: Path | None = None,
                 replaygain: bool = True) -> None:
        self.drive, self.toc, self.model = drive, toc, model
        self.offset, self.offset_source = offset, offset_source
        self.dest_dir, self.release, self.manual, self.eject = Path(dest_dir), release, manual, eject
        self.emit = on_event or (lambda *_: None)
        self.db_path, self.replaygain = db_path, replaygain
        self.cancel = threading.Event()
        self.proc: subprocess.Popen | None = None
        self.parser = RipParser()
        self.cover_source: str | None = None
        # «musicbrainz» (cyanrip etiqueta con -R), «manual» (los pone la app) o
        # «sin-conexion» (MusicBrainz cayó al empezar: la app etiqueta con la edición).
        self.mode = "musicbrainz" if release else "manual"
        self.staging = paths.CONFIG_DIR / "cdrip" / f"rip-{time.strftime('%Y%m%d-%H%M%S')}"
        self.thread = threading.Thread(target=self._run, name="hifihub-cdrip", daemon=True)

    def start(self) -> None:
        self.thread.start()

    def stop(self) -> None:
        self.cancel.set()
        if self.proc is not None and self.proc.poll() is None:
            try:
                self.proc.terminate()
            except OSError:
                pass

    # El progreso global pesa cada pista por su duración real (TOC).
    def _overall(self, track: int, pct: float) -> float:
        audio = self.toc.audio
        total = sum(t.frames for t in audio) or 1
        done = sum(t.frames for t in audio if t.number < track)
        cur = next((t.frames for t in audio if t.number == track), 0)
        return round(min(100.0, (done + cur * pct / 100) / total * 100), 1)

    def _run(self) -> None:
        started = time.monotonic()
        track_started: dict[int, float] = {}
        cpu_seconds = 0.0
        report: Path | None = None
        result: dict[str, Any] = {"ok": False}
        cmd: list[str] = []
        try:
            if not paths.cyanrip_exe().exists():
                raise RipError("Falta herramientas/cyanrip.exe.")
            self.staging.mkdir(parents=True, exist_ok=True)
            if self.release:
                self.emit("cdrip:status", {"phase": "cover", "text": "Descargando la portada…"})
                self.cover_source = fetch_cover(self.release, self.staging / COVER_FILE)
            cmd = build_command(self.drive, offset=self.offset,
                                release_id=(self.release or {}).get("id"), manual=self.manual,
                                eject=self.eject, cover=COVER_FILE if self.cover_source else None)
            self.emit("cdrip:status", {"phase": "ripping", "text": "Leyendo el disco…"})
            code, cpu_seconds = self._run_cyanrip(cmd, track_started)
            if (code != 0 and self.release and self.parser.mb_down and not self.cancel.is_set()
                    and not list(self.staging.rglob("*.flac"))):
                # MusicBrainz cayó entre elegir la edición y ripear: se sigue con los
                # datos de la edición que la app ya tiene (los pone ella al acabar).
                self.mode = "sin-conexion"
                self.emit("cdrip:status", {"phase": "warning",
                                           "text": "MusicBrainz no responde: se sigue con los datos de la edición."})
                first_console = self.parser.console
                self.parser = RipParser(console=first_console)
                cmd = build_command(self.drive, offset=self.offset, release_id=None,
                                    manual={"album": self.release.get("title"),
                                            "album_artist": self.release.get("artist")},
                                    eject=self.eject, cover=COVER_FILE if self.cover_source else None)
                code, cpu2 = self._run_cyanrip(cmd, track_started)
                cpu_seconds += cpu2
            if self.cancel.is_set():
                raise RipError("Ripeo cancelado.")
            if code != 0 or not list(self.staging.rglob("*.flac")):
                why = self.parser.fatal[-1] if self.parser.fatal else f"cyanrip terminó con código {code}"
                raise RipError(why)
            # A la biblioteca: colocar, ReplayGain y alta.
            self.emit("cdrip:status", {"phase": "library", "text": "Añadiendo a la biblioteca…"})
            rel = self.release or {}
            discs = (int(rel["cd_number"]), int(rel["cds"])) if rel.get("cds") else None
            if self.mode != "musicbrainz":
                # Sin -R cyanrip no sabe los títulos: los pone la app, con el texto exacto.
                meta = meta_from_release(rel) if rel else dict(self.manual or {})
                retag(sorted(self.staging.rglob("*.flac")), meta, self.toc.audio[0].number,
                      discs if discs and discs[1] > 1 else None)
            placed = organize(self.staging, self.dest_dir, discs)
            if self.replaygain:
                try:
                    from hifihub.audio.loudness import scan_files

                    scan_files(placed["files"], album=len(placed["files"]) > 1)
                except Exception:  # noqa: BLE001 — sin ReplayGain el ripeo sigue siendo válido
                    pass
            imported = 0
            if self.db_path is not None:
                # Conexión PROPIA: este hilo escribe mientras la interfaz lee.
                from hifihub.library import scanner
                from hifihub.library.db import Library

                lib = Library(self.db_path)
                try:
                    for f in placed["files"]:
                        try:
                            lib.upsert_track(scanner._build_track(f, f.stat().st_mtime))
                            imported += 1
                        except Exception:  # noqa: BLE001
                            pass
                    lib.commit()
                finally:
                    lib.close()
            sidecar = self._write_sidecar(placed)
            result = {"ok": True, "folder": str(placed["folder"]), "imported": imported,
                      "files": len(placed["files"]), "sidecar": str(sidecar),
                      "pending": not is_complete(json.loads(sidecar.read_text(encoding="utf-8")))}
        except Exception as e:  # noqa: BLE001
            result = {"ok": False, "error": str(e)}
        finally:
            elapsed = time.monotonic() - started
            try:
                report = self._write_report(cmd, elapsed, cpu_seconds, result)
            except OSError:
                report = None
            shutil.rmtree(self.staging, ignore_errors=True)
        acc = self.parser.accurate
        self.emit("cdrip:complete", {
            **result, "accurate": list(acc) if acc else None, "mode": self.mode,
            "ar_status": "sin-conexion" if (self.parser.ar_status == "error" or self.parser.ar_net)
            else self.parser.ar_status,
            "errors": self.parser.errors,
            "tracks": [RipParser.result(t) | {"seconds": t.seconds}
                       for t in sorted(self.parser.tracks.values(), key=lambda t: t.number)],
            "elapsed": round(elapsed, 1),
            "speed": round(self.toc.seconds / elapsed, 2) if elapsed > 0 else None,
            "report": str(report) if report else None,
        })

    def _run_cyanrip(self, cmd: list[str], track_started: dict[int, float]) -> tuple[int, float]:
        """Lanza cyanrip y traduce su salida a eventos. Devuelve (código, CPU en s)."""
        cpu_seconds = 0.0
        self.proc = subprocess.Popen(cmd, cwd=str(self.staging), stdout=subprocess.PIPE,
                                     stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                                     creationflags=_FLAGS)
        ps = None
        try:
            import psutil

            ps = psutil.Process(self.proc.pid)
        except Exception:  # noqa: BLE001
            pass
        total = len(self.toc.audio)
        assert self.proc.stdout is not None
        while True:
            chunk = self.proc.stdout.read1(8192) if hasattr(self.proc.stdout, "read1") \
                else self.proc.stdout.read(8192)
            if not chunk:
                break
            if ps is not None:
                try:
                    t = ps.cpu_times()
                    cpu_seconds = t.user + t.system
                except Exception:  # noqa: BLE001 — el proceso puede haber terminado
                    pass
            for kind, data in self.parser.feed(decode(chunk)):
                if kind == "progress":
                    track_started.setdefault(data["track"], time.monotonic())
                    self.emit("cdrip:progress", {**data, "total": total,
                                                 "overall": self._overall(data["track"], data["pct"])})
                elif kind == "track_result":
                    n = data["track"]
                    secs = round(time.monotonic() - track_started.get(n, time.monotonic()), 1)
                    self.parser.tracks[n].seconds = secs
                    self.emit("cdrip:track", {**data, "seconds": secs})
                elif kind == "problem":
                    self.emit("cdrip:status", {"phase": "warning", "text": data["text"]})
        return self.proc.wait(), cpu_seconds

    def _write_sidecar(self, placed: dict[str, Any]) -> Path:
        """Ficha del ripeo junto al álbum: lo necesario para completarlo más tarde."""
        from hifihub.metadata import tagger

        folder = Path(placed["folder"])
        by_number = {}
        for f in placed["files"]:
            n = tagger.read_common_tags(f).track_number
            if n:
                by_number[int(n)] = f.name
        tracks = []
        for t in sorted(self.parser.tracks.values(), key=lambda t: t.number):
            tracks.append({"n": t.number, "file": by_number.get(t.number, ""), "crc": t.crc,
                           "crc_v1": t.crc_v1, "crc_v2": t.crc_v2, "verdict": t.verdict,
                           "confidence": t.confidence})
        first = tagger.read_common_tags(placed["files"][0]) if placed["files"] else None
        status = "error" if (self.parser.ar_status == "error" or self.parser.ar_net) else self.parser.ar_status
        data = {
            "version": 1, "ripped": time.strftime("%Y-%m-%d %H:%M"), "mode": self.mode,
            "discid": self.toc.disc_id(), "toc": self.toc.to_dict(),
            "drive": self.model, "offset": self.offset, "offset_source": self.offset_source,
            "release_id": (self.release or {}).get("id"),
            "album": first.album if first else "", "album_artist": (first.album_artist or first.artist) if first else "",
            "cover": bool(self.cover_source) or (folder / COVER_FILE).exists(),
            "accuraterip": ar_summary(tracks, status), "tracks": tracks,
        }
        out = folder / SIDECAR
        out.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
        _set_pending(out, not is_complete(data))
        return out

    def _write_report(self, cmd: list[str], elapsed: float, cpu: float, result: dict) -> Path:
        """Informe de diagnóstico: todo lo medido, para revisarlo en otro equipo."""
        folder = paths.CONFIG_DIR / "cdrip"
        folder.mkdir(parents=True, exist_ok=True)
        out = folder / f"informe-{time.strftime('%Y%m%d-%H%M%S')}.txt"
        log_text = ""
        logs = sorted(self.staging.rglob("*.log"))
        if not logs and result.get("folder"):
            logs = sorted(Path(result["folder"]).glob("*.log"))
        if logs:
            log_text = logs[0].read_text(encoding="utf-8", errors="replace")
        rel = self.release or {}
        lines = [
            "HiFi Hub — informe de ripeo de CD",
            f"Fecha: {time.strftime('%Y-%m-%d %H:%M:%S')}",
            f"Resultado: {'OK' if result.get('ok') else 'FALLO: ' + str(result.get('error'))}",
            "",
            f"Unidad: {self.drive} · modelo: {self.model or 'desconocido'}",
            f"Offset: {self.offset:+d} muestras ({self.offset_source})",
            f"Disc ID: {self.toc.disc_id()} · TOC: {self.toc.mb_toc()}",
            f"Pistas de audio: {len(self.toc.audio)} · duración: {self.toc.seconds / 60:.1f} min",
            f"Edición: {rel.get('title') or '(sin MusicBrainz)'} · {rel.get('artist') or ''} · "
            f"{rel.get('date') or ''} {rel.get('country') or ''} · {rel.get('id') or ''}",
            f"Datos: {dict(musicbrainz='de MusicBrainz', manual='escritos a mano', **{'sin-conexion': 'de la edición (MusicBrainz no respondió)'}).get(self.mode, self.mode)}",
            f"Portada: {'de ' + self.cover_source if self.cover_source else 'no disponible en Cover Art Archive' if self.release else 'sin edición de MusicBrainz'}",
            f"Comando: {subprocess.list2cmdline(cmd) if cmd else '(no llegó a lanzarse)'}",
            "",
            f"Tiempo total: {elapsed:.1f} s · velocidad media: "
            f"{(self.toc.seconds / elapsed if elapsed else 0):.2f}× · CPU de cyanrip: {cpu:.1f} s",
            f"AccurateRip: {'%d/%d pistas exactas' % self.parser.accurate if self.parser.accurate else 'sin resumen'}"
            f" · errores de lectura: {self.parser.errors if self.parser.errors is not None else '?'}",
            "",
            "Pista  Segundos  CRC EAC   Veredicto      Confianza",
        ]
        for t in sorted(self.parser.tracks.values(), key=lambda t: t.number):
            lines.append(f"{t.number:>5}  {t.seconds or 0:>8.1f}  {t.crc or '-':<8}  {t.verdict:<13}  "
                         f"{t.confidence or '-'}")
        if self.parser.fatal:
            lines += ["", "Avisos de cyanrip:"] + [f"  {x}" for x in self.parser.fatal]
        lines += ["", "=" * 70, "Log de cyanrip:", "", log_text or "(sin log)"]
        if self.parser.console:
            lines += ["", "=" * 70, "Consola de cyanrip (lo que no va a su log):", ""] + self.parser.console
        out.write_text("\n".join(lines), encoding="utf-8")
        return out


def find_offset(drive: str, on_line: Callable[[str], None] | None = None,
                timeout: float = 900) -> tuple[int, int]:
    """Busca el offset de la unidad con cyanrip -f (necesita un disco que esté en
    AccurateRip). Devuelve (offset, confianza)."""
    if not paths.cyanrip_exe().exists():
        raise RipError("Falta herramientas/cyanrip.exe.")
    cmd = [str(paths.cyanrip_exe()), "-d", drive.rstrip("\\/"), "-f", "-N"]
    parser = RipParser()
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                            stdin=subprocess.DEVNULL, creationflags=_FLAGS)
    start = time.monotonic()
    assert proc.stdout is not None
    for raw in iter(proc.stdout.readline, b""):
        line = decode(raw).strip()
        if on_line and line:
            on_line(line)
        parser.line(line)
        if time.monotonic() - start > timeout:
            proc.kill()
            raise RipError("La búsqueda del offset tardó demasiado.")
    proc.wait()
    if parser.offset_found is None:
        if parser.ar_net or parser.ar_status == "error":
            raise OfflineError("Calibrar necesita internet: se compara con AccurateRip. Sin conexión, "
                               "escribe el offset a mano (el de tu modelo en la lista de AccurateRip).")
        if any("No track had AccuRip entry" in c or "missing entry" in c for c in parser.console):
            raise RipError("Este CD no está en AccurateRip: calibra con otro más conocido.")
        raise RipError(parser.fatal[-1] if parser.fatal else
                       "No se encontró el offset: prueba con un CD conocido (que esté en AccurateRip).")
    return parser.offset_found


# --- Completar un ripeo (datos, portada y AccurateRip) ---------------------------------------


def complete_rip(sidecar: Path, release: dict[str, Any] | None, dest_dir: Path,
                 db_path: Path | None = None,
                 emit: EventCallback | None = None) -> dict[str, Any]:
    """Completa un ripeo con conexión: con `release`, pone sus datos y su portada y
    lo coloca con su nombre definitivo; siempre, verifica con AccurateRip usando
    los CRC que se calcularon al ripear."""
    from hifihub.audio.cdrom import Toc as _Toc
    from hifihub.metadata import artwork, tagger

    emit = emit or (lambda *_: None)
    sidecar = Path(sidecar)
    data = json.loads(sidecar.read_text(encoding="utf-8"))
    folder = sidecar.parent
    toc = _Toc.from_dict(data["toc"])
    files = [folder / t["file"] for t in data["tracks"] if t.get("file") and (folder / t["file"]).exists()]
    if not files:
        raise RipError("No se encuentran los archivos del ripeo (¿se movieron?).")
    old_paths = [str(f) for f in files]
    notes: list[str] = []
    if release:
        emit("ripfix:status", {"text": "Poniendo los datos de MusicBrainz…"})
        discs = (int(release["cd_number"]), int(release["cds"])) if release.get("cds") else None
        retag(files, meta_from_release(release), toc.audio[0].number,
              discs if discs and discs[1] > 1 else None)
        emit("ripfix:status", {"text": "Descargando la portada…"})
        cover_from = fetch_cover(release, folder / COVER_FILE)
        if cover_from:
            jpeg = (folder / COVER_FILE).read_bytes()
            for f in files:
                try:
                    artwork.embed_from_bytes(f, jpeg)
                except Exception:  # noqa: BLE001
                    pass
            data["cover"] = True
        else:
            notes.append("La edición no tiene portada en Cover Art Archive.")
        placed = organize(folder, Path(dest_dir), discs)
        new_folder = Path(placed["folder"])
        if new_folder.resolve() != folder.resolve():
            leftover = folder / COVER_FILE
            if leftover.exists():
                leftover.unlink()
            try:
                folder.rmdir()                       # solo si quedó vacía
            except OSError:
                pass
        files = placed["files"]
        folder = new_folder
        # El .log y el .cue se llamaban como el álbum provisional: el nombre bueno.
        from hifihub.engine.importer import _san

        stem = _san(release.get("title"), "Album")
        for f in list(folder.glob("*.log")) + list(folder.glob("*.cue")):
            if f.suffix.lower() == ".cue":
                text = f.read_text(encoding="utf-8", errors="replace")
                text = re.sub(r'(?m)^TITLE ".*"$', lambda _m: f'TITLE "{release.get("title") or ""}"', text, count=1)
                f.write_text(text, encoding="utf-8")
            target = folder / f"{stem}{f.suffix}"
            if target != f and not target.exists():
                f.rename(target)
        by_number = {tagger.read_common_tags(f).track_number: f.name for f in files}
        for t in data["tracks"]:
            t["file"] = by_number.get(t["n"], t.get("file", ""))
        data.update(mode="musicbrainz", release_id=release.get("id"), album=release.get("title"),
                    album_artist=release.get("artist"))
    emit("ripfix:status", {"text": "Verificando con AccurateRip…"})
    try:
        verdicts = verify_later(toc, {t["n"]: (t.get("crc_v1", ""), t.get("crc_v2", "")) for t in data["tracks"]})
        for t in data["tracks"]:
            t.update(verdicts.get(t["n"], {}))
        status = "not found" if all(v["verdict"] == "sin-verificar" for v in verdicts.values()) else "found"
    except OfflineError:
        status = "error"
        notes.append("AccurateRip sigue sin responder: se verificará en otro momento.")
    data["accuraterip"] = ar_summary(data["tracks"], status)
    data["completed"] = time.strftime("%Y-%m-%d %H:%M")
    new_sidecar = folder / SIDECAR
    new_sidecar.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    if new_sidecar.resolve() != sidecar.resolve() and sidecar.exists():
        sidecar.unlink()
    _set_pending(new_sidecar, not is_complete(data), old=sidecar)
    imported = 0
    if db_path is not None:
        from hifihub.library import scanner
        from hifihub.library.db import Library

        lib = Library(db_path)
        try:
            for old in old_paths:
                row = lib.get_by_path(old)
                if row is not None:
                    lib.delete_track(row["id"])
            for f in files:
                lib.upsert_track(scanner._build_track(f, f.stat().st_mtime))
                imported += 1
            lib.commit()
        finally:
            lib.close()
    exact = sum(1 for t in data["tracks"] if t.get("verdict") == "exacto")
    return {"ok": True, "album": data.get("album"), "folder": str(folder), "imported": imported,
            "accuraterip": data["accuraterip"], "accurate": [exact, len(data["tracks"])],
            "complete": is_complete(data), "notes": notes, "sidecar": str(new_sidecar)}


def frames_to_time(frames: int) -> str:
    s = frames // FRAMES_PER_SECOND
    return f"{s // 60}:{s % 60:02d}"
