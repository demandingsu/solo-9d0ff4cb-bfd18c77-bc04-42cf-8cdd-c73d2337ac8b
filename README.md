# 定向赛绕行验卡、完赛证与赛前布点核对服务

定向赛赛务 API（FastAPI + SQLite + Docker Compose），包含两套相互独立、共用同一套
分岔/线路设置与同一个 SQLite 库的能力：

1. **赛中验卡发证（原有）**：赛务录入分岔点号、分岔后的两条线路（原线/绕行线）和绕行
   启用时刻；终点按卡号提交电子卡验卡，合格才发完赛证；可查询让全部完赛证继续有效的
   启用时刻范围并更正；已发出的完赛证继续有效。
2. **赛前布点核对（本次新增）**：赛前原线、绕行线各试走一次，交两张试走卡；结合赛务按
   轮次/点位补报的现场抄号，枚举“分岔点 + 两条线路合计至多 9 个不同点位”的整套布点
   （打卡器用这批点号编号、每处一台、每个编号只用一次），逐点列出有整套布点支持的设备
   编号；若该点的点号不在支持集中，即标为**一定装错**。两张卡必须能用同一套布点解释；
   提交两卡或补报后无解则退回并保留原核对；改线即停用当前轮，重新试走后才收新轮补报、
   出结论。

## 快速开始

### Docker Compose（推荐，沿用原启动方式）

```bash
docker compose up --build
```

服务监听 `8000` 端口，交互式文档在 **http://localhost:8000/docs**（Swagger UI 中
“布点核对”分组可直接演示全部新接口）。SQLite 数据库落在命名卷 `race-data`
（容器内 `/app/data/race.db`），原有 `settings/cards/certificates` 与新增的
`recon_rounds/trial_cards/site_reports` 表同库留存，重启不丢数据。

> 本交付环境的沙箱内没有 docker 二进制与 `/var/run/docker.sock`，因此未在此处实际执行
> `docker compose build`；compose 文件已做 YAML 校验，Dockerfile 仍只 `COPY app ./app`
> （新增模块 `app/reconcile.py`、`app/recon_api.py`、`app/recon_store.py`、`app/state.py`
> 会随 `app/` 自动入镜），容器启动命令与本地实测的 uvicorn 完全一致。

### 本地运行

```bash
pip install -r requirements.txt
uvicorn app.main:app --port 8000
# 或指定独立库：RACE_DB_PATH=/tmp/recon.db uvicorn app.main:app --port 8000
```

### 自测

```bash
pip install -r requirements.txt -r requirements-dev.txt
pytest tests/ -q
# 36 个用例全部通过：
#   tests/test_race.py           18 个：原有验卡/发证/重试/换卡/更正冲突（未改动其行为）
#   tests/test_reconciliation.py 18 个：布点核对全部规则与三个必测场景
```

### 端到端演示脚本

服务启动后：

```bash
bash scripts/demo.sh            # 原有赛中验卡/发证/更正流程（11 步）
bash scripts/demo-reconcile.sh   # 新增赛前布点核对（12 步，见下文“实测结果”）
```

两个脚本都可用 `BASE_URL=http://host:port` 指向非默认地址。

---

## 一、赛前布点核对业务规则

### 1. 布点模型（求解的前提）

- 布点设置沿用 `PUT /api/settings` 的 `fork_point / original_route / detour_route`。
- **分岔点与两条线路合计最多 9 个不同点位**：录入设置时由 Pydantic 校验，超过 9 个直接
  `422`。
- 打卡器用这 ≤9 个点号编号：点号集合 `P` 就是设备编号集合；**每处点位一台、每个编号
  只用一次**，所以“点位 `p` 上实际装的设备编号”是一个双射（排列）`π: P → P`。
  - 装对：`π(p) = p`（编号 p 的设备就在点位 p）；
  - 装错：`π` 是别的排列（设备被换位/错装）。
- 赛务补报的“现场抄号”是硬约束 `π(点位) = 抄号`，按轮次与点位报送，核对只计入本轮
  **已采纳（adopted）** 的补报。

### 2. 试走卡匹配规则

- 原线、绕行线**各交一张**试走卡；每张卡 **最多 80 笔**（超出 `422`）。
- 严格**按卡内顺序**匹配“从分岔点起的完整线路”：
  `L_原 = [分岔点] + original_route`，`L_绕 = [分岔点] + detour_route`。
