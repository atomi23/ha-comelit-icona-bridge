[Deutsch](https://github.com/atomi23/ha-comelit-icona-bridge/blob/main/docs/options.md) | **English**

[Installation](https://github.com/atomi23/ha-comelit-icona-bridge/blob/main/docs/installation.en.md) · [Options](https://github.com/atomi23/ha-comelit-icona-bridge/blob/main/docs/options.en.md) · [Entities](https://github.com/atomi23/ha-comelit-icona-bridge/blob/main/docs/entities.en.md) · [Dashboard](https://github.com/atomi23/ha-comelit-icona-bridge/blob/main/docs/dashboard-go2rtc.en.md) · [Hourly preview](https://github.com/atomi23/ha-comelit-icona-bridge/blob/main/docs/hourly-preview.en.md) · [HTTPS microphone](https://github.com/atomi23/ha-comelit-icona-bridge/blob/main/docs/https-mic.en.md)

# Add-on options

| Option | Meaning |
|--------|---------|
| `host` | Panel IP |
| `port` | `64100` |
| `token` | **Required on 6741W** — 32-hex ICONA user-token |
| `password` | **Optional.** Leave empty on 6741W Installer/Hausverwalter (no Backup button). Only for other models that expose web backup. |
| `enable_vip_listener` | Keep CTPP open for doorbell rings (default true) |
| `auto_start_on_ring` | Start inbound video on ring (default true) |
| `model` | `6741W` |
| `video_response_timeout` | Seconds a video start waits for each signaling reply from the panel (default `5`, 1–30) |
| `video_ready_timeout` | Seconds `/start` waits for the first video packet after signaling succeeded (default `6`, 1–30) |
| `video_start_retries` | Retries when the TCP connection drops during a video start (default `1`, 0–3) |

#### Slow devices (e.g. ICONA extender)

Some installations — for example a 6741W behind an ICONA extender — take several seconds for a TCP connect or an HTTP request and drop the connection regularly. If the add-on log shows `Codec exchange did not reach call-accepted state` or `No media received within …`, raise `video_response_timeout` to e.g. `8` and `video_ready_timeout` to `12`. If the picture only arrives late, the log also says `Media arrived late: first video …s after signaling`; that number tells you how high `video_ready_timeout` should be. Keep `video_ready_timeout` at about `15` or below: the companion integration waits at most 45 s in total for `/start` (camera and buttons) or `/preview/start`.

If TCP drops during a start, the bridge now fails at once (instead of waiting 30 s for a channel), reconnects and tries again up to `video_start_retries` times — as long as less than 10 s have passed since the request started. If the panel does not open a channel for 30 s while the connection still looks up, the bridge reconnects but does not retry right away. The `/start` error now names the cause, e.g. `video_call_failed: Timeout waiting for channel RTPC to open`.

The add-on options `api_port` and `rtsp_port` set the ports the bridge listens on. Change the URLs Home Assistant uses to reach the bridge separately in the companion integration: [Change bridge URLs](installation.en.md#change-bridge-urls).

### Control API

- `GET /status` — connection, VIP, video, ring, media counters
- `GET /events` — recent ring/answer/door/video events
- `POST /start` — outbound live view
- `POST /stop` — end video
- `POST /answer` — answer / talk path (inbound)
- `POST /door?name=Schloss` — open door
