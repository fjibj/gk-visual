---
{"fixture": "kb-small", "checks": [
  {"name": "第一次写入：分类落位并进账", "method": "POST", "url": "/api/_test/write_policy",
   "body": {"content": "张三在字节跳动工作", "title": "张三的履历", "memory_class": "fact", "commit": true},
   "expect": {"status": 200, "json": {"verdict": {"action": "write", "memory_class": "fact", "stored": true}, "ledger_lines": 1}}},
  {"name": "等价再写：跳过，不产生第二篇", "method": "POST", "url": "/api/_test/write_policy",
   "body": {"content": "  张三 在字节跳动工作。 ", "title": "履历-副本", "commit": true},
   "expect": {"status": 200, "json": {"verdict": {"action": "skip", "rule": "R2", "stored": false}, "ledger_lines": 1}}},
  {"name": "同样的内容换成过程类：是另一条记忆，能进", "method": "POST", "url": "/api/_test/write_policy",
   "body": {"content": "张三在字节跳动工作", "title": "履历-过程版", "memory_class": "procedure", "commit": true},
   "expect": {"status": 200, "json": {"verdict": {"action": "write", "memory_class": "procedure"}, "ledger_lines": 2, "ledger_classes": {"履历-过程版": "procedure"}}}},
  {"name": "一次性任务指令不入库", "method": "POST", "url": "/api/_test/write_policy",
   "body": {"content": "先这样试试", "title": "临时想法", "task_scoped": true, "commit": true},
   "expect": {"status": 200, "json": {"verdict": {"action": "skip", "rule": "R5", "stored": false}, "ledger_lines": 2}}},
  {"name": "重置会连账本一起清（working_dir 整个被清空）", "method": "POST", "url": "/api/_test/reset",
   "body": {"fixture": "kb-small"},
   "expect": {"status": 200, "json": {"reset": true, "nodes": 9}}},
  {"name": "重置后同样的内容能重新进（证明上个场景的等价判断没串过来）", "method": "POST", "url": "/api/_test/write_policy",
   "body": {"content": "张三在字节跳动工作", "title": "张三的履历", "memory_class": "fact", "commit": true},
   "expect": {"status": 200, "json": {"verdict": {"action": "write"}, "ledger_lines": 1}}}
]}
---

# S12 写入治理：同一段话写两次，图里只该有一份

**为什么有这一条**：`memory.ingest` 原来是照单全收——同一段话反复写，图里就堆出一串
近似重复的实体；改了主意没有办法表达，新旧结论在检索里互相打架。这一片在写之前判一次。

**期望**：
1. 第一次写入正常进账（`action=write`，账本 1 条，带分类与范围）；
2. 同一段话（只差空白与句末标点）换个标题再写 → `action=skip, rule=R2`，账本仍是 1 条
   ——**归一之后等价，就不该产生第二篇文档**；
3. 同样的内容换成分类型（`procedure`）→ **能进**：类型与范围是两个正交维度，
   同一句话既可以是事实也可以是过程；
4. 带一次性标记的写入 → `rule=R5`，账本不动——调试废话不该被当成证据召回；
5. 重置会把 working_dir 整个清空（账本就住在那里），所以重置后同样的内容能重新进来
   ——这一条守的是「场景之间不串味」。

> 判读失败性质：第 2 条也写了 → 等价判断没生效（实现）；第 3 条没写进去 →
> 把「类型」当成了「内容的一部分」（实现）；第 1 条 `ledger_lines=0` → 账本没落盘，
> 后面的判据全都不可信。
