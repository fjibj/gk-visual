# S11 期望（Expectations）

> 每条都可判：要么全离线（假 search 造输入），要么在判卷机上用零 LLM 路径跑。
> **凡是要真查询的，都在条目里标出来**——上游不可用时它们是 pending，不是失败。

## E1 每次触发都有记录（含没查的）

- 一次 `on_plan` / `on_context` / `on_stuck` / `on_named` 调用，`engine.trace()` 长度 +1。
- 探不到实体 → `queried=false, skipped="no_entity"`；总闸用尽 → `queried=false, skipped="gate_exhausted"`。
- **反例判据**：跳过的那次如果没有记录，说明「为什么没想起」又变成黑箱了。

## E2 影子模式：照算、照记、不注入

- `shadow=True` 时 `outcome.result is None`（调用方拿不到可注入内容）。
- 但事件字段照旧：`queried=True`、`hit`（真查到没）、`context_tokens`、`gate_left` 全部有值。
- 事件里 `shadow=True` 与普通触发可区分。
- **零 LLM**：本条用假 search 验；真栈验证等上游可用（见 E8）。

## E3 落盘：追加写、崩溃安全、坏行不炸

- `TriggerLog.append()` 往同一个文件追加，第二次触发不会清掉第一次的行。
- search 抛异常 → 仍落一条（`reason="search_error:<类型>"`、`hit=false`），异常不冒泡。
- 写盘失败（父路径不可写）→ **引擎行为不变**，不抛、不中断查询流程（日志不值得一次崩溃）。
- `read()` 遇到半行/非 JSON 行 → 跳过该行，其余照读。

## E4 会话可分辨

- 每行带 `session`（引擎创建时生成，`reset()` 换新的）与 `ts`。
- 两次 `reset()` 期间的事件属于不同 session，`summarize()` 能按 session 分开数（或不混算）。

## E5 汇总可复算

- `summarize(records)` 是纯函数：同样的 records 调两次，结果 `==`。
- 按 hook 给出 `fires / queried / hit / hit_rate / skipped{no_entity,gate_exhausted} /
  shadowed / would_inject / context_tokens_avg`。
- `would_inject` 只数「影子且 hit」的那几次；`hit_rate` = `hit / queried`（分母是**真发起查询**
  的次数，不是触发次数），无查询记 `null` 而不是 0——0 会被读成「查了但没命中」。
- 不做任何阈值判断，不输出「建议 K 值」这种拍脑袋字段。

## E6 开关能关掉

- `GKB_TRIGGER_LOG` 为空 / 未设置 → 不建文件、不建目录，其他行为与现在完全一致。
- `GKB_TRIGGER_SHADOW=true` → 读进 `TriggerConfig.shadow`。

## E7 影子也占 K 格

- 影子不是免费：它真发起查询，所以扣格。日志的 `gate_left` 必须能反映这一点。
- 判据：`shadow=True`、K=2 时，第三次自动触发得到 `skipped="gate_exhausted"`。

## E8 真栈验证（**需上游 LLM，本轮 pending**）

- 夹具 `kb-small` + `/api/_test/trigger`：带图上实体的文本触发 H3 → 无上游时
  事件是 `reason="search_error:..."`、`hit=false`，**仍然落盘**（E3 的真栈版）。
- 上游恢复后补：影子下 `result` 为 `None` 而 `hit/context_tokens` 为真值。

## 不验什么

- 不验「影子模式在真实会话里有没有变好」——那要等攒够样本，属于下一片。
