#include <stdbool.h>
#include <stdint.h>
#include "ble_advdata.h"
#include "nordic_common.h"
#include "softdevice_handler.h"
#include "app_timer.h"
#include "nrf_log.h"
#include "nrf_log_ctrl.h"
#include "bsp.h"
#include "keys.h"
#include "battery.h"
#include "nrf_drv_gpiote.h"
#include "nrf_drv_twi.h"

#define CENTRAL_LINK_COUNT              0                                 /**< Number of central links used by the application. When changing this number remember to adjust the RAM settings*/
#define PERIPHERAL_LINK_COUNT           0                                 /**< Number of peripheral links used by the application. When changing this number remember to adjust the RAM settings*/

#define IS_SRVC_CHANGED_CHARACT_PRESENT 0                                 /**< Include or not the service_changed characteristic. if not enabled, the server's database cannot be changed for the lifetime of the device*/

#define APP_CFG_NON_CONN_ADV_TIMEOUT    0                                 /**< Time for which the device must be advertising in non-connectable mode (in seconds). 0 disables timeout. */
#define NON_CONNECTABLE_ADV_INTERVAL    MSEC_TO_UNITS(2000, UNIT_0_625_MS) /**< Advertising interval, 2 s (AirTag-standard). Lower = better detection by passing iPhones, more battery drain. Was 5000. */

#define DEAD_BEEF                       0xDEADBEEF                        /**< Value used as error code on stack dump, can be used to identify stack location on stack unwind. */

#define APP_TIMER_PRESCALER             8                                 /**< Value of the RTC1 PRESCALER register. */
#define APP_TIMER_OP_QUEUE_SIZE         4                                 /**< Size of timer operation queues. */

/* Timer fires every 15 min (battery sampling + status-byte refresh). The
 * advertising key rotates only once per day (every KEY_ROTATE_EVERY_N_CYCLES
 * ticks), matching a real AirTag, which holds its BLE address + public key fixed
 * for ~24 h. Motion still advances the key immediately (see motion_detected).
 * (FakeTag default was 3600 s / 1 hour.) At daily rotation, 96 keys take 96 days
 * to wrap when idle; each motion event also advances, so real wrap is sooner. */
#define KEY_CYCLE_PERIOD APP_TIMER_TICKS(900 * 1000, APP_TIMER_PRESCALER)
#define KEY_ROTATE_EVERY_N_CYCLES 96   /* 96 x 15 min = 24 h */
#define DEBOUNCE_PERIOD APP_TIMER_TICKS(5000, APP_TIMER_PRESCALER)

#define STATUS_FLAG_BATTERY_MASK           0b11000000
#define STATUS_FLAG_COUNTER_MASK           0b00111111
#define STATUS_FLAG_MEDIUM_BATTERY         0b01000000
#define STATUS_FLAG_LOW_BATTERY            0b10000000
#define STATUS_FLAG_CRITICALLY_LOW_BATTERY 0b11000000
#define STATUS_FLAG_MAINTAINED             0b00000100

#define BATTERY_COUNTER_THRESHOLD 10

static ble_gap_adv_params_t m_adv_params;                                 /**< Parameters to be passed to the stack when starting advertising. */

uint8_t status_flag = 0;
uint16_t current_key_index = 0;

APP_TIMER_DEF(key_cycle_timer);
APP_TIMER_DEF(debounce_timer);
uint8_t motion_ignore = false;

/* DEBUG: verbose motion logging over RTT; set to 1 to re-enable for debugging. */
#define MOTION_DEBUG 0

/* Motion is processed in the main loop (I2C reads are unsafe in the ISR), so the
 * GPIOTE ISR only raises this flag. last_face = the signed dominant axis last
 * counted (0 none, +/-1 X, +/-2 Y, +/-3 Z) for the 6D face-change filter. */
volatile bool motion_pending = false;
int8_t last_face = 0;

static void process_motion(void);

