"""auto-run.py: 실행 잠금, Ready 판정, 질문 게시, 이견·결정을 질문으로 바꾸기, 수정 요청 보존."""
import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest import mock

SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "auto-run.py"
spec = importlib.util.spec_from_file_location("auto_run", SCRIPT)
m = importlib.util.module_from_spec(spec)
spec.loader.exec_module(m)

OPTS = [{"label": "A"}, {"label": "B"}]


class FakeGate:
    todo, ignored, replies, broken = [], [], [], False
    reviews = {}   # 번호 → 요청. 실행기가 그 번호를 줬을 때만 돌려준다

    @classmethod
    def fetch_pr(cls, branch, superseded=None):
        if cls.broken:
            raise RuntimeError("HTTP 503")
        return {"number": 7, "state": "OPEN"}

    @classmethod
    def fix_requests(cls, root, ctx, pr, reviews=()):
        done = {f["id"] for f in ctx.get("prFixes") or [] if f.get("doneAt")}
        return [f for f in [*cls.todo, *(cls.reviews[n] for n in reviews if n in cls.reviews)] if f["id"] not in done], cls.ignored

    @classmethod
    def reply_fix(cls, number, fix, text):
        if cls.broken:
            raise RuntimeError("HTTP 503")
        cls.replies.append((fix["id"], text))

    """dev만 답할 수 있다. 산출물이 spec이면 po만."""
    @staticmethod
    def current_login():
        return "dev"

    @staticmethod
    def base_agents(root, ctx):
        return "", []

    @staticmethod
    def answerers(ctx, agents_md):
        return lambda q: {"po"} if q.get("artifact") == "spec" else {"dev"}


class FakeCli:
    def __init__(self, answers=None, fail=False):
        self.calls, self.answers, self.fail = [], answers or {}, fail
        self.fixes, self.fix_replies = [], []
        self.issue = None   # 이슈 추적기의 지금 이슈. None이면 읽지 못한다

    def cmd_get(self, c, a, opt):
        self.calls.append(("get", opt.get("fields")))
        if self.issue is None:
            raise SystemExit("HTTP 503")
        return json.loads(json.dumps(self.issue))

    def load_credentials(self):
        if self.fail:
            raise SystemExit("자격증명 없음")
        return {}

    def Client(self, creds):
        return None

    def cmd_answers(self, c, a, opt):
        sub, key = a
        self.calls.append((sub, opt.get("all")))
        ctx = json.loads(Path(opt["ctx"]).read_text(encoding="utf-8"))
        todo = m.open_questions(ctx)
        if sub == "ask":
            todo = [q for q in todo if not q.get("commentUrl") and (opt.get("all") or q.get("via") == "jira")]
            entries = [{"id": q["id"], "via": "jira", "commentUrl": "https://j/c1"} for q in todo]
        else:
            entries = [{"id": q["id"], "answer": {"choice": self.answers[q["id"]], "source": "jira", "by": "dev", "url": "https://j/c2"}}
                       for q in todo if q["id"] in self.answers]
        if entries:
            m.upd.update_context(opt["ctx"], key, "-", "-", m.upd._now_utc_iso(), questions=entries)
        return {"ignored": []}

    def cmd_fixes(self, c, a, opt):
        return {"fixes": [dict(f) for f in self.fixes], "ignored": []}

    def fix_reply(self, c, key, url, text):
        self.fix_replies.append((url, text))


class AutoRunCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name).resolve()
        subprocess.run(["git", "init", "-q"], cwd=self.root, check=True)
        self.ctx_file = self.root / ".greenlight-context.json"
        self.write()
        self.cli = FakeCli()
        real = m._load
        env = {k: v for k, v in os.environ.items() if k not in ("GREENLIGHT_HEADLESS", "GREENLIGHT_FIX_FILE", "CLAUDE_PID")}
        for p in (mock.patch.object(m, "_load", lambda n: {"sdlc-gate.py": FakeGate, "pms-cli.py": self.cli}.get(n) or real(n)),
                  mock.patch.dict(os.environ, env, clear=True)):
            p.start()
            self.addCleanup(p.stop)
        self.addCleanup(self.tmp.cleanup)

    def write(self, **ctx):
        self.ctx_file.write_text(json.dumps({"taskId": "K-1", "repoRoot": str(self.root), "worktreePath": str(self.root), "level": "L2",
                                             "completedSteps": ["start", "approach", "test-write"], **ctx}), encoding="utf-8")

    def ctx(self):
        return json.loads(self.ctx_file.read_text(encoding="utf-8"))

    def begin(self, no_ask=False, fix=(), pid=None, force=False, stop_after=None):
        return m.begin("K-1", self.ctx_file, {"no_ask": no_ask, "fix": list(fix), "pid": pid, "force": force, "stop_after": stop_after})

    def end(self, token, **result):
        return m.end("K-1", self.ctx_file, token, json.dumps({"completedSteps": [], **result}))

    def logs(self):
        f = self.root / "docs" / "run-log" / "_index.jsonl"
        return [json.loads(x) for x in f.read_text(encoding="utf-8").splitlines()] if f.is_file() else []

    def question(self, **q):
        return {"id": "Q-01", "artifact": "impl", "text": "?", "options": OPTS, "askedAt": "2026-12-18T00:00:00Z", **q}

    def answer(self, choice):
        qid = m.open_questions(self.ctx())[0]["id"]
        m.upd.update_context(str(self.ctx_file), "K-1", "-", "-", m.upd._now_utc_iso(), questions=[{"id": qid, "answer": {"choice": choice}}])


