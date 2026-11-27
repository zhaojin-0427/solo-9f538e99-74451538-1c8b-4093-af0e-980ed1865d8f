# 冰球比赛罚时席 API

单场冰球训练赛的罚时席管理服务：FastAPI + SQLite + Docker Compose。
计时员按罚单放行，可登记进球与两分钟小罚、推进时钟查看候罚 / 在计 / 待放行名单、
确认球员离席，以及撤销误记进球并按原时序重算全部罚时。

交互式文档：启动后访问 `http://localhost:8000/docs`（Swagger UI）。

## 启动

```bash
docker compose up --build
# 服务: http://localhost:8000  文档: http://localhost:8000/docs
# SQLite 数据持久化在 compose 命名卷 penalty-data (/data/penalty_box.db)
```

本地无 Docker 时的开发启动：

```bash
python -m venv --without-pip .venv   # 环境已带 pip 时可省略引导步骤
python -m pip install -r requirements.txt
PENALTY_DB_PATH=./penalty_box.db uvicorn app.main:app --reload --port 8000
```

测试：`python -m pytest tests/ -v`（25 个用例：10 个引擎规则 + 8 个 API 端到端 + 7 个记罚合批）。

## 设计要点：事件溯源 + 纯函数重放

数据库里**没有可变的“当前状态”表**，只有一张 append-only 的 `events` 表
（`penalty` / `goal` / `goal_revoked` / `release` / `clock_tick`）。
所有名单与时钟都由 `app/engine.py` 的 `simulate(events)` 按
`(game_second, id)` 排序重放得到——id 是自增主键，即登记顺序。

这直接支撑了撤球需求：撤销进球不是修改旧记录，而是追加一条 `goal_revoked`
事件后整体重放；任何时刻重算结果都一致。

## 写调度：同秒记罚合用一次提交（group commit）

停表后两台终端可能同时登记同一比赛秒的小罚。所有写接口
（记罚 / 进球 / 离席 / 撤球 / 时钟）都先排进 `app/dispatch.py` 的一个
FIFO 写队列，由“先到者担任排水工”的请求线程就地按**接单顺序**串行办理：

- **同秒合批**：处理到一笔记罚单时，把队列里*已经排在一起等候处理*的
  连续同秒记罚一并取出，合用一个 `BEGIN IMMEDIATE … COMMIT`，即一次
  SQLite 提交；单批上限 50 笔。
- **单笔轮到就办**：不设等待窗口、不人为拖延；队列里只有一笔就立即单独提交。
- **交错拆分**：队列中夹在记罚之间的进球或其他写入会打断合批，各自分开提交；
  不同秒的记罚也不并批。
- **各拿各的回执**：同批记罚在同一事务里依次落库，每笔在提交前各自记下自己的
  罚单号、版本和“记到该笔时”的名单，整组提交后分头发回，响应格式不变。
- **整组回滚**：任一笔写库失败，整个事务回滚，组内每笔都收到同一个失败；
  调度器不受影响的继续办理后续请求。
- **读隔离**：查询接口经 `store.read_lock()` 与写事务互斥，只能看到整组
  写入之前或提交之后的完整状态，绝不会读到组内半截数据。

`EventStore.commit_count` / `rollback_count` 记录提交 / 回滚次数，
`tests/test_batch.py` 据此核对合批确实只提交一次。

### 规则落地方式

| 需求 | 实现 |
| --- | --- |
| 时钟不得回退 | 任何写操作的 `game_second` 小于当前重放时钟即 409；时钟 = 事件最大秒数 |
| 同秒先到期，再按登记顺序处理其他操作 | 重放每个秒次的事件前先 `_expire_due(now)`；同秒事件按 id（登记顺序）处理 |
| 每队最多两张同时计时，腾名额按登记顺序补候罚 | 每队一个 FIFO 等待队列，任何状态变化后 `_fill_waiting` 循环补位至 2 张 |
| 进球：失球队在计更多时结束其最早起算罚单，同秒起算按登记顺序 | 比较双方在计数，取 `min(started_at, id)` 的罚单提前结束（`end_reason=goal`） |
| 到期 / 提前结束后凭单号确认离席，同单只记一次 | 仅 `ended` 且未确认可放行；重复确认 409；release 也是事件，重放可校验 |
| 误记进球可撤销，按原时序重算 | 追加 `goal_revoked` 后全量重放，被提前结束的罚单恢复原起止时刻 |
| 已确认离席在当时还不能放行则驳回撤销，保留原罚时 | 写入撤销事件前先做“候选重放”，`violations` 非空则 409 驳回，事件不入库 |
| 重算期间照常记罚和确认离席 | 单进程写锁 + `BEGIN IMMEDIATE` 串行化所有写事务，事件随时可追加，重放始终基于完整日志 |
| 撤球只能按提交时最新记录生效，并发变动提示重试 | 乐观并发：请求带 `expected_version`（即 `/api/state` 的 version），不符则 409 提示重试 |
| 同时到达的同秒记罚合用一次 SQLite 提交 | FIFO 写队列 + 就地排水：相邻同秒记罚合批，一个 `BEGIN IMMEDIATE … COMMIT` |
| 赛务写入按接单顺序处理，夹在其他写入之间的记罚分开提交 | 所有写接口共用同一队列严格按入队顺序办理；合批只合并队首连续同组同秒的单子 |
| 每笔记罚拿到自己的罚单号、版本和记到该笔时的名单 | 批内逐笔落库后即取 `version()` 与名单快照存入该笔回执，整组提交后分头发回 |
| 查询只能看到整组写入前或提交后的完整状态 | 写事务全程持有存储锁，查询走 `read_lock()` 互斥 |
| 写库失败整组回滚、每笔报失败、后续继续办理 | 批内任一异常 → 事务回滚 → 同批每单收到同一异常；调度器继续排空后续队列 |

