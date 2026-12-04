# sendspin-frame: project history & handoff

Notes on what was built so far and why, so work can resume in a new session (human or AI).
Last updated: 2026-11-10.

## Goal

A Raspberry Pi Zero 2 W on **Raspberry Pi OS Lite** (no desktop) that:
1. Acts as a **Sendspin** player for Music Assistant (synced with the other Sendspin speakers).
2. Shows **cover art, title, artist and progress** on a screen, simple and good-looking.
3. When idle, shows the **Nextcloud Photo Frames** slideshow (Photo Frames app on the same
   Nextcloud server).

## Key design decisions

| Decision | Why |
|---|---|
| One Python process: the **upstream `sendspin daemon`** with the metadata and artwork roles added | Reuses the official, tested audio and sync code. A second "display-only" client probably wouldn't be tied to the same player/group in MA. |
| Hooks into upstream by **subclassing `SendspinDaemon`** and swapping the class in `sendspin.daemon.daemon` before calling `sendspin.cli.main()` | Every `sendspin daemon` CLI option keeps working. `sendspin` was pinned to 9.1.0 because this depends on its internals (`_create_client`, `_attach_client`); since 2026-12-03 it's `>=9.1.0` (newest on every update), with `daemon.check_sendspin()` logging the version and any missing hook at start-up. |
| Draws **straight to `/dev/fb0` with Pillow + numpy** (no X, Wayland, SDL or browser) | Snappy on Pi OS Lite and light on the Pi Zero's 512 MB RAM. |
| Photo Frames read **natively** via `GET <frame-url>/image` | Public endpoint. It returns the current photo plus `Expires`, `X-Photo-Timestamp` and `X-Photo-Place` headers, and the server decides the rotation. That's what the app's own JS page does, minus the browser. |
| Cover art from Sendspin's **artwork role** (JPEG at screen size), with `artwork_url` HTTP fallback after 3 s | No extra requests or scaling. The fallback covers servers that don't push images. |
| Static scene + small **dynamic region** (progress bar, clock) | A progress tick rewrites only a few framebuffer rows. |

## What's in the repo

```
sendspin_frame/__main__.py   entry point (sendspin-frame); config -> args for `sendspin daemon`
sendspin_frame/daemon.py     FrameDaemon (subclass) + FrameRuntime (listeners -> shared state)
sendspin_frame/screen.py     screen process (spawned): receives state, decodes images, runs the engine
sendspin_frame/engine.py     render thread: mode choice, debounce, artwork grace, crossfades
sendspin_frame/renderer.py   Pillow scenes: now playing, photo, clock; fonts; accent colour
sendspin_frame/display.py    framebuffer (16/24/32 bpp, RGB565 dither, rotation, FBIOBLANK,
                             KD_GRAPHICS console hiding) + PNG backend for testing
sendspin_frame/photoframe.py Nextcloud Photo Frames poller
sendspin_frame/config.py     TOML config (dataclasses, validation)
sendspin_frame/state.py      thread-safe shared state (asyncio <-> render thread)
tools/preview.py             render sample screens to PNG
tools/test_server.py         fake Music Assistant + fake Photo Frames, for end-to-end tests
tests/test_basics.py         unit tests (config, rendering, RGB565, letterbox trim, MQTT, ...)
tests/test_updates.py        update helper parsing, UpdateManager with a fake helper, entities
install.sh                   Pi installer (uv, venv in /opt/sendspin-frame, Inter font, user
                             `sendspin`, systemd, disables getty@tty1, cmdline.txt tweaks,
                             runs sendspin-frame-debloat)
bin/sendspin-frame-debloat   masks unneeded services (Bluetooth, ModemManager, ...), WiFi
                             power saving off; --status / --undo / --keep, KEEP in debloat.conf
systemd/sendspin-frame.service
config.example.toml          all options, documented
docs/screenshots/            README screenshots
```

## API facts confirmed from source (aiosendspin 10.2.2 / sendspin 9.1.0)

- `SendspinClient(..., roles=[...], artwork_channels=[ArtworkChannel(source=ALBUM, format=JPEG, width, height)])`.
- Listeners:
  - `add_metadata_listener(cb(ServerStatePayload|None))`. Each metadata object **replaces** the
    previous one wholesale.
  - `add_group_update_listener` (has `playback_state`).
  - `add_artwork_listener(cb(channel, bytes))`. Empty bytes = clear.
  - `add_disconnect_listener`.
- `client.current_track_position()` gives the synced position in ms (None before time sync).
- The server **letterboxes** artwork with black bars to the requested size. We trim them.
- The Sendspin daemon listens on port 8928 and advertises `_sendspin._tcp` over mDNS. MA connects
  to it on its own.
