"""Créditos de un álbum para la «Sesión de escucha»: quién lo grabó, mezcló y masterizó.

Dos fuentes, en este orden:
1. Las etiquetas del propio archivo (sin red): sello, catálogo, productor,
   ingeniero, mezcla… las que hayan escrito Picard u otro etiquetador.
2. MusicBrainz, SOLO cuando el usuario lo pide con un botón: envía el artista y el
   título del álbum (o el MBID si el archivo ya lo trae) y recibe las relaciones
   de la edición (masterización, estudio…) y de cada grabación (mezcla,
   producción, músicos). No hace falta key para la solicitud.

El resultado se guarda en CONFIG_DIR/credits/, así que abrir otra vez la sesión
no vuelve a salir a la red.
"""

from __future__ import annotations

import hashlib
import json
import time
from pathlib import Path
from typing import Any

from hifihub import paths

USER_AGENT = ("HiFiHub", "0.1", "https://github.com/local/hifihub")
MB_RELEASE_URL = "https://musicbrainz.org/release/{mbid}"
# Puntuación mínima de la búsqueda de MusicBrainz (0–100) para aceptar un álbum.
MIN_SCORE = 85

# Funciones de MusicBrainz → texto de la interfaz, en el orden en que se muestran:
# primero la cadena técnica (lo que más le importa a un audiófilo), luego el resto.
ROLES = (
    ("mastering", "Masterización"),
    ("mix", "Mezcla"),
    ("recording", "Grabación"),
    ("engineer", "Ingeniería"),
    ("audio", "Ingeniería de audio"),
    ("sound", "Sonido"),
    ("producer", "Producción"),
    ("arranger", "Arreglos"),
    ("orchestrator", "Orquestación"),
    ("conductor", "Dirección"),
    ("programming", "Programación"),
    ("vocal", "Voz"),
    ("instrument", "Músicos"),
    ("performer", "Intérpretes"),
)
PLACES = {"recorded at": "Grabado en", "mixed at": "Mezclado en",
          "mastered at": "Masterizado en", "engineered at": "Ingeniería en",
          "produced at": "Producido en"}
# Etiquetas locales (Vorbis / easy ID3) que equivalen a esas funciones.
TAG_ROLES = {"mastering": ("mastering", "masteredby"), "mix": ("mixer", "mixedby"),
             "engineer": ("engineer",), "producer": ("producer",),
             "arranger": ("arranger",), "conductor": ("conductor",)}


def _cache_file(album: str, artist: str | None) -> Path:
    key = hashlib.sha1(f"{artist or ''}\x00{album}".encode("utf-8")).hexdigest()
    return paths.CONFIG_DIR / "credits" / f"{key}.json"


