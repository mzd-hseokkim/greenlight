#!/usr/bin/env python3
"""auto-run.py — auto 실행 전후 처리. Claude launcher와 Codex runner가 같이 쓴다 (v0.94.0).

잠금, 답 반영, Ready 판정, 질문 게시, run-log를 스킬 문장에 맡기지 않고 코드로 한다.

Usage (worktree에서):
    python3 auto-run.py begin <KEY> [--ctx <worktree ctx>] [--no-ask] [--stop-after approach] [--fix "<고칠 것>"]... [--pid <n>] [--force]
    python3 auto-run.py end <KEY> --token <t> [--ctx <worktree ctx>]      # 실행 결과 JSON은 stdin
    python3 auto-run.py sync-base <KEY> [--ctx <worktree ctx>] [--base <브랜치>] [--stack-on <앞 KEY>]

begin: 실행 잠금을 잡고 Jira 답을 반영한 뒤 실행할 수 있는지 정한다. 출력은 JSON 한 줄이고 셋 중 하나다.
    {ready: true, token, args, notes}      그대로 실행한다. args는 auto.workflow.js의 입력, token은 end에 넘긴다
    {ready: false, ask: [질문], notes}     이 세션에서 답할 질문이 있다. 답을 기록하고 begin을 다시 부른다
    {ready: false, result, open, notes, runLog}   실행하지 않는다. run-log까지 남겼으므로 result만 보여 준다
    --no-ask 또는 GREENLIGHT_HEADLESS=1이면 ask를 돌려주지 않는다.
    --fix는 context `pendingFix`에 남아, 중간에 멈춰도 다음 begin이 수정부터 이어 간다.
    구현이 끝난 작업이면 Jira와 PR의 `FIX <고칠 것>` 코멘트도 읽어 같은 길로 넘긴다(형식·인정 범위는 pms-cli.py, sdlc-gate.py).
    계획을 승인받기 전(명세를 썼고 테스트를 쓰기 전)의 `FIX`는 산출물 수정 요청이다. context `artifactFix`에 남기고 approach부터 다시 돈다.
    처리한 요청에는 end가 답글을 달고 context `prFixes`에 남긴다. PR을 읽지 못하면 실행하지 않는다(retryable).
    GREENLIGHT_FIX_FILE=<JSON 절대 경로>면 외부 실행기가 적은 CI 실패와 변경 요청 리뷰도 같은 길로 넘긴다
    (형식은 docs/run-log/README.md "고칠 내용 넘기기"). 파일이 없거나 형식이 틀리면 aborted(retryable: false)로 끝난다.
    시작한 작업이면 이슈를 새로 읽어 제목·본문·첨부·연결된 이슈를 context `cachedIssue`와 비교한다. 명세(L1은 테스트)를 쓰기 전이면
    새 내용으로 바꾸고, 쓴 뒤면 `issue-changed` 질문을 남긴다. "반영한다"는 답이면 approach부터 단계 기록을 지우고 바뀐 줄을
    `issueChange`에 남긴다. 읽지 못하면 저장한 내용으로 진행하고 notes와 `issueUnread`에 남긴다.

end: 테스트 이견(test_dispute)과 결정 요청(awaiting_decision), 검증 미통과로 끝난 결과(scope_shortfall·fix_exhausted·fix_unconverged),
    통과했지만 경고가 남은 결과(completed + context `verifyResult.warnings`)를 질문으로 바꾸고, 답할 사람이 세션에 없는 질문을
    Jira에 올리고, run-log를 남기고, 잠금을 푼다. 출력 {result, open, approveLine, notes, runLog}.
    사람이 "테스트를 고친다"고 답하면 다음 begin이 test-write부터 다시 돌게 단계 기록을 지운다.

GREENLIGHT_EXTERNAL_TEST_WRITER=1: 테스트 작성 에이전트를 부르지 않고 context `testWriteRequest`를 남긴 뒤 test_write_needed로 끝낸다.
    begin은 요청의 `result`나 사람의 답을 읽어 멈춘 단계에 판정을 넘기고, 결과가 없으면 test_write_needed를 다시 준다.

sync-base: 구현 전 브랜치를 origin/<base>(--stack-on이면 앞 태스크 브랜치) 위로 옮기고, 이미 push한 브랜치면 push까지 한다.
    끝까지 못 하면 원래 커밋으로 되돌린다. 출력 {status, reason?}:
    synced(맞췄거나 이미 최신) / skipped(테스트 커밋이 있거나 커밋하지 않은 변경이 있다. 그대로 진행해도 된다)
    / conflict / diverged(원격에 로컬에 없는 커밋이 있다) / already_running / error

잠금: worktree git 디렉터리의 `jira-auto.lock`. 실행한 프로세스(--pid, 없으면 CLAUDE_PID)가 끝났으면 바로 회수하고,
    프로세스를 모르면 context·커밋이 2시간 동안 그대로일 때 회수한다. --force는 확인 없이 넘겨받는다.

Exit: 0 (실행 여부는 출력으로 판단) / 2 인자·context 오류
"""

from __future__ import annotations

import difflib
import hashlib
import importlib.util
import json
import os
import re
import subprocess
import sys
import time
import uuid
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import greenlight_names as gln  # noqa: E402

STALE_SEC = 2 * 60 * 60
STAGES = ("start", "approach", "test-write", "impl", "verify", "verify-fix")

# 사람이 정해야 이어 갈 수 있는 보고 → 질문. 첫 선택지를 고르면 달라지는 것은 apply_rulings가 처리한다
RULINGS = {
    "test_dispute": ("test-dispute", "testDispute", "테스트가 틀렸다는 보고가 올라왔습니다. 테스트를 고칠까요? — ", [
        {"label": "테스트를 고친다", "effect": "테스트 작성 단계부터 다시 진행한다"},
        {"label": "테스트가 맞다", "effect": "테스트는 그대로 두고 구현을 맞춘다"}]),
    "awaiting_decision": ("decision", "decision", "계획이나 약속에 적힌 선택을 바꿀까요? — ", [
        {"label": "바꾼다", "effect": "plan 결정 기록에 남기고 이어 간다"},
        {"label": "원래대로 한다", "effect": "적힌 선택을 지켜 진행한다"}]),
}


# 검증을 통과하지 못하고 끝난 결과 → "한 번 더 고칠까요" 질문. 말없이 끝내지 않는다
STUCK = {
    "scope_shortfall": "구현이 이슈의 기대 동작과 어긋납니다",
    "fix_exhausted": "자동 수정을 두 번 했지만 검증을 통과하지 못했습니다",
    "fix_unconverged": "자동 수정이 lint·typecheck·테스트를 통과하지 못했습니다",
}
STUCK_OPTIONS = [
    {"label": "한 번 더 고친다", "effect": "남은 항목을 다시 고치고 재검증한다. 답에 덧붙인 글은 고칠 것에 더한다"},
    {"label": "직접 본다", "effect": "자동 실행을 여기서 끝낸다"}]

# 검증은 통과했지만 경고(Warning)가 남은 결과 → "고칠까요" 질문. 검증 한 번(verifyAt)에 한 번만 묻는다
WARNING_OPTIONS = [
    {"label": "고친다", "effect": "경고를 고치고 재검증한다. 일부만 고치려면 메모에 적는다 (예: 메모: W2만)"},
    {"label": "그대로 둔다", "effect": "고치지 않고 리뷰 요청 준비로 끝낸다"}]

# 명세를 쓴 뒤 이슈가 바뀌었다 → "반영할까요" 질문. 답은 refresh_issue가 처리한다
ISSUE_OPTIONS = [
    {"label": "반영한다", "effect": "명세부터 다시 진행한다. 답한 질문과 커밋은 남는다"},
    {"label": "반영하지 않는다", "effect": "저장한 내용으로 이어 간다. 이슈를 또 고치면 다시 묻는다"}]


class RunError(Exception):
    pass


