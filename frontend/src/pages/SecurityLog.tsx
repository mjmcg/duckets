import { useInfiniteQuery } from "@tanstack/react-query";
import { useEffect } from "react";
import { api, ApiError, pageNavigation } from "../api/client";
import { authErrorMessage } from "../auth/messages";
import { Button } from "../components/ui/button";
import { ErrorMessage } from "../components/ui/field";
import { householdKey, householdPath, useHouseholdId } from "../households/HouseholdContext";
import { formatDateTime } from "../lib/format";
import { accessDenied, roleName } from "./PeopleAccess";

// A household's events carry names, the install's carry emails, an address and an outcome.
type SecurityEvent = {
  id: number;
  at: string;
  actor_kind: "user" | "maintenance";
  actor_id: string | null;
  actor_name?: string | null;
  actor_email?: string | null;
  device: string | null;
  address?: string | null;
  action: string;
  outcome?: "ok" | "refused";
  subject_id: string | null;
  subject_name?: string | null;
  subject_email?: string | null;
  detail: string | null;
};

type LogPage = { events: SecurityEvent[]; next: number | null };

type Sentence = (who: string, whom: string, event: SecurityEvent) => string;

// Keyed by the action, then ":" and the detail when it says which kind.
const householdSentences = new Map<string, Sentence>([
  ["household_created", (who) => `${who} created this household.`],
  ["invite_removed", (who) => `${who} removed an invite.`],
  ...(["editor", "viewer"] as const).flatMap((role): [string, Sentence][] => [
    [`invite_created:${role}`, (who) => `${who} created an invite. Role: ${roleName(role)}.`],
    [`invite_accepted:${role}`, (who) => `${who} accepted an invite. Role: ${roleName(role)}.`],
    [`role_changed:${role}`, (who, whom) => `${who} set ${whom}'s role to ${roleName(role)}.`],
  ]),
  ["role_changed:viewer_until", (who, whom) => `${who} changed when ${whom}'s access ends.`],
  ["user_removed", (who, whom) => `${who} removed ${whom}.`],
  ["setting_changed:quicken_file_set", (who) => `${who} set the Quicken file.`],
  ["setting_changed:quicken_file_cleared", (who) => `${who} cleared the Quicken file.`],
  ["setting_changed:price_key_set", (who) => `${who} set the price key.`],
  ["setting_changed:price_key_cleared", (who) => `${who} cleared the price key.`],
  ["command_run", (_who, _whom, { detail }) => `A command on the server ran: ${detail}.`],
  ["quicken_sync_started", (who) => `${who} started a Quicken sync.`],
  ["quicken_sync_started:automatic", () => "Duckets started a Quicken sync by itself."],
]);

const self = ({ actor_id, subject_id }: SecurityEvent) => actor_id === subject_id;

// A refused event only matches a "refused" key, so it can't read as a success.
const installSentences = new Map<string, Sentence>([
  ["signed_in:password", (who) => `${who} signed in with a password.`],
  ["signed_in:passkey", (who) => `${who} signed in with a passkey.`],
  ["signed_in:code", (who) => `${who} signed in with a password and code.`],
  ["signed_in:invite", (who) => `${who} signed in with an invite.`],
  [
    "signed_in:reset",
    (who) =>
      `${who} signed in with a reset link. It replaced how they sign in, removed any authenticator codes and signed out their other devices.`,
  ],
  ["signed_in:setup", (who) => `${who} set up Duckets.`],
  ["refused signed_in:password", (who) => `Sign-in refused for ${who}: password.`],
  [
    "refused signed_in:passkey",
    (who, _whom, { actor_id }) =>
      actor_id === null
        ? "A passkey sign-in was refused."
        : `Sign-in refused for ${who}: passkey.`,
  ],
  ["refused signed_in:code", (who) => `Sign-in refused for ${who}: authenticator code.`],
  [
    "refused signed_in:code_needed",
    (who) => `The password for ${who} was right; the authenticator code was still needed.`,
  ],
  [
    "refused confirm:password",
    (who) => `A password check was refused for ${who}, who was signed in.`,
  ],
  [
    "refused confirm:passkey",
    (who) => `A passkey check was refused for ${who}, who was signed in.`,
  ],
  ["signed_out", (who) => `${who} signed out.`],
  [
    "session_ended",
    (who, whom, event) =>
      self(event)
        ? `${who} signed out another of their own devices.`
        : `${who} signed out one of ${whom}'s devices.`,
  ],
  [
    "signed_out_everywhere",
    (who, whom, event) => `${who} signed out ${self(event) ? "themselves" : whom} everywhere.`,
  ],
  ["password_set", (who) => `${who} set a password.`],
  ["password_removed", (who) => `${who} removed their password.`],
  ["passkey_added", (who) => `${who} added a passkey.`],
  ["passkey_removed", (who) => `${who} removed a passkey.`],
  ["code_turned_on", (who) => `${who} turned authenticator codes on.`],
  ["code_turned_off", (who) => `${who} turned authenticator codes off.`],
  ["admin_invite_created", (who, whom) => `${who} invited ${whom} to be an Admin.`],
  ["admin_invite_removed", (who, whom) => `${who} removed the Admin invite for ${whom}.`],
  ["admin_added", (who, whom) => `${who} made ${whom} an Admin.`],
  ["admin_added:invite", (who) => `${who} became an Admin by invite.`],
  ["admin_removed", (who, whom) => `${who} stopped ${whom} being an Admin.`],
  ["reset_link_created", (who, whom) => `${who} made a reset link for ${whom}.`],
  ["account_deleted", (who, whom) => `${who} deleted ${whom}'s account.`],
  [
    "household_removed",
    (who, _whom, { detail }) => `${who} removed household ${detail} from the list.`,
  ],
]);

