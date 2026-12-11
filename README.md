# Son-of-Ping

**Home Assistant presence detection** for phones on Wi‑Fi — a local **ARP / MAC** tracker (not just ICMP **ping**), built as a more reliable alternative to **Fritzbox** / router `device_tracker` entities.

Lokale **Anwesenheit** / **Presence** für Home Assistant: Handy-Erkennung per **ARP/MAC** auf einem **Raspberry Pi** Zero, Companion-artiger **24h-Verlauf**, **MQTT** **binary sensors** (`device_class: presence`). Geeignet wenn **iPhone**-Ping ausfällt und die Fritzbox-Anwesenheit flackert.

**Keywords:** home-assistant · homeassistant · presence-detection · wifi-presence · device-tracker · arp · ping · fritzbox · avm · iphone · raspberry-pi · mqtt · binary-sensor · mosquitto · anwesenheit · wlan

![Son-of-Ping UI](docs/screenshots/sop-ui.png)

![24h Verlauf / presence history](docs/screenshots/sop-24h.png)

> Screenshots und Beispiel-Configs nutzen **Platzhalter** (Namen, IPs, MACs). Keine echten Home-Adressen / Secrets.

---

## Warum / Why (Fritzbox, Ping, iPhone)

### Deutsch

- Die **Fritzbox-** / Router-**Anwesenheit** (AVM device tracker) war bei uns unzuverlässig (WLAN-Sleep, Repeater, verzögerte Updates).
- **iPhones** antworten oft **nicht** auf ICMP-**Ping** und auch ungern auf Broadcast-**ARP** — klassisches Ping-Tracking und naive Wi‑Fi-Presence fallen dadurch aus.
- Son-of-Ping ruft die **erwartete MAC** direkt, mehrere Male im Abstand von zwei Sekunden. Bleibt das leer, folgt nach drei Sekunden eine kürzere Salve. Die Fritz-Anmeldung zählt zusätzlich. Ohne frische Antwort bleibt die Anwesenheit **10 Minuten**, danach weg.
- Die Web-UI zeigt Live-Tabelle + **24-Stunden-**History-Balken (`da` / `weg`) im Stil der HA Companion / State History.
- Parallel: **MQTT Discovery** → Home Assistant **binary_sensor** Presence-Entities für Automationen (Heizung, Beleuchtung, …) statt Fritz/Ping-Trackern.

**Tipp:** MAC und IP der Handys in Router/DHCP möglichst **statisch** halten (DHCP-Reservation). Sonst driftet die Zuordnung.

### English

- **Fritzbox** / router **presence** trackers were unreliable for us (sleep, repeaters, delayed updates).
- **iPhones** often ignore ICMP **ping** and are picky about **ARP** — plain ping-based **wifi presence** / device trackers fail.
- Son-of-Ping calls the **expected MAC** directly, several times two seconds apart. If that salvo is empty, a shorter one follows after three seconds. A Fritz association counts as well. Without a fresh answer, presence is kept for **10 minutes**, then marked away.
- UI: live table + Companion-style **24h presence history**. Output: **MQTT** **binary sensors** for automations.

**Tip:** Keep phone **MAC/IP as static** as possible (DHCP reservation).

---

## Architektur / Architecture

```
Phones (static IP + MAC)
        │  ARP / optional ping (info only)
        ▼
Raspberry Pi Zero  ──writes──►  /var/www/html/index.html
                   ──writes──►  /var/www/html/presence.json
                   ──MQTT───►  Mosquitto  ──►  HA binary_sensor.*
```

| Topic | Inhalt |
|-------|--------|
| `homeassistant/binary_sensor/sop_<slug>/config` | MQTT Discovery |
| `sonofping/presence/<slug>` | `da` / `weg` |
| `sonofping/presence/status` | `online` / `offline` |

HTTP parallel: `GET /presence.json` (gleiche Logik wie die Spalte **Anwesenheit**).

Presence = **MAC match**, not ping. Ping is shown for diagnostics only (typical iPhone: ARP yes, Ping no).

---

## Voraussetzungen / Requirements

- Raspberry Pi (Zero W reicht) mit Linux, `python3`, `iproute2`, `iputils-ping`, `arping`, `nginx` (oder anderer Static-HTTP-Server)
- Paket `python3-paho-mqtt`
- MQTT-Broker (z. B. HA Mosquitto-Addon) mit User für den Pi
- Root/Capability für Raw-ARP (`AF_PACKET`) — Dienst typischerweise als systemd-Unit unter root

---

## Installation

```bash
sudo apt install python3 python3-paho-mqtt iputils-ping arping nginx
sudo cp phone-status.py phone-shutoff.py /usr/local/bin/
sudo chmod 755 /usr/local/bin/phone-status.py /usr/local/bin/phone-shutoff.py

# Geräte — Beispiel kopieren und echte Werte eintragen
sudo cp devices.example.json /etc/sonofping-devices.json
sudo nano /etc/sonofping-devices.json

# MQTT — Passwort setzen (kein Default im Code)
sudo cp sonofping-mqtt.env.example /etc/sonofping-mqtt.env
sudo chmod 600 /etc/sonofping-mqtt.env
sudo nano /etc/sonofping-mqtt.env

sudo cp systemd/phone-status.service systemd/phone-shutoff.service /etc/systemd/system/
# nginx: Snippet aus nginx/son-of-ping.conf.snippet in die Site einfügen
sudo systemctl daemon-reload
sudo systemctl enable --now phone-status.service phone-shutoff.service nginx
```

Env-Overrides (optional): `SONOFPING_DEVICES`, `SONOFPING_HTML`, `SONOFPING_JSON`, `SONOFPING_HIST`, `SONOFPING_MQTT_ENV`, `MQTT_USER`, `MQTT_PASSWORD`.

---

## Home Assistant

Ersatz für unzuverlässige **Fritzbox**-Anwesenheit und für **Ping**-only **device_tracker** (besonders **iPhone**).

1. Mosquitto-User anlegen (gleich wie in `sonofping-mqtt.env`).
2. MQTT-Integration — Discovery erzeugt Presence-**binary_sensor**-Entities (MQTT Discovery Prefix `homeassistant`).
3. Optional iframe-Dashboard auf die Pi-UI (`http://<pi-ip>/`).
4. Automationen auf die SoP-Binary-Sensoren verdrahten statt auf Fritz/Ping-Tracker.

### Stichworte / related terms

`presence` · `anwesenheit` · `wifi presence` · `WLAN` · `ARP` · `MAC address` · `ping` · `ICMP` · `iPhone` · `Android` · `Fritzbox` · `AVM` · `Home Assistant` · `MQTT` · `Mosquitto` · `binary_sensor` · `device_tracker` · `Raspberry Pi` · `Pi Zero`

---

## Dateien / Files

| Datei | Rolle |
|-------|--------|
| `phone-status.py` | Probe-Loop, HTML, Historie, MQTT |
| `phone-shutoff.py` | Lokaler Shutoff-Endpoint (Port 8765) |
| `devices.example.json` | Beispiel-Geräte (Platzhalter-MACs/IPs) |
| `sonofping-mqtt.env.example` | MQTT-Credentials-Template |
| `systemd/*.service` | Units |
| `nginx/son-of-ping.conf.snippet` | `/shutoff` → Proxy |

---

## Privatsphäre / Privacy

Dieses Repo enthält **keine** echten Home-MACs, privaten IPs, Personen-Namen aus dem Live-System oder MQTT-Passwörter. Bitte `devices.json` / `*.env` lokal halten und nicht committen (siehe `.gitignore`).

---

## Lizenz / License

MIT — siehe [LICENSE](LICENSE).
