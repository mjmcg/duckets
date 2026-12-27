import { useQuery, useQueryClient } from "@tanstack/react-query";
import { useRef, useState } from "react";
import { api } from "../../api/client";
import { householdKey, useHouseholdId } from "../../households/HouseholdContext";
import { noAnswer, serverWords } from "../settings/answers";
import type { MixSent, Work } from "./accountForm";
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

type OnPart = (now: Account, part: "rest" | "mix") => void;

class NotSaved extends Error {
  constructor(
    message: string,
    readonly unsure: Sent | boolean = false, // what may have been saved after all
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

  // Gives the account as the server has it once `send` is done, and throws a NotSaved if it isn't.
  // `isSaved` is asked only when no answer comes. Null from it is that the list can't tell.
  async function ask(
    id: number,
    send: () => Promise<Account>,
    isSaved: (now: Account) => boolean | null,
    sent: Sent | true,
  ): Promise<Account> {
    try {
      const now = await send();
      await put(now);
      return now;
    } catch (error) {
      if (!noAnswer(error)) {
        readAgain();
        throw new NotSaved(serverWords(error));
      }
      // Its own reading: another account's save can cancel the page's.
      const list = await household.get<Accounts>("/accounts").catch(() => null);
      const now = list?.accounts.find((each) => each.id === id);
      if (now) await put(now);
      else readAgain();
      const saved = list && (now ? isSaved(now) : false);
      if (saved === null) {
        throw new NotSaved("Duckets didn't answer, so this may not be saved.", sent);
      }
      if (!saved) throw new NotSaved(DIDNT);
      return now!;
    }
  }

  const patch = (id: number, sent: Sent) =>
    ask(
      id,
      () => household.send<Account>("PATCH", `/accounts/${id}`, sent),
      (now) => holds(now, sent),
      sent,
    );

  const putMix = (account: Account, { parts, asOf }: MixSent) =>
    ask(
      account.id,
      async () => {
        const { sources } = await household.send<Pick<Account, "sources">>(
          "PUT",
          `/accounts/${account.id}/sources`,
          { sources: parts, source_note: "From a statement", as_of: asOf },
        );
        return { ...account, sources };
      },
      // With the same amounts there's only a new date, which the list doesn't have.
      (now) => (holdsParts(account, parts) ? null : holdsParts(now, parts)),
      true,
    );

  // Does all of `work`, or stops at the first request that fails. `onPart` hears of what's saved
  // meanwhile.
  async function carryOut(account: Account, { sent, mix, confirm }: Work, onPart?: OnPart) {
    let now = account;
    if (Object.keys(sent).length > 0) {
      now = await patch(account.id, sent);
      onPart?.(now, "rest");
    }
    if (mix) {
      now = await putMix(now, mix).catch((error: NotSaved) => {
        throw new NotSaved(
          error.unsure
            ? "Duckets didn't answer, so the amounts may not be saved. The rest is."
            : `The rest is saved, but not the amounts. ${error.message}`,
        );
      });
      onPart?.(now, "mix");
    }
    if (confirm) {
      await patch(account.id, { confirmed: true }).catch((error: NotSaved) => {
        throw new NotSaved(
          `Everything is saved, but this account ${
            error.unsure ? "may not be checked off. Duckets didn't answer." : `isn't checked off. ${error.message}`
          }`,
        );
      });
    }
  }

  // Saves an account, unless it's being saved. Never throws: how it went is in `of`.
  async function save(account: Account, work: Work, onPart?: OnPart): Promise<boolean> {
    const { id, owners } = account;
    if (going.current.has(id)) return false;
    going.current.add(id);
    const had = owners.length > 0 ? owners : (savings[id]?.had ?? []);
    set(id, { ...nothing, waiting: true, had });
    const timer = setTimeout(() => set(id, { late: true }), answerWithin);
    let failed: NotSaved | null = null;
    try {
      await carryOut(account, work, onPart);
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
      unsure: typeof failed?.unsure === "object" ? failed.unsure : null,
    });
    return !failed;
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
