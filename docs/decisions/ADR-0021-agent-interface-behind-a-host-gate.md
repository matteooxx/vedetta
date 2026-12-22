# ADR-0021 — Agents operate Vedetta through a versioned JSON command group behind a gate on the host; the first phase is the read contract

**Date:** 2026-12-15
**Status:** Accepted. **Being built in the repository: the core, the extractions, the read
verbs and the command `vedetta api v1` are built, the gate is not. The read verbs are in
the image deployed 2026-12-20; nothing is installed on the host.**
This record and [`../agent-interface.md`](../agent-interface.md) are the contract of
Phase 1. The gate (code and tests) follows, then the person's measurements and
installation on the host (a measurement on a coherent copy before the installation, the
installation, a latency measurement through the installed gate) and a parity check.
Conditional on the first entry criterion, E1, which is not confirmed (below).
**Operator instruction (2026-12-10):** an API and a command line through which agents can
operate everything - reads, actions on the application, and operations (deploy, rollback,
snapshots, copies, publication of a branch). Reads are free and anything may be tried on a
copy. Whatever changes production or leaves the installation needs a person's
confirmation, enforced by the design and never granted by an agent to itself.

## Context

The command line has ten commands that print text for a person. The interface serves pages
and one machine-readable answer, `/health`. Operating the deploys and first runs of
2026-12-09 and 2026-12-10 took a new throwaway script for each question: how a run went
source by source, the state of the new sources, the timing of `/health`. Each one read the
database read-only or called internal functions. None of them is a contract
(`improvements-backlog.md`, D33).

The interface was designed on 2026-12-10: two plans, an attack on each, an arbitration,
the operator's answers to what was left open, and a final plan. The backlog's D33 records
the outcome. This record states the form chosen, what Phase 1 builds, and what makes a read
unable to write. The contract itself is in [`../agent-interface.md`](../agent-interface.md).

The web interface was the obvious place for agents and was read first. It has no
authentication, and its POST routes act for whoever reaches them: a run
(`vedetta/web/app.py:520-553`), a relabel (`app.py:615-631`), a configuration save
(`app.py:438-497`). When this record was written, every page opened the database
read-write in a context processor (`app.py:197-217`, through `db.connect`,
`db.py:395-404`), and a deploy recreated it (until D36, which stops pages from
creating the database).

## Decision

**A versioned JSON command group, `vedetta api v1 <verb>`, inside the application's image,
reached only through a gate on the host.**

- The **gate** is a standard-library Python program on the host. sshd runs it as the
  forced command of a dedicated account with no password, with one key per agent. The
  account has one sudo rule, for the gate. A caller's name comes from the host's own
  authorized-keys file, never from anything the agent sends.
- Every in-image verb runs in a **short-lived container** from the deployed image, selected
  by image ID, not by tag. The gate builds argument lists and never invokes a shell.
- **Nothing new is reachable** from the internet or from the private network: no listener,
  port or route is added. The web interface is unchanged. There is no schema change.
- **Every call is recorded**, refused calls included. The record is an append-only, chained
  ledger owned by root on the host, outside every container's mounts and outside the
  database. If it cannot be written, every call is refused.
- **Real actions, in later phases, get no second write path.** They run the existing
  person-facing commands, so the run lock is taken exactly where it is today. The one new
  writer will be `api v1 config-save`, because the command line has no save.

### Phase 1: the read contract

Phase 1 turns the throwaway scripts into verbs with a stable answer. It delivers:

- the envelope every answer comes in, with `seq`, the ledger's number for the call;
- a closed list of error codes, each with a `retry` hint, and the exit codes;
- the read verbs inside the image (runs, one run, sources, postings, the outbox and
  digests, the configuration files, the dedupe and backfill reports, the integrity check),
  and three answered by the gate itself (`lock`, `health`, `ledger`);
- the version rules;
- the line between what is in this repository and what belongs to an installation.

