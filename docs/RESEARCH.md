# Research: what "iOS on a Mi A2" actually is, as of December 2026

This file records what was found before any code was written, so that the rest of the
repository can be read against it. Every claim here is sourced; where a claim could not
be checked, it says so.

## 1. The short answer

**Real iOS can now boot on Snapdragon Android phones, but not on this one yet, and not
from a standing start.** Two open projects make it work, and both are the same idea:

1. Build Apple's **open-source XNU kernel** (published at `opensource.apple.com`, and
   mirrored by the projects) for the phone's chip, adding drivers for that phone's
   hardware.
2. **Spoof an iPhone's identity** to it — a device tree copied from an iPhone X, because
   the iPhone X is the last Apple device without pointer authentication, and Qualcomm
   chips do not implement PAC. iPhone XS and later need it.
3. Run the **unmodified iOS userland** from an IPSW the user downloads from Apple's own
   CDN on top. The projects ship no Apple files.
4. Boot it **from RAM** with `fastboot boot`, so nothing is written to the phone's
   storage and a reboot gives Android back.

The two projects:

| Project | Reference phone | Chip | State |
|---|---|---|---|
| [`dipa-studio/ios-sweet`](https://github.com/dipa-studio/ios-sweet) | Redmi Note 10 Pro (`sweet`) | SM7150 / Snapdragon 732G | Boots to the iOS home screen; touch, buttons, 6 of 8 cores, own UFS driver, HFS+ root in userdata. CPU rendering only. |
| [`oosexgang/hakios-xnu-kernel`](https://github.com/oosexgang/hakios-xnu-kernel) ("HakiOS"/"HackiOS") | POCO X5 Pro 5G (`redwood`) | SM7325 / Snapdragon 778G | Boots to the lock and home screen; GPU-drawn UI, Wi-Fi, audio, camera, 8 cores; UEFI port, XNU loader, Metal in progress. Also runs in QEMU. |

Community ports exist for the Pixel (2016, Snapdragon 821), Pixel 4 (855), Pixel 6a
(Tensor G1), LG V60 (865), Redmi Note 12 4G (685), Redmi Note 12 Pro, Galaxy S7
(Exynos 8890), OnePlus 7T, Redmi 5 Plus, Xiaomi Pad 6S Pro and others. The Galaxy S7
and the MediaTek ports show the approach is not Snapdragon-only.

A separate project, [`tiann`'s iDroid](https://pblcty.com/idroid-ios-on-android-open-source/),
runs iOS **inside an app** with no root and no flashing, using a recent kernel and the
GPU. It needs 6–8 GB of RAM, Android 11+ and recent cores; its known-issues page says
older cores such as the Cortex-A73 and A53 in a Snapdragon 685 lack needed instructions.
**That rules it out for this phone** (see §3).

## 2. Why the Mi A2 is harder than the phones that work

The reference phones are 2019–2021 mid-rangers on SM7150/SM7325. The Mi A2 is a 2018
phone on **SDM660**, and four things about it are not the reference phone's:

| | Reference phone (`redwood`, SC7280) | Mi A2 (`jasmine_sprout`, SDM660) |
|---|---|---|
| Power controller | RPMh + command DB | **RPM** over glink; no command DB, no AOSS mailbox |
| Modem IPC | IPCC | **glink SMEM transport** |
| Storage | UFS | **eMMC** (SDHC1 at 0x0c0c4000) |
| GPU | Adreno 642L (A6xx) | **Adreno 512 (A5xx)** |
| PMIC arbiter | 0x0c440000 / 0x0c40a000 / 0x0e600000 | **0x0800f000 / 0x0800a000 / 0x09400000** |
| GIC redistributors | 0x17a60000 | **0x17b00000** (one MB higher) |
| Virtual timer INTID | 27 works | **19** (Qualcomm numbers PPI 3 as INTID 19) |
| Touch | Goodix / FocalTech on SPI | **Synaptics TCM on I2C1** (0x20) or Novatek NVT (0x62) |
| Wi-Fi / BT | WCN6750 | **WCN3990** |
| Thermal | two blocks, 27 sensors | **one** TSENS block at 0x010ad000 |

Every one of those is a *driver*, not a number. The port that exists for this phone,
[`zeroproj/hakios-jasmine_sprout`](https://github.com/zeroproj/hakios-jasmine_sprout),
says so itself: its `device.conf` marks all seventeen areas `missing`, and its
`docs/port-notes.md` states plainly that **nothing has been run on the phone**. What it
has done is real and useful — it read the phone's own vendor device tree, wrote the SoC's
addresses into `soc.args`, and got the kernel built with its configuration to run in
QEMU. Its QEMU log ends in `panic … initproc failed to start`, which is where the
Apple-free path ends: `launchd` cannot start without a Darwin userland.

## 3. Is the Mi A2 even capable of it?

This is the question that decides whether the rest of the work is worth doing, so it is
worth being blunt.

**Against it:**

- **4 GB of RAM.** iOS 16 needs about 2.5 GB just for the system image, and the most
  advanced project loads the whole image into RAM. The Mi A2's 4 GB is the tightest of
  any phone in the list above; the Pixel (2016) port runs on 2 GB but only barely, and
  it uses the iPhone 8 firmware.
- **ARMv8.0 cores.** The Kryo 260 is four Cortex-A73 and four Cortex-A53. The iDroid
  project explicitly excludes A73/A53-class cores for lacking needed instructions.
  The XNU ports do run on 4 KB-page ARMv8.0 (the Snapdragon 685 port proves it), but
  only by building a 4 KB-page kernel.
- **eMMC, not UFS.** The only storage driver in the common kernel is UFS. An eMMC
  driver has to be written.
- **No UEFI for the board.** `edk2-msm` has an SDM660 SoC layer and nine devices of the
  family, but **no `jasmine_sprout`**; `edk2-msm-platina` (Mi 8 Lite, same chip) is
  called "broken" by its own author and has no Qualcomm runtime services. So the shim
  has to do the loader's UEFI half itself.
- **No GPU driver for A5xx.** Everything would be drawn by the CPU, at roughly 20–30 fps
  as the `sweet` port manages.

**For it:**

- The phone is **unlocked-bootloader friendly** (Xiaomi, `fastboot boot` supported), so
  nothing has to be flashed to try.
- **Mainline Linux already supports it** — `sdm660-mainline` has a
  `sdm660-xiaomi-jasmine` device tree, and postmarketOS ships
  `linux-postmarketos-qcom-sdm660` for it. That means the hardware is documented,
  the addresses are known, and the vendor kernel source (`MiCode/Xiaomi_Kernel_OpenSource`,
  branch `jasmine-q-oss`) is public. **This repository reads that tree directly.**
- The port notes for this phone are unusually complete and unusually honest about what
  is missing, which is the best possible starting point.

**Verdict:** a *bring-up* is realistic — a shim that boots, XNU that starts and prints,
and a kernel that runs on all eight cores with a framebuffer. A *usable iOS* is not:
no GPU, no storage driver, no Wi-Fi, no cellular, and a RAM budget that leaves nothing
for apps. That is the same place every one of the ports above is in, and it is a real
place to be.

## 4. What this repository does about it

The work splits into three layers, and this repository owns the middle one:

```
   the phone's own facts          this toolchain                the kernel
   ─────────────────────          ──────────────                ──────────
   vendor device tree    ──►  parse, verify, derive  ──►  boot-args, platform table
   (MiCode jasmine-q-oss)      boot images, payloads         (osexxgang/hakios-xnu-kernel)
                                a VM that runs the shim
```

Concretely:

- **`mia hwmap` / `mia report`** read the phone's own DTB and produce the hardware map
  and the `soc_*` boot-arguments. The nine values it derives match the reference
  project's `soc.args` for this phone **exactly** — that is the check that the reader is
  right.
- **`mia preflight`** catches the mistakes that cost a device *before* `fastboot boot`:
  the payload sitting inside the RAM the kernel will claim, a platform table naming the
  reference phone's redistributors, the timer INTID, the driver gaps.
- **`mia vm`** runs a real AArch64 boot shim under Unicorn on this phone's memory map,
  with the secure firmware's block left deliberately unmapped so a driver that writes
  there faults on the first attempt instead of on the phone.
- **`mia payload` / `mia bootimg` / `mia inspect`** build and read the exact container
  formats the ecosystem uses (XNUP, Android boot images v0–v4), plus the Apple formats
  needed to take an IPSW apart (IMG3, IMG4/DER, Mach-O arm64e).
- **`mia boardpkg`** generates the `board.dts` / `soc.dtsi` / `README.md` package the
  common kernel builds from, in the format its own `tools/boards.py new` writes. This is
  the piece that did not exist for this phone. Every value is derived from the tree, and
  `mia preflight --boardpkg` verifies the generated file against it — including that it
  does not carry the reference phone's `gic_redist`.

What it does **not** do, and cannot: build XNU (that needs theos and the iPhoneOS SDK),
or produce an iOS userland (that needs an IPSW from Apple). Those stay with the upstream
projects, and `docs/PORT-PLAN.md` says where this toolchain hands over to them.

## 5. Sources

Read on 2026-12-23.

- `oosexgang/hakios-xnu-kernel` — README, `Documentation/qemu.md`,
  `arch/arm64/boot/mkpayload.py`, `arch/arm64/boot/mkboot.py`,
  `arch/arm64/boot/dts/qemu-virt/`.
- `zeroproj/hakios-jasmine_sprout` — `device.conf`, `soc.args`,
  `docs/port-notes.md`, `docs/qemu-boot.md`, `tools/soc-args-caf.py`,
  `prebuilt/device-tree.dtb` (the Mi A2's own tree, compiled from
  `MiCode/Xiaomi_Kernel_OpenSource` branch `jasmine-q-oss`).
- `dipa-studio/ios-sweet` — README.
- `sdm660-mainline/linux` — the `sdm660-xiaomi-jasmine` device tree and the
  `sdm660-xiaomi-common.dtsi` discussion.
- `hackiosx.dev/compatibility` and `hackiosx.dev/` — the device/chip compatibility
  tables and the "what works / what does not" lists.
- Android Authority, *Forget custom ROMs, you can now run iOS on Android phones*;
  Korben, *HakiOS — Booting a real iOS on an Android smartphone*;
  pblcty.com, *iOS on Android: open-source iDroid app needs no root*.
