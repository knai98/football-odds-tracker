"""足球比赛波胆（Correct Score）、挂单流动性深度与双方进球（BTTS）采集脚本（基于 Smarkets 公开接口）。

核心能力：
1. 采集 19 项标准波胆（CORRECT_SCORE）买一（Back）与卖一（Lay）双边报价及最优档可成交本金深度；
2. 零额外事件查询顺带采集双方进球（BTTS Yes/No）双边报价与去水真实概率，与波胆交叉核验；
3. 采集波胆市场累计成交额（Volume GBP），自动评估流动性等级（high / medium / thin 薄单预警），过滤散户薄单假异动；
4. 双输出：保持兼容的宽表 CSV + 富含每个比分挂单深度的 data/latest_smarkets_depth.json。
"""

from __future__ import annotations

import argparse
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
    MAX_RETRIES,
    REQUEST_TIMEOUT_SECONDS,
    SMARKETS_API_BASE,
    SMARKETS_HIGH_STAKE_GBP,
    SMARKETS_LEAGUE_MAP,
    SMARKETS_THIN_STAKE_GBP,
)
from odds_math import remove_margin_power

CN_TZ = timezone(timedelta(hours=8))

# 标准 19 项波胆名称到 CSV 列名的映射
SCORE_NAME_TO_COL: Dict[str, str] = {
    "0 - 0": "score_0_0",
    "1 - 0": "score_1_0",
    "2 - 0": "score_2_0",
    "2 - 1": "score_2_1",
    "3 - 0": "score_3_0",
    "3 - 1": "score_3_1",
    "3 - 2": "score_3_2",
    "1 - 1": "score_1_1",
    "2 - 2": "score_2_2",
    "3 - 3": "score_3_3",
    "0 - 1": "score_0_1",
    "0 - 2": "score_0_2",
    "1 - 2": "score_1_2",
    "0 - 3": "score_0_3",
    "1 - 3": "score_1_3",
    "2 - 3": "score_2_3",
    "any other home win": "score_other_home",
    "any other draw": "score_other_draw",
    "any other away win": "score_other_away",
}

SCORE_COLUMNS: List[str] = list(SCORE_NAME_TO_COL.values())

EXTRA_LIQUIDITY_COLUMNS: List[str] = [
    "cs_volume_gbp",          # 波胆市场累计成交额（GBP）
    "cs_top5_avg_stake_gbp",  # 前 5 热门波胆买一档平均可成交本金（GBP）
    "cs_top5_avg_spread_bps", # 前 5 热门波胆平均买卖价差（基点，100 bps = 1% 隐含概率差）
    "liquidity_tier",         # 流动性分层：high / medium / thin（薄单预警）
    "btts_yes_back",          # 双方进球「是」买一欧赔
    "btts_yes_lay",           # 双方进球「是」卖一欧赔
    "btts_no_back",           # 双方进球「否」买一欧赔
    "btts_no_lay",            # 双方进球「否」卖一欧赔
    "btts_fair_yes_prob",     # 双方进球「是」去水真实概率
]

CSV_HEADERS: List[str] = [
    "recorded_at_cst",
    "league_region",
    "league_name",
    "league_slug",
    "event_id",
    "kickoff_cst",
    "match_status",
    "match_name",
    "provider",
    *SCORE_COLUMNS,
    *EXTRA_LIQUIDITY_COLUMNS,
]


def smarkets_price_to_decimal(price_bps: Any) -> Optional[float]:
    """将 Smarkets 万分比概率报价转换为十进制欧赔（保留 2 位小数）。"""
    if price_bps is None or isinstance(price_bps, bool):
        return None
    try:
        val = float(price_bps)
    except (ValueError, TypeError):
        return None
    if val <= 0 or val > 10000:
        return None
    return round(10000.0 / val, 2)


def smarkets_back_stake_gbp(price_bps: Any, quantity_raw: Any) -> float:
    """将 Smarkets 买一档挂单量（1/10000 GBP 赔付面值）换算为买方可成交本金（GBP）。"""
    try:
        p = float(price_bps)
        q = float(quantity_raw)
    except (TypeError, ValueError):
        return 0.0
    if p <= 0 or q <= 0:
        return 0.0
    payout_gbp = q / 10000.0
    return round(payout_gbp * (p / 10000.0), 2)


