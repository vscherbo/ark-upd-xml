#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
compare_bill_impls.py

Инструмент для сравнения результатов двух реализаций DataExtractor
на списке счетов. Работает через снапшоты BillData в JSON.

Сценарий использования:

    1. Убедиться, что в рабочей копии — СТАРАЯ реализация data_extractor.py
       (git checkout <old-commit> -- data_extractor.py, git stash pop, ...)

    2. Снять снапшоты старой реализации:
       python compare_bill_impls.py dump \
              --bills 55280001,55280002,55280003 \
              --out snapshots/old

    3. Переключиться на НОВУЮ реализацию

    4. Снять снапшоты новой реализации:
       python compare_bill_impls.py dump \
              --bills 55280001,55280002,55280003 \
              --out snapshots/new

    5. Сравнить:
       python compare_bill_impls.py compare \
              --old snapshots/old --new snapshots/new

    Список счетов можно также передать из файла (один номер в строке,
    '#' — комментарии):
       --bills @bills.txt
"""
import argparse
import json
import logging
import re
import sys
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

logger = logging.getLogger('compare_bill_impls')


# ---------------------------------------------------------------------------
# Сериализация BillData → JSON
# ---------------------------------------------------------------------------
def _jsonable(value: Any) -> Any:
    """Рекурсивно превращает объект в JSON-совместимый вид."""
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    if isinstance(value, Decimal):
        return float(value)
    if isinstance(value, (date, datetime)):
        return value.isoformat()
    if hasattr(value, '__dataclass_fields__'):
        return {
            f: _jsonable(getattr(value, f))
            for f in value.__dataclass_fields__
        }
    if isinstance(value, (list, tuple)):
        return [_jsonable(x) for x in value]
    if isinstance(value, dict):
        return {str(k): _jsonable(v) for k, v in value.items()}
    if hasattr(value, '__dict__'):
        return {
            k: _jsonable(v)
            for k, v in value.__dict__.items()
            if not k.startswith('_')
        }
    return str(value)


# ---------------------------------------------------------------------------
# Разбор аргумента --bills
# ---------------------------------------------------------------------------
def parse_bills_arg(s: str) -> List[int]:
    """Парсит 'a,b,c' либо '@file.txt' (один номер в строке, '#' — комментарий)."""
    s = s.strip()
    if s.startswith('@'):
        path = Path(s[1:])
        nums = []
        for line in path.read_text(encoding='utf-8').splitlines():
            line = line.strip()
            if not line or line.startswith('#'):
                continue
            nums.append(int(line))
        return nums
    return [int(x.strip()) for x in s.split(',') if x.strip()]


def _norm_missing(v):
    """
    None, '', '-', пробелы → None. Иначе — stripped строка.
    Нужна, чтобы отличать «значение отсутствует» от «значение есть».
    """
    if v is None:
        return None
    s = str(v).strip()
    if not s or s == '-':
        return None
    return s


def _tokens(s):
    """
    Множество токенов (lowercase alphanumeric) для сравнения name.
    'IP55' → {'ip55'}, 'DAC133004044' → {'dac133004044'},
    '30×44×82' → {'30', '44', '82'}, 'вшг: 30×44×82' → {'вшг','30','44','82'}.
    """
    if not s:
        return set()
    return set(re.findall(r'\w+', s.lower()))


def _kiz_counts_by_ks(items: List[dict]) -> Dict[Any, Tuple[int, float]]:
    """
    Агрегаты по ks: (кол-во КИЗ, сумма quantity).
    Для проверки «на каждый ли экземпляр есть КИЗ».
    """
    agg: Dict[Any, Tuple[int, float]] = {}
    for it in items:
        ks = it.get('ks')
        kiz_n = len(it.get('kiz_list') or [])
        qty = float(it.get('quantity') or 0)
        k, q = agg.get(ks, (0, 0.0))
        agg[ks] = (k + kiz_n, q + qty)
    return agg


def _kiz_vs_qty_ok(kiz_n: int, qty: float) -> Optional[bool]:
    """
    True  — КИЗ есть, их кол-во точно равно qty;
    False — КИЗ есть, кол-во не совпадает с qty;
    None  — КИЗ нет (товар не маркируется — нормально).

    Количества — только целые (дробных не бывает), поэтому сравнение
    точное. Если qty не целое — это тоже False (аномалия данных).
    """
    if kiz_n == 0:
        return None
    if not float(qty).is_integer():
        return False
    return kiz_n == int(qty)


def check_kiz_vs_qty(
    old_items: List[dict], new_items: List[dict], bill_no: Any = None
) -> List[str]:
    """
    Независимая проверка «кол-во КИЗ == кол-во товара по ks» для каждой
    версии отдельно. Возвращает список ошибок.

    ЛЮБОЕ несовпадение КИЗ/qty — error, независимо от того, в old оно,
    в new, или в обеих версиях. Это не регрессия переделки, а ошибка в
    данных/другом коде; в сообщении помечаем, где именно.
    """
    errors: List[str] = []
    prefix = f'bill={bill_no} ' if bill_no is not None else ''

    old_agg = _kiz_counts_by_ks(old_items)
    new_agg = _kiz_counts_by_ks(new_items)

    for ks in sorted(
        set(old_agg) | set(new_agg),
        key=lambda x: str(x) if x is not None else '',
    ):
        o_kiz_n, o_qty = old_agg.get(ks, (0, 0.0))
        n_kiz_n, n_qty = new_agg.get(ks, (0, 0.0))

        o_ok = _kiz_vs_qty_ok(o_kiz_n, o_qty)
        n_ok = _kiz_vs_qty_ok(n_kiz_n, n_qty)

        # обе версии корректны (или КИЗ нет в обеих) — OK
        if o_ok in (None, True) and n_ok in (None, True):
            continue

        # --- классификация: где именно несовпадение ---
        if o_ok is False and n_ok is False:
            errors.append(
                f'{prefix}ks={ks}: КИЗ/qty не совпадает в ОБЕИХ версиях '
                f'(old: kiz={o_kiz_n}, qty={o_qty}; '
                f'new: kiz={n_kiz_n}, qty={n_qty})'
            )
        elif o_ok is False:
            errors.append(
                f'{prefix}ks={ks}: КИЗ/qty не совпадает в old '
                f'(kiz={o_kiz_n}, qty={o_qty}; '
                f'new корректно: kiz={n_kiz_n}, qty={n_qty})'
            )
        elif n_ok is False:
            errors.append(
                f'{prefix}ks={ks}: КИЗ/qty не совпадает в new '
                f'(kiz={n_kiz_n}, qty={n_qty}; '
                f'old корректно: kiz={o_kiz_n}, qty={o_qty})'
            )
        else:
            # запасная ветка: сюда попасть не должны
            errors.append(
                f'{prefix}ks={ks}: неклассифицированная комбинация КИЗ/qty '
                f'(old: kiz={o_kiz_n}, qty={o_qty}, ok={o_ok}; '
                f'new: kiz={n_kiz_n}, qty={n_qty}, ok={n_ok})'
            )

    return errors


def _group_by_ks(items):
    """Группировка по ks — стабильному ключу позиции."""
    groups = {}
    for it in items:
        ks = it.get('ks')
        groups.setdefault(ks, []).append(it)
    return groups

# ---------------------------------------------------------------------------
# Сравнение items
# ---------------------------------------------------------------------------


def _group_items(items: List[dict]) -> Dict[Tuple, List[dict]]:
    """
    Группировка по (ks, dt_num) — естественный ключ строки УПД
    (товар + ГТД). row_num не используем: он может отличаться между
    реализациями.
    """
    groups: Dict[Tuple, List[dict]] = {}
    for it in items:
        key = (it.get('ks'), it.get('dt_num'))
        groups.setdefault(key, []).append(it)
    return groups


def compare_items(old_items: List[dict], new_items: List[dict], bill_no=None) -> dict:
    """
    Сравнение двух списков сериализованных BillItem.

    Группируем по ks (стабильный идентификатор позиции). Внутри группы
    агрегируем количество и сумму с НДС, а также составы КИЗ и dt_num.
    Атрибуты name/okei/oksm/country/dt_num сравниваем с учётом
    семантики «улучшение, не ошибка» (см. ниже).

    Классы расхождений:
      errors        — регрессия, требуют разбора.
                      (потеря суммы/кол-ва/атрибута, dt_num потерян,
                       name изменился не только расширением)
      warnings      — потенциально ожидаемые (КИЗ, разбиение по ГТД,
                      ks только в new).
      improvements  — new лучше old: name расширено, null/'-' заполнено
                      реальным значением. Не ошибка, только для лога.
    """
    report = {
        'old_count': len(old_items),
        'new_count': len(new_items),
        'old_sum_nds': 0.0,
        'new_sum_nds': 0.0,
        'errors': [],
        'warnings': [],
        'improvements': [],
        'matched_keys': 0,
    }

    report['old_sum_nds'] = round(
        sum(float(it.get('total_with_vat') or 0) for it in old_items), 2
    )
    report['new_sum_nds'] = round(
        sum(float(it.get('total_with_vat') or 0) for it in new_items), 2
    )
    if abs(report['old_sum_nds'] - report['new_sum_nds']) > 0.01:
        report['errors'].append(
            f'bill={bill_no} ИТОГО с НДС: old={report["old_sum_nds"]:.2f}, '
            f'new={report["new_sum_nds"]:.2f}, '
            f'diff={report["new_sum_nds"] - report["old_sum_nds"]:+.2f}'
        )

    if len(old_items) != len(new_items):
        report['warnings'].append(
            f'bill={bill_no} Кол-во строк отличается: old={len(old_items)}, '
            f'new={len(new_items)} (ожидаемо при разбиении по ГТД)'
        )

    old_by_ks = _group_by_ks(old_items)
    new_by_ks = _group_by_ks(new_items)
    all_ks = sorted(
        set(old_by_ks) | set(new_by_ks),
        key=lambda x: str(x) if x is not None else '',
    )

    for ks in all_ks:
        o = old_by_ks.get(ks, [])
        n = new_by_ks.get(ks, [])

        if not o:
            report['warnings'].append(
                f'bill={bill_no} ks={ks}: ТОЛЬКО в new ({len(n)} строк, '
                f'сумма с НДС='
                f'{sum(float(x.get("total_with_vat") or 0) for x in n):.2f})'
            )
            continue

        if not n:
            report['errors'].append(
                f'bill={bill_no} ks={ks}: ТОЛЬКО в old ({len(o)} строк, '
                f'сумма с НДС='
                f'{sum(float(x.get("total_with_vat") or 0) for x in o):.2f}) '
                f'— позиция потеряна в new!'
            )
            continue

        # ---------- Агрегаты по группе ----------
        o_qty = sum(float(x.get('quantity') or 0) for x in o)
        n_qty = sum(float(x.get('quantity') or 0) for x in n)
        o_sum = sum(float(x.get('total_with_vat') or 0) for x in o)
        n_sum = sum(float(x.get('total_with_vat') or 0) for x in n)

        group_diffs: List[str] = []
        if abs(o_qty - n_qty) > 0.001:
            group_diffs.append(f'quantity: old={o_qty}, new={n_qty}')
        if abs(o_sum - n_sum) > 0.01:
            group_diffs.append(
                f'sum_nds: old={o_sum:.2f}, new={n_sum:.2f}'
            )

        o_first = o[0]
        n_first = n[0]

        # ---------- name: old_tokens ⊆ new_tokens = improvement ----------
        o_name = (o_first.get('name') or '').strip()
        n_name = (n_first.get('name') or '').strip()
        if o_name != n_name:
            o_toks = _tokens(o_name)
            n_toks = _tokens(n_name)
            if o_toks <= n_toks:
                if o_toks == n_toks:
                    # тот же состав токенов, другая пунктуация/порядок — OK
                    pass
                else:
                    report['improvements'].append(
                        f'ks={ks}: name расширено '
                        f'({o_name!r} → {n_name!r})'
                    )
            else:
                group_diffs.append(
                    f'name: old={o_name!r}, new={n_name!r}'
                )

        # ---------- oksm: множества значений по группе ks ----------
        o_oksm_set = {v for x in o if (v := x.get('oksm')) is not None}
        n_oksm_set = {v for x in n if (v := x.get('oksm')) is not None}
        o_lost = o_oksm_set - n_oksm_set
        n_added = n_oksm_set - o_oksm_set
        if o_lost:
            group_diffs.append(f'oksm: потеряно {sorted(o_lost)}')
        if n_added:
            report['improvements'].append(
                f'ks={ks}: oksm добавлено {sorted(n_added)}'
            )

        # ---------- country_origin: множества, case-insensitive ----------
        o_country_map = {}
        for x in o:
            v = _norm_missing(x.get('country_origin'))
            if v is not None:
                o_country_map[v.lower()] = v
        n_country_map = {}
        for x in n:
            v = _norm_missing(x.get('country_origin'))
            if v is not None:
                n_country_map[v.lower()] = v
        o_lost_c = set(o_country_map) - set(n_country_map)
        n_added_c = set(n_country_map) - set(o_country_map)
        if o_lost_c:
            group_diffs.append(
                f'country_origin: потеряно '
                f'{[o_country_map[k] for k in sorted(o_lost_c)]}'
            )
        if n_added_c:
            report['improvements'].append(
                f'ks={ks}: country_origin добавлено '
                f'{[n_country_map[k] for k in sorted(n_added_c)]}'
            )

        # ---------- okei_code: множества ----------
        o_okei_set = {
            v for x in o
            if (v := _norm_missing(x.get('okei_code'))) is not None
        }
        n_okei_set = {
            v for x in n
            if (v := _norm_missing(x.get('okei_code'))) is not None
        }
        o_lost_o = o_okei_set - n_okei_set
        n_added_o = n_okei_set - o_okei_set
        if o_lost_o:
            group_diffs.append(f'okei_code: потеряно {sorted(o_lost_o)}')
        if n_added_o:
            report['improvements'].append(
                f'ks={ks}: okei_code добавлено {sorted(n_added_o)}'
            )

        # ---------- dt_num: множества ----------
        # old: один/несколько dt_num. new: один/несколько (split по ГТД).
        # Правило: o_dts ⊆ n_dts = OK (new не потерял старые ГТД,
        # возможно добавил новые при разбиении).
        o_dts = {
            v for v in (_norm_missing(x.get('dt_num')) for x in o)
            if v is not None
        }
        n_dts = {
            v for v in (_norm_missing(x.get('dt_num')) for x in n)
            if v is not None
        }
        if not o_dts and n_dts:
            report['improvements'].append(
                f'ks={ks}: dt_num заполнено ({sorted(n_dts)})'
            )
        elif o_dts and not n_dts:
            group_diffs.append(
                f'dt_num: потеряно (было {sorted(o_dts)})'
            )
        elif o_dts and not (o_dts <= n_dts):
            group_diffs.append(
                f'dt_num: часть old отсутствует в new: '
                f'old={sorted(o_dts)}, new={sorted(n_dts)}'
            )

        if group_diffs:
            report['errors'].append(
                f'bill={bill_no} ks={ks}: ' + '; '.join(group_diffs)
            )
        else:
            report['matched_keys'] += 1

        # ---------- КИЗ: только состав, порядок неважен ----------
        o_kiz = sorted(
            {k for x in o for k in (x.get('kiz_list') or [])}
        )
        n_kiz = sorted(
            {k for x in n for k in (x.get('kiz_list') or [])}
        )
        if o_kiz != n_kiz:
            o_only = sorted(set(o_kiz) - set(n_kiz))
            n_only = sorted(set(n_kiz) - set(o_kiz))
            report['warnings'].append(
                f'bill={bill_no} ks={ks} КИЗ: old-only({len(o_only)})={o_only[:5]}, '
                f'new-only({len(n_only)})={n_only[:5]}'
            )

    # ------------------------------------------------------------------
    # Независимая проверка «КИЗ == кол-во» для old и new
    # ------------------------------------------------------------------
    kiz_qty_errors = check_kiz_vs_qty(
        old_items, new_items, bill_no=bill_no
    )
    report['errors'].extend(kiz_qty_errors)

    return report


# ---------------------------------------------------------------------------
# Сравнение BillData целиком
# ---------------------------------------------------------------------------
_HEADER_KEYS = (
    'bill_number', 'bill_date', 'upd_number', 'upd_date',
    'function', 'fact_housing_name', 'doc_name_operator',
    'seller', 'buyer', 'bank', 'tax',
    'signer', 'signers',
    'payment_docs', 'sopr_docs',
    'state_contract_number',
    'basis_doc_name', 'basis_doc_number', 'basis_doc_date',
    'operation_content', 'operation_type',
    'transfer_date', 'transfer_start_date', 'transfer_end_date',
    'dok_podtverzh_name', 'dok_podtverzh_number', 'dok_podtverzh_date',
)


def compare_bills(old_d: dict, new_d: dict, bill_no: Any = None) -> dict:
    """
    Сравнение двух сериализованных BillData.
    header_diffs — расхождения в шапке (ожидается 0 — шапка не менялась).
    items_report — детальный отчёт по позициям.
    """
    report = {'header_diffs': [], 'items_report': None}

    for key in _HEADER_KEYS:
        if old_d.get(key) != new_d.get(key):
            report['header_diffs'].append(
                f'{key}: old={old_d.get(key)!r}, new={new_d.get(key)!r}'
            )

    report['items_report'] = compare_items(
        old_d.get('items') or [],
        new_d.get('items') or [],
        bill_no=bill_no,
    )
    return report


# ---------------------------------------------------------------------------
# Subcommand: dump
# ---------------------------------------------------------------------------
def cmd_dump(args) -> int:
    try:
        from data_extractor import DataExtractor
    except ImportError as exc:
        logger.error('Не удалось импортировать DataExtractor: %s', exc)
        return 2

    out_dir = Path(args.out)
    out_dir.mkdir(parents=True, exist_ok=True)
    bill_list = parse_bills_arg(args.bills)

    extractor = DataExtractor(
        use_json=False,
        address_format=args.address_format,
        edo_prefix=args.edo_prefix,
    )

    ok, fail = 0, 0
    for bill_no in bill_list:
        try:
            bd = extractor.get_bill_data(bill_no)
            payload = _jsonable(bd)
            out_file = out_dir / f'{bill_no}.json'
            with open(out_file, 'w', encoding='utf-8') as f:
                json.dump(payload, f, ensure_ascii=False, indent=2)
            logger.info(
                'OK: bill=%s, items=%d, out=%s',
                bill_no, len(bd.items), out_file,
            )
            ok += 1
        except Exception as exc:
            fail += 1
            logger.exception('FAIL: bill=%s: %s', bill_no, exc)
            (out_dir / f'{bill_no}.error.txt').write_text(
                f'{type(exc).__name__}: {exc}\n', encoding='utf-8'
            )

    logger.info('Dump: OK=%d, FAIL=%d, out=%s', ok, fail, out_dir)
    return 0 if fail == 0 else 1


# ---------------------------------------------------------------------------
# Subcommand: compare
# ---------------------------------------------------------------------------
def cmd_compare(args) -> int:
    old_dir = Path(args.old)
    new_dir = Path(args.new)

    old_files = {p.stem: p for p in old_dir.glob('*.json')}
    new_files = {p.stem: p for p in new_dir.glob('*.json')}

    common = sorted(set(old_files) & set(new_files))
    only_old = sorted(set(old_files) - set(new_files))
    only_new = sorted(set(new_files) - set(old_files))

    logger.info(
        'Сравнение: old=%d, new=%d, common=%d, only_old=%d, only_new=%d',
        len(old_files), len(new_files),
        len(common), len(only_old), len(only_new),
    )
    if only_old:
        logger.warning(
            'Есть только в old (не снят new): %s', only_old
        )
    if only_new:
        logger.warning(
            'Есть только в new (не было в old): %s', only_new
        )

    bills_ok, bills_warn, bills_err = [], [], []
    all_reports: Dict[str, dict] = {}

    for bill_id in common:
        with open(old_files[bill_id], encoding='utf-8') as f:
            old_d = json.load(f)
        with open(new_files[bill_id], encoding='utf-8') as f:
            new_d = json.load(f)

        report = compare_bills(old_d, new_d, bill_no=bill_id)
        all_reports[bill_id] = report
        ir = report['items_report']

        has_errors = bool(report['header_diffs']) or bool(ir['errors'])
        has_warnings = bool(ir['warnings'])

        if has_errors:
            bills_err.append(bill_id)
        elif has_warnings:
            bills_warn.append(bill_id)
        else:
            bills_ok.append(bill_id)

        if has_errors or has_warnings:
            logger.warning(
                'bill=%s | items: old=%d new=%d | errors=%d warn=%d',
                bill_id, ir['old_count'], ir['new_count'],
                len(ir['errors']), len(ir['warnings']),
            )

        if has_errors or has_warnings or args.verbose:
            logger.info('─' * 70)
            logger.info(
                'bill=%s | items: old=%d new=%d | sum_nds: '
                'old=%.2f new=%.2f | matched_ks=%d | improvements=%d',
                bill_id, ir['old_count'], ir['new_count'],
                ir['old_sum_nds'], ir['new_sum_nds'],
                ir['matched_keys'], len(ir['improvements']),
            )
            for d in report['header_diffs']:
                logger.error('  HEADER: %s', d)
            for e in ir['errors']:
                logger.error('  ERROR:        %s', e)
            for w in ir['warnings']:
                logger.warning('  WARN:         %s', w)
            for imp in ir['improvements']:
                logger.info('  IMPROVEMENT:  %s', imp)

    logger.info('=' * 70)
    logger.info(
        'ИТОГО: проверено=%d, OK=%d, WARN=%d, ERROR=%d',
        len(common), len(bills_ok), len(bills_warn), len(bills_err),
    )
    if bills_err:
        logger.error('Счета с ОШИБКАМИ: %s', bills_err)
    if bills_warn:
        logger.warning('Счета с ПРЕДУПРЕЖДЕНИЯМИ: %s', bills_warn)

    if args.report_json:
        with open(args.report_json, 'w', encoding='utf-8') as f:
            json.dump({
                'summary': {
                    'total': len(common),
                    'ok': len(bills_ok),
                    'warn': len(bills_warn),
                    'error': len(bills_err),
                    'only_old': only_old,
                    'only_new': only_new,
                },
                'bills': all_reports,
            }, f, ensure_ascii=False, indent=2)
        logger.info('Полный отчёт сохранён: %s', args.report_json)

    return 0 if not bills_err else 1


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------
def _setup_logging(level: str) -> None:
    logging.basicConfig(
        level=getattr(logging, level.upper(), logging.INFO),
        format='%(asctime)s %(levelname)-7s %(message)s',
        stream=sys.stderr,
    )


def main() -> int:
    parser = argparse.ArgumentParser(
        description='Сравнение двух реализаций DataExtractor на списке счетов',
    )
    parser.add_argument(
        '--log-level', default='INFO',
        choices=['DEBUG', 'INFO', 'WARNING', 'ERROR'],
    )
    sub = parser.add_subparsers(dest='cmd', required=True)

    # --- dump ---
    p_dump = sub.add_parser(
        'dump', help='Снять снапшоты BillData в JSON-файлы',
    )
    p_dump.add_argument(
        '--bills', required=True,
        help="Список счетов: 'a,b,c' или '@file.txt'",
    )
    p_dump.add_argument(
        '--out', required=True, help='Каталог для снапшотов',
    )
    p_dump.add_argument(
        '--address-format', default='rf', choices=['rf', 'gar'],
    )
    p_dump.add_argument('--edo-prefix', default='2AE')

    # --- compare ---
    p_cmp = sub.add_parser(
        'compare', help='Сравнить два каталога снапшотов',
    )
    p_cmp.add_argument('--old', required=True, help='Каталог old-снапшотов')
    p_cmp.add_argument('--new', required=True, help='Каталог new-снапшотов')
    p_cmp.add_argument(
        '--verbose', action='store_true',
        help='Показывать также счета без расхождений',
    )
    p_cmp.add_argument(
        '--report-json',
        help='Путь к JSON-файлу с полным отчётом (опционально)',
    )

    args = parser.parse_args()
    _setup_logging(args.log_level)

    if args.cmd == 'dump':
        return cmd_dump(args)
    if args.cmd == 'compare':
        return cmd_compare(args)
    return 2


if __name__ == '__main__':
    sys.exit(main())
