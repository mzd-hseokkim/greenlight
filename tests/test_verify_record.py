"""tests/test_verify_record.py — verify 단계 기록 조건 (context-update.py + verify-checks.py, 실제 git 저장소와 원격)

실행: python -m pytest tests/test_verify_record.py
"""

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

# 이 컴퓨터에서 실제로 도는 verify와 차례를 다투지 않게 잠금 폴더를 나눈다
_slots = tempfile.TemporaryDirectory()
os.environ["GREENLIGHT_VERIFY_SLOT_DIR"] = _slots.name
os.environ.pop("GREENLIGHT_VERIFY_SLOTS", None)
os.environ.pop("GREENLIGHT_VERIFY_HELD", None)   # 검사 명령 안에서 이 테스트를 돌릴 때

SCRIPTS = Path(__file__).resolve().parent.parent / "scripts"
PASS = {"result": "검증 통과", "acMet": 3, "acTotal": 3, "acUnverified": 0, "acUnmet": 0, "criticalCount": 0, "issueResolved": "resolved", "warnings": [], "manualChecks": []}


class RepoCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.remote = Path(self.tmp.name) / "remote.git"
        self.wt = Path(self.tmp.name) / "wt"
        subprocess.run(["git", "init", "-q", "--bare", str(self.remote)], check=True)
        subprocess.run(["git", "init", "-q", "-b", "feature/K-1", str(self.wt)], check=True)
        self.git("config", "user.email", "t@example.com")
        self.git("config", "user.name", "t")
        self.git("remote", "add", "origin", str(self.remote))
        self.write(".gitignore", ".greenlight-context.json\n")
        self.write("AGENTS.md", "## 검사\n\n```bash\ntest -f src.txt\n```\n")
        self.write("src.txt", "a\n")
        self.commit_push()
        self.ctx(["start", "approach", "test-write", "impl"])

    def tearDown(self):
        self.tmp.cleanup()

    def git(self, *a):
        subprocess.run(["git", *a], cwd=self.wt, check=True, capture_output=True)

    def write(self, rel, text):
        f = self.wt / rel
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(text, encoding="utf-8")

    def commit_push(self, push=True):
        self.git("add", "-A")
        self.git("commit", "-qm", "x")
        if push:
            self.git("push", "-q", "-u", "origin", "feature/K-1")

    def ctx(self, steps):
        self.write(".greenlight-context.json", json.dumps({"taskId": "K-1", "completedSteps": steps}))

    def checks(self, *args):
        p = subprocess.run([sys.executable, str(SCRIPTS / "verify-checks.py"), str(self.wt), *args],
                           capture_output=True, text=True, encoding="utf-8")
        return p.returncode, json.loads(p.stdout)

    def record(self, **over):
        p = subprocess.run([sys.executable, str(SCRIPTS / "context-update.py"), "K-1", "verify", "-",
                            str(self.wt / ".greenlight-context.json"), "--patch", json.dumps({"verifyResult": {**PASS, **over}})],
                           capture_output=True, text=True, encoding="utf-8")
        steps = json.loads((self.wt / ".greenlight-context.json").read_text(encoding="utf-8"))["completedSteps"]
        self.assertEqual("verify" in steps, p.returncode == 0)
        return p.returncode, p.stderr


class VerifyRecordTest(RepoCase):
    def test_records_after_checks_even_when_evidence_is_committed_later(self):
        self.assertEqual(self.checks("--require-clean")[0], 0)
        self.write("work/K-1/evidence/verification.md", "# 결과\n")
        self.commit_push()
        self.assertEqual(self.record(), (0, ""))

    def test_rejects_met_judged_by_reading_code_only(self):
        self.assertEqual(self.checks("--require-clean")[0], 0)
        rows = "| AC-01 a | 충족 | 테스트 실행: `t` 통과. 코드 읽기: `a.ts:1` |\n| AC-02 b | 미확인 | 코드 읽기: `b.ts:2` |\n"
        self.write("work/K-1/evidence/verification.md", rows + "| AC-03 c | 충족 | 코드 읽기: `c.ts:3` 맞아 보인다 |\n")
        self.commit_push()
        code, err = self.record()
        self.assertEqual(code, 2)
        self.assertIn("AC-03", err)
        self.assertNotIn("AC-01", err)
        self.assertNotIn("AC-02", err)

    def test_rejects_failing_numbers(self):
        self.checks()
        for over in ({"acMet": 2}, {"acUnmet": 1}, {"criticalCount": 1}, {"issueResolved": "unresolved"}, {"result": "검증 미통과"}, {"acTotal": None}):
            self.assertEqual(self.record(**over)[0], 2, over)

    def test_requires_every_warning_to_be_listed(self):
        self.write("work/K-1/evidence/verification.md", "<!-- verify-metrics\nwarningCount: 2\n-->\n")
        self.commit_push()
        self.checks()
        for warnings in (None, "a.ts:1", [""], [], ["a.ts:1 — x"]):
            code, err = self.record(warnings=warnings)
            self.assertEqual(code, 2, warnings)
            self.assertIn("warnings", err)
        self.assertEqual(self.record(warnings=["a.ts:1 — x", "b.ts:2 — y"]), (0, ""))

    def test_requires_manual_checks(self):
        self.checks()
        for manual in (None, "화면 확인", [""], [1], ["화면\n확인"]):
            code, err = self.record(manualChecks=manual)
            self.assertEqual(code, 2, manual)
            self.assertIn("manualChecks", err)
        for over in ({"acMet": 2, "acUnverified": 1}, {"issueResolved": "unverified"}):
            code, err = self.record(**over)
            self.assertEqual(code, 2, over)
            self.assertIn("manualChecks", err)
        self.assertEqual(self.record(acMet=2, acUnverified=1, issueResolved="unverified", manualChecks=["이슈 재현 절차를 직접 밟아 확인"]), (0, ""))

    def test_rejects_without_impl(self):
        self.checks()
        self.ctx(["start"])
        self.assertIn("impl", self.record()[1])

    def test_rejects_uncommitted_file(self):
        self.write("src/new.txt", "x")
        self.checks()
        self.assertIn("src/new.txt", self.record()[1])

    def test_rejects_unpushed_commit(self):
        self.write("src.txt", "b\n")
        self.commit_push(push=False)
        self.checks()
        self.assertIn("push", self.record()[1])

    def test_rejects_when_checks_missing_or_code_changed_after(self):
        self.assertIn("통과한 기록이 없다", self.record()[1])
        self.checks()
        self.write("src.txt", "b\n")
        self.commit_push()
        self.assertIn("통과한 기록이 없다", self.record()[1])

    def test_project_without_check_command(self):
        self.write("AGENTS.md", "# 안내\n")
        self.commit_push()
        self.assertEqual(self.record()[0], 0)

    def test_require_clean_stops_before_running_checks(self):
        self.write("한글 파일.txt", "x")
        code, out = self.checks("--require-clean")
        self.assertEqual((code, out["status"]), (1, "dirty"))
        self.assertIn("한글 파일.txt", out["outputTail"])
        self.assertEqual(self.checks()[0], 0)   # 수정 단계는 커밋 전에 이 옵션 없이 돌린다

    def test_require_clean_ignores_evidence_left_by_interrupted_verify(self):
        self.write("work/K-1/evidence/verification.md", "x")
        self.assertEqual(self.checks("--require-clean")[0], 0)

    def test_evidence_commit_reuses_the_pass_but_spec_does_not(self):
        self.assertNotIn("cached", self.checks()[1])
        self.write("work/K-1/evidence/verification.md", "x")
        self.commit_push()
        self.assertTrue(self.checks("--require-clean")[1].get("cached"))
        self.write("work/K-1/spec.md", "x")
        self.commit_push()
        self.assertNotIn("cached", self.checks()[1])
        self.git("mv", "src.txt", "work/K-1/evidence/src.txt")   # 코드를 증거 폴더로 옮긴 것도 코드 변경이다
        self.assertEqual(self.checks()[1]["status"], "fail")


