"""Salud de la biblioteca: un diagnóstico de lo que hay en el disco.

Por cada pista, UNA decodificación con ffmpeg mide a la vez:
- DR (rango dinámico, filtro `drmeter`): cuánto se comprimió el máster.
- Sonoridad integrada (LUFS), rango de sonoridad (LRA) y true peak (`ebur128`).
- Integridad: errores al decodificar y, en FLAC, el MD5 del audio decodificado
  frente al que el codificador guardó en STREAMINFO (si no coinciden, el archivo
  está dañado aunque suene).
Medido con el ffmpeg incluido: 0,4 s por pista de 4 min (todo en un paso).

En las pistas que dicen ser lossless se añade el detector espectral de «falso
lossless» (audio/spectrum.py): corte de agudos típico de un MP3/AAC re-empaquetado.

Sirve como diagnostico base por lo que no descarga ni cambia nada. El DR que da ffmpeg no es
idéntico al del medidor oficial DR14 (puede variar ±1–2); se presenta como
«DR (ffmpeg)». Los resultados viven en su propia tabla `track_health` y se
recalculan solo si el archivo cambió (mtime).
"""

from __future__ import annotations

import re
import subprocess
import threading
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any, Callable

from hifihub import paths
from hifihub.library.db import Library

SCHEMA = """
CREATE TABLE IF NOT EXISTS track_health (
    track_id      INTEGER PRIMARY KEY,
    mtime         REAL,
    dr            REAL,     -- DR (ffmpeg drmeter)
    lufs          REAL,     -- sonoridad integrada EBU R128
    lra           REAL,     -- rango de sonoridad (LU)
    true_peak     REAL,     -- dBTP
    decode_ok     INTEGER,  -- 1 sin errores al decodificar
    md5           TEXT,     -- 'ok' | 'mismatch' | 'none' (FLAC sin MD5) | NULL (no aplica)
    lossy_suspect INTEGER,  -- 1 si un archivo lossless parece venir de un lossy
    cutoff_khz    REAL,
    has_rg        INTEGER,  -- 1 si tiene tags ReplayGain
    analyzed_at   REAL,
    error         TEXT
);
"""

# Líneas de ffmpeg que delatan un archivo dañado (decodificador quejándose).
_DECODE_ERR = re.compile(
    r"(?i)(error while decoding|invalid data found|decode_frame\(\) failed|"
    r"crc mismatch|corrupt|invalid (?:sync|frame))")
_PCM_FOR_BITS = {16: "pcm_s16le", 24: "pcm_s24le", 32: "pcm_s32le"}
# Buckets del histograma de DR (límite superior incluido).
DR_BUCKETS = [(4, "≤4"), (6, "5–6"), (8, "7–8"), (10, "9–10"), (12, "11–12"), (99, "13+")]


def ensure_schema(lib: Library) -> None:
    if getattr(lib, "_health_ready", False):
        return
    lib.conn.executescript(SCHEMA)
    lib._health_ready = True


# --- Análisis de una pista ---------------------------------------------------------

def _float(pattern: str, text: str) -> float | None:
    m = re.search(pattern, text)
    try:
        return float(m.group(1)) if m else None
    except ValueError:
        return None


def _has_replaygain(path: Path) -> bool:
    from mutagen import File as MutagenFile

    try:
        audio = MutagenFile(str(path))
    except Exception:  # noqa: BLE001
        return False
    if audio is None or audio.tags is None:
        return False
    keys = " ".join(str(k) for k in audio.tags.keys()).upper()
    return "REPLAYGAIN_TRACK_GAIN" in keys or "R128_TRACK_GAIN" in keys


