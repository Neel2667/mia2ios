"""Flattened Device Tree: parse, inspect and rewrite a .dtb.

A .dtb is what a Qualcomm phone hands the kernel: the phone's own description of its
hardware.  Every address in this project that is claimed to be "the phone's" is read
out of a tree, never written down by hand, so reading trees correctly is the first job.

The format (Devicetree Specification, chapter "Flattened Format")::

    header        magic, totalsize, off_dt_struct, off_dt_strings,
                  off_mem_rsvmap, version, last_comp_version, boot_cpuid_phys,
                  size_dt_strings, size_dt_struct            (all big-endian u32)
    mem rsvmap    (u64 address, u64 size) pairs, ended by (0, 0)
    struct block  FDT_BEGIN_NODE / FDT_END_NODE / FDT_PROP / FDT_NOP / FDT_END
    strings block NUL-terminated property names, shared by the struct block

This module is dependency-free on purpose: the tool has to run on a phone's own
recovery shell as well as on a build host, so it cannot ask for ``libfdt`` or ``dtc``.

The writer re-serialises a tree that was parsed, with a deduplicated string block.
That is enough to patch a vendor tree in place -- which is how this project adds the
``/memory`` node the bootloader would otherwise fill, and the ``platform`` node the
XNU loader reads -- without recompiling it from source.
"""

from __future__ import annotations

import struct
from typing import Dict, Iterator, List, Optional, Tuple

FDT_MAGIC = 0xD00DFEED
FDT_BEGIN_NODE = 0x1
FDT_END_NODE = 0x2
FDT_PROP = 0x3
FDT_NOP = 0x4
FDT_END = 0x9

FDT_VERSION = 17
FDT_LAST_COMP_VERSION = 16


class FdtError(Exception):
    """The blob is not a device tree, or is one this reader cannot walk."""


