import { useQuery, useQueryClient } from "@tanstack/react-query";
import { api, ApiError } from "../../api/client";
import { householdKey, refetchAfterWrite, useHouseholdId } from "../../households/HouseholdContext";
import { noAnswer, serverWords, useSaves } from "./answers";
import { holds, inUse, type Kind, type Row, type Sent } from "./memberRules";

export function useRows(kind: Kind) {
  const householdId = useHouseholdId();
  return useQuery({
    queryKey: householdKey(householdId, kind),
    queryFn: async () =>
      (await api.household(householdId).get<Record<Kind, Row[]>>(`/${kind}`))[kind],
  });
}

// Adds what's sent with no row, changes the row with both, and removes it with nothing sent.
type Change = { kind: Kind; row: Row | null; sent: Sent | null };

const isGone = (error: unknown) =>
  error instanceof ApiError && error.status === 404 && error.code === "not_found";

export type MemberSaves = ReturnType<typeof useMemberSaves>;

export function useMemberSaves() {
  const { saves, ...rest } = useSaves("members", useChange());
  const last = saves.at(-1);
  const { row, kind } = last?.variables ?? {};
  const gone = row && isGone(last?.error) ? row : null; // someone else has removed it
  let failure: string | null = null;
  if (last?.error) {
    const { error } = last;
    const uses = row && kind && error instanceof ApiError ? inUse(kind, row.name, error.uses) : null;
    if (gone) failure = `${gone.name} has already been removed.`;
    else if (noAnswer(error)) failure = "Duckets didn't answer, so this may not be saved.";
    else failure = uses ?? serverWords(error);
  }
  return { ...rest, last, gone: gone !== null, failure };
}

// Answers with the row as the server has it. When no answer comes the list is read again, and
// decides: it throws only if the change isn't there.
function useChange() {
  const householdId = useHouseholdId();
  const queryClient = useQueryClient();

  return async ({ kind, row, sent }: Change): Promise<Row> => {
    const key = householdKey(householdId, kind);
    const rows = () => queryClient.getQueryData<Row[]>(key) ?? [];
    const before = rows().map(({ id }) => id);
    try {
      const answer = await api
        .household(householdId)
        .send<Row | undefined>(
          sent ? (row ? "PUT" : "POST") : "DELETE",
          row ? `/${kind}/${row.id}` : `/${kind}`,
          sent ?? undefined,
        );
      if (sent && !answer) throw new Error("Duckets' answer is empty");
      const saved = sent ? answer : null;
      await queryClient.cancelQueries({ queryKey: key });
      queryClient.setQueryData<Row[]>(key, (now) => {
        // The list may have been read since the server saved it.
        if (!row) return saved ? now && [...now.filter(({ id }) => id !== saved.id), saved] : now;
        return now?.flatMap((each) => (each.id !== row.id ? [each] : saved ? [saved] : []));
      });
      // Someone else may have changed it before a slow answer came. The save doesn't wait for this.
      void queryClient.invalidateQueries({ queryKey: key });
      return (saved ?? row)!;
    } catch (error) {
      if (!noAnswer(error) && !isGone(error)) throw error;
      const read = await refetchAfterWrite(queryClient, key).catch(() => false);
      if (!read || isGone(error)) throw error;
      if (!sent) {
        if (row && !rows().some(({ id }) => id === row.id)) return row;
        throw error;
      }
      const found = rows().find(
        (each) => (row ? each.id === row.id : !before.includes(each.id)) && holds(each, sent),
      );
      if (!found) throw error;
      return found;
    }
  };
}
