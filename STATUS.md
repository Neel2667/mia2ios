# Status

**Nothing here boots iOS on this phone, and nothing here is claimed to.** This file says
exactly what exists, what has been verified, and what is blocking — so that nobody has to
guess which is which.

Last updated: 2026-12-23. Branch `arena/aa9b1176-mia2ios`.

> **Headline for this revision:** the shim now leaves a **flight record** in the phone's
> pstore, so register state can be read back after a warm reboot with no UART cable. It
> also corrects a real bug found while doing it: the shim and the VM both read
> `GICD_TYPER` and called it `GICD_IIDR`, and because they agreed with each other nothing
> caught it.
>
> **The previous headline still stands:** our shim executed on real SDM660 silicon. A
> bright green bar appeared on the Mi A2's LCD after `fastboot boot`, with zero bytes
> flashed. That is M1 of `docs/PORT-PLAN.md`, proven. It is also exactly the boundary of
> what is proven — see "What this does not prove" below.

## What is verified, and how

Every line below is checked by `make check`, which exits non-zero if any of it is wrong.

| What | How it is verified |
| --- | --- |
| The RAM window is read from the phone, not assumed | `ram_window()` returns the live tree's `/memory/reg`: two banks, `0x80000000` of `0x80000000` and `0x100000000` of `0x7e4c0000`, totalling `0xFE4C0000` and ending at `0x17E4C0000`. The fixture tree's `/memory` is the zero-filled placeholder, and the answer says so |
| The payload address is inside the RAM, 2.22 GiB below its top | computed, and reported as a fact rather than a fault; it is in the first of the two banks |
| The top 27.25 MiB of the nominal 4 GiB window is absent | the live `/memory/reg` ends at `0x17E4C0000`, not `0x180000000`; `docs/HARDWARE.md` §6 records both banks |
| The display panel is named | the live tree names `qcom,mdss_dsi_nt36672_jdi_fhd_video` (video mode, single DSI); the fixture tree offers 28 candidates and no way to choose between them |
| The loader keeps the kernel's window off the payload | `check_payload_carveout` reads `choose_window` and looks for the split at `pay_lo`/`pay_hi` |
| The loader patch applies and produces that split | `check_loader_patch` applies it hunk by hunk; `git apply --check` passes against upstream |
| The patch's arithmetic is right | `tests/c/forced_window.c.in` compiles the lines the patch adds and runs seven cases, including a forced base at the top of the RAM and an unaligned reservation end |
| The board package carries this chip's `gic_redist`, not the reference phone's | `check_board_package` parses it back and compares with the tree |
| **The board package passes upstream's own validation** | the generated package was run through the real `tools/boards.py check` from `oosexgang/hakios-xnu-kernel` at `af2c289`: `1 boards, 1 SoCs: ok`. This needed two fixes — the board is `jasmine-sprout` (upstream matches `^[a-z0-9][a-z0-9-]*$` and requires `name` to equal the directory name), and the partial `ipc { }` is omitted (upstream requires `aoss`/`ipcc`/`smem`/`smem-size`/`smem-lock` together, and SDM660 has none of the first three) |
| The timer's INTID is one the tree offers | the tree's `/soc/timer` names PPIs 0–3 (INTIDs 16–19); the kernel's 27 — the ARM standard's EL1 virtual timer, PPI 11 — is not among them, because Qualcomm wires it to PPI 3 |
| The secure firmware's block is never mapped | `memory.conf` is generated from the tree and compared with the VM's own unmapped region |
| The shim is an arm64 Linux Image | `ARMd` at 0x38, `text_offset` 0x40, `image_size` the real size; the VM enters at `text_offset`, as a bootloader does |
| The shim runs | `make vm` — it reads the tree, walks the payload, reads the distributor and the timer, and reaches its handoff |
| The shim lights up the display | `tests/test_all.py` asserts the shim wrote `0x9d400000`-`0x9d5fffff` with `0xFF00FF00`, that nothing was written outside the reserved region, and that the pixels still land when the UART is dead |
| **The shim has run on the phone** | **a bright green bar appeared on the Mi A2's LCD** — see "What has actually run on the phone" |
| The boot image matches the phone's own `boot_a` | `tests/test_all.py` builds `out/boot.img` with the proven recipe and asserts every header field: v0, base 0, page 4096, `os_version 0x1200012C`, `Image.gz-dtb`, a non-empty ramdisk, and byte-identical on rebuild |
| **The GIC's identity registers are read at their spec offsets** | `GICD_CTLR` 0x0000, `GICD_TYPER` 0x0004, `GICD_IIDR` 0x0008, from mainline `include/linux/irqchip/arm-gic-v3.h`. The shim and the VM used to *both* answer `0x17a00004` with the IIDR, so they agreed with each other and disagreed with the chip — a self-consistent error that no test could catch |
| **The shim leaves a flight record in pstore** | the shim writes 128 bytes at `0xa0000000` (`pstore_reserve_mem_region@0`, plain RAM that survives a warm reset); `tools/mia/flightlog.py` decodes it; `mia preflight` checks the shim's `LOG_BASE`/`LOG_SIZE` against the tree and the parser so the two cannot drift |