class AutoRunTest(AutoRunCase):
    # ---- 잠금

    def test_second_run_is_refused_until_end(self):
        first = self.begin(pid=os.getpid())
        self.assertTrue(first["ready"])
        second = self.begin(pid=os.getpid())
        self.assertEqual((second["ready"], second["result"]["status"], second["sameSession"]), (False, "already_running", True))
        out = self.end(first["token"], status="completed")
        self.assertEqual(out["notes"], [])
        self.assertTrue(self.begin()["ready"])

    def test_end_of_another_run_keeps_the_lock(self):
        self.begin(pid=os.getpid())
        self.assertIn("풀지 않았다", self.end("other", status="completed")["notes"][0])
        self.assertFalse(self.begin(pid=os.getpid())["ready"])

    def test_lock_of_a_dead_process_is_reclaimed(self):
        p = subprocess.Popen([sys.executable, "-c", ""])
        p.wait()
        self.assertTrue(self.begin(pid=p.pid)["ready"])
        self.assertTrue(self.begin()["ready"])

    def test_lock_without_pid_expires_only_when_idle(self):
        self.begin()
        lock = m.lock_path(self.root)
        old = time.time() - m.STALE_SEC - 60
        os.utime(lock, (old, old))
        self.assertFalse(self.begin()["ready"])   # context가 최근에 바뀌었다
        os.utime(self.ctx_file, (old, old))
        self.assertTrue(self.begin()["ready"])

    def test_force_takes_over(self):
        self.begin(pid=os.getpid())
        self.assertTrue(self.begin(pid=os.getpid(), force=True)["ready"])

    def test_concurrent_begin_has_one_winner(self):
        def go(_):
            p = subprocess.run([sys.executable, str(SCRIPT), "begin", "K-1", "--no-ask", "--pid", str(os.getpid())],
                               cwd=self.root, capture_output=True, text=True, encoding="utf-8")
            return json.loads(p.stdout)["ready"]
        for stale in (False, True):
            if stale:   # 죽은 실행의 잠금을 여럿이 동시에 회수해도 하나만 이긴다
                p = subprocess.Popen([sys.executable, "-c", ""])
                p.wait()
                m.lock_path(self.root).write_text(json.dumps({"token": "dead", "pid": p.pid}), encoding="utf-8")
            with ThreadPoolExecutor(8) as ex:
                self.assertEqual(sum(ex.map(go, range(8))), 1)

    # ---- Ready 판정

    def test_session_question_is_asked_without_holding_the_lock(self):
        self.write(questions=[self.question()])
        out = self.begin()
        self.assertEqual([q["id"] for q in out["ask"]], ["Q-01"])
        self.assertEqual((self.logs(), self.cli.calls), ([], []))
        self.assertFalse(m.lock_path(self.root).exists())

    def test_no_ask_stops_with_run_log(self):
        self.write(questions=[self.question()])
        out = self.begin(no_ask=True)
        self.assertEqual((out["result"]["status"], out["result"]["stage"]), ("awaiting_answers", "impl"))
        self.assertEqual([(x["status"], x["stoppedAt"]) for x in self.logs()], [("awaiting_answers", "impl")])
        self.assertEqual(self.cli.calls, [])   # loop가 모아 묻는다

    def test_headless_posts_every_question(self):
        self.write(questions=[self.question()])
        with mock.patch.dict(os.environ, {"GREENLIGHT_HEADLESS": "1"}):
            out = self.begin()
        self.assertEqual(out["open"][0]["commentUrl"], "https://j/c1")
        self.assertEqual(self.cli.calls, [("ask", True)])

    def test_question_for_someone_else_goes_to_jira(self):
        self.write(questions=[self.question(artifact="spec")])
        out = self.begin()
        self.assertNotIn("ask", out)
        self.assertEqual((out["result"]["stage"], out["open"][0]["commentUrl"]), ("approach", "https://j/c1"))

    def test_jira_answer_makes_it_ready(self):
        self.write(questions=[self.question(via="jira", commentUrl="https://j/c1")])
        self.assertFalse(self.begin()["ready"])
        self.cli.answers = {"Q-01": "B"}
        self.assertTrue(self.begin()["ready"])

    def test_jira_failure_is_reported_not_fatal(self):
        self.cli.fail = True
        self.write(questions=[self.question(via="jira")])
        out = self.begin(no_ask=True)
        self.assertEqual(out["result"]["status"], "awaiting_answers")
        self.assertIn("자격증명 없음", out["notes"][0])

    def test_level(self):
        self.write(level=None, cachedIssue={"labels": ["sdlc-L3"]})
        self.assertEqual(self.begin(force=True)["args"]["level"], "L3")
        self.write(level=None)
        self.assertEqual(self.begin(force=True)["result"]["status"], "level_unconfirmed")

    def test_wrong_directory_is_an_error(self):
        self.write(worktreePath=str(self.root / "elsewhere"))
        with self.assertRaises(m.RunError):
            self.begin()
        self.assertFalse(m.lock_path(self.root).exists())

    # ---- 이견·결정 → 질문 → 이어 가기

    def test_dispute_accepted_restarts_from_test_write(self):
        for stage, steps in (("impl", ["start", "approach", "test-write"]), ("verify-fix", ["start", "approach", "test-write", "impl"])):
            self.write(completedSteps=steps)
            out = self.end(self.begin()["token"], status="test_dispute", stage=stage, testDispute="a.test.ts가 spec과 반대다")
            self.assertEqual((out["result"]["status"], out["result"]["stage"]), ("awaiting_answers", stage))
            self.assertIn("a.test.ts가 spec과 반대다", out["open"][0]["text"])
            self.answer("테스트를 고친다")
            args = self.begin()["args"]
            self.assertEqual(args["completedSteps"], ["start", "approach"])
            # 다시 도는 test-write가 무엇을 고칠지 알게 이견을 넘긴다
            self.assertIn("a.test.ts가 spec과 반대다", args["testDisputes"][-1])
            self.assertEqual(self.ctx()["pendingTestDispute"]["items"], args["testDisputes"])
            self.assertTrue(self.ctx()["questions"][0]["appliedAt"])
            # 반영은 한 번만 한다 — 다시 쓴 테스트를 또 지우지 않는다
            c = self.ctx()
            self.ctx_file.write_text(json.dumps({**c, "completedSteps": steps}), encoding="utf-8")
            self.assertEqual(self.begin(force=True)["args"]["completedSteps"], steps)
            m.lock_path(self.root).unlink()

    def test_dispute_rejected_keeps_steps(self):
        self.end(self.begin()["token"], status="test_dispute", stage="impl", testDispute="x")
        self.answer("테스트가 맞다")
        self.assertIn("test-write", self.begin()["args"]["completedSteps"])

    def test_decision_updates_ledger(self):
        for choice, status in (("바꾼다", "decided"), ("원래대로 한다", "open")):
            self.write(ledger=[{"id": "D-02", "status": "changed", "text": "Redis"}])
            out = self.end(self.begin()["token"], status="awaiting_decision", stage="impl", decision="D-02 Redis → DB, 이유")
            self.assertEqual(out["result"]["decision"], "D-02 Redis → DB, 이유")
            self.answer(choice)
            token = self.begin()["token"]
            self.assertEqual(self.ctx()["ledger"][0]["status"], status)
            self.end(token, status="completed")

    def test_dispute_is_posted_to_jira_when_headless(self):
        with mock.patch.dict(os.environ, {"GREENLIGHT_HEADLESS": "1"}):
            out = self.end(self.begin()["token"], status="test_dispute", stage="impl", testDispute="x")
        self.assertEqual(out["open"][0]["commentUrl"], "https://j/c1")

    # ---- 검증 미통과로 끝난 실행 → 질문

    IMPL = ["start", "approach", "test-write", "impl"]

    def stuck(self, status="fix_exhausted", **extra):
        self.write(completedSteps=self.IMPL, fixAttempts=2)
        return self.end(self.begin()["token"], status=status, unmet=["AC-02 취소 권한", "lint 1건"], **extra)

    def test_stuck_verify_becomes_a_question(self):
        for status in ("fix_exhausted", "scope_shortfall", "fix_unconverged"):
            out = self.stuck(status, sensorSummary="eslint 2건")
            self.assertEqual((out["result"]["status"], out["result"]["stage"]), ("awaiting_answers", "verify-fix"))
            q = out["open"][0]
            self.assertEqual(q["artifact"], "verify-stuck")
            self.assertIn("- AC-02 취소 권한", q["text"])
            self.assertIn("eslint 2건", q["text"])
            self.assertEqual([o["label"] for o in q["options"]], ["한 번 더 고친다", "직접 본다"])

    def test_stuck_answer_fix_again_restarts_from_fix(self):
        self.stuck()
        qid = m.open_questions(self.ctx())[0]["id"]
        m.upd.update_context(str(self.ctx_file), "K-1", "-", "-", m.upd._now_utc_iso(),
                             questions=[{"id": qid, "answer": {"choice": "한 번 더 고친다", "note": "권한 검사는 서비스에서"}}])
        args = self.begin()["args"]
        self.assertEqual(args["fixItems"], ["AC-02 취소 권한", "lint 1건", "작업 담당자: 권한 검사는 서비스에서"])
        self.assertEqual(args["fixAttempts"], 0)

    def test_stuck_answer_in_own_words_becomes_a_fix_item(self):
        self.stuck()
        self.answer("권한 검사를 서비스로 옮겨서 고쳐")
        self.assertEqual(self.begin()["args"]["fixItems"][-1], "작업 담당자: 권한 검사를 서비스로 옮겨서 고쳐")

    def test_stuck_answer_hand_over_ends_the_run(self):
        self.stuck()
        self.answer("직접 본다")
        for _ in range(2):   # 다시 실행해도 같은 검증을 되풀이하지 않는다
            out = self.begin()
            self.assertEqual((out["ready"], out["result"]["status"]), (False, "handed_over"))
        # 사람이 고쳐 커밋하면 처음부터 다시 검증한다
        c = self.ctx()
        self.ctx_file.write_text(json.dumps({**c, "handedOver": {**c["handedOver"], "head": "0ld"}}), encoding="utf-8")
        args = self.begin()["args"]
        self.assertEqual((args["fixItems"], args["fixAttempts"]), ([], 0))
        self.assertNotIn("handedOver", self.ctx())

    # ---- 검증은 통과했지만 경고가 남은 실행 → 질문

    def warned(self, warnings=("a.ts:1 — 중복 조회", "b.ts:2 — 이름"), at="2026-12-22T00:00:00Z", **ctx):
        self.write(**{"completedSteps": [*self.IMPL, "verify"], "verifyAt": at, **ctx,
                      "verifyResult": {"result": "검증 통과", "acMet": 3, "acTotal": 3, "acUnverified": 0, "warnings": list(warnings), "manualChecks": ["화면 확인"]}})

    def finish(self, **kw):
        return self.end(self.begin(force=True)["token"], status="completed", completedSteps=[*self.IMPL, "verify"], **kw)

    def test_warnings_are_asked_in_jira_and_fixed_after_the_answer(self):
        self.warned()
        with mock.patch.dict(os.environ, {"GREENLIGHT_HEADLESS": "1"}):
            out = self.finish(prUrl="https://gh/pr/7")
            q = out["open"][0]
            self.assertEqual((out["result"]["status"], q["artifact"], q["commentUrl"]), ("awaiting_answers", "verify-warnings", "https://j/c1"))
            self.assertIn("- W2. b.ts:2 — 이름", q["text"])
            self.assertEqual(self.logs()[-1]["status"], "awaiting_answers")
            self.assertEqual(self.begin()["result"]["status"], "awaiting_answers")   # 답이 없으면 진행하지 않는다
            self.cli.answers = {q["id"]: "고친다"}
            args = self.begin()["args"]
        self.assertEqual(args["fixItems"], ["W1. a.ts:1 — 중복 조회", "W2. b.ts:2 — 이름"])
        self.assertEqual(self.ctx()["pendingFix"]["items"], args["fixItems"])

    def test_kept_warnings_complete_and_are_not_asked_again(self):
        self.warned()
        self.finish(prUrl="https://gh/pr/7")
        self.answer("그대로 둔다")
        start = self.begin()
        self.assertEqual(start["args"]["fixItems"], [])
        r = self.end(start["token"], status="completed", metrics=None, prUrl=None)["result"]
        self.assertEqual((r["status"], r["metrics"]["acMet"], r["metrics"]["warningCount"], r["prUrl"]), ("completed", 3, 2, "https://gh/pr/7"))
        self.assertNotIn("manualChecks", r["metrics"])   # run-log에는 수치만 남긴다

    def test_note_or_own_words_narrow_the_warning_fix(self):
        for answer in ({"choice": "고친다", "note": "W2만"}, {"choice": "W2만"}):
            self.warned()
            self.finish()
            qid = m.open_questions(self.ctx())[0]["id"]
            m.upd.update_context(str(self.ctx_file), "K-1", "-", "-", m.upd._now_utc_iso(), questions=[{"id": qid, "answer": answer}])
            items = self.begin(force=True)["args"]["fixItems"]
            self.assertEqual(len(items), 3)
            self.assertRegex(items[-1], r"^작업 담당자 지시 .*: W2만$")

    def test_warning_list_sits_under_the_question_in_jira(self):
        spec = importlib.util.spec_from_file_location("jira_cli", SCRIPT.with_name("pms-cli.py"))
        cli = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cli)
        self.warned()
        self.finish()
        lines = cli.questions_comment(self.ctx()["questions"], ["dev"]).splitlines()
        at = next(i for i, x in enumerate(lines) if x.startswith("- Q-01."))
        self.assertTrue(lines[at].endswith("2건. (blocking)"))
        self.assertEqual(lines[at + 1:at + 3], ["  - W1. a.ts:1 — 중복 조회", "  - W2. b.ts:2 — 이름"])
        self.assertTrue(lines[at + 3].startswith("  - 1번: 고친다"))

    def test_new_verification_asks_about_its_own_warnings(self):
        self.warned()
        self.finish()
        self.answer("고친다")
        self.begin()
        self.warned(["c.ts:3 — 새 경고"], at="2026-12-22T01:00:00Z", questions=self.ctx()["questions"])
        self.assertIn("c.ts:3", self.finish()["open"][0]["text"])
        self.warned([], at="2026-12-22T02:00:00Z")
        self.assertEqual(self.finish()["result"]["status"], "completed")

    def test_warning_count_without_a_list_is_still_asked(self):
        self.warned([])
        self.assertIn("경고 1건", self.finish(metrics={"warningCount": 1})["open"][0]["text"])

    def test_fix_request_reply_says_passed_even_when_warnings_are_asked(self):
        self.pr_fix("c1")
        token = self.begin()["token"]
        self.git_commit("fix(K-1): 검증 지적 수정")
        self.patch_ctx(pendingFix=None, verifyAt="2026-12-22T00:00:00Z", verifyResult={"warnings": ["a.ts:1 — x"]})
        self.assertEqual(self.end(token, status="completed")["result"]["status"], "awaiting_answers")
        self.assertIn("재검증을 통과", FakeGate.replies[0][1])

    def test_stuck_question_mentions_warnings(self):
        self.write(completedSteps=self.IMPL, verifyResult={"warnings": ["a.ts:1 — x"]})
        out = self.end(self.begin()["token"], status="fix_exhausted", unmet=["AC-02"])
        self.assertIn("- a.ts:1 — x", out["open"][0]["text"])
        self.assertEqual(self.ctx()["questions"][0]["items"], ["AC-02"])

    # ---- 수정 요청과 마무리

    def test_fix_request_survives_an_interrupted_run(self):
        self.write(completedSteps=["start", "approach", "test-write", "impl", "verify"])
        first = self.begin(fix=["a.ts:1 — 문구"])
        self.assertEqual(first["args"]["fixItems"], ["a.ts:1 — 문구"])
        self.end(first["token"], status="aborted")
        self.assertEqual(self.begin(force=True)["args"]["fixItems"], ["a.ts:1 — 문구"])
        self.assertEqual(self.begin(force=True, fix=["b.ts:2"])["args"]["fixItems"], ["a.ts:1 — 문구", "b.ts:2"])

    def test_fix_count_continues_until_a_new_request(self):
        self.write(fixAttempts=2)
        self.assertEqual(self.begin(force=True, stop_after="approach")["args"]["fixAttempts"], 2)
        out = self.begin(force=True, fix=["a.ts:1"])
        self.assertEqual((out["args"]["fixAttempts"], out["args"]["stopAfter"]), (0, None))

    # ---- PR의 수정 요청

    def pr_fix(self, *ids, broken=False):
        FakeGate.todo = [{"id": i, "url": f"https://gh/{i}", "thread": None, "items": [f"a.ts:1 — {i}"]} for i in ids]
        FakeGate.replies, FakeGate.broken = [], broken
        self.addCleanup(lambda: (setattr(FakeGate, "todo", []), setattr(FakeGate, "broken", False)))
        self.write(completedSteps=["start", "approach", "test-write", "impl", "verify"], fixAttempts=2)
        subprocess.run(["git", "remote", "add", "origin", "https://example.invalid/r.git"], cwd=self.root, check=True)
        self.git_commit("init")

    def git_commit(self, msg):
        subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "--allow-empty", "-m", msg], cwd=self.root, check=True)

    def patch_ctx(self, **kw):
        m.upd.update_context(str(self.ctx_file), "K-1", "-", "-", m.upd._now_utc_iso(), kw)

    def test_pr_request_is_fixed_once_and_answered(self):
        self.pr_fix("c1")
        with mock.patch.dict(os.environ, {"GREENLIGHT_HEADLESS": "1"}):
            out = self.begin()
            self.assertEqual((out["args"]["fixItems"], out["args"]["fixAttempts"]), (["a.ts:1 — c1 (요청: https://gh/c1)"], 0))
            self.git_commit("fix(K-1): 검증 지적 수정")
            self.patch_ctx(pendingFix=None)
            self.end(out["token"], status="completed")
            self.assertEqual(len(FakeGate.replies), 1)
            self.assertRegex(FakeGate.replies[0][1], r"수정했습니다: [0-9a-f]+\. 재검증을 통과")
            again = self.begin()
        self.assertEqual((again["args"]["fixItems"], len(FakeGate.replies)), ([], 1))

    def test_jira_request_is_fixed_once_and_answered_in_jira_with_a_pr_record(self):
        self.pr_fix()
        self.cli.fixes = [{"id": "j9", "url": "https://j/9", "thread": None, "items": ["재검증 작업을 넣는다"]}]
        out = self.begin()
        self.assertEqual(out["args"]["fixItems"], ["재검증 작업을 넣는다 (요청: https://j/9)"])
        self.git_commit("fix(K-1): 검증 지적 수정")
        self.patch_ctx(pendingFix=None)
        self.end(out["token"], status="completed")
        self.assertEqual([u for u, _ in self.cli.fix_replies], ["https://j/9"])
        self.assertRegex(self.cli.fix_replies[0][1], r"^수정했습니다: [0-9a-f]+\. 재검증을 통과")
        self.assertRegex(FakeGate.replies[0][1], r"^이슈에서 받은 수정 요청입니다\. 수정했습니다")
        self.assertEqual((self.begin()["args"]["fixItems"], len(self.cli.fix_replies)), ([], 1))

    def test_jira_request_works_without_a_pr(self):
        self.write(completedSteps=["start", "test-write", "impl"])
        self.cli.fixes = [{"id": "j9", "url": "https://j/9", "thread": None, "items": ["x"]}]
        self.assertEqual(self.begin()["args"]["fixItems"], ["x (요청: https://j/9)"])

    def test_interrupted_request_survives_and_is_not_answered_early(self):
        self.pr_fix("c1")
        self.end(self.begin()["token"], status="aborted")
        self.assertEqual(FakeGate.replies, [])
        out = self.begin()
        self.assertEqual(len(out["args"]["fixItems"]), 1)
        self.patch_ctx(pendingFix=None)        # 커밋 없이 끝났고 end를 부르지 못했다
        self.begin(force=True)
        self.assertIn("코드를 바꾸지 않고", FakeGate.replies[0][1])

    def test_failed_reply_is_retried_without_fixing_again(self):
        self.pr_fix("c1")
        token = self.begin()["token"]
        self.patch_ctx(pendingFix=None)
        FakeGate.broken = True
        self.assertIn("답글 실패", " ".join(self.end(token, status="completed")["notes"]))
        FakeGate.broken = False
        self.assertEqual((self.begin()["args"]["fixItems"], len(FakeGate.replies)), ([], 1))

    def test_unreadable_pr_does_not_finish_as_completed(self):
        self.pr_fix("c1", broken=True)
        out = self.begin()
        self.assertEqual((out["result"]["status"], out["result"]["retryable"]), ("aborted", True))
        self.assertFalse(m.lock_path(self.root).exists())

    def test_requests_wait_until_implementation(self):
        self.pr_fix("c1", broken=True)
        self.write()
        self.assertEqual(self.begin()["args"]["fixItems"], [])

    # ---- 승인 대기 중의 산출물 수정 요청 (ANSP-88)

    def draft(self, name="spec", text="x", subject="docs(K-1): spec·plan"):
        """산출물을 커밋한다."""
        f = self.root / "work" / "K-1" / f"{name}.md"
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(text, encoding="utf-8")
        for a in (["add", "work"], ["-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", subject]):
            subprocess.run(["git", *a], cwd=self.root, check=True)

    def awaiting(self, *ids, steps=("start", "approach"), **ctx):
        self.pr_fix(*ids)
        self.write(completedSteps=list(steps), **ctx)
        self.draft()

    def test_request_while_awaiting_approval_rewrites_the_artifacts_once(self):
        self.awaiting("c1", questions=[self.question(answer={"choice": "A"})])
        out = self.begin()
        self.assertEqual((out["ready"], out["args"]["completedSteps"], out["args"]["fixItems"]), (True, ["start"], []))
        self.assertEqual(self.ctx()["artifactFix"]["items"], ["a.ts:1 — c1 (요청: https://gh/c1)"])
        self.draft(text="고침")
        m.upd.update_context(str(self.ctx_file), "K-1", "approach", "-", m.upd._now_utc_iso())
        self.end(out["token"], status="awaiting_approval", artifact="spec·plan")
        self.assertNotIn("artifactFix", self.ctx())
        self.assertRegex(FakeGate.replies[0][1], r"^산출물을 고쳤습니다: [0-9a-f]+\. 새 커밋으로 다시 승인을 요청했습니다\.$")
        again = self.begin()
        self.assertEqual((again["args"]["completedSteps"], len(FakeGate.replies)), (["start", "approach"], 1))
        self.assertEqual(self.ctx()["questions"][0]["answer"], {"choice": "A"})

    def test_jira_request_while_awaiting_approval(self):
        self.awaiting()
        self.cli.fixes = [{"id": "j9", "url": "https://j/9", "thread": None, "items": ["AC-02를 나눈다"]}]
        out = self.begin()
        self.assertEqual(self.ctx()["artifactFix"]["items"], ["AC-02를 나눈다 (요청: https://j/9)"])
        m.upd.update_context(str(self.ctx_file), "K-1", "approach", "-", m.upd._now_utc_iso())
        self.end(out["token"], status="awaiting_approval")
        self.assertIn("산출물을 바꾸지 않고", self.cli.fix_replies[0][1])

    def test_l3_request_is_done_when_the_artifact_waits_again(self):
        self.awaiting("c1", steps=["start"], level="L3")   # intent·spec 단계는 approach를 기록하지 않는다
        out = self.begin()
        self.assertIn("artifactFix", self.ctx())
        self.draft(text="고침", subject="docs(K-1): intent 수정")
        self.end(out["token"], status="awaiting_approval", artifact="intent")
        self.assertNotIn("artifactFix", self.ctx())
        self.assertEqual(len(FakeGate.replies), 1)

    def test_interrupted_artifact_fix_continues(self):
        self.awaiting("c1")
        self.end(self.begin()["token"], status="aborted")
        self.assertEqual(FakeGate.replies, [])
        self.assertEqual(self.begin()["args"]["completedSteps"], ["start"])
        self.assertEqual(len(self.ctx()["artifactFix"]["items"]), 1)

    def test_artifact_fix_waits_for_the_question_it_raised(self):
        self.awaiting("c1")
        token = self.begin()["token"]
        m.upd.update_context(str(self.ctx_file), "K-1", "-", "-", m.upd._now_utc_iso(), questions=[{k: v for k, v in self.question(artifact="plan").items() if k != "id"}])
        self.end(token, status="awaiting_answers", stage="approach")
        self.assertIn("artifactFix", self.ctx())
        self.assertEqual(FakeGate.replies, [])

    def test_self_approved_run_says_it_went_on(self):
        self.awaiting("c1")
        out = self.begin()
        self.draft(text="고침")
        m.upd.update_context(str(self.ctx_file), "K-1", "approach", "-", m.upd._now_utc_iso())
        self.end(out["token"], status="plan_ready")
        self.assertRegex(FakeGate.replies[0][1], r"고친 계획으로 이어서 진행했습니다\.$")

    def test_l1_and_unwritten_spec_do_not_take_artifact_requests(self):
        self.pr_fix("c1")
        self.write(completedSteps=["start"])
        self.begin()
        self.assertNotIn("artifactFix", self.ctx())
        self.write(completedSteps=["start"], level="L1")
        self.begin(force=True)
        self.assertNotIn("artifactFix", self.ctx())

    # ---- 외부 실행기가 넘긴 고칠 내용 (GREENLIGHT_FIX_FILE)

    def head(self):
        return subprocess.run(["git", "rev-parse", "HEAD"], cwd=self.root, capture_output=True, text=True, check=True).stdout.strip()

    def fix_file(self, data):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        path = Path(d.name).resolve() / "fix.json"
        path.write_text(data if isinstance(data, str) else json.dumps(data), encoding="utf-8")
        p = mock.patch.dict(os.environ, {"GREENLIGHT_FIX_FILE": str(path)})
        p.start()
        self.addCleanup(p.stop)
        return path

    def ci(self, sha=None, **extra):
        return {"version": 1, "ci": {"headSha": sha or self.head(), "checks": [
            {"name": "server", "conclusion": "failure", "url": "https://gh/run/1"}, {"name": "web", "conclusion": "timed_out"}]}, **extra}

    def finish_fix(self, token):
        self.git_commit("fix(K-1): 검증 지적 수정")
        self.patch_ctx(pendingFix=None)
        return self.end(token, status="completed")

    def test_ci_failure_is_fixed_once_and_answered(self):
        self.pr_fix()
        self.fix_file(self.ci(unknown="무시한다"))
        sha, out = self.head(), self.begin()
        self.assertEqual((out["args"]["fixItems"], out["args"]["fixAttempts"]),
                         (["CI 검사 실패: server (failure), web (timed_out) — 로컬에서 재현해 고친다 (요청: https://gh/run/1)"], 0))
        self.finish_fix(out["token"])
        self.assertEqual([i for i, _ in FakeGate.replies], [f"ci:{sha}"])
        again = self.begin()
        self.assertEqual((again["args"]["fixItems"], again["notes"], len(FakeGate.replies)), ([], [], 1))

    def test_interrupted_ci_fix_continues_without_the_file(self):
        self.pr_fix()
        path = self.fix_file(self.ci())
        first = self.begin()
        self.end(first["token"], status="aborted")
        path.unlink()
        with mock.patch.dict(os.environ):
            del os.environ["GREENLIGHT_FIX_FILE"]
            self.assertEqual(self.begin()["args"]["fixItems"], first["args"]["fixItems"])

    def test_ci_failure_of_an_older_commit_is_noted_only(self):
        self.pr_fix()
        self.fix_file(self.ci())
        self.git_commit("그 뒤 커밋")
        out = self.begin()
        self.assertEqual(out["args"]["fixItems"], [])
        self.assertIn("새 커밋이 있다", " ".join(out["notes"]))
        self.assertNotIn("prFixes", self.ctx())

    def test_ci_failure_of_an_unknown_commit_is_still_fixed(self):
        self.pr_fix()
        self.fix_file(self.ci("a" * 40))
        self.assertEqual(len(self.begin()["args"]["fixItems"]), 1)

    def test_review_is_requested_by_number_and_fixed_once(self):
        self.pr_fix()
        FakeGate.reviews = {60: {"id": "v60", "url": "https://gh/v60", "thread": None, "items": ["전체 의견", "a.ts:3 — 줄"]}}
        self.addCleanup(setattr, FakeGate, "reviews", {})
        self.fix_file({"version": 1, "reviews": [{"id": 60}, {"id": 60}]})
        out = self.begin()
        self.assertEqual(out["args"]["fixItems"], ["전체 의견 (요청: https://gh/v60)", "a.ts:3 — 줄 (요청: https://gh/v60)"])
        self.finish_fix(out["token"])
        self.assertEqual((self.begin()["args"]["fixItems"], [i for i, _ in FakeGate.replies]), ([], ["v60"]))

    def test_unreadable_review_is_retryable(self):
        self.pr_fix(broken=True)
        self.fix_file({"version": 1, "reviews": [{"id": 60}]})
        out = self.begin()
        self.assertEqual((out["result"]["status"], out["result"]["retryable"]), ("aborted", True))

    def test_bad_fix_file_aborts_without_retry(self):
        self.pr_fix()
        path = self.fix_file("{}")
        sha = "a" * 40
        bad = ["", "[]", "{}", {"version": 2}, {"version": "1"}, {"version": True}, {"version": 1, "ci": []}, {"version": 1, "reviews": {}},
               {"version": 1, "ci": {"headSha": "abc1234", "checks": [{"name": "x"}]}}, {"version": 1, "ci": {"headSha": sha, "checks": []}},
               {"version": 1, "ci": {"headSha": sha, "checks": [{"url": "u"}]}}, {"version": 1, "reviews": [{"id": "60"}]}, {"version": 1, "reviews": [60]}]
        for data in [*bad, None]:
            with self.subTest(data=data):
                if data is None:
                    path.unlink()
                else:
                    path.write_text(data if isinstance(data, str) else json.dumps(data), encoding="utf-8")
                r = self.begin()["result"]
                self.assertEqual((r["status"], r["retryable"]), ("aborted", False))
                self.assertIn("GREENLIGHT_FIX_FILE", r["reason"])
                self.assertFalse(m.lock_path(self.root).exists())

    def test_fix_file_waits_until_implementation(self):
        self.pr_fix()
        self.write()
        self.fix_file(self.ci())
        out = self.begin()
        self.assertEqual(out["args"]["fixItems"], [])
        self.assertIn("구현이 아직", " ".join(out["notes"]))
        self.assertNotIn("prFixes", self.ctx())
        self.write(completedSteps=["start", "approach", "test-write", "impl"])
        self.assertEqual(len(self.begin(force=True)["args"]["fixItems"]), 1)

    def test_unreadable_result_is_aborted_and_releases(self):
        token = self.begin(pid=os.getpid())["token"]
        for text in ("", "null", "{}"):
            self.assertEqual(m.end("K-1", self.ctx_file, token, text)["result"]["status"], "aborted")
        self.assertFalse(m.lock_path(self.root).exists())

    def test_approve_line_uses_artifact_commit(self):
        f = self.root / "work" / "K-1" / "plan.md"
        f.parent.mkdir(parents=True)
        f.write_text("x", encoding="utf-8")
        git = ["git", "-c", "user.name=t", "-c", "user.email=t@t"]
        subprocess.run([*git, "add", "work"], cwd=self.root, check=True)
        subprocess.run([*git, "commit", "-qm", "plan"], cwd=self.root, check=True)
        sha = m._git(self.root, "log", "-1", "--format=%h")
        out = self.end(self.begin()["token"], status="awaiting_approval", stage="approach", artifact="spec·plan")
        self.assertEqual(out["approveLine"], f"APPROVE plan {sha}")
        self.assertEqual(self.logs()[-1]["awaitingKind"], None)

    def test_context_fields(self):
        def upd(*a):
            return m.upd.main(["x", "K-1", "-", "-", str(self.ctx_file), *a])
        self.assertEqual(upd("--patch", '{"refinedAt":true}'), 0)
        self.assertRegex(self.ctx()["refinedAt"], r"^\d{4}-.*Z$")


