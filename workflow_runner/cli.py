"""명령줄 화면: run / watch / validate"""
from __future__ import annotations

import argparse
import asyncio
import json
import shutil
import sys
import time
from pathlib import Path

from . import __version__
from .engine import Logger, Runner
from .workflow import WorkflowError, load_workflow, topo_levels, validate_workflow


def _force_utf8():
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:  # noqa: BLE001
            pass


def default_state_path(wf_path: Path) -> Path:
    return wf_path.with_name(wf_path.stem + ".state.json")


def default_log_path(wf_path: Path) -> Path:
    return wf_path.with_name("workflow.log")


def cmd_validate(args) -> int:
    try:
        wf = load_workflow(args.workflow)
    except WorkflowError as e:
        print(f"✖ {e}")
        return 2
    errors = validate_workflow(wf)
    if errors:
        print(f"✖ 워크플로에 문제가 {len(errors)}개 있습니다:")
        for e in errors:
            print(f"  - {e}")
        return 2
    print(f"✔ 워크플로 '{wf.get('name', Path(args.workflow).stem)}' 는 문제없습니다. 단계 {len(wf['steps'])}개")
    print("실행 순서 (같은 줄의 단계는 동시에 실행될 수 있음):")
    names = {s["id"]: s.get("name", s["id"]) for s in wf["steps"]}
    for i, level in enumerate(topo_levels(wf), 1):
        print(f"  {i}단계: " + ", ".join(f"{names[s]}({s})" for s in level))
    return 0


def _load_checked(path: str) -> dict:
    wf = load_workflow(path)
    errors = validate_workflow(wf)
    if errors:
        raise WorkflowError("워크플로에 문제가 있습니다:\n" + "\n".join(f"  - {e}" for e in errors))
    return wf


def cmd_run(args) -> int:
    wf_path = Path(args.workflow).resolve()
    try:
        wf = _load_checked(str(wf_path))
    except WorkflowError as e:
        print(f"✖ {e}")
        return 2
    state_path = Path(args.state).resolve() if args.state else default_state_path(wf_path)
    log_path = Path(args.log).resolve() if args.log else default_log_path(wf_path)
    log = Logger(log_path, quiet=args.quiet)
    base_dir = Path(args.base_dir).resolve() if args.base_dir else None
    runner = Runner(
        wf, state_path, log,
        resume=args.resume, dry_run=args.dry_run,
        max_concurrency=args.max_concurrency, auto_approve=args.auto_approve,
        base_dir=base_dir,
    )
    try:
        ok = asyncio.run(runner.run())
    except KeyboardInterrupt:
        print("중단되었습니다.")
        return 130
    if not args.dry_run:
        print(f"상태 파일: {state_path}")
        print(f"기록 파일: {log_path}")
    return 0 if ok else 1


def _unique(dest: Path) -> Path:
    if not dest.exists():
        return dest
    i = 1
    while True:
        cand = dest.with_name(f"{dest.stem}_{i}{dest.suffix}")
        if not cand.exists():
            return cand
        i += 1


async def watch_loop(args) -> int:
    folder = Path(args.folder).resolve()
    folder.mkdir(parents=True, exist_ok=True)
    wf_path = Path(args.workflow).resolve()
    wf_template = _load_checked(str(wf_path))
    done_dir = folder / "done"
    failed_dir = folder / "failed"
    work_dir = folder / ".workflow"
    for d in (done_dir, failed_dir, work_dir):
        d.mkdir(exist_ok=True)
    log = Logger(folder / "watch.log", quiet=args.quiet)
    pattern = args.pattern
    file_sem = asyncio.Semaphore(args.file_concurrency)
    sizes: dict[Path, int] = {}
    tasks: set[asyncio.Task] = set()
    processed = 0
    claimed: set[Path] = set()
    log(f"폴더 감시 시작: {folder} (찾는 파일: {pattern}, {args.interval}초마다 확인)")
    log("끝내려면 Ctrl+C 를 누르세요.")

    async def handle(path: Path):
        nonlocal processed
        async with file_sem:
            stem = path.stem
            state_path = work_dir / f"{path.name}.state.json"
            variables = {
                "input_file": str(path),
                "input_name": path.name,
                "input_stem": stem,
                "inbox": str(folder),
                "done_dir": str(done_dir),
                "failed_dir": str(failed_dir),
            }
            log(f"새 파일 발견: {path.name} → 처리 시작")
            wf = json.loads(json.dumps({k: v for k, v in wf_template.items()}))
            runner = Runner(
                wf, state_path, Logger(folder / "watch.log", quiet=args.quiet, prefix=f"[{path.name}] "),
                max_concurrency=args.max_concurrency, auto_approve=args.auto_approve,
                base_dir=Path(args.base_dir).resolve() if args.base_dir else None,
                variables=variables, no_prompt=not args.auto_approve,
                resume=state_path.exists(),
            )
            try:
                ok = await runner.run()
            except Exception as e:  # noqa: BLE001
                ok = False
                log(f"[{path.name}] 처리 중 오류: {e}")
            target_dir = done_dir if ok else failed_dir
            claimed.discard(path)
            if path.exists():
                target = _unique(target_dir / path.name)
                shutil.move(str(path), str(target))
                log(f"{path.name}: {'성공' if ok else '실패'} → {target_dir.name}/{target.name} 로 옮김")
            if state_path.exists():
                shutil.move(str(state_path), str(_unique(work_dir / f"{target_dir.name}_{path.name}.state.json")))
            processed += 1

    started = time.monotonic()
    try:
        while True:
            for p in sorted(folder.glob(pattern)):
                if not p.is_file() or p.name.startswith("~$"):
                    continue
                if p in claimed:
                    continue
                try:
                    size = p.stat().st_size
                except FileNotFoundError:
                    continue
                # 아직 복사 중인 파일을 잡지 않도록 크기가 두 번 연속 같을 때만 처리
                if sizes.get(p) != size:
                    sizes[p] = size
                    continue
                sizes.pop(p, None)
                claimed.add(p)
                t = asyncio.create_task(handle(p))
                tasks.add(t)
                t.add_done_callback(tasks.discard)
            remaining = [q for q in folder.glob(pattern) if q.is_file() and not q.name.startswith("~$")]
            if args.once and not tasks and not remaining:
                break
            if args.max_seconds and time.monotonic() - started > args.max_seconds:
                break
            await asyncio.sleep(args.interval)
    except (KeyboardInterrupt, asyncio.CancelledError):
        log("감시 중단 요청을 받았습니다.")
    if tasks:
        log(f"처리 중인 파일 {len(tasks)}개가 끝나기를 기다립니다...")
        await asyncio.gather(*tasks, return_exceptions=True)
    log(f"폴더 감시 끝. 처리한 파일 {processed}개")
    return 0


