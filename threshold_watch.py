"""15 分钟非整点全市场异动阈值探测实验引擎（>= 1.0% 精准复核门控）。

设计目标：
- 在 100% 保留原有「整点全量 + T-45m/T-15m 临场必采」的前提下，叠加非整点全市场事件驱动巡检；
- 足球采用「两阶段探测」：
  1. 阶段 1（极速初筛，约 3~4 秒）：并行扫描全联赛 1X2/AH/OU 列表接口的 MAX 报价与主盘线，
     与上一份已落盘快照的同口径 MAX 报价对比，放宽至 >= 0.65% 筛出候选池；
  2. 阶段 2（精准复核，零误报）：仅对候选池拉取全公司完整三盘，以多公司去水共识概率 >= 1.0%
     或主盘跨线 / 新开盘做最终裁定，过滤掉单家小公司异常高赔抖动；
- NBA 因每日场次少，直接在内存全量拉取完整三盘与 ESPN 官方伤病名单，精准比对 >= 1.0% / 盘线 >= 0.5 分 / 伤病变更；
- 足球与 NBA 均未达标时零写盘、零 Git 提交；触发落盘时向实验日志追加一行 JSONL 留痕以便后续复盘评估。
"""

from __future__ import annotations

import concurrent.futures
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

from config import (
    CORE_LEAGUE_NAMES,
    DEFAULT_LOOKAHEAD_DAYS,
    ODDSSAFARI_API_BASE,
    ODDSSAFARI_LEAGUES,
    THRESHOLD_EXPERIMENT_LOG_PATH,
    THRESHOLD_WATCH_NBA_LINE_DELTA,
    THRESHOLD_WATCH_OU_FALLBACK_HOURS,
    THRESHOLD_WATCH_PRESCREEN_DELTA,
    THRESHOLD_WATCH_PROB_DELTA,
)
from fetch_oddssafari import (
    parse_float,
    parse_line_numeric,
    parse_oddssafari_datetime_to_cst,
    request_json,
)
from odds_math import (
    remove_margin_power,
    summarize_1x2_consensus,
    summarize_two_way_consensus,
)
from team_names_zh import translate_team_name

CN_TZ = timezone(timedelta(hours=8))


def load_latest_snapshot(snapshot_dir: Path, pattern: str) -> Optional[Dict[str, Any]]:
    """读取目录下最新一份已落盘快照 JSON。"""
    if not snapshot_dir.exists():
        return None
    files = sorted(snapshot_dir.glob(pattern))
    for path in reversed(files):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(data, dict) and data.get("matches"):
                return data
        except (OSError, json.JSONDecodeError):
            continue
    return None


def _max_1x2_probs_from_bookmakers(bks: Dict[str, Dict[str, float]]) -> Optional[Tuple[float, float, float]]:
    """从旧快照的多公司 1X2 字典提取全市场 MAX 报价并计算去水概率（与列表接口同口径）。"""
    if not bks:
        return None
    q1 = [float(v["1"]) for v in bks.values() if isinstance(v, dict) and v.get("1")]
    qx = [float(v["X"]) for v in bks.values() if isinstance(v, dict) and v.get("X")]
    q2 = [float(v["2"]) for v in bks.values() if isinstance(v, dict) and v.get("2")]
    if not (q1 and qx and q2):
        return None
    fp = remove_margin_power((max(q1), max(qx), max(q2)))
    if not fp or len(fp) != 3:
        return None
    return (fp[0], fp[1], fp[2])


def _max_two_way_prob_from_bookmakers(
    bks: Dict[str, Dict[str, float]],
    side_a: str,
    side_b: str,
) -> Optional[float]:
    """从旧快照的二项盘口字典提取全市场 MAX 报价并计算 side_a 去水概率（与列表接口同口径）。"""
    if not bks:
        return None
    qa = [float(v[side_a]) for v in bks.values() if isinstance(v, dict) and v.get(side_a)]
    qb = [float(v[side_b]) for v in bks.values() if isinstance(v, dict) and v.get(side_b)]
    if not (qa and qb):
        return None
    fp = remove_margin_power((max(qa), max(qb)))
    if not fp or len(fp) != 2:
        return None
    return fp[0]


def _lines_differ(line_a: Optional[str], line_b: Optional[str]) -> bool:
    """比较两条盘口线是否跨线（自动归一化 '-0.5' 与 '-0.50' 等等价格式）。"""
    sa = str(line_a or "").strip()
    sb = str(line_b or "").strip()
    if not sa or not sb:
        return False
    na = parse_line_numeric(sa)
    nb = parse_line_numeric(sb)
    if na is not None and nb is not None:
        return abs(na - nb) > 1e-6
    return sa != sb


