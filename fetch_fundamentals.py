"""零注册免 Key 赛前基本面、真实预期进球（xG）、休息疲劳度与临场正式首发采集引擎。

数据源全部为免登录公开权威接口（纯标准库实现）：
1. Football-Data.co.uk 26/27 赛季 CSV（E0/SP1/I1/D1/F1）：
   - 提取欧洲五大联赛每支球队本赛季主/客场原生高精度 xG、xGA、近 5 场滚动 xG 及运气差值（G - xG）；
   - 同时提取已完赛场次的初盘/收盘赔率、红牌数与半全场比分，供 SQLite 回测库零等待预热历史样本。
2. ESPN 公开 Standings 与 Summary 接口：
   - 提取各联赛实时积分榜排名、积分、场均进失球；
   - 提取主客队近 5 场正式比赛时间与赛果，精确计算休息天数差（Rest Days）与周中双线作战疲劳度；
   - 提取赛前 45~60 分钟公布的正式 11 人首发、替补席人数（自动识别替补未报满异常）与阵型；
   - 提取已完赛场次的半全场比分、射门/射正及每张红牌的精确发生分钟数（用于回测剔除早红牌污染）。
"""

from __future__ import annotations

import concurrent.futures
import csv
import io
import json
import re
import time
import unicodedata
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

from config import (
    CORE_LEAGUE_NAMES,
    ESPN_SCOREBOARD_URL,
    ESPN_STANDINGS_URL,
    ESPN_SUMMARY_URL,
    FUNDAMENTALS_CACHE_DIR,
    LEAGUES,
    MAX_RETRIES,
    REQUEST_TIMEOUT_SECONDS,
)

CN_TZ = timezone(timedelta(hours=8))

# 欧洲主流联赛（五大联赛 + 荷甲）26/27 赛季公开 CSV 映射（含原生 HxG / AxG 与初盘/收盘赔率）
FOOTBALL_DATA_2627_URLS: Dict[str, str] = {
    "英超": "https://www.football-data.co.uk/mmz4281/2627/E0.csv",
    "西甲": "https://www.football-data.co.uk/mmz4281/2627/SP1.csv",
    "意甲": "https://www.football-data.co.uk/mmz4281/2627/I1.csv",
    "德甲": "https://www.football-data.co.uk/mmz4281/2627/D1.csv",
    "法甲": "https://www.football-data.co.uk/mmz4281/2627/F1.csv",
    "荷甲": "https://www.football-data.co.uk/mmz4281/2627/N1.csv",
}

# 跨源（OddsSafari / ESPN / Football-Data / Smarkets）常见队名异名归一词典
TEAM_SYNONYM_MAP: Dict[str, str] = {
    "man united": "manchester united",
    "man utd": "manchester united",
    "man city": "manchester city",
    "nott m forest": "nottingham forest",
    "nottm forest": "nottingham forest",
    "spurs": "tottenham hotspur",
    "tottenham": "tottenham hotspur",
    "wolves": "wolverhampton wanderers",
    "wolverhampton": "wolverhampton wanderers",
    "brighton": "brighton hove albion",
    "newcastle": "newcastle united",
    "west ham": "west ham united",
    "leeds": "leeds united",
    "leicester": "leicester city",
    "ipswich": "ipswich town",
    "coventry": "coventry city",
    "hull": "hull city",
    "bournemouth": "bournemouth",
    "ath madrid": "atletico madrid",
    "atletico": "atletico madrid",
    "ath bilbao": "athletic club",
    "athletic bilbao": "athletic club",
    "betis": "real betis",
    "sociedad": "real sociedad",
    "celta": "celta vigo",
    "espanol": "espanyol",
    "alaves": "deportivo alaves",
    "inter": "inter milan",
    "internazionale": "inter milan",
    "milan": "ac milan",
    "verona": "hellas verona",
    "roma": "as roma",
    "monchengladbach": "borussia monchengladbach",
    "b monchengladbach": "borussia monchengladbach",
    "m gladbach": "borussia monchengladbach",
    "dortmund": "borussia dortmund",
    "leverkusen": "bayer leverkusen",
    "bayern": "bayern munich",
    "bayern munchen": "bayern munich",
    "ein frankfurt": "eintracht frankfurt",
    "frankfurt": "eintracht frankfurt",
    "mainz": "mainz 05",
    "stuttgart": "vfb stuttgart",
    "freiburg": "sc freiburg",
    "wolfsburg": "vfl wolfsburg",
    "paris sg": "paris saint germain",
    "psg": "paris saint germain",
    "psv": "psv eindhoven",
    "az": "az alkmaar",
    "twente": "fc twente",
    "utrecht": "fc utrecht",
    "sparta rotterdam": "sparta rotterdam",
    "go ahead eagles": "go ahead eagles",
    "nec": "nec nijmegen",
    "nac": "nac breda",
    "pec zwolle": "pec zwolle",
    "zwolle": "pec zwolle",
    "heracles": "heracles almelo",
    "fortuna sittard": "fortuna sittard",
    "groningen": "fc groningen",
    "heerenveen": "sc heerenveen",
    "ulsan": "ulsan hd",
    "ulsan hyundai": "ulsan hd",
    "jeonbuk": "jeonbuk hyundai motors",
    "pohang": "pohang steelers",
    "seoul": "fc seoul",
    "gwangju": "gwangju fc",
    "gangwon": "gangwon fc",
    "daegu": "daegu fc",
    "incheon": "incheon united",
    "jeju": "jeju united",
    "suwon fc": "suwon fc",
    "daejeon": "daejeon hana citizen",
    "gimcheon": "gimcheon sangmu",
    "st etienne": "saint etienne",
    "marseille": "olympique marseille",
    "lyon": "olympique lyonnais",
    "monaco": "as monaco",
    "urawa": "urawa red diamonds",
    "urawa reds": "urawa red diamonds",
    "shimizu": "shimizu s pulse",
    "kobe": "vissel kobe",
    "kashima": "kashima antlers",
    "kashiwa": "kashiwa reysol",
    "hiroshima": "sanfrecce hiroshima",
    "kyoto": "kyoto sanga",
    "gamba": "gamba osaka",
    "cerezo": "cerezo osaka",
    "yokohama fm": "yokohama f marinos",
    "f marinos": "yokohama f marinos",
    "kawasaki": "kawasaki frontale",
    "machida": "machida zelvia",
    "tokyo verdy": "tokyo verdy",
    "fc tokyo": "fc tokyo",
    "nagoya": "nagoya grampus",
    "fukuoka": "avispa fukuoka",
    "okayama": "fagiano okayama",
    "chiba": "jef united chiba",
    "central coast": "central coast mariners",
    "melbourne victory": "melbourne victory",
    "melbourne city": "melbourne city",
    "sydney": "sydney fc",
    "western sydney": "western sydney wanderers",
    "ws wanderers": "western sydney wanderers",
    "wellington": "wellington phoenix",
    "auckland": "auckland fc",
    "adelaide": "adelaide united",
    "brisbane": "brisbane roar",
    "perth": "perth glory",
    "macarthur": "macarthur fc",
    "newcastle jets": "newcastle jets",
}

