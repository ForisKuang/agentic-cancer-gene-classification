"""MySQL TLS requested by DB_URL's query string (sslMode / useSSL / requireSSL).

No network or DB: every connection path is faked at its pool/connect call.
"""
from __future__ import annotations

import datetime as dt
import logging
import ssl

import aiomysql
import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID

from src import mysql_tls
from src.config import settings
from src.mysql_tls import (
    IGNORED_DB_URL_PARAMS,
    MySQLTLSError,
    MySQLURLError,
    _is_security_param,
    db_url_tls_request,
    mysql_connection_kwargs,
    parse_jdbc_mysql_url,
    resolve_mysql_tls,
)
from src.pipeline.run_store import RunStore, _mysql_connection_kwargs
from tests.test_mysql_tls import _FakePool

HOST = "acgc.abc123.us-east-1.rds.amazonaws.com"
BASE = f"jdbc:mysql://{HOST}:3306/acgc"


def _write_ca(path) -> str:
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
    path.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    return str(path)


@pytest.fixture(autouse=True)
def _fresh_resolution():
    resolve_mysql_tls.cache_clear()
    yield
    resolve_mysql_tls.cache_clear()


@pytest.fixture
def default_ca(tmp_path, monkeypatch):
    """Stand-in for the baked /app/certs/rds-global-bundle.pem."""
    path = _write_ca(tmp_path / "rds-global-bundle.pem")
    monkeypatch.setattr(mysql_tls, "DEFAULT_MYSQL_SSL_CA", path)
    return path


@pytest.fixture
def custom_ca(tmp_path):
    return _write_ca(tmp_path / "custom-ca.pem")


def _configure(monkeypatch, *, db_url="", mysql_ssl_ca=""):
    monkeypatch.setattr(settings, "db_url", db_url)
    monkeypatch.setattr(settings, "mysql_ssl_ca", mysql_ssl_ca)


def _request(query: str):
    return db_url_tls_request(parse_jdbc_mysql_url(f"{BASE}?{query}").params)


# --- sslMode value matrix -----------------------------------------------------


@pytest.mark.parametrize("value", [
    "VERIFY_IDENTITY", "verify_identity", "Verify_Identity",
    "VERIFY_CA", "verify_ca", "REQUIRED", "required", "Required",
])
@pytest.mark.parametrize("key", ["sslMode", "sslmode", "SSLMODE", "SslMode"])
def test_sslmode_values_that_enable_full_verification(key, value):
    req = _request(f"{key}={value}")
    assert req.enabled is True
    assert req.reason == f"DB_URL sslMode={value.upper()}"


@pytest.mark.parametrize("value", ["DISABLED", "disabled", "PREFERRED", "preferred", "Preferred"])
def test_sslmode_values_that_do_not_enable_tls(value):
    assert _request(f"sslMode={value}").enabled is False


@pytest.mark.parametrize("value", ["", "VERIFY", "TRUE", "ON", "verify-identity", "allow"])
def test_unknown_sslmode_value_fails(value):
    with pytest.raises(MySQLURLError, match="sslMode"):
        _request(f"sslMode={value}")


def test_no_query_or_no_tls_params_expresses_nothing():
    assert db_url_tls_request(parse_jdbc_mysql_url(BASE).params).enabled is None
    assert db_url_tls_request(parse_jdbc_mysql_url(f"{BASE}?").params).enabled is None
    assert _request("useUnicode=true").enabled is None


def test_percent_encoded_and_trailing_ampersand_query():
    assert _request("sslMode=VERIFY%5FIDENTITY&").enabled is True


# --- legacy useSSL / requireSSL / verifyServerCertificate ---------------------


@pytest.mark.parametrize("query,enabled", [
    ("useSSL=true", True),
    ("useSSL=TRUE", True),
    ("usessl=yes", True),
    ("useSSL=false", False),
    ("requireSSL=true", True),
    ("requireSSL=false", None),  # "not required" says nothing about TLS on its own
    ("useSSL=true&requireSSL=true", True),
    ("useSSL=true&requireSSL=false", True),
    ("useSSL=true&requireSSL=true&verifyServerCertificate=true", True),
    ("sslMode=VERIFY_IDENTITY&useSSL=true", True),
    ("sslMode=DISABLED&useSSL=false", False),
    ("verifyServerCertificate=true", None),
])
def test_legacy_ssl_params(query, enabled):
    assert _request(query).enabled is enabled


