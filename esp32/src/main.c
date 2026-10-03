// WiFi-to-inverter bridge. The ESP32-S3 is USB host for the inverter's HID
// port, records its own history to flash, and exposes a small HTTP API.
// Display parsing stays on the laptop/Pi.
#include <ctype.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/time.h>
#include <time.h>

#include "esp_event.h"
#include "esp_http_server.h"
#include "esp_log.h"
#include "esp_netif.h"
#include "esp_netif_sntp.h"
#include "esp_ota_ops.h"
#include "esp_partition.h"
#include "esp_system.h"
#include "esp_timer.h"
#include "esp_wifi.h"
#include "freertos/FreeRTOS.h"
#include "freertos/queue.h"
#include "freertos/semphr.h"
#include "freertos/task.h"
#include "mdns.h"
#include "nvs.h"
#include "nvs_flash.h"
#include "usb/hid_host.h"
#include "usb/usb_host.h"

#include "bridge_secrets.h"
#include "wifi_secrets.h"

#define FW_VERSION "2.0.1"
#define HOSTNAME "inverter"
#define REPLY_MAX 512
#define QUERY_TIMEOUT_MS 2000
#define SAMPLE_INTERVAL_S 10
#define VALIDATE_AFTER_S 30
#define ROLLBACK_AFTER_S 300

#define HIST_SECTOR 4096
#define HIST_REC 32
#define HIST_PER_SECTOR (HIST_SECTOR / HIST_REC)
#define HIST_EMPTY 0xFFFFFFFFu

static const char *TAG = "bridge";

static SemaphoreHandle_t s_query_lock;  // one inverter transaction at a time
static SemaphoreHandle_t s_rx_lock;     // guards s_rx / s_rx_len
static SemaphoreHandle_t s_hist_lock;   // guards the flash ring buffer
static QueueHandle_t s_connect_q;
static uint8_t s_rx[REPLY_MAX];
static size_t s_rx_len;
static volatile hid_host_device_handle_t s_dev;
static volatile bool s_have_ip;
static uint32_t s_ok, s_fail, s_samples_ok, s_samples_failed, s_boot;
static uint8_t s_last_wifi_reason;

// ---------------------------------------------------------------- protocol
static uint16_t crc16_xmodem(const uint8_t *d, size_t n)
{
    uint16_t crc = 0;
    while (n--) {
        crc ^= (uint16_t)(*d++) << 8;
        for (int i = 0; i < 8; i++)
            crc = (crc & 0x8000) ? (crc << 1) ^ 0x1021 : crc << 1;
    }
    return crc;
}

static uint8_t crc_fixup(uint8_t b)
{
    // these would be read as '(' CR LF by the inverter's parser
    return (b == 0x28 || b == 0x0D || b == 0x0A) ? b + 1 : b;
}

// reply includes the trailing CR; its CRC covers everything from '(' on
static bool reply_valid(const uint8_t *r, size_t len)
{
    if (len < 4 || r[0] != '(')
        return false;
    size_t f = len - 1;
    uint16_t c = crc16_xmodem(r, f - 2);
    return crc_fixup(c >> 8) == r[f - 2] && crc_fixup(c & 0xFF) == r[f - 1];
}

