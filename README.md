# ha-bot

用个人微信（微信 ClawBot / iLink 协议）单聊控制 Home Assistant 的智能家居机器人。

个人微信消息通过腾讯官方 **微信 ClawBot（openclaw-weixin）iLink 长轮询协议** 进入运行在 ECS 上的 `bot.py`，机器人调用 OpenAI 兼容的大模型做 tool calling，再通过 Home Assistant 的 **MCP Server（SSE）** 查询和控制设备。不需要 OpenClaw、Node、公网回调、备案域名或额外开放端口。

```text
个人微信单聊 -> 微信 ClawBot（iLink 长轮询） -> ECS 上的 bot.py
                                               ├─ 输入状态 + 最终文本回复
                                               ├─ LLM tool calling（SSE 流式）
                                               └─ MCP SSE /mcp_server/sse -> Home Assistant
```

## 特性

- 纯 Python 实现腾讯官方微信 ClawBot iLink 协议，不依赖 OpenClaw、Node 或额外服务
- 每个绑定账号只接受扫码绑定的本人（owner）私聊；群聊和陌生人消息直接忽略
- 一个个人微信只能绑定一个 ClawBot；家人各自用自己的微信扫码绑定独立账号，不共用
- 多账号状态与长轮询游标持久化，重启后继续收消息；服务每 10 秒扫描状态目录，新账号自动拉起
- 输入状态通过 `getconfig` + `sendtyping` 维持，处理完发送最终文本（iLink 无原生流式）
- 通过 HA MCP 工具控制设备，不在代码里硬编码实体清单
- 只放行 23 个查询/控制类 MCP 工具，配置、重启、自动化编辑、日志等管理工具在客户端强制拦截
- `homeassistant__call_action` 只允许家电控制域和服务，并拒绝模板参数
- 每个会话只保留最近 10 条消息（5 轮）纯文本上下文，支持连续对话且不会无限膨胀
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
  weixin.py               个人微信 iLink 客户端、扫码绑定、多账号轮询和回复
  main.py                 初始化日志、组装依赖并运行个人微信通道
```

## 回复与访问控制

- 只处理个人微信单聊；带 `group_id` 的群消息和非用户消息直接忽略。
- 每个账号只接受扫码绑定的本人 `ilink_user_id` 私聊；其他发送者静默忽略，无本地白名单开关。
- 一个个人微信只能绑定一个 ClawBot。家人各自在手机微信 `我 → 设置 → 插件 → 微信ClawBot` 里扫码绑定自己的账号，互不影响。
- 处理中通过 `getconfig` + `sendtyping` 显示输入状态（约每 5 秒续期），完成后发送最终文本，失败重试一次，单条最多 3500 字。
- 动作白名单包含 `lock/unlock`、警报器、窗帘、空调、场景和脚本等；绑定本人即拥有完整控家权限，不要把绑定二维码或凭据发给别人。

## 使用前准备

1. 在 Home Assistant 中启用 **Model Context Protocol Server** 集成，确认 `http://<HA 地址>:8123/mcp_server/sse` 可达。
2. 在 HA 中创建长期访问令牌。
3. 准备一个支持流式输出和 tool calling 的 OpenAI 兼容 Chat Completions 接口。
4. 准备一个已开通微信 ClawBot 入口的个人微信；部署后执行 `python bot.py --weixin-login` 扫码绑定。

当前代码依赖 Python 3.10 及以上版本。

## 上下文与 token 控制

- 每个会话只保留最近 10 条用户消息和回复（5 轮），每条截断到 300 字；MCP 工具结果不写入历史
- 每条消息最多 8 轮带工具的 LLM 工具循环、8 次工具调用，单次工具结果最多 8,000 字符；轮次用尽但执行过工具会再补一次不带工具的总结调用，兜底文案不写进历史
- 每条消息重新建立 MCP 会话，不会长期缓存实体列表或工具返回内容
- 流式输出只展示最终回答的 `content` 增量，不保存也不展示模型的 reasoning
- `journalctl` 日志中的 `usage={'prompt': ..., 'completion': ...}` 可以直接看每次 LLM 请求的 token 用量

