# pg_plan_replay 采集、稳定 ID 回放与在线代价预测

## RCA 精简捕获

RCA 的计划探索和关键决策定位使用 Path capture v9。基数捕获独立开启，用于后续
基数根因调查。前两阶段使用 `cardinality_mode = off` 或 `replay` 时，均无基数捕获文件。

- `paths.jsonl` 只记录候选 `path_id`、`parallel_workers` 和必要的
  `partial` / 代价注入 / 剪枝命中标志。leader 配置在每段文件头保存一次。
- 基数 ID 与实际行数来自 EXPLAIN；注入是否全部命中由同次规划的
  `cardinality_replay_entries` / `cardinality_replay_unmatched` 确认。
- Path 捕获省略子路径、父子 ID、依赖图、条件文本、关系名称和 rows/cost。
  可见节点的顺序与祖先关系以 EXPLAIN 的 `Plans` 树为准。

Path 通道无干预时使用 `capture`；代价注入时使用 `capture_replay`，剪枝时使用
`capture_prune`。基数通道无干预时使用 `off`，注入时使用 `replay`。当前 `.rows` format=2、`.costs` format=4、
`.prunes` format=3；Path ID 已更新为 v3，旧 ID 必须重新采集，不能仅修改文件头。

## 强保护与输出列身份

`plan_replay.penalize_unmatched_paths` 是默认关闭的布尔 GUC。仅在 Path cost replay
生效、有代价输入表时起作用：匹配的候选按文件数值注入；未匹配的候选统一将
startup/total cost 设为有限值 `1e100`。处理位于候选批次的原生裁剪之前，因此也覆盖
本轮新生成、此前 capture 未出现的候选。关闭开关时，未匹配候选维持原生代价。
它不改变 disabled_nodes、参数化、pathkeys 或并行合法性，也不保证 GEQO 枚举某个连接顺序。

该回退不设置 `cost_replay_applied`，不影响显式文件的 entries/applied/unmatched
统计；`cost_penalized_paths` 单独统计抬价候选次数（包括不同 GEQO 轮次的重复候选）。
搜索空间保护可给目标写 `(0, 0)` 并开启此 GUC，其他实验应显式关闭。

Path ID v3 将输出表达式与对应 sortgroupref 组成条目，排序后计算身份。只改变
描述符中的排列，保留重复条目，不修改 PathTarget、实际计划或 SQL 的输出顺序。
其他有顺序语义的属性，例如 pathkeys、连接内外侧及 Append 子路径顺序，继续保留。
新版本使用 cost format=4、prune format=3；旧捕获和输入文件不能直接回放到新版本，
需要新 attempt 重采集，历史报告和原始文件不重写。

```sql
LOAD 'pg_plan_replay';
SET LOCAL plan_replay.path_mode = 'capture_replay';
SET LOCAL plan_replay.path_capture_file = '/absolute/path/protection.paths.jsonl';
SET LOCAL plan_replay.path_replay_file = '/absolute/path/targets.costs';
SET LOCAL plan_replay.penalize_unmatched_paths = on;
-- 在事务中执行普通 EXPLAIN；targets.costs 使用 format=4，只列显式目标。
```

## 捕获与回放模式

无捕获的行数口径不依赖 Gather 或实际 `Workers` 数组。最终 Path 转为 Plan 时，
直接保存该 Path 自身的 `parallel_workers` 和规划时的 leader 参与配置。EXPLAIN
在可用节点输出 `Plan Replay Parallel Workers`、`Plan Replay Leader Participation`
及 `Plan Replay Row Scope Source=selected_path`，可据此计算行数除数 D（见下文）。
仅这些最终计划诊断字段常驻 Plan，不重新捕获候选或改变 precheck。Path workers
可能与 Gather 的 Workers Planned 不同；例如 Gather=2、内侧 Path=1 时 D=1.7。

`plan_replay_last_timing()` 的 `plan_row_scope_version=1` 声明此能力。更新包含 Plan
结构变化，必须完整重编译 PostgreSQL，并重编译安装 pg_plan_replay、pg_hint_plan
等依赖 Plan 布局的扩展；不能只替换旧服务器上的动态库。数据目录保持原样。

`plan_replay.force_path_processing`（布尔值，默认 `off`）可以在不写捕获文件时
保持原有捕获使用的优化器流程。设为 `on` 后，即使 `path_mode=off`，也会放行
`add_path_precheck` / `add_partial_path_precheck`，暂存候选并在原有位置批处理，
计算 Path 身份及诊断计数，然后进行原生剪枝；不会自行启用代价注入、预测或指定
Path 剪枝。原有 capture/replay/predict/prune 模式的行为保持不变。

RCA 在 baseline、探索和搜索空间保护实验中开启此开关；正式基数实验、withdrawal
和最终执行则关闭此开关，并同时关闭 Path 捕获，恢复原生 precheck 与即时竞争。
需要捕获时仍使用 `path_mode=capture` 等模式；只注入基数、不写 `paths.jsonl` 时
使用 `path_mode=off`、`cardinality_mode=replay`。该 GUC 可用于单独控制捕获流程，但正式基数阶段不使用强制放行：
候选必须在原生搜索流程中真实产生并执行。baseline／探索保留的捕获流程不能称为
完全未经改动的原生搜索流程；规划 CPU、内存及文件 I/O 开销也不能视为相等。

```sql
LOAD 'pg_plan_replay';
SET plan_replay.force_path_processing = on;
SET plan_replay.path_mode = off;
SET plan_replay.cardinality_mode = off;
EXPLAIN (VERBOSE, FORMAT JSON) SELECT * FROM pg_catalog.pg_class;
-- 读取统计前关闭，避免统计 SELECT 自身重置上一条语句的计数。
SET plan_replay.force_path_processing = off;
SELECT plan_replay_last_timing();
```

