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

type Person = {
  id: string;
  display_name: string;
  role: "admin" | "owner" | "member" | "view_only";
  viewer_until: string | null;
};

type Invite = {
  id: string;
  link: string;
  expires_at: string;
};

type HouseholdRole = "owner" | "member" | "view_only";

export function roleName(role: Person["role"]): string {
  if (role === "admin") return "Duckets Admin";
  if (role === "owner") return "Owner";
  if (role === "member") return "Member";
  return "View only";
}

function roleOptionsFor(role: Person["role"] | undefined): HouseholdRole[] {
  return role === "admin"
    ? ["owner", "member", "view_only"]
    : ["member", "view_only"];
}

function mayActOn(
  viewer: Person | undefined,
  viewerId: string,
  target: Person | undefined,
): target is Person {
  if (!viewer || !target || target.id === viewerId || target.role === "admin") {
    return false;
  }
  if (viewer.role === "admin") return true;
  return (
    viewer.role === "owner" &&
    (target.role === "member" || target.role === "view_only")
  );
}

// An Admin may also sign out another Admin, whose role is changed only on the Admin page.
function maySignOut(
  viewer: Person | undefined,
  viewerId: string,
  target: Person,
): boolean {
  if (viewer?.role === "admin") return target.id !== viewerId;
  return mayActOn(viewer, viewerId, target);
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
  const [inviteRole, setInviteRole] = useState<HouseholdRole>("member");
  const [inviteUntil, setInviteUntil] = useState("");
  const [inviteLink, setInviteLink] = useState<string | null>(null);
  const [invitePending, setInvitePending] = useState(false);
  const [copying, setCopying] = useState(false);
  const [copyMessage, setCopyMessage] = useState<string | null>(null);
  const [roleTarget, setRoleTarget] = useState<Person | null>(null);
  const [roleValue, setRoleValue] = useState<HouseholdRole>("member");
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
  const canManage =
    current?.role === "admin" || current?.role === "owner";
  const managementCurrent =
    canManage &&
    people.isSuccess &&
    people.fetchStatus === "idle";
  const canActOn = (person: Person) => {
    return managementCurrent && mayActOn(current, user?.id ?? "", person);
  };
  const canSignOut = (person: Person) => {
    return managementCurrent && maySignOut(current, user?.id ?? "", person);
  };
  const roleOptions = roleOptionsFor(current?.role);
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
      setCopyMessage(null);
      setRoleTarget(null);
      return;
    }
    if (inviteOpen && !roleOptions.includes(inviteRole)) {
      setInviteOpen(false);
      setInviteRole("member");
      setInviteUntil("");
    }
    if (!roleTarget) return;
    const latestTarget = listedPeople.find(({ id }) => id === roleTarget.id);
    if (
      !latestTarget ||
      latestTarget.id === user?.id ||
      latestTarget.role === "admin" ||
      (current?.role !== "admin" &&
        latestTarget.role !== "member" &&
        latestTarget.role !== "view_only") ||
      !roleOptions.includes(roleValue)
    ) {
      setRoleTarget(null);
      setRoleUntil("");
    }
  }, [
    canManage,
    current?.role,
    inviteOpen,
    inviteRole,
    listedPeople,
    roleOptions,
    roleTarget,
    roleValue,
    user?.id,
  ]);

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
    const as = { owner: "an Owner", member: "a Member", view_only: "View only" }[inviteRole];
    const what =
      inviteRole === "view_only" && inviteUntil
        ? needed`invite ${inviteEmail} to ${householdName()} as ${as} until ${inviteUntil}`
        : needed`invite ${inviteEmail} to ${householdName()} as ${as}`;
    let confirmed = false;
    try {
      const response = await confirmAction(what, () => {
        confirmed = true;
        return api.send<Invite>("POST", `${basePath}/invites`, {
          email: inviteEmail,
          role: inviteRole,
          ...(inviteRole === "view_only" && inviteUntil
            ? { viewer_until: inviteUntil }
            : {}),
        });
      });
      if (activeRef.current) {
        setInviteLink(absoluteInviteLink(response.link));
        setInviteOpen(false);
        setInviteEmail("");
        setInviteRole("member");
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

  async function copyInvite() {
    if (!inviteLink || copying) return;
    setCopying(true);
    setCopyMessage(null);
    try {
      await navigator.clipboard.writeText(inviteLink);
      if (activeRef.current) setCopyMessage("Link copied.");
    } catch {
      if (activeRef.current) {
        setCopyMessage("Couldn't copy. Select the link and copy it.");
      }
    } finally {
      if (activeRef.current) setCopying(false);
    }
  }

  function startRoleChange(person: Person) {
    if (inFlight.current || !managementCurrent || !canActOn(person)) return;
    setActionError(null);
    setSignedOut(null);
    setRoleTarget(person);
    setRoleValue(
      person.role === "admin"
        ? "member"
        : person.role,
    );
    setRoleUntil(person.viewer_until ?? "");
  }

  async function changeRole(event: FormEvent) {
    event.preventDefault();
    if (!roleTarget || inFlight.current || !managementCurrent) return;
    const latestTarget = listedPeople.find(({ id }) => id === roleTarget.id);
    if (
      !latestTarget ||
      !canActOn(latestTarget) ||
      !roleOptions.includes(roleValue)
    ) {
      setRoleTarget(null);
      return;
    }
    inFlight.current = true;
    setRolePending(true);
    setActionError(null);
    setSignedOut(null);
    let confirmed = false;
    let sent = false;
    let accessChanged = false;
    const name = latestTarget.display_name;
    const from = roleName(latestTarget.role);
    const until = roleValue === "view_only" ? roleUntil : "";
    let what = until
      ? needed`change ${name} from ${from} to ${roleName(roleValue)} until ${until}`
      : needed`change ${name} from ${from} to ${roleName(roleValue)}`;
    if (latestTarget.role === "view_only" && roleValue === "view_only") {
      what = until
        ? needed`change ${name}'s View only access to end on ${until}`
        : needed`change ${name}'s View only access to have no end date`;
    }
    try {
      await confirmAction(what, async () => {
        confirmed = true;
        const refreshed = await people.refetch({ cancelRefetch: true });
        const freshUsers = refreshed.data?.users;
        const freshViewer = freshUsers?.find(({ id }) => id === currentUserId);
        const freshTarget = freshUsers?.find(({ id }) => id === roleTarget.id);
        if (!refreshed.isSuccess || !freshUsers) {
          throw refreshed.error ?? new Error("The people list couldn't be refreshed");
        }
        const freshOptions = roleOptionsFor(freshViewer?.role);
        if (
          !mayActOn(freshViewer, currentUserId, freshTarget) ||
          freshTarget.role !== latestTarget.role || // no longer what the box said
          freshTarget.viewer_until !== roleTarget.viewer_until || // or what the form started from
          !freshOptions.includes(roleValue)
        ) {
          accessChanged = true;
          return;
        }
        if (!activeRef.current) return;
        sent = true;
        await api.send(
          "PATCH",
          `${basePath}/users/${encodeURIComponent(freshTarget.id)}`,
          {
            role: roleValue,
            ...(roleValue === "view_only"
              ? { viewer_until: roleUntil || null }
              : freshTarget.role === "view_only"
                ? { viewer_until: null }
                : {}),
          },
        );
      });
      if (activeRef.current) {
        setRoleTarget(null);
        if (accessChanged) {
          setActionError("This person's access changed. Nothing was sent.");
        }
      }
    } catch (caught) {
      if (confirmed && activeRef.current) setActionError(authErrorMessage(caught));
    } finally {
      if (sent && activeRef.current) {
        await refetchAfterWrite(queryClient, peopleQueryKey);
      }
      inFlight.current = false;
      if (activeRef.current) setRolePending(false);
    }
  }

  async function removePerson(person: Person) {
    if (inFlight.current || !canActOn(person)) return;
    inFlight.current = true;
    setRemovingPerson(person.id);
    setActionError(null);
    setSignedOut(null);
    let confirmed = false;
    let sent = false;
    let accessChanged = false;
    const what = needed`remove ${person.display_name} from ${householdName()}`;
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
        if (!mayActOn(freshViewer, currentUserId, freshTarget)) {
          accessChanged = true;
          return;
        }
        if (!activeRef.current) return;
        sent = true;
        await api.send(
          "DELETE",
          `${basePath}/users/${encodeURIComponent(freshTarget.id)}`,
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
    if (inFlight.current || !canSignOut(person)) return;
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
          {current && current.role !== "view_only" ? (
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
                <p className="text-small text-ink-muted">
                  {roleName(person.role)}
                  {person.viewer_until ? ` until ${person.viewer_until}` : ""}
                </p>
                {person.role === "admin" ? (
                  <p className="text-small text-ink-muted">
                    Duckets Admins have full access. Change this on the Admin page.
                  </p>
                ) : null}
              </div>
              {maySignOut(current, currentUserId, person) ? (
                <div className="flex flex-wrap items-start gap-2">
                  {mayActOn(current, currentUserId, person) ? (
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
                {roleValue === "view_only" ? (
                  <TextField
                    id={`person-until-${person.id}`}
                    label="View only until"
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
            {inviteRole === "view_only" ? (
              <TextField
                id="household-invite-until"
                label="View only until"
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
          copying={copying}
          copyMessage={copyMessage}
          returnFocusRef={inviteButtonRef}
          onCopy={() => void copyInvite()}
          onClose={() => {
            setInviteLink(null);
            setCopyMessage(null);
          }}
        />
      ) : null}
    </div>
  );
}
