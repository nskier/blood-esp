/* ============================================================================
 * Bare-Metal ESP32-C6 Preemptive RTOS, Heap Allocator & Wi-Fi OS Adapter
 * (NO ESP-IDF, NO FreeRTOS, NO lwIP)
 *
 * Implements:
 *   - Coalescing free-list heap allocator over HP SRAM (_wifi_heap_start.._wifi_heap_end)
 *   - Preemptive priority scheduler (up to 10 tasks, CLINT MSIP context switch)
 *   - 1 kHz SYSTIMER_TARGET0 tick & dedicated timer daemon task for ets_timer_*
 *   - Counting semaphores, normal & recursive mutexes, FIFO/LIFO queues, per-task wifi sem
 *   - Complete 119-field ESP32-C6 wifi_osi_funcs_t (version 9, magic 0xDEADBEAF)
 *   - ESP32-C6 Mask ROM syscall stub table (0x4087ffd4) & blob libc/PHY hooks
 * ============================================================================ */

#include "wifi_rt.h"
#include <stdalign.h>
#include <stdarg.h>

extern int  ets_printf(const char *fmt, ...);
extern void ets_delay_us(uint32_t us);
extern int  uart_tx_one_char(uint8_t c);
extern int  uart_tx_flush(uint8_t uart_no);
extern void intr_matrix_set(int cpu_no, uint32_t model_num, uint32_t intr_num);
extern void esprv_intc_int_set_priority(int rv_int_num, int priority);
extern void esprv_intc_int_set_threshold(int priority_threshold);
extern void esprv_intc_int_enable(uint32_t unmask);
extern void esprv_intc_int_disable(uint32_t mask);
extern void esprv_intc_int_set_type(int rv_int_num, int type);
extern void pm_beacon_offset_funcs_empty_init(void);

extern void *memcpy(void *dst, const void *src, size_t n);
extern void *memset(void *dst, int c, size_t n);
extern size_t strlen(const char *s);

extern uint8_t _wifi_heap_start[];
extern uint8_t _wifi_heap_end[];
extern uint8_t _stack_top[];
extern uint8_t __global_pointer$[];

/* ============================================================================
 * Hardware Registers (PLIC_MX, CLINT_M, SYSTIMER)
 * ============================================================================ */

#define PLIC_MXINT_ENABLE_REG       0x20001000u
#define PLIC_MXINT_TYPE_REG         0x20001004u
#define PLIC_MXINT_CLEAR_REG        0x20001008u
#define PLIC_MXINT0_PRI_REG         0x20001010u
#define PLIC_MXINT_THRESH_REG       0x20001090u
#define CLINT_M_MSIP_REG            0x20001800u

#define SYSTIMER_CONF_REG           0x6000A000u
#define SYSTIMER_UNIT0_OP_REG       0x6000A004u
#define SYSTIMER_TARGET0_HI_REG     0x6000A01Cu
#define SYSTIMER_TARGET0_LO_REG     0x6000A020u
#define SYSTIMER_TARGET0_CONF_REG   0x6000A034u
#define SYSTIMER_UNIT0_VALUE_HI_REG 0x6000A040u
#define SYSTIMER_UNIT0_VALUE_LO_REG 0x6000A044u
#define SYSTIMER_COMP0_LOAD_REG     0x6000A050u
#define SYSTIMER_INT_ENA_REG        0x6000A064u
#define SYSTIMER_INT_CLR_REG        0x6000A06Cu

#define ESP_INTR_WIFI_MAC           0u
#define ESP_INTR_WIFI_PWR           2u
#define ESP_INTR_SYSTIMER_TARGET0   57u

#define REG32(addr) (*(volatile uint32_t *)(uintptr_t)(addr))

#define CPU_INTR_WIFI_MAC           5u
#define CPU_INTR_SYSTIMER           6u
#define CPU_INTR_WIFI_PWR           8u

WIFI_RT_IRAM static void plic_enable_int(uint32_t cpu_int, uint32_t prio) {
    REG32(PLIC_MXINT_TYPE_REG) &= ~(1u << cpu_int); /* 0 = level */
    REG32(PLIC_MXINT0_PRI_REG + cpu_int * 4u) = prio;
    REG32(PLIC_MXINT_ENABLE_REG) |= (1u << cpu_int);
}

WIFI_RT_IRAM static void plic_disable_mask(uint32_t mask) {
    REG32(PLIC_MXINT_ENABLE_REG) &= ~mask;
}

WIFI_RT_IRAM static void plic_enable_mask(uint32_t mask) {
    REG32(PLIC_MXINT_ENABLE_REG) |= mask;
}

/* ============================================================================
 * Critical Sections & Interrupt Depth (Shared with start_wifi.S)
 * ============================================================================ */

volatile uint32_t g_rtos_crit_depth = 0;
static volatile uint32_t g_isr_depth = 0;
static volatile bool g_scheduler_running = false;

WIFI_RT_IRAM uint32_t rtos_crit_enter(void) {
    uint32_t mstatus;
    __asm__ volatile ("csrrci %0, mstatus, 8" : "=r"(mstatus) :: "memory");
    __asm__ volatile ("csrci mie, 8" ::: "memory");
    g_rtos_crit_depth++;
    return mstatus;
}

WIFI_RT_IRAM void rtos_crit_exit(uint32_t saved) {
    if (g_rtos_crit_depth > 0u) {
        g_rtos_crit_depth--;
    }
    if (g_rtos_crit_depth == 0u && g_isr_depth == 0u) {
        __asm__ volatile ("csrsi mie, 8" ::: "memory");
    }
    if (saved & 8u) {
        __asm__ volatile ("csrsi mstatus, 8" ::: "memory");
    }
}

WIFI_RT_IRAM bool rtos_in_isr(void) {
    return g_isr_depth > 0u;
}

WIFI_RT_IRAM void rtos_yield_from_isr(void) {
    if (!g_scheduler_running) return;
    REG32(CLINT_M_MSIP_REG) = 1u;
    __asm__ volatile ("fence iorw, iorw" ::: "memory");
}

WIFI_RT_IRAM void rtos_yield_now(void) {
    if (!g_scheduler_running) return;
    REG32(CLINT_M_MSIP_REG) = 1u;
    __asm__ volatile ("fence iorw, iorw; nop; nop; nop; nop" ::: "memory");
}

/* ============================================================================
 * Monotonic 16 MHz SYSTIMER Time
 * ============================================================================ */

WIFI_RT_IRAM uint64_t rtos_now_us(void) {
    uint32_t crit = rtos_crit_enter();
    REG32(SYSTIMER_UNIT0_OP_REG) = (1u << 30);
    while ((REG32(SYSTIMER_UNIT0_OP_REG) & (1u << 29)) == 0u) {}
    uint32_t hi = REG32(SYSTIMER_UNIT0_VALUE_HI_REG);
    uint32_t lo = REG32(SYSTIMER_UNIT0_VALUE_LO_REG);
    rtos_crit_exit(crit);
    uint64_t ticks = ((uint64_t)hi << 32) | (uint64_t)lo;
    return ticks >> 4; /* 16 MHz -> 1 MHz (us) */
}

WIFI_RT_IRAM uint32_t rtos_now_ms32(void) {
    return (uint32_t)(rtos_now_us() / 1000ull);
}

WIFI_RT_IRAM uint64_t wifi_rt_now_ms(void) {
    return rtos_now_us() / 1000ull;
}

/* ============================================================================
 * 16-Byte-Aligned Coalescing Free-List Heap Allocator (Thread & IRQ Safe)
 * Satisfies RV32 _Alignof(max_align_t) == 16 for every allocation, plus
 * arbitrary power-of-2 alignments via rtos_malloc_aligned().
 * ============================================================================ */

typedef struct HeapBlock {
    uint32_t size;          /* Normal: total block size | HEAP_USED_BIT; Aligned proxy: 0 */
    struct HeapBlock *next; /* Normal: next block in list; Aligned proxy: raw_ptr */
    uint32_t payload_cap;   /* Normal: 0; Aligned proxy: usable payload capacity */
    uint32_t magic;         /* HEAP_MAGIC_FREE / HEAP_MAGIC_NORMAL / HEAP_MAGIC_ALIGNED */
} HeapBlock;

#define HEAP_HDR_SIZE      16u
#define HEAP_USED_BIT      1u
#define HEAP_SIZE_MASK     (~15u)
#define HEAP_MAGIC_FREE    0x46524545u /* "FREE" */
#define HEAP_MAGIC_NORMAL  0x48454150u /* "HEAP" */
#define HEAP_MAGIC_ALIGNED 0x414C4947u /* "ALIG" */

_Static_assert(sizeof(HeapBlock) == HEAP_HDR_SIZE, "HeapBlock header must be 16 bytes");
_Static_assert(HEAP_HDR_SIZE >= _Alignof(max_align_t), "HEAP_HDR_SIZE must satisfy max_align_t");

static HeapBlock *g_heap_head = NULL;
static uint32_t g_heap_total = 0;
static uint32_t g_heap_used = 0;
static uint32_t g_heap_min_free = 0;

static void heap_init(void) {
    uintptr_t start = ((uintptr_t)_wifi_heap_start + 15u) & ~(uintptr_t)15u;
    uintptr_t end = (uintptr_t)_wifi_heap_end & ~(uintptr_t)15u;
    if (end <= start + HEAP_HDR_SIZE * 2u) {
        g_heap_head = NULL;
        g_heap_total = 0;
        g_heap_min_free = 0;
        return;
    }
    uint32_t total = (uint32_t)(end - start);
    g_heap_head = (HeapBlock *)start;
    g_heap_head->size = total & HEAP_SIZE_MASK;
    g_heap_head->next = NULL;
    g_heap_head->payload_cap = 0u;
    g_heap_head->magic = HEAP_MAGIC_FREE;
    g_heap_total = total;
    g_heap_used = 0;
    g_heap_min_free = total;
}

