"""OddsSafari 11~14 家主流博彩公司盘口定时采集器。"""

from __future__ import annotations

import argparse
import concurrent.futures
import csv
import json
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from config import (
    DATA_DIR,
    DEFAULT_LOOKAHEAD_DAYS,
    MAX_RETRIES,
    ODDSSAFARI_API_BASE,
    ODDSSAFARI_LEAGUES,
    REQUEST_TIMEOUT_SECONDS,
    SNAPSHOT_DIR,
    SNAPSHOT_RETENTION_DAYS,
)

CN_TZ = timezone(timedelta(hours=8))
BENCHMARK_BOOKMAKERS = ("Bet365", "1xBet", "Betsson", "Interwetten", "William Hill", "Betano")

DETAIL_CSV_HEADERS = [
    "recorded_at_cst", "window_tag", "league_region", "league_name", "league_id",
    "event_id", "kickoff_cst", "home_team", "away_team", "bookmaker",
    "odds_1", "odds_x", "odds_2", "ah_line", "ah_home", "ah_away",
    "ou_line", "ou_over", "ou_under",
]

SUMMARY_CSV_HEADERS = [
    "recorded_at_cst", "window_tag", "league_region", "league_name", "event_id",
    "kickoff_cst", "home_team", "away_team", "bookmakers_1x2", "benchmark_bookmaker",
    "bench_1", "bench_x", "bench_2", "ah_main_line", "bookmakers_ah",
    "bench_ah_home", "bench_ah_away", "ou_main_line", "bookmakers_ou",
    "bench_ou_over", "bench_ou_under",
]


def parse_float(val: Any) -> Optional[float]:
    if val is None or val == "" or isinstance(val, bool):
        return None
    try:
        num = float(str(val).strip())
        return round(num, 3) if num > 0 else None
    except ValueError:
        return None


def parse_oddssafari_datetime_to_cst(raw_dt: Optional[str]) -> Tuple[Optional[datetime], str]:
    if not raw_dt:
        return None, ""
    text = str(raw_dt).strip()
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%dT%H:%M:%SZ"):
        try:
            dt_utc = datetime.strptime(text, fmt).replace(tzinfo=timezone.utc)
            dt_cst = dt_utc.astimezone(CN_TZ)
            return dt_cst, dt_cst.strftime("%Y-%m-%d %H:%M")
        except ValueError:
            continue
    return None, text


def request_json(url: str) -> Tuple[Optional[Dict[str, Any]], int]:
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/128.0.0.0 Safari/537.36",
        "Accept": "application/json",
    }
    for attempt in range(1, MAX_RETRIES + 2):
        req = urllib.request.Request(url, headers=headers, method="GET")
        try:
            with urllib.request.urlopen(req, timeout=REQUEST_TIMEOUT_SECONDS) as resp:
                data = json.loads(resp.read().decode("utf-8"))
                return (data if isinstance(data, dict) else None), resp.status
        except urllib.error.HTTPError as exc:
            if 400 <= exc.code < 500 and exc.code != 429:
                return None, exc.code
            if attempt <= MAX_RETRIES:
                time.sleep(1.2 * attempt)
                continue
            return None, exc.code
        except (urllib.error.URLError, TimeoutError, json.JSONDecodeError):
            if attempt <= MAX_RETRIES:
                time.sleep(1.2 * attempt)
                continue
            return None, 0
    return None, 0


def parse_1x2_market(payload: Optional[Dict[str, Any]], http_status: int) -> Dict[str, Any]:
    if not payload or http_status != 200:
        return {"status": f"http_{http_status}", "count": 0, "bookmakers": {}}
    bets = (payload.get("market") or {}).get("Bets") or []
    bookmakers: Dict[str, Dict[str, float]] = {}
    for bet in bets:
        if not isinstance(bet, dict):
            continue
        name = str(bet.get("BookmakerName") or "").strip()
        if not name:
            continue
        outcomes: Dict[str, float] = {}
        for o in bet.get("Outcomes") or []:
            if not isinstance(o, dict):
                continue
            code = str(o.get("OutcomeShortName") or o.get("OutcomeName") or "").strip().upper()
            q = parse_float(o.get("BetQuote"))
            if q is not None and code in ("1", "X", "2"):
                outcomes[code] = q
        if len(outcomes) == 3:
            bookmakers[name] = outcomes
    return {"status": "ok" if bookmakers else "empty", "count": len(bookmakers), "bookmakers": bookmakers}


