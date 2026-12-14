"""Assemble a redistributable GoStudio-Portable folder.

Combines the PyInstaller desktop build (dist/GoStudio) with a local
KataGo OpenCL engine + 20b weights, using only paths relative to the
folder itself. Personal runtime data (games, tokens, API keys, .llmboard)
is never copied. Run `python build_desktop.py` first.
"""

import argparse
import json
import os
import shutil
from pathlib import Path


ROOT = Path(__file__).resolve().parent
OUT_NAME = "GoStudio-Portable"

KATAGO_FILES = [
    "katago_opencl.exe",
    "default_gtp.cfg",
    "OpenCL.dll",
    "libz.dll",
    "libzip.dll",
    "zip.dll",
    "zlib.dll",
    "msvcp140.dll",
    "msvcp140_1.dll",
    "msvcp140_2.dll",
    "vcruntime140.dll",
    "vcruntime140_1.dll",
    "LICENSE",
    "README.txt",
]
WEIGHTS = ["kata20bs438.bin.gz"]

SOURCE_ITEMS = ["board.py", "serve.py", "desktop.py", "llmboard", "web",
                "skills", "benchmarks", "prompts", "desktop-assets", "go-knowledge"]

PORTABLE_CONFIG = {
    "katago": {
        "enabled": True,
        "cwd": ".",
        "exe": "katago/katago_opencl.exe",
        "model": "katago/kata20bs438.bin.gz",
        "config": "katago/default_gtp.cfg",
        "logfile": ".llmboard/katago.log",
        "analysis_threads": 6,
        "search_threads": 12,
        "max_batch": 16,
        "visits": 200,
        "timeout": 120,
        "idle_timeout": 900,
    }
}

EMPTY_SGF = "(;FF[4]GM[1]SZ[19]KM[7.5]RU[chinese]PB[Black]PW[White]AP[GoStudio Portable:1.0]\n)\n"

MANUAL = """弈间 AI 围棋工作台 · 便携版使用说明
====================================

【怎么用】
1. 把整个 GoStudio-Portable 文件夹拷到目标电脑任意位置（不要改名里面的文件）。
2. 双击 GoStudio.exe 即可，不需要安装 Python 或其他软件。
3. 全部文件可直接删除卸载；棋局等数据保存在文件夹内的 games 与 .llmboard 子目录。

【KataGo 引擎】
- 引擎和 20b 权重已包含在 katago 子目录中，配置全部使用相对路径，与文件夹位置无关。
- KataGo 用 OpenCL 调用显卡：目标电脑需装有带 OpenCL 的显卡驱动（NVIDIA/AMD/Intel 核显一般都有）。
- 首次分析时 KataGo 会做 OpenCL tuning，可能需要几分钟，并在该盘根目录生成 KataGoData 缓存；之后很快。
- 若分析报错，先确认显卡驱动正常，再把 llmboard.json 里 katago.enabled 改为 false 可关闭引擎（其余功能不受影响）。

【可选配置】
- llmboard.json：KataGo 线程数、默认 visits 、超时等；修改后重启程序生效。
- API Key：在工作台「设置 › 模型提供商」里填写（DeepSeek 与 OpenCode Go 两个提供商已预置，
  接口地址自动填好，粘贴 key 保存即可）；保存后写入文件夹内 .llmboard/ai-providers.json，
  下次启动自动生效。也可设环境变量（DeepSeek: DEEPSEEK_API_KEY_FILE / DEEPSEEK_API_KEY；
  OpenCode Go: OPENCODE_GO_API_KEY_FILE / OPENCODE_GO_API_KEY），值是只含 key 的文本文件路径或 key 本身。
- 注意：.llmboard/ai-providers.json 里是明文 key，把文件夹打包转给别人前，
  请先在设置里清除已保存的 API key（或删掉该文件）。
- 8765 端口被占用时，可用命令行启动并换端口：
  GoStudio.exe --port 8877
  （也可以 --workspace <目录> 指定其他弈间工作区。）

【命令行（可选）】
文件夹里附带 Python 源码（board.py / serve.py / llmboard 包）。
目标电脑装有 Python 3.12 后，可在该目录运行 python serve.py 打开网页版，
或用 board.py 命令行操作棋盘；桌面版用户无需理会这些文件。
"""


