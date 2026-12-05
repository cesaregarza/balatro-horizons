# Cloud runner

The cloud runner runs each game on a throwaway DigitalOcean Droplet, one per
admitted run. In this slice the controller checks its
access, creates the Droplet with a host key it pinned in advance, and installs and
starts the game over SSH. The worker plays one scripted game, with no model, and the
controller copies its results back before it tears the Droplet down.

During teardown, the controller confirms that the provider no longer has the Droplet
before it marks the run torn down. If it cannot confirm that, the ledger keeps the
run flagged, and the open cases listed under [Cases that hold](#cases-that-hold)
hold new launches. Recovery while the controller is down needs the reconciler, which
must run separately.

The laptop and desktop native path is unchanged. The package lives in
`src/balatro_horizons/cloud/`, outside the execution manifest, so restore
compatibility is untouched.

## Commands

| Command | Provider calls | Purpose |
| --- | --- | --- |
| `bh cloud status` | none | Ledger, launch gate, budget, the last inventory read and active alerts. Exits 1 while an alert is active. |
| `bh cloud launch RUN_ID --allow-provider-calls [--kind KIND] [--access-config FILE]` | yes | Start the controller, re-evaluate existing runs and the owned inventory, run the preflight, launch one run and supervise until every run is torn down. `KIND` is `play`, the default, or `certify`; see [Certification job](#certification-job). Exits nonzero if any alert is active at the end. |
| `bh cloud cancel RUN_ID [--allow-provider-calls]` | only with the flag | Without the flag, record the request for the controller. With it, also tear down now. |
| `bh cloud reconcile --allow-provider-calls` | yes | Tear down expired runs and orphans, look for the Droplets of unresolved creates, and verify each. Safe from a timer while the controller is down. |

Every command that can reach DigitalOcean refuses with
`PROVIDER_CALLS_NOT_ALLOWED` unless `--allow-provider-calls` is given, as
`--allow-paid` does for model calls. The token is read from `DIGITALOCEAN_TOKEN`
when the client is built and is held only in the HTTP client's headers. It is
never logged, written to the ledger, sent as user data or printed.

Settings live in `configs/cloud.yaml`, not `config.py`; pass another file with
`--cloud-config`. The ledger lives under `--data-dir`, in `cloud/`.

## Access settings

Operations owns the controller's SSH key, the firewall and the game bundle, and
sets up the key and the firewall once; no run creates either. Their values live in
`private/cloud-access.yaml`, which git ignores, or in the file `--access-config`
names. Only `launch` reads them, so `status`, `cancel` and `reconcile`, and with
them every teardown path, work without the file. A missing file refuses the launch
with `CLOUD_ACCESS_MISSING`, and an unreadable or invalid one, including one with an
unknown field, with `CLOUD_ACCESS_INVALID`.

| Field | Meaning |
| --- | --- |
| `ssh_key_path` | The absolute path of the private key the controller logs in with. |
| `ssh_key_fingerprint` | That key's fingerprint as DigitalOcean records it: colon-separated MD5 hex. |
| `firewall_id` | The firewall that covers the owner tag. |
| `bundle.path` | The absolute path of the game bundle on the controller host. |
| `bundle.name`, `bundle.bytes`, `bundle.sha256` | The bundle's descriptor. |

## Run lifecycle

1. **Preflight.** Once the launch gate admits a launch, the controller reads the
   provider and the bundle, and refuses with the codes listed below. The preflight
   creates nothing and runs before the run is recorded, so a refusal leaves no
   record. It is the one exception to persisting a run before any provider call.
2. **Persist first.** The run and its absolute UTC deadline
   (`now + max_run_hours`) are written before the create.
3. **Create.** One Droplet is created with two tags, the owner tag
   `bh-owner:<controller_id>` and the run tag `bh-run:<run_id>`, the registered SSH
   key, and user data that installs the run's host key. See
   [SSH and the host key](#ssh-and-the-host-key).
4. **Install.** Once the Droplet is `active` and has a public IPv4 address, the
   controller connects over SSH, pushes the worker program, its driver and its
   pins, pushes the bundle, and starts the worker detached with `systemd-run`, so
   no tick waits on the install. Each later tick reads the worker's status file
   over SSH. A certify run also pushes its harness; see
   [Certification job](#certification-job).
5. **Play.** The run stays `provisioning` until the worker reports that play has
   started, or that it has already finished, then moves to `running`. A ready game
   is not enough. A certify run moves once its battery has started.
6. **Supervise.** Each tick re-reads the ledger, reads the worker's status, and
   tears the run down on the first reason that applies. See
   [Progress and the heartbeat](#progress-and-the-heartbeat).
7. **Results.** Once a read finds the game finished, or finds that play failed, the
   controller copies the results back, then tears the run down in the same tick.
   See [The results copy](#the-results-copy). A certify run copies its evidence
   instead.
8. **Tear down and settle.** Verified teardown settles the elapsed time against
   the infrastructure budget. The run record keeps the worker's latest report.

The preflight reports every check that fails, in this order:

| Code | Refused when |
| --- | --- |
| `SSH_KEY_NOT_REGISTERED` | The account has no key with `ssh_key_fingerprint`. |
| `FIREWALL_NOT_RESTRICTED` | The firewall is missing, does not target the owner tag, or does not admit SSH from at least one single address, and nothing else. It needs at least one inbound rule. Each rule must be TCP port 22 with at least one source, and each source must be a single IPv4 address (/32), never a tag, Droplet or load balancer. Outbound rules are not checked, because the worker needs HTTPS and DNS out. |
| `SIZE_NOT_OFFERED` | The size is unavailable, or not offered in the region. |
| `PRICE_UNDERSTATED` | The size's hourly price is higher than `hourly_price_usd`, the price the budget reserves at. |
| `BUNDLE_MISMATCH` | The bundle's file name, size or SHA256 differs from its descriptor. The size is checked first, then the SHA256, read in chunks. |
| `HARNESS_TREE_DIRTY` | A certify launch only: git reports a change in the controller's checkout, tracked or untracked, so its commit would not name what runs. |
| `HARNESS_UNAVAILABLE` | A certify launch only: git cannot read the checkout. Once the preflight passes, a harness that cannot be packed or written also refuses with this code, before anything is recorded. |

A provider read that fails or is malformed refuses with `PREFLIGHT_UNVERIFIED`
in place of the provider's checks, since none was made; a certify launch's
checkout is still checked. A run's host key that cannot be made or pinned
refuses with `HOST_KEY_UNAVAILABLE`, also before anything is recorded.

### The worker's stages

The worker is a standard-library Python program in `cloud/worker/`, copied to the
Droplet with its driver, `driver.py`, and with `pins.toml`, which pins each download
by URL, size and SHA256. It runs under `python3 -I`, which keeps its own directory
off the import path, so it loads the driver by its path, as it reads the pins; a
driver that cannot load fails the `packages` stage before anything is installed.
Before each stage starts, the worker writes the stage to its status file, renamed
into place so a reader never sees half of it. A failure writes `failed` with the
stage, a short reason, and capped tails of the worker's log and of the display's
and the game's stderr. The worker then exits.

1. `packages`: wait for cloud-init and record its final status, which shows
   whether the user data's command failed. Then add the i386 architecture and
   install the apt package list in `pins.toml`.
2. `dependencies`: download GE-Proton and the two UMU packages and check each
   one's size and SHA256. Only then install the packages and unpack the runner.
3. `bundle`: check the pushed bundle's size and SHA256 against the descriptor
   values the controller passes, then unpack it. The bundle is a tar archive whose
   top level holds the game's executable and its mod directory. A bundle that
   nests them in a directory, such as `game/`, fails this stage.
4. `user`: create the unprivileged account if it does not exist yet, and move the
   game and the runner into its home.
5. `display`: start Xvfb in its own transient unit, check within a bound that
   display `:99` answers while Xvfb is still running, and record `glxinfo -B`.
6. `game`: start the game as that account in a transient unit, with only the
   launch recipe's environment, `CPUQuota=200%`, `MemoryMax=6656M`, `UMask=0077`,
   and `RuntimeMaxSec` set to the time left before the run's deadline. Past the
   deadline, nothing starts.
7. `ready`: an authenticated `bh_inspect` on 127.0.0.1:12346 reports the menu
   within 180 seconds.
8. `play`: the driver plays one game, described below. The status file is written
   again after each committed move. Play ends at a game over, a win or the action
   cap, and the worker then writes its results and the `finished` status. Any
   other end fails the stage with a named reason. When play ends normally, results
   that cannot be built or written fail it too, with the reason
   `results not written: <code>`, where the code is the errno name, such as
   `ENOSPC`, or else the error's type. A failed play keeps its own reason, as
   [the results copy](#the-results-copy) says.

The game's token and instance ID are made on the Droplet and never leave it. They
are taken out of the log tails, and they reach the game through an owner-only
environment file, never a command line. On the way out the worker records what it
observed, because the apt packages and steamrt4 are not pinned: the kernel, a
digest of the installed package list, the steamrt4 build, cloud-init's final
status, the renderer, the game's version and the game's seed. Each is capped in
size.

### The driver

The driver, `cloud/worker/driver.py`, uses only the standard library and runs in the
worker's process once the game is ready. It talks to the game's local API with
JSON-RPC 2.0. Every request carries the run's token among its parameters and a
fresh random ID, and a reply counts only if it carries that ID; an `error` reply is
a refusal.

- **The game.** Deck `RED`, stake `WHITE`, and a fresh eight-character seed from
  the run API's alphabet, recorded before play starts.
- **Between moves.** The driver inspects every 0.25 seconds, for at most 15
  seconds, until the game reports itself ready and not busy. An inspect that fails
  counts as not ready. Otherwise play fails with `not ready between moves`, or with
  `game exited` once the game's unit has stopped.
- **The end.** After each inspect, a win ends play as `won` and `GAME_OVER` as
  `game_over`. Once 200 moves have committed, play ends as `action_cap`. Every call
  but an inspect or a request-status counts as a move, `start` included.
- **A lost answer.** When a move's answer is lost or does not answer the call, the
  driver asks `bh_request_status` by the move's own ID, however late the answer
  was lost. That lookup has its own 12-second timeout. The game settles every move
  it admits within its own bound of at most 60 seconds, so a `pending` status is
  asked about again every 2 seconds while the move's window lasts. The window is 85
  seconds from the send. It limits only these repeats, and no repeat starts once it
  has passed. Only `committed` lets play go on, with the stored response as the
  move's result. A move is never sent twice. Any other status, a status call that
  fails, or a move still pending when its window ends, ends play with
  `uncertain move: <move>; answer <kind> after <n> s; status <value>`. When the
  status call fails, `status lookup <kind>` takes the place of `status <value>`, or
  `status lookup refused <code>` when the game refused it, with `<code>` read as for
  a refusal.
  - `<move>` is the method, or `bh_action <action>`, where `<action>` is the action
    when it is 1 to 20 lowercase letters and underscores, and `other` otherwise.
  - `<kind>` is how the answer was lost: the class of the transport's error, such
    as `TimeoutError` or `RemoteDisconnected`, or `HTTPError <code>` for an HTTP
    error; and `reply id mismatch` or `no result` for a reply that does not answer
    the call. Anything else reads `other`.
  - `<n>` is the whole seconds from the move's send to its lost answer.
  - `<value>` is `pending` or `rejected`; `unknown` when the game admitted the move
    and gave up on it, so its record keeps the move's intent; `unseen` when the game
    has no record of it; or `invalid` for a status the driver cannot read.
  - When the asking ends and systemctl reports the game's unit not active or
    unknown, the reason begins `game exited during <move>` instead, with the same
    detail after it. A check that fails leaves the move's own reason.

  Every reason fits in 200 characters.
- **A refusal.** An error reply to a move ends play with
  `move refused: <move>: <code>`. `<code>` is the error's message when it is 1 to 40
  capital letters and underscores, which is how the game's patches send their codes.
  The mod's own refusals carry prose there instead, so `<code>` is otherwise the
  name in the error's `data`, when that is one of the mod's four: `INTERNAL_ERROR`,
  `BAD_REQUEST`, `INVALID_STATE` or `NOT_ALLOWED`. Anything else reads `other`.
  Nothing is retried.
- **Timeouts.** 10 seconds for an inspect, 12 for a request-status and 85 for any
  other call. Each timeout bounds a single wait for the reply, not the whole call.
- **The policy.** The pilot's scripted choices, from the public observation only,
  never the seed or the undealt cards. It selects each blind and cashes out each
  round. It plays the best-scoring hand, discarding the rest first once a game and
  again while the hand is weak. In the shop it buys a joker there is room for,
  uses one planet, opens one pack and rerolls once if money allows, then moves on.
  In an open pack it takes the first card it can use, or skips the pack. It
  exercises the game; it does not try to play it well.

### The status file

| Field | Meaning |
| --- | --- |
| `stage` | The current stage, from `packages` to `play`, or to `battery` in a certify run. |
| `state` | `running` until the worker ends, then `finished` once play ended normally or every battery command exited 0, or `failed`. Only records kept from before play existed carry `ready`. |
| `reason` | A failure's short reason. |
| `actions` | Committed moves so far. |
| `beats` | In a certify run, a count raised every 30 seconds while a battery command runs. |
| `outcome` | Once finished: `game_over`, `won` or `action_cap`. |
| `started_at`, `finished_at` | When each stage started, and when the worker ended. |
| `observed` | What the run observed, listed above, including the seed. |
| `observed.game_unit` | After a failure in the `game`, `ready` or `play` stage only: how the game's unit stood, in one line of closed values and numbers of at most 200 characters. It starts `running=yes`, `no` or `unavailable`. `no` means systemctl reported the unit not active or unknown, and a check that fails any other way reads `unavailable`. A running unit adds `memory.peak` and `memory.current`, then the `oom`, `oom_kill` and `max` counts from `memory.events`, read from the unit's cgroup through its `ControlGroup` property. Otherwise it adds `main=<how>/<status>`, where `<how>` is `exited`, `killed` or `dumped`, and the unit's `result`, such as `exit-code`, `signal`, `oom-kill` or `success`, both from the unit's journal records, since a transient unit is unloaded once it stops. At systemd's default log level the journal records how a main process ended only when it did not end cleanly, so after a clean end `main` reads `unavailable` though the journal was read. Last, `journal_oom=yes` or `no` says whether the journal records an out-of-memory kill for the unit, and either value shows the journal was read. A value that cannot be read or parsed is `unavailable`, and no journal or cgroup text is kept. |
| `observed.game_units` | After a failure in a certify run's `battery` stage only. The battery's games run in the Linux bridge's own units, `bh-game-<instance>`, one per launch. For each such unit the journal names, in the journal's order, it gives `unit <n>: ` and the line `observed.game_unit` gives, which says how the unit ended and whether the journal records an out-of-memory kill. No instance ID is shown. It covers at most 32 units in 2,000 characters, and reads `none` when the journal names no such unit, or `unavailable` when it cannot be read. |
| `evidence` | On failure only: the capped log tails. |
| `evidence_archive` | Once a certify run's worker ends, if its battery began: the packed evidence's `bytes` and `sha256`. |

### Progress and the heartbeat

Only the controller's clock decides. A time the worker writes never does, so the
worker's report carries none: it is no news, a committed-move count, a finished
game with its count, or a named failure. A certify run's heartbeat count serves
as its moves; see [The heartbeat](#the-heartbeat). A read that fails or finds
nothing is no news. The run record keeps the highest count a read has shown, and
only a higher count restarts the heartbeat grace, from when that read returned. A
read that succeeds with the same count is not progress.

Each tick of a running run, in order:

1. The stop check: a cancel, then the run deadline.
2. The status read, which may take 60 seconds or the time left before the run
   deadline, whichever is less.
3. A fresh clock reading when the read returns, then the stop check again. A
   deadline that has passed by then wins over a finished report.
4. A failed stage, or a status that does not parse, tears the run down at once. A
   failed play first copies the results, in the same tick.
5. A finished game: the results copy, then teardown as `succeeded`, in the same
   tick.
6. A higher count is recorded, and the grace restarts.
7. The heartbeat check: more than `heartbeat_grace_seconds` since the grace last
   restarted ends the run as `heartbeat_lost`.

One function decides the stop reasons for every caller, the controller and the
reconciler alike: a cancel, then the run deadline, then the boot deadline while the
run provisions.

### The results copy

At the end of play, once a move has committed, the worker writes `results.json` in
its directory, owner-only and atomically, before its final status, `finished` or
`failed`. It holds the outcome, which is `null` after a failed play, and the count,
the ante and round reached, the seed, deck and stake, each committed move with its
method, its action if it has one and the state it left the game in, the stage
start times and the observations. It never holds the token, the instance ID or a
request ID. A failed play whose results cannot be written keeps its own reason,
and the copy then finds no file.

When a read finds the game finished, or finds that play failed, the controller
reads the file with one SSH call. The call may take 60 seconds or the time left
before the run deadline, whichever is less, and reads at most 1 MiB. The file must
parse as a JSON object. The controller writes it owner-only to
`cloud/results/<run_id>.json`, through the same durable write as the ledger. The
run record's `results_copy`, which `bh cloud status` shows, names how it went:

| `results_copy` | Meaning |
| --- | --- |
| `copied` | The results are on the controller host. |
| `ssh_<outcome>` | The call failed: `ssh_failed`, `ssh_unreachable`, `ssh_host_key_mismatch` or `ssh_timed_out`. |
| `results_missing` | The file was not there, or was empty. |
| `results_too_large` | The file is larger than 1 MiB. |
| `results_malformed` | The file is not a JSON object, or is nested too deeply to parse. |
| `results_unwritable` | The controller could not write the copy, as on a full disk. |
| `no_time_left` | The run deadline cut the copy short. |

Teardown follows in the same tick whatever the copy's outcome, and a failed copy
never delays it. The status read decides the teardown reason: a finished report
read before the run deadline means `succeeded`, and a copy cut short is named only
in `results_copy`. A failed play read before the run deadline, while the run boots
or once it runs, is copied the same way and torn down as `worker_failed:play`. A
failure in an earlier stage, or a cancelled, expired or heartbeat-lost run, is torn
down with no copy, and its kept status holds the evidence tails as before.

### Teardown reasons

| Trigger | Teardown reason |
| --- | --- |
| A read before the run deadline finds the game finished, or the battery finished with its certificate stored; the results or evidence copy runs first | `succeeded` |
| A read before the run deadline finds the battery finished, but its certificate is not stored: the final status has no archive, the copy failed, or the store refused or failed. `results_copy` and `certificate` name the cause | `certificate_not_stored` |
| A read before the run deadline finds the battery finished, and its store replaced the pointer, but the sync after the replace failed: `certificate` is `selection_uncertain`, and a power loss may undo the selection | `certificate_selection_uncertain` |
| Play not started within `boot_timeout_seconds`, or the Droplet gone during boot | `boot_failed` |
| Play not started within `boot_timeout_seconds`, and the last SSH attempt met a host key other than the pinned one | `host_key_mismatch` |
| The active Droplet has no public IPv4 address | `no_public_ipv4` |
| The worker reports a failed stage, `play` or `battery` included | `worker_failed:<stage>` |
| During boot, an SSH call fails, or it times out with time still left before the boot and run deadlines. The step is `probe`, `push_worker`, `push_bundle`, `push_harness`, `start` or `status`. A call that times out with no time left is named by the deadline instead: `deadline`, `boot_failed` or `host_key_mismatch`. The bundle and harness pushes may take all the time left, so neither gets `ssh_timed_out` | `ssh_failed:<step>` or `ssh_timed_out:<step>` |
| The worker's status file does not parse, during boot or play | `worker_status_malformed` |
| The create call is rejected with a 4xx, or an ambiguous create resolves | `create_failed` |
| The absolute deadline passes | `deadline` |
| A cancel request | `cancelled` |
| No higher committed-move or heartbeat count within `heartbeat_grace_seconds`, whether or not the reads succeed | `heartbeat_lost` |
| Any error or interrupt in the supervising loop | `controller_error` |
| A run still provisioning when a controller starts | `restart_while_provisioning` |
| An owner-tagged Droplet with no live ledger run | `orphan` |

`boot_timeout_seconds` covers everything from the create until play starts,
including the install. It is 1200. Run 2's boot fit within it. It stays at 1200
until a decision changes it. In a certify run it lasts until the battery starts, so
it also covers the `harness` and `lock` stages.

On a controller restart, every live run is re-evaluated. A provisioning run,
including one whose worker is still installing, is torn down, never adopted; one
with no recorded Droplet ID is held as an unresolved create, because the crash may
have followed an accepted create. A running run is torn down if it is past its
original deadline; otherwise it gets a fresh heartbeat grace window and is torn
down if no progress arrives. An interrupted teardown resumes. Only one controller
can run at a time: it holds `controller.lock` for its lifetime, and a second one
exits with `CONTROLLER_BUSY`.

At startup, and again just before admitting each launch, the controller reads the
whole owner-tag inventory, tears down orphans and records unmatched Droplets. If
that read fails or is malformed, the launch is refused with
`INVENTORY_UNVERIFIED`, and `status` shows the failed read.

## Certification job

A certify run, `bh cloud launch RUN_ID --kind certify`, runs the evidence battery on
the Droplet in place of a scripted game: `bh evidence collect`, `certify` and
`publish`, as [the evidence guide](evidence.md#linux) describes them on Linux. It
certifies this checkout's commit with the pushed bundle, under Proton, and brings the
certificate home. The run record keeps the kind, and a record without one reads as
`play`. Everything else, from the launch gate to verified teardown, is the same for
both kinds.

**The job has not run live yet.** It is tested offline only, and no offline fake can
play the battery's games, so its first live run is its end-to-end check. For
`uv sync`, that run needs the Droplet to reach the package index and the host uv
downloads Python from. If it cannot, `harness` fails with a named reason and the run
tears down.

### The harness and the stages

At launch the controller packs its checkout's HEAD with `git archive`: the commit's
whole tree, which has what `uv sync` and the battery need. The preflight refuses a
checkout with any change, so the commit names exactly what runs. The archive is kept
owner-only in `cloud/harness/`, named after the run. The run records the commit, the
archive's size and SHA256, and the native fingerprint of the source files inside it,
read from the archive itself. The install pushes the worker's certify stages,
`certify.py`, beside its other files, and the archive after the bundle. The start
passes the kind and the archive's size and SHA256.

The worker's stages are `packages`, `dependencies`, `bundle`, `harness`, `user`,
`display`, `lock` and `battery`. `dependencies` also downloads uv, pinned in
`pins.toml` by version, URL, size and SHA256, and checks it with the other downloads
before any is installed. The stages a play run shares are otherwise unchanged.

- `harness`: check the archive's size and SHA256, unpack it root-only under the
  worker's directory, then run `uv sync --frozen --no-dev` there, within 15 minutes.
  That installs the Python version the archive names and its locked dependencies.
  The package runs from there, so its root and both fingerprints read the archive's
  files. A failure is named by its program, such as `uv exit 2`.
- `lock`: write `private/machine.yaml` with the platform `linux`, the game's
  directory as the runtime and the worker's 180-second startup cap as the launch
  timeout. Write the runtime's token file afresh, owner-only, and its checkpoint
  folder for the run user. Then run `bh native lock` with the pushed bundle's SHA256.
- `battery`: `collect`, `certify` and `publish`, in order. Each is a child process
  run in the unpacked archive with exactly the Linux bridge's four machine
  variables, so no token reaches it. Their output is dropped; their evidence is the
  files they write. A non-zero exit fails the stage with
  `bh evidence <command> exit <code>`.

### The heartbeat

While a battery command runs, the worker raises `beats` in its status every 30
seconds. The controller counts a higher `beats` as it counts committed moves: the run
keeps the highest as `beats_seen`, and the heartbeat grace restarts. A worker or
Droplet that dies stops the count, and the run ends as `heartbeat_lost`. The count
comes from the worker's own wait, not from the battery's progress. So a battery
command that hangs while its process stays alive never loses the heartbeat: that run
ends at its run deadline.

### The evidence copy

Once the `battery` stage has begun, a worker that finishes or fails packs the
evidence before its final status. The archive, `evidence.tar.gz` in the worker's
directory, is owner-only. It holds only regular files from the unpacked archive,
with no link followed: `private/environment.lock.json`,
`private/capability-certificate.json`, each `private/capability-record-*.json`, and
the files under `reports/verification/` and `data/`. Nothing comes from the runtime
directory, the worker's environment file or the rest of `private/`. The final status
carries the archive's size and SHA256 as `evidence_archive`. A finished battery whose
archive cannot be written fails with `evidence not packed: <code>`, the code read as
for results. A failed battery keeps its own reason.

An audited fixture case that fails also leaves an owner-only record of why, at
`data/private_runs/<episode>/failure.json`, and its exception goes on unchanged. The
record names the case and episode, the last observation's ID and phase, the action type
or fixture case under way, the stage that failed (`start`, `validate`, `intent`,
`native_action`, `commit`, `observe`, `fixture_event`, `native_fixture`, `checkpoint` or
`expected`), the exception's class, code and upstream error name, and the code of the
exception it was raised while handling. Each value comes from a fixed list, reads
`UNLISTED` when off it, or is null when there is nothing to record. No message,
exception text, raw state, path, token or time is kept. The record, the terminal and the
game's close are each tried on their own, so a failed write never hides the exception,
and no terminal is promised. The context code narrows a failure but never names its
cause: after a lost reply, a status check answered with an HTTP error leaves
`RPC_TRANSPORT_UNKNOWN` there, while one refused at the socket leaves `ECONNREFUSED`.

In the tick that ends the run, the controller streams the archive to an owner-only
file beside `cloud/results/<run_id>.tar.gz`, renamed into place once it checks out.
The copy may take 15 minutes or the time left before the run deadline, whichever is
less, and reads at most 1 GiB. Its size, then its SHA256, must match the final
status. `results_copy` names how it went, as for [results](#the-results-copy), with
these in place of the `results_` outcomes: `evidence_missing`, `evidence_too_large`
(over 1 GiB), `evidence_mismatch` (a size or SHA256 other than the final status
gives) and `evidence_unwritable`. The teardown follows in the same tick whatever the
outcome: `succeeded` for a finished battery whose certificate is stored,
`certificate_selection_uncertain` for one whose store returned `selection_uncertain`,
`certificate_not_stored` for any other finished battery, or `worker_failed:battery`.
A cancelled, expired or heartbeat-lost run is torn down with no copy, as in a play
run. A failed battery's status also says how each of its game units ended, in
`observed.game_units`; see [The status file](#the-status-file).

### The certificate store

Once a finished battery's archive is copied, the controller reads three of its
members by name, without unpacking it: the lock, the certificate and the
certificate's record, `private/capability-record-<certificate_id>.json`. Each must be
a JSON object of at most 1 MiB. They are stored only when all five checks hold, in
this order:

1. The record's bytes are the certificate's: `publish` writes both as canonical JSON
   from one object.
2. The certificate passed, and its platform is `linux`.
3. Its `environment_hash` is the lock's digest.
4. The lock's `bundle_sha256` is the SHA256 of the bundle the controller pushed.
5. Its `native_implementation_hash` is the fingerprint recorded at launch.

Each store makes a new generation: an owner-only directory under
`cloud/certified/<bundle sha256>/generations/`, its name starting with the run's ID.
The record, the lock and the certificate go into it exactly as read, each through the
ledger's durable write, and nothing writes to the generation again. Only then does
the store replace the pointer, `selected.json` beside `generations/`, to name the new
generation, through the same durable write. The pointer is the only file a store
replaces, so a later pass for the same bundle switches the selection in one step, and
earlier generations stay. A store that fails before the pointer is replaced leaves
the previous selection whole, and its own partial generation stays, named by nothing.
If the pointer is replaced but the sync of its directory then fails, the store
returns `selection_uncertain`: the pointer names the new generation now, but after a
power loss it may name the previous one again, or be absent if there was none. Both
generations are complete, so whichever one the pointer names is whole.

A reader reads `selected.json`, then only the files of the generation it names. A
generation the pointer doesn't name may be incomplete. Nothing reads the store yet.
The run's `certificate` names how the store went, and any outcome but `stored` or
`selection_uncertain` leaves the selection as it was:

| `certificate` | Meaning |
| --- | --- |
| `stored` | All five checks held, and the pointer names the new generation. |
| `selection_uncertain` | All five checks held and the pointer names the new generation, but the sync of its directory failed after the replace, so a power loss may undo the selection. |
| `record_mismatch` | Check 1 failed: the record is not the certificate. |
| `not_passed_on_linux`, `environment_hash_mismatch`, `bundle_mismatch`, `native_hash_mismatch` | Check 2, 3, 4 or 5 failed. |
| `evidence_unreadable` | The archive cannot be read, or a member is missing, repeated, not a regular file, over 1 MiB or not a JSON object. |
| `certificate_unwritable` | The controller could not write the generation, or the pointer failed before its replace. |

A failed battery's evidence is copied but never stored.

### What is bound, and what is only observed

A stored certificate is bound to the platform, `linux`, to the harness's native
fingerprint and, through its environment hash, to the lock: the game executable, the
injector, the mod tree and the pushed bundle's SHA256. The worker checks the harness
archive and uv by size and SHA256 before use, and `uv sync --frozen` installs only
the locked dependencies. The Proton runner, steamrt4, the system packages, the
kernel and the renderer are only observed: no lock or certificate names them. The
worker's pins fix the runner, and its status records the rest on the run, as in a
play run. The worker and the controller are outside the native fingerprint.

### Compatibility

A play run's record and status keep their earlier fields, so an earlier controller,
reconciler or dashboard still reads them. A certify run's record adds `kind`,
`harness`, `beats_seen` and `certificate`, and its status adds the certify stages,
`beats` and `evidence_archive`, which an earlier release rejects. Update every
controller and reconciler that shares the ledger before the first certify launch.

## SSH and the host key

For each run, the controller makes a fresh ed25519 host key with `ssh-keygen`, in
an owner-only temporary directory that is gone before the create is sent. It pins
the public half in an owner-only known_hosts file for the run, in the ledger's
`known_hosts/` directory. The user data is a cloud-config that installs the pair as
the Droplet's only host key and runs one command, `systemctl try-restart
ssh.service`, with nothing that hides its failure: an sshd that started before the
key was installed then serves it, and an sshd that is not running is left alone.
The user data carries nothing else: no login hardening, no sshd configuration, no
token and no game files. A command that succeeds proves nothing on its own; the
controller trusts the Droplet only once the pinned host key and the login both
verify.

Every SSH call uses the system OpenSSH client with one fixed set of options: no
configuration file, only the access key, batch mode, strict checking against the
run's known_hosts file with no global file, ed25519 host keys only, and bounded
connect and keepalive waits. Every call also has a subprocess timeout. OpenSSH runs
a command and sends its input only after both the host key and the login verify.
An unreachable host, a refused login and a host key other than the pinned one are
retried until the boot timeout, because sshd may answer before cloud-init installs
the key. The pin is never replaced, accepted anew or deleted. Any other failed or
timed-out call ends the boot with a named reason.

The Droplet's public IPv4 address is kept in the run record for SSH only; `status`
and the dashboard do not show it.

## Ambiguous creates

A create has a known outcome only when a Droplet ID is recorded for it, or when
the API answered it with a 4xx, the only definite rejection. Anything else, from
a lost response, timeout, dropped connection, malformed reply or 5xx to a
controller crash before the ID was written, may have followed an accepted
create. The run is persisted before the request is sent, so the ledger always
knows a create was attempted.

Such a run moves to `create_unresolved`. It keeps its reservation and its
concurrency slot, shows a `CREATE_UNRESOLVED` alert, and refuses launches.
Every teardown path holds it this way rather than tearing it down: the
controller's tick, boot check and restart recovery, the reconciler's expiry and
boot-timeout checks, `cancel` with or without `--allow-provider-calls`, the
deadline, and the error path of the supervising loop.

The evidence standard is a sighting. The run is released only when its Droplet
is found carrying both tags, and its deletion is verified as for any teardown.
It is looked for three ways on every controller tick and reconciler pass:

1. In the run-tag listing.
2. By its exact name, through the name filter.
3. By ID, for each Droplet create the account action log names since five
   minutes before the attempt, to allow for clock skew.

Nothing else clears the hold, however long it lasts. Empty listings prove
nothing, because a fresh Droplet can be missing from them for a while. An action
log create that is in progress, has no resource ID yet, or names an ID that
answers 404 proves nothing either, because the create may still be under way. A
read that fails or is malformed counts as nothing found. A Droplet that carries
the run's name but not both tags is never touched.

The backstop is that both tags go on in the create request itself, so the
sweeps delete such a Droplet whenever it appears. While its run is held, the
run-tag and name reads above find it. The owner-tag inventory sweeps, at
startup, before each launch and on each reconciler pass, adopt and delete any
owner-tagged Droplet whose run is no longer live.

Clearing a create that the provider never shows is one of the open cases listed
under [Cases that hold](#cases-that-hold). Such a run holds launches and its
reservation indefinitely, which is the intended fail-closed result.

Listings are strict: a missing or wrongly typed `id`, `name`, `status`, `tags`,
`created_at`, pagination link or `meta.total` makes the listing fail. It is never
read as empty.

## Verified teardown

The controller believes a Droplet is gone only on evidence that it was deleted.
DigitalOcean documents no read-after-write guarantee, so the controller relies on
none: a by-ID read and a listing can each lag or disagree. An ID counts as gone
only when both of these hold, in order:

1. It was deleted, shown in one of two ways:
   - A fresh by-ID read showed it with both tags, and the provider acknowledged our
     DELETE with a 2xx. A 404 on DELETE is not an acknowledgment. The
     acknowledgment is recorded durably on the run's resource before any later
     read is trusted, and it is final: the ID is never read for its tags or sent a
     DELETE again, and only the checks in step 2 decide that it is gone.
   - The account action log shows a completed `destroy` action for that ID that
     started no earlier than the run's creation, less the five-minute clock-skew
     allowance. One that failed, is still in progress, names another ID or started
     earlier proves nothing.
2. Afterwards, a by-ID read returns 404 and the run-tag listing omits the ID.

Each DELETE attempt is recorded durably on the resource before the request is
sent. When every recorded ID's DELETE is acknowledged, a pass goes straight from
the deletes to the two absence checks and settles without reading the action log,
so the verified time and the settled cost never include a read of it. An ID with
no acknowledgment can clear only on the action log, so for it the pass reads the
log on the way, within the time left before the pass gives up: the cleanup window,
or a fresh `cleanup_verify_seconds` window for the single pass that retries a
`cleanup_unverified` run. A read cut off at that time, or one that returns after
it, finds nothing. A 404 alone, a read that found no destroy, a read that failed and
a read that ran out of time never clear the ID, and when the window ends the run is
marked `cleanup_unverified`.

Once a run has settled, however it settled, the controller looks its IDs up in the
action log once, so each run's record shows whether the action-log path would also
have cleared it. One 60-second deadline covers the whole lookup: every page,
attempt and wait. Each ID records when the lookup ended, how it ended (`found`,
`unknown`, `failed` or `timed_out`; a record written by an earlier version may hold
`not_found`, which reads as `unknown`) and the best destroy action it found. `found`
is recorded for any destroy that names the ID, an errored or unfinished one included.
Only `found` can carry evidence, and only a completed destroy counts. `unknown`, which
a read that finished without a match records, `failed` and `timed_out` carry none, and
none of them proves that a destroy did not happen. A completed destroy, once recorded,
is never replaced, because a later read may no longer list it. The lookup never
changes the settled run: its state, verified time, settled cost and reservation stay
as settling left them. It is not retried, so a crash between settling and the lookup
leaves a settled run with no lookup recorded.

Before either kind of evidence, a 404 or an empty listing proves nothing. The run
keeps its state, reservation and slot, and later passes read again; if the ID
reads with both tags again, it is deleted then. The same rule applies to every
run: a known ID, an adopted orphan, and a Droplet found for an unresolved
create.

A Droplet being destroyed can read back without its tags. So once a DELETE of ours
has been sent for an ID, a read without both tags neither deletes it again nor
gives it up: the ID stays on the run, and unless that DELETE was acknowledged, it
can clear only on a completed destroy in the action log. Without one, the run is
marked `cleanup_unverified` when the window ends. Only an ID with no DELETE of ours
behind it is given up, as described under
[IDs the controller may not delete](#ids-the-controller-may-not-delete). If a
destroy fails after an acknowledged DELETE, the Droplet still reads back, so the
run is marked `cleanup_unverified` and holds launches until the Droplet reads 404,
for example once it is deleted by hand. The next teardown pass, from a controller
tick or the reconciler, then clears it, with no second DELETE. Both rules fail
closed: a Droplet not shown gone keeps its run held.

Teardown deletes every recorded Droplet and every Droplet listed under the run tag
that also carries the owner tag. Deletion is by ID only; the bulk delete-by-tag
endpoint is never called. Powering a Droplet off never counts, because it still
bills. Failed passes retry with exponential backoff (`retry_base_seconds`, capped
at `retry_max_seconds`).

If a run is not verified within `cleanup_verify_seconds`, it is marked
`cleanup_unverified`, status shows a `CLEANUP_UNVERIFIED` alert, and every new
launch is refused. There is no override. Only a later verified absence, from a
controller tick or `bh cloud reconcile`, clears it.

Resources without the owner tag, or with another controller's owner tag, are
never deleted.

### Reading the action log

An account's action log can be far longer than a full read could cover, so it is
read newest first from page 1, and only back as far as can matter: the run's
creation, less the five-minute allowance, for teardown, and the create attempt,
less the same allowance, for an unresolved create. The read stops after the first
page whose last new entry started before that time, or when no page follows, and
keeps the Droplet actions of the kind it needs that started at or after that time.
Since it does not read every entry, it does not compare what it read with
`meta.total`.

The API documents no order for the log. Newest first is the order observed on a
live account, and the read checks it rather than trusting it: each new entry must
start no later than the new entry before it, across pages too, or the read fails
with `ACTION_LOG_ORDER`. Newer actions arriving between page reads shift later
pages, so a page can repeat entries already read. A repeated ID is not checked for
order again, and its latest reading replaces the earlier one. An entry whose ID is
not a whole number, or whose status is not `in-progress`, `completed` or
`errored`, fails the read, and so does reaching the page bound before that time,
with `TOO_MANY_PAGES`.

The order check covers only the pages read, so it cannot rule out a newer match on
a page the read never reached. A read that finishes without a match therefore
proves nothing: teardown records `unknown`, and for an unresolved create it names
nothing, which leaves the run `create_unresolved` with its reservation unless a
listing finds the Droplet. A read that fails clears nothing: teardown records
`failed`, or `timed_out` when it ran out of time, and an unresolved create again
names nothing. A read that stops early can only miss evidence, which leaves a run
held; it can never clear one.

### IDs the controller may not delete

Two kinds of Droplet are never deleted, because the deletion filter needs both
tags:

- A recorded ID that reads without both tags before any DELETE of ours was sent
  for it. The unmatched watch is written first, and only then is the ID taken out
  of the run's deletable set. A crash between the two writes leaves the ID in both
  places, and the next pass repeats the step.
- An owner-tagged Droplet without exactly one usable run tag, found by the
  reconciler.

Each is recorded in the unmatched watch, `status` shows an `UNMATCHED_DROPLET`
alert for it, and new launches are refused. With no DELETE of ours behind them, no
read clears them: not a 404, not absence from a listing, and not a destroy action
in the log. A run that holds such an ID never settles, so it keeps its reservation
and its slot. Delete the Droplet by hand after checking what it is.

### Cases that hold

Two cases now clear on the action log, as described above, and still need the 404
and the listing check that follow:

- A DELETE whose acknowledgment was lost, for example to a crash before it was
  recorded or to a timeout after the provider accepted it, even while the
  Droplet reads back untagged.
- A Droplet deleted outside the controller, which reads 404 with no
  acknowledgment.

These still hold launches, and the run's reservation where there is one, until an
operator path is designed. Each needs an evidence-backed recovery
path, with no force-clear:

- A create the provider never shows.
- An unmatched Droplet.
- An ID the controller may not delete.

### Alerts

Status derives its alerts, and its exit code, from the durable records that block
launches, through the same function the launch gate uses: each run in
`create_unresolved` or `cleanup_unverified`, each unmatched Droplet, and an
inventory read that did not complete. The run's transition history and the
watch's `found_at` record when each began. No separate alert file is written, so a
crash right after a blocker is committed cannot hide it. Capacity refusals, from
the concurrency limit and the budget, are not alerts, and status exits 0 for them.

An orphan with no ledger run settles from the provider's `created_at`, or from
when it was found if that time is missing or unparseable.

### Status in the dashboard

The dashboard's Cloud runs tab shows the same report. `bh cloud status` and
`GET /api/cloud/status` call one function, so the alerts, refusals, budget and
per-run costs cannot disagree. A report reads each kind of record once, without a
lock, and every field built from a kind of record comes from that one read. It is
not a snapshot across files: a write that lands while the report is being read can
show in it or only in the next report.
Each run reports `cost_usd`, the launch gate's own
estimate ([Budget](#budget)), next to `reserved_usd`, `settled_usd` and
`results_copy`, which is unset until a copy is tried. The report also carries
`read_at`. A ledger path of the wrong type, a directory that cannot be listed, a
run record with no history or a last transition that names another state, a
`torn_down` record with no settled amount, a time without a zone and a negative or
non-finite amount all count as unreadable (`CLOUD_LEDGER_UNREADABLE`), so
`bh cloud status` fails with an error on a damaged ledger instead of printing an
empty report. It builds no provider client and reads no token. See the
[dashboard](dashboard.md#cloud-runs) for the screen, its read-per-request behavior,
error codes and view-only serving mode.

## Budget

Infrastructure spend is bounded separately from model spend. A launch is refused
when its worst case, `max_run_hours × hourly_price_usd`, exceeds the remaining
`infrastructure_budget_usd`. Live runs count at the larger of their reserved worst
case and their elapsed hours at the hourly price; torn-down runs count at their settled cost.
`max_concurrent_workers` is 1 until parallel runs arrive.

## Ledger

The ledger holds one JSON file per run in `cloud/runs/`. Each write survives power
loss, not just a process crash: a temporary file in the same directory is written,
flushed and synced, renamed into place, and then the directory is synced. A new
directory is synced into its parent. A crash at any point leaves the previous
version readable. The intent record written before a create holds the run ID,
the original absolute deadline and the spend reservation. The controller
and the reconciler serialize on `cloud/ledger.lock`. The controller holds it for
one operation at a time and waits up to 30 minutes for it. The reconciler waits
30 seconds and then exits with `LEDGER_BUSY`. Each run's pinned host key is in
`cloud/known_hosts/`, in an owner-only file named after the run, and each copied
result is in `cloud/results/`, likewise.

Each run may also have an owner-only file in `cloud/networks/`, named after the
run, with the shape of the provider's `networks` object. It comes from the first
read that found the Droplet active and carried that object, and later reads don't
change it. The shape keeps field names and the type of each value and drops every
value, so it holds no address. A field name longer than 64 characters is recorded
as `"?"`, and a shape over 4 KB keeps only its top-level type. The file sits
outside `cloud/runs/`, so a reconciler from an earlier version still reads the
ledger, and failing to write it never stops a run or its teardown. If a run fails
with `no_public_ipv4`, the file shows what the provider sent.

## Limits

Two live runs have been made. This section separates what they showed from what is
still unproven.

### What has run live

- **Run 1 (2026-11-27).** It made real provider calls, ran the host-key bootstrap on
  a real Droplet, connected over SSH with the pinned host key, and ran the worker
  and the game. It then failed during play, so it is not a completed run.
- **Run 2.** It played one unattended scripted game to a normal game over and copied
  the results back. It then verified teardown: the provider acknowledged the DELETE,
  the controller verified the Droplet gone, and the account action log held a
  completed destroy action that matched the Droplet.
- **Address extraction and SSH.** In run 2 the controller took a valid public IPv4
  address from the provider's reply and connected over SSH.
- **The size check.** In run 2 the preflight's size check ran against the real
  provider. The size it selected was available in its region and priced under
  `hourly_price_usd`. The row kept for that size has the field types the controller
  reads. That row is a command-line view of the listing, not the raw API reply.

### What is still unproven

- **The network shape.** The controller now records the shape of the provider's
  `networks` object (see [Ledger](#ledger)). No live run has recorded one yet.
  Address extraction worked, but that is functional evidence, not an inspection of
  the shape. No mismatch was seen.
- **Two recovery paths.** A lost DELETE acknowledgment, and a Droplet deleted
  outside the controller. Both can clear on the action log (see
  [Cases that hold](#cases-that-hold)), and both are tested offline only. Run 2's
  destroy entry shows that a matching entry is real. It does not show that these
  cases work live.
- **Everything beyond one scripted run.** The reconciler on its own timer, recovery
  after a crash, model-driven play and parallel runs have never run live. The only
  completed live run is one scripted game, with the controller in the foreground.

### Other limits

- Xvfb runs in its own unit, outside the game's memory limit.
- Only Droplets are created. The ledger records each resource's kind so firewalls
  and SSH keys can join later.
- All tests use a fake provider or a fake HTTP transport, a fake SSH transport, a
  fake machine for the worker, and an in-process fake of the game's local API for
  the driver. The two live runs are the only real checks.
