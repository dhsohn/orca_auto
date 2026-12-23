# 명령어 및 런타임 상세 레퍼런스

[English](REFERENCE.md) | **한국어**

ORCA_auto의 CLI 명령어, 옵션 플래그, 큐 상태 전이 모델 및 산출물 규격입니다.
공개 동작에 대한 정식 규격은 [공개 인터페이스 규격(PUBLIC_CONTRACTS.ko.md)](PUBLIC_CONTRACTS.ko.md)을 참고하세요.

---

## 1. CLI 명령어 상세

`queue list`, `queue list clear`, `queue cancel`, `index prune`/`rebuild`, `scratch list`/`clear`는 설정 파일 하나(`--config`, `ORCA_AUTO_CONFIG`, `~/orca_auto/config/orca_auto.yaml` 순)를 한 번만 읽고, 존재하는 `runs_root`가 필요합니다. 설정 파일이 없거나 읽히지 않거나 `runs_root`가 없거나 잘못되었거나 디렉터리가 아니면 모든 명령이 같은 `error:` 줄(예: `runs_root does not exist: PATH`)을 출력하고 아무것도 만들지 않은 채 종료 코드 1을 반환합니다. `queue worker`도 같은 순서로 설정 파일을 찾습니다.

준비된 부모의 다음 자식 빌드 전환과 롤백은 [런타임 안내](RUNTIME.ko.md)의 `python -I -B -m orca_auto.core.child_runtime`을 사용합니다.

### `orca_auto init`
공통 설정 파일(`orca_auto.yaml`)을 생성하거나 수정합니다.
```bash
orca_auto init [--config PATH] [--force]
```
- `--config PATH`: 생성할 설정 파일 경로 (기본값: `~/orca_auto/config/orca_auto.yaml`)
- `--force`: 기존 설정 파일이 있으면 덮어쓰기
- 알림: 마법사는 기존 `messenger` 설정을 유지할 수 있습니다. 그렇지 않으면 먼저 Discord를 묻고, Discord를 거절한 경우에만 Slack(10.0.0 신규)을 제안합니다. 선택한 제공자의 섹션만 기록되며, 둘 다 거절하면 비활성화된 Discord 기본값이 기록됩니다. 토큰은 화면에 표시하지 않고 입력받으며 파일은 `0600` 권한으로 기록됩니다. [Discord 알림 설정](DISCORD_SETUP.ko.md)과 [Slack 알림 설정](SLACK_SETUP.ko.md)을 참고하세요.

---

### `orca_auto run-dir`
지정된 디렉터리의 ORCA 입력 파일을 검증하고 큐에 영속적으로 제출합니다.
```bash
orca_auto run-dir <PATH> [--input NAME.inp] [--config PATH] [--force] [--priority N] [--json]
```
- `<PATH>`: ORCA 입력 파일(`.inp`)이 위치한 디렉터리 경로
- `--input NAME.inp`: 작업 폴더 안의 일반 입력 파일을 명시적으로 선택(경로와 심볼릭 링크는 거부, 기본값: 가장 최근에 수정된 적합한 `.inp`)
- `--force`: 이미 완료된 성공 기록이 있더라도 새 generation을 생성하여 강제 재실행
- `--priority N`: 큐 내 우선순위 지정 (기본값: 10, 낮을수록 먼저 실행 / 높은 우선순위)
- `--json`: 제출 결과를 JSON 형식으로 출력
- 설정 파일을 읽을 수 없거나(`invalid_config`) `queue.json`이 손상되었을 때(`queue_store_corrupt`) `--log-file`을 지정했더라도 `error:` 한 줄과 종료 코드 1로 보고합니다.

---

