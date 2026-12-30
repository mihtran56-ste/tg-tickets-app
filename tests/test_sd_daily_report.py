"""Daily ServiceDesk report formatting, plural forms, and request timestamp."""

from __future__ import annotations

import asyncio
import sys
import tempfile
from datetime import date, datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import sd_daily_report as report_module  # noqa: E402
from config import Config  # noqa: E402
from ru_plural import plural_requests  # noqa: E402
from sd_client import SDRequest  # noqa: E402
from sd_daily_report import (  # noqa: E402
    DailyReportScheduler,
    IncompleteReportError,
    ReportDeliveryState,
    calculate_report,
    create_daily_report,
    report_condition,
)
from sd_sla import resolve_timezone  # noqa: E402


PLURAL_CASES = {
    0: "заявок", 1: "заявка", 2: "заявки", 3: "заявки", 4: "заявки",
    5: "заявок", 10: "заявок", 11: "заявок", 12: "заявок", 14: "заявок",
    20: "заявок", 21: "заявка", 22: "заявки", 23: "заявки", 24: "заявки",
    25: "заявок", 30: "заявок", 31: "заявка", 32: "заявки", 33: "заявки",
    34: "заявки", 35: "заявок", 101: "заявка", 102: "заявки", 103: "заявки",
    104: "заявки", 111: "заявок", 112: "заявок", 114: "заявок",
}


def make_request(
    index: int,
    engineer: str,
    resolved: str = "2026-12-30 20:00:00",
    deadline: datetime | None = datetime(2026, 12, 30, 19, 0, 0),
) -> SDRequest:
    return SDRequest(
        sys_id=f"{index:032x}",
        number=f"REQ{index}",
        short_description="Test",
        assigned_user=engineer,
        sys_created_at="30.12.2026 10:00",
        state="Закрыта",
        multicard_comment_ing="",
        resolved_at_raw=resolved,
        deadline_at=deadline,
    )


def test_plural_forms() -> None:
    for number, expected in PLURAL_CASES.items():
        assert plural_requests(number) == expected, (number, plural_requests(number))
    assert plural_requests(-22) == "заявки"


def test_full_report_format_and_executor_sort() -> None:
    requests = [
        make_request(1, "Михаил Климынчев"),
        make_request(2, "Алексей Хохлов"),
        make_request(3, "Алексей Хохлов"),
        make_request(4, "Александр Шохирев", resolved="2026-12-30 18:00:00"),
    ]
    requested_at = datetime(2026, 12, 30, 20, 31, 15, tzinfo=resolve_timezone("Europe/Moscow"))
    text = calculate_report(date(2026, 12, 30), requests, requested_at).format()
    expected_text = "\n".join([
        "📊 <b>Ежедневный отчёт ServiceDesk</b>",
        "📅 Дата: 30.12.2026",
        "🕒 Время запроса: 20:31:15",
        "",
        "━━━━━━━━━━━━━━━",
        "",
        "📊 <b>Общая статистика</b>",
        "",
        "✅ Выполнено: 4 заявки",
        "🔥 Просрочено: 3 заявки за день",
        "",
        "━━━━━━━━━━━━━━━",
        "",
        "👨‍🔧 <b>Выполнено по исполнителям</b>",
        "",
        "👤 Алексей Хохлов — 2",
        "👤 Александр Шохирев — 1",
        "👤 Михаил Климынчев — 1",
        "",
        "━━━━━━━━━━━━━━━",
        "",
        "📈 Итого: 4 заявки",
    ])
    assert text == expected_text, text
    engineer_lines = [line for line in text.splitlines() if line.startswith("👤 ")]
    assert engineer_lines == [
        "👤 Алексей Хохлов — 2",
        "👤 Александр Шохирев — 1",
        "👤 Михаил Климынчев — 1",
    ]
    assert text.count("<b>") == text.count("</b>")
    assert sum(calculate_report(date(2026, 12, 30), requests, requested_at).engineers.values()) == 4
    condition = report_condition(date(2026, 12, 30))
    assert "multicard_closing_dateLIKE2026-12-30" in condition


def test_report_hides_login_only_in_display_and_keeps_missing_assignee() -> None:
    requests = [
        make_request(1, "Алексей Хохлов (Khokhlov.AR)"),
        make_request(2, "Алексей Хохлов (Khokhlov.AR)"),
        make_request(3, "Михаил Климынчев (Klimychev.MV)"),
        make_request(4, "Александр Шохирев (Shokhirev.AV)"),
        make_request(5, ""),
        make_request(6, "Не указан"),
    ]
    requested_at = datetime(2026, 12, 30, 20, 31, 15, tzinfo=resolve_timezone("Europe/Moscow"))
    report = calculate_report(date(2026, 12, 30), requests, requested_at)
    text = report.format()

    assert requests[0].assigned_user == "Алексей Хохлов (Khokhlov.AR)"
    assert "Khokhlov.AR" not in text
    assert "Klimychev.MV" not in text
    assert "Shokhirev.AV" not in text
    assert "👤 Алексей Хохлов — 2" in text
    assert "👤 Михаил Климынчев — 1" in text
    assert "👤 Александр Шохирев — 1" in text
    assert "👤 Не указан — 2" in text
    engineer_lines = [line for line in text.splitlines() if line.startswith("👤 ")]
    assert engineer_lines == [
        "👤 Алексей Хохлов — 2",
        "👤 Не указан — 2",
        "👤 Александр Шохирев — 1",
        "👤 Михаил Климынчев — 1",
    ]
    assert all(" — " in line and "\n" not in line for line in engineer_lines)
    assert report.completed == 6
    assert sum(report.engineers.values()) == report.completed
    assert report.overdue <= report.completed
    assert text.count("<b>") == text.count("</b>")


