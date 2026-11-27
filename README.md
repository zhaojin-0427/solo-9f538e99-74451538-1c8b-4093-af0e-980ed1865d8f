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

测试：`python -m pytest tests/ -v`（18 个用例：10 个引擎规则 + 8 个 API 端到端）。

## 设计要点：事件溯源 + 纯函数重放

数据库里**没有可变的“当前状态”表**，只有一张 append-only 的 `events` 表
（`penalty` / `goal` / `goal_revoked` / `release` / `clock_tick`）。
所有名单与时钟都由 `app/engine.py` 的 `simulate(events)` 按
`(game_second, id)` 排序重放得到——id 是自增主键，即登记顺序。

这直接支撑了撤球需求：撤销进球不是修改旧记录，而是追加一条 `goal_revoked`
事件后整体重放；任何时刻重算结果都一致。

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
  db.py        SQLite append-only 事件存储（WAL、重入事务、写锁）
  schemas.py   Pydantic 请求/响应模型
  main.py      FastAPI 路由与并发/时钟/撤球校验
tests/         18 个 pytest 用例
scripts/smoke_http.py  真实 HTTP 端到端冒烟脚本
Dockerfile, docker-compose.yml, requirements.txt
```

## 已知边界 / 未完成项

- 本沙箱内没有 Docker 守护进程，`docker compose up` 未做实机验证；
  已做 YAML 校验、镜像内启动命令与本地 uvicorn 实测一致、容器自带 healthcheck。
- 面向单场比赛单实例设计；多实例水平部署需要把进程内写锁换成数据库级
  串行化（当前已用 `BEGIN IMMEDIATE` + busy_timeout，多实例也能保证单写者，
  但未做跨进程压测）。
- 撤球采用乐观版本号而非长事务，客户端需按 409 提示重新拉取 `/api/state` 后重试。
