"""购物 Provider 工厂。

## 选择规则（按顺序）

1. **配了任意一个真实平台** → 返回 `CompositeShoppingProvider`，只包含已配置的那几家。
   真实数据与内置示例**不会**同屏出现 —— 同屏就等于邀请用户把示例当成库存。
2. **一个都没配** → 按 `SHOPPING_DEMO_FALLBACK` 决定：
   - `true`（默认）：退回内置/自定义目录（`data_source=demo_catalog` 或目录自报的值），
     保持既有行为不变；
   - `false`：返回 `UnconfiguredShoppingProvider`，页面如实显示"未配置"，没有任何商品。

`SHOPPING_CATALOG_PATH` 只在第 2 条里生效：它是不写代码就能接入自有商品数据的方式。
自定义目录必须自带 provider / data_source / disclaimer，**不**能冒充真实平台库存。

## 接一个新平台的成本

新建 `app/shopping/<platform>.py` 实现 `ShoppingProvider`（`meta` + `search`），
在 `_affiliate_providers` 里按配置加一行即可。服务层、路由、前端都不用改 ——
它们只依赖协议。
"""

from __future__ import annotations

from pathlib import Path

from app.core.config import Settings
from app.shopping.base import ShoppingProvider
from app.shopping.catalog import DEFAULT_CATALOG_PATH, CatalogShoppingProvider
from app.shopping.composite import CompositeShoppingProvider, UnconfiguredShoppingProvider
from app.shopping.jd import JdUnionProvider
from app.shopping.pdd import PddDdkProvider
from app.shopping.taobao import TaobaoUnionProvider

#: 仓库根（`apps/api/app/shopping/factory.py` → shopping → app → api → apps → 根）。
#: 与 `core/config.py` 的锚点规则一致：相对路径按仓库根解释，不跟随 CWD。
_REPO_ROOT = Path(__file__).resolve().parents[4]


def build_provider(settings: Settings) -> ShoppingProvider:
    providers = _affiliate_providers(settings)
    if providers:
        return CompositeShoppingProvider(providers)
    if settings.shopping_demo_fallback:
        return _catalog_provider(settings)
    return UnconfiguredShoppingProvider()


def _affiliate_providers(settings: Settings) -> list[ShoppingProvider]:
    """按配置构造真实平台适配器。顺序即聚合时的平台顺序（相关度轮转的先后）。"""
    providers: list[ShoppingProvider] = []
    if settings.taobao_union_configured:
        providers.append(TaobaoUnionProvider(settings))
    if settings.jd_union_configured:
        providers.append(JdUnionProvider(settings))
    if settings.pdd_ddk_configured:
        providers.append(PddDdkProvider(settings))
    return providers


def _catalog_provider(settings: Settings) -> ShoppingProvider:
    raw = settings.shopping_catalog_path.strip()
    if not raw:
        return CatalogShoppingProvider.from_file(DEFAULT_CATALOG_PATH)
    path = Path(raw).expanduser()
    if not path.is_absolute():
        path = _REPO_ROOT / path
    return CatalogShoppingProvider.from_file(path)
