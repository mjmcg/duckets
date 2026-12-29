// A made-up server for the Settings pages' tests, under the whole app.
import { act, render, screen, waitFor, within } from "@testing-library/react";
import { createElement } from "react";
import { expect, vi } from "vitest";
import { App } from "../../App";

export type Row = Record<string, unknown>;
type Answer = Response | Promise<Response> | undefined;

export const maple = { id: "maple", name: "Maple Street", role: "admin" };
export const cedar = { id: "cedar", name: "Cedar Lane", role: "viewer" };

export const refused = (status: number, code: string, message: string, more: object = {}) =>
  Response.json({ error: { code, message, ...more } }, { status });

export const NOT_YET = "Duckets hasn't answered yet. This may still be saved.";

// Starts a save and lets 15 seconds go by with no answer. The clock stays there.
export async function waitTooLong(start: () => void) {
  vi.useFakeTimers({ toFake: ["setTimeout", "clearTimeout", "Date"] });
  start();
  await act(() => vi.advanceTimersByTimeAsync(14_999));
  expect(screen.queryByText(NOT_YET)).toBeNull();
  await act(() => vi.advanceTimersByTimeAsync(101));
  expect(screen.getByText(NOT_YET)).not.toBeNull();
  const now = Date.now();
  vi.useRealTimers();
  vi.setSystemTime(now);
}

export const lost = () => Promise.reject<Response>(new TypeError("Failed to fetch"));

export function held() {
  let release!: (response: Response | Promise<Response>) => void;
  const answer = new Promise<Response>((resolve) => {
    release = resolve;
  });
  return { answer, release };
}

// Keeps what it's sent, as Duckets does. `answer` comes first: a test's own answer to a request.
export function serve({
  role = "admin",
  households = [{ ...maple, role }],
  settings = {},
  people = [],
  employers = [],
  answer = () => undefined,
}: {
  role?: string;
  households?: { id: string; name: string; role?: string }[];
  settings?: Row;
  people?: Row[];
  employers?: Row[];
  answer?: (method: string, path: string, body: Row) => Answer;
} = {}) {
  const store: { settings: Row; lists: Record<string, Row[]> } = {
    settings: {
      concentration_threshold: "0.1",
      time_zone: "America/New_York",
      quicken_path_set: false,
      finnhub_api_key_set: false,
      ...settings,
    },
    lists: { people: [...people], employers: [...employers] },
  };
  const sent: { method: string; path: string; body: Row }[] = [];
  let ids = 100;

  function respond(method: string, path: string, body: Row): Response | Promise<Response> {
    if (path === "/api/auth/state") return Response.json({ setup_needed: false, signed_in: true });
    if (path === "/api/auth/me") {
      return Response.json({
        id: "user-1",
        email: "alex@example.test",
        display_name: "Alex",
        is_admin: households.length === 0 ? role === "admin" : households[0].role === "admin",
        has_password: true,
        totp_on: false,
      });
    }
    if (path === "/api/households") return Response.json({ households });
    if (path === "/api/auth/passkeys") return Response.json({ passkeys: [] });
    if (path === "/api/auth/sessions") return Response.json({ sessions: [] });
    if (path.endsWith("/access/users")) return Response.json({ users: [] });
    if (path.endsWith("/settings/household")) {
      if (method === "GET") return Response.json(store.settings);
      store.settings = { ...store.settings, ...body };
      return Response.json({ ...store.settings, recalculated: true });
    }
    const [, kind, id] = /\/(people|employers)(?:\/(\d+))?$/.exec(path) ?? [];
    if (!kind) throw new Error(`Unexpected fetch: ${method} ${path}`);
    const rows = store.lists[kind];
    if (method === "GET") return Response.json({ [kind]: rows });
    if (typeof body.symbol === "string") body = { ...body, symbol: body.symbol.toUpperCase() };
    if (method === "POST") {
      const row = { id: (ids += 1), ...body };
      rows.push(row);
      return Response.json(row, { status: 201 });
    }
    const at = rows.findIndex((row) => String(row.id) === id);
    if (at < 0) return refused(404, "not_found", "There's no such row.");
    if (method === "DELETE") {
      rows.splice(at, 1);
      return Response.json({ deleted: Number(id) });
    }
    const link = "symbol" in body ? { security_id: body.symbol ? (ids += 1) : null } : {};
    rows[at] = { ...rows[at], ...body, ...link };
    return Response.json(rows[at]);
  }

  // What a test's own answer says was saved is there when it's read next.
  async function keep(path: string, answer: Response) {
    const saved = (await answer.clone().json().catch(() => null)) as Row | null;
    if (!saved) return;
    if (path.endsWith("/settings/household")) store.settings = { ...store.settings, ...saved };
    const rows = store.lists[/\/(people|employers)/.exec(path)?.[1] ?? ""];
    if (!rows) return;
    const at = rows.findIndex(({ id }) => id === (saved.deleted ?? saved.id));
    rows.splice(at < 0 ? rows.length : at, 1, ...("deleted" in saved ? [] : [saved]));
  }

  vi.stubGlobal(
    "fetch",
    vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const method = init?.method ?? "GET";
      const path = String(input);
      const body = init?.body ? (JSON.parse(String(init.body)) as Row) : {};
      if (method !== "GET") sent.push({ method, path, body });
      const own = await answer(method, path, body);
      if (own?.ok && method !== "GET") await keep(path, own);
      return own ?? respond(method, path, body);
    }),
  );
  return { store, sent };
}

export const page = () => within(screen.getByRole("main"));

export async function open(path: string, width?: number) {
  if (width) window.innerWidth = width;
  window.history.replaceState({}, "", path);
  const app = render(createElement(App));
  await screen.findByRole("main");
  await waitFor(() => {
    if (page().queryByText("Loading…")) throw new Error("Still loading");
  });
  return app;
}

// Lets answers already given arrive.
export const settle = () => act(() => new Promise<void>((resolve) => setTimeout(resolve, 0)));
