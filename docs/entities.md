**Deutsch** | [English](https://github.com/atomi23/ha-comelit-icona-bridge/blob/main/docs/entities.en.md)

[Installation](https://github.com/atomi23/ha-comelit-icona-bridge/blob/main/docs/installation.md) · [Optionen](https://github.com/atomi23/ha-comelit-icona-bridge/blob/main/docs/options.md) · [Entitäten](https://github.com/atomi23/ha-comelit-icona-bridge/blob/main/docs/entities.md) · [Dashboard](https://github.com/atomi23/ha-comelit-icona-bridge/blob/main/docs/dashboard-go2rtc.md) · [Stündliche Vorschau](https://github.com/atomi23/ha-comelit-icona-bridge/blob/main/docs/hourly-preview.md) · [HTTPS-Mikrofon](https://github.com/atomi23/ha-comelit-icona-bridge/blob/main/docs/https-mic.md)

# Begleitintegration (HACS)

Nach [Schritt 3 der Installation](https://github.com/atomi23/ha-comelit-icona-bridge/blob/main/docs/installation.md) stehen folgende Entitäten zur Verfügung:

Die [API- und RTSP-URLs lassen sich nachträglich ändern](installation.md#bridge-urls-ändern), ohne die Entitäten neu anzulegen.

| Entität (Beispiel) | Aufgabe |
|---|---|
| `camera.comelit_icona_bridge_klingelkamera` | Live-RTSP (ruft beim Streamen `/start` auf); Standbilder werden bei aktivem Video erfasst, sonst wird das zuletzt zwischengespeicherte Bild zurückgegeben |
| `button.*_start_klingelvideo` / `*_stop_klingelvideo` | `POST /start` / `/stop` |
| `button.*_klingel_annehmen_sprechen` | `POST /answer` |
| `button.*_tur_offnen` | `POST /door` |
| `binary_sensor.*_klingelt` | `/status.ringing` |
| `binary_sensor.*_icona_verbindung` | `/status.connected` |
| `event.*_klingel` | Klingeln / angenommen / Tür / Video |

### Klingelereignisse pausieren

Wenn du `event.*_klingel` in Home Assistant deaktivierst, fragt die Integration `GET /events` nicht mehr ab. Nach dem Wiederaktivieren dient die erste erfolgreiche Abfrage als Ausgangspunkt. Die Entität meldet **nur neue Ereignisse ab diesem Zeitpunkt**. Sie holt weder Ereignisse aus der Pause noch solche zwischen dem Wiederaktivieren und dieser ersten Abfrage nach.

Die aktivierten Binärsensoren fragen unabhängig davon weiter `GET /status` ab. Sie zeigen auch während der Pause an, ob es gerade klingelt und ob die Sprechanlage verbunden ist.

### Verfügbarkeit der Binärsensoren

Schlägt die Abfrage von `GET /status` fehl, werden beide Binärsensoren als nicht verfügbar (`unavailable`) angezeigt, nicht als aus (`off`). Das gilt, wenn die Bridge nicht erreichbar ist, der HTTP-Statuscode nicht 200 ist oder die Antwort ungültig ist (z. B. wenn `connected` oder `ringing` fehlt oder kein boolescher Wert ist).

Meldet die Bridge in einer gültigen Antwort `connected: false`, ist der Verbindungssensor weiterhin aus (`off`): Die Sprechanlage ist nicht verbunden, aber die Bridge antwortet. Der Klingelsensor zeigt bei einer gültigen Antwort weiterhin den Wert von `ringing` an.

Eine bereits konfigurierte Integration wird auch geladen, wenn die Bridge offline ist. Beide Binärsensoren sind zunächst nicht verfügbar und zeigen nach der nächsten erfolgreichen Statusabfrage wieder ihren jeweiligen Zustand an. Beim erstmaligen Hinzufügen der Integration muss die Bridge weiterhin erreichbar sein.

Der HA-Start startet kein Video. Der Standbild-Zwischenspeicher liegt nur im Arbeitsspeicher und ist nach einem HA-Neustart leer. Die Tasten der Begleitintegration zeigen einen HA-Fehler an, wenn der Aufruf der Bridge fehlschlägt.

Manuelles Kopieren nach `config/custom_components/` funktioniert weiterhin, falls du HACS nicht verwenden möchtest.
