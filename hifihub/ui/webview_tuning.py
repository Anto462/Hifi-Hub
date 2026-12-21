"""Ajustes de WebView2 que reducen lo que la interfaz consume, sin tocar el audio.

La interfaz es casi todo el consumo de la app parte de ello es por las animaciones lo cual se
solventa al activar el modo de baja animacion o el que las eliminas pero otra parte es por
los servicios de webview2

- Red de fondo: WebView2 abre por su cuenta conexiones a servicios de Microsoft
  (SmartScreen, configuración, Bing) que una app local no necesita. Con estos
  flags se pasó de 5 destinos remotos a solo el DNS del propio sistema.
- Memoria al minimizar: `MemoryUsageTargetLevel = Low` hace que WebView2 suelte
  memoria mientras no se ve. Medido con la ventana oculta: −121 MB de working
  set (el renderer pasa de 133 a 20 MB) y la VRAM de 95 a 60 MB. La página sigue
  viva: al restaurar no hay que recargar nada.
- Descartado tras pruebas: descargar la página entera al minimizar solo ahorraba
  ≈44 MB de memoria privada más (296 frente a 340 MB a los 45 s) a cambio de
  recargar la interfaz al volver. El working set no sirve para compararlo:
  Windows lo recorta igual a los ~30 s de minimizar.
"""

from __future__ import annotations

import os
import threading
from typing import Any

# La variable de entorno SUSTITUYE a los argumentos que fija pywebview (no se
# suman), así que repetimos los suyos: --disable-features=ElasticOverscroll y
# --allow-file-access-from-files. Los nombres de función desconocidos se ignoran.
_PYWEBVIEW_ARGS = "--allow-file-access-from-files"
_DISABLED_FEATURES = ",".join((
    "ElasticOverscroll",            # el de pywebview
    "msSmartScreenProtection",      # comprobación de reputación de URLs
    "msEdgeShoppingAssistant",
    "msSyncPromo",
    "msExperimentationAndConfigurationService",
    "OptimizationHints",
    "AutofillServerCommunication",
    "MediaRouter",
    "Translate",
    "DnsOverHttps",
))
QUIET_ARGS = " ".join((
    f"--disable-features={_DISABLED_FEATURES}",
    _PYWEBVIEW_ARGS,
    "--disable-background-networking",
    "--disable-component-update",
    "--disable-domain-reliability",
    "--disable-sync",
    "--no-pings",
    "--metrics-recording-only",
    "--dns-over-https-mode=off",
))
ENV_VAR = "WEBVIEW2_ADDITIONAL_BROWSER_ARGUMENTS"


def apply_quiet_network(enabled: bool, debug: bool = False) -> bool:
    """Fija los flags ANTES de `webview.start()` (WebView2 los lee al crearse).

    No pisa una variable que el usuario ya haya puesto, y en modo debug no actúa
    porque pywebview añade ahí su puerto de depuración remota.
    """
    if not enabled or debug or os.environ.get(ENV_VAR):
        return False
    os.environ[ENV_VAR] = QUIET_ARGS
    return True


def set_memory_target(window: Any, low: bool) -> bool:
    """Pide a WebView2 memoria baja (`low=True`) o normal.

    CoreWebView2 solo admite llamadas desde el hilo de la interfaz: se encola con
    BeginInvoke y NO se toca nada de .NET fuera de ese hilo (medido: leer
    propiedades desde un hilo de Python lanza o se queda colgado). Si algo falla
    (otra plataforma, WebView2 antiguo) se ignora: es un ahorro, no una función.
    """
    try:
        from System import Action  # type: ignore[import-not-found]

        form = window.native
        webview = form.browser.webview
    except Exception:  # noqa: BLE001 — sin WinForms/WebView2 no hay nada que hacer
        return False

    done = threading.Event()

    def on_ui_thread() -> None:
        try:
            from Microsoft.Web.WebView2.Core import (  # type: ignore[import-not-found]
                CoreWebView2MemoryUsageTargetLevel as Level,
            )

            webview.CoreWebView2.MemoryUsageTargetLevel = Level.Low if low else Level.Normal
        except Exception:  # noqa: BLE001
            pass
        finally:
            done.set()

    try:
        form.BeginInvoke(Action(on_ui_thread))
    except Exception:  # noqa: BLE001
        return False
    return done.wait(3)


def wire_memory_saver(window: Any) -> None:
    """Memoria baja mientras la ventana está minimizada; normal al volver."""
    window.events.minimized += lambda *_: set_memory_target(window, True)
    window.events.restored += lambda *_: set_memory_target(window, False)
