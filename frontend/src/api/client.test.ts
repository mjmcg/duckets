import { afterEach, expect, test, vi } from "vitest";
import { needed } from "../auth/ConfirmDialog";
import { api, ApiError, pageNavigation, requestConfirmation } from "./client";
import * as client from "./client";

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

test("every change says who the page is for; a read and signing out don't", async () => {
  const fetch = vi.fn(async (_path: string, _init?: RequestInit) => Response.json(null));
  vi.stubGlobal("fetch", fetch);
  client.setPagePerson("user-1");

  await api.send("DELETE", "/api/x");
  await api.household("a").send("POST", "/items", {});
  await api.household("a").upload("/imports/snapshot", new ArrayBuffer(1));
  await api.get("/api/x");
  await api.send("POST", "/api/auth/sign-out");
  client.setPagePerson(null);
  await api.send("DELETE", "/api/x");

  expect(
    fetch.mock.calls.map(([, init]) => new Headers(init?.headers).get("X-Duckets-Person")),
  ).toEqual(["user-1", "user-1", "user-1", null, null, null]);
});

test("a change refused as someone else's loads the page again, and tells no other tab", async () => {
  const load = vi.spyOn(pageNavigation, "load").mockImplementation(() => undefined);
  const signedOut = vi.fn();
  window.addEventListener("duckets:signed-out", signedOut);
  localStorage.clear();
  const fetch = vi.fn(async () =>
    Response.json({ error: { code: "person_changed", message: "server text" } }, { status: 409 }),
  );
  vi.stubGlobal("fetch", fetch);

  await expect(api.send("DELETE", "/api/x")).rejects.toMatchObject({ code: "person_changed" });

  window.removeEventListener("duckets:signed-out", signedOut);
  expect(load).toHaveBeenCalledExactlyOnceWith();
  expect(fetch).toHaveBeenCalledOnce();
  expect(signedOut).not.toHaveBeenCalled();
  expect(localStorage.getItem(client.authChangeStorageKey)).toBeNull();
});

test("gets JSON without sending a request body", async () => {
  const fetch = vi.fn().mockResolvedValue(Response.json({ a: 1 }));
  vi.stubGlobal("fetch", fetch);

  await expect(api.get<{ a: number }>("/api/x")).resolves.toEqual({ a: 1 });
  expect(fetch.mock.lastCall?.[0]).toBe("/api/x");
  expect(fetch.mock.lastCall?.[1]?.body).toBeUndefined();
});

test("accepts a 204 response without parsing a JSON body", async () => {
  const response = new Response(null, { status: 204 });
  const json = vi.spyOn(response, "json");
  vi.stubGlobal("fetch", vi.fn().mockResolvedValue(response));

  await expect(api.send<void>("POST", "/api/x")).resolves.toBeUndefined();
  expect(json).not.toHaveBeenCalled();
});

