"""HiFi Hub — Gestor y reproductor de bibliotecas musicales Hifi."""

__version__ = "1.1.2"

# Si el usuario actualizó yt-dlp desde la app, la copia
# nueva vive en CONFIG_DIR/overrides/ y debe tener precedencia sobre la del
# bundle/venv. Hay que insertarla en sys.path ANTES de que cualquier módulo haga
# `import yt_dlp`, y todos los submódulos de hifihub pasan por este __init__.
def _bootstrap_overrides() -> None:
    # Imports de sys y os
    import os
    import sys

    home = os.environ.get("HIFIHUB_HOME") or os.path.join(os.path.expanduser("~"), ".hifihub")
    overrides = os.path.join(home, "overrides")
    if os.path.isdir(overrides) and overrides not in sys.path:
        sys.path.insert(0, overrides)


_bootstrap_overrides()


# numpy (espectro, BPM, estudio) trae OpenBLAS, que reserva búferes por hilo al
# importarse. Medido en un equipo de 12 hilos: +380 MB de memoria comprometida al
# hacer `import numpy`, frente a +10 MB con un solo hilo. La app solo usa FFT y
# operaciones vectoriales (no álgebra matricial pesada), así que un hilo basta.
# setdefault: si el usuario ya fijó la variable, se respeta.
def _limit_blas_threads() -> None:
    import os

    os.environ.setdefault("OPENBLAS_NUM_THREADS", "1")


_limit_blas_threads()
