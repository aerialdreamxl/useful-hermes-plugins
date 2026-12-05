// Run with node --test tests/desktop.leaderboards.test.cjs.
// Set HERMES_TEST_DEPS to an isolated dependency directory (esbuild/react/react-dom/playwright)
// and HERMES_TEST_BROWSER to an installed Chromium/Edge executable.
// Mocks ctx.rest('/leaderboards') with tests/fixtures/leaderboards.sample.json per the
// frozen contract in docs/LEADERBOARDS-CONTRACT.md. Does not touch desktop.test.cjs.
const assert = require('node:assert/strict')
const fs = require('node:fs')
const path = require('node:path')
const { createRequire } = require('node:module')
const { test: nodeTest } = require('node:test')
const desktop = process.env.HERMES_TEST_DEPS || process.env.HERMES_DESKTOP_SOURCE
let build, chromium, skipped
if (!desktop) {
  skipped = 'Set HERMES_TEST_DEPS (isolated dependencies) or HERMES_DESKTOP_SOURCE'
} else {
  const requireDesktop = createRequire(path.resolve(desktop, 'package.json'))
  const modules = ['esbuild', 'react', 'react-dom/client']
  for (const name of modules) {
    try { requireDesktop.resolve(name) } catch (err) {
      if (err.code !== 'MODULE_NOT_FOUND') throw err
      skipped = `Missing ${name} in the test dependency directory; see README`
      break
    }
  }
  if (!skipped) {
    let browserModule
    for (const name of ['playwright', '@playwright/test']) {
      try { browserModule = requireDesktop.resolve(name); break } catch (err) {
        if (err.code !== 'MODULE_NOT_FOUND') throw err
      }
    }
    if (browserModule) {
      build = requireDesktop('esbuild').build
      chromium = requireDesktop(browserModule).chromium
    } else {
      skipped = 'Missing playwright or @playwright/test in the test dependency directory; see README'
    }
  }
}
const test = (name, run) => nodeTest(name, { skip: skipped || false }, run)
const source = fs.readFileSync(path.join(__dirname, '../desktop/plugin.js'), 'utf8')
const sample = JSON.parse(fs.readFileSync(path.join(__dirname, 'fixtures/leaderboards.sample.json'), 'utf8'))

const css = `
  * { box-sizing: border-box; }
  body { margin: 0; font: 14px/1.4 sans-serif; --ui-text-tertiary: rgb(128,128,128); --ui-accent: rgb(80,140,255); --ui-stroke-secondary: rgb(200,200,200); }
  .relative { position:relative; } .absolute { position:absolute; }
  .flex { display:flex; } .flex-col { flex-direction:column; }
  .items-center { align-items:center; } .justify-between { justify-content:space-between; }
  .text-xs { font-size:12px; } .truncate { overflow:hidden; white-space:nowrap; text-overflow:ellipsis; }
  .tabular-nums { font-variant-numeric:tabular-nums; }
  button { font: inherit; }
  .min-w-0 { min-width:0; } .w-full { width:100%; } .px-6 { padding-inline:24px; }
  .whitespace-nowrap { white-space:nowrap; } .pointer-events-none { pointer-events:none; } .opacity-0 { opacity:0; }
  [data-chat-surface] { position:relative; isolation:isolate; width:100vw; height:100vh; overflow:hidden; }
  [data-slot="composer-bounds"] { position:relative; height:100%; overflow:hidden; contain:layout paint; }
  [data-slot="aui_intro"] { position:absolute; top:20%; width:100%; padding-bottom:180px; text-align:center; }
  [data-slot="aui_intro"] > div { height:42px; }
  [data-slot="composer-dock"] { position:absolute; bottom:0; left:50%; width:80%; transform:translateX(-50%); display:flex; flex-direction:column; z-index:30; }
  [data-slot="composer-root"] { min-height:88px; margin:0; }
  #underside { display:flex; padding:6px 5px 0; }
`
const markup = `<main data-chat-surface>
  <div data-slot="composer-bounds"><div data-slot="aui_intro"><div id="greeting">Hello</div></div></div>
  <div data-slot="composer-dock"><form data-slot="composer-root"><textarea></textarea></form><div id="underside"></div></div>
</main><div id="usage"></div>`

