/* Remote ID receiver for the ESP32-S3, used by Pi SkyHarbor Pro and Pi SkyHarbor Feeder. GPL v3.

   Listens for drones' Remote ID broadcasts and passes them, undecoded, to the Pi over USB. skyharbor_pro/remoteid.py
   does the decoding. It only listens: Wi-Fi has no mode set (no station, no access point), and Bluetooth scans
   passively, so it never asks a device for more.

   One line per broadcast:        RID1,<B|L|W>,<address>,<dBm>,<hex>
     B  Bluetooth 4 legacy advertising data      L  Bluetooth 5 extended / long range advertising data
     W  the whole 802.11 frame (beacon or NAN action)
   A heartbeat every 5 seconds:   RIDHB,1,<firmware version>,<seconds up>,<Wi-Fi count>,<Bluetooth count>,<dropped>  */
#include <stdio.h>
#include <string.h>

#include "driver/usb_serial_jtag.h"
#include "esp_event.h"
#include "esp_timer.h"
#include "esp_wifi.h"
#include "freertos/FreeRTOS.h"
#include "freertos/queue.h"
#include "freertos/task.h"
#include "host/ble_hs.h"
#include "nimble/nimble_port.h"
#include "nimble/nimble_port_freertos.h"
#include "nvs_flash.h"

#define FW_VERSION "1.0.0"
#define WIFI_CHANNEL 6      /* the Remote ID channel on 2.4 GHz */
#define MAX_DATA 512

typedef struct {
    char kind;
    uint8_t mac[6];         /* in the order it's written */
    int8_t rssi;
    uint16_t len;
    uint8_t data[MAX_DATA];
} heard_t;

static QueueHandle_t queue;
static volatile uint32_t n_wifi, n_ble, n_dropped;

static void pass_on(const heard_t *h)
{
    if (xQueueSend(queue, h, 0) != pdTRUE) {
        n_dropped++;
    }
}

/* ---------------------------------------------------------------- Wi-Fi */
static bool is_remote_id_frame(const uint8_t *f, int len)
{
    if (f[0] == 0x80) {                     /* beacon with the ASD-STAN vendor element */
        for (int i = 36; i + 6 <= len; i += 2 + f[i + 1]) {
            if (f[i] == 221 && f[i + 2] == 0xFA && f[i + 3] == 0x0B && f[i + 4] == 0xBC && f[i + 5] == 0x0D) {
                return true;
            }
        }
        return false;
    }
    static const uint8_t nan[6] = {0x04, 0x09, 0x50, 0x6F, 0x9A, 0x13};
    static const uint8_t service[6] = {0x88, 0x69, 0x19, 0x9D, 0x92, 0x09};
    if (f[0] != 0xD0 || len < 42 || memcmp(f + 24, nan, sizeof(nan)) != 0) {
        return false;
    }
    for (int i = 30; i + 9 <= len; i += 3 + (f[i + 1] | f[i + 2] << 8)) {
        if (f[i] == 3 && memcmp(f + i + 3, service, sizeof(service)) == 0) {
            return true;
        }
    }
    return false;
}

static void on_wifi(void *buf, wifi_promiscuous_pkt_type_t type)
{
    const wifi_promiscuous_pkt_t *p = buf;
    int len = (int)p->rx_ctrl.sig_len - 4;  /* without the checksum */
    if (type != WIFI_PKT_MGMT || len < 24 || !is_remote_id_frame(p->payload, len)) {
        return;
    }
    if (len > MAX_DATA) {
        n_dropped++;
        return;
    }
    static heard_t h;                       /* only the Wi-Fi task calls this */
    h.kind = 'W';
    h.rssi = p->rx_ctrl.rssi;
    h.len = len;
    memcpy(h.mac, p->payload + 10, 6);
    memcpy(h.data, p->payload, len);
    n_wifi++;
    pass_on(&h);
}

static void start_wifi(void)
{
    wifi_init_config_t cfg = WIFI_INIT_CONFIG_DEFAULT();
    ESP_ERROR_CHECK(esp_wifi_init(&cfg));
    ESP_ERROR_CHECK(esp_wifi_set_storage(WIFI_STORAGE_RAM));
    ESP_ERROR_CHECK(esp_wifi_set_mode(WIFI_MODE_NULL));
    ESP_ERROR_CHECK(esp_wifi_start());
    const wifi_promiscuous_filter_t only = {.filter_mask = WIFI_PROMIS_FILTER_MASK_MGMT};
    ESP_ERROR_CHECK(esp_wifi_set_promiscuous_filter(&only));
    ESP_ERROR_CHECK(esp_wifi_set_promiscuous_rx_cb(on_wifi));
    ESP_ERROR_CHECK(esp_wifi_set_promiscuous(true));
    ESP_ERROR_CHECK(esp_wifi_set_channel(WIFI_CHANNEL, WIFI_SECOND_CHAN_NONE));
}

/* ---------------------------------------------------------------- Bluetooth */
static bool is_remote_id_ad(const uint8_t *d, int len)
{
    for (int i = 0; i + 1 < len && d[i]; i += 1 + d[i]) {
        if (d[i] >= 5 && i + 5 <= len && d[i + 1] == 0x16 && d[i + 2] == 0xFA && d[i + 3] == 0xFF && d[i + 4] == 0x0D) {
            return true;
        }
    }
    return false;
}

