"""Export verified candidates for a separate Ground Control bench HTTPS site."""

import argparse
import json
import shutil
import subprocess
import tempfile
from pathlib import Path
from urllib.parse import urlsplit

from .deploy import collect, signed_factory_installer, verify_checkout_installer, verify_recovery_prerequisites
from .release import file_matches, require


def copy_asset(asset, path):
    path.parent.mkdir(parents=True, exist_ok=True)
    if not path.exists():
        shutil.copyfile(asset.path, path)
    require(file_matches(path, asset.size, asset.sha256), f"Bench export asset differs from the signed release: {path.name}")


def export(output, candidates, public_key, base):
    """Write a complete document root without contacting the production publisher."""
    require(candidates and candidates.keys() <= {"stable", "testing"}, "Select Stable, Testing, or both")
    require(not output.exists() and not output.is_symlink(), "Choose a new bench export directory")
    base = base.rstrip("/")
    require(urlsplit(base).path == "/ground-control", "Use /ground-control at the root of the bench hostname")
    publications = {channel: collect(directory, public_key, channel, base) for channel, directory in candidates.items()}
    for publication in publications.values():
        verify_checkout_installer(publication)
        if publication.recovery:
            verify_recovery_prerequisites(publication)

    with tempfile.TemporaryDirectory(dir=output.parent, prefix="ground-control-bench-") as work:
        site = Path(work) / "site"
        root = site / "ground-control"
        channels = root / "channels"
        channels.mkdir(parents=True)
        for channel, publication in publications.items():
            revision = root / publication.revision / publication.descriptor
            for tag, assets in publication.releases.items():
                for asset in assets:
                    directory = revision if tag.startswith("gc-release-") else root / "files" / asset.sha256
                    copy_asset(asset, directory / asset.name)

            installer = signed_factory_installer(publication)
            copy_asset(installer, revision / "installer")
            if channel == "stable":
                copy_asset(installer, root / "installer")
            (channels / f"{channel}.json").write_text(json.dumps(publication.pointer, sort_keys=True) + "\n")
        site.rename(output)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path, help="new document root for a bench-only HTTPS site")
    parser.add_argument("--stable", type=Path, help="signed Stable candidate directory")
    parser.add_argument("--testing", type=Path, help="signed Testing candidate directory")
    parser.add_argument("--public-key", type=Path, required=True, help="public release key used for the bench builds")
    parser.add_argument("--base", required=True, help="bench HTTPS release endpoint embedded in the candidate")
    args = parser.parse_args()
    candidates = {channel: path for channel, path in (("stable", args.stable), ("testing", args.testing)) if path is not None}
    try:
        export(args.output, candidates, args.public_key, args.base)
    except (OSError, ValueError, KeyError, TypeError, AttributeError, subprocess.SubprocessError) as error:
        parser.exit(1, f"{error}\n")
    print(args.output)


if __name__ == "__main__":
    main()
