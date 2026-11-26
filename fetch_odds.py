"""足球比赛盘口定时采集脚本（基于 ESPN 公开接口）。"""

from __future__ import annotations

import argparse
import concurrent.futures
import csv
import json
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

from config import (
    DATA_DIR,
    DEFAULT_LOOKAHEAD_DAYS,
    ESPN_SCOREBOARD_URL,
    LEAGUES,
    MAX_RETRIES,
    REQUEST_TIMEOUT_SECONDS,
)

CN_TZ = timezone(timedelta(hours=8))

CSV_HEADERS = [
    "recorded_at_cst",
    "league_region",
    "league_name",
    "league_slug",
    "event_id",
    "kickoff_cst",
    "match_status",
    "home_team",
    "away_team",
    "home_score",
    "away_score",
    "provider",
    "home_win_decimal",
    "draw_decimal",
    "away_win_decimal",
    "home_win_open",
    "draw_open",
    "away_win_open",
    "spread_line",
    "spread_open_line",
    "spread_details",
    "home_spread_decimal",
    "away_spread_decimal",
    "over_under_line",
    "over_decimal",
    "under_decimal",
]


def american_to_decimal(american_odds: Any) -> Optional[float]:
    if american_odds is None or american_odds == "":
        return None
    text = str(american_odds).strip().upper()
    if not text:
        return None
    if text in ("EVEN", "EV", "PK"):
        return 2.00
    try:
        value = float(text.replace("+", ""))
    except ValueError:
        return None
    if value == 0:
        return None
    if value > 0:
        return round(1.0 + value / 100.0, 2)
    return round(1.0 + 100.0 / abs(value), 2)


def normalize_decimal_odds(raw_value: Any) -> Optional[float]:
    if raw_value is None or raw_value == "" or isinstance(raw_value, bool):
        return None
    text = str(raw_value).strip().upper()
    if not text:
        return None
    if text in ("EVEN", "EV", "PK"):
        return 2.00
    if text.startswith(("+", "-")):
        try:
            num = float(text)
            if abs(num) >= 100:
                return american_to_decimal(num)
        except ValueError:
            return None
    try:
        num = float(text)
    except ValueError:
        return None
    if abs(num) >= 100:
        return american_to_decimal(num)
    if num > 1.0:
        return round(num, 2)
    return None


def clean_line_text(raw_line: Any, strip_ou_prefix: bool = False) -> Optional[str]:
    if raw_line is None:
        return None
    text = str(raw_line).strip()
    if not text:
        return None
    if strip_ou_prefix and text[0] in ("o", "u", "O", "U"):
        candidate = text[1:].strip()
        if candidate:
            return candidate
    return text


def _extract_odds_value(obj: Any, prefer_keys: Tuple[str, ...] = ("live", "close", "open")) -> Optional[float]:
    if not isinstance(obj, dict):
        return normalize_decimal_odds(obj)
    for key in ("decimal", "value"):
        if key in obj and obj[key] is not None:
            parsed = normalize_decimal_odds(obj[key])
            if parsed is not None:
                return parsed
    for key in ("moneyLine", "american", "odds", "spreadOdds"):
        if key in obj and obj[key] is not None:
            parsed = normalize_decimal_odds(obj[key])
            if parsed is not None:
                return parsed
    for nested_key in prefer_keys:
        nested = obj.get(nested_key)
        if isinstance(nested, dict):
            parsed = _extract_odds_value(nested, prefer_keys)
            if parsed is not None:
                return parsed
    return None


def _extract_line_value(
    obj: Any,
    prefer_keys: Tuple[str, ...] = ("live", "close", "open"),
    strip_ou_prefix: bool = False,
) -> Optional[str]:
    if obj is None:
        return None
    if not isinstance(obj, dict):
        return clean_line_text(obj, strip_ou_prefix=strip_ou_prefix)
    for key in ("line", "handicap", "value"):
        if key in obj and obj[key] is not None:
            cleaned = clean_line_text(obj[key], strip_ou_prefix=strip_ou_prefix)
            if cleaned is not None:
                return cleaned
    for nested_key in prefer_keys:
        nested = obj.get(nested_key)
        if isinstance(nested, dict):
            val = _extract_line_value(nested, prefer_keys, strip_ou_prefix=strip_ou_prefix)
            if val is not None:
                return val
    return None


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
        return iso_date