static esp_err_t inverter_query(const char *cmd, uint8_t *out, size_t *out_len)
{
    hid_host_device_handle_t dev = s_dev;
    if (!dev)
        return ESP_ERR_NOT_FOUND;

    uint8_t frame[48];
    size_t n = strlen(cmd);
    memcpy(frame, cmd, n);
    uint16_t c = crc16_xmodem(frame, n);
    frame[n++] = crc_fixup(c >> 8);
    frame[n++] = crc_fixup(c & 0xFF);
    frame[n++] = '\r';

    xSemaphoreTake(s_rx_lock, portMAX_DELAY);
    s_rx_len = 0;
    xSemaphoreGive(s_rx_lock);

    // 0665:5161 takes commands as 8-byte SET_REPORT(output, id 0) control
    // transfers and answers on its interrupt IN endpoint
    for (size_t i = 0; i < n; i += 8) {
        uint8_t chunk[8] = {0};
        memcpy(chunk, frame + i, (n - i) < 8 ? (n - i) : 8);
        esp_err_t err = hid_class_request_set_report(dev, HID_REPORT_TYPE_OUTPUT, 0, chunk, 8);
        if (err != ESP_OK) {
            // the first control transfer after enumeration sometimes fails once
            vTaskDelay(pdMS_TO_TICKS(50));
            err = hid_class_request_set_report(dev, HID_REPORT_TYPE_OUTPUT, 0, chunk, 8);
        }
        if (err != ESP_OK)
            return err;
    }

    int64_t deadline = esp_timer_get_time() + QUERY_TIMEOUT_MS * 1000LL;
    while (esp_timer_get_time() < deadline) {
        xSemaphoreTake(s_rx_lock, portMAX_DELAY);
        uint8_t *cr = memchr(s_rx, '\r', s_rx_len);
        if (cr) {
            *out_len = cr - s_rx + 1;
            memcpy(out, s_rx, *out_len);
            xSemaphoreGive(s_rx_lock);
            return ESP_OK;
        }
        xSemaphoreGive(s_rx_lock);
        vTaskDelay(pdMS_TO_TICKS(10));
    }
    return ESP_ERR_TIMEOUT;
}

// ---------------------------------------------------------------- history
// Fixed 32-byte records in a ring over the "history" partition. The seq field
// is written last, so a record torn by a power cut never looks valid.
typedef struct __attribute__((packed)) {
    uint32_t seq;
    uint32_t unix_time;  // 0 until the clock is set
    uint32_t uptime_s;
    uint8_t boot;
    char mode;
    uint16_t grid_v10;
    uint16_t load_w;
    uint16_t load_va;
    uint16_t batt_v100;
    uint8_t soc;
    uint8_t charge_a;
    uint8_t discharge_a;
    int8_t temp_c;
    uint16_t pv_v10;
    uint16_t pv_a10;
    uint16_t pv_w;
} hist_rec_t;
_Static_assert(sizeof(hist_rec_t) == HIST_REC, "history record must be 32 bytes");

static const esp_partition_t *s_hist_part;
static uint32_t s_hist_slots, s_hist_head, s_hist_next_seq;
static volatile bool s_hist_ready;

static void hist_read(uint32_t slot, hist_rec_t *r)
{
    esp_partition_read(s_hist_part, (size_t)slot * HIST_REC, r, HIST_REC);
}

static bool slot_blank(const hist_rec_t *r)
{
    const uint8_t *b = (const uint8_t *)r;
    for (int i = 0; i < HIST_REC; i++)
        if (b[i] != 0xFF)
            return false;
    return true;
}

static void hist_init(void)
{
    s_hist_part = esp_partition_find_first(ESP_PARTITION_TYPE_DATA, 0x40, "history");
    if (!s_hist_part) {
        ESP_LOGE(TAG, "no history partition");
        return;
    }
    s_hist_slots = s_hist_part->size / HIST_REC;
    uint32_t sectors = s_hist_part->size / HIST_SECTOR;

    // the area may hold leftovers from whatever was flashed before
    nvs_handle_t nvs;
    uint8_t formatted = 0;
    nvs_open("bridge", NVS_READWRITE, &nvs);
    nvs_get_u8(nvs, "hist_fmt", &formatted);
    if (formatted != 1) {
        ESP_LOGW(TAG, "erasing history area, one time only (about a minute)");
        esp_partition_erase_range(s_hist_part, 0, s_hist_part->size);
        nvs_set_u8(nvs, "hist_fmt", 1);
        nvs_commit(nvs);
    }
    nvs_close(nvs);

    // the newest sector is the one whose first record has the highest seq
    uint32_t best_seq = 0, best_sector = 0;
    bool any = false;
    for (uint32_t s = 0; s < sectors; s++) {
        uint32_t seq;
        esp_partition_read(s_hist_part, (size_t)s * HIST_SECTOR, &seq, 4);
        if (seq != HIST_EMPTY && (!any || seq > best_seq)) {
            best_seq = seq;
            best_sector = s;
            any = true;
        }
    }
    if (!any) {
        s_hist_head = 0;
        s_hist_next_seq = 1;
    } else {
        uint32_t last_slot = best_sector * HIST_PER_SECTOR, last_seq = best_seq;
        for (uint32_t i = 1; i < HIST_PER_SECTOR; i++) {
            hist_rec_t r;
            hist_read(best_sector * HIST_PER_SECTOR + i, &r);
            if (r.seq != HIST_EMPTY && r.seq > last_seq) {
                last_seq = r.seq;
                last_slot = best_sector * HIST_PER_SECTOR + i;
            }
        }
        s_hist_head = (last_slot + 1) % s_hist_slots;
        s_hist_next_seq = last_seq + 1;
    }
    s_hist_ready = true;
    ESP_LOGI(TAG, "history ready: %lu slots, next record #%lu", (unsigned long)s_hist_slots,
             (unsigned long)s_hist_next_seq);
}

