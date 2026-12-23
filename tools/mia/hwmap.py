"""What the Mi A2's own device tree says about the Mi A2.

The rule this project works by: **no address is written down that was not read out of a
tree.**  A Qualcomm board file names its blocks with ``compatible`` strings, node names
and ``@unit-address``es; this module turns those into a table the port can be checked
against, and into the boot-arguments the XNU kernel reads.

Two naming worlds have to be handled, because a phone's tree is whichever world its
kernel is built from:

* **CAF** (CodeAurora, what ``MiCode/Xiaomi_Kernel_OpenSource`` ships for the Mi A2,
  branch ``jasmine-q-oss``): the modem IPC is
  ``qcom,glink-smem-native-xprt-modem``, the RPM transport is
  ``qcom,glink-rpm-native-xprt``, shared memory is a plain ``reg`` on ``qcom,smem``,
  and the modem's memory is the reserved-memory region ``modem_fw_region``.  There is
  no AOSS mailbox, no IPCC and no command DB on this chip at all.
* **mainline** (``sdm660-mainline``): ``qcom,ipcc``, ``qcom,rpmh-rsc``, a
  ``memory-region`` phandle on ``qcom,smem``, an ``mpss`` reservation.

The probes below accept either name, so the same tool works on the vendor tree this
port was written from and on a mainline tree of the same phone.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Dict, List, Optional, Tuple

from .fdt import Fdt, Node, named_reg, parse_unit, reg_tuples


# --------------------------------------------------------------------------
# A probe: how to recognise one hardware block in a tree.
# --------------------------------------------------------------------------
@dataclass(frozen=True)
class Probe:
    field: str
    what: str
    compatibles: Tuple[str, ...] = ()
    leaves: Tuple[str, ...] = ()
    name_prefixes: Tuple[str, ...] = ()
    unit: Optional[int] = None      # require this @unit-address (several nodes share a compatible)
    reg_index: int = 0
    reg_offset: int = 0
    reg_name: Optional[str] = None


PROBES: Tuple[Probe, ...] = (
    # -- the interrupt controller -------------------------------------------
    Probe("gic", "GICv3 distributor", ("arm,gic-v3", "arm,cortex-gic-v3"), reg_index=0),
    Probe("gic_redist", "GICv3 redistributors", ("arm,gic-v3", "arm,cortex-gic-v3"), reg_index=1),
    # -- the power-management interconnect ----------------------------------
    # The arbiter's five windows have no reg-names in this tree; the order is the one
    # the CAF binding documents: core, chnls, obsrvr, intr, cnfg.
    Probe("spmi_arb", "SPMI arbiter (core)", ("qcom,spmi-pmic-arb",), reg_index=0),
    Probe("spmi_arb_chnls", "SPMI arbiter (channels)", ("qcom,spmi-pmic-arb",), reg_index=1),
    Probe("spmi_arb_obs", "SPMI arbiter (observer)", ("qcom,spmi-pmic-arb",), reg_index=2),
    Probe("spmi_arb_intr", "SPMI arbiter (interrupt)", ("qcom,spmi-pmic-arb",), reg_index=3),
    Probe("spmi_arb_cnfg", "SPMI arbiter (config)", ("qcom,spmi-pmic-arb",), reg_index=4),
    # -- clocks and power ---------------------------------------------------
    Probe("gcc", "global clock controller", ("qcom,gcc-sdm660", "qcom,gcc-sdm630")),
    Probe("apcs", "APCS / OSM core clocks", (), ("qcom,apcs",)),
    Probe("rpm", "RPM message RAM", (), ("qcom,rpm-master-stats",)),
    Probe("rpm_glink", "RPM glink transport", (), ("qcom,glink-smem-native-xprt-rpm",)),
    # -- storage ------------------------------------------------------------
    Probe("sdhc1", "eMMC (SDHC1)", ("qcom,sdhci-msm-v5", "qcom,sdhci-msm"), unit=0x0C0C4000),
    Probe("sdhc2", "SD card (SDHC2)", ("qcom,sdhci-msm-v5", "qcom,sdhci-msm"), unit=0x0C084000),
    Probe("ufs", "UFS host controller", ("qcom,ufshc", "jedec,ufs-1.1")),
    # -- display ------------------------------------------------------------
    Probe("mdss", "MDSS (display)", ("qcom,mdss_mdp", "qcom,sdm660-mdss")),
    Probe("dsi", "the DSI controller", (), ("qcom,mdss_dsi",)),
    Probe("framebuffer", "the display's buffer (splash region)", (), ("splash_region",)),
    # -- graphics -----------------------------------------------------------
    Probe("gpu", "Adreno GPU", (), ("qcom,kgsl-3d0",)),
    Probe("gpu_smmu", "GPU's SMMU", ("qcom,kgsl-smmu-v2", "qcom,adreno-smmu", "arm,smmu")),
    # -- cameras ------------------------------------------------------------
    Probe("cci", "CCI (cameras)", (), ("qcom,cci",)),
    # -- the modem's IPC and memory -----------------------------------------
    Probe("smem", "shared memory (SMEM)", ("qcom,smem",), reg_name="smem"),
    Probe("ipa", "IPA registers", ("qcom,ipa",), reg_name="ipa-base", reg_offset=0x40000),
    Probe("ipa_gsi", "IPA GSI", ("qcom,ipa",), reg_name="bam-base"),
    Probe("imem", "IMEM", ("qcom,msm-imem",)),
    Probe("glink_modem", "modem glink transport", (), ("qcom,glink-smem-native-xprt-modem",)),
    Probe("glink_adsp", "aDSP glink transport", (), ("qcom,glink-smem-native-xprt-adsp",)),
    Probe("glink_cdsp", "cDSP glink transport", (), ("qcom,glink-smem-native-xprt-cdsp",)),
    Probe("ipcc", "IPCC mailbox", ("qcom,ipcc",)),
    Probe("aoss", "AOSS mailbox", ("qcom,aoss-qmp", "qcom,qmp-aop")),
    Probe("cmd_db", "command DB", ("qcom,cmd-db",)),
    Probe("modem_pil", "modem PIL (MSS)", ("qcom,pil-q6v55-mss", "qcom,sc7280-mss-pil")),
    Probe("adsp_pil", "aDSP PIL (LPASS)", (), ("qcom,lpass", "qcom,sc7280-adsp-pil")),
    Probe("cdsp_pil", "cDSP PIL (Turing)", (), ("qcom,turing", "qcom,sc7280-cdsp-pil")),
    # -- sensors, thermal ---------------------------------------------------
    Probe("tsens", "TSENS (thermal sensors)", ("qcom,sdm660-tsens", "qcom,msm8998-tsens")),
    # -- buses --------------------------------------------------------------
    Probe("uart", "console UART", ("qcom,msm-uartdm-v1.4", "qcom,msm-uartdm"),
          leaves=("serial",), unit=0x0C170000),
    Probe("i2c1", "I2C1 (the touch's bus)", ("qcom,i2c-msm-v2", "qcom,geni-i2c", "qcom,i2c-geni"),
          leaves=("i2c",), unit=0x0C175000),
    Probe("tlmm", "TLMM (GPIO)", ("qcom,sdm660-pinctrl", "qcom,tlmm-660", "qcom,tlmm-sdm660")),
    # -- radio --------------------------------------------------------------
    Probe("wlan", "Wi-Fi / BT (WCN3990)", ("qca,wcn3990", "qcom,wcn3990", "qcom,wcn6750")),
    # -- the PMICs ----------------------------------------------------------
    Probe("pmic", "the PMICs", ("qcom,spmi-pmic",)),
)


# --------------------------------------------------------------------------
# The reference phone the common kernel's drivers were written for: the POCO X5 Pro
# (redwood, SC7280).  Its values are the drivers' compiled-in defaults, so a delta
# table needs them.  From oosexgang/hakios-xnu-kernel (xnuloader/loader.c and
# arch/arm64/kernel/*), as read on 2026-12-23.
# --------------------------------------------------------------------------
REFERENCE = {
    "name": "redwood",
    "soc": "SC7280 (Snapdragon 778G)",
    "ram_base": 0x80000000,
    "ram_size": 0x300000000,          # 12 GiB
    "gic": 0x17A00000,
    "gic_redist": 0x17A60000,         # <- one megabyte lower than this chip's
    "io_base": 0x00400000,
    "io_size": 0x3FC00000,
    "uart": 0,
    "smem": 0x80900000,
    "modem_mem": 0x8B800000,
    "ipa": 0x01E40000,
    "ipa_gsi": 0x01E04000,
    "rsc": 0x18220000,
    "ipcc": 0x00408000,
    "aoss": 0x0C300000,
    "cmd_db": 0x80860000,
    "spmi_core": 0x0C440000,
    "spmi_cnfg": 0x0C40A000,
    "spmi_obs": 0x0E600000,
    "thermal": (0x0C263000, 0x0C265000),
    "ufs": 0x1D84000,
    "storage": "UFS",
    "gpu": "Adreno 642L (A6xx), chip id 0x06030500",
    "touch": "Goodix / FocalTech on SPI",
    "wifi": "WCN6750",
    "ipc": "IPCC",
    "pmic": "PM7325 / PM8350",
    "payload_base": 0xF0000000,       # xnuloader/loader.c PAYLOAD_BASE
}

# What this phone is.  Only the things a tree cannot say -- the RAM base, the SKU -- are
# written here, and each says where its value comes from.
#
# Two sources are recorded side by side, because they are not the same phone:
#
#   * the FIXTURE tree, ``tests/fixtures/jasmine_sprout-vendor.dtb``, from
#     MiCode/Xiaomi_Kernel_OpenSource branch ``jasmine-q-oss`` (kernel 4.4.192).  This is
#     what the tooling in this repository actually reads.
#   * the LIVE tree, ``/sys/firmware/devicetree/base/`` on the phone as it runs today --
#     Ubuntu Touch / Halium 9 on 4.4.250-Xiaomi_SDM660-LA.UM.8.2.r1-06200+, read on
#     2026-12-23 (commit 48b4f3e).  Where the two differ, both are kept, because
#     silently overwriting one with the other would hide a real difference between the
#     vendor tree and the running one.
JASMINE = {
    "name": "jasmine_sprout",
    "title": "Xiaomi Mi A2",
    "soc": "SDM660 (Snapdragon 660)",

    # The real /memory/reg, read from the live tree.  Two banks, and they are
    # contiguous: bank 0 ends exactly where bank 1 starts.
    #   0x0000000080000000 + 0x0000000080000000  ->  0x80000000-0x100000000
    #   0x0000000100000000 + 0x000000007e4c0000  ->  0x100000000-0x17e4c0000
    # The top 0x1B40000 (27.25 MiB) of the nominal 4 GiB window is absent, which is why
    # the total is 0xFE4C0000 and not 0x100000000.  The kernel reports
    # MemTotal: 3819400 kB, i.e. 338.87 MiB less than the total, which is the reserved
    # firmware and carve-out memory the kernel does not count.
    "ram_base": 0x80000000,
    "ram_size": 0xFE4C0000,           # 4,266,393,600 bytes = 4068.75 MiB
    "ram_banks": ((0x80000000, 0x80000000), (0x100000000, 0x7E4C0000)),
    "ram_end": 0x17E4C0000,
    "ram_base_source": ("the live tree's /memory/reg, read off the phone on 2026-12-23 "
                        "(commit 48b4f3e, 4.4.250-Xiaomi_SDM660-LA.UM.8.2.r1-06200+); "
                        "the fixture tree's /memory is the zero-filled placeholder the "
                        "bootloader fills"),
    "mem_total_kb": 3819400,

    # The panel, which the fixture tree does NOT name -- it offers 28 candidates and no
    # way to choose between them.  The live tree names exactly one.
    "panel": "qcom,mdss_dsi_nt36672_jdi_fhd_video",
    "panel_mode": "video",
    "panel_interface": "single DSI, config0",

    # What the phone actually boots with, from its live /proc/cmdline.
    "cmdline": {
        "earlycon": "msm_serial_dm,0xc170000",
        "androidboot.console": "ttyMSM0",
        "androidboot.bootdevice": "c0c4000.sdhci",
        "androidboot.usbcontroller": "a800000.dwc3",
        "androidboot.fpsensor": "gdx",
        "hwc": "India",
        "hwversion": "2.11.0",
        "hwlevel": "MP",
        "slot_suffix": "_a",
        "verifiedbootstate": "orange",
    },

    # Reserved-memory nodes the live tree has that the fixture's values differ from.
    # dfps_data_mem is worth spelling out: the fixture says 0x9f800000, the live node
    # is *named* @0x9f7ff000 but its reg is 0x9f8ff000 -- three different numbers for
    # one node, which is exactly the kind of thing a bring-up must not paper over.
    "live_reserved": {
        "dfps_data_mem": (0x9F8FF000, 0x1000),
        "pstore_reserve_mem_region": (0xA0000000, 0x00400000),
    },
    "fixture_reserved": {
        "dfps_data_mem": (0x9F800000, 0x1000),
        "pstore_reserve_mem_region": (0xA0000000, 0x00400000),
    },

    "storage": "eMMC (SDHC1)",
    "gpu": "Adreno 512 (A5xx), chip id 0x05010200",
    "touch": "Synaptics TCM on I2C1 (0x20), or Novatek NVT on I2C1 (0x62)",
    "wifi": "WCN3990",
    "ipc": "glink SMEM transport (no IPCC, no AOSS, no command DB)",
    "pmic": "PM660 + PM660L",
    "timer_intid": 19,               # Qualcomm's EL1 virtual timer; not 27
    "cores": 8,
    "boot_cpu": 7,
    "core_shift": 8,
    "small_cores": 0x0F,
}


def ram_total() -> str:
    """The RAM total as a human string, in MiB because it is not a whole number of GiB.

    ``ram_size >> 30`` gives 3 for 0xFE4C0000 and prints "3 GiB" -- a whole gigabyte
    too few, and it would hide the 27.25 MiB that is missing from the top.  A phone
    described as "4 GB" is really 4068.75 MiB, and that difference matters to a loader
    that is deciding where to put a kernel.
    """
    mib = JASMINE["ram_size"] / (1 << 20)
    if abs(mib - round(mib)) < 1e-9:
        return "%d MiB" % round(mib)
    return "%.2f MiB" % mib


def ram_bank_of(address: int) -> Optional[Tuple[int, int]]:
    """Which of the phone's two RAM banks ``address`` is in, or None if it is in neither.

    The banks are contiguous, but they are still two banks: an address in the second one
    needs a 64-bit DMA mask and a driver that can describe it.
    """
    for base, size in JASMINE["ram_banks"]:
        if base <= address < base + size:
            return base, size
    return None


# --------------------------------------------------------------------------
@dataclass
class Block:
    """One hardware block, as read out of the tree."""
    field: str
    what: str
    path: str = ""
    address: Optional[int] = None
    size: Optional[int] = None
    irqs: List[Tuple[int, int]] = field(default_factory=list)   # (type, number)
    compatible: str = ""
    source: str = ""
    present: bool = False

    def as_line(self) -> str:
        addr = "%#010x" % self.address if self.address is not None else "     --   "
        size = "%#010x" % self.size if self.size is not None else "     --   "
        irq = ",".join(str(n) for _, n in self.irqs) if self.irqs else "-"
        return "%-14s %-32s %s %s  irq %-8s %s" % (
            self.field, self.what, addr, size, irq, self.source)


@dataclass
class HardwareMap:
    device: str
    blocks: Dict[str, Block] = field(default_factory=dict)
    cpus: List[int] = field(default_factory=list)
    msm_id: Optional[int] = None
    panel: Dict[str, object] = field(default_factory=dict)
    reserved: List[Tuple[str, int, int]] = field(default_factory=list)
    memory: Optional[Tuple[int, int]] = None
    timer_ppi: List[int] = field(default_factory=list)
    soc_args: List[Tuple[str, int]] = field(default_factory=list)
    absent: List[Tuple[str, str]] = field(default_factory=list)
    warnings: List[str] = field(default_factory=list)

    def get(self, field_name: str) -> Optional[Block]:
        return self.blocks.get(field_name)

    def address(self, field_name: str) -> Optional[int]:
        block = self.blocks.get(field_name)
        return block.address if block else None


# --------------------------------------------------------------------------
def irq_cells(node: Node) -> List[Tuple[int, int]]:
    """The ``interrupts`` property as (type, number) pairs.

    Qualcomm's cells are ``<type number flags>`` where type 0 is an SPI and 1 is a PPI;
    the number is the INTID for an SPI and the PPI number for a PPI.
    """
    raw = node.get("interrupts")
    if raw is None or len(raw) % 12:
        return []
    out = []
    for at in range(0, len(raw), 12):
        kind, number, _flags = _u32s(raw[at:at + 12])
        out.append((kind, number))
    return out


def _u32s(raw: bytes) -> Tuple[int, ...]:
    return tuple(int.from_bytes(raw[i:i + 4], "big") for i in range(0, len(raw) - 3, 4))


def select(fdt: Fdt, probe: Probe) -> Optional[Node]:
    """The one node a probe means, or None.

    A probe that names a ``unit`` must match it exactly: several blocks share a
    ``compatible`` (two SDHC controllers, two UARTs, eight I2C buses), and picking the
    first match silently reports the wrong hardware.
    """
    for node in fdt.root.walk():
        if probe.leaves and node.name.split("@", 1)[0] not in probe.leaves:
            continue
        if probe.name_prefixes and not any(
                node.name.split("@", 1)[0].startswith(p) for p in probe.name_prefixes):
            continue
        if probe.compatibles and not (set(node.stringlist("compatible")) & set(probe.compatibles)):
            continue
        if probe.unit is not None:
            unit = node.unit_address
            if unit is None or parse_unit(unit) != probe.unit:
                continue
        return node
    return None


def _reg_for(node: Node, probe: Probe) -> Tuple[Optional[int], Optional[int]]:
    if probe.reg_name is not None:
        named = named_reg(node)
        if probe.reg_name in named:
            address, size = named[probe.reg_name]
            return address + probe.reg_offset, size
    tuples = reg_tuples(node)
    if not tuples:
        return None, None
    index = min(probe.reg_index, len(tuples) - 1)
    address, size = tuples[index]
    return address + probe.reg_offset, size


def resolve_phandle(fdt: Fdt, phandle: int) -> Optional[Node]:
    """The node a ``phandle`` value points at."""
    for node in fdt.root.walk():
        if node.u32("phandle") == phandle:
            return node
    return None


def timer_ppi(hw: HardwareMap, fdt: Optional[Fdt] = None) -> List[int]:
    """The PPIs the tree's ``arm,armv8-timer`` node names, in the order it lists them.

    The kernel's ``gic_v3_irq.c`` has ``GIC_INTID_VTIMER 27`` compiled in, which is PPI 11
    -- and by the ARM standard PPI 11 *is* the EL1 virtual timer, so the constant is right
    for a chip that follows the standard.  This tree names PPIs 0 to 3 -- INTIDs 16 to 19
    -- in the binding's order of secure physical, non-secure physical, virtual, hypervisor,
    which puts the EL1 virtual timer on PPI 3, INTID 19.  The 27 the kernel uses is not
    among them.  Reading the node is what makes that a fact rather than a claim: the
    number the kernel uses has to be one the tree offers.
    """
    if fdt is None:
        return list(hw.timer_ppi)
    out: List[int] = []
    for node in fdt.root.walk():
        if "arm,armv8-timer" not in (node.string("compatible") or ""):
            continue
        raw = node.get("interrupts")
        if not raw:
            continue
        cells = [int.from_bytes(raw[i:i + 4], "big") for i in range(0, len(raw) - 3, 4)]
        for at in range(0, len(cells) - 2, 3):
            out.append(cells[at + 1])
    return out


def ram_window(hw: HardwareMap) -> Tuple[int, int, str]:
    """The RAM window, ``(base, size, where_the_number_came_from)``.

    The tree is asked first.  On this phone ``/memory`` is the zero-filled placeholder the
    bootloader fills in, so the tree does **not** state the RAM: the answer comes from the
    firmware's own memory map, and the third element says so rather than pretending the
    tree said it.  Anything that reasons about RAM has to go through here, so that no
    check silently depends on a constant that the tree contradicts.
    """
    if hw.memory is not None:
        base, size = hw.memory
        return base, size, "the tree's /memory node"
    return (JASMINE["ram_base"], JASMINE["ram_size"], JASMINE["ram_base_source"])


def build_map(fdt: Fdt, device: str = "jasmine_sprout") -> HardwareMap:
    """Read a device tree into a :class:`HardwareMap`.

    Every value is read out of the tree.  Where the tree does not name a block, the
    block is reported absent and the reason is kept, because a boot-argument naming an
    address the chip does not have is worse than no boot-argument at all.
    """
    hw = HardwareMap(device=device)

    for probe in PROBES:
        block = Block(field=probe.field, what=probe.what)
        node = select(fdt, probe)
        if node is not None:
            block.path = node.path
            block.present = True
            block.compatible = node.string("compatible") or ""
            block.address, block.size = _reg_for(node, probe)
            block.present = block.address is not None
            block.irqs = irq_cells(node)
            block.source = "%s:%s" % (node.path, block.compatible.split(",")[0])
        hw.blocks[probe.field] = block

    # The PMICs hang off the arbiter; count them rather than take one.
    pmics = [n for n in fdt.root.walk()
             if "qcom,spmi-pmic" in set(n.stringlist("compatible"))]
    if pmics:
        # A SPMI slave's reg is its USID, not a memory address: report the USIDs, not a
        # bogus 0x0 window.
        hw.blocks["pmic"].present = True
        hw.blocks["pmic"].address = None
        hw.blocks["pmic"].size = None
        hw.blocks["pmic"].path = ", ".join(n.name for n in pmics)
        hw.blocks["pmic"].source = "USIDs %s on the SPMI bus" % ",".join(
            str(n.u32("reg", 0) or 0) for n in pmics)

    # CPUs: the leaf number after @ is the id; 0x100+ is the big cluster on this chip.
    cpus = fdt.find("/cpus")
    if cpus is not None:
        for kid in cpus.children:
            if kid.name.startswith("cpu@"):
                try:
                    hw.cpus.append(int(kid.unit_address, 0))
                except (TypeError, ValueError):
                    pass
        hw.cpus.sort()

    # qcom,msm-id: the SoC's own number.
    value = fdt.root.u32("qcom,msm-id")
    if value is None:
        soc = fdt.find("/soc")
        if soc is not None:
            value = soc.u32("qcom,msm-id")
    if value is not None:
        hw.msm_id = value

    # The panel.  This tree does NOT name which panel this phone has: mdss states only
    # the preferred interface ("dsi"), and the tree carries one node per panel of the
    # whole family.  So the panel is reported as undetermined, with the candidates, and
    # the framebuffer's geometry must be read off the phone's own live tree.  Inventing
    # a resolution here is exactly the mistake that produces a black screen on hardware.
    mdss = fdt.find("/soc/qcom,mdss_mdp@c900000") or next(
        (n for n in fdt.root.walk() if "qcom,mdss_mdp" in set(n.stringlist("compatible"))), None)
    if mdss is not None:
        hw.panel = {
            "interface": mdss.string("qcom,mdss-pref-prim-intf"),
            "candidates": sorted(n.name for n in mdss.children
                                 if n.name.startswith("qcom,mdss_dsi_")),
        }
        hw.warnings.append(
            "the fixture tree states the preferred panel interface (%r) but not which "
            "panel this phone has: %d candidate panel nodes. The phone's live tree names "
            "exactly one -- %s (%s mode, %s) -- which is the answer to use, and it is "
            "recorded in JASMINE['panel'] rather than guessed from the candidates."
            % (hw.panel["interface"], len(hw.panel["candidates"]),
               JASMINE["panel"], JASMINE["panel_mode"], JASMINE["panel_interface"]))

    # Reserved memory: the secure firmware's own, and the modem's.
    rsv = fdt.find("/reserved-memory")
    if rsv is not None:
        for kid in rsv.walk():
            if kid is rsv:
                continue
            tuples = reg_tuples(kid)
            if tuples:
                address, size = tuples[0]
                hw.reserved.append((kid.name.split("@", 1)[0], address, size))

    # /memory: the bootloader's to fill.  Reported as-is, never invented.
    memory = fdt.find("/memory")
    if memory is not None:
        tuples = reg_tuples(memory)
        if tuples and tuples[0][0]:
            hw.memory = tuples[0]
        else:
            hw.warnings.append(
                "/memory in the FIXTURE tree is the zero-filled placeholder the bootloader "
                "fills, so the fixture does not state the RAM. The phone's LIVE tree does: "
                "/memory/reg there has two banks, %#x of %#x and %#x of %#x, totalling "
                "%#x and ending at %#x -- the top 27.25 MiB of the nominal 4 GiB window is "
                "absent. Those live values are in JASMINE, and they are what "
                "ram_window() returns."
                % (JASMINE["ram_banks"][0][0], JASMINE["ram_banks"][0][1],
                   JASMINE["ram_banks"][1][0], JASMINE["ram_banks"][1][1],
                   JASMINE["ram_size"], JASMINE["ram_end"]))

    # The timer's PPIs: the kernel's compiled-in INTID has to be one the tree offers.
    hw.timer_ppi = timer_ppi(hw, fdt)
    if hw.timer_ppi:
        offered = sorted(set(hw.timer_ppi))
        if (27 - 16) not in offered:
            hw.warnings.append(
                "the kernel's GIC_INTID_VTIMER is 27 (PPI %d), but /soc/timer names PPIs "
                "%s (INTIDs %s): 27 is not among them. The EL1 virtual timer is PPI 3, "
                "INTID 19."
                % (27 - 16, ", ".join(str(p) for p in offered),
                   ", ".join(str(16 + p) for p in offered)))

    hw.soc_args, hw.absent = soc_args(fdt, hw)
    return hw


# --------------------------------------------------------------------------
# Boot-arguments
# --------------------------------------------------------------------------
def soc_args(fdt: Fdt, hw: HardwareMap) -> Tuple[List[Tuple[str, int]], List[Tuple[str, str]]]:
    """The ``soc_*`` boot-arguments the XNU kernel reads, from the tree.

    Two naming worlds, one output: CAF names and mainline names both resolve here.
    """
    args: List[Tuple[str, int]] = []
    absent: List[Tuple[str, str]] = []

    def put(name: str, block_name: str, offset: int = 0, align: int = 0,
            why: str = "") -> None:
        block = hw.blocks.get(block_name)
        if block is not None and block.present and block.address is not None:
            value = block.address + offset
            if align:
                value &= ~(align - 1)
            args.append((name, value))
        else:
            absent.append((name, why or "no node in the tree"))

    put("soc_ipa_base", "ipa")
    put("soc_gsi_base", "ipa_gsi")
    put("soc_smem", "smem")
    # The modem's own memory: the reserved-memory region when the tree has one (CAF
    # calls it modem_fw_region, mainline mpss), else the PIL node's base.
    modem = _modem_memory(hw)
    if modem is not None:
        args.append(("soc_mpss_mem", modem))
    else:
        absent.append(("soc_mpss_mem", "no modem firmware region or PIL node in the tree"))
    put("soc_rsc", "rpm_glink", why="no RPM transport in the tree")
    put("soc_apps_smmu", "gpu_smmu")
    put("soc_imem", "imem", align=0x200000)

    # The IPA's SMMU stream ids, from the iommus property of the two CB nodes.
    for compatible, name in (("qcom,ipa-smmu-ap-cb", "soc_ipa_stream"),
                             ("qcom,ipa-smmu-uc-cb", "soc_ipa_stream_uc")):
        value = _iommus_stream(fdt, compatible)
        if value is not None:
            args.append((name, value))

    absent += [
        ("soc_cmd_db", "no command DB on this chip (SDM660 predates it)"),
        ("soc_ipcc", "no IPCC on this chip: the IPC to the modem is the glink SMEM transport"),
        ("soc_aoss", "no AOSS mailbox on this chip"),
    ]
    return args, absent


def _modem_memory(hw: HardwareMap) -> Optional[int]:
    """The modem's firmware region, from reserved-memory, else the PIL node."""
    for wanted in ("modem_fw_region", "mpss", "modem_fw_mem"):
        for name, address, _size in hw.reserved:
            if name == wanted:
                return address
    pil = hw.blocks.get("modem_pil")
    return pil.address if pil and pil.present else None


