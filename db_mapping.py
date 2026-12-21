#!/usr/bin/env python
"""
db_mapping.py - Модели данных для генерации УПД.
Использует Pydantic для валидации и сериализации.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from typing import List, Literal, Optional, Union

from pydantic import BaseModel, Field


class AddressRF(BaseModel):
    """
    Адрес в формате АдрРФ (XSD, элемент <АдрРФ>).
    Опциональные поля заполняются только при наличии данных
    и с учётом ограничений XSD (facets length/maxLength).
    """
    # --- Обязательные (XSD: use="required") ---
    region_code: str = Field(..., description="КодРегион (2 цифры)")
    region_name: str = Field(..., description="НаимРегион (maxLength=51)")

    # --- Опциональные (XSD: use="optional") ---
    postal_code: Optional[str] = Field(None, description="Индекс (length=6)")
    district: Optional[str] = Field(None, description="Район (maxLength=255)")
    city: Optional[str] = Field(None, description="Город (maxLength=255)")
    locality: Optional[str] = Field(None, description="НаселПункт (maxLength=255)")
    street: Optional[str] = Field(None, description="Улица (maxLength=255)")
    house: Optional[str] = Field(None, description="Дом (maxLength=50)")
    building: Optional[str] = Field(None, description="Корпус (maxLength=50)")
    apartment: Optional[str] = Field(None, description="Кварт (maxLength=50)")
    extra_info: Optional[str] = Field(None, description="ИныеСвед (maxLength=1000)")


class VidNaimKod(BaseModel):
    """Тип для элементов с видом (кодом) и наименованием (МуниципРайон, ГородСелПоселен)."""
    vid_kod: str = Field(..., description="Вид (код) элемента")
    naim: str = Field(..., description="Наименование элемента")


class VidNaim(BaseModel):
    """Тип для элементов с видом и наименованием (НаселенПункт)."""
    vid: str = Field(..., description="Вид элемента")
    naim: str = Field(..., description="Наименование элемента")


class TipNaim(BaseModel):
    """Тип для элементов с типом и наименованием (ЭлПланСтруктур, ЭлУлДорСети)."""
    tip: str = Field(..., description="Тип элемента")
    naim: str = Field(..., description="Наименование элемента")


class NomerTip(BaseModel):
    """Тип для элементов с типом и номером (Здание, ПомещЗдания, ПомещКвартиры)."""
    tip: str = Field(..., description="Тип элемента")
    nomer: str = Field(..., description="Номер элемента")


class AddressGAR(BaseModel):
    """Адрес в формате АдрГАР (государственный адресный реестр)."""
    id_num: str = Field(..., description="Код ФИАС (ИдНом)")
    index: Optional[str] = Field(None, description="Почтовый индекс")
    region_code: str = Field(..., description="Код субъекта РФ (2 цифры)")
    region_name: str = Field(..., description="Наименование субъекта РФ")
    municipal_district: Optional[VidNaimKod] = None
    city_settlement: Optional[VidNaimKod] = None
    locality: Optional[VidNaim] = None
    planning_structure: Optional[TipNaim] = None
    road_network: Optional[TipNaim] = None
    land_plot: Optional[str] = None
    building: Optional[NomerTip] = None
    premises: Optional[NomerTip] = None
    apartment_premises: Optional[NomerTip] = None


class Seller(BaseModel):
    """Продавец."""
    name: str = Field(..., description="Полное наименование")
    inn: str = Field(..., description="ИНН")
    kpp: str = Field(..., description="КПП")
    ogrn: str = Field(None, description="ОГРН")
    okpo: Optional[str] = Field(None, description="ОКПО")
    prefix: Optional[str] = Field(None, description="Префикс в счёт")
    address: Union[AddressRF, AddressGAR] = Field(..., description="Адрес")
    edo_id: str = Field(..., description="ЭДО Ид")
    firm: str = Field(..., description="Фирма аббр")
    # Дополнительные реквизиты, если нужны
    short_name: Optional[str] = Field(None, description="Сокращенное наименование")
    opf_code: Optional[str] = Field(None, description="Код ОПФ")
    opf_full_name: Optional[str] = Field(None, description="Полное наименование ОПФ")


class Bank(BaseModel):
    """Банковские реквизиты."""
    bank_name: str = Field(..., description="Наименование банка")
    bik: str = Field(..., description="БИК")
    account: str = Field(..., description="Номер расчетного счета")
    corr_account: Optional[str] = Field(None, description="Корреспондентский счет")


class Tax(BaseModel):
    """Налоговые параметры."""
    vat_rate: str = Field(..., description="Ставка НДС (например, '20%', '10/110', 'без НДС')")


class MchdData(BaseModel):
    """Данные машиночитаемой доверенности (СвДоверЭл)."""
    number: str = Field(..., description="НомДовер (uuid, 36 символов)")
    issue_date: date = Field(..., description="ДатаВыдДовер")
    storage_id: str = Field(..., description="ИдСистХран (required по XSD)")
    inner_number: Optional[str] = Field(None, description="ВнНомДовер")
    inner_reg_date: Optional[date] = Field(None, description="ДатаВнРегДовер")
    system_url: Optional[str] = Field(None, description="УРЛСист")


class Signer(BaseModel):
    """Подписант УПД."""
    last_name: str = Field(..., description="Фамилия")
    first_name: str = Field(..., description="Имя")
    middle_name: Optional[str] = Field(None, description="Отчество")
    position: Optional[str] = Field(None, description="Должность")

    # 1 — без доверенности, 3 — МЧД, 5 — бумажная доверенность
    auth_method: Literal["1", "2", "3", "4", "5", "6"] = Field("1")

    # 1 — директор, 2 — бухгалтер, 3 — иное лицо (МЧД)
    tip_podpis: Optional[Literal["1", "2", "3"]] = Field(
        None, description="ТипПодпис"
    )

    mchd: Optional[MchdData] = Field(None, description="МЧД (auth_method=3)")

    # Бумажная доверенность (auth_method=5)
    paper_doc_number: Optional[str] = Field(None, description="ВнНомДовер (бум.)")
    paper_doc_date: Optional[date] = Field(None, description="ДатаВыдДовер (бум.)")


class Buyer(BaseModel):
    """Покупатель (и грузополучатель, если совпадает)."""
    name: str = Field(..., description="Полное наименование")
    legal_full_name: str = Field(..., description="Полное наименование")
    inn: str = Field(..., description="ИНН")
    kpp: str = Field(..., description="КПП")
    ogrn: str = Field(..., description="ОГРН")
    address: Union[AddressRF, AddressGAR] = Field(..., description="Адрес")
    ent_code: str = Field(..., description="Код Предприятия")
    edo_id: str = Field(..., description="ЭДО Ид")
    surname: Optional[str] = Field(None, description="Фамилия")
    firstname: Optional[str] = Field(None, description="Имя")
    secondname: Optional[str] = Field(None, description="Отчество")


class BillItem(BaseModel):
    """Позиция товара (строка таблицы)."""
    row_num: int = Field(..., description="Номер строки")
    name: str = Field(..., description="Наименование товара/работы/услуги")
    okei_code: str = Field(..., description="Код ОКЕИ")
    okei_name: str = Field(..., description="Наименование единицы измерения")
    quantity: float = Field(..., description="Количество")
    price_without_vat: float = Field(..., description="Цена за единицу без НДС")
    total_without_vat: float = Field(..., description="Стоимость без НДС")
    vat_rate: str = Field(..., description="Ставка НДС")
    vat_amount: float = Field(..., description="Сумма НДС")
    total_with_vat: float = Field(..., description="Стоимость с НДС")
    # Дополнительные поля (необязательные)
    ks: Optional[int] = Field(None, description="КодСодержания")
    oksm: Optional[int] = Field(..., description="Код страны по ОКСМ")
    country_origin: Optional[str] = Field(..., description="Краткое название страны")
    dt_num: Optional[str] = Field(..., description="Номер декларации на товары ДТ (б. ГТД)")
    kiz_list: List[str] = Field(default_factory=list, description="КИЗ (список)")
    kiz_total_pcs: Optional[int] = None
    # Для прослеживаемости и др. можно добавить, но для примера достаточно.


class PaymentDoc(BaseModel):
    """Платёжно-расчётный документ (СвПРД)."""
    prd_number: str = Field(..., description="Номер ПРД")
    prd_date: date = Field(..., description="Дата ПРД")


class SoprDoc(BaseModel):
    """Сведения о сопроводительном документе (СопрДокФХЖ)."""
    name: str = Field("АСЧФ", description="РеквНаимДок")
    number: str = Field(..., description="РеквНомерДок")
    doc_date: date = Field(..., description="РеквДатаДок")
    extra_info: Optional[str] = Field(None, description="РеквДопСведДок")


@dataclass
class InfField1:
    """Информационное поле факта хозяйственной жизни 1 (СвСчФакт/ИнфПолФХЖ1).

    Сейчас единственный атрибут — out_mark (СвВыбытияМАРК):
        1 — признак выбытия маркированной продукции.
    Если поле None — узел <ИнфПолФХЖ1> в XML не генерируется.
    """
    out_mark: Optional[int] = None


class BillData(BaseModel):
    """Полный набор данных для генерации УПД."""
    bill_number: str = Field(..., description="Номер счета (основания)")
    bill_date: date = Field(..., description="Дата счета")
    upd_number: str = Field(..., description="Номер УПД")
    upd_date: date = Field(..., description="Дата УПД")
    # ready_date: date = Field(..., description="Сдача")  # adjust ???
    upd_file: str = Field(..., description="Имя файла УПД по правилам")
    function: Literal["СЧФ", "СЧФДОП", "ДОП", "СвРК", "СвЗК"] = Field(
        "СЧФДОП",
        description="Функция документа"
    )
    fact_housing_name: Optional[str] = Field(
        None,
        description="Наименование документа по факту хозяйственной жизни"
    )
    doc_name_operator: Optional[str] = Field(
        None,
        description="Наименование первичного документа, определенное организацией"
    )
    seller: Seller
    buyer: Buyer
    bank: Optional[Bank] = None
    payment_doc_number: str = Field(None, description="Номер платёжного документа")
    payment_doc_date: date = Field(None, description="Дата платёжного документа")
    tax: Tax
    signer: Optional[Signer] = None                       # оставить для совместимости
    signers: List[Signer] = Field(default_factory=list)   # новый список подписантов
    items: List[BillItem] = Field(default_factory=list)
    payment_docs: List[PaymentDoc] = Field(default_factory=list)
    state_contract_number: Optional[str] = None           # для ДопСвФХЖ1/@ИдГосКон
    # Реквизиты документа об отгрузке (ДокПодтвОтгрНом)
    dok_podtverzh_name: Optional[str] = None
    dok_podtverzh_number: Optional[str] = None
    dok_podtverzh_date: Optional[date] = None
    # Основание (документ-основание для отгрузки)
    basis_doc_name: Optional[str] = Field(None, description="Наименование документа-основания")
    basis_doc_number: Optional[str] = Field(None, description="Номер документа-основания")
    basis_doc_date: Optional[date] = Field(None, description="Дата документа-основания")
    # Сведения о передаче (СвПер)
    operation_content: str = Field("Товары переданы", description="Содержание операции")
    operation_type: Optional[str] = Field("продажа", description="Вид операции")
    transfer_date: Optional[date] = None
    transfer_start_date: Optional[date] = None
    transfer_end_date: Optional[date] = None
    # Транспортировка
    transport_info: Optional[str] = Field(None, description="Сведения о транспортировке")
    incoterms: Optional[str] = Field(None, description="Инкотермс (3 буквы)")
    incoterms_version: Optional[str] = Field(None, description="Версия Инкотермс (4 цифры)")
    inf_field1: Optional[InfField1] = None
    sopr_docs: List[SoprDoc] = Field(
        default_factory=list,
        description="Сопроводительные документы (строка 5б — авансовые СФ)",
    )
    # Дополнительные информационные поля (ИнфПолФХЖ1,2,3) – можно добавить при необходимости
    inf_field1: Optional[InfField1] = Field(None, description="ИнфПолФХЖ1")
    # Адрес грузополучателя из поля gp (Грузополучатель).
    # Если задан — используется в <ГрузПолуч>/<Адрес> вместо адреса покупателя.
    consignee_address: Optional[Union[AddressRF, AddressGAR]] = Field(
        None,
        description=(
            "Адрес грузополучателя (gp). Если задан — используется в "
            "<ГрузПолуч>/<Адрес> вместо адреса покупателя. "
            "Placeholder при неудачном разрешении gp = "
            "AddressRF(region_code='77', region_name='не определён')."
        ),
    )
    consignee_is_same_legal_entity: bool = Field(
        True,
        description=(
            "Результат эвристики: org-префикс gp похож на имя покупателя. "
            "False → грузополучатель — другое юрлицо "
            "(пока заглушка: логируем предупреждение)."
        ),
    )

    class Config:
        use_enum_values = True
