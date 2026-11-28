"""SQLite 单场生命周期特征库与赛后红牌脱敏回测引擎。

基于 Python 标准库 sqlite3 构建 data/football_history.db，永久沉淀：
1. 关键时间点盘口帧：初盘（Opening） -> 首发前盘口（T-60m） -> 临场收盘盘口（Closing）；
2. 赛前基本面与双泊松期望进球（xG / lambda）快照；
3. 完场半全场比分、进球总数、双方进球结果及红牌精确发生分钟数；
4. 历史同形态胜率检索：自动按联赛层级、实力区间（去水主胜概率带）与变盘方向检索历史完场样本，
   并默认隔离早早红牌局（is_early_red_tainted = 1），输出真实的 11v11 历史打出率与收盘一致率（CLV）。
"""

from __future__ import annotations

import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from config import CORE_LEAGUE_NAMES, SQLITE_DB_PATH
from fetch_fundamentals import canonical_team_name, teams_match
from odds_math import remove_margin_power, summarize_1x2_consensus

CN_TZ = timezone(timedelta(hours=8))

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS matches_archive (
    match_key TEXT PRIMARY KEY,
    source TEXT NOT NULL DEFAULT 'live_tracker',
    match_date TEXT NOT NULL,
    kickoff_cst TEXT,
    league_name TEXT NOT NULL,
    league_tier TEXT NOT NULL DEFAULT 'core',
    home_team TEXT NOT NULL,
    away_team TEXT NOT NULL,
    home_canon TEXT NOT NULL,
    away_canon TEXT NOT NULL,
    oddssafari_id TEXT,
    espn_id TEXT,

    -- 初盘关键帧（首次入库锁定，后续更新不覆盖）
    open_recorded_cst TEXT,
    open_fair_1 REAL,
    open_fair_x REAL,
    open_fair_2 REAL,
    open_b365_1 REAL,
    open_b365_x REAL,
    open_b365_2 REAL,
    open_ah_line TEXT,
    open_ou_line TEXT,

    -- 首发公布前关键帧（距开球 > 60 分钟的最后一帧）
    prelineup_fair_1 REAL,
    prelineup_fair_x REAL,
    prelineup_fair_2 REAL,
    prelineup_ah_line TEXT,

    -- 最新/收盘关键帧（随临场采集持续刷新至开赛前）
    close_recorded_cst TEXT,
    close_fair_1 REAL,
    close_fair_x REAL,
    close_fair_2 REAL,
    close_b365_1 REAL,
    close_b365_x REAL,
    close_b365_2 REAL,
    close_ah_line TEXT,
    close_ou_line TEXT,

    -- 变盘特征向量（close_fair_1 - open_fair_1）
    prob_shift_1 REAL,
    prob_shift_2 REAL,
    move_trend TEXT,
    ah_line_delta REAL,

    -- 赛前基本面与模型期望
    home_xg REAL,
    away_xg REAL,
    model_1 REAL,
    model_x REAL,
    model_2 REAL,
    rest_diff_days REAL,
    lineup_confirmed INTEGER DEFAULT 0,

    -- 完场结算与早红牌防污染字段
    status TEXT NOT NULL DEFAULT 'upcoming',
    ht_home INTEGER,
    ht_away INTEGER,
    ft_home INTEGER,
    ft_away INTEGER,
    result_1x2 TEXT,
    total_goals INTEGER,
    btts_hit INTEGER,
    home_red_cards INTEGER DEFAULT 0,
    away_red_cards INTEGER DEFAULT 0,
    earliest_red_minute INTEGER,
    is_early_red_tainted INTEGER DEFAULT 0,
    settled_at_cst TEXT
);

