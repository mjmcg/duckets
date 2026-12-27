import { act, fireEvent, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, expect, test, vi } from "vitest";
import { cedar, held, maple, never, open, page, refused, serve, settle } from "./testing";

const GENERAL = "/h/maple/settings/general";
const EASTERN = "America/New_York";
const CENTRAL = "America/Chicago";
const PACIFIC = "America/Los_Angeles";

const zones = () => page().getByRole("combobox", { name: "Time zone" }) as HTMLSelectElement;
const choose = (zone: string) => fireEvent.change(zones(), { target: { value: zone } });
const shown = () => zones().selectedOptions[0].textContent;
const button = (name: string) => page().queryByRole("button", { name });
const says = (words: string) => waitFor(() => expect(page().getByText(words)).not.toBeNull());
const changed = (name: string) => `Time zone changed to ${name}.`;

beforeEach(() => localStorage.clear());
afterEach(() => {
  vi.useRealTimers();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

const saves = (sent: ReturnType<typeof serve>["sent"]) =>
  sent.map(({ method, path, body }) => [method, path, body.time_zone]);
const toMaple = (zone: string) => ["PUT", "/api/households/maple/settings/household", zone];

test("lists the seven US zones by their everyday names, then the rest by area", async () => {
  serve();
  await open(GENERAL);

  expect(page().getByText("For everyone in Maple Street.")).not.toBeNull();
  const groups = [...zones().querySelectorAll("optgroup")];
  expect([...groups[0].children].map((option) => option.textContent)).toEqual([
    "Eastern Time",
    "Central Time",
    "Mountain Time",
    "Arizona",
    "Pacific Time",
    "Alaska",
    "Hawaii",
  ]);
  expect(groups[0].label).toBe("United States");
  expect(groups.map(({ label }) => label)).toEqual(
    expect.arrayContaining(["Africa", "America", "Asia", "Europe"]),
  );
  // Every zone once.
  const values = [...zones().options].map(({ value }) => value);
  expect(new Set(values).size).toBe(values.length);
  expect(values).toEqual(expect.arrayContaining(Intl.supportedValuesOf("timeZone")));
  for (const name of ["Indiana, Vincennes", "Sao Paulo"]) {
    expect(within(zones()).getByRole("option", { name })).not.toBeNull();
  }
  expect(shown()).toBe("Eastern Time");
});

test.each([
  ["Asia/Madeup_Place", "Madeup Place", "Asia"],
  ["Madeup", "Madeup", "Other"],
])("shows %s, which the browser doesn't list, as it is", async (zone, name, area) => {
  const { sent } = serve({ settings: { time_zone: zone } });
  await open(GENERAL);

  expect(zones().value).toBe(zone);
  expect(shown()).toBe(name);
  expect(zones().selectedOptions[0].closest("optgroup")?.label).toBe(area);
  expect(sent).toEqual([]);

  // And Undo can put it back.
  choose(CENTRAL);
  await says(changed("Central Time"));
  await userEvent.click(button("Undo")!);
  await says(changed(name));
  expect(saves(sent)).toEqual([toMaple(CENTRAL), toMaple(zone)]);
  expect(zones().value).toBe(zone);
});

test.each([
  ["editor", true],
  ["viewer", false],
])("an %s sees the zone and can't change it", async (role, told) => {
  serve({ role });
  await open(GENERAL);

  expect(page().getByText("Eastern Time")).not.toBeNull();
  expect(page().queryByRole("combobox")).toBeNull();
  expect(page().queryByText("Only an Admin can change this.") !== null).toBe(told);
});

test("saves at once, says so, and Undo puts the last one back", async () => {
  const user = userEvent.setup();
  const { sent, store } = serve();
  await open(GENERAL);

  await user.selectOptions(zones(), CENTRAL);
  await says(changed("Central Time"));
  expect(page().getByText(changed("Central Time")).closest("[role=status]")).not.toBeNull();
  expect(saves(sent)).toEqual([toMaple(CENTRAL)]);
  expect(sent[0].body).toEqual({ time_zone: CENTRAL });

  await user.click(button("Undo")!);
  expect(document.activeElement).toBe(zones());
  await says(changed("Eastern Time"));
  expect(saves(sent)).toEqual([toMaple(CENTRAL), toMaple(EASTERN)]);
  expect(store.settings.time_zone).toBe(EASTERN);
  expect(shown()).toBe("Eastern Time");
});

test("says it's saving until the server answers", async () => {
  const slow = held();
  serve({ answer: (method) => (method === "PUT" ? slow.answer : undefined) });
  await open(GENERAL);
  choose(CENTRAL);

  expect(page().getByText("Saving…")).not.toBeNull();
  expect(button("Undo")).toBeNull();
  slow.release(Response.json({ time_zone: CENTRAL, recalculated: true }));
  await says(changed("Central Time"));
  expect(page().queryByText("Saving…")).toBeNull();
});

test("three quick choices send two requests, the first and the last, and Undo goes back past both", async () => {
  const first = held();
  let puts = 0;
  const { sent } = serve({
    answer: (method) => (method === "PUT" && (puts += 1) === 1 ? first.answer : undefined),
  });
  await open(GENERAL);

  for (const zone of [CENTRAL, "America/Denver", PACIFIC]) choose(zone);
  await settle();
  expect(saves(sent)).toEqual([toMaple(CENTRAL)]);
  expect(shown()).toBe("Pacific Time");

  first.release(Response.json({ time_zone: CENTRAL, recalculated: true }));
  await says(changed("Pacific Time"));
  expect(saves(sent)).toEqual([toMaple(CENTRAL), toMaple(PACIFIC)]);
  expect(page().queryByText(changed("Central Time"))).toBeNull();
  expect(shown()).toBe("Pacific Time");

  await userEvent.click(button("Undo")!);
  await says(changed("Eastern Time"));
});

test("a choice waiting is sent though the one before it was refused", async () => {
  const first = held();
  let puts = 0;
  const { sent } = serve({
    answer: (method) => (method === "PUT" && (puts += 1) === 1 ? first.answer : undefined),
  });
  await open(GENERAL);
  choose(CENTRAL);
  choose(PACIFIC);
  first.release(refused(503, "household_busy", "The household is busy. Try again."));

  await says(changed("Pacific Time"));
  expect(saves(sent)).toEqual([toMaple(CENTRAL), toMaple(PACIFIC)]);
  expect(page().queryByRole("alert")).toBeNull();
});

test.each([
  ["leaves the page", "Appearance", null],
  ["switches household", "Household", "Cedar Lane"],
])("a choice waiting is still sent, to its own household, when the person %s", async (_, row, to) => {
  const user = userEvent.setup();
  const first = held();
  let puts = 0;
  const { sent } = serve({
    households: [maple, cedar],
    answer: (method) => (method === "PUT" && (puts += 1) === 1 ? first.answer : undefined),
  });
  await open(GENERAL);
  choose(CENTRAL);
  choose(PACIFIC);
  await user.click(page().getByRole("link", { name: row }));
  if (to) {
    await user.click(page().getByRole("button", { name: /Switch household$/ }));
    await user.click(page().getByRole("link", { name: to }));
  }
  expect(page().queryByRole("combobox")).toBeNull();

  first.release(Response.json({ time_zone: CENTRAL, recalculated: true }));
  await waitFor(() => expect(sent).toHaveLength(2));
  expect(saves(sent)).toEqual([toMaple(CENTRAL), toMaple(PACIFIC)]);
});

test("coming back while one is saving doesn't start a second queue", async () => {
  const user = userEvent.setup();
  const first = held();
  let puts = 0;
  const { sent, store } = serve({
    answer: (method) => (method === "PUT" && (puts += 1) === 1 ? first.answer : undefined),
  });
  await open(GENERAL);
  choose(CENTRAL);
  await user.click(page().getByRole("link", { name: "Appearance" }));
  await user.click(page().getByRole("link", { name: "General" }));
  await waitFor(() => expect(shown()).toBe("Central Time"));
  expect(page().getByText("Saving…")).not.toBeNull();
  choose(PACIFIC);
  await settle();
  expect(sent).toHaveLength(1);

  first.release(Response.json({ time_zone: CENTRAL, recalculated: true }));
  await says(changed("Pacific Time"));
  expect(saves(sent)).toEqual([toMaple(CENTRAL), toMaple(PACIFIC)]);
  expect(store.settings.time_zone).toBe(PACIFIC);
  expect(shown()).toBe("Pacific Time");
});

test("coming back while one is saving hears how it went", async () => {
  const user = userEvent.setup();
  const slow = held();
  serve({ answer: (method) => (method === "PUT" ? slow.answer : undefined) });
  await open(GENERAL);
  choose(CENTRAL);
  await user.click(page().getByRole("link", { name: "Appearance" }));
  await user.click(page().getByRole("link", { name: "General" }));
  slow.release(Response.json({ time_zone: CENTRAL, recalculated: false }));

  expect((await page().findByRole("alert")).textContent).toBe(STALE);
  expect(shown()).toBe("Central Time");
});

const STALE = "The time zone is saved, but Duckets couldn't work the figures out again.";

test("says when the figures weren't worked out, and Try again sends the same zone", async () => {
  const user = userEvent.setup();
  let puts = 0;
  const { sent } = serve({
    answer: (method, _path, body) =>
      method === "PUT" && (puts += 1) < 3
        ? Response.json({ ...body, recalculated: false })
        : undefined,
  });
  await open(GENERAL);
  choose(CENTRAL);

  expect((await page().findByRole("alert")).textContent).toBe(STALE);
  expect(page().queryByText(changed("Central Time"))).toBeNull();
  expect(shown()).toBe("Central Time");

  await user.click(button("Try again")!);
  expect(document.activeElement).toBe(zones());
  expect((await page().findByRole("alert")).textContent).toBe(STALE);
  await user.click(button("Try again")!);
  await says(changed("Central Time"));
  expect(saves(sent)).toEqual([CENTRAL, CENTRAL, CENTRAL].map(toMaple));
  expect(page().queryByRole("alert")).toBeNull();
});

test("a later choice that's refused doesn't hide that the figures weren't worked out", async () => {
  let puts = 0;
  serve({
    settings: { time_zone: EASTERN },
    answer: (method, path, body) => {
      if (method === "PUT") {
        return (puts += 1) === 1
          ? Response.json({ ...body, recalculated: false })
          : refused(503, "household_busy", "The household is busy. Try again.");
      }
      return path.endsWith("/settings/household") && puts > 0
        ? Response.json({ time_zone: CENTRAL })
        : undefined;
    },
  });
  await open(GENERAL);
  choose(CENTRAL);
  await page().findByRole("alert");
  choose(PACIFIC);

  await waitFor(() =>
    expect(page().getAllByRole("alert").map((alert) => alert.textContent)).toEqual([
      "The household is busy. Try again.",
      STALE,
    ]),
  );
  expect(shown()).toBe("Central Time");
  expect(button("Try again")).not.toBeNull();
});

test("a refused save puts the list back to what the server says, with its words", async () => {
  let theirs = EASTERN;
  serve({
    answer: (method, path) => {
      if (method === "PUT") {
        theirs = "America/Denver"; // someone else's change
        return refused(422, "invalid", "That <b>zone</b> isn't one Duckets knows.");
      }
      return path.endsWith("/settings/household")
        ? Response.json({ time_zone: theirs })
        : undefined;
    },
  });
  await open(GENERAL);
  choose(CENTRAL);

  expect((await page().findByRole("alert")).textContent).toBe(
    "That <b>zone</b> isn't one Duckets knows.",
  );
  await waitFor(() => expect(shown()).toBe("Mountain Time"));
  expect(button("Undo")).toBeNull();
});

const LOST = "Duckets didn't answer, so the time zone may not be saved.";
const lost: [string, () => Promise<Response> | Response][] = [
  ["the connection fails", () => Promise.reject(new TypeError("Failed to fetch"))],
  ["there's a 500", () => new Response("Internal Server Error", { status: 500 })],
];

test.each(lost)("when %s and it wasn't saved, says it may not be", async (_, answer) => {
  serve({ answer: (method) => (method === "PUT" ? answer() : undefined) });
  await open(GENERAL);
  choose(CENTRAL);

  expect((await page().findByRole("alert")).textContent).toBe(LOST);
  expect(shown()).toBe("Eastern Time");
});

test("when no answer comes in 15 seconds, says so and lets them choose again", async () => {
  let puts = 0;
  const { sent } = serve({
    answer: (method) => (method === "PUT" && (puts += 1) === 1 ? never() : undefined),
  });
  await open(GENERAL);
  vi.useFakeTimers({ toFake: ["setTimeout", "clearTimeout"] });
  choose(CENTRAL);
  await act(() => vi.advanceTimersByTimeAsync(14_999));
  expect(page().queryByRole("alert")).toBeNull();
  await act(() => vi.advanceTimersByTimeAsync(1));
  vi.useRealTimers();

  expect((await page().findByRole("alert")).textContent).toBe(LOST);
  expect(shown()).toBe("Eastern Time");
  choose(PACIFIC);
  await says(changed("Pacific Time"));
  expect(sent).toHaveLength(2);
});

test("when the answer is lost but it was saved, doesn't claim the figures were worked out", async () => {
  const user = userEvent.setup();
  let puts = 0;
  const made = serve({
    answer: (method, _path, body) => {
      if (method !== "PUT" || (puts += 1) > 1) return undefined;
      made.store.settings.time_zone = body.time_zone;
      return Promise.reject(new TypeError("Failed to fetch"));
    },
  });
  await open(GENERAL);
  choose(CENTRAL);

  expect((await page().findByRole("alert")).textContent).toBe(
    "The time zone is saved, but Duckets didn't say if it worked the figures out again.",
  );
  expect(shown()).toBe("Central Time");
  await user.click(button("Try again")!);
  await says(changed("Central Time"));
  expect(saves(made.sent)).toEqual([toMaple(CENTRAL), toMaple(CENTRAL)]);
});

test("settings that can't be read say so, and can be read again", async () => {
  let readable = false;
  serve({
    answer: (_method, path) =>
      path.endsWith("/settings/household") && !readable
        ? refused(403, "household_unavailable", "server text")
        : undefined,
  });
  await open(GENERAL);

  expect((await page().findByRole("alert")).textContent).toBe(
    "Duckets can't read this household's settings.",
  );
  expect(page().queryByRole("combobox")).toBeNull();
  readable = true;
  await userEvent.click(button("Try again")!);
  await waitFor(() => expect(shown()).toBe("Eastern Time"));
});

test("a zone's name is shown as it's kept, never as markup", async () => {
  serve({ role: "viewer", settings: { time_zone: "Asia/<b>Alex</b>" } });
  await open(GENERAL);
  expect(screen.getByText("<b>Alex<, b>")).not.toBeNull();
});
