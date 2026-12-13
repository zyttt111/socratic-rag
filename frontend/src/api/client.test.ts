import { afterEach, describe, expect, it, vi } from "vitest";

import { ApiError, api, errorText } from "./client";

const envelope = (status: number, code: string, message: string) =>
  new Response(JSON.stringify({ error: { code, message, request_id: "req_1", details: { a: 1 } } }), {
    status,
    headers: { "content-type": "application/json" },
  });

afterEach(() => {
  vi.unstubAllGlobals();
});

describe("api client", () => {
  it("parses the error envelope into ApiError", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn(async () => envelope(404, "DOCUMENT_NOT_FOUND", "无法找到对应书籍。")),
    );
    const error = await api.get("/documents/x").catch((e: unknown) => e);
    expect(error).toBeInstanceOf(ApiError);
    const apiError = error as ApiError;
    expect(apiError.code).toBe("DOCUMENT_NOT_FOUND");
    expect(apiError.status).toBe(404);
    expect(apiError.requestId).toBe("req_1");
    expect(apiError.details).toEqual({ a: 1 });
    expect(errorText(apiError)).toBe("无法找到对应书籍。（请求编号 req_1）");
  });

  it("returns undefined for 204", async () => {
    vi.stubGlobal("fetch", vi.fn(async () => new Response(null, { status: 204 })));
    await expect(api.get("/documents/x/position")).resolves.toBeUndefined();
  });

  it("reports a network failure as NETWORK_ERROR", async () => {
    vi.stubGlobal("fetch", vi.fn(async () => Promise.reject(new TypeError("failed to fetch"))));
    const error = await api.get("/health").catch((e: unknown) => e);
    expect((error as ApiError).code).toBe("NETWORK_ERROR");
    expect((error as ApiError).message).toContain("无法连接本地服务");
  });

  it("encodes query parameters and drops empty ones", async () => {
    const fetchMock = vi.fn(async (_input: RequestInfo | URL, _init?: RequestInit) =>
      new Response("{}", { status: 200 }),
    );
    vi.stubGlobal("fetch", fetchMock);
    await api.get("/notes", { document_id: "doc1", status: undefined, limit: 0 });
    const url = String(fetchMock.mock.calls[0][0]);
    expect(url).toBe("/api/v1/notes?document_id=doc1&limit=0");
  });
});