static void hist_append(hist_rec_t *r)
{
    xSemaphoreTake(s_hist_lock, portMAX_DELAY);
    for (int tries = 0; tries <= HIST_PER_SECTOR; tries++) {
        uint32_t slot = s_hist_head;
        if (slot % HIST_PER_SECTOR == 0)
            esp_partition_erase_range(s_hist_part, (size_t)slot * HIST_REC, HIST_SECTOR);
        hist_rec_t cur;
        hist_read(slot, &cur);
        s_hist_head = (slot + 1) % s_hist_slots;
        if (!slot_blank(&cur))
            continue;  // half-written by a power cut; leave it and move on
        uint32_t seq = s_hist_next_seq++;
        esp_partition_write(s_hist_part, (size_t)slot * HIST_REC + 4, (uint8_t *)r + 4, HIST_REC - 4);
        esp_partition_write(s_hist_part, (size_t)slot * HIST_REC, &seq, 4);
        break;
    }
    xSemaphoreGive(s_hist_lock);
}

static bool parse_qpigs(const uint8_t *r, size_t len, hist_rec_t *rec)
{
    char body[REPLY_MAX];
    size_t n = len - 4;  // drop '(' , CRC and CR
    memcpy(body, r + 1, n);
    body[n] = 0;
    char *f[32], *save;
    int nf = 0;
    for (char *t = strtok_r(body, " ", &save); t && nf < 32; t = strtok_r(NULL, " ", &save))
        f[nf++] = t;
    if (nf < 20)
        return false;
    rec->grid_v10 = (uint16_t)(atof(f[0]) * 10 + 0.5);
    rec->load_va = atoi(f[4]);
    rec->load_w = atoi(f[5]);
    rec->batt_v100 = (uint16_t)(atof(f[8]) * 100 + 0.5);
    rec->charge_a = atoi(f[9]);
    rec->soc = atoi(f[10]);
    rec->temp_c = atoi(f[11]);
    rec->pv_a10 = (uint16_t)(atof(f[12]) * 10 + 0.5);
    rec->pv_v10 = (uint16_t)(atof(f[13]) * 10 + 0.5);
    rec->discharge_a = atoi(f[15]);
    rec->pv_w = atoi(f[19]);
    return true;
}

static void sampler_task(void *arg)
{
    hist_init();
    static uint8_t reply[REPLY_MAX];
    TickType_t last = xTaskGetTickCount();
    while (true) {
        vTaskDelayUntil(&last, pdMS_TO_TICKS(SAMPLE_INTERVAL_S * 1000));
        if (!s_hist_ready || !s_dev)
            continue;

        hist_rec_t rec;
        memset(&rec, 0, sizeof rec);
        size_t len = 0;
        xSemaphoreTake(s_query_lock, portMAX_DELAY);
        bool ok = inverter_query("QPIGS", reply, &len) == ESP_OK && reply_valid(reply, len) &&
                  parse_qpigs(reply, len, &rec);
        rec.mode = '?';
        if (ok && inverter_query("QMOD", reply, &len) == ESP_OK && reply_valid(reply, len) && len >= 5)
            rec.mode = reply[1];
        xSemaphoreGive(s_query_lock);
        if (!ok) {
            s_samples_failed++;
            continue;
        }
        time_t now = time(NULL);
        rec.unix_time = now > 1700000000 ? (uint32_t)now : 0;
        rec.uptime_s = esp_timer_get_time() / 1000000;
        rec.boot = s_boot & 0xFF;
        hist_append(&rec);
        s_samples_ok++;
    }
}

