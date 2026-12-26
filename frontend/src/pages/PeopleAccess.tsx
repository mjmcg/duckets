import { useQuery, useQueryClient } from "@tanstack/react-query";
import { useEffect, useRef, useState, type FormEvent } from "react";
import { Link } from "react-router";
import { useAuth } from "../auth/AuthGate";
import { confirmAction, needed } from "../auth/ConfirmDialog";
import { authErrorMessage } from "../auth/messages";
import { api, ApiError, pageNavigation } from "../api/client";
import { Button, linkClasses } from "../components/ui/button";
import { ErrorMessage, ListField, TextField } from "../components/ui/field";
import {
  householdPath,
  refetchAfterWrite,
  useHouseholdId,
  type Household,
} from "../households/HouseholdContext";
import { OneTimeDialog } from "./AdminUsers";

type HouseholdRole = "editor" | "viewer";

type Person = {
  id: string;
  email: string;
  display_name: string;
  role: "admin" | HouseholdRole;
  viewer_until: string | null;
};

type Invite = {
  id: string;
  link: string;
  expires_at: string;
};

const roleOptions: HouseholdRole[] = ["editor", "viewer"];

export function roleName(role: Person["role"]): string {
  return { admin: "Admin", editor: "Editor", viewer: "Viewer" }[role];
}

// An Admin may also sign out another Admin, whose role is changed only on the Duckets Admin page.
function maySignOut(viewer: Person | undefined, target: Person): boolean {
  return viewer?.role === "admin" && target.id !== viewer.id;
}

function mayActOn(viewer: Person | undefined, target: Person | undefined): target is Person {
  return target !== undefined && target.role !== "admin" && maySignOut(viewer, target);
}

function absoluteInviteLink(path: string): string {
  if (!path.startsWith("/invite/") || path.includes("\\")) {
    throw new Error("The invite link was not usable");
  }
  return new URL(path, window.location.origin).href;
}

export function accessDenied(error: unknown): boolean {
  return (
    error instanceof ApiError &&
    (error.status === 404 ||
      (error.status === 403 && error.code === "not_allowed"))
  );
}

