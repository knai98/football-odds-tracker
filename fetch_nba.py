"""NBA 篮球多公司盘口、官方伤病报告、背靠背体能与去水变盘独立采集分析引擎。

完全独立于足球数据目录与 SQLite 回测库（零污染）：
1. OddsSafari NBA（LeagueID=282, ScopeID=204 含加时）：
   - 独赢 Winner（MarketTypeID=201，2-Way 胜负无平局 + 幂次去水共识 + 机构极值领防）
   - 让分盘 Handicap/Spread（MarketTypeID=202，主线 + 跨线变动检测）
   - 总分大小分 O/U（MarketTypeID=203，主线 + 跨线变动检测）
2. ESPN NBA 公开接口：
   - 东西部实时战绩排名、场均得分/失分/净胜分与连胜连败；
   - 官方结构化伤病报告（Out / Doubtful / Questionable 球星缺阵与伤病部位）；
   - 背靠背（Back-to-Back）连轴转体能预警（昨日刚完赛自动标注）。
3. 独立输出：
   - data/nba_snapshots/nba_YYMMDD_HHMM.json（5天滚动快照）
   - data/nba_latest.csv & data/nba_YYYY-MM.csv（UTF-8 BOM Excel 友好）
   - data/latest_nba_enriched.json（供 docs/index.html 的 🏀 NBA 专区 Tab 渲染）
   - reports/nba_latest_brief.md（供快速复盘与 /prep-md NBA 投喂高级 AI）
"""

from __future__ import annotations

import argparse
import concurrent.futures
import csv
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

from config import (
    DATA_DIR,
    DEFAULT_LOOKAHEAD_DAYS,
    FUNDAMENTALS_CACHE_DIR,
    MAX_RETRIES,
    NBA_ESPN_SCOREBOARD_URL,
    NBA_ESPN_STANDINGS_URL,
    NBA_ESPN_SUMMARY_URL,
    NBA_ODDSSAFARI_LEAGUE_ID,
    NBA_ODDSSAFARI_SCOPE_ID,
    NBA_SNAPSHOT_DIR,
    ODDSSAFARI_API_BASE,
    REPORTS_DIR,
    REQUEST_TIMEOUT_SECONDS,
    SNAPSHOT_RETENTION_DAYS,
)
from fetch_oddssafari import (
    BENCHMARK_BOOKMAKERS,
    parse_oddssafari_datetime_to_cst,
    parse_two_way_market,
    pick_benchmark_bookmaker,
    request_json,
)
from odds_math import remove_margin_power, summarize_two_way_consensus
from team_names_zh import translate_team_name

CN_TZ = timezone(timedelta(hours=8))

# NBA 30 支球队跨源精准队名映射（OddsSafari 缩写 <-> ESPN 标准全名）
NBA_TEAM_CANON_MAP: Dict[str, str] = {
    "atlanta hawks": "atlanta hawks", "atl hawks": "atlanta hawks", "hawks": "atlanta hawks",
    "boston celtics": "boston celtics", "bos celtics": "boston celtics", "celtics": "boston celtics",
    "brooklyn nets": "brooklyn nets", "bkn nets": "brooklyn nets", "bk nets": "brooklyn nets", "nets": "brooklyn nets",
    "charlotte hornets": "charlotte hornets", "cha hornets": "charlotte hornets", "hornets": "charlotte hornets",
    "chicago bulls": "chicago bulls", "chi bulls": "chicago bulls", "bulls": "chicago bulls",
    "cleveland cavaliers": "cleveland cavaliers", "cle cavaliers": "cleveland cavaliers", "cavaliers": "cleveland cavaliers",
    "dallas mavericks": "dallas mavericks", "dal mavericks": "dallas mavericks", "mavericks": "dallas mavericks",
    "denver nuggets": "denver nuggets", "den nuggets": "denver nuggets", "nuggets": "denver nuggets",
    "detroit pistons": "detroit pistons", "det pistons": "detroit pistons", "pistons": "detroit pistons",
    "golden state warriors": "golden state warriors", "gs warriors": "golden state warriors", "gsw": "golden state warriors", "warriors": "golden state warriors",
    "houston rockets": "houston rockets", "hou rockets": "houston rockets", "rockets": "houston rockets",
    "indiana pacers": "indiana pacers", "ind pacers": "indiana pacers", "pacers": "indiana pacers",
    "la clippers": "los angeles clippers", "los angeles clippers": "los angeles clippers", "lac clippers": "los angeles clippers", "clippers": "los angeles clippers",
    "la lakers": "los angeles lakers", "los angeles lakers": "los angeles lakers", "lal lakers": "los angeles lakers", "lakers": "los angeles lakers",
    "memphis grizzlies": "memphis grizzlies", "mem grizzlies": "memphis grizzlies", "grizzlies": "memphis grizzlies",
    "miami heat": "miami heat", "mia heat": "miami heat", "heat": "miami heat",
    "milwaukee bucks": "milwaukee bucks", "mil bucks": "milwaukee bucks", "bucks": "milwaukee bucks",
    "minnesota timberwolves": "minnesota timberwolves", "min timberwolves": "minnesota timberwolves", "timberwolves": "minnesota timberwolves",
    "new orleans pelicans": "new orleans pelicans", "no pelicans": "new orleans pelicans", "nop pelicans": "new orleans pelicans", "pelicans": "new orleans pelicans",
    "new york knicks": "new york knicks", "ny knicks": "new york knicks", "knicks": "new york knicks",
    "oklahoma city thunder": "oklahoma city thunder", "okc thunder": "oklahoma city thunder", "thunder": "oklahoma city thunder",
    "orlando magic": "orlando magic", "orl magic": "orlando magic", "magic": "orlando magic",
    "philadelphia 76ers": "philadelphia 76ers", "phi 76ers": "philadelphia 76ers", "76ers": "philadelphia 76ers", "sixers": "philadelphia 76ers",
    "phoenix suns": "phoenix suns", "phx suns": "phoenix suns", "pho suns": "phoenix suns", "suns": "phoenix suns",
    "portland trail blazers": "portland trail blazers", "por trail blazers": "portland trail blazers", "trail blazers": "portland trail blazers", "blazers": "portland trail blazers",
    "sacramento kings": "sacramento kings", "sac kings": "sacramento kings", "kings": "sacramento kings",
    "san antonio spurs": "san antonio spurs", "sa spurs": "san antonio spurs", "sas spurs": "san antonio spurs", "spurs": "san antonio spurs",
    "toronto raptors": "toronto raptors", "tor raptors": "toronto raptors", "raptors": "toronto raptors",
    "utah jazz": "utah jazz", "uta jazz": "utah jazz", "jazz": "utah jazz",
    "washington wizards": "washington wizards", "was wizards": "washington wizards", "wsh wizards": "washington wizards", "wizards": "washington wizards",
}

