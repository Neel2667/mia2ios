"""Decode the flight record the boot shim leaves in the phone's pstore.

The shim writes a fixed-layout record into ``/reserved-memory/pstore_reserve_mem_region@0``
(``0xa0000000``, 4 MiB) because that region is plain RAM and survives a warm reset.  It is
the one channel a bring-up has that does not depend on a working UART: paint the screen,
write the registers down, reboot, read them back.

This module is the other half of that.  It knows the layout and nothing else, so it can
decode a dump taken any way at all -- a ``dd`` of the region, a hex editor, or bytes read
out of a kernel that has already parsed the tree.

The layout, little-endian, 128 bytes::

    0x00  magic          "MIA2LOG\0"            eight bytes, two words
    0x08  version        1                      the layout's version, not the shim's
    0x10  seq            1, 2, ...              which snapshot this is
    0x18  x0             the device tree pointer ABL passed
    0x20  x1             the second argument ABL passed
    0x28  current_el     CurrentEL
    0x30  sctlr_el1      SCTLR_EL1
    0x38  cntfrq_el0     the generic timer's frequency
    0x40  gicd_typer     GICD_TYPER  at 0x17a00004
    0x48  gicd_iidr      GICD_IIDR   at 0x17a00008
    0x50  uart_sr        MSM_UART_SR as found, BEFORE console_init
    0x58  console_dead   0 = the UARTDM took bytes, 1 = it never became ready
    0x60  dtb_magic      the raw u32 at x0 (0 if x0 was 0)
    0x68  (reserved, zero)

``vm/shim.S`` is the other side of this contract; if the two disagree, the shim is right
and this file is wrong.
"""

from __future__ import annotations

import struct
from dataclasses import dataclass
from typing import List, Optional, Tuple

MAGIC = b"MIA2LOG\0"
VERSION = 1
SIZE = 0x80

#: (name, offset, what it is).  The order is the order of the record, which is the order
#: the shim writes it in -- keeping them the same means a diff of one file against the
#: other is a diff of the layout.
FIELDS: Tuple[Tuple[str, int, str], ...] = (
    ("version", 0x08, "the layout's version, not the shim's"),
    ("seq", 0x10, "which snapshot this is"),
    ("x0", 0x18, "the device tree pointer ABL passed"),
    ("x1", 0x20, "the second argument ABL passed"),
    ("current_el", 0x28, "CurrentEL"),
    ("sctlr_el1", 0x30, "SCTLR_EL1"),
    ("cntfrq_el0", 0x38, "the generic timer's frequency"),
    ("gicd_typer", 0x40, "GICD_TYPER, at 0x17a00004"),
    ("gicd_iidr", 0x48, "GICD_IIDR, at 0x17a00008"),
    ("uart_sr", 0x50, "MSM_UART_SR as ABL left it, before console_init"),
    ("console_dead", 0x58, "0 = the UARTDM took bytes, 1 = it never became ready"),
    ("dtb_magic", 0x60, "the raw u32 at x0, 0 if x0 was 0"),
)

# MSM_UART_SR bits, from mainline drivers/tty/serial/msm_serial.c.
SR_TX_READY = 0x0004
SR_TX_EMPTY = 0x0008

FDT_MAGIC = 0xD00DFEED


class FlightLogError(Exception):
    """The bytes are not a flight record, or not one this tool understands."""


