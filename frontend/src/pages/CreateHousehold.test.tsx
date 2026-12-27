import { onlineManager, QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { StrictMode } from "react";
import { MemoryRouter, Route, Routes, useLocation } from "react-router";
import { afterEach, beforeEach, expect, test, vi } from "vitest";
import { App } from "../App";
import { SignOutProvider } from "../auth/SignOutButton";
import { HouseholdLayout } from "../households/HouseholdContext";
import { CreateHousehold } from "./CreateHousehold";

type Household = { id: string; name: string };

function householdResponse(households: Household[]) {
  return Response.json({ households });
}

function unreadableResponse(status: number) {
  const response = new Response(null, { status });
  vi.spyOn(response, "json").mockRejectedValue(new TypeError("Body unavailable"));
  return response;
}

function deferred<T>() {
  let resolve!: (value: T) => void;
  const promise = new Promise<T>((complete) => {
    resolve = complete;
  });
  return { promise, resolve };
}

function renderCreate(strictMode = false, retry: false | number = false) {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry } },
  });

  function LocationPage() {
    const location = useLocation();
    // Without the end of the Household page's address: it's the only page of a household here.
    return <h1>{location.pathname.replace(/\/settings\/household$/, "")}</h1>;
  }

  const page = (
    <QueryClientProvider client={queryClient}>
      <MemoryRouter initialEntries={["/households/new"]}>
        <Routes>
          <Route path="/" element={<LocationPage />} />
          <Route path="/households/new" element={<CreateHousehold />} />
          <Route path="/h/:householdId/settings/household" element={<LocationPage />} />
        </Routes>
      </MemoryRouter>
    </QueryClientProvider>
  );
  render(strictMode ? <StrictMode>{page}</StrictMode> : page);

  return queryClient;
}

function renderCreateWithLayout() {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });

  function LocationPage() {
    const location = useLocation();
    return <p>{location.pathname}</p>;
  }

  render(
    <QueryClientProvider client={queryClient}>
      <MemoryRouter initialEntries={["/households/new"]}>
        <LocationPage />
        <SignOutProvider>
          <Routes>
            <Route path="/households/new" element={<CreateHousehold />} />
            <Route path="/h/:householdId" element={<HouseholdLayout />}>
              <Route path="settings/household" element={<h1>Household ready</h1>} />
            </Route>
          </Routes>
        </SignOutProvider>
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

function postCalls(fetch: ReturnType<typeof vi.fn>) {
  return fetch.mock.calls.filter(([, init]) => init?.method === "POST");
}

function listCalls(fetch: ReturnType<typeof vi.fn>) {
  return fetch.mock.calls.filter(
    ([input, init]) => String(input) === "/api/households" && init?.method !== "POST",
  );
}

// What the field itself says is wrong: undefined when nothing is.
function underTheName() {
  const name = screen.getByLabelText("Name");
  const ids = name.getAttribute("aria-describedby")?.split(" ") ?? [];
  const alert = ids
    .map((id) => document.getElementById(id))
    .find((words) => words?.getAttribute("role") === "alert");
  expect(name.getAttribute("aria-invalid")).toBe(alert ? "true" : null);
  return alert?.textContent;
}

beforeEach(() => {
  localStorage.clear();
});

afterEach(() => {
  onlineManager.setOnline(true);
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

test("create household validates the name and navigates to it", async () => {
  const user = userEvent.setup();
  const fetch = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    if (String(input) === "/api/households" && init?.method === "POST") {
      return Response.json({ id: "1111111111111111" }, { status: 201 });
    }
    if (String(input) === "/api/households") {
      return householdResponse([]);
    }
    throw new Error(`Unexpected request: ${String(input)}`);
  });
  vi.stubGlobal("fetch", fetch);
  renderCreate();

  await user.click(screen.getByRole("button", { name: "Create household" }));
  expect(underTheName()).toBe("Enter a name.");
  expect(document.activeElement).toBe(screen.getByLabelText("Name"));
  expect(postCalls(fetch)).toHaveLength(0);

  fireEvent.change(screen.getByLabelText("Name"), {
    target: { value: "😀".repeat(101) },
  });
  expect(underTheName()).toBeUndefined();
  await user.click(screen.getByRole("button", { name: "Create household" }));
  expect(underTheName()).toBe("Enter a name of 1 to 100 characters.");
  expect(postCalls(fetch)).toHaveLength(0);

  const validName = "😀".repeat(100);
  fireEvent.change(screen.getByLabelText("Name"), { target: { value: validName } });
  await user.click(screen.getByRole("button", { name: "Create household" }));

  expect(await screen.findByRole("heading", { name: "/h/1111111111111111" })).not.toBeNull();
  expect(postCalls(fetch)).toHaveLength(1);
  expect(postCalls(fetch)[0]?.[1]?.body).toBe(JSON.stringify({ name: validName }));
});

test("the name is trimmed before sending", async () => {
  const user = userEvent.setup();
  const fetch = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    if (init?.method === "POST") return Response.json({ id: "2222222222222222" }, { status: 201 });
    return householdResponse([]);
  });
  vi.stubGlobal("fetch", fetch);
  renderCreate();

  fireEvent.change(screen.getByLabelText("Name"), { target: { value: "  Everyday  " } });
  await user.click(screen.getByRole("button", { name: "Create household" }));

  expect(await screen.findByRole("heading", { name: "/h/2222222222222222" })).not.toBeNull();
  expect(postCalls(fetch)[0]?.[1]?.body).toBe(JSON.stringify({ name: "Everyday" }));
});