static uint8_t offline_finding_adv_template[] = {
	0x1e, /* Length (30) */
	0xff, /* Manufacturer Specific Data (type 0xff) */
	0x4c, 0x00, /* Company ID (Apple) */
	0x12, 0x19, /* Offline Finding type and length */
	0x00, /* State */
	0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00,
	0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00,
	0x00, 0x00, 0x00, 0x00, 0x00, 0x00,
	0x00, /* First two bits */
	0x00, /* Hint (0x00) */
};

/**@brief Callback function for asserts in the SoftDevice.
 *
 * @details This function will be called in case of an assert in the SoftDevice.
 *
 * @warning This handler is an example only and does not fit a final product. You need to analyze
 *          how your product is supposed to react in case of Assert.
 * @warning On assert from the SoftDevice, the system can only recover on reset.
 *
 * @param[in]   line_num   Line number of the failing ASSERT call.
 * @param[in]   file_name  File name of the failing ASSERT call.
 */
void assert_nrf_callback(uint16_t line_num, const uint8_t * p_file_name)
{
    app_error_handler(DEAD_BEEF, line_num, p_file_name);
}

void fill_adv_template_from_key(uint8_t *key) {
	/* copy last 22 bytes */
	memcpy(&offline_finding_adv_template[7], &key[6], 22);
	/* append two bits of public key */
	offline_finding_adv_template[29] = key[0] >> 6;
}

void set_addr_from_key(uint8_t *key) {
	/* copy first 6 bytes */
	/* BLESSED seems to reorder address bytes, so we copy them in reverse order */

    ble_gap_addr_t address = {
        .addr_type = BLE_GAP_ADDR_TYPE_RANDOM_STATIC
    };

	address.addr[5] = key[0] | 0b11000000;
	address.addr[4] = key[1];
	address.addr[3] = key[2];
	address.addr[2] = key[3];
	address.addr[1] = key[4];
	address.addr[0] = key[5];

    NRF_LOG_DEBUG(
        "address is: %X:%X:%X:%X:%X:%X\n", 
        address.addr[5],
        address.addr[4],
        address.addr[3],
        address.addr[2],
        address.addr[1],
        address.addr[0]
        );

    ret_code_t ret_code = sd_ble_gap_address_set(BLE_GAP_ADDR_CYCLE_MODE_NONE, &address);
    APP_ERROR_CHECK(ret_code);
}

/**@brief Function for initializing the Advertising functionality.
 *
 * @details Encodes the required advertising data and passes it to the stack.
 *          Also builds a structure to be passed to the stack when starting advertising.
 */
static void advertising_init(void)
{
    memset(&m_adv_params, 0, sizeof(m_adv_params));

    m_adv_params.type        = BLE_GAP_ADV_TYPE_ADV_NONCONN_IND;
    m_adv_params.p_peer_addr = NULL;                             // Undirected advertisement.
    m_adv_params.fp          = BLE_GAP_ADV_FP_ANY;
    m_adv_params.interval    = NON_CONNECTABLE_ADV_INTERVAL;
    m_adv_params.timeout     = APP_CFG_NON_CONN_ADV_TIMEOUT;
}

static void set_key(uint8_t *key){
    set_addr_from_key(key);
    fill_adv_template_from_key(key);
    offline_finding_adv_template[6] = status_flag;
    ret_code_t err_code = sd_ble_gap_adv_data_set(
        offline_finding_adv_template,
        sizeof(offline_finding_adv_template),
        NULL,
        0
    );
    APP_ERROR_CHECK(err_code);
}


/**@brief Function for starting advertising.
 */
static void advertising_start(void)
{
    ret_code_t err_code;

    err_code = sd_ble_gap_adv_start(&m_adv_params);
    APP_ERROR_CHECK(err_code);
}


/**@brief Function for initializing the BLE stack.
 *
 * @details Initializes the SoftDevice and the BLE event interrupt.
 */
