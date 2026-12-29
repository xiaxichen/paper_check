# Windows 11 x64 试装构建 1020

桌面进程为自包含的 .NET 10 WPF 工作台。浏览器由 WebView2 提供。窗口通过随机端口、启动管道和临时会话启动随包的 x64 Python 服务，未复用 Mac 常驻端口。前端、审稿规则、模型接口和报告格式与 Mac 共用。Windows 专用保存、凭据、通知、OCR 及文件访问逻辑见 [桌面实现](../../desktop/windows/README.md)、[Windows 实施台账](../../docs/v1/Windows试装实施台账.md)。

## 构建输入

本次构建在 Apple 芯片 Mac 上完成。所有命令均从源码根执行。使用 Python 3.12、[.NET SDK 10.0.405](https://dotnet.microsoft.com/en-us/download/dotnet/10.0)、[NSIS 3.13](https://nsis.sourceforge.io/Download)、[osslsigncode 2.16](https://github.com/mtrojnar/osslsigncode) 和 OpenSSL。7-Zip 用于独立解包。桌面依赖由 `desktop/windows/packages.lock.json` 锁定。Windows 运行时版本和下载摘要见 [runtime.json](runtime.json)，Python 包见 [requirements-win-x64.txt](requirements-win-x64.txt)。

选择全新、权限仅当前用户可读写的构建目录。`CACHE`、`BUILD`、`PAPERCHECK_MAKENSIS` 和 `PAPERCHECK_OSSLSIGNCODE` 均使用绝对路径。发行脚本不改动系统证书信任设置。

```sh
set -eu
umask 077
CACHE="$(mktemp -d)"
BUILD="$CACHE/stage02"
export NUGET_PACKAGES="$CACHE/nuget"
export DOTNET_CLI_HOME="$CACHE/home"
export DOTNET_CLI_TELEMETRY_OPTOUT=1
export DOTNET_GENERATE_ASPNET_CERTIFICATE=false
export PAPERCHECK_MAKENSIS="$(command -v makensis)"
export PAPERCHECK_OSSLSIGNCODE="$(command -v osslsigncode)"
mkdir -p "$CACHE"/{desktop,prereq,certs,winwheels,home,nuget}
dotnet restore desktop/windows/Papercheck.csproj -r win-x64 --locked-mode \
  --artifacts-path "$CACHE/desktop/artifacts"
dotnet publish desktop/windows/Papercheck.csproj --no-restore -c Release -r win-x64 \
  --self-contained true --artifacts-path "$CACHE/desktop/artifacts" -o "$CACHE/desktop/frozen" \
  -p:UseSharedCompilation=false -p:ContinuousIntegrationBuild=true \
  -p:DebugType=None -p:DebugSymbols=false -p:TreatWarningsAsErrors=true
python3 -m pip download --require-hashes --no-deps --only-binary=:all: \
  --platform win_amd64 --python-version 312 --implementation cp \
  --abi cp312 --abi abi3 --abi none --dest "$CACHE/winwheels" \
  -r scripts/windows/requirements-win-x64.txt
```

- 在 `$CACHE` 放入锁定的 `python-win-31216.tar.gz`。按 `runtime.json` 的 `python.url` 下载，核对 SHA-256。导出时只保留独立解释器、标准库及所需运行库。32 个 Windows wheel 仅从锁定文件展开。
- 完整安装包还需要 `$CACHE/prereq/MicrosoftEdgeWebView2RuntimeInstallerX64.exe`，使用锁定的微软文件和原始摘要。根据[微软 WebView2 部署说明](https://learn.microsoft.com/en-us/microsoft-edge/webview2/concepts/distribution)核对来源、分发条件与启动参数。准备 `$CACHE/certs/msbundle.pem`，包含从[微软 PKI 库](https://www.microsoft.com/pkiops/docs/repository.htm)独立核对的 Microsoft Root Certificate Authority 2010 和 2011 的 PEM 证书。验证 Microsoft Corporation 主签名和时间戳时可能访问微软撤销列表。
- [Visual C++ x64 运行库](https://learn.microsoft.com/en-us/cpp/windows/latest-supported-vc-redist?view=msvc-170) 由试用者或管理员向微软获取。两款安装器均检测该依赖，单独准备离线机器所需的安装介质。
- `$CACHE/certs/trial.pem` 与 `trial.key` 是本轮独立测试身份。构建机本地生成或由内部发布人员提供。私钥权限 0600，限制在临时缓存，严禁归档。测试签名没有公众信任链和可信时间戳。请保持系统安全策略。以下是生成另一个内部测试身份的例子。

```sh
openssl req -x509 -newkey rsa:3072 -nodes -days 365 -sha256 \
  -subj "/O=Papercheck Local Evaluation/CN=Papercheck Local Test" \
  -addext "basicConstraints=critical,CA:FALSE" \
  -addext "keyUsage=critical,digitalSignature" \
  -addext "extendedKeyUsage=codeSigning" \
  -keyout "$CACHE/certs/trial.key" -out "$CACHE/certs/trial.pem"
chmod 600 "$CACHE/certs/trial.key"
python3 -IB scripts/windows/release.py "$CACHE" "$BUILD" stage Lite Offline
```

若工具来自自定义目录，可显式设置 `NSISDIR` 指向含 `Include`、`Stubs` 和 `COPYING` 的 NSIS 数据目录，`PC_SIGN_LIB` 指向 osslsigncode 所依赖的 OpenSSL 库目录。脚本仅为签名工具设置该库路径。编译日志包含 NSIS 安装器的 x86 Unicode 引导程序，实际应用和原生文档模块均为 x64。清单中另有经过检查的 AnyCPU 托管程序集。

阶段 `stage` 生成 `source-index.json`、应用树和 `payload-files.json`。随后两个安装包共用已冻结的文件。`Lite` 省略微软 WebView2 安装器，`Offline` 追加该安装器。签名覆盖主程序、独立自检器、卸载程序和两款安装器。上游签名、测试证书、构建时间及安装器元信息会影响重建后的文件摘要。输入变更后使用全新目录重建。

## 验证和复现

```sh
dotnet run --project desktop/windows/tests/Papercheck.Tests.csproj -c Release
node --test desktop/windows/tests/bridge.test.mjs
python3 -IB -m pytest -q -rs -p no:cacheprovider tests
for kind in Lite Offline
do
  7z t "$BUILD/"*-"$kind".exe
  7z x -o"$CACHE/unpack/$kind" "$BUILD/"*-"$kind".exe
done
python3 -IB tests/windows/audit_packages.py "$BUILD" "$CACHE/unpack"
```

审稿回归使用安装了 `papercheck/requirements.txt` 与测试依赖的独立解释器。`audit_packages.py` 可追加 `--installed` 和临时安装目录以核对第三份副本。它逐项比对程序清单、大小和 SHA-256，检查开发者目录、密钥标记和未计划数据，并核对微软原文件摘要。签名验证另由 `release.py` 完成。

- `tests/windows/bridge_flow.py` 和 `bridge_flow.mjs` 测试 Windows 私有服务与 Chromium 上的生产桥接脚本。见[三轮联测记录](../../验收记录/V1-Win-1020/服务联测/README.md)。
- `tests/windows/installer_lifecycle.py`、`installer_offline_fixture.py` 只供开发者在一次性兼容瓶 PC1020 内复测。它们会操作测试应用、模拟登记和卸载。后者模拟“系统已有 WebView2 登记”的分支。真实微软运行时安装、WPF 及系统通知另在 Windows 桌面测试。
- Windows 实机使用试装包随附的 `PapercheckCheck.exe` 即可。双击默认执行完整自检。运维可通过 `/S` 静默执行，用 `/S /COREONLY` 跳过显示和原生保存，按新生成的报告目录归档。检查器退出码 0 表示本轮通过，1 有需处理项，2 有待核实或未执行项，3 表示工具执行或报告生成异常。安装器与自检器的退出码各自独立。
- 本工程随附的源码和依赖信息只用于本次试装与复核。安装目录下 `licenses` 和各依赖的许可文件保留原声明。对外分发前另核对 PyMuPDF、MuPDF、模型文件、WebView2 等许可、源码交付安排与正式签名。
