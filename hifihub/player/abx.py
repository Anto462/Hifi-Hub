"""Prueba ABX.

Dos modos:
- "files": A = la pista que suena, B = otro archivo (otro máster, otro formato).
  B se carga como pista de audio EXTERNA en el mismo mpv: cambiar entre A y B es
  cambiar `aid`, medido en 0,5 ms y sin perder la posición.
- "dsp": A = sin DSP, B = con la cadena DSP actual (EQ, AutoEq, convolución…).

Lo que separa un ABX de una impresión:
1. Nivel igualado. Lo que suena más fuerte siempre parece «mejor». Se mide la
   sonoridad integrada (EBU R128) de cada lado con ffmpeg y se baja el más fuerte.
2. Alineación. Dos másters casi nunca empiezan en la misma muestra. Se busca el
   desfase por correlación cruzada y, si hace falta, se crea una copia alineada
   de B (FLAC temporal: sin pérdida respecto a B decodificado) que se borra al acabar.
3. Ciego de verdad. En cada ensayo X es A o B al azar (SystemRandom); el usuario
   escucha A, B y X cuantas veces quiera y responde. Las identidades no se
   revelan hasta el final.
4. Estadística. p = probabilidad de acertar al menos así adivinando (binomial
   0,5). p < 0,05 = diferencia audible con confianza razonable.
"""

from __future__ import annotations

import math
import random
import re
import subprocess
from pathlib import Path
from typing import Any

from hifihub import paths


class ABXError(RuntimeError):
    pass


# --- Medidas con ffmpeg -------------------------------------------------------------

def integrated_lufs(path: Path | str, graph: str | None = None,
                    start: float | None = None, duration: float | None = None) -> float:
    """Sonoridad integrada de un archivo (opcionalmente tras una cadena lavfi)."""
    cmd = [str(paths.ffmpeg_exe()), "-hide_banner", "-nostats"]
    if start:
        cmd += ["-ss", f"{max(0.0, start):.3f}"]
    if duration:
        cmd += ["-t", f"{duration:.3f}"]
    af = "ebur128=framelog=quiet"
    if graph:
        af = f"{graph},{af}"
    cmd += ["-i", str(path), "-map", "0:a:0", "-af", af, "-f", "null", "-"]
    res = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace")
    m = re.search(r"I:\s*([-\d.]+) LUFS", res.stderr)
    if not m:
        raise ABXError("No se pudo medir la sonoridad: " + (res.stderr.strip().splitlines() or ["?"])[-1])
    return float(m.group(1))


def _mono(path: Path | str, seconds: float, rate: int):
    import numpy as np

    res = subprocess.run(
        [str(paths.ffmpeg_exe()), "-v", "error", "-t", f"{seconds}", "-i", str(path),
         "-map", "0:a:0", "-ac", "1", "-ar", str(rate), "-f", "f32le", "-"],
        capture_output=True)
    return np.frombuffer(res.stdout, dtype=np.float32).astype(np.float64)


def find_offset(a: Path | str, b: Path | str, seconds: float = 60.0, rate: int = 4000,
                max_lag: float = 5.0) -> tuple[float, float]:
    """Desfase de B respecto a A (segundos; >0 = en B todo llega más tarde).

    Devuelve (desfase, confianza 0..1). La confianza es la correlación normalizada
    del pico: por debajo de ~0,3 no son la misma grabación (o no se parecen).
    """
    import numpy as np

    x, y = _mono(a, seconds + max_lag, rate), _mono(b, seconds + max_lag, rate)
    n = min(len(x), len(y))
    if n < rate:
        return 0.0, 0.0
    x, y = x[:n] - x[:n].mean(), y[:n] - y[:n].mean()
    size = 1 << int(math.ceil(math.log2(2 * n)))
    corr = np.fft.irfft(np.fft.rfft(y, size) * np.conj(np.fft.rfft(x, size)), size)
    lags = np.concatenate([corr[: int(max_lag * rate) + 1], corr[-int(max_lag * rate):]])
    idx = int(np.argmax(lags))
    lag = idx if idx <= max_lag * rate else idx - len(lags)
    norm = math.sqrt(float(np.dot(x, x)) * float(np.dot(y, y))) or 1.0
    return lag / rate, float(lags[idx] / norm)


