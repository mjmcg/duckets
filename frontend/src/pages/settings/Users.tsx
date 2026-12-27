import { useQuery, type UseQueryResult } from "@tanstack/react-query";
import { useEffect, useRef, useState } from "react";
import { flushSync } from "react-dom";
import { api, ApiError } from "../../api/client";
import { useAuth } from "../../auth/AuthGate";
import { needed } from "../../auth/ConfirmDialog";
import { Tabs, useTab } from "../../components/ui/tabs";
import {
  adminDirectoryQueryKey,
  type Household,
  householdKey,
  householdPath,
  useAdminDirectory,
} from "../../households/HouseholdContext";
import { type HouseholdRole, type Person, roleName, roleWords } from "./access";
import { AdminsOnly, isTurnedAway, useTurnedAway } from "./AdminsOnly";
import { Said } from "./parts";
import { SignInCard, TabCards } from "./UserCards";
import { AskFirst, PersonWindow } from "./UserWindows";
import { useOpenHousehold } from "./useRole";
import { accessChanged, NotSent, useUserChange } from "./useUserChange";

const tabs = [
  { value: "household", label: "Household" },
  { value: "server", label: "Server" },
] as const;

const retry = (failures: number, error: Error) => !isTurnedAway(error) && failures < 1;

type Open = { window: "person" | "remove" | "sign-out"; person: Person };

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
  const target = listed.find((each) => each.id === open?.person.id);
  const outdated =
    open !== null &&
    !peopleOff &&
    (!canManage || !target || (target.role === "admin") !== (open.person.role === "admin"));
  useEffect(() => {
    if (!outdated) return;
    setOpen(null);
    setFailure((now) => now ?? { tab: "household", text: accessChanged });
  }, [outdated, setFailure]);

  if (turnedAway || !user) return null;

  function openWindow(next: Open, pressed: HTMLElement) {
    forget();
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

  const server = (
    <TabCards
      about="Everyone who can sign in to this server, in any household."
      headingRef={headingRef}
    >
      <SignInCard
        headingRef={headingRef}
        list={accounts}
        rows={(accounts.data?.users ?? []).map((account) => ({
          id: account.id,
          name: account.display_name,
          email: account.email,
          isAdmin: account.is_admin,
          line: account.is_admin
            ? "Every household"
            : account.households.join(", ") || "No households",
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
    </>
  );
}
