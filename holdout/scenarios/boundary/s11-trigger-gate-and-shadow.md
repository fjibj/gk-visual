---
{"fixture": "kb-small", "checks": [
  {"name": "K=0：一次自动查询都不许发，但仍要留证据", "method": "POST", "url": "/api/_test/trigger",
   "body": {"hook": "H2", "text": "订单系统报错了", "error": "KeyError: 张三", "k": 0},
   "expect": {"status": 200, "json": {"trigger": {"queried": false, "skipped": "gate_exhausted", "reason": null}, "log_lines": 1}}},
  {"name": "影子模式不改变「查不查」的判断", "method": "POST", "url": "/api/_test/trigger",
   "body": {"hook": "H3", "text": "今天天气不错", "shadow": true},
   "expect": {"status": 200, "json": {"shadow": true, "trigger": {"shadow": true, "skipped": "no_entity"}}}},
  {"name": "空文本不崩：也是一条 no_entity", "method": "POST", "url": "/api/_test/trigger",
   "body": {"hook": "H3", "text": ""},
   "expect": {"status": 200, "json": {"trigger": {"queried": false, "skipped": "no_entity"}, "log_lines": 1}}}
]}
---

# S11 边界：总闸到底、影子不越权、空输入不崩

**为什么有这一条**：这三处最容易把"记录"做坏——

1. **K=0 时不许偷偷查**。总闸是调度上限，不是判据；如果 K=0 还发起了查询，
   说明扣格顺序写错了（先查后扣），线上表现是"预算莫名其妙被打穿"。
   这条同时是**零 LLM** 的：查询根本没发生，模型不可用时也能判。
2. **影子模式不该改变"查不查"**。它只改"结果交不交给调用方"，不该让本该跳过的触发变成查询。
3. **空文本**是调用方出错的样子，不该 500，也不该在日志里凭空多一条 `queried=true`。

**期望**：三条都是 200；两条跳过的都在日志里各留一行；影子那次的 `shadow=true` 在事件里可辨。
