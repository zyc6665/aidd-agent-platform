# apps/api/app/tasks/state_machine.py
"""任务状态机

依据《03-系统架构设计说明书》3.4 节与《04-数据模型设计说明书》4.2 节实现。
规格八态 = CREATED / QUEUED / RUNNING / SUCCEEDED / FAILED / CANCELLED / TIMEOUT / REJECTED，
与内部枚举的对应关系是 PENDING=CREATED、SUCCESS=SUCCEEDED、FAILURE=FAILED、
CANCELED=CANCELLED；本次补齐 QUEUED 与 TIMEOUT 两态，共七态。
REJECTED（准入拒绝）尚未落库，仍是规格与实现的既有偏差，不在本次范围。

状态转换规则：
- PENDING -> QUEUED, RUNNING, CANCELED, FAILURE（入队 / 直接调度 / 取消 / 启动前校验失败）
- QUEUED  -> RUNNING, CANCELED, FAILURE, TIMEOUT（被调度 / 取消 / 准入失败 / 排队超时）
- RUNNING -> SUCCESS, FAILURE, CANCELED, TIMEOUT, QUEUED, PENDING
             （完成 / 失败 / 取消 / 执行超时 / GPU 不足重新入队 / 旧路径回退重排）
- SUCCESS -> (终态)
- FAILURE -> PENDING, QUEUED（重试）
- TIMEOUT -> PENDING, QUEUED（重试）
- CANCELED -> PENDING, QUEUED, SUCCESS, FAILURE（重新提交 / 远端结果补回）
"""

from typing import TYPE_CHECKING, Dict, Optional, Set
import logging

from app.common.time import utcnow
from app.models.tasks import TaskStatus
from app.tasks.attempts import (
    clear_task_execution_control,
    get_execution_attempt_id,
)

if TYPE_CHECKING:
    from app.models.tasks import Task

logger = logging.getLogger(__name__)

DEFAULT_MAX_RETRIES = 3
# 排队起点（docs/18 §6.4 B-2b）：转入 QUEUED 时写入，排队超时巡检据此判定。
# 用它而不是 created_at：任务可能先 PENDING 停留（等上传物化、等前置校验），
# 那段时间不该算排队。离开 QUEUED 时清掉，避免重排后用旧锚点被误判超时。
QUEUED_AT_METADATA_KEY = "queued_at"
# 进入 RUNNING 时要清掉的「当前等待」元数据。
# 注意 `resource_retry_count` 不在其中：它是「连续资源重排次数」的累计值，
# 必须跨尝试保留——否则任务每次启动都把它清回 0，`max_retries` 永远达不到，
# 资源不足时会无限重排。
RESOURCE_WAIT_METADATA_KEYS = (
    "resource_wait_reason",
    "resource_wait_code",
    "resource_wait_category",
    "resource_wait_scope",
    "resource_wait_dimension",
    "resource_retry_next_at",
)


def _retry_limits(task: "Task") -> tuple[int, int]:
    retry_count = task.retry_count if task.retry_count is not None else 0
    max_retries = (
        task.max_retries
        if task.max_retries is not None
        else DEFAULT_MAX_RETRIES
    )
    return retry_count, max_retries


def _set_queued_at(task: "Task", moment) -> None:
    """写入排队起点（naive UTC ISO 字符串，与 extra_data 里其它时间同口径）。"""
    extra_data = dict(task.extra_data or {})
    extra_data[QUEUED_AT_METADATA_KEY] = moment.isoformat()
    task.extra_data = extra_data


def _increment_resource_retry_count(task: "Task") -> int:
    """累加「资源不足重排」计数，返回新值。

    为什么不复用 ``retry_count``：``retry_count`` 是用户的 ``max_retries`` 额度，
    资源不足（GPU 被占、准入失败）导致的基础设施重排不该消耗它——否则排队失败
    三次后用户点「重试」会被直接拒绝。资源重排单独记在
    ``extra_data["resource_retry_count"]``（worker 侧已有该键）。
    """
    extra_data = dict(task.extra_data or {})
    count = int(extra_data.get("resource_retry_count") or 0) + 1
    extra_data["resource_retry_count"] = count
    task.extra_data = extra_data
    return count


def _clear_queued_at(task: "Task") -> None:
    """离开 QUEUED 时清掉排队起点；没有该键则完全不碰 extra_data。"""
    extra_data = task.extra_data
    if not isinstance(extra_data, dict) or QUEUED_AT_METADATA_KEY not in extra_data:
        return
    updated = dict(extra_data)
    updated.pop(QUEUED_AT_METADATA_KEY, None)
    task.extra_data = updated


