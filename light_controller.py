import json
import signal
import threading
import time
from datetime import datetime

import numpy as np
import paho.mqtt.client as mqtt

# --- KONFIGURATION ---
MQTT_HOST = "localhost"
MQTT_PORT = 1883
BASE_TOPIC = "zigbee2mqtt"

SWITCH_NAME = "afbryder dør"
# Brug "edge" hvis din fjederkontakt kører i edge-mode (tryk + slip sender hvert sit toggle).
# Brug "pulse" hvis du sætter ZBMINIR2 i pulse-mode (kun ét toggle pr. tryk).
SWITCH_MODE = "edge"
LIGHT_NAMES = ["loftlampe", "lampe_2"]
HUE_SWITCH_NAME = "hue_wall_switch"
HUE_TOGGLE_ACTION = "left_press_release"  # Brug "left_press_release" ved single_push_button



# Døgnrytme-konstanter
SUNRISE_TIME = 6.75
WAKE_UP_TIME = 7.0
READ_START = 20.0
READ_LUX = 1.0

# Tilstand i RAM
light_states = {name: False for name in LIGHT_NAMES}
stop_event = threading.Event()
switch_pressed = False
switch_pressed_at = 0.0
PRESS_TIMEOUT_SEC = 4.0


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


def toggle_lights(client: mqtt.Client) -> None:
    if any(light_states.values()):
        print("Kontakt trykket -> Slukker lys")
        publish_to_lights(client, {"state": "OFF", "transition": 1})
    else:
        params = current_light_params()
        params["state"] = "ON"
        print(f"Kontakt trykket -> Tænder lys: {params}")
        publish_to_lights(client, params)


# --- MQTT EVENT-CALLBACKS ---
def on_connect(client, userdata, flags, reason_code, properties):
    print(f"Forbundet til Mosquitto (kode: {reason_code})")
    client.subscribe(f"{BASE_TOPIC}/{SWITCH_NAME}")
    client.subscribe(f"{BASE_TOPIC}/{HUE_SWITCH_NAME}")
    for light in LIGHT_NAMES:
        client.subscribe(f"{BASE_TOPIC}/{light}")
        client.publish(f"{BASE_TOPIC}/{light}/get", json.dumps({"state": ""}))


def on_message(client, userdata, msg):
    global switch_pressed, switch_pressed_at

    try:
        data = json.loads(msg.payload.decode("utf-8"))
    except json.JSONDecodeError:
        return

    # 1. Opdater lokal status for hver lampe
    for light in LIGHT_NAMES:
        if msg.topic == f"{BASE_TOPIC}/{light}" and "state" in data:
            light_states[light] = (data["state"] == "ON")
            return

    # 2. Håndter knaptryk fra ZBMINIR2
    if msg.topic == f"{BASE_TOPIC}/{SWITCH_NAME}" and data.get("action") == "toggle":
        if SWITCH_MODE == "pulse":
            toggle_lights(client)
            return

        # Edge-mode med selvhelende paritet: reagerer på tryk, ignorerer slip
        now = time.monotonic()
        if switch_pressed and (now - switch_pressed_at) < PRESS_TIMEOUT_SEC:
            switch_pressed = False
        else:
            switch_pressed = True
            switch_pressed_at = now
            toggle_lights(client)

    # 3. Håndter knaptryk fra Philips Hue Wall Switch Module
    if msg.topic == f"{BASE_TOPIC}/{HUE_SWITCH_NAME}" and data.get("action") == HUE_TOGGLE_ACTION:
        toggle_lights(client)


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
            if any(light_states.values()):
                params = current_light_params()
                publish_to_lights(client, params, only_if_on=True)
                print(f"Døgnrytme opdateret: {params}")
    finally:
        client.loop_stop()
        client.disconnect()