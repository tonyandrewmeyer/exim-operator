# Copyright 2026 Tony Meyer
# See LICENSE file for licensing details.

"""Manage an Exim installation on the local machine.

This module holds all knowledge about *how* to operate Exim on
Ubuntu — package names, file locations, command invocations, config
validation — with no charming concerns, so it can be tested and reused
outside a charm.
"""

import base64
import grp
import logging
import os
import pathlib
import pwd
import re
import shutil
import subprocess
import tempfile
from datetime import datetime, timedelta, timezone

import jinja2
from charms.operator_libs_linux.v0 import apt
from charms.operator_libs_linux.v1 import systemd
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID

logger = logging.getLogger(__name__)

# spf-tools-perl provides spfquery.mail-spf-perl for the SPF ACL checks
# (Ubuntu's Exim is not built with native SPF support).
PACKAGES = ["exim4-daemon-heavy", "exim4-base", "spf-tools-perl"]
SERVICE = "exim4"
EXPORTER_SERVICE = "exim-exporter"
EXPORTER_PORT = 9636

EXIM = "/usr/sbin/exim4"
CONFIG_DIR = pathlib.Path("/etc/exim4")
CONFIG_FILE = CONFIG_DIR / "exim4.conf"  # first in Exim's compiled search path
DEFAULTS_FILE = pathlib.Path("/etc/default/exim4")
ALIASES_FILE = pathlib.Path("/etc/aliases")
TLS_DIR = CONFIG_DIR / "tls"
TLS_CERT = TLS_DIR / "server.crt"
TLS_KEY = TLS_DIR / "server.key"
DKIM_DIR = CONFIG_DIR / "dkim"
SMARTHOST_AUTH_FILE = CONFIG_DIR / "smarthost.auth"
SUBMISSION_PASSWD_FILE = CONFIG_DIR / "submission.passwd"
DELIVERY_ROUTES_FILE = CONFIG_DIR / "delivery.routes"
LOG_DIR = pathlib.Path("/var/log/exim4")
MAINLOG = LOG_DIR / "mainlog"
PANICLOG = LOG_DIR / "paniclog"
SPOOL_DIR = pathlib.Path("/var/spool/exim4")

EXPORTER_BIN = pathlib.Path("/usr/local/bin/exim-exporter")
EXPORTER_UNIT = pathlib.Path("/etc/systemd/system/exim-exporter.service")

EXIM_USER = "Debian-exim"
EXIM_GROUP = "Debian-exim"

_TEMPLATES = pathlib.Path(__file__).parent / "templates"
_FILES = pathlib.Path(__file__).parent / "files"


class EximError(Exception):
    """An Exim operation failed."""


class ConfigError(EximError):
    """A rendered configuration failed Exim's own validation."""


def _run(args: list[str], check: bool = True, input_text: str | None = None) -> str:
    """Run a command, returning stdout; raise EximError on failure."""
    try:
        result = subprocess.run(
            args, capture_output=True, text=True, check=check, input=input_text, timeout=300
        )
    except subprocess.CalledProcessError as e:
        raise EximError(f"{args[0]} failed: {e.stderr.strip() or e.stdout.strip()}") from e
    except subprocess.TimeoutExpired as e:
        raise EximError(f"{args[0]} timed out") from e
    except FileNotFoundError as e:
        # Exim is not installed (yet); callers treat this like any failure.
        raise EximError(f"{args[0]} not found") from e
    return result.stdout


# --------------------------------------------------------------------
# Installation and services
# --------------------------------------------------------------------


def install() -> None:
    """Install Exim and set up the supporting filesystem layout."""
    apt.update()
    apt.add_package(PACKAGES)
    uid = pwd.getpwnam(EXIM_USER).pw_uid
    gid = grp.getgrnam(EXIM_GROUP).gr_gid
    for directory in (TLS_DIR, DKIM_DIR):
        directory.mkdir(mode=0o750, exist_ok=True)
        os.chown(directory, 0, gid)
    # The spool may be Juju-managed storage mounted before the package
    # was installed; make sure Exim owns it.
    if SPOOL_DIR.exists() and SPOOL_DIR.stat().st_uid != uid:
        os.chown(SPOOL_DIR, uid, gid)
    ensure_aliases()


