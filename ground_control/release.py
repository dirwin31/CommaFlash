"""Validate and stage Ground Control releases on AGNOS and on build hosts."""

import fcntl
import hashlib
import importlib.resources
import json
import lzma
import os
import re
import ssl
import stat
import struct
import subprocess
import sys
import tempfile
import urllib.request
from dataclasses import dataclass, field
from http.client import IncompleteRead
from pathlib import Path
from urllib.parse import urlsplit

MODELS = {"comma tici": "c3", "comma tizi": "main", "comma mici": "main"}
PARTITIONS = ("xbl", "xbl_config", "abl", "aop", "devcfg", "boot", "system")
C3_INCOMPATIBLE_ABL = "29fd7ed1c012e599420764840f9f11286d34dbff4adaf102a447f06d8c5e0b35"
CHUNK = 1024 * 1024
MAX_DESCRIPTOR = 64 * 1024
MAX_ARTIFACT = 16 * 1024**3
VERSION = 2


def require(condition, message):
    if not condition:
        raise ValueError(message)


def https(url):
    return (
        type(url) is str and url.isascii() and not any(c.isspace() for c in url)
        and urlsplit(url).scheme == "https" and bool(urlsplit(url).hostname)
        and urlsplit(url).username is None and not urlsplit(url).fragment
    )


def digest(value):
    return type(value) is str and re.fullmatch(r"[a-f0-9]{64}", value) is not None


def bounded_size(value):
    return type(value) is int and 0 < value <= MAX_ARTIFACT


@dataclass(frozen=True)
class Artifact:
    urls: tuple[str, ...]
    size: int
    sha256: str

    @classmethod
    def parse(cls, value):
        urls = value.get("urls")
        size = value.get("size")
        sha256 = value.get("sha256")
        require(type(urls) is list and 1 <= len(urls) <= 8 and all(map(https, urls)), "Invalid artifact URLs")
        require(bounded_size(size) and digest(sha256), "Invalid artifact size or digest")
        return cls(tuple(urls), size, sha256)


@dataclass(frozen=True)
class Image:
    name: str
    artifact: Artifact
    sparse: bool
    decoded_sha256: str
    raw_size: int
    raw_sha256: str

    @classmethod
    def parse(cls, name, value):
        sparse = value.get("sparse")
        decoded_sha256 = value.get("decoded_sha256")
        raw_size = value.get("raw_size")
        raw_sha256 = value.get("raw_sha256")
        require(type(sparse) is bool and bounded_size(raw_size), f"Invalid {name} image layout")
        require(digest(decoded_sha256) and digest(raw_sha256), f"Invalid {name} image digest")
        return cls(name, Artifact.parse(value), sparse, decoded_sha256, raw_size, raw_sha256)


@dataclass(frozen=True)
class Release:
    descriptor_sha256: str
    channel: str
    revision: str
    agnos_version: str
    checkout: Artifact
    checkout_bytes: int
    checkout_entries: int
    images: tuple[Image, ...]
    recovery: bool = False
    trial_protocol: int = 0
    checkout_shallow: tuple[str, ...] = ()
    model: str = field(kw_only=True)


def unique_object(pairs):
    result = dict(pairs)
    require(len(result) == len(pairs), "Duplicate descriptor field")
    return result


def verify_descriptor(descriptor, signature, public_key, channel, model):
    """Verify a detached Ed25519 signature over the exact descriptor bytes."""
    require(len(descriptor) <= MAX_DESCRIPTOR and len(signature) == 64, "Invalid signed descriptor size")
    with tempfile.TemporaryDirectory() as directory:
        payload = Path(directory, "release.json")
        sig = Path(directory, "release.sig")
        payload.write_bytes(descriptor)
        sig.write_bytes(signature)
        result = subprocess.run(
            ["openssl", "pkeyutl", "-verify", "-rawin", "-pubin", "-inkey", public_key,
             "-in", payload, "-sigfile", sig],
            capture_output=True, check=False,
        )
        require(result.returncode == 0, "Release signature verification failed")
    return parse_descriptor(descriptor, channel, model)


