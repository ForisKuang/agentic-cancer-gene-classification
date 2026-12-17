"""Unit tests for optional verified MySQL TLS (MYSQL_SSL_CA). No network or DB."""
from __future__ import annotations

import asyncio
import datetime as dt
import hashlib
import inspect
import ssl
import struct

import aiomysql
import aiomysql.connection
import aiomysql.pool
import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID
from pymysql.constants import CLIENT

from src.config import Settings, settings
from src.mysql_tls import (
    MySQLTLSError,
    TLSPool,
    TLSRequiredConnection,
    connect_mysql,
    create_mysql_pool,
    mysql_tls_kwargs,
    verify_pool_tls,
)
from src.pipeline.assessment_store import AssessmentStore
from src.pipeline.run_store import RunStore, _mysql_connection_kwargs


@pytest.fixture
def ca_file(tmp_path):
    """A throwaway self-signed CA certificate in PEM form."""
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "acgc-test-ca")])
    now = dt.datetime.now(dt.timezone.utc)
    cert = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - dt.timedelta(days=1))
        .not_valid_after(now + dt.timedelta(days=1))
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
        .sign(key, hashes.SHA256())
    )
    path = tmp_path / "ca.pem"
    path.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    return str(path)


@pytest.fixture
def ssl_context(ca_file):
    return mysql_tls_kwargs(ca_file)["ssl"]


# --- fake MySQL wire (handshake) --------------------------------------------


def _greeting(offer_tls: bool) -> bytes:
    """A MySQL protocol-10 server greeting packet (sequence 0)."""
    caps = (
        CLIENT.LONG_PASSWORD | CLIENT.CONNECT_WITH_DB | CLIENT.PROTOCOL_41
        | CLIENT.SECURE_CONNECTION | CLIENT.MULTI_RESULTS | CLIENT.PLUGIN_AUTH
    )
    if offer_tls:
        caps |= CLIENT.SSL
    payload = (
        b"\x0a" + b"8.0.36\x00" + struct.pack("<I", 7) + b"abcdefgh" + b"\x00"
        + struct.pack("<H", caps & 0xFFFF) + b"\x21" + struct.pack("<H", 2)
        + struct.pack("<H", caps >> 16) + bytes([21]) + b"\x00" * 10
        + b"ijklmnopqrst\x00" + b"mysql_native_password\x00"
    )
    return struct.pack("<I", len(payload))[:3] + b"\x00" + payload


class _Socket:
    def setsockopt(self, *args):
        pass


class _WireTransport:
    def __init__(self):
        self.closed = False

    def get_extra_info(self, name, default=None):
        return _Socket() if name == "socket" else default

    def pause_reading(self):
        pass

    def resume_reading(self):
        pass

    def close(self):
        self.closed = True


class _WireWriter:
    def __init__(self):
        self.transport = _WireTransport()
        self.written = bytearray()

    def write(self, data):
        self.written += data


@pytest.fixture
def fake_server(monkeypatch):
    """Serve one greeting per connection attempt; record every byte the client writes."""
    state = {"offer_tls": False, "writers": []}

    async def open_connection(host=None, port=None, **kwargs):
        reader = asyncio.StreamReader()
        reader.feed_data(_greeting(state["offer_tls"]))
        reader.feed_eof()
        writer = _WireWriter()
        state["writers"].append(writer)
        return reader, writer

    # Test-only: replaces the socket opener aiomysql's Connection._connect uses.
    monkeypatch.setattr(aiomysql.connection, "_open_connection", open_connection)
    return state


def _new_conn(cls, ssl_ctx):
    return cls(host="db.example.org", port=3306, user="svc", password="secret",
               db="acgc", ssl=ssl_ctx)


async def test_plain_aiomysql_authenticates_in_plaintext_without_server_tls(
    fake_server, ssl_context
):
    """The upstream behaviour the guard exists for: ssl set, server offers no TLS,
    aiomysql still writes its authentication response in clear."""
    conn = _new_conn(aiomysql.Connection, ssl_context)
    with pytest.raises(Exception):
        await conn._connect()  # fails later only because the fake server hangs up
    written = bytes(fake_server["writers"][0].written)
    assert b"svc\x00" in written


async def test_handshake_without_server_tls_is_refused_before_auth(fake_server, ssl_context):
    conn = _new_conn(TLSRequiredConnection, ssl_context)
    with pytest.raises(MySQLTLSError, match="did not offer TLS"):
        await conn._connect()
    writer = fake_server["writers"][0]
    assert bytes(writer.written) == b""  # no SSL request, no auth response, nothing
    assert writer.transport.closed
    assert conn.closed


