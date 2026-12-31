#ifndef BLOOD_ESP_WIFI_RT_H
#define BLOOD_ESP_WIFI_RT_H

#include <stdint.h>
#include <stddef.h>
#include <stdbool.h>

#ifdef __cplusplus
extern "C" {
#endif

/* ============================================================================
 * Bare-Metal ESP32-C6 Wi-Fi Runtime API (NO ESP-IDF, NO FreeRTOS, NO lwIP)
 *
 * Links Espressif's precompiled RV32IMAC RF/PHY blobs behind a minimal C/asm
 * RTOS & OS-adapter shim, exposing raw 802.3 Ethernet frames directly to
 * pure-Blood `blood_net` (ARP/IPv4/ICMP/UDP/DHCPv4/TCP).
 * ============================================================================ */

#define WIFI_RT_IRAM  __attribute__((section(".iram1.text")))
#define WIFI_RT_FLASH __attribute__((section(".flash.text")))

#ifndef ESP_IRAM_FN
#define ESP_IRAM_FN(name)  __attribute__((section(".iram1.text." #name)))
#endif
#ifndef ESP_FLASH_FN
#define ESP_FLASH_FN(name) __attribute__((section(".flash.text." #name)))
#endif

/* Status bitmask returned by wifi_rt_status() */
#define WIFI_RT_STATUS_AP_STARTED   (1u << 0) /* Link ready (AP started or STA associated) */
#define WIFI_RT_STATUS_STA_MODE     (1u << 1) /* 1 = Wi-Fi STA mode, 0 = SoftAP mode */
#define WIFI_RT_STATUS_STA_MASK     (0xFFu << 8)
#define WIFI_RT_STATUS_STA_SHIFT    8u

/* Initialize hardware, RTOS scheduler, PHY calibration, and start Wi-Fi SoftAP.
 * pass_len == 0 -> Open AP (WIFI_AUTH_OPEN); pass_len >= 8 -> WPA2-PSK (CCMP).
 * Returns 0 on success, negative/nonzero esp_err_t on failure. */
int32_t  wifi_rt_init_ap(const uint8_t *ssid, uint32_t ssid_len,
                         const uint8_t *pass, uint32_t pass_len,
                         uint32_t channel);

/* Initialize hardware, RTOS scheduler, PHY calibration, and connect to an AP in STA mode.
 * Supports Open and WPA/WPA2-PSK routers. Returns 0 once associated. */
int32_t  wifi_rt_init_sta(const uint8_t *ssid, uint32_t ssid_len,
                          const uint8_t *pass, uint32_t pass_len);

/* Start open SoftAP with build-time BLOOD_WIFI_AP_SSID (default "BLOOD-ESP"). */
int32_t  wifi_rt_start_open_ap(uint32_t channel);

/* Start Wi-Fi according to build-time configuration (SoftAP by default, or STA if configured). */
int32_t  wifi_rt_start_configured(uint32_t ap_channel);

/* Trigger non-blocking STA reconnect if the upstream AP temporarily disconnects. */
void     wifi_rt_poll_reconnect(void);

/* Returns 1 if compiled for Wi-Fi STA mode, 0 for SoftAP mode. */
uint32_t wifi_rt_is_sta_mode(void);

/* Poll next raw 802.3 Ethernet frame received on active interface into dst[0..max_len].
 * Returns frame length in bytes, or 0 if RX ring is empty. */
uint32_t wifi_rt_poll_rx(uint8_t *dst, uint32_t max_len);

/* Transmit raw 802.3 Ethernet frame on active interface.
 * Returns 1 on success (enqueued to MAC), 0 on error / TX busy. */
uint32_t wifi_rt_send_tx(const uint8_t *frame, uint32_t len);

/* Read 6-byte active interface MAC address into mac6[0..5]. */
void     wifi_rt_get_mac(uint8_t *mac6);

/* Query link status: bit 0 = link up, bit 1 = STA mode, bits 8..15 = station count. */
uint32_t wifi_rt_status(void);

/* Query free bytes remaining in Wi-Fi blob heap (Blood itself uses 0 heap!). */
uint32_t wifi_rt_free_heap(void);

/* Query minimum free Wi-Fi heap bytes ever observed since boot. */
uint32_t wifi_rt_min_free_heap(void);

/* Query configured main-stack reservation (`_stack_top - _wifi_heap_end`) in bytes. */
uint32_t wifi_rt_main_stack_size(void);

/* Scan 0xA5A5A5A5 boot paint from `_wifi_heap_end` upward to measure runtime peak main-stack usage. */
uint32_t wifi_rt_main_stack_high_water(void);

/* Monotonic milliseconds since boot (driven by 16 MHz SYSTIMER). */
uint64_t wifi_rt_now_ms(void);

/* Cooperative yield / short sleep (ms == 0 yields immediately, >0 delays ms). */
void     wifi_rt_yield(uint32_t delay_ms);

/* Debug & Blood heap telemetry counters */
uint32_t wifi_rt_rx_drops(void);
uint32_t wifi_rt_tx_count(void);
uint32_t wifi_rt_rx_count(void);
uint32_t wifi_rt_blood_heap_allocs(void);
uint32_t wifi_rt_blood_heap_bytes(void);

/* Crash-safe, power-loss-safe double-buffered QSPI Flash persistence (Slot A/B @ 0x3E0000) */
int32_t  wifi_flash_save(const uint8_t *data, uint32_t len);
int32_t  wifi_flash_load(uint8_t *dst, uint32_t max_len);
int32_t  wifi_flash_erase(void);
int32_t  esp_flash_save(const uint8_t *data, uint32_t len);
int32_t  esp_flash_load(uint8_t *dst, uint32_t max_len);
int32_t  esp_flash_erase(void);
int32_t  wifi_rt_flash_save(const uint8_t *data, uint32_t len);
int32_t  wifi_rt_flash_load(uint8_t *dst, uint32_t max_len);
int32_t  wifi_rt_flash_erase(void);
int32_t  blood_flash_save(const uint8_t *data, uint32_t len);
int32_t  blood_flash_load(uint8_t *dst, uint32_t max_len);
int32_t  blood_flash_erase(void);

/* LTO-inlinable ESP32-C6 hardware intrinsics (parity with compiler/rt/esp_rt.h) */
uint32_t esp_mmio_read32(uint32_t addr);
void     esp_mmio_write32(uint32_t addr, uint32_t val);
uint16_t esp_mmio_read16(uint32_t addr);
void     esp_mmio_write16(uint32_t addr, uint16_t val);
uint8_t  esp_mmio_read8(uint32_t addr);
void     esp_mmio_write8(uint32_t addr, uint8_t val);
uint32_t esp_read_cycles(void);
void     esp_reset_cycles(void);
uint64_t esp_systimer_ticks(void);
uint32_t esp_systimer_ticks_lo(void);
void     esp_fence(void);
void     esp_fence_i(void);
void     esp_wfi(void);
void     esp_icache_invalidate(void);
void     esp_delay_us(uint32_t us);
uint32_t esp_cpu_freq_mhz(void);
uint32_t esp_black_box_u32(uint32_t v);
uint64_t esp_black_box_u64(uint64_t v);
void     esp_compiler_barrier(void);
void     esp_uart_putc(uint8_t ch);
void     esp_uart_flush(void);
void     esp_uart_write(const uint8_t *ptr, uint32_t len);
void     esp_uart_puts(const char *s);
void     esp_uart_print_u32(uint32_t val);
void     esp_uart_print_hex32(uint32_t val);

/* Internal RTOS/hardware hooks shared across wifi_rt */
void     rtos_init_early(void);
void     rtos_start_scheduler(void);
uint32_t rtos_crit_enter(void);
void     rtos_crit_exit(uint32_t saved);
void     rtos_yield_now(void);
void     rtos_yield_from_isr(void);
void     rtos_delay_ms(uint32_t ms);
uint64_t rtos_now_us(void);
uint32_t rtos_now_ms32(void);
bool     rtos_in_isr(void);
void     rtos_register_cpu_isr(uint32_t cpu_int, void (*fn)(void *), void *arg);
void     rtos_on_systimer_tick(void);

void    *rtos_malloc(size_t size);
void    *rtos_malloc_aligned(size_t size, size_t align);
void    *rtos_calloc(size_t n, size_t size);
void    *rtos_realloc(void *ptr, size_t size);
void     rtos_free(void *ptr);
uint32_t rtos_free_heap_bytes(void);

void     wifi_hw_early_init(void);
void     wifi_hw_modem_reset(void);
void     wifi_hw_clock_enable(void);
void     wifi_hw_clock_disable(void);
void     wifi_hw_phy_enable(void);
void     wifi_hw_phy_disable(void);
uint32_t wifi_hw_random32(void);
int      wifi_hw_read_mac(uint8_t *mac, unsigned int type);

void     wifi_rt_on_event(int32_t event_id, const void *event_data, size_t event_data_size);

#ifdef __cplusplus
}
#endif

#endif /* BLOOD_ESP_WIFI_RT_H */