离线采集和回放不需要推理服务。在线 Path 代价预测通过独立 Python 服务完成。
`plan_replay.mode` 保留为旧的 Path 采集与联合回放入口。独立实验、迭代采集和在线预测
使用 `plan_replay.path_mode` 和 `plan_replay.cardinality_mode`：

- Path 协议：采集候选 ID、并行口径和命中记录，以 128 位稳定 Path ID 稀疏回放
  `startup_cost` 和 `total_cost`，或直接剪掉指定候选；候选出现顺序只用于诊断。
- 基数协议：计算普通/参数化基表和连接的逻辑基数身份，以 128 位稳定
  `cardinality_id` 稀疏回放 `rows`；估计调用顺序只用于诊断。

Path 通道支持 `inherit`、`off`、`capture`、`replay`、`capture_replay`、
`predict`、`capture_predict`、`prune` 和 `capture_prune`。
基数通道支持 `inherit`、`off`、`capture`、`replay` 和 `capture_replay`。
默认 `inherit` 继承 `plan_replay.mode` 的回放状态。基数捕获由显式的 `capture`
或 `capture_replay` 打开，输出由 `plan_replay.cardinality_capture_file` 指定。
Path 通道启用、基数捕获或回放期间，可在 EXPLAIN 中查看基数 ID。
Path 的 `capture_replay` 同时读取 replay 文件并追加 JSONL；两个文件必须使用不同绝对路径。

典型迭代配置如下：

| 实验 | `path_mode` | `cardinality_mode` |
|---|---|---|
| 仅基数注入 | `capture` | `replay` |
| 仅代价注入 | `capture_replay` | `off` |
| 联合注入 | `capture_replay` | `replay` |

## 编译与安装

目录按运行职责划分：

```text
pg_plan_replay/
├── Makefile、README.md、control、扩展 SQL
├── src/
│   ├── pg_plan_replay.c
│   ├── cardinality_identity.c
│   ├── online_prediction.c
│   ├── model_client.c
│   └── include/                 # C 端内部头文件
├── build/                       # PGXS 生成物，已被 .gitignore 整体忽略
├── service/                     # Python 在线模型服务
├── tests/                       # Python 单元测试
└── tools/                       # capture/replay 转换工具
```

根目录 Makefile 会在 `build/` 中递归执行 PGXS，所以 `.o`、LLVM `.bc` 和
`pg_plan_replay.so` 都不会写入源码目录：

```bash
make PG_CONFIG=/home/pgdev/postgresql-18.4/Debug/install/bin/pg_config
make install PG_CONFIG=/home/pgdev/postgresql-18.4/Debug/install/bin/pg_config
```

## 在线模型代价预测

C 端按职责拆分：`src/pg_plan_replay.c` 负责模式、离线通道和 planner 生命周期；
`src/cardinality_identity.c` 负责逻辑基数身份；`src/online_prediction.c` 负责模型
Path 序列化、固定批量、原子代价应用及推理统计；`src/model_client.c` 只负责
Unix socket 收发和顺序 costs 数组解析。

### 代码与模型资产边界

本目录不自带 E2E、QueryFormer、ZeroShot、DACE 或 QPPNet 的完整模型代码和
checkpoint。它提供的是 PostgreSQL 接入层、Path JSON 序列化、模型服务框架，以及把
Path JSON 转换为各模型原生 collator 输入的 adapter。

`pg_lcm.zip` 本身同样只包含 PostgreSQL 接入层、server 和 adapter，并不包含 `.pt`
checkpoint 或五种模型的完整源码。当前在线服务复用了它的对接方式，但仍必须通过
`--repository` 指定一个完整的外部 `lcm-eval` 仓库。服务运行时会从该仓库加载：

- `src/models` 和 `src/classes`：模型实现、原生 collator 和配置类。
- `data/models/<model>/<database>/<model>_<seed>.pt`：真实模型 checkpoint。
- `data/runs` 及 dataset 目录：特征统计、表列统计和 E2E/QueryFormer 所需的词向量等资产。

因此，服务进程确实会在本地直接加载 checkpoint 并执行模型 forward，而不是再把请求
转发给另一个推理服务；但模型实现和资产属于外部 `lcm-eval` 依赖。

`/home/pgdev/postgresql-18.4/Debug/lcm-eval` 是当前开发机上已准备好的一份
`lcm-eval` 工作目录，不是 `pg_plan_replay` 的编译产物，也不会由上面的
`make`/`make install` 生成。删除或移动该目录后，除非将 `--repository` 改为另一份完整的
`lcm-eval` 目录，否则真实模型服务无法启动。如果把模型服务部署到远端，这些模型代码、
checkpoint 和统计资产只需存在于远端模型机器。

### 启动本地模型服务

一个服务进程只加载一种模型；切换模型时停止旧进程再使用新的 `--model` 启动。
以当前开发机上的外部 `lcm-eval` 工作目录为例：

```bash
export LCM_EVAL_ROOT=/home/pgdev/postgresql-18.4/Debug/lcm-eval
cd "$LCM_EVAL_ROOT"
export PYTHONPATH=/home/pgdev/postgresql-18.4/src/backend/optimizer/path:$LCM_EVAL_ROOT/src:$LCM_EVAL_ROOT/.deps
export DGLBACKEND=pytorch
export DGLDEFAULTDIR=/tmp/pg-plan-replay-dgl
export MPLCONFIGDIR=/tmp/pg-plan-replay-matplotlib
python -m pg_plan_replay.service.server \
  --model e2e \
  --repository "$LCM_EVAL_ROOT" \
  --database imdb \
  --socket /tmp/pg_plan_replay.sock \
  --device cpu \
  --seed 0 \
  --output-scale 1000
```

PostgreSQL 端启用：

