# Executor의 Step 처리 비용 비교

기준 커밋은 `b2309af`, 개선 커밋은 `2d4a73f`다. 실제 Jupyter 커널을 유지하는 MULTI에서 20개 Step을 한 Operation으로 제출했다. **동일한 pandas 연산 20개를 각각의 Step으로 실행한 시간은 중앙값 611ms에서 486ms로 20.3% 줄었다.** 이 결과만으로 내부망에서 관측한 8초가 얼마나 줄어들지는 알 수 없다.

## 결과

| 조건 | 버전별 측정 횟수 | 변경 전 중앙값 | 변경 후 중앙값 | 시간 감소 | 변경 전 → 후 처리량 (Operation/s) |
| --- | ---: | ---: | ---: | ---: | ---: |
| 1세션, pandas 연산 20개를 1-Step으로 통합 | 15 | 102.7ms | 89.7ms | 12.6% | 8.91 → 11.06 |
| 1세션, 같은 연산을 20-Step으로 분리 | 15 | 610.7ms | 486.5ms | 20.3% | 1.57 → 2.03 |
| 1세션, pass 20-Step | 15 | 604.5ms | 462.5ms | 23.5% | 1.56 → 2.08 |
| 4세션, 각자 pandas 5-Step | 35 | 478.7ms | 410.6ms | 14.2% | 8.03 → 9.25 |

- 4세션 시간은 동시에 시작한 4건이 **모두 끝날 때까지**다. 양쪽 각 140건을 완료했다. 전체 35회 합산 시간은 17.436초에서 15.140초로 줄었고 처리량은 15.2% 늘었다. 최대치는 637ms에서 1,017ms로 늘었다. 1초 넘은 1회를 포함한 수치다. 별도 연속 20회만 보면 8.15 → 9.55 Operation/s였다. 꼬리 지연 개선이나 최대 수용 동접은 판단할 수 없다.
- 20-Step과 1-Step 중앙값의 차이는 508ms에서 397ms로 줄었다. Step 경계가 추가될 때 반복되는 비용의 근사치이며, 나머지 지연에는 Jupyter, 결과 저장, 노트북 갱신, 이벤트 처리 등이 함께 들어간다. 동일한 사용자 코드라도 Step을 합치면 오류 위치, 재시도와 출력 단위가 달라져서 자동 병합은 적용하지 않았다.
- 20-Step 실행 중 Executor 프로세스 CPU 시간 중앙값은 359ms에서 277ms로 감소했다. 다른 컨테이너의 CPU 사용량은 포함하지 않는다.

| Operation 하나당 | SQL 실행 | 트랜잭션 시작 | Jupyter HTTP |
| --- | ---: | ---: | ---: |
| 1-Step | 64 → 52 | 16 → 14 | 10 → 7 |
| 5-Step | 140 → 100 | 32 → 26 | 30 → 23 |
| 20-Step | 425 → 280 | 92 → 71 | 105 → 83 |

PostgreSQL에서 Step 시작 시 제한 시간과 이력을 함께 읽고 성공 갱신은 RETURNING을 사용했다. 이벤트 순번, 이벤트, Outbox는 한 SQL로 저장하고 Step 트랜잭션이 커밋을 맡는다. Jupyter는 스냅샷과 매니페스트 증분을 함께 돌려주고 노트북 쓰기 응답에 파일 정보를 담는다. 명시적으로 등록된 파일의 중복 해싱도 피한다. 두 서비스의 변경을 함께 적용해야 표의 HTTP 절감 효과를 얻는다. 스키마 변경은 없다.

RUNNING 상세 조회와 워커 인계 조회를 조인해 조회당 SQL을 2회에서 1회로 줄였다. 별도 회귀 테스트에서 확인한 항목으로 여기의 실행 시간 측정에는 폴링이 포함되지 않는다.

## 측정 범위와 원자료

