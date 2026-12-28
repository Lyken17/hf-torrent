# HF-Torrent

HF-Torrent distributes public Hugging Face models and datasets over BitTorrent and HTTP WebSeeds. The CLI and other BT clients use the same multi-file torrent for each published snapshot.

**Migration:** This version requires a signed store and a trusted publisher key. Legacy unsigned `_hf_torrent.json` indexes and UUID torrents must be republished. There is no bundled trust key. Publishing a new store does not update the old public mirrors.

## Download

Install from the checkout with `python -m pip install .`. Get the publisher's Ed25519 public PEM from a trusted channel and set the HTTP(S) base URL of their store. Use the publisher's actual values in place of these examples.

```bash
export HF_TORRENT_STORE=https://example.org/hf-torrent-store
export HF_TORRENT_PUBLIC_KEY="$HOME/.config/hf-torrent/publisher.pem"
hf-torrent --get-torrent hf-internal-testing/tiny-random-bert
```

This writes the verified torrent in the current directory without overwriting a different file. Select files in your BT client. An external client checks torrent pieces, while the HF-Torrent download command also verifies each selected file's signed SHA-256 before creating model links. aria2 can upload pieces during the download and verification. If verification fails, the CLI checks job ownership and stops the matching task. If it cannot confirm removal, it reports the GID and recovery commands.

### Download and seed with aria2c

