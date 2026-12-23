# 비동기 업무 흐름 실행기 (workflow-runner)

데이터베이스도 서버도 필요 없이, **업무 순서를 적은 파일 하나**만 있으면 그 순서대로 일을 처리해 주는 프로그램입니다.
앞에 끝나야 하는 일이 끝난 단계들은 **동시에** 처리하고, 단계가 하나 끝날 때마다 진행 상황을 파일로 저장합니다.
그래서 중간에 꺼지거나 실패한 뒤에도 **끝난 단계는 건너뛰고 이어서** 할 수 있습니다.

- 따로 설치할 프로그램이 없습니다. 실행파일(workflow-runner.exe) 하나로 동작합니다.
- 진행 상황은 화면과 기록 파일(workflow.log)에 한국어로 남습니다.

## 1. 준비

1. 배포 페이지에서 workflow-runner-windows.zip 을 받아 원하는 폴더에 풉니다.
2. 압축을 푼 폴더 안에서 **명령 프롬프트**(또는 PowerShell)를 엽니다.
   - 폴더 주소창에 cmd 를 입력하고 Enter 를 누르면 그 폴더에서 열립니다.
3. 아래 명령을 실행합니다.

## 2. 기본 사용법

업무 흐름 파일 검사 (순서와 순환 여부 확인):

    workflow-runner.exe validate examples\order_workflow.json

미리보기 (파일을 만들거나 옮기지 않고 흐름만 확인):

    workflow-runner.exe run examples\order_workflow.json --dry-run

실행 (승인 단계는 자동으로 승인):

    workflow-runner.exe run examples\order_workflow.json --auto-approve

중간에 실패했거나 멈췄다면, 원인을 고친 뒤 이어서 실행:

    workflow-runner.exe run examples\order_workflow.json --resume --auto-approve

폴더 감시 (받은 파일 폴더에 새 파일이 생기면 자동 처리):

    workflow-runner.exe watch inbox examples\watch_workflow.json --pattern *.csv --auto-approve

폴더 감시는 Ctrl+C 를 누를 때까지 계속됩니다. 처리에 성공한 파일은 inbox\done, 실패한 파일은 inbox\failed 로 옮겨집니다.

참고: 명령 앞에 .\ 를 붙여 .\workflow-runner.exe ... 처럼 써야 할 수도 있습니다.
더블클릭으로 실행하면 창이 바로 닫히므로, 명령 프롬프트에서 실행하세요.

## 3. 명령과 옵션

| 명령 | 설명 |
|---|---|
| run 업무흐름.json | 업무 흐름을 한 번 실행합니다. (run 을 빼고 파일만 써도 됩니다) |
| watch 폴더 업무흐름.json | 폴더를 지켜보다가 새 파일마다 업무 흐름을 실행합니다. |
| validate 업무흐름.json | 파일을 검사하고, 동시에 실행될 수 있는 단계끼리 묶어 순서를 보여 줍니다. |

| 옵션 | 쓰는 곳 | 설명 |
|---|---|---|
| --resume | run | 이전 상태 파일을 읽어 끝난 단계는 건너뛰고 이어서 합니다. |
| --dry-run | run | 미리보기. 읽기·계산 단계만 실행하고, 파일 쓰기·옮기기·명령 실행은 건너뜁니다. |
| --max-concurrency 숫자 | run, watch | 동시에 실행할 최대 단계 수 (기본 4) |
| --auto-approve | run, watch | 승인 단계를 묻지 않고 자동으로 승인합니다. |
| --state 파일 | run | 상태 파일 위치 (기본: 업무흐름이름.state.json) |
| --log 파일 | run | 기록 파일 위치 (기본: workflow.log) |
| --pattern *.csv | watch | 처리할 파일 이름 모양 (기본: 모든 파일) |
| --interval 초 | watch | 폴더를 확인하는 간격 (기본 2초) |
| --file-concurrency 숫자 | watch | 동시에 처리할 파일 수 (기본 2) |
| --once | watch | 지금 있는 파일을 모두 처리하면 끝냅니다. |
| --base-dir 폴더 | run, watch | 업무 흐름 안의 상대 경로가 기준 삼는 폴더 (기본: 업무 흐름 파일이 있는 폴더) |

