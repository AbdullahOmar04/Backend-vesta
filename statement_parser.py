"""Arab Bank e-statement parser (from Documents/Projects/LLM/parser.py).

pdf bytes -> page texts -> clean lines -> transactions -> validation
"""
import io
import re
from datetime import datetime
from decimal import Decimal

import pdfplumber

HEADER_END = "MM/DD"                  # last line of the repeated page header
FOOTER_START = "5820/5600000 950545"  # first line of the repeated page footer

# balance, balance sign, amount, +/-, value date, first description line, optional posting date
ROW = re.compile(
    r"^([\d,]+\.\d{3})([+-]) ([\d,]+\.\d{3})([+-]) (\d{2}/\d{2}) (.*?)(?: (\d{2}/\d{2}))?$"
)


class UnsupportedStatement(Exception):
    """The PDF isn't an Arab Bank e-statement this parser understands."""


def to_dec(s: str) -> Decimal:
    return Decimal(s.replace(",", ""))


def signed(num: str, sign: str) -> Decimal:
    return to_dec(num) if sign == "+" else -to_dec(num)


# ---------- step 1: get the text ----------

def read_pages(pdf_bytes: bytes) -> list[str]:
    with pdfplumber.open(io.BytesIO(pdf_bytes)) as pdf:
        return [page.extract_text() or "" for page in pdf.pages]


# ---------- step 2: statement summary (from page 1) ----------

def parse_summary(first_page: str) -> dict:
    def grab(label):
        m = re.search(label + r" ([\d,]+\.\d{3})([+-–])", first_page)
        return signed(m[1], "-" if m[2] in "-–" else "+")

    def count(label):
        return int(re.search(label + r" (\d+)", first_page)[1])

    stmt_date = re.search(r"Date: (\d{4}/\d{2}/\d{2})", first_page)[1]
    return {
        "statement_date": stmt_date,
        "opening_balance": grab("Opening Balance"),
        "closing_balance": grab("Closing Balance"),
        "total_credit": grab("Total Credit"),
        "total_debit": -grab("Total Debit"),  # store as a positive number
        "credit_count": count("Credit Count"),
        "debit_count": count("Debit Count"),
    }


# ---------- step 3: strip header/footer, join all pages ----------

def clean_lines(pages: list[str]) -> list[str]:
    lines = []
    for page in pages:
        page_lines = page.replace("–", "-").split("\n")  # bank mixes en-dashes and hyphens
        start = page_lines.index(HEADER_END) + 1
        end = page_lines.index(FOOTER_START)
        lines.extend(page_lines[start:end])
    return lines


def is_noise(line: str) -> bool:
    return line.strip() == "2026" or "***" in line or "====" in line or "BALANCE B/F" in line


# ---------- step 4: lines -> transactions ----------

def to_iso(mm_dd: str, stmt_date: str) -> str:
    stmt = datetime.strptime(stmt_date, "%Y/%m/%d")
    month, day = map(int, mm_dd.split("/"))
    year = stmt.year - 1 if month > stmt.month else stmt.year  # Dec rows on a Jan statement
    return f"{year}-{month:02d}-{day:02d}"


def parse_transactions(lines: list[str], stmt_date: str) -> list[dict]:
    txns, current = [], None
    for line in lines:
        m = ROW.match(line)
        if m:
            current = {
                "balance_after": signed(m[1], m[2]),
                "amount": to_dec(m[3]),
                "direction": "credit" if m[4] == "+" else "debit",
                "value_date": to_iso(m[5], stmt_date),
                "raw": [m[6]],
            }
            txns.append(current)
        elif current and not is_noise(line):
            current["raw"].append(line)  # continuation line, even across pages
    for t in txns:
        t.update(classify(t["raw"]))
    return txns


# ---------- step 5: filter out what you want from the description ----------