def classify_liquidity_tier(avg_stake_gbp: float) -> str:
    """根据热门波胆买一可成交平均本金判定流动性厚度等级。"""
    if avg_stake_gbp >= SMARKETS_HIGH_STAKE_GBP:
        return "high"
    if avg_stake_gbp >= SMARKETS_THIN_STAKE_GBP:
        return "medium"
    return "thin"


def extract_league_slug(full_slug: Optional[str]) -> str:
    """从 Smarkets 的 full_slug（如 /sport/football/england-premier-league/...）提取联赛标识。"""
    if not full_slug:
        return ""
    parts = [p for p in str(full_slug).strip("/").split("/") if p]
    if len(parts) >= 3 and parts[0] == "sport" and parts[1] == "football":
        return parts[2].lower()
    return ""


def normalize_score_column(contract_name: Optional[str]) -> Optional[str]:
    """将 Smarkets 合约名称标准化为对应的波胆 CSV 列名。"""
    if not contract_name:
        return None
    cleaned = " ".join(str(contract_name).strip().lower().split())
    if cleaned in SCORE_NAME_TO_COL:
        return SCORE_NAME_TO_COL[cleaned]
    compact = " ".join(cleaned.replace("-", " - ").split())
    return SCORE_NAME_TO_COL.get(compact)


def format_kickoff_cst(iso_date: Optional[str]) -> str:
    """将 UTC ISO 时间转换为北京时间字符串。"""
    if not iso_date:
        return ""
    try:
        cleaned = iso_date.replace("Z", "+00:00")
        dt = datetime.fromisoformat(cleaned)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(CN_TZ).strftime("%Y-%m-%d %H:%M")
    except ValueError:
        return str(iso_date)


def format_match_status(state: Optional[str]) -> str:
    """转换 Smarkets 赛事状态为中文。"""
    s = str(state or "").lower()
    if s == "upcoming":
        return "未开赛"
    if s == "live":
        return "进行中"
    if s == "ended":
        return "已完赛"
    return s or "未知"


def request_json(url: str) -> Optional[Any]:
    """发送 GET 请求并解析 JSON，内置超时与指数退避重试。"""
    headers = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
            "(KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36"
        ),
        "Accept": "application/json",
    }
    for attempt in range(1, MAX_RETRIES + 2):
        req = urllib.request.Request(url, headers=headers, method="GET")
        try:
            with urllib.request.urlopen(req, timeout=REQUEST_TIMEOUT_SECONDS) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            if 400 <= exc.code < 500 and exc.code != 429:
                print(f"[警告] Smarkets 请求返回 HTTP {exc.code}: {url}", file=sys.stderr)
                return None
            if attempt <= MAX_RETRIES:
                time.sleep(1.5 * attempt)
                continue
            print(f"[警告] Smarkets 请求失败: {exc}", file=sys.stderr)
            return None
        except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as exc:
            if attempt <= MAX_RETRIES:
                time.sleep(1.5 * attempt)
                continue
            print(f"[警告] Smarkets 请求异常: {exc}", file=sys.stderr)
            return None
    return None


def chunk_list(items: List[str], size: int) -> List[List[str]]:
    """将列表按指定大小切分为批次。"""
    return [items[i : i + size] for i in range(0, len(items), size)]


