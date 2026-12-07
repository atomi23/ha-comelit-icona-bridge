**Deutsch** | [English](https://github.com/atomi23/ha-comelit-icona-bridge/blob/main/docs/options.en.md)

[Installation](https://github.com/atomi23/ha-comelit-icona-bridge/blob/main/docs/installation.md) · [Optionen](https://github.com/atomi23/ha-comelit-icona-bridge/blob/main/docs/options.md) · [Entitäten](https://github.com/atomi23/ha-comelit-icona-bridge/blob/main/docs/entities.md) · [Dashboard](https://github.com/atomi23/ha-comelit-icona-bridge/blob/main/docs/dashboard-go2rtc.md) · [Stündliche Vorschau](https://github.com/atomi23/ha-comelit-icona-bridge/blob/main/docs/hourly-preview.md) · [HTTPS-Mikrofon](https://github.com/atomi23/ha-comelit-icona-bridge/blob/main/docs/https-mic.md)

# Add-on-Optionen

| Option | Bedeutung |
|--------|---------|
| `host` | IP-Adresse der Sprechanlage |
| `port` | `64100` |
| `token` | **Beim 6741W erforderlich** — ICONA-Benutzertoken aus 32 Hex-Zeichen |
| `password` | **Optional.** Beim 6741W-Zugang als Installer/Hausverwalter leer lassen (keine Backup-Schaltfläche). Nur für andere Modelle mit Web-Backup. |
| `enable_vip_listener` | CTPP für Klingelereignisse offen halten (Standard true) |
| `auto_start_on_ring` | Bei Klingeln eingehendes Video starten (Standard true) |
| `model` | `6741W` |
| `video_response_timeout` | Sekunden, die beim Videostart auf jede Signalisierungsantwort des Panels gewartet wird (Standard `5`, 1–30) |
| `video_ready_timeout` | Sekunden, die `/start` nach erfolgreicher Signalisierung auf das erste Videopaket wartet (Standard `6`, 1–30) |
| `video_start_retries` | Wiederholungen, wenn die TCP-Verbindung während des Videostarts abreißt (Standard `1`, 0–3) |

#### Langsame Geräte (z. B. ICONA-Extender)

Manche Installationen – etwa ein 6741W hinter einem ICONA-Extender – brauchen für TCP-Verbindungsaufbau und HTTP mehrere Sekunden und trennen die Verbindung regelmäßig. Steht im Add-on-Log `Codec exchange did not reach call-accepted state` oder `No media received within …`, `video_response_timeout` z. B. auf `8` und `video_ready_timeout` auf `12` erhöhen. Kommt das Bild nur verspätet, meldet das Log zusätzlich `Media arrived late: first video …s after signaling` – der Wert zeigt, wie hoch `video_ready_timeout` sein sollte. `video_ready_timeout` nicht über ca. `15` setzen: Die Begleitintegration wartet insgesamt höchstens 45 s auf `/start` (Kamera und Tasten) bzw. `/preview/start`.

Reißt die TCP-Verbindung während des Starts ab, bricht die Bridge sofort ab (statt 30 s auf einen Kanal zu warten), verbindet neu und versucht es bis zu `video_start_retries`-mal erneut – solange seit Beginn der Anfrage weniger als 10 s vergangen sind. Öffnet das Panel einen Kanal 30 s lang nicht, obwohl die Verbindung noch steht, wird die Verbindung neu aufgebaut, aber nicht sofort wiederholt. Die Fehlermeldung von `/start` nennt jetzt die Ursache, z. B. `video_call_failed: Timeout waiting for channel RTPC to open`.

Die Add-on-Optionen `api_port` und `rtsp_port` legen fest, auf welchen Ports die Bridge lauscht. Die URLs, über die Home Assistant die Bridge erreicht, änderst du separat in der Begleitintegration: [Bridge-URLs ändern](installation.md#bridge-urls-ändern).

### Steuerungs-API

- `GET /status` — Verbindung, VIP, Video, Klingeln, Medienzähler
- `GET /events` — letzte Klingel-/Annehmen-/Tür-/Videoereignisse
- `POST /start` — ausgehende Live-Ansicht
- `POST /stop` — Video beenden
- `POST /answer` — Annehmen / Sprechen (eingehend)
- `POST /door?name=Schloss` — Tür öffnen
