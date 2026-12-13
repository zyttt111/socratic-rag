import { afterEach, describe, expect, it } from "vitest";

import { makeToc } from "../../test/fixtures";
import {
  flattenLeaves,
  initialPlan,
  parseUrlTarget,
  siblingLeaf,
  targetToSearch,
  topmostBlockId,
} from "./readerController";

afterEach(() => {
  document.body.innerHTML = "";
});

describe("目录与定位", () => {
  it("flattens leaves in order and carries the title path", () => {
    const leaves = flattenLeaves(makeToc());
    expect(leaves.map((leaf) => leaf.sectionId)).toEqual(["s1", "s2"]);
    expect(leaves[1].path).toEqual(["第二编", "第二章"]);
  });

  it("parses an explicit target from the URL and ignores malformed ranges", () => {
    expect(parseUrlTarget(new URLSearchParams("section=s2&block=b3&start=2&end=9"))).toEqual({
      sectionId: "s2",
      blockId: "b3",
      start: 2,
      end: 9,
    });
    expect(parseUrlTarget(new URLSearchParams("section=s2&block=b3&start=2"))).toEqual({
      sectionId: "s2",
      blockId: "b3",
    });
    expect(parseUrlTarget(new URLSearchParams("block=b3"))).toBeNull();
    expect(targetToSearch({ sectionId: "s2", blockId: "b3", start: 2, end: 9 })).toBe(
      "?section=s2&block=b3&start=2&end=9",
    );
  });

  it("restores in order: explicit anchor, saved position, URL section, first chapter", () => {
    const leaves = flattenLeaves(makeToc());
    // 带 block 的 URL 是显式 Anchor，优先于保存位置
    expect(
      initialPlan(
        { sectionId: "s2", blockId: "b-explicit" },
        { status: "ok", position: positionOf("s1") },
        leaves,
      ),
    ).toEqual({ kind: "jump", target: { sectionId: "s2", blockId: "b-explicit" } });
    // 刷新时 URL 只带当前章节（阅读器自己写的 ?section=），必须让位给保存位置
    expect(initialPlan({ sectionId: "s2" }, { status: "ok", position: positionOf("s1", 1, 4) }, leaves))
      .toEqual({
        kind: "jump",
        target: { sectionId: "s1", blockId: "b-s1", start: 1, end: 4 },
      });
    expect(initialPlan({ sectionId: "s2" }, { status: "none" }, leaves)).toEqual({
      kind: "jump",
      target: { sectionId: "s2" },
    });
    expect(initialPlan(null, { status: "ok", position: positionOf("s2", 3, 8) }, leaves)).toEqual({
      kind: "jump",
      target: { sectionId: "s2", blockId: "b-s2", start: 3, end: 8 },
    });
    expect(initialPlan(null, { status: "none" }, leaves)).toEqual({
      kind: "first",
      leaf: leaves[0],
    });
    expect(initialPlan(null, { status: "none" }, [])).toEqual({ kind: "empty" });
  });

  it("reports a stale position instead of silently falling back", () => {
    expect(initialPlan(null, { status: "stale" }, flattenLeaves(makeToc()))).toEqual({
      kind: "stale",
    });
  });

  it("finds the previous and next chapter", () => {
    const leaves = flattenLeaves(makeToc());
    expect(siblingLeaf(leaves, "s1", 1)?.sectionId).toBe("s2");
    expect(siblingLeaf(leaves, "s1", -1)).toBeNull();
    expect(siblingLeaf(leaves, "s2", 1)).toBeNull();
  });
});

function positionOf(sectionId: string, start: number | null = null, end: number | null = null) {
  return {
    document_id: "doc1",
    section_id: sectionId,
    block_id: `b-${sectionId}`,
    selection_start: start,
    selection_end: end,
    pinned: false,
    updated_at: null,
    block_text: null,
  };
}

describe("topmostBlockId", () => {
  it("returns the first block whose bottom is below the viewport top", () => {
    const scroller = document.createElement("div");
    const first = document.createElement("p");
    const second = document.createElement("p");
    first.dataset.blockId = "b1";
    second.dataset.blockId = "b2";
    scroller.append(first, second);
    document.body.append(scroller);

    scroller.getBoundingClientRect = () => ({ top: 100 }) as DOMRect;
    first.getBoundingClientRect = () => ({ top: 10, bottom: 90 }) as DOMRect;
    second.getBoundingClientRect = () => ({ top: 95, bottom: 200 }) as DOMRect;

    expect(topmostBlockId(scroller)).toBe("b2");
  });

  it("falls back to the last block when nothing is visible and to null when empty", () => {
    const scroller = document.createElement("div");
    expect(topmostBlockId(scroller)).toBeNull();
    const only = document.createElement("p");
    only.dataset.blockId = "b9";
    scroller.append(only);
    scroller.getBoundingClientRect = () => ({ top: 500 }) as DOMRect;
    only.getBoundingClientRect = () => ({ top: 0, bottom: 10 }) as DOMRect;
    expect(topmostBlockId(scroller)).toBe("b9");
  });
});