class ScopeTest(RepoCase):
    """직전 검증 뒤 바뀐 것만 다시 판정해도 되는지 (verify-checks.py --scope)."""

    def setUp(self):
        super().setUp()
        self.git("branch", "main")
        self.write("work/K-1/spec.md", "AC-01\n")
        self.write("work/K-1/evidence/verification.md", "# 결과\n")
        self.commit_push()

    def patch(self, **over):
        subprocess.run([sys.executable, str(SCRIPTS / "context-update.py"), "K-1", "-", "-", str(self.wt / ".greenlight-context.json"),
                        "--patch", json.dumps({"verifyResult": {**PASS, **over}})], check=True, capture_output=True)

    def change(self, rel="src.txt", text="b\n"):
        self.write(rel, text)
        self.commit_push(push=False)

    def full(self, reason):
        code, out = self.checks("--scope")
        self.assertEqual((code, out["mode"]), (0, "full"), out)
        self.assertIn(reason, out["reason"])

    def test_scope_is_the_code_changed_since_the_last_verify(self):
        self.full("기록이 없다")
        self.patch(commit="made-up")
        head = subprocess.run(["git", "rev-parse", "HEAD"], cwd=self.wt, capture_output=True, text=True).stdout.strip()
        self.full("바뀐 코드가 없다")
        self.change()
        self.change("work/K-1/plan.md", "결정 기록\n")
        self.assertEqual(self.checks("--scope")[1], {"mode": "delta", "since": head, "files": ["src.txt"]})

    def test_scope_is_full_when_nothing_can_be_carried_over(self):
        self.patch(acMet=0, acUnverified=3)
        self.change()
        self.full("이어받을")
        self.patch()
        self.git("rm", "-q", "work/K-1/evidence/verification.md")
        self.change(text="c\n")
        self.full("항목별 판정")

    def test_scope_for_l1_needs_everything_met(self):
        self.git("rm", "-q", "work/K-1/evidence/verification.md")
        self.commit_push()
        self.write(".greenlight-context.json", json.dumps({"taskId": "K-1", "level": "L1", "completedSteps": ["impl"]}))
        self.patch(acMet=2, acUnmet=1)
        self.change()
        self.full("항목별 판정")
        self.patch()
        self.change(text="c\n")
        self.assertEqual(self.checks("--scope")[1]["mode"], "delta")

    def test_scope_is_full_after_spec_change(self):
        self.patch()
        self.change("work/K-1/spec.md", "AC-01 다르게\n")
        self.full("spec")

    def test_scope_is_full_after_a_large_change(self):
        self.patch()
        self.change(text="x\n" * 400)
        self.full("변경이 크다")

    def test_scope_is_full_after_merging_base(self):
        self.patch()
        self.git("switch", "-q", "main")
        self.change("other.txt")
        self.git("switch", "-q", "feature/K-1")
        self.change()
        self.assertEqual(self.checks("--scope")[1]["mode"], "delta")   # base만 앞서간 것은 상관없다
        self.git("merge", "-q", "--no-edit", "main")
        self.full("main 브랜치를 합쳤다")

    def test_scope_is_full_after_rewriting_history(self):
        self.change()
        self.patch()
        self.git("commit", "-q", "--amend", "-m", "y")
        self.full("재정렬")


if __name__ == "__main__":
    unittest.main()