```sql
LOAD 'pg_plan_replay';
SET plan_replay.path_mode = 'predict';
SET plan_replay.cardinality_mode = 'off';
SET plan_replay.model_socket_path = '/tmp/pg_plan_replay.sock';
EXPLAIN (FORMAT JSON) SELECT * FROM pg_catalog.pg_class;
SELECT plan_replay_last_timing();
```

`capture_predict` 还需要配置 `path_capture_file`，并把模型生效后的候选 Path 写入
JSONL。在线基数预测不在当前范围内，但离线基数回放可与 `path_mode=predict` 组合。

预测协议使用一问一答的单行 JSON。请求中的 `paths` 与响应中的 `costs` 完全按数组
位置对应，不发送或校验 request ID、index、stable Path ID。后端只保留 costs 数组
可解析、数量相等和代价为有限正数三项最低安全检查。模型仅覆盖 `total_cost`，启动代价取：

```text
startup_cost = min(native_startup_cost, predicted_total_cost)
```

当前实现固定使用 60 秒单批绝对超时和 256 个 Path 的最大批量。连接、超时、协议
或预测结果异常都会直接终止规划。多个子批次全部成功后才会应用预测，不会产生
半批注入。

每个在线 Path 除原生代价、行数、宽度、关系、并行属性和递归子 Path 外，还会发送
以下可选字段：

- `filter_conditions`：从基础关系的 `baserestrictinfo`、参数化 Path 的
  `ppi_clauses` 和连接 Path 的 `joinrestrictinfo` 提取。结构化节点包含操作符、
  物理表名、物理列名、schema、SQL alias、常量值及其类型 OID；支持
  `AND`/`OR`/`NOT`、普通二元比较、BooleanTest、`IS [NOT] NULL` 和
  `= ANY(array)`（序列化为 `IN`）。`NOT` 会通过操作符 negator 和 De Morgan
  规则转换，不在请求中引入新的 NOT 类别。
- `join_conditions`：同一批 qual 中可以解析为 `Var op Var` 的连接条件。
- `output_columns`：从 `PathTarget` 提取基础列，并标记 checkpoint 支持的
  `COUNT`、`SUM`、`MIN`、`MAX` 和 `AVG` 聚合。
- `sort_keys`、`scan_direction`、`join_type`、`aggregate_strategy` 和
  `partial_mode`：从对应的专用 Path 结构提取。Sort Key 还保留 ASC/DESC、
  NULLS FIRST/LAST、collation OID 和 operator-family OID。
- `relation_identities`：保留每个关系的 RT index、schema、物理表名和 SQL alias；
  `relation_names` 继续保留为旧 adapter 使用的物理表名数组。

qual 的入口与 `end-to-end/benchmark.patch` 一致，都是实际
`RestrictInfo->clause`，并通过 planner range table 解析 Var。在线协议不发送
`FuncExpr` 的文本近似：现有 checkpoint 只能把过滤映射到统计信息中的基础列，无法
准确表达函数结果，因而这类以及其他不支持的表达式会被跳过。`OR` 只在所有分支均可
表达且能映射到模型统计字典时才会使用，避免改变布尔语义。

adapter 只消费对应 checkpoint 已有 featurization 能接收的字段：E2E 使用真实过滤和
输出列，QueryFormer 使用表、过滤和已知连接条件，ZeroShot 使用过滤和输出列，DACE
仍只使用操作符/代价/基数，QPPNet 使用可获得的 scan、join、aggregate、sort 属性。
训练时依赖执行期采样、Sort Method 等 planner 阶段没有的数据仍使用原有默认值；
`sample_vec` 继续使用全零向量。因此新增字段是向后兼容的可选输入，不改变协议版本。

### 当前 checkpoint 不消费的请求字段

请求 JSON 可以比已发布 checkpoint 的输入张量更丰富。下列字段用于保持 planner
语义、诊断或未来模型适配；它们不会因为出现在 JSON 中就自动进入当前模型：

| 请求字段 | 当前不消费它的模型或说明 |
|---|---|
| `path_tag`、`plan_tag` | 五个模型都不消费；模型使用归一化后的 `op_name` |
| `startup_cost` | 五个模型都不消费；DACE/QPPNet 只使用 total cost |
| `parallel_aware`、`parallel_safe` | 五个模型都不直接消费；ZeroShot 使用 `parallel_workers`，QPPNet 依赖并行 operator 名称 |
| `pathkeys` 数量 | 五个模型都不消费；QPPNet 只消费可映射到字典的首个 `Sort Key` |
| `relids`、`required_outer` | 五个模型都不消费 |
| `relation_identities` 以及条件中的 schema/alias | 五个模型都不消费；当前映射仍以物理表名和列名查静态统计字典 |
| `literal_type_oid` | 五个模型都不消费；literal 类型由模型侧 column statistics 决定 |
| Sort Key 的 direction、NULLS、collation/opfamily | 五个模型都不消费；QPPNet 只编码 Sort Key 类别和默认 Sort Method |
| `join_conditions` | 只有 QueryFormer 消费，而且只接受 checkpoint 字典中已有的连接字符串 |
| `output_columns` | ZeroShot 消费列和聚合；E2E 只消费列 ID；QueryFormer、DACE、QPPNet 不消费 |
| `filter_conditions` | E2E、QueryFormer、ZeroShot 消费；QPPNet 仅把它转成 Filter 以推导 Min/Max/Mean；DACE 不消费 |
| `native_total_cost` | DACE 和 QPPNet 消费；E2E、QueryFormer、ZeroShot 不消费 |

因此，增加上述字段本身不会提升不消费它的 checkpoint；要使用它们必须修改
featurization/collator、训练数据和 checkpoint 输入维度并重新训练。

### 模型接受但在线输入仍缺失或使用默认值

下面才是当前实现仍存在的模型输入缺口：