async def test_ping_reconnect_is_also_refused_before_auth(fake_server, ssl_context):
    conn = _new_conn(TLSRequiredConnection, ssl_context)
    with pytest.raises(MySQLTLSError):
        await conn._connect()
    # In-place reconnect (what pool users get from conn.ping()) re-runs the guard.
    with pytest.raises(MySQLTLSError):
        await conn.ping(reconnect=True)
    assert len(fake_server["writers"]) == 2
    assert all(bytes(w.written) == b"" for w in fake_server["writers"])


async def test_handshake_with_server_tls_proceeds_to_tls_upgrade(fake_server, ssl_context):
    """With CLIENT.SSL offered the guard steps aside: the driver sends only the
    SSL request (no credentials) and starts the TLS upgrade."""
    fake_server["offer_tls"] = True
    conn = _new_conn(TLSRequiredConnection, ssl_context)
    with pytest.raises(Exception) as excinfo:
        await conn._connect()  # the fake socket can't actually do TLS
    assert not isinstance(excinfo.value, MySQLTLSError)
    written = bytes(fake_server["writers"][0].written)
    assert written  # the 32-byte SSLRequest packet
    assert b"svc" not in written


async def test_connected_but_unencrypted_is_refused(monkeypatch, ssl_context):
    """Defense in depth: a connection that ends up without a TLS transport is closed."""

    async def fake_upstream_connect(self):
        self._writer = _WireWriter()  # transport without ssl_object
        self._reader = asyncio.StreamReader()

    monkeypatch.setattr(aiomysql.Connection, "_connect", fake_upstream_connect)
    conn = _new_conn(TLSRequiredConnection, ssl_context)
    with pytest.raises(MySQLTLSError, match="not encrypted"):
        await conn._connect()
    assert conn.closed


# --- pool: every connection is a TLSRequiredConnection ------------------------


class _FakeReader:
    eof_received = False

    def at_eof(self):
        return False

    def exception(self):
        return None


@pytest.fixture
def recorded_tls_connects(monkeypatch):
    opened = []

    async def fake_connect(self):
        self._reader = _FakeReader()
        self._writer = _WireWriter()
        self.server_status = 0  # idle, not in a transaction
        opened.append(self)

    monkeypatch.setattr(TLSRequiredConnection, "_connect", fake_connect)
    return opened


async def test_tls_pool_opens_only_guarded_connections(recorded_tls_connects, ssl_context):
    pool = await create_mysql_pool(
        host="db.example.org", user="svc", password="secret", db="acgc",
        ssl=ssl_context, autocommit=True, minsize=1, maxsize=3, pool_recycle=3600,
    )
    assert isinstance(pool, TLSPool)
    assert len(recorded_tls_connects) == 1  # startup
    first = await pool.acquire()
    second = await pool.acquire()  # growth
    assert len(recorded_tls_connects) == 2
    assert all(type(c) is TLSRequiredConnection for c in recorded_tls_connects)
    assert all(c._ssl_context is ssl_context for c in recorded_tls_connects)
    pool.release(first)
    pool.release(second)

    # Recycle: stale free connections are replaced, again with guarded ones.
    pool._recycle = 1
    for conn in pool._free:
        conn._last_usage = pool._loop.time() - 10
    async with pool._cond:
        await pool._fill_free_pool(False)
    assert len(recorded_tls_connects) == 3
    assert type(recorded_tls_connects[-1]) is TLSRequiredConnection


async def test_tls_pool_creation_fails_closed_when_handshake_refused(fake_server, ssl_context):
    with pytest.raises(MySQLTLSError):
        await create_mysql_pool(
            host="db.example.org", user="svc", password="secret", db="acgc",
            ssl=ssl_context, minsize=1, maxsize=2,
        )
    assert bytes(fake_server["writers"][0].written) == b""


async def test_create_mysql_pool_without_ssl_is_plain_aiomysql(monkeypatch):
    passed = {}
    sentinel = object()

    async def fake_create_pool(**kwargs):
        passed.update(kwargs)
        return sentinel

    monkeypatch.setattr(aiomysql, "create_pool", fake_create_pool)
    kwargs = {"host": "h", "port": 1, "user": "u", "password": "p", "db": "d",
              "autocommit": True, "minsize": 2, "maxsize": 5, "pool_recycle": 60}
    assert await create_mysql_pool(**kwargs) is sentinel
    assert passed == kwargs  # forwarded untouched


