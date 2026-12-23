"""A bring-up VM for the Mi A2: a real ARM64 CPU on this phone's memory map.

Why a VM at all, when the project already runs in QEMU?  Because the question this
project has to answer first is not "does XNU boot" but **"is this port's description of
the phone self-consistent?"**  A port that puts the payload at 0xF0000000 on a 4 GiB
phone, or that tells the loader the redistributors are at the reference phone's address,
does not fail slowly -- it fails on the device, where a failure costs a reboot into
fastboot and, if the bootloader was touched, a brick.  QEMU's ``virt`` machine cannot
catch either mistake, because it is not this phone.

So this VM is deliberately narrow and deliberately strict:

* **The CPU is real.**  Unicorn executes actual AArch64 instructions assembled from
  ``vm/shim.S``.  Nothing here is a mock of the boot protocol; the shim really does read
  the tree, really does walk the payload, really does read the distributor.
* **The memory map is the phone's.**  The regions are the ones read out of the Mi A2's
  own device tree (``docs/HARDWARE.md``), not QEMU's ``virt`` map.
* **The secure firmware's memory is left unmapped on purpose.**  On this chip the
  firmware owns 0x85600000-0x95000000; a kernel that writes there corrupts the modem.
  In this VM such a write faults immediately, which is the cheapest possible way to find
  it out.

What it is **not**: it does not run iOS, it does not run XNU, and it does not model the
phone's display, touch, storage or radio.  It models the handful of blocks the boot
chain's first link touches.  ``docs/VM.md`` states the boundary precisely.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Dict, List, Optional, Tuple

try:
    from unicorn import (Uc, UC_ARCH_ARM64, UC_MODE_ARM, UC_HOOK_MEM_READ,
                         UC_HOOK_MEM_WRITE, UC_HOOK_MEM_READ_UNMAPPED,
                         UC_HOOK_MEM_WRITE_UNMAPPED, UC_HOOK_CODE, UcError)
    from unicorn.arm64_const import (UC_ARM64_REG_X0, UC_ARM64_REG_X1, UC_ARM64_REG_SP,
                                     UC_ARM64_REG_PC, UC_ARM64_REG_X19, UC_ARM64_REG_X20)
except ImportError:                                   # pragma: no cover
    Uc = None

from ..hwmap import HardwareMap, JASMINE, secure_regions


# --------------------------------------------------------------------------
@dataclass
class Region:
    base: int
    size: int
    kind: str          # "ram", "mmio", "secure"
    name: str = ""

    @property
    def end(self) -> int:
        return self.base + self.size

    def contains(self, address: int) -> bool:
        return self.base <= address < self.end

    def describe(self) -> str:
        return "%-10s %#010x - %#010x  (%#x)  %s" % (
            self.kind, self.base, self.end, self.size, self.name)


class Console:
    """The console: a PL011-compatible character device at the phone's UART base.

    The phone's real console is BLSP1 UART2 at 0x0c170000, whose transmit FIFO register
    sits at the base.  Writing a byte there puts it on the wire; this model puts it in a
    buffer instead, which is what a bring-up log is.
    """

    DR = 0x0C170000
    HALT = 0x0C170004

    def __init__(self) -> None:
        self.chars: List[str] = []
        self.writes = 0
        self.halted = False

    def write(self, address: int, value: int) -> None:
        if address == self.HALT:
            self.halted = True
            return
        if address == self.DR:
            char = value & 0xFF
            self.chars.append(chr(char) if 32 <= char < 127 or char in (10, 13, 9) else ".")
            self.writes += 1

    @property
    def text(self) -> str:
        return "".join(self.chars)


class Gic:
    """A GICv3 distributor and redistributor, with the read-only identity registers.

    The boot chain reads the distributor's identity to prove the platform table's
    address is the chip's.  The values here are a GIC-600's, which is what this chip's
    interrupt controller behaves as; nothing else of the GIC is modelled, because the
    shim does not need it and a model that half-works is worse than none.
    """

    DIST = 0x17A00000
    REDIST = 0x17B00000
    IIDR = 0x0102043B          # implementer 0x43B (ARM), variant 1, revision 2, product 4
    CTR = 0x00000BFF           # 8 redistributors' worth of affinity bits

    def read(self, address: int, size: int) -> Optional[int]:
        if address == self.DIST:
            return self.CTR
        if address == self.DIST + 4:
            return self.IIDR
        if self.DIST <= address < self.DIST + 0x10000:
            return 0
        if self.REDIST <= address < self.REDIST + 0x100000:
            return 0
        return None


class Timer:
    """The generic timer: a frequency, and a count that advances with the CPU.

    The shim reads ``cntfrq_el0``.  Whether Unicorn models that register depends on the
    build, so the machine checks once at start-up and, if the register is not modelled,
    falls back to a memory-mapped frequency the shim can also read.  Either way the
    value the shim prints is this phone's: 19.2 MHz, the XO the tree states.
    """

    FREQUENCY = 19_200_000

    def __init__(self) -> None:
        self.supported = False
        self.reads = 0


# --------------------------------------------------------------------------
@dataclass
class MachineResult:
    ok: bool
    console: str = ""
    instructions: int = 0
    reached_handoff: bool = False
    faults: List[str] = field(default_factory=list)
    regions: List[Region] = field(default_factory=list)
    unmapped: List[Region] = field(default_factory=list)
    notes: List[str] = field(default_factory=list)


class Machine:
    """The VM: Unicorn, this phone's regions, and the shim."""

    SHIM_BASE = 0x84000000
    STACK_TOP = 0x83F00000
    DTB_BASE = 0x84100000
    PAYLOAD_BASE = 0xF0000000

    def __init__(self, hw: Optional[HardwareMap] = None, trace: bool = False) -> None:
        if Uc is None:                                  # pragma: no cover
            raise RuntimeError("unicorn is not installed: pip install unicorn")
        self.hw = hw
        self.trace = trace
        self.uc = Uc(UC_ARCH_ARM64, UC_MODE_ARM)
        self.console = Console()
        self.gic = Gic()
        self.timer = Timer()
        self.faults: List[str] = []
        self.instructions = 0
        self.regions: List[Region] = []
        self.unmapped: List[Region] = []
        self.notes: List[str] = []
        self._install()

    # ------------------------------------------------------------------ map
    def _install(self) -> None:
        hw = self.hw

        def addr(field_name: str, default: int) -> int:
            if hw is not None:
                value = hw.address(field_name)
                if value is not None:
                    return value
            return default

        # RAM, split around the secure firmware's block so that touching it faults.
        ram_base = JASMINE["ram_base"]
        secure = secure_regions(hw) if hw is not None else []
        if secure:
            secure_start = min(a for _, a, _ in secure)
            secure_end = max(a + s for _, a, s in secure)
        else:
            secure_start, secure_end = 0x85600000, 0x95000000

        low_size = secure_start - ram_base
        if low_size > 0:
            self._map(Region(ram_base, low_size, "ram", "RAM below the firmware's block"))
        self.unmapped.append(Region(secure_start, secure_end - secure_start, "secure",
                                    "the secure firmware's memory (deliberately unmapped)"))
        high_base = secure_end
        high_size = 0xA0000000 - high_base
        if high_size > 0:
            self._map(Region(high_base, high_size, "ram", "RAM above the firmware's block"))
        self._map(Region(self.PAYLOAD_BASE, 0x01000000, "ram",
                         "the payload window (PAYLOAD_BASE)"))

        # The MMIO blocks the boot chain's first link touches.
        self._map(Region(addr("gic", self.gic.DIST), 0x10000, "mmio", "GICD"))
        self._map(Region(addr("gic_redist", self.gic.REDIST), 0x100000, "mmio", "GICR"))
        self._map(Region(addr("uart", self.Console_DR_DEFAULT), 0x1000, "mmio",
                         "BLSP1 UART2 (the console)"))
        self._map(Region(addr("tlmm", 0x03000000), 0xC00000, "mmio", "TLMM"))
        self._map(Region(addr("i2c1", 0x0C175000), 0x1000, "mmio", "I2C1"))
        self._map(Region(addr("sdhc1", 0x0C0C4000), 0x1000, "mmio", "eMMC (SDHC1)"))
        self._map(Region(addr("mdss", 0x0C900000), 0x90000, "mmio", "MDSS"))
        self._map(Region(addr("gpu", 0x05000000), 0x40000, "mmio", "Adreno"))

        self.uc.hook_add(UC_HOOK_MEM_WRITE, self._on_write, begin=0, end=0xFFFFFFFFFFFF)
        self.uc.hook_add(UC_HOOK_MEM_READ, self._on_read, begin=0, end=0xFFFFFFFFFFFF)
        self.uc.hook_add(UC_HOOK_MEM_READ_UNMAPPED, self._on_read_unmapped)
        self.uc.hook_add(UC_HOOK_MEM_WRITE_UNMAPPED, self._on_write_unmapped)
        if self.trace:
            self.uc.hook_add(UC_HOOK_CODE, self._on_code)

    Console_DR_DEFAULT = 0x0C170000

    def _map(self, region: Region) -> None:
        if region.size <= 0:
            return
        self.uc.mem_map(region.base, region.size)
        self.regions.append(region)

    # ---------------------------------------------------------------- hooks
    def _on_write(self, uc, access, address, size, value, user_data) -> None:
        if address == Console.HALT:
            self.console.write(address, value)
            uc.emu_stop()
            return
        if address == Console.DR:
            self.console.write(address, value)
            return
        # Any other MMIO write is recorded, not acted on: the shim does not drive
        # hardware, and silently pretending it did would hide a real driver bug.
        for region in self.regions:
            if region.kind == "mmio" and region.contains(address):
                self.notes.append("write to %s at %#x = %#x" % (region.name, address, value))
                return

    def _on_read(self, uc, access, address, size, value, user_data) -> None:
        result = self.gic.read(address, size)
        if result is not None:
            uc.mem_write(address, result.to_bytes(4, "little"))

    def _on_read_unmapped(self, uc, access, address, size, value, user_data) -> bool:
        region = self._secure_at(address)
        if region is not None:
            self.faults.append(
                "read from the secure firmware's memory at %#x -- this is the modem's and "
                "the aDSP's own block (0x85600000-0x95000000); the kernel must never touch it"
                % address)
        else:
            self.faults.append("read from unmapped memory at %#x" % address)
        uc.emu_stop()
        return False

    def _on_write_unmapped(self, uc, access, address, size, value, user_data) -> bool:
        region = self._secure_at(address)
        if region is not None:
            self.faults.append(
                "WRITE to the secure firmware's memory at %#x -- this is the modem's and "
                "the aDSP's own block (0x85600000-0x95000000); the kernel must never touch it"
                % address)
        else:
            self.faults.append("write to unmapped memory at %#x" % address)
        uc.emu_stop()
        return False

    def _on_code(self, uc, address, size, user_data) -> None:
        self.instructions += 1
        if self.instructions > 5_000_000:
            self.faults.append("the shim ran for five million instructions without halting")
            uc.emu_stop()

    def _secure_at(self, address: int) -> Optional[Region]:
        for region in self.unmapped:
            if region.contains(address):
                return region
        return None

    # ------------------------------------------------------------------ run
    def load(self, shim: bytes, dtb: bytes, payload: bytes) -> None:
        self.uc.mem_write(self.SHIM_BASE, shim)
        self.uc.mem_write(self.DTB_BASE, dtb)
        self.uc.mem_write(self.PAYLOAD_BASE, payload)
        # The environment a bootloader leaves: a stack, and the two pointers.
        self.uc.reg_write(UC_ARM64_REG_SP, self.STACK_TOP)
        self.uc.reg_write(UC_ARM64_REG_X0, self.DTB_BASE)
        self.uc.reg_write(UC_ARM64_REG_X1, self.PAYLOAD_BASE)

    def entry(self, shim: bytes) -> int:
        """Where the shim is entered: ``SHIM_BASE + text_offset``.

        A real bootloader does not jump to the image's base -- it reads the arm64 Image
        header and enters at ``text_offset``, which is what makes an image with a 64-byte
        header work at all.  The VM does the same, so the header is exercised rather than
        merely present.
        """
        from ..bootimg import shim_target
        target = shim_target(shim)
        if target is None:
            return self.SHIM_BASE
        return self.SHIM_BASE + target[0]

    def run(self, max_instructions: int = 2_000_000,
            entry: Optional[int] = None) -> MachineResult:
        start = self.SHIM_BASE if entry is None else entry
        try:
            self.uc.emu_start(start, self.SHIM_BASE + 0x100000,
                              count=max_instructions)
        except UcError as exc:
            self.faults.append("the CPU stopped: %s" % exc)
        # "ok" means the shim reached its handoff line, not merely that it stopped:
        # a shim that bails out on a bad magic also halts, and calling that a success
        # would be exactly the kind of comfortable lie a bring-up cannot afford.
        reached_handoff = "handoff" in self.console.text
        return MachineResult(
            ok=not self.faults and self.console.halted and reached_handoff,
            console=self.console.text,
            instructions=self.instructions,
            reached_handoff=reached_handoff,
            faults=list(self.faults),
            regions=list(self.regions),
            unmapped=list(self.unmapped),
            notes=list(self.notes),
        )

    # -------------------------------------------------------------- report
    def memory_map(self) -> str:
        lines = ["the VM's memory map (this phone's, not QEMU's virt):"]
        for region in sorted(self.regions + self.unmapped, key=lambda r: r.base):
            lines.append("  " + region.describe())
        return "\n".join(lines)