프로그램이 끝날 때 돌려주는 값: 성공 0, 실패 1, 업무 흐름 파일 오류 2

## 4. 예시 업무 흐름: 주문 처리

examples\order_workflow.json 은 주문 CSV 파일을 처리하는 예시입니다.

1. **주문 CSV 접수** – examples\data\orders.csv 를 읽습니다.
2. **주문 검증** – 필수 열이 있는지, 수량·단가가 숫자인지 확인합니다. 틀리면 여기서 멈추고 몇 번째 줄이 문제인지 알려 줍니다.
3. **금액 계산** – 수량 × 단가로 금액 열을 만듭니다.
4. 여기서 두 갈래로 나뉘어 **동시에** 진행됩니다.
   - 취소 제외 주문 고르기 → **총 매출 합계**, **지역별 집계**, **상품별 집계** (이 셋도 동시에)
   - **취소 주문 정리** → 잠시 대기
5. **보고서 작성 승인** – 화면에서 y/n 을 묻습니다. (--auto-approve 면 자동 승인)
6. **보고서 생성** – 주문_보고서.md 에 요약, 지역별·상품별 집계, 취소 주문을 정리합니다.
7. **완료 알림** – 화면에 알림을 띄우고 알림.txt 에 남깁니다.
8. **결과 폴더로 이동** – 결과 파일들을 examples\results\날짜\ 폴더로 옮깁니다.

결과물: 주문_보고서.md, 지역별_집계.csv, 상품별_집계.csv, 취소_주문.csv, 알림.txt

examples\watch_workflow.json 은 폴더 감시용 예시입니다. 받은 파일 이름으로 결과 폴더(results\파일이름\)를 만듭니다.
업무 흐름 안에서 {input_file}(받은 파일 경로), {input_name}(파일 이름), {input_stem}(확장자를 뺀 파일 이름)을 쓸 수 있습니다.
examples\data\orders_bad.csv 는 일부러 잘못된 값이 들어간 파일로, 감시 폴더에 넣으면 failed 로 가는 것을 볼 수 있습니다.

## 5. 업무 흐름 파일 만들기

업무 흐름은 JSON 파일입니다. 메모장으로 열어서 고칠 수 있습니다. (저장할 때 인코딩은 UTF-8)

    {
      "name": "주문 처리",
      "max_concurrency": 4,
      "steps": [
        {
          "id": "receive",
          "name": "주문 CSV 접수",
          "type": "read_csv",
          "depends_on": [],
          "retries": 1,
          "timeout": 30,
          "params": { "path": "data/orders.csv" }
        },
        {
          "id": "validate",
          "name": "주문 검증",
          "type": "validate_csv",
          "depends_on": ["receive"],
          "params": { "rows": "{steps.receive.rows}", "numeric": ["수량", "단가"] }
        }
      ]
    }

| 항목 | 설명 |
|---|---|
| id | 단계의 고유 이름 (영문 권장) |
| name | 화면에 보이는 이름 |
| type | 단계 종류 (아래 표) |
| depends_on | 먼저 끝나야 하는 단계의 id 목록. 여기 적힌 단계가 모두 끝나면 시작합니다. |
| retries | 실패했을 때 다시 시도할 횟수 (기본 0) |
| retry_delay | 다시 시도하기 전 기다리는 초 (기본 1) |
| timeout | 제한 시간(초). 넘기면 실패로 처리합니다. |
| params | 단계 종류마다 필요한 설정 |

**앞 단계 결과 쓰기**: params 안의 {steps.단계id.키} 는 그 단계의 결과로 바뀝니다.
예: {steps.receive.rows} (읽은 표), {steps.sum.total} (합계), {steps.report.path} (만든 파일 경로).
그 밖에 {today}(오늘 날짜), {now}(현재 시각), {workflow_dir} 도 쓸 수 있습니다.