test("a 200 with an empty body resolves as no content", async () => {
  const response = new Response(null, { status: 200 });
  const json = vi.spyOn(response, "json");
  vi.stubGlobal("fetch", vi.fn().mockResolvedValue(response));

  await expect(api.send<void>("POST", "/api/x")).resolves.toBeUndefined();
  expect(json).not.toHaveBeenCalled();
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

test("preserves a rate-limit wait and a top-level sign-in ticket", async () => {
  vi.stubGlobal(
    "fetch",
    vi.fn()
      .mockResolvedValueOnce(
        Response.json(
          { error: { code: "too_many_attempts", message: "server text" } },
          { status: 429, headers: { "Retry-After": "17" } },
        ),
      )
      .mockResolvedValueOnce(
        Response.json(
          {
            error: { code: "code_needed", message: "server text" },
            ticket: "kept-in-form",
          },
          { status: 401 },
        ),
      ),
  );

  await expect(api.send("POST", "/api/auth/sign-in", {})).rejects.toMatchObject({
    status: 429,
    code: "too_many_attempts",
    retryAfter: 17,
  });
  await expect(api.send("POST", "/api/auth/sign-in", {})).rejects.toMatchObject({
    status: 401,
    code: "code_needed",
    ticket: "kept-in-form",
  });
});

function refusedWith(status: number, error: object) {
  vi.stubGlobal("fetch", vi.fn().mockResolvedValue(Response.json({ error }, { status })));
  return api.send("DELETE", "/api/x").catch((reason: unknown) => reason as ApiError);
}

test("a 409 in_use says what uses it, and nothing else the server sent", async () => {
  const error = (await refusedWith(409, {
    code: "in_use",
    message: "server text",
    uses: { accounts: 2, grants: 1, zero: 0, less: -1, part: 1.5, text: "3", none: null, list: [1] },
    path: "/made/up",
  })) as ApiError;

  expect(error.uses).toEqual({ accounts: 2, grants: 1 });
  expect(Object.keys(error).sort()).toEqual(
    ["code", "name", "retryAfter", "status", "ticket", "uses"],
  );
});

test.each([
  ["another code", 409, "taken", { accounts: 1 }],
  ["another status", 422, "in_use", { accounts: 1 }],
  ["a list", 409, "in_use", [1, 2]],
  ["text", 409, "in_use", "accounts"],
  ["null", 409, "in_use", null],
  ["nothing", 409, "in_use", undefined],
])("uses is empty with %s", async (_name, status, code, uses) => {
  const error = (await refusedWith(status, { code, message: "server text", uses })) as ApiError;

  expect(error).toMatchObject({ status, code, message: "server text" });
  expect(error.uses).toEqual({});
});

test("a signed_out response redirects to a safe sign-in next path", async () => {
  const assign = vi.spyOn(pageNavigation, "assign").mockImplementation(() => undefined);
  window.history.replaceState({}, "", "/h/known/accounts?tab=value#detail");
  vi.stubGlobal("fetch", vi.fn().mockResolvedValue(
    Response.json(
      { error: { code: "signed_out", message: "server text" } },
      { status: 401 },
    ),
  ));

  await expect(api.get("/api/x")).rejects.toMatchObject({ code: "signed_out" });

  expect(assign).toHaveBeenCalledWith(
    "/sign-in?next=%2Fh%2Fknown%2Faccounts%3Ftab%3Dvalue%23detail",
  );
});

test.each([
  ["/h/known/accounts", "/sign-in?next=%2Fh%2Fknown%2Faccounts"],
  ["/invite/private-token", "/invite/private-token"],
])("a 401 sign_in_required ends the page like signed_out (%s)", async (path, loaded) => {
  const load = vi.spyOn(pageNavigation, "load").mockImplementation(() => undefined);
  const signedOut = vi.fn();
  window.addEventListener("duckets:signed-out", signedOut);
  localStorage.clear();
  window.history.replaceState({}, "", path);
  vi.stubGlobal("fetch", vi.fn().mockResolvedValue(
    Response.json(
      { error: { code: "sign_in_required", message: "server text" } },
      { status: 401 },
    ),
  ));

  await expect(api.get("/api/x")).rejects.toMatchObject({ code: "sign_in_required" });

  window.removeEventListener("duckets:signed-out", signedOut);
  expect(load).toHaveBeenCalledExactlyOnceWith(loaded);
  expect(signedOut).toHaveBeenCalledOnce();
  expect(localStorage.getItem(client.authChangeStorageKey)).not.toBeNull();
});

test("a signed_out response does not leave a public invite screen", async () => {
  const reload = vi.spyOn(pageNavigation, "reload").mockImplementation(() => undefined);
  window.history.replaceState({}, "", "/invite/private-token");
  vi.stubGlobal("fetch", vi.fn().mockResolvedValue(
    Response.json(
      { error: { code: "signed_out", message: "server text" } },
      { status: 401 },
    ),
  ));

  await expect(api.get("/api/auth/invite/private-token")).rejects.toMatchObject({
    code: "signed_out",
  });

  expect(reload).toHaveBeenCalledOnce();
});

test("a signed_out recheck preserves an existing sign-in next destination", async () => {
  const reload = vi.spyOn(pageNavigation, "reload").mockImplementation(() => undefined);
  window.history.replaceState({}, "", "/sign-in?next=%2Fh%2Fknown%2Faccounts");
  vi.stubGlobal("fetch", vi.fn().mockResolvedValue(
    Response.json(
      { error: { code: "signed_out", message: "server text" } },
      { status: 401 },
    ),
  ));

  await expect(api.get("/api/auth/state")).rejects.toMatchObject({ code: "signed_out" });

  expect(reload).toHaveBeenCalledOnce();
});

test("a destination with only a new fragment reloads", () => {
  const reload = vi.spyOn(pageNavigation, "reload").mockImplementation(() => undefined);
  const assign = vi.spyOn(pageNavigation, "assign").mockImplementation(() => undefined);
  window.history.replaceState({}, "", "/h/known#old");

  pageNavigation.load("/h/known#new");

  expect(reload).toHaveBeenCalledOnce();
  expect(assign).not.toHaveBeenCalled();
});

test("a different checked destination is assigned without its fragment", () => {
  const reload = vi.spyOn(pageNavigation, "reload").mockImplementation(() => undefined);
  const assign = vi.spyOn(pageNavigation, "assign").mockImplementation(() => undefined);
  window.history.replaceState({}, "", "/h/known");

  pageNavigation.load("/h/other#section");

  expect(assign).toHaveBeenCalledWith("/h/other");
  expect(reload).not.toHaveBeenCalled();
});

test("a navigation target outside the current origin is rejected", () => {
  const reload = vi.spyOn(pageNavigation, "reload").mockImplementation(() => undefined);
  const assign = vi.spyOn(pageNavigation, "assign").mockImplementation(() => undefined);

  expect(() => pageNavigation.load("https://example.invalid/h/other")).toThrow(
    "Page navigation must stay on the current origin",
  );
  expect(assign).not.toHaveBeenCalled();
  expect(reload).not.toHaveBeenCalled();
});

test("a page leaving keeps the first navigation destination", () => {
  const reload = vi.spyOn(pageNavigation, "reload").mockImplementation(() => undefined);
  const assign = vi.spyOn(pageNavigation, "assign").mockImplementation(() => undefined);
  window.history.replaceState({}, "", "/h/known");

  pageNavigation.load("/h/other");
  pageNavigation.load("/h/final");

  expect(assign).toHaveBeenCalledOnce();
  expect(assign).toHaveBeenCalledWith("/h/other");
  expect(reload).not.toHaveBeenCalled();
});

test("a step started after sign-out sends no request or confirmation", async () => {
  const fetch = vi.fn();
  const confirmation = vi.fn();
  vi.stubGlobal("fetch", fetch);
  vi.spyOn(pageNavigation, "reload").mockImplementation(() => undefined);
  window.addEventListener("duckets:confirm-required", confirmation);
  pageNavigation.load();

  await expect(api.get("/api/x")).rejects.toThrow("Page is leaving");
  await expect(requestConfirmation()).rejects.toThrow("Page is leaving");

  expect(fetch).not.toHaveBeenCalled();
  expect(confirmation).not.toHaveBeenCalled();
  window.removeEventListener("duckets:confirm-required", confirmation);
});

test("a normal sign-in failure stays on the current screen", async () => {
  window.history.replaceState({}, "", "/sign-in");
  vi.stubGlobal("fetch", vi.fn().mockResolvedValue(
    Response.json(
      { error: { code: "sign_in_failed", message: "server text" } },
      { status: 401 },
    ),
  ));

  await expect(api.send("POST", "/api/auth/sign-in", {})).rejects.toMatchObject({
    code: "sign_in_failed",
  });
  expect(window.location.pathname).toBe("/sign-in");
});

test("confirm_required opens one confirmation and retries the same request once", async () => {
  const fetch = vi.fn()
    .mockResolvedValueOnce(
      Response.json(
        { error: { code: "confirm_required", message: "confirm" } },
        { status: 403 },
      ),
    )
    .mockResolvedValueOnce(Response.json({ saved: true }));
  vi.stubGlobal("fetch", fetch);
  window.addEventListener(
    "duckets:confirm-required",
    ((event: CustomEvent<{ handled: boolean; resolve: () => void }>) => {
      event.detail.handled = true;
      event.detail.resolve();
    }) as EventListener,
    { once: true },
  );

  await expect(
    api.send<{ saved: boolean }>("POST", "/api/x", { value: 1 }),
  ).resolves.toEqual({ saved: true });

  expect(fetch).toHaveBeenCalledTimes(2);
  expect(fetch.mock.calls[1]).toEqual(fetch.mock.calls[0]);
});

test.each([
  ["the words it was given", needed`create the household "${"Maple Street"}"`],
  ["no words when it was given none", undefined],
])("the retry asks with %s", async (_name, what) => {
  vi.stubGlobal(
    "fetch",
    vi.fn().mockResolvedValue(
      Response.json(
        { error: { code: "confirm_required", message: "confirm" } },
        { status: 403 },
      ),
    ),
  );
  const asked: unknown[] = [];
  window.addEventListener(
    "duckets:confirm-required",
    ((event: CustomEvent<{ handled: boolean; what?: string; reject: (error: unknown) => void }>) => {
      event.detail.handled = true;
      asked.push(event.detail.what);
      event.detail.reject(new Error("cancelled"));
    }) as EventListener,
    { once: true },
  );

  await expect(api.send("POST", "/api/x", { value: 1 }, what)).rejects.toMatchObject({
    code: "confirm_required",
  });
  expect(asked).toEqual([what]);
});

test("a second confirm_required is returned without a second confirmation or retry", async () => {
  const confirmResponse = () =>
    Response.json(
      { error: { code: "confirm_required", message: "confirm" } },
      { status: 403 },
    );
  const fetch = vi.fn()
    .mockResolvedValueOnce(confirmResponse())
    .mockResolvedValueOnce(confirmResponse())
    .mockResolvedValue(Response.json({ saved: true }));
  vi.stubGlobal("fetch", fetch);
  let prompts = 0;
  const confirm = (
    (event: CustomEvent<{ handled: boolean; resolve: () => void }>) => {
      prompts += 1;
      event.detail.handled = true;
      event.detail.resolve();
    }
  ) as EventListener;
  window.addEventListener("duckets:confirm-required", confirm);

  try {
    await expect(api.send("POST", "/api/x", { value: 1 })).rejects.toMatchObject({
      code: "confirm_required",
    });
    expect(prompts).toBe(1);
    expect(fetch).toHaveBeenCalledTimes(2);
  } finally {
    window.removeEventListener("duckets:confirm-required", confirm);
  }
});

test("a second confirm_required while one is being confirmed is refused, not shared", async () => {
  const requests = new Map<string, number>();
  const scriptedFetch = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const key = String(init?.body);
    const count = (requests.get(key) ?? 0) + 1;
    requests.set(key, count);
    return count === 1
      ? Response.json(
          { error: { code: "confirm_required", message: "confirm" } },
          { status: 403 },
        )
      : Response.json({ saved: key });
  });
  vi.stubGlobal("fetch", scriptedFetch);
  let prompts = 0;
  window.addEventListener(
    "duckets:confirm-required",
    ((event: CustomEvent<{ handled: boolean; resolve: () => void }>) => {
      prompts += 1;
      event.detail.handled = true;
      setTimeout(() => event.detail.resolve(), 0);
    }) as EventListener,
    { once: true },
  );

  await expect(
    Promise.allSettled([
      api.send("POST", "/api/x", { attempt: 1 }),
      api.send("POST", "/api/x", { attempt: 2 }),
    ]),
  ).resolves.toMatchObject([
    { status: "fulfilled", value: { saved: '{"attempt":1}' } },
    { status: "rejected", reason: { status: 403, code: "confirm_required" } },
  ]);
  expect(prompts).toBe(1);
  expect(scriptedFetch).toHaveBeenCalledTimes(3);
});

