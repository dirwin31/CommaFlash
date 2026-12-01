import { expect, spyOn, test } from 'bun:test';
import { loadRelease } from './release.js';

test('uses one live revision for each branch and preserves its mirror order', async () => {
  const stable = '1'.repeat(40);
  const testing = '2'.repeat(40);
  const names = ['xbl','xbl_config','abl','aop','devcfg','boot','system'];
  let sameBootloader = false;
  const fetchMock = spyOn(globalThis,'fetch').mockImplementation(async url => {
    if (url.endsWith('/commits/stable')) return Response.json({sha:stable});
    if (url.endsWith('/commits/testing')) return Response.json({sha:testing});
    const revision = new URL(url).pathname.split('/')[3];
    expect([stable,testing]).toContain(revision);
    if (url.endsWith('/launch_env.sh')) {
      return new Response('  export AGNOS_VERSION="'+(revision === stable ? '20.5.3' : '20.6.1')+'"\n');
    }
    const family = !sameBootloader && url.endsWith('/agnos-c3.json') ? 'a' : 'b';
    return Response.json(names.map(name => ({
      name, size:4096, has_ab:true, sparse:false,
      hash:family.repeat(64), hash_raw:family.repeat(64),
      url:`https://www.dropbox.com/scl/fi/${revision}/${name}.img.xz?dl=1`,
      fallback_urls:['https://files.firestar.link/image','https://files-east.firestar.link/image'],
    })));
  });
  try {
    expect((await loadRelease('stable')).version).toBe('20.5.3');
    const release = await loadRelease('testing');
    expect(release.version).toBe('20.6.1');
    expect(release.images[5].url).toBe(`https://dl.dropboxusercontent.com/scl/fi/${testing}/boot.img.xz?dl=1`);
    expect(release.images[5].fallback_urls).toEqual(['https://files.firestar.link/image','https://files-east.firestar.link/image']);
    expect(release.c3Images[2].hash_raw).not.toBe(release.images[2].hash_raw);
    sameBootloader = true;
    await expect(loadRelease('testing')).rejects.toThrow('hardware families');
  } finally {
    fetchMock.mockRestore();
  }
});

test('falls back for official channels and pins every GitLab input to one commit', async () => {
  const stable = '1'.repeat(40);
  const testing = '2'.repeat(40);
  const gitlabCalls = [];
  const fetchMock = spyOn(globalThis,'fetch').mockImplementation(async url => {
    const path = new URL(url);
    if (path.hostname === 'api.github.com') {
      return url.endsWith('/stable') ? new Response(null,{status:404}) : Response.json({sha:testing});
    }
    if (path.hostname === 'raw.githubusercontent.com') return new Response(null,{status:503});
    expect(path.hostname).toBe('gitlab.com');
    gitlabCalls.push(path);
    if (path.pathname.endsWith('/branches/stable')) {
      return Response.json({name:'stable',commit:{id:stable}});
    }
    if (path.pathname.endsWith('/launch_env.sh/raw')) return new Response('export AGNOS_VERSION=20.6.1\n');
    const hash = (path.pathname.endsWith('agnos-c3.json/raw') ? 'a' : 'b').repeat(64);
    return Response.json(['xbl','xbl_config','abl','aop','devcfg','boot','system'].map(name => ({
      name,size:4096,has_ab:true,sparse:false,hash,hash_raw:hash,url:'https://files.firestar.link/image',
    })));
  });
  try {
    expect(await loadRelease('stable')).toMatchObject({revision:stable,version:'20.6.1',mirror:true});
    expect(await loadRelease('testing')).toMatchObject({revision:testing,version:'20.6.1',mirror:true});
    expect(gitlabCalls.map(url => url.searchParams.get('ref'))).toEqual([
      null,stable,stable,stable,testing,testing,testing,
    ]);
    await expect(loadRelease('other')).rejects.toThrow('Unknown StarPilot branch');
  } finally {
    fetchMock.mockRestore();
  }
});
