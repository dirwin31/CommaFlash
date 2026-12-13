"""Pin web flasher sources and materialize public GitHub trees without executing them."""

import base64
import configparser
import json
import os
import re
import tempfile
import urllib.request
from dataclasses import dataclass
from urllib.error import HTTPError
from urllib.parse import urljoin

from .download_check import HARDWARE, REPO, parse_manifest
from .release import CHUNK, C3_INCOMPATIBLE_ABL, MODELS, PARTITIONS, git, require

# Same alternate chain as src/release.js, only for 3X and four.
ALTERNATE = (
    "e8acf2a9cc7f0ce84cb803bfea9477f765c0d7b4daf26048e59651b9e6a7bfbb",
    "758552ecf92b5569677197783bf0ccb73d7f961685308e45d3276ac9dd974f85",
    "b6fba807b9bcd66a31f2afb0eba5163ec239693ad32e2e4200f6c356adfe098c",
    "78b2287ca219a0811b3004c523fa0f4749e4d1fd92be3aba61699305b7943ad1",
    "f71df3a86958c093ba3969254c4db025187eef9385427f1ade946742939b43cc",
)


@dataclass(frozen=True)
class Source:
    revision: str = ""
    version: str = ""
    images: tuple = ()
    keys: tuple = ()
    repo: str = ""


def read(opener, url, optional=False):
    try:
        with opener.open(url, timeout=30) as response:
            data = response.read(CHUNK + 1)
    except HTTPError as error:
        if optional and error.code == 404:
            return b""
        raise
    require(len(data) <= CHUNK, "GitHub metadata too large")
    return data


def keys_for(opener, name):
    rows = json.loads(read(opener, f"https://api.github.com/users/{name}/keys?per_page=100"))
    require(isinstance(rows, list) and 0 < len(rows) <= 100, "No usable GitHub keys")
    keys = []
    for row in rows:
        parts = row["key"].split()
        require(len(parts) >= 2 and re.fullmatch(r"(ssh|ecdsa|sk)-[\w@.-]+", parts[0]), "Invalid public key")
        kind = parts[0].encode()
        blob = base64.b64decode(parts[1], validate=True)
        require(blob.startswith(len(kind).to_bytes(4, "big") + kind) and len(kind)+8 < len(blob) <= 8192,
                "Invalid key encoding")
        keys.append(" ".join(parts[:2]))
    return tuple(dict.fromkeys(keys))


def pin(opener, repo, branch):
    ref = json.loads(read(opener, f"https://api.github.com/repos/{repo}/git/ref/heads/{branch}"))
    revision = ref["object"]["sha"]
    require(ref["ref"] == "refs/heads/" + branch and ref["object"]["type"] == "commit"
            and re.fullmatch("[a-f0-9]{40}", revision), "Invalid GitHub branch")
    return revision


def manifest(opener, repo, revision, model):
    base = f"https://raw.githubusercontent.com/{repo}/{revision}/"
    env = read(opener, base + "launch_env.sh").decode()
    version = re.search(r"""^\s*export AGNOS_VERSION=["']?(\d+(?:\.\d+)+)["']?\s*$""", env, re.M)
    require(version, "No AGNOS version in launch_env.sh")
    for folder in (HARDWARE, "openpilot/system/hardware/comma", "system/hardware/tici", "openpilot/system/hardware/tici"):
        url = base + folder + "/agnos"
        data = read(opener, url + ".json", optional=True)
        if not data or re.fullmatch(rb"[\w/.-]+\.json\s*", data):
            continue
        main = parse_manifest(data)
        c3 = read(opener, url + "-c3.json", optional=repo != REPO)
        older = parse_manifest(c3) if c3 else main
        if repo == REPO:
            require(older["abl"].raw_sha256 not in (main["abl"].raw_sha256, C3_INCOMPATIBLE_ABL),
                    "Incompatible bootloader manifests")
        images = older if MODELS[model] == "c3" else main
        return version[1], tuple(images[name] for name in PARTITIONS)
    raise ValueError("No supported AGNOS manifest")


def chain(images):
    return tuple(i.raw_sha256 for i in images[:5])


