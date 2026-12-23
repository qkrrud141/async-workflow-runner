"""단계 종류별 처리. 모두 동기 함수이며 실행기가 별도 작업 스레드에서 돌린다.

각 함수는 (params, ctx) 를 받아 결과 사전을 돌려준다.
결과 사전은 상태에 저장되고, 뒤 단계에서 {steps.<id>.<키>} 로 쓸 수 있다.
params.skip_if_missing 이 참이면, 대상 파일이 없을 때 실패 대신 '건너뜀'으로 처리한다.
"""
from __future__ import annotations

import asyncio
import csv
import json
import os
import shutil
import subprocess
import sys
import time
import urllib.request
from pathlib import Path


class StepError(Exception):
    """단계 처리 실패."""


class StepSkipped(Exception):
    """단계를 건너뜀 (실패 아님)."""


class ApprovalRejected(StepError):
    """승인 단계에서 거절됨."""


def _path(ctx: dict, p) -> Path:
    if p is None or p == "":
        raise StepError("경로가 지정되지 않았습니다.")
    path = Path(str(p))
    if not path.is_absolute():
        path = Path(ctx["base_dir"]) / path
    return path


def _missing(params: dict, path: Path, what: str = "파일"):
    if params.get("skip_if_missing"):
        raise StepSkipped(f"{what}이(가) 없어 건너뜀: {path.name}")
    raise StepError(f"{what}을(를) 찾을 수 없습니다: {path}")


def _encoding(params: dict, default: str = "utf-8-sig") -> str:
    return params.get("encoding", default)


def _ensure_parent(path: Path):
    path.parent.mkdir(parents=True, exist_ok=True)


def read_csv_rows(path: Path, encoding: str = "utf-8-sig") -> tuple[list[str], list[dict]]:
    with open(path, "r", encoding=encoding, newline="") as f:
        reader = csv.DictReader(f)
        rows = [dict(r) for r in reader]
        cols = list(reader.fieldnames or [])
    return cols, rows


def write_csv_rows(path: Path, rows: list[dict], columns: list[str] | None = None):
    _ensure_parent(path)
    if columns is None:
        columns = []
        for r in rows:
            for k in r:
                if k not in columns:
                    columns.append(k)
    # utf-8-sig: 엑셀에서 한글이 깨지지 않도록
    with open(path, "w", encoding="utf-8-sig", newline="") as f:
        w = csv.DictWriter(f, fieldnames=columns, extrasaction="ignore")
        w.writeheader()
        for r in rows:
            w.writerow(r)


def _to_number(v):
    if isinstance(v, bool):
        return v
    if isinstance(v, (int, float)):
        return v
    if v is None:
        return None
    s = str(v).strip().replace(",", "")
    try:
        f = float(s)
    except ValueError:
        return v
    return int(f) if f.is_integer() and "." not in s else f


def _num_out(x: float):
    if isinstance(x, float) and x.is_integer():
        return int(x)
    return round(x, 6) if isinstance(x, float) else x


# ---------------------------------------------------------------- 파일 읽기/쓰기

def step_read_file(params, ctx):
    path = _path(ctx, params.get("path"))
    if not path.is_file():
        _missing(params, path)
    text = path.read_text(encoding=_encoding(params))
    return {"path": str(path), "content": text, "lines": text.count("\n") + (1 if text and not text.endswith("\n") else 0)}


def step_write_file(params, ctx):
    path = _path(ctx, params.get("path"))
    content = params.get("content", "")
    if not isinstance(content, str):
        content = json.dumps(content, ensure_ascii=False, indent=2)
    _ensure_parent(path)
    mode = "a" if params.get("append") else "w"
    with open(path, mode, encoding=params.get("encoding", "utf-8")) as f:
        f.write(content)
    return {"path": str(path), "bytes": path.stat().st_size}


