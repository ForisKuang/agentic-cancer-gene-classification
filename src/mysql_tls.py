"""Optional verified TLS for ACGC's MySQL (aiomysql) connections.

Enabled by either trigger (see ``resolve_mysql_tls``, the single place that
decides):

- ``sslMode=VERIFY_IDENTITY`` (or ``VERIFY_CA``/``REQUIRED``, or the legacy
  ``useSSL=true``/``requireSSL=true``) in the query string of DB_URL, using the
  RDS global bundle baked into the image at ``DEFAULT_MYSQL_SSL_CA``; or
- MYSQL_SSL_CA (a PEM CA bundle path), which also picks the bundle and wins
  over anything the URL says.

Neither set, nothing changes: ``mysql_connection_kwargs`` adds no ``ssl`` kwarg
and ``create_mysql_pool`` is exactly ``aiomysql.create_pool`` with the default
Pool/Connection classes, so local docker-compose and CI's mysql:8 keep their
plaintext connections.

Enabled, every connection uses an ``ssl.create_default_context`` built from that
bundle (CERT_REQUIRED + hostname check against the configured host). aiomysql
only upgrades to TLS when the server's greeting advertises CLIENT.SSL and
otherwise carries on, authenticating and querying in plaintext. So pools are
built from:

- ``TLSRequiredConnection``: rejects a greeting without CLIENT.SSL with
  MySQLTLSError *before any authentication data is written*, and re-checks
  that the transport is TLS once connected. Both run inside ``_connect()``, the
  one path aiomysql uses to open a connection, including in-place reconnects
  from ``ping(reconnect=True)``.
- ``TLSPool``: an aiomysql Pool whose connections (startup, growth, recycle)
  are all ``TLSRequiredConnection``.

No aiomysql module state is patched. ``verify_pool_tls`` additionally confirms
server-side at pool creation that the session is encrypted.
"""
from __future__ import annotations

import asyncio
import functools
import ipaddress
import logging
import re
import ssl
from dataclasses import dataclass
from typing import Any, Dict, Mapping, Optional, Tuple
from urllib.parse import unquote

import aiomysql
from pymysql.constants import CLIENT

logger = logging.getLogger(__name__)


# The Amazon RDS global CA bundle baked into the image by the Dockerfile. Used
# when DB_URL requests TLS and MYSQL_SSL_CA does not name another bundle.
DEFAULT_MYSQL_SSL_CA = "/app/certs/rds-global-bundle.pem"

# Prefix for TLS error messages: TLS can be required by either trigger.
_TLS_REQUIRED = "MySQL TLS is required (MYSQL_SSL_CA or DB_URL sslMode)"


class MySQLTLSError(RuntimeError):
    """MySQL TLS is required but could not be configured or was not in effect."""


class MySQLURLError(ValueError):
    """DB_URL is malformed or carries a connection parameter ACGC can't honour."""


def build_ssl_context(ca_path: str, source: Optional[str] = None) -> ssl.SSLContext:
    """A verifying client context (CERT_REQUIRED, check_hostname) trusting ``ca_path``.

    Raises MySQLTLSError if the bundle is missing, unreadable or not a CA bundle,
    so a misconfiguration fails at pool creation instead of falling back to
    plaintext. ``source`` says why TLS is on, for the error message.
    """
    try:
        context = ssl.create_default_context(cafile=ca_path)
    except (OSError, ssl.SSLError) as exc:
        label = source or f"MYSQL_SSL_CA={ca_path!r}"
        raise MySQLTLSError(
            f"{label}: CA bundle {ca_path!r} could not be loaded: {exc}"
        ) from exc
    # create_default_context already sets these; asserted so a future default
    # change can't quietly weaken verification.
    context.verify_mode = ssl.CERT_REQUIRED
    context.check_hostname = True
    return context


