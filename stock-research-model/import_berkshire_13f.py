#!/usr/bin/env python3
"""Build a dated Berkshire Hathaway Form 13F archive from original EDGAR submissions."""
import argparse
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
import json
from pathlib import Path
import re
from tempfile import NamedTemporaryFile
from threading import Lock
from time import monotonic, sleep
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen
from xml.etree import ElementTree as ET
from zoneinfo import ZoneInfo


DIRECTORY = Path(__file__).resolve().parent
OUTPUT = DIRECTORY / "伯克希尔13F.json"
CIK = "1067983"
SUBMISSION_INDEX = "https://data.sec.gov/submissions/CIK0001067983.json"
ARCHIVE = f"https://www.sec.gov/Archives/edgar/data/{CIK}"
FORMS = ("13F-HR", "13F-HR/A")
ACCESSION = re.compile(r"\d{10}-\d{2}-\d{6}")
EASTERN = ZoneInfo("America/New_York")
COUNT = re.compile(r"(?:Information Table )?Entry Total\s*:[.\s]*([\d,]+)", re.I)
TOTAL = re.compile(r"(?:Information Table )?Value Total\s*:[.\s]*\$?\s*([\d,]+)", re.I)
GRAND_TOTAL = re.compile(r"GRAND TOTAL\s*\$?\s*([\d,]+)", re.I)
CUSIP = (r"(?:[A-Z0-9*@#]{9}|[A-Z0-9*@#]{6,7}[ ]{1,2}[A-Z0-9*@#]{2}[ ]{1,2}[A-Z0-9*@#]"
         r"|[A-Z0-9*@#]{6}[ ]{1,2}[A-Z0-9*@#]{3}|[A-Z0-9*@#]{8}[ ]{1,2}[A-Z0-9*@#])")
NUM = r"(?:\d[\d,]*|-)"
VALUED_POSITION = re.compile(rf"(?<!\w)(?P<cusip>{CUSIP})\s+\$?\s*(?P<value>{NUM})\s+(?P<shares>{NUM})(?=\s|<|$)", re.I)
CONTINUATION = re.compile(rf"(?<!\S)\$?\s*(?P<value>{NUM})\s+(?P<shares>{NUM})(?=\s|<|$)")
OLD_TYPE = re.compile(r"^\s*(SH|PRN)(?=\s|$)")
OLD_OPTION = re.compile(r"^\s*(PUT|CALL)(?=\s|$)", re.I)


def atomic_write(path, raw):
    path.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(dir=path.parent, delete=False) as output:
        temp = Path(output.name)
        try:
            output.write(raw)
            output.close()
            temp.replace(path)
        finally:
            temp.unlink(missing_ok=True)


class Source:
    def __init__(self, cache, contact, offline):
        self.cache = cache
        self.contact = contact
        self.offline = offline
        self.lock = Lock()
        self.last_request = 0.0

    def load(self, url, *, refresh=False):
        dest = self.cache / url.rsplit("/", 1)[-1]
        if dest.is_file() and (self.offline or not refresh):
            return dest.read_bytes()
        if self.offline:
            raise ValueError(f"Cache missing {dest.name}")
        for attempt in range(3):
            try:
                with self.lock:
                    sleep(max(0, self.last_request + 0.15 - monotonic()))
                    self.last_request = monotonic()
                request = Request(url, headers={"User-Agent": f"Berkshire disclosure research {self.contact}"})
                with urlopen(request, timeout=25) as response:
                    raw = response.read()
                atomic_write(dest, raw)
                return raw
            except (URLError, TimeoutError):
                if attempt == 2:
                    raise
                sleep(2 ** attempt)

    def full_filing(self, accession):
        try:
            return self.load(f"{ARCHIVE}/{accession.replace('-', '')}/{accession}.txt")
        except HTTPError as error:
            if error.code not in (403, 404):
                raise
            return self.load(f"{ARCHIVE}/{accession}.txt")


def index_rows(source, as_of):
    data = json.loads(source.load(SUBMISSION_INDEX, refresh=True))
    index = data["filings"]
    sources = [index["recent"]]
    sources.extend(json.loads(source.load(f"https://data.sec.gov/submissions/{part['name']}"))
                   for part in index["files"])
    rows = {}
    fields = ("accessionNumber", "form", "reportDate", "filingDate", "acceptanceDateTime")
    for entries in sources:
        for accession, form, period_end, filed, accepted_at in zip(*(entries[key] for key in fields)):
            if form in FORMS and filed <= as_of and ACCESSION.fullmatch(accession):
                rows[accession] = dict(accession=accession, form=form, period_end=period_end, filed=filed,
                                       accepted_at=accepted_at, source=f"{ARCHIVE}/{accession}-index.html")
    return sorted(rows.values(), key=lambda item: (item["filed"], item["accession"]))


