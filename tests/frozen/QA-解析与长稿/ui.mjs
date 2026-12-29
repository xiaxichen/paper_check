// QA03 real application UI. A private browser context sees only the new local server.
import { createRequire } from 'node:module'
import { readFileSync } from 'node:fs'
import { basename, join } from 'node:path'
const {port, destination, cases, playwright, chromiumPath, retain} = JSON.parse(readFileSync(0, 'utf8'))
const {chromium} = createRequire(import.meta.url)(playwright)
const browser = await chromium.launch({executablePath:chromiumPath,headless:true,args:[
  '--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE 127.0.0.1','--disable-background-networking',
  '--disable-component-update','--no-first-run','--disable-sync'
]})
const origin='http://127.0.0.1:'+port
const context=await browser.newContext({viewport:{width:1440,height:945},acceptDownloads:true,
  serviceWorkers:'block',locale:'zh-CN'})
const page=await context.newPage()
const state={version:browser.version(),requests:[],errors:[],cases:{}}
await context.route('**/*',r=>{
  const url=new URL(r.request().url())
  if(url.origin===origin || ['blob:','data:'].includes(url.protocol)) return r.continue()
  state.errors.push('已拦截非工作台请求')
  return r.abort()
})
page.on('pageerror',error=>state.errors.push(error.name))
page.on('response',resp=>{
  const url=new URL(resp.url())
  if(url.pathname.startsWith('/api/')){
    const item={path:url.pathname,status:resp.status()}
    if(item.path.endsWith('/evidence')) item.ids=Object.fromEntries(url.searchParams)
    state.requests.push(item)
  }
})
page.setDefaultTimeout(14000)
async function ready(){
  await page.waitForFunction(()=>document.querySelector('#service-state').innerText.includes('已连接'))
  if(!((await page.textContent('#model-state-text')).includes('仅本地规则'))){
    await page.click('#btn-open-settings')
    await page.selectOption('#cfg-mode','rules-only')
    await page.click('#btn-save-settings')
    await page.waitForFunction(()=>document.querySelector('#model-state-text').innerText.includes('仅本地规则'))
  }
}
async function waitResults(name){
  await page.waitForFunction(name=> document.querySelector('#results-file').textContent===name
      && !document.querySelector('#results-panel').hidden &&
      document.querySelectorAll('#findings-body tr').length>0, name, {timeout:35000})
}
async function capture(element, name, results){
  if(!retain) return
  const filename=name+'.png'
  await element.screenshot({path:join(destination,filename),animations:'disabled'})
  results.screens.push(filename)
}
async function inspect(code, probes, stage, res){
  const evidence=[]
  for(const [i,probe] of probes.entries()){
    const match=page.locator('#findings-body tr').filter({has:page.locator('.col-excerpt').filter({hasText:probe})})
    const record={needle:probe, matches:await match.count(),cards:[]}
    evidence.push(record)
    if (record.matches!==1) continue
    record.row=await match.locator('td').allTextContents()
    await match.locator('.col-source .loc-link').click()
    await page.waitForSelector('#evidence-body .evidence-card.is-source .evidence-pos')
    record.gap=await page.locator('#evidence-gap-note').isVisible()
    const cards=page.locator('#evidence-body .evidence-card')
    const total=await cards.count()
    for(let j=0;j<total;j++){
      const card=cards.nth(j)
      const entry={position:await card.locator('.evidence-pos').textContent(),
        excerpt:await card.locator('.evidence-excerpt').textContent()}
      record.cards.push(entry)
      const prefix=[code,stage,i+1,j+1].join('-')
      if (code==='word') {
        await card.locator('.word-page summary').click()
        const numbered=async()=>card.locator('.word-page li').evaluateAll(rows=>rows.filter(el=>{
          const css=getComputedStyle(el)
          return css.display.includes('list-item') && css.listStyleType!=='none'
        }).length)
        entry.numbered=await numbered()
        entry.heading=await card.locator('.word-page summary').textContent()
        entry.lines=await card.locator('.word-page li').allTextContents()
        entry.highlight=await card.locator('.word-page li.highlight').allTextContents()
        entry.line=await card.locator('.word-page li.highlight').first().evaluate(el=>Array.from(el.parentNode.children).indexOf(el)+1)
        await capture(card,prefix,res)
        if(stage==='initial'){
          await page.setViewportSize({width:880,height:765})
          entry.narrow={numbered:await numbered(),heading:await card.locator('.word-page summary').textContent(),
            position:await card.locator('.evidence-pos').textContent(),
            lines:await card.locator('.word-page li').allTextContents(),
            highlight:await card.locator('.word-page li.highlight').allTextContents(),
            line:await card.locator('.word-page li.highlight').first().evaluate(el=>Array.from(el.parentNode.children).indexOf(el)+1)}
          await capture(card,prefix+'-880',res)
          await page.setViewportSize({width:1440,height:945})
        }
      } else {
        await card.locator('.page-view summary').click()
        const marker=card.locator('.page-view span')
        await marker.waitFor({state:'attached'})
        entry.heading=await card.locator('.page-view summary').textContent()
        entry.image=await card.locator('.page-view img').evaluate(img=>[img.naturalWidth,img.naturalHeight])
        entry.marker=await marker.evaluate(el=>['left','top','width','height'].map(k=>parseFloat(el.style[k])))
        await capture(card,prefix,res)
      }
    }
    await page.click('#btn-evidence-close')
    if(code==='pair'){
      await match.locator('.col-related .loc-link').first().click()
      await page.waitForSelector('#evidence-body .evidence-card.is-related .evidence-pos')
      record.relatedJump=await page.locator('#evidence-body .evidence-card.is-related .evidence-pos').first().textContent()
      await page.click('#btn-evidence-close')
    }
  }
  return evidence
}
async function runCase({code,path,probes}){
  const name=basename(path)
  const res=state.cases[code]={screens:[],from:state.requests.length}
  await page.goto(origin)
  await ready()
  await page.locator('#file-input').setInputFiles(path)
  await waitResults(name)
  res.count=await page.locator('#findings-body tr').count()
  res.initial=await inspect(code,probes,'initial',res)
  if(code==='word'){
    await page.reload()
    await ready()
    await page.click('#btn-history-home')
    await page.locator('.history-item').filter({hasText:name}).locator('button').click()
    await waitResults(name)
    res.reopened=await inspect(code,probes,'reopened',res)
    res.downloads=[]
    for(const [button,ext] of [['excel','xlsx'],['word','docx']]){
      await page.click('#btn-export-'+button)
      await page.waitForSelector('#export-panel')
      const [download]=await Promise.all([page.waitForEvent('download'),page.click('#btn-export-confirm')])
      const output=code+'-reopened.'+ext
      await download.saveAs(join(destination,output))
      res.downloads.push(output)
    }
  }
}
try{
  for (const item of cases){
    try {
      await runCase(item)
    } catch(err) {
      state.cases[item.code].error=err.name+' '+String(err.message).split('\n')[0].slice(0,175)
      if(retain) await page.screenshot({path:join(destination,item.code+'-failure.png')})
    } finally {
      state.cases[item.code].to=state.requests.length
    }
  }
} finally {
  await browser.close()
}
console.log(JSON.stringify(state))
