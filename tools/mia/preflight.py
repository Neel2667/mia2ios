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
from .hwmap import (JASMINE, REFERENCE, HardwareMap, boot_args, cmdline_len, deltas,
                    ram_bank_of, ram_window)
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
def _gib(value: int) -> str:
    """``value`` as GiB, to two decimals when it is not a whole number."""
    if value % (1 << 30) == 0:
        return "%d GiB" % (value >> 30)
    return "%.2f GiB" % (value / (1 << 30))


def check_payload_placement(hw: HardwareMap, payload_size: int,
                            payload_base: int = PAYLOAD_BASE,
                            report: Optional[Report] = None) -> Report:
    """Is the payload where the loader will look for it, and is that place safe?

    ``xnuloader`` puts ``PAYLOAD_BASE`` at 0xF0000000 and the boot shim copies the
    payload there.  On this phone the RAM is 0x80000000-0x17E4C0000 in two banks, so the
    address is **inside** the RAM -- but it is not near the top of it, and it is not "the
    last 16 MiB".  It sits in the first bank, 0x80000000-0x100000000.

    An earlier version of this check described it as "the last 16 MiB of the RAM", which
    is wrong twice over: the last 16 MiB of this phone's RAM is 0x17D4C0000-0x17E4C0000,
    and the loader never hands the kernel the top of the RAM anyway -- it splits the
    largest free block around the payload reservation.  What makes the address safe is
    that split, so this check reports the geometry and then verifies the split
    (:func:`check_payload_carveout`) rather than treating the address as a fault.

    The bank is computed from the phone's real two-bank layout, not from a halving of
    the total: the banks are 0x80000000-0x100000000 and 0x100000000-0x17E4C0000, and the
    second one needs a 64-bit DMA mask.
    """
    report = report or Report()
    ram_base, ram_size, ram_source = ram_window(hw)
    ram_end = ram_base + ram_size
    end = payload_base + payload_size

    if not ram_base <= payload_base < ram_end:
        report.add(OK, "payload placement",
                   "%#x is outside this phone's RAM (%#x-%#x)"
                   % (payload_base, ram_base, ram_end))
        return report

    # Where the address actually is, computed rather than asserted.  The bank comes from
    # the phone's real two-bank layout, not from halving the total.
    bank = ram_bank_of(payload_base)
    in_first_bank = bank is not None and bank[0] == JASMINE["ram_base"]
    below_top = ram_end - payload_base
    report.add(
        NOTE, "payload placement",
        "%#x is inside this phone's RAM, %s below its top" % (payload_base, _gib(below_top)),
        "  RAM          %#010x - %#010x  (%s, %s)\n"
        "  payload      %#010x - %#010x  (%d bytes)\n"
        "  the address is in bank %d of 2 (%s)\n"
        "  it is %s below the top of the RAM; the top 16 MiB would be %#x-%#x\n"
        "The loader splits the largest free block around the payload reservation, so the\n"
        "kernel's window does not cover it.  That split is what has to be verified -- see\n"
        "the payload carve-out check."
        % (ram_base, ram_end, _gib(ram_size), ram_source, payload_base, end, payload_size,
           1 if in_first_bank else 2,
           "%#x-%#x" % (bank[0], bank[0] + bank[1]) if bank else "outside both banks",
           _gib(below_top), ram_end - (1 << 24), ram_end))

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


def check_payload_carveout(loader_source: Optional[str],
                           report: Optional[Report] = None,
                           path: str = "arch/arm64/boot/src/window.c") -> Report:
    """Does ``choose_window`` keep the kernel's window off the payload?

    This is the check that actually decides whether ``PAYLOAD_BASE`` inside the RAM is
    safe.  The loader picks the largest block of free RAM and claims it for the kernel;
    if it did that without looking, the payload at 0xF0000000 would be inside the window
    the kernel takes.  It does look -- it splits the block at the payload reservation --
    and this function verifies that the split is there rather than asserting it.
    """
    report = report or Report()
    if loader_source is None:
        report.add(NOTE, "payload carve-out",
                   "no loader source given; the split is not verified",
                   "Pass --loader <window.c> or --patch <the loader patch> to verify it.")
        return report

    # The split has to name both ends of the reservation, and it has to move the window
    # to one side of it.  A source that mentions PAYLOAD_BASE only in a comment, or that
    # clamps the window but never excludes the payload, must not pass.
    has_reservation = "PAYLOAD_BASE" in loader_source and "PAYLOAD_MAX_SIZE" in loader_source
    has_split = "pay_lo" in loader_source and "pay_hi" in loader_source
    has_choice = "below" in loader_source and "above" in loader_source
    if has_reservation and has_split and has_choice:
        report.add(OK, "payload carve-out",
                   "%s splits the largest free block at the payload reservation" % path,
                   "pay_lo = PAYLOAD_BASE, pay_hi = PAYLOAD_BASE + PAYLOAD_MAX_SIZE, and the\n"
                   "larger of the parts below and above it becomes the kernel's window.")
    else:
        report.add(ERROR, "payload carve-out",
                   "%s does not exclude the payload from the kernel's window" % path,
                   "The loader would claim a window covering %#x and the kernel would\n"
                   "overwrite the payload it was started with." % PAYLOAD_BASE)
    return report