def _set_cost_metadata(task: "Task") -> None:
    """终态落算力成本（docs/04 §5.3）。

    为什么放在状态机里而不是 worker 里
    ----------------------------------
    走终态的路径不止一条：worker 成功/失败、排队超时巡检（``queue_timeout``）、
    用户取消（``cancellation``）、远端结果补回、direct runner 兜底。每条路径
    各自写一遍成本，漏一条就等于给那条路径留了白嫖算力的口子。``transition()``
    是**所有**终态的必经之路，放在这里只需要写一次。

    为什么是纯内存
    --------------
    本模块是纯同步的、不持有 session（``docs/04 §9.1`` 要求状态迁移走状态机，
    但不是要求状态机自己提交）。这里只改 ``task.extra_data``，落库交给调用方
    已有的 commit，从而「状态变更 + 成本核销」天然在同一事务里。

    延迟 import：``app.services.project_quotas`` 会反过来 import ``app.models.tasks``
    的类型，模块级 import 会在应用启动早期形成环。这个函数每次状态迁移只调一次，
    函数内 import 的开销可以忽略。
    """
    from app.services.project_quotas import settle_task_cost_in_memory

    settle_task_cost_in_memory(task)


class TaskStateError(Exception):
    """任务状态转换错误"""

    def __init__(
        self,
        from_status: TaskStatus,
        to_status: TaskStatus,
        task_id: Optional[str] = None
    ):
        self.from_status = from_status
        self.to_status = to_status
        self.task_id = task_id
        message = f"Invalid transition: {from_status.value} -> {to_status.value}"
        if task_id:
            message = f"Task {task_id}: {message}"
        super().__init__(message)


