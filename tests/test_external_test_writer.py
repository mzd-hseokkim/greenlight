"""외부 테스트 작성 세션 (GREENLIGHT_EXTERNAL_TEST_WRITER=1): 요청 → 처리 → 이어 가기를 실제 git 저장소와 실제 workflow로 시험한다.

계약: docs/run-log/README.md "테스트 작성 세션 분리".
"""
import json
import os
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import test_auto_run as base

m = base.m
SCRIPTS = Path(__file__).resolve().parent.parent / "scripts"
WORKFLOW = Path(__file__).resolve().parent / "fixtures" / "run-workflow.js"
HOOKS = SCRIPTS.parent / "hooks" / "scripts"
ON = {"GREENLIGHT_EXTERNAL_TEST_WRITER": "1"}
TESTED = ["start", "approach", "test-write"]
IMPL = [*TESTED, "impl"]
PASS = {"acTotal": 5, "acMet": 5, "acUnmet": 0, "acUnverified": 0, "checksPassed": True, "criticalCount": 0, "warningCount": 0,
        "infoCount": 0, "issueResolved": "resolved"}
OK_VERIFY = {"metrics": PASS, "unmet": []}
UNMET = {"metrics": {**PASS, "acMet": 4, "acUnmet": 1, "checksPassed": False}, "unmet": ["AC-02 취소 권한"], "completedStepsAfter": []}
FIXED = {"converged": True, "innerLoopIterations": 1}
KEEP_OR_FIX = [{"label": "고친다", "fixesTest": True}, {"label": "그대로 둔다", "fixesTest": False}]


def dispute(text="a.test.ts가 spec과 반대다", kind="dispute"):
    return {"result": "failed", "testDispute": text, "testDisputeKind": kind}


class Gate(base.FakeGate):
    code, out = 0, {"ok": True}

    @classmethod
    def check(cls, key, artifact, level, risk):
        return cls.code, cls.out


