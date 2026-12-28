import {
  type MutationState,
  useMutation,
  useMutationState,
  useQueryClient,
} from "@tanstack/react-query";
import { useEffect, useState } from "react";
import { ApiError } from "../../api/client";
import { householdKey, useHouseholdId } from "../../households/HouseholdContext";

const answerWithin = 15_000;

export const NOT_YET = "Duckets hasn't answered yet. This may still be saved.";

type Save<What, Saved> = MutationState<Saved, Error, What> & { id: number; of: unknown };

// A household's saves, one at a time. They're kept outside the page: one that's started goes on,
// and everything that saves waits for it, though they leave the page and come back.
export function useSaves<What, Saved>(of: string, send: (what: What) => Promise<Saved>) {
  const queryClient = useQueryClient();
  const household = householdKey(useHouseholdId());
  const { mutate } = useMutation({
    mutationKey: [...household, of],
    mutationFn: send,
    networkMode: "always", // or one made offline is kept, and sent later
  });
  const all = useMutationState<Save<What, Saved>>({
    filters: { mutationKey: household },
    select: ({ mutationId: id, options, state }) => ({
      ...state,
      id,
      of: options.mutationKey?.at(-1),
    }),
  });
  const going = all.find(({ status }) => status === "pending");
  const ended = all.filter(({ status }) => status !== "pending").at(-1)?.id ?? 0;
  const [said, setSaid] = useState(ended);
  const [late, setLate] = useState<number>();

  useEffect(() => {
    if (!going) return;
    const left = going.submittedAt + answerWithin - Date.now();
    const timer = setTimeout(() => setLate(going.id), Math.max(left, 0));
    return () => clearTimeout(timer);
  }, [going?.id]);

  return {
    // This page's own, the last one last, without those that ended before it was opened.
    saves: all.filter((save) => save.of === of && save.id > said),
    waiting: going !== undefined,
    late: going !== undefined && going.id === late, // no answer in 15 seconds
    start(what: What) {
      if (!queryClient.isMutating({ mutationKey: household })) mutate(what);
    },
    // How the last one went has been said.
    forget: () => setSaid(ended),
  };
}

// Whether it's unknown what was saved. After any other refusal nothing was: Duckets answered, with
// a code of its own.
export function noAnswer(error: unknown): boolean {
  if (!(error instanceof ApiError) || error.status === 500) return true;
  return error.status > 500 && error.code === `http_${error.status}`;
}

// The server's words for a refusal. An answer that isn't Duckets' own has none to show.
export function serverWords(error: unknown): string {
  return error instanceof ApiError && !error.code.startsWith("http_")
    ? error.message
    : "That didn't save. Try again.";
}
