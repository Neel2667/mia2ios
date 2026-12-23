"""Preflight: everything that can be checked before a boot image goes near the phone.

A port fails in one of two ways.  The slow way is a driver that does not work, which
costs an afternoon.  The fast way is an image that is *well formed and wrong*: a payload
placed inside the window the kernel is about to claim, a platform table that names the
reference phone's interrupt controller, a boot image bigger than the partition it is
supposed to fit.  The fast way costs a device.

These checks are the ones that turn the fast way into a message on a screen instead.
Each one says what it checked, what it found, and -- where the answer is "this phone is
not the reference phone" -- where the difference comes from.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Dict, List, Optional

from .bootimg import BootImage, kernel_is_arm64, shim_target
from .hwmap import (JASMINE, REFERENCE, HardwareMap, boot_args, cmdline_len, deltas)
from .payload import PAYLOAD_BASE, PAYLOAD_MAX, Payload

ERROR, WARNING, NOTE, OK = "error", "warning", "note", "ok"
SEVERITY_ORDER = {ERROR: 0, WARNING: 1, NOTE: 2, OK: 3}


@dataclass
class Finding:
    severity: str
    area: str
    message: str
    detail: str = ""

    def render(self) -> str:
        mark = {ERROR: "FAIL", WARNING: "warn", NOTE: "note", OK: " ok "}[self.severity]
        line = "[%s] %-22s %s" % (mark, self.area, self.message)
        if self.detail:
            line += "\n" + "\n".join(" " * 8 + d for d in self.detail.splitlines())
        return line


@dataclass
class Report:
    findings: List[Finding] = field(default_factory=list)

    def add(self, severity: str, area: str, message: str, detail: str = "") -> None:
        self.findings.append(Finding(severity, area, message, detail))

    @property
    def errors(self) -> List[Finding]:
        return [f for f in self.findings if f.severity == ERROR]

    @property
    def warnings(self) -> List[Finding]:
        return [f for f in self.findings if f.severity == WARNING]

    @property
    def ok(self) -> bool:
        return not self.errors

    def render(self) -> str:
        ordered = sorted(self.findings, key=lambda f: SEVERITY_ORDER[f.severity])
        lines = [f.render() for f in ordered]
        lines.append("")
        lines.append("%d checks: %d error(s), %d warning(s), %d note(s), %d ok"
                     % (len(self.findings), len(self.errors), len(self.warnings),
                        len([f for f in self.findings if f.severity == NOTE]),
                        len([f for f in self.findings if f.severity == OK])))
        return "\n".join(lines)


# --------------------------------------------------------------------------
def check_payload_placement(hw: HardwareMap, payload_size: int,
                            payload_base: int = PAYLOAD_BASE,
                            report: Optional[Report] = None) -> Report:
    """Is the payload where the loader will look for it, and is that place safe?

    This is the check that matters most on this phone, and it is the one the port notes
    flag as unsolved.  ``xnuloader/loader.c`` puts ``PAYLOAD_BASE`` at 0xF0000000 and
    the boot shim copies the payload there.  On the reference phone (12 GiB of RAM at
    0x80000000) that address is far above the RAM, so the kernel never sees it.  On this
    phone the RAM is 4 GiB, so 0xF0000000 is **the last 16 MiB of the RAM** -- inside the
    very window the loader is about to claim for the kernel.
    """
    report = report or Report()
    ram_base = JASMINE["ram_base"]
    ram_end = ram_base + JASMINE["ram_size"]
    end = payload_base + payload_size

    if not ram_base <= payload_base < ram_end:
        report.add(OK, "payload placement",
                   "%#x is outside this phone's RAM (%#x-%#x)"
                   % (payload_base, ram_base, ram_end))
        return report

    report.add(
        ERROR, "payload placement",
        "PAYLOAD_BASE %#x is inside this phone's RAM" % payload_base,
        "The loader takes the largest free block of RAM and claims it for the kernel, so a "
        "payload living at %#x is inside the window the kernel is about to take. On the "
        "reference phone (%s, %d GiB) %#x is far above the RAM and the two never meet; "
        "here they do.\n"
        "  RAM                %#010x - %#010x  (%d GiB)\n"
        "  payload            %#010x - %#010x  (%d bytes)\n"
        "  the kernel's window would cover the payload\n"
        "Fix one of: move PAYLOAD_BASE below the RAM the kernel claims, or make the "
        "loader's window exclude the top of the RAM (xnuloader/loader.c, the block that "
        "picks the largest free region)."
        % (payload_base, REFERENCE["soc"], REFERENCE["ram_size"] >> 30, payload_base,
           ram_base, ram_end, JASMINE["ram_size"] >> 30, payload_base, end, payload_size))

    if end > ram_end:
        report.add(ERROR, "payload placement",
                   "the payload runs past the top of the RAM",
                   "%#x + %d = %#x, but the RAM ends at %#x" % (payload_base, payload_size, end, ram_end))
    if payload_size > PAYLOAD_MAX:
        report.add(ERROR, "payload size",
                   "the payload is larger than the UEFI's reservation",
                   "%d bytes against PAYLOAD_MAX %#x" % (payload_size, PAYLOAD_MAX))
    else:
        report.add(OK, "payload size",
                   "%d bytes, within the %#x the UEFI reserves" % (payload_size, PAYLOAD_MAX))
    return report


def check_secure_regions(hw: HardwareMap, payload_base: int = PAYLOAD_BASE,
                         payload_size: int = 0, report: Optional[Report] = None) -> Report:
    """Does anything the port places land on the secure firmware's memory?

    The firmware owns a contiguous block on this chip -- the WLAN's MSA memory, the
    modem's firmware, the aDSP's, the modem's MBA and the cDSP's.  A kernel that writes
    there does not get a clean error; it corrupts the modem.
    """
    from .hwmap import secure_regions
    report = report or Report()
    regions = secure_regions(hw)
    if not regions:
        report.add(NOTE, "secure memory",
                   "the tree states no secure-firmware regions; nothing to check")
        return report
    start = min(a for _, a, _ in regions)
    end = max(a + s for _, a, s in regions)
    report.add(NOTE, "secure memory",
               "the firmware owns %#x-%#x (%d regions)" % (start, end, len(regions)),
               "\n".join("  %-22s %#010x %#010x" % r for r in regions))

    if payload_size and payload_base < end and payload_base + payload_size > start:
        report.add(ERROR, "secure memory",
                   "the payload overlaps the secure firmware's memory",
                   "payload %#x-%#x against the firmware's %#x-%#x"
                   % (payload_base, payload_base + payload_size, start, end))
    else:
        report.add(OK, "secure memory", "the payload does not touch the firmware's block")
    return report


def check_platform_table(hw: HardwareMap, report: Optional[Report] = None) -> Report:
    """The loader's platform table, against what this chip has.

    ``xnuloader/loader.c`` holds one ``struct platform`` per phone.  The reference
    phone's is compiled in, and on this chip two of its fields are simply wrong.
    """
    report = report or Report()
    redist = hw.get("gic_redist")
    if redist and redist.present and redist.address != REFERENCE["gic_redist"]:
        report.add(
            ERROR, "platform table",
            "gic_redist must be %#x, not the reference phone's %#x"
            % (redist.address, REFERENCE["gic_redist"]),
            "This chip's redistributors start one megabyte higher "
            "(%s). With the reference value the secondary cores never come up."
            % redist.source)
    else:
        report.add(OK, "platform table", "gic_redist matches the tree")

    if JASMINE["timer_intid"] != 27:
        report.add(
            WARNING, "platform table",
            "the EL1 virtual timer is INTID %d here, not the architectural 27"
            % JASMINE["timer_intid"],
            "Qualcomm numbers the architected timers differently: PPI 3 is INTID %d. "
            "At 27 the timer never fires and the kernel stops at its first tick. "
            "xnu's gic_v3_irq.c has 27 compiled in." % JASMINE["timer_intid"])
    return report


def check_boot_image(image: BootImage, partition_size: Optional[int] = None,
                     report: Optional[Report] = None) -> Report:
    """Is the boot image well formed, and does it fit where it has to?"""
    report = report or Report()
    size = len(image.to_bytes())
    report.add(OK, "boot image",
               "header version %d, %d bytes" % (image.header_version, size),
               "kernel %d, ramdisk %d, dtb %d"
               % (len(image.kernel), len(image.ramdisk), len(image.dtb)))
    if image.header_version < 2 and image.dtb:
        report.add(ERROR, "boot image",
                   "a header version %d image cannot carry a DTB" % image.header_version,
                   "Use version 2 (or 3/4); a version 0 or 1 image silently drops it.")
    if not kernel_is_arm64(image.kernel):
        report.add(NOTE, "boot image",
                   "the kernel is not an arm64 Linux image (no 'ARMd' at offset 56)",
                   "Expected for a UEFI or EFI-application payload, which is what this "
                   "project boots; a real Linux kernel would carry it.")
    if partition_size is not None:
        if size > partition_size:
            report.add(ERROR, "boot image",
                       "the image is larger than the partition",
                       "%d bytes against %d" % (size, partition_size))
        else:
            report.add(OK, "boot image",
                       "%d bytes fits the %d-byte partition" % (size, partition_size))
    return report


def check_cmdline(hw: HardwareMap, extra: Optional[List[str]] = None,
                  limit: int = 512, report: Optional[Report] = None) -> Report:
    """The command line: is it complete, and does it fit the field it goes in?"""
    report = report or Report()
    text = boot_args(hw, extra)
    length = len(text) + 1
    if length > limit:
        report.add(ERROR, "command line",
                   "%d bytes does not fit the %d-byte field" % (length, limit))
    else:
        report.add(OK, "command line", "%d of %d bytes" % (length, limit))
    for name, value in hw.soc_args:
        report.add(NOTE, "command line", "%s=%#x" % (name, value))
    for name, why in hw.absent:
        report.add(NOTE, "command line", "%s omitted: %s" % (name, why))
    return report


def check_shim(shim: bytes, fd_base: Optional[int] = None, fd_size: Optional[int] = None,
               report: Optional[Report] = None) -> Report:
    """The shim: is it the right shape, and does it agree with the UEFI's memory map?"""
    report = report or Report()
    if not kernel_is_arm64(shim):
        report.add(NOTE, "shim",
                   "%d bytes, not an arm64 Linux image header" % len(shim),
                   "The VM's shim is a flat binary loaded at a fixed address. A shim that "
                   "goes into a boot image for the phone has to carry the arm64 header, "
                   "whose text_offset and image_size say where the UEFI image goes.")
        return report
    target = shim_target(shim)
    if target is None:
        return report
    at, size = target
    if fd_base is not None and (at, size) != (fd_base, fd_size):
        report.add(ERROR, "shim",
                   "the shim puts the UEFI at %#x/%#x, the board says %#x/%#x"
                   % (at, size, fd_base, fd_size),
                   "A shim built for another memory map would copy the image somewhere "
                   "the phone's UEFI does not run.")
    else:
        report.add(OK, "shim", "UEFI target %#x, %#x bytes" % (at, size))
    return report


