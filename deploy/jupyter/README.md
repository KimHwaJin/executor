# Executor용 Jupyter 이미지

## 아티팩트 파일명

분석 코드의 파일·폴더 이름은 공백, 한글, 괄호 등을 허용하며 임의로 바꾸지 않는다.
상위 이동 요소 `..`, 제어문자, 역슬래시, 루트 밖 경로(심볼릭 링크 포함)는
거절한다. 경로 구분자는 `/`이다. 실제 파일시스템의 길이 제한을 따른다.
탐색·메타데이터 조회·다운로드에 동일한 규칙을 적용하며, 파일 조회에는 디렉토리를
지정할 수 없다. 변경 적용에는 확장 재설치 또는 이미지 재빌드 후 서버 재시작이 필요하다.

## 실행 저널 확장

Executor는 코드를 `POST /executor/kernels/{kernel_id}/executions`로 한 번만 보내고,
`.../executions/{request_id}/stream` WebSocket으로 실행 저널을 따라 읽는다. 확장이 커널
출력을 요청별 JSONL 저널에 기록하므로 Executor Pod가 바뀌어도 새 Pod가 처음부터 다시
읽어 이어받는다. 커널 종료·재시작이나 Jupyter 서버 재시작은 확장이 `LOST`로 기록한다.

저널은 컨테이너 로컬 임시 경로에 둔다. Jupyter 서버가 재시작되면 실행 중이던 Step은
어차피 실패하므로 PVC에 둘 필요가 없다. 추가 볼륨/권한은 필요 없다.

이 확장 없이는 현재 Executor가 코드를 실행할 수 없다(시작 요청이 404). Executor를
배포하기 전에 `extension/` 전체를 새로 설치하거나 이미지를 재빌드하고 Jupyter 서버를
재시작해야 한다. 커널만 재시작해서는 확장 코드가 갱신되지 않는다. 기존 작업이 진행 중인
서버는 작업을 정리한 뒤 업데이트한다.

Dockerfile의 각 구문, 권한 설정, PVC 적용 시 주의사항은
[`DOCKERFILE_GUIDE.md`](DOCKERFILE_GUIDE.md)에 상세히 정리되어 있다.

**배포 전 Dockerfile 상단의 `JUPYTER_ROOT_DIR`과 아래 5번 배포 설정을 확인한다.
이미지에는 토큰 기본값이 없다. 서버마다 다른 `JUPYTER_TOKEN`을 주입하지 않으면 시작하지 않는다.**

**저장소에 포함된 최초 `uv.lock`은 공개 PyPI 기준이다. 폐쇄망에 반입한 뒤에는 이미지
빌드보다 먼저 아래 3번 절차로 실제 Nexus 기준 lock을 생성하고 Git에 커밋한다.**

이 문서에서 작업공간 루트는 `${JUPYTER_ROOT_DIR}`로 표시한다.
배포 환경에 따라 달라질 수 있는 경로이며, 이미지 기본값은 `/workspace/jupyter`다.

## 1. 파일 구성과 수정할 곳

| 파일 | 역할 | 수정이 필요한 경우 |
|---|---|---|
| `Dockerfile` | Python 3.12·uv 베이스, 두 Python 소스 컴파일, 환경 설치 스크립트 실행 | 베이스 이미지, 패키지 인덱스, apt 미러, OS 패키지, Python 버전, UID/GID 변경 |
| `python-sources/Python-*.tar.xz` | 사전 반입한 Python 공식 소스 압축파일 | 빌드 전 필수 준비. Git에는 포함하지 않음 |
| `environments/server/pyproject.toml`, `uv.lock` | Jupyter 서버 의존성과 확정 버전 | JupyterLab·Jupyter Server 버전 변경 후 lock 갱신 |
| `environments/default/pyproject.toml`, `uv.lock`, `kernel.env` | `default` 커널 의존성, 확정 버전, 인터프리터와 표시 이름 | 분석 라이브러리 변경 후 lock 갱신 |
| `environments/3102311/pyproject.toml`, `uv.lock`, `kernel.env` | `3102311` 커널 의존성, 확정 버전, 인터프리터와 표시 이름 | 승인된 Python 3.10 패키지 추가 후 lock 갱신 |
| `install-environments.sh` | `environments/` 아래 모든 환경을 lock으로 설치하고 커널로 등록 | 일반적으로 수정하지 않음. 커널 추가·삭제는 아래 "커널 환경 추가와 삭제" 참고 |
| `jupyter_server_config.py` | 루트·토큰 적용, 포트, 허용 커널(빌드 때 등록된 커널), 기본 커널 설정 | 포트나 기본 커널 변경. 루트·토큰은 파일 수정 없이 환경변수로 지정 |
| `start-jupyter.sh` | 필수 환경변수 확인 후 JupyterLab 실행 | 일반적으로 수정하지 않음 |
| `executor_resource_extension.json` | Executor 연동 확장 활성화 | 그대로 유지 |
| `extension/pyproject.toml`, `extension/src/` | 자원 조회, 작업공간 준비, 노트북 작성, 파일 다운로드 기능 | Executor 연동 코드이므로 일반 배포 시 수정하지 않음 |
| `.dockerignore` | 비밀 설정·캐시·작업 데이터를 빌드 컨텍스트에서 제외 | 일반적으로 수정하지 않음 |

