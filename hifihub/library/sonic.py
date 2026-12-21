"""Radio local: pistas que SUENAN parecido.

Cada pista se resume en 59 números sacados de 30 s de su audio (centro de la
pista): timbre (MFCC 20, media y desviación), armonía (croma 12) y contraste
espectral (7). Comparar es un producto de matrices con numpy.

Con eso:
- **Radio**: a partir de una pista, las más parecidas, y la cola se alarga sola
  (lo hace la API cuando quedan pocas por sonar).
- **Viaje de A a B**: una lista que va de una pista a otra por pasos parecidos,
  recorriendo la línea entre las dos en el espacio de rasgos.

Se comára el cómo suena tu propia biblioteca.
"""

from __future__ import annotations

import subprocess
import sys
import threading
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any, Callable

import numpy as np

from hifihub import paths
from hifihub.library.db import Library

SR = 22050
SECONDS = 30.0
DIMS = 59
# Máximo de pistas del mismo artista seguidas en una tanda de la radio.
SAME_ARTIST = 2

SCHEMA = """
CREATE TABLE IF NOT EXISTS track_sonic (
    track_id INTEGER PRIMARY KEY,
    mtime    REAL,
    vec      BLOB,          -- 59 float32; NULL si no se pudo analizar
    error    TEXT
);
"""
_FLAGS = 0x08000000 if sys.platform == "win32" else 0     # sin ventana de consola


def ensure_schema(lib: Library) -> None:
    if getattr(lib, "_sonic_ready", False):
        return
    lib.conn.executescript(SCHEMA)
    lib._sonic_ready = True


# --- Rasgos de una pista ---------------------------------------------------------------

def _decode(path: str, offset: float) -> np.ndarray:
    """30 s de audio mono a 22 kHz, decodificados por el ffmpeg incluido (lee
    todos los formatos de la biblioteca, DSD incluido)."""
    cmd = [str(paths.ffmpeg_exe()), "-v", "error", "-nostdin"]
    if offset > 0:
        cmd += ["-ss", f"{offset:.2f}"]
    cmd += ["-i", path, "-t", f"{SECONDS}", "-vn", "-ac", "1", "-ar", str(SR), "-f", "f32le", "-"]
    out = subprocess.run(cmd, capture_output=True, timeout=120, creationflags=_FLAGS).stdout
    return np.frombuffer(out, dtype=np.float32)


def features(path: str, duration: float | None = None) -> np.ndarray:
    import librosa

    offset = max(0.0, (duration or 0) / 2 - SECONDS / 2)
    y = _decode(path, offset)
    if y.size < SR * 3:                         # menos de 3 s: no hay qué comparar
        raise ValueError("audio demasiado corto")
    mfcc = librosa.feature.mfcc(y=y, sr=SR, n_mfcc=20)
    chroma = librosa.feature.chroma_stft(y=y, sr=SR)
    contrast = librosa.feature.spectral_contrast(y=y, sr=SR)
    vec = np.concatenate([mfcc.mean(1), mfcc.std(1), chroma.mean(1), contrast.mean(1)])
    return vec.astype(np.float32)


# --- Análisis de la biblioteca ------------------------------------------------------

def pending(lib: Library) -> list:
    ensure_schema(lib)
    return lib.conn.execute(
        "SELECT t.id, t.path, t.mtime, t.duration FROM tracks t LEFT JOIN track_sonic s "
        "ON s.track_id = t.id WHERE s.track_id IS NULL OR COALESCE(s.mtime, -1) != COALESCE(t.mtime, -1) "
        "ORDER BY t.id").fetchall()


def status(lib: Library) -> dict[str, int]:
    ensure_schema(lib)
    total = lib.conn.execute("SELECT COUNT(*) FROM tracks").fetchone()[0]
    return {"total": total, "pending": len(pending(lib))}


