import { getBlockSelection } from "./domSelection";

function selectText(block: HTMLElement, start: number, end: number, backwards = false): void {
  const text = block.firstChild;
  if (!text) throw new Error("block has no text node");
  const range = document.createRange();
  if (backwards) {
    range.setStart(text, end);
    range.setEnd(text, start);
  } else {
    range.setStart(text, start);
    range.setEnd(text, end);
  }
  const selection = window.getSelection();
  selection?.removeAllRanges();
  selection?.addRange(range);
}

function makeBlock(html: string): HTMLElement {
  const block = document.createElement("div");
  block.innerHTML = html;
  document.body.appendChild(block);
  return block;
}

afterEach(() => {
  document.body.innerHTML = "";
  window.getSelection()?.removeAllRanges();
});

test("single text node selection maps to character offsets", () => {
  const block = makeBlock("先验唯心论体系");
  selectText(block, 2, 4);
  const sel = getBlockSelection(block);
  expect(sel).not.toBeNull();
  expect(sel).toMatchObject({ start: 2, end: 4, text: "唯心" });
});

test("selection across multiple text nodes is concatenated", () => {
  // textContent = "第一段第二段"；两个独立文本节点，中间无 <br> 贡献字符
  const block = makeBlock("第一段<span>第二段</span>");
  const first = block.firstChild as Text;
  const second = (block.lastChild as HTMLElement).firstChild as Text;
  const range = document.createRange();
  range.setStart(first, 2);
  range.setEnd(second, 1);
  const selection = window.getSelection();
  selection?.removeAllRanges();
  selection?.addRange(range);
  const sel = getBlockSelection(block);
  expect(sel).not.toBeNull();
  expect(sel?.start).toBe(2);
  expect(sel?.end).toBe(4);
  expect(sel?.text).toBe("段第");
});

test("backwards selection yields the same forward interval", () => {
  // 真实的反向拖选：base=head 在右，extent 在左；Range 本身仍是有序的
  const block = makeBlock("先验唯心论体系");
  const text = block.firstChild as Text;
  const selection = window.getSelection()!;
  selection.removeAllRanges();
  selection.setBaseAndExtent(text, 5, text, 2);
  const sel = getBlockSelection(block);
  expect(sel).toMatchObject({ start: 2, end: 5, text: "唯心论" });
});

test("collapsed caret returns null", () => {
  const block = makeBlock("先验");
  selectText(block, 1, 1);
  expect(getBlockSelection(block)).toBeNull();
});

test("selection crossing block boundary returns null", () => {
  const a = makeBlock("第一段");
  const b = makeBlock("第二段");
  const range = document.createRange();
  range.setStart(a.firstChild as Node, 1);
  range.setEnd(b.firstChild as Node, 2);
  const selection = window.getSelection();
  selection?.removeAllRanges();
  selection?.addRange(range);
  expect(getBlockSelection(a)).toBeNull();
});

test("newline characters are counted as offsets", () => {
  const block = makeBlock("第一行\n第二行");
  selectText(block, 4, 6);
  const sel = getBlockSelection(block);
  expect(sel).toMatchObject({ start: 4, end: 6, text: "第二" });
});
