# Ground Control wireless installation handoff

## Where work stands

The work is on `ground-control-wireless` in the main CommaFlash checkout at `/Volumes/Apps_and_Things/Github Projects/CommaFlash`. The latest fixes and test additions are local commits. The owner's public companion branches carry earlier trial and Settings patches without the installer binary, so the Settings button stays hidden. The current companion checkouts and both signed candidates are in `.work/full-branch-audit/`. The CommaFlash fork lists zero GitHub Actions workflows. The verification below ran locally in Docker.

The software that can be finished without hardware or StarPilot maintainers has moved forward. **Ground Control cannot install anything yet**: no release is published where a device can find it, the companion patches are not in StarPilot's official branches, and no hardware test has run. What can be tried on a device today is the screen preview.

Use `~/civic/tools/cr` for read-only probes over the existing relay. The owner's comma four is reachable and runs AGNOS 20.8.3. The owner requested read-only access, so the screen preview remains pending. **Do not wipe or flash that unit.** Installation, slot changes, firmware tests, and power-cut testing require dedicated sacrificial bench units. The owner currently has none available. Production activation remains pending.

The [wireless installation plan](wireless-installation-plan.md) contains the installer design, build commands, and qualification matrix. This handoff records the restart point and the evidence still needed.

## Settings handoff

The paused draft did not work. The lab ran systemd `255.4-1ubuntu8.19`, the same package the read-only probe reported on the comma four.

- `OnSuccessJobMode=` is not a transient property there, so `systemd-run` refused the whole unit and the Settings button did nothing.
- With that property removed, `OnSuccess=` and `OnFailure=` left the finished unit loaded through `comma.service`. Settings could start the installer only once per boot.

Both Settings patches use `ExecStopPost=` to clear the `comma.service` start counter and queue restoration in fail mode. A pending shutdown or reboot can still take precedence. The [handoff check](../ground_control/integration/check_settings_handoff.py) passes for both patches. It covers normal and failed exits, repeated launches within the start-limit window, SIGKILL, an installer that cannot execute, the built installer ELF failing at startup, re-entry into `/data/continue.sh`, and reboot with either installer exit status. `magic.service` keeps its process throughout.

It uses AGNOS's unit files with stub programs. These stay open for a bench unit:

- Display handover from the real `magic.service`, and how long the real StarPilot takes to stop.
- Running the full launch command from the StarPilot UI. The live comma's sudo policy allows `/usr/bin/systemd-run` for the `comma` user.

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
ssh comma@<comma-address> 'sh -s' <<'SH'
sudo -n systemd-run --no-block --collect --unit=ground-control-preview \
  --property=Conflicts=comma.service --property=After=comma.service \
  "--property=ExecStopPost=-/bin/sh -c '/usr/bin/systemctl reset-failed comma.service; exec /usr/bin/systemctl --no-block --job-mode=fail start comma.service'" \
  /tmp/ground-control-preview
SH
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

Activation, resume, interrupted download cleanup, the netplan keyfile, the factory installer lock, recovery boot, and recovery Wi-Fi have code fixes and tests. The branch audit also fixed recovery's `persist` mount, a race in the writer scan when a file descriptor closes, and StarPilot restoration after repeated installer failures. Those fixes still need installation on a bench comma.

| Where | Open |
| --- | --- |
| Recovery boot | The kernel patch comes from disassembling the bootloader. If it is wrong, recovery silently never runs. If early init fails on hardware, an installed device may not boot AGNOS. **Try it on a sacrificial unit first**, with USB recovery ready, and check `/proc/cmdline` and that normal boot still reaches StarPilot. |
| Recovery Wi-Fi | The real AGNOS 20.8.3 daemons start from the copied userspace in a container. The live read-only probe verified `modem_a` (vfat), `dsp_a` (ext4), and `persist` (SquashFS). A cold recovery boot still needs to prove modem startup, Wi-Fi association, and DHCP. |
| Writer check | If an AGNOS service holds a file open for writing under `/data` after StarPilot stops, every install stops at the review page. The page names the process. |
| Boot time | A normal boot adds about half a second waiting for a first touch, plus unpacking the 20 MB recovery ramdisk. Neither is timed on hardware. On a bench unit, compare boot time with stock, and check that half a second is enough to catch someone tapping from power-on. |
| Interrupted activation | The QEMU cut before slot selection stops before recovery writes `trial-<slot>` to cache. If power is cut after that marker is written and the original slot still boots and remains selected, recovery asks for USB and leaves the original slot selected. Test that window separately on a sacrificial unit. |
| Tap gesture | AGNOS's `comma.sh` already opens its factory reset when it counts more than four taps during startup. On an installed release, taps that start early open Ground Control recovery instead; taps that start late still reach AGNOS's reset. Decide whether recovery should keep this gesture. |
| Publishing | `bench_export.py` prepares a separate HTTPS site for unqualified candidates. A bench hostname and certificate trusted by AGNOS are still needed. Production activation keeps the full qualification gate. |