def classify(raw: list[str]) -> dict:
    first, text = raw[0], "\n".join(raw)

    if first.startswith("VISA ELECTRON"):
        ts = re.search(r"(\d{2}/\d{2}/\d{2}) (\d{2})\.(\d{2})\.(\d{2})", text)
        return {
            "txn_type": "card_purchase",
            "merchant": re.sub(r"\d{6}$", "", raw[2]).strip(),  # drop terminal id glued to the name
            "reference": re.search(r"REF (\d+)", text)[1],
            "timestamp": (datetime.strptime(" ".join(ts.groups()), "%y/%m/%d %H %M %S").isoformat()
                          if ts else None),
        }
    if first.startswith("CliQ Transfer"):
        incoming = raw[1].startswith("In-")
        name = re.sub(r"^\d+\s+", "", raw[-1]).strip()  # some names have an id in front
        return {
            "txn_type": "cliq_in" if incoming else "cliq_out",
            "counterparty": name,
            "reference": raw[2].split()[0] if len(raw) > 2 else None,
        }
    if first.startswith("Arabi Mobile/Online"):
        m = re.search(r"(From|To) account ([\d-]+)", text)
        return {
            "txn_type": "own_account_transfer",  # not income or spending
            "counterparty": m[2] if m else None,
            "reference": first.split()[-1],
        }
    if first.startswith("ONLINE ATM DEPOSIT"):
        return {"txn_type": "atm_deposit", "reference": re.search(r"REF-(\d+)", text)[1]}
    if first.startswith("ATM CASH WITHDRAWAL"):
        return {"txn_type": "atm_withdrawal", "reference": re.search(r"REF (\d+)", text)[1]}
    if first.startswith("CASH CREDIT REV"):
        return {"txn_type": "reversal", "reference": first.split("REV-")[1]}  # matches the reversed purchase's REF
    return {"txn_type": "unknown"}  # new format -> send to the LLM later


# ---------- step 6: validate ----------

def validate(summary: dict, txns: list[dict]) -> list[str]:
    errors = []
    balance = summary["opening_balance"]
    for i, t in enumerate(txns):
        change = t["amount"] if t["direction"] == "credit" else -t["amount"]
        balance += change
        if balance != t["balance_after"]:
            errors.append(f"row {i}: expected balance {balance}, statement says {t['balance_after']}")
            balance = t["balance_after"]  # resync so one bad row doesn't flag every row after it

    credits = [t for t in txns if t["direction"] == "credit"]
    debits = [t for t in txns if t["direction"] == "debit"]
    checks = [
        ("closing balance", balance, summary["closing_balance"]),
        ("credit count", len(credits), summary["credit_count"]),
        ("debit count", len(debits), summary["debit_count"]),
        ("total credit", sum(t["amount"] for t in credits), summary["total_credit"]),
        ("total debit", sum(t["amount"] for t in debits), summary["total_debit"]),
    ]
    for name, got, expected in checks:
        if got != expected:
            errors.append(f"{name}: got {got}, expected {expected}")
    return errors


def parse_statement(pages: list[str]) -> dict:
    summary = parse_summary(pages[0])
    txns = parse_transactions(clean_lines(pages), summary["statement_date"])
    return {"summary": summary, "transactions": txns, "errors": validate(summary, txns)}


# ---------- for the API: bytes in, JSON-ready dict out ----------

def parse_statement_pdf(pdf_bytes: bytes) -> dict:
    """Parses an Arab Bank e-statement. Amounts become strings (3 decimals)
    so no precision is lost in JSON. Raises UnsupportedStatement when the PDF
    doesn't have this statement's layout."""
    try:
        parsed = parse_statement(read_pages(pdf_bytes))
    except Exception as e:
        # An unreadable PDF, or a missing header/footer line or summary
        # label: not this statement
        raise UnsupportedStatement(str(e)) from e

    def jsonable(d: dict) -> dict:
        return {k: (str(v) if isinstance(v, Decimal) else v) for k, v in d.items()}

    return {
        "summary": jsonable(parsed["summary"]),
        "transactions": [
            {**jsonable({k: v for k, v in t.items() if k != "raw"}), "description": " ".join(t["raw"])}
            for t in parsed["transactions"]
        ],
        "errors": parsed["errors"],
    }
