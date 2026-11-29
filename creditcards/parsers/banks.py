"""Per-bank parsers, written against real statements.

Each class encodes only what that issuer's PDF actually does differently. Verify
any change with `GET /credit-cards/debug/extract?cardId=<id>&month=<YYYY-MM>`,
which prints the extracted lines and what was recognised, and writes nothing.
"""

import re

from .base import (
    CREDIT,
    EMI,
    FEE,
    INTEREST,
    MONEY_RE,
    PAYMENT,
    PURCHASE,
    REFUND,
    SIGNED_MONEY_RE,
    SPEND_TYPES,
    BaseParser,
    parse_signed_money,
)


class GenericParser(BaseParser):
    key = "generic"
    bank = "Generic"


class KotakParser(BaseParser):
    """Kotak Cashback+.

    Cleanest of the four: one row per line, `Cr` marks credits, and a Spends
    Category column sits between description and amount — the same categories
    the spreadsheet uses, so it is captured rather than discarded.
    """

    key = "kotak"
    bank = "Kotak Mahindra Bank"

    CREDIT_MARKERS = {"cr"}
    CATEGORY_WORDS = (
        "Grocery", "Fuel", "Restaurants", "Computer", "Apparels", "Utilities",
        "Entertainment", "Travel", "Health", "Education", "Insurance",
        "Jewellery", "Departmental Stores", "Electronics", "Services",
        "Hotels", "Others",
    )
    # Section headings carry the type when the wording alone is ambiguous.
    SECTION_TYPES = (
        (re.compile(r"^Payments and Other Credits\s*$", re.I), CREDIT),
        (re.compile(r"^Purchases made in this cycle", re.I), PURCHASE),
        (re.compile(r"^EMI\s*&\s*Loans\s*$", re.I), EMI),
    )
    SKIP_LINE = re.compile(
        r"^(page \d|date\s+description|rewards summary|key updates|"
        r"important information|opening balance|to explore|need help|"
        r"increase credit limit)",
        re.I,
    )
    TXN_BLOCK_START = re.compile(r"^Transactions Details from", re.I)

    def extracted_for_reconcile(self, statement):
        """Kotak's "Purchases made in this cycle" is a net figure.

        It folds in everything booked against an EMI this cycle — principal,
        interest and the one-off conversion fee — and nets off credits: fuel
        surcharge waivers, and the full reversal posted when a purchase is
        converted to EMI mid-cycle. Plain GST is excluded, since Kotak reports
        that separately under "Other fees & charges".
        """
        total = 0.0
        for txn in statement.transactions:
            emi_charge = txn.isEMI and txn.transactionType in (INTEREST, FEE)
            if txn.transactionType in (PURCHASE, EMI) or emi_charge:
                total += txn.amount
            elif txn.transactionType == CREDIT:
                total -= txn.amount
        return round(total, 2)


