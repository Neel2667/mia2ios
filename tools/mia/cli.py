"""mia -- the Xiaomi Mi A2 (jasmine_sprout) XNU bring-up toolchain.

One command, one job, and every number it prints is read out of a tree or a blob rather
than written down here.  ``mia doctor`` says what the host needs; ``mia report`` says
what the phone is; ``mia vm`` boots the shim; ``mia preflight`` says whether an image is
safe to hand to ``fastboot``.
"""

from __future__ import annotations

import argparse
import gzip
import os
import sys
from typing import List, Optional

from . import bootimg as bootimg_mod
from .bootimg import BOOT_MAGIC_SIZE
from . import fdt as fdt_mod
from . import flightlog as flightlog_mod
from . import gpt as gpt_mod
from . import img4 as img4_mod
from . import macho as macho_mod
from . import payload as payload_mod
from . import preflight as preflight_mod
from . import shim as shim_mod
from .hwmap import (JASMINE, REFERENCE, boot_args, build_map, deltas,
                     ram_bank_of, ram_total, secure_regions)

REPO = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
DEFAULT_DTB = os.path.join(REPO, "tests", "fixtures", "jasmine_sprout-vendor.dtb")


# --------------------------------------------------------------------------
def _load_hw(path: str):
    fdt = fdt_mod.Fdt.from_file(path)
    return fdt, build_map(fdt)


def _read(path: str) -> bytes:
    with open(path, "rb") as fh:
        return fh.read()


def _write(path: str, data: bytes) -> None:
    os.makedirs(os.path.dirname(os.path.abspath(path)) or ".", exist_ok=True)
    with open(path, "wb") as fh:
        fh.write(data)


# --------------------------------------------------------------------------
def cmd_device(args) -> int:
    print("device      %s (%s)" % (JASMINE["title"], JASMINE["name"]))
    print("soc         %s" % JASMINE["soc"])
    print("ram         %#x, %s, two banks, ending %#x"
          % (JASMINE["ram_base"], ram_total(), JASMINE["ram_end"]))
    print("storage     %s" % JASMINE["storage"])
    print("gpu         %s" % JASMINE["gpu"])
    print("touch       %s" % JASMINE["touch"])
    print("wifi        %s" % JASMINE["wifi"])
    print("pmic        %s" % JASMINE["pmic"])
    print("ipc         %s" % JASMINE["ipc"])
    print("panel       %s (%s, %s)" % (JASMINE["panel"], JASMINE["panel_mode"],
                                        JASMINE["panel_interface"]))
    print("cores       %d, boot cpu %d, core shift %d, small cores %#x"
          % (JASMINE["cores"], JASMINE["boot_cpu"], JASMINE["core_shift"],
             JASMINE["small_cores"]))
    print("timer intid %d (Qualcomm's numbering; not the architectural 27)"
          % JASMINE["timer_intid"])
    print()
    print("ram base    %s" % JASMINE["ram_base_source"])
    print()
    print("what the phone actually boots with (its live /proc/cmdline):")
    for key, value in JASMINE["cmdline"].items():
        print("  %-26s %s" % (key, value))
    print()
    print("the reference phone the common kernel's drivers were written for:")
    print("            %s (%s), %d GiB of RAM" % (REFERENCE["name"], REFERENCE["soc"],
                                                  REFERENCE["ram_size"] >> 30))
    return 0


def cmd_hwmap(args) -> int:
    fdt, hw = _load_hw(args.dtb)
    print("device tree %s" % args.dtb)
    print("  nodes      %d" % sum(1 for _ in fdt))
    print("  cpus       %s" % ", ".join("%#x" % c for c in hw.cpus))
    print("  msm-id     %s" % ("%#x (%d)" % (hw.msm_id, hw.msm_id) if hw.msm_id else "absent"))
    if hw.panel:
        print("  panel      interface %r, %d candidate node(s) in the tree"
              % (hw.panel.get("interface"), len(hw.panel.get("candidates", []))))
    print()
    for block in hw.blocks.values():
        print("  " + block.as_line())
    print()
    regions = secure_regions(hw)
    if regions:
        print("  secure firmware's memory (%d regions, not the kernel's):" % len(regions))
        for name, address, size in regions:
            print("    %-22s %#010x %#010x" % (name, address, size))
    if hw.warnings:
        print()
        for warning in hw.warnings:
            print("  warning: %s" % warning)
    return 0