def _parse_list_bets_map(bets: Any) -> Dict[str, float]:
    """解析 OddsSafari 联赛列表页返回的聚合 MAX Bets 列表。"""
    out: Dict[str, float] = {}
    if not isinstance(bets, list):
        return out
    for item in bets:
        if not isinstance(item, dict):
            continue
        code = str(item.get("Outcome") or "").strip().upper()
        q = parse_float(item.get("Quote"))
        if code and q is not None and q > 1.0:
            out[code] = q
    return out


def _fetch_league_market_list(
    league: Dict[str, Any],
    market_type_id: int,
    now_cst: datetime,
    lookahead_days: int,
) -> Dict[str, Dict[str, Any]]:
    """拉取单个联赛指定盘口的列表聚合数据，返回 {event_id: 摘要字典}。"""
    lid = league["league_id"]
    url = (
        f"{ODDSSAFARI_API_BASE}/get_league_page_market_type_markets?"
        f"LeagueID={lid}&MarketTypeID={market_type_id}&ScopeID=103&ParamID=0&Lang=en"
    )
    payload, status = request_json(url)
    if not payload or status != 200:
        return {}

    grouped = payload.get("EventsGroupDate") or {}
    if not isinstance(grouped, dict):
        return {}

    min_cst = now_cst - timedelta(hours=1)
    max_cst = now_cst + timedelta(days=max(0, lookahead_days) + 1)
    detail_tier = str(
        league.get("detail_tier")
        or ("core" if str(league.get("name")) in CORE_LEAGUE_NAMES else "basic")
    )

    out: Dict[str, Dict[str, Any]] = {}
    for _, day_block in grouped.items():
        if not isinstance(day_block, dict):
            continue
        for ev in day_block.get("Events") or []:
            if not isinstance(ev, dict):
                continue
            eid = str(ev.get("EventID") or "").strip()
            if not eid or eid in out:
                continue
            dt_cst, kickoff_str = parse_oddssafari_datetime_to_cst(ev.get("EventDate"))
            if dt_cst is None or dt_cst < min_cst or dt_cst > max_cst:
                continue
            out[eid] = {
                "event_id": eid,
                "league_id": lid,
                "league_name": str(league["name"]),
                "league_region": str(league["region"]),
                "league_tier": str(league.get("tier") or "global"),
                "detail_tier": detail_tier,
                "kickoff_cst": kickoff_str,
                "kickoff_dt": dt_cst,
                "home_team": str(ev.get("EventParticipant1_Name") or "").strip(),
                "away_team": str(ev.get("EventParticipant2_Name") or "").strip(),
                "event_url": str((ev.get("EventUrls") or {}).get("en") or ""),
                "param_name": str(ev.get("ParamName") or "").strip(),
                "bets": _parse_list_bets_map(ev.get("Bets")),
            }
    return out


def _find_prev_line_max_prob(
    mkt: Dict[str, Any],
    target_line: str,
    side_a: str,
    side_b: str,
) -> Optional[float]:
    """在旧快照的 main_line、alt_lines 或 grouping 中查找与 target_line 相同的盘口 MAX 去水概率。"""
    if not target_line or not isinstance(mkt, dict):
        return None
    if not _lines_differ(mkt.get("main_line"), target_line):
        p = _max_two_way_prob_from_bookmakers(mkt.get("bookmakers") or {}, side_a, side_b)
        if p is not None:
            return p

    for alt_line, alt_bks in (mkt.get("alt_lines") or {}).items():
        if not _lines_differ(alt_line, target_line):
            p = _max_two_way_prob_from_bookmakers(alt_bks or {}, side_a, side_b)
            if p is not None:
                return p

    for g in mkt.get("grouping") or []:
        if not isinstance(g, dict):
            continue
        if not _lines_differ(g.get("line"), target_line):
            bq = g.get("best_quotes") or {}
            # grouping best_quotes 通常按 OutcomeShortName 存储（'1'/'2' 或 'O'/'U'）
            qa = parse_float(bq.get(side_a) or bq.get("1" if side_a == "home" else "O"))
            qb = parse_float(bq.get(side_b) or bq.get("2" if side_b == "away" else "U"))
            if qa and qb and qa > 1.0 and qb > 1.0:
                fp = remove_margin_power((qa, qb))
                if fp and len(fp) == 2:
                    return fp[0]
    return None


