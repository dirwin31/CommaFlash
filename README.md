# StarPilot USB Recovery

Browser recovery for AGNOS-compatible comma devices. It uses the pinned [comma USB programmer](https://github.com/commaai/flash) and the current AGNOS version and hardware manifests from the selected StarPilot branch. The @commaai/qdl library is MIT licensed.

To test the live AGNOS downloads on a running comma over SSH, use the [download-only checker](docs/agnos-download-check.md). It verifies all seven images in memory and leaves the device running.

```sh
bun install --frozen-lockfile
bun test
bun run build
python3 -m http.server 8719 --bind 127.0.0.1 --directory dist
```

Open http://127.0.0.1:8719/ in desktop Chrome. All selected recovery operations run in one QUSB_BULK connection. Flash AGNOS alone preserves userdata. Delete old data erases only verified cache and userdata partitions and writes a clean ext4 filesystem. The page can include the chosen StarPilot branch and optional GitHub public keys and WPA2 Personal Wi-Fi settings. AGNOS applies the saved settings and starts the installed branch on first boot. The Wi-Fi password stays in the browser, which derives the key used by the comma. The flasher leaves persist alone.

The standalone **Operation Mayday** page is available at [mayday.firestar.link](https://mayday.firestar.link/). Build it with `bun run build:mayday` and serve `dist/mayday` to test locally. It runs against a normally booted comma. Leave the comma running on wall or car power. If you use car power, stay parked. Turn on **Enable ADB** in Settings → Developer and connect the USB data port to your computer or Android phone. Use Chrome on Android. The option switches the Git update URL for an older official Stable or Testing checkout, then requests a restart. It leaves software, AGNOS, settings, and recordings in place. Wait for the reboot, then check for updates in Settings → Software. Turn off ADB if you enabled it for this step. Once the newer release is installed, its updater switches between GitHub and GitLab automatically.

Clean userdata bundles are published by the GitHub Actions workflow and served by the Cloudflare Pages worker. AGNOS manifests and install bundles use the same revision. The page stages and verifies the bundle and all selected AGNOS images before any writes. For local testing, use `scripts/build-offline-userdata.py` and `scripts/pack-offline-userdata.py` to create files under `dist/bundles/<revision-or-clean>/<sectors>/`. Stock userdata sizes backed by the supplied bundles are 30, 89, and 90 GiB.

AGNOS recovery is available for comma 3, comma 3X, and current AGNOS models. Older devices running NEOS use a different flow.

Use the small **Other** checkbox beneath Branch to install a public GitHub fork. Enter the owner of its `openpilot` repository (renamed repositories work if GitHub retains the redirect) and an exact branch name. The browser resolves the AGNOS manifest and stages Git objects for the branch and its pinned public GitHub submodules. This clean-install path supports up to 1 GiB of Git pack data. Separate downloads such as Git LFS objects are outside that bundle. AGNOS flashing requires a boot chain compatible with the connected hardware.

The expandable connection guide uses the device photos, port diagrams, and Zadig screenshots from [comma.ai’s flashing guide source](https://github.com/commaai/flash/tree/d604aa7490be4bc2bc53da128bd05dd597427cd5/src/assets).
