#!/usr/bin/env python3
"""Son-of-Ping: ARP/MAC presence with 24h history and MQTT binary sensors.

Configure devices via devices.json (see devices.example.json).
MQTT credentials via /etc/sonofping-mqtt.env (see sonofping-mqtt.env.example).
"""

from __future__ import annotations

import json
import os
import socket
import struct
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from html import escape
from pathlib import Path
from zoneinfo import ZoneInfo

try:
    import paho.mqtt.client as mqtt
except ImportError:  # pragma: no cover
    mqtt = None

SCRIPT_DIR = Path(__file__).resolve().parent
CONFIG_CANDIDATES = (
    Path(os.environ.get("SONOFPING_DEVICES", "")),
    Path("/etc/sonofping-devices.json"),
    SCRIPT_DIR / "devices.json",
    SCRIPT_DIR / "devices.example.json",
)
OUT = Path(os.environ.get("SONOFPING_HTML", "/var/www/html/index.html"))
JSON_OUT = Path(os.environ.get("SONOFPING_JSON", "/var/www/html/presence.json"))
HIST = Path(os.environ.get("SONOFPING_HIST", "/var/lib/phone-status.json"))
MQTT_ENV = Path(os.environ.get("SONOFPING_MQTT_ENV", "/etc/sonofping-mqtt.env"))
GAP = 90
MQTT_DISCOVERY_PREFIX = "homeassistant"
MQTT_STATE_PREFIX = "sonofping/presence"
MONTHS_DE = (
    "Jan.",
    "Feb.",
    "März",
    "Apr.",
    "Mai",
    "Juni",
    "Juli",
    "Aug.",
    "Sept.",
    "Okt.",
    "Nov.",
    "Dez.",
)

_mqtt_client = None
_mqtt_discovered = False
last_match: dict[str, datetime] = {}


def load_config() -> dict:
    for path in CONFIG_CANDIDATES:
        if not path or str(path) == "." or not path.exists():
            continue
        data = json.loads(path.read_text(encoding="utf-8"))
        data["_config_path"] = str(path)
        return data
    raise FileNotFoundError(
        "No devices config found. Copy devices.example.json to devices.json "
        "or /etc/sonofping-devices.json"
    )


CFG = load_config()
IFACE = CFG.get("iface", "wlan0")
MQTT_HOST = CFG.get("mqtt_host", "127.0.0.1")
MQTT_PORT = int(CFG.get("mqtt_port", 1883))
PUBLIC_URL = CFG.get("public_url", "http://127.0.0.1/")
TZ = ZoneInfo(CFG.get("timezone", "Europe/Berlin"))
HOLD = timedelta(minutes=int(CFG.get("hold_minutes", 3)))
PHONES = tuple(
    (p["name"], p["ip"], p["mac"].lower(), p.get("slug") or p["name"].lower().replace(" ", "_"))
    for p in CFG["phones"]
)
PHONE_SLUGS = {ip: slug for _name, ip, _mac, slug in PHONES}


def ping(ip: str) -> bool:
    proc = subprocess.run(
        ["ping", "-c", "1", "-W", "2", ip],
        capture_output=True,
        text=True,
    )
    return proc.returncode == 0


def broadcast_arp(ip: str) -> str | None:
    proc = subprocess.run(
        ["arping", "-f", "-c", "2", "-w", "2", "-I", IFACE, ip],
        capture_output=True,
        text=True,
    )
    text = proc.stdout + "\n" + proc.stderr
    if "Received 0 response" in text:
        return None
    start = text.find("[")
    end = text.find("]", start + 1)
    if start < 0 or end < 0:
        return None
    return text[start + 1 : end].lower()


def mac_bytes(text: str) -> bytes:
    return bytes.fromhex(text.replace(":", ""))


def mac_text(raw: bytes) -> str:
    return ":".join(f"{byte:02x}" for byte in raw)


def iface_mac() -> str:
    return Path(f"/sys/class/net/{IFACE}/address").read_text().strip()


