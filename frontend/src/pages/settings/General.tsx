import { useMutation, useQueryClient } from "@tanstack/react-query";
import { useRef, useState } from "react";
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
      const { recalculated, ...settings } = await answered(
        api
          .household(householdId)
          .send<HouseholdSettings & { recalculated: boolean }>("PUT", "/settings/household", {
            time_zone: zone,
          }),
      );
      await queryClient.cancelQueries({ queryKey: key });
      queryClient.setQueryData<HouseholdSettings>(key, (now) => ({ ...now, ...settings }));
      return recalculated ? null : NOT_WORKED_OUT;
    } catch (error) {
      const read = await answered(refetchAfterWrite(queryClient, key)).catch(() => false);
      const now = queryClient.getQueryData<HouseholdSettings>(key);
      if (noAnswer(error) && read && now?.time_zone === zone) return NOT_KNOWN;
      throw error;
    }
  };
}

function TimeZone({ saved }: { saved: string }) {
  const [picked, setPicked] = useState<string | null>(null); // and not saved
  const [figures, setFigures] = useState<string | null>(null); // since the last save that worked
  const listRef = useRef<HTMLDivElement>(null);
  const saving = useMutation({
    mutationFn: useSaveZone(),
    networkMode: "always",
    onSuccess: setFigures,
  });
  const waiting = saving.isPending;
  const shown = (waiting ? saving.variables : picked) ?? saved;

  // The button pressed goes, and the cursor with it.
  function press(zone: string | null) {
    if (waiting) return;
    listRef.current?.querySelector("select")?.focus();
    setPicked(null);
    if (zone) saving.mutate(zone);
  }

  const refusal = !saving.error
    ? null
    : noAnswer(saving.error)
      ? "Duckets didn't answer, so the time zone may not be saved."
      : serverWords(saving.error);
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
              if (!waiting) setPicked(event.target.value);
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
        text={
          waiting
            ? "Saving…"
            : saving.isSuccess && !figures
              ? `Time zone changed to ${zoneName(saving.variables)}.`
              : null
        }
      >
        {!waiting && figures ? (
          <Button size="small" onClick={() => press(saved)}>
            Try again
          </Button>
        ) : null}
      </Said>
    </>
  );
}
