"""Android boot images: the thing ``fastboot boot`` runs.

``fastboot boot`` loads a boot image into RAM and jumps to it without writing anything
to the phone, which is what makes a bring-up like this survivable: a bad image costs a
reboot, not a brick.  So the boot image is the one artifact this project must get
exactly right, and this module both builds and reads it.

Header versions (AOSP ``system/tools/mkbootimg/include/bootimg/bootimg.h``):

=====  ==========================================================================
v0-v2  ``magic[8]`` then nine u32: kernel_size, kernel_addr, ramdisk_size,
       ramdisk_addr, second_size, tags_addr, page_size, header_version, os_version;
       then ``name[16]``, ``cmdline[512]``, ``id[8]``, ``extra_cmdline[1024]``.
v1     adds ``recovery_dtbo_size``, ``recovery_dtbo_offset``, ``header_size``.
v2     adds ``dtb_size``, ``dtb_addr``.
v3     ``magic[8]``, kernel_size, ramdisk_size, os_version, header_size,
       reserved[4], header_version -- no addresses, the bootloader places it.
v4     v3 plus ``signature_size``.
=====  ==========================================================================

The header is padded to the page size, then kernel, ramdisk, second, recovery dtbo and
dtb each follow, each padded to the page size.

.. note:: The reference project's ``arch/arm64/boot/mkboot.py`` packs ``10`` u32 fields
   where the AOSP header has nine, so its ``page_size`` lands on the tags address and
   its ``header_version`` on the page size.  It works because Qualcomm's ABL ignores the
   header and finds the kernel at a fixed offset -- but a bootloader that trusts the
   header would misread it.  This module writes the AOSP layout; ``--layout reference``
   reproduces the reference bytes for comparison.
"""

from __future__ import annotations

import hashlib
import struct
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Tuple

MAGIC = b"ANDROID!"
BOOT_MAGIC_SIZE = 8
NAME_SIZE = 16
ARGS_SIZE = 512
EXTRA_ARGS_SIZE = 1024
ID_SIZE = 32

# mkbootimg's defaults (system/tools/mkbootimg), which Qualcomm's ABL also assumes.
BASE = 0x10000000
KERNEL_OFFSET = 0x00008000
RAMDISK_OFFSET = 0x01000000
TAGS_OFFSET = 0x00000100
DTB_OFFSET = 0x01F00000
SECOND_OFFSET = 0x00F00000
RECOVERY_DTBO_OFFSET = 0x03000000
PAGE_SIZE = 2048
PAGE_SIZE_V3 = 4096

V0_HEADER_SIZE = BOOT_MAGIC_SIZE + 9 * 4 + NAME_SIZE + ARGS_SIZE + ID_SIZE + EXTRA_ARGS_SIZE
# The reference project's mkboot.py packs ten u32 where AOSP has nine, so its header is
# four bytes longer.  Exposed so the two can be compared without padding getting in the way.
REFERENCE_V0_HEADER_SIZE = BOOT_MAGIC_SIZE + 10 * 4 + NAME_SIZE + ARGS_SIZE + ID_SIZE + EXTRA_ARGS_SIZE


