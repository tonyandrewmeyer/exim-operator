# Contributing

Thanks for considering a contribution to the Exim charm.

## Development setup

You will need:

- [Juju](https://juju.is/) 3.6+
- [LXD](https://canonical.com/lxd), initialised (`lxd init --auto`) and, for
  integration tests, bootstrapped as a Juju controller
  (`juju bootstrap localhost lxd`)
- [`charmcraft`](https://documentation.ubuntu.com/charmcraft/) (`sudo snap
  install charmcraft --classic`)
- [`uv`](https://docs.astral.sh/uv/) — this project's `tox` environments use
  the `uv-venv-lock-runner`, so `tox-uv` is required alongside `tox`

If you don't want to install `tox`/`tox-uv` globally, prefix commands with
`uvx --with tox-uv`, for example `uvx --with tox-uv tox run -e unit`. This
is also what CI uses, so it's a good way to reproduce CI locally without
installing anything into your environment.

## Running checks locally

```shell
tox run -e format        # apply formatting (ruff format, ruff check --fix)
tox run -e lint           # style checks + static typing (ruff, codespell, pyright)
tox run -e unit           # unit tests (coverage + pytest)
tox run -e integration    # integration tests (needs a bootstrapped LXD controller)
tox                       # runs format, lint, unit
```

Or, without installing `tox` yourself:

```shell
uvx --with tox-uv tox run -e lint
uvx --with tox-uv tox run -e unit
```

Integration tests deploy the charm to a real Juju model, so they need a
bootstrapped controller:

```shell
juju bootstrap localhost lxd
tox run -e integration
```

The integration suite does not pack the charm for you: it uses the
`.charm` files in the project directory. `charmcraft pack` builds one
artefact per base; pick which one to test with `CHARM_BASE` (default
`ubuntu@24.04`), or name a file explicitly with `CHARM_PATH`:

```shell
charmcraft pack
tox run -e integration                                          # ubuntu@24.04
CHARM_BASE=ubuntu@26.04 tox run -e integration                  # ubuntu@26.04
CHARM_PATH=./exim_ubuntu@24.04-amd64.charm tox run -e integration
```

## Packing and deploying locally

```shell
charmcraft pack
juju deploy ./exim_ubuntu@24.04-amd64.charm exim
```

To iterate quickly on a deployed unit, `charmcraft pack` again and
`juju refresh --path ./exim_ubuntu@24.04-amd64.charm exim`.

## Pull request guidelines

- Keep PRs small and focused on a single change; it's easier to review and
  to bisect if something regresses.
- Add or update tests for any behaviour change (unit tests at minimum;
  integration tests for anything that touches relations, actions, or
  reconciliation end-to-end).
- Make sure `tox run -e lint` and `tox run -e unit` pass before opening
  the PR — CI runs both.
- Write commit subjects and PR titles that describe the change concisely,
  e.g. `fix: correct dkim selector validation` or
  `add: expose message-size-limit config option`.
- Update `README.md` and/or `charmcraft.yaml` descriptions when you add or
  change config options, actions, or relations.

## Getting help / discussing changes

For bugs and feature proposals, please open a
[GitHub issue](https://github.com/tonymeyer/exim-operator/issues). For
anything else, see the contact details in `charmcraft.yaml` or reach out
to the maintainer, Tony Meyer (tony.meyer@gmail.com).
