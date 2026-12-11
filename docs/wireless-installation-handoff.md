# Ground Control wireless installation handoff

## Where work stopped

The release goal is paused. The work moved to the main CommaFlash checkout at `/Volumes/Apps_and_Things/Github Projects/CommaFlash` on `ground-control-wireless`. The last pushed checkpoint is `d2b05b14ea5c7b854bd0b878c465d9613cdef1d7`. The main checkout has an uncommitted Settings handoff draft on top of it. The separate Codex worktree is detached.

Use the owner's comma through the existing SSH relay for read-only probes. **Do not wipe or flash that unit.** Use disposable VMs and dedicated sacrificial bench units for installation, slot changes, firmware tests, and power-cut testing. Production activation remains pending.

The [wireless installation plan](wireless-installation-plan.md) contains the installer design, build commands, and qualification matrix. This handoff records the restart point and the evidence still needed.

## Uncommitted Settings handoff draft

The draft changes [Stable Settings](../ground_control/integration/starpilot-settings.patch), [Testing Settings](../ground_control/integration/starpilot-settings-testing.patch), [the release producer](../ground_control/publish.py), and [the plan](wireless-installation-plan.md). It keeps the transient installer ordered after and in conflict with `comma.service`. Both `OnSuccess` and `OnFailure` ask systemd to restore `comma.service`, with both job modes set to `fail`. The new Settings invocation leaves restoration to systemd and omits `--from-settings`. The installer still accepts that flag for the earlier bridge, where its Python cleanup tries to restart `comma.service`.

The failure being addressed is an installer process dying before Python cleanup, which can leave StarPilot stopped. The read-only probe on the comma four reported systemd `255.4-1ubuntu8.19`, with `magic.service` and `comma.service` active in separate cgroups. AGNOS source shows that `magic.service` supplies `/tmp/drmfd.sock`. Service-stop and restoration tests remain pending.

The ignored `.work/boot-lab/settings-systemd/Dockerfile` built successfully as `ground-control-systemd-lab` for `linux/arm64`. The systemd VM fixture, unit lifecycle tests, fresh patch-application checks, and candidate rebuild for this draft were still pending at the pause. Review the draft diff before relying on it or committing it.

## Verified checkpoint

| Area | Evidence at the pause |
| --- | --- |
| CommaFlash branch | `d2b05b1` is the published checkpoint. `--verify-checkout` rebuilds the signed StarPilot tree offline before activation and compares its executable Settings installer byte for byte with the signed Factory installer. |
| Release packaging | Both local channel candidates passed offline checkout reconstruction, boot signatures, and layout checks. Separately signed fixtures with a different Factory binary or recovery endpoint were rejected. ARM64 package fixtures accepted matching admission helpers and rejected different ones. Those fixtures used test-only providers. |
| Automated tests | 52 unit tests passed at the pushed checkpoint. A prior run passed 34 QEMU scenarios across boot, provisioning, and installation. Three targeted QEMU cases passed after the Panda interlock change. These runs used virtual hardware and predate the Settings lifecycle draft. |
| Trial behavior | The committed companion patches defer overlay activation and the boot-logo installer to ordinary startup. The updater, Settings launch, and Panda startup wait until slot confirmation and cleanup. Both StarPilot branches were checked in isolated fixtures. Physical Panda and display behavior still needs bench evidence. |
| Owner's comma four | Read-only probes verified the `comma mici` partition layout and capacity, AGNOS identifiers, and the Wi-Fi profile format. Battery was discharging and the reported external inputs were offline. Positive external-power and parked signals remain unverified. |

### Local candidates and evidence

The latest packaged candidates are in `.work/recovery/trial-panda-candidate/`. The `.work` directory is ignored and is local to this workstation. These builds predate the Settings draft, use the local release key, and use the reserved endpoint `https://flash.example.org/ground-control`.

| Channel | Local StarPilot revision | Signed descriptor SHA-256 |
| --- | --- | --- |
| Stable | `c85702c2707c7693ccfe338089e253a952fefe69` | `7707b57cde9b6e743565ad8e5c4e35876a22804061a1972f4217cce9d95835ff` |
| Testing | `1174af2417f9d6a6354364e8e0aef0fa9dde0c77` | `badf86338e042e1d1cd80cf4765e32646083f9a4cb4848cb02387ef893b0392b` |

