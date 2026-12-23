# The plan: from "nothing has run on this phone" to a boot on it

The order matters. Each milestone has a check that can be run *before* the next one, and
the checks get progressively more expensive to fail — which is the point.

```
M0  facts        the phone's own tree read, the boot-args derived      ./mia report
M1  the shim     a shim that runs, on this phone's memory map           ./mia vm
                 **PROVEN ON REAL SILICON -- see M1 below**
                 leaves a flight record in pstore for the next boot     ./mia vm --flightlog
M2  preflight    every image checked before it is handed to fastboot    ./mia preflight
M3  the loader   the XNU loader built for this board's platform table   (upstream)
M4  the kernel   XNU built for SDM660, 4 KB pages, 8 cores              (upstream)
M5  first boot   fastboot boot, nothing flashed, watch the console      ./mia vm first
M6  drivers      eMMC, TSENS, PMIC buttons, I2C touch, A5xx GPU, WCN3990
M7  userland     the iOS 16 root from an IPSW, launchd, SpringBoard     (upstream + M6)
```

## M0 — the facts (done)

`./mia report` reads `tests/fixtures/jasmine_sprout-vendor.dtb` and prints the hardware
map, the nine `soc_*` boot-arguments, the full command line, and the delta table against
the reference phone.

**Check:** the nine values must equal the reference project's `soc.args` for this phone.
They do, exactly:

```
soc_ipa_base=0x147c0000   soc_gsi_base=0x14784000   soc_smem=0x86000000
soc_mpss_mem=0x8ac00000   soc_rsc=0x778000          soc_apps_smmu=0x5040000
soc_imem=0x14600000       soc_ipa_stream=0x19c0     soc_ipa_stream_uc=0x19c2
```

That equality is the evidence that the reader is right, and it is the only evidence
anyone has without the phone in hand.

## M1 — the shim (**done, and proven on real silicon**)

`vm/shim.S` is assembled by Keystone and run by `./mia vm`. It reads the tree, walks the
payload, reads the distributor, reads the timer, and reports.

**Check:** `./mia vm` exits 0 and prints `handoff  tree, payload, gic, timer: all read`.
A shim that writes into 0x85600000-0x95000000 faults instead — that is the negative
test, and it is the one that would have caught the class of bug that bricks phones.

### It ran on the phone

On 2026-12-23 the header of the phone's own `/dev/disk/by-partlabel/boot_a` was read off
the device, `out/boot.img` was rebuilt to match it, and `fastboot boot` was run:

```
Sending 'boot.img' (528 KB)  OKAY
Booting                      OKAY
```

**A bright green bar appeared on the Mi A2's LCD.** That bar is `paint_splash()` writing
`0xFF00FF00` into `0x9d400000`, the splash framebuffer, from `vm/shim.S` — bare-metal
AArch64 code, on real SDM660 silicon, with **zero bytes written to storage**.

This is the milestone that turns "the toolchain is self-consistent" into "our code
executes on the phone". It is also the first time anything in this repository has been
shown to run on the device at all.

