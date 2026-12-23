"""The phone's partition table: what is where, and which slot is which.

``fastboot boot`` writes nothing, but the phone still has to be *read*: the vendor
firmware comes off the phone's own ``persist``, ``modem``, ``fsg`` and ``boot``
partitions, and a port that cannot say which partition is which cannot ask the user to
pull the right ones.  This module reads a GPT dump and reports the layout, including
the A/B slots that Android 10 (the Mi A2's last release) uses.

It also reads the A/B slot metadata out of the ``misc`` partition, because "which slot
is active" is the first question when a phone stops booting after an experiment.
"""

from __future__ import annotations

import struct
import uuid
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Tuple

GPT_SIGNATURE = b"EFI PART"
PROTECTIVE_MBR_SIGNATURE = b"\x55\xaa"
LBA_SIZE = 512

# The GUIDs Android uses for its own partitions.
ANDROID_TYPES = {
    "b0e65050-e9b5-4433-87c0-68b6b72699c7": "Android basic data",
    "49f4d17b-4e6f-9186-d5fe74a1cfde": "Android A/B metadata",
    "19a5a1a5-c2a0-4a3a-9d0b-7d9c8a4f8b8c": "Android misc",
    "25654838-3c8e-4f3d-9d0b-7d9c8a4f8b8c": "Android boot",
    "6b9748d8-6d1f-4f3d-9d0b-7d9c8a4f8b8c": "Android boot (alt)",
    "e6a5b3e8-4d5f-4f3d-9d0b-7d9c8a4f8b8c": "Android recovery",
    "0fc63daf-8483-4772-8e79-3d69d8477de4": "Linux filesystem",
    "2168614c-6c1f-11d2-8e39-00a0c969723b": "Microsoft basic data",
}

CONTROL_BLOCK_MAGIC = b"ABL"


@dataclass
class Partition:
    index: int
    name: str
    type_guid: str
    unique_guid: str
    first_lba: int
    last_lba: int
    attributes: int
    sector_size: int = LBA_SIZE

    @property
    def offset(self) -> int:
        return self.first_lba * self.sector_size

    @property
    def size(self) -> int:
        return (self.last_lba - self.first_lba + 1) * self.sector_size

    @property
    def kind(self) -> str:
        return ANDROID_TYPES.get(self.type_guid.lower(), self.type_guid)

    @property
    def slot(self) -> Optional[str]:
        for suffix in ("_a", "_b"):
            if self.name.endswith(suffix):
                return suffix[1]
        return None

    @property
    def base_name(self) -> str:
        return self.name[:-2] if self.slot else self.name


