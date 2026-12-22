"""OddsSafari 11~15 家主流博彩公司盘口与相邻副盘定时采集器。

核心特性：
1. 胜平负（1-X-2，MarketTypeID=101）：全公司报价 + 幂次去水共识概率、离散标准差与最低赔领防公司；
2. 亚洲让球（AH，MarketTypeID=110）与全场大小球（O/U，MarketTypeID=103）：
   - 提取全量 grouping 盘口线摘要（零额外请求）；
   - 对 S 级核心精加工赛事（detail_tier="core"），额外拉取主盘紧邻上下各 1 档副盘线的逐家公司报价（alt_lines），
     彻底解决升/降盘跨线后原盘线水位轨迹断裂的问题；
3. 支持 target_event_ids 定向临场专采（供智能双频调度器在赛前 T-45m / T-15m 秒级更新临场盘口）。
"""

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
from typing import Any, Dict, List, Optional, Set, Tuple

from config import (
    CORE_LEAGUE_NAMES,
    DATA_DIR,
    DEFAULT_LOOKAHEAD_DAYS,
    MAX_RETRIES,
    ODDSSAFARI_API_BASE,
    ODDSSAFARI_LEAGUES,
    REQUEST_TIMEOUT_SECONDS,
    SNAPSHOT_DIR,
    SNAPSHOT_RETENTION_DAYS,
)
from odds_math import summarize_1x2_consensus, summarize_two_way_consensus

CN_TZ = timezone(timedelta(hours=8))

# 基准公司展示优先级（优先 Bet365，缺失时按顺序回退）
BENCHMARK_BOOKMAKERS = ("Bet365", "1xBet", "Betsson", "Interwetten", "William Hill", "Betano")

DETAIL_CSV_HEADERS = [
    "recorded_at_cst",
    "window_tag",
    "league_region",
    "league_name",
    "league_id",
    "event_id",
    "kickoff_cst",
    "home_team",
    "away_team",
    "bookmaker",
    "odds_1",
    "odds_x",
    "odds_2",
    "ah_line",
    "ah_home",
    "ah_away",
    "ou_line",
    "ou_over",
    "ou_under",
]

SUMMARY_CSV_HEADERS = [
    "recorded_at_cst",
    "window_tag",
    "league_region",
    "league_name",
    "event_id",
    "kickoff_cst",
    "home_team",
    "away_team",
    "bookmakers_1x2",
    "benchmark_bookmaker",
    "bench_1",
    "bench_x",
    "bench_2",
    "fair_1",
    "fair_x",
    "fair_2",
    "std_1",
    "avg_margin_1x2",
    "ah_main_line",
    "bookmakers_ah",
    "bench_ah_home",
    "bench_ah_away",
    "ou_main_line",
    "bookmakers_ou",
    "bench_ou_over",
    "bench_ou_under",
]


def parse_float(val: Any) -> Optional[float]:
    """安全转换赔率为浮点数，无效时返回 None。"""
    if val is None or val == "" or isinstance(val, bool):
        return None
    try:
        num = float(str(val).strip())
        return round(num, 3) if num > 0 else None
    except ValueError:
        return None


def parse_line_numeric(line_str: Optional[str]) -> Optional[float]:
    """将盘口线文本（如 '-0.75', '+0.25', '2.5'）解析为浮点数以便按盘口距离排序。"""
    if not line_str:
        return None
    try:
        return float(str(line_str).strip())
    except ValueError:
        return None


def parse_oddssafari_datetime_to_cst(raw_dt: Optional[str]) -> Tuple[Optional[datetime], str]:
    """将 OddsSafari 返回的 UTC 时间字符串转换为北京时间。"""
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
    """发送 GET 请求获取 JSON，返回 (解析后的字典或 None, HTTP 状态码)。"""
    headers = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36"
        ),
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
    """解析胜平负（MarketTypeID=101）多公司报价并计算去水共识指标。"""
    if not payload or http_status != 200:
        return {"status": f"http_{http_status}", "count": 0, "bookmakers": {}, "consensus": {}}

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
            if q is None:
                continue
            if code in ("1", "X", "2"):
                outcomes[code] = q
        if len(outcomes) == 3:
            bookmakers[name] = outcomes

    consensus = summarize_1x2_consensus(bookmakers) if bookmakers else {}
    return {
        "status": "ok" if bookmakers else "empty",
        "count": len(bookmakers),
        "bookmakers": bookmakers,
        "consensus": consensus,
    }


