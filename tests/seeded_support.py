"""Seeded play runs in tests: made-up seeds, a private root beside the data directory, and
the controller's private records read back. The modules seeded play adds are imported where
they are used, so a tree without them fails a test's assertion rather than its collection."""

import json

from cloud_support import Cloud, cloud_settings
from pydantic import ValidationError

# Made-up seeds, never real ones.
SEEDS = [f"ZZSENTINEL{index:02d}" for index in range(8)]
# The engine areas a shop shows; the fake game's other phases show only the consumables.
SHOP_AREAS = ("shop", "vouchers", "packs", "consumables")


def engine_part(phase, seed):
    """The fake game's engine part, which it has none of, as the native engine reports one
    in `phase`: the seed it started and, empty, each area the Soul check reads there, so a
    seeded game plays to its end with no Soul and nothing it can't read."""
    areas = SHOP_AREAS if phase == "SHOP" else ("consumables",)
    return {"state": phase, "bh": {"rng": {"seed": seed}},
            **{name: {"cards": []} for name in areas}}


def settings_of(**overrides):
    """Settings as the controller validates them; a count the code still caps fails here."""
    try:
        return cloud_settings(**overrides)
    except ValidationError as error:
        raise AssertionError(f"settings refused: {error.errors()[0]['msg']}") from None


def private_root(tmp_path):
    root = tmp_path / "private"
    root.mkdir(mode=0o700)
    root.chmod(0o700)
    return root


def seed_file(tmp_path, seeds):
    path = tmp_path / "operator" / "seeds.json"
    path.parent.mkdir(exist_ok=True)
    path.write_text(json.dumps({"seeds": seeds}))
    path.chmod(0o600)
    return path


def seeded_cloud(tmp_path, workers, seeded=True, **overrides):
    """A cloud whose data directory holds the ledger, with room for `workers` live runs and
    their worst case, and a private root beside the data directory."""
    root = private_root(tmp_path)
    worst = 2 * 0.1
    private = {"seeded_root": str(root)} if seeded else {}
    settings = settings_of(**{"max_concurrent_workers": workers,
                              "infrastructure_budget_usd": workers * worst + 0.01}
                           | private | overrides)
    return Cloud(tmp_path / "data" / "cloud", settings=settings), root


class Watched:
    """Counts every read of the ledger's run records."""

    def __init__(self, ledger):
        self.reads = []
        for name in ("get", "runs", "read"):
            setattr(ledger, name, self.counted(name, getattr(ledger, name)))

    def counted(self, name, read):
        def call(*arguments, **options):
            self.reads.append(name)
            return read(*arguments, **options)
        return call


def assert_nothing_touched(cloud, watched, calls_before):
    assert watched.reads == []
    assert cloud.provider.calls[calls_before:] == []
    assert cloud.git.commands == []
    assert cloud.transport.calls == []


def private_record(root, run_id):
    from balatro_horizons.cloud import seeded

    return seeded.seeded_run(root, run_id)


def bound(root, ref):
    from balatro_horizons.cloud import seeded

    return seeded.bound_seed(root, ref)
