"""Unidades de CD y la tabla de contenidos (TOC) de un CD de audio, sin dependencias.

Se habla directamente con Windows (DeviceIoControl sobre «\\\\.\\D:»), que es lo
mismo que hacen por debajo los programas de ripeo: sin abrir cyanrip, la app sabe
al instante si hay un disco, cuántas pistas tiene, cuánto dura y su Disc ID de
MusicBrainz, y puede enseñar las ediciones posibles ANTES de ripear.

El Disc ID sigue el algoritmo publicado por MusicBrainz (SHA-1 de primera y última
pista, lead-out y los 99 desplazamientos, en base64 con «._-»): comprobado con su
disco de ejemplo (49HHV7Eb8UKF3aQiNmu1GR8vKTY-). En los CD «enhanced» (la última
pista es de datos) cuentan solo las de audio y el lead-out se adelanta 11 400
sectores, como manda la especificación.
"""
# Imports
from __future__ import annotations

import base64
import hashlib
import struct
import sys
from dataclasses import dataclass, field

FRAMES_PER_SECOND = 75          # sectores de audio por segundo (CD-DA)
PREGAP = 150                    # los 2 s iniciales que MusicBrainz suma a cada LBA
DATA_GAP = 11400                # separación audio/datos en un CD enhanced

IOCTL_CDROM_READ_TOC = 0x00024000
IOCTL_STORAGE_QUERY_PROPERTY = 0x002D1400
DRIVE_CDROM = 5
ERROR_NOT_READY = 21


class CdError(RuntimeError):
    pass


@dataclass
class CdTrack:
    number: int
    lba: int                    # primer sector
    is_data: bool = False
    frames: int = 0             # duración en sectores

    @property
    def seconds(self) -> float:
        return self.frames / FRAMES_PER_SECOND


