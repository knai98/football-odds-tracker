# 足球盘口与双标尺全维预测资料工具

纯 **Python 标准库零第三方依赖** + **零注册免付费 API Key** + **GitHub Actions 智能双频调度**，自动完成多公司盘口提纯、交易所深度过滤、赛前基本面与正式首发采集、SQLite 完场红牌脱敏回测，以及双端输出（Markdown 整理稿 + GitHub Pages 静态交互看盘页）。

## 核心能力架构

1. **S/A 联赛资源分层**（`config.py`）
   - **S 级核心精加工（9 大赛事）**：英超、西甲、意甲、德甲、法甲、欧冠、欧联杯、日职联、澳超（开启相邻副盘同采、Smarkets 挂单深度与 BTTS、基本面与原生 xG、临场双频抓首发与收盘盘口、历史同形态 11v11 胜率回测）。
   - **A 级基础监控（4 大赛事）**：巴甲、墨超、美职联、中超（整点采集主盘、波胆快照与完场归档）。
2. **盘口微观提纯与去噪**（`odds_math.py` / `fetch_oddssafari.py` / `fetch_correct_score.py`）
   - **幂次法（Power Method）赔率去水**：剔除各公司 5%~7% 抽水计算真实共识隐含概率、标准差离散度与极值领防机构；
   - **相邻副盘不断线**：S 级赛事同步拉取主盘紧邻上下各 1 档副盘线逐家报价，解决升/降盘跨线后原盘线水位轨迹断裂痛点；
   - **交易所流动性过滤 + BTTS**：提取 Smarkets 19 项波胆买/卖双边报价、买一档可成交本金（GBP）与市场成交额，自动标记 `< £25` 薄单噪音，并同步采集双方进球（BTTS）去水概率交叉核验。
3. **免注册基本面、原生 xG 与临场正式首发**（`fetch_fundamentals.py`）
   - 自动拉取五大联赛主客场原生高精度 `xG / xGA` 与运气均值回归差值（`G - xG`）；
   - 自动同步 ESPN 实时积分榜、近 5 场战绩、**双方距上一场正式比赛休息天数差（体能疲劳预警）**，以及赛前 45 分钟公布的**正式 11 人首发与替补席人数**。
4. **SQLite 生命周期档案与红牌脱敏回测**（`storage_db.py`）
   - 保留 UTF-8 BOM 的 CSV 表格（Windows Excel 直接双击无乱码）的同时，通过内置 `sqlite3` 维护 `data/football_history.db`；
   - 固化记录每场比赛的 `初盘 -> 首发前盘口(T-60m) -> 临场收盘盘口(T-15m)`，完场自动回填半全场比分与**红牌发生分钟数**；
   - 查询历史同实力区间 + 同变盘趋势的真实胜率时，**自动剔除 60 分钟前早早红牌局**，保证 11v11 回测统计纯净可靠。
5. **双标尺交叉校验与静态交互看板**（`generate_brief.py` / `generate_dashboard.py`）
   - 并列呈现【多公司去水市场共识概率】与【Dixon-Coles 修正式双泊松攻防概率】，当单边绝对偏差 `≥ 8%` 时高亮 `⚡ 分歧关注`；
   - 自动生成 `reports/latest_brief.md`（供 AI 深度复盘）与 `docs/index.html`（单文件零外部依赖交互看盘台）。

## 部署与使用说明

### 1. 开启智能双频定时采集（推荐）
在 `cron-job.org` 将触发频率由每小时改为 **每 15 分钟（`*/15 * * * *`）** 调用 GitHub Actions `workflow_dispatch`：
- **整点（`:00`）**：自动跑全量采集 + 完场结算 + 报告与看板更新；
- **非整点（`:15 / :30 / :45`）**：若未来临场窗口（`T-45m` 首发窗或 `T-15m` 收盘窗）无核心赛事，脚本 **1 秒空跳退出**（零请求、零提交）；若有临场核心赛事，自动秒级定向抓取正式首发与收盘盘口。

### 2. 开启 GitHub Pages 实时交互看盘台
进入 GitHub 仓库 **Settings → Pages**，在 **Build and deployment** 中选择 **Deploy from a branch**，分支选 `main`、目录选 **`/docs`** 并保存，即可在手机或电脑浏览器随时打开交互式实时看盘台（或在本地直接双击打开 `docs/index.html`）。

### 3. 本地命令速查

```bash
# 运行全量单元测试
python -m unittest discover -s tests -v

# 强制执行一轮全维全量采集 + 结算 + 整理稿与看板生成
python run_pipeline.py --mode full

# 模拟智能双频自动路由（整点全量 / 非整点按临场核心赛专采或空跳）
python run_pipeline.py --mode auto

# 仅根据本地现有快照与数据库重新生成 Markdown 整理稿与 docs/index.html
python generate_brief.py
```