test("the confirmation says which household it creates", async () => {
  const user = userEvent.setup();
  vi.stubGlobal(
    "fetch",
    vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const path = String(input);
      if (path === "/api/auth/state") {
        return Response.json({ setup_needed: false, signed_in: true });
      }
      if (path === "/api/auth/me") {
        return Response.json({
          id: "user-1",
          email: "alex@example.test",
          display_name: "Alex",
          is_admin: false,
          has_password: true,
          totp_on: false,
        });
      }
      if (init?.method === "POST") {
        return Response.json(
          { error: { code: "confirm_required", message: "ignored" } },
          { status: 403 },
        );
      }
      return householdResponse([]);
    }),
  );
  window.history.replaceState({}, "", "/households/new");
  render(<App />);

  fireEvent.change(await screen.findByLabelText("Name"), {
    target: { value: " Maple\u2028Street " },
  });
  await user.click(screen.getByRole("button", { name: "Create household" }));

  await screen.findByRole("dialog", { name: "Confirm it's you" });
  expect(screen.getByText(/^This is needed to/).textContent).toBe(
    'This is needed to create the household "\u2068Maple Street\u2069".',
  );
  // Only the words change, not what's sent.
  expect(postCalls(vi.mocked(fetch))[0]?.[1]?.body).toBe(
    JSON.stringify({ name: "Maple\u2028Street" }),
  );
});

test("create still navigates after StrictMode replays its effect", async () => {
  const user = userEvent.setup();
  const fetch = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    if (init?.method === "POST") {
      return Response.json({ id: "3333333333333333" }, { status: 201 });
    }
    if (String(input) === "/api/households") return householdResponse([]);
    throw new Error(`Unexpected request: ${String(input)}`);
  });
  vi.stubGlobal("fetch", fetch);
  renderCreate(true);

  await user.type(screen.getByLabelText("Name"), "Strict mode");
  await user.click(screen.getByRole("button", { name: "Create household" }));

  expect(
    await screen.findByRole("heading", { name: "/h/3333333333333333" }),
  ).not.toBeNull();
});

test("while a household is created, its name can't change and the button says so", async () => {
  const user = userEvent.setup();
  const answer = deferred<Response>();
  vi.stubGlobal(
    "fetch",
    vi.fn(async (_input: RequestInfo | URL, init?: RequestInit) =>
      init?.method === "POST" ? answer.promise : householdResponse([]),
    ),
  );
  renderCreate();
  const name = screen.getByLabelText<HTMLInputElement>("Name");
  const create = screen.getByRole<HTMLButtonElement>("button", { name: "Create household" });
  await user.type(name, "Everyday{Enter}");

  await waitFor(() => expect(create.textContent).toBe("Creating…"));
  expect(create.disabled).toBe(true);
  expect(create.querySelector("svg")).not.toBeNull();
  await user.type(name, "x");
  expect(name).toMatchObject({ readOnly: true, value: "Everyday" });

  await act(async () =>
    answer.resolve(
      Response.json({ error: { code: "household_name_taken", message: "" } }, { status: 409 }),
    ),
  );
  expect(create.textContent).toBe("Create household");
  expect(create.disabled).toBe(false);
  expect(name.readOnly).toBe(false);
});

test("a taken name shows the fixed message", async () => {
  const user = userEvent.setup();
  const fetch = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    if (init?.method === "POST") {
      return Response.json(
        { error: { code: "household_name_taken", message: "Taken" } },
        { status: 409 },
      );
    }
    return householdResponse([]);
  });
  vi.stubGlobal("fetch", fetch);
  renderCreate();

  fireEvent.change(screen.getByLabelText("Name"), { target: { value: "Shared" } });
  await user.click(screen.getByRole("button", { name: "Create household" }));

  await screen.findByRole("alert");
  expect(underTheName()).toBe("Another household already has that name. Use a different one.");
  expect(document.activeElement).toBe(screen.getByLabelText("Name"));
  expect(listCalls(fetch)).toHaveLength(1);
  expect(screen.queryByText("Shared")).toBeNull();
  await user.type(screen.getByLabelText("Name"), "2");
  expect(underTheName()).toBeUndefined();
});

