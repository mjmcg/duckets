import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen } from "@testing-library/react";
import { MemoryRouter, Route, Routes, useLocation } from "react-router";
import { afterEach, beforeEach, expect, test, vi } from "vitest";
import { ChooseHousehold } from "./ChooseHousehold";

function LocationPage() {
  const location = useLocation();
  return <h1>{location.pathname}</h1>;
}

function renderChooser() {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });

  render(
    <QueryClientProvider client={queryClient}>
      <MemoryRouter initialEntries={["/"]}>
        <Routes>
          <Route path="/" element={<ChooseHousehold />} />
          <Route path="/h/:householdId" element={<LocationPage />} />
          <Route path="/households/new" element={<LocationPage />} />
        </Routes>
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

beforeEach(() => {
  localStorage.clear();
});

afterEach(() => {
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

test("chooses the stored listed household", async () => {
  localStorage.setItem("duckets.lastHousehold", "last");
  vi.stubGlobal("fetch", vi.fn(async () =>
    Response.json({
      households: [
        { id: "first", name: "First" },
        { id: "last", name: "Last" },
      ],
    }),
  ));

  renderChooser();

  expect(await screen.findByRole("heading", { name: "/h/last" })).not.toBeNull();
});

test("chooses the first listed household when the stored one is missing", async () => {
  localStorage.setItem("duckets.lastHousehold", "removed");
  vi.stubGlobal("fetch", vi.fn(async () =>
    Response.json({ households: [{ id: "first", name: "First" }] }),
  ));

  renderChooser();

  expect(await screen.findByRole("heading", { name: "/h/first" })).not.toBeNull();
});

test("chooses the first household when browser storage is unavailable", async () => {
  vi.spyOn(Storage.prototype, "getItem").mockImplementation(() => {
    throw new DOMException("Blocked", "SecurityError");
  });
  vi.stubGlobal("fetch", vi.fn(async () =>
    Response.json({ households: [{ id: "first", name: "First" }] }),
  ));

  renderChooser();

  expect(await screen.findByRole("heading", { name: "/h/first" })).not.toBeNull();
});

test("goes to create when the list is empty", async () => {
  vi.stubGlobal("fetch", vi.fn(async () => Response.json({ households: [] })));

  renderChooser();

  expect(
    await screen.findByRole("heading", { name: "/households/new" }),
  ).not.toBeNull();
});
