"""Reviewed whole-module AST upgrades; applied to historical source only.

None is listed. Every earlier upgrade admitted only sources recorded before the Linux
bridge, which restore only with their own release (docs/restore-compatibility.md).
A new upgrade must name an exact old module AST and an exact historical full-source
fingerprint, and must never normalize the current side.
"""


def refuses_frozen_model(source_hash, model):
    """Whether a run recorded at this source on this frozen model must not restore here.
    No source lists a refused model."""
    return False


def upgrade_historical_manifest(manifest, source_hash, *, preserved_provider=None):
    """The historical execution manifest after its source's upgrades. No source has one,
    so the manifest is returned unchanged."""
    return dict(manifest)
