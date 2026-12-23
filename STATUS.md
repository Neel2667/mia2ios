# Status

**Nothing here boots iOS on this phone, and nothing here is claimed to.** This file says
exactly what exists, what has been verified, and what is blocking — so that nobody has to
guess which is which.

Last updated: 2026-12-23. Branch `arena/aa9b1176-mia2ios`.

## What is verified, and how

Every line below is checked by `make check`, which exits non-zero if any of it is wrong.

| What | How it is verified |
| --- | --- |
| The RAM window is read from the tree, not assumed | `ram_window()` reads `/memory`; it is the zero-filled placeholder the bootloader fills, so the answer says where it came from |
| The payload address is inside the RAM, 2.25 GiB below its top | computed, and reported as a fact rather than a fault |
| The loader keeps the kernel's window off the payload | `check_payload_carveout` reads `choose_window` and looks for the split at `pay_lo`/`pay_hi` |
| The loader patch applies and produces that split | `check_loader_patch` applies it hunk by hunk; `git apply --check` passes against upstream |
| The patch's arithmetic is right | `tests/c/forced_window.c.in` compiles the lines the patch adds and runs seven cases, including a forced base at the top of the RAM and an unaligned reservation end |
| The board package carries this chip's `gic_redist`, not the reference phone's | `check_board_package` parses it back and compares with the tree |
| The timer's INTID is one the tree offers | the tree's `/soc/timer` names PPIs 0–3 (INTIDs 16–19); the kernel's 27 — the ARM standard's EL1 virtual timer, PPI 11 — is not among them, because Qualcomm wires it to PPI 3 |
| The secure firmware's block is never mapped | `memory.conf` is generated from the tree and compared with the VM's own unmapped region |
| The shim is an arm64 Linux Image | `ARMd` at 0x38, `text_offset` 0x40, `image_size` the real size; the VM enters at `text_offset`, as a bootloader does |
| The shim runs | `make vm` — it reads the tree, walks the payload, reads the distributor and the timer, and reaches its handoff |

`make check` today: **0 errors, 8 warnings.** The 8 warnings are the driver gaps below.
They are warnings and not errors because they do not make the image wrong — they make it
incomplete.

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
* The VM models only the GIC's read-only identification registers. A real GICv3 needs its
  distributor and redistributors configured before an interrupt can be taken.
* The VM's `cntfrq_el0` is Unicorn's 62.5 MHz, not the phone's 19.2 MHz.

## What is *not* claimed

* That this phone can boot iOS. It cannot, for the reasons above.
* That any driver in the table above exists. None does.
* That the shim has run on the phone. It has run in the VM only.
* That the board package has been built by upstream's `tools/boards.py`. It is written to
  that format and checked against the tree, but it has not been through their generator,
  because their kernel cannot be compiled here.
