# 미니박사 반입 및 검증

서버는 platform/api, 앱은 platform/mobile 기준입니다. 운영 카페 자료는 포함하지 않았습니다. 예제 ID는 가상이며 원문 링크가 유효하지 않습니다.

## 로컬에서 실행하기

Python 3.13 가상환경에 requirements.txt를 설치하고 platform/api에서 실행합니다. 별도 로컬 DB를 쓰며 아래 예제는 디버그 SQLite에서만 반입됩니다.

```sh
export DJANGO_DEBUG=1 DATABASE_ENGINE=sqlite
python manage.py migrate
python manage.py import_mini_doctor examples/mini-doctor.synthetic.jsonl
python manage.py import_mini_doctor examples/mini-doctor.synthetic.jsonl --apply
python manage.py runserver 127.0.0.1:18365
```

다른 터미널에서 다음 명령을 실행합니다.

```sh
curl -H 'Content-Type: application/json' -d '{"question":"F56 블루투스 연결이 안돼요"}' http://127.0.0.1:18365/api/mini-doctor/answer/
```

와이퍼 소음은 회원 의견, 음악 재생 순서는 본문 후기, 히터는 자료 부족으로 표시됩니다. Flutter 앱은 빌드할 때 ILOVEMINI_API_URL로 기기에서 접근 가능한 서버의 HTTPS 주소를 지정합니다. 끝은 /api입니다. 기본 빌드는 운영 서버에 연결되므로 서버 배포 전에는 새 답변을 받을 수 없습니다.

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

## 답변 방식

제목·본문 단어 색인과 동의어로 후보를 찾고, 해결 확인 기록을 의견보다 우선합니다. 댓글은 해당 글의 답변 근거입니다. 원문 전체를 자동으로 해석하거나 사실을 검증하지 않습니다. 키워드가 겹치는 다른 사례가 나올 수 있습니다.

기본은 근거를 인용하는 방식입니다. 이 답변 경로는 모델을 호출하지 않으며 `MINI_DOCTOR_OPENAI_KEY`와 `MINI_DOCTOR_MODEL`은 사용하지 않습니다. 회원이 동의한 AI 상담은 `AI_PROVIDER_ORDER`에 지정한 순서대로 처리합니다. 기본 순서는 Gemini, OpenRouter, Groq, OpenAI이며 키가 없는 제공자는 건너뜁니다. 앱의 비용 예산에는 OpenAI 사용량만 반영합니다.

Gemini 기본 모델은 `gemini-3.1-flash-lite`입니다. 새 프로젝트에서는 모델 목록에 표시돼도 생성 요청이 거절될 수 있으니 `GEMINI_MODEL`을 바꿀 때는 개인정보 없는 예시로 답변 생성까지 확인합니다. OpenAI 공식 주소는 `/v1/responses` 쓰기 권한을 사용하고 `store=false`로 요청합니다. 별도 호환 게이트웨이와 다른 제공자에는 Chat Completions를 사용합니다. 동일한 OpenAI 요청을 다른 경로로 재시도하지 않습니다.

```sh
python manage.py test core.test_mini_doctor
cd ../mobile
flutter test
```