STOP_WORDS = {
    "fc", "cf", "afc", "sc", "ac", "as", "ud", "cd", "rc", "sv",
    "vfb", "tsg", "rb", "1", "04", "05", "de", "club", "the", "and",
}


def canonical_team_name(raw_name: Optional[str]) -> str:
    """将任意数据源的球队名称归一化为无重音标准英文键，兼容常见简称。"""
    if not raw_name:
        return ""
    de_accent = (
        unicodedata.normalize("NFKD", str(raw_name))
        .encode("ascii", "ignore")
        .decode("ascii")
    )
    cleaned = re.sub(r"[^a-z0-9]+", " ", de_accent.lower()).strip()
    if cleaned in TEAM_SYNONYM_MAP:
        return TEAM_SYNONYM_MAP[cleaned]

    tokens = [t for t in cleaned.split() if t not in STOP_WORDS]
    joined = " ".join(tokens) if tokens else cleaned
    return TEAM_SYNONYM_MAP.get(joined, joined)


# 同城多队共享城市词集合：单个城市词绝不允许模糊包含匹配（如 Paris FC != Paris Saint-Germain）
AMBIGUOUS_SINGLE_TOKENS: Set[str] = {
    "paris", "madrid", "milan", "manchester", "london", "tokyo", "osaka",
    "melbourne", "sydney", "verona", "genoa", "seville", "sevilla",
    "sheffield", "bristol", "glasgow", "lisbon", "rome", "roma",
    "guadalajara", "monterrey", "rio", "sao",
}


def teams_match(name_a: str, name_b: str) -> bool:
    """判断两个可能来自不同数据源的队名是否指向同一支球队（严格隔离同城德比队误碰撞）。"""
    ca = canonical_team_name(name_a)
    cb = canonical_team_name(name_b)
    if not ca or not cb:
        return False
    if ca == cb:
        return True

    ta = set(ca.split())
    tb = set(cb.split())
    shorter, longer = (ta, tb) if len(ta) <= len(tb) else (tb, ta)

    # 若较短队名是较长队名的词子集：
    # - 若仅含 1 个词（如 "paris" vs "paris saint germain"），若在同城共享词黑名单中则严禁匹配！
    if shorter.issubset(longer):
        if len(shorter) == 1:
            only_tok = next(iter(shorter))
            if only_tok in AMBIGUOUS_SINGLE_TOKENS or len(only_tok) < 4:
                return False
        return True

    generic = {
        "city", "united", "rovers", "wanderers", "athletic", "real",
        "sporting", "dynamo", "olympique", "borussia", "eintracht",
    }
    meaningful_overlap = (ta & tb) - generic - AMBIGUOUS_SINGLE_TOKENS
    return len(meaningful_overlap) >= 1 and len(ta & tb) >= 2


def _http_get_text(url: str) -> Optional[str]:
    """带重试与超时的通用文本拉取辅助函数。"""
    headers = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36"
        ),
        "Accept": "application/json, text/csv, */*",
    }
    for attempt in range(1, MAX_RETRIES + 2):
        req = urllib.request.Request(url, headers=headers, method="GET")
        try:
            with urllib.request.urlopen(req, timeout=REQUEST_TIMEOUT_SECONDS) as resp:
                return resp.read().decode("utf-8-sig", errors="replace")
        except urllib.error.HTTPError as exc:
            if 400 <= exc.code < 500 and exc.code != 429:
                return None
            if attempt <= MAX_RETRIES:
                time.sleep(1.2 * attempt)
                continue
            return None
        except (urllib.error.URLError, TimeoutError):
            if attempt <= MAX_RETRIES:
                time.sleep(1.2 * attempt)
                continue
            return None
    return None