def screen_football_candidates(
    prev_snapshot: Optional[Dict[str, Any]],
    now_cst: datetime,
    lookahead_days: int = DEFAULT_LOOKAHEAD_DAYS,
    prescreen_delta: float = THRESHOLD_WATCH_PRESCREEN_DELTA,
    ou_fallback_hours: float = THRESHOLD_WATCH_OU_FALLBACK_HOURS,
) -> Tuple[List[Dict[str, Any]], int]:
    """阶段 1 极速初筛：并行拉取全联赛 1X2/AH/OU 列表，筛出疑似达到 1% 阈值或跨线/新开盘的候选比赛。"""
    prev_by_id: Dict[str, Dict[str, Any]] = {
        str(m["event_id"]): m
        for m in ((prev_snapshot or {}).get("matches") or [])
        if isinstance(m, dict) and m.get("event_id")
    }

    list_1x2: Dict[str, Dict[str, Any]] = {}
    list_ah: Dict[str, Dict[str, Any]] = {}
    list_ou: Dict[str, Dict[str, Any]] = {}

    tasks: List[Tuple[Dict[str, Any], int]] = [
        (lg, mt) for lg in ODDSSAFARI_LEAGUES for mt in (101, 110, 103)
    ]
    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as ex:
        fmap = {
            ex.submit(_fetch_league_market_list, lg, mt, now_cst, lookahead_days): mt
            for lg, mt in tasks
        }
        for fut in concurrent.futures.as_completed(fmap):
            mt = fmap[fut]
            try:
                res = fut.result()
            except Exception:
                continue
            if mt == 101:
                list_1x2.update(res)
            elif mt == 110:
                list_ah.update(res)
            elif mt == 103:
                list_ou.update(res)

    candidates: List[Dict[str, Any]] = []
    for eid, ev in sorted(list_1x2.items(), key=lambda kv: (kv[1]["kickoff_cst"], kv[0])):
        prev = prev_by_id.get(eid)
        reasons: List[str] = []

        if prev is None:
            reasons.append("新开盘")
        else:
            prev_mkts = prev.get("markets") or {}
            # 1. 胜平负 1X2 同口径 MAX 去水比对
            b1 = ev.get("bets") or {}
            if all(k in b1 for k in ("1", "X", "2")):
                curr_p1 = remove_margin_power((b1["1"], b1["X"], b1["2"]))
                prev_p1 = _max_1x2_probs_from_bookmakers((prev_mkts.get("1x2") or {}).get("bookmakers") or {})
                if curr_p1 and prev_p1:
                    d_max = max(abs(curr_p1[i] - prev_p1[i]) for i in range(3))
                    if d_max >= prescreen_delta:
                        reasons.append(f"初筛1X2位移{d_max*100:.1f}%")

            # 2. 亚盘 AH 主盘跨线或同线 MAX 去水比对
            ev_ah = list_ah.get(eid)
            if ev_ah:
                prev_ah = prev_mkts.get("ah") or {}
                curr_line = ev_ah.get("param_name") or ""
                prev_line = str(prev_ah.get("main_line") or "").strip()
                if curr_line and prev_line and _lines_differ(curr_line, prev_line):
                    reasons.append(f"初筛亚盘跨线{prev_line}→{curr_line}")
                elif curr_line:
                    bah = ev_ah.get("bets") or {}
                    qa = bah.get("1") or bah.get("H")
                    qb = bah.get("2") or bah.get("A")
                    if qa and qb:
                        curr_pah = remove_margin_power((qa, qb))
                        prev_pah = _find_prev_line_max_prob(prev_ah, curr_line, "home", "away")
                        if curr_pah and prev_pah is not None and abs(curr_pah[0] - prev_pah) >= prescreen_delta:
                            reasons.append(f"初筛亚盘位移{abs(curr_pah[0]-prev_pah)*100:.1f}%")

            # 3. 大小球 OU 同线 MAX 去水比对（列表给非主线且 6h 内开赛自动兜底复核）
            ev_ou = list_ou.get(eid)
            if ev_ou:
                prev_ou = prev_mkts.get("ou") or {}
                curr_ou_line = ev_ou.get("param_name") or ""
                bou = ev_ou.get("bets") or {}
                qo = bou.get("O") or bou.get("OVER")
                qu = bou.get("U") or bou.get("UNDER")
                prev_pou = _find_prev_line_max_prob(prev_ou, curr_ou_line, "over", "under")
                if qo and qu and prev_pou is not None:
                    curr_pou = remove_margin_power((qo, qu))
                    if curr_pou and abs(curr_pou[0] - prev_pou) >= prescreen_delta:
                        reasons.append(f"初筛大小球位移{abs(curr_pou[0]-prev_pou)*100:.1f}%")
                elif curr_ou_line and prev_pou is None:
                    # 列表仅给了默认 1.5 球且旧快照无该线时，临场 6 小时内自动纳入复核防止漏掉大小球异动
                    hours_to_ko = (ev["kickoff_dt"] - now_cst).total_seconds() / 3600.0
                    if 0 <= hours_to_ko <= ou_fallback_hours:
                        reasons.append("临场6h内大小球复核")

        if reasons:
            cand = {k: v for k, v in ev.items() if k not in ("kickoff_dt", "param_name", "bets")}
            cand["_prescreen_reasons"] = reasons
            candidates.append(cand)

    return candidates, len(list_1x2)