test("a failed create shows the fixed message without the name", async () => {
  const user = userEvent.setup();
  const fetch = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    if (init?.method === "POST") {
      return Response.json(
        { error: { code: "household_unavailable", message: "Do not show Private" } },
        { status: 503 },
      );
    }
    return householdResponse([]);
  });
  vi.stubGlobal("fetch", fetch);
  renderCreate();

  fireEvent.change(screen.getByLabelText("Name"), { target: { value: "Private name" } });
  await user.click(screen.getByRole("button", { name: "Create household" }));

  expect(
    await screen.findByText("The household couldn't be created. Try again."),
  ).not.toBeNull();
  expect(underTheName()).toBeUndefined(); // it isn't about the name
  expect(listCalls(fetch)).toHaveLength(2);
  expect(screen.queryByText("Private name")).toBeNull();
  expect(screen.getByRole("button", { name: "Create household" })).not.toHaveProperty("disabled", true);
});

test("a hidden name character has its own message and is not sent", async () => {
  const user = userEvent.setup();
  const fetch = vi.fn(async () => householdResponse([]));
  vi.stubGlobal("fetch", fetch);
  renderCreate();

  fireEvent.change(screen.getByLabelText("Name"), {
    target: { value: "A\u200b household" },
  });
  await user.click(screen.getByRole("button", { name: "Create household" }));

  expect(underTheName()).toBe("Names can't contain hidden or control characters.");
  expect(postCalls(fetch)).toHaveLength(0);
});

test("a server invalid response shows the combined name message without a re-read", async () => {
  const user = userEvent.setup();
  const fetch = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    if (init?.method === "POST") {
      return Response.json(
        { error: { code: "invalid", message: "Invalid" } },
        { status: 422 },
      );
    }
    return householdResponse([]);
  });
  vi.stubGlobal("fetch", fetch);
  renderCreate();

  await user.type(screen.getByLabelText("Name"), "A name");
  await user.click(screen.getByRole("button", { name: "Create household" }));

  await screen.findByRole("alert");
  expect(underTheName()).toBe(
    "Enter a name of 1 to 100 characters, without hidden or control characters.",
  );
  expect(listCalls(fetch)).toHaveLength(1);
});

test.each([409, 422])(
  "an unreadable %s response keeps the known status and does not re-read",
  async (status) => {
    const user = userEvent.setup();
    const fetch = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      if (init?.method === "POST") return unreadableResponse(status);
      return householdResponse([{ id: "existing", name: "Existing" }]);
    });
    vi.stubGlobal("fetch", fetch);
    renderCreate();

    await user.type(screen.getByLabelText("Name"), "Certain");
    await user.click(screen.getByRole("button", { name: "Create household" }));

    expect(
      await screen.findByText("The household couldn't be created. Try again."),
    ).not.toBeNull();
    expect(listCalls(fetch)).toHaveLength(1);
  },
);

test("a network error re-reads the list and finds a NFC-insensitive name", async () => {
  const user = userEvent.setup();
  let listRequestCount = 0;
  const fetch = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    if (init?.method === "POST") throw new TypeError("Network unavailable");
    if (String(input) === "/api/households") {
      listRequestCount += 1;
      return listRequestCount === 1
        ? householdResponse([{ id: "existing", name: "Existing" }])
        : householdResponse([
            { id: "existing", name: "Existing" },
            { id: "abcdef0123456789", name: "CAF\u00c9 PLAN" },
          ]);
    }
    throw new Error(`Unexpected request: ${String(input)}`);
  });
  vi.stubGlobal("fetch", fetch);
  const queryClient = renderCreate();
  await waitFor(() =>
    expect(queryClient.getQueryData(["households"])).toEqual({
      households: [{ id: "existing", name: "Existing" }],
    }),
  );

  await user.type(screen.getByLabelText("Name"), "Cafe\u0301 plan");
  await user.click(screen.getByRole("button", { name: "Create household" }));

  expect(await screen.findByRole("heading", { name: "/h/abcdef0123456789" })).not.toBeNull();
  expect(listRequestCount).toBe(2);
});

test("a network error with no matching household shows the existing failure", async () => {
  const user = userEvent.setup();
  let listRequestCount = 0;
  const fetch = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    if (init?.method === "POST") throw new TypeError("Network unavailable");
    if (String(input) === "/api/households") {
      listRequestCount += 1;
      return householdResponse([{ id: "existing", name: "Existing" }]);
    }
    throw new Error(`Unexpected request: ${String(input)}`);
  });
  vi.stubGlobal("fetch", fetch);
  const queryClient = renderCreate();
  await waitFor(() =>
    expect(queryClient.getQueryData(["households"])).toEqual({
      households: [{ id: "existing", name: "Existing" }],
    }),
  );

  await user.type(screen.getByLabelText("Name"), "Not listed");
  await user.click(screen.getByRole("button", { name: "Create household" }));

  expect(
    await screen.findByText("The household couldn't be created. Try again."),
  ).not.toBeNull();
  expect(listRequestCount).toBe(2);
});

