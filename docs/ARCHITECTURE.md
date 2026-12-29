# Architecture

```text
CountByCategory API ◀────────poll────────── Home Assistant
              │                              every 5–300 s
              │ authoritative count delta
              ├──────────────┬──────────────────────┐
              │              │                      │
              ▼              ▼                      ▼
       Recording.List     snapshot              generic event
       explicit reason   best effort        if no safe recording
              └──────────────┬──────────────────────┘
                             │ normalize + deduplicate
       ┌──────┬─────────┬────────────────┐
       ▼      ▼         ▼                ▼
     event  image    events today   diagnostics
 automation snapshot   sensor          sensors

Camera List API ◀──60 s── Home Assistant ──> connectivity sensor

Home Assistant Media ──API List──> recording metadata on NAS
        │
        └──authenticated HA proxy──API Stream──> MP4 bytes on NAS
```

Live camera streams use the NAS-provided RTSP path when available. The WebSocket
fallback creates a separate Surveillance Station session using ThirdParty POST login.
If the NAS rejects that request with error 101, it uses POST `SYNO.API.Auth` instead.
Neither login sends credentials in the URL. Video is remuxed through a private loopback
endpoint. It sends WebSocket keepalive messages and calls
`/webapi/SurveillanceStation/Recording/Keepalive/v5` while streaming. The stream
session is logged out when it is no longer needed.

WebSocket, camera-list, logout and keepalive requests carry a session ID in their
URLs; treat NAS and proxy access logs as sensitive. Home Assistant stream-worker
errors can also include the private loopback URL and its access token. TLS
verification should remain enabled when the NAS certificate is trusted.

## Boundaries

- `api.py` is a Home Assistant-independent client for the documented Synology endpoints.
- `runtime.py` owns per-entry matching, deduplication, last images, recording metadata,
  daily counts, and camera connectivity state.
- `persistence.py` stores only the newest normalized event and an up-to-2-MiB snapshot for
  each camera in a separate Home Assistant private-storage record. Version 0.5 migrates
  the old shared record automatically.
- `Recording.List` does not reliably include a recording reason on Surveillance Station 9.
  A filtered `CountByCategory` delta is the sole event authority. A listed recording is
  attached only when its own explicit reason and timestamp make the match safe; otherwise
  the integration emits a generic counter-verified event without a clip.
- Entities subscribe to runtime callbacks; one shared scheduler polls lightweight event
  counters at the configured interval. It lists recordings only for changed counters,
  refreshes status every minute, and refreshes the diagnostic
  total-recording count every five minutes. Entities never poll independently.
- Media Source queries recordings only when a user browses a time range.
- `views.py` streams a selected recording under Home Assistant authentication.

No NAS password, API session, or snapshot is written to logs or diagnostics. One latest
snapshot per camera is kept in separate private Home Assistant storage and replaced by the next
event; it is never written to `/config/www` or the Recorder database.

## Deliberate first-release choices

One flexible detection entity per camera is used until real recordings show which event
families are reliably distinguishable across camera vendors. This avoids creating many
entities that never fire. A single exact daily counter and timestamp provide useful
dashboard context without duplicating Home Assistant history. Actions that mutate
surveillance state remain deferred until read-only behavior is proven on hardware.
