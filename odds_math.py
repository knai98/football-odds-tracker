"""足球盘口量化去水、机构分歧度与修正式双泊松基准模型模块。

纯 Python 标准库 math 实现，零第三方依赖：
1. 幂次法（Power Method）与比例法赔率去水，消除博彩公司抽水（Overround）与长赔偏差；
2. 多公司去水共识概率、离散标准差与极值领跌公司提取；
3. Dixon-Coles 低比分相关性修正双泊松模型（推导理论胜平负、大 2.5 球、BTTS 与热门波胆概率）；
4. 基本面模型标尺与市场共识标尺的客观偏差审计（严守“不做主观投注推荐”原则）。
"""

from __future__ import annotations

import math
from typing import Any, Dict, List, Optional, Sequence, Tuple

from config import DIVERGENCE_ALERT_THRESHOLD


def remove_margin_proportional(odds_list: Sequence[float]) -> Optional[List[float]]:
    """使用经典比例法去除赔率抽水，返回归一化真实隐含概率列表。"""
    if not odds_list or any(o is None or o <= 1.0 for o in odds_list):
        return None
    inv = [1.0 / float(o) for o in odds_list]
    overround = sum(inv)
    if overround <= 0:
        return None
    return [p / overround for p in inv]


def remove_margin_power(odds_list: Sequence[float]) -> Optional[List[float]]:
    """使用幂次去水法（Power Method）计算真实隐含概率。

    相比简单比例法，幂次法对高赔端（长赔偏差 Favorite-Longshot Bias）分配更大去水权重，
    更贴近真实市场定价结构：求解指数 k > 0 使得 sum((1 / o_i)^k) == 1。

    Args:
        odds_list: 同一市场互斥完备结果集的十进制欧赔序列（均须 > 1.0）。

    Returns:
        和为 1.0 的去水真实概率列表；输入非法时返回 None。
    """
    if not odds_list or any(o is None or o <= 1.0 for o in odds_list):
        return None

    inv = [1.0 / float(o) for o in odds_list]
    overround = sum(inv)
    if overround <= 0:
        return None
    if abs(overround - 1.0) < 1e-7:
        return inv

    # 二分求解单调递减函数 f(k) = sum(inv_i ^ k) - 1 = 0
    low, high = 0.05, 5.0
    if overround < 1.0:
        # 罕见套利盘（返还率 > 100%），指数 k < 1
        low, high = 0.05, 1.0
    else:
        low, high = 1.0, 5.0
        while sum(p ** high for p in inv) > 1.0 and high < 50.0:
            high *= 2.0

    for _ in range(32):
        mid = 0.5 * (low + high)
        val = sum(p ** mid for p in inv)
        if val > 1.0:
            low = mid
        else:
            high = mid

    k = 0.5 * (low + high)
    probs = [p ** k for p in inv]
    total = sum(probs)
    return [p / total for p in probs] if total > 0 else remove_margin_proportional(odds_list)


def compute_overround_margin(odds_list: Sequence[float]) -> Optional[float]:
    """计算市场抽水超额比例（Overround - 1.0），例如 1.054 返回 0.054 (5.4%)。"""
    if not odds_list or any(o is None or o <= 1.0 for o in odds_list):
        return None
    return round(sum(1.0 / float(o) for o in odds_list) - 1.0, 4)