def parse_descriptor(descriptor, channel, model):
    require(model in MODELS, "Unsupported comma model")
    value = json.loads(descriptor, object_pairs_hook=unique_object)
    require(type(value["schema"]) is int and value["schema"] == 1 and type(value["minimum_installer"]) is int
            and 1 <= value["minimum_installer"] <= VERSION, "Unsupported descriptor or installer version")
    require(channel in ("stable", "testing") and value["channel"] == channel, "Release channel mismatch")
    require(re.fullmatch(r"[a-f0-9]{40}", value["revision"]), "Invalid StarPilot revision")
    require(re.fullmatch(r"[0-9]+(\.[0-9]+)+", value["agnos_version"]), "Invalid AGNOS version")
    recovery = value.get("recovery", False)
    trial_protocol = value.get("trial_protocol", 0)
    require(type(trial_protocol) is int and trial_protocol in (0, 1), "Unsupported StarPilot trial protocol")
    require(type(recovery) is bool and (not recovery or value["minimum_installer"] >= 2),
            "Invalid recovery boot capability")
    checkout = Artifact.parse(value["checkout"])
    shallow = value["checkout"].get("shallow", [value["revision"]])
    require(type(shallow) is list and 1 <= len(shallow) <= 64 and all(
        type(commit) is str and re.fullmatch(r"[a-f0-9]{40}", commit) for commit in shallow
    ) and len(set(shallow)) == len(shallow), "Invalid offline checkout ancestry")
    require(shallow == [value["revision"]] or value["minimum_installer"] >= 2,
            "Offline checkout ancestry requires installer version 2")
    checkout_bytes = value["checkout"]["expanded_size"]
    checkout_entries = value["checkout"]["entries"]
    require(bounded_size(checkout_bytes) and type(checkout_entries) is int and 1 <= checkout_entries <= 1_000_000,
            "Invalid expanded checkout size or entry count")
    families = value["images"]
    require(set(families) == set(MODELS.values()), "Incomplete release hardware coverage")
    parsed = {}
    for family, entries in families.items():
        require(set(entries) == set(PARTITIONS), f"Incomplete {family} AGNOS manifest")
        parsed[family] = tuple(Image.parse(name, entries[name]) for name in PARTITIONS)
        if recovery:
            require(not entries["boot"]["sparse"] and entries["boot"]["raw_size"] <= 64 * 1024**2,
                    "Invalid recovery boot image")
    c3_abl = parsed["c3"][2].raw_sha256
    require(c3_abl not in (C3_INCOMPATIBLE_ABL, parsed["main"][2].raw_sha256), "Incompatible comma 3 boot chain")
    return Release(hashlib.sha256(descriptor).hexdigest(), channel, value["revision"],
                   value["agnos_version"], checkout, checkout_bytes, checkout_entries, parsed[MODELS[model]],
                   recovery, trial_protocol, tuple(shallow), model=model)


class HTTPSRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        require(https(newurl), "Artifact redirect must use HTTPS")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


class BenchHTTPS(urllib.request.HTTPSHandler):
    """Trust the bundled leaf only at the configured bench address."""

    def __init__(self, host, certificate):
        super().__init__()
        self.host = host
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        context.load_verify_locations(cadata=certificate)
        self.bench = urllib.request.HTTPSHandler(context=context)

    def https_open(self, request):
        if request.host == self.host:
            return self.bench.https_open(request)
        return super().https_open(request)


def release_opener():
    config = importlib.resources.files("ground_control") / "bench-tls.json"
    handlers = [HTTPSRedirect()]
    if config.is_file():
        settings = json.loads(config.read_bytes())
        handlers.append(BenchHTTPS(settings["host"], settings["certificate"]))
    return urllib.request.build_opener(*handlers)


def fetch_release(base_url, public_key, channel, model):
    """Resolve the channel once and fetch its immutable signed descriptor."""
    require(channel in ("stable", "testing"), "Unsupported release channel")
    require(https(base_url) and "?" not in base_url, "Release base must be an HTTPS directory")
    base = base_url.rstrip("/")
    opener = release_opener()

    def read(url, limit):
        with opener.open(url, timeout=30) as response:
            data = response.read(limit + 1)
        require(len(data) <= limit, "Release metadata exceeds its size limit")
        return data

    pointer = json.loads(read(f"{base}/channels/{channel}.json", 4096), object_pairs_hook=unique_object)
    revision, sha256 = pointer["revision"], pointer["descriptor_sha256"]
    require(type(revision) is str and re.fullmatch(r"[a-f0-9]{40}", revision) and digest(sha256),
            "Invalid channel pointer")
    path = f"{base}/{revision}/{sha256}"
    descriptor = read(f"{path}/release.json", MAX_DESCRIPTOR)
    signature = read(f"{path}/release.sig", 64)
    require(hashlib.sha256(descriptor).hexdigest() == sha256, "Channel descriptor digest mismatch")
    release = verify_descriptor(descriptor, signature, public_key, channel, model)
    require(release.revision == revision, "Release revision differs from the selected channel pointer")
    return release, descriptor, signature


