"""足球实采多公司盘口、全维基本面与双标尺交叉校验整理稿（Markdown Brief）自动生成引擎。

严格遵循机构级盘口监测纪律与客观性边界：
1. 只记同源、同公司、同盘口线的赔率升降；重叠可比公司才计入趋势统计；
2. 亚盘/大小球主线跨线变动单列于“3.1 盘口线变化”；同时借助相邻副盘（alt_lines）无缝追踪原盘线水位；
3. 融合去水真实隐含概率、Smarkets 双边挂单深度（自动标记薄单噪音）与双方进球（BTTS）；
4. 融合免注册基本面（ESPN 积分排名、休息天数疲劳差、正式 11 人首发与替补异常 + 五大联赛原生 xG）；
5. 并列呈现【攻防 xG 泊松基准概率】与【多公司去水共识概率】，显著分歧（>=8%）自动高亮提示核查信息差；
6. 挂载 SQLite 历史同形态完场真实胜率（默认剔除早红牌干扰局），严守“不做主观投注推荐”铁律。
"""

from __future__ import annotations

import argparse
import csv
import json
import os
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from config import (
    CORE_LEAGUE_NAMES,
    DATA_DIR,
    DOCS_DIR,
    FUNDAMENTALS_CACHE_DIR,
    REPORTS_DIR,
    SNAPSHOT_DIR,
    SQLITE_DB_PATH,
)
from fetch_fundamentals import (
    canonical_team_name,
    estimate_match_expected_goals,
    teams_match,
)
from fetch_oddssafari import BENCHMARK_BOOKMAKERS, pick_benchmark_bookmaker
from odds_math import (
    evaluate_sharp_defense_radar,
    evaluate_steam_move_radar,
    summarize_1x2_consensus,
)
from storage_db import (
    classify_move_trend,
    get_archive_overview_stats,
    query_similar_pattern_stats,
)
from team_names_zh import translate_team_name

CN_TZ = timezone(timedelta(hours=8))

# 量化变盘触发阈值
ABS_THRESHOLD = 0.10
REL_THRESHOLD = 0.05
LONG_ODDS_CUTOFF = 5.00

SCORE_COL_LABEL = {
    "score_0_0": "0-0",
    "score_1_0": "1-0",
    "score_2_0": "2-0",
    "score_2_1": "2-1",
    "score_3_0": "3-0",
    "score_3_1": "3-1",
    "score_3_2": "3-2",
    "score_1_1": "1-1",
    "score_2_2": "2-2",
    "score_3_3": "3-3",
    "score_0_1": "0-1",
    "score_0_2": "0-2",
    "score_1_2": "1-2",
    "score_0_3": "0-3",
    "score_1_3": "1-3",
    "score_2_3": "2-3",
    "score_other_home": "胜其它",
    "score_other_draw": "平其它",
    "score_other_away": "负其它",
}


def is_significant_move(old_val: float, new_val: float) -> Tuple[bool, str, bool]:
    """判定两次同线同公司报价是否达到显著变盘阈值。"""
    diff = new_val - old_val
    if abs(diff) < 1e-9:
        return False, "flat", (max(old_val, new_val) >= LONG_ODDS_CUTOFF)

    abs_change = abs(diff)
    rel_change = abs_change / old_val if old_val > 0 else 0.0
    triggered = (abs_change >= ABS_THRESHOLD - 1e-9) or (rel_change >= REL_THRESHOLD - 1e-9)
    direction = "up" if diff > 0 else "down"
    is_long = max(old_val, new_val) >= LONG_ODDS_CUTOFF
    return triggered, direction, is_long


def normalize_team_key(name: str) -> str:
    """规范化球队名用于跨数据源匹配。"""
    return canonical_team_name(name)


def load_recent_snapshots(snapshot_dir: Path, max_windows: int = 12) -> List[Dict[str, Any]]:
    """按时间升序读取最近 N 个 OddsSafari 窗口快照。"""
    if not snapshot_dir.exists():
        return []
    files = sorted(snapshot_dir.glob("oddssafari_*.json"))
    selected = files[-max_windows:]
    snapshots: List[Dict[str, Any]] = []
    for path in selected:
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(data, dict) and data.get("matches"):
                data["_filename"] = path.name
                snapshots.append(data)
        except (OSError, json.JSONDecodeError):
            continue
    return snapshots


