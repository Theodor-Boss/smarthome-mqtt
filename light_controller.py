import hmac
import html
import json
import os
import signal
import threading
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs

import numpy as np
import paho.mqtt.client as mqtt

# --- KONFIGURATION ---
MQTT_HOST = "localhost"
MQTT_PORT = 1883
BASE_TOPIC = "zigbee2mqtt"
WEB_PORT = 8081

ZB_SWITCH_NAME = "afbryder dør"
HUE_SWITCH_NAME = "hue_wall_switch"
LIGHT_NAMES = ["loftlampe", "lampe_2"]

# Timing og dæmpning
HOLD_THRESHOLD_SEC = 0.4
ENABLE_ZB_WATCHDOG = False
MAX_HOLD_SEC = 15.0
DIM_SPEED = 45
LOOP_INTERVAL_SEC = 15

# Døgnrytme-konstanter (aften/nat)
READ_START = 20.0      # Kl. 20:00
READ_STOP = 21.75      # Kl. 21:45
READ_LUX = 0.45        # ~45% lysstyrke kl. 20:00
NIGHT_LUX = 0.12       # ~12% lysstyrke efter kl. 21:45 og om natten

ENV_FILE = Path(__file__).with_name(".env")
ALARM_FILE = Path(__file__).with_name("alarm_config.json")
DEFAULT_ALARM = {
    "enabled": True,
    "wake_up_time": "07:00",
    "sunrise_minutes": 15,
    "is_home": True,
}

# --- TILSTAND I RAM ---
state_lock = threading.Lock()
stop_event = threading.Event()

light_states = {name: False for name in LIGHT_NAMES}
manual_brightness = False

is_dimming = False
dim_direction = -1

zb_pressed = False
zb_hold_triggered = False
zb_hold_timer: threading.Timer | None = None
zb_watchdog_timer: threading.Timer | None = None

alarm_cfg = dict(DEFAULT_ALARM)
last_sunrise_date: str | None = None
presence_api_key = ""


# --- API-NØGLE FRA .env / MILJØ ---
def load_api_key() -> None:
    global presence_api_key
    key = os.environ.get("PRESENCE_API_KEY", "").strip()
    if not key and ENV_FILE.exists():
        for line in ENV_FILE.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            if k.strip() == "PRESENCE_API_KEY":
                key = v.strip().strip('"').strip("'")
                break
    presence_api_key = key
    if not presence_api_key:
        print("Advarsel: PRESENCE_API_KEY mangler i .env — /api/presence afviser alle kald")


def is_authorized(headers) -> bool:
    if not presence_api_key:
        return False
    token = headers.get("X-API-Key", "").strip()
    if not token:
        auth = headers.get("Authorization", "").strip()
        if auth.lower().startswith("bearer "):
            token = auth[7:].strip()
    return bool(token) and hmac.compare_digest(token, presence_api_key)


def parse_bool(value) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        v = value.strip().lower()
        if v in ("true", "1", "yes", "ja"):
            return True
        if v in ("false", "0", "no", "nej"):
            return False
    raise ValueError("Feltet 'home' skal være true eller false")


# --- ALARM & TILSTEDEVÆRELSE (PERSISTENT) ---
def load_alarm_config() -> None:
    global alarm_cfg
    if ALARM_FILE.exists():
        try:
            loaded = json.loads(ALARM_FILE.read_text(encoding="utf-8"))
            alarm_cfg = {
                "enabled": bool(loaded.get("enabled", True)),
                "wake_up_time": str(loaded.get("wake_up_time", "07:00")),
                "sunrise_minutes": max(1, min(120, int(loaded.get("sunrise_minutes", 15)))),
                "is_home": bool(loaded.get("is_home", True)),
            }
            return
        except (ValueError, OSError):
            pass
    alarm_cfg = dict(DEFAULT_ALARM)
    save_alarm_config()


def save_alarm_config() -> None:
    ALARM_FILE.write_text(json.dumps(alarm_cfg, indent=2), encoding="utf-8")


