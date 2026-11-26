# Son-of-Ping

Lokale Handy-Anwesenheit für Home Assistant — per **ARP/MAC** auf einem Raspberry Pi Zero, mit Companion-artigem **24h-Verlauf** und **MQTT Binary-Sensoren**.

Local phone presence for Home Assistant — **ARP/MAC** on a Raspberry Pi Zero, Companion-style **24h history**, and **MQTT binary sensors**.

![Son-of-Ping UI](docs/screenshots/sop-ui.png)

![24h Verlauf](docs/screenshots/sop-24h.png)

> Screenshots und Beispiel-Configs nutzen **Platzhalter** (Namen, IPs, MACs). Keine echten Home-Adressen.

---

## Warum / Why

### Deutsch

- Die **Fritzbox-/Router-Anwesenheit** war bei uns unzuverlässig (Sleep, Repeater, verzögerte Updates).
- **iPhones** antworten oft **nicht** auf ICMP-Ping und auch ungern auf Broadcast-ARP — klassisches Ping-Tracking fällt dadurch aus.
- Son-of-Ping prüft deshalb die **erwartete MAC** (Broadcast-ARP, Unicast-ARP, Kernel-Neigh) und hält den Status kurz (**HOLD**, Standard 3 Minuten), damit WLAN-Sleep keine Flackerer erzeugt.
- Die Web-UI zeigt Live-Tabelle + **24-Stunden-Balken** (`da` / `weg`) im Stil der HA Companion History.
- Parallel publisht der Dienst **MQTT Discovery**-Binary-Sensoren (`device_class: presence`) für Automationen in Home Assistant.

**Tipp:** MAC und IP der Handys in Router/DHCP möglichst **statisch** halten (DHCP-Reservation). Sonst driftet die Zuordnung.

### English

- Router/Fritzbox presence trackers were unreliable for us (sleep, repeaters, delayed updates).
- **iPhones** often ignore ICMP ping and are picky about ARP — plain ping trackers fail.
- Son-of-Ping matches the **expected MAC** (broadcast ARP, unicast ARP, kernel neighbour table) and applies a short **HOLD** (default 3 minutes) to survive Wi‑Fi sleep.
- The UI shows a live table plus a **24-hour** Companion-style bar (`da` / `weg`).
- It also publishes **MQTT Discovery** binary sensors for Home Assistant automations.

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

1. Mosquitto-User anlegen (gleich wie in `sonofping-mqtt.env`).
2. MQTT-Integration — Discovery erzeugt z. B. `binary_sensor.son_of_ping_sop_alex_android`.
3. Optional iframe-Dashboard auf die Pi-UI (`http://<pi-ip>/`).
4. Automationen auf die SoP-Binary-Sensoren verdrahten statt auf Fritz/Ping-Tracker.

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
