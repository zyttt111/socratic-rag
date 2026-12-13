/** 按字符偏移在 Block 内定位 Range，并用 CSS Custom Highlight API 高亮。

 * 高亮不包裹 `<span>`、不改写文本节点，否则 domSelection 的自检会失败（spec 15.4）。
 * 浏览器不支持 Highlight API 时由调用方退化为整段样式高亮。
 */

const HIGHLIGHT_NAME = "reader-highlight";

interface HighlightRegistry {
  highlights?: Map<string, unknown>;
}

function highlightRegistry(): HighlightRegistry | null {
  const css = (globalThis as { CSS?: HighlightRegistry }).CSS;
  return css && typeof css === "object" ? css : null;
}

function highlightConstructor(): (new (...ranges: Range[]) => unknown) | null {
  const ctor = (globalThis as { Highlight?: unknown }).Highlight;
  return typeof ctor === "function" ? (ctor as new (...ranges: Range[]) => unknown) : null;
}

export function rangeForOffsets(block: HTMLElement, start: number, end: number): Range | null {
  const walker = document.createTreeWalker(block, NodeFilter.SHOW_TEXT);
  let offset = 0;
  let startNode: Node | null = null;
  let startOffset = 0;
  let endNode: Node | null = null;
  let endOffset = 0;

  for (let node = walker.nextNode(); node; node = walker.nextNode()) {
    const length = node.textContent?.length ?? 0;
    if (startNode === null && start <= offset + length) {
      startNode = node;
      startOffset = start - offset;
    }
    if (end <= offset + length) {
      endNode = node;
      endOffset = end - offset;
      break;
    }
    offset += length;
  }

  if (!startNode || !endNode) {
    return null;
  }
  const range = document.createRange();
  range.setStart(startNode, startOffset);
  range.setEnd(endNode, endOffset);
  return range;
}

/** 返回 false 表示浏览器不支持，调用方需要用整段样式兜底。 */
export function applyRangeHighlight(range: Range): boolean {
  const registry = highlightRegistry();
  const ctor = highlightConstructor();
  if (!registry?.highlights || !ctor) {
    return false;
  }
  registry.highlights.set(HIGHLIGHT_NAME, new ctor(range));
  return true;
}

export function clearRangeHighlight(): void {
  highlightRegistry()?.highlights?.delete(HIGHLIGHT_NAME);
}
