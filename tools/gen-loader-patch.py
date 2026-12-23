#!/usr/bin/env python3
"""Write the xnuloader patch for jasmine_sprout, from a pristine copy of window.c.

The patch is generated rather than hand-typed, because a hand-typed unified diff is a
claim about line numbers and a wrong line number is a patch that silently does not
apply.  This reads the file the patch is written against, makes the two changes below,
and emits a diff whose hunk headers are computed from the result.

    python3 tools/gen-loader-patch.py \\
        --pristine /path/to/hakios-xnu-kernel/arch/arm64/boot/src/window.c \\
        --out patches/jasmine_sprout-xnuloader.patch

The two changes:

1. ``choose_window`` splits the largest free block around the payload reservation, but
   the ``physbase=`` path set the window without looking at it.  A forced base inside
   the RAM put the kernel's window over the payload it was started with.
2. ``MAX_MEM_SIZE`` is 7.75 GB and this phone has 4 GiB.  A forced base near the top of
   the RAM asked for a window running past the end of the RAM, and
   ``allocate_pages(AllocateAddress, ...)`` then failed with "no free range".
"""

from __future__ import annotations

import argparse
import difflib
import sys

# (the anchor in the pristine file, what replaces it).  Each replacement is a full
# statement block, so a change in upstream's formatting makes this fail loudly rather
# than produce a patch against the wrong lines.
CHANGES = (
    # 1. remember where the RAM ends, while the map is being walked
    ("""\tuint64_t best_base = 0, best_size = 0;
\tuint64_t pay_lo = PAYLOAD_BASE, pay_hi = PAYLOAD_BASE + PAYLOAD_MAX_SIZE;
""",
     """\tuint64_t best_base = 0, best_size = 0;
\tuint64_t ram_top = 0;
\tuint64_t pay_lo = PAYLOAD_BASE, pay_hi = PAYLOAD_BASE + PAYLOAD_MAX_SIZE;
"""),

    ("""\t\tuint64_t lo = d->phys_start, hi = d->phys_start + (d->pages << 12);
\t\t/* the payload sits in RAM that UEFI may consider free: stay clear of it */
""",
     """\t\tuint64_t lo = d->phys_start, hi = d->phys_start + (d->pages << 12);
\t\tif (hi > ram_top) {
\t\t\tram_top = hi;             /* the top of the RAM the firmware reports */
\t\t}
\t\t/* the payload sits in RAM that UEFI may consider free: stay clear of it */
"""),

    # 2. the forced base obeys the same two limits as the largest free block
    ("""\t} else if (pi->forced_base != 0) {
\t\tbest_base = pi->forced_base;
\t\tbest_size = MAX_MEM_SIZE;
\t}
""",
     """\t} else if (pi->forced_base != 0) {
\t\tbest_base = pi->forced_base;
\t\tbest_size = MAX_MEM_SIZE;
\t\t/*
\t\t * A forced base is subject to the same two limits as the largest free block:
\t\t * it must not run past the top of the RAM, and it must not cover the payload
\t\t * reservation.  Without this, physbase= inside the RAM put the kernel's window
\t\t * over the payload it was started with, and a base near the top of a 4 GiB
\t\t * board asked for a window past the end of the RAM, which allocate_pages()
\t\t * refused with "no free range".
\t\t *
\t\t * Every comparison below is a subtraction, never a sum: best_size is
\t\t * MAX_MEM_SIZE (7.75 GB) and best_base is a 64-bit address, so
\t\t * best_base + best_size can wrap, and a wrapped sum passes a ">" test and
\t\t * hands the kernel a window that does not exist.
\t\t */
\t\tif (ram_top != 0) {
\t\t\tif (best_base >= ram_top) {
\t\t\t\tbest_size = 0;          /* nothing of the RAM is left above it */
\t\t\t} else if (ram_top - best_base < best_size) {
\t\t\t\tbest_size = ram_top - best_base;
\t\t\t}
\t\t}
\t\tif (best_size != 0 && best_base < pay_hi &&
\t\t    (best_base >= pay_lo || best_size > pay_lo - best_base)) {
\t\t\t/*
\t\t\t * The part above the reservation starts at its end rounded up to the
\t\t\t * alignment the kernel maps in, and its size is measured from that rounded
\t\t\t * start.  Measuring it from the unrounded pay_hi would let best_base +
\t\t\t * best_size run past the end of the RAM whenever pay_hi is not aligned.
\t\t\t */
\t\t\tuint64_t aligned_hi = (pay_hi + BASE_ALIGN - 1) & ~(BASE_ALIGN - 1);
\t\t\t/* what is left of the window below the reservation, and above it */
\t\t\tuint64_t below = best_base < pay_lo ? pay_lo - best_base : 0;
\t\t\tif (below > best_size) {
\t\t\t\tbelow = best_size;
\t\t\t}
\t\t\tuint64_t above = aligned_hi - best_base >= best_size
\t\t\t\t? 0 : best_size - (aligned_hi - best_base);
\t\t\tif (above > below) {
\t\t\t\tbest_base = aligned_hi;
\t\t\t\tbest_size = above;
\t\t\t} else {
\t\t\t\tbest_size = below;
\t\t\t}
\t\t}
\t}
"""),
)

