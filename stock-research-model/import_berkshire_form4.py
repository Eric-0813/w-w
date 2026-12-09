"""Archive SEC Form 4 and Form 5 transactions reported by Buffett or Berkshire."""
import argparse
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import date
from decimal import Decimal, InvalidOperation
import json
import os
from pathlib import Path
import re
from tempfile import NamedTemporaryFile
from threading import Lock
import time
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen
from xml.etree import ElementTree


OWNERS = {"315090": "Warren E. Buffett", "1067983": "Berkshire Hathaway Inc."}
ARCHIVES = "https://www.sec.gov/Archives/edgar/data"
SUBMISSIONS = "https://data.sec.gov/submissions"
OUTPUT = Path(__file__).resolve().with_name("伯克希尔Form4.json")
FORMS = {"4", "4/A", "5", "5/A"}
# The Form 4 index has six pre-XML filings. These table rows were transcribed
# from their SEC full-submission texts, including the acquisition-type codes.
LEGACY_DOCUMENTS = {
    "0000898430-00-002302": ("1067983", "54182", "Justin Industries, Inc.", "JSTN", [
        ("Common Stock", "J", False, "2000-07-25", 24_737_927, 22, "A", "D", None, "Tender of shares in a change of control"),
        ("Common Stock", "J", False, "2000-08-01", 1_053_702, 22, "A", "D", None, "Acquisition pursuant to a merger"),
    ]),
    "0001181431-02-001000": ("315090", "21344", "The Coca-Cola Company", "KO", [
        ("Phantom Stock Units", "A", True, "2002-10-01", 688.9412, 49.175, "A", "D", None, ""),
    ]),
    "0001181431-02-003161": ("315090", "21344", "The Coca-Cola Company", "KO", [
        ("Phantom Stock Units", "A", True, "2002-12-16", 745.2396, 45.645, "A", "D", None, ""),
    ]),
    "0000950150-03-000137": ("315090", "41499", "The Gillette Company", "G", [
        ("Director Stock Option (right to buy)", "A", True, "2002-05-20", 5000, None, "A", "D", 36.41, ""),
        ("Phantom Stock Units", "A", True, "2003-01-31", 1351.35, 29.60, "A", "D", 0, ""),
    ]),
    "0000950150-03-000191": ("315090", "41499", "The Gillette Company", "G", [
        ("Common stock $1 par", "M", False, "2003-02-10", 17333, None, "A", "D", None, ""),
        ("Common stock $1 par", "F", False, "2003-02-10", 11942, 28.57, "D", "D", None, ""),
        ("Common stock $1 par", "S", False, "2003-02-10", 5391, 28.40, "D", "D", None, ""),
        *[("Director Stock Option (right to buy)", "M", True, "2003-02-10", shares, None, "D", "D", price, "")
          for shares, price in ((4000, 12.31), (4000, 16.74), (4000, 20.45), (4000, 27.13), (1333, 26.08))],
    ]),
    "0001181431-03-005351": ("315090", "21344", "The Coca-Cola Company", "KO", [
        ("Phantom Stock Units", "A", True, "2003-04-01", 856.5016, 40.23, "A", "D", None, ""),
    ]),
}


class SecClient:
    """Cache individual public documents, with shared pacing across worker threads."""

    def __init__(self, cache, user_agent):
        self.cache = cache
        self.user_agent = user_agent
        self.lock = Lock()
        self.next_request = 0.0

    def fetch(self, url, *, refresh=False):
        key = self.cache / url.removeprefix("https://").replace("/", "_")
        if key.is_file() and not refresh:
            return key.read_bytes()
        error = None
        for attempt in range(3):
            with self.lock:
                time.sleep(max(0, self.next_request - time.monotonic()))
                self.next_request = time.monotonic() + 0.30
            try:
                request = Request(url, headers={"User-Agent": self.user_agent, "Accept-Encoding": "identity"})
                with urlopen(request, timeout=15) as response:
                    data = response.read()
                key.write_bytes(data)
                return data
            except HTTPError as failure:
                if failure.code in (403, 404):
                    return None
                error = failure
            except (URLError, TimeoutError) as failure:
                error = failure
            time.sleep(2 ** attempt)
        raise RuntimeError(f"SEC document request failed: {url}: {error}")


def indexed_forms(client, cutoff):
    candidates = {}
    index_stats = {}
    columns = ("form", "accessionNumber", "filingDate", "reportDate", "acceptanceDateTime", "primaryDocument")
    for owner in OWNERS:
        url = f"{SUBMISSIONS}/CIK{int(owner):010d}.json"
        index = json.loads(client.fetch(url, refresh=True))
        pages = [index["filings"]["recent"]]
        for page in index["filings"]["files"]:
            pages.append(json.loads(client.fetch(f"{SUBMISSIONS}/{page['name']}")))
        stats = Counter()
        for page in pages:
            for form, accession, filed, period, accepted, name in zip(*(page[column] for column in columns)):
                if form not in FORMS or filed > cutoff:
                    continue
                stats[form] += 1
                filing = candidates.setdefault(accession, dict(
                    accession=accession, form=form, filed=filed, period_end=period,
                    accepted_at=accepted, primary_document=name, indexed_by=[],
                ))
                if owner not in filing["indexed_by"]:
                    filing["indexed_by"].append(owner)
        index_stats[owner] = dict(stats)
    return sorted(candidates.values(), key=lambda row: (row["filed"], row["accession"]), reverse=True), index_stats