static void scan(void);

static int on_ble(struct ble_gap_event *ev, void *arg)
{
    static heard_t h;                       /* only the Bluetooth host task calls this */
    static ble_addr_t from;
    static bool joining;

    if (ev->type == BLE_GAP_EVENT_DISC_COMPLETE) {
        scan();
        return 0;
    }
    if (ev->type != BLE_GAP_EVENT_EXT_DISC) {
        return 0;
    }
    const struct ble_gap_ext_disc_desc *d = &ev->ext_disc;

    /* Long advertisements arrive in pieces. Join the pieces from one address, and start over if another cuts in. */
    if (!joining || ble_addr_cmp(&from, &d->addr) != 0) {
        h.len = 0;
        from = d->addr;
    }
    joining = false;
    if (h.len + d->length_data > MAX_DATA || d->data_status == BLE_GAP_EXT_ADV_DATA_STATUS_TRUNCATED) {
        h.len = 0;
        return 0;
    }
    memcpy(h.data + h.len, d->data, d->length_data);
    h.len += d->length_data;
    if (d->data_status == BLE_GAP_EXT_ADV_DATA_STATUS_INCOMPLETE) {
        joining = true;
        return 0;
    }
    if (is_remote_id_ad(h.data, h.len)) {
        h.kind = d->props & BLE_HCI_ADV_LEGACY_MASK ? 'B' : 'L';
        h.rssi = d->rssi;
        for (int i = 0; i < 6; i++) {
            h.mac[i] = d->addr.val[5 - i];
        }
        n_ble++;
        pass_on(&h);
    }
    h.len = 0;
    return 0;
}

static void scan(void)
{
    /* 30% of the time each on 1M PHY (Bluetooth 4) and coded PHY (long range), leaving the rest of the shared radio
       to Wi-Fi. Units of 0.625 ms: 30 ms in every 100. */
    const struct ble_gap_ext_disc_params p = {.itvl = 160, .window = 48, .passive = 1};
    ble_gap_ext_disc(BLE_OWN_ADDR_PUBLIC, 0, 0, 0, BLE_HCI_SCAN_FILT_NO_WL, 0, &p, &p, on_ble, NULL);
}

static void ble_host(void *arg)
{
    nimble_port_run();
    nimble_port_freertos_deinit();
}

/* ---------------------------------------------------------------- USB */
static void send_line(char *line, int len)
{
    /* If nothing on the Pi is reading, give up quickly rather than block. The newline first ends any cut-off line. */
    static bool cut;
    if (cut) {
        cut = usb_serial_jtag_write_bytes("\n", 1, pdMS_TO_TICKS(20)) != 1;
    }
    if (cut || usb_serial_jtag_write_bytes(line, len, pdMS_TO_TICKS(100)) != len) {
        cut = true;
        n_dropped++;
    }
}

static void writer(void *arg)
{
    static heard_t h;
    static char line[MAX_DATA * 2 + 64];
    static const char hex[] = "0123456789abcdef";
    int64_t beat = 0;
    for (;;) {
        if (xQueueReceive(queue, &h, pdMS_TO_TICKS(500)) == pdTRUE) {
            int n = snprintf(line, 64, "RID1,%c,%02X:%02X:%02X:%02X:%02X:%02X,%d,", h.kind, h.mac[0], h.mac[1], h.mac[2], h.mac[3],
                             h.mac[4], h.mac[5], h.rssi);
            for (int i = 0; i < h.len; i++) {
                line[n++] = hex[h.data[i] >> 4];
                line[n++] = hex[h.data[i] & 15];
            }
            line[n++] = '\n';
            send_line(line, n);
        }
        int64_t now = esp_timer_get_time() / 1000000;
        if (now >= beat) {
            beat = now + 5;
            int n = snprintf(line, sizeof(line), "RIDHB,1," FW_VERSION ",%lld,%lu,%lu,%lu\n", (long long)now, (unsigned long)n_wifi,
                             (unsigned long)n_ble, (unsigned long)n_dropped);
            send_line(line, n);
        }
    }
}

void app_main(void)
{
    esp_err_t err = nvs_flash_init();
    if (err == ESP_ERR_NVS_NO_FREE_PAGES || err == ESP_ERR_NVS_NEW_VERSION_FOUND) {
        ESP_ERROR_CHECK(nvs_flash_erase());
        err = nvs_flash_init();
    }
    ESP_ERROR_CHECK(err);
    ESP_ERROR_CHECK(esp_event_loop_create_default());

    usb_serial_jtag_driver_config_t usb = {.tx_buffer_size = 4096, .rx_buffer_size = 256};
    ESP_ERROR_CHECK(usb_serial_jtag_driver_install(&usb));
    queue = xQueueCreate(32, sizeof(heard_t));
    configASSERT(queue);
    xTaskCreate(writer, "writer", 4096, NULL, 5, NULL);

    start_wifi();
    ESP_ERROR_CHECK(nimble_port_init());
    ble_hs_cfg.sync_cb = scan;
    nimble_port_freertos_init(ble_host);
}
