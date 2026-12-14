"""通用小工具: 文本读写 (编码容错 + 原子写)、时间与跨进程文件锁。"""

import os
import re
import tempfile
from datetime import datetime
from pathlib import Path, PureWindowsPath

__all__ = ["read_text", "write_text_atomic", "now_str", "tokens_path", "safe_stem",
           "PlayerError", "FileLock"]


class PlayerError(RuntimeError):
    """外部棋手/采集脚本的可预期失败: 报给用户看, 不打堆栈。"""


class FileLock:
    """跨进程独占锁; 进程崩溃后由操作系统释放, 文件本身不是锁。"""

    def __init__(self, path):
        self.path = Path(path)

    def __enter__(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.file = self.path.open("a+b")
        try:
            # Reading a locked byte itself raises EACCES on Windows. Inspect size,
            # then acquire the byte lock without reading another owner's range.
            if os.fstat(self.file.fileno()).st_size == 0:
                self.file.write(b"0")
                self.file.flush()
            self.file.seek(0)
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(self.file.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(self.file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            self.file.close()
            raise PlayerError("已有控制程序持有本运行目录或本盘本方棋色") from exc
        return self

    def __exit__(self, *args):
        self.file.seek(0)
        if os.name == "nt":
            import msvcrt
            msvcrt.locking(self.file.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl
            fcntl.flock(self.file.fileno(), fcntl.LOCK_UN)
        self.file.close()


def local_path(value):
    """Translate drive paths shared between Windows and WSL before using Path."""
    text = str(value)
    win = PureWindowsPath(text)
    if os.name != "nt" and win.is_absolute() and len(win.drive) == 2:
        return Path("/mnt") / win.drive[0].lower() / Path(*win.parts[1:])
    if os.name == "nt" and text.startswith("/mnt/") and len(text) > 7 and text[6] == "/":
        return Path(text[5] + ":/" + text[7:])
    return Path(value)


def read_text(path):
    """读文本, 依次尝试 UTF-8(BOM)/UTF-8/GB18030, 参考 Sabaki 的编码回退策略。"""
    data = Path(path).read_bytes()
    for enc in ("utf-8-sig", "utf-8", "gb18030"):
        try:
            return data.decode(enc)
        except UnicodeDecodeError:
            continue
    return data.decode("utf-8", errors="replace")


def write_text_atomic(path, text):
    """原子写: 先写临时文件再 os.replace, 避免写一半损坏棋谱。"""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=".tmp_sgf_", suffix=path.suffix)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
            f.write(text)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def now_str():
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def tokens_path(project_root, game=None):
    """对局凭证文件路径。

    默认对局 (main / None) 沿用 .llmboard/tokens.json 保持向后兼容;
    其余对局各自独立: .llmboard/tokens-<id>.json。服务端与 CLI 必须
    使用同一公式, 否则凭证锁会读写到不同文件。
    """
    root = Path(project_root)
    if not game or game == "main":
        return root / ".llmboard" / "tokens.json"
    return root / ".llmboard" / ("tokens-%s.json" % game)


def safe_stem(text, fallback="game", limit=48):
    """把标题变成安全的文件名/ID 片段: 去掉 Windows 禁用字符, 保留中文。"""
    s = re.sub(r'[\\/:*?"<>|\x00-\x1f]', "", str(text or "")).strip(" .")
    s = re.sub(r"\s+", " ", s)
    return (s[:limit].strip(" .") or fallback)
