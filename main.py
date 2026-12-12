"""GitHub 互联插件。

在群聊里完成常见的 GitHub 操作，并把同样的能力暴露给 LLM 工具调用。

指令：
    /gh                     帮助
    /gh repo [owner/repo]   仓库信息
    /gh issues [state]      列出 Issue（open / closed / all）
    /gh issue <编号>        Issue 详情
    /gh prs                 列出待处理 PR
    /gh search <关键词>     搜索 Issue / PR
    /gh new <标题> | <正文>  创建 Issue（需权限）
    /gh comment <编号> <内容> 评论（需权限）
    /gh close <编号>        关闭（需权限）
    /gh reopen <编号>       重开（需权限）
    /gh me                  查看 Token 对应的账号

设计原则：只读操作人人可用，写操作默认仅管理员；所有异常都兜底，不因单个请求
让插件崩溃；网络请求使用 aiohttp，遵守 AstrBot 插件开发规范。
"""

from __future__ import annotations

import asyncio
import json
import random
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import aiohttp

from astrbot.api import AstrBotConfig, logger
from astrbot.api import message_components as Comp
from astrbot.api.event import AstrMessageEvent, MessageChain, filter
from astrbot.api.star import Context, Star

try:  # AstrBot >= 4.5
    from astrbot.api.star import StarTools  # noqa: F401
except Exception:  # pragma: no cover
    StarTools = None  # type: ignore[assignment]

try:
    from astrbot.core.provider.register import llm_tools
except Exception:  # pragma: no cover
    llm_tools = None  # type: ignore[assignment]

API_ROOT = "https://api.github.com"
PLUGIN_NAME = "astrbot_plugin_github"


# --------------------------------------------------------------------------- #
# 配置
# --------------------------------------------------------------------------- #
@dataclass
class PluginConfig:
    token: str = ""
    default_repo: str = "MCQingYu-Team/QY-SERVER-IUSSE"
    admin_ids: set[str] = field(default_factory=set)
    admin_only_write: bool = True
    timeout: int = 20
    max_items: int = 8
    watch_repos: list[str] = field(default_factory=list)
    notify_umo: str = ""
    notify_enabled: bool = False
    poll_interval: int = 300
    allow_group_submit: bool = True
    submit_cooldown: int = 60

    @classmethod
    def from_mapping(cls, raw: dict[str, Any] | None) -> "PluginConfig":
        raw = dict(raw or {})
        ids_raw = raw.get("admin_ids", "")
        if isinstance(ids_raw, (list, tuple, set)):
            ids = {str(x).strip() for x in ids_raw if str(x).strip()}
        else:
            ids = {x.strip() for x in str(ids_raw).replace("，", ",").split(",") if x.strip()}
        watch_raw = raw.get("watch_repos", [])
        if isinstance(watch_raw, str):
            watch = [x.strip() for x in watch_raw.replace("，", ",").split(",") if x.strip()]
        else:
            watch = [str(x).strip() for x in (watch_raw or []) if str(x).strip()]
        return cls(
            token=str(raw.get("token", "") or "").strip(),
            default_repo=str(raw.get("default_repo", "") or "").strip()
            or "MCQingYu-Team/QY-SERVER-IUSSE",
            admin_ids=ids,
            admin_only_write=bool(raw.get("admin_only_write", True)),
            timeout=max(5, int(raw.get("timeout", 20) or 20)),
            max_items=max(1, int(raw.get("max_items", 8) or 8)),
            watch_repos=watch,
            notify_umo=str(raw.get("notify_umo", "") or "").strip(),
            notify_enabled=bool(raw.get("notify_enabled", False)),
            poll_interval=max(60, int(raw.get("poll_interval", 300) or 300)),
            allow_group_submit=bool(raw.get("allow_group_submit", True)),
            submit_cooldown=max(0, int(raw.get("submit_cooldown", 60) or 60)),
        )


class GitHubError(Exception):
    """GitHub API 返回的非 2xx 响应。"""

    def __init__(self, status: int, message: str):
        self.status = status
        self.message = message
        super().__init__(f"{status}: {message}")


