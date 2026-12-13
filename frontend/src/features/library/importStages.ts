/** 导入进度：只展示后端报告的真实阶段，不推算百分比（spec 7.1、15.8）。 */

export const IMPORT_STEPS = [
  "检测格式",
  "转换",
  "解析目录",
  "提取正文",
  "建立索引",
  "完成",
] as const;

export interface StageProgress {
  done: boolean[];
  /** 当前所处的步骤；失败时该步骤显示为失败。parsing 阶段后端不区分「解析目录」与「提取正文」，两步同时标为当前。 */
  active: boolean[];
  status: "active" | "cancelling" | "ready" | "failed" | "cancelled";
}

const stepCount = IMPORT_STEPS.length;

function blank(): { done: boolean[]; active: boolean[] } {
  return { done: Array.from({ length: stepCount }, () => false), active: Array.from({ length: stepCount }, () => false) };
}

function markDone(progress: { done: boolean[]; active: boolean[] }, upTo: number): void {
  for (let index = 0; index < upTo; index += 1) {
    progress.done[index] = true;
  }
}

/** `stage` 是进度的唯一来源；`status` 决定终态的展示。 */
export function stageProgress(status: string, stage: string): StageProgress {
  const progress = blank();
  const state: StageProgress["status"] =
    status === "ready"
      ? "ready"
      : status === "failed"
        ? "failed"
        : status === "cancelled"
          ? "cancelled"
          : status === "cancelling"
            ? "cancelling"
            : "active";

  if (state === "ready") {
    markDone(progress, stepCount);
    return { ...progress, status: state };
  }

  switch (stage) {
    case "converting":
      markDone(progress, 1);
      progress.active[1] = true;
      break;
    case "parsing":
    case "awaiting_metadata":
      markDone(progress, 2);
      progress.active[2] = true;
      progress.active[3] = true;
      break;
    case "indexing":
      markDone(progress, 4);
      progress.active[4] = true;
      break;
    case "uploaded":
    case "detecting":
    case "cancelling":
    case "failed":
    case "cancelled":
    case "ready":
      if (stage !== "ready") {
        progress.active[0] = true;
      }
      break;
    default:
      progress.active[0] = true;
  }

  return { ...progress, status: state };
}

export const IMPORT_STAGE_LABELS: Record<string, string> = {
  uploaded: "已上传，等待处理",
  detecting: "正在检测格式",
  converting: "正在转换格式",
  parsing: "正在解析目录与正文",
  awaiting_metadata: "解析完成，等待补全书目信息",
  indexing: "正在建立索引",
  cancelling: "正在取消",
};