def _safe_float(val: Any) -> Optional[float]:
    if val is None or val == "":
        return None
    try:
        return float(str(val).strip())
    except ValueError:
        return None


def _safe_int(val: Any) -> Optional[int]:
    f = _safe_float(val)
    return int(round(f)) if f is not None else None


def parse_football_data_csv(csv_text: str, league_name: str) -> Tuple[Dict[str, Dict[str, Any]], List[Dict[str, Any]]]:
    """解析单份 Football-Data.co.uk 赛季 CSV，返回 (各队主客场真实 xG 画像, 已完赛历史比赛列表)。"""
    reader = csv.DictReader(io.StringIO(csv_text))
    team_records: Dict[str, Dict[str, Any]] = {}
    historical_matches: List[Dict[str, Any]] = []

    def _ensure_team(t_key: str, display: str) -> Dict[str, Any]:
        if t_key not in team_records:
            team_records[t_key] = {
                "team_key": t_key,
                "display_name": display,
                "league_name": league_name,
                "home_gp": 0,
                "away_gp": 0,
                "home_xg_for": 0.0,
                "home_xg_against": 0.0,
                "away_xg_for": 0.0,
                "away_xg_against": 0.0,
                "home_goals_for": 0,
                "home_goals_against": 0,
                "away_goals_for": 0,
                "away_goals_against": 0,
                "recent_matches": [],
            }
        return team_records[t_key]

    for row in reader:
        home_raw = (row.get("HomeTeam") or "").strip()
        away_raw = (row.get("AwayTeam") or "").strip()
        fthg = _safe_int(row.get("FTHG"))
        ftag = _safe_int(row.get("FTAG"))
        if not home_raw or not away_raw or fthg is None or ftag is None:
            continue

        h_key = canonical_team_name(home_raw)
        a_key = canonical_team_name(away_raw)
        ht = _ensure_team(h_key, home_raw)
        at = _ensure_team(a_key, away_raw)

        # 优先使用原生 HxG / AxG；若个别场次缺失，用射正/射门经验公式平滑兜底
        hxg = _safe_float(row.get("HxG"))
        axg = _safe_float(row.get("AxG"))
        hst, ast = _safe_float(row.get("HST")), _safe_float(row.get("AST"))
        hs, as_ = _safe_float(row.get("HS")), _safe_float(row.get("AS"))
        if hxg is None and hst is not None and hs is not None:
            hxg = round(0.30 * hst + 0.04 * max(0.0, hs - hst), 2)
        if axg is None and ast is not None and as_ is not None:
            axg = round(0.30 * ast + 0.04 * max(0.0, as_ - ast), 2)

        ht["home_gp"] += 1
        ht["home_goals_for"] += fthg
        ht["home_goals_against"] += ftag
        if hxg is not None and axg is not None:
            ht["home_xg_for"] += hxg
            ht["home_xg_against"] += axg
            ht["recent_matches"].append({"xg_f": hxg, "xg_a": axg, "gf": fthg, "ga": ftag})

        at["away_gp"] += 1
        at["away_goals_for"] += ftag
        at["away_goals_against"] += fthg
        if hxg is not None and axg is not None:
            at["away_xg_for"] += axg
            at["away_xg_against"] += hxg
            at["recent_matches"].append({"xg_f": axg, "xg_a": hxg, "gf": ftag, "ga": fthg})

        # 提取历史初盘/收盘赔率与红牌信息，用于预热 SQLite 历史回测库
        raw_date = (row.get("Date") or "").strip()
        iso_date = raw_date
        for fmt in ("%d/%m/%Y", "%d/%m/%y", "%Y-%m-%d"):
            try:
                iso_date = datetime.strptime(raw_date, fmt).strftime("%Y-%m-%d")
                break
            except ValueError:
                continue

        hr = _safe_int(row.get("HR")) or 0
        ar = _safe_int(row.get("AR")) or 0
        historical_matches.append(
            {
                "date": iso_date,
                "league_name": league_name,
                "home_team": home_raw,
                "away_team": away_raw,
                "ht_home": _safe_int(row.get("HTHG")),
                "ht_away": _safe_int(row.get("HTAG")),
                "ft_home": fthg,
                "ft_away": ftag,
                "home_xg": hxg,
                "away_xg": axg,
                "home_red_cards": hr,
                "away_red_cards": ar,
                "open_1": _safe_float(row.get("AvgH")) or _safe_float(row.get("B365H")),
                "open_x": _safe_float(row.get("AvgD")) or _safe_float(row.get("B365D")),
                "open_2": _safe_float(row.get("AvgA")) or _safe_float(row.get("B365A")),
                "close_1": _safe_float(row.get("AvgCH")) or _safe_float(row.get("B365CH")),
                "close_x": _safe_float(row.get("AvgCD")) or _safe_float(row.get("B365CD")),
                "close_2": _safe_float(row.get("AvgCA")) or _safe_float(row.get("B365CA")),
                "open_ah_line": (row.get("AHh") or "").strip(),
                "close_ah_line": (row.get("AHCh") or row.get("AHh") or "").strip(),
            }
        )

    # 汇总计算场均 xG、近期滚动 xG 与运气回归差值
    profiles: Dict[str, Dict[str, Any]] = {}
    for t_key, rec in team_records.items():
        h_gp = max(1, rec["home_gp"])
        a_gp = max(1, rec["away_gp"])
        tot_gp = rec["home_gp"] + rec["away_gp"]
        if tot_gp == 0:
            continue
        tot_xg_f = rec["home_xg_for"] + rec["away_xg_for"]
        tot_xg_a = rec["home_xg_against"] + rec["away_xg_against"]
        tot_gf = rec["home_goals_for"] + rec["away_goals_for"]
        tot_ga = rec["home_goals_against"] + rec["away_goals_against"]
        last5 = rec["recent_matches"][-5:]
        l5_xg_f = round(sum(m["xg_f"] for m in last5) / len(last5), 2) if last5 else None
        l5_xg_a = round(sum(m["xg_a"] for m in last5) / len(last5), 2) if last5 else None

        profiles[t_key] = {
            "team_key": t_key,
            "display_name": rec["display_name"],
            "league_name": league_name,
            "matches_played": tot_gp,
            "home_xg_per_game": round(rec["home_xg_for"] / h_gp, 2),
            "home_xga_per_game": round(rec["home_xg_against"] / h_gp, 2),
            "away_xg_per_game": round(rec["away_xg_for"] / a_gp, 2),
            "away_xga_per_game": round(rec["away_xg_against"] / a_gp, 2),
            "overall_xg_per_game": round(tot_xg_f / tot_gp, 2),
            "overall_xga_per_game": round(tot_xg_a / tot_gp, 2),
            "last5_xg_per_game": l5_xg_f,
            "last5_xga_per_game": l5_xg_a,
            # 正数代表实际进球显著多于预期进球（射门运气偏高，存在均值回归风险）
            "attack_luck_diff": round(tot_gf - tot_xg_f, 2),
            # 正数代表实际丢球少于预期丢球（门将/防线运气偏高）
            "defense_luck_diff": round(tot_xg_a - tot_ga, 2),
        }

    return profiles, historical_matches


