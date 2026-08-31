[English](README.md) · **简体中文**

# qiao

一座**单用户、自托管**的桥：把本地 **stdio** MCP server 暴露成公网 HTTPS + OAuth
端点，让 **ChatGPT 和 Claude**（网页端 + 移动端）能连上并使用。

用 stdio 说话的 MCP server 只能在本地用。要让 ChatGPT 或 Claude 的网页/移动端
连接器用上它，它必须是一个公网 HTTPS 端点，并且完整实现那些连接器期待的整套
OAuth 流程。`qiao` 就是这一层 —— 也仅止于此：一个 **100% 透传**的传输 + 认证前门。

- **单用户，多客户端。** 一个 owner；你自己的设备和客户端想连几个连几个。默认
  它们共用同一个后端进程；`per_client_process` 可以让每个客户端各有一个。
- **100% 透传。** 后端开放什么工具，`qiao` 就原样转发什么。它不解析、不过滤、
  不改写 payload。
- **建在 [FastMCP](https://gofastmcp.com) 上。** 不重造 OAuth 和传输的轮子。
- **你暴露的东西归你负责。** `qiao` 只保证**唯有你**能连到你的后端；它不给后端
  做沙箱，也不审查后端的工具。见 `SECURITY.zh-CN.md`。

`qiao` **自建** OAuth 授权服务器，而不是委托给上游身份提供方 —— 这么做买到了
什么、代价是什么，见 `SECURITY.zh-CN.md`。

> **只用 ChatGPT？** OpenAI 自家的
> [Secure MCP Tunnel](https://developers.openai.com/api/docs/guides/secure-mcp-tunnels)
> 不需要你有任何公网端点就能接到本地 stdio server，而且更简单 —— 照他们的文档做。
> `qiao` 针对的是它覆盖不了的场景：一个后端，所有客户端。

## 试一下

```bash
qiao init                 # 生成 qiao.toml
qiao hash-password        # 把输出粘进 [auth].password_hash
qiao check                # 启动前校验配置
qiao run                  # 启动；前面要放一个终结 TLS 的反向代理
qiao backup out.db        # 导出 OAuth 库；服务运行中也能安全执行
```

**导出数据库请用 `qiao backup`，别直接复制库文件** —— 直接复制拿到的会是一个
空库，而且不会报任何错。

配置里的 `base_url` 必须是**客户端实际访问的公网 URL** —— OAuth 发现文档就是拿
它对外宣告的。

完整配方 —— 反向代理、隧道、systemd，以及那条搞反了就会产生莫名其妙 502 的不变式
—— 在 `docs/deploying.zh-CN.md`。

## 添加到连接器

两家都把自定义连接器藏在某个开关后面，而且都没明说。2026-08-10 实测：

- **ChatGPT** —— 先在设置里打开**开发者模式**；不打开就没有任何途径添加自定义
  连接器。
- **Claude** —— 添加和删除连接器都**只能在网页端**。移动端 App 可以使用连接器、
  也能完成登录，但没有添加或删除的入口。
- **两家都是** —— 连接器是账号级的。在网页端添加一次，手机上就会出现，不需要
  配置两遍。
- **ChatGPT 移动端** —— 连上之后，你可能还得手动把连接器挂到当前对话里。挂之前，
  模型能列出工具但不会调用它们 —— 这个现象看起来跟服务端坏了一模一样。

## 如果这些文档读起来吃力

那不是你的问题。把这套东西部署起来会牵扯 DNS、证书、systemd、反向代理和隧道，
要把这些背景从头讲清楚得写一本厚厚的教程 —— 而作者能力有限，写不出来。这里的
文字默认了你可能并不具备的背景知识，这是写作的局限，不是读者的问题。

所以，找个靠谱的 AI 助手来帮忙。把 `docs/deploying.zh-CN.md` 的某一节贴给
Claude、GPT、GLM、Kimi，甚至 Gemini，问它这一步在做什么，或者让它把某条命令改成
适配你机器的版本。它们恰好很擅长这件事，顺便还能替你省下一些复制粘贴的功夫。