def get_version() -> str | None:
    """Return the installed Exim version, e.g. '4.97'."""
    try:
        out = _run([EXIM, "-bV"], check=False)
    except EximError:
        return None
    match = re.search(r"Exim version (\S+)", out)
    return match.group(1) if match else None


def is_running() -> bool:
    """Report whether the Exim daemon is active."""
    return systemd.service_running(SERVICE)


def restart() -> None:
    """Restart the Exim daemon."""
    systemd.service_restart(SERVICE)


def stop() -> None:
    """Stop the Exim daemon."""
    systemd.service_stop(SERVICE)


def start() -> None:
    """Start the Exim daemon (and enable it at boot)."""
    systemd.service_resume(SERVICE)
    if not systemd.service_running(SERVICE):
        systemd.service_start(SERVICE)


# --------------------------------------------------------------------
# Configuration
# --------------------------------------------------------------------


def render_config(context: dict) -> str:
    """Render the Exim configuration from the charm's template."""
    env = jinja2.Environment(
        loader=jinja2.FileSystemLoader(_TEMPLATES),
        undefined=jinja2.StrictUndefined,
        keep_trailing_newline=True,
        autoescape=False,  # noqa: S701 - not HTML; Exim config text
    )
    return env.get_template("exim4.conf.j2").render(**context)


def validate_config(text: str) -> None:
    """Ask Exim itself whether a configuration parses.

    Raises ConfigError with Exim's diagnostic if it does not. This is
    the day-2 golden rule: never install a config the daemon will
    refuse to boot with.
    """
    CONFIG_DIR.mkdir(exist_ok=True)
    with tempfile.NamedTemporaryFile(
        "w", dir=CONFIG_DIR, prefix=".exim4.conf.check-", suffix=".tmp", delete=False
    ) as f:
        f.write(text)
        tmp = pathlib.Path(f.name)
    try:
        result = subprocess.run(
            [EXIM, "-C", str(tmp), "-bV"], capture_output=True, text=True, timeout=60
        )
        if result.returncode != 0:
            raise ConfigError(result.stderr.strip() or result.stdout.strip())
    finally:
        tmp.unlink(missing_ok=True)


def apply_config(text: str) -> bool:
    """Validate and install the configuration; return True if changed."""
    if CONFIG_FILE.exists() and CONFIG_FILE.read_text() == text:
        return False
    validate_config(text)
    with tempfile.NamedTemporaryFile(
        "w", dir=CONFIG_DIR, prefix=".exim4.conf.new-", delete=False
    ) as f:
        f.write(text)
        tmp = pathlib.Path(f.name)
    tmp.chmod(0o644)
    tmp.rename(CONFIG_FILE)
    return True


def write_defaults(queue_run_interval: str) -> bool:
    """Write /etc/default/exim4 (queue runner cadence); True if changed."""
    content = (
        "# Managed by the exim Juju charm - do not edit.\n"
        "QUEUERUNNER='combined'\n"
        f"QUEUEINTERVAL='{queue_run_interval}'\n"
    )
    if DEFAULTS_FILE.exists() and DEFAULTS_FILE.read_text() == content:
        return False
    DEFAULTS_FILE.write_text(content)
    return True


def ensure_aliases() -> None:
    """Make sure /etc/aliases exists and routes postmaster somewhere.

    RFC 5321 requires a working postmaster address; mail to root should
    be redirected by the operator to a monitored mailbox.
    """
    lines = ALIASES_FILE.read_text().splitlines() if ALIASES_FILE.exists() else []
    names = {line.split(":", 1)[0].strip() for line in lines if ":" in line}
    additions = []
    if "postmaster" not in names:
        additions.append("postmaster: root")
    if "mailer-daemon" not in names:
        additions.append("mailer-daemon: postmaster")
    if additions:
        with ALIASES_FILE.open("a") as f:
            f.write("\n".join(additions) + "\n")