def mysql_tls_kwargs(ca_path: str) -> Dict[str, Any]:
    """The ``ssl`` connection kwarg for MYSQL_SSL_CA, or ``{}`` when it is empty.

    Built once per pool (the context is shared by every connection the pool
    opens), not per query. Pass the result to ``create_mysql_pool``: a plain
    ``aiomysql.create_pool``/``connect`` would use the context but would not
    refuse a server that doesn't offer TLS.
    """
    if not ca_path:
        return {}
    return {"ssl": build_ssl_context(ca_path)}


# --- DB_URL (jdbc:mysql://) parsing and the effective TLS decision ------------

_JDBC_PREFIX = "jdbc:mysql://"

# Connector/J sslMode values (case-insensitive) -> whether ACGC enables TLS.
# Every "on" value gets full certificate + hostname verification: REQUIRED and
# VERIFY_CA are deliberately upgraded, since encrypting without verifying the
# server is not offered. PREFERRED does NOT encrypt (no opportunistic TLS).
_SSL_MODES = {
    "VERIFY_IDENTITY": True,
    "VERIFY_CA": True,
    "REQUIRED": True,
    "PREFERRED": False,
    "DISABLED": False,
}

_TRUE = frozenset({"true", "yes"})
_FALSE = frozenset({"false", "no"})

# Shapes for the values of ignored parameters, so a value can never smuggle in
# another parameter (no ';', '&', '=', '#', spaces...).
# re.ASCII: without it, IGNORECASE would let e.g. U+017F (long s) match "s".
_BOOL_VALUE = re.compile(r"true|false|yes|no", re.IGNORECASE | re.ASCII)
_INT_VALUE = re.compile(r"[0-9]{1,9}")
_TOKEN_VALUE = re.compile(r"[A-Za-z0-9_+\-/.:]{1,64}")

# Harmless Connector/J parameters often present in shared URLs; ignored with a
# warning once their value has the expected shape. Keep this small: anything
# that changes security or authentication must be honoured or rejected, never
# listed here. Lower-cased name -> value shape.
# - characterEncoding/useUnicode: aiomysql negotiates its own charset; ACGC's
#   tables declare utf8mb4 themselves.
# - serverTimezone: ACGC converts every datetime to UTC itself.
# - connectTimeout/autoReconnect: aiomysql has its own connect timeout, and the
#   pools replace dead connections (pool_recycle, reconnect on acquire).
IGNORED_DB_URL_PARAMS: Dict[str, "re.Pattern[str]"] = {
    "characterencoding": _TOKEN_VALUE,
    "useunicode": _BOOL_VALUE,
    "servertimezone": _TOKEN_VALUE,
    "connecttimeout": _INT_VALUE,
    "autoreconnect": _BOOL_VALUE,
}

# Honoured TLS / authentication parameters (lower-cased).
_TLS_PARAMS = frozenset({"sslmode", "usessl", "requiressl", "verifyservercertificate"})
_PUBLIC_KEY_RETRIEVAL = "allowpublickeyretrieval"
# Credentials never belong in DB_URL (it is logged/shared as a connection string).
_CREDENTIAL_PARAMS = frozenset({"user", "password", "password1", "password2", "password3"})


def _is_security_param(key: str) -> bool:
    return (
        key.startswith(("ssl", "trust", "clientcertificate", "tls", "enabledtls", "enabledssl"))
        or key in _TLS_PARAMS
        or key == _PUBLIC_KEY_RETRIEVAL
        or key in _CREDENTIAL_PARAMS
    )


# Every parameter name ACGC recognises (lower-cased). Only these may ever appear
# in a message, log line or repr: any other name could be (part of) a secret,
# e.g. "?demo-secret=x", so it is rejected with fixed text that repeats nothing.
KNOWN_DB_URL_PARAMS = frozenset(
    _TLS_PARAMS | {_PUBLIC_KEY_RETRIEVAL} | _CREDENTIAL_PARAMS | set(IGNORED_DB_URL_PARAMS)
)

