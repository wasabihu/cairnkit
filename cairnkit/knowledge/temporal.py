"""Deterministic Chinese date-window parser for time-scoped knowledge queries.

Zero model calls and zero external dependencies. Parses common absolute and relative
Chinese calendar expressions into inclusive ``(start, end)`` date windows while avoiding
false positives inside non-temporal numbers and ordinary compound words.
"""

from __future__ import annotations

import calendar
import re
import unicodedata
from dataclasses import dataclass
from datetime import date, timedelta

_TRAD_TO_SIMP = str.maketrans("週禮個兩幾後這過來現號", "周礼个两几后这过来现号")

_MIN_YEAR = 1900
_MAX_YEAR = 2100
_MAX_ROLLING_YEARS = 50

_CN_DIGITS = {
    "一": 1,
    "二": 2,
    "两": 2,
    "俩": 2,
    "三": 3,
    "四": 4,
    "五": 5,
    "六": 6,
    "七": 7,
    "八": 8,
    "九": 9,
}

_NUM_CLASS = r"[0-9一二两俩三四五六七八九十]+"
_WEEK_BLOCK_AFTER = frozenset("刊期围边密年岁全到折转")
_DAY_BLOCK_AFTER = frozenset("涯文真才下堂坛使")
_MONTH_BLOCK_AFTER = frozenset("球亮饼光老")

_RE_EXACT_CN_DATE = re.compile(r"(\d{4})年(\d{1,2}|[一二三四五六七八九十]{1,3})月(\d{1,2})[日号]")
_RE_EXACT_ISO_DATE = re.compile(r"(?<!\d)(\d{4})[-/](\d{1,2})[-/](\d{1,2})(?!\d)")
_RE_YEAR_HALF = re.compile(r"(?<!\d)(\d{4})年(上半年|下半年)")
_RE_YEAR_QUARTER = re.compile(r"(?<!\d)(\d{4})年(?:第([1-4一二三四])季度|[Qq]([1-4]))")
_RE_YEAR_EDGE_ABS = re.compile(
    r"(?<!\d)(\d{4})(?:年(年初|年底|年末|年尾|初|底|末)|(年初|年底|年末|年尾))"
)
_RE_YEAR_MONTH_CN = re.compile(
    r"(?<!\d)(\d{4})年(\d{1,2}|[一二三四五六七八九十]{1,2})月(月初|月底|月末|初|底|末)?"
)
_RE_YEAR_MONTH_ISO = re.compile(r"(?<!\d)(19\d{2}|20\d{2}|2100)[-/](\d{1,2})(?![-/\d])")
_RE_YEAR_ONLY = re.compile(r"(?<![\d近前约达有])(19\d{2}|20\d{2}|2100)年")

_RE_REL_HALF_ROLL = re.compile(r"(?:最近|近|过去|前)半年")
_RE_REL_YEAR_ROLL = re.compile(rf"(?:最近|近|过去|前)({_NUM_CLASS})年")
_RE_REL_YEAR_SUB = re.compile(
    rf"(今年|去年|前年)(年初|年底|年末|年尾|上半年|下半年|第([1-4一二三四])季度|[Qq]([1-4])|({_NUM_CLASS})月|初|底|末)?"
)
_RE_STANDALONE_YEAR_EDGE = re.compile(r"(?<![今去前\d年])(年初|年底|年末)")

_RE_REL_MONTH_THIS = re.compile(r"(?:这个月|本月)(月初|月底|月末|初|底|末)?")
_RE_REL_MONTH_PREV = re.compile(r"(?:上个月|上月)(月初|月底|月末|初|底|末)?")
_RE_REL_MONTH_ROLL = re.compile(rf"(?:最近|近|过去|前)({_NUM_CLASS})个月")

_RE_REL_WEEK_THIS = re.compile(r"(?:本周|这周|这星期|这礼拜)")
_RE_REL_WEEK_PREV = re.compile(r"(?:上周|上星期|上礼拜)")
_RE_REL_WEEK_ROLL = re.compile(rf"(?:最近|近|过去|前)({_NUM_CLASS})(?:个)?(?:周|星期|礼拜)")

_RE_REL_DAY_NAMED = re.compile(r"(今天|今日|昨天|昨日|前天)")
_RE_REL_DAY_ROLL = re.compile(rf"(?:最近|近|过去|前)({_NUM_CLASS})天")


@dataclass(frozen=True)
class DateWindow:
    """Inclusive date interval extracted from a query."""

    start: date
    end: date
    matched_text: str

    def iso_range(self) -> tuple[str, str]:
        """Return ``(start_iso, end_iso)`` as ``YYYY-MM-DD`` strings."""
        return (self.start.isoformat(), self.end.isoformat())


def _valid_year(year: int) -> bool:
    return _MIN_YEAR <= year <= _MAX_YEAR


def _parse_cn_int(raw: str) -> int | None:
    token = raw.strip()
    if not token:
        return None
    if token.isdigit():
        val = int(token)
        return val if val > 0 else None
    if token in _CN_DIGITS:
        return _CN_DIGITS[token]
    if token == "十":
        return 10
    if "十" in token:
        left, _, right = token.partition("十")
        tens = 1 if not left else _CN_DIGITS.get(left)
        ones = 0 if not right else _CN_DIGITS.get(right)
        if tens is None or ones is None:
            return None
        val = tens * 10 + ones
        return val if val > 0 else None
    return None


