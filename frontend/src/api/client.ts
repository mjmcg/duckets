import { isPublicAuthPath, signInPath } from "../auth/navigation";

type MutationMethod = "POST" | "PUT" | "PATCH" | "DELETE";

export const authChangeStorageKey = "duckets.authChange";

export class ApiError extends Error {
  constructor(
    public readonly status: number,
    public readonly code: string,
    message: string,
    public readonly retryAfter: number | null = null,
    public readonly ticket: string | null = null,
    // What still uses the thing a 409 `in_use` wouldn't remove, and how many of each.
    public readonly uses: Readonly<Record<string, number>> = {},
  ) {
    super(message);
    this.name = "ApiError";
  }
}

export type FileMistake = { line: number; message: string };

// A holdings file the server won't take. `lines` can be only the first of `total`.
export class FileMistakes extends ApiError {
  constructor(
    status: number,
    code: string,
    message: string,
    public readonly lines: FileMistake[],
    public readonly total: number,
  ) {
    super(status, code, message);
  }
}

function fileMistakes(status: number, detail: object): Pick<FileMistakes, "lines" | "total"> | null {
  const { code, lines, total } = detail as Record<string, unknown>;
  if (status !== 422 || code !== "invalid_snapshot") return null;
  if (!Array.isArray(lines) || !Number.isInteger(total)) return null;
  const known = lines.every(
    (each) => Number.isInteger(each?.line) && typeof each.message === "string",
  );
  return known ? { lines, total: total as number } : null;
}

// Made only by `needed` in ConfirmDialog, so no name goes into the words as it is.
export type ConfirmationWords = string & { readonly madeByNeeded: true };

export type ConfirmationRequest = {
  handled: boolean;
  what?: ConfirmationWords; // completes "This is needed to …"
  resolve: () => void;
  reject: (error: unknown) => void;
};

type PendingRequest = { cancelled: boolean };

const pendingRequests = new Set<PendingRequest>();
const pageLeavingListeners = new Set<() => void>();
let leaving = false;

function beginLeaving(): void {
  if (leaving) return;
  leaving = true;
  for (const request of pendingRequests) request.cancelled = true;
  discardPendingConfirmation();
  for (const listener of [...pageLeavingListeners]) listener();
}

export function isPageLeaving(): boolean {
  return leaving;
}

export function subscribeToPageLeaving(listener: () => void): () => void {
  pageLeavingListeners.add(listener);
  return () => {
    pageLeavingListeners.delete(listener);
  };
}

export const pageNavigation = {
  leave(): void {
    beginLeaving();
  },

  assign(path: string): void {
    window.location.assign(path);
  },

  reload(): void {
    beginLeaving();
    window.location.reload();
  },

  load(path?: string): void {
    if (leaving) return;
    let destination: { path: string; sameDocument: boolean } | undefined;
    if (path !== undefined) {
      const url = new URL(path, window.location.href);
      if (url.origin !== window.location.origin) {
        throw new Error("Page navigation must stay on the current origin");
      }
      const current = `${window.location.pathname}${window.location.search}`;
      const checkedPath = `${url.pathname}${url.search}`;
      destination = {
        path: checkedPath,
        sameDocument: checkedPath === current,
      };
    }

    beginLeaving();
    if (destination === undefined || destination.sameDocument) {
      pageNavigation.reload();
    } else {
      pageNavigation.assign(destination.path);
    }
  },
};

let pendingConfirmation:
  | { promise: Promise<void>; reject: (error: unknown) => void }
  | undefined;
let authChangeSequence = 0;

// Who the page was loaded for. A tab can stay open while someone else signs in from another one.
let pagePerson: string | null = null;

export function setPagePerson(id: string | null): void {
  pagePerson = id;
}

function changeHeaders(contentType: string): Record<string, string> {
  return {
    "X-Duckets-Request": "1",
    "Content-Type": contentType,
    ...(pagePerson === null ? {} : { "X-Duckets-Person": pagePerson }),
  };
}

function retryAfter(response: Response): number | null {
  const raw = response.headers.get("Retry-After");
  if (raw === null) return null;
  if (/^\d+$/.test(raw)) return Number(raw);

  const date = Date.parse(raw);
  if (Number.isNaN(date)) return null;
  return Math.max(0, Math.ceil((date - Date.now()) / 1000));
}