@dataclass
class FlightLog:
    """One decoded record."""

    offset: int
    version: int
    seq: int
    x0: int
    x1: int
    current_el: int
    sctlr_el1: int
    cntfrq_el0: int
    gicd_typer: int
    gicd_iidr: int
    uart_sr: int
    console_dead: int
    dtb_magic: int

    # ---- derived, because a bring-up wants the meaning and not the raw number ----
    @property
    def el(self) -> int:
        """The exception level, from CurrentEL's bits [3:2]."""
        return (self.current_el >> 2) & 0x3

    @property
    def uart_ready(self) -> bool:
        return bool(self.uart_sr & SR_TX_READY)

    @property
    def uart_empty(self) -> bool:
        return bool(self.uart_sr & SR_TX_EMPTY)

    @property
    def gic_spis(self) -> int:
        """SPI count from GICD_TYPER bits [4:0]: (ITLinesNumber + 1) * 32."""
        return ((self.gicd_typer & 0x1F) + 1) * 32

    @property
    def gic_cpus(self) -> int:
        """Redistributor count from GICD_TYPER bits [9:5]: CPUNumber + 1."""
        return ((self.gicd_typer >> 5) & 0x1F) + 1

    @property
    def dtb_magic_swapped(self) -> int:
        """The device tree magic byte-swapped into host order.

        A device tree is big-endian, so the bytes ``d0 0d fe ed`` arrive in a register as
        ``0xEDFE0DD0``.  Reporting both forms means a reader never has to do the swap in
        their head to decide whether the pointer was good.
        """
        return struct.unpack(">I", struct.pack("<I", self.dtb_magic & 0xFFFFFFFF))[0]

    @property
    def dtb_ok(self) -> bool:
        """Whether the record's first word really was an FDT magic.

        The shim stores the raw little-endian load of the tree's first word, which for a
        valid tree is ``0xEDFE0DD0`` -- the bytes ``d0 0d fe ed`` as a host register sees
        them.  Comparing that against ``FDT_MAGIC`` would say "not a tree" for every good
        tree, which is the kind of sign error that sends a bring-up looking for a bug in
        the wrong place.
        """
        return self.dtb_magic_swapped == FDT_MAGIC

    @property
    def seq_meaning(self) -> str:
        if self.seq == 1:
            return ("the snapshot taken after the screen was lit and before the console "
                    "was touched")
        if self.seq == 2:
            return ("the snapshot taken after the banner, so console_dead reflects a "
                    "real attempt to transmit")
        return "an unknown snapshot number"

    def describe(self) -> str:
        lines = ["flight record at offset %#x" % self.offset]
        if self.version != VERSION:
            lines.append("  version        %d   (this tool decodes version %d)"
                         % (self.version, VERSION))
        else:
            lines.append("  version        %d" % self.version)
        lines.append("  seq            %d   (%s)" % (self.seq, self.seq_meaning))
        lines.append("  x0             %#010x   the device tree pointer ABL passed" % self.x0)
        lines.append("  x1             %#010x   the second argument ABL passed" % self.x1)
        lines.append("  CurrentEL      EL%d   (%d)"
                     % (self.el, self.current_el))
        lines.append("  SCTLR_EL1      %#010x" % self.sctlr_el1)
        lines.append("  cntfrq_el0     %d" % self.cntfrq_el0)
        lines.append("  GICD_TYPER     %#010x   (%d SPIs, %d CPUs)"
                     % (self.gicd_typer, self.gic_spis, self.gic_cpus))
        lines.append("  GICD_IIDR      %#010x" % self.gicd_iidr)
        lines.append("  UART_SR        %#010x   (%s%s)"
                     % (self.uart_sr,
                        "TX_READY " if self.uart_ready else "TX_READY clear ",
                        "TX_EMPTY" if self.uart_empty else "TX_EMPTY clear"))
        if self.console_dead:
            lines.append("  console_dead   1        the UARTDM never became ready: the "
                         "clock or the pads were dead and the bounded poll gave up")
        else:
            lines.append("  console_dead   0        the UARTDM accepted bytes")
        if self.dtb_magic == 0:
            lines.append("  dtb_magic      0        x0 was 0; there was no tree to read")
        elif self.dtb_ok:
            lines.append("  dtb_magic      %#010x -> %#010x   a valid FDT"
                         % (self.dtb_magic & 0xFFFFFFFF, self.dtb_magic_swapped))
        else:
            lines.append("  dtb_magic      %#010x -> %#010x   NOT an FDT magic"
                         % (self.dtb_magic & 0xFFFFFFFF, self.dtb_magic_swapped))
        # The caveat that matters more than any field above.  See vm/shim.S.
        lines.append("")
        lines.append("  note: this is the last record written, which is the last boot "
                     "that reached record_state().  pstore is plain RAM, so a warm reset "
                     "keeps it and a cold boot does not -- and a boot that died before "
                     "the shim ran leaves the PREVIOUS boot's record here.")
        return "\n".join(lines)


def _u32(blob, offset: int) -> int:
    return struct.unpack_from("<I", blob, offset)[0]


def _u64(blob, offset: int) -> int:
    return struct.unpack_from("<Q", blob, offset)[0]


def parse(blob, offset: int = 0) -> FlightLog:
    """Decode the record at ``offset``.

    ``blob`` may be bytes, a bytearray or a memoryview: anything ``struct`` can read.
    """
    if offset < 0:
        raise FlightLogError("a negative offset is not a record")
    if offset + SIZE > len(blob):
        raise FlightLogError("the record is %d bytes and only %d are available at "
                             "offset %#x" % (SIZE, len(blob) - offset, offset))
    magic = bytes(blob[offset:offset + len(MAGIC)])
    if magic != MAGIC:
        raise FlightLogError("no magic at offset %#x: found %r, expected %r"
                             % (offset, magic, MAGIC))
    return FlightLog(
        offset=offset,
        version=_u32(blob, offset + 0x08),
        seq=_u32(blob, offset + 0x10),
        x0=_u64(blob, offset + 0x18),
        x1=_u64(blob, offset + 0x20),
        current_el=_u64(blob, offset + 0x28),
        sctlr_el1=_u64(blob, offset + 0x30),
        cntfrq_el0=_u64(blob, offset + 0x38),
        gicd_typer=_u64(blob, offset + 0x40),
        gicd_iidr=_u64(blob, offset + 0x48),
        uart_sr=_u64(blob, offset + 0x50),
        console_dead=_u64(blob, offset + 0x58),
        dtb_magic=_u64(blob, offset + 0x60),
    )


def scan(blob) -> List[FlightLog]:
    """Find every record in ``blob``, wherever in it they sit.

    A dump of the whole pstore region is 4 MiB and the record is 128 bytes, so searching
    is the only sane way to find it: the record is at the start of the region as the shim
    writes it, but a dump taken with an offset, or a region that has been reused, will not
    be.  A record that decodes but whose version this tool does not know is still
    returned -- it is still a flight record, and saying so is better than hiding it.
    """
    found: List[FlightLog] = []
    data = bytes(blob)
    start = 0
    while True:
        at = data.find(MAGIC, start)
        if at < 0:
            break
        try:
            found.append(parse(data, at))
        except FlightLogError:
            # A magic that is not a record: some other writer's data that happens to
            # start with these eight bytes.  Skipping it is right; a truncated record
            # would otherwise be reported as a flight log.
            pass
        start = at + 1
    return found


def first(blob) -> Optional[FlightLog]:
    """The first record in ``blob``, or None if there is not one."""
    found = scan(blob)
    return found[0] if found else None
