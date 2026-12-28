const publicAuthPaths = ["/setup", "/sign-in", "/invite", "/reset"];

function decodedPathname(pathname: string): string | null {
  try {
    return decodeURIComponent(pathname);
  } catch {
    return null;
  }
}

export function isDecodablePath(pathname: string): boolean {
  return decodedPathname(pathname) !== null;
}

export function isPublicAuthPath(pathname: string): boolean {
  const decoded = decodedPathname(pathname);
  if (decoded === null) return false;
  const normalized = decoded.toLowerCase();
  return publicAuthPaths.some(
    (path) => normalized === path || normalized.startsWith(`${path}/`),
  );
}

export function safeNext(value: string | null, origin: string): string | null {
  if (
    !value?.startsWith("/") ||
    value.startsWith("//") ||
    value.startsWith("/\\") ||
    value.includes("\\") ||
    /[\u0000-\u001f\u007f]/.test(value) ||
    /%(?:2f|5c)/i.test(value)
  ) {
    return null;
  }

  let url: URL;
  try {
    url = new URL(value, origin);
  } catch {
    return null;
  }

  const decoded = decodedPathname(url.pathname);
  if (decoded === null) return null;
  const normalized = decoded.toLowerCase();

  if (
    url.origin !== origin ||
    decoded.startsWith("//") ||
    normalized === "/api" ||
    normalized.startsWith("/api/") ||
    isPublicAuthPath(url.pathname)
  ) {
    return null;
  }

  return `${url.pathname}${url.search}${url.hash}`;
}

export function signInPath(currentPath: string, origin: string): string {
  const next = safeNext(currentPath, origin) ?? "/";
  return `/sign-in?next=${encodeURIComponent(next)}`;
}
