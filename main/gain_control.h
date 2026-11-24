#pragma once
#include <stdint.h>
void gain_control_register(void);
void gain_control_observe(uint8_t agc, int8_t fft);
