# Ground Control wireless installation handoff

## Where work stands

The work is on `ground-control-wireless` in the main CommaFlash checkout at `/Volumes/Apps_and_Things/Github Projects/CommaFlash`, and is pushed to `origin`. The companion StarPilot changes are also on the owner's public fork as [`ground-control-stable`](https://github.com/dirwin31/openpilot/tree/ground-control-stable) and [`ground-control-testing`](https://github.com/dirwin31/openpilot/tree/ground-control-testing): each is one commit on the channel head with the trial and Settings patches. They carry no installer binary, so the Settings button stays hidden. Nothing installs from them yet. The fork lists no GitHub Actions workflows, so no CI job in this branch has run on GitHub. Enabling Actions in the fork would also start the scheduled `offline-bundles.yml`, which has write access.

The software that can be finished without hardware or StarPilot maintainers has moved forward. **Ground Control cannot install anything yet**: no release is published where a device can find it, the companion patches are not in StarPilot's official branches, and no hardware test has run. What can be tried on a device today is the screen preview.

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

To leave early, use **Exit** on comma 3 or 3X, swipe down on the first card on comma four, or run `sudo systemctl stop ground-control-preview`. If something goes wrong, `sudo journalctl -u ground-control-preview` has the reason. Append `--blocked` to the command to see the page shown when installation is refused.

Check these on each model you have:

- The picture is upright and touches land where you press. Both `som_id` variants need checking.
- Scrolling, the keyboard and the slider feel like openpilot's. comma 3 and 3X rotate each 2160×1080 frame in software.
- Text is legible and keys are large enough.
- StarPilot returns after leaving.

## Screens