def _extract_grouping_catalog(payload: Dict[str, Any]) -> List[Dict[str, Any]]:
    """从 grouping 结构提取所有可用盘口线目录（含 ParamID、公司数与市场最优水）。"""
    grouping = payload.get("grouping")
    if not isinstance(grouping, dict):
        return []

    catalog: List[Dict[str, Any]] = []
    seen_lines: Set[str] = set()
    for grp in grouping.get("groups") or []:
        if not isinstance(grp, dict):
            continue
        for mk in grp.get("markets") or []:
            if not isinstance(mk, dict):
                continue
            pname = str(mk.get("ParamName") or "").strip()
            if not pname or pname in seen_lines:
                continue
            seen_lines.add(pname)
            best_quotes: Dict[str, float] = {}
            for oc in mk.get("Outcomes") or []:
                if isinstance(oc, dict):
                    code = str(oc.get("OutcomeName") or oc.get("OutcomeShortName") or "").strip().lower()
                    q = parse_float(oc.get("BetQuote"))
                    if code and q is not None:
                        best_quotes[code] = q
            catalog.append(
                {
                    "line": pname,
                    "line_num": parse_line_numeric(pname),
                    "param_id": mk.get("ParamID"),
                    "num_bookmakers": int(mk.get("NumOfBookmakers") or 0),
                    "is_main": bool(mk.get("MainMarket") == 1),
                    "best_quotes": best_quotes,
                }
            )
    return catalog


def _find_best_main_line(payload: Dict[str, Any], prefer_line: Optional[str] = None) -> Tuple[str, Optional[int]]:
    """从 grouping 结构中定位主盘口线名称及对应 ParamID（优先 MainMarket=1 且公司数最多）。"""
    catalog = _extract_grouping_catalog(payload)
    if not catalog:
        return "", None

    candidates = [
        (
            1 if item["is_main"] else 0,
            item["num_bookmakers"],
            1 if (prefer_line and item["line"] == prefer_line) else 0,
            item["line"],
            item["param_id"],
        )
        for item in catalog
    ]
    candidates.sort(key=lambda x: (x[0], x[1], x[2]), reverse=True)
    _, _, _, best_line, best_pid = candidates[0]
    return best_line, best_pid


def _find_balanced_ou_line(catalog: List[Dict[str, Any]], min_bookmakers: int = 5) -> Tuple[str, Optional[int]]:
    """从大小球目录中挑选水位最均衡（|over - under| 最小，最接近均水）的真实主盘线。

    OddsSafari 对 MarketTypeID=103 固定把 2.5 标为 MainMarket=1，导致强弱悬殊大球局（如皇马/拜仁）
    默认只返回大 1.30 / 小 3.50 的失衡 2.5 盘。本函数通过最小化 |over - under| 自动锁定真实均衡主盘（如 3.5）。
    """
    eligible = []
    for item in catalog:
        bq = item.get("best_quotes") or {}
        ov = bq.get("over") or bq.get("o")
        un = bq.get("under") or bq.get("u")
        if ov and un and item["num_bookmakers"] >= min_bookmakers:
            imbalance = abs(ov - un)
            eligible.append((imbalance, -item["num_bookmakers"], item["line"], item["param_id"]))

    if not eligible:
        return "", None
    eligible.sort(key=lambda x: (x[0], x[1]))
    _, _, best_line, best_pid = eligible[0]
    return best_line, best_pid


