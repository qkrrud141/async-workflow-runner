"""단위 시험. 실행: python -m pytest -q"""
import asyncio
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from workflow_runner.engine import Logger, Runner  # noqa: E402
from workflow_runner.workflow import validate_workflow  # noqa: E402


def make_wf(tmp: Path, steps, **extra) -> dict:
    data = {"name": "시험", "steps": steps, **extra}
    p = tmp / "wf.json"
    p.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    data["_path"] = str(p)
    data["_dir"] = str(tmp)
    return data


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.log = Logger(self.tmp / "test.log", quiet=True)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def run_wf(self, wf, **kw):
        runner = Runner(wf, self.tmp / "wf.state.json", self.log, auto_approve=True, retry_delay=0.05, **kw)
        events = []
        runner.on_event = lambda sid, ev: events.append((sid, ev, time.monotonic()))
        ok = asyncio.run(runner.run())
        return ok, runner, events

    def state(self):
        return json.loads((self.tmp / "wf.state.json").read_text(encoding="utf-8"))


class TestOrder(Base):
    def test_dependency_order(self):
        steps = [
            {"id": "c", "type": "wait", "depends_on": ["b"], "params": {"seconds": 0.05}},
            {"id": "a", "type": "wait", "params": {"seconds": 0.05}},
            {"id": "b", "type": "wait", "depends_on": ["a"], "params": {"seconds": 0.05}},
            {"id": "d", "type": "wait", "depends_on": ["b", "c"], "params": {"seconds": 0.05}},
        ]
        ok, runner, events = self.run_wf(make_wf(self.tmp, steps))
        self.assertTrue(ok)
        starts = [sid for sid, ev, _ in events if ev == "start"]
        ends = [sid for sid, ev, _ in events if ev == "end"]
        self.assertEqual(starts, ["a", "b", "c", "d"])
        self.assertEqual(ends, ["a", "b", "c", "d"])

    def test_parallel_execution(self):
        steps = [{"id": "start", "type": "wait", "params": {"seconds": 0.01}}]
        for i in range(3):
            steps.append({"id": f"p{i}", "type": "wait", "depends_on": ["start"], "params": {"seconds": 0.6}})
        steps.append({"id": "end", "type": "notify", "depends_on": ["p0", "p1", "p2"], "params": {"message": "끝"}})
        t0 = time.monotonic()
        ok, runner, events = self.run_wf(make_wf(self.tmp, steps), max_concurrency=3)
        elapsed = time.monotonic() - t0
        self.assertTrue(ok)
        self.assertLess(elapsed, 1.4, f"동시에 실행되지 않은 것 같음: {elapsed:.2f}초")
        # 세 갈래가 겹쳐서 실행됐는지: 두 번째 갈래 시작이 첫 갈래 끝보다 먼저
        ev = {(s, e): t for s, e, t in events}
        self.assertLess(ev[("p1", "start")], ev[("p0", "end")])

    def test_max_concurrency_limit(self):
        steps = [{"id": f"p{i}", "type": "wait", "params": {"seconds": 0.4}} for i in range(4)]
        t0 = time.monotonic()
        ok, _, _ = self.run_wf(make_wf(self.tmp, steps), max_concurrency=1)
        self.assertTrue(ok)
        self.assertGreater(time.monotonic() - t0, 1.4)


