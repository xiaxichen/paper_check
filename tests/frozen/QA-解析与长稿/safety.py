"""Restrict this QA process to synthetic samples, local app UI and in-process replies."""
from collections import Counter
from contextlib import contextmanager
import os
from pathlib import Path
import sys

HERE=Path(__file__).resolve().parent
ROOT=next(p for p in HERE.parents if (p/'papercheck/server').is_dir())
PRODUCT=ROOT/'papercheck'
OUTPUT=ROOT/'验收记录'/'独立复验'/HERE.name
DENIED=Counter()
BINDINGS=[]
_ALLOW_SERVER=False
NETWORK={
    'socket.connect','socket.getaddrinfo','socket.gethostbyname','socket.gethostbyaddr',
    'socket.bind','socket.sendto','socket.sendmsg','socket.getnameinfo',
}


@contextmanager
def permit_loopback_server():
    global _ALLOW_SERVER
    previous=_ALLOW_SERVER
    _ALLOW_SERVER=True
    try:
        yield
    finally:
        _ALLOW_SERVER=previous


def guard(event,args):
    if event in NETWORK:
        if event=='socket.bind' and _ALLOW_SERVER and args[1]==('127.0.0.1',0):
            BINDINGS.append('127.0.0.1')
            return
        DENIED['network']+=1
        raise PermissionError('验收禁止网络访问')
    if event=='open' and args and isinstance(args[0],(str,bytes)):
        name=os.path.abspath(os.fsdecode(args[0]))
        if (name.startswith(str(PRODUCT/'data')+os.sep) or '/.env' in name
                or any(c in name for c in ('/.ssh/','/.aws/','/Library/Keychains/'))):
            DENIED['privateFile']+=1
            raise PermissionError('验收禁止读取个人项目、凭据和密钥')


sys.dont_write_bytecode=True
sys.addaudithook(guard)
sys.path.insert(0,str(PRODUCT))
for key in tuple(os.environ):
    if key.startswith('PAPERCHECK_'):
        os.environ.pop(key,None)
os.environ['PAPERCHECK_PARALLELISM']='3'
