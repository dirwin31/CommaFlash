import { expect, spyOn, test } from 'bun:test';
import worker from './pages-worker.js';

test('only official channels use the fixed GitLab pack host and redirects are blocked', async () => {
  const sha = '1'.repeat(40);
  let upstream = new Response('redirect', {status:302,headers:{location:'https://example.com/'}});
  const fetchMock = spyOn(globalThis, 'fetch').mockImplementation(async (url, options) => {
    expect(url).toBe('https://gitlab.com/StarPilotHQ/starpilot.git/git-upload-pack');
    expect(options.method).toBe('POST');
    expect(options.redirect).toBe('manual');
    expect(options.body).toContain('want ' + sha);
    return upstream;
  });
  const request = branch => worker.fetch(new Request('https://flash.firestar.link/official-pack/' + branch + '/' + sha));
  try {
    expect((await request('other')).status).toBe(404);
    expect(fetchMock).not.toHaveBeenCalled();
    expect((await request('stable')).status).toBe(502);
    upstream = new Response('git pack', {headers:{'content-type':'application/x-git-upload-pack-result'}});
    expect(await (await request('testing')).text()).toBe('git pack');
  } finally {
    fetchMock.mockRestore();
  }
});

test('Ground Control serves only allowed release files and a byte-verified factory installer', async () => {
  const revision = 'a'.repeat(40);
  const elf = Uint8Array.from([127,69,76,70,2,1,0,0,0,0,0,0,0,0,0,0,2,0,183,0]);
  const installer = new Bun.CryptoHasher('sha256').update(elf).digest('hex');
  const keys = await crypto.subtle.generateKey('Ed25519', true, ['sign', 'verify']);
  const der = Buffer.from(await crypto.subtle.exportKey('spki', keys.publicKey));
  const publicKey = `-----BEGIN PUBLIC KEY-----\n${der.toString('base64')}\n-----END PUBLIC KEY-----`;
  const metadata = new TextEncoder().encode(JSON.stringify({
    schema: 1, channel: 'stable', revision, installer: {size: elf.length, sha256: installer},
  }));
  const descriptor = new Bun.CryptoHasher('sha256').update(metadata).digest('hex');
  const signature = new Uint8Array(await crypto.subtle.sign('Ed25519', keys.privateKey, metadata));
  const pointer = {revision, descriptor_sha256: descriptor, installer_sha256: installer};
  const repo = 'dirwin31/CommaFlash';
  const root = `https://github.com/${repo}/releases/download/`;
  let pointerBody = JSON.stringify(pointer);
  let installerBody = elf;
  let signatureBody = signature;
  const fetchMock = spyOn(globalThis, 'fetch').mockImplementation(async url => {
    if (url === `https://raw.githubusercontent.com/${repo}/refs/heads/ground-control-channels/ground-control/channels/stable.json`) {
      return new Response(pointerBody);
    }
    if (url === `${root}gc-release-${revision}-${descriptor}/release.json`) return new Response(metadata);
    if (url === `${root}gc-release-${revision}-${descriptor}/release.sig`) return new Response(signatureBody);
    expect(url).toBe(`${root}gc-file-${installer}/installer`);
    return new Response(installerBody);
  });
  const request = (path, method = 'GET') =>
    worker.fetch(new Request('https://flash.firestar.link/ground-control/' + path,{method}), {
      GROUND_CONTROL_RELEASE_REPO: repo, GROUND_CONTROL_RELEASE_PUBLIC_KEY: publicKey,
    });
  try {
    expect((await request(`${revision}/${descriptor}/release.sig`)).headers.get('location'))
      .toBe(`${root}gc-release-${revision}-${descriptor}/release.sig`);
    expect((await request(`files/${descriptor}/checkout.pack`, 'HEAD')).headers.get('location'))
      .toBe(`${root}gc-file-${descriptor}/checkout.pack`);
    expect((await request(`files/${descriptor}/private.zip`)).status).toBe(404);
    expect((await request(`files/${descriptor}/boot.xz?target=example.org`)).status).toBe(404);
    expect((await request('channels/stable.json', 'POST')).status).toBe(404);
    expect(fetchMock).not.toHaveBeenCalled();
    const channel = await request('channels/stable.json');
    expect(channel.headers.get('cache-control')).toBe('no-store');
    expect(await channel.json()).toEqual(pointer);
    expect(new Uint8Array(await (await request('installer')).arrayBuffer())).toEqual(elf);
    expect((await request('installer', 'HEAD')).headers.get('content-length')).toBe(String(elf.length));
    expect((await request(`${revision}/${descriptor}/installer`, 'HEAD')).headers.get('content-length')).toBe(String(elf.length));
    signatureBody = new Uint8Array(64);
    expect((await request('installer')).status).toBe(502);
    signatureBody = signature;
    installerBody = Uint8Array.from(elf, byte => byte + 1);
    expect((await request('installer')).status).toBe(502);
    pointerBody = JSON.stringify({...pointer, installer_sha256: '../../../other'});
    expect((await request('channels/stable.json')).status).toBe(502);
    pointerBody = 'a'.repeat(4097);
    expect((await request('channels/stable.json')).status).toBe(502);
  } finally {
    fetchMock.mockRestore();
  }
});
