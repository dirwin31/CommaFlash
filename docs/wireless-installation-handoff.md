# Ground Control wireless installation handoff

## Where work stands

The work is on `ground-control-wireless` in the main CommaFlash checkout at `/Volumes/Apps_and_Things/Github Projects/CommaFlash`, and is pushed to `origin`. The fork lists no GitHub Actions workflows, so no CI job in this branch has run on GitHub. Enabling Actions in the fork would also start the scheduled `offline-bundles.yml`, which has write access.

The software that can be finished without hardware or StarPilot maintainers has moved forward. **Ground Control cannot install anything yet**: no qualified admission helper exists, no release is published where a device can find it, the companion patches are not in StarPilot, and no hardware test has run. What can be tried on a device today is the screen preview.

Use the owner's comma through the existing SSH relay for read-only probes. **Do not wipe or flash that unit.** Use disposable VMs and dedicated sacrificial bench units for installation, slot changes, firmware tests, and power-cut testing. Production activation remains pending.

The [wireless installation plan](wireless-installation-plan.md) contains the installer design, build commands, and qualification matrix. This handoff records the restart point and the evidence still needed.

## Settings handoff

The paused draft did not work. The lab ran systemd `255.4-1ubuntu8.19`, the same package the read-only probe reported on the comma four.

- `OnSuccessJobMode=` is not a transient property there, so `systemd-run` refused the whole unit and the Settings button did nothing.
- With that property removed, `OnSuccess=` and `OnFailure=` left the finished unit loaded through `comma.service`. Settings could start the installer only once per boot.

Both Settings patches now use `ExecStopPost=` with a fail-mode start job, and the installer no longer has `--from-settings`. The [handoff check](../ground_control/integration/check_settings_handoff.py) passes for both patches. It covers a normal and a failed exit, repeated launches, SIGKILL, an installer that cannot execute, the built installer ELF failing at startup, re-entry into `/data/continue.sh`, and a reboot with the installer ending cleanly or in failure. `magic.service` keeps its process throughout.

It uses AGNOS's unit files with stub programs. These stay open for a bench unit:

- Display handover from the real `magic.service`, and how long the real StarPilot takes to stop.
- `sudo -n systemd-run` from the StarPilot UI on AGNOS.
- systemd allows five `comma.service` starts in ten seconds by default. The check clears that counter between cases. Repeated fast-failing launches by hand could hit it and leave StarPilot stopped.

## Try the screens on a device

The preview is the real screen code with made-up networks, release and progress. It carries no module that downloads, writes a partition or touches userdata. It does stop StarPilot while it runs, so use it only on a parked comma. It leaves after five minutes without a touch, and StarPilot starts again however it ends.

Build it from the main checkout.

```sh
mkdir -p .work/device
docker run --rm --platform linux/arm64 --network none \
  -v "$PWD:/workspace:ro" -v "$PWD/.work/device:/out" ground-control-builder \
  python3 -B -m ground_control.build_preview /out/ground-control-preview
```

Copy it to the comma and start it the way the Settings button starts the installer.

```sh
scp .work/device/ground-control-preview comma@<comma-address>:/tmp/
ssh comma@<comma-address> 'sudo -n systemd-run --no-block --collect --unit=ground-control-preview \
  --property=Conflicts=comma.service --property=After=comma.service \
  "--property=ExecStopPost=-/usr/bin/systemctl --no-block --job-mode=fail start comma.service" \
  /tmp/ground-control-preview'
```

To leave early, use **Exit** on comma 3 or 3X, swipe down on the first card on comma four, or run `sudo systemctl stop ground-control-preview`. If something goes wrong, `sudo journalctl -u ground-control-preview` has the reason. Append `--blocked` to the command to see the page a real device shows today, with no admission helper.

Check these on each model you have:

- The picture is upright and touches land where you press. Both `som_id` variants need checking.
- Scrolling, the keyboard and the slider feel like openpilot's. comma 3 and 3X rotate each 2160×1080 frame in software.
- Text is legible and keys are large enough.
- StarPilot returns after leaving.

## Screens

