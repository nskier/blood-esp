/* ============================================================================
 * Minimal Freestanding Blood Runtime + LTO-Inlinable ESP32-C6 Hardware
 * Intrinsics + Bare-Metal Wi-Fi FFI Bridge for blood-esp
 *
 * Compiled to LLVM IR and Full-LTO-linked with Blood's RV32IMAC IR so:
 *   - esp_mmio_read32/write32/read_cycles inline to single RV32 instructions
 *   - Blood's own __blood_heap_allocs stays 0 for zero-heap firmware
 *   - Per-function .iram1.text.<fn> / .flash.text.<fn> sections allow
 *     --gc-sections to drop unused traps, 64-bit div helpers, and bridge rings
 *   - memcpy/memmove/memset/memcmp resolve directly from ESP32-C6 Mask ROM
 * ============================================================================ */

#include "wifi_rt.h"
#include <stdalign.h>

#ifndef ESP_IRAM_FN
#define ESP_IRAM_FN(name)  __attribute__((section(".iram1.text." #name)))
#endif
#ifndef ESP_FLASH_FN
#define ESP_FLASH_FN(name) __attribute__((section(".flash.text." #name)))
#endif

extern int  ets_printf(const char *fmt, ...);
extern void ets_delay_us(uint32_t us);
extern int  uart_tx_one_char(uint8_t c);
extern int  uart_tx_flush(uint8_t uart_no);
extern void Cache_Invalidate_ICache_Items(uint32_t addr, uint32_t items);

extern uint8_t _blood_arena_start[];
extern uint8_t _blood_arena_end[];

/* ============================================================================
 * ESP-IDF v5 Compatible Application Descriptor (placed at 0x42000020)
 * ============================================================================ */

#ifndef BLOOD_ESP_APP_NAME
#define BLOOD_ESP_APP_NAME "blood-esp32c6-wifi"
#endif

typedef struct {
    uint32_t magic_word;
    uint32_t secure_version;
    uint32_t reserv1[2];
    char     version[32];
    char     project_name[32];
    char     time[16];
    char     date[16];
    char     idf_ver[32];
    uint8_t  app_elf_sha256[32];
    uint16_t min_efuse_blk_rev_full;
    uint16_t max_efuse_blk_rev_full;
    uint8_t  mmu_page_size;
    uint8_t  reserv3[3];
    uint32_t reserv2[18];
} esp_app_desc_t;

_Static_assert(sizeof(esp_app_desc_t) == 256, "esp_app_desc_t must be 256 bytes");

__attribute__((section(".flash.appdesc"), used))
const esp_app_desc_t blood_esp_app_desc = {
    .magic_word     = 0xABCD5432u,
    .secure_version = 0u,
    .version        = "0.2.0",
    .project_name   = BLOOD_ESP_APP_NAME,
    .time           = "00:00:00",
    .date           = "2026-12-26",
    .idf_ver        = "blood-esp-wifi-0.2",
    .mmu_page_size  = 16, /* 2^16 = 64 KB */
};

/* ============================================================================
 * LTO-Inlinable ESP32-C6 Hardware Intrinsics (parity with compiler/rt/)
 * ============================================================================ */

#define SYSTIMER_UNIT0_OP_REG       0x6000A004u
#define SYSTIMER_UNIT0_VALUE_HI_REG 0x6000A040u
#define SYSTIMER_UNIT0_VALUE_LO_REG 0x6000A044u
#define PCR_SYSCLK_CONF_REG         0x60096110u
#define PCR_CPU_FREQ_CONF_REG       0x60096118u

ESP_IRAM_FN(esp_mmio_read32) uint32_t esp_mmio_read32(uint32_t addr) {
    return *(volatile uint32_t *)(uintptr_t)addr;
}

ESP_IRAM_FN(esp_mmio_write32) void esp_mmio_write32(uint32_t addr, uint32_t val) {
    *(volatile uint32_t *)(uintptr_t)addr = val;
}

ESP_IRAM_FN(esp_mmio_read16) uint16_t esp_mmio_read16(uint32_t addr) {
    return *(volatile uint16_t *)(uintptr_t)addr;
}

ESP_IRAM_FN(esp_mmio_write16) void esp_mmio_write16(uint32_t addr, uint16_t val) {
    *(volatile uint16_t *)(uintptr_t)addr = val;
}

ESP_IRAM_FN(esp_mmio_read8) uint8_t esp_mmio_read8(uint32_t addr) {
    return *(volatile uint8_t *)(uintptr_t)addr;
}

