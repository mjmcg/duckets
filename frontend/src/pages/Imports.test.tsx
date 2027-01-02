import { focusManager, QueryClient } from "@tanstack/react-query";
import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, test, vi } from "vitest";
import { App } from "../App";
import { formatDateTime } from "../lib/format";

const at = "2026-12-20T15:05:00+00:00";

function run(id: number, change: object = {}) {
  return {
    id,
    source: "quicken",
    started_at: at,
    finished_at: at,
    file_label: "a label that's never shown",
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

const account = (id: number, to_check: boolean) => ({ id, name: `Account ${id}`, to_check });

type Answer = () => Promise<Response> | Response;

const refusal = (status: number, code: string, message: string) => () =>
  Response.json({ error: { code, message } }, { status });
const serverError = () => new Response("Internal Server Error", { status: 500 });
const proxyPage = () => new Response("<html>Bad gateway</html>", { status: 502 });
const proxyFine = () => new Response("<html>Sign in to the network</html>");
const noConnection = () => Promise.reject(new TypeError("Failed to fetch"));
const never = () => new Promise<Response>(() => undefined);
const busy = refusal(503, "household_busy", "The household is busy. Try again.");
// From something between this page and Duckets, in the shape Duckets' own refusals have.
const withCodes = [500, 502, 504].map((status): [string, Answer] => [
  `a ${status} with a code`,
  refusal(status, "upstream", "Nope."),
]);

function held<T>() {
  let release!: (value: T) => void;
  const promise = new Promise<T>((resolve) => {
    release = resolve;
  });
  return { promise, release };
}

const fresh = { name: "Company 409A", state: "new" };
const known = { name: "Roth IRA", state: "existing" };
const look =
  (added: number, changed: number, removed: number, accounts: object[] = [fresh, known]) =>
  () =>
    Response.json({ accounts, added, changed, removed });
const done =
  (added: number, changed: number, removed: number, recalculated = true) =>
  () =>
    Response.json({ import_run_id: 9, added, changed, removed, recalculated });

function stubServer() {
  const server = {
    accounts: [account(1, false)] as object[],
    runs: [] as object[],
    fileSet: true,
    readAccounts: undefined as Answer | undefined,
    readRuns: undefined as Answer | undefined,
    readSettings: undefined as Answer | undefined,
    authState: undefined as Answer | undefined,
    look: look(7, 2, 1) as Answer,
    put: done(7, 2, 1) as Answer,
    sync: undefined as Answer | undefined,
  };
  const sent: { path: string; body: string; headers: unknown }[] = [];
  const fetch = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const path = String(input);
    if (path === "/api/auth/state") {
      return server.authState?.() ?? Response.json({ setup_needed: false, signed_in: true });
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
    if (path === "/api/households") {
      const households = ["maple", "cedar"].map((id) => ({ id, name: id, role: "editor" }));
      return Response.json({ households });
    }
    const [, id, rest] = /^\/api\/households\/(\w+)(\/.+)$/.exec(path) ?? [];
    if (rest === "/settings/household") {
      return server.readSettings?.() ?? Response.json({ time_zone: "America/New_York", quicken_path_set: server.fileSet });
    }
    if (id === "cedar" && rest === "/imports") return Response.json({ imports: [] });
    if (id === "cedar" && rest === "/accounts") return Response.json({ accounts: [] });
    if (rest === "/imports/quicken" && server.sync) return server.sync();
    if (rest === "/imports") return server.readRuns?.() ?? Response.json({ imports: server.runs });
    if (rest === "/accounts") {
      return server.readAccounts?.() ?? Response.json({ accounts: server.accounts });
    }
    if (rest?.startsWith("/imports/snapshot")) {
      const body = new TextDecoder().decode(init?.body as ArrayBuffer);
      sent.push({ path: rest, body, headers: init?.headers });
      return rest.endsWith("?commit=true") ? server.put() : server.look();
    }
    throw new Error(`Unexpected fetch: ${path}`);
  });
  vi.stubGlobal("fetch", fetch);
  return {
    server,
    sent,
    asked: (end: string) => fetch.mock.calls.filter(([path]) => String(path).endsWith(end)).length,
    looks: () => sent.filter(({ path }) => path === "/imports/snapshot").length,
    puts: () => sent.filter(({ path }) => path === "/imports/snapshot?commit=true").length,
  };
}

const settle = () => act(() => new Promise<void>((resolve) => setTimeout(resolve, 5)));

async function open(path = "/h/maple/imports") {
  window.history.replaceState({}, "", path);
  render(<App queryClient={new QueryClient({ defaultOptions: { queries: { retry: false } } })} />);
  await screen.findByRole("heading", { name: "Import a file" });
  await settle();
}

const main = () => within(screen.getByRole("main"));
const says = (words: string | RegExp) => main().queryByText(words) !== null;
const card = () => within(screen.getByRole("region", { name: "Import a file" }));
const cardWords = () => screen.getByRole("region", { name: "Import a file" }).textContent!;
const past = () => within(screen.getByRole("region", { name: "Past imports" }));
const button = (name: string) => card().getByRole("button", { name });
const buttons = () => card().queryAllByRole("button").map((each) => each.textContent);
const input = () => document.querySelector<HTMLInputElement>('input[type="file"]')!;

// jsdom's files can't give their bytes.
function made(text: string, name = "holdings.csv") {
  const bytes = vi.fn(async () => new TextEncoder().encode(text).buffer as ArrayBuffer);
  return Object.assign(new File([text], name, { type: "text/csv" }), { arrayBuffer: bytes });
}

async function choose(file = made("account,security\n")) {
  await userEvent.upload(input(), file);
  await settle();
  return file;
}

async function press(name: string) {
  await userEvent.click(button(name));
  await settle();
}

beforeEach(() => localStorage.clear());
afterEach(() => {
  vi.useRealTimers();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

describe("new accounts to check", () => {
  test.each([
    [1, "1 new account to check", "Say who owns it."],
    [3, "3 new accounts to check", "Say who owns each one."],
  ])("%s of them: says so, with a way there", async (count, title, line) => {
    const { server } = stubServer();
    server.accounts = [account(9, false), ...Array.from({ length: count }, (_x, i) => account(i, true))];
    await open();
    expect(says(title)).toBe(true);
    expect(says(line)).toBe(true);
    expect(says(/Every account is checked/)).toBe(false);
    await userEvent.click(main().getByRole("button", { name: "Check accounts" }));
    expect(window.location.pathname).toBe("/h/maple/imports/check");
  });

  test("every account checked: a line at the bottom leads to who owns each one", async () => {
    stubServer();
    await open();
    expect(says(/Every account is checked\./)).toBe(true);
    expect(main().getByRole("link", { name: "See who owns each one" }).getAttribute("href")).toBe(
      "/h/maple/imports/check",
    );
    expect(main().queryByRole("button", { name: "Check accounts" })).toBeNull();
  });

  test.each<[string, (server: ReturnType<typeof stubServer>["server"]) => void]>([
    ["no accounts", (server) => (server.accounts = [])],
    ["they aren't known yet", (server) => (server.readAccounts = never)],
  ])("%s: neither", async (_name, change) => {
    const { server } = stubServer();
    change(server);
    await open();
    expect(says(/new account|Every account is checked/)).toBe(false);
  });

  test("they can't be read: says so, never that they're checked, and Try again reads them", async () => {
    const { server } = stubServer();
    server.readAccounts = serverError;
    await open();
    expect(says("Duckets can't read the accounts.")).toBe(true);
    expect(says(/Every account is checked|new account/)).toBe(false);
    server.readAccounts = undefined;
    await userEvent.click(main().getByRole("button", { name: "Try again" }));
    await settle();
    expect(says("Duckets can't read the accounts.")).toBe(false);
    expect(says(/Every account is checked/)).toBe(true);
  });

  test("they were checked, and can't be read again: no longer says so", async () => {
    const { server } = stubServer();
    await open();
    server.readAccounts = serverError;
    await choose();
    await press("Import");
    expect(says(/Every account is checked/)).toBe(false);
    expect(says("Duckets can't read the accounts.")).toBe(true);
  });
});

describe("past imports", () => {
  const rows = () =>
    past()
      .queryAllByRole("listitem")
      .filter((row) => !row.parentElement!.closest("li"))
      .map((row) => row.textContent);
  const when = formatDateTime(at);

  test("newest first: when, from where and what changed, without zeros or the file's label", async () => {
    const { server } = stubServer();
    server.runs = [
      run(4, { added: 2140, changed: 3, removed: 1 }),
      run(3, { source: "snapshot", changed: 2 }),
      run(2),
      run(1, { source: "snapshot", removed: 1 }),
    ];
    await open();
    expect(rows()).toEqual([
      `${when}Quicken2,140 added, 3 changed, 1 removed`,
      `${when}File2 changed`,
      `${when}QuickenNothing new`,
      `${when}File1 removed`,
    ]);
    expect(document.body.textContent).not.toContain("a label");
  });

  test("a failed one says so, and why", async () => {
    const { server } = stubServer();
    server.runs = [run(1, { status: "failed", message: "This isn't a Quicken file." })];
    await open();
    expect(rows()).toEqual([`${when}QuickenFailedThis isn't a Quicken file.`]);
    expect(past().getByText("Failed").closest(".text-danger")).not.toBeNull();
  });

  test.each([
    [10, false],
    [11, true],
  ])("with %s, Show more is there: %s", async (count, more) => {
    const { server } = stubServer();
    server.runs = Array.from({ length: count }, (_x, i) => run(count - i, { added: count - i }));
    await open();
    expect(rows()).toHaveLength(10);
    expect(past().queryByRole("button", { name: "Show more" }) !== null).toBe(more);
    if (!more) return;
    await userEvent.click(past().getByRole("button", { name: "Show more" }));
    expect(rows()).toHaveLength(11);
    expect(past().queryByRole("button", { name: "Show more" })).toBeNull();
    expect(document.activeElement!.textContent).toBe(`${when}Quicken1 added`);
    expect(says("Only the last 50 are listed.")).toBe(false);
  });

  test("at 50, says under the last that there may be more", async () => {
    const { server } = stubServer();
    server.runs = Array.from({ length: 50 }, (_x, i) => run(50 - i));
    await open();
    expect(says("Only the last 50 are listed.")).toBe(false);
    await userEvent.click(past().getByRole("button", { name: "Show more" }));
    expect(rows()).toHaveLength(50);
    expect(says("Only the last 50 are listed.")).toBe(true);
  });

  test.each<[string, object, string, string[]]>([
    ["one", { warnings: ["Stock splits kept as Other, with no ratio (1)"] }, "1 warning", ["Stock splits kept as Other, with no ratio (1)"]],
    ["the server's, then the counts", { warnings: ["<b>A</b>"], lots_skipped: 2, lot_assignments_dropped: 3 }, "3 warnings", ["<b>A</b>", "2 tax lots were left out.", "3 tax lot choices were left out."]],
    ["one of each count", { lots_skipped: 1, lot_assignments_dropped: 1 }, "2 warnings", ["1 tax lot was left out.", "1 tax lot choice was left out."]],
  ])("warnings open in place: %s", async (_name, change, name, lines) => {
    const { server } = stubServer();
    server.runs = [run(1, change)];
    await open();
    const toggle = past().getByRole("button", { name: `${name}, ${when}` });
    expect(toggle.textContent).toBe(name);
    expect(toggle.getAttribute("aria-expanded")).toBe("false");
    expect(says(lines[0])).toBe(false);

    await userEvent.click(toggle);
    expect(toggle.getAttribute("aria-expanded")).toBe("true");
    const list = within(past().getAllByRole("list")[1]);
    expect(list.getAllByRole("listitem").map((line) => line.textContent)).toEqual(lines);
    expect(document.querySelector("main b")).toBeNull();

    await userEvent.click(toggle);
    expect(says(lines[0])).toBe(false);
  });

  test("a read with none has no button for them", async () => {
    const { server } = stubServer();
    server.runs = [run(1)];
    await open();
    expect(past().queryByRole("button")).toBeNull();
  });

  const hint = "To read Quicken, use Sync at the top of the page.";
  test.each<[string, (server: ReturnType<typeof stubServer>["server"]) => void, boolean]>([
    ["a Quicken file is set", () => undefined, true],
    ["none is set", (server) => (server.fileSet = false), false],
    ["it isn't known whether one is", (server) => (server.readSettings = serverError), false],
  ])("nothing yet, and %s", async (_name, change, shown) => {
    const { server } = stubServer();
    change(server);
    await open();
    expect(says("Nothing yet.")).toBe(true);
    expect(says(hint)).toBe(shown);
    if (shown) expect(main().getByText(hint).querySelector("a, button")).toBeNull();
  });

  test("they can't be read: says so, not that there's nothing, and Try again reads them", async () => {
    const { server } = stubServer();
    server.readRuns = serverError;
    await open();
    expect(says("Duckets can't read past imports.")).toBe(true);
    expect(says("Nothing yet.")).toBe(false);
    server.readRuns = undefined;
    await userEvent.click(past().getByRole("button", { name: "Try again" }));
    await settle();
    expect(says("Nothing yet.")).toBe(true);
  });
});

describe("choosing a file", () => {
  const intro =
    "For investment accounts Quicken doesn't have. List what each one holds in Duckets' template. Duckets can't read files from a bank or brokerage yet.";

  test("the card says what it's for, opens the picker, and links to the template", async () => {
    stubServer();
    await open();
    expect(card().getByText(intro)).not.toBeNull();
    expect(input().accept).toBe(".csv");
    expect(input().hidden).toBe(true);
    const picked = vi.spyOn(input(), "click");
    await userEvent.click(button("Choose a file"));
    expect(picked).toHaveBeenCalledTimes(1);
    const template = card().getByRole("link", { name: "Get the template" }) as HTMLAnchorElement;
    expect(template.getAttribute("href")).toBe("/api/households/maple/snapshot-template");
    expect(template.download).toBe("duckets-holdings-template.csv");
  });

  test("is read once, and Import sends the same bytes the look did", async () => {
    const { sent } = stubServer();
    await open();
    const file = made("\ufeffaccount,security\n<b>x</b>,vti\n");
    await choose(file);
    file.arrayBuffer.mockResolvedValue(new TextEncoder().encode("changed on disk").buffer);
    await press("Import");

    expect(file.arrayBuffer).toHaveBeenCalledTimes(1);
    expect(sent.map(({ path }) => path)).toEqual([
      "/imports/snapshot",
      "/imports/snapshot?commit=true",
    ]);
    expect(sent[0].body).toContain("<b>x</b>,vti");
    expect(sent[1]).toEqual({ ...sent[0], path: sent[1].path });
    expect(sent[0].headers).toEqual({
      "X-Duckets-Request": "1",
      "Content-Type": "text/csv",
      "X-Duckets-Person": "user-1",
    });
  });

  test.each([
    [10_485_760, 1],
    [10_485_761, 0],
  ])("one of %s bytes: looks sent %s", async (size, sentLooks) => {
    const { looks } = stubServer();
    await open();
    await choose(Object.defineProperty(made("x"), "size", { value: size }));
    expect(looks()).toBe(sentLooks);
    expect(says("This file is over 10 MB, the most Duckets can take.")).toBe(sentLooks === 0);
  });

  test("one that can't be read says so, and the same one can be chosen again", async () => {
    const { looks } = stubServer();
    await open();
    const file = made("x");
    file.arrayBuffer.mockRejectedValueOnce(new DOMException("Gone", "NotReadableError"));
    await choose(file);
    expect(says("Duckets can't read this file. Choose it again.")).toBe(true);
    expect(looks()).toBe(0);
    expect(input().value).toBe("");

    await choose(file);
    expect(says("Duckets can't read this file. Choose it again.")).toBe(false);
    expect(button("Import")).not.toBeNull();
  });

  test("while it's looked at, Discard ends it, and the late answer shows nothing", async () => {
    const { server } = stubServer();
    const answer = held<Response>();
    server.look = () => answer.promise;
    await open();
    await choose();
    expect(cardWords()).toContain("holdings.csv");
    expect(cardWords()).toContain("Looking at the file…");
    expect(buttons()).toEqual(["Discard"]);
    await press("Discard");
    await act(async () => answer.release(look(7, 2, 1)()));
    await settle();
    expect(card().getByText(intro)).not.toBeNull();
    expect(buttons()).toEqual(["Choose a file"]);
    expect(document.activeElement).toBe(button("Choose a file"));
  });

  test("an earlier file's late answer never shows for a later one", async () => {
    const { server } = stubServer();
    const first = held<Response>();
    server.look = () => first.promise;
    await open();
    await choose(made("first", "first.csv"));
    await press("Discard");
    server.look = look(0, 5, 0, [known]);
    await choose(made("second", "second.csv"));
    await act(async () => first.release(look(7, 2, 1)()));
    await settle();
    expect(cardWords()).toContain("second.csv");
    expect(cardWords()).toContain("Changes 5 holdings.");
  });
});

describe("the look", () => {
  const cannotUndo = "An import can't be undone.";
  const already = "Everything in this file is already in Duckets.";

  test("names the file and each account, and moves the cursor to it", async () => {
    stubServer();
    await open();
    await choose();
    expect(card().getAllByRole("listitem").map((line) => line.textContent)).toEqual([
      "Company 409ANew account",
      "Roth IRAAlready in Duckets",
    ]);
    expect(document.activeElement!.textContent).toBe("holdings.csv");
    expect(buttons()).toEqual(["Import", "Discard"]);
  });

  test.each([
    [7, 2, 1, "Adds 7 holdings, changes 2, and removes 1 old tax lot."],
    [1, 0, 0, "Adds 1 holding."],
    [7, 2, 0, "Adds 7 holdings and changes 2."],
    [0, 1, 0, "Changes 1 holding."],
    [0, 2, 3, "Changes 2 holdings and removes 3 old tax lots."],
    [0, 0, 1, "Removes 1 old tax lot."],
    [2140, 0, 0, "Adds 2,140 holdings."],
  ])("%s, %s and %s: %s", async (added, changed, removed, words) => {
    const { server } = stubServer();
    server.look = look(added, changed, removed);
    await open();
    await choose();
    expect(card().getByText(words)).not.toBeNull();
  });

  test.each<[string, object[], string]>([
    ["a new account", [fresh, known], `Already have that new account? Discard this, and give it the same name in the file as last time. ${cannotUndo}`],
    ["two new accounts", [fresh, { ...fresh, name: "B" }], `Already have one of those new accounts? Discard this, and give it the same name in the file as last time. ${cannotUndo}`],
    ["only known accounts", [known], cannotUndo],
  ])("with %s, says what can't be undone", async (_name, accounts, words) => {
    const { server } = stubServer();
    server.look = look(1, 0, 0, accounts);
    await open();
    await choose();
    expect(card().getByText(words)).not.toBeNull();
  });

  test.each<[string, object[], string]>([
    ["everything is there already", [known], already],
    ["the untouched template", [], "This file has no holdings."],
  ])("nothing to do (%s): no Import", async (_name, accounts, words) => {
    const { server } = stubServer();
    server.look = look(0, 0, 0, accounts);
    await open();
    await choose();
    expect(card().getByText(words)).not.toBeNull();
    expect(says(new RegExp(cannotUndo))).toBe(false);
    expect(buttons()).toEqual(["Discard"]);
  });

  test("a file and an account named like a page's code show as typed", async () => {
    const { server } = stubServer();
    server.look = look(1, 0, 0, [{ name: "<b>Alex</b>", state: "new" }]);
    await open();
    await choose(made("x", "<b>Alex</b>.csv"));
    expect(card().getByText("<b>Alex</b>")).not.toBeNull();
    expect(card().getByText("<b>Alex</b>.csv")).not.toBeNull();
    expect(document.querySelector("main b")).toBeNull();
  });

  const mistakes = (count: number, total: number) => () =>
    Response.json(
      {
        error: {
          code: "invalid_snapshot",
          message: "This file has mistakes. Nothing was imported.",
          lines: Array.from({ length: count }, (_x, i) => ({ line: i + 4, message: `<i>Wrong ${i}</i>` })),
          total,
        },
      },
      { status: 422 },
    );

  test.each([
    [1, 1, "This file has 1 mistake, so nothing was imported.", null],
    [3, 3, "This file has 3 mistakes, so nothing was imported.", null],
    [100, 100, "This file has 100 mistakes, so nothing was imported.", null],
    [100, 123, "This file has 123 mistakes, so nothing was imported.", "and 23 more."],
  ])("%s of %s mistakes are listed", async (count, total, title, more) => {
    const { server } = stubServer();
    server.look = mistakes(count, total);
    await open();
    await choose();
    expect(document.activeElement!.textContent).toBe(title);
    const lines = card().getAllByRole("listitem").map((line) => line.textContent);
    expect(lines).toHaveLength(count);
    expect(lines[0]).toBe("Line 4<i>Wrong 0</i>");
    expect(card().queryByText(/^and .* more\.$/)?.textContent ?? null).toBe(more);
    expect(document.querySelector("main i")).toBeNull();
    expect(buttons()).toEqual(["Choose the fixed file", "Discard"]);

    server.look = look(1, 0, 0);
    await choose();
    expect(buttons()).toEqual(["Import", "Discard"]);
  });

  test.each([
    [409, "snapshot_refused", "Brokerage comes from Quicken. A file can only bring in accounts Quicken doesn't have."],
    [422, "invalid", "Duckets can't read this file. Save it as CSV (UTF-8)."],
    [413, "body_too_large", "The request body is larger than 10 MB."],
  ])("a file refused with %s %s says why, in the server's words", async (status, code, words) => {
    const { server } = stubServer();
    server.look = refusal(status, code, words);
    await open();
    await choose();
    expect(cardWords()).toContain("This file can't be used, so nothing was imported.");
    expect(card().getByText(words)).not.toBeNull();
    expect(buttons()).toEqual(["Choose another file", "Discard"]);
  });

  test("a busy household isn't the file's fault: Look again looks at the same file", async () => {
    const { server, looks } = stubServer();
    server.look = busy;
    await open();
    await choose();
    expect(cardWords()).toContain("The household is busy. Try again.");
    expect(cardWords()).not.toContain("can't be used");
    expect(buttons()).toEqual(["Look again", "Discard"]);
    server.look = look(1, 0, 0);
    await press("Look again");
    expect(looks()).toBe(2);
    expect(buttons()).toEqual(["Import", "Discard"]);
  });

  test.each<[string, Answer]>([
    ["the connection failed", noConnection],
    ["a 500", serverError],
    ["a proxy's page", proxyPage],
    ...withCodes,
    ["a proxy's page that says it's fine", proxyFine],
    ["an answer that isn't Duckets'", () => Response.json({})],
  ])("no answer (%s): Look again", async (_name, answer) => {
    const { server } = stubServer();
    server.look = answer;
    await open();
    await choose();
    expect(card().getByText("Duckets didn't answer. Try again.")).not.toBeNull();
    expect(cardWords()).not.toMatch(/nothing was/i);
    expect(buttons()).toEqual(["Look again", "Discard"]);
  });

  test("no answer in 60 seconds", async () => {
    const { server } = stubServer();
    server.look = never;
    await open();
    await choose();
    vi.useFakeTimers({ toFake: ["setTimeout", "clearTimeout"] });
    fireEvent.click(button("Discard"));
    fireEvent.change(input(), { target: { files: [made("x")] } });
    await act(() => vi.advanceTimersByTimeAsync(59_000));
    expect(cardWords()).toContain("Looking at the file…");
    await act(() => vi.advanceTimersByTimeAsync(1_100));
    expect(cardWords()).toContain("Duckets didn't answer. Try again.");
  });
});

describe("importing", () => {
  const already = "Everything in this file is already in Duckets.";
  const left = "Duckets didn't answer. This is what's left to import.";
  const unsure = "Duckets didn't answer, so this may already be imported.";

  test.each<[number, number, number, string]>([
    [7, 2, 1, "Imported: 7 holdings added, 2 changed, 1 old tax lot removed."],
    [1, 0, 0, "Imported: 1 holding added."],
    [0, 2, 0, "Imported: 2 holdings changed."],
    [0, 0, 3, "Imported: 3 old tax lots removed."],
    [0, 0, 0, already],
  ])("%s, %s and %s: %s", async (added, changed, removed, words) => {
    const { server } = stubServer();
    server.put = done(added, changed, removed);
    await open();
    await choose();
    await press("Import");
    expect(card().getByText(words)).not.toBeNull();
    expect(document.activeElement!.textContent).toBe(words);
    expect(buttons()).toEqual(["Choose a file"]);
    expect(cardWords()).not.toContain("figures");
  });

  test("reads everything about the household again, so a new account is one to check", async () => {
    const { server, asked } = stubServer();
    await open();
    await choose();
    const before = ["/accounts", "/maple/imports", "/settings/household"].map(asked);
    server.accounts = [account(1, false), account(2, true)];
    server.runs = [run(9, { source: "snapshot", added: 7 })];
    await press("Import");
    expect(["/accounts", "/maple/imports", "/settings/household"].map(asked)).toEqual(
      before.map((times) => times + 1),
    );
    expect(says("1 new account to check")).toBe(true);
    expect(past().getByText("7 added")).not.toBeNull();
  });

  test("when the figures couldn't be worked out, says so after what came in", async () => {
    const { server } = stubServer();
    server.put = done(7, 0, 0, false);
    await open();
    await choose();
    await press("Import");
    expect(card().getByText("Imported: 7 holdings added.")).not.toBeNull();
    expect(
      card().getByText(
        "Duckets couldn't work out the new figures. It tries again at the next import or sync.",
      ),
    ).not.toBeNull();
  });

  test("while it's sent, a second press and Discard do nothing", async () => {
    const { server, puts } = stubServer();
    const answer = held<Response>();
    server.put = () => answer.promise;
    await open();
    await choose();
    await userEvent.dblClick(button("Import"));
    expect(button("Importing…").getAttribute("aria-disabled")).toBe("true");
    expect(button("Discard").getAttribute("aria-disabled")).toBe("true");
    await press("Importing…");
    await press("Discard");
    expect(cardWords()).toContain("holdings.csv");
    expect(puts()).toBe(1);
    await act(async () => answer.release(done(7, 2, 1)()));
    await settle();
    expect(cardWords()).toContain("Imported: ");
  });

  test.each<[string, Answer, string]>([
    ["busy", busy, "The household is busy. Try again."],
    ["refused", refusal(409, "snapshot_refused", "Line 4: The date is after today."), "Line 4: The date is after today."],
    ["not allowed any more", refusal(403, "not_allowed", "You can't do that here."), "You can't do that here."],
  ])("Duckets says no (%s): its words, nothing changed, and Import can be pressed again", async (_name, answer, words) => {
    const { server, puts, looks } = stubServer();
    server.put = answer;
    await open();
    await choose();
    await press("Import");
    expect(card().getByRole("alert").textContent).toBe(`${words} Nothing was changed.`);
    expect(looks()).toBe(1);
    expect(document.activeElement).toBe(button("Import"));

    server.put = done(1, 0, 0);
    await press("Import");
    expect(puts()).toBe(2);
    expect(card().getByText("Imported: 1 holding added.")).not.toBeNull();
  });

  const lost: [string, Answer][] = [
    ["the connection failed", noConnection],
    ["a 500", serverError],
    ["a proxy's page", proxyPage],
    ...withCodes,
    ["a proxy's page that says it's fine", proxyFine],
    ["an answer that isn't Duckets'", () => Response.json({})],
  ];

  test.each(lost)("no answer (%s), and it had worked: everything is there", async (_name, answer) => {
    const { server, looks, asked } = stubServer();
    await open();
    await choose();
    server.put = answer;
    server.look = look(0, 0, 0, [known]);
    const before = asked("/maple/imports");
    await press("Import");
    expect(looks()).toBe(2);
    expect(card().getByText(already)).not.toBeNull();
    expect(buttons()).toEqual(["Discard"]);
    expect(asked("/maple/imports")).toBe(before + 1);
    expect(cardWords()).not.toMatch(/nothing was/i);
  });

  test.each(lost)("no answer (%s), and it hadn't, or hasn't yet: what's left", async (_name, answer) => {
    const { server, puts, sent } = stubServer();
    server.put = answer;
    await open();
    await choose();
    await press("Import");
    expect(card().getByText(left)).not.toBeNull();
    expect(cardWords()).toContain("Adds 7 holdings, changes 2, and removes 1 old tax lot.");
    expect(cardWords()).not.toMatch(/nothing was/i);

    server.put = done(7, 2, 1);
    await press("Import");
    expect(puts()).toBe(2);
    expect(new Set(sent.map(({ body }) => body)).size).toBe(1);
    expect(cardWords()).toContain("Imported: ");
  });

  test.each<[string, Answer]>([
    ["busy", busy],
    ["refused", refusal(409, "snapshot_refused", "Line 4: The date is after today.")],
    ...lost,
  ])("no answer, and no second look (%s): may already be imported, and Look again", async (_name, answer) => {
    const { server } = stubServer();
    await open();
    await choose();
    server.put = noConnection;
    server.look = answer;
    await press("Import");
    expect(card().getByText(unsure)).not.toBeNull();
    expect(cardWords()).not.toMatch(/nothing was/i);
    expect(buttons()).toEqual(["Look again", "Discard"]);

    // What it finds then is still after an answer that was lost.
    server.look = look(7, 2, 1);
    await press("Look again");
    expect(card().getByText(left)).not.toBeNull();
  });

  test("after a lost answer, a refusal doesn't say nothing was changed", async () => {
    const { server } = stubServer();
    server.put = noConnection;
    await open();
    await choose();
    await press("Import");
    server.put = busy;
    await press("Import");
    expect(card().getByRole("alert").textContent).toBe(
      "The household is busy. Try again. This file may already be imported.",
    );
    expect(cardWords()).not.toMatch(/nothing was/i);
  });

  test("no answer in 60 seconds, and one that comes later is read", async () => {
    const { server, looks, asked } = stubServer();
    const answer = held<Response>();
    server.put = () => answer.promise;
    await open();
    await choose();
    vi.useFakeTimers({ toFake: ["setTimeout", "clearTimeout"] });
    fireEvent.click(button("Import"));
    await act(() => vi.advanceTimersByTimeAsync(59_000));
    expect(button("Importing…")).not.toBeNull();
    expect(looks()).toBe(1);
    await act(() => vi.advanceTimersByTimeAsync(1_100));
    expect(looks()).toBe(2);
    expect(card().getByText(left)).not.toBeNull();

    const before = asked("/maple/imports");
    await act(async () => answer.release(done(7, 2, 1)()));
    await act(() => vi.advanceTimersByTimeAsync(10));
    expect(asked("/maple/imports")).toBe(before + 1);
  });

  test("leaving drops a file that's only looked at, without asking", async () => {
    stubServer();
    await open();
    await choose();
    await userEvent.click(screen.getByRole("link", { name: "Settings" }));
    await userEvent.click(screen.getByRole("link", { name: "Imports" }));
    await settle();
    expect(buttons()).toEqual(["Choose a file"]);
  });

  test("leaving doesn't stop an import, and what it brought in is read", async () => {
    const { server, asked, looks } = stubServer();
    const answer = held<Response>();
    server.put = () => answer.promise;
    await open();
    await choose();
    await press("Import");
    await userEvent.click(screen.getByRole("link", { name: "Settings" }));
    const before = asked("/maple/imports");
    await act(async () => answer.release(done(7, 2, 1)()));
    await settle();
    expect(asked("/maple/imports")).toBe(before + 1);
    expect(looks()).toBe(1);
  });

  test("an answer lost after leaving: the household is read again, and the file isn't sent", async () => {
    const { server, asked, sent } = stubServer();
    const answer = held<Response>();
    server.put = () => answer.promise;
    await open();
    await choose();
    await press("Import");
    await userEvent.click(screen.getByRole("link", { name: "Settings" }));
    const before = asked("/maple/imports");
    await act(async () => answer.release(serverError()));
    await settle();
    expect(asked("/maple/imports")).toBe(before + 1);
    expect(sent).toHaveLength(2);
  });

  test("a file, and an import's answer, never show in another household", async () => {
    const { server } = stubServer();
    const answer = held<Response>();
    server.put = () => answer.promise;
    window.history.replaceState({ key: "0" }, "", "/h/cedar/imports");
    window.history.pushState({ key: "1" }, "", "/h/maple/imports");
    render(<App queryClient={new QueryClient({ defaultOptions: { queries: { retry: false } } })} />);
    await screen.findByRole("heading", { name: "Import a file" });
    await choose();
    await press("Import");
    await act(async () => {
      const popped = new Promise((resolve) =>
        window.addEventListener("popstate", resolve, { once: true }),
      );
      window.history.back();
      await popped;
    });
    await settle();
    expect(window.location.pathname).toBe("/h/cedar/imports");
    expect(buttons()).toEqual(["Choose a file"]);
    await act(async () => answer.release(done(7, 2, 1)()));
    await settle();
    expect(cardWords()).not.toContain("Imported");
    expect(document.body.textContent).not.toContain("holdings.csv");
  });

  // p7-25's first test, with a chosen file.
  test("a failed sign-in check keeps the chosen file, and it can still be imported", async () => {
    const { server, looks } = stubServer();
    await open();
    await choose();
    const name = card().getByText("holdings.csv");
    server.authState = () => new Response(null, { status: 503 });
    act(() => {
      focusManager.setFocused(false);
      focusManager.setFocused(true);
    });
    await screen.findByRole("button", { name: "Try again" });
    expect(card().getByText("holdings.csv")).toBe(name);
    expect(looks()).toBe(1);

    server.authState = undefined;
    await userEvent.click(screen.getByRole("button", { name: "Try again" }));
    await waitFor(() => expect(screen.queryByRole("button", { name: "Try again" })).toBeNull());
    await press("Import");
    expect(cardWords()).toContain("Imported: 7 holdings added, 2 changed, 1 old tax lot removed.");
  });
});

describe("switching household", () => {
  const person = () => screen.getByRole("button", { name: /your menu$/ });

  async function switchTo(name: string) {
    await userEvent.click(person());
    const list = screen.getByRole("group", { name: "Household" });
    await userEvent.click(within(list).getByRole("link", { name }));
    await settle();
  }

  async function goBack() {
    await act(async () => {
      const popped = new Promise((resolve) =>
        window.addEventListener("popstate", resolve, { once: true }),
      );
      window.history.back();
      await popped;
    });
    await settle();
  }

  test("lets go of a chosen file, and Back returns to the household before without it", async () => {
    const { puts, asked } = stubServer();
    await open();
    await choose();

    await switchTo("cedar");

    expect(window.location.pathname).toBe("/h/cedar/imports");
    expect(buttons()).toEqual(["Choose a file"]);
    expect(document.body.textContent).not.toContain("holdings.csv");

    await goBack();

    expect(window.location.pathname).toBe("/h/maple/imports");
    expect(buttons()).toEqual(["Choose a file"]);
    expect(document.querySelector("[aria-live=polite]")!.textContent).toBe("");
    expect(puts()).toBe(0);
    expect(asked("/households/cedar/imports/snapshot")).toBe(0);
  });

  test("an import under way finishes in its own, and says nothing in the other", async () => {
    const { server, puts, asked } = stubServer();
    const answer = held<Response>();
    server.put = () => answer.promise;
    await open();
    await choose();
    await press("Import");

    await switchTo("cedar");
    await act(async () => answer.release(done(7, 2, 1)()));
    await settle();

    expect(puts()).toBe(1);
    expect(asked("/households/maple/imports/snapshot?commit=true")).toBe(1);
    expect(buttons()).toEqual(["Choose a file"]);
    expect(cardWords()).not.toContain("Imported");
    expect(document.body.textContent).not.toContain("holdings.csv");
  });

  test("a sync under way finishes in its own, and says nothing in the other", async () => {
    const { server, asked } = stubServer();
    const answer = held<Response>();
    server.sync = () => answer.promise;
    await open();
    await userEvent.click(screen.getByRole("button", { name: "Sync" }));
    await userEvent.click(await screen.findByRole("button", { name: "Sync now, Quicken" }));
    expect(screen.getByRole("button", { name: "Sync, syncing" })).not.toBeNull();

    await switchTo("cedar");
    await act(async () =>
      answer.release(Response.json({ ok: false, message: "made-up reason", reason: null })),
    );
    await settle();

    expect(asked("/households/maple/imports/quicken")).toBe(1);
    expect(asked("/households/cedar/imports/quicken")).toBe(0);
    await userEvent.click(screen.getByRole("button", { name: "Sync" }));
    await settle();
    expect(document.body.textContent).not.toContain("made-up reason");
    expect(document.body.textContent).not.toContain("Syncing…");
  });
});
