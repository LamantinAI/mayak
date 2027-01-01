import { test as base, expect, request, type Request, type Response } from '@playwright/test'
import { randomUUID } from 'node:crypto'
import { writeFile } from 'node:fs/promises'

const confirmed = new WeakSet<Response>()
// Read directly, without the page, Vite or the browser's route handlers.
export async function confirmWrite(response: Response, path: string, matches: (value: unknown) => boolean, status = 200) {
  const origin = process.env.WEB_API
  const url = new URL(path, origin)
  expect(url.origin).toBe(origin)
  expect(response.ok()).toBe(true)
  const direct = await request.newContext()
  try {
    const read = await direct.get(url.href, { maxRedirects: 0 })
    expect(read.status()).toBe(status)
    expect(read.headers()['x-request-id']).toBeTruthy()
    expect(read.headers()['x-request-id']).not.toBe(response.headers()['x-request-id'])
    expect(matches(await read.json()), 'write missing on direct readback').toBe(true)
    confirmed.add(response)
  } finally { await direct.dispose() }
}

// Only for restricted local Chromium: a second context can terminate a single-process shell.
const isolated = process.env.WEB_CHROMIUM_ARGS?.split(' ').includes('--single-process')
  ? base.extend({
      context: async ({ playwright, launchOptions, baseURL }, use) => {
        const browser = await playwright.chromium.launch(launchOptions)
        try { await use(await browser.newContext({ baseURL, serviceWorkers: 'block' })) }
        finally { await browser.close() }
      },
    })
  : base

export const test = isolated.extend<{ observation: void, expectDisconnect: (method: string, path: string) => void }>({
  expectDisconnect: async ({}, use) => {
    await use((method, path) => test.info().annotations.push({type:'disconnect', description:method+' '+path}))
  },
  observation: [async ({ page, context, baseURL }, use, info) => {
    const errors: string[] = []
    const events: object[] = []
    const start = Date.now()
    const record = (kind: string, value: string | number) =>
      events.push({ ms: Date.now() - start, kind, value })
    const sent = new WeakMap<Request,string>()
    const replies: Response[] = []
    const failures: Request[] = []
    const network = new Map<string,number>()
    function tally(key:string, delta:number) { network.set(key,(network.get(key) ?? 0)+delta) }
    if (process.env.WEB_RECEIPTS) {
      // Page routes run first. A fulfilled response never passes this final forwarding step.
      await context.route(baseURL + '/api/**', route => {
        const nonce = randomUUID()
        sent.set(route.request(),nonce)
        return route.continue({headers:{...route.request().headers(),'x-web-probe':nonce}})
      })
    }
    context.on('weberror', e => { errors.push(e.error().name); record('exception',e.error().name) })
    context.on('console', m => {
      if (m.type() !== 'error') return
      record('console', m.type())
      // Chromium emits its own resource diagnostics, separate from application console.error.
      if (/^Failed to load resource: (the server responded with a status of \d+|net::ERR_)/.test(m.text()))
        tally(m.location().url,1)
      else errors.push('console.error')
    })
    context.on('requestfailed', r => { failures.push(r); record('failed',r.method()); tally(r.url(),-1) })
    context.on('response', r => {
      record(r.request().method(), r.status())
      if (r.status()>=400 && new URL(r.url()).pathname.startsWith('/api/')) tally(r.url(),-1)
      if (sent.has(r.request())) replies.push(r)
    })
    if (!process.env.WEB_RECORD) {
      await use()
    } else {
      let count = 0
      const pending: Promise<unknown>[] = []
      const recordingErrors: unknown[] = []
      // Attach rejection handlers immediately. Drain every write and acknowledgement before closing.
      const track = (job: Promise<unknown>) => {
        pending.push(job.catch(error => { recordingErrors.push(error) }))
      }
      const cdp = await page.context().newCDPSession(page)
      const onFrame = (frame: { data: string, sessionId: number }) => {
        const name = `frame-${String(++count).padStart(4, '0')}.png`
        record('frame', name)
        track(writeFile(info.outputPath(name), Buffer.from(frame.data, 'base64')))
        track(cdp.send('Page.screencastFrameAck', { sessionId: frame.sessionId }))
      }
      cdp.on('Page.screencastFrame', onFrame)
      await page.exposeFunction('webEvent', (kind: string) => record('ui', kind))
      await page.addInitScript(() => {
        for (const kind of ['click', 'input', 'submit', 'focusin', 'pageshow', 'scroll']) {
          addEventListener(kind, () => (window as any).webEvent(kind), true)
        }
      })
      await cdp.send('Page.startScreencast', { format: 'png', everyNthFrame: 1 })
      try { await use() } finally {
        try {
          await cdp.send('Page.stopScreencast')
        } finally {
          cdp.off('Page.screencastFrame', onFrame)
          await Promise.all(pending)
          await cdp.detach()
        }
        if (recordingErrors.length)
          throw new AggregateError(recordingErrors, 'Web recording failed: ' + recordingErrors[0])
        await writeFile(info.outputPath('events.json'), JSON.stringify(events))
        expect(count, 'missing intermediate frames').toBeGreaterThan(1)
      }
    }
    const expected = info.annotations.filter(a=>a.type==='disconnect').map(a=>a.description)
    expect(failures.map(r=>r.method()+' '+new URL(r.url()).pathname)).toEqual(expected)
    if ([...network.values()].some(n=>n>0)) errors.push('unmatched resource error')
    for (const r of replies) {
      const req=r.request()
      const path = new URL(r.url()).pathname.slice(4)
      info.annotations.push({type:'web-call',description:JSON.stringify([sent.get(req), req.method(), path,
        r.status(), r.headers()['x-request-id'], confirmed.has(r)])})
    }
    expect(errors).toEqual([])
    info.annotations.push({type:'web-observed'})
  }, { auto: true }],
})
export { expect }