CREATE INDEX IF NOT EXISTS idx_archive_status_date ON matches_archive(status, match_date);
CREATE INDEX IF NOT EXISTS idx_archive_pattern ON matches_archive(status, league_tier, move_trend, is_early_red_tainted);
"""


def build_match_key(match_date: str, league_name: str, home_team: str, away_team: str) -> str:
    """构造跨数据源稳定的单场比赛主键。"""
    hk = canonical_team_name(home_team)
    ak = canonical_team_name(away_team)
    return f"{match_date[:10]}||{league_name}||{hk}||{ak}"


def _parse_line_float(val: Optional[str]) -> Optional[float]:
    if not val:
        return None
    try:
        return float(str(val).strip())
    except ValueError:
        return None


def classify_move_trend(open_f1: Optional[float], close_f1: Optional[float], ah_delta: Optional[float]) -> str:
    """根据初盘到最新/收盘的去水主胜概率位移与亚盘变线，归类标准变盘形态标签。"""
    # 注意：亚盘数值越负代表主队让球越深（如 -0.50 -> -0.75，delta = -0.25 代表主队升盘强化）
    prob_diff = (close_f1 - open_f1) if (open_f1 is not None and close_f1 is not None) else 0.0
    if prob_diff >= 0.025 or (ah_delta is not None and ah_delta <= -0.20):
        return "home_strengthen"  # 市场显著强化主队方向
    if prob_diff <= -0.025 or (ah_delta is not None and ah_delta >= 0.20):
        return "away_strengthen"  # 市场显著强化客队方向
    return "stable"               # 盘口结构整体平稳


def init_db(db_path: Path = Path(SQLITE_DB_PATH)) -> sqlite3.Connection:
    """初始化并打开 SQLite 历史特征库连接。"""
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    conn.executescript(SCHEMA_SQL)
    conn.commit()
    return conn


def seed_historical_season_matches(
    seed_matches: List[Dict[str, Any]],
    db_path: Path = Path(SQLITE_DB_PATH),
) -> int:
    """将五大联赛本赛季真实完场数据（含初盘/收盘赔率与红牌）幂等导入 SQLite 供即时回测。"""
    if not seed_matches:
        return 0

    conn = init_db(db_path)
    inserted = 0
    now_str = datetime.now(CN_TZ).strftime("%Y-%m-%d %H:%M:%S")

    try:
        for m in seed_matches:
            o1, ox, o2 = m.get("open_1"), m.get("open_x"), m.get("open_2")
            c1, cx, c2 = m.get("close_1"), m.get("close_x"), m.get("close_2")
            if not (o1 and ox and o2 and c1 and cx and c2):
                continue

            open_fair = remove_margin_power((o1, ox, o2))
            close_fair = remove_margin_power((c1, cx, c2))
            if not open_fair or not close_fair:
                continue

            mkey = build_match_key(m["date"], m["league_name"], m["home_team"], m["away_team"])
            existing = conn.execute(
                "SELECT match_key FROM matches_archive WHERE match_key = ?", (mkey,)
            ).fetchone()
            if existing:
                continue

            o_ah = _parse_line_float(m.get("open_ah_line"))
            c_ah = _parse_line_float(m.get("close_ah_line"))
            ah_delta = round(c_ah - o_ah, 2) if (o_ah is not None and c_ah is not None) else 0.0
            p_shift_1 = round(close_fair[0] - open_fair[0], 4)
            p_shift_2 = round(close_fair[2] - open_fair[2], 4)
            trend = classify_move_trend(open_fair[0], close_fair[0], ah_delta)

            fth, fta = int(m["ft_home"]), int(m["ft_away"])
            res_1x2 = "1" if fth > fta else ("X" if fth == fta else "2")
            hr = int(m.get("home_red_cards") or 0)
            ar = int(m.get("away_red_cards") or 0)
            # 历史汇总 CSV 无精确红牌分钟，保守起见凡出现红牌的场次均标为红牌干扰样本，确保 11v11 统计绝对纯净
            tainted = 1 if (hr + ar) > 0 else 0

            conn.execute(
                """
                INSERT INTO matches_archive (
                    match_key, source, match_date, kickoff_cst, league_name, league_tier,
                    home_team, away_team, home_canon, away_canon,
                    open_fair_1, open_fair_x, open_fair_2, open_b365_1, open_b365_x, open_b365_2, open_ah_line,
                    close_fair_1, close_fair_x, close_fair_2, close_b365_1, close_b365_x, close_b365_2, close_ah_line,
                    prob_shift_1, prob_shift_2, move_trend, ah_line_delta,
                    home_xg, away_xg,
                    status, ht_home, ht_away, ft_home, ft_away, result_1x2, total_goals, btts_hit,
                    home_red_cards, away_red_cards, is_early_red_tainted, settled_at_cst
                ) VALUES (
                    ?, 'football_data_seed', ?, ?, ?, 'core',
                    ?, ?, ?, ?,
                    ?, ?, ?, ?, ?, ?, ?,
                    ?, ?, ?, ?, ?, ?, ?,
                    ?, ?, ?, ?,
                    ?, ?,
                    'finished', ?, ?, ?, ?, ?, ?, ?,
                    ?, ?, ?, ?
                )
                """,
                (
                    mkey,
                    m["date"],
                    f"{m['date']} 00:00",
                    m["league_name"],
                    m["home_team"],
                    m["away_team"],
                    canonical_team_name(m["home_team"]),
                    canonical_team_name(m["away_team"]),
                    round(open_fair[0], 4),
                    round(open_fair[1], 4),
                    round(open_fair[2], 4),
                    o1,
                    ox,
                    o2,
                    m.get("open_ah_line", ""),
                    round(close_fair[0], 4),
                    round(close_fair[1], 4),
                    round(close_fair[2], 4),
                    c1,
                    cx,
                    c2,
                    m.get("close_ah_line", ""),
                    p_shift_1,
                    p_shift_2,
                    trend,
                    ah_delta,
                    m.get("home_xg"),
                    m.get("away_xg"),
                    m.get("ht_home"),
                    m.get("ht_away"),
                    fth,
                    fta,
                    res_1x2,
                    fth + fta,
                    1 if (fth >= 1 and fta >= 1) else 0,
                    hr,
                    ar,
                    tainted,
                    now_str,
                ),
            )
            inserted += 1
        conn.commit()
    finally:
        conn.close()
    return inserted


def upsert_from_snapshot(
    snapshot: Dict[str, Any],
    fundamentals_map: Optional[Dict[str, Dict[str, Any]]] = None,
    db_path: Path = Path(SQLITE_DB_PATH),
) -> int:
    """将一轮 OddsSafari 快照与赛前模型评估写入或更新至 SQLite 生命周期档案。"""
    matches = snapshot.get("matches") or []
    if not matches:
        return 0

    recorded_cst = str(snapshot.get("fetched_end_cst") or datetime.now(CN_TZ).strftime("%Y-%m-%d %H:%M:%S"))
    try:
        rec_dt = datetime.strptime(recorded_cst, "%Y-%m-%d %H:%M:%S").replace(tzinfo=CN_TZ)
    except ValueError:
        rec_dt = datetime.now(CN_TZ)

    fmap = fundamentals_map or {}
    conn = init_db(db_path)
    updated_count = 0

    try:
        for m in matches:
            ko_str = str(m.get("kickoff_cst") or "")
            if len(ko_str) < 10:
                continue
            match_date = ko_str[:10]
            lg_name = str(m.get("league_name") or "")
            lg_tier = "core" if lg_name in CORE_LEAGUE_NAMES else "basic"
            home_t = str(m.get("home_team") or "")
            away_t = str(m.get("away_team") or "")
            mkey = build_match_key(match_date, lg_name, home_t, away_t)

            m1 = (m.get("markets") or {}).get("1x2") or {}
            mah = (m.get("markets") or {}).get("ah") or {}
            mou = (m.get("markets") or {}).get("ou") or {}
            bks_1x2 = m1.get("bookmakers") or {}
            cons = m1.get("consensus") or summarize_1x2_consensus(bks_1x2)
            if not cons:
                continue

            b365 = bks_1x2.get("Bet365") or {}
            f1, fx, f2 = cons["fair_1"], cons["fair_x"], cons["fair_2"]
            ah_line = str(mah.get("main_line") or "")
            ou_line = str(mou.get("main_line") or "")

            # 计算当前距离开球的分钟数，用于判断是否更新 prelineup 关键帧
            mins_to_ko = 999.0
            try:
                ko_dt = datetime.strptime(ko_str, "%Y-%m-%d %H:%M").replace(tzinfo=CN_TZ)
                mins_to_ko = (ko_dt - rec_dt).total_seconds() / 60.0
            except ValueError:
                pass

            # 已开球超过 5 分钟的比赛不再覆盖赛前收盘盘口
            if mins_to_ko < -5.0:
                continue

            f_ctx = fmap.get(str(m.get("event_id") or "")) or {}
            existing = conn.execute(
                "SELECT * FROM matches_archive WHERE match_key = ?", (mkey,)
            ).fetchone()

            if existing is None:
                conn.execute(
                    """
                    INSERT INTO matches_archive (
                        match_key, source, match_date, kickoff_cst, league_name, league_tier,
                        home_team, away_team, home_canon, away_canon, oddssafari_id, espn_id,
                        open_recorded_cst, open_fair_1, open_fair_x, open_fair_2,
                        open_b365_1, open_b365_x, open_b365_2, open_ah_line, open_ou_line,
                        prelineup_fair_1, prelineup_fair_x, prelineup_fair_2, prelineup_ah_line,
                        close_recorded_cst, close_fair_1, close_fair_x, close_fair_2,
                        close_b365_1, close_b365_x, close_b365_2, close_ah_line, close_ou_line,
                        prob_shift_1, prob_shift_2, move_trend, ah_line_delta,
                        home_xg, away_xg, model_1, model_x, model_2, rest_diff_days, lineup_confirmed,
                        status
                    ) VALUES (
                        ?, 'live_tracker', ?, ?, ?, ?,
                        ?, ?, ?, ?, ?, ?,
                        ?, ?, ?, ?,
                        ?, ?, ?, ?, ?,
                        ?, ?, ?, ?,
                        ?, ?, ?, ?,
                        ?, ?, ?, ?, ?,
                        0.0, 0.0, 'stable', 0.0,
                        ?, ?, ?, ?, ?, ?, ?,
                        'upcoming'
                    )
                    """,
                    (
                        mkey,
                        match_date,
                        ko_str,
                        lg_name,
                        lg_tier,
                        home_t,
                        away_t,
                        canonical_team_name(home_t),
                        canonical_team_name(away_t),
                        str(m.get("event_id") or ""),
                        f_ctx.get("espn_event_id"),
                        recorded_cst,
                        f1,
                        fx,
                        f2,
                        b365.get("1"),
                        b365.get("X"),
                        b365.get("2"),
                        ah_line,
                        ou_line,
                        f1,
                        fx,
                        f2,
                        ah_line,
                        recorded_cst,
                        f1,
                        fx,
                        f2,
                        b365.get("1"),
                        b365.get("X"),
                        b365.get("2"),
                        ah_line,
                        ou_line,
                        f_ctx.get("lambda_home"),
                        f_ctx.get("lambda_away"),
                        f_ctx.get("model_1"),
                        f_ctx.get("model_x"),
                        f_ctx.get("model_2"),
                        f_ctx.get("rest_diff_days"),
                        1 if f_ctx.get("lineup_confirmed") else 0,
                    ),
                )
            else:
                open_f1 = existing["open_fair_1"] if existing["open_fair_1"] is not None else f1
                open_f2 = existing["open_fair_2"] if existing["open_fair_2"] is not None else f2
                o_ah = _parse_line_float(existing["open_ah_line"])
                c_ah = _parse_line_float(ah_line)
                ah_delta = round(c_ah - o_ah, 2) if (o_ah is not None and c_ah is not None) else 0.0
                p_shift_1 = round(f1 - open_f1, 4)
                p_shift_2 = round(f2 - open_f2, 4)
                trend = classify_move_trend(open_f1, f1, ah_delta)

                pre_f1 = f1 if mins_to_ko >= 60.0 else existing["prelineup_fair_1"]
                pre_fx = fx if mins_to_ko >= 60.0 else existing["prelineup_fair_x"]
                pre_f2 = f2 if mins_to_ko >= 60.0 else existing["prelineup_fair_2"]
                pre_ah = ah_line if mins_to_ko >= 60.0 else existing["prelineup_ah_line"]

                conn.execute(
                    """
                    UPDATE matches_archive SET
                        oddssafari_id = COALESCE(?, oddssafari_id),
                        espn_id = COALESCE(?, espn_id),
                        prelineup_fair_1 = ?, prelineup_fair_x = ?, prelineup_fair_2 = ?, prelineup_ah_line = ?,
                        close_recorded_cst = ?, close_fair_1 = ?, close_fair_x = ?, close_fair_2 = ?,
                        close_b365_1 = COALESCE(?, close_b365_1),
                        close_b365_x = COALESCE(?, close_b365_x),
                        close_b365_2 = COALESCE(?, close_b365_2),
                        close_ah_line = CASE WHEN ? != '' THEN ? ELSE close_ah_line END,
                        close_ou_line = CASE WHEN ? != '' THEN ? ELSE close_ou_line END,
                        prob_shift_1 = ?, prob_shift_2 = ?, move_trend = ?, ah_line_delta = ?,
                        home_xg = COALESCE(?, home_xg),
                        away_xg = COALESCE(?, away_xg),
                        model_1 = COALESCE(?, model_1),
                        model_x = COALESCE(?, model_x),
                        model_2 = COALESCE(?, model_2),
                        rest_diff_days = COALESCE(?, rest_diff_days),
                        lineup_confirmed = MAX(lineup_confirmed, ?)
                    WHERE match_key = ?
                    """,
                    (
                        str(m.get("event_id") or ""),
                        f_ctx.get("espn_event_id"),
                        pre_f1,
                        pre_fx,
                        pre_f2,
                        pre_ah,
                        recorded_cst,
                        f1,
                        fx,
                        f2,
                        b365.get("1"),
                        b365.get("X"),
                        b365.get("2"),
                        ah_line,
                        ah_line,
                        ou_line,
                        ou_line,
                        p_shift_1,
                        p_shift_2,
                        trend,
                        ah_delta,
                        f_ctx.get("lambda_home"),
                        f_ctx.get("lambda_away"),
                        f_ctx.get("model_1"),
                        f_ctx.get("model_x"),
                        f_ctx.get("model_2"),
                        f_ctx.get("rest_diff_days"),
                        1 if f_ctx.get("lineup_confirmed") else 0,
                        mkey,
                    ),
                )
            updated_count += 1
        conn.commit()
    finally:
        conn.close()
    return updated_count


def settle_finished_matches(
    espn_contexts: Dict[str, Dict[str, Any]],
    db_path: Path = Path(SQLITE_DB_PATH),
) -> int:
    """用 ESPN 已完赛上下文自动回填 SQLite 中待结算比赛的半全场比分与早红牌污染标记。"""
    if not espn_contexts:
        return 0

    conn = init_db(db_path)
    settled_count = 0
    now_str = datetime.now(CN_TZ).strftime("%Y-%m-%d %H:%M:%S")

    try:
        pending = conn.execute(
            "SELECT match_key, match_date, league_name, home_team, away_team, espn_id FROM matches_archive WHERE status = 'upcoming'"
        ).fetchall()
        if not pending:
            return 0

        post_contexts = [ctx for ctx in espn_contexts.values() if ctx.get("state") == "post"]
        for row in pending:
            matched_ctx: Optional[Dict[str, Any]] = None
            if row["espn_id"] and row["espn_id"] in espn_contexts:
                cand = espn_contexts[row["espn_id"]]
                if cand.get("state") == "post":
                    matched_ctx = cand

            if matched_ctx is None:
                for ctx in post_contexts:
                    if ctx.get("league_name") != row["league_name"]:
                        continue
                    ko_date = str(ctx.get("kickoff_cst") or "")[:10]
                    if ko_date and abs(
                        (datetime.strptime(ko_date, "%Y-%m-%d") - datetime.strptime(row["match_date"], "%Y-%m-%d")).days
                    ) > 1:
                        continue
                    th = ((ctx.get("teams") or {}).get("home") or {}).get("team_name") or ""
                    ta = ((ctx.get("teams") or {}).get("away") or {}).get("team_name") or ""
                    if teams_match(row["home_team"], th) and teams_match(row["away_team"], ta):
                        matched_ctx = ctx
                        break

            if matched_ctx is None:
                continue

            th_meta = (matched_ctx.get("teams") or {}).get("home") or {}
            ta_meta = (matched_ctx.get("teams") or {}).get("away") or {}
            fth = th_meta.get("ft_score")
            fta = ta_meta.get("ft_score")
            if fth is None or fta is None:
                continue

            res_1x2 = "1" if fth > fta else ("X" if fth == fta else "2")
            earliest_red = matched_ctx.get("earliest_red_minute")
            tainted = 1 if matched_ctx.get("is_early_red_tainted") else 0

            conn.execute(
                """
                UPDATE matches_archive SET
                    espn_id = COALESCE(?, espn_id),
                    status = 'finished',
                    ht_home = ?, ht_away = ?,
                    ft_home = ?, ft_away = ?,
                    result_1x2 = ?,
                    total_goals = ?,
                    btts_hit = ?,
                    home_red_cards = ?,
                    away_red_cards = ?,
                    earliest_red_minute = ?,
                    is_early_red_tainted = ?,
                    settled_at_cst = ?
                WHERE match_key = ?
                """,
                (
                    matched_ctx.get("espn_event_id"),
                    th_meta.get("ht_score"),
                    ta_meta.get("ht_score"),
                    fth,
                    fta,
                    res_1x2,
                    fth + fta,
                    1 if (fth >= 1 and fta >= 1) else 0,
                    int(matched_ctx.get("home_red_cards") or 0),
                    int(matched_ctx.get("away_red_cards") or 0),
                    earliest_red,
                    tainted,
                    now_str,
                    row["match_key"],
                ),
            )
            settled_count += 1
        conn.commit()
    finally:
        conn.close()
    return settled_count


def query_similar_pattern_stats(
    close_fair_1: float,
    move_trend: str,
    league_tier: str = "core",
    prob_band: float = 0.075,
    min_samples: int = 5,
    db_path: Path = Path(SQLITE_DB_PATH),
) -> Optional[Dict[str, Any]]:
    """查询历史同实力带（收盘主胜去水概率 ±7.5%）且同变盘方向下的完场真实打出率（自动剔除红牌污染局）。"""
    if not db_path.exists():
        return None

    conn = init_db(db_path)
    try:
        rows = conn.execute(
            """
            SELECT result_1x2, total_goals, btts_hit, is_early_red_tainted
            FROM matches_archive
            WHERE status = 'finished'
              AND league_tier = ?
              AND move_trend = ?
              AND close_fair_1 BETWEEN ? AND ?
            """,
            (league_tier, move_trend, max(0.01, close_fair_1 - prob_band), min(0.99, close_fair_1 + prob_band)),
        ).fetchall()
    finally:
        conn.close()

    clean_rows = [r for r in rows if int(r["is_early_red_tainted"] or 0) == 0]
    excluded_reds = len(rows) - len(clean_rows)
    n = len(clean_rows)
    if n < min_samples:
        return None

    w1 = sum(1 for r in clean_rows if r["result_1x2"] == "1")
    wx = sum(1 for r in clean_rows if r["result_1x2"] == "X")
    w2 = sum(1 for r in clean_rows if r["result_1x2"] == "2")
    over25 = sum(1 for r in clean_rows if int(r["total_goals"] or 0) >= 3)
    btts = sum(1 for r in clean_rows if int(r["btts_hit"] or 0) == 1)

    trend_label_map = {
        "home_strengthen": "主队强化变盘",
        "away_strengthen": "客队强化变盘",
        "stable": "盘口平稳结构",
    }
    return {
        "sample_size": n,
        "excluded_red_card_matches": excluded_reds,
        "trend_code": move_trend,
        "trend_label": trend_label_map.get(move_trend, move_trend),
        "prob_band_desc": f"{max(0, (close_fair_1 - prob_band) * 100):.0f}%~{min(100, (close_fair_1 + prob_band) * 100):.0f}%",
        "win_1_rate": round(w1 / n, 4),
        "draw_rate": round(wx / n, 4),
        "win_2_rate": round(w2 / n, 4),
        "over25_rate": round(over25 / n, 4),
        "btts_rate": round(btts / n, 4),
    }


def get_archive_overview_stats(db_path: Path = Path(SQLITE_DB_PATH)) -> Dict[str, int]:
    """统计 SQLite 历史回测库当前的样本总规模，供整理稿与前端看板展示。"""
    if not db_path.exists():
        return {"total": 0, "finished": 0, "clean_finished": 0, "upcoming": 0}
    conn = init_db(db_path)
    try:
        row = conn.execute(
            """
            SELECT
                COUNT(*) AS total,
                SUM(CASE WHEN status = 'finished' THEN 1 ELSE 0 END) AS finished,
                SUM(CASE WHEN status = 'finished' AND is_early_red_tainted = 0 THEN 1 ELSE 0 END) AS clean_finished,
                SUM(CASE WHEN status = 'upcoming' THEN 1 ELSE 0 END) AS upcoming
            FROM matches_archive
            """
        ).fetchone()
        return {
            "total": int(row["total"] or 0),
            "finished": int(row["finished"] or 0),
            "clean_finished": int(row["clean_finished"] or 0),
            "upcoming": int(row["upcoming"] or 0),
        }
    finally:
        conn.close()
