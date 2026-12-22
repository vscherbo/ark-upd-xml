#!/usr/bin/env python3
"""Пакетный (неинтерактивный) режим выгрузки документооборота Доки."""

from __future__ import annotations

import argparse
import logging
import os
import sys
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

from .accounts import ACCOUNTS, as_company_dict, find_by_inn, get_account
from .api import DEFAULT_BASE_URL, DokiClient, DokiError
from .exporter import api_period, collect_suppliers, export_supplier

logger = logging.getLogger(__name__)


def parse_date_arg(value: str) -> date:
    for fmt in ("%Y-%m-%d", "%d.%m.%Y"):
        try:
            return datetime.strptime(value, fmt).date()
        except ValueError:
            continue
    raise argparse.ArgumentTypeError(
        "Некорректная дата %r: используйте YYYY-MM-DD или DD.MM.YYYY" % value
    )


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m astral_doki.batch",
        description="Пакетная выгрузка документооборота Доки без диалога.",
    )
    parser.add_argument(
        "--tag",
        choices=sorted(ACCOUNTS.keys()),
        default=None,
        help="Тег аккаунта: %s. Альтернатива --inn." % ", ".join(sorted(ACCOUNTS)),
    )
    parser.add_argument(
        "--inn",
        default=None,
        help="ИНН нашего юрлица. Если задан --tag, необязателен (сверяется).",
    )
    parser.add_argument(
        "--date-from", type=parse_date_arg, default=None,
        help="Дата начала периода (по умолчанию: сегодня минус 4 дня).",
    )
    parser.add_argument(
        "--date-to", type=parse_date_arg, default=None,
        help="Дата окончания периода (по умолчанию: сегодня).",
    )
    parser.add_argument(
        "--direction", choices=("incoming", "outgoing"), default="outgoing",
        help="Направление: incoming — входящие, outgoing — исходящие (по умолчанию).",
    )
    parser.add_argument(
        "--output", default=None,
        help="Корневой каталог выгрузки (по умолчанию DOKI_OUTPUT_DIR или ./exports).",
    )
    parser.add_argument(
        "--list-accounts", action="store_true",
        help="Только показать доступные аккаунты (id, ИНН, название) и выйти.",
    )
    parser.add_argument(
        "--log-level", default=os.environ.get("DOKI_LOG_LEVEL", "INFO"),
        choices=("DEBUG", "INFO", "WARNING", "ERROR"),
        help="Уровень логирования (по умолчанию INFO).",
    )
    return parser


def configure_logging(level_name: str) -> None:
    logging.basicConfig(
        level=getattr(logging, level_name.upper(), logging.INFO),
        format="[%(asctime)s] %(levelname)s %(name)s: %(message)s",
    )


def read_token() -> str:
    token = os.environ.get("DOKI_ACCESS_TOKEN", "").strip()
    if token.lower().startswith("bearer "):
        token = token[7:].strip()
    return token


def find_account(companies: list[dict[str, Any]], inn: str) -> dict[str, Any]:
    for company in companies:
        if str(company.get("inn", "")) == inn:
            logger.info(
                "Аккаунт найден: id=%s inn=%s name=%s",
                company.get("id"), company.get("inn"), company.get("shortName"),
            )
            return company
    known = ", ".join(
        "%s=%s" % (c.get("inn"), c.get("shortName"))
        for c in companies if c.get("inn")
    )
    raise DokiError(
        "Аккаунт с ИНН %s не найден. Доступны: %s" % (inn, known or "—")
    )