ESP_IRAM_FN(esp_mmio_write8) void esp_mmio_write8(uint32_t addr, uint8_t val) {
    *(volatile uint8_t *)(uintptr_t)addr = val;
}

ESP_IRAM_FN(esp_read_cycles) uint32_t esp_read_cycles(void) {
    uint32_t c;
    __asm__ volatile ("csrr %0, 0x7e2" : "=r"(c));
    return c;
}

ESP_IRAM_FN(esp_reset_cycles) void esp_reset_cycles(void) {
    __asm__ volatile ("csrw 0x7e2, zero" ::: "memory");
}

ESP_IRAM_FN(esp_fence) void esp_fence(void) {
    __asm__ volatile ("fence iorw, iorw" ::: "memory");
}

ESP_IRAM_FN(esp_fence_i) void esp_fence_i(void) {
    __asm__ volatile ("fence.i" ::: "memory");
}

ESP_IRAM_FN(esp_wfi) void esp_wfi(void) {
    __asm__ volatile ("wfi" ::: "memory");
}

ESP_IRAM_FN(esp_icache_invalidate) void esp_icache_invalidate(void) {
    Cache_Invalidate_ICache_Items(0x42000000u, 0x40000u);
    __asm__ volatile ("fence.i" ::: "memory");
}

ESP_IRAM_FN(esp_black_box_u32) uint32_t esp_black_box_u32(uint32_t v) {
    __asm__ volatile ("" : "+r"(v) :: "memory");
    return v;
}

ESP_IRAM_FN(esp_black_box_u64) uint64_t esp_black_box_u64(uint64_t v) {
    uint32_t lo = (uint32_t)v;
    uint32_t hi = (uint32_t)(v >> 32);
    __asm__ volatile ("" : "+r"(lo), "+r"(hi) :: "memory");
    return ((uint64_t)hi << 32) | (uint64_t)lo;
}

ESP_IRAM_FN(esp_compiler_barrier) void esp_compiler_barrier(void) {
    __asm__ volatile ("" ::: "memory");
}

ESP_IRAM_FN(esp_systimer_ticks) uint64_t esp_systimer_ticks(void) {
    *(volatile uint32_t *)(uintptr_t)SYSTIMER_UNIT0_OP_REG = (1u << 30);
    while ((*(volatile uint32_t *)(uintptr_t)SYSTIMER_UNIT0_OP_REG & (1u << 29)) == 0u) {}
    uint32_t hi = *(volatile uint32_t *)(uintptr_t)SYSTIMER_UNIT0_VALUE_HI_REG;
    uint32_t lo = *(volatile uint32_t *)(uintptr_t)SYSTIMER_UNIT0_VALUE_LO_REG;
    return ((uint64_t)hi << 32) | (uint64_t)lo;
}

ESP_IRAM_FN(esp_systimer_ticks_lo) uint32_t esp_systimer_ticks_lo(void) {
    return (uint32_t)esp_systimer_ticks();
}

ESP_IRAM_FN(esp_delay_us) void esp_delay_us(uint32_t us) {
    ets_delay_us(us);
}

ESP_IRAM_FN(esp_cpu_freq_mhz) uint32_t esp_cpu_freq_mhz(void) {
    uint32_t sysclk = *(volatile uint32_t *)(uintptr_t)PCR_SYSCLK_CONF_REG;
    uint32_t sel = (sysclk >> 16) & 3u;
    uint32_t cpuf = *(volatile uint32_t *)(uintptr_t)PCR_CPU_FREQ_CONF_REG;
    if (sel == 1u) {
        uint32_t hs_div = (cpuf >> 8) & 0xFFu;
        uint32_t force120 = (cpuf >> 16) & 1u;
        if (hs_div == 0u && force120) return 120u;
        return 160u / (hs_div + 1u);
    }
    uint32_t ls_div = cpuf & 0xFFu;
    return 40u / (ls_div + 1u);
}

ESP_FLASH_FN(esp_uart_putc) void esp_uart_putc(uint8_t ch) {
    uart_tx_one_char(ch);
}

ESP_FLASH_FN(esp_uart_flush) void esp_uart_flush(void) {
    (void)uart_tx_flush(0);
}

ESP_FLASH_FN(esp_uart_write) void esp_uart_write(const uint8_t *ptr, uint32_t len) {
    for (uint32_t i = 0; i < len; ++i) {
        uart_tx_one_char(ptr[i]);
    }
}

