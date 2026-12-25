#!/usr/bin/env python
"""
data_extractor.py - Извлечение данных для УПД из PostgreSQL или JSON.
Использует LoggingConnection для логирования запросов.
Поддерживает .pgpass для аутентификации.

Основной источник данных — функция rep.bill_doc_details_j(bill_no, 'ЭДО'),
возвращающая jsonb. Позиции счёта извлекаются отдельным запросом, так как
функция их не возвращает.

Адреса продавца/покупателя берутся из таблицы ext.gran_address по ОГРН,
для покупателя при отсутствии — запрос в DaData с сохранением в БД.

_load_from_db()
basis_doc_name="Договор продажи",
basis_doc_number="КИП4828",
transport_info="самовывоз",
incoterms="EXW",
incoterms_version="2020",
Signer: auth_method="1",  # по умолчанию без доверенности
"""

import json
import logging
import os
import re
import uuid
from contextlib import contextmanager
from datetime import date, datetime
from typing import Any, Dict, List, Optional, Tuple, Union

import psycopg2
import psycopg2.extras
import psycopg2.pool
from psycopg2 import sql
from psycopg2.extras import LoggingConnection, LoggingCursor

import errors
import save_address
import suggest_party
from db_mapping import (AddressGAR, AddressRF, Bank, BillData, BillItem, Buyer,
                        InfField1, MchdData, NomerTip, PaymentDoc, Seller,
                        Signer, SoprDoc, Tax, TipNaim, VidNaim, VidNaimKod)
from errors import build_model

REGIONS_RU = {
    "01": "Республика Адыгея",
    "02": "Республика Башкортостан",
    "03": "Республика Бурятия",
    "04": "Республика Алтай",
    "05": "Республика Дагестан",
    "06": "Республика Ингушетия",
    "07": "Кабардино‑Балкарская Республика",
    "08": "Республика Калмыкия",
    "09": "Карачаево‑Черкесская Республика",
    "10": "Республика Карелия",
    "11": "Республика Коми",
    "12": "Республика Марий Эл",
    "13": "Республика Мордовия",
    "14": "Республика Саха (Якутия)",
    "15": "Республика Северная Осетия — Алания",
    "16": "Республика Татарстан",
    "17": "Республика Тыва",
    "18": "Удмуртская Республика",
    "19": "Республика Хакасия",
    "20": "Чеченская Республика",
    "21": "Чувашская Республика",
    "22": "Алтайский край",
    "23": "Краснодарский край",
    "24": "Красноярский край",
    "25": "Приморский край",
    "26": "Ставропольский край",
    "27": "Хабаровский край",
    "28": "Амурская область",
    "29": "Архангельская область",
    "30": "Астраханская область",
    "31": "Белгородская область",
    "32": "Брянская область",
    "33": "Владимирская область",
    "34": "Волгоградская область",
    "35": "Вологодская область",
    "36": "Воронежская область",
    "37": "Ивановская область",
    "38": "Иркутская область",
    "39": "Калининградская область",
    "40": "Калужская область",
    "41": "Камчатский край",
    "42": "Кемеровская область — Кузбасс",
    "43": "Кировская область",
    "44": "Костромская область",
    "45": "Курганская область",
    "46": "Курская область",
    "47": "Ленинградская область",
    "48": "Липецкая область",
    "49": "Магаданская область",
    "50": "Московская область",
    "51": "Мурманская область",
    "52": "Нижегородская область",
    "53": "Новгородская область",
    "54": "Новосибирская область",
    "55": "Омская область",
    "56": "Оренбургская область",
    "57": "Орловская область",
    "58": "Пензенская область",
    "59": "Пермский край",
    "60": "Псковская область",
    "61": "Ростовская область",
    "62": "Рязанская область",
    "63": "Самарская область",
    "64": "Саратовская область",
    "65": "Сахалинская область",
    "66": "Свердловская область",
    "67": "Смоленская область",
    "68": "Тамбовская область",
    "69": "Тверская область",
    "70": "Томская область",
    "71": "Тульская область",
    "72": "Тюменская область",
    "73": "Ульяновская область",
    "74": "Челябинская область",
    "75": "Забайкальский край",
    "76": "Ярославская область",
    "77": "Москва",
    "78": "Санкт‑Петербург",
    "79": "Еврейская автономная область",
    "83": "Ненецкий автономный округ",
    "86": "Ханты‑Мансийский автономный округ — Югра",
    "87": "Чукотский автономный округ",
    "89": "Ямало‑Ненецкий автономный округ",
    "91": "Республика Крым",
    "92": "Севастополь"
}

FACT_HOUSING_NAME = (
    "ДОКУМЕНТ об отгрузке товаров (выполнении работ), передаче "
    "имущественных прав (документ об оказании услуг)"
)
DOC_NAME_OPERATOR = "Универсальный передаточный документ"

# Лимиты XSD для АдрРФ
_XSD_LIMITS_RF = {
    "postal_code": 6,      # length=6
    "region_name": 51,
    "district": 255,
    "city": 255,
    "locality": 255,
    "street": 255,
    "house": 50,
    "building": 50,
    "apartment": 50,
    "extra_info": 1000,
}

""" Наши ID для ЭДО Лайт
Автоматика: 2LT-11001972830
АРКОМ: 2LT-11004384984
ОСЗ: 2LT-11004334116
КИПСПБ: 2LT-11000833475
ТДЭС: 2LT-11004343446
КСЗ: 2LT-11004780782

### ПЕСОЧНИЦА ###
Автоматика: 2LT-600070554
АРКОМ: 2LT-600072817
ОСЗ: 2LT-600070624
КИПСПБ: 2LT-600072763
ТДЭС: 2LT-600072775
КСЗ: 2LT-600076998
"""


logger = logging.getLogger(__name__)

# ======================================================================
# Вспомогательные парсеры
# ======================================================================


def _parse_date(value: Any) -> Optional[date]:
    """
    Преобразует различные представления даты в datetime.date.

    Поддерживаемые форматы:
        date / datetime                    → соответствующая дата
        '2026-11-13'                       → ISO date
        '2026-11-13T00:00:00'              → ISO datetime
        '2026-11-13T00:00:00+03:00'        → ISO datetime с таймзоной
        '2026-11-13 00:00:00'              → ISO с пробелом (Python 3.11+)
        '13.11.2026'                       → ДД.ММ.ГГГГ
    """
    if value is None:
        return None

    # datetime — раньше date, т.к. datetime является подклассом date
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value

    s = str(value).strip()
    if not s:
        return None

    # 1. ISO date / datetime (включая 'T', таймзону, микросекунды)
    try:
        return datetime.fromisoformat(s).date()
    except ValueError:
        pass

    # 2. ДД.ММ.ГГГГ
    try:
        return datetime.strptime(s, "%d.%m.%Y").date()
    except ValueError:
        pass

    logger.warning("Не удалось разобрать дату: %r", value)
    return None


def _parse_fio(fio: str) -> Tuple[str, str, str]:
    """
    Разбирает строку вида "Иванов И.И." в (Фамилия, Имя, Отчество).
    Возвращает пустые строки, если части не найдены.
    """
    if not fio:
        return "", "", ""
    parts = fio.strip().split()
    last = parts[0] if len(parts) > 0 else ""
    first = parts[1] if len(parts) > 1 else ""
    middle = parts[2] if len(parts) > 2 else ""
    return last, first, middle


_ATTORNEY_DATE_RE = re.compile(r"(\d{2}\.\d{2}\.\d{4})")


def _parse_attorney(raw: str) -> Tuple[Optional[str], Optional[date]]:
    """
    Разбирает строку доверенности (формат заранее неизвестен):
    пробует найти дату DD.MM.YYYY, всё остальное считает номером.
    Возвращает (номер, дата).
    """
    if not raw:
        return None, None
    s = raw.strip()
    m = _ATTORNEY_DATE_RE.search(s)
    doc_date: Optional[date] = None
    if m:
        try:
            doc_date = datetime.strptime(m.group(1), "%d.%m.%Y").date()
        except ValueError:
            pass
        s = (s[:m.start()] + s[m.end():]).strip()
    # Убираем типовые префиксы/разделители
    s = s.strip(" ,;№#")
    return (s or None), doc_date


def _truncate(value: Optional[str], limit: int) -> Optional[str]:
    """Обрезает строку до limit, возвращает None для пустых значений."""
    if value is None:
        return None
    s = str(value).strip()
    if not s:
        return None
    if len(s) > limit:
        logger.warning("Значение %r обрезано до %d символов", s, limit)
        s = s[:limit]
    return s


def _compose_extra_info(row: Dict[str, Any]) -> Optional[str]:
    """
    Собирает ИныеСвед из полей gran_address, которым нет места
    среди прямых XSD-атрибутов АдрРФ.
    Итоговая строка ≤ 1000 символов.
    """
    parts: List[str] = []

    # Муниципальный район (если не попал в district)
    if row.get("area_with_type"):
        parts.append(f"Мун. район: {row['area_with_type']}")
    elif row.get("area"):
        parts.append(f"Мун. район: {row['area']}")

    if row.get("stead"):
        parts.append(f"Участок: {row['stead']}")
    if row.get("room"):
        parts.append(f"Комната: {row['room']}")
    if row.get("postal_box"):
        parts.append(f"а/я {row['postal_box']}")

    # Типы (полные наименования)
    for key in ("house_type_full", "block_type_full",
                "flat_type_full", "room_type_full", "stead_type_full"):
        if row.get(key):
            parts.append(str(row[key]))

    if not parts:
        return None
    info = "; ".join(parts)
    return _truncate(info, _XSD_LIMITS_RF["extra_info"])


