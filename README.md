# ha-bot

用钉钉单聊控制 Home Assistant 的智能家居机器人。

钉钉消息通过 **Stream 长连接** 进入运行在 ECS 上的 `bot.py`，机器人调用 OpenAI 兼容的大模型做 tool calling，再通过 Home Assistant 的 **MCP Server（SSE）** 查询和控制设备。不需要公网回调、不需要备案域名，也不需要额外开放端口。

```text
钉钉单聊 -> 钉钉 Stream 长连接 -> ECS 上的 bot.py
                                    ├─ 钉钉 AI Markdown 卡片（状态 + 流式回复）
                                    ├─ LLM tool calling（SSE 流式）
                                    └─ MCP SSE /mcp_server/sse -> Home Assistant
```

## 特性

- 钉钉 Stream 长连接收消息，不需要公网回调地址
- 钉钉 AI Markdown 卡片：先显示处理中，再更新“正在查状态 / 正在调空调温度”等工具步骤，最终回答流式输出
- 卡片创建失败时自动降级为普通文本回复，也可以设置 `AI_CARD_ENABLED=false` 整体关闭卡片
- 通过 HA MCP 工具控制设备，不在代码里硬编码实体清单
- 只放行 23 个查询/控制类 MCP 工具，配置、重启、自动化编辑、日志等管理工具在客户端强制拦截
- `homeassistant__call_action` 只允许家电控制域和服务，并拒绝模板参数
- 支持 `ALLOWED_STAFF_IDS` 钉钉账号白名单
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
  cards.py                钉钉 AI Markdown 卡片适配、节流流式更新和失败降级标记
  agent.py                会话上下文、工具循环、工具状态文案和 --check 自检逻辑
  dingtalk.py             钉钉消息接入、白名单、去重、会话锁、本地命令和回复兜底
  main.py                 初始化日志、组装依赖和启动 Stream 客户端
```

## 使用前准备

1. 在 Home Assistant 中启用 **Model Context Protocol Server** 集成，确认 `http://<HA 地址>:8123/mcp_server/sse` 可达。
2. 在 HA 中创建长期访问令牌。
3. 在[钉钉开发者后台](https://open.dingtalk.com)创建企业内部应用，添加机器人能力，消息接收模式选择 **Stream 模式**，发布版本并把可用范围包含自己。
4. 在钉钉开发者后台确认应用已开通 AI 交互卡片 / AI Markdown 卡片相关权限；未开通时机器人仍会退回普通文本回复。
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
| `DINGTALK_CLIENT_ID` | 钉钉应用 Client ID |
| `DINGTALK_CLIENT_SECRET` | 钉钉应用 Client Secret |
| `HA_URL` | 机器人访问 HA 的地址，例如 `http://127.0.0.1:8123` |
| `HA_TOKEN` | HA 长期访问令牌 |
| `LLM_BASE_URL` | OpenAI 兼容接口的基础地址，需包含版本路径 |
| `LLM_API_KEY` | 大模型 API Key |
| `LLM_MODEL` | 模型名，例如 `deepseek-v4.1-flash` |
| `ALLOWED_STAFF_IDS` | 允许使用的钉钉 staffId，多个用英文逗号分隔；留空表示暂不限制 |
| `AI_CARD_ENABLED` | 是否启用钉钉 AI Markdown 卡片流式回复，默认 `true`；填 `false` 退回普通文本 |

第一次使用时，可以先发 `我是谁` 给机器人获取自己的 staffId，再写入 `ALLOWED_STAFF_IDS` 并重启服务。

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
sudo cp deploy/dingtalk-ha-bot.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now dingtalk-ha-bot
```

查看状态和日志：

```bash
sudo systemctl status dingtalk-ha-bot
sudo journalctl -u dingtalk-ha-bot -f
```

更新代码时，在本地维护并提交仓库，把新的 `bot.py` 和 `ha_bot/` 同步到 ECS 的 `/opt/dingtalk-ha-bot/` 后执行 `sudo systemctl restart dingtalk-ha-bot`。`deploy/dingtalk-ha-bot.service` 的入口仍然是 `bot.py`，不需要改 systemd。

## 使用示例

在钉钉里找到应用机器人，直接单聊发送自然语言：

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

## 安全说明

- 不要把 `.env`、Client Secret、HA 令牌或大模型 API Key 提交到仓库或发到公开场合。
- 尽快把 `ALLOWED_STAFF_IDS` 锁定为自己的钉钉 staffId；留空时，应用可用范围内的成员都能使用机器人。
- 机器人只把控家白名单工具交给大模型，`homeassistant__call_action` 也会二次校验域、服务和参数；但开放远程控家前仍应确认钉钉应用可用范围只有自己。
- 如果凭据曾经外泄，请分别重置钉钉 Client Secret、吊销 HA 旧令牌并重建、更新大模型 API Key。
