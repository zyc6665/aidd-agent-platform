# apps/api/app/database/dm8_alembic.py
"""Alembic 的达梦 8（DM8）迁移实现注册。

Alembic 的 ``MigrationContext`` 在初始化时通过
``DefaultImpl.get_by_dialect(dialect)`` 按方言名查迁移实现；官方 Alembic 与
``dmSQLAlchemy`` 都没有为 ``"dm"`` 注册实现，直接对 DM8 连接执行迁移会在
``MigrationContext.configure()`` 抛 ``KeyError: 'dm'``。

本模块定义最简的 :class:`DamengImpl`（继承 ``DefaultImpl``）。Alembic 使用
``ImplMeta`` 元类，类体里声明 ``__dialect__`` 即完成注册，因此 ``env.py`` 只需
导入本模块即可。DM8 的 DDL 默认自动提交，``transactional_ddl`` 保持默认的
``False``，与官方实现一致。
"""

from __future__ import annotations

from alembic.ddl.impl import DefaultImpl


class DamengImpl(DefaultImpl):
    """达梦 8 的 Alembic 迁移实现（dialect name ``dm``）。"""

    __dialect__ = "dm"


class DamengAliasImpl(DamengImpl):
    """兼容 ``dameng`` 方言名（部分连接串/方言包使用该别名）。"""

    __dialect__ = "dameng"


def register_dm8_dialect_impl() -> None:
    """确保 DM8 迁移实现已注册（导入本模块即已完成，函数供显式调用）。"""
    # ``ImplMeta`` 在类创建时写入 Alembic 的 ``_impls`` 注册表；重复导入或
    # 重复调用是幂等的，这里显式引用一下两个类，避免 linter 认为它们未使用。
    assert DamengImpl.__dialect__ == "dm"
    assert DamengAliasImpl.__dialect__ == "dameng"


__all__ = ["DamengImpl", "DamengAliasImpl", "register_dm8_dialect_impl"]