test("an uncertain create never opens an older household with the same name", async () => {
  const user = userEvent.setup();
  let listRequestCount = 0;
  const fetch = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    if (init?.method === "POST") throw new TypeError("Network unavailable");
    if (String(input) === "/api/households") {
      listRequestCount += 1;
      return householdResponse([{ id: "aaaaaaaaaaaaaaaa", name: "Same name" }]);
    }
    throw new Error(`Unexpected request: ${String(input)}`);
  });
  vi.stubGlobal("fetch", fetch);
  const queryClient = renderCreate();
  await waitFor(() =>
    expect(queryClient.getQueryData(["households"])).toEqual({
      households: [{ id: "aaaaaaaaaaaaaaaa", name: "Same name" }],
    }),
  );

  await user.type(screen.getByLabelText("Name"), "same name");
  await user.click(screen.getByRole("button", { name: "Create household" }));

  expect(
    await screen.findByText("The household couldn't be created. Try again."),
  ).not.toBeNull();
  expect(screen.queryByRole("heading", { name: "/h/aaaaaaaaaaaaaaaa" })).toBeNull();
  expect(listRequestCount).toBe(2);
});

test("an uncertain create requires exactly one new matching id", async () => {
  const user = userEvent.setup();
  let listRequestCount = 0;
  const fetch = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    if (init?.method === "POST") {
      return Response.json(
        { error: { code: "household_unavailable", message: "Unavailable" } },
        { status: 503 },
      );
    }
    if (String(input) === "/api/households") {
      listRequestCount += 1;
      return listRequestCount === 1
        ? householdResponse([{ id: "existing", name: "Existing" }])
        : householdResponse([
            { id: "existing", name: "Existing" },
            { id: "aaaaaaaaaaaaaaaa", name: "New name" },
            { id: "bbbbbbbbbbbbbbbb", name: "NEW NAME" },
          ]);
    }
    throw new Error(`Unexpected request: ${String(input)}`);
  });
  vi.stubGlobal("fetch", fetch);
  const queryClient = renderCreate();
  await waitFor(() => expect(queryClient.getQueryData(["households"])).not.toBeUndefined());

  await user.type(screen.getByLabelText("Name"), "new name");
  await user.click(screen.getByRole("button", { name: "Create household" }));

  expect(
    await screen.findByText("The household couldn't be created. Try again."),
  ).not.toBeNull();
  expect(listRequestCount).toBe(2);
});

test("re-reads the list while offline after an uncertain create with none loaded", async () => {
  const user = userEvent.setup();
  const initialList = deferred<Response>();
  const refresh = deferred<Response>();
  let listRequestCount = 0;
  const fetch = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    if (init?.method === "POST") throw new TypeError("Network unavailable");
    if (String(input) === "/api/households") {
      listRequestCount += 1;
      return listRequestCount === 1 ? initialList.promise : refresh.promise;
    }
    throw new Error(`Unexpected request: ${String(input)}`);
  });
  vi.stubGlobal("fetch", fetch);
  renderCreate();
  await waitFor(() => expect(listRequestCount).toBe(1));
  act(() => onlineManager.setOnline(false));

  await user.type(screen.getByLabelText("Name"), "Created before read");
  const create = screen.getByRole("button", { name: "Create household" });
  await user.click(create);
  await waitFor(() => expect(listRequestCount).toBe(2));
  expect((await screen.findByRole("alert")).textContent).toBe(
    "The household couldn't be created. Try again.",
  );
  expect(create).toHaveProperty("disabled", false);

  await act(async () => {
    refresh.resolve(
      householdResponse([{ id: "aaaaaaaaaaaaaaaa", name: "Created before read" }]),
    );
  });
  expect(await screen.findByRole("link", { name: "Cancel" })).not.toBeNull();
  await act(async () => {
    initialList.resolve(householdResponse([]));
  });
  expect(screen.getByRole("link", { name: "Cancel" })).not.toBeNull();
  expect(screen.queryByRole("heading", { name: "/h/aaaaaaaaaaaaaaaa" })).toBeNull();
});

test("an uncertain create retries a failed recovery list read and finds the household", async () => {
  const user = userEvent.setup();
  let listRequestCount = 0;
  act(() => onlineManager.setOnline(true));
  const fetch = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    if (init?.method === "POST") return unreadableResponse(201);
    if (String(input) === "/api/households") {
      listRequestCount += 1;
      if (listRequestCount === 2) throw new TypeError("Transient list failure");
      return householdResponse(
        listRequestCount === 1
          ? [{ id: "aaaaaaaaaaaaaaaa", name: "Existing" }]
          : [
              { id: "aaaaaaaaaaaaaaaa", name: "Existing" },
              { id: "bbbbbbbbbbbbbbbb", name: "Saved household" },
            ],
      );
    }
    throw new Error(`Unexpected request: ${String(input)}`);
  });
  vi.stubGlobal("fetch", fetch);
  renderCreate(false, 1);
  await screen.findByRole("link", { name: "Cancel" });

  await user.type(screen.getByLabelText("Name"), "Saved household");
  await user.click(screen.getByRole("button", { name: "Create household" }));

  expect(
    await screen.findByRole("heading", { name: "/h/bbbbbbbbbbbbbbbb" }, { timeout: 3000 }),
  ).not.toBeNull();
  expect(listRequestCount).toBe(3);
});