def resolve_account(args, client) -> dict[str, object]:
    """Вернуть company-dict по --tag и/или --inn.

    Приоритет: --tag (берётся из констант, /abonents не вызывается).
    --inn вместе с --tag — только для сверки.
    Только --inn — старое поведение через /api/v1/abonents.
    """
    if args.tag:
        account = get_account(args.tag)
        if args.inn and args.inn != account.inn:
            raise DokiError(
                "ИНН %s не совпадает с ИНН тега %r (%s)."
                % (args.inn, args.tag, account.inn)
            )
        logger.debug(
            "resolve_account: tag=%s → abonentId=%s inn=%s name=%s",
            account.tag, account.abonent_id, account.inn, account.name,
        )
        return as_company_dict(account)

    if args.inn:
        account_by_inn = find_by_inn(args.inn)
        if account_by_inn:
            logger.debug(
                "resolve_account: inn=%s → известный тег %s, abonentId=%s",
                args.inn, account_by_inn.tag, account_by_inn.abonent_id,
            )
            return as_company_dict(account_by_inn)

        logger.debug(
            "resolve_account: inn=%s нет в константах, запрашиваю /api/v1/abonents",
            args.inn,
        )
        companies = client.all_abonents()
        for company in companies:
            if str(company.get("inn", "")) == args.inn:
                return company
        known = ", ".join(
            "%s=%s" % (c.get("inn"), c.get("shortName"))
            for c in companies if c.get("inn")
        )
        raise DokiError(
            "Аккаунт с ИНН %s не найден. Доступны: %s"
            % (args.inn, known or "—")
        )

    raise DokiError("Укажите --tag или --inn.")


def main(argv: list[str] | None = None) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(argv)

    configure_logging(args.log_level)

    token = read_token()
    if not token:
        logger.error("Переменная окружения DOKI_ACCESS_TOKEN не задана.")
        return 2

    client = DokiClient(token, os.environ.get("DOKI_BASE_URL", DEFAULT_BASE_URL))

    # list-accounts оставляем отдельно: ему действительно нужен весь список
    if args.list_accounts:
        try:
            companies = client.all_abonents()
        except DokiError as exc:
            logger.error("Не удалось получить список аккаунтов: %s", exc)
            return 1
        for company in companies:
            logger.info(
                "account id=%s inn=%s name=%s",
                company.get("id"), company.get("inn"), company.get("shortName"),
            )
        return 0

    # разрешение аккаунта
    try:
        account = resolve_account(args, client)
    except DokiError as exc:
        logger.error("%s", exc)
        return 1

    logger.debug("Использую abonentId=%s для запросов Packages", account.get("id"))

    today = date.today()
    date_to = args.date_to or today
    date_from = args.date_from or (date_to - timedelta(days=4))
    if date_from > date_to:
        logger.error(
            "Дата начала %s позже даты окончания %s",
            date_from.isoformat(), date_to.isoformat(),
        )
        return 2

    output = Path(args.output or os.environ.get("DOKI_OUTPUT_DIR", "exports"))
    api_from, api_to = api_period(date_from, date_to)

    logger.info(
        "Пакетный режим: direction=%s period=%s..%s output=%s",
        args.direction, date_from.isoformat(), date_to.isoformat(), output,
    )

    try:
        counterparties = collect_suppliers(
            client, account, api_from, api_to, direction=args.direction
        )
        if not counterparties:
            logger.warning(
                "За период %s..%s не найдено контрагентов (direction=%s)",
                date_from.isoformat(), date_to.isoformat(), args.direction,
            )
            return 0

        total_ok = 0
        total_errors = 0
        roots: list[Path] = []
        for index, counterparty in enumerate(counterparties, 1):
            logger.info(
                "Выгрузка %d/%d: %s (ИНН %s)",
                index, len(counterparties),
                counterparty.get("name"), counterparty.get("inn") or "—",
            )
            ok, errors, root = export_supplier(
                client, account, counterparty, output,
                (date_from, date_to), direction=args.direction,
            )
            total_ok += ok
            total_errors += errors
            roots.append(root)

        logger.info(
            "Готово. Полностью сохранено: %d; неполных: %d",
            total_ok, total_errors,
        )
        for root in roots:
            logger.info("Каталог выгрузки: %s", root.resolve())
        return 0 if total_errors == 0 else 1
    except DokiError as exc:
        logger.error("Ошибка Доки: %s", exc)
        return 1
    except KeyboardInterrupt:
        logger.warning("Операция прервана пользователем")
        return 130