WIFI_RT_IRAM void *rtos_malloc(size_t size) {
    if (size > (size_t)UINT32_MAX - 15u - HEAP_HDR_SIZE) return NULL;
    if (size == 0u) size = 16u;
    uint32_t need = (uint32_t)((size + 15u) & ~15u) + HEAP_HDR_SIZE;
    if (need < HEAP_HDR_SIZE + 16u) need = HEAP_HDR_SIZE + 16u;

    uint32_t crit = rtos_crit_enter();
    HeapBlock *blk = g_heap_head;
    while (blk) {
        uint32_t bsz = blk->size & HEAP_SIZE_MASK;
        if ((blk->size & HEAP_USED_BIT) == 0u && bsz >= need) {
            if (bsz >= need + HEAP_HDR_SIZE + 16u) {
                HeapBlock *rem = (HeapBlock *)((uint8_t *)blk + need);
                rem->size = (bsz - need) & HEAP_SIZE_MASK;
                rem->next = blk->next;
                rem->payload_cap = 0u;
                rem->magic = HEAP_MAGIC_FREE;
                blk->next = rem;
                blk->size = need | HEAP_USED_BIT;
                blk->payload_cap = 0u;
                blk->magic = HEAP_MAGIC_NORMAL;
                g_heap_used += need;
            } else {
                blk->size = bsz | HEAP_USED_BIT;
                blk->payload_cap = 0u;
                blk->magic = HEAP_MAGIC_NORMAL;
                g_heap_used += bsz;
            }
            uint32_t free_now = (g_heap_total > g_heap_used) ? (g_heap_total - g_heap_used) : 0u;
            if (free_now < g_heap_min_free) {
                g_heap_min_free = free_now;
            }
            rtos_crit_exit(crit);
            return (void *)((uint8_t *)blk + HEAP_HDR_SIZE);
        }
        blk = blk->next;
    }
    rtos_crit_exit(crit);
    return NULL;
}

WIFI_RT_IRAM void *rtos_malloc_aligned(size_t size, size_t align) {
    if (align == 0u || (align & (align - 1u)) != 0u) {
        return NULL;
    }
    if (align <= (size_t)HEAP_HDR_SIZE) {
        return rtos_malloc(size);
    }
    if (size == 0u) size = 1u;
    if (align > (size_t)UINT32_MAX / 2u || size > (size_t)UINT32_MAX - align - HEAP_HDR_SIZE * 2u) {
        return NULL;
    }
    /* rtos_malloc returns a 16-byte-aligned pointer; adding `align` guarantees space for
     * both alignment padding and the 16-byte proxy header immediately before `aligned`. */
    void *raw = rtos_malloc(size + align);
    if (!raw) return NULL;

    uintptr_t raw_addr = (uintptr_t)raw;
    uintptr_t aligned = (raw_addr + HEAP_HDR_SIZE + (align - 1u)) & ~(uintptr_t)(align - 1u);
    HeapBlock *proxy = (HeapBlock *)(aligned - HEAP_HDR_SIZE);
    proxy->size = 0u;
    proxy->next = (HeapBlock *)raw;
    proxy->payload_cap = (uint32_t)size;
    proxy->magic = HEAP_MAGIC_ALIGNED;
    return (void *)aligned;
}

WIFI_RT_IRAM void rtos_free(void *ptr) {
    if (!ptr) return;
    uintptr_t addr = (uintptr_t)ptr;
    if (addr < (uintptr_t)_wifi_heap_start + HEAP_HDR_SIZE
        || addr >= (uintptr_t)_wifi_heap_end
        || (addr & 15u) != 0u) {
        return;
    }
    uint32_t crit = rtos_crit_enter();
    HeapBlock *blk = (HeapBlock *)(addr - HEAP_HDR_SIZE);
    if (blk->magic == HEAP_MAGIC_ALIGNED) {
        uintptr_t raw = (uintptr_t)blk->next;
        blk->magic = 0u;
        blk->next = NULL;
        if (raw < (uintptr_t)_wifi_heap_start + HEAP_HDR_SIZE
            || raw >= (uintptr_t)_wifi_heap_end
            || (raw & 15u) != 0u) {
            rtos_crit_exit(crit);
            return;
        }
        blk = (HeapBlock *)(raw - HEAP_HDR_SIZE);
    }
    if (blk->magic != HEAP_MAGIC_NORMAL || (blk->size & HEAP_USED_BIT) == 0u) {
        rtos_crit_exit(crit);
        return;
    }
    uint32_t bsz = blk->size & HEAP_SIZE_MASK;
    blk->size = bsz;
    blk->payload_cap = 0u;
    blk->magic = HEAP_MAGIC_FREE;
    if (g_heap_used >= bsz) g_heap_used -= bsz;

    /* Coalesce adjacent free blocks across the list */
    HeapBlock *cur = g_heap_head;
    while (cur && cur->next) {
        if ((cur->size & HEAP_USED_BIT) == 0u && (cur->next->size & HEAP_USED_BIT) == 0u) {
            uint32_t csz = cur->size & HEAP_SIZE_MASK;
            if ((uint8_t *)cur + csz == (uint8_t *)cur->next) {
                cur->size = (csz + (cur->next->size & HEAP_SIZE_MASK)) & HEAP_SIZE_MASK;
                cur->next = cur->next->next;
                continue;
            }
        }
        cur = cur->next;
    }
    rtos_crit_exit(crit);
}

WIFI_RT_IRAM void *rtos_calloc(size_t n, size_t size) {
    if (n != 0u && size > (size_t)UINT32_MAX / n) return NULL;
    size_t total = n * size;
    void *p = rtos_malloc(total);
    if (p) memset(p, 0, total);
    return p;
}

WIFI_RT_IRAM void *rtos_realloc(void *ptr, size_t size) {
    if (!ptr) return rtos_malloc(size);
    if (size == 0u) {
        rtos_free(ptr);
        return NULL;
    }
    uintptr_t addr = (uintptr_t)ptr;
    if (addr < (uintptr_t)_wifi_heap_start + HEAP_HDR_SIZE
        || addr >= (uintptr_t)_wifi_heap_end
        || (addr & 15u) != 0u) {
        return NULL;
    }
    HeapBlock *old = (HeapBlock *)(addr - HEAP_HDR_SIZE);
    if (old->magic == HEAP_MAGIC_ALIGNED) {
        uint32_t old_payload = old->payload_cap;
        void *np = rtos_malloc(size);
        if (!np) return NULL;
        memcpy(np, ptr, old_payload < size ? old_payload : size);
        rtos_free(ptr);
        return np;
    }
    if (old->magic != HEAP_MAGIC_NORMAL || (old->size & HEAP_USED_BIT) == 0u) {
        return NULL;
    }
    uint32_t old_payload = (old->size & HEAP_SIZE_MASK) - HEAP_HDR_SIZE;
    if (old_payload >= size) return ptr;
    void *np = rtos_malloc(size);
    if (!np) return NULL;
    memcpy(np, ptr, old_payload);
    rtos_free(ptr);
    return np;
}

WIFI_RT_IRAM uint32_t rtos_free_heap_bytes(void) {
    return (g_heap_total > g_heap_used) ? (g_heap_total - g_heap_used) : 0u;
}

WIFI_RT_IRAM uint32_t wifi_rt_free_heap(void) {
    return rtos_free_heap_bytes();
}

WIFI_RT_FLASH uint32_t wifi_rt_min_free_heap(void) {
    return g_heap_min_free;
}

WIFI_RT_FLASH uint32_t wifi_rt_main_stack_size(void) {
    uintptr_t lo = (uintptr_t)_wifi_heap_end;
    uintptr_t hi = (uintptr_t)_stack_top;
    return (hi > lo) ? (uint32_t)(hi - lo) : 0u;
}

WIFI_RT_FLASH uint32_t wifi_rt_main_stack_high_water(void) {
    const uint32_t *p = (const uint32_t *)(uintptr_t)_wifi_heap_end;
    const uint32_t *end = (const uint32_t *)(uintptr_t)_stack_top;
    while (p < end && *p == 0xA5A5A5A5u) {
        p++;
    }
    return (uint32_t)((uintptr_t)end - (uintptr_t)p);
}

/* Standard C malloc family backed by our real Wi-Fi heap */
WIFI_RT_IRAM void *malloc(size_t size) { return rtos_malloc(size); }
WIFI_RT_IRAM void  free(void *p) { rtos_free(p); }
WIFI_RT_IRAM void *calloc(size_t n, size_t s) { return rtos_calloc(n, s); }
WIFI_RT_IRAM void *realloc(void *p, size_t s) { return rtos_realloc(p, s); }

/* ============================================================================
 * Preemptive Priority Task Scheduler (RV32IMAC)
 * ============================================================================ */

#define MAX_TASKS 10u

typedef struct {
    uint32_t regs[32]; /* Matches start_wifi.S exact layout: 0=ra..30=sp, 31=pc */
} CpuContext;

typedef enum {
    TASK_FREE = 0,
    TASK_READY = 1,
    TASK_BLOCKED = 2,
    TASK_SLEEPING = 3,
} TaskState;

typedef struct TaskControlBlock {
    CpuContext ctx;      /* MUST be offset 0 so tp == (CpuContext *)&tcb */
    TaskState  state;
    uint32_t   prio;
    uint64_t   wake_us;
    void      *wait_obj;
    void      *stack_alloc;
    void      *thread_sem;
    char       name[16];
} TCB;

static TCB g_tasks[MAX_TASKS];
static uint32_t g_current_task = 0;
static uint8_t g_idle_stack[1024] __attribute__((aligned(16)));
static uint8_t g_timer_stack[6144] __attribute__((aligned(16)));

static void rtos_task_trampoline(void (*fn)(void *), void *arg) {
    /* Ensure interrupts enabled upon first entry into a new task */
    __asm__ volatile ("csrsi mie, 8; csrsi mstatus, 8" ::: "memory");
    fn(arg);
    /* Task returned: mark free and yield forever */
    uint32_t crit = rtos_crit_enter();
    g_tasks[g_current_task].state = TASK_FREE;
    rtos_crit_exit(crit);
    for (;;) {
        rtos_yield_now();
    }
}

static void rtos_idle_task(void *arg) {
    (void)arg;
    for (;;) {
        __asm__ volatile ("wfi" ::: "memory");
    }
}

WIFI_RT_IRAM CpuContext *rtos_pick_next_context(void) {
    uint64_t now = rtos_now_us();

    /* Wake any sleeping or timed-out blocked tasks */
    for (uint32_t i = 0; i < MAX_TASKS; ++i) {
        if ((g_tasks[i].state == TASK_SLEEPING || g_tasks[i].state == TASK_BLOCKED)
            && g_tasks[i].wake_us != 0ull && now >= g_tasks[i].wake_us) {
            g_tasks[i].state = TASK_READY;
            g_tasks[i].wait_obj = NULL;
            g_tasks[i].wake_us = 0ull;
        }
    }

    /* Pick highest priority READY task (round-robin among equal priorities) */
    int best = -1;
    uint32_t best_prio = 0;
    for (uint32_t step = 1; step <= MAX_TASKS; ++step) {
        uint32_t idx = (g_current_task + step) % MAX_TASKS;
        if (g_tasks[idx].state == TASK_READY) {
            if (best < 0 || g_tasks[idx].prio > best_prio) {
                best = (int)idx;
                best_prio = g_tasks[idx].prio;
            }
        }
    }
    if (best < 0) best = 1; /* Idle task */
    g_current_task = (uint32_t)best;
    return &g_tasks[g_current_task].ctx;
}