@dataclass
class Toc:
    first: int                  # Primera pista
    last: int                   # Ultima pista
    leadout: int                # LBA del lead-out
    tracks: list[CdTrack] = field(default_factory=list)

    @property
    def audio(self) -> list[CdTrack]:
        return [t for t in self.tracks if not t.is_data]

    @property
    def seconds(self) -> float:
        return sum(t.seconds for t in self.audio)

    def _mb_parts(self) -> tuple[int, int, int, list[int]]:
        """Primera y última pista de audio, lead-out y desplazamientos (+150)."""
        audio = self.audio 
        if not audio: # Cd no contiene audio
            raise CdError("El disco no tiene pistas de audio.")
        first, last = audio[0].number, audio[-1].number # Se toman la primera y ultima pista del cd
        leadout = self.leadout
        data_after = [t for t in self.tracks if t.is_data and t.number > last]
        if data_after:                       # Detecta si es CD enhanced de manera que sabe los datos van al final de todas las pistas
            leadout = data_after[0].lba - DATA_GAP
        return first, last, leadout + PREGAP, [t.lba + PREGAP for t in audio]

    def disc_id(self) -> str:
        first, last, leadout, offsets = self._mb_parts()
        return disc_id(first, last, leadout, offsets)

    def mb_toc(self) -> str:
        """El TOC en el formato del parámetro `toc` de MusicBrainz (búsqueda difusa
        cuando el Disc ID exacto aún no está en la base de datos)."""
        first, last, leadout, offsets = self._mb_parts()
        return " ".join(str(x) for x in (first, last, leadout, *offsets))

    def cddb_id(self) -> int:
        """Identificador FreeDB/CDDB, igual que cyanrip."""
        first, _last, leadout, offsets = self._mb_parts()
        digits = 0
        for off in offsets:
            m = off // FRAMES_PER_SECOND
            while m:
                digits, m = digits + m % 10, m // 10
        return (((digits % 0xFF) << 24) | ((leadout // FRAMES_PER_SECOND - offsets[0] // FRAMES_PER_SECOND) << 8)
                | self.audio[-1].number)

    def accuraterip_ids(self) -> tuple[int, int, int, int]:
        """Pistas de audio, id1, id2, cddb con los que AccurateRip indexa el disco.

        Suma de los inicios y suma ponderada por número de pista, más el final del audio.
        """
        _first, _last, leadout, offsets = self._mb_parts()
        starts = [o - PREGAP for o in offsets]
        end = leadout - PREGAP
        id1 = (sum(starts) + end) & 0xFFFFFFFF
        id2 = (sum((s or 1) * t.number for s, t in zip(starts, self.audio)) + end * (len(starts) + 1)) & 0xFFFFFFFF
        return len(starts), id1, id2, self.cddb_id()

    def to_dict(self) -> dict:
        """Para guardarlo junto al álbum ripeado (y completarlo después sin el CD)."""
        return {"first": self.first, "last": self.last, "leadout": self.leadout,
                "tracks": [[t.number, t.lba, t.is_data, t.frames] for t in self.tracks]}

    @classmethod
    def from_dict(cls, d: dict) -> "Toc":
        return cls(first=int(d["first"]), last=int(d["last"]), leadout=int(d["leadout"]),
                   tracks=[CdTrack(int(n), int(lba), bool(data), int(fr)) for n, lba, data, fr in d["tracks"]])


def disc_id(first: int, last: int, leadout_offset: int, offsets: list[int]) -> str:
    """Disc ID de MusicBrainz a partir de los desplazamientos """
    text = f"{first:02X}{last:02X}{leadout_offset:08X}" + "".join(
        f"{offsets[i] if i < len(offsets) else 0:08X}" for i in range(99))
    digest = base64.b64encode(hashlib.sha1(text.encode("ascii")).digest()).decode("ascii")
    return digest.translate(str.maketrans("+/=", "._-"))


def parse_toc(raw: bytes) -> Toc:
    """Estructura CDROM_TOC de Windows -> Toc.

    Cabecera de 4 bytes (longitud, primera y última pista) y 8 bytes por entrada:
    reservado, Control/ADR, número de pista, reservado y dirección MSF (0, M, S,
    F). La entrada 0xAA es el lead-out. Control & 4 = pista de datos.
    """
    if len(raw) < 4:
        raise CdError("La unidad devolvió un TOC vacío.")
    first, last = raw[2], raw[3]
    if not (1 <= first <= last <= 99):
        raise CdError("La unidad devolvió un TOC no válido.")
    entries: list[tuple[int, int, bool]] = []
    for i in range(last - first + 2):
        o = 4 + i * 8
        if o + 8 > len(raw):
            raise CdError("El TOC está incompleto.")
        control = raw[o + 1] & 0x0F
        number = raw[o + 2]
        m, s, f = raw[o + 5], raw[o + 6], raw[o + 7]
        lba = (m * 60 + s) * FRAMES_PER_SECOND + f - PREGAP
        entries.append((number, lba, bool(control & 0x04)))
    if entries[-1][0] != 0xAA:
        raise CdError("El TOC no trae el lead-out.")
    leadout = entries[-1][1]
    tracks = []
    for (num, lba, data), nxt in zip(entries[:-1], entries[1:]):
        tracks.append(CdTrack(num, lba, data, max(0, nxt[1] - lba)))
    return Toc(first=first, last=last, leadout=leadout, tracks=tracks)


# --- Windows -------------------------------------------------------------------------
# Solo se trabajo soporte de ripeo en windows

def _kernel32():
    if sys.platform != "win32":
        raise CdError("Ripear CD solo está disponible en Windows.")
    import ctypes
    from ctypes import wintypes

    k = ctypes.WinDLL("kernel32", use_last_error=True)
    k.CreateFileW.restype = wintypes.HANDLE
    k.CreateFileW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID,
                              wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
    k.DeviceIoControl.argtypes = [wintypes.HANDLE, wintypes.DWORD, wintypes.LPVOID, wintypes.DWORD,
                                  wintypes.LPVOID, wintypes.DWORD, ctypes.POINTER(wintypes.DWORD),
                                  wintypes.LPVOID]
    k.CloseHandle.argtypes = [wintypes.HANDLE]
    k.GetDriveTypeW.argtypes = [wintypes.LPCWSTR]
    return k


def _ioctl(letter: str, code: int, inbuf: bytes = b"", outsize: int = 804) -> bytes:
    import ctypes
    from ctypes import wintypes

    k = _kernel32()
    drive = letter.strip().rstrip(":\\/").upper()
    path = "\\\\.\\" + drive + ":"
    GENERIC_READ, SHARE_RW, OPEN_EXISTING = 0x80000000, 0x3, 3
    h = k.CreateFileW(path, GENERIC_READ, SHARE_RW, None, OPEN_EXISTING, 0, None)
    if h in (None, wintypes.HANDLE(-1).value):
        raise CdError(f"No se pudo abrir la unidad {letter} (error {ctypes.get_last_error()}).")
    try:
        out = ctypes.create_string_buffer(outsize)
        inb = ctypes.create_string_buffer(inbuf, len(inbuf)) if inbuf else None
        got = wintypes.DWORD(0)
        ok = k.DeviceIoControl(h, code, inb, len(inbuf), out, outsize, ctypes.byref(got), None)
        if not ok:
            err = ctypes.get_last_error()
            if err == ERROR_NOT_READY:
                raise CdError("No hay ningún disco en la unidad.")
            raise CdError(f"La unidad no respondió (error {err}).")
        return out.raw[:got.value]
    finally:
        k.CloseHandle(h)


def read_toc(letter: str) -> Toc:
    """TOC del disco que hay en la unidad (sin leer audio: es instantáneo)."""
    return parse_toc(_ioctl(letter, IOCTL_CDROM_READ_TOC))


def drive_model(letter: str) -> str:
    """Fabricante y modelo de la unidad (STORAGE_DEVICE_DESCRIPTOR)."""
    try:
        raw = _ioctl(letter, IOCTL_STORAGE_QUERY_PROPERTY, struct.pack("<II", 0, 0) + b"\0" * 4, 1024)
    except CdError:
        return ""

    def text(offset: int) -> str:
        if not offset or offset >= len(raw):
            return ""
        end = raw.find(b"\0", offset)
        return raw[offset:end if end >= 0 else None].decode("ascii", "replace").strip()

    vendor_off, product_off = struct.unpack_from("<II", raw, 12)
    return " ".join(p for p in (text(vendor_off), text(product_off)) if p)


def list_drives() -> list[dict]:
    """Unidades ópticas del equipo: letra, modelo y si hay un CD de audio dentro."""
    if sys.platform != "win32":
        return []
    k = _kernel32()
    mask = k.GetLogicalDrives()
    out = []
    for i in range(26):
        if not mask & (1 << i):
            continue
        letter = f"{chr(65 + i)}:"
        if k.GetDriveTypeW(letter + "\\") != DRIVE_CDROM:
            continue
        info = {"letter": letter, "model": drive_model(letter), "disc": False, "tracks": 0}
        try:
            toc = read_toc(letter)
            info.update(disc=True, tracks=len(toc.audio))
        except CdError as e:
            info["status"] = str(e)
        out.append(info)
    return out
