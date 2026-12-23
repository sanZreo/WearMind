"""购物平台接入包（Phase 21）。

- `base.py`：平台无关的协议与数据形状（`ShoppingProvider` / `ProductOffer` / `ShoppingQuery`）；
- `catalog.py`：内置目录型实现（离线示例数据，明确标注 `demo_catalog`）；
- `factory.py`：按配置构造 Provider 的入口（也是接入真实平台的扩展点）。
"""

from __future__ import annotations

from app.shopping.base import (
    PlatformOption,
    PricePreset,
    ProductOffer,
    ProviderMeta,
    ShoppingPage,
    ShoppingProvider,
    ShoppingQuery,
    ShoppingSort,
    StyleOption,
)
from app.shopping.factory import build_provider

__all__ = [
    "PlatformOption",
    "PricePreset",
    "ProductOffer",
    "ProviderMeta",
    "ShoppingPage",
    "ShoppingProvider",
    "ShoppingQuery",
    "ShoppingSort",
    "StyleOption",
    "build_provider",
]
