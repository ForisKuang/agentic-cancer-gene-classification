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
import logging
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

# Harmless Connector/J parameters often present in shared URLs; ignored with a
# warning. Keep this small: anything that changes security must be honoured or
# rejected, never listed here. Lower-cased name -> allowed lower-cased values
# (None: any value).
# - characterEncoding/useUnicode: aiomysql negotiates its own charset; ACGC's
#   tables declare utf8mb4 themselves.
# - serverTimezone: ACGC converts every datetime to UTC itself.
# - connectTimeout/autoReconnect: aiomysql has its own connect timeout, and the
#   pools replace dead connections (pool_recycle, reconnect on acquire).
# - allowPublicKeyRetrieval=true: PyMySQL already requests the RSA key for
#   caching_sha2_password when needed; "false" would ask for something PyMySQL
#   can't do, so it is rejected rather than ignored.
IGNORED_DB_URL_PARAMS: Dict[str, Optional[frozenset]] = {
    "characterencoding": None,
    "useunicode": None,
    "servertimezone": None,
    "connecttimeout": None,
    "autoreconnect": None,
    "allowpublickeyretrieval": frozenset({"true"}),
}

# Honoured TLS parameters (lower-cased).
_TLS_PARAMS = frozenset({"sslmode", "usessl", "requiressl", "verifyservercertificate"})


def _is_security_param(key: str) -> bool:
    return (
        key.startswith(("ssl", "trust", "clientcertificate", "tls", "enabledtls", "enabledssl"))
        or key in _TLS_PARAMS
    )


@dataclass(frozen=True)
class JdbcMySQLUrl:
    host: str
    port: int
    # (lower-cased key, value) pairs from the query string, percent-decoded.
    params: Tuple[Tuple[str, str], ...]


def parse_jdbc_mysql_url(url: str) -> JdbcMySQLUrl:
    """Split ``jdbc:mysql://host:port[/db][?k=v&...]`` into host, port and params.

    Only splits: which params are acceptable is ``db_url_tls_request``'s job.
    Parameter values are never put in error messages (a URL may carry a password).
    """
    if not url.startswith(_JDBC_PREFIX):
        raise MySQLURLError(f"Expected a jdbc:mysql:// URL, got {url!r}")
    rest, _, query = url[len(_JDBC_PREFIX):].partition("?")
    host_port = rest.split("/", 1)[0]
    host, sep, port = host_port.rpartition(":")
    if not sep:
        raise MySQLURLError(f"jdbc:mysql URL missing port: {url.split('?', 1)[0]!r}")
    params = []
    for segment in query.split("&"):
        if not segment:
            continue
        key, eq, value = segment.partition("=")
        key = unquote(key).strip()
        if not eq or not key:
            raise MySQLURLError(
                f"DB_URL query parameter {key or segment!r} is not of the form name=value"
            )
        params.append((key.lower(), unquote(value).strip()))
    return JdbcMySQLUrl(host=host, port=int(port), params=tuple(params))


def _bool_param(name: str, value: str) -> bool:
    lowered = value.lower()
    if lowered in _TRUE:
        return True
    if lowered in _FALSE:
        return False
    raise MySQLURLError(f"DB_URL parameter {name} must be true or false, got {value!r}")


@dataclass(frozen=True)
class DbUrlTLSRequest:
    """What DB_URL's query string says about TLS.

    ``enabled`` is None when the URL says nothing about TLS; ``reason`` names
    the parameter that decided it (e.g. "DB_URL sslMode=VERIFY_IDENTITY").
    """

    enabled: Optional[bool]
    reason: str = ""


