import { useQuery, useQueryClient } from "@tanstack/react-query";
import {
  useEffect,
  useLayoutEffect,
  useRef,
  useState,
  type FormEvent,
} from "react";
import { Link } from "react-router";
import { useAuth } from "../auth/AuthGate";
import { confirmAction } from "../auth/ConfirmDialog";
import { authErrorMessage } from "../auth/messages";
import { api, ApiError, pageNavigation } from "../api/client";
import {
  householdPath,
  refetchAfterWrite,
  useHouseholdId,
  type Household,
} from "../households/HouseholdContext";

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
    const what = `invite ${inviteEmail} to ${householdName()} as ${as}`;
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
    const what =
      latestTarget.role === "view_only" && roleValue === "view_only"
        ? `change when ${name}'s View only access ends`
        : `change ${name} from ${roleName(latestTarget.role)} to ${roleName(roleValue)}`;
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
    const what = `remove ${person.display_name} from ${householdName()}`;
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
      <div className="flex items-start justify-between gap-4">
        <div>
          <h1 className="text-headline font-semibold tracking-tight">People &amp; roles</h1>
          <p className="mt-2 text-small text-ink-muted">
            Household roles control what each person can open and change.
          </p>
          {current && current.role !== "view_only" ? (
            <p className="mt-2 text-small">
              <Link
                className="font-medium underline"
                to={householdPath(householdId, "/settings/log")}
              >
                Security log
              </Link>
            </p>
          ) : null}
          {actionError ? <p role="alert">{actionError}</p> : null}
          <div role="status">
            {signedOut ? <p>{signedOut} is signed out everywhere.</p> : null}
          </div>
        </div>
        {canManage ? (
          <button
            className="rounded-lg bg-accent px-4 py-2 font-medium text-accent-ink aria-disabled:opacity-60"
            aria-disabled={!managementCurrent}
            ref={inviteButtonRef}
            type="button"
            onClick={() => {
              if (managementCurrent) setInviteOpen(true);
            }}
          >
            Invite person
          </button>
        ) : null}
      </div>

      {canManage ? (
        <p className="text-small text-ink-muted">
          This signs them out of every household.
        </p>
      ) : null}

      {people.isPending ? (
        <p className="text-small text-ink-muted">Loading people…</p>
      ) : null}
      {people.isError ? (
        <p role="alert">{authErrorMessage(people.error)}</p>
      ) : null}
      <ul className="divide-y divide-line rounded-card border border-line bg-card">
        {listedPeople.map((person) => (
          <li key={person.id} className="space-y-4 p-5">
            <div className="flex items-start justify-between gap-4">
              <div>
                <p className="font-medium">{person.display_name}</p>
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
                <div className="flex flex-wrap gap-3">
                  {mayActOn(current, currentUserId, person) ? (
                    <>
                      <button
                        className="text-small font-medium underline aria-disabled:opacity-60"
                        aria-disabled={rowOff}
                        type="button"
                        onClick={() => startRoleChange(person)}
                      >
                        Change role for {person.display_name}
                      </button>
                      <button
                        className="text-small font-medium underline aria-disabled:opacity-60"
                        aria-disabled={rowOff}
                        type="button"
                        onClick={() => void removePerson(person)}
                      >
                        {removingPerson === person.id
                          ? "Removing…"
                          : `Remove ${person.display_name}`}
                      </button>
                    </>
                  ) : null}
                  <button
                    className="text-small font-medium underline aria-disabled:opacity-60"
                    aria-disabled={rowOff}
                    type="button"
                    onClick={() => void signOutEverywhere(person)}
                  >
                    {signingOutPerson === person.id
                      ? "Signing out…"
                      : `Sign out ${person.display_name} everywhere`}
                  </button>
                </div>
              ) : null}
            </div>

            {canManage && roleTarget?.id === person.id ? (
              <form className="space-y-3 rounded-lg bg-sunk p-4" onSubmit={changeRole}>
                <div>
                  <label
                    className="block text-small font-medium"
                    htmlFor={`person-role-${person.id}`}
                  >
                    Role for {person.display_name}
                  </label>
                  <select
                    id={`person-role-${person.id}`}
                    className="mt-1 w-full rounded-lg border border-field-line bg-card px-3 py-2 aria-disabled:opacity-60"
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
                  </select>
                </div>
                {roleValue === "view_only" ? (
                  <div>
                    <label
                      className="block text-small font-medium"
                      htmlFor={`person-until-${person.id}`}
                    >
                      View only until
                    </label>
                    <input
                      id={`person-until-${person.id}`}
                      className="mt-1 w-full rounded-lg border border-field-line bg-card px-3 py-2"
                      type="date"
                      readOnly={rolePending}
                      value={roleUntil}
                      onChange={(event) => setRoleUntil(event.target.value)}
                    />
                  </div>
                ) : null}
                <div className="flex gap-3">
                  <button
                    className="rounded-lg bg-accent px-4 py-2 font-medium text-accent-ink aria-disabled:opacity-60"
                    aria-disabled={rowOff}
                    type="submit"
                  >
                    {rolePending ? "Saving…" : `Save role for ${person.display_name}`}
                  </button>
                  <button
                    className="text-small font-medium underline disabled:opacity-60"
                    disabled={rolePending}
                    type="button"
                    onClick={() => setRoleTarget(null)}
                  >
                    Cancel
                  </button>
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
            <div>
              <label className="block text-small font-medium" htmlFor="household-invite-email">
                Email
              </label>
              <input
                id="household-invite-email"
                className="mt-1 w-full rounded-lg border border-field-line bg-card px-3 py-2"
                type="email"
                autoComplete="email"
                readOnly={invitePending}
                required
                value={inviteEmail}
                onChange={(event) => setInviteEmail(event.target.value)}
              />
            </div>
            <div>
              <label className="block text-small font-medium" htmlFor="household-invite-role">
                Role
              </label>
              <select
                id="household-invite-role"
                className="mt-1 w-full rounded-lg border border-field-line bg-card px-3 py-2 aria-disabled:opacity-60"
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
              </select>
            </div>
            {inviteRole === "view_only" ? (
              <div>
                <label
                  className="block text-small font-medium"
                  htmlFor="household-invite-until"
                >
                  View only until
                </label>
                <input
                  id="household-invite-until"
                  className="mt-1 w-full rounded-lg border border-field-line bg-card px-3 py-2"
                  type="date"
                  readOnly={invitePending}
                  value={inviteUntil}
                  onChange={(event) => setInviteUntil(event.target.value)}
                />
              </div>
            ) : null}
            <div className="flex gap-3">
              <button
                className="rounded-lg bg-accent px-4 py-2 font-medium text-accent-ink aria-disabled:opacity-60"
                aria-disabled={rowOff}
                type="submit"
              >
                {invitePending ? "Creating…" : "Create invite"}
              </button>
              <button
                className="text-small font-medium underline disabled:opacity-60"
                disabled={invitePending}
                type="button"
                onClick={() => setInviteOpen(false)}
              >
                Cancel
              </button>
            </div>
          </form>
        </section>
      ) : null}

      {inviteLink ? (
        <InviteLinkDialog
          copying={copying}
          copyMessage={copyMessage}
          link={inviteLink}
          returnFocus={inviteButtonRef.current}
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

function InviteLinkDialog({
  link,
  copying,
  copyMessage,
  returnFocus,
  onCopy,
  onClose,
}: {
  link: string;
  copying: boolean;
  copyMessage: string | null;
  returnFocus: HTMLElement | null;
  onCopy: () => void;
  onClose: () => void;
}) {
  const dialogRef = useDialogFocus({ onClose, returnFocus });

  return (
    <div className="fixed inset-0 z-40 grid place-items-center bg-[rgb(var(--tint)/0.35)] p-6">
      <section
        aria-labelledby="invite-ready-title"
        aria-modal="true"
        className="w-full max-w-lg rounded-card border border-line bg-card p-6 shadow-popover"
        ref={dialogRef}
        role="dialog"
        tabIndex={-1}
      >
        <h2 className="text-heading font-semibold" id="invite-ready-title">
          Invite ready
        </h2>
        <p className="mt-2 text-small text-ink-muted">
          This link is shown here once. Copy it before closing.
        </p>
        <label
          className="mt-5 block text-small font-medium"
          htmlFor="one-time-invite-link"
        >
          Invite link
        </label>
        <input
          id="one-time-invite-link"
          className="mt-1 w-full rounded-lg border border-field-line bg-card px-3 py-2 font-mono text-small"
          data-dialog-initial-focus
          readOnly
          value={link}
          onFocus={(event) => event.currentTarget.select()}
        />
        <div className="mt-4 flex gap-3">
          <button
            className="rounded-lg bg-accent px-4 py-2 font-medium text-accent-ink disabled:opacity-60"
            disabled={copying}
            type="button"
            onClick={onCopy}
          >
            {copying ? "Copying…" : "Copy"}
          </button>
          <button
            className="text-small font-medium underline"
            type="button"
            onClick={onClose}
          >
            Close invite
          </button>
        </div>
        {copyMessage ? <p className="mt-3 text-small">{copyMessage}</p> : null}
      </section>
    </div>
  );
}

function useDialogFocus({
  returnFocus,
  onClose,
}: {
  returnFocus: HTMLElement | null;
  onClose: () => void;
}) {
  const dialogRef = useRef<HTMLElement | null>(null);
  const onCloseRef = useRef(onClose);
  onCloseRef.current = onClose;

  useLayoutEffect(() => {
    const dialog = dialogRef.current;
    if (!dialog) return;
    const restoreFocus =
      returnFocus ??
      (document.activeElement instanceof HTMLElement ? document.activeElement : null);
    const controls = focusableControls(dialog);
    const initial =
      dialog.querySelector<HTMLElement>("[data-dialog-initial-focus]") ?? controls[0];
    initial?.focus();

    const containFocus = (event: globalThis.KeyboardEvent) => {
      if (event.key === "Escape") {
        event.preventDefault();
        onCloseRef.current();
        return;
      }
      if (event.key !== "Tab") return;
      event.preventDefault();
      const currentControls = focusableControls(dialog);
      if (currentControls.length === 0) {
        dialog.focus();
        return;
      }
      const activeIndex = currentControls.indexOf(
        document.activeElement as HTMLElement,
      );
      const nextIndex = event.shiftKey
        ? activeIndex <= 0
          ? currentControls.length - 1
          : activeIndex - 1
        : activeIndex < 0 || activeIndex === currentControls.length - 1
          ? 0
          : activeIndex + 1;
      currentControls[nextIndex]?.focus();
    };
    dialog.addEventListener("keydown", containFocus, true);

    return () => {
      dialog.removeEventListener("keydown", containFocus, true);
      if (restoreFocus?.isConnected) restoreFocus.focus();
    };
  }, [returnFocus]);

  return dialogRef;
}

function focusableControls(dialog: HTMLElement): HTMLElement[] {
  return Array.from(
    dialog.querySelectorAll<HTMLElement>(
      "button:not(:disabled), input:not(:disabled), select:not(:disabled), a[href]",
    ),
  );
}