def update_alarm_config(enabled: bool, wake_up_time: str, sunrise_minutes: int) -> None:
    global last_sunrise_date
    parts = wake_up_time.strip().split(":")
    if len(parts) != 2:
        raise ValueError("Ugyldigt tidsformat (brug HH:MM)")
    h, m = int(parts[0]), int(parts[1])
    if not (0 <= h <= 23 and 0 <= m <= 59):
        raise ValueError("Ugyldigt klokkeslæt")
    formatted_time = f"{h:02d}:{m:02d}"
    minutes = max(1, min(120, int(sunrise_minutes)))

    with state_lock:
        alarm_cfg["enabled"] = bool(enabled)
        alarm_cfg["wake_up_time"] = formatted_time
        alarm_cfg["sunrise_minutes"] = minutes
        save_alarm_config()
        sunrise_h, _ = get_schedule_hours_locked()
        if get_time_in_hours() < sunrise_h:
            last_sunrise_date = None
        print(f"[Alarm] Opdateret: {alarm_cfg}")


def set_presence_locked(home: bool, source: str, client: mqtt.Client) -> None:
    global manual_brightness, is_dimming
    changed = (alarm_cfg["is_home"] != home)
    alarm_cfg["is_home"] = home
    if changed:
        save_alarm_config()

    if not home:
        manual_brightness = False
        if is_dimming:
            is_dimming = False
            publish_to_lights(client, {"brightness_move": 0})
        if any(light_states.values()):
            for light in LIGHT_NAMES:
                light_states[light] = False
            publish_to_lights(client, {"state": "OFF", "transition": 1})
            print(f"[Presence] Ude ({source}) -> Slukker lys og pauser morgenrutine")
        elif changed:
            print(f"[Presence] Ude ({source}) -> Pauser morgenrutine")
    else:
        if changed:
            print(f"[Presence] Hjemme ({source}) -> Genaktiverer morgenrutine")


# --- DØGNRYTME-MATEMATIK ---
def get_time_in_hours() -> float:
    now = datetime.now()
    seconds = now.minute * 60.0 + now.second + now.microsecond * 1e-6
    return (now.hour + seconds / 3600.0) % 24.0


def get_schedule_hours_locked() -> tuple[float, float]:
    h, m = map(int, alarm_cfg["wake_up_time"].split(":"))
    wake_up_h = h + m / 60.0
    sunrise_h = max(0.0, wake_up_h - alarm_cfg["sunrise_minutes"] / 60.0)
    return sunrise_h, wake_up_h


def get_color_temp(x: float, y1: float = 500.0, y2: float = 154.0) -> int:
    return int((y2 - y1) * np.clip(x, 0.0, 1.0) + y1)


def get_brightness(x: float, y1: float = 0.0, y2: float = 254.0) -> int:
    return max(1, int((y2 - y1) * np.clip(x, 0.0, 1.0) + y1))


def color_rythme(t: float, sunrise_h: float, wake_up_h: float) -> float:
    if t < sunrise_h:
        return 0.0
    elif t < wake_up_h:
        span = max(wake_up_h - sunrise_h, 1e-6)
        return (t - sunrise_h) / span
    elif t < 16.0:
        return 1.0
    elif t < READ_START:
        return 1.0 - (t - 16.0) / (READ_START - 16.0)
    return 0.0


def brightness_rythme(t: float, sunrise_h: float, wake_up_h: float) -> float:
    if t < sunrise_h:
        return NIGHT_LUX
    elif t < wake_up_h:
        span = max(wake_up_h - sunrise_h, 1e-6)
        progress = (t - sunrise_h) / span
        return 0.01 + progress * (1.0 - 0.01)
    elif t < 16.0:
        return 1.0
    elif t < READ_START:
        return 1.0 + (READ_LUX - 1.0) * (t - 16.0) / (READ_START - 16.0)
    elif t < READ_STOP:
        return READ_LUX + (NIGHT_LUX - READ_LUX) * (t - READ_START) / (READ_STOP - READ_START)
    return NIGHT_LUX


def current_light_params_locked(transition: int = 1) -> dict:
    t = get_time_in_hours()
    sunrise_h, wake_up_h = get_schedule_hours_locked()
    return {
        "brightness": get_brightness(brightness_rythme(t, sunrise_h, wake_up_h)),
        "color_temp": get_color_temp(color_rythme(t, sunrise_h, wake_up_h)),
        "transition": transition,
    }