def db_url_tls_request(params: Tuple[Tuple[str, str], ...]) -> DbUrlTLSRequest:
    """Validate DB_URL's parameters and return its TLS request.

    - sslMode (case-insensitive name and value): VERIFY_IDENTITY, VERIFY_CA,
      REQUIRED -> TLS with full verification; DISABLED, PREFERRED -> no TLS;
      anything else -> MySQLURLError.
    - Legacy useSSL=true / requireSSL=true -> as VERIFY_IDENTITY; useSSL=false
      -> no TLS; requireSSL=false expresses nothing.
    - verifyServerCertificate=true is accepted (ACGC always verifies);
      =false is rejected (no encrypt-without-verify mode).
    - If sslMode, useSSL and requireSSL disagree on TLS on/off -> MySQLURLError
      (fail loudly rather than guess which one was meant).
    - The same parameter twice with different values -> MySQLURLError.
    - IGNORED_DB_URL_PARAMS are logged and ignored; any other parameter ->
      MySQLURLError listing the parameter names (never their values).
    """
    seen: Dict[str, str] = {}
    for key, value in params:
        if key in seen and seen[key].lower() != value.lower():
            raise MySQLURLError(f"DB_URL sets {key!r} more than once with different values")
        seen[key] = value

    opinions = []  # (enabled, reason)
    unsupported = []
    ignored = []
    for key, value in seen.items():
        if key == "sslmode":
            mode = value.upper()
            if mode not in _SSL_MODES:
                raise MySQLURLError(
                    f"DB_URL sslMode={value!r} is not supported; use one of "
                    f"{', '.join(_SSL_MODES)}"
                )
            opinions.append((_SSL_MODES[mode], f"DB_URL sslMode={mode}"))
        elif key == "usessl":
            opinions.append((_bool_param("useSSL", value), f"DB_URL useSSL={value.lower()}"))
        elif key == "requiressl":
            if _bool_param("requireSSL", value):
                opinions.append((True, "DB_URL requireSSL=true"))
        elif key == "verifyservercertificate":
            if not _bool_param("verifyServerCertificate", value):
                raise MySQLURLError(
                    "DB_URL verifyServerCertificate=false is not supported: ACGC never "
                    "encrypts without verifying the server certificate"
                )
        elif key in IGNORED_DB_URL_PARAMS:
            allowed = IGNORED_DB_URL_PARAMS[key]
            if allowed is not None and value.lower() not in allowed:
                unsupported.append(f"{key}={value}")
            else:
                ignored.append(key)
        else:
            unsupported.append(key)

    if unsupported:
        security = [name for name in unsupported if _is_security_param(name.split("=", 1)[0])]
        hint = (
            f" (security-relevant, not supported: {', '.join(security)}; TLS is set with "
            "sslMode, and a custom CA bundle with MYSQL_SSL_CA)"
            if security else ""
        )
        raise MySQLURLError(
            f"DB_URL has unsupported connection parameter(s): {', '.join(unsupported)}"
            f"{hint}. Supported: sslMode, useSSL, requireSSL, verifyServerCertificate=true; "
            f"ignored: {', '.join(sorted(IGNORED_DB_URL_PARAMS))}"
        )
    if ignored:
        logger.warning("Ignoring DB_URL connection parameter(s) with no effect in ACGC: %s",
                       ", ".join(ignored))

    if not opinions:
        return DbUrlTLSRequest(enabled=None)
    if len({enabled for enabled, _ in opinions}) > 1:
        raise MySQLURLError(
            "DB_URL TLS parameters conflict: "
            + ", ".join(reason.removeprefix("DB_URL ") for _, reason in opinions)
        )
    enabled = opinions[0][0]
    # Prefer naming sslMode when present.
    reason = next((r for _, r in opinions if "sslMode" in r), opinions[0][1])
    return DbUrlTLSRequest(enabled=enabled, reason=reason)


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
        return MySQLTLSConfig(ca_path=mysql_ssl_ca, source=f"MYSQL_SSL_CA={mysql_ssl_ca!r}")
    if request.enabled:
        return MySQLTLSConfig(
            ca_path=default_ca,
            source=f"{request.reason} (default CA bundle; set MYSQL_SSL_CA to use another)",
        )
    return MySQLTLSConfig(ca_path="", source="")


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
