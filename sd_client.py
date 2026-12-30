"""ServiceDesk клиент для получения заявок.

Работает с ITSM на базе ServiceNow (sd.servionica.ru).
Авторизация через форму логина (session + cookies).
"""

from __future__ import annotations

import asyncio
import html
import json
import logging
import random
import re
import time
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import aiohttp

from config import Config
from ru_plural import plural_requests

log = logging.getLogger("sd_client")

# Регулярка для извлечения user_token из страницы логина (ServiceNow pattern)
USER_TOKEN_RE = re.compile(r'name="user_token"\s+value="([^"]+)"')
# Регулярка для sys_id в ссылках
SYS_ID_RE = re.compile(r"sys_id=([a-f0-9]{32})")

# Что нельзя показывать в логах: токены сессии и пароли
_SECRET_PATTERNS = (
    re.compile(r'("?auth_key"?\s*[:=]\s*"?)([A-Za-z0-9_\-\.]{8,})', re.IGNORECASE),
    re.compile(r'("?[a-z_]*password"?\s*[:=]\s*"?)([^"&,\s}]{1,})', re.IGNORECASE),
)


CODE_RE = re.compile(r"^[A-Za-zА-Яа-я]{2,}\s*[-\s]\s*\d{3,}$")


def extract_subject_code(text: str) -> str:
    """Достаёт рабочий код заявки из «темы», если он там есть.

    В этом ServiceDesk тема выглядит как «SUTSPROD-17353334» — именно по нему
    заявку узнают, а не по REQ-номеру. Если тема обычная («Не работает принтер»),
    возвращается пустая строка.
    """
    value = (text or "").strip()
    if not value or len(value) > 40:
        return ""
    return value if CODE_RE.match(value) else ""


def extract_total(data: dict) -> int:
    """Достаёт общее количество по фильтру из ответа, если сервер его сообщает.

    Раньше это делалось только для одного эндпоинта — если рабочим оказывался
    другой, total оставался нулём и пагинация молча отключалась.
    """
    for candidate in (data.get("data"), data):
        if not isinstance(candidate, dict):
            continue
        pagination = candidate.get("pagination")
        if isinstance(pagination, dict):
            total = pagination.get("total")
            if isinstance(total, (int, float)) and not isinstance(total, bool):
                return int(total)
    return 0


def parse_notification_widget_fields(payload: dict[str, Any]) -> dict[str, str | None]:
    """Достаёт два поля оборудования из ответа виджета SimpleOne."""
    if not isinstance(payload, dict) or payload.get("status") != "OK":
        raise ValueError("Виджет SimpleOne вернул ответ без status=OK")
    data = payload.get("data")
    if isinstance(data, dict):
        data = data.get("data", data)
    if not isinstance(data, dict):
        raise ValueError("В ответе виджета отсутствует объект data")
    rows = data.get("columnsAndRowsStructure")
    if not isinstance(rows, list):
        raise ValueError("В ответе виджета отсутствует columnsAndRowsStructure")

    result: dict[str, str | None] = {
        "global_business_line": None,
        "install_to_type": None,
    }
    found: set[str] = set()
    for row in rows:
        if not isinstance(row, list):
            continue
        for cell in row:
            if not isinstance(cell, dict):
                continue
            name = cell.get("columnName")
            if name not in result:
                continue
            found.add(name)
            value = cell.get("value")
            if value is None or value == "notSet" or value == "":
                value = cell.get("displayValue")
            value = str(value).strip() if value is not None else ""
            result[name] = value if value and value.lower() not in {"notset", "не задано"} else None
    if found != set(result):
        raise ValueError("В ответе виджета отсутствуют нужные поля оборудования")
    return result


def unwrap_value(value: object, default: str = "") -> str:
    """Достаёт человекочитаемое значение из обёртки SimpleOne.

    Форматы, которые встречаются в ответах:
    - {"value": "текст", "color": "", ...}
    - {"value": {"database_value": "in_progress", "display_value": "В работе"}, ...}
    - готовые строки и None в старых эндпоинтах
    """
    current = value
    for _ in range(5):  # защита от неожиданной вложенности
        if current is None:
            return default
        if not isinstance(current, dict):
            text = str(current).strip()
            return text or default

        display = current.get("display_value")
        if isinstance(display, str) and display.strip():
            return display.strip()

        if "value" in current:
            current = current["value"]
            continue

        database = current.get("database_value")
        if database is not None:
            text = str(database).strip()
            return text or default

        return default

    return default


def format_sd_datetime(
    value: str, default: str = "", tz_name: str | None = None
) -> str:
    """Превращает «2026-10-31 14:29:41» в «31.10.2026 14:29».

    SimpleOne отдаёт API-время в UTC без зоны. Если передан ``tz_name``,
    значения форматов ``%Y-%m-%d...`` переводятся из UTC в этот пояс.
    Строки ``%d.%m.%Y`` считаются уже локальными для показа и не трогаются.
    Если формат незнакомый — возвращает исходную строку, чтобы не терять данные.
    """
    text = (value or "").strip()
    if not text:
        return default

    tz = None
    if tz_name:
        from sd_sla import resolve_timezone

        tz = resolve_timezone(tz_name)

    for source, target in (
        ("%Y-%m-%d %H:%M:%S", "%d.%m.%Y %H:%M"),
        ("%Y-%m-%d %H:%M", "%d.%m.%Y %H:%M"),
        ("%Y-%m-%d", "%d.%m.%Y"),
    ):
        try:
            parsed = datetime.strptime(text, source)
        except ValueError:
            continue
        if tz is not None and source.startswith("%Y-%m-%d"):
            parsed = parsed.replace(tzinfo=timezone.utc).astimezone(tz)
        return parsed.strftime(target)
    return text


def parse_sd_datetime(value: str) -> datetime | None:
    """Разбирает время из SD в datetime (без часового пояса).

    Нужен для SLA: в отличие от format_sd_datetime сохраняет секунды и не
    превращает неизвестный формат в строку — такое время просто не считается
    дедлайном, чтобы не присылать ложные алерты.
    """
    text = (value or "").strip()
    if not text:
        return None

    for fmt in (
        "%Y-%m-%d %H:%M:%S",
        "%Y-%m-%d %H:%M",
        "%Y-%m-%d",
        "%d.%m.%Y %H:%M:%S",
        "%d.%m.%Y %H:%M",
        "%d.%m.%Y",
    ):
        try:
            return datetime.strptime(text, fmt)
        except ValueError:
            continue
    return None


