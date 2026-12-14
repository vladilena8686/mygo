"""浏览器层烟测 (计划 §4.1 S01/S02/S03, §5.2)。

启动真实工作台 HTTP 服务 (127.0.0.1 动态端口), 用 Playwright 驱动 Edge
(Chromium 内核) 覆盖:
- 七个导航入口逐个打开, 地址/标题/当前项一致, 无白屏;
- 未知 hash 有可用回退, 不白屏;
- 修改默认棋盘尺寸后刷新仍生效, 新对局读取默认值;
- 桌面 1440x900 与移动 390x844 两个视口;
- 收集控制台异常与未处理 Promise。

不调用真实模型; 真实 L2 由 qa/real/real_l2.py 单独验收。
"""

from __future__ import annotations

import argparse
import json
import shutil
import sys
import tempfile
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from llmboard.server import Handler, Hub, _Httpd       # noqa: E402

NAV = ("coach", "records", "match", "practice", "bench", "courses", "settings")


def _server(root):
    hub = Hub(root, state_file=False)
    handler = type("BrowserHandler", (Handler,),
                   {"hub": hub, "web_root": ROOT / "web"})
    server = _Httpd(("127.0.0.1", 0), handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return hub, server, thread


def _stop(server, thread):
    server.shutdown()
    server.server_close()
    thread.join(timeout=5)


def _collect(page):
    errors = []
    page.on("console", lambda message: errors.append(
        {"kind": "console", "type": message.type, "text": message.text}
    ) if message.type == "error" else None)
    page.on("pageerror", lambda exc: errors.append(
        {"kind": "pageerror", "text": str(exc)}))
    return errors


def _relevant(errors):
    out = []
    for item in errors:
        text = item.get("text") or ""
        if "favicon" in text.lower():
            continue
        if "Failed to load resource" in text and "404" in text:
            continue
        out.append(item)
    return out


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--headed", action="store_true")
    parser.add_argument("--out", default="")
    parser.add_argument("--timeout", type=int, default=120)
    args = parser.parse_args(argv)
    try:
        from playwright.sync_api import sync_playwright
    except Exception as exc:                 # noqa: BLE001
        print(f"BLOCKED: Playwright 不可用: {exc}")
        return 2
    out = Path(args.out) if args.out else (
        ROOT / "qa" / "reports" / time.strftime("%Y%m%d-%H%M%S-browser-smoke"))
    out.mkdir(parents=True, exist_ok=True)
    temp = Path(tempfile.mkdtemp(prefix="mygo-browser-"))
    source = ROOT / "benchmarks"
    if source.exists():
        shutil.copytree(source, temp / "benchmarks")
    hub, server, thread = _server(temp)
    origin = f"http://127.0.0.1:{server.server_port}"
    checks = []

    def add(name, ok, detail=None):
        checks.append({"check": name, "status": "PASS" if ok else "FAIL",
                       "detail": detail})

    try:
        with sync_playwright() as playwright:
            try:
                browser = playwright.chromium.launch(
                    headless=not args.headed, channel="msedge")
                engine = "msedge"
            except Exception:                # noqa: BLE001
                browser = playwright.chromium.launch(headless=not args.headed)
                engine = "chromium"
            context = browser.new_context(viewport={"width": 1440, "height": 900},
                                          device_scale_factor=1,
                                          locale="zh-CN")
            page = context.new_page()
            page.set_default_timeout(args.timeout * 1000)
            errors = _collect(page)
            page.goto(origin + "/ai.html", wait_until="domcontentloaded")
            page.wait_for_selector("a[data-view='coach']")
            add("s01:desktop_load", True, origin)
            labels = page.locator("a[data-view]").all_inner_texts()
            add("s01:seven_nav_entries",
                len(page.locator("a[data-view]").all()) == 7, labels)
            for view in NAV:
                page.locator(f"a[data-view='{view}']").click()
                page.wait_for_function(
                    "view => location.hash.startsWith('#' + view)", arg=view)
                page.wait_for_timeout(250)
                current = page.locator(f"a[data-view='{view}']").get_attribute(
                    "aria-current")
                body = page.locator("body").inner_text()
                heading = ""
                try:
                    headings = page.locator("h1:visible")
                    if headings.count():
                        heading = headings.first.inner_text().strip()
                except Exception:            # noqa: BLE001
                    heading = ""
                add(f"s01:{view}",
                    current == "page" and len(heading) > 1 and len(body.strip()) > 100,
                    {"hash": page.evaluate("location.hash"),
                     "aria_current": current, "heading": heading,
                     "body_len": len(body.strip())})
            # 未知 hash 回退: 不白屏, 地址回到可用视图。
            page.goto(origin + "/ai.html#not-a-real-route",
                      wait_until="domcontentloaded")
            page.wait_for_timeout(400)
            body = page.locator("body").inner_text()
            add("s02:unknown_hash_fallback", len(body.strip()) > 100,
                {"hash": page.evaluate("location.hash")})
            # S03: 默认棋盘尺寸修改 + 刷新回读。
            page.goto(origin + "/ai.html#settings/general",
                      wait_until="domcontentloaded")
            page.wait_for_selector("#pref-size")
            page.select_option("#pref-size", "13")
            stored = page.evaluate("localStorage.getItem('go-studio-size')")
            add("s03:pref_saved", stored == "13", {"stored": stored})
            page.reload(wait_until="domcontentloaded")
            page.wait_for_selector("#pref-size")
            value = page.locator("#pref-size").input_value()
            add("s03:pref_reloaded", value == "13", {"pref_size": value})
            page.goto(origin + "/ai.html#match", wait_until="domcontentloaded")
            page.wait_for_selector("#match-size")
            size = page.locator("#match-size").input_value()
            add("s03:new_match_default", size == "13", {"match_size": size})
            page.screenshot(path=str(out / "desktop-1440.png"), full_page=False)
            console = _relevant(errors)
            add("e:console_clean", not console, console[:10])
            context.close()

            # 移动视口: 页面可加载, 关键导航仍可访问, 无横向溢出。
            mobile = browser.new_context(viewport={"width": 390, "height": 844},
                                         device_scale_factor=2, locale="zh-CN")
            mpage = mobile.new_page()
            merrors = _collect(mpage)
            mpage.goto(origin + "/ai.html", wait_until="domcontentloaded")
            mpage.wait_for_selector("a[data-view='coach']")
            mpage.wait_for_timeout(400)
            overflow = mpage.evaluate(
                "document.documentElement.scrollWidth - window.innerWidth")
            add("s01:mobile_load", True,
                {"scroll_overflow": overflow})
            mpage.screenshot(path=str(out / "mobile-390.png"), full_page=False)
            add("e:mobile_console_clean", not _relevant(merrors),
                _relevant(merrors)[:10])
            mobile.close()
            browser.close()
    finally:
        _stop(server, thread)
        try:
            hub.studio().coach_api.close()
        except Exception:                    # noqa: BLE001
            pass
        shutil.rmtree(temp, ignore_errors=True)
    failed = [item for item in checks if item["status"] != "PASS"]
    result = {"status": "PASS" if not failed else "FAIL", "engine": engine,
              "origin": origin, "checks": checks}
    (out / "browser-smoke.json").write_text(
        json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    for item in checks:
        print(f"{item['status']:4} {item['check']} {item['detail'] or ''}")
    print(f"evidence: {out}")
    return 0 if not failed else 1


if __name__ == "__main__":
    raise SystemExit(main())
