import { useCallback, useEffect, useRef, useState } from "react";
import { Link, useParams, useSearchParams } from "react-router-dom";

import { ApiError, api, errorText } from "../../api/client";
import {
  useDocumentDetail,
  useReadingPosition,
  useSectionBlocks,
  useToc,
} from "../../api/queries";
import type { Block } from "../../api/types";
import { getBlockSelection } from "../../components/domSelection";
import { NotesPanel } from "../notes/NotesPanel";
import { SelectionToolbar } from "../notes/SelectionToolbar";
import { StudyPanel } from "../study/StudyPanel";
import {
  flattenLeaves,
  initialPlan,
  outcomeForSelection,
  parseUrlTarget,
  siblingLeaf,
  targetToSearch,
} from "./readerController";
import { applyRangeHighlight, clearRangeHighlight, rangeForOffsets } from "./rangeHighlight";
import { resetReaderStore, useReaderStore } from "./readerStore";
import type { JumpTarget } from "./readerStore";
import { TocTree } from "./TocTree";
import { usePositionSaver } from "./usePositionSaver";

const ROLE_LABELS: Record<string, string> = {
  translator_note: "译注",
  secondary_interpretation: "研究注释",
  ai_interpretation: "AI 解释",
  learner_note: "我的笔记",
};

const LINK_LABELS: Record<string, string> = {
  footnote_ref: "注释",
  footnote_backref: "回到正文",
  reference: "引用",
};

function findBlockElement(scroller: HTMLElement, blockId: string): HTMLElement | null {
  return (
    Array.from(scroller.querySelectorAll<HTMLElement>("[data-block-id]")).find(
      (element) => element.dataset.blockId === blockId,
    ) ?? null
  );
}

function BlockView({
  block,
  highlighted,
  onBlockClick,
  onLinkClick,
}: {
  block: Block;
  highlighted: boolean;
  onBlockClick: (block: Block) => void;
  onLinkClick: (blockId: string) => void;
}) {
  const roleLabel = ROLE_LABELS[block.source_role];
  // 正文元素内只有纯文本：链接按钮放在兄弟节点，避免污染 textContent 破坏选区自检
  const Tag = block.block_type === "heading" ? "h3" : "p";
  const links = block.links.filter((link) => link.target_block_id);
  return (
    <div className={`block-wrap role-${block.source_role}`}>
      <Tag
        data-block-id={block.id}
        data-section-id={block.section_id}
        className={`book-block type-${block.block_type} ${highlighted ? "is-highlighted" : ""}`}
        onClick={() => onBlockClick(block)}
        title="点击设为当前段落"
      >
        {block.text}
      </Tag>
      {roleLabel ? <span className="role-badge">{roleLabel}</span> : null}
      {links.map((link) => (
        <button
          key={`${link.link_type}:${link.target_block_id}`}
          type="button"
          className="block-link"
          aria-label={`跳转到${LINK_LABELS[link.link_type] ?? "引用"}`}
          onClick={() => onLinkClick(link.target_block_id)}
        >
          〔{LINK_LABELS[link.link_type] ?? "引用"}〕
        </button>
      ))}
    </div>
  );
}

