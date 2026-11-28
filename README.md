# 📰 텔레그램 뉴스 다이제스트 봇

지정한 **공개 텔레그램 채널**의 메시지를 보고 시각마다(하루 12회) 수집 → 중복 제거·키워드 분류 → 정해진 시각에 **LLM(기본 순서: Gemini 무료 → Claude 구독 → GitHub Models 무료)** 으로 요약 → **내 텔레그램 봇**으로 전송합니다.
설정은 **봇 명령어** 또는 **웹 대시보드**로 바꾸며, 다음 실행(보고 시각 회차)부터 반영됩니다.

| 구성 | 위치 |
|---|---|
| 실행 엔진 | GitHub Actions (`.github/workflows/digest.yml`, 보고 시각 직후 하루 12회) |
| 설정 | `config.yaml` (main 브랜치) |
| 수집 이력·상태 | `state` 브랜치 (`state.json`, 대시보드용 `status.json`) |
| 웹 대시보드 | `dashboard/index.html` → 별도 공개 저장소의 GitHub Pages로 배포 |

---

## 설치 순서 (약 20분)

### 1) Gemini API 키 발급 (무료)
1. https://aistudio.google.com 접속 → Google 계정 로그인 → 약관 동의
2. 화면의 **Get API key** → **Create API key** (프로젝트 선택 창이 나오면 새 프로젝트 생성)
3. `AIza…`로 시작하는 키를 복사해 둡니다.
4. **결제(Billing)를 연결하지 마세요.** 연결하지 않으면 무료 등급으로 유지됩니다.
   - 무료 등급은 입력 내용이 Google 제품 개선에 쓰일 수 있습니다 → 이 봇은 공개 채널 뉴스 본문만 보내고, Watchlist·설정은 보내지 않습니다.

### 1-2) (선택) Claude 구독 토큰 발급 — Gemini 실패 시 보조 엔진
Claude **개인 Pro/Max 구독**으로 요약합니다(API 과금 없음, 구독 사용량 차감). PC에서 1회만 하면 됩니다.
1. Claude Code 설치 (터미널)
   - Mac/Linux: `curl -fsSL https://claude.ai/install.sh | bash`
   - Windows PowerShell: `irm https://claude.ai/install.ps1 | iex`
2. 터미널에서 `claude setup-token` 실행 → 브라우저가 열리면 Claude 계정으로 로그인·승인
3. 터미널에 출력된 토큰(1년 유효)을 복사 → 아래 3)에서 `CLAUDE_CODE_OAUTH_TOKEN` 으로 등록
   - 토큰은 어디에도 자동 저장되지 않습니다. 채팅·메모·코드에 붙여넣지 마세요.

### 2) 내 텔레그램 chat_id 확인
1. 내 봇에게 아무 메시지나 보냅니다 (예: `hi`).
2. 브라우저에서 `https://api.telegram.org/bot<봇토큰>/getUpdates` 열기
3. 결과에서 `"chat":{"id":123456789,…}` 의 숫자가 chat_id 입니다.

### 3) GitHub Secrets 등록 (이 비공개 저장소)
**Settings → Secrets and variables → Actions → New repository secret** 에서 등록 (`CLAUDE_CODE_OAUTH_TOKEN`은 선택):

| 이름 | 값 |
|---|---|
| `TELEGRAM_BOT_TOKEN` | BotFather에서 받은 봇 토큰 |
| `TELEGRAM_CHAT_ID` | 2)에서 확인한 숫자 |
| `GEMINI_API_KEY` | 1)에서 발급한 키 |
| `CLAUDE_CODE_OAUTH_TOKEN` | 1-2)에서 발급한 토큰 (선택) |

### 4) 첫 실행
1. **Actions** 탭 → (처음이면 활성화 버튼) → `news-digest` → **Run workflow**
2. 1~2분 후 봇 메뉴(`/` 입력 시 명령어 목록)가 생기면 성공
3. 봇에 `/addch @채널아이디` 를 보내면 다음 실행 때 추가됩니다.

