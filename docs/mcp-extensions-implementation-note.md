# MCP 확장 개요 및 구현 검토 노트 (Skills over MCP · Tasks · Elicitation · File Uploads)

## 1. 한눈에 보는 변화 요약
기존 [Model Context Protocol (MCP)](https://modelcontextprotocol.io/introduction)이 주로 **도구(Tools)**와 **리소스(Resources)**를 연결하는 역할에 가까웠다면, [MCP servers can now ship skills, run tasks, and more with Claude](https://claude.com/ko/resources/articles/skills-over-mcp-tasks-and-more) 업데이트 이후 MCP 서버는 **도메인 노하우(Skills)**, **비동기 장시간 작업(Tasks)**, **중간 사용자 확인·입력(Elicitation)**, **파일 전달(File Uploads)**까지 함께 다루는 확장된 실행 단위로 진화하고 있습니다.

- **Skills over MCP** (`io.modelcontextprotocol/skills`): 서버가 `SKILL.md`와 부가 자료를 패키징해 배포하고, 클라이언트가 필요할 때만 불러와 컨텍스트 소모를 줄입니다.
- **Tasks** (`io.modelcontextprotocol/tasks`): 오래 걸리는 작업이나 에이전트 루프를 동기 응답으로 붙잡지 않고 작업 핸들(`taskId`)을 돌려준 뒤 상태 조회·재연결·결과 회수·취소를 관리합니다.
- **Elicitation**: 결제, 삭제, 외부 인증처럼 사람의 승인이나 입력이 필요한 시점에 흐름을 멈추고 폼이나 외부 URL로 응답(`accept` / `decline` / `cancel`)을 받습니다.
- **File Uploads** (`io.modelcontextprotocol/files`): PDF, 스프레드시트, 이미지 같은 파일을 컨텍스트 창에 텍스트/데이터로 과도하게 태우지 않고 서버로 주고받습니다.

---

## 2. 왜 이렇게 확장되었나?
프로덕션 환경에서 에이전트를 운영할 때 드러난 한계를 풀기 위한 흐름입니다.

1. **도구와 워크플로우 지식의 분리 문제**: 툴 목록만 있고 조합·실행 규칙이 없으면 프롬프트나 별도 설정에 의존해야 하므로, 스킬을 서버와 함께 배포하도록 확장했습니다.
2. **동기 호출 병목**: 장시간 작업이 응답을 끝낼 때까지 메인 모델이 기다리면 전체 흐름이 막히므로, 작업을 서버 쪽 비동기 태스크로 위임합니다.
3. **권한 및 안전 제어 필요**: 자율 실행이 늘어나면서 위험한 행동 직전에 인간 개입(Human-in-the-loop)을 끼워 넣는 표준 규약이 필요해졌습니다.
4. **컨텍스트 윈도우 낭비**: 많은 도구의 스펙이나 대용량 파일을 매번 컨텍스트에 올리는 비용과 성능 저하를 줄이기 위한 구조가 더해졌습니다.

---

## 3. "MCP 묶은 에이전트"와의 차이점
기능적으로는 멀티 에이전트 오케스트레이션(호스트 에이전트 ↔ 서브 에이전트)과 비슷한 역할을 하지만, **개방형 표준 규약**, **서버 단위 캡슐화**, **동적 컨텍스트 로드**, **프로토콜 차원의 인간 개입/파일·UI 연계**를 지향한다는 점이 다릅니다.

반면 한 서버에 스킬·도구·비동기 작업·승인 흐름을 무작정 다 몰아넣으면 책임 경계와 권한·디버깅이 복잡해질 수 있으므로, **도메인별 서버 분리**와 **위험 작업의 명확한 분리**가 중요합니다.

---

## 4. 구현 계획 관점의 현실 체크

### 문서만 보고 바로 착수하기 쉬운 부분
- [MCP를 통해 Claude Code를 도구에 연결하기](https://code.claude.com/docs/ko/mcp) 기준의 연결 방식(`streamable-http` / `http`, `stdio`, `sse` 폴백, `ws` 제한), 스코프/환경변수(`CLAUDE_PROJECT_DIR`, `roots/list`), 종료 시그널 및 디버깅 상태 확인 절차는 비교적 명확합니다.

### 문서만으로는 추가 확인·선행 작업이 필요한 부분
- **File Uploads and Downloads** ([Support file uploads and downloads](https://claude.com/docs/connectors/building/files)):
  - 베타 단계이며 breaking change가 예상됩니다.
  - [Connectors Directory](https://claude.com/docs/connectors/directory) 등록, 고정 서버 URL 또는 [Multiple URLs](https://claude.com/docs/connectors/building/authentication#servers-with-per-customer-urls) 사용(URL 패턴 불가), [MCP revision 2026-07-28](https://modelcontextprotocol.io/specification/2026-07-28) Streamable HTTP 지원, 호환 SDK 버전([SDK support for file transfers](https://claude.com/docs/connectors/building/files?open_in_browser=1&utm_source=chatgpt.com#sdk-support-for-file-transfers) 참조, `@modelcontextprotocol/sdk` `1.32.2`는 업로드/다운로드 미지원) 확인이 필요합니다.
  - 스토리지 호스트는 [Request approval for your hosts](https://claude.com/docs/connectors/building/files?open_in_browser=1&utm_source=chatgpt.com#request-approval-for-your-hosts) 절차를 거쳐 Anthropic 승인을 받아야 하며, Team/Enterprise 환경에서는 [Organization settings > Connectors](https://claude.ai/admin-settings/connectors) 토글 및 HIPAA·ZDR·CMEK·IP allowlist·US 외 기본 워크스페이스 등 비지원 조건도 확인해야 합니다.
- **Skills / Tasks / Elicitation 세부 구현**:
  - 개념과 목적은 뚜렷하지만, 상태 저장소 설계, 만료/취소(`decline` / `cancel`) 시 부작용 차단, 권한/테넌트 격리, 클라이언트 간 지원 차이 폴백은 실제 스펙·SDK 레퍼런스를 보며 설계·구현해야 합니다.

---

## 5. 추천 구현 순서
1. **1단계 (기본 연결 및 도구 검증)**: [MCP revision 2026-07-28](https://modelcontextprotocol.io/specification/2026-07-28) 지원 SDK로 Streamable HTTP 서버를 구성하고 [Claude Code](https://code.claude.com/docs/ko/mcp)에 연결해 기본 도구/리소스 동작을 먼저 확인합니다.
2. **2단계 (비동기 및 사용자 승인 흐름 추가)**: 장시간 작업은 `Tasks`로, 확인/승인 단계는 `Elicitation`(`accept` / `decline` / `cancel`)으로 분리합니다.
3. **3단계 (스킬 패키징 및 파일 전송 연동)**: `SKILL.md` 기반 스킬을 분리하고, `File Uploads`는 디렉터리 등록·호스트 승인·조직 정책을 선행 확인한 뒤 스펙 변경에 대비해 어댑터 계층으로 감싸 붙입니다.

---

## 6. 참고 링크 모음

### 주요 문서 및 가이드
- 발표 아티클: [MCP servers can now ship skills, run tasks, and more with Claude](https://claude.com/ko/resources/articles/skills-over-mcp-tasks-and-more)
- 아티클 내 섹션: [Add support to your plugins today](https://claude.com/ko/resources/articles/skills-over-mcp-tasks-and-more?utm_source=chatgpt.com#add-support-to-your-plugins-today)
- 파일 전송 가이드: [Support file uploads and downloads](https://claude.com/docs/connectors/building/files)
- Claude Code 연결 가이드: [MCP를 통해 Claude Code를 도구에 연결하기](https://code.claude.com/docs/ko/mcp)
- 확장 및 기능 문서: [Skills over MCP](https://code.claude.com/docs/ko/mcp?utm_source=chatgpt.com#use-skills-from-mcp-servers), [Tasks](https://code.claude.com/docs/ko/mcp?utm_source=chatgpt.com#mcp-tasks-for-server-authors), [Elicitation](https://code.claude.com/docs/ko/mcp?utm_source=chatgpt.com#respond-to-mcp-elicitation-requests), [File Uploads](https://claude.com/docs/connectors/building/files?open_in_browser=1&utm_source=chatgpt.com)

### 파일 전송(File Uploads & Downloads) 관련 링크
- 확장 및 구현 안내: [File Uploads and Downloads](https://github.com/modelcontextprotocol/experimental-ext-file-uploads/blob/main/specification/draft/file-uploads.md), [advertise the extension](https://claude.com/docs/connectors/building/files?open_in_browser=1&utm_source=chatgpt.com#advertise-the-extension), [receive a file in a tool](https://claude.com/docs/connectors/building/files?open_in_browser=1&utm_source=chatgpt.com#receive-a-file-in-a-tool), [return a file from a tool](https://claude.com/docs/connectors/building/files?open_in_browser=1&utm_source=chatgpt.com#return-a-file-from-a-tool)
- SDK·인증·승인·제출: [SDK support for file transfers](https://claude.com/docs/connectors/building/files?open_in_browser=1&utm_source=chatgpt.com#sdk-support-for-file-transfers), [include credentials](https://claude.com/docs/connectors/building/files?open_in_browser=1&utm_source=chatgpt.com#targets-with-include-credentials), [Request approval for your hosts](https://claude.com/docs/connectors/building/files?open_in_browser=1&utm_source=chatgpt.com#request-approval-for-your-hosts), [submit it](https://claude.com/docs/connectors/building/submission), [Organization settings > Connectors](https://claude.ai/admin-settings/connectors)
- 디렉터리 및 연동 문서: [Connectors Directory](https://claude.com/docs/connectors/directory), [Multiple URLs](https://claude.com/docs/connectors/building/authentication#servers-with-per-customer-urls), [MCP revision 2026-07-28](https://modelcontextprotocol.io/specification/2026-07-28), [Download files from your MCP App](https://claude.com/docs/connectors/building/mcp-apps/download-files), [Build your first MCP server for Claude](https://claude.com/docs/connectors/building/quickstart)

### Claude Code 연동 및 운영·디버깅 관련 링크
- 시작·구축·스킬: [MCP 빠른 시작](https://code.claude.com/docs/ko/mcp-quickstart), [Anthropic Directory](https://claude.ai/directory), [프롬프트 주입 위험](https://code.claude.com/docs/ko/security#protect-against-prompt-injection), [MCP 서버 가이드](https://modelcontextprotocol.io/docs/develop/build-server), [Claude 커넥터 구축 문서](https://claude.com/docs/connectors/building), [mcp-server-dev 플러그인](https://github.com/anthropics/claude-plugins-official/tree/main/plugins/mcp-server-dev), [Claude를 skills로 확장하기](https://code.claude.com/docs/ko/skills)
- 전송·설정·범위·환경변수: [추가 작업 디렉터리](https://code.claude.com/docs/ko/permissions#working-directories), [headersHelper](https://code.claude.com/docs/ko/mcp?utm_source=chatgpt.com#use-dynamic-headers-for-custom-authentication), [로컬 범위](https://code.claude.com/docs/ko/mcp?utm_source=chatgpt.com#local-scope), [JSON 구성에서 MCP 서버 추가](https://code.claude.com/docs/ko/mcp?utm_source=chatgpt.com#add-mcp-servers-from-json-configuration), [프로젝트 범위](https://code.claude.com/docs/ko/mcp?utm_source=chatgpt.com#project-scope), [범위](https://code.claude.com/docs/ko/mcp?utm_source=chatgpt.com#mcp-installation-scopes), [${VAR} 참조](https://code.claude.com/docs/ko/mcp?utm_source=chatgpt.com#environment-variable-expansion-in-mcp-json), [CLAUDE_CONFIG_DIR](https://code.claude.com/docs/ko/env-vars)
- 상태·인증·정책·문제 해결: [서버 상태](https://code.claude.com/docs/ko/mcp?utm_source=chatgpt.com#server-status), [claude mcp logout <name>](https://code.claude.com/docs/ko/mcp?utm_source=chatgpt.com#authenticate-from-the-command-line), [disabledMcpjsonServers](https://code.claude.com/docs/ko/settings-reference#disabledmcpjsonservers), [관리형 MCP 구성](https://code.claude.com/docs/ko/managed-mcp#how-restrictions-appear-to-users), [enableAllProjectMcpServers](https://code.claude.com/docs/ko/settings-reference#enableallprojectmcpservers), [enabledMcpjsonServers](https://code.claude.com/docs/ko/settings-reference#enabledmcpjsonservers), [신뢰된 폴더](https://code.claude.com/docs/ko/permissions#project-allow-rules-and-workspace-trust), [/plugin](https://code.claude.com/docs/ko/plugins/install), [Claude Code 데스크톱 앱의 미리보기 창](https://code.claude.com/docs/ko/desktop#preview-your-app)
