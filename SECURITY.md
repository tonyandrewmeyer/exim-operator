# Security policy

## Supported versions

This is a single-branch project; only the code on `main` is supported.
Security fixes are released as new charm revisions built from `main`.

## Reporting a vulnerability

Please report security issues privately using
[GitHub's private vulnerability reporting](https://github.com/tonymeyer/exim-operator/security/advisories/new)
for this repository (under the "Security" tab, "Report a vulnerability").
Do not open a public issue for a suspected vulnerability.

Please include:

- A description of the issue and its potential impact.
- Steps to reproduce, including relevant `charm config`, Juju version, and
  `juju status`/`juju debug-log` output where possible.
- Any suggested fix or mitigation, if you have one.

We aim to acknowledge reports within a few days.

## In scope

This charm configures Exim as an internet-facing MTA. In addition to
conventional vulnerabilities (e.g. code execution, privilege escalation,
credential handling bugs), we consider the following in scope and welcome
reports:

- Configuration or defaults that could cause the charm to produce an open
  relay (for example, a `relay-nets` value that is broader than what the
  operator configured, or mail being relayed for networks/hosts outside
  `relay-nets`).
- Ways that Juju secrets (`smarthost-credentials`, `submission-credentials`,
  DKIM private keys) could be exposed to unintended parties.
- TLS misconfiguration that would allow credentials or mail content to be
  sent in the clear when TLS was expected.

Operator misconfiguration of `relay-nets` after deliberately setting a
broad value is not itself a charm vulnerability, but if you believe the
charm's defaults, validation, or documentation make an accidental open
relay too easy, please tell us.
