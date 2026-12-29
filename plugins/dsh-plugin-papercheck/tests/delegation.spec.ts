import {describe,expect,it,vi} from 'vitest'
import type { ToolRunContext } from '@deepseek-ai/dsh-tools'
import { parseBatch, validatedReply, defineEvidenceTool, type Assignment } from '../src/tools/evidence.ts'
import { checkSelection, defineExportTool, defineFinalizeTool, selectedMode } from '../src/tools/delivery.ts'
import { createKernelClient } from '../src/kernel/client.ts'

const payload={units:[{id:'U1',text:'本次归档的巡检项目十分可观。'}],context:[{id:'U2',text:'先前核查情况。'}]}
const finding={category:'词语误用',source:{id:'U1',quote:'十分可观'},related:[],reason:'此处用词需要核对。'}
const validate=(value:unknown)=>validatedReply(JSON.stringify(value),payload)
describe('batch input and verified subagent receipts',()=>{
  it('preserves the selected units and a permitted empty answer',()=>{
    expect(parseBatch(JSON.stringify(payload))).toEqual(payload)
    expect(validate({findings:[]})).toEqual({findings:[]})
    expect(validate({findings:[finding]})).toEqual({findings:[finding]})
  })
  it.each([
    {units:[]},{units:[{id:'U1',text:' '}]},{units:[{id:'wrong',text:'message'}]},
    {units:[{id:'U1',text:'字'.repeat(12001)}]},
    {units:payload.units,context:payload.units},
    {units:payload.units,context:[{id:'U2',text:'字'.repeat(1801)}]},
    {units:Array.from({length:101},(_,i)=>({id:'U'+(i+1),text:'字'}))},
  ])('rejects unassignable evidence %#',bad=>{
    expect(()=>parseBatch(JSON.stringify(bad))).toThrow()
  })
  it.each([
    {findings:[],raw:'unexpected'},{findings:[{...finding,unsupported:true}]},{findings:'not a list'},
    {findings:[{...finding,source:{id:'U2',quote:'先前核查情况'}}]},
    {findings:[{...finding,source:{id:'U1',quote:'未找到'}}]},
    {findings:[{...finding,source:{id:'U3',quote:'十分可观'}}]},
    {findings:[{...finding,category:'other'}]},{findings:[{...finding,reason:'字'.repeat(241)}]},
    {findings:Array.from({length:31},()=>finding)},
  ])('rejects malformed or ungrounded child answer %#',bad=>{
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
    expect(()=>checkSelection(request('请检查\n'+path),path,'rules-only')).not.toThrow()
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
