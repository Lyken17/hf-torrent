import os
import os.path as osp
import subprocess
import tempfile
import time
from pathlib import Path

import requests

REPO_BASE_DIR = "hf-repository"
TORRENT_BASE_DIR = "hf-torrent-store"


def state_dir():
    return Path("~/.cache/hf-torrent/state").expanduser().resolve()


def atomic_write(path, data, *, replace=True):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as tmp:
        try:
            tmp.write(data)
            tmp.close()
            if replace:
                os.replace(tmp.name, path)
            else:
                os.link(tmp.name, path)
        finally:
            Path(tmp.name).unlink(missing_ok=True)


def download_fn(url, fpath, validate, *, refresh=False, timeout=30, retries=2):
    path = Path(fpath)
    if not refresh and path.is_file():
        data = path.read_bytes()
        try:
            validate(data)
            return data
        except ValueError:
            pass  # Repair a corrupt cached torrent.
    for attempt in range(retries + 1):
        try:
            response = requests.get(
                url, timeout=timeout, headers={"Cache-Control": "no-cache"}
            )
            response.raise_for_status()
            break
        except requests.RequestException as exc:
            if exc.response is not None and exc.response.status_code not in (
                408,
                429,
                500,
                502,
                503,
                504,
            ):
                raise
            if attempt == retries:
                raise RuntimeError(
                    f"Metadata request failed after {attempt + 1} attempts: {url}: {exc}"
                ) from exc
            time.sleep(min(2**attempt, 8))
    data = response.content
    validate(data)
    atomic_write(path, data)
    return data


def FORMAT_NAME(s):
    return s.replace("-", "_").replace("/", "-")


def convert_repo_name(repo):
    if "/" in repo:
        args = repo.split("/")
        if len(args) == 2:
            org, name = args
            return f"models--{org}--{name}"
        elif len(args) == 3:
            rtype, org, name = args
            return f"{rtype}--{org}--{name}"
        else:
            raise NotImplementedError
    else:
        return f"models--{repo}"


def enumerate_hf_repo(folder_base="bert-base-uncased"):
    exclude = set(
        [
            f"{folder_base}/.git",
        ]
    )
    for root, dirs, files in os.walk(f"{folder_base}", topdown=False):
        # print(dirs)
        # TODO: add more ignore files
        dirs[:] = [d for d in dirs if d not in exclude]
        # [dirs.remove(d) for d in list(dirs) if d in exclude]
        for name in files:
            if root.startswith(f"{folder_base}/.git"):
                continue
            if name.startswith(".DS_Store"):
                continue
            yield osp.join(root, name)


def run_command(cmd):
    out = subprocess.run(
        cmd, shell=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE
    )
    stdout = out.stdout.decode()
    stderr = out.stderr.decode()
    return stdout, stderr
