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

import contextlib
import io
import os
import re
import shutil
import struct
import subprocess
import sys
import tempfile
import unittest
import uuid

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(REPO, "tools"))

from mia import bootimg as bootimg_mod          # noqa: E402
from mia import cli as cli_mod                  # noqa: E402
from mia import fdt as fdt_mod                  # noqa: E402
from mia import flightlog as flightlog_mod      # noqa: E402
from mia import gpt as gpt_mod                  # noqa: E402
from mia import img4 as img4_mod                # noqa: E402
from mia import macho as macho_mod              # noqa: E402
from mia import payload as payload_mod          # noqa: E402
from mia import preflight as preflight_mod      # noqa: E402
from mia.preflight import Report                 # noqa: E402
from mia import shim as shim_mod                # noqa: E402
from mia.hwmap import (JASMINE, REFERENCE, boot_args, build_map,  # noqa: E402
                       deltas, ram_bank_of, ram_total, secure_regions)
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


def _stores_to_register(text, register, base_low):
    """Every bare ``str w?, [<register>]`` that follows a load of that base address.

    A store with no offset is only interesting when the register it stores through was
    just loaded with an address, and the shim loads addresses as ``movz`` then ``movk``
    with the high half.  So this looks for ``movk <register>, #<base_low>, lsl #16`` and
    reports any offsetless store to that register within the next few instructions.

    It is deliberately a few instructions rather than "the next one": the shim loads a
    constant, then a value, then stores it, and the window has to cover that.
    """
    lines = text.splitlines()
    hits = []
    for index, line in enumerate(lines):
        if "movk     %s, #%s, lsl #16" % (register, base_low) not in line:
            continue
        for follow in lines[index + 1:index + 7]:
            if re.match(r"0x[0-9a-f]+  str      w\d, \[%s\]\s*$" % register, follow):
                hits.append(follow.strip())
    return hits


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

    # ---- the v0-v2 header is AOSP's struct, field by field -------------------
    # An earlier version of bootimg.py packed nine u32 where AOSP has ten, dropping
    # second_addr, which shifted every field after second_size four bytes early.  A
    # bootloader that trusts the header then reads tags_addr as page_size and page_size
    # as header_version.  These tests pin the offsets against the struct in
    # system/core/mkbootimg/include/bootimg/bootimg.h.

    def test_v0_header_size_is_1632(self):
        # 8 + 10*4 + 16 + 512 + 32 + 1024, which is sizeof(boot_img_hdr_v0).
        self.assertEqual(bootimg_mod.V0_HEADER_SIZE, 1632)
        self.assertEqual(bootimg_mod.V1_HEADER_SIZE, 1648)
        self.assertEqual(bootimg_mod.V2_HEADER_SIZE, 1660)

    def test_the_exact_aosp_field_offsets(self):
        image = bootimg_mod.BootImage(kernel=self.kernel, ramdisk=b"dummy",
                                      header_version=2, dtb=b"D" * 128,
                                      recovery_dtbo=b"T" * 64,
                                      second_addr=0x11223344, tags_addr=0x55667788,
                                      page_size=4096, os_version=0x99AABBCC)
        header = image._header_v0(2)
        import struct
        self.assertEqual(header[:8], b"ANDROID!")
        self.assertEqual(struct.unpack_from("<I", header, 8)[0], len(self.kernel))
        self.assertEqual(struct.unpack_from("<I", header, 16)[0], len(b"dummy"))
        self.assertEqual(struct.unpack_from("<I", header, 24)[0], 0)
        # The field that used to be missing.
        self.assertEqual(struct.unpack_from("<I", header, 28)[0], 0x11223344)
        self.assertEqual(struct.unpack_from("<I", header, 32)[0], 0x55667788)
        self.assertEqual(struct.unpack_from("<I", header, 36)[0], 4096)
        self.assertEqual(struct.unpack_from("<I", header, 40)[0], 2)
        self.assertEqual(struct.unpack_from("<I", header, 44)[0], 0x99AABBCC)
        # ...and everything after them, which is what the missing field corrupted.
        self.assertEqual(struct.unpack_from("<I", header, 1644)[0], 1660)
        self.assertEqual(struct.unpack_from("<I", header, 1648)[0], 128)
        self.assertEqual(len(header), 1660)

    def test_header_size_field_is_1648_for_v1_and_1660_for_v2(self):
        import struct
        v1 = bootimg_mod.BootImage(kernel=self.kernel, ramdisk=b"d",
                                   header_version=1)._header_v0(1)
        self.assertEqual(struct.unpack_from("<I", v1, 1644)[0], 1648)
        self.assertEqual(len(v1), 1648)
        v2 = bootimg_mod.BootImage(kernel=self.kernel, ramdisk=b"d",
                                   header_version=2, dtb=b"D" * 8)._header_v0(2)
        self.assertEqual(struct.unpack_from("<I", v2, 1644)[0], 1660)
        self.assertEqual(len(v2), 1660)

    def test_the_sha1_is_aosps_update_sha(self):
        """id[8] is kernel, ramdisk, second, then dtbo (v1+) and dtb (v2+), each followed
        by its size as a u32 -- exactly mkbootimg.py's update_sha()."""
        import hashlib
        import struct
        kernel, ramdisk, second = self.kernel, b"dummy", b""
        dtbo, dtb = b"T" * 64, b"D" * 128
        image = bootimg_mod.BootImage(kernel=kernel, ramdisk=ramdisk, second=second,
                                      header_version=2, dtb=dtb, recovery_dtbo=dtbo)
        header = image._header_v0(2)
        got = header[576:576 + 32]

        sha = hashlib.sha1()
        for part in (kernel, ramdisk, second):
            sha.update(part)
            sha.update(struct.pack("<I", len(part)))
        sha.update(dtbo)
        sha.update(struct.pack("<I", len(dtbo)))
        sha.update(dtb)
        sha.update(struct.pack("<I", len(dtb)))
        # AOSP writes pack('32s', sha.digest()), so the 20-byte digest is zero-padded.
        self.assertEqual(got, sha.digest().ljust(32, b"\0"))

        # A v0 image must NOT fold in the dtb, or a v0 and a v2 of the same payload
        # would collide in the digest while describing different images.
        v0 = bootimg_mod.BootImage(kernel=kernel, ramdisk=ramdisk,
                                   header_version=0, dtb=dtb)._header_v0(0)
        self.assertNotEqual(v0[576:576 + 32], got)

    def test_second_addr_survives_a_roundtrip(self):
        image = bootimg_mod.BootImage(kernel=self.kernel, ramdisk=b"dummy",
                                      header_version=2, dtb=b"D" * 8,
                                      second_addr=0x80F00000, tags_addr=0x80000100,
                                      page_size=4096, os_version=0x01020304)
        parsed = bootimg_mod.BootImage.parse(image.to_bytes())
        self.assertEqual(parsed.second_addr, 0x80F00000)
        self.assertEqual(parsed.tags_addr, 0x80000100)
        self.assertEqual(parsed.page_size, 4096)
        self.assertEqual(parsed.os_version, 0x01020304)
        self.assertEqual(parsed.header_size, 1660)

    def test_arm64_detection(self):
        self.assertTrue(bootimg_mod.kernel_is_arm64(self.kernel))
        self.assertFalse(bootimg_mod.kernel_is_arm64(b"\0" * 64))

    def test_shim_target(self):
        self.assertEqual(bootimg_mod.shim_target(self.kernel), (0x9FC00000, 0x400000))