MIN_REAL_DEADLINE_YEAR = 2000

# Заголовок с секретом внешнего посредника (Yandex Cloud Function).
# Сам посредник публичный, поэтому без секрета его адрес смог бы
# использовать кто угодно.
RELAY_SECRET_HEADER = "X-Relay-Secret"

# Паузы перед повторами GET при таймауте. Логин не повторяем, чтобы не
# создавать серию неудачных входов в SD.
# Почему повторов стало больше одного: с хостинга часть запросов к SD виснет
# наглухо, а следующий проходит за 2 секунды (замерено 24.11.2026: 1,7 с
# против таймаута на том же URL). Дешевле повторить, чем ждать 70 с и упасть.
TRANSIENT_RETRY_DELAYS = (2.0, 5.0)

# Сколько эндпоинтов разрешено «перебрать» на одних таймаутах. Раньше на
# таймауте проверялись все 7 подряд — это до 7 × таймаут на один цикл.
MAX_TRANSIENT_ENDPOINTS = 2


def timeout_reason(detail: str) -> str:
    """Человеческая причина таймаута по фазе из ответа SD-прокси.

    Прокси отвечает 504 и пишет в тело этап: «connect», «send», «headers»
    или «body». По нему видно, где вязнет: в сети/фильтре по IP или
    на стороне самого ServiceDesk.
    """
    lowered = (detail or "").lower()
    if "connect" in lowered:
        return "таймаут подключения к SD (сеть или фильтр по IP)"
    if "send" in lowered or "headers" in lowered:
        return "SD принял запрос, но не ответил (нагрузка сервиса)"
    if "body" in lowered:
        return "SD начал отвечать, но не дослал данные (нагрузка сервиса)"
    return "таймаут при чтении ответа SD"


def normalize_deadline(
    value: str, tz_name: str | None = None
) -> tuple[str | None, datetime | None]:
    """Возвращает дедлайн для показа и для расчёта SLA.

    Показ переводится в ``tz_name`` (SD отдаёт UTC), а ``deadline_at``
    остаётся наивным UTC — по нему считается SLA и строится ключ дедлайна.
    SimpleOne отдаёт «01.01.1970 00:00», когда дедлайна нет. Это не срок:
    иначе SLA пришлёт ложную просрочку, а в уведомлении появится 1970 год.
    """
    text = (value or "").strip()
    if not text:
        return None, None

    parsed = parse_sd_datetime(text)
    if parsed is None or parsed.year < MIN_REAL_DEADLINE_YEAR:
        return None, None
    return format_sd_datetime(text, tz_name=tz_name) or None, parsed


def redact_secrets(text: str) -> str:
    """Прячет токены и пароли перед записью в лог.

    Логи на хостинге сохраняются и видны в панели, поэтому auth_key и пароль
    не должны попадать туда в открытом виде.
    """
    for pattern in _SECRET_PATTERNS:
        text = pattern.sub(lambda match: f"{match.group(1)}<скрыто>", text)
    return text


