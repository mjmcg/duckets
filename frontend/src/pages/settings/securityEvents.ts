import { roleName } from "../PeopleAccess";

// A household's events carry names, the server's carry emails, an address and an outcome.
export type SecurityEvent = {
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

type Sentence = (who: string, whom: string, event: SecurityEvent) => string;
export type Sentences = Map<string, Sentence>;

// Keyed by the action, then ":" and the detail when it says which kind.
export const householdSentences: Sentences = new Map<string, Sentence>([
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
export const serverSentences: Sentences = new Map<string, Sentence>([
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

export function describe(event: SecurityEvent, sentences: Sentences, unnamed: string): string {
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
