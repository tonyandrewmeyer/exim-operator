# Copyright 2026 Tony Meyer
# See LICENSE file for licensing details.
#
# The integration tests use the Jubilant library. See https://documentation.ubuntu.com/jubilant/
#
# These tests deploy the packed charm on a machine controller (LXD) and
# exercise real SMTP behaviour from the test runner: banner, STARTTLS,
# local delivery, relay refusal, and the day-2 actions against a real
# queued message.

import email.utils
import logging
import pathlib
import re
import smtplib
import ssl
import time

import jubilant
import pytest

logger = logging.getLogger(__name__)

HOSTNAME = "mail.test.example"
LOCAL_DOMAIN = "test.example"
APP = "exim"


@pytest.fixture(scope="module")
def unit_ip(juju: jubilant.Juju) -> str:
    status = juju.status()
    return status.apps[APP].units[f"{APP}/0"].public_address


def _wait_active(juju: jubilant.Juju, timeout: int = 600):
    juju.wait(lambda status: jubilant.all_active(status, APP), timeout=timeout)


def test_deploy(charm: pathlib.Path, juju: jubilant.Juju):
    """Deploy the charm and wait for it to settle into active."""
    juju.deploy(
        charm.resolve(),
        app=APP,
        config={"primary-hostname": HOSTNAME, "local-domains": LOCAL_DOMAIN},
    )
    _wait_active(juju, timeout=900)
    status = juju.status()
    assert status.apps[APP].units[f"{APP}/0"].workload_status.current == "active"


def test_workload_version_is_set(juju: jubilant.Juju):
    """The unit reports the installed Exim version."""
    version = juju.status().apps[APP].version
    assert version.startswith("4.")


def test_banner_and_starttls_advertised(unit_ip: str):
    """Port 25 answers with our hostname and offers STARTTLS."""
    with smtplib.SMTP(unit_ip, 25, timeout=30) as smtp:
        code, ehlo = smtp.ehlo("integration.test")
        assert code == 250
        assert smtp.has_extn("starttls")
        assert HOSTNAME.encode() in ehlo


def test_starttls_handshake(unit_ip: str):
    """The self-signed certificate completes a TLS handshake."""
    context = ssl.create_default_context()
    context.check_hostname = False
    context.verify_mode = ssl.CERT_NONE
    with smtplib.SMTP(unit_ip, 25, timeout=30) as smtp:
        smtp.ehlo("integration.test")
        code, _ = smtp.starttls(context=context)
        assert code == 220
        code, _ = smtp.ehlo("integration.test")
        assert code == 250


def test_inbound_delivery_to_postmaster(juju: jubilant.Juju, unit_ip: str):
    """A message to postmaster@local-domain is accepted and delivered."""
    msg_id = email.utils.make_msgid(domain="integration.test")
    body = (
        f"From: <postmaster@{LOCAL_DOMAIN}>\r\n"
        f"To: <postmaster@{LOCAL_DOMAIN}>\r\n"
        f"Subject: integration test\r\nMessage-ID: {msg_id}\r\n\r\n"
        "Hello from the integration tests.\r\n"
    )
    with smtplib.SMTP(unit_ip, 25, timeout=30) as smtp:
        smtp.sendmail(f"postmaster@{LOCAL_DOMAIN}", [f"postmaster@{LOCAL_DOMAIN}"], body)
    # Delivery is asynchronous; poll the mailbox (postmaster -> root ->
    # mail4root router -> /var/mail/mail, the Debian convention).
    # juju exec (rather than juju ssh) works without SSH keys on the
    # model, which Juju 4 no longer sets up automatically.
    deadline = time.time() + 120
    while time.time() < deadline:
        task = juju.exec("grep -c 'integration test' /var/mail/mail || true", unit=f"{APP}/0")
        if task.stdout.strip() and int(task.stdout.strip()) > 0:
            return
        time.sleep(5)
    mainlog = juju.exec("tail -50 /var/log/exim4/mainlog", unit=f"{APP}/0").stdout
    pytest.fail(f"message never delivered to /var/mail/mail; mainlog tail:\n{mainlog}")


