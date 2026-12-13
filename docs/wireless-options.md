# Ground Control recovery options

After Wi-Fi selection, choose the operations to perform. On comma four, swipe left to see the second page with SSH, Wi-Fi, Signed install and Review. Tap a selected SSH account or network again to clear it. Turning off **Delete old data** clears all three optional setup choices.

| Flash AGNOS | Delete old data | Result after confirmation |
| --- | --- | --- |
| On | Off | Write and verify the inactive slot. Keep the installed software, settings and recordings. |
| Off | On | Keep the current firmware. Clear userdata and cache, then apply any selected setup options. |
| On | On | Verify the inactive slot, clear userdata and cache, apply setup options and select the verified slot. |
| Off | Off | Review is disabled. |

**Delete old data** removes installed software, accounts, keys, network profiles and internal recordings. It preserves a separate recording drive. Back up data first. Deletion is file-based and does not securely sanitize storage. Wireless GitHub recovery requires mountable userdata and cache, stopped writers and enough free staging space for the expanded images and checkout before cleanup.

## GitHub recovery

Choose **Source** for StarPilot Stable, Testing or Other. For Other, enter the owner of a public GitHub openpilot repository and the exact branch. The review shows the resolved repository and commit, including any rename. Check them carefully. A fork can supply both AGNOS and the application, take control of the device, read secrets and replace Ground Control. The installer checks image hashes and hardware bootloader compatibility. These checks do not authenticate a fork as a StarPilot release.

When deleting old data, choose any combination of the following.

- **Install StarPilot** or **Install fork** checks out the reviewed commit and its pinned public GitHub submodules. Git LFS downloads and private repositories are unsupported. If keeping AGNOS, verify the selected branch works with the installed version. Without a software install, the device returns to setup.
- **Pre-load SSH key** grants access to the selected GitHub account's public keys fetched at review. Verify the username and key count before confirming.
- **Save Wi-Fi** stores the entered WPA2 network on the next boot. The current download connection is independent of this setting.

Choose **Review**, check each operation and slide to confirm. On comma four, swipe through the review and tap **Continue** to reach the slider. Downloads can be cancelled before writes begin. Keep power connected until completion and reboot when prompted.

GitHub recovery does not resume automatically or verify first-boot health. Interrupting deletion can leave userdata incomplete even if the original AGNOS slot remains bootable. Keep USB recovery available. Pending signed installations and malformed recovery markers block this path.

## Signed install

Choose **Signed install** for the separate signed StarPilot flow. This flow uses a signed release descriptor, erases data as shown on its review screen, restores the connected Wi-Fi profile and supports interrupted installation and first-boot checks. The GitHub options do not apply to it.