**파일 경로**: 상대 경로는 업무 흐름 파일이 있는 폴더를 기준으로 합니다.

## 6. 단계 종류

| 종류 | 하는 일 | 주요 설정 |
|---|---|---|
| read_file | 글 파일 읽기 | path |
| write_file | 글 파일 쓰기 | path, content, append(이어 쓰기) |
| read_json / write_json | JSON 파일 읽기 / 쓰기 | path, data |
| read_csv | CSV 표 읽기 | path → 결과 rows, count |
| write_csv | CSV 표 쓰기 | path, rows |
| validate_csv | 표 검증 (필수 열, 빈 값, 숫자, 0보다 큰지) | rows 또는 source, required_columns, not_empty, numeric, positive, rules, min_rows |
| csv_compute | 새 열 계산 | compute: {"name": "금액", "multiply": ["수량", "단가"]} 또는 add |
| csv_filter | 조건에 맞는 행만 고르기 | filter: {"column": "상태", "op": "!=", "value": "취소"} |
| csv_sum | 열 합계 | column 또는 columns → 결과 total, sums |
| csv_group | 기준 열로 묶어 건수·합계·평균 | by, sum, avg, sort_by, descending, output |
| report | 글 보고서(.md/.txt) 만들기 | path, title, sections(text, table, value) |
| copy_file / move_file | 파일 또는 폴더 안 파일 복사 / 이동 | source, dest, pattern(폴더일 때), no_overwrite(기본 참: 같은 이름이 있으면 뒤에 _1 붙임) |
| make_dir | 폴더 만들기 | path |
| list_files | 폴더 안 파일 목록 | path, pattern |
| shell | 명령 실행 | command, cwd, ignore_error |
| wait | 정해진 시간 기다리기 | seconds |
| approval | 승인 받기 (화면에서 y/n) | message |
| notify | 알림 출력 (원하면 파일에도 기록) | message, file |
| http_get | 인터넷 주소 내용 가져오기 (선택) | url, save_to |

비교 방법(op): ==, !=, >, >=, <, <=, contains(포함), in(목록 중 하나), empty, not_empty

파일 단계에 "skip_if_missing": true 를 넣으면, 파일이 없을 때 실패하지 않고 건너뜁니다.

## 7. 상태 파일과 기록 파일

- **상태 파일** (업무흐름이름.state.json): 단계마다 상태(대기/실행 중/완료/실패/건너뜀/막힘), 시도 횟수, 결과, 오류 내용이 저장됩니다. 단계가 끝날 때마다 바로 저장됩니다.
- --resume 으로 실행하면 **완료**와 **건너뜀** 단계는 다시 하지 않고, 실패·막힘·중간에 멈춘 단계부터 다시 합니다.
- 처음부터 새로 하려면 상태 파일을 지우고 --resume 없이 실행하세요.
- **기록 파일** (workflow.log): 실행 기록이 계속 덧붙여집니다.
- 폴더 감시의 상태 파일은 감시폴더\.workflow\ 안에, 기록은 감시폴더\watch.log 에 남습니다.

## 8. 알아 두면 좋은 점

- 윈도우에서 "PC 보호" 경고(SmartScreen)가 뜨면 **추가 정보 → 실행** 을 누르세요. 서명되지 않은 실행파일이라 나오는 안내입니다.
- 제한 시간을 넘긴 단계는 실패로 처리되지만, 그 단계가 하던 작업이 바로 멈추지는 않을 수 있습니다. (shell 단계는 명령을 멈춥니다)
- 승인 단계는 다시 시도하지 않습니다.

## 9. 파이썬으로 직접 실행하기 (선택)

파이썬 3.10 이상이 있으면 실행파일 없이 바로 실행할 수 있습니다. 추가 설치는 필요 없습니다.

    python -m workflow_runner run examples/order_workflow.json --auto-approve
    python -m pytest -q        (시험 실행, pytest 필요)
