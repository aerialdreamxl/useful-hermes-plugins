// Run with node --test tests/desktop.test.cjs.
// Set HERMES_DESKTOP_SOURCE to the host's apps/desktop or HERMES_TEST_DEPS to an isolated dependency directory.
// Optionally set HERMES_TEST_BROWSER to an installed Chromium/Edge executable.
const assert = require('node:assert/strict')
const fs = require('node:fs')
const path = require('node:path')
const { createRequire } = require('node:module')
const { test: nodeTest } = require('node:test')
const desktop = process.env.HERMES_TEST_DEPS || process.env.HERMES_DESKTOP_SOURCE
let build, chromium, skipped
if (!desktop) {
  skipped = 'Set HERMES_DESKTOP_SOURCE (Hermes apps/desktop) or HERMES_TEST_DEPS (isolated dependencies)'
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

const css = `
  * { box-sizing: border-box; }
  body { margin: 0; font: 14px/1.4 sans-serif; --ui-text-tertiary: rgb(128,128,128); }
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

async function fixture({ deferred = false, clock, portal = false } = {}) {
  const harness = `
    import React, { useLayoutEffect } from 'react';
    import { createPortal } from 'react-dom';
    import { createRoot } from 'react-dom/client';
    import { host } from 'sdk-stub';
    import plugin from 'desktop-usage';
    const date = d => d.toISOString().slice(0,10);
    const today = date(new Date(Date.now()+8*3600000));
    const day = date(new Date(Date.now()+8*3600000-86400000));
    const rows = [[today,'burst','',10,0,0,0,0,10,'Line A','route-a'],[today,'steady','',1,0,0,0,0,6,'Line A','route-a'],[day,'steady','',2,0,0,0,0,6,'Line B','route-b'],[today,'steady','approval',5,0,0,0,0,80,null,'route-unknown'],[today,'aux-only','approval',1,0,0,0,0,99,null,'route-unknown'],['2000-01-01','archive','',1,0,0,0,0,1,'Line A','route-a']];
    const report = name => ({usageRows: name ? [[today,name,'',17,0,0,0,0,1,null,'']] : rows,sessionRows:[[today,1],[day,2],['2000-01-01',3]],messageRows:[[today,22,2]]});
    const calls = [], contributions = {};
    plugin.register({register(v){contributions[v.id]=v}, onDispose(){}, setTimeout(fn,ms){const id=setTimeout(fn,ms);return ()=>clearTimeout(id)}, addEventListener(el,event,fn){el.addEventListener(event,fn);return ()=>el.removeEventListener(event,fn)}, rest(path){
      if (String(path).startsWith('/leaderboards')) return Promise.resolve({arena:null,aa:null,points:[],stats:{arenaCount:0,aaCount:0,joined:0,localModels:0,localMatched:0,localUnmatched:0}});
      if (${deferred}) return new Promise((resolve,reject)=>calls.push({resolve,reject}));
      return Promise.resolve(report());
    }});
    const box=document.querySelector('[data-slot="composer-bounds"]'), intro=box.firstElementChild;
    const dock=document.querySelector('[data-slot="composer-dock"]'), surface=dock.parentElement;
    const portalHost=document.createElement('div');
    portalHost.dataset.composerOwner='fixture'; portalHost.style.display='contents';
    const anchor=document.createElement('div'); anchor.style.display='contents';
    function PortalComposer() {
      useLayoutEffect(() => { anchor.appendChild(portalHost); return () => portalHost.remove() }, []);
      return createPortal(<div id="portal-underside">{contributions.hero.render()}</div>, portalHost);
    }
    const hero=createRoot(document.querySelector('#underside')), page=createRoot(document.querySelector('#usage'));
    const makeHero=()=>${portal} ? React.createElement(PortalComposer) : contributions.hero.render();
    dock.appendChild(anchor);
    window.testBoard={mount:()=>hero.render(makeHero()),unmount:()=>hero.render(null),open:()=>intro.remove(),fresh:()=>box.appendChild(intro),page:()=>{document.querySelector('main').hidden=true;page.render(contributions.page.render())},pageOff:()=>page.render(null),
      float:()=>{portalHost.dataset.floatingComposerTarget='fixture'; document.body.appendChild(portalHost)},
      dock:()=>{delete portalHost.dataset.floatingComposerTarget; anchor.appendChild(portalHost)},
      calls:()=>calls.length, resolve:(i,name)=>calls[i].resolve(report(name)), fail:i=>calls[i].reject(new Error('fixture unavailable')),
      profile:v=>host.state.profile.set(v), connection:v=>host.state.connectionId.set(v),
      refresh:()=>document.querySelector('#usage button').click()};
  `
  const pluginSource = source.replace(/from '@hermes\/plugin-sdk'/, 'from "sdk-stub"')
  const sdk = `import {createElement,useSyncExternalStore} from 'react';
    const atom = initial => { let value=initial; const listeners=new Set(); return {get:()=>value,listen:fn=>{listeners.add(fn);return ()=>listeners.delete(fn)},set:v=>{value=v;for(const fn of listeners)fn()}} };
    export const COMPOSER_AREAS={underside:'composer.underside'}, ROUTES_AREA='routes', SIDEBAR_NAV_AREA='sidebar', ScrollArea=p=>createElement('div',p), host={state:{focusedStoredSessionId:atom('stale-session'),activeSessionId:atom('stale-runtime'),profile:atom('default'),connectionId:atom('local')}}, useValue=x=>useSyncExternalStore(x.listen,x.get);`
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

test('home appears between normal greeting and input, reacts to navigation and resize, and unmounts cleanly', async () => {
  const { browser, page } = await fixture()
  try {
    const errors = []
    page.on('pageerror', error => errors.push(error.message))
    const hero = page.locator('[data-desktop-usage-hero]')
    await page.evaluate(() => window.testBoard.mount())
    await hero.waitFor({ state: 'visible', timeout: 2500 })
    const geometry = await hero.evaluate(el => ({
      aboveInput: el.getBoundingClientRect().bottom < document.querySelector('form').getBoundingClientRect().top,
      belowGreeting: el.getBoundingClientRect().top > document.querySelector('#greeting').getBoundingClientRect().bottom,
      sameParent: !!el.closest('#underside')
    }))
    assert.deepEqual(geometry, { aboveInput:true, belowGreeting:true, sameParent:true })
    await hero.getByRole('button', { name:'7 天' }).click()
    await page.evaluate(() => window.testBoard.open())
    await hero.waitFor({ state:'hidden', timeout:2500 })
    await page.evaluate(() => window.testBoard.fresh())
    await hero.waitFor({ state:'visible', timeout:2500 })
    await page.setViewportSize({ width:960, height:290 })
    await hero.waitFor({ state:'hidden', timeout:2500 })
    await page.setViewportSize({ width:960, height:720 })
    await hero.waitFor({ state:'visible', timeout:2500 })
    await page.evaluate(() => window.testBoard.unmount())
    await hero.waitFor({ state:'detached', timeout:2500 })
    await page.evaluate(() => window.testBoard.mount())
    await hero.waitFor({ state:'visible', timeout:2500 })
    assert.equal(await hero.count(), 1)
    assert.deepEqual(errors,[])
  } finally { await browser.close() }
})

test('home appears after the composer portal is attached and returns after re-docking', async () => {
  const { browser, page } = await fixture({ portal:true })
  try {
    const errors = []
    page.on('pageerror', error => errors.push(error.message))
    await page.evaluate(() => window.testBoard.mount())
    const hero = page.locator('[data-desktop-usage-hero]')
    await hero.waitFor({ state:'visible', timeout:2500 })
    await hero.locator('[data-du-tip]').last().waitFor({ state:'visible', timeout:2500 })
    await page.evaluate(() => window.testBoard.float())
    await hero.waitFor({ state:'hidden', timeout:2500 })
    await page.evaluate(() => window.testBoard.dock())
    await hero.waitFor({ state:'visible', timeout:2500 })
    assert.equal(await page.locator('#portal-underside [data-desktop-usage-hero]').count(), 1)
    await page.evaluate(() => window.testBoard.unmount())
    await hero.waitFor({ state:'detached', timeout:2500 })
    assert.deepEqual(errors, [])
  } finally { await browser.close() }
})

test('Usage renders provider labels without merging duplicate model names and sums calls across days', async () => {
  const { browser, page } = await fixture()
  try {
    await page.evaluate(() => window.testBoard.page())
    const usage = page.locator('#usage')
    await usage.getByText('模型用量排行').waitFor()
    const labels = usage.locator('em').filter({ hasText:/Line [AB]|未知来源/ })
    await labels.first().waitFor({ timeout:2500 })
    assert.deepEqual((await labels.allTextContents()).sort(), ['(Line A)','(Line A)','(Line B)','(未知来源)','(未知来源)'].sort())
    assert.equal(await labels.first().evaluate(el => getComputedStyle(el).fontStyle), 'italic')
    assert.equal(await labels.first().evaluate(el => getComputedStyle(el).color), 'rgb(128, 128, 128)')
    for (const [label, tokens] of [['(Line A)', '1 Tokens'], ['(Line B)', '2 Tokens'], ['(未知来源)', '5 Tokens']]) {
      const row = usage.locator('[title="steady ' + label + '"]').locator('..')
      assert.equal(await row.getByText(tokens, { exact:true }).count(), 1)
    }
    const mostUsed = usage.getByText('最常用模型', {exact:true}).locator('..')
    assert.match(await mostUsed.innerText(), /steady/)
    const heat = () => usage.locator('[data-du-day]').evaluateAll(els => els.map(el => el.getAttribute('data-du-tip')))
    const baseline = await heat()
    await usage.getByRole('button', {name:'全部'}).click()
    assert.equal(await usage.getByText('archive', {exact:true}).count(), 1)
    await usage.getByRole('button', {name:'7 天'}).click()
    assert.equal(await usage.getByText('archive', {exact:true}).count(), 0)
    assert.deepEqual(await heat(),baseline)
  } finally { await browser.close() }
})

test('loading and first failure show no numeric heat tooltip; retry shows real zeros', async () => {
  const { browser, page } = await fixture({deferred:true})
  try {
    await page.evaluate(() => window.testBoard.page())
    await page.waitForFunction(() => window.testBoard.calls() === 1)
    assert.equal(await page.locator('[data-du-tip]').count(), 0)
    await page.evaluate(() => window.testBoard.fail(0))
    await page.getByText(/fixture unavailable/).waitFor({timeout:2500})
    assert.equal(await page.locator('[data-du-tip]').count(), 0)
    await page.evaluate(() => window.testBoard.refresh())
    await page.waitForFunction(() => window.testBoard.calls() === 2)
    await page.evaluate(() => window.testBoard.resolve(1))
    await page.locator('[data-du-tip$="— 0 Tokens"]').first().waitFor({timeout:2500})
  } finally { await browser.close() }
})

test('refresh clicks share one request and failed refresh keeps data', async () => {
  const { browser, page } = await fixture({deferred:true})
  try {
    await page.evaluate(() => window.testBoard.page())
    await page.waitForFunction(() => window.testBoard.calls() === 1)
    await page.evaluate(() => window.testBoard.resolve(0, 'saved-model'))
    await page.locator('[title="saved-model (未知来源)"]').waitFor({timeout:2500})
    await page.evaluate(() => { const b=window.testBoard; b.refresh(); b.refresh(); b.refresh() })
    await page.getByRole('button', {name:'刷新中…'}).waitFor({timeout:2500})
    assert.equal(await page.evaluate(() => window.testBoard.calls()), 2)
    assert.equal(await page.getByRole('button', {name:'刷新中…'}).isDisabled(), true)
    await page.evaluate(() => window.testBoard.fail(1))
    await page.getByText(/fixture unavailable/).waitFor({timeout:2500})
    assert.equal(await page.locator('[title="saved-model (未知来源)"]').count(), 1)
    assert.equal(await page.getByText(/上次更新/).count(), 1)
  } finally { await browser.close() }
})

test('reopening the page revalidates an expired snapshot', async () => {
  const { browser, page } = await fixture({ deferred:true, clock:'2026-11-29T08:00:00Z' })
  try {
    const model = page.locator('[title="saved-model (未知来源)"]')
    await page.evaluate(() => window.testBoard.page())
    await page.waitForFunction(() => window.testBoard.calls() === 1)
    await page.evaluate(() => window.testBoard.resolve(0, 'saved-model'))
    await model.waitFor({timeout:2500})
    await page.evaluate(() => window.testBoard.pageOff())
    await model.waitFor({state:'detached',timeout:2500})
    await page.evaluate(() => window.testBoard.page())
    await model.waitFor({timeout:2500})
    assert.equal(await page.evaluate(() => window.testBoard.calls()), 1)
    await page.evaluate(() => window.testBoard.pageOff())
    await model.waitFor({state:'detached',timeout:2500})
    await page.clock.setSystemTime(new Date('2026-11-29T08:02:00Z'))
    await page.evaluate(() => window.testBoard.page())
    await page.waitForFunction(() => window.testBoard.calls() === 2, null, {timeout:2500})
    assert.equal(await model.count(), 1)
  } finally { await browser.close() }
})

test('source switch removes old data and ignores late replies', async () => {
  const { browser, page } = await fixture({deferred:true})
  try {
    const model = name => page.locator(`[title="${name} (未知来源)"]`)
    await page.evaluate(() => window.testBoard.page())
    await page.waitForFunction(() => window.testBoard.calls() === 1)
    await page.evaluate(() => window.testBoard.resolve(0, 'local-default'))
    await model('local-default').waitFor({timeout:2500})
    await page.evaluate(() => window.testBoard.refresh())
    await page.waitForFunction(() => window.testBoard.calls() === 2)
    await page.evaluate(() => window.testBoard.profile('second'))
    await page.waitForFunction(() => window.testBoard.calls() === 3, null, {timeout:2500})
    assert.equal(await model('local-default').count(), 0)
    await page.evaluate(() => window.testBoard.connection('remote'))
    await page.waitForFunction(() => window.testBoard.calls() === 4, null, {timeout:2500})
    await page.evaluate(() => window.testBoard.resolve(3, 'remote-second'))
    await model('remote-second').waitFor({timeout:2500})
    await page.evaluate(async () => {
      window.testBoard.resolve(1, 'stale-default'); window.testBoard.resolve(2, 'stale-second');
      await new Promise(requestAnimationFrame); await new Promise(requestAnimationFrame)
    })
    assert.equal(await model('remote-second').count(), 1)
    assert.equal(await model('stale-default').count() + await model('stale-second').count(), 0)
  } finally { await browser.close() }
})

test('Beijing midnight advances the heatmap in a UTC browser', async () => {
  const { browser, page } = await fixture({ clock:'2026-11-29T15:59:30Z' })
  try {
    await page.evaluate(() => window.testBoard.page())
    const latest = () => page.locator('#usage [data-du-day]').last().getAttribute('data-du-day')
    assert.equal(await latest(), '2026-11-29')
    await page.clock.runFor(31_000)
    assert.equal(await latest(), '2026-11-30')
    await page.clock.setSystemTime(new Date('2026-12-06T16:00:01Z'))
    await page.evaluate(() => window.dispatchEvent(new Event('focus')))
    await page.getByRole('button', {name:'7 天'}).click()
    assert.equal(await latest(), '2026-12-07')
    assert.equal(await page.locator('[title="burst (Line A)"]').count(), 0)
  } finally { await browser.close() }
})

test('Usage heatmap fits the content width in a narrow window', async () => {
  const { browser, page } = await fixture()
  try {
    await page.setViewportSize({width:360,height:720})
    await page.evaluate(() => window.testBoard.page())
    const bounds = await page.locator('[data-desktop-usage-heat-grid]').evaluate(el => ({
      width:el.getBoundingClientRect().width, right:el.getBoundingClientRect().right, viewport:innerWidth
    }))
    assert.ok(bounds.width > 150 && bounds.right <= bounds.viewport, JSON.stringify(bounds))
  } finally { await browser.close() }
})
