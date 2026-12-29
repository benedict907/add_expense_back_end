"""Decide who a transaction belongs to, learning from past months.

Signal cascade, strongest first. The first signal that clears its confidence
floor wins; nothing below MIN_CONFIDENCE is assigned at all, because a wrong
owner is worse than an empty one — the dashboard surfaces blanks loudly.

    1.00  the person set on this EMI plan
    1.00  manual rule for this exact merchant on this card
    0.85  manual rule for this merchant on any card
    0.75  same merchant, same card, in a previous statement
    0.70  EMI lineage: this EMI merchant was owned before
    0.60  same merchant on any card in a previous statement
"""

from . import normalize

MANUAL = "MANUAL"
MERCHANT_RULE = "MERCHANT_RULE"
EMI_PLAN = "EMI_PLAN"
PREVIOUS_TRANSACTION = "PREVIOUS_TRANSACTION"
UNKNOWN = "UNKNOWN"

MIN_CONFIDENCE = 0.6

CONF_CARD_RULE = 1.0
CONF_GLOBAL_RULE = 0.85
CONF_PREV_SAME_CARD = 0.75
CONF_PREV_EMI = 0.7
CONF_PREV_ANY_CARD = 0.6


def emi_plan_key(statement_month: str, number, tenure):
    """Identify an EMI plan on a card by its tenure and first instalment's month.

    Instalment 3/12 on the August statement started in June, and so did 4/12 on
    September's — the key holds even when the bank prints the merchant
    differently each month. Mirrors buildEmiPlans in the front end.
    """
    if not number or not tenure:
        return None
    year, month = (int(part) for part in statement_month.split("-"))
    index = year * 12 + (month - 1) - (int(number) - 1)
    return f"{int(tenure)}_{index // 12:04d}-{index % 12 + 1:02d}"


class OwnerIndex:
    """Everything needed to resolve owners, loaded once per sync.

    rules:    {cardId: {normalizedMerchant: {ownerId, confidence, updatedAt}}}
              plus the pseudo-card "*" for cross-card rules.
    history:  [{cardId, merchant, ownerId, isEMI, statementMonth}, ...]
    emi_owners: {cardId: {emi_plan_key: {ownerId, updatedAt}}}
    """

    def __init__(self, rules: dict, history: list, owners: dict, emi_owners: dict = None):
        self.rules = rules or {}
        self.emi_owners = emi_owners or {}
        self.owners = owners or {}
        self._by_card = {}
        self._by_merchant = {}
        self._emi_by_merchant = {}
        for row in history or []:
            owner_id = row.get("ownerId")
            merchant = row.get("merchant")
            if not owner_id or not merchant:
                continue
            self._by_card.setdefault((row.get("cardId"), merchant), []).append(row)
            self._by_merchant.setdefault(merchant, []).append(row)
            if row.get("isEMI"):
                self._emi_by_merchant.setdefault(merchant, []).append(row)

    def owner_name(self, owner_id: str) -> str:
        entry = self.owners.get(owner_id) or {}
        return entry.get("name", "")

    @staticmethod
    def _latest(rows):
        """Most recent assignment wins, so a corrected owner supersedes."""
        return max(rows, key=lambda r: r.get("statementMonth", ""))

    def _rule(self, card_id: str, merchant: str):
        entry = (self.rules.get(card_id) or {}).get(merchant)
        if entry and entry.get("ownerId"):
            return entry
        return None

    def emi_plan_owners(self, card_id: str, statement_month: str, txns) -> dict:
        """{position in `txns`: owner} for rows of EMI plans with a set owner.

        Rows printing their own n/N match their plan directly. An interest row
        without one (SBI's "INTEREST ON EMI") takes the owner only when every
        plan it could belong to has that same owner.
        """
        plans = self.emi_owners.get(card_id) or {}
        if not plans:
            return {}

        keys = {}
        instalments, with_interest = {}, set()
        for i, txn in enumerate(txns):
            if not txn.isEMI or txn.transactionType not in ("EMI", "INTEREST"):
                continue
            key = emi_plan_key(statement_month, txn.emiNumber, txn.emiTenure)
            keys[i] = key
            if key and txn.transactionType == "EMI":
                instalments[key] = instalments.get(key, 0) + 1
            elif key:
                with_interest.add(key)

        def owner_of(key):
            # Two plans with the same start and tenure cannot be told apart.
            if instalments.get(key, 0) > 1:
                return None
            return (plans.get(key) or {}).get("ownerId")

        open_owners = {owner_of(key) for key in instalments if key not in with_interest}
        shared = open_owners.pop() if len(open_owners) == 1 else None

        found = {}
        for i, key in keys.items():
            if key:
                owner_id = owner_of(key)
            else:
                owner_id = shared if txns[i].transactionType == "INTEREST" else None
            if owner_id:
                found[i] = self._result(owner_id, EMI_PLAN, 1.0)
        return found

    def resolve(self, card_id: str, merchant: str, is_emi: bool) -> dict:
        """Return {ownerId, ownerName, ownerSource, confidence}."""
        if merchant:
            rule = self._rule(card_id, merchant)
            if rule:
                return self._result(rule["ownerId"], MERCHANT_RULE, CONF_CARD_RULE)

            global_rule = self._rule("*", merchant)
            if global_rule:
                return self._result(global_rule["ownerId"], MERCHANT_RULE, CONF_GLOBAL_RULE)

            same_card = self._by_card.get((card_id, merchant))
            if same_card:
                row = self._latest(same_card)
                return self._result(row["ownerId"], PREVIOUS_TRANSACTION, CONF_PREV_SAME_CARD)

            if is_emi:
                emi_rows = self._emi_by_merchant.get(merchant)
                if emi_rows:
                    row = self._latest(emi_rows)
                    return self._result(row["ownerId"], PREVIOUS_TRANSACTION, CONF_PREV_EMI)

            any_card = self._by_merchant.get(merchant)
            if any_card:
                row = self._latest(any_card)
                return self._result(row["ownerId"], PREVIOUS_TRANSACTION, CONF_PREV_ANY_CARD)

        return {
            "ownerId": None,
            "ownerName": "",
            "ownerSource": UNKNOWN,
            "confidence": 0.0,
        }

    def _result(self, owner_id: str, source: str, confidence: float) -> dict:
        if confidence < MIN_CONFIDENCE:
            return {
                "ownerId": None,
                "ownerName": "",
                "ownerSource": UNKNOWN,
                "confidence": confidence,
            }
        return {
            "ownerId": owner_id,
            "ownerName": self.owner_name(owner_id),
            "ownerSource": source,
            "confidence": confidence,
        }


def rule_update(card_id: str, description: str, owner_id: str, now_ms: int) -> tuple:
    """Build the ownerRules entry written when the user assigns manually.

    Returns (cardId, normalizedMerchant, payload). Confidence is 1.0 because a
    human said so; a later manual change simply overwrites it.
    """
    merchant = normalize.normalize_merchant(description)
    payload = {
        "ownerId": owner_id,
        "confidence": 1.0,
        "updatedAt": now_ms,
        "source": MANUAL,
    }
    return card_id, merchant, payload