# --------------------------------------------------------------------------
class LiveFactsTest(unittest.TestCase):
    """The facts read off the phone itself, not out of the fixture tree.

    The fixture tree is jasmine-q-oss (kernel 4.4.192). The phone as it runs is Ubuntu
    Touch / Halium 9 on 4.4.250-Xiaomi_SDM660-LA.UM.8.2.r1-06200+, and its live tree
    differs. These tests pin the live values, and pin the arithmetic that follows from
    them, because a wrong RAM top is the kind of mistake that only shows up on hardware.
    """

    def test_the_ram_is_two_banks_and_the_top_is_absent(self):
        banks = JASMINE["ram_banks"]
        self.assertEqual(len(banks), 2)
        self.assertEqual(banks[0], (0x80000000, 0x80000000))
        self.assertEqual(banks[1], (0x100000000, 0x7E4C0000))
        # The banks are contiguous.
        self.assertEqual(banks[0][0] + banks[0][1], banks[1][0])
        # ...and they add up to the recorded total, which ends where the live tree says.
        self.assertEqual(sum(size for _, size in banks), JASMINE["ram_size"])
        self.assertEqual(banks[1][0] + banks[1][1], JASMINE["ram_end"])
        self.assertEqual(JASMINE["ram_end"], 0x17E4C0000)

    def test_the_top_27_25_mib_is_absent(self):
        # A nominal 4 GiB window from 0x80000000 would end at 0x180000000. It does not.
        nominal = 0x80000000 + 0x100000000
        self.assertEqual(nominal, 0x180000000)
        self.assertGreater(nominal, JASMINE["ram_end"])
        self.assertEqual(nominal - JASMINE["ram_end"], 0x1B40000)
        self.assertEqual((nominal - JASMINE["ram_end"]) / (1 << 20), 27.25)

    def test_the_total_is_not_a_round_number_of_gib(self):
        # "ram_size >> 30" would print 3 GiB here, hiding a whole gigabyte.  The helper
        # has to say MiB when the total is not a whole number of GiB.
        self.assertEqual(JASMINE["ram_size"], 0xFE4C0000)
        self.assertEqual(ram_total(), "4068.75 MiB")
        self.assertNotEqual(ram_total(), "%d GiB" % (JASMINE["ram_size"] >> 30))

    def test_memtotal_is_less_than_the_total(self):
        # 3819400 kB is what the kernel counts; the difference is firmware and carve-outs.
        self.assertEqual(JASMINE["mem_total_kb"], 3819400)
        self.assertLess(JASMINE["mem_total_kb"] * 1024, JASMINE["ram_size"])

    def test_the_payload_is_in_the_first_bank(self):
        bank = ram_bank_of(0xF0000000)
        self.assertEqual(bank, (0x80000000, 0x80000000))
        # The second bank is reachable and is 64-bit.
        self.assertEqual(ram_bank_of(0x110000000), (0x100000000, 0x7E4C0000))
        # Past the top of the RAM there is no bank at all.
        self.assertIsNone(ram_bank_of(0x17E4C0000))
        self.assertIsNone(ram_bank_of(0x80000000 - 1))

    def test_the_panel_is_named_by_the_live_tree(self):
        # The fixture tree offers 28 candidates and no way to choose.  The live tree
        # names exactly one, and it is a video-mode panel.
        self.assertEqual(JASMINE["panel"], "qcom,mdss_dsi_nt36672_jdi_fhd_video")
        self.assertEqual(JASMINE["panel_mode"], "video")
        self.assertIn("dsi", JASMINE["panel"])

    def test_the_live_cmdline_confirms_what_the_repo_already_drives(self):
        cmdline = JASMINE["cmdline"]
        # The console address this repository drives, named by the driver that uses it.
        self.assertEqual(cmdline["earlycon"], "msm_serial_dm,0xc170000")
        self.assertEqual(cmdline["androidboot.console"], "ttyMSM0")
        # Storage and USB, at the addresses the tree already gives.
        self.assertEqual(cmdline["androidboot.bootdevice"], "c0c4000.sdhci")
        self.assertEqual(cmdline["androidboot.usbcontroller"], "a800000.dwc3")
        self.assertEqual(cmdline["androidboot.fpsensor"], "gdx")
        # Variant and boot state.
        self.assertEqual(cmdline["hwc"], "India")
        self.assertEqual(cmdline["hwversion"], "2.11.0")
        self.assertEqual(cmdline["hwlevel"], "MP")
        self.assertEqual(cmdline["slot_suffix"], "_a")
        self.assertEqual(cmdline["verifiedbootstate"], "orange")

    def test_the_secure_regions_match_the_live_tree(self):
        # Seven regions spanning 0x85600000-0x95000000 -- the block the VM leaves unmapped
        # on purpose.
        with open(DTB, "rb") as fh:
            hw = build_map(fdt_mod.Fdt.parse(fh.read()))
        regions = secure_regions(hw)
        self.assertEqual(len(regions), 7)
        self.assertEqual(min(a for _, a, _ in regions), 0x85600000)
        self.assertEqual(max(a + s for _, a, s in regions), 0x95000000)

    def test_the_secure_regions_are_not_individually_contiguous(self):
        """There is a 29 MiB gap inside the block, and the VM must unmap the whole span.

        ``removed_regions`` ends at 0x88F00000 and ``modem_fw_region`` starts at
        0x8AC00000.  The span is 0xFA00000 while the regions total 0xDD00000.  A VM that
        unmapped only the regions would leave the gap writable, and a kernel that wrote
        there would corrupt firmware it was never told about.
        """
        with open(DTB, "rb") as fh:
            hw = build_map(fdt_mod.Fdt.parse(fh.read()))
        regions = secure_regions(hw)
        span = max(a + s for _, a, s in regions) - min(a for _, a, _ in regions)
        self.assertEqual(span, 0xFA00000)
        self.assertEqual(sum(s for _, _, s in regions), 0xDD00000)
        self.assertLess(sum(s for _, _, s in regions), span)

        gaps = []
        previous_end = None
        for _name, address, size in regions:
            if previous_end is not None and address > previous_end:
                gaps.append((previous_end, address))
            previous_end = address + size
        self.assertEqual(gaps, [(0x88F00000, 0x8AC00000)])
        self.assertEqual(gaps[0][1] - gaps[0][0], 0x1D00000)

        # And the VM leaves the whole span unmapped, gap included.
        machine = Machine(hw=hw)
        secure = [r for r in machine.unmapped if r.kind == "secure"]
        self.assertEqual(len(secure), 1)
        self.assertEqual(secure[0].base, 0x85600000)
        self.assertEqual(secure[0].end, 0x95000000)

    def test_the_splash_region_matches_the_live_tree(self):
        with open(DTB, "rb") as fh:
            hw = build_map(fdt_mod.Fdt.parse(fh.read()))
        splash = [r for r in hw.reserved if r[0] == "splash_region"]
        self.assertEqual(len(splash), 1)
        self.assertEqual(splash[0][1], 0x9D400000)
        self.assertEqual(splash[0][2], 0x02400000)

    def test_the_two_extra_reserved_nodes_are_recorded_with_their_difference(self):
        live = JASMINE["live_reserved"]
        fixture = JASMINE["fixture_reserved"]
        self.assertEqual(live["pstore_reserve_mem_region"], (0xA0000000, 0x00400000))
        self.assertEqual(live["dfps_data_mem"], (0x9F8FF000, 0x1000))
        # The fixture says something different for dfps_data_mem, and the live node is
        # named for a third address.  All three are recorded rather than reconciled.
        self.assertNotEqual(live["dfps_data_mem"], fixture["dfps_data_mem"])
        self.assertEqual(fixture["dfps_data_mem"], (0x9F800000, 0x1000))


# --------------------------------------------------------------------------
class ProvenBootImageTest(unittest.TestCase):
    """The boot image that actually lit up the Mi A2's screen.

    On 2026-12-23 the header of the phone's own ``/dev/disk/by-partlabel/boot_a`` was
    read off the device and ``out/boot.img`` was rebuilt to match it.  That image, and
    only that recipe, produced a bright green bar on the real LCD through
    ``fastboot boot`` -- with nothing flashed to storage.

    So these are not arbitrary choices; they are the ones that are known to work, and
    this test fails if the recipe drifts.
    """

    # The real boot_a header, as read from the phone.
    REAL_BOOT_A = {
        "header_version": 0,
        "base": 0x00000000,
        "kernel_addr": 0x00008000,
        "ramdisk_addr": 0x01000000,
        "second_addr": 0x00F00000,
        "tags_addr": 0x00000100,
        "page_size": 4096,
        "os_version": 0x1200012C,
    }

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp()
        cls.out = os.path.join(cls.tmp, "boot.img")
        cls.dtb = DTB
        cls.ramdisk = os.path.join(REPO, "tests", "fixtures", "noop-ramdisk.bin")
        cls.shim = shim_mod.build(SHIM_SRC)
        cls.kernel = os.path.join(cls.tmp, "bootshim.bin")
        with open(cls.kernel, "wb") as fh:
            fh.write(cls.shim)
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            cls.rc = cli_mod.main([
                "bootimg", "-o", cls.out,
                "--kernel", cls.kernel, "--dtb", cls.dtb,
                "--header-version", "0",
                "--base", "0", "--page-size", "4096",
                "--os-version", "0x1200012C",
                "--gzip-kernel", "--append-dtb",
                "--ramdisk", cls.ramdisk,
                "--cmdline", "debug=0x8 serial=3",
            ])
        with open(cls.out, "rb") as fh:
            cls.blob = fh.read()

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def test_it_builds(self):
        self.assertEqual(self.rc, 0)

    def test_the_header_matches_the_real_boot_a(self):
        import struct
        got = dict(zip(
            ("kernel_size", "kernel_addr", "ramdisk_size", "ramdisk_addr",
             "second_size", "second_addr", "tags_addr", "page_size",
             "header_version", "os_version"),
            struct.unpack_from("<10I", self.blob, 8)))
        for field, expected in (("header_version", 0), ("page_size", 4096),
                                ("kernel_addr", 0x00008000),
                                ("ramdisk_addr", 0x01000000),
                                ("second_addr", 0x00F00000),
                                ("tags_addr", 0x00000100),
                                ("os_version", 0x1200012C)):
            self.assertEqual(got[field], expected, field)

    def test_the_kernel_is_gzip_of_the_shim_plus_the_tree(self):
        """Image.gz-dtb: the gzip stream first, then the device tree appended.

        header_version 0 has no dtb_size/dtb_addr, so the tree has to travel inside the
        kernel image -- which is why the size is the gzip stream plus the DTB.
        """
        import gzip
        import struct
        kernel_size = struct.unpack_from("<I", self.blob, 8)[0]
        page = struct.unpack_from("<I", self.blob, 36)[0]
        kernel = self.blob[page:page + kernel_size]
        self.assertEqual(kernel[:2], b"\x1f\x8b", "the kernel must be a gzip stream")
        # The gzip stream ends where the DTB's big-endian magic begins.
        marker = kernel.find(b"\xd0\x0d\xfe\xed")
        self.assertGreater(marker, 0, "no device tree appended to the gzip stream")
        self.assertEqual(gzip.decompress(kernel[:marker]), self.shim)
        with open(self.dtb, "rb") as fh:
            self.assertEqual(kernel[marker:], fh.read())

    def test_the_ramdisk_is_the_non_empty_placeholder(self):
        import struct
        ramdisk_size = struct.unpack_from("<I", self.blob, 16)[0]
        page = struct.unpack_from("<I", self.blob, 36)[0]
        kernel_size = struct.unpack_from("<I", self.blob, 8)[0]
        at = page + kernel_size + (-kernel_size % page)
        self.assertEqual(self.blob[at:at + ramdisk_size], b"noop\n")
        self.assertGreater(ramdisk_size, 0,
                           "ABL refuses an image with an empty ramdisk")

    def test_the_image_is_reproducible(self):
        """gzip carries a timestamp; mtime=0 is what makes two builds byte-identical."""
        import hashlib
        other = os.path.join(self.tmp, "boot2.img")
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = cli_mod.main([
                "bootimg", "-o", other,
                "--kernel", self.kernel, "--dtb", self.dtb,
                "--header-version", "0",
                "--base", "0", "--page-size", "4096",
                "--os-version", "0x1200012C",
                "--gzip-kernel", "--append-dtb",
                "--ramdisk", self.ramdisk,
                "--cmdline", "debug=0x8 serial=3",
            ])
        self.assertEqual(rc, 0)
        with open(other, "rb") as fh:
            self.assertEqual(hashlib.sha256(fh.read()).hexdigest(),
                             hashlib.sha256(self.blob).hexdigest())


