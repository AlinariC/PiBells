"""Private music cache, populated only from the authenticated paired origin."""

import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import tempfile
from typing import Any, Callable, Dict, Iterable, Optional
import urllib.parse
import urllib.request


MAX_TRACK_BYTES = 25 * 1024 * 1024
MAX_TRACKS = 200
MAX_LIBRARY_BYTES = 512 * 1024 * 1024


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise ValueError("Music downloads must not redirect")


def pairing_identity(config: Dict[str, Any]) -> str:
    token, device_uuid = config.get("token"), config.get("device_uuid")
    if (not config.get("enabled") or not isinstance(token, str) or not token.strip()
            or not isinstance(device_uuid, str) or not device_uuid.strip()):
        raise ValueError("Complete Threadhall pairing is required for music")
    base = urllib.parse.urlsplit(str(config.get("base_url") or ""))
    if base.scheme not in {"http", "https"} or not base.hostname or base.username or base.password:
        raise ValueError("Invalid paired Threadhall origin")
    if base.query or base.fragment:
        raise ValueError("Invalid paired Threadhall origin")
    identity = [base.scheme, base.hostname.lower(), base.port or (443 if base.scheme == "https" else 80), base.path.rstrip("/"), device_uuid, hashlib.sha256(token.encode()).hexdigest()]
    return hashlib.sha256(json.dumps(identity, separators=(",", ":")).encode()).hexdigest()


def download_url(config: Dict[str, Any], path: str) -> str:
    pairing_identity(config)
    if not isinstance(path, str) or not path or any(ord(c) < 32 for c in path):
        raise ValueError("Invalid music download path")
    parsed = urllib.parse.urlsplit(path)
    decoded = urllib.parse.unquote(parsed.path)
    if parsed.scheme or parsed.netloc or parsed.fragment or "\\" in decoded or ".." in decoded.split("/"):
        raise ValueError("Music downloads must use a relative paired-origin path")
    if not decoded.lstrip("/").startswith("api/pibells/v1/music/"):
        raise ValueError("Music download path is outside the device music API")
    base = str(config["base_url"]).rstrip("/") + "/"
    url = urllib.parse.urljoin(base, path)
    left, right = urllib.parse.urlsplit(base), urllib.parse.urlsplit(url)
    if (left.scheme, left.hostname, left.port) != (right.scheme, right.hostname, right.port):
        raise ValueError("Music download origin changed")
    return url


def _open_download(url: str, headers: Dict[str, str]):
    opener = urllib.request.build_opener(_NoRedirect())
    request = urllib.request.Request(url, headers=headers, method="GET")
    return opener.open(request, timeout=12)


def paired_music_request(config: Dict[str, Any], payload: Dict[str, Any],
                         path: str = "api/pibells/v1/music/sync") -> Dict[str, Any]:
    url = download_url(config, path)
    request = urllib.request.Request(
        url, data=json.dumps(payload, separators=(",", ":")).encode(), method="POST",
        headers={"Authorization": f"Bearer {config['token']}", "Accept": "application/json", "Content-Type": "application/json"},
    )
    with urllib.request.build_opener(_NoRedirect()).open(request, timeout=4) as response:
        if response.geturl() != url:
            raise ValueError("Music synchronization origin changed")
        body = response.read(2 * 1024 * 1024 + 1)
    if len(body) > 2 * 1024 * 1024:
        raise ValueError("Music synchronization response was too large")
    parsed = json.loads(body)
    if not isinstance(parsed, dict):
        raise ValueError("Invalid music synchronization response")
    return parsed


