"""Controller maestro que une la cola, el motor libmpv y la biblioteca.

Mantiene la cola espejada para la UI, aplica shuffle/repeat, marca reproducciones
y traduce los eventos crudos de mpv a eventos de alto nivel para el frontend.
"""

from __future__ import annotations

import random
import threading
import time
from pathlib import Path
from typing import Any, Callable

from hifihub.library.db import Library
from hifihub.player.dsp import Equalizer
from hifihub.player.mpv_backend import MpvPlayer

EventCallback = Callable[[str, dict], None]

REPEAT_OFF, REPEAT_ALL, REPEAT_ONE = "off", "all", "one"
# Motivos de fin de archivo de mpv (MpvEventEndFile) que cierran la cola: EOF (fin
# natural de la pista) y ERROR (no se pudo abrir: mpv se queda inactivo, sin audio).
END_EOF, END_ERROR = 0, 4
END_FINAL = (END_EOF, END_ERROR)
# Extensiones DSD: ffmpeg las decodifica a PCM a 1/8 de la tasa de bits (DSD64 →
# 352,8 kHz) con todo el ruido ultrasónico del DSD encima de ≈25 kHz.
DSD_EXTS = (".dsf", ".dff")
# Sobremuestreo elegido (solo en exclusivo): soxr a 33 bits, la precisión máxima,
# con salida s32 y dither TPDF. Va DENTRO de la cadena lavfi y no con las opciones
# globales de mpv: medido, `audio-samplerate` sola deja la salida en s16 con una
# fuente de 16 bits (recuantiza sin dither), y `audio-format` no se puede devolver
# a automático una vez fijado. El ffmpeg incluido no ofrece fase mínima en soxr:
# es fase lineal, y así se dice en la interfaz.
UPSAMPLE_FILTER = ("aresample={rate}:resampler=soxr:precision=33:cheby=1"
                   ":osf=s32:dither_method=triangular")
# Nombre de la instancia del firequalizer cuando la sonoridad ISO 226 está activa:
# af-command necesita el nombre COMPLETO («firequalizer@eq») para encontrarla.
EQ_INSTANCE = "eq"


def _row_to_track(row) -> dict[str, Any]:
    return {
        "id": row["id"],
        "path": row["path"],
        "title": row["title"],
        "artist": row["artist"],
        "album": row["album"],
        "duration": row["duration"],
        "cover_path": row["cover_path"],
        # Ficha técnica (specs reales medidas al escanear).
        "codec": row["codec"],
        "sample_rate": row["sample_rate"],
        "bit_depth": row["bit_depth"],
        "bit_rate": row["bit_rate"],
        "lossless": bool(row["lossless"]),
    }


