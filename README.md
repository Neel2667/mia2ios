# mia2ios

**A bring-up toolchain for running XNU — and so iOS — on the Xiaomi Mi A2
(`jasmine_sprout`, Qualcomm SDM660).**

**The shim has run on the phone.** `fastboot boot` produced a bright green bar on the
Mi A2's LCD, with nothing written to storage — `paint_splash()` painting the splash
framebuffer from bare-metal AArch64 code. That is the first link of the boot chain
proven on real silicon, and it is also the whole of what is proven: nothing here boots
XNU or iOS yet.

This repository builds and checks that first link, and it boots it for real on a virtual
machine whose memory map is the Mi A2's own.

```
$ ./mia vm
mia2ios boot shim: jasmine_sprout (SDM660)
  device tree   ok at 0000000084100000
  payload       XNUP, 0000000000001370 bytes, first entry 'kernel'
  gic typer     00000000000000ff
  gic iidr      000000000102043b
  cntfrq_el0    0000000003b9aca0
  handoff       tree, payload, gic, timer: all read
```

That is real AArch64 machine code, assembled from [`vm/shim.S`](vm/shim.S) and executed
by a real CPU emulator — not a mock of the boot protocol.

## What this is, and what it is not

Since late 2026, **real iOS 16 does boot on Snapdragon Android phones**. Two open
projects do it — [`dipa-studio/ios-sweet`](https://github.com/dipa-studio/ios-sweet)
(Redmi Note 10 Pro) and
[`oosexgang/hakios-xnu-kernel`](https://github.com/oosexgang/hakios-xnu-kernel)
(POCO X5 Pro 5G, "HakiOS") — by building Apple's open-source XNU kernel for the phone's
chip, spoofing an iPhone X's device tree, and running the unmodified iOS userland from an
IPSW the user downloads. Booted with `fastboot boot`, so nothing is written to the phone.

**The Mi A2 is not one of the phones that works.** It is a 2018 SDM660 phone, and four
things about it are not the reference phone's: eMMC instead of UFS, an Adreno 512 instead
of a 642L, RPM over glink instead of RPMh, and a Synaptics touch controller on I2C
instead of a Goodix on SPI. A port exists
([`zeroproj/hakios-jasmine_sprout`](https://github.com/zeroproj/hakios-jasmine_sprout))
and is honest about it: all seventeen areas are `missing`, and nothing has run on the
device.

This repository is the tooling layer between that port's hardware facts and the kernel
that has to be built from them. It does **not** build XNU (that needs theos and the
iPhoneOS SDK) and it does **not** produce an iOS userland (that needs an IPSW from
Apple). Those stay upstream.

## The one thing worth reading first

[`docs/RESEARCH.md`](docs/RESEARCH.md) — what exists, why this phone is harder, and a
blunt verdict on whether it is worth doing. Short version: a *bring-up* is realistic; a
*usable iOS* is not, because the 4 GB of RAM and the missing eMMC and GPU drivers leave
nothing for apps.

## Quick start

```console
$ pip install -r requirements.txt
$ ./mia doctor          # what this host needs
$ ./mia report          # what the phone is, read out of its own device tree
$ ./mia vm              # boot the shim
$ ./mia vm --flightlog  # ... and show the record it leaves in the phone's pstore
$ ./mia preflight       # check an image before it goes near the phone
```

Or `make all`, which runs all of it in order.

## Commands

| Command | What it does |
|---|---|
| `mia doctor` | what this host needs, and what is missing |
| `mia device` | what this device is, as far as the port knows |
| `mia hwmap DTB` | read a device tree into a hardware map: every block, its address, its IRQ, where in the tree it came from |
| `mia soc-args DTB` | the `soc_*` boot-arguments a device tree implies — the nine values the kernel reads |
| `mia cmdline DTB` | the full kernel command line |
| `mia dtb DTB` | dump the tree as `.dts`, look at one node, or rewrite it |
| `mia report DTB` | the whole picture: hardware, boot-args, deltas against the reference phone, what the tree cannot tell you |
| `mia boardpkg -o DIR` | generate a board package (`board.dts`, `soc.dtsi`, `README.md`) for the common kernel, derived from the tree |
| `mia payload` | build an XNUP payload (the container the loader reads) |
| `mia bootimg` | build an Android boot image, header versions 0–4 |
| `mia inspect FILE` | say what a blob is — boot image, payload, device tree, IMG3/IMG4, Mach-O, GPT — and what is in it |
| `mia shim` | assemble `vm/shim.S` with Keystone, so no cross toolchain is needed |
| `mia vm` | boot the shim in the bring-up VM, and `--flightlog` to show the record it leaves in pstore |
| `mia flightlog FILE` | decode the flight record the shim wrote into the phone's pstore, so real register state can be read back after a warm reboot |
| `mia preflight` | forty-one checks on an image before it is handed to `fastboot` |

## What it would take to actually boot iOS on this phone

`mia boardpkg` produces the board package the common kernel builds from. That is the
piece that was missing for this phone, and it is now written:

```
$ ./mia boardpkg -o arch/arm64/boot/dts/jasmine_sprout
```

Every address in it was read out of the phone's own tree, and `mia preflight --boardpkg`
verifies the generated file against that tree — including that it does **not** carry the
reference phone's values. It passes:

```
[ ok ] board package   gic-dist = 0x17a00000, as the tree says
[ ok ] board package   gic-redist = 0x17b00000, as the tree says
[ ok ] board package   uart = 0xc170000, as the tree says
[ ok ] board package   tlmm = 0x3000000, as the tree says
[ ok ] board package   cores = 0x8, as the tree says
```

That is as far as this toolchain can go on its own, and it is worth being precise about
why the rest is not here:

| Needed | Why it is not in this repository |
|---|---|
| XNU built for SDM660 | needs the **iPhoneOS SDK** and theos. Proprietary, licensed, not obtainable here. |
| An iOS userland | needs an **IPSW from Apple**. |
| A loader for this board | the common repository's loader is an EFI application; this phone has no UEFI for its board, so the shim has to do the loader's UEFI half. |
| eMMC, A5xx GPU, Synaptics touch, RPM clocks, SPMI buttons | each is a **from-scratch driver** against an XNU tree that cannot be compiled here. |

`STATUS.md` has the full table, with what this phone has and what exists for each one.

The upstream project's own build documentation says a full boot needs "parts of the team's
working tree that are not published yet." So this is not a gap that more work in this
repository closes; it is a gap that needs Apple's SDK, an IPSW, and driver work measured in
months.

What this repository does is make the part that *is* knowable — the phone's own hardware,
derived rather than transcribed and checked rather than assumed — ready for that work.

## Why a VM, when the upstream project already runs in QEMU?

Because QEMU's `virt` machine is **not this phone**. Its GIC is at 0x08000000, its UART at
0x09000000, its RAM at 0x40000000, and it has no secure-firmware block to stay out of. A
port whose platform table names the reference phone's addresses boots fine there and
fails on the device — where a failure costs a reboot into fastboot, and if the bootloader
was touched, a brick.

So [`tools/mia/vm/`](tools/mia/vm) models the Mi A2's memory map instead, and leaves the
secure firmware's block (0x85600000–0x95000000, which holds the modem's and the aDSP's
firmware) **deliberately unmapped**. A driver that writes there faults on the PC:

```
FAULT: WRITE to the secure firmware's memory at 0x85600000 -- this is the modem's and
the aDSP's own block (0x85600000-0x95000000); the kernel must never touch it
```

On the phone the same write produces no error at all. It corrupts the modem.
[`docs/VM.md`](docs/VM.md) states precisely what the VM can and cannot prove.

## The flight log: reading the phone back without a UART cable

A bring-up usually fails silently. The screen stays black, the UART prints nothing because
its clock or its pads are not where the bootloader left them, and the only thing left is to
guess. The shim writes a 128-byte record into the phone's **pstore** instead:

```
$ ./mia vm --flightlog
flight record at offset 0x0
  version        1
  seq            2   (the snapshot taken after the banner, so console_dead reflects a real attempt to transmit)
  x0             0x84100000   the device tree pointer ABL passed
  x1             0xf0000000   the second argument ABL passed
  CurrentEL      EL1   (4)
  SCTLR_EL1      0x00c50838
  cntfrq_el0     62500000
  GICD_TYPER     0x000000ff   (1024 SPIs, 8 CPUs)
  GICD_IIDR      0x0102043b
  UART_SR        0x0000000c   (TX_READY TX_EMPTY)
  console_dead   0        the UARTDM accepted bytes
  dtb_magic      0xedfe0dd0 -> 0xd00dfeed   a valid FDT
```

`/reserved-memory/pstore_reserve_mem_region@0` is `0xa0000000` of 4 MiB of **plain RAM**,
so it survives a warm reset. That is the whole trick: paint the screen, write the registers
down, reboot, and read them back with no cable and no working console. `mia flightlog
FILE` decodes a dump of that region, and searches for the magic rather than assuming an
offset.

Two things it does **not** prove, and they are worth knowing before you trust it:

* It records the **last boot that reached `record_state()`**, not this boot. A boot that
  died before the shim ran leaves the previous record in place, and the `seq` field is the
  only hint. A cold boot or a power cycle clears it entirely, because it is RAM.
* `console_dead = 1` means the bounded poll on `MSM_UART_SR.TX_READY` gave up. That is
  evidence the UART was not accepting characters — it is not proof the console is broken,
  because the poll is deliberately short so a dead UART cannot wedge the shim.

## What `mia preflight` reports today

**One error**, and it is real:

- **`gic_redist must be 0x17b00000, not the reference phone's 0x17a60000.`** This chip's
  redistributors start one megabyte higher. With the reference value the secondary cores
  never come up.

`PAYLOAD_BASE 0xf0000000 is inside this phone's RAM` used to be the second error, and it
was wrong. The address is inside the RAM on *both* phones — on the reference phone it is
10.25 GiB below the top of 12 GiB, not above it — and what keeps the payload safe is not
the address but `choose_window`, which splits the largest free block around the payload
reservation before claiming anything for the kernel. `mia preflight` now reports the
geometry as a fact and **verifies the split** instead of calling the address a fault.

That matters because the old wording sent the port chasing a patch for code that was
already correct. The one path that *did* bypass the split — `physbase=`, which forced a
window of `MAX_MEM_SIZE` (7.75 GB) over a 4 GiB phone — is what
`patches/jasmine_sprout-xnuloader.patch` closes.

`docs/PORT-PLAN.md` has the rest: the milestones, each with a check that can be run
before the next one, and `STATUS.md` lists exactly what is left and what is blocking it.

## Repository layout

```
mia                        the launcher; no install needed
tools/mia/                 the toolchain
  fdt.py                   flattened device tree: parse, inspect, rewrite
  hwmap.py                 the probes that turn a tree into a hardware map and boot-args
  preflight.py             the checks that stand between an image and the phone
  boardpkg.py              the board package the common kernel builds from
  bootimg.py  payload.py   Android boot images (v0-v4) and the XNUP container
  img4.py  macho.py  gpt.py  Apple IMG3/IMG4, Mach-O arm64e, the phone's partition table
  vm/                      the bring-up VM: Unicorn CPU, this phone's memory map
  shim.py                  assembling vm/shim.S with Keystone
vm/shim.S                  the boot shim, in AArch64 assembly
device/jasmine_sprout/     this phone's profile: device.conf, soc.args, kernel config
patches/                   the loader and kernel patches, each verified to apply
tests/                     82 tests, run against the phone's own device tree
docs/                      research, hardware, boot chain, VM, port plan
STATUS.md                  what is verified, what is blocking, what is not claimed
```

## Tests

```console
$ make test
Ran 82 tests in 0.39s
OK
```

Several of them are load-bearing:

* `test_soc_args_match_the_reference_project` asserts that the nine `soc_*` values this
  tool derives from the tree equal the reference project's `soc.args` for this phone
  **exactly** — that equality is the only evidence anyone has that the reader is right
  without the phone in hand.
* `test_vm_faults_on_the_secure_firmware_memory` asserts that a shim writing where the
  modem lives faults.
* `test_the_reference_value_is_caught` asserts that a board package carrying the
  reference phone's `gic_redist` is rejected — the failure mode the package exists to
  prevent.
* `test_a_patch_that_does_not_fit_the_source_is_rejected` asserts that the loader patch
  fails when its context has moved, rather than being assumed to apply.
* `test_the_vm_enters_at_text_offset` asserts that the VM enters the shim where a real
  bootloader would, so the Image header is exercised and not merely present.

## Licence and provenance

MIT for this repository's own code.

`tests/fixtures/jasmine_sprout-vendor.dtb` is the Mi A2's device tree compiled from
`MiCode/Xiaomi_Kernel_OpenSource` branch `jasmine-q-oss` (GPL-2.0), as published by
`zeroproj/hakios-jasmine_sprout`. It is included as a test fixture because it is the
phone's own description of itself; it contains no vendor firmware, and none is committed
here. The vendor's firmware (`persist`, `modem`, `fsg`, `boot`, …) has to be pulled off
your own phone and is git-ignored.

No Apple software is included or downloaded by this repository. The iOS userland, if you
build one, comes from an IPSW you obtain from Apple yourself, under Apple's licence.