def step_read_json(params, ctx):
    path = _path(ctx, params.get("path"))
    if not path.is_file():
        _missing(params, path)
    with open(path, "r", encoding=_encoding(params)) as f:
        data = json.load(f)
    out = {"path": str(path), "data": data}
    if isinstance(data, dict):
        out.update({k: v for k, v in data.items() if k not in out})
    return out


def step_write_json(params, ctx):
    path = _path(ctx, params.get("path"))
    _ensure_parent(path)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(params.get("data"), f, ensure_ascii=False, indent=int(params.get("indent", 2)))
    return {"path": str(path)}


def step_read_csv(params, ctx):
    path = _path(ctx, params.get("path"))
    if not path.is_file():
        _missing(params, path)
    cols, rows = read_csv_rows(path, _encoding(params))
    return {"path": str(path), "columns": cols, "rows": rows, "count": len(rows)}


def step_write_csv(params, ctx):
    path = _path(ctx, params.get("path"))
    rows = params.get("rows", [])
    if isinstance(rows, dict):
        rows = rows.get("rows", [])
    if not isinstance(rows, list):
        raise StepError("'rows'는 행 목록이어야 합니다.")
    write_csv_rows(path, rows, params.get("columns"))
    return {"path": str(path), "count": len(rows)}


# ---------------------------------------------------------------- CSV 가공

def _source_rows(params, ctx) -> list[dict]:
    src = params.get("rows", params.get("source"))
    if isinstance(src, dict):
        src = src.get("rows")
    if isinstance(src, list):
        return [dict(r) for r in src]
    if isinstance(src, str) and src:
        path = _path(ctx, src)
        if not path.is_file():
            _missing(params, path)
        return read_csv_rows(path, _encoding(params))[1]
    step_id = params.get("from")
    if step_id:
        res = ctx.get("steps", {}).get(step_id)
        if isinstance(res, dict) and isinstance(res.get("rows"), list):
            return [dict(r) for r in res["rows"]]
        raise StepError(f"'{step_id}' 단계 결과에서 표 데이터를 찾을 수 없습니다.")
    raise StepError("가공할 데이터가 없습니다. 'rows', 'source' 또는 'from'을 지정하세요.")


def _match(row: dict, cond: dict) -> bool:
    col = cond.get("column")
    op = str(cond.get("op", "==")).lower()
    want = cond.get("value")
    have = row.get(col)
    if op in ("==", "eq", "="):
        return str(have) == str(want)
    if op in ("!=", "ne", "<>"):
        return str(have) != str(want)
    if op == "contains":
        return str(want) in str(have)
    if op == "in":
        vals = want if isinstance(want, list) else [v.strip() for v in str(want).split(",")]
        return str(have) in [str(v) for v in vals]
    if op == "not_empty":
        return have is not None and str(have).strip() != ""
    if op == "empty":
        return have is None or str(have).strip() == ""
    a, b = _to_number(have), _to_number(want)
    if not isinstance(a, (int, float)) or not isinstance(b, (int, float)) or isinstance(a, bool):
        a, b = str(have), str(want)
    if op in (">", "gt"):
        return a > b
    if op in (">=", "gte"):
        return a >= b
    if op in ("<", "lt"):
        return a < b
    if op in ("<=", "lte"):
        return a <= b
    raise StepError(f"알 수 없는 비교 방법 '{op}'")


def _filters(params) -> list[dict]:
    f = params.get("filter", params.get("where"))
    if f is None:
        return []
    return f if isinstance(f, list) else [f]


def filter_rows(rows: list[dict], conds: list[dict]) -> list[dict]:
    return [r for r in rows if all(_match(r, c) for c in conds)]


