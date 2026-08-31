[English](deploying.md) · **简体中文**

# 部署 qiao

本指南走的是这样一台机器：一个没有公网 IP 的 MCP server —— 一台 NAT 后的 homelab
服务器 —— 由网页端和移动端的 Claude 与 ChatGPT 访问。如果你打算把它跑在单位或
校园网里，请先跟那个网络的管理员确认。

本文按 **Debian 13** 写。别处的包名和 systemd 细节会有出入。

`qiao` 需要 **Python 3.11 或更新，并且直接用宿主已有的那个** —— Debian 13 上是
3.13，Debian 12 上是 3.11。不需要安装、编译或钉住任何东西：下限压得足够低，使得
当前两代 Debian 的系统解释器都够格，而这正是重点。

## 决定布局的是什么

`qiao` 是通过**把后端作为子进程拉起来**来对接 stdio 后端的。它们之间没有网络，
也不可能有：stdio 是管道，不是协议。

**所以 `qiao` 必须和后端跑在同一台机器上。** 其余一切都由这一个事实推出。

而连接器是从**提供方的服务器**发起访问的 —— 不是从你的手机或笔记本。端点必须能从
公网解析、能从公网访问。私有覆盖网络（Tailscale、WireGuard）不行。

## 两种安排

**B —— 后端待在原地不动。** 它很重，或者授权绑定在那台机器上，或者它要读本地文件，
或者它要跟你局域网里的什么东西通信。`qiao` 跑在它旁边，由一条隧道把 HTTP 送到一台
已有公网地址的主机上。这是常见情形，也是下文完整走一遍的那种。

**A —— 后端可以搬。** 它自包含，放在租来的 VPS 上也很自在。那么 `qiao` 和后端都
住在那台 VPS 上，根本不需要隧道。直接跳到下文《安排 A —— 无隧道》一节。

---

# 安排 B —— 后端在 NAT 后

```
Claude / ChatGPT              (请求来自提供方的后端服务器)
      │ HTTPS :443
      ▼
公网主机 ── 反向代理:终结 TLS,负责取证书
      │ 127.0.0.1:8080        (明文,永不暴露)
      ▼
   反向隧道
      ▼
homelab ── qiao ──stdio──▶ 你的 MCP server
```

TLS 在公网主机上终结。一张证书，一个地方；隧道下游的任何东西都不碰 TLS。

## 谁跑什么

下面会出现三种身份，把它们弄混是这件事出错最常见的方式：

| 身份 | 做什么 |
|---|---|
| **你的登录用户** | clone 源码、装 `uv`、构建 virtualenv、写配置 |
| **root**，经由 `sudo` | 装包、把代码树移进 `/usr/local/lib`、创建服务用户、写 unit 文件，并在构建完成后接管程序树 |
| **`qiao`**，在第 3 步创建 | 运行服务；只拥有自己的状态目录，且**写不了自己的代码** |

**构建以你的登录用户执行，绝不要用 `sudo`。** `uv` 装在你的家目录里，而那不在
root 的 `PATH` 上 —— `sudo` 的 `secure_path` 把它排除了 —— 所以 `sudo uv …`
根本就是“找不到命令”。

下面每一条命令，当且仅当它需要 root 时才带 `sudo`。

## 你需要什么

- 一个你能指向公网主机的**域名**。
- 一台**公网主机**：任意小型 VPS。它跑反向代理和隧道服务端；它永远不跑你的后端。
- 你的 **homelab 机器**，能主动对外发起连接。不需要入站端口，不需要在路由器上做
  端口转发，家里也不需要静态 IP。

> 这里没有任何一步要求你家的宽带接受入站流量 —— 隧道是往外拨的。这也是为什么
> 民用宽带那条“不得架设服务器”的条款在这里不是你要对付的东西。

### 本文里的占位符

下面有若干名字是替你的东西占位的。**每一处都要换成你自己的** —— 照抄的话没有一个
能用：

| 本文里写的 | 换成 |
|---|---|
| `mcp.example.com` | 你要指向公网主机的那个域名 |
| `203.0.113.10` | 你公网主机的真实地址 |
| `8.8.8.8`、`1.1.1.1` | 任意两个你信任的、在你自己网络之外的解析器 |

`example.com` 和 `203.0.113.0/24` 是被保留给文档用的（RFC 2606 与 RFC 5737），
正是为了让这类指南里永远不会写出某台真实主机 —— 这也意味着它们不会解析到任何属于
你的东西，一条命令里若还留着它们，就是还没填。

### 软件包

默认的 Debian 安装一个都没有：它们全是 `priority: optional`，而默认安装只带
`required`、`important` 和 `standard`。请先更新索引，否则一台全新机器会直接
找不到它们。

```bash
# homelab 机器
sudo apt update
sudo apt install git curl python3

# 公网主机
sudo apt update
sudo apt install curl openssl
```

## 1. DNS

把一条记录指向公网主机 —— 用你自己的域名和地址，不是那两个占位符：

```
mcp.example.com.   A   203.0.113.10
```

然后**从你自己的网络之外**确认它能解析，因为连接器不会从你所在的位置去解析它。
任意两个你信任的解析器都行 —— 下面这两个是 Google 和 Cloudflare 的，换成你服务商
自己的也一样：

```bash
dig +short mcp.example.com @8.8.8.8
dig +short mcp.example.com @1.1.1.1
```

两条都必须打印出公网主机的地址，你才能继续：第 4 步的证书走 HTTP-01 签发，在这件事
为真之前必然失败。

## 2. 在 homelab 机器上安装 qiao

这一步里除了那一条 `sudo mv`，全部以**你的登录用户**执行。

> **没有 PyPI 包，也没有容器镜像**，这是有意的。单用户自托管的桥装一次、就地升级，
> 所以仓库的一份 clone 就是全部分发物 —— 而下文的*升级*一节是把这棵树整体替换，
> 而不是更新某个包。

```bash
git clone https://github.com/siqiliu-tsinghua/qiao.git ~/qiao
sudo mv ~/qiao /usr/local/lib/qiao   # mv 保留属主：仍然是你的
cd /usr/local/lib/qiao
```

`/usr/local` 是 FHS 留给“管理员手工安装的软件”的地方，而 Debian 让自己的包离它
远远的，所以发行版发的任何东西都不会跟这棵树撞车。

`mv` 让目录仍归你所有，这正是这一步余下部分不需要 `sudo` 的原因。它在第 3 步易主。

> **要在构建之前搬，不是之后。** virtualenv 会把绝对路径写进它自己的脚本和
> `pyvenv.cfg`，所以一旦 `uv sync` 跑过，这棵树就搬不动了 —— 事后再搬，你会得到
> 一个在已经不存在的路径上崩掉的 `qiao`。先定好安装位置；这就是 `mv` 排在所有
> 事情前面的原因。

### uv 与依赖

```bash
curl -LsSf https://astral.sh/uv/install.sh | sh
source "$HOME/.local/bin/env"          # 安装器会打印这一行；它是必需的

uv sync --frozen
```

