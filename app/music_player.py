"""Supervised music-only PCM gain and output fan-out. Nothing starts on import."""

from array import array
from dataclasses import dataclass
from datetime import datetime, timezone
import ipaddress
import os
from pathlib import Path
import signal
import subprocess
import sys
import threading
import time
from typing import Any, Callable, Dict, List, Optional

from .music_volume import MusicVolumePolicy, MusicVolumeState


PCM_RATE = 44100
PCM_CHANNELS = 2
PCM_FRAME_BYTES = 4
PCM_CHUNK_BYTES = 4096


def attenuate_pcm(data: bytes, gain: float) -> bytes:
    """Apply one shared attenuation step to little-endian signed 16-bit PCM."""
    if type(gain) not in (int, float) or not 0 <= gain <= 1:
        raise ValueError("Music gain must be an attenuation from zero to one")
    if len(data) % PCM_FRAME_BYTES:
        raise ValueError("Music PCM buffer must contain complete stereo frames")
    if gain == 0:
        return bytes(len(data))
    if gain == 1:
        return data
    samples = array("h")
    samples.frombytes(data)
    if sys.byteorder != "little":
        samples.byteswap()
    samples = array("h", (int(value * gain) for value in samples))
    if sys.byteorder != "little":
        samples.byteswap()
    return samples.tobytes()


@dataclass(frozen=True)
class MusicOutput:
    key: str
    ip: Optional[str] = None
    port: Optional[int] = None

    def __post_init__(self):
        if self.key == "local":
            if self.ip is not None or self.port is not None:
                raise ValueError("Local music output cannot contain a network target")
            return
        try:
            ip = str(ipaddress.IPv4Address(self.ip))
        except Exception as exc:
            raise ValueError("Music output must be a configured IPv4 target") from exc
        if type(self.port) is not int or not 1 <= self.port <= 65535 or self.key != f"{ip}:{self.port}":
            raise ValueError("Invalid music output port or key")


def session_deadline(value: str, *, now: float, maximum_seconds: int) -> float:
    if not isinstance(value, str):
        raise ValueError("Music session expiration is required")
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        raise ValueError("Music expiration must include a timezone")
    deadline = parsed.timestamp()
    if not now < deadline <= now + maximum_seconds:
        raise ValueError("Music session expiration exceeds policy or has elapsed")
    return deadline


