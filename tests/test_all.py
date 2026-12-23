#!/usr/bin/env python3
"""Tests for the mia toolchain.

Run with ``python3 -m unittest discover -s tests`` or ``make test``.

The fixture is the Mi A2's own device tree, so the assertions are about the real phone
rather than about a synthetic blob.  Two of them are the load-bearing ones:

* ``test_soc_args_match_the_reference_project`` -- the nine values this tool derives from
  the tree must equal the reference project's ``soc.args`` for this phone.  That equality
  is the only evidence anyone has that the reader is right without the phone in hand.
* ``test_vm_faults_on_the_secure_firmware_memory`` -- a shim that writes where the modem
  lives must fault here, because on the phone it would silently corrupt it.
"""

import os
import re
import struct
import sys
import tempfile
import unittest
import uuid

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(REPO, "tools"))

from mia import bootimg as bootimg_mod          # noqa: E402
from mia import fdt as fdt_mod                  # noqa: E402
from mia import gpt as gpt_mod                  # noqa: E402
from mia import img4 as img4_mod                # noqa: E402
from mia import macho as macho_mod              # noqa: E402
from mia import payload as payload_mod          # noqa: E402
from mia import preflight as preflight_mod      # noqa: E402
from mia.preflight import Report                 # noqa: E402
from mia import shim as shim_mod                # noqa: E402
from mia.hwmap import (JASMINE, REFERENCE, boot_args, build_map,  # noqa: E402
                       deltas, secure_regions)
from mia.vm.machine import Machine              # noqa: E402

DTB = os.path.join(REPO, "tests", "fixtures", "jasmine_sprout-vendor.dtb")
SHIM_SRC = os.path.join(REPO, "vm", "shim.S")

# The reference project's soc.args for this phone, as published in
# zeroproj/hakios-jasmine_sprout.
REFERENCE_SOC_ARGS = {
    "soc_ipa_base": 0x147C0000,
    "soc_gsi_base": 0x14784000,
    "soc_smem": 0x86000000,
    "soc_mpss_mem": 0x8AC00000,
    "soc_rsc": 0x778000,
    "soc_apps_smmu": 0x5040000,
    "soc_imem": 0x14600000,
    "soc_ipa_stream": 0x19C0,
    "soc_ipa_stream_uc": 0x19C2,
}


def arm64_kernel(size=64, text_offset=0x9FC00000, image_size=0x400000):
    """A blob that carries the arm64 Linux image magic at offset 56."""
    data = bytearray(size)
    data[56:60] = b"ARMd"
    struct.pack_into("<QQ", data, 8, text_offset, image_size)
    return bytes(data)


# --------------------------------------------------------------------------
class FdtTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        with open(DTB, "rb") as fh:
            cls.blob = fh.read()
        cls.fdt = fdt_mod.Fdt.parse(cls.blob)

    def test_header(self):
        self.assertEqual(cls_magic(self.blob), 0xD00DFEED)

    def test_roundtrip_is_stable(self):
        again = fdt_mod.Fdt.parse(self.fdt.to_bytes())
        self.assertEqual(sum(1 for _ in self.fdt), sum(1 for _ in again))

    def test_roundtrip_preserves_properties(self):
        again = fdt_mod.Fdt.parse(self.fdt.to_bytes())
        for node in self.fdt.root.walk():
            other = again.find(node.path)
            self.assertIsNotNone(other, node.path)
            self.assertEqual(node.props, other.props, node.path)

    def test_root_is_the_first_node(self):
        # A .dtb's first FDT_BEGIN_NODE *is* the root; reading it as a child of a
        # synthetic root puts every real path one level too deep.
        self.assertEqual(self.fdt.root.name, "")
        self.assertIsNotNone(self.fdt.find("/cpus"))
        self.assertIsNotNone(self.fdt.find("/memory"))
        self.assertIsNotNone(self.fdt.find("/reserved-memory"))

    def test_cells_come_from_the_parent(self):
        # The SPMI arbiter declares #address-cells = <2> for its children while its own
        # reg is a list of (u32, u32) pairs.  Reading the node's own value turns
        # 0x0800f000, 0x1000 into one bogus 64-bit address.
        spmi = self.fdt.find("/soc/qcom,spmi@800f000")
        self.assertIsNotNone(spmi)
        tuples = fdt_mod.reg_tuples(spmi)
        self.assertEqual(len(tuples), 5)
        self.assertEqual(tuples[0], (0x0800F000, 0x1000))
        self.assertEqual(tuples[4], (0x0800A000, 0x3000))

    def test_unit_addresses_are_hex(self):
        self.assertEqual(fdt_mod.parse_unit("c0c4000"), 0x0C0C4000)
        self.assertEqual(fdt_mod.parse_unit("0x0c170000"), 0x0C170000)
        self.assertIsNone(fdt_mod.parse_unit("zzz"))

    def test_rejects_a_non_tree(self):
        with self.assertRaises(fdt_mod.FdtError):
            fdt_mod.Fdt.parse(b"not a device tree at all, no sir")