- Python ≥ 3.12 is required. Every dependency has aarch64 wheels except `mpris-api` and `tunit`,
  which are tiny pure-Python sdists. 64-bit Pi OS only.

## First test on a real Pi (2026-11-06)

- The Pi ("pi-tv", on a 4K TV) previously ran `cage -- foot ~/.local/bin/sendspin` (pipx) from
  `~/.profile` with autologin. That was removed before installing.
- Audio works on the default ALSA device. The framebuffer came up at 1920x1080, 16 bpp.
- **Problem:** with rendering as a thread in the audio process, track changes caused
  `Sync error ... ms too large` (up to 5.8 s), buffering, and ~20 s pause latency. The plain
  `sendspin daemon` was snappy, so the GIL was the cause. MA only sends `artwork_url` (no artwork
  images), and the full-size originals were decoded at full size.
- **Fix:** all image work moved to a separate "spawn" process (`screen.py`), niced. The audio
  process forwards small messages plus raw JPEG bytes. Covers are decoded with JPEG draft mode at
  display size. **Not yet confirmed on the Pi.**
- Also added: `now_playing.screen = "cover" | "photos"` (slideshow during music; can change at run
  time via `FrameRuntime.set_music_screen`), tty1 opened write-only (the service user can't read it).
- A `display.resolution` setting was tried and removed again at the user's request: lowering the
  resolution (`video=` in cmdline.txt) is now a README tip instead.
- Added: `display.pixel_shift` (OLED burn-in: whole picture moves, black edges), and an MQTT
  bridge (`mqtt.py`) so Home Assistant gets a "Screen during music" select and a "System stats
  on screen" switch via MQTT discovery (states retained and restored on start).
- Also: `sendspin.delay_ms`, `sendspin.server_url` (MA missed a restarted player over mDNS),
  Music Assistant logo badge (green/red) on the photo screen, CPU/RAM/temp overlay
  (`sysstats.py`, drawn by the engine in the top-left corner on every screen).
- Diagnostic sensors over MQTT (2026-11-10), like the user's ESPHome Sendspin speakers: CPU
  temperature / frequency / use, RAM use, free memory, uptime, IP, MAC, WiFi signal
  (`StatsReader.details()`, `make_stats_entities`, `FrameRuntime._publish_stats`, every
  `mqtt.stats_interval` s). **Not yet tried on the Pi.**
- ESPHome parity (2026-11-25), so the TV fits the same dashboard card as the speakers: media
  sensors Track title / Artist / Album (raw from the Sendspin metadata, "" when none) and
  Sendspin pairing code (`FrameRuntime.set_pairing_code`; "None" = unknown, forgotten after
  5 min like on screen), all in `make_media_entities`. Uptime is now a timestamp (boot time),
  plus Loop time (`sysstats.LoopTimer`: worst asyncio delay per interval), Reset reason
  (`sysstats.RunRecord`, `sendspin-frame-run.json` in the settings dir: boot id, installed
  commit, clean stop) and a Restart button (`sendspin-frame-update reboot`, refused while an
  update unit runs). **Not yet tried on the Pi.**
- Update popup on the screen (2026-11-10): `UpdateManager.screen_notice()` -> screen message
  `update_notice` -> `Snapshot.update_notice`, drawn by the engine as a pill in the top-left
  overlay (same box as the stats, under them). Only for sendspin-frame itself (`app_behind`).
  The UpdateManager now also runs without `[mqtt]` when `updates.show_on_screen` is on.
  **Not yet tried on the Pi.**
- Updates from Home Assistant (2026-11-10): `updates.py` checks on a schedule through a root
  helper (`update_helper.py`, run as `sudo -n /usr/local/sbin/sendspin-frame-update`, allowed by
  `/etc/sudoers.d/sendspin-frame`, both installed by install.sh). Sensors "System package
  updates" / "sendspin-frame updates" (counts, lists in attributes), "Update status", and
  buttons Check / Update system packages / Update sendspin-frame / Update all (helper action
  `all`: system then app in one unit, added 2026-11-26). The updates run as a transient
  unit (`systemd-run --unit sendspin-frame-update --wait`), so the restart that install.sh does
  can't kill dpkg. install.sh writes `/etc/sendspin-frame/update.conf` (ORIGIN / BRANCH /
  COMMIT of the checkout it ran from); the helper keeps its own clone in
  `/usr/local/src/sendspin-frame`. install.sh now runs `uv pip install --upgrade`, so
  dependencies move within the pyproject constraints (sendspin too, since it's no longer
  pinned; its own dependencies such as aiosendspin follow what that sendspin asks for). **Not yet tested on the Pi.**
