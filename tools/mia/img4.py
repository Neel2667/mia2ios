"""Apple boot images: IMG3 and IMG4.

iOS's own boot chain does not hand the kernel a file.  It hands it a *payload*: an
image wrapped in a manifest of hashes and a signature, which the boot ROM or iBoot
checks before it runs.  To get an iOS userland onto this phone the project has to take
those payloads apart on a PC -- the kernel cache out of the restore image, the device
tree out of the same place -- so being able to read them is a prerequisite, not a
side quest.

Two containers matter:

* **IMG3** -- the older one, used up to the A10.  A flat header::

      u32 magic  0x496D6733  ('Img3')
      u32 size   total, including the header
      u32 type   a fourcc: 'krnl', 'ibot', 'dtre', 'apple', ...
      u32 data_size
      u8  data[data_size]

* **IMG4** -- what everything since the A11 uses, and what an iOS 16 restore image is
  full of.  It is DER-encoded ASN.1, so there is no fixed header to parse: the only
  honest way to read one is to walk the ASN.1 tree.  That is what this module does, and
  it reports the tree rather than guessing at field meanings it cannot verify.
"""

from __future__ import annotations

import struct
from dataclasses import dataclass, field
from typing import List, Optional, Tuple

IMG3_MAGIC = 0x496D6733
IMG3_HEADER_SIZE = 16

# The fourccs a kernel cache or a boot image is labelled with.
IMG3_TYPES = {
    b"krnl": "kernel",
    b"ibot": "iBoot",
    b"ibec": "iBoot (recovery)",
    b"illb": "low-level bootloader",
    b"dtre": "device tree",
    b"rdsk": "ramdisk",
    b"apple": "Apple image",
    b"img3": "IMG3 container",
    b"logo": "boot logo",
    b"battery": "battery",
    b"ferm": "firmware",
    b"sepf": "SEP firmware",
}

TAG_NAMES = {
    0x01: "BOOLEAN", 0x02: "INTEGER", 0x03: "BIT STRING", 0x04: "OCTET STRING",
    0x05: "NULL", 0x06: "OBJECT IDENTIFIER", 0x0C: "UTF8String", 0x13: "PrintableString",
    0x16: "IA5String", 0x17: "UTCTime", 0x18: "GENERALIZEDTIME", 0x30: "SEQUENCE",
    0x31: "SET", 0xA0: "[0] IMPLICIT", 0xA1: "[1] IMPLICIT", 0xA2: "[2] IMPLICIT",
    0xA3: "[3] IMPLICIT", 0x81: "[1] PRIMITIVE", 0x82: "[2] PRIMITIVE",
}


# --------------------------------------------------------------------------
@dataclass
class DerNode:
    """One node of an ASN.1 DER tree."""
    tag: int
    value: bytes = b""
    children: List["DerNode"] = field(default_factory=list)
    offset: int = 0
    header_len: int = 0

    @property
    def constructed(self) -> bool:
        return bool(self.tag & 0x20)

    @property
    def name(self) -> str:
        return TAG_NAMES.get(self.tag, "TAG %#04x" % self.tag)

    @property
    def total_len(self) -> int:
        return self.header_len + len(self.value)

    def dts(self, indent: int = 0) -> str:
        pad = "  " * indent
        if self.children:
            out = ["%s%s (offset %#x)" % (pad, self.name, self.offset)]
            out.extend(kid.dts(indent + 1) for kid in self.children)
            return "\n".join(out)
        shown = self.value
        if len(shown) > 32:
            shown = shown[:32]
            suffix = "..."
        else:
            suffix = ""
        text = shown.hex() if shown else ""
        printable = "".join(chr(b) if 32 <= b < 127 else "." for b in shown)
        return "%s%s (%d bytes) %s%s   |%s|" % (
            pad, self.name, len(self.value), text[:96], suffix, printable[:48])


