import { useQuery, type UseQueryResult } from "@tanstack/react-query";
import { useEffect, useRef, useState } from "react";
import { flushSync } from "react-dom";
import { api, ApiError } from "../../api/client";
import { useAuth } from "../../auth/AuthGate";
import { needed } from "../../auth/ConfirmDialog";
import { authErrorMessage } from "../../auth/messages";
import { Tabs, useTab } from "../../components/ui/tabs";
import {
  adminDirectoryQueryKey,
  type AdminDirectoryUser,
  type Household,
  householdKey,
  householdPath,
  useAdminDirectory,
} from "../../households/HouseholdContext";
import { type HouseholdRole, type Person, roleName, roleWords } from "./access";
import { AdminsOnly, isTurnedAway, useTurnedAway } from "./AdminsOnly";
import { Said } from "./parts";
import { SignInCard, TabCards } from "./UserCards";
import {
  absoluteLink,
  AccountWindow,
  AskFirst,
  DeleteWindow,
  LinkBox,
  type OneTimeLink,
  PersonWindow,
  whatsLeft,
} from "./UserWindows";
import { useOpenHousehold } from "./useRole";
import { accessChanged, NotSent, userErrorMessage, useUserChange } from "./useUserChange";

const tabs = [
  { value: "household", label: "Household" },
  { value: "server", label: "Server" },
] as const;

const retry = (failures: number, error: Error) => !isTurnedAway(error) && failures < 1;

// Each holds who it opened with, whatever a list says since.
type Open =
  | { window: "person" | "remove" | "sign-out"; person: Person }
  | { window: "account" | "delete"; account: AdminDirectoryUser };

// The answers to a delete that say it can't have begun.
const nothingDeleted = ["not_allowed", "unknown_user", "cannot_delete_self", "household_busy"];

function deletedMessage(error: unknown, listCurrent: boolean): string {
  if (error instanceof ApiError && nothingDeleted.includes(error.code)) {
    return `${authErrorMessage(error)} Nothing was deleted.`;
  }
  return `Duckets couldn't finish deleting this account. It may have been removed from some households. ${
    listCurrent ? "The list below is current." : "The list couldn't be refreshed."
  }`;
}

const accountPath = ({ id }: AdminDirectoryUser) => `/api/admin/users/${encodeURIComponent(id)}`;

// Read, and not from before.
const isCurrent = (list: UseQueryResult) => list.isSuccess && list.fetchStatus === "idle";

export function Users() {
  const household = useOpenHousehold();
  return (
    <AdminsOnly>
      <UsersPage household={household} />
    </AdminsOnly>
  );
}

