"""Signed repository snapshots and their deterministic multi-file torrents."""

import base64
import hashlib
import json
import re
from pathlib import Path

import bencodepy
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

PIECE_SIZE = 4 * 1024 * 1024


def check_repo(repo):
    if not re.fullmatch(r"(?:datasets/)?[\w.-]+(?:/[\w.-]+)?", repo, re.ASCII):
        raise ValueError("Invalid repository name")
    check_path(repo)
    return repo


def check_path(name):
    if any(
        part in ("", ".", "..") or part.endswith((" ", ".")) for part in name.split("/")
    ) or re.search(r"[\\:\x00-\x1f]", name):
        raise ValueError(f"Unsafe path: {name!r}")
    return name


def safe_path(root, relative):
    """Reject symlinks in every component below the user-selected root."""
    path = Path(root)
    if path.is_symlink():
        raise ValueError(f"Unexpected symbolic link: {path}")
    for part in check_path(relative).split("/"):
        path = path / part
        if path.is_symlink():
            raise ValueError(f"Unexpected symbolic link: {path}")
    return path


def ref_path(revision):
    # Branch names may contain slashes. Never interpret them as local paths.
    if not revision:
        raise ValueError("Empty revision")
    return "refs/" + hashlib.sha256(revision.encode()).hexdigest() + ".json"


def sha256(data):
    return hashlib.sha256(data).hexdigest()


def signed_bytes(manifest, key):
    payload = json.dumps(manifest, sort_keys=True, separators=(",", ":")).encode()
    return json.dumps(
        {
            "payload": payload.decode(),
            "signature": base64.b64encode(key.sign(payload)).decode(),
        }
    ).encode()


def verify_manifest(data, key, repo, revision):
    if not isinstance(key, Ed25519PublicKey):
        raise TypeError("Expected an Ed25519 public key")
    envelope = json.loads(data)
    payload = envelope["payload"].encode()
    key.verify(base64.b64decode(envelope["signature"], validate=True), payload)
    m = json.loads(payload)
    if m["repo"] != check_repo(repo) or m["revision"] != revision:
        raise ValueError("Unexpected repository or revision")
    if not re.fullmatch("[0-9a-f]{40}", m["commit"]):
        raise ValueError("Invalid commit")
    if re.fullmatch("[0-9a-f]{40}", revision) and m["commit"] != revision:
        raise ValueError("Wrong commit")
    if not re.fullmatch("[0-9a-f]{64}", m["torrent_sha256"]):
        raise ValueError("Invalid torrent digest")
    names = set()
    for f in m["files"]:
        name = check_path(f["path"])
        if name in names or not isinstance(f["size"], int) or f["size"] < 0:
            raise ValueError("Duplicate path or invalid size")
        names.add(name)
        if not re.fullmatch("[0-9a-f]{64}", f["sha256"]):
            raise ValueError("Invalid file digest")
    if not names or any(str(p) in names for n in names for p in Path(n).parents):
        raise ValueError("Empty snapshot or conflicting paths")
    return m


def torrent_bytes(repo, commit, files, pieces):
    # bencode dictionaries must be in bytewise key order for a stable info hash.
    entries = [{b"length": f["size"], b"path": f["path"].split("/")} for f in files]
    info = {
        b"files": entries,
        b"name": commit,
        b"piece length": PIECE_SIZE,
        b"pieces": pieces,
    }
    return bencodepy.encode(
        {
            b"announce": b"udp://tracker.opentrackr.org:1337/announce",
            b"info": info,
            b"url-list": [
                f"https://{host}/{repo}/resolve/"
                for host in ("huggingface.co", "hf-mirror.com")
            ],
        }
    )


def verify_torrent(data, manifest):
    if sha256(data) != manifest["torrent_sha256"]:
        raise ValueError("Torrent digest mismatch")
    pieces = bencodepy.decode(data)[b"info"][b"pieces"]
    size = sum(f["size"] for f in manifest["files"])
    if not size or len(pieces) != 20 * ((size + PIECE_SIZE - 1) // PIECE_SIZE):
        raise ValueError("Invalid piece count")
    # Require exactly the signed file order, commit root and expected WebSeeds.
    if data != torrent_bytes(
        manifest["repo"], manifest["commit"], manifest["files"], pieces
    ):
        raise ValueError("Unexpected torrent layout")
    return pieces