def test_equal_count_executor_sort_uses_name_and_html_is_escaped() -> None:
    requests = [
        make_request(1, "Бета <Тест> (beta.login)"),
        make_request(2, "Альфа & Тест (alpha.login)"),
    ]
    requested_at = datetime(2026, 12, 30, 20, 31, 15, tzinfo=resolve_timezone("Europe/Moscow"))
    text = calculate_report(date(2026, 12, 30), requests, requested_at).format()
    engineer_lines = [line for line in text.splitlines() if line.startswith("👤 ")]
    assert engineer_lines == [
        "👤 Альфа &amp; Тест — 1",
        "👤 Бета &lt;Тест&gt; — 1",
    ]
    assert "alpha.login" not in text and "beta.login" not in text


async def test_request_time_and_shared_manual_scheduler_logic() -> None:
    cfg = Config(
        bot_token="1:x",
        allowed_user_ids=frozenset({7}),
        sd_notify_chat_ids=frozenset({7}),
        data_dir=ROOT,
        sd_timezone="Europe/Moscow",
        sd_view="Default",
    )
    expected_time = datetime(2026, 12, 30, 20, 31, 15, tzinfo=resolve_timezone(cfg.sd_timezone))
    requested: list[datetime] = []

    class FixedDatetime(datetime):
        @classmethod
        def now(cls, tz=None):  # type: ignore[no-untyped-def]
            return expected_time.astimezone(tz) if tz else expected_time.replace(tzinfo=None)

    class FakeClient:
        last_fetch_warnings: list[str] = []

        def __init__(self, _cfg: Config) -> None:
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return None

        async def fetch_requests(self, **_kwargs):
            requested.append(FixedDatetime.now(resolve_timezone(cfg.sd_timezone)))
            return [make_request(1, "Исполнитель", deadline=None)], 1

    class FakeBot:
        sent: list[str] = []

        async def send_message(self, _chat_id: int, text: str, **_kwargs) -> None:
            self.sent.append(text)

    old_client, old_datetime = report_module.SDClient, report_module.datetime
    report_module.SDClient, report_module.datetime = FakeClient, FixedDatetime
    try:
        manual_report = await create_daily_report(cfg, date(2026, 12, 30))
        manual_text = manual_report.format()
        with tempfile.TemporaryDirectory() as directory:
            bot = FakeBot()
            scheduler = DailyReportScheduler(
                cfg,
                bot,  # type: ignore[arg-type]
                ReportDeliveryState(Path(directory) / "state.json"),
            )
            await scheduler._send_date(date(2026, 12, 30))
            assert bot.sent == [manual_text]
        assert len(requested) == 2
        assert all(moment == expected_time for moment in requested)
        assert manual_report.requested_at.tzinfo == resolve_timezone(cfg.sd_timezone)
        assert "🕒 Время запроса: 20:31:15" in manual_text
    finally:
        report_module.SDClient, report_module.datetime = old_client, old_datetime


async def test_partial_data_is_rejected() -> None:
    cfg = Config(
        bot_token="1:x",
        allowed_user_ids=frozenset({7}),
        data_dir=ROOT,
        sd_timezone="Europe/Moscow",
        sd_view="Default",
    )

    class PartialClient:
        last_fetch_warnings = ["страница 2 не загружена"]

        def __init__(self, _cfg: Config) -> None:
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return None

        async def fetch_requests(self, **_kwargs):
            return [], 0

    old_client = report_module.SDClient
    report_module.SDClient = PartialClient
    try:
        try:
            await create_daily_report(cfg, date(2026, 12, 30))
        except IncompleteReportError:
            pass
        else:
            raise AssertionError("отчёт с неполной пагинацией не был отклонён")
    finally:
        report_module.SDClient = old_client


def main() -> None:
    print("Проверка склонения и форматирования ежедневного отчёта")
    test_plural_forms()
    test_full_report_format_and_executor_sort()
    test_report_hides_login_only_in_display_and_keeps_missing_assignee()
    test_equal_count_executor_sort_uses_name_and_html_is_escaped()
    asyncio.run(test_request_time_and_shared_manual_scheduler_logic())
    asyncio.run(test_partial_data_is_rejected())
    print("Все проверки ежедневного отчёта пройдены.")


if __name__ == "__main__":
    main()