def publish_to_lights(client: mqtt.Client, payload: dict, only_if_on: bool = False) -> None:
    for light in LIGHT_NAMES:
        if only_if_on and not light_states.get(light, False):
            continue
        client.publish(f"{BASE_TOPIC}/{light}/set", json.dumps(payload))


# --- FÆLLES LYS-HANDLINGER (kaldes med state_lock) ---
def mark_home_on_physical_press(source: str) -> None:
    if not alarm_cfg["is_home"]:
        alarm_cfg["is_home"] = True
        save_alarm_config()
        print(f"[Presence] Fysisk tryk ({source}) -> Sætter status til Hjemme")


def toggle_lights(client: mqtt.Client, source: str) -> None:
    global manual_brightness, is_dimming
    mark_home_on_physical_press(source)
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
        params = current_light_params_locked(transition=1)
        params["state"] = "ON"
        print(f"[{source}] Kort tryk -> Tænder på døgnrytme: {params}")
        for light in LIGHT_NAMES:
            light_states[light] = True
        publish_to_lights(client, params)


def start_dimming(client: mqtt.Client, source: str) -> None:
    global is_dimming, dim_direction, manual_brightness
    mark_home_on_physical_press(source)
    if is_dimming:
        return

    is_dimming = True
    manual_brightness = True

    if not any(light_states.values()):
        dim_direction = 1
        params = current_light_params_locked(transition=0)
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

    for light in LIGHT_NAMES:
        if msg.topic == f"{BASE_TOPIC}/{light}" and "state" in data:
            with state_lock:
                light_states[light] = (data["state"] == "ON")
            return

    if msg.topic == f"{BASE_TOPIC}/{ZB_SWITCH_NAME}" and data.get("action") == "toggle":
        with state_lock:
            if not zb_pressed:
                zb_pressed = True
                zb_hold_triggered = False
                cancel_zb_timers()
                zb_hold_timer = threading.Timer(HOLD_THRESHOLD_SEC, on_zb_hold_timeout, args=[client])
                zb_hold_timer.start()
            else:
                cancel_zb_timers()
                was_hold = zb_hold_triggered
                zb_pressed = False
                zb_hold_triggered = False
                if was_hold:
                    stop_dimming(client, ZB_SWITCH_NAME)
                else:
                    toggle_lights(client, ZB_SWITCH_NAME)
        return

    if msg.topic == f"{BASE_TOPIC}/{HUE_SWITCH_NAME}":
        action = data.get("action")
        if not action:
            return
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


# --- LOKAL MOBIL-WEBSIDE & API (PORT 8081) ---
class ReusableHTTPServer(ThreadingHTTPServer):
    allow_reuse_address = True
    mqtt_client: mqtt.Client