def compute_column(rows: list[dict], spec: dict) -> list[dict]:
    """새 열 만들기. 예: {"name": "금액", "multiply": ["수량", "단가"]}"""
    name = spec.get("name")
    if not name:
        raise StepError("compute에 'name'(새 열 이름)이 필요합니다.")
    out = []
    for r in rows:
        r = dict(r)
        if "multiply" in spec:
            v = 1.0
            for c in spec["multiply"]:
                n = _to_number(r.get(c))
                if not isinstance(n, (int, float)):
                    raise StepError(f"'{c}' 열의 값 '{r.get(c)}'은(는) 숫자가 아닙니다.")
                v *= n
            r[name] = _num_out(v)
        elif "add" in spec:
            v = 0.0
            for c in spec["add"]:
                n = _to_number(r.get(c))
                if not isinstance(n, (int, float)):
                    raise StepError(f"'{c}' 열의 값 '{r.get(c)}'은(는) 숫자가 아닙니다.")
                v += n
            r[name] = _num_out(v)
        elif "value" in spec:
            r[name] = spec["value"]
        else:
            raise StepError("compute에는 multiply, add, value 중 하나가 필요합니다.")
        out.append(r)
    return out


def step_validate_csv(params, ctx):
    rows = _source_rows(params, ctx)
    problems: list[str] = []
    min_rows = params.get("min_rows")
    if min_rows is not None and len(rows) < int(min_rows):
        problems.append(f"행이 {len(rows)}개뿐입니다 (최소 {min_rows}개 필요)")
    cols = list(rows[0].keys()) if rows else []
    for c in params.get("required_columns", []):
        if rows and c not in cols:
            problems.append(f"필수 열 '{c}'이(가) 없습니다")
    for c in params.get("not_empty", []):
        bad = [i + 2 for i, r in enumerate(rows) if r.get(c) is None or str(r.get(c)).strip() == ""]
        if bad:
            problems.append(f"'{c}' 열이 빈 행: {', '.join(map(str, bad))}번째 줄")
    for c in params.get("numeric", []):
        bad = [i + 2 for i, r in enumerate(rows)
               if not isinstance(_to_number(r.get(c)), (int, float)) or isinstance(_to_number(r.get(c)), bool)]
        if bad:
            problems.append(f"'{c}' 열이 숫자가 아닌 행: {', '.join(map(str, bad))}번째 줄")
    for c in params.get("positive", []):
        bad = []
        for i, r in enumerate(rows):
            n = _to_number(r.get(c))
            if not isinstance(n, (int, float)) or isinstance(n, bool) or n <= 0:
                bad.append(i + 2)
        if bad:
            problems.append(f"'{c}' 열이 0보다 크지 않은 행: {', '.join(map(str, bad))}번째 줄")
    for cond in _filters({"filter": params.get("rules")}):
        bad = [i + 2 for i, r in enumerate(rows) if not _match(r, cond)]
        if bad:
            problems.append(f"조건({cond.get('column')} {cond.get('op', '==')} {cond.get('value')})을 어긴 행: {', '.join(map(str, bad))}번째 줄")
    if problems:
        msg = "검증 실패 - " + " / ".join(problems)
        if params.get("skip_on_invalid"):
            raise StepSkipped(msg)
        raise StepError(msg)
    return {"valid": True, "count": len(rows), "rows": rows, "columns": cols}


def step_csv_filter(params, ctx):
    rows = _source_rows(params, ctx)
    out = filter_rows(rows, _filters(params))
    res = {"rows": out, "count": len(out), "removed": len(rows) - len(out)}
    if params.get("output"):
        p = _path(ctx, params["output"])
        write_csv_rows(p, out)
        res["path"] = str(p)
    return res


def step_csv_compute(params, ctx):
    rows = _source_rows(params, ctx)
    specs = params.get("compute")
    specs = specs if isinstance(specs, list) else [specs or {k: v for k, v in params.items() if k in ("name", "multiply", "add", "value")}]
    for spec in specs:
        rows = compute_column(rows, spec)
    res = {"rows": rows, "count": len(rows)}
    if params.get("output"):
        p = _path(ctx, params["output"])
        write_csv_rows(p, rows)
        res["path"] = str(p)
    return res


