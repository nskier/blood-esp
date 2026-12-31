/* ============================================================================
 * ESP32-C6 (RV32IMAC) Bare-Metal Startup, Vectored PLIC IRQ & Preemptive
 * CLINT MSIP Context Switcher (NO ESP-IDF, NO FreeRTOS)
 *
 * CpuContext layout pointed to by `tp` (32 x 4B = 128 bytes):
 *   0: ra     1: t0     2: t1     3: t2     4: t3     5: t4     6: t5     7: t6
 *   8: a0     9: a1    10: a2    11: a3    12: a4    13: a5    14: a6    15: a7
 *  16: s0    17: s1    18: s2    19: s3    20: s4    21: s5    22: s6    23: s7
 *  24: s8    25: s9    26: s10   27: s11   28: gp    29: tp    30: sp    31: pc
 * ============================================================================ */

    .equ PLIC_MXINT_THRESH_REG, 0x20001090
    .equ CLINT_M_MSIP_REG,      0x20001800

    .section .iram1.vectors, "ax", @progbits
    .balign 256
    .option push
    .option norvc
    .global _vector_table
_vector_table:
    /* All 32 vectored mtvec slots guaranteed 4-byte instructions via norvc */
    j _exception_handler      /*  0: Synchronous exception */
    j _irq_stub_1             /*  1: PLIC CPU intr 1 */
    j _irq_stub_2             /*  2: PLIC CPU intr 2 */
    j _swint_context_switch   /*  3: CLINT Machine Software Interrupt (Context Switch!) */
    j _irq_stub_4             /*  4: PLIC CPU intr 4 */
    j _irq_stub_5             /*  5: PLIC CPU intr 5 (WIFI_MAC) */
    j _irq_stub_6             /*  6: PLIC CPU intr 6 (SYSTIMER_TARGET0) */
    j _irq_stub_7             /*  7 */
    j _irq_stub_8             /*  8: PLIC CPU intr 8 (WIFI_PWR) */
    j _irq_stub_9             /*  9 */
    j _irq_stub_10            /* 10 */
    j _irq_stub_11            /* 11 */
    j _irq_stub_12            /* 12 */
    j _irq_stub_13            /* 13 */
    j _irq_stub_14            /* 14 */
    j _irq_stub_15            /* 15 */
    j _irq_stub_16            /* 16 */
    j _irq_stub_17            /* 17 */
    j _irq_stub_18            /* 18 */
    j _irq_stub_19            /* 19 */
    j _irq_stub_20            /* 20 */
    j _irq_stub_21            /* 21 */
    j _irq_stub_22            /* 22 */
    j _irq_stub_23            /* 23 */
    j _irq_stub_24            /* 24 */
    j _irq_stub_25            /* 25 */
    j _irq_stub_26            /* 26 */
    j _irq_stub_27            /* 27 */
    j _irq_stub_28            /* 28 */
    j _irq_stub_29            /* 29 */
    j _irq_stub_30            /* 30 */
    j _irq_stub_31            /* 31 */
    .option pop

/* ============================================================================
 * Cold Boot Entry
 * ============================================================================ */
    .section .iram1.entry, "ax", @progbits
    .global _start
    .type _start, @function
_start:
    /* Disable machine interrupts during boot */
    csrw mie, zero
    csrci mstatus, 8

    /* Initialize GP, SP, and TP=0 */
    .option push
    .option norelax
    la gp, __global_pointer$
    .option pop
    la sp, _stack_top
    mv tp, zero

    /* Clear any stale CLINT MSIP */
    li t0, CLINT_M_MSIP_REG
    sw zero, 0(t0)

    /* Install vectored trap handler (mtvec = _vector_table | 1) */
    la t0, _vector_table
    ori t0, t0, 1
    csrw mtvec, t0

    /* Zero .dram0.bss */
    la t0, _bss_start
    la t1, _bss_end
1:
    bgeu t0, t1, 2f
    sw zero, 0(t0)
    addi t0, t0, 4
    j 1b
2:
    /* Paint main stack [_wifi_heap_end .. _stack_top) with 0xA5A5A5A5 for runtime high-water tracking */
    la t0, _wifi_heap_end
    la t1, _stack_top
    li t2, 0xA5A5A5A5
4:
    bgeu t0, t1, 5f
    sw t2, 0(t0)
    addi t0, t0, 4
    j 4b
