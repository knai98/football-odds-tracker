"""足球盘口定时采集与全维预测资料配置模块。

集中管理数据源映射、S/A 两级联赛资源分层及采集调度参数：
- S 级核心精加工层（tier="core"）：欧洲五大联赛 + 欧冠/欧联杯 + 日职联/澳超
  执行全维深度采集（相邻副盘同采、Smarkets 挂单深度与 BTTS、基本面/xG、临场双频抓首发与收盘盘口、历史同形态胜率回测）
- A 级基础监控层（tier="basic"）：巴甲、墨超、美职联、中超
  执行整点基础盘口、波胆快照与完场比分归档，严控单轮 HTTP 请求开销
"""

from typing import Dict, List, Set

# S 级核心精加工联赛中文名集合（跨数据源统一判定）
CORE_LEAGUE_NAMES: Set[str] = {
    "英超",
    "西甲",
    "意甲",
    "德甲",
    "法甲",
    "荷甲",
    "欧冠",
    "欧联杯",
    "欧协联",
    "足总杯",
    "英联杯",
    "国王杯",
    "意大利杯",
    "德国杯",
    "法国杯",
    "亚冠",
    "亚冠二级",
    "日职联",
    "日职乙",
    "韩国K联赛",
    "澳超",
}

# 1. OddsSafari 主流联赛列表（已实测核验的 LeagueID）
# detail_tier: "core" 拉取相邻上下副盘逐家报价；"basic" 仅拉主盘并提取 grouping 副盘摘要
ODDSSAFARI_LEAGUES: List[Dict[str, object]] = [
    # 欧洲主流联赛（S 级核心精加工）
    {"league_id": 440, "name": "英超", "region": "欧洲五大联赛", "tier": "europe_top", "detail_tier": "core"},
    {"league_id": 12, "name": "西甲", "region": "欧洲五大联赛", "tier": "europe_top", "detail_tier": "core"},
    {"league_id": 11, "name": "意甲", "region": "欧洲五大联赛", "tier": "europe_top", "detail_tier": "core"},
    {"league_id": 60, "name": "德甲", "region": "欧洲五大联赛", "tier": "europe_top", "detail_tier": "core"},
    {"league_id": 24, "name": "法甲", "region": "欧洲五大联赛", "tier": "europe_top", "detail_tier": "core"},
    {"league_id": 26, "name": "荷甲", "region": "欧洲主流联赛", "tier": "europe_top", "detail_tier": "core"},
    # 洲际杯赛（S 级核心精加工）
    {"league_id": 56, "name": "欧冠", "region": "欧洲杯赛", "tier": "europe_top", "detail_tier": "core"},
    {"league_id": 649, "name": "欧联杯", "region": "欧洲杯赛", "tier": "europe_top", "detail_tier": "core"},
    {"league_id": 3761, "name": "欧协联", "region": "欧洲杯赛", "tier": "europe_top", "detail_tier": "core"},
    {"league_id": 62, "name": "足总杯", "region": "欧洲杯赛", "tier": "europe_top", "detail_tier": "core"},
    {"league_id": 679, "name": "英联杯", "region": "欧洲杯赛", "tier": "europe_top", "detail_tier": "core"},
    {"league_id": 908, "name": "国王杯", "region": "欧洲杯赛", "tier": "europe_top", "detail_tier": "core"},
    {"league_id": 792, "name": "意大利杯", "region": "欧洲杯赛", "tier": "europe_top", "detail_tier": "core"},
    {"league_id": 64, "name": "德国杯", "region": "欧洲杯赛", "tier": "europe_top", "detail_tier": "core"},
    {"league_id": 1845, "name": "法国杯", "region": "欧洲杯赛", "tier": "europe_top", "detail_tier": "core"},
    {"league_id": 384, "name": "亚冠", "region": "亚洲杯赛", "tier": "global", "detail_tier": "core"},
    {"league_id": 7, "name": "亚冠二级", "region": "亚洲杯赛", "tier": "global", "detail_tier": "core"},
    # 亚太核心联赛（S 级核心精加工）
    {"league_id": 40, "name": "日职联", "region": "亚洲/美洲", "tier": "global", "detail_tier": "core"},
    {"league_id": 85, "name": "日职乙", "region": "亚洲/美洲", "tier": "global", "detail_tier": "core"},
    {"league_id": 142, "name": "韩国K联赛", "region": "亚洲/美洲", "tier": "global", "detail_tier": "core"},
    {"league_id": 1184, "name": "澳超", "region": "亚洲/美洲", "tier": "global", "detail_tier": "core"},
    # 美洲主流联赛（A 级基础监控）
    {"league_id": 96, "name": "巴甲", "region": "亚洲/美洲", "tier": "global", "detail_tier": "basic"},
    {"league_id": 80, "name": "墨超", "region": "亚洲/美洲", "tier": "global", "detail_tier": "basic"},
]