def evaluate_football_match_diff(
    curr_match: Dict[str, Any],
    prev_match: Optional[Dict[str, Any]],
    prob_threshold: float = THRESHOLD_WATCH_PROB_DELTA,
) -> Dict[str, Any]:
    """阶段 2 精准复核：基于全公司多均值去水共识概率与均衡主盘线裁定是否达到 >= 1.0% 落盘阈值。"""
    if prev_match is None:
        return {"triggered": True, "reasons": ["新开盘首次记录"], "max_prob_delta": 1.0}

    reasons: List[str] = []
    max_delta = 0.0

    cm = curr_match.get("markets") or {}
    pm = prev_match.get("markets") or {}

    # 1. 胜平负 1X2 多公司去水共识概率对比
    c1 = cm.get("1x2") or {}
    p1 = pm.get("1x2") or {}
    if c1.get("status") == "ok" and p1.get("status") == "ok":
        cc1 = c1.get("consensus") or summarize_1x2_consensus(c1.get("bookmakers") or {})
        pc1 = p1.get("consensus") or summarize_1x2_consensus(p1.get("bookmakers") or {})
        if cc1 and pc1:
            for key, cn in (("fair_1", "1X2主胜"), ("fair_x", "1X2平局"), ("fair_2", "1X2客胜")):
                cv, pv = cc1.get(key), pc1.get(key)
                if cv is not None and pv is not None:
                    delta = cv - pv
                    max_delta = max(max_delta, abs(delta))
                    if abs(delta) >= prob_threshold:
                        reasons.append(f"{cn}{delta*100:+.1f}%")

    # 2. 亚洲让球 AH 主盘跨线或同线去水共识对比
    cah = cm.get("ah") or {}
    pah = pm.get("ah") or {}
    if cah.get("status") == "ok" and pah.get("status") == "ok":
        cl, pl = str(cah.get("main_line") or "").strip(), str(pah.get("main_line") or "").strip()
        if cl and pl and _lines_differ(cl, pl):
            reasons.append(f"亚盘跨线 {pl}→{cl}")
        elif cl and pl:
            cc_ah = cah.get("consensus") or summarize_two_way_consensus(cah.get("bookmakers") or {}, "home", "away")
            pc_ah = pah.get("consensus") or summarize_two_way_consensus(pah.get("bookmakers") or {}, "home", "away")
            if cc_ah.get("fair_home") is not None and pc_ah.get("fair_home") is not None:
                delta = cc_ah["fair_home"] - pc_ah["fair_home"]
                max_delta = max(max_delta, abs(delta))
                if abs(delta) >= prob_threshold:
                    reasons.append(f"亚盘({cl})主水概率{delta*100:+.1f}%")

    # 3. 大小球 OU 主盘跨线或同线去水共识对比
    cou = cm.get("ou") or {}
    pou = pm.get("ou") or {}
    if cou.get("status") == "ok" and pou.get("status") == "ok":
        cl, pl = str(cou.get("main_line") or "").strip(), str(pou.get("main_line") or "").strip()
        if cl and pl and _lines_differ(cl, pl):
            reasons.append(f"大小球跨线 {pl}→{cl}")
        elif cl and pl:
            cc_ou = cou.get("consensus") or summarize_two_way_consensus(cou.get("bookmakers") or {}, "over", "under")
            pc_ou = pou.get("consensus") or summarize_two_way_consensus(pou.get("bookmakers") or {}, "over", "under")
            if cc_ou.get("fair_over") is not None and pc_ou.get("fair_over") is not None:
                delta = cc_ou["fair_over"] - pc_ou["fair_over"]
                max_delta = max(max_delta, abs(delta))
                if abs(delta) >= prob_threshold:
                    reasons.append(f"大小球({cl})大球概率{delta*100:+.1f}%")

    return {
        "triggered": bool(reasons),
        "reasons": reasons,
        "max_prob_delta": round(max_delta, 4),
    }


