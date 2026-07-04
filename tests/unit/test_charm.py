# Copyright 2026 Tony Meyer
# See LICENSE file for licensing details.
#
# To learn more about testing, see https://documentation.ubuntu.com/ops/latest/explanation/testing/

"""Unit tests for charm.py, using the modern ops.testing (Context/State) API.

Every test in this module goes through ops.CharmBase's collect-status
machinery, which the charm hooks into (see EximCharm._on_collect_status).
That handler calls a number of exim.* functions unconditionally, so the
`exim_mocks` fixture below stubs out the whole "workload" surface of
exim.py with sensible defaults for every test; individual tests override
whichever mock they care about.
"""

import json
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from ops import testing

import exim
from charm import DKIM_PEER_KEY, PEER_RELATION, EximCharm

# A real RSA key, generated once, used wherever a test needs
# exim.generate_dkim_key() to return something that dkim_dns_record() (run
# for real, against a tmp DKIM_DIR) can actually parse.
_DKIM_TEST_KEY_PEM = (
    rsa.generate_private_key(public_exponent=65537, key_size=1024)
    .private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.TraditionalOpenSSL,
        serialization.NoEncryption(),
    )
    .decode()
)

# Grabbed before any test monkeypatches exim.write_dkim_key / dkim_dns_record,
# so that the generate-dkim-key test can restore the real implementations.
_REAL_WRITE_DKIM_KEY = exim.write_dkim_key
_REAL_DKIM_DNS_RECORD = exim.dkim_dns_record

VALID_HOSTNAME = "mail.example.com"


def base_config(**overrides) -> dict:
    """Build a minimal, valid charm config; override individual keys per test."""
    config = {"primary-hostname": VALID_HOSTNAME}
    config.update(overrides)
    return config