Also unverified on hardware: UFS slot changes from recovery, a clean checkout on a second trial boot, the trial environment under `sudo` and `runuser`, whether 150 seconds covers a cold first boot, leaving the throttled CPU group, and the patched StarPilot `ui.py`. The live read-only UFS boot-LUN query on `/dev/sdb` agreed with both GPT copies and the running slot. The screen library and bundled libraries were built against Ubuntu 24.04 and loaded on AGNOS 20.8.3. Older AGNOS versions still need a compatibility check.

## Verified checkpoint

| Area | Evidence |
| --- | --- |
| Automated tests | 33 Bun tests, both web builds, and 81 Python tests pass with the ARM64 builder's display headers. |
| AGNOS 20.8.3 | From the complete AGNOS Docker image, the installer, preview and resume worker load their screen library and fonts. The factory ELF runs from `/tmp/installer` as `comma`, elevates through stock `sudo`, and reaches argument parsing. The copied Wi-Fi stack runs `wifi.sh` and starts all four daemons. Stock NetworkManager accepts profiles for open and WPA2 Personal networks. |
| Recovery size | The rebuilt ramdisk is 20,749,042 bytes. The signed boot image is 66,447,360 bytes and fits within the comma four's 67,108,864-byte boot partitions. The ramdisk fits the bootloader's 22,020,096-byte ceiling. |
| Settings lifecycle | All 20 checks pass with the Ubuntu lab and with the complete AGNOS 20.8.3 image using its stock systemd, sudo policy, and service definitions. |
| Recovery and trial boot | All 40 QEMU scenarios passed across the combined run and focused reruns. The latest case cuts after the trial marker is written and confirms that recovery asks for USB while preserving both slots and the journal. The pinned slot tool passed both slot directions, both sector sizes, and an interrupted UFS activation. QEMU uses a generic kernel, virtual slot state, and a fixture UI acknowledgment. |
| Companion patches | Both patched checkouts pass Python parsing and `bash -n` on the launcher. The patched frame callback and the updater and Panda gates passed with a simulated UI state. The pinned upstream revisions are Stable `8809f9fdffc48efffd4d386127d96e86489adcb0` and Testing `094fdf7a0e60d2d465a7f4790f01a1bf4ea570f6`. Testing advanced during the audit. |
| Release packaging | Both candidates passed offline checkout reconstruction, matching Factory and Settings installer bytes, and verified AGNOS boot signatures and bundled recovery tools. The Pages route handler served the exact signed ELF with a simulated upstream. Production staging code resolved both signed candidates over isolated HTTPS, downloaded the declared AGNOS payloads, reconstructed the checkout, and verified every raw image hash for Stable on comma four and Testing on comma 3. |
| Owner's comma four | Read-only probes verified layout, filesystem types, AGNOS identifiers, the shipped `abctl` hash, `fts_ts` and its `input2` tap counter. StarPilot and `magic.service` were active. |

### Local candidates and evidence

The latest packaged candidates are in `.work/full-branch-audit/{stable,testing}/`. The `.work` directory is ignored and local to this workstation. These candidates use the local release key and the reserved endpoint `https://flash.example.org/ground-control`. A reachable, isolated bench endpoint and its trusted key are needed before a device can install over Wi-Fi.

| Channel | Local StarPilot revision | Signed descriptor SHA-256 |
| --- | --- | --- |
| Stable | `d10486bc59733bc577148201aecfd83cd1d27b2a` | `64397df688c941f1cc53d04da897c52dd3af003af22b575f1978926358ea494b` |
| Testing | `7a24de1dacb503df021c98623ff0b83f7526ee85` | `86d012e23157e8e98972edbd539a5fb97812c35bfffe54d22328976d0a1f72a9` |

