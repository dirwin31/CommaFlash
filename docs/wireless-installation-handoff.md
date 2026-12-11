# Ground Control wireless installation handoff

## Where work stands

The work is on `ground-control-wireless` in the main CommaFlash checkout at `/Volumes/Apps_and_Things/Github Projects/CommaFlash`. `origin` is at `910a61a`. Later commits are local and unpushed. The fork has no recorded GitHub Actions runs, so no CI job in this branch has run on GitHub. Check that workflows are enabled for the fork when pushing.

The software that can be finished without hardware or StarPilot maintainers has moved forward. **Ground Control cannot install anything yet**: no qualified admission helper exists, the companion patches are not in StarPilot, and no hardware test has run.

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

## Screen orientation

The earlier Factory, Settings and recovery screens drew a portrait layout straight to the panel. comma panels are mounted landscape, so every page would have appeared sideways and the slider would have needed an up-and-down swipe.

The screen library now rotates drawing and touch the way [comma's display driver](https://github.com/commaai/raylib/blob/eed079308644246c9655b74422c1a4cec26d65c1/src/platforms/rcore_comma.c) does, selected by `som_id`. Every page was laid out again for 536×240 and scales to 2160×1080. The review page now also names settings, SSH keys and other saved networks as erased, as the plan requires. The recovery ramdisk turns on the backlight, which nothing there did before. This is derived from driver source and rendered in memory. **Nobody has seen it on a device.** Check on a bench:

- Orientation on both `som_id` variants.
- Legibility and keyboard key size on comma four and on comma 3 or 3X.
- That comma 3 and 3X name their touchscreen `fts_ts`. Ground Control looks it up by name, while comma's driver opens `event2`.
- That the backlight and panel come up in a cold recovery boot.
- That comma 3 and 3X stay responsive. Each 2160×1080 frame is now rotated one pixel at a time in software.

## Verified checkpoint

| Area | Evidence |
| --- | --- |
| Automated tests | 58 unit tests pass in `ground-control-builder`. A host without libdrm and FreeType headers skips the display tests. |
| Settings lifecycle | The handoff check passes under systemd 255 for the Stable and Testing patches. |
| Recovery and trial boot | All 34 QEMU boot, provisioning and install scenarios and the pinned slot tool check passed locally with the new screen code. The suite took 14 min 40 s on this Mac under emulation. These use virtual hardware with no display or touchscreen: they show that the screen library builds into the ramdisk, and do not run the screens. The CI job's limit was raised from 15 to 40 minutes on the strength of that timing; no GitHub run has measured it. |
| Companion patches | The trial patch plus each Settings patch apply cleanly to Stable `8809f9fdffc48efffd4d386127d96e86489adcb0` and Testing `25cbeeff4a49ff8bc53d91429a966f3ac07b48f6`, the heads on 10 December 2026. Applying them is all that was checked at the new Testing head. |
| Release packaging | At `d2b05b1`, both local channel candidates passed offline checkout reconstruction, boot signatures, and layout checks. Those candidates are now stale. |
| Owner's comma four | Read-only probes verified the `comma mici` partition layout and capacity, AGNOS identifiers, and the Wi-Fi profile format. Battery was discharging and the reported external inputs were offline. Positive external-power and parked signals remain unverified. |

### Local candidates and evidence

The latest packaged candidates are in `.work/recovery/trial-panda-candidate/`. The `.work` directory is ignored and is local to this workstation. **Regenerate them; do not qualify them.** They carry the old Settings bridge and the portrait screens, and Testing has moved. `--verify-checkout` does not repeat the producer's Settings check, so they still pass it. They use the local release key and the reserved endpoint `https://flash.example.org/ground-control`.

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
2. **Show the resumed install on screen.** After a power cut in the mounted-userdata path, [the resume agent](../ground_control/resume.py) writes partitions and pauses on errors with only console output. The owner sees no progress or reason.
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
