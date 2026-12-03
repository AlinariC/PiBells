import ssl
import subprocess
import threading
import urllib.error
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from app.threadhall_tls import SyncTlsHistory, TlsObservation, sync_opener


@pytest.fixture()
def tls_identity(tmp_path):
    cert, key = tmp_path / "cert.pem", tmp_path / "key.pem"
    subprocess.run([
        "openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
        "-subj", "/CN=localhost", "-addext", "subjectAltName=DNS:localhost",
        "-keyout", str(key), "-out", str(cert),
    ], check=True, capture_output=True)
    return cert, key


@contextmanager
def https_fixture(identity, group=None):
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            requests.append(self.path)
            if self.path == "/redirect":
                self.send_response(307)
                self.send_header("Location", "/elsewhere")
                self.end_headers()
                return
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b'{"ok":true}')

        def log_message(self, *args):
            pass

    requests = []
    server_context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    server_context.load_cert_chain(*identity)
    server_context.minimum_version = ssl.TLSVersion.TLSv1_3
    if group is not None:
        server_context.set_groups(group)
    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        server.socket = server_context.wrap_socket(server.socket, server_side=True)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield f"https://localhost:{server.server_port}", requests
        finally:
            server.shutdown()
            thread.join()


@pytest.mark.skipif(
    not hasattr(ssl.SSLSocket, "group") or ssl.OPENSSL_VERSION_INFO < (3, 5),
    reason="requires the negotiated-group API and OpenSSL 3.5",
)
@pytest.mark.parametrize("group", ["X25519MLKEM768", "X25519"])
def test_reports_the_negotiated_group_on_the_verified_socket(tls_identity, group):
    observations = []
    with https_fixture(tls_identity, group) as (origin, requests):
        context = ssl.create_default_context(cafile=tls_identity[0])
        opener = sync_opener(observations.append, context)
        with opener.open(origin + "/sync", timeout=3) as response:
            assert response.read() == b'{"ok":true}'
        assert requests == ["/sync"]
    assert len(observations) == 1
    assert observations[0].protocol == "TLSv1.3"
    assert observations[0].group == group


def test_rejects_untrusted_certificates_wrong_hosts_and_redirects(tls_identity):
    observations = []
    with https_fixture(tls_identity) as (origin, requests):
        with pytest.raises(urllib.error.URLError, match="CERTIFICATE_VERIFY_FAILED"):
            sync_opener(observations.append).open(origin + "/sync", timeout=3)
        context = ssl.create_default_context(cafile=tls_identity[0])
        opener = sync_opener(observations.append, context)
        with pytest.raises(urllib.error.URLError, match="CERTIFICATE_VERIFY_FAILED"):
            opener.open(origin.replace("localhost", "127.0.0.1") + "/sync", timeout=3)
        assert observations == []
        with pytest.raises(urllib.error.HTTPError) as redirect:
            opener.open(origin + "/redirect", timeout=3)
        assert redirect.value.code == 307
        redirect.value.close()
        assert requests == ["/redirect"]


def test_missing_group_accessor_keeps_verified_sync_available(tls_identity, monkeypatch):
    monkeypatch.delattr(ssl.SSLSocket, "group", raising=False)
    observations = []
    with https_fixture(tls_identity) as (origin, _requests):
        context = ssl.create_default_context(cafile=tls_identity[0])
        with sync_opener(observations.append, context).open(origin + "/sync", timeout=3) as response:
            assert response.read() == b'{"ok":true}'
    assert observations == [None]


def test_only_the_current_pairing_and_latest_attempt_can_report(monkeypatch):
    now = 123.0
    monkeypatch.setattr("app.threadhall_tls.time.monotonic", lambda: now)
    history = SyncTlsHistory()
    sample = TlsObservation("TLSv1.3", "X25519MLKEM768", now)
    pairing = ("https://district.test", "fictional-device", b"fictional-fingerprint")
    first, report = history.start(pairing)
    assert report is None
    history.finish(first, pairing, sample)
    now += 10
    current, report = history.start(pairing)
    assert report == {"protocol": "TLSv1.3", "group": "X25519MLKEM768", "age_seconds": 10}
    following, report = history.start(pairing)
    assert report is None
    history.finish(current, pairing, sample)
    assert history.start(pairing)[1] is None
    history.finish(following, pairing, sample)
    assert history.start(pairing)[1] is None

    attempt, _ = history.start(pairing)
    history.finish(attempt, pairing, sample)
    assert history.start(("https://other.test", *pairing[1:]))[1] is None
    attempt, _ = history.start(pairing)
    history.finish(attempt, pairing, sample)
    now += 181
    assert history.start(pairing)[1] is None
    attempt, _ = history.start(pairing)
    history.finish(attempt, pairing, TlsObservation("TLSv1.3", "X25519", now))
    history.clear()
    assert history.start(pairing)[1] is None