def parse_ownership(payload):
    if not payload:
        return None
    try:
        root = ElementTree.fromstring(payload)
    except ElementTree.ParseError:
        match = re.search(rb"<ownershipDocument(?:\s[^>]*)?>.*?</ownershipDocument>", payload, re.DOTALL)
        if not match:
            return None
        try:
            root = ElementTree.fromstring(match[0])
        except ElementTree.ParseError:
            return None
    if root.tag.rsplit("}", 1)[-1] != "ownershipDocument":
        return None
    for element in root.iter():
        element.tag = element.tag.rsplit("}", 1)[-1]
    return root


def find_document(client, filing):
    accession = filing["accession"]
    legacy = LEGACY_DOCUMENTS.get(accession)
    if legacy:
        owner, issuer, issuer_name, ticker, trades = legacy
        source = f"{ARCHIVES}/{owner}/{accession.replace('-', '')}/{accession}.txt"
        payload = client.fetch(source)
        if payload and all(
            re.search(rb"CENTRAL INDEX KEY:\s*0*" + cik.encode() + rb"\b", payload)
            for cik in (owner, issuer)
        ):
            fields = ("security", "code", "is_derivative", "date", "shares", "price",
                      "acquired_disposed", "ownership", "exercise_price", "nature")
            return source, dict(
                issuer=dict(cik=issuer, name=issuer_name, ticker=ticker),
                reporting_owners=[dict(cik=owner, name=OWNERS[owner])],
                transactions=[dict(zip(fields, trade)) for trade in trades],
                extraction="transcribed_legacy_form",
            )
    name = Path(filing["primary_document"]).name
    if not name.lower().endswith(".xml"):
        name = "ownership.xml"
    paths = dict.fromkeys([*reversed(filing["indexed_by"]), str(int(accession.split("-")[0]))])
    for cik in paths:
        root = f"{ARCHIVES}/{cik}/{accession.replace('-', '')}"
        for file in (name, f"{accession}.txt"):
            source = f"{root}/{file}"
            document = parse_ownership(client.fetch(source))
            if document is not None:
                return source, document
    return None, None


def field(element, path):
    if element is None:
        return ""
    found = element.find(path)
    return " ".join("".join(found.itertext()).split()) if found is not None else ""


def number(value):
    try:
        parsed = Decimal(value)
    except InvalidOperation:
        return None
    if not parsed.is_finite() or abs(parsed) > 1e20:
        return None
    return int(parsed) if parsed == parsed.to_integral_value() else float(parsed)


def transactions(document):
    for table, tag, derivative in (
        ("nonDerivativeTable", "nonDerivativeTransaction", False),
        ("derivativeTable", "derivativeTransaction", True),
    ):
        for row in document.findall(f"{table}/{tag}"):
            yield dict(
                security=field(row, "securityTitle/value"),
                code=field(row, "transactionCoding/transactionCode"),
                transaction_form_type=field(row, "transactionCoding/transactionFormType"),
                is_derivative=derivative,
                date=field(row, "transactionDate/value"),
                shares=number(field(row, "transactionAmounts/transactionShares/value")),
                price=number(field(row, "transactionAmounts/transactionPricePerShare/value")),
                acquired_disposed=field(row, "transactionAmounts/transactionAcquiredDisposedCode/value"),
                ownership=field(row, "ownershipNature/directOrIndirectOwnership/value"),
                nature=field(row, "ownershipNature/natureOfOwnership/value"),
                post_transaction_shares=number(field(row, "postTransactionAmounts/sharesOwnedFollowingTransaction/value")),
                swap=field(row, "transactionCoding/equitySwapInvolved"),
                exercise_price=number(field(row, "conversionOrExercisePrice/value")),
                underlying_security=field(row, "underlyingSecurity/underlyingSecurityTitle/value"),
                underlying_shares=number(field(row, "underlyingSecurity/underlyingSecurityShares/value")),
                footnote_ids=list(dict.fromkeys(note.attrib.get("id", "") for note in row.iter("footnoteId"))),
            )