// variant: 'sample' | 'stale' | 'empty'; deferred: leaderboard calls stay pending until resolve/fail.
async function fixture({ deferred = false, variant = 'sample', clock } = {}) {
  const harness = `
    import { createRoot } from 'react-dom/client';
    import { host } from 'sdk-stub';
    import plugin from 'desktop-usage';
    const sample = ${JSON.stringify(sample)};
    const variant = ${JSON.stringify(variant)};
    function lbData() {
      const d = JSON.parse(JSON.stringify(sample));
      if (variant === 'empty') return { generatedAt: d.generatedAt, arena: null, aa: null, points: [], stats: d.stats };
      if (variant === 'stale') {
        d.arena.stale = true; d.arena.source = 'stale-cache';
        d.arena.errors = ['hf-mirror: timeout', 'huggingface: 403'];
        d.aa.stale = true; d.aa.errors = ['ghfast: reset'];
      }
      return d;
    }
    const report = { usageRows: [['2026-11-29','qwen4-max','',17,0,0,0,0,1,null,''],['2026-11-29','mystery-model','',5,0,0,0,0,1,null,'']], sessionRows: [], messageRows: [] };
    const lbLog = [], pending = [], contributions = {};
    plugin.register({register(v){contributions[v.id]=v}, onDispose(){}, setTimeout(fn,ms){const id=setTimeout(fn,ms);return ()=>clearTimeout(id)}, addEventListener(el,event,fn){el.addEventListener(event,fn);return ()=>el.removeEventListener(event,fn)}, rest(p){
      if (p === '/report') return Promise.resolve(report);
      lbLog.push(p);
      if (${deferred}) return new Promise((resolve,reject)=>pending.push({resolve,reject}));
      return Promise.resolve(lbData());
    }});
    const hero=createRoot(document.querySelector('#underside')), page=createRoot(document.querySelector('#usage'));
    window.testBoard={
      mount:()=>hero.render(contributions.hero.render()), unmount:()=>hero.render(null),
      page:()=>{document.querySelector('main').hidden=true;page.render(contributions.page.render())},
      pageOff:()=>page.render(null),
      lbLog:()=>lbLog.slice(), pendingCount:()=>pending.length,
      resolve:(i, order)=>{
        const d = lbData();
        if (order) d.points = order.map((index, i) => ({...d.points[index], key:'p'+i}));
        pending[i].resolve(d);
      }, fail:(i,msg)=>pending[i].reject(new Error(msg||'leaderboard fixture unavailable')),
      lbRefresh:()=>{const b=[...document.querySelectorAll('[data-desktop-usage-leaderboards] button')].find(x=>/刷新榜单|刷新中/.test(x.textContent)); b.click()},
      profile:v=>host.state.profile.set(v), connection:v=>host.state.connectionId.set(v)
    };
  `
  const pluginSource = source.replace(/from '@hermes\/plugin-sdk'/, 'from "sdk-stub"')
  const sdk = `import {createElement,useSyncExternalStore} from 'react';
    const atom = initial => { let value=initial; const listeners=new Set(); return {get:()=>value,listen:fn=>{listeners.add(fn);return ()=>listeners.delete(fn)},set:v=>{value=v;for(const fn of listeners)fn()}} };
    export const COMPOSER_AREAS={underside:'composer.underside'}, ROUTES_AREA='routes', SIDEBAR_NAV_AREA='sidebar', ScrollArea=p=>createElement('div',p), host={state:{focusedStoredSessionId:atom('stale-session'),activeSessionId:atom('stale-runtime'),profile:atom('default'),connectionId:atom('local')}, notify:msg=>{(window.__notified=window.__notified||[]).push(msg)}, activeConnectionId:()=>null}, useValue=x=>useSyncExternalStore(x.listen,x.get);`
  const output = await build({
    stdin: { contents: harness, resolveDir: desktop, loader: 'jsx' }, bundle: true, write: false,
    define: { 'process.env.NODE_ENV': '"production"' },
    plugins: [{ name: 'test-inputs', setup(b) {
      b.onResolve({ filter: /^(desktop-usage|sdk-stub)$/ }, a => ({ path: a.path, namespace: 'test-inputs' }))
      b.onLoad({ filter: /.*/, namespace: 'test-inputs' }, a => ({ contents: a.path === 'desktop-usage' ? pluginSource : sdk, resolveDir: desktop, loader: 'js' }))
    } }]
  })
  const browser = await chromium.launch({ executablePath: process.env.HERMES_TEST_BROWSER, args: ['--disable-gpu'] })
  try {
    const page = await browser.newPage({ viewport: { width: 960, height: 720 }, timezoneId: 'UTC' })
    if (clock) await page.clock.install({ time: new Date(clock) })
    await page.setContent(`<style>${css}</style>${markup}`)
    await page.addScriptTag({ content: output.outputFiles[0].text })
    return { browser, page }
  } catch (error) {
    await browser.close()
    throw error
  }
}

const CARD = '[data-desktop-usage-leaderboards]'
const dotKeys = page => page.locator(`${CARD} circle[data-model-key]`).evaluateAll(els => els.map(el => el.getAttribute('data-model-key')).sort())
const attrKeys = (page, attr) => page.locator(`${CARD} circle[${attr}="1"]`).evaluateAll(els => els.map(el => el.getAttribute('data-model-key')).sort())
const cxOf = (page, key) => page.locator(`${CARD} circle[data-model-key="${key}"]`).evaluate(el => Number(el.getAttribute('cx')))

test('scatter card renders on the Usage page only, never inside the hero widget', async () => {
  const { browser, page } = await fixture()
  try {
    const errors = []
    page.on('pageerror', error => errors.push(error.message))
    await page.evaluate(() => window.testBoard.mount())
    const hero = page.locator('[data-desktop-usage-hero]')
    await hero.waitFor({ state: 'visible', timeout: 2500 })
    assert.equal(await page.locator(`#underside ${CARD}, main ${CARD}`).count(), 0)
    await page.evaluate(() => window.testBoard.page())
    await page.locator(CARD).hover()
    const card = page.locator(CARD)
    await card.waitFor({ state: 'visible', timeout: 2500 })
    await page.locator(`${CARD} circle[data-model-key]`).first().waitFor({ timeout: 2500 })
    assert.equal(await card.count(), 1)
    assert.equal(await page.locator(`#underside ${CARD}, main ${CARD}`).count(), 0)
    // card sits after the overview board in the same column
    const order = await page.evaluate(() => {
      const usage = document.querySelector('#usage')
      const cards = [...usage.querySelectorAll(':scope > div > div > div')]
      const card = usage.querySelector('[data-desktop-usage-leaderboards]')
      const board = cards.find(el => el !== card && el.querySelector('[data-desktop-usage-heat-grid]'))
      return { found: !!board, after: board.getBoundingClientRect().bottom <= card.getBoundingClientRect().top }
    })
    assert.deepEqual(order, { found: true, after: true })
    assert.deepEqual(errors, [])
  } finally { await browser.close() }
})

