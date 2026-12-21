"""AutoEq por curva.

Hasta ahora solo se importaba un ParametricEQ.txt ya calculado (headphones.py).
Aquí se calcula: se lee una medición (CSV de AutoEq o de REW: frecuencia + dB) y
la curva objetivo (la columna `target` del CSV de AutoEq, otro CSV o plano), se
aplican los ajustes del usuario —más graves, inclinación de los agudos, tope de
realce— y se ajustan filtros paramétricos hasta que la corrección se parezca a la
que hace falta. El resultado se guarda como un preset más del selector AutoEq.

Los filtros se modelan con las fórmulas RBJ (Audio EQ Cookbook), que son las que
usan los `equalizer`, `bass` y `treble` de ffmpeg por los que suena el preset.
"""

from __future__ import annotations

import csv
import io
import re
from dataclasses import dataclass, field
from pathlib import Path

import numpy as np

FS = 48000.0
GRID = np.geomspace(20, 20000, 384)            # rejilla de trabajo (≈1/38 oct)
FIT_MAX_HZ = 16000.0                            # por encima la medición no es fiable
BASS_FC, TREBLE_FC, SHELF_Q = 105.0, 10000.0, 0.7
GAIN_MIN = -12.0


@dataclass
class Filter:
    kind: str       # "PK" | "LSC" | "HSC"
    fc: float
    gain: float
    q: float


@dataclass
class FitResult:
    filters: list[Filter]
    preamp: float
    rms_before: float
    rms_after: float
    freqs: list[float] = field(default_factory=list)
    wanted: list[float] = field(default_factory=list)     # corrección buscada (dB)
    got: list[float] = field(default_factory=list)        # la de los filtros (dB)


class FitError(ValueError):
    pass


# --- Lectura de curvas -------------------------------------------------------------


def read_curves(text: str) -> dict[str, np.ndarray]:
    """Columnas de un CSV de medición. Acepta el CSV de AutoEq (con cabecera
    `frequency,raw,…,target`) y exportaciones de REW (texto con `*` de
    comentario, separado por espacios, tabuladores, comas o punto y coma)."""
    lines = [ln for ln in text.splitlines() if ln.strip() and not ln.lstrip().startswith(("*", "#"))]
    if not lines:
        raise FitError("El archivo está vacío.")
    sample = "\n".join(lines[:5])
    delim = ";" if sample.count(";") > sample.count(",") else ("," if "," in sample else None)
    rows = list(csv.reader(io.StringIO("\n".join(lines)), delimiter=delim)) if delim \
        else [re.split(r"\s+", ln.strip()) for ln in lines]
    header = [h.strip().lower() for h in rows[0]]
    has_header = not _is_number(header[0])
    names = header if has_header else ["frequency", "raw"] + [f"c{i}" for i in range(2, len(header))]
    body = rows[1:] if has_header else rows
    cols: dict[str, list[float]] = {n: [] for n in names}
    for r in body:
        if len(r) < 2 or not _is_number(r[0]):
            continue
        for n, v in zip(names, r):
            cols[n].append(float(v) if _is_number(v) else np.nan)
    out = {n: np.asarray(v, dtype=float) for n, v in cols.items() if len(v) == len(cols[names[0]])}
    if "frequency" not in out:
        out["frequency"] = out.pop(names[0])
    if len(out["frequency"]) < 10:
        raise FitError("Hacen falta al menos 10 puntos de frecuencia.")
    return out


def _is_number(s: str) -> bool:
    try:
        float(s)
        return True
    except (TypeError, ValueError):
        return False


def on_grid(freq: np.ndarray, db: np.ndarray) -> np.ndarray:
    """Curva interpolada en la rejilla (en frecuencia logarítmica)."""
    ok = np.isfinite(freq) & np.isfinite(db) & (freq > 0)
    order = np.argsort(freq[ok])
    return np.interp(np.log(GRID), np.log(freq[ok][order]), db[ok][order])


def smooth(db: np.ndarray, octaves: float) -> np.ndarray:
    """Suavizado de fracción de octava (media móvil en la rejilla logarítmica)."""
    step = np.log2(GRID[1] / GRID[0])
    half = max(1, int(round(octaves / step / 2)))
    pad = np.pad(db, half, mode="edge")
    kernel = np.ones(2 * half + 1) / (2 * half + 1)
    return np.convolve(pad, kernel, mode="valid")