// Their detail is a value to show or hide, not a kind of the action.
const detailIsValue = new Set(["command_run", "household_removed", "session_ended"]);

function describe(
  event: SecurityEvent,
  sentences: Map<string, Sentence>,
  unnamed: string,
): string {
  const who =
    event.actor_kind === "maintenance"
      ? "A command on the server"
      : (event.actor_name ?? event.actor_email ?? unnamed);
  const whom = event.subject_name ?? event.subject_email ?? "someone";
  const { action, detail } = event;
  const refused = event.outcome === "refused";
  const kind = detail === null || detailIsValue.has(action) ? action : `${action}:${detail}`;
  const sentence = sentences.get(refused ? `refused ${kind}` : kind);
  if (sentence) return sentence(who, whom, event);
  return [
    `${who}: ${action.replaceAll("_", " ")}`,
    // A session's ID is never shown.
    detail === null || action === "session_ended" ? null : `(${detail})`,
    refused ? "(refused)" : null,
  ]
    .filter(Boolean)
    .join(" ");
}

type Props = {
  heading: string;
  subtitle: string;
  address: string;
  queryKey: readonly unknown[];
  sentences: Map<string, Sentence>;
  unnamed: string;
  // Where to send someone the error says may not read this log.
  awayTo: (error: unknown) => string | undefined;
};

function SecurityLog({
  heading,
  subtitle,
  address,
  queryKey,
  sentences,
  unnamed,
  awayTo,
}: Props) {
  const log = useInfiniteQuery({
    queryKey,
    queryFn: ({ pageParam }) =>
      api.get<LogPage>(pageParam === null ? address : `${address}?before=${pageParam}`),
    initialPageParam: null as number | null,
    getNextPageParam: (page) => page.next,
    retry: (failureCount, error) => awayTo(error) === undefined && failureCount < 1,
  });
  const destination = awayTo(log.error);

  useEffect(() => {
    if (destination !== undefined) pageNavigation.load(destination);
  }, [destination]);

  if (destination !== undefined) return null;

  const events = log.data?.pages.flatMap((page) => page.events) ?? [];

  return (
    <div className="mx-auto w-full max-w-4xl space-y-6">
      <div>
        <h1 className="text-headline font-semibold tracking-tight">{heading}</h1>
        <p className="mt-2 text-small text-ink-muted">{subtitle}</p>
      </div>
      {log.isPending ? <p className="text-small text-ink-muted">Loading…</p> : null}
      {log.isSuccess && events.length === 0 ? <p>Nothing recorded yet.</p> : null}
      {events.length > 0 ? (
        <ul className="divide-y divide-line rounded-card border border-line bg-card">
          {events.map((event) => (
            <li key={event.id} className="break-words p-4">
              <p>{describe(event, sentences, unnamed)}</p>
              <p className="mt-1 text-small text-ink-muted">
                {[formatDateTime(event.at), event.device, event.address]
                  .filter(Boolean)
                  .join(" · ")}
              </p>
            </li>
          ))}
        </ul>
      ) : null}
      {log.isError ? (
        <div className="space-y-2">
          <ErrorMessage>{authErrorMessage(log.error)}</ErrorMessage>
          <Button
            disabled={log.isFetching}
            working={log.isFetching}
            onClick={() =>
              void (log.isFetchNextPageError
                ? log.fetchNextPage({ cancelRefetch: false })
                : log.refetch({ cancelRefetch: false }))
            }
          >
            {log.isFetching ? "Trying again…" : "Try again"}
          </Button>
        </div>
      ) : null}
      {log.hasNextPage ? (
        <Button
          disabled={log.isFetching}
          working={log.isFetchingNextPage}
          // A second click joins the request already running; here and in "Try again".
          onClick={() => void log.fetchNextPage({ cancelRefetch: false })}
        >
          Show more
        </Button>
      ) : null}
    </div>
  );
}

export function HouseholdLog() {
  const householdId = useHouseholdId();
  return (
    <SecurityLog
      heading="Security log"
      subtitle="Who changed what in this household. Sign-ins are in the Admin's log."
      address={`/api/households/${encodeURIComponent(householdId)}/security-log`}
      queryKey={householdKey(householdId, "security-log")}
      sentences={householdSentences}
      unnamed="Someone"
      awayTo={(error) => {
        if (!accessDenied(error)) return undefined;
        return (error as ApiError).status === 404 ? "/" : householdPath(householdId);
      }}
    />
  );
}

export function InstallLog() {
  return (
    <SecurityLog
      heading="Sign-in log"
      subtitle="Sign-ins, and changes to accounts and Admins."
      address="/api/admin/security-log"
      queryKey={["admin", "security-log"]}
      sentences={installSentences}
      unnamed="an unknown email"
      awayTo={(error) =>
        error instanceof ApiError && error.status === 403 && error.code === "not_allowed"
          ? "/me/security"
          : undefined
      }
    />
  );
}