test('default aa+blended filters points; arena switch swaps the point set', async () => {
  const { browser, page } = await fixture()
  try {
    await page.evaluate(() => window.testBoard.page())
    await page.locator(CARD).hover()
    await page.locator(`${CARD} circle[data-model-key="p4"]`).waitFor({ timeout: 2500 })
    assert.deepEqual(await dotKeys(page), ['p0', 'p1', 'p2', 'p4', 'p5'])
    assert.equal(await page.locator(`${CARD} circle[data-model-key="p3"]`).count(), 0)
    // log cost axis is monotonic: 0.9 < 3.1 < 8.2
    const [x4, x1, x0] = [await cxOf(page, 'p4'), await cxOf(page, 'p1'), await cxOf(page, 'p0')]
    assert.ok(x4 < x1 && x1 < x0, `blended order ${x4} ${x1} ${x0}`)
    await page.locator(`${CARD} [data-lb-source="arena"]`).click()
    await page.locator(`${CARD} circle[data-model-key="p3"]`).waitFor({ timeout: 2500 })
    assert.deepEqual(await dotKeys(page), ['p0', 'p1', 'p2', 'p3', 'p6'])
    assert.equal(await page.locator(`${CARD} circle[data-model-key="p4"]`).count(), 0)
    assert.match(await page.locator(`${CARD} [data-lb-caption]`).innerText(), /LMArena Text Overall（人类偏好 Elo）/)
  } finally { await browser.close() }
})

test('no-cost points live in the left lane under both cost modes; aa-without-cost joins it', async () => {
  const { browser, page } = await fixture()
  try {
    await page.evaluate(() => window.testBoard.page())
    await page.locator(CARD).hover()
    await page.locator(`${CARD} circle[data-model-key="p5"]`).waitFor({ timeout: 2500 })
    assert.deepEqual(await attrKeys(page, 'data-lb-nocost'), ['p2', 'p5'])
    const laneMax = Math.max(await cxOf(page, 'p5'), await cxOf(page, 'p2'))
    const valuedMin = Math.min(await cxOf(page, 'p0'), await cxOf(page, 'p1'), await cxOf(page, 'p4'))
    assert.ok(laneMax < valuedMin, `lane ${laneMax} vs valued ${valuedMin}`)
    assert.match(await page.locator(`${CARD} svg`).textContent(), /无成本数据（2）/)
    const p0Blended = await cxOf(page, 'p0')
    await page.locator(`${CARD} [data-lb-cost="task"]`).click()
    await page.waitForFunction(prev => {
      const el = document.querySelector('[data-desktop-usage-leaderboards] circle[data-model-key="p0"]')
      return el && Number(el.getAttribute('cx')) !== prev
    }, p0Blended, { timeout: 2500 })
    assert.deepEqual(await attrKeys(page, 'data-lb-nocost'), ['p2', 'p5'])
    const [t4, t1, t0] = [await cxOf(page, 'p4'), await cxOf(page, 'p1'), await cxOf(page, 'p0')]
    assert.ok(t4 < t1 && t1 < t0, `task order ${t4} ${t1} ${t0}`)
    assert.match(await page.locator(`${CARD} [data-lb-caption]`).innerText(), /USD\/任务/)
  } finally { await browser.close() }
})

test('data-local and data-weak attributes match the fixture in both sources', async () => {
  const { browser, page } = await fixture()
  try {
    await page.evaluate(() => window.testBoard.page())
    await page.locator(CARD).hover()
    await page.locator(`${CARD} circle[data-model-key="p4"]`).waitFor({ timeout: 2500 })
    assert.deepEqual(await attrKeys(page, 'data-local'), ['p0', 'p4'])
    assert.deepEqual(await attrKeys(page, 'data-weak'), ['p2'])
    const local = page.locator(`${CARD} circle[data-model-key="p4"]`)
    assert.notEqual(await local.getAttribute('fill'), 'transparent')
    assert.equal(await local.getAttribute('stroke'), 'var(--ui-accent)')
    const boardOnly = page.locator(`${CARD} circle[data-model-key="p1"]`)
    assert.equal(await boardOnly.getAttribute('fill'), 'transparent')
    assert.equal(await page.locator(`${CARD} circle[data-model-key="p2"]`).getAttribute('opacity'), '0.45')
    await page.locator(`${CARD} [data-lb-source="arena"]`).click()
    await page.locator(`${CARD} circle[data-model-key="p6"]`).waitFor({ timeout: 2500 })
    assert.deepEqual(await attrKeys(page, 'data-local'), ['p0', 'p6'])
    assert.deepEqual(await attrKeys(page, 'data-weak'), ['p2', 'p6'])
  } finally { await browser.close() }
})