# 2. ESPN 足球联赛列表（赛程/比分/积分榜/休息日/赛前首发/完场红牌结算 + DraftKings 兜底）
LEAGUES: List[Dict[str, str]] = [
    {"slug": "eng.1", "name": "英超", "region": "欧洲五大联赛", "detail_tier": "core"},
    {"slug": "esp.1", "name": "西甲", "region": "欧洲五大联赛", "detail_tier": "core"},
    {"slug": "ita.1", "name": "意甲", "region": "欧洲五大联赛", "detail_tier": "core"},
    {"slug": "ger.1", "name": "德甲", "region": "欧洲五大联赛", "detail_tier": "core"},
    {"slug": "fra.1", "name": "法甲", "region": "欧洲五大联赛", "detail_tier": "core"},
    {"slug": "ned.1", "name": "荷甲", "region": "欧洲主流联赛", "detail_tier": "core"},
    {"slug": "uefa.champions", "name": "欧冠", "region": "欧洲杯赛", "detail_tier": "core"},
    {"slug": "uefa.europa", "name": "欧联杯", "region": "欧洲杯赛", "detail_tier": "core"},
    {"slug": "uefa.europa.conf", "name": "欧协联", "region": "欧洲杯赛", "detail_tier": "core"},
    {"slug": "eng.fa", "name": "足总杯", "region": "欧洲杯赛", "detail_tier": "core"},
    {"slug": "eng.league_cup", "name": "英联杯", "region": "欧洲杯赛", "detail_tier": "core"},
    {"slug": "esp.copa_del_rey", "name": "国王杯", "region": "欧洲杯赛", "detail_tier": "core"},
    {"slug": "ita.coppa_italia", "name": "意大利杯", "region": "欧洲杯赛", "detail_tier": "core"},
    {"slug": "ger.dfb_pokal", "name": "德国杯", "region": "欧洲杯赛", "detail_tier": "core"},
    {"slug": "fra.coupe_de_france", "name": "法国杯", "region": "欧洲杯赛", "detail_tier": "core"},
    {"slug": "afc.champions", "name": "亚冠", "region": "亚洲杯赛", "detail_tier": "core"},
    {"slug": "afc.cup", "name": "亚冠二级", "region": "亚洲杯赛", "detail_tier": "core"},
    {"slug": "jpn.1", "name": "日职联", "region": "亚洲/美洲", "detail_tier": "core"},
    {"slug": "aus.1", "name": "澳超", "region": "亚洲/美洲", "detail_tier": "core"},
    {"slug": "chn.1", "name": "中超", "region": "亚洲/美洲", "detail_tier": "basic"},
    {"slug": "usa.1", "name": "美职联", "region": "亚洲/美洲", "detail_tier": "basic"},
    {"slug": "bra.1", "name": "巴甲", "region": "亚洲/美洲", "detail_tier": "basic"},
    {"slug": "mex.1", "name": "墨超", "region": "亚洲/美洲", "detail_tier": "basic"},
]

