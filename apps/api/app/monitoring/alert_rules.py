# apps/api/app/monitoring/alert_rules.py
"""告警规则模块

根据详细设计说明书 7.3 节实现。
定义系统告警规则，用于检测各类异常情况。
"""

from dataclasses import dataclass, field
from datetime import datetime, timedelta
from enum import Enum
from typing import Any, Callable, Dict, List, Optional, Tuple
import asyncio
import logging
import os
import uuid

from app.common.time import utcnow
from app.config import settings
from app.monitoring.alert_manager import AlertManager, AlertSeverity, get_alert_manager

logger = logging.getLogger(__name__)

# 指标采集周期与「多久读不到算采集失效」。告警检查与指标采集是 beat 上
# 两个独立任务：只要 run_alert_checks 还在跑，就能用本进程记录的时间戳
# 判断采集链路是否已经停摆，不需要再读一次指标来「自证」。
METRIC_COLLECTION_INTERVAL_SECONDS = 60
METRIC_STALE_COLLECTION_CYCLES = 3
METRIC_STALE_AFTER_SECONDS = (
    METRIC_COLLECTION_INTERVAL_SECONDS * METRIC_STALE_COLLECTION_CYCLES
)

# 采集失效告警用独立命名空间，避免和业务规则状态/去重键互相覆盖。
METRIC_COLLECTION_ALERT_PREFIX = "metric_collection_stale"
METRIC_PROVIDER_ERROR_PREFIX = "metric_provider_error"

# 告警去重状态外置到缓存（Redis 优先，Memory 后端作为单进程退化）。
# 只放「跨进程必须共享」的少量标记，规则状态本身仍留在进程内用于展示。
ALERT_STATE_KEY_PREFIX = "alert:engine"
RULE_EPISODE_TTL_SECONDS = 3600
METRIC_HEALTH_TTL_SECONDS = 7 * 24 * 3600
METRIC_ALERT_FLAG_TTL_SECONDS = 3600

# 缓存操作不可用时的哨兵：调用方据此退回进程内状态，不能把「读写失败」
# 当成「键不存在」——那会造成重复告警或假恢复。
_CACHE_UNAVAILABLE = object()

# 进程级失败计数，和日志里的 alert_notify_failures_total 一起作为可观测
# 指标；Prometheus 客户端未启用时也至少能在日志/单测里看到。
ALERT_NOTIFY_FAILURE_TOTAL = 0


def _parse_shared_datetime(value: Any) -> Optional[datetime]:
    """解析缓存里的 ISO 时间字符串（Redis 返回 JSON 后为 str）。"""
    if isinstance(value, datetime):
        return value
    if isinstance(value, str):
        try:
            return datetime.fromisoformat(value)
        except ValueError:
            return None
    return None



class RuleType(str, Enum):
    """规则类型"""
    THRESHOLD = "threshold"           # 阈值规则
    RATE = "rate"                     # 速率规则
    COMPARISON = "comparison"         # 比较规则
    ANOMALY = "anomaly"              # 异常检测规则


class ComparisonOperator(str, Enum):
    """比较运算符"""
    GT = "gt"       # 大于
    GTE = "gte"     # 大于等于
    LT = "lt"       # 小于
    LTE = "lte"     # 小于等于
    EQ = "eq"       # 等于
    NEQ = "neq"     # 不等于


@dataclass
class AlertRuleConfig:
    """告警规则配置"""
    name: str                           # 规则名称
    description: str                    # 规则描述
    rule_type: RuleType                 # 规则类型
    metric_name: str                    # 指标名称
    severity: AlertSeverity             # 告警级别
    threshold: Optional[float] = None   # 阈值
    operator: ComparisonOperator = ComparisonOperator.GT
    duration: int = 60                  # 持续时间（秒）
    cooldown: int = 300                 # 冷却时间（秒）
    enabled: bool = True                # 是否启用
    labels: Dict[str, str] = field(default_factory=dict)
    annotations: Dict[str, str] = field(default_factory=dict)


@dataclass
class RuleState:
    """规则状态"""
    rule_name: str
    is_firing: bool = False
    firing_since: Optional[datetime] = None
    last_triggered: Optional[datetime] = None
    last_value: Optional[float] = None
    trigger_count: int = 0
    # 本轮持续超阈值期间是否已经发过告警。``is_firing`` 在首次进入时就置
    # True（此时还没到 duration、尚未告警），不能用它判断「本轮告过警」；
    # 否则冷却一过会重复告警，且 duration 内回落还会发出空恢复。
    alerted_in_episode: bool = False


