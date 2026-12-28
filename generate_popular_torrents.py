import argparse
import os
import sys
from pathlib import Path

import yaml

from main_hub import main


def read_list(path, key="repos"):
    return yaml.safe_load(Path(path).read_text())[key]


if __name__ == "__main__":
    parser = argparse.ArgumentParser(prog="HF-Torrent creator")
    parser.add_argument("-r", "--repo", help="Repository name or YAML list")
    parser.add_argument("--revision", default="main")
    parser.add_argument("--signing-key", default=os.getenv("HF_TORRENT_SIGNING_KEY"))
    parser.add_argument("--store", default="hf-torrent-store")
    args = parser.parse_args()
    if not args.signing_key:
        parser.error("Set HF_TORRENT_SIGNING_KEY or pass --signing-key")
    if args.repo:
        repos = read_list(args.repo) if args.repo.endswith(".yaml") else [args.repo]
    else:
        repos = sorted(
            set(read_list("configs/popular-models.yaml"))
            .union(read_list("configs/popular-repos-crawled.yaml"))
            .difference(read_list("configs/skipped-repos.yaml", "repo"))
        )
    failures = []
    for repo in repos:
        try:
            main(repo, args.signing_key, args.revision, args.store)
        except Exception as error:
            if len(repos) == 1:
                raise
            failures.append(repo)
            print(f"{repo}: {error}", file=sys.stderr)
    if failures:
        sys.exit(f"Failed to publish {len(failures)} repositories")
