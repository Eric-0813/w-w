"""Cache independent SEC Company Facts snapshots for public research inputs."""
from datetime import datetime, timedelta, timezone
import gzip
import hashlib
import json
from pathlib import Path
import re
from tempfile import NamedTemporaryFile
from time import monotonic, sleep
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import Request, urlopen
from zlib import error as CompressionError

from source_audit import companyfacts_url, date_or_none, row_cik


US_LISTINGS = {"NYSE", "NASDAQ", "AMEX", "NYSEAMERICAN"}
MAX_BYTES = 32 * 1024 * 1024
FRESH_FOR = timedelta(hours=4)
CONTACT = re.compile(r"[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
CHECKSUM = re.compile(r"[0-9a-f]{64}")


def decode_companyfacts(raw, cik):
    value = json.loads(raw)
    if not isinstance(value, dict) or str(value.get("cik", "")).lstrip("0") != str(cik):
        raise ValueError("unexpected SEC issuer")
    if not isinstance(value.get("facts"), dict):
        raise ValueError("invalid Company Facts response")
    return value


def write_atomically(path, content):
    with NamedTemporaryFile(dir=path.parent, prefix=".", delete=False) as draft:
        temp = Path(draft.name)
        try:
            draft.write(content)
            draft.close()
            temp.replace(path)
        finally:
            temp.unlink(missing_ok=True)


class SecSnapshots:
    """Fetch known US issuers, reuse a recent copy, and retain changed SEC payloads."""

    def __init__(self, cache_dir, *, allow_network=False, contact=None):
        self.cache_dir = Path(cache_dir)
        self.allow_network = allow_network
        contact = contact.strip() if isinstance(contact, str) else ""
        self.contact = contact if CONTACT.fullmatch(contact) else None
        self.last_request = None
        self.request_block = None
        self.fetched = {}

    @staticmethod
    def _read_cache(directory, cik):
        try:
            index = json.loads((directory / "latest.json").read_bytes())
            captured = datetime.fromisoformat(index["captured_at"])
            sha = index["sha256"]
            if captured.tzinfo is None or not CHECKSUM.fullmatch(sha):
                return None
            with gzip.open(directory / f"{sha}.json.gz", "rb") as snapshot:
                raw = snapshot.read(MAX_BYTES + 1)
            if len(raw) > MAX_BYTES or hashlib.sha256(raw).hexdigest() != sha:
                return None
            return decode_companyfacts(raw, cik), captured, sha
        except (OSError, ValueError, KeyError, TypeError, EOFError, CompressionError):
            return None

    @staticmethod
    def _save_cache(directory, raw, captured):
        sha = hashlib.sha256(raw).hexdigest()
        directory.mkdir(parents=True, exist_ok=True)
        snapshot = directory / f"{sha}.json.gz"
        write_atomically(snapshot, gzip.compress(raw, compresslevel=5, mtime=0))
        index = dict(captured_at=captured.isoformat(), sha256=sha)
        write_atomically(directory / "latest.json", json.dumps(index).encode("utf-8"))
        return sha

    def _download(self, source):
        if self.last_request is not None:
            sleep(max(0, .25 - (monotonic() - self.last_request)))
        self.last_request = monotonic()
        request = Request(source, headers={
            "User-Agent": f"Stock Research Model {self.contact}",
            "Accept": "application/json",
            "Accept-Encoding": "identity",
        })
        with urlopen(request, timeout=6) as response:
            if urlsplit(response.geturl()).hostname != "data.sec.gov":
                raise ValueError("unexpected SEC redirect")
            raw = response.read(MAX_BYTES + 1)
        if len(raw) > MAX_BYTES:
            raise ValueError("Company Facts response too large")
        return raw

    def get(self, row):
        """Return SEC data plus public provenance. Cached paths and contact stay local."""
        exchange = re.sub("[^A-Z]", "", row.get("ticker", "").upper().partition(":")[0])
        if exchange not in US_LISTINGS or row.get("currency") != "USD":
            return None, {"status": "not_supported"}
        cik = row_cik(row)
        if cik is None:
            return None, {"status": "issuer_unverified"}
        if cik in self.fetched:
            return self.fetched[cik]

        source = companyfacts_url(cik)
        metadata = dict(source=source, cik=cik)
        directory = self.cache_dir / f"CIK{cik:010d}"
        cached = self._read_cache(directory, cik)
        now = datetime.now(timezone.utc)
        claimed_dates = [date_or_none(row.get(key)) for key in ("published_on", "shares_available_on")]
        relevant_dates = [day for day in claimed_dates if day is not None and day <= now.date()]
        latest_claim = max(relevant_dates, default=now.date())
        network_status = self.request_block
        if cached:
            facts, captured, sha = cached
            if timedelta() <= now - captured <= FRESH_FOR and captured.date() >= latest_claim:
                result = facts, dict(metadata, status="cache_hit", captured_at=captured.isoformat(), sha256=sha)
                self.fetched[cik] = result
                return result
        if not self.allow_network:
            network_status = "offline"
        elif not self.contact:
            network_status = "contact_required"
        if not network_status:
            try:
                raw = self._download(source)
                facts = decode_companyfacts(raw, cik)
                captured = datetime.now(timezone.utc)
            except HTTPError as error:
                network_status = f"http_{error.code}"
                if error.code in {403, 429}:
                    self.request_block = network_status
            except (TimeoutError, URLError, OSError):
                network_status = self.request_block = "network_unavailable"
            except (UnicodeError, ValueError, TypeError):
                network_status = "invalid_response"
            else:
                try:
                    sha = self._save_cache(directory, raw, captured)
                    status = "fetched"
                except OSError:
                    sha = hashlib.sha256(raw).hexdigest()
                    status = "fetched_without_cache"
                result = facts, dict(metadata, status=status, captured_at=captured.isoformat(), sha256=sha)
                self.fetched[cik] = result
                return result
        if cached:
            facts, captured, sha = cached
            result = facts, dict(metadata, status="cached_fallback", reason=network_status,
                                 captured_at=captured.isoformat(), sha256=sha)
        else:
            result = None, dict(metadata, status="unavailable", reason=network_status)
        self.fetched[cik] = result
        return result