class AlertRuleEngine:
    """告警规则引擎

    负责评估告警规则并触发告警。
    """

    def __init__(
        self,
        alert_manager: Optional[AlertManager] = None,
        *,
        metric_stale_after_seconds: int = METRIC_STALE_AFTER_SECONDS,
        cache: Optional[Any] = None,
    ):
        """初始化规则引擎

        Args:
            alert_manager: 告警管理器
            metric_stale_after_seconds: 指标多久没有成功读到就判定采集失效
            cache: 共享去重状态使用的缓存后端；默认取 ``get_cache_backend()``
        """
        self.alert_manager = alert_manager
        self.rules: Dict[str, AlertRuleConfig] = {}
        self.states: Dict[str, RuleState] = {}
        self._metric_providers: Dict[str, Callable] = {}
        self._metric_stale_after_seconds = max(int(metric_stale_after_seconds), 1)
        self._cache = cache

        # 指标采集健康度的进程内镜像：最后一次成功读取的时间与值、连续
        # 提供者异常的首末时间，以及本轮采集失效告警是否已发出。权威状态
        # 在缓存里；这里只在缓存不可用时兜底，并让单测可以直接观察。
        self._metric_last_success: Dict[str, datetime] = {}
        self._metric_last_value: Dict[str, float] = {}
        self._metric_error_first: Dict[str, datetime] = {}
        self._metric_error_last: Dict[str, datetime] = {}
        self._collection_failure_alerted: Dict[str, str] = {}

    def register_rule(self, rule: AlertRuleConfig) -> None:
        """注册告警规则

        Args:
            rule: 告警规则配置
        """
        self.rules[rule.name] = rule
        self.states[rule.name] = RuleState(rule_name=rule.name)
        logger.info(f"Registered alert rule: {rule.name}")

    def unregister_rule(self, rule_name: str) -> None:
        """注销告警规则

        Args:
            rule_name: 规则名称
        """
        if rule_name in self.rules:
            del self.rules[rule_name]
            del self.states[rule_name]
            logger.info(f"Unregistered alert rule: {rule_name}")

    def register_metric_provider(
        self,
        metric_name: str,
        provider: Callable[[], Optional[float]]
    ) -> None:
        """注册指标提供者

        Args:
            metric_name: 指标名称
            provider: 指标获取函数；返回 ``None`` 表示「无数据」（指标键缺失、
                数据源不可用等），与读数 ``0`` 是两回事，规则引擎不得把前者
                当成健康值。
        """
        self._metric_providers[metric_name] = provider

    # ------------------------------------------------------------------
    # 共享去重状态
    #
    # beat 每 60 秒派发一次告警检查，dev / k8s 的 worker 默认是 prefork 多
    # 进程：同一个规则可能落到不同子进程。进程内的 ``alerted_in_episode``
    # 与 ``_last_alert_times`` 无法阻止重复告警，也无法让任意一个子进程在
    # 恢复时补发恢复。以下状态放进缓存（Redis 优先），用 SET NX / DEL 的
    # 原子语义保证跨进程「只发一次」；缓存不可用时退回进程内状态。
    # ------------------------------------------------------------------

    def _cache_backend(self) -> Optional[Any]:
        if self._cache is not None:
            return self._cache
        try:
            from app.cache.factory import get_cache_backend

            return get_cache_backend()
        except Exception:
            logger.warning("获取告警共享状态缓存失败，退回进程内状态", exc_info=True)
            return None

    async def _cache_op(self, operation: str, *args: Any, **kwargs: Any) -> Any:
        backend = self._cache_backend()
        if backend is None:
            return _CACHE_UNAVAILABLE
        try:
            return await getattr(backend, operation)(*args, **kwargs)
        except Exception:
            logger.warning(
                "告警共享状态操作 %s 失败，退回进程内状态", operation, exc_info=True
            )
            return _CACHE_UNAVAILABLE

    def _rule_state_key(self, rule_name: str, suffix: str) -> str:
        return f"{ALERT_STATE_KEY_PREFIX}:rule:{rule_name}:{suffix}"

    def _metric_state_key(self, metric_name: str, suffix: str) -> str:
        return f"{ALERT_STATE_KEY_PREFIX}:metric:{metric_name}:{suffix}"

    @staticmethod
    def _episode_ttl(rule: AlertRuleConfig) -> int:
        return max(rule.duration + rule.cooldown, RULE_EPISODE_TTL_SECONDS)

    async def _acquire_rule_episode(
        self, rule_name: str, token: str, ttl: int
    ) -> bool:
        """用 SET NX 认领本轮告警；只有一个进程能认领成功。"""
        result = await self._cache_op(
            "set",
            self._rule_state_key(rule_name, "episode"),
            token,
            ex=ttl,
            nx=True,
        )
        if result is _CACHE_UNAVAILABLE:
            state = self.states.get(rule_name)
            if state is None or state.alerted_in_episode:
                return False
            state.alerted_in_episode = True
            return True
        return bool(result)

    async def _release_rule_episode(self, rule_name: str, token: str) -> bool:
        """发送失败时仅撤掉自己认领的 episode，让下一轮可以重试。"""
        result = await self._cache_op(
            "delete_if_value",
            self._rule_state_key(rule_name, "episode"),
            token,
        )
        if result is _CACHE_UNAVAILABLE:
            state = self.states.get(rule_name)
            was = bool(state and state.alerted_in_episode)
            if state is not None:
                state.alerted_in_episode = False
            return was
        return bool(result)

    async def _restore_rule_episode(
        self, rule_name: str, token: str, ttl: int
    ) -> None:
        """恢复发送失败时回滚认领；若已有新 episode 则不覆盖。"""
        result = await self._cache_op(
            "set",
            self._rule_state_key(rule_name, "episode"),
            token,
            ex=ttl,
            nx=True,
        )
        if result is _CACHE_UNAVAILABLE:
            state = self.states.get(rule_name)
            if state is not None:
                state.alerted_in_episode = True

    async def _recover_rule_episode(self, rule_name: str) -> bool:
        """原子删除 episode；删除成功的进程负责发恢复事件。

        不能用 ``delete_if_value``：恢复可能由任何一个子进程观察到，它手里
        没有当初认领时的 token。``DEL`` 本身是原子的，多个进程同时恢复也
        只有一个返回 True。
        """
        result = await self._cache_op(
            "delete", self._rule_state_key(rule_name, "episode")
        )
        if result is _CACHE_UNAVAILABLE:
            state = self.states.get(rule_name)
            was = bool(state and state.alerted_in_episode)
            if state is not None:
                state.alerted_in_episode = False
            return was
        return bool(result)

    async def _refresh_rule_episode(self, rule_name: str, ttl: int) -> None:
        await self._cache_op(
            "expire", self._rule_state_key(rule_name, "episode"), ttl
        )

    async def _rule_cooldown_active(
        self, rule: AlertRuleConfig, now: datetime
    ) -> bool:
        """冷却时间只抑制「新一轮告警」，不能连恢复判定一起短路。

        缓存里存的是告警时间戳而不是单纯的存在标记，这样虚拟时钟测试与
        跨进程判断使用同一套时间语义；TTL 只负责回收陈旧键。
        """
        if rule.cooldown <= 0:
            return False
        raw = await self._cache_op(
            "get", self._rule_state_key(rule.name, "cooldown")
        )
        if raw is not _CACHE_UNAVAILABLE and isinstance(raw, dict):
            triggered_at = _parse_shared_datetime(raw.get("at"))
            if triggered_at is not None:
                return now < triggered_at + timedelta(seconds=rule.cooldown)
            return True
        state = self.states.get(rule.name)
        if state is not None and state.last_triggered is not None:
            return now < state.last_triggered + timedelta(seconds=rule.cooldown)
        return False

    async def _mark_rule_cooldown(
        self, rule: AlertRuleConfig, now: datetime
    ) -> None:
        if rule.cooldown > 0:
            await self._cache_op(
                "set",
                self._rule_state_key(rule.name, "cooldown"),
                {"at": now.isoformat()},
                ex=max(int(rule.cooldown), 1),
            )

    async def _bump_trigger_count(self, rule_name: str) -> int:
        result = await self._cache_op(
            "incr", self._rule_state_key(rule_name, "trigger_count")
        )
        state = self.states.get(rule_name)
        if result is _CACHE_UNAVAILABLE or not isinstance(result, int):
            if state is None:
                return 1
            state.trigger_count += 1
            return state.trigger_count
        if state is not None:
            state.trigger_count = int(result)
        return int(result)

    async def _record_metric_success(
        self, metric_name: str, value: float
    ) -> None:
        now = utcnow()
        self._metric_last_success[metric_name] = now
        self._metric_last_value[metric_name] = value
        self._metric_error_first.pop(metric_name, None)
        self._metric_error_last.pop(metric_name, None)
        await self._cache_op(
            "set",
            self._metric_state_key(metric_name, "health"),
            {"last_success": now.isoformat(), "last_value": value},
            ex=METRIC_HEALTH_TTL_SECONDS,
        )
        # 采集恢复后清掉提供者异常记录，避免旧异常影响下一轮判断。
        await self._cache_op(
            "delete", self._metric_state_key(metric_name, "error")
        )

    async def _record_metric_provider_error(self, metric_name: str) -> None:
        now = utcnow()
        raw = await self._cache_op(
            "get", self._metric_state_key(metric_name, "error")
        )
        first: Optional[datetime] = None
        last: Optional[datetime] = None
        if raw is not _CACHE_UNAVAILABLE and isinstance(raw, dict):
            first = _parse_shared_datetime(raw.get("first_error"))
            last = _parse_shared_datetime(raw.get("last_error"))
        if first is None or last is None:
            first = self._metric_error_first.get(metric_name)
            last = self._metric_error_last.get(metric_name)

        # 两次异常间隔超过两个采集周期就视为新的一段连续异常。
        if (
            first is None
            or last is None
            or (now - last).total_seconds()
            > 2 * METRIC_COLLECTION_INTERVAL_SECONDS
        ):
            first = now
        self._metric_error_first[metric_name] = first
        self._metric_error_last[metric_name] = now
        await self._cache_op(
            "set",
            self._metric_state_key(metric_name, "error"),
            {
                "first_error": first.isoformat(),
                "last_error": now.isoformat(),
            },
            ex=METRIC_HEALTH_TTL_SECONDS,
        )

    async def _read_metric_health(
        self, metric_name: str
    ) -> Optional[Tuple[datetime, float]]:
        raw = await self._cache_op(
            "get", self._metric_state_key(metric_name, "health")
        )
        if raw is not _CACHE_UNAVAILABLE and isinstance(raw, dict):
            last_success = _parse_shared_datetime(raw.get("last_success"))
            last_value = raw.get("last_value")
            if last_success is not None and last_value is not None:
                return last_success, last_value
        last_success = self._metric_last_success.get(metric_name)
        last_value = self._metric_last_value.get(metric_name)
        if last_success is not None and last_value is not None:
            return last_success, last_value
        return None

    async def _read_metric_error(
        self, metric_name: str
    ) -> Optional[Tuple[datetime, datetime]]:
        raw = await self._cache_op(
            "get", self._metric_state_key(metric_name, "error")
        )
        if raw is not _CACHE_UNAVAILABLE and isinstance(raw, dict):
            first = _parse_shared_datetime(raw.get("first_error"))
            last = _parse_shared_datetime(raw.get("last_error"))
            if first is not None and last is not None:
                return first, last
        first = self._metric_error_first.get(metric_name)
        last = self._metric_error_last.get(metric_name)
        if first is not None and last is not None:
            return first, last
        return None

    async def _read_metric_alert_flag(self, metric_name: str) -> Optional[str]:
        raw = await self._cache_op(
            "get", self._metric_state_key(metric_name, "alert")
        )
        if raw is not _CACHE_UNAVAILABLE and raw is not None:
            if isinstance(raw, dict):
                return str(raw.get("reason") or "stale")
            return "stale"
        return self._collection_failure_alerted.get(metric_name)

    async def _claim_metric_alert(
        self, metric_name: str, reason: str, now: datetime
    ) -> bool:
        result = await self._cache_op(
            "set",
            self._metric_state_key(metric_name, "alert"),
            {"reason": reason, "alerted_at": now.isoformat()},
            ex=METRIC_ALERT_FLAG_TTL_SECONDS,
            nx=True,
        )
        if result is _CACHE_UNAVAILABLE:
            if metric_name in self._collection_failure_alerted:
                return False
            self._collection_failure_alerted[metric_name] = reason
            return True
        if result:
            self._collection_failure_alerted[metric_name] = reason
            return True
        return False

    async def _clear_metric_alert(self, metric_name: str) -> bool:
        result = await self._cache_op(
            "delete", self._metric_state_key(metric_name, "alert")
        )
        if result is _CACHE_UNAVAILABLE:
            was = metric_name in self._collection_failure_alerted
            self._collection_failure_alerted.pop(metric_name, None)
            return was
        if result:
            self._collection_failure_alerted.pop(metric_name, None)
            return True
        return False

    async def _refresh_metric_alert(self, metric_name: str) -> None:
        await self._cache_op(
            "expire",
            self._metric_state_key(metric_name, "alert"),
            METRIC_ALERT_FLAG_TTL_SECONDS,
        )

    async def _restore_metric_alert(
        self, metric_name: str, reason: str, now: datetime
    ) -> None:
        """恢复通知发送失败时把告警标记放回去，下一轮重新尝试。"""
        result = await self._cache_op(
            "set",
            self._metric_state_key(metric_name, "alert"),
            {"reason": reason, "alerted_at": now.isoformat()},
            ex=METRIC_ALERT_FLAG_TTL_SECONDS,
            nx=True,
        )
        if result is _CACHE_UNAVAILABLE:
            self._collection_failure_alerted.setdefault(metric_name, reason)

    async def get_metric_value(self, metric_name: str) -> Optional[float]:
        """获取指标值

        Args:
            metric_name: 指标名称

        Returns:
            Optional[float]: 指标值
        """
        provider = self._metric_providers.get(metric_name)
        if provider is None:
            logger.warning(f"No provider for metric: {metric_name}")
            return None

        try:
            if asyncio.iscoroutinefunction(provider):
                return await provider()
            return provider()
        except Exception as e:
            logger.error(f"Error getting metric {metric_name}: {e}")
            # 提供者异常与「指标键尚未写入」不同：前者是监控链路真的坏了，
            # 由采集健康检查按 provider_error 处理；后者在从未成功读取过时
            # 不告警（Q-31 / #326）。
            await self._record_metric_provider_error(metric_name)
            return None

    def _compare(
        self,
        value: float,
        threshold: float,
        operator: ComparisonOperator
    ) -> bool:
        """比较值与阈值

        Args:
            value: 当前值
            threshold: 阈值
            operator: 比较运算符

        Returns:
            bool: 比较结果
        """
        if operator == ComparisonOperator.GT:
            return value > threshold
        elif operator == ComparisonOperator.GTE:
            return value >= threshold
        elif operator == ComparisonOperator.LT:
            return value < threshold
        elif operator == ComparisonOperator.LTE:
            return value <= threshold
        elif operator == ComparisonOperator.EQ:
            return value == threshold
        elif operator == ComparisonOperator.NEQ:
            return value != threshold
        return False

    async def evaluate_rule(self, rule: AlertRuleConfig) -> Tuple[bool, Optional[float]]:
        """评估单个规则

        Args:
            rule: 告警规则

        Returns:
            Tuple[bool, Optional[float]]: (是否触发, 当前值)
        """
        if not rule.enabled:
            return False, None

        value = await self.get_metric_value(rule.metric_name)
        if value is None:
            return False, None

        # 只有真正读到值才算「采集成功」。读不到（键过期、缓存/DB 异常）
        # 不刷新时间戳，由 _check_metric_collection_health 单独判定失效。
        await self._record_metric_success(rule.metric_name, value)

        if rule.threshold is None:
            return False, value

        is_triggered = self._compare(value, rule.threshold, rule.operator)
        return is_triggered, value

    async def check_rule(self, rule_name: str) -> Optional[Dict[str, Any]]:
        """检查规则并可能触发告警

        Args:
            rule_name: 规则名称

        Returns:
            Optional[Dict]: 告警信息（如果触发）
        """
        rule = self.rules.get(rule_name)
        if rule is None:
            return None

        state = self.states[rule_name]
        now = utcnow()

        is_triggered, value = await self.evaluate_rule(rule)
        state.last_value = value

        # 「读不到」不是「已恢复」。指标键过期/被删时 value 为 None，
        # 必须原样保留 is_firing / alerted_in_episode，不能走下面的恢复
        # 分支发出 current_value=None 的假恢复。采集失效由独立的
        # _check_metric_collection_health 告警，混进业务规则状态会掩盖
        # 真实的业务告警。
        if value is None:
            return None

        if is_triggered:
            if not state.is_firing:
                state.is_firing = True
                state.firing_since = now
                state.alerted_in_episode = False
                return None

            # 检查持续时间
            duration = (now - state.firing_since).total_seconds()
            if duration < rule.duration:
                return None

            # 同一段持续超阈值只告警一次。本进程已经发过告警时直接短路；
            # 同时刷新共享 episode 的 TTL，避免长时间 firing 后被误判为新
            # 一轮而重复告警。
            if state.alerted_in_episode:
                await self._refresh_rule_episode(
                    rule.name, self._episode_ttl(rule)
                )
                return None

            # 冷却时间只抑制「新一轮告警」，不能连恢复判定一起短路：
            # 否则恢复会一直卡到冷却结束，is_firing 长时间停留在过期状态。
            if await self._rule_cooldown_active(rule, now):
                return None

            token = uuid.uuid4().hex
            episode_ttl = self._episode_ttl(rule)
            # SET NX：多进程同时达到 duration 时只有一个进程能认领并发送。
            if not await self._acquire_rule_episode(
                rule.name, token, episode_ttl
            ):
                state.alerted_in_episode = True
                await self._refresh_rule_episode(rule.name, episode_ttl)
                return None

            # 先发送，成功后才记账。发送失败时撤掉认领，下一轮仍会重试，
            # 不会出现「状态已是告警中、实际一条通知都没发出去」（#325）。
            delivered = await self._notify_alert_manager(
                title=f"Alert: {rule.name}",
                message=(
                    f"{rule.description}. Current value: {value}, "
                    f"threshold: {rule.threshold}"
                ),
                severity=rule.severity,
                labels=rule.labels,
                annotations={**rule.annotations, "event": "firing"},
                dedupe_key=f"rule:{rule.name}",
                cooldown=rule.cooldown,
            )
            if not delivered:
                await self._release_rule_episode(rule.name, token)
                state.alerted_in_episode = False
                return None

            trigger_count = await self._bump_trigger_count(rule.name)
            await self._mark_rule_cooldown(rule, now)
            state.last_triggered = now
            state.alerted_in_episode = True
            alert_info = {
                "event": "firing",
                "rule_name": rule.name,
                "description": rule.description,
                "severity": rule.severity.value,
                "metric_name": rule.metric_name,
                "current_value": value,
                "threshold": rule.threshold,
                "operator": rule.operator.value,
                "duration": duration,
                "trigger_count": trigger_count,
                "labels": rule.labels,
                "annotations": rule.annotations
            }

            logger.warning(f"Alert triggered: {rule.name}, value={value}, threshold={rule.threshold}")
            return alert_info

        # 恢复：本轮确实告过警、现在回落，才发一次恢复事件。
        # 不再依赖本进程的 ``is_firing`` / ``alerted_in_episode``：多进程下
        # 恢复可能落到没有保存 firing 状态的子进程，必须用共享 episode 的
        # 原子删除来判定「谁负责发恢复」。
        state.is_firing = False
        state.firing_since = None
        recovered = await self._recover_rule_episode(rule.name)
        state.alerted_in_episode = False
        if not recovered:
            return None

        recovery_info = {
            "event": "recovery",
            "rule_name": rule.name,
            "description": rule.description,
            "severity": rule.severity.value,
            "metric_name": rule.metric_name,
            "current_value": value,
            "threshold": rule.threshold,
            "operator": rule.operator.value,
            "labels": rule.labels,
            "annotations": rule.annotations,
        }
        delivered = await self._notify_alert_manager(
            title=f"Resolved: {rule.name}",
            message=(
                f"{rule.description}. Current value: {value}, "
                f"threshold: {rule.threshold}"
            ),
            severity=AlertSeverity.INFO,
            labels=rule.labels,
            annotations={**rule.annotations, "event": "recovery"},
            dedupe_key=f"rule:{rule.name}:recovery",
            cooldown=0,
        )
        if not delivered:
            # 恢复通知没发出去：把 episode 放回去，下一轮还能再试一次。
            await self._restore_rule_episode(
                rule.name, uuid.uuid4().hex, self._episode_ttl(rule)
            )
            state.alerted_in_episode = True
            return None
        logger.info(f"Alert resolved: {rule.name}")
        return recovery_info

    async def _notify_alert_manager(
        self,
        *,
        title: str,
        message: str,
        severity: AlertSeverity,
        labels: Dict[str, str],
        annotations: Dict[str, str],
        dedupe_key: str,
        cooldown: int,
    ) -> bool:
        """发送通知并返回是否成功；失败不得影响规则状态机与其它规则。

        返回值用于「先发送、后记账」：只有 True 才允许写 last_triggered /
        trigger_count / alerted_in_episode；False 时调用方回滚 episode。
        """
        if not self.alert_manager:
            # 没有配置告警管理器时没有可失败的通道；保留原有的纯事件行为。
            return True
        try:
            await self.alert_manager.send_alert(
                title=title,
                message=message,
                severity=severity,
                source="alert_rule_engine",
                labels=labels,
                annotations=annotations,
                dedupe_key=dedupe_key,
                cooldown=cooldown,
            )
            return True
        except Exception:
            global ALERT_NOTIFY_FAILURE_TOTAL
            ALERT_NOTIFY_FAILURE_TOTAL += 1
            logger.exception(
                "Failed to send alert notification: %s "
                "(alert_notify_failures_total=%s)",
                title,
                ALERT_NOTIFY_FAILURE_TOTAL,
            )
            return False


    async def check_all_rules(self) -> List[Dict[str, Any]]:
        """检查所有规则

        Returns:
            List[Dict]: 触发的告警列表
        """
        alerts = []
        # 本轮告警检查自身的运行时间戳：与指标采集任务无关，beat 活着就能判。
        now = utcnow()
        for rule_name in list(self.rules):
            try:
                alert = await self.check_rule(rule_name)
            except Exception:
                # 单条规则/单个指标读取失败不能让其它规则也不跑
                logger.exception("Alert rule %s failed; continuing", rule_name)
                continue
            if alert:
                alerts.append(alert)
        try:
            alerts.extend(await self._check_metric_collection_health(now))
        except Exception:
            # 采集健康检查自身出错也不能吞掉本轮已经产生的业务告警
            logger.exception("Metric collection health check failed; continuing")
        return alerts

    async def _check_metric_collection_health(
        self, now: datetime
    ) -> List[Dict[str, Any]]:
        """检查指标采集是否已经停摆，必要时发出独立的采集失效告警。

        共享状态（最后一次成功读取、连续提供者异常、告警是否已发出）放在
        缓存里，因此 beat 派发到任意 prefork 子进程都能看到同一份判断，不会
        每个子进程各发一条。失效告警不写入任何 ``RuleState``；恢复只能由
        「失效之后又读到正常值」触发，读不到永远不算恢复。

        两类失效分开判定（#326）：

        * ``stale``：曾经成功读到过，之后连续超过阈值没有新读数；
        * ``provider_error``：提供者持续抛异常，即使从未成功读到过也要报，
          否则监控链路坏了会完全静默。

        「从未观测到数据、提供者也不报错」（例如指标写入方尚未部署）不告警，
        避免上线后 3 分钟就出现永久 WARNING。
        """
        monitored = sorted({
            rule.metric_name
            for rule in self.rules.values()
            if rule.enabled and rule.metric_name in self._metric_providers
        })
        alerts: List[Dict[str, Any]] = []

        for metric_name in monitored:
            health = await self._read_metric_health(metric_name)
            alert_reason = await self._read_metric_alert_flag(metric_name)

            if health is not None:
                last_success, last_value = health
                stale_seconds = max((now - last_success).total_seconds(), 0.0)

                if stale_seconds >= self._metric_stale_after_seconds:
                    if alert_reason is not None:
                        await self._refresh_metric_alert(metric_name)
                        continue
                    if not await self._claim_metric_alert(
                        metric_name, "stale", now
                    ):
                        continue
                    alert_info = {
                        "event": "firing",
                        "rule_name": (
                            f"{METRIC_COLLECTION_ALERT_PREFIX}:{metric_name}"
                        ),
                        "description": (
                            "Metric collection has stopped producing values"
                        ),
                        "severity": AlertSeverity.WARNING.value,
                        "metric_name": metric_name,
                        "failure_reason": "stale",
                        "current_value": None,
                        "threshold": self._metric_stale_after_seconds,
                        "last_success_at": last_success.isoformat(),
                        "stale_seconds": round(stale_seconds, 3),
                        "labels": {"category": "monitoring"},
                        "annotations": {
                            "runbook": (
                                "Check the monitoring queue, beat schedule "
                                "and metric writer"
                            ),
                            "event": "firing",
                        },
                    }
                    delivered = await self._notify_alert_manager(
                        title=(
                            "Alert: metric collection stale "
                            f"({metric_name})"
                        ),
                        message=(
                            f"No value for metric {metric_name} for "
                            f"{stale_seconds:.0f}s "
                            f"(threshold {self._metric_stale_after_seconds}s)"
                        ),
                        severity=AlertSeverity.WARNING,
                        labels={
                            "category": "monitoring",
                            "metric": metric_name,
                        },
                        annotations={"event": "firing"},
                        dedupe_key=f"metric-collection:{metric_name}",
                        cooldown=0,
                    )
                    if not delivered:
                        await self._clear_metric_alert(metric_name)
                        continue
                    logger.warning(
                        "Metric collection stale for %s: no value for %.0fs "
                        "(threshold %ss)",
                        metric_name,
                        stale_seconds,
                        self._metric_stale_after_seconds,
                    )
                    alerts.append(alert_info)
                    continue

                # 成功读数落在阈值窗口内。只有此前确实发过失效告警（共享
                # 标记仍在）才发恢复；否则「首次成功」不是恢复。
                if alert_reason is None:
                    continue
                if not await self._clear_metric_alert(metric_name):
                    # 另一个进程已经原子删除并负责发恢复。
                    continue
                (
                    recovery_info,
                    recovery_title,
                    recovery_message,
                ) = self._metric_recovery_payload(
                    metric_name, alert_reason, last_success, last_value
                )
                delivered = await self._notify_alert_manager(
                    title=recovery_title,
                    message=recovery_message,
                    severity=AlertSeverity.INFO,
                    labels={"category": "monitoring", "metric": metric_name},
                    annotations={"event": "recovery"},
                    dedupe_key=(
                        self._metric_recovery_dedupe_key(
                            metric_name, alert_reason
                        )
                    ),
                    cooldown=0,
                )
                if not delivered:
                    await self._restore_metric_alert(
                        metric_name, alert_reason, now
                    )
                    continue
                logger.info(
                    "Metric collection recovered for %s: value=%s",
                    metric_name,
                    last_value,
                )
                alerts.append(recovery_info)
                continue

            # 从未成功读取过该指标。
            if alert_reason is not None:
                # 没有真实读数不能恢复；保留告警状态并续期，避免失效持续
                # 超过 TTL 后又发一条重复告警。
                await self._refresh_metric_alert(metric_name)
                continue

            error = await self._read_metric_error(metric_name)
            if error is None:
                continue
            first_error, last_error = error
            # 必须仍处于连续异常中（最近两个周期内还报过错），且连续时间
            # 达到采集失效阈值。
            if (
                (now - last_error).total_seconds()
                > 2 * METRIC_COLLECTION_INTERVAL_SECONDS
            ):
                continue
            failing_seconds = max((now - first_error).total_seconds(), 0.0)
            if failing_seconds < self._metric_stale_after_seconds:
                continue
            if not await self._claim_metric_alert(
                metric_name, "provider_error", now
            ):
                continue
            alert_info = {
                "event": "firing",
                "rule_name": f"{METRIC_PROVIDER_ERROR_PREFIX}:{metric_name}",
                "description": "Metric provider keeps raising errors",
                "severity": AlertSeverity.WARNING.value,
                "metric_name": metric_name,
                "failure_reason": "provider_error",
                "current_value": None,
                "threshold": self._metric_stale_after_seconds,
                "last_success_at": None,
                "stale_seconds": round(failing_seconds, 3),
                "labels": {"category": "monitoring"},
                "annotations": {
                    "runbook": (
                        "Inspect provider logs; the metric source itself is "
                        "unavailable"
                    ),
                    "event": "firing",
                },
            }
            delivered = await self._notify_alert_manager(
                title=f"Alert: metric provider error ({metric_name})",
                message=(
                    f"Provider for metric {metric_name} has failed for "
                    f"{failing_seconds:.0f}s "
                    f"(threshold {self._metric_stale_after_seconds}s)"
                ),
                severity=AlertSeverity.WARNING,
                labels={"category": "monitoring", "metric": metric_name},
                annotations={"event": "firing"},
                dedupe_key=f"metric-provider-error:{metric_name}",
                cooldown=0,
            )
            if not delivered:
                await self._clear_metric_alert(metric_name)
                continue
            logger.warning(
                "Metric provider failing for %s: %.0fs (threshold %ss)",
                metric_name,
                failing_seconds,
                self._metric_stale_after_seconds,
            )
            alerts.append(alert_info)

        return alerts

    @staticmethod
    def _metric_recovery_dedupe_key(metric_name: str, reason: str) -> str:
        if reason == "provider_error":
            return f"metric-provider-error:{metric_name}:recovery"
        return f"metric-collection:{metric_name}:recovery"

    def _metric_recovery_payload(
        self,
        metric_name: str,
        reason: str,
        last_success: datetime,
        last_value: float,
    ) -> Tuple[Dict[str, Any], str, str]:
        if reason == "provider_error":
            rule_name = f"{METRIC_PROVIDER_ERROR_PREFIX}:{metric_name}"
            description = "Metric provider is returning values again"
            title = f"Resolved: metric provider error ({metric_name})"
        else:
            rule_name = f"{METRIC_COLLECTION_ALERT_PREFIX}:{metric_name}"
            description = "Metric collection is producing values again"
            title = f"Resolved: metric collection stale ({metric_name})"
        alert_info = {
            "event": "recovery",
            "rule_name": rule_name,
            "description": description,
            "severity": AlertSeverity.INFO.value,
            "metric_name": metric_name,
            "failure_reason": reason,
            "current_value": last_value,
            "threshold": self._metric_stale_after_seconds,
            "last_success_at": last_success.isoformat(),
            "stale_seconds": 0.0,
            "labels": {"category": "monitoring"},
            "annotations": {
                "runbook": "No action required",
                "event": "recovery",
            },
        }
        message = (
            f"Metric {metric_name} is readable again (value={last_value})"
        )
        return alert_info, title, message

    def get_rule_states(self) -> Dict[str, Dict[str, Any]]:
        """获取所有规则状态

        Returns:
            Dict: 规则状态
        """
        return {
            name: {
                "is_firing": state.is_firing,
                "firing_since": state.firing_since.isoformat() if state.firing_since else None,
                "last_triggered": state.last_triggered.isoformat() if state.last_triggered else None,
                "last_value": state.last_value,
                "trigger_count": state.trigger_count
            }
            for name, state in self.states.items()
        }