There is no read-only SQL verb. The named verbs are the contract. A question they do not
answer shows in the ledger and becomes a verb.

What builds it, in order: `vedetta/api/core.py` with a read-only open, the envelope and the
error mapping; two extractions with no change of behaviour, the digest-state
classification and the outbox state; the read verbs with golden files; the `api`
command wired into `vedetta/cli.py`; the gate's read subset, its shim and an example
manifest (not built yet). Each new test is shown red under a named mutation, then green again.

### What makes a read unable to write production

A database read is a short-lived process in its own container with one database
connection. No read runs in the interface's process, and nothing builds or holds a second
copy of the database. What stops that process from writing production:

1. **The connection.** SQLite opens the file with `mode=ro` and the connection sets
   `PRAGMA query_only`. `db.connect` is never used on the read path, because it creates the
   directory and the file and migrates the schema (`db.py:395-404`). A missing database is
   answered `database_missing` and nothing is created.
2. **The container.** `--network none`, a read-only root file system, every capability
   dropped, the image's unprivileged user, the configuration mounted read-only, and the
   image selected by ID (checked by the gate's tests, once the gate is built).
3. **No plain open of the file.** Nothing on the read path opens the database, its `-wal`
   or its `-shm` other than through SQLite. Closing any descriptor on the file drops every
   SQLite lock the process holds on it (`vedetta/web/health.py`, its module docstring). A
   test built like the existing open-watcher of `tests/test_health.py` enforces it, on
   every platform.

**The mount of the runtime directory is not counted among the guarantees.** A read-only
mount would be a fourth barrier, but it may not work. A writer that closes last removes
`-wal` and `-shm`, so a reader is often the first connection and must create `-shm`. That
is an inference, not a measurement. A measurement on a coherent copy on the
production file system, made before the installation, is expected to rule the read-only
mount out. If it does, the runtime is mounted read-write, and **"a read cannot write
production" rests on `mode=ro`, `PRAGMA query_only` and `--network none`, not on the
mount.** The figures of that measurement go into the changelog.

Reads also pay a measured stall instead of avoiding it. On a coherent copy on the
production file system, the first query of a fresh connection stalled for about 5 s in 4
of 133 opens (changelog, 2026-12-10). Alternating read-only and read-write opens made the
read-write ones stall too, and the interface opens read-write on every page. So reads are
serialised across the host: at most one database read is in flight, whatever the caller.
Each answer carries its `elapsed_ms`, so a stall is visible. Bulk reading belongs on a
copy (Phase 2).

### The repository and the installation

The repository holds the mechanism: `vedetta/api/` inside the image; `ops/vedetta_ops.py`,
the gate, run on the host's Python and not packaged in the image (only `vedetta*` is,
`pyproject.toml:28-29`), following the precedent of `run-vedetta.sh`; `ops/gate-shim` and
`ops/manifest.example.json`; this record and the contract. Examples use invented names and
`.invalid` hosts.

The installation holds the case, outside the repository: the manifest, the keys and the
sudo rules, the installed gate, the ledger, and the network's access rules. The installed
gate is owned by root and is never updated by a deploy. The person reinstalls it by hand
after reviewing a change under `ops/`. The full list is in
[`../agent-interface.md`](../agent-interface.md), section 10.

### Decided for the later phases, not built in Phase 1

- **Phase 2, copies and trials.** A copy is a container in which production is not mounted.
  A networked trial on a copy runs while a separate container holds production's run lock.
  By the operator's decision, against the recommendation made during the design, **networked
  trials are free for any address, within caps, with no exclusion of private addresses.**
  The price, as the design stated it: an agent can make the host fetch addresses it chose,
  the home network included, and a free trial bypasses the rule that enrolling a source is
  a human act. What bounds it is the caps and the record of every call.
