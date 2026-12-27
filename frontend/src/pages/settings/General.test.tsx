import { onlineManager } from "@tanstack/react-query";
import { act, fireEvent, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, expect, test, vi } from "vitest";
import { held, lost, NOT_YET, open, page, refused, serve, settle, waitTooLong } from "./testing";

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
  onlineManager.setOnline(true);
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

test("the saved zone picked again isn't kept: a change by someone else shows, with nothing to save", async () => {
  const { store } = serve();
  await open(GENERAL);
  choose(CENTRAL);
  choose(EASTERN);
  expect(button("Save")).toBeNull();

  store.settings.time_zone = PACIFIC;
  act(() => void window.dispatchEvent(new Event("visibilitychange"))); // back to this tab
  await waitFor(() => expect(shown()).toBe("Pacific Time"));
  for (const name of ["Save", "Discard"]) expect(button(name)).toBeNull();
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

test("Try again for the figures goes while another zone is picked, and the message stays", async () => {
  const { sent } = serve({
    answer: (method, _path, body) =>
      method === "PUT" ? Response.json({ ...body, recalculated: false }) : undefined,
  });
  await open(GENERAL);
  save(CENTRAL);
  await page().findByRole("alert");
  expect(button("Try again")).not.toBeNull();

  choose(PACIFIC);
  expect(button("Try again")).toBeNull();
  expect(page().getByRole("alert").textContent).toBe(STALE);
  press("Discard");
  expect(shown()).toBe("Central Time");
  expect(button("Try again")).not.toBeNull();
  expect(sent).toHaveLength(1);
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
  expect(shown()).toBe("Pacific Time");
  press("Discard");
  expect(shown()).toBe("Central Time");
  expect(page().getByRole("alert").textContent).toBe(STALE);
  expect(button("Try again")).not.toBeNull();
});

test("a refused save keeps the zone picked, and Discard goes back to what the server says", async () => {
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
  expect(shown()).toBe("Central Time");
  expect(button("Save")!.getAttribute("aria-disabled")).not.toBe("true");
  await userEvent.click(button("Discard")!);
  expect(shown()).toBe("Mountain Time");
  expect(document.activeElement).toBe(zones());
  for (const name of ["Save", "Discard"]) expect(button(name)).toBeNull();
  expect(page().queryByRole("alert")).toBeNull();
});

test("a refused save isn't called saved because someone else has set the same zone", async () => {
  const BUSY = "The household is busy. Try again.";
  const made = serve({
    answer: (method) => {
      if (method !== "PUT") return undefined;
      made.store.settings.time_zone = CENTRAL; // someone else's change
      return refused(503, "household_busy", BUSY);
    },
  });
  await open(GENERAL);
  save(CENTRAL);

  expect((await page().findByRole("alert")).textContent).toBe(BUSY);
  await waitFor(() => expect(button("Save")).toBeNull());
  expect(page().getAllByRole("alert").map((alert) => alert.textContent)).toEqual([BUSY]);
  expect(shown()).toBe("Central Time");
});

const LOST = "Duckets didn't answer, so the time zone may not be saved.";

test.each([
  ["the connection fails", lost],
  ["there's a 500", () => new Response("Internal Server Error", { status: 500 })],
])("when %s and it wasn't saved, says it may not be, and Save sends it again", async (_, answer) => {
  let puts = 0;
  const { sent } = serve({
    answer: (method) => (method === "PUT" && (puts += 1) === 1 ? answer() : undefined),
  });
  await open(GENERAL);
  save(CENTRAL);

  expect((await page().findByRole("alert")).textContent).toBe(LOST);
  expect(shown()).toBe("Central Time");
  expect(button("Discard")).not.toBeNull();
  press("Save");
  await says(changed("Central Time"));
  expect(button("Save")).toBeNull();
  expect(page().queryByRole("alert")).toBeNull();
  expect(saves(sent)).toEqual([toMaple(CENTRAL), toMaple(CENTRAL)]);
});

test("another zone can be picked after a save that failed, and Discard still goes back", async () => {
  serve({ answer: (method) => (method === "PUT" ? lost() : undefined) });
  await open(GENERAL);
  save(CENTRAL);
  await page().findByRole("alert");
  choose(PACIFIC);
  expect(shown()).toBe("Pacific Time");
  press("Discard");
  expect(shown()).toBe("Eastern Time");
  expect(button("Save")).toBeNull();
});

test("picking the saved zone after a save that failed is the same as Discard", async () => {
  serve({ answer: (method) => (method === "PUT" ? lost() : undefined) });
  await open(GENERAL);
  save(CENTRAL);
  await page().findByRole("alert");
  choose(EASTERN);
  expect(shown()).toBe("Eastern Time");
  for (const name of ["Save", "Discard"]) expect(button(name)).toBeNull();
  expect(page().queryByRole("alert")).toBeNull();
});

test("leaving after a save that failed drops the zone picked", async () => {
  serve({ answer: (method) => (method === "PUT" ? lost() : undefined) });
  await open(GENERAL);
  save(CENTRAL);
  await page().findByRole("alert");
  await goTo("Appearance");
  await goTo("General");
  expect(shown()).toBe("Eastern Time");
  expect(button("Save")).toBeNull();
  expect(page().queryByRole("alert")).toBeNull();
});

const NOT_KNOWN =
  "The time zone is saved, but Duckets didn't say if it worked the figures out again.";

test("when only a later reading shows it was saved, Save and Discard go then", async () => {
  let readable = true;
  serve({
    answer: (method, path) => {
      if (method === "PUT") {
        readable = false;
        return lost();
      }
      if (!path.endsWith("/settings/household")) return undefined;
      if (!readable) return refused(403, "household_unavailable", "text");
      return Response.json({ time_zone: saved });
    },
  });
  let saved = EASTERN;
  await open(GENERAL);
  save(CENTRAL);
  expect((await page().findByRole("alert")).textContent).toBe(LOST);
  expect(shown()).toBe("Central Time");
  expect(button("Save")).not.toBeNull();

  readable = true;
  saved = CENTRAL;
  act(() => void window.dispatchEvent(new Event("visibilitychange"))); // back to this tab
  await waitFor(() => expect(page().getByRole("alert").textContent).toBe(NOT_KNOWN));
  expect(shown()).toBe("Central Time");
  for (const name of ["Save", "Discard"]) expect(button(name)).toBeNull();
  expect(button("Try again")).not.toBeNull();
});

const waits = () => zones().getAttribute("aria-disabled") === "true";

test("after a save the settings are read again, so a later change to the zone shows", async () => {
  let written = false;
  serve({
    answer: (method, path) => {
      if (method === "PUT") written = true;
      return method === "GET" && written && path.endsWith("/settings/household")
        ? Response.json({ time_zone: PACIFIC }) // someone else's
        : undefined;
    },
  });
  await open(GENERAL);
  save(CENTRAL);
  await says(changed("Central Time"));
  await waitFor(() => expect(shown()).toBe("Pacific Time"));
  expect(button("Save")).toBeNull();
});

test("a save doesn't wait for the settings to be read again, and is still saved if that fails", async () => {
  const slow = held();
  let written = false;
  let reads = 0;
  serve({
    answer: (method, path) => {
      if (method === "PUT") written = true;
      if (method !== "GET" || !written || !path.endsWith("/settings/household")) return undefined;
      reads += 1;
      return slow.answer;
    },
  });
  await open(GENERAL);
  save(CENTRAL);
  await says(changed("Central Time"));
  expect(reads).toBe(1);
  expect(waits()).toBe(false);

  slow.release(refused(403, "household_unavailable", "text"));
  await settle();
  expect(page().getByText(changed("Central Time"))).not.toBeNull();
  expect(shown()).toBe("Central Time");
  expect(page().queryByRole("alert")).toBeNull();
});

function serveHeld() {
  const slow = held();
  const made = serve({ answer: (method) => (method === "PUT" ? slow.answer : undefined) });
  return { ...made, ...slow };
}

test.each([
  ["saved", () => Response.json({ time_zone: CENTRAL, recalculated: true })],
  ["lost", lost],
])("after 15 seconds it says so and goes on waiting, until it's %s", async (how, answer) => {
  const { sent, release } = serveHeld();
  await open(GENERAL);
  await waitTooLong(() => save(CENTRAL));

  expect(page().getByText(NOT_YET).getAttribute("role")).toBe("status");
  expect(waits()).toBe(true);
  choose(PACIFIC);
  press("Save");
  press("Discard");
  expect(shown()).toBe("Central Time");

  release(answer());
  if (how === "saved") await says(changed("Central Time"));
  else expect((await page().findByRole("alert")).textContent).toBe(LOST);
  expect(page().queryByText(NOT_YET)).toBeNull();
  expect(waits()).toBe(false);
  expect(shown()).toBe("Central Time");
  expect(button("Save") !== null).toBe(how === "lost");
  expect(sent).toHaveLength(1);
});

test("leaving and coming back doesn't end the wait, and they hear how it went", async () => {
  const { sent, release } = serveHeld();
  await open(GENERAL);
  await waitTooLong(() => save(CENTRAL));
  await goTo("Appearance");
  await goTo("Household");
  await says(NOT_YET);
  expect(button("Add a member")!.getAttribute("aria-disabled")).toBe("true");
  await goTo("General");
  await says(NOT_YET);
  expect(waits()).toBe(true);
  expect(shown()).toBe("Central Time");

  release(Response.json({ time_zone: CENTRAL, recalculated: false }));
  expect((await page().findByRole("alert")).textContent).toBe(STALE);
  expect(waits()).toBe(false);
  expect(shown()).toBe("Central Time");
  expect(sent).toHaveLength(1);
});

test("coming back sooner says it's saving", async () => {
  serveHeld();
  await open(GENERAL);
  save(CENTRAL);
  await goTo("Appearance");
  await goTo("General");
  await says("Saving…");
  expect(waits()).toBe(true);
});

test("offline, a save isn't kept to be sent later", async () => {
  const { sent } = serve({ answer: (method) => (method === "PUT" ? lost() : undefined) });
  await open(GENERAL);
  act(() => onlineManager.setOnline(false));
  save(CENTRAL);
  expect((await page().findByRole("alert")).textContent).toBe(LOST);
  act(() => onlineManager.setOnline(true));
  await settle();
  expect(sent).toHaveLength(1);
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

  expect((await page().findByRole("alert")).textContent).toBe(NOT_KNOWN);
  expect(shown()).toBe("Central Time");
  for (const name of ["Save", "Discard"]) expect(button(name)).toBeNull();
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
