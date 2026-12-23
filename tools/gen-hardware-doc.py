#!/usr/bin/env python3
"""Regenerate docs/HARDWARE.md from the phone's own device tree.

    ./tools/gen-hardware-doc.py > docs/HARDWARE.md

The point of generating it is that it cannot drift from the data.  A hand-written
hardware table is a table that goes stale the first time somebody changes a probe, and
in a bring-up a stale address is a silent failure on the device.
"""

import io
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "tools"))

from mia.fdt import Fdt                                        # noqa: E402
from mia.hwmap import (JASMINE, REFERENCE, boot_args, build_map,  # noqa: E402
                       deltas, ram_total, secure_regions)

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DTB = os.path.join(REPO, "tests", "fixtures", "jasmine_sprout-vendor.dtb")


def _mib(value: int) -> str:
    """``value`` as MiB, to two decimals."""
    return "%.2f MiB" % (value / (1 << 20))


def main() -> int:
    fdt = Fdt.from_file(DTB)
    hw = build_map(fdt)
    out = io.StringIO()
    w = out.write

    w("""# The Mi A2's hardware, as read out of its own device tree

This file is **generated** by `tools/gen-hardware-doc.py` from
`tests/fixtures/jasmine_sprout-vendor.dtb` -- the Mi A2's own device tree, compiled from
`MiCode/Xiaomi_Kernel_OpenSource` branch `jasmine-q-oss` (kernel 4.4.192). Regenerate it
with:

```
./tools/gen-hardware-doc.py > docs/HARDWARE.md
```

Nothing here is written by hand. Where the tree does not say something, the file says so
rather than filling the gap, because a guessed address in a bring-up is worse than an
admitted unknown.

""")

    w("## 1. The phone\n\n| | |\n|---|---|\n")
    w("| Model | %s |\n" % JASMINE["title"])
    w("| Board | `%s` |\n" % JASMINE["name"])
    w("| SoC | %s, `qcom,msm-id` = %s |\n"
      % (JASMINE["soc"], ("%#x (%d)" % (hw.msm_id, hw.msm_id)) if hw.msm_id else "absent"))
    w("| CPU | %d cores: %s |\n" % (len(hw.cpus), ", ".join("`%#x`" % c for c in hw.cpus)))
    w("| RAM | %#x, %s in %d banks, ending `%#x` |\n"
      % (JASMINE["ram_base"], ram_total(), len(JASMINE["ram_banks"]), JASMINE["ram_end"]))
    w("| Storage | %s |\n" % JASMINE["storage"])
    w("| GPU | %s |\n" % JASMINE["gpu"])
    w("| Touch | %s |\n" % JASMINE["touch"])
    w("| Wi-Fi / BT | %s |\n" % JASMINE["wifi"])
    w("| PMIC | %s |\n" % JASMINE["pmic"])
    w("| Modem IPC | %s |\n" % JASMINE["ipc"])
    w("| Display panel | `%s` (%s, %s) |\n\n"
      % (JASMINE["panel"], JASMINE["panel_mode"], JASMINE["panel_interface"]))

    w("## 2. The blocks, and where the tree says they are\n\n")
    w("| Block | Address | Size | IRQ | Where in the tree |\n|---|---|---|---|---|\n")
    for block in hw.blocks.values():
        if not block.present:
            continue
        w("| %s | `%#x` | `%#x` | %s | `%s` |\n"
          % (block.what, block.address or 0, block.size or 0,
             ", ".join(str(n) for _, n in block.irqs) if block.irqs else "--",
             block.path))
    w("\n")

    w("## 3. What the tree says this chip does *not* have\n\n| Block | Why |\n|---|---|\n")
    for block in hw.blocks.values():
        if not block.present:
            w("| %s | no node in the tree |\n" % block.what)
    w("\n")

    regions = secure_regions(hw)
    w("## 4. The secure firmware's memory (not the kernel's)\n\n")
    w("| Region | Address | Size |\n|---|---|---|\n")
    for name, address, size in regions:
        w("| `%s` | `%#x` | `%#x` |\n" % (name, address, size))
    if regions:
        w("\nContiguous from `%#x` to `%#x`. A kernel that writes here does not get an "
          "error; it corrupts the modem. `mia vm` leaves this block unmapped on purpose, "
          "so such a write faults on the PC instead.\n\n"
          % (min(a for _, a, _ in regions), max(a + s for _, a, s in regions)))

    w("## 5. The boot-arguments this phone needs\n\n```\n")
    for name, value in hw.soc_args:
        w("%-18s %#x\n" % (name, value))
    w("```\n\nFull command line, %d of the 512 bytes the boot image's field holds:\n\n```\n%s\n```\n\n"
      % (len(boot_args(hw)) + 1, boot_args(hw)))
    w("Omitted, because this chip has no such block:\n\n")
    for name, why in hw.absent:
        w("- `%s`: %s\n" % (name, why))
    w("\n")

    w("## 6. What the phone itself says (the live tree)\n\n")
    w("Sections 1-5 are read out of the fixture tree, `%s`. The phone as it runs today is\n"
      "a different kernel, so its own tree was read off the device on 2026-12-23\n"
      "(`/sys/firmware/devicetree/base/`, commit `48b4f3e`,\n"
      "`4.4.250-Xiaomi_SDM660-LA.UM.8.2.r1-06200+`, Ubuntu Touch / Halium 9). Where the\n"
      "two differ, both are recorded.\n\n"
      % os.path.basename(DTB))
    w("### /memory/reg\n\n| Bank | Base | Size | Ends |\n|---|---|---|---|\n")
    for index, (base, size) in enumerate(JASMINE["ram_banks"]):
        w("| %d | `%#x` | `%#x` | `%#x` |\n" % (index, base, size, base + size))
    w("\nThe banks are contiguous, but the top `%#x` (27.25 MiB) of the nominal 4 GiB\n"
      "window is absent: the total is `%#x`, not `%#x`. `MemTotal: %d kB` is %s less than\n"
      "the total, which is the firmware and carve-out memory the kernel does not count.\n\n"
      % (0x180000000 - JASMINE["ram_end"], JASMINE["ram_size"], 0x100000000,
         JASMINE["mem_total_kb"], _mib(JASMINE["ram_size"] - JASMINE["mem_total_kb"] * 1024)))

    w("### /reserved-memory/\n\n")
    w("The seven secure regions and the splash region in the fixture tree match the live\n"
      "tree exactly, which is what `mia vm` relies on. Of the two further reserved nodes,\n"
      "one matches and one does not:\n\n")
    w("| Node | Fixture tree | Live tree |\n|---|---|---|\n")
    for name in sorted(JASMINE["live_reserved"]):
        live = JASMINE["live_reserved"][name]
        fixture = JASMINE["fixture_reserved"].get(name)
        w("| `%s` | %s | `%#x`, `%#x` |\n"
          % (name, ("`%#x`, `%#x`" % fixture) if fixture else "absent", live[0], live[1]))
    w("\n`dfps_data_mem` is worth spelling out: the live node is *named*\n"
      "`@0x9f7ff000` but its `reg` is `0x9f8ff000`, and the fixture says `0x9f800000`.\n"
      "Three numbers for one node. Nothing in this repository writes to it, so nothing\n"
      "here depends on which is right -- but a driver that did would have to ask the\n"
      "phone.\n\n")
    w("`pstore_reserve_mem_region` is the one node here that this repository *uses*. It is\n"
      "plain RAM, so it survives a warm reset, which makes it the only place a bring-up\n"
      "can leave data for the next boot to read without a UART cable. `vm/shim.S` writes\n"
      "a 128-byte flight record at `%#x` and `mia flightlog` decodes it -- see\n"
      "`docs/VM.md`.\n\n"
      % JASMINE["live_reserved"]["pstore_reserve_mem_region"][0])

    w("### /proc/cmdline\n\n```\n")
    for key, value in JASMINE["cmdline"].items():
        w("%s=%s\n" % (key, value))
    w("```\n\n")
    w("`earlycon=msm_serial_dm,0xc170000` confirms the console address this repository\n"
      "already drives, and names the driver: `msm_serial_dm`, the UARTDM PIO path in\n"
      "mainline `drivers/tty/serial/msm_serial.c` that `vm/shim.S` follows.\n\n")

    w("## 7. What differs from the reference phone\n\n")
    w("The common kernel's drivers were written for `%s` (%s). These are the differences, "
      "and what each one costs.\n\n" % (REFERENCE["name"], REFERENCE["soc"]))
    w("| Area | Reference | This phone | Verdict |\n|---|---|---|---|\n")
    for delta in deltas(hw):
        w("| %s | %s | %s | %s |\n"
          % (delta.area, delta.reference, delta.this_phone, delta.verdict))
    w("\n`value` = a boot-argument or a platform-table entry can carry it. `block` = a "
      "different kind of hardware block. `driver` = different hardware, so new code.\n\n")

    w("## 8. What the tree cannot tell you\n\n")
    for warning in hw.warnings:
        w("- %s\n" % warning)

    sys.stdout.write(out.getvalue())
    return 0


if __name__ == "__main__":
    sys.exit(main())