@pytest.mark.parametrize("query", [
    "sslMode=VERIFY_IDENTITY&useSSL=false",
    "sslMode=DISABLED&useSSL=true",
    "sslMode=PREFERRED&requireSSL=true",
    "useSSL=false&requireSSL=true",
])
def test_conflicting_tls_params_fail_loudly(query):
    with pytest.raises(MySQLURLError, match="conflict"):
        _request(query)


@pytest.mark.parametrize("query", ["useSSL=maybe", "requireSSL=1", "verifyServerCertificate="])
def test_non_boolean_legacy_values_fail(query):
    with pytest.raises(MySQLURLError, match="true or false"):
        _request(query)


def test_verify_server_certificate_false_is_rejected():
    with pytest.raises(MySQLURLError, match="verifyServerCertificate=false"):
        _request("useSSL=true&verifyServerCertificate=false")


def test_duplicate_param_with_different_values_fails():
    with pytest.raises(MySQLURLError, match="more than once"):
        _request("sslMode=VERIFY_IDENTITY&SSLMODE=DISABLED")
    assert _request("sslMode=REQUIRED&sslmode=required").enabled is True


# --- unknown / allowlisted / security-relevant params -------------------------


def test_unknown_params_rejected_listing_names_but_not_values():
    with pytest.raises(MySQLURLError) as excinfo:
        _request("sslMode=REQUIRED&zeroDateTimeBehavior=CONVERT_TO_NULL&password=hunter2")
    message = str(excinfo.value)
    assert "zerodatetimebehavior" in message and "password" in message
    assert "hunter2" not in message and "CONVERT_TO_NULL" not in message


@pytest.mark.parametrize("query", [
    "characterEncoding=UTF-8",
    "useUnicode=true",
    "serverTimezone=UTC",
    "connectTimeout=5000",
    "autoReconnect=true",
    "allowPublicKeyRetrieval=true",
    "characterEncoding=utf8&useUnicode=true&serverTimezone=UTC&connectTimeout=10000"
    "&autoReconnect=true&allowPublicKeyRetrieval=TRUE",
])
def test_allowlisted_params_are_ignored_with_a_warning(query, caplog):
    with caplog.at_level(logging.WARNING, logger="src.mysql_tls"):
        assert _request(query).enabled is None
    assert "Ignoring DB_URL connection parameter" in caplog.text


def test_allow_public_key_retrieval_false_is_rejected_not_ignored():
    with pytest.raises(MySQLURLError, match="allowpublickeyretrieval=false"):
        _request("allowPublicKeyRetrieval=false")


@pytest.mark.parametrize("key", [
    "sslCa", "sslCert", "sslKey", "sslCipher", "sslFactory",
    "trustCertificateKeyStoreUrl", "trustCertificateKeyStorePassword", "trustStore",
    "clientCertificateKeyStoreUrl", "clientCertificateKeyStoreType",
    "tlsVersions", "enabledTLSProtocols", "enabledSSLCipherSuites",
])
def test_security_relevant_params_are_never_silently_ignored(key):
    with pytest.raises(MySQLURLError, match="security-relevant"):
        _request(f"sslMode=VERIFY_IDENTITY&{key}=x")


def test_allowlist_contains_nothing_security_relevant():
    assert IGNORED_DB_URL_PARAMS  # small and documented
    assert not [key for key in IGNORED_DB_URL_PARAMS if _is_security_param(key)]
    for key in ("sslmode", "usessl", "requiressl", "verifyservercertificate"):
        assert _is_security_param(key)


@pytest.mark.parametrize("query", ["sslMode", "=VERIFY_IDENTITY"])
def test_malformed_query_segments_fail(query):
    with pytest.raises(MySQLURLError, match="name=value"):
        _request(query)


# --- effective decision and precedence -----------------------------------------


def test_url_alone_enables_tls_with_default_bundle(default_ca):
    config = resolve_mysql_tls("", f"{BASE}?sslMode=VERIFY_IDENTITY", default_ca)
    assert config.enabled and config.ca_path == default_ca
    assert "sslMode=VERIFY_IDENTITY" in config.source


def test_default_bundle_constant_is_the_baked_rds_path():
    # Pinned to the Dockerfile's download target.
    import inspect

    default = inspect.signature(resolve_mysql_tls).parameters["default_ca"].default
    assert default == "/app/certs/rds-global-bundle.pem"


