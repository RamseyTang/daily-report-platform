# Windows 迁移说明

跨电脑 Agent 接管前还必须阅读根目录 `AGENT_HANDOFF_WINDOWS.md`。该文档记录前期运营基线、当前账户事实、Agent 职责、首轮验收和未解决风险。

## 迁移包内容

迁移包保存当前源码（包括未提交改动）、Git 历史 bundle、业务数据库、历史 K 线、legacy 状态、缓存、归档备份、报告和 `backend/.env`。`backend/.env` 含真实密钥，不得上传网盘、GitHub 或聊天工具。

以下目录不会打包，因为它们是 macOS 生成且不能在 Windows 复用：

- `backend/.venv`
- `frontend/node_modules`
- `frontend/dist`
- `.run`
- Python/pytest/Vite 编译缓存和 `.DS_Store`

这些内容会由 Windows 安装脚本重建，不影响业务历史。

## Windows 前置条件

1. Windows 10/11 x64，建议开启 NTFS 长路径支持。
2. Python 3.12 x64（也支持 3.11），安装时勾选 `Add Python to PATH`。
3. Node.js 22 LTS（20 LTS 也可）。
4. 至少预留迁移包解压后体积的两倍空间；当前项目数据量约 17GB。
5. 不要把项目放在 OneDrive 同步目录，SQLite、锁文件和大批历史 K 线可能被同步占用。

## 首次启动

在 PowerShell 中进入项目根目录：

```powershell
Set-ExecutionPolicy -Scope Process Bypass
.\windows\setup.ps1
.\windows\start.ps1
```

浏览器访问 `http://127.0.0.1:5173`。默认只监听本机，不修改 Windows 防火墙，也不暴露公网。

停止服务：

```powershell
.\windows\stop.ps1
```

离线检查迁移文件：

```powershell
.\windows\verify.ps1 -Offline
```

服务启动后检查：

```powershell
.\windows\verify.ps1
```

## 数据一致性

- 主数据库使用 SQLite 在线 backup API 创建一致性副本，不直接复制可能处于 WAL 写入中的文件。
- tracker 状态、历史行情、报告和归档按打包时文件状态保留。
- `backend/.env` 原样保留，因此 AI、钉钉、TradingEasy 和行情源配置可延续。
- macOS 进程、PID 和虚拟环境不会迁移；Windows 会创建新的 `.venv` 和 `node_modules`。

## Git 历史

迁移包不直接携带 `.git` 目录，以规避 Windows 路径长度问题；根目录的 `daily_reportplatform.git.bundle` 保存全部已提交历史。当前未提交文件已经直接包含在源码目录中。

如需在 Windows 恢复 Git 元数据，先备份当前目录，再执行：

```powershell
git init
git fetch .\daily_reportplatform.git.bundle main:refs/heads/main
git symbolic-ref HEAD refs/heads/main
git reset --mixed main
```

上述命令只恢复 `main` 的已提交历史，并把迁移包中的未提交文件保留为工作区改动。若只运行项目，不需要恢复 `.git`。

## 故障恢复

### 2026-09-07 常驻启动与日志

`windows/install-service-task.ps1` 注册本项目路径对应的唯一 Windows 任务，使用当前用户交互登录身份、普通权限和隐藏窗口。任务立即启动，并在该用户登录后启动；注销、关机期间不保证运行，不是系统级无人值守服务。默认仅监听本机。

守护进程独占文件锁，发现已登记的子进程退出后成对停止，由任务计划程序最多重试三次、间隔一分钟。它不自动开始每日研究、提交手动 task 或下 live 订单；已有 tracker 监控维持项目既有开关。`windows/stop.ps1` 停止服务并禁用该任务；重新启用运行安装入口。

`windows/start.ps1` 对已健康的自有服务直接返回，显式 `-Restart` 才重启。PID 与进程创建时间必须同时匹配才允许停止；旧 PID 缺身份文件时拒绝杀进程，需人工核验后接管。启动前将四个原始日志重命名为带时间戳的日志，不再覆盖。检查 `.run/supervisor.log`、当前 stdout/stderr 和任务的 LastTaskResult。

本轮观察：普通权限端口查询为空不是断服证据，必须交叉检查 HTTP 健康和有权限的进程查询。历史退出根因尚未证实；不能将新的守护机制写成已经定位了所有断服原因。

- 后端未启动：查看 `.run\backend.stderr.log`。
- 前端未启动：查看 `.run\frontend.stderr.log`。
- 端口占用：运行 `Get-NetTCPConnection -LocalPort 8000,5173` 查明进程，不要盲目结束其他程序。
- Python 依赖安装失败：确认使用 3.11/3.12 x64，不建议用 3.13/3.14。
- 数据库异常：先停止服务，再用 `backend\data\archive` 中最近的备份恢复；不要在服务运行时覆盖主库。
- 杀毒软件持续扫描数据库或 K 线目录时，可仅对本项目目录添加本地排除项，不要关闭全局防护。

## 无感迁移边界

源码、业务数据、密钥和运行口径可以完整迁移；首次安装 Python/Node 依赖和重新创建平台专属运行环境不可省略。迁移后应先离线验证，再启动并检查系统诊断、最近持仓、待触发池、手动 AI 模式和钉钉配置，确认无误后再继续新一轮分析。
