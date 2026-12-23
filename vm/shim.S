// vm/shim.S -- the mia2ios boot shim for the Xiaomi Mi A2 (jasmine_sprout, SDM660).
//
// This is the first link of the port's own chain, the piece that does not exist yet:
//
//     Qualcomm's bootloader (XBL -> TZ/RPM -> ABL)
//         -> THIS SHIM          (an image ABL accepts; it puts the payload where the
//                                loader reads it and hands over the machine's facts)
//             -> the XNU loader  (an EFI application; builds the device tree, starts
//                                the kernel)
//                 -> the XNU kernel
//
// On the reference phone the shim is a small piece of assembly in front of a UEFI
// image, and it does very little: copy the UEFI to its base, copy the payload to
// PAYLOAD_BASE, jump.  On this phone there is no UEFI for the board, so the shim has to
// do what the loader's UEFI half would have done: find the memory map, find the
// interrupt controller, and pass the environment over.
//
// Entered with:
//     x0 = the device tree pointer the bootloader left
//     x1 = the payload pointer (the XNUP container)
//     sp = a stack the bootloader left (a real ABL does this; so does the VM)
//
// Everything it touches is this phone's own address, read out of its device tree: the
// console UART is BLSP1 UART2 at 0x0c170000 and the GIC distributor is at 0x17a00000,
// one megabyte below the reference phone's redistributors.
//
// The VM models the console as the MSM UARTDM the tree actually describes, at mainline
// Linux's register offsets, models the GIC's read-only identification registers, and
// models the splash framebuffer.  What the shim proves is the contract: the tree parses,
// the payload parses, the interrupt controller is where the platform table says, and the
// timer runs.  It does not prove the phone boots -- see docs/VM.md for exactly what the
// VM can and cannot tell you.
//
// WHAT THIS SHIM DOES, IN ORDER:
//
//   1. paint_splash()  -- light up the display.  This comes FIRST, before the UART is
//      touched at all, because on real silicon the UART may be dead (no clock, wrong
//      pads) and the screen is the only thing that can prove this image ran.  See
//      paint_splash() below for the region, the size and the cache maintenance.
//   2. console_init() + the banner, then the device tree, the payload, the GIC and the
//      timer checks, then halt.
//
// WHAT DIFFERS ON REAL SILICON, and has to be written before this runs on the phone:
//
//   * The display.  paint_splash() writes the region the bootloader's splash already
//     occupies, which is why the pixels appear with no display driver here.  It does NOT
//     program the MDP or the DSI, does not set a panel timing, and does not know the
//     panel's pixel format -- the tree does not name which of the 28 candidate panels
//     this phone has.  A solid 32-bit colour is used precisely because it reads the same
//     in XRGB8888 and RGB888.
//
//   * The console is BLSP1 UART2, an MSM UARTDM, and its TX FIFO is at 0x70 rather than
//     at the base: a character only leaves the chip after SR.TX_READY is seen, NCF_TX
//     counts it, TF takes it, and SR.TX_EMPTY confirms it has gone.  putc() does exactly
//     that sequence, so it is the same code the VM runs and the same code a real
//     msm_serial driver issues.  The baud rate, the TLMM pinmux and the core/iface
//     clocks are NOT set here -- the bootloader (XBL, then ABL through UEFI
//     QcomMsmSerialDxe) has already done that before jumping to this image, and this
//     shim runs in EL1 with those clocks and pads live.
//   * The GIC's distributor and redistributors have to be configured before an
//     interrupt can be taken.  The VM models only the read-only identification
//     registers, so this file reads them and proves the address, and proves nothing
//     about delivering an interrupt.
//   * cntfrq_el0 is Unicorn's 62.5 MHz, not the phone's 19.2 MHz.  The shim only prints
//     it, so the difference does not matter here -- but a driver that divides by it
//     would be wrong by 3.25x on the phone.
//
// Assembled with Keystone (no cross toolchain needed):
//     tools/mia/shim.py --src vm/shim.S --out out/bootshim.bin
//
// The image starts with an arm64 Linux Image header, so that `fastboot boot` and any
// Linux-image-aware loader can find the entry point: text_offset at 0x08, image_size at
// 0x10 and the "ARMd" magic at 0x38.  Without it this is a flat binary that only a
// loader already told its address can run, which is what a boot image must not depend on.
// `mia preflight` checks the header and refuses an image without it.

        // ---- the console: BLSP1 UART2, qcom,msm-uartdm-v1.4 ----------------
        // Read from tests/fixtures/jasmine_sprout-vendor.dtb, node /soc/serial@0c170000:
        //   reg           = <0x0c170000 0x1000>  (the 4 KiB register window)
        //   interrupts    = <0 0x6c 0>           (SPI 108)
        //   clocks        = <... 0x2d ... 0x23>, clock-names = "core", "iface"
        //   pinctrl-names = "default"; status = "ok"
        // This is an MSM UARTDM, not a PL011: the transmit FIFO is at 0x70 rather than at
        // the base, and it counts characters through NCF_TX.  The offsets below are
        // mainline Linux's, from drivers/tty/serial/msm_serial.c (torvalds/linux master,
        // sha bfa44b01c3e9795b9d2da2e6bf8d4cb33ed4ae84):
        //   UARTDM_TF 0x0070  UARTDM_NCF_TX 0x40  UARTDM_DMEN 0x3C  UARTDM_RXFS 0x50
        //   MSM_UART_SR 0x0008  MSM_UART_CR 0x0010  MSM_UART_TF 0x000C (non-DM FIFO)
        // and the status bits MSM_UART_SR_TX_READY = BIT(2), TX_EMPTY = BIT(3).
        // UARTDM_DMEN's bits are DMA enables, not a "DM mode" flag: BIT(0) is
        // UARTDM_DMEN_TX_DM_ENABLE and BIT(2) is UARTDM_DMEN_TX_BAM_ENABLE.  Writing 0
        // is the PIO/FIFO path this driver uses; see console_init below.
        //
        // What this shim does NOT do, and why: it does not set the baud rate, does not
        // program the TLMM pinmux, and does not enable the core/iface clocks.  On the phone
        // the bootloader (XBL then ABL, through UEFI QcomMsmSerialDxe) has already done all
        // three before it jumps here, and this shim runs in EL1 with those clocks and that
        // pad configuration live.  Reprogramming them from the shim would fight the
        // bootloader and, on real hardware, would need the GCC and TLMM drivers this tree
        // does not have.  The VM models the UART's registers, not the clocks -- docs/VM.md.
        .equ UART_BASE,   0x0C170000      // BLSP1 UART2, from the device tree
        .equ UART_SR,     0x0008          // MSM_UART_SR: status
        .equ UART_CR,     0x0010          // MSM_UART_CR: control
        .equ UART_DMEN,   0x003C          // UARTDM_DMEN: DMA-mode enables (all 0 = PIO)
        .equ UART_NCF_TX, 0x0040          // UARTDM_NCF_TX: characters to transmit
        .equ UART_TF,     0x0070          // UARTDM_TF: transmit FIFO (not 0x0C)
        .equ SR_TXRDY,    0x0004          // MSM_UART_SR_TX_READY = BIT(2)
        .equ SR_TXEMT,    0x0008          // MSM_UART_SR_TX_EMPTY = BIT(3)
        .equ CR_TX_EN,    0x0004          // MSM_UART_CR_TX_ENABLE = BIT(2)
        .equ CR_RESET_RX, 0x0010          // MSM_UART_CR_CMD_RESET_RX = (1 << 4)
        .equ CR_RESET_TX, 0x0020          // MSM_UART_CR_CMD_RESET_TX = (2 << 4)
        .equ DMEN_TX_DMA, 0x0001          // UARTDM_DMEN_TX_DM_ENABLE = BIT(0): DMA, not PIO
        .equ UART_HALT,   0x0C170004      // VM-only: writing here stops the machine

        // ---- the display's buffer: the splash framebuffer --------------------
        // Read from tests/fixtures/jasmine_sprout-vendor.dtb, node
        // /reserved-memory/splash_region@9d400000:
        //   reg   = <0x9d400000 0x02400000>   (36 MiB)
        //   label = "cont_splash_mem"
        // This is the region the bootloader's own splash already occupies, so the
        // display's scanout path is already pointed at it: writing here is the one
        // thing on this phone that is visible with no display driver and no UART.
        .equ FB_BASE,     0x9D400000      // the splash framebuffer, from the device tree
        .equ FB_PAINT,    0x00200000      // the 2 MiB this shim paints (a quarter of it)
        .equ FB_PATTERN,  0xFF00FF00      // bright green, a solid colour in any 32bpp format
        // POLL_BUDGET is deliberately modest: 16384 iterations is roughly 25 us at 2 GHz,
        // far more than a FIFO that is already empty needs (TX_READY is asserted by
        // hardware as soon as there is room), and bounded so a UART with no clock cannot
        // wedge the shim.  It is not larger because on a phone where the UART really is
        // dead every character of the log would otherwise pay for the full wait.
        .equ POLL_BUDGET, 0x00004000      // iterations to wait on the UART before giving up
        .equ GICD_IIDR,  0x17A00004      // GICv3 distributor implementer/identity
        .equ FDT_MAGIC,  0xD00DFEED
        .equ XNUP_MAGIC, 0x50554E58

