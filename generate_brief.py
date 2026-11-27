"""足球实采多公司盘口变盘整理稿（Markdown Brief）自动生成引擎。"""

from __future__ import annotations

import argparse
import csv
import json
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from config import DATA_DIR, REPORTS_DIR, SNAPSHOT_DIR
from fetch_oddssafari import BENCHMARK_BOOKMAKERS, pick_benchmark_bookmaker

CN_TZ = timezone(timedelta(hours=8))
ABS_THRESHOLD = 0.10
REL_THRESHOLD = 0.05
LONG_ODDS_CUTOFF = 5.00

SCORE_COL_LABEL = {
    "score_0_0": "0-0", "score_1_0": "1-0", "score_2_0": "2-0", "score_2_1": "2-1",
    "score_3_0": "3-0", "score_3_1": "3-1", "score_3_2": "3-2", "score_1_1": "1-1",
    "score_2_2": "2-2", "score_3_3": "3-3", "score_0_1": "0-1", "score_0_2": "0-2",
    "score_1_2": "1-2", "score_0_3": "0-3", "score_1_3": "1-3", "score_2_3": "2-3",
    "score_other_home": "胜其它", "score_other_draw": "平其它", "score_other_away": "负其它",
}


def is_significant_move(old_val: float, new_val: float) -> Tuple[bool, str, bool]:
    diff = new_val - old_val
    if abs(diff) < 1e-9:
        return False, "flat", (max(old_val, new_val) >= LONG_ODDS_CUTOFF)
    abs_change = abs(diff)
    rel_change = abs_change / old_val if old_val > 0 else 0.0
    triggered = (abs_change >= ABS_THRESHOLD - 1e-9) or (rel_change >= REL_THRESHOLD - 1e-9)
    return triggered, ("up" if diff > 0 else "down"), (max(old_val, new_val) >= LONG_ODDS_CUTOFF)


def normalize_team_key(name: str) -> str:
    cleaned = re.sub(r"[^a-z0-9]+", " ", str(name or "").lower()).strip()
    stop_words = {"fc", "cf", "afc", "sc", "ac", "as", "ud", "cd", "rc", "sv", "vfb", "tsg", "rb"}
    tokens = [t for t in cleaned.split() if t not in stop_words]
    return " ".join(tokens) if tokens else cleaned


def load_recent_snapshots(snapshot_dir: Path, max_windows: int = 12) -> List[Dict[str, Any]]:
    if not snapshot_dir.exists():
        return []
    snapshots: List[Dict[str, Any]] = []
    for path in sorted(snapshot_dir.glob("oddssafari_*.json"))[-max_windows:]:
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(data, dict) and data.get("matches"):
                data["_filename"] = path.name
                snapshots.append(data)
        except (OSError, json.JSONDecodeError):
            continue
    return snapshots