**`server`, `default`, `3102311`은 서로 독립된 uv 프로젝트다.** 한 디렉토리를 uv
workspace로 묶지 않으며 각각 자신의 `pyproject.toml`과 `uv.lock`을 소유한다.
`default`와 `3102311`은 패키지 설치 경로도 공유하지 않는다. `3102311`에 향후 제공받을
목록을 적용할 때는 기존 `ipykernel`을 유지하고 같은 `dependencies` 배열에 추가한다.
`3102311`은 외부 계약에 사용되는 kernelspec ID이므로 유지하지만, 실제 Python patch
버전은 이번 요구사항에 따라 **3.10.11로 고정**한다. `default`는 **3.11.16**,
Jupyter 서버는 베이스 이미지의 **3.12.x**를 사용한다. 셸에서 `python --version`은
서버 환경의 3.12를 표시하며, 노트북 셀은 선택한 kernelspec의 Python으로 실행된다.

**3.10.11은 이후 보안 수정을 포함하지 않는 과거 버전이다. 운영 반입 승인을 확인한다.**

3.11.16은 2026-09-08 기준 확인한 최신 3.11 릴리스이며, 매 빌드마다 최신 버전으로
자동 변경하지 않는다.

`pyproject.toml`은 사람이 관리하는 직접 의존성과 Python 범위를 정의한다. `uv.lock`은 uv가
결정한 간접 의존성, 정확한 버전과 배포 파일 해시를 기록하며 반드시 Git에 함께 커밋한다.
`uv.lock`은 직접 수정하지 않는다.

`extension/pyproject.toml`은 커스텀 확장을 uv로 빌드·설치하기 위한 필수 파일이다.
별도의 패키징 명령은 필요하지 않으며 Dockerfile의 `uv pip install`이 처리한다.

### 커널 환경 추가와 삭제

`environments/` 아래에서 `server`를 뺀 모든 디렉토리가 커널 하나다. 디렉토리 이름이 그대로
kernelspec ID와 가상환경 경로(`/opt/venvs/<이름>`)가 된다. Dockerfile과
`jupyter_server_config.py`는 수정하지 않는다.

- **추가:** `environments/<커널ID>/`에 `ipykernel`을 포함한 `pyproject.toml`과 `kernel.env`를
  둔다. 아래 3번 절차로 만든 `uv.lock`은 선택이다. 없으면 빌드할 때 의존성을 해석한다.

  ```shell
  KERNEL_PYTHON=/opt/python/3.11/bin/python3.11
  KERNEL_DISPLAY_NAME="Analysis (Python 3.11)"
  ```

  `KERNEL_PYTHON`은 이미지에 있는 인터프리터여야 한다. 3.10, 3.11이 아닌 버전이 필요하면
  Dockerfile의 Python 컴파일 단계도 추가한다.
- **삭제:** 해당 디렉토리를 지운다. 기본 커널인 `default`를 지우거나 이름을 바꾸면
  `jupyter_server_config.py`의 `default_kernel_name`도 바꾼다.
- Executor가 받는 커널 목록은 Executor 설정 `RUNTIME_ALLOWED_PROFILES`(기본값 `default`,
  `3102311`)이므로 함께 맞춘다.

## 2. Dockerfile 동작

빌드 시 다음 순서로 구성한다.

