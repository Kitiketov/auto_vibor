import json
import re
from collections import defaultdict
from decimal import Decimal
from pathlib import Path

from x5 import CabinetError, normalize


class SpendRules:
    def __init__(self, path):
        source = json.loads(Path(path).read_text(encoding="utf-8-sig"))
        self.rules = []
        for rule in source:
            self.rules.append({
                "group": rule["group"],
                "codes": set(rule.get("codes", [])),
                "items": re.compile("|".join(rule["items"])),
                "exclude": re.compile("|".join(rule["exclude"])) if rule.get("exclude") else None,
                "offers": re.compile("|".join(rule["offers"])),
            })

    def categorize(self, name, code):
        name = normalize(name or "")
        for rule in self.rules:
            if code in rule["codes"]:
                return rule["group"]
        for rule in self.rules:
            if rule["items"].search(name) and not (rule["exclude"] and rule["exclude"].search(name)):
                return rule["group"]
        return None

    def offer_group(self, name):
        groups = [rule["group"] for rule in self.rules if rule["offers"].search(normalize(name))]
        return groups[0] if len(groups) == 1 else None


def rank_offers(offers, spending, rules, months, limit):
    best = {}
    for offer in offers:
        rate = offer.get("cashbackVirtual")
        group = rules.offer_group(offer["name"])
        historical = spending.get(group, Decimal(0))
        if group is None or not offer.get("goodsGroupUID") or offer.get("secret") or not rate or historical <= 0:
            continue
        cashback = historical * Decimal(str(rate)) / (100 * months)
        candidate = {
            "id": offer["goodsGroupUID"],
            "name": offer["name"],
            "group": group,
            "cashback_percent": rate,
            "historical_spend": float(historical),
            "estimated_monthly_cashback": float(round(cashback, 2)),
        }
        # Two offers mapped to one group would double-count the same spending.
        if group not in best or candidate["estimated_monthly_cashback"] > best[group]["estimated_monthly_cashback"]:
            best[group] = candidate
    return sorted(
        best.values(), key=lambda row: (-row["estimated_monthly_cashback"], row["name"]),
    )[:limit]


def historical_spending(db, start, end):
    by_store = defaultdict(dict)
    rows = db.execute(
        """SELECT store, spend_group, sum(paid) FROM purchase_items
           WHERE created >= %s AND created < %s AND paid IS NOT NULL GROUP BY store, spend_group""",
        (start, end),
    )
    for store, group, amount in rows:
        store = {"VK": "D", "SL": "D"}.get(store, store)
        by_store[store][group] = by_store[store].get(group, Decimal(0)) + amount
    return by_store


def read_offer_plan(page):
    page.wait_for_function(
        """() => Object.values(window.__reactRouterDataRouter?.state?.loaderData ?? {})
            .some(row => row?.availableCategoriesResponseV1 && row?.selectedCategoriesResponseV1)"""
    )
    data = page.evaluate("""() => {
        const row = Object.values(window.__reactRouterDataRouter.state.loaderData)
            .find(item => item?.availableCategoriesResponseV1 && item?.selectedCategoriesResponseV1);
        const available = row.availableCategoriesResponseV1.data;
        const selected = row.selectedCategoriesResponseV1.data;
        return Object.fromEntries(['D', 'S'].filter(code => selected?.[code]).map(code => [
            code, {offers: (available?.[code] ?? []).map(
                ({name, goodsGroupUID, cashbackVirtual, secret}) => ({name, goodsGroupUID, cashbackVirtual, secret})),
                saved: (selected[code].category ?? []).map(({name, goodsGroupUID}) => ({name, goodsGroupUID})),
                limit: selected[code].countCategory,
                free: selected[code].countFactCategory}
        ]));
    }""")
    if not data:
        raise CabinetError("Кабинет не вернул данные о доступных сетях.")
    return data