- 线路点号序列（在候选布点 `π` 下换算成设备编号序列）须是卡内设备编号序列的**子序列**：
  - **多打可跳过**（卡中无关/多余打卡不影响匹配，例如布点外的 888）；
  - **重复经过同一点须分次打卡**（线路中同一站点出现几次，卡中就要按序匹配到几次）；
  - 不按打卡时刻重排（与赛中验卡的“同秒依卡内顺序”不同，试走核对只认卡内顺序；
    `time` 字段可选，仅留档）。
- 两张卡必须被**同一个排列 `π`** 同时解释——这就是“两张卡须能用同一套布点解释”。

### 3. 求解与逐点结论

`app/reconcile.py` 为纯函数求解器：`|P| ≤ 9`，枚举全部排列（至多 `9! = 362880`），
用子序列自动机（next-occurrence 表）做 O(线路长度) 匹配，叠加补报硬约束，统计满足全部
证据的排列数与每个点位的设备编号支持集。

`GET /api/reconciliation`（或提交接口响应里的 `check`）逐点返回：

| 字段 | 含义 |
| --- | --- |
| `point` | 设计点位号（也是应有设备编号） |
| `supported_devices` | **有整套布点支持的设备编号列表**（该点位在所有可行排列中可能装的编号） |
| `certain_device` | 支持集恰有一个时的确定设备号，否则 `null` |
| `verdict` | `confirmed_correct`（支持集恰为 `[p]`）/ `confirmed_wrong`（`p` 不在支持集）/ `ambiguous`（含 `p` 但还有别的可能） |
| `definitely_wrong` | **该点的点号 `p` 不在其支持设备集中 → 一定装错**（题目规则的直接落地） |
| 顶层 `definitely_wrong_points` | 全部“一定装错”的点位号 |
| `solution_count` / `example_layouts` | 可行整套布点数量（精确）与最多 5 个示例排列 |

无解时返回 `reason` 与诊断：`card_route_mismatch`（某张卡单独都无法匹配完整线路）、
`no_shared_layout`（**两卡各自可解但没有共用排列**，响应带两张卡各自的可行示例）、
`report_conflict`（已采纳补报同点异号/指向布点外）、`constraints_inconsistent`。

### 4. 轮次、补报与“退回并保留原核对”

- 轮次 `recon_rounds` 单调递增，**当前轮 = 轮次号最大的一行**，状态：
  `open`（受理中）/ `suspended`（改线停用）/ `superseded`（显式开新一轮后旧轮）。
- 首次交试走卡（不带 `round_no`）自动建第 1 轮；也可显式 `POST /api/reconciliation/rounds`
  开新一轮（旧 `open` 轮转 `superseded`）。
- 补报 `POST /api/reconciliation/reports` 提交即 `adopted`，随后立即用
  “两卡（若已齐备）+ 本轮全部 adopted 补报”求解：
  - **有解**：更新该轮最近成功结论 `last_result`，返回 201 与最新总览；
  - **无解**：本次补报改记 `rejected` 并留冲突原因（**不计入核对**），事务照常提交留痕，
    接口返回 **409 `reconciliation_no_solution`**，响应 `retained_check` 带上一套保留的
    成功结论；总览里 `check` 仍是原核对。撤回补报用 `DELETE /api/reconciliation/reports/{id}`。
- 交单卡（`POST /trial-cards`）或一次交两卡（`POST /trial-walk`）同理：卡写入 SQLite
  留存；若凑齐两卡后无解，返回 409 与诊断（含 `retained_check`），不覆盖原成功结论。
  总览派生状态 `state`：`no_round / collecting（卡未齐）/ ready（结论与当前输入指纹一致）/
  retained（有旧结论但当前卡已改且未出新解）/ no_solution / suspended`。
- **新一轮试走受理后只收新轮补报**：补报/交卡显式带旧 `round_no` 返回
  409 `round_not_current`；旧轮详情仍可 `GET /rounds/{n}` 留档查阅。

### 5. 改线停用

`PUT /api/settings` 只要 `fork_point / original_route / detour_route` 任一变化
（仅改 `activation_time` 不算），就在同一事务内把当前轮置为 `suspended`
（`suspended_reason="fork_or_route_changed"`），并在 PUT 响应
`reconciliation_round_suspended` 中告知被停用轮号：