def remaining_images(directory, release):
    return [image for image in release.images if not file_matches(directory / image.name, image.raw_size, image.raw_sha256)]


def check_space(directory, release, pending=None, *, checkout_prepared=False, pack_verified=False, cached_image=None):
    pending = remaining_images(directory, release) if pending is None else pending
    images = sum(image.raw_size for image in pending)
    scratch = max((image.artifact.size for image in pending if image is not cached_image), default=0)
    checkout = 0
    if not checkout_prepared:
        pack_space = release.checkout.size if pack_verified else 2 * release.checkout.size
        checkout = pack_space + release.checkout_bytes + release.checkout_entries * 4096
    headroom = 128 * CHUNK
    stats = os.statvfs(directory)
    require(stats.f_bavail * stats.f_frsize >= images + scratch + checkout + headroom,
            "Insufficient free storage to stage the complete release")
    require(stats.f_favail >= release.checkout_entries + 128, "Insufficient free inodes to stage the complete release")


def file_matches(path, size, sha256):
    if path.is_symlink() or not path.is_file() or path.stat().st_size != size:
        return False
    with path.open("rb") as source:
        return hashlib.file_digest(source, "sha256").hexdigest() == sha256


def atomic_file(path, write):
    with tempfile.NamedTemporaryFile(dir=path.parent, prefix=f".{path.name}-", delete=False) as tmp:
        try:
            write(tmp)
            tmp.flush()
            os.fsync(tmp.fileno())
            os.replace(tmp.name, path)
            directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
        finally:
            Path(tmp.name).unlink(missing_ok=True)


def transfer_verified(opener, url, artifact, write=lambda _: None, progress=lambda *_: None):
    """Stream a response while enforcing its declared byte count and digest."""
    count = 0
    hasher = hashlib.sha256()
    with opener.open(url, timeout=30) as response:
        while block := response.read(CHUNK):
            count += len(block)
            require(count <= artifact.size, "Artifact exceeds declared size")
            hasher.update(block)
            write(block)
            progress(count, artifact.size)
    require(count == artifact.size and hasher.hexdigest() == artifact.sha256, "Artifact checksum or size mismatch")


def download(artifact, path, progress=lambda *_: None):
    if file_matches(path, artifact.size, artifact.sha256):
        return
    opener = release_opener()
    errors = []
    for url in artifact.urls:
        try:
            atomic_file(path, lambda target: transfer_verified(opener, url, artifact, target.write, progress))
            return
        except (urllib.error.URLError, TimeoutError, IncompleteRead, ValueError) as error:
            errors.append(f"{urlsplit(url).hostname}: {error}")
    raise ValueError("Could not stage artifact. " + " | ".join(errors))


