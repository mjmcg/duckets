type JsonCredential = {
  id: string;
  rawId: string;
  type: string;
  authenticatorAttachment?: string;
  clientExtensionResults?: Record<string, unknown>;
  response: Record<string, unknown>;
};

export type RegistrationJSON = JsonCredential;
export type AuthenticationJSON = JsonCredential;

type JsonOptions = Record<string, unknown> & { challenge_id: string };

const extensionBuffers = new Set([
  "blob",
  "credBlob",
  "first",
  "second",
  "salt",
  "salt1",
  "salt2",
  "write",
]);

export function passkeysNeedAName(hostname: string): boolean {
  return /^\d{1,3}(?:\.\d{1,3}){3}$/u.test(hostname) || hostname.includes(":");
}

function decodeBase64Url(value: string): ArrayBuffer {
  const normalized = value.replace(/-/g, "+").replace(/_/g, "/");
  const binary = atob(`${normalized}${"=".repeat((4 - normalized.length % 4) % 4)}`);
  const bytes = Uint8Array.from(binary, (character) => character.charCodeAt(0));
  return bytes.buffer;
}

type BinaryValue = ArrayBuffer | ArrayBufferView;

function binaryValue(value: unknown): value is BinaryValue {
  return value instanceof ArrayBuffer || ArrayBuffer.isView(value);
}

function encodeBase64Url(value: BinaryValue): string {
  const bytes =
    value instanceof ArrayBuffer
      ? new Uint8Array(value)
      : new Uint8Array(value.buffer, value.byteOffset, value.byteLength);
  let binary = "";
  for (const byte of bytes) binary += String.fromCharCode(byte);
  return btoa(binary)
    .replace(/\+/g, "-")
    .replace(/\//g, "_")
    .replace(/=+$/u, "");
}

function decodeExtensions(value: unknown): unknown {
  if (Array.isArray(value)) return value.map(decodeExtensions);
  if (typeof value !== "object" || value === null) return value;

  return Object.fromEntries(
    Object.entries(value).map(([key, child]) => [
      key,
      typeof child === "string" && extensionBuffers.has(key)
        ? decodeBase64Url(child)
        : decodeExtensions(child),
    ]),
  );
}

function publicKeyOptions(options: JsonOptions): Record<string, unknown> {
  const { challenge_id: _challengeId, ...copy } = options;
  const publicKey = { ...copy };
  if (typeof publicKey.challenge === "string") {
    publicKey.challenge = decodeBase64Url(publicKey.challenge);
  }

  if (typeof publicKey.user === "object" && publicKey.user !== null) {
    const user = { ...(publicKey.user as Record<string, unknown>) };
    if (typeof user.id === "string") user.id = decodeBase64Url(user.id);
    publicKey.user = user;
  }

  for (const key of ["excludeCredentials", "allowCredentials"]) {
    if (!Array.isArray(publicKey[key])) continue;
    publicKey[key] = publicKey[key].map((descriptor: unknown) => {
      if (typeof descriptor !== "object" || descriptor === null) return descriptor;
      const copyDescriptor = { ...(descriptor as Record<string, unknown>) };
      if (typeof copyDescriptor.id === "string") {
        copyDescriptor.id = decodeBase64Url(copyDescriptor.id);
      }
      return copyDescriptor;
    });
  }

  if ("extensions" in publicKey) {
    publicKey.extensions = decodeExtensions(publicKey.extensions);
  }
  return publicKey;
}

function jsonValue(value: unknown): unknown {
  if (binaryValue(value)) return encodeBase64Url(value);
  if (Array.isArray(value)) return value.map(jsonValue);
  if (typeof value === "object" && value !== null) {
    return Object.fromEntries(
      Object.entries(value).map(([key, child]) => [key, jsonValue(child)]),
    );
  }
  return value;
}

function credentialJson(credential: PublicKeyCredential): JsonCredential {
  const response = credential.response as unknown as Record<string, unknown>;
  const serializedResponse: Record<string, unknown> = {
    clientDataJSON: encodeBase64Url(response.clientDataJSON as BinaryValue),
  };
  if (binaryValue(response.attestationObject)) {
    serializedResponse.attestationObject = encodeBase64Url(response.attestationObject);
  }
  if (binaryValue(response.authenticatorData)) {
    serializedResponse.authenticatorData = encodeBase64Url(response.authenticatorData);
  }
  if (binaryValue(response.signature)) {
    serializedResponse.signature = encodeBase64Url(response.signature);
  }
  if ("userHandle" in response) {
    serializedResponse.userHandle =
      response.userHandle === null ? null : encodeBase64Url(response.userHandle as BinaryValue);
  }
  if (
    "getTransports" in response &&
    typeof response.getTransports === "function"
  ) {
    serializedResponse.transports = response.getTransports();
  }

  const result: JsonCredential = {
    id: credential.id,
    rawId: encodeBase64Url(credential.rawId),
    type: credential.type,
    response: serializedResponse,
  };
  if (credential.authenticatorAttachment !== null) {
    result.authenticatorAttachment = credential.authenticatorAttachment;
  }
  if (typeof credential.getClientExtensionResults === "function") {
    result.clientExtensionResults = jsonValue(
      credential.getClientExtensionResults(),
    ) as Record<string, unknown>;
  }
  return result;
}

export async function createPasskey(options: JsonOptions): Promise<RegistrationJSON> {
  const credential = await navigator.credentials.create({
    publicKey: publicKeyOptions(options) as unknown as PublicKeyCredentialCreationOptions,
  });
  if (credential === null) throw new Error("Passkey creation was cancelled");
  return credentialJson(credential as PublicKeyCredential);
}

export async function getPasskey(
  options: JsonOptions,
  signal?: AbortSignal,
): Promise<AuthenticationJSON> {
  const credential = await navigator.credentials.get({
    publicKey: publicKeyOptions(options) as unknown as PublicKeyCredentialRequestOptions,
    signal,
  });
  if (credential === null) throw new Error("Passkey sign-in was cancelled");
  return credentialJson(credential as PublicKeyCredential);
}