def iface_ip() -> str:
    out = subprocess.check_output(["ip", "-4", "-br", "addr", "show", "dev", IFACE], text=True)
    return out.split()[2].split("/")[0]


def unicast_arp(ip: str, mac: str) -> str | None:
    src_mac = iface_mac()
    src_ip = iface_ip()
    frame = mac_bytes(mac) + mac_bytes(src_mac) + struct.pack("!H", 0x0806)
    frame += struct.pack("!HHBBH", 1, 0x0800, 6, 4, 1)
    frame += mac_bytes(src_mac) + socket.inet_aton(src_ip)
    frame += mac_bytes(mac) + socket.inet_aton(ip)
    sock = socket.socket(socket.AF_PACKET, socket.SOCK_RAW, socket.htons(0x0806))
    try:
        sock.bind((IFACE, 0))
        sock.settimeout(2.5)
        for _ in range(3):
            sock.send(frame)
        want = socket.inet_aton(ip)
        while True:
            packet = sock.recv(2048)
            if len(packet) < 42 or packet[12:14] != b"\x08\x06":
                continue
            oper = struct.unpack("!H", packet[20:22])[0]
            if oper == 2 and packet[28:32] == want:
                return mac_text(packet[22:28])
    except socket.timeout:
        return None
    finally:
        sock.close()


def neigh_arp(ip: str, expect: str) -> str | None:
    proc = subprocess.run(["ip", "neigh", "show", ip], capture_output=True, text=True)
    text = proc.stdout.lower()
    if expect not in text:
        return None
    if any(state in text for state in ("reachable", "delay", "probe")):
        return expect
    return None


def arp(ip: str, expect: str) -> str | None:
    found = broadcast_arp(ip)
    if found:
        return found
    found = unicast_arp(ip, expect)
    if found:
        return found
    return neigh_arp(ip, expect)


def probe(name: str, ip: str, expect: str, slug: str) -> dict:
    with ThreadPoolExecutor(max_workers=2) as pool:
        ping_fut = pool.submit(ping, ip)
        arp_fut = pool.submit(arp, ip, expect)
        ping_ok = ping_fut.result()
        mac = arp_fut.result()
    return {
        "name": name,
        "ip": ip,
        "expect": expect,
        "slug": slug,
        "ping_ok": ping_ok,
        "mac": mac,
        "mac_ok": bool(mac) and mac == expect,
    }


def present(row: dict, now: datetime) -> bool:
    if row["mac_ok"]:
        last_match[row["ip"]] = now
        return True
    seen = last_match.get(row["ip"])
    return bool(seen) and now - seen <= HOLD


def cell(ok: bool, yes: str, no: str) -> str:
    color = "#4ade80" if ok else "#94a3b8"
    label = yes if ok else no
    return f'<span style="color:{color};font-weight:650">{label}</span>'


def load_samples() -> list:
    if not HIST.exists():
        return []
    try:
        return json.loads(HIST.read_text(encoding="utf-8")).get("samples", [])
    except (OSError, json.JSONDecodeError):
        return []


def record(rows: list, now: datetime) -> list:
    cutoff = (now - timedelta(hours=24)).timestamp()
    samples = [item for item in load_samples() if item.get("t", 0) >= cutoff]
    samples.append(
        {
            "t": now.timestamp(),
            "s": {row["ip"]: 1 if row["here"] else 0 for row in rows},
        }
    )
    HIST.parent.mkdir(parents=True, exist_ok=True)
    tmp = HIST.with_suffix(".tmp")
    tmp.write_text(json.dumps({"samples": samples}), encoding="utf-8")
    tmp.replace(HIST)
    return samples


