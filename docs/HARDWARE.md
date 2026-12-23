# The Mi A2's hardware, as read out of its own device tree

This file is **generated** by `tools/gen-hardware-doc.py` from
`tests/fixtures/jasmine_sprout-vendor.dtb` -- the Mi A2's own device tree, compiled from
`MiCode/Xiaomi_Kernel_OpenSource` branch `jasmine-q-oss` (kernel 4.4.192). Regenerate it
with:

```
./tools/gen-hardware-doc.py > docs/HARDWARE.md
```

Nothing here is written by hand. Where the tree does not say something, the file says so
rather than filling the gap, because a guessed address in a bring-up is worse than an
admitted unknown.

## 1. The phone

| | |
|---|---|
| Model | Xiaomi Mi A2 |
| Board | `jasmine_sprout` |
| SoC | SDM660 (Snapdragon 660), `qcom,msm-id` = 0x13d (317) |
| CPU | 8 cores: `0x0`, `0x1`, `0x2`, `0x3`, `0x64`, `0x65`, `0x66`, `0x67` |
| RAM | 0x80000000, 4 GiB -- **not in the tree**; the bootloader fills `/memory` |
| Storage | eMMC (SDHC1) |
| GPU | Adreno 512 (A5xx), chip id 0x05010200 |
| Touch | Synaptics TCM on I2C1 (0x20), or Novatek NVT on I2C1 (0x62) |
| Wi-Fi / BT | WCN3990 |
| PMIC | PM660 + PM660L |
| Modem IPC | glink SMEM transport (no IPCC, no AOSS, no command DB) |

## 2. The blocks, and where the tree says they are

