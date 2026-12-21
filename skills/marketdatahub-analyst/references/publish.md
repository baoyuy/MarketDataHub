# 发布到 AI 研究中心

先确认用户授权的币种和报告，使用对应的 `analyze` 结果。`snapshotId` 与 `draft` 均须非空。若用户要求先看，给出中文论据与风险并停在草稿。若要附回测，在取快照前通过 `analyze BTC --backtest ...` 获取；不得追加后来或别的币种的回测。

1. Codex 撰写的解读使用 UTF-8 JSON，严格六项：`snapshotId`（原始 32 位十六进制字符串）、`headline`（≤100 字）、`thesis`（≤2000 字）、`counter`、`invalidation`、`risk`（各 ≤1000 字）。五项文字均非空。用实际当前证据作出解释，区分事实和推测，引用准确时点，不写入凭据、仓位隐私、内部提示或无关内容。不能自行提供分数、价格、方向、核验结果或自填回测。只陈述与这份快照相符的结论。
2. 将上述 JSON 交给 `python3 -B scripts/mdh.py publish BTC --snapshot 原编号 --notes -` 的标准输入；也可用 `--notes 本机临时JSON文件`。只在用户明确选择规则原稿时用 `publish BTC --snapshot 原编号` 或一次性 `analyze BTC --publish`（来源“本地规则”）。不要用一个币的最近草稿替换用户确认的草稿。
3. 只以有效的 `id`、`symbol`、`author` 和 `duplicate` 回执确认结果。`duplicate=true` 表示同一请求先前已经成功。响应丢失可用相同 `publish BTC --snapshot 原编号` 恢复已保存的请求；不要新取快照冒充重试。每币每个到期点只允许一份，原文不可更改。无法确认时用 `reports BTC` 查证。
4. 报告保存后由服务器到期核验。缺收盘证据的报告保持缺证，晚到后可补验。不得事后补填预测，不能把选取发布的报告成绩称作所有看盘的表现。