| 模型输入 | 当前在线行为 | 原因或后续方向 |
|---|---|---|
| E2E/QueryFormer 的 1000 位 `sample_vec` | 有过滤时仍发送全零向量 | 训练值来自对基础表样本实际执行谓词；planner Path 本身没有样本命中位图，需要服务持有同版本样本并执行谓词 |
| QueryFormer 的未知 table/join 类别 | table 使用 dummy，未知 join condition 丢弃；最多保留 checkpoint 允许的 6 个过滤节点和 5 个 join | checkpoint 是固定 categorical dictionary 和固定张量形状，不能通过新增 JSON 类别扩容 |
| ZeroShot/E2E/QueryFormer 使用的 table/column statistics | 不从当前 PostgreSQL 实时发送；adapter 读取 lcm-eval repository 中的静态 statistics | 当前数据库统计变化后可能与训练资产不一致；若要补，需要定义统计快照协议并保证与 checkpoint 的表列编号一致 |
| QPPNet `Sort Method` | 使用 checkpoint 字典中的 `quicksort` 或首个默认值 | Sort Method 由 executor 决定，Path 阶段不可知 |
| QPPNet `Hash Buckets`、`Peak Memory Usage` | 当前 Path 树通常没有独立 Hash 节点，也没有填入这两个值 | 它们是执行期指标；planner 只有部分估计量，不能等价替代真实值 |
| QPPNet 根 Join 的 `Parent Relationship` | 根节点没有父角色，使用 `Inner` 兼容值；嵌套 Join 已按 child 位置使用 Outer/Inner | checkpoint 把该字段定义为必需类别，但根节点语义上不存在 parent relationship |

本轮已经补上模型原本接受、且能从现有输入准确计算的 `literal_feature`：`IN`
沿用训练 parser 的逗号数，`LIKE`/`NOT LIKE` 使用 `%` 通配符数量。其余普通比较为 0。

### 表达式协议边界（不等同于模型输入缺口）

以下表达式目前不会被结构化为 filter/join leaf；这表示 C 端协议尚不能准确表达它们，
而不是某个 checkpoint 少接收了一个现成字段：

- 函数或算术结果参与比较，例如 `lower(name) = 'x'`、`a + b > 10`、
  `coalesce(a, 0) = 1`。
- `Param`、SubPlan 或其他非 Const 值，例如 `column = $1`、`column IN (subquery)`。
- `CoerceViaIO`、domain/array coercion 等复杂 cast；目前只透明剥离 `RelabelType`。
- `RowCompareExpr`、`DistinctExpr`、CASE、COALESCE、NULLIF、全文检索、JSON/range/
  spatial 专用表达式。
- `<> ALL(array)`/`NOT IN`、非等值 ANY/ALL，以及包含非常量元素的数组表达式。
- join leaf 只支持直接的 `Var op Var`；函数连接、算术连接、row join、OR join 和
  Subquery/CTE 输出列连接尚不能表达。schema/alias 已保留在 JSON 中，但
  QueryFormer 仍按物理表列和已有 join 字典映射，因此 self join 不能获得新的模型类别。
- Var 必须来自当前查询层级的普通 `RTE_RELATION` 且 `varattno > 0`；系统列、whole-row
  Var、Subquery/CTE/VALUES/Function RTE 输出不支持。

对于 AND，不能表达或不能映射的 conjunct 可以被省略，模型看到的是可表达子集；
对于 OR，任一分支失败就整体回退，避免改变 OR 语义。

### 其他尚未进入在线模型输入的 Path 语义

这些信息 PostgreSQL planner 中部分可取，但当前五个 checkpoint 没有对应编码，所以
本轮没有为了“字段齐全”而重复发送：

- IndexClause、derived/lossy index qual、Index Cond/Recheck Cond 与普通 Filter 的用途区分，
  index selectivity、index total cost 和 index order-by 表达式。
- Hash/Merge 使用的专属 join clauses、Hash `num_batches`、Merge 两侧 sort keys、
  presorted-key 数和 materialize/mark-restore 决策。
- join 的 `inner_unique`、SEMI/ANTI early-stop 因子及不同 child 的 rescan cost。
- Aggregate 的 group keys、`numGroups`、transition/final cost；Window、Unique、SetOp
  等 upper Path 的类型专属字段。
- Limit 的 offset/count 估计，Memoize 的 cache keys/calls/entries，Append/MergeAppend
  的分区及裁剪语义，Gather 的 single-copy 等属性。
- 参数化 Path 目前只有 `required_outer` relids，没有参数表达式和参数来源；也没有
  单独发送 page/tuple/selectivity、PathTarget 表达式文本、typmod 或表达式 collation。

若将来训练新的 checkpoint，应先从这一节选择字段并同时修改 C 协议、adapter、
collator 和训练数据，而不是只扩展请求 JSON。

## 统一采集

```sql
LOAD 'pg_plan_replay';
SET plan_replay.path_capture_file = '/home/pgdev/postgresql-18.4/src/backend/optimizer/path/pg_plan_replay/test/query.paths.jsonl';
SET plan_replay.mode = 'capture';
EXPLAIN ANALYZE SELECT * FROM pg_catalog.pg_class;
SET plan_replay.mode = 'off';
```

捕获采用追加方式，每次规划写入一段完整的 `header → 记录 → end`。
每次实验应使用新的文件路径。执行期间的嵌套 SQL 规划会追加后续段，
第一段对应外层 EXPLAIN 的规划。缺少结束标记或记录数量不符会被拒绝。

Path v9 的文件头及普通候选记录示例：

```jsonl
{"record":"header","format_version":9,"path_id_version":3,"parallel_leader_participation":true}
{"path_id":"7ddc6720f8e6eec1354813d528c9d1f3","parallel_workers":0}
```

