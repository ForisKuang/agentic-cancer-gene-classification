"""MySQL persistence for users, curator requests and role changes, mixed into RunStore.

`users` is the source of truth for who may use the app and with which role
(viewer, curator or admin) and status (pending, active or disabled). Roles
and statuses are app-authoritative: a login refreshes identity fields and
counters but never changes an existing user's role or status. Only
set_role, set_status and an approved curator request change them, and each
change appends a `role_changes` row in the same transaction.

`curator_requests` holds viewer requests for the curator role; the
`pending_email` generated column carries a unique index so an email has at
most one pending request, enforced by the database.

`role_changes` is insert-only: this module never updates or deletes it.

`external_access_grants` holds admin-managed access for individual addresses
outside the allowlists. Rows are never deleted: a revocation sets revoked_at
and revoked_by, so the table is its own audit trail. The `unrevoked_email`
generated column carries a unique index, so an email has at most one
unrevoked grant (which may have expired), enforced by the database.

Emails and actors are normalized at every entry point (normalize_identity:
Unicode NFC, stripped, lowercased) and stored in utf8mb4_bin columns, so
MySQL compares them exactly like FakeUserStore does; an accent- or
case-insensitive collation would make `jose@` and `josé@` the same user.
Requires MySQL >= 8.0.19 (INSERT ... AS alias) and >= 8.0.16 (enforced CHECK).

FakeUserStore (src/pipeline/user_store_fake.py) implements the same
UserStore protocol in memory; tests/test_user_store_contract.py runs one
suite against both.
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import json
import logging
import random
import unicodedata
from contextlib import asynccontextmanager
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from typing import Any, AsyncIterator, Dict, List, Optional, Protocol, Tuple

import pymysql

from src.auth import UserStoreUnavailable, describe_store_error

logger = logging.getLogger(__name__)

ROLES = ("viewer", "curator", "admin")
STATUSES = ("pending", "active", "disabled")
REQUEST_STATUSES = ("pending", "approved", "rejected")
ROLE_CHANGE_FIELDS = ("role", "status")

# Bootstrap admin grants (grant_bootstrap_admin) are logged under this fixed
# actor, which is how a later grant attempt recognizes an earlier one.
BOOTSTRAP_ACTOR = "system:migration"
BOOTSTRAP_GRANTED = "granted"
BOOTSTRAP_ALREADY_ADMIN = "already admin"
BOOTSTRAP_PREVIOUSLY_GRANTED = "previously granted"

DEFAULT_PAGE_LIMIT = 50
MAX_PAGE_LIMIT = 500

_ER_DUP_ENTRY = 1062
_ER_LOCK_DEADLOCK = 1213
# change_user_access retries a transaction InnoDB chose as a deadlock victim.
_DEADLOCK_ATTEMPTS = 3
# add_external_grant retries a transaction that lost a race for the same
# email: concurrent adds take gap locks on the missing row, so all but one
# deadlock (1213) or hit the unique index (1062). A retry finds the winner's
# grant and returns it, keeping the add idempotent.
_GRANT_ADD_ATTEMPTS = 8
_GRANT_ADD_RETRY_MAX_SECONDS = 0.05

_CREATE_USERS_TABLE_SQL = """
CREATE TABLE IF NOT EXISTS users (
    email VARCHAR(255) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin NOT NULL,
    name VARCHAR(255) NOT NULL,
    -- search_key(name) / search_key(email), computed in Python (see search_key).
    name_search VARCHAR(1024) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin NOT NULL,
    email_search VARCHAR(1024) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin NOT NULL,
    picture VARCHAR(2048) NULL,
    domain VARCHAR(255) NOT NULL,
    provider VARCHAR(32) NOT NULL,
    status VARCHAR(16) NOT NULL,
    role VARCHAR(16) NOT NULL,
    role_updated_by VARCHAR(255) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin NULL,
    role_updated_at DATETIME(6) NULL,
    groups_json JSON NOT NULL,
    claims_json JSON NOT NULL,
    first_login_at DATETIME(6) NOT NULL,
    last_login_at DATETIME(6) NOT NULL,
    login_count INT UNSIGNED NOT NULL DEFAULT 0,
    annotation_count BIGINT UNSIGNED NOT NULL DEFAULT 0,
    last_annotation_at DATETIME(6) NULL,
    created_at DATETIME(6) NOT NULL,
    updated_at DATETIME(6) NOT NULL,
    PRIMARY KEY (email),
    INDEX idx_users_last_login (last_login_at, email),
    INDEX idx_users_role_status (role, status),
    CONSTRAINT chk_users_email_lower CHECK (CAST(email AS BINARY) = CAST(LOWER(email) AS BINARY)),
    CONSTRAINT chk_users_role CHECK (role IN ('viewer', 'curator', 'admin')),
    CONSTRAINT chk_users_status CHECK (status IN ('pending', 'active', 'disabled'))
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci
"""

# pending_email is the email while the request is pending and NULL after it is
# decided; a unique index ignores NULLs, so it allows one pending row per email.
_CREATE_CURATOR_REQUESTS_TABLE_SQL = """
CREATE TABLE IF NOT EXISTS curator_requests (
    id BIGINT AUTO_INCREMENT PRIMARY KEY,
    email VARCHAR(255) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin NOT NULL,
    reason TEXT NOT NULL,
    affiliation VARCHAR(255) NOT NULL,
    expertise TEXT NOT NULL,
    orcid VARCHAR(32) NULL,
    status VARCHAR(16) NOT NULL DEFAULT 'pending',
    reviewer_email VARCHAR(255) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin NULL,
    decided_at DATETIME(6) NULL,
    review_note TEXT NULL,
    created_at DATETIME(6) NOT NULL,
    pending_email VARCHAR(255) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin
        GENERATED ALWAYS AS (CASE WHEN status = 'pending' THEN email ELSE NULL END) STORED,
    UNIQUE INDEX uq_curator_requests_pending_email (pending_email),
    INDEX idx_curator_requests_email (email, id),
    INDEX idx_curator_requests_status (status, id),
    CONSTRAINT chk_curator_requests_status CHECK (status IN ('pending', 'approved', 'rejected'))
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci
"""

_CREATE_ROLE_CHANGES_TABLE_SQL = """
CREATE TABLE IF NOT EXISTS role_changes (
    id BIGINT AUTO_INCREMENT PRIMARY KEY,
    email VARCHAR(255) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin NOT NULL,
    field VARCHAR(16) NOT NULL,
    old_value VARCHAR(16) NULL,
    new_value VARCHAR(16) NOT NULL,
    actor VARCHAR(255) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin NOT NULL,
    reason TEXT NULL,
    request_id BIGINT NULL,
    created_at DATETIME(6) NOT NULL,
    INDEX idx_role_changes_email (email, id),
    INDEX idx_role_changes_request_id (request_id),
    CONSTRAINT chk_role_changes_field CHECK (field IN ('role', 'status'))
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci
"""

# unrevoked_email is the email until the grant is revoked and NULL after; a
# unique index ignores NULLs, so it allows one unrevoked grant per email.
_CREATE_EXTERNAL_ACCESS_GRANTS_TABLE_SQL = """
CREATE TABLE IF NOT EXISTS external_access_grants (
    id BIGINT AUTO_INCREMENT PRIMARY KEY,
    email VARCHAR(255) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin NOT NULL,
    granted_by VARCHAR(255) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin NOT NULL,
    reason TEXT NOT NULL,
    created_at DATETIME(6) NOT NULL,
    expires_at DATETIME(6) NULL,
    revoked_at DATETIME(6) NULL,
    revoked_by VARCHAR(255) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin NULL,
    unrevoked_email VARCHAR(255) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin
        GENERATED ALWAYS AS (CASE WHEN revoked_at IS NULL THEN email ELSE NULL END) STORED,
    UNIQUE INDEX uq_external_access_grants_unrevoked (unrevoked_email),
    INDEX idx_external_access_grants_email (email, id),
    CONSTRAINT chk_external_access_grants_email_lower
        CHECK (CAST(email AS BINARY) = CAST(LOWER(email) AS BINARY))
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci
"""

_USER_COLUMNS = (
    "email, name, picture, domain, provider, status, role, role_updated_by, role_updated_at, "
    "groups_json, claims_json, first_login_at, last_login_at, login_count, annotation_count, "
    "last_annotation_at, created_at, updated_at"
)
_REQUEST_COLUMNS = (
    "id, email, reason, affiliation, expertise, orcid, status, reviewer_email, decided_at, "
    "review_note, created_at"
)
_ROLE_CHANGE_COLUMNS = (
    "id, email, field, old_value, new_value, actor, reason, request_id, created_at"
)

_GRANT_COLUMNS = (
    "id, email, granted_by, reason, created_at, expires_at, revoked_at, revoked_by"
)

# The active-grants read (auth's cache refresh). It runs on its own short-lived
# connection, never one from the shared pool, so the caller can cancel it at
# any point (auth.refresh_external_grants does, at
# EXTERNAL_GRANTS_READ_TIMEOUT_SECONDS) without leaving the pool a closed
# connection and its waiters stranded. MAX_EXECUTION_TIME (MySQL >= 5.7.8)
# also stops the statement on the server at the same deadline.
_ACTIVE_GRANTS_SQL = (
    "SELECT /*+ MAX_EXECUTION_TIME({max_ms}) */ " + _GRANT_COLUMNS + " FROM external_access_grants "
    "WHERE unrevoked_email IS NOT NULL AND (expires_at IS NULL OR expires_at > %s) ORDER BY id"
)

_INSERT_ROLE_CHANGE_SQL = (
    "INSERT INTO role_changes (email, field, old_value, new_value, actor, reason, request_id, "
    "created_at) VALUES (%s, %s, %s, %s, %s, %s, %s, %s)"
)


# ---------------------------------------------------------------------------
# Errors
# ---------------------------------------------------------------------------


class UserNotFound(LookupError):
    """No user row for the given email."""


class CuratorRequestNotFound(LookupError):
    """No curator request with the given id."""


class CuratorRequestAlreadyDecided(Exception):
    """The curator request was already approved or rejected."""


class DuplicatePendingCuratorRequest(Exception):
    """The email already has a pending curator request."""


class CuratorRequestIneligible(Exception):
    """Approval requires an active viewer, checked under the transaction lock."""


class LastActiveAdmin(Exception):
    """The change would leave no active admin."""


class ExternalGrantNotFound(LookupError):
    """No unrevoked external access grant for the given email."""


class ExternalGrantChanged(Exception):
    """The grant the caller meant to revoke is not the email's current
    unrevoked grant (it was revoked, and maybe replaced, since it was read)."""


# ---------------------------------------------------------------------------
# Records
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class UserRecord:
    email: str
    name: str
    picture: Optional[str]
    domain: str
    provider: str
    status: str
    role: str
    role_updated_by: Optional[str]
    role_updated_at: Optional[datetime]
    groups: List[str]
    claims: Dict[str, Any]
    first_login_at: datetime
    last_login_at: datetime
    login_count: int
    annotation_count: int
    last_annotation_at: Optional[datetime]
    created_at: datetime
    updated_at: datetime


@dataclass(frozen=True)
class CuratorRequest:
    id: int
    email: str
    reason: str
    affiliation: str
    expertise: str
    orcid: Optional[str]
    status: str
    reviewer_email: Optional[str]
    decided_at: Optional[datetime]
    review_note: Optional[str]
    created_at: datetime


@dataclass(frozen=True)
class RoleChange:
    id: int
    email: str
    field: str
    old_value: Optional[str]
    new_value: str
    actor: str
    reason: Optional[str]
    request_id: Optional[int]
    created_at: datetime


@dataclass(frozen=True)
class ExternalAccessGrant:
    id: int
    email: str
    granted_by: str
    reason: str
    created_at: datetime
    expires_at: Optional[datetime]
    revoked_at: Optional[datetime]
    revoked_by: Optional[str]

    def status(self, now: Optional[datetime] = None) -> str:
        """"revoked", "expired" or "active" at `now` (default: the current time)."""
        if self.revoked_at is not None:
            return "revoked"
        if self.expires_at is not None and to_utc(self.expires_at) <= to_utc(now or utc_now()):
            return "expired"
        return "active"


@dataclass(frozen=True)
class ExternalAccessGrantPage:
    grants: List[ExternalAccessGrant]
    next_cursor: Optional[str]


@dataclass(frozen=True)
class UserFilters:
    role: Optional[str] = None
    status: Optional[str] = None
    # Case-insensitive substring of email or name.
    search: Optional[str] = None


@dataclass(frozen=True)
class UserPage:
    users: List[UserRecord]
    # Pass back as `cursor` for the next page; None on the last page.
    next_cursor: Optional[str]


@dataclass(frozen=True)
class CuratorRequestPage:
    requests: List[CuratorRequest]
    next_cursor: Optional[str]


@dataclass(frozen=True)
class RoleChangePage:
    changes: List[RoleChange]
    next_cursor: Optional[str]


@dataclass(frozen=True)
class LoginIdentity:
    """Identity fields from the IdP, refreshed on every login."""

    email: str
    name: str
    picture: Optional[str] = None
    domain: Optional[str] = None
    provider: str = "google"
    groups: List[str] = field(default_factory=list)
    claims: Dict[str, Any] = field(default_factory=dict)


# ---------------------------------------------------------------------------
# Protocol
# ---------------------------------------------------------------------------


class UserStore(Protocol):
    """Users, curator requests and role changes. Implemented by RunStore
    (UserStoreMixin, MySQL) and FakeUserStore (in memory).

    Storage failures raise auth.UserStoreUnavailable; callers fail closed."""

    async def get_user(self, email: str) -> Optional[UserRecord]: ...

    async def upsert_login(
        self,
        identity: LoginIdentity,
        *,
        default_role: str,
        default_status: str,
        at: Optional[datetime] = None,
    ) -> UserRecord: ...

    async def import_user(self, user: UserRecord) -> bool: ...

    async def grant_bootstrap_admin(self, email: str, *, reason: str) -> str: ...

    async def set_role(
        self, email: str, role: str, *, actor: str, reason: Optional[str] = None,
        request_id: Optional[int] = None,
    ) -> Optional[RoleChange]: ...

    async def set_status(
        self, email: str, status: str, *, actor: str, reason: Optional[str] = None,
        request_id: Optional[int] = None,
    ) -> Optional[RoleChange]: ...

    async def change_user_access(
        self, email: str, *, role: Optional[str] = None, status: Optional[str] = None,
        actor: str, reason: Optional[str] = None,
    ) -> List[RoleChange]: ...

    async def incr_activity(self, email: str, n: int = 1, at: Optional[datetime] = None) -> bool: ...

    async def list_users(
        self, filters: Optional[UserFilters] = None, limit: int = DEFAULT_PAGE_LIMIT,
        cursor: Optional[str] = None,
    ) -> UserPage: ...

    async def count_admins(self, *, active_only: bool = True) -> int: ...

    async def create_curator_request(
        self, email: str, *, reason: str, affiliation: str, expertise: str,
        orcid: Optional[str] = None,
    ) -> CuratorRequest: ...

    async def get_pending_request(self, email: str) -> Optional[CuratorRequest]: ...

    async def get_curator_request(self, request_id: int) -> Optional[CuratorRequest]: ...

    async def list_requests(
        self, *, status: Optional[str] = None, email: Optional[str] = None,
        limit: int = DEFAULT_PAGE_LIMIT, cursor: Optional[str] = None,
    ) -> CuratorRequestPage: ...

    async def decide_request(
        self, request_id: int, approve: bool, reviewer: str, note: Optional[str] = None
    ) -> CuratorRequest: ...

    async def list_role_changes(
        self, *, email: Optional[str] = None, limit: int = DEFAULT_PAGE_LIMIT,
        cursor: Optional[str] = None,
    ) -> RoleChangePage: ...

    async def add_external_grant(
        self, email: str, *, granted_by: str, reason: str, expires_at: Optional[datetime] = None,
    ) -> Tuple[ExternalAccessGrant, bool]: ...

    async def revoke_external_grant(
        self, email: str, *, revoked_by: str, grant_id: Optional[int] = None,
    ) -> ExternalAccessGrant: ...

    async def list_external_grants(
        self, *, limit: int = DEFAULT_PAGE_LIMIT, cursor: Optional[str] = None,
    ) -> ExternalAccessGrantPage: ...

    async def list_active_external_grants(
        self, at: Optional[datetime] = None,
    ) -> List[ExternalAccessGrant]: ...


# ---------------------------------------------------------------------------
# Shared helpers (used by both implementations so they behave identically)
# ---------------------------------------------------------------------------


def normalize_identity(value: str) -> str:
    """Canonical form of an email or actor: Unicode NFC, stripped, lowercased.

    Every email/actor entering either store goes through this, and MySQL
    compares the result byte for byte (utf8mb4_bin), so two addresses are the
    same user only when their canonical forms are identical: `jose@` and
    `josé@` stay distinct, while a decomposed `jose\u0301@` is `josé@`."""
    return unicodedata.normalize("NFC", value or "").strip().lower()


def normalize_email(email: str) -> str:
    clean = normalize_identity(email)
    if not clean or "@" not in clean:
        raise ValueError(f"Invalid email: {email!r}")
    return clean


def normalize_actor(actor: str) -> str:
    """An actor/reviewer: usually an email, but service actors (e.g. a
    migration) need not contain '@'."""
    clean = normalize_identity(actor)
    if not clean:
        raise ValueError("actor must not be empty")
    return clean


def normalize_name(name: Optional[str]) -> str:
    return unicodedata.normalize("NFC", name or "").strip()


def search_key(value: Optional[str]) -> str:
    """The form names and emails are searched in: NFKC + full case folding.

    Both stores compare search_key(needle) as a plain substring of
    search_key(name) / search_key(email): MySQL against stored, binary-collated
    columns, so its LOWER()/collation rules never come into it. Under case
    folding 'ß' matches 'ss', 'İ' folds to 'i̇', and composed/decomposed
    accents are equal."""
    return unicodedata.normalize(
        "NFKC", unicodedata.normalize("NFKC", value or "").casefold()
    ).strip()


def to_json(value: Any, what: str) -> str:
    """Strict JSON text: no NaN/Infinity (MySQL's JSON type rejects them),
    no non-JSON types. Raises ValueError before anything touches storage."""
    try:
        return json.dumps(value, allow_nan=False)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{what} must be JSON-serializable (no NaN or Infinity)") from exc


def _json_round_trip(value: Any, what: str) -> Any:
    return json.loads(to_json(value, what))


def normalize_groups(groups: Any) -> List[Any]:
    """Groups as MySQL's JSON column returns them (tuples become lists)."""
    return _json_round_trip(list(groups or []), "groups")


def normalize_claims(claims: Any) -> Dict[str, Any]:
    """Claims as MySQL's JSON column returns them; non-JSON values are rejected."""
    return _json_round_trip(dict(claims or {}), "claims")


def check_role(role: str) -> str:
    if role not in ROLES:
        raise ValueError(f"Unknown role {role!r}; expected one of {ROLES}")
    return role


def check_status(status: str) -> str:
    if status not in STATUSES:
        raise ValueError(f"Unknown status {status!r}; expected one of {STATUSES}")
    return status


def prepare_import(user: UserRecord) -> UserRecord:
    """A complete user row for import_user, normalized like upsert_login
    (email, name, groups, claims, UTC times) and validated before any
    storage access; ValueError for anything the users table would reject."""
    email = normalize_email(user.email)
    check_role(user.role)
    check_status(user.status)
    if user.login_count < 0 or user.annotation_count < 0:
        raise ValueError("login_count and annotation_count must not be negative")
    return replace(
        user,
        email=email,
        name=normalize_name(user.name) or email,
        picture=user.picture or None,
        domain=user.domain or email.split("@")[-1],
        role_updated_by=None if user.role_updated_by is None else normalize_actor(user.role_updated_by),
        role_updated_at=None if user.role_updated_at is None else to_utc(user.role_updated_at),
        groups=normalize_groups(user.groups),
        claims=normalize_claims(user.claims),
        first_login_at=to_utc(user.first_login_at),
        last_login_at=to_utc(user.last_login_at),
        last_annotation_at=None if user.last_annotation_at is None else to_utc(user.last_annotation_at),
        created_at=to_utc(user.created_at),
        updated_at=to_utc(user.updated_at),
    )


def check_access_change(role: Optional[str], status: Optional[str]) -> None:
    """Validate change_user_access arguments before any storage access."""
    if role is None and status is None:
        raise ValueError("Give a role, a status, or both")
    if role is not None:
        check_role(role)
    if status is not None:
        check_status(status)


def check_grant_reason(reason: Optional[str]) -> str:
    clean = (reason or "").strip()
    if not clean:
        raise ValueError("reason must not be empty")
    return clean


def is_active_admin(role: str, status: str) -> bool:
    return role == "admin" and status == "active"


def check_limit(limit: int) -> int:
    if limit < 1:
        raise ValueError("limit must be at least 1")
    return min(limit, MAX_PAGE_LIMIT)


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def to_utc(value: datetime) -> datetime:
    """An aware UTC datetime (naive values are taken as UTC)."""
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def _to_db(value: Optional[datetime]) -> Optional[datetime]:
    return None if value is None else to_utc(value).replace(tzinfo=None)


def _from_db(value: Optional[datetime]) -> Optional[datetime]:
    return None if value is None else value.replace(tzinfo=timezone.utc)


def _b64(raw: str) -> str:
    return base64.urlsafe_b64encode(raw.encode()).decode().rstrip("=")


def _unb64(cursor: str) -> str:
    try:
        padded = cursor + "=" * (-len(cursor) % 4)
        return base64.b64decode(padded, altchars=b"-_", validate=True).decode("utf-8")
    except (binascii.Error, UnicodeDecodeError, ValueError) as exc:
        raise ValueError("Invalid cursor") from exc


def encode_user_cursor(last_login_at: datetime, email: str) -> str:
    return _b64(f"{to_utc(last_login_at).isoformat()}|{email}")


def decode_user_cursor(cursor: str) -> Tuple[datetime, str]:
    """Inverse of encode_user_cursor; ValueError for anything it didn't produce."""
    raw = _unb64(cursor)
    at_text, sep, email = raw.partition("|")
    if not sep or not email:
        raise ValueError("Invalid cursor")
    try:
        return to_utc(datetime.fromisoformat(at_text)), email
    except ValueError as exc:
        raise ValueError("Invalid cursor") from exc


def encode_id_cursor(row_id: int) -> str:
    return _b64(str(row_id))


def decode_id_cursor(cursor: str) -> int:
    raw = _unb64(cursor)
    if not raw.isdigit():
        raise ValueError("Invalid cursor")
    return int(raw)


# The LIKE escape character, named in every LIKE's ESCAPE clause. Not a
# backslash: whether '\\' in SQL text is an escape depends on the server's
# NO_BACKSLASH_ESCAPES mode, while '!' means the same under every sql_mode.
LIKE_ESCAPE = "!"


def escape_like(value: str) -> str:
    """`value` as a literal inside a LIKE pattern used with ESCAPE '!'."""
    return (
        value.replace(LIKE_ESCAPE, LIKE_ESCAPE * 2)
        .replace("%", LIKE_ESCAPE + "%")
        .replace("_", LIKE_ESCAPE + "_")
    )


def _loads(value: Any) -> Any:
    if value is None:
        return None
    return json.loads(value) if isinstance(value, (str, bytes)) else value


def _user_from_row(row) -> UserRecord:
    return UserRecord(
        email=row[0],
        name=row[1],
        picture=row[2],
        domain=row[3],
        provider=row[4],
        status=row[5],
        role=row[6],
        role_updated_by=row[7],
        role_updated_at=_from_db(row[8]),
        groups=list(_loads(row[9]) or []),
        claims=dict(_loads(row[10]) or {}),
        first_login_at=_from_db(row[11]),
        last_login_at=_from_db(row[12]),
        login_count=int(row[13]),
        annotation_count=int(row[14]),
        last_annotation_at=_from_db(row[15]),
        created_at=_from_db(row[16]),
        updated_at=_from_db(row[17]),
    )


def _request_from_row(row) -> CuratorRequest:
    return CuratorRequest(
        id=int(row[0]),
        email=row[1],
        reason=row[2],
        affiliation=row[3],
        expertise=row[4],
        orcid=row[5],
        status=row[6],
        reviewer_email=row[7],
        decided_at=_from_db(row[8]),
        review_note=row[9],
        created_at=_from_db(row[10]),
    )


def _grant_from_row(row) -> ExternalAccessGrant:
    return ExternalAccessGrant(
        id=int(row[0]),
        email=row[1],
        granted_by=row[2],
        reason=row[3],
        created_at=_from_db(row[4]),
        expires_at=_from_db(row[5]),
        revoked_at=_from_db(row[6]),
        revoked_by=row[7],
    )


def _role_change_from_row(row) -> RoleChange:
    return RoleChange(
        id=int(row[0]),
        email=row[1],
        field=row[2],
        old_value=row[3],
        new_value=row[4],
        actor=row[5],
        reason=row[6],
        request_id=None if row[7] is None else int(row[7]),
        created_at=_from_db(row[8]),
    )


# Errors that mean MySQL couldn't be reached or the statement failed; domain
# errors (UserNotFound, ...) and ValueError are raised before or around SQL
# and pass through untouched.
_STORE_ERRORS = (pymysql.err.MySQLError, OSError, asyncio.TimeoutError)


@asynccontextmanager
async def _store_errors(what: str) -> AsyncIterator[None]:
    try:
        yield
    except _STORE_ERRORS as exc:
        # Class and MySQL error code only: a driver message can quote row
        # data (e.g. an email). The cause stays chained for callers.
        logger.warning("User store %s failed: %s", what, describe_store_error(exc))
        raise UserStoreUnavailable(f"User store {what} failed") from exc


# ---------------------------------------------------------------------------
# MySQL implementation
# ---------------------------------------------------------------------------


class UserStoreMixin:
    """User store methods for RunStore (expects `self._pool`, autocommit on)."""

    _pool: Any
    # The pool's connection kwargs (RunStore.create sets them), for the
    # dedicated grants-read connection; None: built from settings.
    _connection_kwargs: Optional[Dict[str, Any]] = None

    async def _ensure_user_schema(self, cursor) -> None:
        await cursor.execute(_CREATE_USERS_TABLE_SQL)
        await cursor.execute(_CREATE_CURATOR_REQUESTS_TABLE_SQL)
        await cursor.execute(_CREATE_ROLE_CHANGES_TABLE_SQL)
        await cursor.execute(_CREATE_EXTERNAL_ACCESS_GRANTS_TABLE_SQL)

    @asynccontextmanager
    async def _user_transaction(self) -> AsyncIterator[Any]:
        """A cursor inside BEGIN/COMMIT on one pooled connection; rolls back
        on any exception (domain errors included) and re-raises it.

        A cancelled statement makes aiomysql close the connection, so the
        rollback then fails too. That failure must not replace the original
        exception (a CancelledError has to stay one), and the connection is
        closed so the pool discards it instead of reusing it."""
        async with self._pool.acquire() as conn:
            await conn.begin()
            try:
                async with conn.cursor() as cursor:
                    yield cursor
                await conn.commit()
            except BaseException:
                try:
                    await conn.rollback()
                except BaseException as rollback_exc:
                    logger.warning(
                        "User store rollback failed; discarding connection: %s",
                        describe_store_error(rollback_exc),
                    )
                    conn.close()
                    if not isinstance(rollback_exc, Exception):
                        raise
                raise

    async def _fetch_user(self, cursor, email: str, *, for_update: bool = False) -> Optional[UserRecord]:
        lock = " FOR UPDATE" if for_update else ""
        await cursor.execute(f"SELECT {_USER_COLUMNS} FROM users WHERE email = %s{lock}", (email,))
        row = await cursor.fetchone()
        return _user_from_row(row) if row else None

    async def get_user(self, email: str) -> Optional[UserRecord]:
        clean = normalize_email(email)
        async with _store_errors("get_user"):
            async with self._pool.acquire() as conn:
                async with conn.cursor() as cursor:
                    return await self._fetch_user(cursor, clean)

    async def upsert_login(
        self,
        identity: LoginIdentity,
        *,
        default_role: str,
        default_status: str,
        at: Optional[datetime] = None,
    ) -> UserRecord:
        """Insert a new user with default_role/default_status, or refresh an
        existing user's identity fields, groups, claims and login counters.

        One INSERT ... ON DUPLICATE KEY UPDATE: concurrent first logins can't
        both insert, and the update clause never touches role or status."""
        email = normalize_email(identity.email)
        check_role(default_role)
        check_status(default_status)
        now = _to_db(at or utc_now())
        domain = identity.domain or email.split("@")[-1]
        given_name = normalize_name(identity.name)
        name = given_name or email
        groups = normalize_groups(identity.groups)
        claims = normalize_claims(identity.claims)
        params = (
            email, name, search_key(name), search_key(email), identity.picture or None, domain,
            identity.provider, default_status, default_role, to_json(groups, "groups"),
            to_json(claims, "claims"), now, now, now, now, bool(given_name), bool(given_name),
        )
        async with _store_errors("upsert_login"):
            async with self._user_transaction() as cursor:
                await cursor.execute(
                    """
                    INSERT INTO users (
                        email, name, name_search, email_search, picture, domain, provider,
                        status, role, groups_json, claims_json, first_login_at, last_login_at,
                        login_count, created_at, updated_at
                    ) VALUES (
                        %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, 1, %s, %s
                    ) AS new
                    ON DUPLICATE KEY UPDATE
                        name = IF(%s, new.name, users.name),
                        name_search = IF(%s, new.name_search, users.name_search),
                        picture = COALESCE(new.picture, users.picture),
                        domain = new.domain,
                        provider = new.provider,
                        groups_json = new.groups_json,
                        claims_json = new.claims_json,
                        last_login_at = GREATEST(users.last_login_at, new.last_login_at),
                        login_count = users.login_count + 1,
                        updated_at = new.updated_at
                    """,
                    params,
                )
                user = await self._fetch_user(cursor, email)
        if user is None:
            raise UserStoreUnavailable("User store upsert_login: user missing right after upsert")
        return user

    async def import_user(self, user: UserRecord) -> bool:
        """Insert a complete user row (counters and timestamps as given) unless
        the email already exists; True when inserted. An existing row is never
        modified. For one-off migrations; logins go through upsert_login."""
        user = prepare_import(user)
        params = (
            user.email, user.name, search_key(user.name), search_key(user.email), user.picture,
            user.domain, user.provider, user.status, user.role, user.role_updated_by,
            _to_db(user.role_updated_at), to_json(user.groups, "groups"),
            to_json(user.claims, "claims"), _to_db(user.first_login_at),
            _to_db(user.last_login_at), user.login_count, user.annotation_count,
            _to_db(user.last_annotation_at), _to_db(user.created_at), _to_db(user.updated_at),
        )
        async with _store_errors("import_user"):
            try:
                async with self._pool.acquire() as conn:
                    async with conn.cursor() as cursor:
                        await cursor.execute(
                            """
                            INSERT INTO users (
                                email, name, name_search, email_search, picture, domain,
                                provider, status, role, role_updated_by, role_updated_at,
                                groups_json, claims_json, first_login_at, last_login_at,
                                login_count, annotation_count, last_annotation_at, created_at,
                                updated_at
                            ) VALUES (
                                %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s,
                                %s, %s, %s, %s, %s
                            )
                            """,
                            params,
                        )
            except pymysql.err.IntegrityError as exc:
                if exc.args and exc.args[0] == _ER_DUP_ENTRY:
                    return False
                raise
        return True

    async def grant_bootstrap_admin(self, email: str, *, reason: str) -> str:
        """Make a user admin unless they already are or a bootstrap grant was
        ever logged for them (so a later demotion is never undone). The check
        and the change are one transaction holding the user's row lock, so
        concurrent callers grant at most once. An existing admin also gets a
        grant row if none exists, without changing their user record.
        Returns BOOTSTRAP_GRANTED,
        BOOTSTRAP_ALREADY_ADMIN or BOOTSTRAP_PREVIOUSLY_GRANTED; raises
        UserNotFound for an unknown email."""
        clean = normalize_email(email)
        now = _to_db(utc_now())
        async with _store_errors("grant_bootstrap_admin"):
            async with self._user_transaction() as cursor:
                user = await self._fetch_user(cursor, clean, for_update=True)
                if user is None:
                    raise UserNotFound(clean)
                # A locking read sees the latest committed grant, not a snapshot.
                await cursor.execute(
                    "SELECT 1 FROM role_changes WHERE email = %s AND field = 'role' "
                    "AND new_value = 'admin' AND actor = %s LIMIT 1 FOR SHARE",
                    (clean, BOOTSTRAP_ACTOR),
                )
                previously_granted = await cursor.fetchone()
                if user.role == "admin":
                    if not previously_granted:
                        # Imported admins must also consume their one-time grant.
                        # Keep the user row (including role metadata) unchanged.
                        await cursor.execute(
                            _INSERT_ROLE_CHANGE_SQL,
                            (clean, "role", "admin", "admin", BOOTSTRAP_ACTOR, reason, None, now),
                        )
                    return BOOTSTRAP_ALREADY_ADMIN
                if previously_granted:
                    return BOOTSTRAP_PREVIOUSLY_GRANTED
                await self._apply_user_field(
                    cursor, "role", clean, "admin", actor=BOOTSTRAP_ACTOR, reason=reason,
                    request_id=None, now=now,
                )
                return BOOTSTRAP_GRANTED

    async def _set_user_field(
        self,
        field_name: str,
        email: str,
        value: str,
        *,
        actor: str,
        reason: Optional[str],
        request_id: Optional[int],
    ) -> Optional[RoleChange]:
        clean = normalize_email(email)
        actor = normalize_actor(actor)
        now = _to_db(utc_now())
        async with _store_errors(f"set_{field_name}"):
            async with self._user_transaction() as cursor:
                return await self._apply_user_field(
                    cursor, field_name, clean, value, actor=actor, reason=reason,
                    request_id=request_id, now=now,
                )

    async def _apply_user_field(
        self,
        cursor,
        field_name: str,
        email: str,
        value: str,
        *,
        actor: str,
        reason: Optional[str],
        request_id: Optional[int],
        now: datetime,
    ) -> Optional[RoleChange]:
        """Inside a transaction: change users.<field_name> and append the
        role_changes row. Returns None (and writes nothing) when unchanged."""
        user = await self._fetch_user(cursor, email, for_update=True)
        if user is None:
            raise UserNotFound(email)
        old_value = getattr(user, field_name)
        if old_value == value:
            return None
        if field_name == "role":
            await cursor.execute(
                "UPDATE users SET role = %s, role_updated_by = %s, role_updated_at = %s, "
                "updated_at = %s WHERE email = %s",
                (value, actor, now, now, email),
            )
        else:
            await cursor.execute(
                "UPDATE users SET status = %s, updated_at = %s WHERE email = %s",
                (value, now, email),
            )
        await cursor.execute(
            _INSERT_ROLE_CHANGE_SQL,
            (email, field_name, old_value, value, actor, reason, request_id, now),
        )
        return RoleChange(
            id=int(cursor.lastrowid),
            email=email,
            field=field_name,
            old_value=old_value,
            new_value=value,
            actor=actor,
            reason=reason,
            request_id=request_id,
            created_at=_from_db(now),
        )

    async def set_role(
        self, email: str, role: str, *, actor: str, reason: Optional[str] = None,
        request_id: Optional[int] = None,
    ) -> Optional[RoleChange]:
        """Set a user's role and audit it atomically; None when unchanged.
        Raises UserNotFound for an unknown email."""
        return await self._set_user_field(
            "role", email, check_role(role), actor=actor, reason=reason, request_id=request_id
        )

    async def set_status(
        self, email: str, status: str, *, actor: str, reason: Optional[str] = None,
        request_id: Optional[int] = None,
    ) -> Optional[RoleChange]:
        """Set a user's status and audit it atomically; None when unchanged.
        Raises UserNotFound for an unknown email."""
        return await self._set_user_field(
            "status", email, check_status(status), actor=actor, reason=reason,
            request_id=request_id,
        )

    async def change_user_access(
        self, email: str, *, role: Optional[str] = None, status: Optional[str] = None,
        actor: str, reason: Optional[str] = None,
    ) -> List[RoleChange]:
        """Set a user's role and/or status in one transaction, one role_changes
        row per field that actually changes ([] and nothing written when
        neither does). Raises LastActiveAdmin, writing nothing, when the
        change would leave no active admin.

        Every active admin's row is locked (in index order, so concurrent
        callers queue rather than deadlock) before the check, so two admins
        removing each other can't both succeed: the second re-reads the
        committed state after the first commits. Raises UserNotFound for an
        unknown email and ValueError for an unknown role/status."""
        check_access_change(role, status)
        clean = normalize_email(email)
        actor = normalize_actor(actor)
        for attempt in range(1, _DEADLOCK_ATTEMPTS + 1):
            now = _to_db(utc_now())
            try:
                async with _store_errors("change_user_access"):
                    async with self._user_transaction() as cursor:
                        return await self._apply_access_change(
                            cursor, clean, role=role, status=status, actor=actor,
                            reason=reason, now=now,
                        )
            except UserStoreUnavailable as exc:
                cause = exc.__cause__
                deadlock = (
                    isinstance(cause, pymysql.err.OperationalError)
                    and bool(cause.args) and cause.args[0] == _ER_LOCK_DEADLOCK
                )
                if not deadlock or attempt == _DEADLOCK_ATTEMPTS:
                    raise
        raise AssertionError("unreachable")

    async def _apply_access_change(
        self, cursor, email: str, *, role: Optional[str], status: Optional[str], actor: str,
        reason: Optional[str], now: datetime,
    ) -> List[RoleChange]:
        # A locking read: the latest committed admins, not a snapshot.
        await cursor.execute(
            "SELECT email FROM users WHERE role = 'admin' AND status = 'active' "
            "ORDER BY email FOR UPDATE"
        )
        active_admins = {row[0] for row in await cursor.fetchall()}
        user = await self._fetch_user(cursor, email, for_update=True)
        if user is None:
            raise UserNotFound(email)
        new_role = user.role if role is None else role
        new_status = user.status if status is None else status
        if (
            is_active_admin(user.role, user.status)
            and not is_active_admin(new_role, new_status)
            and not active_admins - {email}
        ):
            raise LastActiveAdmin(email)
        changes = []
        for field_name, value in (("role", role), ("status", status)):
            if value is None:
                continue
            change = await self._apply_user_field(
                cursor, field_name, email, value, actor=actor, reason=reason,
                request_id=None, now=now,
            )
            if change is not None:
                changes.append(change)
        return changes

    async def incr_activity(self, email: str, n: int = 1, at: Optional[datetime] = None) -> bool:
        """Add n (>= 1) annotations to a user's counter in one UPDATE; False
        when the user doesn't exist. Doesn't touch updated_at (profile changes only)."""
        clean = normalize_email(email)
        if n < 1:
            raise ValueError("n must be at least 1")
        when = _to_db(at or utc_now())
        async with _store_errors("incr_activity"):
            async with self._pool.acquire() as conn:
                async with conn.cursor() as cursor:
                    # n >= 1 always changes the row, so rowcount is 1 iff it exists.
                    await cursor.execute(
                        "UPDATE users SET annotation_count = annotation_count + %s, "
                        "last_annotation_at = GREATEST(COALESCE(last_annotation_at, %s), %s) "
                        "WHERE email = %s",
                        (n, when, when, clean),
                    )
                    return cursor.rowcount == 1

    async def list_users(
        self, filters: Optional[UserFilters] = None, limit: int = DEFAULT_PAGE_LIMIT,
        cursor: Optional[str] = None,
    ) -> UserPage:
        """Users by most recent login first (ties by email, descending)."""
        filters = filters or UserFilters()
        limit = check_limit(limit)
        where: List[str] = []
        params: List[Any] = []
        if filters.role is not None:
            where.append("role = %s")
            params.append(check_role(filters.role))
        if filters.status is not None:
            where.append("status = %s")
            params.append(check_status(filters.status))
        needle = search_key(filters.search)
        if needle:
            # Binary substring match on Python-computed keys, like FakeUserStore.
            pattern = f"%{escape_like(needle)}%"
            where.append(
                f"(email_search LIKE %s ESCAPE '{LIKE_ESCAPE}' "
                f"OR name_search LIKE %s ESCAPE '{LIKE_ESCAPE}')"
            )
            params.extend([pattern, pattern])
        if cursor is not None:
            after_at, after_email = decode_user_cursor(cursor)
            where.append("(last_login_at < %s OR (last_login_at = %s AND email < %s))")
            params.extend([_to_db(after_at), _to_db(after_at), after_email])
        clause = f"WHERE {' AND '.join(where)} " if where else ""
        params.append(limit + 1)
        async with _store_errors("list_users"):
            async with self._pool.acquire() as conn:
                async with conn.cursor() as cur:
                    await cur.execute(
                        f"SELECT {_USER_COLUMNS} FROM users {clause}"
                        "ORDER BY last_login_at DESC, email DESC LIMIT %s",
                        tuple(params),
                    )
                    rows = await cur.fetchall()
        users = [_user_from_row(row) for row in rows[:limit]]
        next_cursor = (
            encode_user_cursor(users[-1].last_login_at, users[-1].email)
            if len(rows) > limit else None
        )
        return UserPage(users=users, next_cursor=next_cursor)

    async def count_admins(self, *, active_only: bool = True) -> int:
        sql = "SELECT COUNT(*) FROM users WHERE role = 'admin'"
        if active_only:
            sql += " AND status = 'active'"
        async with _store_errors("count_admins"):
            async with self._pool.acquire() as conn:
                async with conn.cursor() as cursor:
                    await cursor.execute(sql)
                    row = await cursor.fetchone()
        return int(row[0])

    async def create_curator_request(
        self, email: str, *, reason: str, affiliation: str, expertise: str,
        orcid: Optional[str] = None,
    ) -> CuratorRequest:
        """Record a pending request. Raises DuplicatePendingCuratorRequest when
        the email already has one (the unique index decides, so it's race-safe)."""
        clean = normalize_email(email)
        now = _to_db(utc_now())
        async with _store_errors("create_curator_request"):
            try:
                async with self._pool.acquire() as conn:
                    async with conn.cursor() as cursor:
                        await cursor.execute(
                            "INSERT INTO curator_requests "
                            "(email, reason, affiliation, expertise, orcid, status, created_at) "
                            "VALUES (%s, %s, %s, %s, %s, 'pending', %s)",
                            (clean, reason, affiliation, expertise, orcid or None, now),
                        )
                        request_id = int(cursor.lastrowid)
            except pymysql.err.IntegrityError as exc:
                if exc.args and exc.args[0] == _ER_DUP_ENTRY:
                    raise DuplicatePendingCuratorRequest(clean) from exc
                raise
        return CuratorRequest(
            id=request_id, email=clean, reason=reason, affiliation=affiliation,
            expertise=expertise, orcid=orcid or None, status="pending", reviewer_email=None,
            decided_at=None, review_note=None, created_at=_from_db(now),
        )

    async def _fetch_request(self, cursor, request_id: int, *, for_update: bool = False):
        lock = " FOR UPDATE" if for_update else ""
        await cursor.execute(
            f"SELECT {_REQUEST_COLUMNS} FROM curator_requests WHERE id = %s{lock}", (request_id,)
        )
        row = await cursor.fetchone()
        return _request_from_row(row) if row else None

    async def get_curator_request(self, request_id: int) -> Optional[CuratorRequest]:
        async with _store_errors("get_curator_request"):
            async with self._pool.acquire() as conn:
                async with conn.cursor() as cursor:
                    return await self._fetch_request(cursor, request_id)

    async def get_pending_request(self, email: str) -> Optional[CuratorRequest]:
        clean = normalize_email(email)
        async with _store_errors("get_pending_request"):
            async with self._pool.acquire() as conn:
                async with conn.cursor() as cursor:
                    await cursor.execute(
                        f"SELECT {_REQUEST_COLUMNS} FROM curator_requests WHERE pending_email = %s",
                        (clean,),
                    )
                    row = await cursor.fetchone()
        return _request_from_row(row) if row else None

    async def list_requests(
        self, *, status: Optional[str] = None, email: Optional[str] = None,
        limit: int = DEFAULT_PAGE_LIMIT, cursor: Optional[str] = None,
    ) -> CuratorRequestPage:
        """Requests newest first."""
        limit = check_limit(limit)
        where: List[str] = []
        params: List[Any] = []
        if status is not None:
            if status not in REQUEST_STATUSES:
                raise ValueError(f"Unknown request status {status!r}")
            where.append("status = %s")
            params.append(status)
        if email is not None:
            where.append("email = %s")
            params.append(normalize_email(email))
        if cursor is not None:
            where.append("id < %s")
            params.append(decode_id_cursor(cursor))
        clause = f"WHERE {' AND '.join(where)} " if where else ""
        params.append(limit + 1)
        async with _store_errors("list_requests"):
            async with self._pool.acquire() as conn:
                async with conn.cursor() as cur:
                    await cur.execute(
                        f"SELECT {_REQUEST_COLUMNS} FROM curator_requests {clause}"
                        "ORDER BY id DESC LIMIT %s",
                        tuple(params),
                    )
                    rows = await cur.fetchall()
        requests = [_request_from_row(row) for row in rows[:limit]]
        next_cursor = encode_id_cursor(requests[-1].id) if len(rows) > limit else None
        return CuratorRequestPage(requests=requests, next_cursor=next_cursor)

    async def decide_request(
        self, request_id: int, approve: bool, reviewer: str, note: Optional[str] = None
    ) -> CuratorRequest:
        """Approve or reject a pending request in one transaction.

        Approval requires an active viewer and grants curator with a linked
        role_changes row. Ineligible applicants leave the request pending.
        Raises CuratorRequestNotFound, CuratorRequestAlreadyDecided, or
        UserNotFound (approval for an email with no user); on any error
        nothing is written."""
        reviewer = normalize_actor(reviewer)
        now = _to_db(utc_now())
        new_status = "approved" if approve else "rejected"
        async with _store_errors("decide_request"):
            async with self._user_transaction() as cursor:
                request = await self._fetch_request(cursor, request_id, for_update=True)
                if request is None:
                    raise CuratorRequestNotFound(request_id)
                if request.status != "pending":
                    raise CuratorRequestAlreadyDecided(request_id)
                await cursor.execute(
                    "UPDATE curator_requests SET status = %s, reviewer_email = %s, "
                    "decided_at = %s, review_note = %s WHERE id = %s",
                    (new_status, reviewer, now, note, request_id),
                )
                if approve:
                    user = await self._fetch_user(cursor, request.email, for_update=True)
                    if user is None:
                        raise UserNotFound(request.email)
                    if user.role != "viewer" or user.status != "active":
                        raise CuratorRequestIneligible(request.email)
                    await self._apply_user_field(
                        cursor, "role", request.email, "curator", actor=reviewer,
                        reason=note, request_id=request_id, now=now,
                    )
        return CuratorRequest(
            id=request.id, email=request.email, reason=request.reason,
            affiliation=request.affiliation, expertise=request.expertise, orcid=request.orcid,
            status=new_status, reviewer_email=reviewer, decided_at=_from_db(now),
            review_note=note, created_at=request.created_at,
        )

    async def list_role_changes(
        self, *, email: Optional[str] = None, limit: int = DEFAULT_PAGE_LIMIT,
        cursor: Optional[str] = None,
    ) -> RoleChangePage:
        """Audit rows newest first."""
        limit = check_limit(limit)
        where: List[str] = []
        params: List[Any] = []
        if email is not None:
            where.append("email = %s")
            params.append(normalize_email(email))
        if cursor is not None:
            where.append("id < %s")
            params.append(decode_id_cursor(cursor))
        clause = f"WHERE {' AND '.join(where)} " if where else ""
        params.append(limit + 1)
        async with _store_errors("list_role_changes"):
            async with self._pool.acquire() as conn:
                async with conn.cursor() as cur:
                    await cur.execute(
                        f"SELECT {_ROLE_CHANGE_COLUMNS} FROM role_changes {clause}"
                        "ORDER BY id DESC LIMIT %s",
                        tuple(params),
                    )
                    rows = await cur.fetchall()
        changes = [_role_change_from_row(row) for row in rows[:limit]]
        next_cursor = encode_id_cursor(changes[-1].id) if len(rows) > limit else None
        return RoleChangePage(changes=changes, next_cursor=next_cursor)

    # -- External access grants ---------------------------------------------

    async def _fetch_unrevoked_grant(self, cursor, email: str) -> Optional[ExternalAccessGrant]:
        await cursor.execute(
            f"SELECT {_GRANT_COLUMNS} FROM external_access_grants "
            "WHERE unrevoked_email = %s FOR UPDATE",
            (email,),
        )
        row = await cursor.fetchone()
        return _grant_from_row(row) if row else None

    async def add_external_grant(
        self, email: str, *, granted_by: str, reason: str, expires_at: Optional[datetime] = None,
    ) -> Tuple[ExternalAccessGrant, bool]:
        """Grant access to `email`; idempotent. Returns (grant, created).

        An active grant is returned unchanged (created False). An unrevoked
        grant that has expired is closed (revoked by `granted_by`) and a new
        one inserted, so the history keeps both."""
        clean = normalize_email(email)
        actor = normalize_actor(granted_by)
        reason = check_grant_reason(reason)
        expires = _to_db(expires_at)
        for attempt in range(1, _GRANT_ADD_ATTEMPTS + 1):
            try:
                return await self._add_external_grant_once(clean, actor, reason, expires)
            except UserStoreUnavailable as exc:
                cause = exc.__cause__
                lost_race = (
                    isinstance(cause, pymysql.err.MySQLError)
                    and bool(cause.args) and cause.args[0] in (_ER_LOCK_DEADLOCK, _ER_DUP_ENTRY)
                )
                if not lost_race or attempt == _GRANT_ADD_ATTEMPTS:
                    raise
            await asyncio.sleep(random.uniform(0, _GRANT_ADD_RETRY_MAX_SECONDS))
        raise AssertionError("unreachable")

    async def _add_external_grant_once(
        self, clean: str, actor: str, reason: str, expires: Optional[datetime],
    ) -> Tuple[ExternalAccessGrant, bool]:
        now = _to_db(utc_now())
        async with _store_errors("add_external_grant"):
            async with self._user_transaction() as cursor:
                existing = await self._fetch_unrevoked_grant(cursor, clean)
                if existing is not None:
                    if existing.status(_from_db(now)) == "active":
                        return existing, False
                    await cursor.execute(
                        "UPDATE external_access_grants SET revoked_at = %s, revoked_by = %s WHERE id = %s",
                        (now, actor, existing.id),
                    )
                await cursor.execute(
                    "INSERT INTO external_access_grants (email, granted_by, reason, created_at, expires_at) "
                    "VALUES (%s, %s, %s, %s, %s)",
                    (clean, actor, reason, now, expires),
                )
                grant_id = int(cursor.lastrowid)
        return ExternalAccessGrant(
            id=grant_id, email=clean, granted_by=actor, reason=reason, created_at=_from_db(now),
            expires_at=_from_db(expires), revoked_at=None, revoked_by=None,
        ), True

    async def revoke_external_grant(
        self, email: str, *, revoked_by: str, grant_id: Optional[int] = None,
    ) -> ExternalAccessGrant:
        """Revoke the email's unrevoked grant (active or expired). With
        `grant_id`, raises ExternalGrantChanged unless that is the email's
        current unrevoked grant; without it, ExternalGrantNotFound when there
        is none. The row is kept."""
        clean = normalize_email(email)
        actor = normalize_actor(revoked_by)
        now = _to_db(utc_now())
        async with _store_errors("revoke_external_grant"):
            async with self._user_transaction() as cursor:
                existing = await self._fetch_unrevoked_grant(cursor, clean)
                if grant_id is not None and (existing is None or existing.id != grant_id):
                    raise ExternalGrantChanged(clean)
                if existing is None:
                    raise ExternalGrantNotFound(clean)
                await cursor.execute(
                    "UPDATE external_access_grants SET revoked_at = %s, revoked_by = %s WHERE id = %s",
                    (now, actor, existing.id),
                )
        return replace(existing, revoked_at=_from_db(now), revoked_by=actor)

    async def list_external_grants(
        self, *, limit: int = DEFAULT_PAGE_LIMIT, cursor: Optional[str] = None,
    ) -> ExternalAccessGrantPage:
        """Every grant (active, expired and revoked), newest first."""
        limit = check_limit(limit)
        params: List[Any] = []
        clause = ""
        if cursor is not None:
            clause = "WHERE id < %s "
            params.append(decode_id_cursor(cursor))
        params.append(limit + 1)
        async with _store_errors("list_external_grants"):
            async with self._pool.acquire() as conn:
                async with conn.cursor() as cur:
                    await cur.execute(
                        f"SELECT {_GRANT_COLUMNS} FROM external_access_grants {clause}"
                        "ORDER BY id DESC LIMIT %s",
                        tuple(params),
                    )
                    rows = await cur.fetchall()
        grants = [_grant_from_row(row) for row in rows[:limit]]
        next_cursor = encode_id_cursor(grants[-1].id) if len(rows) > limit else None
        return ExternalAccessGrantPage(grants=grants, next_cursor=next_cursor)

    async def list_active_external_grants(
        self, at: Optional[datetime] = None,
    ) -> List[ExternalAccessGrant]:
        """Grants neither revoked nor expired at `at` (default: now).

        Uses a dedicated connection (see _ACTIVE_GRANTS_SQL), closed on every
        exit; cancelling this coroutine is safe and never touches the pool.
        The connection has the pool's settings, TLS policy included: with
        MySQL TLS on (MYSQL_SSL_CA or DB_URL sslMode) it is TLS-only
        (mysql_tls.connect_mysql), as the
        pool's are."""
        from src.config import settings
        from src.mysql_tls import connect_mysql
        from src.pipeline.run_store import _mysql_connection_kwargs  # run_store imports this module

        now = _to_db(at or utc_now())
        limit = settings.external_grants_read_timeout_seconds
        sql = _ACTIVE_GRANTS_SQL.format(max_ms=max(1, int(limit * 1000)))
        connection_kwargs = self._connection_kwargs
        if connection_kwargs is None:
            connection_kwargs = _mysql_connection_kwargs()
        async with _store_errors("list_active_external_grants"):
            conn = await connect_mysql(**connection_kwargs, autocommit=True, connect_timeout=limit)
            try:
                async with conn.cursor() as cur:
                    await cur.execute(sql, (now,))
                    rows = await cur.fetchall()
            finally:
                # close(), not ensure_closed(): no QUIT round trip that a
                # stalled socket could hang on.
                conn.close()
        return [_grant_from_row(row) for row in rows]
