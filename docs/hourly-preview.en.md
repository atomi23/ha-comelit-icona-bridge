[Deutsch](https://github.com/atomi23/ha-comelit-icona-bridge/blob/main/docs/hourly-preview.md) | **English**

[Installation](https://github.com/atomi23/ha-comelit-icona-bridge/blob/main/docs/installation.en.md) · [Options](https://github.com/atomi23/ha-comelit-icona-bridge/blob/main/docs/options.en.md) · [Entities](https://github.com/atomi23/ha-comelit-icona-bridge/blob/main/docs/entities.en.md) · [Dashboard](https://github.com/atomi23/ha-comelit-icona-bridge/blob/main/docs/dashboard-go2rtc.en.md) · [Hourly preview](https://github.com/atomi23/ha-comelit-icona-bridge/blob/main/docs/hourly-preview.en.md) · [HTTPS microphone](https://github.com/atomi23/ha-comelit-icona-bridge/blob/main/docs/https-mic.en.md)

# Hourly Klingel preview (PN-32)

Goal: keep a fresh **still** of the outdoor camera on a kitchen/panel dashboard **without** leaving ICONA live video (and outdoor LEDs) on.

## Why not `camera_view: live`?

`picture-entity` with `camera_view: live` opens the RTSP path and typically calls `/start`, which can turn on the panel’s outdoor LEDs. Each ICONA video session ends after 120 s, then the ring listener resumes if enabled and connected. Use **`camera_view: auto`** for stills. Keep the Start / Stop tiles for on-demand video control.

HA startup does not start video. The companion grabs a still frame while video is active; otherwise it returns the last cached frame. This cache is memory-only, empty after an HA restart, and not restored from the saved JPEG.

## Package or blueprint

| Path | Role |
|------|------|
| [`packages/hourly_klingel_preview.yaml`](../packages/hourly_klingel_preview.yaml) | Drop-in HA **package** (automation) |
| [`blueprints/automation/comelit_icona_bridge/hourly_klingel_preview.yaml`](../blueprints/automation/comelit_icona_bridge/hourly_klingel_preview.yaml) | Same flow as a **blueprint** (UI inputs) |
| [`dashboards/kuechen-panel-example.yaml`](../dashboards/kuechen-panel-example.yaml) | Lovelace example: `camera_view: auto` + Start/Stop |

### Install via `packages:`

```yaml
# configuration.yaml
homeassistant:
  packages: !include_dir_named packages
```

Copy `packages/hourly_klingel_preview.yaml` into `config/packages/`, create `/media/comelit_icona/`, restart (or reload automations).

### Install via blueprint

Copy the blueprint file into `config/blueprints/automation/comelit_icona_bridge/`, create `/media/comelit_icona/` (as for the package), then **Settings → Automations & scenes → Create automation** and pick **ICONA hourly Klingel preview**.

## Preview flow and LED behaviour

The package and blueprint require an add-on and companion integration that support the preview actions. If a video session is already active when the run starts, the automation skips the preview: it does not take a snapshot or stop the running session.

Otherwise, `comelit_icona_bridge.start_preview` starts a video session and returns its session ID. The automation waits 4 s by default, saves a snapshot, and passes the same ID to `comelit_icona_bridge.stop_preview`. The bridge stops only the session started by that run, and only if it is still active. If that session has already ended or another session is now active, the preview stop does nothing. The manual Start / Stop buttons are unchanged.

Outdoor IR/white LEDs may **blink briefly** during a preview run. If the blink is too long, shorten the wait (blueprint input / edit the package delay); if snapshots are black, increase it slightly (e.g. 5–6 s).

The wait counts from the `start_preview` response. The bridge answers once signaling is up and the first video packet has arrived — at the latest after `video_ready_timeout` (default 6 s, see [Options](options.en.md#slow-devices-eg-icona-extender)). On slow devices such as an ICONA extender a start can take 20–30 s in total; raise `video_ready_timeout` first rather than only the automation's wait. If the log says `Media arrived late: first video …s after signaling`, set `video_ready_timeout` to at least that value. If you call `POST /start` directly and then grab frames from go2rtc, give `/start` an HTTP timeout of at least 45 s.

The package and blueprint use `continue_on_error: true` on `camera.snapshot` so the session-scoped stop is still called after a failed snapshot. If the bridge call fails, the preview action reports an error in Home Assistant.

## Optional go2rtc frame

If you already run AlexxIT go2rtc with `comelit_icona` (see [`go2rtc-comelit-icona.yaml`](go2rtc-comelit-icona.yaml)), you can grab a JPEG via go2rtc’s frame API instead of `camera.snapshot` after starting the preview. The package comments show where to swap that in. This updates only the file, not the companion camera’s cached still; use a media/file picture card to display it (see the commented example in `dashboards/kuechen-panel-example.yaml`). Keep the session ID check and the subsequent call to `stop_preview` with that same ID; do not replace it with a manual stop.
