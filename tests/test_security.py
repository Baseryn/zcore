import time
import uuid
from datetime import timedelta
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from pydantic import BaseModel, computed_field

from zcore.config import settings
from zcore.context import ctx
from zcore.exceptions import AuthError, ForbiddenError
from zcore.security import BaseAuth, BasePermission, HasScopes, Security
from zcore.security.dependencies import get_current_user_stub, get_optional_user_stub


class MockUser:
    def __init__(
        self,
        user_id: uuid.UUID | int,
        is_active: bool,
        is_superuser: bool,
        scopes: Any,
        all_restricted_fields: list[str] | None = None,
    ) -> None:
        self.id = user_id
        self.is_active = is_active
        self.is_superuser = is_superuser
        self.scopes = scopes
        self.all_restricted_fields = all_restricted_fields or []


class SampleUserModel(BaseModel):
    id: uuid.UUID
    is_active: bool = True
    is_superuser: bool = False
    scopes: list[str] = []
    all_restricted_fields: list[str] = []

    model_config = {"from_attributes": True}


class MyAuth(BaseAuth[SampleUserModel]):
    async def fetch_user(self, identity: str) -> Any:
        if identity == "active_user":
            return MockUser(uuid.uuid4(), is_active=True, is_superuser=False, scopes=["read:items"])
        elif identity == "inactive_user":
            return MockUser(uuid.uuid4(), is_active=False, is_superuser=False, scopes=[])
        return None


@pytest.mark.parametrize(
    "plain_pwd, candidate_pwd, is_match",
    [
        ("safe_pass123", "safe_pass123", True),
        ("safe_pass123", "wrong_pass", False),
    ],
)
def test_argon2_hashing(plain_pwd: str, candidate_pwd: str, is_match: bool) -> None:
    hashed = Security.hash_password(plain_pwd)
    assert Security.verify_password(candidate_pwd, hashed) is is_match
    assert Security.verify_password(plain_pwd, "invalid_hash_structure") is False
    assert (
        Security.verify_password(plain_pwd, "$argon2id$v=19$m=65536,t=3,p=4$corruptpayload")
        is False
    )


@pytest.mark.parametrize(
    "payload",
    [
        {"sub": str(uuid.uuid4()), "scopes": ["read:items"]},
    ],
)
def test_jwt_symmetric_flow(payload: dict[str, Any]) -> None:
    token = Security.create_jwt(payload)
    decoded = Security.decode_jwt(token)
    assert decoded["sub"] == payload["sub"]
    assert decoded["scopes"] == payload["scopes"]
    assert "exp" in decoded


def test_jwt_hs512_and_wrong_secret_rejection(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "ALGORITHM", "HS512")
    monkeypatch.setattr(
        settings,
        "SECRET_KEY",
        "super-strong-hs512-secret-key-001-super-strong-hs512-secret-key-001",
    )
    token = Security.create_jwt({"sub": "user-hs512", "type": "access"})
    decoded = Security.decode_jwt(token)
    assert decoded["sub"] == "user-hs512"

    monkeypatch.setattr(
        settings,
        "SECRET_KEY",
        "completely-different-secret-key-002-completely-different-secret-key",
    )
    with pytest.raises(AuthError, match="Invalid token structure"):
        Security.decode_jwt(token)


def test_jwt_real_rsa_asymmetric_flow(monkeypatch: pytest.MonkeyPatch) -> None:
    rsa = pytest.importorskip("cryptography.hazmat.primitives.asymmetric.rsa")
    serialization = pytest.importorskip("cryptography.hazmat.primitives.serialization")

    private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    other_private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)

    priv_pem = private_key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    ).decode()
    pub_pem = private_key.public_key().public_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PublicFormat.SubjectPublicKeyInfo,
    ).decode()
    wrong_pub_pem = other_private_key.public_key().public_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PublicFormat.SubjectPublicKeyInfo,
    ).decode()

    monkeypatch.setattr(settings, "ALGORITHM", "RS256")
    monkeypatch.setattr(settings, "JWT_PRIVATE_KEY", priv_pem)
    monkeypatch.setattr(settings, "JWT_PUBLIC_KEY", pub_pem)

    token = Security.create_jwt({"sub": "rsa-user", "type": "access"})
    decoded = Security.decode_jwt(token)
    assert decoded["sub"] == "rsa-user"

    monkeypatch.setattr(settings, "JWT_PUBLIC_KEY", wrong_pub_pem)
    with pytest.raises(AuthError, match="Invalid token structure"):
        Security.decode_jwt(token)


