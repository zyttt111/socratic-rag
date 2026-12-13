import { describe, expect, it } from "vitest";

import snapshot from "./payloads.snapshot.json";
import { payloadKeys } from "./payloadKeys";

/** 前端一侧的契约守卫：TS 类型的字段集合必须等于后端录得的字段集合。 */
describe("前端类型与后端响应字段一致", () => {
  const names = Object.keys(payloadKeys).sort();

  it("覆盖了快照里的每一类响应", () => {
    expect(names).toEqual(Object.keys(snapshot).sort());
  });

  for (const name of names) {
    it(name, () => {
      expect(payloadKeys[name]).toEqual([...snapshot[name as keyof typeof snapshot]].sort());
    });
  }
});
