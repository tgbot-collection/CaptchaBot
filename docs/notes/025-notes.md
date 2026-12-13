# Story 025 实现记录

- 审核页面增加搜索框，提交后从第一页展示结果；状态筛选和翻页保留搜索条件。
- `spamdet/d1.py` 使用参数化 SQL 搜索 text、caption、Bio、first_name、last_name 和 username，匹配数覆盖所有页；SQLite 的 `lower` 仅对 ASCII 字母忽略大小写，其他字符按原样匹配。
- `spamdet/web_review.py` 的 `/list` 接收可选 `search`，最长 200 字符；未提供时兼容原请求。`review.html` 提供搜索界面。
- 验证：`venv/bin/python -m unittest discover -s tests -q`，125 项通过；内存 SQLite 验证正文、Bio、姓名、caption 和无结果查询及计数。未使用真实 D1 或浏览器验证。
- 风险：搜索需要扫描样本，数据量大时可能变慢；Unicode 大小写不折叠。后续 Story 如需优化可评估索引和 Unicode 搜索。
- Git commit/PR：尚未提交。