ESP_FLASH_FN(esp_uart_puts) void esp_uart_puts(const char *s) {
    while (*s) {
        uart_tx_one_char((uint8_t)*s++);
    }
}

ESP_FLASH_FN(esp_uart_print_u32) void esp_uart_print_u32(uint32_t val) {
    char buf[12];
    int n = 0;
    if (val == 0u) {
        uart_tx_one_char('0');
        return;
    }
    while (val > 0u) {
        buf[n++] = (char)('0' + (val % 10u));
        val /= 10u;
    }
    while (n > 0) {
        uart_tx_one_char((uint8_t)buf[--n]);
    }
}

ESP_FLASH_FN(esp_uart_print_hex32) void esp_uart_print_hex32(uint32_t val) {
    static const char HEX[17] = "0123456789abcdef";
    uart_tx_one_char('0');
    uart_tx_one_char('x');
    for (int shift = 28; shift >= 0; shift -= 4) {
        uart_tx_one_char((uint8_t)HEX[(val >> shift) & 0xFu]);
    }
}

/* ============================================================================
 * Minimal Blood Static Runtime Globals (matching blood_rt_embedded.c d57ab82)
 * Pointer globals carry explicit align(8) to match Blood's wasm32 IR declarations.
 * ============================================================================ */

__attribute__((aligned(64))) uint8_t __blood_buf_empty[8] = {0};
__attribute__((aligned(8))) void    *__blood_arena_base = (void *)_blood_arena_start;
__attribute__((aligned(8))) void    *__blood_arena_drops = (void *)0;
__attribute__((aligned(8))) uint64_t __blood_arena_wm = 0;
__attribute__((aligned(8))) const uint64_t __blood_arena_cap = 4096;
__attribute__((aligned(8))) int64_t  __blood_heap_allocs = 0;
__attribute__((aligned(8))) int64_t  __blood_heap_bytes = 0;
__attribute__((aligned(8))) int64_t  __blood_heap_deadline = -1;
__attribute__((aligned(8))) int64_t  __blood_buffer_copies = 0;
__attribute__((aligned(8))) int64_t  __blood_copy_deadline = -1;
__attribute__((aligned(8))) int64_t  __blood_steps_left = -1;
int32_t  __blood_trap_code = 0;
__attribute__((aligned(8))) void    *__blood_active_scope = (void *)0;
int32_t  __blood_argc = 0;
__attribute__((aligned(8))) void    *__blood_argv = (void *)0;
__attribute__((aligned(8))) void    *__blood_environ = (void *)0;
__attribute__((aligned(8))) void    *__blood_test_skip_hook = (void *)0;

/* Minimum alignment for standard allocations: satisfies RV32 _Alignof(max_align_t) == 16
 * and Blood's upstream 16-byte rt_alloc requirement. */
#define BLOOD_MIN_ALIGN 16u
_Static_assert(BLOOD_MIN_ALIGN >= _Alignof(max_align_t), "BLOOD_MIN_ALIGN must satisfy max_align_t");

__attribute__((cold, noreturn, noinline, section(".flash.text.blood_halt_trap")))
static void blood_halt_trap(uint32_t code, uint32_t fn_id, uint32_t expr_id);

static inline int is_pow2_size(size_t x) {
    return (x != 0u) && ((x & (x - 1u)) == 0u);
}

ESP_IRAM_FN(wifi_rt_blood_heap_allocs) uint32_t wifi_rt_blood_heap_allocs(void) {
    return (uint32_t)__blood_heap_allocs;
}

ESP_IRAM_FN(wifi_rt_blood_heap_bytes) uint32_t wifi_rt_blood_heap_bytes(void) {
    return (uint32_t)__blood_heap_bytes;
}

ESP_IRAM_FN(blood_alloc) void *blood_alloc(uint32_t size, uint32_t align) {
    size_t a = (align == 0u) ? (size_t)BLOOD_MIN_ALIGN : (size_t)align;
    if (!is_pow2_size(a)) {
        return (void *)0;
    }
    if (a < (size_t)BLOOD_MIN_ALIGN) {
        a = (size_t)BLOOD_MIN_ALIGN;
    }
    /* Normalize zero-size allocations so distinct requests never alias */
    size_t req = (size == 0u) ? 1u : (size_t)size;

    if (__blood_heap_deadline >= 0 && __blood_heap_allocs >= __blood_heap_deadline) {
        blood_halt_trap(11u, (uint32_t)req, 0u);
    }

    void *p = rtos_malloc_aligned(req, a);
    if (p) {
        __blood_heap_allocs += 1;
        __blood_heap_bytes += (int64_t)size;
    }
    return p;
}