def _select_adjacent_alt_params(
    catalog: List[Dict[str, Any]],
    main_line: str,
    min_bookmakers: int = 3,
    max_step: float = 0.55,
) -> List[Dict[str, Any]]:
    """挑选主盘口线紧邻上下各 1 档的副盘参数（要求开盘公司数 >= min_bookmakers）。"""
    main_num = parse_line_numeric(main_line)
    if main_num is None or not catalog:
        return []

    lower_candidates = [
        c
        for c in catalog
        if c["line_num"] is not None
        and c["line"] != main_line
        and c["param_id"] is not None
        and c["num_bookmakers"] >= min_bookmakers
        and c["line_num"] < main_num
        and abs(c["line_num"] - main_num) <= max_step
    ]
    upper_candidates = [
        c
        for c in catalog
        if c["line_num"] is not None
        and c["line"] != main_line
        and c["param_id"] is not None
        and c["num_bookmakers"] >= min_bookmakers
        and c["line_num"] > main_num
        and abs(c["line_num"] - main_num) <= max_step
    ]

    selected: List[Dict[str, Any]] = []
    if lower_candidates:
        lower_candidates.sort(key=lambda c: abs(c["line_num"] - main_num))
        selected.append(lower_candidates[0])
    if upper_candidates:
        upper_candidates.sort(key=lambda c: abs(c["line_num"] - main_num))
        selected.append(upper_candidates[0])
    return selected


def _parse_two_way_bets(
    payload: Optional[Dict[str, Any]],
    side_a_codes: Tuple[str, ...],
    side_b_codes: Tuple[str, ...],
    side_a_key: str,
    side_b_key: str,
) -> Dict[str, Dict[str, float]]:
    """提取双边盘 payload 中各公司的报价字典。"""
    if not payload:
        return {}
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
    return bookmakers


def parse_two_way_market(
    payload: Optional[Dict[str, Any]],
    http_status: int,
    side_a_codes: Tuple[str, ...],
    side_b_codes: Tuple[str, ...],
    side_a_key: str,
    side_b_key: str,
    prefer_line: Optional[str] = None,
) -> Dict[str, Any]:
    """解析双边主线市场（亚洲让球 AH 或全场大小球 O/U），保留副盘目录与去水共识概率。"""
    if not payload or http_status != 200:
        return {
            "status": f"http_{http_status}",
            "main_line": "",
            "count": 0,
            "bookmakers": {},
            "consensus": {},
            "alt_lines": {},
            "catalog": [],
        }

    catalog = _extract_grouping_catalog(payload)
    main_line, _ = _find_best_main_line(payload, prefer_line=prefer_line)
    bookmakers = _parse_two_way_bets(payload, side_a_codes, side_b_codes, side_a_key, side_b_key)
    consensus = summarize_two_way_consensus(bookmakers, side_a_key, side_b_key) if bookmakers else {}

    # 将主盘本身也存入 lines 字典（alt_lines 用于后续补充相邻副盘逐家报价）
    alt_lines: Dict[str, Dict[str, Dict[str, float]]] = {}
    if main_line and bookmakers:
        alt_lines[main_line] = bookmakers

    return {
        "status": "ok" if (bookmakers and main_line) else "empty",
        "main_line": main_line,
        "count": len(bookmakers),
        "bookmakers": bookmakers,
        "consensus": consensus,
        "alt_lines": alt_lines,
        "catalog": [
            {
                "line": c["line"],
                "param_id": c["param_id"],
                "num_bookmakers": c["num_bookmakers"],
                "is_main": c["is_main"],
                "best_quotes": c["best_quotes"],
            }
            for c in catalog
        ],
    }


def fetch_league_upcoming_events(
    league: Dict[str, Any],
    now_cst: datetime,
    lookahead_days: int,
) -> List[Dict[str, Any]]:
    """拉取单个联赛未来 lookahead_days 天内待开赛（或刚开赛 1 小时内）的比赛列表。"""
    lid = league["league_id"]
    url = (
        f"{ODDSSAFARI_API_BASE}/get_league_page_market_type_markets?"
        f"LeagueID={lid}&MarketTypeID=101&ScopeID=103&ParamID=0&Lang=en"
    )
    payload, status = request_json(url)
    if not payload or status != 200:
        print(f"[警告] OddsSafari 联赛 {league['name']}({lid}) 列表拉取失败: HTTP {status}", file=sys.stderr)
        return []

    min_cst = now_cst - timedelta(hours=1)
    max_cst = now_cst + timedelta(days=max(0, lookahead_days) + 1)
    detail_tier = str(
        league.get("detail_tier")
        or ("core" if str(league.get("name")) in CORE_LEAGUE_NAMES else "basic")
    )

    events_out: List[Dict[str, Any]] = []
    seen_ids = set()
    grouped = payload.get("EventsGroupDate") or {}
    if not isinstance(grouped, dict):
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
            events_out.append(
                {
                    "event_id": eid,
                    "league_id": lid,
                    "league_name": str(league["name"]),
                    "league_region": str(league["region"]),
                    "league_tier": str(league.get("tier") or "global"),
                    "detail_tier": detail_tier,
                    "kickoff_cst": kickoff_str,
                    "home_team": str(ev.get("EventParticipant1_Name") or "").strip(),
                    "away_team": str(ev.get("EventParticipant2_Name") or "").strip(),
                    "event_url": str((ev.get("EventUrls") or {}).get("en") or ""),
                }
            )

    events_out.sort(key=lambda x: (x["kickoff_cst"], x["event_id"]))
    return events_out


