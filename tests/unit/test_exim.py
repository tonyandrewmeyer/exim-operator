# Copyright 2026 Tony Meyer
# See LICENSE file for licensing details.

"""Unit tests for exim.py, the workload-management module.

These exercise the pure and filesystem-touching parts of the module
directly, without going through the charm, and without needing a real
Exim install (nothing here shells out to the `exim` binary).
"""

import base64

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

import exim

# ----------------------------------------------------------------------
# parse_exim_time
# ----------------------------------------------------------------------


@pytest.mark.parametrize(
    ("value", "seconds"),
    [
        ("600", 600),
        ("15m", 900),
        ("1d2h", 93600),
        ("1w", 604800),
        ("4h30m", 16200),
        ("  600  ", 600),
    ],
)
def test_parse_exim_time_valid(value, seconds):
    assert exim.parse_exim_time(value) == seconds


@pytest.mark.parametrize("value", ["", "bogus", "10x", "100y", "d", "-5m", "5m3x"])
def test_parse_exim_time_invalid(value):
    with pytest.raises(exim.EximError):
        exim.parse_exim_time(value)


# ----------------------------------------------------------------------
# render_config
# ----------------------------------------------------------------------


def _minimal_context() -> dict:
    return {
        "primary_hostname": "mail.example.com",
        "local_domains": [],
        "relay_domains": [],
        "relay_nets": [],
        "smarthost": "",
        "smarthost_auth": False,
        "smarthost_auth_file": "/etc/exim4/smarthost.auth",
        "submission_auth": False,
        "submission_passwd_file": "/etc/exim4/submission.passwd",
        "spf_mode": "off",
        "daemon_ports": [25],
        "smtps_enabled": False,
        "message_size_limit": "50M",
        "smtp_accept_max": 100,
        "smtp_accept_max_per_host": 20,
        "dnsbl_domains": [],
        "dkim_enabled": False,
        "dkim_domains": [],
        "dkim_selector": "mail",
        "dkim_dir": "/etc/exim4/dkim",
        "tls_cert_path": "/etc/exim4/tls/server.crt",
        "tls_key_path": "/etc/exim4/tls/server.key",
        "queue_run_interval": "15m",
        "spam_filter_servers": [],
        "av_socket": "",
        "quarantine_host": "",
        "quarantine_port": "",
        "quarantine_protocol": "smtp",
        "quarantine_enabled": False,
        "scan_authenticated": False,
        "spam_tag_threshold_int": 50,
        "spam_reject_threshold_int": 150,
        "delivery_routes": False,
        "delivery_routes_file": "/etc/exim4/delivery.routes",
    }


def _full_context() -> dict:
    context = _minimal_context()
    context.update(
        {
            "local_domains": ["example.com"],
            "relay_domains": ["relay.example.com"],
            "relay_nets": ["10.0.0.0/8", "192.168.1.0/24"],
            "smarthost": "smarthost.example.com::587",
            "smarthost_auth": True,
            "daemon_ports": [25, 587, 465],
            "smtps_enabled": True,
            "dnsbl_domains": ["zen.spamhaus.org"],
            "dkim_enabled": True,
            "dkim_domains": ["example.com", "foo.org"],
            "submission_auth": True,
            "spf_mode": "reject",
        }
    )
    return context


def test_render_config_minimal():
    text = exim.render_config(_minimal_context())

    assert "domainlist local_domains = @ : localhost" in text
    assert "hostlist relay_from_hosts = <; ::1 ; 127.0.0.0/8" in text
    # No extra relay nets appended.
    for line in text.splitlines():
        if line.startswith("hostlist relay_from_hosts"):
            assert line == "hostlist relay_from_hosts = <; ::1 ; 127.0.0.0/8"
    assert "daemon_smtp_ports = 25" in text
    assert "dkim_private_key" not in text
    assert "smarthost_plain:" not in text
    assert "plain_server:" not in text
    assert "spfquery" not in text
    assert "begin authenticators" in text  # section header always present
    # DKIM verification results are always recorded for external mail.
    assert "acl_check_dkim" in text
    assert "Authentication-Results" in text