// ---------------------------------------------------------------- USB host
static void usb_lib_task(void *arg)
{
    const usb_host_config_t cfg = {.skip_phy_setup = false, .intr_flags = ESP_INTR_FLAG_LEVEL1};
    ESP_ERROR_CHECK(usb_host_install(&cfg));
    xTaskNotifyGive((TaskHandle_t)arg);
    while (true) {
        uint32_t flags;
        usb_host_lib_handle_events(portMAX_DELAY, &flags);
        if (flags & USB_HOST_LIB_EVENT_FLAGS_NO_CLIENTS)
            usb_host_device_free_all();
    }
}

static void hid_iface_cb(hid_host_device_handle_t dev, const hid_host_interface_event_t event, void *arg)
{
    switch (event) {
    case HID_HOST_INTERFACE_EVENT_INPUT_REPORT: {
        uint8_t buf[64];
        size_t n = 0;
        if (hid_host_device_get_raw_input_report_data(dev, buf, sizeof buf, &n) == ESP_OK && n) {
            xSemaphoreTake(s_rx_lock, portMAX_DELAY);
            if (n > REPLY_MAX - s_rx_len)
                n = REPLY_MAX - s_rx_len;
            memcpy(s_rx + s_rx_len, buf, n);
            s_rx_len += n;
            xSemaphoreGive(s_rx_lock);
        }
        break;
    }
    case HID_HOST_INTERFACE_EVENT_DISCONNECTED:
        ESP_LOGW(TAG, "inverter unplugged");
        s_dev = NULL;
        hid_host_device_close(dev);
        break;
    case HID_HOST_INTERFACE_EVENT_TRANSFER_ERROR:
        ESP_LOGW(TAG, "USB transfer error");
        break;
    default:
        break;
    }
}

static void hid_driver_cb(hid_host_device_handle_t dev, const hid_host_driver_event_t event, void *arg)
{
    // runs in the driver's task; opening the device has to happen elsewhere
    if (event == HID_HOST_DRIVER_EVENT_CONNECTED)
        xQueueSend(s_connect_q, &dev, 0);
}

static void hid_open_task(void *arg)
{
    hid_host_device_handle_t dev;
    while (true) {
        if (!xQueueReceive(s_connect_q, &dev, portMAX_DELAY))
            continue;
        hid_host_dev_params_t p;
        hid_host_device_get_params(dev, &p);
        const hid_host_device_config_t cfg = {.callback = hid_iface_cb, .callback_arg = NULL};
        if (hid_host_device_open(dev, &cfg) != ESP_OK)
            continue;
        if (hid_host_device_start(dev) != ESP_OK) {
            hid_host_device_close(dev);
            continue;
        }
        s_dev = dev;
        ESP_LOGI(TAG, "inverter connected (usb addr %d, iface %d)", p.addr, p.iface_num);
    }
}

// ---------------------------------------------------------------- HTTP
static esp_err_t send_json(httpd_req_t *req, const char *json)
{
    httpd_resp_set_type(req, "application/json");
    return httpd_resp_sendstr(req, json);
}

static esp_err_t send_error(httpd_req_t *req, const char *status, const char *json)
{
    httpd_resp_set_status(req, status);
    return send_json(req, json);
}

static bool authorized(httpd_req_t *req)
{
    char tok[80];
    if (httpd_req_get_hdr_value_str(req, "X-Token", tok, sizeof tok) != ESP_OK)
        return false;
    // compare every byte so response timing doesn't leak how much matched
    const char *want = BRIDGE_TOKEN;
    size_t n = strlen(want);
    if (strlen(tok) != n)
        return false;
    uint8_t diff = 0;
    for (size_t i = 0; i < n; i++)
        diff |= tok[i] ^ want[i];
    return diff == 0;
}

static bool get_param(httpd_req_t *req, const char *key, char *out, size_t size)
{
    char query[96];
    return httpd_req_get_url_query_str(req, query, sizeof query) == ESP_OK &&
           httpd_query_key_value(query, key, out, size) == ESP_OK;
}