The screens follow openpilot's own, with its Inter fonts and textures: a large layout for comma 3 and 3X, and a card scroller for comma four. The [plan](wireless-installation-plan.md) describes them. Rotation, page flipping and touch handling follow [comma's display driver](https://github.com/commaai/raylib/blob/eed079308644246c9655b74422c1a4cec26d65c1/src/platforms/rcore_comma.c). All of it is derived from source and rendered in memory. **Nobody has seen it on a device.** Also open:

- That comma 3 and 3X expose their touchscreen as `fts_ts` or report `ABS_MT_POSITION_X`. Ground Control looks for either, while comma's driver opens `event2`.
- That the backlight and panel come up in a cold recovery boot.

## Known defects

A review on 11 December 2026 checked the code against the AGNOS 20.8.3 system image. Fixed since: missing FreeType and libpng (the installer crashed before drawing), a first-boot health check that could never pass, the updater's overlay refusing Settings installs, the installer running throttled, recovery mounting the `_b` modem and DSP copies, and `/data/etc` left unreadable.

These remain. The admission check currently stops every install at the review page, so none can be reached today. **Fix them before qualifying a helper.** They come from that review and were not all reproduced twice.

| Where | Defect |
| --- | --- |
| [`transaction.py`](../ground_control/transaction.py) | A power cut or failure during activation, before the slot changes, always ends in "Original slot rebooted during activation". Userdata is already erased. It should retry when the target is verifiably still unbootable. |
| [`resume.py`](../ground_control/resume.py) | Any error pauses forever with console output only: no reason on screen, no retry, and no abort that restores the saved launcher before cleanup. |
| [`mounted.py`](../ground_control/mounted.py) | A cancelled or failed download leaves several GB staged. StarPilot may then delete old recordings to free space. |
| [`install.py`](../ground_control/install.py) | AGNOS's NetworkManager can rewrite a keyfile as netplan and delete `ground-control.nmconnection`, which blocks trial confirmation. Match the profile by UUID. |
| Factory setup | `comma.sh` starts `continue.sh` while the installer still holds the staging lock, so the resume worker pauses. If the installer then fails, no UI returns until a power cycle. |
| Recovery boot | From disassembly, the bootloader appends `skip_initramfs` unless the boot header's command line has `root=`, so the recovery ramdisk would be ignored. Check `cat /proc/cmdline` on a device. |
| Recovery Wi-Fi | The modem and WLAN userspace that AGNOS's `wifi.sh` starts is missing, so recovery cannot bring Wi-Fi up. |
| Publishing | Only `deploy.py --activate` writes a channel pointer, and it requires full qualification. There is no way to publish a test candidate for a bench unit. |

Two of the fixes have not been exercised: leaving the throttled CPU group needs a real AGNOS system with `/dev/cpusets`, and no test runs the patched StarPilot `ui.py`. The new health check condition passed a simulation of the publish loop on the AGNOS rootfs, with Panda held. The screen library and bundled libraries are built against Ubuntu 24.04 and have only been loaded on AGNOS 20.8.3, so an older or factory-fresh AGNOS may refuse them.

Unverified on hardware: the UFS boot-slot query on `/dev/sdb`, a clean checkout on a second trial boot, the trial environment under `sudo` and `runuser`, and whether 150 seconds covers a cold first boot.

## Verified checkpoint

| Area | Evidence |
| --- | --- |
| Automated tests | 67 unit tests pass in `ground-control-builder`. A host without libdrm and FreeType headers skips the display tests. |
| AGNOS 20.8.3 | The built installer and preview import and load their screen library and fonts on the real system image, and the preview stops only for lack of a panel. |
| Recovery size | The ramdisk grew from 19,890,005 to 20,738,365 bytes with the fonts and art, within its 21,407,744-byte limit. No signed boot image has been rebuilt. |
| Settings lifecycle | The handoff check passes under systemd 255 for the Stable and Testing patches. |
| Recovery and trial boot | All 34 QEMU boot, provisioning and install scenarios and the pinned slot tool check passed locally on 11 December 2026 at `6288692`, with the new screens and fixes. The suite takes about 15 minutes on this Mac under emulation. These use virtual hardware with no display or touchscreen: they show that the screen library builds into the ramdisk, and do not run the screens. The CI job's limit was raised from 15 to 40 minutes on the strength of that timing; no GitHub run has measured it. |
| Companion patches | The trial patch plus each Settings patch apply cleanly to Stable `8809f9fdffc48efffd4d386127d96e86489adcb0` and Testing `25cbeeff4a49ff8bc53d91429a966f3ac07b48f6`, the heads on 10 December 2026. Applying them is all that was checked at the new Testing head. |
| Release packaging | At `d2b05b1`, both local channel candidates passed offline checkout reconstruction, boot signatures, and layout checks. Those candidates are now stale. |
| Owner's comma four | Read-only probes verified the `comma mici` partition layout and capacity, AGNOS identifiers, and the Wi-Fi profile format. Battery was discharging and the reported external inputs were offline. Positive external-power and parked signals remain unverified. |

### Local candidates and evidence

The latest packaged candidates are in `.work/recovery/trial-panda-candidate/`. The `.work` directory is ignored and is local to this workstation. **Regenerate them; do not qualify them.** They carry the old Settings bridge and screens, and Testing has moved. `--verify-checkout` does not repeat the producer's Settings check, so they still pass it. They use the local release key and the reserved endpoint `https://flash.example.org/ground-control`.

| Channel | Local StarPilot revision | Signed descriptor SHA-256 |
| --- | --- | --- |
| Stable | `c85702c2707c7693ccfe338089e253a952fefe69` | `7707b57cde9b6e743565ad8e5c4e35876a22804061a1972f4217cce9d95835ff` |
| Testing | `1174af2417f9d6a6354364e8e0aef0fa9dde0c77` | `badf86338e042e1d1cd80cf4765e32646083f9a4cb4848cb02387ef893b0392b` |

- Each signed recovery boot image was 65,591,296 bytes and fit the surveyed comma four's 64 MiB boot partitions. `qualification-layout.stable.json` and `qualification-layout.testing.json` in the candidate directory record the read-only layout check. The `qualification.*.json` hardware templates are still pending.
- `.work/recovery/model-binding-candidate/qualification-layout.tsv` is the original comma-four layout capture. `.work/admission-observations/` holds the read-only power and service observations.
- `.work/boot-lab/trial-updates-runtime-witness/boot-and-provision.log` and `qemu.log` contain the 20 boot/provisioning and 14 install results. `.work/recovery/trial-panda-candidate/qemu-trial.log` contains the three later trial checks.
- These candidates pass `--verify-boot-signatures` and `--verify-checkout`. `--verify-recovery-tools` rejects them because they lack a bundled admission helper.

## Remaining tests and work

1. **Qualify the live admission helper.** Capture paired observations for known external power and battery-only operation, and for known parked and onroad states on a controlled bench. Establish current, model-specific signals in normal AGNOS and independent recovery. Cover Factory and Settings handoffs and verify that userdata writers remain stopped during destructive work. Confirm the helper rejects stale, missing, and negative signals. During trial confirmation it must independently verify parked state and power while the StarPilot Panda daemon is held. See the [helper protocol and power notes](wireless-installation-plan.md#read-only-device-and-source-findings).
2. **Fix the [known defects](#known-defects)**, starting with the activation retry and showing the resumed install on screen.
3. **Land the companion integrations and rebuild from the official channel heads.** The companion patches have been pushed to CommaFlash only. Coordinate the upstream StarPilot merges with the maintainers. Then rebuild each pinned checkout with the executable installer at `openpilot/starpilot/ground-control-installer` and the qualified helper. Use the same endpoint, release key, and helper in Factory, Settings, recovery, and their resume workers as applicable.
4. **Run the physical qualification matrix on sacrificial units.** Cover comma 3 (`tici`), 3X (`tizi`), and four (`mici`), both channels, Factory and Settings, and both slot directions. Also exercise independent recovery. Measure cold-boot acceptance and peak RAM, verify the startup gesture and display/touch/Wi-Fi when userdata is unavailable, verify reformat and separate recordings cleanup, and confirm exactly one restored Wi-Fi profile with automatic reconnection. Compare signed inactive-slot hashes and original-slot/`persist` preservation. Exercise interruption during partition write, userdata cleanup, checkout promotion, activation, first boot, and after format. Include failed-trial fallback, recovery re-entry, Panda startup after confirmation, and the USB fallback. Record each result against the exact signed candidate using the [device qualification procedure](wireless-installation-plan.md#device-qualification).
5. **Review the final release evidence.** Leave hardware report fields `null` until observed on the signed candidate, and record failures as `false`. Recheck the upstream channel head, signatures, checkout installer, recovery tools, admission identity, and serving bytes before an authorized activation. Verify the Pages release public key and release repository configuration. If the channel head moves or the candidate changes, regenerate the candidate and requalify it.

## Local commands for the next session

Run from the main checkout after resuming work.

```sh
git status -sb
git diff --check
docker build --platform linux/arm64 -t ground-control-builder -f ground_control/recovery/Dockerfile .
docker run --rm --platform linux/arm64 --network none \
  -v "$PWD:/workspace:ro" ground-control-builder \
  python3 -B -m unittest discover -s ground_control -t .
docker build --platform linux/arm64 -t ground-control-settings-test -f ground_control/integration/Dockerfile.settings-test .
python3 -B ground_control/integration/check_settings_handoff.py
python3 -B -m ground_control.integration.check_agnos_screen .work/staged-stable/system
```

For the current local candidates, use the reserved build endpoint and the local public key. The recovery-tools command is expected to fail until a qualified helper is bundled.

```sh
candidate=.work/recovery/trial-panda-candidate
for channel in stable testing; do
  python3 -m ground_control.deploy "$candidate/$channel" --channel "$channel" \
    --public-key .work/signing/local.pub.pem --base https://flash.example.org/ground-control \
    --verify-checkout --verify-boot-signatures
done
```

From the main checkout, the owner machine's relay can collect another read-only admission snapshot when the release work resumes.

```sh
"$HOME/civic/tools/cr" 'sh -s -- --admission-observations' < ground_control/probe.sh
```

See the [plan](wireless-installation-plan.md#arm64-boot-verification) for the ARM64 boot fixture build and QEMU run. Use the [qualification commands](wireless-installation-plan.md#device-qualification) to generate candidate-bound templates and validate the recorded layout and read-back evidence.