def _enrich_adjacent_alt_lines(
    eid: str,
    market_type_id: int,
    parsed_mkt: Dict[str, Any],
    raw_payload: Optional[Dict[str, Any]],
    side_a_codes: Tuple[str, ...],
    side_b_codes: Tuple[str, ...],
    side_a_key: str,
    side_b_key: str,
    max_step: float = 0.55,
) -> None:
    """针对核心联赛补采紧邻主盘上下各 1 档副盘线的逐家公司报价，消除跨线断层。"""
    if parsed_mkt.get("status") != "ok" or not raw_payload:
        return
    catalog = _extract_grouping_catalog(raw_payload)
    adj_items = _select_adjacent_alt_params(
        catalog, parsed_mkt["main_line"], min_bookmakers=3, max_step=max_step
    )
    existing_alt = parsed_mkt.setdefault("alt_lines", {})
    for item in adj_items:
        pid = item["param_id"]
        line_name = item["line"]
        if line_name in existing_alt:
            continue
        alt_payload, alt_status = request_json(
            f"{ODDSSAFARI_API_BASE}/match?EventID={eid}&MarketTypeID={market_type_id}&ScopeID=103&ParamID={pid}&Lang=en"
        )
        if alt_status == 200 and alt_payload:
            alt_bks = _parse_two_way_bets(alt_payload, side_a_codes, side_b_codes, side_a_key, side_b_key)
            if alt_bks:
                existing_alt[line_name] = alt_bks


def fetch_event_three_markets(event: Dict[str, Any], fetch_alt_lines: Optional[bool] = None) -> Dict[str, Any]:
    """拉取单场比赛的胜平负（101）、亚洲让球（110）、全场大小球（103）及核心联赛相邻副盘。"""
    eid = event["event_id"]
    is_core = (
        fetch_alt_lines
        if fetch_alt_lines is not None
        else (event.get("detail_tier") == "core" or event.get("league_name") in CORE_LEAGUE_NAMES)
    )

    # 1. 胜平负 1X2
    p101, s101 = request_json(
        f"{ODDSSAFARI_API_BASE}/match?EventID={eid}&MarketTypeID=101&ScopeID=103&Lang=en"
    )
    m_1x2 = parse_1x2_market(p101, s101)

    # 2. 亚洲让球 AH
    p110, s110 = request_json(
        f"{ODDSSAFARI_API_BASE}/match?EventID={eid}&MarketTypeID=110&ScopeID=103&Lang=en"
    )
    m_ah = parse_two_way_market(
        p110,
        s110,
        side_a_codes=("1", "home"),
        side_b_codes=("2", "away"),
        side_a_key="home",
        side_b_key="away",
    )
    if is_core:
        _enrich_adjacent_alt_lines(
            eid, 110, m_ah, p110, ("1", "home"), ("2", "away"), "home", "away"
        )

    # 3. 全场大小球 O/U：自动识别水位最均衡的真实主盘（解决接口默认固定返回 2.5 球的失衡问题）
    p103, s103 = request_json(
        f"{ODDSSAFARI_API_BASE}/match?EventID={eid}&MarketTypeID=103&ScopeID=103&Lang=en"
    )
    m_ou = parse_two_way_market(
        p103,
        s103,
        side_a_codes=("over", "o"),
        side_b_codes=("under", "u"),
        side_a_key="over",
        side_b_key="under",
        prefer_line="2.5",
    )
    if m_ou.get("status") == "ok" and p103:
        ou_catalog = _extract_grouping_catalog(p103)
        bal_line, bal_pid = _find_balanced_ou_line(ou_catalog, min_bookmakers=5)
        if bal_line and bal_pid is not None and bal_line != m_ou["main_line"]:
            bal_payload, bal_status = request_json(
                f"{ODDSSAFARI_API_BASE}/match?EventID={eid}&MarketTypeID=103&ScopeID=103&ParamID={bal_pid}&Lang=en"
            )
            if bal_status == 200 and bal_payload:
                bal_bks = _parse_two_way_bets(
                    bal_payload, ("over", "o"), ("under", "u"), "over", "under"
                )
                if bal_bks:
                    # 保留原 2.5 球线在 alt_lines 中，并将真实均衡线提升为 main_line 与 bookmakers
                    m_ou.setdefault("alt_lines", {})[m_ou["main_line"]] = m_ou["bookmakers"]
                    m_ou["main_line"] = bal_line
                    m_ou["count"] = len(bal_bks)
                    m_ou["bookmakers"] = bal_bks
                    m_ou["consensus"] = summarize_two_way_consensus(bal_bks, "over", "under")
                    m_ou["alt_lines"][bal_line] = bal_bks
    if is_core:
        _enrich_adjacent_alt_lines(
            eid, 103, m_ou, p103, ("over", "o"), ("under", "u"), "over", "under", max_step=1.05
        )

    result = dict(event)
    result["markets"] = {
        "1x2": m_1x2,
        "ah": m_ah,
        "ou": m_ou,
    }
    return result