HEADER = """From: mia2ios
Subject: [PATCH] xnuloader: keep a forced kernel window off the payload and inside the RAM

Two defects in choose_window(), both of which matter on a 4 GiB board.

The payload carve-out is applied while the largest free block is being chosen, but the
physbase= path set the window without it.  A forced base inside the RAM therefore put
the kernel's window over the payload the loader had just been started with -- on this
phone PAYLOAD_BASE is 0xF0000000, inside the 4 GiB of RAM, so a physbase= near it
overlapped the reservation outright.

MAX_MEM_SIZE is 7.75 GB.  A forced base near the top of a 4 GiB phone asked for a
window running past the end of the RAM, and allocate_pages(AllocateAddress, ...) then
failed, leaving the loader with "no free range" and the kernel nowhere to run.

Both are fixed by applying the same two limits to a forced base that the largest free
block already gets: clamp to the top of the RAM the firmware reports, and split around
the payload reservation.

---
@@DIFFSTAT@@
"""


def apply_changes(source: str) -> str:
    for old, new in CHANGES:
        if source.count(old) != 1:
            raise SystemExit(
                "the anchor below appears %d times, not once -- upstream's window.c is "
                "not the file this patch was written against:\n%s"
                % (source.count(old), old[:200]))
        source = source.replace(old, new)
    return source


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--pristine", required=True,
                        help="upstream's arch/arm64/boot/src/window.c")
    parser.add_argument("--out", required=True)
    parser.add_argument("--path", default="arch/arm64/boot/src/window.c",
                        help="the path the patch names")
    args = parser.parse_args()

    with open(args.pristine, encoding="utf-8") as fh:
        pristine = fh.read()
    patched = apply_changes(pristine)

    diff = difflib.unified_diff(
        pristine.splitlines(keepends=True),
        patched.splitlines(keepends=True),
        fromfile="a/" + args.path,
        tofile="b/" + args.path,
        n=3)
    body = "".join(diff)
    if not body:
        print("mia: nothing changed", file=sys.stderr)
        return 1

    # The diffstat is counted from the body, not written by hand: a stale count is the
    # kind of detail that makes a patch look reviewed when it was not.
    added = sum(1 for l in body.splitlines() if l.startswith("+") and not l.startswith("+++"))
    removed = sum(1 for l in body.splitlines() if l.startswith("-") and not l.startswith("---"))
    marks = "+" * added + "-" * removed
    diffstat = (" arch/arm64/boot/src/window.c | %d %s\n"
                " 1 file changed, %d insertions(+), %d deletion(-)\n"
                % (added + removed, marks, added, removed))

    with open(args.out, "w", encoding="utf-8") as fh:
        fh.write(HEADER.replace("@@DIFFSTAT@@", diffstat))
        fh.write(body)
    print("%s: %d bytes, %d added lines"
          % (args.out, len(HEADER) + len(body),
             sum(1 for l in body.splitlines() if l.startswith("+") and not l.startswith("+++"))))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