async function responseError(response: Response): Promise<ApiError> {
  let payload: unknown;
  try {
    payload = await response.json();
  } catch {
    payload = undefined;
  }

  if (typeof payload === "object" && payload !== null && "error" in payload) {
    const detail = payload.error;
    if (
      typeof detail === "object" && detail !== null &&
      "code" in detail && typeof detail.code === "string" &&
      "message" in detail && typeof detail.message === "string"
    ) {
      const mistakes = fileMistakes(response.status, detail);
      if (mistakes) {
        const { lines, total } = mistakes;
        return new FileMistakes(response.status, detail.code, detail.message, lines, total);
      }
      const ticket =
        detail.code === "code_needed" &&
        "ticket" in payload &&
        typeof payload.ticket === "string"
          ? payload.ticket
          : null;
      const uses =
        response.status === 409 &&
        detail.code === "in_use" &&
        "uses" in detail &&
        typeof detail.uses === "object" &&
        !Array.isArray(detail.uses)
          ? Object.fromEntries(
              Object.entries(detail.uses ?? {}).filter(
                (use): use is [string, number] => Number.isInteger(use[1]) && use[1] > 0,
              ),
            )
          : {};
      return new ApiError(
        response.status,
        detail.code,
        detail.message,
        retryAfter(response),
        ticket,
        uses,
      );
    }
  }

  return new ApiError(
    response.status,
    `http_${response.status}`,
    `HTTP ${response.status}`,
    retryAfter(response),
  );
}

let visit = 0;
let visitPath: string | undefined;

export function noteVisit(pathname: string): void {
  if (pathname === visitPath) return;
  visitPath = pathname;
  visit += 1;
}

// Says whether the visit open now is still open. The address also covers a move not yet drawn.
export function watchPage(): () => boolean {
  const startedOn = window.location.pathname;
  const startedVisit = visit;
  return () => visit === startedVisit && window.location.pathname === startedOn;
}

export function discardPendingConfirmation(): void {
  const pending = pendingConfirmation;
  pendingConfirmation = undefined;
  pending?.reject(new Error("Confirmation discarded"));
}

export function publishAuthChange(): void {
  if (typeof window === "undefined") return;
  authChangeSequence += 1;
  try {
    window.localStorage.setItem(
      authChangeStorageKey,
      `${Date.now()}:${authChangeSequence}`,
    );
  } catch (error) {
    console.warn("Duckets could not notify other tabs of the sign-in change", error);
  }
}

function requireOpenPage(): void {
  if (leaving) throw new Error("Page is leaving");
}

function requireActiveRequest(request: PendingRequest): void {
  if (request.cancelled) throw new Error("Page load started");
}

export function requestConfirmation(what?: ConfirmationWords): Promise<void> {
  if (leaving) return Promise.reject(new Error("Page is leaving"));
  // One confirmation, one action: another while it's open is answered as if cancelled.
  if (pendingConfirmation) return Promise.reject(new Error("Confirmation cancelled"));
  const stillThere = watchPage();

  let settleResolve!: () => void;
  let settleReject!: (error: unknown) => void;
  const base = new Promise<void>((resolve, reject) => {
    settleResolve = resolve;
    settleReject = reject;
  });
  let promise!: Promise<void>;
  promise = base
    .then(() => {
      // An approval can arrive before the new page is drawn and closes the dialog.
      if (!stillThere()) throw new Error("Confirmation discarded");
    })
    .finally(() => {
      if (pendingConfirmation?.promise === promise) pendingConfirmation = undefined;
    });
  pendingConfirmation = { promise, reject: settleReject };

  const detail: ConfirmationRequest = {
    handled: false,
    what,
    resolve: settleResolve,
    reject: settleReject,
  };
  window.dispatchEvent(new CustomEvent("duckets:confirm-required", { detail }));
  if (!detail.handled) {
    settleReject(new Error("No confirmation dialog is available"));
  }
  return promise;
}