static esp_err_t run_command(httpd_req_t *req, const char *cmd)
{
    static uint8_t reply[REPLY_MAX];
    static char body[REPLY_MAX * 2 + 128];
    size_t len = 0;

    xSemaphoreTake(s_query_lock, portMAX_DELAY);
    esp_err_t err = inverter_query(cmd, reply, &len);
    xSemaphoreGive(s_query_lock);

    if (err == ESP_OK) {
        s_ok++;
        int o = snprintf(body, sizeof body, "{\"ok\":true,\"cmd\":\"%s\",\"hex\":\"", cmd);
        for (size_t i = 0; i < len; i++)
            o += snprintf(body + o, sizeof body - o, "%02x", reply[i]);
        snprintf(body + o, sizeof body - o, "\"}");
    } else {
        s_fail++;
        const char *why = err == ESP_ERR_NOT_FOUND ? "no_device" : err == ESP_ERR_TIMEOUT ? "timeout" : "usb_error";
        snprintf(body, sizeof body, "{\"ok\":false,\"cmd\":\"%s\",\"error\":\"%s\"}", cmd, why);
    }
    return send_json(req, body);
}

static esp_err_t q_handler(httpd_req_t *req)
{
    char cmd[40];
    if (!get_param(req, "cmd", cmd, sizeof cmd))
        return send_error(req, "400 Bad Request", "{\"ok\":false,\"error\":\"missing cmd\"}");
    // queries only — every Voltronic command that changes a setting starts
    // with P, M, D or F; those go through /w instead
    bool valid = cmd[0] == 'Q';
    for (char *p = cmd; *p && valid; p++)
        valid = isalnum((unsigned char)*p);
    if (!valid)
        return send_error(req, "400 Bad Request", "{\"ok\":false,\"error\":\"only Q... query commands allowed\"}");
    return run_command(req, cmd);
}

// The only setting changes the bridge will pass on. Battery voltages and
// thresholds are deliberately absent: in BMS mode the BMS owns them.
static bool write_allowed(const char *c)
{
    size_t n = strlen(c);
    if (n == 5 && !strncmp(c, "POP0", 4) && c[4] >= '0' && c[4] <= '2')
        return true;  // output source priority
    if (n == 5 && !strncmp(c, "PCP0", 4) && c[4] >= '0' && c[4] <= '3')
        return true;  // charger source priority
    if (n == 15 && !strncmp(c, "DAT", 3)) {  // clock, DATyymmddhhmmss
        for (size_t i = 3; i < n; i++)
            if (!isdigit((unsigned char)c[i]))
                return false;
        return true;
    }
    return false;
}

static esp_err_t w_handler(httpd_req_t *req)
{
    if (!authorized(req))
        return send_error(req, "401 Unauthorized", "{\"ok\":false,\"error\":\"bad or missing token\"}");
    char cmd[24];
    if (!get_param(req, "cmd", cmd, sizeof cmd) || !write_allowed(cmd))
        return send_error(req, "400 Bad Request", "{\"ok\":false,\"error\":\"command not on the allowlist\"}");
    ESP_LOGW(TAG, "sending setting change: %s", cmd);
    return run_command(req, cmd);
}

static esp_err_t time_handler(httpd_req_t *req)
{
    if (!authorized(req))
        return send_error(req, "401 Unauthorized", "{\"ok\":false,\"error\":\"bad or missing token\"}");
    char v[16];
    if (!get_param(req, "unix", v, sizeof v))
        return send_error(req, "400 Bad Request", "{\"ok\":false,\"error\":\"missing unix\"}");
    struct timeval tv = {.tv_sec = strtoll(v, NULL, 10)};
    if (tv.tv_sec < 1700000000)
        return send_error(req, "400 Bad Request", "{\"ok\":false,\"error\":\"implausible time\"}");
    settimeofday(&tv, NULL);
    return send_json(req, "{\"ok\":true}");
}