def cached(album: str, artist: str | None) -> dict[str, Any] | None:
    try:
        return json.loads(_cache_file(album, artist).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _store(album: str, artist: str | None, data: dict[str, Any]) -> None:
    f = _cache_file(album, artist)
    try:
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    except OSError:
        pass


# --- Etiquetas locales -----------------------------------------------------------


def _first(v: Any) -> str:
    if isinstance(v, (list, tuple)):
        v = v[0] if v else ""
    return str(v or "").strip()


def local_tags(path: str | Path) -> dict[str, Any]:
    """Créditos y datos de edición que ya trae el archivo (sin red)."""
    out: dict[str, Any] = {"mbid": "", "release": {}, "credits": []}
    try:
        import mutagen

        f = mutagen.File(str(path), easy=True)
    except Exception:  # noqa: BLE001 — un archivo raro no impide la sesión
        f = None
    if not f or not getattr(f, "tags", None):
        return out
    tags = {str(k).lower(): v for k, v in f.tags.items()}
    out["mbid"] = _first(tags.get("musicbrainz_albumid"))
    rel = {
        "label": _first(tags.get("label") or tags.get("organization")),
        "catalog": _first(tags.get("catalognumber")),
        "barcode": _first(tags.get("barcode")),
        "country": _first(tags.get("releasecountry")),
        "format": _first(tags.get("media")),
        "date": _first(tags.get("originaldate") or tags.get("date")),
    }
    out["release"] = {k: v for k, v in rel.items() if v}
    for role, label in ROLES:
        names: list[str] = []
        for key in TAG_ROLES.get(role, ()):
            val = tags.get(key)
            for n in (val if isinstance(val, list) else [val] if val else []):
                if str(n).strip() and str(n).strip() not in names:
                    names.append(str(n).strip())
        if names:
            out["credits"].append({"role": label, "names": names})
    return out


# --- MusicBrainz -----------------------------------------------------------------


def _mb():
    import musicbrainzngs

    musicbrainzngs.set_useragent(*USER_AGENT)
    return musicbrainzngs


def find_release(album: str, artist: str | None, tracks: int) -> str | None:
    """MBID de la edición que mejor encaja (título + artista + nº de pistas)."""
    mb = _mb()
    res = mb.search_releases(release=album, artist=artist or "", limit=8)
    best, best_key = None, None
    for r in res.get("release-list", []):
        score = int(r.get("ext:score", 0) or 0)
        if score < MIN_SCORE:
            continue
        count = int(r.get("medium-track-count", 0) or 0) or sum(
            int(m.get("track-count", 0) or 0) for m in r.get("medium-list", []))
        # Entre las de buena puntuación, la de nº de pistas más parecido; luego la
        # oficial y, a igualdad, la de más puntuación.
        key = (abs(count - tracks) if tracks else 0,
               0 if r.get("status") == "Official" else 1, -score)
        if best_key is None or key < best_key:
            best, best_key = r.get("id"), key
    return best


def _names(rels: list[dict], types: dict[str, list[str]], instruments: bool = False) -> None:
    for rel in rels or []:
        kind = rel.get("type", "")
        if kind not in dict(ROLES):
            continue
        name = (rel.get("artist") or {}).get("name")
        if not name:
            continue
        if kind == "instrument" and instruments:
            attrs = [a for a in rel.get("attribute-list", []) if isinstance(a, str)]
            if attrs:
                name = f"{name} ({', '.join(attrs)})"
        bucket = types.setdefault(kind, [])
        if name not in bucket:
            bucket.append(name)


def fetch_release(mbid: str) -> dict[str, Any]:
    """Créditos de una edición de MusicBrainz: los suyos y los de sus grabaciones."""
    mb = _mb()
    rel = mb.get_release_by_id(mbid, includes=[
        "labels", "recordings", "release-groups", "media",
        "artist-rels", "place-rels", "recording-level-rels"])["release"]
    roles: dict[str, list[str]] = {}
    places: list[dict[str, str]] = []
    _names(rel.get("artist-relation-list"), roles, instruments=True)
    for p in rel.get("place-relation-list", []) or []:
        label = PLACES.get(p.get("type", ""))
        name = (p.get("place") or {}).get("name")
        if label and name and {"role": label, "name": name} not in places:
            places.append({"role": label, "name": name})
    for medium in rel.get("medium-list", []) or []:
        for t in medium.get("track-list", []) or []:
            rec = t.get("recording") or {}
            _names(rec.get("artist-relation-list"), roles, instruments=True)
            for p in rec.get("place-relation-list", []) or []:
                label = PLACES.get(p.get("type", ""))
                name = (p.get("place") or {}).get("name")
                if label and name and {"role": label, "name": name} not in places:
                    places.append({"role": label, "name": name})
    labels = rel.get("label-info-list", []) or []
    rg = rel.get("release-group") or {}
    media = rel.get("medium-list", []) or []
    release = {
        "title": rel.get("title"),
        "date": rel.get("date") or "",
        "first_date": rg.get("first-release-date") or "",
        "country": rel.get("country") or "",
        "barcode": rel.get("barcode") or "",
        "label": ", ".join(sorted({(li.get("label") or {}).get("name", "") for li in labels} - {""})),
        "catalog": ", ".join(sorted({li.get("catalog-number", "") for li in labels} - {""})),
        "format": " + ".join(m.get("format", "") for m in media if m.get("format")),
        "status": rel.get("status") or "",
    }
    credits = [{"role": label, "names": roles[k]} for k, label in ROLES if roles.get(k)]
    return {"mbid": mbid, "url": MB_RELEASE_URL.format(mbid=mbid),
            "release": {k: v for k, v in release.items() if v}, "credits": credits,
            "places": places}


def fetch(album: str, artist: str | None, first_path: str | None, tracks: int) -> dict[str, Any]:
    """Busca los créditos en MusicBrainz y los guarda. Devuelve {"ok", …}."""
    local = local_tags(first_path) if first_path else {"mbid": ""}
    try:
        mbid = local.get("mbid") or find_release(album, artist, tracks)
        if not mbid:
            data = {"ok": False, "error": "MusicBrainz no tiene este álbum (o no con este título).",
                    "fetched": int(time.time())}
            _store(album, artist, data)
            return data
        data = {"ok": True, "source": "musicbrainz", **fetch_release(mbid),
                "fetched": int(time.time())}
    except Exception as e:  # noqa: BLE001 — red, límite de peticiones, respuesta rara
        return {"ok": False, "error": f"No se pudo consultar MusicBrainz: {e}"}
    _store(album, artist, data)
    return data