def verify_image_stream(source, image, write_raw=None):
    """Check the decoded and expanded hashes, optionally emitting raw bytes."""
    decoded_hash = hashlib.sha256()
    raw_hash = hashlib.sha256()
    count = 0

    def read(size):
        data = source.read(size)
        require(len(data) == size, "Truncated AGNOS image")
        decoded_hash.update(data)
        return data

    def write(data):
        nonlocal count
        count += len(data)
        require(count <= image.raw_size, "Image exceeds its declared raw size")
        raw_hash.update(data)
        if write_raw is not None:
            write_raw(data)

    if image.sparse:
        magic, major, minor, header, chunk_header, block, blocks, chunks, _ = struct.unpack("<I4H4I", read(28))
        require((magic, major, minor, header, chunk_header, block) == (0xED26FF3A, 1, 0, 28, 12, 4096)
                and 0 < chunks <= blocks and blocks * block == image.raw_size, "Invalid sparse header")
        for _ in range(chunks):
            kind, _, blocks, total = struct.unpack("<2H2I", read(12))
            left = blocks * block
            require(0 < left <= image.raw_size - count, "Invalid sparse extent")
            if kind == 0xCAC1 and total == 12 + left:
                while left:
                    piece = read(min(left, CHUNK))
                    write(piece)
                    left -= len(piece)
            elif kind == 0xCAC2 and total == 16:
                pattern = read(4) * (min(left, CHUNK) // 4)
                while left:
                    piece = pattern[:left]
                    write(piece)
                    left -= len(piece)
            else:
                raise ValueError("Unsupported sparse extent")
        require(not source.read(1), "Trailing sparse data")
    else:
        while data := source.read(CHUNK):
            decoded_hash.update(data)
            write(data)
    require(count == image.raw_size and decoded_hash.hexdigest() == image.decoded_sha256
            and raw_hash.hexdigest() == image.raw_sha256, "AGNOS decoded or raw checksum mismatch")


def expand_image(archive, image, output):
    """Write a bounded raw image and verify both AGNOS hashes."""
    if file_matches(output, image.raw_size, image.raw_sha256):
        return

    def expand(target):
        with lzma.open(archive) as source:
            verify_image_stream(source, image, target.write)

    atomic_file(output, expand)


def git(directory, *args, stdin=None, stderr=None, lock_fd=None):
    environment = {
        "PATH": os.defpath,
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": "/dev/null",
        "GIT_ALLOW_PROTOCOL": "",
        "GIT_LFS_SKIP_SMUDGE": "1",
        "GIT_OPTIONAL_LOCKS": "0",
    }
    return subprocess.check_output(
        ["git", "-C", directory, "-c", f"safe.directory={Path(directory).resolve()}",
         "-c", "core.hooksPath=/dev/null", *args],
        env=environment, stdin=stdin, stderr=stderr, pass_fds=() if lock_fd is None else (lock_fd,),
    )


def tree_budget(directory, revision):
    entries = git(directory, "ls-tree", "-lrz", revision).split(b"\0")
    size = 0
    paths = set()
    for entry in filter(None, entries):
        details, path = entry.split(b"\t", 1)
        _, kind, _, length = details.split()
        require(kind == b"blob", "Wireless releases require all dependencies in the checkout")
        size += int(length)
        parts = path.split(b"/")
        paths.update(b"/".join(parts[:index]) for index in range(1, len(parts) + 1))
    return size, len(paths)


def verify_checkout(checkout, release):
    require(checkout.is_dir() and not checkout.is_symlink(), "Prepared checkout is not a directory")
    require(git(checkout, "rev-parse", "HEAD").strip().decode() == release.revision, "Unexpected checkout HEAD")
    require(git(checkout, "branch", "--show-current").strip().decode() == release.channel, "Unexpected checkout branch")
    require(not git(checkout, "status", "--porcelain", "--untracked-files=all"), "Prepared checkout has unexpected files or changes")
    launcher = checkout / "launch_openpilot.sh"
    require(launcher.is_file() and not launcher.is_symlink() and os.access(launcher, os.X_OK),
            "Checkout is missing its executable launcher")


def materialize_checkout(pack, release, output, *, lock_fd=None):
    """Build the selected branch in a fresh sibling directory, entirely offline."""
    require(not os.path.lexists(output), "Checkout destination already exists")
    require(file_matches(pack, release.checkout.size, release.checkout.sha256), "Checkout pack checksum mismatch")
    with tempfile.TemporaryDirectory(dir=output.parent, prefix=".checkout-") as work:
        tree = Path(work, "tree")
        tree.mkdir()
        git(tree, "init", "--template=", "-q", lock_fd=lock_fd)
        roots = release.checkout_shallow or (release.revision,)
        (tree / ".git/shallow").write_text("\n".join(roots) + "\n")
        with pack.open("rb") as source:
            git(tree, "index-pack", "--strict", "--stdin", stdin=source, lock_fd=lock_fd)
        require(tree_budget(tree, release.revision) == (release.checkout_bytes, release.checkout_entries),
                "Checkout tree does not match its declared description")
        remote = "https://github.com/StarPilotHQ/StarPilot.git"
        git(tree, "remote", "add", "origin", remote, lock_fd=lock_fd)
        git(tree, "update-ref", f"refs/remotes/origin/{release.channel}", release.revision, lock_fd=lock_fd)
        git(tree, "checkout", "--no-recurse-submodules", "-b", release.channel, "--track",
            f"origin/{release.channel}", lock_fd=lock_fd)
        verify_checkout(tree, release)
        tree.rename(output)
        if hasattr(os, "sync"):
            os.sync()


def remove_checkout_scratch(directory_fd, name, status):
    from .userdata import DIRECTORY, empty_tree, fd_mount

    def filesystem_id(fd):
        return fd_mount(fd) if sys.platform == "linux" else os.fstat(fd).st_dev

    child = os.open(name, DIRECTORY, dir_fd=directory_fd)
    try:
        opened = os.fstat(child)
        require((opened.st_dev, opened.st_ino) == (status.st_dev, status.st_ino), "Checkout directory changed during cleanup")
        empty_tree(child, filesystem_id(directory_fd), filesystem_id=filesystem_id)
    finally:
        os.close(child)
    os.rmdir(name, dir_fd=directory_fd)


def remove_stage_scratch(directory_fd):
    # atomic_file writes these artifacts as a private file with an eight-character tempfile suffix.
    names = "|".join(map(re.escape, ("image.xz", "checkout.pack", *PARTITIONS)))
    transfer = re.compile(rf"\.(?:{names})-[a-z0-9_]{{8}}")
    checkout = re.compile(r"\.checkout-[a-z0-9_]{8}")
    with os.scandir(directory_fd) as entries:
        for entry in entries:
            is_transfer = transfer.fullmatch(entry.name)
            is_checkout = checkout.fullmatch(entry.name)
            if not (is_transfer or is_checkout):
                continue
            status = entry.stat(follow_symlinks=False)
            if status.st_uid != os.geteuid() or status.st_mode & 0o077:
                continue
            if is_transfer and stat.S_ISREG(status.st_mode) and status.st_nlink == 1:
                os.unlink(entry.name, dir_fd=directory_fd)
            elif is_checkout and stat.S_ISDIR(status.st_mode):
                remove_checkout_scratch(directory_fd, entry.name, status)


def stage_release(directory, release, progress=lambda *_: None):
    """Stage verified images and a checkout in an installer-private directory."""
    fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        status = os.fstat(fd)
        require(status.st_uid == os.geteuid() and status.st_mode & 0o077 == 0,
                "Staging directory must be private and owned by the installer")
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        remove_stage_scratch(fd)
        stage_locked_release(directory, release, progress, fd)
    finally:
        os.close(fd)


def reusable_archive(archive, pending, lock_fd):
    try:
        status = os.stat(archive.name, dir_fd=lock_fd, follow_symlinks=False)
    except FileNotFoundError:
        return None
    require(stat.S_ISREG(status.st_mode) and status.st_uid == os.geteuid() and status.st_nlink == 1
            and status.st_mode & 0o022 == 0, "Unsafe compressed image workspace")
    for image in pending:
        if file_matches(archive, image.artifact.size, image.artifact.sha256):
            return image
    os.unlink(archive.name, dir_fd=lock_fd)
    return None


def stage_locked_release(directory, release, progress, lock_fd):
    output = directory / "checkout"
    prepared = os.path.lexists(output)
    if prepared:
        verify_checkout(output, release)
    pending = remaining_images(directory, release)
    archive = directory / "image.xz"
    cached = reusable_archive(archive, pending, lock_fd)
    if prepared and not pending:
        return
    if cached is not None:
        # Expand the verified archive before downloads that would replace it.
        pending.remove(cached)
        pending.insert(0, cached)
    pack = directory / "checkout.pack"
    pack_verified = not prepared and file_matches(pack, release.checkout.size, release.checkout.sha256)
    check_space(directory, release, pending, checkout_prepared=prepared, pack_verified=pack_verified, cached_image=cached)
    for image in pending:
        raw = directory / image.name
        if image is not cached:
            download(image.artifact, archive, lambda done, total: progress(image.name, done, total))
        expand_image(archive, image, raw)
        archive.unlink()
    if not prepared:
        if not pack_verified:
            download(release.checkout, pack, lambda done, total: progress("checkout", done, total))
        materialize_checkout(pack, release, output, lock_fd=lock_fd)