class ExternalTestWriter(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        self.file = self.root / ".greenlight-context.json"
        self.git("init", "-q")
        self.git("config", "user.email", "t@example.com")
        self.git("config", "user.name", "t")
        self.head = self.commit("src/a.test.ts", "old\n")
        self.write(completedSteps=TESTED)
        self.cli = base.FakeCli()
        real = m._load
        env = {k: v for k, v in os.environ.items() if not k.startswith(("GREENLIGHT_", "JIRA_TASK_")) and k not in ("CLAUDE_PID", "AGENT_ROLE")}
        for p in (mock.patch.object(m, "_load", lambda n: {"sdlc-gate.py": Gate, "pms-cli.py": self.cli}.get(n) or real(n)),
                  mock.patch.dict(os.environ, {**env, **ON}, clear=True), mock.patch.multiple(Gate, code=0, out={"ok": True})):
            p.start()
            self.addCleanup(p.stop)

    def git(self, *a):
        return subprocess.run(["git", *a], cwd=self.root, check=True, capture_output=True, text=True).stdout.strip()

    def commit(self, rel, text):
        f = self.root / rel
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(text, encoding="utf-8")
        self.git("add", rel)
        self.git("commit", "-q", "-m", rel)
        return self.git("rev-parse", "HEAD")

    def write(self, **ctx):
        self.file.write_text(json.dumps({"taskId": "K-1", "repoRoot": str(self.root), "worktreePath": str(self.root), "level": "L2",
                                         "test-writeAt": "2026-01-01T00:00:00Z", **ctx}), encoding="utf-8")

    def ctx(self):
        return json.loads(self.file.read_text(encoding="utf-8"))

    def patch(self, **kw):
        self.file.write_text(json.dumps({**self.ctx(), **kw}), encoding="utf-8")

    def begin(self, **opt):
        return m.begin("K-1", self.file, {"no_ask": True, "fix": [], "pid": None, "force": True, "stop_after": None, **opt})

    def auto(self, **replies):
        """auto 한 번: begin → workflow → end. 단계 호출 기록은 self.calls에 남는다."""
        start = self.begin()
        self.calls = []
        if not start["ready"]:
            return start
        p = subprocess.run(["node", str(WORKFLOW)], input=json.dumps({"args": start["args"], "replies": {k.replace("_", "-"): v for k, v in replies.items()}}),
                           capture_output=True, text=True, encoding="utf-8")
        self.assertEqual(p.returncode, 0, p.stderr)
        run = json.loads(p.stdout)
        self.calls = run["calls"]
        for step in run["result"]["completedSteps"]:   # 단계가 context에 남기는 기록을 대신한다
            if step not in self.ctx()["completedSteps"]:
                self.patch(completedSteps=[*self.ctx()["completedSteps"], step])
        return m.end("K-1", self.file, start["token"], json.dumps(run["result"]))

    def steps(self):
        return [c["step"] for c in self.calls]

    def update(self, *args, role="test-writer"):
        env = {**os.environ, **({"AGENT_ROLE": role} if role else {})}
        return subprocess.run([sys.executable, str(SCRIPTS / "context-update.py"), "K-1", *args[:2], str(self.file), *args[2:]],
                              capture_output=True, text=True, encoding="utf-8", env=env)

    def rule(self, role="test-writer", **result):
        return self.update("-", "-", "--test-write-result", json.dumps(result), role=role)

    def fix_test(self, text):
        sha = self.commit("src/a.test.ts", text)
        p = self.rule(ruling="fixed", commit=sha, reason="AC-02", changes=["src/a.test.ts — 기대값"])
        self.assertEqual(p.returncode, 0, p.stderr)
        return sha

    def ask(self, options=KEEP_OR_FIX):
        p = self.update("-", "-", "--questions", json.dumps({"artifact": "test-write", "text": "AC-02의 기대값이 맞나?", "options": options}))
        self.assertEqual(p.returncode, 0, p.stderr)

    def answer(self, choice, note=None):
        q = m.open_questions(self.ctx())[0]
        m.upd.update_context(str(self.file), "K-1", "-", "-", m.upd._now_utc_iso(),
                             questions=[{"id": q["id"], "answer": {"choice": choice, "note": note}}])

    def logs(self):
        return [json.loads(x) for x in (self.root / "docs" / "run-log" / "_index.jsonl").read_text(encoding="utf-8").splitlines()]

    # ---- 끄면 지금과 같다

    def test_off_runs_the_test_writer_agent_and_leaves_no_request(self):
        self.write(completedSteps=TESTED, testWriteRequest={"id": "TW-old", "kind": "dispute", "stage": "impl", "items": ["x"]})
        for value in ({}, {"GREENLIGHT_EXTERNAL_TEST_WRITER": "0"}):
            with mock.patch.dict(os.environ, value):
                if not value:
                    del os.environ["GREENLIGHT_EXTERNAL_TEST_WRITER"]
                self.patch(completedSteps=TESTED)
                self.assertFalse({"externalTestWriter", "testRulings", "checksFailed"} & set(self.begin()["args"]))
                out = self.auto(impl=[dispute(), {}], test_write=[{"gateStatus": "approved", "disputeRuling": "fixed", "disputeCommit": "abc1234"}], verify=[OK_VERIFY])
            self.assertEqual((out["result"]["status"], self.steps()), ("completed", ["impl", "test-write", "impl", "verify"]))
            self.assertFalse({"testWriteRequest", "testRulings"} & set(self.ctx()))
            self.assertFalse([c for c in self.calls if "testDisputeKind" in c["prompt"]])

    # ---- 요청 → 처리 → 이어 가기

    def test_impl_dispute(self):
        out = self.auto(impl=[dispute()])
        req = self.ctx()["testWriteRequest"]
        self.assertEqual((out["result"]["status"], out["result"]["testWriteRequest"]), ("test_write_needed", req))
        self.assertEqual((req["kind"], req["stage"], req["items"], req["head"], req["round"]), ("dispute", "impl", ["a.test.ts가 spec과 반대다"], self.head, 1))
        self.assertEqual((self.logs()[-1]["status"], self.logs()[-1]["stoppedAt"]), ("test_write_needed", "impl"))
        self.assertEqual((out["open"], self.cli.calls), ([], []))   # 질문도 아니고 Jira에도 올리지 않는다
        # 결과가 없으면 같은 요청을 다시 준다
        again = self.begin()
        self.assertEqual((again["ready"], again["result"]["testWriteRequest"]["id"]), (False, req["id"]))
        sha = self.fix_test("new\n")
        self.assertEqual(self.ctx()["completedSteps"], TESTED)
        out = self.auto(impl=[{}], verify=[OK_VERIFY])
        self.assertEqual((out["result"]["status"], self.steps()), ("completed", ["impl", "verify"]))
        self.assertIn(f"테스트를 고쳤다 ({sha[:7]}): src/a.test.ts — 기대값", self.calls[0]["prompt"])
        self.assertNotIn("testWriteRequest", self.ctx())

    def test_verify_fix_dispute_keeps_items_and_attempts(self):
        self.write(completedSteps=IMPL, fixAttempts=1)
        out = self.auto(verify=[UNMET], verify_fix=[dispute()])
        self.assertEqual((out["result"]["status"], out["result"]["stage"]), ("test_write_needed", "verify-fix"))
        self.fix_test("new\n")
        args = self.begin()["args"]
        self.assertEqual((args["fixItems"], args["fixAttempts"], args["checksFailed"], args["completedSteps"]), (["AC-02 취소 권한"], 1, True, IMPL))
        out = self.auto(verify_fix=[FIXED], verify=[OK_VERIFY])
        self.assertEqual((out["result"]["status"], out["result"]["fixAttempts"], self.steps()), ("completed", 2, ["verify-fix", "verify"]))
        self.assertIn("- AC-02 취소 권한", self.calls[0]["prompt"])
        self.assertIn("직전 검증이 검사 명령 실패로 끝났다", self.calls[0]["prompt"])
        self.assertIn("테스트를 고쳤다", self.calls[0]["prompt"])

    def test_missing_test(self):
        self.write(completedSteps=IMPL)
        out = self.auto(verify=[{**UNMET, "missingTests": ["AC-02 테스트 없음"]}])
        req = out["result"]["testWriteRequest"]
        self.assertEqual((req["kind"], req["stage"], req["items"]), ("missing-test", "verify-fix", ["AC-02 테스트 없음"]))
        self.fix_test("added\n")
        out = self.auto(verify_fix=[FIXED], verify=[OK_VERIFY])
        self.assertEqual((out["result"]["status"], out["result"]["fixAttempts"], self.steps()), ("completed", 1, ["verify-fix", "verify"]))
        self.assertIn("빠진 테스트를 더했다", self.calls[0]["prompt"])

    def test_cleanup(self):
        self.write(completedSteps=IMPL)
        out = self.auto(verify=[UNMET], verify_fix=[dispute("a.test.ts의 안 쓰는 import", "cleanup")])
        self.assertEqual(out["result"]["testWriteRequest"]["kind"], "cleanup")
        self.fix_test("clean\n")
        self.assertEqual(self.auto(verify_fix=[FIXED], verify=[OK_VERIFY])["result"]["status"], "completed")
        self.assertIn("테스트 파일을 정리했다", self.calls[0]["prompt"])

    def test_verify_record_is_removed_with_the_request(self):
        # 검증 뒤 수정 요청이 테스트 이견이 됐다. verify가 남아 있으면 테스트 커밋이 hook에 막힌다
        agg = self.root / "main" / ".greenlight-context.json"
        agg.parent.mkdir()
        agg.write_text(json.dumps({"tasks": [{"taskId": "K-1", "completedSteps": [*IMPL, "verify"]}]}), encoding="utf-8")
        self.write(completedSteps=[*IMPL, "verify"], repoRoot=str(agg.parent), pendingFix={"items": ["a.ts:1"]})
        self.auto(verify_fix=[dispute()])
        self.assertEqual(self.ctx()["completedSteps"], IMPL)
        self.assertEqual(json.loads(agg.read_text(encoding="utf-8"))["tasks"][0]["completedSteps"], IMPL)

    # ---- 처음 쓰는 테스트

    def test_first_tests_are_requested_after_the_plan_is_approved(self):
        self.write(completedSteps=["start", "approach"])
        with mock.patch.multiple(Gate, code=1, out={"rejected": [], "howto": "PR에 APPROVE plan"}):
            r = self.auto()["result"]
        self.assertEqual((r["status"], r["artifact"], r["gateDetail"]), ("awaiting_approval", "spec·plan", "PR에 APPROVE plan"))
        self.assertNotIn("testWriteRequest", self.ctx())
        with mock.patch.object(Gate, "check", side_effect=RuntimeError("HTTP 503")):
            self.assertEqual((self.begin()["result"]["status"], self.begin()["result"]["retryable"]), ("aborted", True))
        r = self.auto()["result"]
        self.assertEqual((r["status"], r["stage"], r["testWriteRequest"]["kind"]), ("test_write_needed", "test-write", "initial"))
        self.assertIn("initial", self.ctx()["testWriteRequest"]["kind"])
        self.assertEqual(self.rule(ruling="upheld", reason="x").returncode, 2)   # 처음 쓰는 테스트는 단계 기록으로 끝낸다
        self.assertEqual(self.update("test-write", "-").returncode, 0)
        self.assertNotIn("testWriteRequest", self.ctx())
        self.assertEqual((self.auto(impl=[{}], verify=[OK_VERIFY])["result"]["status"], self.steps()), ("completed", ["impl", "verify"]))

    def test_first_tests_reached_inside_a_run(self):
        self.write(level="L1", completedSteps=[])
        r = self.auto(start=[{"level": "L1"}])["result"]
        self.assertEqual((r["status"], self.ctx()["testWriteRequest"]["kind"]), ("test_write_needed", "initial"))
        self.assertTrue(self.begin(stop_after="approach")["ready"])   # 계획까지만 실행하면 테스트를 기다리지 않는다

    # ---- 판정과 상한

    def test_same_dispute_after_upheld_goes_to_a_person(self):
        self.auto(impl=[dispute()])
        self.assertEqual(self.rule(ruling="upheld", reason="AC-03").returncode, 0)
        out = self.auto(impl=[dispute()])
        self.assertEqual((out["result"]["status"], out["open"][0]["artifact"]), ("awaiting_answers", "test-dispute"))
        self.assertIn("테스트가 맞다고 봤다 — AC-03", out["open"][0]["text"])
        self.assertNotIn("testWriteRequest", self.ctx())

    def test_other_kind_after_upheld_is_still_ruled(self):
        self.auto(impl=[dispute("안 쓰는 import", "cleanup")])
        self.rule(ruling="upheld", reason="기대값을 바꿔야 한다")
        self.assertEqual(self.auto(impl=[dispute()])["result"]["testWriteRequest"]["round"], 2)

    def test_cap_is_kept_across_sessions(self):
        for n in (1, 2, 3):
            self.assertEqual(self.auto(impl=[dispute()])["result"]["testWriteRequest"]["round"], n)
            self.fix_test(f"v{n}\n")
        out = self.auto(impl=[dispute()])
        self.assertEqual((out["result"]["status"], out["open"][0]["artifact"]), ("awaiting_answers", "test-dispute"))
        self.answer("테스트를 고친다")   # 사람이 정했으므로 다시 센다. 단계 기록은 지우지 않는다
        r = self.begin()["result"]
        self.assertEqual((r["status"], r["testWriteRequest"]["round"], r["testWriteRequest"]["questionId"], r["completedSteps"]), ("test_write_needed", 1, "Q-01", TESTED))

    def test_rulings_are_cleared_when_verify_is_recorded(self):
        self.write(completedSteps=IMPL, testRulings={"verify-fix": {"count": 3}})
        with mock.patch.object(m.upd, "_verify_errors", lambda *a: []):
            m.upd.update_context(str(self.file), "K-1", "verify", "-", "2026-01-02T00:00:00Z")
        self.assertNotIn("testRulings", self.ctx())

    # ---- 사람의 답 (ANSP-112)

    def test_answer_fix_becomes_one_request(self):
        self.write(completedSteps=IMPL, fixAttempts=1)
        self.auto(verify=[UNMET], verify_fix=[dispute()])
        old = self.ctx()["testWriteRequest"]["id"]
        self.ask()
        self.assertEqual(self.begin()["result"]["status"], "awaiting_answers")
        self.answer("고친다", "400으로")
        req = self.begin()["result"]["testWriteRequest"]
        self.assertEqual((req["questionId"], req["stage"], req["round"], req["items"][0]), ("Q-01", "verify-fix", 1, "a.test.ts가 spec과 반대다"))
        self.assertIn("고친다 (400으로)", req["items"][1])
        self.assertNotEqual(req["id"], old)
        self.assertTrue(self.ctx()["questions"][0]["appliedAt"])
        self.fix_test("400\n")
        args = self.begin()["args"]   # 답을 또 반영하지 않는다
        self.assertEqual((args["fixItems"], args["fixAttempts"]), (["AC-02 취소 권한"], 1))
        self.assertNotIn("testWriteRequest", self.ctx())

    def test_answer_keep_continues_with_that_ruling(self):
        self.auto(impl=[dispute()])
        self.ask()
        self.answer("그대로 둔다", "정책이 그렇다")
        out = self.auto(impl=[dispute()])
        self.assertIn("테스트를 그대로 두기로 했다 — Q-01 그대로 둔다 (정책이 그렇다)", self.calls[0]["prompt"])
        self.assertEqual(out["result"]["status"], "awaiting_answers")   # 같은 이견은 요청이 아니라 사람에게 간다
        self.assertNotIn("testWriteRequest", self.ctx())

    def test_answer_without_a_pending_request(self):
        # 요청 없이 남은 질문(켜기 전에 물었으면 fixesTest도 없다)과 글로 쓴 답은 테스트 작성 세션이 판단한다
        for options, choice in ((base.OPTS, "A"), (KEEP_OR_FIX, "404로 바꿔 줘")):
            self.write(completedSteps=IMPL, questions=[{"id": "Q-01", "artifact": "test-write", "text": "?", "options": options,
                                                       "askedAt": "2030-01-01T00:00:00Z", "answeredAt": "2030-01-01T00:00:00Z", "answer": {"choice": choice}}])
            req = self.begin()["result"]["testWriteRequest"]
            self.assertEqual((req["kind"], req["stage"], req["head"]), ("dispute", "verify-fix", self.head))
            self.assertIn(choice, req["items"][0])

    def test_answers_already_used_by_a_stage_are_left_alone(self):
        q = {"id": "Q-01", "artifact": "test-write", "text": "?", "options": KEEP_OR_FIX, "answer": {"choice": "고친다"}}
        for asked, answered in (("2025-12-31T00:00:00Z", "2025-12-31T01:00:00Z"), ("2026-01-01T01:00:00Z", "2026-01-01T02:00:00Z")):
            self.write(completedSteps=IMPL, implAt="2026-01-02T00:00:00Z", questions=[{**q, "askedAt": asked, "answeredAt": answered}])
            self.assertTrue(self.begin()["ready"])

    def test_test_dispute_answer_keep(self):
        self.auto(impl=[dispute()])
        self.rule(ruling="upheld", reason="AC-03")
        self.auto(impl=[dispute()])
        self.answer("테스트가 맞다")
        args = self.begin()["args"]
        self.assertEqual(args["completedSteps"], TESTED)
        self.assertEqual((args["testRulings"]["impl"]["count"], args["testRulings"]["impl"]["upheld"]), (1, "dispute"))

    # ---- 기록과 보호

    def test_question_needs_fixes_test_marks(self):
        self.auto(impl=[dispute()])
        p = self.update("-", "-", "--questions", json.dumps({"artifact": "test-write", "text": "?", "options": base.OPTS}))
        self.assertEqual(p.returncode, 2)
        self.assertIn("fixesTest", p.stderr)

    def test_fixed_needs_a_test_commit_after_the_request(self):
        self.auto(impl=[dispute()])
        fixed = {"ruling": "fixed", "reason": "r", "changes": ["x"]}
        code = {"no commit": {}, "before the request": {"commit": self.head}, "unknown": {"commit": "deadbeef"}}
        for name, extra in code.items():
            p = self.rule(**fixed, **extra)
            self.assertEqual(p.returncode, 2, name)
        self.assertIn("테스트 파일을 바꾸지 않았다", self.rule(**fixed, commit=self.commit("src/a.ts", "impl\n")).stderr)
        self.assertNotIn("result", self.ctx()["testWriteRequest"])
        sha = self.commit("src/a.test.ts", "new\n")
        self.assertEqual(self.rule(ruling="fixed", commit=sha).returncode, 2)   # 무엇을 바꿨는지 없다
        self.assertEqual(self.rule(**fixed, commit=sha[:8]).returncode, 0)
        self.assertEqual(self.ctx()["testWriteRequest"]["result"], {**fixed, "commit": sha})

    def test_only_the_test_writer_records_a_ruling(self):
        self.auto(impl=[dispute()])
        self.assertIn("테스트 작성 세션", self.rule(role=None, ruling="upheld", reason="r").stderr)
        self.patch(activeRole="test-writer")
        self.assertEqual(self.rule(role="implementer", ruling="upheld", reason="r").returncode, 2)
        for key in ("testWriteRequest", "testRulings"):
            self.assertEqual(self.update("-", "-", "--patch", json.dumps({key: None})).returncode, 2)
        self.assertIn("--test-write-result", self.update("test-write", "-").stderr)
        self.assertEqual(self.rule(role=None, ruling="upheld", reason="r").returncode, 0)
        self.assertNotIn("activeRole", self.ctx())

    def test_test_file_pattern_matches_the_hook(self):
        src = (HOOKS / "guard-test-files.js").read_text(encoding="utf-8")
        body = re.search(r"const TEST_FILE = \[(.*?)\];", src, re.S).group(1)
        js = [x.strip().rstrip(",")[1:-1].replace(r"\/", "/") for x in body.strip().splitlines()]
        self.assertEqual("|".join(js), m.upd.TEST_FILE.pattern)


if __name__ == "__main__":
    unittest.main()
