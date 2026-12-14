# Older-run source compatibility

Restore resolves each saved checkpoint/protocol source hash to immutable Git
source, verifies the full historical fingerprint, and compares it with the
current executor. Historical code is parsed as data, never imported or executed.
Missing history, unmatched behavior changes, retired interfaces or missing frozen
snapshots refuse admission. An older source that matches also still requires the
`restore-source-v1` receipt, operator acceptance, the current native
release/environment gate and one checked replay; a source comparison is not a
native replay pass.

## Identity coverage

Native game, observation, action, storage and contract files plus
`evidence/continuation_probe.py` are compared byte-for-byte. For synthetic
parents, `game/fake.py` is also compared byte-for-byte. It is excluded only for
native parents because that simulator does not execute native games.

Every other Python file covered by the full implementation fingerprint is
compared by whole-module AST, including all harness/provider/context code,
configuration, **every** service method, branch/budget/restore orchestration,
spending ledgers and evidence code (recovery, provenance, lock, certification
and collectors). No service entry points or method bodies are dropped.
AST comparison ignores comments and formatting; docstrings and executable
statements remain significant. Files outside the full implementation fingerprint,
such as the web/API presentation layer, are not an execution-compatibility claim.

The only fingerprinted Python exclusions from both comparison layers are:

- `evidence/compatibility.py`: the current receipt admission and validation policy.
- `evidence/execution_identity.py`: the current comparison algorithm and selectors.
- `evidence/identity_migrations.py`: the reviewed migration catalogue, empty since
  the cut below.

Those three define compatibility itself, rather than historical gameplay. Their
exact bytes are still pinned by the receipt's full **current** implementation
hash, and changing any of them invalidates existing receipts. They require code
review, not a claim of equivalence with their historical versions.

## Runs recorded before the Linux bridge

On 2026-12-04 the operator accepted the recommendation that runs recorded before
the Linux bridge restore only with the release that recorded them. The bridge
changed the native layer, so no earlier source matches the current native
manifest, and Restore and budget continuation refuse those runs with
`RESTORE_SOURCE_INCOMPATIBLE`; the certified `68fe9fa` is one of them. Every
upgrade group admitted only earlier sources, so all eight were retired with their
tests: the original catalogue and its additions, funding controls, the frozen run
configuration, the provider addition, workspace routing, the native run gate, the
model tables and the named terminals.

## Changes without a migration

### Validated deck and stake at freeze: no migration

Freezing refuses a deck or stake outside `run_options.json` with
`UNKNOWN_DECK` or `UNKNOWN_STAKE`, and new runs are refused the same way before
an episode is created. This edits two execution modules,
`harness/context/freeze.py` and `service.py`. The membership test and refusal
live in `freeze.py`, so source identity covers the decision itself: editing it
changes the implementation fingerprint. `run_configuration.py` only loads the
allowed names from `run_options.json`, which the fingerprint does not cover. That
file is read when `run_configuration.py` is first imported, so a malformed file
prevents import everywhere, Restore included. A valid edit changes only which
names new roots may use, because restore and continuations reuse their frozen,
already-validated selection. No upgrade group admits older sources across it.
Checkpoints from `0aec480`, whose recorded `implementation_hash` is
`3af9c75c…`, are refused with `RESTORE_SOURCE_INCOMPATIBLE`. Earlier deployed
sources use retired interfaces, and no run was started on a deployment of
`0aec480`, so a migration would have no consumer.

### Evidence collectors after #67/#68: no migration

PR #69 added `evidence/collect/configurations.py` and `evidence/configurations.py`
and changed `evidence/stages.py`. No episode executes these evidence collectors,
but they are inside the implementation fingerprint, so checkpoints recorded at the
#67/#68 source `8c2e8503…`, the full fingerprint of both `94c5752` and `2dfde43`,
are refused with `RESTORE_SOURCE_INCOMPATIBLE`. No checkpoint in the production
store was recorded at that source, so no upgrade group admits it: a migration
would have no consumer. Those two modules were later removed.