def cls_magic(blob):
    return struct.unpack(">I", blob[:4])[0]


# --------------------------------------------------------------------------
class HardwareMapTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        with open(DTB, "rb") as fh:
            cls.hw = build_map(fdt_mod.Fdt.parse(fh.read()))

    def test_soc_args_match_the_reference_project(self):
        """The nine values must equal the reference project's soc.args exactly."""
        derived = dict(self.hw.soc_args)
        self.assertEqual(derived, REFERENCE_SOC_ARGS)

    def test_msm_id(self):
        self.assertEqual(self.hw.msm_id, 0x13D)          # 317, the SDM660

    def test_cpus(self):
        self.assertEqual(self.hw.cpus, [0, 1, 2, 3, 0x64, 0x65, 0x66, 0x67])

    def test_gic(self):
        self.assertEqual(self.hw.address("gic"), 0x17A00000)
        # one megabyte higher than the reference phone's 0x17a60000
        self.assertEqual(self.hw.address("gic_redist"), 0x17B00000)
        self.assertNotEqual(self.hw.address("gic_redist"), REFERENCE["gic_redist"])

    def test_storage_is_emmc_not_ufs(self):
        self.assertEqual(self.hw.address("sdhc1"), 0x0C0C4000)
        self.assertEqual(self.hw.address("sdhc2"), 0x0C084000)
        # the vendor tree turns the UFS node on; the phone has no UFS
        self.assertTrue(self.hw.get("ufs").present)

    def test_spmi_arbiter_windows(self):
        self.assertEqual(self.hw.address("spmi_arb"), 0x0800F000)
        self.assertEqual(self.hw.address("spmi_arb_cnfg"), 0x0800A000)
        self.assertEqual(self.hw.address("spmi_arb_obs"), 0x09400000)
        self.assertEqual(self.hw.address("spmi_arb_intr"), 0x0A400000)

    def test_glink_not_ipcc(self):
        self.assertTrue(self.hw.get("glink_modem").present)
        self.assertTrue(self.hw.get("rpm_glink").present)
        self.assertFalse(self.hw.get("ipcc").present)
        self.assertFalse(self.hw.get("aoss").present)
        self.assertFalse(self.hw.get("cmd_db").present)

    def test_absent_arguments_are_reported_not_invented(self):
        absent = dict(self.hw.absent)
        for name in ("soc_cmd_db", "soc_ipcc", "soc_aoss"):
            self.assertIn(name, absent)
        self.assertNotIn("soc_ipcc", dict(self.hw.soc_args))

    def test_secure_regions(self):
        regions = secure_regions(self.hw)
        self.assertTrue(regions)
        self.assertEqual(min(a for _, a, _ in regions), 0x85600000)
        self.assertEqual(max(a + s for _, a, s in regions), 0x95000000)

    def test_memory_is_the_placeholder(self):
        self.assertIsNone(self.hw.memory)
        self.assertTrue(any("/memory" in w for w in self.hw.warnings))

    def test_panel_is_not_invented(self):
        # The tree names the interface but not which panel this phone has.
        self.assertEqual(self.hw.panel.get("interface"), "dsi")
        self.assertTrue(self.hw.panel.get("candidates"))
        self.assertTrue(any("panel" in w.lower() for w in self.hw.warnings))

    def test_command_line_fits(self):
        text = boot_args(self.hw)
        self.assertLessEqual(len(text) + 1, 512)
        self.assertIn("cpus=8", text)
        self.assertIn("bootcpu=7", text)
        self.assertIn("soc_smem=0x86000000", text)

    def test_deltas_name_the_real_blockers(self):
        areas = {d.area: d for d in deltas(self.hw)}
        self.assertEqual(areas["gic_redist"].verdict, "value")
        self.assertEqual(areas["storage"].verdict, "driver")
        self.assertEqual(areas["gpu"].verdict, "driver")
        self.assertEqual(areas["timer_intid"].this_phone, "19")


