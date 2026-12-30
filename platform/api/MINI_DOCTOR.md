# 미니박사 정비 사례 운영과 검증

서버는 platform/api, 앱은 platform/mobile 기준입니다. 운영 카페 자료는 포함하지 않았습니다. 예제 ID는 가상이며 원문 링크가 유효하지 않습니다.

## 정비 기록과 회원 공유 질문

마이그레이션 0073과 0074는 자료 보관용 테이블과 검토 목록을 추가합니다. 기존 회원이나 정비 기록을 변경하지 않습니다. 관리자 메뉴의 **미니박사 → 미니박사 정비 사례**에서 최고 관리자만 사례를 검토합니다. 화면 상단에서 현재 AI 참고 설정을 확인할 수 있습니다.

1. 업체에서 증상과 작업 내용을 작성하고 정비를 완료하면 검토 대기에 연결됩니다. 재고 부족 등으로 정비 완료가 취소되면 대기 건도 제거됩니다. 회원의 자발적 공유 질문은 미답변 검토 화면에 접수될 때 연결됩니다. 일반 채팅, 개인 저장, 해결 평가, 예약만으로는 생성되지 않습니다.
2. 원본은 기존 기록에 남습니다. 검토 대기에는 해당 기록의 참조와 정규화한 차량 정보만 둡니다. 회원 공유 질문은 차량 기록을 가져오지 않습니다. 회원 사례는 공유 질문 검토를 먼저 완료한 뒤 별도 확인한 실제 조치와 결과만 입력합니다.
3. 차량, 증상, 조치와 결과를 검수합니다. 이름, 번호판, 연락처, 내부 메모, 외부 지시문은 요약에 쓰지 않습니다. 자동 가림에는 한계가 있어 사람이 확인해야 합니다. 확인이 불충분하면 검토 대기로 둡니다.
4. 실제로 해결된 경우에만 해결 확인을 선택합니다. 허락 증빙은 별도로 보관하고 참조 번호만 입력합니다. 업체는 `partner:ticket-001`, 회원은 `direct:ticket-001` 형식입니다. 앱 답변과 외부 AI 전송을 허락받은 경우에만 **AI 답변 참고 허용**을 선택합니다. 모델 학습 자료 제공도 허락받은 경우에만 별도로 **학습 자료 내보내기 허용**을 선택합니다. 검토 상태를 승인으로 바꾸고 저장합니다.
5. 허락이 취소되면 증빙 번호로 조회해 **철회**로 저장합니다. 요약, 증빙 번호와 검색어 색인이 제거되고 다음 상담 및 새 내보내기에서 제외됩니다. 작업 내용이나 차량 정보의 변경으로 승인 당시와 원본이 달라져도 사용하지 않습니다. 이미 내보낸 파일은 따로 회수합니다.

과거 기록은 자동으로 반입하지 않습니다. 필요한 경우 아래 명령으로 출처별 대상 수를 먼저 확인합니다. `--apply`는 검토 대기 건만 생성합니다. 이미 검토했거나 철회한 건은 건드리지 않습니다.

```sh
python manage.py queue_repair_reviews --limit 100
python manage.py queue_repair_reviews --limit 100 --apply
```

## 상담에서 사용하는 범위

회원이 AI 상담에 동의하면 일반 정비 질문은 정비 사례가 없어도 외부 모델에 한 번 요청합니다. 히터 불량이나 트렁크 누수처럼 무료 안내가 있는 증상도 같은 방식으로 처리합니다. 선택 차량과 최근 대화 최대 두 회분을 입력 한도 안에서 사용합니다. 모델은 가능한 원인을 구별할 단서와 안전하게 관찰할 점을 안내합니다. 이 과정에서 자동 학습은 하지 않습니다.

위험 신호, 차계부 조회, 사양이 확인된 조작법, 추가 선택이 필요한 짧은 질문은 서버가 먼저 처리합니다. 견적 금액은 기존 계산 방식을 유지합니다. 비회원, AI 미동의, 무료 안내 선택, 한도 도달, 외부 응답 실패 시 해당하는 무료 안내가 있으면 표시합니다. 외부 요청 후 응답이 불확실하면 기존 차감 정책을 유지하고 자동 재시도하지 않습니다.

