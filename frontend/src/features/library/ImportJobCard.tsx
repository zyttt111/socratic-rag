import { useEffect, useRef, useState } from "react";
import { Link } from "react-router-dom";

import { errorText } from "../../api/client";
import {
  isTerminalJob,
  useCancelImport,
  useImportJob,
  useRetryImport,
} from "../../api/queries";
import { importErrorHint } from "./errorHints";
import { ImportProgress } from "./ImportProgress";
import { IMPORT_STAGE_LABELS } from "./importStages";

export interface TrackedImport {
  jobId: string;
  documentId: string;
  fileName: string;
}

interface Props {
  tracked: TrackedImport;
  onDismiss: () => void;
  /** Job 到达终态时通知书库页刷新列表。 */
  onSettled: () => void;
}

export function ImportJobCard({ tracked, onDismiss, onSettled }: Props) {
  const [jobId, setJobId] = useState(tracked.jobId);
  const jobQuery = useImportJob(jobId);
  const retry = useRetryImport();
  const cancel = useCancelImport();
  const settled = useRef(false);

  const job = jobQuery.data;
  const terminal = job ? isTerminalJob(job.status) : false;

  useEffect(() => {
    if (terminal && !settled.current) {
      settled.current = true;
      onSettled();
    }
  }, [terminal, onSettled]);

  if (jobQuery.error) {
    return (
      <li className="import-card is-failed" role="status">
        <div className="import-file">{tracked.fileName}</div>
        <p className="error">无法获取导入任务状态：{errorText(jobQuery.error)}</p>
        <button type="button" onClick={onDismiss}>
          关闭
        </button>
      </li>
    );
  }

  if (!job) {
    return (
      <li className="import-card" role="status">
        <div className="import-file">{tracked.fileName}</div>
        <p className="muted">正在获取导入任务…</p>
      </li>
    );
  }

  return (
    <li className={`import-card is-${job.status}`} role="status">
      <div className="import-file">
        {tracked.fileName}
        {job.duplicate ? <span className="badge">重复上传</span> : null}
      </div>
      {job.status !== "ready" ? <ImportProgress job={job} /> : null}

      {job.status === "ready" ? (
        <div className="import-result">
          <p>
            导入完成。
            {job.quality
              ? ` 共 ${job.quality.section_count} 章、${job.quality.block_count} 段，${
                  job.quality.warning_count > 0
                    ? `${job.quality.warning_count} 条解析提示`
                    : "无解析提示"
                }。`
              : ""}
          </p>
          <Link className="button" to={`/read/${job.document_id ?? tracked.documentId}`}>
            开始阅读
          </Link>
          <button type="button" onClick={onDismiss}>
            关闭
          </button>
        </div>
      ) : null}

      {job.status === "failed" ? (
        <div className="import-result">
          <p className="error">{job.error_message ?? "导入失败。"}</p>
          <p className="hint">{importErrorHint(job.error_code)}</p>
          <p className="muted">日志编号：{job.log_id}</p>
          <button
            type="button"
            className="button"
            disabled={retry.isPending}
            onClick={() =>
              retry.mutate(job.job_id, {
                onSuccess: (result) => {
                  if (result) {
                    settled.current = false;
                    setJobId(result.job_id);
                  }
                },
              })
            }
          >
            重试
          </button>
          <button type="button" onClick={onDismiss}>
            关闭
          </button>
        </div>
      ) : null}

      {job.status === "cancelled" ? (
        <div className="import-result">
          <p>导入已取消，未留下半成品数据。</p>
          <button type="button" onClick={onDismiss}>
            关闭
          </button>
        </div>
      ) : null}

      {!terminal ? (
        <div className="import-result">
          <p>
            {job.status === "cancelling"
              ? "正在取消，等待当前阶段结束…"
              : (IMPORT_STAGE_LABELS[job.stage] ?? "导入进行中…")}
          </p>
          {job.status !== "cancelling" ? (
            <button
              type="button"
              disabled={cancel.isPending}
              onClick={() => cancel.mutate(job.job_id)}
            >
              取消导入
            </button>
          ) : null}
          {cancel.error ? <p className="error">{errorText(cancel.error)}</p> : null}
        </div>
      ) : null}
    </li>
  );
}
