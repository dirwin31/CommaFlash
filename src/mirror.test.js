import { expect, test } from 'bun:test';
import { mkdirSync, mkdtempSync, readFileSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { ADD_MIRROR, connectMirrorUsb, runMirrorScript } from './mirror.js';

const github = 'https://github.com/starpilothq/openpilot.git';
const legacyGitHub = 'https://github.com/firestar5683/openpilot';
const gitlab = 'https://gitlab.com/StarPilotHQ/starpilot.git';

test('mirror setup changes only the official parked legacy checkout config', () => {
  const root = mkdtempSync(join(tmpdir(),'ground-control-mirror-'));
  try {
    for (const dir of ['data/openpilot','data/params/d','data/media','data/safe_staging/finalized','sys/firmware/devicetree/base']) {
      mkdirSync(join(root,dir),{recursive:true});
    }
    const write = (path, value) => writeFileSync(join(root,path),value);
    const read = path => readFileSync(join(root,path),'utf8');
    const run = (cmd, ...args) => Bun.spawnSync([cmd,...args],{cwd:join(root,'data/openpilot')});
    const git = (...args) => {
      const result = run('git','-c','user.name=Fixture','-c','user.email=fixture@example.invalid',...args);
      expect(result.exitCode).toBe(0);
      return result.stdout.toString().trim();
    };
    const script = ADD_MIRROR.replaceAll('/data/',root+'/data/').replaceAll('/sys/',root+'/sys/').replace('/AGNOS',root+'/AGNOS');
    const repair = () => run('sh','-c',script).stdout.toString().trim();
    write('AGNOS','');
    write('sys/firmware/devicetree/base/model','comma mici\0');
    write('data/media/recording','recorded data');
    write('data/params/d/IsOffroad','1');
    write('data/params/d/IsEngaged','0');
    write('data/params/d/UserSetting','unchanged');
    git('init','-b','testing');
    git('commit','--allow-empty','-m','legacy');
    const head = git('rev-parse','HEAD');
    git('remote','add','origin',github);
    write('data/params/d/IsEngaged','1');
    expect(repair()).toBe('PARK_REQUIRED');
    expect(git('remote','get-url','origin')).toBe(github);
    write('data/params/d/IsEngaged','0');
    git('remote','set-url','origin','https://github.com/other/openpilot.git');
    expect(repair()).toBe('UNSUPPORTED_ORIGIN');
    git('remote','set-url','origin',github);
    write('data/safe_staging/finalized/.overlay_consistent','');
    expect(repair()).toBe('UPDATE_READY');
    rmSync(join(root,'data/safe_staging/finalized/.overlay_consistent'));
    const config = read('data/openpilot/.git/config');
    expect(repair()).toBe('MIRROR_SAVED');
    expect(read('data/openpilot/.git/config')).toBe(config.replace(github,gitlab));
    expect(repair()).toBe('MIRROR_SAVED');
    expect(git('rev-parse','HEAD')).toBe(head);
    expect(git('status','--porcelain')).toBe('');
    expect(read('data/params/d/UserSetting')).toBe('unchanged');
    expect(read('data/media/recording')).toBe('recorded data');
    mkdirSync(join(root,'data/openpilot/openpilot/starpilot/software'),{recursive:true});
    write('data/openpilot/openpilot/starpilot/software/update_sources.py','');
    git('add','openpilot');
    git('commit','-m','modern updater');
    git('remote','set-url','origin',github);
    expect(repair()).toBe('ALREADY_SUPPORTED');
    expect(git('remote','get-url','origin')).toBe(github);

    git('checkout','-B','stable',head);
    for (const origin of [legacyGitHub, legacyGitHub + '.git']) {
      git('remote','set-url','origin',origin);
      expect(repair()).toBe('MIRROR_SAVED');
      expect(git('remote','get-url','origin')).toBe(gitlab);
      expect(git('branch','--show-current')).toBe('stable');
      expect(git('rev-parse','HEAD')).toBe(head);
    }
  } finally {
    rmSync(root,{force:true,recursive:true});
  }
});

test('USB permission and interface claims time out with distinct feedback', async () => {
  const statuses = [];
  const status = message => statuses.push(message);
  const stalled = () => new Promise(() => {});
  const device = {
    raw:{opened:false, open:stalled},
    connect:() => { throw new Error('USB must open before the interface is claimed'); },
  };
  await expect(connectMirrorUsb(device,status,10)).rejects.toThrow('USB access did not finish');
  expect(statuses).toHaveLength(1);
  expect(statuses[0]).toContain('tap Allow');

  device.raw.open = async () => { device.raw.opened = true; };
  device.connect = stalled;
  await expect(connectMirrorUsb(device,status,10)).rejects.toThrow('USB interface did not respond');
  expect(statuses.at(-1)).toContain('ADB interface');

  device.connect = async () => 'connected';
  await expect(connectMirrorUsb(device,status,10)).resolves.toBe('connected');
});

test('streams the mirror command through an ADB connection limited to 4096-byte packets', async () => {
  const fragments = [];
  const encoder = new TextEncoder();
  const response = Promise.withResolvers();
  const adb = {subprocess:{noneProtocol:{
    async spawn(args) {
      expect(args).toEqual(['/bin/sh']);
      expect(encoder.encode('exec:' + args.join(' ') + '\0').length).toBeLessThan(4096);
      return {
        stdin:new WritableStream({ write(bytes) {
          expect(bytes.length).toBeGreaterThan(4096);
          for (let start = 0; start < bytes.length; start += 4096) fragments.push(bytes.subarray(start,start + 4096));
          response.resolve();
        } }),
        output:new ReadableStream({async start(controller) {
          await response.promise;
          controller.enqueue(encoder.encode('MIRROR_SAVED\n'));
          controller.close();
        }}),
      };
    },
  }}};
  expect(await runMirrorScript(adb)).toBe('MIRROR_SAVED\n');
  const command = await new Blob(fragments).text();
  expect(fragments).toHaveLength(2);
  expect(command).toContain('runuser -u comma');
  expect(command).toContain('remote.origin.url');
  expect(command).toEndWith('fi\n');
});