ESP_IRAM_FN(blood_free) void blood_free(void *p, uint32_t size) {
    (void)size;
    rtos_free(p);
}

ESP_IRAM_FN(posix_memalign) int posix_memalign(void **out, size_t align, size_t size) {
    if (!out || align < sizeof(void *) || !is_pow2_size(align)) {
        return 22; /* EINVAL */
    }
    if (align > (size_t)UINT32_MAX || size > (size_t)UINT32_MAX) {
        return 12; /* ENOMEM */
    }
    void *p = blood_alloc((uint32_t)size, (uint32_t)align);
    if (!p) {
        return 12; /* ENOMEM */
    }
    *out = p;
    return 0;
}

ESP_IRAM_FN(__blood_arena_restore) void __blood_arena_restore(uint64_t wm) {
    if (__blood_arena_base == (void *)0) {
        __blood_arena_base = (void *)_blood_arena_start;
    }
    if (__blood_arena_drops != (void *)0) {
        blood_halt_trap(98u, 9u, 0u);
    }
    if (wm > __blood_arena_wm || wm > __blood_arena_cap) {
        blood_halt_trap(7u, (uint32_t)wm, (uint32_t)__blood_arena_wm);
    }
    __blood_arena_wm = wm;
}

ESP_FLASH_FN(__blood_arena_foreign_exit) void __blood_arena_foreign_exit(void) {
    blood_halt_trap(98u, 1u, 0u);
}

ESP_IRAM_FN(__blood_cell_alloc) void *__blood_cell_alloc(uint64_t size, uint64_t align, void *blame) {
    (void)blame;
    if (size > (uint64_t)UINT32_MAX || align > (uint64_t)UINT32_MAX) {
        blood_halt_trap(7u, (uint32_t)size, (uint32_t)align);
    }
    void *p = blood_alloc((uint32_t)size, (uint32_t)align);
    if (!p) {
        blood_halt_trap(7u, (uint32_t)size, (uint32_t)align);
    }
    return p;
}

ESP_IRAM_FN(__blood_cell_free) void __blood_cell_free(void *ptr) {
    rtos_free(ptr);
}

/* Unsupported host runtime hooks fail loudly instead of silently dropping destructors/state.
 * Per-function .flash.text.<fn> sections ensure --gc-sections drops unreferenced hooks. */
ESP_FLASH_FN(__blood_cell_drop) void __blood_cell_drop(void *ptr, void *dtor) {
    (void)ptr; (void)dtor;
    blood_halt_trap(98u, 2u, 0u);
}

ESP_FLASH_FN(__blood_schedule_drop) void __blood_schedule_drop(void *ptr, void *dtor) {
    (void)ptr; (void)dtor;
    blood_halt_trap(98u, 3u, 0u);
}

ESP_FLASH_FN(__blood_schedule_clone) void __blood_schedule_clone(void *dst, void *src) {
    (void)dst; (void)src;
    blood_halt_trap(98u, 4u, 0u);
}

ESP_FLASH_FN(__blood_arena_link_drop) void __blood_arena_link_drop(void *a, uint64_t b, void *c, uint64_t d, void *e) {
    (void)a; (void)b; (void)c; (void)d; (void)e;
    blood_halt_trap(98u, 5u, 0u);
}

ESP_IRAM_FN(__blood_rt_init) void __blood_rt_init(void) {
    __blood_arena_base = (void *)_blood_arena_start;
    __blood_arena_drops = (void *)0;
    __blood_arena_wm = 0;
}

ESP_IRAM_FN(__blood_rt_thread_init) void __blood_rt_thread_init(void) {}

/* Wasm32 instance-retirement latch hooks: bare-metal traps halt permanently,
 * so Full-LTO inlines and eliminates these around every C/MMIO/Wi-Fi call at zero cycle cost. */
ESP_IRAM_FN(__blood_wasm_enter) void __blood_wasm_enter(void) {}
ESP_IRAM_FN(__blood_wasm_leave) void __blood_wasm_leave(void) {}
ESP_IRAM_FN(__blood_wasm_host_enter) int32_t __blood_wasm_host_enter(void) { return 0; }
ESP_IRAM_FN(__blood_wasm_host_leave) void __blood_wasm_host_leave(int32_t prev) { (void)prev; }