### 配置

```bash
uv run qiao init qiao.toml
uv run qiao hash-password --write qiao.toml     # 会提示输入两遍密码
```

> **请用 `--write`。** scrypt 哈希长这样：`scrypt$16384$8$1$salt$digest`，把它
> 经由未加引号的 shell 变量或裸 heredoc 粘贴，shell 会把 `$16384`、`$8`、`$1`
> 展开成空。你会得到一个被悄悄截断的哈希，以及一个拒绝正确密码的登录。

`qiao init` 会写出一个完整文件，每个小节都在、都有注释。**请就地修改那些值 ——
不要用下面这段摘录去替换整个文件**，它只列出需要改动的行：

```toml
base_url = "https://mcp.example.com"   # 公网 URL，不是监听地址

[server]
host = "127.0.0.1"
port = 9000

[backend]
script = "/usr/local/lib/qiao/tests/fixtures/echo_server.py"
# command = "/usr/local/bin/your-mcp-server"
# args = ["--flag", "value"]
# mode = "legacy"
```

`base_url` 是 OAuth 发现文档对外宣告的地址，也是授权响应回显为 `iss` 的那个值。
这里填一个回环地址，你会得到一座在本机上 `curl` 有响应、而从每一个连接器都够不着
的桥 —— 调试起来极其难受。

如果你的后端说的是任何 2026 年之前的协议版本（`2024-11-05`、`2025-06-18`、……），
就设 `mode = "legacy"`。你没法指定某个具体版本；所有握手时代的版本统称 `legacy`。
不设它，则镜像进来的客户端所协商的版本。

如果你手头还没有要桥接的 MCP server，源码里自带了一个：
`tests/fixtures/echo_server.py`，带三个工具 —— `echo`、`add` 和 `drip`。`drip`
每秒汇报一次进度，你可以靠它抓出一个会缓冲响应的代理。

#### 每个客户端共用同一个后端

qiao 只启动**一个**后端进程，你连上来的每个客户端都走它：手机 App、网页客户端、
你添加的每一个连接器。因此你的 server 在调用之间保留的一切 —— 变量、工作目录、
打开的文件、缓存的登录 —— 都被它们共享。

对相当多的 server 来说，这正是你要的：在手机上开个头、到浏览器里接着做，或者让
一个昂贵的会话保持热着，而不是每个连接器各开一个。

对于状态按会话隔离的 server，这是错误的默认值 —— 那样一个客户端就能读到、甚至
覆盖另一个客户端正在做的事。只有你知道你的属于哪一种。

要改成每个客户端各有自己的后端进程：

```toml
[backend]
per_client_process = true
```

打开之前要知道两件事。它需要一个由 qiao 自己启动的后端（`script` 或 `command`）
—— 用 `url` 时 server 已经在跑了，qiao 没法分发它的副本。以及，它意味着**每个真正
发起调用的连接器各跑一份**，所以一个重量级 server 会把内存乘上你实际使用的连接器
数量；它们在空闲 15 分钟后被回收，可用 `per_client_idle_timeout` 调整（设 `0` 则
保留到 qiao 停止）。

分进程能阻止客户端互相看到对方的状态。它**不会**给“后端在宿主上能够到什么”划出
边界 —— 同一个用户、同一批文件、同一个网络。两者都要的话，把后端放进容器再打开
这个开关：**[把后端跑在容器里](backend-in-a-container.zh-CN.md)**，那篇的
“每客户端一个容器”一节讲了 socket 那一侧。

`qiao check` 会在 `sharing:` 一行打印当前生效的是哪种安排。

#### 状态不会自己跨调用留存

同一个客户端的多次调用**并不**共享一个协议会话：claude.ai 每一次工具调用都新开
一个 MCP 会话，而 `2026-07-28` 协议干脆取消了协议级会话。后端记在 MCP 会话名下的
任何东西，到下一次调用时就没了。

后端**进程**确实会留存，所以放在里面的普通变量能活下来。活不过的是**以协议会话
为作用域**的状态。一个需要跨调用连续性的后端必须自己铸造 **handle** —— 在结果里
返回一个 id，让模型下次把它当参数传回来 —— 而不是指望会话替它记住。

`[auth].db_path` 保持生成时的样子。它是相对路径，相对于服务的工作目录解析 ——
第 3 步会把工作目录指向状态目录而不是这里，所以 OAuth 数据库永远不会落进源码树。

### 校验

```bash
uv run qiao check -c qiao.toml
```

它会打印解析后的 `base_url`、监听地址、后端和数据库路径，最后是 `ok`。出现别的
东西就停在这里 —— 服务并不会把它修好。

既然这一步里所有 `uv` 命令都已经跑过了，确认一下 virtualenv 指向的是服务用户能够
执行的那个 Python：

```bash
readlink -f .venv/bin/python3
# /usr/bin/python3.13   ← 在 /usr 下面，不在任何家目录里
```

要在这里查而不是更早查：`uv run` 会重新解析解释器，如果跟已有的那个不一致就会重建
`.venv`，所以唯一有意义的读数，是在最后一次 `uv` 调用之后取的那个。

## 3. 作为服务运行

### 四个目录，各有其理

到目前为止一切都在一个地方。在启动服务之前把它拆开，因为这些东西的生命周期不同：

| 路径 | 属主 | 存放 | 升级时 |
|---|---|---|---|
| `/usr/local/lib/qiao` | `root:root` | 源码及其 virtualenv | **整体替换** |
| `/var/lib/qiao` | `qiao:qiao` | OAuth 数据库 | **保留** |
| `/var/lib/qiao-backend` | `qiao:qiao` | 服务用户的 `$HOME` | **保留，但可弃** |
| `/etc/qiao` | `root:qiao` | `qiao.toml` | **保留** |

这正是 Debian 的服务本来就有的形状 —— Gitea、Grafana 和 Prometheus 都是这么拆的
—— 也是 systemd 的 `StateDirectory=` 和 `/etc/<name>` 这两个约定所围绕的形状。

服务读取程序树和 `/etc/qiao`，只往 `/var/lib` 下面写。这正是“升级 =
`rm -rf /usr/local/lib/qiao` 再装一遍、爆炸半径里没有任何有价值的东西”的由来，
也是服务改不了自己代码（它不拥有那些代码）的由来。

后端以服务用户的身份运行，所以它往那个用户家目录里写的东西，你把家目录放哪它就
落在哪。把那个家目录放在 `/var/lib/qiao` 之外，它就永远不会和 OAuth 数据库共处
一个目录。

```bash
sudo useradd --system --home-dir /var/lib/qiao-backend --shell /usr/sbin/nologin qiao

sudo install -d -o root -g root -m 755 /etc/qiao
sudo install -o root -g qiao -m 640 /usr/local/lib/qiao/qiao.toml /etc/qiao/qiao.toml
sudo rm /usr/local/lib/qiao/qiao.toml

sudo chown -R root:root /usr/local/lib/qiao
sudo ln -sfn /usr/local/lib/qiao/.venv/bin/qiao /usr/local/bin/qiao
```