def parse_match_status(competition: Dict[str, Any], event: Dict[str, Any]) -> str:
    status_obj = competition.get("status") or event.get("status") or {}
    status_type = status_obj.get("type") or {}
    state = str(status_type.get("state") or "").lower()
    short_detail = str(status_type.get("shortDetail") or status_type.get("description") or "").strip()
    if state == "pre":
        return "未开赛"
    if state == "in":
        return f"进行中({short_detail})" if short_detail else "进行中"
    if state == "post":
        return "已完赛"
    return short_detail or "未知"


def extract_teams_and_scores(competition: Dict[str, Any]) -> Tuple[str, str, str, str]:
    home_team = ""
    away_team = ""
    home_score = ""
    away_score = ""
    for comp in competition.get("competitors") or []:
        side = comp.get("homeAway")
        team_obj = comp.get("team") or {}
        team_name = str(
            team_obj.get("displayName")
            or team_obj.get("shortDisplayName")
            or team_obj.get("name")
            or ""
        ).strip()
        score = str(comp.get("score") or "").strip()
        if side == "home":
            home_team = team_name
            home_score = score
        elif side == "away":
            away_team = team_name
            away_score = score
    return home_team, away_team, home_score, away_score


def parse_odds_entry(odds_item: Any) -> Dict[str, Any]:
    if not isinstance(odds_item, dict):
        return {
            "provider": "",
            "home_win_decimal": None,
            "draw_decimal": None,
            "away_win_decimal": None,
            "home_win_open": None,
            "draw_open": None,
            "away_win_open": None,
            "spread_line": "",
            "spread_open_line": "",
            "spread_details": "",
            "home_spread_decimal": None,
            "away_spread_decimal": None,
            "over_under_line": "",
            "over_decimal": None,
            "under_decimal": None,
        }

    provider_obj = odds_item.get("provider")
    provider_obj = provider_obj if isinstance(provider_obj, dict) else {}
    provider = str(provider_obj.get("name") or provider_obj.get("displayName") or "").strip()

    moneyline_obj = odds_item.get("moneyline")
    moneyline_obj = moneyline_obj if isinstance(moneyline_obj, dict) else {}
    ml_home = moneyline_obj.get("home") if isinstance(moneyline_obj.get("home"), dict) else {}
    ml_draw = moneyline_obj.get("draw") if isinstance(moneyline_obj.get("draw"), dict) else {}
    ml_away = moneyline_obj.get("away") if isinstance(moneyline_obj.get("away"), dict) else {}

    home_win = _extract_odds_value(odds_item.get("homeTeamOdds")) or _extract_odds_value(ml_home)
    draw_win = _extract_odds_value(odds_item.get("drawOdds")) or _extract_odds_value(ml_draw)
    away_win = _extract_odds_value(odds_item.get("awayTeamOdds")) or _extract_odds_value(ml_away)

    home_win_open = _extract_odds_value(ml_home.get("open"))
    draw_open = _extract_odds_value(ml_draw.get("open"))
    away_win_open = _extract_odds_value(ml_away.get("open"))

    point_spread_obj = odds_item.get("pointSpread")
    point_spread_obj = point_spread_obj if isinstance(point_spread_obj, dict) else {}
    ps_home = point_spread_obj.get("home") if isinstance(point_spread_obj.get("home"), dict) else {}
    ps_away = point_spread_obj.get("away") if isinstance(point_spread_obj.get("away"), dict) else {}

    home_team_odds = odds_item.get("homeTeamOdds")
    home_team_odds = home_team_odds if isinstance(home_team_odds, dict) else {}
    away_team_odds = odds_item.get("awayTeamOdds")
    away_team_odds = away_team_odds if isinstance(away_team_odds, dict) else {}

    spread_line = (
        _extract_line_value(odds_item.get("spread"))
        or _extract_line_value(ps_home)
        or _extract_line_value(home_team_odds.get("handicap"))
        or ""
    )
    spread_open_line = _extract_line_value(ps_home.get("open")) or ""
    spread_details = str(odds_item.get("details") or "").strip()

    home_spread_odds = _extract_odds_value(ps_home) or normalize_decimal_odds(home_team_odds.get("spreadOdds"))
    away_spread_odds = _extract_odds_value(ps_away) or normalize_decimal_odds(away_team_odds.get("spreadOdds"))

    total_obj = odds_item.get("total")
    total_obj = total_obj if isinstance(total_obj, dict) else {}
    over_under_line = (
        _extract_line_value(odds_item.get("overUnder"), strip_ou_prefix=True)
        or _extract_line_value(total_obj.get("over"), strip_ou_prefix=True)
        or ""
    )
    over_decimal = normalize_decimal_odds(odds_item.get("overOdds")) or _extract_odds_value(total_obj.get("over"))
    under_decimal = normalize_decimal_odds(odds_item.get("underOdds")) or _extract_odds_value(total_obj.get("under"))

    return {
        "provider": provider,
        "home_win_decimal": home_win,
        "draw_decimal": draw_win,
        "away_win_decimal": away_win,
        "home_win_open": home_win_open,
        "draw_open": draw_open,
        "away_win_open": away_win_open,
        "spread_line": spread_line,
        "spread_open_line": spread_open_line,
        "spread_details": spread_details,
        "home_spread_decimal": home_spread_odds,
        "away_spread_decimal": away_spread_odds,
        "over_under_line": over_under_line,
        "over_decimal": over_decimal,
        "under_decimal": under_decimal,
    }