NBA_DETAIL_CSV_HEADERS = [
    "recorded_at_cst",
    "window_tag",
    "event_id",
    "kickoff_cst",
    "home_team",
    "away_team",
    "bookmaker",
    "ml_home",
    "ml_away",
    "spread_line",
    "spread_home",
    "spread_away",
    "total_line",
    "total_over",
    "total_under",
]

NBA_SUMMARY_CSV_HEADERS = [
    "recorded_at_cst",
    "window_tag",
    "event_id",
    "kickoff_cst",
    "home_team",
    "away_team",
    "bookmakers_ml",
    "benchmark_bookmaker",
    "bench_ml_home",
    "bench_ml_away",
    "fair_home",
    "fair_away",
    "avg_margin_ml",
    "spread_line",
    "bench_spread_home",
    "bench_spread_away",
    "total_line",
    "bench_total_over",
    "bench_total_under",
]


def canonical_nba_team(name: Optional[str]) -> str:
    """将不同数据源的 NBA 队名统一为标准全名键。"""
    if not name:
        return ""
    cleaned = re.sub(r"[^a-z0-9]+", " ", str(name).lower()).strip()
    if cleaned in NBA_TEAM_CANON_MAP:
        return NBA_TEAM_CANON_MAP[cleaned]
    tokens = cleaned.split()
    if tokens and tokens[-1] in NBA_TEAM_CANON_MAP:
        return NBA_TEAM_CANON_MAP[tokens[-1]]
    return cleaned


def _http_get_json(url: str) -> Optional[Dict[str, Any]]:
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/128.0.0.0",
        "Accept": "application/json",
    }
    for attempt in range(1, MAX_RETRIES + 2):
        req = urllib.request.Request(url, headers=headers, method="GET")
        try:
            with urllib.request.urlopen(req, timeout=REQUEST_TIMEOUT_SECONDS) as resp:
                data = json.loads(resp.read().decode("utf-8"))
                return data if isinstance(data, dict) else None
        except (urllib.error.URLError, TimeoutError, json.JSONDecodeError):
            if attempt <= MAX_RETRIES:
                time.sleep(1.0 * attempt)
                continue
            return None
    return None


def fetch_nba_upcoming_events(now_cst: datetime, lookahead_days: int = DEFAULT_LOOKAHEAD_DAYS) -> List[Dict[str, Any]]:
    """拉取 OddsSafari 未来 lookahead_days 天内待开赛 NBA 比赛列表。"""
    url = (
        f"{ODDSSAFARI_API_BASE}/get_league_page_market_type_markets?"
        f"LeagueID={NBA_ODDSSAFARI_LEAGUE_ID}&MarketTypeID=201&ScopeID={NBA_ODDSSAFARI_SCOPE_ID}&ParamID=0&Lang=en"
    )
    payload, status = request_json(url)
    if not payload or status != 200:
        print(f"[警告] OddsSafari NBA 列表拉取失败: HTTP {status}", file=sys.stderr)
        return []

    min_cst = now_cst - timedelta(hours=1)
    max_cst = now_cst + timedelta(days=max(0, lookahead_days) + 1)
    events_out: List[Dict[str, Any]] = []
    seen: Set[str] = set()
    grouped = payload.get("EventsGroupDate") or {}
    if not isinstance(grouped, dict):
        return []

    for _, blk in grouped.items():
        if not isinstance(blk, dict):
            continue
        for ev in blk.get("Events") or []:
            if not isinstance(ev, dict):
                continue
            eid = str(ev.get("EventID") or "").strip()
            if not eid or eid in seen:
                continue
            dt_cst, kickoff_str = parse_oddssafari_datetime_to_cst(ev.get("EventDate"))
            if dt_cst is None or dt_cst < min_cst or dt_cst > max_cst:
                continue
            seen.add(eid)
            events_out.append(
                {
                    "event_id": eid,
                    "league_id": NBA_ODDSSAFARI_LEAGUE_ID,
                    "league_name": "NBA",
                    "kickoff_cst": kickoff_str,
                    "home_team": str(ev.get("EventParticipant1_Name") or "").strip(),
                    "away_team": str(ev.get("EventParticipant2_Name") or "").strip(),
                }
            )
    events_out.sort(key=lambda x: (x["kickoff_cst"], x["event_id"]))
    return events_out