def check_board_package(text: str, hw: HardwareMap,
                        report: Optional[Report] = None) -> Report:
    """Verify a generated board package against the tree it claims to describe.

    Generating the package is only half the job; the half that matters is proving the
    generated file does not carry the reference phone's values.  This parses the
    ``platform { }`` section back out and compares it with the tree, and scans the whole
    file for the reference phone's addresses.
    """
    import re
    report = report or Report()

    block = re.search(r"\bplatform\s*\{(.*?)\};", text, re.S)
    if not block:
        report.add(ERROR, "board package", "no platform { } section in the package")
        return report
    # Keys are looked up across the whole file, not just platform { }: tlmm is in
    # pins { }, smem in ipc { }, and a check that only read one section would report a
    # correct value as missing.  Comments are stripped first, or a value inside a
    # commented-out section would be read as if the package set it.
    live = re.sub(r"//[^\n]*", "", text)
    values: Dict[str, object] = {}
    for match in re.finditer(
            r"([a-z0-9-]+)\s*=\s*(?:<([^>]*)>|\"([^\"]*)\")", live):
        key, cells, text_value = match.group(1), match.group(2), match.group(3)
        if key in values:
            continue
        if cells is not None:
            # A cell list: take the first cell, which is how these keys are used.
            try:
                values[key] = int(cells.split()[0].strip(), 0)
            except ValueError:
                values[key] = cells.strip()
        else:
            values[key] = text_value

    def same(name: str, tree_value: Optional[int]) -> None:
        got = values.get(name)
        if tree_value is None:
            return
        if got == tree_value:
            report.add(OK, "board package", "%s = %#x, as the tree says" % (name, tree_value))
        else:
            report.add(ERROR, "board package",
                       "%s is %s, the tree says %#x" % (name, got, tree_value))

    same("gic-dist", hw.address("gic"))
    same("gic-redist", hw.address("gic_redist"))
    same("uart", hw.address("uart"))
    same("tlmm", hw.address("tlmm"))
    if "cores" in values and len(hw.cpus):
        same("cores", len(hw.cpus))

    # The reference phone's values must not appear anywhere in the file.
    for label, value in (("gic_redist", REFERENCE["gic_redist"]),
                         ("spmi_core", REFERENCE["spmi_core"]),
                         ("smem", REFERENCE["smem"])):
        if re.search(r"<%s>" % re.escape("%#x" % value), live):
            report.add(ERROR, "board package",
                       "the package still carries the reference phone's %s (%#x)"
                       % (label, value),
                       "A value copied from the reference phone is the failure mode "
                       "this package exists to prevent.")
    return report


