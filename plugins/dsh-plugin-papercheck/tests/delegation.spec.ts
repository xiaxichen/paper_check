import {describe,expect,it,vi} from 'vitest'
import type { ToolRunContext } from '@deepseek-ai/dsh-tools'
import { parseBatch, validatedReply, defineEvidenceTool, type Assignment } from '../src/tools/evidence.ts'
import { checkSelection, defineExportTool, defineFinalizeTool, selectedMode } from '../src/tools/delivery.ts'
import { createKernelClient } from '../src/kernel/client.ts'

const request = {
  batch:'1234567890abcdef',
  targets:[{id:'C1_1',kind:'recheck',refs:['U1']}],
  units:[{id:'U1',text:'正文表目录：',kind:'paragraph',position:'目录第79段'}],
  context:[{id:'U2',text:'缩略语',kind:'heading',page:7}]
}
const payload=parseBatch(JSON.stringify(request))
const validate=(value:unknown)=>validatedReply(JSON.stringify(value),payload)
const reply={batch:request.batch,receipts:[{id:'C1_1',verdict:'clear',quotes:{U1:'正文表目录：'}}],findings:[]}
describe('batch input and verified subagent receipts',()=>{
  it('preserves the original doubt, physical cell, tool replies and per-target retries',()=>{
    const question={category:'疑似残句',source:{id:'U1',quote:'正文表目录：'},related:[{id:'U2',quote:'缩略语'}],reason:'标题需核实'}
    const correction={candidateQuestions:{C1_1:question},receiptQuestions:{C1_1:[question]},
      lookupResults:[{targetId:'C1_1',status:'completed',ids:['U2'],more:false}],
      validationFeedback:{C1_1:'表格列号待核对'},responseReminder:'逐项核对',expectedQuoteKeys:['U1'],
      calculationResults:[{targetId:'C1_1',id:'a',operation:'sum',status:'completed',operands:[{id:'M1R1P2',quote:'7',value:'7',column:2}],value:'7'}]}
    const extra={id:'M1R1P2',text:'7',file:'M1',cellQuotes:{2:'7'},cellSpans:[[2,0,1]],cellAddresses:{2:'B7'},position:'统计!A7:B7',origin:'M1R1',part:2,page:3}
    const batch=parseBatch(JSON.stringify({...request,...correction,apiKey:'SECRET',context:[...request.context,extra],
        targets:[{...request.targets[0],path:'PRIVATE'}]}))
    const review=JSON.parse(batch.review)
    expect(review).toMatchObject(correction)
    expect(review.targets).toEqual(request.targets)
    expect(review.descriptors[2]).toMatchObject({id:extra.id,cellSpans:extra.cellSpans,cellQuotes:extra.cellQuotes,
      cellAddresses:extra.cellAddresses,position:extra.position})
    expect(batch.review).not.toMatch(/SECRET|PRIVATE/)
  })
  it('forwards scoped clinical, position and arithmetic evidence without local metadata',()=>{
    const answer={targetId:'C1_1',status:'completed'}
    const packet=parseBatch(JSON.stringify({...request,
      context:[{id:'U2',text:'安全性 1,000',source:'ocr',figureBlock:3,confidence:.9,imagePath:'PRIVATE',
        numberInputs:[{id:'U2',value:'1,000',quote:'1,000',offset:4,credentials:'PRIVATE'}]}],
      remainingToolRounds:{C1_1:0},
      outline:[{id:'U1',heading:'安全性',position:'第 3 段',snapshotPath:'PRIVATE'}],
      priorFacts:[{id:'U1',topic:'统计',quote:'正文表目录',occurrence:1,raw:'PRIVATE'}],
      skillResults:[{...answer,cards:[{id:'ppk',checks:['核实单位'],sourceNotes:['核实来源'],url:'PRIVATE'}]}],
      lookupResults:[{...answer,column:3,total:4,nextOffset:3,
        matches:[{id:'U1',offset:1,length:3,column:3,path:'PRIVATE'},
          {id:'U1',offset:2,length:2,segments:[{id:'U1',offset:2,length:1,path:'PRIVATE'},
            {id:'U2',offset:0,length:1,endpoint:'PRIVATE'}]}]}],
      calculationResults:[{...answer,id:'x',operation:'ratio',formula:'4 ÷ 5',value:'0.8',rounding:'保留1位',
        operands:[{id:'U1',valueOffset:1,offset:3,position:'第 3 段',locationId:'PRIVATE'}]}]
    }))
    const out=JSON.parse(packet.review)
    expect(out.descriptors[1]).toMatchObject({figureBlock:3,confidence:.9})
    expect(out.descriptors[1].numberInputs).toEqual([{id:'U2',value:'1,000',quote:'1,000',offset:4}])
    expect(out.remainingToolRounds).toEqual({C1_1:0})
    expect(()=>parseBatch(JSON.stringify({...request,remainingToolRounds:{notSent:3}}))).toThrow()
    expect(out.outline[0]).toMatchObject({id:'U1',heading:'安全性'})
    expect(out.priorFacts[0]).toMatchObject({occurrence:1})
    expect(out.skillResults[0].cards).toEqual([{id:'ppk',checks:['核实单位'],sourceNotes:['核实来源']}])
    expect(out.lookupResults[0].matches).toEqual([{id:'U1',offset:1,length:3,column:3},
      {id:'U1',offset:2,length:2,segments:[{id:'U1',offset:2,length:1},{id:'U2',offset:0,length:1}]}])
    expect(out.calculationResults[0]).toMatchObject({rounding:'保留1位',operands:[{valueOffset:1,offset:3}]})
    expect(packet.review).not.toContain('PRIVATE')
    expect(()=>parseBatch(JSON.stringify({...request,skillResults:[{...answer,targetId:'U999'}]}))).toThrow()
  })
  it('relays only named opinion fields and the complete final decision',()=>{
    const previous={id:'semantic-2-1',severity:'Warning',reasonExcerpt:'原意见节选',evidence:[{id:'U1'}]}
    const packet = parseBatch(JSON.stringify({...request,
      targets:[{id:'S2P1',kind:'synthesis',refs:['U1']}],priorFindings:[{...previous,endpoint:'SECRET'}],
      priorOmitted:4,finalSynthesis:true}))
    expect(JSON.parse(packet.review)).toMatchObject({priorFindings:[previous],finalSynthesis:true,priorOmitted:4})
    expect(packet.review).not.toContain('SECRET')
    const actions={...reply,receipts:[{id:'S2P1',verdict:'clear',quotes:{U1:'正文表目录：'}}],keepIds:[previous.id]}
    expect(validatedReply(JSON.stringify(actions),packet)).toEqual(actions)
  })
  it('accepts zero issues and leaves category, grade and grounding to the model and kernel',()=>{
    expect(validate(reply)).toEqual(reply)
    const custom = {...reply, findings:[{category:'试验人群',severity:'Warning',minTier:'strict'}]}
    expect(validate(custom)).toEqual(custom)
  })
  it.each([
    {batch:undefined,targets:undefined},{batch:'abc'},{targets:[]},
    {units:[]},{units:[{id:'U1',text:' '}]},{units:[{id:'wrong',text:'message'}]},
    {units:[{id:'U1',text:'字'.repeat(110000)}]},
    {context:request.units},{targets:[{id:'C1_1',kind:'recheck',refs:['U3']}]},
    {candidateQuestions:{C1_2:{reason:'另一个目标'}}},
    {receiptQuestions:{C1_2:[{}]}},{lookupResults:[{targetId:'unrelated'}]},
    {calculationResults:[{targetId:'unrelated'}]},{imagePages:[1]},
  ])('rejects unassignable evidence %#',bad=>{
    expect(()=>parseBatch(JSON.stringify({...request,...bad}))).toThrow()
  })
  it.each([
    {findings:[]},{...reply,batch:'unrelated'},{...reply,receipts:undefined},{...reply,findings:'not a list'},
    {...reply,findings:['a'.repeat(270000)]},
  ])('rejects malformed envelopes %#',bad=>{
    expect(()=>validate(bad)).toThrow()
  })
  it('requires the exact live child and permits just one read',async()=>{
    const child={id:'child-1'}
    const assigned:Assignment={batch:payload,owner:child,read:false}
    const tool=defineEvidenceTool(new Map([['child-1',assigned]]))
    const run=(agent:unknown,params={})=>tool.execute(params,{agent} as ToolRunContext)
    await expect(run({id:'child-1'})).rejects.toThrow()
    await expect(run({id:'child-2'})).rejects.toThrow()
    await expect(run(child,{unitId:'other'})).rejects.toThrow()
    expect(await run(child)).toEqual(payload)
    await expect(run(child)).rejects.toThrow()
  })
})

