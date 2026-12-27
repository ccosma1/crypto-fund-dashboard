"""Publish aggregate Crypto Fund figures to the public dashboard repo.

Reads the public Hyperliquid account from HYPERLIQUID_ADDRESS or sync/account.json.
Never reads wallet files, keys, mnemonics, or API secrets. The file written
to the repo is a whitelist of account totals and trade stats.

GitHub Actions runs this a few times a day. The equity curve comes from
Hyperliquid's own account history, so the publisher does not need this PC.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
DATA = REPO / "data.json"
LOG = REPO / "sync" / "dashboard_sync.log"
LOCK = REPO / "sync" / "dashboard_sync.lock"
SOURCE_CANDIDATES = (
    Path(r"C:\Users\calle\Desktop\projects\crypto-fund\ledger\dashboard_state.json"),
    Path(r"C:\workspace\crypto-fund\ledger\dashboard_state.json"),
)
ACCOUNT_FILE = REPO / "sync" / "account.json"
HL_INFO = "https://api.hyperliquid.xyz/info"
HEARTBEAT_SECONDS = 6 * 60 * 60
HISTORY_KEEP = 40
MAX_SLOTS = 6

CREATE_NO_WINDOW = 0x08000000
TIME_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:\d{2})$")
ADDRESS_RE = re.compile(r"erd1[0-9a-z]{10,}|0x[0-9a-fA-F]{40}|\b[0-9a-fA-F]{64}\b", re.I)
FORBIDDEN_TEXT = (
    "multiversx_deposit_address",
    "evm_wallet_address",
    "wallet_address",
    "deposit_address",
    "private_key",
    "private key",
    "mnemonic",
    "seed phrase",
    "api_key",
    "apikey",
    "password",
    "secret",
    "owner",
)
STATUS_LABELS = {
    "awaiting_egld_deposit": "Awaiting deposit",
    "awaiting_deposit": "Awaiting deposit",
    "live": "Live",
    "active": "Live",
    "trading": "Live",
    "paused": "Paused",
    "halted": "Halted",
    "stopped": "Stopped",
    "flat": "Flat",
    "pending": "Pending",
}
COIN_KEYS = ("coin", "base_token", "symbol", "asset", "ticker", "market", "pair")
MARGIN_KEYS = ("margin_usd", "margin", "isolated_margin_usd", "stake_usd", "collateral_usd")
SIZE_KEYS = ("position_size_usd", "notional_usd", "size_usd", "notional", "position_value_usd")
ENTRY_KEYS = ("entry_price", "entry_px", "entry", "avg_entry_px", "open_price")
MARK_KEYS = ("current_price", "mark_price", "mark", "price", "last_price")
UPNL_KEYS = ("unrealized_pnl_usd", "u_pnl_usd", "upnl_usd", "pnl_usd")
UPNL_PCT_KEYS = ("unrealized_pnl_pct", "upnl_pct", "pnl_pct", "roe_pct", "return_pct")
STOP_KEYS = ("stop_loss", "stop_loss_price", "stop", "sl", "sl_price")
TP_KEYS = ("take_profit", "take_profit_price", "tp", "tp_price")
LEV_KEYS = ("leverage", "lev", "leverage_x")
CLOSED_PNL_KEYS = ("realized_pnl_usd", "pnl_usd", "result_usd")
CLOSED_PCT_KEYS = ("realized_pnl_pct", "pnl_pct", "result_pct", "return_pct")
CLOSED_TIME_KEYS = ("closed_utc", "closed_at", "exit_time", "timestamp_utc", "time", "t")


class PublishBlocked(RuntimeError):
    pass


def log(msg: str) -> None:
    LOG.parent.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    with LOG.open("a", encoding="utf-8") as handle:
        handle.write(f"{stamp} {redact(msg)}\n")


def redact(text: str) -> str:
    cleaned = ADDRESS_RE.sub("[redacted]", text)
    cleaned = re.sub(r"gho_[A-Za-z0-9]+|ghp_[A-Za-z0-9]+|github_pat_[A-Za-z0-9_]+", "[redacted]", cleaned)
    return cleaned[:300]


def assert_safe_source(path: Path) -> None:
    resolved = path.resolve()
    parts = [part.lower() for part in resolved.parts]
    if "wallet" in parts:
        raise SystemExit("refusing to read a wallet path")
    if resolved.name.lower() != "dashboard_state.json" or parts[-2] != "ledger":
        raise SystemExit("refusing unexpected source")


def source_path() -> Path:
    for candidate in SOURCE_CANDIDATES:
        if candidate.is_file():
            assert_safe_source(candidate)
            return candidate
    raise SystemExit("dashboard_state.json was not found")


def num(value):
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        if value != value or value in (float("inf"), float("-inf")):
            return None
        return float(value)
    if isinstance(value, str):
        text = value.strip().replace(",", "")
        if not re.fullmatch(r"[+-]?(?:\d+(?:\.\d*)?|\.\d+)", text):
            return None
        return float(text)
    return None


def first_num(raw: dict, keys: tuple[str, ...]):
    for key in keys:
        if key in raw:
            value = num(raw.get(key))
            if value is not None:
                return value
    return None


def money(value):
    if value is None:
        return None
    return round(float(value), 2)


def to_eur(usd, fx):
    if usd is None or fx is None or fx <= 0:
        return None
    return round(float(usd) * float(fx), 2)


def clean_coin(raw: dict):
    for key in COIN_KEYS:
        value = raw.get(key)
        if not isinstance(value, str):
            continue
        text = value.strip().upper().replace("PERP", "")
        text = re.split(r"[-/:]", text)[0]
        text = re.sub(r"[^A-Z0-9]", "", text)
        if 1 <= len(text) <= 12:
            return text
    return None


def clean_side(raw: dict):
    for key in ("side", "direction", "dir", "position_side"):
        value = raw.get(key)
        if not isinstance(value, str):
            continue
        text = value.strip().lower()
        if text in ("long", "buy", "b"):
            return "Long"
        if text in ("short", "sell", "s"):
            return "Short"
    return None


def clean_time(raw: dict):
    for key in CLOSED_TIME_KEYS:
        value = raw.get(key)
        if isinstance(value, str) and TIME_RE.match(value.strip()):
            return value.strip()
    return None


def clean_leverage(value):
    parsed = num(value)
    if parsed is None or parsed <= 0 or parsed > 125:
        return None
    rounded = round(parsed, 2)
    if rounded == int(rounded):
        return int(rounded)
    return rounded


def clean_price(value):
    parsed = num(value)
    if parsed is None:
        return None
    return round(parsed, 8)


def human_status(raw) -> str:
    text = str(raw or "").strip()
    label = STATUS_LABELS.get(text.lower())
    if label is None:
        label = re.sub(r"[_\-]+", " ", text.lower())
    label = re.sub(r"[^A-Za-z0-9 \-]", "", label)
    label = re.sub(r"\s+", " ", label).strip().title()
    return label[:40] or "Unknown"


def map_open_trade(raw, fx):
    if not isinstance(raw, dict):
        return None
    coin = clean_coin(raw)
    margin = first_num(raw, MARGIN_KEYS)
    size = first_num(raw, SIZE_KEYS)
    leverage = clean_leverage(first_num(raw, LEV_KEYS))
    if size is None and margin is not None and leverage is not None:
        size = margin * leverage
    if leverage is None and margin and size and margin > 0:
        leverage = clean_leverage(size / margin)
    upnl = first_num(raw, UPNL_KEYS)
    upnl_pct = first_num(raw, UPNL_PCT_KEYS)
    if upnl_pct is None and upnl is not None and margin and margin > 0:
        upnl_pct = upnl / margin * 100.0
    entry = clean_price(first_num(raw, ENTRY_KEYS))
    mark = clean_price(first_num(raw, MARK_KEYS))
    stop = clean_price(first_num(raw, STOP_KEYS))
    take = clean_price(first_num(raw, TP_KEYS))
    side = clean_side(raw)
    meaningful = any(value is not None for value in (coin, margin, size, upnl, entry, mark))
    if not meaningful:
        return None
    return {
        "coin": coin or "—",
        "side": side,
        "leverage": leverage,
        "stake_eur": to_eur(margin, fx) if margin is not None else None,
        "stake_usd": money(margin) if margin is not None else None,
        "size_eur": to_eur(size, fx) if size is not None else None,
        "size_usd": money(size) if size is not None else None,
        "entry": entry,
        "mark": mark,
        "pnl_eur": to_eur(upnl, fx) if upnl is not None else None,
        "pnl_usd": money(upnl) if upnl is not None else None,
        "pnl_pct": None if upnl_pct is None else round(upnl_pct, 2),
        "stop": stop,
        "take_profit": take,
    }


def map_closed_trade(raw, fx):
    if not isinstance(raw, dict):
        return None
    coin = clean_coin(raw)
    pnl = first_num(raw, CLOSED_PNL_KEYS)
    pnl_pct = first_num(raw, CLOSED_PCT_KEYS)
    if coin is None and pnl is None:
        return None
    return {
        "coin": coin or "—",
        "side": clean_side(raw),
        "pnl_eur": to_eur(pnl, fx) if pnl is not None else None,
        "pnl_usd": money(pnl) if pnl is not None else None,
        "pnl_pct": None if pnl_pct is None else round(pnl_pct, 2),
        "closed_utc": clean_time(raw),
    }


def build_public(state: dict) -> dict:
    portfolio = state.get("portfolio") if isinstance(state.get("portfolio"), dict) else {}
    meta = state.get("meta") if isinstance(state.get("meta"), dict) else {}
    fx = num(portfolio.get("usd_to_eur"))
    account_usd = num(portfolio.get("nav_usd"))
    account_eur = num(portfolio.get("nav_eur"))
    if account_eur is None:
        account_eur = to_eur(account_usd, fx)
    opens = []
    for item in state.get("open_positions") or []:
        mapped = map_open_trade(item, fx)
        if mapped:
            opens.append(mapped)
    if "margin_used_usd" in portfolio and num(portfolio.get("margin_used_usd")) is not None:
        stake_usd = num(portfolio.get("margin_used_usd"))
    else:
        stake_usd = round(sum(item["stake_usd"] or 0.0 for item in opens), 2)
    if "available_margin_usd" in portfolio and num(portfolio.get("available_margin_usd")) is not None:
        available_usd = num(portfolio.get("available_margin_usd"))
    else:
        available_usd = None
    pnl_usd = num(portfolio.get("total_pnl_usd"))
    pnl_pct = num(portfolio.get("total_pnl_pct"))
    if account_usd and account_usd > 0 and stake_usd is not None:
        stake_pct = round(stake_usd / account_usd * 100.0, 2)
    elif stake_usd == 0:
        stake_pct = 0
    else:
        stake_pct = None
    updated = meta.get("updated_utc")
    if not isinstance(updated, str) or not TIME_RE.match(updated.strip()):
        updated = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    else:
        updated = updated.strip()
    closed = []
    for item in state.get("recent_trades") or []:
        mapped = map_closed_trade(item, fx)
        if mapped:
            closed.append(mapped)
    closed.sort(key=lambda item: item.get("closed_utc") or "", reverse=True)
    return {
        "updated_utc": updated,
        "status": human_status(meta.get("status")),
        "account_eur": money(account_eur) if account_eur is not None else None,
        "account_usd": money(account_usd) if account_usd is not None else None,
        "stake_eur": to_eur(stake_usd, fx) if stake_usd is not None else None,
        "stake_usd": money(stake_usd) if stake_usd is not None else None,
        "stake_pct": stake_pct,
        "available_eur": to_eur(available_usd, fx) if available_usd is not None else None,
        "available_usd": money(available_usd) if available_usd is not None else None,
        "pnl_eur": to_eur(pnl_usd, fx) if pnl_usd is not None else None,
        "pnl_usd": money(pnl_usd) if pnl_usd is not None else None,
        "pnl_pct": None if pnl_pct is None else round(pnl_pct, 2),
        "open_count": len(opens),
        "open_trades": opens,
        "closed_trades": closed[:HISTORY_KEEP],
    }


# Mark-to-market fields move on every poll. Publishing them each time cancels
# the GitHub Pages build before it finishes, so the live site stays stale.
# The scheduled job refreshes these about every 6 hours. A publish in between
# is a real change: status, deposits, opens, closes, entries, or stops.
MARK_TO_MARKET_KEYS = {
    "updated_utc",
    "btc_price_usd",
    "btc_equivalent",
    "account_eur",
    "account_usd",
    "perps_usd",
    "perps_eur",
    "unrealized_usd",
    "unrealized_eur",
    "account_leverage",
    "long_usd",
    "short_usd",
    "notional_usd",
    "stake_eur",
    "stake_usd",
    "stake_pct",
    "available_eur",
    "available_usd",
    "pnl_eur",
    "pnl_usd",
    "pnl_pct",
    "max_drawdown_pct",
    "daily_pnl_pct",
    "curve",
    "pnl_curve",
}
OPEN_TRADE_TICK_KEYS = {
    "stake_eur",
    "stake_usd",
    "size_eur",
    "size_usd",
    "mark",
    "liquidation",
    "pnl_eur",
    "pnl_usd",
    "pnl_pct",
}


def fingerprint(payload: dict) -> str:
    slim = {key: value for key, value in payload.items() if key not in MARK_TO_MARKET_KEYS}
    trades = slim.get("open_trades")
    if isinstance(trades, list):
        slim["open_trades"] = [
            {key: value for key, value in trade.items() if key not in OPEN_TRADE_TICK_KEYS}
            if isinstance(trade, dict)
            else trade
            for trade in trades
        ]
    return json.dumps(slim, sort_keys=True, separators=(",", ":"))


def assert_public_safe(text: str) -> None:
    lowered = text.lower()
    for token in FORBIDDEN_TEXT:
        if token in lowered:
            raise PublishBlocked("personal or secret field")
    if ADDRESS_RE.search(text):
        raise PublishBlocked("wallet or transaction id")


def render_public(payload: dict) -> str:
    text = json.dumps(payload, indent=2) + "\n"
    assert_public_safe(text)
    return text


def load_state() -> dict:
    path = source_path()
    try:
        state = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise PublishBlocked("invalid json") from exc
    if not isinstance(state, dict):
        raise PublishBlocked("invalid json")
    return state


def existing_fingerprint():
    if not DATA.is_file():
        return None
    try:
        current = json.loads(DATA.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        return None
    if not isinstance(current, dict):
        return None
    return fingerprint(current)


def run_git(args: list[str], check: bool = True) -> subprocess.CompletedProcess:
    env = os.environ.copy()
    env["GIT_TERMINAL_PROMPT"] = "0"
    kwargs = {}
    if sys.platform == "win32":
        kwargs["creationflags"] = CREATE_NO_WINDOW
    result = subprocess.run(
        ["git", *args],
        cwd=REPO,
        env=env,
        text=True,
        capture_output=True,
        timeout=90,
        check=False,
        **kwargs,
    )
    if check and result.returncode != 0:
        detail = redact((result.stderr or result.stdout or "git failed").strip())
        raise RuntimeError(detail or "git failed")
    return result


def ahead_of_origin() -> bool:
    tracking = run_git(["rev-parse", "--abbrev-ref", "@{u}"], check=False)
    if tracking.returncode != 0:
        return True
    count = run_git(["rev-list", "--count", "@{u}..HEAD"], check=False)
    if count.returncode != 0:
        return True
    return int((count.stdout or "0").strip() or "0") > 0


def commit_data() -> bool:
    run_git(["add", "--", "data.json"])
    staged = run_git(["diff", "--cached", "--quiet", "--", "data.json"], check=False)
    if staged.returncode == 0:
        return False
    run_git(["commit", "-m", "Update dashboard snapshot"])
    return True


def push_data() -> None:
    tracking = run_git(["rev-parse", "--abbrev-ref", "@{u}"], check=False)
    if tracking.returncode != 0:
        run_git(["push", "-u", "origin", "HEAD"])
    else:
        run_git(["push", "origin", "HEAD"])


def now_utc() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def address_from_page() -> str:
    page = REPO / "index.html"
    if not page.is_file():
        return ""
    match = re.search(r'const HL_USER = "(0x[0-9a-fA-F]{40})"', page.read_text(encoding="utf-8"))
    return match.group(1) if match else ""


def load_hyperliquid_address() -> str:
    address = os.environ.get("HYPERLIQUID_ADDRESS", "").strip()
    if not address and ACCOUNT_FILE.is_file():
        data = json.loads(ACCOUNT_FILE.read_text(encoding="utf-8"))
        address = str(data.get("hyperliquid_address") or "").strip()
    if not address:
        address = address_from_page()
    if not re.fullmatch(r"0x[0-9a-fA-F]{40}", address):
        raise PublishBlocked("account config")
    return address


def saved_metric(key: str):
    if not DATA.is_file():
        return None
    try:
        current = json.loads(DATA.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        return None
    if not isinstance(current, dict):
        return None
    return num(current.get(key))


def hl_info(payload: dict, timeout: int = 25, attempts: int = 3):
    request = urllib.request.Request(
        HL_INFO,
        data=json.dumps(payload).encode(),
        headers={"Content-Type": "application/json", "User-Agent": "crypto-fund-dashboard"},
    )
    last_error = None
    for attempt in range(attempts):
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                return json.loads(response.read().decode())
        except (OSError, urllib.error.URLError, TimeoutError) as exc:
            last_error = exc
            time.sleep(1 + attempt)
    raise last_error


def fetch_usd_to_eur():
    request = urllib.request.Request(
        "https://api.frankfurter.app/latest?from=USD&to=EUR",
        headers={"User-Agent": "crypto-fund-dashboard"},
    )
    with urllib.request.urlopen(request, timeout=15) as response:
        body = json.loads(response.read().decode())
    rate = num((body.get("rates") or {}).get("EUR"))
    if rate is None or rate <= 0:
        return None
    return rate


def ms_to_utc(value) -> str | None:
    parsed = num(value)
    if parsed is None:
        return None
    when = datetime.fromtimestamp(parsed / 1000.0, timezone.utc)
    return when.strftime("%Y-%m-%dT%H:%M:%SZ")


def read_cashflows(updates):
    total = 0.0
    events = []
    for item in updates or []:
        if not isinstance(item, dict):
            continue
        delta = item.get("delta") if isinstance(item.get("delta"), dict) else {}
        amount = num(delta.get("usdc"))
        if amount is None:
            continue
        kind = str(delta.get("type") or "")
        if kind not in ("deposit", "withdraw"):
            continue
        signed = amount if kind == "deposit" else -abs(amount)
        total += signed
        events.append(
            {
                "kind": kind,
                "label": "Deposit" if kind == "deposit" else "Withdrawal",
                "usd": money(abs(amount)),
                "signed": signed,
                "time": ms_to_utc(item.get("time")),
            }
        )
    return total, events


def downsample(points: list, limit: int = 48) -> list:
    if len(points) <= limit:
        return points
    picked = []
    step = (len(points) - 1) / (limit - 1)
    for index in range(limit):
        picked.append(points[int(round(index * step))])
    return picked


def account_history(portfolio) -> list:
    if not isinstance(portfolio, list):
        return []
    chosen = None
    for item in portfolio:
        if isinstance(item, (list, tuple)) and len(item) >= 2 and item[0] in ("allTime", "perpAllTime"):
            chosen = item[1]
            break
    if chosen is None:
        for item in portfolio:
            if isinstance(item, (list, tuple)) and len(item) >= 2 and isinstance(item[1], dict):
                chosen = item[1]
    history = (chosen or {}).get("accountValueHistory") if isinstance(chosen, dict) else None
    points = []
    for row in history or []:
        if not isinstance(row, (list, tuple)) or len(row) < 2:
            continue
        stamp = ms_to_utc(row[0])
        value = num(row[1])
        if stamp and value is not None:
            points.append({"t": stamp, "value_usd": round(value, 2)})
    return downsample(points)


def collapse_series(points: list, value_key: str) -> list:
    collapsed = []
    for point in points or []:
        if not isinstance(point, dict):
            continue
        value = point.get(value_key)
        if (
            len(collapsed) >= 2
            and collapsed[-1].get(value_key) == value
            and collapsed[-2].get(value_key) == value
        ):
            collapsed[-1] = dict(point)
        else:
            collapsed.append(dict(point))
    return collapsed


def collapse_curve(points: list) -> list:
    return collapse_series(points, "value_usd")


def trading_pnl_curve(equity, cashflows, deposits_usd, account_usd: float) -> list:
    if deposits_usd is None:
        return []
    timed = sorted(
        (event for event in (cashflows or []) if event.get("time")),
        key=lambda event: event["time"],
    )
    current = round(account_usd - deposits_usd, 2)
    points = []
    if timed and equity:
        for point in equity:
            stamp = point.get("t")
            value = point.get("value_usd")
            if not stamp or value is None:
                continue
            deposited = 0.0
            for event in timed:
                if event["time"] <= stamp:
                    deposited += event["signed"]
                else:
                    break
            points.append({"t": stamp, "pnl_usd": round(value - deposited, 2)})
    if not points:
        points.append({"t": now_utc(), "pnl_usd": current})
    elif points[-1]["pnl_usd"] != current:
        points.append({"t": now_utc(), "pnl_usd": current})
    return collapse_series(points, "pnl_usd")


def max_drawdown_pct(pnl_points, base_usd) -> float | None:
    if base_usd is None or base_usd <= 0:
        return None
    peak = None
    worst = 0.0
    for point in pnl_points or []:
        pnl = point.get("pnl_usd") if isinstance(point, dict) else None
        if pnl is None:
            continue
        if peak is None or pnl > peak:
            peak = pnl
        pct = (pnl - peak) / base_usd * 100.0
        if pct < worst:
            worst = pct
    return round(worst, 2)


def berlin_zone(when: datetime) -> timezone:
    """Europe/Berlin without the tz database. EU DST runs from the last Sunday in March."""
    utc = when.astimezone(timezone.utc)
    year = utc.year

    def last_sunday(month: int) -> datetime:
        cursor = datetime(year, month + 1, 1, tzinfo=timezone.utc) - timedelta(days=1)
        return cursor - timedelta(days=(cursor.weekday() + 1) % 7)

    start = last_sunday(3).replace(hour=1, minute=0, second=0, microsecond=0)
    end = last_sunday(10).replace(hour=1, minute=0, second=0, microsecond=0)
    return timezone(timedelta(hours=2 if start <= utc < end else 1))


def berlin_day(stamp: str) -> str | None:
    if not isinstance(stamp, str):
        return None
    try:
        when = datetime.strptime(stamp, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    except ValueError:
        return None
    return when.astimezone(berlin_zone(when)).date().isoformat()


def daily_closed_pnl(closed) -> list:
    buckets = {}
    order = []
    for item in sorted(closed or [], key=lambda row: row.get("closed_utc") or ""):
        day = berlin_day(item.get("closed_utc"))
        pnl = item.get("pnl_usd")
        if day is None or pnl is None:
            continue
        if day not in buckets:
            order.append(day)
            buckets[day] = 0.0
        buckets[day] += pnl
    rows = [{"day": day, "pnl_usd": round(buckets[day], 2)} for day in order]
    return rows[-120:]


def today_pnl_pct(daily, deposits_usd) -> float | None:
    if deposits_usd is None or deposits_usd <= 0:
        return None
    now = datetime.now(timezone.utc)
    today = now.astimezone(berlin_zone(now)).date().isoformat()
    amount = 0.0
    for row in daily or []:
        if row.get("day") == today:
            amount = row.get("pnl_usd") or 0.0
    return round(amount / deposits_usd * 100.0, 2)


def cashflow_curve(events, account_usd: float) -> list:
    ordered = sorted((event for event in events if event.get("time")), key=lambda event: event["time"])
    points = []
    running = 0.0
    if ordered:
        points.append({"t": ordered[0]["time"], "value_usd": 0.0})
    for event in ordered:
        running += event["signed"]
        points.append({"t": event["time"], "value_usd": round(running, 2)})
    points.append({"t": now_utc(), "value_usd": round(account_usd, 2)})
    return points


def fill_activity(fill: dict, fx: float):
    if not isinstance(fill, dict):
        return None
    coin = clean_coin(fill)
    if coin is None:
        return None
    direction = str(fill.get("dir") or "")
    lowered = direction.lower()
    side = "Long" if "long" in lowered else "Short" if "short" in lowered else None
    if lowered.startswith("close"):
        kind = "close"
        verb = "closed"
    elif lowered.startswith("open"):
        kind = "open"
        verb = "opened"
    else:
        kind = "fill"
        verb = "fill"
    price = num(fill.get("px"))
    size = num(fill.get("sz"))
    notional = abs(price * size) if price is not None and size is not None else None
    pnl = num(fill.get("closedPnl")) if kind == "close" else None
    label = " ".join(part for part in (coin, side, verb) if part)
    return {
        "kind": kind,
        "coin": coin,
        "side": side,
        "label": label,
        "usd": money(notional) if notional is not None else None,
        "pnl_usd": money(pnl) if pnl is not None else None,
        "pnl_eur": to_eur(pnl, fx) if pnl is not None else None,
        "time": ms_to_utc(fill.get("time")),
    }


def spot_stable_usd(spot: dict) -> tuple[float, float]:
    total = 0.0
    free = 0.0
    for balance in spot.get("balances") or []:
        if not isinstance(balance, dict):
            continue
        coin = str(balance.get("coin") or "").upper()
        if coin not in ("USDC", "USDT", "USD"):
            continue
        held = num(balance.get("total")) or 0.0
        locked = num(balance.get("hold")) or 0.0
        total += held
        free += max(held - locked, 0.0)
    return total, free


def trigger_prices(coin: str, orders) -> tuple[float | None, float | None]:
    stop = None
    take = None
    for order in orders or []:
        if not isinstance(order, dict) or str(order.get("coin") or "") != coin:
            continue
        kind = str(order.get("orderType") or "").lower()
        protective = "stop" in kind or "take" in kind
        if not protective and not (order.get("reduceOnly") and order.get("isPositionTpsl")):
            continue
        price = num(order.get("triggerPx"))
        if price is None:
            price = num(order.get("limitPx"))
        if price is None:
            continue
        if "stop" in kind and stop is None:
            stop = price
        elif "take" in kind and take is None:
            take = price
    return stop, take


def map_hyperliquid_position(raw: dict, mids: dict, orders, fx):
    position = raw.get("position") if isinstance(raw.get("position"), dict) else raw
    if not isinstance(position, dict):
        return None
    coin = clean_coin(position)
    size_coins = num(position.get("szi"))
    if coin is None or size_coins is None or size_coins == 0:
        return None
    leverage = position.get("leverage")
    leverage_value = clean_leverage(leverage.get("value") if isinstance(leverage, dict) else leverage)
    margin = num(position.get("marginUsed"))
    notional = num(position.get("positionValue"))
    if notional is not None:
        notional = abs(notional)
    entry = clean_price(num(position.get("entryPx")))
    mark = clean_price(num(mids.get(coin)) if isinstance(mids, dict) else None)
    if mark is None and notional is not None and size_coins:
        mark = clean_price(notional / abs(size_coins))
    upnl = num(position.get("unrealizedPnl"))
    roe = num(position.get("returnOnEquity"))
    upnl_pct = None if roe is None else round(roe * 100.0, 2)
    stop, take = trigger_prices(coin, orders)
    liquidation = clean_price(num(position.get("liquidationPx")))
    return {
        "coin": coin,
        "side": "Long" if size_coins > 0 else "Short",
        "leverage": leverage_value,
        "stake_eur": to_eur(margin, fx) if margin is not None else None,
        "stake_usd": money(margin) if margin is not None else None,
        "size_eur": to_eur(notional, fx) if notional is not None else None,
        "size_usd": money(notional) if notional is not None else None,
        "entry": entry,
        "mark": mark,
        "pnl_eur": to_eur(upnl, fx) if upnl is not None else None,
        "pnl_usd": money(upnl) if upnl is not None else None,
        "pnl_pct": upnl_pct,
        "stop": clean_price(stop),
        "take_profit": clean_price(take),
        "liquidation": liquidation,
    }


def fill_oid(fill: dict) -> int | None:
    parsed = num(fill.get("oid"))
    if parsed is None:
        return None
    whole = int(parsed)
    if whole <= 0 or abs(parsed - whole) > 1e-6:
        return None
    return whole


def close_group_key(fill: dict):
    # One stop or take-profit often fills in several pieces. Same oid is one trade.
    # Without an oid, fills of the same coin and direction inside 5 seconds are one trade.
    coin = clean_coin(fill) or ""
    oid = fill_oid(fill)
    if oid is not None:
        return ("oid", coin, oid)
    direction = str(fill.get("dir") or "")
    stamp = num(fill.get("time")) or 0
    return ("time", coin, direction, int(stamp // 5000))


def group_closed_fills(fills, fx: float) -> list:
    groups: dict = {}
    order = []
    for fill in fills or []:
        if not isinstance(fill, dict):
            continue
        mapped = map_hyperliquid_fill(fill, fx)
        if mapped is None:
            continue
        key = close_group_key(fill)
        bucket = groups.get(key)
        if bucket is None:
            bucket = []
            groups[key] = bucket
            order.append(key)
        bucket.append(fill)
    trades = []
    for key in order:
        parts = groups[key]
        pnl = sum(num(part.get("closedPnl")) or 0.0 for part in parts)
        latest = max(parts, key=lambda part: num(part.get("time")) or 0)
        mapped = map_hyperliquid_fill(latest, fx)
        if mapped is None:
            continue
        notional = 0.0
        for part in parts:
            price = num(part.get("px"))
            size = num(part.get("sz"))
            if price is not None and size is not None:
                notional += abs(price * size)
        mapped["pnl_usd"] = money(pnl)
        mapped["pnl_eur"] = to_eur(pnl, fx)
        mapped["pnl_pct"] = round(pnl / notional * 100.0, 2) if notional else None
        trades.append(mapped)
    trades.sort(key=lambda item: item.get("closed_utc") or "", reverse=True)
    return trades


def trade_score(trades: list) -> dict:
    pnls = [item.get("pnl_usd") or 0.0 for item in trades]
    wins = sum(1 for pnl in pnls if pnl > 0)
    losses = sum(1 for pnl in pnls if pnl < 0)
    decided = wins + losses
    win_sum = sum(pnl for pnl in pnls if pnl > 0)
    loss_sum = sum(pnl for pnl in pnls if pnl < 0)
    if not trades:
        factor = None
    elif loss_sum < 0:
        factor = round(win_sum / abs(loss_sum), 2)
    elif win_sum > 0:
        factor = None
    else:
        factor = 0.0
    return {
        "wins": wins,
        "losses": losses,
        "win_rate_pct": round(wins / len(trades) * 100.0, 1) if trades else None,
        "profit_factor": factor,
        "gross_pnl_usd": money(sum(pnls)),
        "decided": decided,
    }


def fee_total(fills) -> float:
    total = 0.0
    for fill in fills or []:
        if isinstance(fill, dict):
            total += num(fill.get("fee")) or 0.0
    return total


def funding_cash(events) -> float | None:
    # userFunding delta.usdc is cash: positive was received.
    # Position cumFunding.sinceOpen is the opposite sign.
    if events is None:
        return None
    total = 0.0
    for row in events:
        if not isinstance(row, dict):
            continue
        delta = row.get("delta") if isinstance(row.get("delta"), dict) else row
        if not isinstance(delta, dict):
            continue
        total += num(delta.get("usdc")) or 0.0
    return total


def open_funding_cash(raw_positions) -> float | None:
    total = 0.0
    known = False
    for raw in raw_positions or []:
        if not isinstance(raw, dict):
            continue
        position = raw.get("position") if isinstance(raw.get("position"), dict) else raw
        if not isinstance(position, dict):
            continue
        funding = position.get("cumFunding") if isinstance(position.get("cumFunding"), dict) else {}
        value = num(funding.get("allTime"))
        if value is None:
            value = num(funding.get("sinceOpen"))
        if value is None:
            continue
        known = True
        total += -value
    if not known:
        return None
    return total


def map_hyperliquid_fill(fill: dict, fx):
    if not isinstance(fill, dict):
        return None
    direction = str(fill.get("dir") or "")
    closed = num(fill.get("closedPnl"))
    if not direction.lower().startswith("close") and (closed is None or closed == 0):
        return None
    coin = clean_coin(fill)
    if coin is None:
        return None
    side = None
    lowered = direction.lower()
    if "long" in lowered:
        side = "Long"
    elif "short" in lowered:
        side = "Short"
    notional = None
    price = num(fill.get("px"))
    size = num(fill.get("sz"))
    if price is not None and size is not None:
        notional = abs(price * size)
    pnl_pct = None
    if closed is not None and notional:
        pnl_pct = round(closed / notional * 100.0, 2)
    return {
        "coin": coin,
        "side": side,
        "pnl_eur": to_eur(closed, fx) if closed is not None else None,
        "pnl_usd": money(closed) if closed is not None else None,
        "pnl_pct": pnl_pct,
        "closed_utc": ms_to_utc(fill.get("time")),
    }


def build_hyperliquid_public(
    perp: dict,
    spot: dict,
    fills,
    orders,
    deposits_usd,
    fx: float,
    mids=None,
    cashflows=None,
    history=None,
    staked_usd: float = 0.0,
    funding=None,
    saved_funding=None,
) -> dict:
    margin = perp.get("marginSummary") if isinstance(perp.get("marginSummary"), dict) else {}
    perps_usd = num(margin.get("accountValue")) or 0.0
    spot_total, spot_free = spot_stable_usd(spot if isinstance(spot, dict) else {})
    account_usd = perps_usd + spot_total + (staked_usd or 0.0)
    stake_usd = num(margin.get("totalMarginUsed")) or 0.0
    available_usd = num(perp.get("withdrawable"))
    if available_usd is None:
        available_usd = max(account_usd - stake_usd, 0.0)
    available_usd += spot_free
    mids = mids if isinstance(mids, dict) else {}
    positions = []
    raw_positions = perp.get("assetPositions") or []
    for raw in raw_positions:
        if isinstance(raw, dict):
            mapped = map_hyperliquid_position(raw, mids, orders, fx)
            if mapped:
                positions.append(mapped)
    if stake_usd == 0 and positions:
        stake_usd = round(sum(item["stake_usd"] or 0.0 for item in positions), 2)
    closed = group_closed_fills(fills, fx)
    score = trade_score(closed)
    wins = score["wins"]
    losses = score["losses"]
    cash_funding = funding_cash(funding)
    if cash_funding is None and saved_funding is not None:
        cash_funding = saved_funding
    if cash_funding is None:
        cash_funding = open_funding_cash(raw_positions)
    long_usd = sum(item["size_usd"] or 0.0 for item in positions if item.get("side") == "Long")
    short_usd = sum(item["size_usd"] or 0.0 for item in positions if item.get("side") == "Short")
    notional_usd = num(margin.get("totalNtlPos"))
    if notional_usd is None:
        notional_usd = long_usd + short_usd
    account_leverage = round(notional_usd / account_usd, 2) if account_usd else 0
    activity = []
    for event in cashflows or []:
        activity.append(
            {
                "kind": event["kind"],
                "label": event["label"],
                "usd": event["usd"],
                "pnl_usd": None,
                "pnl_eur": None,
                "time": event.get("time"),
            }
        )
    for fill in fills or []:
        mapped = fill_activity(fill, fx)
        if mapped:
            activity.append(mapped)
    activity.sort(key=lambda item: item.get("time") or "", reverse=True)
    curve = collapse_curve(history or cashflow_curve(cashflows or [], account_usd))
    if curve and curve[-1]["value_usd"] != round(account_usd, 2):
        curve = list(curve) + [{"t": now_utc(), "value_usd": round(account_usd, 2)}]
    pnl_curve = trading_pnl_curve(curve, cashflows, deposits_usd, account_usd)
    daily = daily_closed_pnl(closed)
    btc_raw = num(mids.get("BTC")) if isinstance(mids, dict) else None
    btc_price = money(btc_raw) if btc_raw and btc_raw > 0 else None
    btc_equivalent = round(account_usd / btc_price, 8) if btc_price else None
    net_deposited = None if deposits_usd is None else money(deposits_usd)
    realized = sum(num(fill.get("closedPnl")) or 0.0 for fill in (fills or []) if isinstance(fill, dict))
    unrealized = sum(item["pnl_usd"] or 0.0 for item in positions)
    if deposits_usd is None:
        pnl_usd = realized + unrealized
        pnl_pct = None
    else:
        pnl_usd = account_usd - deposits_usd
        pnl_pct = round(pnl_usd / deposits_usd * 100.0, 2) if deposits_usd else 0
    if account_usd > 0 and stake_usd is not None:
        stake_pct = round(stake_usd / account_usd * 100.0, 2)
    elif stake_usd == 0:
        stake_pct = 0
    else:
        stake_pct = None
    return {
        "updated_utc": now_utc(),
        "status": "Live" if account_usd > 0 or positions else "Awaiting deposit",
        "account_eur": to_eur(account_usd, fx),
        "account_usd": money(account_usd),
        "perps_usd": money(perps_usd),
        "perps_eur": to_eur(perps_usd, fx),
        "spot_usd": money(spot_total),
        "spot_eur": to_eur(spot_total, fx),
        "staked_usd": money(staked_usd or 0.0),
        "staked_eur": to_eur(staked_usd or 0.0, fx),
        "unrealized_usd": money(unrealized),
        "unrealized_eur": to_eur(unrealized, fx),
        "account_leverage": account_leverage,
        "wins": wins,
        "losses": losses,
        "win_rate_pct": score["win_rate_pct"],
        "profit_factor": score["profit_factor"],
        "gross_pnl_usd": score["gross_pnl_usd"],
        "funding_usd": money(cash_funding) if cash_funding is not None else None,
        "fees_usd": money(fee_total(fills)),
        "max_slots": MAX_SLOTS,
        "long_usd": money(long_usd),
        "short_usd": money(short_usd),
        "notional_usd": money(notional_usd),
        "btc_price_usd": btc_price,
        "btc_equivalent": btc_equivalent,
        "net_deposited_usd": net_deposited,
        "curve": curve,
        "pnl_curve": pnl_curve,
        "daily_pnl": daily,
        "max_drawdown_pct": max_drawdown_pct(pnl_curve, net_deposited),
        "daily_pnl_pct": today_pnl_pct(daily, net_deposited),
        "activity": activity[:HISTORY_KEEP],
        "stake_eur": to_eur(stake_usd, fx),
        "stake_usd": money(stake_usd),
        "stake_pct": stake_pct,
        "available_eur": to_eur(available_usd, fx),
        "available_usd": money(available_usd),
        "pnl_eur": to_eur(pnl_usd, fx),
        "pnl_usd": money(pnl_usd),
        "pnl_pct": None if pnl_pct is None else round(pnl_pct, 2),
        "open_count": len(positions),
        "open_trades": positions,
        "closed_trades": closed[:HISTORY_KEEP],
    }


def fetch_live_public() -> dict:
    address = load_hyperliquid_address()
    perp = hl_info({"type": "clearinghouseState", "user": address})
    if not isinstance(perp, dict):
        raise PublishBlocked("empty exchange state")
    spot = {}
    fills = []
    orders = []
    deposits = None
    cashflows = []
    history = []
    staked = 0.0
    mids = {}
    funding = None
    try:
        fetched = hl_info({"type": "spotClearinghouseState", "user": address})
        if isinstance(fetched, dict):
            spot = fetched
    except (OSError, urllib.error.URLError, TimeoutError, json.JSONDecodeError):
        spot = {}
    fills = hl_info({"type": "userFills", "user": address})
    if not isinstance(fills, list):
        raise PublishBlocked("fills")
    orders = hl_info({"type": "frontendOpenOrders", "user": address})
    if not isinstance(orders, list):
        raise PublishBlocked("orders")
    ledger = hl_info({"type": "userNonFundingLedgerUpdates", "user": address})
    if not isinstance(ledger, list):
        raise PublishBlocked("ledger")
    deposits, cashflows = read_cashflows(ledger)
    history = account_history(hl_info({"type": "portfolio", "user": address}))
    try:
        fetched = hl_info({"type": "delegatorSummary", "user": address}, timeout=12, attempts=1)
        if isinstance(fetched, dict):
            staked = num(fetched.get("delegated")) or 0.0
    except (OSError, urllib.error.URLError, TimeoutError, json.JSONDecodeError):
        staked = 0.0
    try:
        fetched = hl_info({"type": "allMids"})
        if isinstance(fetched, dict):
            mids = fetched
    except (OSError, urllib.error.URLError, TimeoutError, json.JSONDecodeError):
        mids = {}
    try:
        fetched = hl_info({"type": "userFunding", "user": address, "startTime": 0}, timeout=20)
        if isinstance(fetched, list):
            funding = fetched
    except (OSError, urllib.error.URLError, TimeoutError, json.JSONDecodeError):
        funding = None
    saved_funding = None if funding is not None else saved_metric("funding_usd")
    try:
        fx = fetch_usd_to_eur()
    except (OSError, urllib.error.URLError, TimeoutError, json.JSONDecodeError):
        fx = None
    if fx is None:
        fx = 0.935
    return build_hyperliquid_public(
        perp, spot, fills, orders, deposits, fx, mids, cashflows, history, staked, funding, saved_funding
    )


def published_age_seconds():
    if not DATA.is_file():
        return None
    try:
        current = json.loads(DATA.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        return None
    stamp = current.get("updated_utc") if isinstance(current, dict) else None
    if not isinstance(stamp, str) or not TIME_RE.match(stamp):
        return None
    parsed = datetime.strptime(stamp, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    return (datetime.now(timezone.utc) - parsed).total_seconds()


def sync_once(push: bool) -> str:
    payload = fetch_live_public()
    text = render_public(payload)
    figures_changed = existing_fingerprint() != fingerprint(payload)
    age = published_age_seconds()
    clock_due = age is None or age >= HEARTBEAT_SECONDS
    changed = figures_changed or clock_due
    if changed:
        DATA.write_text(text, encoding="utf-8", newline="\n")
    if not (REPO / ".git").is_dir():
        return "wrote" if changed else "unchanged"
    if changed:
        commit_data()
    if push and (changed or ahead_of_origin()):
        push_data()
        return "published" if changed else "pushed"
    return "published" if changed else "unchanged"


def hold_lock():
    LOCK.parent.mkdir(parents=True, exist_ok=True)
    handle = open(LOCK, "a+b")
    if handle.seek(0, os.SEEK_END) == 0:
        handle.write(b"\0")
        handle.flush()
    handle.seek(0)
    try:
        import msvcrt
        msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
    except OSError:
        handle.close()
        return None
    return handle


def watch() -> int:
    lock = hold_lock()
    if lock is None:
        log("already running")
        return 0
    log("watching")
    last_logged = None
    last_log_at = 0.0
    try:
        while True:
            try:
                result = sync_once(push=True)
            except PublishBlocked as exc:
                result = f"blocked: {exc}"
            except Exception as exc:
                result = f"error: {type(exc).__name__}: {exc}"
            now = time.time()
            if result != last_logged or (result != "unchanged" and now - last_log_at > 300):
                log(result)
                last_logged = result
                last_log_at = now
            time.sleep(15)
    finally:
        lock.close()


def self_test() -> int:
    fx = 0.9343
    nasty_open = {
        "coin": "BTC-USD",
        "side": "buy",
        "leverage": 2,
        "margin_usd": 50,
        "entry_price": 90000,
        "mark_price": 91000,
        "unrealized_pnl_usd": 5,
        "stop_loss": 88000,
        "take_profit": 95000,
        "tx_hash": "ab" * 32,
        "wallet": "0x0000000000000000000000000000000000000001",
        "notes": "erd1qqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqq",
        "owner": "Sample Owner",
    }
    state = {
        "meta": {
            "fund_name": "Sample Fund",
            "owner": "Sample Owner",
            "updated_utc": "2026-12-25T19:46:40Z",
            "status": "Pending approval",
            "active_strategy": "Pending approval",
        },
        "funding": {
            "multiversx_deposit_address": "erd1qqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqq",
            "evm_wallet_address": "0x0000000000000000000000000000000000000001",
        },
        "portfolio": {
            "nav_usd": 100,
            "nav_eur": 93.43,
            "usd_to_eur": fx,
            "available_margin_usd": 50,
            "margin_used_usd": 50,
            "total_pnl_usd": 5,
            "total_pnl_pct": 5,
        },
        "open_positions": [nasty_open],
        "recent_trades": [
            {
                "coin": "ETH",
                "side": "short",
                "realized_pnl_usd": -3.5,
                "realized_pnl_pct": -1.25,
                "timestamp_utc": f"2026-12-25T18:{minute:02d}:00Z",
                "tx_hash": "cd" * 32,
                "notes": "0x0000000000000000000000000000000000000001",
            }
            for minute in range(12)
        ],
    }
    payload = build_public(state)
    text = render_public(payload)
    assert payload["status"] == "Pending Approval"
    assert payload["account_eur"] == 93.43
    assert payload["stake_eur"] == 46.72
    assert payload["stake_pct"] == 50.0
    assert payload["open_count"] == 1
    trade = payload["open_trades"][0]
    assert trade["coin"] == "BTC"
    assert trade["side"] == "Long"
    assert trade["leverage"] == 2
    assert trade["stake_usd"] == 50.0
    assert trade["size_usd"] == 100.0
    assert trade["pnl_pct"] == 10.0
    assert trade["stop"] == 88000
    assert trade["take_profit"] == 95000
    assert len(payload["closed_trades"]) == 12
    assert payload["closed_trades"][0]["closed_utc"].endswith("11:00Z")
    assert payload["closed_trades"][0]["side"] == "Short"
    assert "erd1" not in text.lower()
    assert "0x" not in text.lower()
    assert "owner" not in text.lower()
    later = dict(payload)
    later["updated_utc"] = "2020-01-01T00:00:00Z"
    assert fingerprint(payload) == fingerprint(later)
    try:
        assert_public_safe('{"owner": "hidden", "note": "0x0000000000000000000000000000000000000001"}')
    except PublishBlocked:
        pass
    else:
        raise AssertionError("scanner allowed a secret")
    real = build_public(load_state())
    real_text = render_public(real)
    assert real["open_trades"] == []
    assert "erd1" not in real_text.lower()
    assert "0x" not in real_text.lower()
    live = build_hyperliquid_public(
        {
            "marginSummary": {"accountValue": "104.84", "totalMarginUsed": "20"},
            "withdrawable": "84.84",
            "assetPositions": [
                {
                    "position": {
                        "coin": "BTC",
                        "szi": "0.001",
                        "leverage": {"value": 5},
                        "entryPx": "90000",
                        "positionValue": "91",
                        "unrealizedPnl": "1",
                        "returnOnEquity": "0.05",
                        "marginUsed": "20",
                        "liquidationPx": "80000",
                        "cumFunding": {"allTime": "-1.5", "sinceOpen": "-1.5"},
                    }
                }
            ],
        },
        {"balances": []},
        [
            {
                "coin": "ETH",
                "dir": "Close Short",
                "px": "3000",
                "sz": "0.1",
                "closedPnl": "-3.5",
                "time": 1766688660000,
                "hash": "0x" + "ab" * 32,
            }
        ],
        [
            {"coin": "BTC", "orderType": "Stop Market", "triggerPx": "88000"},
            {"coin": "BTC", "orderType": "Take Profit Market", "triggerPx": "95000"},
        ],
        100.0,
        0.935,
        {"BTC": "50000"},
    )
    live_text = render_public(live)
    assert live["account_usd"] == 104.84
    assert live["pnl_usd"] == 4.84
    assert live["btc_price_usd"] == 50000.0
    assert live["btc_equivalent"] == round(104.84 / 50000, 8)
    assert live["net_deposited_usd"] == 100.0
    assert live["pnl_curve"][-1]["pnl_usd"] == 4.84
    assert live["daily_pnl"][0]["pnl_usd"] == -3.5
    assert live["max_drawdown_pct"] == 0.0
    assert live["daily_pnl_pct"] == 0.0
    assert live["open_trades"][0]["side"] == "Long"
    assert live["open_trades"][0]["leverage"] == 5
    assert live["open_trades"][0]["stop"] == 88000
    assert live["open_trades"][0]["take_profit"] == 95000
    assert live["open_trades"][0]["pnl_pct"] == 5.0
    assert live["open_trades"][0]["liquidation"] == 80000
    assert live["wins"] == 0
    assert live["losses"] == 1
    assert live["win_rate_pct"] == 0.0
    assert live["profit_factor"] == 0.0
    assert live["gross_pnl_usd"] == -3.5
    assert live["fees_usd"] == 0.0
    assert live["funding_usd"] == 1.5
    assert live["max_slots"] == 6
    assert live["closed_trades"][0]["side"] == "Short"
    assert "0x" not in live_text.lower()
    assert "ab" * 16 not in live_text.lower()
    moved = json.loads(live_text)
    moved["curve"][-1]["t"] = "2020-01-01T00:00:00Z"
    moved["curve"][-1]["value_usd"] = 1
    moved["pnl_curve"][-1]["pnl_usd"] = 99
    moved["btc_price_usd"] = 1
    moved["btc_equivalent"] = 1
    moved["account_usd"] = 1
    moved["pnl_usd"] = 99
    moved["open_trades"][0]["mark"] = 1
    moved["open_trades"][0]["pnl_usd"] = 50
    moved["open_trades"][0]["size_usd"] = 1
    assert fingerprint(live) == fingerprint(moved)
    stopped = json.loads(live_text)
    stopped["open_trades"][0]["stop"] = 1
    assert fingerprint(live) != fingerprint(stopped)
    separated = build_hyperliquid_public(
        {
            "marginSummary": {"accountValue": "110", "totalMarginUsed": "0"},
            "withdrawable": "110",
            "assetPositions": [],
        },
        {"balances": []},
        [],
        [],
        100.0,
        1.0,
        {"BTC": "50000"},
        [{"kind": "deposit", "label": "Deposit", "usd": 100.0, "signed": 100.0, "time": "2026-12-26T07:00:00Z"}],
        [
            {"t": "2026-12-26T06:00:00Z", "value_usd": 0.0},
            {"t": "2026-12-26T07:00:00Z", "value_usd": 100.0},
            {"t": "2026-12-26T08:00:00Z", "value_usd": 110.0},
        ],
    )
    assert separated["pnl_curve"][0]["pnl_usd"] == 0.0
    assert separated["pnl_curve"][-1]["pnl_usd"] == 10.0
    assert separated["net_deposited_usd"] == 100.0
    assert "0x" not in render_public(separated).lower()
    grouped = build_hyperliquid_public(
        {"marginSummary": {"accountValue": "100", "totalMarginUsed": "0"}, "withdrawable": "100", "assetPositions": []},
        {"balances": []},
        [
            {"coin": "SOL", "dir": "Close Long", "px": "100", "sz": "1", "closedPnl": "2.0", "time": 1000, "oid": 7, "fee": "0.1"},
            {"coin": "SOL", "dir": "Close Long", "px": "101", "sz": "1", "closedPnl": "1.0", "time": 2000, "oid": 7, "fee": "0.1"},
            {"coin": "SOL", "dir": "Close Long", "px": "90", "sz": "1", "closedPnl": "-4.0", "time": 20000, "oid": 8, "fee": "0.05"},
            {"coin": "DOGE", "dir": "Close Short", "px": "0.1", "sz": "10", "closedPnl": "-0.2", "time": 30000, "fee": "0.01"},
            {"coin": "DOGE", "dir": "Close Short", "px": "0.1", "sz": "10", "closedPnl": "-0.3", "time": 34000, "fee": "0.01"},
        ],
        [],
        100.0,
        1.0,
        {"BTC": "50000"},
        funding=[{"delta": {"usdc": "0.4", "type": "funding"}}],
    )
    assert len(grouped["closed_trades"]) == 3
    assert grouped["wins"] == 1
    assert grouped["losses"] == 2
    assert grouped["win_rate_pct"] == 33.3
    assert grouped["profit_factor"] == round(3.0 / 4.5, 2)
    assert grouped["gross_pnl_usd"] == -1.5
    assert grouped["fees_usd"] == 0.27
    assert grouped["funding_usd"] == 0.4
    assert grouped["closed_trades"][0]["pnl_usd"] == -0.5
    print("self-test ok")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="Publish the sanitized Crypto Fund dashboard snapshot.")
    parser.add_argument("--self-test", action="store_true")
    parser.add_argument("--write", action="store_true", help="Write data.json without git.")
    parser.add_argument("--once", action="store_true", help="Write, commit, and push if figures changed.")
    parser.add_argument("--watch", action="store_true", help="Keep publishing whenever the figures change.")
    args = parser.parse_args()
    if args.self_test:
        return self_test()
    if args.watch:
        return watch()
    try:
        if args.write:
            result = sync_once(push=False)
        else:
            result = sync_once(push=True)
    except PublishBlocked as exc:
        log(f"blocked: {exc}")
        print(f"blocked: {exc}", file=sys.stderr)
        return 1
    except (OSError, urllib.error.URLError, TimeoutError, json.JSONDecodeError) as exc:
        log(f"error: {exc}")
        print(f"error: {exc}", file=sys.stderr)
        return 1
    log(result)
    print(result)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
