"""Local production app + synthetic HTTP transport for test_3033_chat_ui.mjs."""
from __future__ import annotations

from http.server import ThreadingHTTPServer
from io import BytesIO
import json
from pathlib import Path
import sys
import time

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_3033_chat import synthetic, install_profile, PROFILE, HERE
from server import adapters
from server.activity import ReviewActivity
from server.app import make_handler
from server.results import ResultService
from server.orchestrator import Orchestrator
from server.snapshot import SnapshotService


class Stream(BytesIO):
    status = 200

    def getheader(self, *args):
        return "text/event-stream"

    def readline(self, *args):
        time.sleep(.045)
        return super().readline(*args)


class Transport:
    """No network path. Exercise the gateway down to the SSE reader."""
    count = 0
    interrupted = False

    def __init__(self, host, port, *, timeout):
        assert host == "api.deepseek.com"

    def request(self, method, path, body, headers):
        assert method == "POST" and "Authorization" not in headers
        record = json.loads(body)
        assert record["stream"] and record["thinking"]["type"] == "disabled"
        self.data = json.loads(record["messages"][1]["content"])
        assert "unselected" not in str(self.data) and "绝密样本" not in str(self.data)
        type(self).count += 1
        print("model_call", type(self).count, flush=True)

    def getresponse(self):
        question, tools = self.data["question"], self.data["tools"]
        if question.startswith("再对照") and not tools:
            assert self.data["history"] and "目录" in self.data["history"][-1]["answer"]
            text = '@tool {"op":"read","file":1,"position":"入组统计!B2"}'
        elif question.startswith("再对照"):
            assert tools[0]["result"]["sources"][0]["excerpt"] == "19"
            text = "补充查证后，佐证表格为 **19** 例 [2]。"
        elif question.startswith("停止") and not type(self).interrupted:
            type(self).interrupted = True
            text = "收到的部分回答。先核对原稿的这一段，再检查下一段的标题和表格，确认位置后可继续核对相关数据。" * 15
        elif question.startswith("停止"):
            text = "重试成功，原意见已保留 [1]。<i data-test>文本</i>"
        elif question.startswith("查看PDF"):
            text = "对应下一页 [2]。" if tools else '@tool {"op":"read","file":0,"page":2}'
        else:
            text = "原文是目录标题 [1]。\n**结合上下文**，建议核实其在目录中的位置。"
        def event(delta, finish=None):
            return ("data: " + json.dumps({"choices":[{"index":0,"delta":delta,"finish_reason":finish}]},
                    ensure_ascii=False) + "\n").encode()
        raw = event({"reasoning_content":"PRIVATE_REASONING"})
        raw += b"".join(event({"content":text[i:i+4]}) for i in range(0,len(text),4))
        raw += event({}, "stop") + b'data: {"choices":[],"usage":{"total_tokens":36}}\ndata: [DONE]\n'
        return Stream(raw)

    def close(self):
        pass


def serve(root):
    adapters.http.client.HTTPSConnection = Transport
    install_profile()
    store, ids = synthetic(root)
    _, pdf = synthetic(root, name="portable", pdf=True)
    _, legacy = synthetic(root, name="old", legacy=True)
    _, raw = synthetic(root, name="old-local", legacy=True, old_raw=True)
    service = SnapshotService(store)
    results = ResultService(store)
    runner = Orchestrator(store, results)
    runner.activity = ReviewActivity(store)
    runner.activity.preferences["tourSeen"] = True
    handler = make_handler(service, runner, (HERE.parent / "papercheck" / "frontend").resolve(), results)
    with ThreadingHTTPServer(("127.0.0.1", 0), handler) as server:
        print(json.dumps({"url":f"http://127.0.0.1:{server.server_port}", "docx":ids["taskId"],
                          "pdf":pdf["taskId"],"legacy":legacy["taskId"],"raw":raw["taskId"],"profile":PROFILE}),flush=True)
        server.serve_forever()


if __name__ == "__main__":
    serve(Path(sys.argv[1]).resolve())
