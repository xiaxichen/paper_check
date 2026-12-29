#!/usr/bin/env python3
"""Generate a small synthetic Chinese PDF manuscript for the DSH01 PoC.

Deterministic content: two pages, plain text, no images, no encryption.
Used only as a PoC input; the kernel snapshots it read-only.
"""
import sys
import pymupdf

TITLE = "合成样稿-DSH01-PoC"

PAGES = [
    [
        TITLE,
        "",
        "1 研究背景",
        "本稿为文档自查系统 DSH01 PoC 使用的合成样稿，仅用于验证链路贯通，",
        "不含任何真实项目数据。背景段说明审查对象的来源与范围。",
        "",
        "2 数据与方法",
        "样稿共两页，由 PyMuPDF 本地生成。方法段描述检查单元的划分方式：",
        "按页切分检查单元，每单元独立核查错字、编号缺项与数值一致性。",
    ],
    [
        "3 结果",
        "索引完成后共建立 2 个检查单元。示例发现如下：",
        "(1) 第 1 页「核查围」应为「核查范围」——错字一处。",
        "(2) 编号序列 1、2、3 完整，无缺项。",
        "(3) 数值示例：总页数 2，单元数 2，二者一致。",
        "",
        "4 结论",
        "合成样稿满足 PoC 输入要求：可解析、可索引、可按单元分派。",
    ],
]


def main(path: str) -> None:
    doc = pymupdf.open()
    for lines in PAGES:
        page = doc.new_page(width=595, height=842)
        y = 72
        for line in lines:
            page.insert_text((72, y), line, fontsize=12, fontname="china-s")
            y += 24
    doc.save(path, garbage=4, deflate=True)
    doc.close()
    print(f"wrote {path}")


if __name__ == "__main__":
    main(sys.argv[1] if len(sys.argv) > 1 else "sample.pdf")