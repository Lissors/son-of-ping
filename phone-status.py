#!/usr/bin/env python3
"""Son-of-Ping: ARP/MAC presence with 24h history and MQTT binary sensors.

Configure devices via devices.json (see devices.example.json).
MQTT credentials via /etc/sonofping-mqtt.env (see sonofping-mqtt.env.example).
"""

from __future__ import annotations

import json
import os
import signal
import socket
import struct
import subprocess
import time
import urllib.request
import xml.etree.ElementTree as ET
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
SEEN = Path(os.environ.get("SONOFPING_SEEN", "/var/lib/phone-status-seen.json"))
MQTT_ENV = Path(os.environ.get("SONOFPING_MQTT_ENV", "/etc/sonofping-mqtt.env"))
FRITZ_ENV = Path(os.environ.get("SONOFPING_FRITZ_ENV", "/etc/sonofping-fritz.env"))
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
_stop = False
last_match: dict[str, datetime] = {}
last_home: dict[str, bool] = {}
MQTT_EXPIRE_AFTER = 180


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
SALVO_SHOTS = 5
SALVO_GAP_S = 2.0
SALVO_TAIL_S = 4.0
SALVO_RETRY_PAUSE_S = 3.0
SALVO_RETRY_SHOTS = 3
HOLD = timedelta(minutes=int(CFG.get("hold_minutes", 3)))
FAILSAFE = timedelta(
    minutes=max(int(CFG.get("failsafe_minutes", 10)), int(CFG.get("hold_minutes", 3)))
)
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


def mac_bytes(text: str) -> bytes:
    return bytes.fromhex(text.replace(":", ""))


def mac_text(raw: bytes) -> str:
    return ":".join(f"{byte:02x}" for byte in raw)


def iface_mac() -> str:
    return Path(f"/sys/class/net/{IFACE}/address").read_text().strip()


def iface_ip() -> str:
    out = subprocess.check_output(["ip", "-4", "-br", "addr", "show", "dev", IFACE], text=True)
    return out.split()[2].split("/")[0]


def read_arp(sock: socket.socket, want: bytes, seconds: float) -> str | None:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        try:
            packet = sock.recv(2048)
        except socket.timeout:
            continue
        if len(packet) < 42 or packet[12:14] != b"\x08\x06":
            continue
        oper = struct.unpack("!H", packet[20:22])[0]
        if oper == 2 and packet[28:32] == want:
            return mac_text(packet[22:28])
    return None


def send_salvo(sock: socket.socket, frame: bytes, want: bytes, shots: int) -> str | None:
    for _ in range(shots):
        sock.send(frame)
        found = read_arp(sock, want, SALVO_GAP_S)
        if found:
            return found
    return read_arp(sock, want, SALVO_TAIL_S)


def unicast_arp(ip: str, mac: str) -> str | None:
    """Two salvos to the known MAC.

    Five frames, two seconds apart, then a few seconds of listening. The first
    frame can wake the phone. If nothing answers, wait three seconds and send a
    shorter salvo. A reply ends the call at once.
    """
    src_mac = iface_mac()
    src_ip = iface_ip()
    frame = mac_bytes(mac) + mac_bytes(src_mac) + struct.pack("!H", 0x0806)
    frame += struct.pack("!HHBBH", 1, 0x0800, 6, 4, 1)
    frame += mac_bytes(src_mac) + socket.inet_aton(src_ip)
    frame += mac_bytes(mac) + socket.inet_aton(ip)
    sock = socket.socket(socket.AF_PACKET, socket.SOCK_RAW, socket.htons(0x0806))
    want = socket.inet_aton(ip)
    try:
        sock.bind((IFACE, 0))
        sock.settimeout(0.25)
        found = send_salvo(sock, frame, want, SALVO_SHOTS)
        if found:
            return found
        found = read_arp(sock, want, SALVO_RETRY_PAUSE_S)
        if found:
            return found
        return send_salvo(sock, frame, want, SALVO_RETRY_SHOTS)
    finally:
        sock.close()


