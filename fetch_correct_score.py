"""足球比赛波胆（Correct Score）赔率定时采集脚本（基于 Smarkets 公开行情接口）。"""

from __future__ import annotations

import argparse
import csv
import json
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from config import (
    DATA_DIR,
    DEFAULT_LOOKAHEAD_DAYS,
    MAX_RETRIES,
    REQUEST_TIMEOUT_SECONDS,
    SMARKETS_API_BASE,
    SMARKETS_LEAGUE_MAP,
)

CN_TZ = timezone(timedelta(hours=8))

SCORE_NAME_TO_COL: Dict[str, str] = {
    "0 - 0": "score_0_0",
    "1 - 0": "score_1_0",
    "2 - 0": "score_2_0",
    "2 - 1": "score_2_1",
    "3 - 0": "score_3_0",
    "3 - 1": "score_3_1",
    "3 - 2": "score_3_2",
    "1 - 1": "score_1_1",
    "2 - 2": "score_2_2",
    "3 - 3": "score_3_3",
    "0 - 1": "score_0_1",
    "0 - 2": "score_0_2",
    "1 - 2": "score_1_2",
    "0 - 3": "score_0_3",
    "1 - 3": "score_1_3",
    "2 - 3": "score_2_3",
    "any other home win": "score_other_home",
    "any other draw": "score_other_draw",
    "any other away win": "score_other_away",
}

SCORE_COLUMNS: List[str] = list(SCORE_NAME_TO_COL.values())

CSV_HEADERS: List[str] = [
    "recorded_at_cst",
    "league_region",
    "league_name",
    "league_slug",
    "event_id",
    "kickoff_cst",
    "match_status",
    "match_name",
    "provider",
    *SCORE_COLUMNS,
]


def smarkets_price_to_decimal(price_bps: Any) -> Optional[float]:
    if price_bps is None or isinstance(price_bps, bool):
        return None
    try:
        val = float(price_bps)
    except (ValueError, TypeError):
        return None
    if val <= 0 or val > 10000:
        return None
    return round(10000.0 / val, 2)


def extract_league_slug(full_slug: Optional[str]) -> str:
    if not full_slug:
        return ""
    parts = [p for p in str(full_slug).strip("/").split("/") if p]
    if len(parts) >= 3 and parts[0] == "sport" and parts[1] == "football":
        return parts[2].lower()
    return ""


def normalize_score_column(contract_name: Optional[str]) -> Optional[str]:
    if not contract_name:
        return None
    cleaned = " ".join(str(contract_name).strip().lower().split())
    if cleaned in SCORE_NAME_TO_COL:
        return SCORE_NAME_TO_COL[cleaned]
    compact = " ".join(cleaned.replace("-", " - ").split())
    return SCORE_NAME_TO_COL.get(compact)


def format_kickoff_cst(iso_date: Optional[str]) -> str:
    if not iso_date:
        return ""
    try:
        cleaned = iso_date.replace("Z", "+00:00")
        dt = datetime.fromisoformat(cleaned)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(CN_TZ).strftime("%Y-%m-%d %H:%M")
    except ValueError:
        return str(iso_date)


def format_match_status(state: Optional[str]) -> str:
    s = str(state or "").lower()
    if s == "upcoming":
        return "未开赛"
    if s == "live":
        return "进行中"
    if s == "ended":
        return "已完赛"
    return s or "未知"


def request_json(url: str) -> Optional[Any]:
    headers = {
        "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 Chrome/128.0.0.0 Safari/537.36",
        "Accept": "application/json",
    }
    for attempt in range(1, MAX_RETRIES + 2):
        req = urllib.request.Request(url, headers=headers, method="GET")
        try:
            with urllib.request.urlopen(req, timeout=REQUEST_TIMEOUT_SECONDS) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            if 400 <= exc.code < 500 and exc.code != 429:
                print(f"[警告] Smarkets HTTP {exc.code}: {url}", file=sys.stderr)
                return None
            if attempt <= MAX_RETRIES:
                time.sleep(1.5 * attempt)
                continue
            return None
        except (urllib.error.URLError, TimeoutError, json.JSONDecodeError):
            if attempt <= MAX_RETRIES:
                time.sleep(1.5 * attempt)
                continue
            return None
    return None