def summarize_1x2_consensus(bookmakers: Dict[str, Dict[str, float]]) -> Dict[str, Any]:
    """汇总多家博彩公司的 1X2 报价，计算去水共识概率、离散标准差与最低赔领防公司。"""
    if not bookmakers:
        return {}

    p1_list: List[float] = []
    px_list: List[float] = []
    p2_list: List[float] = []
    margins: List[float] = []
    min_track: Dict[str, Tuple[float, str]] = {}

    for bk_name, quotes in sorted(bookmakers.items()):
        o1 = quotes.get("1")
        ox = quotes.get("X")
        o2 = quotes.get("2")
        if not (o1 and ox and o2) or min(o1, ox, o2) <= 1.0:
            continue
        fair = remove_margin_power((o1, ox, o2))
        margin = compute_overround_margin((o1, ox, o2))
        if not fair:
            continue
        p1_list.append(fair[0])
        px_list.append(fair[1])
        p2_list.append(fair[2])
        if margin is not None:
            margins.append(margin)

        for code, val in (("1", o1), ("X", ox), ("2", o2)):
            if code not in min_track or val < min_track[code][0]:
                min_track[code] = (val, bk_name)

    n = len(p1_list)
    if n == 0:
        return {}

    mean_1 = sum(p1_list) / n
    mean_x = sum(px_list) / n
    mean_2 = sum(p2_list) / n
    tot = mean_1 + mean_x + mean_2
    mean_1, mean_x, mean_2 = mean_1 / tot, mean_x / tot, mean_2 / tot

    def _std(vals: List[float], m: float) -> float:
        if len(vals) < 2:
            return 0.0
        return math.sqrt(sum((v - m) ** 2 for v in vals) / len(vals))

    return {
        "count": n,
        "fair_1": round(mean_1, 4),
        "fair_x": round(mean_x, 4),
        "fair_2": round(mean_2, 4),
        "fair_odds_1": round(1.0 / mean_1, 2) if mean_1 > 0 else None,
        "fair_odds_x": round(1.0 / mean_x, 2) if mean_x > 0 else None,
        "fair_odds_2": round(1.0 / mean_2, 2) if mean_2 > 0 else None,
        "std_1": round(_std(p1_list, mean_1), 4),
        "std_x": round(_std(px_list, mean_x), 4),
        "std_2": round(_std(p2_list, mean_2), 4),
        "avg_margin": round(sum(margins) / len(margins), 4) if margins else None,
        "lowest_1": {"odds": min_track["1"][0], "bookmaker": min_track["1"][1]} if "1" in min_track else None,
        "lowest_x": {"odds": min_track["X"][0], "bookmaker": min_track["X"][1]} if "X" in min_track else None,
        "lowest_2": {"odds": min_track["2"][0], "bookmaker": min_track["2"][1]} if "2" in min_track else None,
    }


def summarize_two_way_consensus(
    bookmakers: Dict[str, Dict[str, float]],
    key_a: str,
    key_b: str,
) -> Dict[str, Any]:
    """汇总双边市场（亚盘 home/away 或大小球 over/under）的多公司去水真实概率与平均抽水。"""
    if not bookmakers:
        return {}

    pa_list: List[float] = []
    pb_list: List[float] = []
    margins: List[float] = []

    for _, quotes in sorted(bookmakers.items()):
        oa = quotes.get(key_a)
        ob = quotes.get(key_b)
        if not (oa and ob) or min(oa, ob) <= 1.0:
            continue
        fair = remove_margin_power((oa, ob))
        margin = compute_overround_margin((oa, ob))
        if not fair:
            continue
        pa_list.append(fair[0])
        pb_list.append(fair[1])
        if margin is not None:
            margins.append(margin)

    n = len(pa_list)
    if n == 0:
        return {}
    ma = sum(pa_list) / n
    mb = 1.0 - ma
    return {
        "count": n,
        f"fair_{key_a}": round(ma, 4),
        f"fair_{key_b}": round(mb, 4),
        "avg_margin": round(sum(margins) / len(margins), 4) if margins else None,
    }


def _poisson_pmf(k: int, lam: float) -> float:
    """计算标准泊松分布概率 P(X = k)。"""
    if lam <= 0:
        return 1.0 if k == 0 else 0.0
    return math.exp(-lam) * (lam ** k) / math.factorial(k)


def _dixon_coles_tau(h: int, a: int, lam_h: float, lam_a: float, rho: float) -> float:
    """Dixon-Coles (1997) 低比分（0-0, 1-0, 0-1, 1-1）相关性修正因子。"""
    if h == 0 and a == 0:
        return max(0.0, 1.0 - lam_h * lam_a * rho)
    if h == 0 and a == 1:
        return max(0.0, 1.0 + lam_h * rho)
    if h == 1 and a == 0:
        return max(0.0, 1.0 + lam_a * rho)
    if h == 1 and a == 1:
        return max(0.0, 1.0 - rho)
    return 1.0


