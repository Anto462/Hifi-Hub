"""Puente js_api, El frontend los invoca como window.pywebview.api.*.

- Los métodos validan, delegan en el núcleo (hifihub.*) y devuelven
  datos JSON-serializables.
- En WebView: las descargas corren en un hilo aparte y reportan avance por el EventBus.
- La UI nunca importa lógica.
"""

from __future__ import annotations

import re
import threading
from pathlib import Path
from typing import Any

from hifihub import profiles, templates
from hifihub.audio import inspect as audio_inspect
from hifihub.config import Config
from hifihub.ui.events import EventBus

# El motor de descargas (yt-dlp) se importa dentro de los métodos que lo usan:
# medido, cargarlo al arrancar cuesta ≈220 ms y ≈12 MB que la ventana no
# necesita para pintarse.


class Api:
    def __init__(self, bus: EventBus) -> None:
        self._bus = bus
        self._window: Any = None
        self._jobs: dict[str, threading.Thread] = {}
        self._job_counter = 0
        self._lock = threading.Lock()
        self._lib: Any = None
        self._controller: Any = None
        self._pl: Any = None
        self._lastfm_token: str | None = None   # token pendiente de autorizar
        # Sesión de reproducción persistente (ver player/session_state.py).
        self._pos = 0.0          # último segundo conocido de la pista en curso
        self._saved_at = 0.0     # monotonic del último guardado periódico
        # Fase 2: análisis de salud en segundo plano y sesión ABX en curso.
        self._health_job: threading.Thread | None = None
        self._health_cancel: threading.Event | None = None
        self._abx: Any = None
        # Fase 3: guardado diferido del perfil del dispositivo (un deslizador del
        # EQ manda decenas de cambios por segundo: se escribe una vez al soltar).
        self._profile_timer: threading.Timer | None = None
        # Sesión de escucha abierta (prioridad del audio) y última medida de consumo.
        self._session_on = False
        self._session_stats_prev: tuple[float, float] | None = None
        # Fase 4: radio sónica (análisis en segundo plano, espacio de rasgos y la
        # cola que se alarga sola) y Discord Rich Presence.
        self._sonic_job: threading.Thread | None = None
        self._sonic_cancel: threading.Event | None = None
        self._sonic_space: Any = None
        self._radio: dict[str, Any] | None = None
        self._discord: Any = None
        # Ripeo de CD en curso (engine/cdrip.py) y búsqueda del offset de la unidad.
        self._cdrip: Any = None
        self._cd_offset_job: threading.Thread | None = None

    def bind_window(self, window: Any) -> None:
        self._window = window

    # --- Biblioteca y reproductor--------------

    def _library(self):
        if self._lib is None:
            from hifihub.library.db import Library
            self._lib = Library()
        return self._lib

    def _player(self):
        # El controlador abre libmpv y el dispositivo de audio: solo al primer uso.
        if self._controller is None:
            from hifihub.player.controller import PlaybackController
            cfg = Config.load()
            scrobbler = None
            if cfg.lastfm_session_key:
                from hifihub.scrobble.lastfm import BackgroundScrobbler
                scrobbler = BackgroundScrobbler(
                    cfg.lastfm_api_key, cfg.lastfm_api_secret, cfg.lastfm_session_key
                )
            self._controller = PlaybackController(
                self._library(),
                on_event=self._on_player_event,
                enable_smtc=True,
                scrobbler=scrobbler,
            )
            self._controller.set_replaygain(cfg.replaygain_mode)
            self._controller.set_replaygain_preamp(cfg.replaygain_preamp)
            # Ajustes del dispositivo antes del exclusivo: set_exclusive los aplica.
            self._controller.set_device_options(cfg.device_keepalive, cfg.device_wait_open)
            if cfg.limiter_enabled:
                self._controller.set_limiter(True)
            if cfg.listening_mode:
                self._controller.set_listening_mode(True)
            if cfg.wasapi_exclusive:
                self._controller.set_exclusive(True)
            if cfg.audio_device and cfg.audio_device != "auto":
                self._controller.set_audio_device(cfg.audio_device)
            if cfg.headphone_correction:
                self._controller.set_headphone(cfg.headphone_correction)
            if cfg.crossfeed:
                self._controller.set_crossfeed(cfg.crossfeed)
            if cfg.convolution:
                self._controller.set_convolution(cfg.convolution)
            self._controller.set_resampler(cfg.hq_resampler)
            if cfg.memory_play:
                self._controller.set_memory_play(True)
            # Fase 3: volumen, sonoridad y salida. El sobremuestreo va tras el
            # exclusivo: solo se aplica en ese modo.
            ctrl = self._controller
            ctrl.set_volume_limit(cfg.volume_max)
            ctrl.set_volume_ramp(cfg.volume_ramp)
            if cfg.dac_volume:
                ctrl.set_dac_volume(True)
            if cfg.loudness_comp:
                ctrl.set_loudness(True, cfg.loudness_ref)
            ctrl.set_dsd_rate(cfg.dsd_pcm_rate)
            if cfg.upsample_rate:
                ctrl.set_upsample(cfg.upsample_rate)
            # El perfil del dispositivo manda sobre los ajustes generales.
            if cfg.device_profiles:
                self._apply_device_profile(cfg.audio_device or "auto")
            self._sync_discord(cfg)
        return self._controller

    # --- Sesión de reproducción persistente --------------------------------
    # La cola sobrevive al cierre. Se guarda al cambiar de pista o de cola, cada
    # SAVE_EVERY s mientras suena (en pausa no llegan eventos: no se escribe nada)
    # y al cerrar. Al arrancar se ofrece EN PAUSA: leerla no abre libmpv ni el
    # dispositivo; solo el primer play lo hace.

    SAVE_EVERY = 5.0

    def _on_player_event(self, channel: str, payload: dict) -> None:
        self._bus.emit(channel, payload)
        try:
            self._track_session(channel, payload)
        except Exception:  # noqa: BLE001 — guardar es un extra: nunca corta el audio
            pass
        if channel in ("player:track", "player:state"):
            try:
                self._presence_update()
                if channel == "player:track":
                    self._radio_extend(payload)
            except Exception:  # noqa: BLE001 — extras: nunca cortan el audio
                pass

    def _track_session(self, channel: str, payload: dict) -> None:
        import time

        if channel == "player:track":
            self._pos = 0.0
            self._save_session()
        elif channel == "player:position" and "position" in payload:
            self._pos = float(payload["position"] or 0)
            if time.monotonic() - self._saved_at >= self.SAVE_EVERY:
                self._save_session()
        elif channel == "player:queue":
            self._save_session()
        elif channel == "player:state" and payload.get("ended"):
            # Cola terminada de forma natural: no queda nada que «continuar».
            from hifihub.player import session_state
            session_state.clear()

    def _save_session(self) -> None:
        import time

        from hifihub.player import session_state

        self._saved_at = time.monotonic()
        if self._controller is None:
            return
        state = session_state.snapshot(self._controller.get_queue(), self._pos)
        if state:
            session_state.save(state)

    def saved_session(self) -> dict[str, Any]:
        """Pista de la sesión anterior para mostrarla en pausa al arrancar.

        Solo lee el JSON y UNA fila de la biblioteca: no arranca libmpv."""
        if self._controller is not None and self._controller.current_track():
            return {"ok": False}
        from hifihub.player import session_state
        from hifihub.player.controller import _row_to_track

        state = session_state.load()
        row = session_state.current_entry(self._library(), state) if state else None
        if row is None:
            return {"ok": False}
        return {"ok": True, "track": _row_to_track(row), "position": state.get("position", 0),
                "index": state["index"], "total": len(state["ids"]),
                "volume": state.get("volume", 100.0)}

    def resume_session(self) -> dict[str, Any]:
        """Retoma la sesión guardada: misma cola, pista, segundo y modos."""
        from hifihub.player import session_state

        state = session_state.load()
        if not state:
            return {"ok": False, "error": "No hay sesión guardada."}
        rows, index = session_state.resolve(self._library(), state)
        if not rows:
            session_state.clear()
            return {"ok": False, "error": "Las pistas de la sesión anterior ya no están."}
        # Si la que sonaba ya no existe se empieza la siguiente desde el principio.
        saved_paths = state.get("paths") or []
        same = 0 <= state["index"] < len(saved_paths) and rows[index]["path"] == saved_paths[state["index"]]
        self._player().restore(
            rows, index, state.get("position", 0) if same else 0.0,
            shuffle=bool(state.get("shuffle")), repeat=state.get("repeat", "off"),
            volume=float(state.get("volume", 100.0)),
        )
        return {"ok": True, "playing": True}

    def _shutdown(self, *_args: Any) -> None:
        """Al cerrar la ventana: guarda dónde se quedó y decide el último scrobble.

        Privado (con _) para que pywebview no lo exponga a la interfaz. No cierra
        libmpv a mano: el proceso termina igual que antes."""
        if self._controller is None:
            return
        try:
            self._save_session()
        except Exception:  # noqa: BLE001
            pass
        try:
            self._controller.flush_scrobble()
        except Exception:  # noqa: BLE001
            pass

    # --- Metadatos para poblar la UI -------------------------------------

    def list_profiles(self) -> list[dict[str, Any]]:
        return [
            {"name": p.name, "recodes": p.recodes,
             "lossless": p.lossless, "description": p.description}
            for p in profiles.PRESETS.values()
        ]

    def list_templates(self) -> list[str]:
        return list(templates.TEMPLATES)

    def get_config(self) -> dict[str, Any]:
        cfg = Config.load()
        return {
            "download_dir": cfg.download_dir,
            "default_profile": cfg.default_profile,
            "cookies_browser": cfg.cookies_browser,
            "batch_concurrency": cfg.batch_concurrency,
            "enrich_library": cfg.enrich_library,
            "acoustid_api_key": cfg.acoustid_api_key,
            "wasapi_exclusive": cfg.wasapi_exclusive,
            "apply_replaygain": cfg.apply_replaygain,
            "sponsorblock": cfg.sponsorblock,
            "cookies_file": cfg.cookies_file,
            "youtube_player_clients": cfg.youtube_player_clients,
            "download_pacing": cfg.download_pacing,
            "audio_device": cfg.audio_device,
            "analyze_bpm_key": cfg.analyze_bpm_key,
            "lastfm_session_key": cfg.lastfm_session_key,
            # El secreto de Last.fm no vuelve a la interfaz: solo si está guardado.
            "lastfm_api_key": cfg.lastfm_api_key,
            "lastfm_has_secret": bool(cfg.lastfm_api_secret),
            "lastfm_username": cfg.lastfm_username,
            "replaygain_mode": cfg.replaygain_mode,
            "replaygain_preamp": cfg.replaygain_preamp,
            "multi_source": cfg.multi_source,
            "download_sources": cfg.download_sources,
            "spotify_client_id": cfg.spotify_client_id,
            "spotify_client_secret": cfg.spotify_client_secret,
            "headphone_correction": cfg.headphone_correction,
            "crossfeed": cfg.crossfeed,
            "convolution": cfg.convolution,
            "device_keepalive": cfg.device_keepalive,
            "device_wait_open": cfg.device_wait_open,
            "limiter_enabled": cfg.limiter_enabled,
            "listening_mode": cfg.listening_mode,
            "songs_per_page": cfg.songs_per_page,
            "grid_per_page": cfg.grid_per_page,
            "auto_check_updates": cfg.auto_check_updates,
            "ytdlp_channel": cfg.ytdlp_channel,
            "hq_resampler": cfg.hq_resampler,
            "memory_play": cfg.memory_play,
            "player_animation": cfg.player_animation,
            "dynamic_colors": cfg.dynamic_colors,
            "quiet_webview": cfg.quiet_webview,
            "volume_max": cfg.volume_max,
            "volume_ramp": cfg.volume_ramp,
            "dac_volume": cfg.dac_volume,
            "loudness_comp": cfg.loudness_comp,
            "loudness_ref": cfg.loudness_ref,
            "upsample_rate": cfg.upsample_rate,
            "dsd_pcm_rate": cfg.dsd_pcm_rate,
            "device_profiles": cfg.device_profiles,
            "discord_presence": cfg.discord_presence,
            "discord_client_id": cfg.discord_client_id,
        }

    def save_config(self, data: dict[str, Any]) -> dict[str, Any]:
        cfg = Config.load()
        if "download_dir" in data:
            cfg.download_dir = str(data["download_dir"])
        if "default_profile" in data and data["default_profile"] in profiles.PRESETS:
            cfg.default_profile = data["default_profile"]
        if "cookies_browser" in data:
            cfg.cookies_browser = str(data["cookies_browser"] or "")
        if "batch_concurrency" in data:
            try:
                cfg.batch_concurrency = max(1, int(data["batch_concurrency"]))
            except (TypeError, ValueError):
                pass
        if "download_pacing" in data:
            try:
                cfg.download_pacing = max(0.0, min(60.0, float(data["download_pacing"])))
            except (TypeError, ValueError):
                pass
        if "enrich_library" in data:
            cfg.enrich_library = bool(data["enrich_library"])
        if "acoustid_api_key" in data:
            cfg.acoustid_api_key = str(data["acoustid_api_key"] or "")
        if "wasapi_exclusive" in data:
            cfg.wasapi_exclusive = bool(data["wasapi_exclusive"])
            if self._controller is not None:
                self._controller.set_exclusive(cfg.wasapi_exclusive)
        if "apply_replaygain" in data:
            cfg.apply_replaygain = bool(data["apply_replaygain"])
        if "sponsorblock" in data:
            cfg.sponsorblock = bool(data["sponsorblock"])
        if "cookies_file" in data:
            cfg.cookies_file = str(data["cookies_file"] or "")
        if "youtube_player_clients" in data:
            cfg.youtube_player_clients = str(data["youtube_player_clients"] or "")
        if "analyze_bpm_key" in data:
            cfg.analyze_bpm_key = bool(data["analyze_bpm_key"])
        if "multi_source" in data:
            cfg.multi_source = bool(data["multi_source"])
        if "download_sources" in data:
            from hifihub.engine.sources import parse_selection
            cfg.download_sources = ",".join(parse_selection(data["download_sources"]))
        if "spotify_client_id" in data:
            cfg.spotify_client_id = str(data["spotify_client_id"] or "").strip()
        if "spotify_client_secret" in data:
            cfg.spotify_client_secret = str(data["spotify_client_secret"] or "").strip()
        if "auto_check_updates" in data:
            cfg.auto_check_updates = bool(data["auto_check_updates"])
        if "songs_per_page" in data:
            try:
                n = int(data["songs_per_page"])
                cfg.songs_per_page = n if n in (15, 25, 50) else 15
            except (TypeError, ValueError):
                pass
        if "grid_per_page" in data:
            try:
                n = int(data["grid_per_page"])
                cfg.grid_per_page = n if n in (15, 25, 50) else 25
            except (TypeError, ValueError):
                pass
        if "ytdlp_channel" in data:
            ch = str(data["ytdlp_channel"] or "stable")
            cfg.ytdlp_channel = ch if ch in ("stable", "nightly") else "stable"
        # Opciones de la fase de rendimiento/audio. Las del reproductor se aplican
        # en vivo si ya está abierto (si no, al abrirlo, desde _player()).
        if "hq_resampler" in data:
            cfg.hq_resampler = bool(data["hq_resampler"])
            if self._controller is not None:
                self._controller.set_resampler(cfg.hq_resampler)
        if "memory_play" in data:
            cfg.memory_play = bool(data["memory_play"])
            if self._controller is not None:
                self._controller.set_memory_play(cfg.memory_play)
        if "player_animation" in data:
            mode = str(data["player_animation"] or "full")
            cfg.player_animation = mode if mode in ("full", "reduced", "static") else "full"
        if "dynamic_colors" in data:
            cfg.dynamic_colors = bool(data["dynamic_colors"])
        if "quiet_webview" in data:   # se aplica al siguiente arranque
            cfg.quiet_webview = bool(data["quiet_webview"])
        # Fase 3: volumen, sonoridad, salida y perfiles por dispositivo.
        ctrl = self._controller
        touched = False   # ¿cambió algo que guarda el perfil del dispositivo?
        if "volume_max" in data:
            try:
                cfg.volume_max = max(5.0, min(100.0, float(data["volume_max"])))
            except (TypeError, ValueError):
                pass
            if ctrl is not None:
                ctrl.set_volume_limit(cfg.volume_max)
            touched = True
        if "volume_ramp" in data:
            cfg.volume_ramp = bool(data["volume_ramp"])
            if ctrl is not None:
                ctrl.set_volume_ramp(cfg.volume_ramp)
        if "dac_volume" in data:
            cfg.dac_volume = bool(data["dac_volume"])
            if ctrl is not None:
                ctrl.set_dac_volume(cfg.dac_volume)
            touched = True
        if "loudness_comp" in data or "loudness_ref" in data:
            if "loudness_comp" in data:
                cfg.loudness_comp = bool(data["loudness_comp"])
            try:
                if "loudness_ref" in data:
                    cfg.loudness_ref = max(40.0, min(90.0, float(data["loudness_ref"])))
            except (TypeError, ValueError):
                pass
            if ctrl is not None:
                ctrl.set_loudness(cfg.loudness_comp, cfg.loudness_ref)
            touched = True
        if "upsample_rate" in data:
            try:
                rate = int(data["upsample_rate"] or 0)
            except (TypeError, ValueError):
                rate = 0
            from hifihub.player.controller import PlaybackController
            cfg.upsample_rate = rate if rate in PlaybackController.UPSAMPLE_RATES else 0
            if ctrl is not None:
                ctrl.set_upsample(cfg.upsample_rate)
            touched = True
        if "dsd_pcm_rate" in data:
            try:
                rate = int(data["dsd_pcm_rate"] or 0)
            except (TypeError, ValueError):
                rate = 0
            from hifihub.player.controller import PlaybackController
            cfg.dsd_pcm_rate = rate if rate in PlaybackController.DSD_RATES else 0
            if ctrl is not None:
                ctrl.set_dsd_rate(cfg.dsd_pcm_rate)
        if "device_profiles" in data:
            enabling = bool(data["device_profiles"]) and not cfg.device_profiles
            cfg.device_profiles = bool(data["device_profiles"])
            touched = touched or enabling   # al activarlos, el actual estrena perfil
        if "wasapi_exclusive" in data:
            touched = True
        # Fase 4: Discord Rich Presence (opt-in).
        if "discord_presence" in data:
            cfg.discord_presence = bool(data["discord_presence"])
        if "discord_client_id" in data:
            cfg.discord_client_id = re.sub(r"\D", "", str(data["discord_client_id"] or ""))[:24]
        cfg.save()
        if touched:
            self._touch_profile(now=True)
        if "discord_presence" in data or "discord_client_id" in data:
            self._sync_discord(cfg)
        return self.get_config()

    # --- Diálogos nativos -------------------------------------------------

    def choose_folder(self) -> str | None:
        if self._window is None:
            return None
        import webview

        result = self._window.create_file_dialog(webview.FOLDER_DIALOG)
        if not result:
            return None
        return result[0] if isinstance(result, (list, tuple)) else str(result)

    def choose_txt(self) -> str | None:
        if self._window is None:
            return None
        import webview

        result = self._window.create_file_dialog(
            webview.OPEN_DIALOG, file_types=("Listas de enlaces (*.txt)", "Todos (*.*)")
        )
        if not result:
            return None
        return result[0] if isinstance(result, (list, tuple)) else str(result)

    # --- Dry-run ----------------------------------------------------------

    def plan_audio(self, url: str, dest: str, template: str = "flat") -> dict[str, Any]:
        from hifihub.engine.downloader import Downloader

        try:
            plan = Downloader().plan_audio(url, Path(dest), template)
        except Exception as e:  # noqa: BLE001 — la UI muestra el mensaje
            return {"ok": False, "error": str(e)}
        return {
            "ok": True,
            "items": [
                {"title": it.title, "path": it.dest_path, "duration": it.duration}
                for it in plan
            ],
        }

    def inspect_file(self, path: str) -> dict[str, Any]:
        try:
            info = audio_inspect.probe(path)
        except audio_inspect.ProbeError as e:
            return {"ok": False, "error": str(e)}
        return {
            "ok": True,
            "label": info.quality_label(),
            "codec": info.codec,
            "sample_rate": info.sample_rate,
            "bit_depth": info.bit_depth,
            "channels": info.channels,
            "bit_rate_kbps": info.bit_rate_kbps,
            "duration": info.duration,
            "lossless": info.lossless,
        }

    # --- Actualizaciones (B1) ----------------------------------------------

    def check_updates(self, channel: str | None = None) -> dict[str, Any]:
        """Estado de actualización del motor de descargas. Tolerante a red caída."""
        from hifihub.engine.updater import check

        return check(channel or Config.load().ytdlp_channel)

    def apply_update(self, channel: str | None = None) -> dict[str, Any]:
        """Instala la última versión de yt-dlp del canal (overrides en exe, pip en venv).

        pywebview ejecuta cada llamada js_api en su propio hilo: no bloquea la UI."""
        from hifihub.engine.updater import UpdateError, apply_update

        try:
            return apply_update(channel or Config.load().ytdlp_channel)
        except UpdateError as e:
            return {"ok": False, "error": str(e)}

    # --- Sesión de YouTube (B2) --------------------------------------------

    def session_status(self) -> dict[str, Any]:
        from hifihub.engine import session

        return session.status()

    def session_connect(self, browser: str) -> dict[str, Any]:
        from hifihub.engine.session import SessionError, connect_from_browser

        try:
            meta = connect_from_browser(browser)
        except SessionError as e:
            return {"ok": False, "error": str(e)}
        return {"ok": True, **meta}

    def session_connect_file(self) -> dict[str, Any]:
        """Importa un cookies.txt vía diálogo nativo, lo filtra y lo cifra."""
        if self._window is None:
            return {"ok": False, "error": "Sin ventana."}
        import webview

        from hifihub.engine.session import SessionError, connect_from_file

        result = self._window.create_file_dialog(
            webview.OPEN_DIALOG, file_types=("cookies.txt (*.txt)", "Todos (*.*)")
        )
        if not result:
            return {"ok": False, "error": "Cancelado."}
        path = result[0] if isinstance(result, (list, tuple)) else str(result)
        try:
            meta = connect_from_file(path)
        except SessionError as e:
            return {"ok": False, "error": str(e)}
        return {"ok": True, **meta}

    def session_disconnect(self) -> dict[str, Any]:
        from hifihub.engine import session

        session.disconnect()
        return {"ok": True}

    # --- Last.fm (scrobbling opcional) -------------------------------------
    # Flujo oficial de escritorio: token -> el usuario autoriza en SU navegador ->
    # se canjea por una session key que no caduca. Es la única función de la app
    # que envía datos de escucha fuera del equipo, y solo si el usuario la conecta.

    def lastfm_connect(self, api_key: str, api_secret: str = "") -> dict[str, Any]:
        """Paso 1: guarda las credenciales y abre la página de autorización."""
        import webbrowser

        from hifihub.scrobble.lastfm import LastFmError, auth_url, get_token

        cfg = Config.load()
        cfg.lastfm_api_key = (api_key or "").strip()
        if (api_secret or "").strip():          # vacío = conservar el ya guardado
            cfg.lastfm_api_secret = api_secret.strip()
        cfg.save()
        try:
            self._lastfm_token = get_token(cfg.lastfm_api_key, cfg.lastfm_api_secret)
        except LastFmError as e:
            return {"ok": False, "error": str(e)}
        webbrowser.open(auth_url(cfg.lastfm_api_key, self._lastfm_token))
        return {"ok": True}

    def lastfm_finish(self) -> dict[str, Any]:
        """Paso 2: tras autorizar en el navegador, obtiene la sesión y la activa."""
        from hifihub.scrobble.lastfm import BackgroundScrobbler, LastFmError, get_session

        if not self._lastfm_token:
            return {"ok": False, "error": "Pulsa primero «Conectar con Last.fm»."}
        cfg = Config.load()
        try:
            key, user = get_session(cfg.lastfm_api_key, cfg.lastfm_api_secret, self._lastfm_token)
        except LastFmError as e:
            return {"ok": False, "error": str(e)}
        self._lastfm_token = None
        cfg.lastfm_session_key, cfg.lastfm_username = key, user
        cfg.save()
        if self._controller is not None:       # en caliente, sin reiniciar
            self._controller.set_scrobbler(
                BackgroundScrobbler(cfg.lastfm_api_key, cfg.lastfm_api_secret, key))
        return {"ok": True, "username": user}

    def lastfm_disconnect(self) -> dict[str, Any]:
        """Deja de enviar escuchas. Conserva la API key para reconectar fácil."""
        cfg = Config.load()
        cfg.lastfm_session_key = cfg.lastfm_username = ""
        cfg.save()
        self._lastfm_token = None
        if self._controller is not None:
            self._controller.set_scrobbler(None)
        return {"ok": True}

    # --- Biblioteca -------------------------------------------------------

    def scan_library(self) -> dict[str, Any]:
        from hifihub.library import scanner

        cfg = Config.load()
        lib = self._library()
        result = scanner.scan([Path(cfg.download_dir)], lib)
        self._bus.emit("library:scanned", {
            "added": result.added, "updated": result.updated,
            "removed": result.removed, "errors": result.errors,
        })
        return {"ok": True, **lib.stats()}

    def list_albums(self) -> list[dict[str, Any]]:
        return [dict(r) for r in self._library().list_albums()]

    def album_tracks(self, album: str | None) -> list[dict[str, Any]]:
        return [dict(r) for r in self._library().album_tracks(album)]

    def search_library(self, query: str) -> list[dict[str, Any]]:
        return [dict(r) for r in self._library().search(query)]

    def list_artists(self) -> list[dict[str, Any]]:
        return [dict(r) for r in self._library().list_artists()]

    def artist_page(self, name: str | None) -> dict[str, Any]:
        """Todo lo necesario para la pantalla de un artista en una llamada."""
        lib = self._library()
        # Si se llega desde una colaboración plegada, mostrar el artista principal.
        name = lib.resolve_artist(name)
        albums = [dict(r) for r in lib.list_albums(artist=name)]
        tracks = [dict(r) for r in lib.tracks_by_artist(name)]
        return {
            "name": name,
            "albums": albums,
            "tracks": tracks,
            "track_count": len(tracks),
            "total_duration": sum(t.get("duration") or 0 for t in tracks),
        }

    def all_tracks(self) -> list[dict[str, Any]]:
        return [dict(r) for r in self._library().list_all_tracks()]

    def get_track(self, track_id: int) -> dict[str, Any] | None:
        row = self._library().get_track(int(track_id))
        return dict(row) if row else None

    # --- Importar música propia (E2) ---------------------------------------

    def choose_audio_files(self) -> list[str]:
        """Diálogo nativo multi-selección de archivos de audio."""
        if self._window is None:
            return []
        import webview

        exts = ("*.flac;*.wav;*.aiff;*.aif;*.alac;*.m4a;*.mp3;*.opus;*.ogg;*.aac;"
                "*.wv;*.ape;*.tak;*.dsf;*.dff")
        result = self._window.create_file_dialog(
            webview.OPEN_DIALOG, allow_multiple=True,
            file_types=(f"Audio ({exts})", "Todos (*.*)"),
        )
        if not result:
            return []
        return list(result) if isinstance(result, (list, tuple)) else [str(result)]

    def start_import(self, opts: dict[str, Any]) -> dict[str, Any]:
        """Importa archivos/carpetas a la biblioteca en un hilo. Eventos import:*."""
        from hifihub.engine.importer import collect_audio

        inputs = opts.get("inputs") or []
        if not inputs:
            return {"ok": False, "error": "No se eligieron archivos ni carpetas."}
        files = collect_audio(inputs)
        if not files:
            return {"ok": False, "error": "No se encontraron archivos de audio."}

        cfg = Config.load()
        dest = Path(opts.get("dest") or cfg.download_dir)
        job = dict(
            move=bool(opts.get("move")),
            enrich=bool(opts.get("enrich", cfg.enrich_library)),
            replaygain=bool(opts.get("replaygain", cfg.apply_replaygain)),
            convert_flac=bool(opts.get("convert_flac")),
            acoustid_key=cfg.acoustid_api_key,
            analyze_bpm_key=cfg.analyze_bpm_key,
        )

        def run() -> None:
            from hifihub.engine.importer import import_files
            import_files(inputs, dest, on_event=lambda ch, p: self._bus.emit(ch, p),
                         lib=self._library(), **job)

        threading.Thread(target=run, daemon=True).start()
        return {"ok": True, "total": len(files)}

    # --- Ripear un CD (engine/cdrip.py + audio/cdrom.py) ----------------------

    def cd_drives(self) -> dict[str, Any]:
        """Unidades ópticas, si tienen disco y el offset guardado de cada modelo."""
        from hifihub import paths
        from hifihub.audio import cdrom
        from hifihub.engine import cdrip

        drives = cdrom.list_drives()
        for d in drives:
            d["offset"] = cdrip.get_offset(d["model"])
        return {"ok": True, "drives": drives, "engine": paths.cyanrip_exe().exists(),
                "busy": self._cdrip is not None and self._cdrip.thread.is_alive()}

    def cd_disc(self, letter: str) -> dict[str, Any]:
        """Lee el TOC del disco: instantáneo y sin red. Las ediciones se piden
        aparte (cd_lookup) para que una red lenta no deje la pantalla esperando."""
        from hifihub.audio import cdrom
        from hifihub.engine import cdrip

        try:
            toc = cdrom.read_toc(letter)
        except cdrom.CdError as e:
            return {"ok": False, "error": str(e)}
        model = cdrom.drive_model(letter)
        return {
            "ok": True, "letter": letter, "model": model, "discid": toc.disc_id(),
            "duration": round(toc.seconds, 1),
            "tracks": [{"n": t.number, "time": cdrip.frames_to_time(t.frames), "data": t.is_data}
                       for t in toc.tracks],
            "offset": cdrip.get_offset(model), "releases": [], "stub": None,
        }

    CD_LOOKUP_TIMEOUT = 20.0

    def cd_lookup(self, letter: str) -> dict[str, Any]:
        """Ediciones de MusicBrainz para el disco (solo se envía su Disc ID y TOC).

        Con tiempo límite: la librería de MusicBrainz no lo tiene y, con la red
        mal, una consulta puede quedarse colgada mucho rato. Si se pasa, se
        avisa y el usuario puede escribir los datos a mano.
        """
        from concurrent.futures import ThreadPoolExecutor, TimeoutError as FutureTimeout

        from hifihub.audio import cdrom
        from hifihub.engine import cdrip

        try:
            toc = cdrom.read_toc(letter)
        except cdrom.CdError as e:
            return {"ok": False, "error": str(e)}
        pool = ThreadPoolExecutor(max_workers=1)
        fut = pool.submit(cdrip.lookup, toc)
        pool.shutdown(wait=False)
        try:
            res = fut.result(timeout=self.CD_LOOKUP_TIMEOUT)
        except FutureTimeout:
            return {"ok": True, "releases": [], "stub": None, "offline": True,
                    "lookup_error": "MusicBrainz no responde. Puedes escribir los datos a mano."}
        except cdrip.OfflineError as e:
            # Sin conexión: el ripeo se hace igual de exacto, con los datos a mano,
            # y queda en «Pendientes» para completarlo después.
            return {"ok": True, "releases": [], "stub": None, "offline": True, "lookup_error": str(e)}
        except cdrip.RipError as e:
            return {"ok": True, "releases": [], "stub": None, "lookup_error": str(e)}
        return {"ok": True, **{k: v for k, v in res.items() if k != "discid"}}

    def cd_set_offset(self, letter: str, offset: int) -> dict[str, Any]:
        """Offset escrito a mano (p. ej. el de la lista de AccurateRip para el modelo)."""
        from hifihub.audio import cdrom
        from hifihub.engine import cdrip

        try:
            value = int(offset)
        except (TypeError, ValueError):
            return {"ok": False, "error": "El offset es un número entero de muestras (p. ej. +6)."}
        if abs(value) > 3000:
            return {"ok": False, "error": "Ese offset no es realista (las unidades van de −1200 a +2000)."}
        cdrip.set_offset(cdrom.drive_model(letter), value, "manual")
        return {"ok": True, "offset": cdrip.get_offset(cdrom.drive_model(letter))}

    def cd_find_offset(self, letter: str) -> dict[str, Any]:
        """Busca el offset de la unidad en segundo plano (cdrip:offset al acabar)."""
        from hifihub.audio import cdrom
        from hifihub.engine import cdrip

        if self._cd_offset_job is not None and self._cd_offset_job.is_alive():
            return {"ok": False, "error": "Ya se está buscando el offset."}
        model = cdrom.drive_model(letter)

        def job() -> None:
            try:
                off, conf = cdrip.find_offset(
                    letter, on_line=lambda ln: self._bus.emit("cdrip:status", {"phase": "offset", "text": ln}))
                cdrip.set_offset(model, off, "detectado con un disco de AccurateRip", conf)
                self._bus.emit("cdrip:offset", {"ok": True, "offset": off, "confidence": conf})
            except Exception as e:  # noqa: BLE001
                self._bus.emit("cdrip:offset", {"ok": False, "error": str(e)})

        self._cd_offset_job = threading.Thread(target=job, name="hifihub-cdoffset", daemon=True)
        self._cd_offset_job.start()
        return {"ok": True}

    def cd_rip_start(self, opts: dict[str, Any]) -> dict[str, Any]:
        """Ripea el disco a FLAC verificado y lo añade a la biblioteca (cdrip:*)."""
        from hifihub.audio import cdrom
        from hifihub.engine import cdrip

        if self._cdrip is not None and self._cdrip.thread.is_alive():
            return {"ok": False, "error": "Ya hay un CD ripeándose."}
        letter = str(opts.get("letter") or "")
        try:
            toc = cdrom.read_toc(letter)
        except cdrom.CdError as e:
            return {"ok": False, "error": str(e)}
        model = cdrom.drive_model(letter)
        saved = cdrip.get_offset(model)
        manual = opts.get("manual") or None
        if not opts.get("release"):
            # A mano (o sin conexión): si no se escribió título, uno provisional que
            # se cambia al completarlo desde «Pendientes».
            import time as _time

            manual = dict(manual or {})
            manual["album"] = (manual.get("album") or "").strip() or f"CD sin título {_time.strftime('%Y-%m-%d %H.%M')}"
            manual["titles"] = [str(t or "").strip() for t in (manual.get("titles") or [])]
        cfg = Config.load()
        self._cdrip = cdrip.RipJob(
            letter, toc, model=model,
            offset=int(saved["offset"]) if saved else 0,
            offset_source=saved["source"] if saved else "sin calibrar (0)",
            dest_dir=Path(opts.get("dest") or cfg.download_dir),
            release=opts.get("release") or None, manual=manual,
            eject=bool(opts.get("eject")), on_event=self._bus.emit,
            db_path=self._library().db_path, replaygain=bool(opts.get("replaygain", True)),
        )
        self._cdrip.start()
        return {"ok": True, "tracks": len(toc.audio)}

    def cd_rip_cancel(self) -> dict[str, Any]:
        if self._cdrip is not None:
            self._cdrip.stop()
        return {"ok": True}

    def rip_pending(self) -> dict[str, Any]:
        """Ripeos por completar (sin datos, portada o verificación por falta de red)."""
        from hifihub.engine import cdrip

        return {"ok": True, "items": cdrip.list_pending()}

    def rip_complete_lookup(self, sidecar: str) -> dict[str, Any]:
        """Ediciones de MusicBrainz para un ripeo ya hecho (por el TOC guardado)."""
        import json as _json
        from concurrent.futures import ThreadPoolExecutor, TimeoutError as FutureTimeout

        from hifihub.audio.cdrom import Toc
        from hifihub.engine import cdrip

        try:
            data = _json.loads(Path(sidecar).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {"ok": False, "error": "No se encuentra la ficha de este ripeo."}
        pool = ThreadPoolExecutor(max_workers=1)
        fut = pool.submit(cdrip.lookup, Toc.from_dict(data["toc"]))
        pool.shutdown(wait=False)
        try:
            res = fut.result(timeout=self.CD_LOOKUP_TIMEOUT)
        except FutureTimeout:
            return {"ok": True, "releases": [], "offline": True, "lookup_error": "MusicBrainz no responde."}
        except cdrip.OfflineError as e:
            return {"ok": True, "releases": [], "offline": True, "lookup_error": str(e)}
        except cdrip.RipError as e:
            return {"ok": True, "releases": [], "lookup_error": str(e)}
        return {"ok": True, "releases": res["releases"], "mode": data.get("mode"),
                "release_id": data.get("release_id")}

    def rip_complete_apply(self, sidecar: str, release: dict[str, Any] | None = None) -> dict[str, Any]:
        """Completa el ripeo en segundo plano (ripfix:status / ripfix:complete)."""
        from hifihub.engine import cdrip

        cfg = Config.load()
        db_path = self._library().db_path

        def job() -> None:
            try:
                res = cdrip.complete_rip(Path(sidecar), release or None, Path(cfg.download_dir),
                                         db_path=db_path, emit=self._bus.emit)
            except Exception as e:  # noqa: BLE001
                res = {"ok": False, "error": str(e)}
            self._bus.emit("ripfix:complete", res)

        threading.Thread(target=job, name="hifihub-ripfix", daemon=True).start()
        return {"ok": True}

    def cd_open_report(self, path: str) -> dict[str, Any]:
        """Abre un informe de ripeo (solo los de la carpeta de informes)."""
        import os

        from hifihub import paths

        p = Path(str(path or ""))
        try:
            p.resolve().relative_to((paths.CONFIG_DIR / "cdrip").resolve())
        except ValueError:
            return {"ok": False}
        if not p.exists():
            return {"ok": False}
        os.startfile(str(p))  # noqa: S606 — el bloc de notas del usuario
        return {"ok": True}

    # --- Edición y acciones por pista (C3) ---------------------------------

    def update_track(self, track_id: int, fields: dict[str, Any]) -> dict[str, Any]:
        """Edita los tags de una pista (archivo primero, luego BD)."""
        from hifihub.library.editing import EditError, apply_tag_edit

        lib = self._library()
        row = lib.get_track(int(track_id))
        # Si es la pista que suena, el archivo está bloqueado en Windows: parar.
        if row is not None and self._controller is not None:
            if self._controller.current_path() == row["path"]:
                self._controller.stop()
        try:
            updated = apply_tag_edit(lib, int(track_id), fields)
        except EditError as e:
            return {"ok": False, "error": str(e)}
        return {"ok": True, "track": updated}

    def play_track(self, track_id: int) -> dict[str, Any]:
        """Reproduce una sola pista ahora (reemplaza la cola)."""
        row = self._library().get_track(int(track_id))
        if row is None:
            return {"ok": False, "error": "Pista no encontrada."}
        self._player().play_tracks([row])
        return {"ok": True}

    def add_to_queue(self, track_ids: list[int]) -> dict[str, Any]:
        lib = self._library()
        rows = [lib.get_track(int(t)) for t in track_ids]
        rows = [r for r in rows if r]
        if not rows:
            return {"ok": False, "error": "Sin pistas."}
        n = self._player().add_to_queue(rows)
        return {"ok": True, "added": n}

    def reveal_in_folder(self, track_id: int) -> dict[str, Any]:
        import subprocess

        row = self._library().get_track(int(track_id))
        if row is None or not Path(row["path"]).exists():
            return {"ok": False, "error": "El archivo no existe."}
        # /select, resalta el archivo en el Explorador de Windows.
        subprocess.Popen(["explorer", "/select,", str(Path(row["path"]))])
        return {"ok": True}

    def remove_from_library(self, track_id: int) -> dict[str, Any]:
        """Quita la pista de la biblioteca (la fila). NO borra el archivo."""
        self._library().delete_track(int(track_id))
        return {"ok": True}

    @staticmethod
    def _recycle(path: str) -> bool:
        """Envía un archivo a la Papelera de reciclaje de Windows (reversible).

        Usa SHFileOperationW con FOF_ALLOWUNDO en vez de un borrado permanente,
        para que el usuario pueda restaurar. Devuelve True si se envió a la Papelera.
        """
        import ctypes
        from ctypes import wintypes

        p = Path(path)
        if not p.exists():
            return False

        class SHFILEOPSTRUCTW(ctypes.Structure):
            _fields_ = [
                ("hwnd", wintypes.HWND),
                ("wFunc", wintypes.UINT),
                ("pFrom", wintypes.LPCWSTR),
                ("pTo", wintypes.LPCWSTR),
                ("fFlags", ctypes.c_uint),
                ("fAnyOperationsAborted", wintypes.BOOL),
                ("hNameMappings", ctypes.c_void_p),
                ("lpszProgressTitle", wintypes.LPCWSTR),
            ]

        FO_DELETE = 3
        FOF_SILENT = 0x0004
        FOF_NOCONFIRMATION = 0x0010
        FOF_ALLOWUNDO = 0x0040
        FOF_NOERRORUI = 0x0400

        op = SHFILEOPSTRUCTW()
        op.wFunc = FO_DELETE
        # pFrom debe terminar en doble NUL (lista de rutas). LPCWSTR añade uno.
        op.pFrom = str(p) + "\x00"
        op.fFlags = FOF_ALLOWUNDO | FOF_NOCONFIRMATION | FOF_SILENT | FOF_NOERRORUI
        res = ctypes.windll.shell32.SHFileOperationW(ctypes.byref(op))
        return res == 0 and not op.fAnyOperationsAborted

    def delete_track(self, track_id: int) -> dict[str, Any]:
        """Elimina una pista: archivo a la Papelera + fila de la biblioteca."""
        lib = self._library()
        row = lib.get_track(int(track_id))
        if row is None:
            return {"ok": False, "error": "Pista no encontrada."}
        recycled = self._recycle(row["path"])
        lib.delete_track(int(track_id))
        return {"ok": True, "recycled": recycled}

    def delete_album(self, album: str | None) -> dict[str, Any]:
        """Elimina un álbum completo: cada archivo a la Papelera + filas."""
        lib = self._library()
        rows = lib.album_tracks(album)
        recycled = 0
        for r in rows:
            if self._recycle(r["path"]):
                recycled += 1
            lib.delete_track(r["id"])
        return {"ok": True, "count": len(rows), "recycled": recycled}

    def delete_tracks(self, track_ids: list[int]) -> dict[str, Any]:
        """Selección múltiple: cada archivo a la Papelera + su fila (como delete_album)."""
        lib = self._library()
        count = recycled = 0
        for tid in track_ids or []:
            row = lib.get_track(int(tid))
            if row is None:
                continue
            if self._recycle(row["path"]):
                recycled += 1
            lib.delete_track(row["id"])
            count += 1
        return {"ok": count > 0, "count": count, "recycled": recycled}

    # --- Portada elegida a mano --------------------------------------------

    def _release_while(self, paths_: set[str], work):
        """Ejecuta `work()` con el archivo que suena liberado y retoma en el mismo punto.

        Escribir en un archivo que mpv está leyendo funciona en Windows (medido),
        pero en FLAC/MP4 la portada se inserta ANTES del audio y desplaza los bytes
        que mpv lee por posición. Se para, se escribe y se recarga la misma cola
        (mismo segundo, modos y pausa) para que lo reabra con los datos correctos.
        Si lo que suena no está entre `paths_`, no se interrumpe nada.
        """
        ctrl = self._controller
        if ctrl is None or ctrl.current_path() not in paths_:
            return work()
        q, pos, playing = ctrl.get_queue(), self._pos, ctrl.is_playing()
        ctrl.stop()
        try:
            return work()
        finally:
            lib = self._library()
            # Filas frescas (con la portada nueva); una que ya no esté se omite.
            rows = [lib.get_track(t["id"]) for t in q["queue"] if t.get("id") is not None]
            keep = [r for r in rows if r is not None]
            if keep and len(keep) == len(q["queue"]):
                ctrl.restore(keep, q["index"], pos, shuffle=q["shuffle"], repeat=q["repeat"],
                             volume=q["volume"], paused=not playing)

    def choose_cover_image(self) -> str | None:
        """Diálogo nativo para elegir la imagen de la portada."""
        if self._window is None:
            return None
        import webview

        result = self._window.create_file_dialog(
            webview.OPEN_DIALOG,
            file_types=("Imágenes (*.jpg;*.jpeg;*.png;*.webp)", "Todos (*.*)"),
        )
        if not result:
            return None
        return result[0] if isinstance(result, (list, tuple)) else str(result)

    def set_cover(self, track_ids: list[int], image_path: str | None = None) -> dict[str, Any]:
        """Pone una portada elegida a mano a una o varias pistas (álbum, selección).

        Se recorta a cuadrado y se normaliza a JPEG (máx. 1200 px) como las demás.
        Se escribe en los ARCHIVOS: la verá cualquier reproductor."""
        ids = []
        for t in track_ids or []:
            try:
                ids.append(int(t))
            except (TypeError, ValueError):
                continue
        if not ids:
            return {"ok": False, "error": "No hay pistas a las que poner portada."}
        image_path = image_path or self.choose_cover_image()
        if not image_path:
            return {"ok": False, "error": "Cancelado."}
        from hifihub.library.editing import apply_cover
        from hifihub.metadata.artwork import prepare_cover

        try:
            jpeg = prepare_cover(Path(image_path).read_bytes())
        except Exception as e:  # noqa: BLE001 — archivo ilegible o no es una imagen
            return {"ok": False, "error": f"No se pudo leer la imagen: {e}"}
        lib = self._library()
        rows = [r for r in (lib.get_track(i) for i in ids) if r is not None]
        res = self._release_while({r["path"] for r in rows}, lambda: apply_cover(lib, rows, jpeg))
        if not res["updated"]:
            return {"ok": False, "error": "No se pudo escribir la portada en ningún archivo."}
        return {"ok": True, **res}

    # --- Playlists (C2) ----------------------------------------------------

    def _playlists(self):
        if self._pl is None:
            from hifihub.library.playlists import Playlists
            self._pl = Playlists(self._library())
        return self._pl

    def playlists_list(self) -> list[dict[str, Any]]:
        return self._playlists().list_all()

    def playlist_create(self, name: str) -> dict[str, Any]:
        name = (name or "").strip()
        if not name:
            return {"ok": False, "error": "Ponle un nombre a la playlist."}
        pid = self._playlists().create(name)
        return {"ok": True, "id": pid, "name": name}

    def playlist_rename(self, playlist_id: int, name: str) -> dict[str, Any]:
        name = (name or "").strip()
        if not name:
            return {"ok": False, "error": "El nombre no puede estar vacío."}
        self._playlists().rename(int(playlist_id), name)
        return {"ok": True}

    def playlist_delete(self, playlist_id: int) -> dict[str, Any]:
        self._playlists().delete(int(playlist_id))
        return {"ok": True}

    def playlist_tracks(self, playlist_id: int) -> list[dict[str, Any]]:
        return [dict(r) for r in self._playlists().tracks(int(playlist_id))]

    def playlist_add(self, playlist_id: int, track_id: int) -> dict[str, Any]:
        self._playlists().add_track(int(playlist_id), int(track_id))
        return {"ok": True}

    def playlist_add_many(self, playlist_id: int, track_ids: list[int]) -> dict[str, Any]:
        """Añade una colección entera (álbum, artista, mezcla) a una playlist."""
        res = self._playlists().add_tracks(int(playlist_id), track_ids or [])
        return {"ok": True, **res}

    def playlist_create_with(self, name: str, track_ids: list[int]) -> dict[str, Any]:
        """Crea una playlist nueva ya rellena (lo usan las mezclas de «Para ti»)."""
        name = (name or "").strip()
        if not name:
            return {"ok": False, "error": "Ponle un nombre a la playlist."}
        pl = self._playlists()
        pid = pl.create(name)
        res = pl.add_tracks(pid, track_ids or [])
        return {"ok": True, "id": pid, "name": name, **res}

    def playlist_remove(self, playlist_id: int, track_id: int) -> dict[str, Any]:
        self._playlists().remove_track(int(playlist_id), int(track_id))
        return {"ok": True}

    def playlist_remove_many(self, playlist_id: int, track_ids: list[int]) -> dict[str, Any]:
        """Quita varias pistas de una playlist (selección múltiple), en un solo paso."""
        n = self._playlists().remove_tracks(int(playlist_id), [int(t) for t in track_ids or []])
        return {"ok": True, "removed": n}

    def playlist_move(self, playlist_id: int, position: int, delta: int) -> dict[str, Any]:
        moved = self._playlists().move(int(playlist_id), int(position), int(delta))
        return {"ok": moved}

    def play_playlist(self, playlist_id: int, start: int = 0) -> dict[str, Any]:
        rows = self._playlists().tracks(int(playlist_id))
        if not rows:
            return {"ok": False, "error": "La playlist está vacía."}
        self._player().play_tracks(rows, start=int(start))
        return {"ok": True}

    def playlist_export(self, playlist_id: int) -> dict[str, Any]:
        if self._window is None:
            return {"ok": False, "error": "Sin ventana."}
        import webview

        pl = next((p for p in self._playlists().list_all() if p["id"] == int(playlist_id)), None)
        suggested = (pl["name"] if pl else "playlist") + ".m3u8"
        result = self._window.create_file_dialog(webview.SAVE_DIALOG, save_filename=suggested)
        if not result:
            return {"ok": False, "error": "Cancelado."}
        dest = result[0] if isinstance(result, (list, tuple)) else str(result)
        try:
            out = self._playlists().export_m3u8(int(playlist_id), dest)
        except OSError as e:
            return {"ok": False, "error": str(e)}
        return {"ok": True, "path": str(out)}

    def playlist_import(self) -> dict[str, Any]:
        if self._window is None:
            return {"ok": False, "error": "Sin ventana."}
        import webview

        result = self._window.create_file_dialog(
            webview.OPEN_DIALOG, file_types=("Playlists (*.m3u8;*.m3u)", "Todos (*.*)")
        )
        if not result:
            return {"ok": False, "error": "Cancelado."}
        src = result[0] if isinstance(result, (list, tuple)) else str(result)
        try:
            pid = self._playlists().import_m3u8(src)
        except OSError as e:
            return {"ok": False, "error": str(e)}
        added = len(self._playlists().tracks(pid))
        return {"ok": True, "id": pid, "added": added,
                "note": "Solo se añaden pistas que ya están en la biblioteca."}

    # --- Playlists inteligentes ------------------------------------------------
    # Se definen por reglas y se recalculan al abrirlas (library/smart.py).

    def smart_catalog(self) -> dict[str, Any]:
        """Campos, operadores, órdenes y plantillas para construir el editor."""
        from hifihub.library import smart
        return smart.catalog()

    def smart_list(self) -> list[dict[str, Any]]:
        """Tarjetas: nombre, resumen, nº de pistas, duración y hasta 4 portadas."""
        from hifihub.library import smart

        lib = self._library()
        out = []
        for sp in smart.list_all(lib):
            # Columnas mínimas: para la tarjeta no hace falta la fila entera.
            rows = smart.evaluate(lib, sp["spec"], cols="id, cover_path, duration", seed=sp["id"])
            covers = list(dict.fromkeys(r["cover_path"] for r in rows if r["cover_path"]))[:4]
            out.append({**sp, "summary": smart.summary(sp["spec"]), "n": len(rows), "covers": covers,
                        "duration": sum(r["duration"] or 0 for r in rows)})
        return out

    def smart_tracks(self, smart_id: int) -> dict[str, Any]:
        from hifihub.library import smart

        lib = self._library()
        sp = smart.get(lib, int(smart_id))
        if sp is None:
            return {"ok": False, "error": "La playlist inteligente ya no existe."}
        rows = smart.evaluate(lib, sp["spec"], seed=sp["id"])
        return {"ok": True, **sp, "summary": smart.summary(sp["spec"]),
                "tracks": [dict(r) for r in rows]}

    def smart_preview(self, spec: dict[str, Any]) -> dict[str, Any]:
        """Cuántas pistas cumplen unas reglas (contador en vivo del editor)."""
        from hifihub.library import smart

        try:
            return {"ok": True, **smart.count(self._library(), spec)}
        except smart.SmartError as e:
            return {"ok": False, "error": str(e)}

    def smart_save(self, smart_id: int | None, name: str, spec: dict[str, Any]) -> dict[str, Any]:
        from hifihub.library import smart

        try:
            sid = smart.save(self._library(), name, spec,
                             int(smart_id) if smart_id is not None else None)
        except smart.SmartError as e:
            return {"ok": False, "error": str(e)}
        return {"ok": True, "id": sid}

    def smart_delete(self, smart_id: int) -> dict[str, Any]:
        from hifihub.library import smart

        smart.delete(self._library(), int(smart_id))
        return {"ok": True}

    def smart_freeze(self, smart_id: int) -> dict[str, Any]:
        """Convierte el resultado ACTUAL en una playlist normal (fija, exportable)."""
        res = self.smart_tracks(smart_id)
        if not res["ok"]:
            return res
        return self.playlist_create_with(res["name"], [t["id"] for t in res["tracks"]])

    def library_stats(self) -> dict[str, Any]:
        return self._library().stats()

    def cover_uri(self, cover_path: str | None) -> str | None:
        """Portada como data URI (evita problemas de origen file:// en el WebView)."""
        if not cover_path or not Path(cover_path).exists():
            return None
        import base64

        data = Path(cover_path).read_bytes()
        return "data:image/jpeg;base64," + base64.b64encode(data).decode("ascii")

    # --- Reproductor ------------------------------------------------------

    def play_album(self, album: str | None) -> dict[str, Any]:
        self._player().play_album(album)
        return {"ok": True}

    def play_album_from(self, album: str | None, index: int) -> dict[str, Any]:
        rows = self._library().album_tracks(album)
        self._player().play_tracks(rows, start=index)
        return {"ok": True}

    def play_artist(self, name: str | None, shuffle: bool = False) -> dict[str, Any]:
        rows = self._library().tracks_by_artist(name)
        if not rows:
            return {"ok": False, "error": "Sin pistas de este artista."}
        ctrl = self._player()
        ctrl.set_shuffle(bool(shuffle))
        ctrl.play_tracks(rows)
        return {"ok": True, "total": len(rows)}

    def play_artist_from(self, name: str | None, index: int) -> dict[str, Any]:
        rows = self._library().tracks_by_artist(name)
        self._player().play_tracks(rows, start=int(index))
        return {"ok": True}

    def play_all_from(self, index: int) -> dict[str, Any]:
        """Reproduce toda la biblioteca desde la fila `index` de la vista
        Canciones (mismo orden que all_tracks)."""
        rows = self._library().list_all_tracks()
        self._player().play_tracks(rows, start=int(index))
        return {"ok": True}

    def play_ids(self, track_ids: list[int], start: int = 0) -> dict[str, Any]:
        """Reproduce EXACTAMENTE esta lista de pistas, en este orden.

        Preferible a `play_all_from` cuando la vista puede reordenar o filtrar: el
        orden viaja explícito en vez de depender de que la UI y la consulta del
        backend coincidan índice a índice.
        """
        lib = self._library()
        rows = []
        for tid in track_ids or []:
            try:
                row = lib.get_track(int(tid))
            except (TypeError, ValueError):
                continue
            if row is not None:
                rows.append(row)
        if not rows:
            return {"ok": False, "error": "Nada que reproducir."}
        start = max(0, min(int(start or 0), len(rows) - 1))
        self._player().play_tracks(rows, start=start)
        # Se devuelve `start` ya acotado: es la única forma determinista de
        # comprobarlo, porque `_index` lo sobrescribe después el observador de
        # playlist-pos de mpv mientras reconstruye la lista.
        return {"ok": True, "count": len(rows), "start": start}

    def player_play_index(self, index: int) -> dict[str, Any]:
        """Salta a una posición de la cola (desde el panel de Cola)."""
        self._player().play_index(int(index))
        return {"ok": True}

    def player_move(self, src: int, dst: int) -> dict[str, Any]:
        """Reordena la cola arrastrando (dst = posición final de la pista)."""
        return {"ok": self._player().move_in_queue(int(src), int(dst))}

    def player_toggle(self) -> dict[str, Any]:
        # Nada cargado pero hay una sesión guardada: el play la retoma.
        if self._controller is None or self._controller.current_track() is None:
            if self.resume_session().get("ok"):
                return {"playing": True}
        return self._player().toggle_pause()

    def player_next(self) -> dict[str, Any]:
        self._player().next()
        return {"ok": True}

    def player_prev(self) -> dict[str, Any]:
        self._player().prev()
        return {"ok": True}

    def player_seek(self, seconds: float) -> dict[str, Any]:
        self._player().seek(float(seconds))
        return {"ok": True}

    def player_volume(self, volume: float) -> dict[str, Any]:
        self._player().set_volume(float(volume))
        return {"ok": True}

    def player_shuffle(self, enabled: bool) -> dict[str, Any]:
        self._player().set_shuffle(bool(enabled))
        return {"ok": True}

    def player_repeat(self, mode: str) -> dict[str, Any]:
        self._player().set_repeat(str(mode))
        return {"ok": True}

    def player_exclusive(self, enabled: bool) -> dict[str, Any]:
        self._player().set_exclusive(bool(enabled))
        return {"ok": True}

    def player_devices(self) -> list[dict[str, Any]]:
        return self._player().audio_devices()

    def player_set_device(self, device: str) -> dict[str, Any]:
        cfg = Config.load()
        # Lo pendiente del perfil es del dispositivo que se deja: se guarda ya.
        self._flush_profile()
        cfg.audio_device = device or "auto"
        cfg.save()
        self._player().set_audio_device(cfg.audio_device)
        profile = None
        if cfg.device_profiles:
            profile = self._apply_device_profile(cfg.audio_device)
        return {"ok": True, "profile": profile}

    def player_queue(self) -> dict[str, Any]:
        return self._player().get_queue()

    def preview_stream(self, text: str) -> dict[str, Any]:
        """Escuchar antes de descargar: busca el audio en YouTube y lo reproduce
        sin guardar nada en disco (ni en la biblioteca)."""
        from hifihub.engine.sources import SourceError, youtube

        try:
            info = youtube.stream_info(text)
        except SourceError as e:
            return {"ok": False, "error": str(e)}
        self._player().play_stream(info)
        return {"ok": True, "title": info["title"], "artist": info.get("artist")}

    def player_play_file(self, path: str) -> dict[str, Any]:
        self._player().play_file(path)
        return {"ok": True}

    def set_replaygain(self, mode: str | None = None, preamp: float | None = None) -> dict[str, Any]:
        cfg = Config.load()
        ctrl = self._player()
        if mode is not None:
            cfg.replaygain_mode = mode if mode in ("off", "track", "album") else "track"
            ctrl.set_replaygain(cfg.replaygain_mode)
        if preamp is not None:
            try:
                cfg.replaygain_preamp = max(0.0, min(12.0, float(preamp)))
                ctrl.set_replaygain_preamp(cfg.replaygain_preamp)
            except (TypeError, ValueError):
                pass
        cfg.save()
        return {"mode": cfg.replaygain_mode, "preamp": cfg.replaygain_preamp}

    # --- Experiencia audiófila ---------------------------------------------

    def signal_path(self) -> dict[str, Any]:
        return self._player().signal_path()

    def get_eq(self) -> dict[str, Any]:
        return self._player().eq_state()

    def set_eq(self, gains: list[float] | None = None, enabled: bool | None = None,
               freqs: list[float] | None = None) -> dict[str, Any]:
        try:
            state = self._player().set_eq(gains, enabled, freqs)
        except ValueError as e:
            return {"error": str(e)}
        self._touch_profile()
        return state

    def reset_eq_freqs(self) -> dict[str, Any]:
        """Devuelve las frecuencias centrales a las ISO por defecto."""
        state = self._player().set_eq(freqs=[])     # lista vacía = restaurar ISO
        self._touch_profile()
        return state

    def set_eq_solo(self, band: int | None) -> dict[str, Any]:
        """Aísla una banda para afinarla de oído (None = quitar el aislamiento)."""
        return self._player().set_eq_solo(band)

    def list_eq_presets(self) -> list[dict[str, Any]]:
        """Presets de fábrica + los del usuario, marcados para poder agruparlos."""
        from hifihub.player.eq_presets import list_factory, list_presets

        user = [{**p, "factory": False} for p in list_presets()]
        return list_factory() + user

    def save_eq_preset(self, name: str) -> dict[str, Any]:
        from hifihub.player.eq_presets import PresetError, save_preset

        st = self._player().eq_state()
        try:
            return {"ok": True, "name": save_preset(name, st["gains"], st["freqs"])}
        except PresetError as e:
            return {"ok": False, "error": str(e)}

    def load_eq_preset(self, name: str, factory: bool = False) -> dict[str, Any]:
        from hifihub.player.eq_presets import PresetError, load_factory, load_preset

        try:
            data = load_factory(name) if factory else load_preset(name)
        except PresetError as e:
            return {"ok": False, "error": str(e)}
        state = self._player().set_eq(data["gains"], True, data.get("freqs"))
        self._touch_profile()
        return {**state, "why": data.get("why", "")}

    def delete_eq_preset(self, name: str) -> dict[str, Any]:
        from hifihub.player.eq_presets import delete_preset

        delete_preset(name)
        return {"ok": True}

    # --- Dispositivo y protección de picos------------------------

    def get_device_options(self) -> dict[str, Any]:
        cfg = Config.load()
        return {"keepalive": cfg.device_keepalive, "wait_open": cfg.device_wait_open,
                "limiter": cfg.limiter_enabled, "exclusive": cfg.wasapi_exclusive}

    def set_listening_mode(self, enabled: bool) -> dict[str, Any]:
        cfg = Config.load()
        cfg.listening_mode = bool(enabled)
        cfg.save()
        return self._player().set_listening_mode(cfg.listening_mode)

    def set_device_options(self, keepalive: bool | None = None,
                           wait_open: float | None = None,
                           limiter: bool | None = None) -> dict[str, Any]:
        cfg = Config.load()
        if keepalive is not None:
            cfg.device_keepalive = bool(keepalive)
        if wait_open is not None:
            try:
                cfg.device_wait_open = max(0.0, min(5.0, float(wait_open)))
            except (TypeError, ValueError):
                pass
        if limiter is not None:
            cfg.limiter_enabled = bool(limiter)
            self._player().set_limiter(cfg.limiter_enabled)
        cfg.save()
        self._player().set_device_options(cfg.device_keepalive, cfg.device_wait_open)
        return self.get_device_options()

    # --- Corrección de auriculares y crossfeed------------------------

    def list_headphones(self) -> list[dict[str, str]]:
        from hifihub.player.headphones import list_presets
        return list_presets()

    def set_headphone(self, name: str | None) -> dict[str, Any]:
        cfg = Config.load()
        cfg.headphone_correction = name or ""
        cfg.save()
        self._player().set_headphone(name or None)
        self._touch_profile()
        return {"headphone": cfg.headphone_correction}

    def import_headphone(self) -> dict[str, Any]:
        """Diálogo nativo para importar un ParametricEQ.txt (de autoeq.app)."""
        if self._window is None:
            return {"ok": False, "error": "Sin ventana."}
        import webview
        from hifihub.player.headphones import HeadphoneError, import_preset

        result = self._window.create_file_dialog(
            webview.OPEN_DIALOG, file_types=("AutoEq ParametricEQ (*.txt)", "Todos (*.*)")
        )
        if not result:
            return {"ok": False, "error": "Cancelado."}
        path = result[0] if isinstance(result, (list, tuple)) else str(result)
        try:
            name = import_preset(path)
        except (HeadphoneError, OSError) as e:
            return {"ok": False, "error": str(e)}
        return {"ok": True, "name": name}

    # --- «Para ti»: mezclas calculadas en local ---------------------------

    def for_you(self) -> dict[str, Any]:
        """Mezclas y cifras para la pantalla «Para ti». Todo se calcula aquí:
        no sale nada del equipo ni se consulta ningún servicio."""
        from hifihub.library.recommend import build_mixes, build_strips, headline_stats
        from hifihub.library.smart import foryou_mixes

        lib = self._library()
        # Las inteligentes marcadas «Mostrar en Para ti» van tras las automáticas.
        return {"stats": headline_stats(lib), "mixes": build_mixes(lib) + foryou_mixes(lib),
                "strips": build_strips(lib)}

    # --- Convolución por impulso---------------------------------

    def list_impulses(self) -> list[dict[str, Any]]:
        from hifihub.player.convolution import list_impulses

        return list_impulses()

    def get_convolution(self) -> dict[str, Any]:
        return {"convolution": Config.load().convolution}

    def set_convolution(self, name: str | None) -> dict[str, Any]:
        cfg = Config.load()
        cfg.convolution = name or ""
        cfg.save()
        res = self._player().set_convolution(cfg.convolution or None)
        self._touch_profile()
        return res

    def import_impulse(self) -> dict[str, Any]:
        """Diálogo nativo para importar un .wav de respuesta al impulso (REW…)."""
        if self._window is None:
            return {"ok": False, "error": "Sin ventana."}
        import webview

        files = self._window.create_file_dialog(
            webview.OPEN_DIALOG, allow_multiple=False,
            file_types=("Impulso (*.wav;*.flac;*.aiff)", "Todos (*.*)"),
        )
        if not files:
            return {"ok": False, "error": "Cancelado."}
        from hifihub.player.convolution import ConvolutionError, import_impulse

        try:
            return {"ok": True, **import_impulse(files[0])}
        except ConvolutionError as e:
            return {"ok": False, "error": str(e)}

    def delete_impulse(self, name: str) -> dict[str, Any]:
        from hifihub.player.convolution import delete_impulse

        cfg = Config.load()
        if cfg.convolution == name:      # si estaba activo, desactivarlo primero
            cfg.convolution = ""
            cfg.save()
            self._player().set_convolution(None)
        delete_impulse(name)
        return {"ok": True}

    def set_crossfeed(self, strength: float) -> dict[str, Any]:
        cfg = Config.load()
        try:
            cfg.crossfeed = max(0.0, min(1.0, float(strength)))
        except (TypeError, ValueError):
            cfg.crossfeed = 0.0
        cfg.save()
        self._player().set_crossfeed(cfg.crossfeed)
        self._touch_profile()
        return {"crossfeed": cfg.crossfeed}

    def get_lyrics(self, path: str) -> dict[str, Any]:
        from hifihub.metadata.lyrics import get_offset, parse_lrc, read_best_lyrics

        try:
            text = read_best_lyrics(path)
        except Exception:  # noqa: BLE001
            text = None
        offset = get_offset(path)
        if not text:
            return {"found": False, "synced": False, "lines": [], "offset": offset}
        # Algunos etiquetadores guardan la letra con los saltos ESCAPADOS (la
        # secuencia «\n» como texto): visto en la biblioteca real. Si hay más
        # escapados que saltos de verdad, se convierten.
        if text.count("\\n") > text.count("\n"):
            text = text.replace("\\r\\n", "\n").replace("\\n", "\n")
        return {"found": True, **parse_lrc(text), "offset": offset}

    def set_lyrics_offset(self, path: str, seconds: float) -> dict[str, Any]:
        """Desfase manual de la letra de una pista (no toca audio ni .lrc)."""
        from hifihub.metadata.lyrics import set_offset

        try:
            return {"ok": True, "offset": set_offset(path, seconds)}
        except (TypeError, ValueError, OSError) as e:
            return {"ok": False, "error": str(e)}

    def import_lrc(self, path: str) -> dict[str, Any]:
        """Elige un .lrc y lo deja junto al audio como letra de esa pista."""
        if self._window is None:
            return {"ok": False, "error": "Ventana no disponible."}
        import webview

        from hifihub.metadata.lyrics import import_lrc

        result = self._window.create_file_dialog(
            webview.OPEN_DIALOG, file_types=("Letras LRC (*.lrc;*.txt)", "Todos (*.*)"))
        if not result:
            return {"ok": False, "cancelled": True}
        src = result[0] if isinstance(result, (list, tuple)) else str(result)
        try:
            dst = import_lrc(path, src)
        except OSError as e:
            return {"ok": False, "error": f"No se pudo guardar la letra: {e}"}
        return {"ok": True, "sidecar": str(dst), **self.get_lyrics(path)}

    def cover_accent(self, cover_path: str | None) -> dict[str, Any]:
        """Color dominante de una portada (para los colores dinámicos)."""
        from hifihub.metadata.palette import dominant_color

        rgb = dominant_color(cover_path) if cover_path else None
        return {"rgb": list(rgb) if rgb else None}

    # --- Temporizador para dormir -------------------------------------------

    def player_sleep(self, mode: str | None, minutes: float = 0.0) -> dict[str, Any]:
        """mode: "time" (+ minutos), "track", "album" o None para quitarlo."""
        try:
            minutes = float(minutes or 0)
        except (TypeError, ValueError):
            minutes = 0.0
        return self._player().set_sleep_timer(mode or None, minutes)

    def player_sleep_state(self) -> dict[str, Any]:
        if self._controller is None:
            return {"mode": None, "remaining": None, "album": None}
        return self._controller.sleep_state()

    def spectrogram(self, path: str) -> dict[str, Any]:
        from hifihub.audio.spectrum import SpectrumError, spectrogram_png

        import base64
        if "://" in (path or ""):           # un stream: habría que bajarlo entero
            return {"ok": False, "error": "El espectro solo se calcula con archivos de la biblioteca."}
        try:
            png = spectrogram_png(path)
        except SpectrumError as e:
            return {"ok": False, "error": str(e)}
        return {"ok": True, "uri": "data:image/png;base64," + base64.b64encode(png).decode("ascii")}

    def spectral_check(self, path: str) -> dict[str, Any]:
        from hifihub.audio.spectrum import SpectrumError, analyze

        if "://" in (path or ""):
            return {"ok": False, "error": "Solo con archivos de la biblioteca."}
        try:
            a = analyze(path)
        except SpectrumError as e:
            return {"ok": False, "error": str(e)}
        return {
            "ok": True, "cutoff_khz": a.cutoff_khz,
            "nyquist_khz": a.nyquist_hz / 1000, "ratio": a.ratio,
            "suspicious": a.suspicious, "verdict": a.verdict,
        }

    # --- Salud de la biblioteca (library/health.py) -------------------------
    # El análisis corre en su propio hilo y con su PROPIA conexión a la base:
    # con WAL, leer y escribir desde dos conexiones no se bloquea, y así no se
    # mezclan sus transacciones con las de la interfaz.

    def health_summary(self) -> dict[str, Any]:
        from hifihub.library import health

        return health.summary(self._library())

    def health_start(self, force: bool = False) -> dict[str, Any]:
        from hifihub.library import health
        from hifihub.library.db import Library

        if getattr(self, "_health_job", None) is not None and self._health_job.is_alive():
            return {"ok": False, "error": "El análisis ya está en marcha."}
        self._health_cancel = threading.Event()
        db_path = self._library().db_path

        def job() -> None:
            lib = Library(db_path)
            try:
                health.run(lib, self._bus.emit, force=bool(force), cancel=self._health_cancel)
            except Exception as e:  # noqa: BLE001
                self._bus.emit("health:complete", {"error": str(e)})
            finally:
                lib.close()

        self._health_job = threading.Thread(target=job, name="hifihub-health", daemon=True)
        self._health_job.start()
        return {"ok": True, "pending": len(health.pending(self._library(), bool(force)))}

    def health_cancel(self) -> dict[str, Any]:
        if getattr(self, "_health_cancel", None) is not None:
            self._health_cancel.set()
        return {"ok": True}

    def track_health(self, track_id: int) -> dict[str, Any] | None:
        from hifihub.library import health

        return health.track_health(self._library(), int(track_id))

    # --- Forma de onda y medidores ---------------------------------------

    def get_waveform(self, path: str) -> dict[str, Any]:
        """Forma de onda precalculada (se cachea; la primera vez ~0,2–0,5 s)."""
        import subprocess

        from hifihub.audio import waveform

        if "://" in (path or ""):           # un stream: no se descarga para dibujarlo
            return {"ok": False, "error": "stream"}
        try:
            return {"ok": True, **waveform.get(path)}
        except (OSError, ValueError, subprocess.SubprocessError) as e:
            return {"ok": False, "error": str(e)}

    def player_meters(self, enabled: bool) -> dict[str, Any]:
        return self._player().set_meters(bool(enabled))

    def player_meters_reset(self) -> dict[str, Any]:
        return self._player().reset_meters()

    # --- ABX (player/abx.py) ------------------------------------------------

    def abx_choose_file(self) -> str | None:
        if self._window is None:
            return None
        import webview

        result = self._window.create_file_dialog(
            webview.OPEN_DIALOG, file_types=("Audio (*.*)",))
        if not result:
            return None
        return result[0] if isinstance(result, (list, tuple)) else str(result)

    def abx_start(self, mode: str, path_b: str | None = None, trials: int = 10) -> dict[str, Any]:
        """Prepara (mide niveles, alinea) y arranca una sesión ABX a ciegas."""
        from hifihub.player.abx import ABXError, ABXSession

        self.abx_cancel()
        try:
            session = ABXSession(self._player(), mode, trials=trials, path_b=path_b)
            session.prepare()
            self._abx = session
            return {"ok": True, **session.begin()}
        except ABXError as e:
            return {"ok": False, "error": str(e)}

    def abx_versions(self, track_a: int, track_b: int, trials: int = 10) -> dict[str, Any]:
        """ABX entre dos versiones de la biblioteca: suena A y B se compara."""
        lib = self._library()
        a, b = lib.get_track(int(track_a)), lib.get_track(int(track_b))
        if a is None or b is None:
            return {"ok": False, "error": "No se encontraron las dos versiones."}
        self.abx_cancel()
        self._player().play_tracks([a])
        import time
        time.sleep(0.6)   # que mpv abra A antes de añadirle la pista B
        return self.abx_start("files", b["path"], trials)

    def abx_select(self, which: str) -> dict[str, Any]:
        from hifihub.player.abx import ABXError

        try:
            return {"ok": True, **self._abx_session().select(which)}
        except ABXError as e:
            return {"ok": False, "error": str(e)}

    def abx_answer(self, guess: str) -> dict[str, Any]:
        from hifihub.player.abx import ABXError

        try:
            res = self._abx_session().answer(guess)
        except ABXError as e:
            return {"ok": False, "error": str(e)}
        if res.get("done"):
            self._abx = None
        return {"ok": True, **res}

    def abx_cancel(self) -> dict[str, Any]:
        session = getattr(self, "_abx", None)
        if session is not None:
            session.close()
        self._abx = None
        return {"ok": True}

    def _abx_session(self):
        from hifihub.player.abx import ABXError

        session = getattr(self, "_abx", None)
        if session is None or not session.active:
            raise ABXError("No hay una sesión ABX en curso.")
        return session

    # --- Fase 3: volumen, perfiles por dispositivo y sesión de escucha ---------

    def volume_state(self) -> dict[str, Any]:
        """Tope, subida gradual y volumen en el DAC (sin arrancar libmpv)."""
        if self._controller is not None:
            return self._controller.volume_state()
        cfg = Config.load()
        return {"volume": None, "max": cfg.volume_max, "ramp": cfg.volume_ramp,
                "dac": cfg.dac_volume}

    def _device_description(self, name: str) -> str:
        if name in ("", "auto"):
            return "Predeterminado del sistema"
        try:
            for d in self._player().audio_devices():
                if d.get("name") == name:
                    return d.get("description") or name
        except Exception:  # noqa: BLE001
            pass
        return name

    def _apply_device_profile(self, name: str) -> dict[str, Any] | None:
        """Aplica el perfil del dispositivo `name` (o le crea uno con lo actual).

        Lo aplicado se copia también a la configuración general, para que
        Ajustes y el siguiente arranque muestren lo mismo que suena.
        """
        from hifihub.player import device_profiles

        ctrl = self._player()
        desc = self._device_description(name)
        settings = device_profiles.get(name, desc)
        if settings is None:
            try:
                device_profiles.save(name, desc, ctrl.profile_settings())
            except OSError:
                pass
            return {"device": name, "description": desc, "created": True}
        ctrl.apply_profile(settings)
        cfg = Config.load()
        cur = ctrl.profile_settings()
        cfg.headphone_correction = cur["headphone"]
        cfg.crossfeed = cur["crossfeed"]
        cfg.convolution = cur["convolution"]
        cfg.volume_max = cur["volume_max"]
        cfg.dac_volume = cur["dac_volume"]
        cfg.loudness_comp = cur["loudness"]
        cfg.loudness_ref = cur["loudness_ref"]
        cfg.upsample_rate = cur["upsample"]
        cfg.wasapi_exclusive = cur["exclusive"]
        cfg.save()
        payload = {"device": name, "description": desc, "created": False}
        self._bus.emit("player:profile", payload)
        return payload

    PROFILE_SAVE_DELAY = 1.0

    def _touch_profile(self, now: bool = False) -> None:
        """Guarda lo actual en el perfil del dispositivo en uso (si están activos).

        Diferido PROFILE_SAVE_DELAY s: arrastrar un deslizador escribe una vez.
        """
        if self._controller is None or not Config.load().device_profiles:
            return
        if self._profile_timer is not None:
            self._profile_timer.cancel()
            self._profile_timer = None
        if now:
            self._save_profile()
            return
        self._profile_timer = threading.Timer(self.PROFILE_SAVE_DELAY, self._save_profile)
        self._profile_timer.daemon = True
        self._profile_timer.start()

    def _flush_profile(self) -> None:
        if self._profile_timer is not None:
            self._profile_timer.cancel()
            self._profile_timer = None
            self._save_profile()

    def _save_profile(self) -> None:
        from hifihub.player import device_profiles

        self._profile_timer = None
        cfg = Config.load()
        if self._controller is None or not cfg.device_profiles:
            return
        name = cfg.audio_device or "auto"
        try:
            device_profiles.save(name, self._device_description(name),
                                 self._controller.profile_settings())
        except OSError:
            pass

    def device_profiles_list(self) -> dict[str, Any]:
        from hifihub.player import device_profiles

        cfg = Config.load()
        return {"enabled": cfg.device_profiles, "current": cfg.audio_device or "auto",
                "profiles": device_profiles.summary()}

    def device_profile_delete(self, name: str) -> dict[str, Any]:
        from hifihub.player import device_profiles

        return {"ok": device_profiles.delete(str(name))}

    def _session_rows(self, kind: str, ref: Any) -> tuple[list, str]:
        """Pistas y título de lo que se escucha en la sesión (álbum o playlist)."""
        lib = self._library()
        if kind == "playlist":
            pid = int(ref)
            name = next((p["name"] for p in self._playlists().list_all() if p["id"] == pid),
                        "Playlist")
            return list(self._playlists().tracks(pid)), name
        if kind == "smart":
            from hifihub.library import smart

            sp = smart.get(lib, int(ref))
            if sp is None:
                return [], ""
            return list(smart.evaluate(lib, sp["spec"], seed=sp["id"])), sp["name"]
        return list(lib.album_tracks(ref)), ref or "Sin álbum"

    def session_data(self, kind: str, ref: Any) -> dict[str, Any]:
        """Todo lo de la «Sesión de escucha» que se sabe SIN red: pistas, ficha
        técnica y DR/sonoridad medidos (Biblioteca › Salud)."""
        from hifihub.library import health
        from hifihub.player.controller import _row_to_track

        kind = kind if kind in ("album", "playlist", "smart") else "album"
        rows, title = self._session_rows(kind, ref)
        if not rows:
            return {"ok": False, "error": "No hay pistas que escuchar."}
        lib = self._library()
        tracks = [_row_to_track(r) for r in rows]
        artists = {r["album_artist"] or r["artist"] for r in rows} - {None}
        artist = artists.pop() if len(artists) == 1 else ("Varios artistas" if artists else None)
        dr, lufs = [], []
        for t in tracks:
            h = health.track_health(lib, t["id"]) if t.get("id") else None
            if h and h.get("dr") is not None:
                dr.append(h["dr"])
            if h and h.get("lufs") is not None:
                lufs.append(h["lufs"])
        formats = sorted({f"{(t['codec'] or '?').upper()} {t['sample_rate'] / 1000:g} kHz"
                          + (f" / {t['bit_depth']}-bit" if t.get("bit_depth") else "")
                          for t in tracks if t.get("sample_rate")})
        return {
            "ok": True, "kind": kind, "ref": ref, "title": title, "artist": artist,
            "tracks": tracks,
            "cover": next((t["cover_path"] for t in tracks if t.get("cover_path")), None),
            "duration": sum(t.get("duration") or 0 for t in tracks),
            "date": next((r["date"] for r in rows if r["date"]), None) if kind == "album" else None,
            "formats": formats, "lossless": all(t["lossless"] for t in tracks),
            "dr": round(sum(dr) / len(dr), 1) if dr else None,
            "lufs": round(sum(lufs) / len(lufs), 1) if lufs else None,
        }

    def session_credits(self, album: str | None) -> dict[str, Any]:
        """Créditos de un álbum SIN red: los de las etiquetas y, si ya se
        consultó, los guardados de MusicBrainz. En una playlist se piden los del
        álbum de la pista que suena."""
        from hifihub.metadata import credits

        rows = self._library().album_tracks(album)
        if not rows:
            return {"ok": False}
        artists = {r["album_artist"] or r["artist"] for r in rows} - {None}
        artist = artists.pop() if len(artists) == 1 else ("Varios artistas" if artists else None)
        return {"ok": True, "album": album, "artist": artist,
                "local": credits.local_tags(rows[0]["path"]),
                "credits": credits.cached(album or "", artist),
                "date": next((r["date"] for r in rows if r["date"]), None)}

    def album_credits_fetch(self, album: str | None) -> dict[str, Any]:
        """Consulta MusicBrainz (solo al pulsar el botón) y guarda el resultado."""
        from hifihub.metadata import credits

        info = self.session_credits(album)
        if not info.get("ok"):
            return {"ok": False, "error": "El álbum no tiene pistas."}
        rows = self._library().album_tracks(album)
        return credits.fetch(album or "", info["artist"], rows[0]["path"], len(rows))

    def open_musicbrainz(self, url: str) -> dict[str, Any]:
        """Abre la ficha de MusicBrainz en el navegador del sistema (nunca dentro
        de la ventana: navegar fuera de la interfaz la perdería). Solo ese dominio."""
        import webbrowser

        url = str(url or "")
        if not url.startswith("https://musicbrainz.org/"):
            return {"ok": False}
        webbrowser.open(url)
        return {"ok": True}

    def session_play(self, kind: str, ref: Any, index: int = 0) -> dict[str, Any]:
        """Empieza la sesión: la colección en su orden (sin aleatorio)."""
        ctrl = self._player()
        rows, _title = self._session_rows(kind, ref)
        if not rows:
            return {"ok": False, "error": "No hay pistas que escuchar."}
        if ctrl._shuffle:
            ctrl.set_shuffle(False)
            self._bus.emit("player:modes", {"shuffle": False, "repeat": ctrl._repeat,
                                            "volume": ctrl._volume})
        ctrl.play_tracks(rows, max(0, min(int(index), len(rows) - 1)))
        return {"ok": True}

    def session_mode(self, active: bool) -> dict[str, Any]:
        """Mientras la sesión está abierta, el audio manda: prioridad de CPU para
        la reproducción y los trabajos de fondo (análisis, lotes) por detrás,
        aunque el Modo Escucha esté apagado. La interfaz, por su parte, deja de
        pintar todo lo que no es la sesión (escucha.js)."""
        self._session_on = bool(active)
        ctrl = self._controller if not active else self._player()
        if ctrl is not None:
            ctrl.set_session(self._session_on)
        if active:
            self._session_stats_prev = None
        return {"ok": True, "active": self._session_on}

    def session_stats(self) -> dict[str, Any]:
        """Lo que gasta la app ahora (CPU de todos sus procesos y RAM privada).

        Se pide cada pocos segundos con la sesión abierta, para que se vea que
        la sesión deja la máquina tranquila. CPU = tiempo de CPU consumido desde
        la consulta anterior, en % de UN núcleo (lo mismo que se midió en el plan).
        """
        import time as _time

        import psutil

        me = psutil.Process()
        cpu_s, priv = 0.0, 0
        for p in [me] + me.children(recursive=True):
            try:
                t = p.cpu_times()
                cpu_s += t.user + t.system
                priv += p.memory_info().private
            except (psutil.Error, AttributeError):
                pass
        now = _time.monotonic()
        prev = getattr(self, "_session_stats_prev", None)
        self._session_stats_prev = (now, cpu_s)
        cpu = None
        if prev and now > prev[0]:
            cpu = round(max(0.0, (cpu_s - prev[1]) / (now - prev[0]) * 100), 1)
        return {"cpu": cpu, "ram_mb": round(priv / 2**20)}

    # --- Fase 4: radio sónica, AutoEq por curva y Discord -----------------------

    def sonic_status(self) -> dict[str, Any]:
        from hifihub.library import sonic

        running = self._sonic_job is not None and self._sonic_job.is_alive()
        return {**sonic.status(self._library()), "running": running}

    def sonic_start(self) -> dict[str, Any]:
        """Analiza en segundo plano las pistas que faltan (sonic:progress/complete).

        Usa su PROPIA conexión a la biblioteca: el hilo escribe mientras la
        interfaz sigue leyendo por la principal.
        """
        from hifihub.library import sonic
        from hifihub.library.db import Library

        if self._sonic_job is not None and self._sonic_job.is_alive():
            return {"ok": False, "error": "El análisis ya está en marcha."}
        pending = sonic.status(self._library())["pending"]
        cancel = threading.Event()
        db_path = self._library().db_path

        def job() -> None:
            lib = Library(db_path)
            try:
                sonic.run(lib, self._bus.emit, cancel=cancel)
            except Exception as e:  # noqa: BLE001
                self._bus.emit("sonic:complete", {"error": str(e)})
            finally:
                lib.close()
                self._sonic_space = None          # hay vectores nuevos: recalcular

        self._sonic_cancel = cancel
        self._sonic_job = threading.Thread(target=job, name="hifihub-sonic", daemon=True)
        self._sonic_job.start()
        return {"ok": True, "pending": pending}

    def sonic_cancel(self) -> dict[str, Any]:
        if self._sonic_cancel is not None:
            self._sonic_cancel.set()
        return {"ok": True}

    def _space(self):
        from hifihub.library import sonic

        if self._sonic_space is None:
            self._sonic_space = sonic.Space(self._library())
        return self._sonic_space

    RADIO_BATCH = 10

    def radio_start(self, track_id: int) -> dict[str, Any]:
        """Radio sónica: la pista elegida y las que más se le parecen. La cola se
        alarga sola mientras suene (ver _radio_extend)."""
        from hifihub.library import sonic

        st = sonic.status(self._library())
        space = self._space()
        if int(track_id) not in space:
            return {"ok": False, "need_analysis": True, "pending": st["pending"],
                    "error": "Para la radio hay que analizar antes cómo suena la biblioteca."}
        ids = [int(track_id)] + space.similar(int(track_id), self.RADIO_BATCH)
        rows = [r for r in (self._library().get_track(i) for i in ids) if r is not None]
        ctrl = self._player()
        if ctrl._shuffle:
            ctrl.set_shuffle(False)
        ctrl.play_tracks(rows, 0)
        self._radio = {"ids": [r["id"] for r in rows]}
        return {"ok": True, "count": len(rows), "partial": st["pending"] > 0}

    def _radio_extend(self, payload: dict) -> None:
        """Si suena la radio y quedan pocas, añade las siguientes parecidas a la
        que suena. Si el usuario puso otra cosa, la radio se apaga sola."""
        radio, ctrl = self._radio, self._controller
        if radio is None or ctrl is None:
            return
        queue = [t.get("id") for t in ctrl.get_queue()["queue"]]
        if queue != radio["ids"]:
            self._radio = None                    # suena otra cola: ya no es la radio
            return
        if payload.get("index", 0) < len(queue) - 3:
            return
        cur = (payload.get("track") or {}).get("id")

        def grow() -> None:
            more = self._space().similar(cur, self.RADIO_BATCH, exclude=set(queue))
            rows = [r for r in (self._library().get_track(i) for i in more) if r is not None]
            if rows and self._radio is radio:
                ctrl.add_to_queue(rows)
                radio["ids"] = radio["ids"] + [r["id"] for r in rows]

        threading.Thread(target=grow, name="hifihub-radio", daemon=True).start()

    def journey_play(self, from_id: int, to_id: int, steps: int = 8) -> dict[str, Any]:
        """Viaje de A a B: una cola que va de una pista a otra por pasos parecidos."""
        space = self._space()
        if int(from_id) not in space or int(to_id) not in space:
            from hifihub.library import sonic

            return {"ok": False, "need_analysis": True,
                    "pending": sonic.status(self._library())["pending"],
                    "error": "Para el viaje hay que analizar antes cómo suena la biblioteca."}
        ids = space.journey(int(from_id), int(to_id), max(2, min(30, int(steps))))
        rows = [r for r in (self._library().get_track(i) for i in ids) if r is not None]
        ctrl = self._player()
        if ctrl._shuffle:
            ctrl.set_shuffle(False)
        self._radio = None
        ctrl.play_tracks(rows, 0)
        return {"ok": True, "count": len(rows)}

    def autoeq_choose_measurement(self) -> str | None:
        """Diálogo para elegir la medición (CSV de AutoEq o exportación de REW)."""
        if self._window is None:
            return None
        import webview

        res = self._window.create_file_dialog(
            webview.OPEN_DIALOG,
            file_types=("Medición (*.csv;*.txt)", "Todos (*.*)"))
        if not res:
            return None
        return res[0] if isinstance(res, (list, tuple)) else str(res)

    def autoeq_fit(self, path: str, opts: dict[str, Any] | None = None,
                   name: str | None = None) -> dict[str, Any]:
        """Calcula la corrección desde una medición. Con `name`, la guarda como
        preset de auriculares y la activa."""
        from hifihub.player import autoeq_fit, headphones

        opts = opts or {}
        try:
            res = autoeq_fit.fit_file(
                path, target_path=opts.get("target") or None,
                bass_db=float(opts.get("bass", 0)), tilt=float(opts.get("tilt", 0)),
                max_gain=float(opts.get("max_gain", 6)), n_filters=int(opts.get("filters", 10)))
        except (OSError, ValueError, KeyError, StopIteration) as e:
            return {"ok": False, "error": f"No se pudo leer la medición: {e}"}
        out = {"ok": True, "rms_before": res.rms_before, "rms_after": res.rms_after,
               "preamp": res.preamp, "filters": len(res.filters),
               "freqs": res.freqs, "wanted": res.wanted, "got": res.got,
               "text": autoeq_fit.to_parametric_eq(res)}
        if name:
            clean = re.sub(r'[\\/:*?"<>|]', "", str(name)).strip()[:80] or "Mi auricular"
            headphones.USER_DIR.mkdir(parents=True, exist_ok=True)
            (headphones.USER_DIR / f"{clean.replace(' ', '_')}.txt").write_text(out["text"], encoding="utf-8")
            out["name"] = clean
            self.set_headphone(clean)
        return out

    def _sync_discord(self, cfg: Config | None = None) -> None:
        """Arranca o para Discord Rich Presence según la configuración."""
        from hifihub.scrobble.discord import DEFAULT_CLIENT_ID

        cfg = cfg or Config.load()
        client_id = cfg.discord_client_id or DEFAULT_CLIENT_ID   # vacío = «HiFi Hub»
        want = cfg.discord_presence
        cur = self._discord
        if cur is not None and (not want or cur.client_id != client_id):
            cur.close()
            self._discord = None
        if want and self._discord is None:
            from hifihub.scrobble.discord import DiscordPresence

            self._discord = DiscordPresence(client_id)
            self._presence_update()

    def _presence_update(self) -> None:
        d, ctrl = self._discord, self._controller
        if d is None or ctrl is None:
            return
        try:
            pos = float(ctrl._player._mpv.time_pos or 0)
        except Exception:  # noqa: BLE001
            pos = 0.0
        d.update(ctrl.current_track(), ctrl.is_playing(), pos)

    def ui_resync(self) -> dict[str, Any]:
        """La página se acaba de (re)cargar: se le cuenta qué suena.

        Si la página se recarga con la música sonando (la comprobación de
        index.html recarga si faltó algún .js/.css), la interfaz vuelve vacía; aquí
        se reenvía el estado sin efectos secundarios (sin contar escuchas ni
        reiniciar el scrobble, que sí haría _emit_track)."""
        ctrl = self._controller
        if ctrl is None or ctrl.current_track() is None:
            return {"ok": True, "resynced": False}
        q = ctrl.get_queue()
        self._bus.emit("player:modes", {"shuffle": q["shuffle"], "repeat": q["repeat"],
                                        "volume": q["volume"]})
        self._bus.emit("player:track", {"track": ctrl.current_track(), "index": q["index"],
                                        "total": len(q["queue"]), **ctrl.neighbours()})
        try:
            m = ctrl._player._mpv
            self._bus.emit("player:position", {"duration": m.duration or 0})
            self._bus.emit("player:position", {"position": m.time_pos or 0})
        except Exception:  # noqa: BLE001
            pass
        self._bus.emit("player:state", {"playing": ctrl.is_playing()})
        self._bus.emit("player:volume", ctrl.volume_state())
        self._bus.emit("player:signalpath", ctrl.signal_path())
        self._bus.emit("player:sleep", ctrl.sleep_state())
        return {"ok": True, "resynced": True}

    # --- Estudio-procesado offline-----------------------------------

    def studio_available(self) -> dict[str, Any]:
        from hifihub.studio import chain, mastering
        return {"pedalboard": chain.AVAILABLE, "matchering": mastering.AVAILABLE}

    def studio_catalog(self) -> dict[str, Any]:
        from hifihub.studio import presets
        from hifihub.studio.chain import CATALOG
        return {
            "effects": [{"type": e.type, "label": e.label, "params": e.params} for e in CATALOG],
            "presets": presets.list_presets(),
        }

    def studio_get_preset(self, name: str) -> list[dict[str, Any]]:
        from hifihub.studio import presets
        try:
            return presets.get_preset_chain(name)
        except KeyError:
            return []

    def studio_scan_vst3(self) -> list[dict[str, str]]:
        from hifihub.studio.plugins import scan_vst3
        return [{"name": p.name, "path": p.path} for p in scan_vst3()]

    def studio_process(self, opts: dict[str, Any]) -> dict[str, Any]:
        """Procesa una pista/álbum a copias en un hilo. Avance por eventos studio:*."""
        from hifihub.studio.chain import AVAILABLE
        if not AVAILABLE:
            return {"ok": False, "error": "Instala el extra 'studio' (pedalboard)."}

        track_ids = opts.get("track_ids") or []
        chain = opts.get("chain") or []
        if not track_ids or not chain:
            return {"ok": False, "error": "Faltan pistas o efectos."}

        lib = self._library()
        rows = [lib.get_track(int(t)) for t in track_ids]
        paths_ = [r["path"] for r in rows if r]
        out_dir = opts.get("out_dir") or None

        threading.Thread(
            target=self._run_studio, args=(paths_, chain, out_dir), daemon=True
        ).start()
        return {"ok": True, "total": len(paths_)}

    def _run_studio(self, paths_: list[str], chain: list, out_dir: str | None) -> None:
        from hifihub.studio.chain import StudioError, default_output_path, process_file

        done = 0
        added = 0
        for src in paths_:
            try:
                dst = default_output_path(src, out_dir)
                process_file(src, dst, chain)
                self._finalize_studio_output(src, dst)
                added += 1
                self._bus.emit("studio:item", {"src": src, "dst": str(dst), "ok": True,
                                               "done": done + 1, "total": len(paths_)})
            except (StudioError, Exception) as e:  # noqa: BLE001
                self._bus.emit("studio:item", {"src": src, "ok": False, "error": str(e),
                                               "done": done + 1, "total": len(paths_)})
            done += 1
        self._bus.emit("studio:complete", {"total": len(paths_), "added": added})

    def _finalize_studio_output(self, src: str, dst: Path) -> None:
        """Da a la copia procesada los metadatos del original + ReplayGain + alta
        en la biblioteca, para que aparezca junto a la original al instante."""
        from hifihub.studio.chain import copy_metadata

        copy_metadata(src, dst)   # tags + portada + letra (título con «(procesado)»)
        try:
            from hifihub.audio.loudness import LoudnessError, scan_files
            scan_files([dst])     # volumen uniforme como el resto de la biblioteca
        except (LoudnessError, Exception):  # extra, no debe abortar
            pass
        try:
            from hifihub.library import scanner
            self._library().upsert_track(scanner._build_track(dst, dst.stat().st_mtime))
        except Exception:  # noqa: BLE001
            pass

    def studio_preview(self, path: str, chain: list, seconds: float = 20.0) -> dict[str, Any]:
        """Genera un clip corto procesado (para A/B) y devuelve su ruta temporal."""
        from hifihub.studio.chain import AVAILABLE, StudioError, _mkstemp_closed, _run_ffmpeg, process_file
        if not AVAILABLE:
            return {"ok": False, "error": "pedalboard no instalado."}
        try:
            clip = _mkstemp_closed(".flac")
            _run_ffmpeg(["-t", str(seconds), "-i", path, "-c:a", "flac", str(clip)])
            out = _mkstemp_closed(".flac")
            process_file(clip, out, chain)
            clip.unlink(missing_ok=True)
            return {"ok": True, "original": path, "processed": str(out)}
        except (StudioError, OSError) as e:
            return {"ok": False, "error": str(e)}

    def studio_master(self, target: str, reference: str, out_dir: str | None = None) -> dict[str, Any]:
        from hifihub.studio.chain import default_output_path
        from hifihub.studio.mastering import AVAILABLE, StudioError, match_reference
        if not AVAILABLE:
            return {"ok": False, "error": "Instala el extra 'studio' (matchering)."}

        def run():
            try:
                dst = default_output_path(target, out_dir)
                match_reference(target, reference, dst)
                self._finalize_studio_output(target, dst)
                self._bus.emit("studio:complete", {"total": 1, "dst": str(dst), "added": 1})
            except (StudioError, Exception) as e:  # ex
                self._bus.emit("studio:item", {"src": target, "ok": False, "error": str(e)})

        threading.Thread(target=run, daemon=True).start()
        return {"ok": True}

    # --- Descargas --------------------------------------------------------

    def start_download(self, opts: dict[str, Any]) -> dict[str, Any]:
        """Lanza una descarga en segundo plano. Devuelve {job_id} de inmediato.

        opts: url, dir, profile, template, sample_rate?, bit_depth?
        El avance llega por eventos: download:progress / :complete / :error.
        """
        url = (opts.get("url") or "").strip()
        if not url:
            return {"ok": False, "error": "El enlace no puede estar vacío."}

        cfg = Config.load()
        dest = Path(opts.get("dir") or cfg.download_dir)
        template = opts.get("template") or "flat"

        try:
            prof = profiles.get_profile(opts.get("profile") or cfg.default_profile)
        except ValueError as e:
            return {"ok": False, "error": str(e)}
        if prof.recodes and (opts.get("sample_rate") or opts.get("bit_depth")):
            prof = prof.with_resample(
                _int_or_none(opts.get("sample_rate")),
                _int_or_none(opts.get("bit_depth")),
            )

        sections = opts.get("sections") or None
        if sections:
            from hifihub.engine.sections import SectionError, parse_ranges
            try:
                parse_ranges(sections)  # validar antes de lanzar el hilo
            except SectionError as e:
                return {"ok": False, "error": str(e)}

        job = dict(
            enrich=bool(opts.get("enrich", cfg.enrich_library)),
            acoustid_key=cfg.acoustid_api_key,
            analyze_bpm_key=cfg.analyze_bpm_key,
            replaygain=cfg.apply_replaygain,
            sections=sections,
            exact_cuts=bool(opts.get("exact_cuts")),
            split_chapters=bool(opts.get("split_chapters")),
            sponsorblock=bool(opts.get("sponsorblock", cfg.sponsorblock)),
            cookies_browser=cfg.cookies_browser,
            cookies_file=cfg.cookies_file,
            player_clients=cfg.youtube_player_clients,
            pacing=cfg.download_pacing,
        )
        # los timestamps son del video original.
        job["multi_source"] = bool(opts.get("multi_source", cfg.multi_source)) and not sections
        # Fuentes habilitadas (youtube / archive). Una sola = se usa esa sí o sí;
        # las dos = gana la de mayor calidad real.
        job["sources"] = opts.get("sources") or cfg.download_sources
        job["spotify_client_id"] = cfg.spotify_client_id
        job["spotify_client_secret"] = cfg.spotify_client_secret

        with self._lock:
            self._job_counter += 1
            job_id = f"job{self._job_counter}"

        thread = threading.Thread(
            target=self._run_download,
            args=(job_id, url, dest, prof, template, job),
            daemon=True,
        )
        self._jobs[job_id] = thread
        thread.start()
        return {"ok": True, "job_id": job_id}

    def _run_download(self, job_id, url, dest, prof, template, job) -> None:
        def hook(d: dict[str, Any]) -> None:
            self._bus.emit("download:progress", _progress_payload(job_id, d))

        def stage(msg: str) -> None:
            self._bus.emit("download:progress", {
                "job_id": job_id, "status": "searching", "stage": msg,
            })

        self._bus.emit("download:progress", {
            "job_id": job_id, "status": "starting", "percent": 0.0,
        })
        multi = job.pop("multi_source", False)
        selection = job.pop("sources", "")
        sp_id = job.pop("spotify_client_id", "")
        sp_secret = job.pop("spotify_client_secret", "")
        try:
            from hifihub.engine import sources as src

            # El postprocesado es común a todas las fuentes; el resto del job son
            # opciones de yt-dlp que solo entiende la lane de YouTube.
            post = src.PostProcess(
                enrich=job.pop("enrich", True),
                acoustid_key=job.pop("acoustid_key", ""),
                analyze_bpm_key=job.pop("analyze_bpm_key", False),
                replaygain=job.pop("replaygain", True),
            )
            selected = src.parse_selection(selection)

            # "Buscar mejor origen" (multi_source) sigue siendo el comparador
            # dentro de yt-dlp (incluye SoundCloud) y solo aplica a YouTube.
            if multi and selected == [src.youtube.NAME]:
                url = self._resolve_source(job_id, url, job)

            res = src.resolve(
                url, selected=selected, spotify_client_id=sp_id,
                spotify_client_secret=sp_secret, progress=stage,
            )

            if res.kind == "tracks":
                self._download_wanted(job_id, res, dest, prof, template, job,
                                      post, selected, hook, stage)
            else:
                self._emit_sources(job_id, res)
                src.download_candidate(
                    res.chosen, dest, profile=prof, template=template,
                    post=post, yt_job=job, progress=hook, stage=stage,
                )
            self._bus.emit("download:complete", {"job_id": job_id})
        except Exception as e:  # noqa: BLE001
            from hifihub.engine.downloader import humanize_error
            self._bus.emit("download:error", {"job_id": job_id, "error": humanize_error(str(e))})
        finally:
            self._jobs.pop(job_id, None)

    def _emit_sources(self, job_id: str, res) -> None:
        """Manda a la UI la comparación de fuentes y cuál se eligió."""
        if not res.candidates:
            return
        from hifihub.engine import sources as src

        self._bus.emit("download:sources", {
            "job_id": job_id,
            "sources": [
                {"source": src.source_label(c.source), "quality": c.quality.label(),
                 "match": c.match_score, "original": c.is_original_input,
                 "chosen": c is res.chosen, "title": c.title,
                 "tracks": c.track_count, "notes": c.notes}
                for c in res.candidates
            ],
        })

    def _download_wanted(self, job_id, res, dest, prof, template, job, post,
                         selected, hook, stage) -> None:
        """Catálogo (playlist/álbum de Spotify, Deezer o Apple Music): resuelve y
        baja canción a canción."""
        from hifihub.engine import sources as src

        total = len(res.wanted)
        ok = 0
        for i, wanted in enumerate(res.wanted, start=1):
            stage(f"[{i}/{total}] {wanted.query or wanted.title}")
            try:
                one = src.resolve_track(wanted, selected=selected, progress=stage)
                self._emit_sources(job_id, one)
                src.download_candidate(
                    one.chosen, dest, profile=prof, template=template,
                    post=post, yt_job=job, progress=hook, stage=stage,
                )
                ok += 1
            except Exception as e:  # noqa: BLE001 — una canción no aborta la lista
                self._bus.emit("download:progress", {
                    "job_id": job_id, "status": "searching",
                    "stage": f"[{i}/{total}] sin resultado: {e}",
                })
        stage(f"Catálogo terminado: {ok}/{total} descargadas.")

    def _resolve_source(self, job_id: str, url: str, job: dict[str, Any]) -> str:
        """Busca la mejor fuente y emite la comparación. Devuelve la URL a usar."""
        from hifihub.engine.multisource import find_best_source

        self._bus.emit("download:progress", {
            "job_id": job_id, "status": "searching", "stage": "buscando mejores fuentes…",
        })
        cands = find_best_source(
            url,
            cookies_browser=job.get("cookies_browser", ""),
            cookies_file=job.get("cookies_file", ""),
            progress=lambda msg: self._bus.emit(
                "download:progress", {"job_id": job_id, "status": "searching", "stage": msg}
            ),
        )
        if not cands:
            return url
        self._bus.emit("download:sources", {
            "job_id": job_id,
            "sources": [
                {"source": c.source, "quality": c.quality.label(),
                 "match": c.match_score, "original": c.is_original_input,
                 "chosen": i == 0, "title": c.title}
                for i, c in enumerate(cands)
            ],
        })
        best = cands[0]
        return url if best.is_original_input else best.url

    def start_batch(self, opts: dict[str, Any]) -> dict[str, Any]:
        """Lanza un lote desde un .txt en un hilo. Avance por eventos batch:*."""
        from hifihub.batch.queue import parse_links_file, run_batch
        from hifihub.batch.registry import Registry

        file = opts.get("file")
        if not file or not Path(file).exists():
            return {"ok": False, "error": "Archivo de lote no válido."}
        try:
            urls = parse_links_file(file)
        except OSError as e:
            return {"ok": False, "error": str(e)}
        if not urls:
            return {"ok": False, "error": "El archivo no contiene enlaces."}

        cfg = Config.load()
        dest = Path(opts.get("dir") or cfg.download_dir)
        job = dict(
            profile=opts.get("profile") or cfg.default_profile,
            template=opts.get("template") or "flat",
            enrich=bool(opts.get("enrich", cfg.enrich_library)),
            acoustid_key=cfg.acoustid_api_key,
            replaygain=cfg.apply_replaygain,
            cookies_browser=cfg.cookies_browser,
            cookies_file=cfg.cookies_file,
            player_clients=cfg.youtube_player_clients,
            pacing=cfg.download_pacing,
            concurrency=cfg.batch_concurrency,
            on_event=lambda ch, p: self._bus.emit(ch, p),
            registry=Registry(),
        )
        threading.Thread(
            target=lambda: run_batch(urls, dest, **job), daemon=True
        ).start()
        return {"ok": True, "total": len(urls)}


def _int_or_none(value: Any) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _progress_payload(job_id: str, d: dict[str, Any]) -> dict[str, Any]:
    status = d.get("status")
    payload: dict[str, Any] = {"job_id": job_id, "status": status}
    if status == "downloading":
        total = d.get("total_bytes") or d.get("total_bytes_estimate")
        done = d.get("downloaded_bytes") or 0
        payload["percent"] = round(done / total * 100, 1) if total else None
        payload["speed"] = (d.get("_speed_str") or "").strip() or None
        payload["eta"] = d.get("eta")
        payload["filename"] = d.get("filename")
    elif status == "finished":
        # Fin de la descarga del stream.
        payload["percent"] = 100.0
        payload["stage"] = "postprocesando"
    return payload