1. uv와 Python 3.12가 포함된 Bookworm Slim 이미지에 컴파일 도구와 개발 라이브러리를
   설치한다. `python-sources/`의 공식 tar를 풀고 Python 3.10.11과 3.11.16을 각각
   `/opt/python/3.10`, `/opt/python/3.11`에 컴파일·설치한다.
2. 같은 3.12 베이스의 최종 스테이지에 `/opt/python`만 복사한다. 컴파일러와 소스는
   최종 이미지에 복사하지 않는다. Python 모듈에 필요한 OS 런타임 라이브러리,
   폰트, OpenMP, 헬스체크용 `curl`, 종료 신호 처리를 위한 `tini`를 설치한다.
3. `install-environments.sh`가 `environments/`의 모든 환경을 각 디렉토리의 `pyproject.toml`과
   `uv.lock`으로부터 `uv sync --locked --no-install-project`로 설치한다. lock이 의존성 정의와
   일치하지 않으면 이미지 빌드가 실패한다. `uv.lock`이 없는 환경은 `uv pip install`로
   `pyproject.toml`의 의존성을 빌드 시점에 이미지 플랫폼 기준으로만 해석해 설치한다. 이때는
   빌드마다 간접 의존성 버전이 달라질 수 있으므로 주요 패키지는 `==`로 고정한다. lock 설치 전에는 lock의 패키지마다 인덱스
   페이지를 한 번 조회한다. `uv sync`는 인덱스를 거치지 않고 lock의 파일 URL로 바로 받으므로,
   조회 이력이 없는 패키지는 Nexus PyPI proxy가 404를 내기 때문이다.
   `default`는 Python 3.11.16, `3102311`은 Python 3.10.11이며 서로의 패키지 설치
   경로를 공유하지 않는다.

   | 용도 | Python | 이미지 내부 경로 |
   |---|---|---|
   | JupyterLab 서버 | 3.12.x | `/opt/venvs/jupyter` |
   | `default` 커널 | 3.11.16 | `/opt/venvs/default` |
   | `3102311` 커널 | 3.10.11 | `/opt/venvs/3102311` |

   같은 스크립트가 각 커널을 서버에 kernelspec으로 등록하고 불필요한 기본 `python3`
   kernelspec을 제거한다. 허용 커널은 이렇게 등록된 커널뿐이며 기본 선택은 `default`다.
4. 서버 가상환경에 `extension/`을 uv로 설치하고 확장을 활성화한다.
5. 설정 파일과 시작 스크립트를 복사하고 setuid·setgid 비트를 제거한다. 서버는 root로
   실행되며 UID/GID `1000:1000` 사용자는 로컬 테스트 스택용으로만 남긴다.
6. `${JUPYTER_ROOT_DIR}` 디렉토리를 생성한다.
   이미지의 기본 작업 디렉토리(`WORKDIR`)도 빌드 시 이 값을 사용한다.

컨테이너 시작 시 `tini`가 `start-jupyter.sh`를 실행한다. 스크립트는 토큰과 루트 경로가
비어 있지 않은지 확인한 뒤 JupyterLab을 실행한다. 서버 설정 파일은 환경변수를 읽고
`0.0.0.0:8888`에서 요청을 받도록 설정한다.

자원 조회 확장은 서버 프로세스에서 cgroup을 읽는다.

빌드·실행 스테이지는 같은 `PYTHON312_IMAGE`를 사용한다. 내부 반입 시 승인된 image
digest를 고정한다. `UV_PYTHON_DOWNLOADS=never`로 uv의 추가 Python 다운로드를 막고,
세 환경에 각각 명시된 인터프리터만 사용한다. tar는 소스이므로 빌드 대상 CPU에 맞게
컴파일되며, 다른 CPU용 이미지를 배포하려면 해당 아키텍처 대상으로 다시 빌드해야 한다.

## 3. 패키지와 lock 관리

아래 명령은 모두 이 폴더를 현재 디렉토리로 두고 실행한다. lock 생성과 Docker 빌드의
uv 버전은 사내 반입한 베이스 이미지와 맞춘다.

패키지를 추가하거나 삭제하면 `pyproject.toml`과 `uv.lock`이 함께 변경된다.

```shell
UV_DEFAULT_INDEX=https://nexus.example.com/repository/pypi-group/simple/ \
uv add --project environments/default "xgboost==3.0.5"

UV_DEFAULT_INDEX=https://nexus.example.com/repository/pypi-group/simple/ \
uv remove --project environments/default xgboost
```

