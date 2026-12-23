"""워크플로 파일 읽기, 검사(순환 확인 포함), 템플릿 치환."""
from __future__ import annotations

import json
import re
from pathlib import Path

from .steps import STEP_TYPES


class WorkflowError(Exception):
    """워크플로 정의가 잘못되었을 때."""


_TEMPLATE = re.compile(r"\{([^{}]+)\}")


def load_workflow(path: str | Path) -> dict:
    p = Path(path)
    if not p.is_file():
        raise WorkflowError(f"워크플로 파일을 찾을 수 없습니다: {p}")
    try:
        with open(p, "r", encoding="utf-8-sig") as f:
            data = json.load(f)
    except json.JSONDecodeError as e:
        raise WorkflowError(f"JSON 형식이 잘못되었습니다 ({p}): {e}") from e
    data["_path"] = str(p.resolve())
    data["_dir"] = str(p.resolve().parent)
    return data


def validate_workflow(wf: dict) -> list[str]:
    """문제를 찾아 한국어 메시지 목록으로 돌려준다. 빈 목록이면 정상."""
    errors: list[str] = []
    steps = wf.get("steps")
    if not isinstance(steps, list) or not steps:
        return ["'steps' 목록이 비어 있거나 없습니다."]

    ids: list[str] = []
    for i, s in enumerate(steps):
        if not isinstance(s, dict):
            errors.append(f"{i + 1}번째 단계가 객체(JSON 사전)가 아닙니다.")
            continue
        sid = s.get("id")
        label = sid if isinstance(sid, str) and sid else f"{i + 1}번째 단계"
        if not isinstance(sid, str) or not sid.strip():
            errors.append(f"{i + 1}번째 단계에 'id'가 없습니다.")
        elif sid in ids:
            errors.append(f"단계 id가 중복됩니다: '{sid}'")
        else:
            ids.append(sid)
        stype = s.get("type")
        if stype not in STEP_TYPES:
            errors.append(f"[{label}] 알 수 없는 단계 종류 '{stype}'. 사용 가능: {', '.join(sorted(STEP_TYPES))}")
        deps = s.get("depends_on", [])
        if not isinstance(deps, list) or not all(isinstance(d, str) for d in deps):
            errors.append(f"[{label}] 'depends_on'은 단계 id 목록이어야 합니다.")
        for key, lo in (("retries", 0), ("timeout", 0)):
            if key in s and s[key] is not None:
                v = s[key]
                if isinstance(v, bool) or not isinstance(v, (int, float)) or v < lo:
                    errors.append(f"[{label}] '{key}'는 0 이상의 숫자여야 합니다.")
        if "params" in s and not isinstance(s["params"], dict):
            errors.append(f"[{label}] 'params'는 객체(JSON 사전)여야 합니다.")
    if errors:
        return errors

    idset = set(ids)
    graph: dict[str, list[str]] = {}
    for s in steps:
        deps = s.get("depends_on", [])
        for d in deps:
            if d not in idset:
                errors.append(f"[{s['id']}] 존재하지 않는 단계 '{d}'에 의존합니다.")
            if d == s["id"]:
                errors.append(f"[{s['id']}] 자기 자신에 의존할 수 없습니다.")
        graph[s["id"]] = [d for d in deps if d in idset and d != s["id"]]

    mc = wf.get("max_concurrency")
    if mc is not None and (isinstance(mc, bool) or not isinstance(mc, int) or mc < 1):
        errors.append("'max_concurrency'는 1 이상의 정수여야 합니다.")

    cycle = find_cycle(graph)
    if cycle:
        errors.append("단계 사이에 순환(서로 기다리는 고리)이 있습니다: " + " -> ".join(cycle))
    return errors


def find_cycle(graph: dict[str, list[str]]) -> list[str] | None:
    """graph[node] = node가 의존하는 노드들. 순환이 있으면 그 경로를 돌려준다."""
    WHITE, GRAY, BLACK = 0, 1, 2
    color = {n: WHITE for n in graph}
    stack: list[str] = []

    def dfs(n: str) -> list[str] | None:
        color[n] = GRAY
        stack.append(n)
        for m in graph.get(n, []):
            if color.get(m) == GRAY:
                return stack[stack.index(m):] + [m]
            if color.get(m) == WHITE:
                r = dfs(m)
                if r:
                    return r
        stack.pop()
        color[n] = BLACK
        return None

    for n in graph:
        if color[n] == WHITE:
            r = dfs(n)
            if r:
                return r
    return None


def topo_levels(wf: dict) -> list[list[str]]:
    """동시에 실행할 수 있는 단계끼리 묶은 순서 목록."""
    steps = {s["id"]: s for s in wf["steps"]}
    done: set[str] = set()
    levels: list[list[str]] = []
    while len(done) < len(steps):
        ready = [sid for sid, s in steps.items() if sid not in done
                 and all(d in done for d in s.get("depends_on", []))]
        if not ready:
            break
        levels.append(ready)
        done.update(ready)
    return levels


def render(value, ctx: dict):
    """문자열 안의 {변수}를 바꾼다. 목록/사전은 안쪽까지 바꾼다.

    문자열 전체가 '{변수}' 하나이고 그 값이 문자열(또는 숫자)이 아니면
    (예: 앞 단계의 표 데이터) 원래 값 그대로 넘긴다.
    """
    if isinstance(value, dict):
        return {k: render(v, ctx) for k, v in value.items()}
    if isinstance(value, list):
        return [render(v, ctx) for v in value]
    if not isinstance(value, str):
        return value
    m = _TEMPLATE.fullmatch(value.strip())
    if m:
        found, v = _lookup(m.group(1), ctx)
        if found:
            return v
        return value
    def repl(mo: re.Match) -> str:
        found, v = _lookup(mo.group(1), ctx)
        if not found:
            return mo.group(0)
        if isinstance(v, (dict, list)):
            return json.dumps(v, ensure_ascii=False)
        return "" if v is None else str(v)
    return _TEMPLATE.sub(repl, value)


def _lookup(key: str, ctx: dict) -> tuple[bool, object]:
    cur: object = ctx
    for part in key.strip().split("."):
        if isinstance(cur, dict) and part in cur:
            cur = cur[part]
        elif isinstance(cur, list) and part.isdigit() and int(part) < len(cur):
            cur = cur[int(part)]
        else:
            return False, None
    return True, cur
