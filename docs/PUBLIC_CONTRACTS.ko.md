# 공개 인터페이스 규격

[English](PUBLIC_CONTRACTS.md) | **한국어**

ORCA_auto의 CLI 동작, 설정 규칙, 런타임 보장 및 결과 스키마 등 공개 인터페이스 규격입니다.
ORCA_auto는 Linux 및 WSL 환경에서 Python 3.11+ 및 systemd 기반으로 동작하며, Linux 절대 경로를 사용합니다.

---

## 1. CLI 명령어 및 세부 동작 규격

| 명령어 | 동작 및 세부 설명 |
| :--- | :--- |
| `init` | 공통 설정 파일(`orca_auto.yaml`)을 생성하거나 갱신합니다. `--config`로 경로를 지정합니다. |
| `run-dir PATH` | 지정된 작업 디렉터리의 입력을 검증하고 큐에 등록한 뒤 즉시 반환합니다. (계산 완료를 기다리지 않음) 설정 파일을 읽을 수 없거나(`invalid_config`) `queue.json`이 손상되었을 때(`queue_store_corrupt`) `error:` 한 줄과 종료 코드 1로 보고합니다. |
| `queue list` | 현재 큐의 작업 목록과 전체 활성 시뮬레이션 수를 조회합니다. 스크립트 연동을 위한 `--json` 출력을 지원합니다. `queue.json`의 행을 각 행 자기 디렉터리의 루트 `job_state.json`과 함께 보여 주며, 큐 행이 없는 실행 상태는 나열하지 않습니다([ADR 0010](adr/0010-queue-commands-read-queue-rows.md)). 설정 파일을 찾지 못하거나 `runs_root`가 없으면 아무것도 만들지 않고 종료 코드 1을 반환합니다. `admission_slots.json`이 손상되면 `admission_blockers` 항목(scope `admission_store`)으로 보고하고 `active_simulations`는 목록 자체의 집계로 대체하며, 각 행은 `worker_log`를 포함합니다. |
| `queue list clear` | 계산 산출물 파일은 그대로 보존하면서, 큐 목록 및 작업 루트의 terminal job_state.json 기록(중복 방지 배리어)을 정리합니다. 정리된 행의 워커 로그와 publication lock 파일도 함께 제거합니다. 설정 파일을 찾지 못하거나 `runs_root`가 없으면 종료 코드 1을 반환합니다. |
| `queue cancel TARGET` | 큐 ID, Run ID, 또는 모호하지 않은 작업 디렉터리 경로를 지정하여 작업을 취소합니다. 디렉터리 경로나 이름은 그 디렉터리의 활성 generation으로, 활성 generation이 없으면 가장 최근에 끝난 행으로 해석합니다. 서로 다른 디렉터리가 같은 이름을 쓰거나 활성 generation이 둘이면 모호한 대상으로 거부합니다. 큐 ID나 Run ID는 디렉터리 이름보다 우선하며, 현재 작업 디렉터리에 큐 행이 없는 같은 이름의 디렉터리가 있어도 모호한 대상으로 거부합니다. `--json`의 `result`는 `{status, reason, queue_id, job_id, reaction_dir}`이며, 실패하면 `reason`이 `target_not_found`, `ambiguous`, `already_terminal`, `cancel_failed` 중 하나인 채로 종료 코드 1을 반환하고 한 행을 특정하지 못하면 행 필드는 비워 둡니다. 설정 파일을 찾지 못하거나 `runs_root`가 없으면 종료 코드 1을 반환합니다. |
| `index prune` | 디스크에서 실제 경로가 삭제된 인덱스 항목을 확인합니다. `--apply` 플래그를 넘길 때만 정리합니다. |
| `index rebuild` | `runs_root` 아래의 모든 `job_state.json`에서 `job_locations.json` 항목을 다시 유도합니다. 작업 ID 기준으로 추가·갱신만 하며 삭제하지 않습니다. `--dry-run`은 기록 없이 결과만 출력합니다. |
| `systemd install` | 지정한 사용자와 현재 격리된 가상환경(또는 `--repo`로 명시한 체크아웃·준비된 런타임)에 맞는 패키지 내장 systemd 유닛 템플릿을 등록하고 활성화합니다. 설정 파일이 존재하지만 읽을 수 없으면 유닛을 쓰지 않고 종료 코드 1을 반환하며, `TimeoutStopSec`은 `scheduler.max_active_simulations`에서 계산해 렌더링하고 `ReadWritePaths`에는 `runs_root`만 둡니다. `sudo`/`systemctl` 단계가 실패하면 해당 명령을 명시한 `error:` 줄과 함께 종료 코드 1을 반환합니다. |
| `service status` | 등록된 유닛의 상태와 실행 중인 워커 프로세스가 체크아웃 HEAD 또는 설치된 런타임 빌드와 일치하는지(freshness) 검사합니다. 유닛이 비정상이거나 워커가 stale 또는 undetermined이면 종료 코드 1(`--json`에서는 `ok: false`)을 반환합니다. |
| `service restart` | 활성 계산이나 예약이 남아 있으면 `--force`가 없는 한 재시작을 거부합니다. `sudo`/`systemctl` 단계가 실패하면 해당 명령을 명시한 `error:` 줄과 함께 종료 코드 1을 반환합니다. |
| `scratch list` | `orca.runtime.scratch_root` 아래의 RAM scratch 워크스페이스 목록과, 비활성(non-live) 워크스페이스가 새 scratch 실행을 막고 있는지 표시합니다. 차단 항목이 있어도 종료 코드는 0이며 `--json`을 지원합니다. |
| `scratch clear NAME` / `--all-stale` | 비활성(`stale`, `unverifiable`, `invalid-manifest`) scratch 워크스페이스를 제거합니다. 실행 중(live)인 워크스페이스는 거부하며, 거부된 대상이 있으면 종료 코드 1을 반환하고 `--all-stale`에서 제거할 항목이 없으면 0을 반환합니다. durable generation의 publication 임시 파일은 manifest가 유효하고 generation이 `runs_root` 아래에 있을 때만 정리하며, 그 외에는 경로를 건드리지 않고 `durable_note`에 사유를 기록합니다. |