def chunk_list(items: List[str], size: int) -> List[List[str]]:
    return [items[i : i + size] for i in range(0, len(items), size)]


def fetch_target_events(lookahead_days: int, max_pages: int = 20) -> List[Dict[str, Any]]:
    now_utc = datetime.now(timezone.utc)
    max_utc = (now_utc + timedelta(days=max(0, lookahead_days) + 1)).strftime("%Y-%m-%dT%H:%M:%SZ")
    query = urllib.parse.urlencode(
        [
            ("type", "football_match"),
            ("state", "upcoming"),
            ("state", "live"),
            ("start_datetime_max", max_utc),
            ("limit", "50"),
        ]
    )
    next_url: Optional[str] = f"{SMARKETS_API_BASE}/events/?{query}"
    matched_events: List[Dict[str, Any]] = []
    seen_ids = set()
    page_count = 0

    while next_url and page_count < max_pages:
        payload = request_json(next_url)
        if not isinstance(payload, dict):
            break
        for ev in payload.get("events") or []:
            if not isinstance(ev, dict):
                continue
            ev_id = str(ev.get("id") or "").strip()
            if not ev_id or ev_id in seen_ids:
                continue
            league_slug = extract_league_slug(ev.get("full_slug"))
            if league_slug not in SMARKETS_LEAGUE_MAP:
                continue
            seen_ids.add(ev_id)
            ev["_league_slug"] = league_slug
            matched_events.append(ev)
        next_page = (payload.get("pagination") or {}).get("next_page")
        next_url = f"{SMARKETS_API_BASE}/events/{next_page}" if next_page else None
        page_count += 1

    return matched_events


def build_correct_score_rows(
    events: List[Dict[str, Any]],
    markets_by_event: Dict[str, str],
    contracts_by_market: Dict[str, List[Dict[str, Any]]],
    quotes_by_contract: Dict[str, Dict[str, Any]],
    recorded_at_cst: str,
) -> List[Dict[str, Any]]:
    rows: List[Dict[str, Any]] = []
    for ev in events:
        ev_id = str(ev.get("id") or "")
        market_id = markets_by_event.get(ev_id)
        if not market_id:
            continue
        contracts = contracts_by_market.get(market_id) or []
        if not contracts:
            continue
        league_slug = ev.get("_league_slug") or extract_league_slug(ev.get("full_slug"))
        league_meta = SMARKETS_LEAGUE_MAP.get(league_slug, {"name": league_slug, "region": "其他"})
        row: Dict[str, Any] = {h: "" for h in CSV_HEADERS}
        row.update(
            {
                "recorded_at_cst": recorded_at_cst,
                "league_region": league_meta["region"],
                "league_name": league_meta["name"],
                "league_slug": league_slug,
                "event_id": ev_id,
                "kickoff_cst": format_kickoff_cst(ev.get("start_datetime")),
                "match_status": format_match_status(ev.get("state")),
                "match_name": str(ev.get("name") or "").strip(),
                "provider": "Smarkets",
            }
        )
        has_any_quote = False
        for contract in contracts:
            if not isinstance(contract, dict):
                continue
            col_name = normalize_score_column(contract.get("name"))
            if not col_name:
                continue
            cid = str(contract.get("id") or "")
            quote = quotes_by_contract.get(cid)
            if not isinstance(quote, dict):
                continue
            offers = quote.get("offers") or []
            if offers and isinstance(offers[0], dict):
                dec_odds = smarkets_price_to_decimal(offers[0].get("price"))
                if dec_odds is not None:
                    row[col_name] = dec_odds
                    has_any_quote = True
        if has_any_quote:
            rows.append(row)
    rows.sort(key=lambda r: (r["league_name"], r["kickoff_cst"], r["event_id"]))
    return rows


