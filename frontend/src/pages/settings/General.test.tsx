import { act, fireEvent, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, expect, test, vi } from "vitest";
import { held, never, open, page, refused, serve } from "./testing";

const GENERAL = "/h/maple/settings/general";
const EASTERN = "America/New_York";
const CENTRAL = "America/Chicago";
const PACIFIC = "America/Los_Angeles";

const zones = () => page().getByRole("combobox", { name: "Time zone" }) as HTMLSelectElement;
const choose = (zone: string) => fireEvent.change(zones(), { target: { value: zone } });
const shown = () => zones().selectedOptions[0].textContent;
const button = (name: string) => page().queryByRole("button", { name });
const press = (name: string) => fireEvent.click(button(name)!);
const save = (zone: string) => {
  choose(zone);
  press("Save");
};
const goTo = (name: string) => userEvent.click(page().getByRole("link", { name }));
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

  // And it can be gone back to.
  choose(CENTRAL);
  choose(zone);
  expect(zones().value).toBe(zone);
  expect(button("Save")).toBeNull();
  expect(sent).toEqual([]);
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

test("Save and Discard show once another zone is picked, and Discard puts it back", async () => {
  const { sent } = serve();
  await open(GENERAL);
  expect(button("Save")).toBeNull();
  expect(button("Discard")).toBeNull();

  choose(CENTRAL);
  expect(shown()).toBe("Central Time");
  expect(button("Save")).not.toBeNull();
  await userEvent.click(button("Discard")!);

  expect(shown()).toBe("Eastern Time");
  expect(button("Save")).toBeNull();
  expect(button("Discard")).toBeNull();
  expect(document.activeElement).toBe(zones());
  expect(sent).toEqual([]);
});

test("only Save saves, and says so with the cursor on the list", async () => {
  const user = userEvent.setup();
  const { sent, store } = serve();
  await open(GENERAL);
  // As the arrow keys do in a closed list.
  for (const zone of [CENTRAL, "America/Denver", PACIFIC]) await user.selectOptions(zones(), zone);
  expect(sent).toEqual([]);
  await user.click(button("Save")!);

  await says(changed("Pacific Time"));
  expect(page().getByText(changed("Pacific Time")).closest("[role=status]")).not.toBeNull();
  expect(document.activeElement).toBe(zones());
  expect(saves(sent)).toEqual([toMaple(PACIFIC)]);
  expect(sent[0].body).toEqual({ time_zone: PACIFIC });
  expect(store.settings.time_zone).toBe(PACIFIC);
  expect(shown()).toBe("Pacific Time");
  for (const name of ["Save", "Discard", "Undo"]) expect(button(name)).toBeNull();
});

test("while it saves, the list and the buttons wait", async () => {
  const slow = held();
  const { sent } = serve({ answer: (method) => (method === "PUT" ? slow.answer : undefined) });
  await open(GENERAL);
  save(CENTRAL);

  await says("Saving…");
  expect(zones().getAttribute("aria-disabled")).toBe("true");
  choose(PACIFIC);
  expect(shown()).toBe("Central Time");
  for (const name of ["Save", "Discard"]) {
    expect(button(name)!.getAttribute("aria-disabled")).toBe("true");
    press(name);
  }
  expect(shown()).toBe("Central Time");

  slow.release(Response.json({ time_zone: CENTRAL, recalculated: true }));
  await says(changed("Central Time"));
  expect(page().queryByText("Saving…")).toBeNull();
  expect(zones().getAttribute("aria-disabled")).not.toBe("true");
  expect(button("Save")).toBeNull();
  expect(sent).toHaveLength(1);
});

test("leaving with a zone picked and not saved drops it without asking", async () => {
  const { sent } = serve();
  await open(GENERAL);
  choose(CENTRAL);
  await goTo("Appearance");
  expect(screen.queryByRole("dialog")).toBeNull();
  await goTo("General");
  expect(shown()).toBe("Eastern Time");
  expect(button("Save")).toBeNull();
  expect(sent).toEqual([]);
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
  save(CENTRAL);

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
  save(CENTRAL);
  await page().findByRole("alert");
  save(PACIFIC);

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
  save(CENTRAL);

  expect((await page().findByRole("alert")).textContent).toBe(
    "That <b>zone</b> isn't one Duckets knows.",
  );
  await waitFor(() => expect(shown()).toBe("Mountain Time"));
  expect(button("Save")).toBeNull();
});

const LOST = "Duckets didn't answer, so the time zone may not be saved.";
const lost: [string, () => Promise<Response> | Response][] = [
  ["the connection fails", () => Promise.reject(new TypeError("Failed to fetch"))],
  ["there's a 500", () => new Response("Internal Server Error", { status: 500 })],
];

test.each(lost)("when %s and it wasn't saved, says it may not be", async (_, answer) => {
  serve({ answer: (method) => (method === "PUT" ? answer() : undefined) });
  await open(GENERAL);
  save(CENTRAL);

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
  save(CENTRAL);
  await act(() => vi.advanceTimersByTimeAsync(14_999));
  expect(page().queryByRole("alert")).toBeNull();
  await act(() => vi.advanceTimersByTimeAsync(100));
  vi.useRealTimers();

  expect((await page().findByRole("alert")).textContent).toBe(LOST);
  expect(shown()).toBe("Eastern Time");
  save(PACIFIC);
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
  save(CENTRAL);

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
