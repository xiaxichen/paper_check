"""Offline loopback provider with fixed replies for the supplied synthetic exercises only.

No data is forwarded. Deliberate omissions exercise the application's real receipt
checks, while the model fixture supplies the opinions as well as the verdicts.
"""
from http.server import BaseHTTPRequestHandler, HTTPServer
import argparse
import json
import sys
from pathlib import Path
sys.path.insert(0,str(Path(__file__).resolve().parent))
from word_model import exercise

MODELS = ("terms-demo", "coverage-repair", "coverage-demo")


def plan_sample(data):
    rows = data["files"]
    if len(rows) != 2 or {r["name"] for r in rows} != {"合成报告.docx","合成佐证.xlsx"}:
        raise ValueError()
    main = next(r for r in rows if r["name"] == "合成报告.docx")
    sheet = next(r for r in rows if r["name"] == "合成佐证.xlsx")
    if "两表逐格核验" not in main["text"] or "案例01" not in sheet["text"]:
        raise ValueError()
    return {"batch":data["batch"],"files":[
        {"id":main["id"],"role":"report","reason":"演练稿含核验标题和案例表格。",
         "references":[{"id":sheet["id"],"reason":"演练稿与表格有相同的案例编号和访视字段。"}]},
        {"id":sheet["id"],"role":"support","reason":"该表是演练案例的逐行数据。","references":[]}]}


def chat_sample(data):
    # A fixed example, not a general-purpose assistant. Never echo an arbitrary
    # question, path or excerpt. A second message exercises bound history.
    if [s["excerpt"] for s in data["sources"]] != ["213","299"]:
        raise ValueError()
    first, second = (s["citationId"] for s in data["sources"])
    if not data["history"]:
        return f"演练答复 · 同一案例、同一访视的第 5 列，主稿写的是 213 [{first}]，佐证表 E13 为 299 [{second}]。请先核实两处是否采用相同口径。"
    return f"演练追问 · 上一条提到的差值是 86。请回看主稿第 5 列 [{first}] 和佐证表 E13 [{second}]，再核对原始记录。这里保留原审查清单。"


def simulate(body, omit):
    units = body["units"]
    permitted = {"两表逐格核验"}
    for i in range(1, 17):
        if i == 8:
            continue
        row = [f"案例{i:02d}", f"记录{i}号", f"访视{i}日", f"{100+i}", f"{200+i}", f"明细{i}", "复核"]
        if i == 13:
            row[-1] += "文" * (905 - len(" | ".join(row)))
        permitted.update((" | ".join(row), "  ".join(row)))
        if i == 13:
            row[4] = "299"
            permitted.add(" | ".join(row))
    if not all(u["text"] in permitted for u in units + body["context"]):
        raise ValueError()
    texts = {u["id"]: u["text"] for u in units + body["context"]}
    out = {"batch": body["batch"], "receipts": [], "findings": [],
           "assessment": {"discipline": "合成表格演练", "methods": ["跨文件逐项核对"]}}
    for t in body["targets"]:
        if omit and t["id"] == "R1_12":
            continue
        # This fixture has two known versions. The only scripted issue is
        # attached to the designated relationship, including a one-item retry.
        discrepancy = (t["id"] == "R1_12" and t["kind"] == "relation" and
                       texts.get("M1R12", "").startswith("案例13 | 记录13号 | 访视13日 | 113 | 299 | ") and
                       texts.get("U13", "").startswith("案例13  记录13号  访视13日  113  213  "))
        out["receipts"].append(dict(id=t["id"], verdict="issue" if discrepancy else "clear",
            evidence=[dict(id=k, quote=texts[k]) for k in t["refs"]]))
        if discrepancy:
            out["findings"].append({
                "targetId": t["id"], "category": "前后矛盾", "severity": "Error", "minTier": "standard",
                "source": {"id": "U13", "column": 5, "quote": "213"},
                "related": [{"id": "M1R12", "column": 5, "quote": "299"}],
                "reason": "案例 13 的同一记录、访视和数据列在主稿中为 213，在佐证中为 299，请核对原始记录。",
            })
    return out