class ICICIParser(BaseParser):
    """ICICI (Amazon Pay and Sapphiro share this layout).

    Three quirks: headings render with doubled letters ("SSTTAATTEEMMEENNTT"),
    a reward-percentage badge can precede the date, and long descriptions wrap
    onto the next line — which is where the EMI progress marker "<17/24>" lives.
    """

    key = "icici"
    bank = "ICICI Bank"

    CREDIT_MARKERS = {"cr"}
    # A reward-category badge can sit in front of the date, either bare
    # ("100% 30/06/2026 …") or spelled out ("Apparel/Grocery-8% Others-85%
    # 22/06/2026 …"). Text from the page's side banner can also land in front
    # of a row ("B 25/09/2026 14236658090 …"). A row is a date followed by its
    # serial number, so strip whatever precedes that pair — and only that, so
    # ordinary descriptions are untouched.
    ROW_LEADING_NOISE = re.compile(
        r"^.*?(?=(?<!\d)\d{2}/\d{2}/\d{4}\s+\d{9,}\b)|^.*%\s*(?=\d{2}/\d{2}/\d{4}\b)"
    )
    # Reward-points column sits between description and amount.
    DESCRIPTION_TRAILING_NOISE = re.compile(r"\s+-?\d{1,4}$")
    # Each row opens with an 11-digit serial number.
    DESCRIPTION_LEADING_NOISE = re.compile(r"^\d{8,}\s+")
    TXN_BLOCK_START = re.compile(r"^SPENDS OVERVIEW|\bDate\s+Ser\.?\s*No", re.I)
    TXN_BLOCK_END = re.compile(r"^(# International Spends|EARNINGS)\s*$", re.I)
    ALLOW_CONTINUATION = True
    SUMMARY_LOOKAHEAD = 2
    SKIP_LINE = re.compile(
        r"^(page \d|date\s+ser\.?\s*no|spends overview|statement summary|"
        r"credit summary|earnings|important messages|# international|"
        # Masked card-number subheading between add-on cards ("6530XXXXXXXX8009"),
        # which would otherwise be read as a wrapped description.
        r"\d{4}X{4,}\d{4}\s*$)",
        re.I,
    )

    _DOUBLED = re.compile(r"\b(?:[A-Z]{2}){3,}\b")

    # "Previous Balance Purchases / Charges Cash Advances Payments / Credits"
    # prints all four labels on one line and all four figures on the next, in
    # that order. The generic SUMMARY_FIELDS matcher checks each label
    # independently and grabs whichever money comes first on the lookahead
    # line — correct for the first column only. Payments/Credits ends up
    # reading the same figure as Previous Balance (both grab the line's first
    # number), so read this line positionally instead.
    _FOUR_VALUE_SUMMARY_LABELS = re.compile(
        r"previous\s+balance\s+purchases\s*/\s*charges\s+cash\s+advances\s+"
        r"payments\s*/\s*credits",
        re.I,
    )

    def parse_summary(self, lines, statement):
        super().parse_summary(lines, statement)
        self._four_value_summary_line(lines, statement)

    def _four_value_summary_line(self, lines, statement):
        for index, line in enumerate(lines):
            if not self._FOUR_VALUE_SUMMARY_LABELS.search(line):
                continue
            for nxt in lines[index + 1: index + 3]:
                if len(MONEY_RE.findall(nxt)) != 4:
                    continue
                values = [
                    parse_signed_money(m.group(0))
                    for m in SIGNED_MONEY_RE.finditer(nxt)
                    if m.group("num") and ("," in m.group("num") or "." in m.group("num"))
                ]
                if len(values) == 4:
                    previous, purchases, _cash_advances, payments = values
                    statement.previousBalance = self.summary_value("previousBalance", previous)
                    statement.purchases = self.summary_value("purchases", purchases)
                    statement.paymentsCredits = self.summary_value("paymentsCredits", payments)
                    return
            return

    def reconcile(self, statement):
        """ICICI prints no purchases subtotal, only Total Amount Due.

        Total Amount Due = previous balance + this cycle's charges (purchases,
        EMI principal, interest and tax) − payments − credits (refunds,
        reversals, cashback). When the previous balance is printed, the full
        equation is used: a credit can settle part of the previous bill
        alongside a short payment, and assuming the previous balance was
        cleared would take that credit off twice. Without it, fall back to
        charges − credits, which holds when the last bill was paid in full.
        """
        charges = sum(
            t.amount for t in statement.transactions if t.transactionType in SPEND_TYPES
        )
        credited = sum(
            t.amount
            for t in statement.transactions
            if t.transactionType in (CREDIT, REFUND)
        )
        extracted = charges - credited
        if statement.previousBalance is not None:
            paid = sum(
                t.amount for t in statement.transactions if t.transactionType == PAYMENT
            )
            extracted += statement.previousBalance - paid
        extracted = round(extracted, 2)
        statement.extractedTotal = extracted
        if statement.totalAmount is None:
            statement.reconciliation = "UNKNOWN"
            return
        statement.expectedTotal = statement.totalAmount
        statement.difference = round(statement.totalAmount - extracted, 2)
        statement.reconciliation = (
            "RECONCILED"
            if abs(statement.difference) <= self.RECONCILE_TOLERANCE
            else "MISMATCH"
        )

    # A fake-bold row extracts with every glyph doubled — "2255//0099//22002266"
    # for 25/09/2026. Extraction dedupes overlapping glyphs, so this only fires
    # when the two copies sit too far apart for that to catch.
    _DOUBLED_DATE = re.compile(r"(\d)\1(\d)\2//(\d)\3(\d)\4//")

    # The fake-bold amount column paints its second copy in a font whose digits
    # extract as letters (B=1 … J=9, K=0), interleaved with stray digits from
    # the first copy: "F4G7,4J3C7F..5K0K" is 56,925.00, "0K..0K0K" is 0.00.
    _CIPHER_AMOUNT = re.compile(r"^(?=.*[B-K])(?=.*\d)[0-9B-K.,]+$")
    _CIPHER_DIGITS = str.maketrans("BCDEFGHIJK", "1234567890")

    def preprocess(self, lines: list) -> list:
        """Collapse ICICI's doubled glyphs so labels and rows match.

        "SSTTAATTEEMMEENNTT DDAATTEE" -> "STATEMENT DATE".
        """
        out = []
        for line in lines:
            if self._DOUBLED_DATE.search(line):
                line = self._undouble_row(line)
            elif self._DOUBLED.search(line):
                line = self._undouble(line)
            out.append(self._decode_amount(line))
        return out

    def _decode_amount(self, line: str) -> str:
        """Read a ciphered amount back at the end of a dated row."""
        if not re.match(r"\d{2}/\d{2}/\d{4}\b", line):
            return line
        words = line.split(" ")
        # The amount is last, or just before a trailing CR marker.
        index = len(words) - 2 if len(words) > 1 and words[-1].upper() == "CR" else len(words) - 1
        if not self._CIPHER_AMOUNT.match(words[index]):
            return line
        decoded = re.sub(r"\d", "", words[index]).translate(self._CIPHER_DIGITS)
        words[index] = re.sub(r"([.,])\1+", r"\1", decoded)
        return " ".join(words)

    @staticmethod
    def _undouble_row(line: str) -> str:
        # Every token of a doubled row is doubled, digits and punctuation
        # included; one that is not ("DREAMPLUG", odd length) is left alone.
        out = []
        for word in line.split(" "):
            if len(word) >= 2 and len(word) % 2 == 0 and word[0::2] == word[1::2]:
                word = word[0::2]
            out.append(word)
        return " ".join(out)

    @staticmethod
    def _undouble(line: str) -> str:
        out = []
        for word in line.split(" "):
            if len(word) >= 6 and word.isalpha() and word.isupper():
                halves = word[0::2], word[1::2]
                if halves[0] == halves[1]:
                    word = halves[0]
            out.append(word)
        return " ".join(out)


