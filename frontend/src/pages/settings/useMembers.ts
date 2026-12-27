import { useQuery, useQueryClient } from "@tanstack/react-query";
import { api, ApiError } from "../../api/client";
import { householdKey, refetchAfterWrite, useHouseholdId } from "../../households/HouseholdContext";
import { answered, noAnswer, serverWords } from "./answers";
import { holds, type Kind, type Row, type Sent } from "./memberRules";

export function useRows(kind: Kind) {
  const householdId = useHouseholdId();
  return useQuery({
    queryKey: householdKey(householdId, kind),
    queryFn: async () =>
      (await api.household(householdId).get<Record<Kind, Row[]>>(`/${kind}`))[kind],
  });
}

export const isGone = (error: unknown) =>
  error instanceof ApiError && error.status === 404 && error.code === "not_found";

export const whyNot = (error: unknown) =>
  noAnswer(error) ? "Duckets didn't answer, so this may not be saved." : serverWords(error);

// Adds what's sent with no row, changes the row with both, and removes it with nothing sent.
// Answers with the row as the server has it. When no answer comes the list is read again, and
// decides: it throws only if the change isn't there.
export function useChange() {
  const householdId = useHouseholdId();
  const queryClient = useQueryClient();

  return async (kind: Kind, row: Row | null, sent: Sent | null): Promise<Row> => {
    const key = householdKey(householdId, kind);
    const rows = () => queryClient.getQueryData<Row[]>(key) ?? [];
    const before = rows().map(({ id }) => id);
    try {
      const answer = await answered(
        api
          .household(householdId)
          .send<Row>(
            sent ? (row ? "PUT" : "POST") : "DELETE",
            row ? `/${kind}/${row.id}` : `/${kind}`,
            sent ?? undefined,
          ),
      );
      const saved = sent ? answer : null;
      await queryClient.cancelQueries({ queryKey: key });
      queryClient.setQueryData<Row[]>(key, (now = []) => {
        if (!row) return saved ? [...now, saved] : now;
        return now.flatMap((each) => (each.id !== row.id ? [each] : saved ? [saved] : []));
      });
      return (saved ?? row)!;
    } catch (error) {
      if (!noAnswer(error) && !isGone(error)) throw error;
      const read = await answered(refetchAfterWrite(queryClient, key)).catch(() => false);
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
