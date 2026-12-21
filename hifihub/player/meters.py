"""Medidores en vivo.

Filtros de ffmpeg sobre la MISMA señal que suena:
- `astats` (por bloque y por canal): pico y RMS → barras L/R.
- `ebur128` con true peak: sonoridad momentánea (M), de corto plazo (S),
  integrada (I) y true peak MÁXIMO (acumulado desde que empieza la medida).

Los filtros NO van dentro de la reproducción (MeterFeed). Al principio iban al
final de la cadena de libmpv, pero meterlos o quitarlos cambia el formato
de la cadena (s16 → double) y mpv la reconstruye, tirando lo que tenía en el
búfer: al pasar de Medidores a Letras se oía una interferencia. Ahora un ffmpeg
aparte, a baja prioridad, decodifica el mismo archivo con la misma cadena DSP
(medido a 240s de audio en 1,1 s, 222× tiempo real) y los medidores muestran el
valor del instante que suena según `time-pos`. La reproducción no se entera, y
abrir los medidores ya no rompe el bit-perfect.

A lo medido se le suma la ganancia que mpv aplica DESPUÉS del DSP, calculada igual
que mpv: ganancia ReplayGain + preamp, limitada a 1/pico (replaygain-clip=no), y
el volumen con su curva cúbica (amplitud = (vol/100)^3).
"""

from __future__ import annotations

import bisect
import math
import re
import subprocess
import sys
import threading
from pathlib import Path
from typing import Any, Callable

METER_FILTERS = ("astats=metadata=1:reset=1:measure_perchannel=Peak_level+RMS_level"
                 ":measure_overall=none,ebur128=metadata=1:peak=true")
# Etiqueta de la cadena lavfi de la app. Ya no la usan los medidores: la usa la
# sonoridad ISO 226 para cambiar su curva en caliente con `af-command`.
METER_LABEL = "meter"
SILENCE_DB = -90.0


def _db(x: float | None) -> float:
    if x is None or x <= 0 or math.isnan(x):
        return SILENCE_DB
    return 20 * math.log10(x)


def _num(v: Any) -> float | None:
    try:
        f = float(v)
        return None if math.isnan(f) else f
    except (TypeError, ValueError):
        return None


# --- ReplayGain de la pista (para la ganancia posterior) ---------------------------

_RG_NUM = re.compile(r"[-+]?\d+(?:\.\d+)?")


def read_replaygain(path: Path | str) -> dict[str, float | None]:
    """Ganancias y picos ReplayGain del archivo (None si faltan).

    Acepta Vorbis/APE (`REPLAYGAIN_*`), ID3 (`TXXX:REPLAYGAIN_*`), MP4
    (`----:com.apple.iTunes:REPLAYGAIN_*`) y las ganancias R128 de Opus
    (Q7.8 respecto a −23 LUFS; +5 dB para la referencia de ReplayGain 2).
    """
    out: dict[str, float | None] = {"track_gain": None, "track_peak": None,
                                     "album_gain": None, "album_peak": None}
    try:
        from mutagen import File as MutagenFile

        audio = MutagenFile(str(path))
    except Exception:  # noqa: BLE001
        return out
    if audio is None or audio.tags is None:
        return out
    for key in list(audio.tags.keys()):
        k = str(key).upper()
        val = audio.tags[key]
        if isinstance(val, list):
            val = val[0] if val else None
        text = getattr(val, "text", val)
        if isinstance(text, list):
            text = text[0] if text else None
        if isinstance(text, bytes):
            text = text.decode("utf-8", "replace")
        m = _RG_NUM.search(str(text)) if text is not None else None
        if not m:
            continue
        num = float(m.group())
        for name in out:
            if k.endswith("REPLAYGAIN_" + name.upper()):
                out[name] = num
        if k.endswith("R128_TRACK_GAIN") and out["track_gain"] is None:
            out["track_gain"] = num / 256 + 5
        if k.endswith("R128_ALBUM_GAIN") and out["album_gain"] is None:
            out["album_gain"] = num / 256 + 5
    return out


def post_gain_db(rg: dict[str, float | None], mode: str, preamp: float, volume: float) -> float:
    """Ganancia que mpv aplica DESPUÉS de los medidores (dB)."""
    gain = 0.0
    if mode in ("track", "album"):
        g = rg.get(f"{mode}_gain")
        p = rg.get(f"{mode}_peak")
        if g is None and mode == "album":           # mpv cae a la de pista
            g, p = rg.get("track_gain"), rg.get("track_peak")
        if g is not None:
            gain = g + preamp
            if p and p > 0:                          # replaygain-clip=no: no recortar
                gain = min(gain, -20 * math.log10(p))
    vol = max(0.0, min(100.0, float(volume)))
    vol_db = SILENCE_DB if vol <= 0 else 60 * math.log10(vol / 100)
    return gain + vol_db


# --- Lectura de af-metadata ----------------------------------------------------------

def parse(md: dict[str, Any] | None, gain_db: float = 0.0) -> dict[str, Any] | None:
    """Convierte la metadata cruda en valores de salida (dB, ya con la ganancia)."""
    if not md:
        return None

    def ch(stat: str, i: int) -> float:
        v = _num(md.get(f"lavfi.astats.{i}.{stat}"))
        return SILENCE_DB if v is None else max(SILENCE_DB, v + gain_db)

    tp_lin = _num(md.get("lavfi.r128.true_peak"))
    tp = _db(tp_lin) + gain_db if tp_lin else SILENCE_DB

    def lufs(key: str) -> float | None:
        v = _num(md.get(key))
        return None if v is None or v < -70 else round(v + gain_db, 1)

    out = {
        "peak": [round(ch("Peak_level", 1), 1), round(ch("Peak_level", 2), 1)],
        "rms": [round(ch("RMS_level", 1), 1), round(ch("RMS_level", 2), 1)],
        "m": lufs("lavfi.r128.M"),
        "s": lufs("lavfi.r128.S"),
        "i": lufs("lavfi.r128.I"),
        "tp_max": round(tp, 1),
        "gain_db": round(gain_db, 1),
    }
    out["clip"] = out["tp_max"] > 0.0
    return out