这个符号链接把 `qiao` 放到所有人的 `PATH` 上，本文后面的维护命令都假定了这一点。

两个 `/var/lib` 目录由 systemd 创建，不在这里建 —— 下面 unit 里的 `StateDirectory=`
会建好它们、把属主设成服务用户，并在沙箱下保持可写。手工创建只会平添把权限位设错
的风险。

配置文件是 `640 root:qiao`：服务可读，除 root 外无人可写。它存着密码哈希，这正是
它不能留在源码树里那个人人可读的位置（`qiao init` 写出它的地方）的原因。

### unit 文件

`/etc/systemd/system/qiao.service`:

```ini
[Unit]
Description=qiao — bridge a local MCP server to a public HTTPS endpoint
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
User=qiao
Group=qiao

# systemd 会创建这两个目录、把属主设为 qiao，并在 ProtectSystem=strict 下保持
# 它们可写。以第一个作为工作目录，可让 OAuth 数据库 —— 以及后端相对当前目录写下
# 的任何东西 —— 落在状态目录而不是源码树里。第二个是服务用户的家目录，后端要在
# 那里存什么就存什么；列在这里是为了让 systemd 把它建出来，不是因为 qiao 会写它。
StateDirectory=qiao qiao-backend
StateDirectoryMode=0700
WorkingDirectory=/var/lib/qiao

ExecStart=/usr/local/lib/qiao/.venv/bin/qiao run -c /etc/qiao/qiao.toml
Restart=on-failure
RestartSec=5

NoNewPrivileges=yes
PrivateTmp=yes
ProtectSystem=strict
ProtectHome=yes

[Install]
WantedBy=multi-user.target
```

是 `Restart=on-failure`，不是 `always`。一个根本起不来的 unit —— `ExecStart` 写错、
解释器读不到 —— 必须最终停在 `failed`，你才看得见它。在 `Restart=always` 下它会
永远扑腾，而 `systemctl status` 报告 `activating`，一眼看去很像成功。

直接调用 virtualenv 里的 `qiao` 可以把 `uv` 排除在运行时之外，于是在上面那套加固
之下，服务不需要任何可写的缓存目录。

> **你的后端继承这个用户 —— 也继承这个沙箱。** `qiao` 把后端作为子进程拉起，所以
> 它以 `qiao` 身份运行，拥有同样的访问权，**包括对 `qiao` 的 OAuth 数据库的访问**。
> 它同样被这套加固约束：`$HOME` 是 `/var/lib/qiao-backend`，工作目录是
> `/var/lib/qiao`，这两个是**仅有的**可写路径，`ProtectHome=yes` 藏起 `/home` 和
> `/root`，而 `ProtectSystem=strict` 让其余部分只读。
>
> **这会跟你之所以选择安排 B 的理由正面相撞。** 一个之所以留在这台机器上、是因为
> 它要读本地文件或者要往别处写状态的后端，会干干净净地启动、通过 `qiao check`、
> 正常响应发现请求 —— 然后在第一次真实工具调用时以一堆看起来像“后端自身 bug”的
> 文件错误失败。`echo_server.py` 不碰自身之外的任何东西，所以拿它验证在这件事上
> 什么都证明不了；失败在等着真正的后端。请用 `ReadWritePaths=` 和 `ReadOnlyPaths=`
> 授予它需要的路径，或者放宽 `ProtectHome` / `ProtectSystem`。
>
> 后端需要从**某个人的**家目录里取用的东西 —— 配置文件、密钥、凭据 —— 都必须改成
> 系统级安装：`ProtectHome=yes` 直接把 `/home` 藏了起来。注意它是“藏”而不是“禁”，
> 所以后端看到的是一个**空的** `/home`，不是权限错误，于是它会报告文件不存在。
> 当某个明明存在的东西被报告“找不到”时，请把这一条算进去。
>
> 要让后端以**另一个**用户运行，就把 `command` 指向一个包装脚本，让它在 exec 真正
> 的 server 之前先降权（`setpriv`、`sudo -u`）。

### 启动，并确认它真的起来了

```bash
sudo systemctl daemon-reload
sudo systemctl enable --now qiao
```

**不要只凭 `systemctl status` 下判断**，也不要在第一秒就下判断。等一会儿，然后问
三个问题：

```bash
systemctl is-active qiao          # active
systemctl show qiao -p NRestarts --value   # 0
ss -tlnp | grep 9000              # LISTEN 127.0.0.1:9000
```

`active` 配上一个不断增长的 `NRestarts`，那是崩溃循环，不是正在运行的服务。三者
只要有一个对不上，先去看下文《排障》一节再继续 —— 在这三条都成立之前，本文后面的
任何东西都不可能工作。

然后，在任何代理和隧道介入之前，先确认 qiao 自己会应答：

```bash
curl -sS -o /dev/null -w '%{http_code}\n' \
  http://127.0.0.1:9000/.well-known/oauth-protected-resource/mcp     # 200

curl -sS -i -X POST http://127.0.0.1:9000/mcp \
  -H 'Content-Type: application/json' \
  -d '{"jsonrpc":"2.0","id":1,"method":"tools/list"}' | head -3      # 401
```

那个 401 必须带着 `www-authenticate: Bearer resource_metadata="…"` 响应头。这里
返回 200 意味着大门根本不在链路上。

## 4. 公网主机上的反向代理与隧道服务端

### 防火墙

多数服务商会在实例前面架一层自己的防火墙，在他们的控制台里配置，与机器上跑的东西
完全无关 —— 而主机自身可能还另有 `nftables`、`ufw`，或者干脆什么都没有。不管你有
几层，**这四个端口都必须对互联网开放**：

| 端口 | 为什么 |
|---|---|
| 22 | ssh —— 见下文《加固公网主机》一节 |
| 80 | ACME HTTP-01 —— **保持开放，续期需要它** |
| 443 | HTTPS |
| 7000 | 隧道控制端口 —— 守着它的只有那个共享 token |

一台默认的实例往往只开了 22。请在继续之前把另外三个也打开：80 关着，第 4 步的
证书永远签不下来；7000 关着，第 5 步的隧道永远连不上 —— 而这两个失败都不会有任何
迹象指向防火墙。

**不要开放被隧道出来的那个端口（下面的 8080）。** 它跑的是明文，而反向代理经由
回环就能够到它。

### Caddy

选 Caddy，因为 ACME 是内建的 —— 不必再维护一层 certbot —— 而且 `reverse_proxy`
不缓冲响应，流式传输不需要任何配置就能工作。你要是更愿意用 nginx，文末有一个
nginx 版本。

Debian 自带 `caddy` 包。Caddy 自己的仓库有更新的版本：

