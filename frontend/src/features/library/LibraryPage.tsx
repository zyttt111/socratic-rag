import { useCallback, useMemo, useRef, useState } from "react";
import { useQueryClient } from "@tanstack/react-query";

import { errorText } from "../../api/client";
import {
  isTerminalJob,
  queryKeys,
  useCapabilities,
  useDocuments,
  useHealth,
  useUploadImport,
  useWorks,
} from "../../api/queries";
import type { DocumentSummary } from "../../api/types";
import { DeleteDialog } from "./DeleteDialog";
import { ImportJobCard } from "./ImportJobCard";
import type { TrackedImport } from "./ImportJobCard";
import { ReportDialog } from "./ReportDialog";
import { FailedCard, PendingCard, ShelfGrid } from "./ShelfGrid";
import { groupShelfItems } from "./shelf";

const PENDING_STATUSES = new Set([
  "uploaded",
  "detecting",
  "converting",
  "parsing",
  "awaiting_metadata",
  "indexing",
  "deleting",
]);

export default function LibraryPage() {
  const health = useHealth();
  const capabilities = useCapabilities();
  const worksQuery = useWorks();
  const documentsQuery = useDocuments();
  const upload = useUploadImport();

  const [tracked, setTracked] = useState<TrackedImport[]>([]);
  const [notice, setNotice] = useState<string | null>(null);
  const [deleting, setStoring] = useState<DocumentSummary | null>(null);
  const [reporting, setReporting] = useState<DocumentSummary | null>(null);

  const fileInput = useRef<HTMLInputElement>(null);
  const queryClient = useQueryClient();
  const documents = documentsQuery.data ?? [];
  const documentsById = useMemo(() => new Map(documents.map((d) => [d.id, d])), [documents]);

  const handleSettled = useCallback(() => {
    // 用失效而非 refetch：避免导入卡片每次重渲染都触发新一轮拉取
    void queryClient.invalidateQueries({ queryKey: queryKeys.works });
    void queryClient.invalidateQueries({ queryKey: queryKeys.documents });
  }, [queryClient]);

  const handleFile = (file: File) => {
    if (fileInput.current) {
      fileInput.current.value = "";
    }
    setNotice(null);
    upload.mutate(file, {
      onSuccess: (result) => {
        if (!result) return;
        if (isTerminalJob(result.status)) {
          setNotice(result.message ?? "该文件已在书库中。");
        } else {
          setNotice(result.message);
          setTracked((previous) => [
            ...previous,
            { jobId: result.job_id, documentId: result.document_id, fileName: file.name },
          ]);
        }
      },
    });
  };

  const trackedDocumentIds = new Set(tracked.map((item) => item.documentId));
  const pendingDocuments = documents.filter(
    (document) => PENDING_STATUSES.has(document.status) && !trackedDocumentIds.has(document.id),
  );
  const failedDocuments = documents.filter((document) => document.status === "failed");
  const groups = groupShelfItems(worksQuery.data?.works ?? [], documentsById);
  const shelfSize = groups.reduce((total, group) => total + group.items.length, 0);
  const offline = health.isError;
  // M16：MOBI 是否可上传由后端能力探测决定；未配置 Calibre 时仍允许上传 EPUB。
  const mobiEnabled = capabilities.data?.mobi === true;
  // 能力尚未返回时保持 EPUB 可用，避免首屏误禁用。
  const uploadDisabled = upload.isPending || offline;
  const capabilityHint =
    capabilities.data && !capabilities.data.mobi
      ? capabilities.data.calibre_path_configured
        ? "MOBI 暂不可用：已配置的 Calibre 路径不可执行，请检查 CALIBRE_CONVERTER_PATH。"
        : "MOBI 暂不可用：未配置 Calibre（CALIBRE_CONVERTER_PATH）。不影响 EPUB 导入与阅读。"
      : null;

  return (
    <main className="library">
      <div className="library-inner">
        <header className="page-header">
          <div>
            <h1>本地书库</h1>
            <p className="muted">
              {shelfSize > 0 ? `${shelfSize} 本书 · ` : ""}导入的书籍只保存在这台设备的本地书库中。
            </p>
          </div>
          <div>
            <button
              type="button"
              className="button"
              disabled={uploadDisabled}
              onClick={() => fileInput.current?.click()}
            >
              {upload.isPending ? "正在上传…" : mobiEnabled ? "上传 EPUB / MOBI" : "上传 EPUB"}
            </button>
            <input
              ref={fileInput}
              type="file"
              accept={mobiEnabled ? ".epub,.mobi,.azw,.prc,application/epub+zip" : ".epub,application/epub+zip"}
              hidden
              aria-label={mobiEnabled ? "选择 EPUB 或 MOBI 文件" : "选择 EPUB 文件"}
              data-testid="file-input"
              onChange={(event) => {
                const file = event.target.files?.[0];
                if (file) handleFile(file);
              }}
            />
          </div>
        </header>

        {capabilityHint ? (
          <p className="hint" data-testid="mobi-capability-hint">
            {capabilityHint}
          </p>
        ) : null}

        {offline ? (
          <p className="banner banner-error" role="alert">
            无法连接本地服务：{errorText(health.error)}。请先启动后端（`uv run python
            scripts/dev.py`），再刷新页面。
          </p>
        ) : null}
        {upload.error ? (
          <p className="banner banner-error" role="alert">
            上传失败：{errorText(upload.error)}
          </p>
        ) : null}
        {notice ? (
          <p className="banner" role="status">
            {notice}
          </p>
        ) : null}

        {(tracked.length > 0 || pendingDocuments.length > 0) ? (
          <section aria-label="导入任务">
            <h2 className="shelf-section-title">导入任务</h2>
            {tracked.length > 0 ? (
              <ul className="import-list">
                {tracked.map((item) => (
                  <ImportJobCard
                    key={item.jobId}
                    tracked={item}
                    onSettled={handleSettled}
                    onDismiss={() =>
                      setTracked((previous) => previous.filter((job) => job.jobId !== item.jobId))
                    }
                  />
                ))}
              </ul>
            ) : null}
            {pendingDocuments.length > 0 ? (
              <ul className="shelf-grid">
                {pendingDocuments.map((document) => (
                  <PendingCard key={document.id} document={document} />
                ))}
              </ul>
            ) : null}
          </section>
        ) : null}

        {failedDocuments.length > 0 ? (
          <section aria-label="导入失败的文档">
            <h2 className="shelf-section-title">导入未完成</h2>
            <ul className="shelf-grid">
              {failedDocuments.map((document) => (
                <FailedCard

                  key={document.id}
                  document={document}
                  onDelete={() => setStoring(document)}
                />
              ))}
            </ul>
          </section>
        ) : null}

        <section aria-label="作品" className="shelf-section">
          {worksQuery.isPending && documentsQuery.isPending ? (
            <p className="muted">正在读取书库…</p>
          ) : null}
          {worksQuery.error ? (
            <p className="error" role="alert">
              无法读取书库：{errorText(worksQuery.error)}
            </p>
          ) : null}
          {!worksQuery.isPending && groups.length === 0 ? (
            <p className="empty-state">
              书库还是空的。点击「上传 EPUB」导入一本公共领域的书籍，即可在阅读器中打开目录和正文。
            </p>
          ) : null}
          <ShelfGrid groups={groups} onDelete={setStoring} onReport={setReporting} />
          {worksQuery.data?.nextCursor ? (
            <button
              type="button"
              className="button"
              disabled={worksQuery.isFetchingNextPage}
              onClick={() => void worksQuery.fetchNextPage()}
            >
              {worksQuery.isFetchingNextPage ? "正在读取…" : "加载更多作品"}
            </button>
          ) : null}
        </section>

        {deleting ? (
          <DeleteDialog
            document={deleting}
            onCancel={() => setStoring(null)}
            onDone={(warnings) => {
              setStoring(null);
              setNotice(
                warnings.length > 0
                  ? `已删除。提示：${warnings.join(" ")}`
                  : "已删除。相关笔记已标记为「来源已删除」。",
              );
            }}
          />
        ) : null}

        {reporting ? <ReportDialog document={reporting} onClose={() => setReporting(null)} /> : null}
      </div>
    </main>
  );
}
