"""足球盘口定时采集配置模块。

集中管理需要监控的 ESPN 主盘联赛代码、Smarkets 波胆联赛映射、
日期窗口以及输出目录等参数。如需增删联赛，直接修改下方配置即可。
"""

from typing import Dict, List

LEAGUES: List[Dict[str, str]] = [
    {"slug": "eng.1", "name": "英超", "region": "欧洲五大联赛"},
    {"slug": "esp.1", "name": "西甲", "region": "欧洲五大联赛"},
    {"slug": "ita.1", "name": "意甲", "region": "欧洲五大联赛"},
    {"slug": "ger.1", "name": "德甲", "region": "欧洲五大联赛"},
    {"slug": "fra.1", "name": "法甲", "region": "欧洲五大联赛"},
    {"slug": "uefa.champions", "name": "欧冠", "region": "欧洲杯赛"},
    {"slug": "uefa.europa", "name": "欧联杯", "region": "欧洲杯赛"},
    {"slug": "chn.1", "name": "中超", "region": "亚洲/美洲"},
    {"slug": "jpn.1", "name": "日职联", "region": "亚洲/美洲"},
    {"slug": "aus.1", "name": "澳超", "region": "亚洲/美洲"},
    {"slug": "usa.1", "name": "美职联", "region": "亚洲/美洲"},
    {"slug": "bra.1", "name": "巴甲", "region": "亚洲/美洲"},
    {"slug": "mex.1", "name": "墨超", "region": "亚洲/美洲"},
]

SMARKETS_LEAGUE_MAP: Dict[str, Dict[str, str]] = {
    "england-premier-league": {"name": "英超", "region": "欧洲五大联赛"},
    "spain-la-liga": {"name": "西甲", "region": "欧洲五大联赛"},
    "italy-serie-a": {"name": "意甲", "region": "欧洲五大联赛"},
    "germany-bundesliga": {"name": "德甲", "region": "欧洲五大联赛"},
    "france-ligue-1": {"name": "法甲", "region": "欧洲五大联赛"},
    "champions-league": {"name": "欧冠", "region": "欧洲杯赛"},
    "uefa-champions-league": {"name": "欧冠", "region": "欧洲杯赛"},
    "europa-league": {"name": "欧联杯", "region": "欧洲杯赛"},
    "uefa-europa-league": {"name": "欧联杯", "region": "欧洲杯赛"},
    "china-super-league": {"name": "中超", "region": "亚洲/美洲"},
    "chinese-super-league": {"name": "中超", "region": "亚洲/美洲"},
    "japan-j-league": {"name": "日职联", "region": "亚洲/美洲"},
    "australia-a-league": {"name": "澳超", "region": "亚洲/美洲"},
    "usa-mls": {"name": "美职联", "region": "亚洲/美洲"},
    "major-league-soccer": {"name": "美职联", "region": "亚洲/美洲"},
    "brazil-serie-a": {"name": "巴甲", "region": "亚洲/美洲"},
    "mexico-liga-mx": {"name": "墨超", "region": "亚洲/美洲"},
}

ESPN_SCOREBOARD_URL = (
    "https://site.api.espn.com/apis/site/v2/sports/soccer/{slug}/scoreboard"
)
SMARKETS_API_BASE = "https://api.smarkets.com/v3"
DEFAULT_LOOKAHEAD_DAYS = 3
REQUEST_TIMEOUT_SECONDS = 20
MAX_RETRIES = 2
DATA_DIR = "data"