- Each signed recovery boot image was 65,591,296 bytes and fit the surveyed comma four's 64 MiB boot partitions. `qualification-layout.stable.json` and `qualification-layout.testing.json` in the candidate directory record the read-only layout check. The `qualification.*.json` hardware templates are still pending.
- `.work/recovery/model-binding-candidate/qualification-layout.tsv` is the original comma-four layout capture. `.work/admission-observations/` holds the read-only power and service observations.
- `.work/boot-lab/trial-updates-runtime-witness/boot-and-provision.log` and `qemu.log` contain the 20 boot/provisioning and 14 install results. `.work/recovery/trial-panda-candidate/qemu-trial.log` contains the three later trial checks.
- Current candidates pass `--verify-boot-signatures` and `--verify-checkout`. `--verify-recovery-tools` rejects them because they lack a bundled admission helper.

## Remaining tests and work

1. **Finish the Settings draft in a disposable systemd 255 VM.** Apply the common trial patch and each updated Settings patch to separate clean Stable and Testing clones. Check the actual transient command against dummy `comma.service` and `magic.service` units. Confirm the installer starts after `comma.service` is stopped, the display broker remains independent, and `comma.service` restarts after a normal Exit, a nonzero startup failure, and a killed installer. Test an accepted shutdown or reboot while Ground Control is active and verify that there is no intervening `comma.service` restart. Check that `--collect` permits a second launch without stale unit state. If the lifecycle differs from the draft, fix it before signing a replacement candidate.
2. **Qualify the live admission helper.** Capture paired observations for known external power and battery-only operation, and for known parked and onroad states on a controlled bench. Establish current, model-specific signals in normal AGNOS and independent recovery. Cover Factory and Settings handoffs and verify that userdata writers remain stopped during destructive work. Confirm the helper rejects stale, missing, and negative signals. During trial confirmation it must independently verify parked state and power while the StarPilot Panda daemon is held. See the [helper protocol and power notes](wireless-installation-plan.md#read-only-device-and-source-findings).
3. **Land the companion integrations and rebuild from the official channel heads.** The observed upstream heads were Stable `8809f9fdffc48efffd4d386127d96e86489adcb0` and Testing `bd86333c3b180e3ad7c73d7762e63928902f06a0`. The companion patches have been pushed to CommaFlash only. Coordinate the upstream StarPilot merges with the maintainers. Then rebuild each pinned checkout with the executable installer at `openpilot/starpilot/ground-control-installer` and the qualified helper. Use the same endpoint, release key, and helper in Factory, Settings, recovery, and their resume workers as applicable.
4. **Run the physical qualification matrix on sacrificial units.** Cover comma 3 (`tici`), 3X (`tizi`), and four (`mici`), both channels, Factory and Settings, and both slot directions. Also exercise independent recovery. Measure cold-boot acceptance and peak RAM, verify the startup gesture and display/touch/Wi-Fi when userdata is unavailable, verify reformat and separate recordings cleanup, and confirm exactly one restored Wi-Fi profile with automatic reconnection. Compare signed inactive-slot hashes and original-slot/`persist` preservation. Exercise interruption during partition write, userdata cleanup, checkout promotion, activation, first boot, and after format. Include failed-trial fallback, recovery re-entry, Panda startup after confirmation, and the USB fallback. Record each result against the exact signed candidate using the [device qualification procedure](wireless-installation-plan.md#device-qualification).
5. **Review the final release evidence.** Leave hardware report fields `null` until observed on the signed candidate, and record failures as `false`. Recheck the upstream channel head, signatures, checkout installer, recovery tools, admission identity, and serving bytes before an authorized activation. Verify the Pages release public key and release repository configuration. If the channel head moves or the candidate changes, regenerate the candidate and requalify it.

## Local commands for the next session

Run from the main checkout after resuming work.

```sh
git status -sb
git diff --check
docker run --rm --platform linux/arm64 --network none \
  -v "$PWD:/workspace:ro" ground-control-builder \
  python3 -m unittest discover -s ground_control -t .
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

See the [CI workflow](../.github/workflows/check.yml) for the ARM64 boot fixture build and QEMU run. Use the [qualification commands](wireless-installation-plan.md#device-qualification) to generate candidate-bound templates and validate the recorded layout and read-back evidence.
