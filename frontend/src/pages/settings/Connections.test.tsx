import { waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, expect, test, vi } from "vitest";
import { cedar, held, maple, open, page, refused, serve } from "./testing";

const SOURCES = "/h/maple/settings/data-sources";
const MARKET = "/h/maple/settings/market-data";
const set = { quicken_path_set: true, finnhub_api_key_set: true };

const button = (name: string | RegExp) => page().queryByRole("button", { name });
const commands = () => [...document.querySelectorAll("main code")].map((code) => code.textContent);
const words = () => document.querySelector("main [data-page-body]")!.textContent!;

beforeEach(() => localStorage.clear());
afterEach(() => {
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

const QUICKEN = 'duckets households set maple --quicken-file "/Users/you/Documents/Finances.quicken"';

test.each([
  [SOURCES, {}, "No file set", "How to set it up", [QUICKEN]],
  [SOURCES, set, "File set", "How to change it", [QUICKEN, "duckets households set maple --no-quicken-file"]],
  [MARKET, {}, "No Finnhub key", "How to set it up", ["duckets households set maple --price-key-stdin"]],
  [
    MARKET,
    set,
    "Finnhub key set",
    "How to change it",
    ["duckets households set maple --price-key-stdin", "duckets households set maple --no-price-key"],
  ],
])("at %s with %o an Admin sees %s, and gets the commands", async (path, settings, says, how, expected) => {
  const user = userEvent.setup();
  serve({ settings });
  await open(path);

  expect(page().getByText(says)).not.toBeNull();
  expect(commands()).toEqual([]);
  expect(button(/^Copy/)).toBeNull();
  const opener = button(how)!;
  expect(opener.getAttribute("aria-expanded")).toBe("false");

  await user.click(opener);
  expect(opener.getAttribute("aria-expanded")).toBe("true");
  expect(commands()).toEqual(expected);
  // Said first: the command refuses to run beside a running Duckets.
  const steps = document.getElementById(opener.getAttribute("aria-controls")!)!;
  expect(steps.firstElementChild!.textContent).toBe(
    "Stop Duckets before you run this, then start it again.",
  );
  await user.click(opener);
  expect(commands()).toEqual([]);
});

test.each([
  ["editor", SOURCES, "File set", true],
  ["editor", MARKET, "Finnhub key set", true],
  ["viewer", SOURCES, "File set", false],
  ["viewer", MARKET, "Finnhub key set", false],
])("an %s at %s sees %s, and no command", async (role, path, says, told) => {
  serve({ role, settings: set });
  await open(path);

  expect(page().getByText(says)).not.toBeNull();
  expect(page().queryByText("Only an Admin can change this.") !== null).toBe(told);
  expect(within(document.querySelector("[data-page-body]")!).queryAllByRole("button")).toEqual([]);
  expect(words()).not.toMatch(/duckets households|Stop Duckets/);
  // Only for those who can use it.
  expect(words().includes("use Sync")).toBe(told && path === SOURCES);
});

test("says what each is for, with Sync as plain text", async () => {
  serve({ settings: set });
  await open(SOURCES);
  expect(words()).toContain("Where Maple Street gets its accounts.");
  expect(words()).toContain("Duckets reads a copy and never changes your Quicken file.");
  expect(words()).toContain("To read it now, use Sync in the top bar.");
  expect(page().queryByRole("link", { name: /Sync/ })).toBeNull();

  await userEvent.click(page().getByRole("link", { name: "Market data" }));
  expect(words()).toContain("Where Maple Street gets its prices.");
  expect(words()).toContain("Duckets sends them ticker symbols, never names or amounts.");
});

test("shows only whether each is set, whatever else the server sends", async () => {
  serve({
    settings: { ...set, quicken_path: "/made/up/Real.quicken", finnhub_api_key: "made-up-key" },
  });
  for (const path of [SOURCES, MARKET]) {
    const { unmount } = await open(path);
    await userEvent.click(button("How to change it")!);
    expect(document.body.innerHTML).not.toMatch(/Real\.quicken|made-up-key/);
    unmount();
  }
});

test("the command has the ID the server lists, not the address as typed", async () => {
  serve({ households: [{ ...maple, id: "0123456789abcdef" }] });
  await open("/h/%30123456789abcdef/settings/market-data");
  await userEvent.click(button("How to set it up")!);
  expect(commands()).toEqual(["duckets households set 0123456789abcdef --price-key-stdin"]);
});

test("Copy copies the command and says so", async () => {
  const user = userEvent.setup();
  const copied = held();
  serve({ settings: set });
  await open(SOURCES);
  const write = vi
    .spyOn(navigator.clipboard, "writeText")
    .mockImplementation(() => copied.answer.then(() => undefined));
  await user.click(button("How to change it")!);

  const [first, second] = page().getAllByRole("button", { name: "Copy this command" });
  await user.click(second);
  expect(write).toHaveBeenCalledExactlyOnceWith("duckets households set maple --no-quicken-file");
  expect(page().queryByText("Copied")).toBeNull();
  copied.release(new Response());

  const said = await page().findByText("Copied");
  expect(said.closest("[role=status]")).not.toBeNull();
  expect(document.activeElement).toBe(second);
  await user.click(first);
  expect(write).toHaveBeenLastCalledWith(QUICKEN);
  await waitFor(() => expect(page().getAllByText("Copied")).toHaveLength(2));
});

test.each([
  ["it's refused", () => Promise.reject(new Error("refused"))],
  [
    "the browser has none, as over plain http",
    () => {
      throw new TypeError("undefined");
    },
  ],
])("says what to do when copying fails: %s", async (_, answer) => {
  const user = userEvent.setup();
  serve();
  await open(MARKET);
  vi.spyOn(navigator.clipboard, "writeText").mockImplementation(answer);
  await user.click(button("How to set it up")!);
  await user.click(button("Copy this command")!);
  const said = await page().findByText("Couldn't copy. Select the command and copy it.");
  expect(said.closest("[role=status]")).not.toBeNull();
});

test.each([SOURCES, MARKET])("%s says when it can't be read, and claims nothing is unset", async (path) => {
  let readable = false;
  serve({
    settings: set,
    answer: (_method, asked) =>
      asked.endsWith("/settings/household") && !readable
        ? refused(403, "household_unavailable", "server text")
        : undefined,
  });
  await open(path);
  expect((await page().findByRole("alert")).textContent).toBe(
    "Duckets can't read this household's settings.",
  );
  expect(words()).not.toMatch(/No file set|No Finnhub key/);
  readable = true;
  await userEvent.click(button("Try again")!);
  await waitFor(() => expect(words()).toMatch(/File set|Finnhub key set/));
});

test("what the page offers follows the role after a switch", async () => {
  const user = userEvent.setup();
  serve({ households: [maple, cedar], settings: set });
  await open(SOURCES);
  await user.click(button("How to change it")!);
  await user.click(page().getByRole("link", { name: "Household" }));
  await user.click(button(/Switch household$/)!);
  await user.click(page().getByRole("link", { name: "Cedar Lane" }));
  await user.click(page().getByRole("link", { name: "Data sources" }));

  await waitFor(() => expect(words()).toContain("Where Cedar Lane gets its accounts."));
  await waitFor(() => expect(page().getByText("File set")).not.toBeNull());
  expect(button(/How to/)).toBeNull();
  expect(commands()).toEqual([]);
});