static int rtos_create_task_internal(
    void (*fn)(void *), const char *name, uint32_t stack_bytes,
    void *param, uint32_t prio, void **out_handle,
    uint8_t *static_stack
) {
    if (!static_stack && stack_bytes < 8192u) stack_bytes = 8192u;
    stack_bytes = (stack_bytes + 15u) & ~15u;

    uint32_t crit = rtos_crit_enter();
    int slot = -1;
    for (uint32_t i = 0; i < MAX_TASKS; ++i) {
        if (g_tasks[i].state == TASK_FREE) {
            slot = (int)i;
            break;
        }
    }
    if (slot < 0) {
        rtos_crit_exit(crit);
        return 0;
    }

    uint8_t *stk = static_stack;
    if (!stk) {
        /* Allocate outside crit so heap lock doesn't nest unnecessarily (heap is crit-safe) */
        rtos_crit_exit(crit);
        stk = (uint8_t *)rtos_malloc(stack_bytes);
        if (!stk) return 0;
        crit = rtos_crit_enter();
        if (g_tasks[slot].state != TASK_FREE) {
            rtos_crit_exit(crit);
            rtos_free(stk);
            return 0;
        }
    }

    TCB *t = &g_tasks[slot];
    memset(t, 0, sizeof(*t));
    t->state = TASK_READY;
    t->prio = prio;
    t->stack_alloc = static_stack ? NULL : stk;
    if (name) {
        for (int k = 0; k < 15 && name[k]; ++k) t->name[k] = name[k];
    }

    uintptr_t sp_top = ((uintptr_t)stk + stack_bytes) & ~(uintptr_t)15u;
    t->ctx.regs[8]  = (uint32_t)(uintptr_t)fn;                   /* a0 */
    t->ctx.regs[9]  = (uint32_t)(uintptr_t)param;                /* a1 */
    t->ctx.regs[28] = (uint32_t)(uintptr_t)__global_pointer$;    /* gp */
    t->ctx.regs[29] = (uint32_t)(uintptr_t)&t->ctx;              /* tp */
    t->ctx.regs[30] = (uint32_t)sp_top;                          /* sp */
    t->ctx.regs[31] = (uint32_t)(uintptr_t)rtos_task_trampoline; /* pc */

    if (out_handle) *out_handle = (void *)t;
    bool preempt = g_scheduler_running && (prio > g_tasks[g_current_task].prio);
    rtos_crit_exit(crit);

    if (preempt) rtos_yield_now();
    return 1;
}

WIFI_RT_IRAM static bool rtos_wake_one_waiter(void *obj) {
    int best = -1;
    uint32_t best_prio = 0;
    for (uint32_t i = 0; i < MAX_TASKS; ++i) {
        if (g_tasks[i].state == TASK_BLOCKED && g_tasks[i].wait_obj == obj) {
            if (best < 0 || g_tasks[i].prio > best_prio) {
                best = (int)i;
                best_prio = g_tasks[i].prio;
            }
        }
    }
    if (best >= 0) {
        g_tasks[best].state = TASK_READY;
        g_tasks[best].wait_obj = NULL;
        g_tasks[best].wake_us = 0ull;
        return g_tasks[best].prio > g_tasks[g_current_task].prio;
    }
    return false;
}

void rtos_delay_ms(uint32_t ms) {
    if (!g_scheduler_running) {
        ets_delay_us(ms * 1000u);
        return;
    }
    if (ms == 0u) {
        rtos_yield_now();
        return;
    }
    uint64_t target = rtos_now_us() + (uint64_t)ms * 1000ull;
    uint32_t crit = rtos_crit_enter();
    g_tasks[g_current_task].state = TASK_SLEEPING;
    g_tasks[g_current_task].wake_us = target;
    rtos_crit_exit(crit);
    rtos_yield_now();
}

void wifi_rt_yield(uint32_t delay_ms) {
    rtos_delay_ms(delay_ms);
}

/* ============================================================================
 * Semaphores, Mutexes, Recursive Mutexes & Queues
 * ============================================================================ */

typedef struct {
    uint32_t count;
    uint32_t max_count;
} RtosSem;

typedef struct {
    bool     recursive;
    uint32_t depth;
    TCB     *owner;
} RtosMutex;

typedef struct {
    uint32_t len;
    uint32_t item_size;
    uint32_t count;
    uint32_t head;
    uint32_t tail;
    uint8_t *buf;
} RtosQueue;

static void *osi_semphr_create(uint32_t max, uint32_t init) {
    RtosSem *s = (RtosSem *)rtos_calloc(1, sizeof(RtosSem));
    if (!s) return NULL;
    s->max_count = (max == 0u) ? 1u : max;
    s->count = init;
    return s;
}

static void osi_semphr_delete(void *semphr) {
    rtos_free(semphr);
}

WIFI_RT_IRAM static int32_t osi_semphr_take(void *semphr, uint32_t ticks) {
    RtosSem *s = (RtosSem *)semphr;
    if (!s) return 0;
    uint64_t deadline = (ticks == 0xFFFFFFFFu) ? 0ull : (rtos_now_us() + (uint64_t)ticks * 1000ull);
    for (;;) {
        uint32_t crit = rtos_crit_enter();
        if (s->count > 0u) {
            s->count--;
            rtos_crit_exit(crit);
            return 1;
        }
        if (ticks == 0u || rtos_in_isr() || !g_scheduler_running) {
            rtos_crit_exit(crit);
            return 0;
        }
        if (deadline != 0ull && rtos_now_us() >= deadline) {
            rtos_crit_exit(crit);
            return 0;
        }
        g_tasks[g_current_task].state = TASK_BLOCKED;
        g_tasks[g_current_task].wait_obj = s;
        g_tasks[g_current_task].wake_us = deadline;
        rtos_crit_exit(crit);
        rtos_yield_now();
    }
}

WIFI_RT_IRAM static int32_t osi_semphr_give(void *semphr) {
    RtosSem *s = (RtosSem *)semphr;
    if (!s) return 0;
    uint32_t crit = rtos_crit_enter();
    int32_t ok = 0;
    bool woke_higher = false;
    if (s->count < s->max_count) {
        s->count++;
        ok = 1;
        woke_higher = rtos_wake_one_waiter(s);
    }
    rtos_crit_exit(crit);
    if (woke_higher) {
        if (rtos_in_isr()) rtos_yield_from_isr();
        else rtos_yield_now();
    }
    return ok;
}

static void *osi_wifi_thread_semphr_get(void) {
    TCB *cur = &g_tasks[g_current_task];
    if (!cur->thread_sem) {
        cur->thread_sem = osi_semphr_create(1, 0);
    }
    return cur->thread_sem;
}

static void *osi_mutex_create(void) {
    RtosMutex *m = (RtosMutex *)rtos_calloc(1, sizeof(RtosMutex));
    if (m) m->recursive = true; /* ESP-IDF mutex_lock_wrapper uses xSemaphoreTakeRecursive */
    return m;
}

static void *osi_recursive_mutex_create(void) {
    RtosMutex *m = (RtosMutex *)rtos_calloc(1, sizeof(RtosMutex));
    if (m) m->recursive = true;
    return m;
}

static void osi_mutex_delete(void *mutex) {
    rtos_free(mutex);
}

static int32_t osi_mutex_lock(void *mutex) {
    RtosMutex *m = (RtosMutex *)mutex;
    if (!m) return 0;
    TCB *self = &g_tasks[g_current_task];
    for (;;) {
        uint32_t crit = rtos_crit_enter();
        if (m->owner == NULL) {
            m->owner = self;
            m->depth = 1u;
            rtos_crit_exit(crit);
            return 1;
        }
        if (m->recursive && m->owner == self) {
            m->depth++;
            rtos_crit_exit(crit);
            return 1;
        }
        if (rtos_in_isr() || !g_scheduler_running) {
            rtos_crit_exit(crit);
            return 0;
        }
        self->state = TASK_BLOCKED;
        self->wait_obj = m;
        self->wake_us = 0ull;
        rtos_crit_exit(crit);
        rtos_yield_now();
    }
}

static int32_t osi_mutex_unlock(void *mutex) {
    RtosMutex *m = (RtosMutex *)mutex;
    if (!m) return 0;
    uint32_t crit = rtos_crit_enter();
    bool woke_higher = false;
    if (m->depth > 0u) {
        m->depth--;
        if (m->depth == 0u) {
            m->owner = NULL;
            woke_higher = rtos_wake_one_waiter(m);
        }
    }
    rtos_crit_exit(crit);
    if (woke_higher && !rtos_in_isr()) rtos_yield_now();
    return 1;
}

static void *osi_queue_create(uint32_t len, uint32_t item_size) {
    RtosQueue *q = (RtosQueue *)rtos_calloc(1, sizeof(RtosQueue));
    if (!q) return NULL;
    if (len == 0u) len = 1u;
    if (item_size == 0u) item_size = 1u;
    q->buf = (uint8_t *)rtos_calloc(len, item_size);
    if (!q->buf) {
        rtos_free(q);
        return NULL;
    }
    q->len = len;
    q->item_size = item_size;
    return q;
}

static void osi_queue_delete(void *queue) {
    RtosQueue *q = (RtosQueue *)queue;
    if (!q) return;
    rtos_free(q->buf);
    rtos_free(q);
}