def _month_bounds(year: int, month: int) -> tuple[date, date]:
    last_day = calendar.monthrange(year, month)[1]
    return date(year, month, 1), date(year, month, last_day)


def _month_edge_bounds(year: int, month: int, edge: str | None) -> tuple[date, date]:
    start, end = _month_bounds(year, month)
    if edge in ("年初", "月初", "初"):
        return start, date(year, month, min(10, end.day))
    if edge in ("月底", "月末", "底", "末"):
        return date(year, month, max(1, end.day - 9)), end
    return start, end


def _year_edge_bounds(year: int, edge: str) -> tuple[date, date]:
    if edge in ("年初", "初"):
        return date(year, 1, 1), _month_bounds(year, 2)[1]
    return date(year, 11, 1), date(year, 12, 31)


def _quarter_bounds(year: int, quarter: int) -> tuple[date, date]:
    start_month = (quarter - 1) * 3 + 1
    end_month = start_month + 2
    return date(year, start_month, 1), _month_bounds(year, end_month)[1]


def _shift_months(base: date, delta: int) -> date:
    month_index = base.month - 1 + delta
    year = base.year + month_index // 12
    month = month_index % 12 + 1
    day = min(base.day, calendar.monthrange(year, month)[1])
    return date(year, month, day)


def _has_clean_suffix(text: str, end: int, blocked: frozenset[str]) -> bool:
    if end >= len(text):
        return True
    return text[end] not in blocked


def _build_date(year: int, month: int, day: int) -> date | None:
    try:
        return date(year, month, day)
    except ValueError:
        return None


def _match_absolute_subperiods(norm: str) -> tuple[bool, DateWindow | None]:
    """Match absolute dates, halves, quarters, year edges, and year-months in 1900..2100."""
    for m in _RE_EXACT_CN_DATE.finditer(norm):
        year = int(m.group(1))
        if not _valid_year(year):
            continue
        month = _parse_cn_int(m.group(2))
        day = int(m.group(3))
        dt = _build_date(year, month, day) if month is not None else None
        return True, DateWindow(dt, dt, m.group(0)) if dt is not None else None

    for m in _RE_EXACT_ISO_DATE.finditer(norm):
        year = int(m.group(1))
        if not _valid_year(year):
            continue
        dt = _build_date(year, int(m.group(2)), int(m.group(3)))
        return True, DateWindow(dt, dt, m.group(0)) if dt is not None else None

    for m in _RE_YEAR_HALF.finditer(norm):
        year = int(m.group(1))
        if not _valid_year(year):
            continue
        if m.group(2) == "上半年":
            return True, DateWindow(date(year, 1, 1), date(year, 6, 30), m.group(0))
        return True, DateWindow(date(year, 7, 1), date(year, 12, 31), m.group(0))

    for m in _RE_YEAR_QUARTER.finditer(norm):
        year = int(m.group(1))
        if not _valid_year(year):
            continue
        quarter = _parse_cn_int(m.group(2) or m.group(3))
        if quarter is None or not 1 <= quarter <= 4:
            return True, None
        start, end = _quarter_bounds(year, quarter)
        return True, DateWindow(start, end, m.group(0))

    for m in _RE_YEAR_EDGE_ABS.finditer(norm):
        year = int(m.group(1))
        if not _valid_year(year):
            continue
        edge = m.group(2) or m.group(3)
        start, end = _year_edge_bounds(year, edge)
        return True, DateWindow(start, end, m.group(0))

    for m in _RE_YEAR_MONTH_CN.finditer(norm):
        year = int(m.group(1))
        if not _valid_year(year):
            continue
        month = _parse_cn_int(m.group(2))
        if month is None or not 1 <= month <= 12:
            return True, None
        start, end = _month_edge_bounds(year, month, m.group(3))
        return True, DateWindow(start, end, m.group(0))

    for m in _RE_YEAR_MONTH_ISO.finditer(norm):
        year, month = int(m.group(1)), int(m.group(2))
        if not 1 <= month <= 12:
            return True, None
        start, end = _month_bounds(year, month)
        return True, DateWindow(start, end, m.group(0))

    return False, None


def _match_rolling_year_or_half(norm: str, ref: date) -> tuple[bool, DateWindow | None]:
    if m := _RE_REL_HALF_ROLL.search(norm):
        return True, DateWindow(_shift_months(ref, -6), ref, m.group(0))
    if m := _RE_REL_YEAR_ROLL.search(norm):
        years = _parse_cn_int(m.group(1))
        if years is not None:
            if years > _MAX_ROLLING_YEARS:
                return True, None
            return True, DateWindow(_shift_months(ref, -12 * years), ref, m.group(0))
    return False, None


