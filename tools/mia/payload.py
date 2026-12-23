"""The XNUP payload: what the boot shim hands the XNU loader.

This is the container the reference project's ``xnuloader/mkpayload.py`` writes and
``xnuloader/loader.c`` reads, reproduced here so this toolchain can build and inspect
the same bytes without needing that repository checked out.

Layout (all little-endian)::

    header    u32 magic 'XNUP' (0x50554E58), u32 size  (bytes after the header)
    entry[]   char name[16], u32 size, u32 reserved, u8 data[size] padded to 16
    end       one entry whose name is empty (24 zero bytes)

The loader finds the container by walking from ``PAYLOAD_BASE`` (0xF0000000 on the
reference phone) and matching the magic, so the container has to be self-describing:
it carries its own size, and every entry carries its own name and length.

``PAYLOAD_BASE`` is the one number in this whole project that is *not* safe to copy
from the reference phone: on a 12 GiB SC7280 it sits far above the RAM, and on this
4 GiB phone it is the last 16 MiB of the RAM -- inside the window the kernel is about
to claim.  :mod:`mia.preflight` exists to catch exactly that.
"""

from __future__ import annotations

import struct
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Tuple

MAGIC = b"XNUP"
MAGIC_U32 = 0x50554E58
HEADER_SIZE = 8
ENTRY_HEADER = 24
NAME_SIZE = 16
PAD = 16
END_ENTRY = b"\0" * ENTRY_HEADER

# xnuloader/loader.c PAYLOAD_BASE, and what the UEFI's memory map reserves for it.
PAYLOAD_BASE = 0xF0000000
PAYLOAD_MAX = 0x04000000


@dataclass
class Entry:
    name: str
    data: bytes


@dataclass
class Payload:
    entries: List[Entry] = field(default_factory=list)

    # -- building -----------------------------------------------------------
    def add(self, name: str, data: bytes) -> "Payload":
        if len(name.encode()) > NAME_SIZE:
            raise ValueError("entry name %r is longer than %d bytes" % (name, NAME_SIZE))
        self.entries.append(Entry(name, data))
        return self

    def get(self, name: str) -> Optional[bytes]:
        for entry in self.entries:
            if entry.name == name:
                return entry.data
        return None

    def names(self) -> List[str]:
        return [e.name for e in self.entries]

    # -- serialising --------------------------------------------------------
    def to_bytes(self) -> bytes:
        body = bytearray()
        for entry in self.entries:
            raw = entry.name.encode()
            body += struct.pack("<16sII", raw, len(entry.data), 0)
            body += entry.data
            body += b"\0" * (-len(entry.data) % PAD)
        body += END_ENTRY
        return struct.pack("<II", MAGIC_U32, len(body)) + bytes(body)

    def write(self, path: str) -> None:
        with open(path, "wb") as fh:
            fh.write(self.to_bytes())

    @property
    def size(self) -> int:
        return len(self.to_bytes())

    # -- reading ------------------------------------------------------------
    @classmethod
    def parse(cls, blob: bytes) -> "Payload":
        if len(blob) < HEADER_SIZE:
            raise ValueError("not an XNUP payload: too short")
        magic, size = struct.unpack_from("<II", blob, 0)
        if magic != MAGIC_U32:
            raise ValueError("not an XNUP payload: magic %#010x" % magic)
        if HEADER_SIZE + size > len(blob):
            raise ValueError("payload says %d bytes, the file is %d" % (size, len(blob) - HEADER_SIZE))
        out = cls()
        at = HEADER_SIZE
        end = HEADER_SIZE + size
        while at + ENTRY_HEADER <= end:
            name_raw, length, _reserved = struct.unpack_from("<16sII", blob, at)
            at += ENTRY_HEADER
            name = name_raw.split(b"\0", 1)[0].decode("utf-8", "replace")
            if not name:                       # the terminating empty entry
                break
            data = blob[at:at + length]
            if len(data) != length:
                raise ValueError("payload entry %r is truncated" % name)
            out.entries.append(Entry(name, data))
            at += length + (-length % PAD)
        return out

    @classmethod
    def read(cls, path: str) -> "Payload":
        with open(path, "rb") as fh:
            return cls.parse(fh.read())

    # -- reporting ----------------------------------------------------------
    def report(self) -> str:
        lines = ["XNUP payload, %d entries, %d bytes" % (len(self.entries), self.size)]
        for entry in self.entries:
            lines.append("  %-12s %8d bytes" % (entry.name, len(entry.data)))
        return "\n".join(lines)


def build(kernel: Optional[bytes] = None, ramdisk: Optional[bytes] = None,
          cmdline: Optional[str] = None, **extra: bytes) -> Payload:
    """Assemble a payload the way ``mkpayload.py`` does: kernel, ramdisk, cmdline, extras."""
    payload = Payload()
    if kernel is not None:
        payload.add("kernel", kernel)
    if ramdisk is not None:
        payload.add("ramdisk", ramdisk)
    if cmdline is not None:
        payload.add("cmdline", cmdline.encode() + b"\0")
    for name, data in extra.items():
        payload.add(name, data)
    return payload


def checksum(blob: bytes) -> str:
    """A short fingerprint of a payload, for comparing two builds."""
    import hashlib
    return hashlib.sha256(blob).hexdigest()[:16]