def _iommus_stream(fdt: Fdt, compatible: str) -> Optional[int]:
    for node in fdt.root.walk():
        if compatible in set(node.stringlist("compatible")):
            raw = node.get("iommus")
            if raw and len(raw) >= 8:
                return int.from_bytes(raw[4:8], "big")
    return None


def boot_args(hw: HardwareMap, extra: Optional[List[str]] = None) -> str:
    """The whole command line: this phone's own values, in the kernel's order."""
    parts: List[str] = [
        "debug=0x8",
        "serial=3",
        "rd=md0",
        "cpus=%d" % JASMINE["cores"],
        "bootcpu=%d" % JASMINE["boot_cpu"],
        "cpufreq=1",
        "socinfo=1",
    ]
    for name, value in hw.soc_args:
        parts.append("%s=%#x" % (name, value))
    if extra:
        parts.extend(extra)
    return " ".join(parts)


def cmdline_len(hw: HardwareMap, extra: Optional[List[str]] = None) -> int:
    return len(boot_args(hw, extra)) + 1


# --------------------------------------------------------------------------
# The delta report against the reference phone
# --------------------------------------------------------------------------
@dataclass
class Delta:
    area: str
    reference: str
    this_phone: str
    verdict: str
    note: str = ""


VERDICTS = {
    "same": "the reference phone's value is this phone's",
    "value": "a number: a boot-argument or a platform-table entry can carry it",
    "block": "a different kind of hardware block: new code",
    "driver": "different hardware: a new driver",
}


