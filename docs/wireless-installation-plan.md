# Ground Control wireless installation plan

On a parked, externally powered comma, connect to Wi-Fi, choose Stable or Testing, review what will be erased, and **slide to erase and install**. Show progress on the device until it reboots into the selected StarPilot release.

Deliver this in two releases. The first needs a bootable AGNOS installation and writable userdata. The second adds an independently bootable recovery environment to devices that have already received it. Use the browser USB recovery flow when neither environment starts. Operation Mayday remains the USB/ADB tool for repairing the update URL on a running checkout.

## First release scope

Ship a standalone ARM64 installer with its UI dependencies. Provide an HTTPS custom installer URL for factory setup and a **Ground Control** entry in StarPilot settings. Both launch the same local worker. Target comma 3, 3X and four. Default to Stable and keep Testing selectable. Third-party fork installation stays in the USB tool.

Above the slider, show the detected model, channel, pinned revision, AGNOS version and the active Wi-Fi network to retain. Spell out the loss of software, settings, recordings, SSH keys and other saved networks. Clean files from userdata. This is a logical deletion. Device identity and calibration partitions stay outside the write set. Returning to the previous OS slot cannot restore deleted files.

## Existing code and integration points

| Starting point | Wireless implementation consequence |
| --- | --- |
| [Release resolution](../src/release.js) and [device selection](../src/devices.js) | Use the same immutable revision for the checkout, AGNOS version and both hardware manifests. USB type 32 selects the c3 manifest and 33/34 select the main manifest. On-device detection needs a validated mapping from the running kernel's model to the same family. Reject unknown models and incompatible boot chains. |
| [Image decoding](../src/images.js) and [flash planning](../src/flash.js) | Carry over bounded expansion, raw size and hash checks, unique target partitions, capacity and overlap checks. Firehose runs over USB. Implement a native adapter for block devices and slot control. Require full read-back of each written extent, including system, for the wireless path. |
| [Bundle workflow](../.github/workflows/offline-bundles.yml) and [Pages worker](../scripts/pages-worker.js) | Publish a revision-addressed wireless checkout artifact alongside the USB assets. The sparse userdata bundles describe whole filesystems sized for USB recovery. Wireless v1 needs a file-level checkout it can prepare on the mounted filesystem. |
| [First-boot checkout](../scripts/offline-continue.sh) and [settings import](../scripts/offline-settings.py) | Reuse the checks for the expected Git HEAD and executable launcher, and the restricted NetworkManager keyfile permissions. Wireless needs its own restart logic and active-profile selection. |
| StarPilot and AGNOS repositories | StarPilot owns settings launch and the first-boot health signal. Confirm factory setup's download, execution and handoff contract on stock AGNOS. Use the upstream updater's model checks, image handling and slot interface as references for a worker that operates from verified local files. [AGNOS updater](https://github.com/StarPilotHQ/StarPilot/blob/stable/openpilot/common/hardware/comma/agnos.py) |

## Read-only device and source findings

- The comma four probe over the comma remote SSH relay found model `comma mici`, AGNOS 20.8.3, Python 3.12.3, OpenSSL 3.0.13 and running slot A. Boot partitions are 64 MiB each. Both system partitions are about 11.58 GiB. The running root is ext4 on `/dev/sda6` and the kernel command line includes `rootwait`, `androidboot.slot_suffix=_a` and `init=/sbin/init`.
- The probe found about 8.9 GiB free on the 90 GiB userdata partition, a separate 128 MiB cache, and no independent `/data/media` mount on this device. Both currently published hardware manifests declare about 4.4 GiB for the expanded system image alone. The locally built Stable 20.8.3 descriptor budgets 6.41 GiB for either family. Use the calculated peak per release for admission.
- AGNOS setup hands off through `/tmp/installer` and `/data/continue.sh`. The latter exists on the probed device and dispatches into the checkout. Stock setup reads it before its normal slot success call. The StarPilot launcher separately marks the running slot successful before starting the UI. A trial install needs a StarPilot integration that defers that call to Ground Control while the matching pending journal exists. [AGNOS launcher](https://github.com/StarPilotHQ/agnos-builder/blob/5b193a45b93a1587517b08ade4a3e915121ed3e0/userspace/root/usr/comma/comma.sh) · [StarPilot launcher](https://github.com/StarPilotHQ/StarPilot/blob/stable/launch_chffrplus.sh)
- The fork's AGNOS slot tool updates both GPT copies and the UFS boot LUN during slot selection. Its running-slot query reads the kernel command line. Resume needs read-only visibility into GPT slot flags and the selected boot LUN to distinguish incomplete activation from fallback. [AGNOS slot control](https://github.com/StarPilotHQ/agnos-builder/blob/5b193a45b93a1587517b08ade4a3e915121ed3e0/userspace/root/usr/sbin/abctl)
- The comma four uses `msm_drm` for display and `icnss` for Wi-Fi. Firmware and DSP are mounted separately from the system root. Recovery must bring up those dependencies before its UI and networking, with equivalent probes still needed for comma 3 and 3X.

Run the [read-only probe](../ground_control/probe.sh) with `sh -s` over an existing SSH connection. It reports mount and slot information and active network types. It omits SSIDs and credentials.

## Release publication and staging

1. Resolve the channel once in CI. Build the checkout from that commit, include its required submodules and launch dependencies, and prove that it can be materialized without a network connection. Read the AGNOS version and both manifests from the same commit.
2. Publish immutable artifacts first. Sign a versioned release descriptor binding channel, commit, AGNOS version, supported model family, minimum installer version and artifact identities. For each image include partition name, transport size and digest, sparse flag, decoded-stream digest, expanded size and raw digest. Include checkout download and unpacked sizes and its digest. Publish the channel pointer last. The bootstrap must authenticate the worker and the worker must verify the descriptor against a bundled release key before trusting its fields.
3. Pin the descriptor digest for the transaction. A mirror may serve matching bytes. A moving branch, unknown schema, missing artifact or invalid signature must never change the selected release mid-install. Discard incomplete files on retry and verify completed files before reuse.
4. Establish the peak simultaneous disk use on each supported layout. Budget downloaded checkout plus expanded tree, staged OS files, peak decoder scratch, journal and filesystem headroom while the old installation still exists. Check bytes and inodes before staging. If space runs out, remove temporary downloads and let the owner free space or choose USB. Never count space expected from the upcoming erase.
5. Fully prepare and verify the checkout and images before the first partition write. Confirm the retained profile can be recreated using only transaction-owned data. Keep credentials in a root-only file and exclude them from logs, progress events and the journal. Prove active-profile export and import for each advertised Wi-Fi security mode. If the profile cannot be retained, stop before erase.

The [release producer](../ground_control/publish.py) and [staging entry point](../ground_control/__main__.py) can build and verify locally signed artifacts. They use Python 3.12, Git and OpenSSL 3. The producer takes a fresh shallow clone of an official channel. Its checkout artifact contains Git objects and materializes into a tracking branch offline.

```sh
python3 -m ground_control.publish <clone> <output-directory> --channel stable \
  --artifact-base <release-base-url> --signing-key <private.pem> --public-key <public.pem>
python3 -m ground_control <release.json> <release.sig> <staging-directory> \
  --public-key <public.pem> --channel stable --model 'comma mici'
```

Publish `checkout.pack` at the revision-addressed URL in the descriptor before staging. The staging command accepts a local descriptor and detached signature and writes prepared files under its working directory.

## Installation transaction and restart

For v1, use a root-owned transaction directory on mounted userdata, outside the checkout, to hold the installer, staged files, profile and journal. A boot launcher reachable from either slot dispatches to the worker while a transaction is pending. Prove that both stock setup and StarPilot can install and restart that launcher before enabling writes. Loss of the userdata filesystem itself requires USB in v1.

The UI sends channel selection, confirmation and cancellation to the worker over local IPC and can query its current status. Only the worker selects paths and slots. A single worker holds an exclusive install lock and blocks competing updaters and userdata writers. Reopening the UI attaches to its transaction. Display the stage, partition or file, completed bytes, total bytes when known, and the action available on failure.

| Durable boundary | Worker action | After interruption |
| --- | --- | --- |
| Preparing | Check model, current slot, partition layout, Wi-Fi route, external power and offroad state. Prepare the pinned files. The prepared plan must identify all seven target partitions (xbl, xbl_config, abl, aop, devcfg, boot and system) on the same inactive slot. Bind slider consent to this model, release and erase scope. | Resume staging or cancel. A changed release or erase scope needs fresh consent. |
| Ready to write | Verify consent, inputs, resume launcher and preconditions again. Record original and target slots and disable cancellation before the first write. Ensure the target cannot be selected for boot during partial flashing. | Inspect actual slot state. With the original slot running and layout unchanged, rehash staged inputs and continue the same transaction. Stop on unexplained disagreement. |
| Writing inactive slot | Write only allowlisted A/B partitions on the recorded target. Flush and hash each declared raw extent before recording completion. | Recheck completed extents. Retry an interrupted partition from its start. Keep the original slot selected. |
| Cleaning userdata | After all read-backs pass, quiesce normal services. Preserve only the exact worker-owned staging directory and required launcher during deletion. Walk the verified userdata filesystem without following symlinks or crossing mounts. Treat an independently mounted recording volume at /data/media as a separate planned erase target. Report it in the confirmation and verify its identity independently. If its layout is unknown, stop before writes. | Re-enter through the launcher and repeat cleanup. Reject unexpected mounts, replaced staging paths or a mismatched filesystem before deleting anything. |
| Installing checkout | Restore the one active profile and atomically rename the prepared checkout into place on the same filesystem. Verify ownership, revision and executable launcher, then flush the files and parent directories. | Inspect source and destination. Accept an already promoted tree only if it matches the pinned checkout. Resume profile restoration idempotently. Never restart cleanup after promotion. |
| Activation pending | Persist intent before requesting the target slot. Read back slot selection and request reboot. | Compare running slot, selected next slot and recorded intent before retrying. A target already running enters the health check. The launcher on the original slot reports a failed trial and offers USB recovery. Qualify the boot-attempt signal that distinguishes fallback from an activation request interrupted before reboot. |
| First boot | Check running slot, AGNOS version, checkout revision and StarPilot reaching its offroad UI. Confirm the retained profile is installed. Record a successful boot through the validated slot interface. | Retain the launcher and journal until health is confirmed. Bound trial boots and stop for recovery on repeated failure. Remove transaction files and temporary credentials only after durable success. |

Persist intent *before* each irreversible transition. Replace the journal atomically, syncing the new file and parent directory. Record transaction ID, descriptor digest, hardware and filesystem identities, original and target slots, phase and verified extents. Keep the completed marker until cleanup of the transaction can safely repeat. A missing or corrupt in-progress journal must lead to a visible recovery choice. Never infer authorization to erase from leftover downloads. After the first write, a lost power/offroad precondition pauses further mutations at a recoverable boundary.

The [transaction coordinator](../ground_control/transaction.py) persists the active phase and reconciles slot selection with the boot session ID. File-backed tests cover interrupted writes, cleanup, promotion, activation, first boot, and completion. Production adapters still need to implement the guarded platform operations before either device entry point exposes installation.

## Delivery order and acceptance

| Milestone | Deliverable and exit check |
| --- | --- |
| 1. Read-only device probe | Build a standalone ARM64 screen and worker. Launch from factory setup and StarPilot settings on each model. Record model, slot, partition map, storage budget, usable power/offroad signals and active Wi-Fi profile type. Verify launcher re-entry after cold boot from both slots on test hardware. Resolve AGNOS slot retry and success semantics here. Keep writes disabled until these checks pass. |
| 2. Offline preparation | Implement publication, signature verification, storage checks and checkout staging. Exercise Stable and Testing, a moving branch, mirror loss, truncated image, wrong family, low space and unsupported Wi-Fi profile. Each failure before commit leaves the original installation bootable and userdata intact apart from installer staging. Disconnect Wi-Fi after staging and complete a simulated install. |
| 3. Restartable worker | Run against file-backed A/B partitions and a disposable userdata tree. Inject termination on both sides of each table boundary, including checkout rename, slot selection and success cleanup. Cover duplicate starts, cancellation, corrupt journal, slot drift and read-back failure. Assert the active slot and protected partitions receive zero image writes. |
| 4. Hardware qualification | On sacrificial devices cover all three models, both channels, both entry points and both target-slot directions. Cut power during partition writing, deletion, promotion, activation and first boot. Record before/after partition checks, running version and revision, exactly one retained Wi-Fi profile, successful reconnection, and absence of seeded old data and keys. Demonstrate USB recovery for an unresumable install. Enable each model only after its results pass. |

## Second release — preinstalled recovery

The [early init and packaging tools](../ground_control/recovery/build.py) produce a reproducible ARM64 initramfs from a static BusyBox and a recovery payload. Early init can hand off to an ext4 system root before starting the recovery entry point on a failed mount. The current comma four root mapping is used only for the local candidate and needs to be mapped and qualified against all supported models. The test entry point is a console smoke test. Touch, Wi-Fi and unattended boot detection still need recovery userspace and hardware validation.

The [boot-image packager](../ground_control/recovery/boot_image.py) puts that ramdisk in a digest-verified stock v0 AGNOS image and applies the AGNOS boot signature. Stable 20.8.3 produced a 46,704,640-byte candidate with its original kernel intact and a locally verified RSA signature. The trial address `0x86000000` still needs validation by the actual bootloader. The stock header used the kernel address for its empty ramdisk.

The AGNOS kernel build currently supplies an empty ramdisk. Building recovery requires a boot-image change, a delivery path to already working devices and validation of the resulting image on each model. [AGNOS boot-image build](https://github.com/commaai/agnos-builder/blob/master/build_kernel.sh)

- Boot a minimal recovery UI and worker with display, touch, Wi-Fi drivers, firmware and release trust keys available before mounting the normal root or userdata. Provide a visible startup gesture and enter recovery on a failed normal mount or an interrupted install. Automatic entry opens the UI. Formatting still requires explicit slider consent.
- First demonstrate cold boot, Wi-Fi selection and signed release verification with userdata unavailable. Measure boot-image size against the actual partition and peak RAM during decompression. Identify where payloads and progress can survive a reformat and power loss. Gate reformat support on a demonstrated storage layout or recoverable re-download sequence independent of the volume being erased.
- Show a distinct **Slide to reformat and install** confirmation for an unusable filesystem and allow fresh Wi-Fi entry. Reuse model checks, image verification and first-boot acceptance. Install recovery to the inactive slot, verify and boot it before updating the other slot. Preserve a bootable fallback throughout and retain the existing partition layout.
- Qualify missing and corrupt userdata, unusable system root, interrupted recovery update, failed download after reformat, repeated cold boots and return to normal startup. Record bootloader acceptance, memory use, display, touch and network results on each model. Devices lacking a runnable recovery image use USB.