# --------------------------------------------------------------------------
class PayloadTest(unittest.TestCase):
    def test_roundtrip(self):
        payload = payload_mod.build(kernel=b"K" * 1000, ramdisk=b"R" * 64,
                                    cmdline="debug=0x8 serial=3")
        again = payload_mod.Payload.parse(payload.to_bytes())
        self.assertEqual(again.names(), ["kernel", "ramdisk", "cmdline"])
        self.assertEqual(again.get("kernel"), b"K" * 1000)
        self.assertEqual(again.get("cmdline"), b"debug=0x8 serial=3\0")

    def test_magic_is_little_endian(self):
        self.assertEqual(payload_mod.Payload().to_bytes()[:4], b"XNUP")

    def test_rejects_a_non_payload(self):
        with self.assertRaises(ValueError):
            payload_mod.Payload.parse(b"NOPE" + b"\0" * 32)

    def test_entry_names_are_bounded(self):
        with self.assertRaises(ValueError):
            payload_mod.Payload().add("x" * 40, b"")


# --------------------------------------------------------------------------
class BootImageTest(unittest.TestCase):
    def setUp(self):
        self.kernel = arm64_kernel()

    def test_roundtrip_every_version(self):
        for version in (0, 1, 2, 3, 4):
            with self.subTest(version=version):
                image = bootimg_mod.BootImage(kernel=self.kernel, ramdisk=b"dummy",
                                              header_version=version)
                if version == 2:
                    image.dtb = b"D" * 128
                    image.recovery_dtbo = b"T" * 64
                if version == 1:
                    image.recovery_dtbo = b"T" * 64
                parsed = bootimg_mod.BootImage.parse(image.to_bytes())
                self.assertEqual(parsed.header_version, version)
                self.assertEqual(parsed.kernel, self.kernel)
                self.assertEqual(parsed.ramdisk, b"dummy")
                if version == 2:
                    self.assertEqual(parsed.dtb, b"D" * 128)
                    self.assertEqual(parsed.recovery_dtbo, b"T" * 64)

    def test_reference_layout_is_four_bytes_longer(self):
        self.assertEqual(bootimg_mod.REFERENCE_V0_HEADER_SIZE
                         - bootimg_mod.V0_HEADER_SIZE, 4)

    def test_arm64_detection(self):
        self.assertTrue(bootimg_mod.kernel_is_arm64(self.kernel))
        self.assertFalse(bootimg_mod.kernel_is_arm64(b"\0" * 64))

    def test_shim_target(self):
        self.assertEqual(bootimg_mod.shim_target(self.kernel), (0x9FC00000, 0x400000))


# --------------------------------------------------------------------------
class ImgTest(unittest.TestCase):
    def test_img3(self):
        blob = struct.pack(">4I", img4_mod.IMG3_MAGIC, 25, 0x6B726E6C, 9) + b"KERNELDAT"
        image = img4_mod.Img3.parse(blob)
        self.assertEqual(image.type, "krnl")
        self.assertEqual(image.kind, "kernel")
        self.assertEqual(image.data, b"KERNELDAT")

    def test_img4_is_der(self):
        blob = bytes.fromhex("3082") + struct.pack(">H", 6) + bytes.fromhex("020101020102")
        self.assertTrue(img4_mod.is_img4(blob))
        tree = img4_mod.der_tree(blob)
        self.assertEqual(tree[0].tag, 0x30)
        self.assertEqual(len(tree[0].children), 2)

    def test_finds_img3_inside_a_container(self):
        inner = struct.pack(">4I", img4_mod.IMG3_MAGIC, 24, 0x69626F74, 8) + b"IBOOTDAT"
        blob = b"\0" * 64 + inner
        self.assertEqual([i.type for i in img4_mod.find_img3(blob)], ["ibot"])


