# 聆听·自动连续对话｜开发交接

基线：**1.5.1，AstrBot ≥4.12.0 且 <5，Python 3.12 验证**。仓库 [dhc316/astrbot_plugin_listening](https://github.com/dhc316/astrbot_plugin_listening)。先读 [README 配置与效果](README.md)，再看下方事件流程。测试覆盖与边界见 [VALIDATION.md](VALIDATION.md)。

## 先跑通再改

1. 在仓库根目录执行 `git status -sb`、`git remote -v`、`git log -1 --oneline`。原作者电脑上的开发目录叫“聆听”，同级旧参考目录不要动。部署目录名和插件内部名仍是 `astrbot_plugin_listening`。
2. 有现成的 Python 3.12 + AstrBot 4.29.4 环境就复用。否则在干净检出中执行以下 PowerShell 命令。不要直接从插件根目录运行 `main.py`，它依赖宿主注册与相对导入。
3. 复现问题时先补失败用例，再改实现。可以用 `git worktree add --detach <空目录> HEAD` 做独立工作副本。保留原始提交和测试日志，不要覆盖未提交的用户修改。

```powershell
py -3.12 -m venv .venv
$py = (Resolve-Path .\.venv\Scripts\python.exe).Path
& $py -m pip install "astrbot==4.29.4" "ruff==0.16.10"
& $py -B -m unittest discover -s tests -v
& $py -B tests/verify_host.py
& $py -m ruff check .
& $py -m ruff format --check .
git diff --check
```

每步检查退出码。1.5.1 在 4.29.4 上应有 108 个单元测试通过，集成脚本输出 `VERIFICATION_RESULT=`，结果在 `_validation/host_result-<版本>.json`。它会创建独立的 `_validation/host_*` 目录，使用真实宿主、临时数据库和两个测试插件，模拟模型及平台传输，不需要密钥。不要用 `python -O` 跑，脚本依赖 assert。多版本运行命令见 [验证记录](VALIDATION.md) 和 [CI](.github/workflows/ci.yml)。

## 旧版适配入口

- 优先检查宿主实际接口，不要按版本字符串分叉业务。判断服务是可选依赖，禁止在插件顶层直接导入 DecisionProvider 或 streaming_response_event。旧版没有 Jev 时 auto 走配置的普通模型，指定 jev 时跳过，严禁擅自切换提供商。
- 4.13.2 的 custom_filter 装饰器在求类型并集时会误调用 CustomFilterAnd 构造器。group_filter 只对该 TypeError 使用旧注册入口，不要吞掉其他注册错误。
- CI 对旧版另装 colorlog 等旧宿主依赖。若在导入 astrbot.core 时就失败，先核对目标 wheel 的 Requires-Dist，不要把这些依赖写入插件 requirements.txt。
- 缺少 TextPart.mark_as_temp 时保留静默规则，不附带额外群聊数据。缺少 plugin_id 时用 author/name。保留旧版全局 logger 的可用性。
- 没有 derive 时，宿主把原组件重组为新消息链，按组件身份追踪发送，不能按文本相等判断。没有流式 ContextVar 时，只认当前结果的 async_stream 本身。新宿主可能延迟到流式消费时才进入请求钩子，所以 prepare_delivery 先安装发送观察，guard_request 再判断归属。
- 别为清理静默记录删除整段会话，特别是有事件日志的 4.30.x。区分“没有发送标记”和“宿主没有持久化任何回合”，详见 VALIDATION。

## 从一条群消息追到一次计数

| 要改什么 | 首先看哪里 |
| --- | --- |
| 配置、归一化、名单、频率 | [config.py](config.py) 的 Settings.load、AccessRule、stages 和 [_conf_schema.json](_conf_schema.json)；默认值与 README 同步。 |
| 唤醒来源、主模型请求、发送 | [main.py](main.py) 的 EnabledGroups → listen → guard_request → model_finished / tag_delivery → watch_delivery。 |
| 防重复回复、排除某插件开窗 | [triggers.py](triggers.py) 的 watch_requests、mark_requests 及 main.py 的 blocks_plugins、enforce。 |
| 轮次、过期、并发、重置 | [state.py](state.py) 的 Chat、Reply、Store.reply / valid / can_submit / commit / release。 |
| 让模型决定是否接话 | [judge.py](judge.py) 是请求前的小模型筛选；[silence.py](silence.py) 是主模型生成后的静默，两者独立。 |
| 回归及发包 | [单测](tests/test_listening.py)、[真实宿主集成](tests/verify_host.py)、[安装包白名单](tools/package.py)。 |

1. **准入。** 只处理允许的群和用户，排除私聊、自身消息。群状态按机器人实例 ID + 群 ID 共享，不按发送者、会话 ID 分窗。平台原版唤醒标记在过滤阶段保存为 `NATIVE_WAKE`，要早于插件改写 `is_at_or_wake_command`。正文匹配只读 Plain，不能把 Reply 引用内容拼进关键词。
2. **选路。** 原版强唤醒优先；否则昵称强制请求；窗口内先看指向词，再按阶梯调用 Jev / 普通 LLM。判断等待信号量也计入超时。普通模型只收单个 JSON 对象（可带围栏），例如 `{"reply":true,"confidence":0.9}`；解释、嵌套示例、异常值不放行。续期不改变阶梯起点。
3. **归属。** `event.get_extra("_listening")` 是单条事件的 Observation，不是群状态。宿主可能重建请求，guard_request 同时对照当前请求与 `event.get_extra("provider_request")` 的对象身份，不要按提示词相同来判定来源。4.29.4 的 `event.should_call_llm(True)` 表示**禁止**默认 LLM 继续处理，False 是放行。
4. **插件互斥。** `block_other_wakes` 仅在窗口内拦其他插件的标准 LLM 请求，不能拦掉原版 @。`window_trigger_plugin_blacklist` 单独控制能否开窗/续期，不等于禁止发送。两项均未启用时不包装处理器；否则只复制当前事件的处理器，不改全局注册表。
5. **决定静默。** `allow_silent_reply` 默认开。只给本插件实际提交的请求追加 RULE，保留原人格。发言人、命中的昵称、窗口内最近群消息快照（最多 4×160 字）和最近回答（240 字）通过临时 TextPart 传入，不能写入系统指令或重复保存进会话。不要为了静默再请求一次模型。
6. **拦截与确认。** 纯文本去首尾空白等于大写 `NONE` 才静默。普通回答在 model_finished 清空最终结果，避免宿主写历史；tag_delivery 兜底清理结果。流式在第一次可见输出前等候疑似标记，避免先发 `NO` 或打开空占位，确认是正文后透传。不要提前中断宿主生成器，否则可能跳过收尾。静默只结束这一条请求，不能 stop 整条消息或关窗。
7. **提交。** 模型成功和平台发送完成可能乱序，必须同时满足 `model_ok` 和 `sent`。普通分段靠 derive 传递归属，流式靠 ContextVar 关联适配器回调，Store.commit 必须幂等。`/listen` 的触发/静默统计是本次加载以来所有群的总数，窗口回复次数才是当前群的已提交数。

## 不能改坏的行为

| 场景 | 应当看到的结果 |
| --- | --- |
| 原版 @、唤醒前缀、引用机器人；同时命中昵称 | 原版优先。成功发送后另开新链，轮次 0；旧链迟到的自动回答作废。 |
| 本插件昵称首次成功；窗口内再次命中 | 首次 1，之后每次成功 +1，达上限关窗。之后昵称强制请求仍可重新开始。 |
| 其他插件的标准 LLM 回答、普通签到 | 前者可开窗或续期但不计次，受名单、屏蔽和封顶保护期约束；签到等普通消息不触发。 |
| 主模型仅回复 `NONE`；`NO` + `NE` 分块 | 不发送、不写该轮历史、不续期、不占次数；释放自动占用。原版、其他插件、关闭静默时保留原文。 |
| 只剩 1 次，12 人同时说“你继续” | 只产生 1 次自动请求；途中强唤醒先重开窗口，或昵称先用完次数，旧自动结果不发送。 |
| 管理员执行 `/listen_reset`、缓存淘汰或卸载 | 迟到回调不得重新开窗；只取消本插件自建的判断任务。 |

自动请求由 `pending` 令牌占位，租约 300 秒；只释放自己的令牌。提交请求前用 can_submit 检查窗口仍开启；提交后允许自然过期再答完，但须验证对象、链号、轮次与令牌。群聊天序号和 LRU 都在内存，重载即重置。不要在“检查可用”和“占位”之间加入 await。

## 调试与发布

- **不回复**：先看 `/listen` 的群状态、名单和静默次数，用原版 @ 排除基础模型故障。**重复回复**：核对原版唤醒标记、两项插件策略和请求身份。**流式漏字或漏标记**：同时看宿主的 streaming_response_event、结果类型、模型最终回调和适配器 send，不能只测试字符串函数。
- 升级宿主时重点复核 [唤醒与请求管道](https://github.com/AstrBotDevs/AstrBot/tree/v4.29.4/astrbot/core/pipeline)、[事件发送实现](https://github.com/AstrBotDevs/AstrBot/blob/v4.29.4/astrbot/core/platform/astr_message_event.py) 和临时 TextPart 的历史过滤。第三方直连 API、独立广播、提前发出的工具消息不受本插件统一控制。真实群聊识别效果、语音与在线协议需另行实测。
- 新增运行模块必须同时加入 `tests/verify_host.py` 的复制列表与 `tools/package.py` 的 ZIP 白名单。改版本时更新 metadata.yaml、README、VALIDATION 和本文涉及的基线。执行 `& $py tools/package.py`，检查 `dist/astrbot_plugin_listening.zip` 只有一个同名插件根目录，不含日志、配置密钥、缓存和测试库。
- 仅在获得发布授权时使用本机 Git。确认登录账号为 `dhc316`，不是这个账号就暂停；不要用提交作者名代替认证检查。核对 diff 后推送 main，不强推。Validate 通过后再发布同版本标签和 ZIP，核对标签指向、下载件 SHA256。勿提交本机凭证、`_validation` 和 `dist`。
- 仅想取消静默：关闭 `allow_silent_reply` 并重载。完整回退：恢复部署前备份；4.29.4 及以上可回退至 [1.5.0](https://github.com/dhc316/astrbot_plugin_listening/releases/tag/1.5.0)，更早的宿主不要安装该版本。不要同时加载两份。
