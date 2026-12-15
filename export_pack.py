"""按联赛/时段/球队一键导出「零删减全窗口」AI 深度研判专属 Markdown 底稿工具。

设计目的：
- 由确定性 Python 代码 0 成本、0 抄错地将指定场次的：
  1) 赛前基本面（积分排名、休息天数、原生主客 xG、已公布正式首发）与【待低价 AI 补核的官方伤停/新闻槽位】；
  2) 多公司幂次去水共识 vs Dixon-Coles 攻防泊松双标尺偏差 + SQLite 11v11 历史同形态真实胜率；
  3) 多公司同线完整往返路径；
  4) 全部历史窗口（零截断）逐小时主盘演化表；
  5) 最新窗口全部 14~15 家博彩公司临场全表；
  6) 全部历史窗口（零截断）全套 19 项 Smarkets 波胆时间序列 + 买一挂单深度与 BTTS；
  一次性打包为干净独立的 Markdown 专稿，供 Flash 低价模型补齐伤停新闻后直接投喂高级推理模型。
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
    DATA_DIR,
    FUNDAMENTALS_CACHE_DIR,
    REPORTS_DIR,
    SNAPSHOT_DIR,
    SQLITE_DB_PATH,
)
from fetch_correct_score import SCORE_COLUMNS
from fetch_fundamentals import teams_match
from team_names_zh import translate_team_name
from fetch_oddssafari import pick_benchmark_bookmaker
from generate_brief import (
    SCORE_COL_LABEL,
    analyze_match_movement,
    enrich_single_analysis,
    format_odds_num,
    format_top_correct_scores,
    load_cached_fundamentals,
    load_latest_correct_scores,
    load_latest_smarkets_depth,
    load_recent_snapshots,
)

CN_TZ = timezone(timedelta(hours=8))


def load_correct_score_history(data_dir: Path, now_cst: datetime) -> List[Dict[str, Any]]:
    """读取当月（及跨月时上月）波胆历史累积 CSV，用于还原每场比赛逐小时全套 19 项波胆轨迹。"""
    months = {(now_cst - timedelta(days=3)).strftime("%Y-%m"), now_cst.strftime("%Y-%m")}
    rows: List[Dict[str, Any]] = []
    for ym in sorted(months):
        p = data_dir / f"correct_score_{ym}.csv"
        if not p.exists():
            continue
        with p.open("r", encoding="utf-8-sig", newline="") as f:
            rows.extend(list(csv.DictReader(f)))
    return rows


def filter_target_matches(
    matches: List[Dict[str, Any]],
    now_cst: datetime,
    leagues_filter: Optional[str] = None,
    team_filter: Optional[str] = None,
    date_filter: Optional[str] = None,
    within_hours: Optional[float] = None,
) -> List[Dict[str, Any]]:
    """按联赛名、队名关键词、开球日期或未来 N 小时窗口精准筛选目标比赛。"""
    lg_tokens = [
        t.strip().lower()
        for t in re.split(r"[,，/|\s]+", leagues_filter or "")
        if t.strip()
    ]
    tm_tokens = [
        t.strip().lower()
        for t in re.split(r"[,，/|]+", team_filter or "")
        if t.strip()
    ]

    selected: List[Dict[str, Any]] = []
    for m in matches:
        lg_name = str(m.get("league_name") or "").lower()
        ko_str = str(m.get("kickoff_cst") or "")
        h_name = str(m.get("home_team") or "")
        a_name = str(m.get("away_team") or "")
        h_zh = translate_team_name(h_name, "football")
        a_zh = translate_team_name(a_name, "football")
        pair_lower = f"{h_name} {a_name} {h_zh} {a_zh}".lower()

        if lg_tokens and not any(tok in lg_name or lg_name in tok for tok in lg_tokens):
            continue
        if tm_tokens and not any(
            tok in pair_lower or teams_match(tok, h_name) or teams_match(tok, a_name)
            for tok in tm_tokens
        ):
            continue
        if date_filter and not ko_str.startswith(date_filter.strip()):
            continue
        if within_hours is not None:
            try:
                ko_dt = datetime.strptime(ko_str, "%Y-%m-%d %H:%M").replace(tzinfo=CN_TZ)
                hrs = (ko_dt - now_cst).total_seconds() / 3600.0
                if not (-2.0 <= hrs <= float(within_hours)):
                    continue
            except ValueError:
                continue

        selected.append(m)
    return selected


def _match_cs_history_rows(
    home_team: str,
    away_team: str,
    kickoff_cst: str,
    cs_history: List[Dict[str, Any]],
) -> List[Dict[str, Any]]:
    """从月度波胆表中提取属于当前比赛的全部历史整点记录并去重排序。"""
    ko_date = kickoff_cst[:10]
    matched: List[Dict[str, Any]] = []
    seen_times = set()
    for r in cs_history:
        mname = str(r.get("match_name") or "")
        if " vs " not in mname:
            continue
        r_ko = str(r.get("kickoff_cst") or "")
        if ko_date and r_ko and abs(
            (datetime.strptime(ko_date, "%Y-%m-%d") - datetime.strptime(r_ko[:10], "%Y-%m-%d")).days
        ) > 1:
            continue
        rh, ra = mname.split(" vs ", 1)
        if teams_match(home_team, rh) and teams_match(away_team, ra):
            rec_time = str(r.get("recorded_at_cst") or "")[:16]
            if rec_time and rec_time not in seen_times:
                seen_times.add(rec_time)
                matched.append(r)
    matched.sort(key=lambda x: str(x.get("recorded_at_cst") or ""))
    return matched


def render_zero_truncation_pack(
    target_matches: List[Dict[str, Any]],
    all_snapshots: List[Dict[str, Any]],
    cs_index: Dict[str, Dict[str, Any]],
    cs_history: List[Dict[str, Any]],
    smarkets_depth: Dict[str, Dict[str, Any]],
    fund_bundle: Dict[str, Any],
    pack_label: str,
    db_path: Optional[Path] = None,
) -> str:
    """渲染零删减全窗口 AI 研判底稿 Markdown。"""
    now_str = datetime.now(CN_TZ).strftime("%Y-%m-%d %H:%M:%S")
    if not target_matches or not all_snapshots:
        return f"# {pack_label} 全量实采研判底稿\n\n未匹配到符合筛选条件的待开赛场次。\n"

    total = len(target_matches)
    first_snap, latest_snap = all_snapshots[0], all_snapshots[-1]

    enriched_list: List[Dict[str, Any]] = []
    for m in target_matches:
        raw_a = analyze_match_movement(m["event_id"], all_snapshots)
        enriched_list.append(
            enrich_single_analysis(raw_a, cs_index, smarkets_depth, fund_bundle, db_path=db_path)
        )

    lines: List[str] = []
    lines.append(
        f"# {pack_label}（共 {total} 场）零删减全量实采研判底稿（供高级 AI 深度推演）"
    )
    lines.append("")
    lines.append(
        f"本底稿由确定性代码自动导出于北京时间 `{now_str}`，完整保留全部 **{len(all_snapshots)} 个历史主盘窗口**（`{first_snap['window_tag']}` 至 `{latest_snap['window_tag']}`）、"
        "临场全公司报价表、Smarkets 逐窗口 19 项波胆与买一挂单深度、双方进球（BTTS）、免注册基本面/xG 双标尺及 SQLite 11v11 历史同形态胜率。**不含任何主观预测结论。**"
    )
    lines.append("")
    lines.append("> **阅读与量化校准必读（V3.1 大样本实证边界）**：")
    lines.append("> 1. **Smarkets `(£xxx)` 词义**：括号内金额是做市商在 Back 最优档挂出可承接的流动性池深（Available to Back），用于过滤散户薄单假异动，**绝非已有主力买入 `£xxx`**；研判交易所倾向须看 `BTTS` 去水概率、累计成交额与波胆赔率连续降幅。")
    lines.append("> 2. **攻防泊松模型边界**：`Dixon-Coles` 仅基于本赛季已赛轮次静态 `xG` 推导，不含球队跨赛季硬实力底盘与当场伤停（402场回测显示分歧时信泊松 ROI 仅 `80.9%`，信市场盘口 ROI 达 `98.7%~117.9%`）。**严禁凭泊松分歧逆买强队**，仅在大球概率 `≥62%` 且亚盘同步降水时作大球顺势参考。")
    lines.append("")
    lines.append("## 一、目标场次与去水共识总览")
    lines.append("")
    lines.append("| # | 开球（北京时间） | 联赛 | 对阵 | 去水共识(1/X/2) | 相对基线位移(1/X/2) | 亚盘主线 | 首发/微观雷达 |")
    lines.append("| :---: | --- | --- | --- | :---: | :---: | :---: | --- |")
    for idx, a in enumerate(enriched_list, 1):
        m = a["match"]
        c = a["latest_consensus"]
        oc = a["open_consensus"]
        c_str = f"{c['fair_1']*100:.1f}%/{c['fair_x']*100:.1f}%/{c['fair_2']*100:.1f}%" if c else "—"
        if c and oc and len(all_snapshots) >= 2:
            sh_str = f"{(c['fair_1']-oc['fair_1'])*100:+.1f}%/{(c['fair_x']-oc['fair_x'])*100:+.1f}%/{(c['fair_2']-oc['fair_2'])*100:+.1f}%"
        else:
            sh_str = "单窗基线"
        tags = []
        if a["lineup_confirmed"]:
            tags.append("✅正式首发")
        if a["steam_radar"].get("has_alert"):
            tags.append("🔥强势变盘")
        if a["sharp_radar"].get("has_alert"):
            tags.append(f"🎯领防+{a['sharp_radar']['max_lead']*100:.1f}%")
        lines.append(
            f"| {idx} | {m['kickoff_cst']} | {m['league_name']} | {m['home_team']} vs {m['away_team']} | "
            f"{c_str} | {sh_str} | {m['markets']['ah']['main_line'] or '—'} | {' '.join(tags) or '—'} |"
        )

    lines.append("")
    lines.append("---")
    lines.append("")
    lines.append("## 二、逐场零删减全维档案")
    lines.append("")

    for idx, a in enumerate(enriched_list, 1):
        m = a["match"]
        eid = m["event_id"]
        m1 = m["markets"]["1x2"]
        mah = m["markets"]["ah"]
        mou = m["markets"]["ou"]
        cons = a["latest_consensus"]
        venue = (a.get("espn_context") or {}).get("venue") or "待核"

        lines.append(f"### 场次 {idx}：{m['league_name']} · {m['home_team']} vs {m['away_team']}")
        lines.append("")
        lines.append(
            f"- **开球与场地**：`{m['kickoff_cst']} (CST)` ｜ `{venue}` ｜ OddsSafari EventID: `{eid}`"
        )

        # 纯客观基本面与市场微观雷达摘要
        hs, as_ = a.get("home_standing"), a.get("away_standing")
        if hs and as_:
            lines.append(
                f"- **积分与战绩**：主队 **#{hs['rank']}**（{hs['points']}分, {hs['record']}, 进{hs['goals_for']}失{hs['goals_against']}）"
                f" vs 客队 **#{as_['rank']}**（{as_['points']}分, {as_['record']}, 进{as_['goals_for']}失{as_['goals_against']}）"
            )
        if a.get("rest_home") is not None or a.get("form_home"):
            lines.append(
                f"- **近期状态与体能间隔**：近5场 主 `{a.get('form_home') or '—'}` / 客 `{a.get('form_away') or '—'}` ｜ "
                f"距上场正式比赛休息：主 `{a.get('rest_home', '—')}天` vs 客 `{a.get('rest_away', '—')}天`"
            )
        hp, ap = a.get("home_xg_profile"), a.get("away_xg_profile")
        if hp and ap:
            lines.append(
                f"- **原生 xG 事实**：主队主场场均 `xG {hp['home_xg_per_game']} / xGA {hp['home_xga_per_game']}`（赛季进球减xG运气差 `{hp['attack_luck_diff']:+.2f}`）"
                f" ｜ 客队客场场均 `xG {ap['away_xg_per_game']} / xGA {ap['away_xga_per_game']}`（赛季进球减xG运气差 `{ap['attack_luck_diff']:+.2f}`）"
            )
        if cons:
            low1 = cons.get("lowest_1") or {}
            lines.append(
                f"- **去水真实共识**：主 **{cons['fair_1']*100:.1f}%** / 平 **{cons['fair_x']*100:.1f}%** / 客 **{cons['fair_2']*100:.1f}%**"
                f"（平均抽水 {(cons.get('avg_margin') or 0)*100:.1f}%，主胜最低防赔：{low1.get('bookmaker', '—')} `{format_odds_num(low1.get('odds'))}`）"
            )
        if a["steam_radar"].get("has_alert"):
            lines.append(f"  - 🔥 **去水变盘雷达**：{'；'.join(a['steam_radar']['notes'])}")
        if a["sharp_radar"].get("has_alert"):
            lines.append(f"  - 🎯 **机构极值领防**：{'；'.join(a['sharp_radar']['notes'])}")
        hp_stat = a.get("historical_pattern")
        if hp_stat:
            lines.append(
                f"- **SQLite 11v11 历史同形态回测**（主胜带 `{hp_stat['prob_band_desc']}` · `{hp_stat['trend_label']}`，"
                f"净样本 N={hp_stat['sample_size']} 场，已剔除 {hp_stat['excluded_red_card_matches']} 场红牌干扰）："
                f"真实打出 主 **{hp_stat['win_1_rate']*100:.1f}%** / 平 **{hp_stat['draw_rate']*100:.1f}%** / 客 **{hp_stat['win_2_rate']*100:.1f}%** ｜ 大2.5球 **{hp_stat['over25_rate']*100:.1f}%**"
            )
        lines.append("")

        # 1) 正式首发与官方停赛/赛前新闻槽位（供 Flash 子智能体精准填充）
        lines.append("#### 1) 正式首发与官方停赛/赛前新闻")
        if a["lineup_confirmed"]:
            lh, la = a["lineup_home"], a["lineup_away"]
            lines.append(
                f"- **主队正式首发（{lh.get('formation') or '11人'}，替补 {lh['bench_count']}人）**：{'、'.join(lh['starters'])}"
            )
            lines.append(f"  - 主队替补：{'、'.join(lh['bench'])}")
            lines.append(
                f"- **客队正式首发（{la.get('formation') or '11人'}，替补 {la['bench_count']}人）**：{'、'.join(la['starters'])}"
            )
            lines.append(f"  - 客队替补：{'、'.join(la['bench'])}")
        else:
            lines.append("- **正式首发状态**：暂未到赛前 60 分钟公布窗口。")
        lines.append(
            f"- **官方停赛与赛前新闻核验**（`[FLASH_NEWS_SLOT:{m['home_team']} vs {m['away_team']}]`）：待低价检索模型联网补核联赛官网纪律停赛、主帅赛前发布会伤病确认与媒体预计首发。"
        )
        lines.append("")

        # 2) 多公司同线往返路径
        lines.append("#### 2) 多公司同线显著变动路径")
        if a["line_changes"]:
            for lc in a["line_changes"]:
                alt_t = f"（{lc['same_line_alt_trace']}）" if lc.get("same_line_alt_trace") else ""
                lines.append(
                    f"- **[跨线变动]** {lc['label']}主线由 `{lc['from_line']}`（{lc['from_tag']}）变为 `{lc['to_line']}`（{lc['to_tag']}）{alt_t}"
                )
        if a["paths_1x2"]:
            for p_str in a["paths_1x2"]:
                lines.append(f"- {p_str}")
        else:
            lines.append("- 当前对比窗口内胜平负未达显著变盘阈值（≥0.10 或 ≥5%）。")
        lines.append("")

        # 3) 全部历史采集窗口逐小时主盘完整记录（零删减）
        bench_bk = pick_benchmark_bookmaker(m1.get("bookmakers") or {})
        lines.append(f"#### 3) 全部 {len(all_snapshots)} 个采集窗口逐小时主盘完整记录（{bench_bk or '基准'}）")
        lines.append("")
        lines.append("| 采集时间（北京时间） | 窗口 | 胜平负(1/X/2) | 去水主/平/客 | 亚盘主线(家数) | 亚盘水位(主/客) | 大小球主线 | 大小球水位(大/小) |")
        lines.append("| --- | :---: | :---: | :---: | :---: | :---: | :---: | :---: |")
        for snap in all_snapshots:
            sm = next((x for x in snap.get("matches", []) if x.get("event_id") == eid), None)
            if not sm:
                continue
            sm1 = sm["markets"]["1x2"]
            smah = sm["markets"]["ah"]
            smou = sm["markets"]["ou"]
            q1 = (sm1.get("bookmakers") or {}).get(bench_bk) or {}
            qah = (smah.get("bookmakers") or {}).get(bench_bk) or {}
            qou = (smou.get("bookmakers") or {}).get(bench_bk) or {}
            s_cons = sm1.get("consensus") or {}
            o1_str = f"{format_odds_num(q1.get('1'))} / {format_odds_num(q1.get('X'))} / {format_odds_num(q1.get('2'))}"
            fc_str = (
                f"{s_cons['fair_1']*100:.1f}%/{s_cons['fair_x']*100:.1f}%/{s_cons['fair_2']*100:.1f}%"
                if s_cons.get("fair_1")
                else "—"
            )
            ah_l = f"`{smah.get('main_line') or '—'}` ({smah.get('count', 0)}家)"
            ah_q = f"{format_odds_num(qah.get('home'))} / {format_odds_num(qah.get('away'))}"
            ou_l = f"`{smou.get('main_line') or '—'}`"
            ou_q = f"{format_odds_num(qou.get('over'))} / {format_odds_num(qou.get('under'))}"
            lines.append(
                f"| {snap.get('fetched_end_cst', '')[5:]} | `{snap['window_tag']}` | {o1_str} | {fc_str} | {ah_l} | {ah_q} | {ou_l} | {ou_q} |"
            )
        lines.append("")

        # 4) 最新窗口全公司完整明细表
        lines.append(f"#### 4) 最新窗口全公司完整明细表（`{latest_snap['fetched_end_cst']}`）")
        lines.append("")
        all_bks = sorted(
            set((m1.get("bookmakers") or {}).keys())
            | set((mah.get("bookmakers") or {}).keys())
            | set((mou.get("bookmakers") or {}).keys())
        )
        lines.append(
            f"| 博彩公司 | 主胜(1) | 平局(X) | 客胜(2) | 亚盘 `{mah.get('main_line') or '—'}` 主水 | 亚盘客水 | 大小球 `{mou.get('main_line') or '—'}` 大球 | 小球 |"
        )
        lines.append("| --- | :---: | :---: | :---: | :---: | :---: | :---: | :---: |")
        for bk in all_bks:
            q1 = (m1.get("bookmakers") or {}).get(bk) or {}
            qah = (mah.get("bookmakers") or {}).get(bk) or {}
            qou = (mou.get("bookmakers") or {}).get(bk) or {}
            lines.append(
                f"| {bk} | {format_odds_num(q1.get('1'))} | {format_odds_num(q1.get('X'))} | {format_odds_num(q1.get('2'))} | "
                f"{format_odds_num(qah.get('home'))} | {format_odds_num(qah.get('away'))} | "
                f"{format_odds_num(qou.get('over'))} | {format_odds_num(qou.get('under'))} |"
            )
        alt_ah = {k: v for k, v in (mah.get("alt_lines") or {}).items() if k != mah.get("main_line")}
        if alt_ah:
            alt_parts = []
            for aline, abks in sorted(alt_ah.items()):
                abk = pick_benchmark_bookmaker(abks)
                if abk and abk in abks:
                    alt_parts.append(
                        f"`{aline}` ({len(abks)}家, {abk}: {format_odds_num(abks[abk].get('home'))}/{format_odds_num(abks[abk].get('away'))})"
                    )
            if alt_parts:
                lines.append("")
                lines.append(f"- **相邻副盘同采水位**：{'；'.join(alt_parts)}")
        lines.append("")

        # 5) Smarkets 挂单流动性深度、BTTS 与全部历史窗口 19 项波胆全表
        sm_d = a.get("smarkets_depth")
        cs_hist_rows = _match_cs_history_rows(m["home_team"], m["away_team"], m["kickoff_cst"], cs_history)
        lines.append(f"#### 5) Smarkets 交易所深度、BTTS 与全窗口 19 项波胆记录（共 {len(cs_hist_rows)} 窗）")
        lines.append("")
        if a["cs_row"]:
            top_with_stake = format_top_correct_scores(a["cs_row"], top_n=6, depth_entry=sm_d)
            liq_str = ""
            if sm_d:
                btts_obj = sm_d.get("btts") or {}
                btts_txt = (
                    f" ｜ BTTS 双方进球：是 Back `{format_odds_num((btts_obj.get('yes') or {}).get('back'))}` / "
                    f"否 Back `{format_odds_num((btts_obj.get('no') or {}).get('back'))}`（去水是概率 `{(btts_obj.get('fair_yes_prob') or 0)*100:.1f}%`）"
                    if btts_obj
                    else ""
                )
                liq_str = (
                    f"（市场成交额 £{sm_d.get('cs_volume_gbp', 0):.0f}，前5买一均深 £{sm_d.get('cs_top5_avg_stake_gbp', 0):.0f}，"
                    f"流动性分级：`{sm_d.get('liquidity_tier', '—')}`{btts_txt}）"
                )
            lines.append(f"- **最新热门波胆与买一可成交本金**：{top_with_stake}{liq_str}")
            lines.append("")

        if cs_hist_rows:
            short_headers = [SCORE_COL_LABEL[c] for c in SCORE_COLUMNS]
            lines.append("| 记录时间 | " + " | ".join(short_headers) + " |")
            lines.append("| --- | " + " | ".join([":---:"] * len(SCORE_COLUMNS)) + " |")
            for cr in cs_hist_rows:
                t_short = str(cr.get("recorded_at_cst") or "")[5:16]
                vals = [str(cr.get(col) or "—") for col in SCORE_COLUMNS]
                lines.append(f"| {t_short} | " + " | ".join(vals) + " |")
        else:
            lines.append("- 当前暂无匹配的 Smarkets 历史波胆序列。")

        lines.append("")
        lines.append("---")
        lines.append("")

    return "\n".join(lines)


def export_study_pack(
    leagues_filter: Optional[str] = None,
    team_filter: Optional[str] = None,
    date_filter: Optional[str] = None,
    within_hours: Optional[float] = None,
    output_path: Optional[Path] = None,
    data_dir: Path = Path(DATA_DIR),
    snapshot_dir: Path = Path(SNAPSHOT_DIR),
    fund_dir: Path = Path(FUNDAMENTALS_CACHE_DIR),
    db_path: Path = Path(SQLITE_DB_PATH),
    reports_dir: Path = Path(REPORTS_DIR),
) -> Tuple[Path, List[Dict[str, Any]]]:
    """按筛选条件导出零删减全窗口研判底稿（支持足球各联赛及 NBA 篮球），返回 (输出路径, 命中列表)。"""
    now_cst = datetime.now(CN_TZ)
    # 若筛选目标为 NBA，自动切换至独立的 NBA 专稿导出通道
    if leagues_filter and "nba" in leagues_filter.lower():
        from config import NBA_SNAPSHOT_DIR
        from fetch_nba import build_nba_enriched_and_brief

        nba_payload = build_nba_enriched_and_brief(
            nba_snapshot_dir=Path(NBA_SNAPSHOT_DIR),
            fund_dir=fund_dir,
            data_dir=data_dir,
            reports_dir=reports_dir,
        )
        nba_matches = nba_payload.get("matches") or []
        if team_filter:
            tf = team_filter.lower()
            nba_matches = [m for m in nba_matches if tf in f"{m['home_team']} {m['away_team']}".lower()]
        reports_dir.mkdir(parents=True, exist_ok=True)
        out_p = output_path or (reports_dir / f"ai_pack_NBA_{now_cst.strftime('%Y%m%d_%H%M')}.md")
        src_brief = reports_dir / "nba_latest_brief.md"
        base_txt = src_brief.read_text(encoding="utf-8") if src_brief.exists() else "# NBA 研判底稿\n\n暂无数据。\n"
        slot_lines = [base_txt, "", "## 临场伤停与轮休核验槽位", ""]
        for m in nba_matches:
            slot_lines.append(
                f"- **官方临场出战确认**（`[FLASH_NEWS_SLOT:{m['home_team']} vs {m['away_team']}]`）：待补核最新球星 Questionable 赛前热身状态与首发。"
            )
        out_p.write_text("\n".join(slot_lines), encoding="utf-8")
        return out_p, nba_matches

    snapshots = load_recent_snapshots(snapshot_dir, max_windows=48)
    if not snapshots:
        raise RuntimeError("当前 snapshot 目录无快照数据，请先运行 run_pipeline.py。")

    latest_matches = snapshots[-1].get("matches") or []
    targets = filter_target_matches(
        matches=latest_matches,
        now_cst=now_cst,
        leagues_filter=leagues_filter,
        team_filter=team_filter,
        date_filter=date_filter,
        within_hours=within_hours,
    )

    label_parts = [p for p in (leagues_filter, team_filter, date_filter) if p]
    if within_hours is not None:
        label_parts.append(f"未来{int(within_hours)}h")
    pack_label = "_".join(label_parts) if label_parts else "全盘精选"
    safe_slug = re.sub(r"[^\w\u4e00-\u9fa5-]+", "_", pack_label).strip("_") or "pack"

    if output_path is None:
        reports_dir.mkdir(parents=True, exist_ok=True)
        output_path = reports_dir / f"ai_pack_{safe_slug}_{now_cst.strftime('%Y%m%d_%H%M')}.md"
    else:
        output_path.parent.mkdir(parents=True, exist_ok=True)

    cs_index = load_latest_correct_scores(data_dir)
    cs_history = load_correct_score_history(data_dir, now_cst)
    sm_depth = load_latest_smarkets_depth(data_dir)
    fund_bundle = load_cached_fundamentals(fund_dir)

    md = render_zero_truncation_pack(
        target_matches=targets,
        all_snapshots=snapshots,
        cs_index=cs_index,
        cs_history=cs_history,
        smarkets_depth=sm_depth,
        fund_bundle=fund_bundle,
        pack_label=pack_label,
        db_path=db_path,
    )
    output_path.write_text(md, encoding="utf-8")

    # 若本地存在 D:\Antigravity 归档目录且具备写入权限，自动同步一份底稿副本（沙盒只读受限时静默跳过）
    local_archive_dir = Path(r"D:\Antigravity")
    if os.name == "nt" and local_archive_dir.is_dir():
        try:
            archive_copy = local_archive_dir / output_path.name
            if archive_copy.resolve() != output_path.resolve():
                archive_copy.write_text(md, encoding="utf-8")
        except OSError:
            pass

    return output_path, targets


def main() -> None:
    os.chdir(Path(__file__).resolve().parent)
    parser = argparse.ArgumentParser(description="按联赛/场次/时段一键导出零删减 AI 研判底稿 (.md)")
    parser.add_argument("--league", type=str, default="", help="联赛筛选（支持逗号分隔，如 '英超,西甲' 或 '日职联'）")
    parser.add_argument("--team", type=str, default="", help="球队关键词筛选（如 'Arsenal' 或 'Betis'）")
    parser.add_argument("--date", type=str, default="", help="开球日期前缀（北京时间 YYYY-MM-DD）")
    parser.add_argument("--hours", type=float, default=None, help="仅筛选未来 N 小时内开球的赛事（如 18 代表今晚）")
    parser.add_argument("--output", type=str, default="", help="自定义输出 Markdown 路径")
    args = parser.parse_args()

    out_file, matched = export_study_pack(
        leagues_filter=args.league or None,
        team_filter=args.team or None,
        date_filter=args.date or None,
        within_hours=args.hours,
        output_path=Path(args.output) if args.output else None,
    )
    print(f"导出成功: {out_file} | 命中场次: {len(matched)} 场")
    for idx, m in enumerate(matched, 1):
        print(f"  {idx}. [{m['kickoff_cst']}] {m['league_name']} | {m['home_team']} vs {m['away_team']}")


if __name__ == "__main__":
    main()
