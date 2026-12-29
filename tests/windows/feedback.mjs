// node tests/windows/feedback.mjs <playwright> <headless-shell> <synthetic-report-log-dir>
// Runs only against the two synthetic reports produced by the 1020 compatibility checks.
import assert from 'node:assert/strict'
import {mkdtempSync, readFileSync, rmdirSync} from 'node:fs'
import {createRequire} from 'node:module'
import {tmpdir} from 'node:os'
import {join} from 'node:path'
import {text} from 'node:stream/consumers'

const [playwright, executablePath, logs, option] = process.argv.slice(2)
const {chromium} = createRequire(import.meta.url)(playwright)
const pageUrl = new URL('../../scripts/windows_trial/试装与反馈.html', import.meta.url).href
const report = id => JSON.parse(readFileSync(join(logs, 'report-lite-' + id, 'Papercheck-check.json'), 'utf8'))
const full = report('full'), core = report('core')
const home = mkdtempSync(join(tmpdir(), 'papercheck-feedback-'))
const browser = await chromium.launch({
  headless: true, executablePath,
  env: {HOME: home, TMPDIR: home, PATH: process.env.PATH},
  args: ['--disable-background-networking', '--host-resolver-rules=MAP * ~NOTFOUND',
    '--no-proxy-server', '--disable-sync', '--disable-notifications', '--use-mock-keychain', '--password-store=basic']
})
try {
  const session = await browser.newContext({offline:true, acceptDownloads:true, serviceWorkers:'block'})
  const page = await session.newPage()
  const errors = [], unexpected = []
  page.on('request', r => { if (r.url() !== pageUrl) unexpected.push(r.url().split(':')[0]) })
  page.on('pageerror', e => errors.push(e.message))
  page.on('console', m => { if (m.type() === 'error') errors.push(m.text()) })
  await page.goto(pageUrl)
  assert.deepEqual(errors, [])
  assert.equal(await page.locator('[role=radiogroup]').count(), 8)
  assert.equal(await page.locator('input[type=radio]:checked').count(), 8)
  const body = () => page.locator('body').innerText()
  const save = async () => {
    const [download] = await Promise.all([page.waitForEvent('download', {timeout:5000}), page.click('#save')])
    assert.equal(download.suggestedFilename(), '文档自查-1020-试装反馈.txt')
    const content = await text(await download.createReadStream())
    assert.doesNotMatch(content, /PRIVATE|\.json|\.exe|\.docx|[<>]|WEBVIEW|timeUtc|\+00:00|win-x64|3\.12\.16/)
    return content
  }
  const read = async (data, name = 'PRIVATE.json') => {
    await page.setInputFiles('#file', {
      name, mimeType:'application/json', buffer: Buffer.from(typeof data === 'string' ? data : JSON.stringify(data))
    })
    await page.waitForSelector('#save:enabled')
    assert.doesNotMatch(await body(), /PRIVATE/)
  }
  const resize = async (width, capture = false) => {
    await page.setViewportSize({width, height:900})
    assert(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth))
    if (capture && option === '--preview') {
      console.log((await page.screenshot({fullPage:true, type:'jpeg', quality:82})).toString('base64'))
    }
  }
  await resize(1100, true)
  const noReport = await save()
  assert.match(noReport, /未附有效报告/)
  assert.equal(noReport.match(/未测/g).length, 8)
  await page.locator('label:has(input[name="M01"])').nth(1).click()
  await page.locator('label:has(input[name="M07"])').nth(2).click()
  assert.match(await page.innerText('#count'), /已记录 2 \/ 8　待处理 1/)
  const [chooser] = await Promise.all([page.waitForEvent('filechooser'), page.click('#choose')])
  assert(!chooser.isMultiple())
  await chooser.setFiles({name:'Papercheck-check.json', mimeType:'application/json', buffer:Buffer.from(JSON.stringify(full))})
  await page.waitForSelector('#save:enabled')
  assert.match(await page.innerText('#message'), /失败项/)
  assert.match(await page.innerText('#counts'), /通过 14/)
  assert.equal(await page.locator('#records li').count(), 15)
  assert(await page.locator('#help p').first().isVisible())
  const failed = await save()
  assert.match(failed, /W01　桌面显示与消息通信　失败/)
  assert.match(failed, /M01　首页与引导　通过/)
  assert.match(failed, /M07　退出与重启　待处理/)
  for (const width of [320, 390, 580, 700, 840, 841, 930, 1280]) await resize(width, width === 390)
  await read(core)
  assert.match(await page.innerText('#counts'), /跳过 2/)
  assert.equal(await page.locator('#records .skipped').count(), 2)
  const good = structuredClone(full)
  Object.assign(good.tests[0], {
    status:'pass', code:'', detail:'桌面程序已创建临时 WebView2 环境，并完成本地页面与窗口的消息往返。'
  })
  good.result = 0
  Object.assign(good.counts, {pass:15, fail:0})
  await read(good)
  assert.match(await page.innerText('#message'), /15 项通过/)
  const passed = await save()
  const warning = structuredClone(good)
  warning.result = 2
  Object.assign(warning.counts, {pass:14, warning:1})
  Object.assign(warning.tests.find(row => row.test === 'O03'), {status:'warning', code:'GRID_64_OF_67', detail:'<b>PRIVATE</b>'})
  await read(warning)
  assert.match(await page.innerText('#counts'), /警告 1/)
  assert.match(await save(), /O03　数字表格定位　警告/)
  const short = structuredClone(good)
  short.tests.pop()
  short.counts.pass--
  await read(short)
  assert.match(await page.innerText('#counts'), /缺失 1/)
  assert.match(await save(), /O01　离线识别会话　缺失/)
  const partial = structuredClone(full)
  partial.tests = partial.tests.slice(0, 4)
  Object.assign(partial.tests[1], {status:'fail', code:'FILE_MISMATCH'})
  Object.assign(partial.tests[3], {status:'skipped', code:'NOT_RUN', name:'业务模块', ms:0})
  Object.assign(partial.counts, {pass:1, skipped:1, fail:2})
  await read(partial)
  assert.match(await page.innerText('#counts'), /缺失 11/)
  assert.match(await page.innerText('#records'), /安装文件完整性/)
  for (const mutate of [
    d => { d.schema = 2 }, d => { d.platform = 'OTHER' }, d => { d.build = 1020 },
    d => { d.tests[0] = d.tests[1] }, d => { d.tests[0].test = 'X01' },
    d => { d.counts.pass = 14 }, d => { d.result = 2 }, d => { d.tests.pop() },
    d => { d.tests[1].status = 'PRIVATE' }, d => { d.tests[1].code = 'FILE_MISMATCH' },
    d => { d.tests[0].name = 'PRIVATE' }, d => { d.extra = 'PRIVATE' },
    d => { d.tests[0].detail = full.tests[0].detail },
    d => { delete d.timeUtc }, d => { d.osBuild = null }, d => { d.python = 'PRIVATE' }
  ]) {
    const invalid = structuredClone(good)
    mutate(invalid)
    await read(invalid)
    assert.match(await page.innerText('#message'), /未采纳报告/)
    assert.equal(await page.locator('#records li').count(), 0)
  }
  for (const invalid of ['{', '', 'PRIVATE'.repeat(10000), JSON.stringify(good).replace('"result":0', '"result":1,"result":0')]) {
    await read(invalid)
    assert.equal(await page.locator('#records li').count(), 0)
    assert.match(await page.innerText('#message'), /失败|请选择|未采纳/)
  }
  assert.match(await save(), /未附有效报告/)
  await read(good)
  assert.equal(await save(), passed)
  await page.click('#clear')
  assert.match(await save(), /未附有效报告/)
  await page.reload()
  assert.equal(await save(), noReport)
  assert.deepEqual(errors, [])
  assert.deepEqual(unexpected, [])
  await session.close()
  console.log('1020 feedback · offline report validation, 8 manual cases, export and layout passed')
} finally {
  await browser.close()
  try { rmdirSync(home) } catch (error) { if (error.code !== 'ENOTEMPTY') throw error }
}
