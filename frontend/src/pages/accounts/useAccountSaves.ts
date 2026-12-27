import { useQuery, useQueryClient } from "@tanstack/react-query";
import { useRef, useState } from "react";
import { api } from "../../api/client";
import { householdKey, useHouseholdId } from "../../households/HouseholdContext";
import { noAnswer, serverWords } from "../settings/answers";
import { type Account, holds, holdsParts, type Owner, type Sent } from "./accountRules";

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
  failure: string | null;
  unsure: Sent | null; // sent, and nobody knows whether it was saved
  had: Owner[]; // the last owners it had, for when the server clears them
};
const nothing: Saving = {
  waiting: false,
  late: false,
  saved: false,
  failure: null,
  unsure: null,
  had: [],
};

class NotSaved extends Error {
  constructor(
    message: string,
    readonly unsure: Sent | null = null, // what the list may yet show was saved
    readonly isRefused = false, // Duckets answered, so nothing of it was kept
  ) {
    super(message);
  }
}
const DIDNT = "That didn't save. Try again.";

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

  // Throws a NotSaved if it isn't saved, or if nobody can tell.
  async function patch(account: Account, sent: Sent) {
    const { id } = account;
    try {
      await put(await household.send<Account>("PATCH", `/accounts/${id}`, sent));
    } catch (error) {
      if (!noAnswer(error)) {
        readAgain();
        throw new NotSaved(serverWords(error), null, true);
      }
      // Its own reading: another account's save can cancel the page's.
      const list = await household.get<Accounts>("/accounts").catch(() => null);
      const now = list?.accounts.find((each) => each.id === id);
      if (now) await put(now);
      else readAgain();
      // It had a mix's amounts before, so their date is what's new, and the list never shows that.
      const cannotTell = sent.sources !== undefined && holdsParts(account, sent.sources.sources);
      if (list && !cannotTell && !(now && holds(now, sent))) throw new NotSaved(DIDNT);
      if (!list || cannotTell) {
        throw new NotSaved(
          "Duckets didn't answer, so this may not be saved.",
          cannotTell ? null : sent,
        );
      }
    }
  }

  // Saves an account, unless it's being saved. Never throws: how it went is in `of`. Null is that
  // no answer came, so it may be saved yet.
  async function save(account: Account, sent: Sent): Promise<boolean | null> {
    const { id, owners } = account;
    if (going.current.has(id)) return false;
    going.current.add(id);
    const had = owners.length > 0 ? owners : (savings[id]?.had ?? []);
    set(id, { ...nothing, waiting: true, had });
    const timer = setTimeout(() => set(id, { late: true }), answerWithin);
    let failed: NotSaved | null = null;
    try {
      if (Object.keys(sent).length > 0) await patch(account, sent);
    } catch (error) {
      failed = error instanceof NotSaved ? error : new NotSaved(DIDNT);
    }
    clearTimeout(timer);
    going.current.delete(id);
    set(id, {
      waiting: false,
      late: false,
      saved: !failed,
      failure: failed?.message ?? null,
      unsure: failed?.unsure ?? null,
    });
    return failed ? (failed.isRefused ? false : null) : true;
  }

  return {
    save,
    // How the last one went has been said.
    forget: (id: number) => set(id, { saved: false, failure: null, unsure: null }),
    of(account: Account): Saving {
      const saving = savings[account.id] ?? nothing;
      // The list has since shown that it was saved after all.
      return saving.unsure && holds(account, saving.unsure)
        ? { ...saving, failure: null, unsure: null }
        : saving;
    },
  };
}