def _injury_signature(inj_list: Optional[List[Dict[str, Any]]]) -> Dict[str, str]:
    """将单支 NBA 球队伤病名单归一化为 {球员名: 状态}，便于精准比对新增/状态改变/复出。"""
    sig: Dict[str, str] = {}
    for item in inj_list or []:
        if not isinstance(item, dict):
            continue
        player = str(item.get("player") or "").strip()
        status = str(item.get("status") or "").strip()
        if player:
            sig[player] = status
    return sig


def evaluate_nba_snapshot_diff(
    curr_snapshot: Dict[str, Any],
    prev_snapshot: Optional[Dict[str, Any]],
    curr_injuries: Optional[Dict[str, List[Dict[str, Any]]]] = None,
    prev_injuries: Optional[Dict[str, List[Dict[str, Any]]]] = None,
    prob_threshold: float = THRESHOLD_WATCH_PROB_DELTA,
    line_delta_threshold: float = THRESHOLD_WATCH_NBA_LINE_DELTA,
) -> Dict[str, Any]:
    """精准比对 NBA 新旧盘口（>= 1.0% / 盘线 >= 0.5 分 / 新开盘）及当日参赛球队官方伤病状态变更。"""
    curr_matches = curr_snapshot.get("matches") or []
    if not curr_matches:
        return {"triggered": False, "triggered_matches": [], "injury_changes": []}

    if not prev_snapshot or not prev_snapshot.get("matches"):
        return {
            "triggered": True,
            "triggered_matches": [
                {
                    "event_id": str(m.get("event_id") or ""),
                    "match": f"{translate_team_name(m['home_team'], 'nba')} vs {translate_team_name(m['away_team'], 'nba')}",
                    "reasons": ["首次初始化NBA快照"],
                }
                for m in curr_matches[:5]
            ],
            "injury_changes": [],
        }

    prev_by_id = {
        str(m["event_id"]): m
        for m in prev_snapshot.get("matches") or []
        if isinstance(m, dict) and m.get("event_id")
    }

    triggered_matches: List[Dict[str, Any]] = []
    active_teams_canon: Set[str] = set()

    for m in curr_matches:
        eid = str(m.get("event_id") or "")
        h_zh = translate_team_name(m.get("home_team", ""), "nba")
        a_zh = translate_team_name(m.get("away_team", ""), "nba")
        if m.get("home_canon"):
            active_teams_canon.add(str(m["home_canon"]))
        if m.get("away_canon"):
            active_teams_canon.add(str(m["away_canon"]))

        prev = prev_by_id.get(eid)
        reasons: List[str] = []
        if prev is None:
            reasons.append("新开盘")
        else:
            cm = m.get("markets") or {}
            pm = prev.get("markets") or {}

            # 1. 独赢 ML 去水概率对比
            cml, pml = cm.get("ml") or {}, pm.get("ml") or {}
            if cml.get("status") == "ok" and pml.get("status") == "ok":
                cc = cml.get("consensus") or summarize_two_way_consensus(cml.get("bookmakers") or {}, "home", "away")
                pc = pml.get("consensus") or summarize_two_way_consensus(pml.get("bookmakers") or {}, "home", "away")
                if cc.get("fair_home") is not None and pc.get("fair_home") is not None:
                    d = cc["fair_home"] - pc["fair_home"]
                    if abs(d) >= prob_threshold:
                        reasons.append(f"独赢主胜{d*100:+.1f}%")

            # 2. 让分 Spread 盘线或同线概率对比
            csp, psp = cm.get("spread") or {}, pm.get("spread") or {}
            if csp.get("status") == "ok" and psp.get("status") == "ok":
                cl, pl = parse_line_numeric(csp.get("main_line")), parse_line_numeric(psp.get("main_line"))
                if cl is not None and pl is not None and abs(cl - pl) >= line_delta_threshold - 1e-6:
                    reasons.append(f"让分线 {pl:+.1f}→{cl:+.1f}")
                elif cl is not None and pl is not None and abs(cl - pl) < 1e-6:
                    cc = csp.get("consensus") or summarize_two_way_consensus(csp.get("bookmakers") or {}, "home", "away")
                    pc = psp.get("consensus") or summarize_two_way_consensus(psp.get("bookmakers") or {}, "home", "away")
                    if cc.get("fair_home") is not None and pc.get("fair_home") is not None:
                        d = cc["fair_home"] - pc["fair_home"]
                        if abs(d) >= prob_threshold:
                            reasons.append(f"让分({cl:+.1f})主概率{d*100:+.1f}%")

            # 3. 总分 Total 盘线或同线概率对比
            cou, pou = cm.get("total") or {}, pm.get("total") or {}
            if cou.get("status") == "ok" and pou.get("status") == "ok":
                cl, pl = parse_line_numeric(cou.get("main_line")), parse_line_numeric(pou.get("main_line"))
                if cl is not None and pl is not None and abs(cl - pl) >= line_delta_threshold - 1e-6:
                    reasons.append(f"总分线 {pl:.1f}→{cl:.1f}")
                elif cl is not None and pl is not None and abs(cl - pl) < 1e-6:
                    cc = cou.get("consensus") or summarize_two_way_consensus(cou.get("bookmakers") or {}, "over", "under")
                    pc = pou.get("consensus") or summarize_two_way_consensus(pou.get("bookmakers") or {}, "over", "under")
                    if cc.get("fair_over") is not None and pc.get("fair_over") is not None:
                        d = cc["fair_over"] - pc["fair_over"]
                        if abs(d) >= prob_threshold:
                            reasons.append(f"总分({cl:.1f})大分概率{d*100:+.1f}%")

        if reasons:
            triggered_matches.append({"event_id": eid, "match": f"{h_zh} vs {a_zh}", "reasons": reasons})

    # 4. 检查当日参赛球队官方伤病状态变更（仅当新旧均非空时对比，防止上游超时导致“全员移出”误报）
    injury_changes: List[str] = []
    if curr_injuries and prev_injuries:
        check_teams = sorted(active_teams_canon) if active_teams_canon else sorted(set(curr_injuries) | set(prev_injuries))
        for team_key in check_teams:
            csig = _injury_signature(curr_injuries.get(team_key))
            psig = _injury_signature(prev_injuries.get(team_key))
            if csig == psig:
                continue
            t_zh = translate_team_name(team_key, "nba")
            for player, st in sorted(csig.items()):
                if player not in psig:
                    injury_changes.append(f"{t_zh} 新增伤病:{player}({st})")
                elif psig[player] != st:
                    injury_changes.append(f"{t_zh} 伤病变更:{player} {psig[player]}→{st}")
            for player, old_st in sorted(psig.items()):
                if player not in csig:
                    injury_changes.append(f"{t_zh} 移出伤病:{player}(原{old_st})")

    return {
        "triggered": bool(triggered_matches or injury_changes),
        "triggered_matches": triggered_matches,
        "injury_changes": injury_changes[:12],
    }