- Top-left corner reworked (2026-11-26): the top-right update popup is gone; the corner now
  stacks dark pills (system stats; then `UpdateManager.screen_notice()` without stats, or
  `screen_summary()` with every update count when the stats are on) and, while an update runs,
  a console box (`screen_console()`: the helper's output line by line). The helper copies the
  transient unit's journal (`journalctl _SYSTEMD_UNIT=... --follow --since @<start>`) to its
  stdout while it waits, so the unit still doesn't depend on sendspin-frame. apt runs with `-q`
  instead of `-qq` so there's something to show. Screen message `updates` (notice, summary,
  console), pushed at most every 0.3 s by the daemon. `updates.show_progress` toggles the live
  view. **Not yet tried on the Pi** (check that the sendspin user's sudo helper can run
  journalctl, which it does as root).
- "Now playing" popup next to the badge on the photo screen (`photos.show_now_playing`), with
  an icon (music / radio / podcast / audiobook) and the album / station / show name. Sendspin
  doesn't send the media type, so `ma_api.py` asks Music Assistant's websocket API
  (ws://host:8095/ws, long-lived token in `music_assistant.token`). Our Sendspin id is a
  "protocol player" in MA; the player owning the queue is the one listing our id in
  `output_protocols` (found via `players/all` with `return_protocol_players`). **Not yet
  tested against a real Music Assistant.**

- Party QR code (2026-12-03): the guest join link of Music Assistant's Party plugin as a QR
  code in the centre-right of the screen, switched by "Party QR code on screen" in Home
  Assistant (`make_party_entity`, `FrameRuntime.set_party_qr`) or `party.show_qr`.
  `ma_api.py` asks `party/url` (the plugin reuses its join code until it expires, so asking
  every 5 min is safe and picks up a new one) and `party/config` (`party_name`, `qr_text`),
  again on `providers_updated`. Error 12 (unknown command) = no Party plugin, None = guest
  access off: the card then says why (`party_unavailable(...)`). Screen message `party` ->
  `Snapshot.party` -> part of the scene key, so a change rebuilds the scene; the renderer
  draws the card into the scene base (`Renderer.draw_qr_cards`, `qr_box`) and moves the cover
  / text and the clock left of it. QR with `segno` (new dependency, pure Python), drawn by
  Pillow at whole pixels per module with a 4-module quiet zone. The code keeps the screen on
  (night mode, blank idle). Checked with preview renders; **not yet tried against a real Music
  Assistant or scanned from a real screen.**
- WiFi QR code (2026-12-04): a second card, `WIFI:T:WPA;S:<ssid>;P:<password>;;` (`wifi_qr.py`,
  escapes `\ ; , : "`), from `[wifi]` in the config, switched by "WiFi QR code on screen" in
  Home Assistant (`make_wifi_entities`, `FrameRuntime.set_wifi_qr`) or `wifi.show_qr`. The
  network name and password are also Home Assistant texts ("WiFi QR network name", "WiFi QR
  password", `mode: password` so HA shows dots; `FrameRuntime.set_wifi_ssid` /
  `set_wifi_password` on a copy of `cfg.wifi`). `Entity.secret`: the value is never logged
  (also not by the MQTT restore) and not stripped. The password is plain text on the broker
  (retained); the user is fine with that for a guest network. `PartyQr` became the generic
  `QrCard(data, title, text)`; `Snapshot.qr_cards` is (wifi, party) without the ones that are
  off, and replaces `snap.party` in the scene keys, the renderer calls and the keep-the-screen-on
  rule. `Renderer._qr_column` stacks the cards in the centre-right; two cards are shrunk to the
  room of one card (code + title + two text lines), so the rest of the layout doesn't move. At
  1080p each code is then ~250 px (6-7 px per module). Below ~480 px screen height two codes are
  too small to scan (documented). Checked with preview renders and tests; **not yet scanned from
  the real screen.**
- Faster updates, honest counts (2026-12-04). A "sendspin-frame" update took ~65 s on the
  Zero 2 W: 33 s of `apt-get update` + `install` of packages that were already there (apt
  reads all package lists, ~30 s a time) and 12 s for three systemd reloads (~4 s each:
  `disable --now getty`, `daemon-reload`, `enable`). install.sh now checks the packages with
  `dpkg-query` and only runs apt for missing ones (so "all" no longer refreshes the lists
  twice), copies the unit + `daemon-reload` only when it changed, and disables / enables only
  when needed. "Sendspin updates" stayed at 2 forever: it counted aiosendspin 12.1.1 /
  aiosendspin-mpris 3.0.0 although sendspin 9.1.0 (the newest) wants `~=10.2.2` / `~=2.1.1`.
  The check now asks `uv pip install --dry-run --upgrade` (what install.sh runs, ~10 s on the
  Zero) what an update would install: `installable` per Sendspin package, held-back releases
  in the `waiting_for_sendspin` attribute; the Python package count uses it too (without the
  dry run, e.g. offline: the old count, plus an `upgrades:` check error). The restart at the
  end of an update stops the process that follows it (SIGTERM, exit -15): no longer reported
  as "update failed", since the update runs in its own unit and goes on.
- Debloat (2026-11-30), because the Zero 2 W felt laggy: `bin/sendspin-frame-debloat`, run by
  install.sh (so also by every "Update sendspin-frame"). It masks bluetooth + hciuart (and adds
  `dtoverlay=disable-bt` to config.txt, in a marked block that `--undo` removes), ModemManager,
  triggerhappy, udisks2 and man-db.timer (plus the man-db `auto-update` flag via debconf).
  It also turns WiFi power saving off: NetworkManager conf.d `wifi.powersave = 2`, plus `iw`
  so it applies straight away. Each item is skipped when not installed. Opt-outs are kept in
  `KEEP` in /etc/sendspin-frame/debloat.conf. The update helper runs install.sh without
  arguments, so a command-line flag alone would be forgotten at the next update. `--undo ITEM`
  adds the item to KEEP; `install.sh --no-debloat` puts `all` there. avahi stays on on purpose
  (`<hostname>.local`). Tested in Git Bash with fake systemctl / iw / debconf. **Not yet tried
  on the Pi.**

## Bugs found and fixed during testing

1. The progress bar didn't follow pause or seek on the same track: the draw closure captured an
   old `Track`. It now reads the live track.
2. Non-square covers showed black bars (server letterboxing). They are now trimmed.
3. RGB565 conversion was too slow for crossfades. It's now uint8 math, with dithering only on
   final frames.
4. The thread attribute `_stop` clashed with `threading.Thread` internals. Renamed.

## Testing status

- ✅ End-to-end on a desktop: the fake server played track 1, track 2, paused, then stopped. The
  idle screen then showed the photo slideshow. Screens were rendered to PNG and checked by eye.
- ✅ Unit tests pass. A clean `pip install .` works. The installer passes `bash -n`.
- ❌ **Not yet tested on a real Pi**: framebuffer output, colour depth, `display.rotate`
  direction, console hiding (KDSETMODE plus CAP_SYS_TTY_CONFIG), HDMI or DAC audio, and
  performance on the Zero 2 W.
- ❌ **Not yet tested with real Music Assistant playback**, in particular whether MA pushes
  artwork images and group playback state the way the fake server does.

**Caution when testing on a desktop:** the real Music Assistant on the LAN auto-discovers test
players over mDNS. Always run local tests with `--interface 127.0.0.1`. An earlier test player
named **"Pi Frame Test"** may still be listed in MA and can be deleted there.

## Git / GitHub status

- Target repo: https://github.com/Benoit-LdL/sendspin_frame.git (empty when last checked).
- Done: `git init -b main` in this folder, and placeholder links replaced with
  `Benoit-LdL/sendspin_frame`.
- **Not done yet:** git user.name and user.email (not configured on this machine), the first
  commit, `git remote add origin ...`, and `git push -u origin main`. Pushing needs GitHub
  credentials (a token or an SSH key). `gh` is not installed.
- This `HANDOFF.md` is in the project folder. Decide whether to commit it or delete it.

## Next steps

1. Commit and push (see above).
2. On the Pi: clone the repo, run `sudo ./install.sh`, set `photos.url` (and `sendspin.name`,
   `sendspin.audio_device`) in `/etc/sendspin-frame/config.toml`, then reboot.
3. Check `cat /sys/class/graphics/fb0/bits_per_pixel`, `journalctl -u sendspin-frame -e`, and
   CPU use during crossfades (lower `transition_fps` or set `transition_ms = 0` if needed).
4. Ideas not built yet: touchscreen controls (controller role: play/pause/next), and CJK font
   fallback. (Done: a "now playing" popup next to the badge on the photo screen, `photos.show_now_playing`.)

## Resuming development on a desktop

```bash
uv venv && uv pip install -e . pytest
python -m pytest -q tests
# Fonts: put Inter-{Light,Regular,Medium,SemiBold,Bold}.ttf in ./fonts (gitignored),
# from https://github.com/rsms/inter/releases (v4.1, extras/ttf/).
python tools/preview.py --out previews --art cover.jpg --photo photo.jpg
```
For the full end-to-end test, see "Development" in README.md.
