import { afterEach, expect, test, vi } from "vitest";
import { createPasskey, getPasskey, passkeysNeedAName } from "./webauthn";

afterEach(() => vi.unstubAllGlobals());

test("a passkey request gives the browser the signal that ends it", async () => {
  const get = vi.fn(async (_options: CredentialRequestOptions) => null);
  vi.stubGlobal("navigator", { credentials: { get } });
  const abort = new AbortController();

  await expect(
    getPasskey({ challenge_id: "made-up", challenge: "AQID" }, abort.signal),
  ).rejects.toThrow("Passkey sign-in was cancelled");

  expect(get.mock.calls[0]?.[0].signal).toBe(abort.signal);
});

test("making a passkey gives the browser the signal that ends it", async () => {
  const create = vi.fn(async (_options: CredentialCreationOptions) => null);
  vi.stubGlobal("navigator", { credentials: { create } });
  const abort = new AbortController();

  await expect(
    createPasskey({ challenge_id: "made-up", challenge: "AQID" }, abort.signal),
  ).rejects.toThrow("Passkey creation was cancelled");

  expect(create.mock.calls[0]?.[0].signal).toBe(abort.signal);
});

test.each(["127.0.0.1", "192.0.2.10", "::1", "2001:db8::1"])(
  "an IP host %s needs a passkey name",
  (hostname) => {
    expect(passkeysNeedAName(hostname)).toBe(true);
  },
);

test.each(["duckets.local", "localhost", "ducketshome.test"])(
  "a named host %s can use passkeys subject to the server's origin check",
  (hostname) => {
    expect(passkeysNeedAName(hostname)).toBe(false);
  },
);