def _kiz_field(item, key):
    """
    Универсальный доступ к полю: работает и с dict (сериализованный
    BillItem из JSON в compare_bill_impls), и с объектом BillItem.
    """
    if isinstance(item, dict):
        return item.get(key)
    return getattr(item, key, None)


def check_kiz_consistency(items, bill_no=None) -> List[str]:
    """
    Проверка правил маркировки (КИЗ) для позиций УПД.

    Правила:
      1. Если по какому-либо КС (ks) есть хотя бы одна строка с КИЗ,
         то ВСЕ строки этого КС должны быть промаркированы.
      2. В каждой промаркированной строке суммарное покрытие КИЗ
         (sum(pcs) по маркам, или len(kiz_list) при pcs=1) должно
         точно равняться количеству товара.
      3. Количество — целое.

    Приоритет поля: если у строки есть `kiz_total_pcs` (новые BillItem),
    используем его; иначе (старые JSON-дампы, pcs=1) — len(kiz_list).
    """
    violations: List[str] = []
    prefix = f'bill={bill_no} ' if bill_no is not None else ''

    by_ks: Dict[Any, List[Any]] = {}
    for it in items:
        ks = _kiz_field(it, 'ks')
        by_ks.setdefault(ks, []).append(it)

    def _effective_pcs(row) -> int:
        total_pcs = _kiz_field(row, 'kiz_total_pcs')
        if total_pcs is not None:
            return int(total_pcs)
        kiz_list = _kiz_field(row, 'kiz_list') or []
        return len(kiz_list)

    for ks, rows in by_ks.items():
        has_any = any(
            (_kiz_field(r, 'kiz_list') or []) or _effective_pcs(r) > 0
            for r in rows
        )
        if not has_any:
            continue

        for i, r in enumerate(rows, start=1):
            kiz_list = _kiz_field(r, 'kiz_list') or []
            kiz_n = len(kiz_list)
            total_pcs = _kiz_field(r, 'kiz_total_pcs')
            effective = total_pcs if total_pcs is not None else kiz_n
            qty_raw = _kiz_field(r, 'quantity')
            try:
                qty_f = float(qty_raw) if qty_raw is not None else 0.0
            except (TypeError, ValueError):
                qty_f = 0.0

            if kiz_n == 0 and effective == 0:
                violations.append(
                    f'{prefix}ks={ks} строка #{i} (qty={qty_raw}): '
                    f'без КИЗ, хотя у КС есть маркированные строки '
                    f'— частичное маркирование недопустимо'
                )
                continue

            if not qty_f.is_integer():
                violations.append(
                    f'{prefix}ks={ks} строка #{i} (qty={qty_raw}): '
                    f'нецелое количество для маркируемого товара'
                )
                continue

            if effective != int(qty_f):
                if total_pcs is not None and total_pcs != kiz_n:
                    violations.append(
                        f'{prefix}ks={ks} строка #{i}: '
                        f'КИЗ={kiz_n} шт (итого по pcs={total_pcs} шт), '
                        f'ожидалось {int(qty_f)} (qty={qty_raw})'
                    )
                else:
                    violations.append(
                        f'{prefix}ks={ks} строка #{i}: КИЗ={kiz_n}, '
                        f'ожидалось {int(qty_f)} (qty={qty_raw})'
                    )

    return violations


def normalize_quotes(text: str) -> str:
    """
    Приводит все виды кавычек в строке к стандартным двойным кавычкам ".
    Поддерживает: «», „”, ‘’, ’’, а также уже существующие ".
    """
    # Словарь замен: ключ — кавычка, значение — двойная кавычка
    quote_map = {
        '«': '"',
        '»': '"',
        '„': '"',
        '“': '"',
        '”': '"',
        '‘': '"',
        '’': '"',
    }

    # Быстрая замена через translate (работает быстрее регулярных выражений)
    table = str.maketrans(quote_map)
    return text.translate(table)


# ======================================================================
# Курсор и менеджер подключений
# ======================================================================


class LoggingResultCursor(psycopg2.extras.RealDictCursor):
    """
    Курсор, логирующий не только запросы, но и результаты выборки.
    """

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._logger = logging.getLogger(__name__)

    def execute(self, query, vars=None):
        self._logger.debug("Executing query: %s, params: %s", query, vars)
        return super().execute(query, vars)

    def fetchone(self):
        row = super().fetchone()
        self._logger.debug("Fetch one: %s", row)
        return row

    def fetchall(self):
        rows = super().fetchall()
        self._logger.debug("Fetch all: %s rows", len(rows))
        if rows:
            self._logger.debug("First row sample: %s", rows[0])
        return rows

    def fetchmany(self, size=None):
        rows = super().fetchmany(size)
        self._logger.debug("Fetch many: %s rows", len(rows))
        if rows:
            self._logger.debug("First row sample: %s", rows[0])
        return rows


class PGManager:
    """
    Менеджер подключения к PostgreSQL с пулом соединений.
    Использует LoggingConnection для логирования запросов.
    """

    def __init__(
        self,
        dsn: Optional[str] = None,
        min_conn: int = 1,
        max_conn: int = 10,
        log_queries: bool = True,
        log_results: bool = True,
    ):
        """
        Args:
            dsn: Строка подключения (postgresql://user:pass@host/db). Если не указана,
                 берётся из DATABASE_URL.
            min_conn: Минимальное число соединений в пуле.
            max_conn: Максимальное число соединений в пуле.
            log_queries: Логировать ли запросы.
        """
        self.dsn = dsn or os.getenv("DATABASE_URL")
        if not self.dsn:
            raise ValueError(
                "DATABASE_URL не задан. Укажите его в окружении или передайте явно."
            )
        self._pool = None
        self.min_conn = min_conn
        self.max_conn = max_conn
        self.log_queries = log_queries
        self.log_results = log_results

    def _get_pool(self):
        if self._pool is None:
            # Выбираем фабрику курсора
            cursor_factory = (
                LoggingResultCursor if self.log_results
                else psycopg2.extras.RealDictCursor
            )
            pool_kwargs = {
                "minconn": self.min_conn,
                "maxconn": self.max_conn,
                "dsn": self.dsn,
                "cursor_factory": cursor_factory,
            }
            if self.log_queries:
                pool_kwargs["connection_factory"] = LoggingConnection
            self._pool = psycopg2.pool.SimpleConnectionPool(**pool_kwargs)
            # Не инициализируем соединения здесь – они будут создаваться по мере необходимости
        return self._pool

    @contextmanager
    def get_connection(self):
        pool = self._get_pool()
        conn = pool.getconn()
        try:
            # Инициализируем логгер, если используется LoggingConnection
            if self.log_queries and isinstance(conn, LoggingConnection):
                conn.initialize(logger)
            yield conn
        finally:
            pool.putconn(conn)

    @contextmanager
    def transaction(self):
        with self.get_connection() as conn:
            try:
                yield conn
                conn.commit()
            except Exception:
                conn.rollback()
                raise

    def execute(self, query: Union[str, sql.SQL], params=None, conn=None):
        if conn is None:
            with self.get_connection() as c:
                self._execute(c, query, params)
        else:
            self._execute(conn, query, params)

    def _execute(self, conn, query, params):
        with conn.cursor() as cur:
            logger.debug("Executing query: %s", query)
            if params:
                cur.execute(query, params)
            else:
                cur.execute(query)

    def fetch_one(self, query: Union[str, sql.SQL], params=None, conn=None):
        if conn is None:
            with self.get_connection() as c:
                return self._fetch_one(c, query, params)
        return self._fetch_one(conn, query, params)

    def _fetch_one(self, conn, query, params):
        with conn.cursor() as cur:
            logger.debug("Fetching one: %s", query)
            if params:
                cur.execute(query, params)
            else:
                cur.execute(query)
            row = cur.fetchone()
            return dict(row) if row else None

    def fetch_all(self, query: Union[str, sql.SQL], params=None, conn=None):
        if conn is None:
            with self.get_connection() as c:
                return self._fetch_all(c, query, params)
        return self._fetch_all(conn, query, params)

    def _fetch_all(self, conn, query, params):
        with conn.cursor() as cur:
            logger.debug("Fetching all: %s", query)
            if params:
                cur.execute(query, params)
            else:
                cur.execute(query)
            rows = cur.fetchall()
            logger.debug("All rows: %s", [dict(r) for r in rows])  # вместо/после First row
            return [dict(row) for row in rows]

    def callproc(self, proc_name: str, params=None):
        with self.get_connection() as c:
            with c.cursor() as cur:
                cur.callproc(proc_name, params)
                return cur.fetchall()

    def fetch_function_json(self, func_sql: str, params: tuple) -> Optional[dict]:
        """
        Вызывает SQL-функцию, возвращающую jsonb, и возвращает её результат
        как Python-объект (dict/list). Пример:
            fetch_function_json("rep.bill_doc_details_j(%s, %s)", (bill_no, 'ЭДО'))
        """
        row = self.fetch_one(f"SELECT {func_sql} AS j", params)
        if not row:
            return None
        return row.get("j")

    def close(self):
        if self._pool:
            self._pool.closeall()
            self._pool = None

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        self.close()


# ======================================================================
# DataExtractor
# ======================================================================