- `qualification-{stable,testing}.json` are pending hardware reports. The local qualification check rejects both while those fields are pending.
- `live-layout-{stable,testing}.json` matches each candidate to the fresh read-only layout capture in `device-layout.tsv`. The device remains on its existing installation.
- `qemu-final.log`, `qemu-final-recheck.log`, `activation-marker-qemu.log`, `settings-stock-agnos.log`, and `full-stock-networkmanager.log` record the environment and scenario results. `verify-{stable,testing}.log`, `candidate-routes.log`, `staging-candidates.log`, `device-probe.txt`, and `device-firmware-touch.txt` record the candidate, delivery, and device checks.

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
8. Serve the [bench export](#isolated-bench-https-site) from a bench-only endpoint and confirm that the sacrificial unit can reach it.
9. Get the companion changes merged into StarPilot.

**Known gaps in the code**

- Recovery's copy of the resume worker has no screen, because the boot partition is nearly full. After an install started from recovery, a failed first boot only prints to the console.
- The recovery bootloaders, Wi-Fi modem initialization, display, and power cuts still need hardware qualification. The owner’s comma four read-only probe gives evidence for layout and compatibility with AGNOS 20.8.3.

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
candidate=.work/full-branch-audit
for channel in stable testing; do
  python3 -m ground_control.deploy "$candidate/$channel" --channel "$channel" \
    --public-key .work/signing/local.pub.pem --base https://flash.example.org/ground-control \
    --verify-checkout --verify-recovery-tools
done
```

See the [plan](wireless-installation-plan.md#arm64-boot-verification) for the ARM64 boot fixture build and QEMU run. Use the [qualification commands](wireless-installation-plan.md#device-qualification) to generate candidate-bound templates and validate the recorded layout and read-back evidence.

### Complete AGNOS userspace in Docker

The local `ground-control-agnos-stock:20.8.3` image comes from the complete Stable AGNOS system partition verified during staging. The builder mounts the ext4 image read-only with journal replay disabled, then imports the filesystem into Docker with its ownership and modes. The Settings lab boots the stock systemd and runs the stock `comma.service` and `magic.service` units. It supplies a disposable `/data` and substitutes the board startup, display broker, and StarPilot processes. The QEMU tests cover GPT writes and trial slot recovery separately. Qualcomm boot, display, modem, and UFS behavior require a device.

```sh
audit=.work/full-branch-audit
python3 -B -m ground_control.integration.agnos_docker "$audit/current-stage/stable/system" \
  --tag ground-control-agnos-stock:20.8.3 --sha256 "$(cat "$audit/agnos-full-image.sha256")"
python3 -B ground_control/integration/check_settings_handoff.py \
  --image ground-control-agnos-stock:20.8.3 --stock-installer "$audit/installer"
```

### Isolated bench HTTPS site

Build the candidates with the bench site's `/ground-control` HTTPS release endpoint and bench release signing key. The hostname and certificate chain must work with the AGNOS trust store. The export writes the verified artifacts, both channel pointers, and the Stable factory installer into a new local document root. It checks that each checkout contains the corresponding installer and that each recovery image contains the expected boot signature, slot tool, and release configuration. The export uses no production publishing credentials.

```sh
audit=.work/full-branch-audit
python3 -B -m ground_control.bench_export "$audit/bench-site" \
  --stable "$audit/stable" --testing "$audit/testing" \
  --public-key .work/signing/local.pub.pem --base https://flash.example.org/ground-control
```

The example uses the existing local audit candidates. Serve its document root with the isolated HTTPS lab configuration for `flash.example.org`. For a device, choose the bench hostname first and rebuild the candidates for that endpoint. The existing AGNOS image mirrors remain part of the signed descriptor. See `bench-export.log`, `bench-https.log`, and `bench-stage.log` in the audit directory.

The isolated site passed full staging for Stable on comma four and Testing on comma 3, including all seven expanded image hashes and the checkout. The stock AGNOS 20.8.3 container fetched and launched the exact exported Factory installer as the `comma` user. Both hardware qualification reports remain pending and were rejected by the production qualification check.