def test_jwt_production_safety_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "DEBUG", False)
    monkeypatch.setattr(
        settings, "SECRET_KEY", "zcore-insecure-fallback-secret-key-must-be-changed"
    )
    with pytest.raises(RuntimeError) as exc_info:
        Security._get_signing_keys()
    assert "FATAL SECURITY VIOLATION" in str(exc_info.value)


@pytest.mark.anyio
@pytest.mark.parametrize(
    "user_active, user_superuser, user_scopes, required_scopes, expected_error",
    [
        (True, False, {"read:users", "write:users"}, ["read:users"], None),
        (True, True, set(), ["read:users"], None),
        (True, False, {"read:posts"}, ["read:users"], ForbiddenError),
        (False, True, {"read:users"}, ["read:users"], AuthError),
        (False, False, set(), [], AuthError),
    ],
)
async def test_scope_permissions(
    user_active: bool,
    user_superuser: bool,
    user_scopes: set[str],
    required_scopes: list[str],
    expected_error: type[Exception] | None,
) -> None:
    permission = HasScopes(*required_scopes)
    mock_request = MagicMock()
    if expected_error == AuthError and not user_scopes and not user_active and not user_superuser:
        with pytest.raises(AuthError) as exc_info:
            await permission(mock_request, user=None)
        assert "Authentication required" in str(exc_info.value)
    else:
        user = MockUser(
            uuid.uuid4(), is_active=user_active, is_superuser=user_superuser, scopes=user_scopes
        )
        if expected_error:
            with pytest.raises(expected_error):
                await permission(mock_request, user=user)
        else:
            resolved_user = await permission(mock_request, user=user)
            assert resolved_user is user


@pytest.mark.anyio
async def test_base_auth_success(monkeypatch: pytest.MonkeyPatch) -> None:
    token = Security.create_jwt({"sub": "active_user", "type": "access"})
    auth_instance = MyAuth(user_schema=SampleUserModel)

    mock_cache = AsyncMock()
    mock_cache.get.return_value = None
    monkeypatch.setattr(auth_instance, "cache", mock_cache)

    mock_request = MagicMock()
    user_data = await auth_instance(mock_request, token=token)

    assert user_data.is_active is True
    assert ctx.user_id == user_data.id
    assert "read:items" in ctx.get("scopes")
    mock_cache.set.assert_called_once()


@pytest.mark.anyio
async def test_base_auth_cache_hit(monkeypatch: pytest.MonkeyPatch) -> None:
    user_id = uuid.uuid4()
    cached_user = SampleUserModel(id=user_id, is_active=True, scopes=["read:items"])
    auth_instance = MyAuth(user_schema=SampleUserModel)

    mock_cache = AsyncMock()
    mock_cache.get.return_value = cached_user
    monkeypatch.setattr(auth_instance, "cache", mock_cache)

    token = Security.create_jwt({"sub": "active_user", "type": "access"})
    mock_request = MagicMock()

    spy_fetch = AsyncMock(wraps=auth_instance.fetch_user)
    monkeypatch.setattr(auth_instance, "fetch_user", spy_fetch)

    user_data = await auth_instance(mock_request, token=token)
    assert user_data.id == user_id
    spy_fetch.assert_not_called()


@pytest.mark.anyio
async def test_base_auth_invalidate_cache(monkeypatch: pytest.MonkeyPatch) -> None:
    auth_instance = MyAuth(user_schema=SampleUserModel, cache_prefix="inv_auth")
    fetch_count = 0

    async def counting_fetch(identity: str) -> Any:
        nonlocal fetch_count
        fetch_count += 1
        return MockUser(uuid.uuid4(), is_active=True, is_superuser=False, scopes=["read:items"])

    monkeypatch.setattr(auth_instance, "fetch_user", counting_fetch)
    token = Security.create_jwt({"sub": "active_user", "type": "access"})
    mock_request = MagicMock()

    await auth_instance(mock_request, token=token)
    await auth_instance(mock_request, token=token)
    assert fetch_count == 1

    await auth_instance.invalidate_cache("active_user")
    await auth_instance(mock_request, token=token)
    assert fetch_count == 2