def test_relay_denied_for_unknown_client(unit_ip: str):
    """We are not in relay-nets, so relaying to a remote domain is refused."""
    with smtplib.SMTP(unit_ip, 25, timeout=30) as smtp:
        smtp.ehlo("integration.test")
        with pytest.raises(smtplib.SMTPRecipientsRefused) as excinfo:
            smtp.sendmail(
                f"postmaster@{LOCAL_DOMAIN}",
                ["someone@relay-target.example.com"],
                "Subject: should not relay\r\n\r\nnope\r\n",
            )
        code, message = excinfo.value.recipients["someone@relay-target.example.com"]
        assert code == 550
        assert b"relay not permitted" in message


def test_check_config_action(juju: jubilant.Juju):
    task = juju.run(f"{APP}/0", "check-config")
    assert "Exim version" in task.results["output"]


def test_test_routing_action(juju: jubilant.Juju):
    task = juju.run(f"{APP}/0", "test-routing", {"address": f"postmaster@{LOCAL_DOMAIN}"})
    # postmaster is aliased to root, which is a local user.
    assert "root" in task.results["output"]


def test_paniclog_is_empty(juju: jubilant.Juju):
    task = juju.run(f"{APP}/0", "check-paniclog")
    assert "empty" in task.results["output"]


def test_queue_lifecycle_actions(juju: jubilant.Juju):
    """Create a really-frozen message, then inspect/thaw/freeze/remove it."""
    # Mail from the null sender to an unknown local user: the delivery
    # attempt fails and the bounce cannot go to <>, so Exim freezes the
    # message immediately. Deterministic, unlike a deferring remote.
    juju.exec(
        "echo 'queue test' | exim4 -f '' nosuchuser-integration-test@test.example || true",
        unit=f"{APP}/0",
    )

    msgid = None
    deadline = time.time() + 60
    while time.time() < deadline and msgid is None:
        frozen = juju.run(f"{APP}/0", "queue-list", {"frozen-only": True}).results["output"]
        match = re.search(r"\b([A-Za-z0-9]{6,10}-[A-Za-z0-9]{6,11}-[A-Za-z0-9]{2,4})\b", frozen)
        if match:
            msgid = match.group(1)
        else:
            time.sleep(5)
    assert msgid, "no frozen message appeared in the queue"

    summary = juju.run(f"{APP}/0", "queue-summary").results["output"]
    assert LOCAL_DOMAIN in summary

    juju.run(f"{APP}/0", "thaw-message", {"message-id": msgid})
    frozen = juju.run(f"{APP}/0", "queue-list", {"frozen-only": True}).results["output"]
    assert msgid not in frozen

    juju.run(f"{APP}/0", "freeze-message", {"message-id": msgid})
    frozen = juju.run(f"{APP}/0", "queue-list", {"frozen-only": True}).results["output"]
    assert msgid in frozen

    juju.run(f"{APP}/0", "remove-message", {"message-id": msgid})
    remaining = juju.run(f"{APP}/0", "queue-list").results["output"]
    assert msgid not in remaining


def test_dkim_key_generation(juju: jubilant.Juju):
    """Generate a DKIM key and check the DNS record round-trips."""
    # jubilant's run() can't address "<app>/leader"; unit 0 is the leader
    # in this single-unit deployment.
    task = juju.run(f"{APP}/0", "generate-dkim-key", {"domain": LOCAL_DOMAIN})
    assert task.results["dns-record-name"] == f"mail._domainkey.{LOCAL_DOMAIN}"
    assert task.results["dns-record-value"].startswith("v=DKIM1; k=rsa; p=")

    records = juju.run(f"{APP}/0", "get-dkim-dns-records").results
    assert any("v=DKIM1" in str(v) for v in records.values())

    # Enabling signing for the domain keeps the charm active.
    juju.config(APP, {"dkim-domains": LOCAL_DOMAIN})
    _wait_active(juju)