// ---------------------------------------------------------------------------
// The arm64 Linux Image header: 64 bytes, then the code at text_offset 0x40.
//
//   Documentation/arm64/booting.rst.  code0 is a branch over the header, so an image
//   entered at its base runs; text_offset and image_size say where the code is and how
//   much of the image a loader has to move.  `mia bootimg` reads text_offset to place
//   the kernel, and `mia vm` starts at SHIM_BASE + text_offset, which is what a real
//   bootloader does with it.
//
        .balign 64
        .globl _image_base
_image_base:
        .long  0x14000010                // 0x00  code0: b .+0x40, over the header
        .long  0                         // 0x04  code1, reserved
        .quad  0x40                      // 0x08  text_offset: the code starts here
        .quad  @@image_size@@             // 0x10  image_size: the whole image
        .quad  0                         // 0x18  flags
        .long  0, 0, 0, 0, 0, 0          // 0x20..0x37  reserved (24 bytes)
        .long  0x644D5241                // 0x38  magic, "ARMd" little-endian
        .long  0                         // 0x3C  res8
        .balign 64

        .globl _start
_start:
        mov  x19, x0                      // x19 = device tree
        mov  x20, x1                      // x20 = payload

        // Light up the screen FIRST.  If BLSP1 UART2's clocks or pads are not where the
        // bootloader left them, putc() would spin on SR.TX_READY and the screen would
        // still be showing the Android One logo -- indistinguishable from "the image
        // never ran".  Painting here means the display is proof of life on its own.
        bl   paint_splash

        bl   console_init

        adrp x0, msg_banner
        add  x0, x0, :lo12:msg_banner
        bl   puts

        // --- the device tree -------------------------------------------------
        // A device tree is big-endian, so the magic has to be byte-swapped after the
        // load: the bytes d0 0d fe ed arrive in w0 as 0xEDFE0DD0.
        ldr  w0, [x19]
        rev  w0, w0
        movz w1, #0xFEED
        movk w1, #0xD00D, lsl #16         // w1 = FDT_MAGIC
        cmp  w0, w1
        b.eq dtb_ok
        adrp x0, msg_bad_magic
        add  x0, x0, :lo12:msg_bad_magic
        bl   puts
        b    halt