class Fixture(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def reply(self, data):
        raw = json.dumps(data,ensure_ascii=False).encode()
        self.send_response(200)
        self.send_header("Content-Type","application/json")
        self.send_header("Content-Length",str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def stream(self, answer):
        self.send_response(200)
        self.send_header("Content-Type","text/event-stream")
        self.send_header("Cache-Control","no-store")
        self.send_header("Connection","close")
        self.end_headers()
        for n in range(0,len(answer),8):
            chunk = {"choices":[{"index":0,"delta":{"content":answer[n:n+8]},
                                "finish_reason":"stop" if n+8>=len(answer) else None}]}
            self.wfile.write(("data: "+json.dumps(chunk,ensure_ascii=False)+"\n\n").encode())
            self.wfile.flush()
        self.wfile.write(b"data: [DONE]\n\n")

    def do_GET(self):
        if self.path == "/v1/models":
            self.reply({"data":[{"id":model} for model in MODELS]})
        else:
            self.send_error(404)

    def do_POST(self):
        if self.path != "/v1/chat/completions" or self.headers.get("Authorization"):
            self.send_error(403)
            return
        try:
            n = int(self.headers["Content-Length"])
            if not 0 < n < 2**20:
                raise ValueError()
            request = json.loads(self.rfile.read(n))
            model = request["model"]
            if model not in MODELS:
                raise ValueError()
            text = request["messages"][-1]["content"]
            content = "OK"
            if text != "Reply OK.":
                data = json.loads(text)
                if model in MODELS[1:] and request.get("stream") is True:
                    return self.stream(chat_sample(data))
                if model in MODELS[1:] and data.get("task") == "suggest_materials":
                    content = json.dumps(plan_sample(data),ensure_ascii=False)
                    return self.reply({"choices":[{"finish_reason":"stop","message":{"role":"assistant","content":content}}]})
                omit = model == MODELS[1] and self.server.left > 0 and any(
                    t["id"] == "R1_12" for t in data["targets"])
                result = exercise(data) if model=="terms-demo" else simulate(data, omit)
                if data.get("priorFindings"):
                    result["keepIds"] = [p["id"] for p in data["priorFindings"]]
                content = json.dumps(result, ensure_ascii=False)
                self.server.left -= int(omit)
                print(f"已收到 {len(data['targets'])} 个核查目标。" +
                      ("本次演练故意漏掉案例 13 的关联核查。" if omit else "已逐项返回模拟回执。"),flush=True)
        except (KeyError, TypeError, IndexError, ValueError, RecursionError):
            self.send_error(422)
            return
        self.reply({"choices":[{"finish_reason":"stop", "message":{"role":"assistant","content":content}}]})


if __name__ == "__main__":
    p=argparse.ArgumentParser()
    p.add_argument("--port",type=int,default=19334)
    args=p.parse_args()
    try:
        with HTTPServer(("127.0.0.1",args.port),Fixture) as server:
            server.left=3
            print("覆盖试用 3034 · 合成回执演练\n"
                  f"服务地址  http://127.0.0.1:{server.server_port}/v1\n"
                  "密钥留空。只使用随附的合成样本。\n"
                  "terms-demo  配合旧版报告与词表.doc 演练。\n"
                  "coverage-demo  由演练服务返回预设意见。表格 E13 为 299 时有一条错误，改回 213 后新审为零。\n"
                  "coverage-repair  前三次漏答表格第 13 行的核查目标，点击补查后只补这一项。\n"
                  "表格演练还可试用材料识别和查证对话。第一问显示数值来源，第二问显示固定复核示例。\n"
                  "本工具仅验证请求与回执流程，不执行语义判断。按 Control+C 退出。",flush=True)
            server.serve_forever()
    except KeyboardInterrupt:
        pass
    except OSError:
        sys.exit("该端口已占用，请先确认本次演练是否已启动。")