def test_render_config_full():
    text = exim.render_config(_full_context())

    assert "domainlist local_domains = @ : localhost : example.com" in text
    assert "hostlist relay_from_hosts = <; ::1 ; 127.0.0.0/8 ; 10.0.0.0/8 ; 192.168.1.0/24" in text
    assert "daemon_smtp_ports = 25 : 587 : 465" in text
    assert "tls_on_connect_ports = 465" in text
    assert "dkim_private_key" in text
    assert "dkim_selector = mail" in text
    assert "smarthost_plain:" in text
    assert "smarthost_login:" in text
    assert "hosts_require_auth = *" in text
    assert "route_list = * smarthost.example.com::587" in text
    assert "plain_server:" in text
    assert "login_server:" in text
    assert "auth_advertise_hosts" in text
    assert "spfquery.mail-spf-perl" in text
    assert "SPF: $sender_host_address is not authorized" in text


def test_render_config_spf_log_mode_has_no_reject():
    context = _full_context()
    context["spf_mode"] = "log"
    text = exim.render_config(context)
    assert "spfquery.mail-spf-perl" in text
    assert "SPF: $sender_host_address is not authorized" not in text


def test_render_config_no_filtering_has_no_scan_config():
    text = exim.render_config(_minimal_context())

    assert "spamd_address" not in text
    assert "av_scanner" not in text
    assert "acl_m_scan" not in text
    assert "quarantine" not in text
    assert "delivery_routes:" not in text


def test_render_config_spam_filter():
    context = _full_context()
    context["spam_filter_servers"] = [
        "10.0.0.1 11333 variant=rspamd",
        "10.0.0.2 11333 variant=rspamd",
    ]
    text = exim.render_config(context)

    assert "spamd_address = 10.0.0.1 11333 variant=rspamd : 10.0.0.2 11333 variant=rspamd" in text
    assert "spam          = Debian-exim:true/defer_ok" in text
    assert "add_header    = X-Spam-Score: $spam_score" in text
    assert "add_header    = X-Spam-Flag: YES" in text
    assert "${if >={$spam_score_int}{50}}" in text
    # Default action over the reject threshold is an SMTP-time deny.
    assert "${if >={$spam_score_int}{150}}" in text
    assert "message       = Rejected as spam (score $spam_score)" in text
    assert "acl_m_quarantine" not in text
    # Trusted (relay/authenticated) submissions are not scanned.
    assert "warn    hosts         = +relay_from_hosts\n          set acl_m_scan = no" in text
    assert "warn    authenticated = *\n          set acl_m_scan = no" in text


def test_render_config_scan_authenticated_scans_everything():
    context = _full_context()
    context["spam_filter_servers"] = ["10.0.0.1 11333 variant=rspamd"]
    context["scan_authenticated"] = True
    text = exim.render_config(context)

    assert "set acl_m_scan = yes" in text
    assert "set acl_m_scan = no" not in text


def test_render_config_antivirus():
    context = _full_context()
    context["av_socket"] = "/var/run/clamav/clamd.ctl"
    text = exim.render_config(context)

    assert "av_scanner = clamd:/var/run/clamav/clamd.ctl" in text
    assert "malware       = *" in text
    assert "message       = Malware detected: $malware_name" in text


def test_render_config_quarantine():
    context = _full_context()
    context["spam_filter_servers"] = ["10.0.0.1 11333 variant=rspamd"]
    context["quarantine_host"] = "10.0.0.9"
    context["quarantine_port"] = "2525"
    context["quarantine_protocol"] = "lmtp"
    context["quarantine_enabled"] = True
    text = exim.render_config(context)

    # Over-threshold mail is marked and diverted, not rejected.
    assert "set acl_m_quarantine = yes" in text
    assert "Rejected as spam" not in text
    # Releases from the quarantine host are never re-scanned.
    assert "warn    hosts         = 10.0.0.9\n          set acl_m_scan = no" in text
    # First router diverts marked messages; transport preserves envelope.
    assert text.index("quarantine:") < text.index("dnslookup_relay_to_domains:")
    assert "route_list = * 10.0.0.9" in text
    assert "protocol = lmtp" in text
    assert "port = 2525" in text
    assert "max_rcpt = 1" in text
    assert "X-Quarantine-Rcpt: $local_part@$domain" in text
    assert "X-Quarantine-Score: $acl_m_spam_score" in text


