# 纹样识图工作台 · 团队版

启用公开模式（`PATTERN_PUBLIC_ACCESS=1`）后，任何人打开网址即可读取全部共享记录和图片、上传、编辑、导出和调用模型。匿名操作统一记作“公开访客”，访客共享识图限额。所有访客均可在登记表删除记录，点击删除后需确认。设置为 `0` 并重启即可恢复仅限登录成员访问。第一次启动是空库。管理员可以创建账号、重设密码和删除记录，成员可以采集、复核、导出和迁移登记数据。

## Windows 首次启动

已安装 Python 的电脑可直接双击 `start.cmd`。脚本检查项目虚拟环境、安装缺少的运行依赖，私有模式首次使用时提示设置管理员，公开模式直接启动，然后启动本机服务。保留窗口，在浏览器打开屏幕上显示的网址。团队成员账号可用下面的 `manage.py user` 命令创建。

建议使用 64 位 Python 3.13，本项目在该版本验收。打开 PowerShell 执行：

```powershell
Set-Location 'D:\userdata\Desktop\pattern-workbench'
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
Copy-Item .env.example .env
.\.venv\Scripts\python.exe manage.py user admin --role admin
.\.venv\Scripts\python.exe manage.py user member01 --role member
.\.venv\Scripts\python.exe server.py
```