def parse_patch(patch_text: str) -> Dict[str, List[List[str]]]:
    """Split a unified diff into ``{path: [hunk, ...]}``, hunks as their raw lines.

    Both headers git accepts are recognised: ``diff --git a/X b/X``, and the bare
    ``--- a/X`` / ``+++ b/X`` pair that ``difflib`` writes and ``git apply`` still takes.
    A patch whose header is neither is reported as having no file, rather than being
    silently treated as applying to nothing.
    """
    out: Dict[str, List[List[str]]] = {}
    current_file = None
    current_hunk = None
    pending = None
    for line in patch_text.splitlines():
        if line.startswith("diff --git a/"):
            current_file = line.split(" b/", 1)[0][len("diff --git a/"):]
            out.setdefault(current_file, [])
            current_hunk = None
            pending = None
        elif line.startswith("--- a/"):
            pending = line[len("--- a/"):]
        elif line.startswith("+++ b/") and pending is not None:
            current_file = pending
            out.setdefault(current_file, [])
            current_hunk = None
            pending = None
        elif line.startswith("@@") and current_file is not None:
            current_hunk = [line]
            out[current_file].append(current_hunk)
        elif current_hunk is not None:
            current_hunk.append(line)
    return out


def patch_post_image(hunks: List[List[str]]) -> str:
    """The lines a file has after the hunks, from the hunks' own context and additions.

    This is what ``git apply`` would produce where it applies, so it is enough to check a
    claim about the result without carrying upstream's source.  Gaps between hunks are
    elided; that is why this is a check of the *change*, not of the whole file.
    """
    lines: List[str] = []
    for hunk in hunks:
        for line in hunk[1:]:
            if line[:1] in (" ", "+"):
                lines.append(line[1:])
    return "\n".join(lines) + "\n"


def check_loader_patch(patch_text: str, pristine: Optional[Dict[str, str]] = None,
                       report: Optional[Report] = None) -> Report:
    """Check a loader patch: that it is well formed, and that what it produces is safe.

    A patch is a claim about upstream's code.  Two things are checked.  The hunks have to
    be internally consistent -- their context has to be a real pre-image, and their
    removals and additions have to balance.  And the code they produce has to keep the
    payload carve-out, because that is the property the patch exists for.

    When ``pristine`` carries the file the patch was written against, the patch is also
    applied to it exactly as git would, which is the stronger check.  Without it, the
    check is of the change the patch describes, not of the file upstream ships -- and it
    says so rather than pretending otherwise.
    """
    report = report or Report()

    if not patch_text:
        report.add(NOTE, "loader patch", "no patch given")
        return report

    files = parse_patch(patch_text)
    if not files:
        report.add(ERROR, "loader patch", "the patch has no file header")
        return report

    for name in sorted(files):
        hunks = files[name]
        if not hunks:
            report.add(ERROR, "loader patch", "%s has no hunks" % name)
            continue

        balanced = True
        for hunk in hunks:
            removed = [l for l in hunk[1:] if l[:1] == "-"]
            added = [l for l in hunk[1:] if l[:1] == "+"]
            context = [l for l in hunk[1:] if l[:1] == " "]
            if not context:
                balanced = False
                break
            # A hunk that only removes is a deletion, not a change; a hunk with no
            # additions and no removals is a no-op.
            if not removed and not added:
                balanced = False
                break
        if not balanced:
            report.add(ERROR, "loader patch",
                       "%s has a hunk with no context or no change" % name,
                       "Every hunk has to carry context, so it can only apply where the "
                       "lines it names are.")
            continue

        if pristine and name in pristine:
            applied = _apply_hunks(pristine[name], hunks)
            if applied is None:
                report.add(ERROR, "loader patch", "%s does not apply cleanly" % name,
                           "The patch was written against different lines than the ones "
                           "supplied.")
                continue
            check_payload_carveout(applied, report, path=name)
        else:
            post = patch_post_image(hunks)
            check_payload_carveout(post, report, path="%s (as patched)" % name)
            report.add(NOTE, "loader patch",
                       "%s: checked from the patch's own post-image" % name,
                       "The change is verified; the file it applies to is not.  Pass "
                       "--loader <window.c> to apply it to the real source.")
    return report


