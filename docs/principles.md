# 라이브러리 설계 원칙

기능을 추가하거나 바꿀 때 무엇을 우선할지 정하는 기준입니다. 좋은 라이브러리를 만든 사람들의 글과 MCP의 설계 원칙을 읽고, **이 프로젝트에 맞게** 정리했습니다. 아래의 "현재"는 2026-12-01에 코드를 확인한 결과이며, 이슈 번호가 붙은 작업은 아직 끝나지 않았습니다.

**한 문장으로 말하면, MCP의 어려운 부분은 라이브러리가 안전하게 처리하고, 개발자는 업무 로직에 집중하게 합니다.**

## 원칙 8가지

### 1. 잘못 쓰기 어렵게 만든다

기본 설정이 가장 안전해야 합니다. 위험하게 쓰면 조용히 넘어가지 말고 오류를 냅니다. **실행해도 안전한지 확실하지 않으면 실행하지 않습니다.**

- **확인할 질문:** 설명서를 읽지 않고 쓰면 어떤 사고가 날 수 있나요? 실수하면 바로 알 수 있나요?
- **현재:** 인증 없이 서버를 외부에 공개하는 설정은 거부합니다. 하지만 토큰에 `subject`가 없으면 여러 사용자의 데이터가 섞일 수 있습니다([#15](https://github.com/lsmman/mcp-extensions-kit/issues/15)).
- **근거:** [Bloch](#bloch)의 "Hard to misuse", [Rusty Russell](#rusty), [보안 API 10원칙](#security)의 "Safe Defaults"와 "Failing"

### 2. 쉬운 일은 짧게, 어려운 일도 할 수 있게 한다

여러 서버에서 반복되는 일은 라이브러리가 맡습니다. 처음에는 적은 개념만으로 시작하고, 필요할 때 **이미 배운 방법에서 이어서** 더 깊은 기능을 쓸 수 있어야 합니다. 함수 하나가 아니라, 설치부터 테스트와 운영까지 전체 과정을 기준으로 설계합니다.

- **확인할 질문:** 개발자가 복사해서 붙여 넣어야 하는 코드가 있나요? 다음 날 비슷한 도구를 문서 없이 만들 수 있나요?
- **현재:** 질문, 재요청, 업로드 확인은 라이브러리가 처리합니다. 하지만 입력 스키마([#52](https://github.com/lsmman/mcp-extensions-kit/issues/52))와 테스트용 HTTP 요청([#51](https://github.com/lsmman/mcp-extensions-kit/issues/51))은 개발자가 직접 작성해야 합니다.
- **근거:** [Bloch](#bloch)의 "Don't make the client do anything the module could do", [Keras](#keras)의 "progressive disclosure of complexity", [Chollet](#chollet)

### 3. MCP 표준을 따르고, 방법은 하나로 모은다

표준에 있는 기능은 표준대로 만들고 이름도 똑같이 씁니다. 표준에 없는 동작을 MCP의 표준 기능처럼 추가하지 않습니다. 클라이언트가 지원한다고 **요청마다 알린 기능만** 쓰고, 같은 일을 하는 방법을 여러 개 만들지 않습니다.

- **확인할 질문:** 어떤 스펙에 근거한 동작인가요? 이 기능을 지원하지 않는 클라이언트에서는 어떻게 되나요? 이미 같은 일을 하는 방법이 있나요?
- **현재:** 요청마다 지원 여부를 확인합니다. 실제 클라이언트([#9](https://github.com/lsmman/mcp-extensions-kit/issues/9))와 공식 검사([#10](https://github.com/lsmman/mcp-extensions-kit/issues/10))로는 아직 확인하지 않았습니다.
- **근거:** [MCP 설계 원칙](#mcp)의 "Convergence over choice", "Interoperability over optimization", "Standardization over innovation"

### 4. 적게 공개하고, 공개한 것은 지킨다

확실하지 않으면 공개하지 않습니다. **추가하기는 쉬워도 없애기는 어렵습니다.** 함수뿐 아니라 저장 형식, 오류의 종류, 기본값도 사용자가 의존할 수 있습니다. 바꿔야 하면 먼저 알리고 옮길 방법을 제공합니다. SemVer에서는 0.x 버전을 언제든 바꿀 수 있지만, 이 프로젝트는 0.x에서도 호환되지 않는 변경과 해결 방법을 알립니다.

- **확인할 질문:** 이것을 공개하지 않아도 문제를 해결할 수 있나요? 몇 년 동안 유지할 수 있나요? 이전 데이터와 코드는 어떻게 되나요?
- **현재:** 패키지에서 공개하는 이름은 13개입니다. 하지만 공개 API에 쓰이는 `FileStorage`와 `ElicitAnswer`는 빠져 있고, 버전 정책도 아직 없습니다([#4](https://github.com/lsmman/mcp-extensions-kit/issues/4)). DB에도 형식 버전이 없습니다([#70](https://github.com/lsmman/mcp-extensions-kit/issues/70)).
- **근거:** [Bloch](#bloch)의 "When in doubt leave it out", [Hyrum의 법칙](#hyrum), [MCP 설계 원칙](#mcp)의 "Stability over velocity", [PEP 387](#pep387), [SemVer](#semver)

### 5. 오류는 빨리 알리고, 고칠 방법을 보여준다

오류를 보면 **무엇이 잘못됐고, 무엇이 필요하며, 어떻게 고칠지** 알 수 있어야 합니다. 설정 오류는 가능하면 서버가 요청을 받기 전에 찾습니다. 코드에서 오류를 구분할 때는 문구가 아니라 예외 종류나 오류 코드를 사용합니다.

요청을 처리하다 난 오류에는 사용자 데이터가 들어갈 수 있습니다. 그래서 예외 내용을 숨기되, **서버 개발자가 원인을 찾을 안전한 방법**을 따로 제공합니다.

- **확인할 질문:** 이 오류만 보고 고칠 수 있나요? 더 빨리 알릴 수 있나요? 다른 사람의 데이터나 비밀값이 나오지 않나요?
- **현재:** 잘못된 암호화 키나 외부 공개 설정은 고칠 방법을 알 수 있습니다. 하지만 그래프나 스키마를 잘못 등록하면 실제 원인이 숨겨지고([#73](https://github.com/lsmman/mcp-extensions-kit/issues/73)), 실행 중 난 오류는 위치를 찾기 어렵습니다([#71](https://github.com/lsmman/mcp-extensions-kit/issues/71)). 코드 한 곳은 오류 문구로 종류를 구분합니다([#20](https://github.com/lsmman/mcp-extensions-kit/issues/20)).
- **근거:** [Bloch](#bloch)의 "Fail Fast"와 "Provide Programmatic Access to All Data Available in String Form", [Azure SDK](#azure)의 "Diagnosable", [Chollet](#chollet)

### 6. 필요한 것만 연결하고, 바꿀 수 있게 만든다

쓰지 않는 기능 때문에 다른 패키지를 설치하거나 이해할 필요가 없어야 합니다. 사용자가 교체할 수 있는 부분은 지켜야 할 조건과 **구현을 검사하는 공용 테스트**를 함께 제공합니다. 상속보다 작은 기능을 조합하는 방식을 우선합니다.

사용자가 교체할 수 있는 API는 **서로 다른 구현 두 개 이상으로 확인한 뒤** 공개합니다. 안정 버전으로 약속하기 전에는 세 개를 목표로 합니다.

- **확인할 질문:** 이 기능을 쓰지 않는 서버에도 영향이 있나요? 다른 구현도 같은 방식으로 연결할 수 있나요?
- **현재:** 저장소, 실행기, 파일 저장소의 인터페이스는 나뉘어 있습니다. 그중 사용자가 바꿀 수 있는 것은 파일 저장소뿐입니다([#12](https://github.com/lsmman/mcp-extensions-kit/issues/12)). LangGraph는 항상 설치되고([#49](https://github.com/lsmman/mcp-extensions-kit/issues/49)), 여러 기능이 `server.py`에 모여 있습니다([#61](https://github.com/lsmman/mcp-extensions-kit/issues/61)).
- **근거:** [Django](#django)의 "Loose coupling", [Bloch](#bloch)의 "The Rule of Threes", [scikit-learn](#sklearn)의 "Composition"

### 7. 사용자의 환경을 존중한다

라이브러리는 사용자의 서버에서 다른 패키지와 함께 실행됩니다.

- 전역 로그 설정을 바꾸지 않고, 루트 로거에 직접 기록하지 않습니다. 로그에는 라이브러리 이름이 붙은 로거를 씁니다.
- 사용 정보를 자동으로 수집하지 않습니다.
- 다른 패키지의 비공개 기능에 의존하지 않습니다. 어쩔 수 없이 쓰는 곳에는 이유, 테스트, 없앨 계획을 남깁니다.
- 버전 상한은 **호환되지 않는다는 근거나 높은 위험이 있을 때만** 정하고, 이유와 다시 확인할 때를 적습니다. 상한이 없어도 새 버전을 정기적으로 시험합니다.

설정이나 의존성을 바꿀 때는 다음을 확인합니다.

- **확인할 질문:** 다른 패키지나 사용자의 설정과 충돌할 수 있나요? 버전을 제한한 이유가 지금도 맞나요?
- **현재:** 코드에서 로그 핸들러나 전역 설정을 바꾸는 부분은 찾지 못했습니다. `mcp==2.3.0`은 확장 응답이 SDK의 동작에 의존해서 고정했습니다. LangGraph에서는 비공개 기능을 쓰고 있어 버전 범위를 다시 정해야 합니다([#69](https://github.com/lsmman/mcp-extensions-kit/issues/69)). 정기 테스트는 아직 없습니다([#68](https://github.com/lsmman/mcp-extensions-kit/issues/68)).
- **근거:** [Python logging 문서](#logging), [Schreiner](#schreiner), [Azure SDK](#azure)의 "Dependable"

### 8. 확인한 것만 약속하고, 예제로 알려 준다

새 공개 API는 **사용하는 코드를 먼저 써 보고** 설계합니다. 실제 사용 사례와 작동하는 시제품으로 확인한 뒤 공개합니다. 지원한다고 적은 환경은 시험하고, 공개 API에는 예제, 발생할 수 있는 오류, 주의할 점을 적습니다.

- **확인할 질문:** 실제로 누가 어떤 서버를 만들 때 필요한가요? 예제를 실행해 봤나요? 시험하지 않은 환경을 지원한다고 적지는 않았나요?
- **현재:** 테스트 1,461개와 실행할 수 있는 데모가 있습니다. 하지만 `ExtensionServer`, `graph_tool()`, `asgi_app()`에는 docstring이 없고([#74](https://github.com/lsmman/mcp-extensions-kit/issues/74)), 사용자에게 타입 정보도 제공하지 않습니다([#8](https://github.com/lsmman/mcp-extensions-kit/issues/8)).
- **근거:** [MCP 설계 원칙](#mcp)의 "Demonstration over deliberation", [Bloch](#bloch)의 "Write to Your API Early and Often"과 "Document Religiously", [Rust API 지침](#rust)의 C-EXAMPLE과 C-FAILURE

## 원칙이 서로 부딪힐 때

**위에 있는 것을 먼저 지킵니다.**

1. **안전:** 중복 실행을 막고 사용자 데이터와 비밀값을 보호합니다
2. **표준:** MCP 스펙을 지킵니다
3. **안정성:** 이전 데이터와 사용자 코드가 계속 동작하게 합니다
4. **편의성:** 배우고, 쓰고, 문제를 찾기 쉽게 합니다
5. **기능과 성능:** 필요성을 확인한 뒤 추가합니다

스펙을 지키면서 안전하게 만들 방법이 없으면 **스펙을 어기지 말고 그 기능을 제공하지 않습니다.** 안전하게 지키려면 호환성을 깨야 하는 경우에는 영향과 업데이트 방법을 알립니다.

예를 들어 예외 메시지를 모두 보여주면 원인을 찾기 쉽지만, 사용자 데이터가 드러날 수 있습니다. 안전이 먼저이므로 메시지는 숨기고, 원인을 안전하게 찾는 방법을 따로 만듭니다([#71](https://github.com/lsmman/mcp-extensions-kit/issues/71)).

## 그대로 따르지 않는 원칙

| 원칙 | 우리의 선택 | 이유 |
|---|---|---|
| 보안 API 10원칙의 "Testable": 시험할 때 편하도록 보안을 낮출 수 있게 함 | **실제 서버에는 보안을 끄는 옵션을 넣지 않습니다.** 테스트 도구를 따로 제공합니다([#51](https://github.com/lsmman/mcp-extensions-kit/issues/51)) | 테스트용 설정이 실제 서비스에 남을 수 있음 |
| Schreiner: 라이브러리에서는 버전 상한을 되도록 피함 | **`mcp`는 한 버전으로 고정합니다.** 새 버전을 확인한 뒤 올립니다([#26](https://github.com/lsmman/mcp-extensions-kit/issues/26)) | `task`와 `upload_required` 응답이 SDK의 동작에 의존함. 다른 패키지와 함께 설치하기 어려워지므로 계속 다시 검토해야 함 |
| scikit-learn의 "Inspection": 설정값과 결과를 공개 속성으로 제공 | **키, 토큰, `requestState` 같은 비밀값은 공개하지 않습니다** | 로그나 디버깅 도구에 비밀값이 나올 수 있음 |
| Django의 "Less code": Python의 동적 기능을 적극 활용 | **짧은 코드보다 예측하기 쉬운 동작을 우선합니다** | 인증이나 실행 시점이 숨겨지면 사고를 알아채기 어려움. Django도 지나친 자동 동작은 피하라고 함 |

## 설계를 제안할 때

공개 API, 저장 형식, 보안 동작, 의존성을 바꾸는 설계안에는 다음 내용을 적습니다. 관련 없는 항목은 "해당 없음"이라고 적습니다.

1. **사용 사례:** 누가 무엇을 하려다 막혔나요?
2. **사용 코드:** 개발자가 실제로 작성할 코드를 먼저 보여 주세요.
3. **실수와 오류:** 어떻게 잘못 쓸 수 있고, 그때 무엇을 보게 되나요?
4. **유지할 것:** 앞으로 호환성을 지켜야 하는 것은 무엇인가요? 나중에 바꾸거나 없앨 수 있나요?
5. **더 작은 방법:** 문서, 오류 문구, 예제만 고쳐서 해결할 수는 없나요?
6. **원칙과의 차이:** 따르지 못하는 원칙과 그 이유는 무엇인가요?

**원칙을 지키지 못하는 제안도 할 수 있습니다.** 다만 이유를 숨기지 말고 적어야 합니다. 안전과 MCP 스펙은 예외 없이 지킵니다.

## 원칙을 바꿀 때

실제 사용 사례나 문제를 근거로 이슈에서 제안하고, [결정하는 방법](../GOVERNANCE.md#결정하는-방법)에 따라 정합니다. 원칙을 하나 추가할 때는 기존 원칙과 합치거나 뺄 것이 있는지도 확인합니다. "현재"에 적은 문제를 해결하면 **같은 PR에서 이 문서도 고칩니다.**

## 읽은 자료

모두 2026-12-01에 확인했습니다. 원칙은 자료의 내용을 그대로 옮긴 것이 아니라, 이 프로젝트에 맞게 다시 정리한 것입니다.

- <a id="bloch"></a>Joshua Bloch, [How to Design a Good API and Why it Matters](https://static.googleusercontent.com/media/research.google.com/en//pubs/archive/32713.pdf)
- <a id="rusty"></a>Rusty Russell, [How Do I Make This Hard to Misuse?](https://ozlabs.org/~rusty/index.cgi/tech/2008-03-30.html)
- <a id="security"></a>Patnaik 외, [Usability Smells](https://www.usenix.org/system/files/soups2019-patnaik.pdf) (SOUPS 2019). Green과 Smith의 보안 API 10원칙을 정리한 표를 참고했습니다. Green과 Smith의 원래 논문은 확인하지 못했습니다.
- <a id="keras"></a>Keras, [About Keras](https://keras.io/getting_started/about/)
- <a id="chollet"></a>François Chollet, [User experience design for APIs](https://blog.keras.io/user-experience-design-for-apis.html)
- <a id="mcp"></a>MCP, [Design Principles](https://modelcontextprotocol.io/community/design-principles). MCP 스펙을 만들 때 쓰는 원칙이며, 라이브러리에 맞는 부분만 참고했습니다.
- <a id="hyrum"></a>Hyrum Wright, [Hyrum's Law](https://www.hyrumslaw.com/)
- <a id="pep387"></a>Python, [PEP 387: Backwards Compatibility Policy](https://peps.python.org/pep-0387/)
- <a id="semver"></a>[Semantic Versioning 2.0.0](https://semver.org/)
- <a id="azure"></a>Microsoft, [Azure SDK General Guidelines](https://azure.github.io/azure-sdk/general_introduction.html)
- <a id="django"></a>Django, [Design philosophies](https://docs.djangoproject.com/en/stable/misc/design-philosophies/)
- <a id="sklearn"></a>Buitinck 외, [API design for machine learning software](https://arxiv.org/pdf/1309.0238) (scikit-learn)
- <a id="logging"></a>Python, [Configuring Logging for a Library](https://docs.python.org/3/howto/logging.html#configuring-logging-for-a-library)
- <a id="schreiner"></a>Henry Schreiner, [Should You Use Upper Bound Version Constraints?](https://iscinumpy.dev/post/bound-version-constraints/)
- <a id="rust"></a>Rust, [API Guidelines Checklist](https://rust-lang.github.io/api-guidelines/checklist.html)
