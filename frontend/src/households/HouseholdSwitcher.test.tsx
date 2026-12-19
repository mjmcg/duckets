import { QueryClient, QueryClientProvider, useQuery } from "@tanstack/react-query";
import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { useState, type ReactNode } from "react";
import {
  MemoryRouter,
  Route,
  Routes,
  useLocation,
} from "react-router";
import { afterEach, beforeEach, expect, test, vi } from "vitest";
import { api } from "../api/client";
import {
  HouseholdLayout,
  householdKey,
  useHouseholdId,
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

function renderHousehold(path: string, page: ReactNode = <h1>Household page</h1>) {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });

  render(
    <QueryClientProvider client={queryClient}>
      <MemoryRouter initialEntries={[path]}>
        <Routes>
          <Route path="/h/:householdId" element={<HouseholdLayout />}>
            <Route index element={page} />
            <Route path="accounts" element={page} />
          </Route>
          <Route path="/households/new" element={<h1>New household</h1>} />
        </Routes>
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

function LocationPage() {
  const location = useLocation();
  return <p>{`${location.pathname}${location.search}${location.hash}`}</p>;
}

function ProbePage() {
  const householdId = useHouseholdId();
  const query = useQuery({
    queryKey: householdKey(householdId, "probe"),
    queryFn: () => api.household(householdId).get<{ label: string }>("/probe"),
  });
  return <p>{query.data?.label ?? "Loading probe"}</p>;
}

function StatefulPage() {
  const [label, setLabel] = useState("Original state");
  return (
    <>
      <p>{label}</p>
      <button type="button" onClick={() => setLabel("Changed state")}>
        Change state
      </button>
    </>
  );
}

beforeEach(() => {
  localStorage.clear();
});

afterEach(() => {
  vi.unstubAllGlobals();
});

test("lists households by name with the current one selected", async () => {
  const fetch = vi.fn(async () =>
    householdResponse([
      { id: "a", name: "Alpha household" },
      { id: "b", name: "Beta household" },
    ]),
  );
  vi.stubGlobal("fetch", fetch);

  renderHousehold("/h/a");

  const select = await screen.findByLabelText("Household");
  expect((select as HTMLSelectElement).value).toBe("a");
  expect(
    within(select).getAllByRole("option").map((option) => option.textContent),
  ).toEqual(["Alpha household", "Beta household"]);
  expect(
    screen.getByRole("link", { name: "New household" }).getAttribute("href"),
  ).toBe("/households/new");
});

test("switching households keeps the page and changes the id", async () => {
  const fetch = vi.fn(async () =>
    householdResponse([
      { id: "a/b", name: "Alpha" },
      { id: "b", name: "Beta" },
    ]),
  );
  vi.stubGlobal("fetch", fetch);

  renderHousehold("/h/a%2Fb/accounts?x=1#fragment", <LocationPage />);

  const select = await screen.findByLabelText("Household");
  fireEvent.change(select, { target: { value: "b" } });

  await waitFor(() =>
    expect(screen.getByText("/h/b/accounts")).not.toBeNull(),
  );
});

test("switching households moves focus to the new switcher", async () => {
  const fetch = vi.fn(async () =>
    householdResponse([
      { id: "a", name: "Alpha" },
      { id: "b", name: "Beta" },
    ]),
  );
  vi.stubGlobal("fetch", fetch);

  renderHousehold("/h/a/accounts", <h1>Household page</h1>);

  const previous = await screen.findByLabelText("Household");
  fireEvent.change(previous, { target: { value: "b" } });
  const next = await screen.findByLabelText("Household");

  expect(next).not.toBe(previous);
  await waitFor(() => expect(document.activeElement).toBe(next));
});

test("query keys carry the household id", async () => {
  const heldProbe = deferred<Response>();
  const fetch = vi.fn(async (input: RequestInfo | URL) => {
    const path = String(input);
    if (path === "/api/households") {
      return householdResponse([
        { id: "a", name: "Alpha" },
        { id: "b", name: "Beta" },
      ]);
    }
    if (path === "/api/households/a/probe") {
      return Response.json({ label: "First household data" });
    }
    if (path === "/api/households/b/probe") return heldProbe.promise;
    throw new Error(`Unexpected request: ${path}`);
  });
  vi.stubGlobal("fetch", fetch);

  renderHousehold("/h/a", <ProbePage />);

  expect(await screen.findByText("First household data")).not.toBeNull();
  fireEvent.change(await screen.findByLabelText("Household"), {
    target: { value: "b" },
  });

  await waitFor(() =>
    expect(fetch.mock.calls.some(([path]) => path === "/api/households/b/probe")).toBe(true),
  );
  expect(screen.queryByText("First household data")).toBeNull();
  expect(screen.getByText("Loading probe")).not.toBeNull();
});

test("switching households resets a page's local state", async () => {
  const user = userEvent.setup();
  const fetch = vi.fn(async () =>
    householdResponse([
      { id: "a", name: "Alpha" },
      { id: "b", name: "Beta" },
    ]),
  );
  vi.stubGlobal("fetch", fetch);

  renderHousehold("/h/a", <StatefulPage />);

  await user.click(await screen.findByRole("button", { name: "Change state" }));
  expect(screen.getByText("Changed state")).not.toBeNull();
  fireEvent.change(screen.getByLabelText("Household"), { target: { value: "b" } });

  await waitFor(() => expect(screen.getByText("Original state")).not.toBeNull());
});
