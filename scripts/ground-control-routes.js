const CHANNEL = /^\/ground-control\/channels\/(stable|testing)\.json$/;
const DESCRIPTOR = /^\/ground-control\/([a-f0-9]{40})\/([a-f0-9]{64})\/(release\.json|release\.sig|installer)$/;
const ASSET = /^\/ground-control\/files\/([a-f0-9]{64})\/(checkout\.pack|boot\.xz|installer)$/;
const REPO = /^[a-zA-Z0-9-]+\/[a-zA-Z0-9_.-]+$/;
const REVISION = /^[a-f0-9]{40}$/;
const HASH = /^[a-f0-9]{64}$/;
const MAX_POINTER = 4096;
const MAX_DESCRIPTOR = 64 * 1024;
const MAX_INSTALLER = 32 * 1024 * 1024;

const noStore = {'cache-control': 'no-store'};

function unavailable(status) {
  return new Response(null, {status, headers: noStore});
}

function redirect(destination) {
  return new Response(null, {status: 302, headers: {location: destination, ...noStore}});
}

async function channelPointer(repo, channel) {
  const url = `https://raw.githubusercontent.com/${repo}/refs/heads/ground-control-channels/ground-control/channels/${channel}.json`;
  let response;
  try {
    response = await fetch(url, {redirect: 'error', signal: AbortSignal.timeout(5000)});
  } catch {
    return unavailable(502);
  }
  if (!response.ok) return unavailable(response.status === 404 ? 404 : 502);
  try {
    const bytes = await boundedBody(response, MAX_POINTER);
    const value = JSON.parse(new TextDecoder('utf-8', {fatal: true}).decode(bytes));
    if (!value || typeof value.revision !== 'string' || !REVISION.test(value.revision)
        || typeof value.descriptor_sha256 !== 'string' || !HASH.test(value.descriptor_sha256)) return unavailable(502);
    const pointer = {revision: value.revision, descriptor_sha256: value.descriptor_sha256};
    if (value.installer_sha256 !== undefined) {
      if (typeof value.installer_sha256 !== 'string' || !HASH.test(value.installer_sha256)) return unavailable(502);
      pointer.installer_sha256 = value.installer_sha256;
    }
    return pointer;
  } catch {
    return unavailable(502);
  }
}

async function boundedBody(response, limit) {
  const reader = response.body?.getReader();
  if (!reader) throw new Error('Missing response body');
  const chunks = [];
  let length = 0;
  try {
    for (let part = await reader.read(); !part.done; part = await reader.read()) {
      length += part.value.length;
      if (length > limit) throw new Error('Response exceeded its size limit');
      chunks.push(part.value);
    }
  } finally {
    await reader.cancel().catch(() => {});
  }
  const bytes = new Uint8Array(length);
  let offset = 0;
  for (const chunk of chunks) {
    bytes.set(chunk, offset);
    offset += chunk.length;
  }
  return bytes;
}

async function sha256(bytes) {
  const hash = new Uint8Array(await crypto.subtle.digest('SHA-256', bytes));
  return Array.from(hash, byte => byte.toString(16).padStart(2, '0')).join('');
}

async function factoryInstaller(releases, pointer, publicKey, method, channel) {
  if (typeof publicKey !== 'string') return unavailable(503);
  try {
    const pem = publicKey.trim().match(/^-----BEGIN PUBLIC KEY-----\s+([A-Za-z0-9+/=\s]+)\s+-----END PUBLIC KEY-----$/);
    if (!pem) return unavailable(503);
    const der = Uint8Array.from(atob(pem[1].replace(/\s/g, '')), byte => byte.charCodeAt(0));
    const key = await crypto.subtle.importKey('spki', der, 'Ed25519', false, ['verify']);
    const path = `${releases}gc-release-${pointer.revision}-${pointer.descriptor_sha256}`;
    const signal = AbortSignal.timeout(15000);
    const [descriptor, signature] = await Promise.all([
      fetch(`${path}/release.json`, {signal}), fetch(`${path}/release.sig`, {signal}),
    ]);
    if (!descriptor.ok || !signature.ok) return unavailable(502);
    const [metadata, sig] = await Promise.all([boundedBody(descriptor, MAX_DESCRIPTOR), boundedBody(signature, 64)]);
    if (await sha256(metadata) !== pointer.descriptor_sha256 || sig.length !== 64
        || !await crypto.subtle.verify('Ed25519', key, sig, metadata)) return unavailable(502);
    const release = JSON.parse(new TextDecoder('utf-8', {fatal: true}).decode(metadata));
    if (release.schema !== 1 || release.revision !== pointer.revision || !['stable', 'testing'].includes(release.channel)
        || (channel && release.channel !== channel)) return unavailable(502);
    const installer = release.installer;
    if (!installer || typeof installer.sha256 !== 'string' || !HASH.test(installer.sha256)
        || (pointer.installer_sha256 && installer.sha256 !== pointer.installer_sha256)
        || !Number.isInteger(installer.size) || installer.size < 20 || installer.size > MAX_INSTALLER) return unavailable(502);
    const response = await fetch(`${releases}gc-file-${installer.sha256}/installer`, {signal});
    if (!response.ok) return unavailable(response.status === 404 ? 404 : 502);
    const bytes = await boundedBody(response, installer.size);
    if (bytes.length !== installer.size || await sha256(bytes) !== installer.sha256) return unavailable(502);
    if (bytes[0] !== 0x7f || bytes[1] !== 0x45 || bytes[2] !== 0x4c || bytes[3] !== 0x46
        || bytes[4] !== 2 || bytes[5] !== 1 || bytes[18] !== 183 || bytes[19] !== 0) return unavailable(502);
    return new Response(method === 'HEAD' ? null : bytes, {headers: {
      ...noStore, 'content-type': 'application/octet-stream', 'content-length': String(bytes.length),
    }});
  } catch {
    return unavailable(502);
  }
}

export async function groundControl(request, env, target) {
  const repo = env.GROUND_CONTROL_RELEASE_REPO ?? 'StarPilotHQ/flash';
  if (!REPO.test(repo)) return unavailable(502);
  if (!['GET', 'HEAD'].includes(request.method) || target.search) return unavailable(404);
  const path = target.pathname;
  const releases = `https://github.com/${repo}/releases/download/`;
  const descriptor = path.match(DESCRIPTOR);
  if (descriptor) {
    const [, revision, descriptor_sha256, file] = descriptor;
    if (file === 'installer') return factoryInstaller(releases, {revision, descriptor_sha256},
                                                      env.GROUND_CONTROL_RELEASE_PUBLIC_KEY, request.method);
    return redirect(`${releases}gc-release-${revision}-${descriptor_sha256}/${file}`);
  }
  const asset = path.match(ASSET);
  if (asset) return redirect(`${releases}gc-file-${asset[1]}/${asset[2]}`);

  const channel = path.match(CHANNEL);
  const installer = path === '/ground-control/installer';
  if (!installer && !channel) return unavailable(404);
  const pointer = await channelPointer(repo, installer ? 'stable' : channel[1]);
  if (pointer instanceof Response) return pointer;
  if (installer) {
    if (!pointer.installer_sha256) return unavailable(404);
    return factoryInstaller(releases, pointer, env.GROUND_CONTROL_RELEASE_PUBLIC_KEY, request.method, 'stable');
  }
  if (request.method === 'HEAD') return new Response(null, {headers: {...noStore, 'content-type': 'application/json'}});
  return Response.json(pointer, {headers: noStore});
}