def test_render_config_delivery_routes():
    context = _full_context()
    context["delivery_routes"] = True
    text = exim.render_config(context)

    assert "delivery_routes:" in text
    assert "route_data = ${lookup{$domain}lsearch{/etc/exim4/delivery.routes}}" in text
    # Listed before MX-based relay routing so it takes precedence.
    assert text.index("delivery_routes:") < text.index("dnslookup_relay_to_domains:")


# ----------------------------------------------------------------------
# write_delivery_routes
# ----------------------------------------------------------------------


def test_write_delivery_routes_idempotent(monkeypatch, tmp_path):
    routes_file = tmp_path / "delivery.routes"
    monkeypatch.setattr(exim, "DELIVERY_ROUTES_FILE", routes_file)

    changed = exim.write_delivery_routes(
        {"b.example.com": "mx.b.example.internal", "a.example.com": "10.1.2.3::2525"}
    )

    assert changed is True
    content = routes_file.read_text()
    # Sorted, lsearch "key: value" format.
    assert content.index("a.example.com:") < content.index("b.example.com:")
    assert "a.example.com: 10.1.2.3::2525\n" in content
    assert "b.example.com: mx.b.example.internal\n" in content

    assert (
        exim.write_delivery_routes(
            {"a.example.com": "10.1.2.3::2525", "b.example.com": "mx.b.example.internal"}
        )
        is False
    )

    assert exim.remove_delivery_routes() is True
    assert not routes_file.exists()
    assert exim.remove_delivery_routes() is False


# ----------------------------------------------------------------------
# parse_submission_users
# ----------------------------------------------------------------------


def test_parse_submission_users():
    users = exim.parse_submission_users("app1:secret one\napp2:s:with:colons\n\n")
    assert users == [("app1", "secret one"), ("app2", "s:with:colons")]


@pytest.mark.parametrize("text", ["", "nocolon", ":nopass", "user:", "bad user:pw"])
def test_parse_submission_users_invalid(text):
    with pytest.raises(exim.EximError):
        exim.parse_submission_users(text)


def test_write_submission_users(monkeypatch, tmp_path):
    passwd = tmp_path / "submission.passwd"
    monkeypatch.setattr(exim, "SUBMISSION_PASSWD_FILE", passwd)
    exim.write_submission_users([("app1", "pw1"), ("app2", "pw2")])
    assert passwd.read_text() == "app1: pw1\napp2: pw2\n"
    exim.remove_submission_users()
    assert not passwd.exists()


# ----------------------------------------------------------------------
# write_defaults
# ----------------------------------------------------------------------


def test_write_defaults_idempotent(monkeypatch, tmp_path):
    defaults_file = tmp_path / "exim4"
    monkeypatch.setattr(exim, "DEFAULTS_FILE", defaults_file)

    assert exim.write_defaults("15m") is True
    assert "QUEUEINTERVAL='15m'" in defaults_file.read_text()
    assert exim.write_defaults("15m") is False
    assert exim.write_defaults("30m") is True
    assert "QUEUEINTERVAL='30m'" in defaults_file.read_text()


# ----------------------------------------------------------------------
# ensure_aliases
# ----------------------------------------------------------------------


def test_ensure_aliases_creates_missing_entries(monkeypatch, tmp_path):
    aliases_file = tmp_path / "aliases"
    monkeypatch.setattr(exim, "ALIASES_FILE", aliases_file)

    exim.ensure_aliases()

    content = aliases_file.read_text()
    assert "postmaster: root" in content
    assert "mailer-daemon: postmaster" in content


def test_ensure_aliases_only_adds_missing(monkeypatch, tmp_path):
    aliases_file = tmp_path / "aliases"
    aliases_file.write_text("postmaster: sysadmin@example.com\n")
    monkeypatch.setattr(exim, "ALIASES_FILE", aliases_file)

    exim.ensure_aliases()

    content = aliases_file.read_text()
    assert content.count("postmaster:") == 1
    assert "postmaster: sysadmin@example.com" in content
    assert "mailer-daemon: postmaster" in content


