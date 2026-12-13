/** 统一错误：后端错误信封（spec 14.1）或网络层失败。 */

export class ApiError extends Error {
  code: string;
  status: number;
  requestId: string | null;
  details: Record<string, unknown>;

  constructor(
    code: string,
    message: string,
    status = 0,
    requestId: string | null = null,
    details: Record<string, unknown> = {},
  ) {
    super(message);
    this.name = "ApiError";
    this.code = code;
    this.status = status;
    this.requestId = requestId;
    this.details = details;
  }

  is(code: string): boolean {
    return this.code === code;
  }
}

const PREFIX = "/api/v1";

type HttpMethod = "GET" | "POST" | "PUT" | "PATCH" | "DELETE";

async function request<T>(
  method: HttpMethod,
  path: string,
  body?: unknown,
  raw?: BodyInit,
): Promise<T | undefined> {
  let response: Response;
  try {
    response = await fetch(PREFIX + path, {
      method,
      headers: body !== undefined ? { "content-type": "application/json" } : undefined,
      body: raw ?? (body !== undefined ? JSON.stringify(body) : undefined),
    });
  } catch (cause) {
    throw new ApiError("NETWORK_ERROR", "无法连接本地服务，请确认后端已启动。", 0, null, {
      cause: String(cause),
    });
  }

  if (response.status === 204) {
    return undefined;
  }

  const text = await response.text();
  let payload: unknown = null;
  if (text) {
    try {
      payload = JSON.parse(text);
    } catch {
      payload = null;
    }
  }

  if (!response.ok) {
    const error = (payload as { error?: Record<string, unknown> } | null)?.error;
    throw new ApiError(
      typeof error?.code === "string" ? error.code : `HTTP_${response.status}`,
      typeof error?.message === "string" ? error.message : `请求失败（HTTP ${response.status}）。`,
      response.status,
      typeof error?.request_id === "string" ? error.request_id : null,
      typeof error?.details === "object" && error?.details !== null
        ? (error.details as Record<string, unknown>)
        : {},
    );
  }

  return payload as T;
}

function query(params: Record<string, string | number | boolean | null | undefined>): string {
  const search = new URLSearchParams();
  for (const [key, value] of Object.entries(params)) {
    if (value !== null && value !== undefined && value !== "") {
      search.set(key, String(value));
    }
  }
  const encoded = search.toString();
  return encoded ? `?${encoded}` : "";
}

export const api = {
  get<T>(path: string, params?: Record<string, string | number | boolean | null | undefined>) {
    return request<T>("GET", path + query(params ?? {}));
  },
  post<T>(path: string, body?: unknown) {
    return request<T>("POST", path, body);
  },
  put<T>(path: string, body?: unknown) {
    return request<T>("PUT", path, body);
  },
  patch<T>(path: string, body?: unknown) {
    return request<T>("PATCH", path, body);
  },
  delete<T>(path: string, params?: Record<string, string | number | boolean | null | undefined>) {
    return request<T>("DELETE", path + query(params ?? {}));
  },
  upload<T>(path: string, file: File) {
    const form = new FormData();
    form.append("file", file, file.name);
    return request<T>("POST", path, undefined, form);
  },
};

export function errorText(error: unknown): string {
  if (error instanceof ApiError) {
    const suffix = error.requestId ? `（请求编号 ${error.requestId}）` : "";
    return `${error.message}${suffix}`;
  }
  if (error instanceof Error) {
    return error.message;
  }
  return "发生未知错误。";
}