# --------------------------------------------------------------------------
class MachOTest(unittest.TestCase):
    def _image(self, endian="<"):
        segname = b"__TEXT".ljust(16, b"\0")
        seg = (segname + struct.pack(endian + "QQQ", 0xFFFFF00070004000, 0x400000, 0)
               + struct.pack(endian + "IIIII", 0x400000, 7, 5, 0, 0))
        cmds = (struct.pack(endian + "II", 0x19, 68) + seg
                + struct.pack(endian + "II", 0x1B, 24) + uuid.uuid4().bytes
                + struct.pack(endian + "II", 0x32, 24)
                + struct.pack(endian + "IIII", 2, (16 << 16) | (5 << 8), (16 << 16) | (5 << 8), 0)
                + struct.pack(endian + "II", 0x2C, 20) + struct.pack(endian + "III", 0, 0, 0))
        header = struct.pack(endian + "I7I", 0xFEEDFACF, 0x0100000C, 0x80000002,
                             12, 4, len(cmds), 0, 0)
        return header + cmds

    def test_little_endian_arm64e_kernel(self):
        image = macho_mod.MachO.parse(self._image("<"))
        self.assertTrue(image.is_arm64e)
        self.assertTrue(image.is_kernel)
        self.assertEqual(image.build[1], "iOS")
        self.assertEqual(len(image.segments), 1)
        self.assertEqual(image.segments[0].name, "__TEXT")

    def test_big_endian(self):
        image = macho_mod.MachO.parse(self._image(">"))
        self.assertEqual(image.cpu_type, 0x0100000C)
        self.assertEqual(image.endian, ">")

    def test_rejects_a_non_macho(self):
        with self.assertRaises(ValueError):
            macho_mod.MachO.parse(b"\x00" * 64)


# --------------------------------------------------------------------------
class GptTest(unittest.TestCase):
    def _image(self, names):
        def entry(name, first, last):
            return (uuid.UUID("b0e65050-e9b5-4433-87c0-68b6b72699c7").bytes_le
                    + uuid.uuid4().bytes_le + struct.pack("<QQ", first, last)
                    + struct.pack("<Q", 0)
                    + name.encode("utf-16-le").ljust(72, b"\0"))
        entries = b"".join(entry(n, 2048 + i * 1000, 2048 + i * 1000 + 999)
                           for i, n in enumerate(names))
        header = struct.pack("<8sIIIIQQQQ16sQIII", b"EFI PART", 0x00010000, 92, 0, 0,
                             1, 2, 34, 100000, uuid.uuid4().bytes, 2, len(names), 128, 0)
        return b"\0" * 510 + b"\x55\xaa" + header.ljust(512, b"\0") + \
            entries.ljust(512 * len(names), b"\0")

    def test_slots(self):
        gpt = gpt_mod.Gpt.parse(self._image(["boot_a", "boot_b", "persist", "system_a",
                                             "system_b", "vbmeta_a", "vbmeta_b",
                                             "userdata"]))
        self.assertEqual(gpt.ab_pairs(), ["boot", "system", "vbmeta"])
        self.assertEqual(gpt.by_name("boot_a")[0].slot, "a")
        self.assertEqual(gpt.by_name("persist")[0].slot, None)

    def test_firmware_list(self):
        gpt = gpt_mod.Gpt.parse(self._image(["persist", "modem", "boot_a", "userdata"]))
        names = [n for n, _ in gpt_mod.partitions_for_firmware(gpt)]
        self.assertEqual(names, ["persist", "modem", "boot_a"])

    def test_rejects_a_non_gpt(self):
        with self.assertRaises(ValueError):
            gpt_mod.Gpt.parse(b"\0" * 2048)


# --------------------------------------------------------------------------
class ShimTest(unittest.TestCase):
    def test_assembles(self):
        blob = shim_mod.build(SHIM_SRC)
        self.assertGreater(len(blob), 256)
        self.assertEqual(len(blob) % 4, 0)

    def test_starts_by_saving_the_two_pointers(self):
        blob = shim_mod.build(SHIM_SRC)
        self.assertEqual(blob[:8], bytes.fromhex("f30300aaf40301aa"))  # mov x19,x0; mov x20,x1

    def test_rejects_bad_source(self):
        with self.assertRaises(shim_mod.AssembleError):
            shim_mod.assemble("this is not an instruction")