def parse_scoreboard_payload(
    payload: Dict[str, Any],
    league: Dict[str, str],
    recorded_at_cst: str,
    include_no_odds: bool = False,
) -> List[Dict[str, Any]]:
    rows: List[Dict[str, Any]] = []
    for event in payload.get("events") or []:
        if not isinstance(event, dict):
            continue
        competitions = event.get("competitions") or []
        if not competitions or not isinstance(competitions[0], dict):
            continue
        comp = competitions[0]
        event_id = str(event.get("id") or comp.get("id") or "").strip()
        kickoff_cst = format_kickoff_cst(event.get("date") or comp.get("date"))
        match_status = parse_match_status(comp, event)
        home_team, away_team, home_score, away_score = extract_teams_and_scores(comp)
        base_row = {
            "recorded_at_cst": recorded_at_cst,
            "league_region": league["region"],
            "league_name": league["name"],
            "league_slug": league["slug"],
            "event_id": event_id,
            "kickoff_cst": kickoff_cst,
            "match_status": match_status,
            "home_team": home_team,
            "away_team": away_team,
            "home_score": home_score,
            "away_score": away_score,
        }
        odds_list = comp.get("odds") or []
        if not odds_list:
            if not include_no_odds:
                continue
            empty_row = {h: "" for h in CSV_HEADERS}
            empty_row.update(base_row)
            rows.append(empty_row)
            continue
        for odds_item in odds_list:
            parsed = parse_odds_entry(odds_item)
            has_any_odds = any(
                parsed[k] not in (None, "")
                for k in (
                    "home_win_decimal",
                    "draw_decimal",
                    "away_win_decimal",
                    "spread_line",
                    "over_under_line",
                )
            )
            if not has_any_odds and not include_no_odds:
                continue
            row = dict(base_row)
            for key, val in parsed.items():
                row[key] = "" if val is None else val
            rows.append(row)
    return rows


