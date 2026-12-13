import { useState } from "react";

import { errorText } from "../../api/client";
import { useDeleteDocument } from "../../api/queries";
import type { DocumentSummary } from "../../api/types";

interface Props {
  document: DocumentSummary;
  onCancel: () => void;
  onDone: (warnings: string[]) => void;
}

/** 删除确认：默认保留原始文件；笔记不会被删除，只标记来源失效（spec 7.7）。 */
export function DeleteDialog({ document, onCancel, onDone }: Props) {
  const remove = useDeleteDocument();
  const [deleteSource, setDeleteSource] = useState(false);

  const confirm = () => {
    remove.mutate(
      { documentId: document.id, deleteSource },
      {
        onSuccess: (result) => onDone(result?.warnings ?? []),
      },
    );
  };

  return (
    <div className="dialog-backdrop" role="presentation">
      <div className="dialog" role="dialog" aria-modal="true" aria-labelledby="delete-dialog-title">
        <h3 id="delete-dialog-title">删除这本书？</h3>
        <p>
          将删除「{document.work_title ?? document.id}」的目录、正文和派生数据。
          这本书上的笔记不会被删除，会标记为「来源已删除」。
        </p>
        <label className="dialog-check">
          <input
            type="checkbox"
            checked={deleteSource}
            onChange={(event) => setDeleteSource(event.target.checked)}
          />
          同时删除本地保存的原始文件
        </label>
        <p className="muted">默认保留原始文件，只清理系统内生成的数据。</p>
        {remove.error ? <p className="error">{errorText(remove.error)}</p> : null}
        <div className="dialog-actions">
          <button type="button" onClick={onCancel}>
            取消
          </button>
          <button type="button" className="danger" disabled={remove.isPending} onClick={confirm}>
            确认删除
          </button>
        </div>
      </div>
    </div>
  );
}
