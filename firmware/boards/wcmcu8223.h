#ifndef WCMCU8223_H
#define WCMCU8223_H

#ifdef __cplusplus
extern "C" {
#endif

#include "nrf_gpio.h"

/* ===== WCMCU-8223 (nRF51822-QFAA + LIS3DH) =====
 * Pin map confirmed on-chip via flash probe; wiring reference taken from the
 * near-identical Madhavagg/CJMCU-8223 clone.
 */

/* LEDs: per the Madhavagg reference (P0.23 / P0.24). If the board has no user
 * LEDs on these pins they are harmless phantoms (FakeTag only toggles them for
 * blink feedback). They do NOT collide with the LIS3DH bus or INT1. */
#define LEDS_NUMBER    2
#define LED_START      23
#define LED_0          23
#define LED_1          24
#define LED_STOP       24
#define LEDS_ACTIVE_STATE 1
#define LEDS_LIST { LED_0, LED_1 }
#define LEDS_INV_MASK  LEDS_MASK

/* No physical buttons on this board. Declaring zero buttons compiles the SDK's
 * button framework out of boards.c / bsp.c entirely. */
#define BUTTONS_NUMBER 0

/* The only digital input is the LIS3DH INT1 line on P0.01. INT1 idles low and
 * pulses high on motion, so use a pull-down; the firmware derives a rising-edge
 * (LOTOHI) sense from any non-pull-up setting. */
#define MOTION_INT_PIN   1
#define MOTION_INT_PULL  NRF_GPIO_PIN_PULLDOWN

/* LIS3DH I2C (TWI) bus and 7-bit address (SA0 tied high on this board). */
#define TWI_SCL_PIN          7
#define TWI_SDA_PIN          6
#define LIS3DH_TWI_ADDRESS   0x19

#define HWFC           true

/* LF clock: internal RC oscillator. Safe whether or not the board fits a
 * 32.768 kHz crystal — selecting XTAL when none is present hangs the SoftDevice
 * at startup. RC costs a little more power/accuracy; revisit if a crystal is
 * confirmed present. */
#define NRF_CLOCK_LFCLKSRC      {.source        = NRF_CLOCK_LF_SRC_RC,             \
                                 .rc_ctiv       = 16,                              \
                                 .rc_temp_ctiv  = 2,                               \
                                 .xtal_accuracy = 0}

#ifdef __cplusplus
}
#endif

#endif // WCMCU8223_H