def step_csv_sum(params, ctx):
    rows = filter_rows(_source_rows(params, ctx), _filters(params))
    cols = params.get("columns") or ([params["column"]] if params.get("column") else None)
    if not cols:
        raise StepError("합계를 낼 열('column' 또는 'columns')이 필요합니다.")
    sums = {}
    for c in cols:
        total = 0.0
        for r in rows:
            n = _to_number(r.get(c))
            if isinstance(n, (int, float)) and not isinstance(n, bool):
                total += n
            elif r.get(c) not in (None, ""):
                raise StepError(f"'{c}' 열의 값 '{r.get(c)}'은(는) 숫자가 아닙니다.")
        sums[c] = _num_out(total)
    res = {"sums": sums, "count": len(rows)}
    if len(cols) == 1:
        res["total"] = sums[cols[0]]
    return res


def step_csv_group(params, ctx):
    rows = filter_rows(_source_rows(params, ctx), _filters(params))
    by = params.get("by")
    if not by:
        raise StepError("묶을 기준 열('by')이 필요합니다.")
    by_cols = by if isinstance(by, list) else [by]
    sum_cols = params.get("sum") or []
    if isinstance(sum_cols, str):
        sum_cols = [sum_cols]
    avg_cols = params.get("avg") or []
    if isinstance(avg_cols, str):
        avg_cols = [avg_cols]
    groups: dict[tuple, dict] = {}
    for r in rows:
        key = tuple(str(r.get(c, "")) for c in by_cols)
        g = groups.setdefault(key, {**{c: k for c, k in zip(by_cols, key)}, "건수": 0,
                                    **{f"{c}_합계": 0.0 for c in sum_cols},
                                    **{f"_{c}_합": 0.0 for c in avg_cols}})
        g["건수"] += 1
        for c in sum_cols:
            n = _to_number(r.get(c))
            if isinstance(n, (int, float)) and not isinstance(n, bool):
                g[f"{c}_합계"] += n
        for c in avg_cols:
            n = _to_number(r.get(c))
            if isinstance(n, (int, float)) and not isinstance(n, bool):
                g[f"_{c}_합"] += n
    out = []
    for g in groups.values():
        for c in avg_cols:
            g[f"{c}_평균"] = _num_out(g.pop(f"_{c}_합") / g["건수"]) if g["건수"] else 0
        for c in sum_cols:
            g[f"{c}_합계"] = _num_out(g[f"{c}_합계"])
        out.append(g)
    sort_by = params.get("sort_by")
    if sort_by:
        out.sort(key=lambda g: (_to_number(g.get(sort_by)) if isinstance(_to_number(g.get(sort_by)), (int, float)) else str(g.get(sort_by))),
                 reverse=bool(params.get("descending")))
    res = {"rows": out, "count": len(out), "groups": len(out)}
    if params.get("output"):
        p = _path(ctx, params["output"])
        write_csv_rows(p, out)
        res["path"] = str(p)
    return res


def _md_table(rows: list[dict]) -> str:
    if not rows:
        return "(데이터 없음)\n"
    cols: list[str] = []
    for r in rows:
        for k in r:
            if k not in cols:
                cols.append(k)
    lines = ["| " + " | ".join(cols) + " |", "|" + "|".join(["---"] * len(cols)) + "|"]
    for r in rows:
        lines.append("| " + " | ".join("" if r.get(c) is None else str(r.get(c)) for c in cols) + " |")
    return "\n".join(lines) + "\n"


