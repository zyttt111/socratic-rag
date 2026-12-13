import { IMPORT_STEPS, stageProgress } from "./importStages";
import type { ImportJob } from "../../api/types";

export function ImportProgress({ job }: { job: ImportJob }) {
  const progress = stageProgress(job.status, job.stage);
  return (
    <ol className="import-steps" aria-label="导入阶段">
      {IMPORT_STEPS.map((label, index) => {
        const state = progress.done[index]
          ? "done"
          : progress.active[index]
            ? progress.status === "failed"
              ? "failed"
              : "active"
            : "pending";
        return (
          <li
            key={label}
            className={`import-step is-${state}`}
            aria-current={state === "active" ? "step" : undefined}
          >
            {label}
          </li>
        );
      })}
    </ol>
  );
}
