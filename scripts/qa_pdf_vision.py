"""Generate two fully synthetic, otherwise identical PDF manuscripts with raster-only diagrams.
Development fixture only. Needs ReportLab and Poppler, not part of the desktop application.
"""

from pathlib import Path
from tempfile import TemporaryDirectory
from subprocess import run
import sys

from reportlab.pdfgen import canvas
from reportlab.lib.colors import HexColor
from reportlab.lib.pagesizes import A4
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.cidfonts import UnicodeCIDFont

CN = "STSong-Light"
pdfmetrics.registerFont(UnicodeCIDFont(CN))
ink = "#133043"
muted = "#536d7b"
green = "#00685e"
light = "#e1f3ee"
tint = "#f1f6f8"
line = "#a8c0ca"
W, H = A4
size = W - 92


def words(c, x, y, s, pt=12, color=ink, face=CN, center=False):
    c.setFillColor(HexColor(color))
    c.setFont(face, pt)
    (c.drawCentredString if center else c.drawString)(x, y, s)


def rect(c, x, y, w, h, fill, r=0):
    c.setFillColor(HexColor(fill))
    c.roundRect(x, y, w, h, r, stroke=0, fill=1)


def stroke(c, x, y, u, v):
    c.setStrokeColor(HexColor(line))
    c.setLineWidth(1)
    c.line(x, y, u, v)


def raster(folder, name, h, draw):
    pdf = folder / (name + ".pdf")
    c = canvas.Canvas(str(pdf), pagesize=(size, h), invariant=1)
    draw(c)
    c.save()
    run(["pdftoppm", "-singlefile", "-r", "220", "-png", str(pdf), str(folder / name)], check=True)
    return str(folder / (name + ".png"))


def flow(c):
    x1, x2 = size / 4, 3 * size / 4
    for x in [x1, x2]:
        stroke(c, x, 353, x, 33)
    stroke(c, x1, 353, x2, 353)
    stroke(c, size / 2, 353, size / 2, 378)
    rect(c, 118, 371, size - 236, 42, ink, 6)
    words(c, size / 2 - 30, 386, "完成随机分组", 14, "#ffffff", center=True)
    words(c, size / 2 + 60, 386, "N = 72", 13, "#ffffff", "Helvetica-Bold", True)
    for j, title in enumerate(["试验组", "安慰剂组"]):
        x = [x1, x2][j]
        for i, (label, values) in enumerate(
            [
                (title, [36, 36]),
                ("完成核心期", [32, 31]),
                ("进入延长期", [31, 30]),
                ("数据截止时仍在延长期", [29, 27]),
            ]
        ):
            y = 275 - i * 86
            rect(c, x - 105, y, 210, 59, light if i == 2 else tint, 5)
            words(c, x, y + 35, label, 14, green if i == 2 else ink, center=True)
            words(c, x, y + 12, "N = " + str(values[j]), 15, ink, "Helvetica-Bold", True)


def table(c):
    groups = [
        ("参数", "试验组", "安慰剂组"),
        ("完成核心期 / 人", "32", "31"),
        ("进入延长期 / 人", "31", "30"),
        ("仍在延长期 / 人", "29", "27"),
    ]
    for i, cols in enumerate(groups):
        y = 161 - 47 * i
        rect(c, 0, y, size, 47, ink if not i else tint if i % 2 else "#ffffff")
        for j, s in enumerate(cols):
            words(
                c,
                [21, 262, 418][j],
                y + 17,
                s,
                14,
                "#ffffff" if not i else ink,
                "Helvetica" if i * j else CN,
                bool(j),
            )
    stroke(c, 0, 19, size, 19)


def build(output):
    output.mkdir(exist_ok=True, parents=True)
    with TemporaryDirectory() as d:
        chart = raster(Path(d), "flow", 420, flow)
        grid = raster(Path(d), "grid", 214, table)
        for tag, value in [("A", 27), ("B", 30)]:
            pdf = output / f"PDF图文试审-{tag}.pdf"
            if pdf.exists():
                raise FileExistsError(pdf)
            c = canvas.Canvas(str(pdf), pagesize=A4, pageCompression=1, invariant=1)
            c.setTitle(f"随访报告 · 合成样本 {tag}")
            for p in [1, 2]:
                rect(c, 46, H - 62, 6, 18, green)
                words(c, 63, H - 58, "研究随访报告", 13, green)
                words(
                    c,
                    W - 147,
                    H - 57,
                    "DEMO    /    " + tag + "   •   0" + str(p),
                    10,
                    muted,
                    "Helvetica-Bold",
                )
                stroke(c, 46, H - 77, W - 46, H - 77)
                words(c, 46, H - 123, "受试者去向" if p == 1 else "研究阶段与随访人数", 25)
                words(
                    c,
                    46,
                    H - 153,
                    "数据截止日期为 2026 年 6 月 30 日。人数按随机分组统计。"
                    if p == 1
                    else "随访结果按核心期和延长期列示。",
                    12,
                    muted,
                )
                if p == 1:
                    words(
                        c,
                        46,
                        H - 198,
                        "本研究共有 72 名受试者完成随机分组，试验组和安慰剂组各 36 人。",
                        13,
                    )
                    words(
                        c,
                        46,
                        H - 224,
                        f"完成核心期后，安慰剂组有 {value} 人进入延长期。各阶段人数见图 1 和表 1。",
                        13,
                    )
                    words(c, 46, H - 274, "图 1  两组受试者的随访流程", 14, green)
                    c.drawImage(chart, 46, H - 706, width=size, height=420)
                else:
                    words(c, 46, H - 199, "表 1  不同随访阶段的受试者人数", 14, green)
                    c.drawImage(grid, 46, H - 427, width=size, height=214)
                    words(
                        c,
                        46,
                        H - 452,
                        "注　各阶段均按人数统计，每位受试者在同一阶段仅计一次。",
                        11,
                        muted,
                    )
                    words(c, 46, H - 514, "统计口径", 15, green)
                    words(c, 46, H - 545, "“进入延长期”统计核心期结束后实际进入延长期的全部受试者。", 13)
                    words(c, 46, H - 572, "“仍在延长期”仅统计截至数据截止日尚在延长期随访的受试者。", 13)
                    words(c, 46, H - 599, "各阶段按时间先后排列，同一受试者可出现在不同阶段。", 13)
                stroke(c, 46, 62, W - 46, 62)
                words(c, 46, 40, "文档自查试用材料　　合成数据，仅用于软件核验", 10, muted)
                words(c, W - 76, 40, f"{p} / 2", 10, muted, "Helvetica")
                c.showPage()
            c.save()


if __name__ == "__main__":
    build(Path(sys.argv[1]))
