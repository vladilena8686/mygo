"""Windows desktop entry point for the Go Studio workspace."""

import argparse
import json
import logging
import os
from contextlib import contextmanager
from pathlib import Path
import shutil
import sys
import threading

from PySide6.QtCore import QSettings, QStandardPaths, Qt, QUrl
from PySide6.QtGui import QIcon, QKeySequence
from PySide6.QtWebEngineCore import QWebEnginePage, QWebEngineProfile
from PySide6.QtWebEngineWidgets import QWebEngineView
from PySide6.QtWidgets import QApplication, QFileDialog, QMainWindow, QMessageBox

from llmboard.katago import KataGoEngine
from llmboard.server import board_httpd
from serve import _health


ASSETS = Path(__file__).resolve().parent
APP_NAME = "弈间"


def workspace_path(explicit=None):
    if explicit:
        return Path(explicit).expanduser().resolve()
    start = Path(sys.executable).resolve().parent if getattr(sys, "frozen", False) else ASSETS
    for candidate in (start, *start.parents):
        if (candidate / "llmboard.json").is_file() and (candidate / "board.py").is_file():
            return candidate
    local = Path(os.environ.get("LOCALAPPDATA", Path.home()))
    return local / "GoStudio" / "workspace"


def prepare_workspace(workspace):
    seed = workspace / "benchmarks" / "go-starter.json"
    if not seed.exists():
        seed.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(ASSETS / "benchmarks" / seed.name, seed)
    bundled_public = ASSETS / "benchmarks" / "public"
    if bundled_public.is_dir():
        for source in sorted(bundled_public.glob("bench-*.json")):
            target = workspace / "benchmarks" / "public" / source.name
            if not target.exists():
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(source, target)
    runtime = workspace / ".llmboard"
    runtime.mkdir(parents=True, exist_ok=True)
    return runtime


