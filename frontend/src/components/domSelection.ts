/** Block 内文本选区 → 字符偏移。

浏览器 Selection 使用 DOM 节点偏移，不等于 Block 字符偏移。
本模块只做一件事：把同一 Block 内的 Range 映射为 [start, end) 字符区间，
并用 Block 纯文本切片自检。跨 Block 选择返回 null，由上层提示用户按段落提问。

DEVELOPMENT_SPEC 第 15.3、15.4 节。
 */

export interface BlockSelection {
  start: number;
  end: number;
  text: string;
}

function lengthBefore(block: HTMLElement, container: Node, offset: number): number {
  const range = document.createRange();
  range.setStart(block, 0);
  range.setEnd(container, offset);
  return range.toString().length;
}

function nodeWithin(block: HTMLElement, node: Node | null): boolean {
  return node !== null && block.contains(node);
}

/**
 * 计算选区在 Block 内的字符偏移。
 * 反向选择（从后往前拖）也得到同一 [start, end)。
 */
export function getBlockSelection(block: HTMLElement): BlockSelection | null {
  const selection = window.getSelection();
  if (!selection || selection.rangeCount === 0 || selection.isCollapsed) {
    return null;
  }

  const range = selection.getRangeAt(0);
  if (!nodeWithin(block, range.startContainer) || !nodeWithin(block, range.endContainer)) {
    return null;
  }

  const start = lengthBefore(block, range.startContainer, range.startOffset);
  const end = lengthBefore(block, range.endContainer, range.endOffset);
  if (start >= end) {
    return null;
  }

  const text = block.textContent ?? "";
  const slice = text.slice(start, end);
  // 自检：Block 纯文本切片必须与 Range 选中的文本一致；不一致说明偏移不可信。
  if (slice !== range.toString()) {
    return null;
  }

  return { start, end, text: slice };
}

/** 服务端仍需重新校验偏移；前端只负责生成候选选区。 */
export function sameBlockOnly(block: HTMLElement): boolean {
  return getBlockSelection(block) !== null;
}
