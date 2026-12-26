# ha-bot

用个人微信（微信 ClawBot / iLink 协议）单聊控制 Home Assistant 的智能家居机器人。

个人微信消息通过腾讯官方 **微信 ClawBot（openclaw-weixin）iLink 长轮询协议** 进入运行在 ECS 上的 `bot.py`，机器人调用 OpenAI 兼容的大模型做 tool calling，再通过 Home Assistant 的 REST API 查询和控制设备。不需要 OpenClaw、Node、公网回调、备案域名或额外开放端口。

```text
个人微信单聊 -> 微信 ClawBot（iLink 长轮询） -> ECS 上的 bot.py
                                               ├─ 输入状态 + 最终文本回复
                                               ├─ LLM tool calling（SSE 流式）
                                               └─ 6 个薄工具 -> HA REST API -> Home Assistant
```

## 特性

- 纯 Python 实现腾讯官方微信 ClawBot iLink 协议，不依赖 OpenClaw、Node 或额外服务
- 每个绑定账号只接受扫码绑定的本人（owner）私聊；群聊和陌生人消息直接忽略
- 一个个人微信只能绑定一个 ClawBot；家人各自用自己的微信扫码绑定独立账号，不共用
- 多账号状态与长轮询游标持久化，重启后继续收消息；服务每 10 秒扫描状态目录，新账号自动拉起
- 输入状态通过 `getconfig` + `sendtyping` 维持，处理完发送最终文本（iLink 无原生流式）
- 通过 HA REST API 实时拉设备字典，不硬编码实体清单；模型只看到 6 个薄工具
- 设备字典带真实 entity_id、区域、状态和合法模式/档位/摇头/温度范围；默认过滤灯带分段和指示灯噪声
- 空调/循环扇切模式时自动保留或还原档位和摇头；动作后回读 HA 状态，不改成功就诚实报 `WARN`
- 一条消息多个设备/动作合并执行（同设备重复出现后说覆盖先说），局部失败不影响其他动作、不自动重试并如实报原因；有歧义一次问清
- “打开空调 X 度”这类混合指令同轮完成开机+设温；`set_climate` 对关着的设备只改参数会明说“还没开机，要再调 turn_on_off”，不会让模型误以为已经开了
- 支持口语设备名直接调用（客厅空调、卧室空调、循环扇、客厅窗帘等），模式/档位/摇头支持中文别名
- 门锁默认只读：只有用户明确说锁门/开锁/解锁等操作词才放行控制
- 慢请求会先发一句随机“稍等/我看下”短提示（普通 3s、复杂 0.8s），不固定同一句；最终回复前不会补发
- 配置、重启、自动化编辑、日志、shell 等管理能力不开放；`control_device` 只允许白名单家电服务并拒绝模板参数
- 每个会话最近 10 条消息持久化到 `state/memory.json`（5 轮），超出后滚动摘要；对话上下文按会话隔离，设备别名和空调偏好全局共享
- 防绕圈：相同工具+参数只执行一次，同一工具连续报错 2 次后本轮禁用
- 口语化、非客服腔的简短回复
- 内置 `--check` 自检：检查 HA REST、设备字典、只读查询和 LLM 流式 tool calling

## 模块结构

```text
bot.py                    薄入口，兼容 systemd 和 python bot.py --check
ha_bot/
  config.py               读取 .env 和配置校验
  policy.py               控家服务白名单、action 安全校验和提示词
  ha_rest.py              HA REST states/区域映射/服务调用
  tools.py                6 个模型工具、口语名匹配、别名、回读与空调保护
  memory.py               持久化会话、摘要、设备别名和偏好
  llm.py                  OpenAI 兼容接口，流式解析回答与 tool_calls 增量
  agent.py                会话上下文、工具循环防绕圈、工具状态文案和 --check 自检
  weixin.py               个人微信 iLink 客户端、扫码绑定、多账号轮询和回复
  main.py                 初始化日志、组装依赖并运行个人微信通道
```

## 回复与访问控制

