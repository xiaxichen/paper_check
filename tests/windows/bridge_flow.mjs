// 只由 bridge_flow.py 通过匿名管道调用。以模拟宿主运行 Browser.cs 内的桥接脚本。
import assert from 'node:assert/strict'
import {createHash, randomUUID} from 'node:crypto'
import {readFileSync} from 'node:fs'
import {createRequire} from 'node:module'
import {join} from 'node:path'

const [playwright, executablePath] = process.argv.slice(2)
const {chromium} = createRequire(import.meta.url)(playwright)
const {phase, port, modelPort, session, model, name, fixture, out, bridge} = JSON.parse(readFileSync(0, 'utf8'))
for (const p of [port, modelPort]) assert(Number.isInteger(p) && p > 1024 && p < 65536 && p !== 8765)
assert.match(session, /^[a-f0-9]{64}$/)
const origin = 'http://127.0.0.1:' + port
const endpoint = 'http://127.0.0.1:' + modelPort + '/v1'
const first = phase === 'first'
const permittedPosts = new Set(['/api/projects', '/api/model/session', '/api/reviews/upload',
  '/api/reviews/start', '/api/reviews/activity/read', '/api/reviews/activity/claim',
  '/api/reviews/activity/preferences'])
const host = function () {
  const actions = []
  let receive
  window.chrome ??= {}
  window.chrome.webview = {
    addEventListener(event, callback) { if (event === 'message') receive = callback },
    postMessage(data) {
      actions.push(data.action)
      if (data.action === 'ready') window.qa.notify('granted')
    }
  }
  window.qa = {actions, notify:permission => receive({data:{action:'native', permission, front:true}})}
}
const browser = await chromium.launch({
  headless:true, executablePath, downloadsPath:process.env.HOME,
  args:['--disable-background-networking', '--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE 127.0.0.1',
    '--no-proxy-server', '--disable-sync', '--disable-notifications', '--use-mock-keychain', '--password-store=basic']
})
const hash = data => createHash('sha256').update(data).digest('hex')
const report = {browser:browser.version(), bridgeSha256:hash(bridge), manuscripts:{}}
const errors = [], paths = []
let step = 'bootstrap', page
const click = id => page.locator('#' + id).click()
const visible = id => page.locator('#' + id).waitFor()
const screen = id => page.screenshot({path:join(out, id + '.png'), animations:'disabled'})
const calls = path => paths.filter(p => p === path).length
const response = path => page.waitForResponse(r => new URL(r.url()).pathname.endsWith(path))
const hostState = value => page.evaluate(v => window.qa.notify(v), value)

async function setup() {
  step = '首次引导'
  await visible('tour-layer')
  assert.equal(await page.getAttribute('#tour-layer', 'data-target'), 'btn-open-settings')
  await screen('01-首次引导')
  const [saved] = await Promise.all([response('/activity/preferences'), click('tour-skip')])
  assert.equal((await saved.json()).tourSeen, true)
  assert.equal(calls('/api/model/session') + calls('/api/reviews/upload'), 0)
}

async function choose(ext) {
  step = '选稿 ' + ext
  const [picker] = await Promise.all([page.waitForEvent('filechooser'), click('btn-choose-file')])
  assert.equal(picker.isMultiple(), false)
  await picker.setFiles(join(fixture, name + '.' + ext))
  await visible('pending-name')
  assert.equal(await page.textContent('#pending-name'), name + '.' + ext)
}

async function configure() {
  step = 'Windows 密钥与通知文案'
  await click('btn-start-review')
  await visible('settings-overlay')
  await click('btn-new-model')
  const copy = await page.innerText('#settings-overlay')
  assert.match(copy, /密钥由当前 Windows 账户加密保存/)
  assert.doesNotMatch(copy, /钥匙串/)
  assert.equal(await page.isChecked('#cfg-remember'), false)
  await hostState('denied')
  await visible('notify-settings')
  assert.match(await page.innerText('#notify-explanation'), /已保留应用内提醒/)
  await screen('02-Windows设置')
  await hostState('unavailable')
  assert.match(await page.innerText('#notify-explanation'), /系统通知暂时不可用/)
  await hostState('granted')
  assert.match(await page.innerText('#notify-explanation'), /通知只显示审查状态/)
  await click('btn-tour-settings')
  await visible('tour-layer')
  for (let i = 0; i < 8; ++i) {
    const target = await page.getAttribute('#tour-layer', 'data-target')
    if (target === 'notify-options') break
    await click('tour-next')
    await page.waitForFunction(t => document.querySelector('#tour-layer').dataset.target !== t, target)
  }
  assert.match(await page.innerText('#tour-text'), /Windows 系统通知/)
  await screen('03-Windows通知引导')
  await click('tour-close')
  step = '临时回环模型验证'
  await page.fill('#cfg-endpoint', endpoint)
  await page.fill('#cfg-model', model)
  assert.equal(await page.inputValue('#cfg-key'), '')
  const [reply] = await Promise.all([response('/api/model/session'), click('btn-save-settings')])
  assert.equal(reply.status(), 201)
  const config = await reply.json()
  assert(config.configured && !config.remote && config.model === model)
  await page.locator('#settings-overlay').waitFor({state:'hidden'})
  assert.equal(calls('/api/reviews/upload'), 0)
  assert.match(await page.innerText('#pending-note'), /发送至本机服务/)
  await screen('04-待审稿件')
}