def step_report(params, ctx):
    """여러 단계 결과를 모아 글 보고서(txt/md)를 만든다."""
    path = _path(ctx, params.get("path"))
    parts = []
    title = params.get("title")
    if title:
        parts.append(f"# {title}\n")
    if params.get("generated_at", True):
        parts.append(f"작성 시각: {time.strftime('%Y-%m-%d %H:%M:%S')}\n")
    for sec in params.get("sections", []):
        parts.append("")
        if sec.get("title"):
            parts.append(f"## {sec['title']}\n")
        if "text" in sec:
            parts.append(str(sec["text"]) + "\n")
        if "table" in sec:
            t = sec["table"]
            if isinstance(t, dict):
                t = t.get("rows", [])
            parts.append(_md_table(t if isinstance(t, list) else []))
        if "value" in sec:
            v = sec["value"]
            parts.append((json.dumps(v, ensure_ascii=False, indent=2) if isinstance(v, (dict, list)) else str(v)) + "\n")
    _ensure_parent(path)
    path.write_text("\n".join(parts), encoding="utf-8")
    return {"path": str(path)}


# ---------------------------------------------------------------- 파일/폴더 옮기기

def _unique_dest(dest: Path) -> Path:
    if not dest.exists():
        return dest
    stem, suffix = dest.stem, dest.suffix
    i = 1
    while True:
        cand = dest.with_name(f"{stem}_{i}{suffix}")
        if not cand.exists():
            return cand
        i += 1


def _transfer(params, ctx, move: bool):
    src = _path(ctx, params.get("source"))
    if not src.exists():
        _missing(params, src, "원본")
    dst = _path(ctx, params.get("dest"))
    dest_is_dir = dst.is_dir() or str(params.get("dest", "")).endswith(("/", "\\")) or src.is_dir()
    if src.is_dir():
        pattern = params.get("pattern", "*")
        dst.mkdir(parents=True, exist_ok=True)
        moved = []
        for f in sorted(src.glob(pattern)):
            if not f.is_file():
                continue
            target = _unique_dest(dst / f.name) if params.get("no_overwrite", True) else dst / f.name
            (shutil.move if move else shutil.copy2)(str(f), str(target))
            moved.append(str(target))
        return {"dest": str(dst), "files": moved, "count": len(moved)}
    if dest_is_dir:
        dst.mkdir(parents=True, exist_ok=True)
        dst = dst / src.name
    else:
        _ensure_parent(dst)
    if params.get("no_overwrite", True):
        dst = _unique_dest(dst)
    (shutil.move if move else shutil.copy2)(str(src), str(dst))
    return {"source": str(src), "path": str(dst), "dest": str(dst)}


def step_copy_file(params, ctx):
    return _transfer(params, ctx, move=False)


def step_move_file(params, ctx):
    return _transfer(params, ctx, move=True)


def step_make_dir(params, ctx):
    p = _path(ctx, params.get("path"))
    p.mkdir(parents=True, exist_ok=True)
    return {"path": str(p)}


def step_list_files(params, ctx):
    p = _path(ctx, params.get("path"))
    if not p.is_dir():
        _missing(params, p, "폴더")
    files = sorted(str(f) for f in p.glob(params.get("pattern", "*")) if f.is_file())
    return {"files": files, "count": len(files)}


# ---------------------------------------------------------------- 기타