def check_driver_gaps(hw: HardwareMap, report: Optional[Report] = None) -> Report:
    """What still has no driver, so nobody mistakes a boot for a working phone."""
    report = report or Report()
    for delta in deltas(hw):
        if delta.verdict in ("driver", "block"):
            report.add(WARNING, "driver gap", "%s: %s" % (delta.area, delta.this_phone),
                       delta.note)
    return report


# --------------------------------------------------------------------------
def preflight(hw: HardwareMap, payload: Optional[bytes] = None,
              image: Optional[BootImage] = None, shim: Optional[bytes] = None,
              partition_size: Optional[int] = None,
              payload_base: int = PAYLOAD_BASE,
              extra_cmdline: Optional[List[str]] = None,
              board_package: Optional[str] = None) -> Report:
    """Run every check and return one report."""
    report = Report()
    size = len(payload) if payload is not None else 0
    check_payload_placement(hw, size, payload_base, report)
    check_secure_regions(hw, payload_base, size, report)
    check_platform_table(hw, report)
    check_cmdline(hw, extra_cmdline, report=report)
    if board_package is not None:
        check_board_package(board_package, hw, report)
    if image is not None:
        check_boot_image(image, partition_size, report)
    if shim is not None:
        check_shim(shim, report=report)
    check_driver_gaps(hw, report)
    return report