class TaskStateMachine:
    """任务状态机

    负责管理任务状态转换，确保状态转换合法性，
    并在状态转换时执行相应的副作用操作。
    """

    # 状态转换规则表
    TRANSITIONS: Dict[TaskStatus, Set[TaskStatus]] = {
        TaskStatus.PENDING: {
            TaskStatus.QUEUED,  # 入队等待调度
            TaskStatus.RUNNING,  # 直连执行模式下立即调度
            TaskStatus.CANCELED,
            TaskStatus.FAILURE,  # 启动前校验或调度失败
            TaskStatus.REJECTED  # 配额/参数校验失败（docs/03 §3.4 CREATED -> REJECTED）
        },
        TaskStatus.QUEUED: {
            TaskStatus.RUNNING,  # 被调度执行
            TaskStatus.CANCELED,
            TaskStatus.FAILURE,  # 准入失败
            TaskStatus.TIMEOUT  # 排队超时
        },
        TaskStatus.RUNNING: {
            TaskStatus.SUCCESS,
            TaskStatus.FAILURE,
            TaskStatus.CANCELED,
            TaskStatus.TIMEOUT,  # 执行超时（执行器 timeout_sec 到期）
            TaskStatus.QUEUED,  # GPU 不足重新排队
            TaskStatus.PENDING  # 兼容旧路径的重排重试
        },
        TaskStatus.SUCCESS: set(),  # 终态，不可转换
        TaskStatus.FAILURE: {
            TaskStatus.PENDING,  # 重试
            TaskStatus.QUEUED  # 重试后直接入队
        },
        TaskStatus.TIMEOUT: {
            TaskStatus.PENDING,  # 重试
            TaskStatus.QUEUED  # 重试后直接入队
        },
        TaskStatus.CANCELED: {
            TaskStatus.PENDING,  # 重新提交
            TaskStatus.QUEUED,  # 重新提交并直接入队
            TaskStatus.SUCCESS,  # 远端结果补回时发现实际成功
            TaskStatus.FAILURE,  # 远端结果补回时发现实际失败
        },
        TaskStatus.REJECTED: set()  # 终态：不允许重试，见 can_retry 的说明
    }

    # 终态集合
    #
    # REJECTED 也在终态里：它一旦落库就再也不会自己动（docs/03 §3.4 只有
    # CREATED -> REJECTED 一条入边）。但它在 ``transition()`` 里**不触发**
    # 算力核销（见下面的 ``_SETTLED_STATUSES``），因为它压根没跑过。
    # 把「终态」与「要核销」分成两个集合，是为了不让「加一个终态」自动等于
    # 「多一条白嫖算力的口子」。
    TERMINAL_STATES: Set[TaskStatus] = {
        TaskStatus.SUCCESS,
        TaskStatus.FAILURE,
        TaskStatus.CANCELED,
        TaskStatus.TIMEOUT,
        TaskStatus.REJECTED
    }

    # 需要核销算力成本的终态（docs/03 §7.3、docs/04 §6.2）：
    # 失败与取消同样核销，REJECTED 不核销——它没有消费任何算力。
    _SETTLED_STATUSES: Set[TaskStatus] = {
        TaskStatus.SUCCESS,
        TaskStatus.FAILURE,
        TaskStatus.CANCELED,
        TaskStatus.TIMEOUT
    }

    # 未开始（尚未进入执行）的状态集合
    PENDING_STATES: Set[TaskStatus] = {
        TaskStatus.PENDING,
        TaskStatus.QUEUED
    }

    @classmethod
    def can_transition(
        cls,
        from_status: TaskStatus,
        to_status: TaskStatus
    ) -> bool:
        """检查状态转换是否合法

        Args:
            from_status: 当前状态
            to_status: 目标状态

        Returns:
            bool: 状态转换是否合法
        """
        if isinstance(from_status, str):
            from_status = TaskStatus(from_status)
        if isinstance(to_status, str):
            to_status = TaskStatus(to_status)

        return to_status in cls.TRANSITIONS.get(from_status, set())

    @classmethod
    def is_terminal(cls, status: TaskStatus) -> bool:
        """检查是否为终态

        Args:
            status: 任务状态

        Returns:
            bool: 是否为终态
        """
        if isinstance(status, str):
            status = TaskStatus(status)
        return status in cls.TERMINAL_STATES

    @classmethod
    def get_available_transitions(cls, status: TaskStatus) -> Set[TaskStatus]:
        """获取当前状态可转换的目标状态集合

        Args:
            status: 当前状态

        Returns:
            Set[TaskStatus]: 可转换的目标状态集合
        """
        if isinstance(status, str):
            status = TaskStatus(status)
        return cls.TRANSITIONS.get(status, set()).copy()

    @classmethod
    def transition(
        cls,
        task: "Task",
        to_status: TaskStatus,
        error_message: Optional[str] = None,
        progress: Optional[float] = None,
        progress_message: Optional[str] = None
    ) -> None:
        """执行状态转换

        执行状态转换并应用相应的副作用，包括：
        - RUNNING: 设置开始时间
        - QUEUED: 清理上一轮执行信息并重新排队（非首次入队时累加重试次数）
        - SUCCESS/FAILURE/CANCELED/TIMEOUT: 设置结束时间和执行时长
        - FAILURE/TIMEOUT: 设置错误信息
        - PENDING (从FAILURE/CANCELED/TIMEOUT): 清理并准备重试

        Args:
            task: 任务对象
            to_status: 目标状态
            error_message: 错误信息（FAILURE状态时使用）
            progress: 进度值（0-100）
            progress_message: 进度消息

        Raises:
            TaskStateError: 当状态转换不合法时抛出
        """
        if isinstance(to_status, str):
            to_status = TaskStatus(to_status)

        current_status = TaskStatus(task.status) if isinstance(task.status, str) else task.status

        if not cls.can_transition(current_status, to_status):
            raise TaskStateError(current_status, to_status, task.id)

        old_status = current_status
        task.status = to_status.value

        # 状态转换副作用
        now = utcnow()

        if to_status == TaskStatus.RUNNING:
            # 开始执行
            task.started_at = now
            task.progress = progress if progress is not None else 0.0
            task.progress_message = progress_message or "任务开始执行"
            extra_data = dict(task.extra_data or {})
            for key in RESOURCE_WAIT_METADATA_KEYS:
                extra_data.pop(key, None)
            task.extra_data = extra_data

        elif to_status == TaskStatus.SUCCESS:
            # 执行成功
            task.finished_at = now
            task.progress = 100.0
            task.progress_message = progress_message or "任务执行成功"
            cls._calculate_execution_time(task)

        elif to_status == TaskStatus.FAILURE:
            # 执行失败
            task.finished_at = now
            task.error_message = error_message
            task.progress_message = progress_message or "任务执行失败"
            cls._calculate_execution_time(task)

        elif to_status == TaskStatus.TIMEOUT:
            # 执行/排队超时（终态之一，可重试）
            task.finished_at = now
            task.error_message = error_message
            task.progress_message = progress_message or "任务执行超时"
            cls._calculate_execution_time(task)

        elif to_status == TaskStatus.CANCELED:
            # 取消任务
            task.finished_at = now
            task.progress_message = progress_message or "任务已取消"
            cls._calculate_execution_time(task)

        elif to_status == TaskStatus.REJECTED:
            # 准入被拒（配额不足 / 参数校验失败）
            #
            # 不写 started_at、不算执行时长：这个任务从未开始执行。写 finished_at
            # 是为了让「被拒时间」可排序、可统计——否则任务列表里它会永远挂在
            # created_at 那一列，看不出是被拒在什么时候。
            task.finished_at = now
            task.error_message = error_message
            task.progress = 0.0
            task.progress_message = progress_message or "任务被拒绝"

        elif to_status == TaskStatus.PENDING and old_status in {
            TaskStatus.FAILURE,
            TaskStatus.CANCELED,
            TaskStatus.TIMEOUT,
        }:
            # 重试/重新提交
            task.retry_count = (task.retry_count or 0) + 1
            task.error_message = None
            task.started_at = None
            task.finished_at = None
            task.execution_time_sec = None
            task.progress = 0.0
            task.progress_message = progress_message or "任务等待重新执行"

        elif to_status == TaskStatus.PENDING and old_status == TaskStatus.RUNNING:
            # 资源不足重新入队（旧路径，仍保留 PENDING 作为重排目标以兼容既有调用）
            # 这是基础设施重排，不占用户的 retry_count 额度
            _increment_resource_retry_count(task)
            task.progress_message = progress_message or "资源不足，重新入队等待"
            task.started_at = None

        elif to_status == TaskStatus.QUEUED:
            if old_status == TaskStatus.PENDING:
                # 首次入队：仍属「未开始」，不算一次重试
                task.progress = 0.0
                task.progress_message = progress_message or "任务已入队等待调度"
            elif old_status == TaskStatus.RUNNING:
                # RUNNING -> QUEUED：资源不足重新排队，属于基础设施重排，
                # 记到 resource_retry_count，保留用户的 retry_count 额度
                _increment_resource_retry_count(task)
                task.error_message = None
                task.started_at = None
                task.finished_at = None
                task.execution_time_sec = None
                task.progress = 0.0
                task.progress_message = progress_message or "资源不足，重新排队等待"
            else:
                # FAILURE/CANCELED/TIMEOUT -> QUEUED：用户主动重试重排，计一次重试
                task.retry_count = (task.retry_count or 0) + 1
                task.error_message = None
                task.started_at = None
                task.finished_at = None
                task.execution_time_sec = None
                task.progress = 0.0
                task.progress_message = progress_message or "资源不足，重新排队等待"
            # 记排队起点：排队超时巡检（app.services.queue_timeout）据此判定
            _set_queued_at(task, now)

        # 离开 QUEUED 时清掉排队锚点，否则重排任务会带着旧时间被立刻判超时
        if old_status == TaskStatus.QUEUED and to_status != TaskStatus.QUEUED:
            _clear_queued_at(task)

        # 终态核销算力成本（docs/04 §5.3）：SUCCESS/FAILURE/TIMEOUT/CANCELED 都在此
        # 覆盖——失败与取消同样核销，否则可以反复失败来白嫖算力。
        # 放在进度兜底之前：成本只依赖 started_at/finished_at/execution_time_sec，
        # 让它在最后一步之前完成，删掉这里就等于把所有终态路径的核销一起关掉。
        #
        # 用 _SETTLED_STATUSES 而不是 TERMINAL_STATES：REJECTED 是终态但没消费算力，
        # 核销它等于凭空扣用户额度（docs/03 §7.3「REJECTED 不核销」）。
        if to_status in cls._SETTLED_STATUSES:
            _set_cost_metadata(task)

        # 更新进度（如果提供）
        if progress is not None and to_status not in {TaskStatus.SUCCESS}:
            task.progress = min(max(progress, 0.0), 100.0)
        if progress_message is not None:
            task.progress_message = progress_message

        # 记录状态变更日志
        logger.info(
            f"Task {task.id} state transition: {old_status.value} -> {to_status.value}",
            extra={
                "task_id": task.id,
                "old_status": old_status.value,
                "new_status": to_status.value,
                "error_message": error_message,
                "progress": task.progress
            }
        )

    @classmethod
    def _calculate_execution_time(cls, task: "Task") -> None:
        """计算执行时长"""
        if task.started_at and task.finished_at:
            task.execution_time_sec = int(
                (task.finished_at - task.started_at).total_seconds()
            )

    @classmethod
    def can_retry(cls, task: "Task") -> bool:
        """检查任务是否可以重试

        Args:
            task: 任务对象

        Returns:
            bool: 是否可以重试
        """
        current_status = TaskStatus(task.status) if isinstance(task.status, str) else task.status

        # 失败、取消或超时状态可以重试
        #
        # REJECTED 刻意**不**可重试：它从未执行，没有「重试」可言；更关键的是
        # 重试路径（``api/v1/tasks.py::retry_task``）**不做配额准入**（配额只在
        # ``create_and_schedule_tool_task`` 里查）。若允许 REJECTED 重试，用户就能
        # 靠「提交被拒 → 点重试」绕过配额无限提交。正确做法是重新提交，
        # 走完整准入流程；被拒那一行留在库里作为审计证据。
        if current_status not in {
            TaskStatus.FAILURE,
            TaskStatus.CANCELED,
            TaskStatus.TIMEOUT,
        }:
            return False

        retry_count, max_retries = _retry_limits(task)

        # 检查重试次数
        if retry_count >= max_retries:
            return False

        return True

    @classmethod
    def can_cancel(cls, task: "Task") -> bool:
        """检查任务是否可以取消

        Args:
            task: 任务对象

        Returns:
            bool: 是否可以取消
        """
        current_status = TaskStatus(task.status) if isinstance(task.status, str) else task.status
        return cls.can_transition(current_status, TaskStatus.CANCELED)

    @classmethod
    def retry(cls, task: "Task") -> None:
        """重试任务

        Args:
            task: 任务对象

        Raises:
            TaskStateError: 当任务不可重试时抛出
            ValueError: 当任务达到最大重试次数时抛出
        """
        if not cls.can_retry(task):
            current_status = TaskStatus(task.status) if isinstance(task.status, str) else task.status
            retry_count, max_retries = _retry_limits(task)
            if retry_count >= max_retries:
                raise ValueError(
                    f"Task {task.id} has reached maximum retry count ({max_retries})"
                )
            raise TaskStateError(current_status, TaskStatus.PENDING, task.id)

        cls.transition(task, TaskStatus.PENDING, progress_message="任务重试")
        clear_task_execution_control(task)

    @classmethod
    def cancel(cls, task: "Task") -> None:
        """取消任务

        Args:
            task: 任务对象

        Raises:
            TaskStateError: 当任务不可取消时抛出
        """
        if not cls.can_cancel(task):
            current_status = TaskStatus(task.status) if isinstance(task.status, str) else task.status
            raise TaskStateError(current_status, TaskStatus.CANCELED, task.id)

        cls.transition(task, TaskStatus.CANCELED)

    @classmethod
    def start(
        cls,
        task: "Task",
        progress_message: Optional[str] = None,
        *,
        attempt_id: Optional[str] = None,
    ) -> None:
        """开始执行任务；同一 attempt 的重复投递按「续接」处理。

        Celery 开了 ``acks_late`` + ``reject_on_worker_lost``：worker 被
        OOM/驱逐后同一条消息会被重投。此时任务在库里已经是 RUNNING、消息
        携带的 attempt 也没变，若直接走转换表会被 ``RUNNING -> RUNNING``
        拒绝；异常发生在执行主体之前，任务就永远停在「运行中」，排队巡检
        （只捞 QUEUED）和记录对账（跳过任务仍 RUNNING 的行）都不会接手。

        因此这里做前置判断：

        - 已是 RUNNING 且 attempt 相同（或双方都没有 attempt，兼容旧任务）
          → 视为续接，不改状态直接返回，让执行主体继续跑；
        - 已是 RUNNING 但 attempt 不同（包括「任务有 attempt、消息没有」）
          → 这条消息属于过期 attempt，调用方本应在 ``_is_current_attempt``
          处丢弃；万一漏到这里就抛错，不能悄悄续接。``attempt_id is None``
          绝不能无条件放行：那等于「不带 attempt 的迟到消息可以续接任何
          RUNNING 任务」，并会在结尾无条件提交、覆盖新 attempt 的产物。

        注意：这里只做前置判断，不把 ``RUNNING -> RUNNING`` 加进
        ``TRANSITIONS``——那会让任何调用方都能绕过 attempt 校验原地重启。

        Args:
            task: 任务对象
            progress_message: 进度消息
            attempt_id: 当前消息携带的执行 attempt；None 表示旧调用方

        Raises:
            TaskStateError: 当任务无法开始执行、或 attempt 已过期时抛出
        """
        current_status = (
            TaskStatus(task.status) if isinstance(task.status, str) else task.status
        )
        if current_status == TaskStatus.RUNNING:
            current_attempt = get_execution_attempt_id(task)
            # 只有「双方都带 attempt 且相同」或「双方都没有 attempt（旧任务）」才算
            # 同一尝试。绝不短路 ``attempt_id is None``：任务已有 attempt 时，不带
            # attempt 的消息是过期消息，必须在这里失败（fail closed），否则它会
            # 原地续接被新 attempt 接管的 RUNNING 任务。
            attempt_matches = (
                attempt_id == current_attempt
                or (attempt_id is None and current_attempt is None)
            )
            if not attempt_matches:
                raise TaskStateError(
                    current_status,
                    TaskStatus.RUNNING,
                    task.id,
                )
            logger.debug(
                "Task %s redelivered for the same attempt %s; resuming without "
                "a RUNNING->RUNNING transition",
                getattr(task, "id", None),
                attempt_id or current_attempt or "<legacy>",
            )
            return
        cls.transition(task, TaskStatus.RUNNING, progress_message=progress_message)

    @classmethod
    def complete(
        cls,
        task: "Task",
        success: bool = True,
        error_message: Optional[str] = None,
        progress_message: Optional[str] = None
    ) -> None:
        """完成任务

        Args:
            task: 任务对象
            success: 是否成功
            error_message: 错误信息（失败时使用）
            progress_message: 进度消息

        Raises:
            TaskStateError: 当状态转换不合法时抛出
        """
        if success:
            cls.transition(task, TaskStatus.SUCCESS, progress_message=progress_message)
        else:
            cls.transition(
                task, TaskStatus.FAILURE,
                error_message=error_message,
                progress_message=progress_message
            )

    @classmethod
    def mark_timeout(
        cls,
        task: "Task",
        error_message: Optional[str] = None,
        progress_message: Optional[str] = None
    ) -> None:
        """标记任务超时

        执行器 timeout_sec 到期或排队超时时使用，落 TIMEOUT 终态（可重试）。

        Args:
            task: 任务对象
            error_message: 错误信息
            progress_message: 进度消息

        Raises:
            TaskStateError: 当当前状态不允许转换到 TIMEOUT 时抛出
        """
        cls.transition(
            task, TaskStatus.TIMEOUT,
            error_message=error_message,
            progress_message=progress_message or "任务执行超时"
        )

    @classmethod
    def reject(
        cls,
        task: "Task",
        error_message: Optional[str] = None,
        progress_message: Optional[str] = None
    ) -> None:
        """标记任务被拒（准入未通过）

        用于配额不足、参数校验失败等「任务已创建但从未入队」的场景
        （docs/03 §3.4 ``CREATED --> REJECTED``）。

        Args:
            task: 任务对象
            error_message: 拒绝原因
            progress_message: 进度消息

        Raises:
            TaskStateError: 当当前状态不允许转换到 REJECTED 时抛出
        """
        cls.transition(
            task, TaskStatus.REJECTED,
            error_message=error_message,
            progress_message=progress_message or "任务被拒绝"
        )

    @classmethod
    def enqueue(
        cls,
        task: "Task",
        progress_message: Optional[str] = None
    ) -> None:
        """把任务放入调度队列

        Args:
            task: 任务对象
            progress_message: 进度消息

        Raises:
            TaskStateError: 当当前状态不允许入队时抛出
        """
        cls.transition(
            task, TaskStatus.QUEUED,
            progress_message=progress_message or "任务已入队等待调度"
        )

    @classmethod
    def update_progress(
        cls,
        task: "Task",
        progress: float,
        message: Optional[str] = None
    ) -> None:
        """更新任务进度

        只有RUNNING状态的任务可以更新进度。

        Args:
            task: 任务对象
            progress: 进度值（0-100）
            message: 进度消息

        Raises:
            ValueError: 当任务不在RUNNING状态时抛出
        """
        current_status = TaskStatus(task.status) if isinstance(task.status, str) else task.status
        if current_status != TaskStatus.RUNNING:
            raise ValueError(
                f"Cannot update progress for task in {current_status.value} state"
            )

        task.progress = min(max(progress, 0.0), 100.0)
        if message:
            task.progress_message = message

        logger.debug(
            f"Task {task.id} progress updated: {progress:.1f}%",
            extra={"task_id": task.id, "progress": progress, "message": message}
        )
