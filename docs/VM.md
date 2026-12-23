# The bring-up VM: what it models, and what it proves

```
./mia vm --memory-map
```

runs the boot shim from `vm/shim.S` — real AArch64 machine code, assembled by Keystone —
on a Unicorn CPU, against a memory map built from the Mi A2's own device tree.

## What it models

| Block | Address | Modelled as |
|---|---|---|
| RAM below the firmware | 0x80000000 – 0x85600000 | plain RAM; the shim, the tree and the stack live here |
| **the secure firmware's memory** | **0x85600000 – 0x95000000** | **deliberately not mapped** |
| RAM above the firmware | 0x95000000 – 0x9d400000 | plain RAM |
| **the splash framebuffer** | **0x9d400000 – 0x9f800000** | `cont_splash_mem` from `/reserved-memory/splash_region@9d400000`; every write is recorded, so a test can prove the shim painted it |
| RAM above the splash | 0x9f800000 – 0xa0000000 | plain RAM |
| **pstore (ramoops)** | **0xa0000000 – 0xa0400000** | `pstore_reserve_mem_region@0` from the live tree; every write is stored, so a test can read the shim's flight record back out exactly as the phone would |
| the payload window | 0xf0000000 – 0xf1000000 | plain RAM; `PAYLOAD_BASE` |
| GICD | 0x17a00000 | `GICD_CTLR` +0x00, `GICD_TYPER` +0x04 and `GICD_IIDR` +0x08 read-only, the rest zero |
| GICR | 0x17b00000 | reads return zero |
| BLSP1 UART2 | 0x0c170000 | an MSM UARTDM: `SR` +0x08, `CR` +0x10, `DMEN` +0x3C, `NCF_TX` +0x40, `TF` +0x70 (plus a VM-only `HALT` at +0x04) |
| TLMM, I2C1, eMMC, MDSS, Adreno | per the tree | mapped, reads zero, writes recorded |

The addresses are not QEMU's `virt` machine's. They are the Mi A2's, read out of
`tests/fixtures/jasmine_sprout-vendor.dtb` by `mia hwmap`.

**The RAM the VM maps is a subset of the phone's.** The live tree's `/memory/reg` has two
banks, `0x80000000`-`0x100000000` and `0x100000000`-`0x17E4C0000`, totalling `0xFE4C0000`
(4068.75 MiB) — the top 27.25 MiB of the nominal 4 GiB window is absent. The VM maps
`0x80000000`-`0xA0400000` plus the payload window, because that is all the shim touches.
An address in the second bank, or above `0xA0400000` generally, is **not** mapped here and
would fault, which is a limit of the VM and not a fact about the phone.

## What it proves

1. **The shim is real code that runs.** Unicorn executes it; nothing is simulated at the
   level of "the boot protocol". The shim really loads the tree's magic, really byte-swaps
   it, really walks the payload's entries, really reads the distributor's identity
   register.
2. **The device tree parses where the shim says it is.** The shim is handed the tree at
   0x84100000 and checks `0xd00dfeed` there.
3. **The payload parses where the loader says it is.** The shim is handed the XNUP
   container at `PAYLOAD_BASE` and checks `0x50554e58` there, then prints its size and
   its first entry's name.
4. **The interrupt controller is where the platform table says.** The shim reads
   `GICD_TYPER` at 0x17a00004 and `GICD_IIDR` at 0x17a00008 and prints both. On this chip
   the *redistributors* are at 0x17b00000, not the reference phone's 0x17a60000 — the
   shim's own address arithmetic is the check.

   This used to be wrong in a way that mattered: the shim read `0x17a00004` and called it
   `GICD_IIDR`, and the VM answered `0x17a00004` with the IIDR. Both agreed with each
   other and both disagreed with the chip, so every test passed while the shim printed
   `GICD_TYPER` under the label "gic iidr". The offsets are from mainline
   `include/linux/irqchip/arm-gic-v3.h`: `GICD_CTLR` 0x0000, `GICD_TYPER` 0x0004,
   `GICD_IIDR` 0x0008. A model that shares the code's error validates nothing, which is
   why `mia preflight` now compares the flight record's constants against the tree.