def predict_dixon_coles_matrix(
    lambda_home: float,
    lambda_away: float,
    rho: float = -0.09,
    max_goals: int = 8,
) -> Dict[str, Any]:
    """基于主客队期望进球数推导修正式双泊松比分概率矩阵及各市场基准概率。

    Args:
        lambda_home: 主队期望进球数（由 xG 或主客场攻防均值估算）。
        lambda_away: 客队期望进球数。
        rho: Dixon-Coles 低比分平局修正系数（足球实证常取 -0.08 ~ -0.11，增加 0-0 与 1-1 比重）。
        max_goals: 单队最大进球截断上限。

    Returns:
        包含胜平负、大 2.5 球、双方进球（BTTS）及 Top 5 比分概率的字典。
    """
    lh = max(0.15, min(float(lambda_home), 5.0))
    la = max(0.15, min(float(lambda_away), 5.0))

    raw_grid: Dict[Tuple[int, int], float] = {}
    total_mass = 0.0
    for h in range(max_goals + 1):
        ph = _poisson_pmf(h, lh)
        for a in range(max_goals + 1):
            pa = _poisson_pmf(a, la)
            tau = _dixon_coles_tau(h, a, lh, la, rho)
            prob = ph * pa * tau
            raw_grid[(h, a)] = prob
            total_mass += prob

    if total_mass <= 0:
        return {}

    p_home = 0.0
    p_draw = 0.0
    p_away = 0.0
    p_over_25 = 0.0
    p_btts_yes = 0.0
    score_probs: List[Tuple[float, str]] = []

    for (h, a), raw_p in raw_grid.items():
        p = raw_p / total_mass
        if h > a:
            p_home += p
        elif h == a:
            p_draw += p
        else:
            p_away += p

        if h + a >= 3:
            p_over_25 += p
        if h >= 1 and a >= 1:
            p_btts_yes += p
        if h <= 3 and a <= 3:
            score_probs.append((p, f"{h}-{a}"))

    score_probs.sort(key=lambda x: x[0], reverse=True)
    return {
        "lambda_home": round(lh, 2),
        "lambda_away": round(la, 2),
        "model_1": round(p_home, 4),
        "model_x": round(p_draw, 4),
        "model_2": round(p_away, 4),
        "model_over_25": round(p_over_25, 4),
        "model_under_25": round(1.0 - p_over_25, 4),
        "model_btts_yes": round(p_btts_yes, 4),
        "top_scores": [
            {"score": sc, "prob": round(pr, 4), "fair_odds": round(1.0 / pr, 2) if pr > 0.005 else None}
            for pr, sc in score_probs[:5]
        ],
    }


def evaluate_dual_scale_divergence(
    market_consensus: Dict[str, Any],
    model_proj: Dict[str, Any],
    threshold: float = DIVERGENCE_ALERT_THRESHOLD,
) -> Dict[str, Any]:
    """客观对比市场去水共识概率与基本面模型基准概率，输出分歧雷达（绝不输出投注建议）。"""
    if not market_consensus or not model_proj:
        return {"has_alert": False, "max_abs_diff": 0.0, "notes": []}

    diffs = {
        "主胜": round(market_consensus["fair_1"] - model_proj["model_1"], 4),
        "平局": round(market_consensus["fair_x"] - model_proj["model_x"], 4),
        "客胜": round(market_consensus["fair_2"] - model_proj["model_2"], 4),
    }
    max_side, max_diff = max(diffs.items(), key=lambda kv: abs(kv[1]))
    max_abs = abs(max_diff)
    has_alert = max_abs >= threshold

    notes: List[str] = []
    if has_alert:
        direction_word = "高于" if max_diff > 0 else "低于"
        notes.append(
            f"市场去水{max_side}概率（{market_consensus['fair_1' if max_side == '主胜' else ('fair_x' if max_side == '平局' else 'fair_2')] * 100:.1f}%）"
            f"显著{direction_word}攻防基本面基准（{model_proj['model_1' if max_side == '主胜' else ('model_x' if max_side == '平局' else 'model_2')] * 100:.1f}%）"
            f"达 {max_abs * 100:.1f} 个百分点，请重点核对临场首发轮换、停赛或战意信息差"
        )

    return {
        "has_alert": has_alert,
        "max_side": max_side,
        "max_diff": max_diff,
        "max_abs_diff": round(max_abs, 4),
        "diffs": diffs,
        "notes": notes,
    }
