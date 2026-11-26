"""足球盘口定时采集配置模块。

集中管理需要监控的 ESPN 联赛代码、日期窗口以及输出目录等参数。
如需增删联赛，直接修改 LEAGUES 列表即可。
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

ESPN_SCOREBOARD_URL = (
    "https://site.api.espn.com/apis/site/v2/sports/soccer/{slug}/scoreboard"
)
DEFAULT_LOOKAHEAD_DAYS = 3
REQUEST_TIMEOUT_SECONDS = 20
MAX_RETRIES = 2
DATA_DIR = "data"