# Strict, ASCII-only syntax for everything taken from DB_URL. Anything else is
# rejected with a fixed message that echoes nothing (DB_URL may embed secrets,
# and a decoded key could carry a newline into the logs). Names are ASCII
# letters/digits only, never percent-decoded.
_PARAM_NAME = re.compile(r"[A-Za-z][A-Za-z0-9]{0,63}", re.ASCII)
_DNS_LABEL = r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?"
_HOSTNAME = re.compile(rf"{_DNS_LABEL}(?:\.{_DNS_LABEL})*\.?", re.ASCII)
_IPV6_CHARS = re.compile(r"[0-9A-Fa-f:.]{2,45}", re.ASCII)
_PORT = re.compile(r"[0-9]{1,5}", re.ASCII)
_DATABASE = re.compile(r"[A-Za-z0-9_$-]{0,64}", re.ASCII)


def _ascii_lower(value: str) -> str:
    """Lower-case over ASCII only; non-ASCII text is refused (never echoed)."""
    if not value.isascii():
        raise _url_error("has a parameter value with non-ASCII characters")
    return value.lower()


@dataclass(frozen=True)
class JdbcMySQLUrl:
    host: str
    port: int
    database: str
    # (lower-cased key, value) pairs from the query string; values are
    # percent-decoded, keys are syntax-checked and never percent-encoded.
    params: Tuple[Tuple[str, str], ...]

    def __repr__(self) -> str:
        # Values are redacted: they may be secrets (e.g. a stray password=).
        # Only recognised names are shown; parse_jdbc_mysql_url never builds
        # one with other names, but a hand-built instance must not leak either.
        known = [key for key, _ in self.params if key in KNOWN_DB_URL_PARAMS]
        other = len(self.params) - len(known)
        names = ", ".join(known + ([f"{other} unrecognised"] if other else []))
        return (
            f"JdbcMySQLUrl(host={self.host!r}, port={self.port}, "
            f"database={self.database!r}, params=[{names}] (values redacted))"
        )

    __str__ = __repr__


def _url_error(problem: str) -> MySQLURLError:
    # Never include the URL, a parameter value, userinfo or an unrecognised
    # parameter name: DB_URL may embed credentials, and these messages end up
    # in logs. Only fixed text and names from KNOWN_DB_URL_PARAMS may be
    # interpolated. Never raise one inside an ``except`` block either: the
    # caught exception (which may quote the input) would ride along as
    # __context__.
    return MySQLURLError(f"DB_URL {problem}")


def _unsupported_params_error(names) -> MySQLURLError:
    """Fixed text for unrecognised/malformed names; ``names`` are not echoed."""
    security = any(_PARAM_NAME.fullmatch(name) and _is_security_param(name.lower())
                   for name in names)
    hint = (
        " (it looks like a TLS/certificate option ACGC does not support: TLS is set "
        "with sslMode, and a custom CA bundle with MYSQL_SSL_CA; security-relevant "
        "options are never ignored)"
        if security else ""
    )
    return _url_error(
        f"contains an unsupported or malformed query parameter{hint}. Supported: "
        "sslMode, useSSL, requireSSL, verifyServerCertificate=true, "
        "allowPublicKeyRetrieval (with TLS on); ignored: "
        f"{', '.join(sorted(IGNORED_DB_URL_PARAMS))}"
    )


def _parse_host(host: str) -> str:
    if host.startswith("[") and host.endswith("]"):
        # Hex digits, ':' and '.' only: IPv6Address would accept a "%scope".
        if not _IPV6_CHARS.fullmatch(host[1:-1]):
            raise _url_error("has an invalid bracketed IPv6 host")
        address = None
        try:
            address = ipaddress.IPv6Address(host[1:-1])
        except ValueError:
            pass  # raised below, outside the handler, so nothing is chained
        if address is None:
            raise _url_error("has an invalid bracketed IPv6 host")
        return str(address)
    if not host:
        raise _url_error("is missing a host: expected jdbc:mysql://host:port")
    if len(host) > 253 or not _HOSTNAME.fullmatch(host):
        raise _url_error(
            "has an invalid host: expected a DNS hostname, an IPv4 address or a "
            "bracketed IPv6 address (no percent-encoding)"
        )
    return host


