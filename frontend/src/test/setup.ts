import { afterEach, vi } from "vitest";

afterEach(() => {
  document.body.innerHTML = "";
  window.getSelection()?.removeAllRanges();
  vi.restoreAllMocks();
});

// jsdom 没有布局，也没有 CSS Custom Highlight API；阅读器对两者都有降级路径。
if (!Element.prototype.scrollIntoView) {
  Element.prototype.scrollIntoView = vi.fn();
}

export {};