# 3. Smarkets 公开交易所波胆（Correct Score）与双方进球（BTTS）联赛映射
SMARKETS_LEAGUE_MAP: Dict[str, Dict[str, str]] = {
    "england-premier-league": {"name": "英超", "region": "欧洲五大联赛", "detail_tier": "core"},
    "spain-la-liga": {"name": "西甲", "region": "欧洲五大联赛", "detail_tier": "core"},
    "italy-serie-a": {"name": "意甲", "region": "欧洲五大联赛", "detail_tier": "core"},
    "germany-bundesliga": {"name": "德甲", "region": "欧洲五大联赛", "detail_tier": "core"},
    "france-ligue-1": {"name": "法甲", "region": "欧洲五大联赛", "detail_tier": "core"},
    "netherlands-eredivisie": {"name": "荷甲", "region": "欧洲主流联赛", "detail_tier": "core"},
    "champions-league": {"name": "欧冠", "region": "欧洲杯赛", "detail_tier": "core"},
    "uefa-champions-league": {"name": "欧冠", "region": "欧洲杯赛", "detail_tier": "core"},
    "europa-league": {"name": "欧联杯", "region": "欧洲杯赛", "detail_tier": "core"},
    "uefa-europa-league": {"name": "欧联杯", "region": "欧洲杯赛", "detail_tier": "core"},
    "uefa-europa-conference-league": {"name": "欧协联", "region": "欧洲杯赛", "detail_tier": "core"},
    "europa-conference-league": {"name": "欧协联", "region": "欧洲杯赛", "detail_tier": "core"},
    "england-fa-cup": {"name": "足总杯", "region": "欧洲杯赛", "detail_tier": "core"},
    "fa-cup": {"name": "足总杯", "region": "欧洲杯赛", "detail_tier": "core"},
    "england-league-cup": {"name": "英联杯", "region": "欧洲杯赛", "detail_tier": "core"},
    "england-efl-cup": {"name": "英联杯", "region": "欧洲杯赛", "detail_tier": "core"},
    "efl-cup": {"name": "英联杯", "region": "欧洲杯赛", "detail_tier": "core"},
    "spain-copa-del-rey": {"name": "国王杯", "region": "欧洲杯赛", "detail_tier": "core"},
    "spain-cup": {"name": "国王杯", "region": "欧洲杯赛", "detail_tier": "core"},
    "copa-del-rey": {"name": "国王杯", "region": "欧洲杯赛", "detail_tier": "core"},
    "italy-coppa-italia": {"name": "意大利杯", "region": "欧洲杯赛", "detail_tier": "core"},
    "italy-cup": {"name": "意大利杯", "region": "欧洲杯赛", "detail_tier": "core"},
    "coppa-italia": {"name": "意大利杯", "region": "欧洲杯赛", "detail_tier": "core"},
    "germany-dfb-pokal": {"name": "德国杯", "region": "欧洲杯赛", "detail_tier": "core"},
    "germany-cup": {"name": "德国杯", "region": "欧洲杯赛", "detail_tier": "core"},
    "dfb-pokal": {"name": "德国杯", "region": "欧洲杯赛", "detail_tier": "core"},
    "france-cup": {"name": "法国杯", "region": "欧洲杯赛", "detail_tier": "core"},
    "france-coupe-de-france": {"name": "法国杯", "region": "欧洲杯赛", "detail_tier": "core"},
    "coupe-de-france": {"name": "法国杯", "region": "欧洲杯赛", "detail_tier": "core"},
    "afc-champions-league-elite": {"name": "亚冠", "region": "亚洲杯赛", "detail_tier": "core"},
    "afc-champions-league": {"name": "亚冠", "region": "亚洲杯赛", "detail_tier": "core"},
    "afc-champions-league-2": {"name": "亚冠二级", "region": "亚洲杯赛", "detail_tier": "core"},
    "afc-champions-league-two": {"name": "亚冠二级", "region": "亚洲杯赛", "detail_tier": "core"},
    "japan-j-league": {"name": "日职联", "region": "亚洲/美洲", "detail_tier": "core"},
    "japan-j-league-2": {"name": "日职乙", "region": "亚洲/美洲", "detail_tier": "core"},
    "japan-j2-league": {"name": "日职乙", "region": "亚洲/美洲", "detail_tier": "core"},
    "korea-republic-k-league-1": {"name": "韩国K联赛", "region": "亚洲/美洲", "detail_tier": "core"},
    "south-korea-k-league-1": {"name": "韩国K联赛", "region": "亚洲/美洲", "detail_tier": "core"},
    "australia-a-league": {"name": "澳超", "region": "亚洲/美洲", "detail_tier": "core"},
    "china-super-league": {"name": "中超", "region": "亚洲/美洲", "detail_tier": "basic"},
    "chinese-super-league": {"name": "中超", "region": "亚洲/美洲", "detail_tier": "basic"},
    "usa-mls": {"name": "美职联", "region": "亚洲/美洲", "detail_tier": "basic"},
    "major-league-soccer": {"name": "美职联", "region": "亚洲/美洲", "detail_tier": "basic"},
    "brazil-serie-a": {"name": "巴甲", "region": "亚洲/美洲", "detail_tier": "basic"},
    "mexico-liga-mx": {"name": "墨超", "region": "亚洲/美洲", "detail_tier": "basic"},
}

# 4. 免登录高阶 xG / 实力数据源映射（FotMob 公开联赛 ID + ClubElo 公开评级兜底）
FOTMOB_LEAGUE_IDS: Dict[str, int] = {
    "英超": 47,
    "西甲": 87,
    "意甲": 55,
    "德甲": 54,
    "法甲": 53,
    "欧冠": 42,
    "欧联杯": 73,
    "日职联": 223,
    "澳超": 113,
}

