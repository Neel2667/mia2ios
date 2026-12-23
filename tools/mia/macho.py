"""Mach-O: the object format of everything Apple builds, including the kernel cache.

An iOS kernel cache is a single Mach-O file for ``arm64e`` with the whole kernel and
every kext linked into one address space.  Getting a usable XNU kernel for a port means
reading one of these, so this module parses the parts that matter: the header, the
segments and sections, the UUID (which identifies the build), the load commands that
say what the image needs, and whether the code signature or the encryption is still in
place.
"""

from __future__ import annotations

import struct
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Tuple

MH_MAGIC = 0xFEEDFACE
MH_CIGAM = 0xCEFAEDFE
MH_MAGIC_64 = 0xFEEDFACF
MH_CIGAM_64 = 0xCFFAEDFE
MH_CIGAM_64_BYTES = b"\xcf\xfa\xed\xfe"

CPU_TYPE_ARM64 = 0x0100000C
CPU_SUBTYPE_ARM64E = 0x80000002
CPU_SUBTYPE_MASK = 0xFF000000

LC_SEGMENT = 0x1
LC_SYMTAB = 0x2
LC_THREAD = 0x4
LC_UNIXTHREAD = 0x5
LC_LOAD_DYLINKER = 0xE
LC_MAIN = 0x28 | 0x80000000
LC_LOAD_DYLINKER_V2 = 0x8000001C
LC_UUID = 0x1B
LC_CODE_SIGNATURE = 0x1D
LC_SEGMENT_64 = 0x19
LC_ENCRYPTION_INFO_64 = 0x2C
LC_BUILD_VERSION = 0x32
LC_DYLD_INFO_ONLY = 0x22 | 0x80000000

LC_NAMES = {
    LC_SEGMENT: "LC_SEGMENT", LC_SYMTAB: "LC_SYMTAB", LC_THREAD: "LC_THREAD",
    LC_UNIXTHREAD: "LC_UNIXTHREAD", LC_LOAD_DYLINKER: "LC_LOAD_DYLINKER",
    LC_MAIN: "LC_MAIN", LC_UUID: "LC_UUID", LC_CODE_SIGNATURE: "LC_CODE_SIGNATURE",
    LC_SEGMENT_64: "LC_SEGMENT_64", LC_ENCRYPTION_INFO_64: "LC_ENCRYPTION_INFO_64",
    LC_BUILD_VERSION: "LC_BUILD_VERSION", LC_DYLD_INFO_ONLY: "LC_DYLD_INFO_ONLY",
    LC_LOAD_DYLINKER_V2: "LC_LOAD_DYLINKER_V2",
}

PLATFORMS = {1: "macOS", 2: "iOS", 3: "tvOS", 4: "watchOS", 5: "bridgeOS",
             6: "Mac Catalyst", 7: "iOS (simulator)"}


@dataclass
class Section:
    name: str
    segment: str
    address: int
    size: int
    offset: int
    flags: int


@dataclass
class Segment:
    name: str
    address: int
    size: int
    offset: int
    initprot: int
    nsects: int
    sections: List[Section] = field(default_factory=list)


