"""思维导图的 Windows x64 单文件打包配置。"""

from pathlib import Path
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
editor = root / "mindmap/qt-editor/src/mindmap_qt_editor/markdown/static"
if not all((editor / name).is_file() for name in ("main.js", "editor.css", "index.html")):
    raise SystemExit("请先在 mindmap/qt-editor/web 目录执行 npm ci 和 npm run build，生成 Markdown 编辑器。")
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