def fetch_nba_event_markets(event: Dict[str, Any]) -> Dict[str, Any]:
    """拉取单场 NBA 比赛的独赢（201）、让分盘（202）与总分大小分（203）多公司报价。"""
    eid = event["event_id"]
    sid = NBA_ODDSSAFARI_SCOPE_ID

    p_ml, s_ml = request_json(f"{ODDSSAFARI_API_BASE}/match?EventID={eid}&MarketTypeID=201&ScopeID={sid}&Lang=en")
    m_ml = parse_two_way_market(p_ml, s_ml, ("1", "home"), ("2", "away"), "home", "away")
    if m_ml["bookmakers"]:
        m_ml["status"] = "ok"
        m_ml["main_line"] = "ML"

    p_sp, s_sp = request_json(f"{ODDSSAFARI_API_BASE}/match?EventID={eid}&MarketTypeID=202&ScopeID={sid}&Lang=en")
    m_sp = parse_two_way_market(p_sp, s_sp, ("1", "home"), ("2", "away"), "home", "away")

    p_ou, s_ou = request_json(f"{ODDSSAFARI_API_BASE}/match?EventID={eid}&MarketTypeID=203&ScopeID={sid}&Lang=en")
    m_ou = parse_two_way_market(p_ou, s_ou, ("over", "o"), ("under", "u"), "over", "under")

    res = dict(event)
    res["markets"] = {"ml": m_ml, "spread": m_sp, "total": m_ou}
    return res


def parse_espn_nba_standings(payload: Dict[str, Any]) -> Dict[str, Dict[str, Any]]:
    """解析 ESPN NBA 东西部排名、场均得分/失分、净胜分与连胜连败。"""
    out: Dict[str, Dict[str, Any]] = {}
    for conf in payload.get("children") or []:
        if not isinstance(conf, dict):
            continue
        conf_name = str(conf.get("abbreviation") or conf.get("name") or "")
        for entry in ((conf.get("standings") or {}).get("entries")) or []:
            if not isinstance(entry, dict):
                continue
            t_name = str((entry.get("team") or {}).get("displayName") or "").strip()
            if not t_name:
                continue
            st = {str(s.get("name")): s.get("displayValue") for s in (entry.get("stats") or []) if isinstance(s, dict)}
            ck = canonical_nba_team(t_name)
            out[ck] = {
                "display_name": t_name,
                "conference": "东" if "east" in conf_name.lower() else ("西" if "west" in conf_name.lower() else conf_name),
                "seed": st.get("playoffSeed") or "",
                "wins": st.get("wins") or "",
                "losses": st.get("losses") or "",
                "ppg": st.get("avgPointsFor") or "",
                "oppg": st.get("avgPointsAgainst") or "",
                "diff": st.get("differential") or "",
                "streak": st.get("streak") or "",
            }
    return out


def parse_espn_nba_injuries(summary: Dict[str, Any]) -> Dict[str, List[Dict[str, str]]]:
    """从 ESPN NBA summary 接口提取主客两队官方伤病名单（含 Out / Doubtful / Questionable）。"""
    by_team: Dict[str, List[Dict[str, str]]] = {}
    for blk in summary.get("injuries") or []:
        if not isinstance(blk, dict):
            continue
        t_name = str((blk.get("team") or {}).get("displayName") or "").strip()
        if not t_name:
            continue
        ck = canonical_nba_team(t_name)
        items: List[Dict[str, str]] = []
        for inj in blk.get("injuries") or []:
            if not isinstance(inj, dict):
                continue
            ath = inj.get("athlete") or {}
            det = inj.get("details") or {}
            status = str(inj.get("status") or ((det.get("fantasyStatus") or {}).get("displayDescription")) or "").strip()
            player = str(ath.get("displayName") or ath.get("shortName") or "").strip()
            pos = str((ath.get("position") or {}).get("abbreviation") or "").strip()
            reason = " ".join(x for x in (str(det.get("type") or ""), str(det.get("detail") or "")) if x).strip()
            if player:
                items.append({"player": player, "pos": pos, "status": status, "reason": reason})
        by_team[ck] = items
    return by_team