static esp_err_t ota_handler(httpd_req_t *req)
{
    if (!authorized(req))
        return send_error(req, "401 Unauthorized", "{\"ok\":false,\"error\":\"bad or missing token\"}");
    const esp_partition_t *part = esp_ota_get_next_update_partition(NULL);
    esp_ota_handle_t ota;
    if (!part || esp_ota_begin(part, OTA_SIZE_UNKNOWN, &ota) != ESP_OK)
        return send_error(req, "500 Internal Server Error", "{\"ok\":false,\"error\":\"ota begin failed\"}");

    char *buf = malloc(4096);
    int remaining = req->content_len;
    ESP_LOGW(TAG, "receiving firmware update, %d bytes", remaining);
    while (remaining > 0) {
        int n = httpd_req_recv(req, buf, remaining < 4096 ? remaining : 4096);
        if (n == HTTPD_SOCK_ERR_TIMEOUT)
            continue;
        if (n <= 0 || esp_ota_write(ota, buf, n) != ESP_OK) {
            free(buf);
            esp_ota_abort(ota);
            return send_error(req, "500 Internal Server Error", "{\"ok\":false,\"error\":\"upload failed\"}");
        }
        remaining -= n;
    }
    free(buf);
    // esp_ota_end checks the image is complete and well-formed before we boot it
    if (esp_ota_end(ota) != ESP_OK || esp_ota_set_boot_partition(part) != ESP_OK)
        return send_error(req, "400 Bad Request", "{\"ok\":false,\"error\":\"image rejected\"}");
    send_json(req, "{\"ok\":true,\"rebooting\":true}");
    vTaskDelay(pdMS_TO_TICKS(500));
    esp_restart();
    return ESP_OK;
}

static esp_err_t history_handler(httpd_req_t *req)
{
    char v[16];
    uint32_t since = get_param(req, "since", v, sizeof v) ? strtoul(v, NULL, 10) : 0;
    uint32_t limit = get_param(req, "limit", v, sizeof v) ? strtoul(v, NULL, 10) : 500;
    if (limit == 0 || limit > 2000)
        limit = 2000;
    if (!s_hist_ready)
        return send_error(req, "503 Service Unavailable", "{\"ok\":false,\"error\":\"history not ready\"}");

    httpd_resp_set_type(req, "text/csv");
    httpd_resp_sendstr_chunk(req, "seq,unix,uptime,boot,mode,grid_v10,load_w,load_va,batt_v100,soc,"
                                  "charge_a,discharge_a,temp_c,pv_v10,pv_a10,pv_w\n");

    xSemaphoreTake(s_hist_lock, portMAX_DELAY);
    uint32_t sectors = s_hist_slots / HIST_PER_SECTOR;
    uint32_t head_sec = s_hist_head / HIST_PER_SECTOR;
    // the head's sector is only the oldest when we're about to erase it
    uint32_t oldest = (s_hist_head % HIST_PER_SECTOR == 0) ? head_sec : (head_sec + 1) % sectors;

    // skip ahead to just before the first sector that's newer than `since`
    uint32_t start_k = sectors - 1;
    for (uint32_t k = 0; k < sectors; k++) {
        uint32_t seq;
        esp_partition_read(s_hist_part, (size_t)((oldest + k) % sectors) * HIST_SECTOR, &seq, 4);
        if (seq != HIST_EMPTY && seq > since) {
            start_k = k ? k - 1 : 0;
            break;
        }
    }

    static hist_rec_t recs[16];
    static char line[160];
    uint32_t sent = 0;
    for (uint32_t k = start_k; k < sectors && sent < limit; k++) {
        uint32_t sec = (oldest + k) % sectors;
        for (uint32_t i = 0; i < HIST_PER_SECTOR && sent < limit; i += 16) {
            esp_partition_read(s_hist_part, (size_t)sec * HIST_SECTOR + i * HIST_REC, recs, sizeof recs);
            for (int j = 0; j < 16 && sent < limit; j++) {
                hist_rec_t *r = &recs[j];
                if (r->seq == HIST_EMPTY || r->seq <= since)
                    continue;
                int n = snprintf(line, sizeof line, "%lu,%lu,%lu,%u,%c,%u,%u,%u,%u,%u,%u,%u,%d,%u,%u,%u\n",
                                 (unsigned long)r->seq, (unsigned long)r->unix_time, (unsigned long)r->uptime_s,
                                 r->boot, r->mode, r->grid_v10, r->load_w, r->load_va, r->batt_v100, r->soc,
                                 r->charge_a, r->discharge_a, r->temp_c, r->pv_v10, r->pv_a10, r->pv_w);
                httpd_resp_send_chunk(req, line, n);
                sent++;
            }
        }
    }
    xSemaphoreGive(s_hist_lock);
    return httpd_resp_send_chunk(req, NULL, 0);
}

