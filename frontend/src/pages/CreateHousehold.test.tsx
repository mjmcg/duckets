import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter, Route, Routes, useLocation } from "react-router";
import { afterEach, beforeEach, expect, test, vi } from "vitest";
import { HouseholdLayout } from "../households/HouseholdContext";
import { CreateHousehold } from "./CreateHousehold";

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

function renderCreate() {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });

  function LocationPage() {
    const location = useLocation();
    return <h1>{location.pathname}</h1>;
  }

  render(
    <QueryClientProvider client={queryClient}>
      <MemoryRouter initialEntries={["/households/new"]}>
        <Routes>
          <Route path="/" element={<LocationPage />} />
          <Route path="/households/new" element={<CreateHousehold />} />
          <Route path="/h/:householdId" element={<LocationPage />} />
        </Routes>
      </MemoryRouter>
    </QueryClientProvider>,
  );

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
        <Routes>
          <Route path="/households/new" element={<CreateHousehold />} />
          <Route path="/h/:householdId" element={<HouseholdLayout />}>
            <Route index element={<h1>Household ready</h1>} />
          </Route>
        </Routes>
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

function postCalls(fetch: ReturnType<typeof vi.fn>) {
  return fetch.mock.calls.filter(([, init]) => init?.method === "POST");
}

beforeEach(() => {
  localStorage.clear();
});

afterEach(() => {
  vi.unstubAllGlobals();
});

test("create household validates the name and navigates to it", async () => {
  const user = userEvent.setup();
  const fetch = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    if (String(input) === "/api/households" && init?.method === "POST") {
      return Response.json({ id: "created" }, { status: 201 });
    }
    if (String(input) === "/api/households") {
      return householdResponse([]);
    }
    throw new Error(`Unexpected request: ${String(input)}`);
  });
  vi.stubGlobal("fetch", fetch);
  renderCreate();

  await user.click(screen.getByRole("button", { name: "Create" }));
  expect(screen.getByText("Enter a name of 1 to 100 characters.")).not.toBeNull();
  expect(postCalls(fetch)).toHaveLength(0);

  fireEvent.change(screen.getByLabelText("Name"), {
    target: { value: "😀".repeat(101) },
  });
  await user.click(screen.getByRole("button", { name: "Create" }));
  expect(postCalls(fetch)).toHaveLength(0);

  const validName = "😀".repeat(100);
  fireEvent.change(screen.getByLabelText("Name"), { target: { value: validName } });
  await user.click(screen.getByRole("button", { name: "Create" }));

  expect(await screen.findByRole("heading", { name: "/h/created" })).not.toBeNull();
  expect(postCalls(fetch)).toHaveLength(1);
  expect(postCalls(fetch)[0]?.[1]?.body).toBe(JSON.stringify({ name: validName }));
});

test("the name is trimmed before sending", async () => {
  const user = userEvent.setup();
  const fetch = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    if (init?.method === "POST") return Response.json({ id: "trimmed" }, { status: 201 });
    return householdResponse([]);
  });
  vi.stubGlobal("fetch", fetch);
  renderCreate();

  fireEvent.change(screen.getByLabelText("Name"), { target: { value: "  Everyday  " } });
  await user.click(screen.getByRole("button", { name: "Create" }));

  expect(await screen.findByRole("heading", { name: "/h/trimmed" })).not.toBeNull();
  expect(postCalls(fetch)[0]?.[1]?.body).toBe(JSON.stringify({ name: "Everyday" }));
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
  await user.click(screen.getByRole("button", { name: "Create" }));

  expect(
    await screen.findByText("A household with that name already exists."),
  ).not.toBeNull();
  expect(screen.queryByText("Shared")).toBeNull();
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
  await user.click(screen.getByRole("button", { name: "Create" }));

  expect(
    await screen.findByText("The household couldn't be created. Try again."),
  ).not.toBeNull();
  expect(screen.queryByText("Private name")).toBeNull();
  expect(screen.getByRole("button", { name: "Create" })).not.toHaveProperty("disabled", true);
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
  const button = screen.getByRole("button", { name: "Create" });
  fireEvent.click(button);
  fireEvent.click(button);

  expect(button).toHaveProperty("disabled", true);
  expect(postCalls(fetch)).toHaveLength(1);
  await act(async () => {
    create.resolve(Response.json({ id: "once" }, { status: 201 }));
  });
  expect(await screen.findByRole("heading", { name: "/h/once" })).not.toBeNull();
});

test("Create stays disabled while the household list is invalidated", async () => {
  const invalidation = deferred<Response>();
  let listRequestCount = 0;
  const fetch = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    if (init?.method === "POST") return Response.json({ id: "after-list" }, { status: 201 });
    if (String(input) === "/api/households") {
      listRequestCount += 1;
      if (listRequestCount === 1) return householdResponse([]);
      return invalidation.promise;
    }
    throw new Error(`Unexpected request: ${String(input)}`);
  });
  vi.stubGlobal("fetch", fetch);
  const queryClient = renderCreate();
  await waitFor(() =>
    expect(queryClient.getQueryData(["households"])).toEqual({ households: [] }),
  );

  fireEvent.change(screen.getByLabelText("Name"), { target: { value: "Wait for list" } });
  const button = screen.getByRole("button", { name: "Create" });
  fireEvent.click(button);

  await waitFor(() => expect(listRequestCount).toBe(2));
  expect(button).toHaveProperty("disabled", true);
  expect(screen.getByRole("heading", { name: "Create a household" })).not.toBeNull();
  await act(async () => {
    invalidation.resolve(
      householdResponse([{ id: "after-list", name: "Wait for list" }]),
    );
  });
  expect(
    await screen.findByRole("heading", { name: "/h/after-list" }),
  ).not.toBeNull();
});

test("a create cancels a pending list read before refetching", async () => {
  const user = userEvent.setup();
  const firstList = deferred<Response>();
  let listRequestCount = 0;
  let recoverList = false;
  const fetch = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    if (String(input) === "/api/households" && init?.method === "POST") {
      return Response.json({ id: "new-household" }, { status: 201 });
    }
    if (String(input) === "/api/households") {
      listRequestCount += 1;
      if (listRequestCount === 1) return firstList.promise;
      if (recoverList) {
        return householdResponse([{ id: "new-household", name: "New household" }]);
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
  await user.click(screen.getByRole("button", { name: "Create" }));
  await waitFor(() => expect(postCalls(fetch)).toHaveLength(1));
  await waitFor(() => expect(listRequestCount).toBeGreaterThanOrEqual(2));
  await act(async () => {
    firstList.resolve(householdResponse([]));
  });

  expect(
    await screen.findByText("Duckets can't read the household list."),
  ).not.toBeNull();
  expect(screen.getByText("/h/new-household")).not.toBeNull();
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
      return Response.json({ id: "new-household" }, { status: 201 });
    }
    if (String(input) === "/api/households") {
      listRequestCount += 1;
      if (listRequestCount === 1) {
        return householdResponse([{ id: "existing", name: "Existing household" }]);
      }
      if (recoverList) {
        return householdResponse([
          { id: "existing", name: "Existing household" },
          { id: "new-household", name: "New household" },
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
  await user.click(screen.getByRole("button", { name: "Create" }));

  expect(
    await screen.findByText("Duckets can't read the household list."),
  ).not.toBeNull();
  expect(screen.getByText("/h/new-household")).not.toBeNull();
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