def cmd_soc_args(args) -> int:
    _, hw = _load_hw(args.dtb)
    for name, value in hw.soc_args:
        print("%s=%#x" % (name, value))
    if args.verbose:
        print("# not on this chip:", file=sys.stderr)
        for name, why in hw.absent:
            print("#   %s: %s" % (name, why), file=sys.stderr)
    return 0


def cmd_cmdline(args) -> int:
    _, hw = _load_hw(args.dtb)
    extra = args.extra or None
    text = boot_args(hw, extra)
    print(text)
    print("# %d of 512 bytes" % (len(text) + 1), file=sys.stderr)
    return 0


def cmd_dtb(args) -> int:
    fdt = fdt_mod.Fdt.from_file(args.dtb)
    if args.dump:
        print(fdt.root.dts())
    if args.node:
        node = fdt.find(args.node)
        if node is None:
            print("no such node: %s" % args.node, file=sys.stderr)
            return 1
        print(node.dts())
    if args.out:
        _write(args.out, fdt.to_bytes())
        print("%s: %d bytes" % (args.out, len(fdt.to_bytes())))
    return 0


def cmd_payload(args) -> int:
    payload = payload_mod.Payload()
    for item in args.entry:
        if "=" not in item:
            print("entry must be name=path: %r" % item, file=sys.stderr)
            return 2
        name, path = item.split("=", 1)
        payload.add(name, _read(path))
    if args.cmdline is not None:
        payload.add("cmdline", args.cmdline.encode() + b"\0")
    data = payload.to_bytes()
    if args.out:
        _write(args.out, data)
        print("%s: %d bytes" % (args.out, len(data)))
    else:
        sys.stdout.buffer.write(data)
    print(payload.report(), file=sys.stderr)
    return 0


def cmd_bootimg(args) -> int:
    image = bootimg_mod.BootImage(header_version=args.header_version,
                                  cmdline=args.cmdline or "",
                                  name=args.name or "")
    if args.page_size:
        image.page_size = args.page_size
    if args.os_version is not None:
        image.os_version = args.os_version
    if args.base is not None:
        # Everything is relative to base, as AOSP's mkbootimg has it: kernel_addr,
        # ramdisk_addr, second_addr, tags_addr, dtb_addr and recovery_dtbo_addr are all
        # base plus a fixed offset.  Moving base moves all of them together.
        for attr, offset in (("kernel_addr", bootimg_mod.KERNEL_OFFSET),
                             ("ramdisk_addr", bootimg_mod.RAMDISK_OFFSET),
                             ("second_addr", bootimg_mod.SECOND_OFFSET),
                             ("tags_addr", bootimg_mod.TAGS_OFFSET),
                             ("dtb_addr", bootimg_mod.DTB_OFFSET),
                             ("recovery_dtbo_addr", bootimg_mod.RECOVERY_DTBO_OFFSET)):
            setattr(image, attr, args.base + offset)
    kernel = _read(args.kernel) if args.kernel else b""
    if args.gzip_kernel:
        # mtime=0 so the image is reproducible: gzip's default timestamp would change
        # every byte after the header on every build.
        kernel = gzip.compress(kernel, mtime=0)
    if args.append_dtb:
        # header_version 0 has no dtb_size/dtb_addr fields, so the tree travels inside
        # the kernel image -- the classic Image.gz-dtb layout.
        if not args.dtb:
            raise ValueError("--append-dtb needs --dtb")
        kernel = kernel + _read(args.dtb)
        image.dtb = b""
    else:
        image.dtb = _read(args.dtb) if args.dtb else b""
    image.kernel = kernel
    # A bootloader may refuse an image with no ramdisk at all, and nothing in this chain
    # reads it, so an absent one becomes the same placeholder the reference packer uses.
    image.ramdisk = _read(args.ramdisk) if args.ramdisk else b"dummy"
    image.second = _read(args.second) if args.second else b""
    image.recovery_dtbo = _read(args.recovery_dtbo) if args.recovery_dtbo else b""
    data = image.to_bytes()
    _write(args.out, data)
    print("%s: %d bytes" % (args.out, len(data)))
    print(image.describe())
    return 0