// With no household open there's only the server's side.
function UsersPage({ household }: { household?: Household }) {
  const { user } = useAuth();
  const [chosen, setTab] = useTab(["household", "server"], "household");
  const tab = household ? chosen : "server";
  const headingRef = useRef<HTMLHeadingElement>(null);
  const openTabRef = useRef<HTMLButtonElement>(null);
  const pressedRef = useRef<HTMLElement | null>(null); // where the cursor goes as a window closes
  const toTabRef = useRef(false);
  const [open, setOpen] = useState<Open | null>(null);
  const [link, setLink] = useState<OneTimeLink | null>(null); // nowhere else, and only while it's shown

  // All four lists are held here, not in a tab: a change shows on both, so both are read again.
  const id = household?.id ?? "";
  const access = `/api/households/${encodeURIComponent(id)}/access`;
  const keys = {
    people: householdKey(id, "access", "users"),
    invites: householdKey(id, "access", "invites"),
    accounts: adminDirectoryQueryKey,
    adminInvites: ["admin", "invites"],
    households: ["households"],
  };
  const inHousehold = { enabled: household !== undefined, retry };
  const people = useQuery({
    queryKey: keys.people,
    queryFn: () => api.get<{ users: Person[] }>(`${access}/users`),
    ...inHousehold,
  });
  const invites = useQuery({
    queryKey: keys.invites,
    queryFn: () => api.get(`${access}/invites`),
    ...inHousehold,
  });
  const accounts = useAdminDirectory();
  const adminInvites = useQuery({
    queryKey: keys.adminInvites,
    queryFn: () => api.get("/api/admin/invites"),
    retry,
  });
  const errors = [people, invites, accounts, adminInvites].map(({ error }) => error);
  const turnedAway = useTurnedAway(errors.find(isTurnedAway) ?? null);

  const changes = useUserChange(keys);
  const { busy, changing, said, failure, here, run, forget, setSaid, setFailure } = changes;

  // What a tab said goes on leaving it. What comes later for the other one waits there.
  useEffect(() => {
    if (toTabRef.current) openTabRef.current?.focus(); // the link that was pressed has gone
    toTabRef.current = false;
    return () => {
      setSaid((now) => (now?.tab === tab ? null : now));
      setFailure((now) => (now?.tab === tab ? null : now));
    };
  }, [tab, setSaid, setFailure]);

  const listed = people.data?.users ?? [];
  const isMe = (row: { id: string }) => row.id === user?.id;
  // The list decides, not what they were when they signed in.
  const canManage = listed.find(isMe)?.role === "admin";
  const peopleOff = changing || !isCurrent(people);

  // A window goes once a list that's current says it's about someone who has changed.
  // Not "Delete account?": that reads the list again itself, before it sends anything.
  const accountsOff = changing || !isCurrent(accounts);
  const directory = accounts.data?.users ?? [];
  let outdated = false;
  if (open && "person" in open) {
    const now = listed.find((each) => each.id === open.person.id);
    outdated =
      !peopleOff &&
      (!canManage || !now || (now.role === "admin") !== (open.person.role === "admin"));
  } else if (open?.window === "account") {
    const now = directory.find((each) => each.id === open.account.id);
    outdated = !accountsOff && now?.is_admin !== open.account.is_admin;
  }
  useEffect(() => {
    if (!outdated) return;
    setOpen(null);
    setFailure((now) => now ?? { tab, text: accessChanged });
  }, [outdated, tab, setFailure]);

  if (turnedAway || !user) return null;

  function openWindow(next: Open, pressed: HTMLElement) {
    forget();
    pressed.focus(); // Safari doesn't, and the cursor would be lost if this goes
    pressedRef.current = pressed;
    setOpen(next);
  }

  function close() {
    setOpen(null);
    forget();
  }

  // For what was pressed when it has gone, or may have. A cursor they've moved since stays put.
  function toHeading() {
    const at = document.activeElement;
    if (at === pressedRef.current || at === document.body) headingRef.current?.focus();
  }

  function savePerson(person: Person, role: HouseholdRole, until: string) {
    const { email, display_name: name } = person; // the email first: anyone can pick any name
    const from = roleName(person.role);
    let what = until
      ? needed`change ${email} (${name}) from ${from} to ${roleName(role)} until ${until}`
      : needed`change ${email} (${name}) from ${from} to ${roleName(role)}`;
    if (person.role === "viewer" && role === "viewer") {
      what = until
        ? needed`change the last day for ${email} (${name}) to ${until}`
        : needed`remove the last day for ${email} (${name})`;
    }
    const viewer_until = until || null;
    void run({
      name: person.id,
      tab: "household",
      what,
      send: (words) =>
        api.send(
          "PATCH",
          `${access}/users/${encodeURIComponent(person.id)}`,
          // What the window opened with. The server refuses if they've changed since.
          { was: { role: person.role, viewer_until: person.viewer_until }, role, viewer_until },
          words,
        ),
      said: `${name} is now ${role === "editor" ? "an" : "a"} ${roleWords({ role, viewer_until })}.`,
      done: close,
      failed: (error) => {
        // The window started from someone who has changed or gone.
        if (error instanceof ApiError && (error.code === "access_changed" || error.status === 404)) {
          setOpen(null);
        }
      },
    });
  }

  function removePerson(person: Person) {
    flushSync(() => setOpen(null)); // first, so the cursor is back on the pencil
    const { email, display_name: name } = person;
    void run({
      name: person.id,
      tab: "household",
      what: needed`remove ${email} (${name}) from ${household!.name}`,
      send: async (words) => {
        const { data, error, isSuccess } = await people.refetch({ cancelRefetch: true });
        if (!isSuccess) throw new NotSent("unread", { cause: error ?? "unread" });
        const now = data.users.find((each) => each.id === person.id);
        if (data.users.find(isMe)?.role !== "admin" || !now || now.role === "admin" || isMe(now)) {
          throw new NotSent("changed");
        }
        if (!here.current) return;
        await api.send(
          "DELETE",
          `${access}/users/${encodeURIComponent(person.id)}`,
          undefined,
          words,
        );
      },
      said: `Removed ${name}.`,
      after: (error, current) => {
        if (!error || !current("people")) toHeading();
      },
    });
  }

  function signOutEverywhere({ id: personId, display_name: name }: Person) {
    flushSync(() => setOpen(null));
    void run({
      name: personId,
      tab: "household",
      send: () =>
        api.send("DELETE", `${access}/users/${encodeURIComponent(personId)}/sessions`),
      said: `${name} is signed out everywhere.`,
    });
  }

  function changeAdmin(account: AdminDirectoryUser) {
    flushSync(() => setOpen(null));
    const { email, display_name: name } = account;
    const admin = !account.is_admin;
    void run({
      name: account.id,
      tab: "server",
      what: admin
        ? needed`make ${email} (${name}) an Admin, who can open every household on this server`
        : needed`stop ${email} (${name}) being an Admin`,
      send: (words) => api.send("PATCH", accountPath(account), { admin }, words),
      said: admin ? `${name} is now an Admin.` : `${name} is no longer an Admin. ${whatsLeft(account)}`,
    });
  }

  function makeResetLink(account: AdminDirectoryUser) {
    flushSync(() => setOpen(null));
    const { email, display_name: name } = account;
    void run({
      name: account.id,
      tab: "server",
      what: needed`make a link that resets sign-in for ${email} (${name})`,
      send: async (words) => {
        const path = `${accountPath(account)}/reset`;
        const made = await api.send<{ link: string }>("POST", path, undefined, words);
        return absoluteLink(made.link, "/reset/");
      },
      done: (url) =>
        setLink({
          title: "Reset link ready",
          label: "Reset link",
          email,
          works: "It works once and expires in 24 hours.",
          url,
        }),
      words: authErrorMessage, // trying again is safe: a new link ends the last one
    });
  }

  function deleteAccount(account: AdminDirectoryUser) {
    const { email, display_name: name } = account;
    void run({
      name: account.id,
      tab: "server",
      what: needed`delete the account for ${email} (${name})`,
      send: async (words) => {
        const { data, error, isSuccess } = await accounts.refetch({ cancelRefetch: true });
        if (!isSuccess) throw new NotSent("unread", { cause: error ?? "unread" });
        const now = data.users.find((each) => each.id === account.id);
        if (data.users.find(isMe)?.is_admin !== true || !now || isMe(now) || now.email !== email) {
          throw new NotSent("changed");
        }
        if (!here.current) return;
        await api.send("DELETE", accountPath(account), undefined, words);
      },
      said: `Deleted ${name}'s account.`,
      done: () => setOpen(null),
      failed: (error) => {
        // It stays open, with what's typed, only if the list couldn't be read before it.
        if (!(error instanceof NotSent && error.cause)) setOpen(null);
      },
      words: (error) => (error instanceof NotSent ? userErrorMessage(error) : null),
      after: (error, current) => {
        if (error) {
          setFailure({ tab: "server", text: deletedMessage(error, current("accounts")) });
        }
        if (!error || !current("accounts")) toHeading();
      },
    });
  }

  const server = (
    <TabCards
      about="Everyone who can sign in to this server, in any household."
      headingRef={headingRef}
    >
      <SignInCard
        busy={busy}
        headingRef={headingRef}
        list={accounts}
        off={accountsOff}
        quiet={open?.window === "delete" && failure !== null}
        rows={directory.map((account) => ({
          id: account.id,
          name: account.display_name,
          email: account.email,
          isAdmin: account.is_admin,
          line: account.is_admin
            ? "Every household"
            : account.households.join(", ") || "No households",
          onEdit: isMe(account)
            ? undefined
            : (pencil) => openWindow({ window: "account", account }, pencil),
        }))}
      />
    </TabCards>
  );

  const windowProps = { returnFocusRef: pressedRef, onClose: close };
  return (
    <>
      <h2 className="mb-0.5 text-heading font-semibold">Users</h2>
      {household ? (
        <Tabs name="Users" open={tab} openTabRef={openTabRef} tabs={tabs} onOpen={setTab}>
          {tab === "household" ? (
            <TabCards
              about={`Who can sign in to ${household.name}, and what they can do. Admins can open every household.`}
              headingRef={headingRef}
            >
              <SignInCard
                busy={busy}
                headingRef={headingRef}
                list={people}
                off={peopleOff}
                rows={listed.map((person) => ({
                  id: person.id,
                  name: person.display_name,
                  email: person.email,
                  line: roleWords(person),
                  onEdit:
                    canManage && !isMe(person)
                      ? (pencil) => openWindow({ window: "person", person }, pencil)
                      : undefined,
                }))}
              />
            </TabCards>
          ) : (
            server
          )}
        </Tabs>
      ) : (
        server
      )}
      <Said
        errors={failure?.tab === tab && !open ? [failure.text] : []}
        text={said?.tab === tab ? said.text : null}
      />
      {open?.window === "person" ? (
        <PersonWindow
          {...windowProps}
          changes={changes}
          off={peopleOff}
          person={open.person}
          serverTab={householdPath(id, "/settings/people?tab=server")}
          onRemove={() => setOpen({ ...open, window: "remove" })}
          onSave={(role, until) => savePerson(open.person, role, until)}
          onServerTab={() => {
            toTabRef.current = true;
            close();
          }}
          onSignOut={() => setOpen({ ...open, window: "sign-out" })}
        />
      ) : null}
      {open?.window === "remove" ? (
        <AskFirst
          {...windowProps}
          answer="Remove"
          email={open.person.email}
          title={`Remove ${open.person.display_name}?`}
          onAnswer={() => removePerson(open.person)}
        >
          They won't be able to open {household?.name}. You can invite them again.
        </AskFirst>
      ) : null}
      {open?.window === "sign-out" ? (
        <AskFirst
          {...windowProps}
          answer="Sign out"
          email={open.person.email}
          title={`Sign out ${open.person.display_name} everywhere?`}
          onAnswer={() => signOutEverywhere(open.person)}
        >
          They have to sign in again on every device.
        </AskFirst>
      ) : null}
      {open?.window === "account" ? (
        <AccountWindow
          {...windowProps}
          account={open.account}
          changes={changes}
          off={accountsOff}
          onAdmin={() => changeAdmin(open.account)}
          onDelete={() => setOpen({ ...open, window: "delete" })}
          onReset={() => makeResetLink(open.account)}
        />
      ) : null}
      {open?.window === "delete" ? (
        <DeleteWindow
          {...windowProps}
          account={open.account}
          changes={changes}
          onDelete={() => deleteAccount(open.account)}
        />
      ) : null}
      {link ? (
        <LinkBox link={link} returnFocusRef={pressedRef} onClose={() => setLink(null)} />
      ) : null}
    </>
  );
}