def server_for_workspace(workspace, origin):
    info = _health(origin)
    if not info:
        return False
    try:
        registry = json.loads((workspace / ".llmboard" / "server.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        registry = {}
    if (registry.get("pid") == info["pid"] and registry.get("started") == info["started"]
            and registry.get("url") == origin):
        return True
    raise RuntimeError(f"{origin} 上运行着另一工作区的弈间服务。请为本工作区选择其他端口。")


@contextmanager
def local_service(workspace, port):
    origin = f"http://127.0.0.1:{port}"
    if port and server_for_workspace(workspace, origin):
        yield origin
        return
    engine = KataGoEngine(workspace)
    with board_httpd(None, workspace, port=port, engine=engine, web_root=ASSETS / "web") as (server, hub, url):
        worker = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": .15},
                                  name="GoStudioServer", daemon=True)
        worker.start()
        try:
            yield url
        finally:
            hub._closing = True
            server.shutdown()
            worker.join()


class StudioPage(QWebEnginePage):
    def __init__(self, profile, window, origin):
        super().__init__(profile, window)
        self.origin = QUrl(origin)

    def acceptNavigationRequest(self, url, kind, is_main_frame):
        if url.toString() == "about:blank":
            return True
        return (url.scheme() == self.origin.scheme() and url.host() == self.origin.host()
                and url.port() == self.origin.port())


class StudioView(QWebEngineView):
    def __init__(self, window):
        super().__init__(window)
        self.window = window
        self.setPage(StudioPage(window.profile, self, window.origin))

    def createWindow(self, window_type):
        dialog = StudioWindow(self.window.origin, self.window.profile, parent=self.window)
        dialog.show()
        return dialog.view


class StudioWindow(QMainWindow):
    def __init__(self, origin, profile, preferences=None, parent=None):
        super().__init__(parent, Qt.WindowType.Window)
        self.origin = origin
        self.profile = profile
        self.preferences = preferences
        self.setWindowTitle("弈间 · AI 围棋")
        self.setMinimumSize(590, 540)
        self.resize(1340 if parent is None else 1000, 900 if parent is None else 740)
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        self.view = StudioView(self)
        self.setCentralWidget(self.view)
        self.view.page().windowCloseRequested.connect(self.close)
        self.view.titleChanged.connect(self.update_title)
        self.view.loadFinished.connect(self.load_finished)
        self.view.renderProcessTerminated.connect(self.render_terminated)

        navigation = self.menuBar().addMenu("导航")
        navigation.addAction("AI 工作台", QKeySequence("Ctrl+1"), lambda: self.goto("/ai"))
        navigation.addAction("棋局大厅", QKeySequence("Ctrl+2"), lambda: self.goto("/"))
        navigation.addSeparator()
        navigation.addAction("后退", QKeySequence("Alt+Left"), self.view.back)
        navigation.addAction("刷新", QKeySequence.Refresh, self.view.reload)
        navigation.addAction("关闭窗口", QKeySequence.Close, self.close)
        if preferences is not None:
            geometry = preferences.value("window/geometry")
            if geometry:
                self.restoreGeometry(geometry)

    def goto(self, path):
        self.view.setUrl(QUrl(self.origin + path))

    def update_title(self, title):
        if title and title != "about:blank":
            self.setWindowTitle(title)

    def load_finished(self, ok):
        if not ok and self.view.url().toString().startswith(self.origin):
            self.statusBar().show()
            self.statusBar().showMessage("页面未加载成功。请按 F5 重试。")
        elif ok:
            self.statusBar().hide()

    def render_terminated(self, status, code):
        logging.error("Qt WebEngine ended: %s (%s)", status, code)
        self.statusBar().show()
        self.statusBar().showMessage("页面渲染进程已退出。请按 F5 重试。")

    def closeEvent(self, event):
        if self.preferences is not None:
            self.preferences.setValue("window/geometry", self.saveGeometry())
            self.preferences.sync()
        super().closeEvent(event)


def save_download(download):
    folder = QStandardPaths.writableLocation(QStandardPaths.StandardLocation.DownloadLocation)
    suggested = Path(folder) / Path(download.suggestedFileName()).name
    filename, _ = QFileDialog.getSaveFileName(QApplication.activeWindow(), "保存文件", str(suggested))
    if not filename:
        download.cancel()
        return
    target = Path(filename)
    download.setDownloadDirectory(str(target.parent))
    download.setDownloadFileName(target.name)
    download.accept()


def main(argv=None):
    parser = argparse.ArgumentParser(description="弈间 Windows 桌面应用")
    parser.add_argument("--workspace", help="围棋工作区目录")
    parser.add_argument("--port", type=int, default=8765, help="本地服务端口")
    args = parser.parse_args(argv)
    if not 1 <= args.port <= 65535:
        parser.error("--port 必须在 1 至 65535 之间")
    workspace = workspace_path(args.workspace)
    app = QApplication([sys.argv[0]])
    app.setApplicationName(APP_NAME)
    app.setWindowIcon(QIcon(str(ASSETS / "desktop-assets" / "go-studio.ico")))
    try:
        runtime = prepare_workspace(workspace)
        logging.basicConfig(filename=runtime / "desktop.log", encoding="utf-8",
                            level=logging.WARNING, format="%(asctime)s %(levelname)s %(message)s")
        with local_service(workspace, args.port) as origin:
            preferences = QSettings(str(runtime / "desktop.ini"), QSettings.Format.IniFormat)
            profile = QWebEngineProfile("GoStudio", app)
            profile.setPersistentStoragePath(str(runtime / "desktop-profile"))
            profile.setCachePath(str(runtime / "desktop-profile" / "cache"))
            profile.downloadRequested.connect(save_download)
            window = StudioWindow(origin, profile, preferences)
            window.goto("/ai")
            window.show()
            return app.exec()
    except (Exception, SystemExit) as exc:
        logging.exception("Desktop startup failed")
        QMessageBox.critical(None, "弈间未能启动", str(exc))
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