## 配置

复制 `.env.example` 为 `.env` 并填写：

| 变量 | 说明 |
| --- | --- |
| `HA_URL` | 机器人访问 HA 的地址，例如 `http://127.0.0.1:8123` |
| `HA_TOKEN` | HA 长期访问令牌 |
| `LLM_BASE_URL` | OpenAI 兼容接口的基础地址，需包含版本路径 |
| `LLM_API_KEY` | 大模型 API Key |
| `LLM_MODEL` | 模型名，例如 `glm-5.3-flash` |
| `WEIXIN_STATE_DIR` | 可选，个人微信账号状态目录，默认 `state/weixin` |

`.env` 已加入 `.gitignore`，不要提交到 Git。ECS 上的 `.env` 建议设置为 `chmod 600`。个人微信账号凭据保存在 `WEIXIN_STATE_DIR` 下（默认 `state/weixin/`，目录权限 700、账号文件权限 600），同样已被 `.gitignore` 忽略，严禁提交。

## 本地运行

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
python bot.py --weixin-login
python bot.py --check
python bot.py
```

`--check` 会打开 MCP 连接、列出可用工具、读取一次空调状态，并执行一次只读的 LLM 工具调用，不会控制设备。

`--weixin-login` 只做个人微信扫码绑定，直接读取 `WEIXIN_STATE_DIR`（或默认 `state/weixin`），不要求完整 HA / LLM 配置；成功后保存账号并退出。

## 部署到 ECS

ECS 上只需要 `bot.py`、`ha_bot/` 目录、`.env`、`requirements.txt`、虚拟环境 `venv/` 和状态目录 `state/weixin/`：

```bash
sudo mkdir -p /opt/ha-bot
sudo cp -r bot.py ha_bot requirements.txt .env /opt/ha-bot/
cd /opt/ha-bot
sudo python3 -m venv venv
sudo ./venv/bin/pip install -r requirements.txt
sudo chmod 600 .env
sudo mkdir -p /opt/ha-bot/state/weixin
sudo chmod 700 /opt/ha-bot/state/weixin
sudo cp deploy/ha-bot.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now ha-bot
```

绑定个人微信（服务已经运行也可以直接执行，10 秒内自动生效）：

```bash
cd /opt/ha-bot
sudo ./venv/bin/python bot.py --weixin-login
```

查看状态和日志：

```bash
sudo systemctl status ha-bot
sudo journalctl -u ha-bot -f
```

更新代码时，在本地维护并提交仓库，把新的 `bot.py`、`ha_bot/` 和 `requirements.txt` 同步到 ECS 的 `/opt/ha-bot/`，必要时重装依赖，然后执行 `sudo systemctl restart ha-bot`。部署目录为 `/opt/ha-bot/`，`.env`、`venv/` 和 `state/weixin/` 留在原地即可；同步代码时不要删除或覆盖 `state/`。

## 使用示例

在手机微信的微信 ClawBot 对话里，直接单聊发送自然语言：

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

`我是谁` / `/id` 只用于查看当前通道身份，不参与权限校验；个人微信会显示“仅绑定者本人可用”。

## 安全说明

- 不要把 `.env`、HA 令牌、大模型 API Key 或个人微信账号状态文件提交到仓库或发到公开场合。
- 个人微信按扫码绑定者做 owner 校验：只有绑定该 ClawBot 的本人私聊能控家，群消息和其他发送者会被忽略；不要把账号状态文件或扫码内容发给别人。
- 机器人只把控家白名单工具交给大模型，`homeassistant__call_action` 也会二次校验域、服务和参数。
- `homeassistant__call_action` 的目标 `entity_id` 会先在 HA 校验存在性，模型自拼的假 id 直接拒绝，不会假装成功。
- 如果凭据曾经外泄，请重置 HA 长期访问令牌、更新大模型 API Key，并删除状态目录里的旧账号文件后重新扫码绑定。
