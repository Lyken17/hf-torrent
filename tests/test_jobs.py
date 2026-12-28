import hashlib
from unittest.mock import Mock

import aria2p
import bencodepy
import pytest
import requests

from hf_torrent import jobs
from hf_torrent.manifest import torrent_bytes
from hf_torrent.utils import download_fn


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setattr("time.sleep", lambda _: None)
    rpc = Mock(spec=aria2p.Client)
    rpc.host, rpc.port = "http://localhost", 6800
    rpc.add_torrent.side_effect = ["first", "second"]
    rpc.get_peers.return_value = []
    rpc.get_servers.return_value = []
    return rpc


@pytest.fixture
def torrent():
    return torrent_bytes(
        "org/repo", "f" * 40, [{"path": "f", "size": 1}], hashlib.sha1(b"x").digest()
    )


def test_retry_metadata(client, tmp_path, monkeypatch):
    get = Mock(side_effect=[requests.Timeout(), Mock(content=b"validated")])
    monkeypatch.setattr(requests, "get", get)
    path = tmp_path / "cache"
    assert download_fn("url", path, Mock(), timeout=5, retries=1) == b"validated"
    assert get.call_count == 2
    assert get.call_args.kwargs["timeout"] == 5
    get.side_effect = requests.Timeout()
    with pytest.raises(RuntimeError, match="after 2 attempts"):
        download_fn("url", path, Mock(), refresh=True, retries=1)
    assert path.read_bytes() == b"validated"
    get.side_effect = requests.HTTPError(response=Mock(status_code=404))
    with pytest.raises(requests.HTTPError):
        download_fn("url", path, Mock(), refresh=True)
    assert get.call_count == 5


def test_webseed_override(torrent):
    updated = jobs.webseeds(torrent, "org/repo", ["https://mirror.test/models/"])
    decoded = bencodepy.decode(updated)
    assert decoded[b"info"] == bencodepy.decode(torrent)[b"info"]
    assert decoded[b"url-list"] == [b"https://mirror.test/models/org/repo/resolve/"]
    with pytest.raises(ValueError):
        jobs.webseeds(torrent, "org/repo", ["file:///tmp"])


def test_idle_timeout_only_removes_submitted_gid(
    client, torrent, tmp_path, monkeypatch
):
    client.tell_status.side_effect = [{"status": "active"}, {"status": "complete"}]
    monkeypatch.setattr(jobs.time, "monotonic", Mock(side_effect=[0, 15, 16]))
    jobs.transfer(
        client,
        torrent,
        [1],
        tmp_path,
        cache=tmp_path,
        repo="org/repo",
        idle_timeout=10,
        retries=1,
    )
    client.force_remove.assert_called_once_with("first")
    assert client.add_torrent.call_count == 2
    client.remove_download_result.assert_not_called()
    client.purge_download_result.assert_not_called()


def test_bounded_retry(client, torrent, tmp_path):
    client.tell_status.return_value = {
        "status": "error",
        "errorCode": "2",
        "errorMessage": "timed out",
    }
    with pytest.raises(RuntimeError, match="after 2 attempts: timed out"):
        jobs.transfer(
            client, torrent, [1], tmp_path, cache=tmp_path, repo="org/repo", retries=1
        )
    assert client.add_torrent.call_count == 2


def test_job_ownership(client, torrent, tmp_path):
    client.tell_status.return_value = {"status": "active", "seeder": "true"}
    jobs.transfer(
        client,
        torrent,
        [1],
        tmp_path,
        cache=tmp_path,
        repo="org/repo",
        seed=True,
        upload_limit="1M",
    )
    options = client.add_torrent.call_args.args[2]
    assert options["seed-ratio"] == "0" and options["max-upload-limit"] == "1M"
    with pytest.raises(ValueError, match="No HF-Torrent job"):
        jobs.manage(tmp_path, client, "foreign", "stop")
    with pytest.raises(ValueError, match="identity changed"):
        jobs.manage(tmp_path, client, "first", "stop")
    client.remove.assert_not_called()
    info_hash = hashlib.sha1(
        bencodepy.encode(bencodepy.decode(torrent)[b"info"])
    ).hexdigest()
    client.tell_status.return_value.update(dir=str(tmp_path), infoHash=info_hash)
    jobs.manage(tmp_path, client, "first", "limit", "2M")
    client.change_option.assert_called_once_with("first", {"max-upload-limit": "2M"})
    jobs.manage(tmp_path, client, "first", "stop")
    client.remove.assert_called_once_with("first")


def test_traffic_estimates(client):
    traffic = jobs.Traffic()
    client.get_peers.return_value = [{"downloadSpeed": "30"}]
    client.get_servers.return_value = [{"servers": [{"downloadSpeed": "10"}]}]
    traffic.report(client, "gid", {"status": "active", "completedLength": "100"})
    assert (traffic.http, traffic.p2p, traffic.unknown) == (25, 75, 0)
    traffic.report(client, "gid", {"status": "complete", "completedLength": "200"})
    assert (traffic.http, traffic.p2p, traffic.unknown) == (50, 150, 0)
    traffic.report(client, "gid", {"status": "complete", "completedLength": "220"})
    assert traffic.unknown == 20


def test_short_peer_transfer(client):
    traffic = jobs.Traffic()
    client.get_peers.return_value = [{"downloadSpeed": "0"}]
    traffic.report(
        client,
        "gid",
        {"status": "active", "downloadSpeed": "123", "completedLength": "240"},
    )
    assert traffic.p2p == 240


def test_rpc_read_retry_does_not_resubmit(client, torrent, tmp_path):
    client.tell_status.side_effect = [requests.Timeout(), {"status": "complete"}]
    jobs.transfer(client, torrent, [1], tmp_path, cache=tmp_path, repo="org/repo")
    client.add_torrent.assert_called_once()


def test_rpc_config(monkeypatch):
    monkeypatch.setenv("HF_TORRENT_RPC_SECRET", "local-test")
    rpc = jobs.rpc_client("https://aria.example.org", 6801, 15)
    assert (rpc.host, rpc.port, rpc.timeout, rpc.secret) == (
        "https://aria.example.org",
        6801,
        15,
        "local-test",
    )


def test_stop_failed_transfer_only_removes_matching_job(client, torrent, tmp_path):
    client.tell_status.return_value = {"status": "active", "seeder": "true"}
    gid = jobs.transfer(client, torrent, [1], tmp_path, cache=tmp_path, repo="org/repo")
    assert gid == "first"
    info = bencodepy.decode(torrent)[b"info"]
    status = {
        "status": "active",
        "dir": str(tmp_path),
        "infoHash": hashlib.sha1(bencodepy.encode(info)).hexdigest(),
    }
    client.tell_status.return_value = {**status, "dir": "other"}
    with pytest.raises(ValueError, match="identity changed"):
        jobs.stop_failed_transfer(tmp_path, client, gid)
    client.force_remove.assert_not_called()
    client.tell_status.side_effect = [status, status, {**status, "status": "removed"}]
    jobs.stop_failed_transfer(tmp_path, client, gid)
    client.force_remove.assert_called_once_with(gid)