static void ble_stack_init(void)
{
    uint32_t err_code;

    nrf_clock_lf_cfg_t clock_lf_cfg = NRF_CLOCK_LFCLKSRC;

    // Initialize the SoftDevice handler module.
    SOFTDEVICE_HANDLER_INIT(&clock_lf_cfg, NULL);

    ble_enable_params_t ble_enable_params;
    err_code = softdevice_enable_get_default_config(CENTRAL_LINK_COUNT,
                                                    PERIPHERAL_LINK_COUNT,
                                                    &ble_enable_params);
    APP_ERROR_CHECK(err_code);

    //Check the ram settings against the used number of links
    CHECK_RAM_START_ADDR(CENTRAL_LINK_COUNT,PERIPHERAL_LINK_COUNT);

    // Enable BLE stack.
    err_code = softdevice_enable(&ble_enable_params);
    APP_ERROR_CHECK(err_code);
}


/**@brief Function for doing power management.
 */
static void power_manage(void)
{
    uint32_t err_code = sd_app_evt_wait();
    APP_ERROR_CHECK(err_code);
}

void set_key_by_index(uint16_t key_index){
    set_key(advertisement_keys[key_index]);
}

/* Returns true only on the first downward step to a new, more-depleted level.
 * The battery flags increase monotonically as the cell drains (full 0 < medium
 * < low < critical), so we ratchet on the flag value: ignore equal-or-higher
 * readings (ADC noise / momentary voltage recovery) and never report back up. */
bool update_battery_level(){
    static uint16_t battery_counter = BATTERY_COUNTER_THRESHOLD;
    if((++battery_counter) < BATTERY_COUNTER_THRESHOLD){
        return false;
    }
    battery_counter = 0;
    uint8_t battery_level = get_current_level();
    NRF_LOG_DEBUG("battery level: %d\n", battery_level);
    uint8_t new_battery;
    if(battery_level > 80){
        new_battery = 0;
    }else if(battery_level > 50){
        new_battery = STATUS_FLAG_MEDIUM_BATTERY;
    }else if(battery_level > 30){
        new_battery = STATUS_FLAG_LOW_BATTERY;
    }else{
        new_battery = STATUS_FLAG_CRITICALLY_LOW_BATTERY;
    }
    if(new_battery <= (status_flag & STATUS_FLAG_BATTERY_MASK)){
        return false;
    }
    status_flag &= (~STATUS_FLAG_BATTERY_MASK);
    status_flag |= new_battery;
    return true;
}

void key_cycle_timer_handler(void *context){
    /* Rotate the key once per day, OR immediately when the battery status changes
     * (2-bit field -> <=3 such advances over the battery's life) so the new status
     * dodges finder-phone dedup like a motion event does. Otherwise re-apply the
     * same key so a refreshed status_flag still reaches the advert. */
    bool battery_changed = update_battery_level();

    static uint16_t cycle_count = 0;
    bool rotate = battery_changed;
    if((++cycle_count) >= KEY_ROTATE_EVERY_N_CYCLES){
        cycle_count = 0;
        rotate = true;
    }
    if(rotate){
        current_key_index++;
        current_key_index %= advertisement_key_count;
        NRF_LOG_DEBUG("current key index: %d\n", current_key_index);
    }
    set_key_by_index(current_key_index);
}

void debounce_timer_handler(void *context){
    motion_ignore = false;
    NRF_LOG_DEBUG("-- debounce END -> re-armed (ready to count again)\n");
}

void timers_init(){
    APP_TIMER_INIT(APP_TIMER_PRESCALER, APP_TIMER_OP_QUEUE_SIZE, false);

    app_timer_create(
        &key_cycle_timer,
        APP_TIMER_MODE_REPEATED,
        key_cycle_timer_handler
    );

    app_timer_create(
        &debounce_timer,
        APP_TIMER_MODE_SINGLE_SHOT,
        debounce_timer_handler
    );
}

void timers_start(){
    app_timer_start(
        key_cycle_timer,
        KEY_CYCLE_PERIOD,
        NULL
    );
}

/* Record one debounced motion event: bump the 6-bit counter, advance to a fresh
 * key so the new count rides a new identity (nearby iPhones dedup repeats of the
 * same key, which can delay the event), and open the 5 s debounce window. */
