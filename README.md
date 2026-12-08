# 告警邮件试投（分封发送）

告警附带多张截图时整封邮件容易超过中继 SIZE 限额。本系统提供一个试投页：
填写告警号和简述、上传最多 6 张截图，系统自动按中继 EHLO 宣告的 SIZE
上限把截图分成一封或多封 MIME 邮件发出，并在页面展示每封被中继实收的
附件摘要或整批拒收原因。

## 组成

| 模块 | 说明 |
| --- | --- |
| `app/main.py` | FastAPI 试投页：表单校验（≤6 张）、上传落盘、调用发送、回显结果 |
| `app/sender.py` | 编排：EHLO 读 SIZE → 预检 → 分封 → 逐封发送 |
| `app/packing.py` | 按上传顺序贪心分封：每封尽量多装连续截图，每图只发一次 |
| `app/mimebuild.py` | 流式 MIME 构建器；尺寸计算与字节产出共用同一套函数，精确一致 |
| `app/smtpclient.py` | 极简异步 SMTP 客户端，DATA 阶段分块写流（带背压） |
| `relay/relay.py` | 样例中继（aiosmtpd）：EHLO 宣告并强制执行 SIZE；HTTP API 供查询实收 |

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

## 启动

```bash
docker compose up --build
# 试投页   http://localhost:8000
# 中继 SMTP  localhost:8025 （EHLO 宣告 SIZE 1048576，可在 compose 中改 RELAY_SIZE_LIMIT）
# 中继 API  http://localhost:8026/api/messages
```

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

## 环境变量

| 变量 | 默认 | 作用 |
| --- | --- | --- |
| `RELAY_SIZE_LIMIT` | 1048576 | 中继宣告并强制执行的 SIZE 上限（字节） |
| `SMTP_HOST` / `SMTP_PORT` | 127.0.0.1 / 8025 | 试投页连接的中继地址 |
| `RELAY_API` | http://127.0.0.1:8026 | 中继查询 API |
| `TRIAL_RECIPIENT` | alert-inbox@example.local | 试投收件人 |
