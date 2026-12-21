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

The sitemap adapter's fetch path is tested against a fake careers site,
`tests/fakesite.py`, through the `site` fixture of `tests/conftest.py`
(`tests/test_sitemap_fetch.py`; the harness's own tests are `tests/test_fakesite.py`).
The same conftest blocks the network for the whole session: from `pytest_configure`
on, `socket.getaddrinfo`, `socket.socket.connect` and `connect_ex` fail the caller,
so a test or fixture that would go out fails instead of passing on an "unreachable"
it expected (the limits are listed in `_block_network`). The one exemption is a test
marked `@pytest.mark.loopback`, whose own call may reach numeric `127.0.0.1` and
nothing else, for a real server it starts there itself. The mutants that prove those
tests can fail are in `tests/mutations/sitemap_fetch.toml`; run them with
`python tools/mutation-check.py` (works on a temporary copy, prints one verdict per
mutant and `ALL MUTANTS KILLED` when every one is caught). Its baseline includes the
check that every mutant's anchor still matches the code, which the plain suite does
not run: after editing a line a mutant names, update the table.