WIFI_RT_IRAM static int32_t queue_send_common(void *queue, void *item, uint32_t ticks, bool to_front, int *hptw) {
    RtosQueue *q = (RtosQueue *)queue;
    if (!q || !item) return 0;
    uint64_t deadline = (ticks == 0xFFFFFFFFu) ? 0ull : (rtos_now_us() + (uint64_t)ticks * 1000ull);
    for (;;) {
        uint32_t crit = rtos_crit_enter();
        if (q->count < q->len) {
            if (to_front) {
                q->head = (q->head == 0u) ? (q->len - 1u) : (q->head - 1u);
                memcpy(q->buf + q->head * q->item_size, item, q->item_size);
            } else {
                memcpy(q->buf + q->tail * q->item_size, item, q->item_size);
                q->tail = (q->tail + 1u) % q->len;
            }
            q->count++;
            bool woke_higher = rtos_wake_one_waiter(q);
            rtos_crit_exit(crit);
            if (hptw) {
                if (woke_higher) *hptw = 1;
            } else if (woke_higher) {
                if (rtos_in_isr()) rtos_yield_from_isr();
                else rtos_yield_now();
            }
            return 1;
        }
        if (ticks == 0u || hptw != NULL || rtos_in_isr() || !g_scheduler_running) {
            rtos_crit_exit(crit);
            return 0;
        }
        if (deadline != 0ull && rtos_now_us() >= deadline) {
            rtos_crit_exit(crit);
            return 0;
        }
        g_tasks[g_current_task].state = TASK_BLOCKED;
        g_tasks[g_current_task].wait_obj = (void *)((uintptr_t)q | 1u);
        g_tasks[g_current_task].wake_us = deadline;
        rtos_crit_exit(crit);
        rtos_yield_now();
    }
}

static int32_t osi_queue_send(void *q, void *item, uint32_t ticks) {
    return queue_send_common(q, item, ticks, false, NULL);
}
WIFI_RT_IRAM static int32_t osi_queue_send_from_isr(void *q, void *item, void *hptw) {
    return queue_send_common(q, item, 0u, false, (int *)hptw);
}
static int32_t osi_queue_send_to_back(void *q, void *item, uint32_t ticks) {
    return queue_send_common(q, item, ticks, false, NULL);
}
static int32_t osi_queue_send_to_front(void *q, void *item, uint32_t ticks) {
    return queue_send_common(q, item, ticks, true, NULL);
}

static int32_t osi_queue_recv(void *queue, void *item, uint32_t ticks) {
    RtosQueue *q = (RtosQueue *)queue;
    if (!q || !item) return 0;
    uint64_t deadline = (ticks == 0xFFFFFFFFu) ? 0ull : (rtos_now_us() + (uint64_t)ticks * 1000ull);
    for (;;) {
        uint32_t crit = rtos_crit_enter();
        if (q->count > 0u) {
            memcpy(item, q->buf + q->head * q->item_size, q->item_size);
            q->head = (q->head + 1u) % q->len;
            q->count--;
            bool woke_higher = rtos_wake_one_waiter((void *)((uintptr_t)q | 1u));
            rtos_crit_exit(crit);
            if (woke_higher && !rtos_in_isr()) rtos_yield_now();
            return 1;
        }
        if (ticks == 0u || rtos_in_isr() || !g_scheduler_running) {
            rtos_crit_exit(crit);
            return 0;
        }
        if (deadline != 0ull && rtos_now_us() >= deadline) {
            rtos_crit_exit(crit);
            return 0;
        }
        g_tasks[g_current_task].state = TASK_BLOCKED;
        g_tasks[g_current_task].wait_obj = q;
        g_tasks[g_current_task].wake_us = deadline;
        rtos_crit_exit(crit);
        rtos_yield_now();
    }
}

static uint32_t osi_queue_msg_waiting(void *queue) {
    RtosQueue *q = (RtosQueue *)queue;
    return q ? q->count : 0u;
}

/* CRITICAL ESP-IDF ABI: _wifi_create_queue returns a wifi_static_queue_t* whose
 * FIRST word is the QueueHandle_t! The Wi-Fi blob dereferences *(void **)handle! */
static void *osi_wifi_create_queue(int queue_len, int item_size) {
    void **box = (void **)rtos_calloc(1, sizeof(void *) * 2u);
    if (!box) return NULL;
    box[0] = osi_queue_create((uint32_t)queue_len, (uint32_t)item_size);
    if (!box[0]) {
        rtos_free(box);
        return NULL;
    }
    return (void *)box;
}

static void osi_wifi_delete_queue(void *queue) {
    if (!queue) return;
    void **box = (void **)queue;
    osi_queue_delete(box[0]);
    rtos_free(box);
}

/* ============================================================================
 * ets_timer Backing & Dedicated Timer Daemon Task (Thread-Context Callbacks!)
 * ============================================================================ */

typedef struct ets_timer {
    struct ets_timer *next;
    uint32_t expire;
    uint32_t period;
    void (*func)(void *priv);
    void *priv;
} ets_timer_t;

#define MAX_TIMERS 32u

typedef struct {
    ets_timer_t *owner;
    void (*fn)(void *);
    void *arg;
    uint64_t next_fire_us;
    uint64_t period_us;
    bool active;
    bool repeat;
} TimerSlot;

static TimerSlot g_timers[MAX_TIMERS];
static void *g_timer_sem = NULL;
static volatile uint32_t g_timer_fire_count = 0;

static TimerSlot *find_or_alloc_timer(ets_timer_t *et) {
    TimerSlot *free_slot = NULL;
    for (uint32_t i = 0; i < MAX_TIMERS; ++i) {
        if (g_timers[i].owner == et) return &g_timers[i];
        if (!free_slot && g_timers[i].owner == NULL) free_slot = &g_timers[i];
    }
    if (free_slot) {
        memset(free_slot, 0, sizeof(*free_slot));
        free_slot->owner = et;
    }
    return free_slot;
}

static void osi_timer_setfn(void *ptimer, void *pfunction, void *parg) {
    ets_timer_t *et = (ets_timer_t *)ptimer;
    if (!et) return;
    uint32_t crit = rtos_crit_enter();
    TimerSlot *ts = find_or_alloc_timer(et);
    if (ts) {
        ts->fn = (void (*)(void *))pfunction;
        ts->arg = parg;
        ts->active = false;
    }
    rtos_crit_exit(crit);
}

static volatile uint32_t g_wifi_irq_count = 0;

static void osi_timer_arm_us(void *ptimer, uint32_t us, bool repeat) {
    ets_timer_t *et = (ets_timer_t *)ptimer;
    if (!et) return;
    if (us == 0u) us = 100u;
    uint64_t now = rtos_now_us();
    uint32_t crit = rtos_crit_enter();
    TimerSlot *ts = find_or_alloc_timer(et);
    if (ts) {
        ts->period_us = (uint64_t)us;
        ts->next_fire_us = now + (uint64_t)us;
        ts->repeat = repeat;
        ts->active = true;
    }
    rtos_crit_exit(crit);
}

static void osi_timer_arm(void *ptimer, uint32_t tmout_ms, bool repeat) {
    osi_timer_arm_us(ptimer, tmout_ms * 1000u, repeat);
}

static void osi_timer_disarm(void *ptimer) {
    ets_timer_t *et = (ets_timer_t *)ptimer;
    if (!et) return;
    uint32_t crit = rtos_crit_enter();
    for (uint32_t i = 0; i < MAX_TIMERS; ++i) {
        if (g_timers[i].owner == et) {
            g_timers[i].active = false;
            break;
        }
    }
    rtos_crit_exit(crit);
}

static void osi_timer_done(void *ptimer) {
    ets_timer_t *et = (ets_timer_t *)ptimer;
    if (!et) return;
    uint32_t crit = rtos_crit_enter();
    for (uint32_t i = 0; i < MAX_TIMERS; ++i) {
        if (g_timers[i].owner == et) {
            g_timers[i].active = false;
            g_timers[i].owner = NULL;
            break;
        }
    }
    rtos_crit_exit(crit);
}

static void rtos_timer_daemon_task(void *arg) {
    (void)arg;
    for (;;) {
        osi_semphr_take(g_timer_sem, 10u);
        for (;;) {
            uint64_t now = rtos_now_us();
            void (*cb)(void *) = NULL;
            void *cb_arg = NULL;

            uint32_t crit = rtos_crit_enter();
            for (uint32_t i = 0; i < MAX_TIMERS; ++i) {
                if (g_timers[i].active && now >= g_timers[i].next_fire_us) {
                    cb = g_timers[i].fn;
                    cb_arg = g_timers[i].arg;
                    if (g_timers[i].repeat && g_timers[i].period_us > 0ull) {
                        g_timers[i].next_fire_us = now + g_timers[i].period_us;
                    } else {
                        g_timers[i].active = false;
                    }
                    break;
                }
            }
            rtos_crit_exit(crit);

            if (!cb) break;
            g_timer_fire_count++;
            cb(cb_arg);
        }
    }
}

/* ============================================================================
 * Interrupt Dispatch & 1 kHz SYSTIMER Tick
 * ============================================================================ */

typedef struct {
    void (*fn)(void *);
    void *arg;
} CpuIsrSlot;

static CpuIsrSlot g_cpu_isrs[32];
static void (*g_wifi_isr_fn)(void *) = NULL;
static void *g_wifi_isr_arg = NULL;

void rtos_register_cpu_isr(uint32_t cpu_int, void (*fn)(void *), void *arg) {
    if (cpu_int < 32u) {
        g_cpu_isrs[cpu_int].fn = fn;
        g_cpu_isrs[cpu_int].arg = arg;
    }
}

static volatile uint32_t g_last_ints_mask = 0;

WIFI_RT_IRAM static void wifi_shared_isr(void *unused) {
    (void)unused;
    g_wifi_irq_count++;
    if (g_wifi_isr_fn) {
        g_wifi_isr_fn(g_wifi_isr_arg);
    }
}

WIFI_RT_IRAM void rtos_on_systimer_tick(void) {
    /* Clear SYSTIMER TARGET0 interrupt */
    REG32(SYSTIMER_INT_CLR_REG) = (1u << 0);

    uint64_t now = rtos_now_us();
    bool need_yield = false;

    /* Check if any timer is due and poke timer daemon */
    for (uint32_t i = 0; i < MAX_TIMERS; ++i) {
        if (g_timers[i].active && now >= g_timers[i].next_fire_us) {
            if (g_timer_sem) osi_semphr_give(g_timer_sem);
            need_yield = true;
            break;
        }
    }

    /* Check if any sleeping/timed-out task is ready */
    for (uint32_t i = 0; i < MAX_TASKS; ++i) {
        if ((g_tasks[i].state == TASK_SLEEPING || g_tasks[i].state == TASK_BLOCKED)
            && g_tasks[i].wake_us != 0ull && now >= g_tasks[i].wake_us) {
            g_tasks[i].state = TASK_READY;
            g_tasks[i].wait_obj = NULL;
            g_tasks[i].wake_us = 0ull;
            if (g_tasks[i].prio >= g_tasks[g_current_task].prio) {
                need_yield = true;
            }
        }
    }

    if (need_yield) {
        rtos_yield_from_isr();
    }
}

