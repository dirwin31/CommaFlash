# Check live AGNOS downloads over SSH

Run this on a parked comma with power and internet access. Use Wi-Fi with enough data allowance. A successful AGNOS 20.8.3 check downloads about 560 MB. A failed mirror can increase usage. The checker runs as the ordinary `comma` account and leaves StarPilot running. Progress appears in your SSH terminal.

## Build on your computer

From the repository root, build the ARM64 tool. Skip the first command if the builder image already exists.

```sh
docker build --platform linux/arm64 -t ground-control-builder -f ground_control/recovery/Dockerfile .
mkdir -p .work/download-check
docker run --rm --platform linux/arm64 --network none \
  -v "$PWD/ground_control:/workspace/ground_control:ro" \
  -v "$PWD/.work/download-check:/out" ground-control-builder \
  python3 -B -m ground_control.build_download_check /out/ground-control-check
```

## Run on the device

Replace the example IP with the comma's Wi-Fi address. SSH authentication must already work.

```sh
COMMA_IP=192.168.1.100
scp .work/download-check/ground-control-check "comma@$COMMA_IP:/tmp/ground-control-check"
ssh -t "comma@$COMMA_IP" 'chmod 700 /tmp/ground-control-check && /tmp/ground-control-check --channel stable'
```

To check Testing, change `--channel stable` to `--channel testing`. Each run fetches fresh metadata and downloads the full set. Press Ctrl+C to stop. The tool keeps no image files or partial downloads. Remove the uploaded executable when finished.

```sh
ssh "comma@$COMMA_IP" 'rm -f /tmp/ground-control-check'
```

## Interpret the result

Look for **PASS  All 7 images verified** and exit status zero. The checker detects comma 3, 3X or four from the device tree. It resolves the StarPilot branch once and reads the version and both hardware manifests at that commit. It uses the same image URLs as the browser recovery flow, including declared fallback mirrors. Each image is streamed through XZ decompression and the installer's sparse-image decoder. Verification checks the decoded SHA-256, expanded byte count and raw SHA-256 against the selected manifest. The checker discards output in RAM. A failed source restarts that image on the next mirror. Exhausted sources stop the check with an error.

This checks the stock AGNOS files supplied through the HTTPS StarPilot manifests. It does not authenticate a signed Ground Control release, fetch the StarPilot checkout, test the custom recovery boot image, change boot slots, flash anything or reboot. A passing result confirms the downloads and image decoding on the running OS. Cold recovery networking and physical boot behavior need separate tests.

## Reproduce in a stock AGNOS container

Use an imported stock ARM64 AGNOS image. The container needs outbound HTTPS for public downloads. There is no local release server or device connection. The simulation flag selects a model when the device tree is absent. It cannot override a detected model.

```sh
docker run --rm --read-only --user comma --cap-drop ALL --security-opt no-new-privileges \
  --memory=256m -v "$PWD/.work/download-check/ground-control-check:/check:ro" \
  ground-control-agnos-stock:20.8.3 /check --model 'comma mici' --channel stable
```

The model identifiers are `comma tici` for comma 3, `comma tizi` for 3X and `comma mici` for four.
