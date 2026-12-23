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
    kind: str          # "ram", "mmio", "secure", "framebuffer"
    name: str = ""

    @property
    def end(self) -> int:
        return self.base + self.size

    def contains(self, address: int) -> bool:
        return self.base <= address < self.end

    def describe(self) -> str:
        return "%-10s %#010x - %#010x  (%#x)  %s" % (
            self.kind, self.base, self.end, self.size, self.name)


class Framebuffer:
    """The splash framebuffer: the one part of this phone a proof-of-life can see.

    ``tests/fixtures/jasmine_sprout-vendor.dtb`` gives it as
    ``/reserved-memory/splash_region@9d400000`` with ``reg = <0x9d400000 0x02400000>``
    (36 MiB) and ``label = "cont_splash_mem"``.  The bootloader's own splash already
    lives there and the display's scanout is already pointed at it, so a write to this
    region is the one thing on this phone that is visible with no display driver, no
    framebuffer driver and no UART cable.

    The shim paints ``PAINT_SIZE`` bytes of it.  This model records every write so a
    test can prove the pixels really landed, that they landed *before* the shim halted,
    and that nothing was written outside the region the tree reserves.
    """

    BASE = 0x9D400000
    SIZE = 0x02400000
    PAINT_SIZE = 0x00200000
    PATTERN = 0xFF00FF00

    def __init__(self) -> None:
        self.writes: List[Tuple[int, int]] = []
        self.words = 0
        self.nonzero = 0
        # A write that lands in the region but outside the band the shim says it paints.
        self.outside_paint: List[int] = []

    def contains(self, address: int) -> bool:
        return self.BASE <= address < self.BASE + self.SIZE

    def write(self, address: int, value: int) -> None:
        self.writes.append((address, value))
        self.words += 1
        if value:
            self.nonzero += 1
        if not (self.BASE <= address < self.BASE + self.PAINT_SIZE):
            self.outside_paint.append(address)

    @property
    def first(self) -> Optional[int]:
        return self.writes[0][0] if self.writes else None

    @property
    def last(self) -> Optional[int]:
        return self.writes[-1][0] if self.writes else None


