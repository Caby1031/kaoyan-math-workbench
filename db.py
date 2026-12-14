"""SQLite 数据层：连接与迁移、19 章考纲与演示种子数据、全部业务读写与聚合统计。

工程约束（Windows）：
- 所有数据库操作经由模块级 ``threading.RLock()`` 串行化，连接在 ``finally`` 中显式关闭，
  避免测试清理临时目录时触发 ``PermissionError [WinError 32]``。
- 全程参数化查询，绝不拼接 SQL 字符串。
- 所有依赖“今日日期”的函数均接受可选 ``today`` 参数，便于单元测试注入。
"""

from __future__ import annotations

import json
import os
import re
import shutil
import sqlite3
import threading
from contextlib import contextmanager
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

import review_engine
from review_engine import MASTERY_STATUSES, VALID_RESULTS

# ---------------------------------------------------------------------------
# 常量与枚举
# ---------------------------------------------------------------------------

SCHEMA_VERSION = "1"
V2_SCHEMA_VERSION = "2"
APP_VERSION = "1.0.0"
V2_VERSION = "2.0.0"

SUBJECTS = ("高等数学", "线性代数", "概率论与数理统计")
PLAN_SUBJECTS = SUBJECTS + ("综合",)
QUESTION_TYPES = ("选择题", "填空题", "解答题", "证明题")
ACTIVITY_TYPES = ("听课", "刷题", "错题复盘", "真题套卷", "背公式/笔记", "其他")
PLAN_CATEGORIES = ACTIVITY_TYPES
PLAN_STATUSES = ("todo", "done", "deferred")
EXAM_TYPES = ("math1", "math2", "math3")
EXAM_TYPE_LABELS = {"math1": "数学一", "math2": "数学二", "math3": "数学三"}
THEMES = ("light", "dark")

ERROR_TAGS = ["概念不清", "计算失误", "思路卡壳", "公式记错", "审题遗漏", "方法不熟", "时间不够"]

# 19 章考研数学考纲：(科目, 章节, 适用卷种)
SYLLABUS: Tuple[Tuple[str, str, Tuple[str, ...]], ...] = (
    ("高等数学", "函数、极限与连续", ("math1", "math2", "math3")),
    ("高等数学", "一元函数微分学", ("math1", "math2", "math3")),
    ("高等数学", "一元函数积分学", ("math1", "math2", "math3")),
    ("高等数学", "常微分方程", ("math1", "math2", "math3")),
    ("高等数学", "多元函数微分学", ("math1", "math2", "math3")),
    ("高等数学", "二重积分", ("math1", "math2", "math3")),
    ("高等数学", "无穷级数", ("math1", "math3")),
    ("高等数学", "向量代数、三重积分与曲线曲面积分", ("math1",)),
    ("线性代数", "行列式", ("math1", "math2", "math3")),
    ("线性代数", "矩阵及其运算", ("math1", "math2", "math3")),
    ("线性代数", "向量与线性方程组", ("math1", "math2", "math3")),
    ("线性代数", "特征值、特征向量与相似对角化", ("math1", "math2", "math3")),
    ("线性代数", "二次型", ("math1", "math2", "math3")),
    ("概率论与数理统计", "随机事件与概率", ("math1", "math3")),
    ("概率论与数理统计", "一维随机变量及其分布", ("math1", "math3")),
    ("概率论与数理统计", "多维随机变量及其分布", ("math1", "math3")),
    ("概率论与数理统计", "随机变量的数字特征", ("math1", "math3")),
    ("概率论与数理统计", "大数定律与中心极限定理", ("math1", "math3")),
    ("概率论与数理统计", "数理统计与参数估计", ("math1", "math3")),
)

CHAPTERS_BY_SUBJECT: Dict[str, List[str]] = {}
for _subject, _chapter, _scopes in SYLLABUS:
    CHAPTERS_BY_SUBJECT.setdefault(_subject, []).append(_chapter)

CHAPTER_SCOPES: Dict[str, Tuple[str, ...]] = {
    _chapter: _scopes for _subject, _chapter, _scopes in SYLLABUS
}

SETTINGS_DEFAULTS: Dict[str, str] = {
    "exam_type": "math1",
    "exam_date": "2026-12-20",
    "daily_target_minutes": "180",
    "daily_review_limit": "15",
    "theme": "light",
    "seed_status": "active",
}
SETTINGS_INT_KEYS = ("daily_target_minutes", "daily_review_limit")
SETTINGS_LIMITS = {
    "daily_target_minutes": (15, 720),
    "daily_review_limit": (1, 100),
}

MISTAKE_SORTS: Dict[str, str] = {
    "updated_desc": "updated_at DESC, id DESC",
    "due_asc": "next_review_date ASC, difficulty DESC, id DESC",
    "difficulty_desc": "difficulty DESC, updated_at DESC, id DESC",
    "review_count_asc": "review_count ASC, next_review_date ASC, id DESC",
    "created_desc": "created_at DESC, id DESC",
}
DEFAULT_MISTAKE_SORT = "updated_desc"
DEFAULT_PAGE_SIZE = 20
MAX_PAGE_SIZE = 100

TREND_RANGES = (7, 14, 30)
DEFAULT_TREND_RANGE = 7

UPLOAD_NAME_RE = re.compile(r"^[a-f0-9]{32}\.(png|jpg|webp)$")
UPLOAD_URL_RE = re.compile(r"^/uploads/[a-f0-9]{32}\.(png|jpg|webp)$")
DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")

REQUIRED_BACKUP_TABLES: Tuple[str, ...] = (
    "schema_meta",
    "app_settings",
    "mistakes",
    "mistake_reviews",
    "daily_plans",
    "study_logs",
    "syllabus_progress",
)
OPTIONAL_BACKUP_TABLES: Tuple[str, ...] = (
    "inbox_items",
    "ai_settings",
    "ai_usage_logs",
)
BACKUP_TABLES: Tuple[str, ...] = REQUIRED_BACKUP_TABLES + OPTIONAL_BACKUP_TABLES
# 恢复时的删除顺序：先子表后主表，避免外键约束报错
BACKUP_DELETE_ORDER: Tuple[str, ...] = (
    "ai_usage_logs",
    "inbox_items",
    "ai_settings",
    "mistake_reviews",
    "study_logs",
    "daily_plans",
    "mistakes",
    "syllabus_progress",
    "app_settings",
    "schema_meta",
)
# 恢复时的插入顺序：study_logs 必须先于 mistake_reviews（study_log_id 外键），
# inbox_items 必须先于 ai_usage_logs（inbox_item_id 外键），
# 同时兼容不含 study_log_id 或 V2 表的旧备份
BACKUP_INSERT_ORDER: Tuple[str, ...] = (
    "schema_meta",
    "app_settings",
    "syllabus_progress",
    "mistakes",
    "daily_plans",
    "study_logs",
    "mistake_reviews",
    "inbox_items",
    "ai_settings",
    "ai_usage_logs",
)
MAX_BACKUP_SNAPSHOTS = 10

# V2 收件箱与 AI 枚举 / 默认配置
INBOX_ORIGINS = ("desktop", "mobile")
INBOX_SOURCE_TYPES = ("paper", "screenshot", "handwritten", "draft", "other")
INBOX_SOURCE_TYPE_LABELS = {
    "paper": "纸质题",
    "screenshot": "电子截图",
    "handwritten": "手写题",
    "draft": "草稿",
    "other": "其他",
}
INBOX_IMAGE_ROLES = ("question", "attempt", "solution", "draft", "other")
INBOX_IMAGE_ROLE_LABELS = {
    "question": "题干图",
    "attempt": "我的作答/草稿",
    "solution": "参考答案图",
    "draft": "草稿纸",
    "other": "其他",
}
INBOX_STATUSES = ("pending", "processing", "ready", "failed", "imported")
INBOX_STATUS_LABELS = {
    "pending": "待整理",
    "processing": "AI 解析中",
    "ready": "草稿待确认",
    "failed": "解析失败",
    "imported": "已入错题本",
}
AI_USAGE_ACTIONS = ("test", "vision", "reasoning", "analyze")
AI_USAGE_STATUSES = ("success", "failed")
AI_SETTINGS_DEFAULTS: Dict[str, Any] = {
    "enabled": 0,
    "base_url": "",
    "vision_model": "",
    "reasoning_model": "",
    "use_reasoning_model": 0,
    "timeout_sec": 60,
    "max_retries": 1,
    "daily_call_limit": 50,
    "custom_prompt": "",
}

PLAN_TEMPLATES: List[Dict[str, Any]] = [
    {
        "id": "standard",
        "name": "基础强化标准日",
        "description": "听课 + 刷题 + 错题复盘的标准备考日",
        "items": [
            {"title": "高数基础网课：一元函数微分学", "subject": "高等数学", "category": "听课", "priority": 1, "planned_minutes": 60},
            {"title": "配套习题精练 30 题（微分学）", "subject": "高等数学", "category": "刷题", "priority": 1, "planned_minutes": 90},
            {"title": "昨日错题复盘并录入错题本", "subject": "综合", "category": "错题复盘", "priority": 2, "planned_minutes": 40},
            {"title": "线代核心结论与公式背诵", "subject": "线性代数", "category": "背公式/笔记", "priority": 3, "planned_minutes": 20},
        ],
    },
    {
        "id": "mock",
        "name": "真题模考复盘日",
        "description": "限时套卷 + 逐题复盘 + 错题归档",
        "items": [
            {"title": "限时 3 小时完成整套真题模考", "subject": "综合", "category": "真题套卷", "priority": 1, "planned_minutes": 180},
            {"title": "逐题对答案并标注错因", "subject": "综合", "category": "错题复盘", "priority": 1, "planned_minutes": 60},
            {"title": "错题录入错题本并安排复习", "subject": "综合", "category": "错题复盘", "priority": 2, "planned_minutes": 30},
        ],
    },
    {
        "id": "review",
        "name": "错题清零日",
        "description": "集中清空到期错题与标星重点题",
        "items": [
            {"title": "清空今日到期待复习错题", "subject": "综合", "category": "错题复盘", "priority": 1, "planned_minutes": 90},
            {"title": "重点标星错题二次过关", "subject": "综合", "category": "错题复盘", "priority": 2, "planned_minutes": 45},
            {"title": "薄弱章节专项补练 15 题", "subject": "高等数学", "category": "刷题", "priority": 2, "planned_minutes": 60},
        ],
    },
]
PLAN_TEMPLATE_IDS = tuple(item["id"] for item in PLAN_TEMPLATES)
PLAN_TEMPLATES_BY_ID = {item["id"]: item for item in PLAN_TEMPLATES}


class ValidationError(ValueError):
    """请求参数非法，HTTP 层映射为 400 INVALID_INPUT。"""


class NotFoundError(LookupError):
    """目标资源不存在，HTTP 层映射为 404 NOT_FOUND。"""


class ConflictError(RuntimeError):
    """资源当前处于并发冲突状态，HTTP 层映射为 409 CONFLICT。"""


# ---------------------------------------------------------------------------
# 连接与通用工具
# ---------------------------------------------------------------------------

_LOCK = threading.RLock()


def _as_date(value: Any) -> date:
    """把 date / ISO 字符串 / None 统一转换为 date 对象。"""
    if value is None:
        return date.today()
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    if isinstance(value, str):
        text = value.strip()[:10]
        if not DATE_RE.match(text):
            raise ValidationError("日期格式非法，应为 YYYY-MM-DD")
        try:
            return date.fromisoformat(text)
        except ValueError as exc:
            raise ValidationError("日期不存在，请检查后重新输入") from exc
    raise ValidationError("日期类型非法，应为 YYYY-MM-DD 字符串")


def _date_str(value: Any) -> str:
    return _as_date(value).isoformat()


def _required_date(value: Any, field_label: str) -> str:
    """必填日期：缺失时直接报错，绝不静默回退为今天。"""
    if value is None or (isinstance(value, str) and not value.strip()):
        raise ValidationError(f"{field_label}不能为空")
    return _date_str(value)


def now_str(when: Optional[datetime] = None) -> str:
    """本地时间字符串 YYYY-MM-DD HH:MM:SS。"""
    moment = when or datetime.now()
    return moment.strftime("%Y-%m-%d %H:%M:%S")


def today_str(today: Any = None) -> str:
    return _as_date(today).isoformat()


@contextmanager
def connect(db_path: Any):
    """打开一个受锁保护、必定关闭的 SQLite 连接。"""
    path = Path(db_path)
    if path.parent and not path.parent.exists():
        path.parent.mkdir(parents=True, exist_ok=True)
    with _LOCK:
        con = sqlite3.connect(str(path))
        con.row_factory = sqlite3.Row
        try:
            con.execute("PRAGMA foreign_keys=ON")
            yield con
        finally:
            con.close()


def _json_dumps(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False)


def _json_loads(text: Any, fallback: Any) -> Any:
    if text is None:
        return fallback
    if isinstance(text, (list, dict)):
        return text
    try:
        parsed = json.loads(text)
    except (TypeError, ValueError):
        return fallback
    return parsed if parsed is not None else fallback


def _to_int(value: Any, default: int = 0) -> int:
    if value is None or isinstance(value, bool):
        return int(value) if isinstance(value, bool) else default
    try:
        return int(value)
    except (TypeError, ValueError):
        raise ValidationError("数值参数非法，应为整数")


def _to_bool_flag(value: Any) -> int:
    if value is None:
        return 0
    if isinstance(value, bool):
        return 1 if value else 0
    if isinstance(value, (int, float)):
        return 1 if value else 0
    text = str(value).strip().lower()
    if text in ("1", "true", "yes", "y", "on"):
        return 1
    if text in ("0", "false", "no", "n", "off", ""):
        return 0
    raise ValidationError("布尔参数非法，仅支持 true / false")


def _clean_text(value: Any, field_label: str, max_len: int, required: bool = False, default: str = "") -> str:
    if value is None:
        text = ""
    elif isinstance(value, str):
        text = value.strip()
    else:
        raise ValidationError(f"{field_label}应为文本")
    if required and not text:
        raise ValidationError(f"{field_label}不能为空")
    if len(text) > max_len:
        raise ValidationError(f"{field_label}过长，最多 {max_len} 字")
    return text or default


def _clean_choice(value: Any, allowed: Sequence[str], field_label: str, default: Optional[str] = None) -> str:
    if value is None or (isinstance(value, str) and not value.strip()):
        if default is not None:
            return default
        raise ValidationError(f"{field_label}不能为空")
    text = str(value).strip()
    if text not in allowed:
        raise ValidationError(f"{field_label}非法，仅支持：" + "、".join(allowed))
    return text


def _clean_int(value: Any, field_label: str, minimum: int, maximum: int, default: Optional[int] = None) -> int:
    if value is None or (isinstance(value, str) and not value.strip()):
        if default is not None:
            return default
        raise ValidationError(f"{field_label}不能为空")
    try:
        number = int(value)
    except (TypeError, ValueError) as exc:
        raise ValidationError(f"{field_label}应为整数") from exc
    if number < minimum or number > maximum:
        raise ValidationError(f"{field_label}应在 {minimum}~{maximum} 之间")
    return number


def _clean_tags(value: Any) -> List[str]:
    if value is None:
        return []
    if isinstance(value, str):
        try:
            parsed = json.loads(value)
        except ValueError:
            parsed = [part.strip() for part in re.split(r"[,，;；]", value) if part.strip()]
    else:
        parsed = value
    if not isinstance(parsed, list):
        raise ValidationError("错因标签应为数组")
    tags: List[str] = []
    for item in parsed:
        if not isinstance(item, str):
            raise ValidationError("错因标签应为字符串数组")
        tag = item.strip()
        if not tag:
            continue
        if len(tag) > 20:
            raise ValidationError("单个错因标签最多 20 字")
        if tag not in tags:
            tags.append(tag)
        if len(tags) > 20:
            raise ValidationError("错因标签最多 20 个")
    return tags


def _clean_images(value: Any) -> List[Dict[str, str]]:
    if value is None:
        return []
    if isinstance(value, str):
        try:
            parsed = json.loads(value)
        except ValueError as exc:
            raise ValidationError("图片附件格式非法") from exc
    else:
        parsed = value
    if not isinstance(parsed, list):
        raise ValidationError("图片附件应为数组")
    images: List[Dict[str, str]] = []
    for item in parsed:
        if not isinstance(item, dict):
            raise ValidationError("图片附件项应为对象")
        url = str(item.get("url") or "").strip()
        if not url:
            continue
        if not UPLOAD_URL_RE.match(url):
            raise ValidationError("图片地址非法，仅支持本系统上传的 /uploads/ 图片")
        caption = str(item.get("caption") or "").strip()
        if len(caption) > 120:
            raise ValidationError("图注最多 120 字")
        images.append({"url": url, "caption": caption})
        if len(images) > 9:
            raise ValidationError("单题最多上传 9 张图片")
    return images


