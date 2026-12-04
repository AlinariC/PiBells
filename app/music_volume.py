"""Provider-independent software volume state for music only.

An eventual playback adapter must apply ``desired_gain`` to decoded music before
every local/Barix output, and acknowledge it only after successful application.
This module does not control audio, hardware mixers, bells, or emergencies.
The session owner must serialize updates and use a new session ID for each
playback session so old acknowledgements cannot confirm a new session's gain.
"""

from dataclasses import dataclass, replace
import math
from typing import Optional


def _percent(value: int, name: str) -> int:
    if type(value) is not int or not 0 <= value <= 100:
        raise ValueError(f"{name} must be an integer from 0 to 100")
    return value


@dataclass(frozen=True)
class MusicVolumePolicy:
    """Digital amplitude limits; these do not certify acoustic loudness."""

    default_percent: int = 25
    maximum_percent: int = 50

    def __post_init__(self) -> None:
        _percent(self.default_percent, "default_percent")
        _percent(self.maximum_percent, "maximum_percent")
        if self.default_percent > self.maximum_percent:
            raise ValueError("default_percent cannot exceed maximum_percent")

    def gain(self, percent: int, *, muted: bool = False) -> float:
        """Return linear amplitude gain with no boost above source amplitude."""
        _percent(percent, "percent")
        if percent > self.maximum_percent:
            raise ValueError("percent exceeds the music volume maximum")
        if type(muted) is not bool:
            raise ValueError("muted must be a boolean")
        return 0.0 if muted else percent / 100.0


@dataclass(frozen=True)
class MusicVolumeState:
    """Immutable desired/applied music gain for one serialized session owner.

    New sessions start muted and unacknowledged. A desired gain is never evidence
    that an output applied it; inspect ``is_applied`` and ``applied_gain``.
    """

    session_id: str
    policy: MusicVolumePolicy = MusicVolumePolicy()
    percent: Optional[int] = None
    muted: bool = True
    revision: int = 0
    applied_revision: Optional[int] = None
    applied_gain: Optional[float] = None

    def __post_init__(self) -> None:
        if not isinstance(self.session_id, str) or not self.session_id.strip():
            raise ValueError("session_id must be a nonempty string")
        if not isinstance(self.policy, MusicVolumePolicy):
            raise ValueError("policy must be a MusicVolumePolicy")
        if self.percent is None:
            object.__setattr__(self, "percent", self.policy.default_percent)
        self.policy.gain(self.percent, muted=self.muted)
        if type(self.revision) is not int or self.revision < 0:
            raise ValueError("revision must be a nonnegative integer")
        if (self.applied_revision is None) != (self.applied_gain is None):
            raise ValueError("applied revision and gain must be recorded together")
        if self.applied_revision is not None:
            if (
                type(self.applied_revision) is not int
                or not 0 <= self.applied_revision <= self.revision
            ):
                raise ValueError("applied_revision must be a prior or current revision")
            self._validate_applied_gain(self.applied_gain)
            if self.is_applied and self.applied_gain != self.desired_gain:
                raise ValueError("applied gain does not match the current revision")

    def _validate_applied_gain(self, gain: float) -> None:
        if (
            type(gain) not in (int, float)
            or not 0 <= gain <= self.policy.maximum_percent / 100.0
            or not math.isfinite(gain)
        ):
            raise ValueError("applied gain must be finite and within the music limit")

    @property
    def desired_gain(self) -> float:
        return self.policy.gain(self.percent, muted=self.muted)

    @property
    def is_applied(self) -> bool:
        return self.applied_revision == self.revision

    def request(
        self, *, percent: Optional[int] = None, muted: Optional[bool] = None
    ) -> "MusicVolumeState":
        """Validate a new desired value without claiming it was applied."""
        next_percent = self.percent if percent is None else percent
        next_muted = self.muted if muted is None else muted
        self.policy.gain(next_percent, muted=next_muted)
        if (next_percent, next_muted) == (self.percent, self.muted):
            return self
        return replace(
            self, percent=next_percent, muted=next_muted, revision=self.revision + 1
        )

    def acknowledge(
        self, *, session_id: str, revision: int, gain: float
    ) -> "MusicVolumeState":
        """Accept only the exact current session, revision, and numeric gain.

        A caller must stop/fail closed if its playback adapter cannot apply the
        requested gain. Failed acknowledgements leave this immutable state alone.
        """
        if session_id != self.session_id:
            raise ValueError("volume acknowledgement belongs to another session")
        if type(revision) is not int or revision != self.revision:
            raise ValueError("volume acknowledgement has a stale or unknown revision")
        self._validate_applied_gain(gain)
        if gain != self.desired_gain:
            raise ValueError("applied gain does not match the requested gain")
        return replace(self, applied_revision=revision, applied_gain=float(gain))