test("cancelling confirmation rejects the original error without retrying", async () => {
  const fetch = vi.fn().mockResolvedValue(
    Response.json(
      { error: { code: "confirm_required", message: "confirm" } },
      { status: 403 },
    ),
  );
  vi.stubGlobal("fetch", fetch);
  window.addEventListener(
    "duckets:confirm-required",
    ((event: CustomEvent<{ handled: boolean; reject: (error: unknown) => void }>) => {
      event.detail.handled = true;
      event.detail.reject(new Error("cancelled"));
    }) as EventListener,
    { once: true },
  );

  await expect(api.send("POST", "/api/x", { value: 1 })).rejects.toMatchObject({
    status: 403,
    code: "confirm_required",
  });
  expect(fetch).toHaveBeenCalledTimes(1);
});

test.each([
  ["a confirmation asked for after the page changed opens no dialog", "/", 0],
  ["a confirmation asked for after only the search changed still opens", "/households/new?x=1", 1],
])("%s", async (_name, movedTo, dialogs) => {
  window.history.replaceState({}, "", "/households/new");
  let answer!: (response: Response) => void;
  const fetch = vi.fn(
    () => new Promise<Response>((resolve) => {
      answer = resolve;
    }),
  );
  vi.stubGlobal("fetch", fetch);
  const opened = vi.fn(
    (event: CustomEvent<{ handled: boolean; reject: (error: unknown) => void }>) => {
      event.detail.handled = true;
      event.detail.reject(new Error("cancelled"));
    },
  );
  window.addEventListener("duckets:confirm-required", opened as unknown as EventListener);

  try {
    const action = api.send("POST", "/api/households", { name: "Made-up household" });
    const rejected = expect(action).rejects.toMatchObject({
      status: 403,
      code: "confirm_required",
    });
    window.history.pushState({}, "", movedTo);
    answer(
      Response.json(
        { error: { code: "confirm_required", message: "confirm" } },
        { status: 403 },
      ),
    );

    await rejected;
    expect(opened).toHaveBeenCalledTimes(dialogs);
    expect(fetch).toHaveBeenCalledTimes(1);
  } finally {
    window.removeEventListener("duckets:confirm-required", opened as unknown as EventListener);
  }
});