def pick_benchmark_bookmaker(bookmakers_dict: Dict[str, Any]) -> str:
    """按优先级挑选代表公司（优先 Bet365）。"""
    for bk in BENCHMARK_BOOKMAKERS:
        if bk in bookmakers_dict:
            return bk
    if bookmakers_dict:
        return sorted(bookmakers_dict.keys())[0]
    return ""


def _merge_sniper_snapshot(
    sniper_matches: List[Dict[str, Any]],
    snapshot_dir: Path,
    start_cst: datetime,
    end_cst: datetime,
    window_tag: str,
    mode_label: str = "sniper_merged",
) -> Dict[str, Any]:
    """在临场专采或异动触发模式下，将最新抓取的变更赛事无缝合并进最近一份全量快照，保持全盘连续性。"""
    existing_files = sorted(snapshot_dir.glob("oddssafari_*.json"))
    base_matches: Dict[str, Dict[str, Any]] = {}
    expire_cutoff = start_cst - timedelta(hours=2)
    if existing_files:
        try:
            prev = json.loads(existing_files[-1].read_text(encoding="utf-8"))
            for m in prev.get("matches") or []:
                if not (isinstance(m, dict) and m.get("event_id")):
                    continue
                # 合并历史快照时自动剔除已开赛超过 2 小时的完赛旧场，避免已完赛幽灵滞留
                ko_str = str(m.get("kickoff_cst") or "").strip()
                if len(ko_str) >= 16:
                    try:
                        ko_dt = datetime.strptime(ko_str[:16], "%Y-%m-%d %H:%M").replace(tzinfo=CN_TZ)
                        if ko_dt < expire_cutoff:
                            continue
                    except ValueError:
                        pass
                base_matches[str(m["event_id"])] = m
        except (OSError, json.JSONDecodeError):
            pass

    for sm in sniper_matches:
        base_matches[str(sm["event_id"])] = sm

    merged = sorted(base_matches.values(), key=lambda m: (m["kickoff_cst"], m["league_name"], m["event_id"]))
    total = len(merged)
    return {
        "source": "OddsSafari",
        "mode": mode_label,
        "sniper_updated_ids": [str(m["event_id"]) for m in sniper_matches],
        "window_tag": window_tag,
        "fetched_start_cst": start_cst.strftime("%Y-%m-%d %H:%M:%S"),
        "fetched_end_cst": end_cst.strftime("%Y-%m-%d %H:%M:%S"),
        "coverage": {
            "total_matches": total,
            "1x2": sum(1 for m in merged if m["markets"]["1x2"]["status"] == "ok"),
            "ah": sum(1 for m in merged if m["markets"]["ah"]["status"] == "ok"),
            "ou": sum(1 for m in merged if m["markets"]["ou"]["status"] == "ok"),
        },
        "matches": merged,
    }


