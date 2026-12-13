/** 离线测试用的本地 API 替身：按「方法 + 路径」路由，不访问网络。 */

import { vi } from "vitest";

export interface RecordedCall {
  method: string;
  path: string;
  query: URLSearchParams;
  body: unknown;
}

export interface MockedResponse {
  status: number;
  body: unknown;
}

export type HandlerResult = MockedResponse | object;
/** 函数形式的处理器能拿到本次请求的记录（含请求体），便于断言或按请求回显。 */
export type Handler = HandlerResult | ((call: RecordedCall) => HandlerResult);

export interface Route {
  method: string;
  path: string;
  handler: Handler;
}

const JSON_HEADERS = { "content-type": "application/json" };

export function errorResponse(status: number, code: string, message: string): MockedResponse {
  return {
    status,
    body: { error: { code, message, request_id: "req_test", details: {} } },
  };
}

export function notFound(code = "DOCUMENT_NOT_FOUND", message = "资源不存在。"): MockedResponse {
  return errorResponse(404, code, message);
}

function isMockedResponse(value: unknown): value is MockedResponse {
  return (
    typeof value === "object" &&
    value !== null &&
    "status" in value &&
    "body" in value
  );
}

export function installApiMock(routes: Route[]) {
  const calls: RecordedCall[] = [];
  const fetchMock = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = new URL(String(input), "http://localhost");
    const method = (init?.method ?? "GET").toUpperCase();
    let body: unknown = undefined;
    if (typeof init?.body === "string") {
      try {
        body = JSON.parse(init.body);
      } catch {
        body = init.body;
      }
    } else if (init?.body instanceof FormData) {
      body = init.body;
    }
    const record: RecordedCall = { method, path: url.pathname, query: url.searchParams, body };
    calls.push(record);

    const route = routes.find((item) => item.method === method && item.path === url.pathname);
    if (!route) {
      return new Response(
        JSON.stringify({
          error: {
            code: "MOCK_ROUTE_MISSING",
            message: `测试没有模拟请求 ${method} ${url.pathname}`,
            request_id: "req_test",
            details: {},
          },
        }),
        { status: 599, headers: JSON_HEADERS },
      );
    }
    const result = typeof route.handler === "function" ? route.handler(record) : route.handler;
    if (isMockedResponse(result)) {
      return new Response(result.status === 204 ? null : JSON.stringify(result.body), {
        status: result.status,
        headers: JSON_HEADERS,
      });
    }
    return new Response(JSON.stringify(result), { status: 200, headers: JSON_HEADERS });
  });
  vi.stubGlobal("fetch", fetchMock);

  return {
    calls,
    to(method: string, path: string): RecordedCall | undefined {
      return calls.find((call) => call.method === method && call.path === path);
    },
    all(method: string, path: string): RecordedCall[] {
      return calls.filter((call) => call.method === method && call.path === path);
    },
  };
}

export type ApiMock = ReturnType<typeof installApiMock>;

/** 常用响应的构造器，减少各测试重复的字面量。 */
export const mockPaths = {
  works: "/api/v1/works",
  documents: "/api/v1/documents",
  health: "/api/v1/health",
  capabilities: "/api/v1/capabilities",
  toc: (documentId: string) => `/api/v1/documents/${documentId}/toc`,
  document: (documentId: string) => `/api/v1/documents/${documentId}`,
  blocks: (documentId: string, sectionId: string) =>
    `/api/v1/documents/${documentId}/sections/${sectionId}/blocks`,
  position: (documentId: string) => `/api/v1/documents/${documentId}/position`,
  block: (blockId: string) => `/api/v1/blocks/${blockId}`,
  notes: "/api/v1/notes",
  imports: "/api/v1/imports",
};