def parse_jdbc_mysql_url(url: str) -> JdbcMySQLUrl:
    """Split ``jdbc:mysql://host:port[/db][?k=v&...]`` into host, port, db and params.

    Strict and ASCII-only. Rejects (with fixed messages that never echo the
    URL, a value or userinfo): another scheme; whitespace, control or
    non-ASCII characters; userinfo (``user:pass@``); a fragment (``#``); ``;``
    in the query; several hosts; a host that isn't a DNS name, IPv4 address or
    bracketed IPv6 address; a bad port or database name; query segments that
    are not ``name=value``; and parameter names that are percent-encoded or
    not ``[A-Za-z][A-Za-z0-9]*``, or that ACGC doesn't recognise
    (``KNOWN_DB_URL_PARAMS``; such a name is never echoed); and decoded values
    with non-ASCII or control characters. A bracketed IPv6 literal is
    unbracketed. Whether recognised params are acceptable together is
    ``db_url_tls_request``'s job.
    """
    if not url.startswith(_JDBC_PREFIX):
        raise _url_error("has an unsupported scheme. Expected a jdbc:mysql:// URL")
    if not url.isascii() or any(c.isspace() or not c.isprintable() for c in url):
        raise _url_error("contains whitespace, control or non-ASCII characters")
    if "#" in url:
        raise _url_error("must not contain a fragment ('#')")
    rest, _, query = url[len(_JDBC_PREFIX):].partition("?")
    authority, _, database = rest.partition("/")
    if "@" in authority:
        raise _url_error(
            "must not contain credentials (user[:password]@); set DB_USERNAME/DB_PASSWORD "
            "(or MYSQL_USER/MYSQL_PASSWORD) instead"
        )
    if "," in authority:
        raise _url_error("must name a single host (multi-host URLs are not supported)")
    host, sep, port = authority.rpartition(":")
    if not sep:
        raise _url_error("is missing port: expected jdbc:mysql://host:port")
    if not host.startswith("[") and ":" in host:
        raise _url_error("has an invalid host: an IPv6 address must be in brackets")
    host = _parse_host(host)
    if not _PORT.fullmatch(port) or not 0 < int(port) < 65536:
        raise _url_error("has an invalid port: expected 1-65535")
    if not _DATABASE.fullmatch(database):
        raise _url_error(
            "has an invalid database path: expected letters, digits, '_', '$' or '-'"
        )
    if ";" in query:
        raise _url_error(
            "query must not contain ';' (separate parameters with '&')"
        )
    params = []
    rejected = []
    for segment in query.split("&"):
        if not segment:
            continue
        key, eq, value = segment.partition("=")
        if not eq or not key:
            raise _url_error("has a query parameter that is not of the form name=value")
        # Checked before the name is used anywhere, and never echoed unless it
        # is a recognised name. No percent-decoding of names: "password%3Dx"
        # must not become a new name.
        if not _PARAM_NAME.fullmatch(key) or key.lower() not in KNOWN_DB_URL_PARAMS:
            rejected.append(key)
            continue
        decoded = unquote(value)
        if not decoded.isascii() or not decoded.isprintable():
            raise _url_error("has a parameter value with non-ASCII or control characters")
        params.append((key.lower(), decoded))
    if rejected:
        raise _unsupported_params_error(rejected)
    return JdbcMySQLUrl(host=host, port=int(port), database=database, params=tuple(params))


def _bool_param(name: str, value: str) -> bool:
    lowered = _ascii_lower(value)
    if lowered in _TRUE:
        return True
    if lowered in _FALSE:
        return False
    raise _url_error(f"{name} has an unsupported value; expected true or false")


