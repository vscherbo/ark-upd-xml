"""HTTP client for the public Astral Doki integration API."""

from __future__ import annotations

import io
import json
import logging
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from dataclasses import dataclass
from typing import Any, Iterable

DEFAULT_BASE_URL = "https://api.1cdocs.ru"
# Исторически синхронный POST /api/v3/drafts отдавался на
# https://api.doc.astral.ru. Оставлено для справки — рабочий хост
# берём из doki_exporter, чтобы не плодить конфигураций.
# DOC_API_BASE_URL = "https://api.doc.astral.ru"

PAGE_SIZE = 100
RETRYABLE_CODES = {408, 429, 500, 502, 503, 504}


class DokiError(RuntimeError):
    """An API or network error safe to display to a console user."""


logger = logging.getLogger(__name__)


@dataclass
class Response:
    body: bytes
    headers: Any
    status: int


class DokiClient:
    def __init__(self, token: str, base_url: str = DEFAULT_BASE_URL, timeout: int = 120) -> None:
        self.base_url = base_url.rstrip("/")
        self.token = token.strip()
        self.timeout = timeout

    def request(
        self,
        path: str,
        *,
        abonent_id: str | None = None,
        query: dict[str, Any] | None = None,
        accept: str = "application/json",
        attempts: int = 5,
    ) -> Response:
        url = f"{self.base_url}{path}"
        if query:
            values = {key: value for key, value in query.items() if value is not None}
            url += "?" + urllib.parse.urlencode(values, doseq=True)
        headers = {"Authorization": f"Bearer {self.token}", "Accept": accept}
        if abonent_id:
            headers["abonentId"] = abonent_id
            logger.debug(
                "request: path=%s abonentId=%s (заголовок abonentId)",
                path, abonent_id,
            )
        else:
            logger.debug(
                "request: path=%s abonentId не задан — заголовок не отправляется",
                path,
            )
        request = urllib.request.Request(url, headers=headers, method="GET")

        for attempt in range(1, attempts + 1):
            try:
                with urllib.request.urlopen(request, timeout=self.timeout) as result:
                    return Response(result.read(), result.headers, result.status)
            except urllib.error.HTTPError as exc:
                body = exc.read().decode("utf-8", errors="replace")[:1000]
                if exc.code in RETRYABLE_CODES and attempt < attempts:
                    delay = min(2 ** (attempt - 1), 16)
                    retry_after = exc.headers.get("Retry-After")
                    if retry_after and retry_after.isdigit():
                        delay = min(max(delay, int(retry_after)), 60)
                    print(
                        f"      Сервер вернул HTTP {exc.code}; повтор "
                        f"{attempt + 1}/{attempts} через {delay} сек…",
                        file=sys.stderr,
                    )
                    time.sleep(delay)
                    continue
                hint = ""
                if exc.code == 401:
                    hint = " Проверьте токен: API ожидает Bearer access token."
                raise DokiError(f"HTTP {exc.code} для {path}: {body}{hint}") from exc
            except urllib.error.URLError as exc:
                if attempt < attempts:
                    delay = min(2 ** (attempt - 1), 16)
                    print(f"      Ошибка сети; повтор {attempt + 1}/{attempts} через {delay} сек…")
                    time.sleep(delay)
                    continue
                raise DokiError(f"Ошибка сети для {path}: {exc.reason}") from exc
        raise AssertionError("unreachable")

    # ------------------------------------------------------------------ #
    # Авторизация по email/password (для сценариев без долгоживущего токена)
    # ------------------------------------------------------------------ #

    def authenticate(self, email: str, password: str) -> None:
        """POST /api/v2/auth/byLogin — получить access_token по email/паролю.

        Токен живёт ~10 минут (exp - iat = 600 с). Годится для одиночных
        вызовов, например загрузки одного черновика. Для длительных
        пачек предпочтительнее заранее полученный DOKI_ACCESS_TOKEN.
        """
        payload = json.dumps(
            {"email": email, "password": password}
        ).encode("utf-8")
        request = urllib.request.Request(
            f"{self.base_url}/api/v2/auth/byLogin",
            data=payload,
            headers={
                "Content-Type": "application/json",
                "Accept": "application/json",
            },
            method="POST",
        )
        try:
            with urllib.request.urlopen(request, timeout=self.timeout) as response:
                body = json.loads(response.read())
        except urllib.error.HTTPError as exc:
            text = exc.read().decode("utf-8", errors="replace")[:500]
            raise DokiError(
                "HTTP %s при авторизации: %s" % (exc.code, text)
            ) from exc
        except urllib.error.URLError as exc:
            raise DokiError(
                "Ошибка сети при авторизации: %s" % exc.reason
            ) from exc
        except json.JSONDecodeError as exc:
            raise DokiError(
                "Ответ авторизации не является JSON"
            ) from exc

        token = str(body.get("accessToken") or "").strip()
        if not token:
            raise DokiError("Ответ авторизации не содержит accessToken")
        self.token = token
        logger.debug(
            "authenticate: access_token получен, длина %d", len(token)
        )

    # ------------------------------------------------------------------ #
    # Импорт черновика (синхронный, устаревший API)
    # ------------------------------------------------------------------ #
    #
    # В будущем планируется переход на асинхронный API: загрузка черновика
    # будет возвращать processId, а результат — через ленту событий
    # /async/v1/...newEvents. Интерфейс метода import_draft при этом
    # сохранится: возвращает dict с ключом draftId. Замена реализации
    # затронет только внутренности, не CLI.
    #
    def import_draft(
        self,
        file_path: Path,
        *,
        abonent_id: str,
        is_read_only: bool = False,
    ) -> dict[str, Any]:
        """POST /api/v3/drafts — синхронный импорт одного XML-черновика.

        Ключевое: abonentId передаётся ТОЛЬКО в заголовке (camelCase, один
        заголовок), без дублирования в query/body. Это поведение взято из
        рабочего doki_exporter и отличается от того, что было в
        раннем прототипе загрузчика.
        """
        boundary = "----doki" + uuid.uuid4().hex
        buffer = io.BytesIO()

        # Поля формы, кроме файла
        fields = {
            "AbonentId": abonent_id,
            "IsReadOnly": str(is_read_only).lower()
        }
        for name, value in fields.items():
            buffer.write(("--%s\r\n" % boundary).encode("ascii"))
            buffer.write(
                ('Content-Disposition: form-data; name="%s"\r\n\r\n'
                 % name).encode("utf-8")
            )
            buffer.write(str(value).encode("utf-8"))
            buffer.write(b"\r\n")

        # Файл
        file_bytes = file_path.read_bytes()
        buffer.write(("--%s\r\n" % boundary).encode("ascii"))
        buffer.write(
            ('Content-Disposition: form-data; name="DocumentFile"; '
             'filename="%s"\r\n' % file_path.name).encode("utf-8")
        )
        buffer.write(b"Content-Type: application/xml\r\n\r\n")
        buffer.write(file_bytes)
        buffer.write(b"\r\n")
        buffer.write(("--%s--\r\n" % boundary).encode("ascii"))

        content = buffer.getvalue()
        headers = {
            "Authorization": f"Bearer {self.token}",
            "Accept": "application/json",
            "Content-Type": "multipart/form-data; boundary=" + boundary,
            "Content-Length": str(len(content)),
            "abonentId": abonent_id,   # единственный источник abonentId
        }
        logger.debug(
            "import_draft: POST %s/api/v3/drafts abonentId=%s file=%s size=%d",
            self.base_url, abonent_id, file_path.name, len(file_bytes),
        )

        request = urllib.request.Request(
            f"{self.base_url}/api/v3/drafts",
            data=content,
            headers=headers,
            method="POST",
        )
        try:
            with urllib.request.urlopen(request, timeout=self.timeout) as response:
                raw = response.read()
        except urllib.error.HTTPError as exc:
            raw = exc.read()
            text = raw.decode("utf-8", errors="replace")[:1000]
            logger.debug("import_draft: HTTP %s body=%s", exc.code, text)
            raise DokiError(
                "HTTP %s при импорте черновика: %s" % (exc.code, text)
            ) from exc
        except urllib.error.URLError as exc:
            raise DokiError(
                "Ошибка сети при импорте черновика: %s" % exc.reason
            ) from exc

        return self._parse_import_response(raw)

    @staticmethod
    def _parse_import_response(raw: bytes) -> dict[str, Any]:
        """Разобрать ответ импорта: JSON ImportDraftResult или голый UUID."""
        text = raw.decode("utf-8", errors="replace").strip()
        if not text:
            raise DokiError("Пустой ответ импорта черновика")

        # Вариант A: JSON ImportDraftResult
        if text.startswith("{"):
            try:
                body = json.loads(text)
            except json.JSONDecodeError:
                body = None
            if isinstance(body, dict):
                draft_id = (
                    body.get("draftDocumentId")
                    or body.get("draftId")
                    or body.get("id")
                )
                if draft_id:
                    return {"draftId": str(draft_id), "raw": body}
                errors = body.get("validationErrors") or []
                detail = "; ".join(
                    "%s: %s" % (e.get("name"), e.get("reason"))
                    for e in errors
                    if isinstance(e, dict)
                ) or body.get("message") or "без деталей"
                raise DokiError("Импорт отклонён: " + detail)

        # Вариант B: голый UUID (возможно на api.1cdocs.ru)
        stripped = text.strip('"').strip()
        if DokiClient._looks_like_uuid(stripped):
            return {"draftId": stripped, "raw": text}

        raise DokiError(
            "Не удалось разобрать ответ импорта: %s" % text[:300]
        )

    @staticmethod
    def _looks_like_uuid(value: str) -> bool:
        import re as _re
        return bool(_re.fullmatch(
            r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-"
            r"[0-9a-fA-F]{4}-[0-9a-fA-F]{12}",
            value,
        ))

    def get_json(self, path: str, **kwargs: Any) -> Any:
        response = self.request(path, **kwargs)
        try:
            return json.loads(response.body)
        except json.JSONDecodeError as exc:
            raise DokiError(f"API вернул некорректный JSON для {path}") from exc

    def all_abonents(self) -> list[dict[str, Any]]:
        result: list[dict[str, Any]] = []
        seen_ids: set[str] = set()
        offset = 0
        while True:
            page = self.get_json("/api/v1/abonents", query={"offset": offset, "count": PAGE_SIZE})
            data = page.get("data") or []
            fresh = [item for item in data if str(item.get("id")) not in seen_ids]
            if not fresh:
                logger.debug("all_abonents: получено аккаунтов %d", len(result))
                for item in result:
                    logger.debug(
                        "all_abonents: id=%s inn=%s name=%s",
                        item.get("id"), item.get("inn"), item.get("shortName"),
                    )
                return result
            result.extend(fresh)
            seen_ids.update(str(item.get("id")) for item in fresh)
            offset += len(data)

    def iter_packages(
        self, abonent_id: str, direction: str, date_from: str, date_to: str
    ) -> Iterable[dict[str, Any]]:
        offset = 0
        seen_ids: set[str] = set()
        while True:
            page = self.get_json(
                f"/async/v1/Packages/{direction}",
                abonent_id=abonent_id,
                query={
                    "from": date_from,
                    "to": date_to,
                    "offset": offset,
                    "count": PAGE_SIZE,
                    "onlyNotViewed": "false",
                },
            )
            packages = page.get("packages") or []

            def package_key(item: dict[str, Any]) -> str:
                if item.get("id"):
                    return str(item["id"])
                ids = sorted(str(flow.get("id")) for flow in item.get("docflowSummaries") or [])
                return "flows:" + ",".join(ids)

            fresh = [item for item in packages if package_key(item) not in seen_ids]
            if not fresh:
                return
            yield from fresh
            seen_ids.update(package_key(item) for item in fresh)
            offset += len(packages)