- 停用期间 `POST /reports` 与 `POST /check` 返回 409 `round_suspended`；
- 不带 `round_no` 重新交试走卡/两卡时，**自动开新一轮**（备注“分岔点/线路变更后重新
  试走，自动开新一轮”），按新布点求解出结论；
- 注意：赛中完赛证一旦发出，`PUT /api/settings` 仍按原规则 409 锁定（布点核对是赛前
  流程，与发证流程互不干扰）。

---

## 二、赛中验卡发证规则（原有，保持不变）

**验卡（`POST /api/cards`）**

- 分岔点须恰有一笔打卡，否则不合格；
- 只核对分岔后的打卡：按时刻排序，同秒依卡内顺序，取严格排在分岔点那笔之后的记录；
- 过分岔时若已到启用时刻（过岔时刻 ≥ 启用时刻）按绕行线验，否则按原线验；
- 线路点号序列须是分岔后打卡序列的子序列：多打可跳过，重复经过一站须分次打卡；
- 合格才发证；**原卡重试返回原证**（同卡号同记录，幂等）；**同号换卡退回**（409）；
- 不合格的原卡也会留存（422 退回本次请求），更正启用时刻后可用原卡重试，按新状态重新验卡。

**更正启用时刻（`POST /api/settings/activation-time`）**

- `GET /api/settings/activation-time/valid-range` 查询让全部完赛证继续有效的启用时刻范围，
  并给出限制上下界的证号（走绕行线的证要求 `启用时刻 ≤ 过岔时刻` 构成上界；走原线的证
  要求 `启用时刻 > 过岔时刻`（整数秒即 ≥ T+1）构成下界；两线都满足不约束）；
- 改时越界返回 409（响应带有效范围和原时刻），继续用原时刻；
- 更正和发证以各自生效时的状态为准，不追溯、不预支。

## API 一览

### 赛务/终点（原有）

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| PUT | `/api/settings` | 录入分岔点、两条线路、启用时刻（≤9 不同点位；发证后锁定；改线会停用布点当前轮） |
| GET | `/api/settings` | 查看当前设置 |
| GET | `/api/settings/activation-time/valid-range` | 全部完赛证继续有效的启用时刻范围及限界证号 |
| POST | `/api/settings/activation-time` | 更正启用时刻（越界 409 退回） |
| POST | `/api/cards` | 按卡号提交电子卡：201 新发证 / 200 原卡重试 / 409 同号换卡 / 422 不合格 |
| GET | `/api/cards/{card_number}` | 查看登记的原卡及其完赛证 |
| GET | `/api/certificates` | 列出全部完赛证 |
| GET | `/api/certificates/{cert_no}` | 按证号查看完赛证 |

### 赛前布点核对（新增，主契约前缀 `/api/reconciliation`）

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/api/reconciliation` | 当前轮总览：轮态、两卡、全部补报、保留结论 `check`、最近尝试、派生 `state` |
| POST | `/api/reconciliation/rounds` | 显式开新一轮 `{note?}` → 201 |
| GET | `/api/reconciliation/rounds` | 全部轮次（含每轮有无两卡、已采纳补报数、状态） |
| GET | `/api/reconciliation/rounds/{round_no}` | 某轮详情：布局快照、两卡、补报、结论留档 |
| POST | `/api/reconciliation/trial-cards` | 交一张试走卡 `{route:"original"\|"detour", round_no?, card_number?, records:[{point,time?}]}`（≤80 笔） |
| POST | `/api/reconciliation/trial-walk` | 一次交原线+绕行线两卡 `{round_no?, original:{...}, detour:{...}}` 并立即核对 |
| POST | `/api/reconciliation/reports` | 按轮次+点位补报现场抄号 `{round_no?, point, device_number, reporter?, note?}` → 201；无解 409 并把该补报记 `rejected` |
| GET | `/api/reconciliation/reports?round_no=` | 补报列表（默认当前轮，含 adopted/rejected） |
| DELETE | `/api/reconciliation/reports/{report_id}` | 撤回一条当前轮补报并重新核对 |
| POST | `/api/reconciliation/check` | 对当前轮用已存两卡+全部 adopted 补报立即重新出结论（无解 409 带 retained） |

等价短路径别名（同一处理函数，方便现场脚本/外部系统接入，同样出现在 /docs）：
`POST /api/trial-cards`、`POST /api/trial-walk`、`POST/GET /api/reports`、
`GET/POST /api/layout-check`。

典型请求体：

```bash
# 两张试走卡（卡内顺序即匹配顺序；time 可选）
curl -X POST localhost:8000/api/reconciliation/trial-walk -H 'Content-Type: application/json' -d '{
  "original": {"records": [{"point":100},{"point":102},{"point":888},{"point":101}]},
  "detour":   {"records": [{"point":100},{"point":111},{"point":112},{"point":111}]}
}'