WIFI_RT_IRAM static void systimer_isr_trampoline(void *arg) {
    (void)arg;
    rtos_on_systimer_tick();
}

WIFI_RT_IRAM void rtos_dispatch_cpu_irq(uint32_t cpu_int) {
    g_isr_depth++;
    if (cpu_int < 32u && g_cpu_isrs[cpu_int].fn) {
        g_cpu_isrs[cpu_int].fn(g_cpu_isrs[cpu_int].arg);
    }
    g_isr_depth--;
}

ESP_IRAM_FN(iram_put_hex32) static void iram_put_hex32(uint32_t val) {
    uart_tx_one_char('0');
    uart_tx_one_char('x');
    for (int shift = 28; shift >= 0; shift -= 4) {
        uint32_t nib = (val >> shift) & 0xFu;
        uint8_t ch = (uint8_t)(nib < 10u ? ('0' + nib) : ('a' + (nib - 10u)));
        uart_tx_one_char(ch);
    }
}

/* 100% IRAM + ROM CPU exception handler: zero Flash .rodata loads so faults
 * during cache-disabled or QSPI flash-write windows never double-fault. */
WIFI_RT_IRAM void wifi_rt_on_exception(uint32_t mcause, uint32_t mepc, uint32_t mtval, uint32_t ra, uint32_t sp) {
    uart_tx_one_char('\n');
    uart_tx_one_char('[');
    uart_tx_one_char('T');
    uart_tx_one_char('R');
    uart_tx_one_char('A');
    uart_tx_one_char('P');
    uart_tx_one_char(']');
    uart_tx_one_char(' ');
    uart_tx_one_char('c');
    uart_tx_one_char('=');
    iram_put_hex32(mcause);
    uart_tx_one_char(' ');
    uart_tx_one_char('p');
    uart_tx_one_char('c');
    uart_tx_one_char('=');
    iram_put_hex32(mepc);
    uart_tx_one_char(' ');
    uart_tx_one_char('v');
    uart_tx_one_char('=');
    iram_put_hex32(mtval);
    uart_tx_one_char(' ');
    uart_tx_one_char('r');
    uart_tx_one_char('a');
    uart_tx_one_char('=');
    iram_put_hex32(ra);
    uart_tx_one_char(' ');
    uart_tx_one_char('s');
    uart_tx_one_char('p');
    uart_tx_one_char('=');
    iram_put_hex32(sp);
    uart_tx_one_char('\n');
    (void)uart_tx_flush(0);
}

/* ============================================================================
 * RTOS Early Boot & Start
 * ============================================================================ */

void rtos_init_early(void) {
    heap_init();
    memset(g_tasks, 0, sizeof(g_tasks));

    /* Task 0 = main boot thread (prio 1) */
    g_tasks[0].state = TASK_READY;
    g_tasks[0].prio = 1u;
    memcpy(g_tasks[0].name, "main", 5);
    g_current_task = 0u;

    /* Point tp to main task's CpuContext so first context switch saves main cleanly */
    CpuContext *main_ctx = &g_tasks[0].ctx;
    __asm__ volatile ("mv tp, %0" :: "r"(main_ctx) : "memory");
}

void rtos_start_scheduler(void) {
    if (g_scheduler_running) return;

    /* Create idle task (slot 1, prio 0) */
    rtos_create_task_internal(rtos_idle_task, "idle", sizeof(g_idle_stack), NULL, 0u, NULL, g_idle_stack);

    /* Create timer daemon task (prio 10) */
    g_timer_sem = osi_semphr_create(16u, 0u);
    rtos_create_task_internal(rtos_timer_daemon_task, "timer", sizeof(g_timer_stack), NULL, 10u, NULL, g_timer_stack);

    /* Configure SYSTIMER TARGET0 for 1 kHz periodic interrupt (16,000 ticks @ 16 MHz) */
    REG32(SYSTIMER_CONF_REG) |= (1u << 30); /* UNIT0_WORK_EN */
    REG32(SYSTIMER_TARGET0_CONF_REG) = (1u << 30) | 16000u; /* PERIOD_MODE | 16000 ticks (1 ms) */
    REG32(SYSTIMER_COMP0_LOAD_REG) = 1u;
    REG32(SYSTIMER_CONF_REG) |= (1u << 24); /* TARGET0_WORK_EN */
    REG32(SYSTIMER_INT_CLR_REG) = (1u << 0);
    REG32(SYSTIMER_INT_ENA_REG) |= (1u << 0);

    /* Route SYSTIMER_TARGET0 -> CPU intr 6 (level, prio 1) directly via PLIC_MX */
    rtos_register_cpu_isr(CPU_INTR_SYSTIMER, systimer_isr_trampoline, NULL);
    intr_matrix_set(0, ESP_INTR_SYSTIMER_TARGET0, CPU_INTR_SYSTIMER);
    plic_enable_int(CPU_INTR_SYSTIMER, 1u);

    /* Enable PLIC threshold = 1 (accept prio >= 1), enable all mie bits including MSIE (bit 3) */
    REG32(PLIC_MXINT_THRESH_REG) = 1u;
    REG32(CLINT_M_MSIP_REG) = 0u;
    g_scheduler_running = true;

    uint32_t all_mie = 0xFFFFFFFFu;
    __asm__ volatile ("csrw mie, %0; csrsi mstatus, 8" :: "r"(all_mie) : "memory");
    ets_printf("[RTOS] started! mie=0x%08x plic_en=0x%08x\n", all_mie, (unsigned)REG32(PLIC_MXINT_ENABLE_REG));
}

/* ============================================================================
 * Wi-Fi OSI Function Implementations (119-field ESP32-C6 wifi_osi_funcs_t)
 * ============================================================================ */

static bool osi_env_is_chip(void) { return true; }

static void osi_set_intr(int32_t cpu_no, uint32_t intr_source, uint32_t intr_num, int32_t intr_prio) {
    (void)cpu_no;
    (void)intr_num;
    uint32_t prio = (intr_prio <= 0) ? 1u : (uint32_t)intr_prio;
    ets_printf("[WIFI] set_intr src=%u num=%u prio=%u\n", (unsigned)intr_source, (unsigned)intr_num, (unsigned)prio);
    if (intr_source == ESP_INTR_WIFI_MAC) {
        rtos_register_cpu_isr(CPU_INTR_WIFI_MAC, wifi_shared_isr, NULL);
        intr_matrix_set(0, ESP_INTR_WIFI_MAC, CPU_INTR_WIFI_MAC);
        plic_enable_int(CPU_INTR_WIFI_MAC, prio);
    } else if (intr_source == ESP_INTR_WIFI_PWR) {
        rtos_register_cpu_isr(CPU_INTR_WIFI_PWR, wifi_shared_isr, NULL);
        intr_matrix_set(0, ESP_INTR_WIFI_PWR, CPU_INTR_WIFI_PWR);
        plic_enable_int(CPU_INTR_WIFI_PWR, prio);
    }
}

static void osi_clear_intr(uint32_t intr_source, uint32_t intr_num) {
    (void)intr_source; (void)intr_num;
}

static void osi_set_isr(int32_t n, void *f, void *arg) {
    ets_printf("[WIFI] set_isr n=%d fn=0x%08x\n", (int)n, (unsigned)(uintptr_t)f);
    g_wifi_isr_fn = (void (*)(void *))f;
    g_wifi_isr_arg = arg;
    rtos_register_cpu_isr(CPU_INTR_WIFI_MAC, wifi_shared_isr, NULL);
    intr_matrix_set(0, ESP_INTR_WIFI_MAC, CPU_INTR_WIFI_MAC);
    plic_enable_int(CPU_INTR_WIFI_MAC, 1u);

    rtos_register_cpu_isr(CPU_INTR_WIFI_PWR, wifi_shared_isr, NULL);
    intr_matrix_set(0, ESP_INTR_WIFI_PWR, CPU_INTR_WIFI_PWR);
    plic_enable_int(CPU_INTR_WIFI_PWR, 1u);
}

WIFI_RT_IRAM static void osi_ints_on(uint32_t mask) {
    g_last_ints_mask = mask;
    if (mask & 0x3u) {
        mask = (mask & ~0x3u) | (1u << CPU_INTR_WIFI_MAC) | (1u << CPU_INTR_WIFI_PWR);
    }
    plic_enable_mask(mask);
}

WIFI_RT_IRAM static void osi_ints_off(uint32_t mask) {
    if (mask & 0x3u) {
        mask = (mask & ~0x3u) | (1u << CPU_INTR_WIFI_MAC) | (1u << CPU_INTR_WIFI_PWR);
    }
    plic_disable_mask(mask);
}

WIFI_RT_IRAM static bool osi_is_from_isr(void) {
    return rtos_in_isr();
}

static uint32_t g_dummy_spinlock = 1;
static void *osi_spin_lock_create(void) { return &g_dummy_spinlock; }
static void osi_spin_lock_delete(void *lock) { (void)lock; }

WIFI_RT_IRAM static uint32_t osi_wifi_int_disable(void *mux) {
    (void)mux;
    return rtos_crit_enter();
}

WIFI_RT_IRAM static void osi_wifi_int_restore(void *mux, uint32_t tmp) {
    (void)mux;
    rtos_crit_exit(tmp);
}

static void *osi_event_group_create(void) { return rtos_calloc(1, 4); }
static void osi_event_group_delete(void *e) { rtos_free(e); }
static uint32_t osi_event_group_set_bits(void *e, uint32_t b) { (void)e; return b; }
static uint32_t osi_event_group_clear_bits(void *e, uint32_t b) { (void)e; return b; }
static uint32_t osi_event_group_wait_bits(void *e, uint32_t b, int c, int w, uint32_t t) {
    (void)e; (void)b; (void)c; (void)w; (void)t; return 0u;
}

static int32_t osi_task_create_pinned(void *fn, const char *name, uint32_t stack, void *param,
                                      uint32_t prio, void *handle, uint32_t core_id) {
    (void)core_id;
    ets_printf("[RTOS] task_create name=%s prio=%u stack=%u\n", name ? name : "?", (unsigned)prio, (unsigned)stack);
    return rtos_create_task_internal((void (*)(void *))fn, name, stack, param, prio, (void **)handle, NULL);
}

static int32_t osi_task_create(void *fn, const char *name, uint32_t stack, void *param,
                               uint32_t prio, void *handle) {
    return rtos_create_task_internal((void (*)(void *))fn, name, stack, param, prio, (void **)handle, NULL);
}