def test_mysql_ssl_ca_takes_precedence_for_the_bundle(monkeypatch, default_ca, custom_ca):
    _configure(monkeypatch, db_url=f"{BASE}?sslMode=VERIFY_IDENTITY", mysql_ssl_ca=custom_ca)
    config = mysql_tls.effective_mysql_tls(settings)
    assert config.ca_path == custom_ca
    context = mysql_connection_kwargs(settings)["ssl"]
    assert context.verify_mode == ssl.CERT_REQUIRED and context.check_hostname


@pytest.mark.parametrize("query", ["sslMode=DISABLED", "sslMode=PREFERRED", "useSSL=false"])
def test_url_cannot_downgrade_explicit_mysql_ssl_ca(monkeypatch, custom_ca, query, caplog):
    _configure(monkeypatch, db_url=f"{BASE}?{query}", mysql_ssl_ca=custom_ca)
    with caplog.at_level(logging.WARNING, logger="src.mysql_tls"):
        kwargs = mysql_connection_kwargs(settings)
    assert isinstance(kwargs["ssl"], ssl.SSLContext)
    assert "MySQL TLS stays on" in caplog.text


def test_mysql_ssl_ca_alone_works_as_before(monkeypatch, custom_ca):
    _configure(monkeypatch, mysql_ssl_ca=custom_ca)
    kwargs = _mysql_connection_kwargs()
    assert set(kwargs) == {"host", "port", "user", "password", "db", "ssl"}
    assert kwargs["host"] == settings.mysql_host


def test_mysql_ssl_ca_still_validates_the_url(monkeypatch, custom_ca):
    _configure(monkeypatch, db_url=f"{BASE}?sslMode=bogus", mysql_ssl_ca=custom_ca)
    with pytest.raises(MySQLURLError):
        _mysql_connection_kwargs()


@pytest.mark.parametrize("db_url", [
    "", BASE, f"{BASE}?sslMode=DISABLED", f"{BASE}?sslMode=PREFERRED", f"{BASE}?useSSL=false",
])
def test_no_tls_without_a_request_or_mysql_ssl_ca(monkeypatch, default_ca, db_url):
    _configure(monkeypatch, db_url=db_url)
    assert "ssl" not in _mysql_connection_kwargs()


def test_no_sslmode_no_ca_kwargs_unchanged(monkeypatch):
    """The legacy (pre-sslMode) kwargs, exactly."""
    _configure(monkeypatch, db_url=f"jdbc:mysql://{HOST}:3307")
    monkeypatch.setattr(settings, "db_username", "svc")
    monkeypatch.setattr(settings, "db_password", "pw")
    assert _mysql_connection_kwargs() == {
        "host": HOST, "port": 3307, "user": "svc", "password": "pw",
        "db": settings.mysql_database,
    }


def test_missing_default_bundle_is_a_clear_startup_error(monkeypatch, tmp_path):
    missing = str(tmp_path / "no-such-bundle.pem")
    monkeypatch.setattr(mysql_tls, "DEFAULT_MYSQL_SSL_CA", missing)
    _configure(monkeypatch, db_url=f"{BASE}?sslMode=REQUIRED")
    with pytest.raises(MySQLTLSError) as excinfo:
        _mysql_connection_kwargs()
    assert missing in str(excinfo.value)
    assert "sslMode=REQUIRED" in str(excinfo.value)
    assert "MYSQL_SSL_CA" in str(excinfo.value)  # says how to point at another bundle


# --- every connection path gets TLS from the URL alone --------------------------


async def _run_store_from_url(monkeypatch):
    """RunStore.create with DB_URL requesting TLS and the pool faked."""
    _configure(monkeypatch, db_url=f"{BASE}?sslMode=VERIFY_IDENTITY")
    pool = _FakePool(row=("Ssl_cipher", "TLS_AES_256_GCM_SHA384"))
    passed = {}

    async def fake_create_mysql_pool(**kwargs):
        passed.update(kwargs)
        return pool

    async def skip_schema(self):
        pass

    monkeypatch.setattr("src.pipeline.run_store.create_mysql_pool", fake_create_mysql_pool)
    monkeypatch.setattr(RunStore, "_ensure_schema", skip_schema)
    return await RunStore.create(), passed, pool


async def test_run_store_pool_gets_tls_from_url_and_verifies(monkeypatch, default_ca):
    _, passed, pool = await _run_store_from_url(monkeypatch)
    assert passed["host"] == HOST
    assert passed["ssl"].verify_mode == ssl.CERT_REQUIRED and passed["ssl"].check_hostname
    assert pool.conn.cursor_obj.executed == ["SHOW SESSION STATUS LIKE 'Ssl_cipher'"]