def step_shell(params, ctx):
    cmd = params.get("command")
    if not cmd:
        raise StepError("'command'가 없습니다.")
    cwd = _path(ctx, params["cwd"]) if params.get("cwd") else Path(ctx["base_dir"])
    is_list = isinstance(cmd, list)
    timeout = ctx.get("_timeout")
    try:
        proc = subprocess.run(
            cmd if is_list else str(cmd),
            shell=not is_list,
            cwd=str(cwd),
            capture_output=True,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired as e:
        raise StepError(f"명령이 제한 시간({timeout}초)을 넘겨 중단되었습니다.") from e
    enc = "mbcs" if os.name == "nt" else "utf-8"
    stdout = proc.stdout.decode(enc, errors="replace").strip()
    stderr = proc.stderr.decode(enc, errors="replace").strip()
    res = {"returncode": proc.returncode, "stdout": stdout, "stderr": stderr}
    if proc.returncode != 0 and not params.get("ignore_error"):
        raise StepError(f"명령이 실패했습니다 (종료 코드 {proc.returncode}): {stderr or stdout}")
    return res


def step_wait(params, ctx):
    seconds = float(params.get("seconds", 1))
    time.sleep(max(0.0, seconds))
    return {"waited": seconds}


def step_approval(params, ctx):
    message = params.get("message", "이 단계를 승인하시겠습니까?")
    if params.get("auto") or ctx.get("auto_approve"):
        return {"approved": True, "by": "자동 승인"}
    if not sys.stdin or not sys.stdin.isatty() or ctx.get("no_prompt"):
        if params.get("default", "reject") == "approve":
            return {"approved": True, "by": "기본값(승인)"}
        raise ApprovalRejected("입력할 수 없는 환경이라 승인되지 않았습니다. --auto-approve 옵션을 쓰세요.")
    print(f"\n[승인 요청] {message}")
    try:
        ans = input("승인하려면 y, 거절하려면 n 을 입력하세요: ").strip().lower()
    except EOFError:
        ans = ""
    if ans in ("y", "yes", "예", "승인", "ㅇ"):
        return {"approved": True, "by": "사용자"}
    raise ApprovalRejected("사용자가 승인하지 않았습니다.")


def step_notify(params, ctx):
    message = str(params.get("message", ""))
    log = ctx.get("_log")
    if log:
        log(f"[알림] {message}")
    else:
        print(f"[알림] {message}")
    if params.get("file"):
        p = _path(ctx, params["file"])
        _ensure_parent(p)
        with open(p, "a", encoding="utf-8") as f:
            f.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')} {message}\n")
    return {"message": message}


def step_http_get(params, ctx):
    url = params.get("url")
    if not url:
        raise StepError("'url'이 없습니다.")
    timeout = ctx.get("_timeout") or float(params.get("timeout", 30))
    req = urllib.request.Request(str(url), headers={"User-Agent": "async-workflow-runner/0.1"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            body = resp.read()
            status = resp.status
            charset = resp.headers.get_content_charset() or "utf-8"
    except Exception as e:  # noqa: BLE001
        raise StepError(f"요청 실패: {e}") from e
    text = body.decode(charset, errors="replace")
    res = {"status": status, "content": text, "bytes": len(body)}
    if params.get("save_to"):
        p = _path(ctx, params["save_to"])
        _ensure_parent(p)
        p.write_bytes(body)
        res["path"] = str(p)
    return res


def step_fail(params, ctx):
    """시험용: 일부러 실패하거나, 지정 횟수만큼 실패한 뒤 성공 파일을 남긴다."""
    marker = params.get("succeed_after_marker")
    if marker:
        p = _path(ctx, marker)
        n = int(p.read_text()) if p.exists() else 0
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(str(n + 1))
        if n + 1 < int(params.get("succeed_on", 2)):
            raise StepError(f"일부러 실패 ({n + 1}번째)")
        return {"attempts_needed": n + 1}
    raise StepError(params.get("message", "일부러 실패"))


STEP_TYPES = {
    "read_file": step_read_file,
    "write_file": step_write_file,
    "read_json": step_read_json,
    "write_json": step_write_json,
    "read_csv": step_read_csv,
    "write_csv": step_write_csv,
    "validate_csv": step_validate_csv,
    "csv_filter": step_csv_filter,
    "csv_compute": step_csv_compute,
    "csv_sum": step_csv_sum,
    "csv_group": step_csv_group,
    "report": step_report,
    "copy_file": step_copy_file,
    "move_file": step_move_file,
    "make_dir": step_make_dir,
    "list_files": step_list_files,
    "shell": step_shell,
    "wait": step_wait,
    "approval": step_approval,
    "notify": step_notify,
    "http_get": step_http_get,
    "fail": step_fail,
}

# 미리보기(--dry-run) 때 실행하지 않고 건너뛰는, 무언가를 바꾸는 단계 종류
SIDE_EFFECT_TYPES = {"write_file", "write_json", "write_csv", "report", "copy_file", "move_file",
                     "make_dir", "shell", "approval"}
