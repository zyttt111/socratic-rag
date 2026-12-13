"""浏览器端 Gate A 验收：真实 uvicorn + dist 前端 + Headless Chromium。

覆盖 spec 19.3 的人工路径中 jsdom 测不到的部分：

    书库网格（按作者分区、封面加载）→ 打开书 → 目录与正文 →
    滚动后位置保存 → 刷新恢复到同一 Block → 整页不滚、正文区独立滚动。

用法（服务需已在运行，且 frontend/dist 已构建）：

    uv run --with playwright python scripts/gate_a_browser.py \
        --base-url http://127.0.0.1:8765

Chromium 由 `playwright install chromium` 提供；找不到或启动失败时明确报错，
不会打印“通过”。本脚本只做验收，不进入 CI，也不修改应用代码。
"""

import argparse
import sys

import httpx

SELECTORS = {
    "card": ".shelf-card",
    "author_section": ".shelf-group",
    "cover": ".cover-image",
    "block": "[data-block-id]",
    "content": ".reader-content",
}


def _fail(message: str) -> int:
    print(f"FAIL: {message}", file=sys.stderr)
    return 1


def _position(http: httpx.Client, document_id: str) -> dict | None:
    response = http.get(f"/api/v1/documents/{document_id}/position")
    return response.json() if response.status_code == 200 else None