def run(lib: Library, on_event: Callable[[str, dict], None] | None = None, *,
        workers: int | None = None, cancel: threading.Event | None = None) -> dict[str, Any]:
    """Analiza lo pendiente. Emite sonic:progress y, al acabar, sonic:complete."""
    import os

    emit = on_event or (lambda *_: None)
    rows = pending(lib)
    total, done = len(rows), 0
    lib.conn.execute("DELETE FROM track_sonic WHERE track_id NOT IN (SELECT id FROM tracks)")
    lib.commit()
    emit("sonic:progress", {"done": 0, "total": total})
    workers = workers or max(1, min(4, (os.cpu_count() or 2) // 2))
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futs = {pool.submit(features, r["path"], r["duration"]): r for r in rows}
        with lib.batch():
            for fut in as_completed(futs):
                row = futs[fut]
                try:
                    vec, err = fut.result().tobytes(), None
                except Exception as e:  # noqa: BLE001 — una pista rara no para el análisis
                    vec, err = None, str(e)[:200]
                lib.conn.execute("INSERT OR REPLACE INTO track_sonic (track_id, mtime, vec, error) "
                                 "VALUES (?, ?, ?, ?)", (row["id"], row["mtime"], vec, err))
                done += 1
                if done % 25 == 0:
                    lib.commit()
                emit("sonic:progress", {"done": done, "total": total,
                                        "current": Path(row["path"]).name})
                if cancel is not None and cancel.is_set():
                    for f in futs:
                        f.cancel()
                    break
    res = {**status(lib), "cancelled": bool(cancel is not None and cancel.is_set())}
    emit("sonic:complete", res)
    return res


# --- Espacio de rasgos ------------------------------------------------------------------

class Space:
    """Vectores de toda la biblioteca, normalizados (z-score por rasgo y norma 1),
    para que el coseno sea un producto escalar y ningún rasgo mande por su escala."""

    def __init__(self, lib: Library) -> None:
        ensure_schema(lib)
        rows = lib.conn.execute(
            "SELECT s.track_id, s.vec, t.artist, t.album_artist, t.album FROM track_sonic s "
            "JOIN tracks t ON t.id = s.track_id WHERE s.vec IS NOT NULL").fetchall()
        self.ids = [r["track_id"] for r in rows]
        self.artist = {r["track_id"]: (r["album_artist"] or r["artist"] or "").lower() for r in rows}
        if not rows:
            self.m = np.zeros((0, DIMS), dtype=np.float32)
            return
        m = np.stack([np.frombuffer(r["vec"], dtype=np.float32) for r in rows]).astype(np.float64)
        m = (m - m.mean(0)) / (m.std(0) + 1e-9)
        self.m = m / (np.linalg.norm(m, axis=1, keepdims=True) + 1e-9)
        self.row = {tid: i for i, tid in enumerate(self.ids)}

    def __contains__(self, tid: int) -> bool:
        return tid in getattr(self, "row", {})

    def similar(self, tid: int, n: int, exclude: set[int] | None = None) -> list[int]:
        """Las `n` más parecidas a `tid`, sin repetir y sin más de SAME_ARTIST
        seguidas del mismo artista (si no, la radio sería una discografía)."""
        if tid not in self:
            return []
        exclude = set(exclude or ()) | {tid}
        sims = self.m @ self.m[self.row[tid]]
        out: list[int] = []
        streak: dict[str, int] = {}
        for i in np.argsort(-sims):
            cand = self.ids[int(i)]
            if cand in exclude:
                continue
            art = self.artist.get(cand, "")
            if art and streak.get(art, 0) >= SAME_ARTIST:
                continue
            streak[art] = streak.get(art, 0) + 1
            out.append(cand)
            if len(out) >= n:
                break
        return out

    def journey(self, a: int, b: int, steps: int = 8) -> list[int]:
        """De `a` a `b` en `steps` pasos intermedios: en cada punto de la recta
        entre las dos, la pista más cercana que no se haya usado."""
        if a not in self or b not in self:
            return []
        va, vb = self.m[self.row[a]], self.m[self.row[b]]
        used, path = {a, b}, [a]
        for k in range(1, steps + 1):
            point = va + (vb - va) * k / (steps + 1)
            sims = self.m @ point
            for i in np.argsort(-sims):
                cand = self.ids[int(i)]
                if cand not in used:
                    used.add(cand)
                    path.append(cand)
                    break
        return path + [b]
