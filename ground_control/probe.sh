#!/bin/sh
# Read-only. Run locally on AGNOS or stream over an existing SSH connection.
set -eu

printf 'Architecture\n'
uname -m
printf '\nDevice model\n'
tr -d '\000' </sys/firmware/devicetree/base/model
printf '\nAGNOS version\n'
cat /VERSION
printf '\nRunning slot\n'
abctl --boot_slot
printf '\nPartition layout\n'
for name in xbl xbl_config abl aop devcfg boot system; do
  for slot in a b; do
    label="${name}_${slot}"
    node="$(readlink -f "/dev/disk/by-partlabel/$label" || true)"
    if test -b "$node"; then
      lsblk -bdno KNAME,SIZE "$node" | awk -v label="$label" '{ print label, $0 }'
    fi
  done
done
printf '\nMounts\n'
for mount in /data /data/media /cache /persist; do
  findmnt --mountpoint "$mount" -n -o TARGET,SOURCE,FSTYPE,OPTIONS || true
done
printf '\nAvailable data space and inodes\n'
df -k /data
df -i /data
printf '\nActive connection types\n'
nmcli -t -f TYPE,DEVICE connection show --active
printf '\nInstaller and launcher availability\n'
for file in /usr/comma/setup /usr/comma/comma.sh /data/continue.sh /data/openpilot/launch_openpilot.sh; do
  if test -f "$file"; then stat -c '%a %U %n' "$file"; fi
done
printf '\nRequired commands\n'
command -v python3 openssl nmcli abctl
openssl version
