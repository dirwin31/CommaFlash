import { Adb, AdbDaemonTransport } from '@yume-chan/adb';
import AdbWebCredentialStore from '@yume-chan/adb-credential-web';
import { AdbDaemonWebUsbDevice, AdbDaemonWebUsbDeviceManager } from '@yume-chan/adb-daemon-webusb';

const MIRROR = 'https://gitlab.com/StarPilotHQ/starpilot.git';
const asShellArgument = value => "'" + value.replaceAll("'", "'\"'\"'") + "'";
const PARKED = '[ "$(cat /data/params/d/IsOffroad 2>/dev/null)" = 1 ] && [ "$(cat /data/params/d/IsEngaged 2>/dev/null)" = 0 ]';

export const ADD_MIRROR = `
fail() { printf '%s\\n' "$1"; exit 1; }
[ -f /AGNOS ] && cd /data/openpilot || fail UNSUPPORTED
case "$(tr -d '\\000' </sys/firmware/devicetree/base/model)" in
  'comma tici'|'comma tizi'|'comma mici') ;;
  *) fail UNSUPPORTED ;;
esac
${PARKED} || fail PARK_REQUIRED
[ "$(git rev-parse --show-toplevel 2>/dev/null)" = "$(pwd -P)" ] || fail UNSUPPORTED
case "$(git symbolic-ref --short HEAD 2>/dev/null)" in
  stable|testing) ;;
  *) fail UNSUPPORTED_BRANCH ;;
esac
origin=$(git config --local --get-all remote.origin.url) || fail UNSUPPORTED_ORIGIN
case "$(printf %s "$origin" | tr A-Z a-z)" in
  'https://github.com/starpilothq/starpilot.git'|'https://github.com/starpilothq/starpilot'|\
  'https://github.com/starpilothq/openpilot.git'|'https://github.com/starpilothq/openpilot'|\
  'https://github.com/firestar5683/starpilot.git'|'https://github.com/firestar5683/starpilot'|\
  'https://github.com/firestar5683/openpilot.git'|'https://github.com/firestar5683/openpilot'|\
  '${MIRROR.toLowerCase()}') ;;
  *) fail UNSUPPORTED_ORIGIN ;;
esac
[ "$(git remote get-url origin)" = "$origin" ] || fail UNSUPPORTED_ORIGIN
if git cat-file -e HEAD:openpilot/starpilot/software/update_sources.py 2>/dev/null; then
  printf '%s\\n' ALREADY_SUPPORTED
  exit 0
fi
[ ! -e /data/safe_staging/finalized/.overlay_consistent ] || fail UPDATE_READY
${PARKED} || fail PARK_REQUIRED
if [ "$origin" != '${MIRROR}' ]; then
  git config --local remote.origin.url '${MIRROR}' && sync "$(git rev-parse --git-path config)" || fail SAVE_FAILED
fi
[ "$(git remote get-url origin)" = '${MIRROR}' ] || fail SAVE_FAILED
printf '%s\\n' MIRROR_SAVED
`;

const messages = {
  UNSUPPORTED:'Mayday could not find a supported StarPilot checkout on this comma.',
  UNSUPPORTED_BRANCH:'Mayday could not find Stable or Testing as the installed Git branch.',
  UNSUPPORTED_ORIGIN:'Mayday could not recognize this checkout’s update URL as an official StarPilot source.',
  PARK_REQUIRED:'Park your car and wait for your comma to go off-road, then try again.',
  UPDATE_READY:'Your comma already has an update ready. Install it from the Software screen first.',
  SAVE_FAILED:'Ground Control could not save the update URL. Retry the mirror option.',
};

const USB_FILTER = {vendorId:0x04d8, productId:0x1234};
async function bounded(operation, message, milliseconds = 15000) {
  let timer;
  try {
    return await Promise.race([operation, new Promise((_, reject) => {
      timer = setTimeout(() => reject(new Error(message)), milliseconds);
    })]);
  } finally {
    clearTimeout(timer);
  }
}