async def test_run_store_unencrypted_session_fails_with_url_tls(monkeypatch, default_ca):
    _configure(monkeypatch, db_url=f"{BASE}?sslMode=VERIFY_IDENTITY")
    pool = _FakePool(row=("Ssl_cipher", ""))

    async def fake_create_mysql_pool(**kwargs):
        return pool

    monkeypatch.setattr("src.pipeline.run_store.create_mysql_pool", fake_create_mysql_pool)
    with pytest.raises(MySQLTLSError, match="DB_URL sslMode"):
        await RunStore.create()
    assert pool.closed


async def test_run_store_bad_url_fails_before_any_pool(monkeypatch):
    _configure(monkeypatch, db_url=f"{BASE}?sslMode=ALLOW")
    called = []

    async def fake_pool(**kwargs):
        called.append(kwargs)

    monkeypatch.setattr("src.pipeline.run_store.create_mysql_pool", fake_pool)
    with pytest.raises(MySQLURLError):
        await RunStore.create()
    assert called == []


async def test_expression_store_pool_gets_tls_from_url(monkeypatch, default_ca):
    from src.expression_context.store import MySQLExpressionContextStore

    _configure(monkeypatch, db_url=f"{BASE}?sslMode=VERIFY_CA")
    pool = _FakePool(row=("Ssl_cipher", "TLS_AES_128_GCM_SHA256"))
    passed = {}

    async def fake_create_mysql_pool(**kwargs):
        passed.update(kwargs)
        return pool

    monkeypatch.setattr("src.mysql_tls.create_mysql_pool", fake_create_mysql_pool)
    store = await MySQLExpressionContextStore.create()
    assert store.pool is pool
    assert passed["ssl"].verify_mode == ssl.CERT_REQUIRED
    assert pool.conn.cursor_obj.executed == ["SHOW SESSION STATUS LIKE 'Ssl_cipher'"]


async def test_expression_store_without_tls_skips_probe(monkeypatch):
    from src.expression_context.store import MySQLExpressionContextStore

    _configure(monkeypatch, db_url=f"{BASE}?sslMode=DISABLED")
    pool = _FakePool(row=None)
    passed = {}

    async def fake_create_pool(**kwargs):
        passed.update(kwargs)
        return pool

    monkeypatch.setattr(aiomysql, "create_pool", fake_create_pool)
    await MySQLExpressionContextStore.create()
    assert "ssl" not in passed
    assert pool.conn.cursor_obj.executed == []


async def test_grants_read_connection_gets_tls_from_url(monkeypatch, default_ca):
    store, pool_kwargs, _ = await _run_store_from_url(monkeypatch)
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


async def test_grants_read_without_pool_kwargs_still_gets_tls_from_url(monkeypatch, default_ca):
    """A RunStore built from a bare pool (e.g. by a script) resolves kwargs itself."""
    _configure(monkeypatch, db_url=f"{BASE}?useSSL=true")
    recorded = {}

    class _Stop(Exception):
        pass

    async def recording_connect(**kwargs):
        recorded.update(kwargs)
        raise _Stop

    monkeypatch.setattr("src.mysql_tls.connect_mysql", recording_connect)
    with pytest.raises(_Stop):
        await RunStore(_FakePool(row=None)).list_active_external_grants()
    assert recorded["ssl"].verify_mode == ssl.CERT_REQUIRED


async def test_migrate_script_pool_gets_tls_from_url(monkeypatch, default_ca):
    from src.scripts import migrate_users_to_mysql as script

    _configure(monkeypatch, db_url=f"{BASE}?sslMode=VERIFY_IDENTITY")
    recorded = {}

    async def recording_pool(**kwargs):
        recorded.update(kwargs)
        raise ConnectionRefusedError("stop here")

    monkeypatch.setattr("src.mysql_tls.create_mysql_pool", recording_pool)
    assert await script._run(script.parse_args([])) == 2
    assert recorded["ssl"].verify_mode == ssl.CERT_REQUIRED
    assert recorded["host"] == HOST


async def test_migrate_script_refuses_unencrypted_session(monkeypatch, default_ca, capsys):
    from src.scripts import migrate_users_to_mysql as script

    _configure(monkeypatch, db_url=f"{BASE}?sslMode=VERIFY_IDENTITY")
    pool = _FakePool(row=("Ssl_cipher", ""))

    async def fake_pool(**kwargs):
        return pool

    monkeypatch.setattr("src.mysql_tls.create_mysql_pool", fake_pool)
    assert await script._run(script.parse_args([])) == 2
    assert pool.closed
    assert "TLS check failed" in capsys.readouterr().err
