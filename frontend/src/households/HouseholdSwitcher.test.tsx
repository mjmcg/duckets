import { QueryClient, QueryClientProvider, useQuery } from "@tanstack/react-query";
import { render, screen, waitFor, within } from "@testing-library/react";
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
import { SignOutProvider } from "../auth/SignOutButton";
import { AppShell } from "../components/shell/AppShell";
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
        <SignOutProvider>
          <Routes>
            <Route element={<AppShell />}>
              <Route path="/h/:householdId" element={<HouseholdLayout />}>
                <Route index element={page} />
                <Route path="imports" element={page} />
              </Route>
            </Route>
          </Routes>
        </SignOutProvider>
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

const householdButton = (name: string) =>
  screen.findByRole("button", { name: `Household: ${name}. Switch household` });

async function choose(from: string, to: string) {
  await userEvent.click(await householdButton(from));
  await userEvent.click(screen.getByRole("link", { name: to }));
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

  await userEvent.click(await householdButton("Alpha household"));
  const list = within(screen.getByRole("group", { name: "Households" }));
  const links = list.getAllByRole("link");
  expect(links.map((link) => link.textContent)).toEqual(["Alpha household", "Beta household"]);
  expect(links.map((link) => link.getAttribute("aria-current"))).toEqual(["true", null]);
  expect(links.map((link) => link.querySelector("svg") !== null)).toEqual([true, false]);
});

test("isn't there for someone with one household, and there's no New household", async () => {
  vi.stubGlobal(
    "fetch",
    vi.fn(async () => householdResponse([{ id: "a", name: "Alpha household" }])),
  );

  renderHousehold("/h/a");

  expect(await screen.findByRole("heading", { name: "Household page" })).not.toBeNull();
  expect(screen.queryByRole("button", { name: /^Household/ })).toBeNull();
  expect(screen.queryByRole("link", { name: "New household" })).toBeNull();
});

test("choosing another household goes to its Home", async () => {
  const fetch = vi.fn(async () =>
    householdResponse([
      { id: "a/b", name: "Alpha" },
      { id: "b", name: "Beta" },
    ]),
  );
  vi.stubGlobal("fetch", fetch);

  renderHousehold("/h/a%2Fb/imports?x=1#fragment", <LocationPage />);

  await choose("Alpha", "Beta");

  await waitFor(() => expect(screen.getByText("/h/b")).not.toBeNull());
});

test("choosing another household keeps the cursor on the button", async () => {
  const fetch = vi.fn(async () =>
    householdResponse([
      { id: "a", name: "Alpha" },
      { id: "b", name: "Beta" },
    ]),
  );
  vi.stubGlobal("fetch", fetch);

  renderHousehold("/h/a/imports", <h1>Household page</h1>);

  const previous = await householdButton("Alpha");
  await choose("Alpha", "Beta");
  const next = await householdButton("Beta");

  expect(next).toBe(previous);
  await waitFor(() => expect(document.activeElement).toBe(next));
  expect(screen.queryByRole("group", { name: "Households" })).toBeNull();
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
  await choose("Alpha", "Beta");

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
  await choose("Alpha", "Beta");

  await waitFor(() => expect(screen.getByText("Original state")).not.toBeNull());
});