def test_submission_port(juju: jubilant.Juju, unit_ip: str):
    """Port 587 opens when enabled and refuses RCPT before STARTTLS."""
    juju.config(APP, {"enable-submission-port": "true"})
    _wait_active(juju)
    deadline = time.time() + 60
    last_error = None
    while time.time() < deadline:
        try:
            smtp = smtplib.SMTP(unit_ip, 587, timeout=15)
            break
        except OSError as e:  # noqa: PERF203 - retry loop
            last_error = e
            time.sleep(3)
    else:
        pytest.fail(f"port 587 never opened: {last_error}")
    with smtp:
        smtp.ehlo("integration.test")
        code, message = smtp.docmd("MAIL", f"FROM:<postmaster@{LOCAL_DOMAIN}>")
        assert code == 250
        code, message = smtp.docmd("RCPT", "TO:<someone@relay-target.example.com>")
        assert code in (550, 554), f"expected policy refusal before TLS, got {code} {message}"
        assert b"STARTTLS" in message or b"relay" in message


def test_submission_auth(juju: jubilant.Juju, unit_ip: str):
    """AUTH is TLS-gated; authenticated clients may relay."""
    secret_uri = juju.cli("add-secret", "submission-users", "users=app1:integration-pw").strip()
    juju.cli("grant-secret", "submission-users", APP)
    juju.config(APP, {"submission-credentials": secret_uri})
    _wait_active(juju)

    context = ssl.create_default_context()
    context.check_hostname = False
    context.verify_mode = ssl.CERT_NONE

    plain_auth = tls_auth = False
    deadline = time.time() + 60
    while time.time() < deadline:
        with smtplib.SMTP(unit_ip, 587, timeout=15) as smtp:
            smtp.ehlo("integration.test")
            plain_auth = smtp.has_extn("auth")
            smtp.starttls(context=context)
            smtp.ehlo("integration.test")
            tls_auth = smtp.has_extn("auth")
            if tls_auth:
                break
        time.sleep(5)
    assert not plain_auth, "AUTH must not be advertised before TLS"
    assert tls_auth, "AUTH was never advertised after STARTTLS"

    # Wrong password is refused.
    with smtplib.SMTP(unit_ip, 587, timeout=15) as smtp:
        smtp.ehlo("integration.test")
        smtp.starttls(context=context)
        smtp.ehlo("integration.test")
        with pytest.raises(smtplib.SMTPAuthenticationError):
            smtp.login("app1", "wrong-password")

    # Correct credentials allow relaying (RCPT accepted; RSET before DATA
    # so nothing is actually queued).
    with smtplib.SMTP(unit_ip, 587, timeout=15) as smtp:
        smtp.ehlo("integration.test")
        smtp.starttls(context=context)
        smtp.ehlo("integration.test")
        smtp.login("app1", "integration-pw")
        code, _ = smtp.docmd("MAIL", "FROM:<app1@apps.internal>")
        assert code == 250
        code, message = smtp.docmd("RCPT", "TO:<someone@relay-target.example.com>")
        assert code == 250, f"authenticated relay refused: {code} {message}"
        smtp.rset()


def test_delivery_routes_routing(juju: jubilant.Juju):
    """delivery-routes sends a relay domain to its configured host.

    Routing is inspected with test-routing (exim -bt) so no mail needs
    to flow; the route target is an IP literal so no DNS is involved.
    """
    juju.config(
        APP,
        {
            "relay-domains": "routed.example",
            "delivery-routes": "routed.example 192.0.2.25",
        },
    )
    _wait_active(juju)
    try:
        task = juju.run(f"{APP}/0", "test-routing", {"address": "user@routed.example"})
        output = task.results["output"]
        assert "192.0.2.25" in output
        assert "delivery_routes" in output
    finally:
        juju.config(APP, {"relay-domains": "", "delivery-routes": ""})
        _wait_active(juju)