def copy_source(out):
    for name in SOURCE_ITEMS:
        src = ROOT / name
        if not src.exists():
            raise SystemExit(f"Missing source item: {src}")
        dst = out / name
        if src.is_dir():
            shutil.copytree(src, dst, ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
        else:
            shutil.copy2(src, dst)


def assert_clean(out):
    forbidden_names = {"opencode_api-key.txt", "password.txt", "phonenumber.txt", "server.json"}
    for path in out.rglob("*"):
        if path.is_file() and path.name in forbidden_names:
            raise SystemExit(f"Forbidden personal file would ship: {path}")
    markers = ("整合包20200518", str(Path.home()), Path.home().as_posix())
    hits = []
    for path in out.rglob("*"):
        if path.is_file() and path.suffix.lower() in {".py", ".json", ".txt", ".md", ".html", ".js", ".cfg"}:
            if "_internal" in path.parts:
                continue
            text = path.read_text(encoding="utf-8", errors="ignore")
            if any(m in text for m in markers):
                hits.append(str(path.relative_to(out)))
    if hits:
        raise SystemExit(f"Personal path markers found in portable copy: {hits}")


def main():
    parser = argparse.ArgumentParser(description="Build GoStudio-Portable folder")
    parser.add_argument("--katago-package", default=os.environ.get("KATAGO_PACKAGE", ""),
                        help="Local LizzieYzy package holding katago/ engine files (build machine only)")
    args = parser.parse_args()
    if not args.katago_package:
        raise SystemExit("请用 --katago-package 指定本机 KataGo 整合包目录，"
                         "或设置 KATAGO_PACKAGE 环境变量。")

    dist = ROOT / "dist" / "GoStudio"
    exe = dist / "GoStudio.exe"
    if not exe.exists():
        raise SystemExit(f"Desktop build not found: {exe}. Run: python build_desktop.py")

    pkg = Path(args.katago_package)
    katago_src = pkg / "katago"
    missing = [n for n in KATAGO_FILES if not (katago_src / n).exists()]
    missing += [f"weights/{n}" for n in WEIGHTS if not (pkg / "weights" / n).exists()]
    if missing:
        raise SystemExit(f"KataGo package incomplete at {pkg}: {missing}")

    out = ROOT / OUT_NAME
    if out.resolve() != (ROOT / OUT_NAME).resolve() or out.name != OUT_NAME:
        raise SystemExit(f"Refusing to replace unexpected path: {out}")
    if out.exists():
        shutil.rmtree(out)
    shutil.copytree(dist, out)

    kata_dst = out / "katago"
    kata_dst.mkdir()
    for name in KATAGO_FILES:
        shutil.copy2(katago_src / name, kata_dst / name)
    for name in WEIGHTS:
        shutil.copy2(pkg / "weights" / name, kata_dst / name)

    copy_source(out)
    (out / "llmboard.json").write_text(
        json.dumps(PORTABLE_CONFIG, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    (out / "games").mkdir(exist_ok=True)
    (out / "games" / "game.sgf").write_text(EMPTY_SGF, encoding="utf-8")
    (out / "使用说明.txt").write_text(MANUAL, encoding="utf-8-sig")

    assert_clean(out)
    total = sum(p.stat().st_size for p in out.rglob("*") if p.is_file())
    count = sum(1 for p in out.rglob("*") if p.is_file())
    print(f"{out}  ({count} files, {total / 1048576:.1f} MB)")


if __name__ == "__main__":
    main()