ESP_FLASH_FN(__blood_scope_unwind) void __blood_scope_unwind(void *stop) {
    (void)stop;
    blood_halt_trap(98u, 6u, 0u);
}

ESP_FLASH_FN(__blood_rt_state_get) int64_t __blood_rt_state_get(uint8_t slot) {
    blood_halt_trap(98u, 7u, (uint32_t)slot);
}

ESP_FLASH_FN(__blood_rt_state_set) void __blood_rt_state_set(uint8_t slot, int64_t v) {
    (void)v;
    blood_halt_trap(98u, 8u, (uint32_t)slot);
}

ESP_FLASH_FN(strtod) double strtod(const char *s, char **end) {
    if (end) *end = (char *)(uintptr_t)s;
    return 0.0;
}

/* ============================================================================
 * Compact Blood Trap Handlers (Cold Flash — per-function GC sections)
 * ============================================================================ */

__attribute__((cold, noreturn, noinline, section(".flash.text.blood_halt_trap")))
static void blood_halt_trap(uint32_t code, uint32_t fn_id, uint32_t expr_id) {
    __blood_trap_code = (int32_t)code;
    ets_printf("\n[BLOOD TRAP] kind=%u fn=0x%08x site=%u\n", code, fn_id, expr_id);
    (void)uart_tx_flush(0);
    for (;;) esp_wfi();
}