# 预定义的告警规则
def create_default_rules() -> List[AlertRuleConfig]:
    """创建默认告警规则

    Returns:
        List[AlertRuleConfig]: 默认规则列表
    """
    return [
        # 任务失败率告警
        AlertRuleConfig(
            name="task_failure_rate_high",
            description="Task failure rate exceeds threshold",
            rule_type=RuleType.THRESHOLD,
            metric_name="task_failure_rate",
            severity=AlertSeverity.WARNING,
            threshold=0.1,  # 10%
            operator=ComparisonOperator.GT,
            duration=300,
            cooldown=600,
            labels={"category": "task"},
            annotations={"runbook": "Check task logs for errors"}
        ),

        AlertRuleConfig(
            name="task_failure_rate_critical",
            description="Task failure rate is critically high",
            rule_type=RuleType.THRESHOLD,
            metric_name="task_failure_rate",
            severity=AlertSeverity.CRITICAL,
            threshold=0.3,  # 30%
            operator=ComparisonOperator.GT,
            duration=180,
            cooldown=300,
            labels={"category": "task"},
            annotations={"runbook": "Immediate investigation required"}
        ),

        # GPU温度告警
        AlertRuleConfig(
            name="gpu_temperature_high",
            description="GPU temperature exceeds safe threshold",
            rule_type=RuleType.THRESHOLD,
            metric_name="gpu_temperature_max",
            severity=AlertSeverity.WARNING,
            threshold=80.0,  # 80°C
            operator=ComparisonOperator.GT,
            duration=60,
            cooldown=300,
            labels={"category": "gpu"},
            annotations={"runbook": "Check GPU cooling and workload"}
        ),

        AlertRuleConfig(
            name="gpu_temperature_critical",
            description="GPU temperature is critically high",
            rule_type=RuleType.THRESHOLD,
            metric_name="gpu_temperature_max",
            severity=AlertSeverity.CRITICAL,
            threshold=90.0,  # 90°C
            operator=ComparisonOperator.GT,
            duration=30,
            cooldown=120,
            labels={"category": "gpu"},
            annotations={"runbook": "Reduce GPU workload immediately"}
        ),

        # GPU利用率告警
        AlertRuleConfig(
            name="gpu_utilization_high",
            description="GPU utilization is consistently high",
            rule_type=RuleType.THRESHOLD,
            metric_name="gpu_utilization_avg",
            severity=AlertSeverity.INFO,
            threshold=95.0,  # 95%
            operator=ComparisonOperator.GT,
            duration=600,
            cooldown=1800,
            labels={"category": "gpu"},
            annotations={"runbook": "Consider scaling GPU resources"}
        ),

        # GPU内存告警
        AlertRuleConfig(
            name="gpu_memory_high",
            description="GPU memory usage is high",
            rule_type=RuleType.THRESHOLD,
            metric_name="gpu_memory_usage_percent",
            severity=AlertSeverity.WARNING,
            threshold=90.0,  # 90%
            operator=ComparisonOperator.GT,
            duration=120,
            cooldown=600,
            labels={"category": "gpu"},
            annotations={"runbook": "Check for memory leaks or reduce batch sizes"}
        ),

        # 磁盘使用告警
        AlertRuleConfig(
            name="disk_usage_high",
            description="Disk usage exceeds threshold",
            rule_type=RuleType.THRESHOLD,
            metric_name="disk_usage_percent",
            severity=AlertSeverity.WARNING,
            threshold=80.0,  # 80%
            operator=ComparisonOperator.GT,
            duration=300,
            cooldown=1800,
            labels={"category": "storage"},
            annotations={"runbook": "Clean up old files or expand storage"}
        ),

        AlertRuleConfig(
            name="disk_usage_critical",
            description="Disk usage is critically high",
            rule_type=RuleType.THRESHOLD,
            metric_name="disk_usage_percent",
            severity=AlertSeverity.CRITICAL,
            threshold=95.0,  # 95%
            operator=ComparisonOperator.GT,
            duration=60,
            cooldown=600,
            labels={"category": "storage"},
            annotations={"runbook": "Immediate cleanup required"}
        ),

        # Celery队列长度告警
        AlertRuleConfig(
            name="celery_queue_backlog",
            description="Celery queue has significant backlog",
            rule_type=RuleType.THRESHOLD,
            metric_name="celery_queue_length",
            severity=AlertSeverity.WARNING,
            threshold=100,
            operator=ComparisonOperator.GT,
            duration=300,
            cooldown=600,
            labels={"category": "celery"},
            annotations={"runbook": "Scale workers or investigate slow tasks"}
        ),

        AlertRuleConfig(
            name="celery_queue_critical",
            description="Celery queue backlog is critical",
            rule_type=RuleType.THRESHOLD,
            metric_name="celery_queue_length",
            severity=AlertSeverity.CRITICAL,
            threshold=500,
            operator=ComparisonOperator.GT,
            duration=120,
            cooldown=300,
            labels={"category": "celery"},
            annotations={"runbook": "Immediate scaling required"}
        ),

        # API响应时间告警
        AlertRuleConfig(
            name="api_latency_high",
            description="API response time is high",
            rule_type=RuleType.THRESHOLD,
            metric_name="api_latency_p95",
            severity=AlertSeverity.WARNING,
            threshold=1.0,  # 1秒
            operator=ComparisonOperator.GT,
            duration=180,
            cooldown=600,
            labels={"category": "api"},
            annotations={"runbook": "Check database queries and external services"}
        ),

        # 数据库连接池告警
        AlertRuleConfig(
            name="db_connections_high",
            description="Database connection pool usage is high",
            rule_type=RuleType.THRESHOLD,
            metric_name="db_pool_usage_percent",
            severity=AlertSeverity.WARNING,
            threshold=80.0,  # 80%
            operator=ComparisonOperator.GT,
            duration=120,
            cooldown=600,
            labels={"category": "database"},
            annotations={"runbook": "Check for connection leaks or increase pool size"}
        ),

        # Redis内存告警
        AlertRuleConfig(
            name="redis_memory_high",
            description="Redis memory usage is high",
            rule_type=RuleType.THRESHOLD,
            metric_name="redis_memory_usage_percent",
            severity=AlertSeverity.WARNING,
            threshold=80.0,  # 80%
            operator=ComparisonOperator.GT,
            duration=300,
            cooldown=1800,
            labels={"category": "redis"},
            annotations={"runbook": "Review cache policies and eviction settings"}
        ),

        # 错误率告警
        AlertRuleConfig(
            name="error_rate_high",
            description="HTTP error rate exceeds threshold",
            rule_type=RuleType.THRESHOLD,
            metric_name="http_error_rate",
            severity=AlertSeverity.WARNING,
            threshold=0.05,  # 5%
            operator=ComparisonOperator.GT,
            duration=180,
            cooldown=600,
            labels={"category": "api"},
            annotations={"runbook": "Check application logs for errors"}
        ),
    ]


