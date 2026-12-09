# Working in this repository

Vedetta is a self-hosted monitor for employers' own job boards: once a day it reads the
careers listings of the employers you choose, works out what is new, labels each posting
and sends one email. The repository is public; the data it works on is not.

## Read these first

- [`docs/sources-runbook.md`](docs/sources-runbook.md): adding a source, reading a digest
  line, repairing a source that broke.
- [`docs/adding-an-adapter.md`](docs/adding-an-adapter.md): a new platform, and the adapter
  contract.
- [`docs/decisions/`](docs/decisions/): why things are as they are. ADR-0013 says what may
  not be written here; ADR-0020 is the boundary between adapters and the runner.
- [`docs/changelog.md`](docs/changelog.md): newest entry at the bottom.

## Standing rules

- Never try anything against production: trials run on a copy of the data, with `--stdout`.
- Captures and copies of the database hold real employers' data and stay outside the
  repository.
- No employer name, measured address, host or port, posting title or advert path in any
  committed file or commit message: describe, do not name (ADR-0013). Examples use invented
  names and `.invalid` hosts.
- A key already recorded must stay byte-identical (runbook section 4).
- A change is proven by tests, each shown to fail under a mutation, and by replay.
- Whoever wrote a change does not approve it.
- History is never rewritten: undo with a revert, resolve a conflict with a merge,
  never a rebase.
- A human commits, pushes, merges, builds images and deploys: do none of these unless the
  operator says so each time.

## Running the suite

`pip install -e ".[ui,dev]"`, then `pytest -q` from the repository root (what the CI runs,
`.github/workflows/tests.yml`). The suite reaches no network. The package may be installed
editable from another checkout: when a result looks wrong, print `vedetta.__file__` and
check it is this one.