def state_segments(samples: list, ip: str, now: datetime) -> list:
    """Continuous da/weg segments for the last 24 hours."""
    start = (now - timedelta(hours=24)).timestamp()
    end = now.timestamp()
    points = [(item["t"], int(item.get("s", {}).get(ip, 0))) for item in samples if item.get("t", 0) >= start]
    if not points:
        return [("weg", start, end)]

    events = []
    first_t, first_state = points[0]
    if first_t > start:
        events.append((start, first_state))
    events.append((first_t, first_state))

    for index in range(1, len(points)):
        prev_t, prev_state = points[index - 1]
        cur_t, cur_state = points[index]
        if cur_t - prev_t > GAP:
            events.append((prev_t + min(GAP, cur_t - prev_t), prev_state))
        if cur_state != prev_state or cur_t - prev_t > GAP:
            events.append((cur_t, cur_state))

    last_t, last_state = points[-1]
    if end > last_t:
        events.append((end, last_state))

    segments = []
    for index, (stamp, state) in enumerate(events):
        label = "da" if state else "weg"
        nxt = events[index + 1][0] if index + 1 < len(events) else end
        if nxt <= stamp:
            continue
        if segments and segments[-1][0] == label:
            segments[-1] = (label, segments[-1][1], nxt)
        else:
            segments.append((label, stamp, nxt))
    if not segments:
        return [("weg", start, end)]
    if segments[0][1] > start:
        segments.insert(0, (segments[0][0], start, segments[0][1]))
        if len(segments) > 1 and segments[0][0] == segments[1][0]:
            segments[1] = (segments[1][0], start, segments[1][2])
            segments.pop(0)
    return segments


def render_bar(segments: list, start: float, end: float) -> str:
    span = max(end - start, 1.0)
    parts = []
    for label, seg_start, seg_end in segments:
        width_pct = max((seg_end - seg_start) / span * 100.0, 0.0)
        if width_pct <= 0:
            continue
        css = "da" if label == "da" else "weg"
        text = escape(label) if width_pct >= 3.5 else ""
        parts.append(f'<div class="seg {css}" style="width:{width_pct:.3f}%">{text}</div>')
    return '<div class="histbar">' + "".join(parts) + "</div>"


def format_day_label(moment: datetime) -> str:
    return f"{moment.day}. {MONTHS_DE[moment.month - 1]}"


def axis_labels(now: datetime) -> str:
    start = now - timedelta(hours=24)
    end = now
    first_tick = start.replace(minute=0, second=0, microsecond=0) + timedelta(hours=1)
    while first_tick.hour % 4 != 0:
        first_tick += timedelta(hours=1)
    ticks = []
    moment = first_tick
    while moment < end - timedelta(minutes=20):
        ticks.append(moment)
        moment += timedelta(hours=4)

    labels = []
    prev_day = start.date()
    for tick in ticks:
        left_pct = (tick.timestamp() - start.timestamp()) / (end.timestamp() - start.timestamp()) * 100.0
        if tick.date() != prev_day:
            text = format_day_label(tick)
            cls = "axistick date"
            prev_day = tick.date()
        else:
            text = f"{tick.hour}:{tick.minute:02d}"
            cls = "axistick"
        labels.append(f'<span class="{cls}" style="left:{left_pct:.2f}%">{escape(text)}</span>')
    return '<div class="axis">' + "".join(labels) + "</div>"


def history_block(samples: list, now: datetime) -> str:
    start = (now - timedelta(hours=24)).timestamp()
    end = now.timestamp()
    rows = []
    for name, ip, _mac, _slug in PHONES:
        segments = state_segments(samples, ip, now)
        rows.append(
            "<div class='histrow'>"
            f"<div class='histname'>{escape(name)}</div>"
            f"{render_bar(segments, start, end)}"
            "</div>"
        )
    return (
        "<h2>24 Stunden</h2>"
        "<section class='card histcard'>"
        + "".join(rows)
        + axis_labels(now)
        + "</section>"
    )


