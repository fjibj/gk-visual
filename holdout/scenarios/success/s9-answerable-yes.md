---
{"fixture": "kb-small", "checks": [
  {"name": "问库里的实体：判定为能答，锚点就是被点名的实体", "method": "POST", "url": "/api/_test/check_answerable",
   "body": {"question": "张三在哪工作"},
   "expect": {"status": 200, "json": {"answerable": "yes", "reason": "anchors_found", "anchors": {"$any": "张三"}, "recall_only": {"$length": 0}}}},
  {"name": "说能答 ⟹ memory.search 真给得出内容（核心等价关系）", "method": "POST", "url": "/api/_test/memory_search",
   "body": {"question": "张三在哪工作", "evidence_text": "张三在北京的云栈科技负责订单系统", "budget": 800},
   "expect": {"status": 200, "json": {"context_chars": {"$gt": 0}}}},
  {"name": "只读判断工具不产出可注入内容", "method": "POST", "url": "/api/_test/check_answerable",
   "body": {"question": "张三在哪工作"},
   "expect": {"status": 200, "json": {"answer_context": {"$exists": false}}}}
]}
---

# S9 可答性判断：说能答就必须真给得出

**为什么有这一条**：agent 每次拿不准就调 `memory.search`，代价是一次 embedding + 一次
图遍历；问一百次答不了的问题，就白花一百次。`memory.check_answerable` 是**先问一句、
再决定要不要查**——但它一旦撒谎（说能答、查回来是白卷），比不加这个工具更糟。

**期望**：
1. 问「张三在哪工作」→ `answerable == "yes"`、`reason == "anchors_found"`、锚点含 `张三`；
2. `recall_only` 为空（有锚点时不该再倒候选）；
3. 同一问题走 `memory.search`，`context_chars > 0`；
4. 判断工具本身**不返回** `answer_context`（它是判断，不是注入）。

> 判断失败性质：`answerable=yes` 但 `context_chars=0` 是**实现**分叉（两层判据不一致）；
> `answerable=no` 更像是**出题**问题（问题里没有字面实体名）。
