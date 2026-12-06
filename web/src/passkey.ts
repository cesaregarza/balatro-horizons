import type { LaunchOptions } from "./api/client";

function toBase64url(bytes: ArrayBuffer): string {
  let text = "";
  for (const byte of new Uint8Array(bytes)) text += String.fromCharCode(byte);
  return btoa(text).replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/, "");
}

function fromBase64url(value: string): ArrayBuffer {
  const text = atob(value.replace(/-/g, "+").replace(/_/g, "/").padEnd(Math.ceil(value.length / 4) * 4, "="));
  const bytes = new Uint8Array(text.length);
  for (let index = 0; index < text.length; index += 1) bytes[index] = text.charCodeAt(index);
  return bytes.buffer;
}

/** Asks the owner's passkey to sign the launcher's challenge, and returns its answer in the
 * standard JSON form the server checks. Call it first thing in a click handler: a phone
 * shows the passkey sheet only for a request made during the tap. A dismissed or failed
 * prompt rejects, and nothing is sent. */
export async function signWithPasskey(options: LaunchOptions): Promise<Record<string, unknown>> {
  const credential = await navigator.credentials.get({
    publicKey: {
      challenge: fromBase64url(options.challenge),
      rpId: options.rpId,
      allowCredentials: options.allowCredentials.map((item) => ({ type: item.type, id: fromBase64url(item.id) })),
      userVerification: options.userVerification,
      timeout: options.timeout,
    },
  });
  if (!(credential instanceof PublicKeyCredential)) throw new Error("NO_PASSKEY_ANSWER");
  const response = credential.response as AuthenticatorAssertionResponse;
  const rawId = toBase64url(credential.rawId);
  return {
    id: rawId,
    rawId,
    type: credential.type,
    response: {
      clientDataJSON: toBase64url(response.clientDataJSON),
      authenticatorData: toBase64url(response.authenticatorData),
      signature: toBase64url(response.signature),
      ...(response.userHandle ? { userHandle: toBase64url(response.userHandle) } : {}),
    },
    clientExtensionResults: credential.getClientExtensionResults(),
    ...(credential.authenticatorAttachment ? { authenticatorAttachment: credential.authenticatorAttachment } : {}),
  };
}