### Layered request layout: no migration

`layered_decision_v1` changes model-facing input (fields stated once in the kernel
and omitted from decision messages) and both provider wire formats (follow-up cache
breakpoints, OpenAI tool results as text blocks). Frozen `append_only_decision_v1`
snapshots are refused with `AGENT_PROTOCOL_CONTEXT_POLICY_CHANGED` and are never
rewritten. No upgrade group admits them: no production checkpoint was recorded
under `append_only_decision_v1` (the newest native run predates it), so a
migration would have no consumer.

### Claude and OpenAI cloud transport

The shared transport in `harness/transport/base.py` now routes both runtimes
through the game socket. The Claude and OpenAI transport modules also changed.
These files contribute to execution identity. No historical fingerprints,
protocols or checkpoint admission rules change. An earlier run still needs
its original compatible source or a separately verified receipt.

### OpenAI runtime behind the cloud model proxy: no migration

A cloud model run reaches its provider through the controller's model proxy (see
[the cloud runner](cloud-runner.md#model-runs)). This edits six execution modules:
`harness/transport/openai.py`, `harness/transport/openai_models.py`,
`harness/transport/__init__.py`, `harness/money.py`, `harness/provider.py` and
`config.py`. The OpenAI runtime can send through the proxy's unix socket and reads
a proxy refusal's code, and the proxy's `MODEL_RUN_CAP` ends an episode
`BUDGET_EXHAUSTED`. A model may carry a context window and a long-context tier, and
usage and the worst-case reservation are priced at the tier the request's input
falls in. The Luna preset carries both. Checkpoints recorded at earlier sources are
refused with `RESTORE_SOURCE_INCOMPATIBLE`. No upgrade group admits them: the
operator confirmed that no run was recorded on any commit after the Linux bridge
merged, so no checkpoint in the production store was recorded at a source between
the bridge and this change, and a migration would have no consumer. Cloud runs
don't change that: each cloud run's episode is imported into a store of its own,
apart from the production store.

### Fixture failure record: no migration

The fixture failure record changes three evidence collectors:
`evidence/collect/acceptance.py`, `evidence/collect/invalid.py` and
`evidence/collect/action_table.py`. No play run executes them, and the native
fingerprint, `218af12e…`, is unchanged. They are inside the full implementation
fingerprint, though, so checkpoints recorded at `aeac7ffa…`, the full fingerprint of
`2cfe9fb`, are refused with `RESTORE_SOURCE_INCOMPATIBLE`. No run has been authorized at
that source, so no run is known there, and a migration would have no consumer. The first
certify run was recorded at `b7300390…`, which the entry above already replaced; that
run's checkpoints were its evaluator fixtures', kept in its evidence archive.

## Receipt, branch scope and trust

The private receipt binds historical Git commits, original protocol hash, game
kind, native/execution identities and the exact current implementation. It is
revalidated at execution and carried into child checkpoints. Public restoration
metadata exposes only the historical commit-ID list in `source_revisions`,
not source paths, seeds, frozen configuration or private proof content.

Original protocol bytes keep their old source hash; the decision loop rejects
current source changing during execution. An ordinary branch directly from an
old-source root still fails `CHECKPOINT_IMPLEMENTATION_CHANGED`. A branch from
an admitted Restore child inherits its immutable proof and may continue under
the same validated compatibility contract; it does not rewrite the old root.

The proof assumes the local frozen protocol/configuration and checkpoint records
are trustworthy. Hash binding detects inconsistent or later changes; it does
**not** prove that historical code actually produced the original configuration.
An operator who forges internally consistent private records is outside this
trust boundary. Historical configuration is never validated by executing old code.

Compatible-update acceptance and paid execution authorization remain separate.
No parent record, checkpoint/release certificate, environment gate, model,
prompt, knowledge or original paid cap is rewritten. Only an explicit budget
intervention may set a different dollar limit for its child.
