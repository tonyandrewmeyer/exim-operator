#!/usr/bin/env python3
# Copyright 2026 Tony Meyer
# See LICENSE file for licensing details.

"""Charmed operator for the Exim mail transfer agent."""

import ipaddress
import json
import logging
import re
import socket

import ops
from charms.grafana_agent.v0.cos_agent import COSAgentProvider
from charms.smtp_integrator.v0.smtp import (
    AuthType,
    SmtpProvides,
    SmtpRelationData,
    TransportSecurity,
)
from charms.tls_certificates_interface.v4.tls_certificates import (
    CertificateRequestAttributes,
    Mode,
    TLSCertificatesRequiresV4,
)

import exim

logger = logging.getLogger(__name__)

PEER_RELATION = "exim-peers"
DKIM_PEER_KEY = "dkim-secrets"

_DOMAIN_RE = re.compile(r"^[a-z0-9]([a-z0-9-]*[a-z0-9])?(\.[a-z0-9]([a-z0-9-]*[a-z0-9])?)+$")
_SMARTHOST_RE = re.compile(r"^[A-Za-z0-9.\-\[\]]+(::\d+)?$")
_ROUTE_HOSTS_RE = re.compile(r"^[A-Za-z0-9.\-\[\]: ]+$")
_SIZE_RE = re.compile(r"^\d+[KMG]?$")
_SELECTOR_RE = re.compile(r"^[A-Za-z0-9._-]+$")


class InvalidConfigError(Exception):
    """The charm configuration is invalid; the message says why."""


