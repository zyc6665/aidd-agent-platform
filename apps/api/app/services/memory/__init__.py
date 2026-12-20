"""项目记忆与方法检索服务包（Phase C / 设计 §4、§7 DD07）。

- ``retrieval``：记忆类别/状态/可见性与检索服务端口（租户/项目/用户/授权/截至时间过滤，
  来源去重、版本冲突并列；撤权内容绝不泄露）。
- ``revisions``：更正/撤回的失效路径占位（supersedes 链与反向依赖索引收集）。
"""

from __future__ import annotations

__all__ = ["retrieval", "revisions"]
