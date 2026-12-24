# Claude Code와 Codex CLI를 위한 시작 가이드

이 가이드는 Claude Code나 Codex CLI로 바이브코딩을 하고 있지만 MCP와
프록시는 처음인 사용자를 위한 안내서입니다. 목표는 10분 안에
memtomem-stm을 설치하고, MCP 도구 하나를 STM 경유로 호출한 뒤, 그 호출이
기록됐는지 확인하는 것입니다.

STM의 세션 간 LTM surfacing은 선택 기능입니다. memtomem LTM 서버가 없어도
프록시, 응답 압축, 캐시는 사용할 수 있으며 Claude Code와 Codex의 내장
memory 설정도 바뀌지 않습니다.

## 30초 적합성 확인

memtomem-stm은 **MCP로 호출되는 도구** 앞에 놓는 프록시입니다. 이미
filesystem, GitHub, 데이터베이스, 브라우저 같은 MCP 서버를 사용한다면
가장 쉽게 효과를 확인할 수 있습니다.

```mermaid
flowchart LR
    Agent["Claude Code / Codex CLI"] -->|MCP 도구| STM["memtomem-stm"]
    STM -->|압축 · 캐시| Upstream["filesystem / GitHub / 기타 MCP"]
    Agent -->|내장 Read · Bash · apply_patch| Native["클라이언트 내부 실행"]
    Native -. 선택 사항 .-> Hook["mms hook · LTM 문맥 주입/지표"]
```

내장 `Read`, `Bash`, `apply_patch` 같은 도구는 기본 프록시 경로를
우회합니다. native hook은 일부 내장 도구 이벤트를 관찰하지만 프록시를
대체하지 않으며, 캐시나 upstream 재시도를 추가하지 않습니다.

## 1. 준비하고 설치하기

이 문서는 macOS/Linux/WSL의 Bash·Zsh와 Windows 11 PowerShell을 지원합니다.
Windows와 WSL은 홈 디렉터리와 MCP 등록이 서로 다른 별도 환경입니다.
클라이언트, Python, STM을 한쪽 환경에 맞춰 설치하세요.

- Python 3.12 이상
- Claude Code 또는 Codex CLI
- `uv` 권장
- 아래 filesystem 데모를 쓸 경우 Node.js와 `npx`

```bash
python --version
uv tool install memtomem-stm
mms --version
```

