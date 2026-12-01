# 展台调平配垫服务

木工在拼展台时，几块台面要拼到同一高度。这个服务登记板脚的未垫高度、现场垫片的
厚度与总片数，按"先少返工、再少用片"的规则开出一张配垫单；已拧紧的脚和实际叠法
会保留在记录里，高度记错时更正后再开单，就会把需要改叠法的紧固脚列为返工。

* 尺寸单位统一为**十分之一毫米**（0.1 mm），全部接口输入输出都是整数。
* 每脚最多叠两片，垫后所有脚必须同高；各厚度用量不得超过登记的总片数。
* 开单只给建议，绝不改动实装记录；找不到可行配法时也照常留一张单并写明原因。

## 启动

```bash
docker compose up --build
```

然后打开：

* 交互式接口文档：<http://localhost:8000/docs>
* 健康检查：<http://localhost:8000/health>

SQLite 文件位于命名卷 `stand-data` 的 `/data/stand.db`，重建容器不丢数据。
删库重来：`docker compose down -v`。

不用 Docker 时：

```bash
python3 -m pip install -r requirements.txt
DATABASE_URL=sqlite:///./data/stand.db uvicorn app.main:app --reload
```

跑测试：`python3 -m pytest -q`（不依赖 Docker，使用临时 SQLite 文件）。

## 数据模型

| 资源 | 说明 |
| --- | --- |
| `shim_types` | 垫片型号：名称、厚度、总片数。至多 4 种，名称与厚度不可重复。 |
| `feet` | 板脚：名称、未垫高度（最新值）、是否拧紧、实际叠法（型号 id 列表）。总脚数 2～6。 |
| `height_records` | 每次登记或更正高度都追加一条，最新的即当前值。 |
| `tightening_records` | 每次登记/撤销紧固都追加一条，保留实际叠法。 |
| `shim_sheets` / `sheet_lines` | 配垫单快照：目标高度、各脚建议叠法、用量、返工脚、单据生成时的脚状态与垫片目录。 |
| `acceptance_sessions` | 接缝实测验收单：前后脚、允许的绝对高差、开测时已紧固脚与时点的快照。 |
| `acceptance_readings` | 提交的原始读数：前后脚、后脚减前脚的高差、误差上限，以及保存时两端实装的锚点。 |

实际叠法用垫片型号 id 表示，例如 `[1, 2]` 表示一片 1 号垫片加一片 2 号垫片。
单据行同时返回 `stack_detail`（型号名与厚度），便于现场核对。

## 求解规则（`app/solver.py`）

1. 枚举所有能让全部板脚同高的目标高度——每脚的可达高度至多 `1 + T + T(T+1)/2`
   个（T ≤ 4），取交集后逐目标做小规模动态规划。
2. 每脚叠法只能是空、单片的某型号、或两片（可同型号）的组合。
3. 紧固脚：
   * 建议叠法与其实际叠法相同 → **保留**，其实装垫片继续计入该型号用量；
   * 不同 → 记为**返工**，原实装垫片释放回库存，新叠法重新占用片数。
   * 连"不垫片"也是一种叠法，所以实际为空、建议为空时不算返工。
4. 目标按字典序比较：`(返工脚数, 总片数)` 最小；再按目标高度、用量向量排序，保证同样
   输入永远得到同一张单。
5. 不可行的情况：没有任何共同高度（`无法用每脚至多两片垫片让所有板脚达到同一高度`），
   或共同高度存在但片数不够（`…总片数不足…`）。

## 在 /docs 试一张"更正高度后的返工单"

以下步骤对应 `tests/test_api.py::test_full_rework_flow_after_height_correction`。

1. `POST /shim-types` 两次：

   ```json
   {"label": "10mm", "thickness_dmm": 10, "total_pieces": 8}
   {"label": "20mm", "thickness_dmm": 20, "total_pieces": 8}
   ```

2. `POST /feet` 三次：A=1000、B=990、C=1000。

3. `POST /feet/1/tightening`（A 已拧紧，实际叠了一片 10 和一片 20）：

   ```json
   {"tightened": true, "actual_stack": [1, 2]}
   ```

4. `POST /sheets`。第一张单：目标 1030，A 保留原叠法，B 叠两片 20，C 叠 10+20，
   `rework_count = 0`，`kept_usage = {"10mm": 1, "20mm": 1}`。

5. 发现 A 的未垫高度记错了 10（十分之一毫米），`POST /feet/1/height-correction`：

   ```json
   {"unshimmed_height_dmm": 1010}
   ```

   高度历史新增一条；A 的 `tightened` 与 `actual_stack` 不变。

6. 再 `POST /sheets`。第二张单：目标 1010，`rework_feet = ["A"]`，
   A 的 `stack = []`（原 30 的叠法必须拆掉），B 补一片 20、C 补一片 10，
   `total_pieces = 2`，`kept_usage` 归零、`new_usage = {"10mm": 1, "20mm": 1}`。
   A 的 `actual_stack` 仍显示 `[1, 2]`，实装记录没有被开单动作改写。

7. `GET /feet/1/records` 可以看到两条高度记录（1010、1000）和一条紧固记录。

若要试无解单据：把两种垫片的总片数改成 1，再开单，会得到 `feasible=false` 与原因，
单据与各脚的实装记录仍然保存。

## 接口一览

