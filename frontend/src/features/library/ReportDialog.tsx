/** 解析报告对话框（M4 书架网格）：报告不再撑开列表行，改为浮层展示。 */

import { errorText } from "../../api/client";
import { useDocumentDetail } from "../../api/queries";
import type { DocumentSummary } from "../../api/types";
import { QualityReportView } from "./QualityReportView";

export function ReportDialog({
  document: summary,
  onClose,
}: {
  document: DocumentSummary;
  onClose: () => void;
}) {
  const detail = useDocumentDetail(summary.id);
  return (
    <div className="dialog-backdrop" role="presentation" onClick={onClose}>
      <div
        className="dialog dialog-wide"
        role="dialog"
        aria-modal="true"
        aria-labelledby="report-dialog-title"
        onClick={(event) => event.stopPropagation()}
      >
        <div className="dialog-head">
          <h3 id="report-dialog-title">解析报告：{summary.work_title ?? summary.id}</h3>
          <button type="button" className="link-button" onClick={onClose}>
            关闭
          </button>
        </div>
        {detail.error ? (
          <p className="error" role="alert">
            无法读取解析报告：{errorText(detail.error)}
          </p>
        ) : (
          <QualityReportView documentId={summary.id} />
        )}
      </div>
    </div>
  );
}