def fetch_target_events(
    lookahead_days: int,
    max_pages: int = 20,
    only_event_ids: Optional[Set[str]] = None,
) -> List[Dict[str, Any]]:
    """分页拉取未来指定天数内属于目标监控联赛的足球比赛。"""
    now_utc = datetime.now(timezone.utc)
    max_utc = (now_utc + timedelta(days=max(0, lookahead_days) + 1)).strftime(
        "%Y-%m-%dT%H:%M:%SZ"
    )
    query = urllib.parse.urlencode(
        [
            ("type", "football_match"),
            ("state", "upcoming"),
            ("state", "live"),
            ("start_datetime_max", max_utc),
            ("limit", "50"),
        ]
    )
    next_url: Optional[str] = f"{SMARKETS_API_BASE}/events/?{query}"

    matched_events: List[Dict[str, Any]] = []
    seen_ids = set()
    page_count = 0

    while next_url and page_count < max_pages:
        payload = request_json(next_url)
        if not isinstance(payload, dict):
            break

        for ev in payload.get("events") or []:
            if not isinstance(ev, dict):
                continue
            ev_id = str(ev.get("id") or "").strip()
            if not ev_id or ev_id in seen_ids:
                continue
            if only_event_ids is not None and ev_id not in only_event_ids:
                continue
            league_slug = extract_league_slug(ev.get("full_slug"))
            if league_slug not in SMARKETS_LEAGUE_MAP:
                continue
            seen_ids.add(ev_id)
            ev["_league_slug"] = league_slug
            matched_events.append(ev)

        if only_event_ids is not None and len(seen_ids) >= len(only_event_ids):
            break
        pagination = payload.get("pagination") or {}
        next_page = pagination.get("next_page")
        next_url = f"{SMARKETS_API_BASE}/events/{next_page}" if next_page else None
        page_count += 1

    return matched_events


