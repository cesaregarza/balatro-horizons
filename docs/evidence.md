# Evidence

Native evidence is a bounded regression proof for one pinned Balatro runtime.
It does not establish model quality, optimal play, headless equivalence, or
support for untested decks, stakes, cards, bosses, or continuations. Calibration,
fixtures, and assisted branches are excluded from autonomous scores.
A fixed-seed opening check run (`bh cloud launch --kind check`) is never evidence.

## Plan and stages

Inspect the non-executing plan first:

```bash
uv run bh evidence plan
uv run bh evidence plan --gameplay-only
uv run bh evidence plan --resume-actions
uv run bh evidence plan --resume-certification
uv run bh evidence plan --connection-only
```

The cold plan has 12 physical launches and 22 resets on Windows, the sums of the
first four stage rows below. On Linux, `bh evidence plan --platform linux` shows 24:
its startup row also measures the profile-only pairs, 2 / 6 with `runtime-audit-pairs.json`. Functional collection reuses the retained process. The
gameplay-only plan (last row) does not certify restoration.

| Stage | Launches / resets | Evidence artifact |
| --- | --- | --- |
| startup profile stability | 2 / 4 | `runtime-audit-{stake}.json` |
| functional collection | 0 / 8 | `native-fixtures-final.json` |
| fresh-process restoration certification | 9 / 9 | `certificate-record-*.json` |
| branch restoration | 1 / 1 | `native-release.json` |
| gameplay collection only (alternative plan) | 1 / 8 | `native-gameplay-collection-*.json` |

Collectors use `EvaluatorSession` ownership, public actions, fresh journals,
handle issuers, and request IDs. Resume only a named stage with matching
prerequisites, and identify the episode when resuming
an action fixture using `bh evidence collect --from-stage "resumed functional
collection" --episode-id EPISODE_ID`. A stage name selects the remaining suffix;
it never turns missing prerequisite artifacts into completed evidence.
The resume plans report 11 launches / 16 resets for actions, or 11 / 11 for
certification. Selecting the gameplay-only stage requires `--gameplay-only`.

For an authorized connection-only check, use `bh native diagnose --connection
--config configs/smoke.yaml --report reports/verification/native-connection-UNIQUE.json`.
Its plan is one calibration launch and zero game resets. It requires clean
committed source, a matching pinned environment manifest/instrumentation, an
explicit session registration, and an idle runtime/port. It temporarily removes
only this checkout's registration to prove fail-closed RPC admission, restores
and refreshes it, and opens a new RPC subprocess against the same owned game.
The temporary rename leaves concurrent registration readers unconfigured. An
abrupt process kill during that window can leave registration absent: after the
diagnostic has ended and its owned game is cleaned up, explicitly register again
with `bh review session --apply` from the connected terminal. Do not refresh the
registration while the diagnostic is still running or restart the backend to
bypass this fail-closed window.
Cleanup stops only that launch identity. It neither simulates actual socket
destruction nor claims replay, gameplay, or capability certification. Every
attempt gets a new immutable source/environment-bound receipt, including failures;
no backend deployment, provider call, or certificate activation is performed.
Main-menu connection readiness is distinct from Lua's settled-gameplay flag:
an identity-verified, non-busy `MENU` response suffices for this zero-reset check.
The receipt records phase and gameplay readiness separately, without asserting
that a game action would be legal. Busy responses still fail the bounded wait.

```bash
uv run bh evidence collect
uv run bh evidence certify
uv run bh evidence publish
```

## Certification and scope

Certification compares public-state and private-continuation fingerprints across
at least three fresh processes. Seed-prefix certificates cover only their
recorded prefix and suffix; direct-save support is per checkpoint. `publish`
validates required artifacts and the schema-selected public export before
activating a pointer to immutable certificate records. A divergence leaves a
private artifact and failed immutable record; an old pass is never rewritten.
The failure artifact is `divergence-*.json`. Inspect its boundary summary with
`bh evidence inspect PATH --limit 20`; raw private divergence values stay private.
`private/capability-certificate.json` selects the active immutable certificate.
Seed-prefix failure aborts certification; direct-checkpoint failure is recorded
in `native-release.json` while the passing seed-prefix capability remains usable.
This three-pass certification is release evidence and remains separate from
ordinary recovery: a branch replays its recorded prefix once, checks public and
private state along the replay and at its target, then continues in that same
game process before any provider call.
Recovery requires the checkpoint's exact frozen implementation and protocol, or an explicit
run-level source-compatibility receipt as described below. Native evidence
reuse alone does not migrate an older run across a harness-source change.
The release collector's scripted branch is explicitly calibration-only and
still requires checkpoint replay evidence; it can bootstrap release evidence
without requiring the release certificate it is about to produce. That path
is not exposed by the ordinary branch API and cannot run a paid or human policy.

