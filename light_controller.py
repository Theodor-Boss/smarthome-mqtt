import json
import signal
import threading
from datetime import datetime

import numpy as np
import paho.mqtt.client as mqtt

# --- KONFIGURATION ---
MQTT_HOST = "localhost"
MQTT_PORT = 1883
BASE_TOPIC = "zigbee2mqtt"

ZB_SWITCH_NAME = "afbryder dør"
HUE_SWITCH_NAME = "hue_wall_switch"
LIGHT_NAMES = ["loftlampe", "lampe_2"]

# Timing og dæmpning
HOLD_THRESHOLD_SEC = 0.4   # Under 0,4 s = kort tryk (toggle), over = dæmpning
ENABLE_ZB_WATCHDOG = False # Slået fra til test (sæt evt. til True med MAX_HOLD_SEC = 15.0)
MAX_HOLD_SEC = 15.0
DIM_SPEED = 45             # Øg evt. til 65 (~3,9 s fra bund til top)

# Døgnrytme-konstanter
SUNRISE_TIME = 6.75
WAKE_UP_TIME = 7.0
READ_START = 20.0
READ_LUX = 1.0

# --- TILSTAND I RAM ---
state_lock = threading.Lock()
stop_event = threading.Event()

light_states = {name: False for name in LIGHT_NAMES}
manual_brightness = False

is_dimming = False
dim_direction = -1  # Skifter mellem -1 (dæmp) og +1 (øg)

zb_pressed = False
zb_hold_triggered = False
zb_hold_timer: threading.Timer | None = None
zb_watchdog_timer: threading.Timer | None = None


# --- DØGNRYTME-MATEMATIK ---
def get_time_in_hours() -> float:
    now = datetime.now()
    seconds = now.minute * 60.0 + now.second + now.microsecond * 1e-6
    return (now.hour + seconds / 3600.0) % 24.0


def get_color_temp(x: float, y1: float = 500.0, y2: float = 154.0) -> int:
    return int((y2 - y1) * np.clip(x, 0.0, 1.0) + y1)


def get_brightness(x: float, y1: float = 0.0, y2: float = 254.0) -> int:
    return int((y2 - y1) * np.clip(x, 0.0, 1.0) + y1)


def color_rythme(t: float) -> float:
    if t < SUNRISE_TIME:
        return 0.0
    elif t < WAKE_UP_TIME:
        return (t - SUNRISE_TIME) / (WAKE_UP_TIME - SUNRISE_TIME)
    elif t < 16.0:
        return 1.0
    elif t < 20.0:
        return 5.0 - t / 4.0
    return 0.0


def brightness_rythme(t: float) -> float:
    if t < SUNRISE_TIME:
        return READ_LUX
    elif t < WAKE_UP_TIME:
        return (t - SUNRISE_TIME) / (WAKE_UP_TIME - SUNRISE_TIME)
    elif t < 16.0:
        return 1.0
    elif t < READ_START:
        return (1.0 - READ_LUX) / (16.0 - READ_START) * (t - READ_START) + READ_LUX
    return READ_LUX


def current_light_params() -> dict:
    t = get_time_in_hours()
    return {
        "brightness": get_brightness(brightness_rythme(t)),
        "color_temp": get_color_temp(color_rythme(t)),
        "transition": 1,
    }


def publish_to_lights(client: mqtt.Client, payload: dict, only_if_on: bool = False) -> None:
    for light in LIGHT_NAMES:
        if only_if_on and not light_states.get(light, False):
            continue
        client.publish(f"{BASE_TOPIC}/{light}/set", json.dumps(payload))


# --- FÆLLES LYS-HANDLINGER (kaldes med state_lock) ---
def toggle_lights(client: mqtt.Client, source: str) -> None:
    global manual_brightness, is_dimming
    manual_brightness = False
    if is_dimming:
        is_dimming = False
        publish_to_lights(client, {"brightness_move": 0})

    if any(light_states.values()):
        print(f"[{source}] Kort tryk -> Slukker lys")
        for light in LIGHT_NAMES:
            light_states[light] = False
        publish_to_lights(client, {"state": "OFF", "transition": 1})
    else:
        params = current_light_params()
        params["state"] = "ON"
        print(f"[{source}] Kort tryk -> Tænder lys: {params}")
        for light in LIGHT_NAMES:
            light_states[light] = True
        publish_to_lights(client, params)


def start_dimming(client: mqtt.Client, source: str) -> None:
    global is_dimming, dim_direction, manual_brightness
    if is_dimming:
        return

    is_dimming = True
    manual_brightness = True

    if not any(light_states.values()):
        dim_direction = 1
        params = current_light_params()
        for light in LIGHT_NAMES:
            light_states[light] = True
        publish_to_lights(client, {
            "state": "ON",
            "brightness": 1,
            "color_temp": params["color_temp"],
            "transition": 0,
        })
        publish_to_lights(client, {"brightness_move": DIM_SPEED})
        print(f"[{source}] Langt tryk (slukket) -> Tænder lavt og øger lysstyrke")
    else:
        speed = DIM_SPEED * dim_direction
        publish_to_lights(client, {"brightness_move": speed}, only_if_on=True)
        retning = "øger" if dim_direction > 0 else "dæmper"
        print(f"[{source}] Langt tryk -> {retning} lysstyrke ({speed}/s)")