# --------------------------------------------------------------------------
class VmTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.shim = shim_mod.build(SHIM_SRC)
        with open(DTB, "rb") as fh:
            cls.dtb = fh.read()
        cls.hw = build_map(fdt_mod.Fdt.parse(cls.dtb))
        cls.payload = payload_mod.build(kernel=b"K" * 4096, ramdisk=b"R" * 512,
                                        cmdline=boot_args(cls.hw)).to_bytes()

    def _boot(self, shim=None, payload=None):
        machine = Machine(hw=self.hw)
        machine.load(shim or self.shim, self.dtb, payload or self.payload)
        return machine.run()

    def test_boots_the_shim(self):
        result = self._boot()
        self.assertTrue(result.ok, result.faults)
        self.assertTrue(result.reached_handoff)
        self.assertIn("jasmine_sprout (SDM660)", result.console)
        self.assertIn("device tree   ok", result.console)
        self.assertIn("payload       XNUP", result.console)
        self.assertIn("handoff", result.console)

    def test_memory_map_is_the_phones(self):
        machine = Machine(hw=self.hw)
        bases = {r.name: r.base for r in machine.regions + machine.unmapped}
        self.assertEqual(bases["GICD"], 0x17A00000)
        self.assertEqual(bases["GICR"], 0x17B00000)
        self.assertEqual(bases["BLSP1 UART2 (the console)"], 0x0C170000)
        self.assertEqual(bases["eMMC (SDHC1)"], 0x0C0C4000)

    def test_secure_region_is_left_unmapped(self):
        machine = Machine(hw=self.hw)
        secure = [r for r in machine.unmapped if r.kind == "secure"]
        self.assertEqual(len(secure), 1)
        self.assertEqual(secure[0].base, 0x85600000)
        self.assertEqual(secure[0].end, 0x95000000)

    def test_vm_faults_on_the_secure_firmware_memory(self):
        """The negative test that matters: writing where the modem lives must fail."""
        bad = shim_mod.assemble("""
                movz x1, #0x0000
                movk x1, #0x8560, lsl #16
                movz w0, #0xBEEF
                movk w0, #0xDEAD, lsl #16
                str  w0, [x1]
                movz x1, #0x0004
                movk x1, #0x0C17, lsl #16
                str  w0, [x1]
        """)
        result = self._boot(shim=bad)
        self.assertFalse(result.ok)
        self.assertTrue(any("secure firmware" in f for f in result.faults), result.faults)

    def test_rejects_a_payload_with_a_bad_magic(self):
        result = self._boot(payload=b"XXXX" + self.payload[4:])
        self.assertFalse(result.ok)
        self.assertIn("FATAL: bad magic", result.console)

    def test_rejects_a_tree_with_a_bad_magic(self):
        machine = Machine(hw=self.hw)
        machine.load(self.shim, b"\0" * len(self.dtb), self.payload)
        result = machine.run()
        self.assertFalse(result.ok)
        self.assertIn("FATAL: bad magic", result.console)


# --------------------------------------------------------------------------
class PreflightTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        with open(DTB, "rb") as fh:
            cls.hw = build_map(fdt_mod.Fdt.parse(fh.read()))

    def test_payload_placement_is_an_error_on_this_phone(self):
        report = preflight_mod.check_payload_placement(self.hw, 4096)
        self.assertFalse(report.ok)
        self.assertTrue(any(f.area == "payload placement" for f in report.errors))

    def test_the_reason_is_the_ram_size_not_the_address(self):
        # 0xF0000000 is safe on the reference phone only because it has 12 GiB of RAM;
        # on this 4 GiB phone the same address is the last 16 MiB of the RAM.
        report = Report()
        preflight_mod.check_payload_placement(self.hw, 4096, report=report)
        self.assertFalse(report.ok)
        self.assertIn("4 GiB", report.errors[0].detail)
        self.assertIn("%#x" % REFERENCE["ram_base"], report.errors[0].detail)

    def test_platform_table_flags_the_redistributor(self):
        report = preflight_mod.check_platform_table(self.hw)
        self.assertFalse(report.ok)
        self.assertTrue(any("0x17b00000" in f.message for f in report.errors))

    def test_platform_table_flags_the_timer_intid(self):
        report = preflight_mod.check_platform_table(self.hw)
        self.assertTrue(any("INTID 19" in f.message for f in report.findings))

    def test_secure_memory_is_reported(self):
        report = preflight_mod.check_secure_regions(self.hw, payload_mod.PAYLOAD_BASE, 4096)
        self.assertTrue(any(f.area == "secure memory" and f.severity == "note"
                            for f in report.findings))

    def test_driver_gaps_are_warnings_not_silence(self):
        report = preflight_mod.check_driver_gaps(self.hw)
        areas = {f.area for f in report.findings}
        self.assertIn("driver gap", areas)
        self.assertGreaterEqual(len(report.warnings), 6)

    def test_full_report_has_the_two_known_errors(self):
        report = preflight_mod.preflight(self.hw, payload=b"\0" * 4096)
        self.assertFalse(report.ok)
        self.assertEqual(len(report.errors), 2)