**What it does not prove:** that XNU boots, that iOS boots, or that the phone can run
either. The shim is a few hundred bytes of assembly that paints a rectangle. M3 to M7
are all still ahead, and the external blockers (the iPhoneOS SDK, an IPSW, and the
unpublished parts of upstream's tree) are unchanged.

**Not done:** the shim does not start a loader, because there is no loader binary for
this board. That is M3.

### The flight record: what to read back when the screen stays black

A bring-up fails silently more often than it fails loudly. The screen stays black, the UART
prints nothing because its clock or its pads are not where the bootloader left them, and
there is nothing left to look at. So the shim writes a 128-byte record into the phone's
**pstore** at `0xa0000000` (`/reserved-memory/pstore_reserve_mem_region@0`, 4 MiB of plain
RAM that survives a warm reset):

* right after `paint_splash()`, and again after the banner — so a shim that dies anywhere
  later still leaves something behind, and the record's `seq` field says how far it got;
* holding `x0`/`x1` as ABL passed them, `CurrentEL`, `SCTLR_EL1`, `cntfrq_el0`,
  `GICD_TYPER`, `GICD_IIDR`, `MSM_UART_SR` as found *before* `console_init`, `console_dead`,
  and the device tree magic.

`mia flightlog FILE` decodes a dump of that region. `console_dead` is the field that makes
it worth having: `0` means the UARTDM actually accepted bytes, `1` means the bounded poll
gave up — and with `1` the green bar is still painted, so the screen proves the code ran
even when the console cannot.

**Not yet proven on the phone.** The record is proven in the VM (written, read back, and
correct with a stalled UART). That pstore really does survive a warm reboot *there*, and
that a reboot after a failure leaves the record readable, is the next experiment and needs
the device. Two limits to keep in mind: the record says *the last boot that reached
`record_state()`*, not this boot, and a cold boot or power cycle clears it because it is
RAM.

## M2 — preflight (done)

`./mia preflight` runs thirty-six checks over the payload, the boot image, the shim, the
board package and the loader patch.

**Check:** `make check` reports **0 errors, 8 warnings**.

The warnings are the driver gaps (storage, GPU, touch, CPU frequency, SPMI, Wi-Fi,
cellular IPC, thermal). They are warnings and not errors because they do not make the
image wrong — they make it incomplete. `STATUS.md` lists each one with what this phone has
and what exists.

Without the board package the gate reports **1 error** — the reference phone's
`gic_redist` — which is the honest answer, because that is what would actually run. The
gate passes only when the artifact that carries this chip's value is present and correct.

### A correction worth recording

`PAYLOAD_BASE 0xf0000000 is inside this phone's RAM` used to be reported as an error, and
it was wrong. The address is inside the RAM on *both* phones, and what keeps the payload
safe is not the address but `choose_window`, which splits the largest free block around
the reservation. Calling it an error sent the port chasing a patch for code that was
already correct. The check now reports the geometry and verifies the split; see
`docs/BOOT-CHAIN.md` §3.

## M3 — the board package (done, generated)

`./mia boardpkg -o arch/arm64/boot/dts/jasmine-sprout/` writes the `board.dts`,
`soc.dtsi` and `README.md` the common kernel builds from, in the format
`tools/boards.py new` writes. Every value is read out of the phone's own tree; sections
the tree does not state are left commented out rather than guessed.

The directory is `jasmine-sprout`, not the device codename `jasmine_sprout`, because
upstream's own tooling requires it — see the check below.

The two values that are wrong for this phone are right in the generated file:

```
platform {
	io-base = <0x100000>;          // the span of this phone's peripherals
	io-size = <0x20000000>;
	gic-dist = <0x17a00000>;
	gic-redist = <0x17b00000>;     // NOT the reference phone's 0x17a60000
	...
};
```

**Check:** `./mia preflight --boardpkg <the generated soc.dtsi>` verifies the package
against the tree and fails if it carries a reference-phone value. It passes.

**Check, upstream's own:** the generated package was run through the *real*
`tools/boards.py check` from `oosexgang/hakios-xnu-kernel` at `af2c289`, and it passes:

```
$ python3 tools/boards.py --devices <dir> check
1 boards, 1 SoCs: ok
$ python3 tools/boards.py --devices <dir> list
jasmine-sprout sdm660     Xiaomi Mi A2
```

Two things upstream rejects, both now fixed, and both worth recording because neither
was visible from this repository alone:

* **The board name.** Upstream matches it against `^[a-z0-9][a-z0-9-]*$` — lower-case
  letters, digits and dashes — and also requires `name` to equal the *directory* name.
  The device codename `jasmine_sprout` has an underscore, so the board is
  `jasmine-sprout` and the directory is too. Upstream's own boards are `qemu-virt` and
  `redmi-note-10-je`, both dashes.
* **A partial `ipc { }`.** Upstream's schema is
  `'ipc': {'aoss': (int, True), 'ipcc': (int, True), 'smem': (int, True),
  'smem_size': (int, True), 'smem_lock': (int, True)}` where the second element means
  *required*, and `check_file()` validates every section that is **present**. SDM660 has
  none of aoss, ipcc or smem-lock — its IPC to the modem is the glink SMEM transport — so
  emitting `smem` alone was reported as three missing keys. An **absent** section is never
  checked, so the fix is to omit `ipc { }` entirely. Setting the three to zero would have
  been worse: the kernel would read a plausible address that is not the chip's. The `smem`
  address is a real value a driver will need, so it is recorded in the package's README
  through the existing `NO_UPSTREAM_KEY` mechanism instead.

**Not done:** the loader itself. It is an EFI application in the common repository, and
this phone has no UEFI for its board, so the shim has to do the loader's UEFI half: find
the memory map, find the framebuffer, pass the environment.

## M3b — the loader (upstream, blocked on M2)

**Check:** the loader's banner appears on the console, and its platform table says
`gic_redist = 0x17b00000`.

## M4 — the kernel (upstream)

XNU built for SDM660: 4 KB pages (the Kryo 260's A53 cores cannot use 16 KB), 8 cores,
PSCI, GICv3, the virtual timer at INTID 19.

**Check:** the kernel's first lines appear, then `hakios-kernel: N drivers built in`,
then either a panic or a shell. The reference run ends in
`panic … initproc failed to start`, which is expected without a userland.

## M5 — the first boot on the phone

```
adb reboot bootloader
fastboot boot out/boot.img
```

Nothing is written. If the image is wrong the phone reboots into Android.

**The recipe that works** is the one M1 was proven with, and `make bootimg` now builds
exactly it:

| Field | Value | Why |
|---|---|---|
| `header_version` | 0 | v0 with an appended DTB is what `boot_a` uses. v2 was accepted by `fastboot` but produced nothing on screen; v0 with a *separate* DTB was rejected outright. |
| `base` | `0x00000000` | so `kernel_addr = 0x8000`, `ramdisk_addr = 0x01000000`, `second_addr = 0x00F00000`, `tags_addr = 0x00000100` |
| `page_size` | 4096 | Qualcomm's, not AOSP's 2048 |
| `os_version` | `0x1200012C` | as `boot_a` has it |
| kernel | `gzip(shim) + dtb` | `Image.gz-dtb`; v0 has no `dtb_size`/`dtb_addr`, so the tree travels inside the kernel |
| ramdisk | `noop\n` | non-empty: ABL refuses an image with an empty one |

**What was tried and did not work,** recorded so it is not retried:

| Attempt | Result |
|---|---|
| v0, empty ramdisk, DTB appended | `Invalid Boot image Header: Bad Buffer Size` |
| v2, old 9-u32 header | `Booting OKAY`, screen stuck on the Android One logo |
| v2, corrected 10-u32 header | `Booting OKAY`, screen stuck on the Android One logo |

The two v2 runs behaved identically, which is what ruled the header layout out as the
cause of the stuck logo and pointed at the v0 + `Image.gz-dtb` recipe instead.

**Check:** the console shows the shim's banner, then the loader's, then the kernel's.
**Before this step, `./mia preflight` must report zero errors.** That is the gate.

## M6 — the drivers

In the order that unblocks the most:

| # | Driver | Why first | Source of the hardware |
|---|---|---|---|
| 1 | **eMMC** (SDHC1) | without it there is no root filesystem | `sdhc1` at 0x0c0c4000, IRQs 110/112 |
| 2 | **TSENS** | thermal shutdown protects the phone while everything else is unstable | one block at 0x010ad000, IRQ 184 |
| 3 | **PMIC buttons** | the only way to interact without a display | SPMI arbiter 0x0800f000; PON at SPMI 0x800; PM660L GPIO 7 |
| 4 | **RPM clocks** | the cpufreq driver reads a command DB this chip does not have | glink RPM transport at 0x778000 |
| 5 | **I2C touch** | the only input device | I2C1 at 0x0c175000, Synaptics TCM at 0x20 |
| 6 | **A5xx GPU** | everything else is drawn by the CPU at 20–30 fps | 0x05000000, chip id 0x05010200 |
| 7 | **WCN3990** | Wi-Fi and Bluetooth | firmware at 0x18800000 |

Each one is a driver, not a number. `mia preflight` lists them as warnings so that
nobody mistakes a boot for a working phone.

## M7 — the userland

The iOS 16 root filesystem and shared cache from an IPSW, on a volume the kernel can
read. The `sweet` port puts a journaled HFS+ volume in `userdata`; the `redwood` port
loads the whole image into RAM. **On this phone the RAM budget rules out the second**,
so the first is the only shape that fits — and it means writing to `userdata`, which
erases Android's data. That is the step to be careful about, and it is the last one.

## What would make this stop being worth doing

- If the 4 GB RAM cannot hold the kernel plus a usable root filesystem. The Pixel (2016)
  port runs on 2 GB with the iPhone 8 firmware, which suggests iOS 16 needs about
  1.5–2 GB; a 4 GB phone should fit, but nobody has tried.
- If the Kryo 260's A53 cores cannot run the 4 KB-page kernel XNU needs. The Snapdragon
  685 port proves 4 KB pages work on A73/A53-class cores, so this is probably fine.
- ~~If `fastboot boot` on this phone's ABL refuses an image whose header it does not
  like.~~ **Answered, and the answer is the opposite of what this bullet assumed.** ABL
  *does* check the header: a v0 image with a DTB appended but no ramdisk was rejected
  with `Invalid Boot image Header: Bad Buffer Size`. It does not ignore the header, and
  the reference project's `mkboot.py` quirk is not what makes it work. What works is
  matching the phone's own `boot_a` header, which `make bootimg` now does.