def test_tls_pool_tracks_upstream_fill_free_pool():
    """TLSPool._fill_free_pool mirrors aiomysql 0.3.2's. If aiomysql changes it,
    re-sync the override (and how Pool opens connections), then update the hash."""
    upstream = inspect.getsource(aiomysql.pool.Pool._fill_free_pool)
    assert hashlib.sha256(upstream.encode()).hexdigest() == (
        "c31f924b5d9f4aa7a21a8d4195be35c910cfeaead1d1f4fdb40982e810e62566"
    ), f"aiomysql {aiomysql.__version__} changed Pool._fill_free_pool"
    assert upstream.count("await connect(") == 2
    ours = inspect.getsource(TLSPool._fill_free_pool)
    assert "await connect(" not in ours
    assert ours.count("await self._open_connection()") == 2


# --- settings / kwargs / store wiring ------------------------------------------


def test_mysql_ssl_ca_defaults_to_empty():
    assert Settings.model_fields["mysql_ssl_ca"].default == ""


def test_mysql_ssl_ca_read_from_env(monkeypatch, ca_file):
    monkeypatch.setenv("MYSQL_SSL_CA", ca_file)
    assert Settings().mysql_ssl_ca == ca_file


def test_no_tls_kwargs_when_unset(monkeypatch):
    monkeypatch.setattr(settings, "mysql_ssl_ca", "")
    assert mysql_tls_kwargs("") == {}
    assert set(_mysql_connection_kwargs()) == {"host", "port", "user", "password", "db"}


def test_tls_kwargs_are_only_a_verifying_ssl_context(monkeypatch, ca_file):
    monkeypatch.setattr(settings, "mysql_ssl_ca", ca_file)
    kwargs = _mysql_connection_kwargs()
    assert set(kwargs) == {"host", "port", "user", "password", "db", "ssl"}
    context = kwargs["ssl"]
    assert isinstance(context, ssl.SSLContext)
    assert context.verify_mode == ssl.CERT_REQUIRED
    assert context.check_hostname is True
    assert context.cert_store_stats()["x509_ca"] == 1


@pytest.mark.parametrize("make_path", [
    lambda tmp: str(tmp / "missing.pem"),  # absent
    lambda tmp: str(tmp),  # a directory, not a file
])
async def test_unloadable_ca_fails_at_pool_creation(monkeypatch, tmp_path, make_path):
    monkeypatch.setattr(settings, "mysql_ssl_ca", make_path(tmp_path))
    called = []

    async def fake_create_mysql_pool(**kwargs):
        called.append(kwargs)

    monkeypatch.setattr("src.pipeline.run_store.create_mysql_pool", fake_create_mysql_pool)
    with pytest.raises(MySQLTLSError, match="MYSQL_SSL_CA"):
        await RunStore.create()
    assert called == []  # never reached pool creation, so no plaintext pool


def test_garbage_ca_file_raises(tmp_path):
    bad = tmp_path / "bad.pem"
    bad.write_text("not a certificate\n")
    with pytest.raises(MySQLTLSError):
        mysql_tls_kwargs(str(bad))


class _FakeCursor:
    def __init__(self, row):
        self._row = row
        self.executed = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def execute(self, sql):
        self.executed.append(sql)

    async def fetchone(self):
        return self._row


class _FakePoolConn:
    def __init__(self, row):
        self.cursor_obj = _FakeCursor(row)
        self.cursor_classes = []

    def cursor(self, *classes):
        self.cursor_classes.append(classes)
        return self.cursor_obj


class _Acquire:
    def __init__(self, conn):
        self._conn = conn

    async def __aenter__(self):
        return self._conn

    async def __aexit__(self, *exc):
        return False


class _FakePool:
    def __init__(self, row):
        self.conn = _FakePoolConn(row)
        self.closed = False

    def acquire(self):
        return _Acquire(self.conn)

    def close(self):
        self.closed = True

    async def wait_closed(self):
        pass


@pytest.mark.parametrize("row", [
    ("Ssl_cipher", "TLS_AES_256_GCM_SHA384"),
    {"Variable_name": "Ssl_cipher", "Value": "TLS_AES_256_GCM_SHA384"},
])
async def test_verify_pool_tls_accepts_cipher_and_uses_tuple_cursor(row):
    pool = _FakePool(row=row)
    assert await verify_pool_tls(pool) == "TLS_AES_256_GCM_SHA384"
    assert pool.conn.cursor_classes == [(aiomysql.Cursor,)]


