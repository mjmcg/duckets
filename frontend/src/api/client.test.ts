import { afterEach, expect, test, vi } from "vitest";
import { api, ApiError } from "./client";

afterEach(() => vi.unstubAllGlobals());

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
