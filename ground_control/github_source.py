"""Pin web flasher sources and materialize public GitHub trees without executing them."""

import base64
import configparser
import hashlib
import json
import os
import re
import shlex
import shutil
import sys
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
# comma's current chains are read live. These older ones stay for forks that lag behind. Same as src/release.js.
COMMA_REPO = "commaai/openpilot"
COMMA = (
    "f289f018c2fd1437f8e530cd6b986850a14078ce110c6c7b2fc18e8e06103729",
    ALTERNATE[1],
    "c8270604f6f868ba20c70e93d6829a8a52e2ccec0a648d195632b8002a59bb1c",
    ALTERNATE[3],
    ALTERNATE[4],
)
LFS_POINTER = re.compile(rb"version https://git-lfs\.github\.com/spec/v1\noid sha256:([0-9a-f]{64})\nsize ([0-9]+)\n")
LFS_LIMIT = 4 * 1024**3
LFS_CLEAN = """
import hashlib, sys
digest, size = hashlib.sha256(), 0
while block := sys.stdin.buffer.read(1 << 20):
    digest.update(block)
    size += len(block)
sys.stdout.write(f"version https://git-lfs.github.com/spec/v1\\noid sha256:{digest.hexdigest()}\\nsize {size}\\n")
"""
# openpilot replaced the Git LFS server with its own client and this bucket.
OPENPILOT_LFS = "https://huggingface.co/buckets/commaai/openpilot-lfs/resolve/sha256/"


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
    version = re.search(r"""^\s*export AGNOS_VERSION=["']?(\d+(?:\.\d+)+(?:-[A-Za-z0-9.]+)?)["']?\s*$""", env, re.M)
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


def trusted_chains(opener, model):
    """Yield the boot chains known to suit this model, fetching each only if the earlier ones don't match."""
    yield chain(manifest(opener, REPO, pin(opener, REPO, "stable"), model)[1])
    if MODELS[model] == "main":
        yield ALTERNATE
        yield COMMA
    # comma ships a release branch per model. comma 3's stays on the bootloader that hardware needs.
    branch = "release-" + model.split()[-1]
    yield chain(manifest(opener, COMMA_REPO, pin(opener, COMMA_REPO, branch), model)[1])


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
        require(any(chain(images) == trusted for trusted in trusted_chains(opener, model)),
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
    # Git ignores indentation, but configparser reads a deeper line as a continuation.
    parser.read_string("\n".join(map(str.strip, config.read_text().splitlines())))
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


def lfs_endpoint(tree, repo):
    config = tree / ".lfsconfig"
    if config.is_file() and not config.is_symlink():
        require(config.stat().st_size <= CHUNK, "Invalid .lfsconfig")
        parser = configparser.ConfigParser(interpolation=None)
        parser.read_string("\n".join(map(str.strip, config.read_text().splitlines())))
        url = parser.get("lfs", "url", fallback="")
        if url:
            require(url.startswith("https://"), "Unsupported Git LFS server")
            return url.rstrip("/")
    return "" if (tree / "lfs.py").is_file() else f"https://github.com/{repo}.git/info/lfs"


def lfs_actions(opener, endpoint, objects):
    """Return the download URL and headers for each (oid, size)."""
    if not endpoint:
        return {oid: (OPENPILOT_LFS + oid, {}) for oid, _ in objects}
    media = "application/vnd.git-lfs+json"
    result = {}
    for start in range(0, len(objects), 100):
        body = {"operation": "download", "transfers": ["basic"],
                "objects": [{"oid": oid, "size": size} for oid, size in objects[start:start+100]]}
        request = urllib.request.Request(endpoint + "/objects/batch", json.dumps(body).encode(),
                                         {"Content-Type": media, "Accept": media})
        with opener.open(request, timeout=60) as response:
            data = response.read(CHUNK + 1)
        require(len(data) <= CHUNK, "Git LFS response too large")
        for row in json.loads(data)["objects"]:
            action = row.get("actions", {}).get("download")
            require(action and action["href"].startswith("https://"), "A Git LFS file is unavailable")
            result[row["oid"]] = (action["href"], action.get("header", {}))
    require(all(oid in result for oid, _ in objects), "A Git LFS file is unavailable")
    return result


def download_lfs(opener, tree, repo, report):
    """Replace LFS pointers with their verified contents, as `git lfs pull` would."""
    wanted = {}
    for name in filter(None, git(tree, "ls-files", "-z", "--", ":(attr:filter=lfs)").split(b"\0")):
        path = tree / os.fsdecode(name)
        if path.is_symlink() or path.stat().st_size > 1024:
            continue
        pointer = LFS_POINTER.fullmatch(path.read_bytes())
        if pointer:
            wanted.setdefault((pointer[1].decode(), int(pointer[2])), []).append(path)
    if not wanted:
        return
    total = sum(size for _, size in wanted)
    require(total <= LFS_LIMIT, "Git LFS files are too large")
    actions = lfs_actions(opener, lfs_endpoint(tree, repo), list(wanted))
    done = 0
    for (oid, size), paths in wanted.items():
        stored = tree / ".git/lfs/objects" / oid[:2] / oid[2:4] / oid
        stored.parent.mkdir(parents=True, exist_ok=True)
        url, headers = actions[oid]
        digest, count = hashlib.sha256(), 0
        with opener.open(urllib.request.Request(url, headers=headers), timeout=60) as response, stored.open("wb") as out:
            while block := response.read(CHUNK):
                count += len(block)
                require(count <= size, "Git LFS file has the wrong size")
                digest.update(block)
                out.write(block)
                report(f"Downloading {repo} files  {(done+count) // CHUNK} of {total // CHUNK} MiB")
        require(count == size and digest.hexdigest() == oid, "Git LFS file failed verification")
        done += size
        for path in paths:
            # Writing into the existing file keeps its executable bit.
            shutil.copyfile(stored, path)
    # Record the new sizes in the index, or Git reports every file as modified. The filter stands in for git-lfs.
    paths = [str(path.relative_to(tree)) for group in wanted.values() for path in group]
    git(tree, "-c", f"filter.lfs.clean={shlex.quote(sys.executable)} -c {shlex.quote(LFS_CLEAN)}",
        "-c", "filter.lfs.required=true", "add", "--", *paths)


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
        download_lfs(opener, directory, name, report)
        for child, child_repo, sha in submodules(directory, name):
            extract(child, child_repo, sha, depth+1)

    tree.mkdir()
    extract(tree, repo, revision, 0)
    launcher = tree / "launch_openpilot.sh"
    require(not launcher.is_symlink() and launcher.is_file() and os.access(launcher, os.X_OK), "Missing executable launcher")
