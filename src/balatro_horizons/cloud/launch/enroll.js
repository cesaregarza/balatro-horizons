// The enrollment page's one script: ask for the creation options with the terminal's code,
// create the passkey with user verification, and send its registration back as JSON.
"use strict";

const toBytes = (text) => Uint8Array.from(atob(text.replace(/-/g, "+").replace(/_/g, "/")), (c) => c.charCodeAt(0));
const toText = (buffer) => btoa(String.fromCharCode(...new Uint8Array(buffer))).replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/, "");

// Plain words for each refusal, with its code kept for the terminal and the guide.
const WORDS = {
  ENROLL_CODE_INVALID: "The code doesn't match the terminal's, or the ceremony has ended.",
  OWNER_REGISTRATION_INVALID: "The new passkey failed a check",
  ORIGIN_FORBIDDEN: "The ceremony refused a request from this page's address.",
};
const CHECKS = {
  shape: "its answer wasn't in the form a passkey gives",
  type: "it wasn't a passkey creation",
  challenge: "it answered another challenge",
  origin: "it came from another address",
  rp_id: "it was made for another site",
  user_present: "the device didn't confirm you were there",
  user_verified: "the device didn't verify you with Face ID or its passcode",
  attestation: "its registration didn't verify",
};

async function post(path, body) {
  const response = await fetch(path, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) });
  const data = await response.json().catch(() => ({}));
  if (!response.ok) {
    const words = WORDS[data.error] || "The request failed.";
    throw new Error(data.check ? `${words}: ${CHECKS[data.check] || data.check}. (${data.error})` : `${words} (${data.error || response.status})`);
  }
  return data;
}

document.getElementById("enroll").addEventListener("submit", async (event) => {
  event.preventDefault();
  const result = document.getElementById("result");
  const code = document.getElementById("code").value.trim();
  result.removeAttribute("role");
  try {
    const options = await post("/enroll/options", { code });
    const credential = await navigator.credentials.create({ publicKey: {
      ...options, challenge: toBytes(options.challenge), user: { ...options.user, id: toBytes(options.user.id) },
    } });
    const registration = {
      id: credential.id, rawId: toText(credential.rawId), type: credential.type,
      response: { clientDataJSON: toText(credential.response.clientDataJSON), attestationObject: toText(credential.response.attestationObject) },
      clientExtensionResults: credential.getClientExtensionResults(),
    };
    await post("/enroll/register", { code, credential: registration });
    result.setAttribute("role", "status");
    result.textContent = "Passkey created. Go back to the terminal to confirm it.";
  } catch (error) {
    result.setAttribute("role", "alert");
    const dismissed = error instanceof DOMException && error.name === "NotAllowedError";
    result.textContent = `Nothing was enrolled. ${dismissed ? "The passkey prompt was dismissed or couldn't verify you." : error.message}`;
  }
});
