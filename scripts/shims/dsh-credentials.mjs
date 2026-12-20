// Minimal compatibility surface used by the bundled channel-pack.
// dsh-credentials-local owns persistence. The pack only needs a stable
// reference key for ctx.credentials.get/resolve/set calls.
export function credentialRef(value) {
  return String(value ?? '')
}