def parse_espn_standings_payload(payload: Dict[str, Any], league_name: str) -> Dict[str, Dict[str, Any]]:
    """解析 ESPN 联赛积分榜 JSON，提取排名、积分、胜平负与场均进失球。"""
    out: Dict[str, Dict[str, Any]] = {}
    children = payload.get("children") or []
    entries: List[Dict[str, Any]] = []
    for child in children:
        if isinstance(child, dict):
            entries.extend(((child.get("standings") or {}).get("entries")) or [])
    if not entries and isinstance(payload.get("standings"), dict):
        entries = payload["standings"].get("entries") or []

    total_teams = len(entries)
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        team_obj = entry.get("team") or {}
        t_name = str(team_obj.get("displayName") or team_obj.get("name") or "").strip()
        if not t_name:
            continue
        t_key = canonical_team_name(t_name)
        stats_map: Dict[str, Any] = {}
        for st in entry.get("stats") or []:
            if isinstance(st, dict) and st.get("name"):
                stats_map[str(st["name"])] = st.get("value") if st.get("value") is not None else st.get("displayValue")

        gp = max(1, int(float(stats_map.get("gamesPlayed") or 1)))
        gf = float(stats_map.get("pointsFor") or 0.0)
        ga = float(stats_map.get("pointsAgainst") or 0.0)
        rank = int(float(stats_map.get("rank") or 0))
        pts = int(float(stats_map.get("points") or 0))
        wins = int(float(stats_map.get("wins") or 0))
        ties = int(float(stats_map.get("ties") or 0))
        losses = int(float(stats_map.get("losses") or 0))

        out[t_key] = {
            "team_key": t_key,
            "display_name": t_name,
            "league_name": league_name,
            "rank": rank,
            "total_teams": total_teams,
            "games_played": int(float(stats_map.get("gamesPlayed") or 0)),
            "points": pts,
            "record": f"{wins}胜{ties}平{losses}负",
            "goals_for": int(gf),
            "goals_against": int(ga),
            "goal_diff": int(gf - ga),
            "gf_per_game": round(gf / gp, 2),
            "ga_per_game": round(ga / gp, 2),
        }
    return out


def _parse_minute_int(clock_display: Any, clock_seconds: Any) -> Optional[int]:
    """从 ESPN clock 对象解析比赛分钟数（如 \"45'+2'\" -> 45, 2396.0 -> 40）。"""
    if clock_display:
        m = re.match(r"^\s*(\d+)", str(clock_display))
        if m:
            return int(m.group(1))
    if clock_seconds is not None:
        try:
            sec = float(clock_seconds)
            if sec > 0:
                return max(1, int(round(sec / 60.0)))
        except (TypeError, ValueError):
            pass
    return None