# --------------------------------------------------------------------------- #
# GitHub API 客户端
# --------------------------------------------------------------------------- #
class GitHubAPI:
    def __init__(self, token: str, timeout: int = 20):
        self.token = token
        self.timeout = timeout

    def _headers(self) -> dict[str, str]:
        headers = {
            "Accept": "application/vnd.github+json",
            "User-Agent": "astrbot-github-plugin",
            "X-GitHub-Api-Version": "2022-11-28",
        }
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        return headers

    async def request(self, method: str, path: str, **kwargs) -> tuple[Any, dict]:
        url = path if path.startswith("http") else API_ROOT + path
        timeout = aiohttp.ClientTimeout(total=self.timeout)
        try:
            async with aiohttp.ClientSession(timeout=timeout) as session:
                async with session.request(
                    method, url, headers=self._headers(), **kwargs
                ) as resp:
                    text = await resp.text()
                    data: Any = {}
                    if text:
                        try:
                            data = json.loads(text)
                        except json.JSONDecodeError:
                            data = {"message": text[:300]}
                    if resp.status >= 400:
                        msg = ""
                        if isinstance(data, dict):
                            msg = str(data.get("message") or "")
                        raise GitHubError(resp.status, msg or "请求失败")
                    return data, dict(resp.headers)
        except aiohttp.ClientError as exc:
            raise GitHubError(0, f"网络错误：{exc}") from exc

    # ---- 只读 ----
    async def get_repo(self, repo: str) -> Any:
        data, _ = await self.request("GET", f"/repos/{repo}")
        return data

    async def list_issues(self, repo: str, state: str, limit: int) -> Any:
        data, _ = await self.request(
            "GET",
            f"/repos/{repo}/issues",
            params={"state": state, "per_page": limit, "sort": "updated"},
        )
        return data

    async def get_issue(self, repo: str, number: int) -> Any:
        data, _ = await self.request("GET", f"/repos/{repo}/issues/{number}")
        return data

    async def list_pulls(self, repo: str, limit: int) -> Any:
        data, _ = await self.request(
            "GET", f"/repos/{repo}/pulls", params={"state": "open", "per_page": limit}
        )
        return data

    async def search(self, query: str, limit: int) -> Any:
        data, _ = await self.request(
            "GET", "/search/issues", params={"q": query, "per_page": limit}
        )
        return data

    async def me(self) -> Any:
        data, _ = await self.request("GET", "/user")
        return data

    # ---- 写入 ----
    async def create_issue(self, repo: str, title: str, body: str) -> Any:
        data, _ = await self.request(
            "POST", f"/repos/{repo}/issues", json={"title": title, "body": body}
        )
        return data

    async def comment_issue(self, repo: str, number: int, body: str) -> Any:
        data, _ = await self.request(
            "POST", f"/repos/{repo}/issues/{number}/comments", json={"body": body}
        )
        return data

    async def set_issue_state(self, repo: str, number: int, state: str) -> Any:
        data, _ = await self.request(
            "PATCH", f"/repos/{repo}/issues/{number}", json={"state": state}
        )
        return data


# --------------------------------------------------------------------------- #
# 文本工具
# --------------------------------------------------------------------------- #
def _strip_command(message: str, names: tuple[str, ...] = ("gh", "github")) -> str:
    """去掉首 token，返回参数部分。"""
    text = (message or "").strip()
    if not text:
        return ""
    parts = text.split(maxsplit=1)
    first = parts[0].lstrip("/").lower()
    if first in names or len(parts) == 1:
        return parts[1].strip() if len(parts) > 1 else ""
    return text


def _split_repo(arg: str | None, default: str) -> tuple[str, str | None]:
    """若第一个参数形如 owner/repo 则作为仓库，否则用默认仓库。"""
    if arg and "/" in arg and not arg.startswith("#"):
        return arg, None
    return default, arg


def _as_number(arg: str | None) -> int | None:
    if not arg:
        return None
    try:
        return int(arg.lstrip("#"))
    except ValueError:
        return None


def _clip(text: str, limit: int) -> str:
    text = (text or "").strip()
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _fmt_repo(data: dict) -> str:
    return "\n".join(
        [
            f"{data.get('full_name', '?')}",
            f"{_clip(str(data.get('description') or '无描述'), 120)}",
            f"语言：{data.get('language') or '—'}｜Star：{data.get('stargazers_count', 0)}"
            f"｜Fork：{data.get('forks_count', 0)}",
            f"未关闭 Issue：{data.get('open_issues_count', 0)}"
            f"｜默认分支：{data.get('default_branch', '—')}",
            f"最近更新：{str(data.get('updated_at', ''))[:10]}",
            f"{data.get('html_url', '')}",
        ]
    )