def _match_relative_year(norm: str, ref: date) -> DateWindow | None:
    m = _RE_REL_YEAR_SUB.search(norm)
    if m is not None:
        offsets = {"今年": 0, "去年": -1, "前年": -2}
        year = ref.year + offsets[m.group(1)]
        sub = m.group(2)
        if not sub:
            return DateWindow(date(year, 1, 1), date(year, 12, 31), m.group(0))
        if sub in ("年初", "初", "年底", "年末", "年尾", "底", "末"):
            start, end = _year_edge_bounds(year, sub)
            return DateWindow(start, end, m.group(0))
        if sub == "上半年":
            return DateWindow(date(year, 1, 1), date(year, 6, 30), m.group(0))
        if sub == "下半年":
            return DateWindow(date(year, 7, 1), date(year, 12, 31), m.group(0))
        if m.group(3) or m.group(4):
            quarter = _parse_cn_int(m.group(3) or m.group(4))
            if quarter is None or not 1 <= quarter <= 4:
                return None
            start, end = _quarter_bounds(year, quarter)
            return DateWindow(start, end, m.group(0))
        if m.group(5):
            month = _parse_cn_int(m.group(5))
            if month is None or not 1 <= month <= 12:
                return None
            start, end = _month_bounds(year, month)
            return DateWindow(start, end, m.group(0))
    if m := _RE_STANDALONE_YEAR_EDGE.search(norm):
        start, end = _year_edge_bounds(ref.year, m.group(1))
        return DateWindow(start, end, m.group(0))
    return None


def _match_relative_period(norm: str, ref: date) -> DateWindow | None:
    if m := _RE_REL_MONTH_ROLL.search(norm):
        months = _parse_cn_int(m.group(1))
        if months is not None and _has_clean_suffix(norm, m.end(), _MONTH_BLOCK_AFTER):
            return DateWindow(_shift_months(ref, -months), ref, m.group(0))

    if (m := _RE_REL_MONTH_THIS.search(norm)) and _has_clean_suffix(
        norm, m.end(), _MONTH_BLOCK_AFTER
    ):
        start, end = _month_edge_bounds(ref.year, ref.month, m.group(1))
        return DateWindow(start, end, m.group(0))

    if (m := _RE_REL_MONTH_PREV.search(norm)) and _has_clean_suffix(
        norm, m.end(), _MONTH_BLOCK_AFTER
    ):
        prev = _shift_months(ref.replace(day=1), -1)
        start, end = _month_edge_bounds(prev.year, prev.month, m.group(1))
        return DateWindow(start, end, m.group(0))

    if m := _RE_REL_WEEK_ROLL.search(norm):
        weeks = _parse_cn_int(m.group(1))
        if weeks is not None and _has_clean_suffix(norm, m.end(), _WEEK_BLOCK_AFTER):
            start = ref - timedelta(days=7 * weeks - 1)
            return DateWindow(start, ref, m.group(0))

    if (m := _RE_REL_WEEK_THIS.search(norm)) and _has_clean_suffix(
        norm, m.end(), _WEEK_BLOCK_AFTER
    ):
        monday = ref - timedelta(days=ref.weekday())
        return DateWindow(monday, monday + timedelta(days=6), m.group(0))

    if (m := _RE_REL_WEEK_PREV.search(norm)) and _has_clean_suffix(
        norm, m.end(), _WEEK_BLOCK_AFTER
    ):
        monday = ref - timedelta(days=ref.weekday() + 7)
        return DateWindow(monday, monday + timedelta(days=6), m.group(0))

    if m := _RE_REL_DAY_ROLL.search(norm):
        days = _parse_cn_int(m.group(1))
        if days is not None and _has_clean_suffix(norm, m.end(), _DAY_BLOCK_AFTER):
            return DateWindow(ref - timedelta(days=days - 1), ref, m.group(0))

    if (m := _RE_REL_DAY_NAMED.search(norm)) and _has_clean_suffix(norm, m.end(), _DAY_BLOCK_AFTER):
        day_offsets = {"今天": 0, "今日": 0, "昨天": -1, "昨日": -1, "前天": -2}
        target = ref + timedelta(days=day_offsets[m.group(1)])
        return DateWindow(target, target, m.group(0))

    return None


def extract_chinese_date_window(
    query: str,
    *,
    reference_date: date | None = None,
) -> DateWindow | None:
    """Extract an inclusive Chinese calendar or rolling date window from ``query``.

    Returns ``None`` when no unambiguous temporal expression is present or when an
    explicit calendar date/month is invalid (for example ``2026年2月30日``).
    """
    if not query or not query.strip():
        return None
    ref = reference_date or date.today()
    norm = unicodedata.normalize("NFKC", query).translate(_TRAD_TO_SIMP)

    handled, abs_window = _match_absolute_subperiods(norm)
    if handled:
        return abs_window
    handled_roll, roll_window = _match_rolling_year_or_half(norm, ref)
    if handled_roll:
        return roll_window
    if m := _RE_YEAR_ONLY.search(norm):
        year = int(m.group(1))
        return DateWindow(date(year, 1, 1), date(year, 12, 31), m.group(0))
    if rel_year := _match_relative_year(norm, ref):
        return rel_year
    return _match_relative_period(norm, ref)


__all__ = ["DateWindow", "extract_chinese_date_window"]
