# 真实模型评测结果

**尚未运行。** 这里将填写用 DeepSeek 跑 `python -m order_agent.eval --model deepseek` 的结果。

仓库里目前只有 fake 脚本模型的结果，那只能说明管线接线正确（wiring-only），不代表任何模型的能力，所以不在这里列出。

计划记录的内容：

- 运行日期、模型名（`DEEPSEEK_MODEL`）、题库版本（`eval/questions.jsonl` 的提交号）
- 总通过率和分类通过率
- 业务库是否全程未被修改
- token 总量、费用（注明所用单价）、平均和 P95 延迟
- 典型失败案例及原因分析