class TestRetryTimeout(Base):
    def test_retry_then_success(self):
        marker = self.tmp / "m.txt"
        steps = [{"id": "r", "type": "fail", "retries": 3,
                  "params": {"succeed_after_marker": str(marker), "succeed_on": 3}}]
        ok, _, events = self.run_wf(make_wf(self.tmp, steps))
        self.assertTrue(ok)
        st = self.state()["steps"]["r"]
        self.assertEqual(st["status"], "done")
        self.assertEqual(st["attempts"], 3)

    def test_retry_exhausted_blocks_dependents(self):
        steps = [
            {"id": "r", "type": "fail", "retries": 1, "params": {"message": "늘 실패"}},
            {"id": "next", "type": "notify", "depends_on": ["r"], "params": {"message": "x"}},
            {"id": "other", "type": "notify", "params": {"message": "다른 갈래"}},
        ]
        ok, _, _ = self.run_wf(make_wf(self.tmp, steps))
        self.assertFalse(ok)
        st = self.state()
        self.assertEqual(st["steps"]["r"]["status"], "failed")
        self.assertEqual(st["steps"]["r"]["attempts"], 2)
        self.assertEqual(st["steps"]["next"]["status"], "blocked")
        self.assertEqual(st["steps"]["other"]["status"], "done")
        self.assertEqual(st["status"], "failed")

    def test_timeout(self):
        steps = [
            {"id": "slow", "type": "wait", "timeout": 0.3, "params": {"seconds": 2}},
            {"id": "after", "type": "notify", "depends_on": ["slow"], "params": {"message": "x"}},
        ]
        t0 = time.monotonic()
        ok, _, _ = self.run_wf(make_wf(self.tmp, steps))
        self.assertFalse(ok)
        self.assertLess(time.monotonic() - t0, 1.8)
        st = self.state()["steps"]
        self.assertEqual(st["slow"]["status"], "failed")
        self.assertIn("제한 시간", st["slow"]["error"])
        self.assertEqual(st["after"]["status"], "blocked")

    def test_shell_timeout(self):
        cmd = [sys.executable, "-c", "import time; time.sleep(5)"]
        steps = [{"id": "s", "type": "shell", "timeout": 0.5, "params": {"command": cmd}}]
        ok, _, _ = self.run_wf(make_wf(self.tmp, steps))
        self.assertFalse(ok)


class TestResume(Base):
    def test_resume_skips_done_steps(self):
        marker = self.tmp / "count.txt"
        steps = [
            {"id": "a", "type": "write_file", "params": {"path": "a.txt", "content": "a"}},
            {"id": "b", "type": "fail", "depends_on": ["a"],
             "params": {"succeed_after_marker": str(marker), "succeed_on": 2}},
            {"id": "c", "type": "write_file", "depends_on": ["b"], "params": {"path": "c.txt", "content": "c"}},
        ]
        wf = make_wf(self.tmp, steps)
        ok, _, _ = self.run_wf(wf)
        self.assertFalse(ok)
        st = self.state()
        self.assertEqual(st["steps"]["a"]["status"], "done")
        self.assertEqual(st["steps"]["b"]["status"], "failed")
        a_finished = st["steps"]["a"]["finished_at"]

        ok, _, events = self.run_wf(wf, resume=True)
        self.assertTrue(ok)
        started = [s for s, e, _ in events if e == "start"]
        self.assertNotIn("a", started)
        self.assertIn("b", started)
        self.assertIn("c", started)
        st = self.state()
        self.assertEqual(st["steps"]["a"]["finished_at"], a_finished)
        self.assertEqual(st["status"], "success")
        self.assertTrue((self.tmp / "c.txt").exists())

    def test_resume_uses_saved_results(self):
        steps = [
            {"id": "r", "type": "read_file", "params": {"path": "in.txt"}},
            {"id": "x", "type": "fail", "depends_on": ["r"], "params": {"message": "한번 실패"}},
            {"id": "w", "type": "write_file", "depends_on": ["x"],
             "params": {"path": "out.txt", "content": "읽은 내용: {steps.r.content}"}},
        ]
        (self.tmp / "in.txt").write_text("안녕하세요", encoding="utf-8")
        wf = make_wf(self.tmp, steps)
        ok, _, _ = self.run_wf(wf)
        self.assertFalse(ok)
        # 실패 원인을 고친 것처럼 x 단계를 성공하는 단계로 바꿈
        steps[1] = {"id": "x", "type": "notify", "depends_on": ["r"], "params": {"message": "ok"}}
        wf = make_wf(self.tmp, steps)
        ok, _, _ = self.run_wf(wf, resume=True)
        self.assertTrue(ok)
        self.assertEqual((self.tmp / "out.txt").read_text(encoding="utf-8"), "읽은 내용: 안녕하세요")

    def test_interrupted_running_step_is_rerun(self):
        steps = [{"id": "a", "type": "write_file", "params": {"path": "a.txt", "content": "a"}}]
        wf = make_wf(self.tmp, steps)
        (self.tmp / "wf.state.json").write_text(json.dumps({
            "workflow": "시험", "status": "interrupted",
            "steps": {"a": {"status": "running", "attempts": 1}}}), encoding="utf-8")
        ok, _, events = self.run_wf(wf, resume=True)
        self.assertTrue(ok)
        self.assertIn("a", [s for s, e, _ in events if e == "start"])