if __name__ == "__main__":
    unittest.main(verbosity=2)


# --------------------------------------------------------------------------
class BoardPackageTest(unittest.TestCase):
    """The board package the common kernel builds from, generated from the tree."""

    @classmethod
    def setUpClass(cls):
        from mia import boardpkg as boardpkg_mod
        cls.tmp = tempfile.mkdtemp()
        cls.paths = boardpkg_mod.generate(DTB, cls.tmp)
        with open(os.path.join(cls.tmp, "soc.dtsi"), encoding="utf-8") as fh:
            cls.soc = fh.read()
        with open(os.path.join(cls.tmp, "board.dts"), encoding="utf-8") as fh:
            cls.board = fh.read()
        with open(DTB, "rb") as fh:
            cls.hw = build_map(fdt_mod.Fdt.parse(fh.read()))

    @classmethod
    def tearDownClass(cls):
        import shutil
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def test_generates_three_files(self):
        self.assertEqual([os.path.basename(p) for p in self.paths],
                         ["board.dts", "soc.dtsi", "README.md"])

    def test_gic_redist_is_this_chips_not_the_reference_phones(self):
        self.assertIn("gic-redist = <0x17b00000>;", self.soc)
        self.assertNotIn("<0x17a60000>", self.soc)

    def test_platform_values_match_the_tree(self):
        report = preflight_mod.check_board_package(self.soc, self.hw)
        self.assertEqual(report.errors, [],
                         [f.message for f in report.errors])
        self.assertTrue(any(f.severity == "ok" and "gic-redist" in f.message
                            for f in report.findings))

    def test_the_reference_value_is_caught(self):
        """The negative test: a package carrying the reference phone's value fails."""
        bad = self.soc.replace("gic-redist = <0x17b00000>;",
                               "gic-redist = <0x17a60000>;")
        report = preflight_mod.check_board_package(bad, self.hw)
        self.assertFalse(report.ok)
        self.assertTrue(any("reference phone" in f.message for f in report.errors))

    def test_io_window_does_not_swallow_the_ram(self):
        # The first version of this generator produced io-size = 0x100000000, because
        # the glink transports and the framebuffer report memory addresses, not MMIO.
        match = re.search(r"io-size\s*=\s*<([^>]+)>", self.soc)
        self.assertIsNotNone(match)
        size = int(match.group(1), 0)
        self.assertLessEqual(size, 0x20000000)
        self.assertGreaterEqual(size, 0x1000000)

    def test_braces_balance(self):
        for text in (self.soc, self.board):
            live = [l for l in text.splitlines() if not l.strip().startswith("//")]
            self.assertEqual(sum(l.count("{") for l in live),
                             sum(l.count("}") for l in live))

    def test_unknown_sections_are_commented_not_guessed(self):
        # The tree does not identify the panel, so display { } must stay commented.
        self.assertIn("// display {", self.soc)
        self.assertNotIn("\tdisplay {", self.soc)
        # Nor does it state the APCS node, so cpufreq { } stays commented.
        self.assertIn("// cpufreq {", self.soc)

    def test_features_is_empty(self):
        # No driver has been seen to work on this board, so none may be listed.
        self.assertIn("features = <>;", self.board)
