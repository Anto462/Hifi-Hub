"""Color de acento a partir de una portada.

Se reduce la portada a una paleta pequeña y se elige el color que es mas consistente en lo
frecuente y con saturación. Después se acota su luminosidad para que funcione
sobre el fondo oscuro de TanatosUi.

La portada que llega es la miniatura cacheada (~300 px), así que el cálculo
cuesta pocos milisegundos; aun así se recuerda por ruta.
"""

from __future__ import annotations

import colorsys
from functools import lru_cache
from pathlib import Path

# Límites de luminosidad/saturación del acento resultante.
_L_MIN, _L_MAX = 0.45, 0.68
_S_MIN = 0.35


@lru_cache(maxsize=64)
def dominant_color(cover_path: str | Path) -> tuple[int, int, int] | None:
    """Devuelve (r, g, b) o None si la portada no se puede leer."""
    try:
        from PIL import Image

        with Image.open(cover_path) as img:
            small = img.convert("RGB").resize((64, 64))
    except (OSError, ValueError):
        return None

    pal = small.quantize(colors=8, method=Image.Quantize.MEDIANCUT)
    palette = pal.getpalette() or []
    counts = sorted(pal.getcolors() or [], reverse=True)   # [(n, índice)]
    total = sum(n for n, _ in counts) or 1

    best, best_score = None, -1.0
    for n, idx in counts:
        r, g, b = palette[idx * 3: idx * 3 + 3]
        h, l, s = colorsys.rgb_to_hls(r / 255, g / 255, b / 255)
        # Un gris por mucho que ocupe no sirve como acento: pesa la saturación,
        # y se descartan casi-negros y casi-blancos.
        if l < 0.08 or l > 0.95:
            continue
        score = (n / total) * (0.25 + s)
        if score > best_score:
            best, best_score = (h, l, s), score
    if best is None:
        return None

    h, l, s = best
    l = min(_L_MAX, max(_L_MIN, l))
    s = max(_S_MIN, s) if s > 0.08 else s   # un gris se queda gris, solo se aclara
    r, g, b = colorsys.hls_to_rgb(h, l, s)
    return round(r * 255), round(g * 255), round(b * 255)
