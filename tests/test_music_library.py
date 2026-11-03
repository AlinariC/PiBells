"""Silent private-cache tests with a fake authenticated-origin response."""

import hashlib
import io
from pathlib import Path
import tempfile
import unittest

from app.music_library import MusicLibrary, _NoRedirect, download_url, pairing_identity


class FakeResponse(io.BytesIO):
    def __init__(self, data, url):
        super().__init__(data)
        self.url = url

    def geturl(self):
        return self.url


class MusicLibraryTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name) / "music"
        self.config = {"enabled": True, "base_url": "https://district.example.test", "token": "fake-only-token", "device_uuid": "controller-a"}
        self.data = b"ID3only-test-bytes-no-real-music"
        self.meta = {"id": "track-a", "filename": "track-a.mp3", "sha256": hashlib.sha256(self.data).hexdigest(), "bytes": len(self.data), "download_path": "/api/pibells/v1/music/tracks/track-a"}
        self.requests = []

        def fetch(url, headers):
            self.requests.append((url, headers))
            return FakeResponse(self.data, url)

        self.library = MusicLibrary(self.root, fetch=fetch)

    def test_download_is_authenticated_verified_and_kept_outside_bell_audio(self):
        self.assertFalse(self.root.exists())
        ready = self.library.sync(self.config, [self.meta])
        self.assertEqual(ready, [{"id": "track-a", "sha256": self.meta["sha256"], "ready": True}])
        path = self.library.path_for("track-a")
        self.assertEqual(path.read_bytes(), self.data)
        self.assertTrue(path.is_relative_to(self.root))
        self.assertEqual(self.requests[0][1]["Authorization"], "Bearer fake-only-token")
        self.assertEqual(list(self.root.rglob("*.part")), [])

    def test_matching_cached_track_is_not_downloaded_again(self):
        self.library.sync(self.config, [self.meta])
        self.library.sync(self.config, [self.meta])
        self.assertEqual(len(self.requests), 1)

    def test_size_hash_and_mp3_header_fail_without_publishing_ready_file(self):
        for data in (self.data + b"extra", self.data[:-1], b"WRONG" + self.data[5:]):
            with self.subTest(data=data):
                library = MusicLibrary(self.root, fetch=lambda url, headers: FakeResponse(data, url))
                ready = library.sync(self.config, [self.meta])
                self.assertFalse(ready[0]["ready"])
                with self.assertRaises(ValueError):
                    library.path_for("track-a")
                self.assertEqual(list(self.root.rglob("*.part")), [])
        non_mp3 = b"not-mp3-at-all"
        meta = {**self.meta, "bytes": len(non_mp3), "sha256": hashlib.sha256(non_mp3).hexdigest()}
        library = MusicLibrary(self.root, fetch=lambda url, headers: FakeResponse(non_mp3, url))
        self.assertFalse(library.sync(self.config, [meta])[0]["ready"])

    def test_external_or_traversing_download_paths_are_rejected_before_fetch(self):
        paths = ["https://evil.invalid/api/pibells/v1/music/tracks/a", "//evil.invalid/api/pibells/v1/music/tracks/a", "/api/pibells/v1/music/../secret", "/api/pibells/v1/music/%2e%2e/secret", "/api/pibells/v1/music/\\evil", "/private/file.mp3", "/api/pibells/v1/music/a\n"]
        for path in paths:
            with self.subTest(path=path):
                with self.assertRaises(ValueError):
                    download_url(self.config, path)
        self.assertEqual(self.requests, [])

    def test_redirects_are_rejected_and_never_receive_a_followup_request(self):
        with self.assertRaises(ValueError):
            _NoRedirect().redirect_request(None, None, 302, "Found", {}, "https://evil.invalid")
        library = MusicLibrary(self.root, fetch=lambda url, headers: FakeResponse(self.data, "https://evil.invalid/file.mp3"))
        self.assertFalse(library.sync(self.config, [self.meta])[0]["ready"])

    def test_invalid_pairing_cannot_download(self):
        for config in ({**self.config, "enabled": False}, {**self.config, "token": ""}, {**self.config, "device_uuid": ""}, {**self.config, "base_url": "https://name:password@district.example.test"}):
            with self.subTest(config=config):
                with self.assertRaises(ValueError):
                    self.library.sync(config, [self.meta])
        self.assertEqual(self.requests, [])

    def test_mp3_extension_and_metadata_types_are_enforced(self):
        for change in ({"filename": "track.wav"}, {"filename": "../track.mp3"}, {"bytes": True}, {"bytes": -1}, {"id": "../escape"}, {"sha256": "bad"}):
            with self.subTest(change=change):
                self.assertFalse(self.library.sync(self.config, [{**self.meta, **change}])[0]["ready"])
        self.assertEqual(self.requests, [])

    def test_pairing_change_uses_a_separate_cache_and_reset_forgets_readiness(self):
        self.library.sync(self.config, [self.meta])
        first = self.library.path_for("track-a")
        config = {**self.config, "token": "rotated-fake-token"}
        self.assertNotEqual(pairing_identity(self.config), pairing_identity(config))
        self.library.sync(config, [self.meta])
        self.assertNotEqual(first, self.library.path_for("track-a"))
        self.library.reset()
        self.assertEqual(self.library.readiness(), [])
        with self.assertRaises(ValueError):
            self.library.path_for("track-a")

    def test_cached_tampering_is_detected_before_playback(self):
        self.library.sync(self.config, [self.meta])
        path = self.library.path_for("track-a")
        path.write_bytes(b"X" * len(self.data))
        with self.assertRaises(ValueError):
            self.library.path_for("track-a")
        self.assertFalse(self.library.readiness()[0]["ready"])

    def test_cache_cleanup_only_removes_owned_obsolete_music_files(self):
        self.library.sync(self.config, [self.meta])
        music_path = self.library.path_for("track-a")
        unrelated = music_path.parent / "operator-notes.txt"
        unrelated.write_text("keep")
        bell_dir = Path(self.temp.name) / "audio"
        bell_dir.mkdir()
        bell = bell_dir / "bell.mp3"
        bell.write_bytes(b"leave-bell-alone")
        self.library.sync(self.config, [])
        self.assertFalse(music_path.exists())
        self.assertEqual(unrelated.read_text(), "keep")
        self.assertEqual(bell.read_bytes(), b"leave-bell-alone")

    def test_symlink_cache_cannot_redirect_writes_into_bell_audio(self):
        bell_dir = Path(self.temp.name) / "audio"
        bell_dir.mkdir()
        self.root.symlink_to(bell_dir, target_is_directory=True)
        with self.assertRaises(ValueError):
            self.library.sync(self.config, [self.meta])
        self.assertEqual(self.requests, [])
        self.assertEqual(list(bell_dir.iterdir()), [])


if __name__ == "__main__":
    unittest.main()
