import { useQuery, useQueryClient } from "@tanstack/react-query";
import { useRef, useState } from "react";
import { api, ApiError } from "../../api/client";
import { householdKey, useHouseholdId } from "../../households/HouseholdContext";
import { noAnswer, serverWords } from "../settings/answers";
import type { Account, Owner, Sent } from "./accountRules";

type Accounts = { accounts: Account[] };
const answerWithin = 15_000;

// The list Imports reads too.
export function useAccounts() {
  const householdId = useHouseholdId();
  return useQuery({
    queryKey: householdKey(householdId, "accounts"),
    queryFn: () => api.household(householdId).get<Accounts>("/accounts"),
  });
}

// How an account's last save went.
export type Saving = {
  waiting: boolean;
  late: boolean; // no answer in 15 seconds
  saved: boolean;
  isStale: boolean; // refused: the account has changed since. The row and the window each say it.
  failure: string | null; // any other
  had: Owner[]; // the last owners it had, for when the server clears them
  // A plan that a save here took from it, to offer again only while it still has this version.
  tookPlan: { plan: string; version: string } | null;
};
const nothing: Saving = {
  waiting: false,
  late: false,
  saved: false,
  isStale: false,
  failure: null,
  had: [],
  tookPlan: null,
};

export type AccountSaves = ReturnType<typeof useAccountSaves>;

// Each account waits only for itself, so this isn't Settings' `useSaves`: that takes one save at a
// time for the whole household.
export function useAccountSaves() {
  const householdId = useHouseholdId();
  const queryClient = useQueryClient();
  const queryKey = householdKey(householdId, "accounts");
  const household = api.household(householdId);
  const [savings, setSavings] = useState<Record<number, Saving>>({});
  const going = useRef(new Set<number>());

  const set = (id: number, change: Partial<Saving>) =>
    setSavings((now) => ({ ...now, [id]: { ...(now[id] ?? nothing), ...change } }));

  const planOf = ({ id, version }: Account) => {
    const took = savings[id]?.tookPlan;
    return took?.version === version ? took.plan : null;
  };

  const readAgain = () => void queryClient.invalidateQueries({ queryKey });

  // Only this account: a slow answer about one doesn't put back what another has now.
  async function put(account: Account) {
    await queryClient.cancelQueries({ queryKey });
    queryClient.setQueryData<Accounts>(
      queryKey,
      (now) =>
        now && { accounts: now.accounts.map((each) => (each.id === account.id ? account : each)) },
    );
    readAgain(); // someone else may have changed it before a slow answer came
  }

  // Saves an account, unless it's being saved. `account` is what they saw when they chose: if it
  // has changed since, Duckets refuses. Never throws: how it went is in `of`.
  async function save(account: Account, sent: Sent): Promise<boolean> {
    const { id, owners, version } = account;
    if (going.current.has(id)) return false;
    going.current.add(id);
    const had = owners.length > 0 ? owners : (savings[id]?.had ?? []);
    const plan = account.plan_type ?? planOf(account);
    set(id, { ...nothing, waiting: true, had, tookPlan: savings[id]?.tookPlan ?? null });
    const timer = setTimeout(() => set(id, { late: true }), answerWithin);
    let ended: Partial<Saving>;
    try {
      // Even with nothing to change, or it would be called saved when someone has changed it.
      const now = await household.send<Account>("PATCH", `/accounts/${id}`, { version, ...sent });
      await put(now);
      const isTaken = plan !== null && now.plan_type === null;
      ended = { saved: true, tookPlan: isTaken ? { plan, version: now.version } : null };
    } catch (error) {
      readAgain();
      if (error instanceof ApiError && error.code === "changed_since_opened") {
        ended = { isStale: true };
      } else {
        ended = {
          failure: noAnswer(error)
            ? "Duckets didn't answer, so this may not be saved. Try again."
            : serverWords(error),
        };
      }
    }
    clearTimeout(timer);
    going.current.delete(id);
    set(id, { waiting: false, late: false, ...ended });
    return ended.saved === true;
  }

  return {
    save,
    planOf,
    // An account as the server has it now, if that can be read. Its own reading: another account's
    // save can cancel the page's.
    read: (id: number) =>
      household.get<Accounts>("/accounts").then(
        ({ accounts }) => accounts.find((each) => each.id === id),
        () => undefined,
      ),
    // How the last one went has been said.
    forget: (id: number) => set(id, { saved: false, isStale: false, failure: null }),
    of: ({ id }: Account): Saving => savings[id] ?? nothing,
  };
}
