"""足球全维盘口、临场首发与赛果回测智能双频总编排入口。

调度逻辑（--mode auto）：
1. 整点窗口（每小时 :55 ~ :09 触发，或首次初始化无快照时）：
   执行【全量流水线】：刷新五大联赛原生 xG 与实时积分榜 -> 幂等预热 SQLite 历史库 ->
   OddsSafari 全量主副盘 -> ESPN 兜底盘口 -> Smarkets 波胆深度与 BTTS ->
   ESPN 赛前休息日/首发与完场红牌结算 -> 更新 SQLite 关键帧 -> 输出双标尺整理稿与静态交互看板。
2. 非整点脉冲（:15 / :30 / :45 触发）：
   毫秒级检查本地最新快照中是否有 S 级核心联赛赛事处于临场黄金窗口：
   - T-58 ~ T-32 分钟（官方 11 人首发发布窗口）
   - T-28 ~ T-5 分钟（临场收盘盘口定价窗口）
   若未命中任何临场核心赛事，1 秒内直接空跳退出（零外部请求、零 Git 提交）；
   若命中，仅针对这几场临场核心赛执行秒级专采，实时捕获正式首发与收盘变盘。
"""

from __future__ import annotations

import argparse
import json
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Tuple

from config import (
    CORE_LEAGUE_NAMES,
    DATA_DIR,
    DEFAULT_LOOKAHEAD_DAYS,
    DOCS_DIR,
    FUNDAMENTALS_CACHE_DIR,
    PREMATCH_CLOSING_WINDOW_MIN,
    PREMATCH_LINEUP_WINDOW_MIN,
    REPORTS_DIR,
    SNAPSHOT_DIR,
    SQLITE_DB_PATH,
)
from fetch_correct_score import run_correct_score_collection
from fetch_fundamentals import (
    collect_espn_match_contexts,
    estimate_match_expected_goals,
    refresh_macro_fundamentals,
)
from fetch_nba import run_nba_collection
from fetch_odds import run_collection as run_espn_odds_collection
from fetch_oddssafari import run_oddssafari_collection
from generate_brief import match_espn_context, run_brief_generation
from odds_math import predict_dixon_coles_matrix
from storage_db import (
    seed_historical_season_matches,
    settle_finished_matches,
    upsert_from_snapshot,
)

CN_TZ = timezone(timedelta(hours=8))