def _find_best_main_line(payload: Dict[str, Any], prefer_line: Optional[str] = None) -> Tuple[str, Optional[int]]:
    grouping = payload.get("grouping")
    if not isinstance(grouping, dict):
        return "", None
    candidates: List[Tuple[int, int, int, str, Optional[int]]] = []
    for grp in grouping.get("groups") or []:
        if not isinstance(grp, dict):
            continue
        for mk in grp.get("markets") or []:
            if not isinstance(mk, dict):
                continue
            pname = str(mk.get("ParamName") or "").strip()
            pid = mk.get("ParamID")
            num_bkm = int(mk.get("NumOfBookmakers") or 0)
            is_main = 1 if mk.get("MainMarket") == 1 else 0
            is_pref = 1 if (prefer_line and pname == prefer_line) else 0
            candidates.append((is_main, num_bkm, is_pref, pname, pid))
    if not candidates:
        return "", None
    candidates.sort(key=lambda x: (x[0], x[1], x[2]), reverse=True)
    return candidates[0][3], candidates[0][4]


def parse_two_way_market(
    payload: Optional[Dict[str, Any]],
    http_status: int,
    side_a_codes: Tuple[str, ...],
    side_b_codes: Tuple[str, ...],
    side_a_key: str,
    side_b_key: str,
    prefer_line: Optional[str] = None,
) -> Dict[str, Any]:
    if not payload or http_status != 200:
        return {"status": f"http_{http_status}", "main_line": "", "count": 0, "bookmakers": {}}
    main_line, _ = _find_best_main_line(payload, prefer_line=prefer_line)
    bets = (payload.get("market") or {}).get("Bets") or []
    bookmakers: Dict[str, Dict[str, float]] = {}
    for bet in bets:
        if not isinstance(bet, dict):
            continue
        name = str(bet.get("BookmakerName") or "").strip()
        if not name:
            continue
        val_a: Optional[float] = None
        val_b: Optional[float] = None
        for o in bet.get("Outcomes") or []:
            if not isinstance(o, dict):
                continue
            code = str(o.get("OutcomeName") or o.get("OutcomeShortName") or "").strip().lower()
            q = parse_float(o.get("BetQuote"))
            if q is None:
                continue
            if code in side_a_codes:
                val_a = q
            elif code in side_b_codes:
                val_b = q
        if val_a is not None and val_b is not None:
            bookmakers[name] = {side_a_key: val_a, side_b_key: val_b}
    return {
        "status": "ok" if (bookmakers and main_line) else "empty",
        "main_line": main_line,
        "count": len(bookmakers),
        "bookmakers": bookmakers,
    }


def fetch_league_upcoming_events(league: Dict[str, Any], now_cst: datetime, lookahead_days: int) -> List[Dict[str, Any]]:
    lid = league["league_id"]
    url = f"{ODDSSAFARI_API_BASE}/get_league_page_market_type_markets?LeagueID={lid}&MarketTypeID=101&ScopeID=103&ParamID=0&Lang=en"
    payload, status = request_json(url)
    if not payload or status != 200:
        return []
    min_cst = now_cst - timedelta(hours=1)
    max_cst = now_cst + timedelta(days=max(0, lookahead_days) + 1)
    events_out: List[Dict[str, Any]] = []
    seen_ids = set()
    grouped = payload.get("EventsGroupDate") or {}
    if isinstance(grouped, list):
        return []
    for _, day_block in grouped.items():
        if not isinstance(day_block, dict):
            continue
        for ev in day_block.get("Events") or []:
            if not isinstance(ev, dict):
                continue
            eid = str(ev.get("EventID") or "").strip()
            if not eid or eid in seen_ids:
                continue
            dt_cst, kickoff_str = parse_oddssafari_datetime_to_cst(ev.get("EventDate"))
            if dt_cst is None or dt_cst < min_cst or dt_cst > max_cst:
                continue
            seen_ids.add(eid)
            events_out.append({
                "event_id": eid,
                "league_id": lid,
                "league_name": str(league["name"]),
                "league_region": str(league["region"]),
                "league_tier": str(league.get("tier") or "global"),
                "kickoff_cst": kickoff_str,
                "home_team": str(ev.get("EventParticipant1_Name") or "").strip(),
                "away_team": str(ev.get("EventParticipant2_Name") or "").strip(),
                "event_url": str((ev.get("EventUrls") or {}).get("en") or ""),
            })
    events_out.sort(key=lambda x: (x["kickoff_cst"], x["event_id"]))
    return events_out