async function evidence(ext, data) {
  step = '证据回看 ' + ext
  const target = page.locator('#findings-body tr').filter({hasText:'AI 语义审稿'}).filter({hasText:'出生月份'})
  assert.equal(await target.count(), 1)
  const [reply] = await Promise.all([response('/evidence'), target.locator('.loc-link').first().click()])
  const record = await reply.json()
  assert.equal(reply.status(), 200)
  for (const field of ['taskId', 'resultId', 'projectId', 'documentVersion']) assert.equal(record[field], data[field])
  report.manuscripts[ext].evidenceSha256 = hash(JSON.stringify(record))
  await page.waitForSelector('#evidence-body .is-related .evidence-excerpt')
  const main = page.locator('#evidence-body .is-source')
  const other = page.locator('#evidence-body .is-related').first()
  assert.match(await main.locator('.evidence-excerpt').innerText(), /计算机产生的随机序列/)
  assert.match(await other.locator('.evidence-excerpt').innerText(), /按出生月份/)
  if (ext === 'docx') {
    await main.locator('.word-page summary').click()
    assert.match(await main.locator('.word-page .highlight').first().innerText(), /随机序列/)
  } else {
    await main.locator('.page-view summary').click()
    await page.waitForFunction(() => document.querySelector('.is-source .page-view img')?.naturalWidth > 400)
    await main.locator('.page-view div span').waitFor()
  }
  if (first) await screen(ext === 'docx' ? '06-Word固定预览' : '08-PDF原页定位')
  if (ext === 'docx') {
    await other.locator('.word-page summary').click()
    assert.match(await other.locator('.word-page .highlight').first().innerText(), /按出生月份/)
  } else {
    await other.locator('.page-view summary').click()
    await other.locator('.page-view div span').waitFor()
    const box = card => card.locator('.page-view div span').evaluate(el => parseFloat(el.style.top))
    assert(await box(main) < await box(other))
  }
  await click('btn-evidence-close')
}

async function download(ext, count) {
  for (const [button, file] of [['excel', 'xlsx'], ['word', 'docx']]) {
    step = '下载 ' + ext + ' → ' + file
    await click('btn-export-' + button)
    await visible('export-panel')
    const [res, item] = await Promise.all([
      response('/download'), page.waitForEvent('download'), click('btn-export-confirm')
    ])
    assert.equal(res.status(), 200)
    assert.equal(res.headers()['x-papercheck-count'], String(count))
    assert(item.suggestedFilename().endsWith('.' + file))
    assert(item.url().startsWith('blob:' + origin + '/'))
    const path = join(out, (ext === 'docx' ? 'Word' : 'PDF') + '稿-审查清单.' + file)
    await item.saveAs(path)
    // Chromium 将 fetch 的 blob 交给下载器后，调试协议可返回空正文。
    // 用真实响应长度核对接收字节，宿主再解析两种文件的内容、七列和行数。
    const bytes = readFileSync(path)
    assert.equal(bytes.length, Number(res.headers()['content-length']))
    assert.equal(bytes.subarray(0, 2).toString(), 'PK')
  }
}

async function review(ext) {
  if (first) {
    await choose(ext)
    if (ext === 'docx') await configure()
  } else {
    step = '历史重开 ' + ext
    await click('btn-history-home')
    await page.waitForSelector('#history-list .history-item')
    assert.equal(await page.locator('#history-list .history-item').count(), 2)
    if (ext === 'docx') await screen('09-重启后历史')
  }
  step = '读取清单 ' + ext
  const trigger = first ? page.locator('#btn-start-review') :
    page.locator('#history-list .history-item').filter({hasText:name + '.' + ext}).locator('button')
  const [res] = await Promise.all([
    page.waitForResponse(r => new URL(r.url()).pathname.includes('/results/'), {timeout:60000}),
    trigger.click()
  ])
  assert.equal(res.status(), 200)
  const data = await res.json()
  assert.equal(data.status, 'completed')
  assert.equal(data.header.originalName, name + '.' + ext)
  assert.equal(data.header.tier, 'strict')
  assert.equal(data.header.checkedScope.modelReview.calls, 1)
  assert.equal(data.findings.filter(f => f.ruleId === 'MODEL-SEMANTIC').length, 1)
  assert(data.findings.some(f => f.source.excerpt.includes('。。')))
  await visible('results-panel')
  await page.waitForFunction(n => document.getElementById('results-file').textContent === n, name + '.' + ext)
  assert.equal(await page.locator('#findings-body tr').count(), data.findingsCount)
  report.manuscripts[ext] = {
    count:data.findingsCount, status:data.status, rules:data.findings.map(f => f.ruleId),
    resultSha256:hash(JSON.stringify([data.projectId, data.taskId, data.documentVersion, data.resultId, data.findings]))
  }
  if (first) await screen(ext === 'docx' ? '05-Word结果' : '07-PDF结果')
  await evidence(ext, data)
  if (first) await download(ext, data.findingsCount)
  await click('btn-review-another')
}