test("a cached-list recovery that starts offline retries after reconnecting", async () => {
  const user = userEvent.setup();
  const firstRecovery = deferred<Response>();
  let listRequestCount = 0;
  const fetch = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    if (init?.method === "POST") throw new TypeError("Network unavailable");
    if (String(input) === "/api/households") {
      listRequestCount += 1;
      if (listRequestCount === 1) {
        return householdResponse([{ id: "aaaaaaaaaaaaaaaa", name: "Existing" }]);
      }
      if (listRequestCount === 2) return firstRecovery.promise;
      return householdResponse([
        { id: "aaaaaaaaaaaaaaaa", name: "Existing" },
        { id: "bbbbbbbbbbbbbbbb", name: "Saved while offline" },
      ]);
    }
    throw new Error(`Unexpected request: ${String(input)}`);
  });
  vi.stubGlobal("fetch", fetch);
  renderCreate(false, 1);
  await screen.findByRole("link", { name: "Cancel" });
  act(() => onlineManager.setOnline(false));

  await user.type(screen.getByLabelText("Name"), "Saved while offline");
  await user.click(screen.getByRole("button", { name: "Create household" }));
  await waitFor(() => expect(listRequestCount).toBe(2));

  act(() => onlineManager.setOnline(true));
  await act(async () => {
    firstRecovery.resolve(
      Response.json(
        { error: { code: "household_unavailable", message: "Unavailable" } },
        { status: 503 },
      ),
    );
  });

  expect(
    await screen.findByRole("heading", { name: "/h/bbbbbbbbbbbbbbbb" }, { timeout: 3000 }),
  ).not.toBeNull();
  expect(listRequestCount).toBe(3);
});

test("a cached-list recovery that starts online retries after going offline", async () => {
  const user = userEvent.setup();
  const firstRecovery = deferred<Response>();
  let listRequestCount = 0;
  const fetch = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    if (init?.method === "POST") throw new TypeError("Network unavailable");
    if (String(input) === "/api/households") {
      listRequestCount += 1;
      if (listRequestCount === 1) {
        return householdResponse([{ id: "aaaaaaaaaaaaaaaa", name: "Existing" }]);
      }
      if (listRequestCount === 2) return firstRecovery.promise;
      return householdResponse([
        { id: "aaaaaaaaaaaaaaaa", name: "Existing" },
        { id: "bbbbbbbbbbbbbbbb", name: "Saved before offline" },
      ]);
    }
    throw new Error(`Unexpected request: ${String(input)}`);
  });
  vi.stubGlobal("fetch", fetch);
  renderCreate(false, 1);
  await screen.findByRole("link", { name: "Cancel" });

  await user.type(screen.getByLabelText("Name"), "Saved before offline");
  await user.click(screen.getByRole("button", { name: "Create household" }));
  await waitFor(() => expect(listRequestCount).toBe(2));

  act(() => onlineManager.setOnline(false));
  await act(async () => {
    firstRecovery.resolve(
      Response.json(
        { error: { code: "household_unavailable", message: "Unavailable" } },
        { status: 503 },
      ),
    );
  });

  expect(
    await screen.findByRole("heading", { name: "/h/bbbbbbbbbbbbbbbb" }, { timeout: 3000 }),
  ).not.toBeNull();
  expect(listRequestCount).toBe(3);
});

test("takes pre-create ids from the cache at submit", async () => {
  const existing = { id: "aaaaaaaaaaaaaaaa", name: "Shared" };
  const refreshed = { id: "bbbbbbbbbbbbbbbb", name: "Shared" };
  let listRequestCount = 0;
  const fetch = vi.fn(async (_input: RequestInfo | URL, init?: RequestInit) => {
    if (init?.method === "POST") throw new TypeError("Network unavailable");
    listRequestCount += 1;
    return householdResponse(listRequestCount === 1 ? [existing] : [refreshed]);
  });
  vi.stubGlobal("fetch", fetch);
  const queryClient = renderCreate();
  await screen.findByRole("link", { name: "Cancel" });
  fireEvent.change(screen.getByLabelText("Name"), { target: { value: "Shared" } });

  const create = screen.getByRole("button", { name: "Create household" });
  act(() => {
    queryClient.setQueryData(["households"], { households: [existing, refreshed] });
    fireEvent.click(create);
  });

  await waitFor(() => expect(listRequestCount).toBe(2));
  expect((await screen.findByRole("alert")).textContent).toBe(
    "The household couldn't be created. Try again.",
  );
  expect(screen.queryByRole("heading", { name: "/h/bbbbbbbbbbbbbbbb" })).toBeNull();
});

