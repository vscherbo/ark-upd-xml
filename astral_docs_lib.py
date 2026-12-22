#!/usr/bin/env python
"""Общая библиотека для работы с API Астрал.Доки."""

from __future__ import annotations

import logging
import os
import sys
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Optional

import requests
from dotenv import load_dotenv
from requests.exceptions import RequestException

logger = logging.getLogger(__name__)

LOG_FORMAT = (
    "[%(filename)-22s:%(lineno)4s - %(funcName)-20s()] "
    "%(levelname)-7s | %(asctime)-15s | %(message)s"
)

# --------------------------------------------------------------------------- #
# Исключения
# --------------------------------------------------------------------------- #


class AstralDocsError(Exception):
    """Базовое исключение модуля."""


class AstralAuthError(AstralDocsError):
    """Ошибка аутентификации/авторизации."""


class AstralApiError(AstralDocsError):
    """Ошибка HTTP-ответа API."""

    def __init__(
        self,
        status_code: int,
        message: str,
        response_body: Any = None,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.response_body = response_body


class AstralValidationError(AstralDocsError):
    """Ошибка валидации входных аргументов."""


class AstralDraftError(AstralDocsError):
    """Ошибка бизнес-логики черновика."""


# --------------------------------------------------------------------------- #
# Клиент
# --------------------------------------------------------------------------- #

class AstralDocsClient:
    """Базовый клиент API Астрал.Доки."""

    DEFAULT_BASE_URL = "https://api.doc.astral.ru"
    DEFAULT_TIMEOUT = 30
    DEFAULT_TOKEN_REFRESH_MARGIN = 60

    LOGIN_PATH = "/api/v2/auth/byLogin"

    def __init__(
        self,
        email: str,
        password: str,
        abonent_id: str,
        base_url: str = DEFAULT_BASE_URL,
        timeout: int = DEFAULT_TIMEOUT,
        token_refresh_margin: int = DEFAULT_TOKEN_REFRESH_MARGIN,
    ) -> None:
        self.email = email
        self.password = password
        self.abonent_id = abonent_id
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout
        self.token_refresh_margin = token_refresh_margin

        self.access_token: Optional[str] = None
        self.refresh_token: Optional[str] = None
        self.access_token_valid_before: Optional[datetime] = None

        self._session = requests.Session()

    # ------------------------------------------------------------------ #
    # Вспомогательное
    # ------------------------------------------------------------------ #

    @staticmethod
    def _mask_headers(headers: Optional[Dict[str, str]]) -> Dict[str, str]:
        if not headers:
            return {}
        masked = dict(headers)
        if "Authorization" in masked:
            masked["Authorization"] = "Bearer ***"
        return masked

    @staticmethod
    def _sanitize_json(payload: Any) -> Any:
        if isinstance(payload, dict):
            sanitized = dict(payload)
            for secret_key in ("password", "refreshToken"):
                if secret_key in sanitized:
                    sanitized[secret_key] = "***"
            return sanitized
        return payload

    @staticmethod
    def _parse_datetime(value: Optional[str]) -> Optional[datetime]:
        if not value:
            return None
        try:
            normalized = value.replace("Z", "+00:00")
            return datetime.fromisoformat(normalized)
        except ValueError:
            logger.warning("Не удалось распарсить дату: %s", value)
            return None

    # ------------------------------------------------------------------ #
    # Низкоуровневые HTTP-обёртки
    # ------------------------------------------------------------------ #

    def _request(
        self,
        method: str,
        path: str,
        *,
        params: Optional[Dict[str, Any]] = None,
        json_body: Optional[Dict[str, Any]] = None,
        data: Optional[Dict[str, Any]] = None,
        files: Optional[Dict[str, Any]] = None,
        with_auth: bool = True,
        with_abonent: bool = True,
        stream: bool = False,
    ) -> requests.Response:
        url = self.base_url + path
        headers: Dict[str, str] = {"Accept": "application/json"}

        if with_auth:
            self._ensure_valid_token()
            if self.access_token:
                headers["Authorization"] = "Bearer " + self.access_token

        if with_abonent:
            headers["abonentId"] = self.abonent_id

        if json_body is not None and files is None and data is None:
            headers["Content-Type"] = "application/json"

        logger.debug(
            "HTTP-запрос: %s %s params=%s headers=%s json=%s data=%s files=%s",
            method,
            url,
            params,
            self._mask_headers(headers),
            self._sanitize_json(json_body),
            self._sanitize_json(data),
            list(files.keys()) if files else None,
        )

        try:
            response = self._session.request(
                method=method,
                url=url,
                headers=headers,
                params=params,
                json=json_body,
                data=data,
                files=files,
                timeout=self.timeout,
                stream=stream,
            )
        except RequestException as exc:
            logger.error("Сетевая ошибка при вызове %s %s: %s", method, url, exc)
            raise AstralApiError(0, "Сетевая ошибка: %s" % exc) from exc

        self._log_response(response)
        return response

    @staticmethod
    def _log_response(response: requests.Response) -> None:
        try:
            body = response.text
        except Exception:  # noqa: BLE001
            body = "<не удалось прочитать тело ответа>"

        truncated = body if len(body) <= 4000 else body[:4000] + "...<обрезано>"
        logger.debug(
            "HTTP-ответ: status=%s url=%s body=%s",
            response.status_code,
            response.url,
            truncated,
        )

    @staticmethod
    def _raise_for_status(response: requests.Response) -> None:
        if response.status_code < 400:
            return

        message = "HTTP %s" % response.status_code
        body: Any = None
        try:
            body = response.json()
        except ValueError:
            body = response.text

        if isinstance(body, dict):
            detail = (
                body.get("message")
                or body.get("error")
                or body.get("error_description")
            )
            if detail:
                message = "%s: %s" % (message, detail)

        logger.error("Ошибка API: status=%s body=%s", response.status_code, body)

        if response.status_code in (401, 403):
            raise AstralAuthError(message)
        raise AstralApiError(response.status_code, message, body)

    # ------------------------------------------------------------------ #
    # Авторизация и токены
    # ------------------------------------------------------------------ #

    def _ensure_valid_token(self) -> None:
        if not self.access_token:
            self.authenticate()
            return

        if self.access_token_valid_before is None:
            return

        tz = self.access_token_valid_before.tzinfo or timezone.utc
        now = datetime.now(tz=tz)
        if self.access_token_valid_before - now <= timedelta(
            seconds=self.token_refresh_margin
        ):
            logger.info(
                "Access-токен истекает в %s, обновляем заранее",
                self.access_token_valid_before,
            )
            self.refresh_access_token()

    def authenticate(self) -> None:
        logger.info("Авторизация по email=%s", self.email)
        payload = {"email": self.email, "password": self.password}
        response = self._request(
            "POST",
            self.LOGIN_PATH,
            json_body=payload,
            with_auth=False,
            with_abonent=False,
        )
        self._raise_for_status(response)
        self._store_tokens(self._safe_json(response))

    def refresh_access_token(self) -> None:
        if not self.refresh_token:
            logger.warning(
                "refresh_token отсутствует, выполняем полную авторизацию"
            )
            self.authenticate()
            return

        logger.info("Обновление access-токена по refresh_token")
        payload = {"refreshToken": self.refresh_token}
        response = self._request(
            "POST",
            self.LOGIN_PATH,
            json_body=payload,
            with_auth=False,
            with_abonent=False,
        )
        self._raise_for_status(response)
        self._store_tokens(self._safe_json(response))

    @staticmethod
    def _safe_json(response: requests.Response) -> Any:
        try:
            return response.json()
        except ValueError as exc:
            raise AstralApiError(
                response.status_code,
                "Ответ не является JSON: %s" % response.text[:200],
                response.text,
            ) from exc

    def _store_tokens(self, payload: Any) -> None:
        if not isinstance(payload, dict):
            raise AstralAuthError(
                "Неожиданный ответ авторизации: %r" % (payload,)
            )

        access = payload.get("accessToken")
        refresh = payload.get("refreshToken")
        valid_before = payload.get("validBefore")

        if not access:
            raise AstralAuthError(
                "В ответе отсутствует accessToken: %r" % (payload,)
            )

        self.access_token = access
        if refresh:
            self.refresh_token = refresh
        self.access_token_valid_before = self._parse_datetime(valid_before)

        logger.info(
            "Токены получены, access_token действует до %s",
            self.access_token_valid_before,
        )


# --------------------------------------------------------------------------- #
# Настройки и логирование
# --------------------------------------------------------------------------- #

# Консервативные теги абонентов, зашитые в код.
ABONENT_TAGS: Dict[str, str] = {
    "kipspb": "2AE7CB91E36-B3F8-4E4B-9D42-A542562B9B65",
    "ksz": "2AE34F48172-8081-403F-9838-72AFD14321F3",
    "tdes": "2AE017CD60B-3E20-429A-897C-15F099AA9D32",
    "osz": "2AE7896AEC5-C966-4A0D-8228-0F1CECB70CC1",
}


def resolve_abonent_id(tag: str) -> str:
    """Преобразовать тег абонента в его UUID.

    :param tag: Тег из ABONENT_TAGS.
    :raises AstralValidationError: Если тег неизвестен.
    """
    abonent_id = ABONENT_TAGS.get(tag)
    if not abonent_id:
        known = ", ".join(sorted(ABONENT_TAGS))
        raise AstralValidationError(
            "Неизвестный тег абонента %r. Допустимые теги: %s" % (tag, known)
        )
    return abonent_id


def load_settings(abonent_tag: str) -> Dict[str, str]:
    """Загрузить настройки из .env и переменных окружения.

    :param abonent_tag: Обязательный тег абонента (например, kipspb).
    """
    load_dotenv()

    email = os.getenv("ASTRAL_EMAIL")
    password = os.getenv("ASTRAL_PASSWORD")
    base_url = os.getenv("ASTRAL_BASE_URL", AstralDocsClient.DEFAULT_BASE_URL)

    missing = [
        name
        for name, value in (
            ("ASTRAL_EMAIL", email),
            ("ASTRAL_PASSWORD", password),
        )
        if not value
    ]
    if missing:
        raise AstralValidationError(
            "Не заданы обязательные переменные окружения: %s. "
            "Проверьте файл .env." % ", ".join(missing)
        )

    abonent_id = resolve_abonent_id(abonent_tag)

    return {
        "email": email,
        "password": password,
        "abonent_id": abonent_id,
        "base_url": base_url,
    }


def configure_logging(level_name: str, log_file: Optional[str] = None) -> None:
    """Настроить логирование: в файл, если указан, иначе в stdout."""
    level = getattr(logging, level_name)

    if log_file:
        handler: logging.Handler = logging.FileHandler(
            log_file, mode="a", encoding="utf-8"
        )
    else:
        handler = logging.StreamHandler(sys.stdout)

    handler.setLevel(level)
    handler.setFormatter(logging.Formatter(LOG_FORMAT))

    root = logging.getLogger()
    for existing in list(root.handlers):
        root.removeHandler(existing)

    root.addHandler(handler)
    root.setLevel(level)
