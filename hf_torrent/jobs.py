"""Manage only the aria2 jobs created by this client."""

import base64
import hashlib
import json
import os
import time
from urllib.parse import urlsplit

import aria2p
import bencodepy
import requests

from hf_torrent.manifest import safe_path, sha256
from hf_torrent.utils import atomic_write


def rpc_client(host, port, timeout):
    parsed = urlsplit(host)
    if (
        parsed.scheme not in ("http", "https")
        or not parsed.hostname
        or parsed.username is not None
        or parsed.port is not None
        or parsed.path
        or parsed.query
        or parsed.fragment
    ):
        raise ValueError("Use an HTTP(S) origin without a port for --rpc-host")
    return aria2p.Client(
        host=host,
        port=port,
        timeout=timeout,
        secret=os.getenv("HF_TORRENT_RPC_SECRET", ""),
    )


def webseeds(torrent, repo, mirrors):
    """Only operator-supplied mirrors may replace the verified URL list."""
    if not mirrors:
        return torrent
    meta = bencodepy.decode(torrent)
    urls = []
    for mirror in mirrors:
        parsed = urlsplit(mirror)
        if (
            parsed.scheme not in ("http", "https")
            or not parsed.hostname
            or parsed.username is not None
            or parsed.query
            or parsed.fragment
        ):
            raise ValueError("Expected a WebSeed HTTP(S) base URL without credentials")
        urls.append(f"{mirror.rstrip('/')}/{repo}/resolve/")
    meta[b"url-list"] = urls
    return bencodepy.encode(meta)


class Traffic:
    """Attribute progress using sampled source rates. Never guess missing samples."""

    def __init__(self):
        self.done = self.http = self.p2p = self.unknown = 0
        self.rates = (0, 0)

    def report(self, client, gid, status):
        peers = []
        servers = []
        sampled = False
        if status["status"] == "active":
            try:
                peers = client.get_peers(gid)
                servers = client.get_servers(gid)
                sampled = True
            except (aria2p.ClientException, requests.RequestException):
                # A task may finish between the status and source queries.
                pass
        http = sum(int(s["downloadSpeed"]) for item in servers for s in item["servers"])
        p2p = sum(int(p["downloadSpeed"]) for p in peers)
        # Short transfers can report a job speed after individual rates drop
        # to zero. Attribute only when a single source type was observed.
        speed = int(status.get("downloadSpeed", 0))
        if sampled and speed and not (http or p2p):
            has_server = any(item["servers"] for item in servers)
            if peers and not has_server:
                p2p = speed
            elif has_server and not peers:
                http = speed
        completed = int(status.get("completedLength", 0))
        delta = max(0, completed - self.done)
        self.done = completed
        # A completed job often loses its sources before the last status poll.
        h, p = (http, p2p) if http + p2p else self.rates
        self.rates = http, p2p
        if h + p:
            share = delta * h // (h + p)
            self.http += share
            self.p2p += delta - share
        else:
            self.unknown += delta
        print(
            f"{gid} {status['status']} {completed}/{status.get('totalLength', '?')} B "
            f"down={status.get('downloadSpeed', 0)} B/s peers={len(peers)} "
            f"HTTP≈{self.http} B P2P≈{self.p2p} B unknown={self.unknown} B",
            flush=True,
        )


def receipt(cache, client, gid):
    identity = f"{client.host}:{client.port}/{gid}".encode()
    return safe_path(cache, "jobs/" + sha256(identity))


def owned_status(cache, client, gid):
    record = receipt(cache, client, gid)
    if not record.is_file():
        raise ValueError(f"No HF-Torrent job {gid} on this RPC endpoint")
    job = json.loads(record.read_bytes())
    status = client.tell_status(
        gid, ["dir", "infoHash", "status", "seeder", "uploadLength", "uploadSpeed"]
    )
    if status.get("dir") != job["dir"] or status.get("infoHash") != job["infoHash"]:
        raise ValueError("Job identity changed. Refusing to manage this GID")
    return job, status


def stop_failed_transfer(cache, client, gid):
    """Cancel only the job whose downloaded files failed validation."""
    _, status = owned_status(cache, client, gid)
    if status["status"] in {"complete", "removed", "error"}:
        return
    client.force_remove(gid)
    # aria2 may acknowledge removal before it actually stops the job.
    for _ in range(20):
        _, status = owned_status(cache, client, gid)
        if status["status"] in {"complete", "removed", "error"}:
            return
        time.sleep(0.1)
    raise RuntimeError("aria2 did not confirm removal")