def aligned_copy(b: Path | str, offset: float, out_dir: Path) -> Path:
    """Copia de B desplazada `offset` s para que coincida con A (FLAC temporal)."""
    out_dir.mkdir(parents=True, exist_ok=True)
    out = out_dir / f"abx_b_{abs(hash((str(b), offset))) % 10**8}.flac"
    if offset > 0:
        af = f"atrim=start={offset:.4f},asetpts=PTS-STARTPTS"
    else:
        ms = int(round(-offset * 1000))
        af = f"adelay={ms}:all=1"
    res = subprocess.run(
        [str(paths.ffmpeg_exe()), "-v", "error", "-y", "-i", str(b), "-map", "0:a:0", "-af", af,
         "-c:a", "flac", "-sample_fmt", "s32", "-bits_per_raw_sample", "24", str(out)],
        capture_output=True, text=True, encoding="utf-8", errors="replace")
    if res.returncode != 0 or not out.exists():
        raise ABXError("No se pudo alinear B: " + res.stderr.strip()[-200:])
    return out


def binomial_p(correct: int, total: int) -> float:
    """P(acertar >= `correct` de `total` adivinando al 50 %)."""
    if total <= 0:
        return 1.0
    return sum(math.comb(total, k) for k in range(correct, total + 1)) / 2 ** total


# --- Sesión ------------------------------------------------------------------------

ALIGN_MIN = 0.02          # s: por debajo no merece una copia
CONFIDENCE_MIN = 0.3


