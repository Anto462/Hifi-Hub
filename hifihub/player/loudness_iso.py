"""Compensación de sonoridad según las curvas de igual sonoridad (ISO 226:2003).

El oído pierde sensibilidad en graves y algo en agudos cuando se escucha bajo:
una mezcla hecha a ≈80 fon suena «delgada» a 50 fon aunque el archivo sea el
mismo. La compensación suma, banda a banda, la diferencia entre la curva de igual
sonoridad del nivel de escucha y la del nivel de referencia, para que el
equilibrio tonal percibido se parezca al de la referencia.

Sin calibrar el nivel real en la sala el nivel de escucha es una ESTIMACIÓN: se toma la referencia que el usuario
dice escuchar con el volumen al 100 % y se le resta la atenuación del volumen de
mpv (curva cúbica: 60·log10(vol/100) dB). Por eso la curva es aproximada y se
limita a ±MAX_DB.

La curva se aplica en el MISMO `firequalizer` que el EQ del usuario (se suman los
dos perfiles), así que no añade etapa; al mover el volumen se actualiza con
`af-command` sin reconstruir la cadena (medido: −20 dB exactos sin cortes).
"""

from __future__ import annotations

import math

# Tabla de la norma ISO 226:2003 (29 bandas de tercio de octava, 20 Hz–12,5 kHz):
# exponente de la percepción de sonoridad (af), magnitud de la función de
# transferencia lineal normalizada a 1 kHz (Lu) y umbral de audición (Tf).
FREQS = (20, 25, 31.5, 40, 50, 63, 80, 100, 125, 160, 200, 250, 315, 400, 500,
         630, 800, 1000, 1250, 1600, 2000, 2500, 3150, 4000, 5000, 6300, 8000,
         10000, 12500)
_AF = (0.532, 0.506, 0.480, 0.455, 0.432, 0.409, 0.387, 0.367, 0.349, 0.330,
       0.315, 0.301, 0.288, 0.276, 0.267, 0.259, 0.253, 0.250, 0.246, 0.244,
       0.243, 0.243, 0.243, 0.242, 0.242, 0.245, 0.254, 0.271, 0.301)
_LU = (-31.6, -27.2, -23.0, -19.1, -15.9, -13.0, -10.3, -8.1, -6.2, -4.5, -3.1,
       -2.0, -1.1, -0.4, 0.0, 0.3, 0.5, 0.0, -2.7, -4.1, -1.0, 1.7, 2.5, 1.2,
       -2.1, -7.1, -11.2, -10.7, -3.1)
_TF = (78.5, 68.7, 59.5, 51.1, 44.0, 37.5, 31.5, 26.5, 22.1, 17.9, 14.4, 11.4,
       8.6, 6.2, 4.4, 3.0, 2.2, 2.4, 3.5, 1.7, -1.3, -4.2, -6.0, -5.4, -1.5, 6.0,
       12.6, 13.9, 12.3)

# Rango en que la norma es válida (fon). Por debajo de 20 fon la curva no está
# definida en toda la banda: el nivel de escucha estimado se limita a ese mínimo.
PHON_MIN, PHON_MAX = 20.0, 90.0
# Tope de la corrección por banda. A 20 Hz, pasar de 80 a 40 fon pediría ≈ +22 dB:
# con un nivel solo estimado, tanto realce sería más error que ayuda.
MAX_DB = 12.0
# Nivel de referencia por defecto: ≈ 80 fon es el entorno de las salas de mezcla
# (83 dB SPL por canal en cine, algo menos en música).
DEFAULT_REF = 80.0


def spl(freq_index: int, phon: float) -> float:
    """Nivel de presión (dB SPL) que suena a `phon` fon en la banda dada."""
    af, lu, tf = _AF[freq_index], _LU[freq_index], _TF[freq_index]
    a = (4.47e-3 * (10 ** (0.025 * phon) - 1.15)
         + (0.4 * 10 ** ((tf + lu) / 10 - 9)) ** af)
    return (10 / af) * math.log10(a) - lu + 94


def listening_phon(ref_phon: float, volume: float) -> float:
    """Nivel de escucha estimado: la referencia menos la atenuación del volumen.

    mpv aplica el volumen con curva cúbica (amplitud = (vol/100)^3), así que
    restar 60·log10(vol/100) dB es exactamente lo que baja la señal.
    """
    ref = max(PHON_MIN, min(PHON_MAX, float(ref_phon)))
    if volume <= 0:
        return PHON_MIN
    level = ref + 60 * math.log10(min(100.0, float(volume)) / 100)
    return max(PHON_MIN, min(ref, level))


def compensation(listen_phon: float, ref_phon: float = DEFAULT_REF) -> list[tuple[float, float]]:
    """Ganancia por banda (Hz, dB) para oír a `listen_phon` como a `ref_phon`.

    En cada banda: cuánto más SPL relativo a 1 kHz pide el oído al nivel de
    escucha que al de referencia. A 1 kHz es 0 por definición del fon.
    """
    ref = max(PHON_MIN, min(PHON_MAX, float(ref_phon)))
    lis = max(PHON_MIN, min(ref, float(listen_phon)))
    out: list[tuple[float, float]] = []
    for i, f in enumerate(FREQS):
        g = (spl(i, lis) - lis) - (spl(i, ref) - ref)
        out.append((float(f), round(max(-MAX_DB, min(MAX_DB, g)), 2)))
    return out