@pytest.mark.anyio
async def test_base_auth_cached_inactive_user_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    cached_inactive = SampleUserModel(id=uuid.uuid4(), is_active=False, scopes=[])
    token = Security.create_jwt({"sub": "inactive_user", "type": "access"})

    auth_strict = MyAuth(user_schema=SampleUserModel, auto_error=True)
    mock_cache = AsyncMock()
    mock_cache.get.return_value = cached_inactive
    monkeypatch.setattr(auth_strict, "cache", mock_cache)

    with pytest.raises(AuthError, match="User inactive"):
        await auth_strict(MagicMock(), token=token)

    auth_optional = MyAuth(user_schema=SampleUserModel, auto_error=False)
    monkeypatch.setattr(auth_optional, "cache", mock_cache)
    assert await auth_optional(MagicMock(), token=token) is None


@pytest.mark.anyio
async def test_base_auth_cache_prefix_isolation() -> None:
    customer_id = uuid.uuid4()
    admin_id = uuid.uuid4()

    class CustomerAuth(BaseAuth[SampleUserModel]):
        async def fetch_user(self, identity: str) -> Any:
            return SampleUserModel(id=customer_id, is_superuser=False, scopes=["orders:view"])

    class AdminAuth(BaseAuth[SampleUserModel]):
        async def fetch_user(self, identity: str) -> Any:
            return SampleUserModel(id=admin_id, is_superuser=True, scopes=["admin:all"])

    c_auth = CustomerAuth(user_schema=SampleUserModel, cache_prefix="customer_prefix")
    a_auth = AdminAuth(user_schema=SampleUserModel, cache_prefix="admin_prefix")

    token = Security.create_jwt({"sub": "shared_identity", "type": "access"})
    c_user = await c_auth(MagicMock(), token=token)
    a_user = await a_auth(MagicMock(), token=token)

    assert c_user is not None and c_user.id == customer_id
    assert a_user is not None and a_user.id == admin_id


@pytest.mark.anyio
async def test_base_auth_inactive_db_user(monkeypatch: pytest.MonkeyPatch) -> None:
    token = Security.create_jwt({"sub": "inactive_user", "type": "access"})
    auth_instance = MyAuth(user_schema=SampleUserModel)

    mock_cache = AsyncMock()
    mock_cache.get.return_value = None
    monkeypatch.setattr(auth_instance, "cache", mock_cache)

    mock_request = MagicMock()
    with pytest.raises(AuthError) as exc_info:
        await auth_instance(mock_request, token=token)
    assert "User inactive" in str(exc_info.value)


@pytest.mark.anyio
async def test_base_auth_invalid_token_type_and_empty_identity() -> None:
    auth_instance = MyAuth(user_schema=SampleUserModel)
    mock_request = MagicMock()

    refresh_token = Security.create_jwt({"sub": "active_user", "type": "refresh"})
    with pytest.raises(AuthError) as exc_info:
        await auth_instance(mock_request, token=refresh_token)
    assert "Invalid token or token has expired." in str(exc_info.value)

    empty_sub_token = Security.create_jwt({"sub": "", "type": "access"})
    with pytest.raises(AuthError) as exc_info2:
        await auth_instance(mock_request, token=empty_sub_token)
    assert "Invalid token or token has expired." in str(exc_info2.value)


@pytest.mark.anyio
async def test_base_auth_malformed_token() -> None:
    auth_instance = MyAuth(user_schema=SampleUserModel)
    mock_request = MagicMock()
    with pytest.raises(AuthError) as exc_info:
        await auth_instance(mock_request, token="malformed_jwt")
    assert "Invalid token" in str(exc_info.value)


