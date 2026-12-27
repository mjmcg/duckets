import { QueryClient } from "@tanstack/react-query";
import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, test, vi } from "vitest";
import { App } from "../../App";

const maple = { id: "maple", name: "Maple Street", role: "admin" };
const cedar = { id: "cedar", name: "Cedar Lane", role: "admin" };

const ago = (days: number) => {
  const then = new Date();
  then.setDate(then.getDate() - days);
  return then.toISOString();
};

function read(id: number, change: object = {}) {
  return {
    id,
    source: "quicken",
    started_at: ago(9),
    finished_at: ago(9),
    file_label: "Quicken file",
    added: 0,
    changed: 0,
    removed: 0,
    status: "ok",
    warnings: [],
    lots_skipped: 0,
    lot_assignments_dropped: 0,
    reason: null,
    message: null,
    ...change,
  };
}
const missing = "Duckets couldn't find the Quicken file. Nothing was changed.";
const failedRead = (id: number) =>
  read(id, { status: "failed", reason: "file_missing", message: missing });
const fileImport = (id: number) => read(id, { source: "snapshot", started_at: ago(1) });

const refusal = (status: number, code: string, message: string) =>
  Response.json({ error: { code, message } }, { status });
const serverError = () => new Response("Internal Server Error", { status: 500 });
const proxyPage = () => new Response("<html>Bad gateway</html>", { status: 502 });
const noConnection = () => Promise.reject(new TypeError("Failed to fetch"));
const never = () => new Promise<Response>(() => undefined);

function held<T>() {
  let release!: (value: T) => void;
  const promise = new Promise<T>((resolve) => {
    release = resolve;
  });
  return { promise, release };
}

type Answer = () => Promise<Response> | Response;

// One household's data, changed by a test as it goes.
function data() {
  return {
    fileSet: true,
    runs: [read(1)] as object[],
    prices: { enabled: true, last_refreshed: ago(1) as string | null, securities: 5 },
    settings: undefined as Answer | undefined,
    imports: undefined as Answer | undefined,
    status: undefined as Answer | undefined,
    quicken: (() =>
      Response.json({ ok: true, message: "Read", differences: 0, reason: null })) as Answer,
    refresh: (() =>
      Response.json({ fetched: 5, failed: 0, asked: 5, skipped_disabled: false })) as Answer,
  };
}

function stubServer({ households = [maple], role }: { households?: object[]; role?: string } = {}) {
  const homes: Record<string, ReturnType<typeof data>> = { maple: data(), cedar: data() };
  const listed = role ? [{ ...maple, role }] : households;
  const fetch = vi.fn(async (input: RequestInfo | URL, _init?: RequestInit) => {
    const path = String(input);
    if (path === "/api/auth/state") return Response.json({ setup_needed: false, signed_in: true });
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
    if (path === "/api/households") return Response.json({ households: listed });
    if (path === "/api/auth/passkeys") return Response.json({ passkeys: [] });
    if (path === "/api/auth/sessions") return Response.json({ sessions: [] });
    const [, id, rest] = /^\/api\/households\/(\w+)(\/.+)$/.exec(path) ?? [];
    const home = homes[id];
    if (home) {
      if (rest === "/settings/household") {
        return home.settings?.() ?? Response.json({ time_zone: "America/New_York", quicken_path_set: home.fileSet });
      }
      if (rest === "/imports") return home.imports?.() ?? Response.json({ imports: home.runs });
      if (rest === "/prices/status") {
        return home.status?.() ?? Response.json({ current: 0, not_current: [], ...home.prices });
      }
      if (rest === "/imports/quicken") return home.quicken();
      if (rest === "/prices/refresh") return home.refresh();
      if (rest === "/accounts") return Response.json({ accounts: [] });
      if (rest === "/access/users") {
        const person = { id: "user-1", email: "alex@example.test", display_name: "Alex", role: "admin", viewer_until: null };
        return Response.json({ users: [person] });
      }
    }
    throw new Error(`Unexpected fetch: ${path}`);
  });
  vi.stubGlobal("fetch", fetch);
  const asked = (end: string) => fetch.mock.calls.filter(([path]) => String(path).endsWith(end));
  return {
    home: homes.maple,
    other: homes.cedar,
    fetch,
    asked: (end: string) => asked(end).length,
    // Which syncs were asked for, in order.
    syncs: () =>
      fetch.mock.calls
        .filter(([, init]) => init?.method === "POST")
        .map(([path]) => String(path).replace("/api/households/", "")),
  };
}