```bash
sudo apt install -y debian-keyring debian-archive-keyring apt-transport-https
curl -1sLf 'https://dl.cloudsmith.io/public/caddy/stable/gpg.key' \
  | sudo gpg --dearmor -o /usr/share/keyrings/caddy-stable-archive-keyring.gpg
curl -1sLf 'https://dl.cloudsmith.io/public/caddy/stable/debian.deb.txt' \
  | sudo tee /etc/apt/sources.list.d/caddy-stable.list
sudo apt update && sudo apt install -y caddy
```

`/etc/caddy/Caddyfile`:

```caddy
{
	email you@example.com
}

mcp.example.com {
	# 这是调用方公网地址唯一被记下来的地方：qiao 自己在隧道后面，只看得到回环。
	# 请保留它 —— 下文《封禁扫描器》一节要读这个文件，而它事后无法重建。
	log {
		output file /var/log/caddy/qiao-access.log {
			roll_size 10MiB
			roll_keep 5
		}
		format json
	}

	reverse_proxy 127.0.0.1:8080 {
		transport http {
			# 必须小于上游的 keep-alive。见下文《keep-alive 不变式》一节 ——
			# 两边的默认值恰好是反的。
			keepalive 30s
		}
	}
}
```

```bash
sudo systemctl reload caddy
```

证书在第一次针对该域名的请求时签发。签下来之后，检查证书链是否完整：

```bash
openssl s_client -connect mcp.example.com:443 -servername mcp.example.com \
  </dev/null 2>/dev/null | grep -E 'Verify return code'
```

你要的是 `Verify return code: 0`。连接器的后端对证书链比浏览器严格得多；缺一张
中间证书，会得到一个在 Chrome 里打开完全正常、却添加不成连接器的站点。

### frp

