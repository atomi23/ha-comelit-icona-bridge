**Deutsch** | [English](https://github.com/atomi23/ha-comelit-icona-bridge/blob/main/docs/hourly-preview.en.md)

[Installation](https://github.com/atomi23/ha-comelit-icona-bridge/blob/main/docs/installation.md) · [Optionen](https://github.com/atomi23/ha-comelit-icona-bridge/blob/main/docs/options.md) · [Entitäten](https://github.com/atomi23/ha-comelit-icona-bridge/blob/main/docs/entities.md) · [Dashboard](https://github.com/atomi23/ha-comelit-icona-bridge/blob/main/docs/dashboard-go2rtc.md) · [Stündliche Vorschau](https://github.com/atomi23/ha-comelit-icona-bridge/blob/main/docs/hourly-preview.md) · [HTTPS-Mikrofon](https://github.com/atomi23/ha-comelit-icona-bridge/blob/main/docs/https-mic.md)

# Stündliche Klingel-Vorschau (PN-32)

Ziel: ein aktuelles **Standbild** der Außenkamera auf einem Küchen-/Panel-Dashboard anzeigen, **ohne** ICONA-Live-Video (und die Außen-LEDs) dauerhaft eingeschaltet zu lassen.

## Warum nicht `camera_view: live`?

`picture-entity` mit `camera_view: live` öffnet den RTSP-Pfad und ruft normalerweise `/start` auf, wodurch die Außen-LEDs der Sprechanlage eingeschaltet werden können. Jede ICONA-Videositzung endet nach 120 s; anschließend wird der Klingel-Listener fortgesetzt, sofern er aktiviert und verbunden ist. Für Standbilder **`camera_view: auto`** verwenden. Die Start-/Stop-Kacheln zur bedarfsgesteuerten Videosteuerung beibehalten.

Der HA-Start startet kein Video. Die Begleitintegration erfasst bei aktivem Video ein Standbild; andernfalls gibt sie das zuletzt zwischengespeicherte Bild zurück. Dieser Zwischenspeicher liegt nur im Arbeitsspeicher, ist nach einem HA-Neustart leer und wird nicht aus der gespeicherten JPEG-Datei wiederhergestellt.

## Paket oder Blaupause

| Pfad | Aufgabe |
|------|------|
| [`packages/hourly_klingel_preview.yaml`](../packages/hourly_klingel_preview.yaml) | Direkt verwendbares HA-**Paket** (Automation) |
| [`blueprints/automation/comelit_icona_bridge/hourly_klingel_preview.yaml`](../blueprints/automation/comelit_icona_bridge/hourly_klingel_preview.yaml) | Gleicher Ablauf als **Blaupause** (Eingaben über die Oberfläche) |
| [`dashboards/kuechen-panel-example.yaml`](../dashboards/kuechen-panel-example.yaml) | Lovelace-Beispiel: `camera_view: auto` + Start/Stop |

### Installation über `packages:`

```yaml
# configuration.yaml
homeassistant:
  packages: !include_dir_named packages
```

`packages/hourly_klingel_preview.yaml` nach `config/packages/` kopieren, `/media/comelit_icona/` anlegen und neu starten (oder Automationen neu laden).

### Installation über die Blaupause

Die Blaupausendatei nach `config/blueprints/automation/comelit_icona_bridge/` kopieren, `/media/comelit_icona/` anlegen (wie beim Paket), dann unter **Einstellungen → Automationen & Szenen → Automation erstellen** die Blaupause **ICONA hourly Klingel preview** auswählen.

## Ablauf und LED-Verhalten

Paket und Blaupause benötigen ein Add-on und eine Begleitintegration, die die Vorschauaktionen unterstützen. Läuft beim Start des Durchlaufs bereits eine Videositzung, überspringt die Automation die Vorschau: Sie nimmt kein Standbild auf und stoppt die laufende Sitzung nicht.

Andernfalls startet `comelit_icona_bridge.start_preview` eine Videositzung und liefert deren Sitzungs-ID. Die Automation wartet standardmäßig 4 s, speichert ein Standbild und übergibt dieselbe ID an `comelit_icona_bridge.stop_preview`. Die Bridge stoppt nur die von diesem Durchlauf gestartete Sitzung, sofern sie noch aktiv ist. Ist sie bereits beendet oder läuft inzwischen eine andere Sitzung, bewirkt der Vorschau-Stopp nichts. Die manuellen Start-/Stop-Tasten bleiben unverändert.

Die IR-/Weißlicht-LEDs außen können bei einem Vorschau-Durchlauf **kurz aufleuchten**. Leuchten sie zu lange, die Wartezeit verkürzen (Eingabe der Blaupause / Verzögerung im Paket bearbeiten); bei schwarzen Standbildern leicht erhöhen (z. B. auf 5–6 s).

Die Wartezeit zählt ab der Antwort von `start_preview`. Die Bridge antwortet erst, wenn die Signalisierung steht und das erste Videopaket da ist – höchstens aber nach `video_ready_timeout` (Standard 6 s, siehe [Optionen](options.md#langsame-geräte-z-b-icona-extender)). Bei langsamen Geräten wie einem ICONA-Extender kann ein Start insgesamt 20–30 s dauern; dann zuerst `video_ready_timeout` erhöhen statt nur die Wartezeit der Automation. Meldet das Log `Media arrived late: first video …s after signaling`, sollte `video_ready_timeout` mindestens diesen Wert haben. Wer statt `start_preview` direkt `POST /start` aufruft und danach Bilder über go2rtc holt, braucht ein HTTP-Timeout von mindestens 45 s für `/start`.

Paket und Blaupause verwenden bei `camera.snapshot` die Einstellung `continue_on_error: true`, damit der sitzungsgebundene Stopp auch nach einem fehlgeschlagenen Standbild aufgerufen wird. Schlägt der Aufruf der Bridge fehl, meldet die Vorschauaktion einen Fehler in Home Assistant.

## Optionales go2rtc-Standbild

Wenn AlexxIT go2rtc bereits mit `comelit_icona` läuft (siehe [`go2rtc-comelit-icona.yaml`](go2rtc-comelit-icona.yaml)), lässt sich nach dem Vorschau-Start statt `camera.snapshot` eine JPEG-Datei über die Frame-API von go2rtc abrufen. Die Kommentare im Paket zeigen die Austauschstelle. Das aktualisiert nur die Datei, nicht das zwischengespeicherte Standbild der Begleitkamera; zur Anzeige eine Medien-/Datei-Bildkarte verwenden (siehe auskommentiertes Beispiel in `dashboards/kuechen-panel-example.yaml`). Die Prüfung der Sitzungs-ID und den anschließenden Aufruf von `stop_preview` mit derselben ID beibehalten; nicht durch den manuellen Stopp ersetzen.