def render(rows: list, samples: list, now: datetime) -> str:
    body = []
    for row in rows:
        if row["mac_ok"]:
            mac_text_value = row["mac"]
            mac_color = "#e2e8f0"
        elif row["mac"]:
            mac_text_value = row["mac"] + " (erwartet " + row["expect"] + ")"
            mac_color = "#fb923c"
        else:
            mac_text_value = "—"
            mac_color = "#94a3b8"
        body.append(
            "<tr>"
            f"<td>{escape(row['name'])}</td>"
            f"<td>{escape(row['ip'])}</td>"
            f"<td>{cell(row['here'], 'da', 'weg')}</td>"
            f"<td>{cell(bool(row['mac']), 'ja', 'nein')}</td>"
            f"<td>{cell(row['ping_ok'], 'ja', 'nein')}</td>"
            f"<td style='color:{mac_color}'>{escape(mac_text_value)}</td>"
            "</tr>"
        )
    charts = history_block(samples, now)
    return f"""<!DOCTYPE html>
<html lang="de">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta http-equiv="refresh" content="20">
<title>Son-of-Ping</title>
<style>
body {{ font-family: sans-serif; background:#111; color:#eee; margin:2rem; }}
h1 {{ font-weight:600; margin-bottom:0.2rem; }}
h2 {{ font-weight:600; margin:2rem 0 0.8rem; }}
p {{ color:#94a3b8; }}
table {{ border-collapse:collapse; width:100%; max-width:980px; margin-top:1.2rem; }}
th, td {{ text-align:left; padding:0.7rem 0.8rem; border-bottom:1px solid #243044; vertical-align:top; }}
th {{ color:#94a3b8; font-weight:600; font-size:0.85rem; }}
form {{ margin:0 0 1.2rem; }}
button {{ background:#7f1d1d; color:#fff; border:0; border-radius:10px; padding:0.7rem 1.2rem; font-size:1rem; }}
.card {{ max-width:980px; background:#181818; border-radius:12px; padding:0.75rem 0.9rem 0.85rem; margin-bottom:0.7rem; }}
.histcard {{ padding-top:0.9rem; padding-bottom:0.55rem; }}
.histrow {{ margin-bottom:0.85rem; }}
.histrow:last-of-type {{ margin-bottom:0.35rem; }}
.histname {{ color:#e2e8f0; font-size:0.92rem; font-weight:600; margin-bottom:0.28rem; }}
.histbar {{ display:flex; width:100%; height:28px; border-radius:6px; overflow:hidden; background:#1c2433; }}
.seg {{ display:flex; align-items:center; justify-content:flex-start; box-sizing:border-box; padding:0 0.45rem; font-size:0.78rem; font-weight:650; color:#fff; white-space:nowrap; overflow:hidden; min-width:0; }}
.seg.da {{ background:#4ade80; color:#052e16; }}
.seg.weg {{ background:#3f4b5f; color:#e2e8f0; }}
.axis {{ position:relative; height:1.35rem; margin-top:0.35rem; color:#94a3b8; font-size:0.78rem; }}
.axistick {{ position:absolute; transform:translateX(-50%); white-space:nowrap; }}
.axistick.date {{ font-weight:700; color:#cbd5e1; }}
</style>
</head>
<body>
<form method="post" action="/shutoff" onsubmit="return confirm('Son-of-Ping wirklich ausschalten?');">
<input type="hidden" name="confirm" value="ja">
<button type="submit">Shutoff</button>
</form>
<h1>Son-of-Ping</h1>
<p id="next">Next refresh in 20</p>
<script>
let left = 20;
const el = document.getElementById("next");
setInterval(() => {{
  left = Math.max(0, left - 1);
  el.textContent = "Next refresh in " + left;
}}, 1000);
</script>
<table>
<thead><tr><th>Handy</th><th>IP</th><th>Anwesenheit</th><th>ARP</th><th>Ping</th><th>MAC</th></tr></thead>
<tbody>
{''.join(body)}
</tbody>
</table>
{charts}
</body>
</html>
"""


