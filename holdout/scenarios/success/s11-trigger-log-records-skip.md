---
{"fixture": "kb-small", "checks": [
  {"name": "探不到实体：不查，但要落一条日志", "method": "POST", "url": "/api/_test/trigger",
   "body": {"hook": "H3", "text": "今天天气不错，把桌面上的文件归档一下"},
   "expect": {"status": 200, "json": {"trigger": {"queried": false, "skipped": "no_entity"}, "log_lines": 1}}},
  {"name": "探针真的挂上了夹具的实体（不是空探针在跑）", "method": "POST", "url": "/api/_test/trigger",
   "body": {"hook": "H3", "text": "随便聊聊"},
   "expect": {"status": 200, "json": {"probe_size": 9}}},
  {"name": "点名了图上实体：日志里能看见锚点", "method": "POST", "url": "/api/_test/trigger",
   "body": {"hook": "H1", "text": "帮张三整理周报", "k": 0},
   "expect": {"status": 200, "json": {"trigger": {"entities": {"$any": "张三"}}, "log_tail": {"hook": "H1"}}}}
]}
---

# S11 决策日志：每一次触发都留下痕迹

**为什么有这一条**：`TriggerEngine` 本来就把每次触发记成 `TriggerEvent`，但只活在进程内存里，
会话一结束就没了——K=5 和 H3 的扫描窗口于是永远只能是"拍出来的"。
这一片只做一件事：**让样本存在**。

**期望**：
1. 上下文里没有图上实体 → `queried=false, skipped="no_entity"`，而且**照样落一条日志**；
2. `probe_size=9`（等于 `kb-small` 的实体数）——证明探针真从图上载入了名字，
   否则"没命中"可能只是探针空转；
3. 点名 `张三` 的 H1 触发里，`entities` 含 `张三`，落盘那行的 `hook` 是 `H1`。

> 判读失败性质：`skipped=no_entity` 但 `probe_size=0` 是**实现**问题（探针没载入）；
> `probe_size=9` 而没命中，更像是**出题**问题（文本里本来就没有实体名）。
