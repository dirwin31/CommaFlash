"""Verify a signed Ground Control release and prepare its files."""

import argparse
import stat
from pathlib import Path

from .release import MAX_DESCRIPTOR, MODELS, require, stage_release, verify_descriptor


def read_bounded(path, limit):
    with path.open("rb") as source:
        return source.read(limit + 1)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("descriptor", type=Path)
    parser.add_argument("signature", type=Path)
    parser.add_argument("stage", type=Path, help="private working directory, created if absent")
    parser.add_argument("--public-key", required=True, type=Path)
    parser.add_argument("--channel", required=True, choices=("stable", "testing"))
    parser.add_argument("--model", required=True, choices=MODELS)
    args = parser.parse_args()
    try:
        release = verify_descriptor(
            read_bounded(args.descriptor, MAX_DESCRIPTOR), read_bounded(args.signature, 64),
            args.public_key, args.channel, args.model,
        )
        args.stage.mkdir(mode=0o700, exist_ok=True)
        require(not args.stage.is_symlink() and stat.S_IMODE(args.stage.stat().st_mode) == 0o700,
                "Staging directory must be a private directory with mode 0700")
        stage_release(args.stage, release, lambda name, done, total: print(f"{name} {done}/{total}", flush=True))
        print(f"Prepared {release.revision} with AGNOS {release.agnos_version}")
    except (OSError, ValueError, KeyError, TypeError) as error:
        parser.exit(1, f"{error}\n")


if __name__ == "__main__":
    main()
