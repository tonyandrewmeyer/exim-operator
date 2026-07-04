# Exim charm

[![CI](https://github.com/tonymeyer/exim-operator/actions/workflows/ci.yaml/badge.svg)](https://github.com/tonymeyer/exim-operator/actions/workflows/ci.yaml)
[![License](https://img.shields.io/badge/license-Apache%202.0-blue.svg)](LICENSE)

A [Juju](https://juju.is/) machine charm that deploys and operates
[Exim](https://www.exim.org/), a mature, highly configurable mail transfer
agent (MTA), on Ubuntu. It handles both inbound mail (MX / local delivery /
inbound relay for your domains) and outbound mail (direct delivery or via an
authenticated smarthost), with TLS enabled out of the box and day-2
operations — queue management, DKIM signing, paniclog monitoring, and
observability — built in.

## Quick start

Pack and deploy the charm (it is not yet published on Charmhub, so build it
from source):

```shell
charmcraft pack
juju deploy ./exim_amd64.charm exim
```

Give it a hostname and a domain to accept mail for:

```shell
juju config exim primary-hostname=mail.example.com local-domains=example.com
```

The charm opens port 25 (and 587/465 if you enable them). On clouds where
Juju manages firewall rules or security groups, run `juju expose exim` to
allow inbound SMTP; on providers without instance firewalling (such as
local LXD) the unit address is reachable directly. Check progress with:

```shell
juju status
```

The unit goes to `active` once Exim is installed, configured, and running.

## Usage recipes

### Inbound MX for a domain

Accept and locally deliver mail for a domain:

```shell
juju config exim local-domains=example.com
```

In DNS, point the domain's MX record at this unit's `primary-hostname`, and
make sure the hostname has a matching PTR (reverse DNS) record — many
remote MTAs reject or greylist mail from hosts that fail forward-confirmed
reverse DNS.

### Outbound relay for an internal fleet

Let a set of internal networks relay outbound mail through this unit
(direct delivery via MX lookups, no smarthost):

```shell
juju config exim relay-nets=10.0.0.0/8,192.168.1.0/24
juju config exim enable-submission-port=true
```

`enable-submission-port` additionally listens on port 587 (STARTTLS
required); only hosts in `relay-nets` may relay, and this charm does not
offer SMTP AUTH on submission, so keep `relay-nets` scoped to trusted
networks.

### Send via an upstream smarthost with credentials

Route outgoing mail through an authenticated smarthost instead of
delivering directly:

```shell
juju add-secret smarthost username=myuser password=mypassword
juju grant-secret smarthost exim
juju config exim smarthost=smtp.example.com::587 \
    smarthost-credentials=<secret-id-from-add-secret>
```

### DKIM signing

Generate a signing key for a domain, publish the DNS record, then enable
signing:

```shell
juju run exim/leader generate-dkim-key domain=example.com
# publish the returned TXT record in DNS, then:
juju config exim dkim-domains=example.com
```

Fetch the DNS records for all configured DKIM keys at any time with:

```shell
juju run exim/leader get-dkim-dns-records
```

### TLS certificates

By default each unit generates a self-signed certificate. Integrate with a
`tls-certificates` provider (for example
[`lego`](https://charmhub.io/lego) for a public ACME cert, or
[`self-signed-certificates`](https://charmhub.io/self-signed-certificates)
for testing) to get a proper certificate instead:

```shell
juju integrate exim:certificates lego
```

### Observability

Ship metrics, logs, dashboards and alert rules to the
[Canonical Observability Stack](https://charmhub.io/topics/canonical-observability-stack)
via `grafana-agent`:

```shell
juju deploy grafana-agent
juju integrate exim:cos-agent grafana-agent
juju integrate grafana-agent:grafana-cloud-config <cos-integration>
```

### Other apps sending mail through this unit

Charms that need to send mail can relate over the `smtp` interface (the
same interface used by `smtp-integrator`-compatible charms) to receive
this unit's host, port, and transport-security details automatically:

```shell
juju integrate exim myapp
```

## Day-2 operations

All operational tasks are exposed as Juju actions:

| Action | Description | Example |
| --- | --- | --- |
| `queue-summary` | Summarise the queue by domain (`exiqsumm`): counts, volume, oldest/newest, frozen count. | `juju run exim/0 queue-summary` |
| `queue-list` | List queued messages with ID, age, size and sender. | `juju run exim/0 queue-list frozen-only=true` |
| `flush-queue` | Start a queue run now, optionally forcing retries or targeting one message. | `juju run exim/0 flush-queue force=true` |
| `freeze-message` | Freeze a queued message so no further delivery is attempted. | `juju run exim/0 freeze-message message-id=1mE2ab-000123-Cd` |
| `thaw-message` | Thaw a frozen message so delivery resumes. | `juju run exim/0 thaw-message message-id=1mE2ab-000123-Cd` |
| `remove-message` | Discard a queued message without delivery or bounce. **Destructive and irreversible.** | `juju run exim/0 remove-message message-id=1mE2ab-000123-Cd` |
| `test-routing` | Show how Exim would route an address (`exim -bt`), without sending mail. | `juju run exim/0 test-routing address=user@example.com` |
| `check-config` | Validate the running configuration (`exim -bV`). | `juju run exim/0 check-config` |
| `mail-stats` | Traffic report from the main log (`eximstats`): volume, deliveries, top senders/recipients, rejections. | `juju run exim/0 mail-stats` |
| `check-paniclog` | Report the contents of Exim's paniclog; a non-empty paniclog means Exim hit a serious internal problem. | `juju run exim/0 check-paniclog clear=true` |
| `generate-dkim-key` | Generate a DKIM keypair for a domain and return the DNS TXT record. Leader-only. | `juju run exim/leader generate-dkim-key domain=example.com` |
| `get-dkim-dns-records` | Return the DNS TXT records for all configured DKIM keys. | `juju run exim/leader get-dkim-dns-records` |

`remove-message` cannot be undone — prefer `freeze-message` if you are
unsure. `check-paniclog clear=true` acknowledges the paniclog by
truncating it after reporting its contents.

## Status reporting

Unit status reflects both configuration and runtime health:

- `maintenance` while Exim is being installed.
- `blocked` with an actionable message if the configuration is invalid,
  if Exim rejects the rendered configuration, or if the service is not
  running.
- `active` once running, with informational notes appended: the current
  queue length, a warning if a domain in `dkim-domains` has no signing key
  yet (run `generate-dkim-key`), and a warning if the paniclog is
  non-empty (run `check-paniclog`).

## Scaling

Each unit is an independent, fully functioning MTA — there is no
leader-only mail path (DKIM key *generation* is leader-only, but keys are
distributed to every unit over a peer relation). Scale out with:

```shell
juju add-unit exim -n 2
```

- **Inbound HA**: add multiple units and publish multiple MX records (or a
  round-robin/geo DNS setup) pointing at each unit's address.
- **Outbound capacity**: any unit with `relay-nets` configured can accept
  and relay mail from your fleet.
- Every unit generates its own TLS certificate (self-signed, or via the
  `certificates` relation) and receives DKIM private keys automatically —
  no manual per-unit setup is required.

## Security notes

- **`relay-nets`**: keep this as tight as possible. An overly broad value
  turns this unit into an open relay that spammers will find and abuse.
- **Credentials**: smarthost credentials are stored in a Juju user secret
  (`smarthost-credentials`), never in plain charm config.
- **TLS**: submission (587) requires STARTTLS, and smarthost
  authentication should only ever be sent over TLS — this is enforced by
  Exim's configuration as rendered by the charm.

## Project links

- [Contributing](CONTRIBUTING.md)
- [Security](SECURITY.md)
- [License](LICENSE) (Apache-2.0)
