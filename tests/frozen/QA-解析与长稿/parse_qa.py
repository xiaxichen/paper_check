"""V1 independent QA03 / TC29–TC30 harness. Use papercheck/.venv/bin/python -B."""
from __future__ import annotations

import argparse
from collections import Counter
from datetime import datetime
import json
from pathlib import Path
import sys

import safety
from safety import OUTPUT as HERE, ROOT
from batch import collect
from criteria import Evaluation, LARGE, simultaneous
from inspect_inputs import relative


def statistics(data):
    counts=Counter(c['status'] for c in data['cases'])
    checks=[a for c in data['cases'] for a in c['details']['checks']]
    observations=[a for r in data['rounds'] for a in r['observations'].values()]
    ui=[r['browser'] for r in data['rounds']]
    saved=sum(len(v.get('exports',{}).get('files',[])) for v in observations)
    saved+=sum(len(a.get('exports',{}).get('files',[])) for u in ui for a in u['cases'].values())
    return {**{s:counts[s] for s in ('通过','失败','阻塞')},
            'assertions':len(checks),'passedAssertions':sum(a['pass'] for a in checks),
            'differingRepeats':sum(not a['pass'] and '各轮使用新任务' in a['criterion'] for a in checks),
            'inputs':len(data['inputs']),'jobs':len(observations),'browserJobs':sum(u.get('jobs',0) for u in ui),
            'exports':saved,'screenshots':sum(len(a.get('screens',[])) for u in ui for a in u['cases'].values()),
            'simulatedRequests':sum(len(v.get('http',[])) for v in observations),
            'retriedRequests':sum(a['attempt']>1 for v in observations for a in v.get('http',[])),
            'extraRequests':sum(v.get('extraRequests',0) for v in observations),
            'anchors':sum(len(a['ends']) for v in observations for a in v.get('evidence',[])),
            'p0Passed':sum(c['details']['specification']['priority']=='P0' and c['status']=='通过' for c in data['cases'])}


