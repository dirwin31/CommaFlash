"""Run the production formatter against the boot lab's disposable userdata."""

import hashlib
import json
import os
import signal
import ssl
import subprocess
import sys
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from threading import Thread
from urllib.parse import urlsplit

from ground_control import release as release_module
from ground_control.install import private_stage
from ground_control.partitions import partition_named
from ground_control.recovery.provision import Phase, PinnedRelease, RecoveryPreparation
from ground_control.recovery.storage import RUNTIME, RecoveryStorage, recoverable_cache
from ground_control.release import CHUNK, atomic_file, check_space, file_matches, stage_release, verify_checkout

ROOT = Path("/recovery")
PHASES = {
    "cut": ("userdata-unavailable", "provision-cut"),
    "resume": ("interrupted-install", "provision-resumed"),
    "download-cut": ("userdata-unavailable", "provision-download-cut"),
    "download-resume": ("interrupted-install", "provision-download-resumed"),
    "kill-cut": ("userdata-unavailable", "provision-kill-cut"),
    "kill-resume": ("interrupted-install", "provision-kill-resumed"),
    "checkout-cut": ("userdata-unavailable", "provision-checkout-cut"),
    "checkout-resume": ("interrupted-install", "provision-checkout-resumed"),
    "archive-cut": ("userdata-unavailable", "provision-archive-cut"),
    "archive-resume": ("interrupted-install", "provision-archive-resumed"),
    "cache-cut": ("userdata-unavailable", "provision-cache-cut"),
    "cache-resume": ("interrupted-install", "provision-cache-resumed"),
}
RESERVATION = "fixture-space-reservation"


def fixture_phase():
    arguments = Path("/proc/cmdline").read_text().split()
    model = Path("/sys/firmware/devicetree/base/model").read_bytes().rstrip(b"\0")
    phase = next((arg.split("=", 1)[1] for arg in arguments if arg.startswith("ground_control.test_provision=")), "")
    if phase not in PHASES or model != b"linux,dummy-virt":
        raise RuntimeError("Filesystem provisioning test requires the QEMU boot lab")
    for label, device in (("system_a", "/dev/vda1"), ("userdata", "/dev/vda3"), ("cache", "/dev/vda4")):
        if partition_named(label).path != Path(device):
            raise RuntimeError("Filesystem provisioning test found an unexpected disk")
    return phase


def checksum(device):
    with Path(device).open("rb", buffering=0) as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def save_active_hash(cache):
    active_hash = checksum("/dev/vda1")
    atomic_file(cache / "fixture-system-checksum", lambda target: target.write(active_hash.encode()))


def verify_active_hash(cache):
    if checksum("/dev/vda1") != (cache / "fixture-system-checksum").read_text():
        raise RuntimeError("The fixture's active system partition changed")


def fixture_interlock():
    fixture_phase()


def prepare(mount, release):
    (mount / "fixture-release").write_text(release.revision)


class InterruptedStorage(RecoveryStorage):
    def format(self, filesystem):
        super().format(filesystem)
        os._exit(31)


class ResumeStorage(RecoveryStorage):
    def format(self, filesystem):
        raise RuntimeError("An already-formatted filesystem must survive the next boot")


def cut_after_format(cache, pinned, model):
    save_active_hash(cache)
    process = os.fork()
    if process == 0:
        storage = InterruptedStorage(model, fixture_interlock, cache)
        transaction = RecoveryPreparation(cache, storage, prepare)
        consent = (pinned.release.descriptor_sha256, model, storage.partition_identity(), "reformat-userdata")
        transaction.run(pinned, consent=consent)
        os._exit(1)
    _, status = os.waitpid(process, 0)
    if not os.WIFEXITED(status) or os.WEXITSTATUS(status) != 31:
        raise RuntimeError("Fixture did not reach the requested post-format interruption")