Every non-calibration launch needs a passed certificate matching the native
implementation hash, the environment lock (game executable, injector, bridge, full
mod tree and pins), the deck and stake, and the environment's platform. A
certificate without a platform counts as Windows, and a Linux lock has no bridge. The native implementation hash covers
`contracts.py`, `game/` (except `fake.py`), `observations/`, `actions/`, `storage/`
and `evidence/continuation_probe.py`, so a change to the layer that talks to the
game still needs new evidence. A certificate does not bind the rest of the
harness: prompts, policies, tools, the service, the workbench and other evidence
code can change without re-certification or `bh evidence reuse`, because they do
not change the game and code review covers them. A certificate without a native
implementation hash predates this split and still requires the full
implementation fingerprint. Run preflight, game creation, `bh doctor`,
`bh native diagnose` and recovery all apply this one check.

Filename classification alone cannot establish scope: the manifest's explicit
runtime/source scope and fingerprint must be checked. Absent evidence is named as skipped, never counted
as passing; a passed record naming a missing artifact fails as corrupt.
The launcher uses visible 16× game speed, without headless or fast/animation-skip
mode. New capability records explicitly report `gamespeed: 16`, `accelerated:
true`, and `fast: false`; they require matching native collection and replay
evidence, not relabelled 1× records. The live identity check refuses a missing or
different actual speed. Other speeds and headless/fast modes remain outside
this scope. Changing the pinned launcher/instrumentation does not migrate older
checkpoints or certify their restoration into the new environment.

For a committed runtime-only candidate, `bh deploy runtime --root CANDIDATE
--baseline PRIOR_RELEASE --backup NEW_LINUX_SNAPSHOT` prints a dry-run plan;
add `--apply` to update only `native/bridge.ps1` and matching
`native/patches/*.lua` instrumentation files. `--rollback` restores a partial or
complete update from that snapshot. The caller must stop the idle service and
hold the native worker lock before either operation, then restart and verify via
the normal native lifecycle. This command controls no system services.
It only replaces existing bridge/patch files: it does not add new patches,
install dependencies, or replay the bootstrap's other mod/endpoint/injector
edits. Use the bootstrap workflow for those changes.

### Older-run source compatibility

Run-level Restore requires an immutable child-only `restore-source-v1` receipt
for older source. See [the compatibility contract](restore-compatibility.md) for
the exact identity coverage, the restore cut, branch scope and trust boundary.
This is not a native pass or permission to rewrite any historical record.

