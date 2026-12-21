"""Catálogo: Deezer — dice QUÉ canciones son; el audio sale de otras fuentes.

Igual que Spotify (ver spotify.py): el audio de Deezer va cifrado y no se toca.
Lo que sí es público es su API de solo lectura (api.deezer.com), que lista sin
clave ni cuenta las pistas de una playlist, un álbum o una canción con artista,
título, álbum, duración y número de pista (comprobado: «Top Worldwide», 100
pistas, y un álbum de 14). Después cada canción se busca y se descarga en
YouTube / archive.org con el postprocesado normal.

Enlaces que entiende:
- https://www.deezer.com/[es/]playlist|album|track/<id>
- https://link.deezer.com/s/… y https://deezer.page.link/… (enlaces cortos de la
  app: se sigue la redirección hasta el enlace largo).
"""

from __future__ import annotations

import re
from typing import Any

from hifihub.engine.sources.base import SourceError, WantedTrack

NAME = "deezer"
LABEL = "Deezer (metadatos)"

API_BASE = "https://api.deezer.com"
TIMEOUT = 25
USER_AGENT = "HiFiHub/1.0 (+personal music library manager)"
# Tope de pistas por enlace: una playlist de 2.000 pistas sería una descarga de
# horas que nadie pidió a sabiendas.
MAX_TRACKS = 500

_URL_RE = re.compile(r"deezer\.com/(?:[a-z]{2}(?:-[a-z]{2})?/)?(playlist|album|track)/(\d+)", re.I)
_SHORT_RE = re.compile(r"^https?://(?:link\.deezer\.com|deezer\.page\.link)/", re.I)


def is_url(text: str) -> bool:
    t = (text or "").strip()
    return bool(_URL_RE.search(t) or _SHORT_RE.match(t))


def parse_url(url: str) -> tuple[str, str] | None:
    m = _URL_RE.search(url or "")
    return (m.group(1).lower(), m.group(2)) if m else None


def _get(url: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
    import requests

    try:
        r = requests.get(url, params=params, timeout=TIMEOUT, headers={"User-Agent": USER_AGENT})
        r.raise_for_status()
        data = r.json()
    except Exception as e:  # noqa: BLE001 — red, JSON roto…
        raise SourceError(f"Deezer no respondió: {e}") from e
    if isinstance(data, dict) and data.get("error"):
        msg = data["error"].get("message") if isinstance(data["error"], dict) else data["error"]
        raise SourceError(f"Deezer: {msg}")
    return data


def _expand_short(url: str) -> str:
    """Enlace corto de la app → enlace largo (siguiendo redirecciones)."""
    import requests

    try:
        r = requests.get(url, timeout=TIMEOUT, allow_redirects=True,
                         headers={"User-Agent": USER_AGENT})
        return r.url
    except Exception as e:  # noqa: BLE001
        raise SourceError(f"No se pudo abrir el enlace corto de Deezer: {e}") from e


def track_from_api(node: dict[str, Any], *, album: str | None = None,
                   date: str | None = None) -> WantedTrack:
    return WantedTrack(
        title=str(node.get("title") or "").strip(),
        artist=((node.get("artist") or {}).get("name") or None),
        album=album or ((node.get("album") or {}).get("title") or None),
        track_number=node.get("track_position") or None,
        date=(date or "")[:4] or None,
        duration=float(node["duration"]) if node.get("duration") else None,
    )


def _all_tracks(first: dict[str, Any]) -> list[dict[str, Any]]:
    """Recorre la paginación (`next`) de una lista de pistas."""
    out = list(first.get("data") or [])
    nxt = first.get("next")
    while nxt and len(out) < MAX_TRACKS:
        page = _get(nxt)
        out += page.get("data") or []
        nxt = page.get("next")
    return out[:MAX_TRACKS]


def resolve(url: str) -> tuple[str, list[WantedTrack]]:
    """Enlace de Deezer → (nombre de la lista, canciones a buscar en otras fuentes)."""
    url = (url or "").strip()
    if _SHORT_RE.match(url):
        url = _expand_short(url)
    parsed = parse_url(url)
    if parsed is None:
        raise SourceError("No parece un enlace de Deezer (playlist, álbum o canción).")
    kind, did = parsed
    data = _get(f"{API_BASE}/{kind}/{did}")
    if kind == "track":
        return data.get("title") or "", [track_from_api(data)]
    if kind == "album":
        date = data.get("release_date")
        tracks = [track_from_api(t, album=data.get("title"), date=date)
                  for t in _all_tracks(data.get("tracks") or {})]
        # Los listados de álbum no traen el nº de pista: es su orden.
        tracks = [WantedTrack(t.title, t.artist, t.album, i + 1, t.date, t.duration)
                  for i, t in enumerate(tracks)]
        return data.get("title") or "", [t for t in tracks if t.title]
    tracks = [track_from_api(t) for t in _all_tracks(data.get("tracks") or {})]
    return data.get("title") or "", [t for t in tracks if t.title]
