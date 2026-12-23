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
| Hand over a memory map | Read it, or be told it: the RAM is 0x80000000-0x17E4C0000 in two banks, and the firmware owns 0x85600000-0x95000000 |
| Hand over a framebuffer | Nothing yet: the display is not driven, so the kernel draws nothing |
| Hand over the device tree | Pass the bootloader's tree straight through, or patch it in place |
| Start `loader.efi` | Start the loader directly, with the environment in registers |

`vm/shim.S` implements the third and part of the first, and proves the contract: it
reads the tree, walks the payload, reads the distributor, reads the timer, and reports.
It does **not** start a loader, because there is no loader binary for this board yet.

## 3. Where the payload goes, and why the address is not the problem

`xnuloader` puts `PAYLOAD_BASE` at 0xF0000000 and the boot shim copies the XNUP container
there. The loader then asks the firmware for the memory map, takes the largest free
block, and claims it for the kernel.

| | reference phone (`redwood`) | this phone (`jasmine_sprout`) |
|---|---|---|
| RAM | 0x80000000, 12 GiB → ends at 0x380000000 | 0x80000000, **0xFE4C0000 (4068.75 MiB)** → ends at **0x17E4C0000**, not 0x180000000 |
| `PAYLOAD_BASE` | 0xF0000000 — **inside** the RAM (10.25 GiB below its top) | 0xF0000000 — **inside** the RAM (2.22 GiB below its top), in the first of two banks |

**The address is inside the RAM on both phones.** An earlier version of this document
said 0xF0000000 was "above the RAM" on the reference phone and "the last 16 MiB of the
RAM" on this one. Both were wrong: 0xF0000000 is 3.75 GiB, which is inside 12 GiB of RAM
starting at 2 GiB, and the last 16 MiB of this phone's RAM is 0x17D4C0000-0x17E4C0000,
not 0xF0000000.

The RAM figure itself was also wrong. It is not 4 GiB: the live `/memory/reg` has two
banks, `0x80000000` of 2 GiB and `0x100000000` of 2020.75 MiB, and the top 0x1B40000
(27.25 MiB) of the nominal 4 GiB window is absent. The total is 0xFE4C0000. See
`docs/HARDWARE.md` section 6 for the live tree.

What keeps the payload safe is not the address. It is `choose_window`, in
`arch/arm64/boot/src/window.c`, which splits the largest free block around the payload
reservation before claiming anything:

```c
uint64_t pay_lo = PAYLOAD_BASE, pay_hi = PAYLOAD_BASE + PAYLOAD_MAX_SIZE;
...
/* the payload sits in RAM that UEFI may consider free: stay clear of it */
if (lo < pay_hi && hi > pay_lo) {
        uint64_t below = pay_lo > lo ? pay_lo - lo : 0, above = hi > pay_hi ? hi - pay_hi : 0;
        if (below > above) { hi = pay_lo; } else { lo = pay_hi; }
}
```

On this phone that leaves the kernel the part above the reservation,
0xF4000000-0x180000000 — 2.19 GiB, which `MAX_MEM_SIZE` does not clip. The payload is
never in the kernel's window.

So `mia preflight` reports the geometry as a fact and then **verifies the split**, rather
than treating the address as a fault. That is what `check_payload_carveout` does, and it is
what `patches/jasmine_sprout-xnuloader.patch` is about: the split is correct on the path
the loader takes by default, and the patch closes the one path that bypasses it.

## 3b. What the patch changes, and what it does not

`patches/jasmine_sprout-xnuloader.patch` makes two changes to `choose_window`:

1. **The `forced_base` path bypassed the split.** When the kernel is started with
   `physbase=`, `choose_window` set `best_base` to the forced address and `best_size` to
   `MAX_MEM_SIZE` without looking at the payload reservation at all. A `physbase=` inside
   the RAM would have put the kernel's window over the payload. The patch applies the same
   split there.
2. **`MAX_MEM_SIZE` is 7.75 GB and this phone has 4068.75 MiB.** A forced base near the top of
   the RAM asked for a window running past the end of the RAM, and
   `allocate_pages(AllocateAddress, ...)` then failed with "no free range". The patch
   clamps a forced window to the RAM the memory map actually offers.

Both are written as subtractions, never sums. `best_size` is `MAX_MEM_SIZE` and
`best_base` is a 64-bit address, so `best_base + best_size` can wrap, and a wrapped sum
passes a `>` test and hands the kernel a window that does not exist. The clamp is
therefore `ram_top - best_base < best_size`, guarded by `best_base >= ram_top` so the
subtraction cannot underflow to a huge unsigned value.

The part of the window *above* the reservation is measured from `pay_hi` rounded **up**
to `BASE_ALIGN`, not from `pay_hi` itself. Measuring it from the unrounded end lets
`best_base + best_size` run past the top of the RAM whenever `pay_hi` is not already
aligned -- which is the case on this phone, where the reservation ends at 0xF4000100.

`tests/c/forced_window.c.in` compiles the exact lines the patch adds and runs seven
cases against them, including both of the above; the same harness run against the
arithmetic the patch replaced fails, which is what makes it a test rather than a
demonstration.

The patch does **not** add a timer INTID, and it cannot: `struct platform`
(`src/platform.h`) has no such field, and `platforms.h` is generated from the board
package by `tools/boards.py gen`. The timer's INTID is compiled into the kernel, in
`arch/arm64/kernel/gic_v3_irq.c`, and is patched separately
(`patches/jasmine_sprout-gic-vtimer.patch`).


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
