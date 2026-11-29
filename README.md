# 🌊 聆听 v2

![聆听](logo.png)

AstrBot **4.29.4+ / Python 3.12+** 的群聊唤醒与接续插件。沿用“聆听”的名称和图标，运行逻辑独立重写，无额外第三方依赖。

## 行为

1. **唤醒词强制请求，可单独开关。** 群消息包含配置的昵称、别名时直接提交请求，不受本插件的监听窗口、自动接续上限、判断节奏、判断队列和在途自动请求限制。
2. **机器人回复后开窗。** 用户 @、框架唤醒词、其他插件通过当前事件回复，都能开启监听窗口。按机器人实例与群 ID 隔离，同群成员共用窗口。
3. **窗口内指向词直接请求。** 昵称与“你、我、他”等配置词命中后直接接续，不先问判断模型。
4. **其余消息按阶梯频率问小模型。** 同时支持 System One / Jev 判断提供商与普通聊天 LLM；没有接续额度、已有自动请求、窗口已结束时，不浪费判断调用。
5. **接续成功后续满监听时长。** 续期不重置整条对话链的起点，所以检测频率会随整条链持续时间逐级降低。
6. **可选窗口内禁用其他唤醒。** 开启后，窗口内仅本插件批准的请求可通过标准 LLM 请求链路；窗口结束后自动恢复。

这里的“强制”指绕过本插件的自动接续限制，仍然遵守 AstrBot 的权限、白名单、内容安全、限流、会话 AI 开关及模型配置。插件不会绕过宿主的安全与访问控制。

## 轮次上限怎样计算

`max_rounds` **包含第一次回复**。例如配置为 3：

```text
用户叫昵称 / @ / 其他插件唤醒
    → 机器人回复：第 1 轮，开启窗口
群内指向词或小模型批准
    → 机器人回复：第 2 轮，窗口续满
再次指向词或小模型批准
    → 机器人回复：第 3 轮，窗口关闭
后续闲聊
    → 不再因本插件的指向词或模型判断自动接续
再次叫昵称（强制唤醒已开启）
    → 新的第 1 轮
```

- `max_rounds=1`：保留明确唤醒，关闭本插件的自动接续。
- 监听窗口自然超时后结束接续，旧轮次不会阻止新的昵称唤醒。
- 窗口内其他插件触发的非明确唤醒回复，也计入当前链的轮次；用户新的明确唤醒可开始新链。
- 禁用其他唤醒开关关闭时，其他插件仍然负责自己的行为；本插件的上限不等于整个机器人全局禁言。

## 安装

插件唯一标识保留为 `astrbot_plugin_listening`。**同一个 AstrBot 实例只部署一份这个标识的插件。** v1 可以保留在本地作参考，部署 v2 时先停用或移走运行目录中的 v1。

使用发行 ZIP 在 AstrBot 插件管理页上传安装，或将代码放入：

```text
AstrBot/data/plugins/astrbot_plugin_listening/
    main.py
    config.py
    state.py
    judge.py
    metadata.yaml
    _conf_schema.json
    logo.png
```

启动 AstrBot 或重载插件。仓库发布后，可通过仓库地址安装；本地测试包不依赖仓库存在。

## 最少要配置什么

```json
{
  "enabled": true,
  "force_wake_enabled": true,
  "wake_words": ["小鲸鱼", "鲸鱼娘"],
  "pointer_words": ["你", "我", "他", "她", "它", "机器人"],
  "listen_window_seconds": 180,
  "max_rounds": 3,
  "block_other_wakes": false,
  "judge_enabled": true,
  "judge_backend": "auto",
  "judge_provider_id": "你在AstrBot里配置的判断模型ID"
}
```

修改配置后重载插件。`wake_words` 留空时没有额外的昵称强制唤醒，但其他正常唤醒后的监听仍然工作。`judge_provider_id` 留空则不调用判断模型，指向词接续保留。

中文单字指向词很灵敏，例如群成员之间说“我明天再去”也可能命中。可以按实际群聊习惯删减，不需要这些词时可只保留昵称。

## Jev 与普通 LLM

### System One / Jev

1. 在 AstrBot 的“模型提供商 → 判断”配置 System One。
2. API 地址、密钥、模型名在 AstrBot 管理，不需要复制到本插件。
3. 将该提供商的 **ID** 填入 `judge_provider_id`。
4. `judge_backend` 使用 `auto` 或 `jev`。

插件调用 `context.decision.ask()`，读取 `DecisionBooleanAnswer.probability` 与阈值比较。Jev 的 HTTP `noul` 格式由 AstrBot 官方适配器处理，不把它当成 OpenAI 聊天接口使用。

### 普通聊天模型

1. 在 AstrBot 配置一个较快的聊天模型。
2. 将该聊天提供商 ID 填入 `judge_provider_id`。
3. `judge_backend` 使用 `auto` 或 `llm`。