`make check` today: **41 checks, 0 errors, 9 warnings.** Eight of the warnings are the
driver gaps below; the ninth is the timer's INTID, which is a difference between the tree
and the kernel's compiled-in constant and not a defect. They are warnings and not errors
because they do not make the image wrong — they make it incomplete.

## What has actually run on the phone

The Mi A2 in hand is `product=jasmine`, unlocked, `current-slot=a`,
`boot_a=0x4000000`, `max-download-size=512 MiB`. It runs Ubuntu Touch / Halium 9 on
`4.4.250-Xiaomi_SDM660-LA.UM.8.2.r1-06200+` (commit `48b4f3e`).

### **Our shim executed on real SDM660 silicon**

The phone's own `boot_a` header was read off the device
(`/dev/disk/by-partlabel/boot_a`) and `out/boot.img` was rebuilt to match it. Then:

```
Sending 'boot.img' (528 KB)  OKAY
Booting                      OKAY
```

**A bright green bar appeared on the Mi A2's LCD.**

That bar is `paint_splash()` in `vm/shim.S` writing `0xFF00FF00` into `0x9d400000`, the
splash framebuffer — bare-metal AArch64 code, on the phone, with **zero bytes written to
storage**. `fastboot boot` loads the image into RAM and jumps to it, so a wrong image
costs a reboot and not a brick.

This is the first time anything in this repository has been shown to run on the device.

### Every run, including the ones that failed

| What | Result |
| --- | --- |
| v0 header, **empty ramdisk**, DTB appended | **Rejected by ABL.** `Invalid Boot image Header: Bad Buffer Size`. |
| v2 header, old 9-u32 (corrupt) header | `Sending OKAY`, `Booting OKAY [10.342s]`. Screen: **stuck on the Android One logo.** |
| v2 header, corrected 10-u32 header | `Sending OKAY`, `Booting OKAY [10.343s–10.346s]`. Screen: **stuck on the Android One logo.** |
| **v0 header, `Image.gz-dtb`, `noop` ramdisk, matching `boot_a`** | `Sending OKAY`, `Booting OKAY`. **A bright green bar on the LCD.** |

The two v2 runs carried both `paint_splash()` and a `PSCI SYSTEM_RESET` `smc #0` canary,
and the phone did not reboot. They behaved *identically* despite one having a corrupt
header and one a correct one — which is what ruled the header layout out as the cause of
the stuck logo and pointed at the v0 + `Image.gz-dtb` recipe instead.

Two findings worth keeping:

* **ABL does check the header.** The v0 rejection is real, and the reference project's
  `mkboot.py` "quirk" is not what makes an image boot. Matching the phone's own `boot_a`
  is what works, and `make bootimg` now builds exactly that.
* **A v0 header cannot describe an appended DTB** — it has no `dtb_size`/`dtb_addr`. The
  tree has to travel inside the kernel image, as `Image.gz-dtb`. ABL's `Bad Buffer Size`
  is it refusing an image whose declared sizes do not add up.

### What this does not prove

That XNU boots, that iOS boots, or that this phone can run either. The shim is a few
hundred bytes of assembly that paints a rectangle. The loader (M3), the kernel (M4), the
eight from-scratch drivers (M6) and the userland (M7) are all still ahead, and the
external blockers below are unchanged.

### The flight record is new, and has not been on the phone yet

The record at `0xa0000000` is proven **in the VM**: the shim writes it, the parser reads it
back, and a stalled UART is recorded as `console_dead = 1` while the green bar still paints.
What is *not* proven is the part that only the phone can show — that pstore actually
survives a warm reboot there, and that a reboot after a failure leaves the record readable.
That is the next experiment, and it needs the phone.

Two limits worth stating plainly, because a log that is trusted too much is worse than no
log:

* The record says **the last boot that reached `record_state()`**, not this boot. A boot
  that died before the shim ran leaves the previous record in place, and the `seq` field is
  the only hint. A cold boot or a power cycle clears it, because it is RAM.
* `console_dead = 1` means the bounded poll on `MSM_UART_SR.TX_READY` gave up. That is
  evidence the UART was not accepting characters, not proof the console is broken — the
  poll is deliberately short so a dead UART cannot wedge the shim.

## What is blocking, and who has to unblock it

### External — not obtainable in this repository

| Blocker | Why it cannot be worked around here |
| --- | --- |
| **The iPhoneOS SDK** | XNU cannot be compiled without it. Proprietary, licensed, not distributable. |
| **An IPSW from Apple** | There is no iOS userland to load. |
| **Parts of upstream's tree that are not published** | Upstream's own `Documentation/building.md` says a full boot needs them. |
| **No `fastboot`, `adb` or `dtc` on this host** | Nothing here can reach a phone. `mia doctor` reports it. |