Install [aria2c](https://aria2.github.io/). Set the same random secret in both terminals. For example, generate it once with `openssl rand -hex 32` and paste it at each Bash prompt.

```bash
read -rsp 'aria2 RPC secret: ' HF_TORRENT_RPC_SECRET
export HF_TORRENT_RPC_SECRET
```

In the first terminal start a local daemon. Keep its RPC interface private. The command-line secret may be visible to local process monitors, so use a private aria2 configuration file on shared hosts.

```bash
aria2c --enable-rpc --rpc-listen-all=false \
    --rpc-secret="${HF_TORRENT_RPC_SECRET:?set the RPC secret}" \
    --rpc-max-request-size=32M --max-upload-limit=4M \
    --bt-detach-seed-only=true --seed-ratio=10.0
```

In the second terminal set the store, public key and secret as above, then run:

```bash
hf-torrent hf-internal-testing/tiny-random-bert --revision main \
    --include '*.json' --exclude 'tokenizer*' --seed --upload-limit 4M
```

- Repeat each option for multiple case-sensitive globs. Patterns match repository-relative paths including slashes. Exclusions win. Without filters the CLI requests all files. Shared pieces can transfer adjacent bytes from unselected files.
- `--revision` accepts a published branch, tag or full commit. The client refreshes the signed reference on every run. Pin a trusted full commit for reproducibility, since an older valid signature on a moving branch can be replayed.
- `--rpc-port` defaults to 6800 on 127.0.0.1. The aria2 daemon may keep seeding after verification. Stop the previous job before requesting a different selection of the same active torrent if aria2 reports a duplicate.
- Data lives in isolated transfer directories under `--download-folder` (default `hf-torrent-models`). Keep that directory while using the links under `--hf-models/<repo>/<commit>` (default base `~/.cache/hf-torrent/downloads`). Subsequent selections add links to that snapshot. Existing verified links are reused. Ownership records live in `~/.cache/hf-torrent/state`. Missing records cause existing links to be protected as user files.
- Use directories controlled by your account. Failed transfers may leave data in their isolated folders. Check the daemon and links before removing any such folders.

### Monitor and control a seed

The CLI waits for the selected files, prints the aria2 GID and returns. With `--seed`, aria2 continues uploading in the background with no ratio cutoff while the daemon runs. A daemon time limit can still end seeding. Use the GID printed above in the same account and with the same RPC endpoint.

```bash
read -rp 'aria2 GID: ' GID
hf-torrent --seed-status "$GID"
hf-torrent --seed-limit "$GID" --upload-limit 1M
hf-torrent --seed-status "$GID"
hf-torrent --seed-stop "$GID"
```

The limit applies to one job. Use bytes per second, a `K` or `M` suffix, or `0` for unlimited. Stopping removes that task from aria2 and retains the data. Repeat the original `--seed` command to start again using the verified files. Each seed must come from one transfer directory. For files downloaded in separate selections, repeat the filters for the selection you want to seed.

Management checks the local job record, RPC endpoint, GID, directory and torrent info hash. The client never sweeps another application's failed jobs. A daemon restart can discard GIDs.

During downloads, `down` is the current byte rate and `peers` counts connected BT peers. HTTP and P2P byte totals are estimates based on the server and peer speeds sampled as progress changes. Unsampled progress, including local verification and very short transfers, can appear as `unknown`. Counters restart for each attempt and are unsuitable for billing.

### Configure endpoints and retries

| Option | Environment or default | Purpose |
| --- | --- | --- |
| `--store` | `HF_TORRENT_STORE` | Signed metadata base URL |
| `--public-key` | `HF_TORRENT_PUBLIC_KEY` | Trusted Ed25519 public PEM path |
| `--webseed` | `HF_TORRENT_WEBSEEDS` | Repeat the option or separate HTTP(S) base URLs with spaces. Defaults to the signed torrent's mirrors. |
| `--rpc-host` | `HF_TORRENT_RPC_HOST` | Defaults to `http://127.0.0.1`. Supply the scheme and host without a port. |
| `--rpc-port` | `HF_TORRENT_RPC_PORT` | Defaults to 6800 |
| `--timeout` | 30 seconds | Metadata, RPC and aria2 network timeout (1–600) |
| `--idle-timeout` | 600 seconds | Cancel the submitted GID after this long without progress |
| `--retries` | 2 | Extra attempts for transient metadata errors, RPC status reads and stalled or transiently failed transfers (0–10) |

Command-line values take precedence. Keep RPC local or use a trusted HTTPS endpoint with the same absolute filesystem paths. Set `HF_TORRENT_RPC_SECRET` as shown above. If an RPC submission fails without a response, inspect the daemon before retrying to avoid duplicate jobs.

An explicit WebSeed override changes the URL list after signature and torrent checks. The info hash and signed file hashes stay the same. Each mirror must serve `<base>/<repo>/resolve/<commit>/<file>` and honor HTTP byte ranges. The Python metadata server below is only for signed references and torrent files. Export a customized torrent in a fresh directory to avoid a filename conflict with the original.

## Publish a signed store

Use only public repositories you have permission to redistribute. The public tracker, peers and WebSeeds can see download activity. The creator streams public files without authentication. Keep the private PEM outside the repository and store. Generate a key once per publisher.

```bash
python -m pip install -r requirements.txt
mkdir -p "$HOME/.config/hf-torrent"
export HF_TORRENT_SIGNING_KEY="$HOME/.config/hf-torrent/signing.pem"
# Run the next two commands once, without overwriting an existing key.
openssl genpkey -algorithm ED25519 -out "$HF_TORRENT_SIGNING_KEY"
openssl pkey -in "$HF_TORRENT_SIGNING_KEY" -pubout -out "$HOME/.config/hf-torrent/publisher.pem"

python generate_popular_torrents.py -r hf-internal-testing/tiny-random-bert --revision main
python -m http.server 8000 --bind 127.0.0.1 --directory hf-torrent-store
```

For a local test, use `HF_TORRENT_STORE=http://127.0.0.1:8000` and the public key above. For distribution, serve the contents of `--store` (default `hf-torrent-store`) and distribute the public key independently. Upload the digest-named torrents before the signed references in `refs/`. Retain older torrents and commit references for pinned clients.

Use `-r datasets/ORG/NAME` for datasets or `-r list.yaml` for a YAML `repos` list. Omitting `-r` processes the configured popular lists. Batch creation can use substantial bandwidth. It never deletes or populates the Hugging Face model cache.

The creator resolves the revision once. The torrent root is that commit, so WebSeeds request `resolve/<commit>/<file>`. The first run streams each blob once, checks its Hub Git or LFS identity and computes file SHA-256 and 4 MiB torrent pieces together. Later runs reuse signed hashes for identical file slices. For files that span multiple pieces, the creator signs SHA-256 digests of partial first and last slices. When rebuilding a shared piece it checks the exact byte range against the previous signed digest. If an older manifest or changed alignment lacks that digest, the creator reads and verifies the entire affected file. A mismatch aborts publication before either reference is updated. Shifting piece boundaries can require re-reading later data. Memory scales with metadata and a small number of pieces. No full snapshot is stored locally.

## Tests

After installing the creator dependencies, run `python -m pip install pytest` and `python -m pytest -q`. CI runs on Python 3.10 and 3.12. Tests use local fixtures without a Hub account. When aria2c is installed, the integration test starts its own loopback daemon and HTTP store, downloads a signed fixture and exercises the seed controls.
