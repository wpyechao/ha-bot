# ha-bot

用企业微信智能机器人单聊控制 Home Assistant 的智能家居机器人。

企业微信消息通过 **智能机器人 API 模式的长连接** 进入运行在 ECS 上的 `bot.py`，机器人调用 OpenAI 兼容的大模型做 tool calling，再通过 Home Assistant 的 **MCP Server（SSE）** 查询和控制设备。不需要公网回调、备案域名，也不需要额外开放端口。

```text
企业微信单聊 -> 企业微信智能机器人长连接 -> ECS 上的 bot.py
                                           ├─ 原生流式回复（状态 + 正文）
                                           ├─ LLM tool calling（SSE 流式）
                                           └─ MCP SSE /mcp_server/sse -> Home Assistant
```

## 特性

- 企业微信智能机器人 API 模式长连接收消息，不需要公网回调地址、域名或入站端口
- 原生流式回复：先显示“正在处理…”，再更新“正在查状态 / 正在调空调温度”等工具步骤，最终回答流式输出
- 流式回复失败时自动改用主动推送 Markdown 兜底
- 只开放单聊；群消息直接忽略，当前不支持群聊 @
- 通过 HA MCP 工具控制设备，不在代码里硬编码实体清单
- 只放行 23 个查询/控制类 MCP 工具，配置、重启、自动化编辑、日志等管理工具在客户端强制拦截
- `homeassistant__call_action` 只允许家电控制域和服务，并拒绝模板参数
- 访问权限由企业微信智能机器人的可见范围控制；可见范围内成员均可私聊使用，不维护本地 `userid` 白名单
- 每个会话只保留最近 3 轮纯文本上下文，支持连续对话且不会无限膨胀
- 口语化、非客服腔的简短回复
- 内置 `--check` 自检：检查 MCP 工具、只读查询和 LLM 流式 tool calling

## 模块结构

```text
bot.py                    薄入口，兼容 systemd 和 python bot.py --check
ha_bot/
  config.py               读取 .env 和配置校验
  policy.py               MCP 工具白名单、action 安全校验、提示词和工具描述
  mcp_client.py           Home Assistant MCP SSE 会话、工具列表和调用结果转换
  llm.py                  OpenAI 兼容接口，流式解析回答与 tool_calls 增量
  agent.py                会话上下文、工具循环、工具状态文案和 --check 自检逻辑
  wecom.py                企业微信长连接、去重、单聊锁、流式 UI 和发送兜底
  main.py                 初始化日志、组装依赖和启动企业微信客户端
```

## 回复与访问控制

- 当前只开放企业微信单聊；`chattype` 不是 `single` 的消息会被忽略。
- 流式正文约每 0.25 秒更新一次，最终用 `finish=True` 收尾；流式发送失败时通过 `send_message` 主动发送 Markdown。
- 没有本地用户白名单；**只要成员在企业微信后台能看到这个机器人，就能私聊查询和控制 HA**。
- 可见范围里的成员拥有完整控家权限，动作白名单包含 `lock/unlock`、警报器、窗帘、空调、场景和脚本等；拉人进范围前先确认清楚。

## 使用前准备

1. 在 Home Assistant 中启用 **Model Context Protocol Server** 集成，确认 `http://<HA 地址>:8123/mcp_server/sse` 可达。
2. 在 HA 中创建长期访问令牌。
3. 在企业微信管理后台创建 **智能机器人**：`智能专区/智能机器人 → 手动创建 → API 模式 → 使用长连接`；创建人使用超级管理员，机器人可见范围决定谁能使用。
4. 从机器人配置页获取 `Bot ID` 和 `Secret`，填进 `.env`。长连接不需要域名、ICP 备案或公网回调。
5. 准备一个支持流式输出和 tool calling 的 OpenAI 兼容 Chat Completions 接口。

当前代码依赖 Python 3.10 及以上版本。

## 上下文与 token 控制