def cmd_inspect(args) -> int:
    data = _read(args.file)
    print("%s: %d bytes" % (args.file, len(data)))
    print("  sha256 %s" % __import__("hashlib").sha256(data).hexdigest())
    if data[:BOOT_MAGIC_SIZE] == bootimg_mod.MAGIC:
        print("  kind   Android boot image")
        try:
            print(bootimg_mod.BootImage.parse(data).describe())
        except ValueError as exc:
            print("  could not parse: %s" % exc)
        return 0
    if data[:4] == b"XNUP":
        print("  kind   XNUP payload")
        print(payload_mod.Payload.parse(data).report())
        return 0
    if len(data) >= 4 and data[:4] == bytes.fromhex("d00dfeed"):
        print("  kind   flattened device tree")
        fdt = fdt_mod.Fdt.parse(data)
        hw = build_map(fdt)
        print("  nodes  %d, cpus %s, msm-id %s"
              % (sum(1 for _ in fdt), [hex(c) for c in hw.cpus], hw.msm_id))
        return 0
    if img4_mod.is_img3(data) or img4_mod.is_img4(data):
        print("  kind   Apple boot image")
        print(img4_mod.describe(data))
        return 0
    if data[:4] in (b"\xcf\xfa\xed\xfe", b"\xfe\xed\xfa\xcf"):
        print("  kind   Mach-O")
        try:
            print(macho_mod.MachO.parse(data).describe())
        except ValueError as exc:
            print("  could not parse: %s" % exc)
        return 0
    if len(data) >= 1024 and data[510:512] == b"\x55\xaa" and data[512:520] == b"EFI PART":
        print("  kind   GPT partition table")
        gpt = gpt_mod.Gpt.parse(data)
        print(gpt.describe(minimum_size=args.minimum_size))
        return 0
    if len(data) >= 64 and data[56:60] == b"ARMd":
        print("  kind   arm64 Linux image")
        at, size = bootimg_mod.shim_target(data)
        print("  text_offset %#x, image_size %#x" % (at, size))
        return 0
    print("  kind   unrecognised (first bytes %s)" % data[:16].hex())
    return 1


def cmd_shim(args) -> int:
    try:
        blob = shim_mod.build(args.src)
    except (OSError, shim_mod.AssembleError) as exc:
        print("mia: %s" % exc, file=sys.stderr)
        return 1
    if args.out:
        _write(args.out, blob)
        print("%s: %d bytes" % (args.out, len(blob)))
    if args.disasm:
        print(shim_mod.disassemble(blob, base=args.base))
    if not args.out and not args.disasm:
        print("%d bytes" % len(blob))
    return 0


def cmd_vm(args) -> int:
    from .vm.machine import Machine
    try:
        shim = _read(args.shim) if args.shim else shim_mod.build(args.shim_src)
    except (OSError, shim_mod.AssembleError) as exc:
        print("mia: %s" % exc, file=sys.stderr)
        return 1
    dtb = _read(args.dtb)
    payload = _read(args.payload) if args.payload else payload_mod.build(
        kernel=b"K" * 4096, ramdisk=b"R" * 512,
        cmdline=boot_args(build_map(fdt_mod.Fdt.parse(dtb)))).to_bytes()
    hw = build_map(fdt_mod.Fdt.parse(dtb))

    machine = Machine(hw=hw, trace=args.trace)
    machine.load(shim, dtb, payload)
    if args.memory_map:
        print(machine.memory_map())
        print()
    entry = machine.entry(shim)
    result = machine.run(entry=entry)
    print(result.console, end="")
    print()
    if result.faults:
        for fault in result.faults:
            print("FAULT: %s" % fault)
    if result.notes:
        for note in result.notes:
            print("note: %s" % note)
    print()
    print("vm: %s (%d bytes of shim, %d bytes of payload)"
          % ("shim reached its handoff" if result.ok else "shim did NOT reach its handoff",
             len(shim), len(payload)))
    if args.flightlog:
        # What the shim would have left in the phone's pstore.  Seeing it here is the
        # point of the whole feature: this is the record that survives a warm reboot.
        print()
        log = flightlog_mod.first(machine.pstore.record(flightlog_mod.SIZE))
        if log is None:
            print("flightlog: the shim did not write a record")
        else:
            print(log.describe())
    if not result.ok:
        return 1
    return 0