@dataclass(frozen=True)
class SDRequest:
    """Заявка из SD."""

    # Безопасный дефолт: заполняется через with_base_url() после парсинга.
    # Без аннотации — намеренно, чтобы не стало полем dataclass.
    _base_url = ""

    sys_id: str
    number: str
    short_description: str
    assigned_user: str
    sys_created_at: str
    state: str
    multicard_comment_ing: str
    multicard_request_type: str | None = None
    multicard_name_client: str | None = None
    multicard_pos: str | None = None
    multicard_terminal_address: str | None = None
    equipment_ownership: str | None = None
    installed_terminal_type: str | None = None
    terminal_id: str | None = None
    multicard_deadline: str | None = None
    resolved_at: str | None = None
    # Сырое API-время (UTC без зоны), нужно отчётам, где важны секунды.
    resolved_at_raw: str | None = None
    planning_state: str | None = None
    ab_spot_address: str | None = None
    hold_code: str | None = None
    table: str = "itsm_request"
    # Дедлайн СУТС для расчёта SLA: сырое время без потери секунд.
    deadline_at: datetime | None = None

    @property
    def url(self) -> str:
        """Ссылка на заявку в SD.

        SimpleOne открывает записи маршрутом SPA `/record/{таблица}/{sys_id}` —
        это видно в коде самого приложения: openRecord(essence, id) собирает
        «/record/» + essence + «/» + id. Прежний ServiceNow-формат
        `/nav_to.do?uri=itsm_request.do?sys_id=…` в SimpleOne даёт 404.
        """
        return f"{self._base_url}/record/{self.table}/{self.sys_id}"

    @property
    def code(self) -> str:
        """Рабочий код заявки из темы (например, «SUTSPROD-17353334»).

        Пустая строка, если тема — обычный текст.
        """
        return extract_subject_code(self.short_description)

    @property
    def display_name(self) -> str:
        """Как показывать заявку: код, если он есть, иначе REQ-номер."""
        return self.code or self.number

    def format_short(self, index: int = 0) -> str:
        """Карточка заявки для списков (/sd_dump)."""
        from sd_sla import address_of  # импорт внутри, чтобы не было цикла

        name = html.escape(self.display_name)
        link = html.escape(self.url)
        prefix = f"{index}. " if index else ""

        lines = [f'<b>{prefix}<a href="{link}">{name}</a></b>']

        # Адрес (из функции address_of)
        addr = address_of(self)
        if addr:
            lines.append(f"📍 {html.escape(addr)}")

        # Статус и тип в одну строку
        meta = []
        if self.state:
            meta.append(f"📊 {html.escape(self.state)}")
        if self.multicard_request_type:
            meta.append(f"🏷 {html.escape(self.multicard_request_type)}")
        if meta:
            lines.append(" | ".join(meta))

        # Исполнитель
        if self.assigned_user:
            lines.append(f"👤 {html.escape(self.assigned_user)}")

        # Даты (создана и дедлайн) в одну строку
        dates = []
        if self.sys_created_at:
            dates.append(f"🕒 {html.escape(self.sys_created_at)}")
        if self.multicard_deadline:
            dates.append(f"⏰ {html.escape(self.multicard_deadline)}")
        if dates:
            lines.append(" | ".join(dates))

        return "\n".join(lines)

    def __post_init__(self):
        # Хак: base_url не в dataclass, добавим через object.__setattr__
        pass

    def with_base_url(self, base_url: str) -> "SDRequest":
        """Возвращает копию с установленным base_url для генерации ссылок."""
        obj = SDRequest(
            sys_id=self.sys_id,
            number=self.number,
            short_description=self.short_description,
            assigned_user=self.assigned_user,
            sys_created_at=self.sys_created_at,
            state=self.state,
            multicard_comment_ing=self.multicard_comment_ing,
            multicard_request_type=self.multicard_request_type,
            multicard_name_client=self.multicard_name_client,
            multicard_pos=self.multicard_pos,
            multicard_terminal_address=self.multicard_terminal_address,
            equipment_ownership=self.equipment_ownership,
            installed_terminal_type=self.installed_terminal_type,
            terminal_id=self.terminal_id,
            multicard_deadline=self.multicard_deadline,
            resolved_at=self.resolved_at,
            resolved_at_raw=self.resolved_at_raw,
            planning_state=self.planning_state,
            ab_spot_address=self.ab_spot_address,
            hold_code=self.hold_code,
            table=self.table,
            deadline_at=self.deadline_at,
        )
        object.__setattr__(obj, "_base_url", base_url.rstrip("/"))
        return obj

    def format_notification(self, total_count: int = 0) -> str:
        """Форматирует заявку для уведомления в Telegram.

        Telegram разбирает HTML в тексте сообщения, а данные приходят из SD
        как есть: один «&» или «<» в теме — и сообщение будет отвергнуто
        с ошибкой разбора сущностей. Поэтому все значения экранируются.
        """

        def esc(value: object) -> str:
            return html.escape(str(value)) if value is not None else ""

        lines = [f"🆕 <b>Новая заявка: {esc(self.display_name)}</b>"]

        # Если в теме лежит рабочий код (SUTSPROD-…), он и есть заголовок:
        # REQ-номер и повтор темы пользователю не нужны — он открывает заявку
        # по ссылке ниже. Если кода нет, показываем REQ и саму тему.
        if not self.code:
            lines.append(f"📋 <b>Тема:</b> {esc(self.short_description)}")

        lines.extend([
            f"📍 <b>Статус:</b> {esc(self.state)}",
            f"👤 <b>Исполнитель:</b> {esc(self.assigned_user)}",
            f"🕒 <b>Создана:</b> {esc(self.sys_created_at)}",
        ])
        if total_count:
            lines.append(
                f"📊 <b>Всего по фильтру:</b> {esc(total_count)} "
                f"{plural_requests(total_count)}"
            )

        if self.multicard_comment_ing:
            comment = self.multicard_comment_ing[:300]
            if len(self.multicard_comment_ing) > 300:
                comment += "..."
            lines.append(f"💬 <b>Комментарий:</b> {esc(comment)}")

        if self.multicard_request_type:
            lines.append(f"🏷 <b>Тип заявки:</b> {esc(self.multicard_request_type)}")

        if self.multicard_name_client:
            lines.append(f"🏢 <b>Клиент:</b> {esc(self.multicard_name_client)}")

        if self.multicard_terminal_address:
            lines.append(f"📍 <b>Адрес терминала:</b> {esc(self.multicard_terminal_address)}")

        if self.multicard_pos:
            lines.append(f"🏪 <b>POS:</b> {esc(self.multicard_pos)}")

        lines.extend([
            f"🏢 <b>Принадлежность оборудования:</b> {esc(self.equipment_ownership or 'Не указано')}",
            f"🔧 <b>Тип устанавливаемого ТО:</b> {esc(self.installed_terminal_type or 'Не указан')}",
            f"🆔 <b>ID терминала:</b> {esc(self.terminal_id or 'Не указан')}",
        ])

        if self.planning_state:
            lines.append(f"📅 <b>Планирование:</b> {esc(self.planning_state)}")

        if self.multicard_deadline:
            lines.append(f"⏰ <b>Дедлайн СУТС:</b> {esc(self.multicard_deadline)}")

        lines.append(f"🔗 <a href=\"{html.escape(self.url)}\">Открыть в SD</a>")

        return "\n".join(lines)