def append_experiment_log(
    now_cst: datetime,
    action: str,
    football_scanned: int,
    football_prescreened: int,
    football_triggers: List[Dict[str, Any]],
    nba_diff: Optional[Dict[str, Any]],
    log_path: Path = Path(THRESHOLD_EXPERIMENT_LOG_PATH),
) -> None:
    """仅在非整点触发落盘时记录一行实验日志，用于后续评估 >= 1% 阈值的命中密度与价值。"""
    log_path.parent.mkdir(parents=True, exist_ok=True)
    record = {
        "ts_cst": now_cst.strftime("%Y-%m-%d %H:%M:%S"),
        "action": action,
        "threshold_pct": round(THRESHOLD_WATCH_PROB_DELTA * 100, 2),
        "football_scanned": football_scanned,
        "football_prescreened": football_prescreened,
        "football_triggered_count": len(football_triggers),
        "football_triggers": football_triggers[:20],
        "nba_triggered": bool((nba_diff or {}).get("triggered")),
        "nba_triggers": (nba_diff or {}).get("triggered_matches", [])[:15],
        "nba_injury_changes": (nba_diff or {}).get("injury_changes", [])[:10],
    }
    with log_path.open("a", encoding="utf-8") as f:
        f.write(json.dumps(record, ensure_ascii=False) + "\n")
