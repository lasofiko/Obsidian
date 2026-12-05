"""Verify the November Moscow selection through the running FactScope HTTP API."""
import argparse
import json
from collections import Counter
from urllib.parse import urlencode
from urllib.request import urlopen


ORDER = "https://www.mos.ru/upload/documents/files/1983/P-18-12-237_26_06_11_26.pdf"
SNAPSHOT = "5475528b139a4371b26026dd560425f6cb24c83335225b81719869a35075dce4"
EXPECTED = {"legal": 27553, "individual": 20507}
INCLUDED = "5053056623"
EXCLUDED = "9706008840"


def require(condition, message):
    if not condition:
        raise SystemExit(message)


def verify(api, stage):
    def get(path, **params):
        query = "?" + urlencode(params) if params else ""
        with urlopen(api.rstrip("/") + path + query, timeout=60) as response:
            return json.load(response)

    orders = [order for order in get("/api/sector-programs") if order["source_url"] == ORDER]
    require(len(orders) == 1, "В API должен быть один отбор по приказу № 237/26.")
    order, = orders
    require(order["stage"] == stage, f"Наблюдаемый статус программы: {order['stage']}.")
    path = f"/api/sector-programs/{order['program_id']}/companies"
    if stage == "closed":
        require(order["matched_count"] == 0 and not get(path), "Закрытая подборка содержит компании.")
        return {"stage": stage, "matched_count": 0, "source_url": ORDER}

    expected_count = sum(EXPECTED.values())
    require(order["matched_count"] == expected_count, "Число компаний не совпало с контролем ФНС.")
    included = None
    seen = set()
    counts = Counter()
    for offset in range(0, expected_count, 200):
        page = get(path, limit=200, offset=offset)
        require(len(page) == min(200, expected_count - offset), "В выдаче отсутствует часть страницы.")
        for row in page:
            inn = row["inn"]
            require(row["registry_sha256"] == SNAPSHOT and row["registry_as_of"] == "2026-11-10",
                    "Компания относится к другому снимку ФНС.")
            require(inn not in seen and inn != EXCLUDED, "В подборке повтор или исключённый ИНН.")
            require(inn.isdecimal() and len(inn) in (10, 12), "Некорректный формат ИНН в выдаче.")
            seen.add(inn)
            counts["legal" if len(inn) == 10 else "individual"] += 1
            if inn == INCLUDED:
                included = row
    require(not get(path, limit=1, offset=expected_count), "Выдача длиннее заявленного итога.")
    require(counts == EXPECTED and included and included["main_okved"] == "28.22",
            "Разбивка по типу компании или положительный пример расходится с ФНС.")
    require(get(path, inn=INCLUDED) == [included] and not get(path, inn=EXCLUDED),
            "Поиск по ИНН расходится с результатом постраничной выборки.")
    require(get(f"/api/companies/{EXCLUDED}")["main_okved"] == "11.01",
            "Исключённый ИНН должен присутствовать в исходном реестре с ОКВЭД 11.01.")
    return {"stage": stage, "matched_count": len(seen), "by_kind": dict(counts),
            "included": included, "excluded_inn": EXCLUDED, "source_url": ORDER,
            "snapshot_sha256": SNAPSHOT, "amendments": order["amendments"]}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--api", default="http://127.0.0.1:8000")
    parser.add_argument("--stage", choices=("open", "closed"), required=True)
    args = parser.parse_args()
    print(json.dumps(verify(args.api, args.stage), ensure_ascii=False, indent=2))
