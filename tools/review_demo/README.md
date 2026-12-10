# 앱 심사용 가상 대상자 (review_demo)

iOS 심사자가 테스트 안전 코드를 연결했을 때 대시보드(걸음수 그래프·마지막 확인)와 알림 목록이
채워져 보이도록, 미국 서부 근무 시간에 heartbeat를 자동 전송하는 스크립트다. 이 Mac의 launchd가 10분마다 실행한다.

- 테스트 안전 코드: **현재 없음** — iOS 심사 때마다 `setup`으로 새로 발급하고, 통과하면 "완전 삭제"한다(마지막: AA8-C585, 2026-12-08 발급·12-09 삭제)
- 전송 시각(PT): 09:00 정시 안부 1회 + 12:00·15:00 수동 안부
  - 한국 시각: 01:00·04:00·07:00 (11월 1일 미국 서머타임 종료 후 02:00·05:00·08:00)
- 걸음수: 2,000~20,000 랜덤 (같은 날 수동 안부는 조금씩 증가)
- 상태 파일(기기 토큰 포함): `~/.anbu-review-demo/state.json` — 커밋·공유 금지
- 로그: `~/.anbu-review-demo/run.log` (전송했을 때만 줄이 생긴다)

아래 명령은 이 폴더에서 실행한다.

```bash
cd /Users/macmini/Project/Anbu/anbucheck-server/tools/review_demo
```

## 켜기 (자동 전송 시작)

```bash
cp kr.co.anbucheck.review-demo.plist ~/Library/LaunchAgents/
launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/kr.co.anbucheck.review-demo.plist
```

이미 켜져 있으면 `Bootstrap failed: 5`가 나온다. 정상이다.

## 끄기 (자동 전송만 멈춤, 가상 대상자는 남음)

```bash
launchctl bootout gui/$(id -u)/kr.co.anbucheck.review-demo
```

⚠️ 꺼 둔 날은 안부가 안 가므로, 연결된 보호자(심사자·샤오미)에게 예약시각 +2h(11:00 PT)에 **미수신 경고**가 간다.
심사 중에는 끄지 않는다.

## 확인

```bash
launchctl print gui/$(id -u)/kr.co.anbucheck.review-demo | grep -E "state|last exit|run interval"   # 켜져 있는지
python3 review_demo_subject.py status      # 안전 코드·오늘 전송 기록·서버 last_seen·연결된 보호자 수
tail -20 ~/.anbu-review-demo/run.log       # 전송 이력
```

샤오미 대시보드의 이 대상자 카드 "마지막 확인" 시각으로도 확인할 수 있다.

## 한 번만 수동 실행

```bash
python3 review_demo_subject.py tick        # PT 09~17시면 그 시각에 맞는 전송을 한다. 시간대 밖이면 아무것도 안 함
```

## 완전 삭제 (심사 통과 후)

```bash
launchctl bootout gui/$(id -u)/kr.co.anbucheck.review-demo
rm ~/Library/LaunchAgents/kr.co.anbucheck.review-demo.plist
python3 review_demo_subject.py teardown    # 서버에서 가상 대상자 계정 삭제 (심사자·샤오미 연결도 함께 사라진다)
```

삭제 후 다시 만들려면 `python3 review_demo_subject.py setup` → 위 "켜기". **안전 코드가 새로 발급**되므로 심사 메모도 바꿔야 한다.

삭제한 뒤에는 이 Mac 설정을 되돌린다: 시스템 설정 → 일반 → 소프트웨어 업데이트 → 자동 업데이트 ⓘ →
"macOS 업데이트 설치", "시스템 데이터 파일 및 보안 업데이트 설치" 다시 켜기.

## 주의

- 이 Mac이 꺼지면 전송도 멈춘다. FileVault가 켜져 있어 재시작 후에는 **로그인해야** 다시 돈다.
- **심사 기간에는 macOS·보안 업데이트 자동 설치를 끈다** — 자동 업데이트로 재시작되면 FileVault 때문에 로그인 전까지 전송이 멈춘다. 통과해서 "완전 삭제"하면 다시 켠다. 정전 후 자동 시작은 켜 둔다.
- 앱이 쓰는 공개 API(`/api/v1/users`, `/heartbeat`, `/devices`)만 호출하고 DB는 직접 건드리지 않는다.