5:
    /* Run early hardware init (APM disable, WDT disable, ROM syscalls, 160MHz PLL, CSR cycle cnt) */
    call wifi_hw_early_init

    /* Initialize RTOS main-thread control block and install tp */
    call rtos_init_early

    /* Call application entry (Blood firmware) */
    call esp_app_main

    /* Flush UART and halt cleanly */
    call esp_uart_flush
3:
    wfi
    j 3b
    .size _start, . - _start

/* ============================================================================
 * Dedicated Switch / Exception Stack (2 KB in BSS)
 * ============================================================================ */
    .section .dram0.bss, "aw", @nobits
    .balign 16
_rtos_switch_stack:
    .space 2048
_rtos_switch_stack_top:

/* ============================================================================
 * CLINT MSIP (Entry 3) — Full 32-Register Preemptive Context Switcher
 * ============================================================================ */
    .section .iram1.text, "ax", @progbits
    .balign 4
    .global _swint_context_switch
    .type _swint_context_switch, @function
_swint_context_switch:
    /* Save t0 in mscratch while we check tp */
    csrw mscratch, t0

    /* If tp == 0 (no active task context), skip save */
    beqz tp, .Lsw_load_next

    /* Save full 32-word CpuContext to tp */
    sw ra,   0(tp)
    csrr t0, mscratch
    sw t0,   4(tp)
    sw t1,   8(tp)
    sw t2,  12(tp)
    sw t3,  16(tp)
    sw t4,  20(tp)
    sw t5,  24(tp)
    sw t6,  28(tp)
    sw a0,  32(tp)
    sw a1,  36(tp)
    sw a2,  40(tp)
    sw a3,  44(tp)
    sw a4,  48(tp)
    sw a5,  52(tp)
    sw a6,  56(tp)
    sw a7,  60(tp)
    sw s0,  64(tp)
    sw s1,  68(tp)
    sw s2,  72(tp)
    sw s3,  76(tp)
    sw s4,  80(tp)
    sw s5,  84(tp)
    sw s6,  88(tp)
    sw s7,  92(tp)
    sw s8,  96(tp)
    sw s9,  100(tp)
    sw s10, 104(tp)
    sw s11, 108(tp)
    sw gp,  112(tp)
    sw tp,  116(tp)
    sw sp,  120(tp)
    csrr t1, mepc
    sw t1,  124(tp)

.Lsw_load_next:
    /* Switch onto dedicated scheduler stack and restore GP */
    la sp, _rtos_switch_stack_top
    .option push
    .option norelax
    la gp, __global_pointer$
    .option pop

    /* Clear CLINT MSIP before picking next task */
    li t0, CLINT_M_MSIP_REG
    sw zero, 0(t0)

    /* Call C scheduler: returns pointer to next CpuContext in a0 */
    call rtos_pick_next_context
    mv tp, a0

    /* Ensure mstatus has MPP=Machine(3) and MPIE=1 so mret resumes with MIE=1 */
    li t0, 0x1880
    csrs mstatus, t0

    /* Restore mepc and all 31 GPRs from next task's CpuContext (tp) */
    lw t1, 124(tp)
    csrw mepc, t1

    lw ra,   0(tp)
    lw t0,   4(tp)
    lw t1,   8(tp)
    lw t2,  12(tp)
    lw t3,  16(tp)
    lw t4,  20(tp)
    lw t5,  24(tp)
    lw t6,  28(tp)
    lw a0,  32(tp)
    lw a1,  36(tp)
    lw a2,  40(tp)
    lw a3,  44(tp)
    lw a4,  48(tp)
    lw a5,  52(tp)
    lw a6,  56(tp)
    lw a7,  60(tp)
    lw s0,  64(tp)
    lw s1,  68(tp)
    lw s2,  72(tp)
    lw s3,  76(tp)
    lw s4,  80(tp)
    lw s5,  84(tp)
    lw s6,  88(tp)
    lw s7,  92(tp)
    lw s8,  96(tp)
    lw s9,  100(tp)
    lw s10, 104(tp)
    lw s11, 108(tp)
    lw gp,  112(tp)
    lw sp,  120(tp)
    /* tp already points to next task's CpuContext */
    mret
    .size _swint_context_switch, . - _swint_context_switch

