---
{"fixture": "kb-small", "checks": [
  {"name": "认不出是谁就不写，先回一个问题", "method": "POST", "url": "/api/_test/write_policy",
   "body": {"content": "一段没头没尾的话"},
   "expect": {"status": 200, "json": {
     "verdict": {"action": "ask", "rule": "R6", "stored": false, "question": {"$contains": "标题"}},
     "ledger_lines": 0}}},
  {"name": "判定顺序：一次性压过失效，账本一点都不碰", "method": "POST", "url": "/api/_test/write_policy",
   "body": {"content": "先这样试试", "title": "临时", "task_scoped": true, "invalidates": "随便哪条"},
   "expect": {"status": 200, "json": {
     "verdict": {"action": "skip", "rule": "R5", "targets": {"$length": 0}},
     "ledger_lines": 0}}},
  {"name": "一次性且没标题：报 R5 不报 R6（便宜的规则先判）", "method": "POST", "url": "/api/_test/write_policy",
   "body": {"content": "随便", "task_scoped": true},
   "expect": {"status": 200, "json": {"verdict": {"rule": "R5"}}}},
  {"name": "取代目标不在册：退回普通写入，并说明取代没成立", "method": "POST", "url": "/api/_test/write_policy",
   "body": {"content": "新内容", "title": "新条目", "supersedes": "查无此条"},
   "expect": {"status": 200, "json": {
     "verdict": {"action": "write", "targets": {"$length": 0}, "warnings": {"$any": {"$contains": "R3"}}}}}},
  {"name": "词表外的分类：拒绝，不猜一个最像的", "method": "POST", "url": "/api/_test/write_policy",
   "body": {"content": "随便", "title": "某条", "memory_class": "idea"},
   "expect": {"status": 400}},
  {"name": "没声明分类：按 fact 落位，但要告警", "method": "POST", "url": "/api/_test/write_policy",
   "body": {"content": "张三在北京", "title": "地点"},
   "expect": {"status": 200, "json": {
     "verdict": {"memory_class": "fact", "warnings": {"$any": {"$contains": "R1"}}}}}}
]}
---

# S12 写入治理：说不清的时候不许瞎猜

**为什么有这一条**：六条里最容易写成「帮用户猜」的，就是分类与去重。猜出来的东西
不可复算，猜错了还没人知道——所以这一条的期望几乎全是「拒绝」和「先问」。

**期望**：
1. 没有标题 → `action=ask, rule=R6` 并给出一个问题，账本 0 条（依据：无标题时 doc_id 由
   job_id 派生，**每次写入都是新文档**，等价判断永远不可能命中）；
2. 一次性 + 失效同时给 → 报 `R5`，`targets` 为空（判定顺序固定，最便宜的先判）；
3. 一次性 + 没标题 → 报 `R5` 而不是 `R6`（同上，顺序要可复算）；
4. 取代一个不在册的目标 → 退回 `write` 并告警，不假装取代成功；
5. `memory_class="idea"` → **400**，不猜一个最像的；
6. 没声明分类 → 按 `fact` 落位但必须告警（不静默）。

> 判读失败性质：第 1 条写了 → 「先问」变成了「先写」；第 5 条回了 200 → 分类是猜的；
> 第 6 条没有告警 → 调用方永远不知道自己漏了分类。