test.each([
  ["treats a malformed created id as uncertain", "not-an-id"],
  ["treats an uppercase created id as uncertain", "ABCDEF0123456789"],
  ["treats a short created id as uncertain", "0123456789abcde"],
  ["treats a 17-character created id as uncertain", "0123456789abcdef0"],
  ["treats a created id with an extra prefix as uncertain", "x0123456789abcdef"],
  ["treats a created id with an extra suffix as uncertain", "0123456789abcdefx"],
])(
  "%s",
  async (_label, id) => {
    let listRequestCount = 0;
    const fetch = vi.fn(async (_input: RequestInfo | URL, init?: RequestInit) => {
      if (init?.method === "POST") return Response.json({ id }, { status: 201 });
      listRequestCount += 1;
      return householdResponse(
        listRequestCount === 1 ? [] : [{ id: "abcdef0123456789", name: "New name" }],
      );
    });
    vi.stubGlobal("fetch", fetch);
    const queryClient = renderCreate();
    await waitFor(() => expect(queryClient.getQueryData(["households"])).toBeDefined());

    fireEvent.change(screen.getByLabelText("Name"), { target: { value: "New name" } });
    fireEvent.click(screen.getByRole("button", { name: "Create household" }));

    expect(await screen.findByRole("heading", { name: "/h/abcdef0123456789" })).not.toBeNull();
    expect(listRequestCount).toBe(2);
  },
);

test("rejects a malformed id returned by the recovery list", async () => {
  let listRequestCount = 0;
  const fetch = vi.fn(async (_input: RequestInfo | URL, init?: RequestInit) => {
    if (init?.method === "POST") throw new TypeError("Network unavailable");
    listRequestCount += 1;
    return householdResponse(
      listRequestCount === 1 ? [] : [{ id: "0123456789abcdefx", name: "New name" }],
    );
  });
  vi.stubGlobal("fetch", fetch);
  const queryClient = renderCreate();
  await waitFor(() => expect(queryClient.getQueryData(["households"])).toBeDefined());

  fireEvent.change(screen.getByLabelText("Name"), { target: { value: "New name" } });
  fireEvent.click(screen.getByRole("button", { name: "Create household" }));

  expect((await screen.findByRole("alert")).textContent).toBe(
    "The household couldn't be created. Try again.",
  );
  expect(screen.queryByRole("heading", { name: "/h/0123456789abcdefx" })).toBeNull();
});

test("recovers while offline", async () => {
  const createResponse = deferred<Response>();
  let listRequestCount = 0;
  const fetch = vi.fn(async (_input: RequestInfo | URL, init?: RequestInit) => {
    if (init?.method === "POST") return createResponse.promise;
    listRequestCount += 1;
    if (listRequestCount === 1) return householdResponse([]);
    throw new TypeError("Network unavailable");
  });
  vi.stubGlobal("fetch", fetch);
  const queryClient = renderCreate(false, 1);
  await waitFor(() => expect(queryClient.getQueryData(["households"])).toBeDefined());

  fireEvent.change(screen.getByLabelText("Name"), { target: { value: "Offline" } });
  const create = screen.getByRole("button", { name: "Create household" });
  fireEvent.click(create);
  expect(create).toHaveProperty("disabled", true);

  await act(async () => {
    onlineManager.setOnline(false);
    createResponse.resolve(unreadableResponse(201));
  });
  await waitFor(() => expect(listRequestCount).toBe(3), { timeout: 3000 });
  expect((await screen.findByRole("alert")).textContent).toBe(
    "The household couldn't be created. Try again.",
  );
  expect(create).toHaveProperty("disabled", false);
  expect(listRequestCount).toBe(3);
});

test("an uncertain create cancels a pre-create list read and starts another", async () => {
  const user = userEvent.setup();
  const staleRead = deferred<Response>();
  let listRequestCount = 0;
  const fetch = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    if (init?.method === "POST") {
      return unreadableResponse(201);
    }
    if (String(input) === "/api/households") {
      listRequestCount += 1;
      if (listRequestCount === 1) {
        return householdResponse([{ id: "existing", name: "Existing" }]);
      }
      if (listRequestCount === 2) return staleRead.promise;
      return householdResponse([
        { id: "existing", name: "Existing" },
        { id: "abcdef0123456789", name: "Recovered" },
      ]);
    }
    throw new Error(`Unexpected request: ${String(input)}`);
  });
  vi.stubGlobal("fetch", fetch);
  const queryClient = renderCreate();
  await waitFor(() =>
    expect(queryClient.getQueryData(["households"])).toEqual({
      households: [{ id: "existing", name: "Existing" }],
    }),
  );
  void queryClient.refetchQueries({ queryKey: ["households"] });
  await waitFor(() => expect(listRequestCount).toBe(2));

  await user.type(screen.getByLabelText("Name"), "Recovered");
  await user.click(screen.getByRole("button", { name: "Create household" }));

  expect(await screen.findByRole("heading", { name: "/h/abcdef0123456789" })).not.toBeNull();
  expect(listRequestCount).toBe(3);
  await act(async () => {
    staleRead.resolve(householdResponse([{ id: "existing", name: "Existing" }]));
  });
});