# --- Filtros RBJ ---------------------------------------------------------------------


def response(f: Filter, freqs: np.ndarray = GRID) -> np.ndarray:
    """Magnitud en dB de un biquad RBJ (la misma fórmula que ffmpeg)."""
    a = 10 ** (f.gain / 40)
    w0 = 2 * np.pi * f.fc / FS
    cw, alpha = np.cos(w0), np.sin(w0) / (2 * f.q)
    if f.kind == "PK":
        b = [1 + alpha * a, -2 * cw, 1 - alpha * a]
        den = [1 + alpha / a, -2 * cw, 1 - alpha / a]
    else:
        sa = 2 * np.sqrt(a) * alpha
        if f.kind == "LSC":
            b = [a * ((a + 1) - (a - 1) * cw + sa), 2 * a * ((a - 1) - (a + 1) * cw),
                 a * ((a + 1) - (a - 1) * cw - sa)]
            den = [(a + 1) + (a - 1) * cw + sa, -2 * ((a - 1) + (a + 1) * cw),
                   (a + 1) + (a - 1) * cw - sa]
        else:   # HSC
            b = [a * ((a + 1) + (a - 1) * cw + sa), -2 * a * ((a - 1) + (a + 1) * cw),
                 a * ((a + 1) + (a - 1) * cw - sa)]
            den = [(a + 1) - (a - 1) * cw + sa, 2 * ((a - 1) - (a + 1) * cw),
                   (a + 1) - (a - 1) * cw - sa]
    z = np.exp(-1j * 2 * np.pi * freqs / FS)
    h = (b[0] + b[1] * z + b[2] * z * z) / (den[0] + den[1] * z + den[2] * z * z)
    return 20 * np.log10(np.abs(h))


def total(filters: list[Filter], freqs: np.ndarray = GRID) -> np.ndarray:
    out = np.zeros_like(freqs, dtype=float)
    for f in filters:
        out += response(f, freqs)
    return out


# --- Ajuste ------------------------------------------------------------------------------


def wanted_correction(raw: np.ndarray, target: np.ndarray, *, bass_db: float = 0.0,
                      tilt: float = 0.0, max_gain: float = 6.0) -> np.ndarray:
    """Corrección buscada en la rejilla: objetivo (con los ajustes) menos medición."""
    tgt = target + bass_db * _shelf_unit("LSC", BASS_FC) + tilt * np.log2(GRID / 1000)
    err = tgt - raw
    # Misma referencia en los medios: el EQ no debe subir o bajar todo a la vez.
    mids = (GRID >= 200) & (GRID <= 2000)
    err = err - err[mids].mean()
    # Suavizado: 1/6 de octava, y 1/3 por encima de 8 kHz (ahí la medición
    # depende de cómo se coloque el auricular y perseguir picos estrechos empeora).
    soft, treble = smooth(err, 1 / 6), smooth(err, 1 / 3)
    blend = np.clip((np.log2(GRID / 6000)) / 1.0, 0, 1)
    err = soft * (1 - blend) + treble * blend
    return np.clip(err, GAIN_MIN, max_gain)


def _shelf_unit(kind: str, fc: float) -> np.ndarray:
    """Forma de un estante de 1 dB (para sumar «+N dB de graves» al objetivo)."""
    return response(Filter(kind, fc, 1.0, SHELF_Q))


