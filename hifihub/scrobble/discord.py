"""Discord Rich Presence opcional: «Escuchando …» en tu perfil de Discord.

Habla el protocolo IPC local de Discord (la tubería con nombre
`\\\\.\\pipe\\discord-ipc-N` en Windows): sin dependencias y sin red propia; es el
cliente de Discord, si está abierto, quien lo publica. Apagado por defecto: envía
a Discord lo que escuchas, así que solo se activa si el usuario lo pide.

Usa el «Application ID» de la aplicación «HiFi Hub» registrada en Discord (su
nombre es lo que aparece como «Escuchando <nombre>»). No es un secreto: es un
identificador público. Quien prefiera otro nombre puede poner el de su propia
aplicación (discord.com/developers/applications) en Ajustes.

Discord limita SET_ACTIVITY a unas 5 actualizaciones cada 20 s: aquí solo se
envía al cambiar de pista o al pausar/reanudar, y nunca desde el hilo de mpv (un
hilo propio hace la E/S; si Discord no está abierto se reintenta más tarde).
"""

from __future__ import annotations

import json
import os
import queue
import struct
import threading
import time
import uuid
from typing import Any

# Aplicación «HiFi Hub» en Discord: la que se usa si el usuario no pone otra.
DEFAULT_CLIENT_ID = "1577430244321787974"
OP_HANDSHAKE, OP_FRAME, OP_CLOSE = 0, 1, 2
ACTIVITY_LISTENING = 2
RETRY_SECS = 30.0


def encode(op: int, payload: dict[str, Any]) -> bytes:
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    return struct.pack("<II", op, len(data)) + data


def decode(raw: bytes) -> tuple[int, dict[str, Any]]:
    op, size = struct.unpack("<II", raw[:8])
    return op, json.loads(raw[8:8 + size].decode("utf-8") or "{}")


def activity_for(track: dict[str, Any] | None, playing: bool, position: float,
                 now: float | None = None) -> dict[str, Any] | None:
    """La actividad que se publica (None = borrarla, p. ej. en pausa)."""
    if not track or not playing or not track.get("title"):
        return None
    now = time.time() if now is None else now
    act: dict[str, Any] = {
        "type": ACTIVITY_LISTENING,
        "details": str(track["title"])[:128],
        "state": (f"de {track['artist']}" if track.get("artist") else "HiFi Hub")[:128],
    }
    start = int((now - max(0.0, position)) * 1000)
    act["timestamps"] = {"start": start}
    if track.get("duration"):
        act["timestamps"]["end"] = start + int(float(track["duration"]) * 1000)
    if track.get("album"):
        act["assets"] = {"large_text": str(track["album"])[:128]}
    return act


class DiscordPresence:
    """Publica la actividad desde un hilo propio. `update()` vuelve al instante."""

    def __init__(self, client_id: str) -> None:
        self.client_id = str(client_id or "").strip()
        self._q: queue.Queue = queue.Queue()
        self._pipe: Any = None
        self._retry_at = 0.0
        self._thread = threading.Thread(target=self._loop, name="hifihub-discord", daemon=True)
        self._thread.start()

    def update(self, track: dict[str, Any] | None, playing: bool, position: float = 0.0) -> None:
        self._q.put(activity_for(track, playing, position))

    def close(self) -> None:
        self._q.put(StopIteration)

    # --- hilo de E/S -----------------------------------------------------------------

    def _loop(self) -> None:
        last: Any = "nada"
        while True:
            item = self._q.get()
            if item is StopIteration:
                self._disconnect(clear=True)
                return
            while not self._q.empty():          # solo cuenta el estado más reciente
                nxt = self._q.get()
                if nxt is StopIteration:
                    self._disconnect(clear=True)
                    return
                item = nxt
            if item == last:
                continue
            if self._send_activity(item):
                last = item

    def _connect(self) -> bool:
        if self._pipe is not None:
            return True
        if not self.client_id or time.monotonic() < self._retry_at:
            return False
        for n in range(10):
            try:
                pipe = open(rf"\\.\pipe\discord-ipc-{n}", "r+b", buffering=0)
            except OSError:
                continue
            try:
                pipe.write(encode(OP_HANDSHAKE, {"v": 1, "client_id": self.client_id}))
                op, _data = self._read(pipe)
                if op == OP_FRAME:
                    self._pipe = pipe
                    return True
            except (OSError, ValueError, struct.error):
                pass
            pipe.close()
        self._retry_at = time.monotonic() + RETRY_SECS   # Discord cerrado: luego
        return False

    @staticmethod
    def _read(pipe: Any) -> tuple[int, dict[str, Any]]:
        head = pipe.read(8)
        if len(head) < 8:
            raise OSError("tubería cerrada")
        _op, size = struct.unpack("<II", head)
        return decode(head + pipe.read(size))

    def _send_activity(self, activity: dict[str, Any] | None) -> bool:
        if not self._connect():
            return False
        msg = {"cmd": "SET_ACTIVITY", "args": {"pid": os.getpid(), "activity": activity},
               "nonce": uuid.uuid4().hex}
        try:
            self._pipe.write(encode(OP_FRAME, msg))
            self._read(self._pipe)                # respuesta (no bloquear la tubería)
            return True
        except (OSError, ValueError, struct.error):
            self._disconnect()
            return False

    def _disconnect(self, clear: bool = False) -> None:
        if self._pipe is None:
            return
        try:
            if clear:
                self._pipe.write(encode(OP_FRAME, {"cmd": "SET_ACTIVITY", "nonce": uuid.uuid4().hex,
                                                   "args": {"pid": os.getpid(), "activity": None}}))
            self._pipe.close()
        except OSError:
            pass
        self._pipe = None
