"""思维导图的 Windows x64 单文件打包配置。"""

import subprocess
from pathlib import Path
from shutil import which
from sysconfig import get_platform

from mindmap_desktop_runtime.ui.docking import Theme
from PyInstaller.utils.hooks import collect_data_files
from PySide6.QtGui import QGuiApplication

if get_platform() != "win-amd64":
    raise SystemExit("请使用 Windows x64 的 Python 构建 MindMap.exe。")

# 离屏复用软件的浅色窗口图标，由 PyInstaller 转成多尺寸 ICO。
icon_app = QGuiApplication(["MindMap", "-platform", "offscreen"])
icon_file = Path(workpath) / "mindmap-icon.png"
if not Theme("light").icon("mindmap").pixmap(256, 256).save(str(icon_file)):
    raise SystemExit("无法生成 MindMap.exe 图标。")

root = Path(SPECPATH)
web = root / "mindmap/qt-editor/web"
editor = root / "mindmap/qt-editor/src/mindmap_qt_editor/markdown/static"
# static 不受 Git 管理，切换分支或拉取新提交后仍可能留有旧版脚本。
# 每次打包都从当前检出重新生成，编译失败时禁止回退到上次构建的文件。
node = which("node")
if not node:
    raise SystemExit("打包 Markdown 编辑器需要 Node.js，请安装后重试。")
try:
    subprocess.run([node, "build.mjs"], cwd=web, check=True)
except (OSError, subprocess.CalledProcessError) as error:
    raise SystemExit(
        "Markdown 编辑器构建失败，请检查上方错误并确认已运行 npm --prefix mindmap/qt-editor/web ci。"
    ) from error
if not all((editor / name).is_file() for name in ("main.js", "editor.css", "index.html")):
    raise SystemExit("Markdown 编辑器构建产物不完整，已停止打包。")
entry = root / "apps" / "mindmap-app" / "src" / "mindmap_app" / "__main__.py"
analysis = Analysis(
    [str(entry)],
    datas=collect_data_files("mindmap_desktop_runtime", subdir="ui/docking/resources")
          + [(str(editor), "mindmap_qt_editor/markdown/static")],
    hooksconfig={"matplotlib": {"backends": ["Agg", "svg"]}},
)
pyz = PYZ(analysis.pure)
exe = EXE(
    pyz,
    analysis.scripts,
    analysis.binaries,
    analysis.datas,
    name="MindMap",
    icon=str(icon_file),
    console=False,
    upx=False,
)