@dataclass(frozen=True)
class DbUrlTLSRequest:
    """What DB_URL's query string says about TLS.

    ``enabled`` is None when the URL says nothing about TLS; ``reason`` names
    the parameter that decided it (e.g. "DB_URL sslMode=VERIFY_IDENTITY", only
    ever a canonical value, never the raw text). ``public_key_retrieval`` is
    True when allowPublicKeyRetrieval was given, which ``resolve_mysql_tls``
    only accepts with TLS on.
    """

    enabled: Optional[bool]
    reason: str = ""
    public_key_retrieval: bool = False


def db_url_tls_request(params: Tuple[Tuple[str, str], ...]) -> DbUrlTLSRequest:
    """Validate DB_URL's parameters and return its TLS request.

    - sslMode (case-insensitive name and value): VERIFY_IDENTITY, VERIFY_CA,
      REQUIRED -> TLS with full verification; DISABLED, PREFERRED -> no TLS;
      anything else -> MySQLURLError.
    - Legacy useSSL=true / requireSSL=true / verifyServerCertificate=true ->
      as VERIFY_IDENTITY; useSSL=false -> no TLS; requireSSL=false expresses
      nothing; verifyServerCertificate=false is rejected (no
      encrypt-without-verify mode).
    - If sslMode, useSSL, requireSSL and verifyServerCertificate disagree on
      TLS on/off -> MySQLURLError (fail loudly rather than guess).
    - allowPublicKeyRetrieval (true or false) is recorded for
      ``resolve_mysql_tls``, which accepts it only with TLS on.
    - user/password -> MySQLURLError (credentials don't belong in DB_URL).
    - The same parameter twice with different values -> MySQLURLError.
    - IGNORED_DB_URL_PARAMS with a value of the expected shape are logged and
      ignored; any other parameter -> MySQLURLError with fixed text (an
      unrecognised name is never echoed).

    Error messages carry recognised parameter names and fixed text only,
    never values.
    """
    unknown = [key for key, _ in params if key not in KNOWN_DB_URL_PARAMS]
    if unknown:
        # Direct callers may pass anything; never echo an unrecognised name.
        raise _unsupported_params_error(unknown)
    seen: Dict[str, str] = {}
    for key, value in params:
        if key in seen and _ascii_lower(seen[key]) != _ascii_lower(value):
            raise _url_error(f"sets {key!r} more than once with different values")
        seen[key] = value

    credentials = sorted(key for key in seen if key in _CREDENTIAL_PARAMS)
    if credentials:
        raise _url_error(
            f"must not carry credentials ({', '.join(credentials)}); set "
            "DB_USERNAME/DB_PASSWORD (or MYSQL_USER/MYSQL_PASSWORD) instead"
        )

    opinions = []  # (enabled, parameter name, canonical reason)
    ignored = []
    public_key_retrieval = False
    for key, value in seen.items():
        if key == "sslmode":
            mode = _ascii_lower(value).upper()
            if mode not in _SSL_MODES:
                raise _url_error(
                    f"sslMode has an unsupported value; expected one of {', '.join(_SSL_MODES)}"
                )
            opinions.append((_SSL_MODES[mode], "sslMode", f"DB_URL sslMode={mode}"))
        elif key == "usessl":
            on = _bool_param("useSSL", value)
            opinions.append((on, "useSSL", f"DB_URL useSSL={'true' if on else 'false'}"))
        elif key == "requiressl":
            if _bool_param("requireSSL", value):
                opinions.append((True, "requireSSL", "DB_URL requireSSL=true"))
        elif key == "verifyservercertificate":
            if not _bool_param("verifyServerCertificate", value):
                raise _url_error(
                    "verifyServerCertificate=false is not supported: ACGC never encrypts "
                    "without verifying the server certificate"
                )
            # Asking for certificate verification is asking for TLS: treat it
            # as a trigger (Connector/J would silently stay plaintext here).
            opinions.append(
                (True, "verifyServerCertificate", "DB_URL verifyServerCertificate=true")
            )
        elif key == _PUBLIC_KEY_RETRIEVAL:
            _bool_param("allowPublicKeyRetrieval", value)
            public_key_retrieval = True
        elif key in IGNORED_DB_URL_PARAMS:
            if not IGNORED_DB_URL_PARAMS[key].fullmatch(value):
                raise _url_error(f"parameter {key!r} has a value of an unexpected shape")
            ignored.append(key)

    if ignored:
        logger.warning("Ignoring DB_URL connection parameter(s) with no effect in ACGC: %s",
                       ", ".join(ignored))

    if not opinions:
        return DbUrlTLSRequest(enabled=None, public_key_retrieval=public_key_retrieval)
    if len({enabled for enabled, _, _ in opinions}) > 1:
        raise _url_error(
            "TLS parameters conflict: " + ", ".join(name for _, name, _ in opinions)
        )
    enabled = opinions[0][0]
    # Prefer naming sslMode when present.
    reason = next((r for _, name, r in opinions if name == "sslMode"), opinions[0][2])
    return DbUrlTLSRequest(
        enabled=enabled, reason=reason, public_key_retrieval=public_key_retrieval,
    )


