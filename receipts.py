import calendar
import json
import time
from datetime import date, datetime
from decimal import Decimal, InvalidOperation

from x5 import CABINET, CabinetError


def decode_data(body):
    """Decode the first React Router turbo-stream frame used by X5."""
    table, _ = json.JSONDecoder(parse_float=Decimal).raw_decode(body)

    def resolve(index):
        if index < 0:
            return None
        value = table[index]
        if isinstance(value, dict):
            return {table[int(key[1:])]: resolve(ref) for key, ref in value.items()}
        if isinstance(value, list):
            return [resolve(ref) for ref in value]
        return value

    return resolve(0)


def month_start(day, offset=0):
    year, month = divmod(day.year * 12 + day.month - 1 + offset, 12)
    return date(year, month + 1, 1)


def number(value):
    if value in ("", None):
        return None
    try:
        amount = Decimal(str(value).replace(",", "."))
    except InvalidOperation as error:
        raise CabinetError("X5 вернул некорректное число в чеке.") from error
    if not amount.is_finite():
        raise CabinetError("X5 вернул некорректное число в чеке.")
    return amount


def fetch_receipts(request, today, months):
    headers = {
        "Origin": "https://x5club.ru",
        "Referer": f"{CABINET}/history",
        "x-remix-response": "yes",
    }
    receipts = {}
    for offset in range(-months, 1):
        start = month_start(today, offset)
        end = min(today, start.replace(day=calendar.monthrange(start.year, start.month)[1]))
        for page in range(200):
            form = {
                "from": start.isoformat(), "to": end.isoformat(), "type": "receipts",
                "codeTc": "D,S,VK,SL,VP",
            }
            form.update({"page": str(page)} if page else {"isNewData": "true"})
            # The history action can briefly return an empty list for a populated range.
            rows = fetch_receipt_page(request, headers, form)
            if not rows:
                time.sleep(0.35)
                rows = fetch_receipt_page(request, headers, form)
            if not rows:
                break
            for row in rows:
                if not row.get("rtlTxnId"):
                    raise CabinetError("X5 вернул чек без идентификатора.")
                receipts[row["rtlTxnId"]] = row
        else:
            raise CabinetError(f"Достигнут лимит страниц чеков за {start:%Y-%m}.")
    return list(receipts.values())


def fetch_receipt_page(request, headers, form):
    response = request.post(
        f"{CABINET}/history.data", form=form, headers=headers,
        timeout=20_000, max_redirects=0, max_retries=0,
    )
    try:
        if not response.ok:
            raise CabinetError(f"История чеков недоступна (HTTP {response.status}).")
        try:
            rows = decode_data(response.text())["data"]["additionalReceiptsResponse"]
        except (ValueError, KeyError, IndexError, TypeError) as error:
            raise CabinetError("Изменился формат ответа истории X5.") from error
        if not isinstance(rows, list):
            raise CabinetError("История X5 не вернула список чеков.")
        return rows
    finally:
        response.dispose()


def store_receipts(db, receipts, timezone, categorize):
    with db.transaction(), db.cursor() as cursor:
        for receipt in receipts:
            receipt_id = receipt["rtlTxnId"]
            created = datetime.fromisoformat(receipt["created"])
            if created.tzinfo is None:
                created = created.replace(tzinfo=timezone)
            cursor.execute(
                """INSERT INTO receipts (id, created, store, event, state, paid)
                   VALUES (%s, %s, %s, %s, %s, %s)
                   ON CONFLICT (id) DO UPDATE SET
                     created=excluded.created, store=excluded.store, event=excluded.event,
                     state=excluded.state, paid=excluded.paid""",
                (receipt_id, created, receipt.get("nameTc"), receipt.get("eventType"),
                 receipt.get("state"), number(receipt.get("amountPromo"))),
            )
            cursor.execute("DELETE FROM receipt_items WHERE receipt_id=%s", (receipt_id,))
            cursor.executemany(
                """INSERT INTO receipt_items
                   (receipt_id, line, sku, name, category_code, spend_group, uom, quantity, paid)
                   VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)""",
                [(receipt_id, index, item.get("pluId"), item.get("name"),
                  item.get("categoryCode"), categorize(item.get("name"), item.get("categoryCode")),
                  item.get("weightUomCode"),
                  number(item.get("quantity")), number(item.get("priceItem")))
                 for index, item in enumerate(receipt.get("items") or [])],
            )