// An approval can arrive before the new page is drawn and closes the dialog.
test.each([
  ["left", () => window.history.pushState({}, "", "/")],
  [
    "left and come back to",
    () => {
      // What AuthGate reports for each page drawn. Optional, so that code keeping no count of
      // visits still runs here, and shows what it does: it sends.
      client.noteVisit?.("/");
      client.noteVisit?.("/households/new");
    },
  ],
])(
  "nothing is sent when the person has %s the page by the time it's approved",
  async (_name, leave) => {
    window.history.replaceState({}, "", "/households/new");
    const fetch = vi.fn()
      .mockResolvedValueOnce(
        Response.json(
          { error: { code: "confirm_required", message: "confirm" } },
          { status: 403 },
        ),
      )
      .mockResolvedValue(Response.json({ saved: true }));
    vi.stubGlobal("fetch", fetch);
    const approveAfterLeaving = ((event: CustomEvent<{ handled: boolean; resolve: () => void }>) => {
      event.detail.handled = true;
      leave();
      event.detail.resolve();
    }) as EventListener;
    window.addEventListener("duckets:confirm-required", approveAfterLeaving);

    try {
      await expect(api.send("POST", "/api/households", {})).rejects.toMatchObject({
        status: 403,
        code: "confirm_required",
      });
      expect(fetch).toHaveBeenCalledTimes(1);

      // A request goes again only when this resolves.
      window.history.replaceState({}, "", "/households/new");
      await expect(requestConfirmation()).rejects.toThrow("Confirmation discarded");
    } finally {
      window.removeEventListener("duckets:confirm-required", approveAfterLeaving);
    }
  },
);