一个候选还可能带有 `partial:true`、`cost_replay_applied:true`、
`path_prune_applied:true`；省略表示 false。同一 ID 的并行信息只保存一次，
若后续命中标志增加则追加累计更新记录，读取端按 ID 合并。结束记录包含
`record:"end"`、实际写入的 `records` 数和该次规划的 `stats`。
`stats.paths` 是所有候选处理次数，可以大于去重后的记录数。

Path 段尾 `stats` 保留同次规划的基数回放统计：
`entries` 为加载的唯一 ID 数，`unmatched` 为未命中的唯一 ID 数，`applied` 为命中的估计调用次数。
确认全部注入生效需要 `entries` 等于输入条目数且 `unmatched=0`；不能用调用次数代替命中 ID 数。
部分命中时统计只提供数量，不返回具体未命中的 ID。

EXPLAIN 继续输出最终计划的 `Plan Replay Path ID` 和 `Plan Replay Cardinality ID`。
没有独立 Path 回放入口的包装节点不被当作恢复目标。恢复范围限定为 EXPLAIN
可见且带 ID 的节点，不重建被合并或隐藏的候选 Path 图。

`parallel_workers` 是规划时 Path 的 worker 数。行数除数 D 为：workers=0 时 1；
否则 leader 不参与时为 workers，参与时为 workers + max(0, 1−0.3×workers)。
D 是规划器把关系行数分摊到每个参与进程时使用的系数，不等于实际参与执行的进程数。

Path ID v3 沿用明确的 PathKey/EC 语义序列化：表达式、成员类型、运算族、collation、方向、NULL 顺序；不序列化整个 EC 的派生条件与估价缓存。保留参数化条件、索引、连接条件及子 Path 身份。ID 描述符在语句上下文中分配，GEQO 释放临时 tour 上下文后仍有效。

`.costs` format 4、`.prunes` format 3 与 ID v3 配套，旧版本明确拒绝，必须重新采集；基数协议不变。`plan_replay_last_timing()` 同时公布 ID、Path capture、cost、prune 和 rows 版本（`rows_format=2`），可用于检查能力版本。历史文件不自动升级或覆盖。

ID 使用 SHA-256 的前 128 位。描述符明确排除 cost、rows、selectivity、真实执行
时间、sequence、列表位置和内存地址。Join 的 outer/inner 子 Path 顺序保留，
BitmapAnd/BitmapOr 的子 ID 排序后再参与计算。同一规划中会保存 ID 到规范描述符的
映射；如果两个不同描述符产生相同 128 位 ID，规划立即报错。

## 保存真实执行结果

在 capture 会话中，可以把同一条查询的真实执行结果保存为 JSON：

```sql
LOAD 'pg_plan_replay';
SET plan_replay.path_capture_file = '/home/pgdev/postgresql-18.4/src/backend/optimizer/path/pg_plan_replay/test/query.paths.jsonl';
SET plan_replay.mode = 'capture';

\pset format unaligned
\pset tuples_only on
\o /home/pgdev/postgresql-18.4/src/backend/optimizer/path/pg_plan_replay/test/query.explain.json

EXPLAIN (ANALYZE, BUFFERS OFF, FORMAT JSON)
SELECT * FROM pg_catalog.pg_class;

\o
SET plan_replay.mode = 'off';
```

`BUFFERS OFF` 去掉当前任务不需要的 buffer/block 字段。这样一次执行会得到：

- `query.paths.jsonl`：候选 Path 的 ID、并行信息与命中标志。
- `query.explain.json`：最终执行计划节点的真实行数和执行时间。

`query.explain.json` 中的 `Plan Replay Path ID` 可直接作为稀疏 `.costs` 的键。
把最终计划节点的 `Actual Startup Time`、`Actual Total Time` 连同这个 ID 写入
`.costs`。`Plan Replay Sequence` 仅为诊断序号，不再对应去重后的 JSONL 行号，
也不能用于跨轮代价匹配。按照当前实验约定，真实时间与 PostgreSQL cost 不做额外单位换算。

`Plan Replay Cardinality ID` 是稀疏 `.rows` 的键，值按规划器的行数口径解释：
非参数化估计替换关系行数（`rel->rows`），参数化估计替换每次调用的行数（`ppi_rows`）。
注入值总是关系级行数，不预先除以 D；并行 partial Path 仍由核心估价函数按 D 分摊到
每个参与进程。`Plan Replay Cardinality Sequence` 仅为同轮诊断序号，不参与跨轮匹配。

当前基数 hook 覆盖普通基表、参数化基表、普通连接和参数化连接。Aggregate、Limit
等 upper relation 不在该 hook 范围内，不能为这类节点凭空改写 `.rows`。

## 生成回放文件

采集完成后，使用附带的 Python 工具检查 Path JSONL 并初始化空稀疏输入：

```bash
python3 tools/jsonl_to_replay.py test/query.paths.jsonl
```

默认生成 `test/query.costs` 和 `test/query.rows`。需要自定义位置时使用
`--costs-output` 和 `--rows-output`。调用方从 EXPLAIN 取最终节点的 ID 与真实值，
并按并行口径换算 rows，再追加所需条目。工具可接受第二个基数 JSONL 参数以校验捕获文件。
生成的稀疏 `.rows` 仍由实际执行结果填充。

## 统一回放

代价回放使用 format 4 稀疏文件，只保存具有真实代价的最终计划节点：

```text
# pg_plan_replay_costs format=4
7ddc6720f8e6eec1354813d528c9d1f3 0.006 0.193
a1c23e5c2c978813f737dac41d99cd19 0.244 0.303
```

基数回放同样使用 format 2 稀疏文件：

```text
# pg_plan_replay_cardinalities format=2
4e92e2232e88c62a94f859de00a8d0e4 61559
b5ac0df6711fd014ca85265ce0ea91c8 12936
```

然后在相同的规划器环境下执行同一条语句：