def collect_nba_espn_context(
    now_cst: datetime,
    cache_dir: Path = Path(FUNDAMENTALS_CACHE_DIR),
    write_cache: bool = True,
) -> Dict[str, Any]:
    """拉取 NBA 东西部排名、昨日完赛队（背靠背 B2B 识别）与近期比赛官方伤病报告。"""
    if write_cache:
        cache_dir.mkdir(parents=True, exist_ok=True)
    standings_raw = _http_get_json(NBA_ESPN_STANDINGS_URL)
    standings = parse_espn_nba_standings(standings_raw) if standings_raw else {}

    # 查询过去 1 天至未来 2 天的 ESPN NBA 赛程：识别背靠背（B2B）并拉取待开赛场次伤病表
    played_dates_by_team: Dict[str, Set[str]] = {}
    upcoming_espn_ids: List[Tuple[str, str, str, str]] = []  # (eid, kickoff_cst, home_canon, away_canon)

    for offset in (-2, -1, 0, 1, 2):
        d_str = (now_cst + timedelta(days=offset)).strftime("%Y%m%d")
        sb = _http_get_json(f"{NBA_ESPN_SCOREBOARD_URL}?dates={d_str}")
        if not sb:
            continue
        for ev in sb.get("events") or []:
            if not isinstance(ev, dict):
                continue
            comp = ((ev.get("competitions") or [{}])[0]) if ev.get("competitions") else {}
            state = str((((comp.get("status") or {}).get("type") or {}).get("state")) or "").lower()
            raw_date = str(ev.get("date") or "")
            ko_cst = ""
            if raw_date:
                try:
                    dt_u = datetime.fromisoformat(raw_date.replace("Z", "+00:00"))
                    ko_cst = dt_u.astimezone(CN_TZ).strftime("%Y-%m-%d %H:%M")
                except ValueError:
                    pass

            h_team, a_team = "", ""
            for c in comp.get("competitors") or []:
                tname = str((c.get("team") or {}).get("displayName") or "")
                if c.get("homeAway") == "home":
                    h_team = canonical_nba_team(tname)
                elif c.get("homeAway") == "away":
                    a_team = canonical_nba_team(tname)

            if ko_cst and h_team and a_team:
                date_key = ko_cst[:10]
                played_dates_by_team.setdefault(h_team, set()).add(date_key)
                played_dates_by_team.setdefault(a_team, set()).add(date_key)
                if state in ("pre", "in") and offset >= 0:
                    upcoming_espn_ids.append((str(ev.get("id") or ""), ko_cst, h_team, a_team))

    injuries_by_team: Dict[str, List[Dict[str, str]]] = {}
    with concurrent.futures.ThreadPoolExecutor(max_workers=5) as ex:
        fmap = {ex.submit(_http_get_json, NBA_ESPN_SUMMARY_URL.format(event_id=item[0])): item for item in upcoming_espn_ids[:16]}
        for fut in concurrent.futures.as_completed(fmap):
            sm = fut.result()
            if sm:
                injuries_by_team.update(parse_espn_nba_injuries(sm))

    ctx = {
        "updated_at_cst": now_cst.strftime("%Y-%m-%d %H:%M:%S"),
        "standings": standings,
        "injuries": injuries_by_team,
        "schedule_dates": {k: sorted(v) for k, v in played_dates_by_team.items()},
    }
    if write_cache:
        cache_dir.mkdir(parents=True, exist_ok=True)
        (cache_dir / "nba_context.json").write_text(json.dumps(ctx, ensure_ascii=False, indent=2), encoding="utf-8")
    return ctx


def _is_back_to_back(team_canon: str, kickoff_cst: str, schedule_dates: Dict[str, List[str]]) -> bool:
    """判断球队在开球前一天是否刚打过一场 NBA 比赛（背靠背 B2B）。"""
    if not kickoff_cst or len(kickoff_cst) < 10:
        return False
    try:
        prev_day = (datetime.strptime(kickoff_cst[:10], "%Y-%m-%d") - timedelta(days=1)).strftime("%Y-%m-%d")
        return prev_day in (schedule_dates.get(team_canon) or [])
    except ValueError:
        return False


