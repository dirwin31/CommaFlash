"""Download and verify stock AGNOS in memory. No installation, staging or reboot."""

import argparse
import io
import json
import lzma
import re
import sys
import urllib.request
from dataclasses import dataclass
from http.client import HTTPException
from pathlib import Path
from urllib.parse import urlsplit

from .release import (
    C3_INCOMPATIBLE_ABL, CHUNK, MAX_ARTIFACT, MAX_DESCRIPTOR, MODELS, PARTITIONS, HTTPSRedirect,
    bounded_size, digest, https, require, unique_object, verify_image_stream,
)

MODEL_FILE = Path("/sys/firmware/devicetree/base/model")
REPO = "StarPilotHQ/StarPilot"
HARDWARE = "openpilot/common/hardware/comma"
ERRORS = (OSError, HTTPException, ValueError, EOFError, lzma.LZMAError)


@dataclass(frozen=True)
class StockImage:
    name: str
    urls: tuple[str, ...]
    sparse: bool
    decoded_sha256: str
    raw_size: int
    raw_sha256: str


def parse_manifest(data):
    entries = json.loads(data, object_pairs_hook=unique_object)
    require(isinstance(entries, list) and len(entries) == len(PARTITIONS)
            and all(isinstance(row, dict) and row.get("name") in PARTITIONS for row in entries),
            "Incomplete AGNOS manifest")
    records = {row["name"]: row for row in entries}
    require(set(records) == set(PARTITIONS), "Duplicate AGNOS image")
    result = {}
    for name in PARTITIONS:
        row = records[name]
        mirrors = row.get("fallback_urls", [])
        require(row.get("has_ab") is True and type(row.get("sparse")) is bool
                and bounded_size(row.get("size")) and digest(row.get("hash")) and digest(row.get("hash_raw"))
                and isinstance(mirrors, list) and len(mirrors) < 8 and all(map(https, [row.get("url"), *mirrors])),
                f"Invalid AGNOS image metadata for {name}")
        urls = tuple(url.replace("https://www.dropbox.com/", "https://dl.dropboxusercontent.com/", 1)
                     if url.startswith("https://www.dropbox.com/") else url for url in [row["url"], *mirrors])
        result[name] = StockImage(name, urls, row["sparse"], row["hash"], row["size"], row["hash_raw"])
    return result


def resolve(opener, channel, model):
    def read(url):
        with opener.open(url, timeout=30) as response:
            data = response.read(MAX_DESCRIPTOR + 1)
        require(len(data) <= MAX_DESCRIPTOR, "Release metadata exceeds size limit")
        return data

    require(channel in ("stable", "testing") and model in MODELS, "Unknown release or model")
    commit = json.loads(read(f"https://api.github.com/repos/{REPO}/commits/{channel}"))
    revision = commit.get("sha") if isinstance(commit, dict) else None
    require(isinstance(revision, str) and re.fullmatch("[a-f0-9]{40}", revision), "Invalid StarPilot revision")
    base = f"https://raw.githubusercontent.com/{REPO}/{revision}"
    env = read(f"{base}/launch_env.sh").decode()
    version = re.search(r"""^\s*export AGNOS_VERSION=["']?(\d+(?:\.\d+)+)["']?\s*$""", env, re.M)
    require(version, "Missing AGNOS version")
    main = parse_manifest(read(f"{base}/{HARDWARE}/agnos.json"))
    c3 = parse_manifest(read(f"{base}/{HARDWARE}/agnos-c3.json"))
    require(c3["abl"].raw_sha256 not in (main["abl"].raw_sha256, C3_INCOMPATIBLE_ABL),
            "Incompatible bootloader manifests")
    return revision, version[1], c3 if MODELS[model] == "c3" else main


class XZStream(io.RawIOBase):
    """Bound input size, decoder memory and output per read. Require one complete XZ stream."""

    def __init__(self, response, limit, progress):
        self.response, self.limit, self.progress = response, limit, progress
        self.decoder = lzma.LZMADecompressor(format=lzma.FORMAT_XZ, memlimit=128 * CHUNK)
        self.count = 0

    def readable(self):
        return True

    def readinto(self, buffer):
        while not self.decoder.eof:
            block = b""
            if self.decoder.needs_input:
                block = self.response.read(128 * 1024)
                require(block, "Truncated XZ stream")
                self.count += len(block)
                require(self.count <= self.limit, "Compressed image exceeds download limit")
                self.progress(self.count)
            piece = self.decoder.decompress(block, max_length=len(buffer))
            if piece:
                buffer[:len(piece)] = piece
                return len(piece)
        require(not self.decoder.unused_data and not self.response.read(1), "Trailing XZ data")
        return 0


def check_image(opener, image, log, output=None):
    errors = []
    for url in image.urls:
        host = urlsplit(url).hostname
        log(f"  Downloading from {host}")
        try:
            with opener.open(url, timeout=60) as response:
                length = response.headers.get("Content-Length")
                limit = min(MAX_ARTIFACT, 2 * image.raw_size + CHUNK)
                if length is not None:
                    length = int(length)
                    require(0 < length <= limit, "Unexpected compressed image size")
                milestone = 16 * CHUNK

                def progress(count):
                    nonlocal milestone
                    if count >= milestone:
                        log(f"  Received {count // CHUNK} MiB")
                        milestone += 16 * CHUNK

                stream = XZStream(response, limit, progress)
                with io.BufferedReader(stream) as source:
                    if output is not None:
                        output.seek(0)
                        output.truncate()
                    verify_image_stream(source, image, None if output is None else output.write)
                require(length is None or length == stream.count, "HTTP size mismatch")
                return stream.count
        except ERRORS as error:
            errors.append(f"{host}: {error}")
            log(f"  Failed on {host}: {error}")
    raise ValueError(f"{image.name} failed on every source: " + " | ".join(errors))


def check(opener, channel, model, log):
    revision, version, images = resolve(opener, channel, model)
    log(f"{model} | {channel} | AGNOS {version} | StarPilot {revision}")
    total = 0
    for index, image in enumerate(images.values(), 1):
        log(f"[{index}/{len(images)}] {image.name}")
        total += check_image(opener, image, log)
        log(f"  PASS  {image.raw_size:,} raw bytes  SHA-256 {image.raw_sha256}")
    log(f"PASS  All {len(images)} images verified. {total:,} compressed bytes verified. No images saved or flashed.")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--channel", choices=("stable", "testing"), default="stable")
    parser.add_argument("--model", choices=MODELS, help="For simulation when no device tree is available")
    args = parser.parse_args()
    try:
        model = MODEL_FILE.read_text().rstrip("\0\n") if MODEL_FILE.exists() else args.model
        require(model in MODELS and args.model in (None, model), "Unsupported, missing or mismatched comma model")
        opener = urllib.request.build_opener(HTTPSRedirect())
        check(opener, args.channel, model, lambda line: print(line, flush=True))
    except ERRORS as error:
        parser.exit(1, f"Verification failed: {error}\n")
    except KeyboardInterrupt:
        sys.exit(130)


if __name__ == "__main__":
    main()
