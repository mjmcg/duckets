type MutationMethod = "POST" | "PUT" | "PATCH" | "DELETE";

export class ApiError extends Error {
  constructor(
    public readonly status: number,
    public readonly code: string,
    message: string,
  ) {
    super(message);
    this.name = "ApiError";
  }
}

async function responseError(response: Response): Promise<ApiError> {
  let payload: unknown;
  try {
    payload = await response.json();
  } catch (error) {
    if (!(error instanceof SyntaxError)) throw error;
  }

  if (typeof payload === "object" && payload !== null && "error" in payload) {
    const detail = payload.error;
    if (
      typeof detail === "object" && detail !== null &&
      "code" in detail && typeof detail.code === "string" &&
      "message" in detail && typeof detail.message === "string"
    ) {
      return new ApiError(response.status, detail.code, detail.message);
    }
  }

  return new ApiError(response.status, `http_${response.status}`, `HTTP ${response.status}`);
}

async function request<T>(path: string, init?: RequestInit): Promise<T> {
  const response = await fetch(path, init);
  if (!response.ok) throw await responseError(response);
  return response.json();
}

function checkHouseholdId(id: string): void {
  if (!id || id === "." || id === "..") {
    throw new Error("Household id must name one path segment");
  }
}

function checkHouseholdPath(path: string): void {
  if (!path.startsWith("/")) throw new Error("Household paths must start with /");
  const pathname = path.split(/[?#]/, 1)[0];
  const unsafeSegment = pathname.split("/").some((segment) => segment === "." || segment === "..");
  if (unsafeSegment || path.includes("\\") || /%(?:2e|2f|5c)/i.test(path)) {
    throw new Error("Household paths cannot contain traversal or encoded separators");
  }
}

export const api = {
  get<T>(path: string): Promise<T> {
    return request<T>(path);
  },

  send<T>(method: MutationMethod, path: string, body?: unknown): Promise<T> {
    return request<T>(path, {
      method,
      headers: { "X-Duckets-Request": "1", "Content-Type": "application/json" },
      body: body === undefined ? undefined : JSON.stringify(body),
    });
  },

  household(id: string) {
    checkHouseholdId(id);
    const prefix = `/api/households/${encodeURIComponent(id)}`;

    return {
      get<T>(path: string): Promise<T> {
        checkHouseholdPath(path);
        return request<T>(`${prefix}${path}`);
      },

      send<T>(method: MutationMethod, path: string, body?: unknown): Promise<T> {
        checkHouseholdPath(path);
        return api.send<T>(method, `${prefix}${path}`, body);
      },
    };
  },
};
