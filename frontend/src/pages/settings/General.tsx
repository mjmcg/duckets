import { useQueryClient } from "@tanstack/react-query";
import { useRef, useState } from "react";
import { api } from "../../api/client";
import { Button } from "../../components/ui/button";
import { ListField } from "../../components/ui/field";
import { refetchAfterWrite, useHouseholdId } from "../../households/HouseholdContext";
import { noAnswer, NOT_YET, serverWords, useSaves } from "./answers";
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

// Saves a zone, and answers with what's wrong with the figures, or null. When no answer comes the
// settings are read again, and decide: it throws only if the zone isn't there.
function useSaveZone() {
  const householdId = useHouseholdId();
  const queryClient = useQueryClient();
  const key = settingsKey(householdId);

  return async (zone: string): Promise<string | null> => {
    try {
      const { recalculated, ...settings } = await api
        .household(householdId)
        .send<HouseholdSettings & { recalculated: boolean }>("PUT", "/settings/household", {
          time_zone: zone,
        });
      await queryClient.cancelQueries({ queryKey: key });
      queryClient.setQueryData<HouseholdSettings>(key, (now) => now && { ...now, ...settings });
      // Someone else may have changed it before a slow answer came. The save doesn't wait for this.
      void queryClient.invalidateQueries({ queryKey: key });
      return recalculated ? null : NOT_WORKED_OUT;
    } catch (error) {
      const read = await refetchAfterWrite(queryClient, key).catch(() => false);
      const now = queryClient.getQueryData<HouseholdSettings>(key);
      if (noAnswer(error) && read && now?.time_zone === zone) return NOT_KNOWN;
      throw error;
    }
  };
}

function TimeZone({ saved }: { saved: string }) {
  const [picked, setPicked] = useState<string | null>(null); // and not saved
  const [discarded, setDiscarded] = useState<number>(); // the last save when Discard was pressed
  const listRef = useRef<HTMLDivElement>(null);
  const { saves, waiting, late, start } = useSaves("time zone", useSaveZone());
  const last = saves.at(-1);
  // One that failed with no answer worked after all if a later reading has its zone.
  const worked = saves
    .filter(({ status, error, variables }) =>
      status === "error" ? noAnswer(error) && variables === saved : status === "success",
    )
    .at(-1);
  // Since the last save that worked: one refused after it changes nothing about them.
  const figures = worked?.error ? NOT_KNOWN : (worked?.data ?? null);
  const failed = last?.error && last !== worked && last.id !== discarded ? last : null;
  const shown =
    (last?.status === "pending" ? last.variables : (picked ?? failed?.variables)) ?? saved;

  // The button pressed goes, and the cursor with it.
  function press(zone: string | null) {
    if (waiting) return;
    listRef.current?.querySelector("select")?.focus();
    setPicked(null);
    if (zone) start(zone);
    else setDiscarded(last?.id);
  }

  const refusal = !failed
    ? null
    : noAnswer(failed.error)
      ? "Duckets didn't answer, so the time zone may not be saved."
      : serverWords(failed.error);
  let said: string | null = null;
  if (waiting) said = late ? NOT_YET : "Saving…";
  else if (last?.status === "success" && !figures) {
    said = `Time zone changed to ${zoneName(last.variables!)}.`;
  }
  return (
    <>
      <Card>
        <div className="max-w-sm" ref={listRef}>
          <ListField
            aria-disabled={waiting}
            help="Decides when a new day starts for balances and prices."
            id="time-zone"
            label="Time zone"
            value={shown}
            onChange={(event) => {
              if (waiting) return;
              const zone = event.target.value;
              setPicked(zone === saved ? null : zone);
              if (zone === saved) setDiscarded(last?.id); // or one that failed would come back
            }}
          >
            {zonesByArea([saved, shown]).map(([area, zones]) => (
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
        {shown !== saved ? (
          <div className="mt-3 flex flex-wrap items-center gap-2">
            <Button
              aria-disabled={waiting}
              kind="main"
              working={waiting}
              onClick={() => press(shown)}
            >
              Save
            </Button>
            <Button aria-disabled={waiting} onClick={() => press(null)}>
              Discard
            </Button>
          </div>
        ) : null}
      </Card>
      <Said
        errors={waiting ? [] : [refusal, figures].filter((words) => words !== null)}
        text={said}
      >
        {!waiting && figures && shown === saved ? (
          <Button size="small" onClick={() => press(saved)}>
            Try again
          </Button>
        ) : null}
      </Said>
    </>
  );
}