def parse_espn_match_summary(
    summary: Dict[str, Any],
    kickoff_utc: Optional[datetime] = None,
) -> Dict[str, Any]:
    """解析单场 ESPN summary 接口，提取赛前休息天数、近期战绩、正式 11 人首发/替补及完场比分与红牌分钟。"""
    header_comps = (summary.get("header") or {}).get("competitions") or []
    header_comp = header_comps[0] if header_comps and isinstance(header_comps[0], dict) else {}

    # 解析开球时间（若外部未传入则从 header 提取）
    if kickoff_utc is None and header_comp.get("date"):
        try:
            kickoff_utc = datetime.fromisoformat(str(header_comp["date"]).replace("Z", "+00:00"))
        except ValueError:
            kickoff_utc = None

    state = str((((header_comp.get("status") or {}).get("type") or {}).get("state")) or "").lower()
    venue_name = str(((summary.get("gameInfo") or {}).get("venue") or {}).get("fullName") or "").strip()

    # 1. 提取主客队基础信息、半全场比分
    teams_meta: Dict[str, Dict[str, Any]] = {"home": {}, "away": {}}
    team_id_to_side: Dict[str, str] = {}
    for comp in header_comp.get("competitors") or []:
        if not isinstance(comp, dict):
            continue
        side = str(comp.get("homeAway") or "")
        if side not in ("home", "away"):
            continue
        t_obj = comp.get("team") or {}
        tid = str(t_obj.get("id") or "")
        tname = str(t_obj.get("displayName") or t_obj.get("name") or "").strip()
        if tid:
            team_id_to_side[tid] = side
        linescores = comp.get("linescores") or []
        ht_score = _safe_int(linescores[0].get("displayValue")) if (linescores and isinstance(linescores[0], dict)) else None
        ft_score = _safe_int(comp.get("score"))
        teams_meta[side] = {
            "team_id": tid,
            "team_name": tname,
            "ht_score": ht_score,
            "ft_score": ft_score,
        }

    # 2. 提取近 5 场战绩与距上一场正式比赛的休息天数
    form_and_rest: Dict[str, Dict[str, Any]] = {"home": {}, "away": {}}
    for block in summary.get("lastFiveGames") or []:
        if not isinstance(block, dict):
            continue
        tid = str((block.get("team") or {}).get("id") or "")
        side = team_id_to_side.get(tid)
        if not side:
            continue
        evs = [e for e in (block.get("events") or []) if isinstance(e, dict)]
        results_seq: List[str] = []
        latest_prev_dt: Optional[datetime] = None
        midweek_cup = False

        for ev in evs:
            res = str(ev.get("gameResult") or "").strip().upper()
            if res in ("W", "D", "L"):
                results_seq.append(res)
            gdate_str = str(ev.get("gameDate") or "")
            if gdate_str:
                try:
                    gdt = datetime.fromisoformat(gdate_str.replace("Z", "+00:00"))
                    if kickoff_utc is None or gdt < kickoff_utc - timedelta(hours=3):
                        if latest_prev_dt is None or gdt > latest_prev_dt:
                            latest_prev_dt = gdt
                            comp_title = str(ev.get("competitionName") or ev.get("leagueName") or "").lower()
                            if any(k in comp_title for k in ("champions", "europa", "cup", "copa", "pokal", "coupe")):
                                midweek_cup = True
                except ValueError:
                    pass

        rest_days: Optional[float] = None
        if kickoff_utc is not None and latest_prev_dt is not None:
            delta_hours = (kickoff_utc - latest_prev_dt).total_seconds() / 3600.0
            if 12.0 <= delta_hours <= 720.0:
                rest_days = round(delta_hours / 24.0, 1)

        form_and_rest[side] = {
            "form_str": "-".join(results_seq[:5]),
            "rest_days": rest_days,
            "prev_was_cup_or_ continental": midweek_cup,
        }

    # 3. 提取正式 11 人首发与替补名单（rosters）
    lineups: Dict[str, Dict[str, Any]] = {"home": {"confirmed": False}, "away": {"confirmed": False}}
    for ros_block in summary.get("rosters") or []:
        if not isinstance(ros_block, dict):
            continue
        side = str(ros_block.get("homeAway") or "")
        if side not in ("home", "away"):
            continue
        formation = str(ros_block.get("formation") or "").strip()
        starters: List[str] = []
        bench: List[str] = []
        for p in ros_block.get("roster") or []:
            if not isinstance(p, dict):
                continue
            ath = p.get("athlete") or {}
            pname = str(ath.get("displayName") or ath.get("shortName") or "").strip()
            jersey = str(p.get("jersey") or "").strip()
            pos = str((p.get("position") or {}).get("abbreviation") or "").strip()
            label = f"#{jersey} {pname}" + (f"({pos})" if pos else "") if jersey else pname
            if p.get("starter") is True:
                starters.append(label)
            else:
                bench.append(label)

        if len(starters) == 11:
            lineups[side] = {
                "confirmed": True,
                "formation": formation,
                "starters": starters,
                "bench": bench,
                "bench_count": len(bench),
                "short_bench_warning": len(bench) < 7,
            }

    # 4. 提取完场或赛中红牌事件（含精确分钟数）
    red_cards: List[Dict[str, Any]] = []
    seen_red_keys: Set[Tuple[str, int]] = set()

    for det in header_comp.get("details") or []:
        if not isinstance(det, dict) or not det.get("redCard"):
            continue
        tid = str((det.get("team") or {}).get("id") or "")
        side = team_id_to_side.get(tid, "unknown")
        clock_obj = det.get("clock") or {}
        minute = _parse_minute_int(clock_obj.get("displayValue"), clock_obj.get("value")) or 90
        parts = det.get("participants") or []
        player = str(((parts[0].get("athlete") or {}).get("displayName")) if parts else "")
        rk = (side, minute)
        if rk not in seen_red_keys:
            seen_red_keys.add(rk)
            red_cards.append({"side": side, "minute": minute, "player": player})

    for ke in summary.get("keyEvents") or []:
        if not isinstance(ke, dict):
            continue
        ktype = str(((ke.get("type") or {}).get("type")) or "").lower()
        if "red" not in ktype and "second-yellow" not in ktype:
            continue
        tid = str((ke.get("team") or {}).get("id") or "")
        side = team_id_to_side.get(tid, "unknown")
        clock_obj = ke.get("clock") or {}
        minute = _parse_minute_int(clock_obj.get("displayValue"), clock_obj.get("value")) or 90
        rk = (side, minute)
        if rk not in seen_red_keys:
            seen_red_keys.add(rk)
            red_cards.append({"side": side, "minute": minute, "player": str(ke.get("text") or "").strip()})

    red_cards.sort(key=lambda r: r["minute"])
    home_reds = sum(1 for r in red_cards if r["side"] == "home")
    away_reds = sum(1 for r in red_cards if r["side"] == "away")
    earliest_red = red_cards[0]["minute"] if red_cards else None

    return {
        "state": state,
        "venue": venue_name,
        "teams": teams_meta,
        "form_and_rest": form_and_rest,
        "lineups": lineups,
        "red_cards": red_cards,
        "home_red_cards": home_reds,
        "away_red_cards": away_reds,
        "earliest_red_minute": earliest_red,
        "is_early_red_tainted": bool(earliest_red is not None and earliest_red <= 60),
    }