def cmd_flightlog(args) -> int:
    """Decode the flight record the shim left in the phone's pstore.

    The bytes come from the phone, not from here -- getting them off the device is a
    separate step (a dump of the pstore region), and this command is honest about that by
    only ever decoding what it is given.  What it is given can be the whole 4 MiB region
    or just the 128-byte record: the search is for the magic, not for a position.
    """
    try:
        blob = _read(args.file)
    except OSError as exc:
        print("mia: %s" % exc, file=sys.stderr)
        return 1
    logs = flightlog_mod.scan(blob)
    if not logs:
        print("no flight record in %s: the magic %r is not there"
              % (args.file, flightlog_mod.MAGIC), file=sys.stderr)
        return 1
    for index, log in enumerate(logs):
        if index:
            print()
        print(log.describe())
    return 0


def cmd_preflight(args) -> int:
    fdt, hw = _load_hw(args.dtb)
    payload = _read(args.payload) if args.payload else None
    image = None
    if args.bootimg:
        image = bootimg_mod.BootImage.read(args.bootimg)
    shim = _read(args.shim) if args.shim else None
    partition_size = None
    if args.partition_size:
        partition_size = int(args.partition_size, 0)
    board_package = None
    if args.boardpkg:
        with open(args.boardpkg, "r", encoding="utf-8") as fh:
            board_package = fh.read()
    loader_source = None
    if args.loader:
        with open(args.loader, "r", encoding="utf-8") as fh:
            loader_source = fh.read()
    patch_text = None
    if args.patch:
        with open(args.patch, "r", encoding="utf-8") as fh:
            patch_text = fh.read()
    pristine = {}
    if loader_source is not None:
        # The path the patch names, so a patch touching window.c is checked against it.
        for name in preflight_mod.parse_patch(patch_text or ""):
            if name.endswith("window.c"):
                pristine[name] = loader_source
    report = preflight_mod.preflight(hw, payload=payload, image=image, shim=shim,
                                     partition_size=partition_size,
                                     extra_cmdline=args.extra or None,
                                     board_package=board_package,
                                     loader_source=loader_source,
                                     patch_text=patch_text,
                                     patch_files=pristine)
    print(report.render())
    return 0 if report.ok else 1


def cmd_report(args) -> int:
    fdt, hw = _load_hw(args.dtb)
    print("=" * 72)
    print("Xiaomi Mi A2 (jasmine_sprout) -- what its own device tree says")
    print("=" * 72)
    print()
    print("the phone")
    print("  model     %s" % JASMINE["title"])
    print("  board     %s" % JASMINE["name"])
    print("  soc       %s, qcom,msm-id %s" % (JASMINE["soc"],
                                              "%#x" % hw.msm_id if hw.msm_id else "absent"))
    print("  cpu       %d cores: %s" % (len(hw.cpus), ", ".join("%#x" % c for c in hw.cpus)))
    print("  ram       %#x, %s, two banks, ending %#x"
          % (JASMINE["ram_base"], ram_total(), JASMINE["ram_end"]))
    print("            %s" % JASMINE["ram_base_source"])
    print("            the kernel reports MemTotal: %d kB" % JASMINE["mem_total_kb"])
    print("  storage   %s" % JASMINE["storage"])
    print()
    print("the boot-arguments this phone needs")
    for name, value in hw.soc_args:
        print("  %-18s %#x" % (name, value))
    print()
    print("the command line")
    print("  " + boot_args(hw))
    print("  %d of 512 bytes" % (len(boot_args(hw)) + 1))
    print()
    print("what differs from the reference phone (%s, %s)"
          % (REFERENCE["name"], REFERENCE["soc"]))
    for delta in deltas(hw):
        print("  %-12s %-7s ref=%-28s this=%s"
              % (delta.area, delta.verdict, delta.reference, delta.this_phone))
    print()
    print("what the tree cannot tell you")
    for warning in hw.warnings:
        print("  - %s" % warning)
    for name, why in hw.absent:
        print("  - %s: %s" % (name, why))
    return 0


