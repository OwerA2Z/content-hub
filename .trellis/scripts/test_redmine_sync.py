"""统一同步入口离线回归；仅使用内存API和临时Git仓，不创建真实问题或Wiki。"""
import io
import json
import os
from pathlib import Path
import subprocess
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlsplit

from redmine_sync import ApiError, Client, Store, Sync, SyncError, USER_AGENT, load_config, marker, same_text, markdown_headings, validate_text, hidden_marker, digest, strip_event_markers, validate_tracking

BASE = "https://redmine.example.test"
KEY = "test-only-api-key"
TASK = "solo-live-room-integration"


class Response:
    def __init__(self, data=None, status=200):
        self.status = status
        self.raw = b"" if data is None else json.dumps(data).encode()
    def __enter__(self): return self
    def __exit__(self, *args): return False
    def read(self): return self.raw


class API:
    def __init__(self):
        self.issues = {}
        self.pagesize = 1
        self.calls = []
        self.fail_post = None
        self.fail_note = False
        self.fail_format = False
        self.ignore_tracking = False
        self.wiki_page = {"title": "规则", "text": "old", "version": 8, "parent": {"title": "父页"}}
        self.wiki_conflict = False
        self.failed_reads = set()

    def issue(self, identity, key=TASK, closed=False, description=None):
        self.issues[identity] = {"id": identity, "project": {"id": 5}, "subject": "测试需求",
            "description": description if description is not None else marker("task_key", key),
            "status": {"id": 5 if closed else 1}, "tracker": {"id": 2}, "assigned_to": {"id": 7}, "journals": [], "updated_on": "2026-10-29T08:00:00Z"}
        return self.issues[identity]

    def __call__(self, request, timeout):
        method = request.get_method(); parsed = urlsplit(request.full_url)
        path = parsed.path; query = parse_qs(parsed.query)
        body = json.loads(request.data) if request.data else None
        self.calls.append((method, path, body, dict(request.header_items())))
        if path in self.failed_reads:
            raise HTTPError(request.full_url, 403, KEY, {}, io.BytesIO(KEY.encode()))
        if path == "/users/current.json": return Response({"user": {"id": 7}})
        if path == "/projects/5.json": return Response({"project": {"id": 5,"identifier": "hunter-api", "is_public": False,"trackers": [{"id": 2}]}})
        if path == "/users/7.json": return Response({"user": {"id": 7,"status": 1}})
        if path == "/issue_statuses.json": return Response({"issue_statuses": [{"id":1,"is_closed":False},{"id":5,"is_closed":True}]})
        if path == "/projects/5/memberships.json": return Response({"memberships":[{"id": 3,"user":{"id":7},"roles":[{"id":3}]}],"total_count":1,"offset":0,"limit":100})
        if path == "/issues.json" and method == "GET":
            assert query["status_id"] == ["*"] and query["subproject_id"] == ["!*"]
            offset = int(query["offset"][0]); rows = sorted(self.issues.values(), key=lambda x: x["id"])
            return Response({"issues":rows[offset:offset+self.pagesize],"offset":offset,"limit":self.pagesize,"total_count":len(rows)})
        if path == "/issues.json" and method == "POST":
            if self.fail_post == "422": raise HTTPError(request.full_url,422,"validation",{},None)
            if self.fail_post == "403": raise HTTPError(request.full_url,403,"blocked",{},None)
            fields = body["issue"]; identity = max(self.issues, default=0)+1
            issue = self.issue(identity,description=fields["description"]);issue["subject"]=fields["subject"]
            if fields.get("assigned_to_id") is None:issue.pop("assigned_to",None)
            if "parent_issue_id" in fields:issue["parent"]={"id":fields["parent_issue_id"]}
            issue.update({key:fields[key] for key in ("start_date","due_date","done_ratio") if key in fields})
            if self.fail_post == "timeout": raise TimeoutError("result unknown")
            return Response({"issue":{"id":identity}},201)
        if path.startswith("/journals/") and method == "PUT":
            identity = int(path.split("/")[-1].split(".")[0])
            assert set(body) == {"journal"} and set(body["journal"]) == {"notes"}
            for issue in self.issues.values():
                for journal in issue["journals"]:
                    if journal["id"] == identity:
                        journal["notes"] = body["journal"]["notes"]
                        if self.fail_format: raise TimeoutError("unknown")
                        return Response(None, 204)
            raise HTTPError(request.full_url, 404, "missing", {}, None)
        if path.startswith("/issues/"):
            identity=int(path.split("/")[-1].split(".")[0])
            if identity not in self.issues: raise HTTPError(request.full_url,404,"not found",{},None)
            if method=="PUT":
                # 模拟Redmine同时保存正文与journal，供超时恢复和字段隔离测试。
                if "description" in body["issue"]:
                    self.issues[identity]["description"] = body["issue"]["description"]
                if "assigned_to_id" in body["issue"]:
                    assignee = body["issue"]["assigned_to_id"]
                    if assignee in ("", None):
                        self.issues[identity].pop("assigned_to", None)
                    else:
                        self.issues[identity]["assigned_to"] = {"id": assignee}
                if not self.ignore_tracking:
                    self.issues[identity].update({key:body["issue"][key] for key in ("start_date","due_date","done_ratio") if key in body["issue"]})
                self.issues[identity]["updated_on"] = "2026-10-29T08:01:00Z"
                if "notes" in body["issue"]:
                    self.issues[identity]["journals"].append({"id":1,"notes":body["issue"]["notes"]})
                if self.fail_note: raise TimeoutError("unknown")
                return Response(None,204)
            return Response({"issue":self.issues[identity]})
        if "/wiki/" in path:
            if method=="GET":
                if self.wiki_page is None: raise HTTPError(request.full_url,404,"missing",{},None)
                return Response({"wiki_page":self.wiki_page})
            if self.wiki_conflict: raise HTTPError(request.full_url,409,"conflict",{},None)
            update=body["wiki_page"];old=self.wiki_page
            self.wiki_page={"title":"规则","text":update["text"],"version":(old["version"] if old else 0)+1}
            if update.get("parent_title"):self.wiki_page["parent"]={"title":update["parent_title"]}
            return Response(None,204)
        raise AssertionError((method,path))

    def writes(self): return [x for x in self.calls if x[0] in {"POST","PUT"}]


class SyncTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.repo=Path(self.temp.name)
        subprocess.run(["git","init","-q",str(self.repo)],check=True,capture_output=True)
        (self.repo/".gitignore").write_text(".redmine-sync/\n")
        self.api=API();self.client=Client(BASE,KEY,transport=self.api)
        self.store=Store(self.repo);self.sync=Sync(self.client,self.store)
        self.fields={"subject":"测试需求","description":"目标、范围和验收已确认。","tracker_id":2,"assigned_to_id":7,
                     "start_date":"2026-10-29","due_date":"2026-11-05","done_ratio":0}
    def tearDown(self):self.temp.cleanup()

    def tracking(self, fields=None, apply=False, updated="2026-10-29T08:00:00Z", event="schedule"):
        return self.sync.update_tracking(5,TASK,1,event,fields or {"start_date":"2026-10-29","due_date":"2026-11-05","done_ratio":90},
                                         "### 排期与进度\n剩余联调与验收，进度90%为当前估算，计划2026-11-05完成。",updated,apply)

    def test_tracking_rejects_invalid_fields_dates_and_progress(self):
        for fields in [{},{"status_id":2},{"start_date":"2026-02-30"},{"due_date":"2026-1-03"},
                       {"done_ratio":True},{"done_ratio":1.5},{"done_ratio":101},{"done_ratio":-1},
                       {"start_date":"2026-11-05","due_date":"2026-11-04"}]:
            with self.assertRaises(SyncError):validate_tracking(fields)
        validate_tracking({"start_date":None,"due_date":None,"done_ratio":0},complete=True)

    def test_new_issue_requires_explicit_schedule_and_verifies_dates(self):
        fields={key:value for key,value in self.fields.items() if key not in {"start_date","due_date","done_ratio"}}
        with self.assertRaises(SyncError):self.sync.ensure_issue(5,TASK,fields)
        self.assertEqual([],self.api.writes())
        self.assertTrue(self.sync.ensure_issue(5,TASK,self.fields,True)["verified"])
        self.assertEqual("2026-11-05",self.api.issues[1]["due_date"])
        self.api.issues[1]["done_ratio"]=20
        with self.assertRaises(SyncError):self.sync.verify_created(self.api.issues[1],self.fields)

    def test_tracking_preview_and_update_preserve_business_fields(self):
        issue=self.api.issue(1);original={key:issue[key] for key in ("description","status","assigned_to","subject")}
        result=self.tracking();self.assertEqual("update_tracking",result["action"]);self.assertEqual([],self.api.writes())
        self.assertTrue(self.tracking(apply=True)["verified"])
        self.assertEqual(original,{key:issue[key] for key in original})
        self.assertEqual(90,issue["done_ratio"])
        payload=self.api.writes()[0][2]["issue"]
        self.assertEqual({"start_date","due_date","done_ratio","notes"},set(payload))
        self.assertNotIn("event_key",payload["notes"])
        self.assertEqual("tracking_recorded",self.tracking(apply=True)["action"])
        self.assertEqual(1,len(self.api.writes()))

    def test_tracking_partial_update_retains_existing_dates(self):
        issue=self.api.issue(1);issue.update(start_date="2026-10-29",due_date="2026-11-05",done_ratio=0)
        self.tracking({"done_ratio":90},True)
        self.assertEqual("2026-11-05",issue["due_date"])
        self.assertEqual({"done_ratio","notes"},set(self.api.writes()[0][2]["issue"]))
        with self.assertRaises(SyncError):self.tracking({"due_date":"2026-10-28"},event="bad-date")

    def test_tracking_rejects_stale_timestamp_without_writes(self):
        self.api.issue(1)
        with self.assertRaises(SyncError):self.tracking(apply=True,updated="stale")
        self.assertEqual([],self.api.writes())

    def test_tracking_timeout_recovers_without_duplicate_note(self):
        self.api.issue(1);self.api.fail_note=True
        with self.assertRaises(SyncError):self.tracking(apply=True)
        self.api.fail_note=False
        self.assertEqual("tracking_recorded",self.tracking(apply=True)["action"])
        self.assertEqual(1,len(self.api.writes()))
        self.assertEqual(1,len(self.api.issues[1]["journals"]))

    def test_tracking_ignored_fields_fail_readback_and_never_blind_retry(self):
        self.api.issue(1);self.api.ignore_tracking=True
        with self.assertRaises(SyncError):self.tracking(apply=True)
        self.api.ignore_tracking=False
        with self.assertRaises(SyncError):self.tracking(apply=True)
        self.assertEqual(1,len(self.api.writes()))

    def test_tracking_noop_does_not_add_journal_or_later_overwrite_new_values(self):
        issue=self.api.issue(1);issue.update(start_date="2026-10-29",due_date="2026-11-05",done_ratio=90)
        self.assertEqual("tracking_unchanged",self.tracking(apply=True)["action"])
        self.assertEqual([],self.api.writes())
        issue["done_ratio"]=95
        with self.assertRaises(SyncError):self.tracking(apply=True)

    def test_tracking_may_repair_closed_issue_without_reopening(self):
        issue=self.api.issue(1,closed=True)
        self.tracking({"start_date":"2026-10-29","due_date":"2026-10-30","done_ratio":100},True)
        self.assertEqual({"id":5},issue["status"])

    def legacy_note(self):
        issue = self.api.issue(1)
        issue["journals"] = [{"id": 19, "private_notes": False, "notes": "h3. 实际改动\r\n\r\n* 已修正\r\n\r\n" + marker("event_key", TASK + ":style")}]
        return issue

    def test_markdown_rejects_textile_headings_but_preserves_code_examples(self):
        for level in range(1, 7):
            with self.assertRaises(SyncError):validate_text(f"h{level}. 标题", KEY)
        example = "### 规范\n```text\nh3. 代码示例\n```\n    h3. 缩进示例\n~~~\nh2. 示例\n~~~\n"
        self.assertEqual(example, markdown_headings(example));validate_text(example, KEY)
        self.assertEqual("### 正文\r\n", markdown_headings("h3. 正文\r\n"))

    def test_format_note_preview_then_in_place_update_and_replay(self):
        issue = self.legacy_note(); original = issue["journals"][0]["notes"]
        self.assertEqual("format_note", self.sync.format_note(5, TASK, 1, "style")["action"])
        self.assertFalse(self.api.writes());self.assertFalse(self.store.directory.exists())
        self.assertTrue(self.sync.format_note(5, TASK, 1, "style", True)["verified"])
        self.assertEqual(original.replace("h3. ", "### "), issue["journals"][0]["notes"])
        self.assertEqual(1, len(issue["journals"]));self.assertFalse(issue["journals"][0]["private_notes"])
        self.assertEqual({"id": 1}, issue["status"]);self.assertEqual({"id": 7}, issue["assigned_to"])
        self.assertEqual("note_format_unchanged", self.sync.format_note(5, TASK, 1, "style", True)["action"])
        self.assertEqual("note_exists", self.sync.note(5, TASK, 1, "style", "### 实际改动\n\n* 已修正", True)["action"])
        self.assertEqual(1, len(self.api.writes()))

    def test_format_timeout_recovers_readback_without_rewriting(self):
        self.legacy_note();self.api.fail_format = True
        with self.assertRaises(SyncError):self.sync.format_note(5, TASK, 1, "style", True)
        self.api.fail_format = False
        self.assertEqual("note_format_unchanged", self.sync.format_note(5, TASK, 1, "style", True)["action"])
        self.assertEqual(1, len(self.api.writes()))

    def test_format_missing_or_duplicate_event_refuses_write(self):
        issue = self.legacy_note()
        with self.assertRaises(SyncError):self.sync.format_note(5, TASK, 1, "missing", True)
        issue["journals"].append(dict(issue["journals"][0], id=20))
        with self.assertRaises(SyncError):self.sync.format_note(5, TASK, 1, "style", True)
        self.assertFalse(self.api.writes())

    def test_new_note_has_no_key_and_content_dedup_survives_lost_checkpoint(self):
        issue = self.api.issue(1)
        self.sync.note(5, TASK, 1, "hidden", "### 实际改动\n\n已修正", True)
        notes = issue["journals"][0]["notes"]
        self.assertNotIn("event_key", notes)
        self.assertEqual("### 实际改动\n\n已修正", notes)
        self.assertEqual(notes, strip_event_markers(notes, TASK))
        self.store.path(f"{BASE}|note:5:1:{TASK}:hidden").unlink()
        self.assertEqual("note_exists", self.sync.note(5, TASK, 1, "hidden", "### 实际改动\n\n已修正", True)["action"])
        self.assertEqual(1, len(self.api.writes()))

    def test_legacy_visible_key_replays_without_new_note(self):
        issue = self.api.issue(1)
        notes = "正文\n\n" + marker("event_key", TASK + ":old")
        issue["journals"] = [{"id": 3, "notes": notes}]
        identity = f"{BASE}|note:5:1:{TASK}:old"
        with self.store.locked(identity):self.store.save(identity, state="verified", issue_id=1, payload_hash=digest(notes))
        self.assertEqual("note_exists", self.sync.note(5, TASK, 1, "old", "正文", True)["action"])
        self.assertFalse(self.api.writes())

    def test_new_requirement_has_no_marker_and_old_marker_can_be_removed(self):
        issue = self.api.issue(1);self.change(True)
        journal = issue["journals"][0]
        self.assertNotIn("requirement_event", journal["notes"])
        body = journal["notes"]
        journal["notes"] += "\n\n" + hidden_marker("requirement_event", TASK + ":revision-002")
        self.assertTrue(self.sync.clean_note_keys(5, TASK, 1, True)["verified"])
        self.assertEqual(body, journal["notes"])
        self.assertEqual("change_recorded", self.change(True)["action"])
        self.assertEqual(1, len(issue["journals"]))

    def test_clean_keys_removes_plain_and_hidden_without_duplicating(self):
        issue = self.legacy_note()
        issue["journals"][0]["notes"] = issue["journals"][0]["notes"].replace("h3. ", "### ")
        original = issue["journals"][0]["notes"]
        self.assertEqual(1, self.sync.clean_note_keys(5, TASK, 1)["count"])
        self.assertFalse(self.api.writes())
        self.assertTrue(self.sync.clean_note_keys(5, TASK, 1, True)["verified"])
        self.assertEqual(strip_event_markers(original, TASK), issue["journals"][0]["notes"])
        self.assertNotIn("event_key", issue["journals"][0]["notes"])
        self.assertEqual(0, self.sync.clean_note_keys(5, TASK, 1, True)["writes"])
        self.assertEqual("note_exists", self.sync.note(5, TASK, 1, "style", "### 实际改动\n\n* 已修正", True)["action"])
        self.assertEqual(1, len(self.api.writes()))

    def test_clean_keys_timeout_recovers_without_second_put(self):
        issue = self.legacy_note();issue["journals"][0]["notes"] = "正文\n\n" + hidden_marker("event_key", TASK + ":style")
        self.api.fail_format = True
        with self.assertRaises(SyncError):self.sync.clean_note_keys(5, TASK, 1, True)
        self.api.fail_format = False
        self.assertEqual(0, self.sync.clean_note_keys(5, TASK, 1, True)["writes"])
        self.assertEqual("正文", issue["journals"][0]["notes"])
        self.assertEqual(1, len(self.api.writes()))

    def test_markerless_duplicate_body_is_ambiguous_and_never_appended(self):
        issue = self.api.issue(1)
        issue["journals"] = [{"id": 1, "notes": "正文"}, {"id": 2, "notes": "正文"}]
        with self.assertRaises(SyncError):self.sync.note(5, TASK, 1, "unknown", "正文", True)
        self.assertFalse(self.api.writes())

    def test_clean_keys_refuses_secret_in_removed_metadata(self):
        issue = self.api.issue(1)
        issue["journals"] = [{"id": 1, "notes": "正文\n\n" + marker("event_key", TASK + ":" + KEY)}]
        with self.assertRaises(SyncError):self.sync.clean_note_keys(5, TASK, 1, True)
        self.assertFalse(self.api.writes())

    def test_same_change_text_without_event_cannot_confirm_different_requirement(self):
        issue = self.api.issue(1);self.change(True)
        self.store.path(f"{BASE}|change:5:1:{TASK}:revision-002").unlink()
        issue["description"] = "其他需求正文\n\n" + marker("task_key", TASK)
        with self.assertRaises(SyncError):self.change(True)
        self.assertEqual(1, len(self.api.writes()))

    def test_clean_keys_preserves_concurrent_manual_edit(self):
        issue = self.api.issue(1)
        issue["journals"] = [{"id": 3, "notes": "第一条\n\n" + marker("event_key", TASK + ":a")},
                             {"id": 4, "notes": "第二条\n\n" + marker("event_key", TASK + ":b")}]
        bound = self.sync.bound_issue;reads = 0
        def changed(*args):
            nonlocal reads
            reads += 1
            if reads == 2:issue["journals"][1]["notes"] = "人工修改"
            return bound(*args)
        self.sync.bound_issue = changed
        with self.assertRaises(SyncError):self.sync.clean_note_keys(5, TASK, 1, True)
        self.assertEqual("人工修改", issue["journals"][1]["notes"])
        self.assertEqual(1, len(self.api.writes()))

    def test_description_headings_are_fixed_without_progress_note(self):
        issue = self.api.issue(1, description="h3. 目标\n\n业务内容\n\n" + marker("task_key", TASK))
        self.assertFalse(self.sync.format_description(5, TASK, 1)["write"])
        self.assertTrue(self.sync.format_description(5, TASK, 1, True)["verified"])
        self.assertTrue(issue["description"].startswith("### 目标"))
        self.assertEqual([], issue["journals"])
        self.assertEqual({"description"}, set(self.api.writes()[0][2]["issue"]))
        self.assertFalse(self.sync.format_description(5, TASK, 1, True)["write"])

    def test_headers_always_explicit_and_204_is_not_parsed_as_json(self):
        self.api.issue(1);self.client.request("PUT","/issues/1.json",{"issue":{"notes":"text"}})
        headers={k.lower():v for k,v in self.api.calls[-1][3].items()}
        self.assertEqual(USER_AGENT,headers["user-agent"]);self.assertEqual("application/json",headers["accept"])
        self.assertEqual(KEY,headers["x-redmine-api-key"]);self.assertIn("application/json",headers["content-type"])
    def test_http_error_does_not_leak_key_or_error_body(self):
        self.api.failed_reads.add("/users/current.json")
        with self.assertRaises(ApiError) as caught:self.client.get("/users/current.json")
        self.assertNotIn(KEY,str(caught.exception));self.assertEqual(1,len(self.api.calls))

    def test_site_compatible_user_agent_for_reads_and_writes(self):
        self.api.issue(1)
        self.client.get("/users/current.json")
        self.client.request("PUT", "/issues/1.json", {"issue": {"notes": "text"}})
        for call in self.api.calls:
            headers = {k.lower(): v for k, v in call[3].items()}
            self.assertEqual("Mozilla/5.0 (compatible; Zhenliao-RedmineSync/1.0)", headers["user-agent"])

    def test_cloudflare_1010_is_identified_without_body_leak_or_retry(self):
        calls = []
        def denied(request, timeout):
            calls.append(request)
            body = {"cloudflare_error": True, "error_code": 1010,
                    "error_name": "browser_signature_banned", "detail": KEY}
            raise HTTPError(request.full_url, 403, "blocked", {"Content-Type": "application/json"},
                            io.BytesIO(json.dumps(body).encode()))
        client = Client(BASE, KEY, transport=denied)
        with self.assertRaises(ApiError) as caught:
            client.get("/users/current.json")
        self.assertTrue(caught.exception.gateway_blocked)
        self.assertIn("Cloudflare 1010", str(caught.exception))
        self.assertNotIn(KEY, str(caught.exception))
        self.assertEqual(1, len(calls))

    def test_non_json_403_is_not_misreported_as_cloudflare(self):
        def denied(request, timeout):
            raise HTTPError(request.full_url, 403, "blocked", {"Content-Type": "text/html"},
                            io.BytesIO(KEY.encode()))
        with self.assertRaises(ApiError) as caught:
            Client(BASE, KEY, transport=denied).get("/users/current.json")
        self.assertFalse(caught.exception.gateway_blocked)
        self.assertNotIn(KEY, str(caught.exception))
    def test_find_reads_all_pages_and_all_statuses(self):
        self.api.issue(1,key="other");self.api.issue(2)
        self.assertEqual(2,self.sync.find(5,TASK)["id"])
        self.assertEqual(2,len(self.api.calls))
    def test_similar_subject_does_not_bind_without_task_key(self):
        self.api.issue(1,description="same title, no identity")
        self.assertIsNone(self.sync.find(5,TASK))
    def test_foreign_project_rows_stop_dedup(self):
        self.api.issue(1)["project"]["id"]=9
        with self.assertRaises(SyncError):self.sync.find(5,TASK)
    def test_duplicate_remote_keys_stop_without_writes(self):
        self.api.issue(1);self.api.issue(2)
        with self.assertRaises(SyncError):self.sync.ensure_issue(5,TASK,self.fields,True)
        self.assertFalse(self.api.writes())
    def test_preview_does_not_write_remote_or_create_local_state(self):
        result=self.sync.ensure_issue(5,TASK,self.fields)
        self.assertEqual("create",result["action"]);self.assertFalse(self.api.writes())
        self.assertFalse(self.store.directory.exists())
    def test_create_readback_and_repeat_only_creates_once(self):
        self.assertTrue(self.sync.ensure_issue(5,TASK,self.fields,True)["verified"])
        self.assertEqual("reuse",self.sync.ensure_issue(5,TASK,self.fields,True)["action"])
        self.assertEqual(1,len(self.api.writes()))
        checkpoint=self.store.path(f"{BASE}|issue:5:{TASK}")
        self.assertEqual(0o600,checkpoint.stat().st_mode&0o777)
        self.assertEqual(0o700,self.store.directory.stat().st_mode&0o777)
        self.assertNotIn(KEY,checkpoint.read_text())
    def test_explicit_unassigned_does_not_infer_a_user(self):
        fields=dict(self.fields,assigned_to_id=None)
        self.assertTrue(self.sync.ensure_issue(5,TASK,fields,True)["verified"])
        self.assertNotIn("assigned_to",self.api.issues[1])
    def test_parent_relationship_created_and_verified(self):
        self.api.issue(1,key="parent")["subject"]="联调父需求"
        result=self.sync.ensure_issue(5,TASK,dict(self.fields,parent_issue_id=1),True)
        self.assertTrue(result["verified"]);self.assertEqual(1,self.api.issues[2]["parent"]["id"])
    def test_closed_parent_prevents_child_creation(self):
        self.api.issue(1,key="parent",closed=True)["subject"]="联调父需求"
        with self.assertRaises(SyncError):self.sync.ensure_issue(5,TASK,dict(self.fields,parent_issue_id=1),True)
        self.assertFalse(self.api.writes())
    def test_parent_readback_mismatch_is_not_success(self):
        self.api.issue(1)
        with self.assertRaises(SyncError):self.sync.verify_created(self.api.issues[1],dict(self.fields,description=marker("task_key",TASK),parent_issue_id=2))
    def test_crlf_readback_is_equivalent_but_other_whitespace_is_not(self):
        self.assertTrue(same_text("first\r\nsecond", "first\nsecond"))
        self.assertFalse(same_text("first\r\nsecond ", "first\nsecond"))
        fields=dict(self.fields,description="正文\n\n"+marker("task_key",TASK))
        issue=self.api.issue(1,description=fields["description"].replace("\n","\r\n"))
        issue.update({key:fields[key] for key in ("start_date","due_date","done_ratio")})
        self.sync.verify_created(issue,fields)
    def test_crlf_journal_replay_does_not_duplicate_note(self):
        self.api.issue(1);self.sync.note(5,TASK,1,"event","进度\n说明",True)
        self.api.issues[1]["journals"][0]["notes"]=self.api.issues[1]["journals"][0]["notes"].replace("\n","\r\n")
        self.assertEqual("note_exists",self.sync.note(5,TASK,1,"event","进度\n说明",True)["action"])
        self.assertEqual(1,len(self.api.writes()))
    def test_existing_closed_issue_is_not_reopened_or_duplicated(self):
        self.api.issue(1,closed=True)
        with self.assertRaises(SyncError):self.sync.ensure_issue(5,TASK,self.fields,True)
        self.assertFalse(self.api.writes())
    def test_created_but_timeout_is_recovered_without_second_post(self):
        self.api.fail_post="timeout"
        with self.assertRaises(SyncError):self.sync.ensure_issue(5,TASK,self.fields,True)
        self.api.fail_post=None
        self.assertEqual("reuse",self.sync.ensure_issue(5,TASK,self.fields,True)["action"])
        self.assertEqual(1,len(self.api.writes()))
    def test_uncertain_result_with_no_remote_match_blocks_repost(self):
        self.api.fail_post="403"
        with self.assertRaises(ApiError):self.sync.ensure_issue(5,TASK,self.fields,True)
        self.api.fail_post=None
        with self.assertRaises(SyncError):self.sync.ensure_issue(5,TASK,self.fields,True)
        self.assertEqual(1,len(self.api.writes()))
    def test_422_can_retry_only_after_payload_is_corrected(self):
        self.api.fail_post="422"
        with self.assertRaises(ApiError):self.sync.ensure_issue(5,TASK,self.fields,True)
        self.api.fail_post=None
        with self.assertRaises(SyncError):self.sync.ensure_issue(5,TASK,self.fields,True)
        changed=dict(self.fields,subject="修正后的标题")
        self.assertEqual("created",self.sync.ensure_issue(5,TASK,changed,True)["action"])
    def test_two_local_workers_serialize_issue_creation(self):
        with ThreadPoolExecutor(max_workers=2) as pool:
            jobs=[pool.submit(self.sync.ensure_issue,5,TASK,self.fields,True) for _ in range(2)]
            self.assertEqual({"created","reuse"},{job.result(timeout=5)["action"] for job in jobs})
        self.assertEqual(1,len(self.api.writes()))
    def test_unignored_state_or_corrupt_checkpoint_fails_closed(self):
        (self.repo/".gitignore").write_text("")
        with self.assertRaises(SyncError):self.sync.ensure_issue(5,TASK,self.fields,True)
        (self.repo/".gitignore").write_text(".redmine-sync/\n");self.store.prepare()
        self.store.path(f"{BASE}|issue:5:{TASK}").write_text("invalid")
        with self.assertRaises(SyncError):self.sync.ensure_issue(5,TASK,self.fields,True)
        self.assertFalse(self.api.writes())
    def test_note_writes_only_notes_and_readback_is_idempotent(self):
        self.api.issue(1)
        self.assertTrue(self.sync.note(5,TASK,1,"implementation-start","开始实施",True)["verified"])
        self.assertEqual("note_exists",self.sync.note(5,TASK,1,"implementation-start","开始实施",True)["action"])
        self.assertEqual({"notes"},set(self.api.writes()[0][2]["issue"]))
        with self.assertRaises(SyncError):self.sync.note(5,TASK,1,"implementation-start","不同内容",True)
    def test_note_timeout_recovers_from_journal(self):
        self.api.issue(1);self.api.fail_note=True
        with self.assertRaises(SyncError):self.sync.note(5,TASK,1,"event","进度",True)
        self.api.fail_note=False
        self.assertEqual("note_exists",self.sync.note(5,TASK,1,"event","进度",True)["action"])
        self.assertEqual(1,len(self.api.writes()))
    def change(self, apply=False, event="revision-002", text="新确认要求"):
        return self.sync.update_issue(5,TASK,1,event,text,"原规则改为新规则；同步调整验收。",
                                      "2026-10-29T08:00:00Z",apply)
    def test_requirement_preview_has_no_writes_or_checkpoint(self):
        self.api.issue(1)
        self.assertEqual("update_requirement",self.change()["action"])
        self.assertFalse(self.api.writes());self.assertFalse(self.store.directory.exists())
    def test_requirement_updates_current_body_and_history_once(self):
        self.api.issue(1)
        self.assertTrue(self.change(True)["verified"])
        self.assertEqual({"description","notes"},set(self.api.writes()[0][2]["issue"]))
        self.assertEqual(7,self.api.issues[1]["assigned_to"]["id"])
        self.assertEqual(1,self.api.issues[1]["status"]["id"])
        self.assertEqual("change_recorded",self.change(True)["action"])
        self.assertEqual(1,len(self.api.writes()))
        with self.assertRaises(SyncError):self.change(True,text="不同载荷")
    def test_requirement_stale_timestamp_stops_before_put(self):
        self.api.issue(1)["updated_on"]="2026-10-29T09:00:00Z"
        with self.assertRaises(SyncError):self.change(True)
        self.assertFalse(self.api.writes())
    def test_requirement_timeout_finds_journal_without_second_put(self):
        self.api.issue(1);self.api.fail_note=True
        with self.assertRaises(SyncError):self.change(True)
        self.api.fail_note=False
        self.assertEqual("change_recorded",self.change(True)["action"])
        self.assertEqual(1,len(self.api.writes()))
    def test_requirement_replay_does_not_rollback_later_edit(self):
        self.api.issue(1);self.change(True)
        self.api.issues[1]["description"]="后续编辑\n\n"+marker("task_key",TASK)
        self.assertFalse(self.change(True)["current_description_matches"])
        self.assertEqual(1,len(self.api.writes()))
        self.assertTrue(self.api.issues[1]["description"].startswith("后续编辑"))
    def test_requirement_closed_or_unchanged_body_rejected(self):
        self.api.issue(1,closed=True)
        with self.assertRaises(SyncError):self.change(True)
        self.api.issue(1,description="新确认要求\n\n"+marker("task_key",TASK))
        with self.assertRaises(SyncError):self.change(True)
        self.assertFalse(self.api.writes())
    def test_requirement_concurrent_edit_detected_before_put(self):
        self.api.issue(1)
        original=self.sync.bound_issue;reads=0
        def changed(*args):
            nonlocal reads
            reads+=1
            if reads==2:self.api.issues[1]["description"]+="其他人编辑"
            return original(*args)
        self.sync.bound_issue=changed
        with self.assertRaises(SyncError):self.change(True)
        self.assertFalse(self.api.writes())
    def test_wiki_preserves_parent_and_real_version_and_skips_unchanged(self):
        self.assertTrue(self.sync.wiki(5,"规则","new",8,"补充",True)["verified"])
        update=self.api.writes()[0][2]["wiki_page"]
        self.assertEqual(8,update["version"]);self.assertEqual("父页",update["parent_title"])
        self.assertEqual("wiki_unchanged",self.sync.wiki(5,"规则","new",8,"补充",True)["action"])
        self.assertEqual(1,len(self.api.writes()))
    def test_wiki_version_mismatch_and_409_do_not_force_overwrite(self):
        with self.assertRaises(SyncError):self.sync.wiki(5,"规则","new",7,"补充",True)
        self.assertFalse(self.api.writes());self.api.wiki_conflict=True
        with self.assertRaises(ApiError):self.sync.wiki(5,"规则","new",8,"补充",True)
        self.api.wiki_conflict=False;self.api.wiki_page["version"]=9
        with self.assertRaises(SyncError):self.sync.wiki(5,"规则","new",8,"补充",True)
    def test_missing_wiki_requires_explicit_zero_version(self):
        self.api.wiki_page=None
        with self.assertRaises(SyncError):self.sync.wiki(5,"规则","new",1,"新建",True)
        self.assertTrue(self.sync.wiki(5,"规则","new",0,"新建",True)["verified"])
        self.assertNotIn("version",self.api.writes()[0][2]["wiki_page"])
    def test_unavailable_wiki_does_not_become_new_page(self):
        self.api.failed_reads.add("/projects/hunter-api/wiki/%E8%A7%84%E5%88%99.json")
        with self.assertRaises(ApiError):self.sync.wiki(5,"规则","new",0,"新建",True)
        self.assertFalse(self.api.writes())
    def test_local_paths_and_credentials_are_rejected_before_write(self):
        for text in ["/Users/name/file", ".trellis/tasks/x", "docs/private.md",KEY,"X-Redmine-API-Key: value"]:
            with self.assertRaises(SyncError):self.sync.ensure_issue(5,TASK,dict(self.fields,description=text),True)
        self.assertFalse(self.api.writes())

    def test_redmine_repository_source_and_commit_refs_are_allowed(self):
        validate_text("### 代码库关联\n\n- commit:c8318d7f\n- source:docs/api.md@c8318d7f", KEY)
    def test_url_and_task_identity_validation(self):
        for url in ["http://example.test","https://user:pass@example.test","https://example.test/?key=x"]:
            with self.assertRaises(SyncError):Client(url,KEY)
        with self.assertRaises(SyncError):marker("task_key","../../escape")
    def test_legacy_task_key_format_blocks_duplicate_creation(self):
        self.api.issue(1,description="task_key: "+TASK)
        with self.assertRaises(SyncError):self.sync.ensure_issue(5,TASK,self.fields,True)
        self.assertFalse(self.api.writes())
    def test_failed_link_validation_never_writes_issue(self):
        fields=dict(self.fields,description="参见 https://untrusted.example.test/page")
        with self.assertRaises(SyncError):self.sync.ensure_issue(5,TASK,fields,True)
        self.assertFalse(self.api.writes())
    def test_gitea_file_links_do_not_send_requests(self):
        # 文件存在与否不再由同步入口判断；分支和提交引用均不得触发网络访问。
        for kind,ref in [("branch","main"),("commit","0123456789abcdef")]:
            self.client.validate_links(f"https://git.52zhenliao.cn/owner/repo/src/{kind}/{ref}/docs/api.md")
        self.assertFalse(self.api.calls)

    def test_note_preserves_gitea_reference_without_accessing_repository(self):
        issue=self.api.issue(1)
        notes="### 接口依据\n\n[接口文件](https://git.52zhenliao.cn/owner/repo/src/branch/main/docs/api.md)"
        self.assertTrue(self.sync.note(5,TASK,1,"code-reference",notes,True)["verified"])
        self.assertEqual(notes,issue["journals"][0]["notes"])
        # 内存API不提供Gitea接口，完整跟帖流程只能访问原有Redmine接口。
        self.assertTrue(self.api.calls)
        for _,_,_,headers in self.api.calls:
            lowered={k.lower():v for k,v in headers.items()}
            self.assertEqual(KEY,lowered["x-redmine-api-key"])
            self.assertNotIn("authorization",lowered)

    def test_redmine_issue_and_wiki_references_still_require_readback(self):
        self.api.issue(1)
        self.client.validate_links(f"{BASE}/issues/1 {BASE}/projects/hunter-api/wiki/Rules")
        self.assertCountEqual(["/issues/1.json","/projects/hunter-api/wiki/Rules.json"],
                         [call[1] for call in self.api.calls])
        self.api.failed_reads.add("/issues/1.json")
        with self.assertRaises(ApiError):self.client.validate_links(f"{BASE}/issues/1")
        self.assertFalse(self.api.writes())

    def test_gitea_references_still_reject_credentials_and_invalid_urls(self):
        urls=["http://git.52zhenliao.cn/owner/repo/src/branch/main/docs/api.md",
              "https://user:pass@git.52zhenliao.cn/owner/repo/src/branch/main/docs/api.md",
              "https://git.52zhenliao.cn/owner/repo/src/branch/main/docs/api.md?token=test-only-token",
              "https://git.52zhenliao.cn/owner/repo/src/branch/main/docs/api.md#fragment",
              "https://git.52zhenliao.cn/owner/repo"]
        for url in urls:
            with self.subTest(url=url),self.assertRaises(SyncError):self.client.validate_links(url)
        self.assertFalse(self.api.calls)

    def test_github_file_links_do_not_send_requests(self):
        for ref in ("main", "33436252ce2e92bbc93f86cd779d46056f98dc26"):
            self.client.validate_links(f"https://github.com/OwerA2Z/content-hub/blob/{ref}/docs/api.md")
        self.assertFalse(self.api.calls)

    def test_note_preserves_github_reference_without_accessing_repository(self):
        issue=self.api.issue(1)
        notes="### 接口依据\n\n[接口文档](https://github.com/OwerA2Z/content-hub/blob/main/docs/api.md)"
        self.assertTrue(self.sync.note(5,TASK,1,"github-reference",notes,True)["verified"])
        self.assertEqual(notes,issue["journals"][0]["notes"])
        self.assertTrue(self.api.calls)

    def test_github_references_reject_invalid_repos_commits_and_credentials(self):
        urls=["http://github.com/OwerA2Z/content-hub/blob/main/docs/api.md",
              "https://user:pass@github.com/OwerA2Z/content-hub/blob/main/docs/api.md",
              "https://github.com/OwerA2Z/content-hub/blob/main/docs/api.md?raw=1",
              "https://github.com/OwerA2Z/content-hub/blob/main/docs/api.md#L10",
              "https://github.com/OwerA2Z/content-hub/commit/3343625",
              "https://github.com/OwerA2Z/content-hub",
              "https://github.com/other/repo/blob/main/docs/api.md"]
        for url in urls:
            with self.subTest(url=url),self.assertRaises(SyncError):self.client.validate_links(url)
        self.assertFalse(self.api.calls)
    def test_tracked_pending_directory_is_rejected_even_if_ignored(self):
        self.store.prepare();tracked=self.store.directory/"tracked.json";tracked.write_text("{}")
        subprocess.run(["git","add","-f",str(tracked)],cwd=self.repo,check=True,capture_output=True)
        with self.assertRaises(SyncError):self.sync.ensure_issue(5,TASK,self.fields,True)
        self.assertFalse(self.api.writes())

    def test_invalid_pagination_is_not_treated_as_no_match(self):
        def transport(request,timeout):return Response({"issues":[],"total_count":3,"offset":0,"limit":100})
        broken=Sync(Client(BASE,KEY,transport=transport),self.store)
        with self.assertRaises(SyncError):broken.find(5,TASK)
    def test_different_base_urls_do_not_share_uncertain_checkpoint(self):
        self.store.prepare()
        self.store.save(f"{BASE}|issue:5:{TASK}",state="sending",payload_hash="old")
        different=Sync(Client("https://other.example.test",KEY,transport=self.api),self.store)
        self.assertEqual("create",different.ensure_issue(5,TASK,self.fields)["action"])

    def test_exact_checkpoint_must_be_ignored_not_only_generic_probe(self):
        (self.repo/".gitignore").write_text(".redmine-sync/pending/redmine-checkpoint.json\n")
        with self.assertRaises(SyncError):self.sync.ensure_issue(5,TASK,self.fields,True)
        self.assertFalse(self.api.writes())

    def test_same_title_without_task_binding_does_not_create_duplicate(self):
        self.api.issue(1,description="旧脚本创建，没有稳定标识")
        with self.assertRaises(SyncError):self.sync.ensure_issue(5,TASK,self.fields,True)
        self.assertFalse(self.api.writes())

    def test_export_description_is_read_only_private_and_never_overwrites(self):
        self.api.issue(1,description="### 目标\r\n现行需求\r\n\r\n"+marker("task_key",TASK))
        out=self.repo/"desc.md"
        result=self.sync.export_description(5,TASK,1,out)
        self.assertEqual("### 目标\n现行需求\n\n"+marker("task_key",TASK),out.read_text(encoding="utf-8"))
        self.assertEqual(0o600,out.stat().st_mode&0o777)
        self.assertFalse(result["write"]);self.assertFalse(self.api.writes())
        with self.assertRaises(SyncError):self.sync.export_description(5,TASK,1,out)
    def test_export_description_refuses_unbound_issue_and_secret(self):
        self.api.issue(1,description="没有绑定")
        with self.assertRaises(SyncError):self.sync.export_description(5,TASK,1,self.repo/"a.md")
        self.api.issue(2,description=KEY+"\n"+marker("task_key",TASK))
        with self.assertRaises(SyncError):self.sync.export_description(5,TASK,2,self.repo/"b.md")
        self.assertFalse((self.repo/"a.md").exists() or (self.repo/"b.md").exists())

    def test_config_is_literal_whitelist_not_executable(self):
        file=self.repo/"settings.env"
        # 旧配置即使残留已删除的Gitea Token，也应在白名单过滤时跳过，不再解析或使用。
        file.write_text('REDMINE_API_KEY="test-key"\nIGNORED=$(touch /tmp/should-not-exist)\nGITEA_TOKEN="unused-legacy-token\nREDMINE_BASE_URL=https://example.test # comment\n')
        config=load_config(file)
        self.assertEqual({"REDMINE_API_KEY":"test-key","REDMINE_BASE_URL":"https://example.test"},config)

    def test_assign_issue_preview_apply_and_idempotent(self):
        issue=self.api.issue(1);issue.pop("assigned_to",None)
        preview=self.sync.assign_issue(5,TASK,1,7,issue["updated_on"])
        self.assertEqual({"action":"assign_issue","issue_id":1,"from_assigned_to_id":None,"to_assigned_to_id":7,"write":False},preview)
        self.assertFalse(self.api.writes())
        updated=self.sync.assign_issue(5,TASK,1,7,issue["updated_on"],apply=True)
        self.assertEqual({"action":"assignee_updated","issue_id":1,"from_assigned_to_id":None,"to_assigned_to_id":7,"write":True,"verified":True},updated)
        self.assertEqual({"id":7},self.api.issues[1]["assigned_to"])
        self.assertEqual([{"issue":{"assigned_to_id":7}}],[c[2] for c in self.api.writes()])
        again=self.sync.assign_issue(5,TASK,1,7,self.api.issues[1]["updated_on"],apply=True)
        self.assertEqual("assignee_unchanged",again["action"]);self.assertFalse(again["write"])

    def test_assign_issue_rejects_stale_timestamp_and_closed_issue(self):
        issue=self.api.issue(1);issue.pop("assigned_to",None)
        with self.assertRaises(SyncError):self.sync.assign_issue(5,TASK,1,7,"2026-10-29T07:00:00Z",apply=True)
        self.api.issue(2,closed=True).pop("assigned_to",None)
        with self.assertRaises(SyncError):self.sync.assign_issue(5,TASK,2,7,"2026-10-29T08:00:00Z",apply=True)
        self.assertFalse(self.api.writes())


if __name__=="__main__":unittest.main()
