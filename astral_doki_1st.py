#!/usr/bin/env python
"""Модуль для работы с API Астрал.Доки.

Реализованы:
- авторизация по email/паролю (POST /api/v2/auth/byLogin);
- обновление access-токена по refresh-токену (тот же метод);
- получение списка ИдЭДО контрагента (GET /async/v1/counterparties/{inn}/globalId)
  с ожиданием результата в ленте событий контрагентов
  (GET /async/v1/counterparties/newEvents);
- вспомогательный метод получения статуса процесса
  (GET /async/v1/processes/{processId}).
"""

from __future__ import annotations

import logging
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

import requests
from requests.exceptions import RequestException

logger = logging.getLogger(__name__)


# --------------------------------------------------------------------------- #
# Исключения
# --------------------------------------------------------------------------- #

class AstralDocsError(Exception):
    """Базовое исключение модуля."""


class AstralAuthError(AstralDocsError):
    """Ошибка аутентификации/авторизации."""


class AstralApiError(AstralDocsError):
    """Ошибка HTTP-ответа API."""

    def __init__(self, status_code: int, message: str, response_body: Any = None) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.response_body = response_body


class AstralProcessError(AstralDocsError):
    """Асинхронный процесс завершился с ошибкой или не дождались события."""


# --------------------------------------------------------------------------- #
# Клиент
# --------------------------------------------------------------------------- #