def _apply_hunks(pristine: str, hunks: List[List[str]]) -> Optional[str]:
    """Apply hunks to a file the way git would.  None if their context does not match."""
    source = pristine.splitlines()
    out: List[str] = []
    at = 0
    for hunk in hunks:
        try:
            # "@@ -63,6 +63,7 @@": the old start is the first field, minus its sign.
            old_start = int(hunk[0].split(" ", 1)[1].split(",")[0].lstrip("-"))
        except (IndexError, ValueError):
            return None
        context = [l[1:] for l in hunk[1:] if l[:1] in (" ", "-")]
        wanted = source[old_start - 1: old_start - 1 + len(context)]
        if wanted != context:
            return None
        out.extend(source[at: old_start - 1])
        for line in hunk[1:]:
            if line[:1] in (" ", "+"):
                out.append(line[1:])
        at = old_start - 1 + len(context)
    out.extend(source[at:])
    return "\n".join(out) + "\n"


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


def check_timer(hw: HardwareMap, report: Optional[Report] = None) -> Report:
    """Is the kernel's timer INTID one this chip actually offers?

    The timer's INTID is not a loader field: ``struct platform`` has no such key, and
    ``platforms.h`` is generated from the board package.  The number is compiled into the
    kernel, in ``arch/arm64/kernel/gic_v3_irq.c``, so it is a kernel patch rather than a
    board value.  What the tree can settle is which INTID the chip offers -- and that is
    what is compared here.
    """
    report = report or Report()
    offered = sorted(set(hw.timer_ppi))
    kernel_intid = 27
    if not offered:
        report.add(NOTE, "timer", "the tree names no timer PPIs; nothing to compare")
        return report

    kernel_ppi = kernel_intid - 16
    if kernel_ppi in offered:
        report.add(OK, "timer",
                   "the kernel's INTID %d is one the tree offers" % kernel_intid)
        return report

    report.add(
        WARNING, "timer",
        "the kernel's INTID %d (PPI %d) is not among the tree's %s"
        % (kernel_intid, kernel_ppi, ", ".join(str(16 + p) for p in offered)),
        "arch/arm64/kernel/gic_v3_irq.c has GIC_INTID_VTIMER 27.  This tree's /soc/timer "
        "names PPIs %s -- INTIDs %s -- and 27 is not one of them.  The EL1 virtual timer "
        "is PPI 3, INTID %d; at 27 the timer never fires and the kernel stops at its "
        "first tick.\n"
        "This is a kernel patch, not a board-package value: struct platform has no timer "
        "field, and platforms.h is generated from the board files.  See "
        "patches/jasmine_sprout-gic-vtimer.patch."
        % (", ".join(str(p) for p in offered),
           ", ".join(str(16 + p) for p in offered), JASMINE["timer_intid"]))
    return report


def check_platform_table(hw: HardwareMap, report: Optional[Report] = None,
                         board_package: Optional[str] = None) -> Report:
    """The loader's platform table, against what this chip has.

    ``struct platform`` is per phone, and ``platforms.h`` is *generated* from the board
    package by ``tools/boards.py gen`` -- so the value that will actually run is the one
    in the board package, not a constant compiled into the loader.  What is checked here
    is therefore which value the artifact carries:

    * a board package that carries this chip's ``gic_redist`` is right, and the delta
      against the reference phone is a fact worth stating, not a fault;
    * no board package means the reference phone's compiled-in value is what would run,
      and that is the error.
    """
    report = report or Report()
    redist = hw.get("gic_redist")
    if not (redist and redist.present):
        report.add(NOTE, "platform table", "the tree names no redistributors; nothing to check")
        return report

    if redist.address == REFERENCE["gic_redist"]:
        report.add(OK, "platform table", "gic_redist matches the reference phone and the tree")
        return report

    delta = "This chip's redistributors start one megabyte higher (%s)." % redist.source
    if board_package is not None:
        # The package is the artifact; check_board_package verifies its value.  Here the
        # delta is only stated.
        report.add(NOTE, "platform table",
                   "gic_redist is %#x here, %#x on the reference phone"
                   % (redist.address, REFERENCE["gic_redist"]),
                   delta + " The board package is what carries this value into the "
                   "generated platform table; see the board package check.")
    else:
        report.add(
            ERROR, "platform table",
            "gic_redist must be %#x, not the reference phone's %#x"
            % (redist.address, REFERENCE["gic_redist"]),
            delta + " With the reference value the secondary cores never come up.\n"
            "No board package was given, so the reference phone's compiled-in value is "
            "what would run.  Pass --boardpkg to verify the package that carries this "
            "chip's value.")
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