@dataclass
class MachO:
    cpu_type: int
    cpu_subtype: int
    filetype: int
    ncmds: int
    sizeofcmds: int
    flags: int
    segments: List[Segment] = field(default_factory=list)
    uuid: Optional[bytes] = None
    build: Optional[Tuple[int, str, int, int]] = None
    cryptid: Optional[int] = None
    code_signature: Optional[Tuple[int, int]] = None
    load_commands: List[Tuple[int, int]] = field(default_factory=list)
    endian: str = "<"

    # ------------------------------------------------------------------ read
    @classmethod
    def parse(cls, blob: bytes) -> "MachO":
        if len(blob) < 32:
            raise ValueError("not a Mach-O: too short")
        # Compare the first four *bytes*, not a u32 read in some assumed order: reading a
        # big-endian file's magic as little-endian yields exactly MH_MAGIC_64, so a u32
        # comparison cannot tell the two apart.
        head = blob[:4]
        if head == b"\xcf\xfa\xed\xfe":          # MH_MAGIC_64, little-endian
            endian, is64 = "<", True
        elif head == b"\xfe\xed\xfa\xcf":        # MH_MAGIC_64, big-endian
            endian, is64 = ">", True
        elif head == b"\xce\xfa\xed\xfe":        # MH_MAGIC, little-endian
            endian, is64 = "<", False
        elif head == b"\xfe\xed\xfa\xce":        # MH_MAGIC, big-endian
            endian, is64 = ">", False
        else:
            raise ValueError("not a Mach-O: magic %s" % head.hex())
        if not is64:
            raise ValueError("a 32-bit Mach-O is not expected here (magic %#010x)" % magic)

        cpu_type, cpu_subtype, filetype, ncmds, sizeofcmds, flags, _reserved = \
            struct.unpack_from(endian + "7I", blob, 4)
        out = cls(cpu_type=cpu_type, cpu_subtype=cpu_subtype, filetype=filetype,
                  ncmds=ncmds, sizeofcmds=sizeofcmds, flags=flags, endian=endian)

        at = 32
        for _ in range(ncmds):
            if at + 8 > len(blob):
                raise ValueError("Mach-O: load command %d runs past the end" % _)
            cmd, cmdsize = struct.unpack_from(endian + "II", blob, at)
            if cmdsize < 8 or at + cmdsize > len(blob):
                raise ValueError("Mach-O: bad load command size %d" % cmdsize)
            out.load_commands.append((cmd, cmdsize))
            body = blob[at + 8:at + cmdsize]
            if cmd == LC_SEGMENT_64:
                name = body[:16].split(b"\0", 1)[0].decode("latin-1")
                address, size, offset = struct.unpack_from(endian + "QQQ", body, 16)
                _filesize, maxprot, initprot, nsects, _flags = struct.unpack_from(
                    endian + "IIIII", body, 40)
                segment = Segment(name=name, address=address, size=size, offset=offset,
                                  initprot=initprot, nsects=nsects)
                # body starts after cmd/cmdsize, so segname(16) + vmaddr/vmsize/fileoff
                # (24) + filesize/maxprot/initprot/nsects/flags (20) = 60.
                sat = 60
                for _s in range(nsects):
                    if sat + 80 > len(body):
                        break
                    sname = body[sat:sat + 16].split(b"\0", 1)[0].decode("latin-1")
                    segname = body[sat + 16:sat + 32].split(b"\0", 1)[0].decode("latin-1")
                    saddr, ssize = struct.unpack_from(endian + "QQ", body, sat + 32)
                    soffset, _align, _reloff, _nreloc, sflags = struct.unpack_from(
                        endian + "IIIII", body, sat + 48)
                    segment.sections.append(Section(name=sname, segment=segname,
                                                    address=saddr, size=ssize,
                                                    offset=soffset, flags=sflags))
                    sat += 80
                out.segments.append(segment)
            elif cmd == LC_UUID and len(body) >= 16:
                out.uuid = body[:16]
            elif cmd == LC_ENCRYPTION_INFO_64 and len(body) >= 12:
                # cryptoff, cryptsize, cryptid
                _cryptoff, _cryptsize, cryptid = struct.unpack_from(endian + "III", body, 0)
                out.cryptid = cryptid
            elif cmd == LC_CODE_SIGNATURE and len(body) >= 8:
                out.code_signature = struct.unpack_from(endian + "II", body, 0)
            elif cmd == LC_BUILD_VERSION and len(body) >= 16:
                # platform, minos, sdk, ntools
                platform, minos, sdk, ntools = struct.unpack_from(endian + "IIII", body, 0)
                out.build = (platform, PLATFORMS.get(platform, "platform %d" % platform),
                             minos, sdk)
            at += cmdsize
        return out

    @classmethod
    def read(cls, path: str) -> "MachO":
        with open(path, "rb") as fh:
            return cls.parse(fh.read())

    # -------------------------------------------------------------- inspect
    @property
    def is_arm64e(self) -> bool:
        return (self.cpu_type == CPU_TYPE_ARM64
                and (self.cpu_subtype & ~CPU_SUBTYPE_MASK) == 2)

    @property
    def is_kernel(self) -> bool:
        return self.filetype == 12            # MH_KEXT_BUNDLE is 11; kernel is 12

    @property
    def uuid_hex(self) -> str:
        return self.uuid.hex() if self.uuid else "none"

    @property
    def encrypted(self) -> bool:
        return bool(self.cryptid)

    def segment(self, name: str) -> Optional[Segment]:
        for seg in self.segments:
            if seg.name == name:
                return seg
        return None

    def section(self, name: str) -> Optional[Section]:
        for seg in self.segments:
            for sec in seg.sections:
                if sec.name == name:
                    return sec
        return None

    def describe(self) -> str:
        lines = [
            "Mach-O %d-bit, cpu %#x subtype %#x, filetype %d, %d load commands (%d bytes)"
            % (64, self.cpu_type, self.cpu_subtype, self.filetype,
               self.ncmds, self.sizeofcmds),
            "  arm64e        %s" % ("yes" if self.is_arm64e else "no"),
            "  kernel        %s" % ("yes" if self.is_kernel else "no"),
            "  uuid          %s" % self.uuid_hex,
            "  build         %s" % (("%s minos %d.%d.%d sdk %d.%d.%d" % (
                self.build[1], self.build[2] >> 16, (self.build[2] >> 8) & 0xFF,
                self.build[2] & 0xFF, self.build[3] >> 16, (self.build[3] >> 8) & 0xFF,
                self.build[3] & 0xFF)) if self.build else "not stated"),
            "  encrypted     %s (cryptid %s)" % ("yes" if self.encrypted else "no", self.cryptid),
            "  code signature %s" % ("present at %#x, %d bytes" % self.code_signature
                                     if self.code_signature else "none"),
            "  segments:",
        ]
        for seg in self.segments:
            lines.append("    %-12s %#012x %#012x  %d sections" % (
                seg.name, seg.address, seg.size, len(seg.sections)))
        return "\n".join(lines)