test('single pill tooltip shows full detail for p0 and dashes for missing fields on p3', async () => {
  const { browser, page } = await fixture()
  try {
    await page.evaluate(() => window.testBoard.page())
    await page.locator(CARD).hover()
    await page.locator(`${CARD} circle[data-model-key="p0"]`).waitFor({ timeout: 2500 })
    assert.equal(await page.locator(`${CARD} [data-lb-tip]`).count(), 1)
    await page.locator(`${CARD} circle[data-model-key="p0"]`).hover()
    const tip = page.locator(`${CARD} [data-lb-tip]`)
    await page.waitForFunction(() => {
      const el = document.querySelector('[data-desktop-usage-leaderboards] [data-lb-tip]')
      return el && el.textContent.includes('1514.1') && getComputedStyle(el).opacity === '1'
    }, null, { timeout: 2500 })
    const text = await tip.innerText()
    for (const needle of ['Claude Opus 5.5 (High)', 'Anthropic', '1514.1', '1508', '1520.2', '5,211', 'Index：58', '$8.2/1M', '$12.3/任务', '我的线路', '未知来源', '123,456', '42']) {
      assert.ok(text.includes(needle), `tooltip missing ${needle}: ${text}`)
    }
    assert.equal(await page.locator(`${CARD} [data-lb-tip]`).count(), 1)
    await page.locator(`${CARD} [data-lb-source="arena"]`).click()
    await page.locator(`${CARD} circle[data-model-key="p3"]`).waitFor({ timeout: 2500 })
    await page.locator(`${CARD} circle[data-model-key="p3"]`).hover()
    await page.waitForFunction(() => {
      const el = document.querySelector('[data-desktop-usage-leaderboards] [data-lb-tip]')
      return el && el.textContent.includes('Grok 5 Heavy') && getComputedStyle(el).opacity === '1'
    }, null, { timeout: 2500 })
    const t3 = await tip.innerText()
    for (const needle of ['1480.5', 'Index：—', 'blended：—', 'task：—', '本机：—', '线路：—']) {
      assert.ok(t3.includes(needle), `p3 tooltip missing ${needle}: ${t3}`)
    }
  } finally { await browser.close() }
})

test('caption carries board name, publish date, snapshot and stats; stale variant is flagged', async () => {
  const { browser, page } = await fixture()
  try {
    await page.evaluate(() => window.testBoard.page())
    await page.locator(CARD).hover()
    const caption = page.locator(`${CARD} [data-lb-caption]`)
    await caption.waitFor({ timeout: 2500 })
    await page.waitForFunction(() => document.querySelector('[data-desktop-usage-leaderboards] [data-lb-caption]')?.textContent.includes('当前 5 点'), null, { timeout: 2500 })
    const text = await caption.innerText()
    for (const needle of ['Artificial Analysis Intelligence Index', 'blended $/1M tokens', '2026-11-22', '2026-11-29 07:24:31 UTC', '当前 5 点', '本机 2', '弱匹配 1', '无成本泳道 2', '427', '140', '双源匹配 3']) {
      assert.ok(text.includes(needle), `caption missing ${needle}: ${text}`)
    }
    assert.equal(await caption.getByText(/陈旧缓存/).count(), 0)
  } finally { await browser.close() }
})

test('stale cache variant shows explicit warning with data timestamp and error summary', async () => {
  const { browser, page } = await fixture({ variant: 'stale' })
  try {
    await page.evaluate(() => window.testBoard.page())
    await page.locator(CARD).hover()
    const caption = page.locator(`${CARD} [data-lb-caption]`)
    await page.waitForFunction(() => document.querySelector('[data-desktop-usage-leaderboards] [data-lb-caption]')?.textContent.includes('陈旧缓存'), null, { timeout: 2500 })
    const text = await caption.innerText()
    for (const needle of ['⚠ 陈旧缓存', '数据时点', 'hf-mirror: timeout', 'ghfast: reset']) {
      assert.ok(text.includes(needle), `stale caption missing ${needle}: ${text}`)
    }
    assert.equal(await page.locator(`${CARD} circle[data-model-key]`).count(), 5)
  } finally { await browser.close() }
})

test('empty response shows an unavailable note instead of fake axes', async () => {
  const { browser, page } = await fixture({ variant: 'empty' })
  try {
    await page.evaluate(() => window.testBoard.page())
    await page.locator(CARD).hover()
    await page.getByText('榜单数据不可用：两个分数源均无数据').waitFor({ timeout: 2500 })
    assert.equal(await page.locator(`${CARD} svg`).count(), 0)
    assert.equal(await page.locator(`${CARD} circle`).count(), 0)
  } finally { await browser.close() }
})

