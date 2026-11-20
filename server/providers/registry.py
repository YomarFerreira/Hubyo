"""Central registry that maps (provider, TransportType) -> adapter class."""
from __future__ import annotations

from server.providers.base import BaseAdapter, TransportType


class ProviderRegistry:
    _registry: dict[tuple[str, TransportType], type[BaseAdapter]] = {}
    _defaults: dict[str, TransportType] = {}

    @classmethod
    def register(cls, adapter_cls: type[BaseAdapter], *, default: bool = False) -> None:
        key = (adapter_cls.provider, adapter_cls.transport_type)
        cls._registry[key] = adapter_cls
        if default or adapter_cls.provider not in cls._defaults:
            cls._defaults[adapter_cls.provider] = adapter_cls.transport_type

    @classmethod
    def get(cls, provider: str, transport: TransportType | None = None) -> BaseAdapter:
        if transport is None:
            transport = cls._defaults.get(provider)
        if transport is None:
            raise KeyError(f"No adapter registered for provider '{provider}'")
        cls_ = cls._registry.get((provider, transport))
        if cls_ is None:
            raise KeyError(f"No adapter for ({provider!r}, {transport!r})")
        return cls_()

    @classmethod
    def available(cls) -> list[str]:
        return list(cls._defaults.keys())