class SDClient:
    """Клиент для работы с ServiceDesk API."""

    def __init__(self, cfg: Config) -> None:
        self.cfg = cfg
        self.base_url = cfg.sd_base_url.rstrip("/")
        # HTTP-запросы идут через посредника, если он включён; base_url
        # остаётся настоящим — из него строятся ссылки на заявки.
        # Приоритет: внешний релей (SD_PROXY_URL) → локальный прокси → прямой.
        self._http_base = self.base_url
        if cfg.sd_proxy_url:
            self._http_base = cfg.sd_proxy_url
            transport = "внешний relay"
        elif cfg.sd_proxy_port:
            self._http_base = f"http://127.0.0.1:{cfg.sd_proxy_port}"
            transport = "локальный proxy"
        else:
            transport = "прямое соединение"
        self._relay_secret = cfg.sd_proxy_secret
        log.info("ServiceDesk транспорт: %s", transport)
        self._login = cfg.sd_login
        self._password = cfg.sd_password
        self._verify_ssl = cfg.sd_verify_ssl
        self.session: aiohttp.ClientSession | None = None
        self._logged_in = False
        self._auth_key: str | None = None
        self._login_lock = asyncio.Lock()
        # Один релогин на вызов fetch_requests: не устраиваем серию неудачных
        # логинов при истёкшей сессии (это видно службе безопасности SD).
        self._relogin_attempted = False
        # Мягкие предупреждения последней загрузки (например, не открылась
        # страница 2). Их читает sd_watcher и не сбрасывает счётчик неудач.
        self.last_fetch_warnings: list[str] = []
        # Рабочий эндпоинт, найденный ранее — чтобы не перебирать все заново
        self._working_endpoint: str | None = None
        # Поддерживает ли сервер постраничную выдачу (проверяем один раз)
        self._pagination_supported: bool | None = None

    async def __aenter__(self) -> "SDClient":
        await self._ensure_session()
        return self

    async def __aexit__(self, exc_type, exc_val, exc_tb) -> None:
        await self.close()

    def _url(self, path: str) -> str:
        """Полный URL запроса к SD или к внешнему посреднику.

        urljoin здесь не годится: путь запроса абсолютный («/v1/...»), и он
        выбросил бы префикс функции Yandex
        (https://functions.yandexcloud.net/<id>).
        """
        return f"{self._http_base}{path if path.startswith('/') else '/' + path}"

    def _session_headers(self) -> dict[str, str]:
        """Заголовки всех запросов к SD (или к внешнему релею)."""
        headers = {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
            "Accept": "application/json, text/javascript, */*; q=0.01",
            "X-Requested-With": "XMLHttpRequest",
        }
        if self._relay_secret:
            headers[RELAY_SECRET_HEADER] = self._relay_secret
        return headers

    async def _ensure_session(self) -> None:
        if self.session is None or self.session.closed:
            # total=45 — весь запрос; sock_read=40 — чтение одного блока тела.
            # Прокси сдаётся на 35 с (_UPSTREAM_TIMEOUT), поэтому таймаут бота
            # больше него: сначала отвечает прокси, поток не остаётся висеть.
            # Зависший запрос теперь не ждём 70 с: короткий таймаут + повторы
            # дают шанс попасть на «живой» ответ за пару секунд.
            timeout = aiohttp.ClientTimeout(total=45, connect=10, sock_read=40)
            # Проверка сертификата обязательна: через это соединение уходят
            # логин и пароль. Отключать можно только при явной необходимости
            # (SD_VERIFY_SSL=false), например при самоподписанном сертификате.
            connector = aiohttp.TCPConnector(limit=10, ssl=self._verify_ssl)
            self.session = aiohttp.ClientSession(
                timeout=timeout,
                connector=connector,
                headers=self._session_headers(),
            )

    async def close(self) -> None:
        if self.session and not self.session.closed:
            await self.session.close()
        self._logged_in = False

    def _auth_methods(self) -> dict:
        """Все способы входа: имя из SD_AUTH_METHOD -> метод."""
        return {
            "simpleone": self._login_via_simpleone_api,
            "api_json": self._login_via_api_json,
            "auth_do": self._login_via_auth_do,
            "form": self._login_via_form,
            "get_params": self._login_via_get_params,
        }

    async def login(self) -> tuple[bool, str]:
        """Авторизация в SD выбранным методом (SD_AUTH_METHOD).

        Возвращает (успех, причина). Причина "auth" означает явный отказ в
        учётных данных: дальше стучаться нельзя, иначе в SD копится серия
        неудачных логинов под личной учёткой.
        """
        async with self._login_lock:
            if self._logged_in:
                return True, ""
            await self._ensure_session()

            methods = self._auth_methods()
            if self.cfg.sd_auth_method == "auto":
                order = list(methods.values())
            else:
                chosen = methods.get(self.cfg.sd_auth_method)
                if chosen is None:
                    return False, f"неизвестный SD_AUTH_METHOD: {self.cfg.sd_auth_method}"
                order = [chosen]

            last_reason = "unknown"
            for method in order:
                try:
                    ok, reason = await method()
                except asyncio.TimeoutError:
                    last_reason = "таймаут соединения (SD не ответил за 30 с)"
                    log.debug("Метод %s: таймаут", method.__name__)
                    continue
                # ClientSSLError — подкласс ClientConnectorError, поэтому
                # проверяем TLS раньше: иначе причина «ошибка TLS» недостижима.
                except aiohttp.ClientSSLError as exc:
                    last_reason = f"ошибка TLS: {exc}"
                    log.debug("Метод %s: ssl error", method.__name__)
                    continue
                except aiohttp.ClientConnectorError as exc:
                    last_reason = f"не удалось подключиться: {exc}"
                    log.debug("Метод %s: connector error", method.__name__)
                    continue
                except Exception as exc:
                    text = str(exc).strip()
                    last_reason = (f"{type(exc).__name__}: {text}"
                                   if text else type(exc).__name__)
                    log.debug("Метод %s упал: %s", method.__name__, last_reason)
                    continue

                if ok:
                    return True, ""
                last_reason = reason or "unknown"
                if reason == "auth":
                    # Неверный пароль — дальше стучаться нет смысла
                    return False, "auth"
            return False, last_reason

    async def _login_via_api_json(self) -> tuple[bool, str]:
        """JSON API авторизация: /api/now/auth/login (ServiceNow style)."""
        assert self.session is not None
        auth_url = self._url("/api/now/auth/login")
        async with self.session.post(auth_url, json={"username": self._login, "password": self._password}) as resp:
            log.info("POST %s -> HTTP %s", auth_url, resp.status)
            if resp.status == 401:
                return False, "auth"
            if resp.status == 200:
                data = await resp.json()
                if data.get("result", {}).get("session_id"):
                    self._logged_in = True
                    log.info("Успешная авторизация через /api/now/auth/login")
                    return True, ""
                return False, "session_id не найден в ответе"
            return False, f"HTTP {resp.status}"

    async def _login_via_simpleone_api(self) -> tuple[bool, str]:
        """SimpleOne API авторизация: /v1/auth/login."""
        assert self.session is not None
        auth_url = self._url("/v1/auth/login")
        payload = {"username": self._login, "password": self._password}

        async with self.session.post(auth_url, json=payload) as resp:
            log.info("POST %s -> HTTP %s", auth_url, resp.status)
            text = await resp.text()
            log.info("RAW ответ от %s: %s", auth_url, redact_secrets(text[:500]))
            if resp.status == 401:
                return False, "auth"
            if resp.status != 200:
                return False, f"HTTP {resp.status}"
            data = json.loads(text)
            # Ищем auth_key в ответе
            auth_key = data.get("data", {}).get("auth_key")
            if auth_key:
                self._auth_key = auth_key
                self._logged_in = True
                log.info("Успешная авторизация через /v1/auth/login, auth_key получен")
                return True, ""
            log.warning("auth_key не найден в ответе: %s", redact_secrets(str(data)))
            return False, "auth_key не найден в ответе"

    async def _login_via_auth_do(self) -> tuple[bool, str]:
        """Альтернативный эндпоинт: /auth.do."""
        assert self.session is not None
        auth_url = self._url("/auth.do")
        payload = {
            "user_name": self._login,
            "user_password": self._password,
            "remember_me": "true",
        }
        async with self.session.post(auth_url, data=payload) as resp:
            log.info("POST %s -> HTTP %s", auth_url, resp.status)
            if resp.status == 401:
                return False, "auth"
            if resp.status in (200, 302):
                text = await resp.text()
                if "logout" in text.lower() or "sign out" in text.lower() or resp.status == 302:
                    self._logged_in = True
                    log.info("Успешная авторизация через /auth.do")
                    return True, ""
                return False, "auth"
            return False, f"HTTP {resp.status}"

    async def _login_via_form(self) -> tuple[bool, str]:
        """Стандартная форма логина: GET /login.do + POST на action из формы."""
        assert self.session is not None

        # 1. Получаем страницу логина
        login_page_url = self._url("/login.do")
        async with self.session.get(login_page_url) as resp:
            log.info("GET %s -> HTTP %s", login_page_url, resp.status)
            if resp.status == 401:
                return False, "auth"
            if resp.status != 200:
                return False, f"HTTP {resp.status}"
            login_page = await resp.text()

        # DEBUG: сохраняем HTML для анализа (не критично для работы — не роняем логин)
        try:
            debug_path = self.cfg.data_dir / "login_page.html"
            debug_path.parent.mkdir(parents=True, exist_ok=True)
            debug_path.write_text(login_page, encoding="utf-8")
            log.info("HTML страницы логина сохранён: %s (%d байт)", debug_path, len(login_page))
        except OSError as exc:
            log.debug("Не удалось сохранить HTML страницы логина: %s", exc)

        # Извлекаем user_token (CSRF)
        match = USER_TOKEN_RE.search(login_page)
        user_token = match.group(1) if match else ""
        if not user_token:
            log.debug("user_token не найден на странице логина")
            return False, "user_token не найден на странице логина"
        log.debug("user_token: %s", user_token[:20] + "...")

        # Извлекаем action формы логина
        form_action = self._extract_form_action(login_page)
        log.info("Form action: %s", form_action)
        if not form_action:
            return False, "форма логина не найдена"

        # 2. POST логин на правильный URL
        login_url = self._url(form_action)
        payload = {
            "user_name": self._login,
            "user_password": self._password,
            "remember_me": "true",
            "user_token": user_token,
        }

        async with self.session.post(login_url, data=payload) as resp:
            log.info("POST %s -> HTTP %s", login_url, resp.status)
            if resp.status == 401:
                return False, "auth"
            if resp.status not in (200, 302):
                return False, f"HTTP {resp.status}"
            text = await resp.text()
            if "logout" in text.lower() or "sign out" in text.lower() or resp.status == 302:
                self._logged_in = True
                log.info("Успешная авторизация через форму")
                return True, ""
            return False, "auth"

    def _extract_form_action(self, html: str) -> str | None:
        """Извлекает action из формы логина."""
        import re
        # Ищем <form ... action="...">
        match = re.search(r'<form[^>]*action\s*=\s*["\']([^"\']+)["\']', html, re.IGNORECASE)
        if match:
            return match.group(1)
        # Fallback: ищем form с id или name
        match = re.search(r'<form[^>]*(?:id|name)\s*=\s*["\']login["\'][^>]*action\s*=\s*["\']([^"\']+)["\']', html, re.IGNORECASE)
        if match:
            return match.group(1)
        return None

    async def _login_via_get_params(self) -> tuple[bool, str]:
        """GET с параметрами: /login.do?user_name=...&user_password=..."""
        assert self.session is not None
        auth_url = self._url("/login.do")
        params = {
            "user_name": self._login,
            "user_password": self._password,
            "remember_me": "true",
        }
        async with self.session.get(auth_url, params=params) as resp:
            log.info("GET %s -> HTTP %s", auth_url, resp.status)
            if resp.status == 401:
                return False, "auth"
            if resp.status in (200, 302):
                text = await resp.text()
                if "logout" in text.lower() or "sign out" in text.lower() or resp.status == 302:
                    self._logged_in = True
                    log.info("Успешная авторизация через GET параметры")
                    return True, ""
                return False, "auth"
            return False, f"HTTP {resp.status}"

    async def fetch_requests(
        self,
        view: str = "Default",
        condition: str = "",
        limit: int = 100,
        offset: int = 0,
    ) -> tuple[list[SDRequest], int]:
        """Получает список заявок с заданным фильтром.

        Returns:
            tuple: (список заявок, общее количество по фильтру)
        """
        # Новый вызов — новая попытка релогина: не больше одной на проверку.
        self._relogin_attempted = False
        self.last_fetch_warnings = []

        ok, reason = await self.login()
        if not ok:
            if reason == "auth":
                raise RuntimeError(
                    "Неверный логин или пароль SD (SD_LOGIN/SD_PASSWORD)")
            raise RuntimeError(f"SD недоступен: {reason}")

        await self._ensure_session()
        assert self.session is not None

        # Подготавливаем заголовки с auth_key
        headers = {"Accept": "application/json"}
        if self._auth_key:
            headers["X-Auth-Key"] = self._auth_key
            headers["Authorization"] = f"Bearer {self._auth_key}"

        # Пробуем разные варианты API эндпоинтов (SimpleOne сначала)
        endpoints = [
            # SimpleOne API v1 — разные форматы
            ("/v1/itsm_request", {
                "limit": limit,
                "offset": offset,
                "display_value": "true",
                "fields": "sys_id,number,short_description,assigned_user,sys_created_at,state,multicard_comment_ing,multicard_request_type,multicard_name_client,multicard_pos,multicard_terminal_address,global_business_line,install_to_type,multicard_id_terminal,multicard_deadline,resolved_at,planning_state,ab_spot_address,hold_code",
            }),
            ("/v1/table/itsm_request", {
                "limit": limit,
                "offset": offset,
            }),
            ("/v1/data/itsm_request", {
                "limit": limit,
                "offset": offset,
            }),
            ("/v1/records/itsm_request", {
                "limit": limit,
                "offset": offset,
            }),
            ("/v1/search/itsm_request", {
                "limit": limit,
                "offset": offset,
            }),
            ("/v1/list/itsm_request", {
                "limit": limit,
                "offset": offset,
            }),
            # ServiceNow Table API
            ("/api/now/table/itsm_request", {
                "sysparm_limit": limit,
                "sysparm_offset": offset,
                "sysparm_display_value": "true",
                "sysparm_exclude_reference_link": "true",
                "sysparm_fields": "sys_id,number,short_description,assigned_user,sys_created_at,state,multicard_comment_ing,multicard_request_type,multicard_name_client,multicard_pos,multicard_terminal_address,global_business_line,install_to_type,multicard_id_terminal,multicard_deadline,resolved_at,planning_state,ab_spot_address,hold_code",
            }),
            # Service Catalog API
            ("/api/sn_sc/servicecatalog/items", {}),
            # list.do (как в браузере)
            ("/list/itsm_request", {}),
        ]

        # Рабочий эндпоинт, найденный в прошлый раз, пробуем первым
        if self._working_endpoint:
            endpoints.sort(key=lambda item: item[0] != self._working_endpoint)

        last_error: str | None = None
        last_error_kind = "unknown"
        last_transient_error: str | None = None

        async def _fetch_page(
            endpoint: str,
            default_params: dict,
            page_number: int,
            retry: bool = True,
        ) -> tuple[list[SDRequest], int] | None:
            """Запрашивает одну страницу. None — эндпоинт не подошёл.

            SimpleOne листает параметром `page` (нумерация с 1) и игнорирует
            offset/limit: проверено на живом API — page=2 отдаёт остаток списка.
            Для ServiceNow-подобных эндпоинтов параллельно передаём offset.
            """
            nonlocal last_error, last_error_kind
            last_error_kind = "unknown"
            url = self._url(endpoint)
            params = dict(default_params)
            if view:
                params["sysparm_view"] = view
            if condition:
                params["condition"] = condition

            params["page"] = page_number
            page_offset = (page_number - 1) * 20  # сервер всё равно отдаёт не больше 20
            if "offset" in params:
                params["offset"] = page_offset
            if "sysparm_offset" in params:
                params["sysparm_offset"] = page_offset

            try:
                async with self.session.get(url, params=params, headers=headers) as resp:
                    text = await resp.text()
                    log.debug("Ответ %s: HTTP %s, %s...", endpoint, resp.status, text[:200])

                    if resp.status in (401, 403):
                        log.warning("Сессия истекла (401/403), пробуем релогин")
                        self._logged_in = False
                        self._auth_key = None
                        if retry and not self._relogin_attempted:
                            self._relogin_attempted = True
                            ok, reason = await self.login()
                            if ok:
                                return await _fetch_page(endpoint, default_params,
                                                         page_number, retry=False)
                            raise RuntimeError(
                                f"Сессия истекла, релогин не удался: {reason}")
                        last_error = f"HTTP {resp.status}"
                        last_error_kind = "auth"
                        return None

                    if resp.status != 200:
                        last_error = f"HTTP {resp.status}"
                        if resp.status == 504:
                            # Прокси отдаёт 504, когда SD не ответил за свой
                            # таймаут. В теле — этап, на котором вязнет.
                            last_error = timeout_reason(text)
                            last_error_kind = "transient"
                        elif resp.status >= 500 or resp.status == 429:
                            last_error_kind = "transient"
                        else:
                            last_error_kind = "unsuitable"
                        log.debug("Эндпоинт %s вернул %s", endpoint, resp.status)
                        return None

                    try:
                        data = json.loads(text)
                    except Exception:
                        last_error = "ответ SD не JSON"
                        last_error_kind = "unsuitable"
                        log.warning("Эндпоинт %s вернул не JSON: %s...", endpoint, text[:200])
                        return None

                    last_error_kind = "ok"
                    items = self._parse_response(data, endpoint)
                    return items, extract_total(data)

            except asyncio.TimeoutError:
                # Таймаут может случиться не только в login(), но и здесь:
                # SD отдал заголовки, а тело читается дольше ClientTimeout.
                # Без этой ветки наружу уходил голый TimeoutError с пустым
                # str(), и в автопаузе было "Причина: TimeoutError: ".
                last_error = "таймаут при чтении ответа SD"
                last_error_kind = "transient"
                log.warning(
                    "Таймаут при запросе %s (страница %d) — пропускаю страницу",
                    endpoint,
                    page_number,
                )
                return None
            except aiohttp.ClientError as e:
                last_error = str(e) or type(e).__name__
                last_error_kind = "transient"
                log.debug("Ошибка запроса к %s: %s", endpoint, e)
                return None

        async def _fetch_page_retrying(
            endpoint: str,
            default_params: dict,
            page_number: int,
        ) -> tuple[list[SDRequest], int] | None:
            """Страница с повторами: зависший запрос дешевле повторить.

            Возвращает None, если страницу не удалось получить ни с одной
            попытки. Первый этап «эндпоинт не подошёл» (404, HTML) не
            повторяется: повтор имеет смысл только для таймаутов и 5xx.
            """
            nonlocal last_error, last_error_kind
            attempts = 1 + len(TRANSIENT_RETRY_DELAYS)
            for attempt in range(1, attempts + 1):
                started = time.monotonic()
                result = await _fetch_page(endpoint, default_params, page_number)
                elapsed = time.monotonic() - started
                if result is not None:
                    log.info(
                        "Страница %d получена за %.1f с (попытка %d/%d)",
                        page_number,
                        elapsed,
                        attempt,
                        attempts,
                    )
                    return result
                if last_error_kind != "transient" or attempt == attempts:
                    return None
                base_delay = TRANSIENT_RETRY_DELAYS[attempt - 1]
                delay = base_delay * random.uniform(0.8, 1.2) if base_delay else 0.0
                log.warning(
                    "Страница %d не ответила (%s) за %.1f с — попытка %d/%d, "
                    "повтор через %.0f с",
                    page_number,
                    last_error,
                    elapsed,
                    attempt,
                    attempts,
                    delay,
                )
                await asyncio.sleep(delay)
            return None

        consecutive_transient = 0

        for endpoint, default_params in endpoints:
            is_working = endpoint == self._working_endpoint
            first = await _fetch_page_retrying(endpoint, default_params, 1)
            if first is None:
                kind = last_error_kind
                if kind == "auth":
                    raise RuntimeError(last_error or "сессия SD истекла")
                if kind == "transient":
                    consecutive_transient += 1
                    last_transient_error = last_error
                    # Рабочий эндпоинт не отвечает — перебирать чужие API
                    # бессмысленно: это добавляет к циклу по таймауту на каждый.
                    if is_working or consecutive_transient >= MAX_TRANSIENT_ENDPOINTS:
                        raise RuntimeError(
                            last_error or "таймаут при чтении ответа SD")
                    log.warning(
                        "Эндпоинт %s не ответил (%s) — пробую следующий",
                        endpoint,
                        last_error,
                    )
                    continue
                continue

            items, total = first
            self._working_endpoint = endpoint
            log.info("Эндпоинт %s рабочий, заявок на странице: %d (всего %d)", endpoint, len(items), total)

            # Догружаем остальные страницы: сервер отдаёт не больше 20 за раз,
            # а по фильтру их может быть больше. Важно для полноты: если за
            # интервал придёт больше 20 новых заявок, часть уехала бы на
            # следующие страницы и не была бы замечена.
            # Если сервер не сообщает total, всё равно листаем: пока страницы
            # полные, вероятно есть продолжение.
            max_items = min(total, 200) if total else min(limit, 200)
            max_items = max(max_items, len(items))
            seen_sys_ids = {req.sys_id for req in items}
            page_number = 1
            page_size = len(items)
            pagination_stopped_early = False
            while (
                len(items) < max_items
                and page_size > 0
                and page_number < 10
                and self._pagination_supported is not False
            ):
                page_number += 1
                nxt = await _fetch_page_retrying(endpoint, default_params, page_number)
                if not nxt or not nxt[0]:
                    pagination_stopped_early = True
                    if last_error_kind == "auth":
                        raise RuntimeError(last_error or "сессия SD истекла")
                    if total and len(items) < total:
                        reason = (
                            last_error if last_error_kind == "transient"
                            else "страница вернула пустой результат раньше total"
                        )
                        warning = (
                            f"страница {page_number} не загружена: получено "
                            f"{len(items)} {plural_requests(len(items))} из "
                            f"{total} {plural_requests(total)}; {reason}"
                        )
                        self.last_fetch_warnings.append(warning)
                        log.warning("%s", warning)
                    break
                fresh = [req for req in nxt[0] if req.sys_id not in seen_sys_ids]
                if not fresh:
                    pagination_stopped_early = True
                    # Сервер не умеет листать — не долбим его каждую минуту
                    self._pagination_supported = False
                    if total and len(items) < total:
                        warning = (
                            f"пагинация не вернула новых записей на странице {page_number}; "
                            f"получено {len(items)} {plural_requests(len(items))} "
                            f"из {total} {plural_requests(total)}"
                        )
                        self.last_fetch_warnings.append(warning)
                        log.warning("%s", warning)
                    elif not total:
                        warning = (
                            f"пагинация не вернула новых записей на странице {page_number}; "
                            "total отсутствует, полноту списка подтвердить нельзя"
                        )
                        self.last_fetch_warnings.append(warning)
                        log.warning("%s", warning)
                    log.info(
                        "Страница %d не дала новых записей (%d из %d). "
                        "Дальше берём только первую страницу.",
                        page_number,
                        len(items),
                        total,
                    )
                    break
                self._pagination_supported = True
                seen_sys_ids.update(req.sys_id for req in fresh)
                items.extend(fresh)
                page_size = len(nxt[0])
                log.info("Догружена страница %d: всего %d из %d", page_number, len(items), total)

            if page_number >= 10 and not pagination_stopped_early:
                if total and len(items) < total:
                    warning = (
                        f"достигнут лимит страниц: получено {len(items)} "
                        f"{plural_requests(len(items))} из {total} {plural_requests(total)}"
                    )
                elif not total:
                    warning = (
                        f"достигнут лимит страниц: получено {len(items)} "
                        f"{plural_requests(len(items))}; total отсутствует, "
                        "полноту списка подтвердить нельзя"
                    )
                else:
                    warning = ""
                if warning:
                    self.last_fetch_warnings.append(warning)
                    log.warning("%s", warning)

            # Убираем возможные дубли между страницами
            unique: dict[str, SDRequest] = {}
            for req in items:
                unique.setdefault(req.sys_id, req)
            result = list(unique.values())
            if len(result) != len(items):
                log.info("После дедупликации заявок: %d", len(result))
            return result, total

        if last_transient_error:
            raise RuntimeError(last_transient_error)
        raise RuntimeError(f"Все эндпоинты вернули ошибку. Последняя: {last_error}")

    def _parse_response(self, data: dict, endpoint: str) -> list[SDRequest]:
        """Парсит ответ API в список SDRequest."""
        items = []

        # Разные форматы ответа для разных эндпоинтов
        if "result" in data and isinstance(data["result"], list):
            # Table API: { "result": [ {...}, {...} ] }
            raw_items = data["result"]
        elif "data" in data and "items" in data["data"]:
            # list.do JSON: { "data": { "items": [ {...}, {...} ] } }
            raw_items = data["data"]["items"]
        elif "items" in data:
            raw_items = data["items"]
        else:
            log.warning("Неизвестный формат ответа от %s: keys=%s", endpoint, list(data.keys()))
            return []

        for item in raw_items:
            try:
                req = self._parse_item(item)
                if req:
                    items.append(req.with_base_url(self.base_url))
            except Exception:
                log.exception("Ошибка парсинга заявки: %s", item.get("sys_id", "unknown"))

        log.info("Получено заявок: %d (эндпоинт: %s)", len(items), endpoint)
        return items

    async def fetch_notification_fields(self, request: SDRequest) -> SDRequest:
        """Обогащает новую заявку полями из виджета её карточки."""
        ok, reason = await self.login()
        if not ok:
            raise RuntimeError(f"Не удалось авторизоваться для чтения полей заявки: {reason}")
        await self._ensure_session()
        assert self.session is not None
        headers = {"Accept": "application/json", "Content-Type": "application/json"}
        if self._auth_key:
            headers["X-Auth-Key"] = self._auth_key
            headers["Authorization"] = f"Bearer {self._auth_key}"
        url = self._url("/v1/widget/run-server-script/174541960002097355")
        body = {
            "isVisible": False,
            "action": "INIT",
            "desktopSize": True,
            "isSkeletonVisible": True,
            "recordId": request.sys_id,
            "tableName": request.table,
        }
        text = ""
        retry_delays = (1.0, 3.0)
        for attempt in range(len(retry_delays) + 1):
            try:
                async with self.session.post(url, json=body, headers=headers) as response:
                    text = await response.text()
                    if response.status == 200:
                        break
                    transient = response.status in (408, 429) or response.status >= 500
                    if not transient or attempt == len(retry_delays):
                        raise RuntimeError(
                            f"Виджет заявки вернул HTTP {response.status}: {text[:300]}"
                        )
                    delay = retry_delays[attempt] * random.uniform(0.8, 1.2)
                    log.warning(
                        "Виджет заявки временно ответил HTTP %d; повтор %d/%d через %.1f с",
                        response.status, attempt + 1, len(retry_delays), delay,
                    )
            except (asyncio.TimeoutError, aiohttp.ClientError) as exc:
                if attempt == len(retry_delays):
                    raise RuntimeError(
                        f"Виджет заявки недоступен после {attempt + 1} попыток: {type(exc).__name__}"
                    ) from exc
                delay = retry_delays[attempt] * random.uniform(0.8, 1.2)
                log.warning(
                    "Ошибка сети виджета (%s); повтор %d/%d через %.1f с",
                    type(exc).__name__, attempt + 1, len(retry_delays), delay,
                )
            if attempt < len(retry_delays):
                await asyncio.sleep(delay)
        try:
            payload = json.loads(text)
        except (TypeError, json.JSONDecodeError) as exc:
            raise RuntimeError("Виджет заявки вернул некорректный JSON") from exc
        fields = parse_notification_widget_fields(payload)
        return replace(
            request,
            equipment_ownership=fields["global_business_line"],
            installed_terminal_type=fields["install_to_type"],
        ).with_base_url(request._base_url or self.base_url)

    def _parse_item(self, item: dict) -> SDRequest | None:
        """Парсит один элемент в SDRequest."""
        # Поля приходят в обёртке SimpleOne:
        #   {"value": {"database_value": ..., "display_value": ...}, "color": ...}
        # или {"value": "текст", ...}. Раньше разворачивался только один
        # уровень, и в уведомление попадал дамп внутреннего словаря.
        def get_val(key: str, default: str = "") -> str:
            return unwrap_value(item.get(key), default)

        def get_date(key: str, default: str = "") -> str:
            return format_sd_datetime(
                unwrap_value(item.get(key), default),
                default,
                tz_name=self.cfg.sd_timezone,
            )

        sys_id = item.get("sys_id", "")
        number = get_val("number")
        if not number or not sys_id:
            return None

        deadline_display, deadline_at = normalize_deadline(
            unwrap_value(item.get("multicard_deadline")),
            tz_name=self.cfg.sd_timezone,
        )

        return SDRequest(
            sys_id=sys_id,
            number=number,
            short_description=get_val("short_description"),
            assigned_user=get_val("assigned_user"),
            sys_created_at=get_date("sys_created_at"),
            state=get_val("state"),
            multicard_comment_ing=get_val("multicard_comment_ing"),
            multicard_request_type=get_val("multicard_request_type") or None,
            multicard_name_client=get_val("multicard_name_client") or None,
            multicard_pos=get_val("multicard_pos") or None,
            multicard_terminal_address=get_val("multicard_terminal_address") or None,
            equipment_ownership=get_val("global_business_line") or None,
            installed_terminal_type=get_val("install_to_type") or None,
            terminal_id=get_val("multicard_id_terminal") or None,
            multicard_deadline=deadline_display,
            resolved_at=get_date("resolved_at") or None,
            resolved_at_raw=get_val("resolved_at") or None,
            planning_state=get_val("planning_state") or None,
            ab_spot_address=get_val("ab_spot_address") or None,
            hold_code=get_val("hold_code") or None,
            table=get_val("__table_name") or "itsm_request",
            deadline_at=deadline_at,
        )


async def test_sd_client(cfg: Config) -> None:
    """Тестовый запуск клиента."""
    print(f"Подключение к {cfg.sd_base_url}...")
    print(f"Логин: {cfg.sd_login}")

    async with SDClient(cfg) as client:
        requests, total = await client.fetch_requests(
            view=cfg.sd_view,
            condition=cfg.sd_condition,
            limit=10,
        )

        print(f"\nНайдено заявок: {len(requests)} (total={total})")
        for req in requests[:5]:
            print(f"\n--- {req.number} ---")
            print(req.format_notification(total_count=total))


if __name__ == "__main__":
    import sys
    sys.path.insert(0, str(Path(__file__).parent))
    from config import load_config

    logging.basicConfig(level=logging.INFO, format="%(asctime)s | %(levelname)-8s | %(name)s | %(message)s")

    try:
        cfg = load_config()
        if not cfg.sd_enabled:
            print("SD_ENABLED=false в .env — включи и заполни SD_LOGIN/SD_PASSWORD")
            sys.exit(1)
        asyncio.run(test_sd_client(cfg))
    except Exception as e:
        log.exception("Ошибка: %s", e)
        sys.exit(1)