def arp(ip: str, expect: str) -> str | None:
    found = unicast_arp(ip, expect)
    if found == expect:
        return found
    return None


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


def decide_presence(
    *,
    mac_ok: bool,
    seen: datetime | None,
    now: datetime,
    blind: bool,
    was_home: bool,
    hold: timedelta,
    failsafe: timedelta,
) -> tuple[bool, str]:
    """Uncertain stays home. A fresh MAC is arp. Blind keeps the last state."""
    if mac_ok and not blind:
        return True, "arp"
    if blind:
        return (True, "blind") if was_home else (False, "weg")
    if seen is None:
        return False, "weg"
    age = now - seen
    if age <= hold:
        return True, "hold"
    if age <= failsafe:
        return True, "failsafe"
    return False, "weg"


def load_seen() -> None:
    if not SEEN.exists():
        return
    try:
        data = json.loads(SEEN.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        print(f"seen: {exc}", flush=True)
        return
    for ip, stamp in (data.get("seen") or {}).items():
        try:
            last_match[str(ip)] = datetime.fromisoformat(stamp)
        except (TypeError, ValueError):
            continue
    for ip, home in (data.get("home") or {}).items():
        last_home[str(ip)] = bool(home)


def save_seen() -> None:
    payload = {
        "seen": {ip: stamp.isoformat() for ip, stamp in last_match.items()},
        "home": last_home,
    }
    SEEN.parent.mkdir(parents=True, exist_ok=True)
    tmp = SEEN.with_suffix(".tmp")
    tmp.write_text(json.dumps(payload), encoding="utf-8")
    tmp.replace(SEEN)


def present(row: dict, now: datetime, blind: bool = False) -> str:
    ip = row["ip"]
    if row["mac_ok"] and not blind:
        last_match[ip] = now
    here, basis = decide_presence(
        mac_ok=bool(row["mac_ok"]),
        seen=last_match.get(ip),
        now=now,
        blind=blind,
        was_home=last_home.get(ip, False),
        hold=HOLD,
        failsafe=FAILSAFE,
    )
    if row.get("via") == "wlan" and here:
        basis = "wlan"
    last_home[ip] = here
    row["here"] = here
    row["basis"] = basis
    return basis


def iface_ready() -> bool:
    oper = Path(f"/sys/class/net/{IFACE}/operstate")
    try:
        state = oper.read_text(encoding="utf-8").strip().lower()
    except OSError:
        return True
    return state not in {"down", "lowerlayerdown", "notpresent"}


def empty_row(name: str, ip: str, expect: str, slug: str) -> dict:
    return {
        "name": name,
        "ip": ip,
        "expect": expect,
        "slug": slug,
        "ping_ok": False,
        "mac": None,
        "mac_ok": False,
        "probe_error": False,
    }


def cell(ok: bool, yes: str, no: str) -> str:
    color = "#4ade80" if ok else "#94a3b8"
    label = yes if ok else no
    return f'<span style="color:{color};font-weight:650">{label}</span>'


def presence_cell(row: dict, now: datetime) -> str:
    basis = row.get("basis", "weg")
    seen = last_match.get(row["ip"])
    if basis in ("arp", "hold", "wlan"):
        label, color = "da", "#4ade80"
    elif basis == "failsafe" and seen is not None:
        minutes = max(1, int((now - seen).total_seconds() // 60))
        label, color = f"Halt {minutes} min", "#fbbf24"
    elif basis in ("failsafe", "blind"):
        label, color = "Halt", "#fbbf24"
    else:
        label, color = "weg", "#94a3b8"
    return f'<span style="color:{color};font-weight:650">{escape(label)}</span>'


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
            f"<td>{presence_cell(row, now)}</td>"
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
.actions {{ display:flex; gap:0.7rem; align-items:center; margin:0 0 1.2rem; }}
.actions form {{ margin:0; }}
button {{ background:#7f1d1d; color:#fff; border:0; border-radius:10px; padding:0.7rem 1.2rem; font-size:1rem; }}
button.reset {{ background:#1e3a5f; }}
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
<div class="actions">
<form method="post" action="/shutoff" onsubmit="return confirm('Son-of-Ping wirklich ausschalten?');">
<input type="hidden" name="confirm" value="ja">
<button type="submit">Shutoff</button>
</form>
<form method="post" action="/reboot" onsubmit="return confirm('Son-of-Ping wirklich neu starten?');">
<input type="hidden" name="confirm" value="ja">
<button class="reset" type="submit">Neustart</button>
</form>
</div>
<h1>Son-of-Ping</h1>
<p>Halt: keine frische ARP-Antwort und die Fritzbox sieht das Gerät nicht. Weg erst danach.</p>
<p>ARP grün heißt auch: die Fritzbox hat das Gerät im WLAN.</p>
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
            "basis": row.get("basis", "arp" if home else "weg"),
            "arp": bool(row["mac"]),
            "ping": bool(row["ping_ok"]),
            "wlan": bool(row.get("wlan")),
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
    attach_mqtt_will(client)
    client.connect(MQTT_HOST, MQTT_PORT, keepalive=60)
    client.loop_start()
    _mqtt_client = client
    return client


def attach_mqtt_will(client) -> None:
    client.will_set(f"{MQTT_STATE_PREFIX}/status", "offline", qos=1, retain=True)


def discovery_payload(name: str, slug: str, device: dict) -> dict:
    return {
        "name": f"SoP {name}",
        "unique_id": f"sop_presence_{slug}",
        "state_topic": f"{MQTT_STATE_PREFIX}/{slug}",
        "payload_on": "da",
        "payload_off": "weg",
        "device_class": "presence",
        "availability_topic": f"{MQTT_STATE_PREFIX}/status",
        "payload_available": "online",
        "payload_not_available": "offline",
        "expire_after": MQTT_EXPIRE_AFTER,
        "device": device,
    }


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
        client.publish(topic, json.dumps(discovery_payload(name, slug, device)), retain=True)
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


def load_fritz_auth() -> dict | None:
    if not FRITZ_ENV.exists():
        return None
    values: dict[str, str] = {}
    for line in FRITZ_ENV.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        values[key.strip()] = value.strip().strip('"').strip("'")
    password = values.get("FRITZ_PASSWORD", "")
    if not password:
        return None
    return {
        "host": values.get("FRITZ_HOST", "192.168.2.1"),
        "port": int(values.get("FRITZ_PORT", "49000")),
        "user": values.get("FRITZ_USER", ""),
        "password": password,
    }


def connected_wlan_macs(topo: dict) -> set[str]:
    """MACs whose Fritz mesh link is a live WLAN connection."""
    found: set[str] = set()
    for node in topo.get("nodes") or []:
        macs = []
        device_mac = str(node.get("device_mac_address") or "").lower()
        if device_mac:
            macs.append(device_mac)
        linked = False
        for iface in node.get("node_interfaces") or []:
            iface_mac = str(iface.get("mac_address") or "").lower()
            if iface_mac:
                macs.append(iface_mac)
            for link in iface.get("node_links") or []:
                state = str(link.get("state", "")).upper()
                kind = str(link.get("type", "")).upper()
                if state == "CONNECTED" and kind == "WLAN":
                    linked = True
        if linked:
            found.update(macs)
    return found


def fetch_mesh(auth: dict) -> dict:
    base = f"http://{auth['host']}:{auth['port']}"
    password_mgr = urllib.request.HTTPPasswordMgrWithDefaultRealm()
    password_mgr.add_password(None, base, auth["user"], auth["password"])
    opener = urllib.request.build_opener(urllib.request.HTTPDigestAuthHandler(password_mgr))
    soap = """<?xml version="1.0" encoding="utf-8"?>
<s:Envelope xmlns:s="http://schemas.xmlsoap.org/soap/envelope/" s:encodingStyle="http://schemas.xmlsoap.org/soap/encoding/">
  <s:Body>
    <u:X_AVM-DE_GetMeshListPath xmlns:u="urn:dslforum-org:service:Hosts:1"></u:X_AVM-DE_GetMeshListPath>
  </s:Body>
</s:Envelope>
"""
    req = urllib.request.Request(
        base + "/upnp/control/hosts",
        data=soap.encode("utf-8"),
        headers={
            "Content-Type": 'text/xml; charset="utf-8"',
            "SoapAction": "urn:dslforum-org:service:Hosts:1#X_AVM-DE_GetMeshListPath",
        },
        method="POST",
    )
    with opener.open(req, timeout=8) as resp:
        root = ET.fromstring(resp.read())
    mesh_path = ""
    for elem in root.iter():
        if elem.tag.endswith("MeshListPath") and elem.text:
            mesh_path = elem.text.strip()
            break
    if not mesh_path:
        raise RuntimeError("mesh path missing")
    with opener.open(base + mesh_path, timeout=8) as resp:
        return json.loads(resp.read().decode("utf-8"))


def fritz_wlan_macs() -> set[str] | None:
    auth = load_fritz_auth()
    if auth is None:
        return None
    try:
        return connected_wlan_macs(fetch_mesh(auth))
    except Exception as exc:
        print(f"fritz: {exc.__class__.__name__}", flush=True)
        return None


def apply_wlan(rows: list, connected: set[str] | None) -> None:
    known = connected or set()
    for row in rows:
        seen = row["expect"] in known
        row["wlan"] = seen
        if not seen or row["mac_ok"]:
            continue
        row["mac"] = row["expect"]
        row["mac_ok"] = True
        row["via"] = "wlan"


def safe_probe(item: tuple) -> dict:
    try:
        row = probe(*item)
    except Exception as exc:
        print(f"probe {item[1]}: {exc}", flush=True)
        row = empty_row(*item)
        row["probe_error"] = True
        return row
    row["probe_error"] = False
    return row


def once() -> None:
    now = datetime.now(TZ)
    if iface_ready():
        with ThreadPoolExecutor(max_workers=max(2, len(PHONES) + 1)) as pool:
            mesh_fut = pool.submit(fritz_wlan_macs)
            rows = list(pool.map(safe_probe, PHONES))
            connected = mesh_fut.result()
        apply_wlan(rows, connected)
        blind_iface = False
    else:
        print(f"iface {IFACE} down: keep last presence", flush=True)
        rows = [empty_row(*item) for item in PHONES]
        blind_iface = True
    for row in rows:
        present(row, now, blind=blind_iface or bool(row.get("probe_error")))
    try:
        save_seen()
    except OSError as exc:
        print(f"seen: {exc}", flush=True)
    samples = record(rows, now)
    html = render(rows, samples, now)
    OUT.parent.mkdir(parents=True, exist_ok=True)
    tmp = OUT.with_suffix(".html.tmp")
    tmp.write_text(html, encoding="utf-8")
    tmp.replace(OUT)
    phones = write_presence_json(rows, now)
    mqtt_publish_states(phones)


def request_stop(signum, _frame) -> None:
    global _stop
    _stop = True
    print(f"stop: signal {signum}", flush=True)


def mqtt_publish_offline() -> None:
    client = _mqtt_client
    if client is None:
        return
    try:
        client.publish(f"{MQTT_STATE_PREFIX}/status", "offline", qos=1, retain=True)
        time.sleep(0.5)
    except Exception as exc:
        print(f"mqtt offline: {exc}", flush=True)


def main() -> None:
    signal.signal(signal.SIGTERM, request_stop)
    signal.signal(signal.SIGINT, request_stop)
    print(f"config: {CFG.get('_config_path')}", flush=True)
    load_seen()
    while not _stop:
        try:
            once()
        except Exception as exc:
            print(exc, flush=True)
        for _ in range(20):
            if _stop:
                break
            time.sleep(1)
    mqtt_publish_offline()


if __name__ == "__main__":
    main()