async function open(path = "/h/maple") {
  window.history.replaceState({}, "", path);
  // A read that fails is asked for once, so no test waits for the second try.
  render(<App queryClient={new QueryClient({ defaultOptions: { queries: { retry: false } } })} />);
  await screen.findByRole("banner");
  await settle();
}

const settle = () => act(() => new Promise<void>((resolve) => setTimeout(resolve, 5)));
const bar = () => within(screen.getByRole("banner"));
const sync = () => bar().getByRole("button", { name: /^Sync($|,)/ });
const panel = () => within(screen.getByRole("group", { name: "Sync" }));
const button = (name: string) => panel().getByRole("button", { name });
const quickenNow = "Sync now, Quicken";
const pricesNow = "Sync now, Market prices";
const texts = () => panel().getAllByRole("status").map((row) => row.textContent);
const waiting = (name: string) => button(name).getAttribute("aria-disabled") === "true";

async function openSync(path?: string) {
  await open(path);
  await userEvent.click(sync());
  await settle();
}

// The icon with the window shut, and the button's name.
function shows() {
  const icon = [...sync().querySelector("svg")!.classList].find((name) =>
    /^lucide-cloud/.test(name),
  );
  return [icon?.replace("lucide-", ""), sync().getAttribute("aria-label")];
}
const worked = ["cloud-check", "Sync, the last one worked"];
const failed = ["cloud-exclamation-point", "Sync, the last one failed"];
const unknown = ["cloud", "Sync"];

const shut = () => userEvent.keyboard("{Escape}");