@dataclass(frozen=True)
class MySQLTLSConfig:
    """The effective TLS decision for every ACGC MySQL connection."""

    ca_path: str  # "" = no TLS
    source: str  # why TLS is on (for logs/errors); "" when off

    @property
    def enabled(self) -> bool:
        return bool(self.ca_path)


@functools.lru_cache(maxsize=16)
def resolve_mysql_tls(
    mysql_ssl_ca: str, db_url: str, default_ca: str = DEFAULT_MYSQL_SSL_CA,
) -> MySQLTLSConfig:
    """The single decision of whether, and with which CA bundle, MySQL uses TLS.

    1. MYSQL_SSL_CA set -> TLS with that bundle, whatever DB_URL says (a URL
       saying DISABLED/PREFERRED/useSSL=false can't downgrade it; logged).
    2. Otherwise DB_URL requesting TLS -> TLS with ``default_ca`` (the baked RDS
       bundle).
    3. Otherwise no TLS.

    DB_URL's parameters are validated in every case, so a bad URL fails at
    startup even when MYSQL_SSL_CA is set. Cached per inputs, so the warnings
    are logged once.
    """
    db_url = (db_url or "").strip()
    request = DbUrlTLSRequest(enabled=None)
    if db_url:
        request = db_url_tls_request(parse_jdbc_mysql_url(db_url).params)
    if mysql_ssl_ca:
        if request.enabled is False:
            logger.warning(
                "%s does not enable TLS, but MYSQL_SSL_CA is set: MySQL TLS stays on "
                "(the URL can't downgrade an explicit TLS config)", request.reason,
            )
        config = MySQLTLSConfig(ca_path=mysql_ssl_ca, source=f"MYSQL_SSL_CA={mysql_ssl_ca!r}")
    elif request.enabled:
        config = MySQLTLSConfig(
            ca_path=default_ca,
            source=f"{request.reason} (default CA bundle; set MYSQL_SSL_CA to use another)",
        )
    else:
        config = MySQLTLSConfig(ca_path="", source="")
    # allowPublicKeyRetrieval is authentication-relevant, so it is never just
    # ignored. With TLS on it is harmless whatever its value: PyMySQL sends
    # caching_sha2_password's password inside the verified TLS channel and never
    # fetches the server's RSA key. Without TLS, PyMySQL would fetch that key
    # unauthenticated (a MITM could substitute its own), and it can't honour
    # "false" either, so the parameter is refused.
    if request.public_key_retrieval and not config.enabled:
        raise _url_error(
            "allowPublicKeyRetrieval is only accepted with MySQL TLS on "
            "(sslMode=VERIFY_IDENTITY or MYSQL_SSL_CA); remove it or enable TLS"
        )
    return config