[frp](https://github.com/fatedier/frp) 以发布压缩包的形式提供，不是软件包。公网
主机需要 `frps`，homelab 机器需要 `frpc`；现在两边都装上。

```bash
FRP_VERSION=      # 到 releases 页面查当前版本并填在这里
ARCH=linux_amd64  # 或 linux_arm64

curl -LO "https://github.com/fatedier/frp/releases/download/v${FRP_VERSION}/frp_${FRP_VERSION}_${ARCH}.tar.gz"
tar xzf "frp_${FRP_VERSION}_${ARCH}.tar.gz"

sudo install -m755 "frp_${FRP_VERSION}_${ARCH}/frps" /usr/local/bin/   # 公网主机
sudo install -m755 "frp_${FRP_VERSION}_${ARCH}/frpc" /usr/local/bin/   # homelab
```

在公网主机上**只生成一次**共享 token 并保存好 —— 两边出示的必须是同一个字符串：

```bash
openssl rand -base64 32
```

公网主机上的 `/opt/frp/frps.toml`：

```toml
bindPort = 7000

# 被隧道出来的端口只绑回环，于是反向代理够得到它、而互联网够不到 ——
# 不管防火墙碰巧允许了什么。
proxyBindAddr = "127.0.0.1"

auth.method = "token"
auth.token = "<你刚生成的那个 token>"

# frp 的默认是完全不限：任何出示了 token 的客户端都可以占用任意远程端口。
# 把它收窄到本部署实际用的那一个，这样 token 泄露也换不到它原本就在做的事之外
# 的任何东西。
allowPorts = [{ single = 8080 }]
maxPortsPerClient = 1
```

没有 token，任何能够到 7000 端口的人都能注册一条隧道。有 token 而没有 `allowPorts`，
他们能注册任意端口。

`/etc/systemd/system/frps.service`:

```ini
[Unit]
Description=frp server
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
ExecStart=/usr/local/bin/frps -c /opt/frp/frps.toml
Restart=on-failure
RestartSec=5

[Install]
WantedBy=multi-user.target
```

```bash
sudo systemctl daemon-reload
sudo systemctl enable --now frps
ss -tlnp | grep 7000
```

**此时应该只看到 7000 端口。** 被隧道出来的 8080 还不存在：frps 要等客户端在下一步
注册时才会打开它。

## 5. homelab 机器上的 frp 客户端

`/opt/frp/frpc.toml`:

```toml
serverAddr = "203.0.113.10"
serverPort = 7000

auth.method = "token"
auth.token = "<跟 frps.toml 里完全相同的那个 token>"

[[proxies]]
name = "qiao"
type = "tcp"
localIP = "127.0.0.1"
localPort = 9000      # qiao 监听的地方
remotePort = 8080     # 反向代理指向的地方
```

**不要在这里另生成一个 token。** 不匹配是静默失败的：客户端永远重试，公网主机上的
8080 永远打不开，而第一个症状是下一步里的 502 —— 那看起来像是“隧道有问题”这么个
笼统的毛病，而不是 token 这个具体原因。

`/etc/systemd/system/frpc.service` 与 `frps.service` 形状相同，只是
`ExecStart=/usr/local/bin/frpc -c /opt/frp/frpc.toml`。然后：

```bash
sudo systemctl daemon-reload
sudo systemctl enable --now frpc
sudo journalctl -u frpc -n 20 --no-pager      # 应看到 “start proxy success”
```

在公网主机上，8080 现在应该在回环上监听了：

```bash
ss -tlnp | grep 8080
```

现在这条隧道是唯一撑着这个端点的东西：**它一断，公网 URL 就返回 502。**

## 6. 验证公网端点

```bash
curl -sS https://mcp.example.com/.well-known/oauth-protected-resource/mcp
curl -sS https://mcp.example.com/.well-known/oauth-authorization-server

curl -sS -i -X POST https://mcp.example.com/mcp \
  -H 'Content-Type: application/json' \
  -d '{"jsonrpc":"2.0","id":1,"method":"tools/list"}' | head -5
```

最后那条必须是 **401**，并带有一个指明资源元数据 URL 的 `WWW-Authenticate` 头 ——
跟你在第 3 步本地拿到的是同一个答案，只不过现在穿过了 TLS 和隧道。返回 200 意味着
大门不在链路上。返回 502 意味着隧道断了。`/` 上返回 404 是正确且符合预期的：
`qiao` 只挂载 `/mcp`、那些 OAuth 端点和登录页。

把它添加到连接器另有一套前提条件，两家提供方都没有文档说明 —— 见 README。

---

# 加固公网主机

`SECURITY.zh-CN.md` 讲了 `qiao` 负责什么：OAuth 这道门，以及门之外什么都不负责。
**主机本身不在那条边界里 —— 它是你的。** 而这一台值得格外上心，因为它同时干着
两份活：它是你在公网上唯一的机器，同时又是回到那台 NAT 后机器的通路。丢了它，
两样一起丢。

本指南不逐条给出命令 —— 它们在别处有充分文档，而且会变。下面是清单，附上可供
检索的关键词。

> **这一节里的每一项改动，改的都是你抵达这台机器的方式。** 请先读下文《别把自己
> 锁在门外》—— 尤其是那个死手开关，当错的是一条防火墙规则时，它是唯一还管用的
> 东西。

**SSH。** 只用密钥，禁密码，禁 root —— **必须按这个顺序**，否则这项改动会把你锁在
你正在改的那台机器外面：

1. **先装公钥。** 把它放进公网主机的 `~/.ssh/authorized_keys`，然后开**第二个**
   终端，用它真正登录一次。不是“应该能通” —— 是真的登进去。在那次登录成功之前，
   别关掉你当前这个会话；它是你与“重装机器”之间唯一的东西。
2. **然后才禁用密码。** 在 `/etc/ssh/sshd_config`（或 `/etc/ssh/sshd_config.d/`
   下的 drop-in）里设 `PasswordAuthentication no` 和 `PubkeyAuthentication yes`。
   reload 之前先跑 `sshd -t` 检查语法，reload 之后再用一条新连接验证一次。
3. `PermitRootLogin no`。
4. `AllowUsers` —— 点名允许登录的那一个账户，而不是对机器上每个账户都敞开。

清楚每一把授权公钥分别对应哪一把私钥，这样你才能删掉其中一把而不会把自己锁在
门外。

检索词：*ssh key-only authentication debian*、*sshd_config hardening*。

**给尝试次数限速。** `fail2ban` 配 `sshd` jail 是标准答案；从这个端口可达的那一刻
起，它就会被持续扫描。检索：*fail2ban sshd jail debian*。

> 这不是在防范什么假想中的东西。证书一签发就会被登记进证书透明度（CT）日志，而
> 扫描器就盯着那些日志 —— 请预期在第一张证书签发后**几秒之内**，就有陌生地址来
> 请求你的新主机名，而那时你还没在任何地方公布过它。
> **从你的端点拿到证书的那一刻起，它就是公开信息。**

**不用人催就打补丁。** 一台你每月才登录两次的面向公网的机器，恰恰是你最容易忘记
更新的那一台。检索：*unattended-upgrades debian security only*。

## 封禁扫描器

上面那个 `sshd` jail 盯的是 22 端口。目前还没有任何东西盯着 443，而噪声其实都在
443 上。在一个公网端点上，抵达反向代理的请求**大多数**都是扫描器，在遍历一堆
根本不存在的路径 —— 单个地址一分钟内发几百次是常事。这些都不是冲着 qiao 来的；
它就是“拥有一张证书”所附带的背景辐射。

**这必须跑在公网主机上，而且只能在那里。** qiao 在隧道后面，它看到的每一个请求都
来自回环，而它的活动日志按设计只记录操作、不记录调用方。调用方的真实地址只存在于
一个地方 —— 你在第 4 步配好的那份访问日志。

### 第一步：确认封禁真的能发生

`fail2ban` 会心安理得地记下一次封禁，哪怕它的防火墙命令根本不存在 —— 而有些主机
交给你的正是这种状态。这个包自带
`/etc/fail2ban/jail.d/defaults-debian.conf`，它会打开 `sshd` jail 并把
`banaction = nftables` 写死。但它对防火墙的依赖是
`Recommends: nftables | iptables` —— 一个**二选一**。你机器上原本有哪一个，决定了
那条写死的动作能不能跑起来：

- **原版 Debian 13 自带 `nftables`**（它是默认的防火墙栈），所以一次普通安装开箱
  就能真正执行封禁。如果你的主机是这种，下面的检查会通过，不花你任何代价。
- **服务商的云镜像未必如此。** 镜像是各家按自己的口味重新构建的，而防火墙栈正是
  他们会改动的东西之一：有的只带 `iptables`，有的预装的是 `ufw`，还有的两者都不带、
  把选择留给你。这几种情况都已经满足了那个 `Recommends`，于是
  `apt install fail2ban` 从来不会把 `nft` 拉进来，而那条写死的
  `banaction = nftables` 无事可执行。**不要假定你的镜像与发行版的默认一致 ——
  自己查一遍，缺什么就自己补装。**

坏掉的这种情况之所以危险，是因为它能通过你能想到的每一项检查。
`fail2ban-client status sshd` 会报告 jail 处于活动状态，并在 `Total banned` 下
计数；日志里写着 `NOTICE [sshd] Ban 203.0.113.5`。只有下一行 —— 没有任何东西提醒
你去看的那一行 —— 写着 `nft: not found`，而**从来没有一个包被丢弃过**。所以请
直接检查防火墙，而不是检查 `fail2ban` 对它自己的看法：

```bash
command -v nft || sudo apt install -y nftables
sudo grep -iE 'stderr|Failed to execute ban' /var/log/fail2ban.log | tail
```

第二条命令应该什么都不打印。如果它打印 `nft: not found`，那么你的 jail 有史以来
记下的每一次封禁都只是装样子。

光装上 `nftables` 还不够 —— `fail2ban` 是在某个 jail 的动作启动时构建防火墙规则的，
而 `fail2ban-client reload` 不会重启已经在跑的动作。请重启服务，然后用一次你自己
挑的封禁来证明它确实生效：

```bash
sudo systemctl restart fail2ban
sudo fail2ban-client set sshd banip 203.0.113.5   # RFC 5737 保留地址，绝不会是真实主机
sudo nft list ruleset
sudo fail2ban-client set sshd unbanip 203.0.113.5
```

**在那次封禁之前 `nft list ruleset` 为空并不是故障。** 较新的 `fail2ban` 按需创建
自己的表，所以在第一个地址真正被封之前什么都不存在 —— 这恰恰就是上面那种坏掉的
状态如此容易被误认为正常的原因。你要看到的是一张包含你那个测试地址的 `f2b-table`、
一条 `policy` 为 `accept` 的链，以及一条只匹配集合成员的 reject 规则：

```
chain f2b-chain {
        type filter hook input priority filter - 1; policy accept;
        tcp dport 22 ip saddr @addr-set-sshd reject with icmp port-unreachable
}
```

要检查的是 `policy accept` 这一处。这条链默认什么都不丢；只有名单上的地址在名单
上的端口才会被拒绝。

> 让 `nftables.service` 保持 disabled，这也是 Debian 发它时的状态。它的
> `/etc/nftables.conf` 以 `flush ruleset` 开头 —— 之后再启用它，会把 `fail2ban`
> 的表连同当时正在生效的封禁一起抹掉，而且不会告诉你。

### 两个 filter

扫描器是靠 **qiao 不提供什么**来匹配的，而不是靠一张已知攻击路径清单 —— qiao 的
端点列表又短又固定，所以这个判据会随着扫描器风尚变化而始终正确。

```bash
sudo tee /etc/fail2ban/filter.d/qiao-probe.conf > /dev/null << 'EOF'
[Definition]

datepattern = "ts":{EPOCH}

failregex = ^\{"level":"[^"]*",.*?"client_ip":"<HOST>",.*?"uri":"(?!/(?:mcp|authorize|token|register|revoke|qiao/login|favicon\.ico|\.well-known/))[^"]*",.*?,"status":(?:0|[13-5][0-9][0-9]),

ignoreregex =
EOF
```

那张列表里有两项是用来避免你封掉自己或自己的证书的，**不能删**：

- **`/.well-known/`** —— ACME 续期就住在它下面。封了 Let's Encrypt，你会在 60 天
  后失去证书，而那时原因不会是显而易见的。这里保持宽泛，而没有点名 qiao 实际提供
  的那三份元数据文档，是因为连接器会去探测一些没有任何规范完全钉死的发现路径。
- **`/favicon.ico`** —— 登录页会请求它而 qiao 没有，所以每次你授权一个客户端时，
  你自己的浏览器都会在这里制造 404。

拿到 2xx 的请求永远不计数：如果 qiao 成功应答了，那这条路径就是真实存在的，过时的
是上面那张列表。

第二个 filter 针对密码这道门。密码错误时 qiao 自己什么都不记 —— 这次尝试只能以
一个状态码的形式出现在代理的日志里：

```bash
sudo tee /etc/fail2ban/filter.d/qiao-auth.conf > /dev/null << 'EOF'
[Definition]

datepattern = "ts":{EPOCH}

failregex = ^\{"level":"[^"]*",.*?"client_ip":"<HOST>",.*?"method":"POST",.*?"uri":"/qiao/login(?:\?[^"]*)?",.*?,"status":(?:401|429),

ignoreregex =
EOF
```

`401` 是密码错误，`429` 是在门已经锁定期间又试了一次。`400` —— 登录链接过期 ——
是有意不列入的：那是一个把标签页开了一整夜的 owner 会得到的东西。

### jail

```bash
sudo tee /etc/fail2ban/jail.d/qiao.local > /dev/null << 'EOF'
[qiao-probe]
enabled  = true
backend  = auto
logpath  = /var/log/caddy/qiao-access.log
filter   = qiao-probe
port     = http,https
findtime = 10m
maxretry = 3
bantime  = 12h

[qiao-auth]
enabled  = true
backend  = auto
logpath  = /var/log/caddy/qiao-access.log
filter   = qiao-auth
port     = http,https
findtime = 10m
maxretry = 4
bantime  = 1h
EOF

sudo systemctl enable --now fail2ban && sudo fail2ban-client reload
```

其中有三行是值得理解的选择。

**是 `port = http,https`，不是 `allports`。** 通常的建议是把地址在所有端口上封掉，
而在这里那是错误的默认：这台主机同时还是你进入 NAT 后那台机器的通路。一个在所有
端口上被封的地址，就是一个 SSH 不进来的地址 —— 于是最有可能触发这些 jail 的那个
失误，也就是**你自己的**失误，会一次性让你失去两台机器。把范围限定在 web 端口，
误封只是一点麻烦，你还能登录进去解开它。

**`backend = auto` 加上显式的 `logpath`。** 如果你的 `jail.local` 在 `[DEFAULT]`
里设了 `backend = systemd` —— Debian 上 `sshd` jail 的常见配置 —— 那么这两个 jail
必须覆盖它。它们读的是文件，不是 journal。

**门上的 `maxretry = 4`，低于 qiao 自己的 5 次上限。** qiao 在五次密码错误后锁门，
而那个锁定是**全局**的而非按地址的 —— 于是一个乱猜的陌生人就能让**你**授权不了
客户端。在第四次尝试就封掉来源，单地址的猜测者永远到不了第五次。

### 拿你自己的日志来验证

别对这些正则想当然 —— 拿你已经有的流量跑一遍：

```bash
sudo fail2ban-regex /var/log/caddy/qiao-access.log /etc/fail2ban/filter.d/qiao-probe.conf
sudo fail2ban-client status qiao-probe
```

你要看到的是一个很大的 `matched` 计数、一行覆盖文件中**每一行**的
`Date template hits`，以及 —— 最重要的 —— 没有任何一个你认得的地址。连接器的流量
来自提供方自己的地址段、带着点明产品名的 user-agent，不应该匹配上任何一个 filter。

解封一个地址：

```bash
sudo fail2ban-client set qiao-probe unbanip 203.0.113.5
```

两点提醒。**`/` 不在白名单上** —— 没有任何正当用途会去请求它，但它同时也是你想
“看看服务活着没有”时第一个会打开的东西，而十分钟内这样查三次就会把你自己从 web
端口上封掉。请改用第 6 步里那几条 `curl`。以及，**这些 filter 读的是 Caddy 的 JSON
日志**；换成 nginx，字段就不一样了，正则需要按你选定的 `log_format` 重写。

**隧道控制端口。** 7000 端口对全世界开放，而挡在它前面的只有那个共享 token。如果
你的 homelab 有足够稳定的地址，就在服务商的防火墙上把 7000 限定给它，别再单靠
token。如果没有，就把那个 token 完全当作密码对待：够长、够随机，一旦泄露就轮换。

**把服务商的防火墙当作最外围的篱笆。** 上面这一切都是它后面的纵深防御 —— 被隧道
出来的那个端口（8080）无论如何都必须对互联网关闭，这正是 `proxyBindAddr` 和防火墙
表两者共同保证的事。

---

# 别把自己锁在门外

这适用于任何**改动对象就是你脚下那条路**的操作：隧道、`sshd`、防火墙、路由。
陷阱在于**失败的反馈和补救手段走的是同一条线**。命令一落地，你既看不到发生了什么，
也无法修复它，因为两者都需要你刚刚改掉的那条连接。

**规矩：动一条路之前，先有第二条路并证明它可用 —— 然后从第二条路上去做这个改动。**

三个部分都要落实：

1. **先有。** 事后才建的第二条路不算第二条路。
2. **证明。** 实际从它连上去一次，成功。“应该能通”不是证明。
3. **从它上面动手。** 不是备着 —— 真的从另一侧执行命令，这样第一条断掉时，你的
   会话不在它上面。

## 防火墙规则是个例外 —— 第二条路救不了

上面这一切都假定故障只夺走一条路、还剩另一条。防火墙规则不是这样：一条写错的规则
会**在所有路上同时、立刻**丢掉入站流量，包括下面那道侧门。两条路在这里一点用都
没有。

剩下的只有你事先排好的回滚，或者服务商的控制台。**所以，在应用规则之前就把回滚
排好队：**

```bash
sudo nft list ruleset > /root/rules.bak
sudo sh -c 'sleep 300 && nft flush ruleset && nft -f /root/rules.bak' &
```

**那个 `flush` 不是可有可无的。** `nft -f` 是把保存的规则集**追加**到已经加载的
规则上，所以不先 flush，恢复就会在那些仍然存在的 table 上失败 —— 而一个会失败的
死手开关比没有更糟，因为你正指望着它。flush 同时也会清掉 `fail2ban` 的表，事后
重启一下该服务让它重建即可。

应用改动，然后用一条**全新的**连接证明你还进得去，确认之后再 `kill` 掉那个睡着的
任务。如果进不去，什么都别动：五分钟后规则会自己回滚。

**在你需要它之前，先找到你服务商的串口或 VNC 控制台。** 它是回到一台“防火墙正在
拒绝你”的机器的唯一途径，而等被锁在外面了才开始找它，就太晚了。（你的 homelab
机器没有这种控制台 —— 所以上面那条规矩在那边只会更重要，不会更不重要。）

## 没有第二条路时：临时的侧门

侧门不必是一个完整的环境。它只需要让目标机器能**向外拨**到它：只要目标还有出网
能力，它就还够得着。宁可花那十分钟，也别就这么硬上。

随便开一台便宜 VPS，照第 4 步在上面装 `frps`，然后在目标机器上**新增第二个
`frpc`** 指向它、把 22 端口映出去 —— 现有那个原封不动。从它连过去一次，成功。
只有到那时才开始危险的操作，做完就把侧门销毁。临时侧门不需要静态 IP，这也顺带
避免了为一个你忘记释放的地址持续付费。

## 配套的其余部分

- **应用之前先做语法检查：** `sshd -t`、`caddy validate --config
  /etc/caddy/Caddyfile`、`systemd-analyze verify`、`qiao check`。
- **reload 之后，用一条全新的连接来验证。** 你正坐在里面的那个会话是在改动之前
  建立的；它还活着并不能证明任何事。**在新连接成功之前，别关掉它。**
- **删除排到最后。** 让旧服务保持 `enabled`、旧主机再开几天。删除是唯一不可逆的
  那一步。
- **DNS 是分水岭。** 切换之前一切可逆；切换之后你只能等 TTL 过期。顺序永远是：
  两条路都验证通过，然后才动 DNS。

## 它救不了什么

两条路防的是**服务级**的锁死，而且只在机器还能开机、还跑着 `sshd`、还能出网的
前提下有效。一个打掉内核网络栈、写坏网卡配置，或者干脆让机器起不来的改动，超出
任何隧道的能力范围 —— 那需要物理接触或带外管理，而 NAT 后的 homelab 机器通常
两样都没有。所以在对它执行一条命令之前先问一句：*这会不会让机器连不上网？*
如果有可能，就等到有人能站在它跟前的时候再做。

---

# 备份 OAuth 数据库

你那些已连接的客户端所依赖的一切都在一个文件里 ——
`/var/lib/qiao/qiao_oauth.db`：它们做过的注册，以及它们持有的 refresh token。
丢了它，每一个连接器都得在每一台设备上重新添加并重新授权。

**直接复制那个文件是不够的，而且失败是静默的。**

`qiao` 让数据库运行在 WAL 模式下，所以一个运行中的部署，绝大多数行都住在
`qiao_oauth.db-wal` 里而不在 `qiao_oauth.db` 里。复制那个 `.db` —— 在
`systemctl stop` 之前还是之后都一样 —— 你会得到一个合法的**空**数据库，而且没有
任何报错。请改用那条命令。它对运行中的服务是安全的：

```bash
sudo sh -c 'cd /var/lib/qiao && qiao backup -c /etc/qiao/qiao.toml /root/qiao-backup.db'
```

```
source:   /var/lib/qiao/qiao_oauth.db
backup:   /root/qiao-backup.db
clients:  23
refresh:  21
access:   1
ok
```

**那几个计数就是验证** —— 请读它们，而不是信任退出码。`clients` 和 `refresh` 非零
才说明你手里是真东西；`access` 是短命的，合理地可能为零。结果是单独一个 `0600`
文件，没有任何附属文件，所以可以单独搬走。

之所以要 `cd` 进状态目录，是因为 `db_path` 是相对路径，和服务一样从工作目录开始
解析。数据库在别处时用 `--db`：

```bash
sudo qiao backup --db /home/you/qiao/oauth.db /root/qiao-backup.db
```

把结果复制到机器之外。**放在同一块盘上的备份能扛住你的失误，扛不住那块盘的失效。**

---

# 升级

那套目录拆分就是为这件事存在的。程序树是可弃的；里面没有任何你会心疼的东西。

```bash
sudo systemctl stop qiao
sudo rm -rf /usr/local/lib/qiao

# 把新源码放到 /usr/local/lib/qiao 并归你所有，与第 2 步完全一样，
# 然后以你的登录用户执行，绝不要用 sudo：
cd /usr/local/lib/qiao && uv sync --frozen

sudo chown -R root:root /usr/local/lib/qiao
sudo ln -sfn /usr/local/lib/qiao/.venv/bin/qiao /usr/local/bin/qiao

sudo systemctl start qiao
```

然后问第 3 步里那同样的三个问题。OAuth 数据库和 `/etc/qiao/qiao.toml` 全程不受
影响，所以**已连接的客户端继续可用** —— 它们的令牌住在数据库里，不在你刚替换掉的
那棵树里。

如果某个版本改了配置格式，在启动之前就把它抓出来：

```bash
sudo qiao check -c /etc/qiao/qiao.toml
```

## 把一个已有的安装迁进这套布局

如果 `qiao` 已经以别的方式在跑 —— 比如从你家目录里的一个 clone、以你自己的登录
身份 —— 那么迁移就是上面的升级再加一步：把数据库搬过来而不把它搬空。

在动任何东西之前，先读清楚正在跑的那个到底把东西放在哪；`db_path` 可能是相对路径，
那样它会相对 `WorkingDirectory` 解析：

```bash
systemctl cat qiao | grep -E 'User|WorkingDirectory|ExecStart'
```

1. **按第 2、3 步装好新布局**，但先不要 enable 那个 unit。这一步不触碰任何正在
   运行的东西。

2. **备份旧数据库**并复制到机器之外，用 `--db` 指向它。记下那几个计数。

3. **停掉并 disable 旧服务。** 如果它和新 unit 同名，那就没什么好区分的 ——
   disable 它、把新 unit 覆盖上去，并接受中间这段停机。

4. **把备份写到新路径**并修正属主：

   ```bash
   sudo qiao backup --db /home/you/qiao/oauth.db /var/lib/qiao/qiao_oauth.db
   sudo chown qiao:qiao /var/lib/qiao/qiao_oauth.db
   ```

   计数必须与第 2 步一致。不一致就停下：旧文件还完好，而这正是这件事仍可挽回的
   唯一原因。

5. **启动新服务**，按第 3 步验证，再按第 6 步重新验证端点。

把旧的那棵树留一周。它是唯一一条不依赖“你的备份是好的”这个前提的回滚路径。

**有两样东西绝不能变**，否则客户端活不下来：`base_url`，它是令牌被签发时所针对的
`issuer`；以及密码哈希 —— 一个新的哈希就是一个新的密码。

迁移之后的第一次请求，预期每个已连接的客户端会产生一次 `404`：它们在恢复一个随旧
进程一起死掉的会话，然后会自行重新初始化。也预期 access token 的计数会下降；
`qiao` 在启动时清理过期的那些。判断这次迁移成不成功，要看 `clients` 和 `refresh`。

---

# keep-alive 不变式

**上游保持连接存活的时间，必须长于下游把连接闲置在池子里的时间。** 这条在你换成
任何代理时都成立，而搞反了它，是这套栈里最难诊断的故障。

两边的默认值恰好是反的：

| | 默认值 |
|---|---|
| uvicorn `timeout_keep_alive` | 5 秒 |
| Caddy `reverse_proxy` 闲置 | 2 分钟 |

上游先关，代理仍以为这个套接字是好的，于是下一个请求复用了一个已死的连接。结果是
一个间歇性的 **502，而服务端日志里连一条记录都没有**，因为请求根本没到达。它表现
出来就是“那个工具有时候会失败，重试一下就好了”。

`qiao` 把 `timeout_keep_alive` 设为 300 秒；上面那份 Caddyfile 池化 30 秒。不管你
在前面放什么，都保持这个大小关系。

**流式检查要等到接上一个连接器之后**（见 README），因为每一次对 `/mcp` 的调用都在
门后面。接上之后调用 `drip`：进度通知应当每秒到达一条。一个会缓冲的代理会在调用
结束时把它们一起送来，而这在遇到某件耗时很久的事情之前，看起来跟正常的服务器一
模一样。

---

# 安排 A —— 无隧道

如果后端可以住在公网主机上，就把两者都放在那里，从架构图上划掉两个方框。上面的
一切都适用，除了 frp：按第 2、3 步把 `qiao` 和后端装在 VPS 上，保持
`host = "127.0.0.1"` 和 `port = 9000`，让反向代理直接指向它。

同一种安排也覆盖“后端已经在某个可达之处说 HTTP”的情形 —— 在 `[backend]` 里用
`url` 代替 `script` 或 `command`：

```toml
[backend]
url = "http://127.0.0.1:8931/mcp"
```

---

# 用 nginx 代替 Caddy

那样证书就得你自己安排了（certbot 或别的）。真正要紧的配置是：

```nginx
location / {
    proxy_pass http://127.0.0.1:8080;
    proxy_http_version 1.1;

    # 没有这一行，流式响应会被一直攥到调用结束，所有进度通知一起到达。
    proxy_buffering off;

    # nginx 默认在上游沉默 60 秒后放弃。一个思考得比这更久的工具并没有卡住；
    # 请把它调到超过你预期的最慢那次调用。Caddy 没有这样的期限。
    proxy_read_timeout 300s;

    proxy_set_header Host              $host;
    proxy_set_header X-Forwarded-Proto $scheme;
    proxy_set_header X-Forwarded-For   $proxy_add_x_forwarded_for;
}
```

`proxy_buffering off` 不是可选项。Streamable HTTP 在没有它的情况下也能工作 ——
一直工作到某个工具花了几秒钟为止，然后就不行了。

在这份配置下不会出现 keep-alive 不变式的问题：nginx 只有在你声明了带 `keepalive`
的 `upstream` 块时才会池化上游连接，而一个裸的 `proxy_pass` 每个请求都新开连接。
如果你确实加了一个，请让它的 `keepalive_timeout` 低于 qiao 的 300 秒 —— 和 Caddy
那份配置池化 30 秒是同一个道理。

---

# 排障

**`sudo: uv: command not found`** —— `uv` 住在你的家目录里，而 `sudo` 不会把它放上
`PATH`。第 2 步里的任何东西都不该用 `sudo` 跑；见前文《谁跑什么》一节。

**服务停在 `activating`，或者 `NRestarts` 一直在涨** —— 它在崩溃循环。原因在
journal 里：

```bash
sudo journalctl -u qiao -n 30 --no-pager
```

**后端在服务里的表现和手工跑不一样** —— 以服务用户的身份跑它，这是唯一能看到
`qiao` 所看到的东西的办法：

```bash
sudo -u qiao -H /usr/local/bin/your-mcp-server </dev/null | head -5
```

任何不是 JSON 的东西就是答案。

**`.venv/bin/qiao` 上出现 `status=203/EXEC` 和 `Permission denied`** ——
virtualenv 指向了一个服务用户读不到的解释器，几乎总是因为 `uv sync` 是在 `sudo`
下跑的，于是在 `/root` 下面装了一个：

```bash
readlink -f /usr/local/lib/qiao/.venv/bin/python3
```

如果那个路径在 `/root` 或 `/home` 下面而不在 `/usr` 下面，就以你自己的用户重建它：

```bash
sudo rm -rf /usr/local/lib/qiao/.venv
sudo chown -R "$USER" /usr/local/lib/qiao
cd /usr/local/lib/qiao && uv sync --frozen        # 绝不要用 sudo
sudo chown -R root:root /usr/local/lib/qiao
sudo systemctl restart qiao
```

**服务在跑，但 `qiao check` 抱怨 `base_url`** —— 它必须是公网的 `https://` URL，
不是监听地址。

**公网 URL 返回 502** —— 隧道断了，或者从来没通过。在 homelab 机器上跑
`sudo journalctl -u frpc -n 30 --no-pager`；token 不匹配会明说。在公网主机上，
`ss -tlnp | grep 8080` 能看出 frps 到底有没有把那个端口打开过。

**证书始终签不下来** —— 80 端口必须开放（HTTP-01），而且那个域名必须已经能从你的
网络之外解析到公网主机。`sudo journalctl -u caddy -n 50 --no-pager`。

**DNS 修好之后证书仍然签不下来** —— 如果 Caddy 在域名解析正确之前就尝试过并失败
了，它可能会停在那条失败的路径上而不是干净地重试：挑战打到了这个名字原先指向的
地方、拿到 404，于是 Caddy 退到第二个签发机构并进入退避。修好 DNS 未必能让它自己
恢复。

```bash
sudo systemctl restart caddy
```

这就是第 1 步的实际意义：**在把域名写进 Caddyfile 之前，先确认 DNS 解析正确。**
反过来做要付出一次重启的代价，而如果那个域名已经在线上，还要搭上几分钟停机。

**所有请求都返回 401** —— 对于不带令牌的 `/mcp` 而言这是正确的。请用第 6 步里那些
发现端点来确认服务是健康的。

**放到前台跑以便看到更多：**

```bash
sudo -u qiao -H sh -c 'cd /var/lib/qiao && qiao run -c /etc/qiao/qiao.toml'
```

`-H` 让这条命令拿到服务用户的家目录，和 systemd 的做法一致。

---

# 两件值得知道的事

**`X-Forwarded-*` 在来自回环时是被信任的。** 当对端是 `127.0.0.1` 时 `qiao` 相信
那些头，而 frp 的客户端看起来恰恰就是这样。这个前提是：反向代理是唯一的入口 ——
所以被隧道出来的那个端口必须离开公网。这正是 `proxyBindAddr` 和防火墙表的用途。

**活动日志记录操作名、结果和耗时** —— 从不记录参数或结果内容。用
`build_bridge(..., log_activity=False)` 关掉它。**不要**为了看到更多而去开
`FASTMCP_LOG_LEVEL=DEBUG`：它会把工具的参数写进 journal。