def evaluate_nba_radars(
    match_latest: Dict[str, Any],
    match_open: Optional[Dict[str, Any]],
) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    """计算 NBA 专属去水变盘雷达（独赢净位移 >= 3% / 让分变 >= 1.0 / 总分变 >= 1.5）与机构极值领防雷达。"""
    m_ml = match_latest["markets"]["ml"]
    m_sp = match_latest["markets"]["spread"]
    m_ou = match_latest["markets"]["total"]
    latest_cons = m_ml.get("consensus") or summarize_two_way_consensus(m_ml.get("bookmakers") or {}, "home", "away")

    # 1. 去水变盘雷达
    steam_notes: List[str] = []
    shift_home = 0.0
    if match_open:
        om_ml = match_open["markets"]["ml"]
        open_cons = om_ml.get("consensus") or summarize_two_way_consensus(om_ml.get("bookmakers") or {}, "home", "away")
        if latest_cons.get("fair_home") and open_cons.get("fair_home"):
            shift_home = round(latest_cons["fair_home"] - open_cons["fair_home"], 4)
            if abs(shift_home) >= 0.03:
                side_cn = "主胜" if shift_home > 0 else "客胜"
                steam_notes.append(f"独赢{side_cn}去水概率变化 {abs(shift_home)*100:+.1f}%")

        try:
            o_sp = float(match_open["markets"]["spread"].get("main_line") or "")
            l_sp = float(m_sp.get("main_line") or "")
            if abs(l_sp - o_sp) >= 1.0:
                steam_notes.append(f"让分主线变动 {o_sp:+.1f} → {l_sp:+.1f}")
        except ValueError:
            pass

        try:
            o_ou = float(match_open["markets"]["total"].get("main_line") or "")
            l_ou = float(m_ou.get("main_line") or "")
            if abs(l_ou - o_ou) >= 1.5:
                steam_notes.append(f"总分主线变动 {o_ou:.1f} → {l_ou:.1f}")
        except ValueError:
            pass

    steam_radar = {
        "has_alert": bool(steam_notes),
        "shift_home": shift_home,
        "notes": steam_notes,
    }

    # 2. 机构极值领防雷达（2-Way 独赢去水概率高于市场均值 >= 2.2%）
    sharp_leaders: List[Dict[str, Any]] = []
    bks = m_ml.get("bookmakers") or {}
    if len(bks) >= 4 and latest_cons.get("fair_home"):
        best_h, best_a = None, None
        for bk, q in sorted(bks.items()):
            oh, oa = q.get("home"), q.get("away")
            if not (oh and oa) or min(oh, oa) <= 1.0:
                continue
            fp = remove_margin_power((oh, oa))
            if not fp:
                continue
            lh = round(fp[0] - latest_cons["fair_home"], 4)
            la = round(fp[1] - latest_cons["fair_away"], 4)
            if best_h is None or lh > best_h["lead"]:
                best_h = {"side": "主胜", "bookmaker": bk, "odds": oh, "bk_fair": round(fp[0], 4), "lead": lh}
            if best_a is None or la > best_a["lead"]:
                best_a = {"side": "客胜", "bookmaker": bk, "odds": oa, "bk_fair": round(fp[1], 4), "lead": la}
        for cand in (best_h, best_a):
            if cand and cand["lead"] >= 0.022:
                sharp_leaders.append(cand)
        sharp_leaders.sort(key=lambda x: x["lead"], reverse=True)

    sharp_radar = {
        "has_alert": bool(sharp_leaders),
        "max_lead": sharp_leaders[0]["lead"] if sharp_leaders else 0.0,
        "leaders": sharp_leaders[:2],
        "notes": [
            f"{it['bookmaker']} 领防{it['side']}（赔率 {it['odds']}，去水 {it['bk_fair']*100:.1f}%，高于均价 +{it['lead']*100:.1f}%）"
            for it in sharp_leaders[:2]
        ],
    }
    return steam_radar, sharp_radar


def _filter_active_nba_matches(
    matches: List[Dict[str, Any]],
    reference_time_cst: Optional[datetime],
    grace_hours: float = 3.0,
) -> List[Dict[str, Any]]:
    """当提供当前参考时间时，自动剔除已开赛超过 grace_hours 小时（已完赛）的 NBA 旧场次。"""
    if reference_time_cst is None:
        return list(matches)
    cutoff = reference_time_cst - timedelta(hours=grace_hours)
    active: List[Dict[str, Any]] = []
    for m in matches:
        ko_str = str(m.get("kickoff_cst") or "").strip()
        if len(ko_str) >= 16:
            try:
                ko_dt = datetime.strptime(ko_str[:16], "%Y-%m-%d %H:%M").replace(tzinfo=CN_TZ)
                if ko_dt < cutoff:
                    continue
            except ValueError:
                pass
        active.append(m)
    return active