| 方法 | 路径 | 作用 |
| --- | --- | --- |
| POST | `/shim-types` | 登记垫片型号（≤ 4 种） |
| GET | `/shim-types` | 列出垫片型号 |
| PATCH | `/shim-types/{id}` | 更正厚度/总片数/名称 |
| DELETE | `/shim-types/{id}` | 删除型号（历史单据保留快照） |
| POST | `/feet` | 登记板脚（总数 2～6） |
| GET | `/feet` | 列出板脚最新状态 |
| GET | `/feet/{id}` | 板脚详情含历史 |
| DELETE | `/feet/{id}` | 删除板脚（历史单据保留快照） |
| POST | `/feet/{id}/height-correction` | 更正未垫高度并留痕 |
| POST | `/feet/{id}/tightening` | 登记/撤销紧固及实际叠法 |
| GET | `/feet/{id}/records` | 高度与紧固记录（最新在前） |
| POST | `/sheets` | 按最新记录开配垫单 |
| GET | `/sheets` | 配垫单列表 |
| GET | `/sheets/{id}` | 配垫单详情 |
| POST | `/acceptance-sessions` | 开测：选两个已紧固的脚、填允许绝对高差 |
| GET | `/acceptance-sessions` | 验收单列表（按当前实装实时判定） |
| GET | `/acceptance-sessions/{id}` | 查单：标出作废读数并给出判定 |
| POST | `/acceptance-sessions/{id}/readings` | 交数：一次至多 30 笔读数 |

## 接缝实测验收（`app/acceptance.py`）

接缝两侧不便直接架尺时，可借开测时已紧固的其他脚间接测量。

1. **开测** `POST /acceptance-sessions`：按顺序给出前脚、后脚（都须已紧固）和允许的
   绝对高差 `tolerance_dmm`。服务把此刻**已紧固**的全部脚及其实际叠法记为基准；
   之后只能在这些脚之间测量。
2. **交数** `POST /acceptance-sessions/{id}/readings`：一次至多 30 笔，每笔填
   `front_foot_id`、`rear_foot_id`、`rear_minus_front_dmm`（后脚减前脚）、
   `error_dmm`（误差上限），尺寸仍是十分之一毫米。读数按提交时的实装原样保存，
   之后不改写；重复交数按批次 `batch_no` 递增。
3. **查单** `GET /acceptance-sessions/{id}`：按同一份已提交实装逐笔标出 `valid` 与
   作废原因，再据此重新计算判定。查单期间现场仍可继续登记实装，不影响已存读数。

计算规则：每笔有效读数视为闭区间 `[高差-误差, 高差+误差]`，全部读数构成一个差分
约束系统。服务用 Bellman-Ford / Floyd-Warshall 求出待验接缝高差（后脚减前脚）的
**精确上下界**，只有当整个 `[min, max]` 都落在 `[-tolerance, +tolerance]` 内才判
`PASSED`，否则 `FAILED` 并给出 `outside_by_dmm`。另有三种状态：

* `INCOMPLETE`：两端之间缺少有效测量路径，`missing_links` 列出需要补测的脚对；
* `CONFLICT`：有效读数无法同时成立（约束图有负环），`conflict.reading_ids` 给出
  一组首尾相接的矛盾读数；
* `PASSED` / `FAILED`：上下界见 `min_dmm` / `max_dmm`，二者均可达。

**作废规则**：读数锚定保存时每端的“脚 + 紧固记录”。开测后只要一端被删除、
撤销紧固、或重新登记紧固，所有锚定到旧实装的相关读数立即作废——即使后来拧回
完全相同的叠法也不会复活；被删后重建的脚即使复用了同一个 id，也按新脚处理。
作废是查询时按当前实装实时判定的，历史读数本身始终保留。

### 在 /docs 对比复紧前后的验收

1. `POST /feet` 登记 A、B、X，并对三者各调一次 `POST /feet/{id}/tightening`
   （`{"tightened": true, "actual_stack": []}`）。
2. `POST /acceptance-sessions`，`{"front_foot_id": A, "rear_foot_id": B,
   "tolerance_dmm": 2}`。
3. `POST /acceptance-sessions/1/readings`：
   `A→X = 1 ± 1`、`X→B = 0 ± 1`，直接量两端得 `[-1, 3]`，`FAILED`（超出 1）。
4. 再开一张 `tolerance_dmm = 100` 的验收单并提交 `A→B = 0 ± 0`、`A→X = 5 ± 0`、
   `X→B = 0 ± 0`，得到 `CONFLICT`，指出这三笔读数首尾相接矛盾。
5. 对 X 再调一次 `POST /feet/{id}/tightening`（即使叠法不变），再 `GET` 第 3 步的
   验收单：两笔读数 `valid=false`，状态变为 `INCOMPLETE`。
6. 复紧后重新开测并直接提交 `A→B = 1 ± 1`，得到 `PASSED`，`[0, 2]`。

对应测试：`tests/test_acceptance_api.py`、`tests/test_acceptance_solver.py`。

## 文件

```
app/solver.py    纯求解器：候选高度枚举 + 每型号用量 DP
app/acceptance.py 纯区间求解器：差分约束求接缝高差的精确上下界
app/models.py    SQLAlchemy 模型（脚、历史、垫片、单据快照、验收单与读数）
app/schemas.py   Pydantic 请求/响应
app/main.py      FastAPI 路由与单据组装
app/db.py        SQLite 引擎、建表、外键开启
tests/           单元、接口、暴力对拍测试
```