### `orca_auto queue list`
현재 작업 큐와 전역 활성 시뮬레이션 상태를 조회합니다.
```bash
orca_auto queue list [--config PATH] [--status STATUS] [--limit N] [--json]
```
- `--status STATUS`: 특정 상태의 작업만 필터링 (`pending`, `running`, `completed`, `failed`, `cancelled`)
- `--limit N`: 출력할 최대 작업 개수 지정
- `--json`: 자동화 및 스크립팅을 위한 구조화된 JSON 출력
- 각 행은 `worker_log`(`<runs_root>/logs/<queue_id>.log`)를 포함하며, 텍스트 출력에서는 running·failed 행의 로그 경로를 표 아래에 나열합니다.
- 행은 `queue.json`의 작업이며, 각 행은 자기 디렉터리의 루트 `job_state.json`과 함께 읽습니다. 큐 행이 없는 실행 상태는 나열하지 않으며, 그런 실행은 `index rebuild`가 `job_locations.json`에 기록합니다.
- 설정 파일을 찾지 못하거나 `runs_root`가 없으면 아무것도 만들지 않고 종료 코드 1을 반환합니다. `admission_slots.json`이 손상되면 `admission_blockers` 항목(scope `admission_store`, 큐 ID `*`)으로 보고하고 `active_simulations`는 목록 자체의 집계로 대체합니다. `admission_blockers`는 막힌 행을 `queue.json` 순서로 나열하고 그 항목을 마지막에 둡니다.
- 종료 복구 표시가 제거될 때까지 행의 실행 상태(`completed`, `failed`, `cancelled`)는 유지되고 상세에 `result publication pending`이 표시됩니다. JSON 메타데이터는 `publication_blocked_reason`, `publication_blocked_scope=orca_terminal_publication`, `publication_blocked_action`, `publication_owner=orca_queue_worker`를 담으며, 해당 폴더의 차단은 필터·페이지 범위 밖이어도 `admission_blockers`에 남습니다. 잘못된 표시는 발행 완료로 간주하지 않고 워커 로그와 복구 표시 점검을 안내합니다.

---

### `orca_auto queue cancel`
대기 중이거나 실행 중인 작업을 취소합니다.
```bash
orca_auto queue cancel <TARGET> [--config PATH] [--json]
```
- `<TARGET>`: 큐 ID (`q_...`), 실행 ID (`run_...`, 실행 중인 작업 포함), 또는 작업 디렉터리 경로나 이름. 디렉터리는 예전에 끝난 행이 남아 있어도 활성 generation으로 해석합니다. 큐 ID나 실행 ID는 디렉터리 이름보다 우선합니다. 경로는 현재 작업 디렉터리 기준으로도 해석하며, 그 위치에 큐 행이 없는 같은 이름의 디렉터리가 있으면 다른 디렉터리의 작업으로 넘어가지 않고 모호한 대상으로 거부합니다.
- `--json`: 해석한 행의 `activity_id`, `kind`, `engine`, `source`, `label`, `status`, `cancel_target`과 `result`(`status`, `reason`, `queue_id`, `job_id`, `reaction_dir`)를 출력합니다. 실패하면 `reason`이 `target_not_found`, `ambiguous`, `already_terminal`, `cancel_failed` 중 하나이고 `error` 메시지와 함께 종료 코드 1을 반환하며, 대상이 한 행을 특정하지 못하면 행 필드는 비워 둡니다.
- 설정 파일을 찾지 못하거나 `runs_root`가 없으면 `queue list`와 같은 `error:` 줄과 함께 종료 코드 1을 반환합니다.

---

### `orca_auto queue list clear`
완료(`completed`), 실패(`failed`), 취소(`cancelled`)된 작업의 큐 표시 이력을 정리합니다.
```bash
orca_auto queue list clear [--config PATH] [--json]
```
> **참고**: 큐 목록 및 작업 루트의 terminal `job_state.json` 메타데이터(중복 방지 배리어)를 정리하여 이후 재제출 시 `--force` 없이 제출 가능하도록 합니다. 디스크 상의 generation 하위 디렉터리, 계산 산출물, 출력 파일은 삭제되지 않습니다. 정리된 행의 워커 로그와 publication lock 파일은 제거되며, `--json`은 제거한 로그 수를 `removed_worker_logs`로 보고합니다.

종료되었어도 발행 처리가 남은 항목은 복구 표식을 유지하며 목록 정리와 강제 재제출 대상에서 제외됩니다. 실행 슬롯은 이미 반환되었을 수 있으며, 워커는 ORCA를 다시 실행하지 않고 인덱스 발행과 표식 제거를 재시도합니다.

---

