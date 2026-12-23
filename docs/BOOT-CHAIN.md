# The boot chain: what runs, in what order, and where this project sits

## 1. The phone as it ships

Qualcomm's own chain on SDM660, unchanged by anything here:

```
PBL  (in ROM)          finds XBL, verifies it, runs it
 └► XBL                the secondary bootloader: clocks, DDR, storage, USB
     ├► TZ             TrustZone: the secure world, the modem's and aDSP's firmware
     ├► RPM            the resource power manager (glink, not RPMh on this chip)
     └► ABL            the Android bootloader: fastboot, verified boot, the boot image
         └► Linux      the Android kernel, from the boot partition
```

Nothing in this repository touches PBL, XBL, TZ, RPM or ABL. **The phone's bootloader is
never modified.** That is what makes the whole approach survivable: `fastboot boot`
loads an image into RAM and jumps to it, and a reboot puts Android back.

## 2. The chain this project is building

```
ABL  (unmodified)
 └► the boot shim        vm/shim.S  ── this repository
     ├► the XNU loader   xnuloader/loader.c  ── the common kernel repository
     │   ├► builds the device tree from the phone's own
     │   ├► sets up the platform table (GIC, UART, cores, PSCI)
     │   └► jumps to the kernel
     └► the XNU kernel    xnu/  ── the common kernel repository, built for SDM660
         └► launchd → backboardd → SpringBoard → apps
             (the iOS 16 userland, from an IPSW the user supplies)
```

The shim is the piece that does not exist for this phone. On the reference phone it is a
few hundred bytes of assembly in front of a UEFI image, and it does three things: copy
the UEFI image to its base, copy the payload to `PAYLOAD_BASE`, and jump. On this phone
there is **no UEFI for the board**, so the shim has to do what the loader's UEFI half
would have done:

| What a UEFI would do | What the shim must do instead |
|---|---|
| Hand over a memory map | Read it, or be told it: the RAM is 0x80000000, 4 GiB, and the firmware owns 0x85600000-0x95000000 |
| Hand over a framebuffer | Nothing yet: the display is not driven, so the kernel draws nothing |
| Hand over the device tree | Pass the bootloader's tree straight through, or patch it in place |
| Start `loader.efi` | Start the loader directly, with the environment in registers |

`vm/shim.S` implements the third and part of the first, and proves the contract: it
reads the tree, walks the payload, reads the distributor, reads the timer, and reports.
It does **not** start a loader, because there is no loader binary for this board yet.

## 3. Where the payload goes, and why that is the first real problem

`xnuloader/loader.c` defines `PAYLOAD_BASE = 0xF0000000` and the boot shim copies the
XNUP container there. The loader then asks the firmware for the memory map, takes the
largest free block, and claims it for the kernel.

| | reference phone (`redwood`) | this phone (`jasmine_sprout`) |
|---|---|---|
| RAM | 0x80000000, 12 GiB → ends at 0x380000000 | 0x80000000, **4 GiB** → ends at 0x180000000 |
| `PAYLOAD_BASE` | 0xF0000000 — **above** the RAM | 0xF0000000 — **the last 16 MiB of the RAM** |
| consequence | the kernel never sees the payload | the kernel's window covers the payload |

This is not a tuning problem; it is a collision, and `mia preflight` reports it as an
error. Two ways out, both real work:

1. **Move `PAYLOAD_BASE`** to somewhere the kernel will not claim. The phone's own tree
   gives candidates: the splash region at 0x9d400000 (36 MiB, reserved for the
   framebuffer) is too small for a 2.5 GB image, and the top of the RAM is exactly what
   the kernel wants. There is no free 16 MiB at a fixed address that is not either
   reserved or about to be claimed.
2. **Make the loader's window exclude the top of the RAM.** The loader already takes the
   largest free block; teaching it to leave the payload's 16 MiB alone is a change in
   `xnuloader/loader.c`, in the block that picks the region.

Option 2 is the one the port notes point at, and it is the one this toolchain is built
to verify: `mia preflight` states the collision, and `mia vm` will fault on any access
to the region once the loader is taught to reserve it.

## 4. The command line

The kernel is told the phone's addresses on its command line, because the drivers read
them from there rather than from compiled-in defaults. `mia cmdline` produces:

```
debug=0x8 serial=3 rd=md0 cpus=8 bootcpu=7 cpufreq=1 socinfo=1
soc_ipa_base=0x147c0000 soc_gsi_base=0x14784000 soc_smem=0x86000000
soc_mpss_mem=0x8ac00000 soc_rsc=0x778000 soc_apps_smmu=0x5040000
soc_imem=0x14600000 soc_ipa_stream=0x19c0 soc_ipa_stream_uc=0x19c2
```

263 bytes of the 512 the boot image's command-line field holds. Every value is read out
of the phone's own tree by `mia soc-args`; none is written down by hand. Three arguments
the reference phone needs are **absent on this chip** and are therefore omitted rather
than invented: `soc_cmd_db`, `soc_ipcc`, `soc_aoss`.

## 5. What the VM can and cannot tell you

See `docs/VM.md`. In one line: the VM proves the boot chain's *first link* is
self-consistent on this phone's memory map. It does not boot iOS, and it does not boot
XNU.