def estimate_match_expected_goals(
    home_team: str,
    away_team: str,
    league_name: str,
    xg_profiles: Dict[str, Dict[str, Any]],
    standings_by_league: Dict[str, Dict[str, Dict[str, Any]]],
    rest_home: Optional[float] = None,
    rest_away: Optional[float] = None,
) -> Optional[Dict[str, Any]]:
    """融合真实主客场 xG（优先）或积分榜主客攻防效率 + 休息疲劳微调，推算本场主客期望进球（lambda）。"""
    hk = canonical_team_name(home_team)
    ak = canonical_team_name(away_team)

    def _lookup(pool: Dict[str, Dict[str, Any]], raw_name: str, canon_key: str) -> Optional[Dict[str, Any]]:
        if canon_key in pool:
            return pool[canon_key]
        for _, item in pool.items():
            if teams_match(raw_name, item.get("display_name", "")):
                return item
        return None

    h_xg = _lookup(xg_profiles, home_team, hk)
    a_xg = _lookup(xg_profiles, away_team, ak)

    source_type = ""
    lam_h: Optional[float] = None
    lam_a: Optional[float] = None

    if h_xg and a_xg and h_xg.get("matches_played", 0) >= 3 and a_xg.get("matches_played", 0) >= 3:
        # 1. 五大联赛：主客分项(40%)已自带主客场差异，仅对全季(40%)与近5场(20%)混算均值乘主客基准比对齐，消除重复加权
        league_avg_goal = 1.36
        league_home_avg = 1.50
        league_away_avg = 1.22
        hm_factor = league_home_avg / league_avg_goal
        aw_factor = league_away_avg / league_avg_goal
        prior_k = 3.0
        h_gp = float(h_xg["matches_played"])
        a_gp = float(a_xg["matches_played"])

        h_l5_xg = h_xg.get("last5_xg_per_game") or h_xg["overall_xg_per_game"]
        h_l5_xga = h_xg.get("last5_xga_per_game") or h_xg["overall_xga_per_game"]
        a_l5_xg = a_xg.get("last5_xg_per_game") or a_xg["overall_xg_per_game"]
        a_l5_xga = a_xg.get("last5_xga_per_game") or a_xg["overall_xga_per_game"]

        h_att_raw = (
            0.40 * h_xg["home_xg_per_game"]
            + 0.40 * (h_xg["overall_xg_per_game"] * hm_factor)
            + 0.20 * (h_l5_xg * hm_factor)
        )
        h_def_raw = (
            0.40 * h_xg["home_xga_per_game"]
            + 0.40 * (h_xg["overall_xga_per_game"] * aw_factor)
            + 0.20 * (h_l5_xga * aw_factor)
        )
        a_att_raw = (
            0.40 * a_xg["away_xg_per_game"]
            + 0.40 * (a_xg["overall_xg_per_game"] * aw_factor)
            + 0.20 * (a_l5_xg * aw_factor)
        )
        a_def_raw = (
            0.40 * a_xg["away_xga_per_game"]
            + 0.40 * (a_xg["overall_xga_per_game"] * hm_factor)
            + 0.20 * (a_l5_xga * hm_factor)
        )

        h_att = (h_gp * h_att_raw + prior_k * league_home_avg) / (h_gp + prior_k)
        h_def = (h_gp * h_def_raw + prior_k * league_away_avg) / (h_gp + prior_k)
        a_att = (a_gp * a_att_raw + prior_k * league_away_avg) / (a_gp + prior_k)
        a_def = (a_gp * a_def_raw + prior_k * league_home_avg) / (a_gp + prior_k)

        lam_h = (h_att * a_def) / league_home_avg
        lam_a = (a_att * h_def) / league_away_avg
        source_type = "season_xg"
    else:
        # 2. 日职/澳超/杯赛兜底：使用 ESPN 积分榜场均进失球 + k=5 场贝叶斯先验收缩 + 主场优势因子
        lg_st = standings_by_league.get(league_name) or {}
        hs = _lookup(lg_st, home_team, hk)
        as_ = _lookup(lg_st, away_team, ak)
        if hs and as_ and hs.get("games_played", 0) >= 3 and as_.get("games_played", 0) >= 3:
            lg_avg = max(1.10, sum(v["gf_per_game"] for v in lg_st.values()) / max(1, len(lg_st)))
            pk = 5.0
            hgp, agp = float(hs["games_played"]), float(as_["games_played"])
            h_gf = (hgp * hs["gf_per_game"] + pk * lg_avg) / (hgp + pk)
            h_ga = (hgp * hs["ga_per_game"] + pk * lg_avg) / (hgp + pk)
            a_gf = (agp * as_["gf_per_game"] + pk * lg_avg) / (agp + pk)
            a_ga = (agp * as_["ga_per_game"] + pk * lg_avg) / (agp + pk)
            lam_h = ((h_gf * a_ga) / lg_avg) * 1.07
            lam_a = ((a_gf * h_ga) / lg_avg) * 0.93
            source_type = "standings_gf_ga"

    if lam_h is None or lam_a is None:
        return None

    # 3. 赛程紧密与体能差微调：若一方休息不足 3.6 天且比对手少休 >= 2.0 天，期望进球下调 5%，预期失球上调 4%
    fatigue_note = ""
    if rest_home is not None and rest_away is not None:
        diff = rest_home - rest_away
        if rest_home <= 3.6 and diff <= -2.0:
            lam_h *= 0.95
            lam_a *= 1.04
            fatigue_note = f"主队连轴转少休 {abs(diff):.1f} 天"
        elif rest_away <= 3.6 and diff >= 2.0:
            lam_a *= 0.95
            lam_h *= 1.04
            fatigue_note = f"客队连轴转少休 {abs(diff):.1f} 天"

    return {
        "lambda_home": round(max(0.25, min(lam_h, 4.2)), 2),
        "lambda_away": round(max(0.25, min(lam_a, 4.2)), 2),
        "source": source_type,
        "fatigue_note": fatigue_note,
        "home_xg_profile": h_xg,
        "away_xg_profile": a_xg,
    }