# 告警规则检查函数（用于 Celery 定时任务）
async def check_task_failure_rate() -> float:
    """检查任务失败率

    Returns:
        float: 失败率 (0-1)
    """
    from app.database.session import async_session_factory
    from app.models.tasks import Task, TaskStatus
    from sqlalchemy import select, func
    from datetime import timedelta

    async with async_session_factory() as session:
        # 查询最近1小时的任务
        since = utcnow() - timedelta(hours=1)

        total_query = select(func.count(Task.id)).where(
            Task.created_at >= since
        )
        total_result = await session.execute(total_query)
        total = total_result.scalar() or 0

        if total == 0:
            return 0.0

        failed_query = select(func.count(Task.id)).where(
            Task.created_at >= since,
            Task.status.in_((TaskStatus.FAILURE.value, TaskStatus.TIMEOUT.value)),
        )
        failed_result = await session.execute(failed_query)
        failed = failed_result.scalar() or 0

        return failed / total


async def check_gpu_temperature() -> Optional[float]:
    """检查 GPU 最高温度。

    Returns:
        ``float``：各卡最高温度；**无 GPU 或取不到读数时返回 ``None``**。

    为什么返回 ``None`` 而不是 ``0.0``：``0.0`` 是"假 0"——它会让
    ``gpu_temperature`` 规则拿到一个"看起来很凉快"的读数，既掩盖了
    "没有 GPU 可读"这个事实，又会让采集健康度把它记成一次成功读取。
    ``None`` 表示"无数据"，由 ``check_rule`` 的 ``value is None`` 分支
    跳过即可（不告警也不误报恢复）。

    另注：``GPUDetector.get_all_gpu_stats()`` 是**同步方法**（``get_gpu_stats``
    还要显式传 ``gpu_index``），原实现 ``await detector.get_gpu_stats()``
    会必然抛 ``TypeError`` 并被 ``get_metric_value`` 吞成 provider_error，
    导致所有部署在接入周期巡检后永久报 ``metric_provider_error``。
    """
    from app.gpu.detector import get_gpu_detector

    detector = get_gpu_detector()
    stats = await asyncio.to_thread(detector.get_all_gpu_stats)

    if not stats:
        return None

    temperatures = [
        float(stat.temperature_celsius)
        for stat in stats
        if getattr(stat, "temperature_celsius", None) is not None
    ]
    if not temperatures:
        return None

    return max(temperatures)