插件通过 `context.llm_generate()` 请求明确的 `reply` 布尔值与 `confidence` 数值。非法格式、缺少置信度、超时或提供商错误都按不接续处理。判断请求不会写入正式聊天历史，也不会自行执行工具调用。

普通聊天模型负责最终回答；Jev 只负责是否接续的判断，两者可以同时使用。

## 阶梯检测

默认配置：

| 整条接续链持续时间 | 至少累计消息数 | 距上次检测至少间隔 |
| --- | ---: | ---: |
| 0～30 秒 | 1 | 0 秒 |
| 30～90 秒 | 3 | 10 秒 |
| 90 秒以后 | 5 | 30 秒 |

消息条数与时间条件使用 **AND**。只有未被指向词直接命中的消息进入这一计步逻辑。可在 WebUI 的 `judge_schedule` 中添加、删除和调整阶段：

```json
[
  {"after_seconds": 0, "every_messages": 1, "every_seconds": 0},
  {"after_seconds": 30, "every_messages": 3, "every_seconds": 10},
  {"after_seconds": 90, "every_messages": 5, "every_seconds": 30}
]
```

`0` 表示该条件不限。时间从整条链的首次成功回复开始计时；在第 70 秒发生接续，检测仍处于第二阶段，监听到期时间则重新延长。

## 禁用其他唤醒的范围

`block_other_wakes=true` 时，在有效窗口中：

- 昵称强制唤醒仍然生效；指向词和小模型批准的请求仍然生效。
- 单纯 @、默认主动回复，以及经过 AstrBot 标准请求钩子的其他插件 LLM 请求会被拦下。
- 窗口结束、超时或达到轮次上限后停止拦截。
- 管理命令的普通文本结果仍然可以发送，插件不会删除其他插件的 Handler 或改动它们的冷却状态。

插件无法控制绕过 AstrBot 请求钩子、自己调用外部 API 并独立发送消息的第三方代码；没有当前消息事件的 `context.send_message()` 定时广播也不在本插件的事件观察范围。需要覆盖这类插件时，应在其自身配置中关闭独立主动回复，或让它走 AstrBot 标准请求链路。

## 资源和生命周期

- 判断并发上限跨群共享，等待并发名额也计入总超时；没有额外的人格压缩请求。
- 群状态硬 LRU 上限默认 256；单条上下文最多 500 字，历史正文合计最多 6000 字。
- 昵称和指向词只做一次归一化，使用轻量字符串匹配。
- 自动请求使用独立令牌；旧请求不能释放新请求的占用。
- 重置、淘汰、卸载后，旧判断和旧回复不能重新续期开窗。
- 卸载时取消并等待本插件创建的判断任务，不取消宿主或其他插件拥有的任务。
- 监听与轮次属于短期运行状态，重启或重载后清空；配置仍由 AstrBot 保存。

为观察所有来源的事件回复，插件只在当前事件上包装 `send` / `send_streaming`：先执行原方法，成功后才记账，失败照常抛出。流式和分段发送按一次逻辑回复记账；生成了文本但尚未成功发送，不会开窗。不会修改全局 SDK，也不依赖“发送后钩子一定代表发送成功”的假设。

## 管理命令

仅 AstrBot 管理员可使用：

| 命令 | 功能 |
| --- | --- |
| `/listen` 或 `/聆听` | 查看轮次、窗口、当前阶梯及判断计数 |
| `/listen_reset` 或 `/聆听重置` | 关闭当前群窗口，并使旧在途结果失效 |

这些管理命令的回复不会自行开启监听窗口。

## 开发验证

测试使用真实 AstrBot SDK；在安装了 AstrBot 4.29.4 的 Python 3.12 环境中运行：

```powershell
python -B -m unittest discover -s tests -v
python -B tests/verify_host.py
python -m ruff check .
python -m ruff format --check .
```

`verify_host.py` 使用独立临时数据目录加载插件，运行真实消息管道、真实会话存储与真实 Jev 适配器。最终聊天回答及 Jev HTTP 响应由测试提供，不调用付费模型，不读取原实例配置。

测试结果与覆盖范围见 [VALIDATION.md](VALIDATION.md)。真实 QQ/Telegram 协议端及在线模型的部署验收仍需使用你的实际配置进行。

## 原文与版本依据

- [AstrBot 插件开发指南](https://docs.astrbot.app/dev/star/plugin-new.html)
- [官方 AI 与结构化判断接口](https://docs.astrbot.app/dev/star/guides/ai.html)
- [4.29.4 DecisionService](https://github.com/AstrBotDevs/AstrBot/blob/v4.29.4/astrbot/core/provider/decision.py)
- [4.29.4 System One / Jev 适配器](https://github.com/AstrBotDevs/AstrBot/blob/v4.29.4/astrbot/core/provider/sources/system_one_decision_source.py)
- [4.29.4 消息管道](https://github.com/AstrBotDevs/AstrBot/tree/v4.29.4/astrbot/core/pipeline)

MIT License。名称和图标沿用原“聆听”插件，版权见 [LICENSE](LICENSE)。