def fetch_events_markets_batch(
    events: List[Dict[str, Any]],
    fetch_alt_lines: Optional[bool] = None,
) -> List[Dict[str, Any]]:
    """仅在内存中并发拉取指定赛事列表的完整三盘报价（不落盘），供 15 分钟异动精准复核使用。"""
    matches: List[Dict[str, Any]] = []
    if not events:
        return matches
    with concurrent.futures.ThreadPoolExecutor(max_workers=6) as executor:
        fmap = {
            executor.submit(fetch_event_three_markets, ev, fetch_alt_lines): ev
            for ev in events
        }
        for fut in concurrent.futures.as_completed(fmap):
            try:
                matches.append(fut.result())
            except Exception as exc:  # pragma: no cover
                ev = fmap[fut]
                print(f"[警告] 比赛 {ev['home_team']} vs {ev['away_team']} 抓取异常: {exc}", file=sys.stderr)
    matches.sort(key=lambda m: (m["kickoff_cst"], m["league_name"], m["event_id"]))
    return matches


def merge_and_save_partial_snapshot(
    updated_matches: List[Dict[str, Any]],
    data_dir: Path,
    snapshot_dir: Path,
    start_cst: datetime,
    window_tag: str,
    mode_label: str = "threshold_watch_merged",
    dry_run: bool = False,
) -> Dict[str, Any]:
    """将精准复核通过阈值的部分更新赛事合并进最新权威快照并落盘。"""
    end_cst = datetime.now(CN_TZ)
    snapshot = _merge_sniper_snapshot(
        updated_matches,
        snapshot_dir=snapshot_dir,
        start_cst=start_cst,
        end_cst=end_cst,
        window_tag=window_tag,
        mode_label=mode_label,
    )
    if not dry_run and snapshot["matches"]:
        snap_path, detail_path, month_path = save_outputs(snapshot, data_dir, snapshot_dir, end_cst)
        print(f"已写入异动合并快照: {snap_path}")
        print(f"已更新全量明细: {detail_path}")
        print(f"已追加月度摘要: {month_path}")
    return snapshot