- Docker 내부망에서 Executor 1 CPU, Jupyter 2 CPU, PostgreSQL 16, Redis 7을 사용했다. 각 실행 묶음마다 컨테이너를 새로 만들었다. Executor와 Jupyter는 같은 로컬 이미지에 각각 비교할 소스와 확장을 읽기 전용으로 마운트했다. Kubernetes의 실제 PV, CPU 경합, DB 네트워크 지연은 재현하지 않았다.
- 첫 Operation에서 pandas와 NumPy를 불러오고 10만 행을 만들었다. 이후 100개 그룹별 합계와 총합 4,999,950,000을 검증하고 각 분석 Operation의 마지막에만 출력했다. 워밍업 후 1세션은 실행 순서를 번갈아 바꾸고 4세션은 별도 커널 4개를 사용했다. 매번 모든 Step 성공과 다음 Operation 대기 상태를 확인했고 마지막에 finalize 및 노트북을 검증했다.
- 시간은 Operation 생성 후 워커의 `_runner.run` 호출 직전부터 반환까지다. claim, 코드 실행, 결과 저장, 노트북 및 아티팩트 처리와 대기 전환을 포함한다. Gateway, HTTP 접수, 디스패처 대기, 최초 커널 생성, 상태 폴링, 명시적 finalize와 Outbox 발행은 제외했다. 처리량은 완료한 Operation 수의 합을 측정 구간 합으로 나눴다. SQL은 SQLAlchemy 커서 실행 횟수이고 트랜잭션과 연결 확인은 별도다. HTTP는 Jupyter 전송 계층 호출로 웹소켓 메시지는 제외했다.
- [측정 데이터](measurements.csv)에서 `r=-1`인 워밍업 14행을 제외한 160행을 집계했다. `k`는 one, twenty, pass, five 조건, `n`은 동시 Operation 수다. seconds와 cpu는 초 단위다. tx, sql, http는 회차 전체 횟수이므로 4세션은 4로 나눠 위 표에 표시했다.
- 측정 순서는 base → v2 → final → base2 → morebase → morefinal → roundfinal → roundbase다. more는 동시 4세션 전용 20회이고 나머지는 각 5회다. v2는 상태 조회 조인과 노트북 체크섬 형식 검사를 마무리하기 전의 중간 빌드다. 첫 비교 묶음인 base와 v2를 모두 제외해도 20-Step은 632 → 497ms, 동시 처리량은 8.05 → 9.17 Operation/s였다. round와 more는 이 디렉터리의 스크립트로 실행했다.

## 다시 측정하기

저장소 루트에서 호환되는 로컬 이미지 이름을 지정한다. 로컬 테스트용 설정과 pandas를 포함하는 이미지가 필요하다. 현재 브랜치의 두 스크립트를 공통으로 사용한다. 내부 네트워크와 임시 DB를 자동으로 생성하고 종료 시 제거한다. 호스트 포트를 열지 않는다.

```bash
export EXECUTOR_IMAGE=execload-executor:8effcdf
export JUPYTER_IMAGE=execload-jupyter:8effcdf
base_dir=$(mktemp -d)
git archive b2309af src deploy/jupyter/extension/src tests/runtime_credentials.py scripts/jupyter_multi_smoke.py | tar -xf - -C "$base_dir"
BENCH_SOURCE="$base_dir" bash integration-test/step-throughput/run.sh 5 smoke
bash integration-test/step-throughput/run.sh 5 smoke
BENCH_SOURCE="$base_dir" bash integration-test/step-throughput/run.sh 20 concurrent
bash integration-test/step-throughput/run.sh 20 concurrent
```

`smoke`는 성능 측정 종료 후 의도적으로 Step 하나를 실패시키고 같은 커널에서 복구하는 시나리오를 추가한다. 최종 상태는 SUCCEEDED여야 한다. 내부망 재검증은 실제 20-Step 코드를 동일 조건에서 전후 비교하고, 요청 접수부터 claim, 첫 Step, 마지막 Step, WAITING, 클라이언트 완료 감지까지 구간별 시간을 함께 남기는 방식이 적합하다.
