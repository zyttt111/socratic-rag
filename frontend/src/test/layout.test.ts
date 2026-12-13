import { readFileSync } from "node:fs";
import { resolve } from "node:path";

import { describe, expect, it } from "vitest";

/** 读取源码而不是 CSS 模块产物：布局守卫要对着真实声明断言。 */
const styles = readFileSync(resolve(process.cwd(), "src/styles.css"), "utf-8");

/** 阅读页三栏独立滚动（spec 15.3）的布局守卫。
 *
 * jsdom 不做布局，靠"跑起来量 DOM"无法在单测里覆盖；
 * 这里把关键样式写成断言，防止后续改动退回"整页滚动"。
 */
function block(selector: string): string {
  const start = styles.indexOf(`${selector} {`);
  expect(start, `缺少样式块 ${selector}`).toBeGreaterThanOrEqual(0);
  return styles.slice(start, styles.indexOf("}", start));
}

describe("阅读页滚动布局", () => {
  it("应用外壳锁定视口高度，整页不再滚动", () => {
    const app = block(".app");
    expect(app).toContain("height: 100vh");
    expect(app).toContain("height: 100dvh");
    expect(app).toContain("overflow: hidden");
    // 回归守卫：曾经这里是 min-height: 100%，会把三栏撑出视口
    expect(app).not.toContain("min-height: 100%");
  });

  it("主区域不滚动，交给各栏自己的滚动容器", () => {
    expect(block(".app-main")).toContain("overflow: hidden");
  });

  it("书库页在自身容器内滚动（高度锁在 .app-main 内）", () => {
    const library = block(".library");
    expect(library).toContain("overflow-y: auto");
    expect(library).toContain("min-height: 0");
  });

  it("正文、目录与侧栏各自滚动，并把滚动链止在容器内", () => {
    expect(block(".reader-content")).toContain("overscroll-behavior: contain");
    const toc = styles.slice(
      styles.indexOf(".reader-toc,\n.reader-side {"),
    );
    expect(toc.slice(0, toc.indexOf("}"))).toContain("overflow-y: auto");
    expect(toc.slice(0, toc.indexOf("}"))).toContain("overscroll-behavior: contain");
  });

  it("移动端堆叠布局用固定行高，避免把三块挤在 100vh 里", () => {
    expect(styles).toContain("grid-template-rows: minmax(0, 1fr) minmax(0, 45vh)");
    expect(styles).toContain("grid-template-rows: minmax(0, 30vh) minmax(0, 1fr) minmax(0, 45vh)");
  });
});
