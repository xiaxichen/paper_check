# 本地合成测试材料

当前工作区直接运行 3034 的模型审稿用例。这里的文件用于复现报告与审查链路。不含用户的项目、API 配置或真实试验报告。请将新生成的结果放在临时目录或本地验收区。

| 目录 | 用途 |
|---|---|
| `lighting/` | 园区照明含错稿与修订稿、固定文本抽取结果、矢量图对照。文本空格和换页符按测试原样保留。 |
| `clinical/` | 人工编制的 PPK、PBPK 报告与留出样稿。 |
| `pdf-vision/` | 合成 PDF 和六份固定图文回放响应。运行前由测试脚本校验摘要。 |

## 基本回归

在仓库根目录准备 Python 3.12 和 [Python 运行依赖](../../papercheck/requirements.txt)，另安装 pytest。运行命令为

```sh
papercheck/.venv/bin/python -IB -m pytest -p no:cacheprovider -q -ra tests
```

少数 Windows 实机用例与额外的外部公开 PDF 对照按环境跳过。外部调研 PDF、用户材料、授权凭据和实测输出都保留在本机。参照 [桌面开发说明](../../papercheck/README.md) 和 [Mac 双架构发布说明](../../scripts/release/README.md) 做平台联测。

PDF 图文流程可在 Mac 上用本地 Playwright 和 Chromium 复验。传入一个新的输出路径，脚本使用回环服务和合成回答。

```sh
papercheck/.venv/bin/python -IB scripts/verify_pdf_ui.py "$output" --playwright "$playwright" --chromium "$chromium"
```

## 送审前定位与原文上下文

从仓库根目录运行以下命令，测试使用临时项目、合成稿和模拟模型回执。

```sh
papercheck/.venv/bin/python -IB -m pytest -q tests/test_3034_preindex.py tests/test_context_anchor34.py
node tests/context_ui.mjs "$playwright" "$chromium"
```

[送审前定位](../test_3034_preindex.py)检查模型收到请求时本机已经保存的段落、切片和单元格位置。[上下文回看](../test_context_anchor34.py)覆盖同值多列、重复引文、单个位置损坏和旧结果的定位。测试文件名中的编号记录用例引入的版本，运行时统一导入仓库的 `papercheck/server/`。

[历史交付记录](../../docs/v1/版本与试用记录.md)保留各版验收说明。冻结样本按对应发布版本复验。