def write_presence_json(rows: list, now: datetime) -> dict:
    phones = {}
    for row in rows:
        slug = row["slug"]
        home = bool(row["here"])
        phones[slug] = {
            "name": row["name"],
            "ip": row["ip"],
            "mac": row["expect"],
            "home": home,
            "state": "da" if home else "weg",
            "arp": bool(row["mac"]),
            "ping": bool(row["ping_ok"]),
        }
    payload = {
        "updated": now.isoformat(),
        "source": "son-of-ping",
        "host": socket.gethostname(),
        "phones": phones,
    }
    tmp = JSON_OUT.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    tmp.replace(JSON_OUT)
    return phones


def load_mqtt_auth() -> tuple[str, str]:
    user = os.environ.get("MQTT_USER", "sonofping")
    password = os.environ.get("MQTT_PASSWORD", "")
    if MQTT_ENV.exists():
        for line in MQTT_ENV.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, value = line.split("=", 1)
            if key.strip() == "MQTT_USER":
                user = value.strip().strip('"').strip("'")
            elif key.strip() == "MQTT_PASSWORD":
                password = value.strip().strip('"').strip("'")
    if not password:
        raise RuntimeError(
            f"MQTT password missing. Set MQTT_PASSWORD or create {MQTT_ENV} "
            "(see sonofping-mqtt.env.example)."
        )
    return user, password


def mqtt_connect():
    global _mqtt_client
    if mqtt is None:
        return None
    if _mqtt_client is not None:
        return _mqtt_client
    user, password = load_mqtt_auth()
    client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id="son-of-ping")
    client.username_pw_set(user, password)
    client.connect(MQTT_HOST, MQTT_PORT, keepalive=60)
    client.loop_start()
    _mqtt_client = client
    return client


def mqtt_publish_discovery(client) -> None:
    global _mqtt_discovered
    if _mqtt_discovered:
        return
    device = {
        "identifiers": ["son_of_ping"],
        "name": "Son-of-Ping",
        "manufacturer": "SoP",
        "model": "Raspberry Pi Zero W",
        "configuration_url": PUBLIC_URL,
    }
    for name, ip, _mac, slug in PHONES:
        topic = f"{MQTT_DISCOVERY_PREFIX}/binary_sensor/sop_{slug}/config"
        payload = {
            "name": f"SoP {name}",
            "unique_id": f"sop_presence_{slug}",
            "state_topic": f"{MQTT_STATE_PREFIX}/{slug}",
            "payload_on": "da",
            "payload_off": "weg",
            "device_class": "presence",
            "availability_topic": f"{MQTT_STATE_PREFIX}/status",
            "payload_available": "online",
            "payload_not_available": "offline",
            "device": device,
        }
        client.publish(topic, json.dumps(payload), retain=True)
    client.publish(f"{MQTT_STATE_PREFIX}/status", "online", retain=True)
    _mqtt_discovered = True


def mqtt_publish_states(phones: dict) -> None:
    try:
        client = mqtt_connect()
        if client is None:
            return
        mqtt_publish_discovery(client)
        for slug, info in phones.items():
            client.publish(f"{MQTT_STATE_PREFIX}/{slug}", info["state"], retain=True)
        client.publish(f"{MQTT_STATE_PREFIX}/status", "online", retain=True)
    except Exception as exc:
        print(f"mqtt: {exc}", flush=True)


def once() -> None:
    now = datetime.now(TZ)
    with ThreadPoolExecutor(max_workers=max(1, len(PHONES))) as pool:
        rows = list(pool.map(lambda item: probe(*item), PHONES))
    for row in rows:
        row["here"] = present(row, now)
    samples = record(rows, now)
    html = render(rows, samples, now)
    OUT.parent.mkdir(parents=True, exist_ok=True)
    tmp = OUT.with_suffix(".html.tmp")
    tmp.write_text(html, encoding="utf-8")
    tmp.replace(OUT)
    phones = write_presence_json(rows, now)
    mqtt_publish_states(phones)


def main() -> None:
    print(f"config: {CFG.get('_config_path')}", flush=True)
    while True:
        try:
            once()
        except Exception as exc:
            print(exc, flush=True)
        time.sleep(20)


if __name__ == "__main__":
    main()
