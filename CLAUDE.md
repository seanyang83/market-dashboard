# CLAUDE.md — 현재 상태 요약 (2026-12-02 확인)

상세 구조·이력은 `HANDOFF.md`(§1~46), 작업 규칙 전문은 `종베.md`. 이 파일은 지금 상태만 적는다. 시작할 때 `HANDOFF.md`와 `종베.md`도 읽는다.

## 서버·배포
- 저장소 `github.com/seanyang83/market-dashboard`, 브랜치 `main`, 로컬 `/Users/sean_yang/Claude/Code/YSH`.
- Render https://market-dashboard-gqxq.onrender.com, `main` push 시 자동 배포. 확인: `/healthz`의 commit == `git rev-parse --short=7 HEAD`.
- `main` push는 언제든 바로 해도 된다(12/2 수급 점검 중지로 시간 제한 삭제). push 후 `/healthz`로 배포 확인.
- 서버: `server.py` 하나(표준 라이브러리만, 추가 의존성은 `pypdf`). 로컬 실행은 `.claude/launch.json`의 `dashboard`(포트 8934). 로컬엔 한투 키가 없어 한투 API는 503. `server.py`를 고치면 서버를 재시작해야 반영된다.
- 환경변수(KIS, 대시보드 비밀번호, 텔레그램 등)는 Render에만 있다.

## 페이지 (호칭)
종베 `/`(index.html) · 주도주 `/leader` · 업종 `/sector` · 손절 계산기 `/risk` · 위기판 `/crisis` · 기록판 `/record` · 순위 변화 `/rank`(전부 로그인 필요, 비로그인은 302). 텔레 = 텔레그램 발송.

## 경로·스크립트
- 키(저장소 밖, 출력·커밋 금지): `~/.config/jongbae/telegram_key`, `dart_key`.
- `credit_pull.py` 금투협 신용융자 잔고 → data 브랜치 `data/credit.csv`(2020~, 백만원, `--full`, `--dry-run`). 서버가 금투협 직접 실패 시 이 CSV를 읽는다(§45).
- `build_volume_rank_history.py` → `volume_rank_history.json`(과거 거래대금 TOP20·업종·배수·반등별 업종 이동, 네이버 근사, §44-2). **둘 다 이 맥북 로컬에만 있고 커밋하지 않는다**(사용자 요청).
- `build_crisis_history.py` → `crisis_history.json`. `build_semi_cycles.py` → `semi_cycles.json`(새 고점·회복 시 `peaks` 갱신 후 재실행).
- 스케줄 작업: `credit-pull-daily`(평일 09:13·19:13, 맥 앱이 켜져 있어야 돎). `flowcheck-pull-daily`는 12/2 삭제.

## 기록판 `/record` (11/24 신설, HANDOFF §41~43)
- 이슈 타임라인: 기본 1년, 드래그 확대. 이슈는 `record_issues.json`에 항목 추가(`status`: draft·news·user). 위기판에서는 분리됨.
- 미국 선거 사이클(2000년 이후, 한국 선거는 제외): 기본 접힘, 눌러야 펴진다.
- 미국 금리·물가·나스닥과 코스피: FRED 6시리즈, 드래그 확대. 나스닥은 FRED 반영이 며칠 늦다. 필라델피아 반도체지수는 사용자 요청으로 뺐으니 다시 제안하지 않는다.
- 이슈와 등락의 인과를 단정하지 않고 매수·매도를 권하지 않는다.

## 현재 설정·동작
- 위기판: "내 포지션 시나리오" 제거. "반도체 사이클 참고" 카드(`/api/crisis/semis`) 있음. 약세장 유형 분류는 중단.
- 시트 스냅샷 거래대금 순위는 TOP20 + 업종·거래대금배수(12/2 배포; 사이트·텔레는 TOP10). 목적은 반등 때 새로 올라오는 종목·종목군 포착(§44). 배포 후 사용자가 Apps Script에 새 `snapshot.gs` 붙여넣기.
- 순위 변화 `/rank`(12/2): 시트 `거래대금TOP10` 탭을 Apps Script 웹 앱(`doGet`, 키=SNAPSHOT_KEY)으로 읽어 날짜×순위 그리드·신규 진입/이탈/급등락·순위표. 업종은 사용자 요청으로 뺐다. 웹 앱 주소는 `RANK_SHEET_URL`(§46). 서버는 저장하지 않음(10분 캐시).
- 종베 상단 미국 일정 띠(12/2, §47): `us_events.json`(ET)을 한국 시간으로 바꿔 '오늘 밤'(오늘 15시~다음 거래일 09시) 발표를 강조. CPI·고용·PCE 2027년 일정은 추가 필요.
- 종베 거래대금 순위 Hit: 수급은 평일엔 통합(UN) 일별 오늘 행 우선, 값이 없거나 전부 0이면 가집계로 폴백(§40).
- 신용잔고: Render에서 금투협 접속이 막혀(12/2 확인) 맥이 올린 `data/credit.csv`로 대체. 맥 작업이 안 돌면 신용잔고가 멈춘다.
- 수급 점검(flow check)은 12/2 중지, 서버 수집·스크립트·data 브랜치 CSV 삭제.
- 한투 재무 API(손익·재무상태표)는 11/11부터 오류, 원인 미상(§38).

## 주의사항
1. push 시간 제한 없음(12/2 해제).
2. 비밀값은 화면·답변·커밋·메모리에 쓰지 않는다. 텔레 테스트 발송은 사용자가 요청할 때만(`force=1`, 실제 구독자 3명 채널).
3. 위기판은 수동 확인용: 알림 기능은 요청 전까지 만들지 않고, 매수·매도 권유 금지.
4. 두 기기에서 작업하면 작업 전 `git pull`.

## 열린 일
- 기록판: 2022년 금리 인상일·CPI 발표일을 이슈로 넣을지는 미정. (11/20·11/23 하락 원인 확인은 12/1 사용자가 하지 않기로 함.)
- 맥북 분실 대비: push, 키 2개는 비밀번호 관리자에 따로 보관(텔레그램 키는 Render 환경변수에서 복구 가능, DART 키는 재발급 가능).