def stop_dimming(client: mqtt.Client, source: str) -> None:
    global is_dimming, dim_direction
    if not is_dimming:
        return

    is_dimming = False
    publish_to_lights(client, {"brightness_move": 0})
    dim_direction *= -1
    print(f"[{source}] Slip -> Stopper dæmpning (vender retning til næste gang)")


# --- TIMERE TIL ZBMINIR2 (EDGE-MODE) ---
def cancel_zb_timers() -> None:
    global zb_hold_timer, zb_watchdog_timer
    if zb_hold_timer is not None:
        zb_hold_timer.cancel()
        zb_hold_timer = None
    if zb_watchdog_timer is not None:
        zb_watchdog_timer.cancel()
        zb_watchdog_timer = None


def on_zb_hold_timeout(client: mqtt.Client) -> None:
    global zb_hold_triggered, zb_watchdog_timer
    with state_lock:
        if not zb_pressed:
            return
        zb_hold_triggered = True
        start_dimming(client, ZB_SWITCH_NAME)
        if ENABLE_ZB_WATCHDOG:
            zb_watchdog_timer = threading.Timer(MAX_HOLD_SEC, on_zb_watchdog, args=[client])
            zb_watchdog_timer.start()


def on_zb_watchdog(client: mqtt.Client) -> None:
    global zb_pressed, zb_hold_triggered
    with state_lock:
        if not zb_pressed:
            return
        print(f"[{ZB_SWITCH_NAME}] Advarsel: slip-timeout -> nulstiller paritet")
        zb_pressed = False
        zb_hold_triggered = False
        cancel_zb_timers()
        stop_dimming(client, ZB_SWITCH_NAME)


# --- MQTT EVENT-CALLBACKS ---
def on_connect(client, userdata, flags, reason_code, properties):
    print(f"Forbundet til Mosquitto (kode: {reason_code})")
    client.subscribe(f"{BASE_TOPIC}/{ZB_SWITCH_NAME}")
    client.subscribe(f"{BASE_TOPIC}/{HUE_SWITCH_NAME}")
    for light in LIGHT_NAMES:
        client.subscribe(f"{BASE_TOPIC}/{light}")
        client.publish(f"{BASE_TOPIC}/{light}/get", json.dumps({"state": ""}))


def on_message(client, userdata, msg):
    global zb_pressed, zb_hold_triggered, zb_hold_timer, is_dimming

    try:
        data = json.loads(msg.payload.decode("utf-8"))
    except json.JSONDecodeError:
        return

    # 1. Opdater lokal status for hver lampe
    for light in LIGHT_NAMES:
        if msg.topic == f"{BASE_TOPIC}/{light}" and "state" in data:
            with state_lock:
                light_states[light] = (data["state"] == "ON")
            return

    # 2. Sonoff ZBMINIR2 i edge-mode (tryk og slip sender begge action="toggle")
    if msg.topic == f"{BASE_TOPIC}/{ZB_SWITCH_NAME}" and data.get("action") == "toggle":
        with state_lock:
            if not zb_pressed:
                print(f"[{ZB_SWITCH_NAME}] RAW toggle -> tryk ned")
                zb_pressed = True
                zb_hold_triggered = False
                cancel_zb_timers()
                zb_hold_timer = threading.Timer(HOLD_THRESHOLD_SEC, on_zb_hold_timeout, args=[client])
                zb_hold_timer.start()
            else:
                print(f"[{ZB_SWITCH_NAME}] RAW toggle -> slip")
                cancel_zb_timers()
                was_hold = zb_hold_triggered
                zb_pressed = False
                zb_hold_triggered = False
                if was_hold:
                    stop_dimming(client, ZB_SWITCH_NAME)
                else:
                    toggle_lights(client, ZB_SWITCH_NAME)
        return

    # 3. Philips Hue Wall Switch Module i single_push_button-mode
    if msg.topic == f"{BASE_TOPIC}/{HUE_SWITCH_NAME}":
        action = data.get("action")
        if not action:
            return
        print(f"[{HUE_SWITCH_NAME}] RAW action={action}")
        with state_lock:
            if action == "left_press":
                if is_dimming:
                    is_dimming = False
                    publish_to_lights(client, {"brightness_move": 0})
            elif action == "left_press_release":
                toggle_lights(client, HUE_SWITCH_NAME)
            elif action == "left_hold":
                start_dimming(client, HUE_SWITCH_NAME)
            elif action == "left_hold_release":
                stop_dimming(client, HUE_SWITCH_NAME)


def handle_exit(signum, frame):
    stop_event.set()


if __name__ == "__main__":
    signal.signal(signal.SIGINT, handle_exit)
    signal.signal(signal.SIGTERM, handle_exit)

    client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2)
    client.on_connect = on_connect
    client.on_message = on_message
    client.connect(MQTT_HOST, MQTT_PORT, keepalive=60)
    client.loop_start()

    try:
        while not stop_event.wait(60):
            with state_lock:
                if any(light_states.values()) and not is_dimming:
                    params = current_light_params()
                    if manual_brightness:
                        params.pop("brightness")
                    publish_to_lights(client, params, only_if_on=True)
                    print(f"Døgnrytme opdateret: {params}")
    finally:
        with state_lock:
            cancel_zb_timers()
        client.loop_stop()
        client.disconnect()