# 接口根地址
ODDSSAFARI_API_BASE = "https://www.oddssafari.com/api"
ESPN_SCOREBOARD_URL = (
    "https://site.api.espn.com/apis/site/v2/sports/soccer/{slug}/scoreboard"
)
ESPN_SUMMARY_URL = (
    "https://site.api.espn.com/apis/site/v2/sports/soccer/{slug}/summary?event={event_id}"
)
ESPN_STANDINGS_URL = (
    "https://site.api.espn.com/apis/v2/sports/soccer/{slug}/standings"
)
SMARKETS_API_BASE = "https://api.smarkets.com/v3"
FOTMOB_LEAGUE_URL = "https://www.fotmob.com/api/leagues?id={league_id}"
CLUBELO_DATE_URL = "http://api.clubelo.com/{date_str}"

# 每次采集覆盖的未来天数（默认 5 天，覆盖未来 5~6 天待开赛赛程，避免圣诞/间歇期短休空窗漏抓新盘）
DEFAULT_LOOKAHEAD_DAYS = 5

# 智能双频临场采集时间窗（距离开球的分钟数区间）
# T-55~32m：正式 11 人首发发布窗；T-25~5m：临场收盘盘口定价窗
PREMATCH_LINEUP_WINDOW_MIN = (32, 58)
PREMATCH_CLOSING_WINDOW_MIN = (5, 28)

# 双标尺模型与市场共识分歧高亮阈值（单边绝对概率差 >= 8%）
DIVERGENCE_ALERT_THRESHOLD = 0.08

# Smarkets 薄单流动性过滤阈值（前5热门波胆平均买一可成交本金低于 £25 视为薄单）
SMARKETS_THIN_STAKE_GBP = 25.0
SMARKETS_HIGH_STAKE_GBP = 150.0

# HTTP 请求超时与重试配置
REQUEST_TIMEOUT_SECONDS = 20
MAX_RETRIES = 2

# 数据、数据库、报告与静态看板目录
DATA_DIR = "data"
SNAPSHOT_DIR = "data/snapshots"
NBA_SNAPSHOT_DIR = "data/nba_snapshots"
FUNDAMENTALS_CACHE_DIR = "data/fundamentals"
SQLITE_DB_PATH = "data/football_history.db"
REPORTS_DIR = "reports"
DOCS_DIR = "docs"

# NBA 独立采集配置（OddsSafari LeagueID=282, ScopeID=204 含加时 + ESPN NBA 公开伤病与榜单）
NBA_ODDSSAFARI_LEAGUE_ID = 282
NBA_ODDSSAFARI_SCOPE_ID = 204
NBA_ESPN_SCOREBOARD_URL = "https://site.api.espn.com/apis/site/v2/sports/basketball/nba/scoreboard"
NBA_ESPN_SUMMARY_URL = "https://site.api.espn.com/apis/site/v2/sports/basketball/nba/summary?event={event_id}"
NBA_ESPN_STANDINGS_URL = "https://site.api.espn.com/apis/v2/sports/basketball/nba/standings"

# 自动保留的原始大体积 JSON 快照天数（精华生命周期特征已永久存入 SQLite）
SNAPSHOT_RETENTION_DAYS = 5

# 15 分钟非整点全市场异动阈值实验配置（原有整点全量与 T-45m/T-15m 临场必采完整保留）
THRESHOLD_WATCH_EXPERIMENT_ENABLED = True
# 精准复核去水概率单边变动阈值（1.0% = 0.010，1X2 / AH / OU / NBA 通用）
THRESHOLD_WATCH_PROB_DELTA = 0.010
# 联赛列表极速初筛宽容阈值（0.65%，留出 MAX 报价与多公司均价差异的安全余量，防漏报）
THRESHOLD_WATCH_PRESCREEN_DELTA = 0.0065
# NBA 让分/总分盘口线变动触发阈值（>= 0.5 分即触发记录）
THRESHOLD_WATCH_NBA_LINE_DELTA = 0.5
# 列表大小球线与旧主线不一致且未在副盘中出现时，距开赛该小时数内自动纳入精准复核
THRESHOLD_WATCH_OU_FALLBACK_HOURS = 6.0
# 实验期异动触发留痕日志（仅触发落盘时追加，未触发时不写盘、不产生 Git 提交）
THRESHOLD_EXPERIMENT_LOG_PATH = "data/threshold_experiment_log.jsonl"
