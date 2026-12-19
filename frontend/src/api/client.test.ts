import { afterEach, expect, test, vi } from "vitest";
import { api, ApiError } from "./client";

function unreadableResponse(status: number) {
  const response = new Response(null, { status });
  vi.spyOn(response, "json").mockRejectedValue(new TypeError("Body unavailable"));
  return response;
}

afterEach(() => {
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

test("sends a POST with serialized JSON and the required request header", async () => {
  const fetch = vi.fn().mockResolvedValue(Response.json({ a: 1 }));
  vi.stubGlobal("fetch", fetch);

  await expect(api.send<{ a: number }>("POST", "/api/x", { a: 1 })).resolves.toEqual({ a: 1 });
  expect(fetch).toHaveBeenCalledExactlyOnceWith("/api/x", {
    method: "POST",
    headers: { "X-Duckets-Request": "1", "Content-Type": "application/json" },
    body: '{"a":1}',
  });
});

test("sends the required request header on a DELETE without a body", async () => {
  const fetch = vi.fn().mockResolvedValue(Response.json(null));
  vi.stubGlobal("fetch", fetch);

  await api.send("DELETE", "/api/x");

  const [, request] = fetch.mock.lastCall!;
  expect(request.method).toBe("DELETE");
  expect(new Headers(request.headers).get("X-Duckets-Request")).toBe("1");
  expect(request.body).toBeUndefined();
});

test("gets JSON without sending a request body", async () => {
  const fetch = vi.fn().mockResolvedValue(Response.json({ a: 1 }));
  vi.stubGlobal("fetch", fetch);

  await expect(api.get<{ a: number }>("/api/x")).resolves.toEqual({ a: 1 });
  expect(fetch.mock.lastCall?.[0]).toBe("/api/x");
  expect(fetch.mock.lastCall?.[1]?.body).toBeUndefined();
});

test("exposes the server's status, error code, and message on ApiError", async () => {
  vi.stubGlobal("fetch", vi.fn().mockResolvedValue(
    Response.json({ error: { code: "missing_request_header", message: "m" } }, { status: 403 }),
  ));

  const result = api.get("/api/x");
  await expect(result).rejects.toBeInstanceOf(ApiError);
  await expect(result).rejects.toEqual(
    expect.objectContaining({ status: 403, code: "missing_request_header", message: "m" }),
  );
});

test("throws ApiError with an HTTP fallback for a non-JSON response", async () => {
  vi.stubGlobal("fetch", vi.fn().mockResolvedValue(new Response("Offline", { status: 503 })));

  const result = api.get("/api/x");
  await expect(result).rejects.toBeInstanceOf(ApiError);
  await expect(result).rejects.toMatchObject({ status: 503, code: "http_503" });
});

test.each([409, 422])(
  "preserves the %s status when reading the error body throws",
  async (status) => {
    vi.stubGlobal("fetch", vi.fn().mockResolvedValue(unreadableResponse(status)));

    await expect(api.get("/api/x")).rejects.toMatchObject({
      status,
      code: `http_${status}`,
      message: `HTTP ${status}`,
    });
  },
);

test("api.household prefixes the household path", async () => {
  const fetch = vi.fn(
    async (_input: RequestInfo | URL, _init?: RequestInit) =>
      Response.json({ a: 1 }),
  );
  vi.stubGlobal("fetch", fetch);
  const household = api.household("a/b c");

  await household.get("/probe");
  await household.send("POST", "/items", { value: 1 });

  expect(fetch.mock.calls[0]?.[0]).toBe("/api/households/a%2Fb%20c/probe");
  expect(fetch.mock.calls[1]?.[0]).toBe("/api/households/a%2Fb%20c/items");
  expect(fetch.mock.calls[1]?.[1]).toEqual({
    method: "POST",
    headers: { "X-Duckets-Request": "1", "Content-Type": "application/json" },
    body: '{"value":1}',
  });
});

test("api.household refuses a path without a leading slash before fetching", () => {
  const fetch = vi.fn();
  vi.stubGlobal("fetch", fetch);
  const household = api.household("known");

  expect(() => household.get("probe")).toThrow();
  expect(() => household.send("POST", "items", {})).toThrow();
  expect(fetch).not.toHaveBeenCalled();
});

test.each([
  "/../b/accounts",
  "/%2e%2e/accounts",
  "/%2E%2E/accounts",
  "/.\t./accounts",
  "/./x/../../y",
  "/accounts/../../outside?next=/api/households/b",
  "/accounts/../../outside#next",
  "/accounts\\details",
  "/accounts/%2fdetails",
  "/accounts/%2Fdetails",
  "/accounts/%5cdetails",
  "/accounts/%5Cdetails",
])("api.household refuses an unsafe path segment in %s before fetching", (path) => {
  const fetch = vi.fn(async () => Response.json(null));
  vi.stubGlobal("fetch", fetch);
  const household = api.household("a");

  expect(() => household.get(path)).toThrow();
  expect(() => household.send("POST", path, {})).toThrow();
  expect(fetch).not.toHaveBeenCalled();
});

test.each([
  ["/./accounts", "/api/households/a/accounts"],
  ["/accounts/../details", "/api/households/a/details"],
  ["/accounts?x=1", "/api/households/a/accounts?x=1"],
  ["/accounts#details", "/api/households/a/accounts#details"],
])("api.household normalizes %s inside the household", async (path, expected) => {
  const fetch = vi.fn(async () => Response.json(null));
  vi.stubGlobal("fetch", fetch);

  await api.household("a").get(path);

  expect(fetch).toHaveBeenCalledExactlyOnceWith(expected, undefined);
});

test("api.household refuses ids that encode as path segments without a name", () => {
  const fetch = vi.fn();
  vi.stubGlobal("fetch", fetch);

  for (const id of ["", ".", ".."]) {
    expect(() => api.household(id)).toThrow();
  }
  expect(fetch).not.toHaveBeenCalled();
});

test("api.household keeps encoded dots and tabs inside one id segment", async () => {
  const fetch = vi.fn(async () => Response.json(null));
  vi.stubGlobal("fetch", fetch);

  await api.household("a%2eb\tc").get("/probe");

  expect(fetch).toHaveBeenCalledExactlyOnceWith(
    "/api/households/a%252eb%09c/probe",
    undefined,
  );
});