설치 직후 `mms try`를 실행하면 임시 환경에서 같은 이슈를 원본과 압축본으로
읽습니다. 최종 결정과 근거 문장을 확인하는 데 필요한 전체 문자 수와 추가 호출
횟수를 비교할 수 있습니다(이 수치는 메모리 주입을 끈 상태입니다). 이 비교는 스레드를
`selective` 압축과 2,000자 설정 예산으로 읽은 결과이고, `mms try`가 그 설정을 함께
출력합니다. 직접 추가한 서버는 `auto` 압축으로 시작하며 예산은 설정에 따릅니다.
`--lang ko` 프리셋이 기록하는 값은
[설정 문서](../configuration.md#bootstrap-shortcut-mms-init---lang-ko)에 있습니다. 이어서 주입을 켜고
같은 이슈를 한 번 더 읽어, 번들된 예시 메모리가 응답에 붙는 것을 보여 줍니다. 예시
저장소는 항상 같은 메모리 하나를 돌려주며, 내 메모리를 쓰려면 memtomem LTM 서버를
연결해야 합니다. 내 MCP에서 시도할 때는 `mms add --import`로 서버
하나를 선택하고, 안내된 질문으로 조회한 뒤 `mms stats --week --source mcp`에서
해당 도구의 호출 수를 확인하세요. Codex TOML에만 있는 stdio 서버는
[프로젝트 경유 등록 절차](project-scoped-mcps.md)를 사용합니다.

PowerShell에서 `python`이나 `pip`가 보이지 않으면 `py --version`과
`py -m pip install memtomem-stm`을 사용합니다.

`mms`, `memtomem-stm`, `memtomem-stm-proxy`는 같은 패키지의 진입점입니다.
사람이 실행하는 관리 명령은 짧은 `mms`를 사용하고, MCP 클라이언트에는
서버 명령인 `memtomem-stm`을 등록합니다.

기존 설치를 업그레이드할 때는 등록부터 교체하지 말고, 먼저
[CHANGELOG의 Upgrade notes](../../CHANGELOG.md)를 읽습니다. daemon 프로토콜이
바뀐다는 안내가 있으면 업그레이드 **전에** MCP 호스트를 종료하고 이전 빌드로
`mms daemon stop`을 실행하세요. 새 빌드는 이전 빌드가 띄운 daemon을 찾지
못합니다. 전체 순서는 [Upgrading](operations.md#upgrading)에 있습니다. 그다음
아래 순서로 확인합니다.

```bash
uv tool upgrade memtomem-stm
mms version
mms doctor
```

`pip` 설치였다면 `python -m pip install --upgrade memtomem-stm`을 사용합니다.
기존 MCP 등록은 유지되며 의도적으로 갱신할 때만 `--replace-registration`을
사용합니다.

## 2. STM이 감쌀 MCP 서버 정하기

처음 설정할 때는 원본 MCP 등록을 바로 지우지 마세요. 먼저 STM 경유
도구가 정상 동작하는지 확인한 뒤 정리하는 편이 안전합니다.

처음에는 네트워크나 Node.js가 필요 없는 내장 읽기 전용 데모로 성공
경로부터 확인할 수 있습니다.

```bash
mms init --demo --lang ko --client auto
mms doctor
```

실제 upstream을 바로 설정하려면 `mms init --lang ko --client auto`를
실행합니다.

`--lang ko`는 한국어 콘텐츠에 맞춘 토큰 예산을 기록합니다. 마법사가
기존 Claude Code MCP를 찾으면 하나를 선택할 수 있습니다. 새 데모를 직접
입력하려면 다음 값을 사용하고 `/절대/경로/프로젝트`를 실제 프로젝트
경로로 바꾸세요.

| 항목 | 예시 값 |
|---|---|
| 이름 | `filesystem` |
| prefix | `fs` |
| transport | `stdio` |
| command | `npx` |
| args | `-y @modelcontextprotocol/server-filesystem /절대/경로/프로젝트` |

prefix는 공개 도구 이름이 됩니다. 예를 들어 `fs`를 사용하면
`fs__read_file` 같은 도구가 만들어집니다.

마법사 대신 filesystem을 직접 등록하려면 다음 명령을 실행합니다.

```bash
mms add filesystem \
  --command npx \
  --args "-y @modelcontextprotocol/server-filesystem /절대/경로/프로젝트" \
  --prefix fs
mms register --client auto
```

PowerShell에서는 실제 Windows 경로로 바꿔 한 줄로 실행합니다.

```powershell
mms add filesystem --command npx --args "-y @modelcontextprotocol/server-filesystem C:\Users\you\project" --prefix fs
mms register --client auto
```

> Codex CLI: `mms import --from codex`는 `CODEX_HOME`(기본 `~/.codex`)의 기존 MCP를 탐색합니다.
> project 설정으로서 현재 디렉터리의 `.codex/config.toml`은 사용자 Codex 설정이 그 디렉터리의 실제 경로를
> `trust_level = "trusted"`로 표시한 경우에만 읽습니다. `mms import --from codex`는
> 미리보기이고, `--apply`를 붙여야 `~/.mms/registry.toml`에 씁니다. project 파일에서
> 발견한 새 항목을 적용하려면 `--allow-project-configs`도 필요합니다. 이 명령은 별도
> 프로젝트 레지스트리 기능이며, `~/.memtomem/stm_proxy.json`에 upstream을 추가하지
> 않습니다. 또한 Codex local memory의 기본 경로인 `~/.codex/memories/`를 색인하는
> 명령도 아닙니다.

이미 `~/.memtomem/stm_proxy.json`이 있다면 다음처럼 등록 단계를 이어갑니다.

```bash
mms init --resume --client auto
mms status
mms list
mms add --help
```

## 3. Claude Code에 연결하기

초기 설정을 끝낸 뒤 다음 명령으로 STM을 사용자 범위에 등록합니다.

```bash
mms register --client claude
claude mcp get memtomem-stm
```

수동으로 등록하려면 같은 동작을 다음처럼 실행할 수 있습니다.

```bash
claude mcp add memtomem-stm -s user -- memtomem-stm
```

Claude Code를 새로 시작하고 `/mcp`를 열어 `memtomem-stm`이 연결됐는지
확인합니다.

## 4. Codex CLI에 연결하기

Codex도 같은 등록 명령으로 연결할 수 있습니다.

```bash
mms register --client codex
codex mcp get memtomem-stm
codex mcp list
```

Codex를 새로 시작하고 `/mcp`에서 `memtomem-stm`과 그 하위 도구를
확인합니다. 같은 이름이 이미 등록돼 있다면 먼저 `codex mcp get
memtomem-stm`으로 현재 값을 확인하고, 의도적으로 교체할 때만 기존
등록을 제거하세요.

## 5. 첫 proxied tool 호출하기

클라이언트를 열기 전 터미널에서 설정 상태를 확인합니다.

```bash
mms doctor
```

`mms doctor`가 종료 코드 0이면 사용할 수 있는 상태입니다. WARN은 허용됩니다.
특히 `ltm server` WARN은 STM의 proactive LTM surfacing에만 해당합니다. 보통은
surfacing을 사용할 수 없다는 뜻이고, 행에 doctor가 데몬에 닿지 못했다고
적혀 있으면 doctor의 설정으로는 확인하지 못했다는 뜻입니다. 프록시, 압축,
캐시는 계속 동작하고 Claude Code/Codex 자체 memory는 영향을 받지 않습니다.

내장 데모를 선택했다면 Claude Code 또는 Codex CLI에 먼저 다음처럼
요청합니다.

```text
memtomem-stm의 demo__demo_search MCP 도구로 "cache"를 검색하고 결과를 요약해줘.
```

이어서 `mms try`가 읽던 이슈 스레드를 클라이언트에서 읽어 볼 수 있습니다.

```text
memtomem-stm의 demo__demo_issue_thread MCP 도구로 이슈 스레드를 읽고, 최종 결정을 알려줘.
```

STM은 스레드 전체 대신 목차를 돌려줍니다. 에이전트가 `stm_proxy_select_chunks`로
`Final decision` 섹션을 다시 요청하면 답이 완성됩니다. 어떤 섹션을 요청할지는
에이전트가 정하므로, 실제로 요청한 섹션은 클라이언트에 표시되는 도구 인자에서
확인하세요.

filesystem을 별도로 등록한 경우에만 다음 요청을 사용합니다.

```text
내장 Read 대신 memtomem-stm의 fs__read_file MCP 도구를 사용해서
README.md의 첫 40줄을 읽고 핵심을 세 문장으로 정리해줘.
```

STM이 MCP wire에 공개하는 이름은 `demo__demo_search`나
`fs__read_file`입니다. 클라이언트 UI는 같은 도구를
`mcp__memtomem-stm__demo__demo_search` 또는
`mcp__memtomem-stm__fs__read_file`처럼 표시할 수도 있습니다. 앞의
`mcp__<client-server>__` 부분은 일부 클라이언트가 표시할 때 붙이는
namespace입니다.

호출 뒤에는 durable 지표를 확인합니다.

```bash
mms stats --source mcp
```

이슈 스레드를 읽었다면 `mms stats --week --source mcp`도 확인합니다. 보고 구간(오늘과
그 앞 6일, UTC 날짜 기준)에 이 도구의 다른 호출이 없고, 한 번 읽은 뒤 후속 요청이 한 번
성공했다면 다음 줄이 나옵니다.

```text
demo / demo_issue_thread: 1 calls, 8,810 initial text chars saved, 0 upstream calls avoided, 0 read_more, 1 select_chunks
```

`8,810`은 압축이 첫 응답에서 덜어 낸 글자 수이고, STM이 그 응답에 메모리를 붙여도
바뀌지 않습니다. `1 select_chunks`는 후속 요청이 한 번 성공했다는 뜻이고, 어떤 섹션을
요청했는지는 알려 주지 않습니다. 구간 안에 이전 호출이 있다면 요청 전후의 줄을
비교하세요. 두 보고의 날짜 구간이 같고(각 보고의 첫 줄에 나옵니다), 두 줄 모두 숫자가
나오며, 그 사이에 이 도구를 다른 곳에서 호출하지 않았다면 호출 수는 1, 절감 글자 수는
8,810, `select_chunks`는 1 늘어납니다.

다음 네 가지가 모두 맞으면 첫 설정이 끝났습니다.

- `mms doctor`가 종료 코드 0이다.
- 클라이언트의 `/mcp`에 `memtomem-stm`이 보인다.
- `demo__...` 또는 별도로 등록한 `fs__...` proxied alias로 도구를 호출했다.
- `mms stats --source mcp`에 해당 MCP 호출이 기록됐다.

## 6. 검증 후 원본 MCP 정리하기

기존 MCP와 STM 경유 MCP가 동시에 등록돼 있으면 도구가 두 벌 보이고,
에이전트가 직접 경로를 선택해 STM을 우회할 수 있습니다. 먼저 정리 대상을
미리 본 뒤 적용합니다.

```bash
mms prune --all --dry-run
mms prune --all
```

가져온 서버를 원래 호스트로 복원하고 STM에서 제거하려면 `mms eject`를
사용합니다. 먼저 `mms eject <name> --dry-run`으로 계획을 확인하세요.

## 7. 선택 기능: 내장 도구 hook

hook 설치는 기본이 preview입니다. 출력 내용을 확인한 뒤 `--apply`를
붙여 실제 설정 파일에 기록합니다. 기존 파일이 있으면 `.bak` 백업이
생성됩니다.

```bash
# Claude Code
mms hook install --host claude
mms hook install --host claude --apply

# Codex CLI
mms hook install --host codex
mms hook install --host codex --apply
```

- Claude Code는 재시작 후 LTM 문맥 주입을 받을 수 있고, Bash 출력 교체는
  별도 opt-in 기능입니다. 출력 교체에는 Claude Code 2.1.121 이상이
  필요하고, hook 명령에 `--host claude`가 있어야 합니다
  (`mms hook install --host claude --apply`가 이 명령을 씁니다). `--host`
  없는 `mms hook`은 출력을 교체하지 않으며, 압축이 시도됐을 Bash 호출에서는
  그 사실을 `systemMessage`로 알립니다.
- Codex CLI는 설치 후 `/hooks`에서 hook을 승인해야 합니다. STM의 Codex
  어댑터는 출력 교체를 지원하지 않으며, 실제 surfacing 대상은 read-like
  allowlist에 들어가는 `Bash` 호출입니다. Codex의 공식 PostToolUse 계약은
  `additionalContext`를 developer context로 전달합니다. `apply_patch`는 STM
  hook 지표에는 기록될 수 있지만 surfacing 대상은 아닙니다.
- Claude Code의 `--bare`는 hook, MCP, auto memory를 로드하지 않고,
  `--safe-mode`도 hook과 MCP를 비활성화합니다. 이 모드에서는 설치 상태가
  정상이어도 STM hook/MCP가 실행되지 않습니다.
- LTM 서버가 없다면 hook은 durable memory를 만들거나 STM LTM 문맥을
  주입하지 않습니다. hook 지표는 `mms stats --source hook`에서 확인합니다.

자세한 기능표와 제거 방법은 [Native PostToolUse Hooks](native-hooks.md)를
참고하세요.

## 8. 선택 기능: 세션 간 기억

Claude Code auto memory와 Codex local memories는 각 클라이언트가 관리합니다.
memtomem Core는 durable LTM 저장소이고, STM은 그 Core를 검색해 관련 문맥을
도구 응답에 주입합니다. MCP 등록, `mms hook`, `mms import --from codex`만으로
클라이언트 memory가 Core에 자동 색인되지는 않으며 STM도 도구 응답을
자동으로 durable memory로 저장하지 않습니다.

먼저 [Proactive Memory Surfacing의 memory 계층 비교](../surfacing.md#which-memory-layer-does-what)에서
기본 경로, 활성화 방식, 선택적 read-only ingest를 확인하세요. 재현 가능한
전체 예제는 [Resume a project with reviewed memory](reviewed-memory-resume.md)를
따라가면 됩니다.

## 9. 선택 기능: Toolgraph 정책 gateway

여러 MCP 서버의 권한과 데이터 흐름을 검토한 뒤 STM에서 실제 호출 정책으로
적용하려면 [Toolgraph Policy Gateway](toolgraph-policy-gateway.md)를 참고하세요.
처음에는 `review`로 도구를 유지하면서 would-block 판정을 확인하고, 번들과
upstream 이름이 안정된 뒤 `strict`로 전환하는 흐름을 권장합니다.

## 문제 해결

| 증상 | 확인할 것 |
|---|---|
| `mms init`이 기존 설정 때문에 중단됨 | `mms init --resume --client auto`로 등록 단계를 이어가거나 `mms add` 사용 |
| `/mcp`에 STM이 없음 | 호스트 등록 명령 재확인, 클라이언트 재시작, `mms doctor` 실행 |
| STM은 보이지만 `fs__...`가 없음 | `mms list`, `mms health --names`, upstream command/args 확인 |
| `ltm server` WARN | 프록시에는 문제 없음; 기억 기능이 필요할 때만 LTM 설정 |
| 같은 도구가 두 벌 보임 | `mms prune --all --dry-run`으로 직접 등록 중복 확인 |
| hook이 실행되지 않음 | `mms daemon status`, 설정 파일, Codex `/hooks` 승인, Claude `--bare`/`--safe-mode` 여부 확인 |

운영 진단 순서와 안전한 변경 방법은
[Operations and Troubleshooting](operations.md)을 참고하세요.
