"""End-to-end CLI smoke test with a loopback store and no public peers."""

import hashlib
import os
import re
import secrets
import shutil
import socket
import subprocess
import threading
import time
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer

import aria2p
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from hf_torrent.manifest import ref_path, sha256, signed_bytes, torrent_bytes


@pytest.mark.skipif(not shutil.which("aria2c"), reason="requires aria2c")
@pytest.mark.parametrize("mismatch", [False, True])
def test_cli_webseed_and_controls(tmp_path, mismatch):
    repo = "org/model"
    commit = "a" * 40
    root = tmp_path / "store" / repo
    payload = root / "resolve" / commit
    payload.mkdir(parents=True)
    files = []
    data = b""
    for name in ("model.bin", "config.json"):
        content = name.encode()
        (payload / name).write_bytes(content)
        data += content
        files.append({"path": name, "size": len(content), "sha256": sha256(content)})
    torrent = torrent_bytes(repo, commit, files, hashlib.sha1(data).digest())
    key = Ed25519PrivateKey.generate()
    public = tmp_path / "key.pem"
    public.write_bytes(
        key.public_key().public_bytes(
            serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo
        )
    )
    if mismatch:
        # Valid torrent and signature, inconsistent final file digest.
        files[-1]["sha256"] = sha256(b"wrong")
    manifest = {
        "repo": repo,
        "revision": "main",
        "commit": commit,
        "files": files,
        "torrent_sha256": sha256(torrent),
    }
    (root / "refs").mkdir()
    (root / ref_path("main")).write_bytes(signed_bytes(manifest, key))
    (root / (sha256(torrent) + ".torrent")).write_bytes(torrent)

    handler = partial(SimpleHTTPRequestHandler, directory=str(tmp_path / "store"))
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    base = f"http://127.0.0.1:{server.server_port}"
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    secret = secrets.token_hex(16)
    env = dict(
        os.environ,
        HOME=str(tmp_path),
        HF_TORRENT_RPC_HOST="http://127.0.0.1",
        HF_TORRENT_RPC_SECRET=secret,
        HF_TORRENT_RPC_PORT=str(port),
        HF_TORRENT_STORE=base,
        HF_TORRENT_PUBLIC_KEY=str(public),
        HF_TORRENT_WEBSEEDS=base,
    )

    def cli(*args, expect_failure=False):
        result = subprocess.run(
            ["hf-torrent", *args],
            env=env,
            cwd=tmp_path,
            check=not expect_failure,
            capture_output=True,
            text=True,
            timeout=25,
        )
        if expect_failure:
            assert result.returncode != 0
            assert "Model digest mismatch" in result.stderr
            assert "Could not confirm" not in result.stderr
        return result.stdout

    daemon = subprocess.Popen(
        [
            "aria2c",
            "--no-conf",
            "--enable-rpc",
            "--rpc-listen-all=false",
            f"--rpc-secret={secret}",
            f"--rpc-listen-port={port}",
            "--enable-dht=false",
            "--enable-dht6=false",
            "--bt-exclude-tracker=*",
            "--bt-enable-lpd=false",
            "--interface=127.0.0.1",
            "--summary-interval=0",
        ],
        cwd=tmp_path,
        env=env,
    )
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        for _ in range(50):
            try:
                socket.create_connection(("127.0.0.1", port), timeout=0.2).close()
                break
            except OSError:
                time.sleep(0.1)
        cli(repo, "--get-torrent")
        assert next(tmp_path.glob("*.torrent")).is_file()
        if mismatch:
            rpc = aria2p.Client(host="http://127.0.0.1", port=port, secret=secret)
            unrelated = rpc.add_uri([base + "/other"], {"pause": "true"})
        out = cli(
            repo,
            "--seed",
            "--upload-limit",
            "4M",
            "--idle-timeout",
            "10",
            "--retries",
            "0",
            expect_failure=mismatch,
        )
        gid = re.search(r"aria2 GID: ([0-9a-f]+)", out)[1]
        model = tmp_path / ".cache/hf-torrent/downloads" / repo / commit / "model.bin"
        if mismatch:
            assert not model.parent.exists()
            assert "seeding=false" in cli("--seed-status", gid)
            assert rpc.tell_status(unrelated, ["status"])["status"] == "paused"
            return
        assert model.is_symlink() and model.read_bytes() == b"model.bin"
        assert "seeding=true" in cli("--seed-status", gid)
        cli("--seed-limit", gid, "--upload-limit", "1M")
        assert "limit=1048576" in cli("--seed-status", gid)
        cli("--seed-stop", gid)
        assert model.read_bytes() == b"model.bin"
    finally:
        daemon.terminate()
        server.shutdown()
        server.server_close()
        daemon.wait(timeout=15)