def fetch_event_three_markets(event: Dict[str, Any]) -> Dict[str, Any]:
    eid = event["event_id"]
    p101, s101 = request_json(f"{ODDSSAFARI_API_BASE}/match?EventID={eid}&MarketTypeID=101&ScopeID=103&Lang=en")
    p110, s110 = request_json(f"{ODDSSAFARI_API_BASE}/match?EventID={eid}&MarketTypeID=110&ScopeID=103&Lang=en")
    p103, s103 = request_json(f"{ODDSSAFARI_API_BASE}/match?EventID={eid}&MarketTypeID=103&ScopeID=103&Lang=en")
    result = dict(event)
    result["markets"] = {
        "1x2": parse_1x2_market(p101, s101),
        "ah": parse_two_way_market(p110, s110, ("1", "home"), ("2", "away"), "home", "away"),
        "ou": parse_two_way_market(p103, s103, ("over", "o"), ("under", "u"), "over", "under", prefer_line="2.5"),
    }
    return result


def pick_benchmark_bookmaker(bookmakers_dict: Dict[str, Any]) -> str:
    for bk in BENCHMARK_BOOKMAKERS:
        if bk in bookmakers_dict:
            return bk
    return sorted(bookmakers_dict.keys())[0] if bookmakers_dict else ""


def save_outputs(snapshot: Dict[str, Any], data_dir: Path, snapshot_dir: Path, now_cst: datetime) -> Tuple[Path, Path, Path]:
    data_dir.mkdir(parents=True, exist_ok=True)
    snapshot_dir.mkdir(parents=True, exist_ok=True)
    snap_name = f"oddssafari_{now_cst.strftime('%y%m%d_%H%M')}.json"
    snap_path = snapshot_dir / snap_name
    snap_path.write_text(json.dumps(snapshot, ensure_ascii=False, indent=2), encoding="utf-8")

    cutoff_ts = (now_cst - timedelta(days=SNAPSHOT_RETENTION_DAYS)).timestamp()
    for old_file in snapshot_dir.glob("oddssafari_*.json"):
        if old_file.name == snap_name:
            continue
        try:
            if old_file.stat().st_mtime < cutoff_ts:
                old_file.unlink()
        except OSError:
            pass

    recorded_at = snapshot["fetched_end_cst"]
    window_tag = snapshot["window_tag"]
    detail_rows: List[Dict[str, Any]] = []
    summary_rows: List[Dict[str, Any]] = []

    for match in snapshot["matches"]:
        m1, mah, mou = match["markets"]["1x2"], match["markets"]["ah"], match["markets"]["ou"]
        all_bks = sorted(set(m1["bookmakers"]) | set(mah["bookmakers"]) | set(mou["bookmakers"]))
        for bk in all_bks:
            q1 = m1["bookmakers"].get(bk) or {}
            qah = mah["bookmakers"].get(bk) or {}
            qou = mou["bookmakers"].get(bk) or {}
            detail_rows.append({
                "recorded_at_cst": recorded_at, "window_tag": window_tag,
                "league_region": match["league_region"], "league_name": match["league_name"],
                "league_id": match["league_id"], "event_id": match["event_id"],
                "kickoff_cst": match["kickoff_cst"], "home_team": match["home_team"],
                "away_team": match["away_team"], "bookmaker": bk,
                "odds_1": q1.get("1", ""), "odds_x": q1.get("X", ""), "odds_2": q1.get("2", ""),
                "ah_line": mah["main_line"] if qah else "", "ah_home": qah.get("home", ""), "ah_away": qah.get("away", ""),
                "ou_line": mou["main_line"] if qou else "", "ou_over": qou.get("over", ""), "ou_under": qou.get("under", ""),
            })

        bench_bk = pick_benchmark_bookmaker(m1["bookmakers"])
        b1 = m1["bookmakers"].get(bench_bk) or {}
        bah = mah["bookmakers"].get(bench_bk) or mah["bookmakers"].get(pick_benchmark_bookmaker(mah["bookmakers"])) or {}
        bou = mou["bookmakers"].get(bench_bk) or mou["bookmakers"].get(pick_benchmark_bookmaker(mou["bookmakers"])) or {}
        summary_rows.append({
            "recorded_at_cst": recorded_at, "window_tag": window_tag,
            "league_region": match["league_region"], "league_name": match["league_name"],
            "event_id": match["event_id"], "kickoff_cst": match["kickoff_cst"],
            "home_team": match["home_team"], "away_team": match["away_team"],
            "bookmakers_1x2": m1["count"], "benchmark_bookmaker": bench_bk,
            "bench_1": b1.get("1", ""), "bench_x": b1.get("X", ""), "bench_2": b1.get("2", ""),
            "ah_main_line": mah["main_line"], "bookmakers_ah": mah["count"],
            "bench_ah_home": bah.get("home", ""), "bench_ah_away": bah.get("away", ""),
            "ou_main_line": mou["main_line"], "bookmakers_ou": mou["count"],
            "bench_ou_over": bou.get("over", ""), "bench_ou_under": bou.get("under", ""),
        })

    detail_path = data_dir / "oddssafari_latest.csv"
    with detail_path.open("w", encoding="utf-8-sig", newline="") as f:
        w = csv.DictWriter(f, fieldnames=DETAIL_CSV_HEADERS)
        w.writeheader()
        w.writerows(detail_rows)

    month_path = data_dir / f"oddssafari_{now_cst.strftime('%Y-%m')}.csv"
    month_exists = month_path.exists() and month_path.stat().st_size > 0
    with month_path.open("a", encoding="utf-8-sig", newline="") as f:
        w = csv.DictWriter(f, fieldnames=SUMMARY_CSV_HEADERS)
        if not month_exists:
            w.writeheader()
        w.writerows(summary_rows)

    return snap_path, detail_path, month_path