class AstralDocsClient:
    """Клиент API Астрал.Доки."""

    DEFAULT_BASE_URL = "https://api.doc.astral.ru"
    DEFAULT_TIMEOUT = 30
    DEFAULT_TOKEN_REFRESH_MARGIN = 60          # секунд
    DEFAULT_EVENT_WAIT_TIMEOUT = 300           # секунд
    DEFAULT_EVENT_POLL_INTERVAL = 5            # секунд

    LOGIN_PATH = "/api/v2/auth/byLogin"
    COUNTERPARTY_GLOBAL_ID_PATH = "/async/v1/counterparties/{inn}/globalId"
    COUNTERPARTY_EVENTS_PATH = "/async/v1/counterparties/newEvents"
    PROCESS_STATUS_PATH = "/async/v1/processes/{process_id}"

    def __init__(
        self,
        email: str,
        password: str,
        abonent_id: str,
        base_url: str = DEFAULT_BASE_URL,
        timeout: int = DEFAULT_TIMEOUT,
        token_refresh_margin: int = DEFAULT_TOKEN_REFRESH_MARGIN,
    ) -> None:
        """
        :param email: e-mail пользователя в системе Доки.
        :param password: пароль пользователя.
        :param abonent_id: внутренний идентификатор абонента (UUID без префикса).
        :param base_url: базовый URL API.
        :param timeout: таймаут HTTP-запросов, сек.
        :param token_refresh_margin: за сколько секунд до истечения access-токена
            пытаться его обновить.
        """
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
        """Скрыть секреты перед логированием."""
        if not headers:
            return {}
        masked = dict(headers)
        if "Authorization" in masked:
            masked["Authorization"] = "Bearer ***"
        return masked

    @staticmethod
    def _sanitize_json(payload: Any) -> Any:
        """Скрыть пароль/refresh-токен перед логированием."""
        if isinstance(payload, dict):
            sanitized = dict(payload)
            for secret_key in ("password", "refreshToken"):
                if secret_key in sanitized:
                    sanitized[secret_key] = "***"
            return sanitized
        return payload

    @staticmethod
    def _parse_datetime(value: Optional[str]) -> Optional[datetime]:
        """Разобрать ISO 8601 дату, вернуть aware datetime."""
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
        files: Optional[Dict[str, Any]] = None,
        with_auth: bool = True,
        with_abonent: bool = True,
        stream: bool = False,
    ) -> requests.Response:
        """Выполнить HTTP-запрос с логированием и обработкой сетевых ошибок."""
        url = self.base_url + path
        headers: Dict[str, str] = {"Accept": "application/json"}

        if with_auth:
            self._ensure_valid_token()
            if self.access_token:
                headers["Authorization"] = "Bearer " + self.access_token

        if with_abonent:
            headers["abonentId"] = self.abonent_id

        if json_body is not None and files is None:
            headers["Content-Type"] = "application/json"

        logger.debug(
            "HTTP-запрос: %s %s params=%s headers=%s json=%s",
            method,
            url,
            params,
            self._mask_headers(headers),
            self._sanitize_json(json_body),
        )

        try:
            response = self._session.request(
                method=method,
                url=url,
                headers=headers,
                params=params,
                json=json_body,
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
        """Логировать статус и тело ответа (с обрезкой)."""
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
        """Преобразовать HTTP-ошибку в доменное исключение."""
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
        """Убедиться, что access-токен есть и не истёк (с запасом)."""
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
        """Авторизоваться по email/паролю и сохранить токены."""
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
        """Обновить access-токен, отправив refreshToken в теле метода byLogin."""
        if not self.refresh_token:
            logger.warning("refresh_token отсутствует, выполняем полную авторизацию")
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
                "Ответ авторизации не является JSON: %s" % response.text[:200],
                response.text,
            ) from exc

    def _store_tokens(self, payload: Any) -> None:
        """Разобрать AuthTokenInfo и сохранить токены."""
        if not isinstance(payload, dict):
            raise AstralAuthError("Неожиданный ответ авторизации: %r" % (payload,))

        access = payload.get("accessToken")
        refresh = payload.get("refreshToken")
        valid_before = payload.get("validBefore")

        if not access:
            raise AstralAuthError("В ответе отсутствует accessToken: %r" % (payload,))

        self.access_token = access
        if refresh:
            self.refresh_token = refresh
        self.access_token_valid_before = self._parse_datetime(valid_before)

        logger.info(
            "Токены получены, access_token действует до %s",
            self.access_token_valid_before,
        )

    # ------------------------------------------------------------------ #
    # Контрагенты: получение ИдЭДО
    # ------------------------------------------------------------------ #

    def get_counterparty_global_ids(
        self,
        inn: str,
        kpp: Optional[str] = None,
        *,
        wait_timeout: int = DEFAULT_EVENT_WAIT_TIMEOUT,
        poll_interval: int = DEFAULT_EVENT_POLL_INTERVAL,
        date_from: Optional[datetime] = None,
    ) -> List[str]:
        """Получить список ИдЭДО контрагента по ИНН/КПП.

        Метод GET /async/v1/counterparties/{inn}/globalId в документации
        противоречив: путь /async/, но в разделе ответов указан 200 с телом
        StringResultList. Поэтому здесь сначала пробуем разобрать ответ как
        синхронный; если получили processId — ждём событие в ленте
        контрагентов и извлекаем ИдЭДО из properties.

        :param inn: ИНН контрагента.
        :param kpp: КПП контрагента (обязателен для ЮЛ).
        :param wait_timeout: сколько секунд ждать событие в ленте.
        :param poll_interval: интервал опроса ленты, сек.
        :param date_from: с какой даты читать события. По умолчанию — час назад.
        :return: список строковых ИдЭДО.
        """
        if date_from is None:
            date_from = datetime.now(tz=timezone.utc) - timedelta(hours=1)

        params: Dict[str, Any] = {}
        if kpp:
            params["kpp"] = kpp

        path = self.COUNTERPARTY_GLOBAL_ID_PATH.format(inn=inn)
        response = self._request("GET", path, params=params)
        self._raise_for_status(response)

        # Подробный лог фактического ответа — чтобы уточнить реальный контракт.
        raw_text = response.text
        logger.debug("globalId: сырой ответ (len=%s): %s", len(raw_text), raw_text)

        try:
            body: Any = response.json()
        except ValueError as exc:
            raise AstralApiError(
                response.status_code,
                "Ответ globalId не является JSON: %s" % raw_text[:200],
                raw_text,
            ) from exc

        logger.debug("globalId: разобранный JSON: %r", body)

        # Вариант A: синхронный ответ {"count": N, "data": [...]}
        if isinstance(body, dict) and "data" in body and "count" in body:
            data = body.get("data") or []
            logger.info("globalId: синхронный ответ, ИдЭДО=%s", data)
            return [str(item) for item in data]

        # Вариант B: асинхронный ответ — processId
        process_id = self._extract_process_id(body)
        if not process_id:
            raise AstralApiError(
                response.status_code,
                "Не удалось распознать ответ globalId: %r" % (body,),
                body,
            )

        logger.info("globalId: запущен процесс processId=%s", process_id)
        event = self._wait_for_counterparty_event(
            process_id=process_id,
            date_from=date_from,
            wait_timeout=wait_timeout,
            poll_interval=poll_interval,
        )
        return self._extract_global_ids_from_event(event)

    @staticmethod
    def _extract_process_id(body: Any) -> Optional[str]:
        """Извлечь processId из ответа async-метода."""
        if isinstance(body, str) and body:
            return body
        if isinstance(body, dict):
            for key in ("processId", "processID", "process_id"):
                value = body.get(key)
                if isinstance(value, str) and value:
                    return value
        return None

    def get_counterparties_events(
        self,
        *,
        date_from: datetime,
        date_to: Optional[datetime] = None,
        process_id: Optional[str] = None,
        entity_id: Optional[str] = None,
        event_type: Optional[str] = None,
        limit: int = 100,
        offset: int = 0,
    ) -> List[Dict[str, Any]]:
        """Прочитать ленту событий контрагентов."""
        params: Dict[str, Any] = {
            "dateFrom": date_from.isoformat(),
            "limit": limit,
            "offset": offset,
        }
        if date_to is not None:
            params["dateTo"] = date_to.isoformat()
        if process_id:
            params["processId"] = process_id
        if entity_id:
            params["entityId"] = entity_id
        if event_type:
            params["eventType"] = event_type

        response = self._request(
            "GET",
            self.COUNTERPARTY_EVENTS_PATH,
            params=params,
        )
        self._raise_for_status(response)

        try:
            body: Any = response.json()
        except ValueError as exc:
            raise AstralApiError(
                response.status_code,
                "Ответ ленты контрагентов не JSON: %s" % response.text[:200],
                response.text,
            ) from exc

        if not isinstance(body, dict):
            logger.warning("Неожиданный формат ленты: %r", body)
            return []

        events = body.get("events") or []
        return list(events)

    def _wait_for_counterparty_event(
        self,
        process_id: str,
        date_from: datetime,
        wait_timeout: int,
        poll_interval: int,
    ) -> Dict[str, Any]:
        """Дождаться события в ленте контрагентов по processId."""
        deadline = time.monotonic() + wait_timeout
        attempt = 0

        while time.monotonic() < deadline:
            attempt += 1
            events = self.get_counterparties_events(
                date_from=date_from,
                process_id=process_id,
            )
            logger.debug(
                "Лента контрагентов (попытка %s): получено событий %s",
                attempt,
                len(events),
            )

            if events:
                # Берём событие с максимальной eventDate
                event = max(
                    events,
                    key=lambda item: item.get("eventDate") or "",
                )
                logger.info(
                    "Найдено событие по processId=%s: eventType=%s entityId=%s",
                    process_id,
                    event.get("eventType"),
                    event.get("entityId"),
                )
                return event

            time.sleep(poll_interval)

        raise AstralProcessError(
            "Не дождались события по processId=%s за %s сек." % (process_id, wait_timeout)
        )

    @staticmethod
    def _extract_global_ids_from_event(event: Dict[str, Any]) -> List[str]:
        """Достать ИдЭДО из properties события.

        Точная схема properties для события по globalId в документации не
        приведена, поэтому перебираем типовые ключи. При необходимости
        скорректировать — смотрите debug-логи выше.
        """
        properties = event.get("properties") or {}
        if not isinstance(properties, dict):
            logger.warning("properties события не dict: %r", properties)
            return []

        for key in ("globalIds", "globalId", "data", "result", "value", "ids"):
            value = properties.get(key)
            if isinstance(value, list):
                return [str(item) for item in value]
            if isinstance(value, str) and value:
                return [value]

        # Возможно, вложено в под-объект result/data
        for nested_key in ("result", "data"):
            nested = properties.get(nested_key)
            if isinstance(nested, dict):
                for key in ("globalIds", "globalId", "data", "ids"):
                    value = nested.get(key)
                    if isinstance(value, list):
                        return [str(item) for item in value]
                    if isinstance(value, str) and value:
                        return [value]

        logger.warning(
            "Не удалось извлечь ИдЭДО из события: eventType=%s properties=%r",
            event.get("eventType"),
            properties,
        )
        return []

    # ------------------------------------------------------------------ #
    # Статус процесса
    # ------------------------------------------------------------------ #

    def get_process_status(self, process_id: str) -> Dict[str, Any]:
        """Получить статус асинхронного процесса."""
        path = self.PROCESS_STATUS_PATH.format(process_id=process_id)
        response = self._request("GET", path)
        self._raise_for_status(response)

        try:
            body: Any = response.json()
        except ValueError as exc:
            raise AstralApiError(
                response.status_code,
                "Ответ статуса процесса не JSON: %s" % response.text[:200],
                response.text,
            ) from exc

        if not isinstance(body, dict):
            raise AstralApiError(
                response.status_code,
                "Неожиданный формат статуса процесса: %r" % (body,),
                body,
            )
        return body


# --------------------------------------------------------------------------- #
# Пример использования (не выполняется при импорте)
# --------------------------------------------------------------------------- #
LOG_FORMAT = '[%(filename)-22s:%(lineno)4s - %(funcName)-20s()] \
            %(levelname)-7s | %(asctime)-15s | %(message)s'

if __name__ == "__main__":
    logging.basicConfig(
        level=logging.DEBUG,
        format=LOG_FORMAT,
        # format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )

    client = AstralDocsClient(
        email="buh@kipspb.ru",
        password="Kip3273240!",
        abonent_id="2AE7CB91E36-B3F8-4E4B-9D42-A542562B9B65",
    )

    try:
        ids = client.get_counterparty_global_ids(
            inn="7707083893",
            kpp="773601001",
        )
        logger.info("Получены ИдЭДО: %s", ids)
    except AstralDocsError as exc:
        logger.exception("Ошибка при получении ИдЭДО: %s", exc)