def analyze_file(path: Path | str, *, codec: str | None = None, lossless: bool = False,
                 bit_depth: int | None = None) -> dict[str, Any]:
    """Mide una pista. Nunca lanza: los fallos van en `error` / `decode_ok`."""
    path = Path(path)
    out: dict[str, Any] = {"error": None}
    cmd = [str(paths.ffmpeg_exe()), "-hide_banner", "-nostats", "-i", str(path),
           "-map", "0:a:0", "-af", "drmeter,ebur128=peak=true:framelog=quiet", "-f", "null", "-"]
    md5_ref = None
    is_flac = path.suffix.lower() == ".flac"
    if is_flac:
        try:
            from mutagen.flac import FLAC

            info = FLAC(str(path)).info
            # Manda STREAMINFO, no la base de datos: el MD5 se calcula sobre el PCM
            # con la profundidad REAL del archivo (con otra, nunca coincide).
            bits = info.bits_per_sample or bit_depth
            md5_ref = "%032x" % info.md5_signature
            if bits in _PCM_FOR_BITS:
                # Segunda salida en la MISMA decodificación: el MD5 del PCM nativo.
                cmd += ["-map", "0:a:0", "-c:a", _PCM_FOR_BITS[bits], "-f", "md5", "-"]
            else:
                md5_ref = None
        except Exception:  # noqa: BLE001 — FLAC ilegible: lo dirá ffmpeg
            md5_ref = None
    try:
        res = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8",
                             errors="replace", timeout=600)
    except (OSError, subprocess.TimeoutExpired) as e:
        return {"error": str(e)[:200], "decode_ok": 0}
    err = res.stderr
    out["dr"] = _float(r"Overall DR:\s*([\d.]+)", err)
    out["lufs"] = _float(r"I:\s*([-\d.]+) LUFS", err)
    out["lra"] = _float(r"LRA:\s*([\d.]+) LU", err)
    out["true_peak"] = _float(r"True peak:\s*Peak:\s*([-\d.inf]+)", err)
    out["decode_ok"] = 1 if res.returncode == 0 and not _DECODE_ERR.search(err) else 0
    if res.returncode != 0:
        out["error"] = (err.strip().splitlines() or ["ffmpeg falló"])[-1][:200]
    if is_flac:
        if md5_ref is None:
            out["md5"] = None
        elif md5_ref == "0" * 32:
            out["md5"] = "none"       # el codificador no guardó MD5: no se puede verificar
        else:
            got = re.search(r"MD5=([0-9a-f]{32})", res.stdout or "")
            out["md5"] = "ok" if got and got.group(1) == md5_ref else "mismatch"
    if lossless and out["decode_ok"]:
        try:
            from hifihub.audio import spectrum

            spec = spectrum.analyze(path)
            out["lossy_suspect"] = 1 if spec.suspicious else 0
            out["cutoff_khz"] = spec.cutoff_khz
        except Exception:  # noqa: BLE001 — pista muy corta, etc.
            pass
    out["has_rg"] = 1 if _has_replaygain(path) else 0
    return out


# --- Lote en segundo plano ---------------------------------------------------------

def pending(lib: Library, force: bool = False) -> list:
    """Pistas sin analizar o cuyo archivo cambió desde el último análisis."""
    ensure_schema(lib)
    sql = ("SELECT t.id, t.path, t.mtime, t.codec, t.lossless, t.bit_depth FROM tracks t "
           "LEFT JOIN track_health h ON h.track_id = t.id")
    if not force:
        sql += " WHERE h.track_id IS NULL OR COALESCE(h.mtime, -1) != COALESCE(t.mtime, -1)"
    return lib.conn.execute(sql + " ORDER BY t.id").fetchall()


def _save(lib: Library, row, res: dict[str, Any]) -> None:
    lib.conn.execute(
        "INSERT OR REPLACE INTO track_health (track_id, mtime, dr, lufs, lra, true_peak, "
        "decode_ok, md5, lossy_suspect, cutoff_khz, has_rg, analyzed_at, error) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (row["id"], row["mtime"], res.get("dr"), res.get("lufs"), res.get("lra"),
         res.get("true_peak"), res.get("decode_ok"), res.get("md5"), res.get("lossy_suspect"),
         res.get("cutoff_khz"), res.get("has_rg"), time.time(), res.get("error")))