def write_smarthost_auth(username: str, password: str) -> None:
    """Store smarthost credentials, readable only by root and Exim."""
    if ":" in username or "\n" in username:
        raise EximError("smarthost username must not contain ':' or newlines")
    if "\n" in password:
        raise EximError("smarthost password must not contain newlines")
    gid = grp.getgrnam(EXIM_GROUP).gr_gid
    fd = os.open(SMARTHOST_AUTH_FILE, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o640)
    with os.fdopen(fd, "w") as f:
        f.write(f"user: {username}\npass: {password}\n")
    os.chown(SMARTHOST_AUTH_FILE, 0, gid)


def remove_smarthost_auth() -> None:
    """Remove stored smarthost credentials."""
    SMARTHOST_AUTH_FILE.unlink(missing_ok=True)


def parse_submission_users(text: str) -> list[tuple[str, str]]:
    """Parse "username:password" lines; raise EximError on bad input."""
    users = []
    for lineno, line in enumerate(text.splitlines(), 1):
        line = line.strip()
        if not line:
            continue
        username, sep, password = line.partition(":")
        username = username.strip()
        if not sep or not username or not password:
            raise EximError(f"submission users line {lineno} is not 'username:password'")
        if not re.fullmatch(r"[A-Za-z0-9@._-]+", username):
            raise EximError(f"invalid submission username on line {lineno}")
        users.append((username, password))
    if not users:
        raise EximError("submission users secret contains no users")
    return users


def write_submission_users(users: list[tuple[str, str]]) -> None:
    """Store submission AUTH credentials, readable only by root and Exim."""
    gid = grp.getgrnam(EXIM_GROUP).gr_gid
    content = "".join(f"{u}: {p}\n" for u, p in users)
    fd = os.open(SUBMISSION_PASSWD_FILE, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o640)
    with os.fdopen(fd, "w") as f:
        f.write(content)
    os.chown(SUBMISSION_PASSWD_FILE, 0, gid)


def remove_submission_users() -> None:
    """Remove stored submission AUTH credentials."""
    SUBMISSION_PASSWD_FILE.unlink(missing_ok=True)


def write_delivery_routes(routes: dict[str, str]) -> bool:
    """Write the per-domain routing table (lsearch format); True if changed.

    The keys are domains and the values Exim host lists, consumed by
    the delivery_routes router's lsearch lookup.
    """
    content = "# Managed by the exim Juju charm - do not edit.\n"
    content += "".join(f"{domain}: {hosts}\n" for domain, hosts in sorted(routes.items()))
    if DELIVERY_ROUTES_FILE.exists() and DELIVERY_ROUTES_FILE.read_text() == content:
        return False
    DELIVERY_ROUTES_FILE.write_text(content)
    DELIVERY_ROUTES_FILE.chmod(0o644)
    return True


def remove_delivery_routes() -> bool:
    """Remove the per-domain routing table; True if it existed."""
    if not DELIVERY_ROUTES_FILE.exists():
        return False
    DELIVERY_ROUTES_FILE.unlink()
    return True


# --------------------------------------------------------------------
# TLS
# --------------------------------------------------------------------


def write_tls(cert_pem: str, key_pem: str) -> bool:
    """Install a certificate (with chain) and key; True if changed."""
    changed = False
    gid = grp.getgrnam(EXIM_GROUP).gr_gid
    for path, content, mode in ((TLS_CERT, cert_pem, 0o644), (TLS_KEY, key_pem, 0o640)):
        if path.exists() and path.read_text() == content:
            continue
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, mode)
        with os.fdopen(fd, "w") as f:
            f.write(content)
        os.chmod(path, mode)
        os.chown(path, 0, gid)
        changed = True
    return changed


def ensure_self_signed_tls(hostname: str) -> bool:
    """Generate a self-signed certificate if none is present.

    Opportunistic STARTTLS with a self-signed certificate is the
    baseline for MTA-to-MTA traffic; a real certificate arrives via the
    tls-certificates relation. Returns True if a certificate was made.
    """
    if TLS_CERT.exists() and TLS_KEY.exists():
        return False
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, hostname)])
    now = datetime.now(timezone.utc)
    cert = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now)
        .not_valid_after(now + timedelta(days=3650))
        .add_extension(x509.SubjectAlternativeName([x509.DNSName(hostname)]), critical=False)
        .sign(key, hashes.SHA256())
    )
    write_tls(
        cert.public_bytes(serialization.Encoding.PEM).decode(),
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.TraditionalOpenSSL,
            serialization.NoEncryption(),
        ).decode(),
    )
    return True