def refresh_macro_fundamentals(
    cache_dir: Path = Path(FUNDAMENTALS_CACHE_DIR),
    max_cache_age_hours: float = 6.0,
    force: bool = False,
) -> Tuple[Dict[str, Dict[str, Any]], Dict[str, Dict[str, Dict[str, Any]]], List[Dict[str, Any]]]:
    """拉取并缓存五大联赛真实 xG 画像、历史完场样本及核心联赛 ESPN 实时积分榜（默认 6 小时内复用缓存避免重复请求）。"""
    cache_dir.mkdir(parents=True, exist_ok=True)
    xg_cache_path = cache_dir / "xg_profiles_2627.json"
    standings_cache_path = cache_dir / "espn_standings.json"
    seed_matches_path = cache_dir / "fd_seed_matches_2627.json"

    now_ts = time.time()
    cache_fresh = (
        not force
        and xg_cache_path.exists()
        and standings_cache_path.exists()
        and (now_ts - xg_cache_path.stat().st_mtime) < max_cache_age_hours * 3600
    )

    if cache_fresh:
        try:
            xg_profiles = json.loads(xg_cache_path.read_text(encoding="utf-8"))
            standings_by_league = json.loads(standings_cache_path.read_text(encoding="utf-8"))
            # 检测新配置的联赛是否缺失于旧缓存，若缺失则自动穿透缓存立即刷新
            expected_espn_core = {
                lg["name"] for lg in LEAGUES if lg["name"] in CORE_LEAGUE_NAMES
            }
            missing_standings = expected_espn_core - set(standings_by_league.keys())
            cached_xg_leagues = {
                str(v.get("league_name") or "") for v in xg_profiles.values() if isinstance(v, dict)
            }
            missing_xg = set(FOOTBALL_DATA_2627_URLS.keys()) - cached_xg_leagues
            if not missing_standings and not missing_xg:
                seed_matches = (
                    json.loads(seed_matches_path.read_text(encoding="utf-8"))
                    if seed_matches_path.exists()
                    else []
                )
                return xg_profiles, standings_by_league, seed_matches
        except (OSError, json.JSONDecodeError):
            pass

    xg_profiles: Dict[str, Dict[str, Any]] = {}
    seed_matches: List[Dict[str, Any]] = []
    for lg_name, url in FOOTBALL_DATA_2627_URLS.items():
        csv_text = _http_get_text(url)
        if not csv_text:
            continue
        prof, hist = parse_football_data_csv(csv_text, lg_name)
        xg_profiles.update(prof)
        seed_matches.extend(hist)

    standings_by_league: Dict[str, Dict[str, Dict[str, Any]]] = {}
    core_espn = [lg for lg in LEAGUES if lg["name"] in CORE_LEAGUE_NAMES]
    with concurrent.futures.ThreadPoolExecutor(max_workers=5) as executor:
        fmap = {
            executor.submit(_http_get_text, ESPN_STANDINGS_URL.format(slug=lg["slug"])): lg
            for lg in core_espn
        }
        for fut in concurrent.futures.as_completed(fmap):
            lg = fmap[fut]
            body = fut.result()
            if not body:
                continue
            try:
                parsed_st = parse_espn_standings_payload(json.loads(body), lg["name"])
                if parsed_st:
                    standings_by_league[lg["name"]] = parsed_st
            except json.JSONDecodeError:
                continue

    if xg_profiles:
        xg_cache_path.write_text(json.dumps(xg_profiles, ensure_ascii=False, indent=2), encoding="utf-8")
    if standings_by_league:
        standings_cache_path.write_text(
            json.dumps(standings_by_league, ensure_ascii=False, indent=2), encoding="utf-8"
        )
    if seed_matches:
        seed_matches_path.write_text(json.dumps(seed_matches, ensure_ascii=False), encoding="utf-8")

    return xg_profiles, standings_by_league, seed_matches


