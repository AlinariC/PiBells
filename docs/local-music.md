# Local music control

Music is opt-in: `PIBELLS_MUSIC_ENABLED` defaults to `0`. Enabling it requires
`ffmpeg`; a selected local output also requires `aplay`. It advertises
`music_library_v1` through the existing device sync only when the feature is
enabled and FFmpeg is available. Importing the application starts no music
threads. The existing daemon/sync disable flags also prevent music startup.

The candidate uses clean PiBells baseline `d6030b5`. The original legacy pairing,
configuration, bell sync, schedule, calendar, request and acknowledgement bodies
are preserved behind opt-in feature wrappers. Music accepts existing paired
configurations without a newer `authority` object. Its private cache/journal
identity hashes the normalized paired origin/path, device UUID and token hash;
pairing changes stop music and reject late responses without migrating or
purging bell schedules.

## Playback and volume

The dashboard controls locally cached MP3s. One decoder produces stereo signed
16-bit PCM at 44.1 kHz. Music gain is applied once before the same PCM buffer is
sent to every selected Barix encoder and local output. The selected volume is
linear digital amplitude: the default is 25%, the ceiling is 50%, and mute is
zero. These controls do not alter speaker settings, ALSA master volume, or bell
and emergency levels. Digital percentages do not establish acoustic loudness.

Volume/mute changes take effect without restarting a playing decoder. Playing
volume is acknowledged only after all selected output pipes accept the adjusted
buffer. Paused controls acknowledge the stored setting for a later Resume;
Stop confirms silence. `applied_volume_percent` is zero when muted. A cloud
command acknowledgement means accepted, while subsequent music telemetry reports
actual playback state.

Pause retains the decoded position and original session expiration. Resume
starts decoding at that position. Sessions have a maximum of 30 minutes, with
wall-clock and monotonic expiration checks, including while paused. Tracks do
not repeat automatically.

## Cache, commands and priorities

The separate music sync polls every two seconds while active/paused and five
seconds while idle, independently of the bell sync. Authenticated downloads run
on a separate worker so cache population cannot block Stop polling. Network
requests have timeouts; dashboard Stop is not instantaneous.

Downloads stay on the paired origin, refuse redirects, validate MP3 filename,
header, exact size and SHA-256, and publish atomically under `music/`. Limits are
25 MiB per track, 200 entries and 512 MiB per manifest. Cleanup is restricted to
owned hash-named music files/directories; bell audio is separate. Symbolic-link
cache directories are refused.

Commands use durable receipts and increasing revisions. Stop suppresses older
Play commands, including in the same batch. There is no playback on startup,
reconnection or library synchronization: a fresh manual Play is required.
Every bell interrupts music before the existing bell output path starts, and
music remains blocked until those bell processes finish. An emergency latches
that block until All Clear. Music never resumes automatically after a bell.
Priority epochs, server request timestamps and manual revision barriers reject
late Play responses. Music failures preserve the existing bell output path.

## Verification and rollout

Tests use temporary runtime directories, fake processes/pipes/downloads and a
test guard that rejects real subprocesses, HTTP requests and socket traffic.
They do not exercise physical audio. Do not test by playing a song, bell or tone
through production equipment.

The deployed Pi source versions, service environments, output wiring, receiver
buffering and audible pause/volume behavior remain unverified. A compatible
repository baseline is not proof of the deployed version. Keep the feature
disabled until the exact installed source/configuration is inspected read-only
and a rollback is prepared. Deployment, service restarts and activation require
the separately approved maintenance window. Do not run `install.sh` during
school: it upgrades packages, pulls source and restarts services. Audible testing
requires separate explicit authorization; it is excluded from this rollout.
