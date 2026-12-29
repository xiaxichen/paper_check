# 文档自查 · 专家试用 DMG

从已验收的一对 Mac 安装包，生成 Apple 芯片和 Intel 两份只读 DMG。使用[双架构构建流程](../README.md)准备原始应用、发布清单、ZIP 和 `verify_pair.py` 的配对验收记录。[1026 实物复验](../../../验收记录/V1-RC24-DMG/README.md)保留了安装预览和推出镜像后的回归结果。

## 制作

在项目根目录执行。把 `release` 和 `receipt` 指向同一次验收的目录和配对记录。为保护已交付文件，输出目录须是新路径。构建机沿用 Apple 芯片 Mac、Command Line Tools、Rosetta 和 Python 3.12。磁盘镜像制作需允许系统挂载本次新建的临时卷，独立验收需允许系统断网沙盒。

```sh
release=outputs/01a2a6a5-f9b8-7003-b960-976a4a2843d9/V1-RC24
receipt=验收记录/V1-RC24/配对核验.json
scratch=$(mktemp -d /private/tmp/expert-kit.XXXXXXXX)
py=papercheck/.venv/bin/python
pkg=scripts/release/expert_disk
uv pip install --python "$py" --target "$scratch/tools" --only-binary :all: \
  --require-hashes -r "$pkg/requirements.txt"
"$py" -IBu "$pkg/build.py" "$release" "$receipt" "$scratch/DMG" --helpers "$scratch/tools"
(cd "$scratch/DMG" && shasum -a 256 -c SHA256SUMS)
```

依赖只用于写入和验证 Finder 元数据，可复用已按散列核对的工具目录。签名发布之前应先按照新版本实际的设置页面、资料范围和数据路径复核[试用说明](试用说明.html)。芯片、最低系统、版本和构建号自动替换。

1. 核对两份安装 ZIP、配对记录、应用内容与主程序签名。仅将已核验的普通文件写入临时卷。可执行文件及目录权限为 755，普通文件为 644，保证另一台电脑的本地账户能读取。
2. [原生绘制程序](Artwork.swift)一次生成两种清晰度。安装盘提供「文档自查.app」、指向 `/Applications` 的链接和「试用说明.html」。图标位置、背景及窗口大小写入 Finder 元数据。
3. 压缩为 UDZO 只读磁盘映像，添加临时签名。重挂成品，核验校验和、签名、清单、图标位置与背景路径，复制到临时应用目录，在禁用网络的环境中验证解释器、审查模块与文档依赖。
4. 两个目标都成功后一次性发布，写入 `release.json` 和 `SHA256SUMS`。正式发布前请另行安排 Developer ID 签名、Apple 公证和依赖许可核对。内部试用如遇系统拦截，请核验来源并联系提供方。

## 独立验收

[验收脚本](../../../tests/macos/verify_expert_disk.py)接收已挂载的只读镜像路径。它检查工作副本和源 ZIP，并在一次性目录中执行系统断网沙盒下的模块导入。

```sh
"$py" -IB -m pytest -q tests/test_expert_disk.py
"$py" -IB tests/macos/verify_expert_disk.py "$release" arm64 "/Volumes/文档自查 1026 M" \
  --receipt "$PWD/$receipt"
```

第二次验收使用[独立挂载脚本](../../../验收记录/V1-RC24-DMG/archive_run.py)，按此版的交付目录读取成品。先用新路径准备 `proof`。预览按真实图标位置和系统图标生成。脚本将应用复制到临时目录，推出镜像，再运行原生界面与人工核实清单回归。

```sh
qa=验收记录/V1-RC24-DMG
xcrun swiftc -module-cache-path "$scratch/swift-cache" "$qa/Window.swift" -o "$scratch/window"
"$py" -IBu "$qa/archive_run.py" "$scratch/tools" "$scratch/window" "$scratch/proof"
```
