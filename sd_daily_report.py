"""Daily ServiceDesk completion and SLA report."""

from __future__ import annotations

import asyncio
import html
import json
import logging
import re
from collections import Counter
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from aiogram import Bot

from config import Config
from sd_client import SDClient, SDRequest, parse_sd_datetime
from sd_sla import resolve_timezone
from ru_plural import plural_requests

log = logging.getLogger("sd_daily_report")

_ASSIGNEE_LOGIN_SUFFIX = re.compile(r"\s+\([^()]*\)\s*$")


def _report_engineer_name(value: str) -> str:
    """Hide the trailing account login in report text only."""
    return _ASSIGNEE_LOGIN_SUFFIX.sub("", value.strip()) or "Не указан"

REPORT_GROUP = "assignment_groupDYNAMIC159679003220074662"
REPORT_STATUS = "multicard_state=closed"
REPORT_LOCATION = "related_inquiry.company_locationLIKEнижний"
REPORT_EXCLUDED_TYPES = (
    "multicard_request_typeNOTLIKEreturnEquip",
    "multicard_request_typeNOTLIKEexpertise",
)


class IncompleteReportError(RuntimeError):
    """SD returned an incomplete report slice."""


@dataclass(frozen=True)
class DailyReport:
    report_date: date
    requested_at: datetime
    completed: int
    overdue: int
    unknown_sla: int
    engineers: dict[str, int]

    def format(self) -> str:
        lines = [
            "📊 <b>Ежедневный отчёт ServiceDesk</b>",
            f"📅 Дата: {self.report_date:%d.%m.%Y}",
            f"🕒 Время запроса: {self.requested_at:%H:%M:%S}",
            "",
            "━━━━━━━━━━━━━━━",
            "",
            "📊 <b>Общая статистика</b>",
            "",
            f"✅ Выполнено: {self.completed} {plural_requests(self.completed)}",
            f"🔥 Просрочено: {self.overdue} {plural_requests(self.overdue)} за день",
        ]
        if self.unknown_sla:
            lines.append(f"⏳ Недостаточно данных по SLA: {self.unknown_sla}")
        lines.extend(["", "━━━━━━━━━━━━━━━", "", "👨‍🔧 <b>Выполнено по исполнителям</b>", ""])
        lines.extend(
            f"👤 {html.escape(_report_engineer_name(name))} — {count}"
            for name, count in sorted(
                self.engineers.items(),
                key=lambda item: (-item[1], _report_engineer_name(item[0]).casefold()),
            )
        )
        lines.extend(
            ["", "━━━━━━━━━━━━━━━", "", f"📈 Итого: {self.completed} {plural_requests(self.completed)}"]
        )
        return "\n".join(lines)


def report_condition(report_date: date) -> str:
    """Keep the saved SD filter intact and substitute only its date."""
    parts = (
        REPORT_GROUP,
        REPORT_STATUS,
        REPORT_LOCATION,
        f"multicard_closing_dateLIKE{report_date.isoformat()}",
        *REPORT_EXCLUDED_TYPES,
    )
    return "(" + "^".join(parts) + ")^ORDERBYDESCmulticard_closing_date"


def calculate_report(
    report_date: date,
    requests: list[SDRequest],
    requested_at: datetime,
) -> DailyReport:
    engineers: Counter[str] = Counter()
    overdue = 0
    unknown_sla = 0

    for request in requests:
        engineers[request.assigned_user.strip() or "Не указан"] += 1
        resolved = parse_sd_datetime(request.resolved_at_raw or "")
        deadline = request.deadline_at
        if resolved is None or deadline is None:
            unknown_sla += 1
        elif resolved > deadline:
            overdue += 1

    return DailyReport(
        report_date=report_date,
        requested_at=requested_at,
        completed=len(requests),
        overdue=overdue,
        unknown_sla=unknown_sla,
        engineers=dict(engineers),
    )