The screens follow openpilot's own, with its Inter fonts and textures: a large layout for comma 3 and 3X, and a card scroller for comma four. The [plan](wireless-installation-plan.md) describes them. Rotation, page flipping and touch handling follow [comma's display driver](https://github.com/commaai/raylib/blob/eed079308644246c9655b74422c1a4cec26d65c1/src/platforms/rcore_comma.c). All of it is derived from source and rendered in memory. **Nobody has seen it on a device.** Also open:

- That comma 3 and 3X expose their touchscreen as `fts_ts` or report `ABS_MT_POSITION_X`. Ground Control looks for either, while comma's driver opens `event2`.
- That the backlight and panel come up in a cold recovery boot.

## Decisions of 11 December 2026

- **No external power or parked check.** A comma has no battery, and every path that installs already has StarPilot stopped or never started it. The planned admission helper is gone. Ground Control only checks that nothing else is writing userdata. See [what is checked](wireless-installation-plan.md#what-is-checked-before-writing).
- **Recovery renames the kernel's `skip_initramfs` option** so the bootloader cannot disable the ramdisk. Early init now runs on every boot of an installed release.
- **Unreadable userdata goes to AGNOS**, not recovery, unless an unfinished install caused it. Revisit once recovery Wi-Fi works on hardware.

## Known defects

The defects the 11 December 2026 review listed for activation, the resume worker, leftover downloads, the netplan keyfile, factory setup's lock, the recovery boot and recovery Wi-Fi have code fixes and tests. **None of those fixes has run on a comma.**

| Where | Open |
| --- | --- |
| Recovery boot | The kernel patch comes from disassembling the bootloader. If it is wrong, recovery silently never runs. If early init fails on hardware, an installed device may not boot AGNOS. **Try it on a sacrificial unit first**, with USB recovery ready, and check `/proc/cmdline` and that normal boot still reaches StarPilot. |
| Recovery Wi-Fi | The copied daemons run in a container. Whether the modem boots and `wlan0` appears is untested. |
| Writer check | If an AGNOS service holds a file open for writing under `/data` after StarPilot stops, every install stops at the review page. The page names the process. |
| Boot time | A normal boot adds about half a second waiting for a first touch, plus unpacking the 20 MB recovery ramdisk. Neither is timed on hardware. On a bench unit, compare boot time with stock, and check that half a second is enough to catch someone tapping from power-on. |
| Tap gesture | AGNOS's `comma.sh` already opens its factory reset when it counts more than four taps during startup. On an installed release, taps that start early open Ground Control recovery instead; taps that start late still reach AGNOS's reset. Decide whether recovery should keep this gesture. |
| Publishing | Only `deploy.py --activate` writes a channel pointer, and it requires full qualification. There is no way to publish a test candidate for a bench unit. |

Also unverified on hardware: the UFS boot-slot query on `/dev/sdb`, a clean checkout on a second trial boot, the trial environment under `sudo` and `runuser`, whether 150 seconds covers a cold first boot, leaving the throttled CPU group, and the patched StarPilot `ui.py`. The screen library and bundled libraries are built against Ubuntu 24.04 and have only been loaded on AGNOS 20.8.3, so an older or factory-fresh AGNOS may refuse them.

## Verified checkpoint

| Area | Evidence |
| --- | --- |
| Automated tests | 78 unit tests pass in `ground-control-builder`. A host without libdrm and FreeType headers skips the display tests. |
| AGNOS 20.8.3 | The built installer, preview and resume worker import and load their screen library and fonts on the real system image. Recovery's copied Wi-Fi files run AGNOS's `wifi.sh` and start every daemon. |
| Recovery size | The ramdisk is 20,750,392 bytes, within its 21,407,744-byte partition budget and the bootloader's 22,020,096-byte limit. No signed boot image has been rebuilt. |
| Settings lifecycle | The handoff check passes under systemd 255 for the Stable and Testing patches. |
| Recovery and trial boot | All 36 QEMU boot, provisioning and install scenarios and the pinned slot tool check passed locally on 11 December 2026: 34 in one full run, then the last two after fixing a wrong assertion in one of them. These use virtual hardware and a generic kernel, so they do not test the kernel patch, the screens or Wi-Fi. The full suite takes about 15 minutes on this Mac. |
| Companion patches | Both channel branches on the fork apply to Stable `8809f9fdffc48efffd4d386127d96e86489adcb0` and Testing `25cbeeff4a49ff8bc53d91429a966f3ac07b48f6`, the heads on 11 December 2026. Applying them is all that was checked at that Testing head. |
| Release packaging | At `d2b05b1`, both local channel candidates passed offline checkout reconstruction, boot signatures, and layout checks. Those candidates are now stale. |
| Owner's comma four | Read-only probes verified the `comma mici` partition layout and capacity, AGNOS identifiers, and the Wi-Fi profile format. |

### Local candidates and evidence

The latest packaged candidates are in `.work/recovery/trial-panda-candidate/`. The `.work` directory is ignored and is local to this workstation. **Regenerate them; do not qualify them.** They carry the old Settings bridge and screens, and Testing has moved. `--verify-checkout` does not repeat the producer's Settings check, so they still pass it. They use the local release key and the reserved endpoint `https://flash.example.org/ground-control`.

| Channel | Local StarPilot revision | Signed descriptor SHA-256 |
| --- | --- | --- |
| Stable | `c85702c2707c7693ccfe338089e253a952fefe69` | `7707b57cde9b6e743565ad8e5c4e35876a22804061a1972f4217cce9d95835ff` |
| Testing | `1174af2417f9d6a6354364e8e0aef0fa9dde0c77` | `badf86338e042e1d1cd80cf4765e32646083f9a4cb4848cb02387ef893b0392b` |

- Each signed recovery boot image was 65,591,296 bytes and fit the surveyed comma four's 64 MiB boot partitions. `qualification-layout.stable.json` and `qualification-layout.testing.json` in the candidate directory record the read-only layout check. The `qualification.*.json` hardware templates are still pending.
- `.work/recovery/model-binding-candidate/qualification-layout.tsv` is the original comma-four layout capture. `.work/admission-observations/` holds earlier read-only power and service observations.
- `.work/boot-lab/trial-updates-runtime-witness/boot-and-provision.log` and `qemu.log` contain the 20 boot/provisioning and 14 install results. `.work/recovery/trial-panda-candidate/qemu-trial.log` contains the three later trial checks.
- These candidates pass `--verify-boot-signatures` and `--verify-checkout`. Their recovery images predate the kernel patch and would never run their ramdisk.

## Still to do

Nothing below has run on a comma. In order:

**Test on your own comma (changes nothing, ask before running)**

1. Run the [screen preview](#try-the-screens-on-a-device). Check orientation, touch, keyboard, slider and that StarPilot returns.

**Test on a sacrificial unit only, with USB recovery ready**

2. **Recovery boot.** Build a signed recovery boot image and flash it. Check that normal boot passes through the ramdisk and still reaches StarPilot, that `/proc/cmdline` keeps `androidboot.slot_suffix`, and that five taps open recovery with a working screen and touch. Highest risk: early init now runs on every boot.
3. **Recovery Wi-Fi.** Confirm `wlan0` appears, networks scan and join. The log is `/run/ground-control-wifi.log`.
4. **Writer check.** With StarPilot stopped, confirm the review page is not blocked by an AGNOS service writing under `/data`.
5. **A full install** from Factory and from Settings, then the interruptions: power pulled during partition write, userdata cleanup, checkout promotion, activation and first boot. Check the resume screen, **Try again**, **Cancel install**, the retained Wi-Fi, and that a long install is not powered off.
6. The [qualification matrix](wireless-installation-plan.md#device-qualification) for comma 3, 3X and four, both channels and both slot directions.

**Build and decide**

7. Choose the release endpoint and signing key. Add the built installer to the fork's `ground-control-*` branches at `openpilot/starpilot/ground-control-installer`.
8. Add a way to publish a candidate that has not completed qualification. Only `deploy.py --activate` writes a channel pointer today.
9. Get the companion changes merged into StarPilot.

**Known gaps in the code**

- Recovery's copy of the resume worker has no screen, because the boot partition is nearly full. After an install started from recovery, a failed first boot only prints to the console.
- The changes of 11 December 2026 (writer check, resume screen, activation retry, kernel patch, recovery Wi-Fi) have had no second code review.

**On the owner's Mac, not pushed**

- The `agnos` disk image (`agnos-build.sparsebundle`) would not mount, so it has not been checked for unpushed work. The `agnos-builder` checkout has nothing unpushed.
- Other repositories hold local-only branches or stashes that were left alone: the `openpilot` checkouts, `StarPilotAndroid`, `sunnypilot_7_10` (mid merge conflict), and two telemetry server repositories with no remote.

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
python3 -B -m ground_control.integration.check_agnos_wifi .work/staged-stable/system
```

For the current local candidates, use the reserved build endpoint and the local public key.

```sh
candidate=.work/recovery/trial-panda-candidate
for channel in stable testing; do
  python3 -m ground_control.deploy "$candidate/$channel" --channel "$channel" \
    --public-key .work/signing/local.pub.pem --base https://flash.example.org/ground-control \
    --verify-checkout --verify-boot-signatures
done
```

See the [plan](wireless-installation-plan.md#arm64-boot-verification) for the ARM64 boot fixture build and QEMU run. Use the [qualification commands](wireless-installation-plan.md#device-qualification) to generate candidate-bound templates and validate the recorded layout and read-back evidence.