@dataclass
class Gpt:
    sector_size: int = LBA_SIZE
    disk_guid: str = ""
    first_usable_lba: int = 0
    last_usable_lba: int = 0
    partitions: List[Partition] = field(default_factory=list)
    warnings: List[str] = field(default_factory=list)

    # ------------------------------------------------------------------ read
    @classmethod
    def parse(cls, blob: bytes) -> "Gpt":
        if len(blob) < 2 * LBA_SIZE:
            raise ValueError("not a GPT: the blob is too short")
        if blob[510:512] != PROTECTIVE_MBR_SIGNATURE:
            raise ValueError("not a GPT: no protective MBR signature at 0x1fe")
        header = blob[LBA_SIZE:2 * LBA_SIZE]
        if header[:8] != GPT_SIGNATURE:
            raise ValueError("not a GPT: no 'EFI PART' signature at LBA 1")

        (_sig, revision, header_size, _crc, _reserved, current_lba, _backup_lba,
         first_usable, last_usable, disk_guid_raw, entry_lba, num_entries,
         entry_size, _entry_crc) = struct.unpack("<8sIIIIQQQQ16sQIII", header[:92])
        if revision >> 16 != 1:
            raise ValueError("GPT revision %#x is not 1.x" % revision)

        out = cls(sector_size=LBA_SIZE, disk_guid=str(uuid.UUID(bytes_le=disk_guid_raw)),
                  first_usable_lba=first_usable, last_usable_lba=last_usable)
        if entry_size < 128:
            raise ValueError("partition entry size %d is smaller than the spec's 128" % entry_size)
        at = entry_lba * LBA_SIZE
        for index in range(num_entries):
            entry = blob[at:at + entry_size]
            at += entry_size
            if len(entry) < 128:
                out.warnings.append("partition entry %d is truncated" % index)
                break
            type_guid = str(uuid.UUID(bytes_le=entry[:16]))
            unique_guid = str(uuid.UUID(bytes_le=entry[16:32]))
            if type_guid == "00000000-0000-0000-0000-000000000000":
                continue                    # unused entry
            first, last = struct.unpack_from("<QQ", entry, 32)
            attributes = struct.unpack_from("<Q", entry, 48)[0]
            name = entry[56:128].decode("utf-16-le", "replace").rstrip("\0")
            out.partitions.append(Partition(index=index, name=name, type_guid=type_guid,
                                            unique_guid=unique_guid, first_lba=first,
                                            last_lba=last, attributes=attributes))
        if current_lba != 1:
            out.warnings.append("the header is not at LBA 1 (it says %d)" % current_lba)
        return out

    @classmethod
    def read(cls, path: str) -> "Gpt":
        with open(path, "rb") as fh:
            return cls.parse(fh.read())

    # ---------------------------------------------------------------- query
    def by_name(self, name: str) -> List[Partition]:
        return [p for p in self.partitions if p.name == name]

    def base_names(self) -> List[str]:
        seen: List[str] = []
        for partition in self.partitions:
            if partition.base_name not in seen:
                seen.append(partition.base_name)
        return seen

    def slots(self) -> Dict[str, Dict[str, Partition]]:
        """``{slot: {base name: partition}}`` for every partition that has an A/B pair."""
        out: Dict[str, Dict[str, Partition]] = {"a": {}, "b": {}}
        for partition in self.partitions:
            if partition.slot:
                out[partition.slot][partition.base_name] = partition
        return out

    def ab_pairs(self) -> List[str]:
        return sorted(n for n in self.base_names()
                      if self.by_name(n + "_a") and self.by_name(n + "_b"))

    # --------------------------------------------------------------- report
    def describe(self, minimum_size: int = 0) -> str:
        lines = ["GPT, %d partitions, disk %s" % (len(self.partitions), self.disk_guid)]
        for partition in self.partitions:
            if partition.size < minimum_size:
                continue
            lines.append("  %-22s %-10s %8d sectors  %#010x  %s" % (
                partition.name or "(unnamed)",
                "slot %s" % partition.slot if partition.slot else "",
                partition.last_lba - partition.first_lba + 1,
                partition.offset, partition.kind))
        if self.warnings:
            lines.append("warnings:")
            lines.extend("  - " + w for w in self.warnings)
        return "\n".join(lines)


@dataclass
class SlotMetadata:
    """One slot's entry in the A/B metadata block of ``misc``."""
    magic: str = ""
    slot_suffix: str = ""
    nb_slot: int = 0
    crc: int = 0

    @property
    def active(self) -> bool:
        return self.nb_slot & 1 == 1


def read_slot_metadata(blob: bytes) -> List[SlotMetadata]:
    """The two slot entries of an A/B ``misc`` partition, best effort.

    The layout is ``control_block { char magic[32]; slot_metadata slot_info[2]; }`` with
    ``slot_metadata { char ablation[32]; char slot_suffix[4]; uint8_t nb_slot; uint8_t crc; }``.
    Anything that does not start with the magic is reported as absent rather than guessed.
    """
    if len(blob) < 32 or not blob.startswith(CONTROL_BLOCK_MAGIC):
        return []
    out = []
    at = 32
    for _ in range(2):
        if at + 38 > len(blob):
            break
        magic = blob[at:at + 32].split(b"\0", 1)[0].decode("latin-1")
        suffix = blob[at + 32:at + 36].split(b"\0", 1)[0].decode("latin-1")
        nb_slot, crc = struct.unpack_from("<BB", blob, at + 36)
        out.append(SlotMetadata(magic=magic, slot_suffix=suffix, nb_slot=nb_slot, crc=crc))
        at += 38
    return out


def partitions_for_firmware(gpt: Gpt) -> List[Tuple[str, Partition]]:
    """The partitions a port needs off the phone, in the order to pull them.

    These carry the vendor's calibration and the firmware the port's drivers load; they
    are the phone's own and are never committed to a repository.

    A/B partitions are matched by their base name, so ``boot_a`` is found by asking for
    ``boot``: on a phone with slots, the partition the user has to pull is the one with
    the suffix, and a tool that only matched the exact name would silently find nothing.
    """
    wanted = ("persist", "modem", "modemst1", "modemst2", "fsg", "fsc", "boot", "dtbo",
              "vbmeta", "vendor", "dsp", "cdsp", "xbl", "xbl_config")
    by_base: Dict[str, List[Partition]] = {}
    for partition in gpt.partitions:
        by_base.setdefault(partition.base_name, []).append(partition)
    out = []
    for name in wanted:
        for partition in by_base.get(name, ()):
            out.append((partition.name, partition))
    return out
