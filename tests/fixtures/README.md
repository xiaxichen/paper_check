# 本地合成测试材料

这里的文件用于复现报告与审查链路。不含用户的项目、API 配置或真实试验报告。请将新生成的结果放在临时目录或本地验收区。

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

## 发布包复验

[独立测试脚本](../frozen/)保留原有规则、长文解析和导出检查。运行签名应用里的解释器，结果写到本机 `验收记录/独立复验/`。解析组还需在开发环境中安装 psutil 和浏览器测试依赖。

```sh
py="$app/Contents/Resources/python/bin/python3.12"
"$py" -IB scripts/release/run_frozen_suite.py rules --report rules-1026.json --build 1026 --repeats 1
```

同一份交付版本请沿用原样本。调整合成样本时，同时更新引用的测试与固定摘要，另开新的验收记录。

## 1026 已知复验差异

2026 年 12 月 29 日使用 Apple 芯片版签名应用独立运行规则组，30 个场景中 29 个通过。TC52 在四组日期条件下各多出一条参数来源提示。该组使用 [version_blocks 合成样本](../frozen/QA-审稿/samples.py) 与 [原有验收标准](../frozen/QA-审稿/score.py)，与常规 pytest 分开执行。

复现时将上下文从「模型开发 V1.3」改为「表 1 关键参数 V1.3」。[对象识别](../../papercheck/server/ai/scope_match.py)会额外提取「参数V1」，[专业缺项检查](../../papercheck/server/ai/ai12_guideline.py)继而使用两个分组。处理时需区分模型版本和真实的药代参数 V1，再核对缺项去重、依据日期及四组断言。当前保留已交付的产品文件和原判定标准。