def resume_after_format(cache, pinned, model):
    storage = ResumeStorage(model, fixture_interlock, cache)
    transaction = RecoveryPreparation(cache, storage, prepare)
    interrupted = transaction.load()
    if interrupted.phase != Phase.FORMAT or not storage.already_formatted(interrupted.filesystem):
        raise RuntimeError("Format intent or filesystem UUID did not survive the process cut")
    mount = transaction.run(pinned)
    complete = transaction.load()
    if (complete.phase != Phase.READY or complete.filesystem != interrupted.filesystem
            or (mount / "fixture-release").read_text() != pinned.release.revision):
        raise RuntimeError("Filesystem provisioning did not resume the pinned release")
    verify_active_hash(cache)


@contextmanager
def serve_assets(truncated):
    root = ROOT / "https-fixture"
    assets = {f"/{path.name}": path.read_bytes() for path in (root / "assets").iterdir()}
    requested = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            requested.append(self.path)
            path = urlsplit(self.path).path
            if path not in assets:
                self.send_error(404)
                return
            data = assets[path]
            self.send_response(200)
            if self.path in truncated:
                self.send_header("Transfer-Encoding", "chunked")
                self.end_headers()
                self.wfile.write(f"{len(data):x}\r\n".encode() + data[:len(data) // 2])
            else:
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

        def log_message(self, *_args):
            pass

    subprocess.run(["/bin/busybox", "ip", "link", "set", "lo", "up"], check=True)
    os.environ["SSL_CERT_FILE"] = str(root / "server.pem")
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(root / "server.pem", root / "server.key")
    with HTTPServer(("127.0.0.1", 18443), Handler) as server:
        server.socket = context.wrap_socket(server.socket, server_side=True)
        worker = Thread(target=server.serve_forever)
        worker.start()
        try:
            yield requested
        finally:
            server.shutdown()
            worker.join()


def stage_download(mount, release):
    stage_release(private_stage(mount), release)


def cut_during_download(cache, pinned, model):
    save_active_hash(cache)
    release = pinned.release
    first, interrupted = release.images[:2]
    prefix = "https://127.0.0.1:18443"
    targets = [url.removeprefix(prefix) for image in (first, interrupted) for url in image.artifact.urls]
    storage = RecoveryStorage(model, fixture_interlock, cache)
    transaction = RecoveryPreparation(cache, storage, stage_download)
    consent = (release.descriptor_sha256, model, storage.partition_identity(), "reformat-userdata")
    with serve_assets({targets[0], targets[-1]}) as requested:
        try:
            transaction.run(pinned, consent=consent)
        except ValueError as error:
            if "Could not stage artifact" not in str(error) or "IncompleteRead(" not in str(error):
                raise
        else:
            raise RuntimeError("Truncated HTTPS download was accepted")
    plan = transaction.load()
    stage = private_stage(storage.mount(plan.filesystem))
    if requested != targets or plan.phase != Phase.PREPARE:
        raise RuntimeError("The download failure did not leave a resumable preparation")
    if set(path.name for path in stage.iterdir()) != {first.name} or not file_matches(
            stage / first.name, first.raw_size, first.raw_sha256):
        raise RuntimeError("Staging did not preserve the first image or remove the truncated transfer")
    verify_active_hash(cache)


def preparation_worker(pinned, model, phase):
    cache = RUNTIME / "cache" / "ground-control"
    storage = RecoveryStorage(model, fixture_interlock, cache)

    def kill_during_transfer(name, done, total):
        if name == pinned.release.images[1].name and 0 < done < total:
            os.kill(os.getpid(), signal.SIGKILL)

    def prepare(mount, release):
        if phase == "checkout-cut":
            original_git = release_module.git

            def interrupted_git(directory, command, *args, **kwargs):
                result = original_git(directory, command, *args, **kwargs)
                if command == "index-pack":
                    os.kill(os.getpid(), signal.SIGKILL)
                return result

            release_module.git = interrupted_git
            stage_download(mount, release)
        elif phase in ("archive-cut", "cache-cut"):
            original_expand = release_module.expand_image

            def interrupted_expand(archive, image, raw):
                if phase == "cache-cut" and image == release.images[1]:
                    os.kill(os.getpid(), signal.SIGKILL)
                original_expand(archive, image, raw)
                if phase == "archive-cut" and image == release.images[1]:
                    os.kill(os.getpid(), signal.SIGKILL)

            release_module.expand_image = interrupted_expand
            stage_download(mount, release)
        else:
            stage_release(private_stage(mount), release, kill_during_transfer)

    consent = (pinned.release.descriptor_sha256, model, storage.partition_identity(), "reformat-userdata")
    RecoveryPreparation(cache, storage, prepare).run(pinned, consent=consent)
    raise RuntimeError("Preparation worker did not reach the process cut")


def interrupt_preparation(cache, pinned, model):
    save_active_hash(cache)
    release = pinned.release
    phase = fixture_phase()
    with serve_assets(()) as requested:
        result = subprocess.run([sys.executable, __file__, PHASES[phase][0], "--worker"], timeout=30)
    expected_requests = len(release.images) + 1 if phase == "checkout-cut" else 2
    if result.returncode != -signal.SIGKILL or len(requested) != expected_requests:
        raise RuntimeError("The worker did not stop during the expected preparation step")
    storage = RecoveryStorage(model, fixture_interlock, cache)
    plan = RecoveryPreparation(cache, storage, stage_download).load()
    stage = private_stage(storage.mount(plan.filesystem))
    if plan.phase != Phase.PREPARE:
        raise RuntimeError("The worker stopped outside preparation")
    checkout = release.checkout.size + release.checkout_bytes + release.checkout_entries * 4096
    if phase == "kill-cut":
        partials = list(stage.glob(".image.xz-*"))
        if len(partials) != 1 or partials[0].stat().st_size != CHUNK:
            raise RuntimeError("The worker did not leave a partial transfer on disk")
        checkout += release.checkout.size
        images = sum(image.raw_size for image in release.images[1:])
        scratch = max(image.artifact.size for image in release.images)
    elif phase == "checkout-cut":
        packs = list(stage.glob(".checkout-*/tree/.git/objects/pack/*.pack"))
        if len(packs) != 1 or packs[0].stat().st_size < CHUNK:
            raise RuntimeError("The worker did not leave partially materialized Git objects")
        if not file_matches(stage / "checkout.pack", release.checkout.size, release.checkout.sha256):
            raise RuntimeError("The completed checkout download was not retained")
        images = scratch = 0
    else:
        expanded = release.images[1]
        archive = expanded.artifact
        if not file_matches(stage / "image.xz", archive.size, archive.sha256):
            raise RuntimeError("The completed compressed image was not retained")
        raw_ready = file_matches(stage / expanded.name, expanded.raw_size, expanded.raw_sha256)
        if raw_ready != (phase == "archive-cut"):
            raise RuntimeError("The worker stopped on the wrong side of image expansion")
        remaining = release.images[2:] if raw_ready else release.images[1:]
        checkout += release.checkout.size
        images = sum(image.raw_size for image in remaining)
        scratch = max((image.artifact.size for image in remaining), default=0) if raw_ready else 0
    stats = os.statvfs(stage)
    margin = -CHUNK // 2 if phase == "cache-cut" else CHUNK // 2
    reserve = stats.f_bavail * stats.f_frsize - (images + scratch + checkout + 128 * CHUNK) + margin
    with (stage / RESERVATION).open("wb") as allocation:
        os.posix_fallocate(allocation.fileno(), 0, reserve)
        os.fsync(allocation.fileno())
    try:
        if phase == "checkout-cut":
            check_space(stage, release, (), pack_verified=True)
        else:
            check_space(stage, release)
    except ValueError as error:
        if "Insufficient free storage" not in str(error):
            raise
    else:
        raise RuntimeError("The process-cut fixture has enough room without cleanup")
    verify_active_hash(cache)


def verify_prepared_filesystem(storage, plan):
    # An abrupt shutdown can leave a valid filesystem needing journal replay.
    # Check it after the installer's normal mount and a clean unmount.
    subprocess.run(["/bin/busybox", "umount", storage.live_mount], check=True, timeout=15)
    if not storage.already_formatted(plan.filesystem):
        raise RuntimeError("The resumed userdata filesystem failed its clean check")


def resume_download(cache, pinned, model):
    release = pinned.release
    storage = ResumeStorage(model, fixture_interlock, cache)
    transaction = RecoveryPreparation(cache, storage, stage_download)
    plan = transaction.load()
    if plan.phase != Phase.PREPARE:
        raise RuntimeError("The interrupted download did not leave a preparation record")
    reservation = private_stage(storage.mount(plan.filesystem)) / RESERVATION
    reserved_bytes = reservation.stat().st_size if reservation.is_file() else None
    with serve_assets(()) as requested:
        stage = private_stage(transaction.run(pinned))
    committed = 2 if fixture_phase() in ("archive-resume", "cache-resume") else 1
    remaining = [image.artifact for image in release.images[committed:]] + [release.checkout]
    if requested != [urlsplit(artifact.urls[0]).path for artifact in remaining]:
        raise RuntimeError("Resume did not request precisely the remaining artifacts")
    complete = transaction.load()
    if complete.phase != Phase.READY or complete.filesystem != plan.filesystem:
        raise RuntimeError("The resumed download did not reach ready-to-install")
    verify_checkout(stage / "checkout", release)
    if not all(file_matches(stage / image.name, image.raw_size, image.raw_sha256) for image in release.images):
        raise RuntimeError("The resumed download did not verify all images")
    if ((stage / "image.xz").exists() or list(stage.glob(".image.xz-*"))
            or (reserved_bytes is not None and reservation.stat().st_size != reserved_bytes)):
        raise RuntimeError("Staging cleanup did not reclaim only the abandoned transfer")
    verify_prepared_filesystem(storage, plan)
    verify_active_hash(cache)


def resume_checkout(cache, pinned, model):
    release = pinned.release
    storage = ResumeStorage(model, fixture_interlock, cache)
    transaction = RecoveryPreparation(cache, storage, stage_download)
    plan = transaction.load()
    if plan.phase != Phase.PREPARE:
        raise RuntimeError("The interrupted checkout did not leave a preparation record")
    stage = private_stage(storage.mount(plan.filesystem))
    reserved_bytes = (stage / RESERVATION).stat().st_size
    transaction.run(pinned)
    ready = transaction.load()
    if ready.phase != Phase.READY or ready.filesystem != plan.filesystem:
        raise RuntimeError("The checkout did not resume on the original filesystem")
    verify_checkout(stage / "checkout", release)
    if list(stage.glob(".checkout-*")) or (stage / RESERVATION).stat().st_size != reserved_bytes:
        raise RuntimeError("Staging cleanup did not reclaim only the interrupted checkout")
    verify_prepared_filesystem(storage, plan)
    verify_active_hash(cache)


def main():
    phase = fixture_phase()
    expected, outcome = PHASES[phase]
    worker = phase in ("kill-cut", "checkout-cut", "archive-cut", "cache-cut") and sys.argv[1:] == [expected, "--worker"]
    if not worker and sys.argv[1:] != [expected]:
        raise RuntimeError(f"Expected early recovery reason {expected}, received {sys.argv[1:]}")
    model = "comma mici"
    metadata = (ROOT / "fixture-release.json").read_bytes()
    pinned = PinnedRelease.verify(metadata, (ROOT / "fixture-release.sig").read_bytes(), ROOT / "release.pub.pem",
                                  json.loads(metadata)["channel"], model)
    if worker:
        preparation_worker(pinned, model, phase)
    with recoverable_cache() as cache:
        if phase == "resume" or phase.endswith("-resume"):
            cached = PinnedRelease.read(cache / "pinned-release", ROOT / "release.pub.pem", pinned.release.channel, model)
            if cached != pinned:
                raise RuntimeError("The signed release in cache does not match the original release")
            pinned = cached
        step = {"cut": cut_after_format, "resume": resume_after_format,
                "download-cut": cut_during_download, "download-resume": resume_download,
                "kill-cut": interrupt_preparation, "kill-resume": resume_download,
                "checkout-cut": interrupt_preparation, "checkout-resume": resume_checkout,
                "archive-cut": interrupt_preparation, "archive-resume": resume_download,
                "cache-cut": interrupt_preparation, "cache-resume": resume_download}[phase]
        step(cache, pinned, model)
    print(f"GROUND-CONTROL-BOOT recovery {outcome}", flush=True)


if __name__ == "__main__":
    main()
