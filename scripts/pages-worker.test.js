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
