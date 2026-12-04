# sendspin-frame

A **Sendspin player for [Music Assistant](https://music-assistant.io)** that also drives a screen:
album art, title, artist and progress while music plays, and a **Nextcloud
[Photo Frames](https://apps.nextcloud.com/apps/photo_frames) slideshow** with a clock when idle.

It's built for a **Raspberry Pi Zero 2 W running Raspberry Pi OS Lite**. It needs no desktop,
X11, Wayland or browser. It draws straight into the Linux framebuffer with Pillow, so it starts in
seconds and leaves the Pi's 512 MB of RAM and CPU for the audio.

| Now playing | Idle: photo frame |
|---|---|
| ![Now playing](docs/screenshots/now-playing.jpg) | ![Photo frame](docs/screenshots/photo-frame.jpg) |
| **Paused, no cover art** | **Idle without photos** |
| ![Paused](docs/screenshots/now-playing-paused-no-art.jpg) | ![Clock](docs/screenshots/idle-clock.jpg) |
| **Slideshow during music** | **Pairing with Music Assistant** |
| ![Slideshow during music](docs/screenshots/photo-frame-music.jpg) | ![Pairing code](docs/screenshots/pairing.jpg) |

Portrait screens get a stacked layout ([screenshot](docs/screenshots/now-playing-portrait.jpg)).

## Features

- **Synchronised audio playback.** This is the official `sendspin daemon`, unchanged, so it stays
  in sync with your other Sendspin speakers. Volume, grouping, FLAC/PCM and reconnects all work
  the same.
- **Now playing screen.** Shows the cover art on a blurred backdrop taken from the cover. Long
  titles wrap and get truncated. The progress bar colour comes from the artwork. There is a pause
  indicator. Track changes crossfade. The Music Assistant logo in the top-right corner shows the
  connection, as on the photo frame.
- **Photo frame when idle.** Shows the current photo of your Nextcloud Photo Frames frame,
  including where and when it was taken, with a clock and the date. A small Music Assistant logo
  in the corner shows the connection: green when connected, red when not. The frame's rotation schedule
  is the one you set in Nextcloud. Photos crossfade.
  When the slideshow keeps going during music, a small popup next to that logo shows what's
  playing: an icon for music, radio, podcast or audiobook, then the title, artist and album,
  station, podcast or book. Long text scrolls. The type and the station / show name come from
  Music Assistant's API, which needs a token (see `[music_assistant]` in the example config).
- **Light on the Pi.** It only redraws what changes: a progress tick rewrites a few pixel rows.
  Decoding and rendering run in a low-priority thread, so the audio has priority.
- **Home Assistant control over MQTT.** Choose between the cover and the photo slideshow while
  music plays, and show or hide the system stats, from Home Assistant. The device sets itself up
  through MQTT discovery.
- **Party QR code.** One switch in Home Assistant shows the guest QR code of Music Assistant's
  Party plugin in the centre-right of the screen, so guests can add songs to the queue.
- **WiFi QR code.** Another switch shows a code that logs guests' phones in to your WiFi, with
  the password written under it. With both on, the WiFi code sits above the Party code.
- **Updates from Home Assistant.** The Pi checks every few hours how many Raspberry Pi OS
  packages and Python packages can be updated, and whether there is a newer sendspin-frame. The
  counts show up as sensors, and buttons install the updates. The screen tells you when there
  is a newer sendspin-frame, and shows the output of a running update live.
- **What's playing, in Home Assistant.** Track title, artist, album and the Sendspin pairing
  code as sensors, the same ones a Sendspin ESPHome speaker has, so one dashboard card fits both.
- **Diagnostic sensors in Home Assistant.** CPU temperature, frequency and use, memory, uptime,
  loop time, reset reason, IP and MAC address, WiFi signal: the same figures an ESPHome speaker
  reports, plus a **Restart** button.
- **Optional system stats.** CPU use, RAM use, CPU temperature and WiFi quality in the
  top-left corner, with the available updates under them.
- **OLED burn-in protection.** Optionally moves the picture by a few pixels every few minutes.
- **Optional night mode.** The screen switches off in a time window you choose, and wakes up when
  music starts.
- Works with any framebuffer screen: HDMI, DSI or SPI, at 16 or 32 bpp, landscape or portrait,
  with software rotation.

## How it works

```
                 Music Assistant (Sendspin provider)
                          │  websocket, mDNS discovery
                          ▼
┌──────────── sendspin-frame (one process) ──────────────────┐
│ upstream `sendspin daemon`  ── roles: player               │──► ALSA ─► speakers
│   + metadata & artwork roles (title, progress, cover JPEG) │
│                │                                           │
│                ▼                                           │
│ render thread (Pillow) ── scenes, crossfades ──────────────│──► /dev/fb0 ─► screen
│                ▲                                           │
│ Photo Frames poller ── GET <frame-url>/image (+ Expires) ──│◄── Nextcloud
└────────────────────────────────────────────────────────────┘
```

- Sendspin's **artwork role** sends the cover as a JPEG at the exact size the screen needs. No
  extra HTTP requests or image scaling are needed. If a server only sends an `artwork_url`, that
  URL is fetched as a fallback.
- The Photo Frames app serves its current photo at `<frame url>/image`. It's public, needs no
  login, and has an `Expires` header that says when the next photo is due. sendspin-frame does
  what the app's web page does, without the web browser.

## What you need

- A Raspberry Pi Zero 2 W (any Pi works), running **Raspberry Pi OS Lite 64-bit** (Bookworm or
  Trixie).
- A screen: an HDMI monitor, the official DSI touch display, an SPI TFT, and so on.
- An audio output. The Zero has no headphone jack, so use HDMI audio, a USB DAC or an I²S DAC
  HAT.
- Music Assistant with the **Sendspin** player provider enabled.
- Optional: Nextcloud with the **Photos** and **Photo Frames** apps.

## Install (on the Pi)

```bash
sudo apt install -y git
git clone https://github.com/Benoit-LdL/sendspin_frame.git
cd sendspin_frame
sudo ./install.sh
sudo reboot
```

The installer does the following:
- Installs PortAudio and fonts (Inter, falling back to DejaVu), and [uv](https://docs.astral.sh/uv/).
- Creates the `sendspin` system user.
- Installs the app into `/opt/sendspin-frame`. uv provides Python ≥ 3.12, downloading it on
  Bookworm if needed.
- Writes `/etc/sendspin-frame/config.toml`.
- Installs and starts the `sendspin-frame` systemd service.
- Frees the screen for the app: disables the login prompt on tty1, and adds `consoleblank=0
  vt.global_cursor_default=0 logo.nologo` to `cmdline.txt`. A backup of `cmdline.txt` is saved
  next to it. Run with `--no-boot-tweaks` to skip the `cmdline.txt` changes.
- Switches off background services the player doesn't need, and WiFi power saving (see below).
  Run with `--no-debloat` to skip this.

Run it again after a `git pull` to update. Your config is kept.

The player then shows up in Music Assistant on its own, through mDNS.

### Background services the installer switches off

Raspberry Pi OS Lite still runs a few services that a sendspin-frame never uses. On a Pi Zero
2 W they take RAM, CPU time and radio time away from the audio and the screen. So `install.sh`
runs `sendspin-frame-debloat`, which switches these off:

| Item | What |
|---|---|
| `bluetooth` | Bluetooth: `bluetoothd`, `hciuart`, and the radio itself (`dtoverlay=disable-bt` in `config.txt`, from the next reboot). On the Zero, Bluetooth and WiFi share one chip and antenna. |
| `modemmanager` | ModemManager, for 3G/4G modems. |
| `triggerhappy` | Hotkey daemon for keyboards. |
| `udisks2` | Disk automounting, for desktops. |
| `man-db` | Rebuilds of the man page index: daily, and after every `apt install` (slow on a Zero). `man` itself still works. |
| `wifi-powersave` | WiFi power saving. The WiFi dozes between packets, which gives lag spikes (SSH, audio). |

The services are masked (`systemctl mask`), not uninstalled. Items that aren't installed are
skipped. SSH, mDNS (`avahi-daemon`, for `<hostname>.local`), NetworkManager, time sync, cron and
swap are not touched.

- `sendspin-frame-debloat --status` shows what is off.
- `sudo sendspin-frame-debloat --undo bluetooth` switches an item back on (`--undo all` for
  every item). It also adds the item to `KEEP` in `/etc/sendspin-frame/debloat.conf`, so
  updates leave it alone from then on. To switch it off again, remove it from `KEEP` and run
  `sudo sendspin-frame-debloat`.
- `install.sh --no-debloat` puts `all` in `KEEP`: nothing is switched off, now or by updates.

## Configure

Edit `/etc/sendspin-frame/config.toml`, then run `sudo systemctl restart sendspin-frame`. Every
option is documented in [`config.example.toml`](config.example.toml). The ones you'll likely
touch:

```toml
[sendspin]
name = "Living Room Frame"            # name in Music Assistant
audio_device = ""                     # see below
server_url = "ws://192.168.1.10:8927/sendspin"   # Music Assistant (recommended, see below)

[photos]
url = "https://cloud.example.com/apps/photo_frames/<token>"

[display]
pixel_shift = 6                       # OLED: move the picture a few pixels now and then
sleep = "23:30-07:00"                 # screen off at night, wakes for music
rotate = 0
```

### Home Assistant (MQTT)
With an MQTT broker (for example the Mosquitto add-on), add to the config:
```toml
[mqtt]
host = "192.168.1.10"        # your Home Assistant / broker address
username = "mqtt-user"
password = "..."
```
After a restart, a device named after the player shows up under **Settings → Devices &
services → MQTT**, with:
- **Screen during music**: *Cover art* or *Photo slideshow*.
- **System stats on screen**: CPU use, RAM use, CPU temperature and WiFi quality (left out on a
  wired connection) in the top-left corner.
- **Party QR code on screen**: the guest QR code of Music Assistant's
  [Party plugin](https://www.music-assistant.io/plugins/party/) in the centre-right of the
  screen, on the cover, photo and clock screens (see *Party QR code* below).
- **WiFi QR code on screen**: a code that logs guests' phones in to a WiFi network, above the
  Party code when both are on (see *WiFi QR code* below).
- **WiFi QR network name** and **WiFi QR password** (under *Configuration*): the network the
  code is for. The password shows as dots. A change shows on screen straight away.
- **Photo Frames URL** (under *Configuration*): the slideshow's public Photo Frames link. A new
  URL takes effect straight away, no restart needed; clear it to turn the slideshow off.
- **Audio buffer** (under *Configuration*, a list from 256 kB to 16384 kB): how much audio
  Music Assistant may send ahead (see *WiFi* below; *Sendspin default* = sendspin's own
  32 MB). A `sendspin.buffer_kb` that isn't in the list is added to it. The size is part of
  the player's greeting to Music Assistant, so a change is saved and takes effect at the next
  start: press **Restart** when you're done (you can change it several times before that).
  Its attributes show the size in use now (`in_use`) and whether a restart is still needed
  (`restart_needed`).

These are kept across restarts and can be used in automations, for example the slideshow
only during the evening. `now_playing.screen`, `display.show_stats`, `party.show_qr`,
`wifi.show_qr`, `wifi.ssid`, `wifi.password`, `photos.url` and `sendspin.buffer_kb` in the
config are the defaults until the first change in Home Assistant; after that, Home Assistant's
value wins.

#### Party QR code
Guests scan the code with their phone and add songs to the queue, no account needed: it's
the join link of Music Assistant's Party plugin (the same code its Party dashboard shows).
It needs:
- `[music_assistant] token` in the config (the link comes from Music Assistant's API).
- In Music Assistant: the **Party** plugin, with **Enable Guest Access via QR Code** on. Its
  The card's title is *Party*, or *Party: <its **Party Name**>*, and under the code its
  **QR Code Text**, or else *Scan to add songs to the queue* (like the WiFi card).
- Without **Remote Access** in Music Assistant, the link only works on your own network, so
  guests need to be on your WiFi.

The code moves the cover and the clock to the left to make room. It keeps the screen on, also
during `display.sleep` and with `idle.mode = "blank"`. The Party plugin's code stays valid for
its **Party Duration** (8 hours by default); sendspin-frame asks for the link every 5 minutes,
and straight away when the plugin's settings change, so a new code shows up by itself. When
there's no code to show (no Party plugin, guest access off, no token), the card says why.

#### WiFi QR code
Guests point their phone's camera at the code and tap **Join**: no typing the password. Set the
network in Home Assistant (**WiFi QR network name** and **WiFi QR password**), or in the config:
```toml
[wifi]
ssid = "Guests"
password = "..."
security = "WPA"      # WPA (also WPA2 / WPA3), WEP, or "nopass" for an open network
hidden = false        # true if the network doesn't broadcast its name
show_password = true  # also write the password under the code
```
The card shows **WiFi: \<name\>** above the code and the password under it. Like the Party
code, it keeps the screen on. With both codes on, they share the room one card takes: WiFi on
top (guests join it first), Party under it. On very small screens (under about 480 pixels high)
two codes get too small to scan, so show one at a time there.

The password is never written to the log. Home Assistant shows it as dots, but it travels over
MQTT and sits on the broker (retained) as plain text, like every other setting, and anyone who
can see the screen can read it. Use a guest network.

What's playing, as on a Sendspin ESPHome speaker (so the same dashboard card works for both):
- **Track title**, **Artist** and **Album**: as Music Assistant sends them, so for a radio
  station the title can be the station and the album the frequency and genre. Empty when
  nothing plays or the player is disconnected.
- **Sendspin pairing code**: the code Music Assistant asks for when it pairs with the player
  (it's also shown full screen). *Unknown* the rest of the time.

The device also has diagnostic sensors, like an ESPHome speaker:
- **CPU temperature**, **CPU frequency**, **CPU use**, **RAM use**, **Free memory**.
- **Uptime**: when the Pi started; Home Assistant shows it as "2 days ago".
- **Loop time**: the longest the player's main loop (the one that feeds the audio) was held up
  since the previous update, in ms. A few ms is normal; tens of ms or more and the audio may
  stutter.
- **Reset reason**: why sendspin-frame last started: *Pi restarted*, *Power loss or crash*,
  *Restart from Home Assistant*, *sendspin-frame updated*, *sendspin-frame restarted*,
  *sendspin-frame crashed* or *First start*. Kept in `sendspin-frame-run.json` in the settings
  directory (`/var/lib/sendspin-frame`).
- **IP address**, **MAC address** and **WiFi signal** (stays unknown on a wired connection).

They update every `mqtt.stats_interval` seconds (default 30; 0 switches them off).

A **Restart** button (under *Configuration*) reboots the Pi, like an ESPHome device's. It goes
through the same root helper as the update buttons (installed by `install.sh`), and does
nothing while an update is installing.

#### Updates from Home Assistant
The same device also gets (switch off with `updates.enabled = false`):
- **System package updates**: how many Raspberry Pi OS packages `apt` can upgrade. The
  attributes list them, and say whether a reboot is required.
- **sendspin-frame updates**: how many things the *Update sendspin-frame* button would change:
  the Python packages in the app's venv that the update would upgrade (a dry run of its
  `uv pip install --upgrade`, so a release that another package doesn't allow yet isn't
  counted), plus one when there are new commits on the branch you installed from. The
  attributes list the packages, the installed and latest commit, and the latest commit
  message. The Sendspin packages are not counted here (see the next sensor).
- **Sendspin updates**: how many of the Sendspin packages (`sendspin`, the audio player at the
  heart of all this, and its protocol libraries `aiosendspin`, `aiosendspin-mpris`)
  *Update sendspin-frame* would upgrade. It installs the newest `sendspin`; the libraries
  follow what that `sendspin` release asks for (`sendspin` 9.1.0 wants `aiosendspin` 10.2.x).
  A newer library that `sendspin` doesn't allow yet isn't counted: it's listed in the
  `waiting_for_sendspin` attribute until a `sendspin` release moves to it. The other
  attributes list the installed and latest versions, and the `sendspin` requirement of the
  installed sendspin-frame and of the newest one on GitHub.
- **Update status** (diagnostic): *Idle*, *Checking*, *Updating ...* or *Failed*, with the time
  of the last check and the error if there was one.
- Buttons **Check for updates**, **Update system packages** (`apt-get full-upgrade` and
  `autoremove`), **Update sendspin-frame** (fetches the newest code into
  `/usr/local/src/sendspin-frame`, runs its `install.sh`, which also upgrades the Python
  packages, and restarts the service) and **Update all** (both in one go: the system packages
  first, then sendspin-frame, which ends with the restart; stops if the system part fails).

Everything about updates on the screen sits in the top-left corner, on a dark background so it
stays readable on bright photos:

- Whenever sendspin-frame has updates (new commits or newer Python packages, the same count as
  the sensor), a line says so (*Updates: sendspin-frame 3*), with or without the system stats.
  This one also works without `[mqtt]`.
- With the system stats on, that line also counts the Sendspin packages and the system
  packages (*Updates: sendspin-frame 3 · sendspin 1 · system 12*), under the stats.
- While an update runs (any of the update buttons), its output live, console-style: the last few lines of
  apt or install.sh, under the stats. It stays 30 s after a successful update and 5 minutes
  after a failed one (with the error). An *Update sendspin-frame* ends with the service
  restarting, so that one simply disappears.

`updates.show_on_screen = false` switches all of this off; `updates.show_progress = false` only
the live output.

Checks run shortly after start and then every `updates.check_hours` (default 6). Put the
counters on a dashboard, or use them in an automation that sends a notification. For
automations, the state goes to `unknown` until the first check after a start.

Updates run as root, so `install.sh` installs a small helper at
`/usr/local/sbin/sendspin-frame-update` and a sudoers rule (`/etc/sudoers.d/sendspin-frame`)
that lets the `sendspin` service user run exactly that command. Updates run as a transient
systemd unit, so they finish even when sendspin-frame itself is restarted. Their output is in
`journalctl -u sendspin-frame-update`. The *Update sendspin-frame* button does nothing more
than `git pull` + `sudo ./install.sh` would, on a copy of the repository it keeps itself; your
own checkout isn't touched. If you installed from a plain folder instead of a git clone, the
button only upgrades the Python packages.

### OLED TVs and burn-in
Set `display.pixel_shift = 6`. Every `pixel_shift_minutes` (default 3) the whole picture moves to
a new spot, at most 6 pixels from the centre, like the "screen shift" of OLED TVs. The clock and
text then never stay on exactly the same pixels. Also turn on the TV's own protection features if
it has them ("Screen Shift", "Pixel Orbit", "Logo Luminance").

### Photo Frames link
In Nextcloud, open **Photos**, create an album with the photos you want, and then go to **Photo
Frames → New frame**. Pick the album and the rotation settings, such as *every 1 hour* or *daily
from 07:00 to 23:00*, and copy the frame's public link into `photos.url`. The link looks like
`https://<your-cloud>/apps/photo_frames/<64 characters>`.

### Boot text size
The text console shown while the Pi boots uses its own font. To make it smaller (or bigger), run
`sudo dpkg-reconfigure console-setup` (pick *Terminus* and a size such as `8x16` or `6x12`), or
set `FONTFACE` / `FONTSIZE` in `/etc/default/console-setup` and run `sudo setupcon`.

### Audio output
```bash
sudo -u sendspin /opt/sendspin-frame/.venv/bin/sendspin audio-devices list
```
Put the index or name you want into `sendspin.audio_device`. For HDMI audio on a Pi, pick the
`hdmi:` / `vc4hdmi` entry. For a DAC HAT, enable its overlay in `/boot/firmware/config.txt`
first.

### Sync with other speakers
Set the delay in **Music Assistant's player settings** for this player. Music Assistant sends it
to the player on every connection and whenever you change it, so it applies immediately. The
config's `delay_ms` is only used until Music Assistant connects, because Music Assistant's value
replaces it.

### WiFi
A Pi Zero 2 W only has 2.4 GHz WiFi and a small antenna, so the link is easily full. Behind a
TV it often carries only 4-8 Mbit/s, and the music (FLAC) already takes about 1.4 Mbit/s.
When the link is full, everything waits in line behind the downloads: the clock-sync messages
(sync errors, resyncs), a pause from Home Assistant (takes effect late), and the audio itself
(underruns). So sendspin-frame keeps its own traffic small:

- **The audio buffer is capped** (`sendspin.buffer_kb` or the *Audio buffer* setting in Home
  Assistant; default 1536 kB, about 6-9 s). sendspin
  itself tells Music Assistant it can buffer 32 MB. Music Assistant then sends ~30 s of audio
  at every track start, as fast as the network goes, and on a Pi Zero that blocks the WiFi
  for 10-25 s. With a good connection you can raise it (more margin for WiFi hiccups); 0 =
  sendspin's own 32 MB.
- **Photos download slowly** (`photos.download_kbps`, default 150 kB/s), and not at all
  while music plays with the cover art on screen (the photo isn't visible then), nor in the
  first 15 s of a track (while the player fills its buffer). The cover art fallback (when
  Music Assistant sends only a link) is rate limited the same way.

With the system stats on, the *ping* number on screen shows how busy the link is. If it still
jumps to hundreds of ms, the WiFi itself is the problem: move the Pi away from the back of
the TV, change the router's 2.4 GHz channel, or use a USB Ethernet adapter.

## Troubleshooting

| Symptom | Fix |
|---|---|
| Nothing on screen | `journalctl -u sendspin-frame -e`. Check that `/dev/fb0` exists (`ls /dev/fb*`). On HDMI, the screen must be connected at boot. |
| Blinking cursor / text on top | Reboot after install (needs the `cmdline.txt` options). Check that `getty@tty1` is disabled. |
| Colours look wrong / picture garbled | Check `cat /sys/class/graphics/fb0/bits_per_pixel` (16, 24 or 32 are supported) and open an issue with the value. |
| No sound | Choose the device explicitly (see *Audio output*). `alsamixer` to check levels. |
| Player offline / not in Music Assistant | Set `server_url = "ws://MA_IP:8927/sendspin"` under `[sendspin]`: the player then connects to Music Assistant itself and reconnects after restarts. Without it, Music Assistant has to discover the player over mDNS, which can fail across Docker/VM networks or miss a quick restart. |
| Photos don't appear | Open `<your frame url>/image` in a browser. It must show a photo. For self-signed certs, set `photos.verify_tls = false`. |
| Slow screen changes, high CPU use | Set `transition_ms = 0` to turn off crossfades. On a big TV, also lower the screen resolution (see below). |
| Screen is upside down / sideways | `display.rotate = 180` (or `90` / `270`). |
| Update status says *Failed* | Check the `error` attribute. `sudo -u sendspin sudo -n /usr/local/sbin/sendspin-frame-update check` should print a JSON report; if it asks for a password, re-run `install.sh` to put the sudoers rule back. Output of the updates themselves: `journalctl -u sendspin-frame-update`. |

### Lower the screen resolution

On a big TV the Pi often runs at 1920x1080 (2 million pixels per picture). At 1280x720 it has
less than half as many pixels to draw, which helps on a Pi Zero 2 W, and the TV upscales it.
The resolution is chosen at boot. Add a `video=` option to the end of the single line in
`/boot/firmware/cmdline.txt` (keep it all on one line), then reboot:

```bash
sudo sed -i '1 s/$/ video=HDMI-A-1:1280x720@60/' /boot/firmware/cmdline.txt
sudo reboot
```

`journalctl -u sendspin-frame | grep Framebuffer` should then show `1280x720`. Use `HDMI-A-2`
for the second HDMI port of a Pi 4 or 5. To go back to the TV's own choice, remove the
`video=...` option again.

## Development (no Pi needed)

```bash
uv venv && uv pip install -e .
# Render the screens to PNG to tweak the design:
python tools/preview.py --out previews --art cover.jpg --photo photo.jpg
# Full end-to-end test: a fake Music Assistant plus a fake Photo Frames server.
# --interface 127.0.0.1 keeps your real Music Assistant from discovering the test player.
python -m sendspin_frame --frame-config dev.toml --frame-device png:/tmp/screen.png \
    --settings-dir /tmp/sf-settings --interface 127.0.0.1 --disable-mpris &
python tools/test_server.py --art cover1.jpg --art cover2.jpg --photo p1.jpg --photo p2.jpg
# then watch /tmp/screen.png (e.g. `eog /tmp/screen.png`)
```
For `dev.toml`, set `photos.url = "http://127.0.0.1:8099/apps/photo_frames/test"`.

Project layout:

```
sendspin_frame/
  __main__.py    entry point: loads config, hands all other options to `sendspin daemon`
  daemon.py      upstream SendspinDaemon + metadata/artwork roles -> shared state
  engine.py      render thread: picks the screen, debounces, crossfades, partial updates
  renderer.py    Pillow scenes (now playing, photo, clock), fonts, colours
  display.py     framebuffer output (RGB565 dithering / XRGB8888), PNG output for testing
  photoframe.py  Nextcloud Photo Frames client
  ma_api.py      Music Assistant API client (media type + station / show name for the popup)
  mqtt.py        Home Assistant over MQTT (discovery, select / switch / sensor / button)
  updates.py     scheduled update checks and the update buttons (runs the root helper)
  update_helper.py  the root helper: apt / uv / git checks, updates as a transient systemd unit
  config.py      TOML config
  state.py       thread-safe state shared between asyncio and the render thread
tools/           preview renderer and fake server for testing
systemd/         service unit
bin/             sendspin-frame-update wrapper and sendspin-frame-debloat (both installed to
                 /usr/local/sbin)
install.sh       Raspberry Pi installer
```

`sendspin` is not pinned: an install or *Update sendspin-frame* takes its newest release.
sendspin-frame extends its daemon class and reads some of its internals, so a new release can
break the screen or the sync stats (the audio itself is upstream's code). At start-up the log
says which sendspin runs, and logs an error, with the command to go back to the tested
version, when a hook sendspin-frame needs is gone. The last tested version is
`TESTED_SENDSPIN` in `sendspin_frame/daemon.py`.

## Credits

- [Sendspin](https://www.sendspin-audio.com) and the
  [sendspin CLI](https://github.com/Sendspin/sendspin-python-cli) by the Music Assistant / Open
  Home Foundation folks.
- [Photo Frames](https://github.com/jeppester/nextcloud-photo-frames) for Nextcloud by Jesper
  Sørensen.
- The Music Assistant logo (status badge) comes from the
  [Music Assistant frontend](https://github.com/music-assistant/frontend) (Apache-2.0). It's only
  used to show the connection to Music Assistant; this project isn't affiliated with it.
- [Inter](https://rsms.me/inter/) typeface by Rasmus Andersson (SIL OFL).
- Sample images in the screenshots come from [Unsplash](https://unsplash.com) via picsum.photos.

## License

MIT, see [LICENSE](LICENSE).
