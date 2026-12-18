# Game interface

The game boundary is one typed session, not a second evaluator API. A caller
owns an `EvaluatorSession`; it starts a run, observes public state, submits one
enumerated action, and receives a settled observation or a typed rejection.

## Public information

The observation includes phase, ante/blind, money, score targets, consumables,
owned cards, visible offers, legal actions, recent public events, the previous
action's public changes, and a monotonic observation ID. Card rank/suit and
blind effects are exposed only when public. Concealed handles remain opaque;
encounter order, random salt, eviction, skip rewards, Stone Cards, and
`last_action` rules are part of the versioned information contract.
Handles use public encounter order and random episode salt, never a hash of
native card identity; concealment/disappearance evicts the mapping.
Blind `status` is `SELECT`, `CURRENT`, `UPCOMING`, `DEFEATED`, `SKIPPED`, or
`UNKNOWN`; `disabled` is true/false/null, with null meaning unknown.
New observations carry `schema_version: "1.1"`; model presentation renames it
`public_contract_version`, and `last_action.version` is `public_delta_v1`.
`owned_vouchers` and `pending_tags` are observed holdings, never inferred from
offered skip rewards. Stone Cards and replaced/absent rank or suit never expose
the underlying base identity; their deck-composition bucket is `No suit:No rank`.
`free_rerolls_remaining` is null when unobserved, never guessed from an effect.

## Actions and lifecycle

Actions cover selecting or skipping a blind, play, discard, reorder, buy, sell,
use, reroll, pack, leave, and cashout. Each request carries the current
observation ID. The session starts a fresh journal, applies the action, waits
for settlement, and emits the next public observation. A terminal state cannot
accept another action; a new game gets a new identity.

The game's request ledger lives as long as its process: each launch starts an empty
one, and new games in that process keep it. It holds every admitted request ID, so a
repeated ID is answered from its record and never runs twice. A finished request
keeps its reply as the text it was encoded to when sent, so a replay or a status
answer gives that reply, not the game's later state; a reply that could not be
encoded keeps only the status, and its replay answers `ACTION_STATUS_UNKNOWN`. After
each change the dispatcher writes the ledger to `request-ledger.json` at the
runtime's top, for reading after a failure; nothing reads it back. The file holds
each request's status, full intent and reply size, not the reply. The intent that
starts a game holds its start parameters, the seed among them, so the file is as
private as the seed. It is written whole
to a new file, each step checked, then renamed into place. Under Wine a rename
cannot replace a file, so the old one is first moved to `request-ledger.json.prev`
and removed once the new one is in place. A write that fails at any step leaves the
last complete file, logs a `BH.LEDGER` warning that names the step, and changes
neither the reply nor the request's status.

`GameSession` is the normal contract. `EvaluatorSession` exposes calibration,
fixtures, replay, and raw inspection only to the evidence/operator boundary.
Neither interface exposes seeds, saves, arbitrary RPC, or endpoint text to an
agent. A retired or ambiguous native process is not silently retried.

## Errors and settlement

Invalid enumerated actions are structured public rejections and do not advance
the game. Lua infrastructure, transport, timeout, malformed response, and
unknown-status failures are private infrastructure failures and leave the
outcome unverified. Settlement requires the expected public transition and the
ready-frame policy; only the documented `ROUND_EVAL` event closes a round.
Absent interest is zero only for a complete, untruncated public breakdown;
interest hidden behind omitted rows remains unknown. The first seven public
settlement rows and native omitted-row count are preserved.