class TestValidation(Base):
    def test_cycle_detection(self):
        steps = [
            {"id": "a", "type": "wait", "depends_on": ["c"]},
            {"id": "b", "type": "wait", "depends_on": ["a"]},
            {"id": "c", "type": "wait", "depends_on": ["b"]},
        ]
        errors = validate_workflow({"steps": steps})
        self.assertTrue(any("순환" in e for e in errors), errors)

    def test_self_dependency_and_unknown(self):
        errors = validate_workflow({"steps": [{"id": "a", "type": "wait", "depends_on": ["a"]}]})
        self.assertTrue(errors)
        errors = validate_workflow({"steps": [{"id": "a", "type": "없는종류"}]})
        self.assertTrue(any("알 수 없는" in e for e in errors))
        errors = validate_workflow({"steps": [{"id": "a", "type": "wait", "depends_on": ["zz"]}]})
        self.assertTrue(any("존재하지 않는" in e for e in errors))

    def test_example_is_valid(self):
        from workflow_runner.workflow import load_workflow
        for name in ("order_workflow.json", "watch_workflow.json"):
            self.assertEqual(validate_workflow(load_workflow(ROOT / "examples" / name)), [])

    def test_cli_validate_cycle_exit_code(self):
        p = self.tmp / "cycle.json"
        p.write_text(json.dumps({"steps": [
            {"id": "a", "type": "wait", "depends_on": ["b"]},
            {"id": "b", "type": "wait", "depends_on": ["a"]}]}), encoding="utf-8")
        r = subprocess.run([sys.executable, "-m", "workflow_runner", "validate", str(p)],
                           cwd=ROOT, capture_output=True, text=True, encoding="utf-8")
        self.assertEqual(r.returncode, 2)
        self.assertIn("순환", r.stdout)