def _extract_quote_metrics(quote: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """从单个合约 quote 节点提取 Back 欧赔、Lay 欧赔、买一可成交本金（GBP）及基点价差。"""
    if not isinstance(quote, dict):
        return {"back": None, "lay": None, "back_stake_gbp": 0.0, "spread_bps": None}

    offers = quote.get("offers") or []
    bids = quote.get("bids") or []

    offer_bps = offers[0].get("price") if (offers and isinstance(offers[0], dict)) else None
    offer_qty = offers[0].get("quantity") if (offers and isinstance(offers[0], dict)) else 0
    bid_bps = bids[0].get("price") if (bids and isinstance(bids[0], dict)) else None

    back_dec = smarkets_price_to_decimal(offer_bps)
    lay_dec = smarkets_price_to_decimal(bid_bps)
    stake_gbp = smarkets_back_stake_gbp(offer_bps, offer_qty)

    spread_bps: Optional[float] = None
    if offer_bps is not None and bid_bps is not None:
        try:
            spread_bps = round(max(0.0, float(offer_bps) - float(bid_bps)), 1)
        except (TypeError, ValueError):
            spread_bps = None

    return {
        "back": back_dec,
        "lay": lay_dec,
        "back_stake_gbp": stake_gbp,
        "spread_bps": spread_bps,
    }


def build_correct_score_rows(
    events: List[Dict[str, Any]],
    markets_by_event: Dict[str, str],
    contracts_by_market: Dict[str, List[Dict[str, Any]]],
    quotes_by_contract: Dict[str, Dict[str, Any]],
    recorded_at_cst: str,
    btts_markets_by_event: Optional[Dict[str, str]] = None,
    volumes_by_market: Optional[Dict[str, float]] = None,
    depth_details_out: Optional[Dict[str, Dict[str, Any]]] = None,
) -> List[Dict[str, Any]]:
    """将比赛、波胆市场、BTTS 市场及盘口深度组装为标准化宽表行列表（保持旧签名向后兼容）。"""
    rows: List[Dict[str, Any]] = []
    btts_map = btts_markets_by_event or {}
    vol_map = volumes_by_market or {}

    for ev in events:
        ev_id = str(ev.get("id") or "")
        market_id = markets_by_event.get(ev_id)
        if not market_id:
            continue

        contracts = contracts_by_market.get(market_id) or []
        if not contracts:
            continue

        league_slug = ev.get("_league_slug") or extract_league_slug(ev.get("full_slug"))
        league_meta = SMARKETS_LEAGUE_MAP.get(
            league_slug, {"name": league_slug, "region": "其他"}
        )

        row: Dict[str, Any] = {h: "" for h in CSV_HEADERS}
        match_name = str(ev.get("name") or "").strip()
        kickoff_cst = format_kickoff_cst(ev.get("start_datetime"))
        row.update(
            {
                "recorded_at_cst": recorded_at_cst,
                "league_region": league_meta["region"],
                "league_name": league_meta["name"],
                "league_slug": league_slug,
                "event_id": ev_id,
                "kickoff_cst": kickoff_cst,
                "match_status": format_match_status(ev.get("state")),
                "match_name": match_name,
                "provider": "Smarkets",
            }
        )

        has_any_quote = False
        per_score_depth: Dict[str, Dict[str, Any]] = {}
        ranked_for_liq: List[Tuple[float, float, Optional[float]]] = []

        for contract in contracts:
            if not isinstance(contract, dict):
                continue
            col_name = normalize_score_column(contract.get("name"))
            if not col_name:
                continue
            cid = str(contract.get("id") or "")
            metrics = _extract_quote_metrics(quotes_by_contract.get(cid))
            if metrics["back"] is not None:
                row[col_name] = metrics["back"]
                has_any_quote = True
                per_score_depth[col_name] = metrics
                ranked_for_liq.append((metrics["back"], metrics["back_stake_gbp"], metrics["spread_bps"]))

        if not has_any_quote:
            continue

        # 计算前 5 热门波胆流动性厚度与平均买卖价差
        ranked_for_liq.sort(key=lambda x: x[0])
        top5 = ranked_for_liq[:5]
        avg_stake = round(sum(x[1] for x in top5) / len(top5), 2) if top5 else 0.0
        valid_spreads = [x[2] for x in top5 if x[2] is not None]
        avg_spread = round(sum(valid_spreads) / len(valid_spreads), 1) if valid_spreads else ""
        liq_tier = classify_liquidity_tier(avg_stake)
        vol_gbp = round(vol_map.get(market_id, 0.0), 2)

        row["cs_volume_gbp"] = vol_gbp
        row["cs_top5_avg_stake_gbp"] = avg_stake
        row["cs_top5_avg_spread_bps"] = avg_spread
        row["liquidity_tier"] = liq_tier

        # 提取 BTTS（双方进球）报价并计算去水概率
        btts_mid = btts_map.get(ev_id)
        btts_detail: Dict[str, Any] = {}
        if btts_mid:
            for bc in contracts_by_market.get(btts_mid) or []:
                if not isinstance(bc, dict):
                    continue
                cname = str(bc.get("name") or "").strip().lower()
                bm = _extract_quote_metrics(quotes_by_contract.get(str(bc.get("id") or "")))
                if cname == "yes":
                    row["btts_yes_back"] = "" if bm["back"] is None else bm["back"]
                    row["btts_yes_lay"] = "" if bm["lay"] is None else bm["lay"]
                    btts_detail["yes"] = bm
                elif cname == "no":
                    row["btts_no_back"] = "" if bm["back"] is None else bm["back"]
                    row["btts_no_lay"] = "" if bm["lay"] is None else bm["lay"]
                    btts_detail["no"] = bm

            yb = btts_detail.get("yes", {}).get("back")
            nb = btts_detail.get("no", {}).get("back")
            if yb and nb and min(yb, nb) > 1.0:
                fair_btts = remove_margin_power((yb, nb))
                if fair_btts:
                    row["btts_fair_yes_prob"] = round(fair_btts[0], 4)
                    btts_detail["fair_yes_prob"] = round(fair_btts[0], 4)

        if depth_details_out is not None:
            depth_details_out[ev_id] = {
                "event_id": ev_id,
                "league_name": league_meta["name"],
                "kickoff_cst": kickoff_cst,
                "match_name": match_name,
                "cs_volume_gbp": vol_gbp,
                "cs_top5_avg_stake_gbp": avg_stake,
                "cs_top5_avg_spread_bps": avg_spread if avg_spread != "" else None,
                "liquidity_tier": liq_tier,
                "btts": btts_detail,
                "scores": per_score_depth,
            }

        rows.append(row)

    rows.sort(key=lambda r: (r["league_name"], r["kickoff_cst"], r["event_id"]))
    return rows


def save_rows_to_csv(
    rows: List[Dict[str, Any]],
    output_dir: Path,
    now_cst: datetime,
    depth_details: Optional[Dict[str, Dict[str, Any]]] = None,
) -> Tuple[Path, Path]:
    """将波胆与流动性采集结果追加写入月度文件、覆盖最新快照，并输出 JSON 深度表。"""
    output_dir.mkdir(parents=True, exist_ok=True)
    month_file = output_dir / f"correct_score_{now_cst.strftime('%Y-%m')}.csv"
    latest_file = output_dir / "latest_correct_score.csv"

    # 若旧月度 CSV 表头不含流动性/BTTS 新列，自动平滑升级表头
    if month_file.exists() and month_file.stat().st_size > 0:
        with month_file.open("r", encoding="utf-8-sig", newline="") as f_chk:
            reader = csv.DictReader(f_chk)
            old_fields = reader.fieldnames or []
            if set(old_fields) != set(CSV_HEADERS):
                old_rows = list(reader)
                with month_file.open("w", encoding="utf-8-sig", newline="") as f_upg:
                    upg_w = csv.DictWriter(f_upg, fieldnames=CSV_HEADERS)
                    upg_w.writeheader()
                    for r in old_rows:
                        upg_w.writerow({k: r.get(k, "") for k in CSV_HEADERS})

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

    if depth_details is not None:
        depth_path = output_dir / "latest_smarkets_depth.json"
        # 如果是部分临场更新，先读旧深度表合并
        merged_depth: Dict[str, Any] = {}
        if depth_path.exists():
            try:
                prev_d = json.loads(depth_path.read_text(encoding="utf-8"))
                if isinstance(prev_d, dict) and isinstance(prev_d.get("events"), dict):
                    merged_depth = prev_d["events"]
            except (OSError, json.JSONDecodeError):
                pass
        merged_depth.update(depth_details)
        depth_path.write_text(
            json.dumps(
                {
                    "updated_at_cst": now_cst.strftime("%Y-%m-%d %H:%M:%S"),
                    "events": merged_depth,
                },
                ensure_ascii=False,
                indent=2,
            ),
            encoding="utf-8",
        )

    return month_file, latest_file


def run_correct_score_collection(
    lookahead_days: int = DEFAULT_LOOKAHEAD_DAYS,
    output_dir: Path = Path(DATA_DIR),
    dry_run: bool = False,
    only_event_ids: Optional[Set[str]] = None,
) -> List[Dict[str, Any]]:
    """执行一轮主流联赛波胆、挂单深度与双方进球（BTTS）采集。"""
    now_cst = datetime.now(CN_TZ)
    recorded_at_cst = now_cst.strftime("%Y-%m-%d %H:%M:%S")
    print(f"开始采集足球波胆深度与 BTTS (Smarkets) | 北京时间: {recorded_at_cst}")

    events = fetch_target_events(lookahead_days=lookahead_days, only_event_ids=only_event_ids)
    print(f"  - 命中目标联赛比赛数: {len(events)} 场")
    if not events:
        print("本轮无符合条件的波胆赛事，跳过写入。")
        return []

    markets_by_event: Dict[str, str] = {}
    btts_markets_by_event: Dict[str, str] = {}
    event_ids = [str(ev["id"]) for ev in events]

    for batch in chunk_list(event_ids, 20):
        joined = ",".join(batch)
        md = request_json(f"{SMARKETS_API_BASE}/events/{joined}/markets/")
        if not isinstance(md, dict):
            continue
        for market in md.get("markets") or []:
            if not isinstance(market, dict):
                continue
            mtype = (market.get("market_type") or {}).get("name")
            eid = str(market.get("event_id") or "")
            mid = str(market.get("id") or "")
            if not eid or not mid:
                continue
            if mtype == "CORRECT_SCORE" and eid not in markets_by_event:
                markets_by_event[eid] = mid
            elif mtype == "BTTS" and eid not in btts_markets_by_event:
                btts_markets_by_event[eid] = mid

    all_market_ids = list(markets_by_event.values()) + list(btts_markets_by_event.values())
    print(f"  - 含波胆盘口: {len(markets_by_event)} 场 | 含 BTTS 盘口: {len(btts_markets_by_event)} 场")
    if not markets_by_event:
        return []

    contracts_by_market: Dict[str, List[Dict[str, Any]]] = {}
    quotes_by_contract: Dict[str, Dict[str, Any]] = {}
    volumes_by_market: Dict[str, float] = {}

    for batch in chunk_list(all_market_ids, 20):
        joined = ",".join(batch)
        cd = request_json(f"{SMARKETS_API_BASE}/markets/{joined}/contracts/")
        if isinstance(cd, dict):
            for c in cd.get("contracts") or []:
                if not isinstance(c, dict):
                    continue
                mid = str(c.get("market_id") or "")
                if mid:
                    contracts_by_market.setdefault(mid, []).append(c)

        qd = request_json(f"{SMARKETS_API_BASE}/markets/{joined}/quotes/")
        if isinstance(qd, dict):
            for cid, quote in qd.items():
                if isinstance(quote, dict):
                    quotes_by_contract[str(cid)] = quote

        vd = request_json(f"{SMARKETS_API_BASE}/markets/{joined}/volumes/")
        if isinstance(vd, dict):
            for v in vd.get("volumes") or []:
                if isinstance(v, dict) and v.get("market_id"):
                    try:
                        volumes_by_market[str(v["market_id"])] = float(v.get("volume") or 0.0) / 10000.0
                    except (TypeError, ValueError):
                        pass

    depth_details: Dict[str, Dict[str, Any]] = {}
    rows = build_correct_score_rows(
        events=events,
        markets_by_event=markets_by_event,
        contracts_by_market=contracts_by_market,
        quotes_by_contract=quotes_by_contract,
        recorded_at_cst=recorded_at_cst,
        btts_markets_by_event=btts_markets_by_event,
        volumes_by_market=volumes_by_market,
        depth_details_out=depth_details,
    )

    counts: Dict[str, int] = {}
    for row in rows:
        counts[row["league_name"]] = counts.get(row["league_name"], 0) + 1
    for league_name, cnt in sorted(counts.items()):
        print(f"  - {league_name}: 获取 {cnt} 场波胆+深度记录")
    print(f"Smarkets 采集完成，共获取 {len(rows)} 场有效记录。")

    if dry_run:
        print("已开启 --dry-run，跳过写入文件。")
        return rows

    if rows:
        # 若是临场部分更新，合并进 latest_correct_score.csv 避免冲掉其他场次
        latest_path = output_dir / "latest_correct_score.csv"
        rows_for_latest = rows
        if only_event_ids is not None and latest_path.exists():
            with latest_path.open("r", encoding="utf-8-sig", newline="") as f_old:
                prev_map = {r["event_id"]: r for r in csv.DictReader(f_old) if r.get("event_id")}
            for r in rows:
                prev_map[r["event_id"]] = r
            rows_for_latest = sorted(
                prev_map.values(),
                key=lambda r: (r.get("league_name", ""), r.get("kickoff_cst", ""), r.get("event_id", "")),
            )
            # 先写月度增量 rows，再把合并后的全集写回 latest
            save_rows_to_csv(rows, output_dir, now_cst, depth_details=depth_details)
            with latest_path.open("w", encoding="utf-8-sig", newline="") as f_lat:
                w = csv.DictWriter(f_lat, fieldnames=CSV_HEADERS)
                w.writeheader()
                for r in rows_for_latest:
                    w.writerow({k: r.get(k, "") for k in CSV_HEADERS})
        else:
            month_file, latest_file = save_rows_to_csv(rows, output_dir, now_cst, depth_details=depth_details)
            print(f"已追加写入月度波胆文件: {month_file}")
            print(f"已更新最新波胆快照文件: {latest_file}")

    return rows


def main() -> None:
    parser = argparse.ArgumentParser(description="每小时采集足球波胆（Correct Score）、挂单深度与 BTTS")
    parser.add_argument("--days", type=int, default=DEFAULT_LOOKAHEAD_DAYS)
    parser.add_argument("--output-dir", type=str, default=DATA_DIR)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()
    run_correct_score_collection(args.days, Path(args.output_dir), args.dry_run)


if __name__ == "__main__":
    main()
