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
    ("verifyServerCertificate=true", True),
    ("verifyServerCertificate=TRUE&sslMode=VERIFY_IDENTITY", True),
])
def test_legacy_ssl_params(query, enabled):
    assert _request(query).enabled is enabled


@pytest.mark.parametrize("query", [
    "sslMode=VERIFY_IDENTITY&useSSL=false",
    "sslMode=DISABLED&useSSL=true",
    "sslMode=PREFERRED&requireSSL=true",
    "useSSL=false&requireSSL=true",
    "sslMode=DISABLED&verifyServerCertificate=true",
    "useSSL=false&verifyServerCertificate=true",
    "sslMode=PREFERRED&verifyServerCertificate=true",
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


def test_unknown_params_rejected_without_echoing_names_or_values():
    with pytest.raises(MySQLURLError, match="unsupported or malformed query parameter") as excinfo:
        _request("sslMode=REQUIRED&zeroDateTimeBehavior=CONVERT_TO_NULL&rewriteBatchedStatements=true")
    message = str(excinfo.value).lower()
    assert "zerodatetimebehavior" not in message and "rewritebatchedstatements" not in message
    assert "convert_to_null" not in message


@pytest.mark.parametrize("query", [
    "characterEncoding=UTF-8",
    "useUnicode=true",
    "serverTimezone=UTC",
    "connectTimeout=5000",
    "autoReconnect=true",
    "serverTimezone=America/New_York",
    "characterEncoding=utf8&useUnicode=true&serverTimezone=UTC&connectTimeout=10000"
    "&autoReconnect=true",
])
def test_allowlisted_params_are_ignored_with_a_warning(query, caplog):
    with caplog.at_level(logging.WARNING, logger="src.mysql_tls"):
        assert _request(query).enabled is None
    assert "Ignoring DB_URL connection parameter" in caplog.text


def test_allow_public_key_retrieval_is_not_on_the_ignore_list():
    assert "allowpublickeyretrieval" not in IGNORED_DB_URL_PARAMS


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


# --- review fixes: smuggling, secrets, no-effect security params ----------------

# "aabbccddeeff" is the invalid IPv6 literal from the round-4 review: an
# AddressValueError quoting it must not ride along in the exception chain.
SECRETS = ("demo-secret", "another-secret", "aabbccddeeff")


def _exception_chain(exc: BaseException) -> list:
    """Every exception reachable through __cause__ AND __context__, recursively."""
    found, stack = [], [exc]
    while stack:
        current = stack.pop()
        if current is None or any(current is seen for seen in found):
            continue
        found.append(current)
        stack += [current.__cause__, current.__context__]
    return found


def _assert_no_secret(exc: BaseException, *texts: str) -> None:
    chain = []
    for link in _exception_chain(exc):
        chain += [str(link), repr(link)]
    for text in chain + list(texts):
        for secret in SECRETS:
            assert secret not in text, text


@pytest.mark.parametrize("db_url,match", [
    # ';' would make "true;sslMode=VERIFY_IDENTITY" the value of useUnicode.
    ("jdbc:mysql://db:3306/acgc?useUnicode=true;sslMode=VERIFY_IDENTITY", "';'"),
    ("jdbc:mysql://db:3306/acgc?sslMode=VERIFY_IDENTITY;useUnicode=true", "';'"),
    # Fragment text must never be read as a query.
    ("jdbc:mysql://db:3306/acgc#fragment?sslMode=REQUIRED", "fragment"),
    ("jdbc:mysql://db:3306/acgc?sslMode=REQUIRED#x", "fragment"),
    # Percent-encoded separators inside an ignored parameter's value.
    ("jdbc:mysql://db:3306/acgc?useUnicode=true%3BsslMode%3DVERIFY_IDENTITY", "unexpected shape"),
    ("jdbc:mysql://db:3306/acgc?characterEncoding=utf8%26sslMode%3DDISABLED", "unexpected shape"),
    ("jdbc:mysql://db:3306/acgc?serverTimezone=UTC%20x", "unexpected shape"),
    ("jdbc:mysql://db:3306/acgc?connectTimeout=10s", "unexpected shape"),
    ("jdbc:mysql://db:3306/acgc?autoReconnect=maybe", "unexpected shape"),
])
def test_smuggled_parameters_fail_startup(monkeypatch, db_url, match):
    _configure(monkeypatch, db_url=db_url)
    with pytest.raises(MySQLURLError, match=match):
        _mysql_connection_kwargs()


SECRET_INPUTS = [
    ("mysql://svc:demo-secret@db:3306/acgc?password=another-secret", "unsupported scheme"),
    ("jdbc:mysql://svc:demo-secret@db:3306/acgc", "DB_USERNAME/DB_PASSWORD"),
    ("jdbc:mysql://svc@db:3306/acgc?password=demo-secret", "DB_USERNAME/DB_PASSWORD"),
    ("jdbc:mysql://db:3306/acgc?=demo-secret", "name=value"),
    ("jdbc:mysql://db:3306/acgc?demo-secret", "name=value"),
    ("jdbc:mysql://db:3306/acgc?password=demo-secret", "credentials \\(password\\)"),
    ("jdbc:mysql://db:3306/acgc?user=svc&password=demo-secret", "credentials \\(password, user\\)"),
    ("jdbc:mysql://db:3306/acgc?sslMode=demo-secret", "sslMode has an unsupported value"),
    ("jdbc:mysql://db:3306/acgc?useSSL=demo-secret", "useSSL has an unsupported value"),
    ("jdbc:mysql://db:3306/acgc?requireSSL=demo-secret", "requireSSL"),
    ("jdbc:mysql://db:3306/acgc?verifyServerCertificate=demo-secret", "verifyServerCertificate"),
    ("jdbc:mysql://db:3306/acgc?allowPublicKeyRetrieval=demo-secret", "allowPublicKeyRetrieval"),
    ("jdbc:mysql://db:3306/acgc?useUnicode=demo-secret", "useunicode"),
    ("jdbc:mysql://db:3306/acgc?sslMode=REQUIRED&sslMode=demo-secret", "more than once"),
    ("jdbc:mysql://db:demo-secret/acgc", "invalid port"),
    ("jdbc:mysql://db:3306/acgc?sslCa=demo-secret", "security-relevant"),
]

# Round-3 review inputs: decoded/encoded names, encoded userinfo, non-ASCII
# case folding, newline injection.
SECRET_INPUTS_R3 = [
    ("jdbc:mysql://db:3306/acgc?password%3Ddemo-secret=x", "unsupported or malformed query parameter"),
    ("jdbc:mysql://db:3306/acgc?pass%77ord=demo-secret", "unsupported or malformed query parameter"),
    ("jdbc:mysql://db:3306/acgc?x%0AFORGED=1", "unsupported or malformed query parameter"),
    ("jdbc:mysql://db:3306/acgc?x%0AFORGED%3Ddemo-secret=1", "unsupported or malformed query parameter"),
    ("jdbc:mysql://db:3306/acgc?demo-secret.\u017f=1", "non-ASCII"),
    ("jdbc:mysql://svc:demo-secret%40db:3306/acgc", "invalid host"),
    ("jdbc:mysql://demo-secret%2Edb:3306/acgc", "invalid host"),
    ("jdbc:mysql://db\ndemo-secret:3306/acgc", "control"),
    ("jdbc:mysql://db:3306/demo-secret%2Facgc", "invalid database path"),
    ("jdbc:mysql://db:3306/acgc/demo-secret", "invalid database path"),
    ("jdbc:mysql://db:3306/acgc?sslMode=DI\u017fABLED", "non-ASCII"),
    ("jdbc:mysql://db:3306/acgc?sslMode=DI%C5%BFABLED&x=demo-secret", "non-ASCII"),
    ("jdbc:mysql://db:3306/acgc?useSSL=fal%C5%BFe", "non-ASCII"),
    ("jdbc:mysql://db:3306/acgc?useUnicode=fal%C5%BFe", "non-ASCII"),
    ("jdbc:mysql://db:3306/acgc?sslMode=REQUIRED&sslMode=demo-secret%0A", "control characters"),
]

# Round-4 review inputs: punctuation in unrecognised names (echoed before),
# and an invalid IPv6 literal whose AddressValueError was left in __context__.
SECRET_INPUTS_R4 = [
    ("jdbc:mysql://db:3306/acgc?demo-secret=x", "unsupported or malformed query parameter"),
    ("jdbc:mysql://db:3306/acgc?sslMode=REQUIRED&demo-secret=x", "unsupported or malformed"),
    ("jdbc:mysql://db:3306/acgc?demo-secret.a.b=1", "unsupported or malformed query parameter"),
    ("jdbc:mysql://db:3306/acgc?x_y.demo-secret=1", "unsupported or malformed query parameter"),
    ("jdbc:mysql://db:3306/acgc?demo-secret=x&demo-secret=y", "unsupported or malformed"),
    ("jdbc:mysql://db:3306/acgc?sslDemo-secret=1", "unsupported or malformed query parameter"),
    ("jdbc:mysql://[aabbccddeeff::1]:3306/acgc", "invalid bracketed IPv6 host"),
    ("jdbc:mysql://[aabbccddeeff::1]:3306/acgc?sslMode=VERIFY_IDENTITY", "invalid bracketed IPv6"),
    ("jdbc:mysql://db:3306/acgc?sslMode=DI%C5%BFABLED", "non-ASCII"),
]

ALL_SECRET_INPUTS = SECRET_INPUTS + SECRET_INPUTS_R3 + SECRET_INPUTS_R4


@pytest.mark.parametrize("db_url,match", ALL_SECRET_INPUTS)
def test_errors_and_logs_never_contain_url_values_or_userinfo(monkeypatch, caplog, db_url, match):
    _configure(monkeypatch, db_url=db_url)
    with caplog.at_level(logging.DEBUG):
        with pytest.raises(MySQLURLError, match=match) as excinfo:
            _mysql_connection_kwargs()
    _assert_no_secret(excinfo.value, caplog.text)
    assert db_url not in str(excinfo.value)


def test_userinfo_is_never_passed_to_the_driver_as_host(monkeypatch):
    _configure(monkeypatch, db_url="jdbc:mysql://svc:demo-secret@db:3306/acgc")
    with pytest.raises(MySQLURLError):
        _mysql_connection_kwargs()


async def test_migrate_script_never_prints_url_secrets(monkeypatch, capsys):
    from src.scripts import migrate_users_to_mysql as script

    _configure(monkeypatch, db_url="jdbc:mysql://svc:demo-secret@db:3306/acgc?password=another-secret")
    assert await script._run(script.parse_args([])) == 2
    err = capsys.readouterr().err
    assert "DB_USERNAME/DB_PASSWORD" in err
    for secret in SECRETS:
        assert secret not in err


def test_verify_server_certificate_true_alone_enables_tls(monkeypatch, default_ca):
    _configure(monkeypatch, db_url=f"{BASE}?verifyServerCertificate=true")
    context = _mysql_connection_kwargs()["ssl"]
    assert context.verify_mode == ssl.CERT_REQUIRED and context.check_hostname


@pytest.mark.parametrize("query", [
    "allowPublicKeyRetrieval=true",
    "allowPublicKeyRetrieval=false",
    "sslMode=DISABLED&allowPublicKeyRetrieval=true",
    "sslMode=PREFERRED&allowPublicKeyRetrieval=true",
])
def test_allow_public_key_retrieval_rejected_without_tls(monkeypatch, default_ca, query):
    _configure(monkeypatch, db_url=f"{BASE}?{query}")
    with pytest.raises(MySQLURLError, match="allowPublicKeyRetrieval is only accepted with MySQL TLS on"):
        _mysql_connection_kwargs()


@pytest.mark.parametrize("value", ["true", "FALSE"])
def test_allow_public_key_retrieval_accepted_with_url_tls(monkeypatch, default_ca, value):
    _configure(monkeypatch, db_url=f"{BASE}?sslMode=VERIFY_IDENTITY&allowPublicKeyRetrieval={value}")
    assert isinstance(_mysql_connection_kwargs()["ssl"], ssl.SSLContext)


def test_allow_public_key_retrieval_accepted_with_mysql_ssl_ca(monkeypatch, custom_ca):
    _configure(monkeypatch, db_url=f"{BASE}?allowPublicKeyRetrieval=true", mysql_ssl_ca=custom_ca)
    assert isinstance(_mysql_connection_kwargs()["ssl"], ssl.SSLContext)


async def test_migrate_script_prints_missing_bundle_path(monkeypatch, tmp_path, capsys):
    from src.scripts import migrate_users_to_mysql as script

    missing = str(tmp_path / "no-such-bundle.pem")
    monkeypatch.setattr(mysql_tls, "DEFAULT_MYSQL_SSL_CA", missing)
    _configure(monkeypatch, db_url=f"{BASE}?sslMode=VERIFY_IDENTITY")
    assert await script._run(script.parse_args([])) == 2
    err = capsys.readouterr().err
    assert missing in err and "MYSQL_SSL_CA" in err and "sslMode=VERIFY_IDENTITY" in err


# --- host/port shape ------------------------------------------------------------


@pytest.mark.parametrize("db_url,host", [
    ("jdbc:mysql://[::1]:3306/acgc", "::1"),
    ("jdbc:mysql://[2001:db8::5]:3307", "2001:db8::5"),
    (f"{BASE}?sslMode=DISABLED", HOST),
])
def test_host_parsing(db_url, host):
    assert parse_jdbc_mysql_url(db_url).host == host


@pytest.mark.parametrize("db_url,match", [
    ("jdbc:mysql://:3306/acgc", "missing a host"),
    ("jdbc:mysql://[]:3306/acgc", "invalid bracketed IPv6"),
    ("jdbc:mysql://h1:3306,h2:3306/acgc", "single host"),
    ("jdbc:mysql://db:0/acgc", "invalid port"),
    ("jdbc:mysql://db:70000/acgc", "invalid port"),
    ("jdbc:mysql://db:/acgc", "invalid port"),
])
def test_bad_host_or_port_fails(db_url, match):
    with pytest.raises(MySQLURLError, match=match):
        parse_jdbc_mysql_url(db_url)


# --- round 3: every secret-bearing input through every entry point ---------------


def _texts_of(exc: BaseException) -> list:
    """The full traceback text plus str/repr of every exception in the chain
    (both __cause__ and __context__, recursively)."""
    import traceback

    texts = ["".join(traceback.format_exception(exc))]
    for link in _exception_chain(exc):
        texts += [str(link), repr(link)]
    return texts


def _check_diagnostics(texts, records=()):
    for text in texts:
        for secret in SECRETS:
            assert secret not in text, text
        assert "FORGED" not in text, text
    for record in records:
        message = record.getMessage()
        assert "\n" not in message and "\r" not in message, message


def _sync_entry_points():
    from src.expression_context import store as expression_store
    from src.pipeline import run_store

    return {
        "parse+validate": lambda url: db_url_tls_request(parse_jdbc_mysql_url(url).params),
        "run_store._parse_jdbc_mysql_host_port": run_store._parse_jdbc_mysql_host_port,
        "mysql_tls.mysql_connection_kwargs": lambda url: mysql_connection_kwargs(settings),
        "run_store._mysql_connection_kwargs": lambda url: run_store._mysql_connection_kwargs(),
        "expression_store.mysql_connection_kwargs":
            lambda url: expression_store.mysql_connection_kwargs(settings),
        "resolve_mysql_tls": lambda url: resolve_mysql_tls("", url),
    }


@pytest.mark.parametrize("db_url,match", ALL_SECRET_INPUTS)
async def test_secret_inputs_never_leak_from_any_entry_point(
    monkeypatch, caplog, capsys, default_ca, db_url, match,
):
    from src.expression_context.store import MySQLExpressionContextStore
    from src.scripts import migrate_users_to_mysql as script

    _configure(monkeypatch, db_url=db_url)
    reached = []

    async def fake_pool(**kwargs):
        reached.append(kwargs)
        raise AssertionError("a pool must never be created for a rejected DB_URL")

    monkeypatch.setattr("src.pipeline.run_store.create_mysql_pool", fake_pool)
    monkeypatch.setattr("src.mysql_tls.create_mysql_pool", fake_pool)

    with caplog.at_level(logging.DEBUG):
        for name, entry in _sync_entry_points().items():
            resolve_mysql_tls.cache_clear()
            try:
                result = entry(db_url)
            except MySQLURLError as exc:
                assert "\n" not in str(exc), name
                assert _exception_chain(exc) == [exc], name  # nothing chained
                _check_diagnostics(_texts_of(exc))
            else:
                # Only the parse-only entry point may accept a URL whose
                # problem is in a parameter value; its output must not leak.
                assert name == "run_store._parse_jdbc_mysql_host_port", name
                _check_diagnostics([repr(result), str(result)])
                _check_diagnostics([repr(parse_jdbc_mysql_url(db_url))])

        for create in (RunStore.create, MySQLExpressionContextStore.create):
            resolve_mysql_tls.cache_clear()
            with pytest.raises(MySQLURLError, match=match) as excinfo:
                await create()
            assert _exception_chain(excinfo.value) == [excinfo.value]
            _check_diagnostics(_texts_of(excinfo.value))

        resolve_mysql_tls.cache_clear()
        assert await script._run(script.parse_args([])) == 2

    err = capsys.readouterr().err
    assert err.startswith("Cannot connect to MySQL: DB_URL ")
    assert err.count("\n") == 1  # one diagnostic line, nothing injected
    _check_diagnostics([err, caplog.text], caplog.records)
    assert reached == []


@pytest.mark.parametrize("db_url", [
    "jdbc:mysql://db:3306/acgc?pass%77ord=demo-secret",
    "jdbc:mysql://db:3306/acgc?password%3Ddemo-secret=x",
])
def test_percent_encoded_names_are_never_decoded_into_credentials(db_url):
    with pytest.raises(MySQLURLError) as excinfo:
        parse_jdbc_mysql_url(db_url)
    assert str(excinfo.value).startswith(
        "DB_URL contains an unsupported or malformed query parameter."
    )
    assert "password" not in str(excinfo.value).split(".")[0]


def test_parsed_url_repr_and_str_redact_values():
    parsed = parse_jdbc_mysql_url(
        "jdbc:mysql://db:3306/acgc?sslMode=demo-secret&serverTimezone=another-secret"
    )
    for text in (repr(parsed), str(parsed), f"{parsed}", repr([parsed])):
        assert "demo-secret" not in text and "another-secret" not in text
        assert "sslmode" in text and "servertimezone" in text and "'db'" in text
    # Other parsed objects hold only canonical, validated text.
    req = db_url_tls_request(parse_jdbc_mysql_url(f"{BASE}?useSSL=true").params)
    assert repr(req) == (
        "DbUrlTLSRequest(enabled=True, reason='DB_URL useSSL=true', public_key_retrieval=False)"
    )


@pytest.mark.parametrize("value", ["DIſABLED", "DI%C5%BFABLED", "diſabled"])
def test_sslmode_matching_is_ascii_only(value):
    url = f"{BASE}?sslMode={value}"
    with pytest.raises(MySQLURLError, match="non-ASCII") as excinfo:
        db_url_tls_request(parse_jdbc_mysql_url(url).params)
    assert "ſ" not in str(excinfo.value)


@pytest.mark.parametrize("db_url,host,port,database", [
    ("jdbc:mysql://host:3306/db", "host", 3306, "db"),
    ("jdbc:mysql://host:3306/db?", "host", 3306, "db"),
    ("jdbc:mysql://host:3306", "host", 3306, ""),
    ("jdbc:mysql://host:3306/", "host", 3306, ""),
    ("jdbc:mysql://host:3306/db?sslMode=VERIFY_IDENTITY", "host", 3306, "db"),
    ("jdbc:mysql://acgc-prod.abc123xyz.us-east-1.rds.amazonaws.com:3306/acgc?sslMode=VERIFY_IDENTITY",
     "acgc-prod.abc123xyz.us-east-1.rds.amazonaws.com", 3306, "acgc"),
    ("jdbc:mysql://10.0.12.7:3307/acgc_test", "10.0.12.7", 3307, "acgc_test"),
    ("jdbc:mysql://[2001:db8::5]:3306/acgc", "2001:db8::5", 3306, "acgc"),
    ("jdbc:mysql://localhost.:3306/acgc", "localhost.", 3306, "acgc"),
])
def test_plain_urls_still_parse(db_url, host, port, database):
    parsed = parse_jdbc_mysql_url(db_url)
    assert (parsed.host, parsed.port, parsed.database) == (host, port, database)


@pytest.mark.parametrize("db_url", [
    "jdbc:mysql://db%2Eexample:3306/acgc",
    "jdbc:mysql://db_example:3306/acgc",
    "jdbc:mysql://-db:3306/acgc",
    "jdbc:mysql://db..example:3306/acgc",
    "jdbc:mysql://::1:3306/acgc",
    "jdbc:mysql://[::1%25eth0]:3306/acgc",
    "jdbc:mysql://[not-ipv6]:3306/acgc",
    "jdbc:mysql://db :3306/acgc",
    "jdbc:mysql://db:+3306/acgc",
    "jdbc:mysql://db:3306/acgc%20x",
    "jdbc:mysql://db:3306/ac gc",
])
def test_strict_authority_and_database_rejections(db_url):
    with pytest.raises(MySQLURLError) as excinfo:
        parse_jdbc_mysql_url(db_url)
    message = str(excinfo.value)
    assert db_url not in message and "\n" not in message


# --- round 4: only recognised names are ever echoed; nothing chained ------------


@pytest.mark.parametrize("name", [
    "a.b", "x_y", "demo-secret", "zeroDateTimeBehavior", "rewriteBatchedStatements",
    "sslCa", "trustStore", "Ab1", "a" * 64,
])
def test_unrecognised_names_are_rejected_without_echo(monkeypatch, caplog, name):
    url = f"{BASE}?sslMode=VERIFY_IDENTITY&{name}=1"
    _configure(monkeypatch, db_url=url)
    with caplog.at_level(logging.DEBUG):
        with pytest.raises(MySQLURLError, match="unsupported or malformed query parameter") as excinfo:
            _mysql_connection_kwargs()
    texts = _texts_of(excinfo.value) + [caplog.text]
    for text in texts:
        assert name not in text and name.lower() not in text, text
    assert _exception_chain(excinfo.value) == [excinfo.value]


def test_known_names_are_the_only_ones_echoed():
    from src.mysql_tls import KNOWN_DB_URL_PARAMS

    assert KNOWN_DB_URL_PARAMS == {
        "sslmode", "usessl", "requiressl", "verifyservercertificate",
        "allowpublickeyretrieval", "user", "password", "password1", "password2",
        "password3", "characterencoding", "useunicode", "servertimezone",
        "connecttimeout", "autoreconnect",
    }
    assert all(name.isalnum() and name.isascii() for name in KNOWN_DB_URL_PARAMS)


def test_db_url_tls_request_direct_callers_never_see_unknown_names_echoed():
    with pytest.raises(MySQLURLError) as excinfo:
        db_url_tls_request((("demo-secret", "x"), ("demo-secret", "y")))
    assert "demo-secret" not in str(excinfo.value)
    assert "more than once" not in str(excinfo.value)


def test_hand_built_parsed_url_repr_hides_unrecognised_names():
    from src.mysql_tls import JdbcMySQLUrl

    parsed = JdbcMySQLUrl(
        host="db", port=3306, database="acgc",
        params=(("sslmode", "demo-secret"), ("demo-secret", "another-secret")),
    )
    for text in (repr(parsed), str(parsed)):
        _check_diagnostics([text])
        assert "sslmode" in text and "1 unrecognised" in text


def test_invalid_ipv6_leaves_no_exception_context():
    with pytest.raises(MySQLURLError, match="invalid bracketed IPv6 host") as excinfo:
        parse_jdbc_mysql_url("jdbc:mysql://[aabbccddeeff::1]:3306/acgc")
    assert excinfo.value.__cause__ is None and excinfo.value.__context__ is None
    assert not excinfo.value.__suppress_context__  # not hidden: absent


@pytest.mark.parametrize("value", ["DI%C5%BFABLED", "x%0Ay", "a%00b", "caf%C3%A9"])
def test_parse_rejects_non_ascii_or_control_decoded_values(value):
    with pytest.raises(MySQLURLError, match="non-ASCII or control characters"):
        parse_jdbc_mysql_url(f"{BASE}?serverTimezone={value}")


def test_mysql_tls_raises_are_never_inside_except_blocks():
    """Static audit: every MySQLURLError is raised outside an except handler,
    so no caught exception (which could quote the URL) is chained to it."""
    import ast
    import inspect

    tree = ast.parse(inspect.getsource(mysql_tls))
    offenders = []
    for handler in ast.walk(tree):
        if isinstance(handler, ast.ExceptHandler):
            for node in ast.walk(handler):
                if isinstance(node, ast.Raise) and node.exc is not None:
                    source = ast.unparse(node.exc)
                    if "_url_error" in source or "MySQLURLError" in source:
                        offenders.append(source)
    assert offenders == []