class HDFCParser(BaseParser):
    """Swiggy HDFC Bank.

    The rupee glyph extracts as a bare "C" before the amount, credits are marked
    by a "+" *before* it, and every row ends with a Purchase-Indicator bullet.
    """

    key = "hdfc"
    bank = "HDFC Bank"

    # Trailing PI bullet ("l") and any stray marks after the amount.
    ROW_TRAILING_NOISE = re.compile(r"\s+[l|•]\s*$")
    # Rows open with "| HH:MM" after the date.
    DESCRIPTION_LEADING_NOISE = re.compile(r"^\|?\s*\d{2}:\d{2}\s*")
    # The rupee glyph extracts as "C"; a "+" before it marks a credit.
    DESCRIPTION_TRAILING_NOISE = re.compile(r"\s*\+?\s*C\s*$")
    TXN_BLOCK_START = re.compile(r"^Domestic Transactions\s*$", re.I)
    TXN_BLOCK_END = re.compile(r"^(Offers on your card|Cash Back Summary)\s*$", re.I)
    SKIP_LINE = re.compile(
        r"^(page \d|date & time|domestic transactions|international transactions|"
        r"important information|benefits on your card|your card control|"
        r"cash back summary|offers on your card|sr no)",
        re.I,
    )

    # Summary figures print on one line under wrapped headings, in this order.
    _SUMMARY_ROW = re.compile(
        r"^\s*C?(?P<prev>[\d,]+\.\d{2})\s+C?(?P<pay>[\d,]+\.\d{2})\s*\+\s*"
        r"C?(?P<purch>[\d,]+\.\d{2})\s*\+\s*C?(?P<fin>[\d,]+\.\d{2})\s*=?\s*$"
    )
    _TOTAL_ROW = re.compile(r"^\s*_\s*C(?P<total>[\d,]+\.\d{2})\s*$")

    def is_credit(self, before: str, marker: str) -> bool:
        # "... + C 3,589.00" is a credit; "... C 336.00" is a debit.
        return bool(re.search(r"\+\s*C?\s*$", before.strip()))

    def parse_summary(self, lines, statement):
        super().parse_summary(lines, statement)
        for line in lines:
            row = self._SUMMARY_ROW.match(line)
            if row:
                statement.previousBalance = float(row.group("prev").replace(",", ""))
                statement.paymentsCredits = float(row.group("pay").replace(",", ""))
                statement.purchases = float(row.group("purch").replace(",", ""))
                statement.feesInterest = float(row.group("fin").replace(",", ""))
                continue
            total = self._TOTAL_ROW.match(line)
            if total and statement.totalAmount is None:
                statement.totalAmount = float(total.group("total").replace(",", ""))


