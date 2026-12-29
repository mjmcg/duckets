// A made-up server for the Users page's tests, under the whole app. It keeps what it's sent, as
// Duckets does, so a list that's read again shows it.
import { onlineManager, QueryClient } from "@tanstack/react-query";
import { act, render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { vi } from "vitest";
import { App } from "../../App";

export type Call = { method: string; path: string; body?: Record<string, unknown> };
export type Person = {
  id: string;
  email: string;
  display_name: string;
  role: "admin" | "editor" | "viewer";
  viewer_until: string | null;
};
export type Account = {
  id: string;
  email: string;
  display_name: string;
  is_admin: boolean;
  households: string[];
};
export type Invite = {
  id: string;
  email: string;
  role?: string;
  viewer_until?: string | null;
  expires_at: string;
};
export type BrowserUser = ReturnType<typeof userEvent.setup>;

export const accessPath = "/api/households/known/access";
export const peoplePath = `${accessPath}/users`;
export const invitesPath = `${accessPath}/invites`;
export const accountsPath = "/api/admin/users";
export const adminInvitesPath = "/api/admin/invites";
export const listPaths = [peoplePath, invitesPath, accountsPath, adminInvitesPath];

export const peopleKey = ["household", "known", "access", "users"];
export const accountsKey = ["admin", "users"];

export const addresses = {
  household: "/h/known/settings/people",
  server: "/h/known/settings/people?tab=server",
  alone: "/admin/users", // no household open
};

const person = (
  id: string,
  display_name: string,
  email: string,
  role: Person["role"],
  viewer_until: string | null = null,
): Person => ({ id, email, display_name, role, viewer_until });

export const people: Person[] = [
  person("user-1", "Alex", "alex@example.test", "admin"),
  person("admin-2", "Admin Two", "admin-two@example.test", "admin"),
  person("editor-1", "Editor One", "editor@example.test", "editor"),
  person("viewer-1", "Viewer One", "viewer@example.test", "viewer", "2030-01-01"),
];

const account = (
  id: string,
  display_name: string,
  email: string,
  is_admin: boolean,
  households: string[],
): Account => ({ id, email, display_name, is_admin, households });

export const accounts: Account[] = [
  account("user-1", "Alex", "alex@example.test", true, ["Known"]),
  account("editor-1", "Editor One", "editor@example.test", false, ["Known", "Other"]),
  account("admin-2", "Admin Two", "admin-two@example.test", true, ["Known"]),
  account("nobody-1", "Casey", "casey@example.test", false, []),
];

export const inADay = () => new Date(Date.now() + 24 * 3_600_000).toISOString();

export const refusal = (status: number, code: string) =>
  Response.json({ error: { code, message: "what the server says is never shown" } }, { status });
export const done = () => new Response(null, { status: 204 });
export const lost = () => Promise.reject<Response>(new TypeError("Failed to fetch"));

// A `handle` that answers nothing while there's no connection. The test takes it away and puts it back.
export const whileOnline = () => (onlineManager.isOnline() ? undefined : lost());

export function held() {
  let release!: (response: Response | Promise<Response>) => void;
  const answer = new Promise<Response>((resolve) => {
    release = resolve;
  });
  return { answer, release };
}

// It asks who they are as Duckets does, until "Confirm it's you" is answered: not at all with
// `confirmed`. What it refused for that is in `refused`, not in `calls`. Then `handle` answers first.
// `state` is what the server has: a test changes it as another Admin would.
export function serveUsers({
  isAdmin = true,
  confirmed = false,
  handle = () => undefined,
  ...starts
}: {
  isAdmin?: boolean;
  confirmed?: boolean;
  handle?: (call: Call) => Response | undefined | Promise<Response | undefined>;
  people?: Person[];
  accounts?: Account[];
  invites?: Invite[];
  adminInvites?: Invite[];
} = {}) {
  const state = { people, accounts, invites: [], adminInvites: [], ...starts } as {
    people: Person[];
    accounts: Account[];
    invites: Invite[];
    adminInvites: Invite[];
  };
  const calls: Call[] = [];
  const refused: Call[] = [];
  let made = 0;

  // A way to sign in, or who is an Admin.
  function asksFirst({ method, path }: Call): boolean {
    if (confirmed) return false;
    if (method === "POST") return path === adminInvitesPath || path.endsWith("/reset");
    if (method === "PATCH") return path.startsWith(`${accountsPath}/`);
    const deleted = state.accounts.find(({ id }) => path === `${accountsPath}/${id}`);
    return method === "DELETE" && deleted?.is_admin === true;
  }

  function invite(kind: "invites" | "adminInvites", { email, role, viewer_until }: Invite) {
    made += 1;
    const id = `made-${made}`;
    const expires_at = inADay();
    const row = { id, email, role, viewer_until: viewer_until ?? null, expires_at };
    state[kind] = [...state[kind], row];
    const link = `/invite/${kind === "invites" ? "known" : "admin"}.token-${made}`;
    return Response.json({ id, link, expires_at }, { status: 201 });
  }

  function revoke(kind: "invites" | "adminInvites", id: string) {
    if (!state[kind].some((each) => each.id === id)) return refusal(404, "unknown_invite");
    state[kind] = state[kind].filter((each) => each.id !== id);
    return done();
  }

  function setAdmin(id: string, admin: boolean) {
    const target = state.accounts.find((each) => each.id === id);
    if (!target) return refusal(404, "unknown_user");
    state.accounts = state.accounts.map((each) =>
      each.id === id ? { ...each, is_admin: admin } : each,
    );
    const others = state.people.filter((each) => each.id !== id);
    const { email, display_name } = target;
    state.people =
      admin || target.households.includes("Known")
        ? [...others, person(id, display_name, email, admin ? "admin" : "editor")]
        : others;
    return done();
  }

  function respond({ method, path, body = {} }: Call): Response {
    if (path === "/api/auth/state") return Response.json({ setup_needed: false, signed_in: true });
    if (path === "/api/auth/me") {
      return Response.json({
        id: "user-1",
        email: "alex@example.test",
        display_name: "Alex",
        is_admin: isAdmin,
        has_password: true,
        totp_on: false,
      });
    }
    if (path === "/api/households") {
      const role = isAdmin ? "admin" : "viewer";
      return Response.json({ households: [{ id: "known", name: "Known", role }] });
    }
    if (path === "/api/auth/confirm") return done();
    if (method === "GET") {
      if (path === peoplePath) return Response.json({ users: state.people });
      if (path === invitesPath) return Response.json({ invites: state.invites });
      if (path === accountsPath) return Response.json({ users: state.accounts });
      if (path === adminInvitesPath) return Response.json({ invites: state.adminInvites });
    }
    const id = path.split("/").at(-1)!;
    if (method === "POST" && path === invitesPath) return invite("invites", body as Invite);
    if (method === "POST" && path === adminInvitesPath) {
      return invite("adminInvites", body as Invite);
    }
    if (method === "DELETE" && path === `${invitesPath}/${id}`) return revoke("invites", id);
    if (method === "DELETE" && path === `${adminInvitesPath}/${id}`) {
      return revoke("adminInvites", id);
    }
    if (method === "DELETE" && path.startsWith(peoplePath) && id === "sessions") return done();
    if (method === "PATCH" && path === `${peoplePath}/${id}`) {
      const now = state.people.find((each) => each.id === id);
      if (!now) return refusal(404, "unknown_user");
      const { role, viewer_until } = now;
      // As Duckets does: asking for what's saved already is fine, whatever `was` says, but not for
      // someone who's an Admin by now.
      const saved = role !== "admin" && body.role === role && body.viewer_until === viewer_until;
      if (!saved && JSON.stringify(body.was) !== JSON.stringify({ role, viewer_until })) {
        return refusal(409, "access_changed");
      }
      state.people = state.people.map((each) =>
        each === now
          ? { ...now, role: body.role as "viewer", viewer_until: body.viewer_until as string | null }
          : each,
      );
      return done();
    }
    if (method === "DELETE" && path === `${peoplePath}/${id}`) {
      state.people = state.people.filter((each) => each.id !== id);
      return done();
    }
    if (method === "PATCH" && path === `${accountsPath}/${id}`) {
      return setAdmin(id, body.admin === true);
    }
    if (method === "DELETE" && path === `${accountsPath}/${id}`) {
      state.accounts = state.accounts.filter((each) => each.id !== id);
      state.people = state.people.filter((each) => each.id !== id);
      return done();
    }
    if (method === "POST" && path.endsWith("/reset")) {
      const link = `/reset/for-${path.split("/").at(-2)}`;
      return Response.json({ link, expires_at: inADay() }, { status: 201 });
    }
    throw new Error(`Unexpected fetch: ${method} ${path}`);
  }

  vi.stubGlobal(
    "fetch",
    vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const call: Call = {
        method: init?.method ?? "GET",
        path: String(input),
        body: init?.body ? (JSON.parse(String(init.body)) as Call["body"]) : undefined,
      };
      if (asksFirst(call)) {
        refused.push(call);
        return refusal(403, "confirm_required");
      }
      calls.push(call);
      const answer = (await handle(call)) ?? respond(call);
      if (call.path === "/api/auth/confirm") confirmed ||= answer.ok;
      return answer;
    }),
  );
  return { state, calls, refused };
}

