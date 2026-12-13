import { describe, expect, it } from "vitest";

import { IMPORT_STEPS, stageProgress } from "./importStages";

describe("stageProgress", () => {
  it("only trusts the backend stage: detecting marks the first step", () => {
    const progress = stageProgress("detecting", "detecting");
    expect(progress.active[0]).toBe(true);
    expect(progress.done.some(Boolean)).toBe(false);
    expect(progress.status).toBe("active");
  });

  it("parsing covers both parsing steps without claiming an index", () => {
    const progress = stageProgress("parsing", "parsing");
    expect(progress.done.slice(0, 2)).toEqual([true, true]);
    expect(progress.active).toEqual([false, false, true, true, false, false]);
  });

  it("marks the failing step as failed instead of still running", () => {
    const progress = stageProgress("failed", "parsing");
    expect(progress.status).toBe("failed");
    expect(progress.active[2]).toBe(true);
  });

  it("marks every step done only when the job is ready", () => {
    const progress = stageProgress("ready", "ready");
    expect(progress.done).toEqual(IMPORT_STEPS.map(() => true));
    expect(progress.active.some(Boolean)).toBe(false);
    expect(stageProgress("indexing", "indexing").done).toEqual([
      true,
      true,
      true,
      true,
      false,
      false,
    ]);
  });
});