### 준비된 자식 런타임

[기본 런타임](RUNTIME.ko.md)의 `python -I -B -m orca_auto.core.child_runtime`에서
`activate PATH`, `status`, `reset`은 다음 자식 빌드를 선택, 검증, 기본값으로 복원합니다.
성공하면 JSON으로 `base_root`, `base_build`, `runtime_root`, `build_id`, `version`,
`protocol`, `receipt_sha256`을 출력하고 0으로 종료합니다. 거부는 1, 사용법 오류는 2입니다.
같은 X.Y와 자식 프로토콜을 지원하는 검증된 형제 설치본만 허용합니다. 잘못된 선택은
예약과 인수 전에 새 시작을 차단합니다. 실행 중인 자식은 보고까지 기존 빌드를 유지합니다.
부모와 서비스 최신성 기준은 그대로입니다([ADR 0024](adr/0024-prepared-child-runtime.md)).

### JSON 출력과 종료 코드
- 모든 `--json` 문서는 `ok`를 포함하며, 명령이 종료 코드 0으로 끝날 때만 `true`입니다. 실패한 명령은 stdout에 `{"ok": false, "error": "<message>"}`를 출력하고 stderr에도 `error:` 줄을 기록합니다.
- 종료 코드 0은 성공 또는 처리할 것이 없음, 1은 거부·실패·잘못된 명령, 2는 argparse 사용법 오류입니다. `sudo`/`systemctl`의 원래 종료 코드는 그대로 전달하지 않습니다.

