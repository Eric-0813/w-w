"""Track verified signal transitions across repeated scheduled checks."""
import json
from datetime import date
from pathlib import Path
from tempfile import NamedTemporaryFile

from fcntl import LOCK_EX, flock


OBSERVED_FIELDS = (
    "ticker", "sector", "close_date", "checked_at", "policy_revision", "action", "candidate_action",
    "score", "equal_score", "peers", "peer_issuers", "peer_stable", "peer_coverage", "peer_group", "weights",
    "healthcare_annual_scoring", "active_mode", "decision",
)
DIRECTIONS = {"买入", "卖出"}


def record_check(path, signal, now):
    ticker = signal["ticker"]
    if not ticker:
        return False
    path.parent.mkdir(parents=True, exist_ok=True)
    lock_path = path.with_name(path.name + ".lock")
    with lock_path.open("a") as lock:
        flock(lock, LOCK_EX)
        state = json.loads(path.read_text(encoding="utf-8")) if path.is_file() else {}
        item = state.setdefault(ticker, {})
        last = item.get("last_decision") or item.get("last_verified")
        check = dict(signal, checked_at=now.isoformat())
        item["last_check"] = check
        notify = False
        close_text = signal.get("close_date")
        close = date.fromisoformat(close_text) if close_text else None
        fresh = close is not None and 0 <= (now.date() - close).days <= 7
        if fresh:
            observation = {key: check[key] for key in OBSERVED_FIELDS if key in check}
            observation["forward_horizons_sessions"] = [63, 252]
            saved = item.setdefault("observations", {}).setdefault(close_text, observation)
            annual = observation.get("healthcare_annual_scoring")
            if annual and annual["active_score"] is not None:
                saved.setdefault("healthcare_annual_scoring", annual)
        if fresh:
            previous = last["action"] if last else "持有"
            previous_close = date.fromisoformat(last["close_date"]) if last else date.min
            latest = close >= previous_close
            # Same-close source updates can change the decision, while an older
            # snapshot must not roll a newer one back.
            if latest:
                item["last_decision"] = check
                if signal["qualified"]:
                    item["last_verified"] = check
                changed = previous != signal["action"]
                notify = changed and bool({previous, signal["action"]} & DIRECTIONS)
        with NamedTemporaryFile(dir=path.parent, prefix=f".{path.name}.", delete=False) as output:
            draft = Path(output.name)
            try:
                output.write((json.dumps(state, ensure_ascii=False, indent=2) + "\n").encode())
                output.close()
                draft.replace(path)
            finally:
                draft.unlink(missing_ok=True)
    return notify
