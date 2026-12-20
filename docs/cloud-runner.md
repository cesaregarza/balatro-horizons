# Cloud runner

The cloud runner uses disposable DigitalOcean Droplets. [Benchmarks](#benchmark-queues)
reuse a worker across games. In an ordinary batch each game gets its own worker.
The controller checks its access, creates the Droplet
with a host key it pinned in advance, and installs and starts the worker over SSH.
A play run, the default, runs one harness episode with the heuristic agent and no
model, under the run gate and the certificate the launch checked. A model run plays
it with a model instead, whose key stays on the controller; see
[Model runs](#model-runs). The controller copies the episode's store back before it
tears the Droplet down, and imports it once the Droplet is gone. A certify run
certifies the runtime instead; see [Certification job](#certification-job).

During teardown, the controller confirms that the provider no longer has the Droplet
before it marks the run torn down. If it cannot confirm that, the ledger keeps the
run flagged, and the open cases listed under [Cases that hold](#cases-that-hold)
hold new launches. Recovery while the controller is down needs the reconciler, which
must run separately; see [Cleanup timer and phone alert](#cleanup-timer-and-phone-alert).

The laptop and desktop native path is unchanged. The package lives in
`src/balatro_horizons/cloud/`, outside the execution manifest. The [shared Claude and OpenAI transport](restore-compatibility.md#claude-and-openai-cloud-transport)
is part of that manifest.

## Commands

| Command | Provider calls | Purpose |
| --- | --- | --- |
| `bh cloud status` | none | Ledger, launch gate, budget, the last inventory read and active alerts. Exits 1 while an alert is active. |
| `bh cloud launch RUN_ID [RUN_ID ...] --allow-provider-calls [--kind KIND] [--seed-file FILE --workers N] [--config CONFIG] [--deck DECK] [--stake STAKE] [--agent AGENT --allow-paid --max-episode-cost-usd USD --max-batch-cost-usd USD] [--access-config FILE]` | yes | Start the controller, re-evaluate existing runs and the owned inventory, run the preflight, launch a batch of one or more runs, using [reusable workers](#benchmark-queues) for seeded play with `--workers N`, supervise until every run is torn down, then import any pending store. See [Batches](#batches). `KIND` is `play`, the default, which runs one harness episode, `certify`, or `check` (with `--seed-file FILE` and `--slot N`); see [The episode](#the-episode), [Certification job](#certification-job) and [Fixed-seed opening checks](#fixed-seed-opening-checks). A play run's episode runs `CONFIG`, a path inside the harness, `configs/smoke.yaml` unless named, with the deck and stake its config names unless `--deck` or `--stake` replaces one; see [Deck and stake](#deck-and-stake). Any `AGENT` but `heuristic` makes a model run, which needs `--allow-paid` and both caps; see [Model runs](#model-runs). Prints each machine outcome as it becomes known. Exits nonzero if any line is neither `launched` nor `duplicate`, or if any alert is active at the end. |
| `bh cloud cancel RUN_ID [--allow-provider-calls]` | only with the flag | Without the flag, record the request for the controller. With it, also tear down now, then seal any model run's spend that no proxy holds; see [The spend file](#the-spend-file). |
| `bh cloud reconcile --allow-provider-calls [--ledger-id ID]` | yes | Tear down expired runs and orphans, look for the Droplets of unresolved creates, and verify each, then seal any model run's spend that no proxy holds. Safe from a timer while the controller is down. Given `--ledger-id`, it first refuses any other ledger, or one minted for a controller other than the settings' `controller_id`; see [Cleanup timer and phone alert](#cleanup-timer-and-phone-alert). |
| `bh cloud alert --ledger-id ID --cloud-config FILE` | none | Post the active alerts to the phone when they change. The URL and the token come from `BH_ALERT_URL` and `BH_ALERT_TOKEN`. See [The phone alert](#the-phone-alert). |
| `bh cloud mint-identity` | none | Give the ledger its identity, once, and print its ledger ID. See [The ledger's identity](#the-ledgers-identity). |
| `bh cloud launcher --deployment FILE [--allow-provider-calls] [--check]` | only with the flag | One start of the launcher that acts on the dashboard's launch requests. See [The launcher](#the-launcher). |
| `bh cloud owner-enroll --deployment FILE` | none | Enroll the owner's passkey, in person, with the dashboard stopped. See [The enrollment ceremony](#the-enrollment-ceremony). |

Every command that can reach DigitalOcean refuses with
`PROVIDER_CALLS_NOT_ALLOWED` unless `--allow-provider-calls` is given, as
`--allow-paid` does for model calls. The launcher instead runs with provider calls
off; see [The launcher](#the-launcher). The token is read from `DIGITALOCEAN_TOKEN`
when the client is built and is held only in the HTTP client's headers. It is
never logged, written to the ledger, sent as user data or printed.

Settings live in `configs/cloud.yaml`, not `config.py`; pass another file with
`--cloud-config`. The ledger lives under `--data-dir`, in `cloud/`.

## Access settings

Operations owns the controller's SSH key, the firewall and the game bundle, and
sets up the key and the firewall once; no run creates either. Their values live in
`private/cloud-access.yaml`, which git ignores, or in the file `--access-config`
names. Only `launch` and `stage` read them, so `status`, `cancel` and `reconcile`, and with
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

### Private NYC3 worker cache

The controller can serve the game bundle and the release's Git archive from a
private DigitalOcean Space in NYC3. It uses the origin directly. Leave the CDN
off, object permissions private and file listing restricted. Use a dedicated
bucket. Keep the bucket keys in the controller's secret store.

1. Install the controller with `uv sync --locked --no-dev --group spaces`.
   Worker environments omit this group.
2. Before activating a clean release, give only the staging process a temporary
   bucket-scoped read/write key. Inject `BH_WORKER_SPACES` as a JSON object with
   `bucket`, `key_id` and `secret` from the secret store. Run
   `bh cloud stage --cloud-config PATH --access-config PATH --allow-provider-calls`
   in the release. It checks the bundle, packs the same commit as launch, skips
   matching objects under `worker/v1/<sha256>` and checks that each anonymous
   operation is denied: listing the bucket, and a HEAD and a one-byte GET of each
   archive. It never reads a response body. Revoke the writer after staging.
3. Give only the launcher a **read-only** key for that bucket in the same
   variable. A fresh worker receives a signed GET for each archive over pinned
   SSH stdin. Each URL lasts two minutes. The worker checks the exact byte
   count and SHA256 before replacing a file and checks again before unpacking.
   A cache miss, invalid download or timeout falls back to the original SSH
   transfer within the remaining boot deadline. Without the variable or outside
   NYC3, the controller uses SSH directly.

While it signs a request, staging or launching, the controller holds the SDK's
`botocore` and `urllib3` loggers and every logger under them at WARNING. Their DEBUG
records would hold the canonical request, the string to sign and the signature.

The private `cloud/transfers/<worker_id>/` directory records each archive's
latest fetch outcome, expected bytes and elapsed seconds. Reusing a worker
doesn't fetch the archives again. Seeds, certificates, tokens and result
archives stay on their existing SSH paths. Staging creates no Droplets and
starts no games.

## Workers and games

A run is two records. Its **worker** is the machine: its Droplet, its tags, its
deadline, its reservation, its teardown and its settlement, in `cloud/runs/<run_id>.json`.
Its **game** is what the machine plays: its kind, batch, harness, certificate, config,
model, seed reference, status, archive copy, import and result, in
`cloud/games/<game_id>.json`. Every ownership path, creation, teardown, the reconciler,
clearance and the gate, reads workers alone, so in that code "run" means a worker, and
its run tag `bh-run:<run_id>` names the worker. A game holds no money and no create
field. In a benchmark, the worker has its own ID and its `games` list records every
assignment in order. Each game names the machine in `worker_id`. Ordinary launches
use the same ID for the worker and game.

Two deadlines bound them. A worker lives `max_worker_hours` from its create, and its
reservation covers that whole lifetime. Unset, as in settings written before this
release, `max_worker_hours` is `max_run_hours`, and the reservation is exactly what it
was; set, it must be at least `max_run_hours` (`WORKER_HOURS_BELOW_RUN_HOURS`). A game's
limit is `max_run_hours` from its start, and never past its worker's deadline. The
worker's deadline counts from the create, so the reservation, the overdue alert and the
reconciler's stale teardown all read the one deadline the record holds, and a boot that
runs long eats into the worker's hours rather than extending them. The worker's
`bh-worker-<worker_id>` unit ends at the worker's deadline, and the game's `--deadline`
at the game's. The display unit, `bh-display-<game_id>`, stays on the game's deadline,
because it belongs to one game.

Each step that writes both records has an order, and a crash between the two writes
reads one way:

- **Benchmark admission** binds every seed privately, records each worker before
  creating it and assigns a game only after the create resolves. A claim precedes
  the game record and then the worker list update. Recovery can finish that link.
- **Ordinary admission** writes the game, `assigned`, then the worker, then sends the create. A
  game still `assigned`, with no `start_sent_at`, whose worker record never came had no
  Droplet: status lists it under `not_admitted`, the launch request counts it refused,
  and the next reconcile or restart ends it as `refused`. It holds and deletes nothing.
  Only that crash leaves a game with no worker record. Any other unended game with none
  is damage, held as `LEDGER_DAMAGED` like a live worker whose game can't be read, below:
  it keeps its state, unended and unjudged, nothing is ended, deleted or made
  launchable, and its cleanup is the operator's.
- **The start** writes the game's `start_sent_at` and its limit under the worker's run
  lock, then sends the start. A stop takes the same lock: if it comes first, no start
  is sent; once `start_sent_at` is written, the game counts as started, sent or not.
- **A game's end** is written before its worker's teardown begins, with the same
  reason. A live worker whose game has ended is torn down as `game_ended`.
- **Any other teardown**, such as a cancel, the worker deadline, an orphan or a boot
  failure, settles the worker first, then ends its game with the worker's reason. A
  game whose worker is torn down counts as ended until then; settlement, the
  reconciler and a restart each end it.

The worker settles once, and its seeded game is then judged once. A verdict that would
rest on a spend file not yet final is left pending until a seal; pending reads as played.
Ending a game a crash left unended, by the reconciler or a restart, judges nothing. A crash
after the settlement, or a judgment write that fails, can leave the game unjudged too. So
every seal, under the locks that prove no proxy is alive, then judges each seeded game of
a torn-down worker it covered that is still unjudged, by what the sealed file says:
`spend_not_final` only when the file could not be sealed. A restart's recovery seals every
spend; a controller's tick seals its idle model runs; `bh cloud reconcile` and
`bh cloud cancel` seal when they get the controller lock. A skipped seal judges nothing.
This covers games recorded by this release: a record written before it is never judged
again, judged or not. A written judgment never changes, and nothing is sent again. A
live worker whose game file is missing or does not read is held as `LEDGER_DAMAGED`: the
controller's step, a restart's recovery, the reconciler and the gate all stop on it, and
nothing is deleted on a guess. The one exception is the shared stop after an error on the
supervising loop, which still tears every supervised worker down as `controller_error`,
held workers included: a held worker stays supervised, though its step no longer runs.
Status refuses to build its report, so `bh cloud alert` posts `CLOUD_LEDGER_UNREADABLE`.

With the controller down, a worker whose game has ended stays up until its worker
deadline, when the reconciler tears it down: that deadline is the backstop. A running
controller tears down a free worker as soon as it has no further assignment.

A record written before this release has no `games` key and holds its one game's
fields itself. Its game fields are never rewritten: its game is read through a read-only
view, and the first write any game path needs saves `games/<run_id>.json`, which wins
over the view from then on. Its machine fields are still written by a teardown,
settlement or orphan adoption, in the old shape and with no `games` key.

The deploy is forward-only. An earlier release rejects a worker record's `games` key
and doesn't read `games/`, so once a new record exists it cannot read the ledger. Deploy
only on a quiescent ledger, and roll back only while no record has `games`.

## Run lifecycle

1. **Preflight.** Once the launch gate admits a launch, a batch's runs all at
   once, the controller reads the provider, the bundle and its own checkout, and
   refuses with the codes listed below. The preflight creates nothing and runs
   before the run is recorded, so a refusal leaves no record. It is the one
   exception to persisting a run before any provider call.
2. **Harness and certificate.** The controller packs its checkout's HEAD as the
   run's harness, once for a batch; see [The harness](#the-harness). A play run
   then loads its episode's config, checks a model run's model, and reads the
   certificate selected for the bundle, and refuses unless that certificate can run
   the episode; see
   [The certificate a play run uses](#the-certificate-a-play-run-uses) and
   [Model runs](#model-runs).
   These refusals leave no record either.
3. **Persist first.** The game, with its harness and a play run's certificate, then
   the worker, with its absolute UTC deadline (`now + max_worker_hours`) and its
   reservation, are written before the create.
4. **Create.** One Droplet is created with two tags, the owner tag
   `bh-owner:<controller_id>` and the run tag `bh-run:<run_id>`, the registered SSH
   key, and user data that installs the run's host key. See
   [SSH and the host key](#ssh-and-the-host-key).
5. **Install.** Once the Droplet is `active` and has a public IPv4 address, the
   controller connects over SSH. It pushes the worker program, its reset, the stages
   both jobs share, the job's own stages and the pins. The bundle and harness come
   from the [private cache](#private-nyc3-worker-cache) or over SSH. The controller
   pushes a play run's certificate and a model run's token into the game's directory. It
   records the game's start and its limit, opens a model run's link to its proxy,
   then starts the worker detached with `systemd-run`, setup then the game in one unit
   that ends at the worker's deadline, the game ending at its own, so no tick waits on
   the install. Each call starts only while time is left before the boot and run
   deadlines, so a call that returns after one has passed is followed by the
   teardown alone. Each later tick reads the worker's status file over SSH.
6. **Start.** The run stays `provisioning` until the worker reports that the
   episode, or a certify run's battery, has started, or that it has already
   finished, then moves to `running`.
7. **Supervise.** Each tick starts a step for each live run that has none in
   flight, on a thread of its own. A step re-reads the run, reads the worker's
   status, and tears the run down on the first reason that applies. See
   [Progress and the heartbeat](#progress-and-the-heartbeat) and
   [Batches](#batches).
8. **Bring home.** Once a read finds the worker finished, or finds that it failed
   after its last stage began, the controller copies the worker's archive back. It
   then stores a certify run's certificate, and tears the run down in the same step.
   See [The archive copy](#the-archive-copy).
9. **Tear down and settle.** Verified teardown settles the elapsed time against
   the infrastructure budget. The run record keeps the worker's latest report.
10. **Import.** The controller verifies benchmark games during play and finishes
    pending imports at idle. See [The store import](#the-store-import).

The preflight reports every check that fails, in this order:

| Code | Refused when |
| --- | --- |
| `SSH_KEY_NOT_REGISTERED` | The account has no key with `ssh_key_fingerprint`. |
| `FIREWALL_NOT_RESTRICTED` | The firewall is missing, does not target the owner tag, or does not admit SSH from at least one single address, and nothing else. It needs at least one inbound rule. Each rule must be TCP port 22 with at least one source, and each source must be a single IPv4 address (/32), never a tag, Droplet or load balancer. Outbound rules are not checked, because the worker needs HTTPS and DNS out. |
| `SIZE_NOT_OFFERED` | The size is unavailable, or not offered in the region. |
| `PRICE_UNDERSTATED` | The size's hourly price is higher than `hourly_price_usd`, the price the budget reserves at. |
| `BUNDLE_MISMATCH` | The bundle's file name, size or SHA256 differs from its descriptor. The size is checked first, then the SHA256, read in chunks. |
| `HARNESS_TREE_DIRTY` | Git reports a change in the controller's checkout, tracked or untracked, so its commit would not name what runs. |
| `HARNESS_UNAVAILABLE` | Git cannot read the checkout. Once the preflight passes, a harness that cannot be packed or written also refuses with this code, before anything is recorded. |

A provider read that fails or is malformed refuses with `PREFLIGHT_UNVERIFIED`
in place of the provider's checks, since none was made; the checkout is still
checked. A run's host key that cannot be made or pinned refuses with
`HOST_KEY_UNAVAILABLE`, also before anything is recorded.

### The harness

Once the preflight passes, the controller packs its checkout's HEAD with
`git archive`: the commit's whole tree, which has what `uv sync`, the episode and
the battery need. The preflight refuses a checkout with any change, so the commit
names exactly what runs. The archive is kept owner-only in `cloud/harness/`, named
after the run, or for a batch after its first run; see [Batches](#batches). The run
records the commit, the archive's size and SHA256, and the native fingerprint of
the source files inside it, read from the archive itself. The install pushes the
archive after the bundle, and the start passes the kind and the archive's size and
SHA256.

### The certificate a play run uses

Right after the pack, a play launch loads the episode's config from the packed
harness and checks a model run's model (see [Model runs](#model-runs)). It then
reads the certificate selected for the pushed
bundle's SHA256 from [the certificate store](#the-certificate-store): the pointer,
`selected.json`, then only the generation it names. Each read is capped at 1 MiB,
follows no link and takes only a regular file. The launch repeats every check the
store made, in the store's order, starting with the record check. It then adds the
checks the run gate on the Droplet makes against this harness and the deck and
stake the episode's config loads, `RED` and `WHITE` for `configs/smoke.yaml`. A
refusal on the Droplet would cost a run; at launch it costs nothing. The first check
that fails refuses the launch:

| Code | Refused when |
| --- | --- |
| `CERTIFICATE_NOT_SELECTED` | No pointer names a generation for this bundle. |
| `CERTIFICATE_UNREADABLE` | The pointer, the certificate, its record or the lock cannot be read: it is missing, reached through a link, not a regular file, over 1 MiB or, apart from the record, not a JSON object. A pointer that names no valid generation, and a certificate with no valid `certificate_id`, refuse the same way. The record is the generation's `capability-record-<certificate_id>.json`, named by the certificate's ID as the store names it. |
| `CERTIFICATE_RECORD_MISMATCH` | The record's bytes are not the certificate's, checked right after the reads. |
| `CERTIFICATE_NOT_PASSED_ON_LINUX` | The certificate did not pass, or its platform is not `linux`. |
| `CERTIFICATE_LOCK_MISMATCH` | Its `environment_hash` is not the digest of the generation's lock, or that lock's `bundle_sha256` is not the pushed bundle's. |
| `CERTIFICATE_HARNESS_MISMATCH` | Its `native_implementation_hash` is not this harness archive's native fingerprint. |
| `CERTIFICATE_CONFIGURATION_MISSING` | The config's deck or stake is not on the standard list. |
| `CERTIFICATE_PROFILE_MISSING` | The certificate has no single SHA256 `profile_hash`, as an old-schema certificate does. |
| `CERTIFICATE_PROFILE_EVIDENCE_MISMATCH` | The generation's two runtime audits fail the store's check 6, or are missing, as in a generation an older store wrote. |

On one of these refusals nothing is recorded or created, and the packed harness is
removed. The launch only reads the store. A launch that passes records
`certificate_used`: the generation's name and the certificate file's size and
SHA256. The install pushes that generation's certificate after the harness, and
the start passes its size and SHA256.

### The worker's stages

The worker is a standard-library Python program in `cloud/worker/`. It is copied to
the Droplet with `reset.py`, the reset before each game; `diagnostics.py`, which reads
what a failure leaves; `capture.py`, which keeps a play game's own record of how its game process ran; `harness_setup.py`, the stages both jobs share; the job's own
stages, `episode.py` for play or `certify.py` for certify; and `pins.toml`, which
pins each download by URL, size and SHA256. It runs under `python3 -I`, which keeps
its own directory off the import path, so it loads each of these files by its path, as
it reads the pins.

It runs as two invocations, which the controller's one detached unit,
`bh-worker-<run_id>`, starts in turn: `worker.py setup --worker-id <id>` once, then,
only once setup exits 0, `worker.py game` with the game's ID, its assignment and the
worker's ID, then the job's arguments. On reuse the controller runs the reset first
and starts the next game directly after it verifies the reset. Setup writes
`setup.json` and `setup.log` in the worker's directory. Each game writes its own status
and log in a root-only directory of its own, `/var/lib/bh-worker/games/<game_id>/`,
beside everything else the game alone reads or reports: its certificate, a seeded or
check run's seed, a model run's token and socket, the boundary marker, a check run's
receipt and scratch store, the episode's store, the archive and the reset's record.
Each status, and its archive's descriptor, names the identity its invocation was given.
The unit ends at the run's deadline. A file that cannot load fails setup's `packages`
stage, or a game's `reset` stage, as `<name> unreadable` before anything changes; a
game whose arguments do not parse has no directory yet, so it reports `bad arguments`
in setup's status. Before each stage starts, the worker writes the stage to its status
file, renamed into place so a reader never sees half of it. A failure writes `failed` with the stage, a short reason, and capped
tails of the worker's log and of the display's stderr, and after a failure in the
episode or the battery, what the game left: see `observed` below. Each of these is
collected on its own, and one that cannot be collected reads `unavailable` without
changing the failure, the archive or the status write. The worker then exits.

Setup runs the first two stages. Each game runs the rest, then its job's own:
`certificate`, `model_link` for a model run, and `episode` for play (see
[The episode](#the-episode)), or `battery` for certify (see
[Certification job](#certification-job)).

1. `packages`: wait for cloud-init and record its final status, which shows
   whether the user data's command failed; each game's status repeats it. Then turn
   off the image's own package changes: mask apt's daily download and upgrade, their
   timers and unattended-upgrades, let an upgrade already running end, stop them all
   and read each back as masked and stopped. An upgrade during a game changes its
   packages and restarts its units, so a unit that can't be proved off fails setup
   with `package upgrades not held`, or `package upgrades still running` when an
   upgrade outlasts apt's time limit, and the worker takes no game. Then add the i386
   architecture and install the apt package list in `pins.toml`.
2. `dependencies`: download GE-Proton, the two UMU packages and uv, which is also
   pinned by version, and check each one's size and SHA256. Only then install the
   packages and unpack uv. Only these and the downloads outlast a game.
3. `reset`: see [The reset](#the-reset). It fails the game, under its own name, unless
   it proves the machine clean.
4. `bundle`: check the pushed bundle's size and SHA256 against the descriptor
   values the controller passes, then unpack it. The bundle is a tar archive whose
   top level holds the game's executable and its mod directory. A bundle that
   nests them in a directory, such as `game/`, fails this stage.
5. `harness`: check the harness archive's size and SHA256, unpack it root-only
   under the worker's directory, then run `uv sync --frozen --no-dev` there, within
   15 minutes. That installs the Python version the archive names and its locked
   dependencies. The package runs from there, so its root and both fingerprints
   read the archive's files. A failure is named by its program, such as
   `uv exit 2`. For `uv sync`, the Droplet must reach the package index and the
   host uv downloads Python from.
6. `user`: create the unprivileged account `player` and its group, both at UID and GID
   2000, and its home, which the reset left none of, check the runner's download again
   and unpack it there, and move the game in.
7. `display`: start Xvfb in its own transient unit, `bh-display-<game_id>`, and a
   timer, `bh-deadline-<game_id>`, that stops every `bh-game-*` unit at the game's
   deadline, since the Linux bridge starts its games with none. Both end by the
   deadline, as the worker's own unit does. Then check within a bound that display
   `:99` answers while Xvfb is still running, and record `glxinfo -B`. The probe
   runs as the game user in a bounded transient service with a private keyring.
   Opening a login session for this check left kernel keys behind after teardown
   and prevented the worker from accepting the next game.
8. `lock`: write `private/machine.yaml` with the platform `linux`, the game's
   directory as the runtime and the worker's 180-second startup cap as the launch
   timeout. Write the runtime's token file afresh, owner-only, and its checkpoint
   folder for the run user. Then run `bh native lock` with the pushed bundle's
   SHA256.

The job's long commands, the episode's and the battery's, run in the unpacked
archive with exactly the Linux bridge's four machine variables, and a model run's
episode with its token and its proxy's socket beside them, so the runtime's token
reaches neither. Their output is dropped. The Linux bridge starts each game they play as
the run user, in its own transient unit; see
[the game interface](game-interface.md#linux-bridge).

The runtime's token is made on the Droplet and never leaves it. It is taken out of
the log tails, and it reaches the runtime only through its token file, never a
command line. On the way out the worker records what it observed, because the apt
packages and steamrt4 are not pinned: the kernel, a digest of the installed package
list, the steamrt4 build, cloud-init's final status and the renderer. Each is capped
in size.

### The reset

Before each game, its first stage removes whatever the game's user could have
written, and what an earlier game left as root. The game user is always `player` at
UID and GID 2000, so the reset finds what an earlier game left by that number, even
when the account itself is gone. No image's default account takes 2000: cloud-init may
add one at 1000, as it can on DigitalOcean's Ubuntu image, and the reset never touches
it.
Nothing certified records the number.

It first looks the account and its group up with `getent`, each by name and by number.
`getent` exits 0 when it finds the key and 2 when there is none. Any other exit fails the
stage as `getent exit <code>` before anything is removed, so a lookup that fails never
reads as no account. An entry found must be `player` at UID and GID 2000. A `player` at
another number, or the number under another name, fails the stage as
`game user mismatch: <database> <key>`, again before anything is removed, so the sweep
below never deletes another account's files.

It then stops every game, display and deadline unit, clears the failed state of any
such unit, which would keep it listed, and kills UID 2000's processes until none is
left, within 30 seconds. If any is left, the stage fails as
`reset drain failed: processes`, and nothing is deleted.

Only after that clean drain does it read `/proc/self/mountinfo`, once, and plan what it
deletes. The home, which holds the Wine prefix, the game and the runner, the harness
with its native lock and the bundle's staging go by path, whole, so the walk below never
enters them. The walk finds every entry that UID 2000 or GID 2000 owns on every mounted
filesystem, at any depth and following no link, the POSIX message queues' mount
(`mqueue`) among them; what it finds goes whole. Every mount point in the table, swept
or not, is a boundary, known by its place in the table, never by its device, so a bind
mount on the same filesystem is one too: the walk never takes or enters one, and walks
each swept mount as a root of its own. Before anything is deleted, the reset refuses
one UID or GID 2000 owns, as `reset boundary: owned mount`, and anything planned for
deletion whole that is a mount point or has one beneath it, as
`reset boundary: mount under <home|harness|staging|owned|earlier>`. Paths are compared
by whole components, so `/srv/player2` is not beneath `/srv/player`. The display's
socket and lock are unlinked, never deleted as trees: a directory at either path refuses
the reset, again before anything is deleted, as `reset boundary: display not a file`.
Before it lists what an earlier game's directory holds, it checks the games directory,
`/var/lib/bh-worker/games`, and each entry in it but this game's own, by its own status
and following no link: each must be a directory, not a link and not a mount point in
the table. Anything else refuses the reset before anything is deleted, as
`reset boundary: earlier game not a plain directory`.
The record keeps
the planned counts and the refusal. With the plan cleared, it deletes the account,
without `userdel --remove`, since the home goes by path, and its group, then what was
planned and the display's socket and lock. The walk leaves out these types, for these
reasons:

| Type | Why it is left out |
|---|---|
| `proc` | A view of the processes; the processes proof covers them. |
| `sysfs`, `securityfs`, `debugfs`, `tracefs`, `configfs`, `efivarfs`, `fusectl`, `binfmt_misc` | Kernel interfaces only root writes. |
| `pstore` | The kernel's crash records. |
| `bpf` | Pinned BPF objects, which only root may pin. |
| `cgroup`, `cgroup2` | The units' control groups; the units proof covers them. |
| `devpts` | The processes' terminals, which end with them. |
| `autofs` | A mount trigger; what it mounts is listed and swept on its own. |
| `squashfs` | A read-only image. |

It removes every SysV IPC object, shared memory, semaphore set or message queue, whose
owner or creator has UID or GID 2000, as `/proc/sysvipc` lists them, with `ipcrm`. Each
earlier game's directory is emptied but for its status and its reset's record. The
game's own stages then rebuild the home, the runtime, the runner and the harness from their checked archives, at the paths they had, so the
certificate's runtime contract and the native lock name the same paths for every game.

It then proves each is gone: no such unit listed; no process of UID 2000; no account
and no group found by name or number; no home, harness or staging; no entry of UID or
GID 2000's on a swept mount; no mount point that UID or GID 2000 owns, which the sweep
can't delete, such as a login's runtime directory; a message-queue mount in a table read
again for the proofs, so the queues were swept; no SysV IPC object of theirs; no kernel key of UID
2000's, as `/proc/key-users` counts them; no display socket or lock; and no earlier
game's files. The kernel collects the keys of ended processes a little after they end,
so the key count is read again every half second until UID 2000's row goes, for up to
15 seconds. Kernel keys are proved, not removed: a key left after that fails the reset.

It writes `reset.json`, root-only in the game's directory, with the game's identity; the
pinned UID and GID, each lookup's outcome (`found`, `absent`, `exit <code>` or
`mismatch`), and whether the machine is `fresh`, with no earlier game's directory, or
`reused`; the drain's outcome (`clean` or `processes remain`); the planned counts of
mounts, owned entries, owned mount points and earlier games' entries; a refusal, if
any; what it removed; and each proof. A drain that leaves a process fails the stage as
`reset drain failed: processes`, a plan that a mount point refuses fails it as
`reset boundary: owned mount`, `reset boundary: mount under <target>`,
`reset boundary: display not a file` or
`reset boundary: earlier game not a plain directory`, and a proof
that fails fails it as `reset unproved: <proof>`; each keeps its name in a check run's
closed status. A check that fails, such as `pgrep`'s, fails it by its own reason.
Either way the run ends `worker_reset_failed`: the worker is retired, never given
another game.

On a reused worker, the controller checks the reset before delivering the
next input. A missing or failed proof stops assignment and retires that
worker. The ledger retains the failed check as a fixed code in a
`reset_failed` event. The dashboard counts a game whose start was never
sent as unstarted, including an assignment that failed this check.

Not proved: what the left-out filesystem types hold, for the reasons in the table;
abstract Unix sockets and file locks, which end with the processes that hold them, as
the processes proof shows; a mount root makes between the table's read and the deletion
(the game user, with no process left, cannot make one); and anything the game user could leave
outside the classes above. Nothing else is swept or proved.

### The bundle's mod tree

The bundle's mod directory is the Windows bootstrap's mod tree with one file
replaced. `native/linux/isolation.lua` takes the place of `HorizonsIsolation/isolation.lua`,
and it is byte-identical to the one retained in the certified Linux bundle. The Windows
bootstrap and its instrumentation check read only `native/isolation`.

The steps below stage that tree from public inputs only: the two pinned upstream archives
and this checkout. They follow `scripts/bootstrap_native.py`'s mod-tree steps. They write
into a new folder and never touch a live bundle or install. Run them from the checkout's
root with `OUT` set to a folder that does not exist yet. The commits must equal the
bootstrap's `BOT` and `SMODS`, and the overlay hash must equal the file's SHA256. A test
checks both.

```bash
set -euo pipefail
BOT=e7c6db8a9ad88318f6e4128eefd6e61aafc94885
SMODS=39182f0cc7b1af86d3d3d6afc5422661a07b4312
OVERLAY=2dad2e35ee5b18709fffea49e780ef716f0f2beea39e0cbd1901086f785384ff
OUT=/path/to/a/new/folder
test ! -e "$OUT"
mkdir -p "$OUT/vendor"
echo "$OVERLAY  native/linux/isolation.lua" | sha256sum -c -
curl -fsSL -o "$OUT/vendor/smods.tar.gz" "https://codeload.github.com/Steamodded/smods/tar.gz/$SMODS"
curl -fsSL -o "$OUT/vendor/balatrobot.tar.gz" "https://codeload.github.com/coder/balatrobot/tar.gz/$BOT"
python3 -I - "$PWD" "$OUT" "$SMODS" "$BOT" "$OVERLAY" <<'EOF'
import hashlib, json, shutil, sys, tarfile
from pathlib import Path

repo, out = Path(sys.argv[1]), Path(sys.argv[2])
smods, bot, overlay = sys.argv[3:]
sys.path.insert(0, str(repo / "src"))
from balatro_horizons.game.patches import patch_rearrange

mods = out / "Mods"
ignore = shutil.ignore_patterns(".git", "docs", "tests", ".github", ".claude", ".mux", "__pycache__")
for name, upstream, commit in [("smods", "smods", smods), ("balatrobot", "balatrobot", bot)]:
    with tarfile.open(out / "vendor" / (name + ".tar.gz")) as archive:
        archive.extractall(out / "vendor", filter="data")
    shutil.copytree(out / "vendor" / (upstream + "-" + commit), mods / name, ignore=ignore)
bot_dir = mods / "balatrobot"
start = bot_dir / "src/lua/endpoints/start.lua"
start.write_text(start.read_text().replace(
    "G.GAME.viewed_back:change_to(deck_data)",
    "if G.GAME.viewed_back then G.GAME.viewed_back:change_to(deck_data) end"))
rearrange = bot_dir / "src/lua/endpoints/rearrange.lua"
rearrange.write_text(patch_rearrange(rearrange.read_text()))
for leftover in (".claude", ".mux"):
    if (bot_dir / leftover).is_dir():
        shutil.rmtree(bot_dir / leftover)
shutil.copytree(repo / "native/isolation", mods / "HorizonsIsolation")
for extra in (repo / "native/patches").glob("*.lua"):
    shutil.copy2(extra, bot_dir / extra.name)
with (bot_dir / "balatrobot.lua").open("a") as stream:
    stream.write('\nassert(SMODS.load_file("horizons.lua"))()\n')
# The one Linux difference, written only once its bytes match the pinned hash.
data = (repo / "native/linux/isolation.lua").read_bytes()
if hashlib.sha256(data).hexdigest() != overlay:
    sys.exit("overlay hash mismatch")
(mods / "HorizonsIsolation/isolation.lua").write_bytes(data)

# The receipt, hashed as instrument_hash() does: every file outside a "lovely" or
# ".git" path part. The loader files it leaves out are listed on their own.
kept, loader = {}, {}
for path in sorted(mods.rglob("*")):
    if path.is_file() and ".git" not in path.parts:
        rel = path.relative_to(mods)
        (loader if "lovely" in rel.parts else kept)[str(rel)] = hashlib.sha256(path.read_bytes()).hexdigest()
for name, files in [("mods-files.txt", kept), ("lovely-files.txt", loader)]:
    (out / name).write_text("".join(f"{sha}  {rel}\n" for rel, sha in files.items()))
digest = hashlib.sha256(json.dumps(kept, sort_keys=True).encode()).hexdigest()
(out / "mods-digest.txt").write_text(digest + "\n")
print(json.dumps({"files": len(kept), "lovely_files": len(loader), "mods_sha256": digest}))
EOF
```

`mods-files.txt` holds one `sha256  path` line per file the digest covers, relative to
`Mods`. `lovely-files.txt` lists the loader files it leaves out, and `mods-digest.txt`
holds the digest.

### The episode

A play run's own stages come from `cloud/worker/episode.py`:

- `certificate`: check the pushed certificate's size and SHA256 against the
  descriptor the start passes, then install it root-only as the harness's
  `private/capability-certificate.json`, written beside it and renamed into place.
  That is the one file the run gate reads.
- `model_link`, for a model run only: check the tunnel's socket and read the
  pushed token; see [Model runs](#model-runs).
- `episode`: run one command,
  `bh --data-dir <store> run --config <harness>/<config> --agent <agent>`, with the
  job's config, `configs/smoke.yaml` unless the launch named another, and its agent,
  `heuristic` unless it named a model. `<store>` is a fresh root-only directory
  in the game's directory, made by this stage, so everything in it came from this
  command. The command has no `--calibration` and no seed file, so the run gate
  holds and the seed is fresh, and only a model run's has `--allow-paid`, with its
  two caps. The run gate checks the installed certificate against the lock the
  `lock` stage wrote, the harness's native fingerprint, and the deck and stake, as
  the launch did. The heuristic agent builds no model client and reads no key. A
  nonzero exit fails the stage as `bh run exit <code>`. The command exits 1 for an
  infrastructure failure or an invalid evaluation, and a run-gate refusal is one of
  those.

Once `episode` has begun, the worker packs the store's one episode before its final
status, whether the stage finished or failed. The archive, `evidence.tar.gz` in the
game's directory, is written owner-only and renamed into place, and the final
status carries its size and SHA256 as `evidence_archive`, as a certify run's
evidence does. It holds every file of `public_runs/<episode>/` and
`private_runs/<episode>/` but the writer's lock, `.writer.lock`, and
`review/<episode>-exposure.jsonl` when there is one. The index and the store's other
files stay behind. Only regular files go in, no link is followed, and each name must
be one [the import](#the-store-import) accepts. The pack refuses by name, so nothing
is dropped quietly:

- `no_episode` or `several_episodes`: the folders hold no episode, or more than one;
- `unexpected_entry`: a link, a directory or anything else but a regular file, in
  an episode's folder or in place of one;
- `bad_member_name`: a file or episode name the import would refuse.

A finished episode that cannot be packed fails the stage with
`evidence not packed: <code>`, where the code is one of those names, or for an
error its errno name, such as `ENOSPC`, or else the error's type. A failed episode
keeps its own reason.

**What a play game keeps of its game process.** A play game's archive may also hold,
in `private_runs/<episode>/`, diagnostics of how its game process ran. They are
optional. The episode's own files are packed first, and that archive is the game's
result. A child process the worker forks then stages the diagnostics in a root-only
`capture/` folder of the store, outside the episode's folders, and packs a candidate
archive there with the same files plus the diagnostics. The child never touches the
first archive: it reports the candidate's size and SHA256, and only the worker, once the
child has exited cleanly within its budget, puts the candidate in the first archive's
place and gives the status its size and SHA256. No part of the diagnostics goes in the status, the
public folder or the review. They are for reading a game that ended early, and the
request ledger's copy holds the seed among the start parameters, so they stay with the
private episode.

- `game-request-ledger.txt`: the last 1 MiB of the game's request ledger, or of its
  previous copy when only that is left.
- `game-log-tail.txt`: the last 256 KiB of the newest Lovely log, the tail the
  failure summary reads.
- `game-capture.json`: `host_start`, how the worker stood as the episode began: its
  order among the games the worker has run, available memory, swap, shared memory and
  temporary space in use, in bytes, the process count and, for at most 32 process
  names, how many ran and their resident memory; `unit_end`, how the game's unit
  ended, from systemd's records of the newest bridge unit that started after the
  episode began, with the times the stop job began and finished, the time and the code
  of the main process's exit, the time of a memory kill, and `stop_before_exit`, `yes`
  when a stop job began before the process exited, or `none` when there is no such
  unit; and `request_ledger`, `game_log` and `game_memory`, each copy's size and
  whether it was cut. If the engine restarted during this episode,
  `prior_unit_ends` holds the earlier exits in launch order.

- `game-memory.jsonl`: on a Linux worker, one line per sampled decision with the game
  unit's current and peak memory, its memory-kill count and process count, from its
  cgroup, and the host's available memory and swap in use, from `/proc/meminfo`. Each
  line also splits the unit's memory by kind, `anon`, `file`, `shmem` and `file_mapped`
  from its `memory.stat`, where the kernel counts `shmem` inside `file`, so the two are
  not added. It also splits it by process: for at most 32 process names, the largest
  first, how many ran and their summed `VmRSS`, `RssAnon`, `RssFile` and `RssShmem`,
  each from one read of the process's `status`. A process is named by its kernel name
  alone, never by its command line. A listed process that exits before its status is
  read is counted in `unit_processes_vanished` and skipped. For the game process
  alone, `game_process_maps` adds its `Rss`, `Anonymous`, `Private_Dirty`,
  `AnonHugePages` and `Swap` from `smaps_rollup`, and from `smaps` its mappings that
  hold anonymous pages: their count and total, and the five largest with their sizes.
  The game's LuaJIT keeps every Lua object below 2 GiB, so each mapping is placed
  `below`, `crossing` or `above` that line as a whole, and the anonymous total is given
  for each placement. These are classifications of whole mappings, not byte locations:
  `smaps` gives a mapping's anonymous bytes, not where they sit in it. No path, address
  or mapping name is kept. A kernel read can't be interrupted, so the maps are collected
  in a thread of their own, one collection at a time, and no sample waits for one. A
  sample takes the result of a collection that finished since the last sample, so the
  maps lag by one sample. While one runs, a sample's maps read `unavailable` with
  `reason: in_flight`, or `reason: timeout` once it has run two seconds, and no other
  collection starts until it ends. The episode's end never waits for a collection: one
  still running is dropped, and the buffered samples are written as before. Each
  result's `collection` gives when it started and how many milliseconds it took. A
  result is used only for the game it was read from: after a recovery restarts the game,
  a result for the earlier game is thrown away and that sample's maps read
  `reason: target_changed`, and a collection still running for the earlier game keeps the
  new game's maps `in_flight` until it ends. Which unit and process a collection read is
  kept in memory only, never in a sample. A collection
  stops at 32 MiB of `smaps`, and a read past that, or one that fails or races the
  process's exit, leaves the mappings `unavailable`. A value
  that cannot be read is `unavailable`. The harness starts its sampler as play
  begins, before the first decision, on a background thread with a small queue: a
  decision whose sample would wait is dropped, writes are batched without a sync, at
  most 4,096 samples are kept, and a sampler that fails leaves a gap. At the episode's
  end it is told to stop and waited for at most a quarter of a second. The samples sit in the store's `diagnostics/<episode>/` folder, outside
  the episode, and at most their last 2 MiB is copied, starting at a whole line.

When diagnosing a memory kill, compare the unit's peak with the game limit in
`game/linux_bridge.py` as well as checking host memory. This bridge sets
`MemoryMax=6656M` for the whole game unit on every worker size. A worker can
have several GiB free when the unit hits its limit. Increasing the worker size
alone leaves that limit unchanged.

The worker skips the capture, logging `capture dropped: no_time`, unless the time left
before the deadline covers the capture's 60-second budget, one second to reap
the child and a reserve of 1,005 seconds. The reserve covers 30 seconds for
the worker's cleanup and final status, the controller's 15-second poll,
its 60-second status read and its 900-second archive copy. It waits for the child only
for that budget, then kills it, looks for it a second more and moves on, logging
`capture abandoned`, so the reserve is always left. The child drops the diagnostics,
and the first archive is kept, when any of these holds; the worker logs the reason.

- `over_budget`: they come to more than 4 MiB.
- `too_many_members`: the archive would come within 16 files of the import's 8,192.
- `too_large`: it would come within 64 MiB of the import's 4 GiB expanded or 1 GiB
  compressed limit.
- `no_disk`: the free space is less than the archive's estimated size plus 256 MiB.

A child that fails, or is abandoned, leaves the first archive in place, and the worker
removes its candidate. Whatever else it staged stays in the store, which a seeded game's cleanup deletes before the final
status, so no copy of the ledger outlives the game but the archive's. An archive with
none of these
files had its diagnostics dropped, and a capture that fails never changes the game's
outcome. These files take effect on a worker once the controller is deployed with
them, since the controller copies the worker's files from its own source.

### The status file

| Field | Meaning |
| --- | --- |
| `stage` | The current stage: setup's `packages` or `dependencies`, or a game's, from `reset` to `episode`, or to `battery` in a certify run. Records kept from the scripted driver also name `game`, `ready` and `play`. |
| `game_id`, `assignment`, `worker_id` | Whose status it is: setup's names its worker alone, and a game's all three. The controller reads a status only when they name the run's game, its first assignment and the run's worker; it keeps none of them. |
| `state` | `running` until the worker ends, then `finished` once the episode's command, or every battery command, exited 0 and the archive was packed, or `failed`. Only records kept from before play existed carry `ready`. |
| `reason` | A failure's short reason. |
| `beats` | A count raised every 30 seconds while the episode or a battery command runs. |
| `actions` | Committed moves observed in the current game's journal. Older play workers only sent heartbeats. |
| `outcome` | Only the earlier scripted driver reported how play ended here. |
| `started_at`, `finished_at` | When each stage started, and when the worker ended. |
| `observed` | What the run observed, listed above. Records kept from the scripted driver also hold the game's version and seed. A check run adds `check_cleanup`. |
| `observed.game_units` | After a failure in the `episode` or `battery` stage only. Those stages' games run in the Linux bridge's own units, `bh-game-<instance>`, one per launch. For each such unit the journal names, in the journal's order, it gives `unit <n>: ` and one line of closed values and numbers of at most 440 characters. The line starts `running=yes`, `no` or `unavailable`. `no` means systemctl reported the unit not active or unknown, and a check that fails any other way reads `unavailable`. A running unit adds `memory.peak` and `memory.current`, then the `oom`, `oom_kill` and `max` counts from `memory.events`, read from the unit's cgroup through its `ControlGroup` property. Otherwise it adds `main=<how>/<status>`, where `<how>` is `exited`, `killed` or `dumped`, and the unit's `result`, such as `exit-code`, `signal`, `oom-kill` or `success`, both from the unit's journal records, since a transient unit is unloaded once it stops. At systemd's default log level the journal records how a main process ended only when it did not end cleanly, so after a clean end `main` reads `unavailable` though the journal was read. Then `journal_oom=yes` or `no` says whether the journal records an out-of-memory kill for the unit, and either value shows the journal was read. Last come the unit's values just before the harness stopped it, since the stop unloads the unit and its cgroup: the Linux bridge reads them from systemd and the cgroup and keeps them in a root-only file under the harness, `private/linux-game/<instance>.stop.json`, which the worker reads. The bridge gives that read five seconds of its own, so a systemd that does not answer delays the stop by no more than that, and the stop and its check keep their own timeouts; a read that times out leaves systemd's values `unavailable`. A unit the bridge stops again, as a later stop does when the first could not confirm it, keeps its first snapshot that holds the unit's `ActiveState`, since by then the unit may be gone; a snapshot without one is replaced. The line gives `stop.attempt`, the stop attempt that took the snapshot, counting from 1 for the instance's first, and `stop.at`, when it was taken, in whole seconds since the Unix epoch by the Droplet's clock. Then come `stop.load`, `stop.active`, `stop.sub` and `stop.result`, the unit's `LoadState`, `ActiveState`, `SubState` and `Result`, each from systemd's fixed list for a service; `stop.main=<how>/<status>`, where `<how>` is `none` while the main process runs, or `exited`, `killed` or `dumped`; `stop.memory.peak` and `stop.memory.current`; the `stop.oom`, `stop.oom_kill` and `stop.max` counts; `stop.procs`, how many processes the unit's cgroup held; and `stop.comm`, `<name>:<count>` for each of `Balatro.exe`, `wineserver`, `umu-run` and `pv-adverb`, then `other:<count>`, counted from the kernel's names, cut to 15 characters, for at most the first 64 of those processes. A process that ended before its name was read counts in `stop.procs` only, and no other process name is kept. A unit that already ended on its own reads `stop.load=not-found`, as it was unloaded. A value off its list, or a number that is not a whole number of at most 20 digits, reads `UNLISTED`, and one the bridge could not read reads `unavailable`. The line ends `stop=none` instead when the bridge kept no snapshot, and `stop=unavailable` when the snapshot cannot be read or reading it fails in any other way. A value that cannot be read or parsed is otherwise `unavailable`, and no journal or cgroup text is kept. No instance ID is shown. It covers at most 32 units in 2,000 characters, and reads `none` when the journal names no such unit, or `unavailable` when it cannot be read. |
| `observed.request_ledger_bytes` | After a failure in the `episode` or `battery` stage only: the size in bytes of the game's request ledger, `request-ledger.json` at the runtime's top, which the project's dispatcher rewrites whole when it admits a request and when the request ends. Each request's entry holds its status, its full intent and its reply's size, not the reply. The intent of the request that starts a game holds its start parameters, the seed among them, so a check run and a seeded play run delete the file on the worker. The dispatcher writes a new file and renames it into place. Under Wine a rename cannot replace a file, so it first moves the old one to `request-ledger.json.prev`; for that moment, and after a write that stopped there, the size is the previous copy's. It reads `none` when the game wrote neither, and `unavailable` when it cannot be read or is not a regular file; a link is never followed. |
| `observed.game_log` | After a failure in the `episode` or `battery` stage only: a line of closed values that sums up the end of the game's own log, the newest `lovely-<time>.log` that Lovely writes under the runtime's `Mods/lovely/log/`, where the game's printed output lands. No text from the log is kept: no message, path or name off the lists below. The run user owns that folder, so no part of its path is followed as a link, only a regular file is read, and the folder's scan stops after 1,024 entries. The line reads `log=none` when there is no such log, `log=too_many` when the folder holds more entries than the scan examines, and `log=unavailable` when the log cannot be read. Otherwise it reads `log=read`, then values from the log's last 256 KiB, as large as the file was when the read began, without the partial line it starts in. `crash=yes` or `no` says whether that tail holds the line SMODS's crash handler prints first, `Oops! The game crashed`. `error` is the form of the error the tail reports, from a fixed list of Lua's runtime errors (`index`, `call`, `compare`, `arithmetic`, `concatenate`, `length`, `yield_across_boundary`, `bad_argument`, `stack_overflow`, `not_enough_memory`, `table_index_nil`, `table_index_nan`, `error_in_error_handling`, `dead_coroutine`, `for_not_number`, `assertion_failed`, and `syntax_error` for a file that fails to compile), `UNLISTED` for any other message, and `none` when the tail holds no error line. The error line is the one after the last crash line or, without one, the last line of the game's output that starts the way a Lua error does, with a file and a line. `where` is that file and line as `<owner>:<path>:<line>`, where the file is one of the game's own that the pinned SMODS patches (`game`), one that SMODS loads as its own chunk or Lovely module (`smods`), the pinned balatrobot mod's (`balatrobot`), or one of the project's own patches (`horizons`), and the line is at most 7 digits; any other place reads `UNLISTED`, and an error that names no place, such as `not enough memory`, reads `none`. A Lovely module whose name and path run past the length LuaJIT allows a chunk's short name may be cut short in the error, and then reads `UNLISTED`. Then come `lines.fatal`, `lines.error`, `lines.warn`, `lines.info`, `lines.debug` and `lines.trace`, how many of the tail's lines were written at each level, and `lines.other`, the rest, such as a printed message's later lines and a stack traceback's. A line SMODS's logger printed, `<date> <time> :: <LEVEL> :: <logger> :: <message>`, counts at the logger's level, though Lovely files it as info; only that logger has `FATAL`. Lovely's level counts every other line. Last come counts of the tail's lines holding each fixed marker: `marks.bb_exec`, the pinned balatrobot mod's error line for an endpoint that raised (`:: ERROR :: BB.EXEC ::`); `marks.encode_failed`, its line for a reply it could not encode and so never sent (`Failed to encode response`, logged at debug under `BB.SERVER`); `marks.no_memory`, Lua's message for a failed allocation (`not enough memory`); and `marks.ledger_write`, the project dispatcher's warning that a request ledger write failed (`BH.LEDGER`). The line ends with counts from the newest game unit's own output. The bridge's unit sets no output of its own, so systemd sends the game's standard output and error to the journal. The worker reads that unit's records by the `_SYSTEMD_UNIT` field the journal stamps on a process's output, which leaves out systemd's own records about the unit: message text only, newest first, at most 2,000 entries and 256 KiB, within 5 seconds. Only the newest unit is read, since the game log above is the newest launch's too. `output=read`, or `output=cut` when the read stopped at 256 KiB, in which case its last, partial line is not counted, is followed by how many lines hold each fixed marker: `output.panic`, LuaJIT's default panic line (`PANIC: unprotected error`); `output.no_memory` (`not enough memory`); and Wine's reports of an exception nothing handled, `output.unhandled_exception`, `output.page_fault`, `output.stack_overflow` and `output.illegal_instruction` (`Unhandled exception`, `Unhandled page fault`, `Unhandled stack overflow`, `Unhandled illegal instruction`). A line can hold more than one marker. It reads `output=none` when the journal names no game unit, and `output=unavailable` when the units or that output cannot be read, or the read runs past its 5 seconds. No text from the output is kept. The summary narrows where a game ended; it does not by itself say why. |
| `observed.game_unit` | Only in records kept from the scripted driver, after a failure in its `game`, `ready` or `play` stage: the same line for the game's own unit. |
| `evidence` | On failure only: the capped log tails, each its last 2,000 characters with the runtime's token taken out. `stage_log` is the worker's log and `display_stderr` the display's. Each reads at most the last 4,000 bytes the file held when the read began, so a file that grows meanwhile is read no further, and a tail that cannot be read reads `unavailable`. The game's own log is never copied here; see `observed.game_log`. Records kept from the scripted driver may also hold `game_stderr`. |
| `receipt` | A check run only: `bytes`, the size of the receipt it wrote, at most 64 KiB. |
| `observed.check_cleanup` | A check run or a seeded play run only, closed: `seed`, `scratch` (a seeded play run's store, once packed), `ledger`, `lovely_log` and `saves`, each `deleted`, `absent` or `failed`. |
| `boundary` | A seeded play run only: `crossed` once its game crossed the boundary, in every status written after it; see [Seeded play runs](#seeded-play-runs). |
| `evidence_archive` | Once the worker ends, if its last stage began: the packed archive's `bytes` and `sha256`, and the game's identity, as the status names it. |

The controller reads the game's status, or while it has none, setup's. Setup's is news
only once it failed, which ends the run `worker_failed:<stage>`. A status, or a status's
archive, that names another game, assignment or worker, or none, is refused: the run
ends `worker_status_mismatch`, and nothing is copied. A stale file left by an earlier
game can therefore never pass for the run's.

### Progress and the heartbeat

The controller tracks the highest heartbeat and committed move counts for each
game in `beats_seen` and `actions_seen`. An increase in either restarts the grace
period at the time the controller received the report. A failed or unchanged
read leaves that time alone.

Play workers count complete `action_commit` events on each heartbeat and once
more when play exits. Only the count goes into status. Cloud Workers shows
model calls separately since a turn can take several calls. The live action
count stays blank until the first reported move. The imported game summary
supplies the final count, including a verified zero.

While the episode or a battery command runs, the worker raises `beats` in its
status every 30 seconds. A worker or Droplet that dies stops the count, and the run
ends as `heartbeat_lost`. The count comes from the worker's own wait, not from the
episode's or the battery's progress. So a command that hangs while its process
stays alive never loses the heartbeat: that run ends at its run deadline.

Each step of a running run, in order:

1. The stop check: a cancel, then the run deadline.
2. The status read, which may take 60 seconds or the time left before the run
   deadline, whichever is less.
3. A fresh clock reading when the read returns, then the stop check again. A
   deadline that has passed by then wins over a finished report.
4. A failed stage, or a status that does not parse, tears the run down at once. A
   failed stage whose status names an archive has it brought home first, in the
   same step.
5. A finished worker: the archive's copy, then a certify run's certificate store,
   then teardown, in the same step, for the reason
   [Teardown reasons](#teardown-reasons) gives. A play run's import follows the
   teardown.
6. A higher count is recorded, and the grace restarts.
7. The heartbeat check: more than `heartbeat_grace_seconds` since the grace last
   restarted ends the run as `heartbeat_lost`.

One function decides the stop reasons for every caller, the controller and the
reconciler alike: a cancel, then the run deadline, then the boot deadline while the
run provisions.

### The archive copy

In the step that ends the run, once the worker's status names an archive, the
controller streams it to an owner-only file beside `cloud/results/<run_id>.tar.gz`.
The copy may take 15 minutes or the time left before the run deadline, whichever is
less, and reads at most 1 GiB. Its size, then its SHA256, must match the status.
Then the file is synced, renamed into place and its directory synced. The run
record's `results_copy`, which `bh cloud status` shows, names how it went:

| `results_copy` | Meaning |
| --- | --- |
| `copied` | The archive is on the controller host. |
| `ssh_<outcome>` | The call failed: `ssh_failed`, `ssh_unreachable`, `ssh_host_key_mismatch` or `ssh_timed_out`. |
| `evidence_missing` | The file was not there, or was empty. |
| `evidence_too_large` | The file is larger than 1 GiB. |
| `evidence_mismatch` | Its size or SHA256 is not the one the status gives. |
| `evidence_unwritable` | The controller could not write the copy, as on a full disk. |
| `evidence_unsynced` | The copy checked out, but the sync of the file, its rename or the sync of `cloud/results/` failed. The file stays where it got to, and nothing imports or stores it. |
| `evidence_identity_mismatch` | The archive names another game, assignment or worker, so nothing was read. The status read refuses such an archive first, so this is a second check. |
| `no_time_left` | The run deadline cut the copy short. |

Records kept from the scripted driver may also hold `results_missing`,
`results_too_large`, `results_malformed` or `results_unwritable`, from the copy of
its results file.

A copied play archive goes through [the store import](#the-store-import) even
when the worker failed. A copied certify archive is stored before teardown,
once its battery finished. See
[The certificate store](#the-certificate-store). Teardown follows in the same step
whatever the copy's outcome, and a failed copy never delays it. A copy that
succeeds only once the run deadline has passed keeps what it brought home, and the
deadline names the run: a play run's archive is still imported, and a certify run's
certificate is still stored. A failure before the last stage began, or a cancelled,
expired or heartbeat-lost run, is torn down with no copy, and its kept status holds
the evidence tails as before.

### The store import

Each copied episode goes into a store of its own. Ordinary stores are under
`cloud/stores/<run_id>/`. Seeded runs keep both archive and store in the private root.

**Benchmark pools.** The controller verifies one completed game at a time in
the background. A game is ready after its worker closes the model link and
claims the next position, or after verified teardown of the worker. Verification
never gates the next assignment. The dashboard counts a result only after the
same archive, journal, private seed and agent checks used at idle. Infrastructure
failures and their replacements keep the existing one-score-per-position rules.
Cleanup and infrastructure charges still wait for verified deletion.

**Idle catch-up.** At the end of supervision and on recovery, the controller
imports pending stores for torn-down workers once no worker is live. This covers
ordinary runs and anything the background pass missed or left pending. Both
paths take `cloud/import.lock` without waiting. Archive verification runs
outside the worker and ledger locks. The import and teardown each merge their
own fields into the latest private record under a per-game lock. The public
result is saved under the ledger lock over the latest game record.

An import is pending for a play run whose `results_copy` is `copied`, whose record
keeps the archive descriptor in its status or private record, and whose `store_import` is
unset or `directory_sync_failed`. Every other `store_import` is final. Certify runs,
and records kept from the scripted driver, never import.

Every member is checked before it is written. It must be a regular file named
`public_runs/<episode>/<name>`, `private_runs/<episode>/<name>` or
`review/<episode>-exposure.jsonl`. `<episode>` is 32 lowercase hex digits, the same
across the archive, and `<name>` starts with a letter or digit, then has letters,
digits, `.`, `_` or `-`, up to 128 characters. No member may repeat, and both
manifests must be present. The controller writes each file itself, never through
`tarfile`'s extraction, owner-only, into a hidden directory beside the target. Each
member's bytes must end at its declared size. `tarfile` never reads past that size,
and it stops quietly at a block it cannot read as a header, so the rest of each
member's last block must be zeros, and only zeros may follow the last member. That
shows the whole archive was read.

The store's own code then rebuilds the index, which checks the journal's hash
chain. Nothing recovers or repairs the journal: a recovery would write a terminal
event into the evidence and can cut its journal short. The import then checks that
the journal is the episode's own:

- every event names the episode, so a valid chain copied from another episode fails;
- the public manifest names the episode. The store names it there only, so this is
  the identity check; the private manifest must be a JSON object;
- at most one terminal event, and only as the journal's last event;
- `summary.json` is there exactly when that terminal event is, and is a JSON object
  equal to the summary the store builds from it.

Only then does the import write `cloud-import.json`, its restart marker, naming the
run, the archive's SHA256, which the copy checked and the import checked again, and
the episode. It syncs the hidden directory, checks its cap a last time, and renames
it into place, so the marker is committed with the store. Any failure before the
rename removes the hidden directory and names the check, and the copied archive
stays under `cloud/results/`. Last, it syncs `cloud/stores/`, so the rename survives
a power loss. If that sync fails, the import ends `directory_sync_failed`, never
`imported`: the store is in place, the import stays pending, and the run keeps the
summary verified before the rename.

**Its limits.** The copy's 1 GiB cap on the compressed archive and the import's caps
on the files it writes are separate: at most 8192 members and 4 GiB in all. The
import's check reads the archive at most one byte past its recorded size. The run's
deadline does not apply, since nothing bills once the run is torn down. The import's
own cap, 900 seconds from its start, bounds the check and the commit. It reads the
clock before each of the check's reads, before each member, before each chunk of up
to 1 MiB that it writes, before the reindex, and a last time after the hidden
directory's sync, just before the rename. So a check, reindex, summary check or sync
that runs past the cap commits nothing: the import ends `import_timed_out` and
removes what it wrote. The cap is cooperative. It is checked between steps and never
interrupts a call that blocks, such as a stalled disk. An import that never finishes
leaves its run `torn_down`, with its settled cost, and `import_pending`.

**A restart.** A store already in place is never overwritten. If the controller
stopped after the store's rename but before the run was saved, the next pass reads
the store's `cloud-import.json`, capped and without following a link. If the marker
names this run, this archive's SHA256 and the store's one episode, an earlier
attempt committed it. The import verifies the store again as a fresh import would,
writing nothing but its index, and records the result however long that takes: the
cap bounds a fresh import's commit, and a restart renames nothing. It then syncs
`cloud/stores/` before it records `imported` with the same summary, or
`directory_sync_failed` if that sync fails. After `directory_sync_failed`, the next
pass checks the marker, and that it names the episode the run kept, then syncs
`cloud/stores/` and records `imported` with the kept summary, without opening the
store or rewriting any of its files. If the store is gone, as when a power loss
undid the rename, the run imports afresh from its archive. Any other store in place
is refused as `store_exists` and left as it was. Before any of these, the import
removes any hidden directory an earlier attempt of this run left: only directories
named for this run, and never through a link. A restart takes the archive's size and
SHA256 from the run record, never from the worker: the save that begins the teardown
already holds them, with `results_copy` and the `import_pending` reason.

The run record's `store_import`, which `bh cloud status` shows, names how it went:

| `store_import` | Meaning |
| --- | --- |
| `imported` | The store is in place and verified, and its rename synced. |
| `archive_mismatch` | The archive's size or SHA256, read before anything is written, is not the one the run record keeps. No store is built, and the archive stays. |
| `archive_unreadable` | The archive is missing or cannot be read, is not a gzip tar archive, is cut short, or has bytes after its gzip stream. |
| `not_a_regular_file` | A member is a link, a directory or anything else but a regular file. |
| `bad_member_name` | A member's name has none of the three forms, as with an absolute path, `..` or a store file such as the index. |
| `several_episodes` | The members name more than one episode. |
| `repeated_member` | A member's name repeats. |
| `too_many_members` | The archive holds more than 8192 members. |
| `too_large` | The members hold more than 4 GiB in all. |
| `member_size_mismatch` | A member's bytes run past its declared size, or something other than zeros follows the last member. |
| `manifest_missing` | The archive names no episode, or lacks either manifest. |
| `journal_unverified` | The index cannot be rebuilt, or a journal check fails. |
| `store_exists` | A store this run did not import from this archive is already in place. |
| `store_unwritable` | The controller could not write the store, as on a full disk. |
| `import_timed_out` | The import's own 900 seconds passed before its rename. |
| `directory_sync_failed` | The store is in place, but the sync of `cloud/stores/` after its rename failed. The import is still pending, and the run keeps its summary. |

The record's `episode_summary` keeps the imported episode's ID, and its summary's
outcome and reason, each only when it is a code; `bh cloud status` shows the ID and
the outcome as `episode`. An episode whose journal has no terminal event imports
with no outcome.

### Teardown reasons

A game's end names its result, and its worker's teardown the same reason, except where
the table says otherwise. The run deadline below is the game's limit.

| Trigger | Teardown reason |
| --- | --- |
| A read before the run deadline finds a play run's worker finished, with its archive copied. The import replaces this reason in a history entry of its own | `import_pending` |
| A play run's import finds its episode ended `WIN` or `GAME_LOSS`, a game terminal; or a read before the run deadline finds a certify run's battery finished with its certificate stored, the copy and the store running first | `succeeded` |
| A read before the run deadline finds a play run's worker finished, but its archive is not copied: the status has none, or the copy failed. Or the import was refused. `results_copy` and `store_import` name the cause | `store_not_imported` |
| A play run's import finds its episode did not end at a game terminal. `episode_summary` names the outcome, such as `BUDGET_EXHAUSTED` once 1500 actions have committed or none when the journal has no terminal event | `episode_incomplete` |
| A read before the run deadline finds the battery finished, but its certificate is not stored: the status has no archive, the copy failed, or the store refused or failed. `results_copy` and `certificate` name the cause | `certificate_not_stored` |
| A read before the run deadline finds the battery finished, and its store replaced the pointer, but the sync after the replace failed: `certificate` is `selection_uncertain`, and a power loss may undo the selection | `certificate_selection_uncertain` |
| The episode or the battery not started within `boot_timeout_seconds`, or the Droplet gone during boot | `boot_failed` |
| The episode or the battery not started within `boot_timeout_seconds`, and the last SSH attempt met a host key other than the pinned one | `host_key_mismatch` |
| The active Droplet has no public IPv4 address | `no_public_ipv4` |
| A play worker stops before play on a pair that isn't the launch's: its `bh run` arguments didn't carry the job's pair, or `bh run` found its config lost it. See [Deck and stake](#deck-and-stake) | `configuration_not_applied` |
| The worker reports a failed stage, `certificate`, `model_link`, `episode` or `battery` included. Once the episode has begun, a play run's archive is still copied and imported | `worker_failed:<stage>` |
| A model run's proxy or tunnel cannot start just before the worker's start, a controller process other than the launch's reaches that start, or an error on the shared loop fenced every link before it | `model_link_unavailable` |
| During boot, an SSH call fails, or it times out with time still left before the boot and run deadlines. The step is `probe`, `push_worker`, `push_bundle`, `push_harness`, `push_certificate`, `push_token`, `start` or `status`. A call that times out with no time left is named by the deadline instead: `deadline`, `boot_failed` or `host_key_mismatch`. The bundle and harness pushes may take all the time left, so neither gets `ssh_timed_out` | `ssh_failed:<step>` or `ssh_timed_out:<step>` |
| The worker's status file does not parse, during boot or once the run runs | `worker_status_malformed` |
| The worker's status, or its archive, names another game, assignment or worker, or none | `worker_status_mismatch` |
| The game's reset failed, or proved less than a clean machine. The worker is retired | `worker_reset_failed` |
| The create call is rejected with a 4xx, or an ambiguous create resolves | `create_failed` |
| A batch's later create is known to have made nothing: the check right before its send refused it, or it ran out of its 30 seconds before any attempt the API may have acted on | `create_not_sent` |
| The game's limit passes, as the controller sees it. Until the game's start, its limit is its worker's deadline | `deadline` |
| The worker's deadline passes, as the reconciler sees it, which also ends a game still on it | `worker_deadline` |
| A live worker's game ended before its teardown began, as after a crash between the two. The game keeps its own result | `game_ended` |
| A game still assigned, with no start marked, whose worker record was never written; the game's result only, as it had no worker | `refused` |
| A cancel request | `cancelled` |
| No higher heartbeat count, or committed-move count in a status kept from the scripted driver, within `heartbeat_grace_seconds`, whether or not the reads succeed | `heartbeat_lost` |
| An error in the run's own step; or any error or interrupt in the supervising loop, which ends every supervised run | `controller_error` |
| A run still provisioning when a controller starts | `restart_while_provisioning` |
| An owner-tagged Droplet with no live ledger run | `orphan` |

An import replaces only a game's `import_pending` result. The worker's own
teardown reason stays as recorded. Any other
result is final, such as a worker failure or an adopted `orphan`; an import that
follows it records only `store_import` and `episode_summary`.

`boot_timeout_seconds` covers everything from the create until the episode or the
battery starts, including the install and the `harness` and `lock` stages. It is
1200. Run 2's boot, which ran neither of those stages, fit within it. It stays at
1200 until a decision changes it.

On a controller restart, every live run is re-evaluated. A provisioning run,
including one whose worker is still installing, is torn down, never adopted; one
with no recorded Droplet ID is held as an unresolved create, because the crash may
have followed an accepted create. A running run is torn down if it is past its
original deadline; otherwise it gets a fresh heartbeat grace window and is torn
down if no progress arrives. An interrupted teardown resumes. Then the controller
imports any pending store; see [The store import](#the-store-import). Only one
controller can run at a time: it holds `controller.lock` for its lifetime, and a
second one exits with `CONTROLLER_BUSY`. A reconcile, or a cancel with the provider
flag, holds it briefly after its own work to seal model spend, and a launch that
starts meanwhile exits with `CONTROLLER_BUSY` too.

At startup, and again just before admitting each launch, the controller reads the
whole owner-tag inventory, tears down orphans and records unmatched Droplets. If
that read fails or is malformed, the launch is refused with
`INVENTORY_UNVERIFIED`, and `status` shows the failed read.

When the owner-tag listing returns a row without the owner tag in its tags, the whole
read is `OWNERSHIP_UNVERIFIABLE`: the sweep saw a Droplet matched by our tag that
doesn't show it, so no row can be told ours or another's. Two causes are known. A
token without `tag:read` sees every Droplet with no tags, which is what a live drill
found. A Droplet being destroyed can also read with its tags empty. The read is
recorded as incomplete, so launches are refused with `INVENTORY_UNVERIFIED` as after
a failed read. The inventory sweep adopts and deletes nothing, and the reconcile pass
prints the Droplets' IDs under `unverifiable` and exits 1. The known-run teardown,
which runs before the sweep in the same pass, is unchanged. To diagnose the cause,
see [The cleanup token](#the-cleanup-token).

## Benchmark queues

Open **Cloud Workers**, choose the queue and set the number of workers.
Select a model, version and reasoning level for each agent. **Add agent** puts
another row in the queue. Confirm the quoted plan once with the
owner passkey. With three seeds and two choices A and B the order is A1, B1, A2,
B2, A3, B3. The next free worker takes the next entry. Completion order and which
machine plays which game can vary. No other batch can add work to these machines.

For a Claude and GPT comparison, copy the desired `launch_presets` and
`benchmarks` entries from the [mixed provider example](../configs/cloud-benchmark.example.yaml)
into your launcher settings. Keep your controller identity and infrastructure limits.
Set `seeded_root` to your private directory. The example pairs White Stake games
with the same deck and includes five Claude agents from [claude.yaml](../configs/claude.yaml).
Use `fable` for 5.2 and `fable51` for 5.1. The other names are `sonnet`, `opus`
and `haiku`. The OpenAI options include Luna 6 and 5.6, Sol 6.2, 6.1 and 6,
Terra 6.1 and Astra 6.2. Review the pinned prices and caps before enabling paid work.

The [standard-context presets](../configs/cloud-openai.yaml) set
`tool_history: calls`. Each request uses the selected reasoning effort. Follow-ups
carry the function calls and their results without encrypted reasoning. This
keeps the entire input countable by the controller. The proxy rejects reasoning
items on both routes for these presets. The picker, signed terms and benchmark
record identify this choice. The original GPT-6 Luna preset retains native
reasoning replay and its long-context reservation.

Give the launcher `ANTHROPIC_API_KEY` for Claude and `OPENAI_API_KEY` for GPT.
For a Claude key that needs a workspace, supply `ANTHROPIC_WORKSPACE_ID`
there too. A Claude-only queue needs no OpenAI credential. The launcher checks
every selected provider before creating the first worker.

In the existing [dashboard launcher](#launches-from-the-dashboard) settings, add
the following keys or merge them with the existing values. The numbers are examples.
Use a private directory outside both the repository and the dashboard data directory.
Set its mode to 0700. With `generate: true`, the controller draws the seeds on
first preparation and saves them in `generated/paired.json` with mode 0600.
Further launches of that queue reuse the same ordered seeds. Keep that file
for reproducibility and choose a new queue name for a fresh draw.

```yaml
seeded_root: /absolute/path/to/private-root
max_concurrent_workers: 4
launch_presets:
  baseline:
    agent: heuristic
    config: configs/smoke.yaml
  luna:
    agent: luna6
    config: configs/gpt6-luna-smoke.yaml
    paid: true
    max_episode_cost_usd: 1
    reasoning_efforts: [low, medium]
  sonnet:
    agent: sonnet
    config: configs/claude.yaml
    paid: true
    max_episode_cost_usd: 1
    reasoning_efforts: [low, medium, high, xhigh, max]
benchmarks:
  paired:
    games: 3
    generate: true
    max_model_cost_usd: 6
```

Cloud Workers defaults to **Gold Stake** for both benchmarks and games without
a queue. Choose any of the eight standard stakes before starting. The preview
and the passkey bind one stake for all agents and workers in the launch.
Workers apply it on every game, including games claimed after a reset. A
study's deck order stays fixed. The scores tab compares agents within one
launch and shows the stake next to its name.

The browser sees the queue name, count and ordinal positions. Each worker receives
only the seed for its current game over SSH stdin. The controller blocks a model
request containing that seed before sending it upstream, including token counts.
Once the launcher issues the first passkey challenge, a changed or missing
generated queue blocks further launches under that name. Restore the original
file or use a new name.

For an existing panel, replace `generate: true` with `sha256` set to the lowercase
SHA256 of the exact bytes of `queues/paired.json` in the private root. The file
must have mode 0600 and contain a JSON object with a `seeds` array of `games`
distinct strings. For a results plan, use `plan_id` with `sha256` set to the
hash of its public `plan.json`. The launcher checks the private commitment
and takes the primary seeds in order with their decks and study policy. This
imports the input list only. Each selected agent gets one pass. A plan's reserves,
replicates and conditions do not generate additional games.

For **Full**, bind the existing study under `benchmarks.full` in the private
settings file as shown in the commented example. Set `games: 40` and supply
the study's plan ID and hash. A $120 model limit covers three $1 agents or
one $3 agent across those 40 positions. Quick and Paired have independent
limits. Changing worker count affects the infrastructure estimate only.

Cloud Workers defaults to the largest pool the run can afford, up to the
worker limit and number of games. Open **Worker budget** to lower the
infrastructure reservation limit for this run. You can also choose fewer
workers directly and use **Auto** to restore the default. The passkey
confirmation covers the limit and the worker count.

Each preset selects a config and agent in the same pinned harness checkout. A paid
preset shows its configured reasoning level unless it lists alternatives. The
launcher checks all configs, the certificate and each model's pricing and caps.

- **Per game** is the default for existing settings and requests. The sum of
  all selected per-game caps times the seed count must fit the entered cap
  and the queue limit.
- **Whole run** requires `allow_run_cap: true` on the queue. Select
  `cap_scope: run` and set `model_cap` to one decimal dollar amount for the
  entire benchmark. It must cover at least one request for the most expensive
  selected configuration and stay within `max_model_cost_usd`. This replaces
  each preset's episode allocation. A single game can use the entire budget.
  The passkey signs the scope, amount, workers and selected agents.

Each paid game in a shared run receives the run cap as its local episode and
batch ceiling. The controller serializes admission across their proxies. It
counts measured charges, unresolved exposure and in-flight reservations in
whole micro-dollars across all games, including those already finished.
Workers can wait up to the provider timeout for another reservation to settle.
Any unused portion becomes available to all workers. If the next reservation
cannot fit or the wait expires, the controller refuses it with `MODEL_RUN_CAP`
and closes the queue to new games. A failed spend write or exceeded reservation
also closes shared admission. Each game's spend file remains the durable record.

When a provider omits usable pricing, the shared budget keeps the full
reservation for that call. After the game closes, a worker can take another
game only if the final ledger and shared budget agree on the charge and no
reservation is open. An explicit continuation deducts the same full amount.
Cloud Workers shows it as held. Exact price comparisons stay unavailable
for affected games.

Infrastructure reserves one worker lifetime per requested machine separately.
Set `max_worker_hours` to bound its total lifetime across games. An empty
queue triggers immediate teardown.

To retire old standings, the controller operator can store a private
`cloud/score-archive.json` beside the ledger. It contains two arrays.
`pools` lists retired pool keys and `studies` lists retired study plan IDs.
A republished study stays retired. A new benchmark on the same seed plan
has its own pool key and starts with a clean scorecard. Archiving leaves
the original attempts, seed bindings, imports and charges intact.

For a single agent on the CLI, add `--seed-file FILE --workers N` to
`bh cloud launch` and supply one game ID per seed in order. The existing
`--allow-provider-calls` and paid model requirements apply. Without `--workers`
the ordinary batch rules below apply.

The ledger stores the order, claims, reset proofs, starts, endings and stops in
`cloud/pools/`. Each game's private binding, result, spend and imported store
remain separate. The results report splits each worker's settled cost evenly
among its assignments, allocating any extra micro-dollars in claim order. The
dashboard counts each worker once. On reuse the controller closes the old model
link and verifies cleanup before sending the next game's inputs. It installs the
machine dependencies once. The worker rebuilds the game environment from the
pinned archives. A failed reset stops the queue. A restart reconciles outstanding
work without replaying games or starting the rest of the queue.

An operator can explicitly continue a stopped manual benchmark with a new
pool for the unstarted positions. The controller accepts only a complete
suffix of the same private queue after every prior worker has settled. It
compares the full ordered seed, deck and stake assignments with the private
records of every earlier pool, including completed positions. It checks
the recorded starts, imported games, harness,
certificate, stake, agent settings and remaining shared budget before
creating a worker. Each pool retains its own claims and bills. Cloud Workers
shows the combined cost against the original run cap. Study & Scores counts
each position once. Retiring either pool hides the whole scorecard.
An ordinary launch or controller restart never requests a continuation.

**Recovering a game in progress.** A seeded Linux runner can recover a lost
engine while it still holds the original, unassisted game. If the transport
loses an action or the next inspection, the runner checks the last journal
entry against the move it already chose, the certified environment, frozen
protocol and private checkpoint. It closes the old process before starting
a different instance with the same private seed, deck and stake.

The new engine must reproduce the opening and each recorded step up to
the decision, including public and private state and the same action handles.
The runner then applies the recorded move with its original request ID on
the new engine. No new decision or model call is made during recovery.
The original episode keeps its history, notebook, charges and Soul check.
Private `recovering-N.json` and `recovered-N.json` receipts mark the start
and success of recovery at decision N. Only one recovery can start per move.
A rejected move, missing proof, failed shutdown or divergent replay never
authorizes further play.

**Losing the runner or worker.** A running single-agent benchmark with
a shared budget also saves progress outside the machine. Before applying
a chosen move, the worker waits for the controller to save it. Each active
position has an unnamed, owner-only temporary file in the private seed
directory under `progress/`. It holds hashes of the request, state and
choice, local receipts and the controller's replies. The authenticated
`/bh/position` socket route never contacts a provider. The worker cannot
pick a file, pool or position.

A replacement uses the original queue entry and a fresh game process and
store. The live controller checks the agent, protocol and environment and
releases one recorded decision at a time. At each step the runner verifies
public and private state, handles, the request, tools, notes and chosen
action. It repeats the original Soul check along the same path. No token
count or generation goes upstream during replay. A mismatch or missing
record stops the attempt. The private episode records `replay-start.json`
and `replay-complete.json` distinguish a started replay from a verified one.

A failed replay discards the entire temporary history for that position.
This includes a contract mismatch before the first action or model call.
The next allowed retry plays the original seed, deck and stake from the
beginning under the existing caps. The failed attempt stays in the ledger.
An operator can also replace an imported infrastructure failure at move
zero when the controller recorded the failed replay. Its original unplayed
verdict stays intact if neither the worker nor the proxy crossed a boundary.

On either recovery path, an observation that previously passed the Soul
check must pass again. A new offer or an unreadable state at that point
is a divergence. The runner retains a private receipt and reports an
infrastructure failure. The first observation beyond the previously
checked history still receives the ordinary study check and can stop play.

Only decisions saved before the interruption carry forward. A call still
in flight or a partially completed decision can cost money again. Scores
include the time and cost through the last saved decision once, excluding
the replacement's time spent reconstructing that history. Each paid attempt
has its own ID. If a reply reaches the controller but the worker retries,
the recorded error identifies the lost reply and only the accepted response
is replayed. The spend book keeps both charges. A controller unable to price
a completed response holds its reservation. A worker that cannot verify
usage still stops before acting on the response.

The controller closes a position's temporary file after success or a
failed replay and closes any remaining files when supervision ends.
If the controller dies the OS releases the files automatically. The
verification hashes live only in the controller. A restart or retry in
another pool cannot reuse them. Permanent journals and charges remain.

For shared-budget benchmarks, a worker that fails during play retires.
Peers may continue if the controller saw committed moves (including moves
first reported in the terminal status), copied the episode and closed the
charge. If the first move lost its acknowledgement, a worker's first-action
mark together with a paid call also suffices for a retry. Only an imported
native infrastructure failure can be replaced in that case.
A later continuation requires an imported
native result and proof of play for that position. Infrastructure failures
remain visible in the game history and contribute costs, but earn no score.

On a single-agent run, the controller also requeues the game that failed. It
appends a redo of that position to the back of the same queue at once, without
waiting for the import. The redo replays
the failed game's inputs: the run's harness, certificate, agent, model and
effort, and the queue's seed, deck, stake and soul check for that position, each
checked before it is queued. Its launch terms must also match the live pool's
first game: the config, provider, tool-history mode, harness and certificate.
A difference is refused with `REDO_CONFIG_DRIFT`, and a game that lacks a term
with `REDO_TERMS_UNKNOWN`. A failed check queues nothing, records why as
`requeue_refused`, and the run plays on. The
retired worker never takes the redo.

A lost heartbeat or an episode failure without an archive follows this
path only after the controller closes model
access, verifies deletion, settles both charges and rules out any pending or
completed import. The game must have reported actions, used a paid call
or received progress from the previous attempt.
The usual retry count and spending limits still apply.

Before assigning a second or later game in a single-agent pool with a shared
budget, the controller compares the time left with the longest observed time
from game start to archive copy in that pool. If the worker has at most that
long left, it retires with `short_lease` only if another full reservation
fits and the launch gate would admit a replacement after this worker leaves.
Otherwise it takes the next game. The controller checks the gate again
at creation time.

A game cut off by its worker's lifetime is requeued the same way. A worker can
start a game with less than `max_run_hours` left, and that game's limit is then
the worker's deadline. When a game that isn't its worker's first ends there
(`deadline`) before its own limit, after moves were seen, it is an infrastructure
end, not a result: its worker retires, the redo fills the position, and the
cut-off attempt shows in Cloud Workers as "deadline, no result". A worker's
first game is bounded by its lifetime by design, so one that ends at `deadline`
ends the run as before.

A worker of a running run that ends after playing a game, while positions or
redos remain unclaimed, is replaced one for one: the controller starts a fresh
worker in its place under the launch gate. The machines already used plus one
more worker's reservation must fit the run's infrastructure cap. A worker that
never reached a game is not replaced, so a failing boot can't loop. If the
controller can't start a replacement while another worker of the run is live,
nothing is recorded: the live workers keep claiming positions, and the
controller tries the replacement again on its next pass. Once no worker of the
run is left and a replacement still can't start, the run stops with
`REPLACEMENT_WORKER_REFUSED`, and each position keeps the attempt it has: an
unclaimed one never started. Once the imports settle, the operator can redo
the failed or cut-off positions on the stopped run with `bh cloud retry-dnf`,
as described next, after checking that the infrastructure cap and the launch
gate now leave room. The redo spends from the same run budget,
and a run stopped by its cap queues no redo. `max_dnf_redos_per_position` in
the cloud config bounds how many redos a position gets (2 unless set; 0 turns
requeue off). It counts every redo at the position, an operator's included,
but never refuses an operator's. No redo is queued once another attempt at the
position has a real result, because the first result stands. A run with more
than one agent requeues nothing.

An operator may redo a native infrastructure failure in its own position,
on a running or a stopped single-agent run, launched from the dashboard or
the command line. Check `bh cloud retry-dnf --ledger-id ID --created-at
TIMESTAMP --position N --check` against the same cloud config and data
directory, repeating `--position` for each failure. Use the original
benchmark timestamp from status and the one-based game number. After
approval, replace `--check` with `--allow-provider-calls --allow-paid`.

Each redo replays the failed attempt's exact inputs: the same private seed,
deck and stake, agent, model and effort, harness, certificate and soul
check. A redo of a stopped run also launches with the terms the failed game
recorded, not the preset as it now reads: the same packed config, provider
and tool-history mode. Any drift refuses it as `REDO_CONFIG_DRIFT` before
anything is created. The `--check` dry run doesn't pack the harness, so it
can't see this drift. Every check runs in process, and the output names only
positions and check codes. A position's last attempt may be replaced when it is a
settled, imported infrastructure failure, or when it ended with no result:
its machine is torn down, verified gone and settled, its charge is closed,
and it has no import, done or still to run. Any other attempt is refused,
so a pending or scored attempt is never replaced and no late import can
score a position twice.

On a running run, the controller assigns each redo at the back of the live
queue, under the same worker deadlines and the remaining model budget. Every
named position is checked first and all are queued in one write, so one
ineligible position refuses the whole request and leaves the queue as it
was. The live pool must run with the terms each failed game recorded, read
from the pool's first game, with no config recorded meaning the default
config. A mismatch refuses the request as `REDO_CONFIG_DRIFT`, and terms that
can't be read from either record refuse it as `REDO_TERMS_UNKNOWN`.

On a stopped run, the command takes the controller lock and acts as the
controller. A new pool plays only the named positions. Its width is the
smallest of the number of positions, the original launch width, the current
concurrency limit and the number of full worker reservations the remaining
infrastructure budget can cover. Replacements never increase the original
width. `--check` reports the planned worker count. The controller supervises
the workers that started through teardown and retains the signed request.
Once a retry fills the last missing score, both dashboard tabs report the
benchmark as complete. This also applies to earlier runs. Cloud Workers
retains the original stop reason, and the pool's recorded state stays intact. The pool's
model cap is what the run has left: the run cap less every attempt's
maximum charge, held charges included. Its machine cap is the run's
infrastructure cap less every settled machine. `--model-cap-usd` and
`--infrastructure-cap-usd` may ask for less, never more. Any unsettled
charge or machine refuses the redo. The new pool's first write already names
every position it redoes, so an interrupted admission leaves either no redo
or a whole one. A run with a redo, automatic or not, is never continued. A run
that is a source of the published comparison refuses every operator redo,
check included, as `REDO_SOURCE_PUBLISHED`, and a receipt that fails its file
checks or doesn't parse refuses as `REDO_PUBLISHED_UNREADABLE`: changing a
published comparison is a re-publication, never a side effect of a redo.
Publication holds the ledger lock from its first read through the receipt
write, and a stopped run's redo checks the receipt again under the lock that
admits its pool, so neither can slip between the other's check and write.

A redo stopped before its attempt ran is void, once the next controller has
recovered its pool. Its attempt counts as void only when all of these hold:
its pool is stopped or complete with no live worker; no start was ever sent
or recorded for it; it has no spend record, or a closed one with nothing
measured or held; and it has no import, done or pending. A void attempt
stays on record and never counts as an attempt at its position, so the
attempt before it can be redone again. It spends nothing from the run's
caps, and its machine counts against them only when a record of it exists.
Until its pool is recovered, the attempt is uncertain and a new redo of that
position is refused.

Study & Scores shows one attempt per position: the first one a redo may not
replace, or the last one that counts when every attempt may be replaced.
While a failed game's import is pending, its position shows that game. When
the import confirms an infrastructure failure, the redo takes the position.
When it finds a real result, the original stands and the redo is an extra
attempt that earns no score. Model spend on the scorecard covers scored games
only, and the Pareto chart prices the same games used for the paired win
rate. Cloud Workers lists each other attempt under Game records by its number
at the position, as replaced or as an extra that is not scored, and an extra
with a result of its own says the first result stands. An attempt with no
result is listed by how it ended, one still playing by its state and among
the active games, and a void attempt as never started. Every attempt counts
against the run budget. A failed redo can be redone the same way.

### Comparing completed runs

After a benchmark settles, the controller checks the order of the seeds,
decks and stakes across visible closed launches, including replacement
attempts. It writes the matching groups to an owner-only `score-groups.json`
in the cloud ledger. The receipt identifies matching layouts and attempts
without storing seeds or their hashes. For older runs or after an interrupted
refresh, rebuild it on the controller with
`bh cloud publish-score-groups --cloud-config FILE --data-dir DIR`.
This uses no worker or model calls.

The dashboard uses these groups when it cannot read the private bindings.
A changed order, stake or displayed retry invalidates that launch's match.
Missing or unreadable receipts leave the individual scorecards available.
Grouping affects the comparison charts only. It does not replace results,
change retry eligibility or relax the publication checks below.

Study & Scores reports median and longest play time for each effort. The
worker times each episode from the start of play through its final report,
before packing the results. This includes model calls and excludes setup,
worker resets, imports and teardown. Each scored position uses only its
selected attempt. Missing, incomplete or reversed timestamps reduce the
number of games timed without changing scores. The position table shows
individual durations. Parallel games can overlap, so their durations do
not measure the elapsed time of the batch.

On the controller, run `bh cloud publish-comparison --cloud-config FILE
--data-dir DIR --selection FILE` with a private JSON selection. The
selection names private runs, so it must be an owner-only regular file
(mode 0600, not a link or a pipe), checked and read through one open;
anything else is refused with `SCORE_SELECTION_NOT_PRIVATE` before it is
parsed. The receipt is read the same way. Its
`launches` list names closed, single-agent pool keys in column order.
Each launch must cover the same distinct games in the same order with the
same model, agent and stake, at a different reasoning effort. An optional
`restarts` object maps failed game IDs to the games from separate manual
queues that replaced them. A restart may itself be restarted, so a chain
runs from the launch's game to its last replacement, and only that last
game is scored. Each game in a chain must be one a redo may replace: a
settled, imported infrastructure failure, or an attempt that ended with no
result, with its machine settled and no import done or still to run.
The reader checks the private inputs, harness, certificate, policy and
model settings. It cannot start a game or edit a launch.

When an operator approves finishing a drained launch on a new harness,
`revisions` maps that launch key to `before` and `after` full Git commit IDs.
Use `restarts` only for an imported infrastructure failure or a position
whose private binding, start history and spending records prove it never
started. The native fingerprint, certificate, inputs and player must match.
An optional `later` list names further commits, in display order, whose
games may also fill gaps. Every commit in a revision must be distinct, or
the selection is refused with `SCORE_REVISION_COMMIT_REPEATED`. A fill from
a commit the revision doesn't name is refused, and so is a fill that is
itself an imported infrastructure failure (`SCORE_COMPARISON_FILL_FAILED`).
A scored game is never replaced.
Completed games stay on their original revision. Scores shows, for each
declared commit, its scored games and the model spend measured on them,
with held charges apart. A commit whose games lack a spend record shows its
spend as not recorded, never as zero. The column's totals are labelled as
pooled across those revisions: a measure across named harness revisions,
not one identical protocol. Each scored position is labelled with its
commit. A game on a commit the revision doesn't declare is refused with
`SCORE_COMPARISON_UNDECLARED_COMMIT`. Until all gaps have replacements,
the card says partial and the chart compares only shared scored positions.
Without a named revision change, the original strict comparison rules apply.

A revision with no `later` commits is written exactly as before, so its
receipt keeps its digest. A receipt whose revision names `later` commits
can't be read by a release from before this field. Before one is
published, confirm that the production reader and a named fallback release
can both read it, and keep the prior receipt so it can be restored.

An optional `study` names one archived study to include as a column.
The controller pairs its successful games by private seed, deck and stake,
checks native eligibility against the retained manifests, and reads the
actual effort there. The study's agent alias stays in the original records.
The combined display uses the matching launches' name. Missing, duplicate
or unverified games block publication.

By default the controller checks that the selected games share one protocol
across reasoning levels. It compares the configuration, provider, tool-history
mode, harness and scoring policy. A gap filled on a named revision counts as
its launch's harness. A term that differs refuses publication with
`SCORE_COMPARISON_PROTOCOL_DIFFERS` and the term's name. Only a launch records
its tool-history mode, and older records may lack a harness, so a study
column or a manual restart can leave a term unrecorded. That doesn't refuse
publication, but it is never read as a match: the combined card lists each
term as same, differs or not recorded, never its value. A receipt published
before this check is read as before, and its card names any term that
differs.

For an explicitly historical comparison, add `--historical` to
`bh cloud publish-comparison`. This allows different configuration files and
harness commits across completed columns. Every position must have a verified
score and every selected game must record the same native fingerprint.
The private position, model, stake, retry and other protocol checks still
apply. The dashboard derives its **Historical comparison** label from the
recorded differences. These scores describe the runs as played. They cannot
isolate the effect of reasoning effort.

Publication writes only an owner-readable `score-comparison.json` receipt
in the ledger. It contains the ordered game IDs, source references, the
verified study effort, any approved revisions and a digest of the selected ledger records. The
dashboard verifies that digest and scores the games from the ledger. It
needs no access to the private root for this comparison. If a source
is retired, the receipt disappears or a record changes, the dashboard
falls back to the individual launch cards. No game or bill is rewritten.

## Batches

An ordinary `bh cloud launch` takes one or more run IDs, and the runs it names are one batch:
each runs on a Droplet of its own, and all take the same kind, config, agent and
caps. A batch is admitted or refused as a whole, but it is not atomic: once the
creates begin, the runs already created stay, whatever happens to the rest.

**Admission.** Before anything is recorded, the launch checks the batch as a whole,
in these steps, and the first step that fails refuses every run with its codes. Steps
1 to 4 read no run record, expand no ID, pack nothing, open no tunnel and call no
provider:

1. A repeated ID in the command refuses with `RUN_ID_REPEATED`. A certify or check
   batch of more than one run refuses with `CERTIFY_TAKES_ONE_RUN` or
   `CHECK_TAKES_ONE_RUN`.
2. The episode choice's checks, as in [The launch](#the-launch). A model batch's cap
   must be at least its episode cap times its runs, in whole micro-dollars, and
   every run's proxy socket path must fit.
3. Count and cost: more runs than `max_concurrent_workers` refuses with
   `CONCURRENCY_LIMIT`, and a worst case for the batch over
   `infrastructure_budget_usd` with `INFRASTRUCTURE_BUDGET`. The setting is the only
   count limit; there is no fixed cap.
4. A seeded play batch's private root and seed file; see
   [Seeded play runs](#seeded-play-runs).
5. If every ID is recorded already, each run is reported a `duplicate` and nothing is
   launched; if only some are, the batch refuses with `RUN_ID_EXISTS`.
6. Any run still under supervision refuses with `RECOVERED_RUN_LIVE`. The launch's
   recovery runs first, so this is a running run it kept, left by a controller
   that died. The refusal comes before admission reads anything from the
   provider, and the launch then supervises that run to its end, as it supervises
   whatever its recovery leaves. The checks before each create count only the runs
   the batch creates, so no create waits on a run they can't see.
7. The owned inventory is read. The launch gate then checks every blocker, then room
   for all the runs at once: the live runs and the batch within
   `max_concurrent_workers`, and the worst case of every run in the batch within the
   budget for this launch. See [Budget](#budget). Then the preflight runs.
8. The harness is packed once, named after the first run, and a play batch's config,
   model and certificate checks run once against it.

A refusal at any of these leaves no record. The archive is deleted only when a play
batch's config, model or certificate check refuses; once any run of the batch is
recorded, nothing deletes or rewrites it.

**Creates.** The runs are then created one at a time, in the order named, all under
the ledger lock, and each run's record is durable before its create is sent. The
creates stop at the first run that isn't launched, and every run after it is refused:
with that run's codes if it was refused, or with `CREATE_FAILED` or
`CREATE_UNRESOLVED` once its create failed. Nothing is retried. A run whose host key
can't be made or pinned is refused with `HOST_KEY_UNAVAILABLE`. So a batch's first
run is recorded before any other, and as its ID is then taken, no later launch packs
over the archive the batch shares.

Only the batch's first create, like a single launch's, has its failure handled in full
before supervision begins: a create the API rejected (4xx) is torn down, and one that
may have succeeded is held while the controller looks for its Droplet. A later
create's failure takes only its first step there, durably: a rejected create's
teardown begins, or the run is held as an unresolved create, which refuses launches.
The run's own step then finishes the teardown, or looks for the Droplet, once
supervision begins, so the runs created before it never wait on those calls. A later
create known to have made nothing, as Time before supervision says, isn't a failure
to handle: its run ends there at once as `create_not_sent`, settled at no cost, with
no hold and nothing to look for or delete, and is refused with the code that ended
it.

Any other error, or an interrupt, that escapes the creates ends them, and no create
is sent after it. Once the ledger lock is let go, every supervised run is torn down
as `controller_error`, as on an error in the shared loop (see Supervision below), so
no run the batch created is left unsupervised, and the error is then raised.

**Time before supervision.** Supervision begins once the creates end, and each run's
boot timeout runs from its record, written just before its create, so the runs
created first wait on the rest. No other run is supervised meanwhile, since admission
refuses a batch while any is. Each later run adds three steps: a host key, which
`ssh-keygen` must make within 30 seconds; local work, which is the pin, a model run's
token and the run's durable record, with no time limit; and one create call, held to
30 seconds from its start, so no attempt starts once that time is gone, and each phase
of an attempt, and each wait before retrying a 429, is cut to fit. The batch's first
create, like a single launch's, keeps the client's own limits: 30 seconds on each
phase of a request, connecting, sending and each read, not on the whole request, and
at most four retries of a 429, which the API answers before acting, after waits of up
to 30 seconds each.

Each later run is checked twice against the earliest boot or worker deadline of the
runs this batch has created, as `boot_timeout_seconds` and `max_worker_hours` set them.
Before its host key, the key's 30 seconds, the create's 30 seconds and one poll must
fit before that deadline. Right before the create is sent, once the run's record is
durable, the create's 30 seconds and one poll must still fit, however long the key
and the local work took. A run that fails the first check is refused with
`DEADLINE_TOO_NEAR`, with no key made and nothing recorded. One that fails the second
is refused with the same code, its create never sent, and ends as `create_not_sent`.
Either way every run after it is refused with that code.

The checks bound only the host key and the create call, the steps that wait on
another process or the network, so neither can carry an earlier run past a deadline
before its first step. Local work is not bounded: the pin, a model run's token and
the run's record before the create, and the record of its outcome after it, which
must be durable before the next step. A local write that stalls can carry an earlier
run past its boot or run deadline before its first step. That step then ends the run
as it ends any run past a deadline, as `deadline` or `boot_failed`, and the second
check still keeps the create after the stall from being sent. This is deliberate:
supervision's steps write to the same ledger, so a stalled disk would hold them up
wherever the batch's local work ran.

A create cut off with an attempt in flight may still have made a Droplet, so its run
is held as an unresolved create, as above. One that ran out with none in flight, each
attempt before answered 429, made nothing: it is refused with `NO_TIME_LEFT` and ends
as `create_not_sent`, as a create never sent does, and every run after it is refused
with that code.

**Lines and exit code.** The launch prints one JSON line for each run named, in
order, as soon as its outcome is known and before supervision begins: `launched`,
`duplicate`, `create_failed`, `create_unresolved`, or `refused` with its codes. A run
stopped by an earlier run is `refused` with the codes above. An ID recorded already
shows its record's state, as a `duplicate` or a `refused` line, and so does a run
whose create made nothing, `refused` in state `torn_down`. A recorded run of a
batch of two or more also carries its `batch_id`. The launch exits nonzero if any line
is neither `launched` nor `duplicate`, or if any alert is active at the end.

There is no record of a batch as a whole, and a line missing after the controller
dies doesn't prove that no create was sent: the run records are the truth. A create
is sent only once its run's record is durable, so an ID with no record was never
created. A record whose create has no known outcome is ambiguous: the restart holds
it as an unresolved create, which keeps its reservation and is released only as
[Ambiguous creates](#ambiguous-creates) says, and its create is never sent again.

**The batch ID.** Each run of a batch of two or more records the first run's ID as
its `batch_id`. A run launched alone records none, and reads as a batch of its own, as
do runs recorded before batches. Status shows each run's batch and lists each batch's
runs together; see [Status in the dashboard](#status-in-the-dashboard).

**Supervision.** Each run is supervised on its own. Each tick starts a step for each
live run that has none in flight, on a thread of its own, and a step holds only its
run's lock; see [Ledger](#ledger). So a slow call in one run, such as a long push or
archive copy, holds up no other run's status reads, heartbeat or deadline. Each step
is tracked from the moment its thread starts, so if a later step's thread can't be
started, the shared stop below still waits on it. A tick waits up to `poll_seconds`
for the steps it started; a step still going then runs on beside the loop, and no
later tick waits for it. So a step that turns long can hold other runs' next steps
back by one poll, once. [Store imports](#the-store-import) run independently of
worker supervision for benchmark pools.

An error in one run's step tears that run down alone, as `controller_error`, and
stops its model link at once, whatever the teardown left. That run gets no further
steps, and the launch raises the first such error once the other runs have ended and
the imports have run.

An error or interrupt on the shared loop tears every supervised run down. First,
before waiting on any step, the launch's process fences every model link at once: each
proxy's admission closes for good, so no request it takes from then on is sent
upstream, and each tunnel stops. No link opens again in that process, so a run still
installing ends `model_link_unavailable` at its start. Each proxy still waits out an
attempt in flight, at most 10 seconds, and writes its final snapshot at its run's
teardown, as on every teardown path. Then each run is torn down as `controller_error`,
each teardown on a thread of its own under its run lock, so none waits on another to
start or end: a run with no step in flight at once, without waiting on any step, and a
run with a step in flight when that step returns, if it is still supervised then,
since a step can't be cut off part way and each has a time bound of its own. A run
whose teardown thread can't be started, as when the process is out of threads, is torn
down on the loop's own thread instead, once the loop has tried to start each other
teardown that can begin then. Each run's teardown is tried once, within its own
cleanup window, and the launch raises once every teardown and step has ended. So,
while threads can be started, only a run with a step in flight waits, and only on its
own step: for a run still installing, up to the time left before its boot deadline,
since the bundle and harness pushes may take all of it; for an archive copy, 15
minutes; for a teardown, its cleanup window. A slow teardown, such as one still
retrying its verification reads, holds up only its own run, unless it runs on the
loop's thread, where teardowns run one after another and hold up the loop meanwhile. A
teardown that can't be verified stays unverified, its exposure kept, and holds
launches, as on every teardown path.

**Spend.** Each run's proxy holds its run to the episode cap, and the batch cap only
has to cover those caps together. Each run's spend file is its own, so the books of
two runs never mix. Every proxy uses the one key, so a batch's runs share its rate
limits, and N runs can send 30N count calls a minute; see
[What the proxy forwards](#what-the-proxy-forwards). Infrastructure spend is reserved
at admission, the batch's runs times the worst case, and is not a cap on the bill;
see [Budget](#budget).

## Deck and stake

`--deck DECK` and `--stake STAKE` choose a play batch's pair without editing a config.
Each replaces one half of the config's pair, and an omitted one keeps the config's:
`--deck PLASMA` on `configs/smoke.yaml` plays Plasma Deck on White Stake. Names are the
catalog's, as `run_options.json` lists them. An unknown one is refused as `UNKNOWN_DECK`
or `UNKNOWN_STAKE`, and either flag on a `certify` or `check` launch as
`EPISODE_OPTIONS_NEED_PLAY`, before any record is read. The pair is resolved once for the
batch, where its config is loaded, and the selected certificate is checked for it; the
one Linux certificate covers every catalog pair. With neither flag, nothing changes: the
record has no pair, and the start passes none.

```
bh cloud launch r1 r2 --deck PLASMA --stake GOLD --allow-provider-calls
bh cloud launch s1 s2 --seed-file ~/seeds/plasma-gold.json --deck PLASMA --stake GOLD \
    --allow-provider-calls
```

An ordinary run's record keeps the pair as `configuration`, and status shows it. A seeded
run keeps it in its private record, beside its seed's binding, and its start reads it from
there; a private record that can't be read sends no start. Its shared record and status
row hold no pair. A launch has one pair, so seeds that need different pairs go in separate
launches with seed files of their own.

The worker takes a pair only on a play job, with both names, and refuses anything else as
`bad arguments`. Its `episode` stage then checks both names in the harness's own catalog,
also as `bad arguments`, and builds `bh run`'s arguments with `--deck` and `--stake`. As
its last step before starting `bh run`, it checks those arguments carry exactly the job's
pair, or none for a job without one; otherwise the run ends as
`configuration_not_applied`, with no command started. `bh run` applies the pair to its
own copy of the config, never the file, and takes it as the expected value: before the
agent sees the game or any model request is made, token counts included, the config the
game is built from must hold it. If it doesn't, `bh run` exits 82, and the run ends as
`configuration_not_applied` too. Either way nothing was played on the wrong pair, so a
seeded attempt stopped there has no boundary mark and is unplayed. The native start check
stays: a game that starts a pair other than its config's ends as
`NATIVE_CONFIGURATION_MISMATCH`. The episode freezes its pair into its protocol, which
comes home in the archive and stays in the imported store, the private one for a seeded
run.

## Model runs

A model run is a play run whose episode a model plays. Its provider key never leaves
the controller. The launch's process holds it in the run's model proxy, and the
worker reaches the proxy through an SSH tunnel with the run's token, which only that
proxy accepts. A single worker can alternate between OpenAI Responses and Claude
Messages. Each assignment gets a fresh socket, token and spend record.

### The launch

`--agent` names a model in the episode's config. A model run needs `--allow-paid`
and both caps, `--max-episode-cost-usd` and `--max-batch-cost-usd`. The launch
checks the choice before anything is recorded, and the first check that fails
refuses it. Those that need the harness run after the pack, before the certificate:

| Code | Refused when |
| --- | --- |
| `EPISODE_OPTIONS_NEED_PLAY` | A certify launch names a config, an agent, paid execution or a cap. |
| `CONFIG_OUTSIDE_HARNESS` | The config's path could leave the harness: it is absolute, or a part is empty, `..` or starts with a dot. Once the harness is packed, also a config that is not a regular file in it, or is over 1 MiB. |
| `MODEL_RUN_NOT_PAID` | A model run without `--allow-paid` or without both caps, or with a batch cap below its episode cap times the runs in the batch, in whole micro-dollars; or a heuristic run with either. |
| `MODEL_AGENT_UNKNOWN` | The agent is not a name of letters, digits, `_` and `-`, or the config has no such agent, or the Claude ID is outside the [declared presets](harness.md#claude). |
| `PAID_EXECUTION_NOT_AUTHORIZED` | A cap the harness refuses: not positive, not finite or over 1,000,000. |
| `MODEL_KEY_MISSING` | The controller lacks the selected provider's key. |
| `REASONING_UNAVAILABLE` | The selected effort is unavailable for this model. |
| `CLAUDE_LONG_CONTEXT_PRICING_NOT_CONFIGURED` | The configured input limit exceeds the Claude preset's priced range. |
| `MODEL_SOCKET_PATH_TOO_LONG` | The proxy's socket, `cloud/model/<run_id>/proxy.sock` under the data directory, would be over 107 bytes, the most a unix socket binds. |
| `CONFIG_INVALID` | The config does not load as `bh run` loads it, or leaves a cap `uncapped`. |
| `EPISODE_CAP_BELOW_RESERVATION` | The episode cap is below the harness's own per-call reservation, or below the proxy's ceiling for a request that sends reasoning back. |
| `MODEL_REASONING_REPLAY_UNBOUNDED` | An OpenAI model uses reasoning without a priced context window to bound replay. |

A heuristic run may name a config too, and the path, config and certificate checks
apply to it. The harness's own paid checks run with the run's caps and refuse with
their own codes. The run records its config, unless it is the smoke config, and as
`model_run` a model run's agent, provider, model, reasoning effort and two caps.
Records with no provider field use OpenAI for backward compatibility. The key and the token are never
recorded.

### The key, the token and the tunnel

The launcher reads `ANTHROPIC_API_KEY` or `OPENAI_API_KEY` according to the
packed config. It generates a game token from 32 random bytes encoded in hex.
The launcher keeps both in memory and out of command arguments and logs. After the certificate, the install pushes the token on stdin to the
root-only `model-token` in the game's directory. Just before the start, the process
starts the run's proxy on its socket, owner-only in an owner-only directory, then the
tunnel: `ssh -N` with the run's pinned options, `-o ExitOnForwardFailure=yes` and
`-R /var/lib/bh-worker/games/<run_id>/model.sock:<proxy socket>`, which forwards a socket on the
Droplet to the proxy's. A proxy or tunnel that cannot start stops the run with
`model_link_unavailable`, before the worker starts. So does a start reached by any
process but the launch's, which alone holds the key and the token.

On the Droplet, the `model_link` stage runs between `certificate` and `episode`. It
fails, with nothing sent, when the socket is missing, is not a socket (a link to
one included), is not the worker's own or is open to anyone else, or when the
token file is missing, a link, or not 64 lowercase hex characters. The episode's
`bh run` then has `--allow-paid` and the run's two caps. The worker sets just
the selected provider's key variable to the game token and `BH_MODEL_PROXY_SOCKET`
to the socket. The harness sends both counts and paid requests through the socket.
Each paid send carries a fresh `X-Bh-Attempt` ID. Only root can open the
socket, so the game's run user can't.

A tunnel the launch's process finds gone once the worker has started is noted once
as the run's `model_link`, `lost`. The run goes on: its next model request fails,
and the run ends as its worker reports.

### What the proxy forwards

The proxy serves one request at a time, and logs no body, header, key or token. A
request must carry the game token, compared in constant time. It accepts only
a `POST` with a bounded `Content-Length`, no transfer encoding and a strict JSON
object. The controller chooses the upstream address and builds all headers.

**Claude** uses `x-api-key` on `/v1/messages` and `/v1/messages/count_tokens`.
The proxy checks the model, adaptive thinking, effort, inline text and tools,
and five-minute cache markers. Assistant turns must match a digest the proxy
recorded from an earlier response in this game. Paid requests must stream at the configured output limit
and request the standard tier. The controller supplies its own workspace header.

**OpenAI** uses a bearer token on `/v1/responses` and `/v1/responses/input_tokens`.
Each top-level field is in one of two classes. The proxy refuses any other field.

- **Counted**, in the payload the count endpoint counts, so the proxy's own count
  covers it: `model`, `input`, `tools`, `tool_choice`, `parallel_tool_calls` and
  `truncation`.
- **Output or price only**, which the reservation's output cap and highest rates
  cover: `max_output_tokens`, `stream`, `store`, `service_tier`, `reasoning`,
  `prompt_cache_options` and `include`, and `temperature` when the config sets one.

The values are the harness's: the run's model, `truncation: disabled`,
`service_tier: default`, `stream` on and `store` off, an output cap no higher than
the config's, function tools only, and input items by type and key: messages with
text blocks, function calls and their outputs, and reasoning items. Both token
counts and paid requests preserve an assistant message's optional `phase`
(`commentary`, `final_answer`, or `null`). Other message roles cannot set it. The proxy
refuses server-held context, compaction items, remote assets such as images and
files, built-in tools and any separately billed feature. A count call from the
worker must be exactly the count payload, the counted fields alone. Count calls are
free: they reserve nothing, and at most 30 a minute go upstream from each run's
proxy. Simultaneous games on one provider share that key's rate limits.

During live play on a position with controller checkpoints, the harness
sends the complete request to the private `/bh/measure` route for its input
check. The controller validates it and builds the provider count payload.
The resulting count can satisfy the next reservation once if the entire
request matches. A different request needs its own count. Ordinary worker
counts never set a reservation. The existing reasoning and Claude price
ceilings still apply.

| Code | Status | Refused when |
| --- | --- | --- |
| `MODEL_TOKEN_REFUSED` | 401 | The request lacks the correct token for this game and provider. |
| `MODEL_PATH_REFUSED`, `MODEL_METHOD_REFUSED` | 404, 405 | Another path, or another method. |
| `MODEL_REQUEST_TOO_LARGE` | 413 | Over the config's request bytes. |
| `MODEL_REQUEST_UNSUPPORTED` | 400 | Not the harness's shape, not strict JSON, or holding a seeded game's seed. The worker gets only the code; the spend file names the check. |
| `MODEL_ATTEMPT_MISSING`, `MODEL_ATTEMPT_DUPLICATE` | 400, 409 | A paid request with no attempt ID, or one already recorded. |
| `MODEL_COUNT_RATE` | 429 | Over 30 count calls a minute, with `Retry-After`. |
| `MODEL_COUNT_UNAVAILABLE` | 503 | A count upstream failed or came back malformed: the proxy's own, or a worker's count call. |
| `MODEL_UPSTREAM_UNREACHABLE` | 503 | The provider could not be reached, so nothing went out. |
| `MODEL_UPSTREAM_LOST` | 502 | The paid call failed after it went out, before any of its answer was passed back. |
| `MODEL_RUN_CAP`, `MODEL_RUN_CLOSED`, `MODEL_RESERVATION_EXCEEDED`, `MODEL_INPUT_OVER_LIMIT`, `MODEL_INPUT_UNBOUNDED`, `MODEL_REASONING_REPLAY_UNVERIFIED`, `MODEL_REASONING_REPLAY_UNBOUNDED` | 403 | See below. |

The harness retries a 429 or a 503 as a new attempt with a new ID, within its
transport attempt limit. The proxy's own 503s, `MODEL_UPSTREAM_UNREACHABLE` and
`MODEL_COUNT_UNAVAILABLE`, keep that limit, 1 and 2 seconds apart. A 503 or 529 passed
on from upstream waits on the harness's longer overload schedule. An error event inside
an upstream stream is passed on unchanged, and the harness decides from its codes
whether to retry.

### Reservations

Before a paid request goes upstream, the proxy reserves its worst case, R, in whole
micro-dollars, always rounded up, and writes it to the run's spend file. It admits
the request only while measured spend, exposure, every open reservation and R fit
under the episode cap, rounded down to a micro-dollar, and refuses it otherwise with
`MODEL_RUN_CAP`.

For **Claude**, the controller counts the exact Messages payload itself and
includes the same input safety margin as the worker. It reserves the full
configured input allowance at the highest input rate, including cache writes,
plus the output cap. Final usage prices ordinary input, cache reads, cache
writes and output separately. Incomplete or unpriced usage retains the reservation.

For **OpenAI**, each request has one of two bounds.

- **The count path**, for a request that sends no reasoning back. The proxy counts
  the request itself through the count endpoint, just before it is sent, and never
  uses a count the worker sends. A count above the config's input limit is refused
  as `MODEL_INPUT_OVER_LIMIT`. R is the count at the highest input rate of its tier,
  plus the output cap at that tier's output rate. A count above 272,000 tokens for a
  model with no long-context tier is refused as `MODEL_INPUT_UNBOUNDED`.
- **The ceiling**, for a request that sends reasoning back, which the count endpoint
  isn't documented to count. R is the model's context window at the highest input
  rate any input up to it pays, plus the output cap at the highest output rate. A
  reasoning item is admitted only if its SHA256, over its canonical JSON with sorted
  keys and no whitespace, matches one this run's completed responses returned, so
  one changed in any way is refused as `MODEL_REASONING_REPLAY_UNVERIFIED`. The
  spend file keeps only the digests. The private position files described above
  separately hold the replies for replay. A model with no window refuses the request as
  `MODEL_REASONING_REPLAY_UNBOUNDED`.

For `gpt-6-luna` the figures are its documented context window, 1,050,000 tokens,
its maximum output, 128,000 tokens, its standard rates and its long-context tier, as
the [harness](harness.md#gpt-6-sol-and-luna) lists them, from its
[model page](https://developers.openai.com/api/docs/models/gpt-6-luna) and the
[pricing page](https://developers.openai.com/api/docs/pricing), checked 2026-12-04.
A request with more than 272,000 input tokens is priced in full at the tier's
rates, reasoning output included; one at exactly 272,000 is standard. At the luna
config's 32,768-token output cap the ceiling is 0.287076 USD; at 128,000 it would be
0.3585. A request that sends reasoning back holds that much while it is in flight,
so an episode cap needs room for a few such requests above the expected spend.

The benchmark agent's config caps input at 1,017,232 tokens, its window less its output cap.
Within one decision, each tool follow-up carries back the earlier answers, reasoning
included. One full answer's reasoning, 32,768 tokens, therefore always fits the next
request. A lower cap ended games as `INPUT_TOKEN_LIMIT` when a long answer was
followed by a helper call. The harness holds 0.278884 USD per call at that cap, the
long-context tier's worst case, against the game's own cap. So the last 0.278884 USD
of a game's cap can't start a call.

### Settlement

Each attempt goes upstream once, with one connection attempt and no retry. The
proxy passes the stream back as it arrives, with only the headers the harness reads,
and reads it to its end even once the worker has gone. The attempt then settles:

- **Released**, at no cost, only when the connection failed before anything went
  out.
- **Measured**, at its usage's cost, only when the stream completed with a
  well-formed usage. The tier follows the usage's own input tokens, and a model with
  no long-context tier prices any usage at its standard rates. A measured cost over
  its reservation means the bound was wrong: the proxy records
  `reservation_exceeded` and refuses every later request as
  `MODEL_RESERVATION_EXCEEDED`.
- **Exposure** otherwise, at its whole reservation: an error status, a stream cut
  or failed, a missing, malformed or unclassified usage, a timeout, or a lost
  connection.

Each answer closes its connection. A relayed answer is sent in chunked framing, and
its last chunk goes out, after the attempt settles, only when the upstream answer
ended on its own. A relay the proxy stopped, on its response-byte cap, a failed
upstream read or the run's stop, ends without it, so the worker reads a lost
response, which the harness never sends again. A stream the provider ended cleanly
before its final event keeps its last chunk, and the harness may send it again as a
new attempt.

### The spend file

The run's spend file, `cloud/model/<run_id>/spend.json`, is the record of its model
spend: each attempt's reservation and how it settled, the upstream calls by kind,
the refusals by code, and the reasoning digests. Every refusal the proxy makes also counts
its check in `refusal_checks`, by a fixed name and never with any of the request's text: a
shape refusal by names such as `request_fields`, `message_phase`,
`assistant_block_annotations` or `private_seed`, any other by the one check that raised
it, such as `token`, `count_rate` or `upstream_lost`. A failed count names its cause and
the route that asked for it: `count_transport` or `count_oversize` on `.worker` or
`.reservation`, and `count_status` or `count_answer` on `.reservation` only, since a
worker's count call passes back whatever status and answer came. For `count_status`,
`count_statuses` counts the provider's HTTP status as a number; nothing else of the
answer is kept. A status outside 100–599 isn't counted, though its refusal and check
still are. The book's own refusals, such as `MODEL_RUN_CAP` and `MODEL_RUN_CLOSED`,
are counted by code alone. While the run is supervised, only
its proxy writes it, durably, before the step that changed it goes on. A proxy that
starts over an existing file loads it, and any attempt still open becomes exposure.
An attempt ID it recorded is refused there too, never sent again.

The launch process closes the proxy before reusing a worker or tearing it
down. This fences spending before the game's store is imported. The proxy
closes admission and releases every attempt not yet sent, in one step under the spend
file's lock. A request that reaches its handoff after that, the step that records it
as sent, is refused as `MODEL_RUN_CLOSED` and never sent; that holds for a count call
too. The proxy then waits at most 10 seconds for an attempt in flight. It writes the
final snapshot, where any attempt still open counts as exposure, then stops, and the
tunnel stops after it. Nothing writes the file again: a settlement that arrives later
is dropped, and nothing goes upstream. The run keeps the final totals as
`model_spend`. A spend write that fails doesn't stop the fence: the proxy still takes
its final snapshot and closes its socket, the tunnel still stops, and the teardown
goes on; the seal described below then finishes the run's accounting. Until then,
a final snapshot held only in memory is not final on disk, and status shows the
file's figures as not final. A run that leaves supervision another way, such as a
cancel from another process, has its link stopped at the launch's next tick, or at
the latest when that process's supervision ends, before its imports.

The fence has one boundary. A call that won its handoff may still reach the provider
after the final snapshot, when its process paused between the handoff and the send,
or its connection was slow to open. Such a call's reservation stays exposure, and
nothing writes the file after the final snapshot. A call that lost its handoff is
never sent. The fence holds no lock while it waits, never waits longer, and never
cancels a started call.

A restarted controller never restarts a run's proxy or tunnel. It notes the link
`lost`, and its teardown writes the final snapshot from the file.

A model run whose proxy is gone has its spend sealed: once the run has left
supervision and no link in the sealing process holds it, its file is finalized from
disk, so any attempt still open becomes exposure at its whole reservation, and the
run keeps the file's final totals as `model_spend`. Only a process that holds
`controller.lock` seals, since holding it proves no launch's process is alive to
hold a proxy over the file. A run still supervised is never sealed, a second seal
changes nothing, and nothing goes upstream. The controller seals at its recovery,
before the imports, and at each tick that finds the ledger lock free.
`bh cloud reconcile` and `bh cloud cancel --allow-provider-calls` seal after their
own teardown and
verification: each takes the lock without waiting, seals and lets go. Their output
adds `model_spend`, which lists the runs `sealed` and those `unsealed`, whose file
couldn't be read or written. While a controller holds the lock, `model_spend` gives
`skipped` with `CONTROLLER_BUSY` instead; a ledger still locked after 30 seconds gives
`LEDGER_BUSY`. Either way the run isn't sealed yet: its accounting is still pending.
After `CONTROLLER_BUSY`, that controller's next tick seals it, unless the controller
exits first; then, as after `LEDGER_BUSY`, the next reconcile, cancel with the
provider flag, or launch's recovery seals it. The seal never changes the command's
teardown or its exit code.

### How a refusal ends the run

`MODEL_RUN_CAP` means the run's cap is spent, so the episode ends as the harness's
own cap ends it: `BUDGET_EXHAUSTED`, with reason `MODEL_RUN_CAP`, and `bh run` exits
0. The import replaces the pending result with `episode_incomplete`.
Any other refusal, a lost link and a
restarted controller end the episode `INFRASTRUCTURE_FAILURE`, so `bh run` exits 1
and the run ends `worker_failed:episode`. Its store is still imported.
The harness's own spending ledger follows its usual failure path. The
spend file is the record of what was dispatched.

### The status

A model run's status adds `model`: its agent, model, episode cap as `cap_usd`, and
link, and its `spend`. That is the proxy's file as it stands while the run lasts,
then the record's final copy. The spend shows provider-measured spend and held
exposure apart, any reservation still open, the paid and count calls that went
upstream, the refusals by code and by check, `reservation_exceeded` and whether the
figures are final. `cap_usd` is always the run's episode cap; a batch's cap is checked at the
launch and not shown.

## Launches from the dashboard

With launches on, the dashboard's Cloud Workers tab offers [benchmark queues](#benchmark-queues)
and ordinary launches of up to `max_concurrent_workers` games.
The [dashboard guide](dashboard.md#start-games) covers passkey confirmation. The dashboard holds no key and never calls the provider. It
previews a launch from the ledger and the settings file with the controller's own
admission checks, and files requests in an inbox. The launcher, a separate user
service of the dashboard's account, is the only process that acts on them, and only
its unit's environment holds the provider and model keys. The command line is
unchanged: a launch from either side holds the same controller lock, so each finds
the other `CONTROLLER_BUSY`. [Dashboard launches](#dashboard-launches), under Limits,
says what this guards against and what it doesn't.

### Presets

The dashboard offers only the presets named in the settings file's
`launch_presets`. The browser sends a preset's name and a count, and never sees a
path. Each preset names an `agent`, a run `config` inside the harness and whether
it's `paid`. A paid preset also names `max_episode_cost_usd`, its model cap per
game, in USD as the file's other money settings are written. The cap is read exactly
from the digits written, so it must be whole micro-dollars: a finer cap, a cap on an
unpaid preset, or a paid preset without one makes the settings file invalid. A
batch's model cap is the count times the cap per game, computed in whole
micro-dollars, so it meets the batch-cap check exactly. The checked-in file carries
only `baseline`: the heuristic agent on `configs/smoke.yaml`, with no model spend.
Each preset's full definition and the settings file's SHA256 are part of the plan the
owner signs, so changing either needs a new confirmation.

### The ledger's identity

`bh cloud mint-identity` gives the ledger its identity, once, in
`cloud/identity.json`: a random ledger ID, the controller ID, and the filesystem and
inode of the directory it was minted in. It prints the ledger ID, and refuses with
`CLOUD_LEDGER_ALREADY_IDENTIFIED` when the ledger has one. A copy of the ledger,
identity file and all, reads as moved, `CLOUD_LEDGER_IDENTITY_MOVED`, and a ledger
without a valid file as `CLOUD_LEDGER_UNIDENTIFIED`. Either refuses every launch from
the dashboard. The filesystem is named by statvfs's ID, which stays the same when a
disk comes back under another device number; only where a filesystem reports none
does the device number stand in. `bh cloud status` and the dashboard report the
ledger as `ledger: {id, state}`, with the ID only while the ledger is where it was
minted. The dashboard shows the ID's first 8 characters, to check against the
launcher's.

### The deployment file

The launcher and the enrollment ceremony read every path from one JSON file the
deploy writes, named by `--deployment`; the dashboard never reads it. A file that
doesn't parse, repeats a key, or has an unknown, missing or invalid field is refused
with `CLOUD_LAUNCH_DEPLOYMENT_INVALID`.

| Field | Meaning |
| --- | --- |
| `data_dir` | The absolute data directory. The ledger is its `cloud/`. |
| `settings` | The absolute path of the controller's settings file. |
| `access` | The absolute path of the [access settings](#access-settings). |
| `ledger_id` | The ledger ID `mint-identity` printed. |
| `origin` | The dashboard's exact HTTPS origin, as a browser sends it: a lower-case host, no path or trailing slash, and a port only when it isn't 443. |
| `rp_id` | The passkey's relying party: the origin's host name. |
| `dashboard_port` | The dashboard's loopback port, where the enrollment ceremony serves its page. |

The dashboard runs with `--view-only --cloud-config FILE --public-origin ORIGIN
--cloud-launch`, where `ORIGIN` is the deployment's `origin`; see the
[dashboard guide](dashboard.md#start-games).

### The launcher

`bh cloud launcher --deployment FILE [--allow-provider-calls]` is one start: it acts
on the inbox and exits. Its files are in the ledger's `cloud/launch/`:

| Path | Holds |
| --- | --- |
| `inbox/` | The items the dashboard files: `<request_id>.prepare.json` when the owner presses Start, and `<request_id>.confirm.json` with the passkey's answer. |
| `records/` | One record per request, written only by the launcher: the signed terms once issued, the take, each run's outcome, the last 8 notes and the final state. |
| `rejected/` | Anything in the inbox that isn't an item, kept up to 64; past that it's deleted, with one line on stderr. |
| `owner/owner.json` | The owner's passkey, written only by the enrollment ceremony. |
| `launcher.lock` | The launcher's lock. |

Each start, in order:

1. Without the ledger's identity file it exits with `CONTROLLER_IDENTITY_MISMATCH`,
   creating nothing.
2. It takes the launcher's lock. If another start holds it, it exits 0 with
   `LAUNCHER_BUSY` and leaves the items to that start.
3. It reads the settings file and checks that the identity file, the deployment and
   the settings name one ledger. If not, it answers every item with
   `CLOUD_SETTINGS_INVALID` or `CONTROLLER_IDENTITY_MISMATCH`.
4. It looks for a request it took before its last exit; see Unfinished work below.
5. For each prepare item, it rebuilds the plan from its own files under the
   controller lock, and issues or refuses it. Issued terms hold the plan, a nonce and
   a five-minute expiry by the launcher's own clock. The challenge the passkey signs
   is the SHA256 of those terms as the record holds them, so the signature covers
   the request and ledger IDs, the plan with its spend limits, and the expiry. At
   most 4 unexpired challenges are open at once; past that a prepare is refused
   `CLOUD_LAUNCH_BUSY`.
6. It takes at most one confirmed request. The owner's passkey is checked first, as
   the dashboard checked it; see [What a confirmation checks](#what-a-confirmation-checks).
   Then, under the controller lock: the expiry, read once the lock is held
   (`CLOUD_LAUNCH_EXPIRED`); the ledger's identity, and that none of the request's
   run IDs is recorded (`CONTROLLER_IDENTITY_MISMATCH`, `RUN_ID_EXISTS`); and the
   plan, rebuilt, equal to the record (`CLOUD_LAUNCH_PLAN_CHANGED`, with the gate's
   codes kept as reasons). Then the take: the record says taken, synced with its
   directory, before the item is removed and before any provider call. With provider
   calls off the request is then admitted and final, and nothing is created. With
   them on, the launcher recovers as `bh cloud launch` does and rebuilds the plan
   again, which must still equal the record. It launches the batch with the agent,
   config, count and caps from the record, from a checkout held to the signed
   harness commit and native fingerprint, and supervises it to teardown. Each run's
   outcome goes into the record as soon as it's known. A batch that launched no run
   is refused at once, with its first run's codes, but it stays the restart trigger
   and becomes final only once every run it recorded is torn down. Any other valid
   confirm item in the same start is refused `CLOUD_LAUNCH_BUSY`.

A refusal before the take is final, `CONTROLLER_BUSY` included. A refused
prepare gets a refused record. A confirm that fails a check, or that an answer to
every item covers, only adds a note to the record, so a forged item can't cancel the
owner's request; each note is also a JSON line on stderr. Every start answers each
item it reads and removes it, or moves it aside, so no item makes the path unit fire
again.

**Provider calls off**, the default, is the mode for a dry run. The launcher never
builds a provider client and never recovers, supervises or tears down, on any path.
A confirmed request is admitted exactly once.

**Unfinished work.** The take is one durable write, and it's also the restart
trigger: every start first looks for a taken record not yet final, whatever its
state says since, a refused one included, whether an inbox item, a restart or the
boot started it. A record becomes final only when its batch is resolved: none of its
runs was recorded, or every recorded run is torn down, as the ledger shows. In either
mode such a record is made final from disk at once, and one taken but never launched
or refused reads `interrupted`. Otherwise:

- With provider calls on, the launcher answers every item `CLOUD_LAUNCH_BUSY`, then
  recovers and supervises the runs under the controller lock, as any restarted
  controller does. A provisioning run is torn down, never adopted; a create that may
  have succeeded is held as unresolved; a running run is supervised to teardown. The
  record becomes final only once every teardown is verified.
- With provider calls off, nothing is touched. The record gets a reconciliation note,
  once, and every item is answered `CLOUD_LAUNCH_RECONCILIATION_NEEDED`. An operator
  reconciles the runs from the command line.

A taken request never starts a second batch.

**Exit rule.** The launcher exits 0, `LAUNCHER_BUSY` included, except with provider
calls on and a taken request left unfinished, when it exits 1 so the service tries
again later. With provider calls on, the first SIGTERM makes the shared stop: every
run of the batch is torn down, and the record is final only if every teardown is
verified. A later SIGTERM waits for that. A SIGTERM outside a batch exits 1 and
leaves any unanswered item for the next start. With provider calls off the launcher
installs no handler, and a stop just ends it. `--check` checks only the ledger's
identity, with no lock and no inbox: it prints the ledger ID, and exits 1 on a
mismatch.

**Environment.** The launcher reads `DIGITALOCEAN_TOKEN` only with provider calls
on, as `bh cloud launch` does. In both modes, including dry runs, each paid preset
needs its own provider's key. Preparation and confirmation both check for missing
keys (`MODEL_KEY_MISSING`) and excessive socket paths (`MODEL_SOCKET_PATH_TOO_LONG`).
The dashboard needs no provider credentials.

**Units.** The repository ships no unit files; the deploy writes them. A user service
of the dashboard's account runs `bh cloud launcher`, with the keys in its own
environment only. It's started three ways:

- by a path unit, whenever an item lands: `PathExistsGlob=` on the inbox's `*.json`;
- once at boot (`WantedBy=default.target`), so a start finds a request taken before
  a crash or a power cut even with an empty inbox;
- by systemd after a non-zero exit (`Restart=on-failure`, with a `RestartSec=`
  delay), since that means a taken request is unfinished.

A clean exit isn't restarted, and a crash loop backs off instead of spinning. While
the launcher is down an item just waits: the panel says the launcher hasn't answered
and nothing started. The five minutes to confirm count from issue, so a late answer
still gives the owner all of them.

### The enrollment ceremony

The owner enrolls the passkey in person, at the owner's own terminal, with the
dashboard stopped for a few minutes: `bh cloud owner-enroll --deployment FILE`. It
binds the dashboard's loopback port first, so the phone reaches it at the dashboard's
usual address, and stops with `OWNER_ENROLL_PORT_BUSY` if the port is taken. It
prints a one-time code in the terminal only and serves one page. The phone opens that
address, enters the code and creates a passkey with user verification: Face ID, or
the device passcode. The command checks the code, 5 tries at most, the exact origin,
the RP ID and the user-verified flag. It stops after one registration it verified,
shows the new passkey's ID, and asks in the terminal:
`Save this passkey as the owner's, replacing any other? [y/N]`. Only `y`, in either
case, saves `owner/owner.json` and prints `{"saved": true}` with the credential ID.
Any other answer, `yes` or an empty line included, saves nothing and prints
`{"saved": false}`. A ceremony that ends with no
verified registration, after 5 wrong codes or a stop from the terminal, prints
`OWNER_NOT_ENROLLED`. Both exit 1. Running it again replaces the passkey, which is
also how one is revoked. A synced passkey carries no attestation, so nothing here can
tell a phone's key from a software one: what stands behind the passkey is the owner
being there, with the code and the phone. The page says each refusal in plain words,
with its code: `ENROLL_CODE_INVALID`, `OWNER_REGISTRATION_INVALID` with the failed
check, and `ORIGIN_FORBIDDEN`.

### What a confirmation checks

The dashboard and the launcher check a confirmation in one fixed order and name the
first check that fails: its shape, its type, the challenge, the full origin, compared
exactly with its port, the RP ID, the user-present and user-verified flags, the
credential, and the signature. The signature counter is never read: a synced passkey
commonly reports zero every time. The dashboard answers a failure 403
`OWNER_CONFIRMATION_INVALID` with the check's name and files nothing; the launcher
drops an item that fails, with a note.

## Certification job

A certify run, `bh cloud launch RUN_ID --kind certify`, runs the evidence battery on
the Droplet in place of an episode: `bh evidence collect`, `certify` and `publish`,
as [the evidence guide](evidence.md#linux) describes them on Linux. It certifies this
checkout's commit with the pushed bundle, under Proton, and brings the certificate
home. The run record keeps the kind, and a record without one reads as `play`. A
certify launch reads no certificate. Apart from that, its own stage and what it
brings home, everything from the launch gate to verified teardown is the same for
both kinds.

**The job first passed live on 2026-12-05.** If a run's `uv sync` cannot reach what it
downloads, `harness` fails with a named reason and the run tears down.

### The battery

A certify run's own stage comes from `cloud/worker/certify.py`. In `battery`, the
worker runs `collect`, `certify` and `publish`, in order, each as a long command
with the heartbeat; see [The worker's stages](#the-workers-stages). Their evidence
is the files they write. A non-zero exit fails the stage with
`bh evidence <command> exit <code>`.

### The evidence

Once the `battery` stage has begun, a worker that finishes or fails packs the
evidence before its final status, into the archive a play run packs its episode
into, and the status carries it as `evidence_archive` in the same way. It holds only
regular files from the unpacked archive, with no link followed:
`private/environment.lock.json`, `private/capability-certificate.json`, each
`private/capability-record-*.json`, and the files under `reports/verification/` and
`data/`. Nothing comes from the runtime directory, the worker's environment file or
the rest of `private/`. A finished battery whose archive cannot be written fails with
`evidence not packed: <code>`, the code read as for an episode. A failed battery
keeps its own reason.

An audited fixture case that fails also leaves an owner-only record of why, at
`data/private_runs/<episode>/failure.json`, and its exception goes on unchanged. The
record names the case and episode, the last observation's ID and phase, the action type
or fixture case under way, the stage that failed (`start`, `validate`, `intent`,
`native_action`, `commit`, `observe`, `fixture_event`, `native_fixture`, `checkpoint`,
`expected` or `terminal`), the exception's class, code and upstream error name, the RPC
method of the request that raised it (`rpc_method`, null when no bridge request raised
it), the code of the exception it was raised while handling (`context_code`), and that
exception's own context code (`inner_context_code`). Each value comes from a fixed list,
reads `UNLISTED` when off it, or is null when there is nothing to record. No message,
exception text, raw state, path, token or time is kept. The record, the terminal and the
game's close are each tried on their own, so a failed write never hides the exception,
and no terminal is promised. A case whose steps all pass but whose terminal fails is
recorded at the `terminal` stage, and its terminal is never tried again: one the journal
took before the store's later work failed stays the only one. The context code narrows a
failure but never names its cause: after a lost reply, a status check answered with an
HTTP error leaves `RPC_TRANSPORT_UNKNOWN` there, while one refused at the socket leaves
`ECONNREFUSED`. The method and the inner code tell the requests apart: a status check
that failed after a lost reply reads `rpc_method=bh_request_status` with the lost reply's
`RPC_TRANSPORT_UNKNOWN` as its inner code, while a readiness poll that failed after an
answered action reads `rpc_method=bh_inspect` with no inner code. A record written before
these fields has none of them.

The controller copies it as [The archive copy](#the-archive-copy) says. The teardown
follows in the same step whatever the outcome: `succeeded` for a finished battery
whose certificate is stored, `certificate_selection_uncertain` for one whose store
returned `selection_uncertain`, `certificate_not_stored` for any other finished
battery, or `worker_failed:battery`. A failed battery's status also says how each of
its game units ended, in `observed.game_units`; see
[The status file](#the-status-file).

### The certificate store

Once a finished battery's archive is copied, the controller reads five of its
members by name, without unpacking it: the lock, the certificate, the
certificate's record, `private/capability-record-<certificate_id>.json`, and the two
runtime audits, `reports/verification/runtime-audit-WHITE.json` and `-GOLD.json`. Each
must be a JSON object of at most 1 MiB. They are stored only when all six checks hold, in this order:

1. The record's bytes are the certificate's: `publish` writes both as canonical JSON
   from one object.
2. The certificate passed, and its platform is `linux`.
3. Its `environment_hash` is the lock's digest.
4. The lock's `bundle_sha256` is the SHA256 of the bundle the controller pushed.
5. Its `native_implementation_hash` is the fingerprint recorded at launch.
6. The certificate's `runtime_audits` binds exactly those two audits by SHA256, and
   both are present with those bytes. Each audit's `environment_hash` is the lock's
   digest, its `launch_profile_hashes` has one hash per declared `fresh_processes`, at
   least two, and every hash is the certificate's well-formed `profile_hash`. Publish
   makes the same check ([the evidence guide](evidence.md#standard-deck-and-stake-coverage)).

Each store makes a new generation: an owner-only directory under
`cloud/certified/<bundle sha256>/generations/`, its name starting with the run's ID.
The record, the lock, the certificate and the two audits go into it exactly as read, each through the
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
generation the pointer doesn't name may be incomplete. A play launch is that reader;
see [The certificate a play run uses](#the-certificate-a-play-run-uses). The run's
`certificate` names how the store went, and any outcome but `stored` or
`selection_uncertain` leaves the selection as it was:

| `certificate` | Meaning |
| --- | --- |
| `stored` | All six checks held, and the pointer names the new generation. |
| `selection_uncertain` | All six checks held and the pointer names the new generation, but the sync of its directory failed after the replace, so a power loss may undo the selection. |
| `record_mismatch` | Check 1 failed: the record is not the certificate. |
| `not_passed_on_linux`, `environment_hash_mismatch`, `bundle_mismatch`, `native_hash_mismatch` | Check 2, 3, 4 or 5 failed. |
| `profile_evidence_mismatch` | Check 6 failed: an audit is missing, not the bound bytes, from another lock, miscounted, or not the certificate's `profile_hash`. |
| `evidence_unreadable` | The archive cannot be read, or the lock, certificate or record is missing, a member is repeated, not a regular file, over 1 MiB or not a JSON object. |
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

## Fixed-seed opening checks

`bh cloud launch RUN_ID --kind check --config CONFIG --seed-file FILE [--slot N]` checks
what a known seed opens with. `CONFIG` names a deck and Gold stake explicitly
(`configs/check/blue-gold.yaml`). The heuristic plays one game from that seed to its first
shop, and the worker writes a receipt: the deck, stake and version, whether the game
reports the seed it was given, the ante 1 blinds and skip tags, the first hand, the
actions taken, and the first shop. The run passes a play run's gates, the provider flag,
the budget and the certificate for the config's deck and stake, and takes one run, no model
and no paid call.
A check run is admitted by the same rule as a play run.

`FILE` is `{"seeds": [...]}`, kept by the operator at mode 0600 outside any repository; a
file others can read, or a slot that is not a string, is refused before anything is
recorded. At admission the controller reads the file once more, at the point it binds the
seed, and writes the seed itself into a run-private file named by a random `seed_ref`, in
`<data-dir>/seed-checks/refs/`, a private root beside the ledger and never inside it. After
that nothing reads the operator's file, so changing or deleting it affects no run already
admitted. The install pushes the bound seed to the worker on stdin, on every attempt, and
the receipt is checked against it. A reference that is missing, unreadable or malformed
ends the run with `seed_ref_unavailable` before anything is pushed, and refuses the
receipt. The record holds the `seed_ref` and the receipt's outcome (`reached_shop`,
`opening_ended_before_shop`, `receipt_refused` or `receipt_missing`); no archive, store,
evidence tail or free text comes home. A check run's status must fit a closed model: its
`observed` holds only the generic progress keys and `check_cleanup`, and any evidence,
archive, seed or other key makes the status malformed (`worker_status_malformed`) and is
never kept. So does the bound seed anywhere in the status's values, as for the receipt, or a
reference that can't be read to check it. The worker deletes the seed, its scratch folder, the game's request ledger, its
saves and the Lovely log whatever the result, and reports each as `deleted`, `absent` or
`failed` in `observed.check_cleanup`.

The controller reads the receipt (at most 64 KiB), checks its exact keys and values and
that it holds no seed, and keeps it at `<data-dir>/seed-checks/receipts/RUN_ID.json`,
mode 0600; a receipt that fails is dropped, and a run succeeds only with one kept. The
receipt is as private as the seed, since a detailed opening can identify one: nothing from
it goes to a ticket, a chat or the repository.

Limits: the agent is the heuristic, the stake is Gold only, and the game stops at the
first shop. The shop is comparable with another game's only when no action that touches
its randomness (a skip, reroll, pack or consumable) came first. The boss may differ, since
Steamodded changes which bosses are eligible. The save folder is inferred from the game's
identity until a live check shows `saves: deleted`. A check is never benchmark evidence.

## Seeded play runs

`bh cloud launch RUN_ID [RUN_ID ...] --seed-file FILE` plays fixed seeds as full games,
with the heuristic or a model agent; the dashboard's launch has no seed option. The run
at position i plays slot i of the file. `FILE` follows the check's rules: `{"seeds":
[...]}`, mode 0600, outside any repository. It is read once, at admission, after the
count and cost checks and before any run record is read: a file with fewer seeds than
runs refuses with `SEED_FILE_TOO_SHORT`, a repeated seed with `SEED_FILE_REPEATS_A_SEED`,
and a file others can read, inside a repository or malformed with its own code. The
seeds are held in memory and passed to the creates; no seed goes into the episode choice,
a record, a hash, a log or an error.

**The private root.** Everything a seeded run leaves on the controller lives under one
owner-only root that the settings name as `seeded_root`, outside the data directory: the
bound seeds and each run's private record, the archive and its partial copies, the
import's working directory and the store. The root is resolved, links included, then
checked: it must be absolute, a directory, owned by the controller's user and mode 0700,
outside any repository, and neither inside the data directory nor around it. Unset, or
failing any check, it refuses seeded launches with `SEEDED_ROOT_UNSAFE`, before any
record is read. Once the checks pass, the root's marker, `.bh-private-root`, is written
and synced before anything else goes in; a marker that can't be written or confirmed
refuses the launch too. Each run's seed is bound to a fresh random `seed_ref` under
`refs/` as its create begins, and its private record under `runs/` names it with its slot.

Keep the whole root out of host backups and syncs, partial files included. **Never
delete the root's marker.** Every reader of stores (`Store`, so review, the dashboard
API, the export commands, publish and the evidence tools, and the honesty report's own
reads) refuses a path at or under a folder holding either marker, links resolved first,
with `PRIVATE_STORE_REFUSED`. A store keeps a marker of its own, `.bh-private-store`,
written before the import commits it, so a store moved out of the root is still refused.
Only an unmarked store under a root whose marker was deleted by hand escapes the rule.
**Never copy or move anything out of the private root by hand:** the markers guard the
root and each store, not files copied out of them, so an episode's folder copied into a
data directory is read like any other.

**The shared ledger.** Each run record now holds `classification`, `ordinary` or
`seeded`. A seeded run's record keeps only that and a typed summary, its outcome, the ante
and round it reached and its actions, beside the usual codes and costs. Its `seed_ref`,
slot, archive size and SHA256, episode and attempt stay in its private record. `bh cloud
status` and the dashboard show a seeded row with no episode field. A record with no
classification, or a seeded one whose private root or record can't be read, copies and
imports nothing (`classification_unavailable`), and nothing falls back to the data
directory.

**The seed reaches the game, and only the game.** The install pushes the bound seed on
stdin on every attempt, as for a check, and starts the worker with `--seeded`. The episode
runs `bh run --seed-file <seed> --slot 0 --boundary-file <file>`. Before the agent sees the
game, `bh run` checks that the engine started exactly that seed; a mismatch exits 80 and
ends the run as `seed_not_applied`, before any model request or decision. The seed never
reaches a model request: the projection drops the engine's random state. A seeded run's
status follows the check's rules: no log tails, no `observed.seed`, and a status holding
the bound seed, or whose seed can't be read to check it, is `worker_status_malformed`.
The archive is the one intended private transfer.

**The boundary.** A seeded game is played at most once. Its boundary is whichever comes
first: the agent's first game action, or for a model run the first request of any kind
its proxy forwards upstream, token counts and reasoning replays included. Each side marks
it durably before crossing it. `bh run` writes the boundary file and syncs it and its
folder before the first action, and every status the worker writes after that carries
`boundary: crossed`; one whose file can't be checked carries it too. The proxy writes
`boundary` into the spend file before its first upstream call. If either write fails,
nothing is played or forwarded: `bh run` exits 81, or the proxy closes admission for good,
and the run ends as `boundary_unwritable`, ahead of the provider error its worker then
reports. Inside a game nothing changes: the episode may still re-send a rate-limited
request.

**One job per game.** A restarted unit runs the game's command again, with the same
arguments, over a game that may still be playing. So a seeded job's first act, once its
arguments parse and before it reads its pins or anything else that can fail, is to write
a start mark beside its game, and only if none is there. A job that finds the mark or the
boundary file already there exits at once and writes nothing, the game's status included:
no reset, drain or cleanup runs, and the report the controller reads stays the first job's.
A game still playing goes on, a finished one is imported as usual, and one whose first job
died stops beating and ends as `heartbeat_lost`, as any lost game does.

**The Soul stop.** A seed is an input, not a study's opt-in: a seeded cloud run plays on
past a Soul offer as any game does unless its launch names the policy, `bh cloud launch
--seed-file <seeds> --soul-check no-soul-v1`. Any other batch with the flag is refused
`SOUL_CHECK_NEEDS_SEEDED_PLAY`, and any other policy `SOUL_CHECK_UNKNOWN`, both before
anything is read or recorded. The run's record keeps the policy, and its worker passes `bh
run --soul-check no-soul-v1 --soul-run-id <run>` only when the record carries it; a start
that lost either flag plays nothing (`configuration_not_applied`). Locally, `bh run
--soul-check no-soul-v1` is the same switch. It reads each private observation's `raw_engine`,
after the seed check and before the observation is stored, any decision is made on it, or
a terminal one is scored. The state decides what is read: in `SHOP` the shop, vouchers,
packs and consumables; in a pack phase the pack and the consumables; in `BLIND_SELECT`,
`SELECTING_HAND`, `ROUND_EVAL`, `NEW_ROUND` and `GAME_OVER` the consumables. A card is The
Soul when its label is `The Soul` or its key is `c_soul`. The game ends as `SOUL_STOP`
(reason `SOUL_OFFERED`) when one is found anywhere, and otherwise as
`SOUL_CHECK_UNREADABLE` when any required area is missing or not an object with a `cards`
array, a card has neither a label nor a key, a pack phase shows an empty pack, or the state
is any other, such as `HAND_PLAYED`, `DRAW_TO_HAND` or `PLAY_TAROT`. Both exit 0 and
neither is a game result or retried. The stop writes `soul-trigger.json` to the episode's
private folder with the store's exclusive, synced write, then syncs the folder: the
observation's index, its state, and the area, card index and matched field, or the
problem. If any part of that fails, the stop keeps its outcome and its reason is
`SOUL_RECEIPT_UNWRITTEN`, so only `SOUL_OFFERED` vouches for the receipt.
Workbench Restore refuses a Soul-stopped episode (`RESTORE_SOUL_STOPPED`).
When the live runner replaces its engine, the same check reads every replay
observation at its original index. Any stop still ends the game. Repeated
reads during verification never increase the count of played observations.

**Coverage.** A fresh checked game writes `soul-policy.json`, its check and policy, to its
private folder before its first observation. Workbench Restore refuses a
checked game cut short (`RESTORE_STUDY_UNSUPPORTED`). If that write or
either sync fails, the game ends there as `INFRASTRUCTURE_FAILURE` with reason
`SOUL_POLICY_UNWRITTEN`, before any checkpoint, decision, provider call or action, so the
attempt is unplayed and has nothing to restore. With a run ID, a game the
check read clean to a valid result, its last observation included, also writes
`soul-coverage.json`. A valid result is one the results count as a valid game: `WIN`,
`GAME_LOSS`, `AGENT_PROTOCOL_FAILURE`, `AGENT_ABORT` or `BUDGET_EXHAUSTED`. The attestation
holds its schema `soul-coverage-v1`, the check, the policy, the run ID, the episode ID and
how many observations it read. Both use the receipt's write. Once the attestation's write
and both syncs return, the game's summary holds `soul_coverage`, the attestation's digest;
a write that fails at any step leaves the game its outcome and no `soul_coverage`, never a
failure to retry, and any file it left stays where it is. Every other game's summary has no
such key. Without a run ID the game is checked but never attested. At homecoming, the
run's facts gain the public marker, `soul_check` with the check, the policy and the count,
only when the attestation equals what was launched: this run's ID and its record's policy,
the imported episode, a game with no parent that ended in a valid result, and the journal's
observation count; and only when the summary's `soul_coverage` is that attestation's digest,
so a matching file whose write didn't complete gives no marker. A record without the policy gets no marker, whatever the store
holds, and a launch whose worker left the check off gets none either. Nothing retries a
seeded run on its own; relaunching an unplayed seed, and a reserve, are the operator's.

Once the run's Droplet is verified gone, the private record judges this attempt.
**Unplayed** only on firm evidence: the start was never sent, or the worker's final status
lacks the mark and, for a model run, the proxy's final spend file for this run lacks it
too. Everything else is **played**: a timeout, a controller restart, a call whose delivery
is uncertain, a status that never became final, a spend file that is missing, unreadable,
not final or another run's. A verdict resting on a spend file not yet final is written
only after a seal, and until then the attempt is pending, read as played. The judgment
describes this attempt. A started game is never sent again. An explicitly
authorized replacement has a separate game record.

**Cleanup.** After packing the archive, on success and on failure, the worker deletes the
seed, the store, the game's request ledger, the saves and the Lovely log with the check's
cleanup, and reports each in `observed.check_cleanup`. The private record says what the
files count as gone on: `worker_report` when the final status arrived and every item is
`deleted` or `absent`, else `destruction_verified`, the verified teardown. Billing is
settled by the verified teardown alone, as for any run; a clean report never settles it,
and a teardown that isn't verified leaves the run `cleanup_unverified`.

**Sizing a batch.** The machine count must fit `max_concurrent_workers`.
For a [benchmark queue](#benchmark-queues) this is the requested worker count.
For an ordinary batch this is the number of games. The seed file must hold a seed
for each requested position. See [Budget](#budget) for the infrastructure check. Keep the setting within the account's
Droplet limit and the model key's rate limits. A game that runs out of provider retries
after its boundary ends, and its seed counts as played.

**Deploying it.** Every process that reads the ledger or spend files moves to the new
release together: the controller, the reconciler, the alert, the dashboard and the
launcher. Switch only when no earlier run is live and every run's copy and import has
finished. The first record the new release writes, a refused or uncertain create's
included, is the rollback cutoff: after it, recover forward, and never strip or restore
over records that may carry unsettled exposure.

## Compatibility

**Recovery rollout and rollback.** Before enabling recovery, verify a real
Linux engine crash and a handoff between isolated worker stores. Update all
ledger readers together while idle. As soon as a game record includes
`replayed` or `replay_failed`, earlier readers reject the ledger because
they reject unknown fields. Recover forward with a compatible build. Never
remove those fields or restore an older ledger over new charges.

A record leaves out each later field while it holds its default, so a record
written before a field existed still reads. A certify run's record adds `kind`,
`harness`, `beats_seen` and `certificate`. A play run's record now adds `harness` and
`certificate_used` at launch, and `beats_seen`, `store_import` and `episode_summary`
as it runs. A play run launched with `--deck` or `--stake` adds `configuration`, under
the same deploy precondition as `classification`. Both kinds' status adds the `harness`, `lock` and job stages, `beats` and
`evidence_archive`. A release from before the certification job rejects all of
these, and one from before the harness episode rejects a play run's new fields and
the `certificate` and `episode` stages. Update every controller, reconciler and
dashboard that shares the ledger before the first play launch.

A worker's status adds the `reset` stage and the game's identity, and its archive's
descriptor the identity too. The controller strips the identity before it keeps a
status, so a run record holds none of it. Any run on this release may keep a status at
the `reset` stage, since the boot keeps every status it reads and a read may land
during the reset, and a release from before it rejects that stage. Update every
controller, reconciler and dashboard that shares the ledger before the first launch
on this release.

Deploy it only while no run is live. A worker from an earlier release writes its status
at `/var/lib/bh-worker/status.json`, which this release never reads: it reads the
game's directory, then `setup.json`, and finds neither, which is no news. The deploy's
restart tears a provisioning run down as `restart_while_provisioning`, as any restart
does. A running run is adopted with its grace started afresh, but no read ever reaches
its status, so it ends `heartbeat_lost` unless its deadline or a cancel comes first, and
its archive is never copied.

Records kept from the scripted driver still load and show: its stages, `actions`,
`outcome`, the game's version, seed and unit, the game's stderr tail, and the
`results_` copy outcomes.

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
a lost response, timeout, a batch's later create cut off at its 30 seconds with
an attempt in flight, dropped connection, malformed reply or 5xx to a controller
crash before the ID was written, may have followed an accepted create. The run is
persisted before the request is sent, so the ledger always knows a create was
attempted. A batch's later create known to have made nothing, never sent or out of
its time with every attempt answered 429, is not ambiguous: its run ends as
`create_not_sent`; see [Batches](#batches).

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

The three reads count separately: one that fails adds nothing, and never cancels
what another returned. Only the run-tag listing can show hidden tags. The provider
matched its rows by our run tag, so a row there with no tags at all keeps the hold
whatever else is found, since it can't be told ours. A token without `tag:read`
shows rows this way. The reconcile pass names such a row under `unverifiable` in that
run's entry. The name lookup and the by-ID reads count a Droplet only when it shows
both tags. Anyone can give a Droplet the run's name, and a read by ID from the action
log can't tell hidden tags from someone else's untagged Droplet, so an untagged row
from either is never touched, held on or named. The run-tag listing and the
owner-tag sweep catch hidden tags.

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
alert for it, and new launches are refused. No sweep clears a watch on its own: not
a 404, not absence from a listing, and not a destroy action in the log. A run that
holds such an ID never settles, so it keeps its reservation and its slot.

`bh cloud clear-unmatched DROPLET_ID --reason TEXT --allow-provider-calls` clears
one watch, on the same evidence teardown trusts for its own deletes. It never
deletes a Droplet. Under the ledger lock, with the reconciler's wait, it checks in
order and refuses at the first failure, with a named code, leaving the watch in
place:

1. The ID is watched.
2. The reason isn't empty.
3. The ID has a completed destroy: a run in the ledger holds the ID with our
   acknowledged DELETE, or the action log shows a completed destroy that names it
   and started no earlier than the watch's `found_at`, less the clock-skew
   allowance. The log read has the same time limit as teardown's lookup.
4. The ID then reads 404 by ID.
5. The ID is then missing from the owner-tag listing, and every row that listing
   returns carries the owner tag, the rule the reconciler's inventory read applies.

A failed or timed-out read refuses. On success the command writes a clearance
record to `cloud/cleared/`, created exclusively, holding the watch's `found_at`,
the time cleared, the evidence of steps 3 to 5 with their times, and the reason. It
then removes the watch and prints the clearance. A crash between the two writes
leaves the hold, and a rerun finishes the job. A cleared ID that is listed again
without a usable run tag is watched again, and it holds launches again.

If the Droplet is still there, delete it by hand after checking what it is, then
clear the watch once the destroy has completed.

### Cases that hold

Two cases now clear on the action log, as described above, and still need the 404
and the listing check that follow:

- A DELETE whose acknowledgment was lost, for example to a crash before it was
  recorded or to a timeout after the provider accepted it, even while the
  Droplet reads back untagged.
- A Droplet deleted outside the controller, which reads 404 with no
  acknowledgment.

An unmatched Droplet clears through `bh cloud clear-unmatched`, described above.
These still hold launches, and the run's reservation where there is one, and each
still needs an evidence-backed recovery path, with no force-clear:

- A create the provider never shows.
- An ID a run released: one that read without both tags before our DELETE. The
  command can clear its watch, and then names the run in its output, but the run's
  own hold stays.

### Alerts

Status derives its alerts, and its exit code, from the durable records that block
launches, through the same function the launch gate uses: each run in
`create_unresolved` or `cleanup_unverified`, each unmatched Droplet, and an
inventory read that did not complete. The run's transition history and the
watch's `found_at` record when each began. A run left live well past its deadline
also raises one, `RUN_OVERDUE`, read from its record, the clock and
`overdue_after_minutes`; see [Overdue runs](#overdue-runs). No separate alert file is
written, so a crash right after a blocker is committed cannot hide it. The phone
alert's `cloud/alerts_sent.json` is only that sender's memory of its last message:
status and the gate never read it. Each alert names its run's Droplets, as the run's
record holds them, in `droplet_ids`. Capacity refusals, from the concurrency limit and
the budget, are not alerts, and status exits 0 for them.

An orphan with no ledger run settles from the provider's `created_at`, or from
when it was found if that time is missing or unparseable.

### Status in the dashboard

The dashboard's Cloud Workers tab shows the same report. `bh cloud status` and
`GET /api/cloud/status` call one function, so the alerts, refusals, budget and
per-run costs cannot disagree. That holds when both read the same data directory and
settings file at the same time: a run can turn overdue between two reads. A report
reads each kind of record once, without a
lock, and every field built from a kind of record comes from that one read. It is
not a snapshot across files: a write that lands while the report is being read can
show in it or only in the next report.
Each run reports `cost_usd`, the launch gate's own
estimate ([Budget](#budget)), next to `reserved_usd`, `settled_usd` and
`results_copy`, which is unset until a copy is tried. A play run also reports
`store_import`, unset until an import is tried, and `episode`, its imported
episode's ID and outcome. Each row is a worker joined with its game: `teardown_reason`
is why the worker ended, and `result` how its game did, which the dashboard shows,
falling back to the teardown reason. While a play run's import is pending, both read
`import_pending`; once it ends, `result` reads its outcome, such as `succeeded`, and
the worker's reason stays. `deadline` is the worker's. Games whose worker record was
never written are listed under `not_admitted`. A model run also reports `model`; see
[Model runs](#model-runs). Each run reports `batch_id`, its batch's first run, or its
own ID for a run launched alone, and each batch's runs are listed together. The
report also carries `read_at`, and `workers`: the live runs, `live`, against
`max_concurrent_workers`, `max`. A ledger path of the wrong type, a directory that
cannot be listed, a run record with no history or a last transition that names
another state, a `torn_down` record with no settled amount, a time without a zone
and a negative or non-finite amount all count as unreadable
(`CLOUD_LEDGER_UNREADABLE`), so
`bh cloud status` fails with an error on a damaged ledger instead of printing an
empty report. It builds no provider client and reads no token. See the
[dashboard](dashboard.md#cloud-workers) for the screen, its read-per-request behavior,
error codes and view-only serving mode.

## Cleanup timer and phone alert

Two user timers keep cleanup going while no controller runs, and tell the owner when
it stops. Each runs its command 10 minutes after its last pass ended:
`bh cloud reconcile` tears down expired runs and orphans after the controller that
launched them is gone, and `bh cloud alert` posts the alerts status shows to the
owner's phone when they change. The repository ships neither unit; the deploy writes
them from [the texts below](#the-units).

### Overdue runs

A run still live in `provisioning`, `running` or `tearing_down` more than
`overdue_after_minutes` (10 to 240, and 30 unless set) past its deadline is overdue.
Status then shows a `RUN_OVERDUE` alert and exits 1, and every launch is refused: the
dashboard's preview, the launcher's plan and the controller's final admission read the
same function. The alert is read from the run's record and the clock, and nothing is
written for it, so it clears once the run is torn down. Its `since` is the deadline
plus the grace, and it reports `minutes_past_deadline`. A run in `create_unresolved` or
`cleanup_unverified` has an alert of its own instead.

An overdue run means that whatever should have ended it has stopped: its controller,
the reconcile timer, or a step still holding the run's lock, which reconcile passes
over. The first reconcile pass that can claim the run ends it with the reason
`deadline`.

All three states count from the run deadline. A provisioning run is ended at its boot
deadline, `boot_timeout_seconds` after its create, but flagged only from its run
deadline: with the shipped settings, four and a half hours after its create.

The grace should cover the reconcile timer's 10 minutes, the cleanup window
(`cleanup_verify_seconds`) and the pass itself; the shipped 30 minutes leave 10 for the
pass. Nothing enforces this, so raise the grace with the window. A finished run whose
Droplet reappears is adopted under its old record, whose deadline has long passed, so
it reads `RUN_OVERDUE` until that teardown ends: the phone may get an alert, then an
all-clear.

### The phone alert

`bh cloud alert --ledger-id ID --cloud-config FILE` builds the report `bh cloud
status` prints and posts at most one message a pass, to the push-notification topic at
`BH_ALERT_URL`, with `BH_ALERT_TOKEN` as a bearer token. It makes no provider call. A
pass:

1. Builds the report. A report that can't be built is a single alert, its code:
   `CLOUD_SETTINGS_UNBOUND` without `--cloud-config`, `CLOUD_SETTINGS_INVALID`,
   `CLOUD_LEDGER_UNREADABLE`, or `CLOUD_STATUS_FAILED`, whose error text is never sent.
   So is a report from any ledger but the one `--ledger-id` names, a moved one or one
   with no identity included, or from one minted for a controller other than the
   settings' `controller_id`: its alerts are replaced by `CONTROLLER_IDENTITY_MISMATCH`.
2. Keys each alert by its code, with the run's ID or the Droplet's when it names one.
3. Compares the keys with `cloud/alerts_sent.json`, the record of the last message the
   service accepted. With no readable record it posts the alerts as they stand, even
   none, so the first pass after a deploy posts one all-clear. It posts the new set
   when the keys differ, an all-clear once there are none, and a reminder when the
   same alerts are still active 24 hours after the last message. Otherwise it prints
   `NOT_DUE`.
4. Posts once, with no retry, and writes the record only after a 2xx answer.

A message's first line counts the alerts, as in `Balatro cloud: 2 alerts`, or reads
`Balatro cloud: all clear.`; a reminder adds `, still active after 24 hours`. Each alert
then gets a line: its code, then its run and the Droplets the run's record holds, or
the Droplet it names, as in `RUN_OVERDUE: run r1, Droplet 123`. Nothing else is sent:
no path, time or settings value. A Droplet ID learned later doesn't change the key, so
it shows on the next reminder, not in a new message. Alerts and reminders post with
`Priority: high`; the all-clear doesn't.

| Exit | Printed | Meaning |
| --- | --- | --- |
| 0 | `SENT` | The service accepted the message, and the record is written. |
| 0 | `NOT_DUE` | Nothing to post. |
| 1 | `ALERT_SEND_FAILED` | No answer: a connection, timeout or transport error. The record is unchanged, so the next pass posts again. |
| 1 | `ALERT_SEND_REJECTED` and the status | Any answer but a 2xx, a redirect included. The record is unchanged. |
| 1 | `SENT` and `ALERT_STATE_UNWRITTEN` | The message went out, but the record couldn't be written. Every pass then posts it again until a write succeeds; the repetition is the signal. |
| 2 | `BH_ALERT_URL_MISSING`, `BH_ALERT_TOKEN_MISSING` | A variable is missing or empty. Nothing is posted. |
| 2 | `BH_ALERT_URL_INVALID` | The URL isn't https with a host, so the token could travel in clear text. |
| 2 | `BH_ALERT_TOKEN_INVALID` | The token isn't printable ASCII without spaces, as a header value must be. |

The output holds only codes, keys and a status, never the URL or the token. The client
follows no redirect, so the token goes to no other host, and reads no proxy or netrc
setting. httpx logs each request's URL at INFO, so while posting the pass raises the
`httpx` and `httpcore` loggers to WARNING. The 20-second timeout applies to each phase
of the post, so one post can take about a minute; the unit's start timeout bounds the
pass.

### The units

In the unit texts:

- `<bh>` is the checkout's absolute `bh` path.
- `<data_dir>`, `<settings>` and `<ledger_id>` are the deployment file's `data_dir`,
  `settings` and `ledger_id`.
- `<cleanup_env>` is an owner-only file holding `DIGITALOCEAN_TOKEN=`, with
  [the cleanup token](#the-cleanup-token).
- `<alert_env>` is an owner-only file holding `BH_ALERT_URL=` and `BH_ALERT_TOKEN=`.

```ini
# bh-cloud-reconcile.service
[Unit]
Description=Tear down expired cloud runs and orphans, then verify

[Service]
Type=oneshot
EnvironmentFile=<cleanup_env>
ExecStart=<bh> cloud reconcile --allow-provider-calls --ledger-id <ledger_id> --data-dir <data_dir> --cloud-config <settings>
TimeoutStartSec=15min
Nice=10
```

```ini
# bh-cloud-reconcile.timer
[Unit]
Description=Reconcile the cloud ledger 10 minutes after each pass

[Timer]
OnBootSec=5min
OnUnitInactiveSec=10min

[Install]
WantedBy=timers.target
```

```ini
# bh-cloud-alert.service
[Unit]
Description=Post the cloud alerts to the phone when they change

[Service]
Type=oneshot
EnvironmentFile=<alert_env>
ExecStart=<bh> cloud alert --ledger-id <ledger_id> --data-dir <data_dir> --cloud-config <settings>
TimeoutStartSec=2min
```

```ini
# bh-cloud-alert.timer
[Unit]
Description=Check the cloud alerts 10 minutes after each pass

[Timer]
OnBootSec=7min
OnUnitInactiveSec=10min

[Install]
WantedBy=timers.target
```

- **The ledger ID.** Pointed at another data directory, a reconcile would read the
  live runs it can't see as orphans and delete their Droplets, every 10 minutes. Given
  `--ledger-id`, it first checks the ledger's identity, and refuses any other ledger,
  a moved one or one with none, or one minted for a controller other than the
  settings' `controller_id`, with `CONTROLLER_IDENTITY_MISMATCH` and exit 2. It then
  has taken no lock, created no directory and built no client. The alert makes the
  same check, and posts that code instead of the alerts.
- **The environment files.** `EnvironmentFile=` has no `-` prefix, so a missing file
  fails the unit rather than running it without its keys.
- **Start timeouts.** A oneshot service has no start timeout by default
  (`man systemd.service`), and a pass that hung would hold its timer for good, so both
  services set one. Each run or orphan a reconcile pass tears down can take the
  cleanup window plus the 60-second action-log lookup, about 11 minutes with the
  shipped settings. With the 30-second wait for the ledger lock, the listings and a
  margin, 15 minutes covers one slot; add about 11 minutes for each further slot.
- **A pass that stops part way** leaves each record as its last durable write left
  it, and the next pass carries on from there.
- **A failed pass re-arms its timer.** In systemd's source, `timer_trigger_notify`
  re-arms the timer when its service goes inactive or failed, and `unit_notify`
  stamps `inactive_enter_timestamp`, which `OnUnitInactiveSec=` counts from, when the
  service enters the failed state. That is read from the source; it hasn't been
  observed on the controller host.
- **Exit 1 is common for reconcile**: `LEDGER_BUSY` while a controller holds the
  lock, an unmatched Droplet, an unverified cleanup. So a failed reconcile unit is not
  the alarm; the phone alert is.
- **Timers.** `timers.target` exists in the user manager (`man systemd.special`). Like
  the launcher, the units run in the account's user manager, so lingering must stay on
  for it.

### The cleanup token

The reconcile unit's `DIGITALOCEAN_TOKEN` is a custom-scoped token that can only read
and delete Droplets and read actions, regions, sizes, images and snapshots. The table
lists every provider call `bh cloud reconcile` makes, with the scope DigitalOcean's
OpenAPI description gives each:

| Call | Used for | Scope |
| --- | --- | --- |
| `GET /v2/droplets?tag_name=`, paged | the inventory by owner tag; the teardown's listing and absence check by run tag; create resolution | `droplet:read` |
| `GET /v2/droplets?name=` | create resolution | `droplet:read` |
| `GET /v2/droplets/{id}` | the tag check before a delete; the absence check; create resolution | `droplet:read` |
| `DELETE /v2/droplets/{id}` | the delete | `droplet:delete` |
| `GET /v2/actions`, paged | create resolution; the action-log evidence; the lookup after settling | `actions:read` |

The token also needs `tag:read`, though no call names it: without it, DigitalOcean
still filters Droplets by tag but returns every one with an empty `tags` array, so
nothing can be shown to carry our tags. A live drill found this. The sweep then
reports `OWNERSHIP_UNVERIFIABLE` rather than a complete, empty inventory.

None of the calls needs a create, update, SSH key, firewall or sizes scope: those
calls belong to the launch's preflight, and building the client and sealing spend
make no call. DigitalOcean's token form makes a token take a scope's required
scopes, though, and for `droplet:delete` those add `regions:read`, `sizes:read`,
`image:read` and `snapshot:read`. So the token holds exactly eight scopes:
`droplet:read`, `droplet:delete`, `actions:read`, `tag:read`, `regions:read`,
`sizes:read`, `image:read` and `snapshot:read`. The four the form adds are read-only,
and no call uses them. None is a create or update scope.

The owner chooses those eight and nothing else, and checks the summary at the bottom
of the form before creating the token, since a token's scopes can't be edited after
it is created. The deploy records the scope names the summary showed, and only the
names.

A missing scope fails closed: the calls it covers fail, and the runs they touch stay
held and alerted. A pass that exits 1 with `"orphan_scan": "LIST_FAILED"` reports a
network, authentication or other provider error the same way, and a missing scope is
only one possible cause, so on `LIST_FAILED` the deploy stops before the drill and
diagnoses the cause separately.

`"orphan_scan": "OWNERSHIP_UNVERIFIABLE"` means the owner-tag listing returned a row
without the owner tag. A token without `tag:read` is the likely cause, not the only
one, so diagnose before replacing anything. Use the service's own credential, and
read-only calls only:

1. Read the owner tag, `GET /v2/tags/{tag}`. A 403 means the token can't read tags:
   replace it with a token that holds the eight scopes above.
2. If that read succeeds, read each ID under `unverifiable` by ID,
   `GET /v2/droplets/{id}`:
   - A 404 means the Droplet is gone; the next pass re-reads.
   - If the owner tag now shows, the listing caught it mid-change; the next pass
     re-reads.
   - If it still shows no owner tag, look in the action log for a destroy of that ID
     in progress. If there is one, the next pass re-reads once the ID reads 404.
3. If there is no such destroy, the cause is unexplained. Stop and report it. Don't
   delete the Droplet or replace anything.

### Deploy checks

Run them in this order, with launches off throughout: the launcher runs without
`--allow-provider-calls`, or not at all, and no one runs `bh cloud launch` with that
flag. Without it the launcher admits a confirmed request but builds no provider client
and creates nothing, and `bh cloud launch` refuses before building one. A launch would
add owned Droplets after check 4, and its own inventory sweep tears down orphans too.

1. **Units in, timers off.** Write the four unit files above to the account's user
   unit directory and run `systemctl --user daemon-reload`, but enable neither timer:
   until check 7, the only reconcile is the one check 5 starts by hand.
2. **The ledger IDs match.** `bh cloud launcher --deployment FILE --check` prints the
   ledger ID. `bh cloud status --data-dir <data_dir> --cloud-config <settings>` shows
   `ledger` with the state `IDENTIFIED` and the same ID. That ID is `<ledger_id>` in
   both units.
3. **The topic is private.** Reading it or publishing to it without the token is
   refused, and publishing with the token is accepted.
4. **No owned Droplet.** Before any reconcile runs, list the provider's Droplets that
   carry the controller's owner tag, read-only, and find none. The tag is `bh-owner:`
   followed by the `controller_id` in `<settings>`, the settings file both units pass;
   the ledger's identity must name the same controller, or the reconcile refuses. List
   them in the provider's console, filtered by that tag, or with the inventory's own
   read, `GET /v2/droplets?tag_name=<owner tag>`, sent with a token that holds read
   scopes only, with no delete, create or update scope; the answer's `meta.total` must
   be 0. A reconcile tears down an owned Droplet whose run tag names no live run before
   it reports it, so if any appear, stop and identify each one before the reconcile
   unit runs or its timer is enabled.
5. **The reconcile dry pass.** With no live worker, `workers.live` at 0 in status,
   start the reconcile service once by hand, as installed, with its cleanup token and
   `--ledger-id`. The deploy records the pass's exit status and the result it printed,
   from the unit's status and journal. It must exit 0 and print
   `"orphan_scan": "COMPLETE"`; without both, stop before the drill. The first implies
   the second: the pass exits 1 unless `orphan_scan` is `COMPLETE`, which it sets only
   after reading the whole owner-tag inventory with its tags shown; otherwise it is
   `LIST_FAILED`, or `OWNERSHIP_UNVERIFIABLE` when the listing returned a row without
   the owner tag.
   The pass is not read-only: it tears down, as an orphan, any Droplet with the owner
   tag and a run tag that names no live run. So it expects `runs`, `orphans` and
   `unmatched` to be empty, and a Droplet in `orphans` is one it tore down outside the
   drill: stop and report it. With nothing to tear down, its only provider call is
   that read, so the token's delete scope is still the drill's to show.
   With no live run and no owned Droplet, it writes the inventory read,
   `cloud/inventory.json`, which status then shows as `inventory`, and no unmatched
   record. Only the spend seal that ends each pass can then write a run record: it
   changes a finished model run's record only when the record doesn't yet hold the
   spend file's final totals, and it finalizes the spend file only when the file isn't
   final yet. A run sealed earlier is left as it is, so on a ledger whose model runs
   were all sealed, the pass writes no run record. Its lock files, `cloud/ledger.lock`
   and `cloud/controller.lock`, are created if missing, and stay empty.
6. **The alert dry pass.** Start the alert service once by hand. With no record yet it
   posts one all-clear. The owner confirms it reached the phone, and the deploy
   records that. The pass takes no lock, and its one write is its record of the
   message, `cloud/alerts_sent.json`: the message's keys and when it was posted,
   written only after the service answers with a 2xx.
7. **The timers.** Only after both dry passes, enable and start both timers with
   `systemctl --user enable --now bh-cloud-reconcile.timer bh-cloud-alert.timer`.
   `systemctl --user list-timers` then shows a next pass for both.

### What they don't cover

- Both timers run on the controller host. While it is down, nothing reconciles and
  nothing alerts.
- The push service may be unreachable. A failed post is tried again on the next pass;
  nothing else reaches the phone.
- A failed reconcile pass alerts only through what it leaves behind. With no live run
  and no blocker, it shows only in the unit's status.
- An alert that starts and clears between two alert passes never reaches the phone.
- The cleanup token can delete any Droplet in the account; only the code limits
  deletion to Droplets that carry both the owner tag and a run tag.

## Budget

Each new launch has its own `infrastructure_budget_usd`, separate from model
spend. A benchmark may set a smaller `infrastructure_cap` in its selection.
Admission reserves `workers × max_worker_hours × hourly_price_usd` for the
whole queue. Unset, `max_worker_hours` is `max_run_hours`. Reusing a worker
adds no new reservation. An explicit continuation includes the earlier
pools' settled costs under the same limit.

Status shows the active launch's balance, or the full limit when idle.
`worst_case_per_run` is the reservation per worker. Each live worker counts
at the larger of its reservation and its elapsed hours at the hourly rate.
Settled workers stay in the ledger and in `historical_settled`. Finished
launches have no effect on a new launch's budget. Deletion delays can
still raise the actual bill above the reservation. Unverified cleanup
continues to block launches.

`max_concurrent_workers`, at least 1 with no fixed upper bound, is the most runs live
at once, and the shipped settings keep 1. It is an admission limit, not what the
provider will create: keep it within the account's Droplet limit and the model key's
rate limits, since every model run's proxy uses the one key. A batch's creates run one
after another and stop before a later run's create could outlast an earlier run's
deadline, so a large batch may stop early; its later runs are refused, never left
unsupervised. The dashboard checks its count against the same setting before it
expands any run ID, and refuses a larger one with `CLOUD_LAUNCH_COUNT_INVALID`.

## Ledger

The ledger holds one JSON file per worker in `cloud/runs/`, one per game in
`cloud/games/` and one per benchmark queue in `cloud/pools/`.
See [Workers and games](#workers-and-games). Each write survives power
loss, not just a process crash: a temporary file in the same directory is written,
flushed and synced, renamed into place, and then the directory is synced. A new
directory is synced into its parent. A crash at any point leaves the previous
version readable. The intent record written before a create holds the run ID,
the original absolute deadline and the spend reservation; a batch has no record of
its own. A controller's step for a run holds only that run's lock,
`cloud/locks/<run_id>.lock`, so one run's network waits hold up neither the ledger
nor another run. Every other write holds `cloud/ledger.lock`: the launch, recovery,
cancel and the reconciler serialize on it. The controller waits up to 30 minutes for
it. The reconciler waits 30 seconds and then exits with `LEDGER_BUSY`. Cancel and
the reconciler keep the ledger lock across their teardowns. A cancel takes the run's
lock first, waiting up to 30 minutes before it exits with `RUN_BUSY`, and only then
the ledger lock, so no writer waits for a run's lock while it holds the ledger lock.
The reconciler and the orphan sweep pass over a run whose lock is held, and leave it
to the step that holds it or a later pass. Lock files are never deleted. A store's
import runs outside these locks, under `cloud/import.lock`, which one import pass at
a time holds and none waits for. Each run's pinned host key is in
`cloud/known_hosts/`, in an owner-only file named after the run. Each run's harness
archive is in `cloud/harness/` and each copied archive in `cloud/results/`,
likewise, though a batch's runs share the harness archive of its first run. Each
play run's imported store is in `cloud/stores/<run_id>/`, and each stored
certificate under `cloud/certified/`. A model run's spend file and its
proxy's socket are in the owner-only `cloud/model/<run_id>/`. The phone alert keeps
the keys and time of its last message in `cloud/alerts_sent.json`; see
[The phone alert](#the-phone-alert).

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
- **Run 2.** It played one unattended scripted game, with the driver that the
  harness episode has since replaced, to a normal game over and copied the results
  back. It then verified teardown: the provider acknowledged the DELETE,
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
- **The harness episode.** A certify run and a play run first passed live on
  2026-12-05, so the certificate's install, `bh run` under the run gate, the Linux
  bridge's game launch, the pack, the copy and the import have run live once.
- **Model runs.** No model run has run live. The launch's checks, the token's
  push, the tunnel, the proxy and its spend file, the fence, the seal and the
  episode's ends are tested offline only, with a fake provider behind the proxy. The Droplet's
  sshd must allow the tunnel's socket forward; only a live run confirms its
  defaults do. If it refuses the forward, the tunnel exits, nothing is dispatched,
  and the run stops at `model_link`.
- **The phone alert.** It is tested offline only, against a fake HTTP transport. The
  deploy's alert dry pass is its first real post.
- **Everything beyond one scripted run.** The reconciler on its own timer, recovery
  after a crash, model-driven play and parallel runs have never run live. The only
  completed live run is one scripted game, with the controller in the foreground.

### Dashboard launches

Launches from the dashboard guard against accidental and unconfirmed launches, not
against anything running as the controller host's shared account.

- **In scope**, and stopped:
  - anyone who reaches the dashboard over the network, including a caller holding
    the dashboard token;
  - any local process that uses the dashboard's API or writes inbox items without
    the owner's passkey;
  - automated or accidental launches: a script, a retry, a stray inbox item, a
    restart or a double tap.

  None of these can start a game, change a confirmed plan's terms, or launch twice on
  one confirmation. The tests show each, with no provider action.
- **Out of scope:** an agent on the controller host that deliberately edits the
  dashboard, the launcher's files or its settings, or that uses root. All agents run
  as the account that owns those files and has passwordless sudo and docker, so no
  file permission on the host can stop them. Such an agent could already launch from
  the command line. Rules and approvals hold that today, not permissions.
- **What that leaves.** An agent that changes the dashboard could show one plan on
  the card and get the phone to sign another. If it changes only the dashboard, the
  launch still can't go beyond the launcher's own presets, `max_concurrent_workers`
  machines, the pinned seed queues, the caps in its settings, one batch at a time
  and one launch per confirmation. Any local process can delete or flood inbox items, and anyone who reaches the dashboard can
  ask for challenges. That can stop a launch, but never start one or change its
  terms. The provider and model keys stay readable by the account, as the command
  line needs today. The dashboard never reads them, as the tests' sentinel sweep
  shows. Removing agents' root is what would close the rest.
- **Spend.** A game's deadline isn't Droplet deletion, and the reservation is an
  estimate that assumes teardown runs. If the launcher and cleanup are both
  unavailable, a Droplet keeps billing until someone reconciles it. The card says
  so under the reservation.

### Other limits

- Xvfb runs in its own unit, outside the game's memory limit.
- Only Droplets are created. The ledger records each resource's kind so firewalls
  and SSH keys can join later.
- All tests use a fake provider or a fake HTTP transport, a fake SSH transport and a
  fake machine for the worker. One test runs a real offline episode on the fake
  game, packs it with the worker's code and imports it with the controller's. The
  two live runs are the only real checks.