class FixFileError(RunError):
    """GREENLIGHT_FIX_FILE이 잘못됐다 — 다시 실행해도 같으므로 재시도하지 않는다."""


def _load(name: str):
    path = Path(__file__).resolve().parent / name
    spec = importlib.util.spec_from_file_location(name.replace("-", "_").removesuffix(".py"), path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


upd = _load("context-update.py")


def _git(root: Path, *args: str) -> str:
    try:
        p = subprocess.run(["git", *args], cwd=root, capture_output=True, text=True, encoding="utf-8")
    except OSError:
        return ""
    return p.stdout.strip() if p.returncode == 0 else ""


def headless() -> bool:
    return gln.headless()


def read_ctx(path: Path) -> dict:
    try:
        ctx = json.loads(upd.read_text(str(path)))
    except (OSError, ValueError) as e:
        raise RunError(f"context를 읽지 못함 — {path}: {e}")
    if not isinstance(ctx, dict) or isinstance(ctx.get("tasks"), list):
        raise RunError(f"작업 worktree의 context가 아니다: {path}")
    return ctx


def open_questions(ctx: dict) -> list[dict]:
    return [q for q in ctx.get("questions") or [] if not q.get("answer")]


def _gitp(root: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["git", *args], cwd=root, capture_output=True, text=True, encoding="utf-8", errors="replace",
                          env={**os.environ, "GIT_EDITOR": "true", "GIT_TERMINAL_PROMPT": "0"})


def repo_root(root: Path, ctx: dict) -> Path | None:
    if ctx.get("repoRoot"):
        return Path(ctx["repoRoot"])
    m = re.match(r"worktree (.+)", _git(root, "worktree", "list", "--porcelain"))
    return Path(m.group(1).strip()) if m else None


def ctx_files(root: Path, ctx: dict, ctx_file: Path) -> list[str]:
    main = repo_root(root, ctx)
    agg = gln.ctx(main) if main else None
    out = [ctx_file]
    if agg and agg.is_file() and agg.resolve() != ctx_file.resolve():
        out.append(agg)
    return [p.as_posix() for p in out]


# ---------------------------------------------------------------- 잠금

def lock_path(root: Path) -> Path:
    git_dir = _git(root, "rev-parse", "--absolute-git-dir")
    return Path(git_dir) / "jira-auto.lock" if git_dir else root / ".jira-auto.lock"   # 옛 버전과 동시에 돌지 않게 이름을 유지한다


def pid_alive(pid: int) -> bool:
    if sys.platform != "win32":
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return False
        except PermissionError:
            return True
        return True
    import ctypes   # Windows의 os.kill(pid, 0)은 확인이 아니라 Ctrl+C를 보낸다
    k = ctypes.WinDLL("kernel32", use_last_error=True)
    k.OpenProcess.restype = ctypes.c_void_p
    h = k.OpenProcess(0x1000, False, pid)   # PROCESS_QUERY_LIMITED_INFORMATION
    if not h:
        return ctypes.get_last_error() == 5   # 권한이 없을 뿐 살아 있다
    code = ctypes.c_ulong()
    k.GetExitCodeProcess(ctypes.c_void_p(h), ctypes.byref(code))
    k.CloseHandle(ctypes.c_void_p(h))
    return code.value == 259   # STILL_ACTIVE


def read_lock(path: Path) -> dict | None:
    """없으면 None. 내용이 깨졌으면 시각만 담아 돌려준다."""
    try:
        at = path.stat().st_mtime
        return {**json.loads(path.read_text(encoding="utf-8")), "at": at}
    except FileNotFoundError:
        return None
    except (ValueError, TypeError):
        return {"at": at}


def is_stale(holder: dict, activity: list[Path]) -> bool:
    if holder.get("pid"):
        return not pid_alive(int(holder["pid"]))
    last = max([holder["at"], *(p.stat().st_mtime for p in activity if p.is_file())])
    return time.time() - last > STALE_SEC


def acquire(path: Path, key: str, pid: int | None, force: bool, activity: list[Path]) -> tuple[str | None, dict]:
    """잠금을 잡는다 → (token, {}) 또는 (None, 지금 주인). 판정과 쓰기를 한 번에 해 둘이 같이 회수하지 못하게 한다."""
    with upd.file_lock(f"{path}.guard"):
        holder = read_lock(path)
        if holder is not None and not force and not is_stale(holder, activity):
            return None, holder
        token = uuid.uuid4().hex
        path.write_text(json.dumps({"token": token, "key": key, "pid": pid, "startedAt": upd._now_utc_iso()}), encoding="utf-8")
        return token, {}


def claude_pid() -> int | None:
    pid = os.environ.get("CLAUDE_PID", "")
    return int(pid) if pid.isdigit() else None


def release(path: Path, token: str | None) -> bool:
    """내 잠금일 때만 푼다."""
    with upd.file_lock(f"{path}.guard"):
        if not token or (read_lock(path) or {}).get("token") != token:
            return False
        path.unlink(missing_ok=True)
        return True


# ---------------------------------------------------------------- 질문과 답

def publish(key: str, ctx_file: Path, root: Path, notes: list[str]) -> None:
    """세션에서 답할 수 없는 질문을 Jira에 올린다. 무인 실행이면 전부 올린다."""
    ctx = read_ctx(ctx_file)
    todo = [q for q in open_questions(ctx) if not q.get("commentUrl")]
    if not todo:
        return
    everyone = headless()
    try:
        if not everyone:
            gate = _load("sdlc-gate.py")
            me = gate.current_login()
            can = gate.answerers(ctx, gate.base_agents(root, ctx)[0])
            others = [q["id"] for q in todo if q.get("via") != "jira" and me and me not in can(q)]
            if others:
                upd.update_context(str(ctx_file), key, "-", "-", upd._now_utc_iso(),
                                   questions=[{"id": i, "via": "jira"} for i in others])
            if not others and not any(q.get("via") == "jira" for q in todo):
                return
        cli = _load("pms-cli.py")
        cli.cmd_answers(cli.Client(cli.load_credentials()), ["ask", key], {"ctx": str(ctx_file), "all": everyone})
    except (SystemExit, Exception) as e:   # 질문은 context에 남아 있다. 다음 실행이 다시 올린다
        notes.append(f"이슈에 질문을 올리지 못했다: {e}")


def pull(key: str, ctx_file: Path, notes: list[str]) -> None:
    try:
        cli = _load("pms-cli.py")
        out = cli.cmd_answers(cli.Client(cli.load_credentials()), ["pull", key], {"ctx": str(ctx_file)})
    except (SystemExit, Exception) as e:
        notes.append(f"이슈의 답을 반영하지 못했다: {e}")
        return
    notes += [f"반영하지 않은 답: {i['reason']}" + (f" ({i['url']})" if i.get("url") else "") for i in out["ignored"]]


def apply_rulings(key: str, files: list[str], ctx: dict) -> None:
    """테스트 이견·결정 요청의 답을 단계 기록과 약속 장부에 반영한다 (질문마다 한 번)."""
    for q in ctx.get("questions") or []:
        a = q.get("answer")
        if q.get("artifact") not in ("test-dispute", "decision", "verify-stuck", "verify-warnings") or not a or q.get("appliedAt"):
            continue
        if q["artifact"] == "test-dispute" and gln.external_test_writer():   # apply_test_answers가 반영한다
            continue
        ts = upd._now_utc_iso()
        first, second = (o["label"] for o in q["options"][:2])
        remove, ledger, extra = None, None, {}
        if q["artifact"] == "verify-warnings" and a["choice"] != second:
            said = "; ".join(s for s in ("" if a["choice"] == first else a["choice"], a.get("note")) if s)
            items = [*((ctx.get("pendingFix") or {}).get("items") or []), *q["items"],
                     *([f"작업 담당자 지시 (경고 항목보다 우선한다. 빼라고 한 경고는 고치지 않는다): {said}"] if said else [])]
            extra = {"fixAttempts": None, "pendingFix": {"items": list(dict.fromkeys(items)), "requestedAt": ts}}
        if q["artifact"] == "verify-stuck":
            if a["choice"] == second:
                # 사람이 고친 커밋이 생기면 다음 실행이 다시 검증하도록 지금 커밋을 적어 둔다
                extra = {"handedOver": {"at": ts, "head": _git(Path(files[0]).parent, "rev-parse", "HEAD") or None}}
            else:
                said = [s for s in ("" if a["choice"] == first else a["choice"], a.get("note")) if s]   # 선택지 대신 직접 쓴 답도 고칠 것이다
                items = [*(q.get("items") or []), *(f"작업 담당자: {s}" for s in said)]
                items = list(dict.fromkeys([*((ctx.get("pendingFix") or {}).get("items") or []), *items]))
                extra = {"fixAttempts": None, "handedOver": None, **({"pendingFix": {"items": items, "requestedAt": ts}} if items else {})}
        if q["artifact"] == "test-dispute" and a["choice"] == first:
            remove = ["test-write", "impl", "verify"]
            # 다시 도는 test-write가 무엇을 고칠지 알고, 고치지 않으면 기록되지 않게 한다 (context-update.py)
            items = [*((ctx.get("pendingTestDispute") or {}).get("items") or []), q["text"]]
            # 기준은 이견이 올라온 때의 커밋이다. 답하기 전에 사람이 직접 고쳐 둔 커밋도 고친 것으로 센다
            root = Path(files[0]).parent
            head = (_git(root, "rev-list", "-1", f"--before={q['askedAt']}", "HEAD") if q.get("askedAt") else "") or _git(root, "rev-parse", "HEAD")
            extra = {"pendingTestDispute": {"items": items, "head": head or None}}
        if q["artifact"] == "decision" and a["choice"] in (first, second):
            did = q.get("ledgerId")
            if any(e.get("id") == did for e in ctx.get("ledger") or []):
                who = f"{a['choice']} — {a.get('by') or '작업 담당자'}, {a.get('url') or q['id']}"
                ledger = [{"id": did, "status": "decided" if a["choice"] == first else "open", "evidence": who}]
        upd.update_context(files[0], key, "-", "-", ts, {"fixAttempts": None, **extra} if remove else (extra or None), remove, ledger,
                           questions=[{"id": q["id"], "appliedAt": ts}])
        if remove:
            for f in files[1:]:
                upd.update_context(f, key, "-", "-", ts, remove_steps=remove)


def recall(result: dict, ctx: dict) -> dict:
    """검증이 앞 실행에서 끝났으면(경고를 그대로 두기로 한 재실행 등) 이번 결과에 없는 수치와 PR을 context에서 채운다."""
    out, vr = dict(result), ctx.get("verifyResult")
    if not out.get("metrics") and isinstance(vr, dict):
        out["metrics"] = {**{k: v for k, v in vr.items() if k not in ("result", "warnings", "manualChecks")}, "warningCount": len(vr.get("warnings") or [])}
    if not out.get("prUrl"):
        out["prUrl"] = next((q["prUrl"] for q in reversed(ctx.get("questions") or []) if q.get("prUrl")), None)
    return out


def warnings_of(ctx: dict, result: dict) -> list[str]:
    """마지막 검증의 경고. 목록이 없고 건수만 있으면 볼 곳을 알린다."""
    listed = [" ".join(str(w).split()) for w in (ctx.get("verifyResult") or {}).get("warnings") or []]
    n = (result.get("metrics") or {}).get("warningCount") or 0
    return listed or ([f"경고 {n}건 — 내용은 verification.md(L1은 PR 본문)의 독립 검증"] if n else [])


def to_question(key: str, ctx_file: Path, result: dict, notes: list[str]) -> dict:
    """사람이 정할 보고를 질문으로 바꿔 답을 받는 길을 하나로 만든다."""
    status = result.get("status")
    ctx = read_ctx(ctx_file)
    warned = warnings_of(ctx, result) if status in STUCK or status == "completed" else []
    # 이 검증의 경고를 이미 물었으면 다시 묻지 않는다. 물은 기록은 context에 있어 실행이 끊겨도 빠지지 않는다
    asked = any(q.get("artifact") == "verify-warnings" and q.get("verifyAt") == ctx.get("verifyAt") for q in ctx.get("questions") or [])
    if status not in RULINGS and status not in STUCK and (not warned or asked):
        return result
    left, more = [], {}
    if status == "completed":
        left = [f"W{i}. {w}" for i, w in enumerate(warned, 1)]
        artifact, lead, options = "verify-warnings", "검증은 통과했지만 경고가 남았습니다. 고칠까요? — ", WARNING_OPTIONS
        detail = "\n".join([f"{len(warned)}건.", *(f"- {w}" for w in left)])
        more = {"verifyAt": ctx.get("verifyAt"), "prUrl": result.get("prUrl")}
    elif status in STUCK:
        left = [str(u) for u in result.get("unmet") or []]
        artifact, lead, options = "verify-stuck", "검증을 통과하지 못했습니다. 한 번 더 고칠까요? — ", STUCK_OPTIONS
        detail = "\n".join([STUCK[status] + ".", *([f"마지막 검사 출력: {result['sensorSummary']}"] if result.get("sensorSummary") else []),
                            *(["고치려던 항목:"] if status == "fix_unconverged" and left else []), *(f"- {u}" for u in left),
                            *(["함께 나온 경고 (검증을 통과한 뒤에도 남으면 따로 묻는다):", *(f"- {w}" for w in warned)] if warned else [])])
    else:
        artifact, field, lead, options = RULINGS[status]
        detail = str(result.get(field) or "사유 미보고").strip()
        more = {"disputeKind": result["testDisputeKind"]} if result.get("testDisputeKind") else {}
    stage = result.get("stage") or "verify-fix"
    q = {"artifact": artifact, "stage": stage, "class": "blocking", "classReason": "답에 따라 다시 할 단계가 달라진다",
         "text": lead + detail, "options": options, **({"items": left} if left else {}), **more}
    did = re.match(r"\W*(D-\d+)", detail)
    if artifact == "decision" and did:
        q["ledgerId"] = did.group(1)
    if not any(o.get("text") == q["text"] for o in open_questions(ctx)):
        try:
            upd.update_context(str(ctx_file), key, "-", "-", upd._now_utc_iso(), questions=[q])
        except upd.QuestionError as e:   # 답 없는 질문이 이미 상한이다. 그 답을 받은 뒤 같은 보고가 다시 올라온다
            notes.append(f"질문으로 남기지 못했다: {detail} ({e})")
    return {**result, "status": "awaiting_answers", "awaitingKind": "answers", "stage": stage,
            "reason": result.get("reason") or detail}


def brief(questions: list[dict]) -> list[dict]:
    keys = ("id", "text", "class", "options", "via", "commentUrl", "artifact", "stage")
    return [{k: q[k] for k in keys if k in q} for q in questions]


def stage_of(questions: list[dict]) -> str:
    return next((s for q in questions for s in (q.get("stage"), q.get("artifact")) if s in STAGES), "approach")


# ---------------------------------------------------------------- 외부 테스트 작성 세션 (GREENLIGHT_EXTERNAL_TEST_WRITER=1)
# 계약은 docs/run-log/README.md "테스트 작성 세션 분리". testWriteRequest는 처리할 요청 하나, testRulings는 멈춘 단계별 판정 횟수와 마지막 판정이다.

RULED = {   # kind → (fixed, upheld)
    "dispute": ("테스트 작성 세션이 테스트를 고쳤다", "테스트 작성 세션은 테스트가 맞다고 봤다"),
    "missing-test": ("테스트 작성 세션이 빠진 테스트를 더했다", "테스트 작성 세션은 그 테스트가 이미 있다고 봤다"),
    "cleanup": ("테스트 작성 세션이 테스트 파일을 정리했다", "테스트 작성 세션은 테스트 파일을 정리하지 않는다고 봤다"),
}


def tests_ruled(ctx: dict) -> bool:
    """테스트 작성 세션이 할 일을 끝냈거나 질문을 남겼는가 — auto를 다시 실행할 신호."""
    req = ctx.get("testWriteRequest")
    return not req or bool(req.get("result")) or bool(open_questions(ctx))


def request_tests(key: str, files: list[str], kind: str, stage: str, items: list[str], head: str | None = None,
                  patch: dict | None = None, **more) -> dict:
    """테스트 작성 요청을 context에 남긴다. verify 기록이 남아 있으면 테스트 커밋이 막히므로 함께 지운다."""
    ctx, ts, patch = read_ctx(Path(files[0])), upd._now_utc_iso(), patch or {}
    rulings = patch.get("testRulings", ctx.get("testRulings")) or {}
    req = {"id": f"TW-{uuid.uuid4().hex[:8]}", "kind": kind, "stage": stage, "items": items,
           "head": head or _git(Path(files[0]).parent, "rev-parse", "HEAD") or None,
           "round": (rulings.get(stage) or {}).get("count", 0) + 1, "requestedAt": ts, **{k: v for k, v in more.items() if k == "questionId"}}
    remove = ["verify"] if "verify" in (ctx.get("completedSteps") or []) else None
    upd.update_context(files[0], key, "-", "-", ts, {**patch, "testWriteRequest": req, "activeRole": None}, remove, questions=more.get("questions"))
    for f in files[1:] if remove else []:
        upd.update_context(f, key, "-", "-", ts, remove_steps=remove)
    return req


def settle_tests(key: str, files: list[str], stage: str, kind: str, text: str, upheld: bool, rulings: dict, questions: list[dict] | None = None) -> None:
    """판정을 멈춘 단계에 넘길 수 있게 남기고 요청을 지운다. 실행이 끊겨도 다음 실행이 같은 판정을 넘긴다."""
    count = (rulings.get(stage) or {}).get("count", 0) + 1
    upd.update_context(files[0], key, "-", "-", upd._now_utc_iso(),
                       {"testWriteRequest": None, "testRulings": {**rulings, stage: {"count": count, "upheld": kind if upheld else None, "ruling": text}}},
                       questions=questions)


def take_test_result(key: str, files: list[str], ctx: dict) -> None:
    req = ctx.get("testWriteRequest") or {}
    res = req.get("result")
    if not res:
        return
    fixed = res["ruling"] == "fixed"
    text = RULED[req["kind"]][0 if fixed else 1]
    if fixed:
        text += f" ({res['commit'][:7]}): {'; '.join(res['changes'])}"
    if res.get("reason"):
        text += f" — {res['reason']}"
    settle_tests(key, files, req["stage"], req["kind"], text, not fixed, ctx.get("testRulings") or {})


def fixes_test(q: dict) -> bool | None:
    """고른 선택지가 테스트를 고치는 것인가. 글로 쓴 답이거나 표시가 없으면 None — 테스트 작성 세션이 판단한다."""
    i = next((i for i, o in enumerate(q["options"]) if o["label"] == q["answer"]["choice"]), None)
    if i is None or q["artifact"] == "test-dispute":
        return None if i is None else i == 0
    return q["options"][i].get("fixesTest")


def apply_test_answers(key: str, files: list[str], ctx: dict) -> None:
    """test-write가 끝난 뒤 테스트를 두고 물은 질문의 답을 요청이나 판정으로 바꾼다 (질문마다 한 번)."""
    steps = ctx.get("completedSteps") or []
    if "test-write" not in steps:
        return
    later = max(ctx.get("implAt") or "", ctx.get("verifyAt") or "")   # 이 뒤에 답한 것만 — 앞의 답은 그 단계가 이미 따랐다
    qs = [q for q in ctx.get("questions") or [] if q.get("answer") and not q.get("appliedAt") and (
        q.get("artifact") == "test-dispute"
        or q.get("artifact") == "test-write" and (q.get("askedAt") or "") >= (ctx.get("test-writeAt") or "") and (q.get("answeredAt") or "~") >= later)]
    if not qs:
        return
    req = ctx.get("testWriteRequest") or {}
    kind = req.get("kind") or next((q["disputeKind"] for q in qs if q.get("disputeKind")), "dispute")
    stage = req.get("stage") or ("verify-fix" if "impl" in steps else "impl")
    rulings = dict(ctx.get("testRulings") or {})
    if any(q["artifact"] == "test-dispute" for q in qs):
        rulings.pop(stage, None)   # 상한에 닿아 사람이 정했다 — 다시 처음부터 센다
    done = [{"id": q["id"], "appliedAt": upd._now_utc_iso()} for q in qs]

    def said(q: dict) -> str:
        return q["answer"]["choice"] + (f" ({q['answer']['note']})" if q["answer"].get("note") else "")

    todo = [q for q in qs if fixes_test(q) is not False]
    if not todo:
        text = "; ".join(f"{q['id']} {said(q)}" for q in qs)
        settle_tests(key, files, stage, kind, f"작업 담당자가 테스트를 그대로 두기로 했다 — {text}", True, rulings, done)
        return
    root, asked = Path(files[0]).parent, todo[0].get("askedAt")
    # 기준은 물은 때의 커밋이다. 답하기 전에 사람이 직접 고쳐 둔 커밋도 고친 것으로 센다
    head = req.get("head") or (_git(root, "rev-list", "-1", f"--before={asked}", "HEAD") if asked else "")
    request_tests(key, files, kind, stage, [*(req.get("items") or []), *(f"{q['id']}. {q['text']} → 작업 담당자의 답: {said(q)}" for q in qs)],
                  head, {"testRulings": rulings or None}, questionId=todo[0]["id"], questions=done)


def plan_block(key: str, ctx: dict, level: str | None) -> dict | None:
    """처음 쓰는 테스트를 맡기기 전에 계획 승인을 확인한다. 막히면 그 결과를 돌려준다."""
    if level == "L1" or ctx.get("planApproval"):
        return None
    try:
        code, out = _load("sdlc-gate.py").check(key, "plan", level, None)
    except Exception as e:
        return {"status": "aborted", "failedStage": "test-write", "retryable": True, "reason": f"승인 확인 오류: {e}"}
    if code == 0:
        return None
    why = [*(out.get("decisionErrors") or []), *(f"@{r['by']} {r['sha']}: {r['reason']}" for r in out.get("rejected") or []), out.get("howto")]
    return {"status": "awaiting_approval", "stage": "test-write", "artifact": "spec·plan" if level == "L2" else "plan",
            "awaitingKind": "approval", "gateDetail": " / ".join(w for w in why if w) or None}


def hand_over_tests(key: str, files: list[str], level: str | None, want: dict | None = None) -> dict | None:
    """테스트 작성 세션을 기다려야 하면 그 결과를 돌려준다. want는 workflow가 방금 올린 요청 {kind, stage, items}."""
    ctx = read_ctx(Path(files[0]))
    steps, req = ctx.get("completedSteps") or [], ctx.get("testWriteRequest")
    if "test-write" not in steps:
        if "start" not in steps or level != "L1" and "approach" not in steps:
            return None
        blocked = plan_block(key, ctx, level)
        if blocked:
            return blocked
        if not req or req["kind"] != "initial":
            req = request_tests(key, files, "initial", "test-write", (ctx.get("pendingTestDispute") or {}).get("items") or [])
    elif want:
        req = request_tests(key, files, **want)
    if not req:
        return None
    return {"status": "test_write_needed", "stage": req["stage"], "testWriteRequest": req, "reason": "; ".join(req["items"]) or None}


def save_resume(key: str, files: list[str], resume: dict) -> None:
    """끝내지 못한 수정의 항목과 횟수를 남긴다 — 다음 실행이 재검증 없이 수정부터 잇는다."""
    ts = upd._now_utc_iso()
    upd.update_context(files[0], key, "-", "-", ts, {
        "pendingFix": {"items": resume["fixItems"], "requestedAt": ts, "checksFailed": bool(resume.get("checksFailed"))},
        "fixAttempts": resume.get("fixAttempts") or None})


# ---------------------------------------------------------------- 시작한 뒤 고친 이슈

ISSUE_PARTS = {"summary": "제목", "description": "본문", "attachments": "첨부", "issuelinks": "연결된 이슈"}


def issue_view(key: str, issue: dict) -> dict[str, list[str]]:
    """작업 내용을 정하는 부분만 줄 목록으로 편다. 상태, 앞 이슈의 진행, 플러그인이 올린 사본은 바뀌어도 내용이 아니다."""
    def link(x: dict) -> str:
        kind = x.get("type") or x.get("relation_type") or ""
        name = (kind.get("name") or "") if isinstance(kind, dict) else str(kind)
        if x.get("inwardIssue") or x.get("outwardIssue"):
            way = "inward" if x.get("inwardIssue") else "outward"
            return f"{(kind.get(way) if isinstance(kind, dict) else None) or name} {x[way + 'Issue'].get('key')}"
        return " ".join(str(v) for v in (name, x.get("issue_id"), x.get("issue_to_id")) if v)

    return {
        "summary": [str(issue.get("summary") or "").strip()],
        "description": [line.rstrip() for line in str(issue.get("description") or "").strip().splitlines()],
        "attachments": sorted(f"{a.get('filename')} (id {a.get('id')})" for a in issue.get("attachments") or []
                              if not str(a.get("filename")).startswith(f"{key}.")),
        "issuelinks": sorted(link(x) for x in issue.get("issuelinks") or []),
    }


def issue_changes(old: dict[str, list[str]], new: dict[str, list[str]]) -> list[str]:
    """바뀐 줄을 `추가: …`, `삭제: …`로 적는다. 순서만 바뀐 것도 두 줄로 나온다."""
    out = []
    for part, name in ISSUE_PARTS.items():
        if old[part] == new[part]:
            continue
        diff = [d for d in difflib.ndiff(old[part], new[part]) if d[0] in "+-" and d[2:].strip()]
        prefix = "" if part == "description" else f"{name} "
        out += [f"{prefix}{'추가' if d[0] == '+' else '삭제'}: {d[2:].strip()}" for d in diff]
    return out


def spec_written(key: str, ctx: dict, root: Path, level: str | None) -> bool:
    """이슈 내용을 옮겨 적은 산출물(L1은 테스트)이 이미 있는가. L3는 approach를 기록하기 전에도 intent·spec이 있다."""
    steps = ctx.get("completedSteps") or []
    if level == "L1":
        return "test-write" in steps
    base = f"origin/{ctx.get('baseBranch') or 'main'}"
    since = f"{base}..HEAD" if _git(root, "rev-parse", "--verify", "--quiet", base) else "HEAD"
    return "approach" in steps or bool(_git(root, "log", "-1", "--format=%h", since, "--", f"work/{key}/"))


def refresh_issue(key: str, files: list[str], level: str | None, notes: list[str]) -> dict | None:
    """시작할 때 이슈를 새로 읽는다. 바뀌었는데 명세가 이미 있으면 질문을 남긴다. 실행할 수 없으면 그 결과를 돌려준다."""
    ctx, root = read_ctx(Path(files[0])), Path(files[0]).parent
    old = ctx.get("cachedIssue") or {}
    if old.get("key") != key or not old.get("fetchedAt") or "start" not in (ctx.get("completedSteps") or []):
        return None   # 아직 읽은 적이 없다. 단계가 처음 읽는다
    ts, keep = upd._now_utc_iso(), ISSUE_OPTIONS[1]["label"]
    q = next((q for q in ctx.get("questions") or [] if q.get("artifact") == "issue-changed" and q.get("answer") and not q.get("appliedAt")), None)
    settled = [{"id": q["id"], "appliedAt": ts}] if q else None

    def save(patch: dict | None = None, remove: list[str] | None = None, questions: list[dict] | None = settled) -> None:
        if ctx.get("issueUnread"):
            patch = {"issueUnread": None, **(patch or {})}
        if patch or remove or questions:
            upd.update_context(files[0], key, "-", "-", ts, patch, remove, questions=questions)
        for f in files[1:] if remove else []:
            upd.update_context(f, key, "-", "-", ts, remove_steps=remove)

    try:
        cli = _load("pms-cli.py")
        new = cli.cmd_get(cli.Client(cli.load_credentials()), [key], {"fields": "subtasks,issuelinks"})
    except (SystemExit, Exception) as e:
        if q and q["answer"]["choice"] != keep:
            return {"status": "aborted", "retryable": True, "reason": f"바뀐 이슈를 반영하기로 했는데 이슈를 읽지 못했다: {e}"}
        upd.update_context(files[0], key, "-", "-", ts, {"issueUnread": {"at": ts, "reason": str(e)}})
        notes.append(unread_note(read_ctx(Path(files[0]))))
        return None
    now = issue_view(key, new)
    was = {**now, **{p: v for p, v in issue_view(key, old).items() if p in old}}   # 옛 버전이 저장하지 않은 부분은 비교하지 않는다
    changes = issue_changes(was, now)
    digest = hashlib.sha256(json.dumps(now, ensure_ascii=False, sort_keys=True).encode()).hexdigest()[:16]
    if was == now or digest == ctx.get("issueKept"):
        save()
        return None
    names = ", ".join(n for p, n in ISSUE_PARTS.items() if was[p] != now[p])
    fresh = {"cachedIssue": {**new, "fetchedAt": ts}, "issueKept": None}
    if q and q["answer"]["choice"] != keep:
        said = [s for s in ("" if q["answer"]["choice"] == ISSUE_OPTIONS[0]["label"] else q["answer"]["choice"], q["answer"].get("note")) if s]
        # 승인과 판정은 옛 명세의 것이다. 답한 질문, 검증 결과, 커밋은 그대로 둔다
        save({**fresh, "issueChange": {"at": ts, "changes": changes, **({"note": "; ".join(said)} if said else {})},
              "planApproval": None, "testWriteRequest": None, "testRulings": None, "fixAttempts": None, "handedOver": None},
             ["approach", "test-write", "impl", "verify"])
        notes.append(f"바뀐 이슈를 반영해 명세부터 다시 진행한다: {names}")
        return None
    if q and q.get("issueDigest") == digest:
        save({"issueKept": digest})
        return None
    if not spec_written(key, ctx, root, level):
        save(fresh)
        notes.append(f"시작한 뒤 바뀐 이슈를 읽었다: {names}")
        return None
    shown = [c if len(c) <= 200 else c[:200] + "…" for c in changes[:20]]
    more = [f"- 그 밖에 {len(changes) - 20}줄"] if len(changes) > 20 else []
    text = "\n".join([f"{'테스트' if level == 'L1' else '명세'}를 쓴 뒤 이슈가 바뀌었습니다({names}). 반영할까요?", *(f"- {c}" for c in shown), *more])
    save(questions=[*(settled or []), {"artifact": "issue-changed", "stage": "test-write" if level == "L1" else "approach", "class": "blocking",
                                       "classReason": "반영하면 명세부터 다시 한다", "text": text, "options": ISSUE_OPTIONS, "issueDigest": digest}])
    return None


def unread_note(ctx: dict) -> str:
    return f"이슈를 읽지 못해 {ctx['cachedIssue']['fetchedAt']}에 저장한 이슈 내용으로 진행했다: {ctx['issueUnread']['reason']}"


# ---------------------------------------------------------------- Jira와 PR의 수정 요청

def _pr(gate, ctx: dict, key: str) -> dict | None:
    pr = gate.fetch_pr(ctx.get("branch") or f"feature/{key}", ctx.get("supersededPrs"))
    return pr if pr and (pr.get("state") or "").upper() == "OPEN" else None


def jira_fixes(key: str, ctx_file: Path, notes: list[str]) -> list[dict]:
    cli = _load("pms-cli.py")
    try:
        client = cli.Client(cli.load_credentials())
    except SystemExit:   # Jira 설정이 없는 저장소 — 읽을 요청도 없다
        return []
    try:
        out = cli.cmd_fixes(client, ["pull", key], {"ctx": str(ctx_file)})
    except SystemExit as e:
        raise RunError(str(e))
    notes += [f"반영하지 않은 수정 요청: {i['reason']} ({i['url']})" for i in out["ignored"]]
    return out["fixes"]


def read_fix_file() -> dict:
    """외부 실행기가 GREENLIGHT_FIX_FILE로 넘긴 고칠 내용 {ci, reviews: [번호]}. 환경 변수가 없으면 빈 값. 모르는 필드는 무시한다."""
    path = os.environ.get("GREENLIGHT_FIX_FILE")
    if not path:
        return {"ci": None, "reviews": []}

    def need(ok: bool, what: str) -> None:
        if not ok:
            raise FixFileError(f"GREENLIGHT_FIX_FILE이 잘못됐다 — {what} ({path})")

    need(os.path.isabs(path), "절대 경로가 아니다")
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        need(False, f"읽지 못했다: {e}")
    need(isinstance(data, dict), "JSON 객체가 아니다")
    need(type(data.get("version")) is int and data["version"] == 1, f"모르는 version: {data.get('version')}")
    ci, reviews = data.get("ci"), data.get("reviews")
    if ci is not None:
        need(isinstance(ci, dict) and bool(re.fullmatch(r"[0-9a-fA-F]{40}|[0-9a-fA-F]{64}", str(ci.get("headSha")))), "ci.headSha가 전체 SHA가 아니다")
        checks = ci.get("checks")
        need(isinstance(checks, list) and bool(checks) and all(isinstance(c, dict) and isinstance(c.get("name"), str) and c["name"].strip() for c in checks),
             "ci.checks에 name이 있는 검사가 없다")
    need(reviews is None or isinstance(reviews, list) and all(isinstance(r, dict) and type(r.get("id")) is int for r in reviews),
         "reviews[].id가 숫자가 아니다")
    return {"ci": ci, "reviews": list(dict.fromkeys(r["id"] for r in reviews or []))}


def ci_fix(ci: dict, root: Path, pr: dict | None, notes: list[str]) -> list[dict]:
    """CI 실패 → 요청 하나. 검사가 실패한 뒤 새 커밋이 있으면 그 결과는 낡았으므로 반영하지 않는다."""
    sha = ci["headSha"].lower()
    if sha != _git(root, "rev-parse", "HEAD") and _gitp(root, "merge-base", "--is-ancestor", sha, "HEAD").returncode == 0:
        notes.append(f"반영하지 않은 CI 실패: {sha[:7]} 뒤에 새 커밋이 있다")
        return []
    names = ", ".join(" ".join(c["name"].split()) + (f" ({c['conclusion']})" if c.get("conclusion") else "") for c in ci["checks"])
    url = next((c["url"] for c in ci["checks"] if c.get("url")), None) or (pr or {}).get("url") or f"커밋 {sha[:7]}"
    return [{"id": f"ci:{sha}", "url": url, "thread": None, "items": [f"CI 검사 실패: {names} — 로컬에서 재현해 고친다"]}]


def collect_fixes(key: str, ctx_file: Path, root: Path, level: str | None, notes: list[str]) -> list[str]:
    """Jira와 PR, 외부 실행기의 새 수정 요청을 context `prFixes`에 적고 고칠 것을 돌려준다. Jira 요청의 id는 `j`로 시작한다."""
    given = read_fix_file()
    ctx = read_ctx(ctx_file)
    steps = ctx.get("completedSteps") or []
    draft = level != "L1" and "test-write" not in steps and spec_written(key, ctx, root, level)   # 계획을 승인받기 전
    if "impl" not in steps:
        if given["ci"] or given["reviews"]:
            notes.append("GREENLIGHT_FIX_FILE의 요청을 반영하지 않았다: 구현이 아직 끝나지 않았다")
        if not draft:
            return []
        given = {"ci": None, "reviews": []}
    known = ctx.get("prFixes") or []
    seen = {k["id"] for k in known}
    reviews = [n for n in given["reviews"] if f"v{n}" not in seen]
    todo = jira_fixes(key, ctx_file, notes)
    pr = None
    if _git(root, "remote"):   # 원격이 없으면 PR도 없다
        gate = _load("sdlc-gate.py")
        pr = _pr(gate, ctx, key)
    if pr:
        mine, ignored = gate.fix_requests(root, ctx, pr, **({"reviews": reviews} if reviews else {}))
        todo += mine
        notes += [f"반영하지 않은 수정 요청: {i.get('reason') or '@' + i['author'] + '는 작업 담당자나 코드 오너가 아니다'} ({i['url']})" for i in ignored]
    elif reviews:
        notes.append(f"반영하지 않은 수정 요청: 열린 PR이 없다 (리뷰 {', '.join(map(str, reviews))})")
    if given["ci"] and f"ci:{given['ci']['headSha'].lower()}" not in seen:
        todo += ci_fix(given["ci"], root, pr, notes)
    new = [{**f, "pr": pr["number"] if pr else None, "head": _git(root, "rev-parse", "HEAD"), **({"artifact": True} if draft else {})}
           for f in todo if f["id"] not in seen]
    if not new:
        return []
    items = [f"{i} (요청: {f['url']})" for f in new for i in f["items"]]
    ts = upd._now_utc_iso()
    slot = "artifactFix" if draft else "pendingFix"
    pending = {"items": list(dict.fromkeys([*((ctx.get(slot) or {}).get("items") or []), *items])), "requestedAt": ts}
    if draft:
        for i, f in enumerate(ctx_files(root, ctx, ctx_file)):
            upd.update_context(f, key, "-", "-", ts, {"prFixes": [*known, *new], slot: pending} if i == 0 else None, ["approach"])
        notes.append(f"산출물 수정 요청 {len(items)}건을 읽었다")
        return items
    # 한 번에 적는다 — 요청만 적히고 pendingFix가 빠지면 처리한 것으로 보인다
    upd.update_context(str(ctx_file), key, "-", "-", ts,
                       {"prFixes": [*known, *new], slot: pending, "fixAttempts": None, "handedOver": None})
    notes.append(f"수정 요청 {len(items)}건을 읽었다")
    return items


def settle_fixes(key: str, ctx_file: Path, root: Path, status: str | None, notes: list[str]) -> None:
    """수정이 끝난 요청(pendingFix, 산출물 요청이면 artifactFix가 비었다)을 기록하고 답글을 단다. 답글이 실패하면 다음 실행이 다시 단다."""
    ctx = read_ctx(ctx_file)
    fixes = ctx.get("prFixes") or []
    ready = [f for f in fixes if not f.get("repliedAt") and not ctx.get("artifactFix" if f.get("artifact") else "pendingFix")]
    if not ready:
        return
    def save() -> None:
        upd.update_context(str(ctx_file), key, "-", "-", upd._now_utc_iso(), {"prFixes": fixes})

    for f in ready:
        if not f.get("doneAt"):
            which = ["--", *(f"work/{key}/{n}.md" for n in ("intent", "spec", "plan"))] if f.get("artifact") else []
            commits = _git(root, "log", "--format=%h", *([] if which else ["--fixed-strings", f"--grep=fix({key})"]), f"{f['head']}..HEAD", *which).split()
            f.update(doneAt=upd._now_utc_iso(), commits=commits[::-1])
    save()
    verdict = "재검증을 통과했습니다." if status == "completed" else "재검증은 아직 통과하지 않았습니다."
    after = {"awaiting_approval": " 새 커밋으로 다시 승인을 요청했습니다.", None: ""}.get(status, " 고친 계획으로 이어서 진행했습니다.")
    for f in ready:
        text = (f"산출물을 고쳤습니다: {', '.join(f['commits'])}.{after}" if f["commits"] and f.get("artifact")
                else f"수정했습니다: {', '.join(f['commits'])}. {verdict}" if f["commits"]
                else f"{'산출물을' if f.get('artifact') else '코드를'} 바꾸지 않고 끝났습니다. 원하는 결과가 아니면 새 코멘트에 `FIX`로 다시 적어 주세요.")
        try:
            if f["id"].startswith("j"):
                cli = _load("pms-cli.py")
                cli.fix_reply(cli.Client(cli.load_credentials()), key, f["url"], text)
                text = f"이슈에서 받은 수정 요청입니다. {text}"   # PR에는 받은 요청과 결과를 기록으로 남긴다
            if f.get("pr"):
                _load("sdlc-gate.py").reply_fix(f["pr"], f, text)
        except (SystemExit, Exception) as e:
            notes.append(f"수정 요청 답글 실패 ({f['url']}): {e}")
            continue
        f["repliedAt"] = upd._now_utc_iso()
        save()


# ---------------------------------------------------------------- 마무리

def write_log(key: str, result: dict, ctx: dict, root: Path) -> bool:
    main = repo_root(root, ctx)
    if not main:
        return False
    log = _load("append-run-log.py")
    try:
        log.append(str(main / "docs" / "run-log"), log.build_entry(key, result, ctx, "auto"))
    except OSError:
        return False
    return True


def approve_line(key: str, result: dict, root: Path) -> str | None:
    """승인자가 그대로 복사할 줄. SHA는 그 산출물을 마지막으로 바꾼 커밋이다."""
    if result.get("status") != "awaiting_approval":
        return None
    name = "plan" if result.get("artifact") in (None, "spec·plan") else result["artifact"]
    return f"APPROVE {name} {_git(root, 'log', '-1', '--format=%h', '--', f'work/{key}/{name}.md') or '<SHA>'}"


def begin(key: str, ctx_file: Path, opt: dict) -> dict:
    root = ctx_file.parent
    ctx = read_ctx(ctx_file)
    where = ctx.get("worktreePath")
    if where and os.path.normcase(os.path.realpath(where)) != os.path.normcase(os.path.realpath(root)):
        raise RunError(f"worktree가 아니다. `cd {where}` 후 다시 실행한다")
    notes: list[str] = []
    labels = (ctx.get("cachedIssue") or {}).get("labels") or []
    level = ctx.get("level") or next((x[5:] for x in labels if re.fullmatch(r"sdlc-L[123]", str(x))), None)

    def stop(status: str, **extra) -> dict:
        now = read_ctx(ctx_file)
        result = {"status": status, "completedSteps": now.get("completedSteps") or [], "level": level, "prUrl": None, **extra}
        return {"ready": False, "result": result, "open": brief(open_questions(now)), "notes": notes,
                **({"approveLine": approve_line(key, result, root)} if status == "awaiting_approval" else {}),
                "runLog": write_log(key, result, now, root)}

    lock = lock_path(root)
    pid = opt["pid"] or claude_pid()
    token, holder = acquire(lock, key, pid, opt["force"], [ctx_file, lock.parent / "logs" / "HEAD"])
    if not token:
        same = bool(pid and holder.get("pid") == pid)
        return {**stop("already_running", reason=f"{holder.get('startedAt') or '방금'}에 시작한 실행이 이 worktree를 쓰고 있다"),
                "sameSession": same}
    keep = False
    try:
        files = ctx_files(root, ctx, ctx_file)
        settle_fixes(key, ctx_file, root, None, notes)
        try:
            collect_fixes(key, ctx_file, root, level, notes)
        except FixFileError as e:
            return stop("aborted", retryable=False, reason=str(e))
        except Exception as e:   # 읽지 못한 채 진행하면 요청을 남겨 두고 완료로 끝난다
            return stop("aborted", retryable=True, reason=f"수정 요청을 읽지 못했다: {e}")
        ctx = read_ctx(ctx_file)
        items = list(dict.fromkeys([*((ctx.get("pendingFix") or {}).get("items") or []), *opt["fix"]]))
        if opt["fix"]:
            ts = upd._now_utc_iso()
            upd.update_context(files[0], key, "-", "-", ts, {"pendingFix": {"items": items, "requestedAt": ts}, "fixAttempts": None, "handedOver": None})
        if not level:
            return stop("level_unconfirmed", stage="start")
        for refreshed in (False, True):   # 답을 받은 뒤 이슈를 새로 읽는다. 바뀐 이슈가 질문을 남기면 같은 길로 묻는다
            if refreshed:
                blocked = refresh_issue(key, files, level, notes)
                if blocked:
                    return stop(**blocked)
            waiting = open_questions(read_ctx(ctx_file))
            if not waiting:
                continue
            if any(q.get("via") == "jira" or q.get("class") == "defaultable" for q in waiting):
                pull(key, ctx_file, notes)
            publish(key, ctx_file, root, notes)
            waiting = open_questions(read_ctx(ctx_file))
            if waiting:
                mine = [q for q in waiting if q.get("via") != "jira"]
                if mine and not opt["no_ask"] and not headless():
                    return {"ready": False, "ask": brief(mine), "open": brief(waiting), "notes": notes}
                return stop("awaiting_answers", stage=stage_of(waiting), awaitingKind="answers")
        ctx = read_ctx(ctx_file)
        external = gln.external_test_writer()
        if external:
            take_test_result(key, files, read_ctx(ctx_file))
            apply_test_answers(key, files, read_ctx(ctx_file))
        elif ctx.get("testWriteRequest"):   # 끄고 이어 가면 남은 요청은 쓰지 않는다. 같은 이견이 다시 올라온다
            upd.update_context(files[0], key, "-", "-", upd._now_utc_iso(), {"testWriteRequest": None})
        apply_rulings(key, files, read_ctx(ctx_file))
        ctx = read_ctx(ctx_file)
        items = list(dict.fromkeys([*((ctx.get("pendingFix") or {}).get("items") or []), *opt["fix"]]))
        handed = ctx.get("handedOver")
        if handed and not items:
            # 사람이 직접 보기로 했다. 그 뒤 커밋이 없으면 같은 검증을 되풀이하지 않는다
            if handed.get("head") == (_git(root, "rev-parse", "HEAD") or None):
                return stop("handed_over", stage="verify")
            upd.update_context(files[0], key, "-", "-", upd._now_utc_iso(), {"handedOver": None, "fixAttempts": None})
            ctx = read_ctx(ctx_file)
        needed = hand_over_tests(key, files, level) if external and not opt["stop_after"] else None
        if needed:
            return stop(**needed)
        keep = True
        return {"ready": True, "token": token, "notes": notes, "args": {
            "taskId": key, "worktreePath": root.as_posix(), "completedSteps": ctx.get("completedSteps") or [],
            "level": level, "ctxFiles": files, "scriptsDir": Path(__file__).resolve().parent.as_posix(), "fixItems": items,
            "fixAttempts": ctx.get("fixAttempts") or 0, "stopAfter": opt["stop_after"],
            "testDisputes": (ctx.get("pendingTestDispute") or {}).get("items") or [],
            **({"externalTestWriter": True, "testRulings": ctx.get("testRulings") or {},
                "checksFailed": bool((ctx.get("pendingFix") or {}).get("checksFailed"))} if external else {})}}
    finally:
        if not keep:
            release(lock, token)


def end(key: str, ctx_file: Path, token: str | None, text: str) -> dict:
    root, notes = ctx_file.parent, []
    lock = lock_path(root)
    held = read_lock(lock) or {}
    try:
        try:
            result = json.loads(text)
            if not isinstance(result, dict) or not result.get("status"):
                raise ValueError("status가 없다")
        except ValueError as e:
            result = {"status": "aborted", "failedStage": None, "retryable": True, "reason": f"실행 결과를 읽지 못했다: {e}"}
        if held.get("token") == token and result.get("durationSec") is None:
            result["durationSec"] = max(0, int(time.time() - held["at"]))
        verified = result["status"]   # 경고를 묻느라 답변 대기로 바뀌어도 재검증은 통과한 것이다
        if verified == "completed":
            result = recall(result, read_ctx(ctx_file))
        resume, want = result.pop("resume", None), result.pop("testWriteRequest", None)
        if resume and resume.get("fixItems"):
            save_resume(key, ctx_files(root, read_ctx(ctx_file), ctx_file), resume)
        if verified == "test_write_needed":
            now = read_ctx(ctx_file)
            if not want or want.get("kind") not in ("initial", *RULED) or want["kind"] != "initial" and not (want.get("items") and result.get("stage") in ("impl", "verify-fix")):
                needed = {"status": "aborted", "failedStage": result.get("stage"), "retryable": True, "reason": "테스트 작성 요청의 내용이 없다"}
            else:
                needed = hand_over_tests(key, ctx_files(root, now, ctx_file), now.get("level") or result.get("level"),
                                         {"kind": want["kind"], "stage": result["stage"], "items": want["items"]} if want["kind"] != "initial" else None)
            result = {**result, **(needed or {"status": "aborted", "retryable": True, "reason": "test-write가 이미 기록돼 있다"})}
        result = to_question(key, ctx_file, result, notes)
        if result["status"] == "awaiting_answers":
            publish(key, ctx_file, root, notes)
        if verified == "awaiting_approval" and read_ctx(ctx_file).get("artifactFix"):   # L3의 intent·spec 단계는 approach를 기록하지 않는다
            upd.update_context(str(ctx_file), key, "-", "-", upd._now_utc_iso(), {"artifactFix": None})
        settle_fixes(key, ctx_file, root, verified, notes)
        ctx = read_ctx(ctx_file)
        if ctx.get("issueUnread"):
            notes.append(unread_note(ctx))
        return {"result": result, "open": brief(open_questions(ctx)), "approveLine": approve_line(key, result, root),
                "notes": notes, "runLog": write_log(key, result, ctx, root)}
    finally:
        if not release(lock, token):
            notes.append("실행 잠금이 이 실행의 것이 아니어서 풀지 않았다")


def sync_base(key: str, ctx_file: Path, base: str | None, stack_on: str | None) -> dict:
    root = ctx_file.parent
    ctx = read_ctx(ctx_file)
    if "test-write" in (ctx.get("completedSteps") or []):
        return {"status": "skipped", "reason": "테스트 커밋이 이미 있다"}
    if _git(root, "status", "--porcelain", "--untracked-files=no"):
        return {"status": "skipped", "reason": "커밋하지 않은 변경이 있다"}
    branch = _git(root, "branch", "--show-current")
    if not branch:
        return {"status": "error", "reason": "브랜치 위가 아니다"}
    lock = lock_path(root)
    token, _ = acquire(lock, key, claude_pid(), False, [ctx_file, lock.parent / "logs" / "HEAD"])
    if not token:
        return {"status": "already_running", "reason": "다른 실행이 이 worktree를 쓰고 있다"}
    try:
        return _sync_locked(key, ctx_file, ctx, root, branch, base or ctx.get("baseBranch") or "main", stack_on)
    finally:
        release(lock, token)


def _sync_locked(key: str, ctx_file: Path, ctx: dict, root: Path, branch: str, base: str, stack_on: str | None) -> dict:
    def fail(p: subprocess.CompletedProcess) -> dict:
        return {"status": "error", "reason": (p.stderr or p.stdout).strip()[-300:]}

    p = _gitp(root, "fetch", "origin", base)
    if p.returncode:
        return fail(p)
    p = _gitp(root, "ls-remote", "--heads", "origin", f"refs/heads/{branch}")
    if p.returncode:
        return fail(p)
    remote = p.stdout.split()[0] if p.stdout.strip() else None
    if remote:
        p = _gitp(root, "fetch", "origin", branch)
        if p.returncode:
            return fail(p)
        if _gitp(root, "merge-base", "--is-ancestor", remote, "HEAD").returncode:
            return {"status": "diverged", "reason": f"origin/{branch}에 로컬에 없는 커밋이 있다"}
    target = f"feature/{stack_on}" if stack_on else f"origin/{base}"
    target_sha, before = _git(root, "rev-parse", "--verify", f"{target}^{{commit}}"), _git(root, "rev-parse", "HEAD")
    if not target_sha:
        return {"status": "error", "reason": f"{target}를 찾지 못했다"}
    moved = bool(_gitp(root, "merge-base", "--is-ancestor", target_sha, "HEAD").returncode)
    if moved:
        p = _gitp(root, "rebase", target_sha)
        if p.returncode:
            files = _git(root, "diff", "--name-only", "--diff-filter=U")
            _gitp(root, "rebase", "--abort")
            return {"status": "conflict", "reason": f"{target}와 충돌: {', '.join(files.split()) or p.stderr.strip()[-200:]}"}
        if remote:
            p = _gitp(root, "push", f"--force-with-lease={branch}:{remote}", "origin", f"HEAD:refs/heads/{branch}")
            if p.returncode:   # 로컬만 옮겨 두면 다음 push가 계속 거절된다
                _gitp(root, "reset", "--keep", before)
                return fail(p)
    if stack_on:
        for f in ctx_files(root, ctx, ctx_file):
            upd.update_context(f, key, "-", "-", upd._now_utc_iso(),
                               {"stackedOn": {"key": stack_on, "branch": target, "sha": target_sha}})
    return {"status": "synced", "moved": moved, "pushed": moved and bool(remote)}


def main(argv: list[str]) -> int:
    for s in (sys.stdin, sys.stdout, sys.stderr):
        try:
            s.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError):
            pass
    opt = {"ctx": ".greenlight-context.json", "no_ask": False, "fix": [], "pid": None, "force": False, "token": None, "stop_after": None, "base": None, "stack_on": None}
    pos, args = [], list(argv)
    try:
        while args:
            a = args.pop(0)
            if a in ("--no-ask", "--force"):
                opt[a[2:].replace("-", "_")] = True
            elif a in ("--ctx", "--token", "--stop-after", "--base", "--stack-on"):
                opt[a[2:].replace("-", "_")] = args.pop(0)
            elif a == "--pid":
                opt["pid"] = int(args.pop(0))
            elif a == "--fix":
                opt["fix"].append(args.pop(0).strip())
            elif a.startswith("--"):
                raise RunError(f"알 수 없는 옵션: {a}")
            else:
                pos.append(a)
        if len(pos) != 2 or pos[0] not in ("begin", "end", "sync-base"):
            raise RunError("사용법: auto-run.py begin|end|sync-base <KEY> …")
        if opt["stop_after"] not in (None, "approach"):
            raise RunError("--stop-after는 approach만 받는다")
        opt["fix"] = [f for f in opt["fix"] if f]
        ctx_file = Path(gln.resolve(upd._native_path(opt["ctx"]))).resolve()
        read_ctx(ctx_file)
        os.chdir(ctx_file.parent)
        if pos[0] == "begin":
            out = begin(pos[1], ctx_file, opt)
        elif pos[0] == "end":
            out = end(pos[1], ctx_file, opt["token"], sys.stdin.read())
        else:
            out = sync_base(pos[1], ctx_file, opt["base"], opt["stack_on"])
    except (RunError, upd.ContextError, IndexError, ValueError, OSError) as e:
        print(f"auto-run: {e or '옵션 값이 없다'}", file=sys.stderr)
        return 2
    print(json.dumps(out, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
