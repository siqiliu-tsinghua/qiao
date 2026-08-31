[English](backend-in-a-container.md) · **简体中文**

# 把 qiao 接到容器化的后端

## 这解决什么问题

一个能在宿主上大范围读取的后端 MCP server，是你可能想放进容器里跑的后端 ——
这样它能够到的，就只是你选择放进容器里的东西，别无其它。要不要这么做、怎么做，
是你的决定：本文**不**帮你构建容器、**不**帮你加固它，也**不**关心后端是什么。

它只讲一件事 —— **qiao 如何连接一个已经在容器里的 stdio MCP server，而不让自己
变成那个容器本要堵上的窟窿。**

最直接的做法正是陷阱。stdio 后端由持有它管道的那个进程驱动，所以显而易见的一步
是让 qiao 来持有：`command = "podman"`，`args = ["run", "-i", …]`。但这样一来，
驱动容器引擎的就成了 qiao 自己的用户 —— 而一个能驱动引擎的用户，实际上就能成为
root。qiao 恰恰是你**最不该**在宿主上信任的组件，所以它绝不能是持有引擎权限的
那一个。

## 原则

**qiao 永不接触容器引擎。** 由 systemd 掌管容器的生命周期，qiao 只连接它产出的
东西。

一个 Unix socket 把两者解耦。stdio 是父子进程之间的通道，所以“systemd 拉起容器”
和“qiao 持有它的 stdio”说的是两个不同的父进程 —— 中间不放点东西，这两件事不可能
同时成立，而那个东西就是 socket。

## 形状

```
客户端 ──HTTPS+OAuth──▶ qiao ──stdio──▶ socat ──▶ /run/qiao-backend.sock
                       (大门用户)                      │
                                              systemd socket 激活
                                                       ▼
                                              podman run -i  (rootless,
                                                       │      第二个用户)
                                                       ▼ stdio
                                              你的 stdio MCP server,
                                              在它的容器里
```

qiao 的后端仍然只是一条普通的 stdio 命令 —— `socat`，它把自己的 stdin/stdout
转接到那个 socket。socket 之后的一切，是一个独立的、由 systemd 管理的服务。qiao
不知道 socket 后面是个容器，也不需要知道：它始终是一根笨管子。

## 为什么是 podman，不是 docker

Rootless podman 没有守护进程。容器作为运行它那个用户的子进程启动，拥有该用户的
权限，不多不少。Docker 的模型是一个系统级守护进程，而能跟那个守护进程说话，实际
上就等于 root —— 而这正是容器要挡在门外的东西。

## 两个用户

两个非特权账户，只在**唯一一点**上相遇：

- 一个**后端用户**，负责跑容器。Rootless podman 需要为它准备 subuid/subgid 范围
  和一个运行时目录。
- 一个**大门用户**，即 qiao 运行时所用的身份。它没有 subuid 范围，根本起不了
  容器。它伸向后端的全部能力，就是**连接**那个 socket 的权限。

socket unit 里的 `SocketUser=` 是两者之间唯一的耦合点。它只授予连接权限，别无
其它 —— 不包括运行、查看或向后端的容器发信号。

## 动手之前

这里假定 qiao 已经装好，并以用户 `qiao` 运行（部署指南讲了这部分）。请在启用下面
任何东西**之前**做完，否则 socket unit 会因为解析不了某个名字而起不来：

- **装上要用的两个工具：** `apt install podman socat`。
- **创建后端用户，并给它家目录：** `useradd --create-home qiao-backend`。它需要
  一个真实的家目录 —— rootless podman 把按用户隔离的镜像库和状态放在那里。
- **给这个用户 subuid/subgid 范围**，如果你的发行版在 `useradd` 时没有自动分配
  —— 检查 `/etc/subuid` 和 `/etc/subgid` 里有没有 `qiao-backend:` 开头的行；
  如何添加见 podman 的 rootless 配置文档。
- **为它开启 linger：** `loginctl enable-linger qiao-backend`。不开的话，一个
  从不登录的账户永远不会有 `/run/user/<uid>`，于是每一次连接都会失败。
- **把镜像放进那个用户的库里：**
  `sudo -u qiao-backend podman pull YOUR-IMAGE:TAG`（或者以该用户的身份构建）。
  rootless 的镜像库是按用户隔离的：你能看到的、或者 docker 能看到的镜像，并不在
  `qiao-backend` 的库里。

## 三个部件

下面的 `YOUR-IMAGE:TAG` 和 `BACKEND_UID` 都是占位符，请换成你自己的。

**1. socket** —— `/etc/systemd/system/qiao-backend.socket`：

```ini
[Unit]
Description=stdio socket for the containerized backend

[Socket]
ListenStream=/run/qiao-backend.sock
SocketUser=qiao
SocketMode=0600
Accept=yes

[Install]
WantedBy=sockets.target
```

