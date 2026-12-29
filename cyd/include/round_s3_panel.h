/*
 * round_s3_panel.h -- the panel constants for the round-S3 board: an ESP32-S3
 * SuperMini class board (4 MB flash, optional in-package PSRAM) driving a
 * GC9B72 360x360 round panel over SPI, no touch.
 *
 * Every board-specific number is in this file and only here.  The pins are
 * those of the board the profile was written for (module pads SCL, SDA, CS,
 * DC, RST, BL, TE).  For another wiring, change them here and rebuild.
 *
 * Why these pins: SCLK 12, MOSI 11 and CS 10 are the S3's SPI2 (FSPI) IOMUX
 * route, which is what allows an 80 MHz clock (the GPIO matrix tops out at
 * 40 MHz).  GPIO 0, 3, 45 and 46 are strapping pins, 19 and 20 are the native
 * USB, and 26 to 32 belong to the in-package flash and PSRAM: none of them is
 * used.
 *
 * The clock, the table and the pins are those an earlier version of this code
 * ran with.  Colour order, round clipping and backlight level are the things
 * to look at on a first start (docs/board-bringup/round-s3.md).
 */
#ifndef ROUND_S3_PANEL_H
#define ROUND_S3_PANEL_H

#include <cstddef>
#include <cstdint>

static constexpr int kRoundS3Dia = 360;          /* width == height */

static constexpr int kRoundS3PinSclk = 12;
static constexpr int kRoundS3PinMosi = 11;
static constexpr int kRoundS3PinCs   = 10;
static constexpr int kRoundS3PinDc   = 9;
static constexpr int kRoundS3PinRst  = 8;
static constexpr int kRoundS3PinBl   = 5;        /* LEDC PWM, active HIGH (NPN stage) */
static constexpr int kRoundS3PinTe   = 4;        /* tearing-effect input */

/* Pins that some SuperMini-class boards wire to an LED (a WS2812 on 48, a
 * plain LED on 2).  Driven LOW at start so a lit LED does not compete with the
 * picture; drop them from this list to use them. */
static constexpr int kRoundS3LedPins[] = {48, 2};

static constexpr uint32_t kRoundS3InitHz  = 20000000;   /* the init table runs slow */
static constexpr uint32_t kRoundS3PixelHz = 80000000;   /* working clock, IOMUX pins */

/* Backlight: LEDC PWM, 8 bit.  The duty is limited to 128 of 255 (50 percent),
 * for every value set_backlight is given (round_s3_rules.h); nothing in this
 * firmware lets a scene or the bus set the backlight.  The limit is
 * a precaution: a small panel run at full backlight from USB power gets warm,
 * which shortens its life.  It is not a measured hard limit.  Raise
 * kRoundS3BlMax only for a panel and a supply you have checked. */
static constexpr int kRoundS3BlFreqHz  = 5000;
static constexpr int kRoundS3BlDefault = 128;
static constexpr int kRoundS3BlMax     = 128;

/* MADCTL 0x00, RGB order; inversion left OFF (0x20) after the table. */
static constexpr uint8_t kRoundS3Madctl = 0x00;

/* Longest wait for a TE edge before the push goes ahead anyway. */
static constexpr int64_t kRoundS3TeTimeoutUs = 40000;

#endif /* ROUND_S3_PANEL_H */