def run_oddssafari_collection(
    lookahead_days: int = DEFAULT_LOOKAHEAD_DAYS,
    data_dir: Path = Path(DATA_DIR),
    snapshot_dir: Path = Path(SNAPSHOT_DIR),
    dry_run: bool = False,
) -> Dict[str, Any]:
    start_cst = datetime.now(CN_TZ)
    window_tag = start_cst.strftime("%d%H%M")
    print(f"开始采集 OddsSafari 多公司盘口 | 窗口标签: {window_tag}")
    all_events: List[Dict[str, Any]] = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=6) as executor:
        fmap = {executor.submit(fetch_league_upcoming_events, lg, start_cst, lookahead_days): lg for lg in ODDSSAFARI_LEAGUES}
        league_events: Dict[int, List[Dict[str, Any]]] = {}
        for fut in concurrent.futures.as_completed(fmap):
            lg = fmap[fut]
            try:
                league_events[int(lg["league_id"])] = fut.result()
            except Exception as exc:
                print(f"[警告] {lg['name']} 异常: {exc}", file=sys.stderr)
                league_events[int(lg["league_id"])] = []
    for lg in ODDSSAFARI_LEAGUES:
        all_events.extend(league_events.get(int(lg["league_id"]), []))

    matches: List[Dict[str, Any]] = []
    if all_events:
        with concurrent.futures.ThreadPoolExecutor(max_workers=8) as executor:
            fmap2 = {executor.submit(fetch_event_three_markets, ev): ev for ev in all_events}
            for fut in concurrent.futures.as_completed(fmap2):
                try:
                    matches.append(fut.result())
                except Exception as exc:
                    print(f"[警告] 单场抓取异常: {exc}", file=sys.stderr)

    matches.sort(key=lambda m: (m["kickoff_cst"], m["league_name"], m["event_id"]))
    end_cst = datetime.now(CN_TZ)
    total = len(matches)
    cov_1x2 = sum(1 for m in matches if m["markets"]["1x2"]["status"] == "ok")
    cov_ah = sum(1 for m in matches if m["markets"]["ah"]["status"] == "ok")
    cov_ou = sum(1 for m in matches if m["markets"]["ou"]["status"] == "ok")

    snapshot = {
        "source": "OddsSafari",
        "window_tag": window_tag,
        "fetched_start_cst": start_cst.strftime("%Y-%m-%d %H:%M:%S"),
        "fetched_end_cst": end_cst.strftime("%Y-%m-%d %H:%M:%S"),
        "coverage": {"total_matches": total, "1x2": cov_1x2, "ah": cov_ah, "ou": cov_ou},
        "matches": matches,
    }
    print(f"OddsSafari 完成 | 共 {total} 场 | 1X2 {cov_1x2}/{total}, AH {cov_ah}/{total}, OU {cov_ou}/{total}")
    if not dry_run and matches:
        snap_path, detail_path, month_path = save_outputs(snapshot, data_dir, snapshot_dir, end_cst)
        print(f"已写入: {snap_path}, {detail_path}, {month_path}")
    return snapshot


def main() -> None:
    parser = argparse.ArgumentParser(description="OddsSafari 多公司盘口采集器")
    parser.add_argument("--days", type=int, default=DEFAULT_LOOKAHEAD_DAYS)
    parser.add_argument("--data-dir", type=str, default=DATA_DIR)
    parser.add_argument("--snapshot-dir", type=str, default=SNAPSHOT_DIR)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()
    run_oddssafari_collection(args.days, Path(args.data_dir), Path(args.snapshot_dir), args.dry_run)


if __name__ == "__main__":
    main()
