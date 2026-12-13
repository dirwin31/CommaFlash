# Run as root over SSH with the verified installer or screen preview on stdin.
set -eu
umask 077
case "${2:-installer}" in
  installer) unit=ground-control-installer ;;
  preview)
    unit=ground-control-preview
    test "$(cat /VERSION)" = 20.8.3
    test "$(tr -d '\000' < /sys/firmware/devicetree/base/model)" = "comma mici"
    for marker in /cache/ground-control/pending /data/.ground-control/transaction.json; do
      test ! -e "$marker" && test ! -L "$marker" || exit 1
    done
    ;;
  *) exit 2 ;;
esac
dir=$(mktemp -d /tmp/ground-control.XXXXXXXX)
cat > "$dir/installer"
printf '%s  %s\n' "$1" "$dir/installer" | sha256sum -c -
chmod 700 "$dir/installer"
test "$(cat /data/params/d/IsOffroad)" = 1
systemctl is-active --quiet comma.service
systemd-run --no-block --collect --unit="$unit" \
  --property=Conflicts=comma.service --property=After=comma.service \
  "--property=ExecStopPost=-/bin/sh -c '/usr/bin/systemctl reset-failed comma.service; exec /usr/bin/systemctl --no-block --job-mode=fail start comma.service'" \
  "$dir/installer"
