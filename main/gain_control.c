/* Experimental receiver gain control. Codes are not calibrated dB. */
#include <stdio.h>
#include <string.h>
#include <stdlib.h>
#include <inttypes.h>
#include "freertos/FreeRTOS.h"
#include "freertos/task.h"
#include "esp_console.h"
#include "esp_timer.h"
#include "esp_csi_gain_ctrl.h"
#include "gain_control.h"

static portMUX_TYPE lock = portMUX_INITIALIZER_UNLOCKED;
static uint32_t epoch, samples, matching, streak;
static int requested_agc, requested_fft, actual_agc = -1, actual_fft = -999;
static bool forced, applying;
static int api_result;
static int64_t last_rx_us, lease_until_us;

void gain_control_observe(uint8_t agc, int8_t fft)
{
    portENTER_CRITICAL(&lock);
    if (!applying) {
        actual_agc = agc; actual_fft = fft;
        last_rx_us = esp_timer_get_time(); samples++;
        if (forced && agc == requested_agc && fft == requested_fft) {
            matching++; streak++;
        } else { streak = 0; }
    }
    portEXIT_CRITICAL(&lock);
}

static int apply_gain(int agc, int fft)
{
    portENTER_CRITICAL(&lock); applying = true; portEXIT_CRITICAL(&lock);
    esp_err_t err = esp_csi_gain_ctrl_set_rx_force_gain((uint8_t)agc, (int8_t)fft);
    portENTER_CRITICAL(&lock);
    api_result = err; epoch++; samples = matching = streak = 0; last_rx_us = 0;
    actual_agc = -1; actual_fft = -999;
    if (err == ESP_OK) {
        requested_agc = agc; requested_fft = fft; forced = agc != 0 || fft != 0;
        lease_until_us = forced ? esp_timer_get_time() + 60000000 : 0;
    }
    applying = false;
    portEXIT_CRITICAL(&lock);
    return err;
}

static void report(void)
{
    uint32_t e, n, m, s; int a, f, ra, rf, err; bool force; int64_t rx;
    portENTER_CRITICAL(&lock);
    e=epoch; n=samples; m=matching; s=streak; a=actual_agc; f=actual_fft;
    ra=requested_agc; rf=requested_fft; err=api_result; force=forced; rx=last_rx_us;
    portEXIT_CRITICAL(&lock);
    printf("GAIN_STATUS,{\"protocol\":1,\"epoch\":%" PRIu32 ",\"forced\":%s,"
           "\"requested_agc\":%d,\"requested_fft\":%d,\"actual_agc\":%d,\"actual_fft\":%d,"
           "\"samples\":%" PRIu32 ",\"matching\":%" PRIu32 ",\"streak\":%" PRIu32 ","
           "\"age_ms\":%" PRId64 ",\"api_result\":%d,\"driver_status\":%d,\"lease_seconds\":60}\n",
           e,force?"true":"false",ra,rf,a,f,n,m,s,rx?(esp_timer_get_time()-rx)/1000:-1,
           err,(int)esp_csi_gain_ctrl_get_gain_status());
}

static bool parse_int(const char *text, long lo, long hi, int *value)
{
    char *end; long v=strtol(text,&end,10);
    if (!*text || *end || v<lo || v>hi) return false;
    *value=(int)v; return true;
}

static int command(int argc, char **argv)
{
    if (argc==2 && !strcmp(argv[1],"auto")) { apply_gain(0,0); }
    else if (argc==2 && !strcmp(argv[1],"keepalive")) {
        portENTER_CRITICAL(&lock);
        if (forced) lease_until_us=esp_timer_get_time()+60000000;
        portEXIT_CRITICAL(&lock);
    } else if (argc==4 && !strcmp(argv[1],"force")) {
        int a,f;
        if (!parse_int(argv[2],0,255,&a) || !parse_int(argv[3],-128,127,&f) || (!a&&!f)) return 1;
        apply_gain(a,f);
    } else if (!(argc==2 && !strcmp(argv[1],"status"))) {
        printf("Usage: gain status | auto | force AGC FFT | keepalive\n"); return 1;
    }
    report(); return api_result==ESP_OK?0:1;
}

static void lease_task(void *arg)
{
    (void)arg;
    while (1) {
        vTaskDelay(pdMS_TO_TICKS(1000));
        portENTER_CRITICAL(&lock);
        bool expired=forced && esp_timer_get_time()>=lease_until_us;
        portEXIT_CRITICAL(&lock);
        if (expired) { apply_gain(0,0); report(); }
    }
}

void gain_control_register(void)
{
    const esp_console_cmd_t cmd={.command="gain",.help="Experimental gain codes; 60s forced-gain lease",.func=command};
    ESP_ERROR_CHECK(esp_console_cmd_register(&cmd));
    xTaskCreate(lease_task,"gain_lease",3072,NULL,4,NULL);
}
