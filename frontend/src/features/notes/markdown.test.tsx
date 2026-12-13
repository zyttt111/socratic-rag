import { render } from "@testing-library/react";
import { describe, expect, it } from "vitest";

import { Markdown, parseMarkdown } from "./markdown";

describe("Markdown", () => {
  it("parses headings, quotes, lists and paragraphs", () => {
    expect(parseMarkdown("# 标题\n> 引文一\n> 引文二\n\n- 甲\n- 乙\n\n1. 一\n\n段落")).toEqual([
      { kind: "heading", level: 1, text: "标题" },
      { kind: "quote", text: "引文一\n引文二" },
      { kind: "list", ordered: false, items: ["甲", "乙"] },
      { kind: "list", ordered: true, items: ["一"] },
      { kind: "para", text: "段落" },
    ]);
  });

  it("renders inline emphasis and code", () => {
    const { container } = render(<Markdown text={"**重点** 与 `code` 与 *强调*"} />);
    expect(container.querySelector("strong")?.textContent).toBe("重点");
    expect(container.querySelector("code")?.textContent).toBe("code");
    expect(container.querySelector("em")?.textContent).toBe("强调");
  });

  it("never injects raw HTML from note text", () => {
    const { container } = render(<Markdown text={'<img src=x onerror="alert(1)"><script>1</script>'} />);
    expect(container.querySelector("img")).toBeNull();
    expect(container.querySelector("script")).toBeNull();
    expect(container.textContent).toContain("<script>1</script>");
  });

  it("switches list kinds and ends a list before a paragraph", () => {
    expect(parseMarkdown("- a\n1. b\nc")).toEqual([
      { kind: "list", ordered: false, items: ["a"] },
      { kind: "list", ordered: true, items: ["b"] },
      { kind: "para", text: "c" },
    ]);
  });
});