### `orca_auto index rebuild`
디스크의 실행 상태에서 `job_locations.json`을 다시 유도합니다. 항목 삭제는 `index prune`이 담당합니다.
```bash
orca_auto index rebuild [--config PATH] [--dry-run] [--json]
```
- `runs_root` 아래의 모든 `job_state.json`을 순회하며(식별자는 `report.json`이 상태 파일보다 우선) 작업 ID 기준으로 항목을 추가·갱신합니다. 항목은 삭제되지 않습니다. 작업 ID도 실행 ID도 없는 상태 파일은 건너뛴 항목으로 보고됩니다.
- 같은 작업 ID가 여러 디렉터리에서 발견되어도 조용히 고르지 않습니다. 기존 항목이 가리키는 디렉터리에 그 작업의 상태 파일이 남아 있으면 그 디렉터리를 유지하고, 완료된(`completed`/`failed`/`cancelled`) 항목은 실행 중 상태로 되돌리지 않으며, 그 외에는 종결 상태가 비종결 상태보다, 그다음은 가장 최근의 `job_state.json`이 우선합니다. 충돌 발생 시 유지한 디렉터리와 무시한 디렉터리를 `conflict:` 줄로 출력합니다.
- `--dry-run`: 인덱스를 기록하지 않고 추가·갱신될 항목만 출력
- `--json`: `index_path`, `scanned`, `total`, `added_count`, `updated_count`, `unchanged_count`, `skipped_count`, `applied`, `added`·`updated`·`skipped` 목록과 `conflicts` 목록(`job_id`, `kept_path`, `ignored_paths`)을 출력
- 변경이 없어도 종료 코드는 0입니다. `runs_root`가 설정되지 않았거나 설정 파일이 손상된 경우, `runs_root`가 없는 경우, 인덱스가 손상된 경우, OS 오류가 발생한 경우 1을 반환하며 아무것도 기록하지 않습니다.

---

### `orca_auto scratch list` & `scratch clear`
`orca.runtime.scratch_root` 아래의 RAM scratch 워크스페이스를 점검하고 정리합니다. stale, unverifiable 또는 invalid-manifest 워크스페이스가 하나라도 있으면 제거 전까지 이후의 모든 scratch 실행이 차단됩니다.
```bash
orca_auto scratch list [--config PATH] [--json]
orca_auto scratch clear NAME [--config PATH] [--json]
orca_auto scratch clear --all-stale [--config PATH] [--json]
```
- `list`: 각 워크스페이스의 상태(`live`, `stale`, `unverifiable`, `invalid-manifest`, `unsafe`, `tombstone`), 소유 PID, 크기를 출력하고 새 실행을 막는 워크스페이스 이름을 표시합니다. 차단 항목이 있어도 종료 코드는 0이며, scratch가 설정되지 않았거나 루트를 읽을 수 없으면 1을 반환합니다.
- `clear NAME`: `scratch list`에 출력된 이름(`attempt-...`)의 워크스페이스를 제거합니다. 실행 중(live)인 워크스페이스는 거부합니다.
- `--all-stale`: `stale`, `unverifiable`, `invalid-manifest` 상태의 워크스페이스를 모두 제거합니다. `NAME`과 `--all-stale` 중 정확히 하나를 지정해야 합니다.
- durable generation의 publication 임시 파일은 manifest가 유효하고 generation이 설정된 `runs_root` 아래에 있을 때만 정리합니다. 그 외에는 경로를 건드리지 않고 사유를 `note:`(`--json`에서는 `durable_note`)로 출력합니다.
- 거부된 대상이 있으면 종료 코드 1을 반환합니다. `--all-stale`에서 제거할 항목이 없으면 `removed_count` 0과 함께 0을 반환합니다.

---

### `orca_auto service status` & `service restart`
백그라운드 워커 및 systemd 서비스 상태를 점검하거나 재시작합니다.
```bash
orca_auto service status [--json]
orca_auto service restart [--force]
```
- `status`: 실행 중인 워커 프로세스가 체크아웃 HEAD 또는 설치된 런타임 빌드와 일치하는지 검사합니다. 유닛이 비정상이거나 워커가 stale 또는 undetermined이면 종료 코드 1(`--json`에서는 `ok: false`)을 반환합니다.
- `restart`: 실행 중인 계산이 있으면 `--force`가 없는 한 재시작을 거부합니다. `sudo`/`systemctl` 단계가 실패하면 해당 명령을 명시한 `error:` 줄과 함께 종료 코드 1을 반환합니다.

