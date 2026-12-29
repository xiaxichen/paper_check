"""A headless Chromium process against the unmodified application's loopback handler."""
from contextlib import contextmanager
from http.server import ThreadingHTTPServer
from pathlib import Path
import json
import os
import socketserver
import subprocess
import threading

import safety
import fixtures as f
from server.app import make_handler
from server.orchestrator import Orchestrator
from server.results import ResultService
from server.snapshot import SnapshotService
from server.store import Store

HERE=f.HERE


class LocalOnly(ThreadingHTTPServer):
    def server_bind(self):
        socketserver.TCPServer.server_bind(self)
        self.server_name,self.server_port=self.server_address


@contextmanager
def serve(store):
    service=SnapshotService(store)
    results=ResultService(store)
    handler=make_handler(service,Orchestrator(store,results),f.ROOT/'papercheck/frontend',results)
    with LocalOnly(('127.0.0.1',0),handler) as server:
        thread=threading.Thread(target=server.serve_forever,kwargs={'poll_interval':.05},daemon=True)
        thread.start()
        try:
            yield server.server_port
        finally:
            server.shutdown()
            thread.join(5)


def run(paths,work,destination,retain=True):
    destination.mkdir(parents=True,exist_ok=True)
    playwright=Path.home()/'.cache/codex-runtimes/codex-primary-runtime/dependencies/node/node_modules/playwright'
    shells=sorted((Path.home()/'Library/Caches/ms-playwright').glob('chromium_headless_shell-*/chrome-headless-shell-*/chrome-headless-shell'))
    if not playwright.is_dir() or not shells:
        raise RuntimeError('本机缺少 Playwright 或 Chromium Headless Shell')
    store=Store(work/'ui-store')
    needles={'word':['采集频律','仅汇总夜班巡查记录'],'pair':['本次清点乙组设备数量'],
             'columns':['采集频律'],'mix':['84','18/24']}
    plan=[{'code':key,'path':str(paths[key]),'probes':probes} for key,probes in needles.items() if key in paths]
    env={k:os.environ[k] for k in ('PATH','LANG','TMPDIR') if k in os.environ}
    home=work/'ui-home'
    home.mkdir(parents=True,exist_ok=True)
    env['HOME']=str(home)
    with safety.permit_loopback_server(), serve(store) as port:
        params={'port':port,'playwright':str(playwright),'chromiumPath':str(shells[-1]),'cases':plan,
                'destination':str(destination),'retain':retain}
        proc=subprocess.run(['node',str(HERE/'ui.mjs')],cwd=f.ROOT,env=env,
                            text=True,capture_output=True,input=json.dumps(params),timeout=190)
        if proc.returncode:
            labels=[line.strip()[:160] for line in proc.stderr.splitlines()
                    if 'Error:' in line or 'browserType.launch:' in line]
            raise RuntimeError('浏览器验收进程失败 '+str(labels[:3]))
        measured=json.loads(proc.stdout)
    return measured, store


if __name__=='__main__':
    from datetime import datetime
    import tempfile
    out=f.OUTPUT/'先导'/('ui-'+datetime.now().strftime('%H%M%S'))
    with tempfile.TemporaryDirectory() as tmp:
        work=Path(tmp)
        paths=f.generate(work/'inputs')
        observed,store=run(paths,work,out)
        (out/'ui.json').write_text(json.dumps(observed,ensure_ascii=False,indent=1))
        print(out.name,observed['errors'],safety.DENIED,flush=True)
        for key,case in observed['cases'].items():
            print(key,case.get('error'),len(case.get('screens',[])),
                  [r.get('matches') for r in case.get('initial',[])],flush=True)
