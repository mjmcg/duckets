import { useId, useState } from "react";
import { Button } from "../../components/ui/button";
import { Card, PageHeading, Unread } from "./parts";
import { useHouseholdSettings } from "./useHouseholdSettings";
import { useOpenHousehold, useRole } from "./useRole";

type Step = { words: string; options: string }; // what a command is for, and what it's run with

export function DataSources() {
  const household = useOpenHousehold();
  const role = useRole();
  const settings = useHouseholdSettings();
  const isSet = settings.data?.quicken_path_set;
  return (
    <>
      <PageHeading title="Data sources">Where {household?.name} gets its accounts.</PageHeading>
      {settings.data ? (
        <Connection
          isSet={isSet === true}
          name="Quicken"
          state={isSet ? "File set" : "No file set"}
          steps={[
            {
              words:
                "On the computer Duckets runs on, run this with your own file in the quotes:",
              options: '--quicken-file "/Users/you/Documents/Finances.quicken"',
            },
            ...(isSet ? [{ words: "To stop using Quicken:", options: "--no-quicken-file" }] : []),
          ]}
        >
          {isSet
            ? `Duckets reads a copy and never changes your Quicken file.${
                role === "viewer" ? "" : " To read it now, use Sync in the top bar."
              }`
            : "Once a file is set, Quicken shows up in Sync. Duckets reads a copy and never changes your Quicken file."}
        </Connection>
      ) : (
        <Unread query={settings} what="this household's settings" />
      )}
    </>
  );
}

export function MarketData() {
  const household = useOpenHousehold();
  const settings = useHouseholdSettings();
  const isSet = settings.data?.finnhub_api_key_set;
  return (
    <>
      <PageHeading title="Market data">Where {household?.name} gets its prices.</PageHeading>
      {settings.data ? (
        <Connection
          isSet={isSet === true}
          name="Prices"
          state={isSet ? "Finnhub key set" : "No Finnhub key"}
          steps={[
            {
              words:
                "On the computer Duckets runs on, run this. It asks for the key and doesn't show it as you type.",
              options: "--price-key-stdin",
            },
            ...(isSet ? [{ words: "To remove the key:", options: "--no-price-key" }] : []),
          ]}
        >
          Prices come from Yahoo Finance. A Finnhub key is optional and adds a second source. Duckets
          sends them ticker symbols, never names or amounts.
        </Connection>
      ) : (
        <Unread query={settings} what="this household's settings" />
      )}
    </>
  );
}

function Connection({
  name,
  state,
  isSet,
  steps,
  children,
}: {
  name: string;
  state: string;
  isSet: boolean;
  steps: Step[];
  children: string;
}) {
  const household = useOpenHousehold();
  const role = useRole();
  const stepsId = useId();
  const [open, setOpen] = useState(false);
  return (
    <Card>
      <div className="flex min-h-9 flex-wrap items-center justify-between gap-x-3 gap-y-1">
        <h3 className="text-title font-bold">{name}</h3>
        <p className="font-semibold">{state}</p>
      </div>
      <p className="text-pretty text-ink-muted">{children}</p>
      {role === "editor" ? (
        <p className="mt-1 text-small text-ink-muted">Only an Admin can change this.</p>
      ) : null}
      {role === "admin" && household ? (
        <>
          <Button
            aria-controls={stepsId}
            aria-expanded={open}
            className="mt-1.5 -ml-2.5"
            kind="quiet"
            size="small"
            onClick={() => setOpen(!open)}
          >
            {isSet ? "How to change it" : "How to set it up"}
          </Button>
          <div className="mt-1 space-y-2 text-small" hidden={!open} id={stepsId}>
            {open ? (
              <>
                <p className="font-semibold">
                  Stop Duckets before you run this, then start it again.
                </p>
                {steps.map(({ words, options }) => (
                  <div key={options}>
                    <p>{words}</p>
                    {/* The ID is the server's own, not the address's. */}
                    <Command text={`duckets households set ${household.id} ${options}`} />
                  </div>
                ))}
              </>
            ) : null}
          </div>
        </>
      ) : null}
    </Card>
  );
}

function Command({ text }: { text: string }) {
  const [said, setSaid] = useState<string | null>(null);

  async function copy() {
    setSaid(null);
    try {
      await navigator.clipboard.writeText(text);
      setSaid("Copied");
    } catch {
      setSaid("Couldn't copy. Select the command and copy it.");
    }
  }

  return (
    <div className="mt-1.5 mb-3">
      <div className="flex items-center gap-2 max-tablet:flex-col max-tablet:items-stretch">
        <code
          className="min-w-0 flex-1 rounded-control bg-sunk px-2.5 py-2 font-mono text-label wrap-anywhere select-all"
          tabIndex={0}
        >
          {text}
        </code>
        <Button
          aria-label="Copy this command"
          className="shrink-0"
          size="small"
          onClick={() => void copy()}
        >
          Copy
        </Button>
      </div>
      {/* Always here, so what it says is read out. */}
      <p className="mt-1 text-small tablet:text-right" role="status">
        {said}
      </p>
    </div>
  );
}