```sql
SET plan_replay.path_replay_file = '/home/pgdev/postgresql-18.4/src/backend/optimizer/path/pg_plan_replay/test/query.costs';
SET plan_replay.cardinality_replay_file = '/home/pgdev/postgresql-18.4/src/backend/optimizer/path/pg_plan_replay/test/cardinality.rows';
SET plan_replay.mode = 'replay';
EXPLAIN SELECT * FROM pg_catalog.pg_class;
SET plan_replay.mode = 'off';
```

两个代价值必须是有限的非负数，并满足 `startup_cost <= total_cost`。当前候选 ID
命中时覆盖代价；新出现或未收录的候选保留 PostgreSQL 本轮原生代价；文件中已经
消失的 ID 被统计为 unmatched，不影响规划。旧的无 ID 两列文件、重复 ID、非法
格式都会立即报错，绝不退回 sequence 匹配。一组采集和回放文件只对应一条顶层
语句，不能由多个 backend 并发读写。

第一版稳定 ID 支持 Seq/Index/Index Only/Bitmap Scan、Nested Loop/Hash Join/
Merge Join、Material/Memoize、Sort/Aggregate/Limit、Append/MergeAppend 和
Gather/Gather Merge。遇到其他 Path 类型会 fail closed 并报告不支持，避免静默
产生不完整身份。

## 按稳定 Path ID 剪枝

剪枝用于验证“优化器是否把更好的候选误排序并淘汰”，不会改写任何 cost。输入文件
是稀疏的稳定物理 Path ID 集合：

```text
# pg_plan_replay_prune format=3
2430f875713b39682743c9a3516729ed
```

`prune` 只执行剪枝；`capture_prune` 还会写出精简候选 JSONL，并在命中的原始候选上
记录 `"path_prune_applied": true`。剪枝发生在候选批次计算稳定 ID 之后、进入原生
`add_path()`/`add_partial_path()` 代价竞赛之前。普通和 partial 候选分别处理，因此
可以准确剪掉并行计划使用的 partial Path，而不需要关闭某一整类 Join 方法。

```sql
LOAD 'pg_plan_replay';
SET plan_replay.path_mode = 'capture_prune';
SET plan_replay.cardinality_mode = 'off';
SET plan_replay.path_prune_file = '/absolute/path/query.prune';
SET plan_replay.path_capture_file = '/absolute/path/query.pruned.paths.jsonl';
EXPLAIN (FORMAT JSON) SELECT ...;
SELECT plan_replay_last_timing();
```

剪枝文件必须使用绝对路径。重复 ID、非法 ID、缺少 header、额外列和空数据行都会
立即报错。未出现的 ID 不影响规划，并计入 `path_prune_unmatched`；命中次数记录在
`path_prune_applied`，同一 ID 若在候选生成中出现多次会全部剪掉。若剪掉了关系的
全部可行 Path，PostgreSQL 会按原生行为报告无法生成计划。

## 基数文件

### 捕获无注入估计

```sql
LOAD 'pg_plan_replay';
BEGIN READ ONLY;
SET LOCAL geqo = off;
SET LOCAL plan_replay.path_mode = 'off';
SET LOCAL plan_replay.cardinality_mode = 'capture';
SET LOCAL plan_replay.cardinality_capture_file = '/absolute/path/cardinality.jsonl';
EXPLAIN (FORMAT JSON) SELECT * FROM pg_catalog.pg_class;
COMMIT;
```

`capture_replay` 在同时设置独立的 `plan_replay.cardinality_replay_file` 时边回放边记录。
使用新的绝对输出路径。每次规划追加一个捕获段，文件头含 `format_version:12` 和
`replay_enabled`，文件尾含本段的 `records`。

每行对应一次估计调用，包含 `cardinality_id`、`kind` 及行数。
工具在同一段内按基数 ID 查找记录。同 ID 的内容一致时共用一条记录，内容有冲突时报告歧义。

| 字段 | 口径 |
|---|---|
| `native_rows` | 当前调用在基数回放之前的估计。注入轮里可能受到下层注入的影响。 |
| `effective_rows` | 当前调用经基数回放后返回的行数，处于调用方最后一次钳制之前。 |
| `estimated_rows` | 应用取整和参数化上限后的估计。普通估计为关系级、并行分摊前的行数，参数化估计为每次调用行数。索引候选的两个 hook 原始值可查，此字段为 `null`。 |
| `cardinality_replay_applied` | 命中基数回放时为 `true`。 |
| `outer_cardinality_id`、`inner_cardinality_id` | 普通连接和参数化连接实际使用的左右输入基数 ID。参数化连接沿具体输入 Path 取 ID。 |
| `outer_aliases`、`inner_aliases` | 本次连接估计的左右输入包含的关系别名，按范围表索引排列。 |
| `aliases` | `base`、`parameterized_base`、`index_match` 当前扫描对象的关系别名。未显式起别名的表使用表名。 |
| `join_type` | 本次连接估计的 `SpecialJoinInfo.jointype`，例如 `inner` 或 `left`。 |
| `restrict_clauses` | 本次估计入口收到的 `restrictlist`，使用表别名和列名显示常见表达式，其余条件保留 PostgreSQL 节点文本。无条件时为 `[]`。 |
| `count_relation` | 普通基表的 schema、表名和继承标记。无法用于计数 SQL 的基表记为 `null`。 |
| `base_tuples`、`base_rows_raw` | v10 的普通基表总行数估计和过滤后未取整的估计。顺序扫描和普通索引扫描共享关系级口径。 |
| `count_clauses` | 各种估计的本层条件 SQL 片段，与 `restrict_clauses` 顺序对应。无条件时为 `[]`，有条件无法还原时为 `null`。参数化条件可引用外侧关系。 |

连接行的输入可能与最终 EXPLAIN 的子节点不同。同一个输入 ID 可能对应多条估计行。

### 从捕获文件生成计数 SQL

用 v12 JSONL 和完整的基数 ID 生成 SQL，可在原数据库的同口径数据快照上运行。