try {
  const context = await browser.newContext({viewport:{width:1440, height:935}, locale:'zh-CN',
    acceptDownloads:true, serviceWorkers:'block', reducedMotion:'reduce'})
  await context.addInitScript({content:'(' + host.toString() + ')();\n' +
    bridge.replaceAll('__ROOT__', JSON.stringify(origin + '/'))})
  await context.route('**/*', route => {
    const req = route.request()
    const u = new URL(req.url())
    const p = u.pathname
    const post = req.method() === 'POST' && first &&
      (permittedPosts.has(p) || /^\/api\/reviews\/[a-zA-Z0-9._-]+\/download$/.test(p))
    if (u.origin !== origin || p.startsWith('/api/desktop/') || p.endsWith('/export') ||
        (req.method() !== 'GET' && !post && !['/api/reviews/activity/read', '/api/reviews/activity/claim'].includes(p)) ||
        (req.isNavigationRequest() && (req.url() !== origin + '/' || calls('/')))) {
      errors.push('访问范围越界')
      return route.abort()
    }
    if (p === '/api/model/session') {
      const body = req.postDataJSON()
      if (body.endpoint !== endpoint || body.apiKey || body.remember || body.model !== model) {
        errors.push('意外的模型请求')
        return route.abort()
      }
    }
    paths.push(p)
    if (req.isNavigationRequest()) return route.continue({headers:{...req.headers(), 'x-papercheck-desktop':session}})
    if (p.endsWith('/download')) return route.continue({headers:{...req.headers(),
      'x-papercheck-export-id':randomUUID().replaceAll('-', '')}})
    return route.continue()
  })
  page = await context.newPage()
  page.setDefaultTimeout(15000)
  page.on('pageerror', e => errors.push(e.name))
  page.on('response', r => {
    if (r.status() >= 400) errors.push('HTTP ' + r.status() + ' ' + new URL(r.url()).pathname.replace(/[0-9a-f]{16,}/gi, '…'))
  })
  page.on('popup', p => { errors.push('popup'); void p.close() })
  const initialActivity = response('/api/reviews/activity')
  const root = await page.goto(origin + '/')
  assert.equal(root.status(), 200)
  const [cookie] = await context.cookies()
  assert(cookie.name === 'pc_session' && cookie.httpOnly && cookie.sameSite === 'Strict' && cookie.value === session)
  assert.equal(await page.evaluate(() => document.cookie), '')
  assert.equal((await (await initialActivity).json()).tourSeen, !first)
  await page.waitForFunction(() => document.querySelector('#service-state').innerText.includes('已连接'))
  assert.equal(await page.getAttribute('html', 'data-platform'), 'windows')
  if (first) await setup()
  else {
    assert.equal(await page.innerText('#model-state-text'), '未配置')
    assert(await page.isHidden('#tour-layer'))
  }
  for (const ext of ['docx', 'pdf']) await review(ext)
  const actions = await page.evaluate(() => window.qa.actions)
  assert.equal(actions.filter(a => a === 'ready').length, 1)
  assert(!actions.some(a => ['requestPermission', 'settings'].includes(a)))
  Object.assign(report, {
    uploads:calls('/api/reviews/upload'), starts:calls('/api/reviews/start'),
    newRounds:paths.filter(p => /\/(retry|recheck|resume)$/.test(p)).length,
    downloads:paths.filter(p => p.endsWith('/download')).length,
    modelSessions:calls('/api/model/session'), startedMessages:actions.filter(a => a === 'started').length,
    browserErrors:errors.length
  })
  assert.equal(report.uploads, first ? 2 : 0)
  assert.equal(report.starts, report.uploads)
  assert.equal(report.startedMessages, report.starts)
  assert.equal(report.newRounds, 0)
  assert.equal(report.modelSessions, first ? 1 : 0)
  assert.equal(report.downloads, first ? 4 : 0)
  assert.equal(report.manuscripts.docx.count, 2)
  assert.equal(report.manuscripts.pdf.count, 2)
  assert.deepEqual(errors, [])
  console.log(JSON.stringify(report))
} catch (e) {
  console.error('步骤', step, errors)
  if (page) await page.screenshot({path:join(process.env.HOME, 'failure.png')}).catch(() => {})
  throw e
} finally {
  await browser.close()
}
