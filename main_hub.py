"""Publish one signed, revision-pinned torrent without touching the HF cache."""

import hashlib
from itertools import groupby
from pathlib import Path

import requests
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from huggingface_hub import HfApi, hf_hub_url

from hf_torrent.manifest import (
    PIECE_SIZE,
    check_path,
    check_repo,
    ref_path,
    safe_path,
    sha256,
    signed_bytes,
    torrent_bytes,
    verify_manifest,
    verify_torrent,
)
from hf_torrent.utils import TORRENT_BASE_DIR, atomic_write


def spans(files):
    """Map each file to (piece index, file offset, byte count) intervals."""
    total = 0
    for f in files:
        offset = 0
        while offset < f["size"]:
            length = min(PIECE_SIZE - total % PIECE_SIZE, f["size"] - offset)
            yield f, total // PIECE_SIZE, offset, length
            total += length
            offset += length


def boundaries(files):
    # A shared piece is reusable only when *all* its file slices match.
    result = []
    for f, index, offset, length in spans(files):
        if index == len(result):
            result.append([])
        result[index].append((f["blob"], offset, length))
    return [tuple(parts) for parts in result]


def stream(url, start, length, size):
    headers = {"Accept-Encoding": "identity"}
    if length != size:
        headers["Range"] = f"bytes={start}-{start + length - 1}"
    with requests.get(url, headers=headers, stream=True, timeout=120) as response:
        response.raise_for_status()
        if length != size and response.headers.get("Content-Range") != (
            f"bytes {start}-{start + length - 1}/{size}"
        ):
            raise ValueError("Expected an exact HTTP byte range")
        remaining = length
        for data in response.iter_content(PIECE_SIZE):
            remaining -= len(data)
            if remaining < 0:
                raise ValueError("Oversized response")
            yield data
        if remaining:
            raise ValueError("Truncated response")


def build_pieces(files, url_for, previous=None):
    cached, digests = {}, {}
    if previous:
        old, hashes = previous
        digests = {f["blob"]: f["sha256"] for f in old}
        cached = {
            key: hashes[i * 20 : i * 20 + 20] for i, key in enumerate(boundaries(old))
        }
    pieces = [cached.get(key) for key in boundaries(files)]
    if not pieces:
        raise ValueError("No data to publish")

    # Stream changed blobs once. For unchanged blobs fetch only ranges that
    # contribute to newly aligned or changed pieces (often just one edge).
    pending = bytearray()
    for f in files:
        if not f["size"]:
            f["sha256"] = sha256(b"")
    for f, intervals in groupby(spans(files), key=lambda span: span[0]):
        known = digests.get(f["blob"])
        digest = hashlib.sha256()
        git = hashlib.sha1(f"blob {f['size']}\0".encode())
        for reuse, group in groupby(intervals, key=lambda s: pieces[s[1]] is not None):
            parts = list(group)
            if reuse:
                continue
            _, index, start, _ = parts[0]
            count = sum(s[3] for s in parts)
            for chunk in stream(url_for(f), start, count, f["size"]):
                if not known:
                    digest.update(chunk)
                    if len(f["blob"]) == 40:
                        git.update(chunk)
                pending.extend(chunk)
                while len(pending) >= PIECE_SIZE:
                    pieces[index] = hashlib.sha1(pending[:PIECE_SIZE]).digest()
                    del pending[:PIECE_SIZE]
                    index += 1
        if (
            not known
            and f["blob"] != (git if len(f["blob"]) == 40 else digest).hexdigest()
        ):
            raise ValueError(f"Hub digest mismatch for {f['path']}")
        f["sha256"] = known or digest.hexdigest()
    if pending:
        pieces[-1] = hashlib.sha1(pending).digest()
    return b"".join(pieces)


def main(repo, signing_key, revision="main", store=TORRENT_BASE_DIR):
    check_repo(repo)
    key = serialization.load_pem_private_key(
        Path(signing_key).read_bytes(), password=None
    )
    if not isinstance(key, Ed25519PrivateKey):
        raise TypeError("Expected an Ed25519 signing key")
    root = safe_path(Path(store).resolve(), repo)
    repo_type = "dataset" if repo.startswith("datasets/") else "model"
    repo_id = repo.removeprefix("datasets/")
    info = HfApi().repo_info(
        repo_id, repo_type=repo_type, revision=revision, files_metadata=True
    )
    commit = check_path(info.sha)
    files = [
        {
            "path": check_path(s.rfilename),
            "size": s.size,
            "blob": s.lfs.sha256 if s.lfs else s.blob_id,
        }
        # Put large weights before small configs so edits to the latter
        # do not shift the piece alignment of every model shard.
        for s in sorted(
            info.siblings, key=lambda s: (s.size < 4 * 1024 * 1024, s.rfilename)
        )
    ]
    ref = safe_path(root, ref_path(revision))
    previous = None
    if ref.exists():
        old = verify_manifest(ref.read_bytes(), key.public_key(), repo, revision)
        path = safe_path(root, old["torrent_sha256"] + ".torrent")
        if path.exists():
            previous = old["files"], verify_torrent(path.read_bytes(), old)

    def url_for(f):
        return hf_hub_url(
            repo_id, filename=f["path"], repo_type=repo_type, revision=commit
        )

    pieces = build_pieces(files, url_for, previous)
    data = torrent_bytes(repo, commit, files, pieces)
    manifest = {
        "repo": repo,
        "commit": commit,
        "files": files,
        "torrent_sha256": sha256(data),
    }
    for name in dict.fromkeys([commit, revision]):
        envelope = signed_bytes(dict(manifest, revision=name), key)
        verified = verify_manifest(envelope, key.public_key(), repo, name)
        verify_torrent(data, verified)
        if name == commit:
            atomic_write(safe_path(root, sha256(data) + ".torrent"), data)
        atomic_write(safe_path(root, ref_path(name)), envelope)
    print(f"Published {repo}@{commit} in {root}")
