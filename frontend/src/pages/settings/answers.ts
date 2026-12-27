import { ApiError } from "../../api/client";

const answerWithin = 15_000;

// Stops waiting after 15 seconds. The request goes on, and what it saves later is saved.
export function answered<T>(request: Promise<T>): Promise<T> {
  let timer: ReturnType<typeof setTimeout>;
  const tooLong = new Promise<never>((_, reject) => {
    timer = setTimeout(() => reject(new Error("Duckets didn't answer")), answerWithin);
  });
  return Promise.race([request, tooLong]).finally(() => clearTimeout(timer));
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
