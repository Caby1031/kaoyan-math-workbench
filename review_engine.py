"""错题间隔重复复习算法与掌握状态流转。

纯函数模块：不依赖数据库、文件系统与网络，所有“今日”均由调用方注入，
便于单元测试精确验证逾期、顺延与阶梯跃迁。
"""

from __future__ import annotations

from datetime import date, timedelta
from typing import Any, Dict, Optional, Union

# 阶梯间隔表：review_stage = 1..6 对应的复习间隔天数
REVIEW_INTERVALS = (1, 2, 4, 7, 15, 30)
MAX_STAGE = len(REVIEW_INTERVALS)

# 合法复习评分结果
VALID_RESULTS = ("again", "hard", "good", "easy")
RESULT_LABELS = {
    "again": "仍不会",
    "hard": "模糊",
    "good": "独立做出",
    "easy": "秒杀",
}

MASTERY_UNMASTERED = "unmastered"
MASTERY_REVIEWING = "reviewing"
MASTERY_MASTERED = "mastered"
MASTERY_STATUSES = (MASTERY_UNMASTERED, MASTERY_REVIEWING, MASTERY_MASTERED)
MASTERY_LABELS = {
    MASTERY_UNMASTERED: "未掌握",
    MASTERY_REVIEWING: "巩固中",
    MASTERY_MASTERED: "已掌握",
}

# 状态流转“门槛”常量
MASTERED_STAGE_THRESHOLD = 4
MASTERED_CONSECUTIVE_THRESHOLD = 3
MANUAL_MASTERED_INTERVAL_DAYS = 15

DateLike = Union[date, str, None]


def _as_date(value: DateLike) -> date:
    """把 date / ISO 字符串 / None 统一转换为 date 对象。"""
    if value is None:
        return date.today()
    if isinstance(value, date):
        return value
    if isinstance(value, str):
        try:
            return date.fromisoformat(value.strip()[:10])
        except ValueError as exc:
            raise ValueError("日期格式非法，应为 YYYY-MM-DD") from exc
    raise ValueError("日期类型非法，应为 date 或 YYYY-MM-DD 字符串")


def _normalize_stage(current_stage: Any) -> int:
    try:
        value = int(current_stage)
    except (TypeError, ValueError):
        value = 0
    return max(0, min(value, MAX_STAGE))


def _normalize_consecutive(consecutive_correct: Any) -> int:
    try:
        value = int(consecutive_correct)
    except (TypeError, ValueError):
        value = 0
    return max(0, value)


def compute_next_review(
    current_stage: int,
    consecutive_correct: int,
    result: str,
    review_date: DateLike = None,
) -> Dict[str, Any]:
    """根据本次复习评分计算新的阶梯、连续正确数、掌握状态与下次复习日期。"""
    if result not in VALID_RESULTS:
        raise ValueError(
            "非法的复习评分 result，仅支持 " + " / ".join(VALID_RESULTS)
        )

    stage = _normalize_stage(current_stage)
    consecutive = _normalize_consecutive(consecutive_correct)
    base_date = _as_date(review_date)

    if result == "again":
        new_stage = 0
        new_consecutive = 0
        new_status = MASTERY_UNMASTERED
        interval_days = 1
    elif result == "hard":
        new_stage = max(1, stage)
        new_consecutive = 0
        new_status = MASTERY_REVIEWING
        if new_stage <= 1:
            interval_days = 1
        else:
            interval_days = max(1, REVIEW_INTERVALS[new_stage - 1] // 2)
    elif result == "good":
        new_stage = min(stage + 1, MAX_STAGE)
        new_consecutive = consecutive + 1
        if new_stage >= MASTERED_STAGE_THRESHOLD or new_consecutive >= MASTERED_CONSECUTIVE_THRESHOLD:
            new_status = MASTERY_MASTERED
        else:
            new_status = MASTERY_REVIEWING
        interval_days = REVIEW_INTERVALS[new_stage - 1]
    else:  # easy
        new_stage = min(max(stage + 2, MASTERED_STAGE_THRESHOLD), MAX_STAGE)
        new_consecutive = consecutive + 1
        new_status = MASTERY_MASTERED
        interval_days = REVIEW_INTERVALS[new_stage - 1]

    return {
        "result": result,
        "result_label": RESULT_LABELS[result],
        "new_stage": new_stage,
        "new_consecutive": new_consecutive,
        "new_status": new_status,
        "interval_days": interval_days,
        "next_review_date": (base_date + timedelta(days=interval_days)).isoformat(),
    }


def preview_review_options(
    current_stage: int,
    consecutive_correct: int,
    review_date: DateLike = None,
) -> Dict[str, Dict[str, Any]]:
    """一次性返回 4 个评分按钮各自的间隔天数与下次复习日期，供界面直接展示。"""
    base_date = _as_date(review_date)
    return {
        result: compute_next_review(current_stage, consecutive_correct, result, base_date)
        for result in VALID_RESULTS
    }


def default_next_review_date(today: DateLike = None, review_immediately: bool = False) -> str:
    """新建错题的默认下次复习日期：立即复习为今日，否则为次日。"""
    base_date = _as_date(today)
    if review_immediately:
        return base_date.isoformat()
    return (base_date + timedelta(days=1)).isoformat()


def apply_manual_mastery(
    mastery_status: str,
    review_stage: Any = 0,
    consecutive_correct: Any = 0,
    next_review_date: Optional[str] = None,
    today: DateLike = None,
) -> Dict[str, Any]:
    """手动编辑错题时按目标掌握状态规范化阶梯、连续正确数与下次复习日期。

    返回的 next_review_date 为 None 表示调用方未显式指定日期且该状态无需改写日期。
    """
    if mastery_status not in MASTERY_STATUSES:
        raise ValueError("非法的掌握状态 mastery_status")

    base_date = _as_date(today)
    stage = _normalize_stage(review_stage)
    consecutive = _normalize_consecutive(consecutive_correct)
    explicit_date = bool(next_review_date)

    if mastery_status == MASTERY_UNMASTERED:
        stage = 0
        consecutive = 0
        if not explicit_date:
            next_review_date = base_date.isoformat()
    elif mastery_status == MASTERY_REVIEWING:
        stage = max(stage, 1)
    elif mastery_status == MASTERY_MASTERED:
        stage = max(stage, MASTERED_STAGE_THRESHOLD)
        if not explicit_date:
            next_review_date = (
                base_date + timedelta(days=MANUAL_MASTERED_INTERVAL_DAYS)
            ).isoformat()

    return {
        "mastery_status": mastery_status,
        "review_stage": stage,
        "consecutive_correct": consecutive,
        "next_review_date": next_review_date,
    }