def effective_mysql_tls(acgc_settings: Any) -> MySQLTLSConfig:
    """``resolve_mysql_tls`` for ACGC's settings object."""
    return resolve_mysql_tls(
        acgc_settings.mysql_ssl_ca or "", acgc_settings.db_url or "", DEFAULT_MYSQL_SSL_CA,
    )


def mysql_connection_kwargs(acgc_settings: Any) -> Dict[str, Any]:
    """aiomysql connection kwargs for every ACGC MySQL connection.

    DB_URL (jdbc:mysql://host:port[/db][?...]) and DB_USERNAME/DB_PASSWORD win
    over MYSQL_HOST/PORT/USER/PASSWORD; MYSQL_DATABASE always names the
    database. ``ssl`` (a verifying context) is present exactly when
    ``effective_mysql_tls`` enables TLS; raises MySQLTLSError if its bundle
    can't be loaded and MySQLURLError for a bad DB_URL. Callers decide
    whether to verify TLS from ``"ssl" in kwargs``, never from the settings.
    """
    tls = effective_mysql_tls(acgc_settings)
    db_url = (acgc_settings.db_url or "").strip()
    if db_url:
        parsed = parse_jdbc_mysql_url(db_url)
        host, port = parsed.host, parsed.port
    else:
        host, port = acgc_settings.mysql_host, acgc_settings.mysql_port
    kwargs: Dict[str, Any] = {
        "host": host,
        "port": port,
        "user": acgc_settings.db_username or acgc_settings.mysql_user,
        "password": acgc_settings.db_password or acgc_settings.mysql_password,
        "db": acgc_settings.mysql_database,
    }
    if tls.enabled:
        kwargs["ssl"] = build_ssl_context(tls.ca_path, tls.source)
    return kwargs


def connection_is_encrypted(conn: Any) -> bool:
    """Whether ``conn``'s transport is TLS (aiomysql exposes no public flag for this)."""
    writer = getattr(conn, "_writer", None)
    transport = getattr(writer, "transport", None)
    if transport is None:
        return False
    return transport.get_extra_info("ssl_object") is not None


class TLSRequiredConnection(aiomysql.Connection):
    """An aiomysql Connection that never authenticates or runs SQL without TLS.

    Only used when an ``ssl`` context is configured (see ``create_mysql_pool``).
    """

    async def _request_authentication(self) -> None:
        # Runs right after the server greeting is parsed and before the driver
        # writes anything: the upstream method writes the SSL request (when the
        # server offers TLS) or, otherwise, the plaintext auth response.
        if self._ssl_context and not (self.server_capabilities & CLIENT.SSL):
            raise MySQLTLSError(
                f"{_TLS_REQUIRED} but the MySQL server at {self._host!r} did not "
                "offer TLS; refusing to authenticate in plaintext"
            )
        await super()._request_authentication()

    async def _connect(self) -> None:
        await super()._connect()
        # Defense in depth: with CLIENT.SSL offered, upstream always upgrades
        # (or raises), so this should never fire.
        if self._ssl_context and not connection_is_encrypted(self):
            self.close()
            raise MySQLTLSError(
                f"{_TLS_REQUIRED} but the MySQL connection is not encrypted"
            )