```bash
python3 src/backend/optimizer/path/pg_plan_replay/tools/cardinality_to_count.py \
    /absolute/path/cardinality.jsonl <cardinality_id>
```

如文件包含多个捕获段，传入从 0 开始的 `--frame`。工具输出 SQL，调用方负责执行和超时控制。输入使用
数据库扩展生成的可信捕获文件。第一版支持普通基表和由这些表组成的普通内连接链，
以及可还原的简单列比较、常量过滤（含常量列表 `IN`）、`LIKE`、空值测试和布尔组合。
对普通内连接，`FROM` 用逗号列出基表，`WHERE` 合并各层条件。这样保留重复行，
并让优化器为计数查询选择连接顺序。
遇到不可还原的条件、缺失输入、参数化估计或外连接时，工具返回 `unsupported`。
外连接和参数化估计的条件片段需配合对应的连接结构或外侧驱动来解释。
早期格式的文件需要重新捕获。

### 匹配一个基数目标的实测

用同一数据背景下的无基数回放捕获和实测索引查询一个目标。

```bash
python3 src/backend/optimizer/path/pg_plan_replay/tools/match_actual_rows.py \
    /absolute/path/cardinality.jsonl /absolute/path/actual_rows.json <cardinality_id>
```

输出 JSON。普通连接和参数化连接返回目标和 ID 指向的两个直接输入，扫描返回自身。
每项按 ID 查索引，用 `actual_rows × observation_multiplier` 换算。缺失时附上
该项的计数 SQL 或生成失败的原因。换算后有多个实际值时逐个返回，留待核对。
`--frame` 的用法与计数生成器一致。

### 基数身份与回放

`cardinality_id` 是 `SHA256(canonical logical state)[0:128]`。状态包括查询层级、
RTI/RTE/OID、完整累计条件、EC 规范等价条件、外连接或 Semi/Anti 的左右语义、
参数化来源以及有绑定值的 `PARAM_EXTERN`；排除 rows、cost、width、sequence、物理
Join 方法和 Path 属性。普通 INNER Join 只合并排序去重后的关系/条件 token，因此
同一完整条件不受连接拆分、outer/inner 物理方向或 Nested Loop/Hash/Merge 方法影响。

基数回放文件以稳定 ID 为键，未列出的估计保留 PostgreSQL 原生值：

```text
# pg_plan_replay_cardinalities format=2
32_lowercase_hex_cardinality_id rows
```

同一 ID 可命中多次调用。重复 ID、非法/大写 ID、负数、非有限值、缺失 header 和
旧的一列顺序格式都会立即报错。明确命中的有限正小数 `rows` 保留其精度，
包括小于 1 的参数化平均行数；标记随关系或参数化估计传播，避免并行分摊时再次取整，
EXPLAIN 的 Plan Rows 也保留小数。未命中的原生估计和零值仍沿用 `clamp_row_est()`，
参数化估计仍保留“不超过对应普通关系估计”的核心约束。这不重写索引 AM 的访问成本。

参数化基表扫描现在在 Nested Loop 组合具体输入时绑定外侧逻辑基数 ID。
基数哈希在原有表、过滤、参数条件和 required_outer 之外，增加驱动子树 ID；
使用 `pg_plan_replay_cardinality_id_driver_v2` 域。普通非参数化关系 ID 不变。
上下文绑定发生在普通和部分 Nested Loop 的成本预检查之前；扩展维护的语句级缓存按
关系、required_outer 和驱动逻辑 ID 区分，保留未绑定模板，不修改原生 `rel->ppilist`。
Index Scan、Index Only Scan、Bitmap Heap Scan、Seq Scan 及其 Memoize/Material
包装支持该绑定。参数化 Join、分区重参数化等其他路径尚未扩展此绑定入口。
历史参数化基表 ID 必须重新采集；未绑定的参数化模板不再接受 rows 回放，
不能把旧文件的格式头改一下继续使用。原 rows format=2 文件语法不变。

物理上下文属于具体 `Path`，不从共享 PPI 推断实际驱动方案。绑定后的物理 ID
为原物理描述符追加实际 outer Path 的物理 ID 后计算的哈希，不包含驱动基数 ID
或 rows/cost 数值。克隆时清除旧物理 ID 和候选序号缓存；即使行数未变化，也重新
捕获并匹配代价回放和剪枝。Memoize/Material 包装路径及其扫描子路径一同绑定。
未绑定模板可以采集，但跳过代价回放、剪枝、未命中惩罚和在线预测，直到具体上下文
出现。普通非参数化物理 ID 规则不变；历史参数化物理 ID 需要重新采集。

绑定、PPI 缓存、扫描克隆与重新估价均位于扩展 `src/path_binding.c`。
内核只在 Nested Loop 预检查前调用 `parameterized_scan_bind_hook`，并传递必要的
Path 元数据；小数行数的安全截断与并行传播仍由核心估价函数处理。

安装并重启匹配的内核和扩展后，可执行
`Debug/job/agent-venv/bin/python src/backend/optimizer/path/pg_plan_replay/tests/test_parameter_context.py`
运行隔离 schema 下的定向验证；17b 案例只检查计划及稀疏回放，不做性能测量。
此更新改变内部估计上下文和节点元数据，须停库安装并重编译相关扩展。遇到无法取得实际值的
`PARAM_EXTERN` 时，replay 会拒绝规划，避免错误命中另一组参数值。

这部分移植自 PostgreSQL 13.1 实验代码，但针对 PostgreSQL 18.4 做了接口适配：
没有保留固定长度数组或工作目录相对文件，而是通过上下文化核心 hook 传递关系、输入
Path、`SpecialJoinInfo`、当前 `restrictlist` 和 `required_outer`。`sequence` 仅保留
为同轮诊断信息，不参与 replay。

