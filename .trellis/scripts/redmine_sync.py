#!/usr/bin/env python3
"""Redmine API统一入口：默认预览，显式--apply写入；失败不盲重放。"""
from __future__ import annotations

import argparse
from datetime import date
from contextlib import contextmanager, nullcontext
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import shlex
import subprocess
import sys
import tempfile
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlencode, urlsplit
from urllib.request import Request, HTTPRedirectHandler, build_opener

# 使用已在站点验证的客户端标识；Python默认标识会被Cloudflare 1010拦截。
USER_AGENT = "Mozilla/5.0 (compatible; Zhenliao-RedmineSync/1.0)"
CONFIG_PATH = Path.home() / ".config/zhenliao/integrations.env"
ALLOWED_KEYS = {"REDMINE_BASE_URL", "REDMINE_API_KEY", "REDMINE_DEFAULT_ASSIGNEE_ID",
                "REDMINE_PUBLISH_CONTENT_ASSIGNEE_ID", "REDMINE_BACKEND_ASSIGNEE_ID",
                "REDMINE_ADMIN_WEB_ASSIGNEE_ID", "REDMINE_IOS_ASSIGNEE_ID", "REDMINE_ANDROID_ASSIGNEE_ID"}
TRACKING_FIELDS = {"start_date", "due_date", "done_ratio"}


class SyncError(RuntimeError):
    """异常只包含阶段/状态，不带认证头、响应正文或请求正文。"""


class ApiError(SyncError):
    def __init__(self, status, method, gateway_blocked=False):
        self.status = status
        self.gateway_blocked = gateway_blocked
        # 错误来源仅使用固定文案，不把供应商正文或请求认证信息带入日志。
        detail = "；Cloudflare 1010拦截客户端标识，并非Redmine权限结论" if gateway_blocked else ""
        super().__init__(f"Redmine {method} HTTP {status}{detail}；未自动重试写请求")


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        # 带密钥请求不跟随重定向，防止认证头转交其他主机。
        return None


def load_config(path=CONFIG_PATH):
    result = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        match = re.match(r"^\s*(?:export\s+)?([A-Z0-9_]+)\s*=\s*(.*)$", line)
        if not match or match[1] not in ALLOWED_KEYS:
            continue
        parts = shlex.split(match[2], comments=True, posix=True)
        if len(parts) != 1:
            raise SyncError("Redmine配置值格式无效")
        # 只解析白名单字面量，不source、执行或展开$()/反引号。
        result[match[1]] = parts[0]
    if not result.get("REDMINE_API_KEY"):
        raise SyncError("指定本机配置缺少REDMINE_API_KEY")
    return result


class Client:
    def __init__(self, base_url, api_key, transport=None):
        parsed = urlsplit(base_url)
        if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password or parsed.query or parsed.fragment:
            raise SyncError("Redmine基础地址必须为无凭据的HTTPS地址")
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.transport = transport or build_opener(NoRedirect()).open

    def request(self, method, path, payload=None):
        if not path.startswith("/") or path.startswith("//") or ".." in urlsplit(path).path.split("/"):
            raise SyncError("Redmine请求路径无效")
        headers = {"Accept": "application/json", "User-Agent": USER_AGENT,
                   "X-Redmine-API-Key": self.api_key}
        body = None
        if payload is not None:
            headers["Content-Type"] = "application/json; charset=utf-8"
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        request = Request(self.base_url + path, data=body, headers=headers, method=method)
        try:
            with self.transport(request, timeout=20) as response:
                code = response.status
                raw = response.read()
        except HTTPError as error:
            code = error.code
            gateway_blocked = False
            try:
                # 只解析有限长度的JSON及固定错误码；HTML、密钥和任意错误正文均不输出。
                if code == 403 and "application/json" in error.headers.get("Content-Type", ""):
                    detail = json.loads(error.read(16384))
                    gateway_blocked = (isinstance(detail, dict) and detail.get("cloudflare_error") is True
                                       and detail.get("error_code") == 1010
                                       and detail.get("error_name") == "browser_signature_banned")
            except (ValueError, UnicodeDecodeError, OSError, AttributeError):
                pass
            finally:
                error.close()
            raise ApiError(code, method, gateway_blocked=gateway_blocked) from None
        except (URLError, TimeoutError, OSError):
            raise SyncError(f"Redmine {method}网络结果不确定；请核对检查点和远端") from None
        if code < 200 or code >= 300:
            raise ApiError(code, method)
        if not raw or code == 204:
            return code, {}
        try:
            value = json.loads(raw)
        except (ValueError, UnicodeDecodeError):
            raise SyncError(f"Redmine {method}返回非JSON结果，需核对远端") from None
        if not isinstance(value, dict):
            raise SyncError("Redmine响应结构无效")
        return code, value

    def get(self, path):
        return self.request("GET", path)[1]

    def pages(self, path, key, filters=None):
        offset = 0
        seen = set()
        result = []
        while True:
            query = dict(filters or {}, limit=100, offset=offset)
            page = self.get(path + "?" + urlencode(query))
            rows = page.get(key)
            total = page.get("total_count")
            actual_offset = page.get("offset")
            if (not isinstance(rows, list) or type(total) is not int or total < 0 or actual_offset != offset
                    or type(page.get("limit")) is not int or page["limit"] <= 0):
                raise SyncError("分页元数据异常，不能据此认定查重完成")
            if len(rows) > page.get("limit", 0) or offset + len(rows) > total:
                raise SyncError("分页记录数与元数据不一致，停止写入")
            for row in rows:
                identity = row.get("id")
                if identity is None or identity in seen:
                    raise SyncError("分页出现重复/无效记录，请重新核对")
                seen.add(identity)
                result.append(row)
            if offset + len(rows) >= total:
                return result
            if not rows or type(page.get("limit")) is not int or page["limit"] <= 0:
                raise SyncError("分页提前中断，不能继续写入")
            offset += page["limit"]

    def validate_links(self, text):
        """回读本服务问题/Wiki；代码仓库文件引用仅检查格式，不发起远端请求。"""
        for url in set(re.findall(r"https?://[^\s)\]>]+", text)):
            parsed = urlsplit(url.rstrip(".,;，。；"))
            origin = urlsplit(self.base_url)
            if parsed.scheme != "https" or parsed.username or parsed.password or parsed.query or parsed.fragment:
                raise SyncError("引用URL必须是无凭据/查询/片段的HTTPS地址")
            if parsed.netloc == origin.netloc:
                path = parsed.path
                issue = re.fullmatch(r"/issues/(\d+)", path)
                wiki = re.fullmatch(r"/projects/([^/]+)/wiki/([^/]+)", path)
                if issue:
                    self.get(f"/issues/{issue[1]}.json")
                elif wiki:
                    self.get(path + ".json")
                else:
                    raise SyncError("Redmine引用须指向实际问题或Wiki页")
            elif parsed.netloc == "github.com":
                match = re.fullmatch(r"/OwerA2Z/content-hub/blob/([^/]+)/(.+)", parsed.path)
                if not match:
                    raise SyncError("GitHub引用须指向本仓具体分支/提交中的文件")
                # 保留代码引用供人工查阅；同步不请求GitHub API，也不依赖GitHub Token。
            elif parsed.netloc == "git.52zhenliao.cn":
                match = re.fullmatch(r"/([^/]+)/([^/]+)/src/(branch|commit)/([^/]+)/(.+)", parsed.path)
                if not match:
                    raise SyncError("Gitea引用须指向具体分支/提交中的文件")
                # 保留代码引用供人工查阅；同步不再读取私有仓库，也不依赖Gitea Token。
            else:
                raise SyncError("自动同步暂只支持本服务问题/Wiki及既定代码仓库引用")

    def private_project(self, project_id):
        project = self.get(f"/projects/{project_id}.json?include=trackers").get("project", {})
        if project.get("id") != project_id or project.get("is_public") is not False:
            raise SyncError("目标项目不匹配或未证实为私有项目")
        return project


