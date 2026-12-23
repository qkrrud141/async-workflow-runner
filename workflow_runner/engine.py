"""비동기 실행기: 의존 관계가 끝난 단계들을 동시에 돌리고, 단계마다 상태를 저장한다."""
from __future__ import annotations

import asyncio
import threading
import json
import os
import sys
import time
import traceback
from datetime import datetime
from pathlib import Path

from .steps import SIDE_EFFECT_TYPES, STEP_TYPES, ApprovalRejected, StepError, StepSkipped
from .workflow import render, validate_workflow, WorkflowError

DONE = "done"
FAILED = "failed"
SKIPPED = "skipped"
PENDING = "pending"
RUNNING = "running"
BLOCKED = "blocked"


def now_str() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def run_in_daemon_thread(func, *args) -> asyncio.Future:
    """단계를 따로 도는 스레드에서 실행한다.

    기본 작업 스레드 묶음(to_thread)은 프로그램이 끝날 때 남은 작업을 기다리므로,
    제한 시간을 넘겨 버린 단계 때문에 프로그램이 늦게 끝나지 않도록 따로 도는 스레드를 쓴다.
    """
    loop = asyncio.get_running_loop()
    fut: asyncio.Future = loop.create_future()

    def deliver(setter, value):
        if not loop.is_closed():
            try:
                loop.call_soon_threadsafe(lambda: None if fut.done() else setter(value))
            except RuntimeError:
                pass

    def worker():
        try:
            res = func(*args)
        except BaseException as e:  # noqa: BLE001
            deliver(fut.set_exception, e)
        else:
            deliver(fut.set_result, res)

    threading.Thread(target=worker, daemon=True).start()
    return fut


class Logger:
    def __init__(self, log_path: Path | None, quiet: bool = False, prefix: str = ""):
        self.log_path = log_path
        self.quiet = quiet
        self.prefix = prefix
        self._lock = asyncio.Lock()
        if log_path:
            log_path.parent.mkdir(parents=True, exist_ok=True)

    def __call__(self, msg: str):
        line = f"{now_str()} {self.prefix}{msg}"
        if not self.quiet:
            print(line, flush=True)
        if self.log_path:
            with open(self.log_path, "a", encoding="utf-8") as f:
                f.write(line + "\n")


def atomic_write_json(path: Path, data: dict):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2, default=str)
    os.replace(tmp, path)