test('refresh button is single-flight, uses refresh=1, and a failed refresh keeps data', async () => {
  const { browser, page } = await fixture({ deferred: true })
  try {
    await page.evaluate(() => window.testBoard.page())
    await page.locator(CARD).hover()
    await page.waitForFunction(() => window.testBoard.pendingCount() === 1)
    assert.deepEqual(await page.evaluate(() => window.testBoard.lbLog()), ['/leaderboards'])
    await page.evaluate(() => window.testBoard.resolve(0))
    await page.locator(`${CARD} circle[data-model-key="p4"]`).waitFor({ timeout: 2500 })
    await page.evaluate(() => { window.testBoard.lbRefresh(); window.testBoard.lbRefresh(); window.testBoard.lbRefresh() })
    await page.waitForFunction(() => window.testBoard.pendingCount() === 2)
    assert.deepEqual(await page.evaluate(() => window.testBoard.lbLog()), ['/leaderboards', '/leaderboards?refresh=1'])
    assert.equal(await page.getByRole('button', { name: '刷新中…' }).isDisabled(), true)
    await page.evaluate(() => window.testBoard.fail(1))
    await page.getByText(/刷新失败，保留上次成功的数据/).waitFor({ timeout: 2500 })
    assert.equal(await page.locator(`${CARD} circle[data-model-key="p4"]`).count(), 1)
    await page.evaluate(() => window.testBoard.lbRefresh())
    await page.waitForFunction(() => window.testBoard.pendingCount() === 3)
    assert.equal((await page.evaluate(() => window.testBoard.lbLog())).at(-1), '/leaderboards?refresh=1')
    await page.evaluate(() => window.testBoard.resolve(2))
    await page.getByRole('button', { name: '刷新榜单' }).waitFor({ timeout: 2500 })
  } finally { await browser.close() }
})

test('first-load failure shows error bar with retry; retry recovers', async () => {
  const { browser, page } = await fixture({ deferred: true })
  try {
    await page.evaluate(() => window.testBoard.page())
    await page.locator(CARD).hover()
    await page.waitForFunction(() => window.testBoard.pendingCount() === 1)
    // loading skeleton keeps geometry, no dots yet
    assert.equal(await page.locator(`${CARD} circle`).count(), 0)
    assert.ok(await page.locator(`${CARD} .animate-pulse`).count() > 0)
    await page.evaluate(() => window.testBoard.fail(0))
    await page.getByText(/榜单数据不可用（leaderboard fixture unavailable）/).waitFor({ timeout: 2500 })
    await page.getByRole('button', { name: '重试' }).click()
    await page.waitForFunction(() => window.testBoard.pendingCount() === 2)
    assert.equal((await page.evaluate(() => window.testBoard.lbLog())).at(-1), '/leaderboards?refresh=1')
    await page.evaluate(() => window.testBoard.resolve(1))
    await page.locator(`${CARD} circle[data-model-key="p4"]`).waitFor({ timeout: 2500 })
    assert.equal(await page.getByRole('button', { name: '重试' }).count(), 0)
  } finally { await browser.close() }
})

test('unmount/remount leaves no residue, reuses the fresh snapshot, and revalidates after 24h', async () => {
  const { browser, page } = await fixture({ clock: '2026-11-29T08:00:00Z' })
  try {
    const errors = []
    page.on('pageerror', error => errors.push(error.message))
    await page.evaluate(() => window.testBoard.page())
    await page.locator(CARD).hover()
    await page.locator(`${CARD} circle[data-model-key="p4"]`).waitFor({ timeout: 2500 })
    assert.equal((await page.evaluate(() => window.testBoard.lbLog())).length, 1)
    await page.evaluate(() => window.testBoard.pageOff())
    await page.locator(CARD).waitFor({ state: 'detached', timeout: 2500 })
    assert.equal(await page.locator('[data-lb-tip]').count(), 0)
    await page.evaluate(() => window.testBoard.page())
    await page.locator(CARD).hover()
    await page.locator(`${CARD} circle[data-model-key="p4"]`).waitFor({ timeout: 2500 })
    assert.equal((await page.evaluate(() => window.testBoard.lbLog())).length, 1)
    await page.evaluate(() => window.testBoard.pageOff())
    await page.locator(CARD).waitFor({ state: 'detached', timeout: 2500 })
    await page.clock.setSystemTime(new Date('2026-11-30T09:00:00Z'))
    await page.evaluate(() => window.testBoard.page())
    await page.locator(CARD).hover()
    await page.waitForFunction(() => window.testBoard.lbLog().length === 2, null, { timeout: 2500 })
    await page.locator(`${CARD} circle[data-model-key="p4"]`).waitFor({ timeout: 2500 })
    assert.equal(await page.locator(CARD).count(), 1)
    assert.deepEqual(errors, [])
  } finally { await browser.close() }
})

test('connection switch discards the old snapshot and ignores late replies', async () => {
  const { browser, page } = await fixture({ deferred: true })
  try {
    await page.evaluate(() => window.testBoard.page())
    await page.locator(CARD).hover()
    await page.waitForFunction(() => window.testBoard.pendingCount() === 1)
    await page.evaluate(() => window.testBoard.resolve(0))
    await page.locator(`${CARD} circle[data-model-key="p4"]`).waitFor({ timeout: 2500 })
    await page.evaluate(() => window.testBoard.connection('remote'))
    await page.waitForFunction(() => window.testBoard.pendingCount() === 2, null, { timeout: 2500 })
    assert.equal(await page.locator(`${CARD} circle[data-model-key]`).count(), 0)
    await page.evaluate(() => window.testBoard.resolve(1))
    await page.locator(`${CARD} circle[data-model-key="p4"]`).waitFor({ timeout: 2500 })
    assert.deepEqual(await page.evaluate(() => window.testBoard.lbLog()), ['/leaderboards', '/leaderboards'])
  } finally { await browser.close() }
})
// ---------------------------------------------------------------------------
// v0.5.1: right-side model list, smaller dots, configured rings, only-local
// ---------------------------------------------------------------------------