def save_rows_to_csv(rows: List[Dict[str, Any]], output_dir: Path, now_cst: datetime) -> Tuple[Path, Path]:
    output_dir.mkdir(parents=True, exist_ok=True)
    month_file = output_dir / f"correct_score_{now_cst.strftime('%Y-%m')}.csv"
    latest_file = output_dir / "latest_correct_score.csv"
    file_exists = month_file.exists() and month_file.stat().st_size > 0
    with month_file.open("a", encoding="utf-8-sig", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=CSV_HEADERS)
        if not file_exists:
            writer.writeheader()
        writer.writerows(rows)
    with latest_file.open("w", encoding="utf-8-sig", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=CSV_HEADERS)
        writer.writeheader()
        writer.writerows(rows)
    return month_file, latest_file


def run_correct_score_collection(
    lookahead_days: int = DEFAULT_LOOKAHEAD_DAYS,
    output_dir: Path = Path(DATA_DIR),
    dry_run: bool = False,
) -> List[Dict[str, Any]]:
    now_cst = datetime.now(CN_TZ)
    recorded_at_cst = now_cst.strftime("%Y-%m-%d %H:%M:%S")
    print(f"开始采集足球波胆赔率 (Smarkets) | 北京时间: {recorded_at_cst}")
    events = fetch_target_events(lookahead_days=lookahead_days)
    print(f"  - 命中目标联赛比赛数: {len(events)} 场")
    if not events:
        return []
    markets_by_event: Dict[str, str] = {}
    for batch in chunk_list([str(ev["id"]) for ev in events], 20):
        md = request_json(f"{SMARKETS_API_BASE}/events/{','.join(batch)}/markets/")
        if not isinstance(md, dict):
            continue
        for market in md.get("markets") or []:
            if isinstance(market, dict) and (market.get("market_type") or {}).get("name") == "CORRECT_SCORE":
                eid = str(market.get("event_id") or "")
                mid = str(market.get("id") or "")
                if eid and mid and eid not in markets_by_event:
                    markets_by_event[eid] = mid
    market_ids = list(markets_by_event.values())
    if not market_ids:
        return []
    contracts_by_market: Dict[str, List[Dict[str, Any]]] = {}
    quotes_by_contract: Dict[str, Dict[str, Any]] = {}
    for batch in chunk_list(market_ids, 20):
        joined = ",".join(batch)
        cd = request_json(f"{SMARKETS_API_BASE}/markets/{joined}/contracts/")
        if isinstance(cd, dict):
            for c in cd.get("contracts") or []:
                if isinstance(c, dict) and c.get("market_id"):
                    contracts_by_market.setdefault(str(c["market_id"]), []).append(c)
        qd = request_json(f"{SMARKETS_API_BASE}/markets/{joined}/quotes/")
        if isinstance(qd, dict):
            for cid, quote in qd.items():
                if isinstance(quote, dict):
                    quotes_by_contract[str(cid)] = quote
    rows = build_correct_score_rows(events, markets_by_event, contracts_by_market, quotes_by_contract, recorded_at_cst)
    print(f"波胆采集完成，共获取 {len(rows)} 场有效波胆盘口。")
    if not dry_run and rows:
        month_file, latest_file = save_rows_to_csv(rows, output_dir, now_cst)
        print(f"已写入: {month_file}, {latest_file}")
    return rows


def main() -> None:
    parser = argparse.ArgumentParser(description="每小时采集足球比赛波胆赔率")
    parser.add_argument("--days", type=int, default=DEFAULT_LOOKAHEAD_DAYS)
    parser.add_argument("--output-dir", type=str, default=DATA_DIR)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()
    run_correct_score_collection(args.days, Path(args.output_dir), args.dry_run)


if __name__ == "__main__":
    main()
