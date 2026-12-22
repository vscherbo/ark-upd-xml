#!/usr/bin/env python3
"""Загрузка одного XML-черновика УПД (синхронный API Астрал.Доки).

Команда:
    python -m doki_exporter upload-draft --tag tdes --file path/to/upd.xml

Токен берётся из DOKI_ACCESS_TOKEN. Если он не задан, но заданы
DOKI_EMAIL и DOKI_PASSWORD — выполняется POST /api/v2/auth/byLogin.

Про асинхронный API:
    Сейчас используется синхронный (устаревший) POST /api/v3/drafts.
    В дальнейшем сюда будет добавлен асинхронный режим (загрузка →
    processId → ожидание события newEvents → draftId). Интерфейс
    import_draft сохранит контракт {draftId, raw}, поэтому CLI и
    вызывающий код не изменятся.
"""

from __future__ import annotations

import argparse
import logging
import os
import sys
from pathlib import Path
from typing import Any

from .accounts import ACCOUNTS, as_company_dict, find_by_inn, get_account
from .api import DEFAULT_BASE_URL, DokiClient, DokiError

logger = logging.getLogger(__name__)


def _read_token() -> str:
    token = os.environ.get("DOKI_ACCESS_TOKEN", "").strip()
    if token.lower().startswith("bearer "):
        token = token[7:].strip()
    return token


def _resolve_account(tag: str | None, inn: str | None) -> dict[str, Any]:
    if tag:
        account = get_account(tag)
        if inn and inn != account.inn:
            raise DokiError(
                "ИНН %s не совпадает с ИНН тега %r (%s)."
                % (inn, tag, account.inn)
            )
        return as_company_dict(account)
    if inn:
        account = find_by_inn(inn)
        if account:
            return as_company_dict(account)
        raise DokiError(
            "ИНН %s не найден среди известных аккаунтов. "
            "Укажите --tag." % inn
        )
    raise DokiError("Укажите --tag или --inn.")


def _build_client() -> DokiClient:
    base_url = os.environ.get("DOKI_BASE_URL", DEFAULT_BASE_URL)
    token = _read_token()
    if token:
        return DokiClient(token, base_url)

    email = os.environ.get("DOKI_EMAIL", "").strip()
    password = os.environ.get("DOKI_PASSWORD", "").strip()
    logger.info(f"{email}/{password}")
    if email and password:
        logger.info(
            "DOKI_ACCESS_TOKEN не задан, авторизуюсь по email/password"
        )
        client = DokiClient("", base_url)
        client.authenticate(email, password)
        return client

    raise DokiError(
        "Не задан DOKI_ACCESS_TOKEN (и нет пары DOKI_EMAIL/DOKI_PASSWORD)."
    )


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m doki_exporter upload-draft",
        description="Загрузка одного XML-черновика УПД в Астрал.Доки.",
    )
    parser.add_argument(
        "--file", required=True, type=Path,
        help="Путь к XML-файлу черновика.",
    )
    parser.add_argument(
        "--tag", choices=sorted(ACCOUNTS.keys()), default=None,
        help="Тег аккаунта: %s." % ", ".join(sorted(ACCOUNTS)),
    )
    parser.add_argument(
        "--inn", default=None,
        help="ИНН аккаунта (альтернатива --tag).",
    )
    parser.add_argument(
        "--log-level", default=os.environ.get("DOKI_LOG_LEVEL", "INFO"),
        choices=("DEBUG", "INFO", "WARNING", "ERROR"),
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_arg_parser().parse_args(argv)
    logging.basicConfig(
        level=getattr(logging, args.log_level.upper(), logging.INFO),
        format="[%(asctime)s] %(levelname)s %(name)s: %(message)s",
    )

    if not args.file.is_file():
        logger.error("Файл не найден: %s", args.file)
        return 2

    try:
        account = _resolve_account(args.tag, args.inn)
        client = _build_client()
    except DokiError as exc:
        logger.error("%s", exc)
        return 2
    except KeyError as exc:
        logger.error("%s", exc)
        return 2

    abonent_id = str(account["id"])
    logger.info(
        "Загрузка черновика: file=%s tag=%s inn=%s abonentId=%s",
        args.file, args.tag or "—", account.get("inn"), abonent_id,
    )

    try:
        result = client.import_draft(args.file, abonent_id=abonent_id)
    except DokiError as exc:
        logger.error("Импорт не удался: %s", exc)
        return 1

    draft_id = result["draftId"]
    logger.info(
        "Черновик загружен: draftId=%s file=%s abonentId=%s",
        draft_id, args.file.name, abonent_id,
    )

    # TODO: реестр загрузок. Куда и в каком формате сохранять
    # (draftId, file, tag, abonentId, timestamp, статус) — уточняется
    # отдельной задачей. Заглушка оставлена намеренно.

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