def number(text):
    return 0 if text == "-" else int(text.replace(",", ""))


def position(issuer, security_class, cusip, shares, share_type, put_call, value):
    if not re.fullmatch(r"[A-Z0-9*@#]{9,10}", cusip) or shares < 0 or value < 0:
        raise ValueError(f"Invalid position {cusip} {shares} {value}")
    return dict(issuer=issuer, security_class=security_class, cusip=cusip, shares=shares,
                share_type=share_type, put_call=put_call, value_usd=value)


def xml_filing(raw, filed):
    builders = re.findall(r"<XML>\s*(.*?)\s*</XML>", raw, re.S | re.I)
    roots = [ET.fromstring(block.encode("latin1")) for block in builders]
    for root in roots:
        for node in root.iter():
            node.tag = node.tag.rsplit("}", 1)[-1]
    cover = next(root for root in roots if root.find(".//tableEntryTotal") is not None)
    # The January 2023 revision changed reported values from thousands to dollars.
    scale = 1000 if filed < "2023-01-03" else 1
    holdings = []
    for root in roots:
        for row in root.iter("infoTable"):
            holdings.append(position(
                row.findtext("nameOfIssuer").strip(), row.findtext("titleOfClass").strip(),
                row.findtext("cusip").strip().upper(), number(row.findtext("shrsOrPrnAmt/sshPrnamt")),
                row.findtext("shrsOrPrnAmt/sshPrnamtType", "").upper(),
                row.findtext("putCall", "").upper(), scale * number(row.findtext("value")),
            ))
    amendment = cover.findtext(".//amendmentType", "").upper()
    amendment = {"NEW HOLDINGS": "addition", "RESTATEMENT": "restatement"}.get(amendment, "unknown")
    confidential = cover.findtext(".//isConfidentialOmitted", "").lower() == "true"
    expected = number(cover.findtext(".//tableEntryTotal"))
    total = scale * number(cover.findtext(".//tableValueTotal"))
    return holdings, amendment, confidential, expected, total


def legacy_positions(table):
    scaffold = next((line for line in table.splitlines() if "<S>" in line), "")
    columns = [marker.start() for marker in re.finditer(r"<C>", scaffold)]
    if len(columns) < 4:
        return
    cusip_column = columns[1]
    latest = None
    wrapping = []
    offset = None
    for line in table.splitlines():
        match = VALUED_POSITION.search(line, max(0, cusip_column - 6))
        if match and (match.start("cusip") > cusip_column + 6 or match.end("value") < columns[2]):
            match = VALUED_POSITION.search(line, match.start("cusip") + 1)
        if match and match.start("cusip") > cusip_column + 6:
            match = None
        if match:
            prefix = line[:match.start("cusip")].strip()
            fields = re.split(r"\s{2,}", prefix)
            security_class = fields.pop() if len(fields) > 1 else ""
            issuer = " ".join([*wrapping, *fields]).strip()
            options = line[match.end():]
            share_type = OLD_TYPE.match(options)
            if share_type:
                options = options[share_type.end():]
            option = OLD_OPTION.match(options)
            latest = dict(issuer=issuer, security_class=security_class,
                          cusip="".join(match["cusip"].split()).upper(), share_type=share_type[1] if share_type else "SH",
                          put_call=option[1].upper() if option else "")
            offset = match.end("value")
            wrapping.clear()
        else:
            match = next((candidate for candidate in CONTINUATION.finditer(line)
                          if abs(candidate.end("value") - offset) <= 3), None) if latest else None
            if not match:
                # Standalone leading words can be the first line of a wrapped issuer name.
                if line and line.strip() and line.lstrip()[0].isalnum() and len(line.rstrip()) <= 34:
                    wrapping.append(line.strip())
                else:
                    wrapping.clear()
                continue
        yield position(**latest, shares=number(match["shares"]), value=1000 * number(match["value"]))


def legacy_filing(raw):
    tables = [table for table in re.findall(r"<TABLE[^>]*>(.*?)</TABLE>", raw, re.I | re.S)
              if "CUSIP" in table.upper()
              or (table.upper().count("<C>") >= 4 and "VOTING AUTHORITY" not in table.upper())]
    holdings = [row for table in tables for row in legacy_positions(table)]
    counts = [number(match) for match in COUNT.findall(raw)]
    totals = [1000 * number(match) for match in TOTAL.findall(raw)]
    if not totals:
        totals = [1000 * number(match) for match in GRAND_TOTAL.findall(raw)]
    expected = sum(counts) if counts else None
    total = sum(totals) if totals else None
    if re.search(r"(?:\[\s*[xX]\s*\]|\(\s*[xX]\s*\)|__X__)\s*(?:is a )?restatement", raw, re.I):
        amendment = "restatement"
    elif re.search(r"(?:\[\s*[xX]\s*\]|\(\s*[xX]\s*\)|__X__)\s*adds? new holdings", raw, re.I):
        amendment = "addition"
    else:
        amendment = "unknown"
    confidential = bool(re.search(r"confidential information has been omitted|confidential treatment has been requested", raw, re.I))
    return holdings, amendment, confidential, expected, total