def select_key_windows(snapshots: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """若快照数超过 4 个，精选最具代表性的 4 个观察窗（基线、中段、前窗、最新窗）。"""
    n = len(snapshots)
    if n <= 4:
        return snapshots
    indices = sorted(set([0, n // 2, n - 2, n - 1]))
    return [snapshots[i] for i in indices]


def load_latest_correct_scores(data_dir: Path) -> Dict[str, Dict[str, Any]]:
    """加载最新 Smarkets 波胆快照，按规范化队名索引。"""
    path = data_dir / "latest_correct_score.csv"
    if not path.exists():
        return {}
    result: Dict[str, Dict[str, Any]] = {}
    with path.open("r", encoding="utf-8-sig", newline="") as f:
        for row in csv.DictReader(f):
            mname = row.get("match_name") or ""
            if " vs " in mname:
                h, a = mname.split(" vs ", 1)
                key = f"{normalize_team_key(h)}||{normalize_team_key(a)}"
                result[key] = row
    return result


def load_latest_smarkets_depth(data_dir: Path) -> Dict[str, Dict[str, Any]]:
    """加载 Smarkets 挂单流动性深度与 BTTS 详情 JSON。"""
    path = data_dir / "latest_smarkets_depth.json"
    if not path.exists():
        return {}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        return raw.get("events") or {} if isinstance(raw, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def load_cached_fundamentals(fund_dir: Path) -> Dict[str, Any]:
    """从本地缓存目录读取 xG 画像、ESPN 积分榜与单场上下文（不触发网络请求）。"""
    bundle: Dict[str, Any] = {"xg_profiles": {}, "standings": {}, "espn_contexts": {}}
    if not fund_dir.exists():
        return bundle
    for key, fname in (
        ("xg_profiles", "xg_profiles_2627.json"),
        ("standings", "espn_standings.json"),
        ("espn_contexts", "espn_match_contexts.json"),
    ):
        p = fund_dir / fname
        if p.exists():
            try:
                bundle[key] = json.loads(p.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                pass
    return bundle


def match_correct_score(
    home_team: str,
    away_team: str,
    cs_index: Dict[str, Dict[str, Any]],
) -> Optional[Dict[str, Any]]:
    """把 OddsSafari 比赛与 Smarkets 波胆记录匹配（支持异名与词根对齐）。"""
    kh = normalize_team_key(home_team)
    ka = normalize_team_key(away_team)
    exact = cs_index.get(f"{kh}||{ka}")
    if exact:
        return exact

    for key, row in cs_index.items():
        if "||" not in key:
            continue
        ch, ca = key.split("||", 1)
        if teams_match(kh, ch) and teams_match(ka, ca):
            return row
    return None


def match_espn_context(
    match_obj: Dict[str, Any],
    espn_contexts: Dict[str, Dict[str, Any]],
) -> Optional[Dict[str, Any]]:
    """将 OddsSafari 赛程与 ESPN 单场上下文（首发/休息天数）精准关联。"""
    lg_name = match_obj.get("league_name") or ""
    ko_date = str(match_obj.get("kickoff_cst") or "")[:10]
    home_t = str(match_obj.get("home_team") or "")
    away_t = str(match_obj.get("away_team") or "")

    for ctx in espn_contexts.values():
        if ctx.get("league_name") != lg_name:
            continue
        ctx_date = str(ctx.get("kickoff_cst") or "")[:10]
        if ko_date and ctx_date:
            try:
                d_diff = abs(
                    (datetime.strptime(ko_date, "%Y-%m-%d") - datetime.strptime(ctx_date, "%Y-%m-%d")).days
                )
                if d_diff > 1:
                    continue
            except ValueError:
                pass
        th = ((ctx.get("teams") or {}).get("home") or {}).get("team_name") or ""
        ta = ((ctx.get("teams") or {}).get("away") or {}).get("team_name") or ""
        if teams_match(home_t, th) and teams_match(away_t, ta):
            return ctx
    return None


def lookup_team_standing(
    team_name: str,
    league_name: str,
    standings_by_league: Dict[str, Dict[str, Dict[str, Any]]],
) -> Optional[Dict[str, Any]]:
    """查询球队在所属联赛中的积分排名记录。"""
    lg_map = standings_by_league.get(league_name) or {}
    ck = canonical_team_name(team_name)
    if ck in lg_map:
        return lg_map[ck]
    for _, st in lg_map.items():
        if teams_match(team_name, st.get("display_name", "")):
            return st
    return None


def format_top_correct_scores(
    cs_row: Dict[str, Any],
    top_n: int = 5,
    depth_entry: Optional[Dict[str, Any]] = None,
) -> str:
    """提取概率最高的前 N 个热门波胆项，若存在挂单深度则附带买一可成交本金说明。"""
    items: List[Tuple[float, str, str]] = []
    score_depths = (depth_entry or {}).get("scores") or {}
    for col, label in SCORE_COL_LABEL.items():
        raw = cs_row.get(col)
        if raw != "" and raw is not None:
            try:
                items.append((float(raw), label, col))
            except ValueError:
                continue
    items.sort(key=lambda x: x[0])
    if not items:
        return ""

    parts: List[str] = []
    for odds, label, col in items[:top_n]:
        sd = score_depths.get(col) or {}
        stake = sd.get("back_stake_gbp")
        if stake is not None and stake > 0:
            parts.append(f"{label} @ {odds:.2f} (£{stake:.0f})")
        else:
            parts.append(f"{label} @ {odds:.2f}")
    return "、".join(parts)


def format_odds_num(val: Optional[float]) -> str:
    """统一格式化赔率数值，保留 2~3 位有效小数。"""
    if val is None:
        return "—"
    text = f"{val:.3f}".rstrip("0")
    if text.endswith("."):
        return f"{val:.2f}"
    parts = text.split(".")
    if len(parts) == 2 and len(parts[1]) == 1:
        return f"{val:.2f}"
    return text


def _extract_same_line_series_via_alt(
    per_win: List[Optional[Dict[str, Any]]],
    windows: List[Dict[str, Any]],
    market_key: str,
    target_line: str,
    bookmaker: str,
) -> List[Tuple[str, Dict[str, float]]]:
    """跨窗口检索同一条盘口线（无论当时是主盘还是相邻副盘 alt_lines）的同公司连续报价序列。"""
    series: List[Tuple[str, Dict[str, float]]] = []
    for idx, m in enumerate(per_win):
        if not m:
            continue
        mkt = m["markets"].get(market_key) or {}
        q: Optional[Dict[str, float]] = None
        if mkt.get("main_line") == target_line:
            q = (mkt.get("bookmakers") or {}).get(bookmaker)
        if q is None:
            q = ((mkt.get("alt_lines") or {}).get(target_line) or {}).get(bookmaker)
        if q:
            series.append((windows[idx]["window_tag"], q))
    return series


def analyze_match_movement(
    event_id: str,
    windows: List[Dict[str, Any]],
) -> Dict[str, Any]:
    """针对单场比赛跨多个窗口计算同线路径、跨线变化（含相邻副盘同线追踪）与去水共识演化。"""
    per_win: List[Optional[Dict[str, Any]]] = []
    for snap in windows:
        found = next((m for m in snap["matches"] if m["event_id"] == event_id), None)
        per_win.append(found)

    latest = per_win[-1]
    assert latest is not None

    # 1. 检测亚洲让球（AH）与大小球（OU）跨线变化，并尝试通过 alt_lines 恢复新主线的连续水位路径
    line_changes: List[Dict[str, Any]] = []
    for mkey, mlabel, side_key, side_cn in (
        ("ah", "亚洲让球", "home", "主水"),
        ("ou", "全场大小球", "over", "大球水"),
    ):
        valid_pairs = [
            (idx, m["markets"][mkey])
            for idx, m in enumerate(per_win)
            if m and m["markets"][mkey]["status"] == "ok"
        ]
        if len(valid_pairs) >= 2:
            first_idx, first_mkt = valid_pairs[0]
            last_idx, last_mkt = valid_pairs[-1]
            if first_mkt["main_line"] != last_mkt["main_line"]:
                overlap_bks = sorted(
                    set(first_mkt["bookmakers"].keys()) & set(last_mkt["bookmakers"].keys())
                )
                # 利用相邻副盘追踪新主盘线的连续同线水位（若有采集 alt_lines）
                bench_bk = pick_benchmark_bookmaker(last_mkt["bookmakers"])
                same_new_line_trace = ""
                if bench_bk:
                    new_series = _extract_same_line_series_via_alt(
                        per_win, windows, mkey, last_mkt["main_line"], bench_bk
                    )
                    if len(new_series) >= 2:
                        same_new_line_trace = (
                            f"{bench_bk} 同在 `{last_mkt['main_line']}` 线{side_cn}轨迹："
                            + "→".join(format_odds_num(q[side_key]) for _, q in new_series)
                        )
                line_changes.append(
                    {
                        "market": mkey,
                        "label": mlabel,
                        "from_line": first_mkt["main_line"],
                        "to_line": last_mkt["main_line"],
                        "from_tag": windows[first_idx]["window_tag"],
                        "to_tag": windows[last_idx]["window_tag"],
                        "overlap_bookmakers": overlap_bks,
                        "same_line_alt_trace": same_new_line_trace,
                    }
                )

    # 2. 胜平负（1X2）重叠可比公司路径与达阈值统计
    m1_valid = [
        (idx, m["markets"]["1x2"]["bookmakers"])
        for idx, m in enumerate(per_win)
        if m and m["markets"]["1x2"]["status"] == "ok"
    ]
    overlap_1x2_bks: List[str] = []
    if len(m1_valid) >= 2:
        common = set(m1_valid[0][1].keys()) & set(m1_valid[-1][1].keys())
        overlap_1x2_bks = sorted(common)

    moves_1x2 = {
        "1": {"up": [], "down": [], "long_only": True},
        "X": {"up": [], "down": [], "long_only": True},
        "2": {"up": [], "down": [], "long_only": True},
    }
    paths_1x2: List[str] = []
    benchmark_timeline: List[Dict[str, Any]] = []

    bench_1x2_bk = pick_benchmark_bookmaker(latest["markets"]["1x2"].get("bookmakers") or {})
    for idx, m in enumerate(per_win):
        if not m or m["markets"]["1x2"]["status"] != "ok":
            continue
        bmap = m["markets"]["1x2"]["bookmakers"]
        q = bmap.get(bench_1x2_bk)
        cons_w = m["markets"]["1x2"].get("consensus") or summarize_1x2_consensus(bmap)
        if q:
            benchmark_timeline.append(
                {
                    "window_tag": windows[idx]["window_tag"],
                    "1": q["1"],
                    "X": q["X"],
                    "2": q["2"],
                    "fair_1": cons_w.get("fair_1"),
                    "fair_x": cons_w.get("fair_x"),
                    "fair_2": cons_w.get("fair_2"),
                }
            )

    if len(m1_valid) >= 2 and overlap_1x2_bks:
        ordered_bks = [b for b in BENCHMARK_BOOKMAKERS if b in overlap_1x2_bks] + [
            b for b in overlap_1x2_bks if b not in BENCHMARK_BOOKMAKERS
        ]
        for bk in ordered_bks:
            series = [(windows[idx]["window_tag"], bmap[bk]) for idx, bmap in m1_valid if bk in bmap]
            if len(series) < 2:
                continue

            first_q = series[0][1]
            last_q = series[-1][1]
            prev_q = series[-2][1]

            bk_notes: List[str] = []
            for side, side_cn in (("1", "主"), ("X", "平"), ("2", "客")):
                trig_net, dir_net, long_net = is_significant_move(first_q[side], last_q[side])
                trig_step, dir_step, long_step = is_significant_move(prev_q[side], last_q[side])
                if trig_net or trig_step:
                    use_dir = dir_step if trig_step else dir_net
                    use_long = long_step if trig_step else long_net
                    moves_1x2[side][use_dir].append(bk)
                    if not use_long:
                        moves_1x2[side]["long_only"] = False
                    arrow_path = "→".join(format_odds_num(q[side]) for _, q in series)
                    bk_notes.append(f"{side_cn} {arrow_path}")

            if bk_notes:
                paths_1x2.append(f"{bk} " + "、".join(bk_notes))

    # 3. 大小球同线达阈值统计
    ou_same_line_moves = {"over": {"up": [], "down": []}, "under": {"up": [], "down": []}}
    ou_paths: List[str] = []
    ou_crossed = any(lc["market"] == "ou" for lc in line_changes)
    if not ou_crossed:
        mou_valid = [
            (idx, m["markets"]["ou"]["bookmakers"])
            for idx, m in enumerate(per_win)
            if m and m["markets"]["ou"]["status"] == "ok"
        ]
        if len(mou_valid) >= 2:
            overlap_ou = sorted(set(mou_valid[0][1].keys()) & set(mou_valid[-1][1].keys()))
            ordered_ou = [b for b in BENCHMARK_BOOKMAKERS if b in overlap_ou] + [
                b for b in overlap_ou if b not in BENCHMARK_BOOKMAKERS
            ]
            for bk in ordered_ou:
                series = [(windows[idx]["window_tag"], bmap[bk]) for idx, bmap in mou_valid if bk in bmap]
                if len(series) < 2:
                    continue
                f_q, p_q, l_q = series[0][1], series[-2][1], series[-1][1]
                notes = []
                for side, cn in (("over", "大"), ("under", "小")):
                    t1, d1, _ = is_significant_move(f_q[side], l_q[side])
                    t2, d2, _ = is_significant_move(p_q[side], l_q[side])
                    if t1 or t2:
                        ou_same_line_moves[side][d2 if t2 else d1].append(bk)
                        notes.append(f"{cn} " + "→".join(format_odds_num(q[side]) for _, q in series))
                if notes:
                    ou_paths.append(f"{bk} " + "、".join(notes))

    # 4. 计算基线与最新窗去水共识概率位移
    open_cons = (
        summarize_1x2_consensus(m1_valid[0][1])
        if m1_valid
        else {}
    )
    latest_cons = (
        latest["markets"]["1x2"].get("consensus")
        or summarize_1x2_consensus(latest["markets"]["1x2"].get("bookmakers") or {})
    )
    ah_delta = 0.0
    for lc in line_changes:
        if lc["market"] == "ah":
            try:
                ah_delta = round(float(lc["to_line"]) - float(lc["from_line"]), 2)
            except ValueError:
                ah_delta = 0.0
    move_trend = classify_move_trend(open_cons.get("fair_1"), latest_cons.get("fair_1"), ah_delta)

    return {
        "match": latest,
        "line_changes": line_changes,
        "overlap_1x2_count": len(overlap_1x2_bks),
        "moves_1x2": moves_1x2,
        "paths_1x2": paths_1x2,
        "ou_same_line_moves": ou_same_line_moves,
        "ou_paths": ou_paths,
        "open_consensus": open_cons,
        "latest_consensus": latest_cons,
        "move_trend": move_trend,
        "benchmark_bookmaker": bench_1x2_bk,
        "benchmark_timeline": benchmark_timeline,
    }


def enrich_single_analysis(
    analysis: Dict[str, Any],
    cs_index: Dict[str, Dict[str, Any]],
    smarkets_depth: Dict[str, Dict[str, Any]],
    fundamentals_bundle: Dict[str, Any],
    db_path: Optional[Path] = None,
) -> Dict[str, Any]:
    """将盘口分析结果与基本面、xG 泊松模型、正式首发、Smarkets 深度及历史同形态胜率深度缝合。"""
    m = analysis["match"]
    lg_name = m["league_name"]
    home_t = m["home_team"]
    away_t = m["away_team"]
    is_core = lg_name in CORE_LEAGUE_NAMES or m.get("detail_tier") == "core"

    # 1. 匹配 Smarkets 波胆、流动性与 BTTS
    cs_row = match_correct_score(home_t, away_t, cs_index)
    sm_depth: Optional[Dict[str, Any]] = None
    if cs_row and cs_row.get("event_id"):
        sm_depth = smarkets_depth.get(str(cs_row["event_id"]))

    # 2. 匹配积分榜、ESPN 单场首发/休息天数与期望进球模型
    standings_all = fundamentals_bundle.get("standings") or {}
    xg_profiles = fundamentals_bundle.get("xg_profiles") or {}
    espn_contexts = fundamentals_bundle.get("espn_contexts") or {}

    home_st = lookup_team_standing(home_t, lg_name, standings_all)
    away_st = lookup_team_standing(away_t, lg_name, standings_all)
    espn_ctx = match_espn_context(m, espn_contexts)

    rest_h = (((espn_ctx or {}).get("form_and_rest") or {}).get("home") or {}).get("rest_days")
    rest_a = (((espn_ctx or {}).get("form_and_rest") or {}).get("away") or {}).get("rest_days")
    form_h = (((espn_ctx or {}).get("form_and_rest") or {}).get("home") or {}).get("form_str") or ""
    form_a = (((espn_ctx or {}).get("form_and_rest") or {}).get("away") or {}).get("form_str") or ""

    xg_est = estimate_match_expected_goals(
        home_team=home_t,
        away_team=away_t,
        league_name=lg_name,
        xg_profiles=xg_profiles,
        standings_by_league=standings_all,
        rest_home=rest_h,
        rest_away=rest_a,
    )
    steam_radar = evaluate_steam_move_radar(
        open_consensus=analysis["open_consensus"],
        latest_consensus=analysis["latest_consensus"],
        line_changes=analysis["line_changes"],
        moves_1x2=analysis["moves_1x2"],
    )
    sharp_radar = evaluate_sharp_defense_radar(
        bookmakers_1x2=m["markets"]["1x2"].get("bookmakers") or {},
        consensus=analysis["latest_consensus"],
    )

    # 3. 检索 SQLite 历史同形态真实胜率（仅核心赛事且有去水共识时查询）
    hist_pattern: Optional[Dict[str, Any]] = None
    if is_core and db_path and analysis["latest_consensus"].get("fair_1"):
        hist_pattern = query_similar_pattern_stats(
            close_fair_1=analysis["latest_consensus"]["fair_1"],
            move_trend=analysis["move_trend"],
            league_tier="core",
            db_path=db_path,
        )

    lineup_home = ((espn_ctx or {}).get("lineups") or {}).get("home") or {"confirmed": False}
    lineup_away = ((espn_ctx or {}).get("lineups") or {}).get("away") or {"confirmed": False}

    enriched = dict(analysis)
    enriched.update(
        {
            "is_core": is_core,
            "cs_row": cs_row,
            "smarkets_depth": sm_depth,
            "home_standing": home_st,
            "away_standing": away_st,
            "espn_context": espn_ctx,
            "rest_home": rest_h,
            "rest_away": rest_a,
            "rest_diff_days": round(rest_h - rest_a, 1) if (rest_h is not None and rest_a is not None) else None,
            "form_home": form_h,
            "form_away": form_a,
            "lineup_confirmed": bool(lineup_home.get("confirmed") and lineup_away.get("confirmed")),
            "lineup_home": lineup_home,
            "lineup_away": lineup_away,
            "home_xg_profile": (xg_est or {}).get("home_xg_profile"),
            "away_xg_profile": (xg_est or {}).get("away_xg_profile"),
            "steam_radar": steam_radar,
            "sharp_radar": sharp_radar,
            "historical_pattern": hist_pattern,
        }
    )
    return enriched


def _filter_active_matches(
    matches: List[Dict[str, Any]],
    reference_time_cst: Optional[datetime],
    grace_hours: float = 2.0,
) -> List[Dict[str, Any]]:
    """当提供当前参考时间时，自动剔除已开赛超过 grace_hours 小时（已完赛）的过期场次。"""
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


def render_markdown_brief(
    snapshots: List[Dict[str, Any]],
    cs_index: Dict[str, Dict[str, Any]],
    title_date: str,
    smarkets_depth: Optional[Dict[str, Dict[str, Any]]] = None,
    fundamentals_bundle: Optional[Dict[str, Any]] = None,
    db_path: Optional[Path] = None,
    reference_time_cst: Optional[datetime] = None,
) -> str:
    """根据多窗快照、波胆深度、基本面/首发、双标尺模型与 SQLite 回测库生成 Markdown 整理稿。"""
    if not snapshots:
        return f"# {title_date} 足球实采整理稿\n\n当前暂无 OddsSafari 快照数据。\n"

    windows = select_key_windows(snapshots)
    latest = windows[-1]
    baseline = windows[0]
    matches = _filter_active_matches(latest["matches"], reference_time_cst, grace_hours=2.0)
    total = len(matches)
    if total == 0:
        return (
            f"# {title_date} 主流足球 0 场全维实采整理稿（休赛空窗期）\n\n"
            f"截至北京时间 `{reference_time_cst.strftime('%Y-%m-%d %H:%M') if reference_time_cst else title_date}`，"
            "前序快照中的历史赛事均已完赛，未来采集窗口内暂无待开赛主流足球赛事（新盘挂出后将自动采集上线）。\n"
        )

    sm_depth_map = smarkets_depth or {}
    fund_bundle = fundamentals_bundle or {"xg_profiles": {}, "standings": {}, "espn_contexts": {}}

    raw_analyses = [analyze_match_movement(m["event_id"], windows) for m in matches]
    analyses = [
        enrich_single_analysis(a, cs_index, sm_depth_map, fund_bundle, db_path=db_path)
        for a in raw_analyses
    ]

    win_tags_str = " → ".join(
        f"**{w['window_tag']}**（{w['fetched_start_cst'][11:]}–{w['fetched_end_cst'][11:]}）"
        for w in windows
    )
    lineup_ready_cnt = sum(1 for a in analyses if a["lineup_confirmed"])
    steam_alerts = [a for a in analyses if a["steam_radar"].get("has_alert")]
    sharp_alerts = [a for a in analyses if a["sharp_radar"].get("has_alert")]
    db_stats = get_archive_overview_stats(db_path) if db_path else {"clean_finished": 0, "finished": 0}

    lines: List[str] = []
    lines.append(f"# {title_date} 主流足球 {total} 场全维实采与微观异动整理稿（供分析）")
    lines.append("")
    lines.append(
        f"这是一份供深度研判使用的自动实采整理稿，覆盖未来 72 小时内 **{total} 场** 主流足球赛事的多公司盘口（含核心赛相邻副盘与去水真实概率演化）、"
        "机构极值领防信号、Smarkets 波胆挂单深度与双方进球（BTTS）、免注册纯客观基本面（积分/休息天数/原生xG/正式首发）及历史同形态回测统计。**不是推荐单，也不含任何主观投注结论。**"
    )
    lines.append("")
    lines.append("**数据截止与底座状态（北京时间 Asia/Shanghai）：**")
    lines.append("")
    lines.append(f"- **对比窗口路径**（共 {len(windows)} 窗，源快照库共 {len(snapshots)} 窗）：{win_tags_str}")
    lines.append(f"- **主盘与副盘数据源**：OddsSafari（单场最多 15 家公司，幂次法去水；S 级核心赛同步追踪上下相邻副盘）；基线：`{baseline.get('_filename', '')}`；最新：`{latest.get('_filename', '')}`。")
    lines.append("- **交易所数据源**：Smarkets 公开交易所（19 项波胆双边报价、买一挂单可成交本金深度与 BTTS 双方进球）。")
    lines.append(
        f"- **基本面与正式首发覆盖**：已出正式 11 人首发 **`{lineup_ready_cnt}/{total}`**（ESPN 赛前 45m 自动提取）；"
        f"SQLite 历史回测库累计完场 **`{db_stats['finished']}`** 场（剔除红牌污染后纯净样本 **`{db_stats['clean_finished']}`** 场）。"
    )
    lines.append("")
    lines.append("**阅读约定：**")
    lines.append("")
    lines.append("- 只记同源、同公司、同盘口线的赔率升降；跨线单列，并附相邻副盘的同线连续水位轨迹。不推断资金流，不做冷热推荐。")
    lines.append("- 升降触发阈值：绝对变化 `≥ 0.10` 或相对变化 `≥ 5%`；长赔（`≥ 5.00`）触发时按折扣看待。Smarkets 薄单（前5波胆平均可成交 `< £25`）自动标注预警。")
    lines.append("- **微观异动雷达**：`🔥 强势变盘`（基线→最新去水概率净升 `≥ 3.0%` 或亚盘跨线或 `≥ 6` 家同向降赔）；`🎯 机构领防`（单家机构去水防范概率高出全市场均值 `≥ 2.2%`）。")
    lines.append("")
    lines.append("---")
    lines.append("")

    # 一、赛程一览
    lines.append(f"## 一、{total} 场赛程与去水共识总览")
    lines.append("")
    by_kickoff: Dict[str, List[Dict[str, Any]]] = {}
    for a in analyses:
        by_kickoff.setdefault(a["match"]["kickoff_cst"], []).append(a)

    lines.append("| 开球（北京时间） | 联赛 | 对阵 | 胜平负去水共识(1/X/2) | 亚盘主线 | 大小球主线 | 首发/雷达信号 |")
    lines.append("| --- | --- | --- | :---: | :---: | :---: | :---: |")
    for kickoff in sorted(by_kickoff.keys()):
        for a in by_kickoff[kickoff]:
            m = a["match"]
            cons = a["latest_consensus"]
            cons_str = (
                f"{cons['fair_1']*100:.0f}%/{cons['fair_x']*100:.0f}%/{cons['fair_2']*100:.0f}%"
                if cons
                else f"{m['markets']['1x2']['count']}家"
            )
            ah_l = m["markets"]["ah"]["main_line"] or "缺口"
            ou_l = m["markets"]["ou"]["main_line"] or "缺口"
            badges: List[str] = []
            if a["lineup_confirmed"]:
                badges.append("✅已出首发")
            if a["steam_radar"].get("has_alert"):
                ts = a["steam_radar"].get("top_shift", 0)
                badges.append(f"🔥变盘{ts*100:+.1f}%" if ts >= 0.03 else "🔥强势变盘")
            if a["sharp_radar"].get("has_alert"):
                badges.append(f"🎯领防+{a['sharp_radar']['max_lead']*100:.1f}%")
            badge_str = " ".join(badges) if badges else "—"
            h_zh = translate_team_name(m["home_team"], "football")
            a_zh = translate_team_name(m["away_team"], "football")
            lines.append(
                f"| {kickoff} | {m['league_name']} | {h_zh} vs {a_zh} | {cons_str} | {ah_l} | {ou_l} | {badge_str} |"
            )
    lines.append("")
    lines.append("---")
    lines.append("")

    # 二、覆盖与缺口审计
    cov = latest["coverage"]
    cs_matched_count = sum(1 for a in analyses if a["cs_row"] is not None)
    lines.append("## 二、覆盖与缺口")
    lines.append("")
    lines.append(f"- **胜平负（1-X-2）**：**{cov['1x2']}/{total}**（OddsSafari）。")
    lines.append(f"- **亚洲让球（AH 主线 + 核心副盘）**：**{cov['ah']}/{total}**（OddsSafari）。")
    lines.append(f"- **全场大小球（O/U 主线 + 核心副盘）**：**{cov['ou']}/{total}**（OddsSafari）。")
    lines.append(f"- **波胆与流动性深度（Correct Score + BTTS）**：**{cs_matched_count}/{total}**（Smarkets 匹配成功）。")

    gaps: List[str] = []
    for m in matches:
        missing = []
        for k, cn in (("1x2", "胜平负"), ("ah", "亚盘主线"), ("ou", "大小球主线")):
            if m["markets"][k]["status"] != "ok":
                missing.append(f"{cn}({m['markets'][k]['status']})")
        if missing:
            gaps.append(f"  - {m['league_name']} {m['home_team']} vs {m['away_team']}：缺失 {'、'.join(missing)}")
    if gaps:
        lines.append("- **缺口清单（不编造补全）**：")
        lines.extend(gaps)
    else:
        lines.append("- **缺口清单**：三类主盘全部覆盖齐全，无缺失。")
    lines.append("")
    lines.append("---")
    lines.append("")

    # 三、赔率变动与微观异动雷达摘要
    lines.append("## 三、赔率变动与微观异动雷达")
    lines.append("")
    if len(windows) < 2:
        lines.append(
            f"当前仅有首次基线窗 **{baseline['window_tag']}**（无前值），本稿暂不写升降变动；下一窗口完成后将自动输出完整多窗路径对比。"
        )
    else:
        lines.append(
            f"对照仅使用同源同公司同线；路径按 **{' → '.join(w['window_tag'] for w in windows)}** 书写，保留往返。"
        )
        lines.append("")
        lines.append("### 3.1 盘口线变化（跨线单列 + 相邻副盘同线追踪）")
        lines.append("")
        all_line_changes = [(a["match"], lc) for a in analyses for lc in a["line_changes"]]
        if not all_line_changes:
            lines.append("- 本批对比窗口内，所有已开盘场次的亚洲让球主线与全场大小球主线均**未发生跨线变动**。")
        else:
            for idx_lc, (m, lc) in enumerate(all_line_changes, 1):
                ov = "、".join(lc["overlap_bookmakers"]) if lc["overlap_bookmakers"] else "无重叠公司"
                alt_note = f"（{lc['same_line_alt_trace']}）" if lc.get("same_line_alt_trace") else "，不比较跨线水位"
                lines.append(
                    f"{idx_lc}. **{m['league_name']} · {m['home_team']} vs {m['away_team']}**："
                    f"{lc['label']}主线由 **{lc['from_line']}**（窗 {lc['from_tag']}）改为 **{lc['to_line']}**（窗 {lc['to_tag']}）。"
                    f"重叠跨线 {len(lc['overlap_bookmakers'])} 家（{ov}）{alt_note}。"
                )

        lines.append("")
        lines.append("### 3.2 较集中的同线变动（重叠可比公司 ≥ 3 家同向达阈值）")
        lines.append("")
        concentrated_items: List[str] = []
        for a in analyses:
            m = a["match"]
            ov_cnt = a["overlap_1x2_count"]
            highlights: List[str] = []
            for side, cn in (("1", "主胜"), ("X", "平局"), ("2", "客胜")):
                mv = a["moves_1x2"][side]
                if len(mv["up"]) >= 3:
                    tag = "（长赔已折扣）" if mv["long_only"] else ""
                    highlights.append(f"{cn} {len(mv['up'])}/{ov_cnt} 家升高{tag}")
                if len(mv["down"]) >= 3:
                    tag = "（长赔已折扣）" if mv["long_only"] else ""
                    highlights.append(f"{cn} {len(mv['down'])}/{ov_cnt} 家下降{tag}")
            for side, cn in (("over", "大球"), ("under", "小球")):
                mv_ou = a["ou_same_line_moves"][side]
                if len(mv_ou["up"]) >= 3:
                    highlights.append(f"大小球{cn} {len(mv_ou['up'])} 家升高")
                if len(mv_ou["down"]) >= 3:
                    highlights.append(f"大小球{cn} {len(mv_ou['down'])} 家下降")

            if highlights:
                sample_paths = (a["paths_1x2"][:3] + a["ou_paths"][:2])[:3]
                sample_str = f" 例：{'；'.join(sample_paths)}。" if sample_paths else ""
                concentrated_items.append(
                    f"- **{m['league_name']} · {m['home_team']} vs {m['away_team']}**："
                    + "，".join(highlights)
                    + "。"
                    + sample_str
                )

        if concentrated_items:
            lines.extend(concentrated_items)
        else:
            lines.append("- 本轮对比窗口内暂未出现 3 家及以上同向达阈值的集中变盘。")

    if steam_alerts or sharp_alerts:
        lines.append("")
        lines.append("### 3.3 🎯 机构极值领防与强势去水变盘雷达")
        lines.append("")
        for a in steam_alerts:
            m = a["match"]
            lines.append(
                f"- 🔥 **{m['league_name']} · {m['home_team']} vs {m['away_team']}**："
                + "；".join(a["steam_radar"]["notes"])
                + "。"
            )
        for a in sharp_alerts:
            m = a["match"]
            lines.append(
                f"- 🎯 **{m['league_name']} · {m['home_team']} vs {m['away_team']}**："
                + "；".join(a["sharp_radar"]["notes"])
                + "。"
            )

    lines.append("")
    lines.append("---")
    lines.append("")

    # 四、逐场详细
    lines.append("## 四、逐场全维档案")
    lines.append("")
    lines.append(
        f"报价均为最新窗口 **{latest['window_tag']}**（{latest['fetched_start_cst'][11:]}–{latest['fetched_end_cst'][11:]}）实采值。"
        "胜平负为主 / 平 / 客；亚洲让球先主后客；大小球先大后小。"
    )
    lines.append("")

    grouped_sections = [
        ("欧洲主流赛事（五大联赛与欧冠/欧联）", [a for a in analyses if a["match"].get("league_tier") == "europe_top"]),
        ("亚洲及美洲主流联赛", [a for a in analyses if a["match"].get("league_tier") != "europe_top"]),
    ]

    seq = 1
    for sec_title, sec_list in grouped_sections:
        if not sec_list:
            continue
        lines.append(f"### {sec_title}（{len(sec_list)} 场）")
        lines.append("")
        for a in sec_list:
            m = a["match"]
            m1 = m["markets"]["1x2"]
            mah = m["markets"]["ah"]
            mou = m["markets"]["ou"]
            cons = a["latest_consensus"]
            venue_str = f" ｜ 场地：`{a['espn_context']['venue']}`" if (a.get("espn_context") and a["espn_context"].get("venue")) else ""

            h_zh = translate_team_name(m["home_team"], "football")
            a_zh = translate_team_name(m["away_team"], "football")
            lines.append(f"#### {seq}. {m['league_name']} · {h_zh} vs {a_zh}")
            lines.append("")
            lines.append(f"- 开球：北京时间 `{m['kickoff_cst']}`（EventID: `{m['event_id']}`）{venue_str}。")

            # 基本面、休息天数与 xG 摘要行
            fund_parts: List[str] = []
            hs, as_ = a.get("home_standing"), a.get("away_standing")
            if hs and as_:
                fund_parts.append(
                    f"排名：主 **#{hs['rank']}**（{hs['points']}分, {hs['record']}）vs 客 **#{as_['rank']}**（{as_['points']}分, {as_['record']}）"
                )
            if a.get("form_home") or a.get("form_away"):
                fund_parts.append(f"近5场：主 `{a['form_home'] or '—'}` / 客 `{a['form_away'] or '—'}`")
            if a.get("rest_home") is not None and a.get("rest_away") is not None:
                fund_parts.append(f"距上场休息：主 `{a['rest_home']}天` vs 客 `{a['rest_away']}天`")
            hp, ap = a.get("home_xg_profile"), a.get("away_xg_profile")
            if hp and ap:
                fund_parts.append(
                    f"原生主客xG：主队主场 `{hp['home_xg_per_game']}/{hp['home_xga_per_game']}`（运气差 `{hp['attack_luck_diff']:+.1f}`）"
                    f" vs 客队客场 `{ap['away_xg_per_game']}/{ap['away_xga_per_game']}`（运气差 `{ap['attack_luck_diff']:+.1f}`）"
                )
            if fund_parts:
                lines.append(f"- 赛前基本面：{'；'.join(fund_parts)}。")

            # 正式 11 人首发与替补状态
            if a["lineup_confirmed"]:
                lh, la = a["lineup_home"], a["lineup_away"]
                warn_h = " ⚠️替补未报满" if lh.get("short_bench_warning") else ""
                warn_a = " ⚠️替补未报满" if la.get("short_bench_warning") else ""
                lines.append(
                    f"- 正式首发（已公布）：主队 `{lh.get('formation') or '11人'}`（替补 {lh['bench_count']}人{warn_h}）：{'、'.join(lh['starters'])}。"
                )
                lines.append(
                    f"  - 客队 `{la.get('formation') or '11人'}`（替补 {la['bench_count']}人{warn_a}）：{'、'.join(la['starters'])}。"
                )

            # 胜平负基准行 + 去水共识概率 + 双标尺对比
            if m1["status"] == "ok":
                bk1 = pick_benchmark_bookmaker(m1["bookmakers"])
                q1 = m1["bookmakers"][bk1]
                ov_note = f"；重叠可比 {a['overlap_1x2_count']} 家" if len(windows) >= 2 else ""
                lines.append(
                    f"- 胜平负（OddsSafari，{m1['count']} 家{ov_note}）：{bk1} 主 **{format_odds_num(q1['1'])}** / "
                    f"平 **{format_odds_num(q1['X'])}** / 客 **{format_odds_num(q1['2'])}**。"
                )
                if cons:
                    low1 = cons.get("lowest_1") or {}
                    margin_pct = f"{(cons.get('avg_margin') or 0) * 100:.1f}%"
                    oc = a.get("open_consensus") or {}
                    shift_note = ""
                    if oc and len(windows) >= 2:
                        d1 = (cons["fair_1"] - oc["fair_1"]) * 100
                        dx = (cons["fair_x"] - oc["fair_x"]) * 100
                        d2 = (cons["fair_2"] - oc["fair_2"]) * 100
                        shift_note = f" ｜ 相对基线位移：`主{d1:+.1f}% / 平{dx:+.1f}% / 客{d2:+.1f}%`"
                    sharp_note = (
                        f" ｜ 🎯 {'；'.join(a['sharp_radar']['notes'])}"
                        if a["sharp_radar"].get("has_alert")
                        else ""
                    )
                    lines.append(
                        f"- 去水真实共识：主 **{cons['fair_1']*100:.1f}%** / 平 **{cons['fair_x']*100:.1f}%** / "
                        f"客 **{cons['fair_2']*100:.1f}%**（均值抽水 {margin_pct}；主胜最低防赔：{low1.get('bookmaker', '—')} `{format_odds_num(low1.get('odds'))}`）{shift_note}{sharp_note}。"
                    )
            else:
                lines.append(f"- 胜平负：缺口（{m1['status']}）。")

            # 亚洲让球主线与相邻副盘
            if mah["status"] == "ok":
                bkah = pick_benchmark_bookmaker(mah["bookmakers"])
                qah = mah["bookmakers"][bkah]
                ah_lc = next((lc for lc in a["line_changes"] if lc["market"] == "ah"), None)
                lc_note = (
                    f"（主线由 {ah_lc['from_line']} 变为 {ah_lc['to_line']}，跨线不比水位）"
                    if ah_lc
                    else "（主线相对基线未变）"
                )
                alt_keys = [k for k in (mah.get("alt_lines") or {}).keys() if k != mah["main_line"]]
                alt_suffix = f"；已备相邻副盘 `{', '.join(sorted(alt_keys))}`" if alt_keys else ""
                lines.append(
                    f"- 亚洲让球主线 **{mah['main_line']}**（OddsSafari，{mah['count']} 家）："
                    f"{bkah} 主 @ **{format_odds_num(qah['home'])}** / 客 @ **{format_odds_num(qah['away'])}**{lc_note}{alt_suffix}。"
                )
            else:
                lines.append(f"- 亚洲让球：缺口（{mah['status']}）。")

            # 大小球基准行
            if mou["status"] == "ok":
                bkou = pick_benchmark_bookmaker(mou["bookmakers"])
                qou = mou["bookmakers"][bkou]
                lines.append(
                    f"- 全场大小球主线 **{mou['main_line']}**（OddsSafari，{mou['count']} 家）："
                    f"{bkou} 大 **{format_odds_num(qou['over'])}** / 小 **{format_odds_num(qou['under'])}**。"
                )
            else:
                lines.append(f"- 全场大小球：缺口（{mou['status']}）。")

            # Smarkets 波胆 + 挂单流动性 + BTTS
            cs_row = a["cs_row"]
            sm_d = a["smarkets_depth"]
            if cs_row:
                top_cs = format_top_correct_scores(cs_row, top_n=5, depth_entry=sm_d)
                if top_cs:
                    liq_note = ""
                    if sm_d:
                        tier_cn = {"high": "深厚", "medium": "适中", "thin": "⚠️薄单预警"}.get(
                            sm_d.get("liquidity_tier", ""), ""
                        )
                        btts_p = (sm_d.get("btts") or {}).get("fair_yes_prob")
                        btts_str = f"；BTTS双方进球去水 `是 {btts_p*100:.1f}%`" if btts_p else ""
                        liq_note = f"（流动性：{tier_cn}，前5均深 £{sm_d.get('cs_top5_avg_stake_gbp', 0):.0f}{btts_str}）"
                    lines.append(f"- 热门波胆前 5（Smarkets）：{top_cs}{liq_note}。")

            # 历史同形态 11v11 真实完场统计
            hp_stat = a.get("historical_pattern")
            if hp_stat:
                lines.append(
                    f"- 历史同形态回测（主胜去水带 `{hp_stat['prob_band_desc']}` + `{hp_stat['trend_label']}`，"
                    f"11v11 净样本 N={hp_stat['sample_size']} 场，已剔除 {hp_stat['excluded_red_card_matches']} 场红牌干扰）："
                    f"真实打出 主 **{hp_stat['win_1_rate']*100:.1f}%** / 平 **{hp_stat['draw_rate']*100:.1f}%** / "
                    f"客 **{hp_stat['win_2_rate']*100:.1f}%** ｜ 大2.5球 **{hp_stat['over25_rate']*100:.1f}%**。"
                )

            # 同线完整往返路径
            if len(windows) >= 2:
                if a["paths_1x2"]:
                    lines.append(f"- 同线路径（胜平负达阈值，共 {len(a['paths_1x2'])} 家，保留往返）：")
                    for p_item in a["paths_1x2"][:8]:
                        lines.append(f"  - {p_item}")
                elif a["ou_paths"]:
                    lines.append(f"- 同线路径（大小球达阈值）：{'；'.join(a['ou_paths'][:5])}。")
                else:
                    lines.append("- 同线路径：各重叠可比公司三类市场均未达显著阈值（≥0.10 或 ≥5%）。")

            lines.append("")
            seq += 1

    lines.append("---")
    lines.append("")
    lines.append("## 五、客观边界说明")
    lines.append("")
    lines.append(
        f"- 正式首发覆盖进度：`{lineup_ready_cnt}/{total}`（未到赛前 60 分钟的远期场次将在智能双频临场窗口 `T-45m` 自动补齐）。"
    )
    lines.append("- 本稿为全维实采与量化去噪底稿，仅供盘口走势追踪与基本面交叉核验，不构成任何投注建议。")
    lines.append("")
    return "\n".join(lines)


def build_dashboard_payload(
    snapshots: List[Dict[str, Any]],
    cs_index: Dict[str, Dict[str, Any]],
    smarkets_depth: Dict[str, Dict[str, Any]],
    fundamentals_bundle: Dict[str, Any],
    db_path: Optional[Path] = None,
    reference_time_cst: Optional[datetime] = None,
) -> Dict[str, Any]:
    """构建供 docs/index.html 交互式看盘看板直接渲染的结构化数据包。"""
    if not snapshots:
        return {"generated_at_cst": datetime.now(CN_TZ).strftime("%Y-%m-%d %H:%M:%S"), "matches": [], "db_stats": {}}

    windows = select_key_windows(snapshots)
    latest = windows[-1]
    active_matches = _filter_active_matches(latest["matches"], reference_time_cst, grace_hours=2.0)
    raw_analyses = [analyze_match_movement(m["event_id"], windows) for m in active_matches]
    enriched = [
        enrich_single_analysis(a, cs_index, smarkets_depth, fundamentals_bundle, db_path=db_path)
        for a in raw_analyses
    ]

    cards: List[Dict[str, Any]] = []
    for a in enriched:
        m = a["match"]
        m1 = m["markets"]["1x2"]
        mah = m["markets"]["ah"]
        mou = m["markets"]["ou"]

        # 整理前 8 热门波胆明细供前端表格渲染
        top_scores_ui: List[Dict[str, Any]] = []
        if a["cs_row"]:
            s_depths = (a["smarkets_depth"] or {}).get("scores") or {}
            tmp_sc = []
            for col, label in SCORE_COL_LABEL.items():
                raw_v = a["cs_row"].get(col)
                if raw_v not in (None, ""):
                    try:
                        fv = float(raw_v)
                        sd = s_depths.get(col) or {}
                        tmp_sc.append(
                            {
                                "score": label,
                                "back": fv,
                                "lay": sd.get("lay"),
                                "stake_gbp": sd.get("back_stake_gbp", 0.0),
                                "spread_bps": sd.get("spread_bps"),
                            }
                        )
                    except ValueError:
                        pass
            tmp_sc.sort(key=lambda x: x["back"])
            top_scores_ui = tmp_sc[:8]

        cards.append(
            {
                "event_id": m["event_id"],
                "league_name": m["league_name"],
                "league_region": m["league_region"],
                "is_core": a["is_core"],
                "kickoff_cst": m["kickoff_cst"],
                "home_team": m["home_team"],
                "away_team": m["away_team"],
                "home_team_zh": translate_team_name(m["home_team"], "football"),
                "away_team_zh": translate_team_name(m["away_team"], "football"),
                "venue": (a.get("espn_context") or {}).get("venue", ""),
                "open_consensus": a["open_consensus"],
                "consensus": a["latest_consensus"],
                "steam_radar": a["steam_radar"],
                "sharp_radar": a["sharp_radar"],
                "move_trend": a["move_trend"],
                "line_changes": a["line_changes"],
                "concentrated_move": any(
                    len(a["moves_1x2"][s][d]) >= 3 for s in ("1", "X", "2") for d in ("up", "down")
                )
                or bool(a["line_changes"]),
                "paths_1x2": a["paths_1x2"][:8],
                "benchmark_bookmaker": a["benchmark_bookmaker"],
                "benchmark_timeline": a["benchmark_timeline"],
                "bookmakers_table": [
                    {
                        "name": bk,
                        "o1": (m1["bookmakers"].get(bk) or {}).get("1"),
                        "ox": (m1["bookmakers"].get(bk) or {}).get("X"),
                        "o2": (m1["bookmakers"].get(bk) or {}).get("2"),
                        "ah_h": (mah["bookmakers"].get(bk) or {}).get("home"),
                        "ah_a": (mah["bookmakers"].get(bk) or {}).get("away"),
                        "ou_o": (mou["bookmakers"].get(bk) or {}).get("over"),
                        "ou_u": (mou["bookmakers"].get(bk) or {}).get("under"),
                    }
                    for bk in sorted(
                        set(m1["bookmakers"].keys())
                        | set(mah["bookmakers"].keys())
                        | set(mou["bookmakers"].keys())
                    )
                ],
                "ah_main_line": mah["main_line"],
                "ah_alt_lines": sorted(k for k in (mah.get("alt_lines") or {}).keys() if k != mah["main_line"]),
                "ou_main_line": mou["main_line"],
                "home_standing": a["home_standing"],
                "away_standing": a["away_standing"],
                "rest_home": a["rest_home"],
                "rest_away": a["rest_away"],
                "form_home": a["form_home"],
                "form_away": a["form_away"],
                "home_xg_profile": a["home_xg_profile"],
                "away_xg_profile": a["away_xg_profile"],
                "lineup_confirmed": a["lineup_confirmed"],
                "lineup_home": a["lineup_home"],
                "lineup_away": a["lineup_away"],
                "liquidity_tier": (a["smarkets_depth"] or {}).get("liquidity_tier", ""),
                "cs_avg_stake_gbp": (a["smarkets_depth"] or {}).get("cs_top5_avg_stake_gbp", 0.0),
                "btts": (a["smarkets_depth"] or {}).get("btts", {}),
                "top_scores": top_scores_ui,
                "historical_pattern": a["historical_pattern"],
            }
        )

    return {
        "generated_at_cst": datetime.now(CN_TZ).strftime("%Y-%m-%d %H:%M:%S"),
        "latest_window": latest["window_tag"],
        "window_chain": [w["window_tag"] for w in windows],
        "db_stats": get_archive_overview_stats(db_path) if db_path else {},
        "matches": cards,
    }


def run_brief_generation(
    data_dir: Path = Path(DATA_DIR),
    snapshot_dir: Path = Path(SNAPSHOT_DIR),
    reports_dir: Path = Path(REPORTS_DIR),
    fund_dir: Path = Path(FUNDAMENTALS_CACHE_DIR),
    db_path: Path = Path(SQLITE_DB_PATH),
    docs_dir: Optional[Path] = Path(DOCS_DIR),
) -> Tuple[Path, Path]:
    """读取最新多窗快照、波胆深度、基本面缓存与 SQLite 回测库，输出 Markdown 整理稿与前端数据包。"""
    now_cst = datetime.now(CN_TZ)
    date_str = now_cst.strftime("%Y-%m-%d")
    snapshots = load_recent_snapshots(snapshot_dir, max_windows=16)
    cs_index = load_latest_correct_scores(data_dir)
    sm_depth = load_latest_smarkets_depth(data_dir)
    fund_bundle = load_cached_fundamentals(fund_dir)

    md_text = render_markdown_brief(
        snapshots=snapshots,
        cs_index=cs_index,
        title_date=date_str,
        smarkets_depth=sm_depth,
        fundamentals_bundle=fund_bundle,
        db_path=db_path,
        reference_time_cst=now_cst,
    )

    reports_dir.mkdir(parents=True, exist_ok=True)
    latest_path = reports_dir / "latest_brief.md"
    daily_path = reports_dir / f"brief_{date_str}.md"
    latest_path.write_text(md_text, encoding="utf-8")
    daily_path.write_text(md_text, encoding="utf-8")

    # 同步导出结构化 JSON 与双专区静态交互看板（足球 + NBA 独立数据）
    dash_payload = build_dashboard_payload(
        snapshots, cs_index, sm_depth, fund_bundle, db_path=db_path, reference_time_cst=now_cst
    )
    nba_json_path = data_dir / "latest_nba_enriched.json"
    if nba_json_path.exists():
        try:
            nba_obj = json.loads(nba_json_path.read_text(encoding="utf-8"))
            if isinstance(nba_obj, dict) and isinstance(nba_obj.get("matches"), list):
                nba_obj["matches"] = _filter_active_matches(nba_obj["matches"], now_cst, grace_hours=3.0)
            dash_payload["nba"] = nba_obj
        except (OSError, json.JSONDecodeError):
            dash_payload["nba"] = {"matches": []}
    else:
        dash_payload["nba"] = {"matches": []}

    data_dir.mkdir(parents=True, exist_ok=True)
    (data_dir / "latest_enriched_matches.json").write_text(
        json.dumps(dash_payload, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    if docs_dir is not None:
        from generate_dashboard import render_dashboard_html

        docs_dir.mkdir(parents=True, exist_ok=True)
        (docs_dir / "index.html").write_text(render_dashboard_html(dash_payload), encoding="utf-8")

    print(
        f"已生成全维变盘整理稿与看板: {latest_path}, {daily_path}（基于 {len(snapshots)} 个历史窗口）"
    )
    return latest_path, daily_path


def main() -> None:
    os.chdir(Path(__file__).resolve().parent)
    parser = argparse.ArgumentParser(description="生成全维实采足球盘口与双标尺变盘整理稿")
    parser.add_argument("--data-dir", type=str, default=DATA_DIR)
    parser.add_argument("--snapshot-dir", type=str, default=SNAPSHOT_DIR)
    parser.add_argument("--reports-dir", type=str, default=REPORTS_DIR)
    parser.add_argument("--docs-dir", type=str, default=DOCS_DIR)
    args = parser.parse_args()
    run_brief_generation(
        data_dir=Path(args.data_dir),
        snapshot_dir=Path(args.snapshot_dir),
        reports_dir=Path(args.reports_dir),
        docs_dir=Path(args.docs_dir),
    )


if __name__ == "__main__":
    main()