class Runner:
    def __init__(
        self,
        wf: dict,
        state_path: Path,
        log: Logger,
        *,
        resume: bool = False,
        dry_run: bool = False,
        max_concurrency: int | None = None,
        auto_approve: bool = False,
        base_dir: Path | None = None,
        variables: dict | None = None,
        retry_delay: float | None = None,
        no_prompt: bool = False,
    ):
        self.wf = wf
        self.state_path = Path(state_path)
        self.log = log
        self.resume = resume
        self.dry_run = dry_run
        self.max_concurrency = max_concurrency or wf.get("max_concurrency") or 4
        self.auto_approve = auto_approve
        self.base_dir = Path(base_dir) if base_dir else Path(wf["_dir"])
        self.variables = variables or {}
        self.retry_delay = retry_delay if retry_delay is not None else float(wf.get("retry_delay", 1))
        self.no_prompt = no_prompt
        self.steps = {s["id"]: s for s in wf["steps"]}
        self.state: dict = {}
        self.save_lock = asyncio.Lock()
        # 시험용: 단계가 시작/끝날 때 호출
        self.on_event = None

    # ------------------------------------------------------------ 상태
    def _new_state(self) -> dict:
        return {
            "workflow": self.wf.get("name", Path(self.wf["_path"]).stem),
            "workflow_file": self.wf["_path"],
            "started_at": now_str(),
            "updated_at": now_str(),
            "status": RUNNING,
            "variables": self.variables,
            "steps": {sid: {"status": PENDING, "attempts": 0} for sid in self.steps},
        }

    def load_or_create_state(self):
        if self.resume and self.state_path.is_file():
            with open(self.state_path, "r", encoding="utf-8") as f:
                self.state = json.load(f)
            st = self.state.setdefault("steps", {})
            for sid in self.steps:
                s = st.setdefault(sid, {"status": PENDING, "attempts": 0})
                # 끝나지 않은 채 멈춘 단계와 실패/막힌 단계는 다시 시도
                if s.get("status") in (RUNNING, FAILED, BLOCKED, PENDING):
                    s["status"] = PENDING
                    s.pop("error", None)
            done = [sid for sid, s in st.items() if s.get("status") in (DONE, SKIPPED)]
            self.log(f"이전 상태를 불러왔습니다. 이미 끝난 단계 {len(done)}개는 건너뜁니다: {', '.join(done) or '없음'}")
            self.state["status"] = RUNNING
            self.state["resumed_at"] = now_str()
        else:
            if self.resume:
                self.log(f"이전 상태 파일({self.state_path.name})이 없어 처음부터 실행합니다.")
            self.state = self._new_state()

    def save(self):
        if self.dry_run:
            return
        self.state["updated_at"] = now_str()
        atomic_write_json(self.state_path, self.state)

    def status_of(self, sid: str) -> str:
        return self.state["steps"][sid]["status"]

    def context(self) -> dict:
        results = {sid: s.get("result", {}) for sid, s in self.state["steps"].items()}
        ctx = {
            "workflow_dir": self.wf["_dir"],
            "base_dir": str(self.base_dir),
            "today": datetime.now().strftime("%Y-%m-%d"),
            "now": now_str(),
            "steps": results,
            "vars": self.wf.get("vars", {}),
        }
        ctx.update(self.variables)
        return ctx

    # ------------------------------------------------------------ 단계 하나 실행
    async def run_step(self, sid: str, sem: asyncio.Semaphore):
        step = self.steps[sid]
        st = self.state["steps"][sid]
        name = step.get("name", sid)
        stype = step["type"]
        retries = int(step.get("retries") or 0)
        timeout = step.get("timeout")
        delay = float(step.get("retry_delay", self.retry_delay))

        if self.dry_run and stype in SIDE_EFFECT_TYPES and stype != "approval":
            st.update(status=SKIPPED, reason="미리보기: 실제로 실행하지 않음")
            self.log(f"  [미리보기] {name} ({sid}) - 파일/명령을 바꾸는 단계라 실행하지 않음")
            return
        if self.dry_run and stype == "approval":
            st.update(status=DONE, result={"approved": True, "by": "미리보기"})
            self.log(f"  [미리보기] {name} ({sid}) - 승인된 것으로 처리")
            return

        async with sem:
            attempt = 0
            while True:
                attempt += 1
                st["status"] = RUNNING
                st["attempts"] = st.get("attempts", 0) + 1
                st["started_at"] = now_str()
                async with self.save_lock:
                    self.save()
                self.log(f"▶ 시작: {name} ({sid})" + (f" - {attempt}번째 시도" if attempt > 1 else ""))
                if self.on_event:
                    self.on_event(sid, "start")
                t0 = time.monotonic()
                try:
                    params = render(step.get("params", {}), self.context())
                    ctx = self.context()
                    if self.dry_run:
                        # 미리보기에서는 결과 파일을 쓰지 않는다 (계산은 그대로 해서 뒤 단계가 쓸 수 있게)
                        params = dict(params)
                        for k in ("output", "file", "save_to"):
                            params.pop(k, None)
                    ctx.update({
                        "auto_approve": self.auto_approve,
                        "no_prompt": self.no_prompt,
                        "_log": self.log,
                        "_timeout": float(timeout) if timeout else None,
                    })
                    func = STEP_TYPES[stype]
                    # 작업 스레드는 중간에 멈출 수 없으므로, 제한 시간이 지나면 결과를 기다리지 않고 실패로 처리한다
                    fut = run_in_daemon_thread(func, params, ctx)
                    if timeout:
                        done_set, _ = await asyncio.wait({fut}, timeout=float(timeout))
                        if not done_set:
                            fut.add_done_callback(lambda f: f.cancelled() or f.exception())
                            raise asyncio.TimeoutError()
                        result = fut.result()
                    else:
                        result = await fut
                    elapsed = time.monotonic() - t0
                    st.update(status=DONE, result=result if isinstance(result, dict) else {"value": result},
                              finished_at=now_str(), seconds=round(elapsed, 3))
                    st.pop("error", None)
                    self.log(f"✔ 완료: {name} ({sid}) - {elapsed:.2f}초")
                    if self.on_event:
                        self.on_event(sid, "end")
                    break
                except StepSkipped as e:
                    st.update(status=SKIPPED, reason=str(e), finished_at=now_str())
                    self.log(f"↷ 건너뜀: {name} ({sid}) - {e}")
                    if self.on_event:
                        self.on_event(sid, "end")
                    break
                except BaseException as e:  # noqa: BLE001
                    if isinstance(e, (KeyboardInterrupt, SystemExit, asyncio.CancelledError)):
                        raise
                    if isinstance(e, asyncio.TimeoutError):
                        err = f"제한 시간 {timeout}초를 넘겼습니다"
                    elif isinstance(e, (StepError, WorkflowError)):
                        err = str(e)
                    elif isinstance(e, FileNotFoundError):
                        err = f"파일을 찾을 수 없습니다: {e.filename}"
                    else:
                        err = f"{type(e).__name__}: {e}"
                    if self.on_event:
                        self.on_event(sid, "end")
                    if attempt <= retries and not isinstance(e, ApprovalRejected):
                        self.log(f"✖ 실패: {name} ({sid}) - {err} → {delay}초 뒤 다시 시도 ({attempt}/{retries + 1})")
                        st["last_error"] = err
                        await asyncio.sleep(delay)
                        continue
                    st.update(status=FAILED, error=err, finished_at=now_str())
                    self.log(f"✖ 실패: {name} ({sid}) - {err}")
                    break
            async with self.save_lock:
                self.save()

    # ------------------------------------------------------------ 전체 실행
    async def run(self) -> bool:
        errors = validate_workflow(self.wf)
        if errors:
            raise WorkflowError("\n".join(errors))
        self.load_or_create_state()
        self.save()
        sem = asyncio.Semaphore(int(self.max_concurrency))
        running: dict[str, asyncio.Task] = {}
        self.log(f"워크플로 '{self.state['workflow']}' 실행 시작 (동시 실행 최대 {self.max_concurrency}개"
                 + (", 미리보기" if self.dry_run else "") + ")")

        try:
            while True:
                progressed = False
                for sid, step in self.steps.items():
                    st = self.state["steps"][sid]
                    if st["status"] != PENDING or sid in running:
                        continue
                    deps = step.get("depends_on", [])
                    dep_status = [self.status_of(d) for d in deps]
                    bad = [d for d, s in zip(deps, dep_status) if s in (FAILED, BLOCKED)]
                    if bad:
                        st.update(status=BLOCKED, error=f"앞 단계가 실패하거나 막혀서 실행하지 않음: {', '.join(bad)}")
                        self.log(f"⊘ 막힘: {step.get('name', sid)} ({sid}) - 앞 단계 {', '.join(bad)} 실패")
                        progressed = True
                        continue
                    if all(s in (DONE, SKIPPED) for s in dep_status):
                        running[sid] = asyncio.create_task(self.run_step(sid, sem))
                if progressed:
                    async with self.save_lock:
                        self.save()
                if not running:
                    if any(self.state["steps"][s]["status"] == PENDING for s in self.steps):
                        continue
                    break
                done, _ = await asyncio.wait(running.values(), return_when=asyncio.FIRST_COMPLETED)
                for t in done:
                    for sid, task in list(running.items()):
                        if task is t:
                            del running[sid]
                    t.result()
        except (KeyboardInterrupt, asyncio.CancelledError):
            for t in running.values():
                t.cancel()
            self.state["status"] = "interrupted"
            self.save()
            self.log("실행이 중단되었습니다. 나중에 --resume 으로 이어서 할 수 있습니다.")
            raise

        statuses = {sid: s["status"] for sid, s in self.state["steps"].items()}
        ok = all(s in (DONE, SKIPPED) for s in statuses.values())
        self.state["status"] = "success" if ok else "failed"
        self.state["finished_at"] = now_str()
        self.save()
        n_done = sum(1 for s in statuses.values() if s == DONE)
        n_skip = sum(1 for s in statuses.values() if s == SKIPPED)
        n_fail = sum(1 for s in statuses.values() if s == FAILED)
        n_block = sum(1 for s in statuses.values() if s == BLOCKED)
        self.log(f"실행 끝: {'성공' if ok else '실패'} - 완료 {n_done}, 건너뜀 {n_skip}, 실패 {n_fail}, 막힘 {n_block}")
        if not ok:
            for sid, s in self.state["steps"].items():
                if s["status"] in (FAILED, BLOCKED):
                    self.log(f"   - {self.steps[sid].get('name', sid)} ({sid}): {s.get('error')}")
            if not self.dry_run:
                self.log(f"원인을 고친 뒤 --resume 으로 다시 실행하면 끝난 단계는 건너뛰고 이어서 합니다. (상태 파일: {self.state_path})")
        return ok