export function PeopleAccess() {
  const householdId = useHouseholdId();
  const { user } = useAuth();
  const queryClient = useQueryClient();
  const [inviteOpen, setInviteOpen] = useState(false);
  const [inviteEmail, setInviteEmail] = useState("");
  const [inviteRole, setInviteRole] = useState<HouseholdRole>("editor");
  const [inviteUntil, setInviteUntil] = useState("");
  const [inviteLink, setInviteLink] = useState<string | null>(null);
  const [invitePending, setInvitePending] = useState(false);
  const [roleTarget, setRoleTarget] = useState<Person | null>(null);
  const [roleValue, setRoleValue] = useState<HouseholdRole>("editor");
  const [roleUntil, setRoleUntil] = useState("");
  const [rolePending, setRolePending] = useState(false);
  const [removingPerson, setRemovingPerson] = useState<string | null>(null);
  const [signingOutPerson, setSigningOutPerson] = useState<string | null>(null);
  const [actionError, setActionError] = useState<string | null>(null);
  const [signedOut, setSignedOut] = useState<string | null>(null);
  const inFlight = useRef(false);
  const activeRef = useRef(true);
  const inviteButtonRef = useRef<HTMLButtonElement | null>(null);
  const basePath = `/api/households/${encodeURIComponent(householdId)}/access`;
  const peopleQueryKey = [
    "household",
    householdId,
    "access",
    "users",
  ] as const;
  const people = useQuery({
    queryKey: peopleQueryKey,
    queryFn: () => api.get<{ users: Person[] }>(`${basePath}/users`),
    retry: (failureCount, error) =>
      !accessDenied(error) && failureCount < 1,
  });

  useEffect(() => {
    activeRef.current = true;
    return () => {
      activeRef.current = false;
    };
  }, []);

  useEffect(() => {
    if (!accessDenied(people.error)) return;
    pageNavigation.load(
      people.error instanceof ApiError && people.error.status === 404
        ? "/"
        : householdPath(householdId),
    );
  }, [householdId, people.error]);

  const listedPeople = people.data?.users ?? [];
  const current = listedPeople.find(({ id }) => id === user?.id);
  const canManage = current?.role === "admin";
  const managementCurrent =
    canManage &&
    people.isSuccess &&
    people.fetchStatus === "idle";
  const rowOff =
    !managementCurrent ||
    invitePending ||
    rolePending ||
    removingPerson !== null ||
    signingOutPerson !== null;

  useEffect(() => {
    if (!canManage) {
      setInviteOpen(false);
      setInviteLink(null);
      setRoleTarget(null);
      return;
    }
    if (!roleTarget) return;
    if (!mayActOn(current, listedPeople.find(({ id }) => id === roleTarget.id))) {
      setRoleTarget(null);
    }
  }, [canManage, current, listedPeople, roleTarget]);

  if (!user) return null;
  const currentUserId = user.id;

  // HouseholdLayout shows this page only once it has read the list.
  function householdName(): string {
    const list = queryClient.getQueryData<{ households: Household[] }>(["households"]);
    return list?.households.find(({ id }) => id === householdId)?.name ?? "this household";
  }

  async function createInvite(event: FormEvent) {
    event.preventDefault();
    if (inFlight.current || !managementCurrent) return;
    inFlight.current = true;
    setInvitePending(true);
    setActionError(null);
    setSignedOut(null);
    const as = { editor: "an Editor", viewer: "a Viewer" }[inviteRole];
    const what =
      inviteRole === "viewer" && inviteUntil
        ? needed`invite ${inviteEmail} to ${householdName()} as ${as} until ${inviteUntil}`
        : needed`invite ${inviteEmail} to ${householdName()} as ${as}`;
    let confirmed = false;
    try {
      const response = await confirmAction(what, () => {
        confirmed = true;
        const body = {
          email: inviteEmail,
          role: inviteRole,
          ...(inviteRole === "viewer" && inviteUntil
            ? { viewer_until: inviteUntil }
            : {}),
        };
        return api.send<Invite>("POST", `${basePath}/invites`, body, what);
      });
      if (activeRef.current) {
        setInviteLink(absoluteInviteLink(response.link));
        setInviteOpen(false);
        setInviteEmail("");
        setInviteRole("editor");
        setInviteUntil("");
      }
    } catch (caught) {
      if (confirmed && activeRef.current) setActionError(authErrorMessage(caught));
    } finally {
      if (activeRef.current) {
        await refetchAfterWrite(queryClient, peopleQueryKey);
      }
      inFlight.current = false;
      if (activeRef.current) setInvitePending(false);
    }
  }

  function startRoleChange(person: Person) {
    if (inFlight.current || !managementCurrent || person.role === "admin") return;
    setActionError(null);
    setSignedOut(null);
    setRoleTarget(person);
    setRoleValue(person.role);
    setRoleUntil(person.viewer_until ?? "");
  }

  async function changeRole(event: FormEvent) {
    event.preventDefault();
    if (!roleTarget || inFlight.current || !managementCurrent) return;
    inFlight.current = true;
    setRolePending(true);
    setActionError(null);
    setSignedOut(null);
    let confirmed = false;
    // What the form opened with. The server refuses if the person has changed since.
    const { email, display_name: name, role, viewer_until } = roleTarget;
    const from = roleName(role);
    const until = roleValue === "viewer" ? roleUntil : "";
    let what = until
      ? needed`change ${email} (${name}) from ${from} to ${roleName(roleValue)} until ${until}`
      : needed`change ${email} (${name}) from ${from} to ${roleName(roleValue)}`;
    if (role === "viewer" && roleValue === "viewer" && until !== (viewer_until ?? "")) {
      what = until
        ? needed`change the last day for ${email} (${name}) to ${until}`
        : needed`remove the last day for ${email} (${name})`;
    }
    try {
      await confirmAction(what, () => {
        confirmed = true;
        const path = `${basePath}/users/${encodeURIComponent(roleTarget.id)}`;
        const body = {
          was: { role, viewer_until },
          role: roleValue,
          viewer_until: until || null,
        };
        return api.send("PATCH", path, body, what);
      });
      if (activeRef.current) setRoleTarget(null);
    } catch (caught) {
      if (confirmed && activeRef.current) {
        setActionError(authErrorMessage(caught));
        // The form started from someone who has changed or gone.
        if (
          caught instanceof ApiError &&
          (caught.code === "access_changed" || caught.status === 404)
        ) {
          setRoleTarget(null);
        }
      }
    } finally {
      if (confirmed && activeRef.current) {
        await refetchAfterWrite(queryClient, peopleQueryKey);
      }
      inFlight.current = false;
      if (activeRef.current) setRolePending(false);
    }
  }

  async function removePerson(person: Person) {
    if (inFlight.current || !managementCurrent) return;
    inFlight.current = true;
    setRemovingPerson(person.id);
    setActionError(null);
    setSignedOut(null);
    let confirmed = false;
    let sent = false;
    let accessChanged = false;
    const what = needed`remove ${person.email} (${person.display_name}) from ${householdName()}`;
    try {
      await confirmAction(what, async () => {
        confirmed = true;
        const refreshed = await people.refetch({ cancelRefetch: true });
        const freshUsers = refreshed.data?.users;
        const freshViewer = freshUsers?.find(({ id }) => id === currentUserId);
        const freshTarget = freshUsers?.find(({ id }) => id === person.id);
        if (!refreshed.isSuccess || !freshUsers) {
          throw refreshed.error ?? new Error("The people list couldn't be refreshed");
        }
        if (!mayActOn(freshViewer, freshTarget)) {
          accessChanged = true;
          return;
        }
        if (!activeRef.current) return;
        sent = true;
        await api.send(
          "DELETE",
          `${basePath}/users/${encodeURIComponent(freshTarget.id)}`,
          undefined,
          what,
        );
      });
      if (accessChanged && activeRef.current) {
        setActionError("This person's access changed. Nothing was sent.");
      }
    } catch (caught) {
      if (confirmed && activeRef.current) setActionError(authErrorMessage(caught));
    } finally {
      if (sent && activeRef.current) {
        await refetchAfterWrite(queryClient, peopleQueryKey);
      }
      inFlight.current = false;
      if (activeRef.current) setRemovingPerson(null);
    }
  }

  async function signOutEverywhere(person: Person) {
    if (inFlight.current || !managementCurrent) return;
    inFlight.current = true;
    setSigningOutPerson(person.id);
    setActionError(null);
    setSignedOut(null);
    try {
      await api.send(
        "DELETE",
        `${basePath}/users/${encodeURIComponent(person.id)}/sessions`,
      );
      if (activeRef.current) setSignedOut(person.display_name);
    } catch (caught) {
      if (activeRef.current) setActionError(authErrorMessage(caught));
    } finally {
      if (activeRef.current) {
        await refetchAfterWrite(queryClient, peopleQueryKey);
      }
      inFlight.current = false;
      if (activeRef.current) setSigningOutPerson(null);
    }
  }

  return (
    <div className="mx-auto w-full max-w-4xl space-y-8">
      <div className="flex flex-wrap items-start justify-between gap-4">
        <div>
          <h1 className="text-headline font-semibold tracking-tight">People &amp; roles</h1>
          <p className="mt-2 text-small text-ink-muted">
            Household roles control what each person can open and change.
          </p>
          {canManage ? (
            <p className="mt-1">
              <Link className={linkClasses} to={householdPath(householdId, "/settings/log")}>
                Security log
              </Link>
            </p>
          ) : null}
          {actionError ? <ErrorMessage>{actionError}</ErrorMessage> : null}
          <div role="status">
            {signedOut ? <p>{signedOut} is signed out everywhere.</p> : null}
          </div>
        </div>
        {canManage ? (
          <Button
            aria-disabled={!managementCurrent}
            kind="main"
            ref={inviteButtonRef}
            onClick={() => {
              if (managementCurrent) setInviteOpen(true);
            }}
          >
            Invite person
          </Button>
        ) : null}
      </div>

      {people.isPending ? (
        <p className="text-small text-ink-muted">Loading people…</p>
      ) : null}
      {people.isError ? (
        <ErrorMessage>{authErrorMessage(people.error)}</ErrorMessage>
      ) : null}
      <ul className="divide-y divide-line rounded-card border border-line bg-card">
        {listedPeople.map((person) => (
          <li key={person.id} className="space-y-4 p-5">
            <div className="flex flex-wrap items-start justify-between gap-x-4 gap-y-3">
              <div className="min-w-0">
                <p className="font-medium wrap-anywhere">{person.display_name}</p>
                <p className="text-small text-ink-muted wrap-anywhere">{person.email}</p>
                <p className="text-small text-ink-muted">
                  {roleName(person.role)}
                  {person.viewer_until ? ` until ${person.viewer_until}` : ""}
                </p>
                {person.role === "admin" ? (
                  <p className="text-small text-ink-muted">
                    Admins have full access. Change this on the Duckets Admin page.
                  </p>
                ) : null}
              </div>
              {maySignOut(current, person) ? (
                <div className="flex flex-wrap items-start gap-2">
                  {mayActOn(current, person) ? (
                    <>
                      <Button
                        aria-disabled={rowOff}
                        size="small"
                        onClick={() => startRoleChange(person)}
                      >
                        Change role for {person.display_name}
                      </Button>
                      <Button
                        aria-disabled={rowOff}
                        kind="remove"
                        size="small"
                        working={removingPerson === person.id}
                        onClick={() => void removePerson(person)}
                      >
                        {removingPerson === person.id
                          ? "Removing…"
                          : `Remove ${person.display_name}`}
                      </Button>
                    </>
                  ) : null}
                  <div className="space-y-1">
                    <Button
                      aria-describedby={`sign-out-${person.id}`}
                      aria-disabled={rowOff}
                      size="small"
                      working={signingOutPerson === person.id}
                      onClick={() => void signOutEverywhere(person)}
                    >
                      {signingOutPerson === person.id
                        ? "Signing out…"
                        : `Sign out ${person.display_name} everywhere`}
                    </Button>
                    <p className="text-small text-ink-muted" id={`sign-out-${person.id}`}>
                      This signs them out of every household.
                    </p>
                  </div>
                </div>
              ) : null}
            </div>

            {canManage && roleTarget?.id === person.id ? (
              <form className="space-y-3 rounded-lg bg-sunk p-4" onSubmit={changeRole}>
                <ListField
                  id={`person-role-${person.id}`}
                  label={`Role for ${person.display_name}`}
                  aria-disabled={rolePending}
                  value={roleValue}
                  onChange={(event) => {
                    if (!rolePending) setRoleValue(event.target.value as HouseholdRole);
                  }}
                >
                  {roleOptions.map((role) => (
                    <option key={role} value={role}>
                      {roleName(role)}
                    </option>
                  ))}
                </ListField>
                {roleValue === "viewer" ? (
                  <TextField
                    id={`person-until-${person.id}`}
                    label="Last day"
                    type="date"
                    readOnly={rolePending}
                    value={roleUntil}
                    onChange={(event) => setRoleUntil(event.target.value)}
                  />
                ) : null}
                <div className="flex flex-wrap gap-3">
                  <Button aria-disabled={rowOff} kind="main" type="submit" working={rolePending}>
                    {rolePending ? "Saving…" : `Save role for ${person.display_name}`}
                  </Button>
                  <Button disabled={rolePending} onClick={() => setRoleTarget(null)}>
                    Cancel
                  </Button>
                </div>
              </form>
            ) : null}
          </li>
        ))}
      </ul>

      {canManage && inviteOpen ? (
        <section className="rounded-card border border-line bg-card p-5">
          <h2 className="text-title font-semibold">Invite someone to this household</h2>
          <form className="mt-4 space-y-4" onSubmit={createInvite}>
            <TextField
              id="household-invite-email"
              label="Email"
              type="email"
              autoComplete="email"
              readOnly={invitePending}
              required
              value={inviteEmail}
              onChange={(event) => setInviteEmail(event.target.value)}
            />
            <ListField
              id="household-invite-role"
              label="Role"
              aria-disabled={invitePending}
              value={inviteRole}
              onChange={(event) => {
                if (!invitePending) setInviteRole(event.target.value as HouseholdRole);
              }}
            >
              {roleOptions.map((role) => (
                <option key={role} value={role}>
                  {roleName(role)}
                </option>
              ))}
            </ListField>
            {inviteRole === "viewer" ? (
              <TextField
                id="household-invite-until"
                label="Last day"
                type="date"
                readOnly={invitePending}
                value={inviteUntil}
                onChange={(event) => setInviteUntil(event.target.value)}
              />
            ) : null}
            <div className="flex flex-wrap gap-3">
              <Button aria-disabled={rowOff} kind="main" type="submit" working={invitePending}>
                {invitePending ? "Creating…" : "Create invite"}
              </Button>
              <Button disabled={invitePending} onClick={() => setInviteOpen(false)}>
                Cancel
              </Button>
            </div>
          </form>
        </section>
      ) : null}

      {inviteLink ? (
        <OneTimeDialog
          title="Invite ready"
          label="Invite link"
          link={inviteLink}
          closeLabel="Close invite"
          returnFocusRef={inviteButtonRef}
          onClose={() => setInviteLink(null)}
        />
      ) : null}
    </div>
  );
}