// `before` is the address that Back goes to.
export function mountUsers(
  address: keyof typeof addresses,
  queries: object = { retry: false },
  before?: string,
) {
  const queryClient = new QueryClient({ defaultOptions: { queries } });
  window.history.replaceState({ key: "0" }, "", before ?? addresses[address]);
  if (before) window.history.pushState({ key: "1" }, "", addresses[address]);
  const view = render(<App queryClient={queryClient} />);
  return { queryClient, view };
}

export const reads = (calls: Call[], path: string) =>
  calls.filter((call) => call.method === "GET" && call.path === path);
export const writes = (calls: Call[]) =>
  calls.filter(({ method, path }) => method !== "GET" && path !== "/api/auth/confirm");

// Long enough for anything that's going to be drawn to be drawn.
export const settle = () => act(() => new Promise<void>((resolve) => setTimeout(resolve, 10)));

export const page = () => within(screen.getByRole("main"));
export const button = (name: string | RegExp) =>
  screen.getByRole<HTMLButtonElement>("button", { name });
export const isOff = (control: HTMLElement) => control.getAttribute("aria-disabled") === "true";
export const heading = () => page().getByRole("heading", { name: "Can sign in" });
export const card = (name = "Can sign in") => within(page().getByRole("region", { name }));
export const rowOf = (name: string) =>
  within(card().getByText(name, { selector: "li *" }).closest("li")!);
export const pencil = (name: string) => rowOf(name).getByRole("button", { name: /^Edit / });
export const box = (name: string | RegExp) => within(screen.getByRole("dialog", { name }));

export const confirmBox = () => screen.queryByRole("dialog", { name: "Confirm it's you" });

export async function confirmIt(user: BrowserUser) {
  const dialog = within(await screen.findByRole("dialog", { name: "Confirm it's you" }));
  await user.type(dialog.getByLabelText("Current password"), "a-made-up-confirm-password");
  await user.click(dialog.getByRole("button", { name: "Confirm" }));
}

export async function neededTo(raw = false) {
  const dialog = await screen.findByRole("dialog", { name: "Confirm it's you" });
  const line = within(dialog).getByText(/^This is needed to/).textContent!;
  return raw ? line : line.replace(/[\u2068\u2069]/g, ""); // the invisible marks around each name
}
