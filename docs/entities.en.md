[Deutsch](https://github.com/atomi23/ha-comelit-icona-bridge/blob/main/docs/entities.md) | **English**

[Installation](https://github.com/atomi23/ha-comelit-icona-bridge/blob/main/docs/installation.en.md) · [Options](https://github.com/atomi23/ha-comelit-icona-bridge/blob/main/docs/options.en.md) · [Entities](https://github.com/atomi23/ha-comelit-icona-bridge/blob/main/docs/entities.en.md) · [Dashboard](https://github.com/atomi23/ha-comelit-icona-bridge/blob/main/docs/dashboard-go2rtc.en.md) · [Hourly preview](https://github.com/atomi23/ha-comelit-icona-bridge/blob/main/docs/hourly-preview.en.md) · [HTTPS microphone](https://github.com/atomi23/ha-comelit-icona-bridge/blob/main/docs/https-mic.en.md)

# Companion (HACS)

After [installation step 3](https://github.com/atomi23/ha-comelit-icona-bridge/blob/main/docs/installation.en.md) you get:

You can [change the API and RTSP URLs](installation.en.md#change-bridge-urls) without recreating the entities.

| Entity (example) | Role |
|---|---|
| `camera.comelit_icona_bridge_klingelkamera` | Live RTSP (calls `/start` on stream); stills grab a frame while video is active, otherwise return the last cached frame |
| `button.*_start_klingelvideo` / `*_stop_klingelvideo` | `POST /start` / `/stop` |
| `button.*_klingel_annehmen_sprechen` | `POST /answer` |
| `button.*_tur_offnen` | `POST /door` |
| `binary_sensor.*_klingelt` | `/status.ringing` |
| `binary_sensor.*_icona_verbindung` | `/status.connected` |
| `event.*_klingel` | ring / answered / door / video |

### Pausing doorbell events

Disabling `event.*_klingel` in Home Assistant stops the integration from polling `GET /events`. The first successful poll after you re-enable the entity sets the baseline. The entity reports **only new events after that poll**. It does not replay events from the pause or from the interval between re-enabling the entity and that first successful poll.

Enabled binary sensors continue polling `GET /status` independently. Even during the pause, they show whether the doorbell is currently ringing and whether the panel is connected.

### Binary sensor availability

If a `GET /status` poll fails, both binary sensors show `unavailable`, not `off`. This happens when the bridge is unreachable, the HTTP status code is not 200, or the response is invalid (for example, if `connected` or `ringing` is missing or is not a boolean).

If the bridge returns a valid response with `connected: false`, the connectivity sensor still shows `off`: the panel is disconnected, but the bridge is responding. With a valid response, the ringing sensor still reflects the value of `ringing`.

An already configured integration loads even if the bridge is offline. Both binary sensors start out unavailable and report their respective states again on the next successful status poll. The bridge must still be reachable when first adding the integration.

HA startup does not start video. The still cache is memory-only and empty after an HA restart. Companion buttons show an HA error if the bridge call fails.

Manual copy into `config/custom_components/` still works if you prefer not to use HACS.