static void register_motion(void){
    static uint8_t motion_counter = 0;
    motion_counter++;
    status_flag &= (~STATUS_FLAG_COUNTER_MASK);
    status_flag |= (motion_counter & STATUS_FLAG_COUNTER_MASK);
    NRF_LOG_DEBUG("** MOTION COUNTED -> counter=%d\n", (motion_counter & STATUS_FLAG_COUNTER_MASK));
    current_key_index = (current_key_index + 1) % advertisement_key_count;
    set_key_by_index(current_key_index);

    motion_ignore = true;
    ret_code_t err_code = app_timer_start(
        debounce_timer,
        DEBOUNCE_PERIOD,
        NULL
    );
    APP_ERROR_CHECK(err_code);
    NRF_LOG_DEBUG("-- debounce START (5s) -> further motion ignored\n");
}

/* GPIOTE callback for the LIS3DH INT1 pin (IA1 jolt + IA2 6D ORed). I2C reads
 * are unsafe here, so just flag it; process_motion() runs in the main loop. */
void gpiote_motion_handler(long unsigned int pin, nrf_gpiote_polarity_t polarity){
    motion_pending = true;
}

/* ===== LIS3DH motion sensor (CJMCU-8223) =====
 * Two HARDWARE interrupt generators, both ORed onto the INT1 pin (P0.01) ->
 * fully interrupt-driven, no polling (so no periodic I2C, nRF sleeps, low power):
 *   - Generator 1 (IA1): HPF "high event"     -> fast taps / jolts / vibration
 *   - Generator 2 (IA2): 6D movement (no HPF) -> orientation change (flap swings
 *     >=90deg, even slowly; ignores vibration since gravity axis is unchanged)
 * Either firing wakes the nRF via GPIOTE -> motion_detected(). */
#define LIS3DH_REG_WHO_AM_I      0x0F
#define LIS3DH_REG_CTRL_REG1     0x20
#define LIS3DH_REG_CTRL_REG2     0x21
#define LIS3DH_REG_CTRL_REG3     0x22
#define LIS3DH_REG_CTRL_REG4     0x23
#define LIS3DH_REG_CTRL_REG5     0x24
#define LIS3DH_REG_REFERENCE     0x26
#define LIS3DH_REG_OUT_X_H       0x29
#define LIS3DH_REG_OUT_Y_H       0x2B
#define LIS3DH_REG_OUT_Z_H       0x2D
#define LIS3DH_REG_INT1_CFG      0x30
#define LIS3DH_REG_INT1_SRC      0x31
#define LIS3DH_REG_INT1_THS      0x32
#define LIS3DH_REG_INT1_DURATION 0x33
#define LIS3DH_REG_INT2_CFG      0x34
#define LIS3DH_REG_INT2_SRC      0x35
#define LIS3DH_REG_INT2_THS      0x36
#define LIS3DH_REG_INT2_DURATION 0x37

static const nrf_drv_twi_t m_twi = NRF_DRV_TWI_INSTANCE(0);

static void lis3dh_write(uint8_t reg, uint8_t val){
    uint8_t buf[2] = { reg, val };
    ret_code_t err = nrf_drv_twi_tx(&m_twi, LIS3DH_TWI_ADDRESS, buf, sizeof(buf), false);
    APP_ERROR_CHECK(err);
}

static uint8_t lis3dh_read(uint8_t reg){
    uint8_t val = 0;
    nrf_drv_twi_tx(&m_twi, LIS3DH_TWI_ADDRESS, &reg, 1, true);
    nrf_drv_twi_rx(&m_twi, LIS3DH_TWI_ADDRESS, &val, 1);
    return val;
}

