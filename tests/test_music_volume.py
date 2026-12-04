"""Silent unit tests: pure music volume math/state, with no playback imports."""

from dataclasses import FrozenInstanceError
import unittest

from app.music_volume import MusicVolumePolicy, MusicVolumeState


class MusicVolumePolicyTests(unittest.TestCase):
    def test_gain_is_linear_attenuation_for_every_allowed_percent(self):
        policy = MusicVolumePolicy(default_percent=25, maximum_percent=100)
        gains = [policy.gain(percent) for percent in range(101)]
        self.assertEqual(gains[0], 0.0)
        self.assertEqual(gains[25], 0.25)
        self.assertEqual(gains[50], 0.5)
        self.assertEqual(gains[100], 1.0)
        self.assertEqual(gains, sorted(gains))
        self.assertTrue(all(0.0 <= gain <= 1.0 for gain in gains))

    def test_mute_is_exact_zero_at_every_allowed_percent(self):
        policy = MusicVolumePolicy(maximum_percent=100)
        for percent in range(101):
            self.assertEqual(policy.gain(percent, muted=True), 0.0)

    def test_ceiling_is_enforced_even_while_muted(self):
        policy = MusicVolumePolicy(default_percent=10, maximum_percent=30)
        self.assertEqual(policy.gain(30), 0.3)
        for muted in (False, True):
            with self.assertRaises(ValueError):
                policy.gain(31, muted=muted)

    def test_policy_rejects_invalid_percentages_and_default_above_ceiling(self):
        invalid = (-1, 101, True, False, 25.0, "25", None, float("nan"), float("inf"))
        for value in invalid:
            for field in ("default_percent", "maximum_percent"):
                with self.subTest(value=value, field=field):
                    with self.assertRaises(ValueError):
                        MusicVolumePolicy(**{field: value})
        with self.assertRaises(ValueError):
            MusicVolumePolicy(default_percent=51, maximum_percent=50)

    def test_gain_rejects_noninteger_percentages_and_nonboolean_mute(self):
        policy = MusicVolumePolicy()
        for value in (-1, 101, True, False, 25.0, "25", None, float("nan")):
            with self.subTest(percent=value):
                with self.assertRaises(ValueError):
                    policy.gain(value)
        for value in (0, 1, "false", None):
            with self.subTest(muted=value):
                with self.assertRaises(ValueError):
                    policy.gain(25, muted=value)

    def test_zero_ceiling_is_a_valid_muted_only_policy(self):
        policy = MusicVolumePolicy(default_percent=0, maximum_percent=0)
        self.assertEqual(policy.gain(0), 0.0)
        with self.assertRaises(ValueError):
            policy.gain(1)


class MusicVolumeStateTests(unittest.TestCase):
    def test_new_session_starts_muted_and_unacknowledged(self):
        state = MusicVolumeState("session-a")
        self.assertEqual(state.percent, 25)
        self.assertTrue(state.muted)
        self.assertEqual(state.desired_gain, 0.0)
        self.assertFalse(state.is_applied)
        self.assertIsNone(state.applied_gain)

    def test_requested_change_is_not_reported_as_applied(self):
        initial = MusicVolumeState("session-a")
        confirmed = initial.acknowledge(session_id="session-a", revision=0, gain=0.0)
        requested = confirmed.request(percent=30, muted=False)
        self.assertEqual(requested.revision, 1)
        self.assertEqual(requested.desired_gain, 0.3)
        self.assertFalse(requested.is_applied)
        self.assertEqual(requested.applied_gain, 0.0)
        applied = requested.acknowledge(session_id="session-a", revision=1, gain=0.3)
        self.assertTrue(applied.is_applied)
        self.assertEqual(applied.applied_gain, 0.3)
        self.assertTrue(initial.muted)
        self.assertIsNone(initial.applied_gain)

    def test_mute_retains_selected_level_and_requires_its_own_ack(self):
        playing = MusicVolumeState("session-a").request(percent=40, muted=False)
        playing = playing.acknowledge(session_id="session-a", revision=1, gain=0.4)
        muted = playing.request(muted=True)
        self.assertEqual(muted.percent, 40)
        self.assertEqual(muted.desired_gain, 0.0)
        self.assertEqual(muted.applied_gain, 0.4)
        self.assertFalse(muted.is_applied)
        confirmed = muted.acknowledge(session_id="session-a", revision=2, gain=0.0)
        self.assertTrue(confirmed.is_applied)
        self.assertEqual(confirmed.request(muted=False).desired_gain, 0.4)

    def test_old_or_foreign_ack_cannot_confirm_a_new_request(self):
        current = MusicVolumeState("session-a").request(muted=False).request(percent=20)
        for session_id, revision in (("session-a", 0), ("session-a", 1), ("session-a", 3), ("session-b", 2), ("session-a", True)):
            with self.subTest(session=session_id, revision=revision):
                with self.assertRaises(ValueError):
                    current.acknowledge(session_id=session_id, revision=revision, gain=0.2)
        self.assertFalse(current.is_applied)

    def test_same_gain_after_intervening_change_still_rejects_old_revision(self):
        first = MusicVolumeState("session-a").request(muted=False)
        current = first.request(percent=30).request(percent=25)
        self.assertEqual(first.desired_gain, current.desired_gain)
        with self.assertRaises(ValueError):
            current.acknowledge(session_id="session-a", revision=first.revision, gain=0.25)

    def test_wrong_nonfinite_or_amplifying_gain_never_counts_as_applied(self):
        state = MusicVolumeState("session-a").request(muted=False)
        for gain in (0.0, 0.3, 1.0, 1.1, -0.1, 10**400, float("nan"), float("inf"), True, "0.25"):
            with self.subTest(gain=gain):
                with self.assertRaises(ValueError):
                    state.acknowledge(session_id="session-a", revision=1, gain=gain)
        self.assertFalse(state.is_applied)
        self.assertIsNone(state.applied_gain)

    def test_noop_request_preserves_acknowledgement(self):
        state = MusicVolumeState("session-a")
        state = state.acknowledge(session_id="session-a", revision=0, gain=0.0)
        self.assertIs(state.request(), state)
        self.assertIs(state.request(percent=25, muted=True), state)
        self.assertTrue(state.is_applied)

    def test_invalid_request_preserves_prior_state(self):
        state = MusicVolumeState("session-a")
        for values in ({"percent": 51}, {"percent": True}, {"muted": 1}):
            with self.subTest(values=values):
                with self.assertRaises(ValueError):
                    state.request(**values)
        self.assertEqual(state.revision, 0)
        self.assertEqual(state.desired_gain, 0.0)

    def test_state_and_policy_are_immutable(self):
        state = MusicVolumeState("session-a")
        with self.assertRaises(FrozenInstanceError):
            state.percent = 100
        with self.assertRaises(FrozenInstanceError):
            state.policy.maximum_percent = 100

    def test_invalid_or_inconsistent_state_is_rejected(self):
        for session_id in ("", "   ", None, 123):
            with self.subTest(session_id=session_id):
                with self.assertRaises(ValueError):
                    MusicVolumeState(session_id)
        invalid = (
            {"revision": True},
            {"revision": -1},
            {"applied_revision": 0},
            {"applied_gain": 0.0},
            {"applied_revision": 1, "applied_gain": 0.0},
            {"applied_revision": 0, "applied_gain": 0.25},
            {"policy": None},
        )
        for values in invalid:
            with self.subTest(values=values):
                with self.assertRaises(ValueError):
                    MusicVolumeState("session-a", **values)


if __name__ == "__main__":
    unittest.main()
