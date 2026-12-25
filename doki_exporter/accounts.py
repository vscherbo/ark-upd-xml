#!/usr/bin/env python
"""Известные юрлица аккаунта: тег → abonentId / ИНН / название.

Теги стабильны, значения проверены вручную.
"""
from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class Account:
    """Модель аккаунта юридического лица."""

    tag: str
    ru_tag: str
    abonent_id: str
    inn: str
    name: str


ACCOUNTS: dict[str, Account] = {
    "osz": Account(
        tag="osz",
        ru_tag="ОСЗ",
        abonent_id="7896aec5-c966-4a0d-8228-0f1cecb70cc1",
        inn="7802715214",
        name='ООО "ОВЕН СЕВЕРО-ЗАПАД"',
    ),
    "arcom": Account(
        tag="arcom",
        ru_tag="АРКОМ",
        abonent_id="33f1db6c-1186-4d84-8132-bf608a5b47c4",
        inn="7802731174",
        name='ООО "АРКОМ"',
    ),
    "tdes": Account(
        tag="tdes",
        ru_tag="ТДЭС",
        abonent_id="017cd60b-3e20-429a-897c-15f099aa9d32",
        inn="7805820425",
        name='ООО "ТД ЭНЕРГОСЕРВИС"',
    ),
    "kipspb": Account(
        tag="kipspb",
        ru_tag="КИПСПБ",
        abonent_id="7cb91e36-b3f8-4e4b-9d42-a542562b9b65",
        inn="7805781663",
        name='ООО "КИП СПБ"',
    ),
    "ksz": Account(
        tag="ksz",
        ru_tag="КСЗ",
        abonent_id="34f48172-8081-403f-9838-72afd14321f3",
        inn="9810011906",
        name='ООО "КИП СЕВЕРО-ЗАПАД"',
    ),
}

# Словарь для быстрого поиска по ru_tag (O(1))
_RU_TAG_MAP: dict[str, Account] = {acc.ru_tag: acc for acc in ACCOUNTS.values()}


def get_account(identifier: str) -> Account:
    """Возвращает аккаунт по tag или ru_tag.

    :param identifier: tag или ru_tag аккаунта.
    :return: Объект Account.
    :raises KeyError: Если аккаунт не найден.
    """
    account = ACCOUNTS.get(identifier) or _RU_TAG_MAP.get(identifier)
    if not account:
        known = ", ".join(sorted(ACCOUNTS))
        raise KeyError(
            "Неизвестный тег аккаунта {!r}. Известные теги: {}".format(
                identifier, known
            )
        )
    return account


def find_by_inn(inn: str) -> Account | None:
    """Ищет аккаунт по ИНН.

    :param inn: ИНН юридического лица.
    :return: Объект Account или None, если не найден.
    """
    for account in ACCOUNTS.values():
        if account.inn == inn:
            return account
    return None


def as_company_dict(account: Account) -> dict[str, object]:
    """Совместимое представление для exporter.collect_suppliers и export_supplier.

    :param account: Объект Account.
    :return: Словарь с данными компании.
    """
    return {
        "id": account.abonent_id,
        "inn": account.inn,
        "shortName": account.name,
        "fullName": account.name,
        "name": account.name,
    }