# 现场抄号补报（点位 101 处抄到设备 102）
curl -X POST localhost:8000/api/reconciliation/reports -H 'Content-Type: application/json' \
  -d '{"point":101,"device_number":102,"reporter":"巡检甲"}'
```

## 存储（SQLite，路径由 `RACE_DB_PATH` 指定，默认 `app/data/race.db`）

原有表：

- `settings`：单行，分岔点、两条线路（JSON）、启用时刻、更新时间；
- `cards`：赛中卡号为主键的原卡（规范 JSON，用于换卡比对与有效范围重算）；
- `certificates`：完赛证 `CERT-0001…`、卡号唯一、过岔时刻、发证时启用时刻与所按线路。

新增表（`db.init_db()` 以 `CREATE TABLE IF NOT EXISTS` 自动建表，旧库平滑升级）：

- `recon_rounds`：轮次号自增主键、`status`、备注/停用原因、`layout_snapshot`
  （该轮布点快照）、`last_result_json`（**最近成功核对结论，即无解时保留的原核对**）、
  `last_attempt_json`（最近一次求解尝试与无解诊断）、时间戳；
- `trial_cards`：`(round_no, route)` 主键，每轮每条线路一张最新卡（重交覆盖），
  `records` 为保持卡内顺序的规范 JSON，`punch_count` 留档；
- `site_reports`：补报流水，`round_no + point + device_number`、
  `status=adopted/rejected`、`conflict_reason`、报送人与时间；核对求解只读取 adopted。

发证/更正/布点核对的判定与落库都在同一进程锁 `app.state.STATE_LOCK` + 单事务内完成。

---

## 交付核对：做成的功能、实测结果与余项

### 做成的功能（对照题目逐条）

1. **布点核对 API**：`/api/reconciliation` 全套 10 个主接口 + 6 个别名路由，全部在
   `/docs`（Swagger，中文分组“布点核对”）可见可试。
2. **≤9 不同点位 / 编号唯一性模型**：`SettingsIn` 校验并在求解器内二次兜底；求解器以
   排列双射表达“每处一台、每个编号只用一次”。
3. **两张试走卡、每张 ≤80 笔**：Pydantic `max_length=80`；原线/绕行线各一个槽位，
   支持单卡提交与一次交两卡。
4. **匹配规则**：严格卡内顺序匹配 `[分岔点]+完整线路` 的子序列；多打跳过、重复站分次
   打卡（子序列自动机实现，贪心完备）。
5. **同一套布点解释**：单排列同时约束两卡 + 全部 adopted 补报；枚举 ≤9! 全部排列，
   精确给出解数、示例与逐点设备编号支持集。
6. **逐点结论与“一定装错”**：`point` 列出 `supported_devices`；点号 `p` 不在支持集时
   `definitely_wrong=true`（并区分 confirmed_correct/confirmed_wrong/ambiguous）。
7. **轮次 + 点位补报**：补报带轮次与点位；核对计入本轮全部 adopted；冲突补报自动改记
   rejected 留痕、409 退回且原结论保留；支持撤回。
8. **无解退回保留原核对**：卡/补报触发无解时不覆盖 `last_result`，409 响应带
   `reason/conflicts/diagnostics/retained_check`；卡与 rejected 补报仍 SQLite 留存。
9. **新一轮只收新轮补报**：当前轮单调最大号；旧轮显式报送/交卡 409 `round_not_current`；
   显式开轮与改线后自动开轮两条路径。
10. **改线停用**：PUT 设置中分叉/线路变化即在同事务停用当前轮；停用期补报/核对 409
    `round_suspended`；重新试走自动开新一轮再出结论；仅改启用时刻不停用。
11. **SQLite 留存当前试走卡与已采纳补报**：3 张新表，已用直接查库与“重启 TestClient”
    测试验证跨进程/跨重启留存。
12. **沿用 Docker Compose + /docs 演示**：compose/Dockerfile 启动方式与端口/卷不变；
    新增 `scripts/demo-reconcile.sh` 端到端演示。
13. **三个必测自测场景**（`tests/test_reconciliation.py`）：
    - `test_two_cards_each_match_but_no_shared_layout_*`：构造共享点 101 归属矛盾的
      6 点布局，两卡单独均可解（诊断给出各自示例排列），共用无解 `no_shared_layout`；
    - `test_conflicting_reports_rejected_and_previous_check_retained` 与
      `test_report_contradicts_cards_then_corrected_report_accepted`：同点异号补报
      409 `report_conflict`、后报留 rejected、原核对逐点结论不变；更正补报 201 采纳；
    - `test_layout_change_suspends_round_and_rewalk_starts_new_round`：改线后
      round 1 suspended、补报被拒、重走自动开 round 2 并按新布局出结论。

### 实测结果（本环境真实执行）

- **自动化测试**：`pytest tests/ -q` → **36 passed**（原有 18 + 新增 18），约 3 秒。
  覆盖输入约束、恒等安装、101/102 互换精确定位、多打跳过、重复站分次、补报消歧、
  补报冲突与保留、轮次规则、改线停用/新一轮、80 笔与 9 点上限、跨重启持久化、别名路由、
  删除补报的无解分支。
- **真实 HTTP 端到端**（uvicorn + 全新 SQLite，`bash scripts/demo-reconcile.sh`）：
  14 次调用状态码序列与预期完全一致：
  `200(录入) 200(两卡换位结论) 200(总览) 409(补报与卡矛盾,带 retained) 201(采纳111→111)
  409(同点补报冲突 report_conflict) 201(更正101→102) 200(改线,回显 suspended=1)
  200(总览 suspended) 409(停用期补报) 409(两卡无法共用 no_shared_layout,带两卡各自可解诊断)
  200(新一轮一致两卡出结论) 200(轮次留档) 200(别名)`；`GET /docs → 200`。
  关键结论实测：换位用例唯一解 `{100:100,101:102,102:101,111:111,112:112}`，
  `definitely_wrong_points=[101,102]`，且逐点 `certain_device` 分别为 102/101。
- **旧流程回归**：同一代码上跑 `scripts/demo.sh`，状态序列与基线一致
  （200/201/200 重试/409 换卡/201/422/200 范围/409 越界/200 更正/201/200），
  原 18 个测试全绿。
- **持久化直查**：演示库 `recon_rounds=2、trial_cards=4、site_reports=4`
  （round1 两条 rejected + 两条 adopted），旧表 `settings/cards/certificates` 同库正常。
- **求解性能**：常规紧序列卡片为毫秒级（整套 18 个测试含多次 TestClient 启停约 2.8s）；
  构造的病态上界（9 点、两卡各 80 笔且含全部编号导致 362880 个解）单次求解约 2.4–2.7s
  （子序列自动机优化后；朴素枚举约 6.6s）。赛事实配线路长度与打卡数远小于该病态规模。

### 余项与边界

- 本沙箱无 Docker 守护进程/二进制，未实际执行 `docker compose build/up`；已校验
  compose YAML、确认 Dockerfile 自动包含新模块，并用与容器相同的 uvicorn 命令完成实测。
  交付环境有 Docker 时按 README 首节即可起服务与 /docs。
- 未做鉴权/签章（沿用基线“内网可信”假设）；赛务补报与轮次操作上线前应加令牌/mTLS 与
  操作审计（补报流水已留 reporter/note/时间，可作为审计基础）。
- 求解器按题目“至多 9 个不同点位”做全排列枚举；若未来点位上限放开，应改为
  CSP/约束传播或带剪枝的 DFS（逻辑层 `app/reconcile.py` 与 Web/DB 已解耦，可替换）。
- 补报目前为“提交即采纳 + 冲突自动 rejected 留痕 + 可撤回”，没有独立的人工待审/批准
  工作流；如赛务需要“先登记后采纳”，可在 `site_reports.status` 上扩展 `pending/adopted`
  与采纳接口，求解器只需继续只读 `adopted`。
- 布点核对针对赛前、且与赛中发证流程隔离：已发完赛证后整体设置仍锁定（原规则），
  布点轮次的改线停用不影响已发证书与启用时刻更正逻辑。
- 旧业务的完赛证仍不支持撤销/作废、证号固定 `CERT-%04d`（沿用基线，未在本次范围内）。
