# Run as root over SSH with the verified installer on stdin.
set -eu
umask 077
dir=$(mktemp -d /tmp/ground-control.XXXXXXXX)
cat > "$dir/installer"
printf '%s  %s\n' "$1" "$dir/installer" | sha256sum -c -
chmod 700 "$dir/installer"
test "$(cat /data/params/d/IsOffroad)" = 1
systemctl is-active --quiet comma.service
systemd-run --no-block --collect --unit=ground-control-installer \
  --property=Conflicts=comma.service --property=After=comma.service \
  "--property=ExecStopPost=-/bin/sh -c '/usr/bin/systemctl reset-failed comma.service; exec /usr/bin/systemctl --no-block --job-mode=fail start comma.service'" \
  "$dir/installer"