static esp_err_t status_handler(httpd_req_t *req)
{
    wifi_ap_record_t ap = {0};
    esp_wifi_sta_get_ap_info(&ap);
    const esp_partition_t *run = esp_ota_get_running_partition();
    time_t now = time(NULL);
    char body[512];
    snprintf(body, sizeof body,
             "{\"version\":\"%s\",\"partition\":\"%s\",\"boot\":%lu,\"uptime_s\":%lld,"
             "\"usb_connected\":%s,\"wifi_rssi\":%d,\"last_wifi_error\":%u,"
             "\"time_synced\":%s,\"unix_time\":%lld,\"free_heap\":%lu,"
             "\"queries_ok\":%lu,\"queries_failed\":%lu,"
             "\"history_ready\":%s,\"history_next_seq\":%lu,\"history_slots\":%lu,"
             "\"samples_ok\":%lu,\"samples_failed\":%lu,\"sample_interval_s\":%d}",
             FW_VERSION, run ? run->label : "?", (unsigned long)s_boot, esp_timer_get_time() / 1000000,
             s_dev ? "true" : "false", ap.rssi, s_last_wifi_reason, now > 1700000000 ? "true" : "false",
             (long long)now, (unsigned long)esp_get_free_heap_size(), (unsigned long)s_ok, (unsigned long)s_fail,
             s_hist_ready ? "true" : "false", (unsigned long)s_hist_next_seq, (unsigned long)s_hist_slots,
             (unsigned long)s_samples_ok, (unsigned long)s_samples_failed, SAMPLE_INTERVAL_S);
    return send_json(req, body);
}

static void http_start(void)
{
    httpd_config_t cfg = HTTPD_DEFAULT_CONFIG();
    cfg.stack_size = 8192;
    cfg.lru_purge_enable = true;
    httpd_handle_t srv;
    ESP_ERROR_CHECK(httpd_start(&srv, &cfg));
    const httpd_uri_t routes[] = {
        {.uri = "/q", .method = HTTP_GET, .handler = q_handler},
        {.uri = "/status", .method = HTTP_GET, .handler = status_handler},
        {.uri = "/history", .method = HTTP_GET, .handler = history_handler},
        {.uri = "/w", .method = HTTP_POST, .handler = w_handler},
        {.uri = "/time", .method = HTTP_POST, .handler = time_handler},
        {.uri = "/ota", .method = HTTP_POST, .handler = ota_handler},
    };
    for (size_t i = 0; i < sizeof routes / sizeof routes[0]; i++)
        httpd_register_uri_handler(srv, &routes[i]);
}

// ---------------------------------------------------------------- WiFi
static void wifi_event(void *arg, esp_event_base_t base, int32_t id, void *data)
{
    if (base == WIFI_EVENT && id == WIFI_EVENT_STA_START) {
        esp_wifi_connect();
    } else if (base == WIFI_EVENT && id == WIFI_EVENT_STA_DISCONNECTED) {
        wifi_event_sta_disconnected_t *d = data;
        s_have_ip = false;
        s_last_wifi_reason = d->reason;
        // 201 = network not found, 15/204 = wrong password
        ESP_LOGW(TAG, "WiFi down (reason %u), retrying", d->reason);
        esp_wifi_connect();
    } else if (base == IP_EVENT && id == IP_EVENT_STA_GOT_IP) {
        ip_event_got_ip_t *e = data;
        s_have_ip = true;
        ESP_LOGI(TAG, "online at http://" IPSTR "  (also http://" HOSTNAME ".local)", IP2STR(&e->ip_info.ip));
    }
}