class MusicPlayer:
    def __init__(
        self, *, popen: Optional[Callable] = None, now: Callable = time.time,
        monotonic: Callable = time.monotonic, terminate: Optional[Callable] = None,
        run_thread: bool = True,
    ):
        self._popen = popen
        self._now = now
        self._monotonic = monotonic
        self._terminate_override = terminate
        self._run_thread = run_thread
        self._lock = threading.RLock()
        self._stop = threading.Event()
        self._session_end = threading.Event()
        self._worker: Optional[threading.Thread] = None
        self._processes: List[Any] = []
        self._bell_processes: List[Any] = []
        self._bell_starting = 0
        self._emergency = False
        self._closed_sessions = set()
        self._volume: Optional[MusicVolumeState] = None
        self._status = "idle"
        self._track_id: Optional[str] = None
        self._path: Optional[Path] = None
        self._outputs: List[MusicOutput] = []
        self._expires_at: Optional[str] = None
        self._deadline = 0.0
        self._monotonic_deadline = 0.0
        self._offset_frames = 0
        self._applied_percent: Optional[int] = None
        self._applied_muted: Optional[bool] = None
        self._message = ""

    def snapshot(self) -> Dict[str, Any]:
        self.expire_if_due()
        with self._lock:
            volume = self._volume
            return {
                "status": self._status, "session_id": volume.session_id if volume else None,
                "revision": volume.revision if volume else 0,
                "applied_revision": volume.applied_revision if volume else None,
                "track_id": self._track_id, "volume_percent": volume.percent if volume else 25,
                "muted": volume.muted if volume else True,
                "applied_volume_percent": self._applied_percent,
                "applied_muted": self._applied_muted,
                "output_keys": [item.key for item in self._outputs],
                "expires_at": self._expires_at, "message": self._message,
                "priority_active": bool(self._bell_starting or any(p.poll() is None for p in self._bell_processes)),
                "emergency_active": self._emergency,
            }

    def restore_stopped_session(self, session_id: str, revision: int, closed_sessions: list) -> None:
        """A restart remembers command authority but never restarts playback."""
        with self._lock:
            self._closed_sessions.update(item for item in closed_sessions if isinstance(item, str))
            if self._volume is None and session_id:
                self._volume = MusicVolumeState(session_id, revision=revision)
                self._closed_sessions.add(session_id)
                self._status, self._message = "stopped", "Playback stopped after controller restart"

    def reset_authority(self) -> None:
        self.stop(message="Controller pairing changed")
        with self._lock:
            self._volume, self._track_id, self._path = None, None, None
            self._outputs, self._expires_at = [], None
            self._closed_sessions = set()
            self._applied_percent, self._applied_muted = None, None
            self._status, self._message = "idle", ""

    def _kill(self, processes: List[Any]) -> None:
        if self._terminate_override:
            self._terminate_override(processes)
            return
        for proc in processes:
            try:
                os.killpg(proc.pid, signal.SIGTERM)
            except (ProcessLookupError, OSError):
                pass
        deadline = self._monotonic() + 0.35
        for proc in processes:
            try:
                proc.wait(timeout=max(0.001, deadline - self._monotonic()))
            except Exception:
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except (ProcessLookupError, OSError):
                    pass
        for proc in processes:
            for stream_name in ("stdin", "stdout"):
                stream = getattr(proc, stream_name, None)
                if stream is not None:
                    try:
                        stream.close()
                    except Exception:
                        pass

    def stop(self, *, status: str = "stopped", message: str = "Music stopped", close_session: bool = True) -> None:
        with self._lock:
            self._stop.set()
            processes, self._processes = self._processes, []
            worker = self._worker
            if self._volume and close_session:
                self._closed_sessions.add(self._volume.session_id)
                self._session_end.set()
            if self._volume:
                self._status, self._message = status, message
        self._kill(processes)
        if worker and worker is not threading.current_thread():
            worker.join(timeout=0.5)
        with self._lock:
            if close_session and self._volume:
                if status == "error":
                    self._applied_percent, self._applied_muted = 0, True
                else:
                    self._set_muted_and_acknowledge()

    def begin_bell(self, *, emergency: bool = False, all_clear: bool = False) -> None:
        with self._lock:
            self._bell_starting += 1
            active = self._status in {"starting", "playing", "paused"}
            status, message = self._status, self._message
            if emergency:
                self._emergency = True
            elif all_clear:
                self._emergency = False
        self.stop(status="interrupted" if active else status,
                  message="Music interrupted by a bell or announcement" if active else message)

    def complete_bell_start(self, processes: List[Any]) -> None:
        with self._lock:
            self._bell_processes.extend(processes)
            self._bell_starting = max(0, self._bell_starting - 1)

    def _check_bell_gate(self):
        self._bell_processes = [p for p in self._bell_processes if p.poll() is None]
        if self._emergency or self._bell_starting or self._bell_processes:
            raise ValueError("Music is unavailable while a bell or emergency is active")

    def play(
        self, *, session_id: str, revision: int, track_id: str, path: Path,
        outputs: List[MusicOutput], volume_percent: int, muted: bool,
        expires_at: str, policy: MusicVolumePolicy, maximum_seconds: int = 1800,
    ) -> None:
        if not outputs or len(outputs) > 64 or len({o.key for o in outputs}) != len(outputs):
            raise ValueError("Select distinct configured music outputs")
        path = Path(path)
        if path.suffix.lower() != ".mp3" or not path.is_file() or path.is_symlink():
            raise ValueError("A verified cached MP3 is required")
        deadline = session_deadline(expires_at, now=self._now(), maximum_seconds=maximum_seconds)
        volume = MusicVolumeState(session_id, policy, volume_percent, muted, revision)
        with self._lock:
            self._check_bell_gate()
            if session_id in self._closed_sessions or (self._volume and session_id == self._volume.session_id):
                raise ValueError("Start music with a new playback session")
        self.stop()
        with self._lock:
            self._check_bell_gate()
            self._volume, self._path, self._outputs = volume, path, list(outputs)
            self._track_id, self._expires_at, self._deadline = track_id, expires_at, deadline
            self._monotonic_deadline = self._monotonic() + max(0.0, deadline - self._now())
            self._offset_frames, self._applied_percent, self._applied_muted = 0, None, None
            self._status, self._message = "starting", "Starting music"
            self._session_end = threading.Event()
            self._start_worker()
            if self._run_thread:
                threading.Thread(target=self._watch_expiration, args=(session_id, self._session_end),
                                 daemon=True, name="pibells-music-expiry").start()

    def _watch_expiration(self, session_id: str, ended: threading.Event) -> None:
        while not ended.wait(0.25):
            with self._lock:
                if not self._volume or self._volume.session_id != session_id or self._status not in {"starting", "playing", "paused"}:
                    return
            self.expire_if_due()

    def expire_if_due(self) -> None:
        with self._lock:
            if not self._volume or self._status not in {"starting", "playing", "paused"} or (self._now() < self._deadline and self._monotonic() < self._monotonic_deadline):
                return
        self.stop(message="Music session time limit reached")
        with self._lock:
            self._set_muted_and_acknowledge()

    def _acknowledge_silent_control(self) -> None:
        """Paused controls configure future PCM; stopped controls confirm silence."""
        if self._volume:
            volume = self._volume
            self._volume = volume.acknowledge(session_id=volume.session_id, revision=volume.revision, gain=volume.desired_gain)
            self._applied_percent = 0 if volume.muted else volume.percent
            self._applied_muted = volume.muted

    def _set_muted_and_acknowledge(self) -> None:
        volume = self._volume
        if volume:
            self._volume = MusicVolumeState(volume.session_id, volume.policy, volume.percent, True, volume.revision)
            self._acknowledge_silent_control()

    def _start_worker(self):
        self._stop = threading.Event()
        stop = self._stop
        if self._run_thread:
            self._worker = threading.Thread(target=self._run, args=(stop,), daemon=True, name="pibells-music")
            self._worker.start()

    def update(self, *, session_id: str, revision: int, volume_percent: int, muted: bool) -> None:
        with self._lock:
            if not self._volume or self._volume.session_id != session_id or session_id in self._closed_sessions:
                raise ValueError("Music session is no longer active")
            if type(revision) is not int or revision <= self._volume.revision:
                raise ValueError("Stale music volume revision")
            self._volume = MusicVolumeState(session_id, self._volume.policy, volume_percent, muted, revision, self._volume.applied_revision, self._volume.applied_gain)
            if self._status == "paused":
                self._acknowledge_silent_control()

    def pause(self, *, session_id: str, revision: int) -> None:
        self._advance(session_id, revision)
        self.stop(status="paused", message="Music paused", close_session=False)
        with self._lock:
            self._acknowledge_silent_control()

    def resume(self, *, session_id: str, revision: int) -> None:
        with self._lock:
            self._check_bell_gate()
            if self._status != "paused" or self._now() >= self._deadline:
                raise ValueError("Paused music is no longer available; choose Play")
            self._advance(session_id, revision)
            self._status, self._message = "starting", "Resuming music"
            self._start_worker()

    def command_stop(self, *, session_id: str, revision: int) -> None:
        with self._lock:
            if self._volume and self._volume.session_id == session_id:
                self._advance(session_id, revision, allow_closed=True)
            else:
                self._volume = MusicVolumeState(session_id, revision=revision)
            self._closed_sessions.add(session_id)
        self.stop()
        with self._lock:
            self._set_muted_and_acknowledge()

    def _advance(self, session_id: str, revision: int, *, allow_closed: bool = False) -> None:
        with self._lock:
            if not self._volume or self._volume.session_id != session_id or (not allow_closed and session_id in self._closed_sessions):
                raise ValueError("Music session is no longer active")
            self._replace_revision(revision)

    def _replace_revision(self, revision: int):
        volume = self._volume
        if type(revision) is not int or revision <= volume.revision:
            raise ValueError("Stale music command revision")
        self._volume = MusicVolumeState(volume.session_id, volume.policy, volume.percent, volume.muted, revision, volume.applied_revision, volume.applied_gain)

    def _spawn(self, args: List[str], stop: threading.Event, *, decoder: bool = False):
        if stop.is_set() or stop is not self._stop:
            raise RuntimeError("Music start was cancelled")
        factory = self._popen if self._popen is not None else subprocess.Popen
        proc = factory(args, stdin=subprocess.DEVNULL if decoder else subprocess.PIPE,
                           stdout=subprocess.PIPE if decoder else subprocess.DEVNULL,
                           stderr=subprocess.DEVNULL, bufsize=0, start_new_session=True)
        with self._lock:
            if stop.is_set() or stop is not self._stop:
                self._kill([proc])
                raise RuntimeError("Music start was cancelled")
            self._processes.append(proc)
        stream = proc.stdout if decoder else proc.stdin
        try:
            os.set_blocking(stream.fileno(), False)
        except (AttributeError, OSError):
            # In-memory injected pipes are used by silent unit tests only.
            if self._popen is None:
                raise RuntimeError("Music pipe could not be made nonblocking")
        return proc

    def _write_buffer(self, sinks: List[Any], data: bytes, stop: threading.Event):
        deadline = self._monotonic() + 0.3
        for proc in sinks:
            view = memoryview(data)
            while view:
                if stop.is_set() or stop is not self._stop:
                    raise RuntimeError("Music playback cancelled")
                if proc.poll() is not None or self._monotonic() >= deadline:
                    raise RuntimeError("Music output did not accept its audio buffer")
                try:
                    count = proc.stdin.write(view)
                except BlockingIOError:
                    count = None
                if count:
                    view = view[count:]
                else:
                    stop.wait(0.005)

    def _run(self, stop: threading.Event) -> None:
        own_processes = []
        try:
            with self._lock:
                path, outputs, offset = self._path, list(self._outputs), self._offset_frames / PCM_RATE
            args = ["ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error", "-re", "-protocol_whitelist", "file,pipe"]
            if offset:
                args += ["-ss", f"{offset:.6f}"]
            args += ["-f", "mp3", "-i", str(path), "-vn", "-f", "s16le", "-acodec", "pcm_s16le", "-ar", str(PCM_RATE), "-ac", "2", "pipe:1"]
            decoder = self._spawn(args, stop, decoder=True)
            own_processes.append(decoder)
            sinks = []
            for output in outputs:
                if output.key == "local":
                    args = ["aplay", "-q", "-t", "raw", "-f", "S16_LE", "-r", str(PCM_RATE), "-c", "2"]
                else:
                    args = ["ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error", "-f", "s16le", "-ar", str(PCM_RATE), "-ac", "2", "-i", "pipe:0", "-f", "mp3", "-codec:a", "libmp3lame", "-b:a", "128k", "-flush_packets", "1", "-muxdelay", "0", "-muxpreload", "0", f"udp://{output.ip}:{output.port}?pkt_size=1200"]
                sink = self._spawn(args, stop)
                sinks.append(sink)
                own_processes.append(sink)
            pending = b""
            while not stop.is_set():
                if self._now() >= self._deadline or self._monotonic() >= self._monotonic_deadline:
                    raise RuntimeError("Music session time limit reached")
                try:
                    chunk = decoder.stdout.read(PCM_CHUNK_BYTES)
                except BlockingIOError:
                    chunk = None
                if chunk is None:
                    if decoder.poll() is not None:
                        raise RuntimeError("Music decoder stopped unexpectedly")
                    stop.wait(0.01)
                    continue
                if not chunk:
                    if pending or decoder.poll() not in (None, 0):
                        raise RuntimeError("Music decoder ended with invalid audio")
                    if decoder.wait(timeout=0.5) != 0:
                        raise RuntimeError("Music decoder failed")
                    for sink in sinks:
                        sink.stdin.close()
                    drain_deadline = self._monotonic() + 1.0
                    for sink in sinks:
                        if sink.wait(timeout=max(0.001, drain_deadline - self._monotonic())) != 0:
                            raise RuntimeError("Music output failed while finishing")
                    with self._lock:
                        if stop is self._stop and self._volume:
                            self._closed_sessions.add(self._volume.session_id)
                            self._session_end.set()
                            self._status, self._message = "stopped", "Track finished"
                            self._set_muted_and_acknowledge()
                    break
                pending += chunk
                complete = len(pending) - len(pending) % PCM_FRAME_BYTES
                if not complete:
                    continue
                pcm, pending = pending[:complete], pending[complete:]
                with self._lock:
                    volume = self._volume
                attenuated = attenuate_pcm(pcm, volume.desired_gain)
                self._write_buffer(sinks, attenuated, stop)
                with self._lock:
                    if stop is self._stop and not stop.is_set():
                        self._offset_frames += len(pcm) // PCM_FRAME_BYTES
                        if self._volume.revision == volume.revision:
                            self._volume = self._volume.acknowledge(session_id=volume.session_id, revision=volume.revision, gain=volume.desired_gain)
                            self._applied_percent, self._applied_muted = 0 if volume.muted else volume.percent, volume.muted
                            self._status, self._message = "playing", ""
        except Exception as exc:
            with self._lock:
                if stop is self._stop and not stop.is_set():
                    self._status, self._message = "error", str(exc)[:240]
                    if self._volume:
                        self._closed_sessions.add(self._volume.session_id)
        finally:
            self._kill(own_processes)
            with self._lock:
                self._processes = [p for p in self._processes if p not in own_processes]
