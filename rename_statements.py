#!/usr/bin/env python3
"""Rename share-registry and managed-fund correspondence PDFs using an Ollama vision model.

Naming conventions:
  Shares:      {ASX}{HIN4}_FY{YYYY}_{Type}-{YYYYMMDD}.pdf   e.g. SUN8060_FY2024_Dividend-20240411.pdf
  Funds (BT):  {MGR}_FY{YYYY}_{Type}_{FUND}-{YYYYMMDD}.pdf  e.g. BT_FY2026_Tax_Statement_EUR-20260722.pdf

The date is the payment date for dividends, distributions, capital returns and
interest, otherwise the correspondence/issue date shown on the statement.
Files that cannot be read with sufficient confidence are left untouched.
"""

import argparse
import base64
import json
import re
import sys
from datetime import date as _date
from pathlib import Path

DEFAULT_HOST = "http://localhost:11434"
DEFAULT_MODEL = "gemma4:e4b"
DEFAULT_PAGES = 2
DEFAULT_DPI = 150
DEFAULT_MIN_CONFIDENCE = 0.7
OLLAMA_TIMEOUT = 600

PAYMENT_TYPES = {"dividend", "capital return", "distribution", "interest", "special dividend"}

CANONICAL_TYPES = {
    "dividend": "Dividend",
    "dividends": "Dividend",
    "dividend payment": "Dividend",
    "final dividend": "Dividend",
    "interim dividend": "Dividend",
    "special dividend": "Special Dividend",
    "capital return": "Capital Return",
    "return of capital": "Capital Return",
    "tax statement": "Tax Stmt",
    "tax stmt": "Tax Stmt",
    "annual tax statement": "Tax Stmt",
    "annual tax stmt": "Tax Stmt",
    "annual statement": "Annual Stmt",
    "annual stmt": "Annual Stmt",
    "annual report": "Annual Stmt",
    "periodic statement": "Periodic Statement",
    "periodic stmt": "Periodic Statement",
    "holding statement": "Periodic Statement",
    "quarterly statement": "Quarterly Stmt",
    "quarterly stmt": "Quarterly Stmt",
    "quarterly report": "Quarterly Stmt",
    "distribution": "Distribution",
    "distribution statement": "Distribution",
    "interest": "Interest",
    "interest payment": "Interest",
}

FUND_TYPE_OVERRIDES = {
    "Tax Stmt": "Tax Statement",
    "Annual Stmt": "Annual Statement",
    "Quarterly Stmt": "Quarterly Statement",
}

PROMPT = """You read Australian share registry and managed fund (mutual fund) correspondence \
PDFs: dividend statements, annual tax statements, distribution statements, periodic \
statements and similar. Examine the page images (and any supplied extracted text) and \
return ONLY a single JSON object with exactly these keys:

- "doc_kind": "share" for share registry statements identified by an ASX code and HIN, \
"fund" for managed fund statements, or "unknown"
- "fund_manager": short manager/publisher code for fund statements (e.g. "BT"), else null
- "asx_code": the ASX ticker as 3-4 letters/digits (e.g. "SUN"), else null
- "hin_last4": the last 4 digits of the HIN / holder number (e.g. "8060"), else null
- "fund_code": the short fund abbreviation or code printed on the statement (e.g. "EUR"), else null
- "fy": the financial year as an integer, e.g. 2024 for FY2024. Australian financial years \
run 1 July to 30 June. Use the financial year the document itself states or covers, NOT one \
derived from the payment date.
- "statement_type": the type of statement, e.g. "Dividend", "Capital Return", "Tax Stmt", \
"Annual Stmt", "Periodic Statement", "Quarterly Stmt", "Distribution", "Interest"
- "date": the payment date for dividends, distributions, capital returns and interest, \
otherwise the correspondence/issue date of the statement, as YYYYMMDD
- "confidence": a number between 0 and 1, your overall confidence that every populated \
field above is correct

Rules:
- Set any field you cannot see clearly to null instead of guessing.
- For a "fund" statement, "fund_code" is required; use the code or abbreviation the fund \
is identified by on the statement.
- For a "share" statement, both "asx_code" and "hin_last4" are required; HINs are often \
labelled "HIN", "Holder Number" or a 10-11 digit "Securityholder Reference Number" (use \
its last 4 digits).
- If the document is not share or fund correspondence, use doc_kind "unknown"."""

SHARE_NAME_RE = re.compile(r"^[A-Z0-9]{2,4}\d{4}_FY\d{4}_[A-Za-z]+(?:_[A-Za-z]+)*-\d{8}\.pdf$")
FUND_NAME_RE = re.compile(r"^[A-Z0-9]{2,8}_FY\d{4}_[A-Za-z]+(?:_[A-Za-z]+)*_[A-Z0-9]{2,8}-\d{8}\.pdf$")

