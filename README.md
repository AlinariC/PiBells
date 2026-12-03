<p align="center">
  <img src="static/pibells-logo.png" width="160" alt="PiBells logo"/>
</p>

<h1 align="center">PiBells</h1>

<p align="center">
  <b>Network bell scheduling for Raspberry Pi</b>
</p>

PiBells turns a Raspberry Pi into a browser-managed bell controller. It can play audio locally, stream bells to Barix devices, scan the local network for devices, and maintain multiple weekly schedules from a compact web console.

## What changed in this revival

- Removed the retired licensing server integration and all registration UI/API code.
- Replaced deprecated Linux shadow-password authentication with a first-run PiBells admin account.
- Added stable schedule and quick-button IDs so events can be edited safely.
- Added safer JSON persistence, file upload naming, duplicate device handling, and path traversal protection.
- Reworked the interface into a modern dashboard with shared navigation, responsive layouts, dark/light themes, and clearer operational states.

## Features

- Multiple named schedules with a weekly event board
- Enable, disable, edit, play, and delete individual bell events
- Quick-play buttons with colors, icons, and optional loop-until-stopped playback
- Audio upload, rename, test, and protected delete behavior
- Bundled default sample pack for routine bells and plain-language emergency prompts
- Barix device management with nickname support, online status checks, and selectable multi-range discovery
- Local Raspberry Pi playback through `ffplay` or `aplay`
- UDP streaming to Barix devices on port `3030`
- First-run admin setup and password change from the settings page
- Reboot control from the web UI
- PWA manifest and cached static assets for resilient local use

## Hardware

- Raspberry Pi 4 or newer recommended
- Raspberry Pi OS Lite 64-bit based on Debian Trixie for new installations. Existing Bookworm controllers remain supported.
- Network connection by Ethernet or Wi-Fi
- Optional Barix Exstreamer devices or a local speaker

## Installation

Run the installer on the Pi with `sudo`:

```bash
curl -L https://raw.githubusercontent.com/alinaric/PiBells/main/install.sh | sudo bash
```

The script installs system dependencies, creates a Python virtual environment, clones or updates the repo, installs Python packages from `requirements.txt`, and configures PiBells behind nginx as a systemd service.

After installation, open:

```text
http://<raspberrypi-ip>/
```

On first launch PiBells redirects to `/setup`, where you create the local admin account. No external licensing server is required.

## Local Development

```bash
python3 -m venv .venv
. .venv/bin/activate
pip install -r requirements.txt -r requirements-dev.txt
PIBELLS_DISABLE_DAEMON=1 uvicorn app.main:app --reload
```

Then open `http://127.0.0.1:8000/`.

Runtime data such as `pibells-auth.json`, `audio.json`, and `buttons.json` is intentionally ignored by git.

## Threadhall TLS

Current arm64 Trixie Lite images ship OpenSSL 3.5, whose default TLS 1.3 offer
includes the hybrid `X25519MLKEM768` group. The Threadhall HTTPS endpoint selects
the group. Legacy Bookworm ships OpenSSL 3.0 and uses classical key agreement.
See the [Raspberry Pi OS release inventory](https://www.raspberrypi.com/software/operating-systems/)
and [OpenSSL group documentation](https://docs.openssl.org/3.5/man3/SSL_CTX_set1_curves/).

When the PiBells service uses an operator-provided Python 3.15 or later, it can
report the group from its last successful HTTPS sync on the next check-in.
Use an interpreter linked to OpenSSL 3.5 or later for hybrid TLS and build
the PiBells venv with that interpreter. The installer continues to use the OS
Python. A controller without the socket accessor can still sync and appears as
Unknown in Threadhall.

Check the service interpreter's OpenSSL version and reporting support with:

```bash
~/pibells-venv/bin/python -c 'import ssl; print(ssl.OPENSSL_VERSION); print(hasattr(ssl.SSLSocket, "group"))'
```

## Default audio samples

PiBells ships with replaceable default samples for Threadhall sound keys:

- Routine transitions: `start_day`, `passing`, `lunch`, `end_day`, and `test`
- Emergency prompts: `emergency`, `hold`, `secure`, `lockdown`, `evacuate`, `shelter`, `medical`, and `all_clear`

The emergency files are generic sample recordings, not district policy. Districts can upload their own approved audio from the PiBells admin page and point schedules or buttons at those files. To regenerate the bundled samples on macOS with `say` and `ffmpeg` available:

```bash
python3 scripts/generate_default_audio.py
```

## Testing

```bash
PIBELLS_DISABLE_DAEMON=1 pytest
```

## Notes

- Existing `schedule.json` files without event IDs are migrated automatically.
- Existing `buttons.json` files without button IDs are migrated automatically.
- Uploaded audio filenames are sanitized and de-duplicated.
- Deleting audio that is used by schedules or quick buttons requires confirmation in the UI and removes those references when forced.
- Barix UDP discovery uses port `30718`. Active subnet discovery can be narrowed with saved CIDR ranges such as `10.80.2.0/24`.
