#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
cli_client.py - CLI-инструмент для генерации УПД.
"""

import argparse
import hashlib
import logging
import os
import re
import shutil
import signal
import sys
import threading
from contextlib import contextmanager
from datetime import date
from pathlib import Path

import paramiko

# from astral_docs_lib import (ABONENT_TAGS, AstralApiError, AstralDocsClient,
#                              AstralDocsError, AstralDraftError,
#                              configure_logging, load_settings)
from data_extractor import DataExtractor
from doki_exporter.accounts import as_company_dict, get_account
from doki_exporter.api import DEFAULT_BASE_URL, DokiClient, DokiError
# from draft_uploader import AstralDraftsClient
from filename_generator import FilenameGenerator
from upd_generator import UpdGenerationError, UpdGenerator

LOG_FORMAT = (
    '[%(filename)-22s:%(lineno)4s - %(funcName)-20s()] '
    '%(levelname)-7s | %(asctime)-15s | %(message)s'
)

logger = logging.getLogger(__name__)


def setup_logging(level_name: str, log_file: str | None) -> None:
    """
    Настраивает корневой логгер.

    Args:
        level_name: имя уровня ('DEBUG' | 'INFO' | 'WARNING' | 'ERROR').
        log_file: путь к файлу лога или None — тогда вывод в stdout.
    """
    level = getattr(logging, level_name.upper(), logging.INFO)
    formatter = logging.Formatter(LOG_FORMAT)

    root = logging.getLogger()
    root.setLevel(level)
    # Сброс ранее установленных хендлеров (на случай повторного вызова)
    for handler in root.handlers[:]:
        root.removeHandler(handler)

    if log_file:
        log_path = Path(log_file)
        try:
            log_path.parent.mkdir(parents=True, exist_ok=True)
            handler = logging.FileHandler(log_path, encoding="utf-8")
        except OSError as exc:
            # Не можем открыть файл — падаем, но не молча
            sys.stderr.write(
                f"Не удалось открыть файл лога {log_path!r}: {exc}\n"
            )
            sys.exit(2)
        handler.setFormatter(formatter)
        root.addHandler(handler)
    else:
        handler = logging.StreamHandler(sys.stdout)
        handler.setFormatter(formatter)
        root.addHandler(handler)


def upload_draft(xml_path: Path, ru_tag: str) -> str:
    account = get_account(ru_tag)                 # например "tdes" или "ТДЭС"
    company = as_company_dict(account)          # {'id': ..., 'inn': ..., 'shortName': ...}
    client = DokiClient(os.environ["DOKI_ACCESS_TOKEN"],
                        os.environ.get("DOKI_BASE_URL", DEFAULT_BASE_URL))
    result = client.import_draft(xml_path,
                                 abonent_id=str(company["id"]),
                                 is_read_only=False)
    return result["draftId"]                    # строка UUID

# print("draftId =", upload_draft(Path("upd.xml"), "tdes"))


def main():
    parser = argparse.ArgumentParser(
        description="Генерация УПД (Универсальный передаточный документ) версии 5.03"
    )
    parser.add_argument(
        "--bill-number",
        type=int,
        required=True,
        help="Номер счёта (из базы данных)",
    )
    parser.add_argument(
        "--address-format",
        choices=["rf", "gar"],
        default="rf",
        help="Формат адреса: rf - АдрРФ, gar - АдрГАР",
    )
    parser.add_argument(
        "--use-json",
        action="store_true",
        help="Использовать JSON-файл вместо БД (для отладки)",
    )
    parser.add_argument(
        "--json-path",
        type=str,
        default="sample_data.json",
        help="Путь к JSON-файлу с данными (если --use-json)",
    )
    parser.add_argument(
        "--xsd-path",
        type=str,
        default="ON_NSCHFDOPPR_1_997_01_05_03_05.xsd",
        help="Путь к XSD-схеме",
    )
    parser.add_argument(
        "--output-dir",
        type=str,
        default="output",
        help="Каталог для сохранения XML-файлов",
    )
    parser.add_argument(
        "--edo-prefix",
        type=str,
        default="2AE",
        help="для какой системы ЭДО",
    )
    parser.add_argument(
        "--log-level",
        choices=["DEBUG", "INFO", "WARNING", "ERROR"],
        default="INFO",
        help="Уровень логирования (по умолчанию: INFO)",
    )
    parser.add_argument(
        "--log-file",
        type=str,
        default=None,
        help="Путь к файлу лога. Если не задан — вывод в stdout",
    )

    args = parser.parse_args()

    # Логирование настраивается после парсинга аргументов
    setup_logging(args.log_level, args.log_file)
    logger.debug(
        "Аргументы CLI: bill=%s, address-format=%s, edo-prefix=%s, "
        "log-level=%s, log-file=%s",
        args.bill_number, args.address_format, args.edo_prefix,
        args.log_level, args.log_file,
    )

    # Создаём каталог для вывода
    output_dir = Path(args.output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)

    # Извлечение данных
    extractor = DataExtractor(
        use_json=args.use_json,
        json_path=args.json_path,
        address_format=args.address_format,
        edo_prefix=args.edo_prefix,
    )
    try:
        bill_data = extractor.get_bill_data(args.bill_number)
    except ValueError as exc:
        logger.error("Ошибка данных: %s", exc)
        err_str = str(exc)
        print(err_str, file=sys.stderr, end='', flush=True)
        sys.exit(1)
    except Exception:
        logger.exception("Непредвиденная ошибка извлечения данных")
        sys.exit(2)

    logger.info(
        "Данные извлечены, количество позиций в счёте: %s",
        len(bill_data.items),
    )

    seller_id = bill_data.seller.edo_id
    buyer_id = bill_data.buyer.edo_id

    has_kiz = any(item.kiz_list for item in bill_data.items)
    upd_date = bill_data.upd_date.strftime("%Y%m%d")

    id_file = FilenameGenerator.generate(seller_id, buyer_id, upd_date, has_kiz)
    logger.debug("id_file=%s", id_file)
    bill_data.upd_file = id_file

    filename = id_file + ".xml"
    output_path = output_dir / filename

    # Генерация XML (внутри используется bill_data.upd_number)
    generator = UpdGenerator(xsd_path=args.xsd_path)
    try:
        generator.generate_and_save(bill_data, output_path)
        logger.info("УПД успешно сгенерирован: %s", output_path)
    except UpdGenerationError as exc:
        # Сообщение уже содержит всё нужное (перечень проблем XSD,
        # путь к validation_err.txt и т.п.) — traceback не нужен.
        logger.error("Не удалось сформировать УПД:\n%s", exc)
        err_str = str(exc)
        print(err_str, file=sys.stderr, end='', flush=True)
        sys.exit(1)
    except Exception:
        logger.exception("Непредвиденная ошибка при генерации УПД")
        sys.exit(2)
    else:
        # if bill_data.seller.firm == 'ТДЭС':  # test tdes only
        try:
            draft_id = upload_draft(output_path, bill_data.seller.firm)
            logger.info('Upload is OK, draft_id=%s', draft_id)
        except Exception as ex:
            logger.error('upload_draft Exception=%s', str(ex))

        # _scp(output_path)
        bill_no = str(bill_data.bill_number)
        bill_no = f'{bill_no[:4]}-{bill_no[4:]}'
        # cp_nfs(output_path, bill_data.seller.firm, bill_no)
        try:
            cp_nfs(output_path, bill_data.seller.firm, bill_no,
                   edo_prefix=getattr(args, "edo_prefix", None))
        except Exception as exc:
            logger.error("Ошибка копирования УПД на NFS")
            err_str = str(exc)
            print(err_str, file=sys.stderr, end='', flush=True)
            sys.exit(1)

        print(filename)  # IMPORTANT, used in PG


# ----------------------------------------------------------------------------
# Конфигурация
# ----------------------------------------------------------------------------
BASE_DIR = Path("/opt/EDO")                       # точка монтирования NFS
SELLERS = {"КСЗ", "ТДЭС", "ОСЗ", "КИПСПБ", "АРКОМ", "Авт"}       # новые фирмы — дописывать сюда
INVOICE_RE = re.compile(r"^\d+-\d{4,5}$")         # 5530-10069, 1234-12345
NFS_TIMEOUT = 15                                  # секунд на одну NFS-операцию


# ----------------------------------------------------------------------------
# Таймаут для NFS-операций
# ----------------------------------------------------------------------------
class NfsTimeout(TimeoutError):
    """Истёк таймаут ожидания NFS (часто — stale handle)."""


@contextmanager
def _nfs_timeout(seconds: int, what: str):
    """
    Оборачивает одну NFS-операцию таймаутом.
    SIGALRM прерывает зависший syscall — работает только в главном потоке.
    В фоновом потоке таймаут отключён (с предупреждением в лог).
    """
    if threading.current_thread() is not threading.main_thread():
        logger.warning("NFS-таймаут недоступен в фоновом потоке: %s", what)
        yield
        return

    def _handler(signum, frame):
        raise NfsTimeout(f"Таймаут {seconds}с при NFS-операции: {what}")

    old = signal.signal(signal.SIGALRM, _handler)
    signal.setitimer(signal.ITIMER_REAL, seconds)
    try:
        yield
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, old)


# ----------------------------------------------------------------------------
# Проверки и утилиты
# ----------------------------------------------------------------------------
def _read_mount_fstype(mount_point: Path):
    """Тип ФС из /proc/mounts для точки монтирования (или None)."""
    mp = os.path.realpath(str(mount_point))
    try:
        with open("/proc/mounts", "r", encoding="utf-8") as f:
            for line in f:
                parts = line.split()
                if len(parts) >= 3 and os.path.realpath(parts[1]) == mp:
                    return parts[2]
    except OSError:
        return None
    return None


def _is_nfs_mounted(mount_point: Path) -> bool:
    """
    True, если mount_point — реально смонтированная NFS-шара.
    Защита от ложного успеха: если fstab не смонтировал шару и под точкой
    монтирования лежит локальный каталог, копирование отменяется.
    """
    try:
        with _nfs_timeout(NFS_TIMEOUT, "ismount"):
            is_mp = os.path.ismount(os.path.realpath(str(mount_point)))
    except (OSError, NfsTimeout) as e:
        logger.error("NFS: ismount(%s) не удался: %s", mount_point, e)
        return False
    if not is_mp:
        logger.error("NFS: %s не является точкой монтирования — копирование отменено",
                     mount_point)
        return False

    fstype = _read_mount_fstype(mount_point)
    if fstype is None:
        logger.error("NFS: не удалось определить тип ФС для %s", mount_point)
        return False
    if fstype not in ("nfs", "nfs4"):
        logger.error("NFS: %s смонтирован как %s, а не nfs/nfs4", mount_point, fstype)
        return False

    try:
        with _nfs_timeout(NFS_TIMEOUT, "statvfs"):
            os.statvfs(str(mount_point))
    except (OSError, NfsTimeout) as e:
        logger.error("NFS: %s недоступен (statvfs): %s", mount_point, e)
        return False
    return True


def _build_dest_dir(base_dir: Path, seller: str, run_date: str, bill_number: str,
                    edo_prefix: str | None = None) -> Path:
    """
    Каталог назначения.
    ТЕКУЩАЯ ИЕРАРХИЯ:  BASE_DIR/<seller>/<YYYY-MM-DD>/<bill_number>/
                       например /opt/EDO/КСЗ/2026-11-25/5530-10069/

    run_date — дата ПОЛУЧЕНИЯ результата (date.today()), не имеет отношения
    к дате счёта или дате УПД. Пользователь должен знать, в какой папке
    искать сегодняшний результат.

    # ---------------------------------------------------------------------
    # Как поменять иерархию (если попросят «сначала дата, потом продавец»):
    #   return base_dir / run_date / seller / bill_number
    # Как добавить уровень типа документа (УПД/УКД/...) первым:
    #   return base_dir / "УПД" / seller / run_date / bill_number
    # ---------------------------------------------------------------------
    """
    logger.info("seller=%s bill=%s edo_prefix=%s", seller, bill_number, edo_prefix)
    res = None
    if seller == 'КСЗ' and edo_prefix != '2LT':
        return base_dir / seller / run_date  # проба новой иерархии
    return base_dir / seller / run_date / bill_number


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


# ----------------------------------------------------------------------------
# Основная функция
# ----------------------------------------------------------------------------
def cp_nfs(output_path, seller_firm: str, bill_number: str,
           edo_prefix: str | None = None) -> Path:
    """
    Копирует XML-УПД на NFS-шару в автоматически создаваемый подкаталог:
        BASE_DIR/<seller_firm>/<сегодня YYYY-MM-DD>/<bill_number>/<filename>

    Параметры
    ---------
    output_path : путь к локальному XML (str | Path).
    seller_firm : аббревиатура продавца (КСЗ/ТДЭС/ОСЗ/...).
    bill_number : номер счёта вида "5530-10069" (4–5 цифр после дефиса).

    Возвращает путь к скопированному файлу на шаре.
    Бросает исключение при любой ошибке — «молчаливого успеха» не бывает.
    """
    src = Path(output_path)
    if not src.is_file():
        raise FileNotFoundError(f"Исходный файл не найден: {src}")

    # --- валидация реквизитов --- ? Лишнее
    if seller_firm not in SELLERS:
        raise ValueError(
            f"Неизвестный продавец {seller_firm!r}. Разрешённые: {sorted(SELLERS)}."
        )
    if not bill_number or not INVOICE_RE.match(bill_number):
        raise ValueError(f"Некорректный номер счёта: {bill_number!r}")

    # Дата получения результата — жёстко «сегодня», чтобы пользователь
    # знал, в какой каталог смотреть. НЕ связана с датой счёта/УПД.
    run_date = date.today().isoformat()
    logger.info("cp_nfs: старт, seller=%s bill=%s date=%s src=%s",
                seller_firm, bill_number, run_date, src)

    if not _is_nfs_mounted(BASE_DIR):
        raise RuntimeError(f"NFS-шара недоступна: {BASE_DIR}")

    # Сборка пути и mkdir — оборачиваем отдельно, чтобы любая ошибка
    # (включая программные баги вроде NameError) попала в лог.
    try:
        dest_dir = _build_dest_dir(BASE_DIR, seller_firm, run_date,
                                   bill_number, edo_prefix=edo_prefix)
        logger.info("cp_nfs: каталог назначения = %s", dest_dir)
        with _nfs_timeout(NFS_TIMEOUT, "mkdir"):
            dest_dir.mkdir(parents=True, exist_ok=True)
    except (OSError, NfsTimeout, Exception) as e:
        logger.exception("cp_nfs: ошибка подготовки каталога %s", dest_dir)
        raise

    dest = dest_dir / src.name
    tmp = dest_dir / f"{src.name}.{os.getpid()}.part"

    # --- атомарное копирование (temp + rename в пределах одной ФС) ---
    try:
        with _nfs_timeout(NFS_TIMEOUT, "copy"):
            shutil.copy2(src, tmp)
        with _nfs_timeout(NFS_TIMEOUT, "rename"):
            os.replace(tmp, dest)
    except (OSError, NfsTimeout) as e:
        try:
            tmp.unlink()
        except OSError:
            pass
        raise RuntimeError(f"Ошибка копирования {src} -> {dest}: {e}") from e

    # --- верификация (читаем обратно с шары) ---
    try:
        with _nfs_timeout(NFS_TIMEOUT, "verify-stat"):
            if not dest.is_file():
                raise RuntimeError(f"После копирования файл отсутствует: {dest}")
            if dest.stat().st_size != src.stat().st_size:
                raise RuntimeError("Размер скопированного файла не совпадает")
        with _nfs_timeout(NFS_TIMEOUT, "verify-sha256"):
            src_hash = _sha256(src)
        with _nfs_timeout(NFS_TIMEOUT, "verify-sha256"):
            dst_hash = _sha256(dest)
        if src_hash != dst_hash:
            raise RuntimeError(f"Контрольная сумма не совпадает: {dest}")
    except (OSError, NfsTimeout) as e:
        raise RuntimeError(f"Ошибка верификации копии {dest}: {e}") from e

    logger.info("Скопировано на NFS: %s -> %s", src, dest)
    return dest


def _scp(arg_file):
    """Doing scp"""
    ret = False
    home_dir = os.path.expanduser("~")
    logging.info("home_dir=%s", home_dir)
    ssh = paramiko.SSHClient()
    ssh.set_missing_host_key_policy(paramiko.AutoAddPolicy())
    ssh.load_system_host_keys()

    try:
        ssh.connect('cifs-public.arc.world', username='uploader')
        with SCPClient(ssh.get_transport()) as scp:
            scp.put(arg_file, '/mnt/r10/ds_cifs/public/от ИТ/Честный_знак/ЭДО/01-new')
        ssh.close()
        logging.info("Файл %s успешно скопирован в целевую папку", arg_file)
        ret = True
    except (paramiko.AuthenticationException, paramiko.SSHException) as e:
        logging.error("SSH error: %s", e)
    except Exception as err:  # pylint: disable=broad-exception-caught
        logging.error("_scp failed: %s", err)

    return ret


if __name__ == "__main__":
    main()
