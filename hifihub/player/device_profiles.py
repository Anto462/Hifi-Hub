"""Perfiles por dispositivo de salida: cada DAC o auricular recuerda su config.

Un perfil guarda lo que depende del transductor y no de la música: EQ, corrección
AutoEq, crossfeed, convolución, tope de volumen, volumen en el DAC, sonoridad ISO
226, sobremuestreo y modo exclusivo. Al cambiar de salida se aplica el perfil de
la nueva; mientras está activo, cada ajuste se guarda en él.

La clave es el nombre que usa mpv («wasapi/{GUID}» o «auto»). Windows REGENERA
esos GUID en algunas actualizaciones por lo que si el nombre ya
no existe pero hay UN perfil con la misma descripción (Ej: «Altavoces (USB HIFI
AUDIO)»), se toma ese y se vuelve a guardar con el nombre nuevo. Con dos o más
candidatos no se adivina por lo que el usuario debe colocarlo.
"""

from __future__ import annotations

import json
import os
import tempfile
import time
from pathlib import Path
from typing import Any

from hifihub import paths

# Ajustes que viajan con el dispositivo. Lo demás (ReplayGain, temporizador,
# medidores…) depende de la música o de la sesión, no del equipo.
KEYS = ("eq_enabled", "eq_gains", "eq_freqs", "headphone", "crossfeed", "convolution",
        "volume_max", "dac_volume", "loudness", "loudness_ref", "upsample", "exclusive")


def _file() -> Path:
    return paths.CONFIG_DIR / "device_profiles.json"


def load_all() -> dict[str, dict[str, Any]]:
    """Todos los perfiles: {nombre mpv: {"description", "settings", "updated"}}."""
    try:
        data = json.loads(_file().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    profiles = data.get("profiles") if isinstance(data, dict) else None
    return profiles if isinstance(profiles, dict) else {}


def _write(profiles: dict[str, dict[str, Any]]) -> None:
    # Escritura atómica: un corte a mitad no deja el JSON roto (se perderían todos).
    f = _file()
    f.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=f.parent, prefix=".profiles-", suffix=".json")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as h:
            json.dump({"version": 1, "profiles": profiles}, h, ensure_ascii=False, indent=1)
        os.replace(tmp, f)
    except OSError:
        Path(tmp).unlink(missing_ok=True)
        raise


def clean(settings: dict[str, Any]) -> dict[str, Any]:
    """Solo las claves conocidas (un JSON editado a mano no mete nada raro)."""
    return {k: settings[k] for k in KEYS if k in settings}


def get(name: str, description: str = "") -> dict[str, Any] | None:
    """Ajustes del perfil de `name`, o None si no tiene.

    Si el nombre no está pero la descripción coincide con UN solo perfil, se
    considera el mismo dispositivo con el GUID regenerado y se re-etiqueta.
    """
    profiles = load_all()
    entry = profiles.get(name)
    if entry is None and description:
        same = [k for k, v in profiles.items() if v.get("description") == description]
        if len(same) == 1:
            entry = profiles.pop(same[0])
            profiles[name] = entry
            try:
                _write(profiles)
            except OSError:
                pass
    return clean(entry.get("settings") or {}) if entry else None


def save(name: str, description: str, settings: dict[str, Any]) -> None:
    profiles = load_all()
    profiles[name] = {"description": description or "", "settings": clean(settings),
                      "updated": int(time.time())}
    _write(profiles)


def delete(name: str) -> bool:
    profiles = load_all()
    if profiles.pop(name, None) is None:
        return False
    _write(profiles)
    return True


def summary() -> list[dict[str, Any]]:
    """Lista para la interfaz: qué dispositivos tienen perfil y qué guardan."""
    out = []
    for name, v in load_all().items():
        s = v.get("settings") or {}
        out.append({"name": name, "description": v.get("description") or name,
                    "updated": v.get("updated"),
                    "eq": bool(s.get("eq_enabled")), "headphone": s.get("headphone") or "",
                    "volume_max": s.get("volume_max", 100), "exclusive": bool(s.get("exclusive"))})
    return out