def default_workers() -> int:
    """Hilos de análisis: la mitad de los núcleos, entre 1 y 4.

    Cada hilo lanza un ffmpeg; más de 4 no acelera (el disco y la memoria mandan)
    y deja sitio a la reproducción. Con el Modo Escucha, los ffmpeg nacen con
    prioridad baja (win_console), así que no compiten con el audio.
    """
    import os

    return max(1, min(4, (os.cpu_count() or 2) // 2))


def run(lib: Library, on_event: Callable[[str, dict], None] | None = None, *,
        force: bool = False, workers: int | None = None,
        cancel: threading.Event | None = None) -> dict[str, Any]:
    """Analiza lo pendiente. Emite health:progress y, al acabar, health:complete."""
    emit = on_event or (lambda *_: None)
    rows = pending(lib, force)
    total, done = len(rows), 0
    # Filas de pistas que ya no existen en la biblioteca.
    lib.conn.execute("DELETE FROM track_health WHERE track_id NOT IN (SELECT id FROM tracks)")
    lib.commit()
    emit("health:progress", {"done": 0, "total": total})
    with ThreadPoolExecutor(max_workers=workers or default_workers()) as pool:
        futs = {pool.submit(analyze_file, r["path"], codec=r["codec"], lossless=bool(r["lossless"]),
                            bit_depth=r["bit_depth"]): r for r in rows}
        with lib.batch():
            for fut in as_completed(futs):
                row = futs[fut]
                try:
                    res = fut.result()
                except Exception as e:  # noqa: BLE001
                    res = {"error": str(e)[:200], "decode_ok": 0}
                _save(lib, row, res)
                done += 1
                if done % 25 == 0:
                    lib.commit()
                emit("health:progress", {"done": done, "total": total,
                                         "current": Path(row["path"]).name})
                if cancel is not None and cancel.is_set():
                    for f in futs:
                        f.cancel()
                    break
    result = summary(lib)
    result["cancelled"] = bool(cancel is not None and cancel.is_set())
    emit("health:complete", result)
    return result


# --- Informe -------------------------------------------------------------------------

SAME_MASTER_DR = 0.5   # DR que separa «otro máster» de «el mismo en otro disco»

_REMASTER = re.compile(
    r"\s*[\(\[][^\)\]]*\b(remaster(?:ed)?|remasterizad[oa]|mono|stereo|deluxe|explicit|"
    r"\d{4}\s*mix|anniversary)\b[^\)\]]*[\)\]]", re.I)


def _norm_title(title: str | None) -> str:
    from hifihub.engine.multisource import normalize_text

    return normalize_text(_REMASTER.sub("", title or ""))


def _track_brief(r) -> dict[str, Any]:
    return {k: r[k] for k in r.keys() if k in (
        "id", "title", "artist", "album", "codec", "dr", "lufs", "true_peak", "cutoff_khz",
        "md5", "decode_ok", "duration", "sample_rate", "bit_depth", "cover_path")}


def versions(lib: Library) -> list[dict[str, Any]]:
    """La misma grabación en varios archivos (másters, ediciones, formatos).

    Se agrupa por título normalizado (sin «Remastered 2011», «Mono»…) + artista
    principal + duración ±3 s: el mismo criterio estricto de multi-fuente, para
    no mezclar versiones en directo. Dentro del grupo, la de MÁS DR es la menos
    comprimida («recomendada»).
    """
    from hifihub.library.db import main_artist

    ensure_schema(lib)
    rows = lib.conn.execute(
        "SELECT t.*, h.dr, h.lufs, h.true_peak, h.cutoff_khz, h.md5, h.decode_ok "
        "FROM tracks t LEFT JOIN track_health h ON h.track_id = t.id").fetchall()
    buckets: dict[tuple[str, str], list] = {}
    for r in rows:
        key = (_norm_title(r["title"]), (main_artist(r["artist"] or r["album_artist"] or "") or "").lower())
        if key[0]:
            buckets.setdefault(key, []).append(r)
    groups = []
    for members in buckets.values():
        if len(members) < 2:
            continue
        members.sort(key=lambda r: r["duration"] or 0)
        cluster = [members[0]]
        for r in members[1:]:
            if abs((r["duration"] or 0) - (cluster[0]["duration"] or 0)) <= 3:
                cluster.append(r)
        if len(cluster) < 2:
            continue
        items = [_track_brief(r) for r in cluster]
        with_dr = [i for i in items if i.get("dr") is not None]
        best = max(with_dr, key=lambda i: i["dr"])["id"] if with_dr else None
        # Mismo DR (diferencia < SAME_MASTER_DR): casi seguro el mismo máster en dos
        # discos (sencillo y álbum). Recomendar uno sería arbitrario: no se hace.
        drs = [i["dr"] for i in with_dr]
        same_master = len(drs) == len(items) and max(drs) - min(drs) < SAME_MASTER_DR
        if same_master:
            best = None
        for i in items:
            i["best"] = i["id"] == best
        items.sort(key=lambda i: -(i.get("dr") or -1))
        # Cabecera: el título más corto (el «limpio», sin «(2025 Remastered)»).
        title = min((r["title"] or "" for r in cluster), key=len) or cluster[0]["title"]
        groups.append({"title": title, "artist": cluster[0]["artist"], "items": items,
                       "same_master": same_master})
    groups.sort(key=lambda g: (g["artist"] or "", g["title"] or ""))
    return groups


def summary(lib: Library) -> dict[str, Any]:
    """El informe completo para la pestaña Salud."""
    ensure_schema(lib)
    q = lib.conn.execute
    total = q("SELECT COUNT(*) FROM tracks").fetchone()[0]
    rows = q("SELECT t.id, t.title, t.artist, t.album, t.codec, t.lossless, t.duration, "
             "t.sample_rate, t.bit_depth, t.cover_path, h.dr, h.lufs, h.lra, h.true_peak, "
             "h.decode_ok, h.md5, h.lossy_suspect, h.cutoff_khz, h.has_rg, h.error "
             "FROM tracks t JOIN track_health h ON h.track_id = t.id").fetchall()
    analyzed = len(rows)
    lossless = q("SELECT COUNT(*) FROM tracks WHERE lossless = 1").fetchone()[0]
    no_cover = q("SELECT COUNT(*) FROM tracks WHERE cover_path IS NULL OR cover_path = ''").fetchone()[0]

    drs = [r["dr"] for r in rows if r["dr"] is not None]
    lufs = [r["lufs"] for r in rows if r["lufs"] is not None]
    tps = [r["true_peak"] for r in rows if r["true_peak"] is not None]
    hist = Counter()
    for d in drs:
        for limit, label in DR_BUCKETS:
            if round(d) <= limit:
                hist[label] += 1
                break

    suspects = [_track_brief(r) for r in rows if r["lossless"] and r["lossy_suspect"]]
    corrupt = [dict(_track_brief(r), reason=("MD5 distinto" if r["md5"] == "mismatch"
                                              else (r["error"] or "errores al decodificar")))
               for r in rows if r["decode_ok"] == 0 or r["md5"] == "mismatch"]

    # DR por álbum = media de sus pistas (así lo define el DR meter clásico).
    albums: dict[tuple, list] = {}
    for r in rows:
        if r["album"] and r["dr"] is not None:
            albums.setdefault((r["album"], r["artist"]), []).append(r)
    album_dr = sorted(
        ({"album": a, "artist": ar, "dr": round(sum(x["dr"] for x in rs) / len(rs), 1), "n": len(rs),
          "cover_path": next((x["cover_path"] for x in rs if x["cover_path"]), None)}
         for (a, ar), rs in albums.items() if len(rs) >= 2),
        key=lambda x: -x["dr"])

    return {
        "total": total,
        "analyzed": analyzed,
        "pending": len(pending(lib)),
        "lossless": lossless,
        "lossy": total - lossless,
        "no_cover": no_cover,
        "no_replaygain": sum(1 for r in rows if not r["has_rg"]),
        "md5_unverifiable": sum(1 for r in rows if r["md5"] == "none"),
        "dr_avg": round(sum(drs) / len(drs), 1) if drs else None,
        "lufs_avg": round(sum(lufs) / len(lufs), 1) if lufs else None,
        "over_0dbtp": sum(1 for t in tps if t > 0),
        "dr_hist": [{"label": label, "n": hist.get(label, 0)} for _, label in DR_BUCKETS],
        "suspects": sorted(suspects, key=lambda s: s.get("cutoff_khz") or 0),
        "corrupt": corrupt,
        "albums_best": album_dr[:6],
        "albums_worst": list(reversed(album_dr[-6:])) if len(album_dr) > 6 else [],
        "versions": versions(lib),
    }


def track_health(lib: Library, track_id: int) -> dict[str, Any] | None:
    """Lo medido de una pista (para la ficha técnica de Reproduciendo)."""
    ensure_schema(lib)
    r = lib.conn.execute("SELECT * FROM track_health WHERE track_id = ?", (track_id,)).fetchone()
    return dict(r) if r else None