Native evidence is configuration-scoped: Red/White and Red/Gold are supported.
Game speed and the evidence admission needs: [evidence](evidence.md#certification-and-scope).
Public economy fields distinguish transaction, balance, and cost;
the harness must not infer hidden values from the adapter.
`public-economy-v1` records committed cashouts/shop exits, sampled debt rounds,
and known score/target ratios. Unknown settlements are distinct from zero;
these descriptive metrics are not horizon judgments or spending targets.

## Windows connection

This section applies to an environment whose `platform` is `windows`, the default.
From a Windows-connected WSL terminal, preview `uv run bh review session`,
then explicitly register with `uv run bh review session --apply`. Check the
registration with `uv run bh review session --check`. Even an interactive shell
must register: bridge processes never implicitly inherit its `WSL_INTEROP`.
Registration neither restarts the backend nor launches a game; it refuses to
replace the connection while the native worker is busy.

The owner-only `private/windows-session.json` holds only allowlisted launch
variables and an owned socket under `/run/WSL`. Each new Windows bridge process
loads that registration plus Linux `PATH`, `LANG`, and `LC_ALL`; provider keys,
proxy settings, and arbitrary `WSLENV` entries are excluded. A backend can keep
running after its registered terminal expires. Register again from a current
terminal; no service restart or replay of an uncertain action is needed.

On Windows, native run, branch, batch, and replay admission fail closed on a
missing or expired registration. A batch freezes its evidence kind before that check, so
an interrupted native attempt cannot become synthetic. Expiry after episode
creation remains an infrastructure failure. Registration/socket readiness is
not game readiness or native certification.

## Linux bridge

An environment whose `platform` is `linux` uses `game/linux_bridge.py`, for a game
that runs under Proton on a throwaway Linux machine. `make_bridge` in
`game/session.py` makes the choice for native games and sessions, `bh doctor`,
`bh native` and the native diagnostics.

- **Who runs what.** The harness runs as root and refuses to launch otherwise. The
  game runs as the unprivileged run user in a transient system unit,
  `bh-game-<instance>`, with a CPU limit and a memory cap, so the game's mod code
  cannot read the files the harness keeps private.
- **Launch.** The game's variables go in an environment file with mode 0600, in
  `private/linux-game/`, a directory only root can enter, so the token never
  appears in a command's arguments. The unit runs `umu-run` on the runtime's
  executable. The bridge then polls `bh_inspect` until the instance, the loaded
  lock and the runtime policy verify, within `launch_timeout_seconds`.
- **Settings.** The settings that change how the game behaves, and the unit's CPU
  limit, are constants in the bridge, copied from the cloud worker, so the native
  fingerprint pins them. Five machine variables come from the harness's
  environment, and each is required:
  - the display and paths: `BH_LINUX_DISPLAY`, `BH_LINUX_PROTON_RUNNER`,
    `BH_LINUX_WINE_PREFIX` and `BH_LINUX_RUN_HOME`;
  - `BH_LINUX_GAME_MEMORY_MAX`, the unit's memory cap in bytes, which the bridge
    passes as `MemoryMax`.

  The game listens on the port those settings give it, so the configured `port`
  applies on Windows only.
- **The memory cap.** The fingerprint pins the bridge's contract, not the cap's
  value:
  - pinned: that the cap comes from `BH_LINUX_GAME_MEMORY_MAX` and is never below
    the floor of 6656 MiB, the cap the game is certified with;
  - not pinned: the value itself, which the cloud worker chooses at run time from
    the host's total memory and the cloud settings; see
    [the cloud runner](cloud-runner.md#the-workers-stages).

  A larger host can give the game more room without a new certificate, and no host
  can give it less than the certified floor. The variable is not passed into the
  game's own environment.
- **Requests.** Each request is JSON-RPC over HTTP to the loopback port, with the
  runtime's `token.txt` added as `_bh_token`, as the Windows bridge script adds
  it. The method allow-list, the response ID check and the error classification
  are the Windows bridge's. A failure once a request may have gone out is
  `RPC_TRANSPORT_UNKNOWN`, so request-status recovery works unchanged. A reply
  over 16 MB is `NATIVE_RESPONSE_TOO_LARGE`.
- **Stop.** The bridge stops the instance's unit and confirms it is no longer
  active before it removes the environment file. With no instance, as for
  `bh native stop`, it stops each unit whose environment file remains.
- **Files.** A Linux lock records `"platform": "linux"` and has no bridge script:
  `verify_files` checks the executable, the injector and the mod tree. Each
  platform's bridge refuses the other's lock, and a lock without a platform counts
  as Windows.
- **Checkpoints.** The game sees a checkpoint at its Wine path, `Z:` followed by
  the runtime path. The harness reads the file the game saved without following
  a link in its place, and hands each file it writes for `load` to the run user.
- **Admission.** A Linux run needs a certificate from Linux; one without a
  platform counts as Windows. Run, branch, budget continuation and batch
  admission skip the Windows registration on Linux, and so does the evidence
  battery's checkpoint replay. Operator restore and the evidence diagnostics
  stay Windows-only; see [Linux evidence](evidence.md#linux).
- **Lock.** `bh native lock --bundle-sha256 SHA` writes a Linux runtime's lock
  from its files; see [Linux evidence](evidence.md#linux).

The Linux refusals:

| Code | Meaning |
| --- | --- |
| `LINUX_BRIDGE_REQUIRES_ROOT` | The harness is not running as root. |
| `LINUX_MACHINE_VARIABLE_MISSING` | One of the display and path variables is unset or empty. |
| `LINUX_GAME_MEMORY_MAX_INVALID` | `BH_LINUX_GAME_MEMORY_MAX` is unset, empty or not a whole number of bytes. |
| `LINUX_GAME_MEMORY_BELOW_FLOOR` | `BH_LINUX_GAME_MEMORY_MAX` is below 6656 MiB. |
| `LINUX_RUNTIME_TOKEN_UNAVAILABLE` | `token.txt` is missing, empty, too long or not a regular file. |
| `LINUX_ENVIRONMENT_FILE_UNSAFE` | Others can enter the file's directory, a value cannot be quoted, or the file exists. |
| `LINUX_GAME_START_FAILED` | `systemd-run` did not start the unit. |
| `LINUX_GAME_STOP_UNCONFIRMED` | The unit is still active after the stop, or the check failed. |
| `LINUX_BRIDGE_TIMEOUT` | A unit command ran past `launch_timeout_seconds`. |
| `LINUX_BRIDGE_OS_ERROR_<n>` | A unit command could not run, with error number `<n>`. |
| `LINUX_CHECKPOINT_UNSAFE` | A link or something other than a regular file is at a checkpoint's path, or a file the harness writes already exists. |
| `LINUX_RUN_USER_MISSING` | The run user does not exist. |
| `ENVIRONMENT_PLATFORM_MISMATCH` | The lock's platform is not the bridge's. |
| `NATIVE_CAPABILITY_CERTIFICATE_PLATFORM_MISMATCH` | The certificate's platform is not the environment's. |
| `NATIVE_LOCK_REQUIRES_LINUX` | `bh native lock` ran for a Windows environment, whose lock the bootstrap script writes. |
| `LINUX_LOCK_BUNDLE_INVALID` | The bundle's SHA256 is not 64 lowercase hex digits. |
| `LINUX_LOCK_RUNTIME_INCOMPLETE` | The executable or the injector is missing or not a regular file, or the mod directory is missing. |
| `LINUX_LOCK_EXISTS` | The private lock already exists. The command never replaces it. |

All tests use a fake command runner and a fake loopback server; no real game has
been launched this way yet. The first real launch is the Linux certificate's live
run.