def _disk_usage_path() -> str:
    """磁盘检查的挂载点，默认 ``/``，可用 ``DISK_USAGE_CHECK_PATH`` 覆盖。

    离线交付的数据盘（MinIO / PostgreSQL 卷）常挂在独立挂载点，写满风险不在
    根分区上，因此需要能改。优先读 ``settings``（若契约层后续把该配置项正式
    登记到 ``app.config``），其次读同名环境变量；默认值保持 ``/``，既有部署
    行为不变。
    """
    configured = getattr(settings, "DISK_USAGE_CHECK_PATH", None)
    if not configured:
        configured = os.getenv("DISK_USAGE_CHECK_PATH")
    return str(configured or "/")


async def check_disk_usage() -> Optional[float]:
    """检查磁盘使用率（百分比，0~100）。

    返回 ``None`` 表示「无数据」（挂载点不存在、权限不足、总容量为 0 等）。
    规则引擎收到 ``None`` 时既不触发、也不会把正在告警的规则标记为已恢复——
    磁盘写满或挂载丢失恰恰是最该响的时刻，不能把它折算成「用了 0%」而谎报健康。
    """
    import shutil

    path = _disk_usage_path()
    try:
        total, used, _free = shutil.disk_usage(path)
    except Exception:
        logger.warning(
            "读取磁盘使用率失败（挂载点 %s），按「无数据」处理", path, exc_info=True
        )
        return None
    if total <= 0:
        logger.warning("磁盘挂载点 %s 总容量为 0，按「无数据」处理", path)
        return None
    return (used / total) * 100


