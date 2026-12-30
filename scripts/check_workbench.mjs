// One browser process per run. The local Python launcher supplies an isolated port.
import { createRequire } from 'node:module'
import { strict as assert } from 'node:assert'
import { join } from 'node:path'
import { readFileSync } from 'node:fs'

const [port, fixture, out, playwright, executable] = process.argv.slice(2)
const { chromium } = createRequire(import.meta.url)(playwright)
const origin = 'http://127.0.0.1:' + port
const browser = await chromium.launch({ headless: true, executablePath: executable || undefined,
  args:['--use-mock-keychain','--password-store=basic','--disable-background-networking','--no-proxy-server'] })
const context = await browser.newContext({ viewport: {width:1440,height:935},
  acceptDownloads:true, serviceWorkers: 'block', locale:'zh-CN' })
const {session, local, target} = JSON.parse(readFileSync(0, 'utf8'))
assert(/^[a-f0-9]{64}$/.test(session))
await context.addCookies([{ name: 'pc_session', value: session, url: origin, httpOnly: true, sameSite: 'Strict'}])
const page = await context.newPage()
const errors = []
const requests = []
await context.route('**/*', route => {
  const url = new URL(route.request().url())
  if (url.origin === origin || ['data:', 'blob:'].includes(url.protocol)) return route.continue()
  errors.push('unexpected external request')
  return route.abort()
})
page.on('pageerror', e => errors.push(e.name))
page.on('request', req => requests.push(new URL(req.url()).pathname))
page.setDefaultTimeout(65000)
const click = id => page.click('#'+id)
const wait = id => page.waitForSelector('#'+id)
const count = () => page.locator('#findings-body tr').count()
const screen = id => page.screenshot({path:join(out,id+'.png')})
const report = {}
async function configure(endpoint, model, key='') {
  if (await page.locator('#settings-overlay').isHidden()) await click('btn-open-settings')
  await click('btn-new-model')
  await page.fill('#cfg-endpoint',endpoint)
  await page.fill('#cfg-model',model)
  if (key) await page.evaluate(k => { document.getElementById('cfg-key').value = k }, key)
  await click('btn-save-settings')
  await page.waitForFunction(m => $('settings-overlay').hidden && $('model-state-text').textContent.includes(m), model)
  assert.equal(await page.inputValue('#cfg-key'),'')
}
async function submit(name) {
  if (await page.locator('#pending-name').textContent() !== name)
    await page.locator('#file-input').setInputFiles(join(fixture,name))
  await click('btn-start-review')
  await click('scope-confirm')
  await page.waitForFunction(name =>
    document.getElementById('results-file').textContent === name &&
    document.getElementById('results-count').textContent.includes('条') &&
    !document.getElementById('results-panel').hidden, name)
  assert.equal(await page.inputValue('#tier-select'),'strict')
}
async function download(label) {
  for (const [button,ext] of [['excel','xlsx'],['word','docx']]){
    await click('btn-export-'+button)
    await wait('export-panel')
    const [f] = await Promise.all([page.waitForEvent('download'), click('btn-export-confirm')])
    assert(f.suggestedFilename().endsWith('.'+ext))
    await f.saveAs(join(out,label+'.'+ext))
  }
}
try {
  await page.goto(origin)
  await page.waitForFunction(()=>document.querySelector('#service-state').innerText.includes('已连接'))
  await wait('tour-layer')
  assert.equal(await page.getAttribute('#tour-layer','data-target'),'btn-open-settings')
  await screen('intro')
  const [saved] = await Promise.all([page.waitForResponse(r=>new URL(r.url()).pathname==='/api/reviews/activity/preferences'),
    click('tour-skip')])
  assert.equal((await saved.json()).tourSeen,true)
  assert(await page.locator('#tour-layer').isHidden())
  assert.equal(requests.filter(p=>p.startsWith('/api/model/session') || p==='/api/reviews/upload').length,0)
  await screen('home')
  assert.equal(await page.locator('#cfg-mode').count(),0)
  await page.locator('#file-input').setInputFiles(join(fixture,'A.pdf'))
  await click('btn-start-review')
  await wait('settings-overlay')
  await screen('setup')
  await configure(local,'test-model')
  assert.equal(requests.filter(p=>p==='/api/reviews/upload').length,0)
  await screen('staged')
  await submit('A.pdf')
  await page.selectOption('#tier-select','standard')
  await page.waitForFunction(()=>$('results-count').textContent.includes('标准'))
  report.standard = await count()
  assert.equal(report.standard,12)
  await screen('rules')
  const turn = page.locator('#findings-body tr').filter({hasText:'3 月至 4 月'})
  assert.equal(await turn.count(),1)
  await turn.locator('.loc-link').first().click()
  await wait('evidence-panel')
  await page.locator('.page-view summary').first().click()
  await page.waitForFunction(()=>document.querySelector('.page-view img')?.naturalWidth>400)
  assert(await page.locator('#evidence-gap-note').isHidden())
  await screen('source-page')
  await click('btn-evidence-close')
  for(const [tier, word] of [['relaxed','宽松'],['strict','严格'],['standard','标准']]){
    await page.selectOption('#tier-select',tier)
    await page.waitForFunction(word=>document.getElementById('results-count').textContent.includes(word),word)
    report[tier]=await count()
  }
  await click('filter-error')
  report.filtered=await count()
  assert.equal(report.filtered,10)
  await download('rules')
  await click('btn-review-another')
  await submit('B.pdf')
  assert.equal(await count(),0)
  await click('btn-history-home')
  await wait('history-list .history-item')
  await screen('history')
  await page.locator('.history-item').filter({hasText:'A.pdf'}).locator('button').click()
  await page.waitForFunction(()=> $('results-file').textContent === 'A.pdf' && $('results-count').textContent.includes('严格'))
  await page.selectOption('#tier-select','standard')
  await page.waitForFunction(()=>document.querySelectorAll('#findings-body tr').length===12)
  assert.equal(requests.filter(p=>p==='/api/reviews/start').length,2)
  report.reopened = await count()
  await click('btn-review-another')
  await configure(target.endpoint,target.model,target.key)
  await submit('conflict.docx')
  report.modelCount=await count()
  assert(report.modelCount>0)
  await wait('findings-body .source-kind')
  assert((await page.textContent('#findings-body')).includes('分配'))
  await screen('semantic')
  await page.locator('#findings-body tr').filter({hasText:'AI 语义审稿'}).filter({hasText:'出生月份'}).locator('.loc-link').first().click()
  await page.waitForSelector('#evidence-body .evidence-card.is-related')
  assert((await page.textContent('#evidence-body')).includes('随机序列'))
  assert((await page.textContent('#evidence-body')).includes('出生月份'))
  await screen('semantic-evidence')
  await click('btn-evidence-close')
  const weight = page.locator('#findings-body tr').filter({hasText:'AI 语义审稿'}).filter({hasText:'体重'})
  if(await weight.count()){
    await weight.locator('.loc-link').first().click()
    await page.waitForSelector('#evidence-body .evidence-card.is-related')
    assert((await page.textContent('#evidence-body')).includes('称量'))
    assert((await page.textContent('#evidence-body')).includes('自行填报'))
    await screen('clinical-source')
    await click('btn-evidence-close')
  }
  await download('semantic')
  await click('btn-review-another')
  await submit('control.docx')
  report.control = await count()
  assert.equal(report.control,0)
  assert.equal(requests.filter(p=>p==='/api/reviews/start').length,4)
  assert.equal(requests.filter(p=>p==='/api/reviews/upload').length,4)
  assert.deepEqual(errors,[])
  report.browserErrors=errors.length
  console.log(JSON.stringify(report))
} catch(e){
  await page.evaluate(()=>{ const key=document.getElementById('cfg-key'); if(key) key.value='' }).catch(()=>{})
  await screen('failure')
  throw e
} finally {
  await browser.close()
}