## API 一览

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| POST | `/api/clock/advance` | 推进时钟（秒），响应含最新三类名单 |
| POST | `/api/goals` | 登记进球（`team` 得分队、`other_team` 失球队、`game_second`） |
| POST | `/api/penalties` | 登记两分钟小罚（队伍、球员号、秒），返回单号 `ticket_no` |
| POST | `/api/penalties/{ticket_no}/release` | 凭单号确认离席（同单一次） |
| POST | `/api/goals/{goal_id}/revoke` | 撤球，需 `expected_version`；冲突驳回 / 版本过期 409 |
| GET | `/api/state` | 时钟 + `waiting` / `timing` / `releasable` + 全量罚单与进球 |
| GET | `/api/penalties?status=waiting|timing|ended` | 罚单过滤 |
| GET | `/api/goals` | 进球记录（含 `revoked` 标记） |
| GET | `/api/events` | 原始事件审计日志 |
| GET | `/health` | 健康检查 |

罚单对象含 `status`（`waiting`/`timing`/`ended`）、`started_at`、`ends_at`、
`ended_at`、`end_reason`（`expired`/`goal`）、`released`、`released_at`。

## 典型时序（见 tests/test_api.py 与 scripts/smoke_http.py）

1. B 队 10s、20s 连吃两罚（在计），30s 第三罚进入候罚队列；
2. 60s A 队进球，B 在计 2 张 > A 在计 1 张，B 最早起算的 1 号提前结束，候罚补位；
3. 70s 凭单号确认 1 号离席；
4. 此时撤该球：候选重放显示 70s 时 1 号其实仍在计（自然终点 130s）→ 409 驳回，原罚时保留；
5. 另一进球在球员自然到期之后才确认离席，撤球重算后离席仍合法 → 成功，罚单改回自然到期。

## 目录结构

```
app/
  engine.py    纯函数罚时重算引擎（无 IO，可单测）
  db.py        SQLite append-only 事件存储（WAL、重入事务、写锁、读锁、提交计数）
  dispatch.py  单进程写调度：FIFO 队列、同秒记罚合批、整组回滚
  schemas.py   Pydantic 请求/响应模型
  main.py      FastAPI 路由与并发/时钟/撤球校验
tests/         25 个 pytest 用例（含 test_batch.py 合批专项 7 个）
scripts/smoke_http.py  真实 HTTP 端到端冒烟脚本（含同秒并发记罚演示）
Dockerfile, docker-compose.yml, requirements.txt
```

## 已知边界 / 未完成项

- 本沙箱内没有 Docker 守护进程，`docker compose up` 未做实机验证；
  已做 YAML 校验、镜像内启动命令与本地 uvicorn 实测一致、容器自带 healthcheck。
- 合批是“已排队即合”的机会式合批，不设等待窗口：并发请求若没赶上同一批
  （例如第二笔到达时第一笔已开始办理），就各自单独提交——结果仍正确，
  只是提交次数偏多。
- 排水工由请求线程就地担任，突发时第一个请求的延迟会包含后续单子的办理
  （均为毫秒级本地事务）；未设独立写线程。
- “失败后继续办理”保障的是普通写失败（如磁盘满、约束冲突）后事务回滚、
  连接仍可用；数据库文件损坏等连接级硬故障不在保障范围内。
- 面向单场比赛单实例设计；多实例水平部署需要把进程内写锁换成数据库级
  串行化（当前已用 `BEGIN IMMEDIATE` + busy_timeout，多实例也能保证单写者，
  但未做跨进程压测）。
- 撤球采用乐观版本号而非长事务，客户端需按 409 提示重新拉取 `/api/state` 后重试。