### `queue list` Detail 칸
- Detail 표시는 다음 순서로 정합니다: 연산 이름을 지정하는 큐 `task_kind`(일반 `orca`나 `orca_run_inp` 제외), 지원되는 정규화 `detail_kind`, 알려진 연산을 지정하는 대략적 `job_type`, 그 밖에는 `Unknown`. 발행 대기·자원 대기 꼬리표는 그대로 덧붙입니다. `engine` 필드는 `orca`로 유지합니다.
- `detail_kind`는 표시 전용 큐 메타데이터 키이며 `queue list --json` 행 메타데이터에도 나타납니다. `run-dir`는 route 줄이 있는 선택 입력을 한 번 읽은 같은 내용에서 이 값을 기록합니다. 정규화 값은 요청된 조합을 소문자 토큰과 `+`로 표현합니다(실행 순서가 아님). 여러 연산이 있으면 정규 토큰 순서는 기본 run type, `freq`, `irc`, plain `neb`입니다. 지원 값과 고정 표시는 `sp`(`SP`), `irc`(`IRC`), `neb`(`NEB`), `opt`(`Opt`), `ts`(`TS`), `freq`(`Freq`), `neb-ts`(`NEB-TS`), `neb-idpp`(`NEB-IDPP`), `neb-mmfts`(`NEB-MMFTS`), `opt+freq`(`Opt+Freq`), `ts+freq`(`TS+Freq`), `ts+irc`(`TS+IRC`), `ts+freq+irc`(`TS+Freq+IRC`), `neb-ts+freq`(`NEB-TS+Freq`), `neb-ts+irc`(`NEB-TS+IRC`), `neb-ts+freq+irc`(`NEB-TS+Freq+IRC`), `unsupported`(`Other`), `unknown`(`Unknown`)입니다. 값이 없거나 알 수 없거나 legacy `other`이면 근거로 쓰지 않고 `Unknown` 폴백을 유지합니다. 대략적 `job_type`과 완료·보고서·결과 분류는 바뀌지 않습니다([ADR 0018](adr/0018-queue-detail-other-and-unknown.md)).
- `unsupported` / `Other`(기타)는 구체적인 Detail 어휘 밖의 연산을 요청한다는 명확한 근거가 있다는 뜻입니다: 활성화된 따옴표 없는 run type 키워드(EnGrad/EnergyGrad, NumGrad, MD, 알려진 GOAT 키워드, CIM, EDA, PrintThermoChem, PropertiesOnly, normal mode·mode trajectory run type 등), 완전한 알려진 ESD 모드(`ESD(ABS)`, `ESD(FLUOR)`, `ESD(PHOSP)`, `ESD(ISC)`, `ESD(IC)`, `ESD(RR)`, `ESD(RRAMAN)`), 닫힌 `%md`·`%goat`·`%docker`·`%solvator`·`%esd` 블록, 비어 있지 않은 scan 행이 있는 닫힌 `%geom Scan`, 닫힌 `%geom TS_search EF`나 `Gradient`·`EnGrad`·`EnergyGrad`·`NumGrad` 값의 `%method RunTyp`, 닫힌 `%freq` 블록 안의 중복되지 않은 따옴표 없는 `AnFreq`/`NumFreq true`, 완전한 compound 파일 지시문, 양쪽 구간에 route가 있는 `$new_job`입니다. 이는 요청 연산의 근거일 뿐 옵션 유효성이나 과학적 성공을 뜻하지 않습니다.
- `unknown` / `Unknown`(미확인)은 연산을 판정할 근거가 부족하다는 뜻입니다: 누락·따옴표·알 수 없는 값·중복된 연산 값, 닫히지 않은 연산 블록, 불완전하거나 알 수 없는 ESD 모드, 알 수 없는 NEB 별칭, `SP IRC`나 plain `NEB IRC` 같은 모호한 조합입니다. 따옴표나 주석 속 route 이름은 연산을 요청하지 않습니다. 활성화된 따옴표 없는 토큰이 없는 route 줄은 `unknown`을 기록하고, route 줄 자체가 없으면 Detail kind를 기록하지 않습니다. 닫힌 `%freq` 스위치가 따옴표 없는 `false`인 경우를 포함해 작업 하나의 method만 있는 입력은 계속 `sp`를 기록합니다. `OptTS Freq IRC` 같은 기존 지원 조합은 `TS+Freq+IRC`를 유지합니다.
- `NEB` / `NEB-CI`와 `ZOOM-` 별칭은 `NEB`를, `NEB-TS`와 `FAST-`·`LOOSE-`·`TIGHT-`·`ZOOM-` 및 기존 `FLAT-` 별칭은 `NEB-TS`를 유지합니다. 정확한 단독 `NEB-IDPP`와 `NEB-MMFTS` 요청은 이름을 유지합니다. 임의의 접두사·접미사 조합은 별칭으로 인정하지 않으며, 서로 충돌하는 named NEB 요청은 `Unknown`입니다. named NEB와 함께 요청한 route·block 주파수 연산도 `Unknown`이고, false block 스위치와 따옴표·주석 속 이름은 단독 표시를 유지합니다. 이미 불확실한 연산 근거는 다른 명확한 연산 표시를 추가해도 해소되지 않습니다. `NEB-IDPP`는 비양자 경로 초기화만 지정하고, Detail 표시는 에너지나 과학적 완료 보장을 추가하지 않습니다.
- 파일·디렉터리 이름은 입력이 무엇을 실행하는지의 근거가 아닙니다. `detail_kind`가 생기기 전에 접수된 행은 `job_type`이나 `task_kind`가 작업을 지정하지 않으면 `Unknown`으로 표시하며, `queue list`는 이 행을 보충 기록하거나 입력을 다시 읽거나 행을 고쳐 쓰지 않습니다.