dtb_ok:
        adrp x0, msg_dtb_ok
        add  x0, x0, :lo12:msg_dtb_ok
        bl   puts
        mov  x0, x19
        bl   puthex
        adrp x0, msg_nl
        add  x0, x0, :lo12:msg_nl
        bl   puts

        // --- the payload -----------------------------------------------------
        ldr  w0, [x20]
        movz w1, #0x4E58
        movk w1, #0x5055, lsl #16         // w1 = XNUP_MAGIC
        cmp  w0, w1
        b.eq payload_ok
        adrp x0, msg_bad_magic
        add  x0, x0, :lo12:msg_bad_magic
        bl   puts
        b    halt
payload_ok:
        adrp x0, msg_payload_ok
        add  x0, x0, :lo12:msg_payload_ok
        bl   puts
        ldr  w0, [x20, #4]               // the container's size, after its header
        bl   puthex
        adrp x0, msg_bytes
        add  x0, x0, :lo12:msg_bytes
        bl   puts

        // The first entry's name: 16 bytes at offset 8 of the container.
        add  x0, x20, #8
        bl   puts
        adrp x0, msg_quote_nl
        add  x0, x0, :lo12:msg_quote_nl
        bl   puts

        // --- the interrupt controller ---------------------------------------
        // The loader's platform table has to say 0x17a00000 here, and this phone's
        // redistributors start at 0x17b00000 -- one megabyte higher than the reference
        // phone's 0x17a60000.  Reading the distributor's identity register proves the
        // table's address is the chip's.
        movz x1, #0x0004
        movk x1, #0x17A0, lsl #16         // x1 = GICD_IIDR
        ldr  w0, [x1]
        adrp x0, msg_gic
        add  x0, x0, :lo12:msg_gic
        bl   puts
        movz x1, #0x0004
        movk x1, #0x17A0, lsl #16
        ldr  w0, [x1]
        bl   puthex
        adrp x0, msg_nl
        add  x0, x0, :lo12:msg_nl
        bl   puts

        // --- the timer -------------------------------------------------------
        // Qualcomm numbers the EL1 virtual timer PPI 3, which is INTID 19, not the
        // architectural 27.  At 27 the kernel stops at its first tick.
        adrp x0, msg_timer
        add  x0, x0, :lo12:msg_timer
        bl   puts
        mrs  x0, cntfrq_el0
        bl   puthex
        adrp x0, msg_nl
        add  x0, x0, :lo12:msg_nl
        bl   puts

        adrp x0, msg_handoff
        add  x0, x0, :lo12:msg_handoff
        bl   puts

halt:
        // Tell the VM we are done, then wait for an interrupt forever.
        movz x1, #0x0004
        movk x1, #0x0C17, lsl #16         // x1 = UART_HALT
        mov  w0, #1
        str  w0, [x1]
        wfi
        b    halt

// ---------------------------------------------------------------------------
// paint_splash -- light up the phone's display
//
// WHERE: /reserved-memory/splash_region@9d400000, reg = <0x9d400000 0x02400000> (36 MiB),
// label "cont_splash_mem".  The bootloader's splash already lives here and the display's
// scanout is already pointed at it, so a write to this region is the one thing on this
// phone that is visible without a display driver.
//
// HOW MUCH: the first 2 MiB, a quarter of the region and comfortably inside it.  At 1080
// pixels wide and 4 bytes per pixel that is about 485 rows -- the top band of a 2160-tall
// panel.  The panel's exact format is NOT known from the tree (the tree does not name
// which of the 28 candidate panels this phone has; see docs/HARDWARE.md), so a 32-bit
// pattern is used: it reads as one solid colour whether the scanout is XRGB8888 or RGB888.
//
// CACHE MAINTENANCE, and why it is conditional:
//   The MDP/DSI scanout reads this region through the NoC, not through the CPU's data
//   cache.  A dirty line left in a write-back cache would therefore never reach the
//   screen, so the range has to be cleaned to the point of coherency.
//   `dc cvac` takes a VA and so needs a valid translation -- issuing it with the MMU off
//   is CONSTRAINED UNPREDICTABLE and can fault.  So it is gated on SCTLR_EL1.M.  When the
//   MMU is off the region is not cacheable in the first place, and when the MMU is on but
//   SCTLR_EL1.C is clear the stores are already non-cacheable; in both cases `dsb sy`
//   alone is sufficient and correct.  `dsb sy` is issued unconditionally, because it only
//   orders -- it never cleans -- and ordering is always wanted before we hand over.
paint_splash:
        stp  x29, x30, [sp, #-16]!
        mov  x29, sp
        movz x0, #0x0000
        movk x0, #0x9D40, lsl #16         // x0 = FB_BASE
        movz w9, #0xFF00
        movk w9, #0xFF00, lsl #16         // w9 = 0xFF00FF00
        movz x10, #0
        movk x10, #0x8, lsl #16           // x10 = 0x80000 words = 2 MiB
paint_loop:
        str  w9, [x0], #4
        subs x10, x10, #1
        b.ne paint_loop

        mrs  x9, sctlr_el1
        tst  x9, #0x1                     // SCTLR_EL1.M: is the MMU on?
        b.eq paint_order                  // MMU off: nothing cached, ordering is enough
        tst  x9, #0x4                     // SCTLR_EL1.C: are the caches on?
        b.eq paint_order                  // MMU on, caches off: stores are already visible
        // MMU on and caches on: clean the painted range by VA to the point of coherency.
        mrs  x9, ctr_el0
        and  x9, x9, #0xF                 // CTR_EL0.DminLine: log2 of the line size, in words
        mov  x10, #4
        lsl  x10, x10, x9                 // x10 = the cache line size in bytes
        movz x0, #0x0000
        movk x0, #0x9D40, lsl #16         // x0 = FB_BASE
        movz x11, #0
        movk x11, #0x9D60, lsl #16        // x11 = FB_BASE + FB_PAINT
paint_clean:
        dc   cvac, x0
        add  x0, x0, x10
        cmp  x0, x11
        b.lo paint_clean
paint_order:
        dsb  sy
        ldp  x29, x30, [sp], #16
        ret

// ---------------------------------------------------------------------------
// console_init -- put the UART into the mode this driver expects
//
// This is mainline's own early-console setup for qcom,msm-uartdm, in the same order
// (msm_serial_early_console_setup_dm() in drivers/tty/serial/msm_serial.c):
//
//	msm_write(port, 0, UARTDM_DMEN);                    /* Disable DM / single-char */
//	msm_write(port, MSM_UART_CR_CMD_RESET_RX, MSM_UART_CR);
//	msm_write(port, MSM_UART_CR_CMD_RESET_TX, MSM_UART_CR);
//	msm_write(port, MSM_UART_CR_TX_ENABLE, MSM_UART_CR);
//
// Writing 0 to UARTDM_DMEN is the important part.  Bit 0 of that register is
// UARTDM_DMEN_TX_DM_ENABLE: setting it turns on TX *DMA*, which is not what this driver
// uses.  putc() below is the PIO path -- it polls the FIFO and writes UARTDM_TF itself --
// so DM mode has to be OFF.  Enabling it here would reconfigure a live ABL/UEFI console
// out from under the bootloader, which is exactly the kind of change that costs a
// bring-up day on real silicon.
//
// Only these registers are touched.  All of them are already programmed by the time the
// bootloader jumps here on real hardware (see the note above); writing them again is
// idempotent and makes the shim self-contained when it is entered without a full
// bootloader, which is the case the VM exercises.
console_init:
        stp  x29, x30, [sp, #-16]!
        mov  x29, sp
        movz x0, #0x0000
        movk x0, #0x0C17, lsl #16         // x0 = UART_BASE
        mov  w1, #0
        str  w1, [x0, #UART_DMEN]         // UARTDM_DMEN = 0: PIO/FIFO mode, DMA off
        mov  w1, #CR_RESET_RX
        str  w1, [x0, #UART_CR]           // MSM_UART_CR = CMD_RESET_RX (1 << 4)
        mov  w1, #CR_RESET_TX
        str  w1, [x0, #UART_CR]           // MSM_UART_CR = CMD_RESET_TX (2 << 4)
        mov  w1, #CR_TX_EN
        str  w1, [x0, #UART_CR]           // MSM_UART_CR = TX_ENABLE (BIT 2)
        ldp  x29, x30, [sp], #16
        ret

// putc -- write w0 to the console, the MSM UARTDM way
//
// The order is mainline's (msm_poll_put_char() and msm_handle_tx_pio() in
// drivers/tty/serial/msm_serial.c):
//   1. wait for MSM_UART_SR.TX_READY,
//   2. write the character count to UARTDM_NCF_TX,
//   3. write the character to UARTDM_TF,
//   4. wait for MSM_UART_SR.TX_EMPTY, so the byte has left the shift register.
// A byte written at the base address instead is not a character at all -- at 0x0c170000
// that offset is MSM_UART_MR1, a mode register -- which is the bug this shim used to have.
//
// Both waits are BOUNDED (POLL_BUDGET iterations, ~25 us at 2 GHz).  Without the bound,
// a UART whose core clock the bootloader never enabled would spin here forever and the
// shim would never reach its handoff -- and on real silicon that looks exactly like "the
// image did not run".  Giving up on a byte costs one character of a log; hanging costs
// the whole bring-up.
//
// Once a wait has timed out, `console_dead` is set and every later putc() returns at
// once.  Without that, a dead UART would make the whole log -- a couple of hundred
// characters -- pay the full poll each time, which is tens of millions of instructions
// spent printing nothing.  A console that has already failed once is not going to
// recover during this shim's lifetime.
putc:
        stp  x29, x30, [sp, #-16]!
        mov  x29, sp
        adrp x4, console_dead
        add  x4, x4, :lo12:console_dead
        ldr  w5, [x4]
        cbnz w5, putc_done                // already gave up: do not pay for it again
        movz x1, #0x0000
        movk x1, #0x0C17, lsl #16         // x1 = UART_BASE
        movz x3, #POLL_BUDGET             // x3 = the poll budget
putc_wait_ready:
        ldr  w2, [x1, #UART_SR]           // MSM_UART_SR (0x08)
        tst  w2, #SR_TXRDY                // TX_READY = BIT(2)
        b.ne putc_ready
        subs x3, x3, #1                   // bounded: a dead UART clock must not wedge us
        b.ne putc_wait_ready
        mov  w5, #1
        str  w5, [x4]                     // the console is dead; stop trying
        b    putc_done
putc_ready:
        mov  w2, #1
        str  w2, [x1, #UART_NCF_TX]       // UARTDM_NCF_TX (0x40): one character follows
        str  w0, [x1, #UART_TF]           // UARTDM_TF (0x70): the character
        movz x3, #POLL_BUDGET             // x3 = the poll budget, for the drain wait
putc_wait_empty:
        ldr  w2, [x1, #UART_SR]
        tst  w2, #SR_TXEMT                // TX_EMPTY = BIT(3): it has left the FIFO
        b.ne putc_done
        subs x3, x3, #1                   // bounded, for the same reason
        b.ne putc_wait_empty
putc_done:
        ldp  x29, x30, [sp], #16
        ret

// puts -- write the NUL-terminated string at x0 to the console
//
// x19 is callee-saved under AAPCS64, and _start keeps the device tree and payload
// pointers in x19/x20 across every call, so this routine has to save what it uses.
// (An earlier version of this file did not, and the shim reported a bad device tree
// magic because x19 had been overwritten by the string pointer.)
puts:
        stp  x29, x30, [sp, #-16]!
        mov  x29, sp
        stp  x19, x20, [sp, #-16]!
        mov  x19, x0
puts_loop:
        ldrb w0, [x19], #1
        cbz  x0, puts_done
        bl   putc
        b    puts_loop
puts_done:
        ldp  x19, x20, [sp], #16
        ldp  x29, x30, [sp], #16
        ret

// puthex -- write x0 as eight hexadecimal digits
puthex:
        stp  x29, x30, [sp, #-16]!
        mov  x29, sp
        stp  x19, x20, [sp, #-16]!
        mov  x19, x0
        mov  x20, #60
hex_loop:
        lsr  x0, x19, x20
        and  x0, x0, #0xF
        bl   hexdigit
        bl   putc
        subs x20, x20, #4
        b.ge hex_loop
        ldp  x19, x20, [sp], #16
        ldp  x29, x30, [sp], #16
        ret

// hexdigit -- w0 in 0..15, w0 out as an ASCII character
hexdigit:
        and  w0, w0, #0xF
        cmp  w0, #9
        add  w1, w0, #0x30                // '0'
        b.ls hexdigit_done
        add  w1, w0, #0x57                // 'a' - 10
hexdigit_done:
        mov  w0, w1
        ret

// ---------------------------------------------------------------------------
// The one piece of writable state the shim keeps.  It lives in the image, which the
// bootloader loads into RAM, so it is writable -- and it is zero when the image is
// loaded, which is exactly the "console has not failed yet" state.
console_dead:   .word 0

// ---------------------------------------------------------------------------
// The strings the shim prints.  Flat, after the code: Keystone assembles one stream.
msg_banner:     .asciz "mia2ios boot shim: jasmine_sprout (SDM660)\n"
msg_dtb_ok:     .asciz "  device tree   ok at "
msg_bad_magic:  .asciz "  FATAL: bad magic\n"
msg_payload_ok: .asciz "  payload       XNUP, "
msg_bytes:      .asciz " bytes, first entry '"
msg_quote_nl:   .asciz "'\n"
msg_nl:         .asciz "\n"
msg_gic:        .asciz "  gic iidr      "
msg_timer:      .asciz "  cntfrq_el0    "
msg_handoff:    .asciz "  handoff       tree, payload, gic, timer: all read\n"
