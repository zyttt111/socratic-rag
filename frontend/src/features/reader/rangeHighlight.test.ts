import { afterEach, describe, expect, it } from "vitest";

import { applyRangeHighlight, rangeForOffsets } from "./rangeHighlight";

afterEach(() => {
  document.body.innerHTML = "";
});

function makeBlock(...spans: string[]): HTMLElement {
  const block = document.createElement("p");
  block.dataset.blockId = "b1";
  for (const text of spans) {
    const em = document.createElement("em");
    em.textContent = text;
    block.append(em);
  }
  document.body.append(block);
  return block;
}

describe("rangeForOffsets", () => {
  it("maps character offsets onto a Range across several text nodes", () => {
    const block = makeBlock("先验的", "唯心论", "体系");
    const range = rangeForOffsets(block, 2, 6);
    expect(range).not.toBeNull();
    expect(range?.toString()).toBe("的唯心论");
  });

  it("returns null when the offsets exceed the block text", () => {
    const block = makeBlock("短文本");
    expect(rangeForOffsets(block, 0, 100)).toBeNull();
  });
});

describe("applyRangeHighlight", () => {
  it("returns false when CSS Custom Highlight API is unavailable", () => {
    const block = makeBlock("一段话");
    const range = rangeForOffsets(block, 0, 3);
    expect(range).not.toBeNull();
    expect(applyRangeHighlight(range as Range)).toBe(false);
  });

  it("uses the registry when the browser supports it", () => {
    const block = makeBlock("一段话");
    const range = rangeForOffsets(block, 0, 3);
    const highlights = new Map<string, unknown>();
    const registry = { highlights };
    (globalThis as { CSS?: unknown }).CSS = registry;
    (globalThis as { Highlight?: unknown }).Highlight = class {
      constructor(public ranges: Range[]) {}
    };
    try {
      expect(applyRangeHighlight(range as Range)).toBe(true);
      expect(highlights.has("reader-highlight")).toBe(true);
    } finally {
      delete (globalThis as { CSS?: unknown }).CSS;
      delete (globalThis as { Highlight?: unknown }).Highlight;
    }
  });
});