@pytest.mark.parametrize("row", [
    None, ("Ssl_cipher", ""), ("Ssl_cipher", None), {"Variable_name": "Ssl_cipher", "Value": ""},
])
async def test_verify_pool_tls_raises_for_unencrypted_session(row):
    with pytest.raises(MySQLTLSError, match="Ssl_cipher"):
        await verify_pool_tls(_FakePool(row=row))


async def test_run_store_unset_uses_plain_create_pool_and_skips_probe(monkeypatch):
    monkeypatch.setattr(settings, "mysql_ssl_ca", "")
    pool = _FakePool(row=None)
    passed = {}

    async def fake_create_pool(**kwargs):
        passed.update(kwargs)
        return pool

    async def skip_schema(self):
        pass

    monkeypatch.setattr("src.pipeline.run_store.aiomysql.create_pool", fake_create_pool)
    monkeypatch.setattr(RunStore, "_ensure_schema", skip_schema)
    await RunStore.create()
    assert "ssl" not in passed
    assert "cursorclass" not in passed
    assert pool.conn.cursor_obj.executed == []


async def test_run_store_tls_passes_context_and_verifies(monkeypatch, ca_file):
    monkeypatch.setattr(settings, "mysql_ssl_ca", ca_file)
    pool = _FakePool(row=("Ssl_cipher", "TLS_AES_256_GCM_SHA384"))
    passed = {}

    async def fake_create_mysql_pool(**kwargs):
        passed.update(kwargs)
        return pool

    schema_calls = []

    async def record_schema(self):
        schema_calls.append(True)

    monkeypatch.setattr("src.pipeline.run_store.create_mysql_pool", fake_create_mysql_pool)
    monkeypatch.setattr(RunStore, "_ensure_schema", record_schema)
    store = await RunStore.create()

    assert store._pool is pool
    assert passed["ssl"].verify_mode == ssl.CERT_REQUIRED
    assert "cursorclass" not in passed
    assert pool.conn.cursor_obj.executed == ["SHOW SESSION STATUS LIKE 'Ssl_cipher'"]
    assert schema_calls == [True]


async def test_run_store_fails_and_closes_pool_when_session_unencrypted(monkeypatch, ca_file):
    monkeypatch.setattr(settings, "mysql_ssl_ca", ca_file)
    pool = _FakePool(row=("Ssl_cipher", ""))

    async def fake_create_mysql_pool(**kwargs):
        return pool

    async def fail_schema(self):  # must not run on an unencrypted pool
        raise AssertionError("schema ran over plaintext")

    monkeypatch.setattr("src.pipeline.run_store.create_mysql_pool", fake_create_mysql_pool)
    monkeypatch.setattr(RunStore, "_ensure_schema", fail_schema)
    with pytest.raises(MySQLTLSError):
        await RunStore.create()
    assert pool.closed


# --- expression-context pool shares the same TLS settings --------------------


def test_expression_context_kwargs_include_tls_when_set(monkeypatch, ca_file):
    from src.expression_context.store import mysql_connection_kwargs

    monkeypatch.setattr(settings, "mysql_ssl_ca", ca_file)
    assert mysql_connection_kwargs(settings)["ssl"].verify_mode == ssl.CERT_REQUIRED

    monkeypatch.setattr(settings, "mysql_ssl_ca", "")
    assert "ssl" not in mysql_connection_kwargs(settings)


async def test_expression_context_create_uses_guarded_pool_and_closes_when_unencrypted(
    monkeypatch, ca_file
):
    from src.expression_context.store import MySQLExpressionContextStore

    monkeypatch.setattr(settings, "mysql_ssl_ca", ca_file)
    pool = _FakePool(row=None)
    passed = {}

    async def fake_create_mysql_pool(**kwargs):
        passed.update(kwargs)
        return pool

    monkeypatch.setattr("src.mysql_tls.create_mysql_pool", fake_create_mysql_pool)
    with pytest.raises(MySQLTLSError):
        await MySQLExpressionContextStore.create()
    assert isinstance(passed["ssl"], ssl.SSLContext)
    assert pool.closed


# --- gene_assessments pool (assessment mode, OncoTagger importer and sync) -----