@pytest.mark.anyio
async def test_base_auth_allows_zero_identity_and_computed_restricted_fields(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class ComputedRestrictionUser(BaseModel):
        id: int
        is_active: bool = True
        scopes: list[str] = []
        action: str = "should_not_override_ctx_action"

        @computed_field
        def all_restricted_fields(self) -> list[str]:
            return ["item.secret"]

    class ZeroIdAuth(BaseAuth[ComputedRestrictionUser]):
        async def fetch_user(self, identity: Any) -> Any:
            if identity == 0:
                return ComputedRestrictionUser(id=0, is_active=True, scopes=["item:view"])
            return None

    token = Security.create_jwt({"user_id": 0, "type": "access"})
    auth_instance = ZeroIdAuth(user_schema=ComputedRestrictionUser, identity_claim="user_id")
    mock_cache = AsyncMock()
    mock_cache.get.return_value = None
    monkeypatch.setattr(auth_instance, "cache", mock_cache)

    with ctx.scope(action="view"):
        user_data = await auth_instance(MagicMock(), token=token)
        assert user_data is not None
        assert user_data.id == 0
        assert ctx.user_id == 0
        assert ctx.get("action") == "view"
        assert ctx.restricted_fields == frozenset({"item.secret"})


@pytest.mark.anyio
async def test_base_auth_uses_restricted_fields_fallback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class DirectRestrictedUser(BaseModel):
        id: uuid.UUID
        is_active: bool = True
        restricted_fields: list[str] = ["item.cost"]

    uid = uuid.uuid4()

    class DirectAuth(BaseAuth[DirectRestrictedUser]):
        async def fetch_user(self, identity: Any) -> Any:
            return DirectRestrictedUser(id=uid)

    token = Security.create_jwt({"sub": str(uid), "type": "access"})
    auth_instance = DirectAuth(user_schema=DirectRestrictedUser)
    mock_cache = AsyncMock()
    mock_cache.get.return_value = None
    monkeypatch.setattr(auth_instance, "cache", mock_cache)

    with ctx.scope():
        await auth_instance(MagicMock(), token=token)
        assert ctx.restricted_fields == frozenset({"item.cost"})


@pytest.mark.anyio
async def test_base_auth_propagates_runtime_error_on_insecure_prod_secret(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "DEBUG", False)
    monkeypatch.setattr(
        settings, "SECRET_KEY", "zcore-insecure-fallback-secret-key-must-be-changed"
    )
    auth_instance = MyAuth(user_schema=SampleUserModel, auto_error=False)

    with pytest.raises(RuntimeError, match="FATAL SECURITY VIOLATION"):
        await auth_instance(MagicMock(), token="header.payload.signature")


def test_ctx_scope_isolation() -> None:
    ctx.user_id = None
    uid = uuid.uuid4()
    with ctx.scope(user_id=uid):
        assert ctx.user_id == uid
    assert ctx.user_id is None


def test_jwt_asymmetric_flow_mock(monkeypatch: pytest.MonkeyPatch) -> None:
    private_key = "fake_private_key"
    public_key = "fake_public_key"
    monkeypatch.setattr(Security, "_get_signing_keys", lambda: (private_key, public_key, "RS256"))

    with patch("jwt.encode") as mock_encode:
        Security.create_jwt({"sub": "user1"})
        mock_encode.assert_called_once()
        args, kwargs = mock_encode.call_args
        assert args[1] == private_key
        assert kwargs["algorithm"] == "RS256"


def test_token_expiration_helper() -> None:
    now_ts = int(time.time())
    assert Security.is_token_expired(now_ts - 10) is True
    assert Security.is_token_expired(now_ts + 100) is False
    assert Security.is_token_expired(0) is True


def test_jwt_decode_expired() -> None:
    token = Security.create_jwt({"sub": "123"}, expires_delta=timedelta(seconds=-10))
    with pytest.raises(AuthError) as exc_info:
        Security.decode_jwt(token)
    assert "Token expired" in str(exc_info.value)


def test_jwt_decode_invalid_structure() -> None:
    with pytest.raises(AuthError) as exc_info:
        Security.decode_jwt("completely_invalid_token")
    assert "Invalid token structure" in str(exc_info.value)


def test_cryptographic_helpers() -> None:
    token1 = Security.generate_secure_token(16)
    token2 = Security.generate_secure_token(16)
    assert len(token1) == 32
    assert token1 != token2

    digest1 = Security.hash_sha256("test")
    digest2 = Security.hash_sha256("test")
    assert len(digest1) == 64
    assert digest1 == digest2


def test_argoncustom_parameters(monkeypatch: pytest.MonkeyPatch) -> None:
    from zcore.config import Settings, initialize_settings
    from zcore.kernel.di import container

    original_singletons = dict(container._singletons)

    class CustomSettings(Settings):
        ARGON2_MEMORY_COST: int = 32768
        ARGON2_TIME_COST: int = 2
        ARGON2_PARALLELISM: int = 2

    custom_inst = CustomSettings()
    initialize_settings(custom_inst)

    try:
        from importlib import reload

        import zcore.security.security

        reload(zcore.security.security)

        hashed = zcore.security.security.Security.hash_password("pass")
        assert zcore.security.security.Security.verify_password("pass", hashed) is True
    finally:
        container._singletons = original_singletons
        from importlib import reload

        import zcore.security.security

        reload(zcore.security.security)


@pytest.mark.anyio
@pytest.mark.parametrize(
    "coerced_scopes",
    [
        ("read:items", "write:items"),
        ["read:items", "write:items"],
        "read:items",
    ],
)
async def test_scope_formatting_coercion(coerced_scopes: Any) -> None:
    permission = HasScopes("read:items")
    mock_request = MagicMock()
    user = MockUser(uuid.uuid4(), is_active=True, is_superuser=False, scopes=coerced_scopes)
    resolved_user = await permission(mock_request, user=user)
    assert resolved_user is user


@pytest.mark.anyio
async def test_base_permission_object_level() -> None:
    class DummyPermission(HasScopes):
        pass

    class OwnerOnlyPermission(BasePermission):
        async def has_permission(self, request: Any, user: Any) -> bool:
            return user.is_active

        async def has_object_permission(self, request: Any, user: Any, obj: Any) -> bool:
            return getattr(obj, "owner_id", None) == user.id

    perm = DummyPermission("read:items")
    mock_request = MagicMock()
    user = MockUser(uuid.uuid4(), is_active=True, is_superuser=False, scopes={"read:items"})
    assert await perm.has_object_permission(mock_request, user, {}) is True

    owner_perm = OwnerOnlyPermission()
    owned_obj = MagicMock(owner_id=user.id)
    foreign_obj = MagicMock(owner_id=uuid.uuid4())
    assert await owner_perm.has_object_permission(mock_request, user, owned_obj) is True
    assert await owner_perm.has_object_permission(mock_request, user, foreign_obj) is False


@pytest.mark.anyio
async def test_superuser_scope_bypass_disabled() -> None:
    permission = HasScopes("read:items", allow_superuser=False)
    mock_request = MagicMock()
    user = MockUser(uuid.uuid4(), is_active=True, is_superuser=True, scopes=set())
    with pytest.raises(ForbiddenError) as exc_info:
        await permission(mock_request, user=user)
    assert "Access denied" in str(exc_info.value)


def test_base_auth_dynamic_cache_ttl() -> None:
    with patch.object(settings, "AUTH_CACHE_TTL", 600):
        auth_instance = MyAuth(user_schema=SampleUserModel)
        assert auth_instance.cache_ttl == 600
        assert auth_instance.cache.default_ttl == 600


@pytest.mark.anyio
async def test_base_auth_optional_missing_token() -> None:
    auth_instance = MyAuth(user_schema=SampleUserModel, auto_error=False)
    mock_request = MagicMock()
    user_data = await auth_instance(mock_request, token=None)
    assert user_data is None


@pytest.mark.anyio
async def test_base_auth_optional_invalid_token() -> None:
    auth_instance = MyAuth(user_schema=SampleUserModel, auto_error=False)
    mock_request = MagicMock()
    user_data = await auth_instance(mock_request, token="invalid_jwt_token")
    assert user_data is None


@pytest.mark.anyio
async def test_base_auth_optional_valid_token(monkeypatch: pytest.MonkeyPatch) -> None:
    token = Security.create_jwt({"sub": "active_user", "type": "access"})
    auth_instance = MyAuth(user_schema=SampleUserModel, auto_error=False)

    mock_cache = AsyncMock()
    mock_cache.get.return_value = None
    monkeypatch.setattr(auth_instance, "cache", mock_cache)

    mock_request = MagicMock()
    user_data = await auth_instance(mock_request, token=token)

    assert user_data is not None
    assert user_data.is_active is True
    assert ctx.user_id == user_data.id


@pytest.mark.anyio
async def test_base_auth_required_missing_token() -> None:
    auth_instance = MyAuth(user_schema=SampleUserModel, auto_error=True)
    mock_request = MagicMock()
    with pytest.raises(AuthError) as exc_info:
        await auth_instance(mock_request, token=None)
    assert "Authentication required" in str(exc_info.value)


@pytest.mark.anyio
async def test_get_current_user_stub_raises_and_optional_returns_none() -> None:
    with pytest.raises(NotImplementedError):
        await get_current_user_stub()
    assert await get_optional_user_stub() is None