def marker(kind, value):
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,159}", value):
        raise SyncError("稳定任务/事件标识格式无效")
    return f"[{kind}: {value}]"


def hidden_marker(kind, value):
    """仅用于兼容曾写入的隐藏标记；新跟帖不再写入任何远端事件标识。"""
    return "<!-- " + marker(kind, value) + " -->"


def strip_event_markers(text, task_key):
    """删除末尾的内部事件元数据，兼容旧明文和隐藏注释，保留原业务文本的换行。"""
    pattern = (r"(?:\r?\n){1,2}(?:<!--[ \t]*)?\[(?:event_key|requirement_event): "
               + re.escape(task_key) + r":[A-Za-z0-9_.:-]+\](?:[ \t]*-->)?[ \t]*(?:\r?\n)?\Z")
    while True:
        cleaned = re.sub(pattern, "", text)
        if cleaned == text:
            return text
        text = cleaned


def digest(value):
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True).encode()).hexdigest()


def same_text(actual, expected):
    """Redmine保存文本时会转CRLF；仅统一换行，不忽略空白或其他正文差异。"""
    if isinstance(actual, str) and isinstance(expected, str):
        return actual.replace("\r\n", "\n") == expected.replace("\r\n", "\n")
    return actual == expected


def validate_tracking(fields, complete=False):
    """只接收排期/进度；未知排期可显式null，不把创建时间或更新时间伪装成计划日期。"""
    if not isinstance(fields, dict) or not fields or set(fields) - TRACKING_FIELDS:
        raise SyncError("排期载荷只能包含start_date、due_date、done_ratio")
    if complete and set(fields) != TRACKING_FIELDS:
        raise SyncError("新建问题须显式提供start_date、due_date和done_ratio；未知日期用null")
    for key in ("start_date", "due_date"):
        value = fields.get(key)
        if value is None:
            continue
        if not isinstance(value, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
            raise SyncError("日期须为YYYY-MM-DD或null")
        try:
            date.fromisoformat(value)
        except ValueError:
            raise SyncError("日期不是有效日历日期") from None
    if "done_ratio" in fields and (type(fields["done_ratio"]) is not int or not 0 <= fields["done_ratio"] <= 100):
        raise SyncError("进度须为0至100的整数")
    if fields.get("start_date") and fields.get("due_date") and fields["start_date"] > fields["due_date"]:
        raise SyncError("计划完成日期不能早于开始日期")


def markdown_headings(text):
    """仅转换正文中的Textile标题，保留换行以及围栏/缩进代码内的原始示例。"""
    result = []
    fence = None
    for line in text.splitlines(keepends=True):
        boundary = re.match(r"^ {0,3}(`{3,}|~{3,})(.*)$", line.rstrip("\r\n"))
        if fence:
            if boundary and boundary[1][0] == fence[0] and len(boundary[1]) >= len(fence) and not boundary[2].strip():
                fence = None
        elif boundary:
            fence = boundary[1]
        else:
            line = re.sub(r"^( {0,3})h([1-6])\.[ \t]+", lambda m: m[1] + "#" * int(m[2]) + " ", line)
        result.append(line)
    return "".join(result)


def validate_text(text, secret):
    if not isinstance(text, str) or not text.strip():
        raise SyncError("同步正文不能为空")
    if secret and secret in text:
        raise SyncError("正文包含认证信息，拒绝写入")
    if markdown_headings(text) != text:
        raise SyncError("本实例使用Markdown；请将h3.等Textile标题改为###等Markdown标题")
    # 远端已验证的仓库URL和Redmine版本库source:引用可以含docs/；只拒绝除此之外的本机路径。
    without_urls = re.sub(r"https://[^\s)\]>]+", "", text)
    if re.search(r"/Users/|file://|\.trellis/|(?<![\w/])(?<!source:)(?:hunter/)?docs/", without_urls):
        raise SyncError("正文含本地路径，请先改为经核验的远端引用")
    if re.search(r"(?i)(?:X-Redmine-API-Key|Authorization)\s*[:=]|(?:password|api_key)\s*=", text):
        raise SyncError("正文疑似含凭据，拒绝写入")


class Store:
    def __init__(self, repo):
        self.repo = Path(repo).resolve()
        self.directory = self.repo / ".redmine-sync/pending"

    def path(self, identity):
        return self.directory / (digest(identity) + ".json")

    def read(self, identity):
        path = self.path(identity)
        if not path.exists():
            return {}
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (ValueError, OSError):
            raise SyncError("同步检查点损坏，停止写入，不能当作首次执行") from None
        if not isinstance(data, dict) or data.get("identity") != identity:
            raise SyncError("同步检查点身份不匹配")
        return data

    def prepare(self, identity=None):
        probe = str(self.path(identity) if identity is not None else self.directory / "redmine-checkpoint.json")
        ignored = subprocess.run(["git", "check-ignore", "--quiet", probe], cwd=self.repo, capture_output=True)
        tracked = subprocess.run(["git", "ls-files", "--", ".redmine-sync"], cwd=self.repo, capture_output=True)
        if ignored.returncode != 0 or tracked.returncode != 0 or tracked.stdout.strip():
            raise SyncError(".redmine-sync未被Git忽略或已有跟踪文件，拒绝保存同步载荷")
        self.directory.mkdir(parents=True, exist_ok=True)
        os.chmod(self.directory.parent, 0o700)
        os.chmod(self.directory, 0o700)

    @contextmanager
    def locked(self, identity):
        self.prepare(identity)
        lock = self.path(identity).with_suffix(".lock")
        with lock.open("a") as stream:
            os.fchmod(stream.fileno(), 0o600)
            fcntl.flock(stream, fcntl.LOCK_EX)
            yield

    def save(self, identity, **values):
        data = dict(values, identity=identity)
        # 在同目录原子替换；写前状态也要落盘，进程崩溃不能触发下次盲目POST。
        fd, temporary = tempfile.mkstemp(dir=self.directory)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                os.fchmod(stream.fileno(), 0o600)
                json.dump(data, stream, ensure_ascii=False, indent=2)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, self.path(identity))
        finally:
            if os.path.exists(temporary):
                os.unlink(temporary)