Explicit replay certification checks the registered Windows connection at admission
and again under the native lock before each repetition. On Linux there is no
interop session, so it makes neither check; see [Linux](#linux). A recognized session
configuration/expiry error aborts without writing a failed certificate or
changing the selected checkpoint certificate. It is not replay evidence.
Other mid-replay transport failures remain conservatively failed evidence and
can disable a prior pass for the same mode; do not interpret them as a gameplay
divergence or automatically resend the action. Refresh registration before an
explicit retry. Competing worker admissions return `WORKER_BUSY` while replay
holds the worker reservation. [Issue #42](https://github.com/cesaregarza/balatro-horizons/issues/42)
tracks evidence-based classification of ambiguous transport loss before any
change to that conservative certificate-selection policy.

### Bounded interruption study

With explicit native-path authorization, `bh evidence plan --interruption-only`
describes at most seven launches: one unpaid initial-blind fixture, three fresh
seed-prefix comparisons, and one owned process each for deliberate divergence,
a bounded game hang, and post-send transport loss. Run it with
`bh evidence collect --interruption-only --report reports/verification/native-interruption-UNIQUE.json`.
The immutable receipt binds clean committed source, pinned runtime, scenario
order, identity, and cleanup. Stop on the first unexpected failure; there is no
automatic retry or uncertain-action resend. All fixture and raw state remains
private or excluded evaluator evidence, with zero provider calls.

The divergence row perturbs actual native inventory before comparing the
unchanged expected continuation hash; it is not a spontaneous restoration bug.
The hang row verifies the owned executable, PID, nonce and start time, then uses
an eight-second debugger hold with detach-on-helper-exit behavior. Transport
loss terminates only the existing RPC subprocess after one action write/flush;
accepted stdin bytes alone do not prove the game received or committed it.
The adapter's single request-status query supplies the observed status.

| Observed class | Interpretation and existing ordinary selection policy |
| --- | --- |
| Actual state mismatch | Proven divergence; retain private evidence, failed ordinary recheck can disable its mode's pass. |
| Committed request and matching settled state | Reconciled connection interruption; never resend the action. |
| Unknown request, timeout, EOF, or hung game without comparison | Unknown game outcome, not proven divergence; ordinary replay remains conservatively fail-closed. |
| Explicit registered-session error before a repetition | Abort before the next launch or certificate write; preserve the selected pointer. |

This collector uses the existing comparison functions but writes **no certificate
records or pointers**. It does not change the ordinary or separate probe policy.
Actual WSL socket expiry between repetitions is not exercised by this collector:
`actual_socket_expiry_tested` and `complete_issue42_acceptance` remain false.
Mocked expiry tests establish ordering only, not native socket-loss evidence.
The partial study cannot close #42.

The remaining row has its own nonexecuting plan, `bh evidence plan
--session-expiry-only`, and command:

```sh
bh evidence collect --session-expiry-only --fixture-report reports/verification/native-interruption-PRIOR.json --report reports/verification/native-session-expiry-UNIQUE.json
```

It requires additional explicit authorization for the Windows `wsl.exe` path.
One disposable command in the same distro reports its own interop socket; a
shared operator socket is refused before any game launch. At most **one** fresh
replay reuses the prior excluded fixture, only when its native identity, runtime,
configuration, collector and replay oracle are unchanged. Historical source
hashes are retained alongside the new source and prior-receipt digest, never
rewritten or promoted to a certificate.
Both native receipts are mode `0600`, stored under gitignored
`reports/verification/`, and are not included in public exports or published.

After the owned game closes, stdin requests normal exit of only the disposable
command. The collector must observe actual socket disappearance and the real
`WINDOWS_SESSION_EXPIRED` preflight before repetition two, with zero subsequent
launches. No socket is removed and no distribution or WSL VM is stopped. A
surviving socket or unexpected error fails the study without retry. Registration
bytes are restored in `finally`, the operator socket identity must remain intact,
and journal/certificate content is checked for changes. If an unexpected session
expiry prevents normal game cleanup, the restored operator session may stop only
the retained owned nonce; this is cleanup, never replay or action retry.
Hard-killing the collector
can still interrupt restoration: use `bh review session --apply` from an active
Windows-connected terminal before further work; do not retry a native suite.

The disposable child has an independent 180-second input deadline, but the
collector's 20-second exit wait does not signal or kill it. On
`DISPOSABLE_CHILD_EXIT_TIMEOUT`, an orphaned Windows `wsl.exe` command may survive
the collector. Operator cleanup requires identifying that **specific** invocation
in Windows process inspection by its checkout, module, and unique `--child`
argument, then closing only that command; never terminate all `wsl.exe` processes,
the distro, or the WSL VM. Receipt child/relay PIDs are Linux identities, not
Windows process IDs. If the invocation cannot be identified unambiguously, stop
for operator investigation rather than guessing or retrying.

Microsoft
[WSL source](https://github.com/microsoft/WSL/blob/56244fdb65508a4628c38865f0e2278f779b81f4/src/linux/init/init.cpp#L2166-L2171)
resets the relay's interop server before exit, but actual disappearance is an
observation requirement, not an assumption about the installed Windows version.
Only the combined passed receipts cover #42's classification matrix. They still
do not grant restoration certification, a live branch, or a release, and do not
change either certificate-selection policy.

### Cost-stopped continuation probes

A terminal budget boundary may have no recorded replay suffix. Ordinary budget
continuation uses the same single-replay recovery path described above. `bh
continue-budget EPISODE_ID --plan` reports zero verification launches and one
separately funded continuation launch; it executes neither. The optional `--verify` diagnostic
can still run the separate `checkpoint_probe`, which compares the original
private continuation hash in at least three fresh processes, applies the same
validated public action each time, and compares the resulting hashes. Those
fresh processes provide diagnostic evidence and are not required before an
ordinary budget continuation.

Generated actions are private evaluator evidence, never parent history or a
claim about the parent's unobserved future. Probe records use a separate pointer
and cannot authorize ordinary branches. In particular, an evaluator-fixture
checkpoint or its probe result is not an ordinary production recovery prefix.
Replay certificates alone do not grant budget-extension spending authority. The probe
checks explicit session registration at admission and again before each locked
repetition. Its owner-requested policy
preserves the selected probe on operational errors, while proven private-state
or same-action divergence records failure and invalidates it, even if cleanup
also fails. It stops at the first divergence and has no automatic replay fallback.
If cleanup also fails during an operational error, the original error stays
primary; a sanitized cleanup-code exception note is retained and copied into the
collector receipt's `probe_cleanup_reasons`, without changing the selected certificate.
This differs deliberately from the conservative suffix-replay diagnostic policy above;
#42 must justify any future unification using native failure evidence.

The probe implementation participates in the native identity; its sequencing
cannot be changed under harness-only evidence reuse. Old source hashes and frozen
protocols are never rewritten to make an existing root executable on new code.
For a clean-source native regression without a paid root or running backend:

```bash
uv run bh evidence plan --continuation-only
uv run bh evidence collect --continuation-only --report reports/verification/native-continuation-UNIQUE.json
```

This bounded Red/White fixture uses at most four launches: one initial-blind
checkpoint capture, then three fresh-process `select_blind` probes. It stops at
the first failure and preserves an immutable, sanitized receipt, the original
parent journal, and private divergence evidence. It requires an idle runtime,
explicit Windows registration, and matching pinned instrumentation. No provider
is called, backend started, old protocol rewritten, or capability activated.
The evaluator-aborted fixture is not a cost-exhausted model run; a pass proves
only that checkpoint and action, not later phases or a paid continuation.
It does not override historical direct-save replay failure evidence.

The accepted native gate in [PR #25](https://github.com/cesaregarza/balatro-horizons/pull/25)
covers that source-bound fixture only, not changed native implementations or a
paid root. Further native execution remains operator-gated; offline doubles
demonstrate control flow only, not Windows restoration fidelity.

## Linux

The battery's three commands also run on Linux, where the
[Linux bridge](game-interface.md#linux-bridge) starts the game under Proton as an
unprivileged user. It first passed on Linux on 2026-12-05.

**The machine file.** `private/machine.yaml` sets where this machine's game runs:
`platform`, `runtime` and `launch_timeout_seconds`, and nothing else. `load_config`
merges it into every config's environment, so the battery's fixed configs and the
config each episode records carry the merged values. With no file, as on the
Windows laptop, nothing changes. A Droplet's file reads:

```yaml
platform: linux
runtime: /srv/player/game
launch_timeout_seconds: 180
```

| Code | Meaning |
| --- | --- |
| `MACHINE_FILE_INVALID` | The file is not a YAML mapping. |
| `MACHINE_FILE_UNKNOWN_FIELD` | The file sets a field other than those three. |
| `MACHINE_FILE_CONFLICT` | The file exists and the config sets one of those three fields itself. Neither value silently wins. |

**The lock.** On Windows the bootstrap script writes the lock. On Linux,
`bh native lock --bundle-sha256 SHA` writes it, as root, from the runtime's files.

- It binds the game executable, the injector and the mod tree, the files Linux
  `verify_files` checks, and the SHA256 of the bundle they came in. It adds
  `schema_version`, `"platform": "linux"` and `identity`.
- It writes `private/environment.lock.json` and refuses if that file exists. It
  then replaces the runtime's copy, which the game loads, with a file the run user
  owns.
- It only observes the Proton runner, steamrt4, the system packages, the kernel
  and the renderer. None of them is in the lock. The cloud worker's pins fix the
  runner, and its status records the rest.
- Its refusals are in [the Linux refusals](game-interface.md#linux-bridge).

**What does not apply.** Two Windows checks have no Linux counterpart. A Linux
certificate records each under `not_applicable`, with its reason:

| Check | Reason |
| --- | --- |
| `interop_session` | No interop session: the harness and the game run on one machine, and the bridge reaches the game on its loopback port. |
| `bridge_script` | No bridge script: the Linux bridge is harness code, and the native fingerprint covers it. |

So on Linux the checkpoint replay skips its interop-session reads, and `publish`
exports only the provenance keys the Linux lock has, with no bridge key.

**The certificate's platform.** `publish` checks the lock with the platform's own
bridge and records the environment's `platform`, `windows` or `linux`, in each new
certificate. `headless`, `fast` and `gamespeed` stay, since the Linux bridge sets
them as constants. Reuse and configuration acceptance build the new certificate
from the old one, so the platform carries over.

**Windows-only diagnostics.** The connection diagnostic and the
`--continuation-only`, `--interruption-only`, `--session-expiry-only` and
`--configurations-only` collectors need the Windows interop session or the bridge
script. On a Linux environment each one refuses with `DIAGNOSTIC_WINDOWS_ONLY`
before any launch.

## Acceptance map

These are bounded regression contracts, not claims about every card, boss, mod,
or stochastic interaction. Unsupported availability fails closed.

| IDs | Contract and evidence home |
| --- | --- |
| AT-01–04 | Public allowlists, privacy scans, concealed-handle eviction, resources, prices, capacities, and ordering: boundary/state tests plus native concealed-state fixtures. |
| AT-05 | All 14 strategic action families: blind select/skip; play/discard/reorder; buy/sell/use; shop/boss reroll; pack choose/skip; cashout/leave, covered by native action fixtures. |
| AT-06–09 | Persisted intent, validation/no-mutation rejection, permutation fidelity, and known-commit replay versus unknown-status failure: runner, action, dispatch, reorder, and transport tests. |
| AT-10–12 | Fresh-process continuation, same-action replay, and terminal win/loss distinction: restoration certificates, seed-prefix replay, and excluded evaluator fixtures. |
| AT-13–15 | Torn-tail recovery, cost/limit durability, and provider-contract parity: storage, spending, and mocked provider suites; live compatibility stays separately authorized. |
| AT-16–18 | Progressive exposure, append-only annotation revisions, immutable parents, and explicit assistance: review API/browser and branch tests. |
| AT-19–20 | Attempt accounting and seed-clustered uncertainty: reporting and deterministic bootstrap tests. |
| AT-21–24 | Schema-selected exports, synthetic provenance, isolated runtime identity, and rejection of uncertified/assisted evidence: export, native-gate, and release tests. |

**Reorder probe.** The reorder acceptance episode also moves its Negative joker at blind
selection and with a Buffoon pack open, and keeps each move in the owner-only receipt
`reports/verification/native-reorder-probe-<episode>.json`. The receipt holds the
installed `rearrange.lua` handler's SHA256 and the lock's digest, and per move the harness
phase, engine state, joker count, the moved joker's key and edition, and the method,
positions and request ID, written before the request is sent. The call's reply is kept the
moment the call returns or raises, before the session settles: `accepted`; `rejected`, or
`failed` for a failure with a name such as `BUSY`, with the error's code, name and
message; or `unknown` for a failure without a name, which the session then asks the
request ledger about, and only that status word is kept. Once the move settles, the
receipt keeps the order before and after. Engine text is kept as it is only when it is on
a named list: the contract's and the bridges' codes, with the Windows bridge's OS error
code only for `None` or one to five digits; the error names; the ledger's status words;
and the seven fixed messages the pinned handler, dispatcher and validator send for this
request, or a message that is itself a kept code. A message with a number or state names
filled in is on no list. A joker key is kept only when it is one of the fixture's six.
Anything else is kept as its SHA256 and length. A failed receipt write never hides the
call's outcome: after the call raises, its error goes on with a note that names the failed
write by its error's class, and any other failed write fails the move as
`REORDER_PROBE_RECEIPT_WRITE_FAILED`. Any failure fails the episode and the collection,
and the failed battery's evidence archive still carries the receipt home.

## Reuse and publication

Harness-only candidates may reuse evidence only with an immutable parent
certificate, unchanged `contracts.py`, `game/` (except `fake.py`), `observations/`,
`actions/`, `storage/`, and `evidence/continuation_probe.py` bytes, the same environment lock, existing
artifacts, and a matching offline report. Reuse records the original native
identity, candidate identity, parent certificate, and zero native launches; it
does not migrate checkpoint certificates or frozen protocol snapshots.
The receipt includes the per-file native manifest as well as the aggregate hash.

From the candidate checkout, first create its source-bound offline report, then
use the baseline checkout holding the immutable certificate and native artifacts.
Omit `--apply` to inspect the refusal or reuse plan:

```bash
uv run bh offline --report reports/verification/offline.json
uv run bh evidence reuse \
  --root ../baseline-checkout \
  --candidate . \
  --baseline auto \
  --offline-report reports/verification/offline.json \
  --apply
```

The command refuses changed native files, environment drift, missing artifacts,
or a report bound to a different candidate. A success records zero native
launches and never activates broader restoration scope.
`--baseline auto` finds the committed revision matching the accepted source hash;
`CERTIFIED_BASELINE_REVISION_NOT_FOUND` means that revision is absent from local
history. Recover the matching history or choose a verified explicit baseline;
do not rewrite the certificate hash.

Public exports are schema-selected and privacy-scanned. Seeds, raw state, saves,
credentials, private paths, and divergence payloads stay private. Red/White and
Red/Gold remain the base full-suite configurations. Additional standard pairs
require the measured startup/profile extension below. Paid-provider compatibility
and scientific evaluation require separate evidence and budgets; this pipeline
makes no paid calls.

### Standard deck and stake coverage

On Linux the battery itself also measures the profile-only pairs listed in
`evidence/stages.py`, now Blue Deck at Gold Stake; Windows certifies Red alone, as
before. Each starts once in each of exactly two fresh profile processes, with this collector's start checks, and both must agree on its
profile; `runtime-audit-pairs.json` records them against the lock and the native
implementation. Publish keeps them out of the certificate's `configurations` and lists
them, with their profiles, in `profile_only_pairs`: certified for the starting
configuration and profile only, not restoration. Only an opening check may start one;
play, batches, restoration and ordinary runs stay on Red/White and Red/Gold.

The dashboard offers every standard deck/stake pair, but native admission still
checks the exact pair and its measured profile hash. Extend a candidate only from
a retained, passing certificate with identical native components and environment,
plus a current source-bound offline report. Keep the retained checkout unchanged;
the candidate must have exact copies of its private certificate records, lock and
native evidence artifacts, and a valid registered Windows connection.

```bash
uv run bh offline --web --report reports/verification/offline-run-setup.json
uv run bh evidence plan --configurations-only
uv run bh evidence collect --configurations-only \
  --baseline-root ../retained-certified-release \
  --offline-report reports/verification/offline-run-setup.json \
  --report reports/verification/native-configurations.json
uv run bh evidence configurations --root . --baseline auto \
  --offline-report reports/verification/offline-run-setup.json \
  --report reports/verification/native-configurations.json
```

The collector takes the candidate and baseline native-worker locks nonblockingly
and uses **one owned calibration process with 120 menu/start resets**. Each start
checks the actual deck and stake, ready blind-selection boundary, public
observation and profile hash. It records no seeds or raw observations and makes
no provider calls or gameplay actions. It stops on the first unexpected result,
retains a failed receipt, and never launches a replacement process or publishes
a certificate. Do not rerun an unchanged passing collection.

The final command is a read-only acceptance plan. Add `--apply` only to activate
the complete, current receipt in the prepared candidate. Acceptance requires all
120 distinct pairs, unchanged already-certified profile hashes, exact parent
certificate/source/environment/catalog bindings, and passed offline checks.
It preserves the original immutable certificate and writes a new derived record;
it neither broadens checkpoint/restoration scope nor migrates historical runs.
The extension proves configuration selection and initial profile compatibility,
not 120 complete games, model quality, or per-configuration replay certification.
