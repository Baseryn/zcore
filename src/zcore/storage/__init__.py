"""ZCore Storage Abstraction Package."""

from typing import TYPE_CHECKING, Any

from zcore.storage.base import StorageProvider, get_storage_provider
from zcore.storage.validators import (
    BaseStorageValidator,
    FileExtensionValidator,
    MaxFileSizeValidator,
    SafeMimeTypeValidator,
)

if TYPE_CHECKING:
    from zcore.storage.local import LocalStorageProvider

__all__ = [
    "BaseStorageValidator",
    "FileExtensionValidator",
    "LocalStorageProvider",
    "MaxFileSizeValidator",
    "SafeMimeTypeValidator",
    "StorageProvider",
    "get_storage_provider",
]


def __getattr__(name: str) -> Any:
    """Lazily import LocalStorageProvider to keep optional storage dependencies decoupled."""
    if name == "LocalStorageProvider":
        from zcore.storage.local import LocalStorageProvider

        return LocalStorageProvider

    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