/* ============================================================================
 * Peripheral Interrupt Common Trampoline (PLIC CPU interrupts 1,2,4..31)
 *   - Saves caller-saved registers + mepc + mstatus
 *   - Clears mie.MSIE (bit 3) so CLINT MSIP defers until returning to ThreadMode
 *   - Calls rtos_dispatch_cpu_irq(uint32_t cpu_int)
 *   - Re-enables mie.MSIE if back at depth 0, mret
 * ============================================================================ */
    .macro DEF_IRQ_STUB num
    .balign 4
_irq_stub_\num:
    addi sp, sp, -80
    sw a0, 0(sp)
    li a0, \num
    j _irq_common
    .endm

    DEF_IRQ_STUB 1
    DEF_IRQ_STUB 2
    DEF_IRQ_STUB 4
    DEF_IRQ_STUB 5
    DEF_IRQ_STUB 6
    DEF_IRQ_STUB 7
    DEF_IRQ_STUB 8
    DEF_IRQ_STUB 9
    DEF_IRQ_STUB 10
    DEF_IRQ_STUB 11
    DEF_IRQ_STUB 12
    DEF_IRQ_STUB 13
    DEF_IRQ_STUB 14
    DEF_IRQ_STUB 15
    DEF_IRQ_STUB 16
    DEF_IRQ_STUB 17
    DEF_IRQ_STUB 18
    DEF_IRQ_STUB 19
    DEF_IRQ_STUB 20
    DEF_IRQ_STUB 21
    DEF_IRQ_STUB 22
    DEF_IRQ_STUB 23
    DEF_IRQ_STUB 24
    DEF_IRQ_STUB 25
    DEF_IRQ_STUB 26
    DEF_IRQ_STUB 27
    DEF_IRQ_STUB 28
    DEF_IRQ_STUB 29
    DEF_IRQ_STUB 30
    DEF_IRQ_STUB 31

    .balign 4
_irq_common:
    /* a0 already saved at 0(sp) and currently holds cpu_int number */
    sw ra,   4(sp)
    sw t0,   8(sp)
    sw t1,  12(sp)
    sw t2,  16(sp)
    sw t3,  20(sp)
    sw t4,  24(sp)
    sw t5,  28(sp)
    sw t6,  32(sp)
    sw a1,  36(sp)
    sw a2,  40(sp)
    sw a3,  44(sp)
    sw a4,  48(sp)
    sw a5,  52(sp)
    sw a6,  56(sp)
    sw a7,  60(sp)
    csrr t0, mepc
    sw t0,  64(sp)
    csrr t1, mstatus
    sw t1,  68(sp)

    /* Clear mie.MSIE (bit 3) so deferred yield waits until ThreadMode! */
    csrci mie, 8

    /* Call C dispatcher (runs with mstatus.MIE=0; safe non-nested ISR) */
    call rtos_dispatch_cpu_irq

    /* Restore mepc and mstatus */
    lw t0,  64(sp)
    csrw mepc, t0
    lw t1,  68(sp)
    csrw mstatus, t1

    /* Re-enable mie.MSIE (bit 3) if returning to ThreadMode (not inside critical section) */
    la t2, g_rtos_crit_depth
    lw t3, 0(t2)
    bnez t3, 1f
    csrsi mie, 8
1:
    lw ra,   4(sp)
    lw t0,   8(sp)
    lw t1,  12(sp)
    lw t2,  16(sp)
    lw t3,  20(sp)
    lw t4,  24(sp)
    lw t5,  28(sp)
    lw t6,  32(sp)
    lw a1,  36(sp)
    lw a2,  40(sp)
    lw a3,  44(sp)
    lw a4,  48(sp)
    lw a5,  52(sp)
    lw a6,  56(sp)
    lw a7,  60(sp)
    lw a0,   0(sp)
    addi sp, sp, 80
    mret

/* ============================================================================
 * Synchronous Exception Handler (Entry 0 — 100% IRAM + ROM, zero Flash loads)
 * ============================================================================ */
    .balign 4
    .global _exception_handler
    .type _exception_handler, @function
_exception_handler:
    mv a3, ra
    mv a4, sp
    la sp, _rtos_switch_stack_top
    .option push
    .option norelax
    la gp, __global_pointer$
    .option pop
    csrr a0, mcause
    csrr a1, mepc
    csrr a2, mtval
    call wifi_rt_on_exception
4:
    wfi
    j 4b
    .size _exception_handler, . - _exception_handler