class PlaybackController:
    def __init__(
        self,
        library: Library,
        on_event: EventCallback | None = None,
        ao: str | None = None,
        enable_smtc: bool = False,
        scrobbler: Any = None,
    ) -> None:
        self.lib = library
        self._on_event = on_event
        self._queue: list[dict[str, Any]] = []
        self._index: int = -1
        self._shuffle = False
        self._repeat = REPEAT_OFF
        self._last_pos = -1
        self._volume = 100.0
        self._eq = Equalizer()
        self._headphone: str | None = None   # nombre del preset AutoEq activo
        self._crossfeed = 0.0                  # 0 = off, 0..1 intensidad
        self._replaygain_mode = "track"
        self._replaygain_preamp = 0.0
        self._exclusive = False
        # Ajustes de dispositivo.
        self._keepalive = True
        self._wait_open = 0.3
        self._limiter = False                  # red de seguridad de picos (opt-in)
        self._listening_mode = False           # prioriza el audio bajo carga
        self._session = False                  # sesión de escucha abierta: ídem
        self._solo_band: int | None = None     # banda aislada del EQ (afinar de oído)
        self._convolution: str | None = None   # ruta del IR activo
        self._hq_resampler = False             # soxr al convertir de frecuencia
        self._underruns = 0                    # cortes de audio en esta sesión
        # Temporizador para dormir: "time" (minutos, con fundido), "track" (al
        # acabar la pista) o "album" (al acabar el álbum que suena).
        self._sleep_mode: str | None = None
        self._sleep_album: str | None = None
        self._sleep_ends = 0.0                 # time.time() en que se apaga ("time")
        self._sleep_timer: Any = None          # threading.Timer en curso
        # Medidores en vivo (player/meters.py): solo con su pestaña abierta. Miden
        # en paralelo (MeterFeed), fuera de la cadena de reproducción.
        self._meters = False
        self._meter_poller: Any = None
        self._meter_feed: Any = None
        self._graph_now = ""                   # cadena DSP que suena (para medirla igual)
        self._rg_cache: dict[str, dict] = {}   # tags ReplayGain por ruta
        # Sesión ABX en curso (player/abx.py): mientras dure, manda sobre el DSP.
        self._dsp_bypass = False
        # Volumen: tope (protección de oídos), subida gradual al empezar a sonar y
        # modo «volumen en el DAC» (fijo al 100 %, el nivel lo lleva el DAC).
        self._volume_max = 100.0
        self._volume_ramp = False
        self._ramp_gen = 0                     # cada cambio invalida la subida en curso
        self._dac_volume = False
        self._volume_before_dac = 100.0        # se recupera al salir del modo DAC
        # Compensación de sonoridad ISO 226 (player/loudness_iso.py).
        self._loudness = False
        self._loudness_ref = 80.0              # fon que se oyen con el volumen al 100 %
        self._loudness_phon: float | None = None   # nivel de escucha aplicado ahora
        # Salida en exclusivo: sobremuestreo fijo (0 = la frecuencia de cada pista)
        # y PCM al que pasar el DSD (0 = nativo, 352,8 kHz para DSD64).
        self._upsample = 0
        self._dsd_rate = 88200
        # Pista retomada de la sesión anterior: ya se contó al escucharla, así que
        # su primer cambio de pista no vuelve a sumar una reproducción.
        self._resume_id: int | None = None
        self._resume_announced = False   # ¿ya llegó su primer playlist-pos?
        # Índice al que debe llegar mpv tras restore(): en un mpv recién creado llega
        # a veces antes un playlist-pos 0 inicial (medido: 4 de 15 arranques).
        self._await_pos: int | None = None
        # Índice que mpv anunciará como eco de un reordenamiento de la cola: ese
        # playlist-pos no es un cambio de pista y se ignora (ver move_in_queue).
        self._expect_pos: int | None = None
        # Scrobbling (Last.fm): seguimiento de cuánto sonó la pista actual.
        self._scrobbler = scrobbler
        self._played_track: dict[str, Any] | None = None
        self._played_started = 0.0
        self._played_secs = 0.0
        self._smtc = None
        # El player se crea AL FINAL: sus observadores llaman a _on_mpv_event,
        # que lee _smtc/_scrobbler/etc. — deben existir antes.
        self._player = MpvPlayer(on_event=self._on_mpv_event, ao=ao)
        self._player.file_options = self._file_options
        # Teclas multimedia / overlay de Windows (degradación elegante).
        if enable_smtc:
            from hifihub.player.smtc import MediaControls
            self._smtc = MediaControls({
                "play": self.resume,
                "pause": lambda: self._player.set_pause(True),
                "next": self.next,
                "prev": self.prev,
            })

    # --- API pública ----------------------------------------------------

    def play_tracks(self, rows, start: int = 0) -> None:
        self._queue = [_row_to_track(r) for r in rows]
        if not self._queue:
            return
        if self._shuffle:
            self._apply_shuffle(keep=start)
            start = 0
        self._index = start
        # Un mpv recién creado puede anunciar antes un playlist-pos 0 inicial
        # (medido 4/15): se ignoran los índices previos al pedido, como en restore().
        self._await_pos = start if start > 0 else None
        if not self.is_playing() or self._idle():
            self._ramp_in()
        self._player.load([t["path"] for t in self._queue], start)
        self._emit_track()

    def play_album(self, album: str | None) -> None:
        self.play_tracks(self.lib.album_tracks(album))

    def restore(self, rows, index: int = 0, position: float = 0.0, shuffle: bool = False,
                repeat: str = REPEAT_OFF, volume: float = 100.0, paused: bool = False) -> None:
        """Retoma una cola tal cual se dejó: mismo orden, pista, segundo y modos.

        El orden guardado YA es el barajado, así que el aleatorio solo se marca, no
        se vuelve a barajar. Emite `player:modes` para que la interfaz sincronice
        sus botones de aleatorio/repetir y el volumen. Con `paused` queda cargada
        en pausa.
        """
        self._queue = [_row_to_track(r) for r in rows]
        if not self._queue:
            return
        self._index = max(0, min(int(index), len(self._queue) - 1))
        self._shuffle = bool(shuffle)
        self._resume_id = self._queue[self._index].get("id")
        self._resume_announced = False
        self._await_pos = self._index if self._index > 0 else None
        self.set_volume(volume)
        if not paused:
            self._ramp_in()
        self._player.load_at([t["path"] for t in self._queue], self._index,
                             max(0.0, float(position or 0)))
        if paused:
            self._player.set_pause(True)
        else:
            # Si mpv ya estaba sin pausa no hay evento `pause`: se avisa a mano para
            # que los botones no se queden en «play» con el audio sonando.
            self._emit("player:state", {"playing": True})
        self.set_repeat(repeat)
        # Sin _emit_track(): load_at provoca UN único playlist-pos (medido) y es
        # ese evento el que la anuncia; llamarlo aquí lo duplicaría.
        self._emit("player:modes", {"shuffle": self._shuffle, "repeat": self._repeat,
                                    "volume": self._volume})

    def stop(self) -> None:
        """Detiene y vacía la cola: mpv suelta los archivos que tenía abiertos.

        Lo usa la API antes de reescribir el archivo que suena (tags, portada).
        El estado se avisa aquí, en orden: el `end-file` de esta parada llega
        asíncrono, pero con motivo ABORTED, y la rama end-file lo ignora.
        """
        self._queue = []
        self._index = -1
        self._player.stop()
        self._emit("player:state", {"playing": False})

    def flush_scrobble(self) -> None:
        """Decide el scrobble de la pista en curso cuando se cierra la app."""
        self._maybe_scrobble()

    def add_to_queue(self, rows) -> int:
        """Añade pistas al final de la cola sin interrumpir. Si no hay nada
        sonando, arranca la reproducción. Devuelve cuántas se añadieron."""
        tracks = [_row_to_track(r) for r in rows]
        if not tracks:
            return 0
        if not self._queue:
            self.play_tracks(rows)
            return len(tracks)
        for t in tracks:
            self._player.append_file(t["path"])
        self._queue.extend(tracks)
        self._emit("player:queue", self.get_queue())
        self._emit_neighbours()   # encolar cambia la "siguiente"
        return len(tracks)

    def move_in_queue(self, src: int, dst: int) -> bool:
        """Reordena la cola, permitiendo arrastrar las pistas dentro de la cola sin interrumpir la escucha.

        `dst` es la posición FINAL de la pista. Medido: mover entradas en mpv
        cambia su playlist-pos aunque siga sonando la misma pista; ese eco se
        marca en `_expect_pos` y se ignora, para no contar otra reproducción ni
        reiniciar la escena del tocadiscos. Solo se marca si el índice cambia de
        verdad. si no, mpv no avisa y el marcador se tragaría un cambio real.
        """
        n = len(self._queue)
        if not (0 <= src < n and 0 <= dst < n) or src == dst:
            return False
        cur = self._index
        if src == cur:
            new = dst
        elif src < cur <= dst:
            new = cur - 1
        elif dst <= cur < src:
            new = cur + 1
        else:
            new = cur
        self._queue.insert(dst, self._queue.pop(src))
        self._index = new
        if new != cur:
            self._expect_pos = new
        self._player.move(src, dst)
        self._emit("player:queue", self.get_queue())
        self._emit_neighbours()
        return True

    def current_path(self) -> str | None:
        t = self.current_track()
        return t["path"] if t else None

    def play_file(self, path: str) -> None:
        """Reproduce un archivo suelto (para preview A/B del estudio)."""
        self._queue = [{"id": None, "path": path, "title": Path(path).stem,
                        "artist": None, "album": None, "duration": None,
                        "cover_path": None, "codec": None, "sample_rate": None,
                        "bit_depth": None, "bit_rate": None, "lossless": False}]
        self._index = 0
        self._player.load([path], 0)

    def play_stream(self, info: dict) -> None:
        """«Escuchar antes de descargar»: una URL de audio directa (de yt-dlp).

        La URL de YouTube va ligada a las cabeceras con que se pidió: sin el mismo
        User-Agent el servidor la rechaza. Se fijan como opciones globales (el UA
        lleva comas y rompería la lista de opciones por archivo); con archivos
        locales no hacen nada. No se cuenta como escucha ni pisa la sesión
        guardada: la pista no tiene id de la biblioteca.
        """
        headers = info.get("headers") or {}
        m = self._player._mpv
        try:
            if headers.get("User-Agent"):
                m["user-agent"] = headers["User-Agent"]
            m["http-header-fields"] = [f"{k}: {v}" for k, v in headers.items()
                                       if k.lower() != "user-agent"]
        except Exception:  # noqa: BLE001 — sin cabeceras suele sonar igual
            pass
        bitrate = info.get("bitrate")
        self._queue = [{"id": None, "path": info["url"], "title": info.get("title"),
                        "artist": info.get("artist"), "album": info.get("album"),
                        "duration": info.get("duration"), "cover_path": None,
                        "codec": info.get("codec"), "sample_rate": info.get("sample_rate"),
                        "bit_depth": None, "bit_rate": int(bitrate * 1000) if bitrate else None,
                        "lossless": False, "stream": True, "page": info.get("page")}]
        self._index = 0
        if not self.is_playing() or self._idle():
            self._ramp_in()
        self._player.load([info["url"]], 0)
        self._emit_track()

    def set_scrobbler(self, scrobbler: Any) -> None:
        """Conecta/desconecta Last.fm en caliente (None = sin scrobbling).

        La pista en curso conserva su cronómetro: si se conecta a mitad de una
        canción, esa canción también cuenta al terminar."""
        self._scrobbler = scrobbler

    def toggle_pause(self) -> dict:
        if not self.is_playing():
            self._ramp_in()
        paused = self._player.toggle_pause()
        return {"playing": not paused}

    def resume(self) -> None:
        """Reanuda (teclas multimedia): con la subida gradual si está activa."""
        if not self.is_playing():
            self._ramp_in()
        self._player.set_pause(False)

    def next(self) -> None:
        self._player.next()

    def prev(self) -> None:
        self._player.prev()

    def play_index(self, index: int) -> None:
        """Salta a una posición concreta de la cola (panel de Cola)."""
        if 0 <= index < len(self._queue):
            self._player.play_index(index)

    def seek(self, seconds: float) -> None:
        self._player.seek(seconds)

    def set_volume(self, volume: float) -> None:
        """Fija el volumen respetando el tope y el modo «volumen en el DAC».

        Si el valor pedido se recorta, se avisa (`player:volume`) para que el
        deslizador de la interfaz no se quede en un valor que no suena.
        """
        requested = float(volume)
        volume = 100.0 if self._dac_volume else max(0.0, min(requested, self._volume_max))
        self._volume = volume
        self._ramp_gen += 1                    # mover el volumen manda sobre la subida
        self._player.set_volume(volume)
        self._update_loudness()
        if volume != requested:
            self._emit("player:volume", self.volume_state())

    # --- Protección de volumen y volumen en el DAC ----------------------------

    RAMP_SECS = 1.5           # duración de la subida gradual
    RAMP_STEPS = 15
    RAMP_FLOOR_DB = -30.0     # desde dónde sube (en dB respecto al volumen elegido)

    def volume_state(self) -> dict:
        return {"volume": self._volume, "max": self._volume_max,
                "ramp": self._volume_ramp, "dac": self._dac_volume}

    def set_volume_limit(self, limit: float) -> dict:
        """Tope de volumen: el deslizador no puede pasar de aquí (5–100 %)."""
        self._volume_max = max(5.0, min(100.0, float(limit)))
        if not self._dac_volume and self._volume > self._volume_max:
            self.set_volume(self._volume_max)
        self._emit("player:volume", self.volume_state())
        return self.volume_state()

    def set_volume_ramp(self, enabled: bool) -> dict:
        """Subida gradual: al empezar a sonar, el volumen sube en RAMP_SECS."""
        self._volume_ramp = bool(enabled)
        return self.volume_state()

    def set_dac_volume(self, enabled: bool) -> dict:
        """Volumen en el DAC: la app deja el volumen fijo al 100 % (sin atenuar
        en digital) y el nivel se ajusta en el DAC o el amplificador. Es una de
        las condiciones del bit-perfect; el signal path dice las que faltan."""
        enabled = bool(enabled)
        # Solo al CAMBIAR de modo se toca el volumen: repetir el mismo valor (al
        # aplicar un perfil, por ejemplo) no debe devolverlo al de antes del DAC.
        if enabled != self._dac_volume:
            if enabled:
                self._volume_before_dac = self._volume
            self._dac_volume = enabled
            self._ramp_gen += 1
            target = 100.0 if enabled else min(self._volume_before_dac, self._volume_max)
            self._volume = target
            self._player.set_volume(target)
        # Con el volumen fijo no hay nivel de escucha que estimar: la sonoridad
        # ISO 226 se queda en espera (ver _loudness_active).
        self._rebuild_af()
        self._emit("player:volume", self.volume_state())
        return self.volume_state()

    # --- Perfiles por dispositivo (player/device_profiles.py) ------------------

    def profile_settings(self) -> dict:
        """Lo que guarda el perfil del dispositivo actual (ver device_profiles.KEYS)."""
        return {"eq_enabled": self._eq.enabled, "eq_gains": list(self._eq.gains),
                "eq_freqs": list(self._eq.freqs), "headphone": self._headphone or "",
                "crossfeed": self._crossfeed,
                "convolution": Path(self._convolution).stem if self._convolution else "",
                "volume_max": self._volume_max, "dac_volume": self._dac_volume,
                "loudness": self._loudness, "loudness_ref": self._loudness_ref,
                "upsample": self._upsample, "exclusive": self._exclusive}

    def apply_profile(self, s: dict) -> None:
        """Aplica un perfil de una vez: UNA reconstrucción de la cadena DSP, no
        una por ajuste (cada una reinicia los filtros)."""
        from hifihub.player.convolution import find_impulse

        try:
            if "eq_gains" in s:
                self._eq.set_gains(s["eq_gains"])
            if "eq_freqs" in s:
                self._eq.set_freqs(s["eq_freqs"] or None)
        except (TypeError, ValueError):
            pass                               # un perfil editado a mano y roto
        if "eq_enabled" in s:
            self._eq.enabled = bool(s["eq_enabled"])
        if "headphone" in s:
            self._headphone = s["headphone"] or None
        if "crossfeed" in s:
            self._crossfeed = max(0.0, min(1.0, float(s["crossfeed"] or 0)))
        if "convolution" in s:
            path = find_impulse(s["convolution"]) if s["convolution"] else None
            self._convolution = str(path) if path else None
        if "loudness" in s:
            self._loudness = bool(s["loudness"])
        if "loudness_ref" in s:
            self._loudness_ref = max(40.0, min(90.0, float(s["loudness_ref"] or 80)))
        if "volume_max" in s:
            self._volume_max = max(5.0, min(100.0, float(s["volume_max"] or 100)))
        if "upsample" in s:
            rate = int(s["upsample"] or 0)
            self._upsample = rate if rate in self.UPSAMPLE_RATES else 0
        if "exclusive" in s and bool(s["exclusive"]) != self._exclusive:
            self.set_exclusive(bool(s["exclusive"]))
        self._loudness_phon = None
        # set_dac_volume reconstruye la cadena y avisa del volumen a la interfaz.
        self.set_dac_volume(bool(s.get("dac_volume", self._dac_volume)))
        if not self._dac_volume and self._volume > self._volume_max:
            self.set_volume(self._volume_max)

    def _ramp_in(self) -> None:
        """Arranca la subida gradual: baja el volumen YA (antes de sonar) y lo
        devuelve al elegido en pasos iguales en dB, que el oído percibe parejos.

        Se cancela sola si el usuario mueve el volumen (`_ramp_gen`). No aplica
        con el volumen en el DAC: ahí la app no toca el nivel.
        """
        if not self._volume_ramp or self._dac_volume or self._volume <= 0:
            return
        self._ramp_gen += 1
        gen, target = self._ramp_gen, self._volume
        self._player.set_volume(target * 10 ** (self.RAMP_FLOOR_DB / 60))

        def run() -> None:
            for i in range(1, self.RAMP_STEPS + 1):
                time.sleep(self.RAMP_SECS / self.RAMP_STEPS)
                if gen != self._ramp_gen:
                    return
                db = self.RAMP_FLOOR_DB * (1 - i / self.RAMP_STEPS)
                self._player.set_volume(target * 10 ** (db / 60))

        threading.Thread(target=run, name="volume-ramp", daemon=True).start()

    def set_shuffle(self, enabled: bool) -> None:
        self._shuffle = enabled
        # Reordena la cola restante manteniendo la pista actual al frente.
        if enabled and self._queue and 0 <= self._index < len(self._queue):
            self._apply_shuffle(keep=self._index)
            self._index = 0
            self._player.load([t["path"] for t in self._queue], 0)

    def set_repeat(self, mode: str) -> None:
        self._repeat = mode if mode in (REPEAT_OFF, REPEAT_ALL, REPEAT_ONE) else REPEAT_OFF
        m = self._player._mpv
        m["loop-file"] = "inf" if self._repeat == REPEAT_ONE else "no"
        m["loop-playlist"] = "inf" if self._repeat == REPEAT_ALL else "no"
        # Repetir-todo hace que la cola dé la vuelta: cambian los vecinos. Se emite
        # un evento propio en vez de _emit_track(), que reiniciaría el cronómetro
        # de scrobble de la pista en curso.
        self._emit_neighbours()

    def set_replaygain(self, mode: str) -> None:
        # Acepta "off" (alias de "no" de mpv), "track" o "album".
        self._replaygain_mode = "no" if mode == "off" else mode
        self._player.set_replaygain(self._replaygain_mode)
        self._emit("player:signalpath", self.signal_path())

    def set_replaygain_preamp(self, db: float) -> None:
        self._replaygain_preamp = float(db)
        self._player.set_replaygain_preamp(db)

    def set_exclusive(self, enabled: bool) -> None:
        """Modo exclusivo (WASAPI). Arrastra consigo los ajustes de dispositivo.

        Las opciones de "mantener el DAC despierto" solo tienen sentido cuando la
        app toma el dispositivo en exclusiva: en compartido el mezclador de Windows
        ya lo mantiene abierto. Por eso viajan juntas con este interruptor.
        """
        self._exclusive = bool(enabled)
        self._player.set_exclusive(enabled)
        self._player.set_device_keepalive(self._exclusive and self._keepalive,
                                          self._wait_open)
        self._apply_output()       # el sobremuestreo solo tiene sentido en exclusivo
        self._emit("player:signalpath", self.signal_path())

    def set_resampler(self, high_quality: bool) -> dict:
        """soxr al remuestrear (solo actúa si la salida no acepta la frecuencia)."""
        self._hq_resampler = bool(high_quality)
        self._apply_output()
        self._emit("player:signalpath", self.signal_path())
        return {"hq_resampler": self._hq_resampler}

    # --- Sobremuestreo y DSD ------------------------------------------------------

    UPSAMPLE_RATES = (0, 88200, 96000, 176400, 192000, 352800, 384000)
    DSD_RATES = (0, 88200, 176400)

    def set_upsample(self, rate: int) -> dict:
        """Frecuencia fija de salida en exclusivo (0 = la de cada pista).

        En compartido no se aplica: el mezclador de Windows trabaja a su
        frecuencia (48 kHz medido) y sobremuestrear antes solo añadiría un paso.
        """
        rate = int(rate or 0)
        self._upsample = rate if rate in self.UPSAMPLE_RATES else 0
        self._apply_output()
        self._emit("player:signalpath", self.signal_path())
        return {"upsample": self._upsample}

    def set_dsd_rate(self, rate: int) -> dict:
        """PCM al que pasar el DSD en exclusivo (0 = nativo). Bajarlo con soxr
        quita el ruido ultrasónico del DSD por encima de la banda útil. Se aplica
        a las pistas que se carguen a partir de ahora (va por archivo)."""
        rate = int(rate or 0)
        self._dsd_rate = rate if rate in self.DSD_RATES else 0
        self._emit("player:signalpath", self.signal_path())
        return {"dsd_rate": self._dsd_rate}

    def _apply_output(self) -> None:
        """Remuestreador y sobremuestreo (este vive en la cadena: se reconstruye)."""
        self._player.set_resampler(self._hq_resampler)
        self._rebuild_af()

    def _upsample_rate(self) -> int:
        # Solo en exclusivo y nunca durante un ABX (compara las pistas tal cual).
        return self._upsample if self._exclusive and not self._dsp_bypass else 0

    def _file_options(self, path: str) -> str:
        """Opciones de mpv propias de un archivo al cargarlo (ver MpvPlayer).

        Solo el DSD en exclusivo y sin sobremuestreo: con sobremuestreo ya manda
        esa frecuencia, y en compartido mpv convierte directamente a la del
        mezclador (pasar antes por 88,2 kHz sería un remuestreo de más).
        """
        if (self._exclusive and not self._upsample and self._dsd_rate
                and Path(path).suffix.lower() in DSD_EXTS):
            return f"audio-samplerate={self._dsd_rate}"
        return ""

    def set_memory_play(self, enabled: bool) -> dict:
        """Memory Play: la pista en RAM para que el disco no trabaje al escuchar."""
        self._player.set_memory_play(bool(enabled))
        return {"memory_play": bool(enabled)}

    # --- Temporizador para dormir -------------------------------------------

    SLEEP_FADE_SECS = 8.0     # fundido de salida antes de pausar
    SLEEP_FADE_STEPS = 16

    def set_sleep_timer(self, mode: str | None, minutes: float = 0.0) -> dict:
        """Programa el apagado: "time" + minutos, "track", "album" o None (quitar).

        Al terminar se PAUSA (no se vacía la cola se mantiene) de manera que al despertar se retoma donde
        se quedó. En modo "time" baja el volumen poco a poco antes de pausar y
        después lo devuelve a su valor, para que el siguiente play no suene mudo.
        """
        import threading

        if self._sleep_timer is not None:
            self._sleep_timer.cancel()
            self._sleep_timer = None
        self._sleep_mode = None
        self._sleep_album = None
        self._sleep_ends = 0.0
        if mode == "time" and minutes and float(minutes) > 0:
            secs = float(minutes) * 60.0
            self._sleep_mode = "time"
            self._sleep_ends = time.time() + secs
            self._sleep_timer = threading.Timer(max(0.0, secs - self.SLEEP_FADE_SECS),
                                                self._sleep_fade_and_pause)
            self._sleep_timer.daemon = True
            self._sleep_timer.start()
        elif mode == "track":
            self._sleep_mode = "track"
        elif mode == "album":
            track = self.current_track()
            self._sleep_mode = "album"
            self._sleep_album = (track or {}).get("album")
        state = self.sleep_state()
        self._emit("player:sleep", state)
        return state

    def sleep_state(self) -> dict:
        remaining = max(0.0, self._sleep_ends - time.time()) if self._sleep_mode == "time" else None
        return {"mode": self._sleep_mode, "remaining": remaining, "album": self._sleep_album}

    def _sleep_fade_and_pause(self) -> None:
        steps = self.SLEEP_FADE_STEPS
        base = self._volume
        for i in range(1, steps + 1):
            if self._sleep_mode != "time":   # cancelado durante el fundido
                self._player.set_volume(base)
                return
            self._player.set_volume(base * (1 - i / steps))
            time.sleep(self.SLEEP_FADE_SECS / steps)
        self._sleep_finish()
        self._player.set_volume(base)

    def _sleep_finish(self) -> None:
        self._player.set_pause(True)
        self._sleep_mode = None
        self._sleep_album = None
        self._sleep_ends = 0.0
        self._sleep_timer = None
        self._emit("player:sleep", self.sleep_state())

    def set_device_options(self, keepalive: bool | None = None,
                           wait_open: float | None = None) -> dict:
        """Ajustes finos del dispositivo (solo activos en modo exclusivo)."""
        if keepalive is not None:
            self._keepalive = bool(keepalive)
        if wait_open is not None:
            self._wait_open = max(0.0, min(5.0, float(wait_open)))
        self._player.set_device_keepalive(self._exclusive and self._keepalive,
                                          self._wait_open)
        return {"keepalive": self._keepalive, "wait_open": self._wait_open}

    def set_limiter(self, enabled: bool) -> dict:
        """Limitador de picos al final de la cadena (red de seguridad del DSP)."""
        self._limiter = bool(enabled)
        self._rebuild_af()
        return {"limiter": self._limiter}

    def set_listening_mode(self, enabled: bool) -> dict:
        """Modo Escucha: da preferencia de CPU al audio mientras suena música."""
        self._listening_mode = bool(enabled)
        self._apply_listening_mode(self.is_playing())
        return {"listening_mode": self._listening_mode}

    def set_session(self, active: bool) -> None:
        """Sesión de escucha: la misma prioridad que el Modo Escucha mientras dure."""
        self._session = bool(active)
        self._apply_listening_mode(self.is_playing())

    def is_playing(self) -> bool:
        try:
            return not bool(self._player._mpv.pause)
        except Exception:  # execpt
            return False

    def _idle(self) -> bool:
        """mpv sin nada cargado (p. ej. tras acabar la cola): no hay pausa, pero
        tampoco suena nada."""
        try:
            return bool(self._player._mpv.idle_active)
        except Exception:  # noqa: BLE001
            return False

    def _apply_listening_mode(self, playing: bool) -> None:
        """Sube la prioridad del audio y baja la de los trabajos de fondo.

        No aplaza ni bloquea tareas: solo cede el turno de CPU, así que un
        análisis o un lote sigue avanzando mientras escuchas, sin competir con la
        reproducción. Se revierte al pausar.
        """
        from hifihub import win_console

        active = (self._listening_mode or self._session) and playing
        win_console.set_background_children(active)
        win_console.set_process_priority(active)

    def set_audio_device(self, device: str) -> dict:
        """Fija el dispositivo de salida, comprobando antes que exista.

        Windows puede REGENERAR los identificadores de los endpoints de audio (lo
        hace, por ejemplo, en algunas actualizaciones). Si la app guardó un
        dispositivo concreto y ese id desaparece, mpv falla con «Failed to
        initialize audio driver» y la reproducción se queda MUDA sin explicación.
        Aquí se detecta y se cae a `auto`, avisando a la interfaz.

        A propósito NO se sobrescribe la preferencia guardada, esto para evitar e.l origen del problema sea que el user haya desconectado del dispositivo de forma momentanea
        """
        device = device or "auto"
        if device != "auto" and not self._device_exists(device):
            self._emit("player:device-missing", {
                "requested": device,
                "devices": self.audio_devices(),
            })
            device = "auto"
        self._player.set_audio_device(device)
        return {"device": device}

    def _device_exists(self, name: str) -> bool:
        try:
            return any(d.get("name") == name for d in self.audio_devices())
        except Exception:  # noqa: BLE001 — si no se puede consultar, no bloquear
            return True

    def audio_devices(self) -> list[dict]:
        return self._player.list_audio_devices()

    # --- DSP y signal path ------------------------------------------------

    def set_eq(self, gains: list[float] | None = None, enabled: bool | None = None,
               freqs: list[float] | None = None) -> dict:
        if gains is not None:
            self._eq.set_gains(gains)
        if freqs is not None:
            # Lista vacía = restaurar las frecuencias ISO por defecto.
            self._eq.set_freqs(freqs or None)
        if enabled is not None:
            self._eq.enabled = bool(enabled)
        self._rebuild_af()
        return self._eq.state()

    def set_eq_solo(self, band: int | None) -> dict:
        """Aísla una banda del EQ para afinarla de oído (None = desactivar)."""
        self._solo_band = int(band) if band is not None else None
        self._rebuild_af()
        return {"solo": self._solo_band}

    def eq_state(self) -> dict:
        return self._eq.state()

    def set_headphone(self, name: str | None) -> dict:
        """Activa la corrección AutoEq de un auricular (None = desactivar)."""
        self._headphone = name or None
        self._rebuild_af()
        return {"headphone": self._headphone}

    def set_crossfeed(self, strength: float) -> dict:
        """Crossfeed para auriculares (0 = off, 0..1). Reduce la fatiga de las
        mezclas de estéreo extremo simulando escucha en sala."""
        self._crossfeed = max(0.0, min(1.0, float(strength)))
        self._rebuild_af()
        return {"crossfeed": self._crossfeed}

    def set_loudness(self, enabled: bool | None = None, ref_phon: float | None = None) -> dict:
        """Compensación de sonoridad ISO 226 (graves y agudos al escuchar bajo)."""
        from hifihub.player.loudness_iso import PHON_MAX, PHON_MIN

        if enabled is not None:
            self._loudness = bool(enabled)
        if ref_phon is not None:
            self._loudness_ref = max(PHON_MIN + 20, min(PHON_MAX, float(ref_phon)))
        self._loudness_phon = None
        self._rebuild_af()
        return self.loudness_state()

    def loudness_state(self) -> dict:
        return {"enabled": self._loudness, "ref": self._loudness_ref,
                "active": self._loudness_active(), "phon": self._loudness_phon}

    def _loudness_active(self) -> bool:
        # Con el volumen en el DAC la app no sabe a qué nivel se escucha.
        return self._loudness and not self._dac_volume

    def _loudness_points(self) -> list[tuple[float, float]]:
        """Curva ISO 226 para el volumen actual (vacía si está apagada)."""
        if not self._loudness_active():
            self._loudness_phon = None
            return []
        from hifihub.player.loudness_iso import compensation, listening_phon

        # Redondeada a 1 fon: menos no se distingue y así mover el volumen no
        # reenvía la curva en cada paso del deslizador.
        self._loudness_phon = float(round(listening_phon(self._loudness_ref, self._volume)))
        return compensation(self._loudness_phon, self._loudness_ref)

    def _update_loudness(self) -> None:
        """Al cambiar el volumen, actualiza la curva SIN reconstruir la cadena.

        `af-command` cambia el gain_entry del firequalizer en caliente (medido:
        aplica la nueva curva sin huecos). Si falla (nada sonando todavía) se
        reconstruye la cadena, que entonces no interrumpe nada.
        """
        if not self._loudness_active() or self._dsp_bypass:
            return
        from hifihub.player.dsp import gain_entry, merge_points
        from hifihub.player.loudness_iso import listening_phon
        from hifihub.player.meters import METER_LABEL

        phon = float(round(listening_phon(self._loudness_ref, self._volume)))
        if phon == self._loudness_phon:
            return
        curve = merge_points(self._eq.points(solo=self._solo_band), self._loudness_points())
        if not self._player.af_command(METER_LABEL, f"firequalizer@{EQ_INSTANCE}",
                                       "gain_entry", gain_entry(curve)):
            self._rebuild_af()
            return
        self._graph_now = self.dsp_graph()     # los medidores miden la curva nueva
        self._emit("player:signalpath", self.signal_path())

    def _rebuild_af(self) -> None:
        """Construye la cadena DSP completa en un único graph lavfi.

        Orden (importa): corrección del transductor -> EQ del usuario (+ su
        auto-preamp anti-clipping) -> convolución -> crossfeed (espacial) ->
        limitador (última red de seguridad, si está activo).

        Los medidores NO entran aquí (miden en paralelo, ver set_meters):
        cambiar esta cadena con música sonando hace que mpv la reconstruya.
        """
        from hifihub.player.meters import METER_LABEL

        graph = "" if self._dsp_bypass else self.dsp_graph()
        self._graph_now = graph
        # El sobremuestreo, lo último (y fuera de lo que miden los medidores:
        # miden la música a su frecuencia).
        up = self._upsample_rate()
        if up:
            step = UPSAMPLE_FILTER.format(rate=up)
            graph = f"{graph},{step}" if graph else step
        # La etiqueta sirve a la sonoridad (af-command). Sin ella, la cadena
        # queda como siempre.
        if graph and self._loudness_active():
            self._player._mpv["af"] = f"@{METER_LABEL}:lavfi=[{graph}]"
        else:
            self._player._mpv["af"] = f"lavfi=[{graph}]" if graph else ""
        self._emit("player:signalpath", self.signal_path())

    def dsp_graph(self) -> str:
        """El graph lavfi de la cadena DSP del usuario ("" = sin DSP).

        Separado de _rebuild_af para que el ABX pueda medir la sonoridad de la
        misma cadena fuera de mpv (con ffmpeg) e igualar niveles.
        """
        from hifihub.player.dsp import gain_entry, merge_points
        from hifihub.player.headphones import af_fragment_for

        fragments: list[str] = []
        hp = af_fragment_for(self._headphone)
        if hp:
            fragments.append(hp)

        # EQ del usuario y sonoridad ISO 226 en UN firequalizer (curvas sumadas).
        # Con la sonoridad la instancia lleva nombre, para poder cambiarla en
        # caliente al mover el volumen; sin ella el filtro queda como siempre.
        iso = self._loudness_points()
        curve = merge_points(self._eq.points(solo=self._solo_band), iso)
        if curve:
            name = f"firequalizer@{EQ_INSTANCE}" if iso else "firequalizer"
            fragments.append(f"{name}=gain_entry='{gain_entry(curve)}'")
            # Compensa la ganancia del EQ para no recortar. La de la sonoridad no
            # hace falta: solo realza cuando el volumen ya atenúa más de lo que
            # sube, y la cadena es de coma flotante hasta después del volumen.
            preamp = self._eq.auto_preamp_db
            if preamp:
                fragments.append(f"volume={preamp:g}dB")

        post: list[str] = []
        if self._crossfeed > 0:
            post.append(f"crossfeed=strength={self._crossfeed:g}")

        # El limitador solo aporta si hay algo que pueda pasarse de 0 dBFS.
        if self._limiter and (fragments or post or self._convolution):
            post.append("alimiter=limit=0.97:level=disabled")

        return self._build_graph(fragments, post)

    # --- Medidores en vivo ------------------------------------------------------

    def set_meters(self, enabled: bool) -> dict:
        """Activa los medidores (y su sondeo a 10 Hz) o los apaga.

        No tocan la cadena de reproducción: miden en paralelo con MeterFeed
        (ver player/meters.py), así que abrir o cerrar su pestaña no se oye.
        """
        from hifihub.player.meters import MeterFeed, MeterPoller

        enabled = bool(enabled)
        if enabled == self._meters:
            return {"meters": enabled}
        self._meters = enabled
        if self._meter_poller is not None:
            self._meter_poller.stop()
            self._meter_poller = None
        if self._meter_feed is not None:
            self._meter_feed.stop()
            self._meter_feed = None
        if enabled:
            self._meter_feed = MeterFeed()
            self._meter_poller = MeterPoller(
                read=self._meter_read,
                gain=self._post_gain_db,
                deliver=lambda data: self._emit("player:meter", data),
                active=self.is_playing,
            )
            self._meter_poller.start()
        return {"meters": enabled}

    def _meter_read(self) -> dict | None:
        """Lo medido en el instante que suena (relanza la medida si hace falta)."""
        feed = self._meter_feed
        if feed is None:
            return None
        try:
            pos = self._player._mpv.time_pos
        except Exception:  # noqa: BLE001
            return None
        feed.sync(self.current_path(), self._graph_now, pos)
        return feed.read(pos)

    def reset_meters(self) -> dict:
        """Reinicia los acumulados (true peak máximo, LUFS integrada)."""
        if self._meter_feed is not None:
            self._meter_feed.reset()
        return {"meters": self._meters}

    def _post_gain_db(self) -> float:
        """Ganancia de ReplayGain + volumen que mpv aplica tras los medidores."""
        from hifihub.player.meters import post_gain_db, read_replaygain

        track = self.current_track()
        path = (track or {}).get("path")
        rg = {}
        if path and self._replaygain_mode not in ("no", "", None):
            if path not in self._rg_cache:
                if len(self._rg_cache) > 64:
                    self._rg_cache.clear()
                self._rg_cache[path] = read_replaygain(path)
            rg = self._rg_cache[path]
        return post_gain_db(rg, self._replaygain_mode, self._replaygain_preamp, self._volume)

    def _build_graph(self, pre: list[str], post: list[str]) -> str:
        """Une la cadena en un graph de lavfi, insertando la convolución si la hay.

        `afir` toma DOS entradas (señal + impulso), así que no se puede encadenar
        con comas como el resto: hay que etiquetar la señal, traer el IR con
        `amovie` y unirlos. De ahí que el graph se construya aquí y no con un
        simple join.
        """
        conv_prefix = conv_filter = ""
        if self._convolution:
            try:
                from hifihub.player.convolution import af_fragment_for

                conv_prefix, conv_filter = af_fragment_for(self._convolution)
            except Exception:  # un IR ilegible no debe cortar el audio
                conv_prefix = conv_filter = ""

        if not conv_filter:
            return ",".join(pre + post)

        head = ",".join(pre) if pre else "anull"
        tail = ("," + ",".join(post)) if post else ""
        return f"{head}[main];{conv_prefix};[main][ir]{conv_filter}{tail}"

    def set_convolution(self, name: str | None) -> dict:
        """Activa la convolución con un impulso de la carpeta del usuario."""
        from hifihub.player.convolution import find_impulse

        path = find_impulse(name) if name else None
        self._convolution = str(path) if path else None
        self._rebuild_af()
        return {"convolution": Path(self._convolution).stem if self._convolution else None}

    def signal_path(self) -> dict[str, Any]:
        """Cadena real de reproducción, estilo Roon."""
        track = self.current_track()
        stages: list[dict[str, str]] = []

        if track:
            codec = (track.get("codec") or "?").lower()
            if codec.startswith("dsd"):
                # FFmpeg decodifica DSD a PCM float a 1/8 de la tasa de bits:
                # 352.8 kHz -> 2.8224 MHz = DSD64. Se dice tal cual: es PCM, no DoP.
                rate = (track.get("sample_rate") or 0) * 8
                src = f"DSD{round(rate / 44100)} ({rate / 1e6:.1f} MHz) → PCM" if rate else "DSD → PCM"
                if self._file_options(track.get("path") or ""):
                    src += f" · soxr a {self._dsd_rate / 1000:g} kHz"
            else:
                src = codec.upper()
                if track.get("sample_rate"):
                    src += f" {track['sample_rate'] / 1000:g} kHz"
                if track.get("bit_depth"):
                    src += f" {track['bit_depth']}-bit"
            if track.get("stream"):
                kbps = round((track.get("bit_rate") or 0) / 1000)
                src = f"Stream de YouTube · {src}" + (f" · ≈{kbps} kbps" if kbps else "") \
                    + " · sin descargar"
            kind = "lossless" if track.get("lossless") else "lossy"
            stages.append({"stage": "Fuente", "detail": src, "kind": kind})

        stages.append({"stage": "Decodificación", "detail": "libmpv (FFmpeg)", "kind": "neutral"})

        rg_on = self._replaygain_mode not in ("", "no", None)
        if rg_on:
            detail = f"modo {self._replaygain_mode}"
            if self._replaygain_preamp:
                detail += f", preamp {self._replaygain_preamp:+g} dB"
            stages.append({"stage": "ReplayGain", "detail": detail, "kind": "adjust"})
        if self._headphone:
            stages.append({"stage": "Corrección de auriculares",
                           "detail": f"AutoEq: {self._headphone}", "kind": "dsp"})
        if self._eq.enabled:
            detail = "firequalizer"
            if self._solo_band is not None:
                detail += f" · banda {self._solo_band + 1} aislada"
            preamp = self._eq.auto_preamp_db
            if preamp:
                detail += f" · auto-preamp {preamp:+g} dB"
            stages.append({"stage": "EQ 10 bandas", "detail": detail, "kind": "dsp"})
        if self._convolution:
            stages.append({"stage": "Convolución (IR)",
                           "detail": Path(self._convolution).stem, "kind": "dsp"})
        if self._crossfeed > 0:
            stages.append({"stage": "Crossfeed", "detail": f"intensidad {self._crossfeed:g}", "kind": "dsp"})
        loud = self._loudness_active()
        if loud:
            if self._loudness_phon is None:
                self._loudness_points()
            stages.append({"stage": "Sonoridad ISO 226",
                           "detail": f"escucha ≈ {self._loudness_phon:g} fon · referencia "
                                     f"{self._loudness_ref:g} fon (estimado, sin calibrar)",
                           "kind": "dsp"})
        if self._dac_volume:
            stages.append({"stage": "Volumen", "detail": "fijo al 100 % · el nivel lo lleva el DAC",
                           "kind": "neutral"})
        elif self._volume != 100:
            stages.append({"stage": "Volumen", "detail": f"{self._volume:g}%", "kind": "adjust"})

        dsp_on = (self._eq.enabled or bool(self._headphone) or self._crossfeed > 0
                  or bool(self._convolution) or loud)
        if self._limiter and dsp_on:
            stages.append({"stage": "Limitador", "detail": "picos a −0.3 dBFS", "kind": "adjust"})

        out = "WASAPI exclusivo" if self._exclusive else "WASAPI compartido (mezclador de Windows)"
        dev_rate = None
        try:
            params = self._player._mpv.audio_out_params or {}
            dev_rate = params.get("samplerate")
            if dev_rate:
                out += f" · {dev_rate / 1000:g} kHz"
        except Exception:  # noqa: BLE001
            pass
        if self._exclusive and self._keepalive:
            out += " · DAC activo"
        stages.append({"stage": "Salida", "detail": out, "kind": "neutral"})

        
        # Medido: cuando la salida no acepta la frecuencia de la pista (en
        # compartido, el mezclador de Windows pide 48 kHz float), quien convierte
        # es libmpv antes de entregar el audio, no Windows.
        resampling = None
        src_rate = (track or {}).get("sample_rate")
        if src_rate and dev_rate and int(src_rate) != int(dev_rate):
            engine = "soxr, alta calidad" if self._hq_resampler else "swresample estándar"
            if self._exclusive and self._upsample:
                engine = "soxr 33 bits, fase lineal · sobremuestreo elegido"
            resampling = {
                "from": int(src_rate), "to": int(dev_rate),
                "by": f"libmpv ({engine})",
            }
            stages.append({
                "stage": "Remuestreo",
                "detail": f"{src_rate / 1000:g} → {dev_rate / 1000:g} kHz · libmpv ({engine})",
                "kind": "resample",
            })

        if self._underruns:
            stages.append({
                "stage": "Cortes de audio",
                "detail": f"{self._underruns} en esta sesión (el búfer de la tarjeta se vació)",
                "kind": "resample",
            })

        bit_perfect = (
            not dsp_on and not rg_on and self._volume == 100 and self._exclusive
            and resampling is None
        )
        quality = "bit-perfect" if bit_perfect else ("dsp" if dsp_on else "ajustada")
        # Qué falta para el bit-perfect, en el orden en que conviene quitarlo.
        blockers: list[str] = []
        if not bit_perfect:
            if not self._exclusive:
                blockers.append("WASAPI exclusivo desactivado")
            if dsp_on:
                blockers.append("procesado DSP activo")
            if rg_on:
                blockers.append("ReplayGain activo")
            if self._volume != 100:
                blockers.append("volumen por debajo del 100 %")
            if resampling is not None:
                blockers.append("la salida cambia la frecuencia de la pista")
        return {"stages": stages, "bit_perfect": bit_perfect, "quality": quality,
                "resampling": resampling, "underruns": self._underruns,
                "blockers": blockers}

    def current_track(self) -> dict | None:
        if 0 <= self._index < len(self._queue):
            return self._queue[self._index]
        return None

    def get_queue(self) -> dict:
        return {
            "queue": self._queue,
            "index": self._index,
            "shuffle": self._shuffle,
            "repeat": self._repeat,
            "volume": self._volume,
        }

    def terminate(self) -> None:
        if self._sleep_timer is not None:
            self._sleep_timer.cancel()
        if self._meter_poller is not None:
            self._meter_poller.stop()
        if self._meter_feed is not None:
            self._meter_feed.stop()
        self._maybe_scrobble()
        if self._smtc is not None:
            self._smtc.close()
        self._player.terminate()

    # --- Internos -------------------------------------------------------

    def _apply_shuffle(self, keep: int) -> None:
        current = self._queue[keep]
        rest = [t for i, t in enumerate(self._queue) if i != keep]
        random.shuffle(rest)
        self._queue = [current] + rest

    def _emit(self, channel: str, payload: dict) -> None:
        if self._on_event is not None:
            self._on_event(channel, payload)

    def neighbours(self) -> dict[str, dict | None]:
        """Pista anterior y siguiente en la cola, para mostrarlas en el reproductor.

        El orden de `_queue` es el mismo que el de la playlist de mpv (al activar
        aleatorio se reordena la cola y se recarga), así que los vecinos son
        index±1. Con repetir-todo la cola da la vuelta, igual que `loop-playlist`.
        """
        n = len(self._queue)
        if n == 0 or not (0 <= self._index < n):
            return {"prev": None, "next": None}
        wrap = self._repeat == REPEAT_ALL

        def at(i: int) -> dict | None:
            if i < 0 or i >= n:
                if not wrap or n < 2:
                    return None
                i %= n
            t = self._queue[i]
            return {"id": t.get("id"), "title": t.get("title"),
                    "artist": t.get("artist"), "index": i}

        return {"prev": at(self._index - 1), "next": at(self._index + 1)}

    def _emit_neighbours(self) -> None:
        self._emit("player:neighbours", self.neighbours())

    def _emit_track(self) -> None:
        track = self.current_track()
        if track:
            self._emit("player:track", {"track": track, "index": self._index,
                                        "total": len(self._queue),
                                        **self.neighbours()})
            self._notify_now_playing(track)

    def _notify_now_playing(self, track: dict[str, Any]) -> None:
        # Reinicia el cronómetro de scrobble para la nueva pista.
        self._played_track = track
        self._played_started = time.monotonic()
        self._played_secs = 0.0
        if self._smtc is not None:
            self._smtc.update_now_playing(
                track.get("title"), track.get("artist"),
                track.get("album"), track.get("cover_path"),
            )
            self._smtc.set_playing(True)
        if self._scrobbler is not None and getattr(self._scrobbler, "enabled", False):
            try:
                self._scrobbler.update_now_playing(
                    track.get("artist") or "", track.get("title") or "", track.get("album")
                )
            except Exception:  # noqa: BLE001
                pass

    def _maybe_scrobble(self) -> None:
        """scrobble si sonó >50% de la pista o >4 minutos."""
        track = self._played_track
        if not track or self._scrobbler is None or not getattr(self._scrobbler, "enabled", False):
            return
        elapsed = time.monotonic() - self._played_started
        duration = track.get("duration") or 0
        if elapsed >= 240 or (duration and elapsed >= duration * 0.5):
            try:
                self._scrobbler.scrobble(
                    track.get("artist") or "", track.get("title") or "", track.get("album")
                )
            except Exception:  # noqa: BLE001
                pass
        self._played_track = None

    def _on_mpv_event(self, name: str, value: Any) -> None:
        if name == "time-pos" and value is not None:
            sec = int(value)
            if sec != self._last_pos:  # throttle a 1 Hz
                self._last_pos = sec
                self._emit("player:position", {"position": value})
        elif name == "duration" and value:
            self._emit("player:position", {"duration": value})
        elif name == "pause":
            playing = not bool(value)
            if self._smtc is not None:
                self._smtc.set_playing(playing)
            self._apply_listening_mode(playing)
            self._emit("player:state", {"playing": playing})
        elif name == "playlist-pos":
            # Tras restore(): índices previos al pedido son el valor inicial de un mpv
            # recién creado, no una pista que suene. Si la pedida fallara y mpv saltara
            # a la siguiente (índice mayor), se acepta: la marca nunca se queda puesta.
            if self._await_pos is not None:
                if int(value) < self._await_pos:
                    return
                self._await_pos = None
            # Eco de move_in_queue: sigue sonando la misma pista, solo cambió su sitio.
            # mpv puede REPETIR el aviso con el mismo valor (medido), así que la marca
            # se mantiene hasta que llega otro índice, no se consume con el primero.
            if self._expect_pos is not None:
                if int(value) == self._expect_pos:
                    return
                self._expect_pos = None
            # Duplicado del aviso de la pista recién retomada: ya se anunció una vez.
            if (self._resume_id is not None and self._resume_announced
                    and 0 <= int(value) < len(self._queue)
                    and self._queue[int(value)].get("id") == self._resume_id):
                return
            # Antes de cambiar de pista, decidir si la anterior se scrobblea.
            self._maybe_scrobble()
            self._index = int(value)
            track = self.current_track()
            # Temporizador «al acabar la pista / el álbum»: el cambio de pista es la
            # señal. Con gapless la siguiente ya ha empezado: se pausa al instante.
            if self._sleep_mode == "track" or (
                    self._sleep_mode == "album" and (track or {}).get("album") != self._sleep_album):
                self._sleep_finish()
            if track:
                if track.get("id") and track["id"] != self._resume_id:
                    self.lib.mark_played(track["id"])
                if track.get("id") is not None and track.get("id") == self._resume_id:
                    self._resume_announced = True   # retomada: se anuncia sin contarla
                else:
                    self._resume_id = None          # ya suena otra: retomar quedó atrás
                self._emit_track()
        elif name == "end-file":
            # Solo un final NATURAL (EOF) puede cerrar la cola. Al cargar otra lista
            # o al hacer stop(), mpv corta el archivo anterior con motivo ABORTED: si
            # la nueva lista empezaba en su última pista (p. ej. «Reproducir ahora»,
            # que es de una sola), ese corte se leía como «terminó todo» y la
            # interfaz quedaba en pausa con el audio sonando. ERROR también cierra:
            # si la última pista no se puede abrir, mpv no avanza ni vuelve a avisar.
            if getattr(value, "reason", END_EOF) not in END_FINAL:
                return
            # Fin natural de toda la cola (sin repeat): notificar parada.
            if self._index >= len(self._queue) - 1 and self._repeat == REPEAT_OFF:
                self._emit("player:state", {"playing": False, "ended": True})
        elif name == "device-busy":
            # Otra app tiene el dispositivo en exclusiva: mpv reintenta en silencio.
            self._emit("player:device-busy", {"exclusive": self._exclusive})
        elif name == "underrun":
            # Se vació el búfer de la tarjeta: hubo un hueco audible.
            self._underruns += 1
            self._emit("player:signalpath", self.signal_path())
