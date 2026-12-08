# 告警邮件试投（分封发送）

告警附带多张截图时整封邮件容易超过中继 SIZE 限额。本系统提供一个试投页：
填写告警号和简述、上传最多 6 张截图，系统自动按中继 EHLO 宣告的 SIZE
上限把截图分成一封或多封 MIME 邮件发出，并在页面展示每封被中继实收的
附件摘要或整批拒收原因。

## 组成

| 模块 | 说明 |
| --- | --- |
| `app/main.py` | FastAPI 试投页：表单校验（≤6 张）、上传落盘、调用发送、回显结果；首页同时提供按批次号查询实收附件摘要（`GET /?batch_id=...`） |
| `app/sender.py` | 编排：EHLO 读 SIZE → 预检 → 分封 → 逐封发送 |
| `app/packing.py` | 按上传顺序贪心分封：每封尽量多装连续截图，每图只发一次 |
| `app/mimebuild.py` | 流式 MIME 构建器；尺寸计算与字节产出共用同一套函数，精确一致 |
| `app/smtpclient.py` | 极简异步 SMTP 客户端，DATA 阶段分块写流（带背压） |
| `relay/relay.py` | 样例中继（aiosmtpd）：EHLO 宣告并强制执行 SIZE；邮件原件原子落盘、回执 fsync 追加后才回 250；容错扫描恢复截断/同行粘连索引；HTTP API 供查询实收 |

## 关键行为

- **SIZE 来自真实会话**：连接中继后发 EHLO，解析 `250-SIZE <n>`；未宣告则报错不投。
- **精确尺寸**：base64 按 76 列折行的字节数有解析式，信头/边界由同一批函数生成，
  `message_size()` 与实际流式产出的字节数严格相等（有测试保证）。邮件不含需
  加点的行（正文/附件均 base64），中继实测字节数与计算值一致。
- **分封**：保持上传顺序，贪心装入连续截图；告警号、简述、`第 k/共 n 封`
  写入 Subject、自定义头（`X-Alert-Id`、`X-Part-Index/Count`）和正文。
- **整批退回**：任一截图单独成封仍超限时，在第一个 `MAIL FROM` 之前放弃整批，
  页面列出超限文件、原始字节、单独成封编码后字节与超出量。
- **内存恒定**：附件按 57 KiB 的倍数分块读取（57 的倍数保证 base64 行对齐），
  DATA 阶段逐块 `drain()`；实测 315 MB 附件发送全程 RSS 无增长。
- **实收回显**：发送后向中继 API 查询本批次实收记录，逐封列出附件名、类型、
  字节数、SHA-256，并与发送端摘要比对。
- **250 之前双落盘**：`handle_DATA` 先把邮件原件以「临时文件 + fsync +
  原子 rename」写入卷内 `<回执id>.eml`，再把回执 JSON 行以 `O_APPEND` +
  全量写 + fsync 追加到 `index.jsonl`；两者都持久化后才返回 `250`。任一写入
  失败返回 `452 4.3.1`（ENOSPC/配额/文件过大）或 `451 4.3.0`（其他存储
  错误）临时应答，该邮件不计入 `data_ok`、不产生可查回执，已写的原件临时
  文件会被清理；已有回执照常可查，腾出空间/恢复可写后即可继续接收。
- **截断索引可恢复**：`index.jsonl` 的读取不走「逐行 `json.loads`」，而是
  流式 JSON 容错扫描：在每个 `{` 处用 `raw_decode` 尝试，失败（残片）就跳到
  下一个 `{` 重新同步。因此磁盘写满留下的半截记录会被丢弃（残片不计实收），
  而截断前后写完整的回执都能找回——包括残片之后、因残片没有换行而**紧接在
  同一物理行**的那条完整记录。回执按稳定 `id` 去重。
- **启动自动修复旧卷**：中继启动时若发现索引不是严格 JSONL（存在残片或
  同行粘连），先把原始文件保留为 `index.jsonl.corrupt-<UTC时间戳>`，再把
  恢复出的完整回执去重压缩为干净的 `index.jsonl`（临时文件 + fsync +
  rename）。健康索引不重写；重启后每条完整回执仍只出现一次。修复结果见
  `GET /api/health` 的 `repair` 字段与容器日志。数据始终在原命名卷
  `relay-spool`（挂载 `/data/spool`），不迁移、不换卷。
- **按批次号查回执**：试投页顶部提供「按批次号查询中继实收附件摘要」表单
  （`GET /?batch_id=<批次号>`），可直接查看历史/旧卷批次每封的附件名、
  类型、字节数与完整 SHA-256；中继 API 为 `GET /api/messages?batch_id=...`。

## 启动

```bash
docker compose up --build
# 试投页   http://localhost:8000
# 按批次查回执 http://localhost:8000/?batch_id=<批次号>
# 中继 SMTP  localhost:8025 （EHLO 宣告 SIZE 1048576，可在 compose 中改 RELAY_SIZE_LIMIT）
# 中继 API  http://localhost:8026/api/messages （?batch_id=...）
# 健康/修复状态 http://localhost:8026/api/health
```

旧数据卷无需手工处理：把原 `relay-spool` 卷挂到同一服务（compose 中卷名与
挂载点不变），首次启动即自动恢复并压缩 `index.jsonl`，原始损坏文件保留为
卷内 `index.jsonl.corrupt-<时间戳>`。

本地无 Docker 时等价运行：

```bash
pip install -r requirements.txt
RELAY_SIZE_LIMIT=1048576 python -m relay.relay &                 # 样例中继
SMTP_HOST=127.0.0.1 SMTP_PORT=8025 RELAY_API=http://127.0.0.1:8026 \
  uvicorn app.main:app --port 8000 &                             # 试投页
```

## 测试

```bash
pip install -r requirements-dev.txt
python -m pytest tests/ -q
```

覆盖：base64 尺寸解析式、计算尺寸==实际字节、SMTP 净荷洁净性（无裸 LF、
无 `.` 起始行）、中文文件名/主题编解码回环、40 MiB 附件流式内存上界、
贪心分封的连续性与全覆盖、超限文件识别，以及真实中继上的端到端分封与
MAIL FROM 前退回（用中继侧计数器证明）。

`tests/test_relay_recovery.py` 额外覆盖本次修复：构造「完整行 + 半截残片 +
残片同行紧接完整回执 + 后续完整行」的旧卷，断言四条完整回执中恰好找回
截断前后的 4 条（残片不计）、批次 API 不再 500、启动压缩保留原始备份且
多次重启不重复；通过真实 SMTP 栈注入 ENOSPC/只读卷故障，断言 DATA 返回
4xx 临时错误、`data_ok` 不增、失败原件清理、旧回执可查、故障解除后重投
成功且回执可见；并覆盖试投页 `/?batch_id=` 查询渲染。

## 环境变量

| 变量 | 默认 | 作用 |
| --- | --- | --- |
| `RELAY_SIZE_LIMIT` | 1048576 | 中继宣告并强制执行的 SIZE 上限（字节） |
| `SMTP_HOST` / `SMTP_PORT` | 127.0.0.1 / 8025 | 试投页连接的中继地址 |
| `RELAY_API` | http://127.0.0.1:8026 | 中继查询 API |
| `TRIAL_RECIPIENT` | alert-inbox@example.local | 试投收件人 |
