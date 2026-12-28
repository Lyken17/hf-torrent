import argparse
import os
import re


def positive(value):
    number = int(value)
    if not 1 <= number <= 600:
        raise argparse.ArgumentTypeError("Expected 1–600 seconds")
    return number


def run():
    parser = argparse.ArgumentParser()
    parser.add_argument("repo", nargs="?")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--get-torrent", action="store_true")
    mode.add_argument(
        "--seed",
        action="store_true",
        help="Download or reuse files and seed indefinitely",
    )
    for action in ("status", "stop", "limit"):
        mode.add_argument(f"--seed-{action}", metavar="GID")
    parser.add_argument(
        "--upload-limit", metavar="RATE", help="Bytes/s or K/M suffix, 0 for unlimited"
    )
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
    parser.add_argument("--webseed", action="append", metavar="BASE_URL")
    parser.add_argument(
        "--rpc-host", default=os.getenv("HF_TORRENT_RPC_HOST", "http://127.0.0.1")
    )
    parser.add_argument(
        "--rpc-port", type=int, default=os.getenv("HF_TORRENT_RPC_PORT", "6800")
    )
    parser.add_argument(
        "--timeout",
        type=positive,
        default=30,
        help="HTTP/RPC request timeout in seconds",
    )
    parser.add_argument(
        "--idle-timeout",
        type=int,
        default=600,
        help="Seconds without download progress",
    )
    parser.add_argument("--retries", type=int, default=2)
    args = parser.parse_args()
    if (
        not 1 <= args.rpc_port <= 65535
        or args.idle_timeout < 1
        or not 0 <= args.retries <= 10
    ):
        parser.error("Invalid port, idle timeout or retry count (0–10)")
    if args.upload_limit and not re.fullmatch("[0-9]+[KM]?", args.upload_limit):
        parser.error("Invalid upload limit. Use bytes/s or K/M suffix")
    if args.seed_limit and not args.upload_limit:
        parser.error("--seed-limit requires --upload-limit")
    if args.get_torrent and (args.include or args.exclude or args.upload_limit):
        parser.error(
            "Select files and upload limits in your BT client when using --get-torrent"
        )
    from aria2p import ClientException
    from cryptography.exceptions import InvalidSignature

    from hf_torrent.download import main
    from hf_torrent.jobs import manage, rpc_client
    from hf_torrent.utils import state_dir

    try:
        for action in ("status", "stop", "limit"):
            gid = vars(args).pop(f"seed_{action}")
            if gid is not None:
                if args.repo or not re.fullmatch("[a-fA-F0-9]{16}", gid):
                    parser.error("Pass a 16-digit hexadecimal GID without a repository")
                client = rpc_client(args.rpc_host, args.rpc_port, args.timeout)
                return manage(state_dir(), client, gid, action, args.upload_limit)
        if not args.repo:
            parser.error("A repository is required")
        if not args.store or not args.store.startswith(("http://", "https://")):
            parser.error(
                "Set HF_TORRENT_STORE or pass --store with the signed store URL"
            )
        if not args.public_key:
            parser.error(
                "Set HF_TORRENT_PUBLIC_KEY or pass --public-key (trusted Ed25519 PEM)"
            )
        if not args.webseed:
            args.webseed = os.getenv("HF_TORRENT_WEBSEEDS", "").split()
        main(**vars(args))
    except InvalidSignature:
        parser.exit(
            1,
            "Manifest signature verification failed. Check the publisher key and store.\n",
        )
    except (OSError, ValueError, RuntimeError, ClientException) as exc:
        parser.exit(1, f"HF-Torrent failed: {exc}\n")


if __name__ == "__main__":
    run()