def collect_espn_match_contexts(
    lookahead_days: int = 2,
    lookback_days: int = 1,
    cache_dir: Path = Path(FUNDAMENTALS_CACHE_DIR),
    only_core: bool = True,
    sniper_window_only: bool = False,
) -> Dict[str, Dict[str, Any]]:
    """拉取近期已完赛（供回测结算）与待开赛核心场次的 ESPN 单场情报（首发阵容、休息天数、完场红牌与比分）。"""
    cache_dir.mkdir(parents=True, exist_ok=True)
    ctx_path = cache_dir / "espn_match_contexts.json"

    existing_contexts: Dict[str, Dict[str, Any]] = {}
    if ctx_path.exists():
        try:
            existing_contexts = json.loads(ctx_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            existing_contexts = {}

    now_cst = datetime.now(CN_TZ)
    now_utc = now_cst.astimezone(timezone.utc)
    dates = [
        (now_cst + timedelta(days=offset)).strftime("%Y%m%d")
        for offset in range(-max(0, lookback_days), max(0, lookahead_days) + 1)
    ]
    if sniper_window_only:
        dates = [now_cst.strftime("%Y%m%d"), (now_cst + timedelta(days=1)).strftime("%Y%m%d")]

    target_leagues = [
        lg for lg in LEAGUES if (not only_core or lg["name"] in CORE_LEAGUE_NAMES)
    ]

    candidate_events: List[Tuple[str, str, str, Optional[datetime], str]] = []
    seen_eids: Set[str] = set()

    for lg in target_leagues:
        for d_str in dates:
            body = _http_get_text(f"{ESPN_SCOREBOARD_URL.format(slug=lg['slug'])}?dates={d_str}")
            if not body:
                continue
            try:
                sb = json.loads(body)
            except json.JSONDecodeError:
                continue
            for ev in sb.get("events") or []:
                if not isinstance(ev, dict):
                    continue
                eid = str(ev.get("id") or "").strip()
                if not eid or eid in seen_eids:
                    continue
                seen_eids.add(eid)
                state = str((((ev.get("status") or {}).get("type") or {}).get("state")) or "").lower()
                dt_utc: Optional[datetime] = None
                if ev.get("date"):
                    try:
                        dt_utc = datetime.fromisoformat(str(ev["date"]).replace("Z", "+00:00"))
                    except ValueError:
                        dt_utc = None

                # 过滤决策：
                # - 已完赛且已缓存 settled 状态的比赛无需重复请求 summary；
                # - 临场专采模式下，仅请求距离开球 -5 ~ +70 分钟的比赛以秒抓首发
                cached = existing_contexts.get(eid)
                if state == "post" and cached and cached.get("state") == "post":
                    continue
                if sniper_window_only:
                    if dt_utc is None:
                        continue
                    mins_to_ko = (dt_utc - now_utc).total_seconds() / 60.0
                    if not (-5.0 <= mins_to_ko <= 70.0):
                        continue
                else:
                    # 常规整点模式：只拉完场待结算赛事 + 未来 36 小时内待开赛赛事（避免为 3 天后的远期比赛浪费请求）
                    if state == "pre" and dt_utc is not None:
                        hours_to_ko = (dt_utc - now_utc).total_seconds() / 3600.0
                        if hours_to_ko > 36.0:
                            continue

                candidate_events.append((lg["slug"], lg["name"], eid, dt_utc, state))

    def _fetch_one(item: Tuple[str, str, str, Optional[datetime], str]) -> Optional[Tuple[str, Dict[str, Any]]]:
        slug, lg_name, eid, dt_utc, _ = item
        raw = _http_get_text(ESPN_SUMMARY_URL.format(slug=slug, event_id=eid))
        if not raw:
            return None
        try:
            parsed = parse_espn_match_summary(json.loads(raw), kickoff_utc=dt_utc)
            parsed["espn_event_id"] = eid
            parsed["league_slug"] = slug
            parsed["league_name"] = lg_name
            parsed["kickoff_cst"] = (
                dt_utc.astimezone(CN_TZ).strftime("%Y-%m-%d %H:%M") if dt_utc else ""
            )
            parsed["updated_at_cst"] = datetime.now(CN_TZ).strftime("%Y-%m-%d %H:%M:%S")
            return eid, parsed
        except json.JSONDecodeError:
            return None

    if candidate_events:
        with concurrent.futures.ThreadPoolExecutor(max_workers=6) as executor:
            for res in executor.map(_fetch_one, candidate_events):
                if res is not None:
                    eid, ctx = res
                    existing_contexts[eid] = ctx

    # 仅保留最近 7 天内的单场上下文缓存，防止 JSON 无限膨胀
    cutoff_date = (now_cst - timedelta(days=7)).strftime("%Y-%m-%d")
    pruned = {
        k: v
        for k, v in existing_contexts.items()
        if not v.get("kickoff_cst") or v["kickoff_cst"][:10] >= cutoff_date
    }
    ctx_path.write_text(json.dumps(pruned, ensure_ascii=False, indent=2), encoding="utf-8")
    return pruned
