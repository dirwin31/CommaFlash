# Comma four private install rehearsal

This Mac has two signed AGNOS 20.8.3 candidates under `.work/bench-four-20.8.3`. Both contain a custom recovery boot image, strict pending-marker validation, the signed Wi-Fi archive and the updated touch UI. The boot image differs from stock. Keep the earlier `.work/bench-four` directory in place because the new build reuses its local certificates and signing inputs. The companion StarPilot checkouts use the previously integrated snapshots, so the Testing label does not imply the latest upstream code.

| Channel | StarPilot base | Signed revision shown on the device |
| --- | --- | --- |
| Stable | 8809f9fdff | 6f230abf44 |
| Testing | 63205196e1 | f80ab72d84 |

**Hardware recovery is unproven.** Keep the in-use comma at the read-only check. Reserve the destructive test for a dedicated device you can lose. A failed boot or erased userdata can leave you without a working device, even if the old slot boots. Have the [official comma four recovery instructions](https://comma.ai/support/comma-four-common-issues), a USB data cable and [stock flasher](https://flash.comma.ai/) available independently. Do not rely on SSH surviving.

## Start with the screen preview

On this prepared Mac, park the comma four, keep it offroad on stable power and verify that its SSH address is still `192.168.35.249`. This command temporarily stops StarPilot and starts the screen preview. Stay parked until the normal StarPilot UI returns.

```sh
./scripts/bench-four preview
```

The preview checks the device model, AGNOS 20.8.3 and offroad state before requesting the service handoff. It simulates networks, release metadata, writing and reboot. Use made-up credentials. It does not need the private HTTPS server. On comma four, swipe down from the main menu to leave or swipe left and tap **Exit**. The preview also closes after five idle minutes.

| Try | Expected result |
| --- | --- |
| Repair AGNOS | Pick a network and source. Review must say that user data is kept. |
| Full Recovery | Choose Other, enter an owner and branch, optionally set SSH and Wi-Fi, and review the exact choices and erasure warning. |
| Factory Reset | Open the review directly, without a network prompt. It keeps AGNOS and cache. |
| Advanced | Check that disabling deletion clears software install, SSH and Wi-Fi. |
| Signed install | Swipe left from the main menu, pick the network and Stable, then inspect the trial installation review. |

Try a partial slide and release. It must cancel. A full leftward slide in the preview only simulates the operation. Check that one swipe advances one page, Back discards incomplete input and StarPilot returns after Exit. The preview cannot test the physical five-tap trigger.

## Test results

| Check | Result |
| --- | --- |
| Python tests | 116/116 passed on the PR branch |
| ARM64 QEMU | Ten scenarios passed, including five-tap entry, normal boot with fewer taps, malformed markers, reset, repair, full recovery with a fixture fork and signed trial checks |
| Stable download and staging | Passed |
| Testing download and staging | Passed |
| Signed release verification | Passed for both channels |
| Previously captured comma four partition layout | Passed for both channels |
| Physical flashing and recovery | Untested |

## Before opening the installer

Keep the comma offroad on reliable power throughout, with no ignition changes or scheduled power-off. Back up recordings, software and settings elsewhere. Confirm the backups are readable. Use a trusted Wi-Fi network with internet access, client-to-client traffic and no captive portal. The Mac needs Docker Desktop running, power and sleep disabled. Keep the lid open. Allow incoming TCP 8443 on that private network only.

Run from this checkout on the prepared Mac. Run each command separately.

### 1. Verify the local package

```sh
./scripts/bench-four verify
```

`verify` checks local file hashes, installer equality and certificate expiry. It runs offline.

### 2. Start the private Docker server

```sh
./scripts/bench-four start
```

`start` publishes the read-only Docker site at `https://192.168.35.10:8443/ground-control`. Anyone with network access to that port can download the releases while it runs. The TLS key is outside the document root. The release signing key stays off the server.

### 3. Run read-only checks on the comma

```sh
./scripts/bench-four check
```

`check` uses the existing SSH identity `~/.ssh/comma_github` and known host for `comma@192.168.35.249`. It reads the model, version, offroad flag, services, Wi-Fi, mounts, pending state, free space and partition layout. It compares the served channel files, descriptors, signatures and installer with local hashes. Reports go to `.work/bench-four-20.8.3/out/current-*.json`. No installer is launched. A failed check means stop and investigate. Preserve any existing recovery state.

The current private certificate expires on 12 December 2027 at 04:30 UTC. Both clients pin trust to the configured host and port. Changing the server IP requires a new certificate, new builds and new signatures. Keep the ignored bundle and its keys private. A fresh clone lacks these files. The remaining stock AGNOS images come from external mirrors. Keep this Mac available for future recovery with this build.

**Stop here on your everyday device.** Run step 5 to close the server after the checks.

## 4. Open the real installer on a dedicated bench device

The launcher targets the exact SSH host above. For a different bench unit, update the SSH target in the launcher and verify its host key independently. Never bypass host verification.

```sh
./scripts/bench-four open
```

Type `OPEN REAL INSTALLER` only when ready. This repeats the checks, copies the installer to a private temporary directory, verifies its hash and requests a systemd handoff from the driving UI. A queued launch is not proof that the screen appeared. Service startup may take time.

1. Swipe left on the main menu and choose **Signed install**, then the active Wi-Fi card and **Stable**. **Avoid Repair AGNOS and Full Recovery during this initial installation.** They resolve live GitHub branches and may install a boot image without Ground Control. Verify the model, AGNOS 20.8.3, revision `6f230abf44` and the displayed slot change against the fresh report. Stop on any mismatch or unexpected resume screen.
2. To leave without installing, back out of the review and channel pages, then swipe down from the main menu. Check that the normal UI returns.
3. For the destructive trial, swipe through the review pages and tap **Continue**. **The final right-to-left erase slider authorizes installation.** Expect loss of software, recordings, settings, accounts, SSH keys and other saved Wi-Fi networks. The installer intends to keep the active Wi-Fi profile.
4. Leave power and networking connected through staging, writing and reboot. Follow on-screen prompts. Do not force a slot switch, delete markers or interrupt a write. Photograph errors and preserve the server logs with `docker logs ground-control-four` before stopping it.
5. Verify the expected revision, healthy offroad UI, Wi-Fi and a subsequent normal boot before recording success. Verify the boot slot against the report after restoring access. A successful install alone leaves broken-system recovery, cold recovery networking and interrupted-write behavior unproven.

### Check early recovery on the new boot image

After the first healthy signed boot, restart and tap the screen five times immediately during startup. Expect the Ground Control menu. If the stock factory reset appears, cancel it. Check that **Factory Reset** reaches review without Wi-Fi, then back out. Check Wi-Fi scanning from **Repair AGNOS** and back out without sliding. Swipe left at the main menu and choose **Reboot**. Verify the installed fork returns on an untouched boot.

Record the boot slot, channel, revision, network result and any error message. Never photograph password entry. An actual reset loses the installed software and SSH access. A live GitHub flash may remove five-tap recovery. Reserve those trials for separate destructive tests with a verified USB fallback.

## 5. Stop the private Docker server

Wait until all checks, installation or recovery activity has finished. Save any logs you need before stopping the server.

```sh
./scripts/bench-four stop
```

## Evidence from Docker

Both packages passed signed export and checks against a previously captured comma four layout. The installer client staged Stable and the recovery client staged Testing under stock AGNOS in disposable directories. Each verified all seven raw images, reconstructed the checkout, checked first-boot support and verified the Wi-Fi cache. See `.work/bench-four-20.8.3/logs` for results and `.work/bench-four-20.8.3/out/template-*.json` for the remaining hardware checks. No physical partition writes, bootloader acceptance, live SSH launch or LAN port publication were tested in this run.