class MeterPoller:
    """Lee los medidores a `hz` en un hilo y entrega los valores ya procesados."""

    def __init__(self, read: Callable[[], dict | None], gain: Callable[[], float],
                 deliver: Callable[[dict], None], active: Callable[[], bool], hz: float = 10.0):
        self._read, self._gain, self._deliver, self._active = read, gain, deliver, active
        self._period = 1.0 / hz
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._loop, name="hifihub-meters", daemon=True)

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()

    def _loop(self) -> None:
        while not self._stop.wait(self._period):
            if not self._active():
                continue                     # en pausa no hay nada que medir
            try:
                data = parse(self._read(), self._gain())
            except Exception:  # noqa: BLE001 — un fallo de lectura no corta el audio
                data = None
            if data:
                self._deliver(data)


# --- Medida en paralelo (fuera de la reproducción) -----------------------------------

_FRAME = re.compile(r"pts_time:([-\d.]+)")
# Baja prioridad y sin ventana de consola: la medida cede la CPU a todo lo demás.
_FLAGS = (0x00004000 | 0x08000000) if sys.platform == "win32" else 0   # BELOW_NORMAL | NO_WINDOW


class MeterFeed:
    """Mide en paralelo lo que suena, sin tocar la cadena de reproducción.

    `sync(path, graph, pos)` (re)lanza la medida si cambió la pista o la cadena
    DSP, o si la posición quedó fuera de lo medido (un salto); `read(pos)` da la
    metadata del bloque que suena en `pos`, con las mismas claves que daba
    `af-metadata`, así que `parse()` sirve igual.
    """

    # Margen por delante de lo medido antes de considerar que hubo un salto.
    AHEAD = 1.0

    def __init__(self, ffmpeg: str | None = None) -> None:
        if ffmpeg is None:
            from hifihub import paths

            ffmpeg = str(paths.ffmpeg_exe())
        self._ffmpeg = ffmpeg
        self._lock = threading.Lock()
        self._proc: subprocess.Popen | None = None
        self._key: tuple | None = None
        self._start = 0.0
        self._times: list[float] = []
        self._data: list[dict[str, str]] = []
        self._running = False

    def sync(self, path: str | None, graph: str, pos: float | None) -> None:
        if not path or pos is None or "://" in path:
            return                       # sin pista, o un stream: no se mide
        key = (path, graph)
        with self._lock:
            last = self._times[-1] if self._times else self._start
            inside = self._start - 0.25 <= pos <= (last + self.AHEAD if not self._running
                                                   else max(last, self._start) + 30)
        if key == self._key and inside:
            return
        self.start(path, graph, pos)

    def start(self, path: str, graph: str, pos: float) -> None:
        self.stop()
        filters = f"{graph},{METER_FILTERS}" if graph else METER_FILTERS
        cmd = [self._ffmpeg, "-hide_banner", "-nostats", "-v", "error"]
        if pos > 0.05:
            cmd += ["-ss", f"{pos:.3f}"]
        cmd += ["-i", path, "-vn", "-af", f"{filters},ametadata=mode=print:file=-", "-f", "null", "-"]
        try:
            proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                    stdin=subprocess.DEVNULL, creationflags=_FLAGS)
        except OSError:
            return
        with self._lock:
            self._proc, self._key, self._start = proc, (path, graph), max(0.0, pos)
            self._times, self._data, self._running = [], [], True
        threading.Thread(target=self._reader, args=(proc,), name="hifihub-meterfeed",
                         daemon=True).start()

    def _reader(self, proc: subprocess.Popen) -> None:
        cur: dict[str, str] | None = None
        t = 0.0
        for raw in proc.stdout:              # type: ignore[union-attr]
            line = raw.decode("utf-8", "replace").strip()
            if line.startswith("frame:"):
                m = _FRAME.search(line)
                if cur is not None:
                    self._push(proc, t, cur)
                cur, t = {}, (float(m.group(1)) if m else t)
            elif cur is not None and "=" in line:
                k, v = line.split("=", 1)
                cur[k] = v
        if cur is not None:
            self._push(proc, t, cur)
        with self._lock:
            if proc is self._proc:
                self._running = False

    def _push(self, proc: subprocess.Popen, t: float, md: dict[str, str]) -> None:
        with self._lock:
            if proc is not self._proc:
                return                       # medida vieja (se relanzó entretanto)
            self._times.append(self._start + t)
            self._data.append(md)

    def read(self, pos: float | None) -> dict[str, str] | None:
        if pos is None:
            return None
        with self._lock:
            i = bisect.bisect_right(self._times, pos) - 1
            return self._data[i] if i >= 0 else None

    def reset(self) -> None:
        """Olvida lo medido: la próxima lectura vuelve a empezar (acumulados a 0)."""
        self.stop()

    def stop(self) -> None:
        with self._lock:
            proc, self._proc, self._key = self._proc, None, None
            self._times, self._data, self._running = [], [], False
        if proc is not None and proc.poll() is None:
            try:
                proc.kill()
            except OSError:
                pass