def build_nba_enriched_and_brief(
    nba_snapshot_dir: Path = Path(NBA_SNAPSHOT_DIR),
    fund_dir: Path = Path(FUNDAMENTALS_CACHE_DIR),
    data_dir: Path = Path(DATA_DIR),
    reports_dir: Path = Path(REPORTS_DIR),
    reference_time_cst: Optional[datetime] = None,
) -> Dict[str, Any]:
    """汇总 NBA 多窗口快照与 ESPN 伤病/背靠背上下文，产出前端数据包与独立 Markdown 整理稿。"""
    now_cst = reference_time_cst or datetime.now(CN_TZ)
    files = sorted(nba_snapshot_dir.glob("nba_*.json"))[-12:] if nba_snapshot_dir.exists() else []
    snapshots = []
    for p in files:
        try:
            d = json.loads(p.read_text(encoding="utf-8"))
            if isinstance(d, dict) and d.get("matches"):
                snapshots.append(d)
        except (OSError, json.JSONDecodeError):
            continue

    if not snapshots:
        return {"generated_at_cst": now_cst.strftime("%Y-%m-%d %H:%M:%S"), "window_chain": [], "matches": []}

    ctx_path = fund_dir / "nba_context.json"
    nba_ctx = json.loads(ctx_path.read_text(encoding="utf-8")) if ctx_path.exists() else {}
    standings = nba_ctx.get("standings") or {}
    injuries = nba_ctx.get("injuries") or {}
    sched_dates = nba_ctx.get("schedule_dates") or {}

    baseline, latest = snapshots[0], snapshots[-1]
    active_matches = _filter_active_nba_matches(latest["matches"], reference_time_cst, grace_hours=3.0)
    cards: List[Dict[str, Any]] = []
    md_lines: List[str] = [
        f"# {now_cst.strftime('%Y-%m-%d')} NBA {len(active_matches)} 场实时盘口、伤病与背靠背整理稿",
        "",
        f"- **对比窗口**：`{baseline['window_tag']}` → `{latest['window_tag']}`（共 {len(snapshots)} 窗）",
        "- **数据维度**：OddsSafari 多公司独赢/让分/总分大小分（含加时） + ESPN 官方伤病名单（Out/Questionable）+ 背靠背体能预警。",
        "",
        "| 开球（北京时间） | 对阵 | 去水独赢(主/客) | 让分主线 | 大小分 | 背靠背 / 伤停 / 雷达 |",
        "| --- | --- | :---: | :---: | :---: | --- |",
    ]

    for m in active_matches:
        eid = m["event_id"]
        open_m = next((x for x in baseline["matches"] if x["event_id"] == eid), None)
        steam_r, sharp_r = evaluate_nba_radars(m, open_m)
        m_ml, m_sp, m_ou = m["markets"]["ml"], m["markets"]["spread"], m["markets"]["total"]
        cons = m_ml.get("consensus") or {}
        open_cons = (open_m["markets"]["ml"].get("consensus") or {}) if open_m else {}

        hc = canonical_nba_team(m["home_team"])
        ac = canonical_nba_team(m["away_team"])
        h_st, a_st = standings.get(hc), standings.get(ac)
        h_b2b = _is_back_to_back(hc, m["kickoff_cst"], sched_dates)
        a_b2b = _is_back_to_back(ac, m["kickoff_cst"], sched_dates)
        h_inj = injuries.get(hc) or []
        a_inj = injuries.get(ac) or []

        all_bks = sorted(
            set((m_ml.get("bookmakers") or {}).keys())
            | set((m_sp.get("bookmakers") or {}).keys())
            | set((m_ou.get("bookmakers") or {}).keys())
        )
        bk_table = [
            {
                "name": bk,
                "ml_h": (m_ml.get("bookmakers") or {}).get(bk, {}).get("home"),
                "ml_a": (m_ml.get("bookmakers") or {}).get(bk, {}).get("away"),
                "sp_h": (m_sp.get("bookmakers") or {}).get(bk, {}).get("home"),
                "sp_a": (m_sp.get("bookmakers") or {}).get(bk, {}).get("away"),
                "ou_o": (m_ou.get("bookmakers") or {}).get(bk, {}).get("over"),
                "ou_u": (m_ou.get("bookmakers") or {}).get(bk, {}).get("under"),
            }
            for bk in all_bks
        ]

        h_zh = translate_team_name(m["home_team"], "nba")
        a_zh = translate_team_name(m["away_team"], "nba")
        cards.append(
            {
                "event_id": eid,
                "league_name": "NBA",
                "kickoff_cst": m["kickoff_cst"],
                "home_team": m["home_team"],
                "away_team": m["away_team"],
                "home_team_zh": h_zh,
                "away_team_zh": a_zh,
                "consensus": cons,
                "open_consensus": open_cons,
                "spread_line": m_sp.get("main_line", ""),
                "total_line": m_ou.get("main_line", ""),
                "steam_radar": steam_r,
                "sharp_radar": sharp_r,
                "home_standing": h_st,
                "away_standing": a_st,
                "home_b2b": h_b2b,
                "away_b2b": a_b2b,
                "home_injuries": h_inj,
                "away_injuries": a_inj,
                "bookmakers_table": bk_table,
            }
        )

        c_str = f"{cons['fair_home']*100:.1f}% / {cons['fair_away']*100:.1f}%" if cons.get("fair_home") else "—"
        tags = []
        if h_b2b:
            tags.append("主B2B")
        if a_b2b:
            tags.append("客B2B")
        if h_inj or a_inj:
            tags.append(f"伤病主{len(h_inj)}/客{len(a_inj)}")
        if steam_r["has_alert"]:
            tags.append("🔥变盘")
        if sharp_r["has_alert"]:
            tags.append("🎯领防")
        md_lines.append(
            f"| {m['kickoff_cst']} | {h_zh} vs {a_zh} | {c_str} | {m_sp.get('main_line') or '—'} | {m_ou.get('main_line') or '—'} | {' '.join(tags) or '—'} |"
        )

    md_lines.append("")
    for idx, c in enumerate(cards, 1):
        md_lines.append(f"### {idx}. {c.get('home_team_zh') or c['home_team']} vs {c.get('away_team_zh') or c['away_team']}（`{c['kickoff_cst']}`）")
        if c["home_standing"] and c["away_standing"]:
            hs, as_ = c["home_standing"], c["away_standing"]
            md_lines.append(
                f"- **战绩与攻防**：主队 {hs['conference']}#{hs['seed']}（{hs['wins']}胜{hs['losses']}负, 场均 {hs['ppg']}/{hs['oppg']}, {hs['streak']}）"
                f" vs 客队 {as_['conference']}#{as_['seed']}（{as_['wins']}胜{as_['losses']}负, 场均 {as_['ppg']}/{as_['oppg']}, {as_['streak']}）"
            )
        if c["home_b2b"] or c["away_b2b"]:
            md_lines.append(f"- **⚡ 背靠背预警**：{'主队背靠背 ' if c['home_b2b'] else ''}{'客队背靠背' if c['away_b2b'] else ''}")
        if c["home_injuries"]:
            md_lines.append("- **主队官方伤病**：" + "、".join(f"{x['player']}({x['status']},{x['reason']})" for x in c["home_injuries"][:8]))
        if c["away_injuries"]:
            md_lines.append("- **客队官方伤病**：" + "、".join(f"{x['player']}({x['status']},{x['reason']})" for x in c["away_injuries"][:8]))
        if c["steam_radar"]["has_alert"]:
            md_lines.append("- **🔥 变盘雷达**：" + "；".join(c["steam_radar"]["notes"]))
        if c["sharp_radar"]["has_alert"]:
            md_lines.append("- **🎯 机构领防**：" + "；".join(c["sharp_radar"]["notes"]))
        md_lines.append("")

    payload = {
        "generated_at_cst": now_cst.strftime("%Y-%m-%d %H:%M:%S"),
        "latest_window": latest["window_tag"],
        "window_chain": [s["window_tag"] for s in snapshots[-4:]],
        "matches": cards,
    }
    data_dir.mkdir(parents=True, exist_ok=True)
    reports_dir.mkdir(parents=True, exist_ok=True)
    (data_dir / "latest_nba_enriched.json").write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    (reports_dir / "nba_latest_brief.md").write_text("\n".join(md_lines), encoding="utf-8")
    return payload