void lis3dh_init(){
    nrf_drv_twi_config_t cfg = {
        .scl                = TWI_SCL_PIN,
        .sda                = TWI_SDA_PIN,
        .frequency          = NRF_TWI_FREQ_100K,
        .interrupt_priority = APP_IRQ_PRIORITY_HIGH,
        .clear_bus_init     = false
    };
    ret_code_t err = nrf_drv_twi_init(&m_twi, &cfg, NULL, NULL); /* blocking mode */
    APP_ERROR_CHECK(err);
    nrf_drv_twi_enable(&m_twi);

    NRF_LOG_INFO("LIS3DH WHO_AM_I = 0x%02x (expect 0x33)\r\n", lis3dh_read(LIS3DH_REG_WHO_AM_I));

    lis3dh_write(LIS3DH_REG_CTRL_REG1, 0x2F);     /* 10 Hz, low-power, X/Y/Z enabled */
    lis3dh_write(LIS3DH_REG_CTRL_REG2, 0x01);     /* HPF on generator 1 only (HP_IA1); IA2 6D uses raw gravity */
    lis3dh_write(LIS3DH_REG_CTRL_REG3, 0x60);     /* route BOTH IA1 (bit6) and IA2 (bit5) to the INT1 pin */
    lis3dh_write(LIS3DH_REG_CTRL_REG4, 0x00);     /* +/-2 g full scale */
    lis3dh_write(LIS3DH_REG_CTRL_REG5, 0x08);     /* LIR_INT1=1: latch the jolt (IA1) so its SRC is readable in the deferred main-loop handler; 6D (IA2) stays non-latched */

    /* Generator 1 (IA1): HPF jolt -> fast taps / vibration */
    lis3dh_write(LIS3DH_REG_INT1_THS, 0x40);      /* ~1 g jolt threshold (needs a real knock; 0x05/0x20 too sensitive) */
    lis3dh_write(LIS3DH_REG_INT1_DURATION, 0x00);
    (void) lis3dh_read(LIS3DH_REG_REFERENCE);     /* reset high-pass filter reference */
    lis3dh_write(LIS3DH_REG_INT1_CFG, 0x2A);      /* OR of X/Y/Z high events (HPF jolt) */

    /* Generator 2 (IA2): 6D movement recognition -> flap rotation (>=90 deg) */
    lis3dh_write(LIS3DH_REG_INT2_THS, 0x20);      /* ~512 mg orientation angle threshold (tune) */
    lis3dh_write(LIS3DH_REG_INT2_DURATION, 0x00);
    lis3dh_write(LIS3DH_REG_INT2_CFG, 0x7F);      /* AOI=0,6D=1 (movement) + all 6 directions */

    (void) lis3dh_read(LIS3DH_REG_INT1_SRC);      /* clear any latched jolt so INT1 starts low */
}

#define FACE_MARGIN 10   /* ~150 mg (1 g ~= 64 LSB at +/-2 g, 8-bit) */

#if MOTION_DEBUG
static const char *face_name(int8_t f){
    switch(f){
        case  1: return "+X"; case -1: return "-X";
        case  2: return "+Y"; case -2: return "-Y";
        case  3: return "+Z"; case -3: return "-Z";
        default: return "none";
    }
}
#endif

/* Read the 8-bit (low-power) accel and return the signed dominant face:
 * 0 = none/ambiguous, +/-1 = +/-X, +/-2 = +/-Y, +/-3 = +/-Z. The largest-magnitude
 * axis must beat the runner-up by FACE_MARGIN, so a near-tie reads as 0 (transitional). */
static int8_t read_dominant_face(void){
    int x = (int8_t) lis3dh_read(LIS3DH_REG_OUT_X_H);
    int y = (int8_t) lis3dh_read(LIS3DH_REG_OUT_Y_H);
    int z = (int8_t) lis3dh_read(LIS3DH_REG_OUT_Z_H);
    int ax = x < 0 ? -x : x;
    int ay = y < 0 ? -y : y;
    int az = z < 0 ? -z : z;
    int8_t face;
    int top, runnerup;
    if(ax >= ay && ax >= az){ face = x < 0 ? -1 : 1; top = ax; runnerup = ay > az ? ay : az; }
    else if(ay >= az){        face = y < 0 ? -2 : 2; top = ay; runnerup = ax > az ? ax : az; }
    else {                    face = z < 0 ? -3 : 3; top = az; runnerup = ax > ay ? ax : ay; }
    if(top - runnerup < FACE_MARGIN) face = 0;     /* near-tie -> ambiguous, no face */
#if MOTION_DEBUG
    NRF_LOG_DEBUG("   accel x=%d y=%d z=%d -> %s (top=%d 2nd=%d)\n",
                  x, y, z, (uint32_t)face_name(face), top, runnerup);
#endif
    return face;
}

