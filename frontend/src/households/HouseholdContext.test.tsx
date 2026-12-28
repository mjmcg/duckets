import { notifyManager, onlineManager, QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import type { ReactNode } from "react";
import { Link, MemoryRouter, Route, Routes } from "react-router";
import { afterEach, beforeEach, expect, test, vi } from "vitest";
import { SignOutProvider } from "../auth/SignOutButton";
import {
  HouseholdLayout,
  householdKey,
  householdPath,
  refetchAfterWrite,
} from "./HouseholdContext";

type Household = { id: string; name: string };

function householdResponse(households: Household[]) {
  return Response.json({ households });
}

function deferred<T>() {
  let resolve!: (value: T) => void;
  const promise = new Promise<T>((complete) => {
    resolve = complete;
  });
  return { promise, resolve };
}

function renderLayout(
  path: string,
  page: ReactNode = <h1>Household page</h1>,
  households?: Household[],
) {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  if (households) {
    queryClient.setQueryData(["households"], { households });
  }

  render(
    <QueryClientProvider client={queryClient}>
      <MemoryRouter initialEntries={[path]}>
        <SignOutProvider>
          <Routes>
            <Route path="/h/:householdId" element={<HouseholdLayout />}>
              <Route index element={page} />
            </Route>
          </Routes>
        </SignOutProvider>
      </MemoryRouter>
    </QueryClientProvider>,
  );

  return queryClient;
}

beforeEach(() => {
  localStorage.clear();
  onlineManager.setOnline(true);
});

afterEach(() => {
  onlineManager.setOnline(true);
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

test("householdPath encodes the id and joins the path", () => {
  expect(householdPath("a/b c")).toBe("/h/a%2Fb%20c");
  expect(householdPath("a/b c", "/accounts")).toBe("/h/a%2Fb%20c/accounts");
});

test("householdPath refuses a path without a leading slash", () => {
  expect(() => householdPath("a", "accounts")).toThrow();
});

test.each([
  "/../bbbbbbbbbbbbbbbb/accounts",
  "/%2e%2e/accounts",
  "/%2E%2E/accounts",
  "/.\t./accounts",
  "/./x/../../y",
  "/accounts/../../outside?next=/h/b",
  "/accounts/../../outside#next",
  "/accounts\\details",
  "/accounts/%2fdetails",
  "/accounts/%2Fdetails",
  "/accounts/%5cdetails",
  "/accounts/%5Cdetails",
])("householdPath refuses an unsafe path segment in %s", (path) => {
  expect(() => householdPath("aaaaaaaaaaaaaaaa", path)).toThrow();
});

test.each([
  ["/./accounts", "/h/a/accounts"],
  ["/accounts/../details", "/h/a/details"],
  ["/accounts?x=1", "/h/a/accounts?x=1"],
  ["/accounts#details", "/h/a/accounts#details"],
])("householdPath normalizes %s inside the household", (path, expected) => {
  expect(householdPath("a", path)).toBe(expected);
});

test("householdPath refuses ids that encode as path segments without a name", () => {
  for (const id of ["", ".", ".."]) {
    expect(() => householdPath(id)).toThrow();
  }
});

test("householdPath keeps encoded dots and tabs inside one id segment", () => {
  expect(householdPath("a%2eb\tc", "/accounts")).toBe(
    "/h/a%252eb%09c/accounts",
  );
  expect(householdPath("a%2eb\tc", "/")).toBe("/h/a%252eb%09c");
});

test("householdKey starts with the household and its id", () => {
  expect(householdKey("a", "probe", 2)).toEqual(["household", "a", "probe", 2]);
});

test.each(["../x", "0123456789abcdef"])(
  "unknown household id %s shows the not-found message and makes no household request",
  async (id) => {
    const fetch = vi.fn(
      async (_input: RequestInfo | URL, _init?: RequestInit) =>
        householdResponse([{ id: "known", name: "Known" }]),
    );
    vi.stubGlobal("fetch", fetch);

    renderLayout(householdPath(id));

    expect(
      await screen.findByRole("heading", { name: "No such household" }),
    ).not.toBeNull();
    const choose = screen.getByRole("link", { name: "Choose a household" });
    expect(choose.getAttribute("href")).toBe("/");
    // Looks like a link, with room to tap.
    expect([...choose.classList]).toEqual(expect.arrayContaining(["text-link", "min-h-control"]));
    expect(fetch).toHaveBeenCalledTimes(1);
    expect(fetch.mock.lastCall?.[0]).toBe("/api/households");
  },
);

test("a malformed id (/h/%E0%A4%A) shows the not-found message", async () => {
  const fetch = vi.fn(
    async (_input: RequestInfo | URL, _init?: RequestInit) =>
      householdResponse([{ id: "known", name: "Known" }]),
  );
  vi.stubGlobal("fetch", fetch);

  renderLayout("/h/%E0%A4%A");

  expect(
    await screen.findByRole("heading", { name: "No such household" }),
  ).not.toBeNull();
  expect(fetch).toHaveBeenCalledTimes(1);
  expect(fetch.mock.lastCall?.[0]).toBe("/api/households");
});

test("a failed list shows the message and Try again refetches", async () => {
  const user = userEvent.setup();
  const fetch = vi
    .fn()
    .mockResolvedValueOnce(
      Response.json(
        { error: { code: "household_unavailable", message: "Unavailable" } },
        { status: 503 },
      ),
    )
    .mockResolvedValueOnce(householdResponse([{ id: "known", name: "Known" }]));
  vi.stubGlobal("fetch", fetch);

  renderLayout("/h/known");

  expect(
    await screen.findByText("Duckets can't read the household list."),
  ).not.toBeNull();
  await user.click(screen.getByRole("button", { name: "Try again" }));
  expect(await screen.findByRole("heading", { name: "Household page" })).not.toBeNull();
  expect(fetch.mock.calls.length).toBeGreaterThanOrEqual(2);
  expect(fetch.mock.calls.every(([path]) => path === "/api/households")).toBe(true);
});

test("a held re-read keeps a failed list visible and disables Try again", async () => {
  const user = userEvent.setup();
  const reread = deferred<Response>();
  const fetch = vi
    .fn()
    .mockResolvedValueOnce(
      Response.json(
        { error: { code: "household_unavailable", message: "Unavailable" } },
        { status: 503 },
      ),
    )
    .mockImplementationOnce(() => reread.promise);
  vi.stubGlobal("fetch", fetch);

  renderLayout("/h/known");

  const failure = await screen.findByText("Duckets can't read the household list.");
  const retry = screen.getByRole("button", { name: "Try again" });
  await user.click(retry);

  expect(screen.getByText("Duckets can't read the household list.")).toBe(failure);
  expect(retry).toHaveProperty("disabled", true);
  expect(retry.textContent).toBe("Trying again…");
  expect(retry.querySelector("svg")).not.toBeNull();
  expect(fetch).toHaveBeenCalledTimes(2);
  await act(async () => {
    reread.resolve(householdResponse([{ id: "known", name: "Known" }]));
  });
});

test("an offline retry stays visible and disabled until the read succeeds", async () => {
  const user = userEvent.setup();
  const fetch = vi
    .fn()
    .mockResolvedValueOnce(
      Response.json(
        { error: { code: "household_unavailable", message: "Unavailable" } },
        { status: 503 },
      ),
    )
    .mockResolvedValueOnce(householdResponse([{ id: "known", name: "Known" }]));
  vi.stubGlobal("fetch", fetch);

  renderLayout("/h/known");

  const failure = await screen.findByText("Duckets can't read the household list.");
  act(() => onlineManager.setOnline(false));
  await user.click(screen.getByRole("button", { name: "Try again" }));

  expect(screen.getByText("Duckets can't read the household list.")).toBe(failure);
  expect(screen.getByRole("button", { name: "Try again" })).toHaveProperty(
    "disabled",
    true,
  );
  expect(fetch).toHaveBeenCalledTimes(1);

  act(() => onlineManager.setOnline(true));
  expect(await screen.findByRole("heading", { name: "Household page" })).not.toBeNull();
  expect(fetch.mock.calls.length).toBeGreaterThanOrEqual(2);
});

test("two Try again clicks join the same pending list read", async () => {
  const reread = deferred<Response>();
  const fetch = vi
    .fn()
    .mockResolvedValueOnce(
      Response.json(
        { error: { code: "household_unavailable", message: "Unavailable" } },
        { status: 503 },
      ),
    )
    .mockImplementation(() => reread.promise);
  vi.stubGlobal("fetch", fetch);

  renderLayout(
    "/h/0123456789abcdef",
    <h1>Household page</h1>,
    [{ id: "known", name: "Known" }],
  );

  const retry = await screen.findByRole("button", { name: "Try again" });
  act(() => {
    fireEvent.click(retry);
    fireEvent.click(retry);
  });

  await waitFor(() => expect(fetch).toHaveBeenCalledTimes(2));
  await act(async () => {
    reread.resolve(
      householdResponse([{ id: "known", name: "Known" }]),
    );
  });
});

test("the list shows a loading state until it is ready", async () => {
  const request = deferred<Response>();
  const fetch = vi.fn(() => request.promise);
  vi.stubGlobal("fetch", fetch);

  renderLayout("/h/known");

  expect(screen.getByText("Loading…")).not.toBeNull();
  await act(async () => {
    request.resolve(householdResponse([{ id: "known", name: "Known" }]));
  });
  expect(await screen.findByRole("heading", { name: "Household page" })).not.toBeNull();
});

test("an unlisted id waits for a list refresh before not found", async () => {
  const refresh = deferred<Response>();
  vi.stubGlobal("fetch", vi.fn(() => refresh.promise));
  const listed = { id: "aaaaaaaaaaaaaaaa", name: "Listed" };

  renderLayout("/h/bbbbbbbbbbbbbbbb", undefined, [listed]);

  expect(screen.getByText("Loading…")).not.toBeNull();
  expect(screen.queryByRole("heading", { name: "No such household" })).toBeNull();
  await act(async () => {
    refresh.resolve(householdResponse([listed]));
  });
  expect(await screen.findByRole("heading", { name: "No such household" })).not.toBeNull();
});

test("an unlisted id while offline shows the can't-read panel", async () => {
  const refresh = deferred<Response>();
  const fetch = vi.fn(() => refresh.promise);
  vi.stubGlobal("fetch", fetch);
  onlineManager.setOnline(false);

  const listed = { id: "aaaaaaaaaaaaaaaa", name: "Listed" };
  const missing = { id: "bbbbbbbbbbbbbbbb", name: "New household" };
  renderLayout("/h/bbbbbbbbbbbbbbbb", undefined, [listed]);

  expect(screen.getByText("Duckets can't read the household list.")).not.toBeNull();
  expect(screen.getByRole("button", { name: "Try again" })).toHaveProperty("disabled", true);
  expect(screen.queryByRole("heading", { name: "No such household" })).toBeNull();
  expect(fetch).not.toHaveBeenCalled();

  act(() => onlineManager.setOnline(true));
  expect(await screen.findByText("Loading…")).not.toBeNull();
  await act(async () => {
    refresh.resolve(householdResponse([listed, missing]));
  });
  expect(await screen.findByRole("heading", { name: "Household page" })).not.toBeNull();
});

test("a listed household stays visible when its list refresh pauses offline", async () => {
  const listed = { id: "aaaaaaaaaaaaaaaa", name: "Listed" };
  const fetch = vi.fn(async () => householdResponse([listed]));
  vi.stubGlobal("fetch", fetch);
  const queryClient = renderLayout("/h/aaaaaaaaaaaaaaaa");

  expect(await screen.findByRole("heading", { name: "Household page" })).not.toBeNull();
  await act(async () => {
    onlineManager.setOnline(false);
    await queryClient.refetchQueries({ queryKey: ["households"] });
    // Let React Query deliver the paused state to the layout before checking the DOM.
    await new Promise<void>((resolve) => notifyManager.schedule(resolve));
  });

  expect(queryClient.getQueryState(["households"])?.fetchStatus).toBe("paused");
  expect(screen.queryByText("Duckets can't read the household list.")).toBeNull();
  expect(screen.getByRole("heading", { name: "Household page" })).not.toBeNull();
});

test("a paused refresh isn't a successful one", async () => {
  const fetch = vi.fn(async () => householdResponse([{ id: "known", name: "Known" }]));
  vi.stubGlobal("fetch", fetch);
  const queryClient = renderLayout("/h/known");
  expect(await screen.findByRole("heading", { name: "Household page" })).not.toBeNull();
  await waitFor(() =>
    expect(queryClient.getQueryState(["households"])?.fetchStatus).toBe("idle"),
  );
  const reads = fetch.mock.calls.length;

  let refreshed: boolean | undefined;
  act(() => onlineManager.setOnline(false));
  await act(async () => {
    refreshed = await refetchAfterWrite(queryClient, ["households"]);
  });

  expect(queryClient.getQueryState(["households"])?.fetchStatus).toBe("paused");
  expect(fetch).toHaveBeenCalledTimes(reads);
  expect(refreshed).toBe(false);
});

test("opening a household stores only its id", async () => {
  const fetch = vi.fn(async () =>
    householdResponse([{ id: "known/with-slash", name: "Do not store this name" }]),
  );
  vi.stubGlobal("fetch", fetch);

  renderLayout(householdPath("known/with-slash"));

  expect(await screen.findByRole("heading", { name: "Household page" })).not.toBeNull();
  await waitFor(() =>
    expect(localStorage.getItem("duckets.lastHousehold")).toBe("known/with-slash"),
  );
  expect(localStorage.length).toBe(1);
  expect(JSON.stringify({ ...localStorage })).not.toContain("Do not store this name");
});

test("a storage refusal does not prevent a household from opening", async () => {
  vi.spyOn(Storage.prototype, "getItem").mockImplementation(() => {
    throw new DOMException("Blocked", "SecurityError");
  });
  vi.spyOn(Storage.prototype, "setItem").mockImplementation(() => {
    throw new DOMException("Blocked", "SecurityError");
  });
  vi.stubGlobal(
    "fetch",
    vi.fn(async () => householdResponse([{ id: "known", name: "Known" }])),
  );

  renderLayout("/h/known");

  expect(await screen.findByRole("heading", { name: "Household page" })).not.toBeNull();
});

test("a failed refetch keeps a cached household list rendered", async () => {
  const fetch = vi
    .fn()
    .mockResolvedValueOnce(householdResponse([{ id: "known", name: "Known" }]))
    .mockResolvedValueOnce(
      Response.json(
        { error: { code: "household_unavailable", message: "Unavailable" } },
        { status: 503 },
      ),
    );
  vi.stubGlobal("fetch", fetch);
  const queryClient = renderLayout("/h/known");

  expect(await screen.findByRole("heading", { name: "Household page" })).not.toBeNull();
  await act(async () => {
    await queryClient.refetchQueries({ queryKey: ["households"] });
  });

  expect(screen.getByRole("heading", { name: "Household page" })).not.toBeNull();
  expect(screen.queryByText("Duckets can't read the household list.")).toBeNull();
});