按提示为每个账户输入两次至少 12 个字符的密码，输入时不会回显。默认网址为 [本机工作台](http://127.0.0.1:8765)。后续只需运行最后一行。使用 Ctrl+C 停服。重复执行 `manage.py user` 会重设该账户密码和角色，同时注销其已有会话。没有内置账号或通用密码。`.env` 已存在时保留已有配置。

## 采集、复核与协作

1. 在“识别入库”选图，可多选、拖入或粘贴。正式模式将压缩预览发给服务器配置的模型。原始文件保留到确认入库时上传。
2. 核对模型给出的名称、可能族属、类别、可见特征、依据、候选和待核实项。服务端将低于 60 分的族属初判移至候选，登记值显示“待确认”。该分数是模型自评。人工填写来源、提供者、著作权、授权和审核状态，后续可凭资料修订。
3. 点击“确认入库”。服务器在同一个事务中分配编号、登记元数据并记录版本。每次选取同一民族与类别前缀下最小的可用正整数。删除 001 后，下一条同前缀记录可再次获得 001，其他记录保持原编号。页面显示预计编号，并发时以服务器返回为准。编号样例为 `MI-GE-001`，旧编号中的 OT 也用于“其他”和“待确认”。详细类别以后可以修改，已分配的编号保持稳定。
4. 同事在登记表可搜索、组合筛选和查看原图。可见页面定时同步，点右上角“共享库”可立即刷新。编辑遇到版本冲突时先核对对方的更改，再保存。网络不通时页面提示失败，已提交成功的记录以服务器返回为准。
5. 无模型配置时可以手动录入，或在“设置”里明确选“演示 · 模拟数据”。识别失败可重试或转手工；演示标签会随登记、导出与报告保留。
6. 登记表“导出”依当前筛选范围生成 Excel、原图和 CSV 的 ZIP、或内嵌图片的 JSON。清空筛选可导出全库。较大 JSON 会生成多个分卷，允许浏览器多文件下载。大批原图 ZIP 在浏览器内存中生成，建议按筛选条件分批。试用记录页可以选择样本、登记判定、生成报告，在新窗口打印或另存为 PDF。

## 局域网访问

主机保存项目及数据，保持开机。在可信的学校或实验室内网启动：

```powershell
.\.venv\Scripts\python.exe server.py --host 0.0.0.0 --port 8765
ipconfig
```

找到当前 Wi-Fi 或以太网适配器的 IPv4，例如 `192.168.1.25`。成员在各自电脑访问同一地址 `http://192.168.1.25:8765`。如 Windows 防火墙拦截，只在专用网络配置文件放行 TCP 8765，并将远端地址限制为本地子网。部分校园无线网开启客户端隔离，可换到允许设备互访的网段。HTTP 会明文传输密码和图片，跨不可信网络使用 HTTPS。

## 配置模型

在服务器的 `.env` 中设置供应商、模型和服务器专用密钥，然后重启。登录后进入“设置”核对服务器报告的供应商和模型；“已配置”只表示配置字段齐全。最终需用一张有权发送的样图确认供应商接受请求并返回完整结果。

```dotenv
PATTERN_VISION_PROVIDER=dashscope
PATTERN_VISION_MODEL=deepseek-v4.1-flash
PATTERN_VISION_WEB_SEARCH=0
PATTERN_VISION_API_KEY=
```

可选供应商为 `openai`、`zhipu`、`dashscope`、`siliconflow`、`volc`、`ollama`。模型名请以账户实际开通的视觉模型标识为准。火山方舟需要填写可用模型或接入点标识。Ollama 需要主机上已有服务和视觉模型，填其本地模型名，密钥可留空，地址固定在 127.0.0.1:11434。云端服务地址固定在 `vision.py` 白名单，网页无法指定目的地址。云端可能按用量收费，启用前核对账户额度、数据使用约定及图片授权。模型只收到去除元数据的识别预览。服务器采用单进程限额，每个账户每分钟 20 次、所有账户每小时合计 120 次，最多同时运行 2 次。支持图片输入的请求结构见[官方图像输入文档](https://developers.openai.com/api/docs/guides/images-vision)。

当前百炼 DeepSeek 接收图片和「判断这是哪个民族的纹绣」。以上配置关闭单独计费的联网搜索。需要联网时，将 `PATTERN_VISION_WEB_SEARCH` 设为 `1` 并重启或重新部署。仅使用免费推理额度时，还需在百炼控制台为所选模型开启“免费额度用完即停”。页面根据模型回答自动选中民族和类别，可在入库前修改。本项目将模型识别的“土族”归入“土家”登记组，编号使用 TJ。导出表的“AI民族”保留“土族”，“民族”记录登记组。

## 数据迁移

- 原单机版的数据库属于原浏览器配置和网站来源。保留旧电脑及原浏览器资料。在旧 HTML **原来的路径**使用新版页面打开本机迁移视图，在登记表清空筛选后导出 JSON。把 JSON 带到共享网址登录，在“登记表 → 导出 → 导入备份”选择全部分卷。迁移后抽查老编号、图片及人工复核信息，并核对导入结果。
- 已有旧版 JSON 也可导入。旧 JSON 通常只含缩略图；旧 IndexedDB 保存的是当时压缩后的 JPEG。系统分别记录原图、历史压缩图和仅缩略图。无法从缩略图还原已丢失的像素。
- 如果旧版以前通过 HTTP 访问，须在原协议、主机和端口提供新版页面，通过“登记表 → 导出 → 读取此浏览器的旧库”打开只读迁移视图（`?local=1`）。新域名或另一台电脑无法直接读取旧浏览器的 IndexedDB。
- 新版 JSON 包含内嵌图片，可跨站迁移到新库。编号或图片冲突会给出结果，请逐条核对。删除操作保留在历史中；空出的编号可重新导入或分配，新记录的版本接续该编号的历史。需要精确恢复服务器状态时使用下面的整库恢复。
- SQLite 和图片目录在首次启动时自动创建。登记表独立记录 schema 版本；目前只有 v1，程序拒绝不支持的版本。原项目从未附带服务器数据库，旧网页数据走上述导入。

## 整库备份和恢复

默认所有持久数据均在项目的 `data/` 中，`workbench.sqlite3` 含账户密码摘要、会话、记录、操作历史和请求重试标识，`uploads/` 保存以 SHA-256 命名的原图及缩略图。两个目录路径都应由主机管理员保护。数据目录可以通过 `PATTERN_DATA_DIR` 指定到本地持久磁盘。不要让多个服务器通过网络共享盘打开同一 SQLite 文件。

```powershell
.\.venv\Scripts\python.exe manage.py backup D:\pattern-backups\snapshot-01
.\.venv\Scripts\python.exe manage.py restore D:\pattern-backups\snapshot-01 D:\pattern-data-restored
```

备份目标和恢复目标都须是尚不存在的新目录。备份先获取 SQLite 一致性快照，再复制不可变图片并生成 SHA-256 清单。删除登记不会立即清除磁盘中的图片，因此备份期间可以继续登记。备份含账户摘要及可能的私人原图，应保存在受控磁盘。恢复会校验数据库及图片并注销旧会话。恢复后停止服务，把 `.env` 的 `PATTERN_DATA_DIR` 指向恢复目录，再启动并登录抽查。原目录可保留用于回退。单独保管服务器 `.env`；整库备份不含 API Key。运行中不要逐个复制 SQLite 的主文件和 WAL 充当快照。

## Vercel 与 Supabase 部署

在 Vercel 导入 Git 项目并选择 FastAPI。仓库根目录的 `app.py` 是入口，Python 版本为 3.13。Vercel 与 Supabase 可选择新加坡区域；实际访问速度应使用团队所在地区的手机网络测试。

在 Vercel 的 Supabase 集成中关联已有的免费项目。为部署环境设置以下服务端变量，更新后重新部署。

| 变量 | 用途 |
| --- | --- |
| `POSTGRES_URL` | 项目的 PostgreSQL 事务连接池 URI，启用 TLS（`sslmode=require`） |
| `SUPABASE_URL` | Supabase 项目的 HTTPS 地址 |
| `SUPABASE_SECRET_KEY` 或 `SUPABASE_SERVICE_ROLE_KEY` | 服务端访问私有图片存储的密钥 |
| `PATTERN_PUBLIC_ACCESS` | 公开工作台填 `1`，访客可以查看、上传、修改、删除和调用模型 |
| `PATTERN_VISION_PROVIDER`、`PATTERN_VISION_MODEL`、`PATTERN_VISION_API_KEY` | 百炼使用 `dashscope`、已开通的视觉模型 ID 和服务端密钥 |

首次访问 `/api/health` 时，服务会检查 PostgreSQL 中的 `pattern_workbench` schema 并创建或核对私有图片桶 `pattern-media`。数据库连接启用事务锁来分配编号和检查记录版本。大图通过有时效的签名地址直传，后端校验原图后入库。Vercel 免费托管和百炼模型分别计量。

上线时先用两个浏览器会话在预览站点验证入库和读取，再重新部署检查原图。接着在 Vercel 项目的 Domains 中添加域名，并把 Vercel 实际显示的 DNS 记录填入 DNSPod。新云库起初为空；本地备份含有私人图片时请在核实公开授权后迁移。生产与预览环境若使用同一组凭据，两者读写同一份数据。

## 云服务器部署示例

部署目标为一台有持久化磁盘的 Linux 主机，Python 3.13、systemd 和 Caddy。以下是供团队将来部署的步骤，本次验收在本机完成。

1. 把发布源码放到 `/opt/pattern-workbench`，为服务创建低权限系统用户 `pattern`，创建并授权其读写 `/var/lib/pattern-workbench`。业务目录与代码目录分开。
2. 在项目目录执行 `python3.13 -m venv .venv` 和 `.venv/bin/python -m pip install -r requirements.txt`。复制 `.env.example` 为 `.env`。配置 `PATTERN_DATA_DIR=/var/lib/pattern-workbench`、`PATTERN_SECURE_COOKIE=1` 和模型设置。限制 `.env` 仅服务账号及管理员可读。
3. 以服务账号执行 `.venv/bin/python manage.py user admin --role admin`，同理创建成员。密码通过终端提示输入。
4. 将下列 unit 保存为 `/etc/systemd/system/pattern-workbench.service`，执行 `systemctl daemon-reload` 和 `systemctl enable --now pattern-workbench`。

```ini
[Unit]
Description=Pattern Workbench
After=network.target

[Service]
User=pattern
WorkingDirectory=/opt/pattern-workbench
ExecStart=/opt/pattern-workbench/.venv/bin/python server.py --host 127.0.0.1 --port 8765
Restart=on-failure
UMask=0077
NoNewPrivileges=true

[Install]
WantedBy=multi-user.target
```

5. 把团队域名的 DNS 指向主机。在 Caddyfile 中将示例域名换成实际域名，重载 Caddy。放行外部 80/443；后端 8765 仅绑定回环。Caddy 会为符合条件的真实域名申请 HTTPS 证书。见 [Caddy 反向代理教程](https://caddyserver.com/docs/quick-starts/reverse-proxy)。

```caddyfile
patterns.example.org {
    reverse_proxy 127.0.0.1:8765
}
```

6. 上线前以两个实际成员登录，检查跨设备同步、公开模式下访客删除和私有模式下非管理员删档限制、未登录访问图片、HTTPS 会话、备份与恢复。维持单进程服务，使进程内模型限额有效。服务器环境只对外暴露指定路由，原始 HTML 备份、数据库和 .env 均位于静态路由之外。

## 测试和文件

运行 `python -m pip install -r requirements-test.txt` 后，使用同一虚拟环境执行 `python -m pytest -q` 和 `python tests/browser_acceptance.py`。浏览器测试可用 `PATTERN_TEST_BROWSER` 指定 Chromium 可执行文件。JavaScript 回归测试为 `node --test tests/frontend.test.cjs`。测试只生成临时图片、账户和数据库。验收范围见 `TEST-REPORT.md`，原始问题和接口核对见 `SOURCE-ANALYSIS.md`。

| 文件 | 职责 |
|---|---|
| index.html | 原页面、登录、采集及复核、同步、导入导出和打印 |
| server.py / accounts.py | 同源 HTTP 服务、访问控制、会话、登录频控 |
| database.py | 表初始化、事务编号、图像校验、导入去重与版本检测 |
| vision.py | 供应商白名单、视觉提示词、限流、JSON 验证与错误处理 |
| settings.py / .env.example | 读取服务器配置和数据目录 |
| manage.py / maintenance.py | 账户维护、整库备份和恢复 |
| requirements*.txt / tests/ | 实际测试过的直接依赖版本与可复跑用例 |
| original/index.html.bak | 开发前的原始源码，仅用于归档 |