def _fmt_issue_line(item: dict) -> str:
    kind = "PR" if "pull_request" in item else "Issue"
    labels = ",".join(lbl.get("name", "") for lbl in item.get("labels", [])[:3])
    label_part = f" [{labels}]" if labels else ""
    return (
        f"#{item.get('number')} [{item.get('state')}] {kind} "
        f"{_clip(str(item.get('title') or ''), 60)}"
        f"（{item.get('user', {}).get('login', '?')}，"
        f"{item.get('comments', 0)} 评论）{label_part}"
    )


def _fmt_issue_detail(item: dict) -> str:
    labels = ", ".join(lbl.get("name", "") for lbl in item.get("labels", [])) or "—"
    return "\n".join(
        [
            f"#{item.get('number')} {item.get('title', '')}",
            f"状态：{item.get('state')}｜作者：{item.get('user', {}).get('login', '?')}",
            f"标签：{labels}｜评论：{item.get('comments', 0)}",
            f"创建：{str(item.get('created_at', ''))[:10]}"
            f"｜更新：{str(item.get('updated_at', ''))[:10]}",
            "",
            _clip(str(item.get("body") or "（无正文）"), 800),
            "",
            item.get("html_url", ""),
        ]
    )


# --------------------------------------------------------------------------- #
# 插件
# --------------------------------------------------------------------------- #
class GitHubPlugin(Star):
    def __init__(self, context: Context, config: AstrBotConfig | None = None):
        super().__init__(context)
        self.cfg = PluginConfig.from_mapping(dict(config) if config else None)
        self.api = GitHubAPI(self.cfg.token, self.cfg.timeout)
        self._watch_task: asyncio.Task | None = None
        self._submit_hits: dict[str, float] = {}
        try:
            base = Path(StarTools.get_data_dir(self.name)) if StarTools else Path(__file__).parent / "data"
        except Exception:
            base = Path(__file__).parent / "data"
        base.mkdir(parents=True, exist_ok=True)
        self.state_file = base / "watch_state.json"
        logger.info(
            f"[{PLUGIN_NAME}] 已加载，默认仓库 {self.cfg.default_repo}，"
            f"Token {'已配置' if self.cfg.token else '未配置（只读公开仓库）'}"
        )

    # ------------------------------------------------ 生命周期
    async def initialize(self) -> None:
        if llm_tools is None:
            return
        llm_tools.add_func(
            name="github_query",
            func_args=[
                {
                    "type": "string",
                    "name": "action",
                    "description": "repo | issues | issue | prs | search | me",
                },
                {"type": "string", "name": "repo", "description": "owner/repo，可留空"},
                {"type": "string", "name": "query", "description": "搜索关键词或 Issue 编号"},
            ],
            desc="查询 GitHub 仓库信息、Issue 列表/详情、PR、搜索结果。",
            handler=self._tool_query,
        )
        llm_tools.add_func(
            name="github_write",
            func_args=[
                {
                    "type": "string",
                    "name": "action",
                    "description": "create | comment | close | reopen",
                },
                {"type": "string", "name": "repo", "description": "owner/repo，可留空"},
                {"type": "string", "name": "number", "description": "Issue 编号，可留空"},
                {"type": "string", "name": "title", "description": "创建时的标题"},
                {"type": "string", "name": "body", "description": "正文或评论内容"},
            ],
            desc="创建 Issue、评论、关闭或重开 Issue。需要管理员权限。",
            handler=self._tool_write,
        )
        for tool_name in ("github_query", "github_write"):
            tool = llm_tools.get_func(tool_name)
            if tool is not None:
                tool.handler_module_path = __name__

        if self.cfg.notify_enabled and self.cfg.watch_repos and self.cfg.notify_umo:
            self._watch_task = asyncio.create_task(self._watch_loop())
            logger.info(
                f"[{PLUGIN_NAME}] 已启动 Issue 监控：{', '.join(self.cfg.watch_repos)} "
                f"每 {self.cfg.poll_interval}s"
            )

    async def terminate(self) -> None:
        if self._watch_task is not None:
            self._watch_task.cancel()
            try:
                await self._watch_task
            except asyncio.CancelledError:
                pass
            self._watch_task = None
        if llm_tools is None:
            return
        for tool_name in ("github_query", "github_write"):
            llm_tools.remove_func(tool_name)

    # ------------------------------------------------ Issue 监控
    def _load_state(self) -> dict[str, int]:
        try:
            return json.loads(self.state_file.read_text(encoding="utf-8"))
        except Exception:
            return {}

    def _save_state(self, state: dict[str, int]) -> None:
        try:
            self.state_file.write_text(
                json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8"
            )
        except Exception:
            logger.exception(f"[{PLUGIN_NAME}] 保存监控状态失败")

    async def _watch_loop(self) -> None:
        state = self._load_state()
        # 首次运行只记录基线，不补发历史 Issue
        for repo in self.cfg.watch_repos:
            if repo in state:
                continue
            try:
                items = await self.api.list_issues(repo, "open", 20)
                nums = [i.get("number", 0) for i in items if "pull_request" not in i]
                state[repo] = max(nums) if nums else 0
            except Exception:
                logger.warning(f"[{PLUGIN_NAME}] 初始化监控基线失败：{repo}")
                state[repo] = 0
        self._save_state(state)

        while True:
            await asyncio.sleep(self.cfg.poll_interval)
            try:
                await self._poll_once(state)
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception(f"[{PLUGIN_NAME}] 监控轮询失败")

    async def _poll_once(self, state: dict[str, int]) -> None:
        for repo in self.cfg.watch_repos:
            items = await self.api.list_issues(repo, "open", 20)
            last = int(state.get(repo, 0))
            fresh = [
                i for i in items
                if "pull_request" not in i and int(i.get("number", 0)) > last
            ]
            if not fresh:
                continue
            fresh.sort(key=lambda i: int(i.get("number", 0)))
            for item in fresh:
                text = (
                    f"新 Issue｜{repo}\n"
                    f"#{item.get('number')} {item.get('title', '')}\n"
                    f"提交者：{item.get('user', {}).get('login', '?')}\n"
                    f"{item.get('html_url', '')}"
                )
                await self.context.send_message(
                    self.cfg.notify_umo, MessageChain().message(text)
                )
            state[repo] = max(int(i.get("number", 0)) for i in fresh)
            self._save_state(state)

    # ------------------------------------------------ 权限
    def _can_write(self, event: AstrMessageEvent) -> bool:
        if not self.cfg.admin_only_write:
            return True
        if str(event.get_sender_id()) in self.cfg.admin_ids:
            return True
        try:
            return bool(event.is_admin())
        except Exception:
            return False

    # ------------------------------------------------ 群内提交 Issue
    @filter.command("issue", alias={"提交", "反馈"})
    async def cmd_issue(self, event: AstrMessageEvent):
        """群内提交 Issue，例如：/issue 标题 | 正文"""
        if not self.cfg.allow_group_submit:
            return

        payload = _strip_command(event.message_str)
        if not payload or payload.lower() in ("help", "帮助"):
            yield self._md(
                event,
                "## 提交 Issue\n\n"
                "发送：`/issue 标题 | 正文`\n\n"
                "指定仓库：`/issue owner/repo 标题 | 正文`\n\n"
                f"默认仓库：`{self.cfg.default_repo}`",
                self._row(
                    Comp.Button(
                        id="gh:repo",
                        label="打开仓库",
                        action=Comp.Button.UrlAction(
                            url=f"https://github.com/{self.cfg.default_repo}"
                        ),
                    )
                ),
            )
            return

        uid = str(event.get_sender_id())
        now = time.time()
        last = self._submit_hits.get(uid, 0)
        if self.cfg.submit_cooldown and now - last < self.cfg.submit_cooldown:
            wait = int(self.cfg.submit_cooldown - (now - last))
            yield self._md(event, f"提交太频繁，{wait} 秒后再试。")
            return

        parts = payload.split(maxsplit=1)
        if len(parts) > 1 and "/" in parts[0] and not parts[0].startswith("#"):
            repo, rest = parts[0], parts[1]
        else:
            repo, rest = self.cfg.default_repo, payload
        title, _, body = rest.partition("|")
        title, body = title.strip(), body.strip()
        if not title:
            yield self._md(event, "标题不能为空。用法：`/issue 标题 | 正文`")
            return

        full_body = body or "（无正文）"
        full_body += f"\n\n---\n提交者：{event.get_sender_name()}（QQ 群内提交）"
        try:
            item = await self.api.create_issue(repo, title, full_body)
        except GitHubError as exc:
            yield self._md(event, f"提交失败：HTTP {exc.status} {exc.message}")
            return

        self._submit_hits[uid] = now
        num = item.get("number")
        yield self._md(
            event,
            f"## Issue 已提交\n\n"
            f"**仓库**　{repo}\n"
            f"**编号**　#{num}\n"
            f"**标题**　{title}\n\n"
            f"[查看 Issue]({item.get('html_url', '')})",
            self._row(
                Comp.Button(
                    id="gh:view",
                    label="查看 Issue",
                    action=Comp.Button.UrlAction(url=item.get("html_url", "")),
                    style=Comp.Button.Style.PRIMARY,
                ),
                Comp.Button(
                    id="gh:repo2",
                    label="仓库主页",
                    action=Comp.Button.UrlAction(url=f"https://github.com/{repo}"),
                ),
            ),
        )

    def _md(self, event: AstrMessageEvent, text: str, *rows: Comp.ActionRow):
        chain = [Comp.Plain(text), *rows] if rows else [Comp.Plain(text)]
        result = event.chain_result(chain)
        result.use_markdown(True)
        return result

    @staticmethod
    def _row(*buttons: Comp.Button) -> Comp.ActionRow:
        return Comp.ActionRow(
            buttons=list(buttons),
            fallback_text="当前平台不支持按钮，可直接复制上面的链接。",
        )

    # ------------------------------------------------ 指令入口
    @filter.command("gh", alias={"github"})
    async def cmd_gh(self, event: AstrMessageEvent):
        """GitHub 互联：查询与工单操作。发送 /gh 查看帮助。"""
        payload = _strip_command(event.message_str)
        if not payload:
            yield event.plain_result(self._help())
            return

        sub, _, rest = payload.partition(" ")
        sub = sub.lower().strip()
        rest = rest.strip()

        try:
            text = await self._dispatch(sub, rest, event)
        except GitHubError as exc:
            if exc.status == 401:
                text = "GitHub 认证失败，Token 无效或已过期。"
            elif exc.status == 403:
                text = f"GitHub 拒绝访问：{exc.message}（可能是权限不足或触发限流）"
            elif exc.status == 404:
                text = f"没找到：{exc.message}（检查仓库名或编号）"
            elif exc.status == 0:
                text = exc.message
            else:
                text = f"GitHub 请求失败：HTTP {exc.status} {exc.message}"
        except Exception:
            logger.exception(f"[{PLUGIN_NAME}] 指令执行失败")
            text = "执行失败，请稍后重试。"
        yield event.plain_result(text)

    async def _dispatch(self, sub: str, rest: str, event: AstrMessageEvent) -> str:
        if sub in ("help", "帮助", "?"):
            return self._help()
        if sub in ("repo", "仓库"):
            return await self._do_repo(rest)
        if sub in ("issues", "issue列表", "列表"):
            return await self._do_issues(rest)
        if sub in ("issue", "详情"):
            return await self._do_issue(rest)
        if sub in ("prs", "pr"):
            return await self._do_prs(rest)
        if sub in ("search", "搜索"):
            return await self._do_search(rest)
        if sub in ("me", "whoami"):
            return await self._do_me()
        if sub in ("random", "抽", "抽查"):
            return await self._do_random(rest)
        if sub in ("new", "create", "新建"):
            self._ensure_write(event)
            return await self._do_new(rest)
        if sub in ("comment", "评论"):
            self._ensure_write(event)
            return await self._do_comment(rest)
        if sub in ("close", "关闭"):
            self._ensure_write(event)
            return await self._do_state(rest, "closed")
        if sub in ("reopen", "重开"):
            self._ensure_write(event)
            return await self._do_state(rest, "open")
        return f"未知子指令：{sub}\n\n{self._help()}"

    def _ensure_write(self, event: AstrMessageEvent) -> None:
        if not self._can_write(event):
            raise GitHubError(0, "这个操作需要管理员权限。")

    # ------------------------------------------------ 各子指令
    async def _do_repo(self, rest: str) -> str:
        repo, _ = _split_repo(rest.split()[0] if rest else None, self.cfg.default_repo)
        return _fmt_repo(await self.api.get_repo(repo))

    async def _do_issues(self, rest: str) -> str:
        args = rest.split()
        state = "open"
        repo = self.cfg.default_repo
        for arg in args:
            if arg in ("open", "closed", "all"):
                state = arg
            elif "/" in arg:
                repo = arg
        items = await self.api.list_issues(repo, state, self.cfg.max_items)
        if not isinstance(items, list) or not items:
            return f"{repo} 没有 {state} 状态的 Issue。"
        lines = [f"{repo} · {state} · 最近 {len(items)} 条"]
        lines.extend(_fmt_issue_line(item) for item in items)
        return "\n".join(lines)

    async def _do_issue(self, rest: str) -> str:
        args = rest.split()
        repo = self.cfg.default_repo
        number = None
        for arg in args:
            if "/" in arg:
                repo = arg
            elif number is None:
                number = _as_number(arg)
        if number is None:
            return "用法：/gh issue <编号> [owner/repo]"
        return _fmt_issue_detail(await self.api.get_issue(repo, number))

    async def _do_prs(self, rest: str) -> str:
        repo, _ = _split_repo(rest.split()[0] if rest else None, self.cfg.default_repo)
        items = await self.api.list_pulls(repo, self.cfg.max_items)
        if not items:
            return f"{repo} 没有待处理的 PR。"
        lines = [f"{repo} · 待处理 PR {len(items)} 条"]
        lines.extend(
            f"#{p.get('number')} {_clip(str(p.get('title') or ''), 60)}"
            f"（{p.get('user', {}).get('login', '?')}）"
            for p in items
        )
        return "\n".join(lines)

    async def _do_search(self, rest: str) -> str:
        if not rest:
            return "用法：/gh search <关键词>"
        data = await self.api.search(rest, self.cfg.max_items)
        items = data.get("items", []) if isinstance(data, dict) else []
        if not items:
            return f"没有搜到：{rest}"
        lines = [f"搜索「{rest}」共 {data.get('total_count', len(items))} 条，显示前 {len(items)} 条"]
        lines.extend(_fmt_issue_line(item) for item in items)
        return "\n".join(lines)

    async def _do_random(self, rest: str) -> str:
        """随机抽查一个未关闭的 Issue，适合值班时摸鱼。"""
        repo, _ = _split_repo(rest.split()[0] if rest else None, self.cfg.default_repo)
        items = await self.api.list_issues(repo, "open", 50)
        items = [i for i in items if "pull_request" not in i]
        if not items:
            return f"{repo} 没有未关闭的 Issue，今天可以摸鱼。"
        item = random.choice(items)
        return "随机抽查：\n" + _fmt_issue_detail(item)

    async def _do_me(self) -> str:
        if not self.cfg.token:
            return "还没配置 Token，只能读取公开仓库。"
        data = await self.api.me()
        return f"Token 属于：{data.get('login')}\n{data.get('html_url', '')}"

    async def _do_new(self, rest: str) -> str:
        if not rest:
            return "用法：/gh new <标题> | <正文>"
        title, _, body = rest.partition("|")
        title = title.strip()
        body = body.strip()
        if not title:
            return "标题不能为空。用法：/gh new <标题> | <正文>"
        repo = self.cfg.default_repo
        item = await self.api.create_issue(repo, title, body)
        return f"已创建 #{item.get('number')}：{item.get('title')}\n{item.get('html_url', '')}"

    async def _do_comment(self, rest: str) -> str:
        number, _, body = rest.partition(" ")
        num = _as_number(number)
        body = body.strip()
        if num is None or not body:
            return "用法：/gh comment <编号> <内容>"
        item = await self.api.comment_issue(self.cfg.default_repo, num, body)
        return f"已评论 #{num}：{item.get('html_url', '')}"

    async def _do_state(self, rest: str, state: str) -> str:
        num = _as_number(rest.split()[0] if rest else None)
        if num is None:
            return f"用法：/gh {'close' if state == 'closed' else 'reopen'} <编号>"
        item = await self.api.set_issue_state(self.cfg.default_repo, num, state)
        action = "关闭" if state == "closed" else "重开"
        return f"已{action} #{item.get('number')}：{item.get('title', '')}"

    # ------------------------------------------------ LLM 工具
    async def _tool_query(
        self,
        event: AstrMessageEvent,
        action: str = "repo",
        repo: str = "",
        query: str = "",
    ) -> str:
        try:
            repo_name = repo.strip() or self.cfg.default_repo
            action = (action or "repo").lower()
            if action == "repo":
                result = _fmt_repo(await self.api.get_repo(repo_name))
            elif action == "issues":
                items = await self.api.list_issues(repo_name, "open", self.cfg.max_items)
                result = "\n".join(_fmt_issue_line(i) for i in items) or "没有打开的 Issue"
            elif action == "issue":
                num = _as_number(query)
                if num is None:
                    return json.dumps({"error": "issue 动作需要 query 传编号"})
                result = _fmt_issue_detail(await self.api.get_issue(repo_name, num))
            elif action == "prs":
                items = await self.api.list_pulls(repo_name, self.cfg.max_items)
                result = "\n".join(
                    f"#{p.get('number')} {p.get('title')}" for p in items
                ) or "没有待处理 PR"
            elif action == "search":
                data = await self.api.search(query, self.cfg.max_items)
                result = "\n".join(
                    _fmt_issue_line(i) for i in data.get("items", [])
                ) or "没有搜索结果"
            elif action == "me":
                data = await self.api.me()
                result = f"Token 属于 {data.get('login')}"
            else:
                return json.dumps({"error": f"未知 action: {action}"})
            return json.dumps({"ok": True, "result": result}, ensure_ascii=False)
        except GitHubError as exc:
            return json.dumps(
                {"ok": False, "error": f"HTTP {exc.status}: {exc.message}"},
                ensure_ascii=False,
            )

    async def _tool_write(
        self,
        event: AstrMessageEvent,
        action: str = "create",
        repo: str = "",
        number: str = "",
        title: str = "",
        body: str = "",
    ) -> str:
        if not self._can_write(event):
            return json.dumps(
                {"ok": False, "error": "需要管理员权限"}, ensure_ascii=False
            )
        repo_name = repo.strip() or self.cfg.default_repo
        action = (action or "create").lower()
        try:
            if action == "create":
                if not title.strip():
                    return json.dumps({"ok": False, "error": "标题不能为空"}, ensure_ascii=False)
                item = await self.api.create_issue(repo_name, title.strip(), body)
                return json.dumps(
                    {"ok": True, "number": item.get("number"), "url": item.get("html_url")},
                    ensure_ascii=False,
                )
            num = _as_number(str(number))
            if num is None:
                return json.dumps({"ok": False, "error": "缺少有效的 Issue 编号"}, ensure_ascii=False)
            if action == "comment":
                item = await self.api.comment_issue(repo_name, num, body)
                return json.dumps({"ok": True, "url": item.get("html_url")}, ensure_ascii=False)
            if action in ("close", "reopen"):
                state = "closed" if action == "close" else "open"
                item = await self.api.set_issue_state(repo_name, num, state)
                return json.dumps(
                    {"ok": True, "number": item.get("number"), "state": item.get("state")},
                    ensure_ascii=False,
                )
            return json.dumps({"ok": False, "error": f"未知 action: {action}"}, ensure_ascii=False)
        except GitHubError as exc:
            return json.dumps(
                {"ok": False, "error": f"HTTP {exc.status}: {exc.message}"},
                ensure_ascii=False,
            )

    # ------------------------------------------------ 帮助
    @staticmethod
    def _help() -> str:
        return "\n".join(
            [
                "GitHub 互联 · 指令",
                "/gh repo [owner/repo]      仓库信息",
                "/gh issues [open|closed|all]  Issue 列表",
                "/gh issue <编号>           Issue 详情",
                "/gh prs                    待处理 PR",
                "/gh search <关键词>        搜索 Issue / PR",
                "/gh me                     查看当前 Token 账号",
                "/gh random                 随机抽查一个未关闭 Issue",
                "/gh new <标题> | <正文>     创建 Issue（管理）",
                "/gh comment <编号> <内容>   评论（管理）",
                "/gh close <编号>            关闭（管理）",
                "/gh reopen <编号>           重开（管理）",
                "不写仓库时使用默认仓库。",
            ]
        )