def select_key_windows(snapshots: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    n = len(snapshots)
    if n <= 4:
        return snapshots
    return [snapshots[i] for i in sorted(set([0, n // 2, n - 2, n - 1]))]


def load_latest_correct_scores(data_dir: Path) -> Dict[str, Dict[str, Any]]:
    path = data_dir / "latest_correct_score.csv"
    if not path.exists():
        return {}
    result: Dict[str, Dict[str, Any]] = {}
    with path.open("r", encoding="utf-8-sig", newline="") as f:
        for row in csv.DictReader(f):
            mname = row.get("match_name") or ""
            if " vs " in mname:
                h, a = mname.split(" vs ", 1)
                result[f"{normalize_team_key(h)}||{normalize_team_key(a)}"] = row
    return result


def match_correct_score(home_team: str, away_team: str, cs_index: Dict[str, Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    kh, ka = normalize_team_key(home_team), normalize_team_key(away_team)
    exact = cs_index.get(f"{kh}||{ka}")
    if exact:
        return exact
    h_tokens, a_tokens = set(kh.split()), set(ka.split())
    if not h_tokens or not a_tokens:
        return None
    for key, row in cs_index.items():
        ch, ca = key.split("||", 1)
        if (h_tokens & set(ch.split())) and (a_tokens & set(ca.split())):
            return row
    return None


def format_top_correct_scores(cs_row: Dict[str, Any], top_n: int = 5) -> str:
    items: List[Tuple[float, str]] = []
    for col, label in SCORE_COL_LABEL.items():
        raw = cs_row.get(col)
        if raw:
            try:
                items.append((float(raw), label))
            except ValueError:
                continue
    items.sort(key=lambda x: x[0])
    return "、".join(f"{label} @ {odds:.2f}" for odds, label in items[:top_n]) if items else ""


def format_odds_num(val: Optional[float]) -> str:
    if val is None:
        return "—"
    text = f"{val:.3f}".rstrip("0")
    if text.endswith("."):
        return f"{val:.2f}"
    parts = text.split(".")
    return f"{val:.2f}" if (len(parts) == 2 and len(parts[1]) == 1) else text


def analyze_match_movement(event_id: str, windows: List[Dict[str, Any]]) -> Dict[str, Any]:
    per_win = [next((m for m in snap["matches"] if m["event_id"] == event_id), None) for snap in windows]
    latest = per_win[-1]
    assert latest is not None

    line_changes: List[Dict[str, Any]] = []
    for mkey, mlabel in (("ah", "亚洲让球"), ("ou", "全场大小球")):
        valid_pairs = [(i, m["markets"][mkey]) for i, m in enumerate(per_win) if m and m["markets"][mkey]["status"] == "ok"]
        if len(valid_pairs) >= 2 and valid_pairs[0][1]["main_line"] != valid_pairs[-1][1]["main_line"]:
            fi, fm = valid_pairs[0]
            li, lm = valid_pairs[-1]
            line_changes.append({
                "market": mkey, "label": mlabel,
                "from_line": fm["main_line"], "to_line": lm["main_line"],
                "from_tag": windows[fi]["window_tag"], "to_tag": windows[li]["window_tag"],
                "overlap_bookmakers": sorted(set(fm["bookmakers"]) & set(lm["bookmakers"])),
            })

    m1_valid = [(i, m["markets"]["1x2"]["bookmakers"]) for i, m in enumerate(per_win) if m and m["markets"]["1x2"]["status"] == "ok"]
    overlap_1x2 = sorted(set(m1_valid[0][1]) & set(m1_valid[-1][1])) if len(m1_valid) >= 2 else []
    moves_1x2 = {k: {"up": [], "down": [], "long_only": True} for k in ("1", "X", "2")}
    paths_1x2: List[str] = []

    if len(m1_valid) >= 2 and overlap_1x2:
        ordered = [b for b in BENCHMARK_BOOKMAKERS if b in overlap_1x2] + [b for b in overlap_1x2 if b not in BENCHMARK_BOOKMAKERS]
        for bk in ordered:
            series = [(windows[i]["window_tag"], bm[bk]) for i, bm in m1_valid if bk in bm]
            if len(series) < 2:
                continue
            fq, pq, lq = series[0][1], series[-2][1], series[-1][1]
            notes: List[str] = []
            for side, cn in (("1", "主"), ("X", "平"), ("2", "客")):
                t1, d1, l1 = is_significant_move(fq[side], lq[side])
                t2, d2, l2 = is_significant_move(pq[side], lq[side])
                if t1 or t2:
                    moves_1x2[side][d2 if t2 else d1].append(bk)
                    if not (l2 if t2 else l1):
                        moves_1x2[side]["long_only"] = False
                    notes.append(f"{cn} " + "→".join(format_odds_num(q[side]) for _, q in series))
            if notes:
                paths_1x2.append(f"{bk} " + "、".join(notes))

    ou_moves = {"over": {"up": [], "down": []}, "under": {"up": [], "down": []}}
    ou_paths: List[str] = []
    if not any(lc["market"] == "ou" for lc in line_changes):
        mou_valid = [(i, m["markets"]["ou"]["bookmakers"]) for i, m in enumerate(per_win) if m and m["markets"]["ou"]["status"] == "ok"]
        if len(mou_valid) >= 2:
            ov_ou = sorted(set(mou_valid[0][1]) & set(mou_valid[-1][1]))
            ordered_ou = [b for b in BENCHMARK_BOOKMAKERS if b in ov_ou] + [b for b in ov_ou if b not in BENCHMARK_BOOKMAKERS]
            for bk in ordered_ou:
                series = [(windows[i]["window_tag"], bm[bk]) for i, bm in mou_valid if bk in bm]
                if len(series) < 2:
                    continue
                fq, pq, lq = series[0][1], series[-2][1], series[-1][1]
                notes = []
                for side, cn in (("over", "大"), ("under", "小")):
                    t1, d1, _ = is_significant_move(fq[side], lq[side])
                    t2, d2, _ = is_significant_move(pq[side], lq[side])
                    if t1 or t2:
                        ou_moves[side][d2 if t2 else d1].append(bk)
                        notes.append(f"{cn} " + "→".join(format_odds_num(q[side]) for _, q in series))
                if notes:
                    ou_paths.append(f"{bk} " + "、".join(notes))

    return {
        "match": latest, "line_changes": line_changes, "overlap_1x2_count": len(overlap_1x2),
        "moves_1x2": moves_1x2, "paths_1x2": paths_1x2, "ou_same_line_moves": ou_moves, "ou_paths": ou_paths,
    }


def render_markdown_brief(snapshots: List[Dict[str, Any]], cs_index: Dict[str, Dict[str, Any]], title_date: str) -> str:
    if not snapshots:
        return f"# {title_date} 足球实采整理稿\n\n当前暂无 OddsSafari 快照数据。\n"

    windows = select_key_windows(snapshots)
    latest, baseline = windows[-1], windows[0]
    matches = latest["matches"]
    total = len(matches)
    win_tags_str = " → ".join(f"**{w['window_tag']}**（{w['fetched_start_cst'][11:]}–{w['fetched_end_cst'][11:]}）" for w in windows)

    lines: List[str] = [
        f"# {title_date} 主流足球 {total} 场实采多公司整理稿（供分析）",
        "",
        f"这是一份供分析使用的自动实采整理稿，覆盖未来 72 小时内 **{total} 场** 主流足球赛事的 OddsSafari 多公司三类盘口（胜平负 / 亚洲让球 / 全场大小球）与 Smarkets 波胆快照。**不是推荐单，也不含投注结论。**",
        "",
        "**数据截止（北京时间 Asia/Shanghai）：**",
        "",
        f"- **对比窗口路径**（共 {len(windows)} 窗，源快照库共 {len(snapshots)} 窗）：{win_tags_str}",
        f"- **主盘数据源**：OddsSafari（单场最多 14 家主流公司）；权威基线文件：`{baseline.get('_filename', '')}`；最新文件：`{latest.get('_filename', '')}`。",
        "- **波胆数据源**：Smarkets 公开交易所（19 项标准波胆 Back 欧赔）。",
        f"- **官方新闻 / 正式首发**：本自动窗口未抓取俱乐部官网文字稿与首发名单（`0/{total}`）；临场深度分析前可点名补核指定场次。",
        "",
        "**阅读约定：**",
        "",
        "- 抓取时刻不等于公司更新时间，不代表可成交。",
        "- 只记同源、同公司、同盘口线的赔率升降；跨线只记盘口线变化，不比较水位。不推断资金流，不写冷热判断。",
        "- 升降触发阈值：绝对变化 `≥ 0.10` 或相对变化 `≥ 5%`。长赔（`≥ 5.00`）触发时按折扣看待，不单独当作主趋势。",
        "- 各窗新增公司若无前值不并入趋势；升降家数仅按**重叠可比公司**统计。",
        "", "---", "",
        f"## 一、{total} 场赛程一览", "",
        "| 开球（北京时间） | 联赛 | 对阵 | 胜平负公司数 | 亚盘主线 | 大小球主线 |",
        "| --- | --- | --- | :---: | :---: | :---: |",
    ]

    for m in sorted(matches, key=lambda x: (x["kickoff_cst"], x["league_name"])):
        lines.append(
            f"| {m['kickoff_cst']} | {m['league_name']} | {m['home_team']} vs {m['away_team']} | "
            f"{m['markets']['1x2']['count']} 家 | {m['markets']['ah']['main_line'] or '缺口'} | {m['markets']['ou']['main_line'] or '缺口'} |"
        )

    cov = latest["coverage"]
    cs_matched = sum(1 for m in matches if match_correct_score(m["home_team"], m["away_team"], cs_index) is not None)
    lines.extend([
        "", "---", "", "## 二、覆盖与缺口", "",
        f"- **胜平负（1-X-2）**：**{cov['1x2']}/{total}**（OddsSafari）。",
        f"- **亚洲让球（AH 主线）**：**{cov['ah']}/{total}**（OddsSafari）。",
        f"- **全场大小球（O/U 主线）**：**{cov['ou']}/{total}**（OddsSafari）。",
        f"- **波胆（Correct Score）**：**{cs_matched}/{total}**（Smarkets 匹配成功）。",
    ])

    gaps = []
    for m in matches:
        miss = [cn + f"({m['markets'][k]['status']})" for k, cn in (("1x2", "胜平负"), ("ah", "亚盘主线"), ("ou", "大小球主线")) if m["markets"][k]["status"] != "ok"]
        if miss:
            gaps.append(f"  - {m['league_name']} {m['home_team']} vs {m['away_team']}：缺失 {'、'.join(miss)}")
    if gaps:
        lines.append("- **缺口清单（不编造补全）**：")
        lines.extend(gaps)
    else:
        lines.append("- **缺口清单**：三类主盘全部覆盖齐全，无缺失。")

    analyses = [analyze_match_movement(m["event_id"], windows) for m in matches]
    lines.extend(["", "---", "", "## 三、赔率变动摘要", ""])

    if len(windows) < 2:
        lines.append(f"当前仅有首次基线窗 **{baseline['window_tag']}**（无前值），本稿暂不写升降变动；下一整点采集完成后将自动输出完整多窗路径对比。")
    else:
        lines.append(f"对照仅使用同源同公司同线；路径按 **{' → '.join(w['window_tag'] for w in windows)}** 书写，保留往返。")
        lines.extend(["", "### 3.1 盘口线变化（跨线不比水位）", ""])
        all_lc = [(a["match"], lc) for a in analyses for lc in a["line_changes"]]
        if not all_lc:
            lines.append("- 本批对比窗口内，所有已开盘场次的亚洲让球主线与全场大小球主线均**未发生跨线变动**。")
        else:
            for idx_lc, (m, lc) in enumerate(all_lc, 1):
                ov = "、".join(lc["overlap_bookmakers"]) if lc["overlap_bookmakers"] else "无重叠公司"
                lines.append(f"{idx_lc}. **{m['league_name']} · {m['home_team']} vs {m['away_team']}**：{lc['label']}主线由 **{lc['from_line']}**（窗 {lc['from_tag']}）改为 **{lc['to_line']}**（窗 {lc['to_tag']}）。重叠跨线 {len(lc['overlap_bookmakers'])} 家（{ov}），不比较跨线水位。")

        lines.extend(["", "### 3.2 较集中的同线变动（重叠可比公司 ≥ 3 家同向达阈值）", ""])
        conc = []
        for a in analyses:
            m, ov_cnt, hl = a["match"], a["overlap_1x2_count"], []
            for side, cn in (("1", "主胜"), ("X", "平局"), ("2", "客胜")):
                mv = a["moves_1x2"][side]
                if len(mv["up"]) >= 3:
                    hl.append(f"{cn} {len(mv['up'])}/{ov_cnt} 家升高{'（长赔已折扣）' if mv['long_only'] else ''}")
                if len(mv["down"]) >= 3:
                    hl.append(f"{cn} {len(mv['down'])}/{ov_cnt} 家下降{'（长赔已折扣）' if mv['long_only'] else ''}")
            for side, cn in (("over", "大球"), ("under", "小球")):
                mv_ou = a["ou_same_line_moves"][side]
                if len(mv_ou["up"]) >= 3:
                    hl.append(f"大小球{cn} {len(mv_ou['up'])} 家升高")
                if len(mv_ou["down"]) >= 3:
                    hl.append(f"大小球{cn} {len(mv_ou['down'])} 家下降")
            if hl:
                sp = (a["paths_1x2"][:3] + a["ou_paths"][:2])[:3]
                conc.append(f"- **{m['league_name']} · {m['home_team']} vs {m['away_team']}**：{'，'.join(hl)}。" + (f" 例：{'；'.join(sp)}。" if sp else ""))
        lines.extend(conc if conc else ["- 本轮对比窗口内暂未出现 3 家及以上同向达阈值的集中变盘（零星微调见逐场详节）。"])

    lines.extend(["", "---", "", "## 四、逐场详细", "", f"报价均为最新窗口 **{latest['window_tag']}** 实采值。胜平负为主 / 平 / 客；亚盘先主后客；大小球先大后小。", ""])
    sections = [
        ("欧洲主流赛事（五大联赛与欧冠/欧联）", [a for a in analyses if a["match"].get("league_tier") == "europe_top"]),
        ("亚洲及美洲主流联赛", [a for a in analyses if a["match"].get("league_tier") != "europe_top"]),
    ]
    seq = 1
    for sec_title, sec_list in sections:
        if not sec_list:
            continue
        lines.extend([f"### {sec_title}（{len(sec_list)} 场）", ""])
        for a in sec_list:
            m = a["match"]
            m1, mah, mou = m["markets"]["1x2"], m["markets"]["ah"], m["markets"]["ou"]
            lines.extend([f"#### {seq}. {m['league_name']} · {m['home_team']} vs {m['away_team']}", "", f"- 开球：北京时间 `{m['kickoff_cst']}`（EventID: `{m['event_id']}`）。"])
            if m1["status"] == "ok":
                bk1 = pick_benchmark_bookmaker(m1["bookmakers"])
                q1 = m1["bookmakers"][bk1]
                ov_note = f"；重叠可比 {a['overlap_1x2_count']} 家" if len(windows) >= 2 else ""
                lines.append(f"- 胜平负（OddsSafari，{m1['count']} 家{ov_note}）：{bk1} 主 **{format_odds_num(q1['1'])}** / 平 **{format_odds_num(q1['X'])}** / 客 **{format_odds_num(q1['2'])}**。")
            else:
                lines.append(f"- 胜平负：缺口（{m1['status']}）。")
            if mah["status"] == "ok":
                bkah = pick_benchmark_bookmaker(mah["bookmakers"])
                qah = mah["bookmakers"][bkah]
                ah_lc = next((lc for lc in a["line_changes"] if lc["market"] == "ah"), None)
                lc_note = f"（主线由 {ah_lc['from_line']} 变为 {ah_lc['to_line']}，跨线不比水位）" if ah_lc else "（主线相对基线未变）"
                lines.append(f"- 亚洲让球主线 **{mah['main_line']}**（OddsSafari，{mah['count']} 家）：{bkah} 主 @ **{format_odds_num(qah['home'])}** / 客 @ **{format_odds_num(qah['away'])}**{lc_note}。")
            else:
                lines.append(f"- 亚洲让球：缺口（{mah['status']}）。")
            if mou["status"] == "ok":
                bkou = pick_benchmark_bookmaker(mou["bookmakers"])
                qou = mou["bookmakers"][bkou]
                lines.append(f"- 全场大小球主线 **{mou['main_line']}**（OddsSafari，{mou['count']} 家）：{bkou} 大 **{format_odds_num(qou['over'])}** / 小 **{format_odds_num(qou['under'])}**。")
            else:
                lines.append(f"- 全场大小球：缺口（{mou['status']}）。")
            cs_row = match_correct_score(m["home_team"], m["away_team"], cs_index)
            if cs_row:
                top_cs = format_top_correct_scores(cs_row, top_n=5)
                if top_cs:
                    lines.append(f"- 热门波胆前 5（Smarkets）：{top_cs}。")
            if len(windows) >= 2:
                if a["paths_1x2"]:
                    lines.append(f"- 同线路径（胜平负达阈值，共 {len(a['paths_1x2'])} 家，保留往返）：")
                    lines.extend(f"  - {p}" for p in a["paths_1x2"][:8])
                elif a["ou_paths"]:
                    lines.append(f"- 同线路径（大小球达阈值）：{'；'.join(a['ou_paths'][:5])}。")
                else:
                    lines.append("- 同线路径：各重叠可比公司三类市场均未达显著阈值（≥0.10 或 ≥5%）。")
            lines.append("")
            seq += 1

    lines.extend([
        "---", "", "## 五、截止时仍未覆盖事项", "",
        f"- 完整官方首发：`0/{total}`（后台每小时采集仅记录客观盘口与波胆；临场需核验官方伤停与首发时可点名实时补查）。",
        "- 本稿为自动实采整理底稿，仅供走势追踪与研究，不构成任何投注建议。", "",
    ])
    return "\n".join(lines)


def run_brief_generation(data_dir: Path = Path(DATA_DIR), snapshot_dir: Path = Path(SNAPSHOT_DIR), reports_dir: Path = Path(REPORTS_DIR)) -> Tuple[Path, Path]:
    now_cst = datetime.now(CN_TZ)
    date_str = now_cst.strftime("%Y-%m-%d")
    snapshots = load_recent_snapshots(snapshot_dir, max_windows=12)
    cs_index = load_latest_correct_scores(data_dir)
    md_text = render_markdown_brief(snapshots, cs_index, title_date=date_str)
    reports_dir.mkdir(parents=True, exist_ok=True)
    latest_path = reports_dir / "latest_brief.md"
    daily_path = reports_dir / f"brief_{date_str}.md"
    latest_path.write_text(md_text, encoding="utf-8")
    daily_path.write_text(md_text, encoding="utf-8")
    print(f"已生成整理稿: {latest_path}, {daily_path}（基于 {len(snapshots)} 窗）")
    return latest_path, daily_path


def main() -> None:
    parser = argparse.ArgumentParser(description="生成多公司实采足球盘口变盘整理稿")
    parser.add_argument("--data-dir", type=str, default=DATA_DIR)
    parser.add_argument("--snapshot-dir", type=str, default=SNAPSHOT_DIR)
    parser.add_argument("--reports-dir", type=str, default=REPORTS_DIR)
    args = parser.parse_args()
    run_brief_generation(Path(args.data_dir), Path(args.snapshot_dir), Path(args.reports_dir))


if __name__ == "__main__":
    main()