def deltas(hw: HardwareMap) -> List[Delta]:
    """What the common kernel's drivers assume, and what this phone has instead."""
    out: List[Delta] = []

    def fmt(value: Optional[int]) -> str:
        return "%#x" % value if value is not None else "absent"

    redist = hw.get("gic_redist")
    out.append(Delta(
        "gic_redist", "%#x" % REFERENCE["gic_redist"],
        fmt(redist.address if redist else None),
        "value" if (redist and redist.present and redist.address != REFERENCE["gic_redist"])
        else "same",
        "the loader's platform table must say this chip's redistributor base, or the "
        "secondary cores never come up"))
    out.append(Delta(
        "spmi_arb", "%#x" % REFERENCE["spmi_core"],
        fmt(hw.address("spmi_arb")), "block",
        "the PMIC arbiter's addresses are the reference phone's in the drivers, and they "
        "are not a boot-argument: they need new code or a new argument"))
    out.append(Delta(
        "storage", REFERENCE["storage"], JASMINE["storage"], "driver",
        "the only storage driver is UFS; this phone's eMMC is a different controller"))
    out.append(Delta(
        "gpu", REFERENCE["gpu"], JASMINE["gpu"], "driver",
        "a different GPU generation: A5xx is not A6xx"))
    out.append(Delta(
        "touch", REFERENCE["touch"], JASMINE["touch"], "driver",
        "a different bus and a different protocol"))
    out.append(Delta("wifi", REFERENCE["wifi"], JASMINE["wifi"], "driver", "another radio"))
    out.append(Delta("ipc", REFERENCE["ipc"], JASMINE["ipc"], "driver",
                     "the glink SMEM transport is not the IPCC"))
    out.append(Delta(
        "smem", "%#x" % REFERENCE["smem"], fmt(hw.address("smem")), "value",
        "carried by soc_smem"))
    out.append(Delta(
        "ipa", "%#x" % REFERENCE["ipa"], fmt(hw.address("ipa")), "value",
        "carried by soc_ipa_base; this chip's IPA is v2.6L, another version"))
    out.append(Delta(
        "thermal", "%#x,%#x" % REFERENCE["thermal"], fmt(hw.address("tsens")), "driver",
        "one block here, two on the reference phone; the sensor table differs too"))
    out.append(Delta(
        "timer_intid", "27 (architectural)", str(JASMINE["timer_intid"]), "value",
        "Qualcomm numbers the EL1 virtual timer PPI 3, which is INTID 19. At 27 the "
        "kernel stops at its first tick"))
    ufs = hw.get("ufs")
    # The tree turns the UFS node on (the vendor MTP tree enables it), but the Mi A2 has
    # no UFS: its storage is eMMC.  Report both facts rather than pretending either way.
    out.append(Delta(
        "ufs", "%#x" % REFERENCE["ufs"],
        "%s (in the tree, absent on the phone)" % fmt(ufs.address if ufs and ufs.present else None),
        "driver",
        "the vendor tree enables a UFS node, but the Mi A2's storage is eMMC: the node "
        "must be treated as absent, and the UFS driver must not be built in"))
    return out


def secure_regions(hw: HardwareMap) -> List[Tuple[str, int, int]]:
    """The reserved regions the secure firmware owns: the kernel must not touch them.

    On this chip they run from the WLAN's MSA guard at 0x85600000 to the cDSP's firmware
    ending at 0x95000000, which is why the port notes give it as one block.

    They are NOT individually contiguous: there is a 0x1D00000 (29 MiB) gap between
    ``removed_regions``, which ends at 0x88F00000, and ``modem_fw_region``, which starts
    at 0x8AC00000.  The span is 0xFA00000 while the regions themselves total 0xDD00000.
    Anything that unmaps this block -- ``mia vm`` does -- has to unmap the whole span,
    including the gap, because the gap is firmware's too and a kernel that writes there
    corrupts something.  Over-unmapping is the safe direction; under-unmapping is not.
    """
    out = []
    for name, address, size in hw.reserved:
        if address >= 0x85000000 and address < 0x96000000:
            out.append((name, address, size))
    return sorted(out, key=lambda r: r[1])
