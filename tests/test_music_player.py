"""Silent in-memory PCM/process tests; no codecs, devices, or network are used."""

from array import array
from datetime import datetime, timezone
from pathlib import Path
import tempfile
import unittest

from app.music_player import MusicOutput, MusicPlayer, attenuate_pcm
from app.music_volume import MusicVolumePolicy


class MemoryInput:
    def __init__(self, chunks):
        self.chunks = list(chunks)
        self.before_read = None

    def read(self, size):
        if self.before_read:
            self.before_read()
        return self.chunks.pop(0) if self.chunks else b""

    def close(self):
        pass


class MemoryOutput:
    def __init__(self, *, blocked=False):
        self.data = bytearray()
        self.blocked = blocked

    def write(self, data):
        if self.blocked:
            return None
        self.data.extend(data)
        return len(data)

    def close(self):
        pass


class FakeProcess:
    def __init__(self, *, stdout=None, stdin=None):
        self.stdout, self.stdin = stdout, stdin
        self.code = None
        self.killed = False

    def poll(self):
        return self.code

    def wait(self, timeout=None):
        self.code = 0
        return 0


class MusicPlayerTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / "verified.mp3"
        self.path.write_bytes(b"ID3test-data-not-audio")
        self.now = 2000000000.0
        self.calls, self.processes = [], []
        self.pcm = array("h", [16000, -16000, 32767, -32768]).tobytes()
        self.input = MemoryInput([self.pcm, b""])

        def fake_popen(args, **kwargs):
            self.calls.append((args, kwargs))
            proc = FakeProcess(stdout=self.input) if kwargs["stdout"] == -1 else FakeProcess(stdin=MemoryOutput())
            self.processes.append(proc)
            return proc

        def fake_terminate(processes):
            for proc in processes:
                proc.killed = True
                proc.code = -15

        self.player = MusicPlayer(popen=fake_popen, now=lambda: self.now,
                                  terminate=fake_terminate, run_thread=False)

    def play(self, *, session_id="session-a", revision=1, outputs=None, percent=25, muted=False):
        self.player.play(session_id=session_id, revision=revision, track_id="track-a", path=self.path,
                         outputs=outputs or [MusicOutput("10.0.0.5:3030", "10.0.0.5", 3030), MusicOutput("local")],
                         volume_percent=percent, muted=muted,
                         expires_at=datetime.fromtimestamp(self.now + 600, timezone.utc).isoformat(),
                         policy=MusicVolumePolicy())

    def test_constructor_and_play_state_do_not_spawn_without_worker(self):
        self.assertEqual(self.calls, [])
        self.play()
        self.assertEqual(self.calls, [])
        self.assertEqual(self.player.snapshot()["status"], "starting")
        self.assertIsNone(self.player.snapshot()["applied_revision"])

    def test_one_gain_stage_feeds_identical_attenuated_data_to_barix_and_local(self):
        self.play()
        self.player._run(self.player._stop)
        expected = array("h", [4000, -4000, 8191, -8192]).tobytes()
        self.assertEqual(bytes(self.processes[1].stdin.data), expected)
        self.assertEqual(bytes(self.processes[2].stdin.data), expected)
        actual = self.player.snapshot()
        self.assertEqual(actual["applied_revision"], 1)
        self.assertEqual(actual["applied_volume_percent"], 0)
        self.assertEqual(actual["status"], "stopped")
        self.assertTrue(all(p.killed for p in self.processes))
        decoder = self.calls[0][0]
        self.assertEqual(decoder[decoder.index("-protocol_whitelist") + 1], "file,pipe")
        self.assertEqual(decoder[decoder.index("-f") + 1], "mp3")
        self.assertTrue(all(options["start_new_session"] for _, options in self.calls))
        self.assertTrue(all(isinstance(args, list) and "shell" not in options for args, options in self.calls))

    def test_dynamic_mute_changes_next_buffer_without_restarting_processes(self):
        self.input.chunks = [self.pcm, self.pcm, b""]
        self.play()
        count = [0]

        def before_read():
            count[0] += 1
            if count[0] == 2:
                self.player.update(session_id="session-a", revision=2, volume_percent=40, muted=True)

        self.input.before_read = before_read
        self.player._run(self.player._stop)
        expected = attenuate_pcm(self.pcm, 0.25) + bytes(len(self.pcm))
        self.assertEqual(bytes(self.processes[1].stdin.data), expected)
        self.assertEqual(bytes(self.processes[2].stdin.data), expected)
        self.assertEqual(len(self.calls), 3)
        self.assertEqual(self.player.snapshot()["applied_revision"], 2)
        self.assertTrue(self.player.snapshot()["applied_muted"])

    def test_output_failure_does_not_acknowledge_volume(self):
        self.play()
        base_factory = self.player._popen

        def factory(args, **kwargs):
            proc = base_factory(args, **kwargs)
            if len(self.calls) == 3:
                proc.stdin.blocked = True
            return proc

        ticks = [0.0]

        def clock():
            ticks[0] += 0.1
            return ticks[0]

        self.player._popen, self.player._monotonic = factory, clock
        self.player._run(self.player._stop)
        self.assertEqual(self.player.snapshot()["status"], "error")
        self.assertIsNone(self.player.snapshot()["applied_revision"])
        self.assertTrue(all(p.killed for p in self.processes))

    def test_partial_pcm_stereo_frames_are_buffered_before_gain(self):
        self.input.chunks = [self.pcm[:3], self.pcm[3:7], self.pcm[7:], b""]
        self.play()
        self.player._run(self.player._stop)
        self.assertEqual(bytes(self.processes[1].stdin.data), attenuate_pcm(self.pcm, 0.25))

    def test_truncated_pcm_is_an_error_and_not_a_tone_fallback(self):
        self.input.chunks = [b"abc", b""]
        self.play()
        self.player._run(self.player._stop)
        self.assertEqual(self.player.snapshot()["status"], "error")
        self.assertEqual(bytes(self.processes[1].stdin.data), b"")

    def test_music_expiration_stops_without_extending_session(self):
        self.play()
        self.now += 601
        self.player._run(self.player._stop)
        self.assertEqual(self.player.snapshot()["status"], "error")
        self.assertIsNone(self.player.snapshot()["applied_revision"])
        self.assertEqual(bytes(self.processes[1].stdin.data), b"")

    def test_bell_preempts_and_requires_new_manual_session_after_completion(self):
        self.play()
        bell = FakeProcess()
        self.player.begin_bell()
        self.player.complete_bell_start([bell])
        self.assertEqual(self.player.snapshot()["status"], "interrupted")
        self.assertTrue(self.player.snapshot()["priority_active"])
        with self.assertRaises(ValueError):
            self.play(session_id="session-b", revision=2)
        bell.code = 0
        with self.assertRaises(ValueError):
            self.player.resume(session_id="session-a", revision=2)
        self.play(session_id="session-b", revision=3)
        self.assertEqual(self.player.snapshot()["session_id"], "session-b")

    def test_emergency_latches_until_all_clear_finishes(self):
        self.play()
        self.player.begin_bell(emergency=True)
        self.player.complete_bell_start([])
        self.assertTrue(self.player.snapshot()["emergency_active"])
        with self.assertRaises(ValueError):
            self.play(session_id="session-b", revision=2)
        clear = FakeProcess()
        self.player.begin_bell(all_clear=True)
        self.player.complete_bell_start([clear])
        with self.assertRaises(ValueError):
            self.play(session_id="session-b", revision=2)
        clear.code = 0
        self.play(session_id="session-b", revision=2)

    def test_stop_tombstone_retains_session_and_rejects_its_restart(self):
        self.player.command_stop(session_id="session-a", revision=5)
        self.assertEqual(self.player.snapshot()["session_id"], "session-a")
        self.assertEqual(self.player.snapshot()["revision"], 5)
        self.assertEqual(self.player.snapshot()["applied_revision"], 5)
        self.assertEqual(self.player.snapshot()["applied_volume_percent"], 0)
        self.assertTrue(self.player.snapshot()["muted"])
        with self.assertRaises(ValueError):
            self.play(session_id="session-a", revision=6)

    def test_restart_recovery_never_resumes_an_old_session(self):
        self.player.restore_stopped_session("session-a", 7, [])
        self.assertEqual(self.player.snapshot()["status"], "stopped")
        self.assertEqual(self.calls, [])
        with self.assertRaises(ValueError):
            self.player.resume(session_id="session-a", revision=8)

    def test_pause_and_resume_keep_expiration_and_position(self):
        self.play()
        self.player._offset_frames = 44100 * 9
        original_expiry = self.player.snapshot()["expires_at"]
        self.player.pause(session_id="session-a", revision=2)
        self.assertEqual(self.player.snapshot()["applied_revision"], 2)
        self.player.update(session_id="session-a", revision=3, volume_percent=35, muted=True)
        self.assertEqual(self.player.snapshot()["applied_revision"], 3)
        self.assertEqual(self.player.snapshot()["applied_volume_percent"], 0)
        self.player.resume(session_id="session-a", revision=4)
        self.assertEqual(self.player.snapshot()["expires_at"], original_expiry)
        self.player._run(self.player._stop)
        decoder = self.calls[0][0]
        self.assertEqual(decoder[decoder.index("-ss") + 1], "9.000000")

    def test_paused_session_expires_without_a_playback_worker(self):
        self.play()
        self.player.pause(session_id="session-a", revision=2)
        self.now += 601
        self.player.expire_if_due()
        actual = self.player.snapshot()
        self.assertEqual(actual["status"], "stopped")
        self.assertEqual(actual["applied_revision"], actual["revision"])
        self.assertEqual(actual["applied_volume_percent"], 0)
        self.assertEqual(self.calls, [])
        with self.assertRaises(ValueError):
            self.player.resume(session_id="session-a", revision=3)

    def test_ceiling_invalid_targets_and_invalid_gain_fail_before_output(self):
        with self.assertRaises(ValueError):
            self.play(percent=51)
        for target in [("10.0.0.5:3030", "evil.invalid", 3030), ("10.0.0.5:3030", "10.0.0.5", 3031), ("local", "10.0.0.5", 3030)]:
            with self.assertRaises(ValueError):
                MusicOutput(*target)
        for gain in (-1, 1.1, True, float("nan"), float("inf")):
            with self.assertRaises(ValueError):
                attenuate_pcm(self.pcm, gain)
        self.assertEqual(self.calls, [])


if __name__ == "__main__":
    unittest.main()