def run_nba_collection(
    lookahead_days: int = DEFAULT_LOOKAHEAD_DAYS,
    data_dir: Path = Path(DATA_DIR),
    nba_snapshot_dir: Path = Path(NBA_SNAPSHOT_DIR),
    fund_dir: Path = Path(FUNDAMENTALS_CACHE_DIR),
    reports_dir: Path = Path(REPORTS_DIR),
    dry_run: bool = False,
    only_if_changed: bool = False,
    prob_threshold: Optional[float] = None,
    line_delta_threshold: Optional[float] = None,
) -> Dict[str, Any]:
    """执行一轮 NBA 多公司盘口 + ESPN 伤病/背靠背采集与整理稿输出（支持 only_if_changed 异动阈值门控）。"""
    start_cst = datetime.now(CN_TZ)
    window_tag = start_cst.strftime("%d%H%M")
    tag_desc = "异动巡检" if only_if_changed else "全量采集"
    print(f"开始采集 NBA 多公司盘口与官方伤病 [{tag_desc}] | 窗口: {window_tag} | {start_cst.strftime('%Y-%m-%d %H:%M:%S')}")

    events = fetch_nba_upcoming_events(start_cst, lookahead_days)
    print(f"  - OddsSafari NBA 命中 {len(events)} 场待开赛比赛")
    matches: List[Dict[str, Any]] = []
    if events:
        with concurrent.futures.ThreadPoolExecutor(max_workers=6) as ex:
            for res in ex.map(fetch_nba_event_markets, events):
                if res:
                    matches.append(res)
    matches.sort(key=lambda m: (m["kickoff_cst"], m["event_id"]))
    end_cst = datetime.now(CN_TZ)

    snapshot = {
        "source": "OddsSafari-NBA",
        "window_tag": window_tag,
        "fetched_start_cst": start_cst.strftime("%Y-%m-%d %H:%M:%S"),
        "fetched_end_cst": end_cst.strftime("%Y-%m-%d %H:%M:%S"),
        "matches": matches,
    }

    if dry_run and not only_if_changed:
        return snapshot

    # 先在内存中拉取 ESPN 伤病/赛程上下文，若处于异动阈值门控模式则比对达标后才落盘
    new_ctx = collect_nba_espn_context(end_cst, cache_dir=fund_dir, write_cache=(not only_if_changed and not dry_run))

    if only_if_changed:
        from config import THRESHOLD_WATCH_NBA_LINE_DELTA, THRESHOLD_WATCH_PROB_DELTA
        from threshold_watch import evaluate_nba_snapshot_diff, load_latest_snapshot

        prev_snap = load_latest_snapshot(nba_snapshot_dir, "nba_*.json")
        prev_ctx_path = fund_dir / "nba_context.json"
        prev_injuries = None
        if prev_ctx_path.exists():
            try:
                prev_injuries = (json.loads(prev_ctx_path.read_text(encoding="utf-8")) or {}).get("injuries")
            except (OSError, json.JSONDecodeError):
                prev_injuries = None

        diff = evaluate_nba_snapshot_diff(
            curr_snapshot=snapshot,
            prev_snapshot=prev_snap,
            curr_injuries=new_ctx.get("injuries"),
            prev_injuries=prev_injuries,
            prob_threshold=prob_threshold if prob_threshold is not None else THRESHOLD_WATCH_PROB_DELTA,
            line_delta_threshold=line_delta_threshold if line_delta_threshold is not None else THRESHOLD_WATCH_NBA_LINE_DELTA,
        )
        snapshot["_watch_diff"] = diff
        if not diff["triggered"]:
            print(f"  - [NBA 异动实验] 全部 {len(matches)} 场均未达到阈值（>=1.0% / 盘线>=0.5 / 伤病变更），跳过落盘。")
            return snapshot
        if dry_run:
            return snapshot
        # 达标后立即落盘最新 ESPN 伤病缓存
        fund_dir.mkdir(parents=True, exist_ok=True)
        (fund_dir / "nba_context.json").write_text(json.dumps(new_ctx, ensure_ascii=False, indent=2), encoding="utf-8")

    if matches:
        nba_snapshot_dir.mkdir(parents=True, exist_ok=True)
        snap_path = nba_snapshot_dir / f"nba_{end_cst.strftime('%y%m%d_%H%M')}.json"
        clean_snapshot = {k: v for k, v in snapshot.items() if not k.startswith("_")}
        snap_path.write_text(json.dumps(clean_snapshot, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")

        # 清理 5 天前旧 NBA 快照
        cutoff_ts = (end_cst - timedelta(days=SNAPSHOT_RETENTION_DAYS)).timestamp()
        for old_f in nba_snapshot_dir.glob("nba_*.json"):
            if old_f.name != snap_path.name and old_f.stat().st_mtime < cutoff_ts:
                try:
                    old_f.unlink()
                except OSError:
                    pass

        # 写 NBA 明细 CSV 与月度摘要 CSV
        detail_rows, summary_rows = [], []
        rec_at = snapshot["fetched_end_cst"]
        for m in matches:
            ml, sp, ou = m["markets"]["ml"], m["markets"]["spread"], m["markets"]["total"]
            cons = ml.get("consensus") or {}
            bks = sorted(set(ml["bookmakers"]) | set(sp["bookmakers"]) | set(ou["bookmakers"]))
            for bk in bks:
                detail_rows.append(
                    {
                        "recorded_at_cst": rec_at,
                        "window_tag": window_tag,
                        "event_id": m["event_id"],
                        "kickoff_cst": m["kickoff_cst"],
                        "home_team": m["home_team"],
                        "away_team": m["away_team"],
                        "bookmaker": bk,
                        "ml_home": ml["bookmakers"].get(bk, {}).get("home", ""),
                        "ml_away": ml["bookmakers"].get(bk, {}).get("away", ""),
                        "spread_line": sp["main_line"] if bk in sp["bookmakers"] else "",
                        "spread_home": sp["bookmakers"].get(bk, {}).get("home", ""),
                        "spread_away": sp["bookmakers"].get(bk, {}).get("away", ""),
                        "total_line": ou["main_line"] if bk in ou["bookmakers"] else "",
                        "total_over": ou["bookmakers"].get(bk, {}).get("over", ""),
                        "total_under": ou["bookmakers"].get(bk, {}).get("under", ""),
                    }
                )
            bbk = pick_benchmark_bookmaker(ml["bookmakers"])
            bml = ml["bookmakers"].get(bbk) or {}
            bsp = sp["bookmakers"].get(bbk) or sp["bookmakers"].get(pick_benchmark_bookmaker(sp["bookmakers"])) or {}
            bou = ou["bookmakers"].get(bbk) or ou["bookmakers"].get(pick_benchmark_bookmaker(ou["bookmakers"])) or {}
            summary_rows.append(
                {
                    "recorded_at_cst": rec_at,
                    "window_tag": window_tag,
                    "event_id": m["event_id"],
                    "kickoff_cst": m["kickoff_cst"],
                    "home_team": m["home_team"],
                    "away_team": m["away_team"],
                    "bookmakers_ml": ml["count"],
                    "benchmark_bookmaker": bbk,
                    "bench_ml_home": bml.get("home", ""),
                    "bench_ml_away": bml.get("away", ""),
                    "fair_home": cons.get("fair_home", ""),
                    "fair_away": cons.get("fair_away", ""),
                    "avg_margin_ml": cons.get("avg_margin", ""),
                    "spread_line": sp["main_line"],
                    "bench_spread_home": bsp.get("home", ""),
                    "bench_spread_away": bsp.get("away", ""),
                    "total_line": ou["main_line"],
                    "bench_total_over": bou.get("over", ""),
                    "bench_total_under": bou.get("under", ""),
                }
            )

        data_dir.mkdir(parents=True, exist_ok=True)
        with (data_dir / "nba_latest.csv").open("w", encoding="utf-8-sig", newline="") as f:
            w = csv.DictWriter(f, fieldnames=NBA_DETAIL_CSV_HEADERS)
            w.writeheader()
            w.writerows(detail_rows)

        m_csv = data_dir / f"nba_{end_cst.strftime('%Y-%m')}.csv"
        exists = m_csv.exists() and m_csv.stat().st_size > 0
        with m_csv.open("a", encoding="utf-8-sig", newline="") as f:
            w = csv.DictWriter(f, fieldnames=NBA_SUMMARY_CSV_HEADERS)
            if not exists:
                w.writeheader()
            w.writerows(summary_rows)

    build_nba_enriched_and_brief(
        nba_snapshot_dir, fund_dir, data_dir, reports_dir, reference_time_cst=end_cst
    )
    print(f"NBA 采集与整理完成 ({end_cst.strftime('%H:%M:%S')}) | 共 {len(matches)} 场")
    return snapshot


def main() -> None:
    os.chdir(Path(__file__).resolve().parent)
    parser = argparse.ArgumentParser(description="NBA 多公司盘口、伤病与背靠背采集器")
    parser.add_argument("--days", type=int, default=DEFAULT_LOOKAHEAD_DAYS)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()
    run_nba_collection(lookahead_days=args.days, dry_run=args.dry_run)


if __name__ == "__main__":
    main()
