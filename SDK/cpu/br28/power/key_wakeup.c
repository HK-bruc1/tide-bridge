#ifdef SUPPORT_MS_EXTENSIONS
#pragma bss_seg(".key_wakeup.data.bss")
#pragma data_seg(".key_wakeup.data")
#pragma const_seg(".key_wakeup.text.const")
#pragma code_seg(".key_wakeup.text")
#endif
#include "asm/power_interface.h"
#include "app_config.h"
#include "gpio.h"
#include "iokey.h"
#include "adkey.h"

#if TCFG_DIP_SWITCH_POWER_ENABLE
#include "rdx_dip_switch.h"
#if TCFG_IOKEY_ENABLE
#include "system/init.h"
#endif
#endif

void key_active_set(u8 port);

#if !TCFG_DIP_SWITCH_POWER_ENABLE || TCFG_IOKEY_ENABLE
static void key_wakeup_callback(P33_IO_WKUP_EDGE edge)
{
    (void)edge;
    key_active_set(0);
}
#endif

static struct _p33_io_wakeup_config port0 = {
    .pullup_down_mode = PORT_INPUT_PULLUP_10K,
    .filter      		= PORT_FLT_DISABLE,
    .edge               = FALLING_EDGE,
#if TCFG_DIP_SWITCH_POWER_ENABLE
    .gpio               = TCFG_DIP_SWITCH_POWER_IO,
    .callback			= rdx_dip_switch_p33_irq,
#else
    .gpio               = IO_PORTB_01,
    .callback			= key_wakeup_callback,
#endif
};

void key_wakeup_init()
{
#if !TCFG_DIP_SWITCH_POWER_ENABLE
#if TCFG_ADKEY_ENABLE
    const struct adkey_platform_data *data = get_adkey_platform_data();
    port0.gpio = data->adkey_pin;
#endif

#if TCFG_IOKEY_ENABLE
    const struct iokey_platform_data *data = get_iokey_platform_data();
    u8 wakeup_key_num = 0;      //默认0号按键做唤醒，需要可以自行修改按键号
    if (data->port[wakeup_key_num].connect_way == ONE_PORT_TO_LOW) {
        port0.edge  = FALLING_EDGE;
        port0.gpio  = data->port[wakeup_key_num].key_type.one_io.port;
    } else if (data->port[wakeup_key_num].connect_way == ONE_PORT_TO_HIGH) {
        port0.edge  = RISING_EDGE;
        port0.gpio  = data->port[wakeup_key_num].key_type.one_io.port;
    } else if (data->port[wakeup_key_num].connect_way == DOUBLE_PORT_TO_IO) {
        port0.edge  = FALLING_EDGE;
        port0.gpio  =  data->port[wakeup_key_num].key_type.two_io.in_port;
    }
#endif
#endif // !TCFG_DIP_SWITCH_POWER_ENABLE
    p33_io_wakeup_port_init(&port0);
    p33_io_wakeup_enable(port0.gpio, 1);
}

#if TCFG_DIP_SWITCH_POWER_ENABLE && TCFG_IOKEY_ENABLE
static const struct iokey_platform_data *iokey_wakeup_data;

static void key_wakeup_iokey_configure(bool enable)
{
    if (!iokey_wakeup_data || !iokey_wakeup_data->enable) {
        return;
    }

    for (int index = 0; index < iokey_wakeup_data->num; index++) {
        const struct iokey_port *key = &iokey_wakeup_data->port[index];
        if (key->connect_way != ONE_PORT_TO_LOW) {
            continue;
        }
        u32 gpio = key->key_type.one_io.port;
        if (gpio == TCFG_DIP_SWITCH_POWER_IO) {
            continue;
        }
#if TCFG_IO_MULTIPLEX_WITH_SD == ENABLE
        if (gpio == TCFG_MULTIPLEX_PORT) {
            continue;
        }
#endif
        if (!enable) {
            p33_io_wakeup_port_uninit(gpio);
            continue;
        }

        const struct _p33_io_wakeup_config config = {
            .gpio = gpio,
            .pullup_down_mode = PORT_INPUT_PULLUP_10K,
            .filter = PORT_FLT_DISABLE,
            .edge = FALLING_EDGE,
            .callback = key_wakeup_callback,
        };
        p33_io_wakeup_port_init(&config);
        p33_io_wakeup_enable(gpio, 1);
    }
}

void key_wakeup_iokey_start(void)
{
    if (!iokey_wakeup_data) {
        iokey_wakeup_data = get_iokey_platform_data();
        key_wakeup_iokey_configure(true);
    }
}

static void key_wakeup_iokey_stop(void)
{
    key_wakeup_iokey_configure(false);
}

platform_uninitcall(key_wakeup_iokey_stop);
#endif