def resolve(opener, options, model):
    options.validate()
    keys = keys_for(opener, options.ssh) if options.ssh else ()
    if not (options.flash or options.install):
        return Source(keys=keys)
    repo = options.repo
    if options.owner:
        # GitHub preserves redirects when an owner renames their openpilot repository.
        info = json.loads(read(opener, f"https://api.github.com/repos/{repo}"))
        repo = info["full_name"]
        require(info["private"] is False and re.fullmatch(r"[a-zA-Z0-9-]+/[a-zA-Z0-9_.-]+", repo)
                and repo.split("/")[1] not in (".", ".."), "Invalid public GitHub repository")
    revision = pin(opener, repo, options.branch)
    if not options.flash:
        return Source(revision, keys=keys, repo=repo)
    version, images = manifest(opener, repo, revision, model)
    if options.owner:
        _, reference = manifest(opener, REPO, pin(opener, REPO, "stable"), model)
        require(chain(images) == chain(reference) or (MODELS[model] == "main" and chain(images) == ALTERNATE),
                "Fork bootloader does not match this device")
    return Source(revision, version, images, keys, repo)


def download_pack(opener, repo, revision, output, report):
    def packet(line):
        return f"{len(line)+4:04x}{line}".encode()

    request = urllib.request.Request(
        f"https://github.com/{repo}.git/git-upload-pack",
        packet(f"want {revision} ofs-delta\n") + packet("deepen 1\n") + b"00000009done\n",
        {"Content-Type": "application/x-git-upload-pack-request", "Accept": "application/x-git-upload-pack-result"})
    with opener.open(request, timeout=60) as response:
        for _ in range(128):
            header = response.read(4)
            if header == b"PACK":
                output.write(header)
                break
            size = int(header, 16)
            require(size == 0 or 4 <= size <= 4096, "Invalid Git response")
            if size:
                response.read(size - 4)
        else:
            raise ValueError("Missing Git pack")
        while block := response.read(CHUNK):
            output.write(block)
            require(output.tell() <= 2 * 1024**3, "Git pack too large")
            report(f"Downloading {repo}  {output.tell() // CHUNK} MiB")


def submodules(tree, repo):
    entries = git(tree, "ls-tree", "-rz", "HEAD").split(b"\0")
    links = [line.split(b"\t", 1) for line in entries if line.startswith(b"160000 ")]
    if not links:
        return
    config = tree / ".gitmodules"
    require(not config.is_symlink() and config.is_file() and config.stat().st_size <= CHUNK, "Invalid .gitmodules")
    parser = configparser.ConfigParser(interpolation=None)
    parser.read_string(config.read_text())
    urls = {section["path"]: section["url"] for section in parser.values() if "path" in section}
    for info, path in links:
        destination = tree / path.decode()
        require(destination.is_relative_to(tree) and destination.resolve() == destination and destination.is_dir()
                and not any(destination.iterdir()), "Invalid submodule destination")
        url = urls[path.decode()].replace("git@github.com:", "https://github.com/")
        require(url.startswith(("https://github.com/", "../", "./")), "Unsupported submodule URL")
        url = urljoin(f"https://github.com/{repo}/", url)
        match = re.fullmatch(r"https://github.com/([a-zA-Z0-9-]+/[a-zA-Z0-9_.-]+)", url)
        require(match and match[1].split("/")[1].removesuffix(".git") not in ("", ".", ".."),
                "Only public GitHub submodules are supported")
        yield destination, match[1].removesuffix(".git"), info.split()[2].decode()


def checkout(opener, tree, repo, revision, branch, report):
    remaining = 32

    def extract(directory, name, commit, depth):
        nonlocal remaining
        remaining -= 1
        require(remaining >= 0 and depth <= 5, "Too many nested submodules")
        report("Fetching " + name)
        git(directory, "init", "--template=", "-q")
        (directory / ".git/shallow").write_text(commit + "\n")
        with tempfile.TemporaryFile(dir=directory.parent) as pack:
            download_pack(opener, name, commit, pack, report)
            pack.seek(0)
            git(directory, "index-pack", "--strict", "--stdin", stdin=pack)
        git(directory, "remote", "add", "origin", f"https://github.com/{name}.git")
        if depth:
            git(directory, "checkout", "--no-recurse-submodules", "--detach", commit)
        else:
            git(directory, "update-ref", f"refs/remotes/origin/{branch}", commit)
            git(directory, "checkout", "--no-recurse-submodules", "-b", branch, "--track", f"origin/{branch}")
        require(git(directory, "rev-parse", "HEAD").decode().strip() == commit, "Wrong Git revision")
        for child, child_repo, sha in submodules(directory, name):
            extract(child, child_repo, sha, depth+1)

    tree.mkdir()
    extract(tree, repo, revision, 0)
    launcher = tree / "launch_openpilot.sh"
    require(not launcher.is_symlink() and launcher.is_file() and os.access(launcher, os.X_OK), "Missing executable launcher")
