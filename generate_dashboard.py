"""零后端静态交互式实时看盘与市场微观异动研判台生成器（输出 docs/index.html）。

特点：
1. 单文件零外部 CDN 依赖（纯内联现代 CSS + 原生 SVG 多窗口走势曲线 + 交互式过滤 JS），本地双击或部署 GitHub Pages 秒开；
2. 全面聚焦高实战含金量的市场微观信号：🔥初盘→临场去水变盘雷达、🎯机构极值领防雷达、✅已出正式 11 人首发；
3. 每场比赛内聚呈现：去水市场共识演化、15 家博彩公司临场全表、Smarkets 波胆双边价差与挂单本金厚度、BTTS 概率、
   纯客观基本面（排名、休息天数、原生 xG/运气差）及 SQLite 11v11 历史同形态真实打出率。
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Dict

from config import DATA_DIR, DOCS_DIR

HTML_TEMPLATE = """<!DOCTYPE html>
<html lang="zh-CN">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>足球实时盘口与微观异动研判台</title>
  <style>
    :root {
      --bg: #0b1120;
      --panel: #111827;
      --border: #1f2937;
      --text: #f3f4f6;
      --muted: #9ca3af;
      --accent: #38bdf8;
      --amber: #f59e0b;
      --emerald: #10b981;
      --rose: #f43f5e;
      --indigo: #818cf8;
    }
    * { box-sizing: border-box; margin: 0; padding: 0; }
    body {
      font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", "PingFang SC", "Microsoft YaHei", sans-serif;
      background: var(--bg);
      color: var(--text);
      line-height: 1.5;
      padding: 20px;
    }
    .container { max-width: 1280px; margin: 0 auto; }
    header {
      display: flex; flex-wrap: wrap; justify-content: space-between; align-items: flex-end;
      gap: 12px; padding-bottom: 16px; border-bottom: 1px solid var(--border); margin-bottom: 18px;
    }
    h1 { font-size: 1.45rem; font-weight: 700; letter-spacing: 0.3px; }
    .sub { color: var(--muted); font-size: 0.85rem; margin-top: 4px; }
    .sport-tabs {
      display: flex; gap: 10px; margin-bottom: 16px;
    }
    .sport-tab {
      background: var(--panel); color: var(--muted); border: 1px solid var(--border);
      border-radius: 10px; padding: 10px 20px; font-size: 0.96rem; font-weight: 700;
      cursor: pointer; transition: all 0.15s;
    }
    .sport-tab.active {
      background: rgba(56, 189, 248, 0.16); color: var(--accent); border-color: var(--accent);
    }
    .b-b2b { background: rgba(244, 63, 94, 0.22); color: #fda4af; border: 1px solid rgba(244, 63, 94, 0.45); }
    .inj-box {
      font-size: 0.79rem; color: #e2e8f0; background: #0f172a;
      border-left: 3px solid #818cf8; padding: 6px 10px; border-radius: 4px; margin-top: 8px;
    }
    .kpi-grid {
      display: grid; grid-template-columns: repeat(auto-fit, minmax(180px, 1fr));
      gap: 12px; margin-bottom: 18px;
    }
    .kpi {
      background: var(--panel); border: 1px solid var(--border); border-radius: 10px;
      padding: 12px 16px;
    }
    .kpi-label { font-size: 0.78rem; color: var(--muted); }
    .kpi-val { font-size: 1.45rem; font-weight: 700; margin-top: 2px; }
    .toolbar {
      display: flex; flex-wrap: wrap; gap: 8px; align-items: center;
      background: var(--panel); border: 1px solid var(--border); border-radius: 10px;
      padding: 12px; margin-bottom: 18px;
    }
    select, input[type="search"] {
      background: #0f172a; color: var(--text); border: 1px solid #334155;
      border-radius: 6px; padding: 7px 11px; font-size: 0.86rem; outline: none;
    }
    .chip {
      background: #0f172a; color: var(--muted); border: 1px solid #334155;
      border-radius: 999px; padding: 6px 12px; font-size: 0.82rem; cursor: pointer;
      user-select: none; transition: all 0.15s;
    }
    .chip.active { background: rgba(56, 189, 248, 0.16); color: var(--accent); border-color: var(--accent); font-weight: 600; }
    .cards { display: flex; flex-direction: column; gap: 12px; }
    .card {
      background: var(--panel); border: 1px solid var(--border); border-radius: 12px;
      padding: 16px; transition: border-color 0.15s;
    }
    .card:hover { border-color: #334155; }
    .card-top {
      display: flex; flex-wrap: wrap; justify-content: space-between; align-items: center; gap: 10px;
    }
    .match-title { font-size: 1.08rem; font-weight: 700; display: flex; align-items: center; gap: 8px; flex-wrap: wrap; }
    .league-pill {
      font-size: 0.75rem; font-weight: 600; padding: 2px 8px; border-radius: 5px;
      background: rgba(129, 140, 248, 0.16); color: var(--indigo);
    }
    .badge {
      font-size: 0.74rem; padding: 2px 8px; border-radius: 999px; font-weight: 600;
    }
    .b-steam { background: rgba(244, 63, 94, 0.16); color: var(--rose); border: 1px solid rgba(244, 63, 94, 0.35); }
    .b-sharp { background: rgba(245, 158, 11, 0.18); color: var(--amber); border: 1px solid rgba(245, 158, 11, 0.4); }
    .b-lineup { background: rgba(16, 185, 129, 0.16); color: var(--emerald); border: 1px solid rgba(16, 185, 129, 0.35); }
    .b-thin { background: rgba(156, 163, 175, 0.14); color: var(--muted); }
    .meta-row {
      display: flex; flex-wrap: wrap; gap: 14px; font-size: 0.82rem; color: var(--muted); margin-top: 6px;
    }
    .grid-mid {
      display: grid; grid-template-columns: repeat(auto-fit, minmax(280px, 1fr));
      gap: 14px; margin-top: 12px; padding-top: 12px; border-top: 1px solid var(--border);
    }
    .scale-box { display: flex; flex-direction: column; gap: 6px; font-size: 0.82rem; }
    .bar-wrap { display: flex; height: 9px; border-radius: 99px; overflow: hidden; background: #1e293b; }
    .bar-1 { background: #38bdf8; }
    .bar-x { background: #64748b; }
    .bar-2 { background: #f43f5e; }
    .shift-row { display: flex; gap: 10px; font-size: 0.78rem; color: var(--muted); }
    .shift-up { color: var(--emerald); font-weight: 600; }
    .shift-dn { color: var(--rose); font-weight: 600; }
    .odds-pills { display: flex; flex-wrap: wrap; gap: 8px; align-items: center; font-size: 0.83rem; }
    .opill {
      background: #0f172a; border: 1px solid #1e293b; border-radius: 6px; padding: 5px 9px;
    }
    .hist-box {
      font-size: 0.8rem; color: #cbd5e1; background: rgba(56, 189, 248, 0.07);
      border-left: 3px solid var(--accent); padding: 6px 10px; border-radius: 4px; margin-top: 8px;
    }
    .steam-box {
      font-size: 0.8rem; color: #fecdd3; background: rgba(244, 63, 94, 0.1);
      border-left: 3px solid var(--rose); padding: 6px 10px; border-radius: 4px; margin-top: 8px;
    }
    .sharp-box {
      font-size: 0.8rem; color: #fde68a; background: rgba(245, 158, 11, 0.1);
      border-left: 3px solid var(--amber); padding: 6px 10px; border-radius: 4px; margin-top: 6px;
    }
    details { margin-top: 10px; }
    summary {
      cursor: pointer; font-size: 0.82rem; color: var(--accent); user-select: none; font-weight: 600;
    }
    .drawer {
      margin-top: 12px; display: grid; grid-template-columns: repeat(auto-fit, minmax(320px, 1fr)); gap: 14px;
    }
    table { width: 100%; border-collapse: collapse; font-size: 0.78rem; }
    th, td { padding: 5px 7px; border-bottom: 1px solid #1e293b; text-align: center; }
    th { color: var(--muted); font-weight: 600; background: #0f172a; }
    td:first-child, th:first-child { text-align: left; }
    .lineup-box { font-size: 0.79rem; color: #d1d5db; background: #0f172a; padding: 10px; border-radius: 8px; }
    .empty { text-align: center; padding: 40px; color: var(--muted); }
  </style>
</head>
<body>
  <div class="container">
    <header>
      <div>
        <h1>足球实时盘口与微观异动研判台</h1>
        <div class="sub" id="meta-subtitle">加载中...</div>
      </div>
      <div class="sub">足球 / NBA 双专区 · 去水共识演化 · 机构极值领防 · 伤病与背靠背 · 11v11 历史回测（不含主观推荐）</div>
    </header>

    <div class="sport-tabs">
      <button class="sport-tab active" id="tab-football" onclick="switchSport('football')">⚽ 足球专区</button>
      <button class="sport-tab" id="tab-nba" onclick="switchSport('nba')">🏀 NBA 专区</button>
    </div>

    <div id="section-football">
      <div class="kpi-grid" id="kpi-grid"></div>
      <div class="toolbar">
        <select id="league-filter"><option value="ALL">全部联赛</option></select>
        <input type="search" id="team-search" placeholder="搜索主客队名..." />
        <span class="chip" data-filter="core">仅核心精加工联赛</span>
        <span class="chip" data-filter="steam">🔥 强势去水变盘 (≥3% / 跨线)</span>
        <span class="chip" data-filter="sharp">🎯 机构极值领防 (≥2.2%)</span>
        <span class="chip" data-filter="lineup">✅ 已出正式首发</span>
      </div>
      <div class="cards" id="cards-root"></div>
    </div>

    <div id="section-nba" style="display:none;">
      <div class="kpi-grid" id="nba-kpi-grid"></div>
      <div class="toolbar">
        <input type="search" id="nba-search" placeholder="搜索 NBA 球队..." />
        <span class="chip nba-chip" data-nbafilter="steam">🔥 强势变盘 / 跨线</span>
        <span class="chip nba-chip" data-nbafilter="sharp">🎯 机构极值领防</span>
        <span class="chip nba-chip" data-nbafilter="b2b">⚡ 背靠背 (B2B)</span>
        <span class="chip nba-chip" data-nbafilter="inj">🏥 含官方伤病</span>
      </div>
      <div class="cards" id="nba-cards-root"></div>
    </div>
  </div>

  <script id="dashboard-data" type="application/json">__PAYLOAD_JSON__</script>
  <script>
    const DATA = JSON.parse(document.getElementById('dashboard-data').textContent || '{}');
    const matches = DATA.matches || [];
    const nbaData = DATA.nba || { matches: [] };
    const nbaMatches = nbaData.matches || [];
    const activeFilters = new Set();
    const nbaFilters = new Set();

    function switchSport(sp) {
      document.getElementById('section-football').style.display = sp === 'football' ? 'block' : 'none';
      document.getElementById('section-nba').style.display = sp === 'nba' ? 'block' : 'none';
      document.getElementById('tab-football').classList.toggle('active', sp === 'football');
      document.getElementById('tab-nba').classList.toggle('active', sp === 'nba');
    }

    function pct(v) { return v != null ? (v * 100).toFixed(1) + '%' : '—'; }
    function num(v) { return v != null && v !== '' ? Number(v).toFixed(2) : '—'; }
    function fmtShift(v) {
      if (v == null) return '—';
      const p = (v * 100).toFixed(1);
      const cls = v >= 0.015 ? 'shift-up' : (v <= -0.015 ? 'shift-dn' : '');
      return `<span class="${cls}">${v > 0 ? '+' : ''}${p}%</span>`;
    }

    function initHeaderAndKpis() {
      const chain = (DATA.window_chain || []).join(' → ');
      document.getElementById('meta-subtitle').textContent =
        `最新生成（北京时间）：${DATA.generated_at_cst || '—'} ｜ 监测窗口链：${chain || '单窗'} ｜ 最新窗：${DATA.latest_window || '—'}`;

      const steamCnt = matches.filter(m => m.steam_radar && m.steam_radar.has_alert).length;
      const sharpCnt = matches.filter(m => m.sharp_radar && m.sharp_radar.has_alert).length;
      const luCnt = matches.filter(m => m.lineup_confirmed).length;
      const dbClean = (DATA.db_stats && DATA.db_stats.clean_finished) || 0;

      const kpis = [
        { label: '待开赛监控场次', val: matches.length },
        { label: '🔥 强势去水变盘 / 跨线', val: steamCnt },
        { label: '🎯 机构极值领防预警', val: sharpCnt },
        { label: '✅ 已确认 11 人正式首发', val: luCnt },
        { label: 'SQLite 11v11 净完场样本', val: dbClean },
      ];
      document.getElementById('kpi-grid').innerHTML = kpis.map(k => `
        <div class="kpi"><div class="kpi-label">${k.label}</div><div class="kpi-val">${k.val}</div></div>
      `).join('');

      const leagues = Array.from(new Set(matches.map(m => m.league_name)));
      const sel = document.getElementById('league-filter');
      leagues.forEach(lg => {
        const opt = document.createElement('option');
        opt.value = lg; opt.textContent = lg;
        sel.appendChild(opt);
      });
    }

    function renderSparklineSvg(timeline, bkName) {
      if (!timeline || timeline.length < 2) {
        return '<div class="sub">当前仅有单窗口基线，下一整点后生成多窗走势曲线</div>';
      }
      const w = 310, h = 90, pad = 16;
      const vals = [];
      timeline.forEach(t => { if (t['1']) vals.push(t['1']); if (t['2']) vals.push(t['2']); });
      const minV = Math.min(...vals) * 0.96, maxV = Math.max(...vals) * 1.04;
      const span = Math.max(0.1, maxV - minV);
      const xStep = (w - pad * 2) / (timeline.length - 1);
      const toPts = key => timeline.map((t, i) => {
        const x = (pad + i * xStep).toFixed(1);
        const y = (h - pad - ((t[key] - minV) / span) * (h - pad * 2)).toFixed(1);
        return `${x},${y}`;
      }).join(' ');

      return `
        <div style="font-size:0.78rem;color:var(--muted);margin-bottom:4px;">
          ${bkName || '基准'} 欧赔轨迹（蓝:主胜 ${timeline[0]['1']}→${timeline[timeline.length-1]['1']} / 红:客胜 ${timeline[0]['2']}→${timeline[timeline.length-1]['2']}）
        </div>
        <svg width="${w}" height="${h}" style="background:#0f172a;border-radius:6px;border:1px solid #1e293b;">
          <polyline fill="none" stroke="#38bdf8" stroke-width="2" points="${toPts('1')}" />
          <polyline fill="none" stroke="#f43f5e" stroke-width="2" stroke-dasharray="4,3" points="${toPts('2')}" />
        </svg>
      `;
    }

    function renderCard(m) {
      const c = m.consensus || {};
      const oc = m.open_consensus || {};
      const st = m.steam_radar || {};
      const sh = m.sharp_radar || {};
      const hs = m.home_standing, as = m.away_standing;
      const hp = m.home_xg_profile, ap = m.away_xg_profile;

      const badges = [];
      if (m.lineup_confirmed) badges.push('<span class="badge b-lineup">✅ 正式首发已出</span>');
      if (st.has_alert) {
        const tag = st.top_shift >= 0.03 ? `🔥 ${st.top_side} +${(st.top_shift*100).toFixed(1)}%` : '🔥 强势变盘/跨线';
        badges.push(`<span class="badge b-steam">${tag}</span>`);
      }
      if (sh.has_alert) {
        badges.push(`<span class="badge b-sharp">🎯 机构领防 +${(sh.max_lead*100).toFixed(1)}%</span>`);
      }
      if (m.liquidity_tier === 'thin') badges.push('<span class="badge b-thin">波胆薄单预警</span>');

      const rankInfo = (hs && as)
        ? `积分榜：主 #${hs.rank} (${hs.points}分) vs 客 #${as.rank} (${as.points}分)`
        : '杯赛 / 暂无榜单';
      const restInfo = (m.rest_home != null && m.rest_away != null)
        ? `休息间隔：主 ${m.rest_home}天 vs 客 ${m.rest_away}天`
        : '';
      const xgInfo = (hp && ap)
        ? `原生主客xG：主 ${hp.home_xg_per_game}/${hp.home_xga_per_game} (运气差 ${hp.attack_luck_diff >= 0 ? '+' : ''}${hp.attack_luck_diff}) vs 客 ${ap.away_xg_per_game}/${ap.away_xga_per_game} (运气差 ${ap.attack_luck_diff >= 0 ? '+' : ''}${ap.attack_luck_diff})`
        : '';

      const shiftHtml = (c.fair_1 && oc.fair_1) ? `
        <div class="shift-row">
          <span>相对基线去水净位移：</span>
          <span>主 ${fmtShift(c.fair_1 - oc.fair_1)}</span>
          <span>平 ${fmtShift(c.fair_x - oc.fair_x)}</span>
          <span>客 ${fmtShift(c.fair_2 - oc.fair_2)}</span>
        </div>
      ` : '';

      const mktBar = c.fair_1 ? `
        <div class="scale-box">
          <div style="display:flex;justify-content:space-between;">
            <span>市场去水共识 (${c.count}家, 抽水${pct(c.avg_margin)})</span>
            <strong>${pct(c.fair_1)} / ${pct(c.fair_x)} / ${pct(c.fair_2)}</strong>
          </div>
          <div class="bar-wrap">
            <div class="bar-1" style="width:${(c.fair_1*100).toFixed(1)}%"></div>
            <div class="bar-x" style="width:${(c.fair_x*100).toFixed(1)}%"></div>
            <div class="bar-2" style="width:${(c.fair_2*100).toFixed(1)}%"></div>
          </div>
          ${shiftHtml}
        </div>
      ` : '<div class="sub">暂无胜平负去水共识</div>';

      const bttsYes = m.btts && m.btts.fair_yes_prob ? `BTTS是 ${pct(m.btts.fair_yes_prob)}` : 'BTTS —';
      const altNote = (m.ah_alt_lines && m.ah_alt_lines.length) ? ` (副:${m.ah_alt_lines.join(',')})` : '';

      const steamHtml = st.has_alert ? `
        <div class="steam-box">🔥 <strong>去水变盘雷达</strong>：${(st.notes || []).join('；')}</div>
      ` : '';
      const sharpHtml = sh.has_alert ? `
        <div class="sharp-box">🎯 <strong>机构极值领防</strong>：${(sh.notes || []).join('；')}</div>
      ` : '';
      const histHtml = m.historical_pattern ? `
        <div class="hist-box">
          📊 <strong>历史同形态 11v11 实测</strong>（主胜带 ${m.historical_pattern.prob_band_desc} · ${m.historical_pattern.trend_label}，N=${m.historical_pattern.sample_size}场，已剔除 ${m.historical_pattern.excluded_red_card_matches} 场红牌局）：
          主胜 <strong>${pct(m.historical_pattern.win_1_rate)}</strong> / 平 <strong>${pct(m.historical_pattern.draw_rate)}</strong> / 客胜 <strong>${pct(m.historical_pattern.win_2_rate)}</strong> ｜ 大2.5球 ${pct(m.historical_pattern.over25_rate)}
        </div>
      ` : '';

      const bkRows = (m.bookmakers_table || []).map(b => `
        <tr>
          <td>${b.name}</td><td>${num(b.o1)}</td><td>${num(b.ox)}</td><td>${num(b.o2)}</td>
          <td>${num(b.ah_h)}</td><td>${num(b.ah_a)}</td><td>${num(b.ou_o)}</td><td>${num(b.ou_u)}</td>
        </tr>
      `).join('');

      const csRows = (m.top_scores || []).map(s => `
        <tr>
          <td>${s.score}</td><td>${num(s.back)}</td><td>${num(s.lay)}</td>
          <td>£${Number(s.stake_gbp || 0).toFixed(0)}</td><td>${s.spread_bps != null ? s.spread_bps : '—'}</td>
        </tr>
      `).join('');

      const lineupHtml = m.lineup_confirmed ? `
        <div class="lineup-box">
          <div><strong>主队首发 (${m.lineup_home.formation || '11人'}, 替补${m.lineup_home.bench_count}人)：</strong>${(m.lineup_home.starters || []).join('、')}</div>
          <div style="margin-top:6px;"><strong>客队首发 (${m.lineup_away.formation || '11人'}, 替补${m.lineup_away.bench_count}人)：</strong>${(m.lineup_away.starters || []).join('、')}</div>
        </div>
      ` : '';

      return `
        <div class="card">
          <div class="card-top">
            <div class="match-title">
              <span class="league-pill">${m.league_name}</span>
              <span>${m.home_team_zh || m.home_team} vs ${m.away_team_zh || m.away_team}</span>
              ${badges.join('')}
            </div>
            <div style="font-size:0.86rem;font-weight:600;color:var(--accent);">${m.kickoff_cst}</div>
          </div>
          <div class="meta-row">
            <span>${rankInfo}</span>
            ${restInfo ? `<span>${restInfo}</span>` : ''}
            ${xgInfo ? `<span>${xgInfo}</span>` : ''}
            ${m.venue ? `<span>场地：${m.venue}</span>` : ''}
          </div>
          <div class="grid-mid">
            ${mktBar}
            <div class="odds-pills">
              <div class="opill">亚盘主线：<strong>${m.ah_main_line || '—'}</strong>${altNote}</div>
              <div class="opill">大小球：<strong>${m.ou_main_line || '—'}</strong></div>
              <div class="opill">${bttsYes}</div>
              <div class="opill">波胆前5均深：<strong>£${Number(m.cs_avg_stake_gbp || 0).toFixed(0)}</strong></div>
            </div>
          </div>
          ${steamHtml}
          ${sharpHtml}
          ${histHtml}
          <details>
            <summary>展开全公司临场明细表、走势曲线、波胆挂单深度与首发名单</summary>
            <div class="drawer">
              <div>
                ${renderSparklineSvg(m.benchmark_timeline, m.benchmark_bookmaker)}
                ${(m.paths_1x2 && m.paths_1x2.length) ? `<div style="font-size:0.77rem;color:#cbd5e1;margin-top:8px;"><strong>同线显著变盘路径：</strong><br/>${m.paths_1x2.join('<br/>')}</div>` : ''}
                ${lineupHtml ? `<div style="margin-top:8px;">${lineupHtml}</div>` : ''}
              </div>
              <div style="overflow-x:auto;">
                <table>
                  <thead><tr><th>机构</th><th>主</th><th>平</th><th>客</th><th>亚主</th><th>亚客</th><th>大</th><th>小</th></tr></thead>
                  <tbody>${bkRows || '<tr><td colspan="8">暂无明细</td></tr>'}</tbody>
                </table>
              </div>
              ${csRows ? `
              <div>
                <table>
                  <thead><tr><th>热门波胆</th><th>Back买</th><th>Lay卖</th><th>买一深度</th><th>价差(bps)</th></tr></thead>
                  <tbody>${csRows}</tbody>
                </table>
              </div>` : ''}
            </div>
          </details>
        </div>
      `;
    }

    function applyFilters() {
      const lg = document.getElementById('league-filter').value;
      const q = document.getElementById('team-search').value.trim().toLowerCase();
      const filtered = matches.filter(m => {
        if (lg !== 'ALL' && m.league_name !== lg) return false;
        if (q && !(`${m.home_team} ${m.away_team} ${m.home_team_zh || ''} ${m.away_team_zh || ''}`.toLowerCase().includes(q))) return false;
        if (activeFilters.has('core') && !m.is_core) return false;
        if (activeFilters.has('steam') && !(m.steam_radar && m.steam_radar.has_alert)) return false;
        if (activeFilters.has('sharp') && !(m.sharp_radar && m.sharp_radar.has_alert)) return false;
        if (activeFilters.has('lineup') && !m.lineup_confirmed) return false;
        return true;
      });
      const root = document.getElementById('cards-root');
      root.innerHTML = filtered.length
        ? filtered.map(renderCard).join('')
        : '<div class="empty">当前筛选条件下暂无匹配赛事</div>';
    }

    document.querySelectorAll('.chip:not(.nba-chip)').forEach(el => {
      el.addEventListener('click', () => {
        const f = el.dataset.filter;
        if (activeFilters.has(f)) { activeFilters.delete(f); el.classList.remove('active'); }
        else { activeFilters.add(f); el.classList.add('active'); }
        applyFilters();
      });
    });
    document.getElementById('league-filter').addEventListener('change', applyFilters);
    document.getElementById('team-search').addEventListener('input', applyFilters);

    function initNbaSection() {
      document.getElementById('tab-football').textContent = `⚽ 足球专区 (${matches.length})`;
      document.getElementById('tab-nba').textContent = `🏀 NBA 专区 (${nbaMatches.length})`;

      const nSteam = nbaMatches.filter(m => m.steam_radar && m.steam_radar.has_alert).length;
      const nSharp = nbaMatches.filter(m => m.sharp_radar && m.sharp_radar.has_alert).length;
      const nB2b = nbaMatches.filter(m => m.home_b2b || m.away_b2b).length;
      const nKpis = [
        { label: 'NBA 待开赛监控场次', val: nbaMatches.length },
        { label: '🔥 强势变盘 / 让分总分跨线', val: nSteam },
        { label: '🎯 机构极值领防预警', val: nSharp },
        { label: '⚡ 涉及背靠背 (B2B) 场次', val: nB2b },
      ];
      document.getElementById('nba-kpi-grid').innerHTML = nKpis.map(k => `
        <div class="kpi"><div class="kpi-label">${k.label}</div><div class="kpi-val">${k.val}</div></div>
      `).join('');
    }

    function renderNbaCard(m) {
      const c = m.consensus || {};
      const oc = m.open_consensus || {};
      const st = m.steam_radar || {};
      const sh = m.sharp_radar || {};
      const hs = m.home_standing, as = m.away_standing;
      const badges = [];
      if (m.home_b2b) badges.push('<span class="badge b-b2b">⚡ 主队背靠背</span>');
      if (m.away_b2b) badges.push('<span class="badge b-b2b">⚡ 客队背靠背</span>');
      if (st.has_alert) badges.push('<span class="badge b-steam">🔥 强势变盘</span>');
      if (sh.has_alert) badges.push(`<span class="badge b-sharp">🎯 领防 +${(sh.max_lead*100).toFixed(1)}%</span>`);

      const rankTxt = (hs && as)
        ? `主 ${hs.conference}#${hs.seed} (${hs.wins}胜${hs.losses}负, 场均${hs.ppg}/${hs.oppg}, ${hs.streak}) vs 客 ${as.conference}#${as.seed} (${as.wins}胜${as.losses}负, 场均${as.ppg}/${as.oppg}, ${as.streak})`
        : 'NBA 常规赛 / 杯赛';

      const shiftHtml = (c.fair_home && oc.fair_home) ? `
        <div class="shift-row">
          <span>相对基线独赢去水位移：</span>
          <span>主 ${fmtShift(c.fair_home - oc.fair_home)}</span>
          <span>客 ${fmtShift(c.fair_away - oc.fair_away)}</span>
        </div>
      ` : '';

      const mktBar = c.fair_home ? `
        <div class="scale-box">
          <div style="display:flex;justify-content:space-between;">
            <span>2-Way 独赢去水共识 (${c.count}家, 抽水${pct(c.avg_margin)})</span>
            <strong>主 ${pct(c.fair_home)} / 客 ${pct(c.fair_away)}</strong>
          </div>
          <div class="bar-wrap">
            <div class="bar-1" style="width:${(c.fair_home*100).toFixed(1)}%"></div>
            <div class="bar-2" style="width:${(c.fair_away*100).toFixed(1)}%"></div>
          </div>
          ${shiftHtml}
        </div>
      ` : '<div class="sub">暂无独赢去水共识</div>';

      const fmtInj = list => (list || []).slice(0, 6).map(x => `${x.player}(<strong>${x.status}</strong>${x.reason ? '·'+x.reason : ''})`).join('、');
      const injHtml = ((m.home_injuries && m.home_injuries.length) || (m.away_injuries && m.away_injuries.length)) ? `
        <div class="inj-box">
          🏥 <strong>ESPN 官方伤病</strong>：
          ${m.home_injuries && m.home_injuries.length ? `<div>主队：${fmtInj(m.home_injuries)}</div>` : ''}
          ${m.away_injuries && m.away_injuries.length ? `<div>客队：${fmtInj(m.away_injuries)}</div>` : ''}
        </div>
      ` : '';

      const steamHtml = st.has_alert ? `<div class="steam-box">🔥 <strong>变盘雷达</strong>：${(st.notes || []).join('；')}</div>` : '';
      const sharpHtml = sh.has_alert ? `<div class="sharp-box">🎯 <strong>机构领防</strong>：${(sh.notes || []).join('；')}</div>` : '';
      const bkRows = (m.bookmakers_table || []).map(b => `
        <tr><td>${b.name}</td><td>${num(b.ml_h)}</td><td>${num(b.ml_a)}</td><td>${num(b.sp_h)}</td><td>${num(b.sp_a)}</td><td>${num(b.ou_o)}</td><td>${num(b.ou_u)}</td></tr>
      `).join('');

      return `
        <div class="card">
          <div class="card-top">
            <div class="match-title">
              <span class="league-pill">NBA</span>
              <span>${m.home_team_zh || m.home_team} vs ${m.away_team_zh || m.away_team}</span>
              ${badges.join('')}
            </div>
            <div style="font-size:0.86rem;font-weight:600;color:var(--accent);">${m.kickoff_cst}</div>
          </div>
          <div class="meta-row"><span>${rankTxt}</span></div>
          <div class="grid-mid">
            ${mktBar}
            <div class="odds-pills">
              <div class="opill">让分主线：<strong>${m.spread_line || '—'}</strong></div>
              <div class="opill">总分大小分：<strong>${m.total_line || '—'}</strong></div>
            </div>
          </div>
          ${steamHtml}
          ${sharpHtml}
          ${injHtml}
          <details>
            <summary>展开 NBA 全公司独赢 / 让分 / 总分明细表</summary>
            <div style="margin-top:10px;overflow-x:auto;">
              <table>
                <thead><tr><th>机构</th><th>独赢主</th><th>独赢客</th><th>让分主</th><th>让分客</th><th>大分</th><th>小分</th></tr></thead>
                <tbody>${bkRows || '<tr><td colspan="7">暂无明细</td></tr>'}</tbody>
              </table>
            </div>
          </details>
        </div>
      `;
    }

    function applyNbaFilters() {
      const q = document.getElementById('nba-search').value.trim().toLowerCase();
      const filtered = nbaMatches.filter(m => {
        if (q && !(`${m.home_team} ${m.away_team} ${m.home_team_zh || ''} ${m.away_team_zh || ''}`.toLowerCase().includes(q))) return false;
        if (nbaFilters.has('steam') && !(m.steam_radar && m.steam_radar.has_alert)) return false;
        if (nbaFilters.has('sharp') && !(m.sharp_radar && m.sharp_radar.has_alert)) return false;
        if (nbaFilters.has('b2b') && !(m.home_b2b || m.away_b2b)) return false;
        if (nbaFilters.has('inj') && !((m.home_injuries && m.home_injuries.length) || (m.away_injuries && m.away_injuries.length))) return false;
        return true;
      });
      document.getElementById('nba-cards-root').innerHTML = filtered.length
        ? filtered.map(renderNbaCard).join('')
        : '<div class="empty">当前暂无匹配的 NBA 赛事</div>';
    }

    document.querySelectorAll('.nba-chip').forEach(el => {
      el.addEventListener('click', () => {
        const f = el.dataset.nbafilter;
        if (nbaFilters.has(f)) { nbaFilters.delete(f); el.classList.remove('active'); }
        else { nbaFilters.add(f); el.classList.add('active'); }
        applyNbaFilters();
      });
    });
    document.getElementById('nba-search').addEventListener('input', applyNbaFilters);

    initHeaderAndKpis();
    applyFilters();
    initNbaSection();
    applyNbaFilters();
  </script>
</body>
</html>
"""


def render_dashboard_html(payload: Dict[str, Any]) -> str:
    """将结构化赛事字典安全嵌入静态 HTML 看板模板（转义 </script> 防止标签提前闭合）。"""
    safe_json = json.dumps(payload, ensure_ascii=False).replace("</", "<\\/")
    return HTML_TEMPLATE.replace("__PAYLOAD_JSON__", safe_json)


def build_dashboard_from_disk(
    data_dir: Path = Path(DATA_DIR),
    docs_dir: Path = Path(DOCS_DIR),
) -> Path:
    """从 data/latest_enriched_matches.json 直接渲染生成 docs/index.html。"""
    src = data_dir / "latest_enriched_matches.json"
    payload = json.loads(src.read_text(encoding="utf-8")) if src.exists() else {"matches": []}
    docs_dir.mkdir(parents=True, exist_ok=True)
    out_path = docs_dir / "index.html"
    out_path.write_text(render_dashboard_html(payload), encoding="utf-8")
    return out_path


if __name__ == "__main__":
    p = build_dashboard_from_disk()
    print(f"已生成静态交互看盘看板: {p}")