def save_outputs(
    snapshot: Dict[str, Any],
    data_dir: Path,
    snapshot_dir: Path,
    now_cst: datetime,
) -> Tuple[Path, Path, Path]:
    """保存权威快照 JSON、最新全量明细 CSV、月度摘要 CSV，并清理过期快照。"""
    data_dir.mkdir(parents=True, exist_ok=True)
    snapshot_dir.mkdir(parents=True, exist_ok=True)

    snap_name = f"oddssafari_{now_cst.strftime('%y%m%d_%H%M')}.json"
    snap_path = snapshot_dir / snap_name
    snap_path.write_text(json.dumps(snapshot, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")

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
        m1 = match["markets"]["1x2"]
        mah = match["markets"]["ah"]
        mou = match["markets"]["ou"]
        cons1 = m1.get("consensus") or summarize_1x2_consensus(m1.get("bookmakers") or {})

        all_bks = sorted(
            set(m1["bookmakers"].keys())
            | set(mah["bookmakers"].keys())
            | set(mou["bookmakers"].keys())
        )
        for bk in all_bks:
            q1 = m1["bookmakers"].get(bk) or {}
            qah = mah["bookmakers"].get(bk) or {}
            qou = mou["bookmakers"].get(bk) or {}
            detail_rows.append(
                {
                    "recorded_at_cst": recorded_at,
                    "window_tag": window_tag,
                    "league_region": match["league_region"],
                    "league_name": match["league_name"],
                    "league_id": match["league_id"],
                    "event_id": match["event_id"],
                    "kickoff_cst": match["kickoff_cst"],
                    "home_team": match["home_team"],
                    "away_team": match["away_team"],
                    "bookmaker": bk,
                    "odds_1": q1.get("1", ""),
                    "odds_x": q1.get("X", ""),
                    "odds_2": q1.get("2", ""),
                    "ah_line": mah["main_line"] if qah else "",
                    "ah_home": qah.get("home", ""),
                    "ah_away": qah.get("away", ""),
                    "ou_line": mou["main_line"] if qou else "",
                    "ou_over": qou.get("over", ""),
                    "ou_under": qou.get("under", ""),
                }
            )

        bench_bk = pick_benchmark_bookmaker(m1["bookmakers"])
        b1 = m1["bookmakers"].get(bench_bk) or {}
        bah = mah["bookmakers"].get(bench_bk) or mah["bookmakers"].get(pick_benchmark_bookmaker(mah["bookmakers"])) or {}
        bou = mou["bookmakers"].get(bench_bk) or mou["bookmakers"].get(pick_benchmark_bookmaker(mou["bookmakers"])) or {}

        summary_rows.append(
            {
                "recorded_at_cst": recorded_at,
                "window_tag": window_tag,
                "league_region": match["league_region"],
                "league_name": match["league_name"],
                "event_id": match["event_id"],
                "kickoff_cst": match["kickoff_cst"],
                "home_team": match["home_team"],
                "away_team": match["away_team"],
                "bookmakers_1x2": m1["count"],
                "benchmark_bookmaker": bench_bk,
                "bench_1": b1.get("1", ""),
                "bench_x": b1.get("X", ""),
                "bench_2": b1.get("2", ""),
                "fair_1": cons1.get("fair_1", ""),
                "fair_x": cons1.get("fair_x", ""),
                "fair_2": cons1.get("fair_2", ""),
                "std_1": cons1.get("std_1", ""),
                "avg_margin_1x2": cons1.get("avg_margin", ""),
                "ah_main_line": mah["main_line"],
                "bookmakers_ah": mah["count"],
                "bench_ah_home": bah.get("home", ""),
                "bench_ah_away": bah.get("away", ""),
                "ou_main_line": mou["main_line"],
                "bookmakers_ou": mou["count"],
                "bench_ou_over": bou.get("over", ""),
                "bench_ou_under": bou.get("under", ""),
            }
        )

    detail_path = data_dir / "oddssafari_latest.csv"
    with detail_path.open("w", encoding="utf-8-sig", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=DETAIL_CSV_HEADERS)
        writer.writeheader()
        writer.writerows(detail_rows)

    month_path = data_dir / f"oddssafari_{now_cst.strftime('%Y-%m')}.csv"
    # 若旧月度 CSV 表头不含去水新列，自动平滑升级表头
    if month_path.exists() and month_path.stat().st_size > 0:
        with month_path.open("r", encoding="utf-8-sig", newline="") as f_check:
            existing_reader = csv.DictReader(f_check)
            old_headers = existing_reader.fieldnames or []
            if set(old_headers) != set(SUMMARY_CSV_HEADERS):
                old_rows = list(existing_reader)
                with month_path.open("w", encoding="utf-8-sig", newline="") as f_upg:
                    upg_writer = csv.DictWriter(f_upg, fieldnames=SUMMARY_CSV_HEADERS)
                    upg_writer.writeheader()
                    for r in old_rows:
                        upg_writer.writerow({k: r.get(k, "") for k in SUMMARY_CSV_HEADERS})

    month_exists = month_path.exists() and month_path.stat().st_size > 0
    with month_path.open("a", encoding="utf-8-sig", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=SUMMARY_CSV_HEADERS)
        if not month_exists:
            writer.writeheader()
        writer.writerows(summary_rows)

    return snap_path, detail_path, month_path


def run_oddssafari_collection(
    lookahead_days: int = DEFAULT_LOOKAHEAD_DAYS,
    data_dir: Path = Path(DATA_DIR),
    snapshot_dir: Path = Path(SNAPSHOT_DIR),
    dry_run: bool = False,
    target_events: Optional[List[Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """执行一轮 OddsSafari 多公司盘口采集（支持全量模式与 target_events 临场定向专采模式）。"""
    start_cst = datetime.now(CN_TZ)
    window_tag = start_cst.strftime("%d%H%M")
    is_sniper = target_events is not None
    mode_desc = f"临场专采({len(target_events)}场)" if is_sniper else "全量采集"
    print(
        f"开始采集 OddsSafari 多公司盘口 [{mode_desc}] | 窗口标签: {window_tag} | "
        f"北京时间: {start_cst.strftime('%Y-%m-%d %H:%M:%S')}"
    )

    if is_sniper:
        all_events = list(target_events or [])
    else:
        all_events = []
        with concurrent.futures.ThreadPoolExecutor(max_workers=6) as executor:
            fmap = {
                executor.submit(fetch_league_upcoming_events, lg, start_cst, lookahead_days): lg
                for lg in ODDSSAFARI_LEAGUES
            }
            league_events: Dict[int, List[Dict[str, Any]]] = {}
            for fut in concurrent.futures.as_completed(fmap):
                lg = fmap[fut]
                try:
                    league_events[int(lg["league_id"])] = fut.result()
                except Exception as exc:  # pragma: no cover
                    print(f"[警告] 联赛 {lg['name']} 异常: {exc}", file=sys.stderr)
                    league_events[int(lg["league_id"])] = []

        for lg in ODDSSAFARI_LEAGUES:
            evs = league_events.get(int(lg["league_id"]), [])
            print(f"  - {lg['name']} (LeagueID={lg['league_id']}, {lg.get('detail_tier', 'core')}): 命中 {len(evs)} 场")
            all_events.extend(evs)

    matches: List[Dict[str, Any]] = []
    if all_events:
        with concurrent.futures.ThreadPoolExecutor(max_workers=6) as executor:
            fmap2 = {
                executor.submit(fetch_event_three_markets, ev, True if is_sniper else None): ev
                for ev in all_events
            }
            for fut in concurrent.futures.as_completed(fmap2):
                try:
                    matches.append(fut.result())
                except Exception as exc:  # pragma: no cover
                    ev = fmap2[fut]
                    print(f"[警告] 比赛 {ev['home_team']} vs {ev['away_team']} 抓取异常: {exc}", file=sys.stderr)

    matches.sort(key=lambda m: (m["kickoff_cst"], m["league_name"], m["event_id"]))
    end_cst = datetime.now(CN_TZ)

    if is_sniper:
        snapshot = _merge_sniper_snapshot(matches, snapshot_dir, start_cst, end_cst, window_tag)
    else:
        total = len(matches)
        snapshot = {
            "source": "OddsSafari",
            "mode": "full",
            "window_tag": window_tag,
            "fetched_start_cst": start_cst.strftime("%Y-%m-%d %H:%M:%S"),
            "fetched_end_cst": end_cst.strftime("%Y-%m-%d %H:%M:%S"),
            "coverage": {
                "total_matches": total,
                "1x2": sum(1 for m in matches if m["markets"]["1x2"]["status"] == "ok"),
                "ah": sum(1 for m in matches if m["markets"]["ah"]["status"] == "ok"),
                "ou": sum(1 for m in matches if m["markets"]["ou"]["status"] == "ok"),
            },
            "matches": matches,
        }

    cov = snapshot["coverage"]
    print(
        f"OddsSafari 采集完成 ({end_cst.strftime('%H:%M:%S')}) | "
        f"快照总场次 {cov['total_matches']} | 胜平负 {cov['1x2']}, 亚盘 {cov['ah']}, 大小球 {cov['ou']}"
    )

    if dry_run:
        print("已开启 --dry-run，跳过写入文件。")
        return snapshot

    if snapshot["matches"]:
        snap_path, detail_path, month_path = save_outputs(snapshot, data_dir, snapshot_dir, end_cst)
        print(f"已写入权威快照: {snap_path}")
        print(f"已更新全量明细: {detail_path}")
        print(f"已追加月度摘要: {month_path}")
    else:
        print("本轮未命中有效赛事，清空最新明细表并跳过新增快照。")
        data_dir.mkdir(parents=True, exist_ok=True)
        with (data_dir / "oddssafari_latest.csv").open("w", encoding="utf-8-sig", newline="") as f:
            csv.DictWriter(f, fieldnames=DETAIL_CSV_HEADERS).writeheader()

    return snapshot


def main() -> None:
    parser = argparse.ArgumentParser(description="OddsSafari 11~15 家主流公司足球盘口与相邻副盘采集器")
    parser.add_argument("--days", type=int, default=DEFAULT_LOOKAHEAD_DAYS)
    parser.add_argument("--data-dir", type=str, default=DATA_DIR)
    parser.add_argument("--snapshot-dir", type=str, default=SNAPSHOT_DIR)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()
    run_oddssafari_collection(
        lookahead_days=args.days,
        data_dir=Path(args.data_dir),
        snapshot_dir=Path(args.snapshot_dir),
        dry_run=args.dry_run,
    )


if __name__ == "__main__":
    main()