class IssueRefreshTest(AutoRunCase):
    """시작한 뒤 고친 이슈 본문을 다음 실행이 읽는다 (ANSP-132)."""

    ISSUE = {"key": "K-1", "summary": "제목", "status": "진행 중", "description": "h2. 수용 기준\n* 하나\n* 둘",
             "attachments": [{"id": "1", "filename": "화면.png"}],
             "issuelinks": [{"id": "9", "type": {"name": "Blocks"}, "inwardIssue": {"key": "K-0", "fields": {"status": {"name": "할 일"}}}}]}

    def setUp(self):
        super().setUp()
        self.cli.issue = json.loads(json.dumps(self.ISSUE))

    def start(self, steps, **ctx):
        self.write(completedSteps=steps, cachedIssue={**self.ISSUE, "fetchedAt": "2026-12-18T00:00:00Z"}, **ctx)

    def edit(self, text="h2. 수용 기준\n* 하나\n* 셋"):
        self.cli.issue["description"] = text

    def ask(self, steps=("start", "approach", "test-write", "impl", "verify"), **ctx):
        self.start(list(steps), **ctx)
        self.edit()
        return self.begin()

    def test_unchanged_issue_writes_nothing(self):
        self.start(["start", "approach"])
        self.cli.issue["status"] = "완료"   # 상태와 앞 이슈의 진행은 본문이 아니다
        self.cli.issue["issuelinks"][0]["inwardIssue"]["fields"]["status"]["name"] = "완료"
        self.cli.issue["attachments"].append({"id": "2", "filename": "K-1.spec.md"})   # 플러그인이 올린 사본
        before = self.ctx_file.read_text(encoding="utf-8")
        out = self.begin()
        self.assertEqual((out["ready"], out["notes"]), (True, []))
        self.assertEqual(self.ctx_file.read_text(encoding="utf-8"), before)

    def test_part_the_cache_never_had_is_not_a_change(self):
        self.write(cachedIssue={"key": "K-1", "summary": "제목", "description": self.ISSUE["description"], "fetchedAt": "2026-12-18T00:00:00Z"})
        self.assertEqual(self.begin()["notes"], [])

    def test_before_start_is_not_read(self):
        self.start([])
        self.assertTrue(self.begin()["ready"])
        self.assertEqual(self.cli.calls, [])

    def test_changed_issue_before_spec_is_used(self):
        answered = self.question(artifact="spec", answer={"choice": "A"})
        self.start(["start"], questions=[answered])
        self.edit()
        out = self.begin()
        self.assertTrue(out["ready"])
        self.assertIn("본문", out["notes"][0])
        self.assertIn("셋", self.ctx()["cachedIssue"]["description"])
        self.assertEqual(self.ctx()["questions"], [answered])

    def test_l1_uses_it_until_tests_are_written(self):
        self.start(["start"], level="L1")
        self.edit()
        self.assertTrue(self.begin(force=True)["ready"])
        self.start(["start", "test-write"], level="L1")
        self.assertIn("ask", self.begin(force=True))

    def test_attachment_and_link_changes_count(self):
        self.start(["start"])
        self.cli.issue["attachments"].append({"id": "3", "filename": "새 화면.png"})
        self.cli.issue["issuelinks"] = []
        note = self.begin()["notes"][0]
        self.assertIn("첨부", note)
        self.assertIn("연결된 이슈", note)

    def test_changed_issue_after_spec_is_asked_and_nothing_moves(self):
        out = self.ask()
        q = out["ask"][0]
        self.assertEqual(q["artifact"], "issue-changed")
        self.assertIn("삭제: * 둘", q["text"])
        self.assertIn("추가: * 셋", q["text"])
        ctx = self.ctx()
        self.assertIn("둘", ctx["cachedIssue"]["description"])
        self.assertEqual(ctx["completedSteps"], ["start", "approach", "test-write", "impl", "verify"])
        self.begin()   # 답하기 전에 다시 불러도 질문은 하나다
        self.assertEqual(len(self.ctx()["questions"]), 1)

    def test_written_l3_intent_counts_as_spec(self):
        self.start(["start"], level="L3")
        (self.root / "work" / "K-1").mkdir(parents=True)
        (self.root / "work" / "K-1" / "intent.md").write_text("x", encoding="utf-8")
        for a in (["add", "work"], ["-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "docs(K-1): intent"]):
            subprocess.run(["git", *a], cwd=self.root, check=True)
        self.edit()
        self.assertIn("ask", self.begin())

    def test_headless_question_goes_to_jira(self):
        with mock.patch.dict(os.environ, {"GREENLIGHT_HEADLESS": "1"}):
            out = self.ask()
        self.assertEqual((out["result"]["status"], out["result"]["stage"]), ("awaiting_answers", "approach"))
        self.assertEqual(out["open"][0]["commentUrl"], "https://j/c1")

    def test_reflect_restarts_from_spec_and_keeps_records(self):
        old = self.question(answer={"choice": "A"})
        self.ask(questions=[old], planApproval={"sha": "x"}, verifyResult={"acMet": 1})
        self.answer("반영한다")
        out = self.begin()
        ctx = self.ctx()
        self.assertEqual((out["ready"], out["args"]["completedSteps"]), (True, ["start"]))
        self.assertIn("셋", ctx["cachedIssue"]["description"])
        self.assertNotIn("planApproval", ctx)
        self.assertIn("추가: * 셋", ctx["issueChange"]["changes"])
        self.assertEqual((ctx["questions"][0], ctx["verifyResult"]), (old, {"acMet": 1}))
        self.end(out["token"], status="awaiting_approval")
        self.assertTrue(self.begin()["ready"])   # 같은 본문을 다시 묻지 않는다

    def test_own_words_reflect_with_the_note(self):
        self.ask()
        self.answer("셋만 반영")
        self.begin()
        self.assertEqual(self.ctx()["issueChange"]["note"], "셋만 반영")

    def test_keep_goes_on_and_is_not_asked_again(self):
        self.ask()
        self.answer("반영하지 않는다")
        out = self.begin()
        self.assertTrue(out["ready"])
        self.assertIn("verify", out["args"]["completedSteps"])
        self.assertIn("둘", self.ctx()["cachedIssue"]["description"])
        self.end(out["token"], status="completed")
        self.assertTrue(self.begin(force=True)["ready"])
        self.edit("또 바꿈")
        self.assertIn("또 바꿈", self.begin(force=True)["ask"][0]["text"])

    def test_keep_does_not_cover_a_later_edit(self):
        self.ask()
        self.answer("반영하지 않는다")
        self.edit("또 바꿈")
        self.assertIn("또 바꿈", self.begin()["ask"][0]["text"])

    def test_unreadable_issue_goes_on_and_says_so(self):
        self.start(["start", "approach"])
        self.cli.issue = None
        out = self.begin()
        self.assertTrue(out["ready"])
        self.assertIn("저장한 이슈 내용", out["notes"][0])
        self.assertIn("HTTP 503", self.ctx()["issueUnread"]["reason"])
        self.assertIn("저장한 이슈 내용", self.end(out["token"], status="completed")["notes"][0])
        self.cli.issue = dict(self.ISSUE)
        self.begin()
        self.assertNotIn("issueUnread", self.ctx())

    def test_reflect_waits_until_the_issue_is_readable(self):
        self.ask()
        self.answer("반영한다")
        self.cli.issue = None
        out = self.begin()
        self.assertEqual((out["result"]["status"], out["result"]["retryable"]), ("aborted", True))
        self.cli.issue = {**self.ISSUE, "description": "새 본문"}
        self.assertEqual(self.begin()["args"]["completedSteps"], ["start"])

    def test_recording_tests_ends_the_change(self):
        self.start(["start", "approach"], issueChange={"changes": ["x"]})
        m.upd.update_context(str(self.ctx_file), "K-1", "test-write", "-", m.upd._now_utc_iso())
        self.assertNotIn("issueChange", self.ctx())



class SyncBaseTest(unittest.TestCase):
    """sync-base: 실제 git 저장소와 원격."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        top = Path(self.tmp.name).resolve()
        self.remote, self.wt, self.other = top / "r.git", top / "wt", top / "other"
        subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(self.remote)], check=True)
        subprocess.run(["git", "clone", "-q", str(self.remote), str(self.wt)], check=True, capture_output=True)
        self.commit(self.wt, "a.txt", "1\n", "base", "main")
        subprocess.run(["git", "clone", "-q", str(self.remote), str(self.other)], check=True, capture_output=True)
        self.git(self.wt, "checkout", "-q", "-b", "feature/K-1")
        self.commit(self.wt, "work/K-1/plan.md", "plan\n", "docs", "feature/K-1")
        self.ctx()

    def git(self, where, *a):
        return subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", *a], cwd=where, check=True,
                              capture_output=True, text=True).stdout.strip()

    def commit(self, where, name, text, msg, push=None):
        f = where / name
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(text, encoding="utf-8")
        self.git(where, "config", "user.name", "t")
        self.git(where, "config", "user.email", "t@t")
        self.git(where, "add", name)
        self.git(where, "commit", "-qm", msg)
        if push:
            self.git(where, "push", "-q", "origin", f"HEAD:refs/heads/{push}")

    def ctx(self, **extra):
        self.ctx_file = self.wt / ".greenlight-context.json"
        self.ctx_file.write_text(json.dumps({"taskId": "K-1", "repoRoot": str(self.wt), "completedSteps": ["start", "approach"], **extra}), encoding="utf-8")

    def sync(self, stack_on=None):
        with mock.patch.dict(os.environ):
            os.environ.pop("CLAUDE_PID", None)
            return m.sync_base("K-1", self.ctx_file, None, stack_on)

    def test_moves_pushed_branch_and_next_push_works(self):
        self.assertEqual(self.sync(), {"status": "synced", "moved": False, "pushed": False})
        self.commit(self.other, "b.txt", "1\n", "other", "main")
        self.assertEqual(self.sync(), {"status": "synced", "moved": True, "pushed": True})
        self.commit(self.wt, "c.txt", "1\n", "test(K-1)")
        self.git(self.wt, "push", "-q", "origin", "feature/K-1")   # 전에는 여기서 거절됐다

    def test_conflict_restores_branch(self):
        self.commit(self.wt, "a.txt", "mine\n", "x", "feature/K-1")
        self.commit(self.other, "a.txt", "theirs\n", "y", "main")
        before = self.git(self.wt, "rev-parse", "HEAD")
        out = self.sync()
        self.assertEqual(out["status"], "conflict")
        self.assertIn("a.txt", out["reason"])
        self.assertEqual((self.git(self.wt, "rev-parse", "HEAD"), self.git(self.wt, "branch", "--show-current")), (before, "feature/K-1"))

    def test_rejected_push_restores_branch(self):
        hook = self.remote / "hooks" / "pre-receive"
        hook.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8", newline="\n")
        hook.chmod(0o755)
        before = self.git(self.wt, "rev-parse", "HEAD")
        # base를 앞세우는 push도 막히므로 원격 저장소에 직접 넣는다
        self.commit(self.other, "b.txt", "1\n", "other")
        subprocess.run(["git", "fetch", "-q", str(self.other), "+HEAD:refs/heads/main"], cwd=self.remote, check=True, capture_output=True)
        self.assertEqual(self.sync()["status"], "error")
        self.assertEqual(self.git(self.wt, "rev-parse", "HEAD"), before)

    def test_never_overwrites_remote_commits(self):
        self.git(self.other, "fetch", "-q", "origin")
        self.git(self.other, "checkout", "-q", "feature/K-1")
        self.commit(self.other, "d.txt", "1\n", "someone", "feature/K-1")
        theirs = self.git(self.other, "rev-parse", "HEAD")
        self.assertEqual(self.sync()["status"], "diverged")
        self.assertEqual(self.git(self.remote, "rev-parse", "feature/K-1"), theirs)

    def test_skips_when_dirty_or_tests_committed(self):
        (self.wt / "a.txt").write_text("dirty\n", encoding="utf-8")
        self.assertEqual(self.sync()["status"], "skipped")
        self.git(self.wt, "checkout", "a.txt")
        self.ctx(completedSteps=["start", "approach", "test-write"])
        self.assertEqual(self.sync()["status"], "skipped")

    def test_stack_on_records_previous_branch(self):
        self.git(self.wt, "checkout", "-q", "-b", "feature/K-0", "main")
        self.commit(self.wt, "k0.txt", "1\n", "k0")
        prev = self.git(self.wt, "rev-parse", "HEAD")
        self.git(self.wt, "checkout", "-q", "feature/K-1")
        self.assertEqual(self.sync("K-0")["status"], "synced")
        got = json.loads(self.ctx_file.read_text(encoding="utf-8"))["stackedOn"]
        self.assertEqual(got, {"key": "K-0", "branch": "feature/K-0", "sha": prev})

    def test_refuses_while_auto_is_running(self):
        m.lock_path(self.wt).write_text(json.dumps({"token": "x", "pid": os.getpid()}), encoding="utf-8")
        self.assertEqual(self.sync()["status"], "already_running")


if __name__ == "__main__":
    unittest.main()
