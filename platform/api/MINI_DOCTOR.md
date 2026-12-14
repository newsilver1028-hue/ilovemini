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

기본은 근거를 인용하는 방식입니다. 서버에 MINI_DOCTOR_OPENAI_KEY와 MINI_DOCTOR_MODEL을 모두 지정하면 해결 확인 사례에 한해 질문·제목·근거 문장을 OpenAI Responses API로 보냅니다. 전송 범위 검토 후 활성화하세요. store=false를 사용하며 시간 초과 또는 인용 번호 불일치 시 원문 발췌로 복귀합니다. 인용 번호 검사는 내용의 정확성을 보장하지 않습니다. 공개 API이므로 유료 사용 전 별도 지출 한도와 요청 제한을 점검하세요.

```sh
python manage.py test core.test_mini_doctor
cd ../mobile
flutter test
```