test.each([
  [
    "a 5xx",
    () =>
      Response.json(
        { error: { code: "household_unavailable", message: "Unavailable" } },
        { status: 503 },
      ),
  ],
  ["a 2xx body that cannot be read", () => new Response("not json", { status: 201 })],
  ["a 2xx body without a usable id", () => Response.json({}, { status: 201 })],
])("%s create result re-reads the list and finds the household", async (_label, result) => {
  const user = userEvent.setup();
  let listRequestCount = 0;
  const fetch = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    if (init?.method === "POST") return result();
    if (String(input) === "/api/households") {
      listRequestCount += 1;
      return listRequestCount === 1
        ? householdResponse([{ id: "existing", name: "Existing" }])
        : householdResponse([
            { id: "existing", name: "Existing" },
            { id: "abcdef0123456789", name: "Recovered" },
          ]);
    }
    throw new Error(`Unexpected request: ${String(input)}`);
  });
  vi.stubGlobal("fetch", fetch);
  const queryClient = renderCreate();
  await waitFor(() => expect(queryClient.getQueryData(["households"])).not.toBeUndefined());

  await user.type(screen.getByLabelText("Name"), "Recovered");
  await user.click(screen.getByRole("button", { name: "Create household" }));

  expect(await screen.findByRole("heading", { name: "/h/abcdef0123456789" })).not.toBeNull();
  expect(listRequestCount).toBe(2);
});

test("Cancel during a held create refreshes the list without navigating late", async () => {
  const user = userEvent.setup();
  const create = deferred<Response>();
  let listRequestCount = 0;
  const fetch = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    if (init?.method === "POST") return create.promise;
    if (String(input) === "/api/households") {
      listRequestCount += 1;
      return householdResponse(
        listRequestCount === 1
          ? [{ id: "existing", name: "Existing" }]
          : [
              { id: "existing", name: "Existing" },
              { id: "4444444444444444", name: "Created late" },
            ],
      );
    }
    throw new Error(`Unexpected request: ${String(input)}`);
  });
  vi.stubGlobal("fetch", fetch);
  const queryClient = renderCreate();
  await screen.findByRole("link", { name: "Cancel" });

  await user.type(screen.getByLabelText("Name"), "Created late");
  await user.click(screen.getByRole("button", { name: "Create household" }));
  await waitFor(() => expect(postCalls(fetch)).toHaveLength(1));
  await user.click(screen.getByRole("link", { name: "Cancel" }));
  expect(screen.getByRole("heading", { name: "/" })).not.toBeNull();

  await act(async () => {
    create.resolve(Response.json({ id: "4444444444444444" }, { status: 201 }));
  });
  await waitFor(() => expect(listRequestCount).toBe(2));
  expect(queryClient.getQueryData(["households"])).toEqual({
    households: [
      { id: "existing", name: "Existing" },
      { id: "4444444444444444", name: "Created late" },
    ],
  });
  expect(screen.getByRole("heading", { name: "/" })).not.toBeNull();
});

test("Create is disabled while sending", async () => {
  const create = deferred<Response>();
  const fetch = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    if (init?.method === "POST") return create.promise;
    return householdResponse([]);
  });
  vi.stubGlobal("fetch", fetch);
  renderCreate();

  fireEvent.change(screen.getByLabelText("Name"), { target: { value: "Only once" } });
  const button = screen.getByRole("button", { name: "Create household" });
  fireEvent.click(button);
  fireEvent.click(button);

  expect(button).toHaveProperty("disabled", true);
  expect(postCalls(fetch)).toHaveLength(1);
  await act(async () => {
    create.resolve(Response.json({ id: "5555555555555555" }, { status: 201 }));
  });
  expect(await screen.findByRole("heading", { name: "/h/5555555555555555" })).not.toBeNull();
});

