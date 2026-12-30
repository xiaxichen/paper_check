#!/bin/zsh
# Headless integration check. Only symlink executable code and the venv, never user data.
set -eu
umask 077
here=${0:A:h}
project=${here:h:h}/papercheck
work=$(mktemp -d /private/tmp/papercheck-smoke.XXXXXXXX)
trap '/bin/rm -rf -- "$work"' EXIT
mkdir -p "$work/papercheck" "$work/tmp" "$work/home"
for item in server frontend .venv; do
  ln -s "$project/$item" "$work/papercheck/$item"
done
xcrun swiftc -target "$(uname -m)-apple-macos13.0" -parse-as-library \
  -module-cache-path "${TMPDIR:-/private/tmp}/papercheck-swift-cache-$UID" \
  "$here/Service.swift" "$here/ReviewPage.swift" "$here/Smoke.swift" -o "$work/Smoke"
isolated=(/usr/bin/env -i PATH=/usr/bin:/bin:/usr/sbin:/sbin LANG=en_US.UTF-8
          HOME="$work/home" CFFIXED_USER_HOME="$work/home" TMPDIR="$work/tmp/")
cd "$work"
"${isolated[@]}" "$project/.venv/bin/python" -B - <<'PY'
from docx import Document
from pathlib import Path
import pymupdf
doc = Document()
doc.add_paragraph("本次复核通过。。")
doc.save("合成稿 甲.docx")
original = Path("合成稿 甲.docx")
original.chmod(0o640)
Path("original-copy").write_bytes(original.read_bytes())
Path("existing.docx").write_bytes(b"keep existing")
Path("existing.docx").chmod(0o644)
Path("link.docx").symlink_to("existing.docx")
with pymupdf.open() as pdf:
    page = pdf.new_page()
    page.insert_text((72, 120), "Synthetic review. A sample has 30 observations.")
    pdf.save("合成稿 乙.pdf")
PY
"${isolated[@]}" "$project/.venv/bin/python" -IB - <<'PY'
from docx import Document
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from openpyxl import load_workbook
from pathlib import Path
from stat import S_IMODE
import subprocess
import threading


class Provider(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def reply(self, data):
        payload = json.dumps(data).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def do_GET(self):
        calls.append("probe")
        assert self.path == "/v1/models" and self.headers.get("Authorization") is None
        assert int(self.headers.get("Content-Length", "0")) == 0
        self.reply({"data": [{"id": "desktop-smoke"}]})

    def do_POST(self):
        calls.append("unexpected")
        assert self.path == "/v1/chat/completions" and self.headers.get("Authorization") is None
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        assert body["model"] == "desktop-smoke"
        data = json.loads(body["messages"][-1]["content"])
        assert data["targets"] and data["batch"] and all("text" in unit and "id" in unit for unit in data["units"])
        text = "\n".join(unit["text"] for unit in data["units"])
        docx, pdf = "本次复核通过" in text, "A sample has 30 observations" in text
        assert docx != pdf and "/Users/" not in text and "/private/" not in text
        calls[-1] = "DOCX" if docx else "PDF"
        texts = {u["id"]: u["text"] for u in data["units"]}
        result = {"batch": data["batch"], "findings": [], "receipts": [
            {"id": t["id"], "verdict": "clear", "evidence": [{"id": k, "quote": texts[k]} for k in t["refs"]]}
            for t in data["targets"]]}
        if docx and data["targets"][0]["kind"] == "main":
            receipt, = result["receipts"]
            receipt["verdict"] = "issue"
            result["findings"].append({
                "targetId": receipt["id"], "category": "标点重复", "severity": "Error", "minTier": "strict",
                "source": receipt["evidence"][0], "related": [], "reason": "段末连续使用了两个句号。",
            })
        elif docx:
            prior, = data["priorFindings"]
            result["keepIds"] = [prior["id"]]
        self.reply({"choices": [{"message": {"content": json.dumps(result, ensure_ascii=False)}, "finish_reason": "stop"}]})


calls = []
with ThreadingHTTPServer(("127.0.0.1", 0), Provider) as model:
    worker = threading.Thread(target=model.serve_forever, daemon=True)
    worker.start()
    try:
        subprocess.run([Path.cwd() / "Smoke", Path.cwd(), str(model.server_port)],
                       stdin=subprocess.DEVNULL, check=True, timeout=75)
    finally:
        model.shutdown()
        worker.join()
assert calls == ["probe", "DOCX", "DOCX", "PDF", "PDF"], calls
assert not Path("papercheck/data-user/model-profiles.json").exists()
print("PASS  no-key model probe, review and synthesis per synthetic document and no persisted profile")
assert (Path("papercheck/data-user") / "projects.json").is_file()
assert not Path("papercheck/data-user/projects/review.docx").exists()
assert Path("合成稿 甲.docx").read_bytes() == Path("original-copy").read_bytes()
assert S_IMODE(Path("合成稿 甲.docx").stat().st_mode) == 0o640
assert Path("existing.docx").read_bytes() == b"keep existing"
assert S_IMODE(Path("existing.docx").stat().st_mode) == 0o644
assert Path("link.docx").readlink() == Path("existing.docx")
assert not list(Path(".").glob(".papercheck-*.tmp"))
for ext in ("docx", "xlsx"):
    result = Path("report." + ext)
    assert result.is_file() and not result.is_symlink()
    assert S_IMODE(result.stat().st_mode) == 0o600
print("PASS  DOCX and XLSX mode 0600, unchanged original, existing file and symbolic link")
doc = Document("report.docx")
summary = [[cell.text for cell in row.cells] for row in doc.tables[0].rows]
assert ["档位", "严格"] in summary
rows = [[cell.text for cell in row.cells] for row in doc.tables[1].rows]
book = load_workbook("report.xlsx", read_only=True)
assert "审查覆盖" in book.sheetnames and "自动核查完成" in summary[3][1]
assert doc.tables[2].rows[0].cells[-1].text == "逐项确认"
data = list(book.active.values)
book.close()
assert [["" if cell is None else str(cell) for cell in row[:2]] for row in data[:len(summary)]] == summary
assert any("。。" in str(record[4]) for record in rows)
start = next(i for i, row in enumerate(data) if list(row) == rows[0])
excel = [["" if cell is None else str(cell) for cell in row] for row in data[start:]]
assert excel == rows, (excel, rows)
print("PASS  reopened Word and Excel with matching findings from isolated review")
PY
