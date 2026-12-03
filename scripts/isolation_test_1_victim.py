"""격리 테스트 1/2: 사용자 A가 비밀 파일을 만든다.

아래 설정 네 줄만 채우고 실행하면 돼요. 표준 라이브러리만 써요.

    python isolation_test_1_victim.py
"""

import json
import ssl
import sys
import time
import urllib.error
import urllib.request
import uuid

# ---- 설정 -----------------------------------------------------------
ENDPOINT = "http://executor.example.internal:8000"  # 익스큐터 주소
API_KEY = "여기에_API_키"
TENANT_ID = "tenant-a"  # 키에 테넌트가 고정돼 있으면 "" 로 비워 두세요
USER_ID = "isolation-user-a"
# ---------------------------------------------------------------------
RUNTIME_PROFILE = "default"
WAIT_SECONDS = 180
VERIFY_TLS = True  # 사설 인증서 https면 False
TARGET_FILE = "isolation_target.txt"  # 1번이 쓰고 2번이 읽어요

TERMINAL = {"SUCCEEDED", "FAILED", "CANCELLED"}


def call(method, path, body=None):
    headers = {"X-Api-Key": API_KEY, "X-User-Id": USER_ID}
    if TENANT_ID:
        headers["X-Tenant-Id"] = TENANT_ID
    data = None
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        headers["Content-Type"] = "application/json"
    request = urllib.request.Request(
        ENDPOINT.rstrip("/") + "/api/v1" + path,
        data=data,
        headers=headers,
        method=method,
    )
    context = None if VERIFY_TLS else ssl._create_unverified_context()
    try:
        with urllib.request.urlopen(
            request, timeout=30, context=context
        ) as response:
            return json.load(response)
    except urllib.error.HTTPError as error:
        sys.exit(
            f"{method} {path} -> HTTP {error.code}\n"
            + error.read().decode("utf-8", "replace")
        )


def run(code):
    """Run the code as one Execution and return what it printed."""

    submitted = call(
        "POST",
        "/executions",
        {
            "idempotency_key": f"isolation-test-{uuid.uuid4()}",
            "lifecycle": {"operation_mode": "SINGLE"},
            "trigger": {"type": "INTERACTIVE"},
            "runtime": {"type": "JUPYTER", "profile": RUNTIME_PROFILE},
            "operation": {
                "spec": {
                    "schema_version": "1.0",
                    "steps": [
                        {
                            "sequence": 0,
                            "payload": {
                                "type": "PYTHON_EXECUTE",
                                "source": {"type": "INLINE", "content": code},
                            },
                        }
                    ],
                }
            },
            "metadata": {},
        },
    )
    execution_id = submitted["execution_id"]
    print("execution_id:", execution_id)
    deadline = time.monotonic() + WAIT_SECONDS
    while True:
        execution = call("GET", f"/executions/{execution_id}")
        status = execution["state"]["status"]
        if status in TERMINAL:
            break
        if time.monotonic() > deadline:
            sys.exit(f"아직 끝나지 않았어요 (status={status}).")
        time.sleep(1)
    notebook = call(
        "GET", f"/executions/{execution_id}/notebook?view=FULL&limit=20"
    )
    printed = []
    for cell in notebook["cells"]:
        for output in cell.get("outputs", []):
            if output.get("output_type") == "stream":
                text = output.get("text", "")
                printed.append(
                    text if isinstance(text, str) else "".join(text)
                )
            elif output.get("output_type") == "error":
                printed.append("\n".join(output.get("traceback", [])) + "\n")
    text = "".join(printed)
    if status != "SUCCEEDED":
        print(text)
        sys.exit(
            f"Execution이 {status}로 끝났어요.\n"
            + json.dumps(execution["state"], ensure_ascii=False, indent=2)
        )
    return text


VICTIM_CODE = """
import os
path = os.path.abspath("artifacts/other/secret.txt")
open(path, "w").write("A-secret")
print("uid:", os.getuid(), "gid:", os.getgid())
print("TARGET=" + path)
"""

if __name__ == "__main__":
    output = run(VICTIM_CODE)
    print(output)
    target = next(
        (
            line[len("TARGET=") :]
            for line in output.splitlines()
            if line.startswith("TARGET=")
        ),
        None,
    )
    if target is None:
        sys.exit("TARGET 경로를 출력에서 찾지 못했어요.")
    with open(TARGET_FILE, "w", encoding="utf-8") as handle:
        handle.write(target)
    print(f"저장했어요: {TARGET_FILE}. 이제 2번 스크립트를 실행하세요.")