class EximCharm(ops.CharmBase):
    """Operate Exim for incoming and outgoing mail."""

    def __init__(self, framework: ops.Framework):
        super().__init__(framework)

        self.certificates = TLSCertificatesRequiresV4(
            charm=self,
            relationship_name="certificates",
            certificate_requests=[self._certificate_request()],
            mode=Mode.UNIT,
        )
        self.smtp = SmtpProvides(self)
        self._cos = COSAgentProvider(
            self,
            metrics_endpoints=[{"path": "/metrics", "port": exim.EXPORTER_PORT}],
            refresh_events=[self.on.config_changed],
        )

        framework.observe(self.on.install, self._on_install)
        framework.observe(self.on.upgrade_charm, self._on_install)
        framework.observe(self.on.start, self._on_reconcile)
        framework.observe(self.on.config_changed, self._on_reconcile)
        framework.observe(self.on.secret_changed, self._on_reconcile)
        framework.observe(self.on.update_status, self._on_reconcile)
        framework.observe(self.on.leader_elected, self._on_reconcile)
        framework.observe(self.on[PEER_RELATION].relation_changed, self._on_reconcile)
        framework.observe(self.on["smtp"].relation_joined, self._on_reconcile)
        for endpoint in ("spam_filter", "antivirus", "quarantine_sink"):
            framework.observe(self.on[endpoint].relation_changed, self._on_reconcile)
            framework.observe(self.on[endpoint].relation_departed, self._on_reconcile)
            framework.observe(self.on[endpoint].relation_broken, self._on_reconcile)
        framework.observe(self.certificates.on.certificate_available, self._on_reconcile)
        framework.observe(self.on.stop, self._on_stop)
        framework.observe(self.on.collect_unit_status, self._on_collect_status)

        framework.observe(self.on["queue_summary"].action, self._on_queue_summary)
        framework.observe(self.on["queue_list"].action, self._on_queue_list)
        framework.observe(self.on["flush_queue"].action, self._on_flush_queue)
        framework.observe(self.on["freeze_message"].action, self._on_freeze_message)
        framework.observe(self.on["thaw_message"].action, self._on_thaw_message)
        framework.observe(self.on["remove_message"].action, self._on_remove_message)
        framework.observe(self.on["test_routing"].action, self._on_test_routing)
        framework.observe(self.on["check_config"].action, self._on_check_config)
        framework.observe(self.on["mail_stats"].action, self._on_mail_stats)
        framework.observe(self.on["check_paniclog"].action, self._on_check_paniclog)
        framework.observe(self.on["generate_dkim_key"].action, self._on_generate_dkim_key)
        framework.observe(self.on["get_dkim_dns_records"].action, self._on_get_dkim_dns_records)

    # ----------------------------------------------------------------
    # Configuration handling
    # ----------------------------------------------------------------

    def _primary_hostname(self) -> str:
        configured = str(self.config.get("primary-hostname", "")).strip()
        return configured or socket.getfqdn()

    def _certificate_request(self) -> CertificateRequestAttributes:
        hostname = self._primary_hostname()
        return CertificateRequestAttributes(common_name=hostname, sans_dns=frozenset({hostname}))

    @staticmethod
    def _split_list(value: str) -> list[str]:
        return [item.strip() for item in str(value).split(",") if item.strip()]

    def _parse_domains(self, value: str, option: str) -> list[str]:
        domains = [d.lower() for d in self._split_list(value)]
        for domain in domains:
            if not _DOMAIN_RE.match(domain):
                raise InvalidConfigError(f"invalid domain {domain!r} in {option}")
        return domains

    def _parse_relay_nets(self, value: str) -> list[str]:
        nets = self._split_list(value)
        for net in nets:
            try:
                ipaddress.ip_network(net, strict=False)
            except ValueError:
                raise InvalidConfigError(f"invalid relay-nets entry {net!r}") from None
        return nets

    @staticmethod
    def _checked(value: str, pattern: re.Pattern, message: str) -> str:
        value = value.strip()
        if not pattern.match(value):
            raise InvalidConfigError(message.format(value=value))
        return value

    def _parse_config(self) -> dict:
        """Turn charm config into template context, validating as we go.

        Raises InvalidConfigError with an operator-actionable message.
        """
        cfg = self.config
        hostname = self._primary_hostname()
        if not _DOMAIN_RE.match(hostname.lower()):
            raise InvalidConfigError(f"primary-hostname {hostname!r} is not a valid FQDN")

        local_domains = self._parse_domains(str(cfg["local-domains"]), "local-domains")
        relay_domains = self._parse_domains(str(cfg["relay-domains"]), "relay-domains")
        relay_nets = self._parse_relay_nets(str(cfg["relay-nets"]))

        smarthost = str(cfg["smarthost"]).strip()
        if smarthost:
            smarthost = self._checked(
                smarthost,
                _SMARTHOST_RE,
                "invalid smarthost {value!r} (use 'host' or 'host::port')",
            )

        size_limit = self._checked(
            str(cfg["message-size-limit"]), _SIZE_RE, "invalid message-size-limit {value!r}"
        )

        interval = str(cfg["queue-run-interval"]).strip()
        try:
            exim.parse_exim_time(interval)
        except exim.EximError:
            raise InvalidConfigError(f"invalid queue-run-interval {interval!r}") from None

        selector = self._checked(
            str(cfg["dkim-selector"]), _SELECTOR_RE, "invalid dkim-selector {value!r}"
        )
        dkim_domains = self._parse_domains(str(cfg["dkim-domains"]), "dkim-domains")

        dnsbl_domains = self._split_list(str(cfg["dnsbl-domains"]))

        spf_mode = str(cfg["spf-mode"]).strip().lower()
        if spf_mode not in ("off", "log", "reject"):
            raise InvalidConfigError(f"invalid spf-mode {spf_mode!r} (off, log, or reject)")

        tag_threshold = float(cfg["spam-tag-threshold"])  # type: ignore[arg-type]
        reject_threshold = float(cfg["spam-reject-threshold"])  # type: ignore[arg-type]
        if tag_threshold > reject_threshold:
            raise InvalidConfigError(
                f"spam-tag-threshold ({tag_threshold}) must not exceed "
                f"spam-reject-threshold ({reject_threshold})"
            )
        spam_action = str(cfg["spam-action"]).strip().lower()
        if spam_action not in ("reject", "quarantine"):
            raise InvalidConfigError(f"invalid spam-action {spam_action!r} (reject or quarantine)")

        daemon_ports = [25]
        if cfg["enable-submission-port"]:
            daemon_ports.append(587)
        if cfg["enable-smtps-port"]:
            daemon_ports.append(465)

        return {
            "primary_hostname": hostname,
            "local_domains": local_domains,
            "relay_domains": relay_domains,
            "relay_nets": relay_nets,
            "smarthost": smarthost,
            "smarthost_auth": False,  # set later if credentials are available
            "smarthost_auth_file": str(exim.SMARTHOST_AUTH_FILE),
            "submission_auth": False,  # set later if credentials are available
            "submission_passwd_file": str(exim.SUBMISSION_PASSWD_FILE),
            "spf_mode": spf_mode,
            "daemon_ports": daemon_ports,
            "smtps_enabled": bool(cfg["enable-smtps-port"]),
            "message_size_limit": size_limit,
            "smtp_accept_max": int(cfg["smtp-accept-max"]),  # type: ignore[arg-type]
            "smtp_accept_max_per_host": int(cfg["smtp-accept-max-per-host"]),  # type: ignore[arg-type]
            "dnsbl_domains": dnsbl_domains,
            "dkim_enabled": bool(dkim_domains),
            "dkim_domains": dkim_domains,
            "dkim_selector": selector,
            "dkim_dir": str(exim.DKIM_DIR),
            "tls_cert_path": str(exim.TLS_CERT),
            "tls_key_path": str(exim.TLS_KEY),
            "queue_run_interval": interval,
            "spam_action": spam_action,
            # Exim's $spam_score_int is the score multiplied by ten.
            "spam_tag_threshold_int": round(tag_threshold * 10),
            "spam_reject_threshold_int": round(reject_threshold * 10),
            "scan_authenticated": bool(cfg["scan-authenticated"]),
            "delivery_routes_file": str(exim.DELIVERY_ROUTES_FILE),
        }

    def _smarthost_credentials(self, context: dict) -> tuple[str, str] | None:
        """Fetch smarthost credentials from the configured user secret."""
        secret_id = self.config.get("smarthost-credentials")
        if not secret_id:
            return None
        if not context["smarthost"]:
            raise InvalidConfigError("smarthost-credentials is set but smarthost is empty")
        try:
            secret = self.model.get_secret(id=str(secret_id))
            content = secret.get_content(refresh=True)
        except (ops.SecretNotFoundError, ops.ModelError) as e:
            raise InvalidConfigError(
                "cannot read smarthost-credentials secret (has it been granted? "
                f"'juju grant-secret <name> {self.app.name}'): {e}"
            ) from None
        username, password = content.get("username"), content.get("password")
        if not username or not password:
            raise InvalidConfigError(
                "smarthost-credentials secret must have 'username' and 'password' keys"
            )
        return username, password

    def _submission_users(self) -> list[tuple[str, str]] | None:
        """Fetch submission AUTH users from the configured user secret."""
        secret_id = self.config.get("submission-credentials")
        if not secret_id:
            return None
        try:
            secret = self.model.get_secret(id=str(secret_id))
            content = secret.get_content(refresh=True)
        except (ops.SecretNotFoundError, ops.ModelError) as e:
            raise InvalidConfigError(
                "cannot read submission-credentials secret (has it been granted? "
                f"'juju grant-secret <name> {self.app.name}'): {e}"
            ) from None
        users_text = content.get("users")
        if not users_text:
            raise InvalidConfigError(
                "submission-credentials secret must have a 'users' key "
                "(one 'username:password' per line)"
            )
        try:
            return exim.parse_submission_users(users_text)
        except exim.EximError as e:
            raise InvalidConfigError(f"submission-credentials: {e}") from None

    def _parse_route_lines(self, text: str, source: str, routes: dict[str, str]) -> None:
        """Parse 'domain host-list' lines into routes, validating as we go."""
        for lineno, line in enumerate(text.splitlines(), 1):
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            domain, _, hosts = line.partition(" ")
            domain, hosts = domain.lower(), hosts.strip()
            if not _DOMAIN_RE.match(domain) or not hosts or not _ROUTE_HOSTS_RE.match(hosts):
                raise InvalidConfigError(
                    f"invalid {source} line {lineno}: {line!r} (use 'domain host')"
                )
            routes[domain] = hosts

    def _delivery_routes(self) -> dict[str, str]:
        """Return {domain: host-list} from config and the optional secret.

        Secret entries override config entries for the same domain.
        """
        routes: dict[str, str] = {}
        self._parse_route_lines(str(self.config["delivery-routes"]), "delivery-routes", routes)
        secret_id = self.config.get("delivery-routes-secret")
        if secret_id:
            try:
                secret = self.model.get_secret(id=str(secret_id))
                content = secret.get_content(refresh=True)
            except (ops.SecretNotFoundError, ops.ModelError) as e:
                raise InvalidConfigError(
                    "cannot read delivery-routes-secret (has it been granted? "
                    f"'juju grant-secret <name> {self.app.name}'): {e}"
                ) from None
            routes_text = content.get("routes")
            if not routes_text:
                raise InvalidConfigError("delivery-routes-secret must have a 'routes' key")
            self._parse_route_lines(routes_text, "delivery-routes-secret", routes)
        return routes

    def _relation_context(self, spam_action: str) -> dict:
        """Assemble template context from the content-filtering relations."""
        servers = []
        for relation in self.model.relations["spam-filter"]:
            variant = "rspamd"
            if relation.app is not None:
                variant = relation.data[relation.app].get("variant", "") or "rspamd"
            for unit in relation.units:
                data = relation.data[unit]
                address, port = data.get("address", ""), data.get("port", "")
                if address and port:
                    servers.append(f"{address} {port} variant={variant}")
        servers.sort()

        av_socket = ""
        for relation in self.model.relations["antivirus"]:
            for unit in relation.units:
                av_socket = relation.data[unit].get("socket", "") or av_socket

        quarantine_host = quarantine_port = ""
        quarantine_protocol = "smtp"
        relation = self.model.get_relation("quarantine-sink")
        if relation is None:
            if spam_action == "quarantine":
                raise InvalidConfigError(
                    "spam-action=quarantine requires the quarantine-sink relation"
                )
        elif relation.app is not None:
            data = relation.data[relation.app]
            quarantine_host = data.get("host", "")
            quarantine_port = data.get("port", "")
            quarantine_protocol = data.get("protocol", "") or "smtp"

        return {
            "spam_filter_servers": servers,
            "av_socket": av_socket,
            "quarantine_host": quarantine_host,
            "quarantine_port": quarantine_port,
            "quarantine_protocol": quarantine_protocol,
            "quarantine_enabled": bool(quarantine_host and quarantine_port)
            and spam_action == "quarantine",
        }

    # ----------------------------------------------------------------
    # Reconciliation
    # ----------------------------------------------------------------

    def _on_install(self, _: ops.EventBase) -> None:
        self.unit.status = ops.MaintenanceStatus("installing exim4")
        exim.install()
        exim.install_exporter()
        self._reconcile()

    def _on_reconcile(self, _: ops.EventBase) -> None:
        self._reconcile()

    def _on_stop(self, _: ops.EventBase) -> None:
        exim.stop()

    def _reconcile(self) -> None:
        """Bring the machine to the state the model describes."""
        if exim.get_version() is None:
            return  # not installed yet; the install hook will run us again
        try:
            context = self._parse_config()
            context.update(self._relation_context(context["spam_action"]))
            credentials = self._smarthost_credentials(context)
            submission_users = self._submission_users()
            routes = self._delivery_routes()
        except InvalidConfigError as e:
            logger.warning("invalid configuration: %s", e)
            return  # collect-status reports the details

        changed = False

        context["delivery_routes"] = bool(routes)
        if routes:
            changed |= exim.write_delivery_routes(routes)
        else:
            changed |= exim.remove_delivery_routes()

        if credentials:
            exim.write_smarthost_auth(*credentials)
            context["smarthost_auth"] = True
        else:
            exim.remove_smarthost_auth()

        if submission_users:
            exim.write_submission_users(submission_users)
            context["submission_auth"] = True
        else:
            exim.remove_submission_users()

        changed |= self._reconcile_tls(context["primary_hostname"])
        changed |= self._reconcile_dkim_keys()

        rendered = exim.render_config(context)
        try:
            changed |= exim.apply_config(rendered)
        except exim.ConfigError as e:
            # Refuse to break a running mail server; keep the old config.
            logger.error("rendered configuration rejected by exim: %s", e)
            return  # collect-status reports the details
        changed |= exim.write_defaults(context["queue_run_interval"])

        if changed or not exim.is_running():
            exim.restart()

        self.unit.set_ports(*context["daemon_ports"])
        self._publish_smtp_data(context)
        version = exim.get_version()
        if version:
            self.unit.set_workload_version(version)

    def _reconcile_tls(self, hostname: str) -> bool:
        """Install the relation-provided certificate, or a self-signed one."""
        if self.model.get_relation("certificates"):
            provider_cert, private_key = self.certificates.get_assigned_certificate(
                certificate_request=self._certificate_request()
            )
            if provider_cert and private_key:
                chain = "\n".join(str(cert) for cert in provider_cert.chain)
                return exim.write_tls(chain, str(private_key))
        return exim.ensure_self_signed_tls(hostname)

    def _dkim_secret_ids(self) -> dict[str, str]:
        """Return {domain: secret-id} from the peer application databag."""
        relation = self.model.get_relation(PEER_RELATION)
        if relation is None:
            return {}
        raw = relation.data[self.app].get(DKIM_PEER_KEY, "")
        return json.loads(raw) if raw else {}

    def _reconcile_dkim_keys(self) -> bool:
        """Write DKIM keys shared through the peer relation to disk."""
        changed = False
        for domain, secret_id in self._dkim_secret_ids().items():
            try:
                content = self.model.get_secret(id=secret_id).get_content(refresh=True)
                changed |= exim.write_dkim_key(domain, content["private-key"])
            except (ops.SecretNotFoundError, ops.ModelError, KeyError):
                logger.exception("cannot read DKIM key secret for %s", domain)
        return changed

    def _publish_smtp_data(self, context: dict) -> None:
        """Advertise our SMTP service to related applications."""
        if not self.unit.is_leader():
            return
        for relation in self.model.relations["smtp"]:
            binding = self.model.get_binding(relation)
            if binding is None or binding.network.ingress_address is None:
                continue
            self.smtp.update_relation_data(
                relation,
                SmtpRelationData(
                    host=str(binding.network.ingress_address),
                    port=25,
                    auth_type=AuthType.NONE,
                    transport_security=TransportSecurity.STARTTLS,
                    domain=context["primary_hostname"],
                ),
            )

    def _on_collect_status(self, event: ops.CollectStatusEvent) -> None:
        if exim.get_version() is None:
            event.add_status(ops.MaintenanceStatus("waiting for exim4 to be installed"))
            return
        try:
            context = self._parse_config()
            context.update(self._relation_context(context["spam_action"]))
            credentials = self._smarthost_credentials(context)
            # Validate the same config _reconcile would deploy.
            context["smarthost_auth"] = credentials is not None
            context["submission_auth"] = self._submission_users() is not None
            context["delivery_routes"] = bool(self._delivery_routes())
        except InvalidConfigError as e:
            event.add_status(ops.BlockedStatus(str(e)))
            return
        try:
            exim.validate_config(exim.render_config(context))
        except exim.ConfigError as e:
            event.add_status(ops.BlockedStatus(f"exim rejected configuration: {e}"))
            return
        if not exim.is_running():
            event.add_status(ops.BlockedStatus("exim4 service is not running"))
            return
        event.add_status(ops.ActiveStatus("; ".join(self._status_notes(context))))

    def _status_notes(self, context: dict) -> list[str]:
        """Build the informational notes shown in an active status."""
        notes = []
        if self.model.relations["spam-filter"] and not context["spam_filter_servers"]:
            notes.append("waiting for spam-filter relation data (mail is not being scanned)")
        if self.model.relations["antivirus"] and not context["av_socket"]:
            notes.append("waiting for antivirus relation data (mail is not being scanned)")
        if context["spam_action"] == "quarantine" and not context["quarantine_enabled"]:
            notes.append("waiting for quarantine-sink data (rejecting spam in the meantime)")
        missing = set(context["dkim_domains"]) - set(exim.dkim_domains_with_keys())
        if missing:
            notes.append(f"no DKIM key for {', '.join(sorted(missing))} (run generate-dkim-key)")
        if exim.read_paniclog().strip():
            notes.append("paniclog is non-empty (run check-paniclog)")
        try:
            notes.insert(0, f"queue: {exim.queue_length()}")
        except exim.EximError:
            pass
        return notes

    # ----------------------------------------------------------------
    # Actions
    # ----------------------------------------------------------------

    def _run_action(self, event: ops.ActionEvent, func, **kwargs) -> None:
        try:
            event.set_results({"output": func(**kwargs)})
        except exim.EximError as e:
            event.fail(str(e))

    def _on_queue_summary(self, event: ops.ActionEvent) -> None:
        self._run_action(event, exim.queue_summary)

    def _on_queue_list(self, event: ops.ActionEvent) -> None:
        self._run_action(
            event,
            exim.queue_list,
            frozen_only=event.params["frozen-only"],
            older_than=event.params["older-than"],
        )

    def _on_flush_queue(self, event: ops.ActionEvent) -> None:
        self._run_action(
            event,
            exim.flush_queue,
            force=event.params["force"],
            message_id=event.params["message-id"],
        )

    def _on_freeze_message(self, event: ops.ActionEvent) -> None:
        self._run_action(event, exim.freeze_message, message_id=event.params["message-id"])

    def _on_thaw_message(self, event: ops.ActionEvent) -> None:
        self._run_action(event, exim.thaw_message, message_id=event.params["message-id"])

    def _on_remove_message(self, event: ops.ActionEvent) -> None:
        self._run_action(event, exim.remove_message, message_id=event.params["message-id"])

    def _on_test_routing(self, event: ops.ActionEvent) -> None:
        self._run_action(event, exim.test_routing, address=event.params["address"])

    def _on_check_config(self, event: ops.ActionEvent) -> None:
        self._run_action(event, exim.check_config)

    def _on_mail_stats(self, event: ops.ActionEvent) -> None:
        self._run_action(event, exim.mail_stats)

    def _on_check_paniclog(self, event: ops.ActionEvent) -> None:
        contents = exim.read_paniclog()
        if not contents.strip():
            event.set_results({"output": "The paniclog is empty. All is well."})
            return
        event.set_results({"output": contents})
        if event.params["clear"]:
            exim.clear_paniclog()
            event.log("Paniclog cleared.")

    def _on_generate_dkim_key(self, event: ops.ActionEvent) -> None:
        if not self.unit.is_leader():
            event.fail("This action manages application secrets; run it on the leader unit.")
            return
        relation = self.model.get_relation(PEER_RELATION)
        if relation is None:
            event.fail("Peer relation not ready yet; try again shortly.")
            return
        domain = str(event.params["domain"]).strip().lower()
        if not _DOMAIN_RE.match(domain):
            event.fail(f"{domain!r} is not a valid domain name.")
            return
        bits = int(event.params["bits"])
        if not 1024 <= bits <= 4096:
            event.fail("bits must be between 1024 and 4096.")
            return
        secret_ids = self._dkim_secret_ids()
        if domain in secret_ids and not event.params["force"]:
            event.fail(f"A DKIM key for {domain} already exists; use force=true to replace it.")
            return
        old_secret_id = secret_ids.get(domain)
        key_pem = exim.generate_dkim_key(bits)
        secret = self.app.add_secret(
            {"private-key": key_pem},
            description=f"DKIM signing key for {domain}",
        )
        assert secret.id is not None
        secret_ids[domain] = secret.id
        relation.data[self.app][DKIM_PEER_KEY] = json.dumps(secret_ids)
        if old_secret_id:
            try:
                self.model.get_secret(id=old_secret_id).remove_all_revisions()
            except ops.SecretNotFoundError:
                pass
        exim.write_dkim_key(domain, key_pem)
        self._reconcile()
        selector = str(self.config["dkim-selector"]).strip()
        name, value = exim.dkim_dns_record(domain, selector)
        event.set_results(
            {
                "domain": domain,
                "dns-record-name": name,
                "dns-record-value": value,
                "note": (
                    "Publish the TXT record, wait for DNS propagation, then add "
                    f"'{domain}' to the dkim-domains config option to start signing."
                ),
            }
        )

    def _on_get_dkim_dns_records(self, event: ops.ActionEvent) -> None:
        selector = str(self.config["dkim-selector"]).strip()
        records = {}
        for domain in exim.dkim_domains_with_keys():
            name, value = exim.dkim_dns_record(domain, selector)
            records[domain.replace(".", "-")] = f"{name} TXT {value}"
        if not records:
            event.set_results({"output": "No DKIM keys configured (run generate-dkim-key)."})
            return
        event.set_results(records)


if __name__ == "__main__":  # pragma: nocover
    ops.main(EximCharm)