@pytest.fixture
def mocks(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    """Stub every exim.py function the charm calls, with benign defaults."""
    ns = SimpleNamespace(
        get_version=MagicMock(return_value="4.97"),
        install=MagicMock(),
        install_exporter=MagicMock(),
        is_running=MagicMock(return_value=True),
        restart=MagicMock(),
        stop=MagicMock(),
        apply_config=MagicMock(return_value=False),
        render_config=MagicMock(return_value="RENDERED-CONFIG-TEXT"),
        validate_config=MagicMock(return_value=None),
        write_defaults=MagicMock(return_value=False),
        write_smarthost_auth=MagicMock(),
        remove_smarthost_auth=MagicMock(),
        write_submission_users=MagicMock(),
        remove_submission_users=MagicMock(),
        write_delivery_routes=MagicMock(return_value=False),
        remove_delivery_routes=MagicMock(return_value=False),
        ensure_self_signed_tls=MagicMock(return_value=False),
        write_tls=MagicMock(return_value=False),
        queue_length=MagicMock(return_value=0),
        read_paniclog=MagicMock(return_value=""),
        clear_paniclog=MagicMock(),
        dkim_domains_with_keys=MagicMock(return_value=[]),
        write_dkim_key=MagicMock(return_value=False),
        generate_dkim_key=MagicMock(return_value=_DKIM_TEST_KEY_PEM),
        dkim_dns_record=MagicMock(return_value=("selector._domainkey.example.com", "v=fake")),
        queue_summary=MagicMock(return_value="queue summary"),
        queue_list=MagicMock(return_value="queue list"),
        flush_queue=MagicMock(return_value="flushed"),
        freeze_message=MagicMock(return_value="frozen"),
        thaw_message=MagicMock(return_value="thawed"),
        remove_message=MagicMock(return_value="removed"),
        test_routing=MagicMock(return_value="routed"),
        check_config=MagicMock(return_value="config ok"),
        mail_stats=MagicMock(return_value="stats"),
    )
    for name, mock in vars(ns).items():
        monkeypatch.setattr(exim, name, mock)
    return ns


# ----------------------------------------------------------------------
# install
# ----------------------------------------------------------------------


def test_install_calls_install_and_exporter(mocks):
    ctx = testing.Context(EximCharm)
    state = testing.State(config=base_config())

    state_out = ctx.run(ctx.on.install(), state)

    assert mocks.install.called
    assert mocks.install_exporter.called
    assert state_out.unit_status == testing.ActiveStatus("queue: 0")


# ----------------------------------------------------------------------
# config-changed happy path
# ----------------------------------------------------------------------


def test_config_changed_applies_rendered_config_and_restarts(mocks):
    mocks.apply_config.return_value = True
    ctx = testing.Context(EximCharm)
    state = testing.State(config=base_config())

    ctx.run(ctx.on.config_changed(), state)

    # render_config is also called by collect-status (to validate the live
    # config), so just check apply_config got what render_config produced.
    mocks.apply_config.assert_called_once_with(mocks.render_config.return_value)
    assert mocks.restart.called


def test_config_changed_no_restart_when_unchanged_and_running(mocks):
    mocks.apply_config.return_value = False
    mocks.is_running.return_value = True
    ctx = testing.Context(EximCharm)
    state = testing.State(config=base_config())

    ctx.run(ctx.on.config_changed(), state)

    assert not mocks.restart.called


def test_reconcile_restarts_if_service_not_running_even_when_unchanged(mocks):
    mocks.apply_config.return_value = False
    mocks.is_running.return_value = False
    ctx = testing.Context(EximCharm)
    state = testing.State(config=base_config())

    ctx.run(ctx.on.config_changed(), state)

    assert mocks.restart.called


# ----------------------------------------------------------------------
# BlockedStatus for invalid configuration
# ----------------------------------------------------------------------


def test_blocked_on_bad_relay_nets(mocks):
    ctx = testing.Context(EximCharm)
    state = testing.State(config=base_config(**{"relay-nets": "not-a-network"}))

    state_out = ctx.run(ctx.on.config_changed(), state)

    assert isinstance(state_out.unit_status, testing.BlockedStatus)
    assert "relay-nets" in state_out.unit_status.message


def test_blocked_on_bad_smarthost_format(mocks):
    ctx = testing.Context(EximCharm)
    state = testing.State(config=base_config(**{"smarthost": "not valid host!!"}))

    state_out = ctx.run(ctx.on.config_changed(), state)

    assert isinstance(state_out.unit_status, testing.BlockedStatus)
    assert "smarthost" in state_out.unit_status.message


def test_blocked_when_credentials_set_but_smarthost_empty(mocks):
    ctx = testing.Context(EximCharm)
    state = testing.State(
        config=base_config(**{"smarthost": "", "smarthost-credentials": f"secret:{'a' * 20}"})
    )

    state_out = ctx.run(ctx.on.config_changed(), state)

    assert isinstance(state_out.unit_status, testing.BlockedStatus)
    assert "smarthost-credentials" in state_out.unit_status.message


def test_blocked_on_bad_queue_run_interval(mocks):
    ctx = testing.Context(EximCharm)
    state = testing.State(config=base_config(**{"queue-run-interval": "not-a-time"}))

    state_out = ctx.run(ctx.on.config_changed(), state)

    assert isinstance(state_out.unit_status, testing.BlockedStatus)
    assert "queue-run-interval" in state_out.unit_status.message


# ----------------------------------------------------------------------
# ActiveStatus message content
# ----------------------------------------------------------------------


def test_active_status_reports_queue_length(mocks):
    mocks.queue_length.return_value = 7
    ctx = testing.Context(EximCharm)
    state = testing.State(config=base_config())

    state_out = ctx.run(ctx.on.update_status(), state)

    assert isinstance(state_out.unit_status, testing.ActiveStatus)
    assert "queue: 7" in state_out.unit_status.message


def test_active_status_warns_about_missing_dkim_key(mocks):
    mocks.dkim_domains_with_keys.return_value = []
    ctx = testing.Context(EximCharm)
    state = testing.State(config=base_config(**{"dkim-domains": "example.com"}))

    state_out = ctx.run(ctx.on.update_status(), state)

    assert isinstance(state_out.unit_status, testing.ActiveStatus)
    assert "no DKIM key for example.com" in state_out.unit_status.message


def test_active_status_warns_about_nonempty_paniclog(mocks):
    mocks.read_paniclog.return_value = "2026-07-04 12:00:00 panic: something broke\n"
    ctx = testing.Context(EximCharm)
    state = testing.State(config=base_config())

    state_out = ctx.run(ctx.on.update_status(), state)

    assert isinstance(state_out.unit_status, testing.ActiveStatus)
    assert "paniclog is non-empty" in state_out.unit_status.message


def test_blocked_when_service_not_running(mocks):
    mocks.is_running.return_value = False
    ctx = testing.Context(EximCharm)
    state = testing.State(config=base_config())

    state_out = ctx.run(ctx.on.update_status(), state)

    assert isinstance(state_out.unit_status, testing.BlockedStatus)
    assert "not running" in state_out.unit_status.message


# ----------------------------------------------------------------------
# opened ports
# ----------------------------------------------------------------------


def test_default_ports_is_25_only(mocks):
    ctx = testing.Context(EximCharm)
    state = testing.State(config=base_config())

    state_out = ctx.run(ctx.on.config_changed(), state)

    assert set(state_out.opened_ports) == {testing.TCPPort(25)}


def test_submission_and_smtps_ports_when_enabled(mocks):
    ctx = testing.Context(EximCharm)
    state = testing.State(
        config=base_config(**{"enable-submission-port": True, "enable-smtps-port": True})
    )

    state_out = ctx.run(ctx.on.config_changed(), state)

    assert set(state_out.opened_ports) == {
        testing.TCPPort(25),
        testing.TCPPort(587),
        testing.TCPPort(465),
    }


# ----------------------------------------------------------------------
# smtp relation
# ----------------------------------------------------------------------


def test_smtp_relation_data_published_when_leader(mocks):
    relation = testing.Relation(endpoint="smtp")
    ctx = testing.Context(EximCharm)
    state = testing.State(config=base_config(), leader=True, relations={relation})

    state_out = ctx.run(ctx.on.config_changed(), state)

    out_relation = state_out.get_relation(relation.id)
    data = out_relation.local_app_data
    assert data["port"] == "25"
    assert data["auth_type"] == "none"
    assert data["transport_security"] == "starttls"
    assert data["domain"] == VALID_HOSTNAME
    assert data["host"]  # some ingress address string


def test_smtp_relation_data_not_published_when_not_leader(mocks):
    relation = testing.Relation(endpoint="smtp")
    ctx = testing.Context(EximCharm)
    state = testing.State(config=base_config(), leader=False, relations={relation})

    state_out = ctx.run(ctx.on.config_changed(), state)

    out_relation = state_out.get_relation(relation.id)
    assert dict(out_relation.local_app_data) == {}


# ----------------------------------------------------------------------
# actions
# ----------------------------------------------------------------------


def test_queue_summary_action_success(mocks):
    ctx = testing.Context(EximCharm)
    state = testing.State(config=base_config())

    ctx.run(ctx.on.action("queue-summary"), state)

    assert ctx.action_results == {"output": "queue summary"}


def test_queue_summary_action_failure(mocks):
    mocks.queue_summary.side_effect = exim.EximError("boom")
    ctx = testing.Context(EximCharm)
    state = testing.State(config=base_config())

    with pytest.raises(testing.ActionFailed) as excinfo:
        ctx.run(ctx.on.action("queue-summary"), state)
    assert "boom" in excinfo.value.message


def test_queue_list_action_passes_params(mocks):
    ctx = testing.Context(EximCharm)
    state = testing.State(config=base_config())

    ctx.run(
        ctx.on.action("queue-list", params={"frozen-only": True, "older-than": "1d"}),
        state,
    )

    mocks.queue_list.assert_called_once_with(frozen_only=True, older_than="1d")
    assert ctx.action_results == {"output": "queue list"}


def test_flush_queue_action_force(mocks):
    ctx = testing.Context(EximCharm)
    state = testing.State(config=base_config())

    ctx.run(
        ctx.on.action("flush-queue", params={"force": True, "message-id": "1abc23-def456-78"}),
        state,
    )

    mocks.flush_queue.assert_called_once_with(force=True, message_id="1abc23-def456-78")


def test_freeze_message_action(mocks):
    ctx = testing.Context(EximCharm)
    state = testing.State(config=base_config())

    ctx.run(ctx.on.action("freeze-message", params={"message-id": "1abc23-def456-78"}), state)

    mocks.freeze_message.assert_called_once_with(message_id="1abc23-def456-78")
    assert ctx.action_results == {"output": "frozen"}


def test_thaw_message_action(mocks):
    ctx = testing.Context(EximCharm)
    state = testing.State(config=base_config())

    ctx.run(ctx.on.action("thaw-message", params={"message-id": "1abc23-def456-78"}), state)

    mocks.thaw_message.assert_called_once_with(message_id="1abc23-def456-78")
    assert ctx.action_results == {"output": "thawed"}


def test_remove_message_action(mocks):
    ctx = testing.Context(EximCharm)
    state = testing.State(config=base_config())

    ctx.run(ctx.on.action("remove-message", params={"message-id": "1abc23-def456-78"}), state)

    mocks.remove_message.assert_called_once_with(message_id="1abc23-def456-78")
    assert ctx.action_results == {"output": "removed"}


def test_test_routing_action(mocks):
    ctx = testing.Context(EximCharm)
    state = testing.State(config=base_config())

    ctx.run(ctx.on.action("test-routing", params={"address": "user@example.com"}), state)

    mocks.test_routing.assert_called_once_with(address="user@example.com")
    assert ctx.action_results == {"output": "routed"}


def test_check_config_action(mocks):
    ctx = testing.Context(EximCharm)
    state = testing.State(config=base_config())

    ctx.run(ctx.on.action("check-config"), state)

    assert ctx.action_results == {"output": "config ok"}


def test_mail_stats_action(mocks):
    ctx = testing.Context(EximCharm)
    state = testing.State(config=base_config())

    ctx.run(ctx.on.action("mail-stats"), state)

    assert ctx.action_results == {"output": "stats"}


def test_check_paniclog_action_empty(mocks):
    mocks.read_paniclog.return_value = ""
    ctx = testing.Context(EximCharm)
    state = testing.State(config=base_config())

    ctx.run(ctx.on.action("check-paniclog", params={"clear": False}), state)

    assert ctx.action_results == {"output": "The paniclog is empty. All is well."}
    assert not mocks.clear_paniclog.called


def test_check_paniclog_action_clear(mocks):
    mocks.read_paniclog.return_value = "panic: oh no\n"
    ctx = testing.Context(EximCharm)
    state = testing.State(config=base_config())

    ctx.run(ctx.on.action("check-paniclog", params={"clear": True}), state)

    assert ctx.action_results == {"output": "panic: oh no\n"}
    assert mocks.clear_paniclog.called


# ----------------------------------------------------------------------
# generate-dkim-key
# ----------------------------------------------------------------------


def test_generate_dkim_key_fails_on_non_leader(mocks):
    ctx = testing.Context(EximCharm)
    state = testing.State(
        config=base_config(),
        leader=False,
        relations={testing.PeerRelation(endpoint=PEER_RELATION)},
    )

    with pytest.raises(testing.ActionFailed) as excinfo:
        ctx.run(ctx.on.action("generate-dkim-key", params={"domain": "example.com"}), state)
    assert "leader" in excinfo.value.message


def test_generate_dkim_key_fails_without_force_when_key_exists(mocks):
    peer = testing.PeerRelation(
        endpoint=PEER_RELATION,
        local_app_data={DKIM_PEER_KEY: json.dumps({"example.com": "secret:existing123"})},
    )
    ctx = testing.Context(EximCharm)
    state = testing.State(config=base_config(), leader=True, relations={peer})

    with pytest.raises(testing.ActionFailed) as excinfo:
        ctx.run(
            ctx.on.action(
                "generate-dkim-key",
                params={"domain": "example.com", "force": False, "bits": 2048},
            ),
            state,
        )
    assert "already exists" in excinfo.value.message


def test_generate_dkim_key_success(monkeypatch: pytest.MonkeyPatch, mocks, tmp_path):
    # For this test, let write_dkim_key and dkim_dns_record run for real
    # against a tmp DKIM_DIR, so we exercise the real DNS-record-building
    # logic rather than just checking that it was called.
    monkeypatch.setattr(exim, "write_dkim_key", _REAL_WRITE_DKIM_KEY)
    monkeypatch.setattr(exim, "dkim_dns_record", _REAL_DKIM_DNS_RECORD)
    monkeypatch.setattr(exim, "DKIM_DIR", tmp_path)

    peer = testing.PeerRelation(endpoint=PEER_RELATION)
    ctx = testing.Context(EximCharm)
    state = testing.State(config=base_config(), leader=True, relations={peer})

    state_out = ctx.run(
        ctx.on.action(
            "generate-dkim-key", params={"domain": "example.com", "force": False, "bits": 2048}
        ),
        state,
    )

    assert ctx.action_results is not None
    assert ctx.action_results["domain"] == "example.com"
    assert ctx.action_results["dns-record-name"] == "mail._domainkey.example.com"
    assert ctx.action_results["dns-record-value"].startswith("v=DKIM1; k=rsa; p=")

    # The key was written to disk (by the real write_dkim_key).
    assert (tmp_path / "example.com.key").read_text() == _DKIM_TEST_KEY_PEM

    # A new secret was created holding the private key.
    new_secrets = [s for s in state_out.secrets if s.owner == "app"]
    assert len(new_secrets) == 1
    assert new_secrets[0].tracked_content == {"private-key": _DKIM_TEST_KEY_PEM}

    # The peer app databag was updated to point at that secret.
    out_peer = state_out.get_relation(peer.id)
    secret_ids = json.loads(out_peer.local_app_data[DKIM_PEER_KEY])
    assert secret_ids["example.com"] == new_secrets[0].id


def test_generate_dkim_key_force_replaces_existing(
    monkeypatch: pytest.MonkeyPatch, mocks, tmp_path
):
    monkeypatch.setattr(exim, "write_dkim_key", _REAL_WRITE_DKIM_KEY)
    monkeypatch.setattr(exim, "dkim_dns_record", _REAL_DKIM_DNS_RECORD)
    monkeypatch.setattr(exim, "DKIM_DIR", tmp_path)

    old_secret = testing.Secret(tracked_content={"private-key": "old-key-material"}, owner="app")
    peer = testing.PeerRelation(
        endpoint=PEER_RELATION,
        local_app_data={DKIM_PEER_KEY: json.dumps({"example.com": old_secret.id})},
    )
    ctx = testing.Context(EximCharm)
    state = testing.State(
        config=base_config(), leader=True, relations={peer}, secrets={old_secret}
    )

    state_out = ctx.run(
        ctx.on.action(
            "generate-dkim-key",
            params={"domain": "example.com", "force": True, "bits": 2048},
        ),
        state,
    )

    out_peer = state_out.get_relation(peer.id)
    secret_ids = json.loads(out_peer.local_app_data[DKIM_PEER_KEY])
    assert secret_ids["example.com"] != old_secret.id


def test_get_dkim_dns_records_with_no_keys(mocks):
    mocks.dkim_domains_with_keys.return_value = []
    ctx = testing.Context(EximCharm)
    state = testing.State(config=base_config())

    ctx.run(ctx.on.action("get-dkim-dns-records"), state)

    assert ctx.action_results == {"output": "No DKIM keys configured (run generate-dkim-key)."}


def test_get_dkim_dns_records_with_keys(mocks):
    mocks.dkim_domains_with_keys.return_value = ["example.com"]
    mocks.dkim_dns_record.return_value = (
        "mail._domainkey.example.com",
        "v=DKIM1; k=rsa; p=abc",
    )
    ctx = testing.Context(EximCharm)
    state = testing.State(config=base_config())

    ctx.run(ctx.on.action("get-dkim-dns-records"), state)

    assert ctx.action_results == {
        "example-com": "mail._domainkey.example.com TXT v=DKIM1; k=rsa; p=abc"
    }


# ----------------------------------------------------------------------
# Additional config validation branches
# ----------------------------------------------------------------------


def test_blocked_on_invalid_local_domain(mocks):
    ctx = testing.Context(EximCharm)
    state = testing.State(config=base_config(**{"local-domains": "not_a_domain!"}))

    state_out = ctx.run(ctx.on.config_changed(), state)

    assert isinstance(state_out.unit_status, testing.BlockedStatus)
    assert "local-domains" in state_out.unit_status.message


def test_blocked_on_invalid_primary_hostname(mocks):
    ctx = testing.Context(EximCharm)
    state = testing.State(config=base_config(**{"primary-hostname": "localhost"}))

    state_out = ctx.run(ctx.on.config_changed(), state)

    assert isinstance(state_out.unit_status, testing.BlockedStatus)
    assert "not a valid FQDN" in state_out.unit_status.message


# ----------------------------------------------------------------------
# Not-yet-installed and stop
# ----------------------------------------------------------------------


def test_reconcile_noop_when_not_installed(mocks):
    mocks.get_version.return_value = None
    ctx = testing.Context(EximCharm)
    state = testing.State(config=base_config())

    state_out = ctx.run(ctx.on.update_status(), state)

    assert not mocks.write_defaults.called
    assert not mocks.restart.called
    assert state_out.unit_status == testing.MaintenanceStatus("waiting for exim4 to be installed")


def test_stop_calls_exim_stop(mocks):
    ctx = testing.Context(EximCharm)
    state = testing.State(config=base_config())

    ctx.run(ctx.on.stop(), state)

    assert mocks.stop.called


# ----------------------------------------------------------------------
# smarthost credentials secret handling
# ----------------------------------------------------------------------


def test_smarthost_credentials_secret_not_found_is_blocked(mocks):
    ctx = testing.Context(EximCharm)
    state = testing.State(
        config=base_config(
            **{
                "smarthost": "smarthost.example.com",
                "smarthost-credentials": f"secret:{'b' * 20}",
            }
        )
    )

    state_out = ctx.run(ctx.on.config_changed(), state)

    assert isinstance(state_out.unit_status, testing.BlockedStatus)
    assert "granted" in state_out.unit_status.message


def test_smarthost_credentials_missing_keys_is_blocked(mocks):
    secret = testing.Secret(tracked_content={"username": "bob"})
    ctx = testing.Context(EximCharm)
    state = testing.State(
        config=base_config(
            **{"smarthost": "smarthost.example.com", "smarthost-credentials": secret.id}
        ),
        secrets={secret},
    )

    state_out = ctx.run(ctx.on.config_changed(), state)

    assert isinstance(state_out.unit_status, testing.BlockedStatus)
    assert "username" in state_out.unit_status.message


def test_smarthost_credentials_success_enables_auth(mocks):
    secret = testing.Secret(tracked_content={"username": "bob", "password": "s3cret"})
    ctx = testing.Context(EximCharm)
    state = testing.State(
        config=base_config(
            **{"smarthost": "smarthost.example.com", "smarthost-credentials": secret.id}
        ),
        secrets={secret},
    )

    ctx.run(ctx.on.config_changed(), state)

    mocks.write_smarthost_auth.assert_called_once_with("bob", "s3cret")
    # The first render_config call is from _reconcile, with the resolved
    # smarthost_auth flag baked into the context.
    first_call_context = mocks.render_config.call_args_list[0].args[0]
    assert first_call_context["smarthost_auth"] is True


def test_submission_credentials_success_enables_auth(mocks):
    secret = testing.Secret(tracked_content={"users": "app1:pw1\napp2:pw2"})
    ctx = testing.Context(EximCharm)
    state = testing.State(
        config=base_config(**{"submission-credentials": secret.id}),
        secrets={secret},
    )

    ctx.run(ctx.on.config_changed(), state)

    mocks.write_submission_users.assert_called_once_with([("app1", "pw1"), ("app2", "pw2")])
    first_call_context = mocks.render_config.call_args_list[0].args[0]
    assert first_call_context["submission_auth"] is True


def test_submission_credentials_bad_content_is_blocked(mocks):
    secret = testing.Secret(tracked_content={"users": "no-colon-here"})
    ctx = testing.Context(EximCharm)
    state = testing.State(
        config=base_config(**{"submission-credentials": secret.id}),
        secrets={secret},
    )

    state_out = ctx.run(ctx.on.config_changed(), state)

    assert isinstance(state_out.unit_status, testing.BlockedStatus)
    assert "submission" in state_out.unit_status.message


def test_no_submission_credentials_removes_users(mocks):
    ctx = testing.Context(EximCharm)
    state_out = ctx.run(ctx.on.config_changed(), testing.State(config=base_config()))

    assert isinstance(state_out.unit_status, testing.ActiveStatus)
    mocks.remove_submission_users.assert_called()


def test_invalid_spf_mode_is_blocked(mocks):
    ctx = testing.Context(EximCharm)
    state_out = ctx.run(
        ctx.on.config_changed(), testing.State(config=base_config(**{"spf-mode": "bogus"}))
    )

    assert isinstance(state_out.unit_status, testing.BlockedStatus)
    assert "spf-mode" in state_out.unit_status.message


# ----------------------------------------------------------------------
# Other reconcile error paths
# ----------------------------------------------------------------------


def test_reconcile_returns_when_apply_config_rejected(mocks):
    mocks.apply_config.side_effect = exim.ConfigError("syntax error")
    ctx = testing.Context(EximCharm)
    state = testing.State(config=base_config())

    ctx.run(ctx.on.config_changed(), state)

    assert not mocks.restart.called
    assert not mocks.write_defaults.called


def test_reconcile_dkim_key_secret_error_is_logged_and_ignored(mocks):
    peer = testing.PeerRelation(
        endpoint=PEER_RELATION,
        local_app_data={DKIM_PEER_KEY: json.dumps({"example.com": f"secret:{'c' * 20}"})},
    )
    ctx = testing.Context(EximCharm)
    state = testing.State(config=base_config(), relations={peer})

    ctx.run(ctx.on.config_changed(), state)

    assert not mocks.write_dkim_key.called


# ----------------------------------------------------------------------
# collect-status error branches
# ----------------------------------------------------------------------


def test_active_status_blocked_when_validate_config_rejects(mocks):
    mocks.validate_config.side_effect = exim.ConfigError("bad cfg")
    ctx = testing.Context(EximCharm)
    state = testing.State(config=base_config())

    state_out = ctx.run(ctx.on.update_status(), state)

    assert isinstance(state_out.unit_status, testing.BlockedStatus)
    assert "exim rejected configuration" in state_out.unit_status.message


def test_active_status_omits_queue_when_queue_length_fails(mocks):
    mocks.queue_length.side_effect = exim.EximError("no queue tools")
    ctx = testing.Context(EximCharm)
    state = testing.State(config=base_config())

    state_out = ctx.run(ctx.on.update_status(), state)

    assert isinstance(state_out.unit_status, testing.ActiveStatus)
    assert "queue:" not in state_out.unit_status.message


# ----------------------------------------------------------------------
# More action edge cases
# ----------------------------------------------------------------------


def test_check_paniclog_action_no_clear_leaves_log(mocks):
    mocks.read_paniclog.return_value = "panic: oh no\n"
    ctx = testing.Context(EximCharm)
    state = testing.State(config=base_config())

    ctx.run(ctx.on.action("check-paniclog", params={"clear": False}), state)

    assert ctx.action_results == {"output": "panic: oh no\n"}
    assert not mocks.clear_paniclog.called


def test_generate_dkim_key_fails_without_peer_relation(mocks):
    ctx = testing.Context(EximCharm)
    state = testing.State(config=base_config(), leader=True, relations=set())

    with pytest.raises(testing.ActionFailed) as excinfo:
        ctx.run(
            ctx.on.action(
                "generate-dkim-key",
                params={"domain": "example.com", "force": False, "bits": 2048},
            ),
            state,
        )
    assert "not ready" in excinfo.value.message


def test_generate_dkim_key_fails_on_invalid_domain(mocks):
    peer = testing.PeerRelation(endpoint=PEER_RELATION)
    ctx = testing.Context(EximCharm)
    state = testing.State(config=base_config(), leader=True, relations={peer})

    with pytest.raises(testing.ActionFailed) as excinfo:
        ctx.run(
            ctx.on.action(
                "generate-dkim-key",
                params={"domain": "not a domain!!", "force": False, "bits": 2048},
            ),
            state,
        )
    assert "not a valid domain name" in excinfo.value.message


def test_generate_dkim_key_fails_on_bad_bits(mocks):
    peer = testing.PeerRelation(endpoint=PEER_RELATION)
    ctx = testing.Context(EximCharm)
    state = testing.State(config=base_config(), leader=True, relations={peer})

    with pytest.raises(testing.ActionFailed) as excinfo:
        ctx.run(
            ctx.on.action(
                "generate-dkim-key",
                params={"domain": "example.com", "force": False, "bits": 100},
            ),
            state,
        )
    assert "bits must be between" in excinfo.value.message


def test_generate_dkim_key_force_with_dangling_old_secret(mocks):
    # The peer databag references a secret ID that no longer resolves (e.g.
    # it was removed out of band); the charm should tolerate that instead
    # of blowing up.
    peer = testing.PeerRelation(
        endpoint=PEER_RELATION,
        local_app_data={DKIM_PEER_KEY: json.dumps({"example.com": f"secret:{'d' * 20}"})},
    )
    ctx = testing.Context(EximCharm)
    state = testing.State(config=base_config(), leader=True, relations={peer})

    ctx.run(
        ctx.on.action(
            "generate-dkim-key",
            params={"domain": "example.com", "force": True, "bits": 2048},
        ),
        state,
    )

    assert ctx.action_results is not None
    assert ctx.action_results["domain"] == "example.com"


# ----------------------------------------------------------------------
# spam-filter / antivirus / quarantine-sink relations
# ----------------------------------------------------------------------


def test_spam_filter_relation_renders_servers(mocks):
    relation = testing.Relation(
        endpoint="spam-filter",
        remote_app_name="rspamd",
        remote_app_data={"variant": "rspamd"},
        remote_units_data={
            0: {"address": "10.0.0.2", "port": "11333"},
            1: {"address": "10.0.0.1", "port": "11333"},
        },
    )
    ctx = testing.Context(EximCharm)
    state = testing.State(config=base_config(), relations={relation})

    state_out = ctx.run(ctx.on.relation_changed(relation), state)

    context = mocks.render_config.call_args_list[0].args[0]
    assert context["spam_filter_servers"] == [
        "10.0.0.1 11333 variant=rspamd",
        "10.0.0.2 11333 variant=rspamd",
    ]
    assert isinstance(state_out.unit_status, testing.ActiveStatus)
    assert "waiting for spam-filter" not in state_out.unit_status.message


def test_spam_filter_relation_without_data_reports_waiting(mocks):
    relation = testing.Relation(endpoint="spam-filter", remote_app_name="rspamd")
    ctx = testing.Context(EximCharm)
    state = testing.State(config=base_config(), relations={relation})

    state_out = ctx.run(ctx.on.relation_changed(relation), state)

    context = mocks.render_config.call_args_list[0].args[0]
    assert context["spam_filter_servers"] == []
    assert isinstance(state_out.unit_status, testing.ActiveStatus)
    assert "waiting for spam-filter relation data" in state_out.unit_status.message


def test_antivirus_relation_renders_socket(mocks):
    relation = testing.SubordinateRelation(
        endpoint="antivirus",
        remote_app_name="clamav",
        remote_unit_data={"socket": "/var/run/clamav/clamd.ctl"},
    )
    ctx = testing.Context(EximCharm)
    state = testing.State(config=base_config(), relations={relation})

    state_out = ctx.run(ctx.on.relation_changed(relation), state)

    context = mocks.render_config.call_args_list[0].args[0]
    assert context["av_socket"] == "/var/run/clamav/clamd.ctl"
    assert isinstance(state_out.unit_status, testing.ActiveStatus)
    assert "waiting for antivirus" not in state_out.unit_status.message


def test_antivirus_relation_without_data_reports_waiting(mocks):
    relation = testing.SubordinateRelation(endpoint="antivirus", remote_app_name="clamav")
    ctx = testing.Context(EximCharm)
    state = testing.State(config=base_config(), relations={relation})

    state_out = ctx.run(ctx.on.relation_changed(relation), state)

    assert isinstance(state_out.unit_status, testing.ActiveStatus)
    assert "waiting for antivirus relation data" in state_out.unit_status.message


def test_quarantine_relation_enables_diversion(mocks):
    relation = testing.Relation(
        endpoint="quarantine-sink",
        remote_app_name="quarantine",
        remote_app_data={"host": "10.0.0.9", "port": "2525", "protocol": "lmtp"},
    )
    ctx = testing.Context(EximCharm)
    state = testing.State(
        config=base_config(**{"spam-action": "quarantine"}), relations={relation}
    )

    state_out = ctx.run(ctx.on.relation_changed(relation), state)

    context = mocks.render_config.call_args_list[0].args[0]
    assert context["quarantine_enabled"] is True
    assert context["quarantine_host"] == "10.0.0.9"
    assert context["quarantine_port"] == "2525"
    assert context["quarantine_protocol"] == "lmtp"
    assert isinstance(state_out.unit_status, testing.ActiveStatus)


def test_quarantine_relation_with_reject_action_disables_diversion(mocks):
    relation = testing.Relation(
        endpoint="quarantine-sink",
        remote_app_name="quarantine",
        remote_app_data={"host": "10.0.0.9", "port": "2525", "protocol": "lmtp"},
    )
    ctx = testing.Context(EximCharm)
    state = testing.State(config=base_config(), relations={relation})

    ctx.run(ctx.on.relation_changed(relation), state)

    context = mocks.render_config.call_args_list[0].args[0]
    assert context["quarantine_enabled"] is False
    # The host is still known, so releases are exempt from scanning.
    assert context["quarantine_host"] == "10.0.0.9"


def test_quarantine_action_without_relation_is_blocked(mocks):
    ctx = testing.Context(EximCharm)
    state = testing.State(config=base_config(**{"spam-action": "quarantine"}))

    state_out = ctx.run(ctx.on.config_changed(), state)

    assert isinstance(state_out.unit_status, testing.BlockedStatus)
    assert "quarantine-sink" in state_out.unit_status.message


def test_quarantine_action_with_empty_relation_reports_waiting(mocks):
    relation = testing.Relation(endpoint="quarantine-sink", remote_app_name="quarantine")
    ctx = testing.Context(EximCharm)
    state = testing.State(
        config=base_config(**{"spam-action": "quarantine"}), relations={relation}
    )

    state_out = ctx.run(ctx.on.relation_changed(relation), state)

    context = mocks.render_config.call_args_list[0].args[0]
    assert context["quarantine_enabled"] is False
    assert isinstance(state_out.unit_status, testing.ActiveStatus)
    assert "waiting for quarantine-sink data" in state_out.unit_status.message


def test_invalid_spam_action_is_blocked(mocks):
    ctx = testing.Context(EximCharm)
    state = testing.State(config=base_config(**{"spam-action": "bounce"}))

    state_out = ctx.run(ctx.on.config_changed(), state)

    assert isinstance(state_out.unit_status, testing.BlockedStatus)
    assert "spam-action" in state_out.unit_status.message


def test_tag_threshold_above_reject_threshold_is_blocked(mocks):
    ctx = testing.Context(EximCharm)
    state = testing.State(
        config=base_config(**{"spam-tag-threshold": 20.0, "spam-reject-threshold": 10.0})
    )

    state_out = ctx.run(ctx.on.config_changed(), state)

    assert isinstance(state_out.unit_status, testing.BlockedStatus)
    assert "spam-tag-threshold" in state_out.unit_status.message


def test_spam_thresholds_rendered_as_integer_scores(mocks):
    ctx = testing.Context(EximCharm)
    state = testing.State(
        config=base_config(**{"spam-tag-threshold": 4.5, "spam-reject-threshold": 12.0})
    )

    ctx.run(ctx.on.config_changed(), state)

    context = mocks.render_config.call_args_list[0].args[0]
    assert context["spam_tag_threshold_int"] == 45
    assert context["spam_reject_threshold_int"] == 120


# ----------------------------------------------------------------------
# delivery-routes
# ----------------------------------------------------------------------


def test_delivery_routes_written_and_rendered(mocks):
    ctx = testing.Context(EximCharm)
    routes = "example.com mx.example.internal\nfoo.org 10.1.2.3::2525\n# comment\n"
    state = testing.State(config=base_config(**{"delivery-routes": routes}))

    ctx.run(ctx.on.config_changed(), state)

    mocks.write_delivery_routes.assert_called_once_with(
        {"example.com": "mx.example.internal", "foo.org": "10.1.2.3::2525"}
    )
    context = mocks.render_config.call_args_list[0].args[0]
    assert context["delivery_routes"] is True


def test_no_delivery_routes_removes_table(mocks):
    ctx = testing.Context(EximCharm)

    ctx.run(ctx.on.config_changed(), testing.State(config=base_config()))

    mocks.remove_delivery_routes.assert_called()
    context = mocks.render_config.call_args_list[0].args[0]
    assert context["delivery_routes"] is False


def test_invalid_delivery_routes_line_is_blocked(mocks):
    ctx = testing.Context(EximCharm)
    state = testing.State(config=base_config(**{"delivery-routes": "not-a-domain-line"}))

    state_out = ctx.run(ctx.on.config_changed(), state)

    assert isinstance(state_out.unit_status, testing.BlockedStatus)
    assert "delivery-routes" in state_out.unit_status.message


def test_delivery_routes_secret_overrides_config(mocks):
    secret = testing.Secret(
        tracked_content={"routes": "example.com mx.secret.internal\nbar.net mx.bar.internal"}
    )
    ctx = testing.Context(EximCharm)
    state = testing.State(
        config=base_config(
            **{
                "delivery-routes": "example.com mx.config.internal",
                "delivery-routes-secret": secret.id,
            }
        ),
        secrets={secret},
    )

    ctx.run(ctx.on.config_changed(), state)

    mocks.write_delivery_routes.assert_called_once_with(
        {"example.com": "mx.secret.internal", "bar.net": "mx.bar.internal"}
    )


def test_delivery_routes_secret_missing_key_is_blocked(mocks):
    secret = testing.Secret(tracked_content={"wrong": "x"})
    ctx = testing.Context(EximCharm)
    state = testing.State(
        config=base_config(**{"delivery-routes-secret": secret.id}),
        secrets={secret},
    )

    state_out = ctx.run(ctx.on.config_changed(), state)

    assert isinstance(state_out.unit_status, testing.BlockedStatus)
    assert "routes" in state_out.unit_status.message
