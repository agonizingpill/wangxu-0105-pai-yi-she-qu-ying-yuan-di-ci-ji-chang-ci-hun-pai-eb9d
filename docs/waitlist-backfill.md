# 候补与退票补位

低刺激（gentle）场次的退票进入候补池，由系统按统一规则给候补观众发可过期的留座。所有命令仅 staff（admin/operator）可执行，观众名单仍走已发布的推荐快照，观众本人通过既有名单查询读取结果。

## 数据与命令

| 命令 | 作用 |
|---|---|
| `join-waitlist` | 观众就某场次登记候补；场次必须在其**当前可见推荐**内，且仍可放映。同一观众同一场次只允许一条 waiting/holding 记录。 |
| `refund-seat` | 登记一张退票并立即补位。`receipt` 唯一，同票据重试不新增余座。 |
| `resolve-holds` | 一个批次内同时处理确认与放弃；过期留座的确认被拒绝，腾出的座位当批继续补位。 |
| `waitlist-board` | 查每位候补的留座结果（waiting/holding/confirmed/released）。 |
| `refunded-seats` | 查每张退票的状态（available/held/confirmed/quarantined）与场次可放映性。 |

留座默认有效期 900 秒，可由 `refund-seat` 的 `hold_ttl`（60–86400）覆盖。

## 选择规则

- 只从每位观众**当前能看到的推荐**里选座，每人最多一座。
- 匹配先用最小费用最大流最大化**有座人数**；人数相同再最大化首选数，其次第二选、第三选……（字典序）。
- 完全平局时按候补登记先后、再按座位登记先后确定，保证结果可重复。
- 已发出的留座不会被新退票挪动；新退票只在仍可用的座位与仍在候补的人之间匹配。

## 生命周期

- 留座到期：`resolve-holds` 与任何查询都会先清扫过期留座，确认返回 `hold_expired`，座位回到 available 并立即补给别的候补。
- 放弃（release）：座位回到 available，同批次重新分配。
- 确认（confirm）：仅 holding 且未过期可确认，座位变 confirmed，不再参与回收。
- 放映许可撤回（`retract-right`）：该许可覆盖场次上**未确认**的留座被收回，座位标记 quarantined 不再分配，观众回到候补；随后的补位只会使用仍可放映的座位。已确认座位不受影响。

每次状态变化都在 `cinema_desk_events` 留下审计事件（waitlist-joined、seat-refunded、hold-offered、hold-confirmed、hold-released、hold-expired、hold-reclaimed）。