def der_parse(blob: bytes, offset: int = 0) -> Tuple[DerNode, int]:
    """Parse one DER element at ``offset``; return it and the offset just past it."""
    if offset + 2 > len(blob):
        raise ValueError("DER: truncated tag/length at %#x" % offset)
    start = offset
    tag = blob[offset]
    offset += 1
    if tag & 0x1F == 0x1F:                      # high-tag-number form
        while offset < len(blob):
            byte = blob[offset]
            offset += 1
            tag = (tag << 8) | byte
            if not byte & 0x80:
                break
    first = blob[offset]
    offset += 1
    if first & 0x80:
        count = first & 0x7F
        if count == 0 or count > 4 or offset + count > len(blob):
            raise ValueError("DER: bad long-form length at %#x" % start)
        length = int.from_bytes(blob[offset:offset + count], "big")
        offset += count
    else:
        length = first
    if offset + length > len(blob):
        raise ValueError("DER: element at %#x says %d bytes, only %d left"
                         % (start, length, len(blob) - offset))
    value = blob[offset:offset + length]
    node = DerNode(tag=tag, value=value, offset=start, header_len=offset - start)
    if node.constructed:
        at = offset
        end = offset + length
        while at < end:
            child, at = der_parse(blob, at)
            node.children.append(child)
    return node, offset + length


def der_tree(blob: bytes) -> List[DerNode]:
    """Every top-level DER element in ``blob``."""
    out = []
    at = 0
    while at < len(blob):
        node, at = der_parse(blob, at)
        out.append(node)
    return out


# --------------------------------------------------------------------------
@dataclass
class Img3:
    """One IMG3 image."""
    type: str
    data: bytes
    size: int
    offset: int = 0
    magic: int = IMG3_MAGIC

    @property
    def kind(self) -> str:
        return IMG3_TYPES.get(self.type.encode("latin-1"), "unknown (%r)" % self.type)

    @classmethod
    def parse(cls, blob: bytes, offset: int = 0) -> "Img3":
        if len(blob) < offset + IMG3_HEADER_SIZE:
            raise ValueError("IMG3: too short at %#x" % offset)
        magic, size, type_raw, data_size = struct.unpack_from(">4I", blob, offset)
        if magic != IMG3_MAGIC:
            raise ValueError("IMG3: magic %#010x is not 'Img3'" % magic)
        type_name = type_raw.to_bytes(4, "big").decode("latin-1")
        start = offset + IMG3_HEADER_SIZE
        return cls(type=type_name, data=blob[start:start + data_size], size=size, offset=offset)

    @property
    def end(self) -> int:
        return self.offset + self.size


def find_img3(blob: bytes) -> List[Img3]:
    """Every IMG3 image in a blob, found by magic rather than by assumption.

    A restore image's payload is a concatenation of these, so scanning is the only way
    to enumerate them without knowing the container in advance.
    """
    magic = struct.pack(">I", IMG3_MAGIC)
    out: List[Img3] = []
    at = 0
    while True:
        at = blob.find(magic, at)
        if at < 0:
            break
        try:
            out.append(Img3.parse(blob, at))
        except ValueError:
            pass
        at += 4
    return out


def is_img4(blob: bytes) -> bool:
    """IMG4 is DER, so it starts with a SEQUENCE tag (0x30) and a length."""
    return len(blob) >= 4 and blob[0] == 0x30 and blob[1] in (0x82, 0x83, 0x84, 0x81)


def is_img3(blob: bytes) -> bool:
    return len(blob) >= 4 and struct.unpack(">I", blob[:4])[0] == IMG3_MAGIC


def describe(blob: bytes, limit: int = 12) -> str:
    """What this blob is, and what is inside it."""
    lines: List[str] = []
    if is_img3(blob):
        image = Img3.parse(blob)
        lines.append("IMG3 image, type %r (%s), %d bytes of data, %d total"
                     % (image.type, image.kind, len(image.data), image.size))
        return "\n".join(lines)
    if is_img4(blob):
        tree = der_tree(blob)
        lines.append("IMG4 (DER ASN.1): %d top-level element(s)" % len(tree))
        for node in tree:
            lines.append(node.dts(1))
        inner = find_img3(blob)
        if inner:
            lines.append("  contains %d IMG3 image(s): %s"
                         % (len(inner), ", ".join(i.type for i in inner)))
        return "\n".join(lines)
    lines.append("not an IMG3 or IMG4 image (first bytes %s)" % blob[:8].hex())
    inner = find_img3(blob)
    if inner:
        lines.append("  but it contains %d IMG3 image(s): %s"
                     % (len(inner), ", ".join(i.type for i in inner)))
    return "\n".join(lines)


def extract_img3(blob: bytes, wanted: str) -> Optional[bytes]:
    """The data of the first IMG3 image of a given type, or None."""
    for image in find_img3(blob):
        if image.type == wanted:
            return image.data
    return None