def build_query_dates(now_cst: datetime, lookahead_days: int) -> List[str]:
    total_days = max(0, lookahead_days) + 1
    return [(now_cst + timedelta(days=offset)).strftime("%Y%m%d") for offset in range(total_days)]


def fetch_league_json(slug: str, date_str: Optional[str] = None) -> Optional[Dict[str, Any]]:
    base_url = ESPN_SCOREBOARD_URL.format(slug=slug)
    url = f"{base_url}?{urllib.parse.urlencode({'dates': date_str})}" if date_str else base_url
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


def collect_league_rows(
    league: Dict[str, str],
    query_dates: List[str],
    recorded_at_cst: str,
    include_no_odds: bool,
) -> List[Dict[str, Any]]:
    collected: List[Dict[str, Any]] = []
    seen_keys: Set[Tuple[str, str]] = set()
    for date_str in query_dates:
        payload = fetch_league_json(league["slug"], date_str=date_str)
        if payload is None:
            continue
        rows = parse_scoreboard_payload(payload, league, recorded_at_cst, include_no_odds)
        for row in rows:
            dedup_key = (row["event_id"], row["provider"])
            if dedup_key in seen_keys:
                continue
            seen_keys.add(dedup_key)
            collected.append(row)
    return collected


def save_rows_to_csv(rows: List[Dict[str, Any]], output_dir: Path, now_cst: datetime) -> Tuple[Path, Path]:
    output_dir.mkdir(parents=True, exist_ok=True)
    month_file = output_dir / f"odds_{now_cst.strftime('%Y-%m')}.csv"
    latest_file = output_dir / "latest_odds.csv"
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


def run_collection(
    lookahead_days: int = DEFAULT_LOOKAHEAD_DAYS,
    output_dir: Path = Path(DATA_DIR),
    dry_run: bool = False,
    include_no_odds: bool = False,
) -> List[Dict[str, Any]]:
    now_cst = datetime.now(CN_TZ)
    recorded_at_cst = now_cst.strftime("%Y-%m-%d %H:%M:%S")
    query_dates = build_query_dates(now_cst, lookahead_days)
    print(f"开始采集足球盘口 | 北京时间: {recorded_at_cst} | 查询日期: {query_dates[0]} ~ {query_dates[-1]}")

    all_rows: List[Dict[str, Any]] = []
    league_results: Dict[str, List[Dict[str, Any]]] = {}

    with concurrent.futures.ThreadPoolExecutor(max_workers=6) as executor:
        future_map = {
            executor.submit(collect_league_rows, league, query_dates, recorded_at_cst, include_no_odds): league
            for league in LEAGUES
        }
        for future in concurrent.futures.as_completed(future_map):
            league = future_map[future]
            try:
                league_results[league["slug"]] = future.result()
            except Exception as exc:
                print(f"[警告] 联赛 {league['slug']} 异常: {exc}", file=sys.stderr)
                league_results[league["slug"]] = []

    for league in LEAGUES:
        rows = league_results.get(league["slug"], [])
        rows.sort(key=lambda r: (r["kickoff_cst"], r["event_id"]))
        print(f"  - {league['name']} ({league['slug']}): 获取 {len(rows)} 条盘口记录")
        all_rows.extend(rows)

    print(f"本轮采集完成，共获取 {len(all_rows)} 条盘口记录。")
    if not dry_run and all_rows:
        month_file, latest_file = save_rows_to_csv(all_rows, output_dir, now_cst)
        print(f"已写入: {month_file}, {latest_file}")
    return all_rows


def main() -> None:
    parser = argparse.ArgumentParser(description="每小时采集足球比赛盘口并保存为 CSV")
    parser.add_argument("--days", type=int, default=DEFAULT_LOOKAHEAD_DAYS)
    parser.add_argument("--output-dir", type=str, default=DATA_DIR)
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--include-no-odds", action="store_true")
    args = parser.parse_args()
    run_collection(args.days, Path(args.output_dir), args.dry_run, args.include_no_odds)


if __name__ == "__main__":
    main()
