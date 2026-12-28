import base64
import hashlib
import json
import os
import tempfile
import time
from fnmatch import fnmatchcase
from pathlib import Path

import aria2p
from cryptography.hazmat.primitives import serialization

from hf_torrent.manifest import (
    check_repo,
    ref_path,
    safe_path,
    sha256,
    verify_manifest,
    verify_torrent,
)
from hf_torrent.utils import atomic_write, convert_repo_name, download_fn


def snapshot(store, repo, revision, public_key, cache):
    check_repo(repo)
    key = serialization.load_pem_public_key(Path(public_key).expanduser().read_bytes())
    base = f"{store.rstrip('/')}/{repo}"
    ref = ref_path(revision)

    def validate(data):
        return verify_manifest(data, key, repo, revision)

    envelope = download_fn(
        f"{base}/{ref}", safe_path(cache, f"{repo}/{ref}"), validate, refresh=True
    )
    manifest = validate(envelope)
    name = manifest["torrent_sha256"] + ".torrent"
    torrent = download_fn(
        f"{base}/{name}",
        safe_path(cache, f"{repo}/{name}"),
        lambda data: verify_torrent(data, manifest),
    )
    return manifest, torrent


def select_files(files, include, exclude):
    selected = {
        i: f
        for i, f in enumerate(files, 1)
        if any(fnmatchcase(f["path"], pattern) for pattern in include or ["*"])
        and not any(fnmatchcase(f["path"], pattern) for pattern in exclude)
    }
    if not selected:
        raise ValueError("No matching files")
    return selected


def transfer(client, torrent, selected, folder):
    options = {
        "dir": str(folder),
        "select-file": ",".join(map(str, selected)),
        "check-integrity": "true",
        "allow-overwrite": "false",
        "auto-file-renaming": "false",
        "follow-torrent": "false",
        "rpc-save-upload-metadata": "false",
    }
    gid = client.add_torrent(base64.b64encode(torrent).decode(), [], options)
    while True:
        status = client.tell_status(gid, ["status", "errorMessage", "seeder"])
        if status["status"] == "complete" or status.get("seeder") == "true":
            return
        if status["status"] in ("error", "removed"):
            raise RuntimeError(status.get("errorMessage") or status["status"])
        time.sleep(1)


def verify_file(path, entry):
    if not path.is_file() or path.stat().st_size != entry["size"]:
        raise ValueError(f"Missing or incomplete file: {path}")
    digest = hashlib.sha256()
    with path.open("rb") as fp:
        for chunk in iter(lambda: fp.read(1024 * 1024), b""):
            digest.update(chunk)
    if digest.hexdigest() != entry["sha256"]:
        raise ValueError(f"Model digest mismatch: {path}")


def destination(root, entry, cache):
    if root.is_symlink():
        raise ValueError(f"Unexpected symbolic link: {root}")
    path = Path(entry["path"])
    parent = safe_path(root, path.parent.as_posix()) if path.parent.parts else root
    dest = parent / path.name
    record = safe_path(cache, "links/" + sha256(os.fsencode(dest)))
    if dest.is_symlink():
        previous = json.loads(record.read_bytes()) if record.is_file() else None
        if previous != [os.readlink(dest), dest.lstat().st_ino]:
            raise FileExistsError(dest)
    elif dest.exists():
        raise FileExistsError(dest)
    return dest, record


def missing_files(root, storage, selected, cache):
    missing = {}
    for index, entry in selected.items():
        dest, _ = destination(root, entry, cache)
        if dest.is_symlink():
            target = Path(os.readlink(dest))
            if target.is_relative_to(storage):
                try:
                    src = safe_path(storage, target.relative_to(storage).as_posix())
                    verify_file(src, entry)
                    continue
                except ValueError:
                    pass  # Re-fetch a missing or damaged managed file.
        missing[index] = entry
    return missing


def link_files(root, source, selected, cache):
    # Verify the entire selection before exposing any model files.
    for entry in selected.values():
        verify_file(safe_path(source, entry["path"]), entry)
        destination(root, entry, cache)

    for entry in selected.values():
        src = safe_path(source, entry["path"])
        dest, record = destination(root, entry, cache)
        dest.parent.mkdir(parents=True, exist_ok=True)
        if dest.is_symlink():
            dest.unlink()
        dest.symlink_to(src)
        atomic_write(record, json.dumps([str(src), dest.lstat().st_ino]).encode())


def main(
    repo,
    hf_models,
    download_folder,
    store,
    public_key,
    revision="main",
    get_torrent=False,
    include=(),
    exclude=(),
    rpc_port=6800,
):
    cache = Path("~/.cache/hf-torrent/state").expanduser().resolve()
    manifest, torrent = snapshot(store, repo, revision, public_key, cache)
    commit = manifest["commit"]
    if get_torrent:
        dest = Path.cwd() / f"{convert_repo_name(repo)}-{commit[:7]}.torrent"
        if not (
            dest.is_file() and not dest.is_symlink() and dest.read_bytes() == torrent
        ):
            atomic_write(dest, torrent, replace=False)
        print(dest)
        return

    selected = select_files(manifest["files"], include, exclude)
    models = safe_path(Path(hf_models).expanduser().resolve(), f"{repo}/{commit}")
    storage = safe_path(Path(download_folder).expanduser().resolve(), repo)
    selected = missing_files(models, storage, selected, cache)
    if not selected:
        print(f"Verified model files: {models}")
        return
    storage.mkdir(parents=True, exist_ok=True)
    # aria2 may write adjacent unselected files for shared pieces. Keep the
    # entire job, including its control files, separate from existing data.
    folder = Path(tempfile.mkdtemp(prefix="transfer-", dir=storage))
    client = aria2p.Client(
        host="http://127.0.0.1",
        port=rpc_port,
        secret=os.getenv("HF_TORRENT_RPC_SECRET", ""),
    )
    transfer(client, torrent, selected, folder)
    models = safe_path(Path(hf_models).expanduser().resolve(), f"{repo}/{commit}")
    source = safe_path(storage, f"{folder.name}/{commit}")
    link_files(models, source, selected, cache)
    print(f"Verified model files: {models}")