static void osi_task_delete(void *handle) {
    uint32_t crit = rtos_crit_enter();
    TCB *t = handle ? (TCB *)handle : &g_tasks[g_current_task];
    t->state = TASK_FREE;
    bool is_self = (t == &g_tasks[g_current_task]);
    rtos_crit_exit(crit);
    if (is_self) {
        for (;;) rtos_yield_now();
    }
}

static void osi_task_delay(uint32_t ticks) { rtos_delay_ms(ticks); }
static int32_t osi_task_ms_to_tick(uint32_t ms) { return (int32_t)ms; }
static void *osi_task_get_current(void) { return (void *)&g_tasks[g_current_task]; }
static int32_t osi_task_get_max_priority(void) { return 32; }

static int32_t osi_event_post(const char *base, int32_t id, void *data, size_t size, uint32_t ticks) {
    (void)base; (void)ticks;
    wifi_rt_on_event(id, data, size);
    return 0;
}

static uint32_t osi_rand(void) { return wifi_hw_random32(); }
static unsigned long osi_random(void) { return (unsigned long)wifi_hw_random32(); }

static int osi_get_random(uint8_t *buf, size_t len) {
    size_t i = 0;
    while (i < len) {
        uint32_t r = wifi_hw_random32();
        for (int b = 0; b < 4 && i < len; ++b) {
            buf[i++] = (uint8_t)(r & 0xFFu);
            r >>= 8;
        }
    }
    return 0;
}

struct timeval_rv32 {
    uint64_t tv_sec;
    uint32_t tv_usec;
};

static int osi_get_time(void *t) {
    if (!t) return -1;
    uint64_t us = rtos_now_us();
    struct timeval_rv32 *tv = (struct timeval_rv32 *)t;
    tv->tv_sec = us / 1000000ull;
    tv->tv_usec = (uint32_t)(us % 1000000ull);
    return 0;
}

static int64_t osi_esp_timer_get_time(void) { return (int64_t)rtos_now_us(); }
static uint32_t osi_log_timestamp(void) { return rtos_now_ms32(); }
static uint32_t osi_slowclk_cal_get(void) { return 30117u; /* ~136 kHz RC_SLOW in Q12 us */ }

static void osi_noop(void) {}
static void osi_wifi_reset_mac(void) {
    uint32_t crit = rtos_crit_enter();
    REG32(0x600A9810u) |= (1u << 10);  /* MODEM_SYSCON_RST_WIFIMAC */
    REG32(0x600A9810u) &= ~(1u << 10);
    rtos_crit_exit(crit);
}
static int  osi_ret0_str(const char *s) { (void)s; return 0; }
static int  osi_nvs_i8_s(uint32_t h, const char *k, int8_t v) { (void)h; (void)k; (void)v; return -1; }
static int  osi_nvs_i8_g(uint32_t h, const char *k, int8_t *v) { (void)h; (void)k; (void)v; return -1; }
static int  osi_nvs_u8_s(uint32_t h, const char *k, uint8_t v) { (void)h; (void)k; (void)v; return -1; }
static int  osi_nvs_u8_g(uint32_t h, const char *k, uint8_t *v) { (void)h; (void)k; (void)v; return -1; }
static int  osi_nvs_u16_s(uint32_t h, const char *k, uint16_t v) { (void)h; (void)k; (void)v; return -1; }
static int  osi_nvs_u16_g(uint32_t h, const char *k, uint16_t *v) { (void)h; (void)k; (void)v; return -1; }
static int  osi_nvs_open(const char *n, unsigned int m, uint32_t *h) { (void)n; (void)m; (void)h; return -1; }
static void osi_nvs_close(uint32_t h) { (void)h; }
static int  osi_nvs_commit(uint32_t h) { (void)h; return -1; }
static int  osi_nvs_set_blob(uint32_t h, const char *k, const void *v, size_t l) { (void)h; (void)k; (void)v; (void)l; return -1; }
static int  osi_nvs_get_blob(uint32_t h, const char *k, void *v, size_t *l) { (void)h; (void)k; (void)v; (void)l; return -1; }
static int  osi_nvs_erase(uint32_t h, const char *k) { (void)h; (void)k; return -1; }

static void *osi_zalloc(size_t size) { return rtos_calloc(1, size); }

static int      osi_coex_ret0(void) { return 0; }
static uint32_t osi_coex_u32_0(void) { return 0u; }
static uint8_t  osi_coex_u8_0(void) { return 0u; }
static void    *osi_coex_null(void) { return NULL; }
static void    *osi_coex_null_i(int x) { (void)x; return NULL; }
static int      osi_coex_req(uint32_t a, uint32_t b, uint32_t c) { (void)a; (void)b; (void)c; return 0; }
static int      osi_coex_u32_i(uint32_t a) { (void)a; return 0; }
static int      osi_coex_ch(uint8_t a, uint8_t b) { (void)a; (void)b; return 0; }
static int      osi_coex_dur(uint32_t a, uint32_t *b) { (void)a; (void)b; return 0; }
static int      osi_coex_pti(uint32_t a, uint8_t *b) { (void)a; (void)b; return 0; }
static void     osi_coex_st(uint32_t a, uint32_t b) { (void)a; (void)b; }
static int      osi_coex_cb1(int a, int (*cb)(int)) { (void)a; (void)cb; return 0; }
static int      osi_coex_cb0(int (*cb)(void)) { (void)cb; return 0; }
static int      osi_coex_flex_set(uint8_t v) { (void)v; return 0; }
static void     osi_regdma_stub(void *a, uint32_t b, uint32_t c) { (void)a; (void)b; (void)c; }
static void    *osi_sleep_ret_find(int id) { (void)id; return NULL; }
static bool     osi_disable_ac_ax(void) { return false; }
static int32_t  osi_sleep_ret_unavail(void) { return 1; /* CRITICAL: non-zero disables sleep retention! */ }

extern void __esp_radio_log_write(unsigned int level, const char *tag, const char *fmt, ...);
extern void __esp_radio_log_writev(unsigned int level, const char *tag, const char *fmt, va_list args);
uint32_t wifi_rt_dbg_irqs(void) { return g_wifi_irq_count; }
uint32_t wifi_rt_dbg_timers(void) { return g_timer_fire_count; }
uint32_t wifi_rt_dbg_intmask(void) { return g_last_ints_mask; }

typedef struct wifi_osi_funcs_t {
    int32_t _version;
    bool (*_env_is_chip)(void);
    void (*_set_intr)(int32_t, uint32_t, uint32_t, int32_t);
    void (*_clear_intr)(uint32_t, uint32_t);
    void (*_set_isr)(int32_t, void *, void *);
    void (*_ints_on)(uint32_t);
    void (*_ints_off)(uint32_t);
    bool (*_is_from_isr)(void);
    void *(*_spin_lock_create)(void);
    void (*_spin_lock_delete)(void *);
    uint32_t (*_wifi_int_disable)(void *);
    void (*_wifi_int_restore)(void *, uint32_t);
    void (*_task_yield_from_isr)(void);
    void *(*_semphr_create)(uint32_t, uint32_t);
    void (*_semphr_delete)(void *);
    int32_t (*_semphr_take)(void *, uint32_t);
    int32_t (*_semphr_give)(void *);
    void *(*_wifi_thread_semphr_get)(void);
    void *(*_mutex_create)(void);
    void *(*_recursive_mutex_create)(void);
    void (*_mutex_delete)(void *);
    int32_t (*_mutex_lock)(void *);
    int32_t (*_mutex_unlock)(void *);
    void *(*_queue_create)(uint32_t, uint32_t);
    void (*_queue_delete)(void *);
    int32_t (*_queue_send)(void *, void *, uint32_t);
    int32_t (*_queue_send_from_isr)(void *, void *, void *);
    int32_t (*_queue_send_to_back)(void *, void *, uint32_t);
    int32_t (*_queue_send_to_front)(void *, void *, uint32_t);
    int32_t (*_queue_recv)(void *, void *, uint32_t);
    uint32_t (*_queue_msg_waiting)(void *);
    void *(*_event_group_create)(void);
    void (*_event_group_delete)(void *);
    uint32_t (*_event_group_set_bits)(void *, uint32_t);
    uint32_t (*_event_group_clear_bits)(void *, uint32_t);
    uint32_t (*_event_group_wait_bits)(void *, uint32_t, int, int, uint32_t);
    int32_t (*_task_create_pinned_to_core)(void *, const char *, uint32_t, void *, uint32_t, void *, uint32_t);
    int32_t (*_task_create)(void *, const char *, uint32_t, void *, uint32_t, void *);
    void (*_task_delete)(void *);
    void (*_task_delay)(uint32_t);
    int32_t (*_task_ms_to_tick)(uint32_t);
    void *(*_task_get_current_task)(void);
    int32_t (*_task_get_max_priority)(void);
    void *(*_malloc)(size_t);
    void (*_free)(void *);
    int32_t (*_event_post)(const char *, int32_t, void *, size_t, uint32_t);
    uint32_t (*_get_free_heap_size)(void);
    uint32_t (*_rand)(void);
    void (*_dport_access_stall_other_cpu_start_wrap)(void);
    void (*_dport_access_stall_other_cpu_end_wrap)(void);
    void (*_wifi_pm_sleep_lock_acquire)(void);
    void (*_wifi_pm_sleep_lock_release)(void);
    void (*_phy_disable)(void);
    void (*_phy_enable)(void);
    int (*_phy_update_country_info)(const char *);
    int (*_read_mac)(uint8_t *, unsigned int);
    void (*_timer_arm)(void *, uint32_t, bool);
    void (*_timer_disarm)(void *);
    void (*_timer_done)(void *);
    void (*_timer_setfn)(void *, void *, void *);
    void (*_timer_arm_us)(void *, uint32_t, bool);
    void (*_wifi_reset_mac)(void);
    void (*_wifi_clock_enable)(void);
    void (*_wifi_clock_disable)(void);
    void (*_wifi_rtc_enable_iso)(void);
    void (*_wifi_rtc_disable_iso)(void);
    int64_t (*_esp_timer_get_time)(void);
    int (*_nvs_set_i8)(uint32_t, const char *, int8_t);
    int (*_nvs_get_i8)(uint32_t, const char *, int8_t *);
    int (*_nvs_set_u8)(uint32_t, const char *, uint8_t);
    int (*_nvs_get_u8)(uint32_t, const char *, uint8_t *);
    int (*_nvs_set_u16)(uint32_t, const char *, uint16_t);
    int (*_nvs_get_u16)(uint32_t, const char *, uint16_t *);
    int (*_nvs_open)(const char *, unsigned int, uint32_t *);
    void (*_nvs_close)(uint32_t);
    int (*_nvs_commit)(uint32_t);
    int (*_nvs_set_blob)(uint32_t, const char *, const void *, size_t);
    int (*_nvs_get_blob)(uint32_t, const char *, void *, size_t *);
    int (*_nvs_erase_key)(uint32_t, const char *);
    int (*_get_random)(uint8_t *, size_t);
    int (*_get_time)(void *);
    unsigned long (*_random)(void);
    uint32_t (*_slowclk_cal_get)(void);
    void (*_log_write)(unsigned int, const char *, const char *, ...);
    void (*_log_writev)(unsigned int, const char *, const char *, va_list);
    uint32_t (*_log_timestamp)(void);
    void *(*_malloc_internal)(size_t);
    void *(*_realloc_internal)(void *, size_t);
    void *(*_calloc_internal)(size_t, size_t);
    void *(*_zalloc_internal)(size_t);
    void *(*_wifi_malloc)(size_t);
    void *(*_wifi_realloc)(void *, size_t);
    void *(*_wifi_calloc)(size_t, size_t);
    void *(*_wifi_zalloc)(size_t);
    void *(*_wifi_create_queue)(int, int);
    void (*_wifi_delete_queue)(void *);
    int (*_coex_init)(void);
    void (*_coex_deinit)(void);
    int (*_coex_enable)(void);
    void (*_coex_disable)(void);
    uint32_t (*_coex_status_get)(void);
    void (*_coex_condition_set)(uint32_t, bool);
    int (*_coex_wifi_request)(uint32_t, uint32_t, uint32_t);
    int (*_coex_wifi_release)(uint32_t);
    int (*_coex_wifi_channel_set)(uint8_t, uint8_t);
    int (*_coex_event_duration_get)(uint32_t, uint32_t *);
    int (*_coex_pti_get)(uint32_t, uint8_t *);
    void (*_coex_schm_status_bit_clear)(uint32_t, uint32_t);
    void (*_coex_schm_status_bit_set)(uint32_t, uint32_t);
    int (*_coex_schm_interval_set)(uint32_t);
    uint32_t (*_coex_schm_interval_get)(void);
    uint8_t (*_coex_schm_curr_period_get)(void);
    void *(*_coex_schm_curr_phase_get)(void);
    int (*_coex_schm_process_restart)(void);
    int (*_coex_schm_register_cb)(int, int (*)(int));
    int (*_coex_register_start_cb)(int (*)(void));
    void (*_regdma_link_set_write_wait_content)(void *, uint32_t, uint32_t);
    void *(*_sleep_retention_find_link_by_id)(int);
    int (*_coex_schm_flexible_period_set)(uint8_t);
    uint8_t (*_coex_schm_flexible_period_get)(void);
    void *(*_coex_schm_get_phase_by_idx)(int);
    bool (*_wifi_disable_ac_ax)(void);
    int32_t (*_wifi_bb_sleep_retention_attach)(void);
    int32_t (*_wifi_bb_sleep_retention_detach)(void);
    int32_t (*_wifi_mac_sleep_retention_attach)(void);
    int32_t (*_wifi_mac_sleep_retention_detach)(void);
    int32_t _magic;
} wifi_osi_funcs_t;