---

## 2. 큐 라이프사이클 상태 전이

| 상태 | 설명 |
| :--- | :--- |
| `pending` | 작업이 큐에 등록되어 가용 워커와 실행 슬롯을 기다리는 상태 (RAM Scratch 메모리 부족 등 일시적 자원 제약 시 대기 상태를 유지하며 `metadata.admission_deferral_reason`에 사유가 기록됨) |
| `running` | 워커가 슬롯을 예약하고 격리된 generation 디렉터리에서 ORCA를 실행 중인 상태 |
| `completed` | ORCA가 정상 종료(`ORCA TERMINATED NORMALLY`)하고 해결되지 않은 오류 마커가 없으며 필요한 근거가 있는 상태: 유한한 최종 단일점 에너지, Opt/TS의 명시적 최종 최적화 수렴 판정, Freq 요청 시 또는 TS의 최종 진동수 섹션(TS는 허수 진동수 정확히 1개 필요). 10.0부터 적용되며 [PUBLIC_CONTRACTS](PUBLIC_CONTRACTS.ko.md)를 참고합니다. 이전 버전에서 완료된 실행은 재분류하지 않음 |
| `failed` | 오류 종료, SCF·구조 미수렴, 완료 근거 누락(예: `energy_evidence_missing`), 0이 아닌 종료 코드로 계산이 종료된 상태 (자동 재시도 없음) |
| `cancelled` | 사용자가 명시적으로 취소한 상태 |

---

## 3. 작업 디렉터리 산출물 구조

각 실행은 작업 디렉터리 내 고유한 `generation` 디렉터리에 결과물을 기록합니다:
```text
water/
├── water.inp                  # 대상 입력 파일
├── job_state.json             # 현재 실행 상태와 부모의 알림 처리 기록
└── 20260921-022823-b43c48b7/     # 격리된 generation 실행 디렉터리
    ├── water.inp              # 스테이징된 입력 파일 사본
    ├── water.out              # ORCA 표준 출력 원본 로그 (입력 파일명 기반)
    ├── job_state.json         # 실행 근거; 실행 사실이 바뀔 때만 갱신
    ├── machine.json           # v1 엔벨로프(Envelope) 규격의 구조화된 실행 결과
    ├── execution_provenance.json # 접수·실행 식별 정보가 기록된 경우의 출처 파일
    ├── job_report.html        # (옵션) Supporting Information 및 계산 요약 리포트
    └── si_block.md            # (옵션) Supporting Information 마크다운 블록
```

---

## 4. 실시간 로그 확인

워커의 동작 상태 및 실시간 스케줄링 로그는 systemd 저널에서 확인합니다:
```bash
journalctl -u "orca_auto-queue-worker@$(id -un)" -f
```
- 저널에는 워커의 INFO 수명주기 줄(`Queue worker started`/`stopped`, 고아 행 정리, intent 정리)과 경고·오류가 기록됩니다. 각 자식의 INFO 줄은 자체 `worker_log` 파일(`<runs_root>/logs/<queue_id>.log`, `queue list`에 표시)로 갑니다.
- 시작 시 정리(reconciliation)가 실패하면 `Queue worker startup failed: <reason>` 한 줄을 남기고 pid 파일을 제거한 뒤 종료 코드 1로 끝나며, 감독 프로세스가 상한까지 재시작합니다.
- 폴링 패스가 실패하면(예: 수용이나 주기적 정리 중 큐 잠금 시간 초과) `Queue worker poll pass failed; retrying after the poll interval` 줄을 traceback과 함께 남깁니다. 실행 중인 계산은 계속되며, 원인이 계속되면 폴링 간격마다 같은 줄이 반복됩니다. 이런 패스가 예약 상태로 남긴 실행 슬롯은 다음 주기적 정리에서 `Released admission slot … never attached to a job` WARNING과 함께 해제됩니다.
- `max_concurrent` × `resources.max_cores_per_task`가 워커가 사용할 수 있는 CPU 수(`sched_getaffinity`)를 넘으면 시작 시 두 숫자를 명시한 WARNING 한 줄을 기록합니다. 시작을 거부하지 않으며 끌 수 있는 옵션도 없습니다.