export async function connectMirrorUsb(device, status, timeout = 20000) {
  status('Opening USB. On Android, tap Allow if Chrome asks for USB access.', 'Opening USB…');
  if (!device.raw.opened) {
    await bounded(device.raw.open(), 'USB access did not finish. Close any USB prompt, unplug the data cable, then reconnect and retry.', timeout);
  }
  status('Access granted. Connecting to the comma’s ADB interface.', 'Opening ADB…');
  try {
    return await bounded(device.connect(), 'The USB interface did not respond. Reconnect the data cable and retry.', timeout);
  } catch (error) {
    if (error instanceof AdbDaemonWebUsbDevice.DeviceBusyError) {
      throw new Error('The USB interface is in use. Close other ADB tools or USB tabs, then retry.', {cause:error});
    }
    throw error;
  }
}

export async function runMirrorScript(adb) {
  const script = asShellArgument(ADD_MIRROR);
  const command = `if [ "$(id -u)" = 0 ]; then exec /usr/sbin/runuser -u comma -- /bin/sh -c ${script}; else exec /bin/sh -c ${script}; fi`;
  // ADB chunks shell input, while the command used to open a shell must fit in one packet.
  const process = await adb.subprocess.noneProtocol.spawn(['/bin/sh']);
  const input = process.stdin.getWriter();
  try {
    const [output] = await Promise.all([
      new Response(process.output).text(),
      input.write(new TextEncoder().encode(command + '\n')),
    ]);
    return output;
  } finally {
    input.releaseLock();
  }
}

export async function addMirror(status) {
  const manager = AdbDaemonWebUsbDeviceManager.BROWSER;
  status('Choose Linux USB Gadget and tap Connect if shown. On Android, keep the phone unlocked and approve Chrome’s separate USB access prompt.', 'Waiting for USB selection…');
  const filters = [USB_FILTER];
  const permitted = await bounded(manager.getDevices({filters}), 'Chrome did not return the connected USB devices. Reconnect the data cable and retry.');
  const device = permitted.length === 1 ? permitted[0] : await bounded(manager.requestDevice({filters}),
    'Chrome did not finish USB selection. Mayday has not changed your comma. Close the USB prompt, reconnect the data cable, and try again. If it still stalls on Android, use a computer.', 45000);
  if (!device) throw new Error('No comma selected. Enable ADB on your comma, then connect its USB data port.');
  let adb;
  try {
    const connection = await connectMirrorUsb(device,status);
    status('Waiting for ADB. If the comma asks to allow USB debugging, approve it.', 'Waiting for ADB…');
    const transport = await bounded(AdbDaemonTransport.authenticate({
      serial:device.serial, connection, credentialStore:new AdbWebCredentialStore('Ground Control'),
    }), 'The comma’s ADB service did not respond. Unplug the USB data cable and reboot the comma. Once it’s back on, confirm Enable ADB is on, reconnect the cable, and retry. You can also restart ADB by turning Enable ADB off and back on while the cable is unplugged.', 30000);
    adb = new Adb(transport);
    const shell = command => adb.subprocess.noneProtocol.spawnWaitText(command);
    status('Checking your StarPilot install and adding the mirror', 'Adding mirror…');
    const result = (await bounded(runMirrorScript(adb), 'The comma did not confirm the change. Retry to check it.')).trim().split(/\r?\n/).at(-1);
    if (result === 'ALREADY_SUPPORTED') {
      status('Your StarPilot updater already supports GitHub and GitLab.');
      return;
    }
    if (result !== 'MIRROR_SAVED') throw new Error(messages[result] ?? 'The comma did not confirm the change. Retry to check it.');

    status('Mirror saved. Requesting a restart.', 'Restarting…');
    try {
      const reply = await bounded(shell(`${PARKED} && sudo -n systemctl --no-block reboot && printf '%s\\n' RESTART_REQUESTED`), 'Restart was not confirmed.', 5000);
      if (reply.trim() === 'RESTART_REQUESTED') {
        status('Mirror saved. Wait for the reboot, then check for updates in Settings → Software. Turn off ADB if you enabled it for this step.');
        return;
      }
    } catch {
      // Closing USB may be the first visible sign that reboot started.
    }
    status('Mirror saved. If your comma has not restarted, restart it normally. Then check for updates in Settings → Software and turn off ADB if you enabled it for this step.');
  } finally {
    if (adb) await bounded(adb.close(),'ADB close timed out.',2000).catch(() => {});
    if (device.raw.opened) await bounded(device.raw.close(),'USB close timed out.',2000).catch(() => {});
  }
}