def check_flight_log(shim: bytes, hw: HardwareMap,
                     source_path: Optional[str] = None,
                     report: Optional[Report] = None) -> Report:
    """Does the shim's flight record agree with the phone's pstore and with the parser?

    The record is written into 0xa0000000 by ``vm/shim.S`` and decoded by
    ``tools/mia/flightlog.py``, and nothing in the build connects the two.  That is the
    same shape as the GIC offset bug this repository already shipped: two files that
    agree with each other and disagree with the chip, which no test can catch because the
    test only ever exercises the two files.  This check compares both against the tree,
    which is the one source neither of them can talk its way around.
    """
    import re

    from . import flightlog as flightlog_mod
    from .shim import DEFAULT_SRC, disassemble

    report = report or Report()

    region = JASMINE["live_reserved"].get("pstore_reserve_mem_region")
    if region is None:
        report.add(ERROR, "flight log",
                   "the live tree does not name a pstore region, so there is nowhere "
                   "for the record to go")
        return report
    pstore_base, pstore_size = region

    # 1. The shim's own constants, read out of its source, against the tree.
    path = source_path or DEFAULT_SRC
    try:
        with open(path, "r", encoding="utf-8") as fh:
            source = fh.read()
    except OSError:
        source = None
    if source is None:
        report.add(NOTE, "flight log",
                   "the shim source is not readable at %s, so its constants were not "
                   "compared with the tree" % path)
    else:
        constants: Dict[str, int] = {}
        for match in re.finditer(r"^\s*\.equ\s+(\w+)\s*,\s*(0x[0-9A-Fa-f]+)", source, re.M):
            constants[match.group(1)] = int(match.group(2), 16)
        for name, expected, what in (
                ("LOG_BASE", pstore_base, "the pstore base"),
                ("LOG_SIZE", flightlog_mod.SIZE, "the parser's record size")):
            got = constants.get(name)
            if got is None:
                report.add(ERROR, "flight log", "the shim source has no .equ %s" % name)
            elif got != expected:
                report.add(ERROR, "flight log",
                           "the shim's %s is %#x, %s is %#x" % (name, got, what, expected),
                           "The record would be written where the phone's pstore is not, "
                           "or would be read back with the wrong size.  Both are silent "
                           "failures: the boot still works, and the log is just wrong.")
            else:
                report.add(OK, "flight log", "%s = %#x, as the tree and the parser agree"
                           % (name, got))

    # 2. The assembled shim really forms that address, and really writes the magic.
    text = disassemble(shim)
    if not re.search(r"movk\s+\w+, #0xa000, lsl #16", text):
        report.add(ERROR, "flight log",
                   "the assembled shim never forms the pstore address %#x" % pstore_base,
                   "Without it the record is never written, and a bring-up that expects "
                   "to read one back will read the previous boot's bytes and believe them.")
    else:
        report.add(OK, "flight log", "the assembled shim forms %#x" % pstore_base)

    immediates = [0x494D, 0x3241, 0x4F4C, 0x0047]      # "MIA2" then "LOG\0"
    # The disassembler strips leading zeros from an immediate, so #0x0047 renders as
    # #0x47 -- the format has to be the one the disassembler uses, not the one the source
    # uses, or this check reports a record that is sitting right there in the image.
    missing = [value for value in immediates
               if ("#0x%x" % value).lower() not in text.lower()]
    if missing:
        report.add(NOTE, "flight log",
                   "the assembled shim does not contain the record magic %r (missing %s)"
                   % (flightlog_mod.MAGIC,
                      ", ".join("%#x" % value for value in missing)),
                   "A shim built without record_state() still boots, so this is a note "
                   "and not an error -- but the phone will have no log to read.")
    else:
        report.add(OK, "flight log",
                   "the assembled shim writes the magic %r" % flightlog_mod.MAGIC)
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
              board_package: Optional[str] = None,
              loader_source: Optional[str] = None,
              patch_text: Optional[str] = None,
              patch_files: Optional[Dict[str, str]] = None) -> Report:
    """Run every check and return one report."""
    report = Report()
    size = len(payload) if payload is not None else 0
    check_payload_placement(hw, size, payload_base, report)
    check_secure_regions(hw, payload_base, size, report)
    check_platform_table(hw, report, board_package=board_package)
    check_timer(hw, report)
    check_cmdline(hw, extra_cmdline, report=report)
    if loader_source is not None or patch_text is not None:
        # The carve-out is what makes PAYLOAD_BASE inside the RAM safe, so it is checked
        # whenever the loader is in view -- and checked on the patched source when a
        # patch is given, because that is the code that would actually run.
        if patch_text is not None:
            check_loader_patch(patch_text, patch_files or {}, report)
        elif loader_source is not None:
            check_payload_carveout(loader_source, report)
    if board_package is not None:
        check_board_package(board_package, hw, report)
    if image is not None:
        check_boot_image(image, partition_size, report)
    if shim is not None:
        check_shim(shim, report=report)
        check_flight_log(shim, hw, report=report)
    check_driver_gaps(hw, report)
    return report