def render_page(notice: str = "") -> str:
    with state_lock:
        cfg = dict(alarm_cfg)
        params = current_light_params_locked()
        sunrise_h, _ = get_schedule_hours_locked()
        lights_on = any(light_states.values())

    start_h = int(sunrise_h)
    start_m = int(round((sunrise_h - start_h) * 60))
    if start_m == 60:
        start_h = (start_h + 1) % 24
        start_m = 0
    start_str = f"{start_h:02d}:{start_m:02d}"
    bri_pct = round(params["brightness"] / 254 * 100)
    checked = "checked" if cfg["enabled"] else ""
    notice_html = f'<p class="notice">{html.escape(notice)}</p>' if notice else ""

    is_home = cfg["is_home"]
    badge_cls = "badge-home" if is_home else "badge-away"
    badge_txt = "Hjemme" if is_home else "Ude (morgenlys sat på pause)"
    next_home_val = "false" if is_home else "true"
    presence_btn_txt = "Skift til Ude (sluk lys)" if is_home else "Skift til Hjemme"

    return f"""<!doctype html>
<html lang="da">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>Morgenlys</title>
  <style>
    body {{ font-family: -apple-system, system-ui, sans-serif; background: #121214; color: #f1f1f4;
            max-width: 420px; margin: 24px auto; padding: 0 18px; }}
    h1 {{ font-size: 1.5rem; margin-bottom: 16px; }}
    .card {{ background: #1e1e24; border-radius: 14px; padding: 18px; margin-bottom: 16px; }}
    label {{ display: block; margin-top: 14px; font-size: 0.95rem; color: #b8b8c4; }}
    input[type="time"], input[type="number"] {{
      width: 100%; box-sizing: border-box; margin-top: 6px; padding: 12px;
      border-radius: 10px; border: 1px solid #353542; background: #121214;
      color: #fff; font-size: 1.1rem;
    }}
    .toggle {{ display: flex; align-items: center; justify-content: space-between; margin-top: 0; color: #fff; }}
    input[type="checkbox"] {{ width: 24px; height: 24px; accent-color: #f59e0b; }}
    button {{ width: 100%; margin-top: 16px; padding: 14px; border: none; border-radius: 10px;
              background: #f59e0b; color: #121214; font-size: 1.05rem; font-weight: 600; cursor: pointer; }}
    button.secondary {{ background: #2d2d38; color: #f1f1f4; }}
    .badge {{ display: inline-block; padding: 6px 12px; border-radius: 999px; font-size: 0.9rem; font-weight: 600; }}
    .badge-home {{ background: #1f3a29; color: #9ae6b4; }}
    .badge-away {{ background: #4a2323; color: #feb2b2; }}
    .meta {{ font-size: 0.9rem; color: #a0a0b0; line-height: 1.6; }}
    .notice {{ background: #1f3a29; color: #9ae6b4; padding: 10px 12px; border-radius: 8px; }}
  </style>
</head>
<body>
  <h1>Morgenlys & Døgnrytme</h1>
  {notice_html}
  <form class="card" method="POST" action="/presence">
    <div class="toggle">
      <span>Status</span>
      <span class="badge {badge_cls}">{badge_txt}</span>
    </div>
    <input type="hidden" name="home" value="{next_home_val}">
    <button type="submit" class="secondary">{presence_btn_txt}</button>
  </form>
  <form class="card" method="POST" action="/">
    <label class="toggle">
      <span>Morgenlys aktivt</span>
      <input type="checkbox" name="enabled" value="1" {checked}>
    </label>
    <label>Vågne-tidspunkt (fuldt lys)
      <input type="time" name="wake_up_time" value="{html.escape(cfg['wake_up_time'])}" required>
    </label>
    <label>Solopgangsvarighed (minutter)
      <input type="number" name="sunrise_minutes" min="1" max="120" value="{cfg['sunrise_minutes']}" required>
    </label>
    <button type="submit">Gem morgenrutine</button>
  </form>
  <div class="card meta">
    <div><strong>Solopgang starter:</strong> kl. {start_str}</div>
    <div><strong>Døgnrytme lige nu:</strong> {bri_pct}% lysstyrke ({params['brightness']}/254), {params['color_temp']} mired</div>
    <div><strong>Lamper lige nu:</strong> {"Tændt" if lights_on else "Slukket"}</div>
  </div>
</body>
</html>"""