def read_filing(client, filing):
    source, document = find_document(client, filing)
    if document is None:
        return "unavailable", dict(accession=filing["accession"], filed=filing["filed"],
                                   indexed_by=filing["indexed_by"])
    if isinstance(document, dict):
        return "included", dict(document, source=source, **{
            key: filing[key] for key in ("accession", "form", "filed", "accepted_at", "period_end")
        })
    owners = [
        dict(cik=field(owner, "reportingOwnerId/rptOwnerCik").lstrip("0"),
             name=field(owner, "reportingOwnerId/rptOwnerName"),
             director=field(owner, "reportingOwnerRelationship/isDirector"),
             officer=field(owner, "reportingOwnerRelationship/isOfficer"),
             ten_percent_owner=field(owner, "reportingOwnerRelationship/isTenPercentOwner"))
        for owner in document.findall("reportingOwner")
    ]
    if not any(owner["cik"] in OWNERS for owner in owners):
        return "excluded_issuer_or_other_owner", None
    form = field(document, "documentType")
    if form and form != filing["form"]:
        raise RuntimeError(f"Form mismatch for {filing['accession']}: {form}")
    issuer = document.find("issuer")
    if not field(issuer, "issuerCik"):
        raise RuntimeError(f"Missing issuer for {filing['accession']}")
    row = {key: filing[key] for key in ("accession", "form", "filed", "accepted_at")}
    row.update(
        period_end=field(document, "periodOfReport") or filing["period_end"],
        source=source,
        issuer=dict(cik=field(issuer, "issuerCik").lstrip("0"), name=field(issuer, "issuerName"),
                    ticker=field(issuer, "issuerTradingSymbol")),
        reporting_owners=owners,
        transactions=list(transactions(document)),
        footnotes={note.attrib["id"]: " ".join("".join(note.itertext()).split())
                   for note in document.findall("footnotes/footnote") if "id" in note.attrib},
    )
    return "included", row


def archive(client, cutoff):
    candidates, indexed = indexed_forms(client, cutoff)
    print(f"Form 4/5 accessions to check: {len(candidates)}", flush=True)
    filings, unavailable, counts = [], [], Counter()
    with ThreadPoolExecutor(max_workers=6) as executor:
        for status, result in executor.map(lambda filing: read_filing(client, filing), candidates):
            counts[status] += 1
            if status == "included":
                filings.append(result)
            elif status == "unavailable":
                unavailable.append(result)
            if sum(counts.values()) % 100 == 0:
                print(dict(counts), flush=True)
    if not filings:
        raise RuntimeError("No readable filings with a matched reporting owner")
    tx_codes = Counter(tx["code"] or "unknown" for filing in filings for tx in filing["transactions"])
    return dict(
        schema_version=1, reporting_owners=OWNERS,
        coverage=dict(
            as_of=cutoff, indexed_unique=len(candidates), index_counts=indexed, **counts,
            first_filed=min(filing["filed"] for filing in filings),
            last_filed=max(filing["filed"] for filing in filings),
            transaction_rows=sum(tx_codes.values()), transaction_codes=dict(tx_codes),
            sources=[f"{SUBMISSIONS}/CIK{int(owner):010d}.json" for owner in OWNERS],
            notes=[
                "Unique SEC accessions; issuer-only records excluded unless a named reporting owner matches.",
                "Transactions remain as filed. P/S means open-market or private purchase/sale; other codes are retained.",
                "The six verified pre-XML filings use checked transcriptions of their transaction tables.",
                "An amended filing can restate an earlier row. Counts are filing rows, not unique economic trades.",
                "Unindexed paper, private/unreportable and other managers' transactions are outside these two reporting-owner indexes.",
            ],
        ),
        missing=unavailable,
        filings=filings,
    )


def save(path, payload):
    path.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(dir=path.parent, prefix=f".{path.name}.", delete=False) as output:
        draft = Path(output.name)
        try:
            output.write((json.dumps(payload, ensure_ascii=False, indent=2) + "\n").encode())
            output.close()
            draft.replace(path)
        finally:
            draft.unlink(missing_ok=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--as-of", type=date.fromisoformat, default=date.today())
    parser.add_argument("--cache-dir", type=Path, default=Path("/private/tmp/stock-berkshire-form4"))
    parser.add_argument("--output", type=Path, default=OUTPUT)
    parser.add_argument("--user-agent", default=os.environ.get(
        "SEC_USER_AGENT", "Public Filing Research publicfilingresearch@example.com"))
    parser.add_argument("--allow-partial", action="store_true",
                        help="Write an archive that explicitly lists unreachable or non-XML accessions.")
    args = parser.parse_args()
    args.cache_dir.mkdir(parents=True, exist_ok=True)
    payload = archive(SecClient(args.cache_dir, args.user_agent), args.as_of.isoformat())
    if payload["missing"] and not args.allow_partial:
        parser.exit(1, f"{len(payload['missing'])} accessions unresolved. Re-run with --allow-partial to save them explicitly.\n")
    if args.output.is_file():
        old = json.loads(args.output.read_text(encoding="utf-8"))
        old_ids = {filing["accession"] for filing in old["filings"]}
        new_ids = {filing["accession"] for filing in payload["filings"]}
        if not old_ids <= new_ids:
            parser.exit(1, f"Refusing to replace {args.output} with a less complete archive.\n")
    save(args.output, payload)
    print(json.dumps(payload["coverage"], ensure_ascii=False))


if __name__ == "__main__":
    main()
