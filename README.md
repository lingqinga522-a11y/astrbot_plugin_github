# astrbot_plugin_github

在 AstrBot 群聊里直接操作 GitHub：查仓库、看 Issue、搜索、创建工单、评论、关闭。

## 安装

1. 把插件目录放到 `AstrBot/data/plugins/astrbot_plugin_github`
2. WebUI → 插件 → 重载
3. 打开插件配置，填写 `token`（可选）与 `default_repo`

## 配置 Token（重要）

不要在任何聊天窗口里贴 Token。正确做法：

1. 打开 https://github.com/settings/tokens 新建 **Personal access token (classic)**
2. 权限勾选 `repo`（读写 Issue / PR 需要）
3. 复制 token，粘到 **WebUI → 插件 → GitHub 互联 → 配置 → token**
4. 保存后重载插件

留空 token 也能用，但只能读取公开仓库，且受限流影响。

配置文件位置：`AstrBot/data/config/astrbot_plugin_github_config.json`。如需手动放 token，请确保文件权限仅本人可读。

## 指令

| 指令 | 说明 | 权限 |
| --- | --- | --- |
| `/gh` | 帮助 | 所有人 |
| `/gh repo [owner/repo]` | 仓库信息 | 所有人 |
| `/gh issues [open\|closed\|all]` | Issue 列表 | 所有人 |
| `/gh issue <编号>` | Issue 详情 | 所有人 |
| `/gh prs` | 待处理 PR | 所有人 |
| `/gh search <关键词>` | 搜索 Issue / PR | 所有人 |
| `/gh me` | 当前 Token 账号 | 所有人 |
| `/issue 标题 \| 正文` | 群内提交 Issue（可带 `owner/repo`） | 所有人 |
| `/gh random` | 随机抽查一个未关闭 Issue | 所有人 |
| `/gh new <标题> \| <正文>` | 创建 Issue | 管理员 |
| `/gh comment <编号> <内容>` | 评论 | 管理员 |
| `/gh close <编号>` | 关闭 | 管理员 |
| `/gh reopen <编号>` | 重开 | 管理员 |

不写 `owner/repo` 时使用配置里的 `default_repo`。

## 新 Issue 监控

开启后，插件在后台按固定间隔轮询 `watch_repos` 里的仓库，出现新 Issue 就推送到
`notify_umo` 指定的会话。

配置项：

| 配置 | 说明 |
| --- | --- |
| `notify_enabled` | 是否开启监控 |
| `watch_repos` | 要监控的仓库列表，`owner/repo` |
| `notify_umo` | 推送目标，格式 `platform_id:message_type:session_id` |
| `poll_interval` | 轮询间隔秒数，最小 60 |

要点：

- **首次启动只记录基线**，不会把历史 Issue 一次性刷出来
- 状态保存在插件数据目录的 `watch_state.json`
- 未认证 Token 每小时只有 60 次请求，仓库多时把间隔调大
- 只监控 Issue，PR 会被过滤掉

## LLM 工具

插件注册了两个工具，可由模型自动调用：

- `github_query`：action = repo / issues / issue / prs / search / me
- `github_write`：action = create / comment / close / reopen（同样受管理员权限约束）

## 说明

- 网络请求使用 `aiohttp`，异步非阻塞
- 所有 API 异常都会被捕获并转成中文提示，不会让插件崩溃
- 写操作默认仅限管理员（`admin_only_write` + `admin_ids`）