def markdown(data,report):
    stats=data['stats']
    lines=[f"# 解析、定位和长稿独立验收 · {data['build']}",'',
       f"{data['executedAt']} 完成 {data['repeats']} 轮。7 条中 {stats['通过']} 条通过、"
       f"{stats['失败']} 条失败、{stats['阻塞']} 条阻塞。共核验 {stats['passedAssertions']}/{stats['assertions']} 项。",'',
       f"使用 {stats['inputs']} 份不同输入，执行 {stats['jobs']} 次服务端单稿任务、"
       f"{stats['browserJobs']} 次 Chromium 工作台单稿任务。保留 {stats['screenshots']} 张回查截图，"
       f"重读 {stats['exports']} 份导出。模拟端收到 {stats['simulatedRequests']} 次进程内请求，"
       f"其中 {stats['retriedRequests']} 次为补查。模型外发为零。",'',
       f"产品、脚本、输入和规格前后摘要{'一致' if data['stableSource'] else '有变化，需同版复跑'}。"
       f"重开和下载新增请求 {stats['extraRequests']} 次，重复轮差异 {stats['differingRepeats']} 项。",'',
       f"[结构化证据与全部断言]({report.name}) · [运行说明](README.md) · [复测记录](问题与复测.md)",'',
       '## 逐条结论','','| 用例 | 需求 | 优先级 | 结论 | 观察 |','|---|---|---|---|---|']
    for case in data['cases']:
        spec=case['details']['specification']
        note=case['observed'].replace('|','、').replace('\n',' ')
        lines.append(f"| {case['id']} | {spec['requirement']} | {spec['priority']} | {case['status']} | {note} |")
    lines.extend(['','## 长稿请求与资源','',
                  '总耗时为本轮单稿任务创建至审查结束。内存为验收 Python 进程运行该任务期间每 20 毫秒抽样的常驻内存峰值，包含已加载的解析库和先前分配的缓存。','',
                  '| 轮次 | 样本 | 状态 | 总秒数 | 峰值 MiB | 最大并发 | 请求 | 补查 | 清单行 |',
                  '|---|---|---|---:|---:|---:|---:|---:|---:|'])
    for repeat in data['rounds']:
        for key,v in repeat['observations'].items():
            if key not in LARGE:
                continue
            calls=v.get('http',[])
            lines.append(f"| {repeat['round']} | {key} | {v['status']} | {v.get('reviewSeconds','—')} | "
              f"{v.get('memory',{}).get('peakRssMiB','—')} | {simultaneous(calls)} | {len(calls)} | "
              f"{sum(a['attempt']>1 for a in calls)} | {len(v['rows'])} |")
    lines.extend(['','## 实测范围','',
       '使用本机 Vision、真实解析与审查服务，以及独立的 Chromium 临时用户配置。仅替换合成模型的 HTTP 传输层。'
       '所有代理分派、重试、引文校验、去重和结果固化使用本轮产品代码。'
       'Excel 与 Word 通过下载和 OOXML 单元格比对复核。外部模型质量、原生办公软件打印页及业务签收由相应验收记录覆盖。',''])
    for case in data['cases']:
        if case['status']=='通过':
            continue
        lines.extend([f"### {case['id']} {case['status']}",'',case['observed'],''])
        for check in case['details']['checks']:
            if not check['pass']:
                value=json.dumps(check['actual'],ensure_ascii=False)
                lines.append(f"- 第 {check['round']} 轮 {check['sample']}，{check['criterion']}。实测 {value[:215]}")
        lines.append('')
    return '\n'.join(lines)+'\n'


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--build',required=True)
    parser.add_argument('--report',type=Path,default=HERE/'results.json')
    parser.add_argument('--repeats',type=int,choices=(1,2,3),default=3)
    args=parser.parse_args()
    report=(HERE/args.report if args.report.parent==Path('.') else args.report).resolve()
    if not report.is_relative_to(HERE) or report.suffix!='.json':
        parser.error('请将 JSON 报告写在本套验收目录内')
    report.parent.mkdir(parents=True,exist_ok=True)
    stamp=datetime.now().strftime('%Y%m%d-%H%M%S-%f')
    dest=HERE/'附件'/(report.stem+'-'+stamp)
    data=collect(args.build,args.repeats,dest)
    data['cases']=Evaluation(data,relative(report)).evaluate()
    data['stats']=statistics(data)
    data['protocol']=[
        '每项按用例明细原文判定。inputs 提供样稿、独立读取的原文、像素和文件摘要。原件、项目、任务、版本、结果就绪性均由服务外另行校验。',
        'rounds 内 observations 为本轮各服务任务记录，browser 为另行启动的真实浏览器任务。两条路径分开创建任务，共用相同的输入摘要。表格 row、col 从零起计。',
        '本机 Vision 实测。关闭视觉能力的对照稿只为当前进程临时指定不存在的 OCR 助手。固定预览故障只影响临时验收缓存，随后逐字节恢复。',
        'TC29 与 TC30 使用本机注册的无密钥测试配置。在 HTTPConnection 处截获格式完整的请求并模拟响应，不发起模型连接。其余逻辑使用真实应用代码。',
        '网络审计仅放行回环工作台的临时监听，浏览器路由仅放行该工作台。每次测试均使用新项目和浏览器上下文，进程不读取已有项目、个人模型配置或密钥。',
        '每轮重开存档和回查原图。网页在首轮保留截图，每轮运行交互、缩放及导出。长稿回执使用纳秒时间，内存按 20 毫秒间隔采样 Python 常驻内存。',
        '对照数据固定。TC08 目标外共有四条未引用表格提示和一条辅助段落重复提示。仅按乙组冲突是否正确回查与一致稿是否消失判分。',
    ]
    summary=markdown(data,report)
    for p in (report,report.with_suffix('.md')):
        if p.exists():
            history=p.with_name(p.stem+'-历史-'+stamp+p.suffix)
            history.write_bytes(p.read_bytes())
    report.write_text(json.dumps(data,ensure_ascii=False,indent=1)+'\n',encoding='utf-8')
    report.with_suffix('.md').write_text(summary,encoding='utf-8')
    print(data['stats'],data['changedDuringRun'],data['denied'])
    for item in data['cases']:
        print(item['id'],item['status'],item['observed'])
    print(report.relative_to(ROOT))
    return int(bool(data['stats']['失败'] or data['stats']['阻塞'] or data['denied'] or not data['stableSource']))


if __name__=='__main__':
    sys.exit(main())
