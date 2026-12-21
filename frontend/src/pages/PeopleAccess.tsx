import { useQuery } from "@tanstack/react-query";
import { useEffect, useRef, useState, type FormEvent } from "react";
import { useAuth } from "../auth/AuthGate";
import { confirmAction } from "../auth/ConfirmDialog";
import { authErrorMessage } from "../auth/messages";
import { api } from "../api/client";
import { useHouseholdId } from "../households/HouseholdContext";

type Person = {
  id: string;
  display_name: string;
  role: "admin" | "owner" | "member" | "view_only";
  viewer_until: string | null;
};

type PersonSession = {
  id: string;
};

type Invite = {
  id: string;
  link: string;
  expires_at: string;
};

type HouseholdRole = "owner" | "member" | "view_only";

function roleName(role: Person["role"]): string {
  if (role === "admin") return "Duckets Admin";
  if (role === "owner") return "Owner";
  if (role === "member") return "Member";
  return "View only";
}

function absoluteInviteLink(path: string): string {
  if (!path.startsWith("/invite/") || path.includes("\\")) {
    throw new Error("The invite link was not usable");
  }
  return new URL(path, window.location.origin).href;
}

export function PeopleAccess() {
  const householdId = useHouseholdId();
  const { user } = useAuth();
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
  const inFlight = useRef(false);
  const activeRef = useRef(true);
  const basePath = `/api/households/${encodeURIComponent(householdId)}/access`;
  const people = useQuery({
    queryKey: ["household", householdId, "access", "users"],
    queryFn: () => api.get<{ users: Person[] }>(`${basePath}/users`),
  });

  useEffect(() => {
    activeRef.current = true;
    return () => {
      activeRef.current = false;
    };
  }, []);

  if (!user) return null;

  const current = people.data?.users.find(({ id }) => id === user.id);
  const canManage =
    current?.role === "admin" || current?.role === "owner";
  const canActOn = (person: Person) => {
    if (!canManage || person.id === user.id) return false;
    if (current?.role === "admin") return true;
    return person.role === "member" || person.role === "view_only";
  };
  const roleOptions: HouseholdRole[] =
    current?.role === "admin"
      ? ["owner", "member", "view_only"]
      : ["member", "view_only"];

  async function createInvite(event: FormEvent) {
    event.preventDefault();
    if (inFlight.current) return;
    inFlight.current = true;
    setInvitePending(true);
    setActionError(null);
    try {
      const response = await confirmAction(() =>
        api.send<Invite>("POST", `${basePath}/invites`, {
          email: inviteEmail,
          role: inviteRole,
          ...(inviteRole === "view_only" && inviteUntil
            ? { viewer_until: inviteUntil }
            : {}),
        }),
      );
      if (activeRef.current) {
        setInviteLink(absoluteInviteLink(response.link));
        setInviteOpen(false);
        setInviteEmail("");
        setInviteRole("member");
        setInviteUntil("");
      }
    } catch (caught) {
      if (activeRef.current) setActionError(authErrorMessage(caught));
    } finally {
      if (activeRef.current) await people.refetch({ cancelRefetch: false });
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
    setActionError(null);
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
    if (!roleTarget || inFlight.current) return;
    inFlight.current = true;
    setRolePending(true);
    setActionError(null);
    const body = {
      role: roleValue,
      ...(roleValue === "view_only"
        ? { viewer_until: roleUntil || null }
        : roleTarget.role === "view_only"
          ? { viewer_until: null }
          : {}),
    };
    try {
      await confirmAction(() =>
        api.send(
          "PATCH",
          `${basePath}/users/${encodeURIComponent(roleTarget.id)}`,
          body,
        ),
      );
      if (activeRef.current) setRoleTarget(null);
    } catch (caught) {
      if (activeRef.current) setActionError(authErrorMessage(caught));
    } finally {
      if (activeRef.current) await people.refetch({ cancelRefetch: false });
      inFlight.current = false;
      if (activeRef.current) setRolePending(false);
    }
  }

  async function removePerson(person: Person) {
    if (inFlight.current) return;
    inFlight.current = true;
    setRemovingPerson(person.id);
    setActionError(null);
    try {
      await confirmAction(() =>
        api.send(
          "DELETE",
          `${basePath}/users/${encodeURIComponent(person.id)}`,
        ),
      );
    } catch (caught) {
      if (activeRef.current) setActionError(authErrorMessage(caught));
    } finally {
      if (activeRef.current) await people.refetch({ cancelRefetch: false });
      inFlight.current = false;
      if (activeRef.current) setRemovingPerson(null);
    }
  }

  async function signOutEverywhere(person: Person) {
    if (inFlight.current) return;
    inFlight.current = true;
    setSigningOutPerson(person.id);
    setActionError(null);
    try {
      const result = await api.get<{ sessions: PersonSession[] }>(
        `${basePath}/users/${encodeURIComponent(person.id)}/sessions`,
      );
      for (const session of result.sessions) {
        if (!activeRef.current) return;
        await api.send(
          "DELETE",
          `${basePath}/sessions/${encodeURIComponent(session.id)}`,
        );
      }
    } catch (caught) {
      if (activeRef.current) setActionError(authErrorMessage(caught));
    } finally {
      if (activeRef.current) await people.refetch({ cancelRefetch: false });
      inFlight.current = false;
      if (activeRef.current) setSigningOutPerson(null);
    }
  }

  return (
    <div className="mx-auto w-full max-w-4xl space-y-8">
      <div className="flex items-start justify-between gap-4">
        <div>
          <h1 className="text-2xl font-semibold tracking-tight">People &amp; roles</h1>
          <p className="mt-2 text-sm text-muted">
            Household roles control what each person can open and change.
          </p>
          {actionError ? <p role="alert">{actionError}</p> : null}
        </div>
        {canManage ? (
          <button
            className="rounded-lg bg-ink px-4 py-2 font-medium text-surface"
            type="button"
            onClick={() => setInviteOpen(true)}
          >
            Invite person
          </button>
        ) : null}
      </div>

      {canManage ? (
        <p className="text-sm text-muted">
          This signs them out of every household.
        </p>
      ) : null}

      {people.isPending ? <p className="text-sm text-muted">Loading people…</p> : null}
      {people.isError ? (
        <p role="alert">{authErrorMessage(people.error)}</p>
      ) : null}
      <ul className="divide-y divide-border rounded-xl border border-border bg-surface">
        {people.data?.users.map((person) => (
          <li key={person.id} className="space-y-4 p-5">
            <div className="flex items-start justify-between gap-4">
              <div>
                <p className="font-medium">{person.display_name}</p>
                <p className="text-sm text-muted">
                  {roleName(person.role)}
                  {person.viewer_until ? ` until ${person.viewer_until}` : ""}
                </p>
              </div>
              {canActOn(person) ? (
                <div className="flex flex-wrap gap-3">
                  <button
                    className="text-sm font-medium underline disabled:opacity-60"
                    disabled={rolePending || removingPerson !== null || signingOutPerson !== null}
                    type="button"
                    onClick={() => startRoleChange(person)}
                  >
                    Change role for {person.display_name}
                  </button>
                  <button
                    className="text-sm font-medium underline disabled:opacity-60"
                    disabled={rolePending || removingPerson !== null || signingOutPerson !== null}
                    type="button"
                    onClick={() => void removePerson(person)}
                  >
                    {removingPerson === person.id
                      ? "Removing…"
                      : `Remove ${person.display_name}`}
                  </button>
                  <button
                    className="text-sm font-medium underline disabled:opacity-60"
                    disabled={rolePending || removingPerson !== null || signingOutPerson !== null}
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

            {roleTarget?.id === person.id ? (
              <form className="space-y-3 rounded-lg bg-subtle p-4" onSubmit={changeRole}>
                <div>
                  <label
                    className="block text-sm font-medium"
                    htmlFor={`person-role-${person.id}`}
                  >
                    Role for {person.display_name}
                  </label>
                  <select
                    id={`person-role-${person.id}`}
                    className="mt-1 w-full rounded-lg border border-border bg-canvas px-3 py-2"
                    disabled={rolePending}
                    value={roleValue}
                    onChange={(event) =>
                      setRoleValue(event.target.value as HouseholdRole)
                    }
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
                      className="block text-sm font-medium"
                      htmlFor={`person-until-${person.id}`}
                    >
                      View only until
                    </label>
                    <input
                      id={`person-until-${person.id}`}
                      className="mt-1 w-full rounded-lg border border-border bg-canvas px-3 py-2"
                      type="date"
                      disabled={rolePending}
                      value={roleUntil}
                      onChange={(event) => setRoleUntil(event.target.value)}
                    />
                  </div>
                ) : null}
                <div className="flex gap-3">
                  <button
                    className="rounded-lg bg-ink px-4 py-2 font-medium text-surface disabled:opacity-60"
                    disabled={rolePending}
                    type="submit"
                  >
                    {rolePending ? "Saving…" : `Save role for ${person.display_name}`}
                  </button>
                  <button
                    className="text-sm font-medium underline disabled:opacity-60"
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

      {inviteOpen ? (
        <section className="rounded-xl border border-border bg-surface p-5">
          <h2 className="text-lg font-semibold">Invite someone to this household</h2>
          <form className="mt-4 space-y-4" onSubmit={createInvite}>
            <div>
              <label className="block text-sm font-medium" htmlFor="household-invite-email">
                Email
              </label>
              <input
                id="household-invite-email"
                className="mt-1 w-full rounded-lg border border-border bg-canvas px-3 py-2"
                type="email"
                autoComplete="email"
                disabled={invitePending}
                required
                value={inviteEmail}
                onChange={(event) => setInviteEmail(event.target.value)}
              />
            </div>
            <div>
              <label className="block text-sm font-medium" htmlFor="household-invite-role">
                Role
              </label>
              <select
                id="household-invite-role"
                className="mt-1 w-full rounded-lg border border-border bg-canvas px-3 py-2"
                disabled={invitePending}
                value={inviteRole}
                onChange={(event) =>
                  setInviteRole(event.target.value as HouseholdRole)
                }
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
                  className="block text-sm font-medium"
                  htmlFor="household-invite-until"
                >
                  View only until
                </label>
                <input
                  id="household-invite-until"
                  className="mt-1 w-full rounded-lg border border-border bg-canvas px-3 py-2"
                  type="date"
                  disabled={invitePending}
                  value={inviteUntil}
                  onChange={(event) => setInviteUntil(event.target.value)}
                />
              </div>
            ) : null}
            <div className="flex gap-3">
              <button
                className="rounded-lg bg-ink px-4 py-2 font-medium text-surface disabled:opacity-60"
                disabled={invitePending}
                type="submit"
              >
                {invitePending ? "Creating…" : "Create invite"}
              </button>
              <button
                className="text-sm font-medium underline disabled:opacity-60"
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
        <div className="fixed inset-0 z-40 grid place-items-center bg-ink/40 p-6">
          <section
            aria-labelledby="invite-ready-title"
            aria-modal="true"
            className="w-full max-w-lg rounded-2xl border border-border bg-surface p-6 shadow-xl"
            role="dialog"
          >
            <h2 className="text-xl font-semibold" id="invite-ready-title">
              Invite ready
            </h2>
            <p className="mt-2 text-sm text-muted">
              This link is shown here once. Copy it before closing.
            </p>
            <label className="mt-5 block text-sm font-medium" htmlFor="one-time-invite-link">
              Invite link
            </label>
            <input
              id="one-time-invite-link"
              className="mt-1 w-full rounded-lg border border-border bg-canvas px-3 py-2 font-mono text-sm"
              readOnly
              value={inviteLink}
              onFocus={(event) => event.currentTarget.select()}
            />
            <div className="mt-4 flex gap-3">
              <button
                className="rounded-lg bg-ink px-4 py-2 font-medium text-surface disabled:opacity-60"
                disabled={copying}
                type="button"
                onClick={() => void copyInvite()}
              >
                {copying ? "Copying…" : "Copy"}
              </button>
              <button
                className="text-sm font-medium underline"
                type="button"
                onClick={() => {
                  setInviteLink(null);
                  setCopyMessage(null);
                }}
              >
                Close invite
              </button>
            </div>
            {copyMessage ? <p className="mt-3 text-sm">{copyMessage}</p> : null}
          </section>
        </div>
      ) : null}
    </div>
  );
}