def _longest_chapter(http: httpx.Client) -> tuple[str, str, int]:
    """选正文最长的章节：短章节可能一屏读完，无法验证“滚动后保存、刷新恢复”。"""
    documents = http.get("/api/v1/documents").json()["items"]
    best = ("", "", 0)
    for document in documents:
        if document["status"] != "ready":
            continue
        toc = http.get(f"/api/v1/documents/{document['id']}/toc").json()

        def leaves(nodes: list[dict]) -> list[str]:
            found: list[str] = []
            for node in nodes:
                found.extend(leaves(node["children"]))
                if not node["children"] and node["section_id"]:
                    found.append(node["section_id"])
            return found

        for section_id in leaves(toc["nodes"]):
            blocks = http.get(
                f"/api/v1/documents/{document['id']}/sections/{section_id}/blocks",
                params={"limit": 200},
            ).json()["items"]
            chars = sum(len(block["text"]) for block in blocks)
            if chars > best[2]:
                best = (document["id"], section_id, chars)
    return best


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base-url", default="http://127.0.0.1:8000")
    parser.add_argument(
        "--channel",
        default="chrome",
        help="Playwright 浏览器通道：默认用系统 Google Chrome；传空串则用已下载的 Chromium",
    )
    args = parser.parse_args(argv)

    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        return _fail(
            "未安装 playwright。执行：uv run --with playwright python scripts/gate_a_browser.py"
        )

    checkpoints: list[str] = []
    with sync_playwright() as playwright:
        try:
            browser = playwright.chromium.launch(
                channel=args.channel or None,
            )
        except Exception as exc:  # noqa: BLE001 - 仅用于给出可操作的报错
            return _fail(
                f"浏览器启动失败：{exc}；"
                "可安装系统 Chrome，或运行 playwright install chromium 后加 --channel ''"
            )
        page = browser.new_page(viewport={"width": 1440, "height": 560})
        http = httpx.Client(base_url=args.base_url, timeout=10)

        page.goto(f"{args.base_url}/library", wait_until="networkidle")
        page.wait_for_selector(SELECTORS["card"], timeout=15000)
        cards = page.locator(SELECTORS["card"])
        if cards.count() < 2:
            return _fail(f"书架卡片不足：{cards.count()}（需要两本已导入的书）")
        checkpoints.append(f"书架卡片 {cards.count()} 张")

        author_sections = page.locator(SELECTORS["author_section"])
        if author_sections.count() < 1:
            return _fail("书架没有作者分区")
        checkpoints.append(f"作者分区 {author_sections.count()} 个")

        covers = page.locator(SELECTORS["cover"])
        if covers.count() == 0:
            return _fail("书架没有封面图（两本 fixture 都应带封面）")
        loaded = page.evaluate(
            "() => Array.from(document.querySelectorAll('.cover-image'))"
            ".map(img => img.complete && img.naturalWidth > 0)"
        )
        if not all(loaded):
            return _fail(f"封面未全部加载：{loaded}")
        checkpoints.append(f"封面加载 {sum(loaded)}/{len(loaded)}")

        # 选正文最长的章节，保证“滚动→保存→刷新恢复”真的可验证
        document_id, section_id, chars = _longest_chapter(http)
        if not document_id or not section_id:
            return _fail("书库里没有可读章节")
        checkpoints.append(f"选中最长章节 section={section_id}（{chars} 字）")

        page.goto(
            f"{args.base_url}/read/{document_id}?section={section_id}",
            wait_until="networkidle",
        )
        page.wait_for_selector(SELECTORS["block"], timeout=15000)
        block_count = page.locator(SELECTORS["block"]).count()
        if block_count == 0:
            return _fail("正文没有 Block")
        checkpoints.append(f"正文 Block {block_count} 个，均带 data-block-id")

        # 整页锁定视口；正文区独立滚动
        metrics = page.evaluate(
            """() => {
                const content = document.querySelector('.reader-content');
                return {
                    pageY: window.scrollY,
                    docHeight: document.documentElement.scrollHeight,
                    winHeight: window.innerHeight,
                    contentMax: content ? content.scrollHeight - content.clientHeight : null,
                };
            }"""
        )
        if metrics["pageY"] != 0 or metrics["docHeight"] > metrics["winHeight"]:
            return _fail(f"整页发生滚动：{metrics}")
        if not metrics["contentMax"]:
            return _fail(f"正文区不可滚动：{metrics}")
        checkpoints.append(f"整页不滚，正文区可滚（max={metrics['contentMax']}px）")

        first_block = page.evaluate(
            """() => {
                const content = document.querySelector('.reader-content');
                return Array.from(content.querySelectorAll('[data-block-id]'))
                    .map(el => el.getAttribute('data-block-id'))[0];
            }"""
        )

        # 在正文区滚轮并等防抖保存（≥1s），后端必须记录位置
        content_box = page.locator(SELECTORS["content"]).bounding_box()
        if not content_box:
            return _fail("拿不到正文区位置")
        page.mouse.move(
            content_box["x"] + content_box["width"] / 2,
            content_box["y"] + content_box["height"] / 2,
        )
        page.mouse.wheel(0, metrics["contentMax"] + 200)
        page.wait_for_timeout(1500)
        saved = _position(http, document_id)
        if not saved or not saved.get("block_id"):
            return _fail("滚动后后端没有保存位置")
        if saved["block_id"] == first_block:
            return _fail(f"滚到底后仍保存第一个 Block（{first_block}），未能验证滚动保存")
        visible_now = page.evaluate(
            """(id) => {
                const el = document.querySelector(`[data-block-id="${id}"]`);
                if (!el) return null;
                const r = el.getBoundingClientRect();
                return {top: r.top, bottom: r.bottom};
            }""",
            saved["block_id"],
        )
        if not visible_now:
            return _fail(f"保存的 Block {saved['block_id']} 不在当前章节")
        checkpoints.append(
            f"滚动后保存 block={saved['block_id']}（屏内 {visible_now['top']:.0f}–{visible_now['bottom']:.0f}px）"
        )

        # 刷新：恢复到同一 Block，并落在视口内
        page.reload(wait_until="networkidle")
        page.wait_for_selector(SELECTORS["block"], timeout=15000)
        page.wait_for_function(
            """(id) => {
                const content = document.querySelector('.reader-content');
                const el = document.querySelector(`[data-block-id="${id}"]`);
                if (!content || !el) return false;
                const r = el.getBoundingClientRect();
                return content.scrollTop > 0 && r.top >= 0 && r.bottom > 0;
            }""",
            arg=saved["block_id"],
            timeout=10000,
        )
        restored = page.evaluate(
            """(id) => {
                const content = document.querySelector('.reader-content');
                const el = document.querySelector(`[data-block-id="${id}"]`);
                const r = el.getBoundingClientRect();
                return {scrollTop: content.scrollTop, top: r.top};
            }""",
            saved["block_id"],
        )
        if restored["scrollTop"] <= 0:
            return _fail(f"刷新后回到章节顶部，没有恢复保存的段落：{restored}")
        checkpoints.append(
            f"刷新后恢复到 block={saved['block_id']}（scrollTop={restored['scrollTop']}）"
        )
        browser.close()

    print("Gate A 浏览器验收通过：")
    for line in checkpoints:
        print(f"  ok  {line}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
