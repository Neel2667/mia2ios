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
from typing import Dict, Optional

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


def assemble(source: str, symbols: Optional[Dict[str, int]] = None) -> bytes:
    """Assemble AArch64 assembly text into a flat binary.

    ``symbols`` substitutes ``@@name@@`` in the source with a number.  Keystone does not
    resolve a forward reference to a label, and the Image header's ``image_size`` is
    exactly that -- it names a label that only exists once the image is complete.  So the
    header is written as a placeholder and filled in on a second pass (:func:`build`).
    """
    if Ks is None:
        raise AssembleError("keystone-engine is not installed: pip install keystone-engine")
    if symbols:
        for name, value in symbols.items():
            source = source.replace("@@%s@@" % name, "%#x" % value)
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
        source = fh.read()
    if "@@image_size@@" not in source:
        return assemble(source)
    # Two passes: the first gives the size, the second writes it into the header.  The
    # substitution changes the text, not the bytes it assembles to, so the size is stable
    # -- and a size that moved would be a bug worth seeing.
    first = assemble(source, {"image_size": 0})
    second = assemble(source, {"image_size": len(first)})
    if len(first) != len(second):
        raise AssembleError("the image size moved between passes (%d then %d)"
                            % (len(first), len(second)))
    return second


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