# ---------------------------------------------------------------------------
# 建表与迁移
# ---------------------------------------------------------------------------

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS schema_meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS app_settings (
    key        TEXT PRIMARY KEY,
    value      TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS mistakes (
    id                 INTEGER PRIMARY KEY AUTOINCREMENT,
    title              TEXT NOT NULL,
    subject            TEXT NOT NULL,
    chapter            TEXT NOT NULL,
    question_type      TEXT NOT NULL DEFAULT '解答题',
    source             TEXT NOT NULL DEFAULT '',
    difficulty         INTEGER NOT NULL DEFAULT 3 CHECK(difficulty BETWEEN 1 AND 5),
    stem               TEXT NOT NULL,
    wrong_attempt      TEXT NOT NULL DEFAULT '',
    solution           TEXT NOT NULL DEFAULT '',
    key_takeaway       TEXT NOT NULL DEFAULT '',
    error_tags         TEXT NOT NULL DEFAULT '[]',
    images             TEXT NOT NULL DEFAULT '[]',
    mastery_status     TEXT NOT NULL DEFAULT 'unmastered',
    review_stage       INTEGER NOT NULL DEFAULT 0,
    review_count       INTEGER NOT NULL DEFAULT 0,
    consecutive_correct INTEGER NOT NULL DEFAULT 0,
    last_reviewed_at   TEXT,
    next_review_date   TEXT NOT NULL,
    is_starred         INTEGER NOT NULL DEFAULT 0,
    is_demo            INTEGER NOT NULL DEFAULT 0,
    created_at         TEXT NOT NULL,
    updated_at         TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_mistakes_subject_chapter ON mistakes(subject, chapter);
CREATE INDEX IF NOT EXISTS idx_mistakes_status_next_review ON mistakes(mastery_status, next_review_date);
CREATE INDEX IF NOT EXISTS idx_mistakes_updated_at ON mistakes(updated_at DESC);

CREATE TABLE IF NOT EXISTS mistake_reviews (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    mistake_id     INTEGER NOT NULL REFERENCES mistakes(id) ON DELETE CASCADE,
    result         TEXT NOT NULL,
    prev_status    TEXT NOT NULL,
    new_status     TEXT NOT NULL,
    prev_stage     INTEGER NOT NULL,
    new_stage      INTEGER NOT NULL,
    spent_minutes  INTEGER NOT NULL DEFAULT 0 CHECK(spent_minutes >= 0),
    note           TEXT NOT NULL DEFAULT '',
    reviewed_at    TEXT NOT NULL,
    study_log_id   INTEGER REFERENCES study_logs(id) ON DELETE SET NULL
);

CREATE INDEX IF NOT EXISTS idx_mistake_reviews_mistake_id ON mistake_reviews(mistake_id, reviewed_at DESC);
CREATE INDEX IF NOT EXISTS idx_mistake_reviews_reviewed_at ON mistake_reviews(reviewed_at DESC);

CREATE TABLE IF NOT EXISTS daily_plans (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    plan_date       TEXT NOT NULL,
    title           TEXT NOT NULL,
    subject         TEXT NOT NULL DEFAULT '综合',
    category        TEXT NOT NULL DEFAULT '刷题',
    priority        INTEGER NOT NULL DEFAULT 2 CHECK(priority BETWEEN 1 AND 3),
    planned_minutes INTEGER NOT NULL DEFAULT 45 CHECK(planned_minutes >= 0),
    actual_minutes  INTEGER NOT NULL DEFAULT 0 CHECK(actual_minutes >= 0),
    status          TEXT NOT NULL DEFAULT 'todo',
    note            TEXT NOT NULL DEFAULT '',
    sort_order      INTEGER NOT NULL DEFAULT 0,
    is_demo         INTEGER NOT NULL DEFAULT 0,
    completed_at    TEXT,
    created_at      TEXT NOT NULL,
    updated_at      TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_daily_plans_date_status ON daily_plans(plan_date, status, priority, sort_order);

CREATE TABLE IF NOT EXISTS study_logs (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    study_date       TEXT NOT NULL,
    subject          TEXT NOT NULL,
    chapter          TEXT NOT NULL DEFAULT '',
    activity_type    TEXT NOT NULL DEFAULT '刷题',
    duration_minutes INTEGER NOT NULL CHECK(duration_minutes > 0 AND duration_minutes <= 1440),
    problem_count    INTEGER NOT NULL DEFAULT 0 CHECK(problem_count >= 0),
    efficiency       INTEGER NOT NULL DEFAULT 4 CHECK(efficiency BETWEEN 1 AND 5),
    summary          TEXT NOT NULL DEFAULT '',
    plan_id          INTEGER REFERENCES daily_plans(id) ON DELETE SET NULL,
    is_demo          INTEGER NOT NULL DEFAULT 0,
    created_at       TEXT NOT NULL,
    updated_at       TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_study_logs_date ON study_logs(study_date DESC);
CREATE INDEX IF NOT EXISTS idx_study_logs_subject ON study_logs(subject);

CREATE TABLE IF NOT EXISTS syllabus_progress (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    subject         TEXT NOT NULL,
    chapter         TEXT NOT NULL,
    exam_scopes     TEXT NOT NULL,
    sort_order      INTEGER NOT NULL DEFAULT 0,
    round1_status   TEXT NOT NULL DEFAULT 'not_started',
    round2_status   TEXT NOT NULL DEFAULT 'not_started',
    round3_status   TEXT NOT NULL DEFAULT 'not_started',
    mastery_percent INTEGER NOT NULL DEFAULT 0 CHECK(mastery_percent BETWEEN 0 AND 100),
    note            TEXT NOT NULL DEFAULT '',
    updated_at      TEXT NOT NULL,
    UNIQUE(subject, chapter)
);

CREATE TABLE IF NOT EXISTS inbox_items (
    id                   INTEGER PRIMARY KEY AUTOINCREMENT,
    batch_id             TEXT NOT NULL DEFAULT '',
    origin               TEXT NOT NULL DEFAULT 'desktop',
    origin_device_id     TEXT NOT NULL DEFAULT '',
    origin_device_name   TEXT NOT NULL DEFAULT '',
    source_type          TEXT NOT NULL DEFAULT 'paper',
    title                TEXT NOT NULL DEFAULT '',
    subject_hint         TEXT NOT NULL DEFAULT '',
    note                 TEXT NOT NULL DEFAULT '',
    raw_text             TEXT NOT NULL DEFAULT '',
    images               TEXT NOT NULL DEFAULT '[]',
    status               TEXT NOT NULL DEFAULT 'pending',
    ai_draft             TEXT,
    ai_error             TEXT NOT NULL DEFAULT '',
    ai_model_used        TEXT NOT NULL DEFAULT '',
    ai_attempts          INTEGER NOT NULL DEFAULT 0,
    ai_updated_at        TEXT,
    imported_mistake_ids TEXT NOT NULL DEFAULT '[]',
    created_at           TEXT NOT NULL,
    updated_at           TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_inbox_status_updated ON inbox_items(status, updated_at DESC);
CREATE INDEX IF NOT EXISTS idx_inbox_device_created ON inbox_items(origin_device_id, created_at DESC);

CREATE TABLE IF NOT EXISTS ai_settings (
    id                  INTEGER PRIMARY KEY CHECK(id = 1),
    enabled             INTEGER NOT NULL DEFAULT 0,
    base_url            TEXT NOT NULL DEFAULT '',
    vision_model        TEXT NOT NULL DEFAULT '',
    reasoning_model     TEXT NOT NULL DEFAULT '',
    use_reasoning_model INTEGER NOT NULL DEFAULT 0,
    timeout_sec         INTEGER NOT NULL DEFAULT 60 CHECK(timeout_sec BETWEEN 5 AND 300),
    max_retries         INTEGER NOT NULL DEFAULT 1 CHECK(max_retries BETWEEN 0 AND 3),
    daily_call_limit    INTEGER NOT NULL DEFAULT 50 CHECK(daily_call_limit BETWEEN 0 AND 5000),
    custom_prompt       TEXT NOT NULL DEFAULT '',
    updated_at          TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS ai_usage_logs (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    action            TEXT NOT NULL,
    inbox_item_id     INTEGER REFERENCES inbox_items(id) ON DELETE SET NULL,
    model             TEXT NOT NULL DEFAULT '',
    status            TEXT NOT NULL,
    latency_ms        INTEGER NOT NULL DEFAULT 0 CHECK(latency_ms >= 0),
    prompt_tokens     INTEGER NOT NULL DEFAULT 0 CHECK(prompt_tokens >= 0),
    completion_tokens INTEGER NOT NULL DEFAULT 0 CHECK(completion_tokens >= 0),
    total_tokens      INTEGER NOT NULL DEFAULT 0 CHECK(total_tokens >= 0),
    error_code        TEXT NOT NULL DEFAULT '',
    error_message     TEXT NOT NULL DEFAULT '',
    created_at        TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_ai_usage_created ON ai_usage_logs(created_at DESC);
"""


def _ensure_settings(con: sqlite3.Connection, stamp: str) -> None:
    for key, value in SETTINGS_DEFAULTS.items():
        con.execute(
            "INSERT INTO app_settings(key, value, updated_at) SELECT ?, ?, ? "
            "WHERE NOT EXISTS (SELECT 1 FROM app_settings WHERE key = ?)",
            (key, value, stamp, key),
        )


def _ensure_syllabus(con: sqlite3.Connection, stamp: str) -> None:
    for order, (subject, chapter, scopes) in enumerate(SYLLABUS, start=1):
        con.execute(
            "INSERT OR IGNORE INTO syllabus_progress"
            "(subject, chapter, exam_scopes, sort_order, updated_at) VALUES (?, ?, ?, ?, ?)",
            (subject, chapter, _json_dumps(list(scopes)), order, stamp),
        )


def _ensure_ai_settings(con: sqlite3.Connection, stamp: str) -> None:
    con.execute(
        "INSERT OR IGNORE INTO ai_settings"
        "(id, enabled, base_url, vision_model, reasoning_model, use_reasoning_model,"
        " timeout_sec, max_retries, daily_call_limit, custom_prompt, updated_at)"
        " VALUES (1, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            AI_SETTINGS_DEFAULTS["enabled"],
            AI_SETTINGS_DEFAULTS["base_url"],
            AI_SETTINGS_DEFAULTS["vision_model"],
            AI_SETTINGS_DEFAULTS["reasoning_model"],
            AI_SETTINGS_DEFAULTS["use_reasoning_model"],
            AI_SETTINGS_DEFAULTS["timeout_sec"],
            AI_SETTINGS_DEFAULTS["max_retries"],
            AI_SETTINGS_DEFAULTS["daily_call_limit"],
            AI_SETTINGS_DEFAULTS["custom_prompt"],
            stamp,
        ),
    )


def _migrate_review_study_log(con: sqlite3.Connection) -> bool:
    """旧库自动迁移：为 mistake_reviews 补 study_log_id 外键列。返回是否 newly added。"""
    columns = [row["name"] for row in con.execute("PRAGMA table_info(mistake_reviews)").fetchall()]
    if "study_log_id" in columns:
        return False
    con.execute(
        "ALTER TABLE mistake_reviews ADD COLUMN study_log_id INTEGER"
        " REFERENCES study_logs(id) ON DELETE SET NULL"
    )
    _backfill_review_study_log(con)
    return True


def _backfill_review_study_log(con: sqlite3.Connection) -> int:
    """为旧库复习记录回填 study_log_id。

    仅当存在「同一秒 + 科目 + 章节 + 分钟 + 错题复盘类型 + 摘要」均吻合且未被其它复习
    占用的唯一学习记录时才绑定，避免把用户手动记录误绑到复习上。
    """
    rows = con.execute(
        "SELECT r.id AS rid, r.reviewed_at AS at, r.spent_minutes AS mins, r.note AS note,"
        " m.subject AS subject, m.chapter AS chapter, m.title AS title"
        " FROM mistake_reviews r JOIN mistakes m ON m.id = r.mistake_id"
        " WHERE r.study_log_id IS NULL AND r.spent_minutes > 0"
    ).fetchall()
    bound = 0
    for row in rows:
        summary = row["note"] or f"复习错题：{row['title']}"
        candidates = con.execute(
            "SELECT id FROM study_logs WHERE created_at = ? AND subject = ? AND chapter = ?"
            " AND duration_minutes = ? AND activity_type = '错题复盘' AND summary = ?"
            " AND id NOT IN (SELECT study_log_id FROM mistake_reviews WHERE study_log_id IS NOT NULL)",
            (row["at"], row["subject"], row["chapter"], row["mins"], summary),
        ).fetchall()
        if len(candidates) == 1:
            con.execute(
                "UPDATE mistake_reviews SET study_log_id = ? WHERE id = ?",
                (candidates[0]["id"], row["rid"]),
            )
            bound += 1
    return bound


def _recover_interrupted_processing(con: sqlite3.Connection, stamp: str) -> int:
    """服务启动初始化时，将上次异常中断遗留的 processing 条目恢复为可重试的 failed 状态。"""
    cur = con.execute(
        "UPDATE inbox_items SET status = 'failed',"
        " ai_error = CASE WHEN TRIM(COALESCE(ai_error, '')) = '' THEN ? ELSE ai_error END,"
        " updated_at = ?"
        " WHERE status = 'processing'",
        ("上次 AI 解析因服务重启中断，请重新发起解析", stamp),
    )
    return int(cur.rowcount or 0)


def init_db(db_path: Any, today: Any = None) -> Dict[str, Any]:
    """建库、迁移并幂等预置考纲与演示数据。返回初始化摘要。"""
    base_date = _as_date(today)
    stamp = now_str()
    path = Path(db_path)
    with connect(path) as con:
        con.executescript(SCHEMA_SQL)
        con.execute("PRAGMA journal_mode=WAL")
        _migrate_review_study_log(con)
        row = con.execute("SELECT value FROM schema_meta WHERE key = 'schema_version'").fetchone()
        if row is None:
            con.execute(
                "INSERT INTO schema_meta(key, value) VALUES ('schema_version', ?)",
                (SCHEMA_VERSION,),
            )
        elif row["value"] != SCHEMA_VERSION:
            raise ValidationError(
                f"数据库结构版本不兼容（当前 {row['value']}，程序需要 {SCHEMA_VERSION}）"
            )
        _ensure_settings(con, stamp)
        _ensure_syllabus(con, stamp)
        _ensure_ai_settings(con, stamp)
        con.execute(
            "INSERT OR REPLACE INTO schema_meta(key, value) VALUES ('v2_schema_version', ?)",
            (V2_SCHEMA_VERSION,),
        )
        recovered_processing = _recover_interrupted_processing(con, stamp)

        settings = _read_settings(con)
        seeded = False
        if settings.get("seed_status") != "cleared":
            counts = {
                "mistakes": con.execute("SELECT COUNT(*) AS n FROM mistakes").fetchone()["n"],
                "daily_plans": con.execute("SELECT COUNT(*) AS n FROM daily_plans").fetchone()["n"],
                "study_logs": con.execute("SELECT COUNT(*) AS n FROM study_logs").fetchone()["n"],
            }
            if not any(counts.values()):
                _seed_demo_data(con, base_date, stamp)
                seeded = True
        con.commit()
    return {
        "db_path": str(path),
        "seeded": seeded,
        "schema_version": SCHEMA_VERSION,
        "recovered_processing": recovered_processing,
    }


# ---------------------------------------------------------------------------
# 演示种子数据
# ---------------------------------------------------------------------------

def _seed_demo_data(con: sqlite3.Connection, base_date: date, stamp: str) -> None:
    """写入 4 道演示错题、3 条今日计划与 3 条近三天学习记录（均标记 is_demo=1）。"""
    day = base_date.isoformat()
    yesterday = (base_date - timedelta(days=1)).isoformat()
    before = (base_date - timedelta(days=2)).isoformat()

    mistakes = [
        {
            "title": "变限积分 0/0 型极限：洛必达 + 等价无穷小",
            "subject": "高等数学",
            "chapter": "函数、极限与连续",
            "question_type": "解答题",
            "source": "2023数一真题 第15题",
            "difficulty": 4,
            "stem": "求极限 $$\\lim_{x \\to 0} \\frac{\\int_0^{x} \\left(e^{t^2} - 1\\right) dt}{x^3}$$",
            "wrong_attempt": "看到 $\\frac{0}{0}$ 直接洛必达一次得到 $\\frac{e^{x^2} - 1}{3x^2}$，"
                             "随后把 $e^{x^2} - 1$ 误当成 $e^{x^2}$，算出极限为 $\\infty$。",
            "solution": "分子是变限积分，对上限求导得 $\\frac{d}{dx}\\int_0^{x}(e^{t^2}-1)dt = e^{x^2}-1$；"
                        "分母求导得 $3x^2$。于是\n"
                        "$$\\lim_{x \\to 0} \\frac{e^{x^2}-1}{3x^2} = \\lim_{x \\to 0} \\frac{x^2}{3x^2} = \\frac{1}{3}$$\n"
                        "其中用到了 $x \\to 0$ 时的等价无穷小 $e^{u}-1 \\sim u$（此处 $u = x^2$）。",
            "key_takeaway": "含变限积分的 $\\frac{0}{0}$ 型极限先对积分上限求导；"
                            "牢记 $e^{u}-1 \\sim u$，切不可漏掉那个 “$-1$”。",
            "error_tags": ["概念不清", "计算失误"],
            "mastery_status": "unmastered",
            "review_stage": 0,
            "review_count": 1,
            "consecutive_correct": 0,
            "last_reviewed_at": f"{before} 20:15:00",
            "next_review_date": (base_date - timedelta(days=1)).isoformat(),
            "is_starred": 1,
        },
        {
            "title": "二阶常系数非齐次方程特解设法：λ 为单根须乘 x",
            "subject": "高等数学",
            "chapter": "常微分方程",
            "question_type": "解答题",
            "source": "660题 第88题",
            "difficulty": 4,
            "stem": "求微分方程 $y'' - 3y' + 2y = 2e^{x}$ 的通解。",
            "wrong_attempt": "直接设特解 $y^{*} = Ae^{x}$，代入后左边恒等于 0，"
                             "误以为题目条件矛盾、无解。",
            "solution": "特征方程 $r^2 - 3r + 2 = 0$ 得 $r_1 = 1, r_2 = 2$，"
                        "齐次通解为 $Y = C_1 e^{x} + C_2 e^{2x}$。\n"
                        "右端 $f(x) = 2e^{x}$ 中 $\\lambda = 1$ 恰为特征方程的单根（$k = 1$），"
                        "故特解须设为 $y^{*} = Axe^{x}$。代入得\n"
                        "$$y^{*}{}'' - 3y^{*}{}' + 2y^{*} = -Ae^{x} = 2e^{x} \\Rightarrow A = -2$$\n"
                        "所以通解为 $y = C_1 e^{x} + C_2 e^{2x} - 2xe^{x}$。",
            "key_takeaway": "$f(x) = P_m(x)e^{\\lambda x}$ 且 $\\lambda$ 是特征方程的 $k$ 重根时，"
                            "特解必须设为 $x^{k}Q_m(x)e^{\\lambda x}$，漏乘 $x^{k}$ 是最常见失分点。",
            "error_tags": ["公式记错", "思路卡壳"],
            "mastery_status": "reviewing",
            "review_stage": 1,
            "review_count": 1,
            "consecutive_correct": 0,
            "last_reviewed_at": f"{yesterday} 21:00:00",
            "next_review_date": day,
            "is_starred": 0,
        },
        {
            "title": "实对称矩阵重特征值：先施密特正交化再单位化",
            "subject": "线性代数",
            "chapter": "特征值、特征向量与相似对角化",
            "question_type": "解答题",
            "source": "2021数一真题 第21题",
            "difficulty": 5,
            "stem": "设实对称矩阵 $A = \\begin{pmatrix} 1 & 1 & 1 \\\\ 1 & 1 & 1 \\\\ 1 & 1 & 1 \\end{pmatrix}$，"
                    "求正交矩阵 $Q$，使 $Q^{-1}AQ$ 为对角矩阵。",
            "wrong_attempt": "求出 $\\lambda = 0$ 的两个特征向量 $\\xi_1 = (1,-1,0)^T$、$\\xi_2 = (1,0,-1)^T$ 后"
                             "直接单位化拼成 $Q$，忽略二者并不正交，结果 $Q^TAQ$ 不是对角阵。",
            "solution": "特征值为 $\\lambda_1 = \\lambda_2 = 0$（二重）与 $\\lambda_3 = 3$。\n"
                        "$\\lambda = 0$ 的基础解系为 $\\xi_1 = (1,-1,0)^T$、$\\xi_2 = (1,0,-1)^T$，需施密特正交化：\n"
                        "$$\\eta_1 = \\xi_1,\\quad \\eta_2 = \\xi_2 - \\frac{(\\xi_2, \\eta_1)}{(\\eta_1, \\eta_1)}\\eta_1 = \\left(\\frac{1}{2}, \\frac{1}{2}, -1\\right)^T$$\n"
                        "$\\lambda = 3$ 对应 $\\xi_3 = (1,1,1)^T$，与 $\\eta_1, \\eta_2$ 自动正交。单位化后\n"
                        "$$Q = \\begin{pmatrix} \\frac{1}{\\sqrt{2}} & \\frac{1}{\\sqrt{6}} & \\frac{1}{\\sqrt{3}} \\\\ "
                        "-\\frac{1}{\\sqrt{2}} & \\frac{1}{\\sqrt{6}} & \\frac{1}{\\sqrt{3}} \\\\ "
                        "0 & -\\frac{2}{\\sqrt{6}} & \\frac{1}{\\sqrt{3}} \\end{pmatrix},\\quad "
                        "Q^{-1}AQ = \\begin{pmatrix} 0 & 0 & 0 \\\\ 0 & 0 & 0 \\\\ 0 & 0 & 3 \\end{pmatrix}$$",
            "key_takeaway": "实对称矩阵不同特征值的特征向量必正交，但同一重特征值内部未必正交，"
                            "必须先施密特正交化、再统一单位化，顺序不能颠倒。",
            "error_tags": ["概念不清", "方法不熟"],
            "mastery_status": "reviewing",
            "review_stage": 2,
            "review_count": 2,
            "consecutive_correct": 0,
            "last_reviewed_at": f"{before} 19:40:00",
            "next_review_date": (base_date + timedelta(days=2)).isoformat(),
            "is_starred": 1,
        },
        {
            "title": "由 D(X+Y) 反求协方差与相关系数",
            "subject": "概率论与数理统计",
            "chapter": "随机变量的数字特征",
            "question_type": "填空题",
            "source": "2020数三真题 第14题",
            "difficulty": 3,
            "stem": "设随机变量 $X$ 与 $Y$ 满足 $D(X) = 4$，$D(Y) = 9$，$D(X+Y) = 9$，"
                    "则 $\\mathrm{Cov}(X, Y) = $ ______，相关系数 $\\rho_{XY} = $ ______。",
            "wrong_attempt": "误以为方差可加即代表独立，直接得出 $\\mathrm{Cov}(X,Y) = 0$。",
            "solution": "由 $D(X+Y) = D(X) + D(Y) + 2\\mathrm{Cov}(X,Y)$ 得\n"
                        "$$9 = 4 + 9 + 2\\mathrm{Cov}(X,Y) \\Rightarrow \\mathrm{Cov}(X,Y) = -2$$\n"
                        "再由 $\\rho_{XY} = \\frac{\\mathrm{Cov}(X,Y)}{\\sqrt{D(X)}\\sqrt{D(Y)}} = \\frac{-2}{2 \\times 3} = -\\frac{1}{3}$。",
            "key_takeaway": "方差可加的充要条件是 $X$ 与 $Y$ 不相关（而非独立）；"
                            "$D(X \\pm Y) = D(X) + D(Y) \\pm 2\\mathrm{Cov}(X,Y)$ 必须形成条件反射。",
            "error_tags": ["公式记错"],
            "mastery_status": "mastered",
            "review_stage": 4,
            "review_count": 4,
            "consecutive_correct": 3,
            "last_reviewed_at": f"{yesterday} 22:05:00",
            "next_review_date": (base_date + timedelta(days=15)).isoformat(),
            "is_starred": 0,
        },
    ]

    for item in mistakes:
        con.execute(
            "INSERT INTO mistakes(title, subject, chapter, question_type, source, difficulty, stem,"
            " wrong_attempt, solution, key_takeaway, error_tags, images, mastery_status, review_stage,"
            " review_count, consecutive_correct, last_reviewed_at, next_review_date, is_starred, is_demo,"
            " created_at, updated_at)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                item["title"], item["subject"], item["chapter"], item["question_type"], item["source"],
                item["difficulty"], item["stem"], item["wrong_attempt"], item["solution"],
                item["key_takeaway"], _json_dumps(item["error_tags"]), "[]", item["mastery_status"],
                item["review_stage"], item["review_count"], item["consecutive_correct"],
                item["last_reviewed_at"], item["next_review_date"], item["is_starred"], 1,
                f"{before} 09:00:00", stamp,
            ),
        )

    plans = [
        {"title": "高数基础网课：函数、极限与连续", "subject": "高等数学", "category": "听课",
         "priority": 1, "planned_minutes": 60, "actual_minutes": 65, "status": "done",
         "completed_at": f"{day} 10:20:00", "sort_order": 1},
        {"title": "极限专题习题 25 题", "subject": "高等数学", "category": "刷题",
         "priority": 1, "planned_minutes": 90, "actual_minutes": 0, "status": "todo", "sort_order": 2},
        {"title": "清空今日到期错题并复盘", "subject": "综合", "category": "错题复盘",
         "priority": 2, "planned_minutes": 40, "actual_minutes": 0, "status": "todo", "sort_order": 3},
    ]
    for plan in plans:
        con.execute(
            "INSERT INTO daily_plans(plan_date, title, subject, category, priority, planned_minutes,"
            " actual_minutes, status, note, sort_order, is_demo, completed_at, created_at, updated_at)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (day, plan["title"], plan["subject"], plan["category"], plan["priority"],
             plan["planned_minutes"], plan["actual_minutes"], plan["status"], "", plan["sort_order"],
             1, plan.get("completed_at"), f"{before} 09:00:00", stamp),
        )

    logs = [
        {"study_date": before, "subject": "概率论与数理统计", "chapter": "随机变量的数字特征",
         "activity_type": "错题复盘", "duration_minutes": 75, "problem_count": 6, "efficiency": 4,
         "summary": "把期望方差的常用性质整理成一页纸，协方差题目正确率明显提升。",
         "created_at": f"{before} 21:30:00"},
        {"study_date": yesterday, "subject": "线性代数", "chapter": "特征值、特征向量与相似对角化",
         "activity_type": "听课", "duration_minutes": 120, "problem_count": 8, "efficiency": 5,
         "summary": "实对称矩阵正交化流程走通，施密特正交化仍需再练两次。",
         "created_at": f"{yesterday} 21:40:00"},
        {"study_date": day, "subject": "高等数学", "chapter": "函数、极限与连续",
         "activity_type": "刷题", "duration_minutes": 90, "problem_count": 12, "efficiency": 4,
         "summary": "变限积分求导与等价无穷小配合使用，仍需注意 -1 项不要漏。",
         "created_at": f"{day} 11:05:00"},
    ]
    for log in logs:
        con.execute(
            "INSERT INTO study_logs(study_date, subject, chapter, activity_type, duration_minutes,"
            " problem_count, efficiency, summary, plan_id, is_demo, created_at, updated_at)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            (log["study_date"], log["subject"], log["chapter"], log["activity_type"],
             log["duration_minutes"], log["problem_count"], log["efficiency"], log["summary"],
             None, 1, log["created_at"], stamp),
        )


def stamp_now(con: sqlite3.Connection) -> str:
    """兼容辅助：返回当前本地时间戳字符串。"""
    return now_str()


# ---------------------------------------------------------------------------
# 设置
# ---------------------------------------------------------------------------

def _read_settings(con: sqlite3.Connection) -> Dict[str, str]:
    rows = con.execute("SELECT key, value FROM app_settings").fetchall()
    values = dict(SETTINGS_DEFAULTS)
    for row in rows:
        values[row["key"]] = row["value"]
    return values


def get_settings(db_path: Any) -> Dict[str, Any]:
    with connect(db_path) as con:
        raw = _read_settings(con)
    settings: Dict[str, Any] = {}
    for key, value in raw.items():
        if key in SETTINGS_INT_KEYS:
            try:
                settings[key] = int(value)
            except ValueError:
                settings[key] = int(SETTINGS_DEFAULTS[key])
        else:
            settings[key] = value
    return settings


def update_settings(db_path: Any, patch: Any, today: Any = None) -> Dict[str, Any]:
    if not isinstance(patch, dict):
        raise ValidationError("请求体应为 JSON 对象")
    if not patch:
        raise ValidationError("没有需要更新的配置项")
    unknown = [key for key in patch if key not in SETTINGS_DEFAULTS or key == "seed_status"]
    if unknown:
        raise ValidationError("不支持的配置项：" + "、".join(sorted(set(unknown))))

    stamp = now_str()
    cleaned: Dict[str, str] = {}
    for key, value in patch.items():
        if key == "exam_type":
            cleaned[key] = _clean_choice(value, EXAM_TYPES, "考卷类型")
        elif key == "exam_date":
            cleaned[key] = _date_str(value)
        elif key == "theme":
            cleaned[key] = _clean_choice(value, THEMES, "主题")
        elif key in SETTINGS_INT_KEYS:
            low, high = SETTINGS_LIMITS[key]
            label = "每日目标学习时长（分钟）" if key == "daily_target_minutes" else "每日建议复习错题数"
            cleaned[key] = str(_clean_int(value, label, low, high))
    if not cleaned:
        raise ValidationError("没有有效的配置项需要更新")

    with connect(db_path) as con:
        for key, value in cleaned.items():
            con.execute(
                "INSERT INTO app_settings(key, value, updated_at) VALUES (?,?,?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at",
                (key, value, stamp),
            )
        con.commit()
        raw = _read_settings(con)
    settings: Dict[str, Any] = {}
    for key, value in raw.items():
        settings[key] = int(value) if key in SETTINGS_INT_KEYS else value
    return settings


# ---------------------------------------------------------------------------
# 错题
# ---------------------------------------------------------------------------

MISTAKE_COLUMNS = (
    "id", "title", "subject", "chapter", "question_type", "source", "difficulty", "stem",
    "wrong_attempt", "solution", "key_takeaway", "error_tags", "images", "mastery_status",
    "review_stage", "review_count", "consecutive_correct", "last_reviewed_at",
    "next_review_date", "is_starred", "is_demo", "created_at", "updated_at",
)


def _row_to_mistake(row: sqlite3.Row) -> Dict[str, Any]:
    data = {key: row[key] for key in row.keys()}
    data["error_tags"] = _json_loads(data.get("error_tags"), [])
    data["images"] = _json_loads(data.get("images"), [])
    data["is_starred"] = bool(data.get("is_starred"))
    data["is_demo"] = bool(data.get("is_demo"))
    return data


def _row_to_review(row: sqlite3.Row) -> Dict[str, Any]:
    data = {key: row[key] for key in row.keys()}
    data["result_label"] = review_engine.RESULT_LABELS.get(data.get("result"), data.get("result"))
    data["status_label"] = review_engine.MASTERY_LABELS.get(data.get("new_status"), data.get("new_status"))
    return data


def _validate_mistake_payload(data: Dict[str, Any], *, partial: bool = False) -> Dict[str, Any]:
    cleaned: Dict[str, Any] = {}
    if not isinstance(data, dict):
        raise ValidationError("请求体应为 JSON 对象")

    if "title" in data or not partial:
        cleaned["title"] = _clean_text(data.get("title"), "标题", 120, required=True)
    if "subject" in data or not partial:
        cleaned["subject"] = _clean_choice(data.get("subject"), SUBJECTS, "科目")
    if "chapter" in data or not partial:
        cleaned["chapter"] = _clean_text(data.get("chapter"), "章节知识点", 80, required=True)
    if "stem" in data or not partial:
        cleaned["stem"] = _clean_text(data.get("stem"), "题干", 20000, required=True)
    if "question_type" in data or not partial:
        cleaned["question_type"] = _clean_choice(
            data.get("question_type"), QUESTION_TYPES, "题型", default="解答题"
        )
    if "source" in data or not partial:
        cleaned["source"] = _clean_text(data.get("source"), "题目来源", 120)
    if "difficulty" in data or not partial:
        cleaned["difficulty"] = _clean_int(data.get("difficulty"), "难度", 1, 5, default=3)
    if "wrong_attempt" in data or not partial:
        cleaned["wrong_attempt"] = _clean_text(data.get("wrong_attempt"), "我的错解", 20000)
    if "solution" in data or not partial:
        cleaned["solution"] = _clean_text(data.get("solution"), "正确解析", 20000)
    if "key_takeaway" in data or not partial:
        cleaned["key_takeaway"] = _clean_text(data.get("key_takeaway"), "核心结论", 4000)
    if "error_tags" in data or not partial:
        cleaned["error_tags"] = _clean_tags(data.get("error_tags"))
    if "images" in data or not partial:
        cleaned["images"] = _clean_images(data.get("images"))
    if "is_starred" in data:
        cleaned["is_starred"] = _to_bool_flag(data.get("is_starred"))
    if "next_review_date" in data and data.get("next_review_date"):
        cleaned["next_review_date"] = _date_str(data.get("next_review_date"))
    return cleaned


def get_mistake(db_path: Any, mistake_id: Any) -> Optional[Dict[str, Any]]:
    with connect(db_path) as con:
        row = con.execute("SELECT * FROM mistakes WHERE id = ?", (_to_int(mistake_id, 0),)).fetchone()
    return _row_to_mistake(row) if row else None


def _require_mistake(con: sqlite3.Connection, mistake_id: Any) -> sqlite3.Row:
    row = con.execute("SELECT * FROM mistakes WHERE id = ?", (_to_int(mistake_id, 0),)).fetchone()
    if row is None:
        raise NotFoundError("错题不存在或已被删除")
    return row


def list_mistakes(
    db_path: Any,
    *,
    subject: Optional[str] = None,
    chapter: Optional[str] = None,
    question_type: Optional[str] = None,
    mastery_status: Optional[str] = None,
    error_tag: Optional[str] = None,
    difficulty: Any = None,
    starred: Any = None,
    due: Optional[str] = None,
    q: Optional[str] = None,
    sort: str = DEFAULT_MISTAKE_SORT,
    page: Any = 1,
    page_size: Any = DEFAULT_PAGE_SIZE,
    today: Any = None,
) -> Dict[str, Any]:
    day = today_str(today)
    clauses: List[str] = []
    params: List[Any] = []

    if subject:
        clauses.append("subject = ?")
        params.append(str(subject).strip())
    if chapter:
        clauses.append("chapter = ?")
        params.append(str(chapter).strip())
    if question_type:
        clauses.append("question_type = ?")
        params.append(str(question_type).strip())
    if mastery_status:
        if mastery_status not in MASTERY_STATUSES:
            raise ValidationError("掌握状态非法")
        clauses.append("mastery_status = ?")
        params.append(mastery_status)
    if error_tag:
        clauses.append("error_tags LIKE ?")
        params.append("%" + _json_dumps(str(error_tag).strip()) + "%")
    if difficulty not in (None, "", "all"):
        clauses.append("difficulty = ?")
        params.append(_clean_int(difficulty, "难度", 1, 5))
    if starred not in (None, "", "all"):
        clauses.append("is_starred = ?")
        params.append(_to_bool_flag(starred))
    if due:
        due_key = str(due).strip()
        if due_key == "due":
            clauses.append("next_review_date <= ?")
            params.append(day)
        elif due_key == "overdue":
            clauses.append("next_review_date < ?")
            params.append(day)
        elif due_key == "today":
            clauses.append("next_review_date = ?")
            params.append(day)
        else:
            raise ValidationError("到期筛选非法，仅支持 due / overdue / today")
    if q:
        keyword = str(q).strip()
        if keyword:
            clauses.append("(title LIKE ? OR stem LIKE ? OR solution LIKE ? OR source LIKE ?"
                           " OR key_takeaway LIKE ? OR chapter LIKE ? OR wrong_attempt LIKE ?)")
            like = f"%{keyword}%"
            params.extend([like] * 7)

    where_sql = (" WHERE " + " AND ".join(clauses)) if clauses else ""
    sort_sql = MISTAKE_SORTS.get(str(sort or DEFAULT_MISTAKE_SORT).strip())
    if sort_sql is None:
        raise ValidationError("排序方式非法，仅支持：" + "、".join(MISTAKE_SORTS))

    page_no = _clean_int(page, "页码", 1, 100000, default=1)
    size = _clean_int(page_size, "每页条数", 1, MAX_PAGE_SIZE, default=DEFAULT_PAGE_SIZE)
    offset = (page_no - 1) * size

    with connect(db_path) as con:
        total = con.execute(
            f"SELECT COUNT(*) AS n FROM mistakes{where_sql}", params  # noqa: S608 - where 由白名单拼装
        ).fetchone()["n"]
        rows = con.execute(
            f"SELECT * FROM mistakes{where_sql} ORDER BY {sort_sql} LIMIT ? OFFSET ?",
            list(params) + [size, offset],
        ).fetchall()
        counts = _mistake_counts(con, where_sql, params, day)

    items = [_row_to_mistake(row) for row in rows]
    return {
        "items": items,
        "total": total,
        "page": page_no,
        "page_size": size,
        "counts": counts,
    }


def _mistake_counts(con: sqlite3.Connection, where_sql: str, params: List[Any], day: str) -> Dict[str, Any]:
    counts: Dict[str, Any] = {
        "by_status": {status: 0 for status in MASTERY_STATUSES},
        "by_subject": {subject: 0 for subject in SUBJECTS},
        "starred": 0,
        "due_today": 0,
        "overdue": 0,
    }
    for row in con.execute(
        f"SELECT mastery_status AS k, COUNT(*) AS n FROM mistakes{where_sql} GROUP BY mastery_status",
        params,
    ).fetchall():
        if row["k"] in counts["by_status"]:
            counts["by_status"][row["k"]] = row["n"]
    for row in con.execute(
        f"SELECT subject AS k, COUNT(*) AS n FROM mistakes{where_sql} GROUP BY subject", params
    ).fetchall():
        counts["by_subject"][row["k"]] = row["n"]
    row = con.execute(
        f"SELECT SUM(is_starred) AS s, SUM(CASE WHEN next_review_date = ? THEN 1 ELSE 0 END) AS t,"
        f" SUM(CASE WHEN next_review_date < ? THEN 1 ELSE 0 END) AS o FROM mistakes{where_sql}",
        [day, day] + list(params),
    ).fetchone()
    counts["starred"] = int(row["s"] or 0)
    counts["due_today"] = int(row["t"] or 0)
    counts["overdue"] = int(row["o"] or 0)
    return counts


def create_mistake(db_path: Any, data: Any, today: Any = None) -> Dict[str, Any]:
    base_date = _as_date(today)
    if not isinstance(data, dict):
        raise ValidationError("请求体应为 JSON 对象")
    cleaned = _validate_mistake_payload(data, partial=False)

    review_immediately = _to_bool_flag(data.get("review_immediately"))
    cleaned["next_review_date"] = data.get("next_review_date") and _date_str(data["next_review_date"]) \
        or review_engine.default_next_review_date(base_date, bool(review_immediately))
    cleaned["mastery_status"] = _clean_choice(
        data.get("mastery_status"), MASTERY_STATUSES, "掌握状态", default=review_engine.MASTERY_UNMASTERED
    )
    if cleaned["mastery_status"] != review_engine.MASTERY_UNMASTERED:
        manual = review_engine.apply_manual_mastery(
            cleaned["mastery_status"], 0, 0, cleaned["next_review_date"], base_date
        )
        cleaned["review_stage"] = manual["review_stage"]
        cleaned["next_review_date"] = manual["next_review_date"] or cleaned["next_review_date"]
    else:
        cleaned["review_stage"] = 0
    cleaned["consecutive_correct"] = 0
    cleaned["review_count"] = 0
    cleaned["is_starred"] = cleaned.get("is_starred", 0)

    stamp = now_str()
    with connect(db_path) as con:
        cur = con.execute(
            "INSERT INTO mistakes(title, subject, chapter, question_type, source, difficulty, stem,"
            " wrong_attempt, solution, key_takeaway, error_tags, images, mastery_status, review_stage,"
            " review_count, consecutive_correct, last_reviewed_at, next_review_date, is_starred, is_demo,"
            " created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,0,?,?)",
            (
                cleaned["title"], cleaned["subject"], cleaned["chapter"], cleaned["question_type"],
                cleaned["source"], cleaned["difficulty"], cleaned["stem"], cleaned["wrong_attempt"],
                cleaned["solution"], cleaned["key_takeaway"], _json_dumps(cleaned["error_tags"]),
                _json_dumps(cleaned["images"]), cleaned["mastery_status"], cleaned["review_stage"],
                0, 0, None, cleaned["next_review_date"], cleaned["is_starred"], stamp, stamp,
            ),
        )
        new_id = cur.lastrowid
        con.commit()
        row = con.execute("SELECT * FROM mistakes WHERE id = ?", (new_id,)).fetchone()
    return _row_to_mistake(row)


def update_mistake(db_path: Any, mistake_id: Any, data: Any, today: Any = None) -> Dict[str, Any]:
    base_date = _as_date(today)
    if not isinstance(data, dict):
        raise ValidationError("请求体应为 JSON 对象")
    cleaned = _validate_mistake_payload(data, partial=True)
    if not cleaned and "mastery_status" not in data:
        raise ValidationError("没有需要更新的字段")

    with connect(db_path) as con:
        row = _require_mistake(con, mistake_id)
        mid = row["id"]
        if "mastery_status" in data:
            manual = review_engine.apply_manual_mastery(
                _clean_choice(data.get("mastery_status"), MASTERY_STATUSES, "掌握状态"),
                row["review_stage"], row["consecutive_correct"],
                cleaned.get("next_review_date"), base_date,
            )
            cleaned["mastery_status"] = manual["mastery_status"]
            cleaned["review_stage"] = manual["review_stage"]
            cleaned["consecutive_correct"] = manual["consecutive_correct"]
            if manual["next_review_date"]:
                cleaned["next_review_date"] = manual["next_review_date"]

        sets: List[str] = []
        params: List[Any] = []
        for key, value in cleaned.items():
            if key in ("error_tags", "images"):
                value = _json_dumps(value)
            sets.append(f"{key} = ?")
            params.append(value)
        sets.append("updated_at = ?")
        params.append(now_str())
        params.append(mid)
        con.execute(f"UPDATE mistakes SET {', '.join(sets)} WHERE id = ?", params)  # noqa: S608
        con.commit()
        new_row = con.execute("SELECT * FROM mistakes WHERE id = ?", (mid,)).fetchone()
    return _row_to_mistake(new_row)


def delete_mistake(db_path: Any, mistake_id: Any) -> bool:
    with connect(db_path) as con:
        row = con.execute("SELECT id FROM mistakes WHERE id = ?", (_to_int(mistake_id, 0),)).fetchone()
        if row is None:
            raise NotFoundError("错题不存在或已被删除")
        con.execute("DELETE FROM mistakes WHERE id = ?", (row["id"],))
        con.commit()
    return True


def list_reviews(db_path: Any, mistake_id: Any) -> List[Dict[str, Any]]:
    with connect(db_path) as con:
        _require_mistake(con, mistake_id)
        rows = con.execute(
            "SELECT * FROM mistake_reviews WHERE mistake_id = ? ORDER BY reviewed_at DESC, id DESC",
            (_to_int(mistake_id, 0),),
        ).fetchall()
    return [_row_to_review(row) for row in rows]


def get_mistake_detail(db_path: Any, mistake_id: Any, today: Any = None) -> Dict[str, Any]:
    base_date = _as_date(today)
    with connect(db_path) as con:
        row = _require_mistake(con, mistake_id)
        mistake = _row_to_mistake(row)
        reviews = [
            _row_to_review(item)
            for item in con.execute(
                "SELECT * FROM mistake_reviews WHERE mistake_id = ? ORDER BY reviewed_at DESC, id DESC",
                (mistake["id"],),
            ).fetchall()
        ]
    preview = review_engine.preview_review_options(
        mistake["review_stage"], mistake["consecutive_correct"], base_date
    )
    return {"mistake": mistake, "reviews": reviews, "review_preview": preview}


def add_review(
    db_path: Any,
    mistake_id: Any,
    result: str,
    *,
    spent_minutes: Any = 0,
    note: Any = "",
    log_study: bool = False,
    reviewed_at: Optional[str] = None,
    today: Any = None,
) -> Dict[str, Any]:
    if result not in VALID_RESULTS:
        raise ValidationError("复习评分非法，仅支持：" + "、".join(VALID_RESULTS))
    minutes = _clean_int(spent_minutes, "复盘耗时", 0, 1440, default=0)
    memo = _clean_text(note, "复习简记", 2000)
    if reviewed_at:
        stamp = reviewed_at
        review_date = _as_date(stamp[:10])
    else:
        # 日期部分遵循注入的 today，保证跨天运行时 streak / reviewed_today 仍可精确测试
        review_date = _as_date(today)
        stamp = f"{review_date.isoformat()} {datetime.now().strftime('%H:%M:%S')}"

    with connect(db_path) as con:
        row = _require_mistake(con, mistake_id)
        mid = row["id"]
        outcome = review_engine.compute_next_review(
            row["review_stage"], row["consecutive_correct"], result, review_date
        )
        con.execute(
            "UPDATE mistakes SET mastery_status = ?, review_stage = ?, consecutive_correct = ?,"
            " review_count = review_count + 1, last_reviewed_at = ?, next_review_date = ?, updated_at = ?"
            " WHERE id = ?",
            (outcome["new_status"], outcome["new_stage"], outcome["new_consecutive"], stamp,
             outcome["next_review_date"], stamp, mid),
        )
        study_log = None
        study_log_id = None
        if log_study and minutes > 0:
            log_cur = con.execute(
                "INSERT INTO study_logs(study_date, subject, chapter, activity_type, duration_minutes,"
                " problem_count, efficiency, summary, plan_id, is_demo, created_at, updated_at)"
                " VALUES (?,?,?,?,?,?,?,?,NULL,0,?,?)",
                (review_date.isoformat(), row["subject"], row["chapter"], "错题复盘", minutes, 1, 4,
                 memo or f"复习错题：{row['title']}", stamp, stamp),
            )
            study_log_id = log_cur.lastrowid
            study_log = _row_to_study_log(
                con.execute("SELECT * FROM study_logs WHERE id = ?", (study_log_id,)).fetchone()
            )
        cur = con.execute(
            "INSERT INTO mistake_reviews(mistake_id, result, prev_status, new_status, prev_stage,"
            " new_stage, spent_minutes, note, reviewed_at, study_log_id) VALUES (?,?,?,?,?,?,?,?,?,?)",
            (mid, result, row["mastery_status"], outcome["new_status"], row["review_stage"],
             outcome["new_stage"], minutes, memo, stamp, study_log_id),
        )
        review_id = cur.lastrowid
        con.commit()
        mistake = _row_to_mistake(con.execute("SELECT * FROM mistakes WHERE id = ?", (mid,)).fetchone())
        review = _row_to_review(
            con.execute("SELECT * FROM mistake_reviews WHERE id = ?", (review_id,)).fetchone()
        )

    preview = review_engine.preview_review_options(
        mistake["review_stage"], mistake["consecutive_correct"], review_date
    )
    payload: Dict[str, Any] = {"mistake": mistake, "review": review, "review_preview": preview}
    if study_log is not None:
        payload["study_log"] = study_log
    return payload


def review_queue(
    db_path: Any,
    *,
    subject: Optional[str] = None,
    limit: Any = 20,
    today: Any = None,
) -> Dict[str, Any]:
    base_date = _as_date(today)
    day = base_date.isoformat()
    size = _clean_int(limit, "队列长度", 1, 200, default=20)

    clauses = ["next_review_date <= ?"]
    params: List[Any] = [day]
    if subject:
        subject_text = str(subject).strip()
        if subject_text and subject_text != "all":
            if subject_text not in SUBJECTS:
                raise ValidationError("科目非法")
            clauses.append("subject = ?")
            params.append(subject_text)
    where_sql = " WHERE " + " AND ".join(clauses)
    order_sql = (" ORDER BY CASE mastery_status WHEN 'unmastered' THEN 0 WHEN 'reviewing' THEN 1"
                 " ELSE 2 END, next_review_date ASC, difficulty DESC, id ASC")

    with connect(db_path) as con:
        total_due = con.execute(
            f"SELECT COUNT(*) AS n FROM mistakes{where_sql}", params
        ).fetchone()["n"]
        overdue_count = con.execute(
            f"SELECT COUNT(*) AS n FROM mistakes{where_sql} AND next_review_date < ?", params + [day]
        ).fetchone()["n"]
        reviewed_today = con.execute(
            "SELECT COUNT(*) AS n FROM mistake_reviews WHERE substr(reviewed_at, 1, 10) = ?", (day,)
        ).fetchone()["n"]
        rows = con.execute(
            f"SELECT * FROM mistakes{where_sql}{order_sql} LIMIT ?", params + [size]
        ).fetchall()

    items = []
    for row in rows:
        mistake = _row_to_mistake(row)
        mistake["review_preview"] = review_engine.preview_review_options(
            mistake["review_stage"], mistake["consecutive_correct"], base_date
        )
        mistake["is_overdue"] = mistake["next_review_date"] < day
        items.append(mistake)

    return {
        "items": items,
        "total_due": total_due,
        "overdue_count": overdue_count,
        "reviewed_today": reviewed_today,
        "date": day,
    }


# ---------------------------------------------------------------------------
# 每日计划
# ---------------------------------------------------------------------------

def _row_to_plan(row: sqlite3.Row) -> Dict[str, Any]:
    data = {key: row[key] for key in row.keys()}
    data["is_demo"] = bool(data.get("is_demo"))
    data["priority_label"] = {1: "高", 2: "中", 3: "低"}.get(data.get("priority"), "中")
    return data


def _validate_plan_payload(data: Dict[str, Any], *, partial: bool, require_date: bool) -> Dict[str, Any]:
    cleaned: Dict[str, Any] = {}
    if require_date:
        cleaned["plan_date"] = _required_date(data.get("plan_date"), "计划日期")
    elif "plan_date" in data:
        cleaned["plan_date"] = _date_str(data.get("plan_date"))
    if "title" in data or require_date:
        cleaned["title"] = _clean_text(data.get("title"), "任务名称", 120, required=True)
    if "subject" in data or not partial:
        cleaned["subject"] = _clean_choice(data.get("subject"), PLAN_SUBJECTS, "科目", default="综合")
    if "category" in data or not partial:
        cleaned["category"] = _clean_choice(data.get("category"), PLAN_CATEGORIES, "任务类型", default="刷题")
    if "priority" in data or not partial:
        cleaned["priority"] = _clean_int(data.get("priority"), "优先级", 1, 3, default=2)
    if "planned_minutes" in data or not partial:
        cleaned["planned_minutes"] = _clean_int(data.get("planned_minutes"), "预计用时", 0, 1440, default=45)
    if "actual_minutes" in data:
        cleaned["actual_minutes"] = _clean_int(data.get("actual_minutes"), "实际用时", 0, 100000, default=0)
    if "status" in data:
        cleaned["status"] = _clean_choice(data.get("status"), PLAN_STATUSES, "任务状态")
    if "note" in data or not partial:
        cleaned["note"] = _clean_text(data.get("note"), "备注", 2000)
    if "sort_order" in data:
        cleaned["sort_order"] = _clean_int(data.get("sort_order"), "排序序号", -100000, 100000, default=0)
    return cleaned


PLAN_ORDER_SQL = (" ORDER BY CASE status WHEN 'todo' THEN 0 WHEN 'done' THEN 1 ELSE 2 END,"
                  " priority ASC, sort_order ASC, id ASC")


def list_plans(
    db_path: Any,
    *,
    plan_date: Any = None,
    start: Any = None,
    end: Any = None,
    today: Any = None,
) -> Dict[str, Any]:
    base_date = _as_date(today)
    with connect(db_path) as con:
        if start or end:
            start_day = _date_str(start) if start else base_date.isoformat()
            end_day = _date_str(end) if end else start_day
            if end_day < start_day:
                raise ValidationError("结束日期不能早于开始日期")
            rows = con.execute(
                "SELECT * FROM daily_plans WHERE plan_date BETWEEN ? AND ?" + PLAN_ORDER_SQL,
                (start_day, end_day),
            ).fetchall()
            anchor = _as_date(start_day)
            view_date = start_day
            end_date = end_day
        else:
            view_date = _date_str(plan_date) if plan_date else base_date.isoformat()
            anchor = _as_date(view_date)
            end_date = view_date
            rows = con.execute(
                "SELECT * FROM daily_plans WHERE plan_date = ?" + PLAN_ORDER_SQL, (view_date,)
            ).fetchall()

        yesterday = (anchor - timedelta(days=1)).isoformat()
        yesterday_unfinished = con.execute(
            "SELECT COUNT(*) AS n FROM daily_plans WHERE plan_date = ? AND status = 'todo'", (yesterday,)
        ).fetchone()["n"]

    items = [_row_to_plan(row) for row in rows]
    summary = {
        "total": len(items),
        "todo": sum(1 for item in items if item["status"] == "todo"),
        "done": sum(1 for item in items if item["status"] == "done"),
        "deferred": sum(1 for item in items if item["status"] == "deferred"),
        "planned_minutes": sum(int(item["planned_minutes"] or 0) for item in items),
        "actual_minutes": sum(int(item["actual_minutes"] or 0) for item in items),
    }
    return {
        "date": view_date,
        "start": view_date,
        "end": end_date,
        "items": items,
        "summary": summary,
        "yesterday": yesterday,
        "yesterday_unfinished_count": int(yesterday_unfinished),
    }


def create_plan(db_path: Any, data: Any, today: Any = None) -> Dict[str, Any]:
    if not isinstance(data, dict):
        raise ValidationError("请求体应为 JSON 对象")
    cleaned = _validate_plan_payload(data, partial=False, require_date=True)
    cleaned.setdefault("status", "todo")
    cleaned.setdefault("actual_minutes", 0)
    stamp = now_str()
    with connect(db_path) as con:
        if cleaned.get("sort_order", 0) == 0:
            row = con.execute(
                "SELECT COALESCE(MAX(sort_order), 0) + 1 AS n FROM daily_plans WHERE plan_date = ?",
                (cleaned["plan_date"],),
            ).fetchone()
            cleaned["sort_order"] = row["n"]
        cur = con.execute(
            "INSERT INTO daily_plans(plan_date, title, subject, category, priority, planned_minutes,"
            " actual_minutes, status, note, sort_order, is_demo, completed_at, created_at, updated_at)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,0,?,?,?)",
            (cleaned["plan_date"], cleaned["title"], cleaned["subject"], cleaned["category"],
             cleaned["priority"], cleaned["planned_minutes"], cleaned["actual_minutes"],
             cleaned["status"], cleaned["note"], cleaned["sort_order"],
             stamp if cleaned["status"] == "done" else None, stamp, stamp),
        )
        new_id = cur.lastrowid
        con.commit()
        row = con.execute("SELECT * FROM daily_plans WHERE id = ?", (new_id,)).fetchone()
    return _row_to_plan(row)


def update_plan(db_path: Any, plan_id: Any, data: Any, today: Any = None) -> Dict[str, Any]:
    if not isinstance(data, dict):
        raise ValidationError("请求体应为 JSON 对象")
    cleaned = _validate_plan_payload(data, partial=True, require_date=False)
    if not cleaned:
        raise ValidationError("没有需要更新的字段")
    stamp = now_str()

    with connect(db_path) as con:
        row = con.execute("SELECT * FROM daily_plans WHERE id = ?", (_to_int(plan_id, 0),)).fetchone()
        if row is None:
            raise NotFoundError("计划任务不存在或已被删除")
        pid = row["id"]

        if "status" in cleaned:
            if cleaned["status"] == "done":
                cleaned["completed_at"] = stamp
            else:
                cleaned["completed_at"] = None
        if "actual_minutes" in cleaned and cleaned["actual_minutes"] < row["actual_minutes"] \
                and "status" not in cleaned:
            pass  # 允许手动下调实际用时

        sets = [f"{key} = ?" for key in cleaned]
        sets.append("updated_at = ?")
        params = list(cleaned.values()) + [stamp, pid]
        con.execute(f"UPDATE daily_plans SET {', '.join(sets)} WHERE id = ?", params)  # noqa: S608
        con.commit()
        new_row = con.execute("SELECT * FROM daily_plans WHERE id = ?", (pid,)).fetchone()
    return _row_to_plan(new_row)


def delete_plan(db_path: Any, plan_id: Any) -> bool:
    with connect(db_path) as con:
        row = con.execute("SELECT id FROM daily_plans WHERE id = ?", (_to_int(plan_id, 0),)).fetchone()
        if row is None:
            raise NotFoundError("计划任务不存在或已被删除")
        con.execute("DELETE FROM daily_plans WHERE id = ?", (row["id"],))
        con.commit()
    return True


def carry_over_plans(db_path: Any, from_date: Any, to_date: Any, today: Any = None) -> Dict[str, Any]:
    source_day = _date_str(from_date)
    target_day = _date_str(to_date)
    if target_day < source_day:
        raise ValidationError("顺延目标日期不能早于来源日期")
    stamp = now_str()

    with connect(db_path) as con:
        rows = con.execute(
            "SELECT * FROM daily_plans WHERE plan_date = ? AND status = 'todo'" + PLAN_ORDER_SQL,
            (source_day,),
        ).fetchall()
        if not rows:
            return {"carried_count": 0, "items": [], "from_date": source_day, "to_date": target_day}

        base_order = con.execute(
            "SELECT COALESCE(MAX(sort_order), 0) AS n FROM daily_plans WHERE plan_date = ?", (target_day,)
        ).fetchone()["n"]

        created: List[Dict[str, Any]] = []
        for offset, row in enumerate(rows, start=1):
            con.execute(
                "UPDATE daily_plans SET status = 'deferred', completed_at = NULL, updated_at = ? WHERE id = ?",
                (stamp, row["id"]),
            )
            cur = con.execute(
                "INSERT INTO daily_plans(plan_date, title, subject, category, priority, planned_minutes,"
                " actual_minutes, status, note, sort_order, is_demo, completed_at, created_at, updated_at)"
                " VALUES (?,?,?,?,?,?,0,'todo',?,?,?,NULL,?,?)",
                (target_day, row["title"], row["subject"], row["category"], row["priority"],
                 row["planned_minutes"], row["note"], base_order + offset, row["is_demo"], stamp, stamp),
            )
            created.append(
                _row_to_plan(con.execute("SELECT * FROM daily_plans WHERE id = ?", (cur.lastrowid,)).fetchone())
            )
        con.commit()

    return {
        "carried_count": len(created),
        "items": created,
        "from_date": source_day,
        "to_date": target_day,
    }


def apply_plan_template(db_path: Any, plan_date: Any, template_id: Any) -> Dict[str, Any]:
    day = _date_str(plan_date)
    key = str(template_id or "").strip()
    if key not in PLAN_TEMPLATE_IDS:
        raise ValidationError("计划模板非法，仅支持：" + "、".join(PLAN_TEMPLATE_IDS))
    template = PLAN_TEMPLATES_BY_ID[key]
    stamp = now_str()

    with connect(db_path) as con:
        base_order = con.execute(
            "SELECT COALESCE(MAX(sort_order), 0) AS n FROM daily_plans WHERE plan_date = ?", (day,)
        ).fetchone()["n"]
        created: List[Dict[str, Any]] = []
        for offset, item in enumerate(template["items"], start=1):
            cur = con.execute(
                "INSERT INTO daily_plans(plan_date, title, subject, category, priority, planned_minutes,"
                " actual_minutes, status, note, sort_order, is_demo, completed_at, created_at, updated_at)"
                " VALUES (?,?,?,?,?,?,0,'todo','',?,0,NULL,?,?)",
                (day, item["title"], item["subject"], item["category"], item["priority"],
                 item["planned_minutes"], base_order + offset, stamp, stamp),
            )
            created.append(
                _row_to_plan(con.execute("SELECT * FROM daily_plans WHERE id = ?", (cur.lastrowid,)).fetchone())
            )
        con.commit()
    return {"created_count": len(created), "items": created, "template": template["name"], "date": day}


# ---------------------------------------------------------------------------
# 学习记录
# ---------------------------------------------------------------------------

def _row_to_study_log(row: sqlite3.Row) -> Dict[str, Any]:
    data = {key: row[key] for key in row.keys()}
    data["is_demo"] = bool(data.get("is_demo"))
    return data


def _validate_study_log_payload(data: Dict[str, Any], *, partial: bool) -> Dict[str, Any]:
    cleaned: Dict[str, Any] = {}
    if not partial:
        cleaned["study_date"] = _required_date(data.get("study_date"), "学习日期")
    elif "study_date" in data:
        cleaned["study_date"] = _date_str(data.get("study_date"))
    if "subject" in data or not partial:
        cleaned["subject"] = _clean_choice(data.get("subject"), PLAN_SUBJECTS, "科目")
    if "duration_minutes" in data or not partial:
        cleaned["duration_minutes"] = _clean_int(data.get("duration_minutes"), "学习时长", 1, 1440)
    if "chapter" in data or not partial:
        cleaned["chapter"] = _clean_text(data.get("chapter"), "章节", 80)
    if "activity_type" in data or not partial:
        cleaned["activity_type"] = _clean_choice(
            data.get("activity_type"), ACTIVITY_TYPES, "学习类型", default="刷题"
        )
    if "problem_count" in data or not partial:
        cleaned["problem_count"] = _clean_int(data.get("problem_count"), "完成题数", 0, 100000, default=0)
    if "efficiency" in data or not partial:
        cleaned["efficiency"] = _clean_int(data.get("efficiency"), "专注度", 1, 5, default=4)
    if "summary" in data or not partial:
        cleaned["summary"] = _clean_text(data.get("summary"), "复盘笔记", 4000)
    if "plan_id" in data:
        value = data.get("plan_id")
        cleaned["plan_id"] = None if value in (None, "", 0, "0") else _to_int(value, 0)
    return cleaned


def list_study_logs(
    db_path: Any,
    *,
    study_date: Any = None,
    start: Any = None,
    end: Any = None,
    subject: Optional[str] = None,
    activity_type: Optional[str] = None,
    limit: Any = 50,
    today: Any = None,
) -> Dict[str, Any]:
    base_date = _as_date(today)
    clauses: List[str] = []
    params: List[Any] = []

    if start or end:
        start_day = _date_str(start) if start else base_date.isoformat()
        end_day = _date_str(end) if end else start_day
        if end_day < start_day:
            raise ValidationError("结束日期不能早于开始日期")
        clauses.append("study_date BETWEEN ? AND ?")
        params.extend([start_day, end_day])
    elif study_date:
        clauses.append("study_date = ?")
        params.append(_date_str(study_date))

    if subject and str(subject).strip() not in ("", "all"):
        clauses.append("subject = ?")
        params.append(str(subject).strip())
    if activity_type and str(activity_type).strip() not in ("", "all"):
        clauses.append("activity_type = ?")
        params.append(str(activity_type).strip())

    where_sql = (" WHERE " + " AND ".join(clauses)) if clauses else ""
    size = _clean_int(limit, "返回条数", 1, 1000, default=50)

    with connect(db_path) as con:
        rows = con.execute(
            f"SELECT * FROM study_logs{where_sql} ORDER BY study_date DESC, created_at DESC, id DESC LIMIT ?",
            params + [size],
        ).fetchall()
        agg = con.execute(
            f"SELECT COALESCE(SUM(duration_minutes), 0) AS m, COALESCE(SUM(problem_count), 0) AS p,"
            f" COUNT(*) AS n FROM study_logs{where_sql}",
            params,
        ).fetchone()

    items = [_row_to_study(row) for row in rows]
    return {
        "items": items,
        "total_minutes": int(agg["m"] or 0),
        "total_problems": int(agg["p"] or 0),
        "count": int(agg["n"] or 0),
    }


def _row_to_study(row: sqlite3.Row) -> Dict[str, Any]:
    return _row_to_study_log(row)


def create_study_log(db_path: Any, data: Any, today: Any = None) -> Dict[str, Any]:
    if not isinstance(data, dict):
        raise ValidationError("请求体应为 JSON 对象")
    cleaned = _validate_study_log_payload(data, partial=False)
    stamp = now_str()
    cleaned.setdefault("plan_id", None)

    with connect(db_path) as con:
        plan_id = cleaned.get("plan_id")
        if plan_id is not None:
            plan = con.execute("SELECT id, actual_minutes FROM daily_plans WHERE id = ?", (plan_id,)).fetchone()
            if plan is None:
                raise ValidationError("关联的计划任务不存在")
            con.execute(
                "UPDATE daily_plans SET actual_minutes = actual_minutes + ?, updated_at = ? WHERE id = ?",
                (cleaned["duration_minutes"], stamp, plan_id),
            )
        cur = con.execute(
            "INSERT INTO study_logs(study_date, subject, chapter, activity_type, duration_minutes,"
            " problem_count, efficiency, summary, plan_id, is_demo, created_at, updated_at)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            (cleaned["study_date"], cleaned["subject"], cleaned["chapter"], cleaned["activity_type"],
             cleaned["duration_minutes"], cleaned["problem_count"], cleaned["efficiency"],
             cleaned["summary"], cleaned.get("plan_id"), 0, stamp, stamp),
        )
        new_id = cur.lastrowid
        con.commit()
        row = con.execute("SELECT * FROM study_logs WHERE id = ?", (new_id,)).fetchone()
    return _row_to_study_log(row)


def update_study_log(db_path: Any, log_id: Any, data: Any, today: Any = None) -> Dict[str, Any]:
    if not isinstance(data, dict):
        raise ValidationError("请求体应为 JSON 对象")
    cleaned = _validate_study_log_payload(data, partial=True)
    if not cleaned:
        raise ValidationError("没有需要更新的字段")
    stamp = now_str()

    with connect(db_path) as con:
        row = con.execute("SELECT * FROM study_logs WHERE id = ?", (_to_int(log_id, 0),)).fetchone()
        if row is None:
            raise NotFoundError("学习记录不存在或已被删除")
        lid = row["id"]

        if "plan_id" in cleaned:
            old_plan = row["plan_id"]
            new_plan = cleaned.get("plan_id")
            new_duration = cleaned.get("duration_minutes", row["duration_minutes"])
            if old_plan == new_plan:
                delta = new_duration - row["duration_minutes"]
                if delta and old_plan is not None:
                    con.execute(
                        "UPDATE daily_plans SET actual_minutes = MAX(0, actual_minutes + ?), updated_at = ?"
                        " WHERE id = ?",
                        (delta, stamp, old_plan),
                    )
            else:
                if new_plan is not None:
                    exists = con.execute("SELECT id FROM daily_plans WHERE id = ?", (new_plan,)).fetchone()
                    if exists is None:
                        raise ValidationError("关联的计划任务不存在")
                if old_plan is not None:
                    con.execute(
                        "UPDATE daily_plans SET actual_minutes = MAX(0, actual_minutes - ?), updated_at = ?"
                        " WHERE id = ?",
                        (row["duration_minutes"], stamp, old_plan),
                    )
                if new_plan is not None:
                    con.execute(
                        "UPDATE daily_plans SET actual_minutes = actual_minutes + ?, updated_at = ? WHERE id = ?",
                        (new_duration, stamp, new_plan),
                    )
        elif "duration_minutes" in cleaned and row["plan_id"] is not None:
            delta = cleaned["duration_minutes"] - row["duration_minutes"]
            if delta:
                con.execute(
                    "UPDATE daily_plans SET actual_minutes = MAX(0, actual_minutes + ?), updated_at = ?"
                    " WHERE id = ?",
                    (delta, stamp, row["plan_id"]),
                )

        sets = [f"{key} = ?" for key in cleaned]
        sets.append("updated_at = ?")
        params = list(cleaned.values()) + [stamp, lid]
        con.execute(f"UPDATE study_logs SET {', '.join(sets)} WHERE id = ?", params)  # noqa: S608
        con.commit()
        new_row = con.execute("SELECT * FROM study_logs WHERE id = ?", (lid,)).fetchone()
    return _row_to_study_log(new_row)


def delete_study_log(db_path: Any, log_id: Any) -> bool:
    with connect(db_path) as con:
        row = con.execute("SELECT * FROM study_logs WHERE id = ?", (_to_int(log_id, 0),)).fetchone()
        if row is None:
            raise NotFoundError("学习记录不存在或已被删除")
        if row["plan_id"] is not None:
            con.execute(
                "UPDATE daily_plans SET actual_minutes = MAX(0, actual_minutes - ?), updated_at = ?"
                " WHERE id = ?",
                (row["duration_minutes"], now_str(), row["plan_id"]),
            )
        con.execute("DELETE FROM study_logs WHERE id = ?", (row["id"],))
        con.commit()
    return True


def active_dates(db_path: Any) -> set:
    """所有活跃日集合：当日有学习记录或有错题复习记录。"""
    with connect(db_path) as con:
        rows = con.execute(
            "SELECT study_date AS d FROM study_logs"
            " UNION SELECT substr(reviewed_at, 1, 10) AS d FROM mistake_reviews"
        ).fetchall()
    return {row["d"] for row in rows if row["d"]}


def compute_streak(db_path: Any, today: Any = None) -> int:
    """连续打卡天数：今日无记录但昨日有，则从昨日起往前统计。"""
    base_date = _as_date(today)
    days = active_dates(db_path)
    if base_date.isoformat() in days:
        cursor = base_date
    elif (base_date - timedelta(days=1)).isoformat() in days:
        cursor = base_date - timedelta(days=1)
    else:
        return 0
    streak = 0
    while cursor.isoformat() in days:
        streak += 1
        cursor -= timedelta(days=1)
    return streak


# ---------------------------------------------------------------------------
# 考纲进度
# ---------------------------------------------------------------------------

ROUND_KEYS = ("round1_status", "round2_status", "round3_status")
ROUND_VALUES = ("not_started", "in_progress", "done")
ROUND_LABELS = {"round1_status": "基础轮", "round2_status": "强化轮", "round3_status": "真题冲刺轮"}


def _row_to_syllabus(row: sqlite3.Row) -> Dict[str, Any]:
    data = {key: row[key] for key in row.keys()}
    data["exam_scopes"] = _json_loads(data.get("exam_scopes"), [])
    data["scope_labels"] = [EXAM_TYPE_LABELS.get(item, item) for item in data["exam_scopes"]]
    return data


def list_syllabus(db_path: Any, *, exam_type: Optional[str] = None, show_all: bool = False) -> Dict[str, Any]:
    with connect(db_path) as con:
        settings = _read_settings(con)
        current = exam_type or settings.get("exam_type") or "math1"
        if current not in EXAM_TYPES:
            raise ValidationError("考卷类型非法")
        rows = con.execute(
            "SELECT s.*,"
            " (SELECT COUNT(*) FROM mistakes m WHERE m.subject = s.subject AND m.chapter = s.chapter)"
            "   AS mistake_total,"
            " (SELECT COUNT(*) FROM mistakes m WHERE m.subject = s.subject AND m.chapter = s.chapter"
            "   AND m.mastery_status = 'unmastered') AS unmastered_count,"
            " (SELECT COUNT(*) FROM mistakes m WHERE m.subject = s.subject AND m.chapter = s.chapter"
            "   AND m.next_review_date <= date('now', 'localtime')) AS due_count"
            " FROM syllabus_progress s ORDER BY s.sort_order ASC, s.id ASC"
        ).fetchall()

    items = []
    for row in rows:
        item = _row_to_syllabus(row)
        if not show_all and current not in item["exam_scopes"]:
            continue
        items.append(item)

    summary = {"exam_type": current, "total": len(items), "by_subject": [], "rounds": {}}
    for key in ROUND_KEYS:
        done = sum(1 for item in items if item[key] == "done")
        in_progress = sum(1 for item in items if item[key] == "in_progress")
        summary["rounds"][key] = {
            "label": ROUND_LABELS[key],
            "done": done,
            "in_progress": in_progress,
            "total": len(items),
            "percent": round(done * 100 / len(items)) if items else 0,
        }
    for subject in SUBJECTS:
        group = [item for item in items if item["subject"] == subject]
        if not group:
            continue
        entry = {
            "subject": subject,
            "total": len(group),
            "avg_mastery": round(sum(int(item["mastery_percent"]) for item in group) / len(group)),
            "mistake_total": sum(int(item["mistake_total"]) for item in group),
            "unmastered_count": sum(int(item["unmastered_count"]) for item in group),
        }
        for key in ROUND_KEYS:
            entry[key] = sum(1 for item in group if item[key] == "done")
            entry[key + "_percent"] = round(entry[key] * 100 / len(group))
        summary["by_subject"].append(entry)
    summary["avg_mastery"] = (
        round(sum(int(item["mastery_percent"]) for item in items) / len(items)) if items else 0
    )
    return {"exam_type": current, "items": items, "summary": summary}


def update_syllabus(db_path: Any, item_id: Any, data: Any) -> Dict[str, Any]:
    if not isinstance(data, dict):
        raise ValidationError("请求体应为 JSON 对象")
    cleaned: Dict[str, Any] = {}
    for key in ROUND_KEYS:
        if key in data:
            cleaned[key] = _clean_choice(data.get(key), ROUND_VALUES, ROUND_LABELS[key])
    if "mastery_percent" in data:
        cleaned["mastery_percent"] = _clean_int(data.get("mastery_percent"), "自评掌握度", 0, 100)
    if "note" in data:
        cleaned["note"] = _clean_text(data.get("note"), "章节笔记", 2000)
    if not cleaned:
        raise ValidationError("没有需要更新的字段")

    stamp = now_str()
    with connect(db_path) as con:
        row = con.execute(
            "SELECT id FROM syllabus_progress WHERE id = ?", (_to_int(item_id, 0),)
        ).fetchone()
        if row is None:
            raise NotFoundError("考纲章节不存在")
        sid = row["id"]
        sets = [f"{key} = ?" for key in cleaned]
        sets.append("updated_at = ?")
        params = list(cleaned.values()) + [stamp, sid]
        con.execute(f"UPDATE syllabus_progress SET {', '.join(sets)} WHERE id = ?", params)  # noqa: S608
        con.commit()
        new_row = con.execute(
            "SELECT s.*,"
            " (SELECT COUNT(*) FROM mistakes m WHERE m.subject = s.subject AND m.chapter = s.chapter)"
            "   AS mistake_total,"
            " (SELECT COUNT(*) FROM mistakes m WHERE m.subject = s.subject AND m.chapter = s.chapter"
            "   AND m.mastery_status = 'unmastered') AS unmastered_count"
            " FROM syllabus_progress s WHERE s.id = ?",
            (sid,),
        ).fetchone()
    return _row_to_syllabus(new_row)


# ---------------------------------------------------------------------------
# 仪表盘聚合
# ---------------------------------------------------------------------------

def mistakes_summary(db_path: Any, today: Any = None) -> Dict[str, Any]:
    day = today_str(today)
    with connect(db_path) as con:
        row = con.execute(
            "SELECT COUNT(*) AS total,"
            " SUM(CASE WHEN mastery_status = 'unmastered' THEN 1 ELSE 0 END) AS unmastered,"
            " SUM(CASE WHEN mastery_status = 'reviewing' THEN 1 ELSE 0 END) AS reviewing,"
            " SUM(CASE WHEN mastery_status = 'mastered' THEN 1 ELSE 0 END) AS mastered,"
            " SUM(CASE WHEN next_review_date <= ? THEN 1 ELSE 0 END) AS due,"
            " SUM(CASE WHEN next_review_date < ? THEN 1 ELSE 0 END) AS overdue,"
            " SUM(CASE WHEN next_review_date = ? THEN 1 ELSE 0 END) AS due_today,"
            " SUM(is_starred) AS starred"
            " FROM mistakes",
            (day, day, day),
        ).fetchone()
    return {
        "total": int(row["total"] or 0),
        "unmastered": int(row["unmastered"] or 0),
        "reviewing": int(row["reviewing"] or 0),
        "mastered": int(row["mastered"] or 0),
        "due": int(row["due"] or 0),
        "due_today": int(row["due_today"] or 0),
        "overdue": int(row["overdue"] or 0),
        "starred": int(row["starred"] or 0),
    }


def daily_trend(db_path: Any, *, days: int = DEFAULT_TREND_RANGE, end_date: Any = None, today: Any = None) -> List[Dict[str, Any]]:
    anchor = _as_date(end_date or today)
    span = days if days in TREND_RANGES else DEFAULT_TREND_RANGE
    start_day = (anchor - timedelta(days=span - 1)).isoformat()
    end_day = anchor.isoformat()

    with connect(db_path) as con:
        study_rows = con.execute(
            "SELECT study_date AS d, SUM(duration_minutes) AS m, SUM(problem_count) AS p"
            " FROM study_logs WHERE study_date BETWEEN ? AND ? GROUP BY study_date",
            (start_day, end_day),
        ).fetchall()
        review_rows = con.execute(
            "SELECT substr(reviewed_at, 1, 10) AS d, COUNT(*) AS n, SUM(spent_minutes) AS m,"
            " SUM(CASE WHEN study_log_id IS NULL THEN spent_minutes ELSE 0 END) AS unlinked"
            " FROM mistake_reviews WHERE substr(reviewed_at, 1, 10) BETWEEN ? AND ?"
            " GROUP BY substr(reviewed_at, 1, 10)",
            (start_day, end_day),
        ).fetchall()
        plan_rows = con.execute(
            "SELECT plan_date AS d, COUNT(*) AS total,"
            " SUM(CASE WHEN status = 'done' THEN 1 ELSE 0 END) AS done"
            " FROM daily_plans WHERE plan_date BETWEEN ? AND ? GROUP BY plan_date",
            (start_day, end_day),
        ).fetchall()

    study = {row["d"]: row for row in study_rows}
    reviews = {row["d"]: row for row in review_rows}
    plans = {row["d"]: row for row in plan_rows}

    trend = []
    for offset in range(span):
        current = (anchor - timedelta(days=span - 1 - offset)).isoformat()
        study_row = study.get(current)
        review_row = reviews.get(current)
        plan_row = plans.get(current)
        trend.append({
            "date": current,
            "label": current[5:].replace("-", "/"),
            # 与总览同口径：已联动学习记录的复习只计一次，未联动的复习耗时补入当日学习分钟
            "study_minutes": (int(study_row["m"] or 0) if study_row else 0)
                             + (int(review_row["unlinked"] or 0) if review_row else 0),
            "problem_count": int(study_row["p"] or 0) if study_row else 0,
            "review_count": int(review_row["n"] or 0) if review_row else 0,
            "review_minutes": int(review_row["m"] or 0) if review_row else 0,
            "plan_total": int(plan_row["total"] or 0) if plan_row else 0,
            "plan_done": int(plan_row["done"] or 0) if plan_row else 0,
            "is_today": current == end_day,
        })
    return trend


def subject_breakdown(db_path: Any, *, days: int = DEFAULT_TREND_RANGE, today: Any = None) -> List[Dict[str, Any]]:
    anchor = _as_date(today)
    start_day = (anchor - timedelta(days=days - 1)).isoformat()
    with connect(db_path) as con:
        rows = con.execute(
            "SELECT subject, SUM(duration_minutes) AS minutes, SUM(problem_count) AS problems, COUNT(*) AS n"
            " FROM study_logs WHERE study_date BETWEEN ? AND ? GROUP BY subject"
            " ORDER BY minutes DESC",
            (start_day, anchor.isoformat()),
        ).fetchall()
        mistake_rows = con.execute(
            "SELECT subject, COUNT(*) AS total,"
            " SUM(CASE WHEN mastery_status = 'unmastered' THEN 1 ELSE 0 END) AS unmastered"
            " FROM mistakes GROUP BY subject"
        ).fetchall()
    mistakes = {row["subject"]: row for row in mistake_rows}
    result = []
    for row in rows:
        entry = {
            "subject": row["subject"],
            "minutes": int(row["minutes"] or 0),
            "problems": int(row["problems"] or 0),
            "log_count": int(row["n"] or 0),
        }
        related = mistakes.get(row["subject"])
        entry["mistake_total"] = int(related["total"] or 0) if related else 0
        entry["unmastered_count"] = int(related["unmastered"] or 0) if related else 0
        result.append(entry)
    total_minutes = sum(item["minutes"] for item in result) or 1
    for item in result:
        item["percent"] = round(item["minutes"] * 100 / total_minutes)
    return result


def weak_chapters(db_path: Any, *, limit: int = 5) -> List[Dict[str, Any]]:
    size = max(1, min(int(limit), 20))
    with connect(db_path) as con:
        rows = con.execute(
            "SELECT subject, chapter, COUNT(*) AS total,"
            " SUM(CASE WHEN mastery_status = 'unmastered' THEN 1 ELSE 0 END) AS unmastered,"
            " SUM(CASE WHEN mastery_status != 'mastered' THEN 1 ELSE 0 END) AS open_count,"
            " ROUND(AVG(difficulty), 1) AS avg_difficulty"
            " FROM mistakes GROUP BY subject, chapter"
            " ORDER BY unmastered DESC, open_count DESC, total DESC LIMIT ?",
            (size,),
        ).fetchall()
    return [
        {
            "subject": row["subject"],
            "chapter": row["chapter"],
            "total": int(row["total"] or 0),
            "unmastered_count": int(row["unmastered"] or 0),
            "open_count": int(row["open_count"] or 0),
            "avg_difficulty": float(row["avg_difficulty"] or 0),
        }
        for row in rows
    ]


def error_tag_stats(db_path: Any, *, limit: int = 10) -> List[Dict[str, Any]]:
    counter: Dict[str, int] = {}
    with connect(db_path) as con:
        rows = con.execute("SELECT error_tags FROM mistakes").fetchall()
    for row in rows:
        for tag in _json_loads(row["error_tags"], []):
            if isinstance(tag, str) and tag.strip():
                counter[tag.strip()] = counter.get(tag.strip(), 0) + 1
    ranked = sorted(counter.items(), key=lambda pair: (-pair[1], pair[0]))
    return [{"tag": tag, "count": count} for tag, count in ranked[: max(1, min(int(limit), 30))]]


def get_dashboard(db_path: Any, *, view_date: Any = None, days: Any = DEFAULT_TREND_RANGE, today: Any = None) -> Dict[str, Any]:
    base_date = _as_date(today)
    anchor = _as_date(view_date) if view_date else base_date
    try:
        span = int(days)
    except (TypeError, ValueError):
        raise ValidationError("统计区间非法，仅支持 7 / 14 / 30")
    if span not in TREND_RANGES:
        raise ValidationError("统计区间非法，仅支持 7 / 14 / 30")

    settings = get_settings(db_path)
    day = anchor.isoformat()
    with connect(db_path) as con:
        study_row = con.execute(
            "SELECT COALESCE(SUM(duration_minutes), 0) AS m, COALESCE(SUM(problem_count), 0) AS p"
            " FROM study_logs WHERE study_date = ?",
            (day,),
        ).fetchone()
        review_row = con.execute(
            "SELECT COUNT(*) AS n, COALESCE(SUM(spent_minutes), 0) AS m,"
            " COALESCE(SUM(CASE WHEN study_log_id IS NULL THEN spent_minutes ELSE 0 END), 0) AS unlinked"
            " FROM mistake_reviews WHERE substr(reviewed_at, 1, 10) = ?",
            (day,),
        ).fetchone()
        plan_row = con.execute(
            "SELECT COUNT(*) AS total, SUM(CASE WHEN status = 'done' THEN 1 ELSE 0 END) AS done,"
            " SUM(planned_minutes) AS planned, SUM(actual_minutes) AS actual"
            " FROM daily_plans WHERE plan_date = ?",
            (day,),
        ).fetchone()
        exam_date_raw = settings.get("exam_date") or ""

    try:
        exam_day = date.fromisoformat(exam_date_raw) if DATE_RE.match(exam_date_raw) else None
    except ValueError:
        exam_day = None
    countdown = (exam_day - base_date).days if exam_day else None

    target = int(settings.get("daily_target_minutes") or 0)
    # 已同步写入 study_logs 的复习耗时只计一次；未同步的复习耗时才额外累加
    today_minutes = int(study_row["m"] or 0) + int(review_row["unlinked"] or 0)
    plan_total = int(plan_row["total"] or 0)
    plan_done = int(plan_row["done"] or 0)

    return {
        "today": day,
        "exam_date": exam_date_raw or None,
        "exam_type": settings.get("exam_type"),
        "countdown_days": countdown,
        "today_study_minutes": today_minutes,
        "today_study_log_minutes": int(study_row["m"] or 0),
        "today_review_minutes": int(review_row["m"] or 0),
        "daily_target_minutes": target,
        "target_percent": round(today_minutes * 100 / target) if target else 0,
        "today_problem_count": int(study_row["p"] or 0),
        "today_review_count": int(review_row["n"] or 0),
        "today_plan_total": plan_total,
        "today_plan_done": plan_done,
        "today_plan_percent": round(plan_done * 100 / plan_total) if plan_total else 0,
        "today_planned_minutes": int(plan_row["planned"] or 0),
        "today_actual_minutes": int(plan_row["actual"] or 0),
        "streak_days": compute_streak(db_path, base_date),
        "mistakes_summary": mistakes_summary(db_path, base_date),
        "daily_trend": daily_trend(db_path, days=span, end_date=anchor, today=base_date),
        "subject_breakdown": subject_breakdown(db_path, days=span, today=anchor),
        "weak_chapters": weak_chapters(db_path, limit=5),
        "error_tag_stats": error_tag_stats(db_path, limit=10),
        "range": span,
    }


# ---------------------------------------------------------------------------
# 元数据 / 演示数据清理
# ---------------------------------------------------------------------------

def has_demo_data(db_path: Any) -> bool:
    with connect(db_path) as con:
        for table in ("mistakes", "daily_plans", "study_logs"):
            row = con.execute(f"SELECT 1 FROM {table} WHERE is_demo = 1 LIMIT 1").fetchone()  # noqa: S608
            if row:
                return True
    return False


def get_meta(db_path: Any, today: Any = None) -> Dict[str, Any]:
    settings = get_settings(db_path)
    return {
        "settings": settings,
        "version": APP_VERSION,
        "today": today_str(today),
        "subjects": list(SUBJECTS),
        "plan_subjects": list(PLAN_SUBJECTS),
        "chapters_by_subject": {key: list(value) for key, value in CHAPTERS_BY_SUBJECT.items()},
        "chapter_scopes": {key: list(value) for key, value in CHAPTER_SCOPES.items()},
        "error_tags": list(ERROR_TAGS),
        "question_types": list(QUESTION_TYPES),
        "activity_types": list(ACTIVITY_TYPES),
        "plan_categories": list(PLAN_CATEGORIES),
        "plan_statuses": list(PLAN_STATUSES),
        "mastery_statuses": list(MASTERY_STATUSES),
        "mastery_labels": dict(review_engine.MASTERY_LABELS),
        "result_labels": dict(review_engine.RESULT_LABELS),
        "review_intervals": list(review_engine.REVIEW_INTERVALS),
        "exam_types": list(EXAM_TYPES),
        "exam_type_labels": dict(EXAM_TYPE_LABELS),
        "themes": list(THEMES),
        "plan_templates": PLAN_TEMPLATES,
        "mistake_sorts": list(MISTAKE_SORTS),
        "trend_ranges": list(TREND_RANGES),
        "round_labels": dict(ROUND_LABELS),
        "round_values": list(ROUND_VALUES),
        "has_demo_data": has_demo_data(db_path),
        "v2_version": V2_VERSION,
        "v2_enabled": True,
        "inbox_source_types": list(INBOX_SOURCE_TYPES),
        "inbox_source_type_labels": dict(INBOX_SOURCE_TYPE_LABELS),
        "inbox_image_roles": list(INBOX_IMAGE_ROLES),
        "inbox_image_role_labels": dict(INBOX_IMAGE_ROLE_LABELS),
        "inbox_statuses": list(INBOX_STATUSES),
        "inbox_status_labels": dict(INBOX_STATUS_LABELS),
    }


def clear_demo_data(db_path: Any) -> Dict[str, int]:
    stamp = now_str()
    with connect(db_path) as con:
        mistakes = con.execute("DELETE FROM mistakes WHERE is_demo = 1").rowcount
        plans = con.execute("DELETE FROM daily_plans WHERE is_demo = 1").rowcount
        logs = con.execute("DELETE FROM study_logs WHERE is_demo = 1").rowcount
        con.execute(
            "INSERT INTO app_settings(key, value, updated_at) VALUES ('seed_status', 'cleared', ?)"
            " ON CONFLICT(key) DO UPDATE SET value = 'cleared', updated_at = excluded.updated_at",
            (stamp,),
        )
        con.commit()
    return {"cleared_mistakes": int(mistakes or 0), "cleared_plans": int(plans or 0), "cleared_logs": int(logs or 0)}


# ---------------------------------------------------------------------------
# 备份导出 / 导入
# ---------------------------------------------------------------------------

def export_backup(db_path: Any) -> Dict[str, Any]:
    payload: Dict[str, Any] = {
        "app": "math-study-workbench",
        "schema_version": SCHEMA_VERSION,
        "v2_schema_version": V2_SCHEMA_VERSION,
        "app_version": APP_VERSION,
        "v2_version": V2_VERSION,
        "exported_at": now_str(),
        "tables": {},
    }
    with connect(db_path) as con:
        con.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        for table in BACKUP_TABLES:
            rows = con.execute(f"SELECT * FROM {table}").fetchall()  # noqa: S608
            payload["tables"][table] = [
                {key: row[key] for key in row.keys()} for row in rows
            ]
    payload["counts"] = {name: len(payload["tables"][name]) for name in BACKUP_TABLES}
    return payload


def _extract_backup_tables(payload: Any) -> Dict[str, List[Dict[str, Any]]]:
    if not isinstance(payload, dict):
        raise ValidationError("备份文件应为 JSON 对象")
    version = str(payload.get("schema_version") or "").strip()
    if not version:
        raise ValidationError("备份文件缺少 schema_version 字段，无法导入")
    if version not in (SCHEMA_VERSION, V2_SCHEMA_VERSION):
        raise ValidationError(f"备份文件结构版本不兼容（文件 {version}，程序需要 {SCHEMA_VERSION}）")
    raw = payload.get("tables")
    if raw is None:
        raw = {name: payload.get(name) for name in BACKUP_TABLES if payload.get(name) is not None}
    if not isinstance(raw, dict):
        raise ValidationError("备份文件数据格式非法")
    missing = [name for name in REQUIRED_BACKUP_TABLES if name not in raw or raw[name] is None]
    if missing:
        raise ValidationError("备份文件缺少数据表：" + "、".join(missing))
    tables: Dict[str, List[Dict[str, Any]]] = {}
    for name in BACKUP_TABLES:
        rows = raw.get(name)
        if rows is None:
            tables[name] = []
            continue
        if not isinstance(rows, list):
            raise ValidationError(f"备份文件数据表 {name} 应为数组")
        for row in rows:
            if not isinstance(row, dict):
                raise ValidationError(f"备份文件数据表 {name} 的记录应为对象")
        tables[name] = rows
    return tables


def _table_columns(con: sqlite3.Connection, table: str) -> List[str]:
    return [row["name"] for row in con.execute(f"PRAGMA table_info({table})").fetchall()]  # noqa: S608


def snapshot_database(db_path: Any, backups_dir: Any = None) -> Optional[str]:
    """把当前数据库文件快照到 backups 目录，仅保留最近 10 份。返回快照文件名。"""
    source = Path(db_path)
    if not source.exists():
        return None
    target_dir = Path(backups_dir) if backups_dir else source.parent / "backups"
    target_dir.mkdir(parents=True, exist_ok=True)
    with connect(source) as con:
        con.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    name = f"workbench-{datetime.now().strftime('%Y%m%d-%H%M%S')}.db"
    candidate = target_dir / name
    index = 1
    while candidate.exists():
        candidate = target_dir / f"workbench-{datetime.now().strftime('%Y%m%d-%H%M%S')}-{index}.db"
        index += 1
    shutil.copy2(str(source), str(candidate))
    for sidecar in (f"{source.name}-wal", f"{source.name}-shm"):
        path = source.parent / sidecar
        if path.exists():
            shutil.copy2(str(path), str(candidate) + sidecar[len(source.name):])

    snapshots = sorted(target_dir.glob("workbench-*.db"), key=lambda item: item.name)
    while len(snapshots) > MAX_BACKUP_SNAPSHOTS:
        oldest = snapshots.pop(0)
        try:
            oldest.unlink()
        except OSError:
            break
        for suffix in ("-wal", "-shm"):
            extra = Path(str(oldest) + suffix)
            if extra.exists():
                try:
                    extra.unlink()
                except OSError:
                    pass
    return candidate.name


def _validate_backup_rows(tables: Dict[str, List[Dict[str, Any]]]) -> None:
    """在生成快照与写库之前校验备份内容，非法导入绝不覆盖现有库。"""

    def fail(table: str, message: str) -> None:
        raise ValidationError(f"备份文件数据表 {table} 非法：{message}")

    def int_in(row: Dict[str, Any], key: str, low: int, high: int, table: str) -> None:
        value = row.get(key)
        if isinstance(value, bool) or not isinstance(value, int) or value < low or value > high:
            fail(table, f"{key} 应为 {low}~{high} 的整数")

    def choice_in(row: Dict[str, Any], key: str, allowed: Sequence[str], table: str) -> None:
        if row.get(key) not in allowed:
            fail(table, f"{key} 取值非法")

    def date_in(row: Dict[str, Any], key: str, table: str) -> None:
        value = row.get(key)
        if not isinstance(value, str) or not DATE_RE.match(value):
            fail(table, f"{key} 应为 YYYY-MM-DD")

    for row in tables.get("mistakes") or []:
        for key in ("title", "chapter", "stem"):
            if not isinstance(row.get(key), str) or not row[key].strip():
                fail("mistakes", f"{key} 缺失")
        choice_in(row, "subject", SUBJECTS, "mistakes")
        choice_in(row, "question_type", QUESTION_TYPES, "mistakes")
        choice_in(row, "mastery_status", MASTERY_STATUSES, "mistakes")
        int_in(row, "difficulty", 1, 5, "mistakes")
        int_in(row, "review_stage", 0, review_engine.MAX_STAGE, "mistakes")
        date_in(row, "next_review_date", "mistakes")
        images = row.get("images")
        if isinstance(images, str):
            images = _json_loads(images, [])
        if not isinstance(images, list):
            fail("mistakes", "images 应为数组")
        for image in images:
            url = image.get("url") if isinstance(image, dict) else None
            if not isinstance(url, str) or not UPLOAD_URL_RE.match(url):
                fail("mistakes", "images 含非本系统上传的图片地址")
        tags = row.get("error_tags")
        if isinstance(tags, str):
            tags = _json_loads(tags, [])
        if not isinstance(tags, list) or any(not isinstance(tag, str) for tag in tags):
            fail("mistakes", "error_tags 应为字符串数组")

    for row in tables.get("mistake_reviews") or []:
        choice_in(row, "result", VALID_RESULTS, "mistake_reviews")
        choice_in(row, "prev_status", MASTERY_STATUSES, "mistake_reviews")
        choice_in(row, "new_status", MASTERY_STATUSES, "mistake_reviews")
        int_in(row, "spent_minutes", 0, 100000, "mistake_reviews")
        log_id = row.get("study_log_id")
        if log_id is not None and (isinstance(log_id, bool) or not isinstance(log_id, int)):
            fail("mistake_reviews", "study_log_id 应为整数或 null")

    for row in tables.get("daily_plans") or []:
        date_in(row, "plan_date", "daily_plans")
        if not isinstance(row.get("title"), str) or not row["title"].strip():
            fail("daily_plans", "title 缺失")
        choice_in(row, "subject", PLAN_SUBJECTS, "daily_plans")
        choice_in(row, "category", PLAN_CATEGORIES, "daily_plans")
        choice_in(row, "status", PLAN_STATUSES, "daily_plans")
        int_in(row, "priority", 1, 3, "daily_plans")
        int_in(row, "planned_minutes", 0, 100000, "daily_plans")
        int_in(row, "actual_minutes", 0, 100000, "daily_plans")

    for row in tables.get("study_logs") or []:
        date_in(row, "study_date", "study_logs")
        choice_in(row, "subject", PLAN_SUBJECTS, "study_logs")
        choice_in(row, "activity_type", ACTIVITY_TYPES, "study_logs")
        int_in(row, "duration_minutes", 1, 1440, "study_logs")
        int_in(row, "problem_count", 0, 100000, "study_logs")
        int_in(row, "efficiency", 1, 5, "study_logs")

    for row in tables.get("syllabus_progress") or []:
        choice_in(row, "subject", SUBJECTS, "syllabus_progress")
        for key in ROUND_KEYS:
            choice_in(row, key, ROUND_VALUES, "syllabus_progress")
        int_in(row, "mastery_percent", 0, 100, "syllabus_progress")

    for row in tables.get("inbox_items") or []:
        choice_in(row, "origin", INBOX_ORIGINS, "inbox_items")
        choice_in(row, "source_type", INBOX_SOURCE_TYPES, "inbox_items")
        choice_in(row, "status", INBOX_STATUSES, "inbox_items")
        images = row.get("images")
        if isinstance(images, str):
            images = _json_loads(images, None)
        if not isinstance(images, list):
            fail("inbox_items", "images 应为数组")
        for image in images:
            url = image.get("url") if isinstance(image, dict) else None
            if not isinstance(url, str) or not UPLOAD_URL_RE.match(url):
                fail("inbox_items", "images 含非本系统上传的图片地址")
        imported_ids = row.get("imported_mistake_ids")
        if isinstance(imported_ids, str):
            imported_ids = _json_loads(imported_ids, None)
        if imported_ids is not None and (
            not isinstance(imported_ids, list)
            or any(isinstance(mid, bool) or not isinstance(mid, int) for mid in imported_ids)
        ):
            fail("inbox_items", "imported_mistake_ids 应为整数数组")
        draft = row.get("ai_draft")
        if isinstance(draft, str) and draft.strip():
            draft = _json_loads(draft, "__invalid__")
        if draft is not None and draft != "" and not isinstance(draft, dict):
            fail("inbox_items", "ai_draft 应为对象或 null")

    for row in tables.get("ai_settings") or []:
        if "api_key" in row or "secret" in row:
            fail("ai_settings", "备份不得包含明文密钥字段")
        base_url = str(row.get("base_url") or "").strip()
        if base_url and not (base_url.startswith("http://") or base_url.startswith("https://")):
            fail("ai_settings", "base_url 必须以 http:// 或 https:// 开头")
        int_in(row, "timeout_sec", 5, 300, "ai_settings")
        int_in(row, "max_retries", 0, 3, "ai_settings")
        int_in(row, "daily_call_limit", 0, 5000, "ai_settings")

    for row in tables.get("ai_usage_logs") or []:
        choice_in(row, "action", AI_USAGE_ACTIONS, "ai_usage_logs")
        choice_in(row, "status", AI_USAGE_STATUSES, "ai_usage_logs")
        for num_key in ("latency_ms", "prompt_tokens", "completion_tokens", "total_tokens"):
            int_in(row, num_key, 0, 100000000, "ai_usage_logs")


def import_backup(db_path: Any, payload: Any, backups_dir: Any = None) -> Dict[str, Any]:
    tables = _extract_backup_tables(payload)
    _validate_backup_rows(tables)
    snapshot_name = snapshot_database(db_path, backups_dir)
    stamp = now_str()

    with connect(db_path) as con:
        try:
            con.execute("BEGIN")
            for table in BACKUP_DELETE_ORDER:
                con.execute(f"DELETE FROM {table}")  # noqa: S608
            for table in BACKUP_INSERT_ORDER:
                rows = tables.get(table) or []
                if not rows:
                    continue
                columns = _table_columns(con, table)
                for row in rows:
                    fields = [key for key in row.keys() if key in columns]
                    if not fields:
                        raise ValidationError(f"备份文件数据表 {table} 无有效字段")
                    placeholders = ", ".join("?" for _ in fields)
                    con.execute(
                        f"INSERT INTO {table} ({', '.join(fields)}) VALUES ({placeholders})",  # noqa: S608
                        [row[key] for key in fields],
                    )
            if not tables.get("schema_meta"):
                con.execute(
                    "INSERT OR REPLACE INTO schema_meta(key, value) VALUES ('schema_version', ?)",
                    (SCHEMA_VERSION,),
                )
            if not any(row.get("key") == "seed_status" for row in tables.get("app_settings") or []):
                con.execute(
                    "INSERT OR REPLACE INTO app_settings(key, value, updated_at)"
                    " VALUES ('seed_status', 'cleared', ?)",
                    (stamp,),
                )
            _ensure_ai_settings(con, stamp)
            con.execute(
                "INSERT OR REPLACE INTO schema_meta(key, value) VALUES ('v2_schema_version', ?)",
                (V2_SCHEMA_VERSION,),
            )
            con.commit()
        except sqlite3.Error as exc:
            con.rollback()
            raise ValidationError(f"备份内容违反数据库约束，已回滚且未改动现有数据：{exc}") from exc
        except Exception:
            con.rollback()
            raise

        counts = {
            table: con.execute(f"SELECT COUNT(*) AS n FROM {table}").fetchone()["n"]  # noqa: S608
            for table in BACKUP_TABLES
        }
    return {"restored": True, "backup_snapshot": snapshot_name, "counts": counts, "restored_at": stamp}


def restore_from_snapshot(db_path: Any, snapshot_path: Any) -> None:
    """测试与故障恢复用：把快照文件复制回主库位置。"""
    source = Path(snapshot_path)
    if not source.exists():
        raise NotFoundError("快照文件不存在")
    target = Path(db_path)
    with connect(target) as con:
        con.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    for suffix in ("", "-wal", "-shm"):
        stale = Path(str(target) + suffix)
        if stale.exists():
            stale.unlink()
    shutil.copy2(str(source), str(target))


# ---------------------------------------------------------------------------
# V2：AI 中转配置与调用统计（不含明文密钥）
# ---------------------------------------------------------------------------

def _row_to_ai_settings(row: Optional[sqlite3.Row]) -> Dict[str, Any]:
    if row is None:
        return {
            "enabled": False,
            "base_url": "",
            "vision_model": "",
            "reasoning_model": "",
            "use_reasoning_model": False,
            "timeout_sec": 60,
            "max_retries": 1,
            "daily_call_limit": 50,
            "custom_prompt": "",
            "updated_at": "",
        }
    return {
        "enabled": bool(row["enabled"]),
        "base_url": row["base_url"] or "",
        "vision_model": row["vision_model"] or "",
        "reasoning_model": row["reasoning_model"] or "",
        "use_reasoning_model": bool(row["use_reasoning_model"]),
        "timeout_sec": int(row["timeout_sec"]),
        "max_retries": int(row["max_retries"]),
        "daily_call_limit": int(row["daily_call_limit"]),
        "custom_prompt": row["custom_prompt"] or "",
        "updated_at": row["updated_at"] or "",
    }


def get_ai_settings(db_path: Any) -> Dict[str, Any]:
    with connect(db_path) as con:
        row = con.execute("SELECT * FROM ai_settings WHERE id = 1").fetchone()
        if row is None:
            _ensure_ai_settings(con, now_str())
            con.commit()
            row = con.execute("SELECT * FROM ai_settings WHERE id = 1").fetchone()
    return _row_to_ai_settings(row)


def update_ai_settings(db_path: Any, patch: Any) -> Dict[str, Any]:
    if not isinstance(patch, dict):
        raise ValidationError("请求体应为 JSON 对象")
    updates: Dict[str, Any] = {}
    if "enabled" in patch:
        updates["enabled"] = _to_bool_flag(patch.get("enabled"))
    if "base_url" in patch:
        url = _clean_text(patch.get("base_url"), "中转接口地址", 500)
        if url and not (url.startswith("http://") or url.startswith("https://")):
            raise ValidationError("中转接口地址必须以 http:// 或 https:// 开头")
        updates["base_url"] = url.rstrip("/")
    if "vision_model" in patch:
        updates["vision_model"] = _clean_text(patch.get("vision_model"), "视觉模型名称", 160)
    if "reasoning_model" in patch:
        updates["reasoning_model"] = _clean_text(patch.get("reasoning_model"), "推理模型名称", 160)
    if "use_reasoning_model" in patch:
        updates["use_reasoning_model"] = _to_bool_flag(patch.get("use_reasoning_model"))
    if "timeout_sec" in patch:
        updates["timeout_sec"] = _clean_int(patch.get("timeout_sec"), "请求超时秒数", 5, 300)
    if "max_retries" in patch:
        updates["max_retries"] = _clean_int(patch.get("max_retries"), "最大重试次数", 0, 3)
    if "daily_call_limit" in patch:
        updates["daily_call_limit"] = _clean_int(patch.get("daily_call_limit"), "每日调用上限", 0, 5000)
    if "custom_prompt" in patch:
        updates["custom_prompt"] = _clean_text(patch.get("custom_prompt"), "附加提示词", 4000)

    stamp = now_str()
    with connect(db_path) as con:
        _ensure_ai_settings(con, stamp)
        if updates:
            sets = [f"{key} = ?" for key in updates] + ["updated_at = ?"]
            params = list(updates.values()) + [stamp]
            con.execute(f"UPDATE ai_settings SET {', '.join(sets)} WHERE id = 1", params)  # noqa: S608
        con.commit()
        row = con.execute("SELECT * FROM ai_settings WHERE id = 1").fetchone()
    return _row_to_ai_settings(row)


def record_ai_usage(
    db_path: Any,
    *,
    action: str,
    model: str = "",
    status: str = "success",
    inbox_item_id: Optional[int] = None,
    latency_ms: int = 0,
    prompt_tokens: int = 0,
    completion_tokens: int = 0,
    total_tokens: int = 0,
    error_code: str = "",
    error_message: str = "",
    created_at: Optional[str] = None,
) -> Dict[str, Any]:
    act = _clean_choice(action, AI_USAGE_ACTIONS, "调用类型")
    st = _clean_choice(status, AI_USAGE_STATUSES, "调用状态")
    stamp = created_at or now_str()
    with connect(db_path) as con:
        cur = con.execute(
            "INSERT INTO ai_usage_logs"
            "(action, inbox_item_id, model, status, latency_ms, prompt_tokens,"
            " completion_tokens, total_tokens, error_code, error_message, created_at)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (
                act,
                int(inbox_item_id) if inbox_item_id else None,
                str(model or "")[:160],
                st,
                max(0, int(latency_ms or 0)),
                max(0, int(prompt_tokens or 0)),
                max(0, int(completion_tokens or 0)),
                max(0, int(total_tokens or 0)),
                str(error_code or "")[:64],
                str(error_message or "")[:500],
                stamp,
            ),
        )
        new_id = cur.lastrowid
        con.commit()
        row = con.execute("SELECT * FROM ai_usage_logs WHERE id = ?", (new_id,)).fetchone()
    return {key: row[key] for key in row.keys()}


def count_today_ai_analyze_calls(db_path: Any, today: Any = None) -> int:
    day = today_str(today)
    with connect(db_path) as con:
        row = con.execute(
            "SELECT COUNT(*) AS n FROM ai_usage_logs"
            " WHERE substr(created_at, 1, 10) = ? AND action IN ('analyze', 'vision', 'reasoning')",
            (day,),
        ).fetchone()
    return int(row["n"] or 0) if row else 0


def get_ai_usage_summary(db_path: Any, *, days: Any = 7, today: Any = None, limit: int = 50) -> Dict[str, Any]:
    span = _clean_int(days, "统计天数", 1, 90, default=7)
    base_date = _as_date(today)
    day = base_date.isoformat()
    start_day = (base_date - timedelta(days=span - 1)).isoformat()
    cfg = get_ai_settings(db_path)
    limit_val = int(cfg["daily_call_limit"])

    with connect(db_path) as con:
        today_row = con.execute(
            "SELECT COUNT(*) AS calls,"
            " SUM(CASE WHEN action = 'test' THEN 1 ELSE 0 END) AS test_calls,"
            " SUM(CASE WHEN action IN ('analyze', 'vision', 'reasoning') THEN 1 ELSE 0 END) AS analyze_calls,"
            " SUM(CASE WHEN status = 'success' THEN 1 ELSE 0 END) AS ok_cnt,"
            " SUM(CASE WHEN status = 'failed' THEN 1 ELSE 0 END) AS fail_cnt,"
            " COALESCE(SUM(total_tokens), 0) AS tokens"
            " FROM ai_usage_logs WHERE substr(created_at, 1, 10) = ?",
            (day,),
        ).fetchone()
        range_row = con.execute(
            "SELECT COUNT(*) AS calls, COALESCE(SUM(total_tokens), 0) AS tokens"
            " FROM ai_usage_logs WHERE substr(created_at, 1, 10) BETWEEN ? AND ?",
            (start_day, day),
        ).fetchone()
        recent_rows = con.execute(
            "SELECT * FROM ai_usage_logs ORDER BY created_at DESC, id DESC LIMIT ?",
            (max(1, min(int(limit), 100)),),
        ).fetchall()

    today_analyze = int(today_row["analyze_calls"] or 0)
    remaining = max(0, limit_val - today_analyze) if limit_val > 0 else None
    return {
        "summary": {
            "today": day,
            "days": span,
            "today_calls": int(today_row["calls"] or 0),
            "today_test_calls": int(today_row["test_calls"] or 0),
            "today_analyze_calls": today_analyze,
            "today_success": int(today_row["ok_cnt"] or 0),
            "today_failed": int(today_row["fail_cnt"] or 0),
            "today_tokens": int(today_row["tokens"] or 0),
            "daily_call_limit": limit_val,
            "remaining_today": remaining,
            "total_calls": int(range_row["calls"] or 0),
            "total_tokens": int(range_row["tokens"] or 0),
        },
        "recent": [{key: row[key] for key in row.keys()} for row in recent_rows],
    }


# ---------------------------------------------------------------------------
# V2：收件箱素材、AI 草稿与确认入库
# ---------------------------------------------------------------------------

def _clean_inbox_images(value: Any, *, allowed_urls: Optional[set] = None) -> List[Dict[str, str]]:
    if value is None:
        return []
    if isinstance(value, str):
        try:
            parsed = json.loads(value)
        except ValueError as exc:
            raise ValidationError("收件箱图片附件格式非法") from exc
    else:
        parsed = value
    if not isinstance(parsed, list):
        raise ValidationError("图片附件应为数组")
    images: List[Dict[str, str]] = []
    for item in parsed:
        if not isinstance(item, dict):
            raise ValidationError("图片附件项应为对象")
        url = str(item.get("url") or "").strip()
        if not url:
            continue
        if not UPLOAD_URL_RE.match(url):
            raise ValidationError("图片地址非法，仅支持本系统上传的 /uploads/ 图片")
        if allowed_urls is not None and url not in allowed_urls:
            raise ValidationError("存在不属于当前设备的图片地址，已拒绝提交")
        caption = str(item.get("caption") or "").strip()
        if len(caption) > 120:
            raise ValidationError("图注最多 120 字")
        role_raw = str(item.get("role") or "question").strip() or "question"
        if role_raw not in INBOX_IMAGE_ROLES:
            raise ValidationError("图片角色非法，仅支持：" + "、".join(INBOX_IMAGE_ROLES))
        images.append({"url": url, "caption": caption, "role": role_raw})
        if len(images) > 9:
            raise ValidationError("单条素材最多上传 9 张图片")
    return images


def _clean_str_list_field(value: Any, label: str, max_items: int = 12, max_len: int = 2000) -> List[str]:
    if value is None:
        return []
    if isinstance(value, str):
        items = [part.strip() for part in value.splitlines() if part.strip()]
    elif isinstance(value, list):
        items = []
        for entry in value:
            if not isinstance(entry, str):
                raise ValidationError(f"{label}每项应为文本")
            text = entry.strip()
            if text:
                items.append(text)
    else:
        raise ValidationError(f"{label}应为数组或文本")
    if len(items) > max_items:
        items = items[:max_items]
    return [item[:max_len] for item in items]


_AUTO_SECTION_SPLIT_RE = re.compile(
    r"(?:^|\n\n)(【(?:错因剖析|分步推导|参考答案|同类变式|待人工核对疑点)】\n)"
)


def _auto_block_matches_ref(heading: str, body: str, ref: Dict[str, Any]) -> bool:
    body_norm = _norm_ws(body)
    if not body_norm:
        return False
    if heading == "错因剖析":
        return _norm_ws(ref.get("error_analysis") or "") == body_norm
    if heading == "分步推导":
        return _norm_ws(ref.get("derivation") or "") == body_norm
    if heading == "参考答案":
        return _norm_ws(ref.get("final_answer") or "") == body_norm
    if heading in ("同类变式", "待人工核对疑点"):
        field = "variants" if heading == "同类变式" else "doubts"
        ref_items = {_norm_ws(x) for x in _clean_str_list_field(ref.get(field), heading) if _norm_ws(x)}
        if not ref_items:
            return False
        bullets = []
        for line in str(body or "").splitlines():
            s = line.strip()
            if not s:
                continue
            s = re.sub(r"^[-•·]\s*", "", s)
            if s:
                bullets.append(_norm_ws(s))
        return bool(bullets) and all(b in ref_items for b in bullets)
    return False


def _extract_draft_ref(q: Any) -> Optional[Dict[str, Any]]:
    if not isinstance(q, dict):
        return None
    ref: Dict[str, Any] = {}
    for key in ("error_analysis", "derivation", "final_answer"):
        val = str(q.get(key) or "").strip()
        if val:
            ref[key] = val[:4000]
    for key, label in (("variants", "同类变式"), ("doubts", "待人工核对疑点")):
        items = _clean_str_list_field(q.get(key), label)
        if items:
            ref[key] = items
    return ref or None


def _collect_draft_refs(draft: Any) -> List[Dict[str, Any]]:
    if not isinstance(draft, dict):
        return []
    refs: List[Dict[str, Any]] = []
    seen: set = set()
    candidates: List[Any] = []
    if isinstance(draft.get("questions"), list):
        candidates.extend(draft["questions"])
    if isinstance(draft.get("_prev_refs"), list):
        candidates.extend(draft["_prev_refs"])
    for item in candidates:
        ref = _extract_draft_ref(item)
        if not ref:
            continue
        sig = json.dumps(ref, ensure_ascii=False, sort_keys=True)
        if sig in seen:
            continue
        seen.add(sig)
        refs.append(ref)
        if len(refs) >= 24:
            break
    return refs


def strip_auto_composed_solution(
    solution: Any,
    *,
    current_question: Optional[Dict[str, Any]] = None,
    prev_questions: Optional[Sequence[Dict[str, Any]]] = None,
) -> str:
    """去除旧版自动拼装的解析段落（对照当前/原草稿各独立字段），保留用户真实填写的解法。"""
    text = str(solution or "").replace("\r\n", "\n").replace("\r", "\n").strip()
    if not text:
        return ""
    refs = [q for q in ([current_question] + list(prev_questions or [])) if isinstance(q, dict)]
    if not refs:
        return text[:20000]

    parts = _AUTO_SECTION_SPLIT_RE.split(text)
    if len(parts) <= 1:
        return text[:20000]

    kept: List[str] = []
    head = parts[0].strip()
    if head:
        kept.append(head)
    i = 1
    while i + 1 < len(parts):
        hdr = parts[i]
        body = parts[i + 1]
        i += 2
        heading = hdr.strip()[1:-1]
        clean_body = body.strip()
        if any(_auto_block_matches_ref(heading, clean_body, ref) for ref in refs):
            continue
        if clean_body:
            kept.append(f"【{heading}】\n{clean_body}")
    return "\n\n".join(kept).strip()[:20000]


def _clean_ai_draft(value: Any, *, prev_questions: Optional[Sequence[Dict[str, Any]]] = None) -> Optional[Dict[str, Any]]:
    if value is None or value == "":
        return None
    if isinstance(value, str):
        try:
            parsed = json.loads(value)
        except ValueError as exc:
            raise ValidationError("AI 草稿 JSON 格式非法") from exc
    elif isinstance(value, dict):
        parsed = value
    else:
        raise ValidationError("ai_draft 应为对象或 null")

    raw_questions = parsed.get("questions")
    if raw_questions is None:
        raw_questions = []
    if not isinstance(raw_questions, list):
        raise ValidationError("ai_draft.questions 应为数组")
    if len(raw_questions) > 20:
        raise ValidationError("单条素材最多拆出 20 道题")

    cleaned_questions: List[Dict[str, Any]] = []
    for idx, q in enumerate(raw_questions, start=1):
        if not isinstance(q, dict):
            raise ValidationError(f"ai_draft.questions[{idx - 1}] 应为对象")
        subject = str(q.get("subject") or "高等数学").strip()
        if subject not in SUBJECTS:
            subject = "高等数学"
        qtype = str(q.get("question_type") or "解答题").strip()
        if qtype not in QUESTION_TYPES:
            qtype = "解答题"
        try:
            diff = int(q.get("difficulty") or 3)
        except (TypeError, ValueError):
            diff = 3
        diff = max(1, min(5, diff))
        img_indices = []
        raw_idx = q.get("image_indices")
        if isinstance(raw_idx, list):
            for i in raw_idx:
                if isinstance(i, int) and not isinstance(i, bool) and 0 <= i < 9 and i not in img_indices:
                    img_indices.append(i)
        confidence = str(q.get("confidence") or "medium").strip().lower()
        if confidence not in ("high", "medium", "low"):
            confidence = "medium"
        entry = {
            "title": str(q.get("title") or "").strip()[:120],
            "subject": subject,
            "chapter": str(q.get("chapter") or "").strip()[:80],
            "question_type": qtype,
            "source": str(q.get("source") or "").strip()[:120],
            "difficulty": diff,
            "stem": str(q.get("stem") or "").strip()[:20000],
            "wrong_attempt": str(q.get("wrong_attempt") or "").strip()[:20000],
            "error_analysis": str(q.get("error_analysis") or "").strip()[:4000],
            "error_tags": _clean_tags(q.get("error_tags") or []),
            "derivation": str(q.get("derivation") or "").strip()[:20000],
            "final_answer": str(q.get("final_answer") or "").strip()[:4000],
            "solution": str(q.get("solution") or "").strip()[:20000],
            "key_takeaway": str(q.get("key_takeaway") or "").strip()[:4000],
            "variants": _clean_str_list_field(q.get("variants"), "变式拓展"),
            "doubts": _clean_str_list_field(q.get("doubts"), "待人工核对疑点"),
            "confidence": confidence,
            "image_indices": img_indices,
        }
        entry["solution"] = strip_auto_composed_solution(
            entry["solution"],
            current_question=entry,
            prev_questions=prev_questions,
        )
        cleaned_questions.append(entry)

    return {
        "version": int(parsed.get("version") or 2),
        "mode": str(parsed.get("mode") or "auto").strip() or "auto",
        "summary": str(parsed.get("summary") or "").strip()[:500],
        "questions": cleaned_questions,
    }


def _norm_ws(text: str) -> str:
    return re.sub(r"\s+", "", str(text or ""))


def _text_contains(haystack: str, needle: str) -> bool:
    clean_needle = str(needle or "").strip()
    if not clean_needle:
        return True
    if clean_needle in haystack:
        return True
    compact_needle = _norm_ws(clean_needle)
    return bool(compact_needle) and compact_needle in _norm_ws(haystack)


def merge_solution_with_analysis(question: Dict[str, Any]) -> str:
    """合并 solution 与错因剖析、分步推导、参考答案、变式拓展、待核对疑点（去重且不丢失）。"""
    base = str(question.get("solution") or "").strip()
    sections: List[str] = [base] if base else []
    acc = base

    def append_if_missing(heading: str, body: str) -> None:
        nonlocal acc
        text = str(body or "").strip()
        if not text or _text_contains(acc, text):
            return
        block = f"【{heading}】\n{text}"
        sections.append(block)
        acc = (acc + "\n\n" + block) if acc else block

    append_if_missing("错因剖析", str(question.get("error_analysis") or ""))
    append_if_missing("分步推导", str(question.get("derivation") or ""))
    append_if_missing("参考答案", str(question.get("final_answer") or ""))

    variants = [v for v in _clean_str_list_field(question.get("variants"), "变式拓展") if not _text_contains(acc, v)]
    if variants:
        v_block = "【同类变式】\n" + "\n".join(f"- {v}" for v in variants)
        sections.append(v_block)
        acc = (acc + "\n\n" + v_block) if acc else v_block

    doubts = [d for d in _clean_str_list_field(question.get("doubts"), "疑点") if not _text_contains(acc, d)]
    if doubts:
        d_block = "【待人工核对疑点】\n" + "\n".join(f"- {d}" for d in doubts)
        sections.append(d_block)
        acc = (acc + "\n\n" + d_block) if acc else d_block

    return "\n\n".join(sections)[:20000]


def compose_solution_from_draft(question: Dict[str, Any]) -> str:
    """把 AI 草稿中的错因分析、分步推导、最终答案、变式与疑点组合成 V1 solution 文本。"""
    return merge_solution_with_analysis(dict(question, solution=""))


def _row_to_inbox_item(row: sqlite3.Row) -> Dict[str, Any]:
    data = {key: row[key] for key in row.keys()}
    data["images"] = _json_loads(data.get("images"), [])
    raw_draft = _json_loads(data.get("ai_draft"), None) if data.get("ai_draft") else None
    if isinstance(raw_draft, dict):
        prev_refs = raw_draft.get("_prev_refs") if isinstance(raw_draft.get("_prev_refs"), list) else None
        clean_draft = {k: v for k, v in raw_draft.items() if k != "_prev_refs"}
        if isinstance(clean_draft.get("questions"), list):
            clean_qs: List[Dict[str, Any]] = []
            for q in clean_draft["questions"]:
                if isinstance(q, dict):
                    q_copy = dict(q)
                    q_copy["solution"] = strip_auto_composed_solution(
                        q_copy.get("solution") or "",
                        current_question=q_copy,
                        prev_questions=prev_refs,
                    )
                    clean_qs.append(q_copy)
                else:
                    clean_qs.append(q)
            clean_draft["questions"] = clean_qs
        raw_draft = clean_draft
    data["ai_draft"] = raw_draft
    data["imported_mistake_ids"] = _json_loads(data.get("imported_mistake_ids"), [])
    data["source_type_label"] = INBOX_SOURCE_TYPE_LABELS.get(data.get("source_type"), data.get("source_type"))
    data["status_label"] = INBOX_STATUS_LABELS.get(data.get("status"), data.get("status"))
    return data


def _prepare_inbox_create(
    data: Any,
    *,
    origin: str = "desktop",
    origin_device_id: str = "",
    origin_device_name: str = "",
    allowed_urls: Optional[set] = None,
) -> Dict[str, Any]:
    if not isinstance(data, dict):
        raise ValidationError("请求体应为 JSON 对象")
    orig = _clean_choice(origin, INBOX_ORIGINS, "来源端", default="desktop")
    source_type = _clean_choice(data.get("source_type"), INBOX_SOURCE_TYPES, "素材类型", default="paper")
    title = _clean_text(data.get("title"), "素材标题", 120)
    subject_hint = ""
    if data.get("subject_hint"):
        subject_hint = _clean_choice(data.get("subject_hint"), SUBJECTS, "科目提示")
    note = _clean_text(data.get("note"), "备注", 2000)
    raw_text = _clean_text(data.get("raw_text"), "文本内容", 20000)
    images = _clean_inbox_images(data.get("images"), allowed_urls=allowed_urls)
    if not images and not raw_text:
        raise ValidationError("至少需要上传 1 张图片或填写题目文本")
    ai_draft = _clean_ai_draft(data.get("ai_draft")) if data.get("ai_draft") is not None else None
    status = "ready" if (ai_draft and ai_draft.get("questions")) else "pending"
    if not title:
        if raw_text:
            title = raw_text.splitlines()[0].strip()[:36]
        else:
            label = INBOX_SOURCE_TYPE_LABELS.get(source_type, "错题素材")
            title = f"{subject_hint or label}（{len(images)}张图）"
    return {
        "origin": orig,
        "origin_device_id": str(origin_device_id or "")[:64],
        "origin_device_name": str(origin_device_name or "")[:120],
        "source_type": source_type,
        "title": title[:120],
        "subject_hint": subject_hint,
        "note": note,
        "raw_text": raw_text,
        "images": images,
        "status": status,
        "ai_draft": ai_draft,
    }


def create_inbox_item(
    db_path: Any,
    data: Any,
    *,
    origin: str = "desktop",
    origin_device_id: str = "",
    origin_device_name: str = "",
    batch_id: str = "",
    allowed_urls: Optional[set] = None,
) -> Dict[str, Any]:
    cleaned = _prepare_inbox_create(
        data,
        origin=origin,
        origin_device_id=origin_device_id,
        origin_device_name=origin_device_name,
        allowed_urls=allowed_urls,
    )
    stamp = now_str()
    with connect(db_path) as con:
        cur = con.execute(
            "INSERT INTO inbox_items"
            "(batch_id, origin, origin_device_id, origin_device_name, source_type,"
            " title, subject_hint, note, raw_text, images, status, ai_draft,"
            " ai_error, ai_model_used, ai_attempts, ai_updated_at,"
            " imported_mistake_ids, created_at, updated_at)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?,?, '', '', 0, NULL, '[]', ?, ?)",
            (
                str(batch_id or "")[:64],
                cleaned["origin"],
                cleaned["origin_device_id"],
                cleaned["origin_device_name"],
                cleaned["source_type"],
                cleaned["title"],
                cleaned["subject_hint"],
                cleaned["note"],
                cleaned["raw_text"],
                _json_dumps(cleaned["images"]),
                cleaned["status"],
                _json_dumps(cleaned["ai_draft"]) if cleaned["ai_draft"] is not None else None,
                stamp,
                stamp,
            ),
        )
        new_id = cur.lastrowid
        con.commit()
        row = con.execute("SELECT * FROM inbox_items WHERE id = ?", (new_id,)).fetchone()
    return _row_to_inbox_item(row)


def create_inbox_batch(
    db_path: Any,
    items: Any,
    *,
    origin: str = "desktop",
    origin_device_id: str = "",
    origin_device_name: str = "",
    batch_id: Optional[str] = None,
    allowed_urls: Optional[set] = None,
) -> Dict[str, Any]:
    if not isinstance(items, list) or not items:
        raise ValidationError("items 应为非空数组")
    if len(items) > 20:
        raise ValidationError("单次最多批量提交 20 条素材")
    prepared = [
        _prepare_inbox_create(
            entry,
            origin=origin,
            origin_device_id=origin_device_id,
            origin_device_name=origin_device_name,
            allowed_urls=allowed_urls,
        )
        for entry in items
    ]
    bat = batch_id or f"bat_{datetime.now().strftime('%Y%m%d%H%M%S')}"
    stamp = now_str()
    created_ids: List[int] = []
    with connect(db_path) as con:
        try:
            con.execute("BEGIN")
            for cleaned in prepared:
                cur = con.execute(
                    "INSERT INTO inbox_items"
                    "(batch_id, origin, origin_device_id, origin_device_name, source_type,"
                    " title, subject_hint, note, raw_text, images, status, ai_draft,"
                    " ai_error, ai_model_used, ai_attempts, ai_updated_at,"
                    " imported_mistake_ids, created_at, updated_at)"
                    " VALUES (?,?,?,?,?,?,?,?,?,?,?,?, '', '', 0, NULL, '[]', ?, ?)",
                    (
                        bat[:64],
                        cleaned["origin"],
                        cleaned["origin_device_id"],
                        cleaned["origin_device_name"],
                        cleaned["source_type"],
                        cleaned["title"],
                        cleaned["subject_hint"],
                        cleaned["note"],
                        cleaned["raw_text"],
                        _json_dumps(cleaned["images"]),
                        cleaned["status"],
                        _json_dumps(cleaned["ai_draft"]) if cleaned["ai_draft"] is not None else None,
                        stamp,
                        stamp,
                    ),
                )
                created_ids.append(int(cur.lastrowid))
            con.commit()
        except Exception:
            con.rollback()
            raise
        placeholders = ", ".join("?" for _ in created_ids)
        rows = con.execute(
            f"SELECT * FROM inbox_items WHERE id IN ({placeholders}) ORDER BY id ASC",  # noqa: S608
            created_ids,
        ).fetchall()
    return {"batch_id": bat, "count": len(rows), "items": [_row_to_inbox_item(r) for r in rows]}


def _require_inbox_item(con: sqlite3.Connection, item_id: Any) -> sqlite3.Row:
    row = con.execute("SELECT * FROM inbox_items WHERE id = ?", (_to_int(item_id, 0),)).fetchone()
    if row is None:
        raise NotFoundError("收件箱条目不存在或已被删除")
    return row


def get_inbox_item(db_path: Any, item_id: Any, *, include_mistakes: bool = False) -> Dict[str, Any]:
    with connect(db_path) as con:
        row = _require_inbox_item(con, item_id)
        item = _row_to_inbox_item(row)
        if not include_mistakes:
            return item
        mistake_ids = [mid for mid in item.get("imported_mistake_ids") or [] if isinstance(mid, int)]
        mistakes: List[Dict[str, Any]] = []
        if mistake_ids:
            placeholders = ", ".join("?" for _ in mistake_ids)
            m_rows = con.execute(
                f"SELECT * FROM mistakes WHERE id IN ({placeholders}) ORDER BY id ASC",  # noqa: S608
                mistake_ids,
            ).fetchall()
            mistakes = [_row_to_mistake(r) for r in m_rows]
    return {"item": item, "imported_mistakes": mistakes}


def list_inbox_items(
    db_path: Any,
    *,
    status: Optional[str] = None,
    origin: Optional[str] = None,
    source_type: Optional[str] = None,
    q: Optional[str] = None,
    page: Any = 1,
    page_size: Any = DEFAULT_PAGE_SIZE,
) -> Dict[str, Any]:
    clauses: List[str] = []
    params: List[Any] = []
    if status:
        st = str(status).strip()
        if st not in INBOX_STATUSES:
            raise ValidationError("收件箱状态非法")
        clauses.append("status = ?")
        params.append(st)
    if origin:
        orig = str(origin).strip()
        if orig not in INBOX_ORIGINS:
            raise ValidationError("来源端非法")
        clauses.append("origin = ?")
        params.append(orig)
    if source_type:
        src = str(source_type).strip()
        if src not in INBOX_SOURCE_TYPES:
            raise ValidationError("素材类型非法")
        clauses.append("source_type = ?")
        params.append(src)
    if q:
        kw = str(q).strip()
        if kw:
            clauses.append("(title LIKE ? OR note LIKE ? OR raw_text LIKE ? OR subject_hint LIKE ? OR origin_device_name LIKE ?)")
            like = f"%{kw}%"
            params.extend([like] * 5)

    where_sql = (" WHERE " + " AND ".join(clauses)) if clauses else ""
    page_no = _clean_int(page, "页码", 1, 100000, default=1)
    size = _clean_int(page_size, "每页条数", 1, MAX_PAGE_SIZE, default=DEFAULT_PAGE_SIZE)
    offset = (page_no - 1) * size

    with connect(db_path) as con:
        total = con.execute(
            f"SELECT COUNT(*) AS n FROM inbox_items{where_sql}", params  # noqa: S608
        ).fetchone()["n"]
        rows = con.execute(
            f"SELECT * FROM inbox_items{where_sql} ORDER BY created_at DESC, id DESC LIMIT ? OFFSET ?",  # noqa: S608
            list(params) + [size, offset],
        ).fetchall()
        by_status = {s: 0 for s in INBOX_STATUSES}
        for r in con.execute("SELECT status, COUNT(*) AS n FROM inbox_items GROUP BY status").fetchall():
            if r["status"] in by_status:
                by_status[r["status"]] = int(r["n"] or 0)

    total_all = sum(by_status.values())
    pending_badge = sum(by_status[k] for k in ("pending", "processing", "ready", "failed"))
    return {
        "items": [_row_to_inbox_item(row) for row in rows],
        "total": int(total),
        "page": page_no,
        "page_size": size,
        "counts": {
            "total": total_all,
            "by_status": by_status,
            "pending_badge": pending_badge,
        },
    }


def update_inbox_item(db_path: Any, item_id: Any, data: Any) -> Dict[str, Any]:
    if not isinstance(data, dict):
        raise ValidationError("请求体应为 JSON 对象")
    has_ai_draft = "ai_draft" in data
    has_status = "status" in data
    allowed_keys = ("title", "source_type", "subject_hint", "note", "raw_text", "images", "ai_draft", "status")
    if not any(k in data for k in allowed_keys):
        raise ValidationError("没有需要更新的字段")

    stamp = now_str()
    with connect(db_path) as con:
        existing = _require_inbox_item(con, item_id)
        if existing["status"] == "processing":
            raise ConflictError("该收件箱条目正在 AI 解析中，解析完成前暂不允许编辑")
        if existing["status"] == "imported" and (has_ai_draft or has_status):
            raise ValidationError("该收件箱条目已入库错题本，禁止修改草稿或状态")

        updates: Dict[str, Any] = {}
        if "title" in data:
            updates["title"] = _clean_text(data.get("title"), "素材标题", 120, required=True)
        if "source_type" in data:
            updates["source_type"] = _clean_choice(data.get("source_type"), INBOX_SOURCE_TYPES, "素材类型")
        if "subject_hint" in data:
            val = str(data.get("subject_hint") or "").strip()
            updates["subject_hint"] = _clean_choice(val, SUBJECTS, "科目提示") if val else ""
        if "note" in data:
            updates["note"] = _clean_text(data.get("note"), "备注", 2000)
        if "raw_text" in data:
            updates["raw_text"] = _clean_text(data.get("raw_text"), "文本内容", 20000)
        if "images" in data:
            updates["images"] = _json_dumps(_clean_inbox_images(data.get("images")))
        if has_status:
            updates["status"] = _clean_choice(data.get("status"), ("pending", "ready"), "状态")
        if has_ai_draft:
            raw_prev = _json_loads(existing["ai_draft"], None) if existing["ai_draft"] else None
            prev_refs = _collect_draft_refs(raw_prev)
            cleaned_draft = _clean_ai_draft(data.get("ai_draft"), prev_questions=prev_refs)
            stored_draft = (
                dict(cleaned_draft, _prev_refs=prev_refs)
                if cleaned_draft is not None and prev_refs
                else cleaned_draft
            )
            updates["ai_draft"] = _json_dumps(stored_draft) if stored_draft is not None else None
            if not has_status and cleaned_draft and cleaned_draft.get("questions"):
                updates["status"] = "ready"

        new_images = _json_loads(updates.get("images", existing["images"]), [])
        new_text = updates.get("raw_text", existing["raw_text"])
        if not new_images and not str(new_text or "").strip():
            raise ValidationError("至少保留 1 张图片或非空题目文本")
        sets = [f"{k} = ?" for k in updates] + ["updated_at = ?"]
        params = list(updates.values()) + [stamp, int(existing["id"])]
        state_clause = (
            "status NOT IN ('processing', 'imported')"
            if ("ai_draft" in updates or "status" in updates)
            else "status != 'processing'"
        )
        cur = con.execute(
            f"UPDATE inbox_items SET {', '.join(sets)} WHERE id = ? AND {state_clause}",  # noqa: S608
            params,
        )
        if cur.rowcount != 1:
            con.rollback()
            raise ConflictError("该收件箱条目状态已变化，无法完成编辑")
        con.commit()
        row = con.execute("SELECT * FROM inbox_items WHERE id = ?", (existing["id"],)).fetchone()
    return _row_to_inbox_item(row)


def set_inbox_ai_processing(db_path: Any, item_id: Any) -> Dict[str, Any]:
    stamp = now_str()
    with connect(db_path) as con:
        existing = _require_inbox_item(con, item_id)
        if existing["status"] == "imported":
            raise ValidationError("该素材已入错题本，无需重复解析")
        if existing["status"] == "processing":
            raise ConflictError("该素材正在 AI 解析中，请勿重复提交")
        cur = con.execute(
            "UPDATE inbox_items SET status = 'processing', ai_error = '',"
            " ai_attempts = ai_attempts + 1, updated_at = ?"
            " WHERE id = ? AND status NOT IN ('imported', 'processing')",
            (stamp, existing["id"]),
        )
        if cur.rowcount != 1:
            con.rollback()
            raise ConflictError("该素材正在 AI 解析中，请勿重复提交")
        con.commit()
        row = con.execute("SELECT * FROM inbox_items WHERE id = ?", (existing["id"],)).fetchone()
    return _row_to_inbox_item(row)


def save_inbox_ai_result(db_path: Any, item_id: Any, draft: Dict[str, Any], model_used: str) -> Dict[str, Any]:
    cleaned = _clean_ai_draft(draft)
    stamp = now_str()
    with connect(db_path) as con:
        existing = _require_inbox_item(con, item_id)
        if existing["status"] == "imported":
            raise ValidationError("该素材已入错题本，禁止覆盖解析结果或状态")
        cur = con.execute(
            "UPDATE inbox_items SET status = 'ready', ai_draft = ?, ai_error = '',"
            " ai_model_used = ?, ai_updated_at = ?, updated_at = ? WHERE id = ? AND status != 'imported'",
            (_json_dumps(cleaned), str(model_used or "")[:160], stamp, stamp, existing["id"]),
        )
        if cur.rowcount != 1:
            con.rollback()
            raise ValidationError("该素材已入错题本，禁止覆盖解析结果或状态")
        con.commit()
        row = con.execute("SELECT * FROM inbox_items WHERE id = ?", (existing["id"],)).fetchone()
    return _row_to_inbox_item(row)


def save_inbox_ai_error(db_path: Any, item_id: Any, error_message: str, model_used: str = "") -> Dict[str, Any]:
    stamp = now_str()
    with connect(db_path) as con:
        existing = _require_inbox_item(con, item_id)
        if existing["status"] == "imported":
            raise ValidationError("该素材已入错题本，禁止覆盖解析结果或状态")
        cur = con.execute(
            "UPDATE inbox_items SET status = 'failed', ai_error = ?,"
            " ai_model_used = ?, ai_updated_at = ?, updated_at = ? WHERE id = ? AND status != 'imported'",
            (str(error_message or "")[:1000], str(model_used or "")[:160], stamp, stamp, existing["id"]),
        )
        if cur.rowcount != 1:
            con.rollback()
            raise ValidationError("该素材已入错题本，禁止覆盖解析结果或状态")
        con.commit()
        row = con.execute("SELECT * FROM inbox_items WHERE id = ?", (existing["id"],)).fetchone()
    return _row_to_inbox_item(row)


def delete_inbox_item(db_path: Any, item_id: Any) -> bool:
    with connect(db_path) as con:
        row = con.execute("SELECT id FROM inbox_items WHERE id = ?", (_to_int(item_id, 0),)).fetchone()
        if row is None:
            raise NotFoundError("收件箱条目不存在或已被删除")
        con.execute("DELETE FROM inbox_items WHERE id = ?", (row["id"],))
        con.commit()
    return True


def _resolve_confirm_images(raw_q: Dict[str, Any], source_images: List[Dict[str, Any]], attach_source: bool) -> List[Dict[str, str]]:
    if "images" in raw_q and raw_q.get("images") is not None:
        return _clean_images(raw_q.get("images"))
    if not attach_source or not source_images:
        return []
    indices = raw_q.get("image_indices")
    selected: List[Dict[str, Any]] = []
    if isinstance(indices, list) and indices:
        for idx in indices:
            if isinstance(idx, int) and not isinstance(idx, bool) and 0 <= idx < len(source_images):
                selected.append(source_images[idx])
    if not selected:
        selected = source_images
    result: List[Dict[str, str]] = []
    for img in selected[:9]:
        caption = str(img.get("caption") or "").strip()
        role_label = INBOX_IMAGE_ROLE_LABELS.get(str(img.get("role") or ""), "")
        if not caption and role_label:
            caption = role_label
        result.append({"url": str(img["url"]), "caption": caption[:120]})
    return result


def confirm_inbox_item(
    db_path: Any,
    item_id: Any,
    payload: Any = None,
    *,
    today: Any = None,
) -> Dict[str, Any]:
    """人工确认把收件箱条目的 1..N 道整理草稿原子写入 V1 mistakes 表。"""
    base_date = _as_date(today)
    body = payload if isinstance(payload, dict) else {}
    if payload is not None and not isinstance(payload, dict):
        raise ValidationError("请求体应为 JSON 对象")

    review_immediately = _to_bool_flag(body.get("review_immediately"))
    attach_source = body.get("attach_source_images", True) is not False

    with connect(db_path) as con:
        row = _require_inbox_item(con, item_id)
        item = _row_to_inbox_item(row)
        if item["status"] == "imported":
            raise ValidationError("该收件箱条目已入库错题本，请勿重复确认")
        if item["status"] == "processing":
            raise ConflictError("该收件箱条目正在 AI 解析中，请等待解析完成后再确认入库")

        raw_questions = body.get("questions")
        if raw_questions is None:
            draft = item.get("ai_draft") or {}
            raw_questions = draft.get("questions") if isinstance(draft, dict) else None
        if not isinstance(raw_questions, list) or not raw_questions:
            raise ValidationError("请至少提供 1 道待入库错题草稿（可先触发 AI 整理或手动填写）")
        if len(raw_questions) > 20:
            raise ValidationError("单次确认最多入库 20 道错题")

        raw_existing_draft = _json_loads(row["ai_draft"], None) if row["ai_draft"] else None
        prev_questions = _collect_draft_refs(raw_existing_draft)

        source_images = item.get("images") or []
        prepared_mistakes: List[Dict[str, Any]] = []
        confirmed_draft_questions: List[Dict[str, Any]] = []
        for idx, q in enumerate(raw_questions, start=1):
            if not isinstance(q, dict):
                raise ValidationError(f"第 {idx} 道错题草稿格式非法")
            q_copy = dict(q)
            clean_short_solution = strip_auto_composed_solution(
                q_copy.get("solution") or "",
                current_question=q_copy,
                prev_questions=prev_questions,
            )
            q_copy["solution"] = clean_short_solution
            if not str(q_copy.get("chapter") or "").strip():
                subj = str(q_copy.get("subject") or item.get("subject_hint") or "高等数学").strip()
                if subj not in SUBJECTS:
                    subj = "高等数学"
                q_copy["subject"] = subj
                q_copy["chapter"] = CHAPTERS_BY_SUBJECT[subj][0]
            if not str(q_copy.get("source") or "").strip():
                q_copy["source"] = "手机扫码传题" if item["origin"] == "mobile" else "桌面收件箱"
            q_copy["images"] = _resolve_confirm_images(q_copy, source_images, attach_source)

            draft_q_snapshot = dict(q_copy)
            q_copy["solution"] = merge_solution_with_analysis(q_copy)
            cleaned = _validate_mistake_payload(q_copy, partial=False)
            for field in (
                "title", "subject", "chapter", "question_type", "source",
                "difficulty", "stem", "wrong_attempt", "key_takeaway", "error_tags",
            ):
                draft_q_snapshot[field] = cleaned[field]
            draft_q_snapshot["solution"] = clean_short_solution
            confirmed_draft_questions.append(draft_q_snapshot)

            q_rev_imm = _to_bool_flag(q_copy.get("review_immediately")) if "review_immediately" in q_copy else review_immediately
            cleaned["next_review_date"] = (
                cleaned.get("next_review_date")
                or review_engine.default_next_review_date(base_date, bool(q_rev_imm))
            )
            cleaned["mastery_status"] = _clean_choice(
                q_copy.get("mastery_status"), MASTERY_STATUSES, "掌握状态",
                default=review_engine.MASTERY_UNMASTERED,
            )
            if cleaned["mastery_status"] != review_engine.MASTERY_UNMASTERED:
                manual = review_engine.apply_manual_mastery(
                    cleaned["mastery_status"], 0, 0, cleaned["next_review_date"], base_date
                )
                cleaned["review_stage"] = manual["review_stage"]
                cleaned["next_review_date"] = manual["next_review_date"] or cleaned["next_review_date"]
            else:
                cleaned["review_stage"] = 0
            cleaned["is_starred"] = cleaned.get("is_starred", 0)
            prepared_mistakes.append(cleaned)

        try:
            existing_version = int(raw_existing_draft.get("version") or 2) if isinstance(raw_existing_draft, dict) else 2
        except (TypeError, ValueError):
            existing_version = 2
        if len(confirmed_draft_questions) > 1:
            confirmed_mode = "split"
        elif isinstance(raw_existing_draft, dict) and raw_existing_draft.get("mode"):
            confirmed_mode = str(raw_existing_draft.get("mode"))
        else:
            confirmed_mode = "single"
        existing_summary = (
            str(raw_existing_draft.get("summary") or "").strip()
            if isinstance(raw_existing_draft, dict)
            else ""
        )
        confirmed_draft = _clean_ai_draft(
            {
                "version": existing_version,
                "mode": confirmed_mode,
                "summary": existing_summary or f"已确认入库 {len(confirmed_draft_questions)} 道错题",
                "questions": confirmed_draft_questions,
            },
            prev_questions=prev_questions,
        )

        stamp = now_str()
        inserted_ids: List[int] = []
        try:
            con.execute("BEGIN")
            for cleaned in prepared_mistakes:
                cur = con.execute(
                    "INSERT INTO mistakes(title, subject, chapter, question_type, source, difficulty, stem,"
                    " wrong_attempt, solution, key_takeaway, error_tags, images, mastery_status, review_stage,"
                    " review_count, consecutive_correct, last_reviewed_at, next_review_date, is_starred, is_demo,"
                    " created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,0,?,?)",
                    (
                        cleaned["title"], cleaned["subject"], cleaned["chapter"], cleaned["question_type"],
                        cleaned["source"], cleaned["difficulty"], cleaned["stem"], cleaned["wrong_attempt"],
                        cleaned["solution"], cleaned["key_takeaway"], _json_dumps(cleaned["error_tags"]),
                        _json_dumps(cleaned["images"]), cleaned["mastery_status"], cleaned["review_stage"],
                        0, 0, None, cleaned["next_review_date"], cleaned["is_starred"], stamp, stamp,
                    ),
                )
                inserted_ids.append(int(cur.lastrowid))
            cur_inbox = con.execute(
                "UPDATE inbox_items SET status = 'imported', imported_mistake_ids = ?,"
                " ai_draft = ?, ai_error = '', updated_at = ?"
                " WHERE id = ? AND status NOT IN ('imported', 'processing')",
                (_json_dumps(inserted_ids), _json_dumps(confirmed_draft), stamp, item["id"]),
            )
            if cur_inbox.rowcount != 1:
                raise ConflictError("该收件箱条目状态已变化，无法完成确认入库")
            con.commit()
        except Exception:
            con.rollback()
            raise

        inbox_row = con.execute("SELECT * FROM inbox_items WHERE id = ?", (item["id"],)).fetchone()
        placeholders = ", ".join("?" for _ in inserted_ids)
        mistake_rows = con.execute(
            f"SELECT * FROM mistakes WHERE id IN ({placeholders}) ORDER BY id ASC",  # noqa: S608
            inserted_ids,
        ).fetchall()

    return {
        "inbox_item": _row_to_inbox_item(inbox_row),
        "mistakes": [_row_to_mistake(m) for m in mistake_rows],
    }


def _to_mobile_submission_view(item: Dict[str, Any], linked_mistakes: List[Dict[str, Any]]) -> Dict[str, Any]:
    images = []
    for img in item.get("images") or []:
        url = str(img.get("url") or "")
        fname = url.split("/")[-1] if url else ""
        images.append({
            "url": url,
            "mobile_url": f"/mobile-api/uploads/{fname}" if fname else "",
            "caption": img.get("caption", ""),
            "role": img.get("role", "question"),
        })
    return {
        "id": item["id"],
        "status": item["status"],
        "status_label": item["status_label"],
        "source_type": item["source_type"],
        "source_type_label": item["source_type_label"],
        "title": item["title"],
        "subject_hint": item["subject_hint"],
        "note": item["note"],
        "raw_text": item["raw_text"],
        "images": images,
        "ai_error": item["ai_error"],
        "ai_model_used": item["ai_model_used"],
        "ai_updated_at": item["ai_updated_at"],
        "ai_draft": item.get("ai_draft"),
        "imported_mistake_ids": item.get("imported_mistake_ids") or [],
        "imported_mistakes_analysis": [
            {
                "id": m["id"],
                "title": m["title"],
                "subject": m["subject"],
                "chapter": m["chapter"],
                "question_type": m["question_type"],
                "stem": m["stem"],
                "wrong_attempt": m["wrong_attempt"],
                "solution": m["solution"],
                "key_takeaway": m["key_takeaway"],
                "error_tags": m["error_tags"],
            }
            for m in linked_mistakes
        ],
        "created_at": item["created_at"],
        "updated_at": item["updated_at"],
    }


def list_device_submissions(db_path: Any, device_id: str, *, limit: int = 50) -> Dict[str, Any]:
    dev = str(device_id or "").strip()
    if not dev:
        return {"items": [], "count": 0}
    cap = max(1, min(int(limit), 100))
    with connect(db_path) as con:
        rows = con.execute(
            "SELECT * FROM inbox_items WHERE origin = 'mobile' AND origin_device_id = ?"
            " ORDER BY created_at DESC, id DESC LIMIT ?",
            (dev, cap),
        ).fetchall()
        items = [_row_to_inbox_item(r) for r in rows]
        all_mids: List[int] = []
        for it in items:
            for mid in it.get("imported_mistake_ids") or []:
                if isinstance(mid, int) and mid not in all_mids:
                    all_mids.append(mid)
        mistakes_by_id: Dict[int, Dict[str, Any]] = {}
        if all_mids:
            placeholders = ", ".join("?" for _ in all_mids)
            for mr in con.execute(
                f"SELECT * FROM mistakes WHERE id IN ({placeholders})", all_mids  # noqa: S608
            ).fetchall():
                m = _row_to_mistake(mr)
                mistakes_by_id[int(m["id"])] = m

    views = [
        _to_mobile_submission_view(
            it,
            [mistakes_by_id[mid] for mid in (it.get("imported_mistake_ids") or []) if mid in mistakes_by_id],
        )
        for it in items
    ]
    return {"items": views, "count": len(views)}


def get_device_submission(db_path: Any, device_id: str, item_id: Any) -> Dict[str, Any]:
    dev = str(device_id or "").strip()
    with connect(db_path) as con:
        row = con.execute(
            "SELECT * FROM inbox_items WHERE id = ? AND origin = 'mobile' AND origin_device_id = ?",
            (_to_int(item_id, 0), dev),
        ).fetchone()
        if row is None:
            raise NotFoundError("提交记录不存在或无权查看")
        item = _row_to_inbox_item(row)
        mids = [mid for mid in (item.get("imported_mistake_ids") or []) if isinstance(mid, int)]
        linked: List[Dict[str, Any]] = []
        if mids:
            placeholders = ", ".join("?" for _ in mids)
            m_rows = con.execute(
                f"SELECT * FROM mistakes WHERE id IN ({placeholders}) ORDER BY id ASC", mids  # noqa: S608
            ).fetchall()
            linked = [_row_to_mistake(r) for r in m_rows]
    return {"item": _to_mobile_submission_view(item, linked)}


def device_owns_upload_filename(db_path: Any, device_id: str, filename: str) -> bool:
    """检查某上传文件是否已在数据库中属于指定设备。"""
    dev = str(device_id or "").strip()
    if not dev or not UPLOAD_NAME_RE.match(str(filename or "")):
        return False
    target_url = f"/uploads/{filename}"
    with connect(db_path) as con:
        rows = con.execute(
            "SELECT images FROM inbox_items WHERE origin = 'mobile' AND origin_device_id = ?",
            (dev,),
        ).fetchall()
    for r in rows:
        for img in _json_loads(r["images"], []):
            if isinstance(img, dict) and img.get("url") == target_url:
                return True
    return False