def cmd_boardpkg(args) -> int:
    from . import boardpkg as boardpkg_mod
    written = boardpkg_mod.generate(args.dtb, args.out)
    for path in written:
        print("%s: %d bytes" % (path, os.path.getsize(path)))
    if not args.quiet:
        print()
        print("drop these into arch/arm64/boot/dts/jasmine-sprout/ of the common kernel")
        print("repository, then run its own `tools/boards.py check` to validate the")
        print("package, and build the kernel with whichever defconfig that tree")
        print("provides for it.")
        print()
        print("the package is derived, not transcribed: every address came out of the")
        print("tree.  Sections the tree does not state are left commented out rather")
        print("than guessed -- see docs/PORT-PLAN.md for what each one needs.")
    return 0


def cmd_doctor(args) -> int:
    print("host: %s" % sys.platform)
    print("python %s" % sys.version.split()[0])
    missing = []
    for module, package, why in (
            ("unicorn", "unicorn", "the VM's CPU"),
            ("keystone", "keystone-engine", "assembling the boot shim"),
            ("capstone", "capstone", "disassembling what was built")):
        try:
            __import__(module)
            print("  %-10s present   (%s)" % (module, why))
        except ImportError:
            print("  %-10s MISSING   (%s)" % (module, why))
            missing.append(package)
    for tool, why in (("fastboot", "loading an image into RAM without writing the phone"),
                      ("adb", "pulling the vendor firmware off the phone"),
                      ("dtc", "compiling a device tree, if you have one in source")):
        found = any(os.path.exists(os.path.join(d, tool))
                    for d in os.environ.get("PATH", "").split(os.pathsep))
        print("  %-10s %s   (%s)" % (tool, "present" if found else "not found", why))
    if missing:
        print()
        print("install the missing python packages with:")
        print("  pip install %s" % " ".join(missing))
        return 1
    return 0


