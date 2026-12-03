# 切片 S11：触发器决策日志（影子模式）

> 立项 2026-12-03。来源：`idsd/notes/external-docs-triage-20261203.md` 采纳项 #4
> （RAG×本体 §6.2 影子模式 + MemoraX §4.3 过程记忆）。**规则预算 +0**：只加记录，不加判断。

## 背景：现在的问题

`TriggerEngine` 已经把每次触发记成 `TriggerEvent`（`hook / anchor / entities / queried /
skipped / hit / degraded / reason / gate_left / context_tokens / spill`），
**「为什么想起」和「为什么没想起」都看得见**——但只在一个进程的内存里，会话一结束就没了。

于是两件事做不了：

1. **K=5 是拍出来的**。`AUTONOMOUS_LIMIT` 与 H3 的 `H3_SCAN_CHARS=4000` /
   `H3_MAX_ENTITIES=8` 都是 2026-11-06 估的经验值，没有任何真实使用
   数据支撑。攒不出样本，「什么问题该走哪个钩子」就只能继续拍。
2. **H3 现在命中就注入**。它便宜（字面探针，零 embedding），但注入进去的内容有没有用，
   没人知道——而这正是「噪声 vs 助攻」的分界。

## 意图（一句话）

把每一次触发决策**落到盘上**，并给 H3 一个 **影子模式**（照算、照记，但不注入），
让「该不该注入、K 该多大」这类问题将来能靠日志回答，而不是靠猜。

## 目标

1. **决策日志落盘**：`TriggerEvent` 追加写 JSONL，每行带 `ts` 与 `session`；
   写盘失败不得影响正在干的活（日志不值得一个异常）。
2. **影子模式**：`shadow=True` 时照常发起查询、照常记全部字段，但 `TriggerOutcome.result`
   交 `None`——调用方拿不到上下文，也就不会注入。日志里 `shadow=true` 可区分。
3. **可复算的汇总**：`summarize()` 只做计数与均值（同输入必得同输出），
   按 hook 出 `fires / queried / hit / hit_rate / skipped{no_entity,gate_exhausted} /
   shadowed / would_inject / context_tokens_avg`。
4. **开关**：`GKB_TRIGGER_LOG`（路径，空=不记）、`GKB_TRIGGER_SHADOW`（true/false）。

## 不做

- **不做任何自动判断**：不因为日志命中率低就自动关 H3，不自动调 K——那是下一片的事，
  而且必须先有人看样本。**S11 只负责让样本存在。**
- 不做统计型/学习型召回（`idsd/backlog.md` 条目 25 已明确不采纳）。
- 不引入数据库：JSONL 追加写，够用且不需要运维。

## 成功判据

跑完一个会话，把 `trigger_log.jsonl` 交给 `summarize()`，能回答四个问题：

1. 每个钩子触发了几次、真发起查询几次、被 K 拦下几次、探不到实体跳过几次；
2. 真查的那几次里几次有内容（`hit`），平均注入多少 token；
3. 影子模式下「本来会注入」的有几次、多少 token——而调用方一次都没收到；
4. 查询挂了的那几次长什么样（`reason=search_error:...`，不是静默失败）。

## 依赖与顺序

- 不依赖 LLM（日志是纯记录）；但「真查询」本身要 LLM，所以**验影子的「照算」那半边**
  得等上游可用；「照记」那半边（跳过/拦下/异常）现在就能全离线验。
- 排在 S9 之后、S12 之前：S12 的写入治理要判断「什么该进图」，而 S11 给的是
  「什么该进上下文」的样本——两者共用同一套「先记录、后判断」的做法。