test("a successful create opens its loading page without waiting for the list", async () => {
  const invalidation = deferred<Response>();
  let listRequestCount = 0;
  const fetch = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    if (init?.method === "POST") return Response.json({ id: "6666666666666666" }, { status: 201 });
    if (String(input) === "/api/households") {
      listRequestCount += 1;
      if (listRequestCount === 1) return householdResponse([]);
      return invalidation.promise;
    }
    throw new Error(`Unexpected request: ${String(input)}`);
  });
  vi.stubGlobal("fetch", fetch);
  renderCreateWithLayout();
  await waitFor(() => expect(listRequestCount).toBe(1));

  fireEvent.change(screen.getByLabelText("Name"), { target: { value: "Wait for list" } });
  fireEvent.click(screen.getByRole("button", { name: "Create household" }));

  expect(await screen.findByText("/h/6666666666666666/settings/household")).not.toBeNull();
  expect(screen.getByText("Loading…")).not.toBeNull();
  expect(screen.queryByRole("heading", { name: "No such household" })).toBeNull();
  await act(async () => {
    invalidation.resolve(
      householdResponse([{ id: "6666666666666666", name: "Wait for list" }]),
    );
  });
  expect(await screen.findByRole("heading", { name: "Household ready" })).not.toBeNull();
});

test("a create cancels a pending list read before refetching", async () => {
  const user = userEvent.setup();
  const firstList = deferred<Response>();
  let listRequestCount = 0;
  let recoverList = false;
  const fetch = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    if (String(input) === "/api/households" && init?.method === "POST") {
      return Response.json({ id: "7777777777777777" }, { status: 201 });
    }
    if (String(input) === "/api/households") {
      listRequestCount += 1;
      if (listRequestCount === 1) return firstList.promise;
      if (recoverList) {
        return householdResponse([{ id: "7777777777777777", name: "New household" }]);
      }
      return Response.json(
        { error: { code: "household_unavailable", message: "Unavailable" } },
        { status: 503 },
      );
    }
    throw new Error(`Unexpected request: ${String(input)}`);
  });
  vi.stubGlobal("fetch", fetch);
  renderCreateWithLayout();

  await user.type(screen.getByLabelText("Name"), "New household");
  await user.click(screen.getByRole("button", { name: "Create household" }));
  await waitFor(() => expect(postCalls(fetch)).toHaveLength(1));
  await waitFor(() => expect(listRequestCount).toBeGreaterThanOrEqual(2));
  await act(async () => {
    firstList.resolve(householdResponse([]));
  });

  expect(
    await screen.findByText("Duckets can't read the household list."),
  ).not.toBeNull();
  expect(screen.getByText("/h/7777777777777777/settings/household")).not.toBeNull();
  expect(screen.queryByRole("heading", { name: "No such household" })).toBeNull();
  expect(postCalls(fetch)).toHaveLength(1);

  recoverList = true;
  await user.click(screen.getByRole("button", { name: "Try again" }));

  expect(await screen.findByRole("heading", { name: "Household ready" })).not.toBeNull();
  expect(postCalls(fetch)).toHaveLength(1);
});

test("a create whose list refetch fails lands on the new household's recovery state", async () => {
  const user = userEvent.setup();
  let listRequestCount = 0;
  let recoverList = false;
  const fetch = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    if (String(input) === "/api/households" && init?.method === "POST") {
      return Response.json({ id: "7777777777777777" }, { status: 201 });
    }
    if (String(input) === "/api/households") {
      listRequestCount += 1;
      if (listRequestCount === 1) {
        return householdResponse([{ id: "existing", name: "Existing household" }]);
      }
      if (recoverList) {
        return householdResponse([
          { id: "existing", name: "Existing household" },
          { id: "7777777777777777", name: "New household" },
        ]);
      }
      return Response.json(
        { error: { code: "household_unavailable", message: "Unavailable" } },
        { status: 503 },
      );
    }
    throw new Error(`Unexpected request: ${String(input)}`);
  });
  vi.stubGlobal("fetch", fetch);
  renderCreateWithLayout();

  expect(await screen.findByRole("link", { name: "Cancel" })).not.toBeNull();
  await user.type(screen.getByLabelText("Name"), "New household");
  await user.click(screen.getByRole("button", { name: "Create household" }));

  expect(
    await screen.findByText("Duckets can't read the household list."),
  ).not.toBeNull();
  expect(screen.getByText("/h/7777777777777777/settings/household")).not.toBeNull();
  expect(screen.queryByRole("heading", { name: "No such household" })).toBeNull();
  expect(postCalls(fetch)).toHaveLength(1);
  expect(listRequestCount).toBeGreaterThanOrEqual(2);

  recoverList = true;
  await user.click(screen.getByRole("button", { name: "Try again" }));

  expect(await screen.findByRole("heading", { name: "Household ready" })).not.toBeNull();
  expect(postCalls(fetch)).toHaveLength(1);
});

test("Cancel shows only when a household exists", async () => {
  const fetch = vi.fn(async () => householdResponse([]));
  vi.stubGlobal("fetch", fetch);
  const queryClient = renderCreate();

  await waitFor(() => expect(fetch).toHaveBeenCalled());
  expect(screen.queryByRole("link", { name: "Cancel" })).toBeNull();
  act(() => {
    queryClient.setQueryData(["households"], {
      households: [{ id: "existing", name: "Existing" }],
    });
  });
  expect(
    (await screen.findByRole("link", { name: "Cancel" })).getAttribute("href"),
  ).toBe("/");
});