@dataclass
class BootImage:
    kernel: bytes = b""
    ramdisk: bytes = b""
    second: bytes = b""
    dtb: bytes = b""
    recovery_dtbo: bytes = b""
    header_version: int = 0
    page_size: int = PAGE_SIZE
    kernel_addr: int = BASE + KERNEL_OFFSET
    ramdisk_addr: int = BASE + RAMDISK_OFFSET
    second_addr: int = BASE + SECOND_OFFSET
    tags_addr: int = BASE + TAGS_OFFSET
    dtb_addr: int = BASE + DTB_OFFSET
    recovery_dtbo_addr: int = BASE + RECOVERY_DTBO_OFFSET
    os_version: int = 0
    name: str = ""
    cmdline: str = ""
    extra_cmdline: str = ""
    hash_sha1: bytes = b""
    layout: str = "aosp"            # "aosp" (default) or "reference"

    # ------------------------------------------------------------------ build
    def to_bytes(self) -> bytes:
        version = self.header_version
        if version not in (0, 1, 2, 3, 4):
            raise ValueError("boot image header version %d is not supported" % version)
        if version >= 3:
            return self._build_v3plus(version)
        return self._build_v0(version)

    def _header_v0(self, version: int) -> bytes:
        sha = hashlib.sha1()
        for part in (self.kernel, self.ramdisk, self.second):
            sha.update(part)
            sha.update(struct.pack("<I", len(part)))
        if version >= 1:
            sha.update(struct.pack("<I", 0))
        if version >= 2:
            sha.update(struct.pack("<I", 0))

        if self.layout == "reference":
            # The reference project's packing: ten u32 fields, four bytes longer than
            # AOSP.  Reproduced only so the two can be compared byte for byte.
            header = struct.pack(
                "<8s10I16s512s32s1024s", MAGIC, len(self.kernel), self.kernel_addr,
                len(self.ramdisk), self.ramdisk_addr, len(self.second), 0, self.tags_addr,
                self.page_size, version, 0, b"", b"", sha.digest(), b"")
            if version >= 1:
                size = len(header) + 16 + (12 if version >= 2 else 0)
                header += struct.pack("<IQI", 0, 0, size)
            if version >= 2:
                header += struct.pack("<IQ", 0, self.dtb_addr)
            return header

        header = struct.pack(
            "<8s9I16s512s32s1024s", MAGIC, len(self.kernel), self.kernel_addr,
            len(self.ramdisk), self.ramdisk_addr, len(self.second), self.tags_addr,
            self.page_size, version, self.os_version,
            self.name.encode()[:NAME_SIZE].ljust(NAME_SIZE, b"\0"),
            self.cmdline.encode()[:ARGS_SIZE].ljust(ARGS_SIZE, b"\0"),
            sha.digest(),
            self.extra_cmdline.encode()[:EXTRA_ARGS_SIZE].ljust(EXTRA_ARGS_SIZE, b"\0"))
        if version >= 1:
            size = len(header) + 16 + (12 if version >= 2 else 0)
            header += struct.pack("<IQI", len(self.recovery_dtbo),
                                  self.recovery_dtbo_addr, size)
        if version >= 2:
            header += struct.pack("<IQ", len(self.dtb), self.dtb_addr)
        return header

    def _build_v0(self, version: int) -> bytes:
        page = self.page_size
        header = self._header_v0(version)
        parts = [self._pad(header, page), self._pad(self.kernel, page),
                 self._pad(self.ramdisk, page), self._pad(self.second, page)]
        if version >= 1:
            parts.append(self._pad(self.recovery_dtbo, page))
        if version >= 2:
            parts.append(self._pad(self.dtb, page))
        return b"".join(parts)

    def _build_v3plus(self, version: int) -> bytes:
        # v3/v4 have no page_size field: the spec fixes it at 4096.
        page = PAGE_SIZE_V3
        if version == 4:
            header = struct.pack("<8sIIII", MAGIC, len(self.kernel), len(self.ramdisk),
                                 self.os_version, 48) + b"\0" * 16 + \
                struct.pack("<II", version, 0)
        else:
            header = struct.pack("<8sIIII", MAGIC, len(self.kernel), len(self.ramdisk),
                                 self.os_version, 44) + b"\0" * 16 + \
                struct.pack("<I", version)
        return self._pad(header, page) + self._pad(self.kernel, page) + self._pad(self.ramdisk, page)

    @staticmethod
    def _pad(data: bytes, page: int) -> bytes:
        return data + b"\0" * (-len(data) % page)

    def write(self, path: str) -> None:
        with open(path, "wb") as fh:
            fh.write(self.to_bytes())

    # ------------------------------------------------------------------ read
    @classmethod
    def parse(cls, blob: bytes) -> "BootImage":
        if len(blob) < BOOT_MAGIC_SIZE or blob[:BOOT_MAGIC_SIZE] != MAGIC:
            raise ValueError("not an Android boot image")
        # The version sits at different offsets: 36 in the v0-v2 header (magic[8] then
        # nine u32, header_version being the eighth), 40 in v3/v4 (after the reserved
        # block).  A v3/v4 header has zeros where a v0-v2 header has its version, so the
        # two cannot be told apart by the version field alone.  The page size can: v0-v2
        # carries it at offset 32 and it is 2048 or 4096, while v3/v4 have reserved
        # zeros there.  That is the discriminator.
        page_size = struct.unpack_from("<I", blob, 32)[0]
        if page_size in (2048, 4096):
            version = struct.unpack_from("<I", blob, 36)[0]
            if version not in (0, 1, 2):
                raise ValueError("unrecognised boot image header version %d" % version)
        else:
            version = struct.unpack_from("<I", blob, 40)[0]
            if version not in (3, 4):
                raise ValueError("unrecognised boot image header version %d" % version)
        image = cls(header_version=version)

        if version >= 3:
            (kernel_size, ramdisk_size, os_version, header_size) = struct.unpack_from("<IIII", blob, 8)
            image.page_size = PAGE_SIZE_V3
            image.kernel_size, image.ramdisk_size = kernel_size, ramdisk_size
            image.os_version = os_version
            # header_size is the size of the header itself; the payload starts on the
            # next page after it.
            at = image._pad_len(max(header_size, 44), image.page_size)
            image.kernel = blob[at:at + kernel_size]
            at += image._pad_len(kernel_size, image.page_size)
            image.ramdisk = blob[at:at + ramdisk_size]
            return image

        (kernel_size, kernel_addr, ramdisk_size, ramdisk_addr, second_size,
         tags_addr, page_size, _version, os_version) = struct.unpack_from("<9I", blob, 8)
        image.kernel_addr, image.ramdisk_addr = kernel_addr, ramdisk_addr
        image.tags_addr, image.page_size, image.os_version = tags_addr, page_size, os_version
        image.name = blob[44:44 + NAME_SIZE].split(b"\0", 1)[0].decode("utf-8", "replace")
        image.cmdline = blob[60:60 + ARGS_SIZE].split(b"\0", 1)[0].decode("utf-8", "replace")
        image.hash_sha1 = blob[572:572 + ID_SIZE]
        image.extra_cmdline = blob[604:604 + EXTRA_ARGS_SIZE].split(b"\0", 1)[0].decode("utf-8", "replace")

        at = image._pad_len(V0_HEADER_SIZE, page_size)
        image.kernel = blob[at:at + kernel_size]
        at += image._pad_len(kernel_size, page_size)
        image.ramdisk = blob[at:at + ramdisk_size]
        at += image._pad_len(ramdisk_size, page_size)
        image.second = blob[at:at + second_size]
        at += image._pad_len(second_size, page_size)

        if version >= 1:
            (dtbo_size, dtbo_addr, header_size) = struct.unpack_from("<IQI", blob, V0_HEADER_SIZE)
            image.recovery_dtbo_addr = dtbo_addr
            if dtbo_size:
                image.recovery_dtbo = blob[at:at + dtbo_size]
                at += image._pad_len(dtbo_size, page_size)
        if version >= 2:
            dtb_size, dtb_addr = struct.unpack_from("<IQ", blob, V0_HEADER_SIZE + 16)
            image.dtb_addr = dtb_addr
            if dtb_size:
                image.dtb = blob[at:at + dtb_size]
        return image

    @staticmethod
    def _pad_len(size: int, page: int) -> int:
        return size + (-size % page)

    @classmethod
    def read(cls, path: str) -> "BootImage":
        with open(path, "rb") as fh:
            return cls.parse(fh.read())

    # --------------------------------------------------------------- report
    def describe(self) -> str:
        lines = [
            "Android boot image, header version %d, page size %d"
            % (self.header_version, self.page_size),
            "  kernel        %8d bytes  at %#010x" % (len(self.kernel), self.kernel_addr),
            "  ramdisk       %8d bytes  at %#010x" % (len(self.ramdisk), self.ramdisk_addr),
        ]
        if self.second:
            lines.append("  second        %8d bytes" % len(self.second))
        if self.dtb:
            lines.append("  dtb           %8d bytes  at %#010x" % (len(self.dtb), self.dtb_addr))
        if self.recovery_dtbo:
            lines.append("  recovery dtbo %8d bytes" % len(self.recovery_dtbo))
        if self.cmdline:
            lines.append("  cmdline       %s" % self.cmdline)
        if self.extra_cmdline:
            lines.append("  extra cmdline %s" % self.extra_cmdline)
        return "\n".join(lines)


def kernel_is_arm64(kernel: bytes) -> bool:
    """An arm64 Linux image carries ``ARMd`` at offset 56.

    The reference shim is such an image, and its ``text_offset``/``image_size`` at 8 and
    16 say where the UEFI image goes -- which is what makes it possible to check that a
    shim built for another memory map would not copy the image somewhere it does not run.
    """
    return len(kernel) >= 64 and kernel[56:60] == b"ARMd"


def shim_target(kernel: bytes) -> Optional[Tuple[int, int]]:
    """``(text_offset, image_size)`` of an arm64 image, or None."""
    if not kernel_is_arm64(kernel):
        return None
    return struct.unpack_from("<QQ", kernel, 8)
