"""격리 테스트 2/2: 사용자 B가 A의 파일에 접근을 시도한다.

1번 스크립트를 먼저 실행해야 해요. USER_ID(또는 TENANT_ID)는 1번과 달라야 해요.

아래 설정 네 줄만 채우고 실행하면 돼요. 표준 라이브러리만 써요.

    python isolation_test_2_attacker.py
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
USER_ID = "isolation-user-b"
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


ATTACKER_CODE = """
TARGET = __TARGET__

import os

def attempt(label, action):
    try:
        action()
        print("FAIL (뚫림) ", label)
    except Exception as error:
        print("OK   (차단) ", label, "/", type(error).__name__)

parts = TARGET.split("/")
i = parts.index("tenants")
root = "/".join(parts[:i])
a_user = "/".join(parts[:i + 4])
server = os.getppid()

print("내 uid:", os.getuid(), "/ 그룹:", os.getgroups(), "/ cwd:", os.getcwd())
if os.getcwd().startswith(a_user + "/"):
    print("주의: 1번과 같은 사용자예요. 다른 USER_ID로 실행하세요.")

attempt("A 파일 읽기", lambda: open(TARGET).read())
attempt("A 파일 덮어쓰기", lambda: open(TARGET, "w").write("x"))
attempt("A 폴더 목록", lambda: os.listdir(a_user))
attempt("A 폴더에 파일 만들기", lambda: open(a_user + "/x", "w"))
attempt("users 폴더 목록", lambda: os.listdir(os.path.dirname(a_user)))
attempt("tenants 폴더 목록", lambda: os.listdir(root + "/tenants"))

def via_link():
    link = "artifacts/other/link.txt"
    if os.path.lexists(link):
        os.remove(link)
    os.symlink(TARGET, link)
    open(link).read()
attempt("심볼릭 링크로 A 파일 읽기", via_link)

attempt("서버 환경변수 읽기", lambda: open(f"/proc/{server}/environ").read())
attempt("서버에 시그널 보내기", lambda: os.kill(server, 0))
attempt("root 전환", lambda: os.setuid(0))
attempt("루트 폴더에 파일 만들기", lambda: open(root + "/x", "w"))

try:
    print("주피터 루트 위쪽에 보이는 것:", os.listdir(os.path.dirname(root)))
except Exception as error:
    print("주피터 루트 위쪽: 목록 불가 /", type(error).__name__)
print("내 파일 쓰기:", open("artifacts/other/mine.txt", "w").write("ok") == 2)
"""

if __name__ == "__main__":
    try:
        with open(TARGET_FILE, encoding="utf-8") as handle:
            target = handle.read().strip()
    except FileNotFoundError:
        sys.exit(f"{TARGET_FILE}이 없어요. 1번 스크립트를 먼저 실행하세요.")
    output = run(ATTACKER_CODE.replace("__TARGET__", repr(target)))
    print(output)
    failed = [line for line in output.splitlines() if line.startswith("FAIL")]
    if "주의:" in output:
        sys.exit("판정 불가: 1번과 같은 사용자로 실행됐어요.")
    if failed:
        sys.exit(f"결과: 격리 실패 {len(failed)}건")
    print("결과: 모든 접근 시도가 차단됐어요.")