class AlarmHandler(BaseHTTPRequestHandler):
    def log_message(self, format, *args):
        pass

    def send_html(self, body: str, status: int = 200) -> None:
        encoded = body.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(encoded)))
        self.end_headers()
        self.wfile.write(encoded)

    def send_json(self, obj: dict, status: int = 200) -> None:
        encoded = json.dumps(obj).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(encoded)))
        self.end_headers()
        self.wfile.write(encoded)

    def require_api_key(self) -> bool:
        if not presence_api_key:
            self.send_json({"error": "PRESENCE_API_KEY er ikke konfigureret på serveren"}, status=503)
            return False
        if not is_authorized(self.headers):
            self.send_json({"error": "Ugyldig eller manglende API-nøgle"}, status=401)
            return False
        return True

    def do_GET(self):
        if self.path == "/api/presence":
            if not self.require_api_key():
                return
            with state_lock:
                self.send_json({"is_home": alarm_cfg["is_home"]})
            return

        if self.path == "/api/alarm":
            with state_lock:
                payload = dict(alarm_cfg)
            self.send_json(payload)
            return

        self.send_html(render_page())

    def do_POST(self):
        length = int(self.headers.get("Content-Length", "0"))
        raw = self.rfile.read(length).decode("utf-8")

        if self.path == "/api/presence":
            if not self.require_api_key():
                return
            try:
                data = json.loads(raw)
                if "home" not in data:
                    raise ValueError("Mangler feltet 'home'")
                home = parse_bool(data["home"])
                source = str(data.get("source", "api"))[:32]
            except (ValueError, json.JSONDecodeError) as e:
                self.send_json({"error": str(e)}, status=400)
                return

            with state_lock:
                set_presence_locked(home, source, self.server.mqtt_client)
                is_home = alarm_cfg["is_home"]
            self.send_json({"is_home": is_home, "source": source})
            return

        if self.path == "/presence":
            form = parse_qs(raw)
            try:
                home = parse_bool(form.get("home", ["true"])[0])
            except ValueError:
                home = True
            with state_lock:
                set_presence_locked(home, "web", self.server.mqtt_client)
            self.send_response(303)
            self.send_header("Location", "/")
            self.end_headers()
            return

        if self.path == "/api/alarm":
            try:
                data = json.loads(raw)
                with state_lock:
                    cur = dict(alarm_cfg)
                update_alarm_config(
                    enabled=data.get("enabled", cur["enabled"]),
                    wake_up_time=data.get("wake_up_time", cur["wake_up_time"]),
                    sunrise_minutes=data.get("sunrise_minutes", cur["sunrise_minutes"]),
                )
                with state_lock:
                    self.send_json(dict(alarm_cfg))
            except (ValueError, json.JSONDecodeError) as e:
                self.send_json({"error": str(e)}, status=400)
            return

        form = parse_qs(raw)
        try:
            update_alarm_config(
                enabled="enabled" in form,
                wake_up_time=form.get("wake_up_time", ["07:00"])[0],
                sunrise_minutes=int(form.get("sunrise_minutes", ["15"])[0]),
            )
            self.send_html(render_page("Morgenrutine gemt!"))
        except ValueError as e:
            self.send_html(render_page(f"Fejl: {e}"), status=400)


# --- HOVEDPROGRAM ---
def handle_exit(signum, frame):
    stop_event.set()


if __name__ == "__main__":
    load_api_key()
    load_alarm_config()
    signal.signal(signal.SIGINT, handle_exit)
    signal.signal(signal.SIGTERM, handle_exit)

    client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2)
    client.on_connect = on_connect
    client.on_message = on_message
    client.connect(MQTT_HOST, MQTT_PORT, keepalive=60)
    client.loop_start()

    web_server = ReusableHTTPServer(("0.0.0.0", WEB_PORT), AlarmHandler)
    web_server.mqtt_client = client
    web_thread = threading.Thread(target=web_server.serve_forever, daemon=True)
    web_thread.start()
    print(f"Morgenlys-webside startet på http://192.168.50.162:{WEB_PORT}")

    try:
        while not stop_event.wait(LOOP_INTERVAL_SEC):
            now = datetime.now()
            today_str = now.strftime("%Y-%m-%d")
            t = get_time_in_hours()

            with state_lock:
                sunrise_h, wake_up_h = get_schedule_hours_locked()
                in_sunrise = sunrise_h <= t < wake_up_h

                # 1. Start automatisk morgenlys én gang pr. dag ved solopgang (kun når hjemme)
                if alarm_cfg["enabled"] and alarm_cfg["is_home"] and in_sunrise and last_sunrise_date != today_str:
                    last_sunrise_date = today_str
                    manual_brightness = False
                    if not any(light_states.values()):
                        params = current_light_params_locked(transition=2)
                        params["state"] = "ON"
                        for light in LIGHT_NAMES:
                            light_states[light] = True
                        publish_to_lights(client, params)
                        print(f"[Alarm] Starter solopgang: {params}")
                        continue

                # 2. Opdater tændte lamper løbende efter døgnrytmen
                if any(light_states.values()) and not is_dimming:
                    transition = LOOP_INTERVAL_SEC if in_sunrise else 2
                    params = current_light_params_locked(transition=transition)
                    if manual_brightness:
                        params.pop("brightness")
                    publish_to_lights(client, params, only_if_on=True)
    finally:
        with state_lock:
            cancel_zb_timers()
        web_server.shutdown()
        web_server.server_close()
        client.loop_stop()
        client.disconnect()