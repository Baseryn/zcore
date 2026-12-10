"""Dynamic and Generic Authentication Base Layer.

This module provides the generic `BaseAuth` class to coordinate token decoding,
caching logic, and dynamic context injection during FastAPI request cycles.
"""

from typing import Any, Generic, TypeVar, cast

from fastapi import Depends, Request
from fastapi.security import OAuth2PasswordBearer
from pydantic import BaseModel

from zcore.cache import BaseCache
from zcore.config import settings
from zcore.context import ctx
from zcore.exceptions import AuthError
from zcore.security.security import Security

T = TypeVar("T", bound=BaseModel)
oauth2_scheme = OAuth2PasswordBearer(tokenUrl="token", auto_error=False)


class BaseAuth(Generic[T]):
    """Generic Template-Method authentication class.

    Encapsulates core verification paths, automated caching lookups, active-state assertions,
    and dynamically binds schema attributes directly onto the shared ZContext.
    """

    def __init__(
        self,
        user_schema: type[T],
        identity_claim: str = "sub",
        token_type: str = "access",
        cache_prefix: str = "auth",
        cache_ttl: int | None = None,
        auto_error: bool = True,
    ) -> None:
        """Initialize the BaseAuth instance.

        Args:
            user_schema: The validated Pydantic model representation of the user.
            identity_claim: The claim attribute denoting user identity. Defaults to "sub".
            token_type: Target validated string within claims. Defaults to "access".
            cache_prefix: Cache prefix namespace. Defaults to "auth".
            cache_ttl: Expiration lifespan of cache items in seconds. If None, resolves from `Settings.AUTH_CACHE_TTL`. Defaults to None.
            auto_error: Whether to raise authentication errors on missing or invalid tokens. Defaults to True.
        """
        self.user_schema = user_schema
        self.identity_claim = identity_claim
        self.token_type = token_type
        self.auto_error = auto_error
        self.cache_ttl = (
            cache_ttl if cache_ttl is not None else getattr(settings, "AUTH_CACHE_TTL", 300)
        )
        self.cache: BaseCache[Any] = BaseCache(prefix=cache_prefix, default_ttl=self.cache_ttl)

    async def fetch_user(self, identity: str) -> Any:
        """Fetch the active user model from persistent storage.

        Must be implemented by concrete subclass implementations in the application layer.

        Args:
            identity: Uniquely identifying string value (e.g. username or phone number).

        Raises:
            NotImplementedError: If not overridden by the subclass.
        """
        raise NotImplementedError

    async def invalidate_cache(self, identity: Any) -> None:
        """Evict the cached authentication record for a specific user identity.

        Args:
            identity: The identity claim value associated with the cached user entry.
        """
        await self.cache.delete(f"user:{identity}")

    async def __call__(
        self, request: Request, token: str | None = Depends(oauth2_scheme)
    ) -> T | None:
        """Execute core request interception authentication workflow.

        Args:
            request: The incoming FastAPI request instance.
            token: The extracted string token from authorization headers, or None.

        Returns:
            The parsed Pydantic schema model representing the user, or None if unauthenticated and auto_error is False.

        Raises:
            AuthError: If signature evaluation, user status validation, or type checks fail.
        """
        if not token:
            if self.auto_error:
                raise AuthError(message="Authentication required.")
            return None

        try:
            payload = Security.decode_jwt(token)
            identity = payload.get(self.identity_claim)
            if identity is None or identity == "" or payload.get("type") != self.token_type:
                raise AuthError(message="Invalid token structure or type.")
        except AuthError:
            if not self.auto_error:
                return None
            raise AuthError(message="Invalid token or token has expired.")

        cache_key = f"user:{identity}"
        user_data = await self.cache.get(cache_key, target_type=self.user_schema)

        if not user_data:
            db_user = await self.fetch_user(identity)
            if not db_user or not getattr(db_user, "is_active", True):
                if not self.auto_error:
                    return None
                raise AuthError(message="User inactive or not found.")

            user_data = self.user_schema.model_validate(db_user)
            await self.cache.set(cache_key, user_data.model_dump(mode="json"), ttl=self.cache_ttl)

        if not getattr(user_data, "is_active", True):
            if not self.auto_error:
                return None
            raise AuthError(message="User inactive")

        schema_cls = type(user_data)
        field_names = list(schema_cls.model_fields.keys()) + list(
            schema_cls.model_computed_fields.keys()
        )
        reserved_ctx_keys = {"action", "_schema_pruned"}
        for field_name in field_names:
            if field_name in reserved_ctx_keys:
                continue
            value = getattr(user_data, field_name)
            if field_name == "id":
                ctx.user_id = value
            elif field_name == "all_restricted_fields":
                ctx.restricted_fields = frozenset(value) if value else frozenset()
            elif field_name == "restricted_fields":
                if "all_restricted_fields" not in field_names:
                    ctx.restricted_fields = frozenset(value) if value else frozenset()
            else:
                ctx.set(field_name, value)

        if "all_restricted_fields" not in field_names and hasattr(
            user_data, "all_restricted_fields"
        ):
            restricted_val = user_data.all_restricted_fields
            ctx.restricted_fields = frozenset(restricted_val) if restricted_val else frozenset()

        return cast(T | None, user_data)