`pyproject.toml`을 직접 수정했거나 최초 Nexus lock을 생성할 때는 다음 명령을 실행한다.

```shell
UV_DEFAULT_INDEX=https://nexus.example.com/repository/pypi-group/simple/ \
uv lock --project environments/server
UV_DEFAULT_INDEX=https://nexus.example.com/repository/pypi-group/simple/ \
uv lock --project environments/default
UV_DEFAULT_INDEX=https://nexus.example.com/repository/pypi-group/simple/ \
uv lock --project environments/3102311
```

커밋 또는 이미지 빌드 전에 lock 정합성을 확인한다.

```shell
UV_DEFAULT_INDEX=https://nexus.example.com/repository/pypi-group/simple/ \
uv lock --project environments/server --check
UV_DEFAULT_INDEX=https://nexus.example.com/repository/pypi-group/simple/ \
uv lock --project environments/default --check
UV_DEFAULT_INDEX=https://nexus.example.com/repository/pypi-group/simple/ \
uv lock --project environments/3102311 --check
```

패키지 변경 커밋에는 대상 환경의 `pyproject.toml`과 `uv.lock`을 항상 함께 포함한다.
빌드 중에는 lock을 생성하거나 갱신하지 않는다.
lock 작업 환경에는 대상 프로젝트의 Python 범위에 맞는 인터프리터가 필요하다.
폐쇄망에서 없는 Python을 자동 다운로드하지 않도록 사전 준비한 인터프리터를
`--python <실제경로>`로 지정하고 `UV_PYTHON_DOWNLOADS=never`를 설정한다.
서버는 3.12, default는 3.11, 3102311은 정확히 3.10.11을 사용한다.

## 4. 빌드와 이미지 업로드

**이 README와 Dockerfile이 있는 폴더에서** 실행한다. 주소·태그는 실제 값으로 바꾼다.

먼저 공식 페이지의 **XZ compressed source tarball** 두 개를 반입한다.