beforeEach(() => localStorage.clear());
afterEach(() => {
  vi.useRealTimers();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

describe("the Sync button", () => {
  test.each(["admin", "editor", "viewer"])("is there for its %s, before the gear", async (role) => {
    stubServer({ role });
    await open();
    await waitFor(() => expect(shows()).toEqual(worked));

    const names =[...screen.getByRole("banner").querySelectorAll("a, button")]
      .filter((control) => !control.closest('[role="group"]'))
      .map((control) => control.getAttribute("aria-label"));
    expect(names.slice(role === "viewer" ? 1 : 2)).toEqual(["Sync, the last one worked", "Settings"]);
    if (role !== "viewer") expect(names[1]).toBe("Imports");
  });

  test.each(["/me/security", "/h/gone"])("isn't there at %s, with no household open", async (path) => {
    stubServer();
    await open(path);
    expect(bar().queryByRole("button", { name: /Sync/ })).toBeNull();
  });

  test("is the control size, and its window fits its rows", async () => {
    stubServer();
    await openSync();
    expect([...sync().classList]).toEqual(
      expect.arrayContaining(["min-h-control", "min-w-control"]),
    );
    const window = screen.getByRole("group", { name: "Sync" });
    expect([...window.classList]).toContain("w-85");
    expect([...window.classList]).not.toContain("w-60");
  });

  test.each<[string, (home: ReturnType<typeof data>) => void, string[]]>([
    ["the last read worked", () => undefined, worked],
    ["the last read failed", (home) => (home.runs = [failedRead(2), read(1)]), failed],
    ["a read worked after one that failed", (home) => (home.runs = [read(3), failedRead(2)]), worked],
    ["a file came in after a read that failed", (home) => (home.runs = [fileImport(3), failedRead(2)]), failed],
    ["there's no read yet", (home) => (home.runs = [fileImport(3)]), unknown],
    ["no Quicken file is set, after a read that failed", (home) => Object.assign(home, { fileSet: false, runs: [failedRead(2)] }), unknown],
    ["no Quicken file is set, after a read that worked", (home) => (home.fileSet = false), unknown],
    ["the reads aren't known yet", (home) => (home.imports = never), unknown],
    ["whether a file is set isn't known yet", (home) => (home.settings = never), unknown],
    ["the reads can't be read", (home) => (home.imports = serverError), unknown],
    ["whether a file is set can't be read", (home) => (home.settings = serverError), unknown],
  ])("when %s, shows and says what's known", async (_name, change, expected) => {
    const { home } = stubServer();
    change(home);
    await open();
    await settle();
    expect(shows()).toEqual(expected);
  });

  test("a later read that can't be had takes the check away", async () => {
    const { home } = stubServer();
    await openSync();
    home.imports = serverError;
    await userEvent.click(button(quickenNow));
    await settle();
    await shut();
    expect(shows()).toEqual(unknown);
  });

  test("while its window is open, shows the download cloud, still, and keeps its name", async () => {
    stubServer();
    await openSync();
    expect(shows()).toEqual(["cloud-download", "Sync, the last one worked"]);
    expect(sync().querySelector("svg")!.getAttribute("class")).not.toContain("animate");
    await shut();
    expect(shows()).toEqual(worked);
  });

  test("while one runs it fades, unless motion is off, with the window shut too", async () => {
    const { home } = stubServer();
    const answer = held<Response>();
    home.quicken = () => answer.promise;
    await openSync();
    await userEvent.click(button(quickenNow));
    await shut();

    expect(shows()).toEqual(["cloud-download", "Sync, syncing"]);
    const classes = [...sync().querySelector("svg")!.classList];
    expect(classes).toContain("motion-safe:animate-pulse");
    expect(classes).not.toContain("animate-pulse");
    await act(async () => answer.release(Response.json({ ok: true, message: "", reason: null })));
    await settle();
    expect(shows()).toEqual(worked);
  });

  test("asks about prices only once the window opens", async () => {
    const { asked } = stubServer();
    await open();
    expect([asked("/settings/household"), asked("/imports"), asked("/prices/status")]).toEqual([1, 1, 0]);
    await userEvent.click(sync());
    await settle();
    expect(asked("/prices/status")).toBe(1);
  });

  test("its window closes on going to another page", async () => {
    stubServer();
    await openSync();
    await userEvent.click(bar().getByRole("link", { name: "Imports" }));
    expect(screen.queryByRole("group", { name: "Sync" })).toBeNull();
  });
});

describe("the rows", () => {
  const full = (run: (id: number) => object) =>
    Array.from({ length: 50 }, (_unused, i) => run(50 - i));

  test.each<[string, (home: ReturnType<typeof data>) => void, string[]]>([
    ["when each last worked", () => undefined, ["QuickenLast read 9 days ago", expect.stringMatching(/^Market pricesUpdated yesterday at \d+:\d\d [AP]M$/)]],
    ["nothing yet", (home) => Object.assign(home, { runs: [], prices: { ...home.prices, last_refreshed: null } }), ["QuickenNot read yet", "Market pricesNot updated yet"]],
    ["a read that failed, and the last that worked", (home) => (home.runs = [failedRead(2), read(1)]), [`QuickenLast read 9 days agoThe last sync failed. ${missing}`, expect.anything()]],
    ["only a read that failed", (home) => (home.runs = [failedRead(2)]), [`QuickenNot read yetThe last sync failed. ${missing}`, expect.anything()]],
    ["50 imports with no read among them", (home) => (home.runs = full(fileImport)), ["QuickenNot in the last 50 imports.", expect.anything()]],
    ["50 imports with only reads that failed", (home) => (home.runs = full(failedRead)), [`QuickenNot in the last 50 imports.The last sync failed. ${missing}`, expect.anything()]],
    ["49 imports with no read among them", (home) => (home.runs = full(fileImport).slice(1)), ["QuickenNot read yet", expect.anything()]],
    ["no Quicken file", (home) => (home.fileSet = false), [expect.stringMatching(/^Market prices/)]],
    ["nothing to price", (home) => (home.prices.securities = 0), [expect.anything(), "Market pricesNothing here needs a market price."]],
    ["prices turned off", (home) => (home.prices.enabled = false), [expect.anything(), "Market pricesMarket prices are turned off on this server."]],
  ])("say %s", async (_name, change, expected) => {
    const { home } = stubServer();
    change(home);
    await openSync();
    expect(texts()).toEqual(expected);
  });

  test("a Viewer has them without buttons", async () => {
    stubServer({ role: "viewer" });
    await openSync();
    expect(texts()).toHaveLength(2);
    expect(panel().queryAllByRole("button")).toEqual([]);
  });

  test("an Editor has a button for each, and Sync all", async () => {
    stubServer({ role: "editor" });
    await openSync();
    expect(panel().getAllByRole("button").map((each) => each.getAttribute("aria-label") ?? each.textContent)).toEqual([
      quickenNow,
      pricesNow,
      "Sync all",
    ]);
  });

  // Someone using their voice says the words they see.
  test("each Sync now button's name starts with the words on it", async () => {
    stubServer();
    await openSync();
    const named = panel().getAllByRole("button").filter((each) => each.hasAttribute("aria-label"));
    expect(named).toHaveLength(2);
    for (const each of named) {
      expect(each.textContent).toBe("Sync now");
      expect(each.getAttribute("aria-label")!.startsWith(each.textContent!)).toBe(true);
    }
  });

  test.each<[string, (home: ReturnType<typeof data>) => void, string[]]>([
    ["no Quicken file", (home) => (home.fileSet = false), ["Sync now"]],
    ["prices turned off", (home) => (home.prices.enabled = false), ["Sync now"]],
    ["neither", (home) => Object.assign(home, { fileSet: false, prices: { ...home.prices, enabled: false } }), []],
  ])("with %s, there's no Sync all", async (_name, change, expected) => {
    const { home } = stubServer();
    change(home);
    await openSync();
    expect(panel().queryAllByRole("button").map((each) => each.textContent)).toEqual(expected);
  });

  test.each<[string, "settings" | "imports" | "status", string]>([
    ["whether a file is set", "settings", "QuickenDuckets can't read the last sync."],
    ["the reads", "imports", "QuickenDuckets can't read the last sync."],
    ["the prices", "status", "Market pricesDuckets can't read the last update."],
  ])("one that can't be read (%s) says so, and Try again reads it", async (_name, which, says) => {
    const { home } = stubServer({ role: "viewer" });
    home[which] = serverError;
    await openSync();
    expect(texts()).toContain(says);
    expect(sync().getAttribute("aria-label")).toBe("Sync");

    home[which] = undefined;
    await userEvent.click(button("Try again"));
    await settle();

    expect(texts()).not.toContain(says);
    expect(panel().queryByRole("button", { name: "Try again" })).toBeNull();
    expect(sync().getAttribute("aria-label")).toBe("Sync, the last one worked");
    // The cursor was on a button that's gone.
    expect(document.activeElement).toBe(sync());
  });

  test("whether a file is set can't be read: nothing offers to sync Quicken, or says it failed", async () => {
    const { home } = stubServer();
    home.settings = serverError;
    home.runs = [failedRead(2)];
    await openSync();
    expect(texts()[0]).toBe("QuickenDuckets can't read the last sync.");
    expect(panel().queryByRole("button", { name: quickenNow })).toBeNull();
    expect(panel().queryByRole("button", { name: "Sync all" })).toBeNull();
  });
});

describe("syncing", () => {
  test("one at a time: a second press of any button does nothing until it's answered", async () => {
    const { home, syncs } = stubServer();
    const answer = held<Response>();
    home.quicken = () => answer.promise;
    await openSync();
    await userEvent.dblClick(button(quickenNow));

    expect(texts()[0]).toBe("QuickenSyncing…");
    for (const name of [quickenNow, pricesNow, "Sync all"]) {
      expect(waiting(name)).toBe(true);
      await userEvent.click(button(name));
    }
    expect(syncs()).toEqual(["maple/imports/quicken"]);

    home.runs = [read(2, { started_at: ago(0) }), read(1)];
    await act(async () => answer.release(Response.json({ ok: true, message: "", reason: null })));
    await settle();
    expect(texts()[0]).toMatch(/^QuickenLast read today at /);
    expect(document.activeElement).toBe(button("Sync all")); // the last one pressed
    for (const name of [quickenNow, pricesNow, "Sync all"]) expect(waiting(name)).toBe(false);
  });

  test("Sync all does Quicken, then prices, and prices go when Quicken fails", async () => {
    const { home, syncs } = stubServer();
    const [first, second] = [held<Response>(), held<Response>()];
    home.quicken = () => first.promise;
    home.refresh = () => second.promise;
    await openSync();
    await userEvent.click(button("Sync all"));
    expect(syncs()).toEqual(["maple/imports/quicken"]);

    await act(async () => first.release(Response.json({ ok: false, message: missing, reason: "file_missing" })));
    await settle();
    expect(syncs()).toEqual(["maple/imports/quicken", "maple/prices/refresh"]);
    expect(texts()).toEqual([`QuickenLast read 9 days ago${missing}`, "Market pricesSyncing…"]);
    expect(waiting(quickenNow)).toBe(true);

    await act(async () => second.release(Response.json({ fetched: 5, failed: 0, asked: 5 })));
    await settle();
    expect(waiting("Sync all")).toBe(false);
    await shut();
    expect(shows()).toEqual(failed);
  });

  test("goes on with its window shut, and on another page", async () => {
    const { home, syncs } = stubServer();
    const answer = held<Response>();
    home.quicken = () => answer.promise;
    await openSync();
    await userEvent.click(button("Sync all"));
    await userEvent.click(bar().getByRole("link", { name: "Settings" }));
    expect(shows()).toEqual(["cloud-download", "Sync, syncing"]);

    await act(async () => answer.release(Response.json({ ok: true, message: "", reason: null })));
    await settle();
    expect(syncs()).toEqual(["maple/imports/quicken", "maple/prices/refresh"]);
    expect(shows()).toEqual(worked);
  });

  test.each<[string, Answer]>([
    ["works", () => Response.json({ ok: true, message: "", reason: null })],
    ["fails", () => Response.json({ ok: false, message: missing, reason: "file_missing" })],
    ["gets no answer", noConnection],
  ])("when it %s, everything about the household is read again, and what's typed stays", async (_name, answer) => {
    const { home, asked } = stubServer();
    home.quicken = answer;
    await openSync("/h/maple/settings/people");
    await shut();
    await userEvent.click(await screen.findByRole("button", { name: "Invite person" }));
    const field = screen.getByLabelText("Email") as HTMLInputElement;
    await userEvent.type(field, "half-typed@exa");
    await userEvent.click(sync());
    await settle();
    const before = ["/access/users", "/settings/household", "/imports", "/prices/status"].map(asked);

    await userEvent.click(button(quickenNow));
    await settle();

    expect(["/access/users", "/settings/household", "/imports", "/prices/status"].map(asked)).toEqual(
      before.map((times) => times + 1),
    );
    expect(field.isConnected).toBe(true);
    expect(field.value).toBe("half-typed@exa");
  });

  const wrong = "Something went wrong, so this sync may not have finished.";
  const unanswered = "Duckets didn't answer. The sync may still be going.";
  const busy = "The household is busy. Try again.";

  test.each<[string, Answer, string, string[]]>([
    ["failed", () => Response.json({ ok: false, message: missing, reason: "file_missing" }), missing, failed],
    ["read it but has no new figures", () => Response.json({ ok: false, message: "The figures couldn't be worked out.", reason: "not_recalculated" }), "The figures couldn't be worked out.", failed],
    ["was busy", () => Response.json({ ok: false, message: busy, reason: "busy" }), busy, worked],
    ["was refused", () => refusal(403, "not_allowed", "You can't do that here."), "You can't do that here.", failed],
    ["was told it's busy", () => refusal(503, "household_busy", busy), busy, worked],
    ["got a 500", serverError, wrong, failed],
    ["got a proxy's page", proxyPage, unanswered, unknown],
    ["got a 500 with a code", () => refusal(500, "upstream", "Nope."), wrong, failed],
    ["got a 502 with a code", () => refusal(502, "upstream", "Nope."), unanswered, unknown],
    ["got a 504 with a code", () => refusal(504, "upstream", "Nope."), unanswered, unknown],
    ["got a proxy's page that says it's fine", () => new Response("<html></html>"), unanswered, unknown],
    ["got an answer that isn't Duckets'", () => Response.json({}), unanswered, unknown],
    ["got nothing at all", () => new Response(null, { status: 200 }), unanswered, unknown],
    ["lost the connection", noConnection, unanswered, unknown],
  ])("Quicken %s", async (_name, answer, says, icon) => {
    const { home } = stubServer();
    home.quicken = answer;
    await openSync();
    await userEvent.click(button(quickenNow));
    await settle();

    expect(texts()[0]).toBe(`QuickenLast read 9 days ago${says}`);
    expect(panel().getByText(says).closest(".text-danger") !== null).toBe(icon === failed);
    expect(waiting(quickenNow)).toBe(false);
    await shut();
    expect(shows()).toEqual(icon);
  });

  const none = "Duckets got no prices. Try again later.";
  const counts = (asked: number, missed: number, fetched = asked - missed) => () =>
    Response.json({ fetched, failed: missed, asked, skipped_disabled: false });

  test.each<[string, Answer, string, string[]]>([
    ["worked", counts(5, 0), "", worked],
    ["had nothing to ask for", counts(0, 0), "", worked],
    ["was turned off meanwhile", () => Response.json({ fetched: 0, failed: 0, asked: 0, skipped_disabled: true }), "", unknown],
    ["got none", counts(5, 5), none, failed],
    ["got none of one", counts(1, 1), none, failed],
    ["missed some", counts(5, 3), "Duckets couldn't get a new price for 3 securities.", worked],
    ["missed one", counts(5, 1), "Duckets couldn't get a new price for 1 security.", worked],
    ["saved one, though each symbol failed once", counts(1, 1, 1), "Duckets couldn't get a new price for 1 security.", worked],
    ["saved past prices only", counts(5, 5, 9), "Duckets couldn't get a new price for 5 securities.", worked],
    ["got an answer that doesn't say what came", () => Response.json({ failed: 5, asked: 5 }), unanswered, unknown],
    ["was told it's busy", () => refusal(503, "household_busy", busy), busy, unknown],
    ["was refused", () => refusal(403, "not_allowed", "You can't do that here."), "You can't do that here.", failed],
    ["got a 500", serverError, wrong, failed],
    ["got a proxy's page", proxyPage, unanswered, unknown],
    ["got a 500 with a code", () => refusal(500, "upstream", "Nope."), wrong, failed],
    ["got a 502 with a code", () => refusal(502, "upstream", "Nope."), unanswered, unknown],
    ["got a 504 with a code", () => refusal(504, "upstream", "Nope."), unanswered, unknown],
    ["got an answer that isn't Duckets'", () => Response.json({}), unanswered, unknown],
    ["lost the connection", noConnection, unanswered, unknown],
  ])("prices: it %s", async (_name, answer, says, icon) => {
    const { home } = stubServer();
    home.fileSet = false;
    home.refresh = answer;
    await openSync();
    expect(sync().getAttribute("aria-label")).toBe("Sync"); // never known until one is seen here
    await userEvent.click(button(pricesNow));
    await settle();

    expect(texts()[0]).toMatch(/^Market pricesUpdated yesterday at \d+:\d\d [AP]M/);
    if (says) {
      expect(texts()[0]!.endsWith(says)).toBe(true);
      expect(panel().getByText(says).closest(".text-danger") !== null).toBe(icon === failed);
    } else expect(texts()[0]).toMatch(/M$/);
    await shut();
    expect(shows()).toEqual(icon);
  });

  // Presses, and waits until the page stops waiting. The real clock is back after it.
  async function giveUpOn(name: string) {
    vi.useFakeTimers({ toFake: ["setTimeout", "clearTimeout"] });
    fireEvent.click(button(name));
    await act(() => vi.advanceTimersByTimeAsync(299_000));
    expect(texts().join()).toContain("Syncing…");
    expect(waiting(name)).toBe(true);
    await act(() => vi.advanceTimersByTimeAsync(1_100));
    expect(texts().join()).toContain(unanswered);
    expect(waiting(name)).toBe(false);
    expect(sync().getAttribute("aria-label")).toBe("Sync");
    vi.useRealTimers();
  }
  const fine = () => Response.json({ ok: true, message: "", reason: null });
  const notFound = () => Response.json({ ok: false, message: missing, reason: "file_missing" });
  const noFigures = () =>
    Response.json({ ok: false, message: "No figures.", reason: "not_recalculated" });

  test.each<[string, "quicken" | "refresh", () => Response, string, string[]]>([
    ["Quicken worked", "quicken", fine, "", worked],
    ["Quicken failed", "quicken", notFound, missing, failed],
    // Its read is saved as one that worked.
    ["Quicken has no new figures", "quicken", noFigures, "No figures.", failed],
    ["Quicken got a 500", "quicken", serverError, wrong, failed],
    ["prices worked", "refresh", counts(5, 0), "", worked],
    ["prices missed some", "refresh", counts(5, 3), "Duckets couldn't get a new price for 3 securities.", worked],
    ["no prices came", "refresh", counts(5, 5), none, failed],
    ["prices lost their answer too", "refresh", proxyPage, unanswered, unknown],
  ])("given up on after 5 minutes, a late answer is the answer: %s", async (_name, which, late, says, icon) => {
    const { home } = stubServer();
    const answer = held<Response>();
    home[which] = () => answer.promise;
    await openSync();
    await giveUpOn(which === "quicken" ? quickenNow : pricesNow);
    await shut();

    home.runs = [read(2, { started_at: ago(0) }), read(1)];
    home.prices.last_refreshed = ago(0);
    await act(async () => answer.release(late()));
    await settle();
    expect(shows()).toEqual(icon); // with its window shut, too
    await userEvent.click(sync());
    await settle();
    const [quicken, prices] = texts();
    expect(which === "quicken" ? quicken : prices).toMatch(/(read|Updated) today at \d+:\d\d [AP]M/);
    expect((which === "quicken" ? quicken : prices)!.split(/ [AP]M/)[1]).toBe(says);
  });

  test("a late answer while everything is still being read again isn't lost", async () => {
    const { home } = stubServer();
    const answer = held<Response>();
    home.quicken = () => answer.promise;
    await openSync();
    home.imports = never;
    vi.useFakeTimers({ toFake: ["setTimeout", "clearTimeout"] });
    fireEvent.click(button(quickenNow));
    await act(() => vi.advanceTimersByTimeAsync(301_000));
    expect(texts()[0]).toBe("QuickenSyncing…");
    await act(async () => answer.release(notFound()));
    await act(() => vi.advanceTimersByTimeAsync(20_000));
    expect(texts()[0]).toBe(`QuickenLast read 9 days ago${missing}`);
    expect(sync().getAttribute("aria-label")).toBe(failed[1]);
  });

  test.each<[string, string, string]>([
    ["that connection was pressed again: it changes nothing", quickenNow, ""],
    ["Sync all was pressed: it changes nothing", "Sync all", ""],
    ["only the other one was pressed: it's still the answer", pricesNow, missing],
  ])("a late answer after %s", async (_name, next, says) => {
    const { home } = stubServer();
    const answer = held<Response>();
    home.quicken = () => answer.promise;
    await openSync();
    await giveUpOn(quickenNow);

    home.quicken = fine;
    await userEvent.click(button(next));
    await settle();
    await act(async () => answer.release(notFound()));
    await settle();
    expect(texts()[0]).toBe(`QuickenLast read 9 days ago${says}`);
    await shut();
    expect(shows()).toEqual(says ? failed : worked);
  });

  test("a late answer while the same one runs again changes nothing", async () => {
    const { home } = stubServer();
    const [first, second] = [held<Response>(), held<Response>()];
    home.quicken = () => first.promise;
    await openSync();
    await giveUpOn(quickenNow);
    home.quicken = () => second.promise;
    await userEvent.click(button(quickenNow));
    await act(async () => first.release(notFound()));
    await settle();
    expect(texts()[0]).toBe("QuickenSyncing…");
    await act(async () => second.release(fine()));
    await settle();
    expect(texts()[0]).toBe("QuickenLast read 9 days ago");
    await shut();
    expect(shows()).toEqual(worked);
  });

  test("when reading again never ends, the row still says how it went", async () => {
    const { home } = stubServer();
    home.quicken = noConnection;
    await openSync();
    home.imports = never;
    vi.useFakeTimers({ toFake: ["setTimeout", "clearTimeout"] });
    fireEvent.click(button(quickenNow));
    await act(() => vi.advanceTimersByTimeAsync(20_000));
    expect(texts()[0]).toContain(unanswered);
    expect(waiting(quickenNow)).toBe(false);
  });

  test.each<[string, object, RegExp, string[]]>([
    ["failed: red", failedRead(2), new RegExp(`^QuickenLast read 9 days agoThe last sync failed. ${missing}${unanswered}$`), failed],
    ["worked: no check", read(2, { started_at: ago(0) }), new RegExp(`^QuickenLast read today at .*M${unanswered}$`), unknown],
  ])("with no answer, when the newest saved read %s", async (_name, run, says, icon) => {
    const { home } = stubServer();
    home.quicken = () => {
      home.runs = [run, read(1)];
      return proxyPage();
    };
    await openSync();
    await userEvent.click(button(quickenNow));
    await settle();
    expect(texts()[0]).toMatch(says);
    await shut();
    expect(shows()).toEqual(icon);
  });

  test("the file was cleared meanwhile: its row goes, and the cursor stays in reach", async () => {
    const { home } = stubServer();
    await openSync();
    home.fileSet = false;
    home.quicken = () => refusal(409, "no_quicken_path", "No Quicken file is set.");
    await userEvent.click(button(quickenNow));
    await settle();
    expect(texts()).toEqual([expect.stringMatching(/^Market prices/)]);
    expect(document.activeElement).toBe(sync());
    await shut();
    expect(shows()).toEqual(unknown);
  });

  test("a file cleared after a failed sync here leaves no red", async () => {
    const { home } = stubServer();
    home.quicken = serverError;
    await openSync();
    await userEvent.click(button(quickenNow));
    await settle();
    expect(sync().getAttribute("aria-label")).toBe(failed[1]);

    home.fileSet = false;
    await userEvent.click(button(pricesNow)); // reads everything again
    await settle();
    await shut();
    expect(shows()).toEqual(worked);
  });

  test("a failure here stays red until its next press, though a newer read or update worked", async () => {
    const { home } = stubServer();
    home.quicken = noFigures;
    home.refresh = counts(5, 5);
    await openSync();
    await userEvent.click(button("Sync all"));
    await settle();
    await shut();

    home.runs = [read(2, { started_at: ago(0) }), read(1)];
    home.prices.last_refreshed = ago(0);
    home.quicken = fine;
    await userEvent.click(sync());
    await settle();
    expect(texts()[1]).toMatch(new RegExp(`^Market pricesUpdated today at .*M${none}$`));
    await userEvent.click(button(quickenNow));
    await settle();
    expect(texts()[0]).toMatch(/^QuickenLast read today at \d+:\d\d [AP]M$/);
    expect(sync().getAttribute("aria-label")).toBe(failed[1]); // the prices

    home.refresh = counts(5, 0);
    home.quicken = noFigures;
    await userEvent.click(button(quickenNow));
    await settle();
    await userEvent.click(button(pricesNow)); // reads everything again
    await settle();
    expect(texts()[0]).toMatch(/^QuickenLast read today at .*MNo figures\.$/);
    expect(texts()[1]).toMatch(/^Market pricesUpdated today at \d+:\d\d [AP]M$/);
    await shut();
    expect(shows()).toEqual(failed);
  });

  test.each<[string, Answer, string, string[]]>([
    ["a failure: still red", noFigures, "No figures.", failed],
    ["no answer: still no check", noConnection, "", unknown],
    ["one that worked: still a check", fine, "", worked],
  ])("busy after %s, and says it's busy", async (_name, before, kept, icon) => {
    const { home } = stubServer();
    home.quicken = before;
    await openSync();
    await userEvent.click(button(quickenNow));
    await settle();

    const answer = held<Response>();
    home.quicken = () => answer.promise;
    await userEvent.click(button(quickenNow));
    expect(texts()[0]).toBe("QuickenSyncing…");
    await act(async () => answer.release(Response.json({ ok: false, message: busy, reason: "busy" })));
    await settle();
    expect(texts()[0]).toBe(`QuickenLast read 9 days ago${kept}${busy}`);
    expect(panel().getByText(busy).closest(".text-danger")).toBeNull();
    await shut();
    expect(shows()).toEqual(icon);

    home.quicken = fine;
    await userEvent.click(sync());
    await userEvent.click(button(quickenNow));
    await settle();
    expect(texts()[0]).toBe("QuickenLast read 9 days ago");
    await shut();
    expect(shows()).toEqual(worked);
  });

  test("a late answer after a change of household shows nowhere else", async () => {
    const { home, other } = stubServer({ households: [maple, cedar] });
    other.runs = [];
    const answer = held<Response>();
    home.quicken = () => answer.promise;
    window.history.replaceState({ key: "0" }, "", "/h/cedar");
    window.history.pushState({ key: "1" }, "", "/h/maple");
    render(<App queryClient={new QueryClient({ defaultOptions: { queries: { retry: false } } })} />);
    await waitFor(() => expect(shows()).toEqual(worked));
    await userEvent.click(sync());
    await settle();
    await giveUpOn(quickenNow);

    await act(async () => {
      const popped = new Promise((resolve) =>
        window.addEventListener("popstate", resolve, { once: true }),
      );
      window.history.back();
      await popped;
    });
    await settle();
    await act(async () => answer.release(notFound()));
    await settle();
    expect(window.location.pathname).toBe("/h/cedar");
    expect(shows()).toEqual(unknown);
    await userEvent.click(sync());
    await settle();
    expect(texts()[0]).toBe("QuickenNot read yet");
  });

  test("one household's sync never shows in another, and is read again when it's opened", async () => {
    const { home, other, syncs } = stubServer({ households: [maple, cedar] });
    other.runs = [];
    other.fileSet = false;
    const answer = held<Response>();
    home.quicken = () => answer.promise;
    window.history.replaceState({ key: "0" }, "", "/h/cedar");
    window.history.pushState({ key: "1" }, "", "/h/maple");
    render(<App queryClient={new QueryClient({ defaultOptions: { queries: { retry: false } } })} />);
    await waitFor(() => expect(shows()).toEqual(worked));
    await userEvent.click(sync());
    await settle();
    await userEvent.click(button("Sync all"));

    await act(async () => {
      const popped = new Promise((resolve) =>
        window.addEventListener("popstate", resolve, { once: true }),
      );
      window.history.back();
      await popped;
    });
    await settle();
    expect(window.location.pathname).toBe("/h/cedar");
    expect(shows()).toEqual(unknown);

    await act(async () => answer.release(Response.json({ ok: false, message: missing, reason: "file_missing" })));
    await settle();
    expect(shows()).toEqual(unknown);
    await userEvent.click(sync());
    await settle();
    expect(document.body.textContent).not.toContain(missing);
    expect(texts()).toHaveLength(1);
    expect(waiting(pricesNow)).toBe(false);
    // What was asked for in the first household still finishes there, and only there.
    expect(syncs()).toEqual(["maple/imports/quicken", "maple/prices/refresh"]);
  });
});
