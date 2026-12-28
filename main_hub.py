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


def full_file_slices(f, url, intervals, known):
    """Read once, splitting arbitrary HTTP chunks at torrent boundaries."""
    digest = hashlib.sha256()
    git = hashlib.sha1(f"blob {f['size']}\0".encode()) if len(f["blob"]) == 40 else None
    edges = {}
    chunks = iter(stream(url, 0, f["size"], f["size"]))
    pending = bytearray()
    for _, index, offset, length in intervals:
        while len(pending) < length:
            chunk = next(chunks, None)
            if not chunk:
                raise ValueError(f"Truncated response for {f['path']}")
            pending.extend(chunk)
            digest.update(chunk)
            if git is not None:
                git.update(chunk)
        part = pending[:length]
        del pending[:length]
        # Only a file's first and last partial pieces can have neighbors.
        if length < min(PIECE_SIZE, f["size"]):
            edges[f"{offset}:{length}"] = sha256(part)
        yield index, part

    if pending or next(chunks, None) is not None:
        raise ValueError(f"Oversized response for {f['path']}")
    hub_digest = git if git is not None else digest
    if hub_digest.hexdigest() != f["blob"]:
        raise ValueError(f"Hub digest mismatch for {f['path']}")
    if known and digest.hexdigest() != known["sha256"]:
        raise ValueError(f"Previous file digest mismatch for {f['path']}")
    f["sha256"] = digest.hexdigest()
    if edges:
        f["edge_sha256"] = edges


def file_slices(f, url_for, intervals, pieces, known):
    required = [span for span in intervals if pieces[span[1]] is None]
    edges = known.get("edge_sha256", {}) if known else {}
    # An older manifest or a new alignment may lack a trusted range digest.
    # Verify the entire blob in that case, including bytes of reused pieces.
    if not known or any(
        f"{start}:{size}" not in edges for _, _, start, size in required
    ):
        yield from full_file_slices(f, url_for(f), intervals, known)
        return

    f["sha256"] = known["sha256"]
    if edges:
        f["edge_sha256"] = edges
    for _, index, offset, length in required:
        data = b"".join(stream(url_for(f), offset, length, f["size"]))
        if len(data) != length or sha256(data) != edges[f"{offset}:{length}"]:
            raise ValueError(f"Range digest mismatch for {f['path']} at {offset}")
        yield index, data


def build_pieces(files, url_for, previous=None):
    cached, old_files = {}, {}
    if previous:
        old, hashes = previous
        old_files = {(f["blob"], f["size"]): f for f in old}
        cached = {
            key: hashes[i * 20 : i * 20 + 20] for i, key in enumerate(boundaries(old))
        }
    pieces = [cached.get(key) for key in boundaries(files)]
    if not pieces:
        raise ValueError("No data to publish")

    for f in files:
        if not f["size"]:
            f["sha256"] = sha256(b"")
    piece = hashlib.sha1()
    piece_size = 0
    for f, intervals in groupby(spans(files), key=lambda span: span[0]):
        known = old_files.get((f["blob"], f["size"]))
        for index, data in file_slices(f, url_for, list(intervals), pieces, known):
            if pieces[index] is not None:
                continue
            piece.update(data)
            piece_size += len(data)
            if piece_size == PIECE_SIZE:
                pieces[index] = piece.digest()
                piece = hashlib.sha1()
                piece_size = 0
    if piece_size:
        pieces[-1] = piece.digest()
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