#define DEFINE_TRAP_PAIR(base, id) \
    __attribute__((cold, noreturn, noinline, section(".flash.text." #base))) \
    void base(void *site) { \
        blood_halt_trap((id), (uint32_t)(uintptr_t)site, 0u); \
    } \
    __attribute__((cold, noreturn, noinline, section(".flash.text." #base "_id"))) \
    void base##_id(uint32_t fn_id, uint32_t expr_id) { \
        blood_halt_trap((id), fn_id, expr_id); \
    }

DEFINE_TRAP_PAIR(__blood_trap_integer_overflow, 1)
DEFINE_TRAP_PAIR(__blood_trap_division_by_zero, 2)
DEFINE_TRAP_PAIR(__blood_trap_shift_out_of_bounds, 3)
DEFINE_TRAP_PAIR(__blood_trap_bounds_check, 4)
DEFINE_TRAP_PAIR(__blood_trap_requires_violation, 5)
DEFINE_TRAP_PAIR(__blood_trap_ensures_violation, 6)
DEFINE_TRAP_PAIR(__blood_trap_arena_out_of_memory, 7)
DEFINE_TRAP_PAIR(__blood_trap_step_budget_exceeded, 8)
DEFINE_TRAP_PAIR(__blood_trap_assertion_failed, 9)
DEFINE_TRAP_PAIR(__blood_trap_utf8_boundary, 10)
DEFINE_TRAP_PAIR(__blood_trap_heap_budget_exceeded, 11)
DEFINE_TRAP_PAIR(__blood_trap_callback_off_thread, 12)
DEFINE_TRAP_PAIR(__blood_trap_host_memory_limit, 13)
DEFINE_TRAP_PAIR(__blood_trap_host_depth_limit, 14)
DEFINE_TRAP_PAIR(__blood_trap_buffer_copy_budget_exceeded, 15)
DEFINE_TRAP_PAIR(__blood_trap_host_step_limit, 16)
DEFINE_TRAP_PAIR(__blood_trap_empty_read, 17)
DEFINE_TRAP_PAIR(__blood_trap_use_after_free, 18)
DEFINE_TRAP_PAIR(__blood_trap_double_free, 19)
DEFINE_TRAP_PAIR(__blood_trap_change_under_view, 20)
DEFINE_TRAP_PAIR(__blood_trap_deadlock, 21)

__attribute__((cold, noreturn, noinline, section(".flash.text.__blood_trap_bounds")))
void __blood_trap_bounds(void *site, uint64_t idx, uint64_t len) {
    (void)site;
    blood_halt_trap(4u, (uint32_t)idx, (uint32_t)len);
}

__attribute__((cold, noreturn, noinline, section(".flash.text.__blood_trap_overflow_among")))
void __blood_trap_overflow_among(void *sites, uint32_t n) {
    blood_halt_trap(1u, (uint32_t)(uintptr_t)sites, n);
}

__attribute__((cold, noreturn, noinline, section(".flash.text.__blood_rt_trap")))
void __blood_rt_trap(uint8_t kind, uint64_t site) {
    blood_halt_trap((uint32_t)kind, (uint32_t)site, 0u);
}

__attribute__((cold, noreturn, noinline, section(".flash.text.__blood_fail_report")))
void __blood_fail_report(void) {
    blood_halt_trap(99u, 0u, 0u);
}

__attribute__((cold, noinline, section(".flash.text.__blood_rt_write_err")))
void __blood_rt_write_err(const uint8_t *buf, uint64_t len) {
    esp_uart_write(buf, (uint32_t)len);
}

__attribute__((cold, noinline, section(".flash.text.__blood_blame")))
void __blood_blame(void *party, void *fn_name, uint32_t expr_id) {
    (void)party; (void)fn_name; (void)expr_id;
}

__attribute__((cold, noreturn, noinline, section(".flash.text._exit")))
void _exit(int code) {
    ets_printf("[BLOOD EXIT] code=%d\n", code);
    (void)uart_tx_flush(0);
    for (;;) esp_wfi();
}

/* ============================================================================
 * Minimal RV32 64-bit Software Division Helpers (Cold Flash, per-fn GC sections)
 * Zero 64-bit variable-shift libcalls (__ashldi3/__lshrdi3).
 * ============================================================================ */

ESP_FLASH_FN(udivmod64) static uint64_t udivmod64(uint64_t n, uint64_t d, uint64_t *rem_out) {
    if (d == 0u) {
        if (rem_out) *rem_out = 0u;
        return 0u;
    }
    uint64_t q = 0u;
    uint64_t r = 0u;
    for (int i = 0; i < 64; ++i) {
        r = (r << 1) | ((n >> 63) & 1u);
        n <<= 1;
        q <<= 1;
        if (r >= d) {
            r -= d;
            q |= 1u;
        }
    }
    if (rem_out) *rem_out = r;
    return q;
}

ESP_FLASH_FN(__udivdi3) uint64_t __udivdi3(uint64_t n, uint64_t d) {
    return udivmod64(n, d, (uint64_t *)0);
}

ESP_FLASH_FN(__umoddi3) uint64_t __umoddi3(uint64_t n, uint64_t d) {
    uint64_t r = 0u;
    (void)udivmod64(n, d, &r);
    return r;
}

ESP_FLASH_FN(__divdi3) int64_t __divdi3(int64_t n, int64_t d) {
    int neg = ((n < 0) ^ (d < 0));
    uint64_t un = (n < 0) ? (0ull - (uint64_t)n) : (uint64_t)n;
    uint64_t ud = (d < 0) ? (0ull - (uint64_t)d) : (uint64_t)d;
    uint64_t q = udivmod64(un, ud, (uint64_t *)0);
    return neg ? (int64_t)(0ull - q) : (int64_t)q;
}

ESP_FLASH_FN(__moddi3) int64_t __moddi3(int64_t n, int64_t d) {
    int neg = (n < 0);
    uint64_t un = (n < 0) ? (0ull - (uint64_t)n) : (uint64_t)n;
    uint64_t ud = (d < 0) ? (0ull - (uint64_t)d) : (uint64_t)d;
    uint64_t r = 0u;
    (void)udivmod64(un, ud, &r);
    return neg ? (int64_t)(0ull - r) : (int64_t)r;
}

/* ============================================================================
 * Parameterized SoftAP / STA Bringup Wrappers (BLOOD_WIFI_* build-time macros)
 * ============================================================================ */

#ifndef BLOOD_WIFI_AP_SSID
#define BLOOD_WIFI_AP_SSID "BLOOD-ESP"
#endif

#if defined(BLOOD_WIFI_STA_MODE) && (BLOOD_WIFI_STA_MODE)
#define BLOOD_WIFI_STA_ACTIVE 1
#ifndef BLOOD_WIFI_STA_SSID
#define BLOOD_WIFI_STA_SSID ""
#endif
#ifndef BLOOD_WIFI_STA_PASS
#define BLOOD_WIFI_STA_PASS ""
#endif
#endif

ESP_FLASH_FN(wifi_rt_start_open_ap) int32_t wifi_rt_start_open_ap(uint32_t channel) {
    static const uint8_t SSID[] = BLOOD_WIFI_AP_SSID;
    return wifi_rt_init_ap(SSID, (uint32_t)(sizeof(SSID) - 1u), (const uint8_t *)0, 0u, channel);
}

ESP_FLASH_FN(wifi_rt_is_sta_mode) uint32_t wifi_rt_is_sta_mode(void) {
#ifdef BLOOD_WIFI_STA_ACTIVE
    return 1u;
#else
    return 0u;
#endif
}

ESP_FLASH_FN(wifi_rt_start_configured) int32_t wifi_rt_start_configured(uint32_t ap_channel) {
#ifdef BLOOD_WIFI_STA_ACTIVE
    (void)ap_channel;
    static const uint8_t STA_SSID[] = BLOOD_WIFI_STA_SSID;
    static const uint8_t STA_PASS[] = BLOOD_WIFI_STA_PASS;
    uint32_t ssid_len = (uint32_t)(sizeof(STA_SSID) - 1u);
    uint32_t pass_len = (uint32_t)(sizeof(STA_PASS) - 1u);
    return wifi_rt_init_sta(STA_SSID, ssid_len, STA_PASS, pass_len);
#else
    return wifi_rt_start_open_ap(ap_channel);
#endif
}

/* ============================================================================
 * Zero-Heap Static BSS Socket Stream Ring Bridge (DCE'd if unused by app!)
 * ============================================================================ */

#define BRIDGE_SLOTS   4u
#define BRIDGE_RX_CAP  2048u
#define BRIDGE_RX_MASK 2047u
#define BRIDGE_TX_CAP  8192u
#define BRIDGE_TX_MASK 8191u

typedef struct {
    uint8_t  rx[BRIDGE_RX_CAP];
    uint32_t rx_head;
    uint32_t rx_len;
    uint8_t  tx[BRIDGE_TX_CAP];
    uint32_t tx_head;
    uint32_t tx_len;
    uint8_t  close_req;
} BridgeSlot;

static BridgeSlot g_bridge[BRIDGE_SLOTS];

ESP_IRAM_FN(wifi_rt_br_reset) void wifi_rt_br_reset(uint32_t slot) {
    if (slot >= BRIDGE_SLOTS) return;
    g_bridge[slot].rx_head = 0u;
    g_bridge[slot].rx_len = 0u;
    g_bridge[slot].tx_head = 0u;
    g_bridge[slot].tx_len = 0u;
    g_bridge[slot].close_req = 0u;
}

ESP_IRAM_FN(wifi_rt_br_rx_free) uint32_t wifi_rt_br_rx_free(uint32_t slot) {
    if (slot >= BRIDGE_SLOTS) return 0u;
    return BRIDGE_RX_CAP - g_bridge[slot].rx_len;
}

ESP_IRAM_FN(wifi_rt_br_rx_push) uint32_t wifi_rt_br_rx_push(uint32_t slot, const uint8_t *src, uint32_t len) {
    if (slot >= BRIDGE_SLOTS || !src) return 0u;
    BridgeSlot *b = &g_bridge[slot];
    uint32_t free = BRIDGE_RX_CAP - b->rx_len;
    uint32_t n = (len < free) ? len : free;
    uint32_t tail = b->rx_head + b->rx_len;
    for (uint32_t i = 0; i < n; ++i) {
        b->rx[(tail + i) & BRIDGE_RX_MASK] = src[i];
    }
    b->rx_len += n;
    return n;
}

ESP_IRAM_FN(wifi_rt_br_rx_avail) uint32_t wifi_rt_br_rx_avail(uint32_t slot) {
    if (slot >= BRIDGE_SLOTS) return 0u;
    return g_bridge[slot].rx_len;
}

ESP_IRAM_FN(wifi_rt_br_rx_peek) uint8_t wifi_rt_br_rx_peek(uint32_t slot, uint32_t offset) {
    if (slot >= BRIDGE_SLOTS) return 0u;
    BridgeSlot *b = &g_bridge[slot];
    if (offset >= b->rx_len) return 0u;
    return b->rx[(b->rx_head + offset) & BRIDGE_RX_MASK];
}

ESP_IRAM_FN(wifi_rt_br_rx_read) uint32_t wifi_rt_br_rx_read(uint32_t slot, uint8_t *dst, uint32_t max_len) {
    if (slot >= BRIDGE_SLOTS || !dst) return 0u;
    BridgeSlot *b = &g_bridge[slot];
    uint32_t n = (max_len < b->rx_len) ? max_len : b->rx_len;
    for (uint32_t i = 0; i < n; ++i) {
        dst[i] = b->rx[(b->rx_head + i) & BRIDGE_RX_MASK];
    }
    b->rx_head = (b->rx_head + n) & BRIDGE_RX_MASK;
    b->rx_len -= n;
    return n;
}

ESP_IRAM_FN(wifi_rt_br_tx_free) uint32_t wifi_rt_br_tx_free(uint32_t slot) {
    if (slot >= BRIDGE_SLOTS || g_bridge[slot].close_req) return 0u;
    return BRIDGE_TX_CAP - g_bridge[slot].tx_len;
}

ESP_IRAM_FN(wifi_rt_br_tx_write) uint32_t wifi_rt_br_tx_write(uint32_t slot, const uint8_t *src, uint32_t len) {
    if (slot >= BRIDGE_SLOTS || !src || g_bridge[slot].close_req) return 0u;
    BridgeSlot *b = &g_bridge[slot];
    uint32_t free = BRIDGE_TX_CAP - b->tx_len;
    uint32_t n = (len < free) ? len : free;
    uint32_t tail = b->tx_head + b->tx_len;
    for (uint32_t i = 0; i < n; ++i) {
        b->tx[(tail + i) & BRIDGE_TX_MASK] = src[i];
    }
    b->tx_len += n;
    return n;
}

ESP_IRAM_FN(wifi_rt_br_tx_avail) uint32_t wifi_rt_br_tx_avail(uint32_t slot) {
    if (slot >= BRIDGE_SLOTS) return 0u;
    return g_bridge[slot].tx_len;
}

ESP_IRAM_FN(wifi_rt_br_tx_pop) uint32_t wifi_rt_br_tx_pop(uint32_t slot, uint8_t *dst, uint32_t max_len) {
    if (slot >= BRIDGE_SLOTS || !dst) return 0u;
    BridgeSlot *b = &g_bridge[slot];
    uint32_t n = (max_len < b->tx_len) ? max_len : b->tx_len;
    for (uint32_t i = 0; i < n; ++i) {
        dst[i] = b->tx[(b->tx_head + i) & BRIDGE_TX_MASK];
    }
    b->tx_head = (b->tx_head + n) & BRIDGE_TX_MASK;
    b->tx_len -= n;
    return n;
}

ESP_IRAM_FN(wifi_rt_br_close) void wifi_rt_br_close(uint32_t slot) {
    if (slot >= BRIDGE_SLOTS) return;
    g_bridge[slot].close_req = 1u;
}

ESP_IRAM_FN(wifi_rt_br_take_close) uint32_t wifi_rt_br_take_close(uint32_t slot) {
    if (slot >= BRIDGE_SLOTS) return 0u;
    if (g_bridge[slot].close_req && g_bridge[slot].tx_len == 0u) {
        g_bridge[slot].close_req = 0u;
        return 1u;
    }
    return 0u;
}

/* ============================================================================
 * Crash-Safe QSPI Flash Persistence FFI Wrappers
 * ============================================================================ */

ESP_FLASH_FN(wifi_rt_flash_save) int32_t wifi_rt_flash_save(const uint8_t *data, uint32_t len) {
    return wifi_flash_save(data, len);
}

ESP_FLASH_FN(wifi_rt_flash_load) int32_t wifi_rt_flash_load(uint8_t *dst, uint32_t max_len) {
    return wifi_flash_load(dst, max_len);
}

ESP_FLASH_FN(wifi_rt_flash_erase) int32_t wifi_rt_flash_erase(void) {
    return wifi_flash_erase();
}

__attribute__((weak))
ESP_IRAM_FN(esp_flash_save) int32_t esp_flash_save(const uint8_t *data, uint32_t len) {
    return wifi_flash_save(data, len);
}

__attribute__((weak))
ESP_IRAM_FN(esp_flash_load) int32_t esp_flash_load(uint8_t *dst, uint32_t max_len) {
    return wifi_flash_load(dst, max_len);
}

__attribute__((weak))
ESP_IRAM_FN(esp_flash_erase) int32_t esp_flash_erase(void) {
    return wifi_flash_erase();
}

ESP_FLASH_FN(blood_flash_save) int32_t blood_flash_save(const uint8_t *data, uint32_t len) {
    return wifi_flash_save(data, len);
}

ESP_FLASH_FN(blood_flash_load) int32_t blood_flash_load(uint8_t *dst, uint32_t max_len) {
    return wifi_flash_load(dst, max_len);
}

ESP_FLASH_FN(blood_flash_erase) int32_t blood_flash_erase(void) {
    return wifi_flash_erase();
}