_Static_assert(sizeof(wifi_osi_funcs_t) == 127u * 4u, "wifi_osi_funcs_t must have 127 32-bit fields on ESP32-C6");

wifi_osi_funcs_t g_wifi_osi_funcs = {
    ._version                                   = 0x00000009,
    ._env_is_chip                               = osi_env_is_chip,
    ._set_intr                                  = osi_set_intr,
    ._clear_intr                                = osi_clear_intr,
    ._set_isr                                   = osi_set_isr,
    ._ints_on                                   = osi_ints_on,
    ._ints_off                                  = osi_ints_off,
    ._is_from_isr                               = osi_is_from_isr,
    ._spin_lock_create                          = osi_spin_lock_create,
    ._spin_lock_delete                          = osi_spin_lock_delete,
    ._wifi_int_disable                          = osi_wifi_int_disable,
    ._wifi_int_restore                          = osi_wifi_int_restore,
    ._task_yield_from_isr                       = rtos_yield_from_isr,
    ._semphr_create                             = osi_semphr_create,
    ._semphr_delete                             = osi_semphr_delete,
    ._semphr_take                               = osi_semphr_take,
    ._semphr_give                               = osi_semphr_give,
    ._wifi_thread_semphr_get                    = osi_wifi_thread_semphr_get,
    ._mutex_create                              = osi_mutex_create,
    ._recursive_mutex_create                    = osi_recursive_mutex_create,
    ._mutex_delete                              = osi_mutex_delete,
    ._mutex_lock                                = osi_mutex_lock,
    ._mutex_unlock                              = osi_mutex_unlock,
    ._queue_create                              = osi_queue_create,
    ._queue_delete                              = osi_queue_delete,
    ._queue_send                                = osi_queue_send,
    ._queue_send_from_isr                       = osi_queue_send_from_isr,
    ._queue_send_to_back                        = osi_queue_send_to_back,
    ._queue_send_to_front                       = osi_queue_send_to_front,
    ._queue_recv                                = osi_queue_recv,
    ._queue_msg_waiting                         = osi_queue_msg_waiting,
    ._event_group_create                        = osi_event_group_create,
    ._event_group_delete                        = osi_event_group_delete,
    ._event_group_set_bits                      = osi_event_group_set_bits,
    ._event_group_clear_bits                    = osi_event_group_clear_bits,
    ._event_group_wait_bits                     = osi_event_group_wait_bits,
    ._task_create_pinned_to_core                = osi_task_create_pinned,
    ._task_create                               = osi_task_create,
    ._task_delete                               = osi_task_delete,
    ._task_delay                                = osi_task_delay,
    ._task_ms_to_tick                           = osi_task_ms_to_tick,
    ._task_get_current_task                     = osi_task_get_current,
    ._task_get_max_priority                     = osi_task_get_max_priority,
    ._malloc                                    = rtos_malloc,
    ._free                                      = rtos_free,
    ._event_post                                = osi_event_post,
    ._get_free_heap_size                        = rtos_free_heap_bytes,
    ._rand                                      = osi_rand,
    ._dport_access_stall_other_cpu_start_wrap   = osi_noop,
    ._dport_access_stall_other_cpu_end_wrap     = osi_noop,
    ._wifi_pm_sleep_lock_acquire                = osi_noop,
    ._wifi_pm_sleep_lock_release                = osi_noop,
    ._phy_disable                               = wifi_hw_phy_disable,
    ._phy_enable                                = wifi_hw_phy_enable,
    ._phy_update_country_info                   = osi_ret0_str,
    ._read_mac                                  = wifi_hw_read_mac,
    ._timer_arm                                 = osi_timer_arm,
    ._timer_disarm                              = osi_timer_disarm,
    ._timer_done                                = osi_timer_done,
    ._timer_setfn                               = osi_timer_setfn,
    ._timer_arm_us                              = osi_timer_arm_us,
    ._wifi_reset_mac                            = osi_wifi_reset_mac,
    ._wifi_clock_enable                         = wifi_hw_clock_enable,
    ._wifi_clock_disable                        = wifi_hw_clock_disable,
    ._wifi_rtc_enable_iso                       = osi_noop,
    ._wifi_rtc_disable_iso                      = osi_noop,
    ._esp_timer_get_time                        = osi_esp_timer_get_time,
    ._nvs_set_i8                                = osi_nvs_i8_s,
    ._nvs_get_i8                                = osi_nvs_i8_g,
    ._nvs_set_u8                                = osi_nvs_u8_s,
    ._nvs_get_u8                                = osi_nvs_u8_g,
    ._nvs_set_u16                               = osi_nvs_u16_s,
    ._nvs_get_u16                               = osi_nvs_u16_g,
    ._nvs_open                                  = osi_nvs_open,
    ._nvs_close                                 = osi_nvs_close,
    ._nvs_commit                                = osi_nvs_commit,
    ._nvs_set_blob                              = osi_nvs_set_blob,
    ._nvs_get_blob                              = osi_nvs_get_blob,
    ._nvs_erase_key                             = osi_nvs_erase,
    ._get_random                                = osi_get_random,
    ._get_time                                  = osi_get_time,
    ._random                                    = osi_random,
    ._slowclk_cal_get                           = osi_slowclk_cal_get,
    ._log_write                                 = __esp_radio_log_write,
    ._log_writev                                = __esp_radio_log_writev,
    ._log_timestamp                             = osi_log_timestamp,
    ._malloc_internal                           = rtos_malloc,
    ._realloc_internal                          = rtos_realloc,
    ._calloc_internal                           = rtos_calloc,
    ._zalloc_internal                           = osi_zalloc,
    ._wifi_malloc                               = rtos_malloc,
    ._wifi_realloc                              = rtos_realloc,
    ._wifi_calloc                               = rtos_calloc,
    ._wifi_zalloc                               = osi_zalloc,
    ._wifi_create_queue                         = osi_wifi_create_queue,
    ._wifi_delete_queue                         = osi_wifi_delete_queue,
    ._coex_init                                 = osi_coex_ret0,
    ._coex_deinit                               = osi_noop,
    ._coex_enable                               = osi_coex_ret0,
    ._coex_disable                              = osi_noop,
    ._coex_status_get                           = osi_coex_u32_0,
    ._coex_condition_set                        = NULL,
    ._coex_wifi_request                         = osi_coex_req,
    ._coex_wifi_release                         = osi_coex_u32_i,
    ._coex_wifi_channel_set                     = osi_coex_ch,
    ._coex_event_duration_get                   = osi_coex_dur,
    ._coex_pti_get                              = osi_coex_pti,
    ._coex_schm_status_bit_clear                = osi_coex_st,
    ._coex_schm_status_bit_set                  = osi_coex_st,
    ._coex_schm_interval_set                    = osi_coex_u32_i,
    ._coex_schm_interval_get                    = osi_coex_u32_0,
    ._coex_schm_curr_period_get                 = osi_coex_u8_0,
    ._coex_schm_curr_phase_get                  = osi_coex_null,
    ._coex_schm_process_restart                 = osi_coex_ret0,
    ._coex_schm_register_cb                     = osi_coex_cb1,
    ._coex_register_start_cb                    = osi_coex_cb0,
    ._regdma_link_set_write_wait_content        = osi_regdma_stub,
    ._sleep_retention_find_link_by_id           = osi_sleep_ret_find,
    ._coex_schm_flexible_period_set             = osi_coex_flex_set,
    ._coex_schm_flexible_period_get             = osi_coex_u8_0,
    ._coex_schm_get_phase_by_idx                = osi_coex_null_i,
    ._wifi_disable_ac_ax                        = osi_disable_ac_ax,
    ._wifi_bb_sleep_retention_attach            = osi_sleep_ret_unavail,
    ._wifi_bb_sleep_retention_detach            = osi_sleep_ret_unavail,
    ._wifi_mac_sleep_retention_attach           = osi_sleep_ret_unavail,
    ._wifi_mac_sleep_retention_detach           = osi_sleep_ret_unavail,
    ._magic                                     = (int32_t)0xDEADBEAFu,
};

