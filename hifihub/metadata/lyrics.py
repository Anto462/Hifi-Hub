"""Lectura y parseo de letras para la vista karaoke.

Las letras se guardan en el tag del archivo. LRCLIB las entrega en formato LRC
sincronizado cuando existe. Aquí se leen del tag y se parsean a una lista de
líneas con tiempo para que la UI resalte en azul la línea actual siguiendo a mpv.
"""

from __future__ import annotations

import re
from pathlib import Path

from hifihub.metadata.tagger import ID3_CONTAINER_EXTS, MP3_EXTS, MP4_EXTS

_LRC_LINE = re.compile(r"\[(\d+):(\d+(?:\.\d+)?)\](.*)")


def read_lyrics(path: Path | str) -> str | None:
    """Extrae el tag de letras según contenedor."""
    from mutagen import File as MutagenFile

    ext = Path(path).suffix.lower()
    audio = MutagenFile(str(path))
    if audio is None or audio.tags is None:
        return None
    if ext in MP4_EXTS:
        lyr = audio.tags.get("\xa9lyr")
        return str(lyr[0]) if lyr else None
    if ext in MP3_EXTS or ext in ID3_CONTAINER_EXTS:
        uslt = audio.tags.getall("USLT")
        return str(uslt[0].text) if uslt else None
    lyr = audio.tags.get("lyrics")  # Vorbis (FLAC/Opus/OGG) y APEv2 (sin mayúsculas)
    if isinstance(lyr, list):
        return str(lyr[0]) if lyr else None
    return str(lyr) if lyr else None


def sidecar_path(path: Path | str) -> Path:
    """El `.lrc` hermano del audio (mismo nombre): el estándar que leen casi
    todos los reproductores, y la forma de corregir letras sin tocar el audio."""
    return Path(path).with_suffix(".lrc")


def read_best_lyrics(path: Path | str) -> str | None:
    """Letras a mostrar: el `.lrc` junto al audio si existe (lo puso el usuario
    a propósito), y si no, las del tag del archivo."""
    side = sidecar_path(path)
    if side.is_file():
        for enc in ("utf-8-sig", "cp1252"):
            try:
                text = side.read_text(encoding=enc)
                if text.strip():
                    return text
                break
            except UnicodeDecodeError:
                continue
    return read_lyrics(path)


def import_lrc(audio_path: Path | str, lrc_file: Path | str) -> Path:
    """Copia un `.lrc` elegido por el usuario junto al audio, como sidecar.

    El archivo de audio no se abre en escritura. Se normaliza a UTF-8 para que
    lo lean bien otros reproductores.
    """
    src = Path(lrc_file)
    raw = src.read_bytes()
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        text = raw.decode("cp1252", errors="replace")
    dst = sidecar_path(audio_path)
    dst.write_text(text, encoding="utf-8")
    return dst


# --- Desfase manual por pista -------------------------------------------------
# Las letras sincronizadas a veces van adelantadas o atrasadas respecto a la
# grabación concreta (otra edición, silencio inicial distinto). El desfase se
# guarda por ruta en la carpeta de configuración: ni el audio ni el .lrc cambian.

OFFSET_LIMIT = 30.0   # segundos; más allá es otra canción, no un desfase


def _offsets_file() -> Path:
    from hifihub import paths

    return paths.CONFIG_DIR / "lyrics_offsets.json"


def _load_offsets() -> dict[str, float]:
    import json

    f = _offsets_file()
    if not f.is_file():
        return {}
    try:
        data = json.loads(f.read_text(encoding="utf-8"))
        return {str(k): float(v) for k, v in data.items()} if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def get_offset(path: Path | str) -> float:
    return _load_offsets().get(str(path), 0.0)


def set_offset(path: Path | str, seconds: float) -> float:
    """Guarda el desfase (segundos; positivo = la letra aparece más tarde)."""
    import json

    value = round(max(-OFFSET_LIMIT, min(OFFSET_LIMIT, float(seconds))), 2)
    data = _load_offsets()
    if value:
        data[str(path)] = value
    else:
        data.pop(str(path), None)
    f = _offsets_file()
    f.parent.mkdir(parents=True, exist_ok=True)
    tmp = f.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    tmp.replace(f)
    return value


def parse_lrc(text: str) -> dict:
    """Parsea letras. Devuelve {'synced': bool, 'lines': [{'t': seg|None, 'text': str}]}.

    Si el texto no tiene marcas [mm:ss.xx] se devuelve como líneas planas.
    """
    lines = []
    synced = False
    for raw in text.splitlines():
        m = _LRC_LINE.match(raw.strip())
        if m:
            synced = True
            minutes, seconds, content = m.groups()
            lines.append({"t": int(minutes) * 60 + float(seconds), "text": content.strip()})
        elif raw.strip():
            lines.append({"t": None, "text": raw.strip()})
    # Ordenar las sincronizadas por tiempo del track (algunos LRC vienen desordenados).
    if synced:
        lines = [ln for ln in lines if ln["t"] is not None]
        lines.sort(key=lambda ln: ln["t"])
    return {"synced": synced, "lines": lines}