async def test_assessment_store_refuses_a_server_without_tls_before_auth(
    monkeypatch, caplog, ca_file, fake_server
):
    monkeypatch.setattr(settings, "db_url", "")
    for name in ("db_username", "mysql_user"):
        monkeypatch.setattr(settings, name, "svc-user")
    for name in ("db_password", "mysql_password"):
        monkeypatch.setattr(settings, name, "hunter2-secret")
    monkeypatch.setattr(settings, "mysql_ssl_ca", ca_file)
    # Undo conftest's guard, so a plain create_pool would reach fake_server (which
    # replaces the socket opener: no real MySQL) and be caught authenticating.
    monkeypatch.setattr(aiomysql, "create_pool", aiomysql.pool.create_pool)
    caplog.set_level("DEBUG")
    with pytest.raises(Exception) as refused:
        await AssessmentStore.create()
    # One connection attempt, to which the client wrote nothing at all.
    assert [bytes(w.written) for w in fake_server["writers"]] == [b""]
    assert fake_server["writers"][0].transport.closed
    assert isinstance(refused.value, MySQLTLSError)
    for secret in ("svc-user", "hunter2-secret"):
        assert secret not in str(refused.value)
        assert secret not in caplog.text


async def test_assessment_store_tls_verifies_the_session(monkeypatch, ca_file):
    monkeypatch.setattr(settings, "mysql_ssl_ca", ca_file)
    pool = _FakePool(row=("Ssl_cipher", "TLS_AES_256_GCM_SHA384"))
    passed = {}

    async def fake_create_mysql_pool(**kwargs):
        passed.update(kwargs)
        return pool

    monkeypatch.setattr("src.pipeline.assessment_store.create_mysql_pool", fake_create_mysql_pool)
    store = await AssessmentStore.create()
    assert store._pool is pool and not pool.closed
    assert passed["ssl"].verify_mode == ssl.CERT_REQUIRED
    assert pool.conn.cursor_obj.executed == ["SHOW SESSION STATUS LIKE 'Ssl_cipher'"]


@pytest.mark.parametrize("failure", [MySQLTLSError, asyncio.CancelledError])
async def test_assessment_store_closes_pool_when_verification_fails(monkeypatch, ca_file, failure):
    monkeypatch.setattr(settings, "mysql_ssl_ca", ca_file)
    pool = _FakePool(row=("Ssl_cipher", ""))  # verify_pool_tls raises MySQLTLSError

    async def fake_create_mysql_pool(**kwargs):
        return pool

    async def cancelled(sql):
        raise asyncio.CancelledError

    if failure is asyncio.CancelledError:
        pool.conn.cursor_obj.execute = cancelled
    monkeypatch.setattr("src.pipeline.assessment_store.create_mysql_pool", fake_create_mysql_pool)
    with pytest.raises(failure):
        await AssessmentStore.create()
    assert pool.closed


async def test_assessment_store_without_tls_uses_plain_create_pool_and_skips_probe(monkeypatch):
    monkeypatch.setattr(settings, "db_url", "")
    monkeypatch.setattr(settings, "mysql_ssl_ca", "")
    pool = _FakePool(row=None)
    passed = {}

    async def fake_create_pool(**kwargs):
        passed.update(kwargs)
        return pool

    monkeypatch.setattr(aiomysql, "create_pool", fake_create_pool)
    store = await AssessmentStore.create()
    assert store._pool is pool and not pool.closed
    assert passed == {
        **_mysql_connection_kwargs(), "autocommit": True, "minsize": 1, "maxsize": 2,
    }
    assert "ssl" not in passed
    assert pool.conn.cursor_obj.executed == []


# --- standalone connections (connect_mysql) and the external-grants read ------


async def test_connect_mysql_without_ssl_is_plain_aiomysql_connect(monkeypatch):
    passed = {}
    sentinel = object()

    async def fake_connect(**kwargs):
        passed.update(kwargs)
        return sentinel

    monkeypatch.setattr(aiomysql, "connect", fake_connect)
    kwargs = {"host": "db.example.org", "port": 3306, "user": "svc", "password": "secret", "db": "acgc"}
    assert await connect_mysql(**kwargs, autocommit=True) is sentinel
    assert passed == {**kwargs, "autocommit": True}


async def test_connect_mysql_refuses_server_without_tls_before_auth(fake_server, ssl_context):
    with pytest.raises(MySQLTLSError, match="did not offer TLS"):
        await connect_mysql(host="db.example.org", port=3306, user="svc", password="secret",
                            db="acgc", ssl=ssl_context)
    writer = fake_server["writers"][0]
    assert bytes(writer.written) == b""  # nothing written: no SSL request, no credentials
    assert writer.transport.closed