def _atomic_json(path: Path, payload: Dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(prefix=".manifest-", dir=path.parent)
    try:
        with os.fdopen(fd, "w") as handle:
            json.dump(payload, handle, separators=(",", ":"))
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(name, path)
    finally:
        if os.path.exists(name):
            os.unlink(name)


class MusicLibrary:
    def __init__(self, root: Path, *, fetch: Callable = _open_download):
        self.root = Path(root)
        self.fetch = fetch
        self.owner: Optional[str] = None
        self.tracks: Dict[str, Dict[str, Any]] = {}

    def reset(self) -> None:
        """Forget authority without touching bell audio or starting playback."""
        self.owner = None
        self.tracks = {}

    def _validate_track(self, raw: Dict[str, Any], config: Dict[str, Any]) -> Dict[str, Any]:
        if not isinstance(raw, dict):
            raise ValueError("Invalid music track metadata")
        track_id = str(raw.get("id") or "")
        digest = str(raw.get("sha256") or "").lower()
        size = raw.get("bytes")
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,100}", track_id):
            raise ValueError("Invalid music track ID")
        if not re.fullmatch(r"[a-f0-9]{64}", digest):
            raise ValueError("Invalid music track checksum")
        if type(size) is not int or not 1 <= size <= MAX_TRACK_BYTES:
            raise ValueError("Invalid music track size")
        url = download_url(config, raw.get("download_path"))
        filename = raw.get("filename") or urllib.parse.urlsplit(url).path.rsplit("/", 1)[-1]
        if not isinstance(filename, str) or Path(filename).suffix.lower() != ".mp3" or "/" in filename or "\\" in filename:
            raise ValueError("Music library accepts MP3 files only")
        return {"id": track_id, "sha256": digest, "bytes": size, "url": url, "filename": filename}

    def _cache_path(self, digest: str) -> Path:
        if not self.owner:
            raise ValueError("Music library is not associated with a paired controller")
        parent = self.root / self.owner
        if self.root.is_symlink() or parent.is_symlink():
            raise ValueError("Music cache directories must not be symbolic links")
        return parent / f"{digest}.mp3"

    @staticmethod
    def _matches(path: Path, track: Dict[str, Any]) -> bool:
        if path.is_symlink() or not path.is_file() or path.stat().st_size != track["bytes"]:
            return False
        digest = hashlib.sha256()
        with path.open("rb") as handle:
            for chunk in iter(lambda: handle.read(65536), b""):
                digest.update(chunk)
        return digest.hexdigest() == track["sha256"]

    def _download(self, track: Dict[str, Any], config: Dict[str, Any]) -> Path:
        target = self._cache_path(track["sha256"])
        if self._matches(target, track):
            return target
        target.parent.mkdir(parents=True, exist_ok=True)
        fd, name = tempfile.mkstemp(prefix=".download-", suffix=".part", dir=target.parent)
        digest = hashlib.sha256()
        count = 0
        prefix = b""
        try:
            headers = {"Authorization": f"Bearer {config['token']}", "Accept": "audio/mpeg"}
            with os.fdopen(fd, "wb") as output, self.fetch(track["url"], headers) as response:
                if response.geturl() != track["url"]:
                    raise ValueError("Music download origin or path changed")
                while True:
                    chunk = response.read(65536)
                    if not chunk:
                        break
                    count += len(chunk)
                    if count > track["bytes"] or count > MAX_TRACK_BYTES:
                        raise ValueError("Music download exceeded its declared size")
                    prefix = (prefix + chunk)[:3]
                    digest.update(chunk)
                    output.write(chunk)
                if count != track["bytes"] or digest.hexdigest() != track["sha256"]:
                    raise ValueError("Music download size or checksum did not match")
                if not (prefix.startswith(b"ID3") or (len(prefix) >= 2 and prefix[0] == 255 and prefix[1] & 224 == 224)):
                    raise ValueError("Downloaded file is not an MP3")
                output.flush()
                os.fsync(output.fileno())
            os.replace(name, target)
            return target
        finally:
            if os.path.exists(name):
                os.unlink(name)

    def sync(self, config: Dict[str, Any], tracks: Iterable[Dict[str, Any]]) -> list:
        owner = pairing_identity(config)
        if not isinstance(tracks, list) or len(tracks) > MAX_TRACKS:
            raise ValueError("Invalid music library manifest")
        if sum(max(0, item.get("bytes", 0)) for item in tracks if isinstance(item, dict) and type(item.get("bytes")) is int) > MAX_LIBRARY_BYTES:
            raise ValueError("Music library exceeds the controller cache limit")
        self.owner = owner
        if self.root.is_symlink() or (self.root / owner).is_symlink():
            raise ValueError("Music cache directories must not be symbolic links")
        # Only hash-named directories/files created by this private cache are
        # eligible for cleanup. Bell audio and unrelated files are untouched.
        if self.root.exists():
            for previous in self.root.iterdir():
                if previous.name != owner and re.fullmatch(r"[a-f0-9]{64}", previous.name) and previous.is_dir() and not previous.is_symlink():
                    shutil.rmtree(previous)
        parent = self.root / owner
        if parent.exists():
            for partial in parent.glob(".download-*.part"):
                if partial.is_file() or partial.is_symlink():
                    partial.unlink()
        next_tracks: Dict[str, Dict[str, Any]] = {}
        for raw in tracks:
            track_id = str(raw.get("id") or "") if isinstance(raw, dict) else ""
            try:
                track = self._validate_track(raw, config)
                if track_id in next_tracks:
                    raise ValueError("Duplicate music track ID")
                self._download(track, config)
                next_tracks[track_id] = {**track, "ready": True}
            except Exception as exc:
                next_tracks[track_id] = {"id": track_id, "sha256": str(raw.get("sha256") or "") if isinstance(raw, dict) else "", "ready": False, "error": str(exc)[:240]}
        self.tracks = next_tracks
        retained = {f"{track['sha256']}.mp3" for track in next_tracks.values() if track.get("ready")}
        if parent.exists():
            for previous in parent.iterdir():
                if re.fullmatch(r"[a-f0-9]{64}\.mp3", previous.name) and previous.name not in retained and (previous.is_file() or previous.is_symlink()):
                    previous.unlink()
        _atomic_json(self.root / owner / "manifest.json", {"tracks": list(next_tracks.values())})
        return self.readiness()

    def readiness(self) -> list:
        return [{key: item[key] for key in ("id", "sha256", "ready", "error") if key in item} for item in self.tracks.values()]

    def path_for(self, track_id: str) -> Path:
        track = self.tracks.get(str(track_id))
        if not track or not track.get("ready"):
            raise ValueError("Music track is not ready on this controller")
        path = self._cache_path(track["sha256"])
        if not self._matches(path, track):
            track["ready"] = False
            track["error"] = "Cached music checksum did not match"
            raise ValueError(track["error"])
        return path