const rowKeys = page => page.locator(`${CARD} [data-lb-row]`).evaluateAll(els => els.map(el => el.getAttribute('data-model-key')))

test('model list renders score-sorted rows; dots are one size smaller; configured rings present', async () => {
  const { browser, page } = await fixture()
  try {
    await page.evaluate(() => window.testBoard.page())
    await page.locator(CARD).hover()
    await page.locator(`${CARD} [data-lb-list]`).waitFor({ timeout: 2500 })
    // aa scores: p1 62.2 > p0 58 > p2 57.1 > p4 54.5 > p5 49.3
    assert.deepEqual(await rowKeys(page), ['p1', 'p0', 'p2', 'p4', 'p5'])
    const firstRowText = await page.locator(`${CARD} [data-lb-row][data-model-key="p1"]`).innerText()
    assert.ok(firstRowText.includes('GPT-6.2 Astra') && firstRowText.includes('62.2'), firstRowText)
    // dots shrunk to r=3.5
    const r = await page.locator(`${CARD} circle[data-model-key="p0"]`).getAttribute('r')
    assert.equal(r, '3.5')
    // configured outer rings use data-ring-for so dot selectors stay unique
    const rings = await page.locator(`${CARD} [data-config-ring="1"]`).evaluateAll(els => els.map(el => el.getAttribute('data-ring-for')).sort())
    assert.deepEqual(rings, ['p0', 'p4', 'p5'])
    assert.deepEqual(await attrKeys(page, 'data-configured'), ['p0', 'p4', 'p5'])
    // row badges: configured rows p0/p4/p5, local rows p0/p4
    const rowConfigured = await page.locator(`${CARD} [data-lb-row][data-configured="1"]`).evaluateAll(els => els.map(el => el.getAttribute('data-model-key')).sort())
    assert.deepEqual(rowConfigured, ['p0', 'p4', 'p5'])
  } finally { await browser.close() }
})

test('search narrows rows and dims non-matching dots; no-match shows guidance', async () => {
  const { browser, page } = await fixture()
  try {
    await page.evaluate(() => window.testBoard.page())
    await page.locator(CARD).hover()
    await page.locator(`${CARD} [data-lb-search]`).waitFor({ timeout: 2500 })
    await page.locator(`${CARD} [data-lb-search]`).pressSequentially('qwen')
    await page.waitForFunction(() => document.querySelectorAll('[data-desktop-usage-leaderboards] [data-lb-row]').length === 1, null, { timeout: 2500 })
    assert.deepEqual(await rowKeys(page), ['p4'])
    assert.deepEqual(await attrKeys(page, 'data-lb-dim'), ['p0', 'p1', 'p2', 'p5'])
    await page.locator(`${CARD} [data-lb-search]`).press('ControlOrMeta+a')
    await page.locator(`${CARD} [data-lb-search]`).pressSequentially('zzzz-no-such')
    await page.waitForFunction(() => document.querySelectorAll('[data-desktop-usage-leaderboards] [data-lb-row]').length === 0, null, { timeout: 2500 })
    assert.equal(await page.locator(`${CARD} [data-lb-list]`).getByText('没有匹配搜索的模型').count(), 1)
    await page.locator(`${CARD} [data-lb-search]`).press('ControlOrMeta+a')
    await page.locator(`${CARD} [data-lb-search]`).press('Backspace')
    await page.waitForFunction(() => document.querySelectorAll('[data-desktop-usage-leaderboards] [data-lb-row]').length === 5, null, { timeout: 2500 })
    assert.equal(await page.locator(`${CARD} [data-lb-dim]`).count(), 0)
  } finally { await browser.close() }
})

test('list row hover activates the matching dot and positions the tooltip on it', async () => {
  const { browser, page } = await fixture()
  try {
    await page.evaluate(() => window.testBoard.page())
    await page.locator(CARD).hover()
    await page.locator(`${CARD} [data-lb-row][data-model-key="p0"]`).waitFor({ timeout: 2500 })
    assert.equal(await page.locator(`${CARD} circle[data-lb-active="1"]`).count(), 0)
    await page.locator(`${CARD} [data-lb-row][data-model-key="p0"]`).hover()
    await page.locator(`${CARD} circle[data-lb-active="1"][data-model-key="p0"]`).waitFor({ timeout: 2500 })
    assert.equal(await page.locator(`${CARD} circle[data-model-key="p0"]`).getAttribute('r'), '6')
    await page.waitForFunction(() => {
      const tip = document.querySelector('[data-desktop-usage-leaderboards] [data-lb-tip]')
      return tip && tip.style.opacity === '1' && tip.textContent.includes('Claude Opus 5.5 (High)') && tip.textContent.includes('已配置：我的线路')
    }, null, { timeout: 2500 })
    await page.locator(`${CARD} [data-lb-caption]`).hover()
    await page.waitForFunction(() => !document.querySelector('[data-desktop-usage-leaderboards] circle[data-lb-active="1"]'), null, { timeout: 2500 })
    assert.equal(await page.locator(`${CARD} circle[data-model-key="p0"]`).getAttribute('r'), '3.5')
  } finally { await browser.close() }
})

