import os, os.path as osp
import subprocess

import requests

REPO_BASE_DIR = "hf-repository"
TORRENT_BASE_DIR = "hf-torrent-store"


def download_fn(url, fpath):
    if osp.exists(fpath):
        return fpath

    # Only metadata and torrent files are fetched here. aria2 handles model data.
    response = requests.get(url, timeout=60)
    response.raise_for_status()
    os.makedirs(osp.dirname(fpath) or ".", exist_ok=True)
    with open(fpath, "wb") as fp:
        fp.write(response.content)
    return fpath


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