def find_imminent_core_events(
    now_cst: datetime,
    snapshot_dir: Path,
) -> List[Dict[str, Any]]:
    """扫描本地最新快照，筛选处于 T-45m 首发窗或 T-15m 收盘窗内的 S 级核心比赛。"""
    if not snapshot_dir.exists():
        return []
    files = sorted(snapshot_dir.glob("oddssafari_*.json"))
    if not files:
        return []

    try:
        latest = json.loads(files[-1].read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return []

    matched: List[Dict[str, Any]] = []
    lu_min, lu_max = PREMATCH_LINEUP_WINDOW_MIN
    cl_min, cl_max = PREMATCH_CLOSING_WINDOW_MIN

    for m in latest.get("matches") or []:
        if not isinstance(m, dict):
            continue
        lg_name = str(m.get("league_name") or "")
        if lg_name not in CORE_LEAGUE_NAMES and m.get("detail_tier") != "core":
            continue
        ko_str = str(m.get("kickoff_cst") or "")
        try:
            ko_dt = datetime.strptime(ko_str, "%Y-%m-%d %H:%M").replace(tzinfo=CN_TZ)
        except ValueError:
            continue

        mins_to_ko = (ko_dt - now_cst).total_seconds() / 60.0
        in_lineup_win = lu_min <= mins_to_ko <= lu_max
        in_closing_win = cl_min <= mins_to_ko <= cl_max
        if in_lineup_win or in_closing_win:
            matched.append(
                {
                    "event_id": str(m["event_id"]),
                    "league_id": m["league_id"],
                    "league_name": lg_name,
                    "league_region": m.get("league_region", ""),
                    "league_tier": m.get("league_tier", "global"),
                    "detail_tier": "core",
                    "kickoff_cst": ko_str,
                    "home_team": m["home_team"],
                    "away_team": m["away_team"],
                    "event_url": m.get("event_url", ""),
                    "_mins_to_ko": round(mins_to_ko, 1),
                    "_window_reason": "T-45m首发窗" if in_lineup_win else "T-15m收盘窗",
                }
            )
    return matched


def decide_execution_plan(
    now_cst: datetime,
    snapshot_dir: Path,
    requested_mode: str = "auto",
) -> Tuple[str, List[Dict[str, Any]]]:
    """根据当前时间与请求参数决定运行计划：'full' | 'sniper' | 'skip'。"""
    mode = requested_mode.lower().strip()
    if mode == "full":
        return "full", []

    has_snapshots = snapshot_dir.exists() and any(snapshot_dir.glob("oddssafari_*.json"))
    if not has_snapshots:
        return "full", []

    if mode == "sniper":
        targets = find_imminent_core_events(now_cst, snapshot_dir)
        return ("sniper", targets) if targets else ("skip", [])

    # auto 模式：整点前后（55~59 分或 00~09 分）跑全量；其余非整点脉冲按临场核心赛触发专采
    if now_cst.minute >= 55 or now_cst.minute <= 9:
        return "full", []

    targets = find_imminent_core_events(now_cst, snapshot_dir)
    if targets:
        return "sniper", targets
    return "skip", []


def _build_fundamentals_db_map(
    snapshot: Dict[str, Any],
    xg_profiles: Dict[str, Any],
    standings: Dict[str, Any],
    espn_contexts: Dict[str, Any],
) -> Dict[str, Dict[str, Any]]:
    """为快照每场比赛预计算期望进球、双泊松概率与首发确认标记，供写入 SQLite 生命周期表。"""
    fmap: Dict[str, Dict[str, Any]] = {}
    for m in snapshot.get("matches") or []:
        eid = str(m.get("event_id") or "")
        if not eid:
            continue
        ctx = match_espn_context(m, espn_contexts)
        rh = (((ctx or {}).get("form_and_rest") or {}).get("home") or {}).get("rest_days")
        ra = (((ctx or {}).get("form_and_rest") or {}).get("away") or {}).get("rest_days")
        xg_est = estimate_match_expected_goals(
            home_team=m["home_team"],
            away_team=m["away_team"],
            league_name=m["league_name"],
            xg_profiles=xg_profiles,
            standings_by_league=standings,
            rest_home=rh,
            rest_away=ra,
        )
        proj = (
            predict_dixon_coles_matrix(xg_est["lambda_home"], xg_est["lambda_away"])
            if xg_est
            else {}
        )
        lh = ((ctx or {}).get("lineups") or {}).get("home") or {}
        la = ((ctx or {}).get("lineups") or {}).get("away") or {}
        fmap[eid] = {
            "espn_event_id": (ctx or {}).get("espn_event_id"),
            "lambda_home": proj.get("lambda_home"),
            "lambda_away": proj.get("lambda_away"),
            "model_1": proj.get("model_1"),
            "model_x": proj.get("model_x"),
            "model_2": proj.get("model_2"),
            "rest_diff_days": round(rh - ra, 1) if (rh is not None and ra is not None) else None,
            "lineup_confirmed": bool(lh.get("confirmed") and la.get("confirmed")),
        }
    return fmap


def execute_pipeline(
    requested_mode: str = "auto",
    lookahead_days: int = DEFAULT_LOOKAHEAD_DAYS,
    data_dir: Path = Path(DATA_DIR),
    snapshot_dir: Path = Path(SNAPSHOT_DIR),
    fund_dir: Path = Path(FUNDAMENTALS_CACHE_DIR),
    db_path: Path = Path(SQLITE_DB_PATH),
    reports_dir: Path = Path(REPORTS_DIR),
    docs_dir: Path = Path(DOCS_DIR),
    dry_run: bool = False,
) -> str:
    """运行智能双频全链路任务，返回实际执行的动作标签（'full' / 'sniper' / 'skip'）。"""
    now_cst = datetime.now(CN_TZ)
    plan, sniper_targets = decide_execution_plan(now_cst, snapshot_dir, requested_mode)

    if plan == "skip":
        print(
            f"[智能双频] 北京时间 {now_cst.strftime('%Y-%m-%d %H:%M:%S')} 为非整点脉冲，"
            "且未来临场窗口（T-45m / T-15m）无待开赛核心赛事，1 秒空跳退出。"
        )
        return "skip"

    if plan == "sniper":
        desc = "、".join(
            f"{t['league_name']} {t['home_team']} vs {t['away_team']}({t['_window_reason']}, 距开球{t['_mins_to_ko']}m)"
            for t in sniper_targets
        )
        print(f"[智能双频] 命中 {len(sniper_targets)} 场临场核心赛事，启动秒级专采：{desc}")
    else:
        print(f"[智能双频] 启动整点全量全维采集与赛果回测闭环 | {now_cst.strftime('%Y-%m-%d %H:%M:%S')}")

    # 1. 刷新五大联赛真实 xG 与实时积分榜（6 小时内自动走本地缓存），并幂等预热 SQLite 种子库
    xg_profiles, standings, seed_matches = refresh_macro_fundamentals(cache_dir=fund_dir)
    if not dry_run and seed_matches:
        seeded = seed_historical_season_matches(seed_matches, db_path=db_path)
        if seeded > 0:
            print(f"  - SQLite 历史回测库已新增导入 {seeded} 场五大联赛真实完场样本")

    # 2. 盘口与交易所深度采集
    if plan == "full":
        snapshot = run_oddssafari_collection(
            lookahead_days=lookahead_days,
            data_dir=data_dir,
            snapshot_dir=snapshot_dir,
            dry_run=dry_run,
        )
        run_espn_odds_collection(
            lookahead_days=lookahead_days,
            output_dir=data_dir,
            dry_run=dry_run,
        )
        run_correct_score_collection(
            lookahead_days=lookahead_days,
            output_dir=data_dir,
            dry_run=dry_run,
        )
        try:
            run_nba_collection(
                lookahead_days=lookahead_days,
                data_dir=data_dir,
                fund_dir=fund_dir,
                reports_dir=reports_dir,
                dry_run=dry_run,
            )
        except Exception as exc:
            print(f"[警告] NBA 独立采集异常（不影响足球主流程）: {exc}")
    else:
        snapshot = run_oddssafari_collection(
            lookahead_days=1,
            data_dir=data_dir,
            snapshot_dir=snapshot_dir,
            dry_run=dry_run,
            target_events=sniper_targets,
        )
        run_correct_score_collection(
            lookahead_days=1,
            output_dir=data_dir,
            dry_run=dry_run,
        )

    # 3. 采集 ESPN 单场赛前首发/休息天数与完场红牌结算数据
    espn_contexts = collect_espn_match_contexts(
        lookahead_days=2 if plan == "full" else 1,
        lookback_days=1 if plan == "full" else 0,
        cache_dir=fund_dir,
        only_core=True,
        sniper_window_only=(plan == "sniper"),
    )

    if not dry_run:
        settled = settle_finished_matches(espn_contexts, db_path=db_path)
        if settled > 0:
            print(f"  - SQLite 自动回填结算 {settled} 场新完赛比分与红牌记录")

        fmap = _build_fundamentals_db_map(snapshot, xg_profiles, standings, espn_contexts)
        upserted = upsert_from_snapshot(snapshot, fundamentals_map=fmap, db_path=db_path)
        print(f"  - SQLite 已更新 {upserted} 场待开赛赛事关键帧")

        # 4. 生成升级版双标尺 Markdown 整理稿与 docs/index.html 交互看板
        run_brief_generation(
            data_dir=data_dir,
            snapshot_dir=snapshot_dir,
            reports_dir=reports_dir,
            fund_dir=fund_dir,
            db_path=db_path,
            docs_dir=docs_dir,
        )

    return plan


def main() -> None:
    os.chdir(Path(__file__).resolve().parent)
    parser = argparse.ArgumentParser(description="足球盘口与全维预测资料智能双频总编排入口")
    parser.add_argument(
        "--mode",
        choices=("auto", "full", "sniper"),
        default="auto",
        help="运行模式：auto（整点全量+非整点临场专采）、full（强制全量）、sniper（仅临场专采）",
    )
    parser.add_argument("--days", type=int, default=DEFAULT_LOOKAHEAD_DAYS)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()
    execute_pipeline(
        requested_mode=args.mode,
        lookahead_days=args.days,
        dry_run=args.dry_run,
    )


if __name__ == "__main__":
    main()