test('only-local toggle narrows chart and list to used-or-configured models in both sources', async () => {
  const { browser, page } = await fixture()
  try {
    await page.evaluate(() => window.testBoard.page())
    await page.locator(CARD).hover()
    await page.locator(`${CARD} circle[data-model-key="p4"]`).waitFor({ timeout: 2500 })
    const toggle = page.locator(`${CARD} [data-lb-only-local]`)
    assert.equal(await toggle.getAttribute('aria-pressed'), 'false')
    await toggle.click()
    await page.waitForFunction(() => document.querySelectorAll('[data-desktop-usage-leaderboards] circle[data-model-key]').length === 3, null, { timeout: 2500 })
    // p5 appears purely because it is configured (no local usage, no cost)
    assert.deepEqual(await dotKeys(page), ['p0', 'p4', 'p5'])
    assert.deepEqual(await rowKeys(page), ['p0', 'p4', 'p5'])
    assert.equal(await toggle.getAttribute('aria-pressed'), 'true')
    await page.locator(`${CARD} [data-lb-caption]`).waitFor({ state: 'visible' })
    const text = await page.locator(`${CARD} [data-lb-caption]`).innerText()
    assert.ok(text.includes('当前 3 点'), text)
    // arena source: local/configured among arena-scored points = p0 + p6
    await page.locator(`${CARD} [data-lb-source="arena"]`).click()
    await page.waitForFunction(() => document.querySelectorAll('[data-desktop-usage-leaderboards] circle[data-model-key]').length === 2, null, { timeout: 2500 })
    assert.deepEqual(await dotKeys(page), ['p0', 'p6'])
    await toggle.click()
    await page.waitForFunction(() => document.querySelectorAll('[data-desktop-usage-leaderboards] circle[data-model-key]').length === 5, null, { timeout: 2500 })
    assert.deepEqual(await dotKeys(page), ['p0', 'p1', 'p2', 'p3', 'p6'])
  } finally { await browser.close() }
})
// ---------------------------------------------------------------------------
// v0.5.2: click-to-select (list + ranking), kill zones, Pareto frontier
// ---------------------------------------------------------------------------

test('list row click selects a model, shows kill/dead zones, and toggles off', async () => {
  const { browser, page } = await fixture()
  try {
    await page.evaluate(() => window.testBoard.page())
    await page.locator(CARD).hover()
    await page.locator(`${CARD} [data-lb-row][data-model-key="p1"]`).waitFor({ timeout: 2500 })
    assert.equal(await page.locator(`${CARD} [data-lb-killzone]`).count(), 0)
    await page.locator(`${CARD} [data-lb-row][data-model-key="p1"]`).click()
    await page.locator(`${CARD} circle[data-lb-selected="1"][data-model-key="p1"]`).waitFor({ timeout: 2500 })
    // selection survives leaving the list (persistent, unlike hover)
    await page.locator(`${CARD} [data-lb-caption]`).hover()
    await page.locator(`${CARD} circle[data-lb-selected="1"][data-model-key="p1"]`).waitFor({ timeout: 2500 })
    // p1 (62.2, $3.1): kill zone = score<62.2 & cost>3.1 -> p0 only; dead zone = none
    const killzone = page.locator(`${CARD} [data-lb-killzone]`)
    const deadzone = page.locator(`${CARD} [data-lb-deadzone]`)
    await killzone.waitFor({ timeout: 2500 })
    assert.equal(await killzone.getAttribute('data-count'), '1')
    assert.equal(await deadzone.getAttribute('data-count'), '0')
    assert.equal(await page.locator(`${CARD} [data-lb-killzone] text`).count(), 1)
    assert.ok((await page.locator(`${CARD} [data-lb-killzone] text`).textContent()).includes('斩杀区（1）'))
    // geometry: kill rect starts at p1 and p0 sits inside it (right-bottom of p1)
    const rect = await page.locator(`${CARD} [data-lb-killzone] rect`).evaluate(el => ({ x: Number(el.getAttribute('x')), y: Number(el.getAttribute('y')) }))
    const p1 = await page.locator(`${CARD} circle[data-model-key="p1"]`).evaluate(el => ({ x: Number(el.getAttribute('cx')), y: Number(el.getAttribute('cy')) }))
    const p0 = await page.locator(`${CARD} circle[data-model-key="p0"]`).evaluate(el => ({ x: Number(el.getAttribute('cx')), y: Number(el.getAttribute('cy')) }))
    assert.ok(Math.abs(rect.x - p1.x) < 0.01 && Math.abs(rect.y - p1.y) < 0.01)
    assert.ok(p0.x > rect.x && p0.y > rect.y)
    // guide lines to both axes
    assert.equal(await page.locator(`${CARD} [data-lb-guide]`).count(), 2)
    // caption carries the selection summary
    const captionText = await page.locator(`${CARD} [data-lb-caption]`).innerText()
    assert.ok(captionText.includes('斩杀 1 · 被斩杀 0'), captionText)
    // click again to deselect
    await page.locator(`${CARD} [data-lb-row][data-model-key="p1"]`).click()
    await page.waitForFunction(() => !document.querySelector('[data-desktop-usage-leaderboards] [data-lb-killzone]'), null, { timeout: 2500 })
    assert.equal(await page.locator(`${CARD} circle[data-lb-selected="1"]`).count(), 0)
    assert.equal(await page.locator(`${CARD} [data-lb-guide]`).count(), 0)
  } finally { await browser.close() }
})