### 5) 웹 대시보드 (선택이지만 권장)
GitHub 무료 플랜에서는 비공개 저장소를 Pages로 띄울 수 없어, **화면 파일만 별도 공개 저장소**에 둡니다(설정·토큰은 공개되지 않음).
1. 공개 저장소(예: `tg-news-dashboard`)에 `dashboard/index.html` 을 `index.html` 로 올림
2. 그 저장소 **Settings → Pages → Branch: main / (root) → Save**
3. 잠시 후 `https://<아이디>.github.io/tg-news-dashboard/` 접속
4. **토큰 발급**: GitHub 우측 상단 프로필 → Settings → Developer settings → Personal access tokens → **Fine-grained tokens → Generate new token**
   - Repository access: **Only select repositories → 이 비공개 저장소 하나만**
   - Permissions: **Contents: Read and write**, **Actions: Read and write**
   - 만료일: 원하는 기간(예: 1년)
5. 대시보드 첫 화면에 `소유자/저장소이름`, 브랜치 `main`, 토큰 입력 → 연결
6. (선택) `config.yaml` 의 `dashboard_url` 에 대시보드 주소를 넣으면 봇 `/menu` 에 링크가 표시됩니다.

> 토큰은 그 기기 브라우저에만 저장됩니다. 분실·유출 시 GitHub에서 해당 토큰을 즉시 삭제(Revoke)하세요.

---

## 봇 명령어 (다음 실행 때 처리)

| 명령 | 예시 |
|---|---|
| `/menu` `/settings` | 명령어 목록 / 현재 설정 |
| `/now` · `/weekly` | 즉시 요약 · 주간 다이제스트 즉시 생성 |
| `/search 기업명` | 최근 7일 수집 메시지 검색 (LLM 미사용) |
| `/addch` `/delch` | `/addch @abc_news, @def_news` |
| `/urgent` `/high` `/exclude` | `/urgent 공개매수, 블록딜` (다른 단계에 있던 단어는 이동) |
| `/kwdel` | `/kwdel 블록딜` |
| `/watch` `/unwatch` | `/watch 삼성바이오로직스 = 삼바, 207940` |
| `/schedule` | `/schedule 08:00, 12:00, 18:00` (한국시간) |
| `/pause` | `/pause 2h`, `/pause 1d`, `/pause off` |

봇은 `TELEGRAM_CHAT_ID`(본인)의 명령에만 응답합니다.

## 동작 규칙
- **수집**: `https://t.me/s/<채널>` 웹 미리보기. 비공개 채널·미리보기 차단 채널은 수집 불가(대시보드·`/settings`에 ⚠️ 표시).
- **중복 제거**: 같은 기사 링크 또는 본문 유사도(3-gram Jaccard ≥ 0.55) → 하나로 묶고 `[채널 외 N]` 표기. LLM이 같은 사건을 추가로 묶음.
- **키워드**: 🔴 긴급 = 즉시 알림 + 리포트 상단 고정 / 🟡 중요 = 우선 배치 / ⚪ 제외 = 리포트에서 제거(건수만 표시).
- **보고 시각**: 설정 시각 이후 첫 실행(보통 +7분 내외, GitHub 혼잡 시 지연)에 발송, 2시간 넘게 밀리면 다음 보고로 이월.
- **요약 엔진**: `config.yaml`의 `llm.order`(대시보드 '요약 엔진 순서') 순서대로 시도. 키가 없거나 실패·한도 초과면 다음 엔진, 모두 실패하면 키워드 우선순위 목록(요약 없이)으로 발송.
  - Claude 엔진은 필요할 때만 Claude Code CLI를 설치해 도구(파일·명령 실행)를 모두 끈 상태로 1회 호출합니다.
- **설정 파일 오류**: 직전 정상 설정으로 계속 동작하고 봇으로 1회 알림.

## 비용
- GitHub Actions: 비공개 저장소 무료 한도(월 2,000분) 내 — 30분 주기 × 약 1분 ≈ 월 1,440분(추정).
- Gemini / GitHub Models: 무료 등급 (하루 약 5~15회 호출 예상).
- Claude: 개인 구독 사용량에서 차감(별도 과금 없음). 한도 도달 시 다음 엔진으로 자동 전환.

## 개발
```bash
pip install -r requirements.txt pytest
python -m pytest -q
```
