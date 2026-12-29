"""Synthetic transport at the HTTP client seam. Every request is handled in-process."""
import json
import hashlib
import time
import threading
from collections import Counter
from types import SimpleNamespace
from unittest.mock import patch
from contextlib import contextmanager

import fixtures as f

MODEL = 'qa-local-text-12000'
ADDRESS='http://127.0.0.1:54177/v1'


def stable(v):
    return hashlib.sha256(json.dumps(v,sort_keys=True,ensure_ascii=False).encode('utf-8')).hexdigest()


class SyntheticTransport:
    """Capture prepared HTTP requests. Return candidates only for actual quotations in each batch."""
    def __init__(self, mode, original):
        self.mode=mode
        self.original=original
        self.counts=Counter()
        self.calls=[]
        self.issues=[]
        self.lock=threading.Lock()
        self.repaired=threading.Event()

    @contextmanager
    def activate(self):
        from server import adapters
        transport=self

        class Conn:
            def __init__(self, host, port, timeout):
                if host!='127.0.0.1' or port!=54177 or timeout<=0:
                    transport.issues.append('非指定模拟端点')
                    raise ValueError('测试端点不匹配')

            def request(self, method, url, body, headers):
                if (method!='POST' or url!='/v1/chat/completions'
                        or 'Authorization' in headers):
                    transport.issues.append('请求路径、方法或认证异常')
                    raise ValueError('本地请求格式有误')
                self.reply=transport.respond(json.loads(body))

            def getresponse(self):
                return self.reply

            def close(self):
                pass

        with patch.object(adapters.http.client,'HTTPConnection',Conn):
            yield adapters.register_session_model(ADDRESS, MODEL, '')

    def respond(self, req):
        started=time.time_ns()
        payload=json.loads(req['messages'][-1]['content'])
        units=payload['units']
        context=payload.get('context',[])
        ids=[int(u['id'][1:]) for u in units]
        first,last=ids[0],ids[-1]
        size=sum(len(u['text']) for u in units)
        extra=sum(len(u['text']) for u in context)
        route_ok=(req.get('model')==MODEL and req.get('stream') is False and
                  set(req)=={'model','messages','stream'} and
                  [m['role'] for m in req['messages']]==['system','user'] and
                  set(payload)<= {'units','context'} and all(set(u)=={'id','text'} for u in units+context))
        valid=(ids==list(range(first,last+1)) and
               all(1<=n<=len(self.original) and self.original[n-1]==u['text'] for n,u in zip(ids,units))
               and all(1<=int(u['id'][1:])<first and u['text'] in self.original[int(u['id'][1:])-1]
                       for u in context))
        with self.lock:
            if not route_ok or not valid or size>12000 or extra>1800 or len(units)>100 or len(context)>8:
                self.issues.append(f'U{first} 请求标识、容量或原文不匹配')
            self.counts[first]+=1
            attempt=self.counts[first]
            row={'first':first,'last':last,'attempt':attempt,'startedNs':started,
                 'thread':threading.current_thread().name,'threadId':threading.get_ident(),
                 'bodySha256':stable(req),'unitsSha256':stable(units),'bodyChars':size,
                 'contextChars':extra,'contextIds':[u['id'] for u in context],
                 'inputMatches':valid and route_ok,'model':req['model'],'returned':[]}
            self.calls.append(row)
        try:
            if first==1 and self.mode in ('timeout','limited'):
                # The late call cannot finish until the retry from the other worker arrives.
                row['waitedForRetry']=self.repaired.wait(6)
                time.sleep(.14)
            else:
                time.sleep(.036)
            if first==101:
                if self.mode=='exhausted' or self.mode=='timeout' and attempt==1:
                    row['response']='timeout'
                    raise TimeoutError('模拟超时')
                if self.mode=='limited' and attempt==1:
                    row['response']='HTTP 429'
                    return SimpleNamespace(status=429)
                if attempt>1:
                    self.repaired.set()
            findings=[]
            def ref(u):
                return {'id':u['id'],'quote':u['text']}
            for u in units:
                if u['text'] in f.CLUES:
                    findings.append({'category':'词语误用','source':ref(u),'related':[],
                                     'reason':f.CLUES[u['text']]})
                elif u['text']==f.ENDING:
                    prior=next((p for p in context if p['text']==f.OPENING),None)
                    if prior:
                        findings.append({'category':'前后矛盾','source':ref(prior),'related':[ref(u)],
                                         'reason':'摘要与末期复核采用同一批灯具，有效样本数分别为 127 台和 119 台。'})
            row['response']='HTTP 200'
            row['returned']=findings
            content=json.dumps({'findings':findings},ensure_ascii=False)
            response=json.dumps({'choices':[{'finish_reason':'stop','message':{'content':content}}]}).encode()
            return SimpleNamespace(status=200,read=lambda n:response[:n])
        finally:
            row['finishedNs']=time.time_ns()