export default function ReaderPage() {
  const { documentId = "" } = useParams();
  const [searchParams, setSearchParams] = useSearchParams();
  const [staleNotice, setStaleNotice] = useState(false);
  const [jumpError, setJumpError] = useState<string | null>(null);
  const [noContent, setNoContent] = useState(false);
  const initialized = useRef(false);
  const scrollerRef = useRef<HTMLDivElement>(null);

  const documentQuery = useDocumentDetail(documentId);
  const tocQuery = useToc(documentId);
  const positionQuery = useReadingPosition(documentId, documentQuery.isSuccess);

  const sectionId = useReaderStore((state) => state.sectionId);
  const sectionSource = useReaderStore((state) => state.sectionSource);
  const anchor = useReaderStore((state) => state.anchor);
  const selection = useReaderStore((state) => state.selection);
  const crossBlockSelection = useReaderStore((state) => state.crossBlockSelection);
  const pendingJump = useReaderStore((state) => state.pendingJump);
  const highlight = useReaderStore((state) => state.highlight);
  const highlightPrecise = useReaderStore((state) => state.highlightPrecise);
  const tab = useReaderStore((state) => state.tab);
  const store = useReaderStore;

  const blocksQuery = useSectionBlocks(documentId, sectionId);
  const blocks = blocksQuery.data?.blocks ?? [];

  const { save } = usePositionSaver(scrollerRef, documentId, Boolean(sectionId) && !staleNotice);

  const leaves = useCallback(
    () => flattenLeaves(tocQuery.data?.nodes ?? []),
    [tocQuery.data],
  );

  // 打开书：显式目标 → 最近位置 → 第一章（spec 7.8）
  useEffect(() => {
    if (initialized.current || !documentId) {
      return;
    }
    if (!tocQuery.data || positionQuery.isPending) {
      return;
    }
    initialized.current = true;
    if (positionQuery.isError) {
      setJumpError(`无法读取上次阅读位置：${errorText(positionQuery.error)}`);
    }
    const plan = initialPlan(
      parseUrlTarget(searchParams),
      positionQuery.data ?? { status: "none" },
      leaves(),
    );
    if (plan.kind === "stale") {
      setStaleNotice(true);
      return;
    }
    if (plan.kind === "jump") {
      store.getState().setSection(plan.target.sectionId, "navigation");
      if (plan.target.blockId) {
        store.getState().requestJump(plan.target);
      }
      return;
    }
    if (plan.kind === "first") {
      store.getState().setSection(plan.leaf.sectionId, "fallback");
    }
  }, [documentId, tocQuery.data, positionQuery.isPending, positionQuery.data, positionQuery.isError, positionQuery.error, leaves, searchParams, store]);

  // URL 只记录当前章节，刷新或分享链接可回到同一章
  useEffect(() => {
    if (!initialized.current || !sectionId) {
      return;
    }
    if (searchParams.get("section") !== sectionId) {
      setSearchParams({ section: sectionId }, { replace: true });
    }
  }, [sectionId, searchParams, setSearchParams]);

  // 打开另一本书时不能沿用上一本的章节与锚点
  useEffect(() => {
    resetReaderStore();
  }, []);

  /** 统一的跳转入口：目录、笔记、注释链接、证据都走这里。 */
  const openTarget = useCallback(
    (target: JumpTarget) => {
      const state = store.getState();
      setStaleNotice(false);
      setJumpError(null);
      state.clearInteraction();
      clearRangeHighlight();
      state.setHighlight(null);
      state.setSection(target.sectionId, "navigation");
      setSearchParams(targetToSearch(target), { replace: true });
      if (target.blockId) {
        state.requestJump(target);
        return;
      }
      if (scrollerRef.current) {
        scrollerRef.current.scrollTop = 0;
      }
    },
    [setSearchParams, store],
  );

  const openBlock = useCallback(
    async (blockId: string, range?: { start: number; end: number }) => {
      try {
        const block = await api.get<Block>(`/blocks/${blockId}`);
        if (!block) {
          throw new Error("目标段落不存在。");
        }
        openTarget({
          sectionId: block.section_id,
          blockId,
          ...(range ? { start: range.start, end: range.end } : {}),
        });
      } catch (error) {
        setJumpError(`无法跳转到原文：${errorText(error)}`);
      }
    },
    [openTarget],
  );

  // 目标段落渲染出来之后再滚动与高亮；不在已加载的分页里则继续翻页
  useEffect(() => {
    const target = pendingJump;
    const targetBlockId = target?.blockId;
    if (!target || !sectionId || target.sectionId !== sectionId || !targetBlockId) {
      return;
    }
    const scroller = scrollerRef.current;
    if (!scroller || blocksQuery.isPending || blocksQuery.isFetchingNextPage) {
      return;
    }
    if (blocksQuery.error) {
      setJumpError(`无法加载目标章节：${errorText(blocksQuery.error)}`);
      store.getState().resolveJump();
      return;
    }
    const element = findBlockElement(scroller, targetBlockId);
    if (!element) {
      if (blocksQuery.hasNextPage) {
        void blocksQuery.fetchNextPage();
      } else {
        setJumpError("目标段落不在这一章里，原文可能已经变化。");
        store.getState().resolveJump();
      }
      return;
    }
    element.scrollIntoView?.({ block: "center" });
    if (target.start !== undefined && target.end !== undefined) {
      const range = rangeForOffsets(element, target.start, target.end);
      const precise = range !== null && applyRangeHighlight(range);
      store.getState().setHighlight({ blockId: targetBlockId, start: target.start, end: target.end }, precise);
    } else {
      store.getState().setHighlight({ blockId: targetBlockId, start: null, end: null }, false);
    }
    store.getState().setAnchor({
      blockId: targetBlockId,
      sectionId,
      start: target.start ?? null,
      end: target.end ?? null,
    });
    store.getState().resolveJump();
  }, [pendingJump, sectionId, blocksQuery, store]);

  // 自动回退到的章节如果没有正文，顺延到下一章
  useEffect(() => {
    if (sectionSource !== "fallback" || !sectionId || !blocksQuery.data) {
      return;
    }
    if (blocksQuery.hasNextPage || blocksQuery.isFetching || blocksQuery.data.blocks.length > 0) {
      return;
    }
    const next = siblingLeaf(leaves(), sectionId, 1);
    if (next) {
      store.getState().setSection(next.sectionId, "fallback");
    } else {
      setNoContent(true);
    }
  }, [sectionSource, sectionId, blocksQuery.data, blocksQuery.hasNextPage, blocksQuery.isFetching, leaves, store]);

  // 滚动接近底部时自动续读本章剩余段落
  useEffect(() => {
    const scroller = scrollerRef.current;
    if (!scroller || !sectionId) {
      return;
    }
    const onScroll = () => {
      const distance = scroller.scrollHeight - scroller.scrollTop - scroller.clientHeight;
      if (distance < 600 && blocksQuery.hasNextPage && !blocksQuery.isFetchingNextPage) {
        void blocksQuery.fetchNextPage();
      }
    };
    scroller.addEventListener("scroll", onScroll);
    return () => scroller.removeEventListener("scroll", onScroll);
  }, [sectionId, blocksQuery]);

  const handleBlockClick = useCallback(
    (block: Block) => {
      const state = store.getState();
      state.setHighlight(null);
      clearRangeHighlight();
      state.setSelection(null);
      state.setCrossBlockSelection(false);
      const next = { blockId: block.id, sectionId: block.section_id, start: null, end: null };
      state.setAnchor(next);
      save(next);
    },
    [save, store],
  );

  const handleSelectionEnd = useCallback(() => {
    const scroller = scrollerRef.current;
    if (!scroller) {
      return;
    }
    const state = store.getState();
    const outcome = outcomeForSelection(scroller, getBlockSelection);
    if (outcome.kind === "none") {
      if (state.selection || state.crossBlockSelection) {
        state.setSelection(null);
        state.setCrossBlockSelection(false);
      }
      return;
    }
    if (outcome.kind === "cross-block") {
      state.setSelection(null);
      state.setCrossBlockSelection(true);
      return;
    }
    const raw = outcome.selection;
    const block = blocks.find((item) => item.id === raw.blockId);
    const resolvedSection = block?.section_id ?? state.sectionId;
    if (!resolvedSection) {
      return;
    }
    const next = {
      blockId: raw.blockId,
      sectionId: resolvedSection,
      start: raw.start,
      end: raw.end,
    };
    state.setCrossBlockSelection(false);
    state.setSelection({ ...next, text: raw.text, top: raw.top, left: raw.left, width: raw.width });
    state.setAnchor(next);
    save(next);
  }, [blocks, save, store]);

  const startFromBeginning = useCallback(() => {
    const first = leaves()[0];
    if (first) {
      openTarget({ sectionId: first.sectionId });
    }
  }, [leaves, openTarget]);

  const goSibling = useCallback(
    (delta: -1 | 1) => {
      if (!sectionId) {
        return;
      }
      const next = siblingLeaf(leaves(), sectionId, delta);
      if (next) {
        openTarget({ sectionId: next.sectionId });
      }
    },
    [leaves, openTarget, sectionId],
  );

  const clearSelectionUi = useCallback(() => {
    window.getSelection()?.removeAllRanges();
    store.getState().setSelection(null);
    store.getState().setCrossBlockSelection(false);
  }, [store]);

  if (documentQuery.error) {
    const code = documentQuery.error instanceof ApiError ? documentQuery.error.code : "";
    return (
      <main className="reader reader-message">
        <h1>{code === "DOCUMENT_NOT_FOUND" ? "找不到这本书" : "无法打开这本书"}</h1>
        <p className="error" role="alert">
          {errorText(documentQuery.error)}
        </p>
        <Link className="button" to="/library">
          返回书库
        </Link>
      </main>
    );
  }

  const title = documentQuery.data?.work_title ?? "正在打开…";
  const activePath = (() => {
    const leaf = leaves().find((item) => item.sectionId === sectionId);
    return leaf?.path.join(" › ") ?? "";
  })();
  const sectionBlockIds = new Set<string>(blocks.map((block: Block) => block.id));

  return (
    <main className="reader">
      <header className="reader-header">
        <Link className="reader-back" to="/library">
          书库
        </Link>
        <div className="reader-heading">
          <span className="reader-title">{title}</span>
          {documentQuery.data?.author_name ? (
            <span className="reader-author">{documentQuery.data.author_name}</span>
          ) : null}
        </div>
        <div className="reader-nav">
          <button type="button" onClick={() => goSibling(-1)} disabled={!sectionId}>
            上一章
          </button>
          <button type="button" onClick={() => goSibling(1)} disabled={!sectionId}>
            下一章
          </button>
        </div>
      </header>

      <div className="reader-body">
        <aside className="reader-toc">
          {tocQuery.isPending ? <p className="muted">正在读取目录…</p> : null}
          {tocQuery.error ? (
            <p className="error" role="alert">
              无法读取目录：{errorText(tocQuery.error)}
            </p>
          ) : null}
          {tocQuery.data ? (
            <TocTree
              nodes={tocQuery.data.nodes}
              activeSectionId={sectionId}
              onSelect={(nextSection) => openTarget({ sectionId: nextSection })}
            />
          ) : null}
        </aside>

        <div className="reader-main">
          {staleNotice ? (
            <div className="banner banner-warn" role="alert">
              <p>上次保存的阅读位置已经失效，原文可能发生了变化。请重新定位。</p>
              <button type="button" className="button" onClick={startFromBeginning}>
                从第一章开始
              </button>
              <span className="muted">或从左侧目录选择章节。</span>
            </div>
          ) : null}
          {jumpError ? (
            <div className="banner banner-error" role="alert">
              {jumpError}
              <button type="button" onClick={() => setJumpError(null)}>
                关闭
              </button>
            </div>
          ) : null}
          {crossBlockSelection ? (
            <div className="banner banner-warn" role="status">
              目前只能在单个段落内选择文字。请清空选择后，在一段之内重新选择。
            </div>
          ) : null}
          {noContent ? (
            <p className="empty-state">这本书解析后没有可显示的正文。</p>
          ) : null}

          <div
            className="reader-content"
            ref={scrollerRef}
            data-testid="reader-content"
            onMouseUp={handleSelectionEnd}
            onKeyUp={handleSelectionEnd}
          >
            {sectionId === null && !staleNotice ? (
              <p className="muted">{tocQuery.isPending ? "正在打开书籍…" : "请从左侧目录选择章节。"}</p>
            ) : null}
            {sectionId ? (
              <>
                {blocksQuery.isPending ? <p className="muted">正在加载正文…</p> : null}
                {blocksQuery.error ? (
                  <p className="error" role="alert">
                    无法加载正文：{errorText(blocksQuery.error)}
                  </p>
                ) : null}
                {!blocksQuery.isPending && !blocksQuery.error && blocks.length === 0 ? (
                  <p className="empty-state">
                    {sectionSource === "fallback" ? "正在查找第一段正文…" : "这一章没有正文内容。"}
                  </p>
                ) : null}
                {blocksQuery.data && blocks.length > 0 ? (
                  <h2 className="section-title">{blocksQuery.data.sectionTitle}</h2>
                ) : null}
                {blocks.map((block) => (
                  <BlockView
                    key={block.id}
                    block={block}
                    highlighted={highlight?.blockId === block.id && !highlightPrecise}
                    onBlockClick={handleBlockClick}
                    onLinkClick={(blockId) => void openBlock(blockId)}
                  />
                ))}
                {blocksQuery.hasNextPage && !blocksQuery.isFetchingNextPage ? (
                  <button
                    type="button"
                    className="button load-more"
                    onClick={() => void blocksQuery.fetchNextPage()}
                  >
                    继续加载本章
                  </button>
                ) : null}
              </>
            ) : null}
          </div>

          <footer className="reader-statusbar">
            <span>{activePath || "未选择章节"}</span>
            {anchor ? <span>当前段落已设定</span> : <span className="muted">点击段落或选中文字可设定当前位置</span>}
          </footer>
        </div>

        {selection ? (
          <SelectionToolbar documentId={documentId} selection={selection} onDone={clearSelectionUi} />
        ) : null}

        <aside className="reader-side">
          <div className="side-tabs" role="tablist" aria-label="侧栏">
            <button
              type="button"
              role="tab"
              aria-selected={tab === "notes"}
              onClick={() => store.getState().setTab("notes")}
            >
              笔记
            </button>
            <button
              type="button"
              role="tab"
              aria-selected={tab === "study"}
              onClick={() => store.getState().setTab("study")}
            >
              会话
            </button>
            <button
              type="button"
              role="tab"
              aria-selected={tab === "memory"}
              onClick={() => store.getState().setTab("memory")}
            >
              记忆
            </button>
          </div>
          {tab === "notes" ? (
            <NotesPanel
              documentId={documentId}
              sectionId={sectionId}
              sectionBlockIds={sectionBlockIds}
              onOpenAnchor={(target) =>
                void openBlock(
                  target.blockId,
                  target.start !== undefined && target.end !== undefined
                    ? { start: target.start, end: target.end }
                    : undefined,
                )
              }
            />
          ) : null}
          {tab === "study" ? (
            <StudyPanel
              documentId={documentId}
              document={documentQuery.data}
              onOpenAnchor={(target) =>
                void openBlock(
                  target.blockId,
                  target.start !== undefined && target.end !== undefined
                    ? { start: target.start, end: target.end }
                    : undefined,
                )
              }
            />
          ) : null}
          {tab === "memory" ? (
            <p className="side-placeholder">
              长期记忆将在后续版本接入。AI 提出的记忆需要你确认后才会保存。
            </p>
          ) : null}
        </aside>
      </div>
    </main>
  );
}
