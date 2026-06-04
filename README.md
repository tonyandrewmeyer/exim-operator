> [!WARNING]
> ## Recommendation: archive this repository
>
> This charm was a 2023 learning exercise (as noted in the original
> description below) and has not been maintained since. After a review
> against current charm best practice, the recommendation is to
> **archive this repository and start fresh** rather than try to
> modernise it in place. A summary of the reasoning follows so a
> reviewer can sanity-check the call before pulling the lever.
>
> ### Why archiving is the better call
>
> The charm has problems that go beyond stale tooling. Modernisation
> would mean rewriting the architecture, the workload integration, and
> the tests at the same time — at which point starting from
> `charmcraft init --profile=kubernetes` and a fresh design is the
> cheaper and cleaner path.
>
> **Architectural / correctness problems:**
>
> - **Install model is wrong for a K8s charm.** `_on_install` runs
>   `subprocess.call("/usr/bin/apt update")` against the *charm*
>   container to install `libmysqlclient21`, but a) the workload runs
>   in a separate sidecar container and is the layer that actually
>   needs the library, and b) `subprocess.call` with a single string
>   and no `shell=True` is a no-op. The `import MySQLdb` statements
>   inside methods exist specifically because of this broken model.
> - **DKIM workflow is half-built.**
>   `_generate_dkim_certificate` produces a private key, decodes the
>   PEM, and throws it away. `_store_dkim_key` exists but is never
>   called. The `get-dkim-keys` action queries a `dkim` table that
>   never receives an insert, so it can only ever return an empty
>   result. The TODOs in the code (`# XXX To-do: adjust the Exim
>   configuration to actually use this.`) flag this as known
>   incomplete.
> - **The database relation is not actually used to configure
>   Exim.** `_on_config_changed` reads `src/resources/exim.config`
>   verbatim and pushes it to the container. The MySQL relation data
>   is fetched (and logged in plaintext, including the password) but
>   never feeds into the rendered configuration.
> - **`prime:` path is wrong.** `charmcraft.yaml` lists
>   `src/exim.config` but the file lives at
>   `src/resources/exim.config`, so the config resource is not packed
>   in the charm.
> - **Unit tests do not match the code.** Tests call
>   `harness.handle_exec("exim", ["/usr/sbin/exim"], ...)` but the
>   code calls `["/usr/sbin/exim", "-bV"]`. The Pebble layer test
>   asserts `command: "/usr/sbin/exim -bd -q 30m"` but the code uses
>   `"/usr/sbin/exim -bdf"` plus a separate `cron` service. The
>   `test_configuration_change` test expects a Debian-style
>   `dc_localdelivery=...` configuration the code never generates.
>   These have been broken since the config-writing logic was
>   rewritten and never reconciled.
> - **`force-queue` action sets results twice.** On the `ExecError`
>   path it logs a failure and calls `event.set_results(...)`, then
>   falls through and unconditionally calls `event.set_results(...)`
>   again with the success message.
> - **Database password is logged.**
>   `_on_config_changed` runs `logger.info("Database bits: %s",
>   self._fetch_mysql_relation_data())`, with an `XXX` comment
>   acknowledging that this is wrong.
> - **`metrics-endpoint` is declared but inert.** The metadata
>   provides a `prometheus_scrape` interface, but Exim does not
>   expose `/metrics`. The `# XXX This assumes a /metrics endpoint,
>   which Exim obviously does not have` comment confirms this was
>   never resolved.
>
> **Tooling and structure are uniformly off current practice:**
>
> - Separate `metadata.yaml`, `config.yaml`, and `actions.yaml`
>   rather than a unified `charmcraft.yaml`.
> - `bases:` block with `ubuntu 22.04` instead of `base:` /
>   `platforms:` with `ubuntu@24.04`.
> - `assumes: juju >= 3.1` instead of `>= 3.6`.
> - `ops ~= 2.6` rather than `ops ~= 3.7`, so the modern patterns
>   (`load_config`, `load_params`, `collect_unit_status`,
>   `ops_tracing`) are not in play.
> - `requirements.txt` / `requirements-dev.txt` instead of a
>   `pyproject.toml` with `dependency-groups` and a committed
>   `uv.lock`.
> - Black + Ruff instead of Ruff-only formatting.
> - `loki_k8s.v0.LogProxyConsumer` rather than the `v1`
>   `LogForwarder`.
> - Unit tests use `ops.testing.Harness`; integration tests use
>   `pytest-operator`. Current practice is `testing.Context` /
>   `testing.State` and Jubilant + `pytest-jubilant`.
> - `actions.yaml` is missing `additionalProperties: false` /
>   `required:`.
> - No `collect_unit_status` handler — status is set imperatively
>   throughout, including in `_update_layer_and_restart` which sets
>   `ActiveStatus()` regardless of whether the database relation is
>   present.
> - No CI workflows, no pre-commit, no Dependabot, no Zizmor, no
>   `SECURITY.md`, no `CHANGELOG.md`, no tracing relation, no
>   `grafana_dashboard` content.
> - Native `mysqlclient` dependency with a bespoke `parts:` build
>   recipe rather than the pure-Python `pymysql`, despite the
>   `charmcraft.yaml` comment acknowledging this would be better.
>
> The author's own `TODO.md` lists the metrics submission, the
> dovecot/roundcube delivery side, DKIM key handling, and several
> other items as outstanding. The README states up front that the
> charm "is not (yet?) intended for real-world use."
>
> ### What "starting fresh" would look like
>
> A new repository following current best practice would:
>
> - Scaffold with `charmcraft init --profile=kubernetes` (or
>   `--profile=machine`, if the goal is a machine charm — Exim is a
>   reasonable fit for either, and the choice should be made up
>   front).
> - Use a unified `charmcraft.yaml` on `ubuntu@24.04` with
>   `assumes: [juju >= 3.6, k8s-api]`, a `uv` part, and `charm-libs`
>   entries pulled with `charmcraft fetch-libs`.
> - Drive configuration with `@dataclass` config / action classes
>   loaded via `self.load_config(...)` and `event.load_params(...)`.
> - Move workload interaction (Pebble layer, Exim config rendering,
>   DKIM key lifecycle, DB schema bootstrap) into a separate
>   `src/workload.py` module.
> - Replace `mysqlclient` with `pymysql` (or talk to the database
>   through a thin module that does not depend on a native build).
> - Treat the database relation data as a *source of truth* for
>   handled domains and DKIM keys — render the Exim config from it
>   rather than from a static file — and use Juju secrets where
>   `data_platform_libs` exposes them.
> - Adopt the `collect_unit_status` pattern instead of inline status
>   updates, and use Ops's typed events.
> - Replace `Harness` tests with `testing.Context` / `testing.State`
>   state-transition tests, and replace `pytest-operator` with
>   Jubilant + `pytest-jubilant` (pinning `jubilant>=1.8,<2` and
>   `pytest-jubilant>=2,<3` in a `dependency-groups.integration`
>   block).
> - Add CI workflows for lint / unit / integration plus Zizmor and
>   Dependabot, a `pre-commit` configuration that mirrors `tox -e
>   lint`, an `ops-tracing` `tracing` relation, `LogForwarder` for
>   Loki, real Grafana dashboard JSON under
>   `src/grafana_dashboards/`, and a `SECURITY.md`, `CHANGELOG.md`,
>   and `TUTORIAL.md`.
> - Replace the declared-but-inert `metrics-endpoint` with either a
>   real sidecar Prometheus exporter for Exim or a documented
>   decision to drop the relation.
>
> Almost no source file in the current repository would survive that
> rewrite intact, which is the main reason for recommending archive
> rather than an incremental modernisation PR.
>
> ### Not done by this PR
>
> - This PR does **not** archive the repository, change settings,
>   delete any source files, or alter the licence. It only updates
>   the README to surface the recommendation.
> - The original README content is preserved below for context.
> - The decision to actually archive (or to override and modernise
>   in place anyway) is left to a human reviewer.

---

<!--
Avoid using this README file for information that is maintained or published elsewhere, e.g.:

* metadata.yaml > published on Charmhub
* documentation > published on (or linked to from) Charmhub
* detailed contribution guide > documentation or CONTRIBUTING.md

Use links instead.
-->

# exim-operator

**This is being used as an exercise for learning how to write a charm and is not (yet?) intended for real-world use.**

Charmhub package name: exim-operator

More information: https://charmhub.io/exim-operator

An opinationed install of the [Exim](https://exim.org) mail transfer agent, for handling both incoming (delivery) and outgoing (submission) SMTP traffic.

## Other resources

<!-- If your charm is documented somewhere else other than Charmhub, provide a link separately. -->

- [Read more](https://github.com/tonyandrewmeyer/exim-operator)

- [Contributing](CONTRIBUTING.md) <!-- or link to other contribution documentation -->

- See the [Juju SDK documentation](https://juju.is/docs/sdk) for more information about developing and improving charms.