class DataExtractor:
    """Извлекает данные для УПД из БД или из JSON-файла."""

    def __init__(
        self,
        use_json: bool = False,
        json_path: str = "sample_data.json",
        address_format: str = "rf",
        edo_prefix: str = "2AE",
        raise_on_kiz_violation: bool = True,
    ):
        self.use_json = use_json
        self.json_path = json_path
        self.address_format = address_format
        self.edo_prefix = edo_prefix
        self.raise_on_kiz_violation = raise_on_kiz_violation
        self.pg = PGManager(
            dsn='postgresql://arc_energo@vm-pg.arc.world/arc_energo') if not use_json else None
        # postgresql://user:pass@host/db

    def _fetch_edo_id(self, kind: str, inn: str, kpp: str) -> Optional[str]:
        """
        Возвращает edo_id контрагента или None, если записи нет.

        Args:
            kind: "продавец" / "покупатель" — для лога.
            inn, kpp: реквизиты контрагента.
        """
        rows = self.pg.callproc(
            "arc_energo.edo_id", (self.edo_prefix, inn, kpp)
        )
        if not rows:
            logger.warning(
                "%s: функция arc_energo.edo_id не вернула строк "
                "(prefix=%s, ИНН=%s, КПП=%s)",
                kind, self.edo_prefix, inn, kpp,
            )
            return None

        edo_id = rows[0].get("edo_id")
        if not edo_id:
            logger.warning(
                "%s: edo_id не найден (prefix=%s, ИНН=%s, КПП=%s)",
                kind, self.edo_prefix, inn, kpp,
            )
            return None

        logger.debug("%s: edo_id=%s", kind, edo_id)
        return edo_id

    def _fetch_buyer_edo_id(self, kode: int) -> Optional[str]:
        """
        Возвращает edo_id контрагента или None, если записи нет.

        Args:
            kode: "Код Предприятия".
        """
        kind = "покупатель"
        if self.edo_prefix == '2LT':
            func_name = "arc_energo.edo_id_2lt"
            res_name = "edo_id_2lt"
        else:
            func_name = "arc_energo.edo_id_ark"
            res_name = "edo_id_ark"

        rows = self.pg.callproc(
            func_name, (kode, )
        )
        if not rows:
            logger.warning(
                "%s: функция %s не вернула строк "
                "(kode=%s)",
                kind, func_name, kode,
            )
            return None

        # edo_id = rows[0].get("edo_id_ark")
        edo_id = rows[0].get(res_name)
        if not edo_id:
            logger.warning(
                "%s: edo_id не найден (kode=%s)",
                kind, kode,
            )
            return None

        logger.debug("%s: edo_id=%s", kind, edo_id)
        return edo_id

    @staticmethod
    def _extract_ogrn_from_dadata_response(response: Any) -> Optional[str]:
        """
        Извлекает ОГРН из ответа DaData suggest/party.

        Формат ответа:
            {"suggestions": [{"data": {"ogrn": "1201200001573", ...}, ...}]}
        """
        if not response:
            return None
        if isinstance(response, dict):
            suggestions = response.get("suggestions") or []
        elif isinstance(response, list):
            suggestions = response
        else:
            return None
        if not suggestions:
            return None
        data = suggestions[0].get("data") or {}
        ogrn = data.get("ogrn")
        if ogrn:
            return str(ogrn).strip()
        return None

    # ------------------------------------------------------------------
    # Публичный API
    # ------------------------------------------------------------------
    def get_bill_data(self, bill_no: int) -> BillData:
        if self.use_json:
            return self._load_from_json(bill_no, "HARD-1234")
        return self._load_from_db(bill_no)

    # ------------------------------------------------------------------
    # Адрес из DaData (для покупателя)
    # ------------------------------------------------------------------

    def fetch_address_from_dadata(self, query: str) -> Optional[str]:
        """
        Запрашивает организацию в DaData по ОГРН или ИНН, сохраняет
        результат в ext.gran_address.

        Args:
            query: ОГРН (10 или 15 цифр) либо ИНН (10 или 12 цифр).

        Returns:
            ОГРН из ответа DaData (для последующей выборки из gran_address)
            либо None в случае любой ошибки.
        """
        try:
            api_key = suggest_party.load_api_key()
        except (FileNotFoundError, KeyError) as exc:
            logger.error("Не удалось загрузить API-ключ DaData: %s", exc)
            return None

        try:
            response = suggest_party.suggest(query, "party", api_key)
        except Exception as exc:
            logger.exception("Ошибка запроса DaData по %r: %s", query, exc)
            return None

        ogrn = self._extract_ogrn_from_dadata_response(response)
        if not ogrn:
            logger.error(
                "В ответе DaData не найден ОГРН для запроса %r. "
                "response.suggestions[0].data=%r",
                query,
                (response.get("suggestions") or [{}])[0].get("data")
                if isinstance(response, dict) else None,
            )
            return None

        try:
            db_config = save_address.DBConfig.from_ini()
        except Exception as exc:
            logger.exception("Не удалось загрузить конфигурацию БД: %s", exc)
            return None

        try:
            inserted = save_address.save_response(response, db_config)
        except Exception as exc:
            logger.exception("Ошибка сохранения ответа DaData в БД: %s", exc)
            return None

        logger.info(
            "DaData: сохранено %d записей, ОГРН=%s (запрос %r)",
            inserted, ogrn, query,
        )
        return ogrn

    # ------------------------------------------------------------------
    # Адрес из ext.gran_address
    # ------------------------------------------------------------------
    def _get_address_from_gran_address(self, ogrn: str) -> Optional[AddressRF]:
        """
        Возвращает AddressRF из ext.gran_address по ОГРН.
        Использует все применимые поля таблицы: прямые XSD-атрибуты
        заполняются из соответствующих колонок, остальные — в ИныеСвед.
        """
        if not ogrn:
            return None

        row = self.pg.fetch_one(
            """
            SELECT
                -- для XSD-атрибутов
                postal_code,
                region_with_type,
                region_kladr_id,
                city_district,
                area_with_type,
                city_with_type,
                settlement_with_type,
                street_with_type,
                house,
                block,
                flat,
                -- для ИныеСвед
                area_with_type,
                room,
                stead,
                postal_box,
                house_type_full,
                block_type_full,
                flat_type_full,
                room_type_full,
                stead_type_full
            FROM ext.gran_address
            WHERE ogrn = %s
            """,
            (ogrn,),
        )
        if not row:
            logger.warning("Адрес для ОГРН '%s' не найден в gran_address", ogrn)
            return None

        # Код региона: первые 2 цифры из region_kladr_id
        region_code = ""
        rk = (row.get("region_kladr_id") or "").strip()
        if len(rk) >= 2 and rk[:2].isdigit():
            region_code = rk[:2]
        else:
            logger.warning(
                "ОГРН %s: не удалось выделить КодРегион из region_kladr_id=%r",
                ogrn, rk,
            )

        region_name = row.get("region_with_type") or ""
        if not region_code or not region_name:
            logger.error(
                "ОГРН %s: отсутствуют обязательные КодРегион/НаимРегион "
                "(region_code=%r, region_name=%r)",
                ogrn, region_code, region_name,
            )
            return None

        # Приоритет: city_district (адм. район города), fallback на area
        district_raw = row.get("city_district") or row.get("area_with_type")

        return AddressRF(
            region_code=region_code,
            region_name=_truncate(region_name, _XSD_LIMITS_RF["region_name"]),
            postal_code=_truncate(row.get("postal_code"),
                                  _XSD_LIMITS_RF["postal_code"]) if (
                                      row.get("postal_code")
                                      and len(str(row["postal_code"]).strip()) == 6
            ) else None,
            district=_truncate(district_raw, _XSD_LIMITS_RF["district"]),
            city=_truncate(row.get("city_with_type"), _XSD_LIMITS_RF["city"]),
            locality=_truncate(row.get("settlement_with_type"), _XSD_LIMITS_RF["locality"]),
            street=_truncate(row.get("street_with_type"), _XSD_LIMITS_RF["street"]),
            house=_truncate(row.get("house"), _XSD_LIMITS_RF["house"]),
            building=_truncate(row.get("block"), _XSD_LIMITS_RF["building"]),
            apartment=_truncate(row.get("flat"), _XSD_LIMITS_RF["apartment"]),
            extra_info=_compose_extra_info(row),
        )

    def _build_kiz_map(
        self, bill_no: int, parent_bill: Optional[int], nakladnaya: Optional[Any]
    ) -> Tuple[Dict[Any, Tuple[List[str], int]],
               Dict[Tuple[Any, Optional[str]], Tuple[List[str], int]],
               str]:
        """
        Возвращает (primary, refinement, refine_kind).

          primary    : {key: (kiz_list, total_pcs)}
          refinement : {(key, gtd): (kiz_list, total_pcs)}
          refine_kind: 'kp' (split/normal) | 'ks' (transfer)

        total_pcs = sum(entering_marked.pcs) для данной группы.
        Используется для проверки «КИЗ vs qty» — если pcs>1, одна марка
        покрывает несколько штук.
        """
        primary: Dict[Any, Tuple[List[str], int]] = {}
        refinement: Dict[Tuple[Any, Optional[str]], Tuple[List[str], int]] = {}

        def _add(m, key, raw_kiz, raw_pcs, allow_empty=False):
            kiz_list = [x for x in (raw_kiz or '').split('^') if x]
            try:
                total_pcs = int(raw_pcs) if raw_pcs is not None else 0
            except (TypeError, ValueError):
                total_pcs = 0
            # защита: если марки есть, но pcs=0/None — считаем pcs=1 на марку
            if kiz_list and total_pcs == 0:
                total_pcs = len(kiz_list)
            if kiz_list or allow_empty:
                m[key] = (kiz_list, total_pcs)

        # ------------------------------------------------------------------
        # SPLIT (66*)
        # ------------------------------------------------------------------
        if parent_bill is not None:
            refine_kind = 'kp'

            sql_primary = """
                WITH base AS (
                    SELECT DISTINCT sp."КодПозиции" AS key,
                                    em.mark,
                                    COALESCE(em.pcs, 1) AS pcs
                      FROM arc_energo."Содержание счета" sp
                      JOIN arc_energo."Содержание счета" ss
                           ON (COALESCE(sp."КодСодержания", 0) = COALESCE(ss."КодСодержания", 0)
                               OR sp."Наименование" = ss."Наименование")
                          AND ss."№ счета" = %s
                      JOIN arc_energo."Расход" r
                           ON r."КодПозиции" = ss."КодПозиции"
                          AND r."Счет" = %s
                          AND r."Кому"::text = 'Клиенту по cчету'
                          AND r."Отгружено" > 0
                      LEFT JOIN arc_energo."entering_marked" em
                           ON em."КодОтгрузки" = r."КодОтгрузки"
                     WHERE sp."№ счета" = %s
                )
                SELECT key,
                       string_agg(DISTINCT mark, '^') FILTER (WHERE mark IS NOT NULL) AS kiz,
                       COALESCE(sum(pcs) FILTER (WHERE mark IS NOT NULL), 0) AS kiz_total_pcs
                  FROM base
                 GROUP BY key
            """
            for row in self.pg.fetch_all(
                sql_primary, (parent_bill, parent_bill, bill_no)
            ):
                _add(primary, row['key'], row.get('kiz'),
                     row.get('kiz_total_pcs'), allow_empty=False)

            sql_refine = """
                WITH base AS (
                    SELECT DISTINCT sp."КодПозиции" AS key,
                                    i1.gtd,
                                    em.mark,
                                    COALESCE(em.pcs, 1) AS pcs
                      FROM arc_energo."Содержание счета" sp
                      JOIN arc_energo."Содержание счета" ss
                           ON (COALESCE(sp."КодСодержания", 0) = COALESCE(ss."КодСодержания", 0)
                               OR sp."Наименование" = ss."Наименование")
                          AND ss."№ счета" = %s
                      JOIN arc_energo."Расход" r
                           ON r."КодПозиции" = ss."КодПозиции"
                          AND r."Счет" = %s
                          AND r."Кому"::text = 'Клиенту по cчету'
                          AND r."Отгружено" > 0
                      LEFT JOIN arc_energo."Количество" wh
                           ON wh."КодКоличества" = r."КодКоличества"
                      LEFT JOIN arc_energo."Приход" p
                           ON p."КодПрихода" = wh."КодПрихода"
                      LEFT JOIN (
                           SELECT i.order_id, i.gtd, it.ks
                             FROM invoice i
                             JOIN invoice_item it ON it.inv_id = i.id
                             JOIN sup s ON i.sup_id = s.idsup
                            WHERE i.gtd IS NOT NULL
                              AND i.order_id IS NOT NULL
                              AND (it.dt_end IS NULL OR it.dt_end > %s)
                      ) i1 ON i1.order_id = p.order_id AND i1.ks = p."КодСодержания"
                      LEFT JOIN arc_energo."entering_marked" em
                           ON em."КодОтгрузки" = r."КодОтгрузки"
                     WHERE sp."№ счета" = %s
                )
                SELECT key, gtd,
                       string_agg(DISTINCT mark, '^') FILTER (WHERE mark IS NOT NULL) AS kiz,
                       COALESCE(sum(pcs) FILTER (WHERE mark IS NOT NULL), 0) AS kiz_total_pcs
                  FROM base
                 GROUP BY key, gtd
            """
            for row in self.pg.fetch_all(
                sql_refine, (parent_bill, parent_bill, nakladnaya, bill_no)
            ):
                _add(refinement, (row['key'], row.get('gtd')),
                     row.get('kiz'), row.get('kiz_total_pcs'), allow_empty=True)

        # ------------------------------------------------------------------
        # TRANSFER (48*)
        # ------------------------------------------------------------------
        elif str(bill_no).startswith('48'):
            refine_kind = 'ks'

            sql_primary = """
                WITH base AS (
                    SELECT DISTINCT bc."КодСодержания" AS key,
                                    em.mark,
                                    COALESCE(em.pcs, 1) AS pcs
                      FROM arc_energo."Содержание счета" bc
                      JOIN arc_energo."Расход" r
                           ON r."Счет" IN (SELECT tb.client_bill
                                             FROM arc_energo.transfer_bill tb
                                            WHERE tb.transit_bill = %s)
                          AND r."Отгружено" > 0
                          AND r."Кому" <> 'Перетусовка'
                      JOIN arc_energo."Количество" wh
                           ON wh."КодКоличества"  = r."КодКоличества"
                          AND wh."КодСодержания" = bc."КодСодержания"
                      LEFT JOIN arc_energo."entering_marked" em
                           ON em."КодОтгрузки" = r."КодОтгрузки"
                     WHERE bc."№ счета" = %s
                )
                SELECT key,
                       string_agg(DISTINCT mark, '^') FILTER (WHERE mark IS NOT NULL) AS kiz,
                       COALESCE(sum(pcs) FILTER (WHERE mark IS NOT NULL), 0) AS kiz_total_pcs
                  FROM base
                 GROUP BY key
            """
            for row in self.pg.fetch_all(sql_primary, (bill_no, bill_no)):
                _add(primary, row['key'], row.get('kiz'),
                     row.get('kiz_total_pcs'), allow_empty=False)

            sql_refine = """
                WITH base AS (
                    SELECT DISTINCT bc."КодСодержания" AS key,
                                    i1.gtd,
                                    em.mark,
                                    COALESCE(em.pcs, 1) AS pcs
                      FROM arc_energo."Содержание счета" bc
                      JOIN arc_energo."Расход" r
                           ON r."Счет" IN (SELECT tb.client_bill
                                             FROM arc_energo.transfer_bill tb
                                            WHERE tb.transit_bill = %s)
                          AND r."Отгружено" > 0
                          AND r."Кому" <> 'Перетусовка'
                      JOIN arc_energo."Количество" wh
                           ON wh."КодКоличества"  = r."КодКоличества"
                          AND wh."КодСодержания" = bc."КодСодержания"
                      LEFT JOIN arc_energo."Приход" p
                           ON p."КодПрихода" = wh."КодПрихода"
                      LEFT JOIN (
                           SELECT i.order_id, i.gtd, it.ks
                             FROM invoice i
                             JOIN invoice_item it ON it.inv_id = i.id
                             JOIN sup s ON i.sup_id = s.idsup
                            WHERE i.gtd IS NOT NULL
                              AND i.order_id IS NOT NULL
                              AND (it.dt_end IS NULL OR it.dt_end > %s)
                      ) i1 ON i1.order_id = p.order_id AND i1.ks = p."КодСодержания"
                      LEFT JOIN arc_energo."entering_marked" em
                           ON em."КодОтгрузки" = r."КодОтгрузки"
                     WHERE bc."№ счета" = %s
                )
                SELECT key, gtd,
                       string_agg(DISTINCT mark, '^') FILTER (WHERE mark IS NOT NULL) AS kiz,
                       COALESCE(sum(pcs) FILTER (WHERE mark IS NOT NULL), 0) AS kiz_total_pcs
                  FROM base
                 GROUP BY key, gtd
            """
            for row in self.pg.fetch_all(
                sql_refine, (bill_no, nakladnaya, bill_no)
            ):
                _add(refinement, (row['key'], row.get('gtd')),
                     row.get('kiz'), row.get('kiz_total_pcs'), allow_empty=True)

        # ------------------------------------------------------------------
        # NORMAL
        # ------------------------------------------------------------------
        else:
            refine_kind = 'kp'

            sql_primary = """
                WITH base AS (
                    SELECT DISTINCT bc."КодПозиции" AS key,
                                    em.mark,
                                    COALESCE(em.pcs, 1) AS pcs
                      FROM arc_energo."Содержание счета" bc
                      JOIN arc_energo."Расход" r
                           ON r."Счет" = bc."№ счета"
                          AND r."КодПозиции" = bc."КодПозиции"
                          AND r."Отгружено" > 0
                          AND r."Кому" <> 'Перетусовка'
                      LEFT JOIN arc_energo."entering_marked" em
                           ON em."КодОтгрузки" = r."КодОтгрузки"
                     WHERE bc."№ счета" = %s
                )
                SELECT key,
                       string_agg(DISTINCT mark, '^') FILTER (WHERE mark IS NOT NULL) AS kiz,
                       COALESCE(sum(pcs) FILTER (WHERE mark IS NOT NULL), 0) AS kiz_total_pcs
                  FROM base
                 GROUP BY key
            """
            for row in self.pg.fetch_all(sql_primary, (bill_no,)):
                _add(primary, row['key'], row.get('kiz'),
                     row.get('kiz_total_pcs'), allow_empty=False)

            sql_refine = """
                WITH base AS (
                    SELECT DISTINCT bc."КодПозиции" AS key,
                                    i1.gtd,
                                    em.mark,
                                    COALESCE(em.pcs, 1) AS pcs
                      FROM arc_energo."Содержание счета" bc
                      JOIN arc_energo."Расход" r
                           ON r."Счет" = bc."№ счета"
                          AND r."КодПозиции" = bc."КодПозиции"
                          AND r."Отгружено" > 0
                          AND r."Кому" <> 'Перетусовка'
                      LEFT JOIN arc_energo."Количество" wh
                           ON wh."КодКоличества" = r."КодКоличества"
                          AND wh."КодСодержания" = bc."КодСодержания"
                      LEFT JOIN arc_energo."Приход" p
                           ON p."КодПрихода" = wh."КодПрихода"
                      LEFT JOIN (
                           SELECT i.order_id, i.gtd, it.ks
                             FROM invoice i
                             JOIN invoice_item it ON it.inv_id = i.id
                             JOIN sup s ON i.sup_id = s.idsup
                            WHERE i.gtd IS NOT NULL
                              AND i.order_id IS NOT NULL
                              AND (it.dt_end IS NULL OR it.dt_end > %s)
                      ) i1 ON i1.order_id = p.order_id AND i1.ks = p."КодСодержания"
                      LEFT JOIN arc_energo."entering_marked" em
                           ON em."КодОтгрузки" = r."КодОтгрузки"
                     WHERE bc."№ счета" = %s
                )
                SELECT key, gtd,
                       string_agg(DISTINCT mark, '^') FILTER (WHERE mark IS NOT NULL) AS kiz,
                       COALESCE(sum(pcs) FILTER (WHERE mark IS NOT NULL), 0) AS kiz_total_pcs
                  FROM base
                 GROUP BY key, gtd
            """
            for row in self.pg.fetch_all(sql_refine, (nakladnaya, bill_no)):
                _add(refinement, (row['key'], row.get('gtd')),
                     row.get('kiz'), row.get('kiz_total_pcs'), allow_empty=True)

        logger.info(
            "KIZ map (bill=%s, kind=%s): primary=%d refinement=%d "
            "primary_keys=%s refinement_keys=%s",
            bill_no, refine_kind, len(primary), len(refinement),
            list(primary.keys()),
            list(refinement.keys()),
        )
        for k, (kl, pcs) in primary.items():
            logger.debug("  primary[%s] = (%d kiz, pcs=%d) keys=%s",
                         k, len(kl), pcs, [x[:20] for x in kl[:3]])
        for k, (kl, pcs) in refinement.items():
            logger.debug("  refinement[%s] = (%d kiz, pcs=%d)",
                         k, len(kl), pcs)
        return primary, refinement, refine_kind

    # ------------------------------------------------------------------
    # Основной метод: извлечение из БД
    # ------------------------------------------------------------------
    def _load_from_db(self, bill_no: int) -> BillData:
        # ------------------------------------------------------------------
        # 1. Основные данные — из функции bill_doc_details_j
        # ------------------------------------------------------------------
        logger.info("Вызываем rep.bill_doc_details_j(%s, 'ЭДО')", bill_no)
        j = self.pg.fetch_function_json(
            "rep.bill_doc_details_j(%s, %s)", (bill_no, "ЭДО")
        )
        if not j:
            raise ValueError(
                f"Функция bill_doc_details_j не вернула данные для счёта {bill_no}"
            )

        document = j.get("document") or {}
        seller_j = j.get("seller") or {}
        buyer_j = j.get("buyer") or {}
        consignee = j.get("consignee") or {}
        signatures = j.get("signatures") or {}
        contracts = j.get("contracts") or {}
        # ------------------------------------------------------------------
        # inf_field1 (СвВыбытияМАРК)
        # ------------------------------------------------------------------
        inf_field1 = None
        inf_field1_raw = j.get("inf_field1")
        if isinstance(inf_field1_raw, dict):
            out_mark_raw = inf_field1_raw.get("out_mark")
            if out_mark_raw is not None:
                logger.debug(
                    "inf_field1: out_mark=%r type=%s (bill=%s)",
                    out_mark_raw, type(out_mark_raw).__name__, bill_no,
                )
                try:
                    inf_field1 = InfField1(out_mark=int(out_mark_raw))
                except (TypeError, ValueError) as exc:
                    logger.warning(
                        "inf_field1: не удалось сформировать "
                        "(bill=%s, out_mark=%r, type=%s, exc=%r) — игнорируем",
                        bill_no, out_mark_raw,
                        type(out_mark_raw).__name__, exc,
                    )
        elif inf_field1_raw is not None:
            logger.warning(
                "inf_field1 имеет неожиданный тип %s — игнорируем (bill=%s)",
                type(inf_field1_raw).__name__, bill_no,
            )

        logger.debug("document=%s", document)
        logger.debug("signatures=%s", signatures)
        logger.debug("contracts=%s", contracts)
        logger.debug("consignee=%s", consignee)

        # ------------------------------------------------------------------
        # 2. Позиции счёта: ЕДИНЫЙ ИСТОЧНИК — rep.get_bill_list_gtd
        # ------------------------------------------------------------------
        # Раньше здесь выполнялись три тяжёлых SQL-запроса (sql_items_bill,
        # sql_items_split_bill, sql_items_transfer_bill) и потом результат
        # «подклеивался» к выдаче rep.get_bill_list_gtd через словарь kp→row.
        # Это теряло строки при разбиении по ГТД (одна kp — несколько gtd) и
        # разъезжалось по полям (name, quantity, price).
        #
        # Теперь основа items — только items_func; КИЗ добавляются отдельным
        # запросом (_build_kiz_map) с сопоставлением по (kp, gtd).

        parent_bill: Optional[int] = None

        if str(bill_no).startswith('66'):
            logger.info("SPLITTED bill=%s", bill_no)
            parent_raw = self.pg.fetch_all(
                """SELECT "предок" AS parent_bill
                     FROM arc_energo."Счета"
                    WHERE "№ счета" = %s""",
                (bill_no,),
            )
            parent_bill = parent_raw[0]['parent_bill']
            # ------------------------------------------------------------------
            # ИСПРАВЛЕНО (было: arg_bill_no = parent_bill).
            #
            # rep.get_bill_list_gtd внутри проверяет:
            #     PERFORM FROM Счета WHERE "№ счета" <> предок AND "№ счета" = bill_no;
            # т.е. "является ли переданный счёт дочерним?" — и, если да,
            # вызывает split-ветку (rep.get_bill_list_split_name_gtd).
            # У родительского счёта предок = он сам, поэтому передача parent_bill
            # давала ЛОЖЬ в этой проверке и уводила в get_bill_list_name_gtd
            # (не-split ветка) — что для дочернего счёта НЕВЕРНО.
            #
            # Теперь передаём bill_no (дочерний).
            # TODO: протестировать на реальном 66*-счёте, сравнить выдачу
            #       rep.get_bill_list_gtd(bill_no) и rep.get_bill_list_split_name_gtd(bill_no)
            #       (ожидается совпадение множества строк).
            # ------------------------------------------------------------------
            arg_bill_no = bill_no
        elif str(bill_no).startswith('48'):
            logger.info("TRANSFER bill=%s", bill_no)
            arg_bill_no = bill_no
        else:
            logger.info("normal bill=%s", bill_no)
            arg_bill_no = bill_no

        logger.info("arg_bill_no=%s", arg_bill_no)
        items_func = self.pg.callproc('rep.get_bill_list_gtd', (arg_bill_no,))
        if not items_func:
            raise ValueError(
                f'Не удалось получить items_func для bill_no={bill_no}'
            )
        logger.info("Найдено функцией %d позиций", len(items_func))

        # ------------------------------------------------------------------
        # ПАТЧ: rep.get_bill_list_gtd (чужая функция) может вернуть '-'
        # вместо NULL в поле gtd, Страна. Трактовать '-' как NULL:
        #
        #   • refinement_map.get((key, None)) не найдётся → сработает
        #     fallback на primary_map (правильно: позиция без ГТД);
        #   • не будет ложного WARNING «refinement промах»: условие
        #     `if gtd and kiz_list:` раньше срабатывало для '-' (truthy);
        #   • dt_num в BillItem будет None, а не '-' (в XML не попадёт
        #     НомерДТ="-", что невалидно).
        #
        # Патчим здесь, до итерации: одна точка нормализации на все
        # downstream-потребители gtd.
        # ------------------------------------------------------------------
        # ПАТЧ: чужая функция может возвращать '-' вместо NULL в gtd и Страна.
        for it in items_func:
            for field in ('gtd', 'Страна'):
                if field in it:
                    v = it[field]
                    if v is not None:
                        s = str(v).strip()
                        it[field] = None if s in ('', '-') else s

        # ------------------------------------------------------------------
        # ПАТЧ: rep.get_bill_list_*_gtd в invoice-подзапросе фильтрует
        # по (it.dt_end IS NULL OR dt_end > s.Накладная) и JOIN sup.
        # Без этих фильтров refinement «видит» invoice, который функция
        # отбрасывает — КИЗ уезжают под invoice.gtd, а ключ (kp, None)
        # не создаётся → fallback в primary (union всех КИЗ).
        # Берём Накиладная по bill_no (тот же, что использует функция).
        # ------------------------------------------------------------------
        nak_rows = self.pg.fetch_all(
            'SELECT "Накладная" AS nak FROM arc_energo."Счета" '
            'WHERE "№ счета" = %s',
            (bill_no,),
        )
        bill_nakladnaya = nak_rows[0]["nak"] if nak_rows else None
        logger.info(f'bill_no={bill_no}, bill_nakladnaya={bill_nakladnaya}')

        # ------------------------------------------------------------------
        # 2.1. КИЗ: отдельный запрос с сопоставлением по (kp, gtd)
        # ------------------------------------------------------------------
        # ОГРАНИЧЕНИЕ: если в items_func одна и та же kp встречается несколько
        # раз с разными gtd (split по ГТД), каждому (kp, gtd) сопоставляется
        # свой набор КИЗ. Если точного совпадения нет — fallback на kp-only
        # (с предупреждением в лог).
        primary_map, refinement_map, refine_kind = self._build_kiz_map(
            bill_no, parent_bill, bill_nakladnaya
        )

        # ------------------------------------------------------------------
        # 3. Адреса
        # ------------------------------------------------------------------
        # 3.1 Продавец — только по ОГРН
        seller_address: Optional[AddressRF] = None
        seller_ogrn = (seller_j.get("ogrn") or "").strip()
        if seller_ogrn:
            seller_address = self._get_address_from_gran_address(seller_ogrn)
            if not seller_address:
                logger.warning(
                    "Адрес продавца (ОГРН %s) не найден в gran_address", seller_ogrn,
                )

        # 3.2 Покупатель — по ОГРН, а если его нет — по ИНН через DaData
        buyer_address: Optional[AddressRF] = None
        buyer_ogrn = (buyer_j.get("ogrn") or "").strip()
        buyer_inn_for_addr = (buyer_j.get("inn") or "").strip()
        buyer_resolved_ogrn = buyer_ogrn

        if buyer_ogrn:
            # Есть ОГРН — стандартный путь
            buyer_address = self._get_address_from_gran_address(buyer_ogrn)
            if not buyer_address:
                logger.debug(
                    "Адрес покупателя (ОГРН %s) не найден в gran_address, "
                    "запрашиваем DaData", buyer_ogrn,
                )
                ogrn_from_dadata = self.fetch_address_from_dadata(buyer_ogrn)
                if ogrn_from_dadata:
                    buyer_address = self._get_address_from_gran_address(ogrn_from_dadata)
        elif buyer_inn_for_addr:
            # ОГРН отсутствует — используем ИНН, но ОГРН вернётся из ответа DaData
            logger.debug(
                "У покупателя нет ОГРН, запрашиваем DaData по ИНН=%s",
                buyer_inn_for_addr,
            )
            ogrn_from_dadata = self.fetch_address_from_dadata(buyer_inn_for_addr)
            if ogrn_from_dadata:
                buyer_address = self._get_address_from_gran_address(ogrn_from_dadata)
                buyer_resolved_ogrn = ogrn_from_dadata
            if not buyer_address:
                logger.error(
                    "Не удалось получить адрес покупателя по ИНН=%s "
                    "(ОГРН из DaData=%r)",
                    buyer_inn_for_addr, ogrn_from_dadata,
                )

        if not buyer_address:
            raise ValueError(
                "Не удалось получить адрес покупателя "
                f"(ОГРН={buyer_ogrn or 'нет'}, ИНН={buyer_inn_for_addr or 'нет'})"
            )

        # ------------------------------------------------------------------
        # 4. Продавец
        # ------------------------------------------------------------------
        seller_inn = (seller_j.get("inn") or "").strip()
        seller_kpp = (seller_j.get("kpp") or "").strip()

        if not seller_inn or not seller_kpp:
            raise ValueError(
                f"Невозможно сформировать УПД: у продавца отсутствуют обязательные "
                f"реквизиты для поиска edo_id (ИНН={seller_inn!r}, КПП={seller_kpp!r})"
            )

        seller_edo_id = self._fetch_edo_id("Продавец", seller_inn, seller_kpp)
        if not seller_edo_id:
            raise ValueError(
                f"Невозможно сформировать УПД: не определён edo_id продавца "
                f"(prefix={self.edo_prefix!r}, ИНН={seller_inn}, КПП={seller_kpp}). "
                f"Проверьте справочник ЭДО."
            )

        seller = build_model(
            Seller,
            context=f"продавец ИНН={seller_inn} КПП={seller_kpp}",
            name=seller_j.get("legal_name", "") or "",
            inn=seller_inn,
            kpp=seller_kpp,
            ogrn=seller_j.get("ogrn"),
            okpo=seller_j.get("okpo"),
            prefix=document.get("prefix"),
            firm=document.get("firm"),
            address=seller_address,
            edo_id=seller_edo_id,
        )

        # ------------------------------------------------------------------
        # 5. Покупатель
        # ------------------------------------------------------------------
        is_worker = bool(buyer_j.get("is_worker"))
        buyer_inn = (buyer_j.get("inn") or "").strip()
        buyer_kpp = (buyer_j.get("kpp") or "").strip()
        buyer_ent_code = (buyer_j.get("ent_code") or "").strip()

        if is_worker:
            # TODO: реализовать ветку СвФЛУч для покупателя-физлица.
            #       Для физлица edo_id по (ИНН, КПП) не запрашивается — там другая логика.
            logger.warning(
                "Покупатель — физлицо (worker_fio=%s). Ветка СвФЛУч пока не реализована.",
                buyer_j.get("worker_fio"),
            )
            raise ValueError(
                "Невозможно сформировать УПД: покупатель — физлицо (is_worker=true), "
                "ветка СвФЛУч не реализована"
            )

        if not buyer_inn:
            raise ValueError(
                "Невозможно сформировать УПД: у покупателя отсутствует ИНН, "
                "невозможно определить edo_id"
            )

        # buyer_edo_id = self._fetch_edo_id("Покупатель", buyer_inn, buyer_kpp)
        buyer_edo_id = self._fetch_buyer_edo_id(int(buyer_ent_code))

        if not buyer_edo_id:
            raise ValueError(
                f"Невозможно сформировать УПД: не определён edo_id покупателя "
                f"(prefix={self.edo_prefix!r}, ИНН={buyer_inn}, КПП={buyer_kpp!r}). "
                f"Проверьте справочник ЭДО."
            )

        # Разбор ФИО для ИП
        surname = ""
        firstname = ""
        secondname = ""
        if len(buyer_inn) == 12:
            legal_full_name = (buyer_j.get("legal_full_name", "") or "").strip()
            logger.info(
                "ИНН=12 (legal_full_name=%s)", legal_full_name,
            )

            for prefix_ip in ("Индивидуальный предприниматель", "ИП"):
                if legal_full_name.startswith(prefix_ip):
                    rest = legal_full_name[len(prefix_ip):]
                    # Префикс должен быть отдельным словом:
                    # за ним — пробел/таб/перевод строки или конец строки.
                    if not rest or rest[0].isspace():
                        legal_full_name = rest.strip()
                        logger.debug("Снят префикс ИП: %r", prefix_ip)
                        break

            parts = legal_full_name.split()
            surname = parts[0] if len(parts) > 0 else ""
            firstname = parts[1] if len(parts) > 1 else ""
            secondname = parts[2] if len(parts) > 2 else ""

        buyer = build_model(
            Buyer,
            context=f"покупатель ИНН={buyer_inn} КПП={buyer_kpp}",
            name=buyer_j.get("legal_name", "") or "",
            legal_full_name=buyer_j.get("legal_full_name", "") or "",
            inn=buyer_inn,
            kpp=buyer_kpp,
            ent_code=buyer_ent_code,
            ogrn=buyer_resolved_ogrn or "",
            address=buyer_address,
            edo_id=buyer_edo_id,
            surname=surname,
            firstname=firstname,
            secondname=secondname,
        )

        # ------------------------------------------------------------------
        # 5.1 Грузополучатель (gp) — разрешение адреса
        # ------------------------------------------------------------------
        # gp приходит свободным текстом (с возможным названием юрлица и
        # нестандартными сокращениями). Разрешаем через DaData suggest/address,
        # кэшируем по query_hash в ext.gp_address_cache.
        # Правила (согласованы):
        #   • DaData вернула предложения, но лучшее сходство < 80 → ошибка.
        #   • DaData не вернула ни одного предложения → placeholder-АдрРФ.
        #   • gp пусто → fallback на адрес покупателя (см. upd_generator).
        #   • org-префикс gp не извлечён → считаем «то же юрлицо».
        consignee_address: Optional[AddressRF] = None
        consignee_is_same_legal_entity: bool = True

        # Достаём строку gp (может быть str или dict)
        gp_raw = buyer_j.get("gp")
        if gp_raw is None:
            consignee_data = j.get("consignee") or {}
            if isinstance(consignee_data, dict):
                gp_raw = (
                    consignee_data.get("address")
                    or consignee_data.get("value")
                    or consignee_data.get("unrestricted_value")
                )

        gp_text: Optional[str] = None
        if isinstance(gp_raw, str):
            gp_text = gp_raw.strip() or None
        elif isinstance(gp_raw, dict):
            gp_text = (
                gp_raw.get("address")
                or gp_raw.get("value")
                or gp_raw.get("unrestricted_value")
                or ""
            ).strip() or None
        elif gp_raw is not None:
            logger.warning(
                "gp: неожиданный тип %s, значение=%r",
                type(gp_raw).__name__, gp_raw,
            )

        logger.debug("gp: raw=%r text=%r", gp_raw, gp_text)

        if gp_text:
            logger.info("gp: разрешение адреса: %r", gp_text[:120])
            try:
                api_key = suggest_party.load_api_key()
            except (FileNotFoundError, KeyError) as exc:
                logger.error("gp: API-ключ DaData не загружен: %s", exc)
                api_key = None

            if api_key:
                try:
                    db_config = save_address.DBConfig.from_ini()
                except Exception as exc:
                    logger.exception("gp: ошибка чтения DBConfig: %s", exc)
                    db_config = None

                if db_config is not None:
                    try:
                        gp_result = save_address.resolve_gp_address(
                            raw_gp=gp_text,
                            db_config=db_config,
                            api_key=api_key,
                            threshold=save_address.GP_SIMILARITY_THRESHOLD,
                        )
                        status = gp_result["status"]
                        sim = gp_result["similarity"]
                        prefix = gp_result["extracted_prefix"]
                        logger.info(
                            "gp: status=%s sim=%.1f prefix=%r",
                            status, sim, prefix,
                        )

                        if status in ("ok", "cached") and gp_result["address_rf"]:
                            consignee_address = AddressRF(
                                **gp_result["address_rf"]
                            )
                            logger.info(
                                "gp: адрес разрешён → region=%s %s",
                                consignee_address.region_code,
                                consignee_address.region_name,
                            )

                            # Эвристика: то же юрлицо?
                            if prefix and buyer.name:
                                from rapidfuzz import fuzz as _rf
                                le_score = _rf.token_set_ratio(
                                    normalize_quotes(prefix.lower()),
                                    normalize_quotes(buyer.name.lower()),
                                )
                                logger.debug(
                                    "gp: legal_entity check "
                                    "prefix=%r vs buyer.name=%r → %.1f",
                                    prefix, buyer.name, le_score,
                                )
                                if le_score < save_address.GP_LEGAL_ENTITY_THRESHOLD:
                                    consignee_is_same_legal_entity = False
                                    logger.error(
                                        "gp: грузополучатель, похоже, ДРУГОЕ "
                                        "юрлицо (prefix=%r, buyer=%r, score=%.1f)",
                                        prefix, buyer.name, le_score,
                                    )

                        elif status == "low_similarity":
                            # Согласовано: sim < 80 → ошибка генерации
                            raise ValueError(
                                f"Не удалось надёжно разобрать адрес "
                                f"грузополучателя (gp={gp_text!r}): "
                                f"лучшее сходство {sim:.1f} < "
                                f"{save_address.GP_SIMILARITY_THRESHOLD}. "
                                f"Проверьте корректность поля gp."
                            )

                        elif status == "no_suggestions":
                            # Согласовано: placeholder-АдрРФ
                            logger.warning(
                                "gp: DaData не вернула предложений — "
                                "используем placeholder-АдрРФ "
                                "(region_code='77', region_name='не определён')"
                            )
                            consignee_address = AddressRF(
                                region_code="77",
                                region_name="не определён",
                            )

                        else:
                            logger.warning(
                                "gp: неожиданный status=%s — placeholder",
                                status,
                            )
                            consignee_address = AddressRF(
                                region_code="77",
                                region_name="не определён",
                            )

                    except ValueError:
                        raise                        # low_similarity
                    except Exception as exc:
                        logger.exception("gp: ошибка разрешения: %s", exc)
                        consignee_address = AddressRF(
                            region_code="77",
                            region_name="не определён",
                        )
                else:
                    consignee_address = AddressRF(
                        region_code="77",
                        region_name="не определён",
                    )
            else:
                consignee_address = AddressRF(
                    region_code="77",
                    region_name="не определён",
                )
        else:
            logger.info("gp: поле отсутствует/пустое — "
                        "используем адрес покупателя")

        # ------------------------------------------------------------------
        # 6. Банк продавца
        # ------------------------------------------------------------------
        bank = build_model(
            Bank,
            context=f"банк продавца ИНН={seller_inn}",
            bank_name=seller_j.get("bank", "") or "",
            bik=seller_j.get("bik", "") or "",
            account=seller_j.get("rs", "") or "",
            corr_account=None,
        )

        # ------------------------------------------------------------------
        # 7. Ставка НДС
        # ------------------------------------------------------------------
        vat_rate_raw = document.get("vat_rate")
        vat_rate_str = f"{vat_rate_raw}%" if vat_rate_raw is not None else "22%"

        tax = build_model(
            Tax, context=f"ставка НДС счёта {bill_no}",
            vat_rate=vat_rate_str,
        )

        # ------------------------------------------------------------------
        # 8. Подписанты
        # ------------------------------------------------------------------
        signers: List[Signer] = []

        # 8.1 Директор или сотрудник с МЧД
        last, first, middle = _parse_fio(signatures.get("director") or "")
        mchd_raw = signatures.get("mchd")

        if mchd_raw is not None:
            # --- Ветка МЧД (auth_method=3, tip_podpis=3) ---
            if not (last and first):
                raise ValueError(
                    "Невозможно сформировать УПД: у подписанта задана МЧД "
                    f"(uuid={mchd_raw.get('number')!r}), но в arc_energo.\"Подписи\""
                    ".«ЗаДиректора» не заполнено ФИО"
                )

            m_number = (mchd_raw.get("number") or "").strip()
            m_issue_date = _parse_date(mchd_raw.get("issue_date"))
            m_storage_id = (mchd_raw.get("storage_id") or "").strip()

            missing = []
            if not m_number:
                missing.append("НомДовер")
            if not m_issue_date:
                missing.append("ДатаВыдДовер")
            if not m_storage_id:
                missing.append("ИдСистХран")
            if missing:
                raise ValueError(
                    "Невозможно сформировать УПД: МЧД задана (uuid="
                    f"{mchd_raw.get('number')!r}), но в arc_energo.\"ПодписиМЧД\" "
                    f"не заполнены обязательные поля: {', '.join(missing)}. "
                    "Проверьте запись МЧД."
                )

            mchd = MchdData(
                number=m_number,
                issue_date=m_issue_date,
                storage_id=m_storage_id,
                inner_number=(mchd_raw.get("inner_number") or "").strip() or None,
                inner_reg_date=_parse_date(mchd_raw.get("inner_reg_date")),
                system_url=(mchd_raw.get("system_url") or "").strip() or None,
            )

            signers.append(Signer(
                last_name=last,
                first_name=first,
                middle_name=middle or None,
                position=signatures.get("position") or None,
                auth_method="3",
                tip_podpis="3",
                mchd=mchd,
            ))
            logger.info(
                "Подписант — сотрудник с МЧД (НомДовер=%s)", m_number,
            )
        else:
            # --- Обычная ветка (без доверенности или бумажная) ---
            director_signer = Signer(
                last_name=last or "—",
                first_name=first or "—",
                middle_name=middle or None,
                position=signatures.get("position") or None,
                auth_method="1",
                tip_podpis="1",
            )
            attorney_dir = signatures.get("attorney_director")
            if attorney_dir:
                doc_num, doc_date = _parse_attorney(attorney_dir)
                director_signer.auth_method = "5"
                director_signer.paper_doc_number = doc_num
                director_signer.paper_doc_date = doc_date
            signers.append(director_signer)

        # 8.2 Бухгалтер — только в обычной ветке (при МЧД второго подписанта нет)
        if mchd_raw is None:
            accountant_fio = (signatures.get("accountant") or "").strip()
            if accountant_fio:
                a_last, a_first, a_middle = _parse_fio(accountant_fio)
                accountant_signer = Signer(
                    last_name=a_last or "—",
                    first_name=a_first or "—",
                    middle_name=a_middle or None,
                    # TODO: уточнить должность бухгалтера — в bill_doc_details_j нет отдельного поля
                    position=signatures.get("position") or None,
                    auth_method="1",
                    tip_podpis="2",
                )
                attorney_acc = signatures.get("attorney_accountant")
                if attorney_acc:
                    doc_num, doc_date = _parse_attorney(attorney_acc)
                    accountant_signer.auth_method = "5"
                    accountant_signer.paper_doc_number = doc_num
                    accountant_signer.paper_doc_date = doc_date
                signers.append(accountant_signer)

        # ------------------------------------------------------------------
        # 9. Позиции счёта — итерация по items_func
        # ------------------------------------------------------------------
        # Ключ строки УПД — позиция + ГТД. items_func возвращает по одной
        # строке на каждую пару (позиция, ГТД); если ГТД для позиции не
        # известен — одна строка с gtd=NULL.
        #
        # КИЗ привязаны к отгрузке (Расход.КодОтгрузки → entering_marked),
        # а не к ГТД. У refinement-карты ключ (key, gtd) — точное
        # сопоставление по ГТД (если функция разбила позицию на несколько
        # ГТД). Если refinement промахнулся — fallback на primary по одному
        # key, который содержит объединение КИЗ по всем ГТД этой позиции.
        # refine_kind: 'kp' для split (66*) и normal; 'ks' для transfer (48*).
        try:
            vat_rate_num = float(vat_rate_str.replace("%", "")) / 100.0
        except ValueError:
            vat_rate_num = 0.22

        from collections import defaultdict
        row_kiz_pcs_by_key: Dict[Any, int] = defaultdict(int)
        items: List[BillItem] = []
        for idx, item in enumerate(items_func, start=1):
            kp = item.get("kp")
            gtd = item.get("gtd")
            ks = item.get("ks")

            # --- КИЗ: refinement (key, gtd) → fallback primary (key) ---
            #
            # Логика:
            #   • refinement hit                → source='refinement'
            #   • refinement miss + primary hit → source='primary'
            #     – если gtd!=None и есть kiz   → WARNING (аномалия)
            #     – если gtd=None               → DEBUG (норма: функция не
            #                                       знает ГТД, взяли все КИЗ ks)
            #   • оба miss                      → source='none' → WARNING
            key = kp if refine_kind == 'kp' else ks
            entry = refinement_map.get((key, gtd))
            logger.debug('loop refinement_map entry=%s', entry)
            source = 'refinement'
            if entry is None:
                entry = primary_map.get(key)
                logger.debug('loop primary_map entry=%s', entry)
                if entry is None:
                    source = 'none'
                    entry = ([], 0)
                    logger.warning(
                        "KIZ: не найдено ни refinement, ни primary "
                        "(bill=%s, kind=%s, key=%s, gtd=%r) — "
                        "КИЗ для позиции будут пустыми",
                        bill_no, refine_kind, key, gtd,
                    )
                else:
                    source = 'primary'
                    if gtd is not None and entry[0]:
                        logger.warning(
                            "KIZ: refinement промах (bill=%s, kind=%s, "
                            "key=%s, gtd=%r) — взят primary "
                            "(%d шт., pcs=%d)",
                            bill_no, refine_kind, key, gtd,
                            len(entry[0]), entry[1],
                        )
                    else:
                        logger.debug(
                            "KIZ: refinement промах (bill=%s, kind=%s, "
                            "key=%s, gtd=%r), gtd=None — взят primary "
                            "(%d шт., pcs=%d)",
                            bill_no, refine_kind, key, gtd,
                            len(entry[0]), entry[1],
                        )
            kiz_list, kiz_total_pcs = entry
            row_kiz_pcs_by_key[key] += kiz_total_pcs
            logger.debug(f'key={key}, kiz_total_pcs={kiz_total_pcs} \
                    row_kiz_pcs_by_key[key]={row_kiz_pcs_by_key[key]}')

            # Диагностика: полный контекст обработки КИЗ для этой строки.
            # На INFO — только когда КИЗ попали (или не попали) — видно по
            # source. Для 48300199 увидим: source=primary, kiz_n=2, pcs=2.
            logger.info(
                "KIZ[%d/%d]: bill=%s kind=%s kp=%s ks=%s gtd=%r "
                "source=%s kiz_n=%d pcs=%d shp=%s qnt=%s",
                idx, len(items_func), bill_no, refine_kind,
                kp, ks, gtd, source,
                len(kiz_list or []), kiz_total_pcs,
                item.get('shp'), item.get('qnt'),
            )

            # --- Цена ---
            # items_func.price = ЦенаНДС (с НДС) — то же, что было price_with_vat
            price_with_vat = float(item.get("price") or 0)
            price_without_vat = (
                price_with_vat / (1 + vat_rate_num)
                if vat_rate_num != 0 else price_with_vat
            )

            # --- Количество ---
            # items_func.shp — отгружено с cap/fallback (см. функцию);
            # items_func.qnt — Кол-во из содержания счёта.
            # Для УПД берём shp (что фактически отгружено); при NULL — qnt.
            qty_raw = item.get("shp")
            if qty_raw is None:
                qty_raw = item.get("qnt") or 0
            quantity = float(qty_raw)

            total_without_vat = price_without_vat * quantity
            total_with_vat = total_without_vat * (1 + vat_rate_num)
            vat_amount = total_with_vat - total_without_vat

            # --- ОКЕИ ---
            # В функции КодОКЕИ отдаётся как есть (может быть NULL).
            # Воспроизводим fallback из прежнего sql_items_bill.
            okei_code = str(item.get("okei") or "").strip()
            if not okei_code:
                ed = (item.get("ed") or "").strip()
                if ed.lower().startswith("шт"):
                    okei_code = "796"
                elif ed == "м":
                    okei_code = "6"
                else:
                    okei_code = "796"

            # --- Наименование ---
            # items_func.ks_name — «зрелая» логика (включая обёртку для
            # поставщика 215878 с префиксом/суффиксом, зависящим от даты счёта).
            # Раньше name брался из bc."Наименование" (item_name) — это теряло
            # форматирование; теперь используем ks_name.
            name = item.get("ks_name") or ""
            if not name:
                # защита от NULL: в теории функция должна была заполнить
                # ks_name из rs.Наименование, но подстрахуемся
                name = (item.get("art1c") or "").strip() or "—"

            items.append(
                build_model(
                    BillItem,
                    context=f"строка {idx} счёта {bill_no}",
                    row_num=idx,
                    name=name,
                    okei_code=okei_code.zfill(3),
                    okei_name=item.get("ed") or "шт",
                    quantity=quantity,
                    price_without_vat=round(price_without_vat, 2),
                    total_without_vat=round(total_without_vat, 2),
                    vat_rate=vat_rate_str,
                    vat_amount=round(vat_amount, 2),
                    total_with_vat=round(total_with_vat, 2),
                    ks=ks,
                    oksm=item.get("ОКСМ"),
                    country_origin=item.get("Страна"),
                    dt_num=gtd,
                    kiz_list=kiz_list or [],
                    kiz_total_pcs=kiz_total_pcs,
                )
            )

        # ------------------------------------------------------------------
        # 9.1. Проверка правил маркировки (КИЗ)
        # ------------------------------------------------------------------
        # Нарушение = нельзя формировать XML: это нарушение правил
        # маркировки, а не косметическая проблема. Падаем с понятным
        # сообщением — cli_client ловит ValueError и выходит с кодом 1.
        kiz_violations = check_kiz_consistency(items, bill_no=bill_no)
        # Sanity: сумма pcs по всем строкам key должна равняться primary_map[key].
        # Если разошлось — часть КИЗ потеряна или задвоена.
        for key_s, (_kiz_list_p, pcs_p) in primary_map.items():
            got = row_kiz_pcs_by_key.get(key_s, 0)
            if got != pcs_p:
                kiz_violations.append(
                    f"bill={bill_no} key={key_s}: сумма pcs по строкам "
                    f"({got}) != primary ({pcs_p}) — "
                    f"вероятна потеря/задвоение КИЗ"
                )

        if kiz_violations:
            msg = (
                f"Нарушение правил маркировки (КИЗ) в счёте {bill_no} "
                f"({len(kiz_violations)} нарушений):\n  "
                + "\n  ".join(kiz_violations)
            )
            if self.raise_on_kiz_violation:
                raise ValueError(msg)
            else:
                logger.error(msg)

        # ------------------------------------------------------------------
        # 10. Платёжно-расчётные документы (СвПРД)
        # ------------------------------------------------------------------
        payment_docs: List[PaymentDoc] = []
        for pp in contracts.get("bill_pp_list") or []:
            num = pp.get("prd_number")
            logger.debug("ПРД номер=%s", num
                         )
            d = _parse_date(pp.get("prd_date"))
            if num and d:
                payment_docs.append(PaymentDoc(prd_number=str(num), prd_date=d))

        # ------------------------------------------------------------------
        # 10.1 Авансовые счёта-фактуры (строка 5б → СопрДокФХЖ)
        # ------------------------------------------------------------------
        sopr_docs: List[SoprDoc] = []
        for av in contracts.get("avans_list") or []:
            num = av.get("num")
            raw_date = av.get("date")
            d = _parse_date(raw_date)

            if not num:
                logger.warning(
                    "avans_list: запись без номера пропущена: %r", av
                )
                continue
            if not d:
                logger.warning(
                    "avans_list: запись %r — не удалось разобрать дату %r",
                    num, raw_date,
                )
                continue

            sopr_docs.append(
                SoprDoc(name="АСЧФ", number=str(num), doc_date=d, extra_info=None)
            )

        if sopr_docs:
            logger.info("Авансовых счетов-фактур (строка 5б): %d", len(sopr_docs))

        # ------------------------------------------------------------------
        # 11. Даты и номера для шапки/передачи
        # ------------------------------------------------------------------
        bill_date = _parse_date(document.get("bill_date"))
        factura_date = _parse_date(document.get("factura_date"))
        invoice_date_raw = _parse_date(document.get("invoice_date_raw"))
        parent_date = _parse_date(document.get("parent_date"))

        # СвСчФакт/@НомерДок = COALESCE(sf_num, invoice_num_raw)
        sv_sch_number = (
            document.get("sf_num") or document.get("invoice_num_raw") or ""
        )
        sv_sch_date = factura_date or bill_date

        # Дата передачи: для doc ≠ 'Счет'/'СчетФакс' — invoice_date_raw
        transfer_date = invoice_date_raw or bill_date

        # ------------------------------------------------------------------
        # 12. Документ-подтверждение отгрузки (ДокПодтвОтгрНом)
        # ------------------------------------------------------------------
        dok_podtverzh_name = DOC_NAME_OPERATOR
        dok_podtverzh_number = (
            document.get("sf_num") or document.get("invoice_num_raw") or ""
        )
        dok_podtverzh_date = invoice_date_raw or sv_sch_date

        # ------------------------------------------------------------------
        # 13. Основание (ОснПер)
        # ------------------------------------------------------------------
        basis_from_bill = document.get("basis_from_bill")
        if basis_from_bill:
            basis_doc_name = basis_from_bill
        else:
            basis_doc_name = "Основной договор"

        parent_bill = document.get("parent_bill") or bill_no
        # prefix = document.get("prefix") or ""
        prefix = seller_j.get("prefix_invoice") or ""
        parent_bill_str = str(parent_bill)
        if len(parent_bill_str) >= 8:
            basis_doc_number = f"{prefix}{parent_bill_str[:4]}-{parent_bill_str[4:]}"
        else:
            basis_doc_number = f"{prefix}{parent_bill_str}"
        basis_doc_date = parent_date or bill_date

        # ------------------------------------------------------------------
        # 14. ИдГосКон
        # ------------------------------------------------------------------
        state_contract_number = contracts.get("state_contract_number")
        # XSD: 20..25 символов; если не подходит — не выводим
        if state_contract_number and not (20 <= len(state_contract_number) <= 25):
            logger.warning(
                "ИдГосКон=%r имеет недопустимую длину, пропускаем",
                state_contract_number,
            )
            state_contract_number = None

        # ------------------------------------------------------------------
        # 15. BillData
        # ------------------------------------------------------------------
        bill_data = build_model(
            BillData,
            context=f"счёт {bill_no}",
            bill_number=str(bill_no),
            bill_date=bill_date,
            upd_number=sv_sch_number,
            upd_date=sv_sch_date or date.today(),
            upd_file="",
            function="СЧФДОП",
            fact_housing_name=FACT_HOUSING_NAME,
            doc_name_operator=DOC_NAME_OPERATOR,
            seller=seller,
            buyer=buyer,
            bank=bank,
            tax=tax,
            # signer оставляем для совместимости (первый)
            signer=signers[0] if signers else None,
            signers=signers,
            items=items,
            payment_docs=payment_docs,
            state_contract_number=state_contract_number,
            basis_doc_name=basis_doc_name,
            basis_doc_number=basis_doc_number,
            basis_doc_date=basis_doc_date,
            operation_content="Товары переданы",
            operation_type="продажа",
            transfer_date=transfer_date,
            transfer_start_date=transfer_date,
            transfer_end_date=transfer_date,
            dok_podtverzh_name=dok_podtverzh_name,
            dok_podtverzh_number=dok_podtverzh_number,
            dok_podtverzh_date=dok_podtverzh_date,
            sopr_docs=sopr_docs,
            consignee_address=consignee_address,
            inf_field1=inf_field1,
        )
        return bill_data

    # ------------------------------------------------------------------
    def _load_from_json(self, bill_no: int, upd_number: str) -> BillData:
        with open(self.json_path, "r", encoding="utf-8") as f:
            data = json.load(f)
        data["upd_number"] = upd_number
        return BillData(**data)
