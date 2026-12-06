"""Настройки доступных справочников и подписей."""

EVIDENCE_LABELS = {
    "decision": "Решение",
    "identity": "Компания и реквизиты",
    "scope": "Предмет закупки",
    "date": "Дата решения",
    "cancellation": "Отмена",
}

INDUSTRIES = {
    "41.20": "Строительство",
    "47.11": "Розничная торговля",
    "62.01": "ИТ",
    "28.41": "Машиностроение",
    "49.41": "Перевозки",
    "56.10": "Общественное питание",
}
REGIONS = ["Москва", "Московская область", "Татарстан", "Рязанская область", "Свердловская область"]
CATEGORIES = ["Микропредприятие", "Малое предприятие", "Среднее предприятие"]
EVENT_TYPES = ["Победа в тендере", "Открытие филиала", "Судебное взыскание", "Отраслевая программа"]
SIGNAL_TYPES = ["Продажи", "Риски"]
PRODUCTS = [
    "Кредит на исполнение контракта", "Кредит на развитие бизнеса",
    "Эквайринг", "Возможные трудности с погашением кредита",
]
OPTIONS = {
    "okved": list(INDUSTRIES), "region": REGIONS, "category": CATEGORIES,
    "event_type": EVENT_TYPES, "recommendation": PRODUCTS, "signal_type": SIGNAL_TYPES,
}
COMPANY_COLUMNS = {
    "name": "Название компании", "inn": "ИНН", "okved": "Отрасль / ОКВЭД",
    "region": "Регион", "category": "Категория МСП",
}
SIGNAL_COLUMNS = {
    **COMPANY_COLUMNS, "event_type": "Тип события", "description": "Описание события",
    "recommendation": "Банковский продукт или риск-сигнал", "reason": "Обоснование",
    "event_date": "Дата события", "source": "Источник",
    "source_count": "Количество независимых подтверждений",
}
PAYMENT_EVENT_LABELS = {
    "deferred_supply_delivered": "Принятая поставка с отсрочкой оплаты",
    "customs_security_required": "Обеспечение таможенных платежей",
    "vat_refund_requested": "Заявительное возмещение НДС",
    "business_loan_refinancing": "Отбор банка для рефинансирования",
    "domestic_letter_of_credit_required": "Договор с расчётом через аккредитив",
    "paid_mobile_app_launched": "Платные заказы в мобильном приложении",
    "social_sales_launched": "Продажи через соцсети или мессенджеры",
    "procurement_contract_terms": "Условия исполнения контракта",
}