def fit(freq: np.ndarray, raw: np.ndarray, target: np.ndarray | None = None, *,
        bass_db: float = 0.0, tilt: float = 0.0, max_gain: float = 6.0,
        n_filters: int = 10) -> FitResult:
    """Ajusta los filtros. `target` None = objetivo plano (la medición ya compensada)."""
    from scipy.optimize import least_squares

    n_filters = int(max(3, min(20, n_filters)))
    max_gain = float(max(0.0, min(12.0, max_gain)))
    raw_g = on_grid(np.asarray(freq, float), np.asarray(raw, float))
    tgt_g = on_grid(np.asarray(freq, float), np.asarray(target, float)) if target is not None \
        else np.zeros_like(GRID)
    want = wanted_correction(raw_g, tgt_g, bass_db=bass_db, tilt=tilt, max_gain=max_gain)
    weight = (GRID <= FIT_MAX_HZ).astype(float)

    # Arranque voraz: estantes en sus sitios y cada pico donde más error queda.
    filters = [Filter("LSC", BASS_FC, 0.0, SHELF_Q), Filter("HSC", TREBLE_FC, 0.0, SHELF_Q)]
    resid = want.copy()
    for _ in range(n_filters - 2):
        i = int(np.argmax(np.abs(resid) * weight))
        g = float(np.clip(resid[i], GAIN_MIN, max_gain))
        f = Filter("PK", float(GRID[i]), g, 1.4)
        filters.append(f)
        resid -= response(f)

    # Afinado conjunto: frecuencias (en log), ganancias y Q de los picos.
    def pack(fs: list[Filter]) -> np.ndarray:
        v = [fs[0].gain, fs[1].gain]
        for f in fs[2:]:
            v += [np.log(f.fc), f.gain, np.log(f.q)]
        return np.asarray(v)

    def unpack(v: np.ndarray) -> list[Filter]:
        out = [Filter("LSC", BASS_FC, float(v[0]), SHELF_Q), Filter("HSC", TREBLE_FC, float(v[1]), SHELF_Q)]
        for k in range(2, len(v), 3):
            out.append(Filter("PK", float(np.exp(v[k])), float(v[k + 1]), float(np.exp(v[k + 2]))))
        return out

    lo, hi = [GAIN_MIN, GAIN_MIN], [max_gain, max_gain]
    for _ in filters[2:]:
        lo += [np.log(20), GAIN_MIN, np.log(0.18)]
        hi += [np.log(FIT_MAX_HZ), max_gain, np.log(6.0)]
    x0 = np.clip(pack(filters), lo, hi)
    sol = least_squares(lambda v: (total(unpack(v)) - want) * weight, x0, bounds=(lo, hi),
                        max_nfev=400)
    filters = [f for f in unpack(sol.x) if abs(f.gain) >= 0.05]
    got = total(filters)
    m = weight > 0
    rms_before = float(np.sqrt(np.mean(want[m] ** 2)))
    rms_after = float(np.sqrt(np.mean((want - got)[m] ** 2)))
    # Preamp: lo que más sube la corrección, en negativo (nunca recorta).
    preamp = -max(0.0, float(total(filters, np.geomspace(20, 20000, 2000)).max()))
    return FitResult(filters, round(preamp - 0.1, 1) if preamp else 0.0,
                     round(rms_before, 2), round(rms_after, 2),
                     [round(float(x), 1) for x in GRID], [round(float(x), 2) for x in want],
                     [round(float(x), 2) for x in got])


def to_parametric_eq(res: FitResult) -> str:
    """Texto ParametricEQ.txt (formato de AutoEq / Equalizer APO)."""
    out = [f"Preamp: {res.preamp:.1f} dB"]
    for i, f in enumerate(res.filters, start=1):
        out.append(f"Filter {i}: ON {f.kind} Fc {f.fc:.0f} Hz Gain {f.gain:.1f} dB Q {f.q:.2f}")
    return "\n".join(out) + "\n"


def fit_file(path: str | Path, *, target_path: str | Path | None = None, **opts) -> FitResult:
    """Ajuste desde un archivo: usa su columna `target` si la trae, si no
    `target_path`, y si tampoco hay, un objetivo plano."""
    cols = read_curves(Path(path).read_text(encoding="utf-8", errors="replace"))
    freq = cols["frequency"]
    raw = cols.get("raw")
    if raw is None:
        others = [k for k in cols if k != "frequency"]
        raw = cols[others[0]]
    target = cols.get("target")
    if target_path:
        tcols = read_curves(Path(target_path).read_text(encoding="utf-8", errors="replace"))
        tk = "target" if "target" in tcols else next(k for k in tcols if k != "frequency")
        target = np.interp(np.log(freq), np.log(tcols["frequency"]), tcols[tk])
    return fit(freq, raw, target, **opts)