# --------------------------------------------------------------------
# DKIM
# --------------------------------------------------------------------


def generate_dkim_key(bits: int = 2048) -> str:
    """Generate a new RSA private key in PEM form for DKIM signing."""
    key = rsa.generate_private_key(public_exponent=65537, key_size=bits)
    return key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.TraditionalOpenSSL,
        serialization.NoEncryption(),
    ).decode()


def write_dkim_key(domain: str, key_pem: str) -> bool:
    """Install a DKIM private key for a domain; True if changed."""
    if not re.fullmatch(r"[a-z0-9.-]+", domain):
        raise EximError(f"invalid DKIM domain name: {domain!r}")
    path = DKIM_DIR / f"{domain}.key"
    if path.exists() and path.read_text() == key_pem:
        return False
    gid = grp.getgrnam(EXIM_GROUP).gr_gid
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o640)
    with os.fdopen(fd, "w") as f:
        f.write(key_pem)
    os.chown(path, 0, gid)
    return True


def dkim_domains_with_keys() -> list[str]:
    """Return the domains that have a DKIM key installed."""
    if not DKIM_DIR.exists():
        return []
    return sorted(p.name[: -len(".key")] for p in DKIM_DIR.glob("*.key"))


def dkim_dns_record(domain: str, selector: str) -> tuple[str, str]:
    """Return (record name, record value) for a domain's DKIM TXT record."""
    key_pem = (DKIM_DIR / f"{domain}.key").read_bytes()
    key = serialization.load_pem_private_key(key_pem, password=None)
    pub = key.public_key().public_bytes(
        serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo
    )
    encoded = base64.b64encode(pub).decode()
    return f"{selector}._domainkey.{domain}", f"v=DKIM1; k=rsa; p={encoded}"


# --------------------------------------------------------------------
# Queue operations (day 2)
# --------------------------------------------------------------------

_TIME_UNITS = {"s": 1, "m": 60, "h": 3600, "d": 86400, "w": 604800}


def parse_exim_time(value: str) -> int:
    """Convert an Exim-style time ('1d', '4h30m', '600') to seconds."""
    value = value.strip()
    if value.isdigit():
        return int(value)
    if not re.fullmatch(r"(\d+[smhdw])+", value):
        raise EximError(f"cannot parse time value: {value!r}")
    total = 0
    for amount, unit in re.findall(r"(\d+)([smhdw])", value):
        total += int(amount) * _TIME_UNITS[unit]
    return total


def queue_length() -> int:
    """Return the number of messages in the queue (exim -bpc)."""
    return int(_run([EXIM, "-bpc"]).strip())


def queue_summary() -> str:
    """Summarise the queue by destination domain (exiqsumm)."""
    listing = _run([EXIM, "-bp"])
    if not listing.strip():
        return "The queue is empty."
    return _run(["/usr/sbin/exiqsumm"], input_text=listing)


def queue_list(frozen_only: bool = False, older_than: str = "") -> str:
    """List queued messages (exim -bp, or exiqgrep when filtering).

    exiqgrep requires at least one selection criterion, so the
    unfiltered listing comes straight from exim -bp.
    """
    if not frozen_only and not older_than:
        out = _run([EXIM, "-bp"])
        return out if out.strip() else "The queue is empty."
    args = ["/usr/sbin/exiqgrep", "-b"]
    if frozen_only:
        args.append("-z")
    if older_than:
        args.extend(["-o", str(parse_exim_time(older_than))])
    out = _run(args)
    return out if out.strip() else "No matching messages in the queue."


_MSGID_RE = re.compile(r"^[A-Za-z0-9-]{10,23}$")