# ----------------------------------------------------------------------
# write_dkim_key / dkim_dns_record
# ----------------------------------------------------------------------


def test_write_dkim_key_rejects_bad_domain(monkeypatch, tmp_path):
    monkeypatch.setattr(exim, "DKIM_DIR", tmp_path)
    with pytest.raises(exim.EximError):
        exim.write_dkim_key("EXAMPLE.COM", "irrelevant")
    with pytest.raises(exim.EximError):
        exim.write_dkim_key("example.com; rm -rf /", "irrelevant")


def test_write_dkim_key_idempotent(monkeypatch, tmp_path):
    monkeypatch.setattr(exim, "DKIM_DIR", tmp_path)
    key_pem = exim.generate_dkim_key(1024)

    assert exim.write_dkim_key("example.com", key_pem) is True
    assert (tmp_path / "example.com.key").read_text() == key_pem
    assert exim.write_dkim_key("example.com", key_pem) is False


def test_dkim_domains_with_keys(monkeypatch, tmp_path):
    monkeypatch.setattr(exim, "DKIM_DIR", tmp_path)
    assert exim.dkim_domains_with_keys() == []

    (tmp_path / "b.example.com.key").write_text("x")
    (tmp_path / "a.example.com.key").write_text("x")

    assert exim.dkim_domains_with_keys() == ["a.example.com", "b.example.com"]


def test_dkim_dns_record(monkeypatch, tmp_path):
    monkeypatch.setattr(exim, "DKIM_DIR", tmp_path)
    key_pem = exim.generate_dkim_key(1024)
    exim.write_dkim_key("example.com", key_pem)

    name, value = exim.dkim_dns_record("example.com", "mail")

    assert name == "mail._domainkey.example.com"
    assert value.startswith("v=DKIM1; k=rsa; p=")
    encoded = value.removeprefix("v=DKIM1; k=rsa; p=")
    der = base64.b64decode(encoded)  # raises if not valid base64
    public_key = serialization.load_der_public_key(der)
    # It should round-trip to the same key that was written.
    private_key = serialization.load_pem_private_key(key_pem.encode(), password=None)
    assert isinstance(public_key, rsa.RSAPublicKey)
    assert isinstance(private_key, rsa.RSAPrivateKey)
    assert public_key.public_numbers() == private_key.public_key().public_numbers()


# ----------------------------------------------------------------------
# write_smarthost_auth
# ----------------------------------------------------------------------


def test_write_smarthost_auth_success(monkeypatch, tmp_path):
    auth_file = tmp_path / "smarthost.auth"
    monkeypatch.setattr(exim, "SMARTHOST_AUTH_FILE", auth_file)

    exim.write_smarthost_auth("relay-user", "s3cret")

    content = auth_file.read_text()
    assert "user: relay-user" in content
    assert "pass: s3cret" in content


def test_write_smarthost_auth_rejects_bad_username(monkeypatch, tmp_path):
    auth_file = tmp_path / "smarthost.auth"
    monkeypatch.setattr(exim, "SMARTHOST_AUTH_FILE", auth_file)

    with pytest.raises(exim.EximError):
        exim.write_smarthost_auth("user:name", "password")
    with pytest.raises(exim.EximError):
        exim.write_smarthost_auth("user\nname", "password")


def test_write_smarthost_auth_rejects_bad_password(monkeypatch, tmp_path):
    auth_file = tmp_path / "smarthost.auth"
    monkeypatch.setattr(exim, "SMARTHOST_AUTH_FILE", auth_file)

    with pytest.raises(exim.EximError):
        exim.write_smarthost_auth("user", "bad\npassword")


# ----------------------------------------------------------------------
# message ID validation (via freeze_message; validation happens before
# any subprocess is invoked, so no mocking of _run is needed here)
# ----------------------------------------------------------------------


def test_freeze_message_rejects_bad_message_id():
    with pytest.raises(exim.EximError):
        exim.freeze_message("foo; rm -rf /")


def test_freeze_message_rejects_short_message_id():
    with pytest.raises(exim.EximError):
        exim.freeze_message("short")