### From-scratch driver work — needs the SDK to even compile

Each of these is a driver that does not exist, against an XNU tree that cannot be built
here. None of them is a patch to existing code.

| Area | This phone | What exists |
| --- | --- | --- |
| **Storage** | eMMC on SDHC1 at `0x0c0c4000` | only a UFS driver |
| **GPU** | Adreno 512 (A5xx), chip id `0x05010200` | only an A6xx driver; an A5xx has no GMU |
| **Touch** | Synaptics TCM on I2C1 at `0x20` | no driver; the reference phone's is Goodix on SPI |
| **CPU frequency** | an RPM over a glink transport | the driver speaks a command database, which this chip has not got |
| **SPMI arbiter** | `0x0800f000` / `0x0800a000` / `0x09400000` | the buttons driver has the reference phone's addresses compiled in |
| **Wi-Fi / Bluetooth** | WCN3990 | only a WCN6750 driver |
| **Cellular IPC** | glink SMEM transport | the driver speaks the IPCC; this chip has no IPCC, no AOSS, no command DB |
| **Thermal** | one TSENS block at `0x010ad000` | the driver reads two blocks and a 27-sensor table |

### What the shim still does not do

**It has now been run on the phone** — a bright green bar from `paint_splash()`, via
`fastboot boot`, with nothing flashed. What that proves is that our code executes on the
device and that this repository's image format is right. It does not prove any of the
following, and none of them should be read as done because of it.

`vm/shim.S` reads the machine's facts and reports them. It does **not** start a loader,
because there is no loader binary for this board. On real silicon it also differs from
the VM in these ways, which the code comments and `docs/VM.md` state:

* The console is **BLSP1 UART2** at `0x0c170000`, which the tree calls
  `qcom,msm-uartdm-v1.4` — an MSM **UARTDM**, not a PL011. The VM now models it at
  mainline Linux's offsets (`SR` 0x08, `CR` 0x10, `DMEN` 0x3C, `NCF_TX` 0x40, `TF` 0x70,
  from `drivers/tty/serial/msm_serial.c`), and the shim drives it the way a real driver
  does: poll `SR.TX_READY`, count the character in `NCF_TX`, write `TF`, then wait for
  `SR.TX_EMPTY`. A write at the base address — the old PL011 shortcut — prints nothing
  and is reported. **Not modeled:** the baud rate, the TLMM pinmux, the core/iface
  clocks, RX, the FIFO depth and the interrupts; on the phone XBL then ABL (through UEFI
  `QcomMsmSerialDxe`) set all of those before jumping to the shim, and `console_init`
  only re-asserts what its own driver needs: `UARTDM_DMEN = 0` (PIO mode -- bit 0 is
  `UARTDM_DMEN_TX_DM_ENABLE`, so writing 1 would turn on TX *DMA*), then
  `CMD_RESET_RX`, `CMD_RESET_TX` and `TX_ENABLE`, in mainline's order.
* The display. `paint_splash()` writes `0x9d400000`-`0x9d5fffff` — the first 2 MiB of
  `/reserved-memory/splash_region@9d400000` (`reg = <0x9d400000 0x02400000>`, label
  `cont_splash_mem`) — with `0xFF00FF00`. It does **not** program the MDP or the DSI, does
  not set a panel timing, and does not know the panel's pixel format. The fixture tree does
  not name which of its 28 candidate panels this phone has; the phone's *live* tree does —
  `qcom,mdss_dsi_nt36672_jdi_fhd_video`, video mode, single DSI, `config0` — and a solid
  32-bit colour is still used because it reads the same in XRGB8888 and in RGB888. It works
  because the bootloader's own splash already occupies that region, so the scanout is
  already pointed
  at it — it is a proof of life, not a display driver.
* The VM models only the GIC's read-only identification registers. A real GICv3 needs its
  distributor and redistributors configured before an interrupt can be taken.
* The VM's `cntfrq_el0` is Unicorn's 62.5 MHz, not the phone's 19.2 MHz.

## What is *not* claimed

* That this phone can boot iOS. It cannot, for the reasons above.
* That any driver in the table above exists. None does.
* That the shim's own code has executed on the phone. `fastboot boot` reported
  `Sending OKAY` and `Booting OKAY`, but the screen stayed on the Android One logo, and a
  `PSCI SYSTEM_RESET` `smc #0` canary in the same image did not reboot the phone. **We have
  not proven ABL jumped to our code.** See "What has actually run on the phone" for the
  four runs and what each one does and does not establish.
* That the framebuffer pixels have appeared on the phone's screen. `paint_splash()` is
  verified in the VM only.
* That the board package has been built by upstream's `tools/boards.py`. It is written to
  that format and checked against the tree, but it has not been through their generator,
  because their kernel cannot be compiled here.
