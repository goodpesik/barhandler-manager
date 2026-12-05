"""Public ed25519 keys trusted to sign Device Handler releases.

Each value is the base64 of the raw 32-byte public key. Only public halves
live here: `dh-ci-1` is used by the publish workflow, `dh-recovery-1` is
kept offline by the owner for an emergency release after a CI key leak.

Keep TRUSTED_KEYS a plain dict literal of strings: the verifier CLI and the
installers read it with ast.literal_eval, without importing this module.
"""

TRUSTED_KEYS = {
    "dh-ci-1": "E7lcjm6nTOsSsEK0h+M2QI/Vch02ev0fX8cGAI3KNmk=",
    "dh-recovery-1": "4jZsLlq+kDBOHi81zvKZGYH2NItugxRmXN/E7tE2D8k=",
}