5. **A driver that writes into the secure firmware's memory faults immediately.** This is
   the most useful thing the VM does. Try it:

   ```console
   $ ./mia vm --shim out/bootshim.bin          # the real shim: reaches its handoff
   $ python3 -c '...'                          # a shim that writes 0x85600000
   FAULT: WRITE to the secure firmware's memory at 0x85600000 -- this is the modem's and
   the aDSP's own block (0x85600000-0x95000000); the kernel must never touch it
   ```

   On the phone the same write does not produce an error. It corrupts the modem.
6. **The shim leaves a record that survives a warm reboot.** The shim writes 128 bytes
   into the pstore region at 0xa0000000, and the VM stores them so a test can read them
   back exactly as the phone would. `./mia vm --flightlog` shows the record:

   ```console
   $ ./mia vm --flightlog
   flight record at offset 0x0
     ...
     GICD_TYPER     0x000000ff   (1024 SPIs, 8 CPUs)
     console_dead   0        the UARTDM accepted bytes
   ```

   The record holds `x0`/`x1` as ABL passed them, `CurrentEL`, `SCTLR_EL1`, `cntfrq_el0`,
   both distributor identity registers, `MSM_UART_SR` as found *before* `console_init`,
   `console_dead`, and the device tree magic. A test also asserts that with a stalled UART
   the record says `console_dead = 1` **and the green bar is still painted** — which is the
   case the feature exists for: no console, no cable, and something still says what
   happened.

   `mia preflight` checks that the shim's `LOG_BASE` and `LOG_SIZE` agree with the tree's
   pstore region and with the parser, so the writer and the reader cannot drift apart.

## What it does not prove

- **It does not boot iOS.** There is no iOS here, no XNU, no userland.
- **It does not boot XNU.** XNU needs the common kernel repository, theos, the iPhoneOS
  SDK and an IPSW. Those are out of scope for this toolchain by design.
- **It does not model the display, touch, storage, radio, PMIC or clocks.** A driver for
  any of those is untested here.
- **The timer frequency is Unicorn's, not the phone's.** `cntfrq_el0` reads 0x03b9aca0
  (62.5 MHz) because that is what Unicorn models; the phone's XO is 19.2 MHz. The shim
  reads the register to prove it is *reachable*, not to calibrate anything.
- **The GIC's identity value is a GIC-600's.** Real SDM660 silicon reports its own; the
  value here only proves the read path works.
- **The framebuffer is a model, and a weak one.** The VM records that the shim wrote
  `0x9d400000`-`0x9d5fffff` with `0xFF00FF00`; it does not model the MDP, the DSI, the
  panel timing, the pixel format, or whether the scanout is even pointed at that region.
  On the phone, `paint_splash()` works *because* the bootloader's splash already occupies
  that region -- it is a proof of life, not a display driver.
- **The console is a model, but not a PL011.** The device tree describes BLSP1 UART2 as
  `qcom,msm-uartdm-v1.4` at 0x0c170000, so the VM models an MSM UARTDM at mainline
  Linux's register offsets (`SR` 0x08, `CR` 0x10, `DMEN` 0x3C, `NCF_TX` 0x40, `TF` 0x70),
  taken from `drivers/tty/serial/msm_serial.c`. A character only appears on the console
  after `DMEN` is **zero** (PIO/FIFO mode -- bit 0 of that register is
  `UARTDM_DMEN_TX_DM_ENABLE`, so setting it would switch the transmitter to DMA),
  `CR.TX_ENABLE` is set, `NCF_TX` counts it, and it is written to `TF`; a write at the
  base address -- the old PL011 shortcut -- prints nothing and is reported. **What is still not modeled:** the baud rate, the TLMM pinmux, the core and
  iface clocks, the RX path, the FIFO's real depth, and the interrupts. On the phone
  those are the bootloader's job (XBL, then ABL through UEFI `QcomMsmSerialDxe`) and are
  already done before the shim is entered, so the shim's `console_init` only re-asserts
  the two registers its own driver depends on.

## Why not just use QEMU?

The upstream project already runs in QEMU (`make qemu-open`), and that run is worth
having. But QEMU's `virt` machine is **not this phone**: its GIC is at 0x08000000, its
UART at 0x09000000, its RAM at 0x40000000, and it has no secure-firmware block to stay
out of. A port whose platform table names the reference phone's addresses boots fine
there and fails on the device. This VM exists to make that failure happen on a PC.

The two are complementary: QEMU for "does XNU run at all", this VM for "is this port's
description of *this phone* self-consistent".