static void wifi_start(void)
{
    ESP_ERROR_CHECK(esp_netif_init());
    ESP_ERROR_CHECK(esp_event_loop_create_default());
    esp_netif_t *netif = esp_netif_create_default_wifi_sta();
    esp_netif_set_hostname(netif, HOSTNAME);

    wifi_init_config_t init = WIFI_INIT_CONFIG_DEFAULT();
    ESP_ERROR_CHECK(esp_wifi_init(&init));
    ESP_ERROR_CHECK(esp_event_handler_register(WIFI_EVENT, ESP_EVENT_ANY_ID, wifi_event, NULL));
    ESP_ERROR_CHECK(esp_event_handler_register(IP_EVENT, IP_EVENT_STA_GOT_IP, wifi_event, NULL));

    wifi_config_t wc = {0};
    strncpy((char *)wc.sta.ssid, WIFI_SSID, sizeof wc.sta.ssid);
    strncpy((char *)wc.sta.password, WIFI_PASS, sizeof wc.sta.password);
    ESP_ERROR_CHECK(esp_wifi_set_mode(WIFI_MODE_STA));
    ESP_ERROR_CHECK(esp_wifi_set_config(WIFI_IF_STA, &wc));
    ESP_ERROR_CHECK(esp_wifi_start());
    esp_wifi_set_ps(WIFI_PS_NONE);  // power saving adds 100+ ms to every request

    esp_sntp_config_t sntp = ESP_NETIF_SNTP_DEFAULT_CONFIG("pool.ntp.org");
    esp_netif_sntp_init(&sntp);

    ESP_ERROR_CHECK(mdns_init());
    mdns_hostname_set(HOSTNAME);
    mdns_instance_name_set("Axpert inverter bridge");
    mdns_service_add(NULL, "_http", "_tcp", 80, NULL, 0);
}

// ---------------------------------------------------------------- startup
// A firmware sent over WiFi boots "on probation". It's kept only once it has
// run for a while with WiFi up; if it never gets there, reboot so the
// bootloader falls back to the previous version.
static void probation_task(void *arg)
{
    int64_t start = esp_timer_get_time();
    while (true) {
        int64_t up = (esp_timer_get_time() - start) / 1000000;
        if (up >= VALIDATE_AFTER_S && s_have_ip) {
            esp_ota_mark_app_valid_cancel_rollback();
            ESP_LOGI(TAG, "new firmware confirmed");
            vTaskDelete(NULL);
        }
        if (up >= ROLLBACK_AFTER_S) {
            ESP_LOGE(TAG, "new firmware never got online, rolling back");
            esp_restart();
        }
        vTaskDelay(pdMS_TO_TICKS(1000));
    }
}

static void count_boot(void)
{
    nvs_handle_t nvs;
    if (nvs_open("bridge", NVS_READWRITE, &nvs) != ESP_OK)
        return;
    nvs_get_u32(nvs, "boots", &s_boot);
    s_boot++;
    nvs_set_u32(nvs, "boots", s_boot);
    nvs_commit(nvs);
    nvs_close(nvs);
}

void app_main(void)
{
    esp_err_t err = nvs_flash_init();
    if (err == ESP_ERR_NVS_NO_FREE_PAGES || err == ESP_ERR_NVS_NEW_VERSION_FOUND) {
        ESP_ERROR_CHECK(nvs_flash_erase());
        ESP_ERROR_CHECK(nvs_flash_init());
    }
    count_boot();

    s_query_lock = xSemaphoreCreateMutex();
    s_rx_lock = xSemaphoreCreateMutex();
    s_hist_lock = xSemaphoreCreateMutex();
    s_connect_q = xQueueCreate(4, sizeof(hid_host_device_handle_t));

    xTaskCreatePinnedToCore(usb_lib_task, "usb_lib", 4096, xTaskGetCurrentTaskHandle(), 5, NULL, 0);
    ulTaskNotifyTake(pdFALSE, pdMS_TO_TICKS(1000));

    const hid_host_driver_config_t hid_cfg = {
        .create_background_task = true,
        .task_priority = 5,
        .stack_size = 4096,
        .core_id = 0,
        .callback = hid_driver_cb,
        .callback_arg = NULL,
    };
    ESP_ERROR_CHECK(hid_host_install(&hid_cfg));
    xTaskCreate(hid_open_task, "hid_open", 4096, NULL, 4, NULL);

    wifi_start();
    http_start();
    xTaskCreate(sampler_task, "sampler", 6144, NULL, 3, NULL);

    esp_ota_img_states_t state;
    if (esp_ota_get_state_partition(esp_ota_get_running_partition(), &state) == ESP_OK &&
        state == ESP_OTA_IMG_PENDING_VERIFY)
        xTaskCreate(probation_task, "probation", 3072, NULL, 2, NULL);

    ESP_LOGI(TAG, "bridge %s running (boot #%lu)", FW_VERSION, (unsigned long)s_boot);
}