### `run-dir` 세부 동작 규격
- `--input NAME.inp`를 지정하면 작업 폴더 안의 일반 입력 파일을 선택하고, 생략하면 가장 최근에 수정된 적합한 `.inp` 파일을 자동 선택합니다(수정 시각이 같으면 대소문자를 구분하지 않는 파일명 오름차순, 그래도 같으면 원래 파일명 오름차순).
- 입력 파일, 참조 좌표 파일(`.xyz`), ORCA 실행 바이너리 정보를 새로운 독립 실행 디렉터리(`generation`)에 격리하여 바인딩합니다.
- 인식된 ORCA 파일 키워드(좌표 파일, `%moinp`, `%pointcharges`, ESD `GSHessian`/`ESHessian`을 포함한 Hessian 입력, NEB 끝점·재시작 경로)가 가리키는 파일은 generation에 함께 바인딩합니다. 그 밖의 키워드 값 중 따옴표로 감싼 파일 경로(절대 경로, `~`로 시작하는 경로, 슬래시 종류와 무관한 `./`·`../` 상대 경로, 파일 확장자가 있는 이름)는 접수 단계에서 `Unsupported ORCA file reference`로 거부합니다. ORCA가 쓰는 출력 파일 이름(`%plots` 파일 인자, `%md`의 `Filename`)은 경로 없는 파일 이름이어야 합니다.
- 참조 입력은 보고서용으로 예약된 `machine.json`, `job_report.html`, `si_block.md` 이름을 사용할 수 없습니다. 참조 파일과 입력 안의 경로를 함께 바꾼 다음 제출합니다.
- 단일 구조를 지정하는 `Product_XYZFile`, `NEB_End_XYZFile`, `NEB_TS_XYZFile`에도 `%neb Product`, `%neb TS`와 같은 XYZ 원자 수 제한을 적용합니다. 여러 구조를 담은 재시작 파일은 이 검사에서 제외합니다.
- NEB 계열 경로에서 참조 파일의 이름이 ORCA가 입력 stem으로 쓰는 파일(예: `<stem>_MEP.allxyz`, `%neb`가 끝점 사전 최적화를 켜거나 `Monitor_Internals`를 포함하면 `<stem>_reactant*`/`<stem>_product*`)과 같으면 접수 단계에서 거부합니다. 재시작·끝점 파일의 이름을 바꾼 뒤 다시 제출합니다.
- 활성화된 `%method RunTyp`은 `Energy`/`SP`나 gradient 값(`Gradient`, `EnGrad`, `EnergyGrad`, `NumGrad`)일 때만 접수합니다. gradient 값은 `<stem>.engrad`도 출력 파일로 예약합니다. 최적화 표기 `Opt`, `Geom`, `Geometry`, `GeometryOpt`를 포함한 그 밖의 값과 값이 없거나 따옴표로 감싼 경우는 단일점 계산으로 검증될 수 있으므로 접수 단계에서 거부합니다. 이런 작업은 `! Opt` 같은 route 키워드로 요청합니다.
- 작업 종류는 route 키워드만으로 정합니다. 이를 바꾸는 블록 설정은 접수 단계에서 거부합니다. TS가 아닌 최적화 route의 `%geom TS_search`(TS 탐색은 `! OptTS`로 요청)와, route의 최적화·TS 탐색·IRC·NEB·MD와 함께 쓴 `%method RunTyp`이 여기에 해당합니다. TS route나 최적화하지 않는 route의 `TS_search`, 단일점 route의 `RunTyp`, 진동수 요청은 계속 접수합니다.
- 이미 계산이 진행 중인 활성 디렉터리에 대한 중복 제출은 자동으로 차단됩니다.
- `--force` 플래그를 지정하면 이전에 성공한 완료 기록이 있더라도 새로운 실행 디렉터리(`generation`)를 생성하여 재계산합니다.
- 계산 자원은 ORCA 입력 파일의 `%pal`(코어 수)과 `%maxcore`(코어당 메모리) 지시어를 최우선으로 따르며, 설정 파일은 누락된 값에 대한 기본값을 보완합니다.
- 활성 `%maxcore` 값은 프로세스당 메모리 용량을 MB 단위로 나타낸 양의 십진 정수여야 합니다. 주석과 끝의 세미콜론은 허용합니다. `%maxcore 4096`은 프로세스당 4096 MB를 요청합니다. 값이 없거나 0, `=512`, `4GB`, `4.5`, `1e4` 등으로 쓰면 원본을 변경하지 않고 제출을 거부합니다. 지시어가 없거나 주석 처리된 경우에만 설정 기본값을 사용합니다.

---

## 2. 설정 파일 탐색 순서 및 검증 규칙

설정 파일은 다음 순서로 탐색되며, 가장 먼저 발견된 유효한 설정을 채택합니다:
1. CLI 인자로 명시한 경로 (`--config PATH`)
2. 환경 변수 `ORCA_AUTO_CONFIG`
3. 사용자 홈 기본 경로 `~/orca_auto/config/orca_auto.yaml`

소스 체크아웃 경로는 탐색하지 않습니다.

> **설정 검증 원칙**:
> 유효하지 않은 매핑, 명시적 null, 알 수 없는 키(`workflow` 섹션 포함)는 기본값을 적용하기 전에 거부(fail-closed)됩니다. 전체 설정 항목 예시는 [config/orca_auto.yaml.example](../config/orca_auto.yaml.example)를 참고하세요.