async def create_daily_report(cfg: Config, report_date: date) -> DailyReport:
    """Fetch one date using the existing SD auth, proxy, and pagination logic."""
    condition = report_condition(report_date)
    async with SDClient(cfg) as client:
        requested_at = datetime.now(resolve_timezone(cfg.sd_timezone))
        requests, total = await client.fetch_requests(
            view=cfg.sd_view,
            condition=condition,
            limit=1000,
        )
        warnings = list(client.last_fetch_warnings)

    if warnings:
        raise IncompleteReportError("SD не вернул все страницы: " + "; ".join(warnings))
    if total and len(requests) < total:
        raise IncompleteReportError(
            f"SD вернул {len(requests)} {plural_requests(len(requests))} "
            f"из {total} {plural_requests(total)}"
        )
    if total and len(requests) > total:
        raise IncompleteReportError(
            f"SD вернул {len(requests)} {plural_requests(len(requests))} "
            f"при total={total}"
        )
    return calculate_report(report_date, requests, requested_at=requested_at)


def resolve_report_date(argument: str, today: date) -> date:
    value = argument.strip().lower()
    if not value:
        return today
    if value == "yesterday":
        return today - timedelta(days=1)
    try:
        parsed = date.fromisoformat(value)
    except ValueError as exc:
        raise ValueError("Формат: /sd_report, /sd_report yesterday или /sd_report YYYY-MM-DD") from exc
    if parsed > today:
        raise ValueError("Нельзя запросить отчёт за будущую дату.")
    return parsed


class ReportDeliveryState:
    """Small local delivery ledger, following the project's JSON state pattern."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.sent: dict[str, set[int]] = {}
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            raw = data.get("sent", {}) if isinstance(data, dict) else {}
            if isinstance(raw, dict):
                for key, chat_ids in raw.items():
                    if isinstance(key, str) and isinstance(chat_ids, list):
                        self.sent[key] = {int(chat_id) for chat_id in chat_ids}
        except FileNotFoundError:
            pass
        except (OSError, ValueError, TypeError):
            log.exception("Не удалось прочитать состояние ежедневных отчётов; начну с пустого")

    def has_sent(self, report_date: date, chat_id: int) -> bool:
        return chat_id in self.sent.get(report_date.isoformat(), set())

    def mark_sent(self, report_date: date, chat_id: int) -> None:
        key = report_date.isoformat()
        self.sent.setdefault(key, set()).add(chat_id)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload = {"sent": {day: sorted(ids) for day, ids in sorted(self.sent.items())}}
        temporary = self.path.with_suffix(self.path.suffix + ".tmp")
        temporary.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        temporary.replace(self.path)


class DailyReportScheduler:
    def __init__(self, cfg: Config, bot: Bot, report_state: ReportDeliveryState) -> None:
        self.cfg = cfg
        self.bot = bot
        self.report_state = report_state
        self.timezone = resolve_timezone(cfg.sd_timezone)

    async def run(self, stop_event: asyncio.Event) -> None:
        while not stop_event.is_set():
            now = datetime.now(self.timezone)
            report_time = datetime.combine(now.date(), time(22, 0), tzinfo=self.timezone)
            if now >= report_time:
                try:
                    await self._send_date(now.date())
                    await self._wait(stop_event, 30)
                except Exception:
                    log.exception("Ежедневный отчёт за %s не отправлен; повторю через 5 минут", now.date())
                    await self._wait(stop_event, 300)
            else:
                seconds = max(1, min(60, int((report_time - now).total_seconds())))
                await self._wait(stop_event, seconds)

    async def _send_date(self, report_date: date) -> None:
        recipients = sorted(self.cfg.sd_notify_chat_ids or self.cfg.allowed_user_ids)
        if not recipients:
            raise RuntimeError("Не заданы SD_NOTIFY_CHAT_IDS или ALLOWED_USER_IDS")
        pending = [chat_id for chat_id in recipients if not self.report_state.has_sent(report_date, chat_id)]
        if not pending:
            return
        report = await create_daily_report(self.cfg, report_date)
        text = report.format()
        for chat_id in pending:
            await self.bot.send_message(chat_id, text, parse_mode="HTML", disable_web_page_preview=True)
            self.report_state.mark_sent(report_date, chat_id)
            log.info("Ежедневный отчёт отправлен для даты %s в получателя %s", report_date, chat_id)

    @staticmethod
    async def _wait(stop_event: asyncio.Event, seconds: int) -> None:
        try:
            await asyncio.wait_for(stop_event.wait(), timeout=seconds)
        except asyncio.TimeoutError:
            pass
