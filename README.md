# 📊 A股每日资讯投资报告平台

每日自动采集A股财经资讯，通过 OpenAI 兼容 LLM 中转接口（默认配置 `z-ai/glm5`，可换其它模型）分析打分，生成持仓追踪、推荐复盘、实盘运营建议，并提供 Web 控制台进行可视化管理。

---

## 目录结构

```
daily_reportplatform/
├── backend/                          # FastAPI 后端
│   ├── app/                          # 新版 API 层（FastAPI + SQLAlchemy）
│   │   ├── api/                      # 路由
│   │   ├── services/                 # 业务服务（pipeline / config / stock_analysis）
│   │   ├── models/                   # SQLAlchemy ORM
│   │   └── utils/                    # 工具（鉴权 / 日志 / legacy 桥接）
│   ├── legacy/                       # 旧版单机脚本（被 app 层包装复用）
│   │   ├── analyzer/claude_analyzer.py     # LLM 打分 + 深度分析
│   │   ├── collectors/               # 新闻 / 行情 / 宏观采集
│   │   ├── tracker/position_tracker.py
│   │   ├── notifier/dingtalk.py
│   │   ├── data/                     # 运行数据（不入库）
│   │   └── output/                   # 历史输出目录（PDF 模块已停用）
│   ├── alembic/                      # 数据库迁移
│   ├── requirements.txt
│   ├── .env.example                  # 环境变量模板（复制为 .env 后填值）
│   └── Dockerfile
├── frontend/                         # Vue3 + Element Plus 控制台
│   ├── src/
│   └── Dockerfile
├── docker-compose.yml
├── nginx.conf
└── start.sh                          # 一键本地启动脚本
```

---

## 快速开始

### 1. 安装依赖

```bash
# 后端
cd backend
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt

# 前端
cd ../frontend
npm install
```

### 2. 配置环境变量

```bash
cd backend
cp .env.example .env
# 编辑 .env，至少填入 BEARER_TOKEN / BASE_URL / MODEL_NAME / ADMIN_TOKEN
```

`.env` 关键字段：

| 字段 | 说明 |
|------|------|
| `BEARER_TOKEN` | LLM 中转接口的 Bearer Token（必填） |
| `BASE_URL` | 中转接口地址，如 `https://your-relay/v1`（必填） |
| `MODEL_NAME` | 模型名（必填） |
| `MAX_TOKENS` | 单次响应最大 token，默认 2000 |
| `ADMIN_TOKEN` | 后台管理鉴权令牌；保护 `/api/config/*`、写类 `/api/pipeline/*` 等接口。**生产必填**，留空则鉴权关闭 |
| `TUSHARE_TOKEN` | Tushare Pro Token（可选） |
| `DINGTALK_WEBHOOK` / `DINGTALK_SECRET` | 钉钉机器人推送（可选，支持多条：每行一个；若只填 1 个 secret，会复用于全部 webhook） |
| `ALPHA_VANTAGE_KEY` / `FINNHUB_KEY` | 国际新闻源 API Key（可选） |

### 3. 启动

```bash
# 仓库根
./start.sh
# 前端: http://localhost:5173
# 后端: http://localhost:8000
# 接口文档: http://localhost:8000/docs
```

### 5. 前端登录受保护接口

打开浏览器访问前端后，在 console 执行（仅一次，浏览器会记住）：

```js
localStorage.setItem('admin_token', '<.env 中的 ADMIN_TOKEN 值>')
```

刷新页面即可访问配置页 / 触发分析 / 下载报告。401 错误大都是这个 token 没设。

---

## 报告结构

| 模块 | 内容 |
|------|------|
| 封面元数据 | 生成时间、数据来源、资讯覆盖数统计 |
| 摘要速览 | 6 个主题板块 × 核心信号 + 市场方向 |
| 高价值深度分析 | Score ≥ 8.0，含市场立场/事实梳理/推论/核心逻辑/操作建议/风险提示 |
| 中价值简析 | Score 6.5–8.0，表格形式简析+建议 |
| 综合风险提示 | 按高/中/低等级分类的市场风险 |
| 操作摘要表 | 重点关注/积极配置/谨慎规避/对冲配置 |

---

## AI 打分体系

10 分制，5 维度加权（权重在「打分配置」页面可调）：

| 维度 | 默认权重 | 说明 |
|------|----------|------|
| 市场影响面 | 30% | 单股(1-3) / 板块(4-6) / 跨板块(7-8) / 宏观(9-10) |
| 信号确定性 | 25% | 已发生事实 > 预期推断 |
| 时效性 | 20% | 当日 > 近3天 > 更早 |
| 可操作性 | 15% | 有明确标的且逻辑清晰 |
| 信息稀缺性 | 10% | 独家/首发 > 广泛传播 |

- Score ≥ 8.0 → 高价值，完整 8 要素深度分析
- Score 6.5–8.0 → 中价值，简析表格
- Score < 6.5 → 过滤不收录

---

## 数据源

| 数据类型 | 来源 | 接口 |
|---------|------|------|
| 财经快讯 | 东方财富 / 同花顺 / 巨潮 | `akshare.stock_news_em` 等 |
| 上市公司公告 | 巨潮资讯 | `akshare.stock_notice_report` |
| 研究报告 | 东方财富 | `akshare.stock_research_report_em` |
| 财经新闻 | 新浪财经 | RSS/JSON |
| 大盘指数 / 资金流 / 融资融券 | 东方财富 / 沪深交易所 | `akshare.*` |
| 宏观（CPI/PPI/PMI/LPR） | 国家统计局 / 央行 | `akshare.macro_china_*` |
| 国际财经（可选） | Alpha Vantage / Finnhub | 自有 SDK |

国内数据源全部免费，国际源需自行注册 Key。

---

## 常见问题

**Q: 触发分析后页面 401？**
A: 受保护接口需要 `X-Admin-Token`。在浏览器 console 执行 `localStorage.setItem('admin_token', '...')` 设置一次即可。

**Q: 配置页里看到 `********` 是什么？**
A: 后端对密钥类字段 GET 返回时统一脱敏。如果不修改保存，原值不会被覆盖；要换密钥就直接填新值后保存。

**Q: AkShare 接口报错？**
A: AkShare 接口随源网站变化，可 `pip install akshare --upgrade` 更新。

**Q: 钉钉/Tushare 未生效？**
A: 检查 `.env` 中 `DINGTALK_WEBHOOK` / `DINGTALK_SECRET` / `TUSHARE_TOKEN` 是否填写；钉钉支持多条 webhook，按“每行一个”填写即可；留空则对应模块自动跳过。

---

## 安全说明

- `.env` 已被 `.gitignore`，**不要把真实密钥提交到仓库**。
- `ADMIN_TOKEN` 留空时鉴权关闭，仅供本机开发。生产部署必须设置强随机串：
  `python3 -c "import secrets;print(secrets.token_urlsafe(32))"`
- 历史从源码迁出的 `BEARER_TOKEN` / `TUSHARE_TOKEN` / `DINGTALK_WEBHOOK` / `DINGTALK_SECRET` 默认值已视为泄露，使用前请到对应平台后台**轮换**。

---

## 许可证

本项目仅供学习研究使用，报告内容不构成投资建议。
