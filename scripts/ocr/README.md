# 本机 OCR 与图轴复核

桌面版由 `scripts/macos/build.sh` 编译和签名 `PapercheckOCR`。服务进程通过
`PAPERCHECK_OCR_HELPER` 指定随应用交付的可执行文件绝对路径。开发模式下，
后端依次查找同目录的帮助程序、工作区版应用中的帮助程序、可在临时目录中编译的 Swift 源码。
运行独立版只需要系统提供的 Vision 和应用内的帮助程序。

帮助程序从标准输入读取一张 PNG，向标准输出返回含 `revision` 和 `lines` 的 JSON。
每行含原字、置信度和左上角起算的归一化坐标。识别采用简体中文和英文，关闭语言纠错。
图像在本机处理，程序只接收相应页或图像区域。每份文件首次需要系统 Vision 时创建权限 0700 的临时工作目录。
仅传入系统工具路径和指向该目录的 HOME、CFFIXED_USER_HOME、TMPDIR。同一份文件的后续页沿用本轮目录，结束或异常退出解析时清理。
明确标有 Code、ID、编号等字样且含易混字母和数字的短码会提示按原图核对，即使识别置信度较高也保留该提示。
退出码 65 表示图像解码失败，
69 表示系统视觉服务不可用。受限开发沙盒可能返回 69。

## 开发复测

在仓库根目录使用项目现有 Python 环境。以下命令在有 Apple 命令行开发工具的 Mac
上构建一次性帮助程序，使用独立临时目录执行两组测试。临时目录由运行者在复查后清理。

```zsh
work=$(mktemp -d /private/tmp/papercheck-vision-check.XXXXXXXX)
xcrun swiftc -O -target "$(uname -m)-apple-macos13.0" \
  -module-cache-path "$work/Modules" scripts/ocr/VisionOCR.swift \
  -o "$work/PapercheckOCR"
TMPDIR="$work" PAPERCHECK_OCR_HELPER="$work/PapercheckOCR" PAPERCHECK_REQUIRE_OCR=1 \
  papercheck/.venv/bin/python -B -m pytest -p no:cacheprovider -q \
  tests/test_ocr_pdf.py tests/test_ocr_vision.py
```

复测桌面版时，将上面最后一条命令中的帮助程序路径改为目标应用内的
`Contents/MacOS/PapercheckOCR` 绝对路径。设置 `PAPERCHECK_REQUIRE_OCR=1`
可使系统识别服务不可用时直接报错。常规跨平台回归会跳过需要系统 Vision 的用例。
真实识别组依赖仓库内两份照明合成稿，交付验证时一并检查跳过数量。

## 复核方法

- `test_ocr_pdf.py` 覆盖层间去重、表格单元格归属、多栏顺序、正文计行、
  千位逗号与小数点、低清图和全篇失败。30 页样本在第 17 页保留两次重读记录，
  并检查有发现及零发现时的 Word、Excel 受限说明。
- `test_ocr_vision.py` 实际读取文字稿、150 和 200 DPI 全扫描稿及混合稿，
  另测灰度、JPEG、重叠文字层、极低清图和多面板图。单面板 PDF、DOCX
  正反例通过原图核对 PRED 和 IPRED，并检查题注、图轴、预览及两种导出。
- 扫描页使用物理页、坐标和摘录回看。索引 `lineNo` 是定位键，可靠正文行号由
  `bodyLineNo` 提供。表格保留打印表号、行列和单元格坐标。
  OCR 原字经版面清理或分隔符复核发生变化时，`rawText` 保存首次识别值。
- 表格出现混用的数字分隔符时，局部放大两次，要求两次结果一致、数字未变且
  标点形状支持，才更新分隔符。灰度图的走势要求单一坐标系及两种亮度阈值下
  稳定的测点，仅核查相对方向。模糊、过低分辨率和归属不明的图像保留受限说明。
