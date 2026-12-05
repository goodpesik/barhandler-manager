"""Public ed25519 keys trusted to sign Device Handler releases.

Each value is the base64 of the raw 32-byte public key. Only public halves
live here: `dh-ci-1` is used by the publish workflow, `dh-recovery-1` is
kept offline by the owner for an emergency release after a CI key leak.

Until the owner generates the real key pairs the values are placeholders.
A placeholder never decodes to a public key, so a build that still carries
one refuses every manifest (fail closed), and the CI signer refuses to sign.

Keep TRUSTED_KEYS a plain dict literal of strings: the verifier CLI and the
installers read it with ast.literal_eval, without importing this module.
"""

PLACEHOLDER_PREFIX = "REPLACE-WITH-"

TRUSTED_KEYS = {
    "dh-ci-1": "REPLACE-WITH-dh-ci-1-PUBLIC-KEY",
    "dh-recovery-1": "REPLACE-WITH-dh-recovery-1-PUBLIC-KEY",
}