describe('review selection and result ownership',()=>{
  const path='/tmp/reports/report with spaces.pdf'
  function request(text:string) {
    const events=[{type:'user/message',data:{source:{kind:'user'},content:[{type:'text',text}]}}]
    return {toolStep:{},agent:{session:{snapshotEvents:()=>events}}} as unknown as ToolRunContext
  }
  it('permits an exact selection while refusing fragments and a model inferred from prose',()=>{
    expect(()=>checkSelection(request('请检查\n'+path),path,'rules-only')).toThrow()
    expect(()=>checkSelection(request('请检查\n'+path+'x'),path,'rules-only')).toThrow()
    expect(()=>checkSelection(request('请检查\n'+path+'\n无需 dsh-agent'),path,'dsh-agent')).toThrow()
    expect(()=>checkSelection(request(path+'\nmode=dsh-agent'),path,'dsh-agent')).not.toThrow()
    expect(selectedMode('mode=dsh-agent-extra','dsh-agent')).toBe(false)
  })
  it.each(['https://localhost','http://127.0.0.1/a','http://127.1','http://localhost:8765?x','http://[::1]#frag'])(
    'refuses ambiguous origins %s', baseUrl=>{
      expect(()=>createKernelClient({baseUrl,timeoutMs:1000})).toThrow()
    })
  it('rejects an untrusted export path or mismatched version before writing',async()=>{
    const ident={projectId:'p',taskId:'t',resultId:'r',documentVersion:'v',tier:'standard'}
    const kernel={getProgress:vi.fn(async()=>({...ident,status:'completed'})),
      queryResult:vi.fn(async()=>({...ident,errorCount:1,warningCount:0,findingsCount:1})),
      exportResult:vi.fn()}
    const disabled=defineExportTool(()=>kernel as never,'')
    const tool=defineExportTool(()=>kernel as never,'/tmp/output')
    const exec={signal:new AbortController().signal} as ToolRunContext
    await expect(disabled.execute({...ident,format:'xlsx'},exec)).rejects.toThrow()
    await expect(tool.execute({...ident,format:'docx',savePath:'/tmp/avatar.docx'},exec)).rejects.toThrow()
    expect(kernel.getProgress).not.toHaveBeenCalled()
    await expect(tool.execute({...ident,format:'docx',documentVersion:'other'},exec)).rejects.toThrow()
    expect(kernel.exportResult).not.toHaveBeenCalled()
    const output=await defineFinalizeTool(()=>kernel as never).execute(ident,exec)
    expect(output).toEqual({...ident,status:'completed',errorCount:1,warningCount:0,findingsCount:1})
  })
})