## 测试产物

测试使用的采集和回放文件统一保存在源码目录下的 `test/`：

```text
src/backend/optimizer/path/pg_plan_replay/test/<case>.paths.jsonl
src/backend/optimizer/path/pg_plan_replay/test/<case>.costs
src/backend/optimizer/path/pg_plan_replay/test/<case>.rows
```

同一用例使用相同的 `<case>` 前缀。不要把用于检查或交付的 `.jsonl`、`.costs`
文件放到 `/tmp`；临时错误注入文件也应在测试结束后从 `test/` 清理。

当前版本提供 `plan_replay_last_timing()`。`paths` 和 `batches` 返回最近一次成功规划
处理的 Path 和关系批次数量；`inference_ms`、`model_batches`、`model_paths`、
`model_applied` 和 `fallbacks` 记录在线预测工作。
`plan_replay_reset_stats()` 用于清空这些统计信息。返回结果还包含
`cost_replay_entries`、`cost_replay_applied` 和 `cost_replay_unmatched`，分别表示
稀疏文件中的 ID 数、当前候选命中次数以及本轮未出现的文件 ID 数；对应的
`cardinality_replay_entries`、`cardinality_replay_applied` 和
`cardinality_replay_unmatched` 提供基数回放统计。

## 身份回归测试

扩展构建完成后，可构建未安装的测试模块并在独立连接执行：

```bash
make -C tests PG_CONFIG=/home/pgdev/postgresql-18.4/Debug/install/bin/pg_config
```

使用 `CREATE FUNCTION pg_temp.identity_test() RETURNS boolean AS '<绝对路径>/tests/pg_plan_replay_identity_test', 'plan_replay_identity_test' LANGUAGE C; SELECT pg_temp.identity_test();` 验证估价和 EC 缓存不改变 ID，真实表达式、类型、排序、参数化和条件改变 ID，以及 GEQO 临时上下文释放后的描述符存活。测试模块不安装、不在生产连接加载。

## Bitmap Index Scan 的身份与候选基数

Bitmap Index Scan 是 `IndexPath` 生成的辅助节点，而不是独立加入关系
`pathlist` 的元组输出候选。旧实现从 IndexScan 临时计划重建它时没有复制
回放身份，而且 EXPLAIN 原先只显示带候选序号的 Path ID。

现在该节点保留原 `IndexPath` 的 Path ID；序号仍然仅表示真实候选的捕获位置，
不会为辅助子节点虚构候选序号。Path ID 的显示不表示该子节点可被独立剪枝或
独立覆盖其位图构建代价；现有剪枝仍要求真实候选及命中证据。

基数使用新增的 `CARDINALITY_ESTIMATE_INDEX_MATCH` 域：规范化索引条件、
部分索引谓词及所需外部参数，和 Heap Scan 的完整关系输出基数分开。
EXPLAIN 用 `Plan Replay Cardinality Scope=index_candidates` 标记。
堆侧的额外 qpqual 不进入该身份，索引条件改变则身份改变。

精确 B-tree 条件可通过现有 rows format=2 入口回放索引匹配数量，更新
`indexselectivity`，供后续 bitmap heap 页数/回表成本估算使用；不会把这个值
写入基表或参数化关系输出行数。当前不重写 AM 内部的索引访问成本公式。
近似 AM（如 GIN）及 lossy IndexClause 仍提供身份，但不提供可注入的精确行数
范围元数据，不能作为观测基数注入的目标。
位图构建不按 Heap Scan 的并行 worker 除数缩放；其候选数除数为 1。

参数化 Bitmap Heap 绑定实际 outer 时，递归克隆其参数化 `bitmapqual` 子树，
包括 BitmapAnd/BitmapOr 中的索引路径。每个克隆清除旧物理 ID 和序号缓存，
索引候选基数 ID 使用实际驱动的逻辑身份，物理 ID 使用实际驱动的物理身份。
索引选择率或成本变化时，逐层重算 AND/OR 和 Heap 成本；仅绑定身份时保留
原生估价。没有参数依赖的子节点继续复用原路径，身份保持不变。
辅助位图子节点不经过独立候选的代价回放、剪枝或捕获批次；它们的身份由父路径
描述符递归计算并由计划节点输出。Heap 输出 rows 与索引候选 rows 仍是两个独立域。

索引候选身份和基数回放通过 `index_cardinality_hook` 在扩展中处理；
`bitmap_index_plan_hook` 负责将元数据复制到辅助计划节点。Bitmap 专属 EXPLAIN
字段使用现有 `explain_per_node_hook` 输出，不在核心 EXPLAIN 中增加特殊分支。

修改了 IndexPath 结构，切换前需停库，完整重编译 PostgreSQL 和依赖该结构的
pg_plan_replay、pg_hint_plan。历史计划文件不会被修改，新增节点身份只在新规划
中可见。现有旧类型 ID 的哈希域未改变。

定向数据库验证（Debug 实例已启动）：

```bash
Debug/job/agent-venv/bin/python \
  src/backend/optimizer/path/pg_plan_replay/tests/test_bitmap_index_ids.py
```

`tests/test_parameterized_bitmap.py before --output <目录>` 和对应的 `after`
阶段用于跨扩展版本比较；`--library <绝对路径>` 可在独立测试连接加载备份扩展，
不需要替换服务器安装。测试使用关闭自动维护的隔离表，手动 ANALYZE 后固定统计，
覆盖参数化单索引、AND、OR、嵌套、混合常量子节点、分数基数、驱动隔离和 Memoize。

该测试在 imdb_job 创建唯一测试 schema 并在结束时删除，保留计划与回放证据到
Debug/job/bitmap_validation_TIMESTAMP。覆盖原生无干预计划一致、ID 稳定性、索引与
堆身份隔离、谓词变化、稀疏注入、BitmapOr、部分索引与近似 GIN 边界。