class ABXSession:
    def __init__(self, controller: Any, mode: str, trials: int = 10, path_b: str | None = None):
        if mode not in ("files", "dsp"):
            raise ABXError("Modo ABX desconocido.")
        track = controller.current_track()
        if not track or not track.get("path"):
            raise ABXError("Pon a sonar la pista A antes de empezar.")
        if mode == "files" and not path_b:
            raise ABXError("Elige el archivo B.")
        if mode == "dsp" and not controller.dsp_graph():
            raise ABXError("No hay ningún DSP activo que comparar (EQ, auriculares, convolución…).")
        self.ctrl = controller
        self.mode = mode
        self.trials = max(4, min(32, int(trials)))
        self.path_a = track["path"]
        self.path_b = path_b
        self.info: dict[str, Any] = {}
        self.gain = {"A": 0.0, "B": 0.0}
        self.answers: list[dict[str, Any]] = []
        self.x: str | None = None
        self.current: str | None = None
        self._rng = random.SystemRandom()
        self._tmp: Path | None = None
        self._b_aid: int | None = None
        self._saved: dict[str, Any] = {}
        self.active = False

    # --- preparación y arranque ---

    def prepare(self) -> dict[str, Any]:
        """Mide niveles (y en "files" alinea). Puede tardar 1–3 s."""
        if self.mode == "files":
            la, lb = integrated_lufs(self.path_a), integrated_lufs(self.path_b)
            offset, conf = find_offset(self.path_a, self.path_b)
            b_play = self.path_b
            aligned = False
            if conf >= CONFIDENCE_MIN and abs(offset) >= ALIGN_MIN:
                self._tmp = paths.CONFIG_DIR / "abx_tmp"
                b_play = str(aligned_copy(self.path_b, offset, self._tmp))
                aligned = True
            self.info = {"lufs_a": la, "lufs_b": lb, "offset_ms": round(offset * 1000),
                         "match": round(conf, 2), "aligned": aligned,
                         "same_recording": conf >= CONFIDENCE_MIN}
            self._b_play = b_play
        else:
            pos = float(self.ctrl._player._mpv.time_pos or 0)
            graph = self.ctrl.dsp_graph()
            la = integrated_lufs(self.path_a, None, start=pos, duration=30)
            lb = integrated_lufs(self.path_a, graph, start=pos, duration=30)
            self.info = {"lufs_a": la, "lufs_b": lb}
        la, lb = self.info["lufs_a"], self.info["lufs_b"]
        # Se baja el más fuerte (nunca se sube: no puede recortar).
        self.gain = {"A": min(0.0, lb - la), "B": min(0.0, la - lb)}
        self.info.update(gain_a_db=round(self.gain["A"], 2), gain_b_db=round(self.gain["B"], 2))
        return self.info

    def begin(self) -> dict[str, Any]:
        m = self.ctrl._player._mpv
        self._saved = {"volume": self.ctrl._volume, "rg": self.ctrl._replaygain_mode}
        if self.mode == "files":
            # El nivel lo iguala la sesión; ReplayGain trataría distinto a cada lado.
            self.ctrl._player.set_replaygain("no")
            m.command("audio-add", self._b_play, "auto")
            self._b_aid = next((t["id"] for t in m.track_list
                                if t.get("type") == "audio" and t.get("external")), None)
            if self._b_aid is None:
                raise ABXError("mpv no pudo cargar el archivo B.")
        self.active = True
        self._new_trial()
        self.select("A")
        return self.state()

    def _new_trial(self) -> None:
        self.x = self._rng.choice("AB")

    # --- escucha ---

    def select(self, which: str) -> dict[str, Any]:
        """Hace sonar A, B o X (X = la que toque en este ensayo, oculta)."""
        if not self.active:
            raise ABXError("No hay una sesión ABX en curso.")
        which = which.upper()
        if which not in ("A", "B", "X"):
            raise ABXError("Elige A, B o X.")
        side = self.x if which == "X" else which
        if self.mode == "files":
            self.ctrl._player._mpv["aid"] = 1 if side == "A" else self._b_aid
        else:
            bypass = side == "A"
            if self.ctrl._dsp_bypass != bypass:
                self.ctrl._dsp_bypass = bypass
                self.ctrl._rebuild_af()
        vol = self._saved["volume"] * 10 ** (self.gain[side] / 60)   # curva cúbica de mpv
        self.ctrl._player.set_volume(vol)
        self.current = which
        return self.state()

    def answer(self, guess: str) -> dict[str, Any]:
        """El usuario dice qué es X. Pasa al siguiente ensayo (o termina)."""
        guess = guess.upper()
        if not self.active or guess not in ("A", "B"):
            raise ABXError("Respuesta no válida.")
        self.answers.append({"x": self.x, "guess": guess, "ok": guess == self.x})
        if len(self.answers) >= self.trials:
            return self.finish()
        self._new_trial()
        self.select("X")
        return self.state()

    def state(self) -> dict[str, Any]:
        return {"active": self.active, "mode": self.mode, "trial": len(self.answers) + 1,
                "trials": self.trials, "playing": self.current, "info": self.info}

    # --- final ---

    def result(self) -> dict[str, Any]:
        n = len(self.answers)
        k = sum(a["ok"] for a in self.answers)
        p = binomial_p(k, n)
        if n == 0:
            verdict = "Sin respuestas."
        elif p < 0.05:
            verdict = "Diferencia audible: es muy improbable acertar tanto por azar."
        else:
            verdict = "No se distingue de forma fiable: estos aciertos caben en el azar."
        return {"correct": k, "total": n, "p_value": round(p, 4), "verdict": verdict,
                "answers": self.answers, "info": self.info}

    def finish(self) -> dict[str, Any]:
        res = self.result()
        self.close()
        res["done"] = True
        return res

    def close(self) -> None:
        """Deja el reproductor como estaba (volumen, ReplayGain, DSP, pistas)."""
        if not self._saved:
            return
        m = self.ctrl._player._mpv
        try:
            if self.mode == "files" and self._b_aid is not None:
                # Medido: quitar la pista que suena deja mpv sin pista seleccionada
                # (se queda parado). Primero se vuelve a A y luego se quita B.
                m["aid"] = 1
                m.command("audio-remove", self._b_aid)
            if self.ctrl._dsp_bypass:
                self.ctrl._dsp_bypass = False
                self.ctrl._rebuild_af()
            self.ctrl._player.set_replaygain(self._saved["rg"])
            self.ctrl._player.set_volume(self._saved["volume"])
        finally:
            self.active = False
            self._saved = {}
            if self._tmp is not None:
                for f in self._tmp.glob("abx_b_*.flac"):
                    try:
                        f.unlink()
                    except OSError:
                        pass   # mpv aún lo tiene abierto: se borrará en la próxima sesión
