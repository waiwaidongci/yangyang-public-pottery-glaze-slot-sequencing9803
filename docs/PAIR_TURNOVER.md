# 两只干陶坯晚班交接：联合排程（pair turnover）

南间晚班交接只剩**一张台面**和**两架**：小坯两架都放得下且最早领取，大坯尺寸超限、只能进宽架 `rack-East`，错过就要等下一窑。若按单坯独立推荐的默认顺序先排小坯，同分按选项标识排序会把 `bench-A+rack-East`（宽架）判给小坯，大坯随后落空。

`recommend-glaze-turnover-pair`（别名 `recommend-glaze-turnover-batch`、`recommend-paired-glaze-turnover`；同一动作也接受 `recommend-glaze-turnover` 携带 `pieces` 列表）把两只坯作为**一个联合安排**求解：

1. 每只坯先按既有规则校验事实（无完工回报 → `ready_completion_unconfirmed`；未来完工时间 → `completion_timestamp_in_future`）、房间/釉面、尺寸与资源时段。
2. 枚举两只坯在 `台面 × 架位` 上的全部组合，并枚举共用台面的先后次序；台面占用按 `[上釉开始, 上釉完成 + 清理缓冲)` 半开区间顺序衔接，架位占用按 `[入架开始, 最晚领取)` 做区间冲突判定。
3. 排序优先保证两只都排入；必须取舍时按 `constrained_first`（默认：可选架位越少、越受约束的大坯优先，其次最早领取）保住一只；也可用 `policy=earliest_pickup` 或 `order=["大坯","小坯"]` 显式指定。
4. 每只坯在响应的 `pieces` 中都有独立结果：`status=scheduled` 时带与单坯计划同构的 `option`（含 `claims`、`evidence`、事实版本钉选）；`status=excluded` 时带稳定 `reason_code`、中文 `reason` 与 `blocked_by`/`contested` 证据。排不进的一只不会拖垮另一只，顶层 `pair_status` 为 `both_scheduled` / `partial` / `no_match`，`summary` 用中文说清保住谁、另一只为何落空。

## 占用边界与重试、失效

- 规划只读取 `work_handoffs` 中 `approved`/`completed` 的 `work_claims`（`pairing.approved_claims`，带交接单号）。仅 `open` 进入审查、尚未审批的候选没有 claim 行，**不占资源**；取消释放、完结保留为实际使用记录的既有语义不变。
- pair 请求以 `pair_id`（或 `plan_id`）+ 输入摘要做自然键幂等：同一请求重试原样返回已存安排，不新增 `pair_plans` 行、不改写安排；同一标识不同内容返回 `409 pair_conflict`。三个 pair 推荐动作同时登记在 `REPLAY_ACTIONS`，显式 `Idempotency-Key` 重试走应用层收据，同样只生效一次。
- `inspect-pair-proposal` 回看已存联合计划，原始内容不被后续事实覆盖。
- `recheck-pair-proposal {pair_id, known_at}` 按所选双时态窗口重读事实，并在**原联合顺序上下文**中逐坯复核：某只坯的上游完工事实更新只使该坯变为 `fact_changed`，另一只在原台架顺序上复算结果与已存选项逐字段相等，仍为 `current`；顶层 `validity` 为 `current` / `partially_stale` / `stale` / `feed_changed` / `window_started`，`changed` 列出受影响坯。

## 请求示例

```json
{
  "pair_id": "evening-pair-1",
  "known_at": 1796680000,
  "start_at": 1796680600,
  "end_at": 1796683700,
  "room": "south",
  "finish": "matte",
  "pieces": [
    {"piece": "jar-large",  "ware_cm": 25, "bench_seconds": 230, "dry_minimum": 360, "dry_maximum": 660},
    {"piece": "bowl-small", "ware_cm": 12, "bench_seconds": 120, "dry_minimum": 180, "dry_maximum": 420}
  ]
}
```

在 `fixtures/catalog.json` 的日历与上述事实下，联合解为：大坯 `jar-large → bench-A + rack-East`（台面 1796680650–1796680940），小坯 `bowl-small → bench-A + rack-too-narrow`（台面衔接 1796680940–1796681120），两只均有结果。若宽架已被已审批交接 `holder-review` 占用，则 `pair_status=partial`、`kept=["bowl-small"]`，大坯 `reason_code=approved_occupation_conflict` 且 `blocked_by` 指向 `rack-East`/`bench-A` 上的该审批；若占用者仅处于审查状态，两只仍可同时排入。

端到端复演（含重试、完工事实改挂与定向失效、审批占用边界）：

```sh
python3 -m service --db state/pair-demo.sqlite3 demo --scenario fixtures/pair-demo.json
# 或 make pair-demo
```

回归测试：`python3 -m unittest tests.test_pairing`（全量 `python3 -m unittest` 或 `pytest -q`）。