test("a 503 household_unavailable is returned without confirmation or replay", async () => {
  const fetch = vi.fn().mockResolvedValue(
    Response.json(
      { error: { code: "household_unavailable", message: "server text" } },
      { status: 503 },
    ),
  );
  const confirmation = vi.fn();
  vi.stubGlobal("fetch", fetch);
  window.addEventListener("duckets:confirm-required", confirmation);

  await expect(api.send("POST", "/api/households/known/open", {})).rejects.toMatchObject({
    status: 503,
    code: "household_unavailable",
  });

  expect(fetch).toHaveBeenCalledTimes(1);
  expect(confirmation).not.toHaveBeenCalled();
  window.removeEventListener("duckets:confirm-required", confirmation);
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

test("api.household uploads a file's bytes as they are", async () => {
  const fetch = vi.fn(
    async (_input: RequestInfo | URL, _init?: RequestInit) => Response.json({ added: 1 }),
  );
  vi.stubGlobal("fetch", fetch);
  const bytes = new Uint8Array([0xef, 0xbb, 0xbf, 0x61]).buffer;

  await expect(
    api.household("a/b c").upload("/imports/snapshot?commit=true", bytes),
  ).resolves.toEqual({ added: 1 });

  expect(fetch).toHaveBeenCalledExactlyOnceWith(
    "/api/households/a%2Fb%20c/imports/snapshot?commit=true",
    {
      method: "POST",
      headers: { "X-Duckets-Request": "1", "Content-Type": "text/csv" },
      body: bytes,
    },
  );
  expect(() => api.household("a").upload("/../b/imports", bytes)).toThrow();
  expect(fetch).toHaveBeenCalledTimes(1);
});

test("an upload stops with the page, like every request", async () => {
  vi.stubGlobal("fetch", vi.fn());
  pageNavigation.leave();

  await expect(
    api.household("a").upload("/imports/snapshot", new ArrayBuffer(1)),
  ).rejects.toThrow("Page is leaving");
  expect(fetch).not.toHaveBeenCalled();
});

const mistake = { line: 4, message: "Units isn't a plain number." };

function refuseWith(error: object, status = 422) {
  vi.stubGlobal("fetch", vi.fn(async () => Response.json({ error }, { status })));
}

test("a file's mistakes come with their lines and how many there are", async () => {
  refuseWith({ code: "invalid_snapshot", message: "m", lines: [mistake], total: 123 });

  const result = api.household("a").upload("/imports/snapshot", new ArrayBuffer(1));

  await expect(result).rejects.toBeInstanceOf(client.FileMistakes);
  await expect(result).rejects.toBeInstanceOf(ApiError);
  await expect(result).rejects.toMatchObject({
    status: 422,
    code: "invalid_snapshot",
    message: "m",
    lines: [mistake],
    total: 123,
  });
});

test.each([
  ["another code", { code: "invalid", lines: [mistake], total: 1 }, 422],
  ["another status", { code: "invalid_snapshot", lines: [mistake], total: 1 }, 409],
  ["no lines", { code: "invalid_snapshot", total: 1 }, 422],
  ["lines that aren't a list", { code: "invalid_snapshot", lines: "4", total: 1 }, 422],
  ["a line that's nothing", { code: "invalid_snapshot", lines: [null], total: 1 }, 422],
  ["part of a line's number", { code: "invalid_snapshot", lines: [{ ...mistake, line: 1.5 }], total: 1 }, 422],
  ["a line without words", { code: "invalid_snapshot", lines: [mistake, { line: 4 }], total: 2 }, 422],
  ["no total", { code: "invalid_snapshot", lines: [mistake] }, 422],
])("%s is a plain error, not a file's mistakes", async (_name, error, status) => {
  refuseWith({ message: "m", ...error }, status);

  const caught = await api.get("/api/x").catch((reason: unknown) => reason);

  expect(caught).toBeInstanceOf(ApiError);
  expect(caught).not.toBeInstanceOf(client.FileMistakes);
  expect(caught).toMatchObject({ status, code: error.code, message: "m" });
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