실행권(admission) 상태는 항상 `<runs_root>/.admission`에 있고 한도는 `scheduler.max_active_simulations`입니다. 제거된 `scheduler.admission_root` 키는 삭제하라는 안내와 함께 거부됩니다([ADR 0007](adr/0007-one-admission-store-under-runs-root.md)). 워커는 작업 디렉터리가 자신의 `runs_root` 안에 있는 slot에 대해서만 엔진 기록을 복구하고 소유자가 죽은 slot을 제거합니다. store의 다른 기록은 그대로 두며 계속 한도에 포함됩니다([ADR 0015](adr/0015-admission-recovery-scoped-to-own-runs-root.md)).

---

## 3. 런타임 실행 및 장애 복구 정책

1. **원자적 작업 등록**: 작업 등록 응답(`status: queued`)은 입력 스냅샷 생성 및 디스크 큐 저장이 완전히 완료되었음을 의미합니다.
2. **실행 디렉터리 격리 (`generation`)**: 모든 계산은 작업 디렉터리 하위의 고유한 `generation` 디렉터리에서 격리되어 실행되므로 이전 시도와 결과가 덮어써지지 않습니다.
3. **명시적 장애 기록**: 실패한 실행은 자동으로 다시 시도하지 않으며, 명확한 진단 종료 사유를 기록합니다.
4. **자원 대기 지원**: RAM Scratch 사용 중 일시적으로 시스템 메모리가 부족한 경우, 작업을 실패시키지 않고 대기 상태(`pending`, 메타데이터 `admission_deferral_reason` 기록)로 큐에 유지합니다.
5. **발행 실패 격리**: 대기 작업의 위치 인덱스 발행이 잠겨 있거나 실패하면 해당 작업을 대기 상태로 유지하고, 준비된 다른 작업에는 가용 실행권을 할당합니다. 워커는 다음 할당 과정에서 발행을 다시 시도하며, 기록된 실패 원인은 `queue list`와 `admission_blockers`에 표시됩니다. 이 발행 차단 정보는 개별 큐 항목을 가리킵니다. 경로·generation 검증은 계속 적용하고, 큐 원본을 읽을 수 없으면 실행을 보류합니다.

6. **상태 파일 책임**: 루트의 `job_state.json`은 현재 실행 제어와 부모의 알림 처리에 쓰고, generation의 `job_state.json`은 결과 검증에 필요한 실행 근거를 기록합니다. 상태 저장 계층은 바뀐 generation 근거를 먼저 저장한 뒤 루트를 갱신합니다. 알림만 바뀌거나 같은 상태를 다시 저장하면 generation의 바이트와 갱신 시각을 유지합니다. 과거 알림 표식은 계속 읽습니다. 루트 갱신이 실패하면 먼저 저장된 generation을 보존하고 오류를 알리며, 같은 실행 상태의 재저장으로 그 근거를 덮어쓰지 않습니다. `job_state.json`에 기록되는 `queue_generation`은 큐 generation 식별의 불투명한 해시이며 같은 메이저 버전 안에서만 비교할 수 있습니다.

7. **종료 처리 책임**: 부모는 자식·엔진 종료를 확인하고 실제 실행의 종료 근거를 준비한 뒤 실행권을 반환합니다. 종료 코드가 0이어도 해당 작업의 종료 상태가 필요합니다. 인덱스 발행과 복구 표식 제거는 실행 슬롯 없이 재시도할 수 있으며 워커 재시작 후에도 이어집니다. 디스크의 표식은 발행이 끝날 때까지 같은 폴더의 다음 제출을 보류하고, 준비된 다른 작업은 진행할 수 있습니다. 상태 확정이나 슬롯 반환이 실패하면 감독 중인 작업의 재시도 책임을 유지합니다. 알림 전달은 best-effort 방식입니다. 실행 디렉터리에 종료 결과를 저장한 뒤 작업 루트 갱신에 실패하면 워커는 해당 실행과 큐 항목의 식별 정보를 검증한 후 저장된 결과를 복구합니다. 상태 저장과 보고서 작성 사이에 중단됐다면 검증된 실행에 한해 누락된 `machine.json`을 생성합니다. 이미 발행한 종료 보고서와 무관한 과거 실행은 그대로 둡니다.