/* Deferred motion handler, run in the main loop where I2C is safe. A jolt (IA1)
 * always counts -- it is orientation-independent. A 6D (IA2) wake counts only
 * when the dominant face actually changes to a new one, rejecting the boundary
 * flicker that toggles a secondary axis' threshold bit without a real reorientation. */
static void process_motion(void){
    uint8_t src1 = lis3dh_read(LIS3DH_REG_INT1_SRC);   /* also clears the jolt latch */
#if MOTION_DEBUG
    uint8_t src2 = lis3dh_read(LIS3DH_REG_INT2_SRC);   /* 6D source bits, read for visibility */
    NRF_LOG_DEBUG(">> wake: INT1_SRC=0x%02x INT2_SRC=0x%02x motion_ignore=%d\n",
                  src1, src2, motion_ignore);
#endif
    if(motion_ignore){
        return;                                        /* inside the debounce window */
    }
    if(src1 & 0x40){                                   /* IA bit set -> jolt fired */
#if MOTION_DEBUG
        NRF_LOG_DEBUG("   JOLT (src1=0x%02x) -> count\n", src1);
#endif
        register_motion();
        return;
    }
    int8_t face = read_dominant_face();
    if(face != 0 && face != last_face){
#if MOTION_DEBUG
        NRF_LOG_DEBUG("   ROTATION %s -> %s -> count\n", (uint32_t)face_name(last_face), (uint32_t)face_name(face));
#endif
        last_face = face;
        register_motion();
    }else{
#if MOTION_DEBUG
        NRF_LOG_DEBUG("   6D ignored (face %s, last %s)\n", (uint32_t)face_name(face), (uint32_t)face_name(last_face));
#endif
    }
}

void motion_int_init(){
    #ifdef MOTION_INT_PIN
    NRF_LOG_DEBUG("enabling motion interrupt\n");
    ret_code_t err_code;
    err_code = nrf_drv_gpiote_init();
    APP_ERROR_CHECK(err_code);
    nrf_drv_gpiote_in_config_t in_config = {
        .sense = MOTION_INT_PULL == NRF_GPIO_PIN_PULLUP ? NRF_GPIOTE_POLARITY_HITOLO : NRF_GPIOTE_POLARITY_LOTOHI,
        .pull = MOTION_INT_PULL,
        .hi_accuracy = false,
        .is_watcher = false
    };
    err_code = nrf_drv_gpiote_in_init(MOTION_INT_PIN, &in_config, gpiote_motion_handler);
    APP_ERROR_CHECK(err_code);
    nrf_drv_gpiote_in_event_enable(MOTION_INT_PIN, true);
    #endif

}

/**
 * @brief Function for application main entry.
 */
int main(void)
{
    ret_code_t err_code;
    // Initialize.
    err_code = NRF_LOG_INIT(NULL);
    APP_ERROR_CHECK(err_code);

    NRF_LOG_DEBUG("key count: %d\n", advertisement_key_count);

    /* BLE stack init brings up the SoftDevice (one call configures+enables it) and
     * starts the LF clock app_timer needs. Foundational: must precede any sd_* call. */
    ble_stack_init();

    // Peripherals
    timers_init();
    timers_start();
    lis3dh_init();

    // Advertising
    advertising_init();
    update_battery_level();
    set_key_by_index(0);
    NRF_LOG_INFO("BLE Beacon started\r\n");
    advertising_start();

    /* enable motion interrupt last */
    motion_int_init();

    /* prime the face baseline so the resting orientation isn't counted as a change */
    last_face = read_dominant_face();
#if MOTION_DEBUG
    NRF_LOG_DEBUG("MOTION: boot face primed = %s\n", (uint32_t)face_name(last_face));
#endif

    // Enter main loop.
    for (;; )
    {
        if(motion_pending){
            motion_pending = false;
            process_motion();
        }
        if (NRF_LOG_PROCESS() == false)
        {
            power_manage();
        }
    }
}


/**
 * @}
 */
