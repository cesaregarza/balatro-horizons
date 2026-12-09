"""Whether any of some bytes holds a secret, as stored or in lower case. It imports nothing
from the package, so the plan, the run facts and the report can all screen with it."""


def leaks(data, secrets):
    """Whether any value of `data`, a mapping to bytes, holds any secret."""
    return any(secret and (secret.encode() in found or secret.lower().encode() in found.lower())
               for found in data.values() for secret in secrets)