# --------------------------------------------------------------------------
class InspectTest(unittest.TestCase):
    """``mia inspect`` has to recognise the images this project actually produces.

    It used to test ``data[:4] == b"ANDROID!"`` -- four bytes against eight -- which is
    never true, so a boot image reported itself as "unrecognised" while printing
    "ANDROID!" as its first bytes.
    """

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp()
        cls.path = os.path.join(cls.tmp, "boot.img")
        image = bootimg_mod.BootImage(kernel=arm64_kernel(), ramdisk=b"dummy",
                                      header_version=2, dtb=b"D" * 128,
                                      cmdline="debug=0x8 serial=3", page_size=4096)
        with open(cls.path, "wb") as fh:
            fh.write(image.to_bytes())

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def _inspect(self, path):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = cli_mod.main(["inspect", path])
        return rc, buf.getvalue()

    def test_it_recognises_an_android_boot_image(self):
        rc, out = self._inspect(self.path)
        self.assertEqual(rc, 0)
        self.assertIn("Android boot image", out)
        self.assertNotIn("unrecognised", out)

    def test_it_reports_the_header_and_the_parts(self):
        _rc, out = self._inspect(self.path)
        self.assertIn("header version 2", out)
        self.assertIn("page size 4096", out)
        self.assertIn("kernel", out)
        self.assertIn("ramdisk", out)
        self.assertIn("dtb", out)
        self.assertIn("cmdline       debug=0x8 serial=3", out)

    def test_it_still_recognises_the_other_kinds(self):
        # The magic check must not have been widened so far that it swallows anything.
        for blob, expected in ((b"XNUP" + b"\0" * 64, "XNUP payload"),
                               (b"\xcf\xfa\xed\xfe" + b"\0" * 64, "Mach-O"),
                               (b"\x00" * 64, "unrecognised")):
            path = os.path.join(self.tmp, "blob.bin")
            with open(path, "wb") as fh:
                fh.write(blob)
            _rc, out = self._inspect(path)
            self.assertIn(expected, out, blob[:8])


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
        # The code is at text_offset, not at the image base: the first 64 bytes are the
        # arm64 Linux Image header.
        blob = shim_mod.build(SHIM_SRC)
        at, _size = bootimg_mod.shim_target(blob)
        self.assertEqual(blob[at:at + 8], bytes.fromhex("f30300aaf40301aa"))

    def test_carries_an_arm64_image_header(self):
        # Without this the image is a flat binary that only a loader already told its
        # address can run -- which is what a boot image must not depend on.
        blob = shim_mod.build(SHIM_SRC)
        self.assertTrue(bootimg_mod.kernel_is_arm64(blob))
        self.assertEqual(blob[56:60], b"ARMd")
        at, size = bootimg_mod.shim_target(blob)
        self.assertEqual(at, 0x40)
        self.assertEqual(size, len(blob))
        # code0 branches over the header, so entering at the image base also works.
        self.assertEqual(int.from_bytes(blob[0:4], "little"), 0x14000010)

    def test_the_vm_enters_at_text_offset(self):
        from mia.vm.machine import Machine
        blob = shim_mod.build(SHIM_SRC)
        machine = Machine()
        self.assertEqual(machine.entry(blob), Machine.SHIM_BASE + 0x40)

    def test_a_flat_binary_is_entered_at_its_base(self):
        from mia.vm.machine import Machine
        machine = Machine()
        self.assertEqual(machine.entry(b"\x00" * 64), Machine.SHIM_BASE)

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

    # ---- the console is an MSM UARTDM, not a PL011 -------------------------
    # The device tree calls this node qcom,msm-uartdm-v1.4, whose transmit FIFO is at
    # 0x70 and which counts characters through NCF_TX.  The old shim wrote the character
    # straight to the base address, which on a real UARTDM is MSM_UART_MR1 -- a mode
    # register.  These tests pin both halves of that down.

    def test_the_device_tree_says_uartdm(self):
        # The register offsets the shim uses are only right if the tree really does
        # describe a UARTDM, so the test asserts the node rather than trusting the code.
        from mia import fdt as fdt_mod
        tree = fdt_mod.Fdt.parse(self.dtb)
        node = tree.find("/soc/serial@0c170000")
        self.assertIsNotNone(node, "the console node the shim targets is missing")
        self.assertIn("qcom,msm-uartdm-v1.4", node.stringlist("compatible"))
        self.assertEqual(node.u32("reg", 0), 0x0C170000)
        self.assertEqual(node.u32("reg", 1), 0x1000)
        self.assertEqual(node.string("status"), "ok")

    def test_the_pl011_base_offset_prints_nothing(self):
        """The negative test: a PL011-style write at the base emits no console output."""
        pl011_style = shim_mod.assemble("""
                movz x1, #0x0000
                movk x1, #0x0C17, lsl #16         // x1 = 0x0c170000, the base
                movz w0, #0x41                    // 'A'
                str  w0, [x1]                     // the old shortcut: no offset
                movz x1, #0x0004
                movk x1, #0x0C17, lsl #16
                str  w0, [x1]                     // stop the VM
        """)
        result = self._boot(shim=pl011_style)
        self.assertEqual(result.console, "", "a base-address write must not print")
        self.assertTrue(any("not a modeled UARTDM register" in f for f in result.faults),
                        result.faults)

    def test_the_model_reports_a_base_address_write(self):
        from mia.vm.machine import Console
        console = Console()
        console.write(Console.BASE, 0x41)
        self.assertEqual(console.text, "")
        self.assertTrue(any("not a modeled UARTDM register" in w for w in
                            console.unknown_writes), console.unknown_writes)

    def test_a_character_needs_the_whole_sequence(self):
        """Each step is required: PIO mode, TX enabled, NCF_TX, then the FIFO write."""
        from mia.vm.machine import Console
        base = Console.BASE

        # With the transmitter off, a FIFO write is refused outright.
        console = Console()
        console.write(base + Console.TF, 0x41)
        self.assertEqual(console.text, "")
        self.assertTrue(any("transmitter disabled" in w for w in console.unknown_writes),
                        console.unknown_writes)

        # Transmitter on but no character count: still nothing.
        console = Console()
        console.write(base + Console.CR, Console.CR_TX_EN)
        console.write(base + Console.TF, 0x41)
        self.assertEqual(console.text, "")
        self.assertTrue(any("NCF_TX" in w for w in console.unknown_writes),
                        console.unknown_writes)

        # The whole sequence: one character.  UARTDM_DMEN stays 0 -- PIO mode.
        console = Console()
        console.write(base + Console.DMEN, 0)
        console.write(base + Console.CR, Console.CR_TX_EN)
        console.write(base + Console.NCF_TX, 1)
        console.write(base + Console.TF, 0x41)
        self.assertEqual(console.text, "A")
        self.assertEqual(console.unknown_writes, [])

    def test_dma_mode_is_refused_because_putc_is_the_pio_path(self):
        """UARTDM_DMEN bit 0 is TX DMA.  putc() polls the FIFO, so DM mode must be off.

        Mainline's early console for qcom,msm-uartdm writes 0 to this register
        ("Disable DM / single-character modes"), and so does msm_reset().  A shim that set
        it would switch the transmitter to DMA and reconfigure a live ABL/UEFI console.
        """
        from mia.vm.machine import Console
        base = Console.BASE

        for bit, name in ((Console.DMEN_TX_DMA, "UARTDM_DMEN_TX_DM_ENABLE"),
                          (Console.DMEN_TX_BAM, "UARTDM_DMEN_TX_BAM_ENABLE")):
            console = Console()
            console.write(base + Console.DMEN, bit)
            console.write(base + Console.CR, Console.CR_TX_EN)
            console.write(base + Console.NCF_TX, 1)
            console.write(base + Console.TF, 0x41)
            self.assertEqual(console.text, "", name)
            self.assertTrue(any("DMA" in w for w in console.unknown_writes),
                            (name, console.unknown_writes))
            self.assertFalse(console.transmitting)

        # Bit 0 is the one that matters for TX, and it is exactly BIT(0).
        self.assertEqual(Console.DMEN_TX_DMA, 0x1)
        self.assertEqual(Console.DMEN_TX_BAM, 0x4)

    def test_console_init_leaves_dma_off(self):
        """The shim must write 0 to UARTDM_DMEN, as mainline's earlycon does."""
        from mia.vm.machine import Machine
        machine = Machine(hw=self.hw)
        machine.load(self.shim, self.dtb, self.payload)
        machine.run()
        self.assertEqual(machine.console.dmen, 0,
                         "console_init must leave UARTDM_DMEN at 0 (PIO), not enable TX DMA")
        self.assertTrue(machine.console.transmitting)

    def test_the_shim_writes_zero_to_dmen(self):
        """Statically: the value stored at 0x3C is 0, not 1."""
        blob = shim_mod.build(SHIM_SRC)
        text = shim_mod.disassemble(blob)
        self.assertRegex(
            text, r"mov\s+w1, #0\n0x[0-9a-f]+\s+str\s+w1, \[x0, #0x3c\]",
            "console_init must write 0 to UARTDM_DMEN")

    def test_an_unmodeled_uart_write_makes_the_run_fail(self):
        """A shim that reaches handoff but pokes an unmodeled UART offset is not ok.

        MachineResult.ok has to consider the console's complaints, not just the faults
        collected by the CPU hooks: otherwise a driver writing a register this model does
        not implement would be reported as a clean handoff.
        """
        from mia.vm.machine import Machine
        stray = shim_mod.assemble("""
                movz x1, #0
                movk x1, #0x0C17, lsl #16
                mov  w0, #4
                str  w0, [x1, #0x10]         // MSM_UART_CR = TX_ENABLE, as console_init does
                adrp x0, msg
                add  x0, x0, :lo12:msg
                bl   puts
                movz x1, #0x0200
                movk x1, #0x0C17, lsl #16     // x1 = 0x0c170200, inside the UART window
                mov  w0, #0x41
                str  w0, [x1]                 // not a modeled UARTDM register
                movz x1, #0x0004
                movk x1, #0x0C17, lsl #16
                str  w0, [x1]                 // stop the VM
        puts:
                stp  x29, x30, [sp, #-16]!
                mov  x29, sp
                stp  x19, x20, [sp, #-16]!
                mov  x19, x0
        puts_loop:
                ldrb w0, [x19], #1
                cbz  x0, puts_done
                bl   putc
                b    puts_loop
        puts_done:
                ldp  x19, x20, [sp], #16
                ldp  x29, x30, [sp], #16
                ret
        putc:
                stp  x29, x30, [sp, #-16]!
                mov  x29, sp
                movz x1, #0
                movk x1, #0x0C17, lsl #16
                mov  w2, #1
                str  w2, [x1, #0x40]
                str  w0, [x1, #0x70]
                ldp  x29, x30, [sp], #16
                ret
        msg:    .asciz "handoff\n"
        """)
        machine = Machine(hw=self.hw)
        machine.load(stray, self.dtb, self.payload)
        result = machine.run()
        self.assertIn("handoff", result.console, "the shim really did reach its handoff")
        self.assertTrue(result.reached_handoff)
        self.assertFalse(result.ok, "an unmodeled UART write must fail the run")
        # The run is otherwise clean: no CPU fault, no secure-memory hit.
        self.assertFalse(any("secure firmware" in f for f in result.faults), result.faults)
        self.assertFalse(any("unmapped" in f for f in result.faults), result.faults)
        self.assertTrue(any("not a modeled UARTDM register" in f for f in result.faults),
                        result.faults)

    def test_the_status_register_is_readable(self):
        from mia.vm.machine import Console
        console = Console()
        status = console.read(Console.BASE + Console.SR, 4)
        self.assertEqual(status, Console.SR_TXRDY | Console.SR_TXEMT)
        self.assertEqual(console.read(Console.BASE + Console.NCF_TX, 4), 0)

    def test_the_shim_uses_the_uartdm_offsets(self):
        """The assembled shim must address 0x70 and 0x40, not the base, for output."""
        blob = shim_mod.build(SHIM_SRC)
        text = shim_mod.disassemble(blob)
        self.assertIn("[x1, #0x70]", text, "the shim must write UARTDM_TF at 0x70")
        self.assertIn("[x1, #0x40]", text, "the shim must write UARTDM_NCF_TX at 0x40")
        self.assertIn("[x1, #8]", text, "the shim must read MSM_UART_SR at 0x08")
        # The only store that can reach the UART base is the halt word at 0x0c170004; the
        # character itself must go through the 0x70 FIFO.  This follows the register
        # rather than counting text: the flight recorder stores to data labels with a
        # bare `str w0, [x2]`, and a text pattern cannot tell that from a UART write.
        hits = _stores_to_register(text, "x1", "0xc17")
        self.assertEqual(len(hits), 1, hits)
        self.assertIn("str      w0, [x1]", hits[0])

    def test_a_store_to_a_data_label_is_not_flagged_as_a_uart_write(self):
        """The guard above must not fire on the flight recorder's stores to labels.

        The old version of this check counted `str w0, [x1]` in the disassembly, which
        worked until the shim grew a second bare store -- to a data label, not to the
        UART.  A test that breaks on correct code is worse than no test, because the next
        person "fixes" it by weakening the real check.  So the recorder's stores are
        asserted to be found as pstore stores and NOT as UART stores.
        """
        blob = shim_mod.build(SHIM_SRC)
        text = shim_mod.disassemble(blob)
        pstore_stores = _stores_to_register(text, "x2", "0xa000")
        self.assertTrue(pstore_stores,
                        "the flight record is stored through x2, the pstore base")
        uart_stores = _stores_to_register(text, "x1", "0xc17")
        self.assertEqual(len(uart_stores), 1, uart_stores)
        self.assertNotIn("str      w0, [x2]", uart_stores)

    # ---- the splash framebuffer: proof of life without a UART ----------------
    # The phone's display is the one thing a bring-up can prove with no cable.  The tree
    # reserves /reserved-memory/splash_region@9d400000, reg = <0x9d400000 0x02400000>,
    # label "cont_splash_mem"; the shim paints the first 2 MiB of it before it touches
    # the UART at all.

    def test_the_splash_region_is_a_region_of_its_own(self):
        from mia.vm.machine import Framebuffer
        machine = Machine(hw=self.hw)
        fb = [r for r in machine.regions if r.kind == "framebuffer"]
        self.assertEqual(len(fb), 1)
        self.assertEqual(fb[0].base, Framebuffer.BASE)
        self.assertEqual(fb[0].size, Framebuffer.SIZE)
        # The secure firmware's block is still unmapped, and still faults.
        secure = [r for r in machine.unmapped if r.kind == "secure"]
        self.assertEqual(len(secure), 1)
        self.assertEqual(secure[0].base, 0x85600000)
        self.assertEqual(secure[0].end, 0x95000000)

    def test_the_shim_paints_the_splash_framebuffer(self):
        from mia.vm.machine import Framebuffer
        machine = Machine(hw=self.hw)
        machine.load(self.shim, self.dtb, self.payload)
        result = machine.run()
        self.assertTrue(result.ok, result.faults)
        fb = machine.framebuffer
        self.assertGreater(fb.nonzero, 0, "the shim painted nothing")
        self.assertEqual(fb.nonzero, fb.words, "every painted word must be non-zero")
        self.assertEqual(fb.first, Framebuffer.BASE)
        self.assertEqual(fb.last, Framebuffer.BASE + Framebuffer.PAINT_SIZE - 4)
        self.assertEqual(fb.outside_paint, [])
        # The band is exactly PAINT_SIZE bytes, and the region is not overrun.
        self.assertEqual(fb.last - fb.first + 4, Framebuffer.PAINT_SIZE)

    def test_the_painted_band_is_the_pattern_and_stops_where_it_should(self):
        machine = Machine(hw=self.hw)
        machine.load(self.shim, self.dtb, self.payload)
        machine.run()
        base = 0x9D400000
        for offset in (0, 4, 0x1000, 0x100000, 0x1FFFFC):
            value = int.from_bytes(machine.uc.mem_read(base + offset, 4), "little")
            self.assertEqual(value, 0xFF00FF00, "offset %#x" % offset)
        # Nothing past the band: the shim must not run off the end of what it painted.
        self.assertEqual(
            int.from_bytes(machine.uc.mem_read(base + 0x200000, 4), "little"), 0)
        self.assertEqual(
            int.from_bytes(machine.uc.mem_read(0x9F7FFFFC, 4), "little"), 0)

    def test_no_write_leaves_the_splash_region(self):
        from mia.vm.machine import Framebuffer
        machine = Machine(hw=self.hw)
        machine.load(self.shim, self.dtb, self.payload)
        result = machine.run()
        self.assertTrue(result.ok, result.faults)
        for address, _value in machine.framebuffer.writes:
            self.assertTrue(Framebuffer.BASE <= address < Framebuffer.BASE + Framebuffer.SIZE,
                            "write at %#x is outside the reserved region" % address)
        # And the shim never wrote the secure firmware's block, which would have faulted.
        self.assertFalse(any("secure firmware" in f for f in result.faults), result.faults)

    def test_the_screen_lights_up_even_with_a_dead_uart(self):
        """The point of painting first: no UART, no cable, and the screen still proves it ran."""
        from mia.vm.machine import Framebuffer
        machine = Machine(hw=self.hw)
        machine.console.stall = True          # the UART never reports ready
        machine.load(self.shim, self.dtb, self.payload)
        result = machine.run()
        # The shim must not hang: it has to reach its halt line.
        self.assertTrue(machine.console.halted, "the shim wedged on a dead UART")
        self.assertEqual(machine.framebuffer.nonzero, Framebuffer.PAINT_SIZE // 4)
        self.assertGreater(machine.framebuffer.nonzero, 0)
        # With no console, the handoff cannot be confirmed over the console -- and the
        # run is honest about that rather than claiming success.
        self.assertFalse(result.reached_handoff)
        self.assertFalse(result.ok)

    def test_rejects_a_tree_with_a_bad_magic(self):
        machine = Machine(hw=self.hw)
        machine.load(self.shim, b"\0" * len(self.dtb), self.payload)
        result = machine.run()
        self.assertFalse(result.ok)
        self.assertIn("FATAL: bad magic", result.console)


# --------------------------------------------------------------------------
# --------------------------------------------------------------------------
class FlightLogTest(unittest.TestCase):
    """The flight record: the one channel a bring-up has without a UART cable.

    The shim writes a 128-byte record into the phone's pstore at 0xa0000000, because that
    region is plain RAM and survives a warm reset.  These tests pin both halves of the
    contract -- that the shim writes the fields the parser expects, and that the parser
    reads what the shim wrote.
    """

    @classmethod
    def setUpClass(cls):
        cls.shim = shim_mod.build(SHIM_SRC)
        with open(DTB, "rb") as fh:
            cls.dtb = fh.read()
        cls.hw = build_map(fdt_mod.Fdt.parse(cls.dtb))
        cls.payload = payload_mod.build(kernel=b"K" * 4096, ramdisk=b"R" * 512,
                                        cmdline=boot_args(cls.hw)).to_bytes()

    def _boot(self, stall=False):
        machine = Machine(hw=self.hw)
        if stall:
            machine.console.stall = True      # the UART never reports ready
        machine.load(self.shim, self.dtb, self.payload)
        result = machine.run()
        log = flightlog_mod.first(machine.pstore.record(flightlog_mod.SIZE))
        return machine, result, log

    # ---- the record exists and says what the boot was ----
    def test_the_shim_writes_a_flight_record(self):
        machine, result, log = self._boot()
        self.assertTrue(result.ok, result.faults)
        self.assertIsNotNone(log, "the shim did not write a record into pstore")
        self.assertEqual(log.offset, 0)
        self.assertEqual(log.version, 1)

    def test_the_record_says_it_was_written_twice(self):
        """Two snapshots, and the second is the one that survives.

        seq 1 is written after the screen is lit and before the console is touched; seq 2
        after the banner, when console_dead means something.  A record that says seq 1 is
        a boot that died in between, which is exactly the information a bring-up needs.
        """
        _, _, log = self._boot()
        self.assertEqual(log.seq, 2)
        self.assertIn("after the banner", log.seq_meaning)

    def test_a_boot_that_dies_after_the_screen_still_leaves_a_record(self):
        """The reason the record is written twice, rather than once at the end.

        Remove the second snapshot and the record must still be there, saying seq 1 --
        which tells a reader the boot got as far as painting the screen and never reached
        the console.  Writing the record only after the checks would leave nothing at all
        for exactly the boots that failed, which are the ones worth reading.
        """
        with open(SHIM_SRC, "r", encoding="utf-8") as fh:
            source = fh.read()
        parts = source.split("bl   record_state")
        self.assertEqual(len(parts), 3, "the shim should call record_state() twice")
        # Keep the first call, drop the second.  This has to go through `build`, not
        # `assemble`: the Image header's image_size is a @@name@@ placeholder that build
        # fills in on a second pass, and assembling the raw source fails on it.
        tmpdir = tempfile.mkdtemp()
        try:
            path = os.path.join(tmpdir, "shim.S")
            with open(path, "w", encoding="utf-8") as fh:
                fh.write(parts[0] + "bl   record_state" + parts[1] + parts[2])
            truncated = shim_mod.build(path)
        finally:
            shutil.rmtree(tmpdir, ignore_errors=True)
        machine = Machine(hw=self.hw)
        machine.load(truncated, self.dtb, self.payload)
        machine.run()
        log = flightlog_mod.first(machine.pstore.record(flightlog_mod.SIZE))
        self.assertIsNotNone(log, "the first snapshot did not survive")
        self.assertEqual(log.seq, 1)
        self.assertIn("after the screen", log.seq_meaning)

    def test_the_record_holds_the_arguments_abl_passed(self):
        _, _, log = self._boot()
        self.assertEqual(log.x0, Machine.DTB_BASE)
        self.assertEqual(log.x1, Machine.PAYLOAD_BASE)

    def test_the_record_holds_the_machine_state(self):
        _, _, log = self._boot()
        self.assertEqual(log.current_el, 4, "EL1, which is where a bootloader hands over")
        self.assertEqual(log.el, 1)
        self.assertNotEqual(log.sctlr_el1, 0, "the MMU state has to be recorded")
        # Not the phone's 19.2 MHz: `mrs cntfrq_el0` returns whatever the CPU reports, and
        # in the VM that is Unicorn's 62.5 MHz.  The record is correct either way -- it
        # records what the register said, which is the point -- but a test that expected
        # 19.2 MHz here would be asserting a value this code never reads.  On the phone
        # this field is the real frequency, and that is what makes it worth recording.
        self.assertEqual(log.cntfrq_el0, 62_500_000)

    def test_the_record_agrees_with_what_the_shim_printed(self):
        """The record and the banner must read the same register.

        This is the check that ties the two halves together: if the shim recorded one
        register and printed another, the banner would still look right and the record
        would be quietly wrong -- which is the failure mode a persistent log is supposed
        to eliminate.
        """
        _, result, log = self._boot()
        match = re.search(r"cntfrq_el0\s+([0-9a-f]+)", result.console)
        self.assertIsNotNone(match, result.console)
        self.assertEqual(log.cntfrq_el0, int(match.group(1), 16))

    def test_the_record_holds_the_distributors_identity(self):
        from mia.vm.machine import Gic
        _, _, log = self._boot()
        self.assertEqual(log.gicd_typer, Gic.TYPER)
        self.assertEqual(log.gicd_iidr, Gic.IIDR)
        self.assertNotEqual(log.gicd_typer, log.gicd_iidr,
                            "two different registers, so two different values")
        self.assertEqual(log.gic_spis, 1024)
        self.assertEqual(log.gic_cpus, 8)

    def test_the_record_holds_the_console_status_as_abl_left_it(self):
        from mia.vm.machine import Console
        _, _, log = self._boot()
        self.assertEqual(log.uart_sr, Console.SR_TXRDY | Console.SR_TXEMT)
        self.assertTrue(log.uart_ready)
        self.assertTrue(log.uart_empty)

    def test_a_working_console_is_recorded_as_not_dead(self):
        _, _, log = self._boot()
        self.assertEqual(log.console_dead, 0)

    def test_the_record_holds_the_device_tree_magic(self):
        _, _, log = self._boot()
        # The shim stores the raw little-endian load, so a valid tree reads 0xedfe0dd0
        # here and 0xd00dfeed after the byte swap.  Both are reported, because a reader
        # should not have to do the swap in their head to decide whether the pointer was
        # good.
        self.assertEqual(log.dtb_magic, 0xEDFE0DD0)
        self.assertEqual(log.dtb_magic_swapped, 0xD00DFEED)
        self.assertTrue(log.dtb_ok)

    # ---- the case the feature exists for ----
    def test_a_dead_uart_is_recorded_and_the_screen_still_paints(self):
        """No console, no cable -- and the record still says what went wrong.

        This is the whole point of the flight log.  A dead UART used to be invisible: the
        shim reached its handoff, the bounded poll gave up, and nothing anywhere said so.
        Now console_dead is 1 in the record, and the green bar is still on the screen
        because painting comes first.
        """
        from mia.vm.machine import Framebuffer
        machine, result, log = self._boot(stall=True)
        self.assertIsNotNone(log)
        self.assertEqual(log.console_dead, 1)
        # The screen is unaffected: paint_splash() runs before the UART is touched.
        self.assertEqual(machine.framebuffer.nonzero, Framebuffer.PAINT_SIZE // 4)
        self.assertEqual(machine.framebuffer.first, Framebuffer.BASE)
        self.assertEqual(machine.framebuffer.last, Framebuffer.BASE +
                         Framebuffer.PAINT_SIZE - 4)
        # And the shim still halts instead of wedging on the dead UART.
        self.assertTrue(machine.console.halted, "the shim wedged on a dead UART")
        self.assertFalse(result.ok, "a dead console cannot confirm its own handoff")

    # ---- the region itself ----
    def test_the_pstore_region_is_mapped_and_the_secure_block_is_not(self):
        machine = Machine(hw=self.hw)
        pstore = [r for r in machine.regions if r.kind == "pstore"]
        self.assertEqual(len(pstore), 1)
        self.assertEqual(pstore[0].base, 0xA0000000)
        self.assertEqual(pstore[0].size, 0x00400000)
        # Adding pstore must not have loosened the carve-out: 0x85600000-0x95000000 is
        # still strictly unmapped, and the pstore region is nowhere near it.
        secure = [r for r in machine.unmapped if r.kind == "secure"]
        self.assertEqual(len(secure), 1)
        self.assertEqual(secure[0].base, 0x85600000)
        self.assertEqual(secure[0].end, 0x95000000)
        self.assertNotEqual(pstore[0].base, secure[0].base)

    def test_the_pstore_region_is_from_the_live_tree(self):
        """0xa0000000 of 4 MiB is what the phone's own tree says, not a guess."""
        self.assertEqual(JASMINE["live_reserved"]["pstore_reserve_mem_region"],
                         (0xA0000000, 0x00400000))
        self.assertEqual(JASMINE["fixture_reserved"]["pstore_reserve_mem_region"],
                         (0xA0000000, 0x00400000))

    def test_the_shim_writes_nothing_into_the_secure_block(self):
        machine, result, _ = self._boot()
        self.assertTrue(result.ok, result.faults)
        self.assertFalse(any("secure firmware" in f for f in result.faults), result.faults)


# --------------------------------------------------------------------------
class GicOffsetTest(unittest.TestCase):
    """GICD_TYPER is at 0x0004 and GICD_IIDR is at 0x0008.  Not the other way round.

    This file used to define GICD_IIDR as 0x17A00004 in vm/shim.S, and the VM answered
    0x17A00004 with the IIDR.  The two agreed with each other and both disagreed with the
    chip, so every test passed while the shim printed GICD_TYPER under the label "gic
    iidr".  The offsets come from mainline include/linux/irqchip/arm-gic-v3.h
    (torvalds/linux master, sha ea5fd2374ebe022e93b0be5741a8f3c88385c82b).
    """

    def test_the_model_answers_each_register_at_its_own_offset(self):
        from mia.vm.machine import Gic
        gic = Gic()
        self.assertEqual(gic.read(Gic.DIST + 0x00, 4), Gic.CTLR)
        self.assertEqual(gic.read(Gic.DIST + 0x04, 4), Gic.TYPER)
        self.assertEqual(gic.read(Gic.DIST + 0x08, 4), Gic.IIDR)

    def test_the_iidr_is_not_at_the_typer_offset(self):
        from mia.vm.machine import Gic
        gic = Gic()
        self.assertNotEqual(gic.read(Gic.DIST + 0x04, 4), Gic.IIDR,
                            "0x0004 is GICD_TYPER; reading the IIDR there was the bug")
        self.assertNotEqual(gic.read(Gic.DIST + 0x08, 4), Gic.TYPER)

    def test_the_typer_value_describes_this_phone(self):
        from mia.vm.machine import Gic
        # bits [4:0] are ITLinesNumber -- (SPI count / 32) - 1 -- and bits [9:5] are
        # CPUNumber, the number of redistributors minus one.  This phone has 8 cores.
        self.assertEqual((Gic.TYPER & 0x1F) + 1, 32)
        self.assertEqual(((Gic.TYPER >> 5) & 0x1F) + 1, 8)

    def test_the_shim_addresses_both_registers(self):
        """The shim must load 0x...04 for TYPER and 0x...08 for IIDR."""
        blob = shim_mod.build(SHIM_SRC)
        lines = shim_mod.disassemble(blob).splitlines()

        def loads(base):
            """True when a `mov x1, #base` is immediately followed by the 0x17a0 high."""
            return any("mov      x1, #%d" % base in lines[i] and
                       "movk     x1, #0x17a0, lsl #16" in lines[i + 1]
                       for i in range(len(lines) - 1))

        self.assertTrue(loads(4), "GICD_TYPER at 0x0004")
        self.assertTrue(loads(8), "GICD_IIDR at 0x0008")


# --------------------------------------------------------------------------
class FlightLogParserTest(unittest.TestCase):
    """The parser is the other half of the contract, so it is tested on its own.

    A record pulled off a phone is bytes; everything the parser does to them is a chance
    to be wrong in a way that looks plausible.  These tests use hand-built records so the
    field values are known exactly, which a run through the VM cannot give.
    """

    @staticmethod
    def _pack(**fields):
        blob = bytearray(flightlog_mod.SIZE)
        blob[0:8] = flightlog_mod.MAGIC
        values = dict(version=1, seq=2, x0=0x84100000, x1=0xF0000000,
                      current_el=4, sctlr_el1=0x508C8000, cntfrq_el0=62_500_000,
                      gicd_typer=0xFF, gicd_iidr=0x0102043B, uart_sr=0x0C,
                      console_dead=0, dtb_magic=0xEDFE0DD0)
        values.update(fields)
        for name, offset, _desc in flightlog_mod.FIELDS:
            struct.pack_into("<Q", blob, offset, values[name])
        return bytes(blob)

    def test_round_trips_every_field(self):
        log = flightlog_mod.parse(self._pack())
        self.assertEqual(log.offset, 0)
        self.assertEqual(log.version, 1)
        self.assertEqual(log.seq, 2)
        self.assertEqual(log.x0, 0x84100000)
        self.assertEqual(log.x1, 0xF0000000)
        self.assertEqual(log.current_el, 4)
        self.assertEqual(log.sctlr_el1, 0x508C8000)
        self.assertEqual(log.cntfrq_el0, 62_500_000)
        self.assertEqual(log.gicd_typer, 0xFF)
        self.assertEqual(log.gicd_iidr, 0x0102043B)
        self.assertEqual(log.uart_sr, 0x0C)
        self.assertEqual(log.console_dead, 0)
        self.assertEqual(log.dtb_magic, 0xEDFE0DD0)

    def test_the_layout_has_no_overlapping_fields(self):
        offsets = sorted(offset for _name, offset, _desc in flightlog_mod.FIELDS)
        self.assertEqual(len(offsets), len(set(offsets)))
        self.assertGreaterEqual(offsets[0], 8, "the magic occupies 0x00..0x07")
        # dtb_magic is the last field, at 0x60, so it ends at 0x68 and 0x68..0x7f is the
        # reserved tail that keeps a v2 layout from having to move anything.
        self.assertEqual(offsets[-1], 0x60)
        self.assertEqual(offsets[-1] + 8, 0x68)

    def test_rejects_a_blob_without_the_magic(self):
        with self.assertRaises(flightlog_mod.FlightLogError):
            flightlog_mod.parse(b"\0" * flightlog_mod.SIZE)

    def test_rejects_a_truncated_record(self):
        with self.assertRaises(flightlog_mod.FlightLogError):
            flightlog_mod.parse(self._pack()[:flightlog_mod.SIZE - 1])

    def test_rejects_a_negative_offset(self):
        with self.assertRaises(flightlog_mod.FlightLogError):
            flightlog_mod.parse(self._pack(), -1)

    def test_finds_a_record_inside_a_larger_dump(self):
        """A dump of the 4 MiB region is not the 128-byte record, and must still work."""
        record = self._pack()
        dump = b"\x00" * 0x1000 + record + b"\x00" * 0x2000
        found = flightlog_mod.scan(dump)
        self.assertEqual(len(found), 1)
        self.assertEqual(found[0].offset, 0x1000)
        self.assertEqual(found[0].x0, 0x84100000)

    def test_returns_nothing_for_a_dump_with_no_record(self):
        self.assertEqual(flightlog_mod.scan(b"\0" * 4096), [])
        self.assertIsNone(flightlog_mod.first(b"\0" * 4096))

    def test_reports_an_unknown_version_instead_of_hiding_it(self):
        """A newer record still decodes; pretending it does not exist would be worse."""
        log = flightlog_mod.parse(self._pack(version=2))
        self.assertEqual(log.version, 2)
        self.assertIn("this tool decodes version 1", log.describe())

    def test_decodes_the_device_tree_magic_in_both_orders(self):
        log = flightlog_mod.parse(self._pack())
        self.assertEqual(log.dtb_magic_swapped, 0xD00DFEED)
        self.assertTrue(log.dtb_ok)
        self.assertIn("a valid FDT", log.describe())

    def test_reports_a_bad_device_tree_pointer_as_bad(self):
        log = flightlog_mod.parse(self._pack(dtb_magic=0xDEADBEEF))
        self.assertFalse(log.dtb_ok)
        self.assertIn("NOT an FDT magic", log.describe())

    def test_reports_a_null_device_tree_pointer_as_null(self):
        log = flightlog_mod.parse(self._pack(x0=0, dtb_magic=0))
        self.assertEqual(log.dtb_magic, 0)
        self.assertIn("x0 was 0", log.describe())

    def test_decodes_the_console_status_bits(self):
        log = flightlog_mod.parse(self._pack(uart_sr=0x0C))
        self.assertTrue(log.uart_ready)
        self.assertTrue(log.uart_empty)
        log = flightlog_mod.parse(self._pack(uart_sr=0x00))
        self.assertFalse(log.uart_ready)
        self.assertFalse(log.uart_empty)
        self.assertIn("TX_READY clear", log.describe())

    def test_decodes_the_exception_level(self):
        for el, raw in ((0, 0), (1, 4), (2, 8), (3, 12)):
            log = flightlog_mod.parse(self._pack(current_el=raw))
            self.assertEqual(log.el, el)
            self.assertIn("EL%d" % el, log.describe())

    def test_decodes_the_distributor_type(self):
        log = flightlog_mod.parse(self._pack(gicd_typer=0x1FF))
        self.assertEqual(log.gic_spis, 1024)
        self.assertEqual(log.gic_cpus, 16)
        self.assertIn("1024 SPIs", log.describe())

    def test_a_dead_console_is_said_so_in_words(self):
        log = flightlog_mod.parse(self._pack(console_dead=1))
        self.assertEqual(log.console_dead, 1)
        self.assertIn("never became ready", log.describe())

    def test_the_description_warns_that_the_record_may_be_stale(self):
        """The caveat matters more than any field: pstore outlives the boot that wrote it."""
        described = flightlog_mod.parse(self._pack()).describe()
        self.assertIn("PREVIOUS boot's record", described)
        self.assertIn("warm reset", described)

    def test_the_cli_decodes_a_dump(self):
        path = os.path.join(tempfile.mkdtemp(), "pstore.bin")
        try:
            with open(path, "wb") as fh:
                fh.write(self._pack())
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = cli_mod.main(["flightlog", path])
            self.assertEqual(rc, 0)
            self.assertIn("flight record at offset", buf.getvalue())
            self.assertIn("0x84100000", buf.getvalue())
        finally:
            shutil.rmtree(os.path.dirname(path), ignore_errors=True)

    def test_the_cli_says_so_when_there_is_no_record(self):
        path = os.path.join(tempfile.mkdtemp(), "junk.bin")
        try:
            with open(path, "wb") as fh:
                fh.write(b"not a flight record at all")
            buf = io.StringIO()
            with contextlib.redirect_stderr(buf):
                rc = cli_mod.main(["flightlog", path])
            self.assertEqual(rc, 1)
            self.assertIn("no flight record", buf.getvalue())
        finally:
            shutil.rmtree(os.path.dirname(path), ignore_errors=True)


# --------------------------------------------------------------------------
class FlightLogPreflightTest(unittest.TestCase):
    """The gate that stops the shim and the parser drifting apart.

    Two files have to agree -- ``vm/shim.S`` writes the record, ``tools/mia/flightlog.py``
    reads it -- and nothing in the build connects them.  The GIC offset bug was exactly
    this shape: two files agreeing with each other and disagreeing with the chip, which no
    test could catch.  These tests check the gate catches the drift it exists for.
    """

    @classmethod
    def setUpClass(cls):
        with open(DTB, "rb") as fh:
            cls.hw = build_map(fdt_mod.Fdt.parse(fh.read()))
        with open(SHIM_SRC, "r", encoding="utf-8") as fh:
            cls.source = fh.read()
        cls.shim = shim_mod.build(SHIM_SRC)
        cls.tmp = tempfile.mkdtemp()

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def _source_with(self, old, new):
        """A copy of the shim source with one constant changed, on disk."""
        self.assertIn(old, self.source)
        path = os.path.join(self.tmp, "shim-%d.S" % len(old))
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(self.source.replace(old, new, 1))
        return path

    def _check(self, shim=None, source_path=None):
        return preflight_mod.check_flight_log(shim or self.shim, self.hw,
                                              source_path=source_path)

    def test_the_real_shim_passes(self):
        report = self._check()
        self.assertTrue(report.ok, report.findings)
        messages = [f.message for f in report.findings if f.area == "flight log"]
        self.assertEqual(len(messages), 4, messages)
        self.assertTrue(all(f.severity == preflight_mod.OK for f in report.findings
                            if f.area == "flight log"), messages)

    def test_a_shim_writing_to_the_wrong_address_is_an_error(self):
        """The record would land in ordinary RAM and vanish on the next boot."""
        path = self._source_with(".equ LOG_BASE,   0xA0000000",
                                 ".equ LOG_BASE,   0xB0000000")
        report = self._check(source_path=path)
        self.assertFalse(report.ok)
        self.assertTrue(any(f.severity == preflight_mod.ERROR
                            and "LOG_BASE" in f.message for f in report.findings),
                        report.findings)

    def test_a_record_size_the_parser_does_not_expect_is_an_error(self):
        """The parser would read the tail of one record as the head of the next."""
        path = self._source_with(".equ LOG_SIZE,   0x00000080",
                                 ".equ LOG_SIZE,   0x00000100")
        report = self._check(source_path=path)
        self.assertFalse(report.ok)
        self.assertTrue(any(f.severity == preflight_mod.ERROR
                            and "LOG_SIZE" in f.message for f in report.findings),
                        report.findings)

    def test_a_shim_that_never_writes_the_record_is_reported(self):
        """A shim without record_state() still boots, so this is a note, not an error."""
        plain = shim_mod.assemble("""
                movz x1, #0x0004
                movk x1, #0x0C17, lsl #16
                str  w0, [x1]
        """)
        report = self._check(shim=plain)
        self.assertTrue(any("never forms the pstore address" in f.message
                            for f in report.findings), report.findings)
        self.assertFalse(report.ok)

    def test_an_unreadable_source_is_a_note_not_a_crash(self):
        report = self._check(source_path=os.path.join(self.tmp, "no-such-file.S"))
        self.assertTrue(any(f.severity == preflight_mod.NOTE
                            and "not readable" in f.message for f in report.findings),
                        report.findings)


class PreflightTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        with open(DTB, "rb") as fh:
            cls.hw = build_map(fdt_mod.Fdt.parse(fh.read()))

    def test_the_ram_window_is_asked_of_the_tree_first(self):
        # The fixture tree's /memory is the zero-filled placeholder the bootloader fills,
        # so the answer has to say where it came from.  The real numbers were read off
        # the phone's live tree, and they are NOT a round 4 GiB.
        base, size, source = preflight_mod.ram_window(self.hw)
        self.assertEqual(base, 0x80000000)
        self.assertEqual(size, 0xFE4C0000)
        self.assertEqual(base + size, 0x17E4C0000)
        # The fixture tree does not state the RAM, so the source must not claim it did.
        # It must name the live tree instead.
        self.assertIn("live tree", source)
        self.assertIn("zero-filled placeholder", source)

    def test_the_payload_address_is_inside_the_ram_and_says_where(self):
        # 0xF0000000 is inside this phone's RAM, 2.22 GiB below its top, in the first of
        # the two banks -- and it is NOT "the last 16 MiB", which an earlier version
        # claimed.  The top of the RAM is 0x17E4C0000, not 0x180000000.
        report = Report()
        preflight_mod.check_payload_placement(self.hw, 4096, report=report)
        note = [f for f in report.findings if f.area == "payload placement"][0]
        self.assertEqual(note.severity, preflight_mod.NOTE)
        self.assertIn("2.22 GiB below", note.message)
        self.assertIn("bank 1 of 2", note.detail)
        self.assertIn("0x80000000-0x100000000", note.detail)
        self.assertIn("0x17d4c0000-0x17e4c0000", note.detail)
        self.assertNotIn("last 16 MiB of the RAM", note.message)
        self.assertNotIn("last 16 MiB of the RAM", note.detail)

    def test_a_payload_past_the_top_of_the_ram_is_still_an_error(self):
        # A base inside the RAM whose end runs past the top of it is a real fault, and
        # the corrected wording must not have hidden it.
        report = preflight_mod.check_payload_placement(self.hw, 0x200000,
                                                       payload_base=0x17E400000)
        self.assertFalse(report.ok)
        self.assertTrue(any(f.severity == preflight_mod.ERROR
                            and "past the top" in f.message for f in report.findings))

    def test_the_carve_out_is_what_makes_the_address_safe(self):
        # The loader splits the largest free block at the payload reservation.  Without
        # that split the address inside the RAM would be a real error.
        report = preflight_mod.check_payload_carveout("")
        self.assertFalse(report.ok)
        self.assertTrue(any(f.severity == preflight_mod.ERROR for f in report.findings))

    def test_a_source_that_mentions_the_payload_only_in_a_comment_is_not_a_carve_out(self):
        source = ("/* PAYLOAD_BASE and PAYLOAD_MAX_SIZE are the reservation. */\n"
                  "static int choose_window(void) { return 1; }\n")
        report = preflight_mod.check_payload_carveout(source)
        self.assertFalse(report.ok)

    def test_platform_table_flags_the_redistributor(self):
        report = preflight_mod.check_platform_table(self.hw)
        self.assertFalse(report.ok)
        self.assertTrue(any("0x17b00000" in f.message for f in report.errors))

    def test_the_timer_is_compared_with_the_trees_own_ppi_list(self):
        report = preflight_mod.check_timer(self.hw)
        finding = [f for f in report.findings if f.area == "timer"][0]
        self.assertEqual(finding.severity, preflight_mod.WARNING)
        self.assertIn("27", finding.message)
        self.assertIn("16, 17, 18, 19", finding.message)
        self.assertIn("INTID 19", finding.detail)
        # The number is not a loader field, and the finding has to say so.
        self.assertIn("not a board-package value", finding.detail)

    def test_secure_memory_is_reported(self):
        report = preflight_mod.check_secure_regions(self.hw, payload_mod.PAYLOAD_BASE, 4096)
        self.assertTrue(any(f.area == "secure memory" and f.severity == "note"
                            for f in report.findings))

    def test_driver_gaps_are_warnings_not_silence(self):
        report = preflight_mod.check_driver_gaps(self.hw)
        areas = {f.area for f in report.findings}
        self.assertIn("driver gap", areas)
        self.assertGreaterEqual(len(report.warnings), 6)

    def test_the_full_report_has_exactly_the_errors_that_are_real(self):
        # One error, not two: the payload placement was never a fault -- the loader
        # splits its window around the reservation -- and calling it one sent the port
        # chasing a patch for code that was already correct.  What is left is the
        # reference phone's gic_redist, which is genuinely wrong for this chip.
        report = preflight_mod.preflight(self.hw, payload=b"\0" * 4096)
        self.assertFalse(report.ok)
        self.assertEqual(len(report.errors), 1)
        self.assertEqual(report.errors[0].area, "platform table")
        self.assertIn("0x17b00000", report.errors[0].message)
        # And the payload placement is reported, as a fact, not as a fault.
        self.assertTrue(any(f.area == "payload placement" and f.severity == preflight_mod.NOTE
                            for f in report.findings))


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

    def test_generates_four_files(self):
        self.assertEqual([os.path.basename(p) for p in self.paths],
                         ["board.dts", "soc.dtsi", "README.md", "memory.conf"])

    def test_the_carve_out_is_written_as_data(self):
        # The board package has no key for this, so it is written where a check can read
        # it -- and the VM's own unmapped region is compared against it.
        with open(os.path.join(self.tmp, "memory.conf"), encoding="utf-8") as fh:
            text = fh.read()
        self.assertIn("carveout 0x85600000 0xfa00000", text)
        self.assertIn("modem_fw_region", text)
        self.assertIn("adsp_fw_region", text)

    def test_the_carve_out_matches_the_vms_unmapped_region(self):
        from mia.vm.machine import Machine
        with open(DTB, "rb") as fh:
            hw = build_map(fdt_mod.Fdt.parse(fh.read()))
        machine = Machine(hw=hw)
        unmapped = [(r.base, r.size) for r in machine.unmapped]
        self.assertEqual(len(unmapped), 1)
        base, size = unmapped[0]
        self.assertEqual((base, size), (0x85600000, 0x95000000 - 0x85600000))
        # And the tree's own regions are inside it.
        for name, address, region_size in secure_regions(hw):
            self.assertGreaterEqual(address, base)
            self.assertLessEqual(address + region_size, base + size)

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

    # ---- what upstream's tools/boards.py requires ------------------------------
    # These pin the two rules that real `tools/boards.py gen` enforces, so the package
    # cannot drift back into failing upstream's own validation.  Both were found by
    # running the actual upstream tool (oosexgang/hakios-xnu-kernel @ af2c289) on this
    # package, which reported exactly:
    #     board.dts: a board is named in lower-case letters, digits and dashes
    #     soc.dtsi ipc { }: "aoss" is missing / "ipcc" is missing / "smem-lock" is missing

    #: upstream's NAME = re.compile(r'^[a-z0-9][a-z0-9-]*$')
    UPSTREAM_NAME = re.compile(r"^[a-z0-9][a-z0-9-]*$")

    def test_the_board_name_matches_upstreams_rule(self):
        match = re.search(r'^\s*name\s*=\s*"([^"]+)";', self.board, re.M)
        self.assertIsNotNone(match, self.board)
        name = match.group(1)
        self.assertRegex(name, self.UPSTREAM_NAME,
                         "upstream rejects a board name it cannot match: %r" % name)
        self.assertNotIn("_", name,
                         "the device codename jasmine_sprout has an underscore, which "
                         "upstream's rule does not allow")

    def test_the_board_name_is_the_one_the_package_is_written_to(self):
        """upstream requires data['name'] == path.parent.name, and says which is wrong.

        So the name and the output directory have to agree, or `boards.py gen` reports
        "the directory is ..." and refuses the package.
        """
        match = re.search(r'^\s*name\s*=\s*"([^"]+)";', self.board, re.M)
        self.assertEqual(match.group(1), "jasmine-sprout")
        # and the Makefile has to write it there, or the two disagree on the next build
        with open(os.path.join(REPO, "Makefile"), encoding="utf-8") as fh:
            makefile = fh.read()
        self.assertIn("$(OUT)/jasmine-sprout/soc.dtsi", makefile)
        self.assertNotIn("$(OUT)/jasmine_sprout", makefile)

    def test_no_partial_ipc_section_is_emitted(self):
        """An absent section is never checked; a partial one is reported as missing keys.

        upstream's schema is
            'ipc': {'aoss': (int, True), 'ipcc': (int, True), 'smem': (int, True),
                    'smem_size': (int, True), 'smem_lock': (int, True)}
        where the second element means "required", and check_file() calls check_table()
        for every section that is present.  SDM660 has none of aoss, ipcc or smem-lock --
        its IPC to the modem is the glink SMEM transport -- so emitting smem alone would
        fail upstream's validation with three "is missing" errors.
        """
        self.assertNotIn("\tipc {", self.soc,
                         "a partial ipc { } fails upstream's check; omit the section")

    def test_the_ipc_section_is_commented_out_with_the_reason(self):
        # It has to be visible to a reader, not silently absent.
        self.assertIn("ipc { } section is OMITTED", self.soc)

    def test_the_smem_value_is_still_recorded(self):
        """Omitting the section must not lose the address: it is a real value.

        It goes into the package's README through the NO_UPSTREAM_KEY mechanism, which
        exists for exactly this -- values the tree states that the package has no key for.
        """
        with open(os.path.join(self.tmp, "README.md"), encoding="utf-8") as fh:
            readme = fh.read()
        self.assertIn("`smem`", readme)
        self.assertIn("`ipc { }`", readme)
        self.assertIn("%#x" % self.hw.address("smem"), readme)

    def test_the_package_still_passes_this_repos_own_board_check(self):
        report = preflight_mod.check_board_package(self.soc, self.hw)
        self.assertTrue(report.ok, [f.message for f in report.errors])


# --------------------------------------------------------------------------
class LoaderPatchTest(unittest.TestCase):
    """The loader patch: a claim about upstream's code, checked rather than trusted."""

    @classmethod
    def setUpClass(cls):
        cls.patch_path = os.path.join(REPO, "patches", "jasmine_sprout-xnuloader.patch")
        with open(cls.patch_path, encoding="utf-8") as fh:
            cls.patch = fh.read()
        cls.files = preflight_mod.parse_patch(cls.patch)

    def test_it_names_one_file(self):
        self.assertEqual(list(self.files), ["arch/arm64/boot/src/window.c"])

    def test_every_hunk_has_context_and_a_change(self):
        for hunks in self.files.values():
            for hunk in hunks:
                body = hunk[1:]
                self.assertTrue(any(l[:1] == " " for l in body),
                                "a hunk with no context can apply anywhere")
                self.assertTrue(any(l[:1] in ("+", "-") for l in body),
                                "a hunk with no change is a no-op")

    def test_the_patched_source_still_carves_the_payload_out(self):
        # The property the patch exists for, checked on the code the patch produces.
        for name, hunks in self.files.items():
            report = preflight_mod.check_loader_patch(self.patch)
        self.assertTrue(report.ok, [f.message for f in report.errors])
        self.assertTrue(any(f.severity == preflight_mod.OK and f.area == "payload carve-out"
                            for f in report.findings))

    def test_the_patch_adds_the_two_limits_it_claims(self):
        text = preflight_mod.patch_post_image(self.files["arch/arm64/boot/src/window.c"])
        # the clamp to the top of the RAM
        self.assertIn("ram_top", text)
        self.assertIn("best_size = ram_top - best_base;", text)
        # and the split around the reservation, on the forced path too
        self.assertIn("pay_lo", text)
        self.assertIn("pay_hi", text)

    def test_a_patch_with_no_file_header_is_rejected(self):
        report = preflight_mod.check_loader_patch("Subject: nothing here\n")
        self.assertFalse(report.ok)
        self.assertTrue(any("no file header" in f.message for f in report.errors))

    def test_a_patch_that_does_not_fit_the_source_is_rejected(self):
        # The stronger check: applied to the file it was written against, a patch whose
        # context has moved has to fail rather than be assumed to apply.
        wrong = "arch/arm64/boot/src/window.c"
        report = preflight_mod.check_loader_patch(self.patch, pristine={wrong: "int main;\n"})
        self.assertFalse(report.ok)
        self.assertTrue(any("does not apply cleanly" in f.message for f in report.errors))

    def test_the_kernel_timer_patch_is_a_kernel_change(self):
        path = os.path.join(REPO, "patches", "jasmine_sprout-gic-vtimer.patch")
        with open(path, encoding="utf-8") as fh:
            patch = fh.read()
        files = preflight_mod.parse_patch(patch)
        self.assertEqual(list(files), ["arch/arm64/kernel/gic_v3_irq.c"])
        text = preflight_mod.patch_post_image(files["arch/arm64/kernel/gic_v3_irq.c"])
        self.assertIn("GIC_INTID_VTIMER        19", text)
        self.assertNotIn("GIC_INTID_VTIMER        27", text)


# --------------------------------------------------------------------------
class KernelConfigTest(unittest.TestCase):
    """The kernel config fragment: its grammar, and what it leaves out.

    The grammar is the one ``tools/kconfig.py``'s ``read_fragment()`` enforces, and it is
    strict: every line fullmatches ``CONFIG_NAME=y`` or ``# CONFIG_NAME is not set``, or
    is a comment, or the file is rejected with a KconfigError.  An earlier version of
    this file wrote ``CONFIG_QCOM_UFS is not set`` and ``CONFIG_QCOM_CPUFREQ is set``,
    which match neither form -- upstream would have refused the whole fragment.
    """

    #: The Kconfig symbols the common kernel actually describes, as read out of its
    #: drivers/board/Kconfig and arch/arm64/Kconfig.  A fragment naming anything else is
    #: rejected by tools/kconfig.py, so the names have to be these.
    REAL_SYMBOLS = {
        "ADRENO_A6XX", "AUDIO_DSP", "BACKLIGHT", "BATTERY_FROM_LOADER", "BT_WCN6750",
        "BT_WCN_UART", "CAMERA_SM7325", "HAPTIC", "IMU_LSM6DSO", "MODEM_SM7325",
        "PROFILER", "QCOM_BUTTONS", "QCOM_CMD_DB", "QCOM_CPUFREQ", "QCOM_DDR_VOTE",
        "QCOM_GCC", "QCOM_GENI", "QCOM_GLINK", "QCOM_QRTR", "QCOM_RPMH", "QCOM_RTC",
        "QCOM_SCM", "QCOM_SCMI_PERF", "QCOM_SMEM", "QCOM_SMMU", "QCOM_SPMI",
        "QCOM_THERMAL", "QCOM_TLMM", "QCOM_UFS", "SPEAKER_AMPS", "TORCH",
        "TOUCH_FT5X06", "TOUCH_FTS", "TOUCH_GOODIX", "WIFI_WCN6750",
    }

    # tools/kconfig.py: re.fullmatch(r'CONFIG_([A-Z0-9_]+)=(y|n)', line) or
    #                   re.fullmatch(r'# CONFIG_([A-Z0-9_]+) is not set()', line)
    SET = re.compile(r"CONFIG_([A-Z0-9_]+)=(y|n)")
    UNSET = re.compile(r"# CONFIG_([A-Z0-9_]+) is not set")

    @classmethod
    def setUpClass(cls):
        path = os.path.join(REPO, "device", "jasmine_sprout", "configs",
                            "jasmine_sprout.config")
        with open(path, encoding="utf-8") as fh:
            cls.text = fh.read()
        cls.lines = cls.text.splitlines()

    def _directives(self):
        """Every directive as (kind, name), and every line that is neither."""
        directives, bad = [], []
        for line in self.lines:
            stripped = line.strip()
            if not stripped or stripped.startswith("#"):
                match = self.UNSET.fullmatch(stripped)
                if match:
                    directives.append(("unset", match.group(1)))
                continue
            match = self.SET.fullmatch(stripped)
            if match:
                directives.append(("set", match.group(1)))
            else:
                bad.append(line)
        return directives, bad

    def test_every_line_is_a_valid_fragment_line(self):
        """The check that stops the file being rejected by the kernel build."""
        _, bad = self._directives()
        self.assertEqual(bad, [], "not CONFIG_NAME=y or '# CONFIG_NAME is not set': %r" % (bad,))

    def test_no_directive_carries_a_trailing_comment(self):
        # A trailing comment makes the line fail the fullmatch, so the reasons have to go
        # on their own line above the directive they explain.
        for line in self.lines:
            stripped = line.strip()
            if stripped.startswith("#") or not stripped:
                continue
            self.assertNotIn("#", stripped, "a directive with a trailing comment: %r" % line)

    def test_every_symbol_is_one_upstream_describes(self):
        # This is the check that stops the fragment from being invented: an earlier
        # version named CONFIG_HAKIOS_UFS, CONFIG_HAKIOS_IPCC and
        # CONFIG_HAKIOS_THERMAL_TM, none of which exist.
        names = {name for _, name in self._directives()[0]}
        self.assertEqual(names - self.REAL_SYMBOLS, set())

    def test_the_reference_phones_drivers_are_left_out(self):
        unset = {name for kind, name in self._directives()[0] if kind == "unset"}
        for name in ("QCOM_UFS", "ADRENO_A6XX", "TOUCH_GOODIX", "WIFI_WCN6750",
                     "BT_WCN6750", "QCOM_CMD_DB", "QCOM_THERMAL", "MODEM_SM7325"):
            self.assertIn(name, unset,
                          "the reference phone's %s driver must not be started" % name)

    def test_what_is_left_in_is_set(self):
        set_ = {name for kind, name in self._directives()[0] if kind == "set"}
        for name in ("QCOM_CPUFREQ", "QCOM_SMEM", "QCOM_GLINK", "QCOM_SPMI"):
            self.assertIn(name, set_)

    def test_it_says_it_has_not_been_compiled(self):
        # The SDK is not available here, so the fragment is a statement of intent.  A
        # config that reads as though it had been built would be a claim it cannot back.
        self.assertIn("NOT been compiled", self.text)
        self.assertIn("iPhoneOS SDK is not available", self.text)

    def test_ipcc_and_aoss_are_not_claimed_as_symbols(self):
        # There is no such Kconfig symbol; saying so is the honest answer, and inventing
        # one would be the kind of claim this file exists to avoid.
        names = {name for _, name in self._directives()[0]}
        self.assertNotIn("QCOM_IPCC", names)
        self.assertNotIn("QCOM_AOSS", names)
        self.assertIn("There is no CONFIG_QCOM_IPCC", self.text)

    def test_the_timer_is_named_as_a_patch_not_a_symbol(self):
        names = {name for _, name in self._directives()[0]}
        self.assertNotIn("QCOM_TIMER", names)
        self.assertIn("GIC_INTID_VTIMER", self.text)
        self.assertIn("jasmine_sprout-gic-vtimer.patch", self.text)

    def test_the_timer_comment_says_which_ppi_is_the_standard_one(self):
        # 27 is the ARM standard's EL1 virtual timer (PPI 11); this chip wires it to
        # PPI 3.  Saying 27 is a *physical* timer, as an earlier version did, is wrong.
        self.assertIn("PPI 11", self.text)
        self.assertIn("INTID 27", self.text)
        self.assertNotIn("non-secure physical", self.text)


# --------------------------------------------------------------------------
class ForcedWindowCTest(unittest.TestCase):
    """The loader patch's arithmetic, compiled and run -- not modelled in Python.

    The patch is C, and the bugs a review would look for in it are arithmetic ones: an
    unsigned subtraction that underflows, a sum that wraps, a size measured from the
    wrong end of an aligned address.  A Python model of the same logic would test the
    model.  So this extracts the lines the patch actually adds, compiles them with the
    system C compiler, and runs them.

    If no compiler is available the tests are skipped, and they say so.
    """

    @classmethod
    def setUpClass(cls):
        cls.cc = None
        for candidate in ("cc", "gcc", "clang"):
            if shutil.which(candidate):
                cls.cc = candidate
                break
        cls.harness_path = os.path.join(REPO, "tests", "c", "forced_window.c.in")
        with open(cls.harness_path, encoding="utf-8") as fh:
            cls.harness = fh.read()
        cls.patch_path = os.path.join(REPO, "patches", "jasmine_sprout-xnuloader.patch")
        with open(cls.patch_path, encoding="utf-8") as fh:
            cls.patch = fh.read()

    def _build_and_run(self, block, label):
        """Compile the harness with `block` filled in, and return (rc, output)."""
        work = tempfile.mkdtemp(prefix="forced-window-")
        try:
            source = self.harness.replace("@@PATCHED_BLOCK@@", block)
            c_path = os.path.join(work, "forced_window.c")
            with open(c_path, "w", encoding="utf-8") as fh:
                fh.write(source)
            binary = os.path.join(work, "forced_window")
            build = subprocess.run(
                [self.cc, "-std=c99", "-Wall", "-Wextra", "-O1", "-o", binary, c_path],
                capture_output=True, text=True, timeout=120)
            if build.returncode != 0:
                return -1, "the %s block did not compile:\n%s" % (label, build.stderr)
            run = subprocess.run([binary], capture_output=True, text=True, timeout=60)
            return run.returncode, run.stdout + run.stderr
        finally:
            shutil.rmtree(work, ignore_errors=True)

    def _patched_block(self):
        files = preflight_mod.parse_patch(self.patch)
        hunks = files["arch/arm64/boot/src/window.c"]
        # The forced-base block is the hunk that adds the most lines.
        biggest = max(hunks, key=lambda h: sum(1 for l in h[1:] if l[:1] == "+"))
        return "\n".join(l[1:] for l in biggest[1:] if l[:1] == "+")

    def test_the_patched_block_compiles_and_passes_every_case(self):
        if self.cc is None:
            self.skipTest("no C compiler on this host")
        rc, output = self._build_and_run(self._patched_block(), "patched")
        self.assertEqual(rc, 0, output)
        self.assertIn("all cases passed", output)

    def test_the_block_before_the_fix_fails_the_two_cases(self):
        """The negative control: the harness has to catch the bugs it was written for.

        This is the arithmetic the patch replaced -- `ram_top - best_base` unguarded,
        and the size above the reservation measured from the unrounded pay_hi.  If the
        harness passed this too, it would be testing nothing.
        """
        if self.cc is None:
            self.skipTest("no C compiler on this host")
        buggy = """\t\tif (ram_top != 0 && best_base + best_size > ram_top) {
\t\t\tbest_size = ram_top - best_base;
\t\t}
\t\tif (best_base < pay_hi && best_base + best_size > pay_lo) {
\t\t\tuint64_t below = best_base < pay_lo ? pay_lo - best_base : 0;
\t\t\tuint64_t above = best_base + best_size > pay_hi
\t\t\t\t? best_base + best_size - pay_hi : 0;
\t\t\tif (above > below) {
\t\t\t\tbest_base = (pay_hi + BASE_ALIGN - 1) & ~(BASE_ALIGN - 1);
\t\t\t\tbest_size = above;
\t\t\t} else {
\t\t\t\tbest_size = below;
\t\t\t}
\t\t}
"""
        rc, output = self._build_and_run(buggy, "unfixed")
        self.assertEqual(rc, 1, "the harness accepted the arithmetic the patch fixed:\n%s" % output)
        self.assertIn("FAIL", output)
        # Both of the review's cases, named.
        self.assertIn("forced base == ram_top", output)
        self.assertIn("unaligned pay_hi", output)