def parse_filing(row, raw_data):
    raw = raw_data.decode("latin1")
    if row["accession"] not in raw[:8000] or not row["period_end"]:
        raise ValueError("Wrong source or missing period end")
    if re.search(r"<XML>", raw, re.I):
        holdings, amendment_type, confidential, expected, total = xml_filing(raw, row["filed"])
    else:
        holdings, amendment_type, confidential, expected, total = legacy_filing(raw)
    if row["form"] == "13F-HR":
        amendment_type = "original"
    accepted = re.search(r"<ACCEPTANCE-DATETIME>(\d{14})", raw)
    if accepted:
        accepted_at = datetime.strptime(accepted[1], "%Y%m%d%H%M%S").replace(tzinfo=EASTERN).isoformat()
    else:
        accepted_at = ""  # Some old index values use a midnight placeholder.
    computed = sum(item["value_usd"] for item in holdings)
    complete = (expected == len(holdings) and (expected != 0 or total == 0)
                and (total == computed or total is None))
    return dict(
        row, accepted_at=accepted_at, amendment_type=amendment_type, holdings=holdings,
        confidential_omitted=confidential, complete=complete,
        audit=dict(expected_entries=expected, entry_count=len(holdings), reported_value_usd=total,
                   computed_value_usd=computed),
    )


def run(args):
    source = Source(args.cache, args.contact, args.offline)
    indexed = index_rows(source, args.as_of)
    if not indexed:
        raise ValueError("No Berkshire Form 13F indexed.")

    def read(row):
        accession = row["accession"]
        try:
            parsed = parse_filing(row, source.full_filing(accession))
        except (ValueError, AttributeError, OSError, ET.ParseError, StopIteration) as error:
            return None, dict(accession=accession, period_end=row["period_end"], reason=str(error))
        return parsed, None

    with ThreadPoolExecutor(max_workers=5) as pool:
        results = list(pool.map(read, indexed))
    filings = [item for item, _ in results if item is not None]
    errors = [issue for _, issue in results if issue is not None]
    current_complete = {item["accession"] for item in filings if item["complete"]}
    if args.output.exists():
        previous = json.loads(args.output.read_text())
        earlier_complete = {item["accession"] for item in previous["filings"] if item["complete"]}
        if earlier_complete - current_complete:
            raise ValueError("Refusing to remove previously reconciled filings.")
    if not current_complete or (errors and not args.allow_partial):
        raise ValueError(f"Import incomplete; existing output retained. Issues: {errors}")
    periods = sorted({item["period_end"] for item in filings if item["complete"] and item["form"] == "13F-HR"})
    result = dict(
        cik=CIK, source=SUBMISSION_INDEX, as_of=args.as_of, first_period=periods[0], last_period=periods[-1],
        indexed_filings=len(indexed), reconciled_filings=len(current_complete), errors=errors, filings=filings,
    )
    atomic_write(args.output, json.dumps(result, ensure_ascii=False, separators=(",", ":")).encode() + b"\n")
    print(f"Indexed {len(indexed)}; read {len(filings)}; reconciled {len(current_complete)}; "
          f"original reconciled quarter ends {len(periods)} from {periods[0]} through {periods[-1]}.")
    for issue in errors:
        print(f"{issue['accession']} {issue['period_end']}: {issue['reason']}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cache", type=Path, required=True, help="EDGAR filing cache directory.")
    parser.add_argument("--as-of", type=datetime.fromisoformat, default=datetime.now(EASTERN),
                        help="Include filings publicly indexed through this YYYY-MM-DD.")
    parser.add_argument("--output", type=Path, default=OUTPUT)
    parser.add_argument("--contact", help="Contact email for the SEC request User-Agent.")
    parser.add_argument("--offline", action="store_true")
    parser.add_argument("--allow-partial", action="store_true", help="Record any download errors in the output.")
    args = parser.parse_args()
    args.as_of = args.as_of.date().isoformat()
    if not args.offline and (not args.contact or "@" not in args.contact):
        parser.error("Supply --contact for SEC downloads or use --offline with a populated cache.")
    run(args)
