"""Forma de onda precalculada para el reproducto.

Se calcula UNA vez por archivo y se guarda: al reproducir no cuesta nada en recursos al ser solo un dibujo previamente analizado. Medido con el ffmpeg incluido: 0,2 s de media
por pista (0,5 s una de 6 min), decodificando a 8 kHz mono.

Por cada uno de N tramos se guardan el pico y el RMS (absoluta = 0..1
cuantizada = 0..255). Escala ABSOLUTA a propósito: un máster muy comprimido se ve
como un bloque y uno dinámico respira.
"""
# Imports
from __future__ import annotations

import base64
import hashlib
import json
import subprocess
from pathlib import Path

from hifihub import paths

BINS = 600
_RATE = 8000


def _cache_dir() -> Path: # Guardado de la waveform
    return paths.CONFIG_DIR / "waveforms"


def _key(path: Path, bins: int) -> str:
    try:
        mtime = path.stat().st_mtime
    except OSError:
        mtime = 0
    raw = f"{path}|{mtime}|{bins}".encode("utf-8", "replace")
    return hashlib.sha1(raw).hexdigest()[:20]


def compute(path: Path | str, bins: int = BINS) -> dict: # Lectura y registro de forma de onda
    """Decodifica y resume la pista en `bins` tramos de pico y RMS."""
    import numpy as np

    path = Path(path)
    res = subprocess.run(
        [str(paths.ffmpeg_exe()), "-v", "error", "-i", str(path), "-map", "0:a:0",
         "-ac", "1", "-ar", str(_RATE), "-f", "f32le", "-"],
        capture_output=True, timeout=300)
    x = np.frombuffer(res.stdout, dtype=np.float32)
    if x.size < bins:
        raise ValueError("Pista demasiado corta o ilegible para la forma de onda.")
    n = x.size // bins
    blocks = np.abs(x[: n * bins]).reshape(bins, n)
    peak = np.clip(blocks.max(axis=1), 0, 1)
    rms = np.clip(np.sqrt((blocks.astype(np.float64) ** 2).mean(axis=1)), 0, 1)
    return {
        "bins": bins,
        "duration": x.size / _RATE,
        "peak": (peak * 255).round().astype(np.uint8).tolist(),
        "rms": (rms * 255).round().astype(np.uint8).tolist(),
    }


def get(path: Path | str, bins: int = BINS) -> dict: # Obtener la forma de la onda previamente leida y registrada
    """La forma de onda de la caché; si no está (o el archivo cambió), se calcula."""
    path = Path(path)
    f = _cache_dir() / f"{_key(path, bins)}.json"
    if f.is_file():
        try:
            data = json.loads(f.read_text(encoding="utf-8"))
            data["peak"] = list(base64.b64decode(data["peak"]))
            data["rms"] = list(base64.b64decode(data["rms"]))
            return data
        except (OSError, ValueError, KeyError):
            pass
    data = compute(path, bins)
    try:
        f.parent.mkdir(parents=True, exist_ok=True)
        stored = dict(data, peak=base64.b64encode(bytes(data["peak"])).decode("ascii"),
                      rms=base64.b64encode(bytes(data["rms"])).decode("ascii"))
        f.write_text(json.dumps(stored), encoding="utf-8")
    except OSError:
        pass   # sin caché sigue funcionando solo se recalcula
    return data
