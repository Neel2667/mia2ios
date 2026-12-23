# The plan: from "nothing has run on this phone" to a boot on it

The order matters. Each milestone has a check that can be run *before* the next one, and
the checks get progressively more expensive to fail — which is the point.

```
M0  facts        the phone's own tree read, the boot-args derived      ./mia report
M1  the shim     a shim that runs, on this phone's memory map           ./mia vm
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

## M1 — the shim (done, in the VM)

`vm/shim.S` is assembled by Keystone and run by `./mia vm`. It reads the tree, walks the
payload, reads the distributor, reads the timer, and reports.

**Check:** `./mia vm` exits 0 and prints `handoff  tree, payload, gic, timer: all read`.
A shim that writes into 0x85600000-0x95000000 faults instead — that is the negative
test, and it is the one that would have caught the class of bug that bricks phones.

**Not done:** the shim does not start a loader, because there is no loader binary for
this board. That is M3.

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

`./mia boardpkg -o arch/arm64/boot/dts/jasmine_sprout/` writes the `board.dts`,
`soc.dtsi` and `README.md` the common kernel builds from, in the format
`tools/boards.py new` writes. Every value is read out of the phone's own tree; sections
the tree does not state are left commented out rather than guessed.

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
- If `fastboot boot` on this phone's ABL refuses an image whose header it does not like.
  That is what the reference project's `mkboot.py` header quirk is about: it works
  because ABL ignores the header. This toolchain writes the AOSP-correct header, which
  is the safer bet, but it is untested on this phone.
