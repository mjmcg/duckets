import { useQuery } from "@tanstack/react-query";
import { useRef } from "react";
import { api } from "../../api/client";
import { Tabs, useTab } from "../../components/ui/tabs";
import {
  type Household,
  householdKey,
  useAdminDirectory,
} from "../../households/HouseholdContext";
import { type Person, roleWords } from "./access";
import { AdminsOnly, isTurnedAway, useTurnedAway } from "./AdminsOnly";
import { SignInCard, TabCards } from "./UserCards";
import { useOpenHousehold } from "./useRole";

const tabs = [
  { value: "household", label: "Household" },
  { value: "server", label: "Server" },
] as const;

const retry = (failures: number, error: Error) => !isTurnedAway(error) && failures < 1;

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
  const [tab, setTab] = useTab(["household", "server"], "household");
  const headingRef = useRef<HTMLHeadingElement>(null);

  // All four lists are held here, not in a tab: a change shows on both, so both are read again.
  const id = household?.id ?? "";
  const access = `/api/households/${encodeURIComponent(id)}/access`;
  const inHousehold = { enabled: household !== undefined, retry };
  const people = useQuery({
    queryKey: householdKey(id, "access", "users"),
    queryFn: () => api.get<{ users: Person[] }>(`${access}/users`),
    ...inHousehold,
  });
  const invites = useQuery({
    queryKey: householdKey(id, "access", "invites"),
    queryFn: () => api.get(`${access}/invites`),
    ...inHousehold,
  });
  const accounts = useAdminDirectory();
  const adminInvites = useQuery({
    queryKey: ["admin", "invites"],
    queryFn: () => api.get("/api/admin/invites"),
    retry,
  });
  const errors = [people, invites, accounts, adminInvites].map(({ error }) => error);
  const turnedAway = useTurnedAway(errors.find(isTurnedAway) ?? null);

  if (turnedAway) return null;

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

  return (
    <>
      <h2 className="mb-0.5 text-heading font-semibold">Users</h2>
      {household ? (
        <Tabs name="Users" open={tab} tabs={tabs} onOpen={setTab}>
          {tab === "household" ? (
            <TabCards
              about={`Who can sign in to ${household.name}, and what they can do. Admins can open every household.`}
              headingRef={headingRef}
            >
              <SignInCard
                headingRef={headingRef}
                list={people}
                rows={(people.data?.users ?? []).map((person) => ({
                  id: person.id,
                  name: person.display_name,
                  email: person.email,
                  line: roleWords(person),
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
    </>
  );
}
