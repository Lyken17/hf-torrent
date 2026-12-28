import argparse
import os


def run():
    parser = argparse.ArgumentParser()
    parser.add_argument("repo")
    parser.add_argument("--get-torrent", action="store_true")
    parser.add_argument("--hf-models", default="~/.cache/hf-torrent/downloads")
    parser.add_argument("--download-folder", default="hf-torrent-models")
    parser.add_argument("--revision", default="main")
    parser.add_argument("--include", action="append", default=[], metavar="GLOB")
    parser.add_argument("--exclude", action="append", default=[], metavar="GLOB")
    parser.add_argument(
        "--store",
        default=os.getenv("HF_TORRENT_STORE"),
        help="HTTP(S) base URL of a signed torrent store",
    )
    parser.add_argument("--public-key", default=os.getenv("HF_TORRENT_PUBLIC_KEY"))
    parser.add_argument("--rpc-port", type=int, default=6800)
    args = parser.parse_args()
    if not args.store or not args.store.startswith(("http://", "https://")):
        parser.error("Set HF_TORRENT_STORE or pass --store with the signed store URL")
    if not args.public_key:
        parser.error(
            "Set HF_TORRENT_PUBLIC_KEY or pass --public-key (trusted Ed25519 PEM)"
        )
    if args.get_torrent and (args.include or args.exclude):
        parser.error("Select files in your BT client when using --get-torrent")
    from cryptography.exceptions import InvalidSignature
    from requests import RequestException

    from hf_torrent.download import main

    try:
        main(**vars(args))
    except InvalidSignature:
        parser.exit(
            1,
            "Manifest signature verification failed. Check the publisher key and store.\n",
        )
    except (OSError, ValueError, RequestException, RuntimeError) as exc:
        parser.exit(1, f"Download failed: {exc}\n")


if __name__ == "__main__":
    run()