def cmd_watch(args) -> int:
    try:
        return asyncio.run(watch_loop(args))
    except WorkflowError as e:
        print(f"✖ {e}")
        return 2
    except KeyboardInterrupt:
        return 130


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="workflow-runner",
        description="데이터베이스나 서버 없이 업무 흐름을 비동기로 처리하는 실행기",
        formatter_class=argparse.RawTextHelpFormatter,
    )
    p.add_argument("--version", action="version", version=f"workflow-runner {__version__}")
    sub = p.add_subparsers(dest="command")

    r = sub.add_parser("run", help="워크플로 파일을 한 번 실행")
    r.add_argument("workflow", help="워크플로 JSON 파일")
    r.add_argument("--resume", action="store_true", help="이전 상태 파일을 읽어 끝난 단계는 건너뛰고 이어서 실행")
    r.add_argument("--dry-run", action="store_true", help="미리보기: 읽기 단계만 실행하고 파일을 바꾸거나 명령을 실행하는 단계는 건너뜀")
    r.add_argument("--max-concurrency", type=int, default=None, help="동시에 실행할 최대 단계 수 (기본: 워크플로 설정 또는 4)")
    r.add_argument("--auto-approve", action="store_true", help="승인 단계를 묻지 않고 자동 승인")
    r.add_argument("--state", help="상태 파일 위치 (기본: 워크플로이름.state.json)")
    r.add_argument("--log", help="기록 파일 위치 (기본: 워크플로 폴더의 workflow.log)")
    r.add_argument("--base-dir", help="상대 경로의 기준 폴더 (기본: 워크플로 파일이 있는 폴더)")
    r.add_argument("--quiet", action="store_true", help="화면에 진행 상황을 출력하지 않음")
    r.set_defaults(func=cmd_run)

    w = sub.add_parser("watch", help="폴더에 새 파일이 생기면 워크플로 실행")
    w.add_argument("folder", help="감시할 폴더 (받은 파일 폴더)")
    w.add_argument("workflow", help="워크플로 JSON 파일")
    w.add_argument("--pattern", default="*", help="처리할 파일 이름 패턴 (기본: *)")
    w.add_argument("--interval", type=float, default=2.0, help="폴더를 확인하는 간격(초), 기본 2")
    w.add_argument("--file-concurrency", type=int, default=2, help="동시에 처리할 파일 수, 기본 2")
    w.add_argument("--max-concurrency", type=int, default=None, help="파일 하나 안에서 동시에 실행할 최대 단계 수")
    w.add_argument("--auto-approve", action="store_true", help="승인 단계를 자동 승인 (없으면 승인 단계는 거절 처리)")
    w.add_argument("--base-dir", help="상대 경로의 기준 폴더 (기본: 워크플로 파일이 있는 폴더)")
    w.add_argument("--once", action="store_true", help="지금 있는 파일을 모두 처리하면 종료")
    w.add_argument("--max-seconds", type=float, default=None, help="지정한 시간이 지나면 종료")
    w.add_argument("--quiet", action="store_true", help="화면에 진행 상황을 출력하지 않음")
    w.set_defaults(func=cmd_watch)

    v = sub.add_parser("validate", help="워크플로 파일 검사 (순환 의존 등)")
    v.add_argument("workflow", help="워크플로 JSON 파일")
    v.set_defaults(func=cmd_validate)
    return p


def main(argv: list[str] | None = None) -> int:
    _force_utf8()
    argv = list(sys.argv[1:] if argv is None else argv)
    # "workflow-runner 워크플로.json" 처럼 명령 없이 파일만 주면 run 으로 처리
    if argv and not argv[0].startswith("-") and argv[0] not in ("run", "watch", "validate"):
        argv.insert(0, "run")
    parser = build_parser()
    args = parser.parse_args(argv)
    if not getattr(args, "command", None):
        parser.print_help()
        return 0
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