기존 앱의 `/api/v2/mini-assistant/turn/` 요청과 응답 형식을 유지합니다. 운영에서 GPT만 이용할 때는 `AI_PROVIDER_ORDER=openai` 또는 OpenAI만 사용 가능한 설정을 유지합니다. 실제 응답 제공자는 상담 호출 기록의 `provider`와 처리 상태로 확인합니다.

운영 서버의 `MINI_DOCTOR_CASES_ENABLED=1` 설정으로 승인 사례 참고를 켭니다. 설정을 0으로 바꿔 배포하면 사례 검색만 중단됩니다. 일반 상담, 검토 목록, 별도 학습 허락은 유지됩니다.

AI 상담을 허용한 회원의 일반 질문에서 MINI는 차대 코드, 그 외 제조사는 제조사와 차종을 확인합니다. 명시된 차량·연식·세대 정보가 충돌하거나 증상 단어가 두 개 미만이면 사례를 넣지 않습니다. 사용 권한과 원본 상태를 확인한 뒤 중복을 제거해 최대 두 건의 요약만 기존 요청에 포함합니다. 입력 길이 한도에 맞지 않으면 요약을 제외합니다. 사례 검색 자체로 AI를 추가 호출하지 않습니다.

질문에 참고한 사례 수를 앱 답변 아래 표시합니다. 카페 사례에만 모바일 원문 링크를 붙입니다. 정비 기록과 회원 신고의 링크나 내부 번호는 노출하지 않습니다. 사례가 포함된 답변은 다음 AI 요청의 대화 이력에서 제외합니다.

## 질문별 모델과 사용 한도

공식 OpenAI 주소에 연결하고 `OPENAI_MODEL`을 비워 두면 서버가 질문에 맞춰 모델을 고릅니다. 입력은 현재 질문과 서버가 서명한 대화의 관련 질문으로 제한합니다. 분류용 AI 호출은 없습니다. 모델에 답변을 요청할 때만 기존과 같이 최근 대화 최대 두 회분과 선택한 차량 정보를 포함합니다.

| 질문 | 모델 | 권장 답변 길이 | 추론 포함 최대 출력 토큰 | 대기 시간 |
| --- | --- | ---: | ---: | ---: |
| 용어와 기능 사용법 | GPT-6 Luna | 350자 | 800 | 12초 |
| 일반 정비, 단일 증상, 견적 설명 | GPT-6.2 Sol | 650자 | 2,048 | 18초 |
| 고장 코드, 여러 증상, 수리 뒤 재발 | GPT-6.3 Astra | 900자 | 4,096 | 22초 |

위험 징후나 차량 기록 조회 등 서버가 직접 답하는 질문을 먼저 처리합니다. 견적은 서버가 계산하고 모델은 비용 차이만 설명합니다. 긴급하게 단일 모델로 되돌리려면 `OPENAI_MODEL=gpt-4o-mini`를 명시하고 서버를 재배포합니다. 모델을 고정하거나 호환 게이트웨이를 지정하면 기존 단일 모델 경로를 사용합니다.

관리자 **미니박사 → 미니박사 월 사용액** 화면에서 한국 시간 매월 17일부터 다음 달 16일까지의 추정 사용액, 남은 한도, 모델별 요청 수와 정산 대기 건수를 확인합니다. 기존 달력월 행은 보관용입니다. 전환 전 같은 기간의 요청도 새 집계에 한 번 포함하므로 두 행을 합산하지 않습니다.

서버의 미니박사 전용 한도는 기간당 179달러입니다. 이 값은 확인한 크레딧에 맞춘 고정 상한입니다. OpenAI 조직의 다른 프로젝트 사용량이나 크레딧 갱신·만료는 자동으로 반영되지 않습니다. 새 지급액과 키 만료일은 OpenAI에서 확인합니다. 1인당 매일 10회, 기간 한도의 90%에 도달하면 하루 3회까지 허용합니다. 매일 자정에 개인 횟수만 초기화합니다.