- 只处理个人微信单聊；带 `group_id` 的群消息和非用户消息直接忽略。
- 每个账号只接受扫码绑定的本人 `ilink_user_id` 私聊；其他发送者静默忽略，无本地白名单开关。
- 一个个人微信只能绑定一个 ClawBot。家人各自在手机微信 `我 → 设置 → 插件 → 微信ClawBot` 里扫码绑定自己的账号，互不影响。
- 处理中通过 `getconfig` + `sendtyping` 显示输入状态（约每 5 秒续期），完成后发送最终文本，失败重试一次，单条最多 3500 字。
- 动作白名单包含 `lock/unlock`、警报器、窗帘、空调、场景和脚本等；`lock/unlock` 只有用户明确说锁门/开锁等操作词才放行，平时门锁只能查询。绑定本人即拥有完整控家权限，不要把绑定二维码或凭据发给别人。

## 使用前准备

1. 确认 Home Assistant 的 REST API 可从机器人访问（`HA_URL` 指向 HA 地址，通常为 `http://127.0.0.1:8123`），不需要启用 MCP Server 集成。
2. 在 HA 中创建长期访问令牌。
3. 准备一个支持流式输出和 tool calling 的 OpenAI 兼容 Chat Completions 接口。
4. 准备一个已开通微信 ClawBot 入口的个人微信；部署后执行 `python bot.py --weixin-login` 扫码绑定。

当前代码依赖 Python 3.10 及以上版本。

## 上下文与 token 控制

- 每个会话只保留最近 10 条用户消息和回复（5 轮），每条截断到 300 字；工具结果不写入历史
- 超出后滚动压成最多 600 字摘要附加到 system prompt；会话历史和摘要持久化到 `state/memory.json`
- 持久记忆还包含设备口语别名和最近一次成功的空调偏好（模式/档位/摇头/温度），这些全局共享；对话历史和摘要按微信会话隔离，不共享“它/那个”的上下文
- 一条消息里的多设备/多动作会合并执行，同设备重复出现后说覆盖先说；局部失败继续执行其余动作、不自动重试；有歧义一次问清，用户答复后直接执行
- 每条消息最多 8 轮带工具的 LLM 工具循环、8 次工具调用，单次工具结果最多 8,000 字符；轮次用尽但执行过工具会再补一次不带工具的总结调用，兜底文案不写进历史
- 同一工具+相同参数只执行一次；同一工具连续报错 2 次后本轮禁用，防止模型原地绕圈
- 每条消息重新拉取 HA 实时快照，不长期缓存设备状态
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

`--check` 会连接 HA REST、列出设备字典、读取气候设备状态，并执行一次只读的 LLM 工具调用；控制类工具在只读模式被拦截，不会控制设备。

`--weixin-login` 只做个人微信扫码绑定，直接读取 `WEIXIN_STATE_DIR`（或默认 `state/weixin`），不要求完整 HA / LLM 配置；成功后保存账号并退出。

## 部署到 ECS

ECS 上只需要 `bot.py`、`ha_bot/` 目录、`.env`、`requirements.txt`、虚拟环境 `venv/` 和状态目录 `state/`（含 `state/weixin/` 与自动生成的 `state/memory.json`）：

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

更新代码时，在本地维护并提交仓库，把新的 `bot.py`、`ha_bot/` 和 `requirements.txt` 同步到 ECS 的 `/opt/ha-bot/`，必要时重装依赖，然后执行 `sudo systemctl restart ha-bot`。部署目录为 `/opt/ha-bot/`，`.env`、`venv/` 和 `state/` 留在原地即可；同步代码时不要删除或覆盖 `state/`。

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
客厅空调26度制热，开一下循环扇暖风低档上下左右摇头，客厅空调档位低档，然后开启左右摆风
门锁现在锁着吗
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
- 机器人只把 6 个控家薄工具交给大模型；配置、重启、自动化编辑、文件、shell 等管理能力不开放。
- `control_device` 会二次校验域、服务和参数，拒绝模板参数；`climate` 只能走带回读和档位/摇头保护的 `set_climate`。
- 门锁操作需要用户本轮消息明确包含锁门/开锁/解锁等操作词，模型自行推断的锁门请求会被拒绝。
- 所有 `entity_id` 都来自 HA 实时快照，模型自拼的假 id 直接拒绝；动作后回读不达标会返回 `WARN`，不会假装成功。
- 如果凭据曾经外泄，请重置 HA 长期访问令牌、更新大模型 API Key，并删除状态目录里的旧账号文件后重新扫码绑定。