- 每个会话只保留最近 3 轮用户消息和回复，每条截断到 300 字；MCP 工具结果不写入历史
- 每条消息最多 5 轮 LLM 工具循环、6 次工具调用，单次工具结果最多 8,000 字符
- 每条消息重新建立 MCP 会话，不会长期缓存实体列表或工具返回内容
- 流式输出只展示最终回答的 `content` 增量，不保存也不展示模型的 reasoning
- `journalctl` 日志中的 `usage={'prompt': ..., 'completion': ...}` 可以直接看每次 LLM 请求的 token 用量

## 配置

复制 `.env.example` 为 `.env` 并填写：

| 变量 | 说明 |
| --- | --- |
| `WECOM_BOT_ID` | 企业微信智能机器人 Bot ID |
| `WECOM_BOT_SECRET` | 企业微信智能机器人 Secret |
| `HA_URL` | 机器人访问 HA 的地址，例如 `http://127.0.0.1:8123` |
| `HA_TOKEN` | HA 长期访问令牌 |
| `LLM_BASE_URL` | OpenAI 兼容接口的基础地址，需包含版本路径 |
| `LLM_API_KEY` | 大模型 API Key |
| `LLM_MODEL` | 模型名，例如 `deepseek-v4.1-flash` |

`.env` 已加入 `.gitignore`，不要提交到 Git。ECS 上的 `.env` 建议设置为 `chmod 600`。

## 本地运行

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
python bot.py --check
python bot.py
```

`--check` 会打开 MCP 连接、列出可用工具、读取一次空调状态，并执行一次只读的 LLM 工具调用，不会控制设备。

## 部署到 ECS

ECS 上只需要 `bot.py`、`ha_bot/` 目录、`.env`、`requirements.txt` 和虚拟环境 `venv/`：

```bash
sudo mkdir -p /opt/dingtalk-ha-bot
sudo cp -r bot.py ha_bot requirements.txt .env /opt/dingtalk-ha-bot/
cd /opt/dingtalk-ha-bot
sudo python3 -m venv venv
sudo ./venv/bin/pip install -r requirements.txt
sudo chmod 600 .env
sudo cp deploy/ha-bot.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl disable --now dingtalk-ha-bot 2>/dev/null || true
sudo systemctl enable --now ha-bot
```

查看状态和日志：

```bash
sudo systemctl status ha-bot
sudo journalctl -u ha-bot -f
```

更新代码时，在本地维护并提交仓库，把新的 `bot.py` 和 `ha_bot/` 同步到 ECS 的 `/opt/dingtalk-ha-bot/` 后执行 `sudo systemctl restart ha-bot`。部署目录沿用旧的 `/opt/dingtalk-ha-bot/`，不需要迁移 `.env` 和 `venv/`。

## 使用示例

在企业微信工作台找到智能机器人，直接单聊发送自然语言：

```text
我家空调现在开没开
客厅空调开到26度
客厅空调切到制冷模式
关闭主卧空调
客厅灯亮度调到50%
把客厅布帘打开一半
扫地机回充
```

内置命令：

```text
我是谁
帮助
```

`我是谁` / `/id` 现在只用于查看自己的企业微信 `userid`，不再参与权限校验。

## 安全说明

- 不要把 `.env`、Client Secret、HA 令牌或大模型 API Key 提交到仓库或发到公开场合。
- 当前已按要求移除本地白名单：机器人可见范围内的企业成员全部可以控家，且包含门锁、警报器、窗帘、场景和脚本操作；必须把企业微信后台的可见范围当成实际门禁管理。
- 当前只接受企业微信单聊，群聊 @ 会被忽略。
- 机器人只把控家白名单工具交给大模型，`homeassistant__call_action` 也会二次校验域、服务和参数；但开放远程控家前仍应确认智能机器人可见范围只有自己和授权成员。
- 如果凭据曾经外泄，请分别重置企业微信机器人 Secret、吊销 HA 旧令牌并重建、更新大模型 API Key。