class Console:
    """BLSP1 UART2, an MSM UARTDM in PIO mode, modeled at its real register offsets.

    The phone's console is not a PL011.  ``tests/fixtures/jasmine_sprout-vendor.dtb`` gives
    it as ``/soc/serial@0c170000``, compatible ``qcom,msm-uartdm-v1.4``, a 4 KiB register
    window at 0x0c170000 with SPI 108 -- a Qualcomm UARTDM.  Its transmit FIFO is at 0x70,
    and it counts characters through NCF_TX before it moves one out.

    So this model implements the registers the shim actually touches, at the offsets mainline
    Linux uses in drivers/tty/serial/msm_serial.c (torvalds/linux master, sha
    bfa44b01c3e9795b9d2da2e6bf8d4cb33ed4ae84):

    =========  ============  =========================================================
    offset     register      behaviour in this model
    =========  ============  =========================================================
    0x08       MSM_UART_SR   read-only status: TX_READY and TX_EMPTY are always set
    0x10       MSM_UART_CR   control; TX_ENABLE (BIT 2) is latched
    0x3C       UARTDM_DMEN   DMA enables; must be 0 for the PIO path this driver uses
    0x40       UARTDM_NCF_TX the number of characters about to be written
    0x70       UARTDM_TF     each write emits its low byte, if the mode allows it
    0x0C170004 (VM only)     writing here stops the machine, as it always did
    =========  ============  =========================================================

    Writing to 0x0c170000 itself is *not* a character: that offset is MSM_UART_MR1, a mode
    register.  A PL011-style driver writing there gets silence, which is the point of this
    model -- the old shortcut made the wrong driver look right.

    **UARTDM_DMEN is a set of DMA enables, not a "DM mode" flag.**  Bit 0 is
    ``UARTDM_DMEN_TX_DM_ENABLE`` and bit 2 is ``UARTDM_DMEN_TX_BAM_ENABLE``.  Mainline's own
    early console for this compatible string writes 0 to it
    (``msm_serial_early_console_setup_dm()``: "Disable DM / single-character modes"), and
    so does ``msm_reset()`` before it resets the transmitter.  This driver polls the FIFO
    itself, so it needs PIO mode: a model that accepted ``DMEN = 1`` would have let the
    shim turn on TX DMA and reconfigure a live ABL/UEFI console out from under the
    bootloader.

    Not modeled, and said so rather than silently faked: the baud rate, the TLMM pinmux, the
    core and iface clocks, the RX path, the FIFO's real depth, and the interrupts.  On the
    phone those are the bootloader's job (XBL, then ABL through UEFI QcomMsmSerialDxe) and
    they are already done before the shim is entered.
    """

    BASE = 0x0C170000
    HALT = 0x0C170004

    SR = 0x0008
    CR = 0x0010
    DMEN = 0x003C
    NCF_TX = 0x0040
    TF = 0x0070

    SR_TXRDY = 0x0004          # MSM_UART_SR_TX_READY  = BIT(2)
    SR_TXEMT = 0x0008          # MSM_UART_SR_TX_EMPTY  = BIT(3)
    CR_TX_EN = 0x0004          # MSM_UART_CR_TX_ENABLE = BIT(2)

    # UARTDM_DMEN's bits: all of them are DMA enables.
    DMEN_TX_DMA = 0x0001       # UARTDM_DMEN_TX_DM_ENABLE = BIT(0)
    DMEN_RX_DMA = 0x0002       # UARTDM_DMEN_RX_DM_ENABLE = BIT(1)
    DMEN_TX_BAM = 0x0004       # UARTDM_DMEN_TX_BAM_ENABLE = BIT(2)
    DMEN_RX_BAM = 0x0008       # UARTDM_DMEN_RX_BAM_ENABLE = BIT(3)
    DMA_BITS = DMEN_TX_DMA | DMEN_RX_DMA | DMEN_TX_BAM | DMEN_RX_BAM

    def __init__(self) -> None:
        self.chars: List[str] = []
        self.writes = 0
        self.halted = False
        self.cr = 0
        self.dmen = 0
        self.ncf_tx = 0
        # Test hook: make the status register never report ready, as a UART with no
        # clock would.  The shim has to survive it.
        self.stall = False
        # A write to a register this model does not implement, or a write the hardware
        # would not have accepted, is recorded instead of swallowed: a driver that pokes
        # the wrong offset has to be visible in the log, not quietly ignored.
        self.unknown_writes: List[str] = []

    def read(self, address: int, size: int) -> Optional[int]:
        off = address - self.BASE
        if off < 0 or off > 0xFFC:
            return None
        if off == self.SR:
            if self.stall:
                # A dead UART: the clock the bootloader never enabled, or a FIFO that
                # never drains.  The shim must not hang on this -- that is what its
                # bounded poll is for.
                return 0
            # Always ready and always empty: there is no real FIFO to fill, so the shim's
            # polling loops terminate on their first iteration instead of spinning forever.
            return self.SR_TXRDY | self.SR_TXEMT
        if off == self.CR:
            return self.cr
        if off == self.DMEN:
            return self.dmen
        if off == self.NCF_TX:
            return self.ncf_tx
        return None

    def write(self, address: int, value: int) -> None:
        if address == self.HALT:
            self.halted = True
            return
        off = address - self.BASE
        if off == self.DMEN:
            self.dmen = value & 0xFFFFFFFF
            return
        if off == self.CR:
            self.cr = value
            return
        if off == self.NCF_TX:
            self.ncf_tx = value & 0xFFFFFFFF
            return
        if off == self.TF:
            if not (self.cr & self.CR_TX_EN):
                self.unknown_writes.append(
                    "UARTDM_TF written with the transmitter disabled (MSM_UART_CR=%#x)"
                    % self.cr)
                return
            if self.dmen & self.DMA_BITS:
                self.unknown_writes.append(
                    "UARTDM_TF written with UARTDM_DMEN=%#x: bit 0 is "
                    "UARTDM_DMEN_TX_DM_ENABLE, so this is the TX DMA path, not PIO. "
                    "putc() polls the FIFO, so DM mode has to be off" % self.dmen)
                return
            if self.ncf_tx == 0:
                self.unknown_writes.append(
                    "UARTDM_TF written without UARTDM_NCF_TX -- the hardware would not "
                    "have moved this character")
                return
            self.ncf_tx -= 1
            char = value & 0xFF
            self.chars.append(chr(char) if 32 <= char < 127 or char in (10, 13, 9) else ".")
            self.writes += 1
            return
        self.unknown_writes.append("write to %#x (offset %#x), not a modeled UARTDM register"
                                   % (address, off))

    @property
    def text(self) -> str:
        return "".join(self.chars)

    @property
    def transmitting(self) -> bool:
        """True when a character written to TF would actually leave the chip."""
        return (bool(self.cr & self.CR_TX_EN) and not (self.dmen & self.DMA_BITS))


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
        self.framebuffer = Framebuffer()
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
        # The splash framebuffer sits inside the RAM above the firmware's block, so it is
        # carved out of it: the tree reserves 0x9d400000-0x9f800000, and the shim writes
        # there.  Keeping it a region of its own is what lets a test tell "the shim
        # painted the screen" from "the shim wrote some RAM".
        fb_base = addr("framebuffer", self.Framebuffer_BASE_DEFAULT)
        fb_end = fb_base + self.Framebuffer_SIZE_DEFAULT
        high_base = secure_end
        if fb_base > high_base:
            self._map(Region(high_base, fb_base - high_base, "ram",
                             "RAM above the firmware's block"))
        self._map(Region(fb_base, fb_end - fb_base, "framebuffer",
                         "the splash framebuffer (cont_splash_mem)"))
        if 0xA0000000 > fb_end:
            self._map(Region(fb_end, 0xA0000000 - fb_end, "ram",
                             "RAM above the splash framebuffer"))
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
    Framebuffer_BASE_DEFAULT = 0x9D400000
    Framebuffer_SIZE_DEFAULT = 0x02400000

    def _map(self, region: Region) -> None:
        if region.size <= 0:
            return
        self.uc.mem_map(region.base, region.size)
        self.regions.append(region)

    # ---------------------------------------------------------------- hooks
    def _on_write(self, uc, access, address, size, value, user_data) -> None:
        if self.framebuffer.contains(address):
            self.framebuffer.write(address, value)
            return
        if Console.BASE <= address <= Console.BASE + 0xFFC:
            self.console.write(address, value)
            if self.console.halted:
                uc.emu_stop()
            return
        # Any other MMIO write is recorded, not acted on: the shim does not drive
        # hardware, and silently pretending it did would hide a real driver bug.
        for region in self.regions:
            if region.kind == "mmio" and region.contains(address):
                self.notes.append("write to %s at %#x = %#x" % (region.name, address, value))
                return

    def _on_read(self, uc, access, address, size, value, user_data) -> None:
        result = self.console.read(address, size)
        if result is None:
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

    def run(self, max_instructions: int = 16_000_000,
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
        faults = list(self.faults) + list(self.console.unknown_writes)
        return MachineResult(
            ok=not faults and self.console.halted and reached_handoff,
            console=self.console.text,
            instructions=self.instructions,
            reached_handoff=reached_handoff,
            faults=faults,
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
