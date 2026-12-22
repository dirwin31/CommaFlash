# Ground Control recovery options

## Start here

With a Ground Control recovery image installed on the booting slot, tap the screen five times as the device starts. Start tapping immediately. The early boot check extends its window once it sees a touch. An unfinished signed installation may take you directly to recovery review. On stock AGNOS 20.8.3 the same gesture opens the stock reset screen. Cancel it if you expected Ground Control.

The menu works on the device touchscreen. Factory Reset works offline. For downloads, connect to a Wi-Fi network with access to the selected source. The installer opened from running AGNOS uses the current connection. On comma four, swipe left for the second page and swipe down to go back.

| Choice | What happens after you review and confirm |
| --- | --- |
| Repair AGNOS | Write the selected branch's AGNOS to the inactive slot. Keep installed software and data. Use a compatible branch to avoid another update at boot. |
| Full Recovery | Flash the selected branch's AGNOS, clear userdata and cache and install its software. Optionally save Wi-Fi and SSH keys. |
| Factory Reset | Clear apps, accounts, network settings and internal recordings without downloading anything. Keep firmware, cache and any separate recording drive. Reboot into setup. |
| Advanced | Select individual operations using the table below. |
| Signed install | Install a signed Stable or Testing release with its own first-boot checks. Use this to install a release that includes Ground Control. |
| Reboot or Exit | Restart from early recovery or leave the installer when launched from running AGNOS. |

Repair and Full Recovery resolve live GitHub branches. Their boot images can replace Ground Control, even when the AGNOS version number stays the same. Only the signed channel uses the configured release server. Check the review screen for the exact target and erasure scope.

Factory Reset uses file deletion on an existing validated filesystem. It does not reformat damaged userdata or remove old settings in cache. Advanced with **Delete old data** alone also clears cache. The installer leaves the protected persist partition alone. If the recovery image cannot boot, or neither the verified Wi-Fi cache nor an installed system can supply networking, have USB recovery available.

## Advanced

On comma four, swipe left for SSH, Wi-Fi, Signed install and Review. Tap a selected SSH account or network again to clear it. Turning off **Delete old data** clears all three optional setup choices.

| Flash AGNOS | Delete old data | Result after confirmation |
| --- | --- | --- |
| On | Off | Write and verify the inactive slot. Keep the installed software, settings and recordings. |
| Off | On | Keep the current firmware. Clear userdata and cache, then apply any selected setup options. |
| On | On | Verify the inactive slot, clear userdata and cache, apply setup options and select the verified slot. |
| Off | Off | Review is disabled. |

**Delete old data** removes installed software, accounts, keys, network profiles and internal recordings. It preserves a separate recording drive. Back up data first. Deletion is file-based and does not securely sanitize storage. Wireless GitHub recovery requires mountable userdata and cache, stopped writers and enough free staging space for the expanded images and checkout before cleanup.

## GitHub recovery

Choose **Source** for StarPilot Stable, Testing or Other. For Other, enter the owner of a public GitHub openpilot repository and the exact branch. The review shows the resolved repository and commit, including any rename. Check them carefully. A fork can supply both AGNOS and the application, take control of the device, read secrets and replace Ground Control. The installer checks image hashes and requires a bootloader matching StarPilot Stable, comma's release branch for the model or, on comma 3X and four, a known earlier comma chain. These checks do not authenticate a fork as a StarPilot release.

When deleting old data, choose any combination of the following.

- **Install StarPilot** or **Install fork** checks out the reviewed commit and its pinned public GitHub submodules. Git LFS files are downloaded and verified. Private repositories are unsupported. If keeping AGNOS, verify the selected branch works with the installed version. Without a software install, the device returns to setup.
- **Pre-load SSH key** grants access to the selected GitHub account's public keys fetched at review. Verify the username and key count before confirming.
- **Save Wi-Fi** stores the entered WPA2 network on the next boot. The current download connection is independent of this setting.

Choose **Review**, check each operation and slide to confirm. On comma four, swipe through the review and tap **Continue** to reach the slider. Downloads can be cancelled before writes begin. Keep power connected until completion and reboot when prompted.

GitHub recovery does not resume automatically or verify first-boot health. Interrupting deletion can leave userdata incomplete even if the original AGNOS slot remains bootable. Keep USB recovery available. Pending signed installations and malformed recovery markers block this path.

## Signed install

Choose **Signed install** for the separate signed StarPilot flow. This flow uses a signed release descriptor, erases data as shown on its review screen, restores the connected Wi-Fi profile and supports interrupted installation and first-boot checks. The GitHub options do not apply to it.