8. **참고용 알림의 책임**: 부모는 새 제출의 디스크 큐 항목에서 위치 기록 발행 후 제출 알림 전송권을 확보합니다. 자식은 시도 상태를 저장한 뒤 캡처한 시작 알림을 별도로 전달합니다. 동시 전송 수가 제한된 백그라운드 전송은 발행 완료나 계산 시작을 기다리게 하지 않습니다. 전송권 기록·전송 실패와 프로세스 종료로 메시지가 유실될 수 있습니다. 과거 항목을 소급 전송하지 않으며 알림 전송은 실행 근거를 변경하지 않습니다. 메시지는 선택한 `messenger.provider`로만 갑니다. 기본값은 Discord이고, 10.0.0부터 Slack을 선택할 수 있습니다([ADR 0016](adr/0016-slack-notification-provider.md)). 선택한 제공자의 설정이 불완전하면 아무것도 보내지 않습니다.

9. **종료 발행 대기 표시**: 종료 복구 표시가 남으면 실행 종료 상태를 유지하고 상세에 `result publication pending`을 표시합니다. 메타데이터의 `publication_blocked_scope=orca_terminal_publication`, `publication_owner=orca_queue_worker`, 사유·다음 조치로 책임을 설명합니다. 해당 폴더의 제한은 상태 필터와 페이지 범위 밖에서도 `admission_blockers`에 남으며, 실행 슬롯 점유를 뜻하지 않습니다.

---

자동 복구 궤도 주입은 직전 generation의 마지막으로 인식한 단계 경계 뒤에 GUESS 완료 근거가 있어야 합니다. 명시적 재사용·새 초기 추정·AutoStart 해제·상태 제어는 보존하며, 모호한 SCF 정책에서는 자동 주입을 생략합니다. 선택적 근거가 없거나 부적격이면 기존 기하 복구 정책을 따르고 새 복구 메타데이터의 `checkpoint_decision`에 이유를 기록합니다. 이는 GBW 유효성 검증이 아닌 재사용 적격성 근거입니다. 의존 파일 모드는 0400을 유지하며 이전 generation과 이미 바인딩된 입력을 보존합니다([ADR 0020](adr/0020-recovery-orbital-eligibility-and-guess-intent.md)).

ORCA 6.1.1에서 인식한 최종 에너지 평가·수치 진동수·변위 기하의 기울기 계산·IRC 시작은 이전 GUESS 근거를 무효화합니다. 출력 축소 안내도 같은 경계이며, 재사용하려면 캡처한 출력의 마지막 경계 뒤에 새 GUESS 완료 근거가 있어야 합니다. 별도 `.lastscf` 내용이나 축약된 IRC 수렴 요약은 이 근거를 대신하지 않습니다.

실행 스냅샷 버전 4의 MOInp는 엔진 실행 시점의 전용 사본을 사용합니다. 바인딩된 `.inp`는 `orca_auto_moinp_<bound-dependency-basename>`을 가리키며 불변 의존 파일은 원래 basename·바이트·식별자와 0400 모드를 유지합니다. 러너는 실행 직전에 별도 inode의 단일 링크 0600 사본을 만듭니다. RAM scratch를 켜면 scratch에, 끄면 같은 generation에 만듭니다. 기존 대상과 symlink·hardlink 별칭은 거부하며 `orca_auto_moinp_` 접두사는 엔진 사본용으로 예약합니다. Scratch 용량에는 추가 사본도 포함하고, 발행은 불변 입력을 별도로 검증한 뒤 엔진이 변경한 사본을 기존 임시 파일 필터를 따르는 런타임 산출물로 처리합니다. 최상위·SCF 블록의 명시적 MOInp와 자동 복구 seed 모두에 적용하며 초기 추정 정책·방법·기하·전자 상태는 변경하지 않습니다. 과거 버전의 대기 스냅샷은 명시적으로 재제출해야 하며 과거 영수증은 보존합니다([ADR 0021](adr/0021-private-engine-moinp-copies.md), [업그레이드 절차](RELEASE.md)).

## 4. 구조화된 관측 결과 (`machine.json`) 스키마

계산이 완료되면 해당 generation 디렉터리에 구조화 데이터 파일 `machine.json`이 생성됩니다:

- **메타데이터 래퍼 (Envelope)**: 공통 규격인 `factory/machine-observation` v1 메타데이터 스키마(Envelope)를 준수합니다.
- **내장 validator**: 패키지는 `orca_auto.machine_contracts`를 포함합니다. `dhsohn/machine-contracts` `bc252035d01edddf1314e6641689c6d5cb88af92`의 v1 엔벨로프와 `chemistry/results-bundle` v1 스키마를 바이트 그대로 MIT 고지·출처와 함께 담고, ORCA_auto 경로용 validator를 제공합니다. `validate_machine_path`는 엔벨로프, 경로, 페이로드와 사용 가능한 모든 산출물의 바이트 수·SHA-256을 확인하며 과학적 타당성은 판정하지 않습니다. 선택 extra `validation`(`pip install 'orca_auto[validation]'`, `jsonschema` 추가)이 필요하고, 계산 실행에는 필요 없습니다. 없으면 통과시키지 않고 `ImportError`를 냅니다([ADR 0014](adr/0014-source-owned-machine-observation-validator.md)).
- **오퍼레이션 및 페이로드**: `chemistry/orca-run` 작업 식별자와 `chemistry/results-bundle` v1 페이로드를 포함합니다.
- **입력 출처**: 접수 당시 원본 식별 정보가 기록되어 있으면 `payload.data.results.execution_provenance_artifact`가 필수 artifact인 `execution-provenance`를 참조합니다(`execution_provenance.json`, `application/json`). 이 파일은 접수 당시 원본 입력·참조 파일, 실행 입력과 복사본, 확정된 자원 요청, 실행 파일, 장애 복구 시 이전 실행의 식별 정보를 보존합니다. `artifacts.input`은 실행용 `.inp`를 가리키며, 자원 지시어 보완과 참조 경로 변경으로 원본과 다를 수 있습니다. 출처 파일은 식별 정보 기록이며 원본 파일 내용의 보관본은 아닙니다. 이 파일 이름은 예약되어 있으므로 같은 이름의 참조 입력 파일은 실행 전에 거부합니다. 영수증은 원본 경로를 다시 열지 않고 어느 읽는 쪽이든 검증할 수 있고, generation 상태와의 일치는 릴리스 smoke가 확인합니다. 이 근거가 없는 과거 보고서는 그대로 읽을 수 있고 정보를 소급해서 채우지 않습니다. 종료 결과 발행·재처리도 당시 출처를 덮어쓰지 않습니다.
- **결과 검증**: 완료에는 정상 종료, 미해결 오류 부재, 유한한 최종 에너지(SCF 미수렴 주석이 붙은 에너지는 `null`)와 함께 아래 과학적 근거와 호환성 절의 Opt/TS 수렴 및 Freq 근거가 필요합니다.
- **도구의 역할 및 범위**: ORCA_auto는 계산 런타임 실행 제어와 구조화된 데이터 추출을 맡으며, 화학적 입력 구성과 결과 해석은 사용자가 수행합니다.

---

## 5. 워크플로우 미지원