def _valid_msgid(message_id: str) -> str:
    if not _MSGID_RE.match(message_id):
        raise EximError(f"not a valid Exim message ID: {message_id!r}")
    return message_id


def flush_queue(force: bool = False, message_id: str = "") -> str:
    """Start a queue run, optionally forced or for a single message."""
    if message_id:
        # -M forces a delivery attempt regardless of retry times or
        # frozen state; -Mc respects them.
        args = [EXIM, "-v", "-M" if force else "-Mc", _valid_msgid(message_id)]
    else:
        # -qff also attempts frozen messages and ignores retry times.
        args = [EXIM, "-v", "-qff" if force else "-q"]
    try:
        result = subprocess.run(args, capture_output=True, text=True, timeout=300)
    except subprocess.TimeoutExpired as e:
        raise EximError(f"{args[0]} timed out") from e
    # Exim's -v progress goes to stderr; include it in the report.
    return result.stdout + result.stderr or "Queue run completed (no output)."


def freeze_message(message_id: str) -> str:
    """Freeze a queued message (exim -Mf)."""
    return _run([EXIM, "-Mf", _valid_msgid(message_id)])


def thaw_message(message_id: str) -> str:
    """Thaw a frozen message (exim -Mt)."""
    return _run([EXIM, "-Mt", _valid_msgid(message_id)])


def remove_message(message_id: str) -> str:
    """Remove a message from the queue without bouncing (exim -Mrm)."""
    return _run([EXIM, "-Mrm", _valid_msgid(message_id)])


def test_routing(address: str) -> str:
    """Show how an address would be routed (exim -bt)."""
    if address.startswith("-"):
        raise EximError("address must not start with '-'")
    result = subprocess.run([EXIM, "-bt", address], capture_output=True, text=True, timeout=60)
    # -bt exits 1 for undeliverable addresses; that is still a useful answer.
    return result.stdout + result.stderr


def check_config() -> str:
    """Validate the live configuration and report version info."""
    result = subprocess.run([EXIM, "-bV"], capture_output=True, text=True, timeout=60)
    if result.returncode != 0:
        raise ConfigError(result.stderr.strip() or result.stdout.strip())
    return result.stdout


def mail_stats() -> str:
    """Produce an eximstats report from the current main log."""
    if not MAINLOG.exists() or MAINLOG.stat().st_size == 0:
        return "No mainlog data yet."
    return _run(["/usr/sbin/eximstats", str(MAINLOG)])


def read_paniclog() -> str:
    """Return the paniclog contents ('' if absent or empty)."""
    if not PANICLOG.exists():
        return ""
    return PANICLOG.read_text()


def clear_paniclog() -> None:
    """Truncate the paniclog (acknowledge its entries)."""
    if PANICLOG.exists():
        PANICLOG.write_text("")


# --------------------------------------------------------------------
# Metrics exporter
# --------------------------------------------------------------------


def install_exporter() -> None:
    """Install and start the Prometheus metrics exporter."""
    source = (_FILES / "exim_exporter.py").read_text()
    code_changed = not EXPORTER_BIN.exists() or EXPORTER_BIN.read_text() != source
    if code_changed:
        shutil.copy(_FILES / "exim_exporter.py", EXPORTER_BIN)
    EXPORTER_BIN.chmod(0o755)
    unit = f"""\
[Unit]
Description=Prometheus exporter for Exim queue and health metrics
After=network.target

[Service]
ExecStart=/usr/bin/python3 {EXPORTER_BIN}
Restart=on-failure
RestartSec=5
# Needs root to run exim -bp and read the paniclog.
User=root
NoNewPrivileges=yes
ProtectHome=yes
PrivateTmp=yes

[Install]
WantedBy=multi-user.target
"""
    if not EXPORTER_UNIT.exists() or EXPORTER_UNIT.read_text() != unit:
        EXPORTER_UNIT.write_text(unit)
        systemd.daemon_reload()
    systemd.service_resume(EXPORTER_SERVICE)
    if code_changed:
        systemd.service_restart(EXPORTER_SERVICE)
    elif not systemd.service_running(EXPORTER_SERVICE):
        systemd.service_start(EXPORTER_SERVICE)