async def check_celery_queue_length() -> Optional[int]:
    """检查Celery队列长度

    Returns:
        Optional[int]: 队列长度；指标键缺失或缓存不可用时返回 ``None``，
        表示「无数据」。不能把这两种情况折算成 ``0``——``0`` 是「队列为空」
        的正常读数，会把告警规则误判为健康（Q-11a）。
    """
    from app.cache.factory import get_cache_backend

    cache = get_cache_backend()
    try:
        # 尝试从Redis获取队列长度
        length = await cache.get("celery:queue:default:length")
    except Exception:
        logger.warning("读取 Celery 队列长度失败，按「无数据」处理", exc_info=True)
        return None

    if length is None:
        return None
    try:
        return int(length)
    except (TypeError, ValueError):
        logger.warning("Celery 队列长度取值非法（%r），按「无数据」处理", length)
        return None


# 全局规则引擎实例
_rule_engine: Optional[AlertRuleEngine] = None


def get_rule_engine() -> AlertRuleEngine:
    """获取告警规则引擎单例

    Returns:
        AlertRuleEngine: 规则引擎实例
    """
    global _rule_engine
    if _rule_engine is None:
        _rule_engine = AlertRuleEngine(alert_manager=get_alert_manager())

        # 注册默认规则
        for rule in create_default_rules():
            _rule_engine.register_rule(rule)

        # 注册指标提供者
        _rule_engine.register_metric_provider("task_failure_rate", check_task_failure_rate)
        _rule_engine.register_metric_provider("gpu_temperature_max", check_gpu_temperature)
        _rule_engine.register_metric_provider("disk_usage_percent", check_disk_usage)
        _rule_engine.register_metric_provider("celery_queue_length", check_celery_queue_length)

    return _rule_engine


async def run_alert_checks() -> List[Dict[str, Any]]:
    """运行所有告警检查

    Returns:
        List[Dict]: 触发的告警列表
    """
    engine = get_rule_engine()
    return await engine.check_all_rules()