async def test_connect_mysql_with_server_tls_proceeds_to_tls_upgrade(fake_server, ssl_context):
    fake_server["offer_tls"] = True
    with pytest.raises(Exception) as excinfo:
        await connect_mysql(host="db.example.org", port=3306, user="svc", password="secret",
                            db="acgc", ssl=ssl_context)  # the fake socket can't do TLS
    assert not isinstance(excinfo.value, MySQLTLSError)
    written = bytes(fake_server["writers"][0].written)
    assert written and b"svc" not in written


async def _run_store_with(monkeypatch, *, tls: bool):
    """RunStore.create with the pool faked; returns (store, kwargs the pool got)."""
    pool = _FakePool(row=("Ssl_cipher", "TLS_AES_256_GCM_SHA384"))
    passed = {}

    async def fake_pool(**kwargs):
        passed.update(kwargs)
        return pool

    async def skip_schema(self):
        pass

    target = "src.pipeline.run_store.create_mysql_pool" if tls else "src.pipeline.run_store.aiomysql.create_pool"
    monkeypatch.setattr(target, fake_pool)
    monkeypatch.setattr(RunStore, "_ensure_schema", skip_schema)
    return await RunStore.create(), passed


async def test_grant_read_connection_uses_the_pools_tls_context(monkeypatch, ca_file):
    """With MYSQL_SSL_CA set, the dedicated grants-read connection goes through
    connect_mysql with the pool's own ssl context (same object, not rebuilt)."""
    monkeypatch.setattr(settings, "mysql_ssl_ca", ca_file)
    store, pool_kwargs = await _run_store_with(monkeypatch, tls=True)
    recorded = {}

    class _Stop(Exception):
        pass

    async def recording_connect(**kwargs):
        recorded.update(kwargs)
        raise _Stop

    monkeypatch.setattr("src.mysql_tls.connect_mysql", recording_connect)
    with pytest.raises(_Stop):
        await store.list_active_external_grants()
    assert recorded["ssl"] is pool_kwargs["ssl"]
    assert recorded["ssl"].verify_mode == ssl.CERT_REQUIRED and recorded["ssl"].check_hostname
    assert recorded["autocommit"] is True
    assert recorded["connect_timeout"] == settings.external_grants_read_timeout_seconds
    for key in ("host", "port", "user", "password", "db"):
        assert recorded[key] == pool_kwargs[key]


async def test_grant_read_refuses_a_server_without_tls_before_auth(monkeypatch, ca_file, fake_server):
    """Wire level: with MYSQL_SSL_CA set, a server that doesn't offer TLS gets
    nothing from the grants read (a TLSRequiredConnection), and auth's refresh
    fails closed for DB grants."""
    from src import auth

    monkeypatch.setattr(settings, "mysql_ssl_ca", ca_file)
    store, _ = await _run_store_with(monkeypatch, tls=True)
    with pytest.raises(MySQLTLSError, match="did not offer TLS"):
        await store.list_active_external_grants()
    assert bytes(fake_server["writers"][0].written) == b""

    monkeypatch.setattr(settings, "user_store_backend", "mysql")
    monkeypatch.setattr(auth, "_mysql_user_store", store)
    auth.invalidate_external_grants()
    await auth.refresh_external_grants()
    assert not auth.has_external_grant("collaborator@example.com")
    assert auth._external_grants_next_attempt > 0  # backing off after the refusal
    assert all(bytes(w.written) == b"" for w in fake_server["writers"])


async def test_grant_read_without_tls_uses_unchanged_plain_kwargs(monkeypatch):
    monkeypatch.setattr(settings, "mysql_ssl_ca", "")
    store, pool_kwargs = await _run_store_with(monkeypatch, tls=False)
    recorded = {}

    class _Stop(Exception):
        pass

    async def fake_connect(**kwargs):
        recorded.update(kwargs)
        raise _Stop

    monkeypatch.setattr(aiomysql, "connect", fake_connect)
    with pytest.raises(_Stop):
        await store.list_active_external_grants()
    assert "ssl" not in recorded
    expected = {k: pool_kwargs[k] for k in ("host", "port", "user", "password", "db")}
    assert recorded == {**expected, "autocommit": True,
                        "connect_timeout": settings.external_grants_read_timeout_seconds}
