import { useQueryClient } from "@tanstack/react-query";
import { useEffect, useRef, useState } from "react";
import { api } from "../../api/client";
import { Button } from "../../components/ui/button";
import { ListField } from "../../components/ui/field";
import { refetchAfterWrite, useHouseholdId } from "../../households/HouseholdContext";
import { answered, noAnswer, serverWords } from "./answers";
import { Card, PageHeading, Said, Unread } from "./parts";
import { type HouseholdSettings, settingsKey, useHouseholdSettings } from "./useHouseholdSettings";
import { useOpenHousehold, useRole } from "./useRole";

const usZones = new Map([
  ["America/New_York", "Eastern Time"],
  ["America/Chicago", "Central Time"],
  ["America/Denver", "Mountain Time"],
  ["America/Phoenix", "Arizona"],
  ["America/Los_Angeles", "Pacific Time"],
  ["America/Anchorage", "Alaska"],
  ["Pacific/Honolulu", "Hawaii"],
]);

function zoneName(zone: string): string {
  const place = zone.split("/").slice(1).join(", ").replace(/_/g, " ");
  return usZones.get(zone) ?? (place || zone);
}

// `also` are zones to list whether the browser knows them or not.
function zonesByArea(also: string[]): [string, string[]][] {
  const areas = new Map([["United States", [...usZones.keys()]]]);
  for (const zone of [...new Set([...Intl.supportedValuesOf("timeZone"), ...also])].sort()) {
    if (usZones.has(zone)) continue;
    const area = zone.includes("/") ? zone.split("/")[0] : "Other";
    areas.set(area, [...(areas.get(area) ?? []), zone]);
  }
  return [...areas];
}

type Choice = { zone: string; before: string }; // `before` is what Undo puts back

// How the last save went. `figures` is what's wrong with them, null for nothing, and left out when a
// save didn't get as far.
type Outcome = { done: Choice | null; refusal: string | null; figures?: string | null };

// A household's saves going on: one request, and the last choice made since. Not in the page, so
// it's sent though they leave, and is still the only queue when they come back.
type Queue = { latest: Choice; waiting: boolean; ended: Promise<Outcome> };
const queues = new Map<string, Queue>();

const NOT_WORKED_OUT =
  "The time zone is saved, but Duckets couldn't work the figures out again.";
const NOT_KNOWN =
  "The time zone is saved, but Duckets didn't say if it worked the figures out again.";

export function General() {
  const household = useOpenHousehold();
  const role = useRole();
  const settings = useHouseholdSettings();
  return (
    <>
      <PageHeading title="General">For everyone in {household?.name}.</PageHeading>
      {!settings.data ? (
        <Unread query={settings} what="this household's settings" />
      ) : role === "admin" ? (
        <TimeZone saved={settings.data.time_zone} />
      ) : (
        <Card className="flex flex-wrap items-center justify-between gap-x-5 gap-y-1.5">
          <div className="min-w-0 flex-[1_1_12.5rem]">
            <h3 className="font-semibold">Time zone</h3>
            <p className="text-small text-ink-muted">
              Decides when a new day starts for balances and prices.
            </p>
            {role === "editor" ? (
              <p className="text-small text-ink-muted">Only an Admin can change this.</p>
            ) : null}
          </div>
          <p className="font-semibold wrap-anywhere">{zoneName(settings.data.time_zone)}</p>
        </Card>
      )}
    </>
  );
}

function TimeZone({ saved }: { saved: string }) {
  const householdId = useHouseholdId();
  const queryClient = useQueryClient();
  const [chosen, setChosen] = useState<string | null>(null); // until the server has answered
  const [{ done, refusal, figures }, setOutcome] = useState<Outcome>({ done: null, refusal: null });
  const listRef = useRef<HTMLDivElement>(null);

  async function send(queue: Queue): Promise<Outcome> {
    const { zone, before } = queue.latest;
    try {
      const { recalculated, ...settings } = await answered(
        api
          .household(householdId)
          .send<HouseholdSettings & { recalculated: boolean }>("PUT", "/settings/household", {
            time_zone: zone,
          }),
      );
      await queryClient.cancelQueries({ queryKey: settingsKey(householdId) });
      queryClient.setQueryData<HouseholdSettings>(settingsKey(householdId), (now) => ({
        ...now,
        ...settings,
      }));
      return recalculated
        ? { done: { zone, before }, refusal: null, figures: null }
        : { done: null, refusal: null, figures: NOT_WORKED_OUT };
    } catch (error) {
      const failed = { done: null, refusal: serverWords(error) };
      if (queue.waiting) return failed; // the newer one says how it went
      const key = settingsKey(householdId);
      const read = await answered(refetchAfterWrite(queryClient, key)).catch(() => false);
      if (!noAnswer(error)) return failed;
      if (read && queryClient.getQueryData<HouseholdSettings>(key)?.time_zone === zone) {
        return { done: null, refusal: null, figures: NOT_KNOWN };
      }
      return {
        done: null,
        refusal: "Duckets didn't answer, so the time zone may not be saved.",
      };
    }
  }

  async function run(queue: Queue): Promise<Outcome> {
    let outcome: Outcome = { done: null, refusal: null };
    do {
      queue.waiting = false;
      outcome = { ...outcome, ...(await send(queue)) };
    } while (queue.waiting);
    queues.delete(householdId);
    return outcome;
  }

  async function follow({ latest, ended }: Queue) {
    setChosen(latest.zone);
    const outcome = await ended;
    setOutcome((before) => ({ ...before, ...outcome }));
    setChosen(null);
  }

  function choose(choice: Choice) {
    let queue = queues.get(householdId);
    if (queue) {
      queue.latest = choice;
      queue.waiting = true;
    } else {
      queue = { latest: choice, waiting: false } as Queue;
      queue.ended = run(queue);
      queues.set(householdId, queue);
    }
    void follow(queue);
  }

  useEffect(() => {
    const queue = queues.get(householdId);
    if (queue) void follow(queue);
  }, []);

  // The button pressed goes, and the cursor with it.
  function press(choice: Choice) {
    listRef.current?.querySelector("select")?.focus();
    choose(choice);
  }

  return (
    <>
      <Card>
        <div className="max-w-sm" ref={listRef}>
          <ListField
            help="Decides when a new day starts for balances and prices."
            id="time-zone"
            label="Time zone"
            value={chosen ?? saved}
            onChange={(event) => choose({ zone: event.target.value, before: saved })}
          >
            {zonesByArea([saved, chosen ?? saved]).map(([area, zones]) => (
              <optgroup key={area} label={area}>
                {zones.map((zone) => (
                  <option key={zone} value={zone}>
                    {zoneName(zone)}
                  </option>
                ))}
              </optgroup>
            ))}
          </ListField>
        </div>
      </Card>
      <Said
        errors={chosen ? [] : [refusal, figures].filter((words) => typeof words === "string")}
        text={chosen ? "Saving…" : done ? `Time zone changed to ${zoneName(done.zone)}.` : null}
      >
        {chosen ? null : figures ? (
          <Button size="small" onClick={() => press({ zone: saved, before: saved })}>
            Try again
          </Button>
        ) : done && done.before !== done.zone ? (
          <Button
            kind="quiet"
            size="small"
            onClick={() => press({ zone: done.before, before: done.zone })}
          >
            Undo
          </Button>
        ) : null}
      </Said>
    </>
  );
}