function redirectAfterSignedOut(): void {
  publishAuthChange();
  if (typeof window === "undefined") return;

  window.dispatchEvent(new CustomEvent("duckets:signed-out"));
  const currentPath = `${window.location.pathname}${window.location.search}${window.location.hash}`;
  pageNavigation.load(
    isPublicAuthPath(window.location.pathname)
      ? currentPath
      : signInPath(currentPath, window.location.origin),
  );
}

async function request<T>(
  path: string,
  init?: RequestInit,
  allowConfirmation = true,
  what?: ConfirmationWords,
): Promise<T> {
  requireOpenPage();
  const stillThere = watchPage();
  const pending: PendingRequest = { cancelled: false };
  pendingRequests.add(pending);
  try {
    const response = await fetch(path, init);
    requireActiveRequest(pending);
    if (!response.ok) {
      const error = await responseError(response);
      requireActiveRequest(pending);
      // `sign_in_required`: the session ended part way through the request.
      if (
        error.status === 401 &&
        (error.code === "signed_out" || error.code === "sign_in_required")
      ) {
        redirectAfterSignedOut();
        throw error;
      }
      // Nothing was done. Other tabs aren't told: they may be the new person's own.
      if (error.status === 409 && error.code === "person_changed") {
        pageNavigation.load();
        throw error;
      }
      if (
        allowConfirmation &&
        error.status === 403 &&
        error.code === "confirm_required" &&
        // No dialog for a page the person has already left.
        stillThere()
      ) {
        try {
          await requestConfirmation(what);
        } catch (confirmationError) {
          if (confirmationError instanceof ApiError) throw confirmationError;
          throw error;
        }
        requireActiveRequest(pending);
        return request<T>(path, init, false);
      }
      throw error;
    }
    const text = await response.text();
    requireActiveRequest(pending);
    if (text.trim() === "") return undefined as T;
    return JSON.parse(text) as T;
  } finally {
    pendingRequests.delete(pending);
  }
}

export function resetPageNavigationForTests(): void {
  if (import.meta.env.MODE !== "test") {
    throw new Error("Page navigation can only reset in tests");
  }
  leaving = false;
  visit = 0;
  visitPath = undefined;
  pagePerson = null;
  pendingRequests.clear();
  discardPendingConfirmation();
  for (const listener of [...pageLeavingListeners]) listener();
}

function checkHouseholdId(id: string): void {
  if (!id || id === "." || id === "..") {
    throw new Error("Household id must name one path segment");
  }
}

export function containedPath(prefix: string, path: string): string {
  if (!path.startsWith("/")) throw new Error("Household paths must start with /");
  if (path.includes("\\") || /%(?:2f|5c)/i.test(path)) {
    throw new Error("Household paths cannot contain traversal or encoded separators");
  }

  const url = new URL(prefix + path, "http://duckets.invalid");
  if (url.pathname !== prefix && !url.pathname.startsWith(`${prefix}/`)) {
    throw new Error("Household path leaves its household");
  }
  return `${url.pathname}${url.search}${url.hash}`;
}

export const api = {
  get<T>(path: string): Promise<T> {
    return request<T>(path);
  },

  // `what` completes "This is needed to …", for a request the server may ask to confirm.
  send<T>(
    method: MutationMethod,
    path: string,
    body?: unknown,
    what?: ConfirmationWords,
  ): Promise<T> {
    const headers = changeHeaders("application/json");
    // Whoever is signed in is signed out.
    if (path === "/api/auth/sign-out") delete headers["X-Duckets-Person"];
    const init = { method, headers, body: body === undefined ? undefined : JSON.stringify(body) };
    return request<T>(path, init, true, what);
  },

  household(id: string) {
    checkHouseholdId(id);
    const prefix = `/api/households/${encodeURIComponent(id)}`;

    return {
      get<T>(path: string): Promise<T> {
        return request<T>(containedPath(prefix, path));
      },

      send<T>(method: MutationMethod, path: string, body?: unknown): Promise<T> {
        return api.send<T>(method, containedPath(prefix, path), body);
      },

      // A holdings file, as its bytes.
      upload<T>(path: string, bytes: ArrayBuffer): Promise<T> {
        return request<T>(containedPath(prefix, path), {
          method: "POST",
          headers: changeHeaders("text/csv"),
          body: bytes,
        });
      },
    };
  },
};