def canonicalise_type(raw):
    if not raw:
        return None
    text = re.sub(r"\s+", " ", str(raw).strip()).rstrip(".")
    key = text.lower()
    if key in CANONICAL_TYPES:
        return CANONICAL_TYPES[key]
    words = [w if w.isupper() else w.capitalize() for w in text.split(" ")]
    return " ".join(words)


def is_payment_type(statement_type):
    return bool(statement_type) and statement_type.lower().rstrip(".") in PAYMENT_TYPES


def valid_date(s):
    if not isinstance(s, str) or not re.fullmatch(r"\d{8}", s):
        return False
    try:
        _date(int(s[0:4]), int(s[4:6]), int(s[6:8]))
        return True
    except ValueError:
        return False


def derive_fy_from_date(yyyymmdd):
    year, month = int(yyyymmdd[0:4]), int(yyyymmdd[4:6])
    return year + 1 if month >= 7 else year


def sanitise_component(text, allow_space=False):
    cleaned = re.sub(r"[^A-Za-z0-9 -]+", " ", str(text)).strip()
    if allow_space:
        return re.sub(r"\s+", "_", cleaned)
    return cleaned.replace(" ", "_")


def build_share_name(meta):
    return "{code}{hin}_FY{fy}_{stype}-{dt}.pdf".format(
        code=meta["asx_code"].upper(),
        hin=meta["hin_last4"],
        fy=meta["fy"],
        stype=sanitise_component(meta["statement_type"]),
        dt=meta["date"],
    )


def build_fund_name(meta):
    stype = FUND_TYPE_OVERRIDES.get(meta["statement_type"], meta["statement_type"])
    return "{mgr}_FY{fy}_{stype}_{fund}-{dt}.pdf".format(
        mgr=sanitise_component(meta.get("fund_manager") or "BT"),
        fy=meta["fy"],
        stype=sanitise_component(stype),
        fund=sanitise_component(meta["fund_code"]),
        dt=meta["date"],
    )


def validate_metadata(meta, min_confidence):
    """Return (clean_metadata, [problems]). clean_metadata is None when invalid."""
    if not isinstance(meta, dict):
        return None, ["model did not return a JSON object"]
    problems = []
    kind = meta.get("doc_kind")
    if kind not in ("share", "fund"):
        return None, ["document not recognised as share or fund correspondence"]

    try:
        confidence = float(meta.get("confidence", 0))
    except (TypeError, ValueError):
        confidence = 0.0
    if confidence < min_confidence:
        problems.append("model confidence %.2f below threshold %.2f" % (confidence, min_confidence))

    clean = {"doc_kind": kind, "confidence": confidence}

    fy = meta.get("fy")
    if isinstance(fy, str) and fy.isdigit():
        fy = int(fy)
    if not isinstance(fy, int) or not 1990 <= fy <= 2100:
        fy = None
    clean["fy"] = fy

    dt = meta.get("date")
    dt = str(dt).strip() if dt is not None else None
    if not valid_date(dt):
        problems.append("missing or invalid payment/correspondence date")
        dt = None
    clean["date"] = dt

    stype = canonicalise_type(meta.get("statement_type"))
    if not stype:
        problems.append("missing statement type")
    clean["statement_type"] = stype

    if kind == "share":
        code = str(meta.get("asx_code") or "").strip().upper()
        if not re.fullmatch(r"[A-Z0-9]{3,4}", code):
            problems.append("missing or invalid ASX code")
        hin = str(meta.get("hin_last4") or "").strip()
        if not re.fullmatch(r"\d{4}", hin):
            problems.append("missing or invalid last 4 digits of HIN")
        clean["asx_code"], clean["hin_last4"], clean["fund_code"] = code, hin, None
    else:
        fund_code = str(meta.get("fund_code") or "").strip().upper()
        if not re.fullmatch(r"[A-Z0-9]{2,8}", fund_code):
            problems.append("missing or invalid fund code")
        mgr = str(meta.get("fund_manager") or "BT").strip().upper()
        mgr = re.sub(r"[^A-Z0-9]", "", mgr) or "BT"
        clean["asx_code"], clean["hin_last4"] = None, None
        clean["fund_code"], clean["fund_manager"] = fund_code, mgr

    if fy is None and dt is not None and is_payment_type(stype):
        clean["fy"] = derive_fy_from_date(dt)
    elif fy is None:
        problems.append("missing or invalid financial year")
    if clean["fy"] is not None and dt is not None and is_payment_type(stype):
        expected = derive_fy_from_date(dt)
        if clean["fy"] != expected:
            problems.append(
                "FY%d inconsistent with payment date %s (expected FY%d)" % (clean["fy"], dt, expected)
            )

    if problems:
        return None, problems
    return clean, []


def build_target_name(clean):
    if clean["doc_kind"] == "share":
        return build_share_name(clean)
    return build_fund_name(clean)


def resolve_collision(folder, target, source):
    if target == source.name:
        return target
    candidate = target
    n = 2
    while (folder / candidate).exists():
        stem, ext = target.rsplit(".", 1)
        candidate = "%s-%d.%s" % (stem, n, ext)
        n += 1
    return candidate


