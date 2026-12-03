# Checkpoint: slice-11-trigger-decision-log v1

> 2026-12-03 · 触发器决策日志 + 影子模式 · **规则预算 +0**（只加记录，不加判断）。

## 完成情况

核心结论：**「该不该注入、K 该多大」这类问题，以后要靠日志答，不靠猜。**
`TriggerEngine` 本来就把每次触发记成 `TriggerEvent`，但那东西只活在进程内存里，会话一结束
就没了——于是 `AUTONOMOUS_LIMIT=5`、`H3_SCAN_CHARS=4000`、`H3_MAX_ENTITIES=8` 到今天仍是
2026-11-06 拍的经验值。这一片只做一件事：**让样本存在**。

1. **`TriggerLog`**（`graphkb/triggers.py`）：JSONL 追加写，每行带 `ts` + `session`；
   父目录不存在自己建；**写盘失败只记 warning**（日志不在关键路径上，不值得一次崩溃）；
   `read()` 跳过坏行（半行只在写一半就崩时出现，不该让整份日志读不出来）。
2. **影子模式**（`shadow=True`）：照常发起查询、照常记全部字段，但 `TriggerOutcome.result`
   交 `None`——调用方拿不到上下文，也就不会注入。事件里 `shadow` 字段可区分。
3. **`summarize(records)`**：纯函数（不读文件、不看时钟、不判好坏），按 hook 出
   `fires / queried / hit / hit_rate / skipped{no_entity,gate_exhausted} / errors / shadowed /
   would_inject / context_tokens_avg`。`hit_rate` 分母是**真发起查询**的次数；一次没查记
   `null` 不记 0（0 会被读成「查了但全没中」）。
4. **接线**：`TriggerEngine(..., shadow=, log=, session=)`；`reset()` 换会话号；
   `cli trigger` 读 `GKB_TRIGGER_SHADOW`/`GKB_TRIGGER_LOG`；新增 `cli trigger-log <path>`；
   判卷机端点 `POST /api/_test/trigger`（日志写到本次请求的临时目录，读完就丢）。
5. **配置**：`TriggerConfig.shadow`（`GKB_TRIGGER_SHADOW`）、`TriggerConfig.log_path`
   （`GKB_TRIGGER_LOG`，空 = 不落盘）。两个开关**都不参与判断**。

### 期望覆盖（E1–E8）

| 期望 | 内容 | 落点 | 状态 |
|------|------|------|------|
| E1 | 每次触发都有记录，含 `no_entity` / `gate_exhausted` | pytest + holdout | ✅ |
| E2 | 影子：`result is None`，但 `hit/context_tokens` 照记 | pytest | ✅ |
| E3 | 追加写、异常也落盘、写盘失败不崩、坏行跳过 | pytest（4 条） | ✅ |
| E4 | 每行带 `session`+`ts`，`reset()` 换会话号 | pytest | ✅ |
| E5 | `summarize` 纯函数、按 hook 计数、没查记 null | pytest（2 条） | ✅ |
| E6 | 两个开关能关/能读 | pytest（2 条） | ✅ |
| E7 | 影子也占 K 格 | pytest + holdout（K=0） | ✅ |
| E8 | 真栈影子「照算」那半边（需 LLM） | — | ⛔ **待上游** |

### 判卷结果

- pytest：`-m "not slow"` → **229 passed, 2 deselected**（原 217 + 新 12）。
- holdout `s11-trigger-log-obs`（`--observe --slice=s11`）：2 场景 **6/6 绿**，**全部零 LLM**
  ——探不到实体与 K=0 两条路径根本不发查询，所以模型不可用时也判得动。
- `compileall` OK。

## 诚实交代（缺口 / 风险）

1. **影子的「照算」半边没验过**。真栈上「影子下要不要真查」只有 pytest 用假 search 验过；
   等上游 LLM 回来，用 `/api/_test/trigger` + 带实体文本补一条（E8）。
2. **日志没有轮转**。一个会话几十行，个人用够；真上量要加按天切分，但那属于运维，不是判据。
   现在只保证「写失败不炸」。
3. **`summarize` 故意不输出「建议 K 值」**。有人会想要，但那是拍脑袋换个地方拍——
   要调 K 得先有一批真实日志，而且得人来定。
4. **没接进 mcp_server**：触发器是 harness 侧的调度，不属于 MCP 工具面（`memory.*` 仍是四个
   工具 + S9 新增的第五个）。要接的是真 harness（cc-weixin / 最小 runner），那是另一片。

## 提交链

见同批提交（S9 + 换 LLM 端之后的第二个提交）。