- **독립 ORCA 작업만 지원**: conformer 탐색 오케스트레이션, scaffold, 내장 xTB/CREST 엔진은 7.0에서 제거되었습니다([7.0 업그레이드 가이드](RELEASE.md#upgrading-to-70)).
- **남은 워크플로우 파일은 의미가 없음**: `flow.yaml`이나 `workflow.json`이 있는 디렉터리와 그 하위 디렉터리는 `run-dir`, 워커, `queue cancel`, `queue list clear`, 정리 작업, `index rebuild`에서 일반 디렉터리로 취급합니다. 큐 항목 메타데이터의 `workflow_id`는 무시하며, `workflow_id`가 있는 `admission_slots.json` 항목은 손상된 기록으로 거부합니다([ADR 0005](adr/0005-remove-retired-workflow-support.md)).

## 과학적 근거와 호환성

주파수 요청에는 route 키워드뿐 아니라 `%freq` 블록의 `AnFreq true` 또는 `NumFreq true`도 포함됩니다.

NEB-TS의 `machine.json`, HTML 보고서, SI 블록은 최종 TS 최적화 수렴 뒤에 출력된 진동수만 최종 구조의 근거로 사용합니다. 모드 번호는 0 이외의 값에서 시작할 수 있습니다. 번호가 중간에 빠지거나 중복되거나 역순이면 해당 진동수 섹션을 무효로 처리합니다. 번호의 연속성만으로는 첫 행과 마지막 행의 누락 여부까지 확인할 수 없습니다.

완료에는 정상 종료, 미해결 오류 부재, 유한한 최종 단일점 에너지가 필요하며, Opt/TS는 마지막 최적화 수렴 판정, 요청한 Freq는 최종 진동수 섹션을 추가로 요구합니다. 나중의 명시적 SCF 수렴은 앞선 SCF 실패를 해소하며, 근거 누락은 incomplete 분석과 failed 실행으로 남고 자동 재시도하지 않습니다. 진동수 근거는 마지막 `VIBRATIONAL FREQUENCIES` 섹션으로 판정합니다. 지원하는 값이 하나도 없거나 어느 줄이든 유한 소수 없이 `cm**-1`을 출력하면(`NaN cm**-1`, `Inf cm**-1` 등) 잘라 쓰거나 앞선 섹션으로 대체하지 않고 섹션 전체를 버립니다. 이 경우 `frequency_evidence_missing`으로 실패하며(분석 incomplete, machine science `unknown`, handoff 차단, `lifecycle.outcome: "failed"`), 기록된 상태가 `completed`인데 science가 `unknown`인 관측만 `lifecycle.outcome`이 `uncertain`입니다.

10.0([ADR 0012](adr/0012-positive-scientific-completion-evidence.md))부터 정상 종료만 하고 필수 근거가 없는 실행은 9.0.x의 `completed` 대신 `failed`로 기록됩니다. `completed`만 읽는 소비자는 더 적은 실행을 받게 되고 실패 재제출 스크립트는 근거 누락 실패도 보게 되지만, ORCA_auto는 이를 자동 재시도하지 않으며 이전 버전에서 끝난 실행도 재분류하지 않습니다.

10.1([업그레이드 안내](RELEASE.md#upgrading-to-101))에서는 앞선 섹션이나 잘린 섹션으로도 완료될 수 있던 10.0.0 동작을 위의 마지막 진동수 섹션 규칙(`frequency_evidence_missing` 실패)으로 바로잡고 `payload.data.results.report_generation` 키를 추가했습니다. 10.0.x에서 끝난 실행은 재분류하지 않습니다.

`payload.data.results.science`는 공통 v1 엔벨로프를 바꾸지 않고 `status`(`verified`/`unknown`/`failed`), `reason`, `energy_hartree`, `scf_converged`, `optimization_converged`, `frequencies_available`, `imaginary_frequency_count`, `geometry_scope`, `stationary_point`, `output_artifact`와 에너지·SCF·최적화의 1-based `evidence_lines`를 담습니다. 측정하지 않은 값은 `null`이며(진동수 섹션이 없을 때 `imaginary_frequency_count` 포함), 분석한 바이트는 입력·출력 artifact 영수증과 일치해야 합니다. 실패 실행은 `verified` science를 게시할 수 없고 과학 근거가 부족하면 성공 handoff를 차단합니다. HTML 보고서(`human-report`)와 SI 블록(`supporting-information`)은 선택 artifact(`required: false`)로 delivery나 handoff에 영향을 주지 않으며, 해당 보고서가 없는 작업 종류는 receipt를 생략합니다. 해당되는 선택 보고서를 첫 terminal 발행에서 만들거나 쓰지 못하면 receipt를 생략하고 `payload.data.results.report_generation`에 두 선택 artifact ID를 `produced`, `not-applicable`, `generation-failed`로 기록합니다(실패 시에만 포함하며 오류 상세는 담지 않음, 이전 관측 소급 없음; 10.1.0부터).

`minimum`은 제약 없는 전체 Opt와 허수 진동수 0개, `first_order_saddle`은 제약 없는 TS 최적화와 허수 진동수 1개를 요구합니다. 이는 국소 조화 근거일 뿐 전역 안정성의 보장이 아니며, 제약 구조·SP 단독·경로 계산의 정류점은 `unverified`입니다. 제약된 TS 탐색은 TS 완료 조건, 연산 종류만 나타내는 TS 보고서 제목, TS SI 레코드를 유지하되 `geometry_scope`를 `partial`로 두고 HTML 보고서와 SI 블록에 `"constrained TS search: first-order saddle unverified"`를 표시합니다(10.1.0부터).

IRC 근거는 드라이버·경로 요약의 존재만 확인하며 전체 경로 수렴이나 끝점을 보증하지 않습니다. HTML 보고서의 `"IRC path found"` 배지, 설정, 반복, 경로 프로필은 최종 출력의 실행 줄에서만 추출하며 입력 echo, 주석, 다른 attempt 출력은 제외합니다(10.1.0부터). MD, NEB, compound/multi-job 출력은 완전한 과학적 검증 대상이 아니며, `unknown` 값을 `0`이나 `true`로 해석하면 안 됩니다.

과거 terminal 관측은 불변이며 `science`가 없을 수 있으므로 소비자는 필드 존재와 검증 상태를 직접 확인해야 합니다. 공개 JSON 변경은 추가 방식으로 이루어지며, 필드 제거와 의미 변경에는 ADR·마이그레이션 안내·메이저 릴리스가 필요합니다. 패키지 분류는 Beta이고 실제 엔진 acceptance 범위는 ORCA 6.1.1뿐입니다. 원자와 정상 모드의 대응도 더미·고스트·임베딩 원자나 수치·부분 Hessian이 없는 지원 ORCA 6.1.1 출력에서만 확인되었습니다.

최적화 없이 `EnGrad`(별칭 `EnergyGrad`)를 요청한 입력은 작업 유형 `other`로 분류합니다. HTML 보고서는 `EnGrad`로 표시하고 에너지만 요약하며, 기울기 값과 산출 완전성은 검증하지 않으므로 `completed`는 위의 에너지·정상 종료 검사 통과만 뜻합니다.