class TLSPool(aiomysql.Pool):
    """aiomysql Pool whose every connection is a ``TLSRequiredConnection``.

    aiomysql's Pool opens connections only in ``_fill_free_pool`` (startup,
    growth on acquire, and replacing recycled/dead connections) via the
    module-level ``aiomysql.connection.connect``, with no factory hook. This
    override is the upstream aiomysql 0.3.2 method with that one call swapped
    for ``_open_connection``; tests/test_mysql_tls.py pins the upstream
    source so an aiomysql upgrade forces a re-check.
    """

    async def _open_connection(self) -> TLSRequiredConnection:
        conn = TLSRequiredConnection(echo=self._echo, loop=self._loop, **self._conn_kwargs)
        await conn._connect()
        return conn

    async def _fill_free_pool(self, override_min):
        # iterate over free connections and remove timed out ones
        free_size = len(self._free)
        n = 0
        while n < free_size:
            conn = self._free[-1]
            if conn._reader.at_eof() or conn._reader.exception():
                self._free.pop()
                conn.close()

            # On MySQL 8.0 a timed out connection sends an error packet before
            # closing the connection, preventing us from relying on at_eof().
            elif conn._reader.eof_received:
                self._free.pop()
                conn.close()

            elif (self._recycle > -1 and
                  self._loop.time() - conn.last_usage > self._recycle):
                self._free.pop()
                conn.close()

            else:
                self._free.rotate()
            n += 1

        while self.size < self.minsize:
            self._acquiring += 1
            try:
                conn = await self._open_connection()
                # raise exception if pool is closing
                self._free.append(conn)
                self._cond.notify()
            finally:
                self._acquiring -= 1
        if self._free:
            return

        if override_min and (not self.maxsize or self.size < self.maxsize):
            self._acquiring += 1
            try:
                conn = await self._open_connection()
                # raise exception if pool is closing
                self._free.append(conn)
                self._cond.notify()
            finally:
                self._acquiring -= 1


async def create_mysql_pool(**kwargs: Any) -> aiomysql.Pool:
    """``aiomysql.create_pool``, enforcing TLS when an ``ssl`` context is given.

    Without ``ssl`` this is exactly ``aiomysql.create_pool(**kwargs)``, kwargs
    passed through untouched. With it, the pool is a ``TLSPool`` (mirroring
    aiomysql's ``_create_pool``, with the same defaults).
    """
    if not kwargs.get("ssl"):
        return await aiomysql.create_pool(**kwargs)
    minsize = kwargs.pop("minsize", 1)
    pool = TLSPool(
        minsize=minsize,
        maxsize=kwargs.pop("maxsize", 10),
        echo=kwargs.pop("echo", False),
        pool_recycle=kwargs.pop("pool_recycle", -1),
        loop=asyncio.get_running_loop(),
        **kwargs,
    )
    if minsize > 0:
        try:
            async with pool._cond:
                await pool._fill_free_pool(False)
        except BaseException:
            pool.close()
            await pool.wait_closed()
            raise
    return pool


async def connect_mysql(**kwargs: Any) -> aiomysql.Connection:
    """One standalone connection under the same policy as ``create_mysql_pool``.

    Without ``ssl`` this is exactly ``aiomysql.connect(**kwargs)``. With it,
    the connection is a ``TLSRequiredConnection`` (opened the way aiomysql's
    ``connect`` does), so a server that doesn't offer TLS is refused before
    any authentication data is written, and a connection that ends up
    unencrypted is closed and refused.
    """
    if not kwargs.get("ssl"):
        return await aiomysql.connect(**kwargs)
    kwargs.setdefault("loop", asyncio.get_running_loop())
    conn = TLSRequiredConnection(**kwargs)
    try:
        await conn._connect()
    except BaseException:
        conn.close()
        raise
    return conn


async def verify_pool_tls(pool: Any) -> str:
    """Confirm server-side that a pool connection is encrypted; return the cipher.

    Raises MySQLTLSError if the session reports no ``Ssl_cipher``.
    """
    async with pool.acquire() as conn:
        # Plain tuple cursor regardless of the connection's default cursorclass.
        async with conn.cursor(aiomysql.Cursor) as cursor:
            await cursor.execute("SHOW SESSION STATUS LIKE 'Ssl_cipher'")
            row = await cursor.fetchone()
    if isinstance(row, Mapping):
        cipher = row.get("Value")
    else:
        cipher = row[1] if row and len(row) > 1 else None
    if not cipher:
        raise MySQLTLSError(
            f"{_TLS_REQUIRED} but the MySQL session reports no Ssl_cipher; "
            "the connection is not encrypted"
        )
    logger.info("MySQL TLS verified (Ssl_cipher=%s)", cipher)
    return cipher