class AxisParser(BaseParser):
    key = "axis"
    bank = "Axis Bank"

    SKIP_LINE = re.compile(
        r"^(page \d|date\s+transaction|transaction details|edge reward|"
        r"statement summary)",
        re.I,
    )


class SBIParser(BaseParser):
    """BPCL SBI Card OCTANE.

    Single-letter markers (C credit, D debit, M monthly instalment, T temporary
    credit), dates as "30 Jun 26", tax sub-rows printed without a date, and a
    positional ACCOUNT SUMMARY grid whose five figures sit on one line under
    their headings.
    """

    key = "sbi"
    bank = "SBI Cards"

    CREDIT_MARKERS = {"c", "cr", "t"}
    ALLOW_DATELESS_ROWS = True
    SUMMARY_LOOKAHEAD = 2
    SKIP_LINE = re.compile(
        r"^(page \d|date\s+transaction|account summary|shop & smile|"
        r"savings and benefits|value added services|important (messages|notes|information)|"
        r"transactions highlighted|c=credit|gstin of sbi|place of supply|"
        r"treatment of emi|w\.e\.f)",
        re.I,
    )

    # The five figures under ACCOUNT SUMMARY, in printed order.
    _SUMMARY_ORDER = (
        "previousBalance",
        "paymentsCredits",
        "purchases",
        "feesInterest",
        # Account-level outstanding. Not the same thing as total amount due:
        # it still holds EMI principal that has not been billed yet.
        "totalOutstanding",
    )
    # Five money values on one line. Not every column is comma-grouped — the
    # fee column is often small ("100.29") — so plain decimals count too. A
    # balance column can carry a sign ("-1,234.00", "(1,234.00)", "1,234.00 Cr").
    _GRID_VALUE = r"(?:[-−]|\()?[\d,]+\.\d{2}\)?(?:\s?cr\b)?"
    _FIVE_MONEY = re.compile(
        rf"^\s*(?:{_GRID_VALUE}\s+){{4}}{_GRID_VALUE}\s*$", re.I
    )
    # FP EMI's amount is the whole instalment; the interest inside it is also
    # billed on its own "INTEREST ON EMI" row. Evidence from real statements:
    # FP EMI 10/12, 11/12, 12/12 all bill 2,381.88 while the interest row falls
    # 126.34 → 84.99 → 42.85, and Total Outstanding − Total Amount Due equals
    # the principal (instalment − interest) of the instalments still to come.
    EMI_INSTALMENT_INCLUDES_INTEREST = True
    TXN_BLOCK_START = re.compile(r"^Date\s+Transaction Details\s+Amount", re.I)
    TXN_BLOCK_END = re.compile(r"^Transactions highlighted in grey", re.I)

    def parse_summary(self, lines, statement):
        super().parse_summary(lines, statement)
        self._account_summary_grid(lines, statement)

    def _account_summary_grid(self, lines, statement):
        """Read the five-figure ACCOUNT SUMMARY row positionally.

        More reliable than label matching here: SBI's headings wrap across three
        lines, so no label sits on the same line as its value.
        """
        try:
            start = next(
                i for i, line in enumerate(lines) if line.strip().upper() == "ACCOUNT SUMMARY"
            )
        except StopIteration:
            return
        for line in lines[start: start + 8]:
            if not self._FIVE_MONEY.match(line):
                continue
            values = [
                parse_signed_money(m.group(0))
                for m in re.finditer(self._GRID_VALUE, line, re.I)
            ]
            for attr, value in zip(self._SUMMARY_ORDER, values):
                if attr and value is not None:
                    setattr(statement, attr, self.summary_value(attr, value))
            return

    def classify(self, description, is_credit, section_type=None):
        # "PAYMENT RECEIVED 000000000DKT50PM1OBQAWG" is a payment, not a credit,
        # and SBI marks it with the same "C" it uses for reward credits.
        if is_credit and re.search(r"payment received", description, re.I):
            return PAYMENT
        return super().classify(description, is_credit, section_type)
