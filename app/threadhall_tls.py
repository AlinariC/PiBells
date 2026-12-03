"""Read TLS metadata from the existing Threadhall sync connection."""

import ssl
import threading
import time
import urllib.request
from dataclasses import dataclass
from typing import Callable, Optional


MAX_SAMPLE_AGE_SECONDS = 180
GROUPS = {
    "x25519mlkem768": "X25519MLKEM768",
    "secp256r1mlkem768": "SecP256r1MLKEM768",
    "secp384r1mlkem1024": "SecP384r1MLKEM1024",
    "x25519": "X25519",
    "x448": "X448",
    "p-256": "secp256r1",
    "prime256v1": "secp256r1",
    "secp256r1": "secp256r1",
    "p-384": "secp384r1",
    "secp384r1": "secp384r1",
    "p-521": "secp521r1",
    "secp521r1": "secp521r1",
}


@dataclass(frozen=True)
class TlsObservation:
    protocol: str
    group: str
    observed_at: float


def observe_socket(sock: ssl.SSLSocket) -> Optional[TlsObservation]:
    group_reader = getattr(sock, "group", None)
    if group_reader is None:
        return None
    try:
        protocol = sock.version()
        group = GROUPS.get((group_reader() or "").lower())
    except (OSError, ValueError, NotImplementedError):
        return None
    if protocol not in {"TLSv1.2", "TLSv1.3"} or group is None:
        return None
    if "MLKEM" in group and protocol != "TLSv1.3":
        return None
    return TlsObservation(protocol, group, time.monotonic())


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def sync_opener(
    record: Callable[[Optional[TlsObservation]], None],
    context: Optional[ssl.SSLContext] = None,
) -> urllib.request.OpenerDirector:
    context = context if context is not None else ssl.create_default_context()

    class ObservedSocket(ssl.SSLSocket):
        def do_handshake(self, block=False):
            super().do_handshake(block)
            record(observe_socket(self))

    context.sslsocket_class = ObservedSocket
    return urllib.request.build_opener(
        urllib.request.HTTPSHandler(context=context), _NoRedirect()
    )


class SyncTlsHistory:
    """Hold one sample in memory, bound to the current pairing and attempt."""

    def __init__(self):
        self._lock = threading.Lock()
        self._generation = 0
        self._last = None

    def start(self, pairing):
        with self._lock:
            self._generation += 1
            previous, self._last = self._last, None
            if pairing is None or previous is None or previous[0] != pairing:
                return self._generation, None
            observation = previous[1]
            age = time.monotonic() - observation.observed_at
            if not 0 <= age <= MAX_SAMPLE_AGE_SECONDS:
                return self._generation, None
            return self._generation, {
                "protocol": observation.protocol,
                "group": observation.group,
                "age_seconds": int(age),
            }

    def finish(self, attempt, pairing, observation):
        with self._lock:
            if attempt == self._generation and pairing is not None and observation is not None:
                self._last = (pairing, observation)

    def clear(self):
        self.start(None)
