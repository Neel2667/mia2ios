"""Assemble the boot shim with Keystone, so no cross toolchain is needed.

A boot shim is the one piece of a port that really is assembly: it runs before there is
a stack, a heap or a C library, and it has to be exact about which register it touches.
Writing it in C would need an ``aarch64`` cross compiler on every machine that wants to
build a boot image, which is a large dependency for a few hundred bytes.

Keystone assembles AArch64 natively on any host, so ``mia shim`` builds the shim
anywhere Python runs.  The output is a flat binary that can be loaded at any address;
the VM loads it at 0x84000000 and the phone would get it from a boot image.
"""

from __future__ import annotations

import os
import re
from typing import Optional

try:
    from keystone import Ks, KS_ARCH_ARM64, KS_MODE_LITTLE_ENDIAN
except ImportError:                                   # pragma: no cover
    Ks = None

DEFAULT_SRC = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(
    os.path.abspath(__file__)))), "vm", "shim.S")


class AssembleError(Exception):
    pass


def strip_comments(source: str) -> str:
    """Remove ``//`` comments, keeping line structure so Keystone's errors line up."""
    out = []
    for line in source.splitlines():
        # Keystone's lexer does not understand '//'; '#' is its comment character.
        stripped = re.sub(r"//.*$", "", line)
        out.append(stripped)
    return "\n".join(out)


def assemble(source: str) -> bytes:
    """Assemble AArch64 assembly text into a flat binary."""
    if Ks is None:
        raise AssembleError("keystone-engine is not installed: pip install keystone-engine")
    ks = Ks(KS_ARCH_ARM64, KS_MODE_LITTLE_ENDIAN)
    try:
        code, count = ks.asm(strip_comments(source))
    except Exception as exc:                          # Keystone raises KsError
        raise AssembleError("the shim did not assemble: %s" % exc) from exc
    if not code:
        raise AssembleError("the shim assembled to nothing")
    return bytes(code)


def build(src: str = DEFAULT_SRC) -> bytes:
    with open(src, "r", encoding="utf-8") as fh:
        return assemble(fh.read())


def disassemble(blob: bytes, base: int = 0, limit: Optional[int] = None) -> str:
    """Render the shim back as instructions, for checking what was built."""
    try:
        from capstone import Cs, CS_ARCH_ARM64, CS_MODE_ARM
    except ImportError:                               # pragma: no cover
        return "(capstone is not installed)"
    md = Cs(CS_ARCH_ARM64, CS_MODE_ARM)
    lines = []
    for index, insn in enumerate(md.disasm(blob, base)):
        if limit is not None and index >= limit:
            break
        lines.append("%#010x  %-8s %s" % (insn.address, insn.mnemonic, insn.op_str))
    return "\n".join(lines)