- **Phase 3, confirmation and real actions on the application.** An agent proposes, and the
  gate freezes and hashes the exact command. A person confirms it in a terminal on the
  host, through a separate entry point that the agent's account cannot reach. A
  confirmation that cannot start at once runs nothing, then or later.
- **Phase 4, operations,** through the installation's own scripts, under a contract the
  scripts are adapted to. A failed deploy stage is never resumed or rolled back on its own.

**Phases 1 and 2 enforce nothing** against an agent that holds the person's credentials.
They may ship before the agent's separate environment exists (E2). Until then no claim of
enforcement is made, and the ledger is complete only for calls that go through the gate.

## Entry criteria and what is not confirmed

- **E1, persistence on the host.** A forced-command key and a per-account sudo rule must
  survive an upgrade of the host's operating system. E1 was read on 2026-12-10 but **not
  confirmed**. A sudo rule and keys added through the host's account settings are expected
  to survive. Whether the forced-command option on a key is kept is **not established**.
  How E1 is finally verified is open. **If E1 fails, the form of the gate is planned again
  and this record is revised.**
- **E2, the agent's own environment.** It holds no credential of the person, its identity
  on the private network reaches only the host's SSH port, and its only account on the
  host is the gate's. Checked from the agent's side before Phase 3 is deployed.
- **E3, numbers the code does not hold.** Each is a parameter of the installation's
  manifest, fixed by the operator at the phase that uses it. This repository names them
  and gives no value. The Phase 1 parameters are listed in the contract, section 10.
- **E4, the person.** The host account that counts as the person is named in the manifest
  before the first real-action verb is built.

## Options rejected

| Rejected | Why |
| --- | --- |
| Routes in the web interface | It has no authentication and its actions work for whoever reaches it. Every page opens the database read-write. It has no path to the host for operations. A deploy recreates it, so the contract would vanish during the half-finished deploy it should report on. The interface stays as ADR-0016 left it |
| A new HTTP service on the host | A new listener and a new privileged long-running process |
| `docker exec` into the interface's container | It would share the interface's memory and process limits |
| `--json` on each existing command | A separate group lets the person-facing text change freely. Price: two entry points per capability, with the shared logic extracted once (the two extractions listed under Phase 1) |
| A read-only SQL verb | Reads that are no contract were the complaint. If ever wanted, it needs an authorizer, a deadline and a byte cap |
| A projection or a long-held read connection for agents | No second copy of a file of several hundred megabytes. A held reader leaves the WAL in place when a writer closes (changelog, 2026-12-10) |

## Prices

- The gate runs as root, and its grammar is the security boundary. It must be reviewed as
  one.
- Every in-image call starts a container. SSH is the transport, so an agent needs an SSH
  client and a key. The start-up cost is measured through the installed gate, after the installation.
- Reads pay the stall visibly. Serialisation across the host slows agents that read at the
  same time.
- Reads put private data into the agent's context. Reads are free, and nothing is
  redacted.
- A question the verbs do not answer waits for a new verb.
- The ledger and the database are two records. They are correlated through the run
  trigger and the lock owner, which name the agent's action.

## Open

Each of these is decided when the work that depends on it is done, not here:

- how E1 is verified: by an observed upgrade, or from the host system's documentation;
- whether a read that meets another one in flight waits or is refused `busy`, and whether
  the minimum interval between reads also applies across the host;
- whether a ledger whose chain does not verify makes the gate refuse calls (an unwritable
  ledger does, either way);
- whether the gate's read timeout and the cap on an answer's size are code constants or
  manifest parameters;
- whether taking a snapshot needs a confirmation;
- a lock-holder killed near the scheduled start;
- what the gate does when the deploy script has no stage file yet;
- which container options (mounts, network, environment) production's real actions get;
- how the in-image configuration save learns that its target is production;
- which file holds the watchlist preview flags.

Points of the contract that are not fixed yet are listed in
[`../agent-interface.md`](../agent-interface.md), section 12.