요청 전에 PostgreSQL에서 해당 기간의 집계 행을 잠그고 입력 3,000토큰과 모델별 최대 출력 비용을 예약합니다. 여유 금액이 부족하면 API를 호출하지 않습니다. 응답 후 실제 입력·출력 토큰 수로 다시 계산하며 캐시 할인을 제외한 [표준 단가](https://developers.openai.com/api/docs/pricing)를 사용합니다. 외부 요청의 사용량이 불확실하면 예약액을 유지합니다. 청구 기록에 모델 이름만 추가하며 질문과 답변 원문을 보관하지 않습니다.

## 로컬에서 실행하기

Python 3.13 가상환경에 requirements.txt를 설치하고 platform/api에서 실행합니다. 별도 로컬 DB를 쓰며 아래 예제는 디버그 SQLite에서만 반입됩니다.

```sh
export DJANGO_DEBUG=1 DATABASE_ENGINE=sqlite ALLOW_DOCTOR_TEST_IMPORT=1
python manage.py migrate
python manage.py import_mini_doctor examples/mini-doctor.synthetic.jsonl
python manage.py import_mini_doctor examples/mini-doctor.synthetic.jsonl --apply
python manage.py test core.test_prepare_mini_doctor core.test_mini_doctor core.test_doctor_cases core.test_export_mini_doctor_training
python manage.py test core.test_repair_knowledge core.test_repair_case_admin core.test_repair_matching
```

기존 `/api/mini-doctor/answer/`는 종료된 경로로 410을 반환합니다. 신규 상담은 회원용 `/api/v2/mini-assistant/turn/`에서 처리합니다. 위 테스트는 임시 DB와 모의 AI를 사용합니다.

반입 규칙을 수정하면 SQLite와 별도 로컬 PostgreSQL에서 각각 `python manage.py test core.test_mini_doctor core.test_doctor_cases`를 실행합니다. 두 테스트 클래스는 해당 DB에 필요한 반입 권한만 임시로 켭니다. 테스트를 위해 운영 설정을 바꾸거나 예제 파일을 운영에 반입하지 마세요. PostgreSQL은 검증만 할 때도 신규 자료의 사용 허가 근거(`rights_ref`)를 확인하고 가상 자료를 거부합니다.

## 허용된 자료를 검토본으로 변환하기

카페 게시판에 접속하지 않습니다. 글·댓글 작성자가 직접 제공해 사용을 허락한 자료 또는 네이버와 협의해 제공받은 자료만 허용 범위 안에서 사용합니다. [네이버 검색 API 약관](https://developers.naver.com/products/terms/)상 검색 결과는 AI 입력이나 학습용으로 쓸 수 없습니다. [콘텐츠 백업](https://help.naver.com/service/5640/contents/25472?lang=ko&osType=COMMONOS)은 신청자 본인의 카페 게시글만 포함하고 댓글은 제외합니다.

입력 파일은 아래 형식으로 미리 정리한 JSONL입니다. 네이버 백업 ZIP이나 웹페이지 전체를 직접 읽는 도구가 아닙니다. `format`은 기본값이 `text`이고 HTML 조각은 `html`을 지정합니다. 내용이 없는 사진 전용 글, 글자 수 초과, 다른 게시판, 삭제 행은 분리한 뒤 검토하세요. 모든 파일은 저장소 밖 접근이 제한된 경로를 사용합니다.

```json
{"synthetic":true,"cafe_id":13071593,"menu_id":81,"article_id":9000000001,"format":"html","title":"F56 블루투스 페어링","body":"<p>휴대폰을 바꾼 뒤 연결되지 않아요.</p>","comments":[{"id":12,"body":"기존 등록을 지우고 다시 등록하니 연결됐어요."}]}
```

```sh
python manage.py prepare_mini_doctor "$INPUT" "$REVIEW"
```

검토본은 태그와 작성자 필드를 버리고 일부 개인정보 패턴을 가립니다. `approved`는 null, 댓글은 ignore로 초기화됩니다. 사람의 검수 전에는 반입되지 않습니다. `approved=false`는 기존 자료를 삭제하는 명시적 철회 요청입니다. 검토 대기 행에는 사용하지 마세요.

## 자료 형식

UTF-8 JSONL 한 줄이 한 게시글과 현재 댓글 전체입니다. 카페 13071593, 메뉴 81만 반입합니다. 사용 권한과 앱 전체 공개 범위를 확인하고 작성자 정보와 개인정보를 제거한 자료만 approved=true로 지정합니다. 정규식 마스킹은 보조 수단입니다. 원본 파일은 저장소 밖에 둡니다.

- article_id와 comments[].id는 양의 정수입니다. title 240자, body 3만 자 이내입니다.
- resolution은 작성자가 본문에서 해결을 확인한 원문 발췌입니다. 750자 이내이며 없으면 생략합니다.
- comments[].evidence는 운영자가 검토한 뒤 지정합니다. resolved는 작성자 해결 확인, opinion은 미확인 의견입니다. 두 경우 모두 750자 이내입니다. ignore 또는 미지정은 보관만 하며 5천 자까지 가능합니다.
- 같은 글을 다시 넣으면 해당 글의 댓글과 색인을 교체합니다. 빠진 게시글은 유지됩니다. 원문 삭제나 동의 철회는 아래처럼 별도 행을 반입합니다.
- 최초 검증은 --apply 없이 실행합니다. 오류가 난 파일은 전체 롤백됩니다. 승인 여부를 실제로 검증하는 절차는 자료 제공자와 운영자가 진행합니다.

```json
{"cafe_id":13071593,"menu_id":81,"article_id":9000000001,"deleted":true}
```

## 서버 반입과 AI 이용 범위

서버 반입에는 별도 관리하는 허락 기록의 참조값 `rights_ref`가 필요합니다. `direct:기록번호`는 직접 제공, `partner:기록번호`는 제휴 경로입니다. 번호는 영문·숫자·밑줄·하이픈 1~48자입니다. 참조값은 허가를 입증하거나 자동으로 확인하지 않습니다. 글과 각 댓글의 보관·제공 범위를 검토하고 허용받지 못한 부분은 제외합니다.

보관만 하는 경우 `case`를 생략합니다. 실제로 해결이 확인된 문답만 아래처럼 별도로 요약합니다. `allow_ai`는 외부 AI 서비스로의 요약 전송, 앱 답변 및 원문 링크 표시가 가능한 경우에만, `allow_training`은 모델 학습까지 허용된 경우에만 켭니다. 두 항목은 각각 기본값이 false입니다. 개인정보, 원문 지시문, 부정확한 정비 방법을 포함하지 않도록 검수합니다.

```json
{"synthetic":true,"cafe_id":13071593,"menu_id":81,"article_id":9000000001,"approved":true,"rights_ref":"direct:fixture-1","title":"F56 블루투스 페어링","body":"휴대폰을 바꾼 뒤 연결되지 않아요.","comments":[{"id":12,"evidence":"resolved","body":"기존 등록을 지우고 다시 등록하니 연결됐어요."}],"case":{"source_comment_id":12,"question":"F56 블루투스 페어링 실패","outcome":"기존 등록을 지운 뒤 휴대폰을 다시 등록해 해결한 사례입니다.","allow_ai":true,"allow_training":false}}
```

문제 요약은 차량 코드 하나를 포함한 120자 이내, 결과 요약은 180자 이내입니다. 근거는 resolved 댓글 번호로 지정하고, 본문 resolution이 근거라면 source_comment_id를 생략합니다. 가상 자료에는 항상 synthetic을 유지합니다.

```sh
python manage.py import_mini_doctor "$REVIEWED"
python manage.py import_mini_doctor "$REVIEWED" --apply
python manage.py export_mini_doctor_training "$PRIVATE_NEW_FILE"
```

- 승인된 자료를 반입할 때만 관리 명령 실행 환경에서 `MINI_DOCTOR_REVIEWED_IMPORT=1`을 지정합니다. 가상 자료는 운영 반입할 수 없습니다. 파일 단위로 처리하므로 대량 자료는 나누고 원문·댓글·색인에 필요한 공간을 표본으로 측정합니다. AI에는 글 번호, 원문, 댓글 전문을 보내지 않습니다.
- 학습용 내보내기는 별도 허락을 받은 문답만 새 로컬 파일로 작성합니다. 외부 전송과 모델 학습은 실행하지 않습니다. 허용 자료가 없으면 파일을 만들지 않습니다.
- 글·댓글의 삭제나 허락 변경은 자동으로 감지하지 않습니다. 철회 행 또는 새 스냅샷 반영 시 다음 조회와 새 내보내기에서 제외됩니다. 이미 내보낸 파일과 별도 사본은 직접 회수·폐기하고 모델 반영 전 이용 권한을 다시 확인합니다.

## 기존 로컬 검색 검증

제목·본문 단어 색인과 동의어로 후보를 찾고, 해결 확인 기록을 의견보다 우선합니다. 댓글은 해당 글의 답변 근거입니다. 원문 전체를 자동으로 해석하거나 사실을 검증하지 않습니다. 키워드가 겹치는 다른 사례가 나올 수 있습니다.

기본은 근거를 인용하는 방식입니다. 이 답변 경로는 모델을 호출하지 않으며 `MINI_DOCTOR_OPENAI_KEY`와 `MINI_DOCTOR_MODEL`은 사용하지 않습니다. 회원이 동의한 AI 상담은 `AI_PROVIDER_ORDER`에 지정한 순서대로 처리합니다. 기본 순서는 Gemini, OpenRouter, Groq, OpenAI이며 키가 없는 제공자는 건너뜁니다. 앱의 비용 예산에는 OpenAI 사용량만 반영합니다.

Gemini 기본 모델은 `gemini-3.1-flash-lite`입니다. 새 프로젝트에서는 모델 목록에 표시돼도 생성 요청이 거절될 수 있으니 `GEMINI_MODEL`을 바꿀 때는 개인정보 없는 예시로 답변 생성까지 확인합니다. OpenAI 공식 주소는 `/v1/responses` 쓰기 권한을 사용하고 `store=false`로 요청합니다. 별도 호환 게이트웨이와 다른 제공자에는 Chat Completions를 사용합니다. 동일한 OpenAI 요청을 다른 경로로 재시도하지 않습니다.

```sh
python manage.py test core.test_mini_doctor
cd ../mobile
flutter test
```

## 네이버 카페 질문 글쓰기 전환 (2027년 1월 27일)

[네이버 공식 공지](https://developers.naver.com/notice/article/36349)에 따라 카페 가입·글쓰기 API가 종료됩니다. 일반 네이버 로그인과 관련 글 링크는 이 변경과 별개입니다.

- 신규 앱은 기존에 편집할 수 있는 초안과 응답의 서명된 `note_token`을 유지합니다. 글쓰기 버튼을 제목/본문 확인, 각각 복사, [미니박사 게시판 열기](https://m.cafe.naver.com/ca-fe/web/cafes/13071593/menus/81)로 바꿉니다. 회원이 네이버 카페에서 직접 붙여 넣고 게시합니다. 카페 이동, 복사, 초안 검증은 게시 성공이 아닙니다. 사진은 카페에서 개인정보를 확인한 후 직접 첨부합니다.
- `POST /api/v2/mini-assistant/cafe/`에 기존 회원 인증과 `{"action":"manual","ticket":"<note_token>","title":"...","body":"...","confirm":true}`를 보내면 서버가 서명·차량 소유권·개인정보·길이를 확인합니다. 정상 결과는 `status=manual`과 고정 HTTPS `board_url`입니다. 제목과 본문을 저장하지 않고 네이버 OAuth/글쓰기/사진 API를 호출하지 않습니다. 제목과 본문은 각각 복사합니다. 편집 후에는 다시 검증합니다.
- 이미 서버에 남은 `posted`, `sending`, `unknown`은 그대로 반환하며 중복 등록하지 않도록 기존 글 또는 결과를 확인합니다.
- 2027-01-27 00:00 KST부터 구버전 클라이언트의 `start`, `publish`, `status` 및 카페 재연결 콜백은 기존 결과 또는 `status=failed`, `code=cafe_write_retired`, 직접 작성 안내와 게시판 주소를 반환합니다. 재연결 안내로 다시 돌아가지 않습니다. 일반 로그인 토큰을 삭제하거나 재연결을 차단하지 않습니다. 이전 날짜에는 구버전 API가 유지됩니다.
- 앱 통합: `platform/mobile/lib/mini_doctor_cafe_handoff.dart`의 `showMiniDoctorCafeHandoff(context, api: api, ticket: noteToken, title: editableTitle, body: editableBody)`를 기존 초안 버튼 대신 호출합니다. 현재 GitHub 앱 체크아웃에는 미니박사 실제 화면이 없어 기존 버튼의 연결은 별도 실제 앱 소스에서 해야 합니다. 기존 앱, iOS/Android 기기에서 초안 편집 후 재확인, 복사/붙여넣기, 카페 브라우저로 열기, 기기 미설치 상태의 링크, 실패 시 재연결 반복 없음과 기존 글 링크를 검증한 후 배포합니다.
- 이 변경은 마이그레이션이 없습니다. 검증: `DJANGO_DEBUG=1 DATABASE_ENGINE=sqlite python manage.py test core.test_cafe_question core.test_naver_cafe_token core.test_assistant core.test_privacy_policy core.test_account_deletion`. 모든 테스트 글과 사진은 가상이며 실제 카페에 게시하지 않습니다.