`SocketUser=qiao` 让大门用户能**连接**、仅此而已，`SocketMode=0600` 把其他所有人
挡在外面，`Accept=yes` 让每一条连接各起一个后端实例。

> 如果你要给这些 unit 加注释，注释请单独成行 —— systemd 会把值后面的 `#` 当作值
> 的一部分，所以行尾加一句说明会把 `SocketUser` 变成一个解析不了的名字。

**2. 实例** —— `/etc/systemd/system/qiao-backend@.service`（那个 `@` 使它成为
模板，由 `Accept=yes` 按连接拉起）：

```ini
[Unit]
Description=containerized stdio MCP backend (per connection)

[Service]
User=qiao-backend
Environment=XDG_RUNTIME_DIR=/run/user/BACKEND_UID
StandardInput=socket
StandardOutput=socket
StandardError=journal
ExecStart=/usr/bin/podman run --rm -i YOUR-IMAGE:TAG
TimeoutStopSec=5
```

`User=qiao-backend` 让容器以后端用户运行，绝不用大门用户。把 `BACKEND_UID` 换成
该用户的**数字** id —— `id -u qiao-backend`，例如 `/run/user/989`；它指向的那个
运行时目录，正是靠 linger 维持存在的。

`podman run --rm -i` 是这套管路对你的全部要求：`-i` 让容器通过 stdio 说话，`--rm`
让每条连接的容器用完即弃。这条命令还能携带的其它一切 —— 隔离、网络、挂载 ——
都由你决定，属于你的容器运行时自己的文档。qiao 既不规定也不检查这些。

**3. qiao 的配置** —— 后端就是 `socat`：

```toml
[backend]
command = "/usr/bin/socat"
args = ["-", "UNIX-CONNECT:/run/qiao-backend.sock"]
mode = "legacy"          # 或者你的后端实际协商的版本
```

启用 socket（`systemctl enable --now qiao-backend.socket`）然后启动 qiao。一条
长连接对应一个容器；qiao 重启时，旧容器在 `--rm` 下退出，下一条连接会生成一个
新的。

## 每客户端一个容器

按上面的配置，**所有客户端共用那一个容器** —— 手机、浏览器、你添加的每一个
连接器。它们共享后端在调用之间记住的一切，而这往往正是你要的（见
[每个客户端共用同一个后端](deploying.zh-CN.md#每个客户端共用同一个后端)）。
若并非如此，加一行：

```toml
[backend]
command = "/usr/bin/socat"
args = ["-", "UNIX-CONNECT:/run/qiao-backend.sock"]
per_client_process = true
```

**上面那些 unit 一个字都不用改。** qiao 会为每个客户端另开一个 `socat`，而
`Accept=yes` 本来就按连接各起一个实例，每个实例就是它自己的容器。

这里所谓“客户端”，指的是**连接器**，以它注册时拿到的 OAuth client id 标识 ——
而不是协议会话：claude.ai 每次工具调用都新开一个，而 `2026-07-28` 那一代根本没有
会话。

打开它之前：

- **容器会变多。** 每个真正发起调用的连接器一个，各自带着你在 `ExecStart` 里设定
  的上限。按你实际使用的连接器数量来估算宿主容量，而不是按注册过的数量。
- **空闲时会被回收**，默认 15 分钟 —— `per_client_idle_timeout`，单位为秒，设
  `0` 则保留到 qiao 停止为止。有调用正在其上运行时，容器绝不会被拆掉。回收会丢失
  该客户端的状态，与重启后端的效果完全一样。
- **删掉再重新添加一个连接器，它就换了身份**，于是拿到一个新容器、从零开始。

## 验证它确实通了

qiao 在跑只能证明 qiao 起来了，并不能证明 socket 后面的后端会做任何事。请端到端
确认整条链：

- `systemctl status qiao-backend.socket` —— socket 在监听。
- 发起一次真实的客户端调用（或者跑 `qiao check`），同时盯着按连接生成的那些 unit：
  `journalctl -f -u 'qiao-backend@*'`。一条连接应当拉起一个实例，而
  `sudo -u qiao-backend podman ps` 应当能看到它的容器。
- **后端起不来这件事会在这里浮现**，而不是在 qiao 自己的日志里 —— qiao 只看到
  一根被关掉的管道。工具调用失败时，第一个该看的地方是上面那个实例的 journal。

`qiao check` 会在 `sharing:` 一行打印当前是哪种安排。

## 运维备注

- **首次启动更慢。** 现在一条连接要先生成一个容器，后端才开始它自己的启动过程。
  评判一次全新安装的首次握手，请以秒计而不是毫秒计；一条长连接只付一次这个代价。
- **rootless podman 的前置条件落在后端 unit 上，永远不落在 qiao 的 unit 上。**
  subuid/subgid 范围、`loginctl enable-linger`、以及它依赖的 setuid `newuidmap`
  —— 最后这一条意味着**后端**那个 unit 不能设 `NoNewPrivileges=yes`。这些都不
  触及 qiao 自己的 unit，它的加固原样保留。