class TestSteps(Base):
    def test_csv_pipeline_and_templates(self):
        (self.tmp / "o.csv").write_text("이름,수량,단가,상태\n가,2,100,완료\n나,1,50,취소\n다,3,10,완료\n", encoding="utf-8")
        steps = [
            {"id": "r", "type": "read_csv", "params": {"path": "o.csv"}},
            {"id": "c", "type": "csv_compute", "depends_on": ["r"],
             "params": {"rows": "{steps.r.rows}", "compute": {"name": "금액", "multiply": ["수량", "단가"]}}},
            {"id": "f", "type": "csv_filter", "depends_on": ["c"],
             "params": {"rows": "{steps.c.rows}", "filter": {"column": "상태", "op": "!=", "value": "취소"}}},
            {"id": "s", "type": "csv_sum", "depends_on": ["f"], "params": {"rows": "{steps.f.rows}", "column": "금액"}},
            {"id": "g", "type": "csv_group", "depends_on": ["f"], "params": {"rows": "{steps.f.rows}", "by": "상태", "sum": "금액"}},
            {"id": "rep", "type": "report", "depends_on": ["s", "g"],
             "params": {"path": "rep.md", "title": "보고", "sections": [{"text": "합계 {steps.s.total}"}, {"table": "{steps.g.rows}"}]}},
            {"id": "mv", "type": "move_file", "depends_on": ["rep"], "params": {"source": "rep.md", "dest": "done/"}},
            {"id": "cp", "type": "copy_file", "depends_on": ["mv"], "params": {"source": "o.csv", "dest": "done/copy.csv"}},
        ]
        ok, _, _ = self.run_wf(make_wf(self.tmp, steps))
        self.assertTrue(ok)
        st = self.state()["steps"]
        self.assertEqual(st["s"]["result"]["total"], 230)
        text = (self.tmp / "done" / "rep.md").read_text(encoding="utf-8")
        self.assertIn("합계 230", text)
        self.assertTrue((self.tmp / "done" / "copy.csv").exists())
        self.assertTrue((self.tmp / "o.csv").exists())

    def test_validate_csv_failure(self):
        (self.tmp / "o.csv").write_text("수량\n1\n둘\n", encoding="utf-8")
        steps = [{"id": "v", "type": "validate_csv", "params": {"source": "o.csv", "numeric": ["수량"]}}]
        ok, _, _ = self.run_wf(make_wf(self.tmp, steps))
        self.assertFalse(ok)
        self.assertIn("검증 실패", self.state()["steps"]["v"]["error"])

    def test_dry_run_does_not_write(self):
        steps = [
            {"id": "w", "type": "write_file", "params": {"path": "x.txt", "content": "x"}},
            {"id": "n", "type": "notify", "depends_on": ["w"], "params": {"message": "ok"}},
        ]
        ok, _, _ = self.run_wf(make_wf(self.tmp, steps), dry_run=True)
        self.assertTrue(ok)
        self.assertFalse((self.tmp / "x.txt").exists())
        self.assertFalse((self.tmp / "wf.state.json").exists())

    def test_approval_rejected_without_auto(self):
        steps = [{"id": "ap", "type": "approval", "params": {"message": "?"}},
                 {"id": "n", "type": "notify", "depends_on": ["ap"], "params": {"message": "x"}}]
        runner = Runner(make_wf(self.tmp, steps), self.tmp / "wf.state.json", self.log, auto_approve=False)
        ok = asyncio.run(runner.run())
        self.assertFalse(ok)
        self.assertEqual(self.state()["steps"]["n"]["status"], "blocked")


class TestExampleAndWatch(Base):
    def cli(self, *args, timeout=60):
        # 윈도우 임베디드 파이썬은 현재 폴더를 모듈 경로에 넣지 않으므로 직접 알려 준다
        env = dict(os.environ, PYTHONIOENCODING="utf-8", PYTHONPATH=str(ROOT))
        return subprocess.run([sys.executable, "-m", "workflow_runner", *args], cwd=ROOT,
                              capture_output=True, text=True, encoding="utf-8", env=env, timeout=timeout)

    def test_example_workflow(self):
        ex = self.tmp / "examples"
        shutil.copytree(ROOT / "examples", ex)
        r = self.cli("run", str(ex / "order_workflow.json"), "--auto-approve")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        results = list((ex / "results").glob("*/주문_보고서.md"))
        self.assertEqual(len(results), 1)
        self.assertIn("총 매출(취소 제외): 308000원", results[0].read_text(encoding="utf-8"))

    def test_watch_folder(self):
        ex = self.tmp / "examples"
        shutil.copytree(ROOT / "examples", ex)
        inbox = self.tmp / "inbox"
        inbox.mkdir()
        shutil.copy(ex / "data" / "orders.csv", inbox / "good.csv")
        shutil.copy(ex / "data" / "orders_bad.csv", inbox / "bad.csv")
        r = self.cli("watch", str(inbox), str(ex / "watch_workflow.json"), "--once", "--interval", "0.3",
                     "--pattern", "*.csv", "--base-dir", str(ex), timeout=60)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertTrue((inbox / "done" / "good.csv").exists(), r.stdout)
        self.assertTrue((inbox / "failed" / "bad.csv").exists(), r.stdout)
        self.assertTrue((ex / "results" / "good" / "보고서.md").exists())
        self.assertFalse((ex / "results" / "bad").exists())


if __name__ == "__main__":
    unittest.main()
