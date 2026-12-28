import hashlib
import json
import os
import tempfile
from fnmatch import fnmatchcase
from pathlib import Path

from aria2p import ClientException
from cryptography.hazmat.primitives import serialization

from hf_torrent.jobs import rpc_client, stop_failed_transfer, transfer, webseeds
from hf_torrent.manifest import (
    check_repo,
    ref_path,
    safe_path,
    sha256,
    verify_manifest,
    verify_torrent,
)
from hf_torrent.utils import atomic_write, convert_repo_name, download_fn, state_dir


def snapshot(store, repo, revision, public_key, cache, **network):
    check_repo(repo)
    key = serialization.load_pem_public_key(Path(public_key).expanduser().read_bytes())
    base = f"{store.rstrip('/')}/{repo}"
    ref = ref_path(revision)

    def validate(data):
        return verify_manifest(data, key, repo, revision)

    envelope = download_fn(
        f"{base}/{ref}",
        safe_path(cache, f"{repo}/{ref}"),
        validate,
        refresh=True,
        **network,
    )
    manifest = validate(envelope)
    name = manifest["torrent_sha256"] + ".torrent"
    torrent = download_fn(
        f"{base}/{name}",
        safe_path(cache, f"{repo}/{name}"),
        lambda data: verify_torrent(data, manifest),
        **network,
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
    rpc_host="http://127.0.0.1",
    webseed=(),
    seed=False,
    upload_limit=None,
    timeout=30,
    idle_timeout=600,
    retries=2,
):
    cache = state_dir()
    manifest, torrent = snapshot(
        store, repo, revision, public_key, cache, timeout=timeout, retries=retries
    )
    torrent = webseeds(torrent, repo, webseed)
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
    missing = missing_files(models, storage, selected, cache)
    if not missing and not seed:
        print(f"Verified model files: {models}")
        return
    storage.mkdir(parents=True, exist_ok=True)
    client = rpc_client(rpc_host, rpc_port, timeout)
    if not missing:
        # Recheck existing data in its original, isolated transfer directory.
        folders = {
            Path(os.readlink(models / f["path"])).relative_to(storage).parts[0]
            for f in selected.values()
        }
        if len(folders) != 1:
            raise ValueError(
                "Files span multiple transfers. Start each selection separately"
            )
        folder = safe_path(storage, folders.pop())
    else:
        if seed and len(missing) != len(selected):
            raise ValueError(
                "Use --include to seed one existing selection or download missing files separately"
            )
        selected = missing
        folder = Path(tempfile.mkdtemp(prefix="transfer-", dir=storage))
    gid = transfer(
        client,
        torrent,
        selected,
        folder,
        cache=cache,
        repo=repo,
        seed=seed,
        upload_limit=upload_limit,
        timeout=timeout,
        idle_timeout=idle_timeout,
        retries=retries,
    )
    try:
        source = safe_path(storage, f"{folder.name}/{commit}")
        if not missing:
            # aria2 may have repaired data during the seed integrity check.
            for entry in selected.values():
                verify_file(safe_path(source, entry["path"]), entry)
        else:
            models = safe_path(
                Path(hf_models).expanduser().resolve(), f"{repo}/{commit}"
            )
            link_files(models, source, selected, cache)
    except (ValueError, OSError) as failure:
        try:
            stop_failed_transfer(cache, client, gid)
        except (
            ClientException,
            OSError,
            RuntimeError,
            ValueError,
            KeyError,
        ) as cleanup:
            raise RuntimeError(
                f"{failure}. Could not confirm that GID {gid} stopped: {cleanup}. "
                f"Check the original RPC endpoint with hf-torrent --seed-status {gid} "
                f"and run hf-torrent --seed-stop {gid} if still seeding."
            ) from failure
        raise
    print(f"Verified model files: {models}")
