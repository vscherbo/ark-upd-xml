#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
Библиотека для извлечения адресных данных из ответа DaData Suggestions
и сохранения их в PostgreSQL (таблица ext.gran_address).

Публичный API:
    DBConfig.from_ini(path)                     -> DBConfig
    setup_logging(level, log_file, to_console)

    extract_address_data(suggestion)            -> dict | None
    extract_from_suggestions(suggestions)       -> list[dict]

    insert_addresses(addresses, db_config)      -> int
    save_response(response, db_config)          -> int   # <-- главная точка входа
    parse_suggestions(json_str)                 -> list[dict]   # для CLI/JSON

`response` в save_response может быть:
    - dict   с ключом 'suggestions'      (обычный ответ DaData)
    - list   самих suggestions
    - str    с JSON                      (для CLI-режима)

Пароль к PostgreSQL НЕ передаётся: psycopg2/libpq возьмёт его из ~/.pgpass.
"""

import argparse
import codecs
import configparser
import hashlib
import json
import logging
import re
import sys
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Sequence, Tuple, Union

import psycopg2

DEFAULT_CONF_FILE = 'save_address_dadata.conf'
DEFAULT_LOG_FILE = 'save_address.log'
DEFAULT_TABLE = 'ext.gran_address'

JSONB_FIELDS = {'divisions', 'history_values', 'unparsed_parts'}
ADDRESS_FIELDS = {
    'value', 'unrestricted_value',
    'postal_code', 'country', 'country_iso_code', 'federal_district',
    'region_fias_id', 'region_kladr_id', 'region_iso_code', 'region_with_type',
    'region_type', 'region_type_full', 'region',
    'area_fias_id', 'area_kladr_id', 'area_with_type', 'area_type',
    'area_type_full', 'area',
    'sub_area_fias_id', 'sub_area_kladr_id', 'sub_area_with_type',
    'sub_area_type', 'sub_area_type_full', 'sub_area',
    'city_fias_id', 'city_kladr_id', 'city_with_type', 'city_type',
    'city_type_full', 'city', 'city_area', 'city_district_with_type',
    'city_district_type', 'city_district_type_full', 'city_district',
    'settlement_fias_id', 'settlement_kladr_id', 'settlement_with_type',
    'settlement_type', 'settlement_type_full', 'settlement',
    'street_fias_id', 'street_kladr_id', 'street_with_type', 'street_type',
    'street_type_full', 'street',
    'stead_fias_id', 'stead_cadnum', 'stead_type', 'stead_type_full', 'stead',
    'house_fias_id', 'house_kladr_id', 'house_cadnum', 'house_flat_count',
    'house_type', 'house_type_full', 'house',
    'block_type', 'block_type_full', 'block',
    'flat_fias_id', 'flat_cadnum', 'flat_area', 'square_meter_price',
    'flat_price', 'flat_type', 'flat_type_full', 'flat',
    'room_fias_id', 'room_cadnum', 'room_type', 'room_type_full', 'room',
    'postal_box', 'fias_id', 'fias_level', 'fias_actuality_state',
    'kladr_id', 'geoname_id', 'capital_marker', 'okato', 'oktmo',
    'tax_office', 'tax_office_legal', 'geo_lat', 'geo_lon', 'qc_geo',
    'beltway_hit', 'beltway_distance', 'divisions', 'timezone', 'source',
    'ogrn'
}
#    'ogrn', 'фирма'

# ---------- Конфигурация БД (без пароля — берётся из ~/.pgpass) ----------


@dataclass
class DBConfig:
    host: str = 'vm-pg'
    port: str = '5432'
    dbname: str = 'arc_energo'
    user: str = 'arc_energo'

    @classmethod
    def from_ini(cls, path: str = DEFAULT_CONF_FILE,
                 section: str = 'database') -> 'DBConfig':
        cfg = configparser.ConfigParser(allow_no_value=True)
        cfg.read(path)
        return cls(
            host=cfg.get(section, 'host', fallback='vm-pg'),
            port=cfg.get(section, 'port', fallback='5432'),
            dbname=cfg.get(section, 'dbname', fallback='arc_energo'),
            user=cfg.get(section, 'user', fallback='arc_energo'),
        )


# ---------- Логирование ----------
def setup_logging(log_level: str = 'DEBUG',
                  log_file: str = DEFAULT_LOG_FILE,
                  to_console: bool = True) -> None:
    numeric_level = getattr(logging, log_level.upper(), None)
    if not isinstance(numeric_level, int):
        raise ValueError('Invalid log level: %s' % log_level)

    log_format = ('[%(filename)-20s:%(lineno)4s - %(funcName)20s()] '
                  '%(levelname)-7s | %(asctime)-15s | %(message)s')

    root = logging.getLogger()
    for h in list(root.handlers):
        root.removeHandler(h)
    root.setLevel(numeric_level)

    fh = logging.FileHandler(log_file, mode='a', encoding='utf-8')
    fh.setLevel(numeric_level)
    fh.setFormatter(logging.Formatter(log_format))
    root.addHandler(fh)

    if to_console:
        ch = logging.StreamHandler()
        ch.setLevel(numeric_level)
        ch.setFormatter(logging.Formatter(log_format))
        root.addHandler(ch)


# ---------- Извлечение адресных данных ----------
def extract_address_data(suggestion: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """Из одного suggestion берёт data.address.data, убирает metro и history_values,
    добавляет value, unrestricted_value, ogrn, фирма. Оставляет только поля новой таблицы."""
    data = suggestion.get('data')
    if not data:
        return None

    ogrn = data.get('ogrn')
    if not ogrn:
        return None

    address = data.get('address')
    if not address:
        return None

    address_data = address.get('data')
    if not address_data:
        return None

    # Оставляем только те ключи, которые есть в новой таблице
    result = {k: v for k, v in address_data.items() if k in ADDRESS_FIELDS}

    # Игнорируемые атрибуты
    result.pop('metro', None)
    result.pop('history_values', None)

    # Добавляем организационные и внешние поля
    result['ogrn'] = ogrn
    result['value'] = suggestion.get('value')
    result['unrestricted_value'] = suggestion.get('unrestricted_value')

    return result


def extract_from_suggestions(suggestions: Sequence[Dict[str, Any]]
                             ) -> List[Dict[str, Any]]:
    """Из списка suggestions делает список словарей address.data."""
    extracted: List[Dict[str, Any]] = []
    for idx, sugg in enumerate(suggestions):
        addr_data = extract_address_data(sugg)
        if addr_data:
            extracted.append(addr_data)
        else:
            logging.warning('Пропущен suggestion #%d: нет address.data', idx)
    return extracted


# ---------- Универсальный приём ответа (dict | list | str) ----------
def _response_to_addresses(response: Union[str, dict, list]
                           ) -> List[Dict[str, Any]]:
    """Приводит любой вариант ответа к списку словарей address.data."""
    # 1) JSON-строка — для CLI
    if isinstance(response, str):
        try:
            response = json.loads(response)
        except json.JSONDecodeError as exc:
            logging.error('Ошибка парсинга JSON: %s', exc)
            return []

    # 2) Список suggestions
    if isinstance(response, list):
        return extract_from_suggestions(response)

    # 3) Словарь с 'suggestions'
    if isinstance(response, dict):
        suggestions = response.get('suggestions')
        if not isinstance(suggestions, list):
            logging.error("Поле 'suggestions' отсутствует или не является списком")
            return []
        return extract_from_suggestions(suggestions)

    logging.error('Неподдерживаемый тип ответа: %r', type(response))
    return []


# Совместимость со старым API
def parse_suggestions(json_str: str) -> List[Dict[str, Any]]:
    """Парсит JSON-строку {'suggestions': [...]} -> список address.data."""
    return _response_to_addresses(json_str)


# ---------- Сохранение в БД ----------
def get_db_connection(db_config: DBConfig) -> 'psycopg2.extensions.connection':
    """Соединение с PG. Пароль не передаём — libpq сам возьмёт его из ~/.pgpass."""
    return psycopg2.connect(
        host=db_config.host,
        port=db_config.port,
        dbname=db_config.dbname,
        user=db_config.user,
    )


def insert_addresses(addresses: List[Dict[str, Any]],
                     db_config: DBConfig,
                     table: str = DEFAULT_TABLE) -> int:
    """Пакетная вставка списка адресных словарей."""
    if not addresses:
        logging.info('Нет данных для вставки')
        return 0

    all_keys = set()
    for addr in addresses:
        all_keys.update(addr.keys())
    columns = sorted(all_keys)

    placeholders = ', '.join(['%s'] * len(columns))
    col_names = ', '.join(columns)
    insert_sql = 'INSERT INTO %s (%s) VALUES (%s) ON CONFLICT DO NOTHING' % (
        table, col_names, placeholders)

    conn = None
    cur = None
    inserted = 0
    try:
        conn = get_db_connection(db_config)
        cur = conn.cursor()
        for addr in addresses:
            values = []
            for col in columns:
                val = addr.get(col)
                if col in JSONB_FIELDS and val is not None:
                    try:
                        val = json.dumps(val, ensure_ascii=False)
                    except (TypeError, ValueError) as exc:
                        logging.warning(
                            'Не удалось сериализовать поле %s в JSON: %s', col, exc
                        )
                        val = None
                values.append(val)
            cur.execute(insert_sql, values)
            inserted += 1
        conn.commit()
        logging.info('Вставлено записей: %d', inserted)
    except psycopg2.Error as exc:
        logging.error('Ошибка БД: %s', exc)
        if conn:
            conn.rollback()
        raise
    finally:
        if cur:
            cur.close()
        if conn:
            conn.close()
    return inserted


def save_response(response: Union[str, dict, list],
                  db_config: DBConfig,
                  table: str = DEFAULT_TABLE) -> int:
    """
    Главная точка входа: принимает результат запроса к DaData
    (dict со 'suggestions', либо list suggestions, либо JSON-строку)
    и записывает адресные данные в БД.
    """
    addresses = _response_to_addresses(response)
    if not addresses:
        logging.warning('Не найдено ни одного address.data')
        return 0
    return insert_addresses(addresses, db_config, table=table)


# ---------- CLI (опционально, обратная совместимость) ----------
def _main() -> None:
    parser = argparse.ArgumentParser(
        description='Загрузка адресных данных из JSON DaData в таблицу ext.gran_address'
    )
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument('--file', type=str, help='Путь к JSON-файлу с ответом DaData')
    group.add_argument('--json', type=str, help='Строка JSON с ответом DaData')
    group.add_argument('--stdin', action='store_true',
                       help='Читать JSON из стандартного ввода')
    parser.add_argument('--conf', type=str, default=DEFAULT_CONF_FILE,
                        help='ini-файл с параметрами БД')
    parser.add_argument('--log_file', type=str, default=DEFAULT_LOG_FILE)
    parser.add_argument('--log_level', type=str, default='INFO')
    args = parser.parse_args()

    setup_logging(args.log_level, log_file=args.log_file)

    if args.file:
        try:
            with codecs.open(args.file, 'r', 'utf-8') as f:
                json_str = f.read()
            logging.info('Чтение файла: %s', args.file)
        except OSError as exc:
            logging.error('Не удалось прочитать файл: %s', exc)
            sys.exit(1)
    elif args.json:
        json_str = args.json
    else:
        try:
            json_str = sys.stdin.read()
            logging.info('Чтение JSON из stdin')
        except OSError as exc:
            logging.error('Ошибка чтения stdin: %s', exc)
            sys.exit(1)

    if not json_str:
        logging.error('Пустой JSON')
        sys.exit(1)

    db_config = DBConfig.from_ini(args.conf)
    inserted = save_response(json_str, db_config)
    logging.info('Сохранено записей: %d', inserted)

# ============================================================================
# gp (Грузополучатель) — разрешение произвольного адреса через DaData
# ============================================================================


try:
    from rapidfuzz import fuzz as _rf_fuzz
except ImportError:                                       # pragma: no cover
    _rf_fuzz = None
    logging.warning(
        "rapidfuzz не установлен — скоринг gp будет некорректным. "
        "Установите: pip install rapidfuzz"
    )

GP_CACHE_TABLE = 'ext.gp_address_cache'
GP_SIMILARITY_THRESHOLD = 65.0
GP_LEGAL_ENTITY_THRESHOLD = 75.0

# Префиксы юрлиц/ИП в начале gp (лёгкая очистка).
# Слово после префикса: в кавычках «...»/"..." ИЛИ 1–3 слова с заглавной.
# Используется только как fallback, когда индекса в строке нет
_GP_ORG_PREFIX_RE = re.compile(
    r'^\s*\b(?:'
    r'ООО|ПАО|ЗАО|ОАО|АО|ИП|ФГУП|ГУП|МУП|НКО|АНО|ТСЖ|ТСН|СНТ|ДНП'
    r'|Общество\s+с\s+ограниченной\s+ответственностью'
    r'|Акционерное\s+общество'
    r'|Публичное\s+акционерное\s+общество'
    r'|Закрытое\s+акционерное\s+общество'
    r'|Индивидуальный\s+предприниматель'
    r')\b'
    r'(?:\s*["«][^"»]*["»])?'
    r'(?:\s+[А-ЯЁ][\w\-]+(?:\s+[А-ЯЁ][\w\-]+){0,2})?'
    r'[\s,;]*',
    re.IGNORECASE,
)

_GP_LITERAL_FIXES = [
    (re.compile(r'г\.\s*окр\.?', re.I), 'г.о.'),
    (re.compile(r'\bг\.?\s*округ\b', re.I), 'г.о.'),
    (re.compile(r'\bгородской\s+округ\b', re.I), 'г.о.'),
    (re.compile(r'\bобл\.\b', re.I), 'обл'),
    (re.compile(r'\bр-н\.\b', re.I), 'р-н'),
    (re.compile(r'\bпос\.\b', re.I), 'пос'),
    (re.compile(r'\bдер\.\b', re.I), 'дер'),
]


def _gp_norm_ws(s: str) -> str:
    return re.sub(r'\s+', ' ', s).strip()


def _gp_apply_literal_fixes(s: str) -> str:
    for pat, repl in _GP_LITERAL_FIXES:
        s = pat.sub(repl, s)
    return s


def _gp_strip_org_prefix(s: str) -> str:
    m = _GP_ORG_PREFIX_RE.match(s)
    return s[m.end():].strip(' ,;') if m else s


def gp_extract_org_prefix(raw: str) -> Optional[str]:
    """Возвращает org-префикс (до индекса / до 'Адрес:') или None."""
    if not raw:
        return None
    org_prefix, _ = _gp_split_org_address(raw)
    logging.debug("gp: extracted org prefix=%r", org_prefix)
    return org_prefix


# Маркер "Адрес:" (юр./факт./почтовый/доставки) в конце org-префикса —
# принадлежит адресу, не имени организации. Убираем целиком, вместе
# с окружающей пунктуацией.
_GP_ADDRESS_LABEL_TAIL_RE = re.compile(
    r'[,\s]*'
    r'(?:(?:юр\.?|юридический|факт\.?|фактический|почтовый)\s+)?'
    r'адрес'
    r'(?:\s+доставки)?'
    r'\s*[:\-]?[,\s]*$',
    re.IGNORECASE,
)


def _gp_split_org_address(raw: str) -> Tuple[Optional[str], str]:
    """
    Разделяет gp на (org_prefix, address_part).

    Стратегия:
      1. Найти первый 6-значный индекс. Всё до него — head (org-префикс);
         всё с него — address_part.
      2. Из head убрать хвостовой маркер 'Адрес:' (юр./факт./почтовый/
         'адрес доставки') вместе с окружающей пунктуацией.
      3. Если индекса нет — fallback на _GP_ORG_PREFIX_RE (ловим
         'ООО "..."' без индекса).
      4. Если и regex не сработал — (None, raw).

    Логика «префикс не извлечён» = org_prefix is None → считаем,
    что грузополучатель — то же юрлицо, что и покупатель
    (по договорённости).
    """
    if not raw or not raw.strip():
        return None, raw or ''

    raw = raw.strip()

    # --- 1. По индексу (6 цифр) ---
    m = re.search(r'\b\d{6}\b', raw)
    if m:
        head = raw[:m.start()].strip()
        tail = raw[m.start():].strip()

        # Убрать хвостовой маркер 'Адрес:' из head
        head_no_label = _GP_ADDRESS_LABEL_TAIL_RE.sub('', head).strip(' ,;:—–-')

        # Обрезать разделители по краям
        head_final = head_no_label or None
        logging.debug(
            "gp: split by index → org_prefix=%r address_part[:80]=%r",
            head_final, tail[:80],
        )
        return head_final, tail

    # --- 2. Без индекса — regex org-префикса ---
    m2 = _GP_ORG_PREFIX_RE.match(raw)
    if m2 and m2.end() > 0:
        prefix = m2.group(0).strip(' ,;') or None
        tail = raw[m2.end():].lstrip(' ,;:')
        logging.debug(
            "gp: split by regex (no index) → org_prefix=%r "
            "address_part[:80]=%r",
            prefix, tail[:80],
        )
        return prefix, tail

    # --- 3. Ничего не выделили ---
    logging.debug(
        "gp: split → no prefix, address_part[:80]=%r", raw[:80],
    )
    return None, raw


def gp_extract_postal(s: str) -> Optional[str]:
    m = re.search(r'\b(\d{6})\b', s)
    return m.group(1) if m else None


def gp_query_hash(raw: str) -> str:
    """
    Стабильный ключ кэша — SHA-256 от нормализованной address_part
    (без org-префикса и без 'Адрес:').

    Семантика: кэш хранит разрешение АДРЕСА, а не строки gp.
    Покупатели с одинаковым адресом (но разными org-префиксами) → один hit.
    """
    _, addr_part = _gp_split_org_address(raw)
    norm = _gp_norm_ws(addr_part).lower()
    norm = _gp_apply_literal_fixes(norm)
    norm = re.sub(r'[^\w\s,.\-]', '', norm)
    norm = re.sub(r'\s+', ' ', norm).strip()
    return hashlib.sha256(norm.encode('utf-8')).hexdigest()


def gp_suggestion_to_address_rf(
    suggestion: Dict[str, Any],
) -> Optional[Dict[str, Any]]:
    """
    Собирает AddressRF-compatible dict из suggestion.data.
    Возвращает None, если нет обязательных полей (region_code/region_name).
    """
    data = suggestion.get("data") or {}

    region_kladr = (data.get("region_kladr_id") or "").strip()
    region_code = region_kladr[:2] if len(region_kladr) >= 2 else ""
    region_name = (data.get("region_with_type") or "").strip()

    if not region_code or not region_name:
        logging.warning(
            "gp: suggestion без обязательных полей АдрРФ "
            "(region_code=%r, region_name=%r)", region_code, region_name,
        )
        return None

    postal = (data.get("postal_code") or "").strip()
    if len(postal) != 6:
        postal = None

    def _s(key: str) -> Optional[str]:
        v = (data.get(key) or "").strip()
        return v or None

    result = {
        "region_code": region_code,
        "region_name": region_name,
        "postal_code": postal,
        "district": _s("city_district_with_type") or _s("area_with_type"),
        "city": _s("city_with_type"),
        "locality": _s("settlement_with_type"),
        "street": _s("street_with_type"),
        "house": _s("house"),
        "building": _s("block"),
        "apartment": _s("flat"),
        "extra_info": None,
    }
    logging.debug("gp: AddressRF dict built: %r", result)
    return result


def gp_get_from_cache(
    query_hash: str, db_config: DBConfig,
) -> Optional[Dict[str, Any]]:
    """Возвращает {'resolved_rf':..., 'similarity':...} или None."""
    conn = cur = None
    try:
        conn = get_db_connection(db_config)
        cur = conn.cursor()
        cur.execute(
            f"SELECT resolved_rf, similarity FROM {GP_CACHE_TABLE} "
            f"WHERE query_hash = %s",
            (query_hash,),
        )
        row = cur.fetchone()
        if row:
            logging.debug("gp_cache: hit %s sim=%s",
                          query_hash[:12], row[1])
            return {"resolved_rf": row[0], "similarity": row[1]}
        logging.debug("gp_cache: miss %s", query_hash[:12])
        return None
    except psycopg2.Error as exc:
        logging.error("gp_cache: read error: %s", exc)
        return None
    finally:
        if cur:
            cur.close()
        if conn:
            conn.close()


def gp_save_to_cache(
    query_hash: str,
    raw_gp: str,
    cleaned_gp: str,
    dadata_json: Optional[Any],
    resolved_rf: Optional[Dict[str, Any]],
    similarity: float,
    db_config: DBConfig,
) -> None:
    conn = cur = None
    try:
        conn = get_db_connection(db_config)
        cur = conn.cursor()
        cur.execute(
            f"""
            INSERT INTO {GP_CACHE_TABLE}
                (query_hash, raw_gp, cleaned_gp, dadata_json,
                 resolved_rf, similarity)
            VALUES (%s, %s, %s, %s, %s, %s)
            ON CONFLICT (query_hash) DO UPDATE SET
                cleaned_gp  = EXCLUDED.cleaned_gp,
                dadata_json = EXCLUDED.dadata_json,
                resolved_rf = EXCLUDED.resolved_rf,
                similarity  = EXCLUDED.similarity,
                created_at  = now()
            """,
            (
                query_hash,
                raw_gp,
                cleaned_gp,
                json.dumps(dadata_json, ensure_ascii=False)
                if dadata_json is not None else None,
                json.dumps(resolved_rf, ensure_ascii=False)
                if resolved_rf is not None else None,
                similarity,
            ),
        )
        conn.commit()
        logging.debug("gp_cache: saved %s sim=%.1f",
                      query_hash[:12], similarity)
    except psycopg2.Error as exc:
        logging.error("gp_cache: write error: %s", exc)
        if conn:
            conn.rollback()
    finally:
        if cur:
            cur.close()
        if conn:
            conn.close()

# ============================================================================
# Нормализация для скоринга (отдельно от очистки для запроса!)
# ============================================================================


_GP_ADDR_ABBREV = {
    'обл': 'область',
    'р-н': 'район',
    'г': 'город',
    'гор': 'город',
    'д': 'деревня',
    'дер': 'деревня',
    'с': 'село',
    'пос': 'посёлок',
    'ул': 'улица',
    'тер': 'территория',
    'пр-т': 'проспект',
    'пр': 'проспект',
    'пер': 'переулок',
    'ш': 'шоссе',
    'наб': 'набережная',
    'пл': 'площадь',
    'кв': 'квартира',
    'корп': 'корпус',
    'стр': 'строение',
    'мкр': 'микрорайон',
}


def _gp_normalize_for_score(s: str) -> str:
    """
    Нормализация строки ИСКЛЮЧИТЕЛЬНО для скоринга.

    Отличия от очистки для запроса к DaData:
      • 'г.о.'/'городской округ'/'г. окр.' УБИРАЮТСЯ полностью
        (потому что suggestion отдаёт 'г Чехов', а не 'г.о. Чехов';
         иначе получаем ложное расхождение).
      • Сокращения приводятся к полным формам
        (обл→область, г→город, д→деревня и т.п.).
      • Пунктуация убирается, дефисные токены сохраняются
        ('масново-жуково' остаётся одним токеном).
    """
    if not s:
        return ''
    s = s.lower()
    # Убираем 'городской округ' — несовместимо с 'город' из suggestion
    s = re.sub(
        r'\b(?:городской\s+округ|г\.?\s*о\.?|г\.\s*окр\.?)\b',
        ' ', s, flags=re.I,
    )
    # Токенизация: буквы/цифры + дефисы внутри слов
    tokens = re.findall(
        r'[а-яёa-z0-9]+(?:-[а-яёa-z0-9]+)*', s, flags=re.UNICODE,
    )
    out: List[str] = []
    for t in tokens:
        repl = _GP_ADDR_ABBREV.get(t)
        out.append(repl if repl else t)
    return ' '.join(out)


def gp_clean_variants(raw: str) -> List[Tuple[str, str]]:
    """
    Варианты запроса к DaData в порядке возрастания агрессивности.

    ВАЖНО: org-префикс (и 'Адрес:') убираются СРАЗУ — DaData адреса
    не ищет по строкам с 'ООО ...' / 'Адрес: ...' в начале.
    """
    if not raw:
        return []

    variants: List[Tuple[str, str]] = []
    seen: set[str] = set()

    def _add(name: str, s: str) -> None:
        s = _gp_norm_ws(s).strip(' ,;')
        if s and s not in seen:
            seen.add(s)
            variants.append((name, s))

    org_prefix, address_part = _gp_split_org_address(raw)
    logging.debug(
        "gp: split → org_prefix=%r, address_part=%r",
        org_prefix, (address_part or '')[:100],
    )

    # 1. Основной вариант: address_part + literal fixes
    v1 = _gp_apply_literal_fixes(_gp_norm_ws(address_part))
    _add("strip_prefix", v1)

    # 2. Начиная с первого 6-значного индекса (на случай если split
    #    не сработал, а индекс в строке всё-таки есть)
    m = re.search(r'\b\d{6}\b', v1)
    if m and m.start() > 0:
        _add("from_index", v1[m.start():])

    # 3. После первой запятой (агрессивнее)
    if ',' in v1:
        _add("after_comma", v1.split(',', 1)[1])

    # 4. Fallback: оригинал (если всё остальное не сработало)
    _add("original", _gp_apply_literal_fixes(_gp_norm_ws(raw)))

    return variants


def gp_score_suggestion(
    query: str,
    suggestion: Dict[str, Any],
) -> float:
    """
    Скоринг suggestion по fuzz.ratio на нормализованных строках.

    ПОЧЕМУ fuzz.ratio, а не WRatio/token_set_ratio:
      • WRatio включает partial_ratio — находит query как подстроку
        в длинном suggestion (с 'тер Жуковская, ул Алфёровская') и
        завышает скор до 95%, хотя адрес НЕ тот.
      • fuzz.ratio — полный Levenshtein: штрафует за каждый лишний
        символ. Длинный suggestion с мусором получает низкий скор.

    Сравниваем с обоими value и unrestricted_value, берём max:
      • value не содержит индекса, но чище по структуре;
      • unrestricted_value содержит индекс (важно, если query с индексом).
    """
    if _rf_fuzz is None:
        return 0.0

    q_norm = _gp_normalize_for_score(query)
    if not q_norm:
        return 0.0

    candidates: List[Tuple[float, str]] = []
    v_value = (suggestion.get("value") or "").strip()
    v_unref = (suggestion.get("unrestricted_value") or "").strip()

    for label, raw in (("value", v_value), ("unrestricted_value", v_unref)):
        if not raw:
            continue
        norm = _gp_normalize_for_score(raw)
        if not norm:
            continue
        score = _rf_fuzz.ratio(q_norm, norm)
        candidates.append((score, label))
        logging.debug(
            "gp:   score '%s' vs %s → %.1f",
            raw[:70], label, score,
        )

    if not candidates:
        return 0.0

    candidates.sort(key=lambda x: -x[0])
    best_score, best_label = candidates[0]
    logging.debug(
        "gp:   max score=%.1f (from %s)", best_score, best_label,
    )
    return best_score


def gp_select_best(
    query: str,
    suggestions: List[Dict[str, Any]],
    threshold: float = GP_SIMILARITY_THRESHOLD,
) -> Tuple[Optional[Dict[str, Any]], float]:
    """Возвращает (best_suggestion | None, best_score)."""
    if not suggestions:
        return None, 0.0

    query_postal = gp_extract_postal(query)
    logging.debug(
        "gp: scoring %d suggestions (query_postal=%r, threshold=%.1f)",
        len(suggestions), query_postal, threshold,
    )

    scored: List[Tuple[float, int, Dict[str, Any]]] = []
    for idx, sugg in enumerate(suggestions):
        logging.debug("gp: --- suggestion[%d] ---", idx)
        score = gp_score_suggestion(query, sugg)
        scored.append((score, idx, sugg))
        logging.debug(
            "gp:   suggestion[%d] final=%.1f value=%r",
            idx, score, sugg.get("value"),
        )

    scored.sort(key=lambda x: -x[0])
    best_score, best_idx, best_sugg = scored[0]
    logging.debug(
        "gp: best suggestion[%d] score=%.1f "
        "(value=%r, threshold=%.1f)",
        best_idx, best_score, best_sugg.get("value"), threshold,
    )

    if best_score < threshold:
        return None, best_score
    return best_sugg, best_score


def resolve_gp_address(
    raw_gp: str,
    db_config: DBConfig,
    api_key: str,
    threshold: float = GP_SIMILARITY_THRESHOLD,
) -> Dict[str, Any]:
    """
    Разрешает произвольную строку gp в AddressRF-compatible dict.

    Примечание по count:
      suggest_party.suggest() НЕ принимает count= (см. лог).
      Используется дефолт 10 от DaData — все 10 предложений идут
      в скоринг, лучший выбирается по fuzz.ratio.
    """
    result: Dict[str, Any] = {
        "address_rf": None,
        "similarity": 0.0,
        "status": "error",
        "extracted_prefix": None,
    }

    if not raw_gp or not raw_gp.strip():
        result["status"] = "empty"
        logging.debug("gp: empty input")
        return result

    result["extracted_prefix"] = gp_extract_org_prefix(raw_gp)

    # --- 1. Кэш ---
    qh = gp_query_hash(raw_gp)
    logging.debug("gp: query_hash=%s raw=%r", qh[:12], raw_gp[:80])
    cached = gp_get_from_cache(qh, db_config)
    if cached and cached.get("resolved_rf"):
        result["address_rf"] = cached["resolved_rf"]
        result["similarity"] = float(cached.get("similarity") or 0.0)
        result["status"] = "cached"
        logging.info("gp: cached hit sim=%.1f", result["similarity"])
        return result

    # --- 2. Варианты очистки ---
    variants = gp_clean_variants(raw_gp)
    logging.info(
        "gp: %d variants to try for %r", len(variants), raw_gp[:80],
    )

    import suggest_party  # noqa: E402

    last_response = None
    last_cleaned = raw_gp
    had_suggestions = False
    best_sim_seen = 0.0

    for variant_name, query in variants:
        logging.debug("gp: variant=%r query=%r", variant_name, query)
        try:
            # ВАЖНО: count= не передаём — suggest_party.suggest его не принимает
            response = suggest_party.suggest(query, "address", api_key)
        except Exception as exc:
            logging.error("gp: DaData failed (%s): %s", variant_name, exc)
            continue

        if isinstance(response, list):
            response = {"suggestions": response}
        suggestions = (response or {}).get("suggestions") or []
        last_response, last_cleaned = response, query
        logging.debug(
            "gp: variant=%r → %d suggestions",
            variant_name, len(suggestions),
        )

        if not suggestions:
            logging.debug(
                "gp: no suggestions for %r, next variant", variant_name,
            )
            continue

        had_suggestions = True
        best, score = gp_select_best(query, suggestions, threshold=threshold)
        best_sim_seen = max(best_sim_seen, score)

        if best is None:
            logging.debug(
                "gp: variant=%r best=%.1f < threshold=%.1f, next",
                variant_name, score, threshold,
            )
            continue

        addr = gp_suggestion_to_address_rf(best)
        if addr is None:
            logging.warning(
                "gp: best %r → no AddressRF", best.get("value"),
            )
            continue

        result.update(address_rf=addr, similarity=score, status="ok")
        gp_save_to_cache(
            query_hash=qh, raw_gp=raw_gp, cleaned_gp=query,
            dadata_json=response, resolved_rf=addr,
            similarity=score, db_config=db_config,
        )
        logging.info(
            "gp: resolved %r → %r (variant=%r, score=%.1f)",
            raw_gp[:60], best.get("value"), variant_name, score,
        )
        return result

    # --- 3. Ни один вариант не дал достаточно хорошего результата ---
    if had_suggestions:
        result["status"] = "low_similarity"
        result["similarity"] = best_sim_seen
        logging.warning(
            "gp: suggestions found, but best score=%.1f < threshold=%.1f",
            best_sim_seen, threshold,
        )
        gp_save_to_cache(
            query_hash=qh, raw_gp=raw_gp, cleaned_gp=last_cleaned,
            dadata_json=last_response, resolved_rf=None,
            similarity=best_sim_seen, db_config=db_config,
        )
    else:
        result["status"] = "no_suggestions"
        logging.warning(
            "gp: no suggestions for any variant of %r", raw_gp[:80],
        )
    return result


if __name__ == '__main__':
    _main()