class Sync:
    def __init__(self, client, store):
        self.client, self.store = client, store

    def find(self, project_id, task_key, expected_subject=None):
        token = marker("task_key", task_key)
        matches = []
        rows = self.client.pages("/issues.json", "issues", {
            "project_id": project_id, "subproject_id": "!*", "status_id": "*", "sort": "id:asc"})
        for row in rows:
            if row.get("project", {}).get("id") != project_id:
                raise SyncError("查询返回其他项目的问题，停止查重")
            custom_match = any(x.get("name") == "task_key" and x.get("value") == task_key for x in row.get("custom_fields", []))
            if token in (row.get("description") or "") or custom_match:
                matches.append(row)
            elif re.search(r"(?<![A-Za-z0-9_.:-])" + re.escape(task_key) + r"(?![A-Za-z0-9_.:-])",
                           (row.get("description") or "") + "\n" + (row.get("subject") or "")):
                raise SyncError("发现旧格式任务标识，请核对并显式绑定，禁止生成替代问题")
            elif expected_subject and row.get("subject") == expected_subject:
                raise SyncError("发现同标题但未绑定任务的问题，请先核对，不能直接生成重复问题")
        if len(matches) > 1:
            raise SyncError("同一项目存在多个相同task_key问题，需要人工合并判断")
        return matches[0] if matches else None

    def bound_issue(self, project_id, task_key, issue_id):
        issue = self.client.get(f"/issues/{issue_id}.json?include=journals").get("issue", {})
        if issue.get("id") != issue_id or issue.get("project", {}).get("id") != project_id:
            raise SyncError("问题身份或项目不匹配，拒绝写入")
        if marker("task_key", task_key) not in (issue.get("description") or "") and not any(
                x.get("name") == "task_key" and x.get("value") == task_key for x in issue.get("custom_fields", [])):
            raise SyncError("问题没有对应task_key，拒绝猜测绑定")
        return issue

    def export_description(self, project_id, task_key, issue_id, out_path):
        """只读：把远端现行描述写入新建的600本地文件，供人工合并后再update-issue；不输出正文到终端。"""
        self.client.private_project(project_id)
        issue = self.bound_issue(project_id, task_key, issue_id)
        text = (issue.get("description") or "").replace("\r\n", "\n")
        if self.client.api_key and self.client.api_key in text:
            raise SyncError("远端描述含认证信息，拒绝导出")
        out_path = Path(out_path)
        if out_path.exists():
            raise SyncError("导出文件已存在，拒绝覆盖")
        fd = os.open(out_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
        return {"issue_id": issue["id"], "updated_on": issue.get("updated_on"),
                "description_hash": digest(issue.get("description")), "description_out": str(out_path),
                "chars": len(text), "write": False}

    def ensure_issue(self, project_id, task_key, fields, apply=False):
        self.client.private_project(project_id)
        fields = dict(fields)
        allowed = {"subject", "description", "tracker_id", "assigned_to_id", "parent_issue_id"} | TRACKING_FIELDS
        if set(fields) - allowed:
            raise SyncError("建单载荷包含不允许字段；不自动覆盖状态或推断负责人")
        tracking = {key: fields[key] for key in TRACKING_FIELDS if key in fields}
        if tracking:
            validate_tracking(tracking)
        if not isinstance(fields.get("subject"), str) or not fields["subject"].strip() or len(fields["subject"]) > 255:
            raise SyncError("问题标题无效")
        validate_text(fields.get("description"), self.client.api_key)
        validate_text(fields["subject"], self.client.api_key)
        self.client.validate_links(fields["description"])
        token = marker("task_key", task_key)
        validate_text(token, self.client.api_key)
        if token not in fields["description"]:
            fields["description"] += "\n\n" + token
        fields["project_id"] = project_id
        identity = f"{self.client.base_url}|issue:{project_id}:{task_key}"
        with self.store.locked(identity) if apply else nullcontext():
            prior = self.store.read(identity)
            issue = self.find(project_id, task_key, fields["subject"])
            if issue:
                issue = self.bound_issue(project_id, task_key, issue["id"])
                statuses = self.client.get("/issue_statuses.json").get("issue_statuses", [])
                if issue.get("status", {}).get("id") not in {x.get("id") for x in statuses}:
                    raise SyncError("问题状态未在状态列表中核实")
                closed = {x["id"] for x in statuses if x.get("is_closed")}
                if issue.get("status", {}).get("id") in closed:
                    raise SyncError("对应问题已关闭，不自动重开或另建重复问题")
                if prior.get("issue_id") and prior["issue_id"] != issue["id"]:
                    raise SyncError("远端命中问题与已保存绑定冲突")
                original = (prior.get("payload") or {}).get("issue")
                if prior.get("state") in {"sending", "created_unverified"} and original:
                    self.verify_created(issue, original)
                if apply:
                    self.store.save(identity, state="verified", issue_id=issue["id"], payload_hash=digest(fields))
                return {"action": "reuse", "issue_id": issue["id"], "write": False}
            if prior and not (prior.get("state") == "rejected" and prior.get("http_status") == 422 and prior.get("payload_hash") != digest(fields)):
                raise SyncError("已有提交检查点但远端未找回，需核对，禁止重复建单")
            # 复用已有问题不覆盖排期；只有新建前要求调用方明确评估，避免再次静默遗漏。
            validate_tracking(tracking, complete=True)
            if not apply:
                return {"action": "create", "project_id": project_id, "task_key": task_key, "payload_hash": digest(fields), "write": False}
            project = self.client.private_project(project_id)
            if fields.get("tracker_id") not in {x["id"] for x in project.get("trackers", [])}:
                raise SyncError("tracker未在目标项目启用")
            # null明确表示暂不指派，不能省略后让项目默认负责人改变归属。
            if "assigned_to_id" not in fields:
                raise SyncError("必须显式指定负责人或null表示未指派")
            assignee = fields["assigned_to_id"]
            if assignee is not None:
                if type(assignee) is not int or assignee <= 0:
                    raise SyncError("负责人ID无效")
                user = self.client.get(f"/users/{assignee}.json").get("user", {})
                members = self.client.pages(f"/projects/{project_id}/memberships.json", "memberships")
                if user.get("id") != assignee or user.get("status") != 1 or not any(
                        x.get("user", {}).get("id") == assignee and x.get("roles") for x in members):
                    raise SyncError("负责人非有效项目成员；分组成员请先核实，不能猜测可指派资格")
            # 跨项目父子关系由服务器设置决定；先核实父问题可见、私有且未关闭。
            if "parent_issue_id" in fields:
                parent_id = fields["parent_issue_id"]
                if type(parent_id) is not int or parent_id <= 0:
                    raise SyncError("父问题ID无效")
                parent = self.client.get(f"/issues/{parent_id}.json").get("issue", {})
                if parent.get("id") != parent_id:
                    raise SyncError("父问题身份不匹配")
                self.client.private_project(parent.get("project", {}).get("id"))
                statuses = self.client.get("/issue_statuses.json").get("issue_statuses", [])
                if parent.get("status", {}).get("id") not in {x["id"] for x in statuses if not x.get("is_closed")}:
                    raise SyncError("父问题状态无效或已关闭")
            # 同设备锁不能替代远端查重；提交前再次扫描，缩小跨设备并发窗口。
            if self.find(project_id, task_key, fields["subject"]):
                raise SyncError("提交前发现远端已建单，请重新执行绑定流程")
            self.store.save(identity, state="sending", payload_hash=digest(fields), payload={"issue": fields})
            try:
                code, response = self.client.request("POST", "/issues.json", {"issue": fields})
            except ApiError as error:
                if error.status == 422:
                    self.store.save(identity, state="rejected", http_status=422, payload_hash=digest(fields), payload={"issue": fields})
                raise
            issue_id = response.get("issue", {}).get("id")
            if code != 201 or type(issue_id) is not int:
                raise SyncError("创建结果不确定，保留sending检查点，请先核对远端")
            self.store.save(identity, state="created_unverified", issue_id=issue_id, payload_hash=digest(fields), payload={"issue": fields})
            issue = self.bound_issue(project_id, task_key, issue_id)
            self.verify_created(issue, fields)
            self.store.save(identity, state="verified", issue_id=issue_id, payload_hash=digest(fields))
            return {"action": "created", "issue_id": issue_id, "write": True, "verified": True}

    @staticmethod
    def verify_created(issue, fields):
        for key, actual in [("subject", issue.get("subject")), ("description", issue.get("description")),
                            ("tracker_id", issue.get("tracker", {}).get("id")), ("assigned_to_id", issue.get("assigned_to", {}).get("id"))]:
            if not same_text(actual, fields[key]):
                raise SyncError("新问题回读字段不一致，保留检查点，不再建单")
        if "parent_issue_id" in fields and issue.get("parent", {}).get("id") != fields["parent_issue_id"]:
            raise SyncError("父子关系回读不一致，保留检查点，不再建单")
        if any(issue.get(key) != fields[key] for key in TRACKING_FIELDS if key in fields):
            raise SyncError("新问题日期/进度回读不一致，保留检查点，不再建单")

    def update_tracking(self, project_id, task_key, issue_id, event_key, fields, text, expected_updated_on, apply=False):
        """排期和进度独立更新：不顺带改正文/状态/负责人，超时先凭journal回读，禁止盲重放。"""
        self.client.private_project(project_id)
        validate_tracking(fields)
        validate_text(text, self.client.api_key)
        self.client.validate_links(text)
        token = marker("event_key", task_key + ":" + event_key)
        validate_text(token, self.client.api_key)
        if not expected_updated_on:
            raise SyncError("更新排期须提供实际读取的updated_on")
        payload = {"issue": dict(fields, notes=text)}
        identity = f"{self.client.base_url}|tracking:{project_id}:{issue_id}:{task_key}:{event_key}"
        with self.store.locked(identity) if apply else nullcontext():
            prior = self.store.read(identity)
            if prior and prior.get("payload_hash") != digest(payload):
                raise SyncError("同一排期事件载荷已改变，请使用新的事件标识")
            issue = self.bound_issue(project_id, task_key, issue_id)
            merged = {key: fields.get(key, issue.get(key)) for key in TRACKING_FIELDS}
            validate_tracking(merged)
            matches = self.recorded_notes(issue, task_key, token, prior, text)
            current_matches = all(issue.get(key) == value for key, value in fields.items())
            if matches:
                if not current_matches:
                    raise SyncError("原排期记录存在但字段已变化，停止回放旧值")
                if apply:
                    self.store.save(identity, state="verified", issue_id=issue_id, journal_id=matches[0]["id"], payload_hash=digest(payload))
                return {"action": "tracking_recorded", "issue_id": issue_id, "write": False, "verified": True}
            if prior and (prior.get("state") != "unchanged" or not current_matches):
                raise SyncError("排期写入结果未找回，保留检查点，不盲重试")
            if current_matches:
                if apply:
                    self.store.save(identity, state="unchanged", issue_id=issue_id, payload_hash=digest(payload))
                return {"action": "tracking_unchanged", "issue_id": issue_id, "write": False, "verified": True}
            if issue.get("updated_on") != expected_updated_on:
                raise SyncError("问题已变化，请重新读取日期和进度")
            # 只发送本次有意改变的字段，保留他人已维护的其他排期字段。
            changes = {key: value for key, value in fields.items() if issue.get(key) != value}
            if not apply:
                return {"action": "update_tracking", "issue_id": issue_id, "changes": changes, "write": False}
            latest = self.bound_issue(project_id, task_key, issue_id)
            if latest.get("updated_on") != expected_updated_on or any(latest.get(key) != issue.get(key) for key in TRACKING_FIELDS):
                raise SyncError("写入前发生并发修改，停止覆盖排期")
            backup = {key: latest.get(key) for key in TRACKING_FIELDS | {"updated_on", "status", "assigned_to"}}
            self.store.save(identity, state="sending", issue_id=issue_id, payload_hash=digest(payload), backup=backup, payload=payload)
            self.client.request("PUT", f"/issues/{issue_id}.json", {"issue": dict(changes, notes=text)})
            actual = self.bound_issue(project_id, task_key, issue_id)
            matched = self.recorded_notes(actual, task_key, token, {}, text)
            if not all(actual.get(key) == value for key, value in fields.items()) or len(matched) != 1:
                raise SyncError("日期/进度回读不一致，可能受父子汇总或工作流限制，保留检查点")
            if actual.get("status") != latest.get("status") or actual.get("assigned_to") != latest.get("assigned_to"):
                raise SyncError("状态或负责人出现非预期变化，保留检查点核实")
            self.store.save(identity, state="verified", issue_id=issue_id, journal_id=matched[0]["id"], payload_hash=digest(payload), backup=backup)
            return {"action": "tracking_updated", "issue_id": issue_id, "fields": fields, "write": True, "verified": True}

    def assign_issue(self, project_id, task_key, issue_id, assigned_to_id, expected_updated_on, apply=False):
        """独立更新问题负责人：不改正文/状态/排期，写前核对成员与并发时间戳，写后回读。"""
        self.client.private_project(project_id)
        if assigned_to_id is not None and (type(assigned_to_id) is not int or assigned_to_id <= 0):
            raise SyncError("负责人ID无效")
        if not expected_updated_on:
            raise SyncError("更新负责人须提供实际读取的updated_on")
        if assigned_to_id is not None:
            user = self.client.get(f"/users/{assigned_to_id}.json").get("user", {})
            members = self.client.pages(f"/projects/{project_id}/memberships.json", "memberships")
            if user.get("id") != assigned_to_id or user.get("status") != 1 or not any(
                    x.get("user", {}).get("id") == assigned_to_id and x.get("roles") for x in members):
                raise SyncError("负责人非有效项目成员；分组成员请先核实，不能猜测可指派资格")
        identity = f"{self.client.base_url}|assign:{project_id}:{issue_id}:{task_key}:{assigned_to_id}"
        with self.store.locked(identity) if apply else nullcontext():
            prior = self.store.read(identity)
            issue = self.bound_issue(project_id, task_key, issue_id)
            statuses = self.client.get("/issue_statuses.json").get("issue_statuses", [])
            status = next((x for x in statuses if x.get("id") == issue.get("status", {}).get("id")), None)
            if not status or status.get("is_closed"):
                raise SyncError("问题状态未核实或已关闭，禁止修改负责人")
            current = (issue.get("assigned_to") or {}).get("id")
            if current == assigned_to_id:
                if apply and prior.get("state") == "sending":
                    self.store.save(identity, state="verified", issue_id=issue_id,
                                    from_assigned_to_id=prior.get("from_assigned_to_id"), to_assigned_to_id=assigned_to_id)
                return {"action": "assignee_unchanged", "issue_id": issue_id, "assigned_to_id": current, "write": False}
            if prior and prior.get("state") == "sending":
                raise SyncError("负责人更新结果未确认，保留检查点，禁止盲目重放")
            if issue.get("updated_on") != expected_updated_on:
                raise SyncError("问题已变化，请重新读取后再更新负责人")
            if not apply:
                return {"action": "assign_issue", "issue_id": issue_id,
                        "from_assigned_to_id": current, "to_assigned_to_id": assigned_to_id, "write": False}
            latest = self.bound_issue(project_id, task_key, issue_id)
            if latest.get("updated_on") != expected_updated_on or (latest.get("assigned_to") or {}).get("id") != current:
                raise SyncError("写入前发生并发修改，停止覆盖负责人")
            backup = {"assigned_to": latest.get("assigned_to"), "status": latest.get("status"),
                      "updated_on": latest.get("updated_on"), "description_hash": digest(latest.get("description"))}
            payload = {"issue": {"assigned_to_id": "" if assigned_to_id is None else assigned_to_id}}
            self.store.save(identity, state="sending", issue_id=issue_id,
                            from_assigned_to_id=current, to_assigned_to_id=assigned_to_id, backup=backup, payload=payload)
            self.client.request("PUT", f"/issues/{issue_id}.json", payload)
            actual = self.bound_issue(project_id, task_key, issue_id)
            if (actual.get("assigned_to") or {}).get("id") != assigned_to_id:
                raise SyncError("负责人写后回读不一致，保留检查点")
            if actual.get("status") != latest.get("status") or not same_text(actual.get("description"), latest.get("description")):
                raise SyncError("状态或正文出现非预期变化，保留检查点核实")
            self.store.save(identity, state="verified", issue_id=issue_id,
                            from_assigned_to_id=current, to_assigned_to_id=assigned_to_id, backup=backup)
            return {"action": "assignee_updated", "issue_id": issue_id,
                    "from_assigned_to_id": current, "to_assigned_to_id": assigned_to_id, "write": True, "verified": True}

    def note(self, project_id, task_key, issue_id, event_key, text, apply=False):
        self.client.private_project(project_id)
        validate_text(text, self.client.api_key)
        self.client.validate_links(text)
        token = marker("event_key", task_key + ":" + event_key)
        legacy_notes = text + "\n\n" + token
        hidden_notes = text + "\n\n" + hidden_marker("event_key", task_key + ":" + event_key)
        notes = text
        validate_text(notes, self.client.api_key)
        identity = f"{self.client.base_url}|note:{project_id}:{issue_id}:{task_key}:{event_key}"
        with self.store.locked(identity) if apply else nullcontext():
            prior = self.store.read(identity)
            if prior and prior.get("payload_hash") not in {digest(notes), digest(legacy_notes), digest(hidden_notes)}:
                raise SyncError("同一事件标识载荷已改变，请使用独立新事件标识")
            issue = self.bound_issue(project_id, task_key, issue_id)
            existing = self.recorded_notes(issue, task_key, token, prior, notes)
            if existing:
                # 兼容尚未清理的旧可见标记；旧事件重放不能变成一条新跟帖。
                if any(not same_text(strip_event_markers(x.get("notes") or "", task_key), notes) for x in existing):
                    raise SyncError("远端同事件备注内容不同，停止覆盖")
                if apply:
                    self.store.save(identity, state="verified", issue_id=issue_id, journal_id=existing[0].get("id"), payload_hash=digest(notes))
                return {"action": "note_exists", "issue_id": issue_id, "write": False}
            if prior:
                raise SyncError("备注结果尚未找回，禁止盲目重复追加")
            if not apply:
                return {"action": "append_note", "issue_id": issue_id, "payload_hash": digest(notes), "write": False}
            self.store.save(identity, state="sending", issue_id=issue_id, payload_hash=digest(notes), payload={"issue": {"notes": notes}})
            self.client.request("PUT", f"/issues/{issue_id}.json", {"issue": {"notes": notes}})
            verified = self.bound_issue(project_id, task_key, issue_id)
            matched = [x for x in verified.get("journals", []) if same_text(x.get("notes"), notes)]
            if len(matched) != 1:
                raise SyncError("备注写后回读未命中，保留检查点")
            self.store.save(identity, state="verified", issue_id=issue_id, journal_id=matched[0].get("id"), payload_hash=digest(notes))
            return {"action": "note_added", "issue_id": issue_id, "write": True, "verified": True}

    @staticmethod
    def recorded_notes(issue, task_key, token, prior, notes):
        """优先使用旧标记/本地journal_id；换设备时仅按唯一正文找回，歧义时停止写入。"""
        journals = issue.get("journals", [])
        found = [j for j in journals if token in (j.get("notes") or "")]
        if not found and prior.get("journal_id"):
            found = [j for j in journals if j.get("id") == prior["journal_id"]]
            if not found:
                raise SyncError("本地关联的跟帖已不存在，停止重复提交")
        if not found:
            found = [j for j in journals if same_text(strip_event_markers(j.get("notes") or "", task_key), notes)]
        if len(found) > 1:
            raise SyncError("匹配到多条相同跟帖，需核实原journal_id，停止追加")
        return found

    def format_note(self, project_id, task_key, issue_id, event_key, apply=False, event_kind="event_key"):
        """按本地journal_id或旧事件标记原位修正标题，不产生新跟帖。"""
        self.client.private_project(project_id)
        if event_kind not in {"event_key", "requirement_event"}:
            raise SyncError("不支持的跟帖事件种类")
        token = marker(event_kind, task_key + ":" + event_key)
        category = "note" if event_kind == "event_key" else "change"
        note_identity = f"{self.client.base_url}|{category}:{project_id}:{issue_id}:{task_key}:{event_key}"
        identity = note_identity + ":markdown-headings"
        with self.store.locked(note_identity) if apply else nullcontext():
            issue = self.bound_issue(project_id, task_key, issue_id)
            matches = [j for j in issue.get("journals", []) if token in (j.get("notes") or "")]
            if not matches:
                mapped = self.store.read(note_identity).get("journal_id")
                matches = [j for j in issue.get("journals", []) if mapped and j.get("id") == mapped]
            if len(matches) != 1 or type(matches[0].get("id")) is not int:
                raise SyncError("没有找到唯一的原事件跟帖，停止格式修正")
            journal = matches[0]
            original = journal["notes"]
            notes = markdown_headings(original)
            validate_text(notes, self.client.api_key)
            prior = self.store.read(identity)
            if same_text(original, notes):
                if apply and prior.get("state") == "sending":
                    if not same_text(original, prior.get("notes")) or journal["id"] != prior.get("journal_id"):
                        raise SyncError("原跟帖已被其他操作修改，需重新核实")
                    recovered = {k: v for k, v in prior.items() if k != "identity"}
                    self.store.save(identity, **dict(recovered, state="verified"))
                    if event_kind == "event_key":
                        self.store.save(note_identity, state="verified", issue_id=issue_id, journal_id=journal["id"], payload_hash=digest(original.replace("\r\n", "\n")))
                return {"action": "note_format_unchanged", "issue_id": issue_id, "journal_id": journal["id"], "write": False}
            if prior:
                raise SyncError("格式修正已有检查点但远端未匹配，禁止盲目重写")
            self.client.validate_links(notes)
            if not apply:
                return {"action": "format_note", "issue_id": issue_id, "journal_id": journal["id"], "payload_hash": digest(notes), "write": False}
            # API没有原子版本条件；写前再读同一journal，拒绝覆盖期间发生的人工编辑。
            latest = self.bound_issue(project_id, task_key, issue_id)
            current = next((j for j in latest.get("journals", []) if j.get("id") == journal["id"]), {})
            if not same_text(current.get("notes"), original):
                raise SyncError("原跟帖在预检期间发生变化，停止写入")
            checkpoint = {"state": "sending", "issue_id": issue_id, "journal_id": journal["id"],
                          "backup": original, "notes": notes, "payload_hash": digest(notes)}
            self.store.save(identity, **checkpoint)
            self.client.request("PUT", f"/journals/{journal['id']}.json", {"journal": {"notes": notes}})
            verified = self.bound_issue(project_id, task_key, issue_id)
            if not any(j.get("id") == journal["id"] and same_text(j.get("notes"), notes) for j in verified.get("journals", [])):
                raise SyncError("跟帖格式写后回读不一致，保留检查点")
            self.store.save(identity, **dict(checkpoint, state="verified"))
            # 远端可能转成CRLF；按本地Markdown文件的LF校准原事件摘要，避免重放时重复追加。
            if event_kind == "event_key":
                self.store.save(note_identity, state="verified", issue_id=issue_id, journal_id=journal["id"], payload_hash=digest(notes.replace("\r\n", "\n")))
            return {"action": "note_formatted", "issue_id": issue_id, "journal_id": journal["id"], "write": True, "verified": True}

    def format_description(self, project_id, task_key, issue_id, apply=False):
        """仅修正顶部描述的标题格式，不生成业务跟帖或改动需求内容。"""
        self.client.private_project(project_id)
        identity = f"{self.client.base_url}|description-format:{project_id}:{issue_id}:{task_key}"
        with self.store.locked(identity) if apply else nullcontext():
            issue = self.bound_issue(project_id, task_key, issue_id)
            original = issue.get("description") or ""
            description = markdown_headings(original)
            validate_text(description, self.client.api_key)
            prior = self.store.read(identity)
            if description == original:
                if apply and prior.get("state") == "sending":
                    if not same_text(original, prior.get("description")):
                        raise SyncError("描述与上次格式修正结果不符，停止重写")
                    self.store.save(identity, **dict({k: v for k, v in prior.items() if k != "identity"}, state="verified"))
                return {"action": "description_format_unchanged", "issue_id": issue_id, "write": False}
            if prior:
                raise SyncError("描述格式已有检查点但结果未匹配，停止重写")
            if not apply:
                return {"action": "format_description", "issue_id": issue_id, "payload_hash": digest(description), "write": False}
            latest = self.bound_issue(project_id, task_key, issue_id)
            if latest.get("updated_on") != issue.get("updated_on") or not same_text(latest.get("description"), original):
                raise SyncError("描述在预检期间发生变化，停止覆盖")
            checkpoint = {"state": "sending", "issue_id": issue_id, "backup": original, "description": description}
            self.store.save(identity, **checkpoint)
            self.client.request("PUT", f"/issues/{issue_id}.json", {"issue": {"description": description}})
            actual = self.bound_issue(project_id, task_key, issue_id)
            if not same_text(actual.get("description"), description) or actual.get("status") != issue.get("status") or actual.get("assigned_to") != issue.get("assigned_to"):
                raise SyncError("描述格式写后回读不一致，保留检查点")
            self.store.save(identity, **dict(checkpoint, state="verified"))
            return {"action": "description_formatted", "issue_id": issue_id, "write": True, "verified": True}

    def clean_note_keys(self, project_id, task_key, issue_id, apply=False):
        """从远端正文彻底删除标识，以原journal_id和本地检查点保留事件关联。"""
        self.client.private_project(project_id)
        identity = f"{self.client.base_url}|clean-note-keys:{project_id}:{issue_id}:{task_key}"
        with self.store.locked(identity) if apply else nullcontext():
            issue = self.bound_issue(project_id, task_key, issue_id)
            prior = self.store.read(identity)
            targets = prior.get("targets")
            if targets is None:
                targets = []
                for journal in issue.get("journals", []):
                    original = journal.get("notes") or ""
                    notes = strip_event_markers(original, task_key)
                    if original == notes:
                        continue
                    validate_text(notes, self.client.api_key)
                    if self.client.api_key and self.client.api_key in original:
                        raise SyncError("旧正文含认证信息，拒绝保存清理备份")
                    event = re.search(r"\[(event_key|requirement_event): " + re.escape(task_key) + r":([A-Za-z0-9_.:-]+)\]", original)
                    targets.append({"journal_id": journal["id"], "backup": original, "notes": notes,
                                    "kind": event[1], "event_key": event[2], "state": "pending"})
            if not apply:
                return {"action": "clean_note_keys", "issue_id": issue_id, "count": len(targets),
                        "journal_ids": [x["journal_id"] for x in targets], "write": False}
            self.store.save(identity, state="prepared", issue_id=issue_id, targets=targets)
            writes = 0
            for target in targets:
                current = next((j for j in issue.get("journals", []) if j.get("id") == target["journal_id"]), {})
                if not same_text(current.get("notes"), target["notes"]):
                    if target["state"] != "pending" or not same_text(current.get("notes"), target["backup"]):
                        raise SyncError("原跟帖已变化或上次写入结果未确认，停止清理，不盲目重写")
                    target["state"] = "sending"
                    self.store.save(identity, state="sending", issue_id=issue_id, targets=targets)
                    self.client.request("PUT", f"/journals/{target['journal_id']}.json", {"journal": {"notes": target["notes"]}})
                    # 上一次写后GET也是下一条的写前快照；每条都检查原文并回读，不并行修改。
                    issue = self.bound_issue(project_id, task_key, issue_id)
                    current = next((j for j in issue.get("journals", []) if j.get("id") == target["journal_id"]), {})
                    if not same_text(current.get("notes"), target["notes"]):
                        raise SyncError("标识清理写后回读不一致，保留检查点")
                    writes += 1
                target["state"] = "verified"
                category = "note" if target["kind"] == "event_key" else "change"
                event_identity = f"{self.client.base_url}|{category}:{project_id}:{issue_id}:{task_key}:{target['event_key']}"
                event_prior = {k: v for k, v in self.store.read(event_identity).items() if k != "identity"}
                event_prior.update(state="verified", issue_id=issue_id, journal_id=target["journal_id"],
                                   journal_body_hash=digest(target["notes"].replace("\r\n", "\n")))
                if category == "note":
                    event_prior["payload_hash"] = event_prior["journal_body_hash"]
                self.store.save(event_identity, **event_prior)
                self.store.save(identity, state="sending", issue_id=issue_id, targets=targets)
            self.store.save(identity, state="verified", issue_id=issue_id, targets=targets)
            return {"action": "note_keys_removed", "issue_id": issue_id, "count": len(targets), "writes": writes,
                    "write": writes > 0, "verified": True}

    def update_issue(self, project_id, task_key, issue_id, event_key, description, change_note, expected_updated_on, apply=False):
        """一项已确认需求变更：同次PUT更新现行正文并追加历史，不修改状态/负责人。"""
        self.client.private_project(project_id)
        validate_text(description, self.client.api_key)
        validate_text(change_note, self.client.api_key)
        task_token = marker("task_key", task_key)
        if task_token not in description:
            description += "\n\n" + task_token
        legacy_notes = change_note + "\n\n" + marker("requirement_event", task_key + ":" + event_key)
        hidden_notes = change_note + "\n\n" + hidden_marker("requirement_event", task_key + ":" + event_key)
        notes = change_note
        validate_text(description, self.client.api_key)
        validate_text(notes, self.client.api_key)
        self.client.validate_links(description)
        self.client.validate_links(notes)
        if not expected_updated_on:
            raise SyncError("更新需求必须提供实际读取的updated_on")
        identity = f"{self.client.base_url}|change:{project_id}:{issue_id}:{task_key}:{event_key}"
        payload = {"issue": {"description": description, "notes": notes}}
        with self.store.locked(identity) if apply else nullcontext():
            prior = self.store.read(identity)
            legacy_payload = {"issue": {"description": description, "notes": legacy_notes}}
            hidden_payload = {"issue": {"description": description, "notes": hidden_notes}}
            restored_body = prior.get("payload_hash") is None and prior.get("journal_body_hash") == digest(notes.replace("\r\n", "\n"))
            if prior and not restored_body and prior.get("payload_hash") not in {digest(payload), digest(legacy_payload), digest(hidden_payload)}:
                raise SyncError("同一需求变更标识载荷已改变，请使用新的事件标识")
            issue = self.bound_issue(project_id, task_key, issue_id)
            event_token = marker("requirement_event", task_key + ":" + event_key)
            recorded = self.recorded_notes(issue, task_key, event_token, prior, notes)
            if recorded:
                if any(not same_text(strip_event_markers(x.get("notes") or "", task_key), notes) for x in recorded):
                    raise SyncError("远端同一需求变更的备注不同，停止写入")
                if not prior and event_token not in (recorded[0].get("notes") or "") and not same_text(issue.get("description"), description):
                    raise SyncError("没有原事件关联且需求正文不匹配，不能仅凭同文跟帖认定变更已完成")
                # 变更可能已成功后又有人继续编辑；不能把旧版本正文重新写回去。
                if apply:
                    self.store.save(identity, state="verified", issue_id=issue_id, journal_id=recorded[0].get("id"), payload_hash=digest(payload))
                return {"action": "change_recorded", "issue_id": issue_id,
                        "current_description_matches": same_text(issue.get("description"), description), "write": False}
            if prior:
                raise SyncError("需求变更结果未找回，保留检查点，不盲目覆盖或重复追加")
            statuses = self.client.get("/issue_statuses.json").get("issue_statuses", [])
            status = next((x for x in statuses if x.get("id") == issue.get("status", {}).get("id")), None)
            if not status or status.get("is_closed"):
                raise SyncError("问题状态未核实或已关闭；后续新需求需另建关联问题")
            if issue.get("updated_on") != expected_updated_on:
                raise SyncError("问题已被修改，请读取最新正文并重新合并")
            if same_text(issue.get("description"), description):
                raise SyncError("正文没有变化；仅记录过程请使用note，不伪造需求变更")
            if not apply:
                return {"action": "update_requirement", "issue_id": issue_id, "expected_updated_on": expected_updated_on,
                        "payload_hash": digest(payload), "write": False}
            latest = self.bound_issue(project_id, task_key, issue_id)
            if latest.get("updated_on") != expected_updated_on or latest.get("description") != issue.get("description"):
                raise SyncError("写入前发生并发修改，停止覆盖，请重新合并")
            backup = {key: latest.get(key) for key in ("description", "updated_on", "subject", "status", "assigned_to")}
            if self.client.api_key and self.client.api_key in json.dumps(backup, ensure_ascii=False):
                raise SyncError("旧问题正文含认证信息，拒绝保存检查点")
            self.store.save(identity, state="sending", issue_id=issue_id, payload_hash=digest(payload), backup=backup, payload=payload)
            self.client.request("PUT", f"/issues/{issue_id}.json", payload)
            actual = self.bound_issue(project_id, task_key, issue_id)
            if not same_text(actual.get("description"), description) or not any(same_text(x.get("notes"), notes) for x in actual.get("journals", [])):
                raise SyncError("需求正文/变更记录回读不一致，保留检查点")
            matched = self.recorded_notes(actual, task_key, event_token, {}, notes)
            self.store.save(identity, state="verified", issue_id=issue_id, journal_id=matched[0].get("id"), payload_hash=digest(payload), backup=backup)
            return {"action": "requirement_updated", "issue_id": issue_id, "write": True, "verified": True}

    def wiki(self, project_id, title, text, base_version, comments, apply=False):
        project = self.client.private_project(project_id)
        validate_text(text, self.client.api_key)
        self.client.validate_links(text)
        validate_text(comments, self.client.api_key)
        validate_text(title, self.client.api_key)
        if not title.strip() or "/" in title:
            raise SyncError("Wiki标题无效")
        path = f"/projects/{quote(project['identifier'], safe='')}/wiki/{quote(title, safe='')}.json"
        identity = f"{self.client.base_url}|wiki:{project_id}:{title}"
        with self.store.locked(identity) if apply else nullcontext():
            prior = self.store.read(identity)
            try:
                page = self.client.get(path)["wiki_page"]
            except ApiError as error:
                if error.status != 404:
                    raise
                page = None
            if page and same_text(page.get("text"), text):
                if apply:
                    self.store.save(identity, state="verified", version=page["version"], payload_hash=digest(text))
                return {"action": "wiki_unchanged", "version": page["version"], "write": False}
            if prior and prior.get("state") not in {"verified", "conflict"}:
                raise SyncError("Wiki存在未确认写入，先核对远端版本，不覆盖重试")
            if page is None and base_version != 0:
                raise SyncError("Wiki不存在；明确传入base-version=0才可新建")
            if page and page.get("version") != base_version:
                raise SyncError("Wiki基础版本已变化，请读取并合并后再提交")
            update = {"text": text, "comments": comments}
            if page:
                update["version"] = page["version"]
                update["parent_title"] = (page.get("parent") or {}).get("title", "")
            if not apply:
                return {"action": "update_wiki" if page else "create_wiki", "base_version": base_version, "payload_hash": digest(text), "write": False}
            if page and self.client.api_key and self.client.api_key in json.dumps(page, ensure_ascii=False):
                raise SyncError("旧Wiki正文含认证信息，拒绝保存到检查点")
            self.store.save(identity, state="sending", payload_hash=digest(text), backup=page, payload={"wiki_page": update})
            try:
                self.client.request("PUT", path, {"wiki_page": update})
            except ApiError as error:
                if error.status == 409:
                    self.store.save(identity, state="conflict", payload_hash=digest(text), backup=page)
                raise
            actual = self.client.get(path).get("wiki_page", {})
            if not same_text(actual.get("text"), text) or (page and (actual.get("parent") or {}).get("title", "") != update["parent_title"]):
                raise SyncError("Wiki正文/父级回读不一致，保留检查点")
            if type(actual.get("version")) is not int or actual["version"] != base_version + 1:
                raise SyncError("Wiki版本回读不一致，保留检查点")
            self.store.save(identity, state="verified", version=actual["version"], payload_hash=digest(text), backup=page)
            return {"action": "wiki_updated", "version": actual["version"], "write": True, "verified": True}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", type=Path, default=Path.cwd(), help="保存安全检查点的实际Git仓库")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("check")
    for command in ["find", "ensure-issue", "note", "format-note", "format-description", "clean-note-keys", "inspect-issue", "update-issue", "update-tracking", "assign-issue", "wiki"]:
        sub = commands.add_parser(command)
        sub.add_argument("--project-id", type=int, required=True)
        if command != "wiki":
            sub.add_argument("--task-key", required=True)
        if command not in {"find", "inspect-issue"}:
            sub.add_argument("--apply", action="store_true", help="实际写入；默认只读预览")
        if command == "ensure-issue":
            sub.add_argument("--payload-file", type=Path, required=True, help="JSON：subject/description/tracker_id/assigned_to_id")
        if command in {"note", "format-note", "format-description", "clean-note-keys", "update-issue", "update-tracking", "assign-issue", "inspect-issue"}:
            sub.add_argument("--issue-id", type=int, required=True)
        if command == "assign-issue":
            sub.add_argument("--assigned-to-id", required=True, help="目标负责人ID（正整数）或null")
            sub.add_argument("--expected-updated-on", required=True)
        if command == "inspect-issue":
            sub.add_argument("--journal-formats", action="store_true", help="只读列出需修正标题的跟帖标识，不输出正文")
            sub.add_argument("--visible-event-keys", action="store_true", help="只读列出远端正文残留的事件标识，包含旧隐藏注释")
            sub.add_argument("--description-out", type=Path, help="只读：把现行描述写入新建的本地600文件（不覆盖、不打印正文），用于合并需求变更")
        if command == "update-issue":
            sub.add_argument("--description-file", type=Path, required=True)
            sub.add_argument("--change-file", type=Path, required=True, help="改动前后、原因、范围/接口/验收影响")
            sub.add_argument("--event-key", required=True)
            sub.add_argument("--expected-updated-on", required=True)
        if command == "update-tracking":
            sub.add_argument("--fields-file", type=Path, required=True, help="JSON：仅start_date/due_date/done_ratio")
            sub.add_argument("--text-file", type=Path, required=True, help="排期/进度依据及剩余工作，估算须注明")
            sub.add_argument("--event-key", required=True)
            sub.add_argument("--expected-updated-on", required=True)
        if command == "note":
            sub.add_argument("--event-key", required=True)
            sub.add_argument("--text-file", type=Path, required=True)
        if command == "format-note":
            sub.add_argument("--event-key", required=True)
            sub.add_argument("--event-kind", choices=["event_key", "requirement_event"], default="event_key")
        if command == "wiki":
            sub.add_argument("--title", required=True)
            sub.add_argument("--text-file", type=Path, required=True)
            sub.add_argument("--base-version", type=int, required=True, help="合并所依据版本，0表示明确新建")
            sub.add_argument("--comments", required=True)
    args = parser.parse_args(argv)
    try:
        config = load_config()
        client = Client(config.get("REDMINE_BASE_URL", "https://redmine.20180801.xyz"), config["REDMINE_API_KEY"])
        sync = Sync(client, Store(args.repo))
        if args.command == "check":
            user = client.get("/users/current.json").get("user", {})
            projects = client.pages("/projects.json", "projects")
            trackers = client.get("/trackers.json").get("trackers", [])
            statuses = client.get("/issue_statuses.json").get("issue_statuses", [])
            if type(user.get("id")) is not int:
                raise SyncError("未能核实当前认证用户")
            result = {"user_id": user["id"], "projects": [{k: x.get(k) for k in ("id", "identifier", "is_public")} for x in projects],
                      "trackers": [{k: x.get(k) for k in ("id", "name")} for x in trackers],
                      "statuses": [{k: x.get(k) for k in ("id", "name", "is_closed")} for x in statuses],
                      "read_verified": True, "write_verified": False}
        elif args.command == "find":
            client.private_project(args.project_id)
            issue = sync.find(args.project_id, args.task_key)
            result = {"issue_id": issue["id"] if issue else None, "write": False}
        elif args.command == "ensure-issue":
            result = sync.ensure_issue(args.project_id, args.task_key, json.loads(args.payload_file.read_text(encoding="utf-8")), args.apply)
        elif args.command == "inspect-issue" and args.description_out:
            result = sync.export_description(args.project_id, args.task_key, args.issue_id, args.description_out)
        elif args.command == "inspect-issue":
            client.private_project(args.project_id)
            issue = sync.bound_issue(args.project_id, args.task_key, args.issue_id)
            result = {"issue_id": issue["id"], "updated_on": issue.get("updated_on"),
                      "description_hash": digest(issue.get("description")), "status": issue.get("status"),
                      "tracking": {key: issue.get(key) for key in sorted(TRACKING_FIELDS)},
                      "assigned_to_id": issue.get("assigned_to", {}).get("id"), "write": False}
            if args.journal_formats:
                result["journal_formats"] = []
                for journal in issue.get("journals", []):
                    notes = journal.get("notes") or ""
                    if markdown_headings(notes) == notes:
                        continue
                    event = re.search(r"\[event_key: " + re.escape(args.task_key) + r":([A-Za-z0-9_.:-]+)\]", notes)
                    result["journal_formats"].append({"journal_id": journal.get("id"),
                        "event_key": event[1] if event else None, "author_id": journal.get("user", {}).get("id")})
            if args.visible_event_keys:
                result["visible_event_keys"] = []
                for journal in issue.get("journals", []):
                    notes = journal.get("notes") or ""
                    if strip_event_markers(notes, args.task_key) == notes:
                        continue
                    event = re.search(r"\[(event_key|requirement_event): " + re.escape(args.task_key) + r":([A-Za-z0-9_.:-]+)\]", notes)
                    if event:
                        result["visible_event_keys"].append({"journal_id": journal.get("id"), "event_kind": event[1],
                            "event_key": event[2], "author_id": journal.get("user", {}).get("id")})
        elif args.command == "update-tracking":
            result = sync.update_tracking(args.project_id, args.task_key, args.issue_id, args.event_key,
                                          json.loads(args.fields_file.read_text(encoding="utf-8")), args.text_file.read_text(encoding="utf-8"),
                                          args.expected_updated_on, args.apply)
        elif args.command == "assign-issue":
            target_assignee = None if args.assigned_to_id == "null" else int(args.assigned_to_id)
            result = sync.assign_issue(args.project_id, args.task_key, args.issue_id, target_assignee, args.expected_updated_on, args.apply)
        elif args.command == "update-issue":
            result = sync.update_issue(args.project_id, args.task_key, args.issue_id, args.event_key,
                                       args.description_file.read_text(encoding="utf-8"), args.change_file.read_text(encoding="utf-8"),
                                       args.expected_updated_on, args.apply)
        elif args.command == "note":
            result = sync.note(args.project_id, args.task_key, args.issue_id, args.event_key, args.text_file.read_text(encoding="utf-8"), args.apply)
        elif args.command == "format-note":
            result = sync.format_note(args.project_id, args.task_key, args.issue_id, args.event_key, args.apply, args.event_kind)
        elif args.command == "clean-note-keys":
            result = sync.clean_note_keys(args.project_id, args.task_key, args.issue_id, args.apply)
        elif args.command == "format-description":
            result = sync.format_description(args.project_id, args.task_key, args.issue_id, args.apply)
        else:
            result = sync.wiki(args.project_id, args.title, args.text_file.read_text(encoding="utf-8"), args.base_version, args.comments, args.apply)
        print(json.dumps(result, ensure_ascii=False))
        return 0
    except (SyncError, OSError, ValueError, KeyError, TypeError) as error:
        # 不输出底层异常的URL、正文或配置内容；可识别的受控异常单独打印。
        print(str(error) if isinstance(error, SyncError) else "本地输入/配置格式或权限无效", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