class Node:
    """One node of the tree.

    ``props`` maps a property name to its raw bytes.  The phone's trees use the raw
    big-endian cell encoding for numbers, so the helpers below decode them; nothing
    here guesses a width.
    """

    __slots__ = ("name", "parent", "props", "children")

    def __init__(self, name: str, parent: Optional["Node"] = None) -> None:
        self.name = name
        self.parent = parent
        self.props: Dict[str, bytes] = {}
        self.children: List["Node"] = []

    # -- navigation ---------------------------------------------------------
    @property
    def path(self) -> str:
        """The node's full path, e.g. ``/soc/qcom,smem@86000000``."""
        if self.parent is None:
            return "/"
        parent = self.parent.path
        return (parent if parent.endswith("/") else parent + "/") + self.name

    @property
    def unit_address(self) -> Optional[str]:
        """The ``@unit-address`` of the node's name, if it has one."""
        return self.name.split("@", 1)[1] if "@" in self.name else None

    def child(self, name: str) -> Optional["Node"]:
        for kid in self.children:
            if kid.name == name or kid.name.split("@", 1)[0] == name:
                return kid
        return None

    def walk(self) -> Iterator["Node"]:
        """Every node below this one, including it, in tree order."""
        yield self
        for kid in self.children:
            yield from kid.walk()

    # -- properties ---------------------------------------------------------
    def get(self, name: str, default: Optional[bytes] = None) -> Optional[bytes]:
        return self.props.get(name, default)

    def has(self, name: str) -> bool:
        return name in self.props

    def set(self, name: str, value: bytes) -> None:
        self.props[name] = value

    def u32(self, name: str, index: int = 0) -> Optional[int]:
        raw = self.props.get(name)
        if raw is None or len(raw) < (index + 1) * 4:
            return None
        return struct.unpack_from(">I", raw, index * 4)[0]

    def u64(self, name: str, index: int = 0) -> Optional[int]:
        raw = self.props.get(name)
        if raw is None or len(raw) < (index + 1) * 8:
            return None
        return struct.unpack_from(">Q", raw, index * 8)[0]

    def cells(self, name: str) -> List[int]:
        """A property as a list of big-endian u32 cells."""
        raw = self.props.get(name, b"")
        if len(raw) % 4:
            raw = raw[: len(raw) - (len(raw) % 4)]
        return list(struct.unpack(">%dI" % (len(raw) // 4), raw)) if raw else []

    def string(self, name: str) -> Optional[str]:
        raw = self.props.get(name)
        if raw is None:
            return None
        return raw.split(b"\0", 1)[0].decode("utf-8", "replace")

    def stringlist(self, name: str) -> List[str]:
        raw = self.props.get(name, b"")
        return [p.decode("utf-8", "replace") for p in raw.split(b"\0") if p]

    def phandle(self, name: str) -> Optional[int]:
        """A property holding a single phandle (``<N>``)."""
        cells = self.cells(name)
        return cells[0] if cells else None

    # -- editing ------------------------------------------------------------
    def add_child(self, name: str) -> "Node":
        kid = Node(name, self)
        self.children.append(kid)
        return kid

    def drop(self, name: str) -> bool:
        for i, kid in enumerate(self.children):
            if kid.name == name:
                del self.children[i]
                return True
        return False

    # -- rendering ----------------------------------------------------------
    def dts(self, indent: int = 0, depth: Optional[int] = None) -> str:
        """A .dts-shaped rendering, for humans reading a tree off a phone."""
        pad = "\t" * indent
        unit = f"@{self.unit_address}" if self.unit_address else ""
        if self.parent is None:
            unit = ""
        out = [f"{pad}{self.name.split('@', 1)[0]}{unit} {{"]
        for name, value in self.props.items():
            out.append(f"{pad}\t{name} = {render_value(value)};")
        for kid in self.children:
            out.append(kid.dts(indent + 1, depth))
        out.append(f"{pad}}};")
        return "\n".join(out)

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return f"<Node {self.path} props={len(self.props)} children={len(self.children)}>"


def render_value(value: bytes) -> str:
    """How a property's bytes look in .dts: a string, a number list, or bytes."""
    if not value:
        return ""
    try:
        text = value.decode("utf-8")
    except UnicodeDecodeError:
        return "<" + " ".join("%02x" % b for b in value) + ">"
    if all(32 <= ord(c) < 127 or c in "\0\t" for c in text):
        parts = [p for p in text.split("\0") if p]
        if len(parts) == 1:
            return '"%s"' % parts[0]
        return ", ".join('"%s"' % p for p in parts)
    if len(value) % 4 == 0:
        return "<" + " ".join("0x%08x" % c for c in struct.unpack(">%dI" % (len(value) // 4), value)) + ">"
    return "<" + " ".join("%02x" % b for b in value) + ">"


def encode_u32(*cells: int) -> bytes:
    return b"".join(struct.pack(">I", c & 0xFFFFFFFF) for c in cells)


def encode_u64(*cells: int) -> bytes:
    return b"".join(struct.pack(">Q", c & 0xFFFFFFFFFFFFFFFF) for c in cells)


def encode_string(text: str) -> bytes:
    return text.encode("utf-8") + b"\0"


def encode_stringlist(*texts: str) -> bytes:
    return b"".join(encode_string(t) for t in texts)


def encode_phandle(*cells: int) -> bytes:
    return encode_u32(*cells)


class Fdt:
    """A whole device tree: header, reservation map and the node tree."""

    def __init__(self) -> None:
        self.root = Node("")
        self.reservations: List[Tuple[int, int]] = []
        self.version = FDT_VERSION
        self.boot_cpuid_phys = 0

    # ------------------------------------------------------------------ read
    @classmethod
    def parse(cls, blob: bytes) -> "Fdt":
        if len(blob) < 40:
            raise FdtError("too short to be a device tree")
        (magic, totalsize, off_struct, off_strings, off_rsv, version,
         last_comp, boot_cpuid, size_strings, size_struct) = struct.unpack(">10I", blob[:40])
        if magic != FDT_MAGIC:
            raise FdtError("not a flattened device tree (magic %#x)" % magic)
        if version < 17 or last_comp > 16:
            raise FdtError("device tree version %d (last compatible %d) is not supported"
                           % (version, last_comp))
        if totalsize > len(blob):
            raise FdtError("header says %d bytes, the blob is %d" % (totalsize, len(blob)))
        if not (0 <= off_struct and off_struct + size_struct <= totalsize):
            raise FdtError("the struct block is outside the blob")
        if not (0 <= off_strings and off_strings + size_strings <= totalsize):
            raise FdtError("the strings block is outside the blob")

        fdt = cls()
        fdt.version = version
        fdt.boot_cpuid_phys = boot_cpuid
        fdt.reservations = _parse_reservations(blob, off_rsv, totalsize)

        strings = blob[off_strings:off_strings + size_strings]
        struct_block = blob[off_struct:off_struct + size_struct]

        # The first FDT_BEGIN_NODE *is* the root: a .dtb has no node above it.  Reading
        # it as a child of a synthetic root puts every real path one level too deep,
        # which is how "/cpus" and "/reserved-memory" appear to be missing.
        stack: List[Node] = []
        at = 0
        while at + 4 <= len(struct_block):
            (token,) = struct.unpack_from(">I", struct_block, at)
            at += 4
            if token == FDT_BEGIN_NODE:
                end = struct_block.index(b"\0", at)
                name = struct_block[at:end].decode("utf-8", "replace")
                at = (end + 4) & ~3
                if not stack:
                    # The root node keeps the empty name the format gives it.
                    fdt.root.name = name
                    stack.append(fdt.root)
                    continue
                kid = Node(name, stack[-1])
                stack[-1].children.append(kid)
                stack.append(kid)
            elif token == FDT_END_NODE:
                if not stack:
                    raise FdtError("an END_NODE with no node open")
                stack.pop()
            elif token == FDT_PROP:
                length, name_off = struct.unpack_from(">II", struct_block, at)
                at += 8
                if name_off >= len(strings):
                    raise FdtError("property name offset %d is outside the strings block" % name_off)
                end = strings.index(b"\0", name_off)
                name = strings[name_off:end].decode("utf-8", "replace")
                stack[-1].props[name] = struct_block[at:at + length]
                at = (at + length + 3) & ~3
            elif token == FDT_NOP:
                continue
            elif token == FDT_END:
                if stack:
                    raise FdtError("the tree ended with %d nodes still open" % len(stack))
                return fdt
            else:
                raise FdtError("unknown token %#x at offset %d" % (token, at - 4))
        raise FdtError("the struct block ended without FDT_END")

    @classmethod
    def from_file(cls, path: str) -> "Fdt":
        with open(path, "rb") as fh:
            return cls.parse(fh.read())

    # ----------------------------------------------------------------- write
    def to_bytes(self) -> bytes:
        strings: Dict[str, int] = {}
        blob_strings = bytearray()

        def intern(name: str) -> int:
            if name not in strings:
                strings[name] = len(blob_strings)
                blob_strings.extend(name.encode("utf-8") + b"\0")
            return strings[name]

        body = bytearray()
        self._emit(self.root, body, intern)
        body.extend(struct.pack(">I", FDT_END))

        rsv = bytearray()
        for address, size in self.reservations:
            rsv.extend(struct.pack(">QQ", address, size))
        rsv.extend(struct.pack(">QQ", 0, 0))

        header_size = 40
        # The reservation block is 8-byte aligned in the file.
        off_rsv = header_size
        off_struct = (off_rsv + len(rsv) + 3) & ~3
        off_strings = (off_struct + len(body) + 3) & ~3
        totalsize = off_strings + len(blob_strings)

        out = bytearray(totalsize)
        struct.pack_into(">10I", out, 0, FDT_MAGIC, totalsize, off_struct,
                         off_strings, off_rsv, self.version, FDT_LAST_COMP_VERSION,
                         self.boot_cpuid_phys, len(blob_strings), len(body))
        out[off_rsv:off_rsv + len(rsv)] = rsv
        out[off_struct:off_struct + len(body)] = body
        out[off_strings:off_strings + len(blob_strings)] = blob_strings
        return bytes(out)

    def _emit(self, node: Node, body: bytearray, intern) -> None:
        body.extend(struct.pack(">I", FDT_BEGIN_NODE))
        name = node.name.encode("utf-8") + b"\0"
        body.extend(name + b"\0" * (-len(name) % 4))
        for prop, value in node.props.items():
            body.extend(struct.pack(">III", FDT_PROP, len(value), intern(prop)))
            body.extend(value + b"\0" * (-len(value) % 4))
        for kid in node.children:
            self._emit(kid, body, intern)
        body.extend(struct.pack(">I", FDT_END_NODE))

    def to_file(self, path: str) -> None:
        with open(path, "wb") as fh:
            fh.write(self.to_bytes())

    # -------------------------------------------------------------- queries
    def node(self, path: str) -> Optional[Node]:
        """Look a node up by its full path."""
        return self.find(path)

    def find(self, path: str) -> Optional[Node]:
        if path in ("/", ""):
            return self.root
        cur = self.root
        for part in path.strip("/").split("/"):
            cur = cur.child(part)
            if cur is None:
                return None
        return cur

    def by_compatible(self, *compatibles: str) -> List[Node]:
        """Every node whose ``compatible`` lists one of ``compatibles``."""
        wanted = set(compatibles)
        return [n for n in self.root.walk()
                if wanted & set(n.stringlist("compatible"))]

    def by_leaf(self, leaf: str) -> List[Node]:
        """Every node whose name (before any ``@unit``) is ``leaf``."""
        return [n for n in self.root.walk() if n.name.split("@", 1)[0] == leaf]

    def __iter__(self) -> Iterator[Node]:
        return self.root.walk()


def _parse_reservations(blob: bytes, off: int, totalsize: int) -> List[Tuple[int, int]]:
    out: List[Tuple[int, int]] = []
    at = off
    while at + 16 <= totalsize:
        address, size = struct.unpack_from(">QQ", blob, at)
        at += 16
        if address == 0 and size == 0:
            break
        out.append((address, size))
    return out


# --------------------------------------------------------------------- cells
def address_cells(node: Node) -> int:
    """``#address-cells`` for ``node``'s own ``reg``: its **parent's**.

    This is the one rule that is easy to get backwards, and it matters here: the Mi A2's
    SPMI arbiter declares ``#address-cells = <2>`` for its *children* (the PMIC
    peripherals) while its own ``reg`` is a list of ``(u32, u32)`` pairs.  Reading the
    node's own value turns ``0x0800f000, 0x1000`` into one bogus 64-bit address.
    """
    cur: Optional[Node] = node.parent
    while cur is not None:
        value = cur.get("#address-cells")
        if value is not None:
            return struct.unpack(">I", value[:4])[0]
        cur = cur.parent
    return 2


def size_cells(node: Node) -> int:
    cur: Optional[Node] = node.parent
    while cur is not None:
        value = cur.get("#size-cells")
        if value is not None:
            return struct.unpack(">I", value[:4])[0]
        cur = cur.parent
    return 1


def parse_unit(text: str) -> Optional[int]:
    """A node's ``@unit-address`` as a number.

    Qualcomm's trees write unit addresses as bare hex (``sdhci@c0c4000``), which is not
    a valid Python base-0 literal.  Try base 0 first so a decimal unit address still
    works, then fall back to hex.
    """
    try:
        return int(text, 0)
    except ValueError:
        try:
            return int(text, 16)
        except ValueError:
            return None


def named_reg(node: Node) -> Dict[str, Tuple[int, int]]:
    """``reg`` as a name -> (address, size) map, via ``reg-names`` when the node has it.

    Qualcomm's trees list several windows in one node without names (the SPMI arbiter's
    five), and name them when the order is not obvious.  Names are the only reliable
    way to pick "the observer window" out of five tuples, so they win when present.
    """
    tuples = reg_tuples(node)
    names = node.stringlist("reg-names")
    out: Dict[str, Tuple[int, int]] = {}
    for index, (address, size) in enumerate(tuples):
        out[names[index] if index < len(names) else str(index)] = (address, size)
    return out


def reg_tuples(node: Node) -> List[Tuple[int, int]]:
    """The ``reg`` property as ``(address, size)`` pairs.

    ``#address-cells``/``#size-cells`` are inherited from the nearest ancestor that
    states them, which is what the spec says and what Qualcomm's trees rely on.
    """
    raw = node.get("reg")
    if raw is None:
        return []
    ac, sc = address_cells(node), size_cells(node)
    stride = 4 * (ac + sc)
    if stride == 0 or len(raw) % stride:
        return []
    out = []
    for at in range(0, len(raw), stride):
        address = int.from_bytes(raw[at:at + 4 * ac], "big")
        size = int.from_bytes(raw[at + 4 * ac:at + stride], "big")
        out.append((address, size))
    return out


def first_reg(node: Node) -> Optional[Tuple[int, int]]:
    tuples = reg_tuples(node)
    return tuples[0] if tuples else None