def manage(cache, client, gid, action, limit=None):
    job, status = owned_status(cache, client, gid)
    if action == "status":
        print(
            f"{job['repo']} {gid} {status['status']} seeding={status.get('seeder', 'false')} "
            f"uploaded={status.get('uploadLength', 0)} B up={status.get('uploadSpeed', 0)} B/s "
            f"limit={client.get_option(gid).get('max-upload-limit', '?')} B/s"
        )
        return
    if status["status"] != "active" or status.get("seeder") != "true":
        raise ValueError(f"{gid} is not actively seeding")
    if action == "stop":
        client.remove(gid)
        print(f"Stopped {gid}. Downloaded files retained.")
    elif action == "limit":
        client.change_option(gid, {"max-upload-limit": limit})
        print(f"Set upload limit for {gid} to {limit}")


def wait_for_job(client, gid, idle_timeout, retries):
    traffic = Traffic()
    last_progress = time.monotonic()
    while True:
        for attempt in range(retries + 1):
            try:
                status = client.tell_status(
                    gid,
                    [
                        "status",
                        "errorMessage",
                        "errorCode",
                        "seeder",
                        "completedLength",
                        "totalLength",
                        "downloadSpeed",
                    ],
                )
                break
            except requests.RequestException as exc:
                if attempt == retries:
                    raise RuntimeError(
                        f"Lost RPC connection to {gid}. Check the daemon before resubmitting: {exc}"
                    ) from exc
                time.sleep(min(2**attempt, 8))
        if int(status.get("completedLength", 0)) > traffic.done:
            last_progress = time.monotonic()
        traffic.report(client, gid, status)
        if status["status"] == "complete" or status.get("seeder") == "true":
            return status
        if status["status"] == "error":
            message = status.get("errorMessage") or "aria2 error " + status.get(
                "errorCode", "?"
            )
            if status.get("errorCode") in {"2", "5", "6", "7", "19", "29"}:
                raise TimeoutError(message)
            raise RuntimeError(f"{gid}: {message}")
        if status["status"] in ("removed", "paused"):
            raise RuntimeError(f"{gid} was {status['status']}")
        if time.monotonic() - last_progress >= idle_timeout:
            client.force_remove(gid)
            raise TimeoutError(f"no progress for {idle_timeout}s")
        time.sleep(min(1, idle_timeout))


def transfer(
    client,
    torrent,
    selected,
    folder,
    *,
    cache,
    repo,
    seed=False,
    upload_limit=None,
    timeout=30,
    idle_timeout=600,
    retries=2,
):
    options = {
        "dir": str(folder),
        "select-file": ",".join(map(str, selected)),
        "check-integrity": "true",
        "allow-overwrite": "false",
        "auto-file-renaming": "false",
        "follow-torrent": "false",
        "rpc-save-upload-metadata": "false",
        "timeout": str(timeout),
        "connect-timeout": str(timeout),
        "max-tries": "1",
    }
    if seed:
        options["seed-ratio"] = "0"
    if upload_limit:
        options["max-upload-limit"] = upload_limit
    info = bencodepy.decode(torrent)[b"info"]
    info_hash = hashlib.sha1(bencodepy.encode(info)).hexdigest()
    for attempt in range(retries + 1):
        gid = client.add_torrent(base64.b64encode(torrent).decode(), [], options)
        try:
            result = wait_for_job(client, gid, idle_timeout, retries)
        except TimeoutError as exc:
            if attempt == retries:
                raise RuntimeError(
                    f"{gid} failed after {attempt + 1} attempts: {exc}"
                ) from exc
            print(f"{gid}: {exc}. Retrying ({attempt + 1}/{retries})", flush=True)
            time.sleep(min(2**attempt, 8))
            continue
        job = {"repo": repo, "dir": str(folder), "infoHash": info_hash}
        atomic_write(receipt(cache, client, gid), json.dumps(job).encode())
        print(f"aria2 GID: {gid}")
        if seed and result["status"] == "complete":
            print("Seeding ended. Check the daemon seed-time setting.")
        return gid