def render_pdf(path, max_pages, dpi):
    """Return (images_b64, extracted_text). Raises on unreadable PDFs."""
    try:
        import pymupdf as fitz
    except ImportError:
        import fitz

    with fitz.open(path) as doc:
        images = []
        texts = []
        for i in range(min(max_pages, doc.page_count)):
            pix = doc[i].get_pixmap(dpi=dpi)
            images.append(base64.b64encode(pix.tobytes("png")).decode("ascii"))
            texts.append(doc[i].get_text())
        text = "\n".join(texts).strip()
        if len(text) > 4000:
            text = text[:4000]
        return images, text


def ask_ollama(host, model, images, text_hint):
    import requests

    content = PROMPT
    if text_hint:
        content += "\n\nText extracted from the PDF (may be partial or empty):\n" + text_hint
    payload = {
        "model": model,
        "messages": [{"role": "user", "content": content, "images": images}],
        "stream": False,
        "format": "json",
        "options": {"temperature": 0},
    }
    resp = requests.post(host.rstrip("/") + "/api/chat", json=payload, timeout=OLLAMA_TIMEOUT)
    resp.raise_for_status()
    body = resp.json()
    raw = body.get("message", {}).get("content", "")
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        raise RuntimeError("model returned non-JSON output: %.200s" % raw)


def already_named(name):
    return bool(SHARE_NAME_RE.fullmatch(name) or FUND_NAME_RE.fullmatch(name))


def collect_pdfs(folder, recursive):
    if recursive:
        return sorted(p for p in folder.rglob("*.pdf") if p.is_file())
    return sorted(p for p in folder.glob("*.pdf") if p.is_file())


def process_folder(folder, args):
    pdfs = collect_pdfs(folder, args.recursive)
    if not pdfs:
        print("No PDF files found in %s" % folder)
        return
    print("Found %d PDF(s) in %s (model: %s%s)" % (len(pdfs), folder, args.model,
                                                   ", DRY RUN" if args.dry_run else ""))
    renamed = skipped = failed = 0
    for pdf in pdfs:
        if already_named(pdf.name):
            print("SKIP  %s (already follows the naming convention)" % pdf.name)
            continue
        try:
            images, text_hint = render_pdf(pdf, args.pages, args.dpi)
            meta = ask_ollama(args.host, args.model, images, text_hint)
            clean, problems = validate_metadata(meta, args.min_confidence)
        except Exception as exc:
            failed += 1
            print("ERROR %s: %s" % (pdf.name, exc))
            continue
        if clean is None:
            skipped += 1
            print("SKIP  %s (left untouched: %s)" % (pdf.name, "; ".join(problems)))
            continue
        target = build_target_name(clean)
        target = resolve_collision(folder, target, pdf)
        if target == pdf.name:
            print("OK    %s (already correctly named)" % pdf.name)
            continue
        if args.dry_run:
            print("WOULD RENAME  %s -> %s" % (pdf.name, target))
            renamed += 1
            continue
        pdf.rename(folder / target)
        renamed += 1
        print("OK    %s -> %s" % (pdf.name, target))
    print("Done: %d renamed%s, %d skipped, %d errors" % (
        renamed, " (dry run)" if args.dry_run else "", skipped, failed))


def parse_args(argv=None):
    parser = argparse.ArgumentParser(
        description="Rename share/fund correspondence PDFs using an Ollama vision model.")
    parser.add_argument("folder", type=Path, help="folder containing the PDFs to rename")
    parser.add_argument("--model", default=DEFAULT_MODEL,
                        help="Ollama vision model tag (default: %(default)s). "
                             "Use a vision-capable model, e.g. gemma3:4b or gemma3:12b.")
    parser.add_argument("--host", default=DEFAULT_HOST,
                        help="Ollama base URL (default: %(default)s)")
    parser.add_argument("--pages", type=int, default=DEFAULT_PAGES,
                        help="number of leading PDF pages to send (default: %(default)s)")
    parser.add_argument("--dpi", type=int, default=DEFAULT_DPI,
                        help="render resolution (default: %(default)s)")
    parser.add_argument("--min-confidence", type=float, default=DEFAULT_MIN_CONFIDENCE,
                        help="minimum model confidence 0-1 to allow a rename (default: %(default)s)")
    parser.add_argument("--recursive", action="store_true", help="process subfolders too")
    parser.add_argument("--dry-run", action="store_true",
                        help="show planned renames without changing any files")
    args = parser.parse_args(argv)
    if not args.folder.is_dir():
        parser.error("not a directory: %s" % args.folder)
    if not 0 <= args.min_confidence <= 1:
        parser.error("--min-confidence must be between 0 and 1")
    return args


def main(argv=None):
    args = parse_args(argv)
    process_folder(args.folder, args)
    return 0


if __name__ == "__main__":
    sys.exit(main())
