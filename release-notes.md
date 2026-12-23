데이터베이스나 서버 없이 업무 흐름을 비동기로 처리하는 실행기입니다.

내려받기
- workflow-runner.exe : 윈도우용 실행파일
- workflow-runner-windows.zip : 윈도우 실행파일 + 사용 설명서(README.md) + 예시 업무 흐름 + 예시 데이터
- workflow-runner-linux : 리눅스용 실행파일

사용법 (명령 프롬프트에서)
    workflow-runner.exe validate examples\order_workflow.json
    workflow-runner.exe run examples\order_workflow.json --auto-approve
    workflow-runner.exe watch inbox examples\watch_workflow.json --pattern *.csv --auto-approve

자세한 설명은 README.md 를 보세요.
