"""Catálogo: Apple Music — dice QUÉ canciones son; el audio sale de otras fuentes.

Apple no tiene API pública sin token de desarrollador (de pago), así que se lee
la página pública del enlace, como haría un navegador sin sesión. La página trae
un bloque JSON (`serialized-server-data`) con cada pista: título, artista y
duración en ms (comprobado con una playlist editorial de 100 pistas y con un
álbum). El nombre de la lista sale del JSON-LD de la misma página.

Es la fuente MÁS frágil del proyecto: si Apple cambia su HTML deja de funcionar
sin avisar. Por eso el fallo es claro («no se encontraron pistas en la página»)
y no se intenta adivinar nada.
"""

from __future__ import annotations

import json
import re
from typing import Any

from hifihub.engine.sources.base import SourceError, WantedTrack

NAME = "apple_music"
LABEL = "Apple Music (metadatos)"

TIMEOUT = 25
# La página completa solo se sirve a algo que parece un navegador.
USER_AGENT = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko)"
MAX_TRACKS = 500

_URL_RE = re.compile(r"^https?://music\.apple\.com/[a-z]{2}/(playlist|album|song)/", re.I)
_SERVER_DATA = re.compile(r'id="serialized-server-data"[^>]*>(.*?)</script>', re.S)
_LD_JSON = re.compile(r'<script[^>]*type="application/ld\+json"[^>]*>(.*?)</script>', re.S)


def is_url(text: str) -> bool:
    return bool(_URL_RE.match((text or "").strip()))


def _page(url: str) -> str:
    import requests

    try:
        r = requests.get(url, timeout=TIMEOUT, headers={"User-Agent": USER_AGENT})
        r.raise_for_status()
        # Sin charset en la cabecera, requests supone latin-1 («Todayâs Hits»).
        return r.content.decode("utf-8", "replace")
    except Exception as e:  # noqa: BLE001
        raise SourceError(f"Apple Music no respondió: {e}") from e


def _songs(node: Any, out: list[dict[str, Any]]) -> None:
    """Todas las pistas del JSON de la página: diccionarios con título y artista."""
    if isinstance(node, dict):
        if node.get("artistName") and node.get("title") and isinstance(node.get("duration"), (int, float)):
            out.append(node)
        for v in node.values():
            _songs(v, out)
    elif isinstance(node, list):
        for v in node:
            _songs(v, out)


def parse_page(html: str) -> tuple[str, list[WantedTrack]]:
    """HTML de la página → (nombre, pistas). Separado para poder probarlo sin red."""
    name, album, date = "", None, None
    for m in _LD_JSON.finditer(html):
        try:
            ld = json.loads(m.group(1))
        except ValueError:
            continue
        if isinstance(ld, dict) and ld.get("@type") in ("MusicPlaylist", "MusicAlbum", "MusicRecording"):
            name = ld.get("name") or name
            if ld.get("@type") == "MusicAlbum":
                album, date = ld.get("name"), (ld.get("datePublished") or "")[:4] or None
            break
    m = _SERVER_DATA.search(html)
    if not m:
        raise SourceError("Apple Music cambió su página: no se encontraron las pistas.")
    try:
        data = json.loads(m.group(1))
    except ValueError as e:
        raise SourceError("Apple Music cambió su página: los datos no se pueden leer.") from e
    raw: list[dict[str, Any]] = []
    _songs(data, raw)
    seen: set[tuple[str, str]] = set()
    tracks: list[WantedTrack] = []
    for s in raw:
        key = (str(s["title"]).strip().lower(), str(s["artistName"]).strip().lower())
        if key in seen:
            continue                     # la misma pista aparece en varias secciones
        seen.add(key)
        tracks.append(WantedTrack(
            title=str(s["title"]).strip(), artist=str(s["artistName"]).strip(),
            album=album, track_number=(len(tracks) + 1) if album else None, date=date,
            duration=round(float(s["duration"]) / 1000, 1) if s["duration"] > 1000 else None,
        ))
        if len(tracks) >= MAX_TRACKS:
            break
    if not tracks:
        raise SourceError("No se encontraron pistas en la página de Apple Music.")
    return name, tracks


def resolve(url: str) -> tuple[str, list[WantedTrack]]:
    """Enlace de Apple Music → (nombre de la lista, canciones a buscar en otras fuentes)."""
    url = (url or "").strip()
    if not is_url(url):
        raise SourceError("No parece un enlace de Apple Music (playlist, álbum o canción).")
    return parse_page(_page(url))
