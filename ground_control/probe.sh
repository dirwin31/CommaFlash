#!/bin/sh
# Read-only. Run locally on AGNOS or stream over an existing SSH connection.
set -eu

admission_observations() {
  printf 'uptime_start_seconds=%s\n' "$(cut -d ' ' -f 1 /proc/uptime)"
  for supply in /sys/class/power_supply/*; do
    [ -d "$supply" ] || continue
    printf '%s' "${supply##*/}"
    for attribute in type online present status usb_type real_type typec_mode typec_power_role input_suspend voltage_now current_now; do
      [ -r "$supply/$attribute" ] || continue
      value=$(cat "$supply/$attribute" 2>/dev/null) || continue
      printf ' %s=%s' "$attribute" "$value"
    done
    printf '\n'
  done
  for port in /sys/class/typec/port*; do
    [ -d "$port" ] || continue
    for attribute in power_role data_role power_operation_mode; do
      [ -r "$port/$attribute" ] || continue
      value=$(cat "$port/$attribute" 2>/dev/null) || continue
      printf '%s %s=%s\n' "${port##*/}" "$attribute" "$value"
    done
  done
  printf '\nINA power monitors\n'
  for monitor in /sys/class/hwmon/hwmon*; do
    [ -r "$monitor/name" ] || continue
    name=$(cat "$monitor/name") || continue
    case "$name" in ina2*) ;; *) continue ;; esac
    printf '%s name=%s' "${monitor##*/}" "$name"
    for attribute in in1_input curr1_input power1_input update_interval; do
      [ -r "$monitor/$attribute" ] || continue
      value=$(cat "$monitor/$attribute" 2>/dev/null) || continue
      printf ' %s=%s' "$attribute" "$value"
    done
    printf '\n'
  done
  printf '\nPanda SPI binding\n'
  for spi in /sys/bus/spi/devices/*; do
    [ -r "$spi/modalias" ] || continue
    [ "$(cat "$spi/modalias")" = "spi:panda" ] || continue
    printf '%s\n' "${spi##*/}"
  done
  printf '\nAGNOS service state\n'
  if command -v systemctl >/dev/null 2>&1; then
    for unit in comma.service power_monitor.service power_drop_monitor.service; do
      printf '%s\n' "$unit"
      if state=$(systemctl show --property=LoadState,ActiveState,SubState,MainPID,ControlGroup -- "$unit"); then
        printf '%s\n' "$state"
        group=$(printf '%s\n' "$state" | sed -n 's/^ControlGroup=//p')
      else
        group=
      fi
      populated=unknown
      case "$group" in
        ""|/) ;;
        /*)
          if [ -r "/sys/fs/cgroup$group/cgroup.events" ]; then
            populated=$(awk '
              $1 == "populated" { rows++; if (NF == 2 && $2 ~ /^[01]$/) value = $2 }
              END { if (rows != 1 || value == "") exit 1; print value }
            ' "/sys/fs/cgroup$group/cgroup.events" 2>/dev/null) || populated=unknown
          fi
          for tree in /sys/fs/cgroup /sys/fs/cgroup/systemd; do
            members="$tree$group/cgroup.procs"
            [ -r "$members" ] || continue
            if count=$(awk 'END { print NR }' "$members" 2>/dev/null); then
              printf 'direct_cgroup_members=%s\n' "$count"
            fi
            break
          done
          ;;
      esac
      printf 'subtree_populated=%s\n' "$populated"
    done
  else
    printf 'systemd=unavailable\n'
  fi
  printf 'display_socket='
  if [ -S /tmp/drmfd.sock ]; then printf 'present\n'; else printf 'absent\n'; fi
  printf 'qualified_admission_helper='
  if [ -x /usr/libexec/ground-control-admission ]; then printf 'present\n'; else printf 'absent\n'; fi
  if [ -r /data/params/d/IsOffroad ]; then
    printf 'stored_offroad=%s\n' "$(cat /data/params/d/IsOffroad)"
  fi
  if [ -r /sys/class/rtc/rtc0/date ]; then
    printf 'rtc_date=%s\n' "$(cat /sys/class/rtc/rtc0/date)"
  fi
  printf 'uptime_end_seconds=%s\n' "$(cut -d ' ' -f 1 /proc/uptime)"
}

case "${1:-}" in
  --qualification-layout)
    slot=$(awk '{ for (i = 1; i <= NF; i++) if ($i ~ /^androidboot\.slot_suffix=/) print $i }' /proc/cmdline)
    case "$slot" in
      androidboot.slot_suffix=_a|androidboot.slot_suffix=_b) slot=${slot##*_} ;;
      *) printf 'Could not identify one running AGNOS slot\n' >&2; exit 1 ;;
    esac
    model=$(tr -d '\000\n' </sys/firmware/devicetree/base/model)
    printf 'ground-control-layout\t1\nmodel\t%s\nrunning_slot\t%s\n' "$model" "$slot"
    for partition in /sys/class/block/*; do
      [ -f "$partition/partition" ] || continue
      entry=$(readlink -f "$partition")
      parent=${entry%/*}
      label=$(sed -n 's/^PARTNAME=//p' "$entry/uevent")
      case "$label" in
        xbl_[ab]|xbl_config_[ab]|abl_[ab]|aop_[ab]|devcfg_[ab]|boot_[ab]|system_[ab]) ;;
        *) label= ;;
      esac
      printf 'partition\t%s\t%s\t%s\t%s\t%s\t%s\n' "${entry##*/}" "${parent##*/}" \
        "$(cat "$entry/dev")" "$(cat "$entry/start")" "$(cat "$entry/size")" "$label"
    done
    awk '!seen[$3]++ { printf "mount\t%s\n", $3 }' /proc/self/mountinfo
    exit
    ;;
  --admission-observations)
    printf 'ground-control-admission-observations 1\n'
    printf 'model='
    tr -d '\000\n' </sys/firmware/devicetree/base/model
    printf '\n'
    admission_observations
    exit
    ;;
  "") ;;
  *) printf 'Usage: probe.sh [--qualification-layout|--admission-observations]\n' >&2; exit 1 ;;
esac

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
if test -d /data/openpilot; then
  printf '\nCheckout mount\n'
  findmnt --target /data/openpilot -n -o TARGET,SOURCE,FSTYPE,OPTIONS || true
fi
printf '\nAvailable data space and inodes\n'
df -k /data
df -i /data
printf '\nActive connection types\n'
nmcli -t -f TYPE,DEVICE connection show --active
printf '\nInstaller and launcher availability\n'
for file in /usr/comma/setup /usr/comma/comma.sh /data/continue.sh /data/openpilot/launch_openpilot.sh; do
  if test -f "$file"; then stat -c '%a %U %n' "$file"; fi
done
printf '\nPower and boot evidence\n'
admission_observations
printf '\nRequired commands\n'
command -v python3 openssl nmcli abctl
openssl version