# --------------------------------------------------------------------------
def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="mia", description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", metavar="COMMAND")
    sub.required = True

    p = sub.add_parser("device", help="what this device is, as far as the port knows")
    p.set_defaults(func=cmd_device)

    p = sub.add_parser("hwmap", help="read a device tree into a hardware map")
    p.add_argument("dtb", nargs="?", default=DEFAULT_DTB)
    p.set_defaults(func=cmd_hwmap)

    p = sub.add_parser("soc-args", help="the soc_* boot-arguments a device tree implies")
    p.add_argument("dtb", nargs="?", default=DEFAULT_DTB)
    p.add_argument("-v", "--verbose", action="store_true")
    p.set_defaults(func=cmd_soc_args)

    p = sub.add_parser("cmdline", help="the full kernel command line")
    p.add_argument("dtb", nargs="?", default=DEFAULT_DTB)
    p.add_argument("--extra", nargs="*", help="extra arguments to append")
    p.set_defaults(func=cmd_cmdline)

    p = sub.add_parser("dtb", help="dump, look at or rewrite a device tree")
    p.add_argument("dtb")
    p.add_argument("--dump", action="store_true", help="print the tree as .dts")
    p.add_argument("--node", help="print one node by its path")
    p.add_argument("--out", help="write the (possibly rewritten) tree here")
    p.set_defaults(func=cmd_dtb)

    p = sub.add_parser("payload", help="build an XNUP payload")
    p.add_argument("entry", nargs="*", help="name=path")
    p.add_argument("--cmdline")
    p.add_argument("-o", "--out")
    p.set_defaults(func=cmd_payload)

    p = sub.add_parser("bootimg", help="build an Android boot image")
    p.add_argument("-o", "--out", required=True)
    p.add_argument("--kernel")
    p.add_argument("--ramdisk")
    p.add_argument("--second")
    p.add_argument("--dtb")
    p.add_argument("--recovery-dtbo")
    p.add_argument("--cmdline", default="")
    p.add_argument("--name", default="")
    p.add_argument("--header-version", type=int, default=2, choices=(0, 1, 2, 3, 4))
    p.add_argument("--base", type=lambda s: int(s, 0), default=None,
                   help="physical base address (AOSP's default is 0x10000000; this phone's "
                        "RAM starts at 0x80000000)")
    p.add_argument("--page-size", type=lambda s: int(s, 0), default=None,
                   help="flash page size (AOSP's default is 2048; Qualcomm uses 4096)")
    p.add_argument("--os-version", type=lambda s: int(s, 0), default=None,
                   help="the os_version field (0x1200012C on the image ABL actually booted)")
    p.add_argument("--gzip-kernel", action="store_true",
                   help="gzip the kernel, deterministically (mtime=0)")
    p.add_argument("--append-dtb", action="store_true",
                   help="append the DTB to the kernel image instead of describing it in "
                        "the header; required for header_version 0, which has no "
                        "dtb_size/dtb_addr")
    p.set_defaults(func=cmd_bootimg)

    p = sub.add_parser("inspect", help="say what a blob is and what is in it")
    p.add_argument("file")
    p.add_argument("--minimum-size", type=int, default=0,
                   help="for a GPT: hide partitions smaller than this")
    p.set_defaults(func=cmd_inspect)

    p = sub.add_parser("shim", help="assemble the boot shim")
    p.add_argument("--src", default=shim_mod.DEFAULT_SRC)
    p.add_argument("-o", "--out")
    p.add_argument("-d", "--disasm", action="store_true")
    p.add_argument("--base", type=lambda s: int(s, 0), default=0x84000000)
    p.set_defaults(func=cmd_shim)

    p = sub.add_parser("vm", help="boot the shim in the bring-up VM")
    p.add_argument("--dtb", default=DEFAULT_DTB)
    p.add_argument("--payload")
    p.add_argument("--shim")
    p.add_argument("--shim-src", default=shim_mod.DEFAULT_SRC)
    p.add_argument("--memory-map", action="store_true")
    p.add_argument("--trace", action="store_true")
    p.add_argument("--flightlog", action="store_true",
                   help="also decode the flight record the shim left in pstore")
    p.set_defaults(func=cmd_vm)

    p = sub.add_parser("flightlog",
                       help="decode the flight record the shim left in the phone's pstore")
    p.add_argument("file",
                   help="a dump of the pstore region (0xa0000000, 4 MiB) or of the record "
                        "itself; the magic is searched for, so the offset does not matter")
    p.set_defaults(func=cmd_flightlog)

    p = sub.add_parser("preflight", help="check an image before it goes near the phone")
    p.add_argument("--dtb", default=DEFAULT_DTB)
    p.add_argument("--payload")
    p.add_argument("--bootimg")
    p.add_argument("--shim")
    p.add_argument("--boardpkg", help="a generated soc.dtsi to verify against the tree")
    p.add_argument("--loader", help="upstream's window.c, to verify the payload carve-out")
    p.add_argument("--patch", help="a loader patch, verified against --loader if given")
    p.add_argument("--partition-size", help="the size of the boot partition, e.g. 0x4000000")
    p.add_argument("--extra", nargs="*")
    p.set_defaults(func=cmd_preflight)

    p = sub.add_parser("report", help="the whole picture: hardware, boot-args, deltas")
    p.add_argument("dtb", nargs="?", default=DEFAULT_DTB)
    p.set_defaults(func=cmd_report)

    p = sub.add_parser("boardpkg", help="generate a board package for the common kernel")
    p.add_argument("dtb", nargs="?", default=DEFAULT_DTB)
    p.add_argument("-o", "--out", required=True,
                   help="directory to write board.dts, soc.dtsi and README.md into")
    p.add_argument("-q", "--quiet", action="store_true")
    p.set_defaults(func=cmd_boardpkg)

    p = sub.add_parser("doctor", help="what this host needs")
    p.set_defaults(func=cmd_doctor)
    return parser


def main(argv: Optional[List[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return args.func(args)
    except BrokenPipeError:                                # pragma: no cover
        return 0
    except (OSError, ValueError) as exc:
        print("mia: %s" % exc, file=sys.stderr)
        return 1
