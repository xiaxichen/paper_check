"""PaperCheck 本机审稿内核，版本独立于 DSH 插件及桌面启动器。"""

import sys

# Windows is initially shipped on a separate trial channel from the signed Mac release.
__version__ = "1.0.0-rc.18" if sys.platform == "win32" else "1.0.0-rc.24"