uint64_t g_wifi_feature_caps = 0ull;
const char *WIFI_EVENT = "WIFI_EVENT";

/* ============================================================================
 * External Symbols Referenced Directly by Wi-Fi / PHY / Supplicant Blobs
 * ============================================================================ */

void esp_fill_random(void *buf, size_t len) {
    (void)osi_get_random((uint8_t *)buf, len);
}

int64_t esp_timer_get_time(void) {
    return (int64_t)rtos_now_us();
}

int gettimeofday(void *tv, void *tz) {
    (void)tz;
    return osi_get_time(tv);
}

int32_t esp_event_post(const char *base, int32_t id, const void *data, size_t size, uint32_t ticks) {
    (void)base; (void)ticks;
    wifi_rt_on_event(id, data, size);
    return 0;
}

void vTaskDelay(uint32_t ticks) { rtos_delay_ms(ticks); }
unsigned int sleep(unsigned int sec) { rtos_delay_ms(sec * 1000u); return 0u; }
int usleep(uint32_t usec) {
    if (usec >= 1000u) rtos_delay_ms(usec / 1000u);
    else ets_delay_us(usec);
    return 0;
}

WIFI_RT_IRAM uint32_t phy_enter_critical(void) { return rtos_crit_enter(); }
WIFI_RT_IRAM void     phy_exit_critical(uint32_t lvl) { rtos_crit_exit(lvl); }

static uint32_t g_phy_i2c_depth = 0;
static uint32_t g_phy_i2c_saved = 0;
WIFI_RT_IRAM void phy_i2c_enter_critical(void) {
    uint32_t s = rtos_crit_enter();
    if (g_phy_i2c_depth == 0u) g_phy_i2c_saved = s;
    g_phy_i2c_depth++;
}
WIFI_RT_IRAM void phy_i2c_exit_critical(void) {
    if (g_phy_i2c_depth > 0u) {
        g_phy_i2c_depth--;
        rtos_crit_exit(g_phy_i2c_depth == 0u ? g_phy_i2c_saved : 0u);
    }
}

WIFI_RT_IRAM uint32_t esp_dport_access_reg_read(uint32_t reg) {
    return *(volatile uint32_t *)(uintptr_t)reg;
}

int rtc_get_xtal(void) { return 40; }
int rtc_clk_xtal_freq_get(void) { return 40; }

/* Required & size-saving weak overrides from esp-radio/src/wifi/weak_overrides.rs */
void pm_beacon_offset_funcs_init(void) {
    pm_beacon_offset_funcs_empty_init();
}
int  ieee80211_ftm_attach(void) { return 0; }
void ftm_initiator_cleanup(void) {}
int  nan_start(void) { return 0; }
int  nan_stop(void) { return 0; }
int  nan_input(void *a, int b, int c) { (void)a; (void)b; (void)c; return 0; }
void nan_sm_handle_event(void *a, int b) { (void)a; (void)b; }
int  wifi_create_nan(void) { return 0; }
int  wifi_nan_set_config_local(void *p) { (void)p; return 0; }
int  nan_dp_post_tx(void *a, void *b) { (void)a; (void)b; return 0; }
void nan_dp_delete_peer(void *a) { (void)a; }
void *nan_dp_search_node(const uint8_t *p) { (void)p; return NULL; }
void nan_ndp_resp_timeout_process(void *a) { (void)a; }

void __esp_radio_printf(const char *tag, const char *msg) {
    ets_printf("[BLOB %s] %s\n", tag ? tag : "", msg ? msg : "");
}

double floor(double x) {
    int64_t i = (int64_t)x;
    return (x < (double)i) ? (double)(i - 1) : (double)i;
}

size_t strlen(const char *s) {
    size_t n = 0;
    while (s[n]) n++;
    return n;
}

/* Minimal freestanding libc helpers referenced by blobs & ROM additional.ld */
size_t __strnlen(const char *s, size_t max) {
    size_t n = 0;
    while (n < max && s[n]) n++;
    return n;
}

int __atoi(const char *s) {
    if (!s) return 0;
    while (*s == ' ' || *s == '\t') s++;
    int neg = 0;
    if (*s == '-') { neg = 1; s++; }
    else if (*s == '+') { s++; }
    int v = 0;
    while (*s >= '0' && *s <= '9') {
        v = v * 10 + (*s - '0');
        s++;
    }
    return neg ? -v : v;
}

int64_t __mktime(void *tm) { (void)tm; return 0; }

char *strrchr(const char *s, int c) {
    const char *last = NULL;
    char ch = (char)c;
    do {
        if (*s == ch) last = s;
    } while (*s++);
    return (char *)last;
}

char *strdup(const char *s) {
    if (!s) return NULL;
    size_t n = strlen(s) + 1u;
    char *p = (char *)rtos_malloc(n);
    if (p) memcpy(p, s, n);
    return p;
}

int putchar(int c) { uart_tx_one_char((uint8_t)c); return c; }
int _putchar(int c) { uart_tx_one_char((uint8_t)c); return c; }
int puts(const char *s) {
    if (s) {
        while (*s) uart_tx_one_char((uint8_t)*s++);
    }
    uart_tx_one_char('\n');
    return 0;
}
size_t fwrite(const void *ptr, size_t sz, size_t n, void *stream) {
    (void)stream;
    const uint8_t *p = (const uint8_t *)ptr;
    size_t total = sz * n;
    for (size_t i = 0; i < total; ++i) uart_tx_one_char(p[i]);
    return n;
}
void *fopen(const char *p, const char *m) { (void)p; (void)m; return NULL; }
char *fgets(char *s, int n, void *f) { (void)s; (void)n; (void)f; return NULL; }
int   fclose(void *f) { (void)f; return 0; }

void __assert_func(const char *file, int line, const char *func, const char *expr) {
    ets_printf("\n[WIFI ASSERT] %s:%d (%s): %s\n", file ? file : "?", line, func ? func : "?", expr ? expr : "?");
    uart_tx_flush(0);
    for (;;) __asm__ volatile ("wfi");
}

/* ============================================================================
 * ESP32-C6 Mask ROM Syscall Stub Table (38 entries at 0x4087ffd4)
 * ============================================================================ */

static uint32_t g_fake_reent[16];
static void *rom_getreent(void) { return g_fake_reent; }
static void *rom_malloc_r(void *r, size_t sz) { (void)r; return rtos_malloc(sz); }
static void  rom_free_r(void *r, void *p) { (void)r; rtos_free(p); }
static void *rom_realloc_r(void *r, void *p, size_t sz) { (void)r; return rtos_realloc(p, sz); }
static void *rom_calloc_r(void *r, size_t n, size_t sz) { (void)r; return rtos_calloc(n, sz); }
static void  rom_abort(void) { __assert_func("rom", 0, "abort", "abort()"); }
static int   rom_gettimeofday_r(void *r, void *tv, void *tz) { (void)r; return gettimeofday(tv, tz); }
static void  rom_lock_noop(void *l) { (void)l; }
static int   rom_lock_try(void *l) { (void)l; return 0; }
static int   rom_ret_neg1(void) { return -1; }
static void *rom_sbrk_r(void *r, intptr_t n) { (void)r; (void)n; return (void *)-1; }

static void *const g_rom_syscall_table[39] = {
    [0]  = (void *)rom_getreent,
    [1]  = (void *)rom_malloc_r,
    [2]  = (void *)rom_free_r,
    [3]  = (void *)rom_realloc_r,
    [4]  = (void *)rom_calloc_r,
    [5]  = (void *)rom_abort,
    [6]  = (void *)rom_ret_neg1, /* _system_r */
    [7]  = (void *)rom_ret_neg1, /* _rename_r */
    [8]  = (void *)rom_ret_neg1, /* _times_r */
    [9]  = (void *)rom_gettimeofday_r,
    [10] = (void *)rom_abort,    /* _raise_r */
    [11] = (void *)rom_ret_neg1, /* _unlink_r */
    [12] = (void *)rom_ret_neg1, /* _link_r */
    [13] = (void *)rom_ret_neg1, /* _stat_r */
    [14] = (void *)rom_ret_neg1, /* _fstat_r */
    [15] = (void *)rom_sbrk_r,
    [16] = (void *)rom_ret_neg1, /* _getpid_r */
    [17] = (void *)rom_ret_neg1, /* _kill_r */
    [18] = (void *)rom_abort,    /* _exit_r */
    [19] = (void *)rom_ret_neg1, /* _close_r */
    [20] = (void *)rom_ret_neg1, /* _open_r */
    [21] = (void *)rom_ret_neg1, /* _write_r */
    [22] = (void *)rom_ret_neg1, /* _lseek_r */
    [23] = (void *)rom_ret_neg1, /* _read_r */
    [24] = (void *)rom_lock_noop,
    [25] = (void *)rom_lock_noop,
    [26] = (void *)rom_lock_noop,
    [27] = (void *)rom_lock_noop,
    [28] = (void *)rom_lock_noop,
    [29] = (void *)rom_lock_noop,
    [30] = (void *)rom_lock_try,
    [31] = (void *)rom_lock_try,
    [32] = (void *)rom_lock_noop,
    [33] = (void *)rom_lock_noop,
    [34] = NULL, /* _printf_float */
    [35] = NULL, /* _scanf_float */
    [36] = (void *)__assert_func,
    [37] = (void *)rom_lock_noop,
    [38] = (void *)rom_lock_noop,
};

void wifi_rt_install_rom_syscalls(void) {
    *(volatile uintptr_t *)(uintptr_t)0x4087FFD4u = (uintptr_t)g_rom_syscall_table;
}