test('usage ranking row click selects the matching point; unknown model notifies', async () => {
  const { browser, page } = await fixture()
  try {
    await page.evaluate(() => window.testBoard.page())
    await page.locator(CARD).hover()
    await page.locator(`${CARD} circle[data-model-key="p4"]`).waitFor({ timeout: 2500 })
    // ranking rows come from /report usageRows: "qwen4-max" maps to p4 via local.models
    await page.locator('[data-usage-model="qwen4-max"]').click()
    await page.locator(`${CARD} circle[data-lb-selected="1"][data-model-key="p4"]`).waitFor({ timeout: 2500 })
    assert.equal(await page.locator(`${CARD} [data-lb-guide]`).count(), 2)
    // a model with no chart point: selection unchanged + info notify
    await page.locator('[data-usage-model="mystery-model"]').click()
    await page.locator(`${CARD} circle[data-lb-selected="1"][data-model-key="p4"]`).waitFor({ timeout: 2500 })
    const notified = await page.evaluate(() => window.__notified || [])
    assert.equal(notified.length, 1)
    assert.ok(String(notified[0].message).includes('mystery-model'), JSON.stringify(notified))
  } finally { await browser.close() }
})

test('selection follows the model when a refresh reassigns pN keys', async () => {
  const { browser, page } = await fixture({ deferred: true })
  try {
    await page.evaluate(() => window.testBoard.page())
    await page.waitForFunction(() => window.testBoard.pendingCount() === 1)
    await page.evaluate(() => window.testBoard.resolve(0))
    await page.locator('[data-usage-model="qwen4-max"]').click()
    const selected = page.locator(`${CARD} circle[data-lb-selected="1"]`)
    assert.equal(await selected.getAttribute('data-model-key'), 'p4')
    await page.evaluate(() => window.testBoard.lbRefresh())
    await page.waitForFunction(() => window.testBoard.pendingCount() === 2)
    const order = sample.points.map((_, i) => i)
    ;[order[0], order[4]] = [order[4], order[0]]
    await page.evaluate(order => window.testBoard.resolve(1, order), order)
    await page.waitForFunction(() => !document.querySelector('[data-desktop-usage-leaderboards] button:disabled'))
    assert.equal(await selected.getAttribute('data-model-key', { timeout: 2500 }), 'p0')
    await page.locator(`${CARD} [data-lb-row][data-model-key="p0"]`).click()
    await selected.waitFor({ state: 'detached', timeout: 2500 })
  } finally { await browser.close() }
})

for (const switchScope of ['connection', 'profile']) {
  test(`selection clears on ${switchScope} switch even with the same leaderboard`, async () => {
    const { browser, page } = await fixture({ deferred: true })
    try {
      await page.evaluate(() => window.testBoard.page())
      await page.waitForFunction(() => window.testBoard.pendingCount() === 1)
      await page.evaluate(() => window.testBoard.resolve(0))
      const row = page.locator(`${CARD} [data-lb-row][data-model-key="p4"]`)
      const selected = page.locator(`${CARD} circle[data-lb-selected="1"]`)
      await row.click()
      await selected.waitFor({ timeout: 2500 })
      await page.evaluate(kind => window.testBoard[kind]('other'), switchScope)
      await page.waitForFunction(() => window.testBoard.pendingCount() === 2)
      await page.evaluate(() => window.testBoard.resolve(1))
      await row.waitFor({ timeout: 2500 })
      assert.equal(await selected.count(), 0)
      assert.equal(await page.locator(`${CARD} [data-lb-guide]`).count(), 0)
    } finally { await browser.close() }
  })
}

test('pareto frontier dashed polyline follows the non-dominated points', async () => {
  const { browser, page } = await fixture()
  try {
    await page.evaluate(() => window.testBoard.page())
    await page.locator(CARD).hover()
    await page.locator(`${CARD} [data-lb-pareto]`).waitFor({ timeout: 2500 })
    // aa+blended: valued p4(0.9,54.5), p1(3.1,62.2), p0(8.2,58 dominated) -> frontier p4,p1
    const pareto = page.locator(`${CARD} [data-lb-pareto]`)
    assert.equal(await pareto.getAttribute('data-lb-pareto-count'), '2')
    const points = await pareto.getAttribute('points')
    const p4xy = await page.locator(`${CARD} circle[data-model-key="p4"]`).evaluate(el => `${el.getAttribute('cx')},${el.getAttribute('cy')}`)
    const p1xy = await page.locator(`${CARD} circle[data-model-key="p1"]`).evaluate(el => `${el.getAttribute('cx')},${el.getAttribute('cy')}`)
    assert.ok(points.startsWith(p4xy) && points.endsWith(p1xy), `frontier ${points} vs ${p4xy} ${p1xy}`)
    assert.equal(await pareto.getAttribute('stroke-dasharray'), '6 4')
    // switching cost basis recomputes; switching to arena keeps a 2-point frontier (p1,p0)
    await page.locator(`${CARD} [data-lb-cost="task"]`).click()
    await page.waitForFunction(() => document.querySelector('[data-desktop-usage-leaderboards] [data-lb-pareto]')?.getAttribute('data-lb-pareto-count') === '2', null, { timeout: 2500 })
    await page.locator(`${CARD} [data-lb-source="arena"]`).click()
    await page.waitForFunction(() => document.querySelector('[data-desktop-usage-leaderboards] [data-lb-pareto]')?.getAttribute('data-lb-pareto-count') === '2', null, { timeout: 2500 })
  } finally { await browser.close() }
})