| 파일 위치 | 공식 다운로드 페이지 |
|---|---|
| `python-sources/Python-3.10.11.tar.xz` | [Python 3.10.11](https://www.python.org/downloads/release/python-31011/) |
| `python-sources/Python-3.11.16.tar.xz` | [Python 3.11.16](https://www.python.org/downloads/release/python-31116/) |

Git clone에는 tar가 포함되지 않는다. 압축 전달 시에는 두 tar를 함께 담거나 Jenkins에서
사내 저장소의 승인된 파일을 위 위치로 준비한다. 파일이 없으면 `COPY` 단계에서 실패한다.
공식 서명/체크섬과 사내 반입 절차로 확인한 파일만 사용한다.

```shell
docker build \
  --build-arg PYTHON312_IMAGE=harbor.example.com/library/python:3.12-slim-bookworm \
  --build-arg UV_DEFAULT_INDEX=https://nexus.example.com/repository/pypi-group/simple/ \
  -t ${image.tag} .

docker push ${image.tag}
```

빌드에는 베이스 이미지, apt 저장소, Python 패키지 인덱스 접근이 필요하다.
폐쇄망에서는 Python 3.12 이미지 하나와 Python 소스 tar 두 개를 반입하고 Nexus에 uv 휠을 준비하며,
컴파일용 개발 패키지까지 제공하는 apt 미러와 Nexus PyPI 저장소를 준비해야 한다.
소스 컴파일 때문에 첫 빌드는 이전보다 오래 걸리며, 소스가 동일하면 Docker 캐시를 쓴다.

- `PYTHON312_IMAGE`는 빌드와 최종 이미지에 공통으로 사용하는 Python 3.12 이미지다. 기본값은
  Docker Hub `python:3.12-slim-bookworm`(digest 고정)이다.
- `UV_VERSION=0.11.32`는 최종 스테이지에서 `UV_DEFAULT_INDEX`로 설치하는 uv 버전이다.
- `PYTHON310_VERSION=3.10.11`, `PYTHON311_VERSION=3.11.16`은 반입 tar의 파일명과
  맞춘다. 다른 버전으로 바꾸면 프로젝트의 Python 범위 및 lock도 함께 확인한다.
- `PYTHON_BUILD_JOBS=2`는 컴파일 병렬도다. Jenkins 빌드 노드의 CPU·메모리에 맞춰 조정한다.
- `UV_DEFAULT_INDEX`는 lock 검증과 빌드 중 모든 uv 패키지 설치가 사용하는 유일한 기본
  패키지 인덱스다. 기본값은 최초 lock과 일치하는 공개 PyPI이며, 폐쇄망에서는 실제
  Nexus 주소로 반드시 덮어쓴다.
- uv는 `pip.conf`를 읽지 않는다. 인덱스 설정은 반드시 `UV_DEFAULT_INDEX`로 전달한다.
- 위 값은 이미지 실행 설정이 아니라 빌드 인자다. 계정·비밀번호·토큰을 URL이나
  Dockerfile에 넣지 않는다.
- lock을 만들 때 사용한 패키지 인덱스와 이미지 빌드의 `UV_DEFAULT_INDEX`가 같아야 한다.
  끝의 `/` 유무까지 같은 문자열이어야 하며, 다르면 `--locked`가 lock 갱신 필요로 실패한다.
  사내 Nexus로 전환하는 최초 1회에는 세 lock을 Nexus 기준으로 다시 생성하고 커밋한다.

## 5. 배포할 때 지정할 값

Dockerfile 상단에 작업공간 루트의 이미지 기본값을 두었다.

```dockerfile
ENV JUPYTER_ROOT_DIR=/workspace/jupyter
```

`JUPYTER_TOKEN`은 이미지 기본값이 없어 배포 환경에서 반드시 주입한다.

- **서버(Runtime Target)마다 다른 토큰**을 쓴다. 한 토큰이 새면 그 서버만 영향을 받는다.
  Executor에는 Runtime Target 등록 시 같은 값을 넣는다.
- 서버는 시작할 때 토큰을 읽은 뒤 자기 환경변수에서 지운다. 커널은 서버 환경을 물려받으므로
  사용자 코드가 `os.environ`으로 토큰을 읽을 수 없다.
- 같은 UID로 실행되는 사용자 코드는 `/proc/<서버 PID>/environ`으로 시작 시 환경을 여전히
  읽을 수 있다. 여러 조직(테넌트)이 쓰게 되면 테넌트별로 Jupyter 서버를 분리한다.


| 항목 | 설정 |
|---|---|
| 이미지 | 위에서 빌드·업로드한 태그 |
| `JUPYTER_TOKEN` | 필수, 서버마다 다른 값. 이미지 기본값 없음. 비어 있으면 시작 실패 |
| `JUPYTER_ROOT_DIR` | 작업공간 루트 `${JUPYTER_ROOT_DIR}`. 실제 공유 PVC 마운트 경로와 일치시킴 |
| `EXECUTOR_JOURNAL_DIR` | 선택. 실행 저널 위치. 기본 `/tmp/executor-journals`(컨테이너 로컬) |
| `EXECUTOR_JOURNAL_MAX_BYTES` | 선택. 요청 하나의 저널 상한. 기본 `1073741824`(1GiB). 넘으면 `OUTPUT_LIMIT`로 끝남 |
| `EXECUTOR_JOURNAL_RETENTION_SECONDS` | 선택. Executor가 지우지 않은 저널의 보존 시간. 기본 `86400` |
| `UV_DEFAULT_INDEX` | 선택. 커널 코드가 PV 아래 사용자 환경을 만들 때 사용할 Nexus 주소. 표준 커널 빌드 인자와 별개의 런타임 주입값. Jupyter 터미널은 꺼져 있다 |
| 포트 | 기본 `8888`. Service 대상 포트도 일치시킴 |
| 실행 사용자 | **root(UID 0)**. root가 아니면 시작을 거부한다. 아래 "사용자 격리" 참조 |
| 시작 명령 | 이미지 ENTRYPOINT 그대로 사용 |
| 서버 구성 | 서버별 replicas `1`, Executor가 접근할 수 있는 고유 Service 주소 |

기본값을 변경하려면 Kubernetes의 같은 namespace에 `jupyter-config` ConfigMap과
`jupyter-secret` Secret을 만들고 Deployment의 컨테이너에 아래처럼 연결한다.
각 리소스에는 아래 `key`와 동일한 이름으로 값을 등록한다.
리소스를 만들기만 하거나 파일로 마운트하는 것으로는 환경변수가 주입되지 않는다.

```yaml
# Deployment의 spec.template.spec.containers[] 항목 아래
env:
  - name: JUPYTER_ROOT_DIR
    valueFrom:
      configMapKeyRef:
        name: jupyter-config
        key: JUPYTER_ROOT_DIR
  - name: JUPYTER_TOKEN
    valueFrom:
      secretKeyRef:
        name: jupyter-secret
        key: JUPYTER_TOKEN
  - name: UV_DEFAULT_INDEX
    valueFrom:
      configMapKeyRef:
        name: jupyter-config
        key: UV_DEFAULT_INDEX
        optional: true
```

여러 Jupyter 서버는 동일한 공유 스토리지의 동일한 작업공간을 바라보도록 배포한다.
서로 다른 서버의 커널 세션이 섞이지 않도록 여러 Jupyter Pod를 하나의 Service로 무작위 분산하지 않는다.

`HOME=/home/jovyan`은 Jupyter 설정·사용자 데이터 경로이며 작업공간 루트와 다르다.
홈 전체에 빈 볼륨을 마운트하면 내장 `.jupyter/jupyter_server_config.py`가 가려지므로
주의한다. read-only root filesystem을 사용하면 설정을 보존하면서 Jupyter가 쓰는
홈 하위 경로 및 `/tmp`의 쓰기 공간도 별도로 제공해야 한다.

배포 후 Executor에 해당 서버의 endpoint와 토큰을 등록한다.
Executor에서 REST 및 WebSocket으로 해당 서버에 접근할 수 있어야 한다.

이미지에 uv 명령은 포함되지만 `/opt/venvs`의 표준 환경은 일반 사용자가 수정할 수 없다.
추가 환경이 필요한 사용자는 정책이 허용하는 경우에만 쓰기 가능한 PVC 경로 아래에 별도
환경을 만든다. 표준 커널 패키지 변경은 항상 `pyproject.toml`, `uv.lock`, 이미지 재빌드로
처리한다.

### 사용자 격리: 서버는 root, 커널은 사용자 UID

여러 테넌트의 사용자가 같은 PVC와 같은 Jupyter 서버를 쓰므로, 사용자 코드가 다른 사용자의
파일을 읽지 못하게 운영체제 권한으로 막는다. 격리 단위는 (테넌트, 사용자) 쌍이다.

- Executor가 (테넌트, 사용자)마다 UID를 하나 배정해 DB(`runtime_user_ids`)에 보관한다.
  UID는 `100000 + 일련번호`이며 한 번 정해지면 바뀌지 않는다.
- 작업공간 준비 요청이 오면 서버가 `tenants/{tenant}/users/{user}` 폴더를 그 UID 소유,
  모드 `0700`으로 만든다. 그 위 폴더는 `0711`이라 지나갈 수는 있어도 목록은 볼 수 없다.
- 커널은 작업공간 폴더 소유자의 UID로 실행된다(보조 그룹 없음). 소유자가 100000 미만인
  폴더에서는 커널이 뜨지 않는다.
- 커널의 `HOME`과 `TMPDIR`은 컨테이너 로컬 `/tmp/executor-kernels/homes/<UID>`(0700)다.
  PVC의 폴더 구조는 바뀌지 않는다.
- 서버가 쓰는 파일(노트북, 리포트)은 사용자 UID 소유가 되어 커널이 그대로 수정할 수 있다.
- 커널은 서버 프로세스의 환경변수·메모리(`/proc`)와 다른 커널의 연결 파일을 읽지 못한다.
- Jupyter 터미널은 꺼져 있다. 켜면 토큰을 가진 쪽이 root 셸을 얻는다.

배포 조건:

| 항목 | 값 |
|---|---|
| 컨테이너 사용자 | `runAsUser: 0`. `runAsNonRoot: true`와 `fsGroup`은 쓰지 않는다 |
| capability | `CHOWN`, `DAC_OVERRIDE`, `FOWNER`, `SETUID`, `SETGID`, `KILL`이 있어야 한다. 그 밖은 drop 가능 |
| `allowPrivilegeEscalation` | `false` 권장. 커널이 UID를 다시 올릴 수 없게 한다 |
| PVC | UID를 그대로 저장·적용할 것. NFS는 `root_squash`·`all_squash` 없이 export |
| Executor | 같은 릴리스의 Executor와 함께 배포(준비 요청에 소유자 경로와 UID가 추가됨) |

서버는 시작할 때 PVC에 임시 폴더를 만들어 "한 UID의 0700 폴더를 다른 UID가 못 읽는지"를
직접 확인하고, 실패하면 시작하지 않는다. PVC를 다른 스토리지로 바꿔 격리가 깨지는 경우도
이 검사에서 걸린다. 배포 전 수동 확인은 저장소의 `scripts/uid_isolation_probe.py`를 쓴다.

이전 릴리스가 만든 사용자 폴더(소유자 UID 1000)는 시작 시 `0700`으로 잠근다. 해당 사용자가
다음 Execution을 시작하면 폴더 소유자가 그 사용자 UID로 바뀐다. 그 안의 예전 파일은
소유자가 1000인 채로 남아 읽기만 된다. PVC를 옮길 때는 UID와 모드를 보존해야 한다
(`rsync -a --numeric-ids` 등).

같은 PVC를 다른 서비스가 다른 하위 경로로 함께 쓴다면, 그 서비스의 최상위 폴더도 자기
UID 소유 `0700`으로 두어야 커널이 읽지 못한다.

로컬 테스트 스택처럼 root로 띄울 수 없으면 `JUPYTER_SHARED_KERNEL_UID=1`을 준다. 이때는 모든
커널이 서버와 같은 UID로 실행되어 사용자 간 격리가 없다. 운영에서는 쓰지 않는다.

### 자원 조회: cgroup v1/v2 자동 판별

`/executor/resource-status`는 `/proc/self/cgroup`과 `/proc/self/mountinfo`를 읽어
현재 Jupyter 서버 프로세스의 컨트롤러 경로를 찾는다. v1의 분리/결합 마운트,
v2 및 두 버전이 함께 있는 hybrid 환경을 지원한다. Kubernetes API 권한이나
privileged/hostPath 마운트를 추가할 필요는 없다.

- v1: `cpuacct.usage`, `cpu.cfs_quota_us`, `cpu.cfs_period_us`,
  `memory.usage_in_bytes`, `memory.stat`, `memory.limit_in_bytes` 사용.
- v2: `cpu.stat`, `cpu.max`, `memory.current`, `memory.stat`, `memory.max` 사용.
- 메모리 `used_bytes`는 사용량에서 비활성 파일 캐시(v1 `total_inactive_file`,
  v2 `inactive_file`)를 뺀 working set이다. kubelet의 축출 판단과 같은 계산이다.
  캐시는 OOM 전에 커널이 회수하므로, 큰 파일을 읽은 뒤에도 메모리가 찬 것으로
  보이지 않는다. `memory.stat`을 읽지 못하면 원래 사용량을 그대로 보고하고
  `errors`에 남긴다.
- API 구조와 `schema_version: "1.0"`은 유지한다. CPU/메모리의 `source`는
  `CGROUP_V1` 또는 `CGROUP_V2`, 판별 불가 시 null이다.
- v1 메모리는 커널의 근사 계수이므로 `estimated: true`이다. psutil은 사용하지 않는다.
- CPU 사용량은 두 번의 측정 차이로 계산하므로 첫 조회에서는 null일 수 있다.
- 읽기 실패는 `errors`에 기록하고 사용량/사용률을 null로 반환한다. 0으로 위장하거나
  상위 호스트 전체 사용량으로 대체하지 않는다.
- v1 CPU quota `-1`과 64-bit Linux의 무제한 메모리 sentinel은 유한한 제한으로
  간주하지 않는다. 제한이 없거나 읽을 수 없으면 `EXECUTOR_RESOURCE_CPU_CORES`,
  `EXECUTOR_RESOURCE_MEMORY_BYTES`로 지정한 용량만 보완한다. 사용량을 보완하지는 않는다.

`EXECUTOR_RESOURCE_CGROUP_ROOT`는 보통 지정하지 않는다. 수동 지정이 필요하다면
v2는 현재 컨테이너의 leaf 디렉토리, v1은 `cpu`, `cpuacct`, `memory` 또는
`cpu,cpuacct` 하위 디렉토리가 현재 컨테이너 cgroup을 가리키는 디렉토리로 지정한다.
측정 범위는 해당 컨트롤러 cgroup이며, 별도 상위 cgroup의 공유 제한이나 다른 컨테이너의
사용량까지 합산하지 않는다. 파일이 차단된 플랫폼에서는 운영자 확인이 필요하다.

### 커널별 사용량과 Step 기록

`GET /executor/kernel-usage`는 서버가 띄운 커널마다 커널 프로세스와 그 자식 프로세스의
현재 사용량을 돌려준다. 커널별 cgroup이 없으므로 `/proc` 프로세스 트리를 한 번 훑는다
(79개 프로세스 기준 약 1ms). 값은 요청 때만 읽고 저장하거나 주기적으로 수집하지 않는다.

- `memory_bytes`: 트리 각 프로세스의 RSS(`VmRSS`) 합. fork한 자식과 공유하는 페이지는
  프로세스마다 한 번씩 세므로 실제보다 조금 클 수 있다.
- `cpu_seconds`: 커널 시작 이후 누적 CPU 시간(`utime+stime+cutime+cstime`).
- 프로세스를 찾지 못하면 세 값 모두 null이다. 0으로 보고하지 않는다.

코드 실행 하나가 끝나면 journal의 COMPLETED 항목에 `usage`가 붙는다.

- `peak_memory_bytes`: 트리 각 프로세스의 실행 중 피크 RSS 합. 프로세스의 피크(`VmHWM`)가
  실행 동안 올랐으면 그 값을 쓰고, 오르지 않았으면 시작 때, 끝날 때, 그 사이 1초마다 읽은
  RSS(`VmRSS`) 중 최댓값을 쓴다. `VmHWM`은 프로세스 평생의 피크이고 초기화
  (`clear_refs`)는 Linux 4.0부터라 배포 노드(3.10)에서 쓸 수 없기 때문이다. 그래서 앞
  Step의 피크는 섞이지 않지만, 앞 Step의 피크보다 낮으면서 1초 안에 지나간 순간 피크는
  잡히지 않는다. 자식마다 피크 시점이 다를 수 있어 합은 실제 동시 피크보다 조금 클 수 있고,
  실행 중 끝난 자식의 피크는 빠진다.
- `cpu_seconds`: 실행 동안 늘어난 누적 CPU 시간.
- 1초 읽기는 실행 중인 Step 전체에 대해 `/proc`을 한 번만 훑고, 실행 중인 Step이 없으면
  돌지 않는다. 훑기가 길어지면 주기를 늘려 한 코어의 약 1% 안에 묶는다. 순간 CPU 피크는
  기록하지 않는다.

이 기능을 쓰려면 Jupyter 이미지를 다시 빌드해야 한다. 이전 이미지에서는 Step 사용량이
null로 남고, 커널 목록 API는 `RUNTIME_UNAVAILABLE`(503)을 돌려준다.

## 6. 이번 구성의 로컬 검증 기록

2026-09-08 Linux ARM64 Docker에서 별도 이미지로 소스 컴파일부터 실행까지 확인했다.
서버는 반입한 베이스의 Python 3.12.12, default는 3.11.16, 3102311은 3.10.11로 동작했다.

- 최종 이미지에서 컴파일러 없이 세 Python 환경 사용 확인.
- `/executor/resource-status` 응답 및 `/api/kernelspecs`의 두 커널 경로 확인.
- Jupyter REST/WebSocket으로 두 커널의 코드 실행과 ssl/sqlite3/압축/ctypes 등 import 확인.
- default에서 pandas 표와 이미지 출력, PNG 저장 확인.
- 커스텀 API로 노트북 작성·결과 반영·전체 다운로드 후 nbformat 유효성 확인.

cgroup v1/v2 지원 추가 후 별도 Docker 컨테이너에서도 재검증했다.
실제 v2 환경에서 CPU 제한 1.5코어, 메모리 제한 768MiB와 사용량이 정상 조회됐으며,
Executor 응답 파싱 및 두 커널 실행·노트북 저장·다운로드가 통과했다.
v1은 분리/결합 컨트롤러 마운트, namespace 경로, 무제한 제한값, 누락 파일 등을
재현한 테스트로 검증했다. 실제 사내 cgroup v1 노드에서는 이미지 배포 후
`/executor/resource-status`를 두 번 이상 조회해 추가 확인해야 한다.

AMD64 운영 환경은 해당 아키텍처로 다시 빌드·검증해야 한다. 내부 Harbor/Nexus/apt 미러
접근 및 사내 패키지 목록은 이번 로컬 검증에 포함하지 않았다.
이미지에 토큰 기본값이 없으므로 로컬 실행에서도 `JUPYTER_TOKEN`을 지정한다
(`docker-compose.runtime.yml`은 `JUPYTER_TOKEN` 등 환경변수, 없으면 `default`를 넘긴다).
