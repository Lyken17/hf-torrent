import base64
import hashlib
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import bencodepy
import pytest
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

import main_hub
from hf_torrent import download, manifest
from hf_torrent.manifest import (
    check_repo,
    safe_path,
    sha256,
    signed_bytes,
    verify_manifest,
)
from hf_torrent.utils import download_fn


@pytest.fixture
def publisher(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.chdir(tmp_path)
    key = Ed25519PrivateKey.generate()
    Path("key").write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    Path("pub").write_bytes(
        key.public_key().public_bytes(
            serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo
        )
    )
    monkeypatch.setattr(main_hub, "PIECE_SIZE", 4)
    monkeypatch.setattr(manifest, "PIECE_SIZE", 4)
    repo = "org/repo"
    store = tmp_path / "store"
    calls = []

    def publish(commit, contents, *, served=None):
        def fetch(url, start, length, size):
            assert f"/resolve/{commit}/" in url
            name = url.split(commit + "/")[1]
            calls.append((name, start, length))
            data = (served or contents)[name][start : start + length]
            yield data[:1]
            if len(data) > 1:
                yield data[1:]

        siblings = [
            SimpleNamespace(
                rfilename=name, size=len(data), lfs=SimpleNamespace(sha256=sha256(data))
            )
            for name, data in contents.items()
        ]
        api = Mock()
        api.repo_info.return_value = SimpleNamespace(sha=commit, siblings=siblings)
        monkeypatch.setattr(main_hub, "HfApi", lambda: api)
        monkeypatch.setattr(main_hub, "stream", fetch)
        main_hub.main(repo, "key", "main", store)

    def get(url, **kwargs):
        response = Mock()
        response.content = (
            store / url.removeprefix("https://example.org/")
        ).read_bytes()
        return response

    monkeypatch.setattr("requests.get", get)
    return publish, calls, key


def snapshot(rev="main"):
    return download.snapshot(
        "https://example.org", "org/repo", rev, "pub", Path("cache")
    )


def test_incremental_and_pinned_revision(publisher):
    publish, calls, _ = publisher
    sentinel = Path(".cache/huggingface/hub/models--org--repo/snapshots/old/weights")
    sentinel.parent.mkdir(parents=True)
    sentinel.write_bytes(b"keep")
    files = {"a": b"abc", "b": b"123456789", "c": b"end"}
    publish("a" * 40, files)
    old, torrent = snapshot()
    assert snapshot("a" * 40) == ({**old, "revision": "a" * 40}, torrent)
    calls.clear()
    publish("a" * 40, files)
    assert calls == []
    files["a"] = b"xyz"
    publish("b" * 40, files)
    assert calls == [("a", 0, 3), ("b", 0, 1)]
    new, updated = snapshot()
    assert new["commit"] == "b" * 40
    assert snapshot("a" * 40) == ({**old, "revision": "a" * 40}, torrent)
    info = bencodepy.decode(updated)[b"info"]
    assert info[b"name"] == b"b" * 40
    data = b"".join(files.values())
    assert info[b"pieces"] == b"".join(
        hashlib.sha1(data[i : i + 4]).digest() for i in range(0, len(data), 4)
    )
    assert sentinel.read_bytes() == b"keep"


def test_signatures_and_digests(publisher):
    publish, _, key = publisher
    publish("a" * 40, {"a": b"abc"})
    m, torrent = snapshot()
    with pytest.raises(InvalidSignature):
        verify_manifest(
            signed_bytes(m, key),
            Ed25519PrivateKey.generate().public_key(),
            "org/repo",
            "main",
        )
    with pytest.raises(ValueError):
        verify_manifest(signed_bytes(m, key), key.public_key(), "org/repo", "other")
    with pytest.raises(ValueError):
        manifest.verify_torrent(torrent + b"x", m)
    m["files"][0]["path"] = "../outside"
    with pytest.raises(ValueError):
        verify_manifest(signed_bytes(m, key), key.public_key(), "org/repo", "main")
    with pytest.raises(ValueError):
        manifest.verify_torrent(torrent, m)


@pytest.mark.parametrize(
    "repo", ["/root", "../x", "a/..", "a\\b", "a/b/c", "a//b", "C:/foo"]
)
def test_unsafe_repo(repo):
    with pytest.raises(ValueError):
        check_repo(repo)


def test_only_managed_links(tmp_path):
    root, source, cache = [tmp_path / n for n in ("models", "data", "cache")]
    root.mkdir()
    source.mkdir()
    selected = {1: {"path": "file", "size": 4, "sha256": sha256(b"good")}}
    dest = root / "file"
    raw = source / "file"
    raw.write_bytes(b"evil")
    with pytest.raises(ValueError):
        download.link_files(root, source, selected, cache)
    assert not dest.exists()
    raw.write_bytes(b"good")
    dest.write_bytes(b"keep")
    with pytest.raises(FileExistsError):
        download.link_files(root, source, selected, cache)
    assert dest.read_bytes() == b"keep"
    dest.unlink()
    dest.symlink_to(source)
    with pytest.raises(ValueError):
        safe_path(root, "file/nested")
    with pytest.raises(FileExistsError):
        download.link_files(root, source, selected, cache)
    dest.unlink()
    download.link_files(root, source, selected, cache)
    download.link_files(root, source, selected, cache)
    assert dest.read_bytes() == b"good"


def test_filter_same_torrent(publisher, monkeypatch):
    publish, _, _ = publisher
    publish("c" * 40, {"a.json": b"conf", "b.bin": b"skip", "dir/c.json": b"keep"})
    args = ("org/repo", "models", "storage", "https://example.org", "pub")
    download.main(*args, get_torrent=True)
    exported = next(Path.cwd().glob("*.torrent")).read_bytes()
    client = Mock()
    monkeypatch.setattr(download, "rpc_client", lambda *args: client)
    client.tell_status.return_value = {"status": "complete"}

    def add(torrent, uris, options):
        assert base64.b64decode(torrent) == exported
        assert options["select-file"] == "3"
        dest = Path(options["dir"]) / ("c" * 40) / "dir/c.json"
        dest.parent.mkdir(parents=True)
        dest.write_bytes(b"keep")
        return "gid"

    client.add_torrent.side_effect = add
    download.main(*args, include=["*.json"], exclude=["a*"])
    assert [p.name for p in Path("models").rglob("*") if p.is_symlink()] == ["c.json"]
    with pytest.raises(ValueError):
        download.main(*args, include=["*.gguf"])
    download.main(*args, include=["dir/*"])
    client.add_torrent.assert_called_once()


def test_atomic_refresh(tmp_path, monkeypatch):
    path = tmp_path / "manifest"
    path.write_bytes(b"previous")
    response = Mock(content=b"partial")
    monkeypatch.setattr("requests.get", lambda *a, **kw: response)
    verify = Mock(side_effect=ValueError)
    with pytest.raises(ValueError):
        download_fn("url", path, verify, refresh=True)
    assert path.read_bytes() == b"previous"
    assert list(tmp_path.iterdir()) == [path]


def test_shifted_piece_boundaries(publisher):
    publish, calls, _ = publisher
    publish("a" * 40, {"a": b"1234", "b": b"567890123", "z": b""})
    calls.clear()
    publish("b" * 40, {"a": b"ab", "b": b"567890123", "z": b""})
    _, torrent = snapshot()
    data = b"ab567890123"
    assert bencodepy.decode(torrent)[b"info"][b"pieces"] == b"".join(
        hashlib.sha1(data[i : i + 4]).digest() for i in range(0, len(data), 4)
    )
    assert calls == [("a", 0, 2), ("b", 0, 9)]


def test_corrupt_torrent_repaired(publisher):
    publish, _, _ = publisher
    publish("a" * 40, {"a": b"1234"})
    m, torrent = snapshot()
    cached = Path("cache/org/repo") / (m["torrent_sha256"] + ".torrent")
    cached.write_bytes(b"partial")
    assert snapshot()[1] == cached.read_bytes() == torrent


def test_bad_hub_data(monkeypatch):
    monkeypatch.setattr(main_hub, "stream", lambda *args: [b"bad"])
    with pytest.raises(ValueError, match="Hub digest"):
        main_hub.build_pieces(
            [{"blob": sha256(b"abc"), "size": 3, "path": "file"}], lambda f: "url"
        )


def test_stream_checks_range_and_length(monkeypatch):
    from unittest.mock import MagicMock

    response = MagicMock()
    response.__enter__.return_value = response
    response.headers = {}
    response.iter_content.return_value = [b"x"]
    monkeypatch.setattr("requests.get", lambda *a, **kw: response)
    with pytest.raises(ValueError, match="range"):
        list(main_hub.stream("url", 1, 2, 4))
    response.headers["Content-Range"] = "bytes 1-2/4"
    with pytest.raises(ValueError, match="Truncated"):
        list(main_hub.stream("url", 1, 2, 4))


def test_restore_broken_managed_link(tmp_path):
    root = tmp_path / "models"
    cache = tmp_path / "cache"
    storage = tmp_path / "storage"
    selected = {1: {"path": "nested/file", "size": 4, "sha256": sha256(b"good")}}
    for job in ["old", "new"]:
        source = storage / job
        (source / "nested").mkdir(parents=True)
        (source / "nested/file").write_bytes(b"good")
        download.link_files(root, source, selected, cache)
        assert download.missing_files(root, storage, selected, cache) == {}
        if job == "old":
            (source / "nested/file").unlink()
            assert download.missing_files(root, storage, selected, cache) == selected
    assert (root / "nested/file").resolve() == storage / "new/nested/file"


@pytest.mark.parametrize("legacy", [False, True])
@pytest.mark.parametrize("edge", [0, -1])
def test_bad_edge_preserves_published_snapshot(publisher, legacy, edge):
    publish, calls, key = publisher
    # b spans three pieces. The first and last also contain a and c.
    files = {"a": b"abc", "b": b"12345678", "c": b"z"}
    publish("a" * 40, files)
    old, _ = snapshot()
    root = Path("store/org/repo")
    if legacy:
        for f in old["files"]:
            f.pop("edge_sha256", None)
        (root / manifest.ref_path("main")).write_bytes(signed_bytes(old, key))
    else:
        assert old["files"][1]["edge_sha256"] == {
            "0:1": sha256(b"1"),
            "5:3": sha256(b"678"),
        }
    before = {p: p.read_bytes() for p in root.rglob("*") if p.is_file()}
    files["a" if edge == 0 else "c"] = b"xyz" if edge == 0 else b"w"
    wrong = bytearray(files["b"])
    wrong[edge] = ord("X")
    calls.clear()
    with pytest.raises(ValueError, match="digest mismatch"):
        publish("b" * 40, files, served={**files, "b": bytes(wrong)})
    assert before == {p: p.read_bytes() for p in root.rglob("*") if p.is_file()}
    assert snapshot()[0]["commit"] == "a" * 40
    expected = (0, 8) if legacy else ((0, 1) if edge == 0 else (5, 3))
    assert ("b", *expected) in calls

    publish("b" * 40, files)
    current, data = snapshot()
    assert current["commit"] == "b" * 40
    full = b"".join(files.values())
    assert bencodepy.decode(data)[b"info"][b"pieces"] == b"".join(
        hashlib.sha1(full[i : i + 4]).digest() for i in range(0, len(full), 4)
    )


def test_stop_failure_retains_digest_error_and_gid(publisher, monkeypatch):
    publish, _, _ = publisher
    publish("a" * 40, {"model": b"good"})
    client = Mock()
    monkeypatch.setattr(download, "rpc_client", lambda *args: client)

    def transfer(client, torrent, selected, folder, **kwargs):
        target = folder / ("a" * 40)
        target.mkdir()
        (target / "model").write_bytes(b"oops")
        return "1234567890abcdef"

    monkeypatch.setattr(download, "transfer", transfer)
    with pytest.raises(
        RuntimeError, match="Model digest mismatch.*--seed-stop 1234567890abcdef"
    ):
        download.main("org/repo", "models", "storage", "https://example.org", "pub")
    assert not Path("models").exists()
    client.force_remove.assert_not_called()