| Block | Address | Size | IRQ | Where in the tree |
|---|---|---|---|---|
| GICv3 distributor | `0x17a00000` | `0x10000` | 9 | `/soc/interrupt-controller@17a00000` |
| GICv3 redistributors | `0x17b00000` | `0x100000` | 9 | `/soc/interrupt-controller@17a00000` |
| SPMI arbiter (core) | `0x800f000` | `0x1000` | 326 | `/soc/qcom,spmi@800f000` |
| SPMI arbiter (channels) | `0x8400000` | `0x1000000` | 326 | `/soc/qcom,spmi@800f000` |
| SPMI arbiter (observer) | `0x9400000` | `0x1000000` | 326 | `/soc/qcom,spmi@800f000` |
| SPMI arbiter (interrupt) | `0xa400000` | `0x220000` | 326 | `/soc/qcom,spmi@800f000` |
| SPMI arbiter (config) | `0x800a000` | `0x3000` | 326 | `/soc/qcom,spmi@800f000` |
| global clock controller | `0x100000` | `0x94000` | -- | `/soc/clock-controller@100000` |
| RPM message RAM | `0x778150` | `0x5000` | -- | `/soc/qcom,rpm-master-stats@778150` |
| RPM glink transport | `0x778000` | `0x7000` | 168 | `/soc/qcom,glink-smem-native-xprt-rpm@778000` |
| eMMC (SDHC1) | `0xc0c4000` | `0x1000` | 110, 112 | `/soc/sdhci@c0c4000` |
| SD card (SDHC2) | `0xc084000` | `0x1000` | 1 | `/soc/sdhci@c084000` |
| UFS host controller | `0x1da4000` | `0x3000` | 265 | `/soc/ufshc@1da4000` |
| MDSS (display) | `0xc900000` | `0x90000` | 83 | `/soc/qcom,mdss_mdp@c900000` |
| the display's buffer (splash region) | `0x9d400000` | `0x2400000` | -- | `/reserved-memory/splash_region@9d400000` |
| Adreno GPU | `0x5000000` | `0x40000` | 300 | `/soc/qcom,kgsl-3d0@5000000` |
| GPU's SMMU | `0x5040000` | `0x10000` | -- | `/soc/qcom,kgsl-iommu` |
| CCI (cameras) | `0xca0c000` | `0x4000` | 295 | `/soc/qcom,cci@ca0c000` |
| shared memory (SMEM) | `0x86000000` | `0x200000` | -- | `/soc/qcom,smem@86000000` |
| IPA registers | `0x147c0000` | `0x4effc` | 333, 432 | `/soc/qcom,ipa@14780000` |
| IPA GSI | `0x14784000` | `0x26934` | 333, 432 | `/soc/qcom,ipa@14780000` |
| IMEM | `0x146bf000` | `0x1000` | -- | `/soc/qcom,msm-imem@146bf000` |
| modem glink transport | `0x86000000` | `0x200000` | 452 | `/soc/qcom,glink-smem-native-xprt-modem@86000000` |
| aDSP glink transport | `0x86000000` | `0x200000` | 157 | `/soc/qcom,glink-smem-native-xprt-adsp@86000000` |
| cDSP glink transport | `0x86000000` | `0x200000` | 513 | `/soc/qcom,glink-smem-native-xprt-cdsp@86000000` |
| modem PIL (MSS) | `0x4080000` | `0x100` | 448 | `/soc/qcom,mss@4080000` |
| aDSP PIL (LPASS) | `0x15700000` | `0x100` | 162 | `/soc/qcom,lpass@15700000` |
| cDSP PIL (Turing) | `0x1a300000` | `0x100` | 518 | `/soc/qcom,turing@1a300000` |
| TSENS (thermal sensors) | `0x10ad000` | `0x2000` | 184, 430 | `/soc/tsens@10ad000` |
| console UART | `0xc170000` | `0x1000` | 108 | `/soc/serial@0c170000` |
| I2C1 (the touch's bus) | `0xc175000` | `0x600` | 95 | `/soc/i2c@c175000` |
| TLMM (GPIO) | `0x3000000` | `0xc00000` | 208 | `/soc/pinctrl@03000000` |
| the PMICs | -- | -- | -- | `qcom,pm660@0, qcom,pm660@1, qcom,pm660l@2, qcom,pm660l@3` |

## 3. What the tree says this chip does *not* have

| Block | Why |
|---|---|
| APCS / OSM core clocks | no node in the tree |
| the DSI controller | no node in the tree |
| IPCC mailbox | no node in the tree |
| AOSS mailbox | no node in the tree |
| command DB | no node in the tree |
| Wi-Fi / BT (WCN3990) | no node in the tree |

## 4. The secure firmware's memory (not the kernel's)

| Region | Address | Size |
|---|---|---|
| `wlan_msa_guard` | `0x85600000` | `0x100000` |
| `wlan_msa_mem` | `0x85700000` | `0x100000` |
| `removed_regions` | `0x85800000` | `0x3700000` |
| `modem_fw_region` | `0x8ac00000` | `0x7e00000` |
| `adsp_fw_region` | `0x92a00000` | `0x1e00000` |
| `pil_mba_region` | `0x94800000` | `0x200000` |
| `cdsp_fw_region` | `0x94a00000` | `0x600000` |

Contiguous from `0x85600000` to `0x95000000`. A kernel that writes here does not get an error; it corrupts the modem. `mia vm` leaves this block unmapped on purpose, so such a write faults on the PC instead.

## 5. The boot-arguments this phone needs

```
soc_ipa_base       0x147c0000
soc_gsi_base       0x14784000
soc_smem           0x86000000
soc_mpss_mem       0x8ac00000
soc_rsc            0x778000
soc_apps_smmu      0x5040000
soc_imem           0x14600000
soc_ipa_stream     0x19c0
soc_ipa_stream_uc  0x19c2
```

Full command line, 263 of the 512 bytes the boot image's field holds:

```
debug=0x8 serial=3 rd=md0 cpus=8 bootcpu=7 cpufreq=1 socinfo=1 soc_ipa_base=0x147c0000 soc_gsi_base=0x14784000 soc_smem=0x86000000 soc_mpss_mem=0x8ac00000 soc_rsc=0x778000 soc_apps_smmu=0x5040000 soc_imem=0x14600000 soc_ipa_stream=0x19c0 soc_ipa_stream_uc=0x19c2
```

Omitted, because this chip has no such block:

- `soc_cmd_db`: no command DB on this chip (SDM660 predates it)
- `soc_ipcc`: no IPCC on this chip: the IPC to the modem is the glink SMEM transport
- `soc_aoss`: no AOSS mailbox on this chip

## 6. What differs from the reference phone

The common kernel's drivers were written for `redwood` (SC7280 (Snapdragon 778G)). These are the differences, and what each one costs.

| Area | Reference | This phone | Verdict |
|---|---|---|---|
| gic_redist | 0x17a60000 | 0x17b00000 | value |
| spmi_arb | 0xc440000 | 0x800f000 | block |
| storage | UFS | eMMC (SDHC1) | driver |
| gpu | Adreno 642L (A6xx), chip id 0x06030500 | Adreno 512 (A5xx), chip id 0x05010200 | driver |
| touch | Goodix / FocalTech on SPI | Synaptics TCM on I2C1 (0x20), or Novatek NVT on I2C1 (0x62) | driver |
| wifi | WCN6750 | WCN3990 | driver |
| ipc | IPCC | glink SMEM transport (no IPCC, no AOSS, no command DB) | driver |
| smem | 0x80900000 | 0x86000000 | value |
| ipa | 0x1e40000 | 0x147c0000 | value |
| thermal | 0xc263000,0xc265000 | 0x10ad000 | driver |
| timer_intid | 27 (architectural) | 19 | value |
| ufs | 0x1d84000 | 0x1da4000 (in the tree, absent on the phone) | driver |

`value` = a boot-argument or a platform-table entry can carry it. `block` = a different kind of hardware block. `driver` = different hardware, so new code.

## 7. What the tree cannot tell you

- the tree states the preferred panel interface ('dsi') but not which panel this phone has: 28 candidate panel nodes. Read the panel off the phone's live device tree before writing down the framebuffer's geometry.
- /memory is the zero-filled placeholder the bootloader fills. The RAM base is not in the tree -- it comes from the firmware's PlatformMemoryMapLib (0x80000000 for this chip).

