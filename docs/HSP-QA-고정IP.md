# HSP QA 고정 IP 프록시 (Oracle Always Free VM + SSH SOCKS5)

HSP QA(`merchant-qa.hashkeymerchant.com`)는 Cloudflare 허용목록에 있는 출발지 IP만 받습니다. 그래서 무료 VM 한 대에 예약 공인 IP를 붙이고, 각자의 맥에서 SSH SOCKS5 터널로 **HSP 호출만** 그 IP로 내보냅니다. 평소 브라우징과 다른 앱은 원래 연결을 그대로 씁니다.

```
맥(HSP 클라이언트) ─ socks5h://127.0.0.1:1080 ─ SSH ─▶ hsp-qa-vm (168.110.28.95) ─▶ HSP QA
맥(그 밖의 모든 앱) ───────────────────────────────▶ 원래 회선
```

## 구성 (2026-11-30 생성)

| 항목 | 값 |
|---|---|
| 리전 | Japan East (Tokyo) · `ap-tokyo-1` · NRT (테넌시 홈 리전) |
| VM | `hsp-qa-vm` · `VM.Standard.E2.1.Micro` (Always Free) · 메모리 1GB · AD-1 |
| 이미지 | Canonical Ubuntu 24.04 Minimal (`2026.11.05-0`) |
| 부팅 디스크 | 기본 46.6GB (무료 블록 스토리지 200GB 안) |
| 네트워크 | VCN `hsp-qa-vcn` · 공개 서브넷 `hsp-qa-public-subnet` (10.0.0.0/24) · 인터넷 게이트웨이 · 라우팅 0.0.0.0/0 → IGW |
| 예약 공인 IP | `hsp-qa-ip` = **168.110.28.95** → VM 기본 VNIC(사설 10.0.0.30)에 연결 |
| 관리 계정 | `ubuntu` · 키 `~/.ssh/hsp-qa-vm_ed25519` (이 맥에만 있음) |
| 호스트 키 | ED25519 `SHA256:tm2uOWk5tKyRCYuib8rC/o7FY37QbYcS0trSX4eYjis` (`~/.ssh/hsp-qa-vm_known_hosts`) |
| 협업자 계정 | `collab` · 쉘 없음, 포트 포워딩만 허용 |

비용:
- VM, 디스크, VCN은 Always Free 범위 안입니다.
- 공인 IP는 Oracle 가격표에 과금 항목이 없습니다.
- 콘솔의 "예상 비용" 화면은 부팅 디스크를 정가 기준 $2.76/월로 표시합니다. 하지만 그 화면 스스로 tier(무료 한도) 가격은 반영하지 않는다고 적혀 있습니다.
- 계정을 유료로 전환하지 않는 한 과금되지 않습니다.

## 내 맥

시작 (`127.0.0.1:1080` 에서만 열림):

```bash
ssh -f -N -M -S ~/.ssh/hsp-qa-vm.ctl -D 127.0.0.1:1080 -i ~/.ssh/hsp-qa-vm_ed25519 -o IdentitiesOnly=yes -o UserKnownHostsFile=~/.ssh/hsp-qa-vm_known_hosts -o ExitOnForwardFailure=yes -o ServerAliveInterval=30 -o ServerAliveCountMax=3 ubuntu@168.110.28.95
```

상태:

```bash
ssh -S ~/.ssh/hsp-qa-vm.ctl -O check ubuntu@168.110.28.95
```

종료:

```bash
ssh -S ~/.ssh/hsp-qa-vm.ctl -O exit ubuntu@168.110.28.95
```

출발지 확인 — `{"ip":"168.110.28.95"}` 이면 성공입니다.

```bash
curl --noproxy "" --proxy socks5h://127.0.0.1:1080 'https://api.ipify.org?format=json'
```

HSP를 호출하는 클라이언트에 줄 프록시 주소: **`socks5h://127.0.0.1:1080`**
- 이 저장소의 게이트웨이(live 브리지): `.env` 에 `HSP_PROXY_URL=socks5h://127.0.0.1:1080`. HSP 호출만 프록시로 나갑니다(`httpx[socks]` 필요, `scripts/setup.sh` 가 설치).
- 접근 점검: `.venv/bin/python scripts/hsp-live-check.py --proxy socks5h://127.0.0.1:1080`
- curl: `--proxy socks5h://127.0.0.1:1080`. `h` 는 DNS도 VM에서 풀게 합니다.

맥이 잠자기에 들어가거나 네트워크가 바뀌면 터널이 끊길 수 있습니다. 끊기면 약 90초 안에 ssh가 스스로 종료하니, 시작 명령을 다시 실행합니다.

## 협업자

순서: 협업자가 키를 만들어 공개키 한 줄을 보냄 → 내가 등록 → 협업자가 프록시를 켜고 IP 확인.
- 협업자 맥에는 따로 설치할 것이 없습니다.
- 아래 두 메시지는 메신저에 그대로 붙여넣을 수 있게 마크다운 없이 썼습니다.

### ① 먼저 보낼 메시지

```text
[HSP QA 고정 IP 프록시] 1단계: SSH 키 보내기

HSP QA API는 허용된 IP에서만 호출할 수 있어요. 그래서 고정 IP 서버(168.110.28.95)를 SSH 프록시로 거쳐서 HSP 요청만 그 IP로 내보내려고 합니다. 맥 기본 터미널만 있으면 되고, 따로 설치할 것은 없어요.

1) 이 작업 전용 SSH 키 만들기 (터미널에 붙여넣기)
ssh-keygen -t ed25519 -f ~/.ssh/hsp-qa-collab_ed25519 -C hsp-qa-collab
- passphrase는 Enter 두 번으로 비워 둬도 됩니다. 정하면 프록시를 켤 때마다 물어봐요.
- "Overwrite (y/n)?"가 나오면 같은 이름의 파일이 이미 있는 거예요. n을 누르고 알려 주세요.

2) 공개키를 클립보드에 복사해서 이 대화창에 붙여넣어 보내 주세요
pbcopy < ~/.ssh/hsp-qa-collab_ed25519.pub
- ssh-ed25519로 시작해서 hsp-qa-collab으로 끝나는 한 줄이에요.
- .pub가 없는 파일(개인키)은 절대 보내지 마세요.

등록이 끝나면 프록시 켜는 방법을 보내 드릴게요.
```

### ② 받은 공개키 등록 (내 맥)

협업자가 보낸 `ssh-ed25519 … hsp-qa-collab` 한 줄만 복사한 뒤 실행합니다.
- 파일로 받았다면 앞의 `pbpaste |` 를 빼고 끝에 `< 받은파일.pub` 를 붙입니다.
- 개인키나 공개키가 아닌 입력은 거부됩니다.

```bash
pbpaste | ssh -i ~/.ssh/hsp-qa-vm_ed25519 -o IdentitiesOnly=yes -o UserKnownHostsFile=~/.ssh/hsp-qa-vm_known_hosts ubuntu@168.110.28.95 'sudo hsp-qa-add-collab'
```

`registered: 256 SHA256:… hsp-qa-collab (ED25519)` 가 나오면 등록된 것입니다. 이어서 ③을 보냅니다.

### ③ 등록 후 보낼 메시지

```text
[HSP QA 고정 IP 프록시] 2단계: 프록시 켜기

공개키 등록했어요. 아래 순서대로 해 주세요.

1) 프록시 켜기
ssh -f -N -M -S ~/.ssh/hsp-qa-collab.ctl -D 127.0.0.1:1080 -i ~/.ssh/hsp-qa-collab_ed25519 -o IdentitiesOnly=yes -o ExitOnForwardFailure=yes -o ServerAliveInterval=30 collab@168.110.28.95
- 처음 한 번은 "Are you sure you want to continue connecting (yes/no/[fingerprint])?"라고 물어요. yes 대신 아래 서버 지문을 붙여넣고 Enter를 누르세요. 지문이 맞을 때만 접속됩니다.
SHA256:tm2uOWk5tKyRCYuib8rC/o7FY37QbYcS0trSX4eYjis
- 같은 질문이 또 나오면 지문이 다르다는 뜻이에요. no를 입력하고 알려 주세요.
- 아무 메시지 없이 프롬프트로 돌아오면 정상이에요. 백그라운드에서 계속 동작합니다.

2) 고정 IP로 나가는지 확인
curl --noproxy "" --proxy socks5h://127.0.0.1:1080 'https://api.ipify.org?format=json'
→ {"ip":"168.110.28.95"}가 나오면 성공이에요.

3) HSP QA를 호출할 때 프록시 지정
프록시 주소: socks5h://127.0.0.1:1080
- curl: --proxy socks5h://127.0.0.1:1080 추가
- Python: httpx[socks] 또는 requests[socks]를 설치하고 위 주소를 프록시로 지정
- 우리 게이트웨이: .env에 HSP_PROXY_URL=socks5h://127.0.0.1:1080
프록시를 지정한 요청만 고정 IP로 나가요. 브라우저와 다른 앱은 평소 연결 그대로예요.

4) 켜져 있는지 확인 → "Master running"이 나오면 켜져 있는 거예요
ssh -S ~/.ssh/hsp-qa-collab.ctl -O check collab@168.110.28.95

5) 끄기
ssh -S ~/.ssh/hsp-qa-collab.ctl -O exit collab@168.110.28.95

문제가 생기면
- 잠자기나 와이파이 변경 뒤 응답이 없으면: 5) 끄기 후 1)을 다시 실행하세요.
- "Address already in use": 이미 켜져 있거나 다른 프로그램이 1080 포트를 쓰는 중이에요. 4)로 먼저 확인해 보고, 다른 프로그램이면 명령과 프록시 주소의 1080을 1081 같은 번호로 함께 바꾸세요.
- "Permission denied (publickey)": 아직 등록이 안 된 상태예요. 알려 주세요.
- HSP QA가 403을 돌려주면: HSP 쪽 IP 허용 등록이 아직 안 끝난 거예요. 2)의 IP 확인이 맞으면 설정은 정상입니다.
- 이 계정은 프록시 전용이라 서버 쉘에는 들어갈 수 없어요.
```

협업자 접근 회수:

```bash
ssh -i ~/.ssh/hsp-qa-vm_ed25519 -o IdentitiesOnly=yes -o UserKnownHostsFile=~/.ssh/hsp-qa-vm_known_hosts ubuntu@168.110.28.95 'sudo truncate -s 0 /home/collab/.ssh/authorized_keys'
```

## 주의

- **유휴 회수**: Oracle은 7일 동안 CPU(95번째 백분위)와 네트워크 사용률이 모두 20% 미만인 Always Free VM을 회수할 수 있습니다. 프록시만 쓰는 VM은 이 조건에 걸리기 쉽습니다.
  - 터널이 안 열리면 콘솔에서 `hsp-qa-vm` 상태를 확인합니다.
  - 정지돼 있으면 Start를 누릅니다.
  - 없어졌으면 같은 사양으로 다시 만들고 `hsp-qa-ip` 를 다시 연결합니다.
  - 예약 IP는 VM과 따로 유지되므로, HSP에 등록한 주소는 바뀌지 않습니다.
- 고정 IP가 보이는 것과 HSP가 허용한 것은 별개입니다.
  - 허용 전에는 프록시를 거쳐도 HSP QA가 Cloudflare 403을 돌려줍니다.
  - 허용 여부는 `hsp-live-check.py --proxy …` 의 "HSP 앱 계층 도달" 표시로 확인합니다.

## 정리 순서 (QA 종료 시)

1. HashKey에 168.110.28.95 를 허용목록에서 빼 달라고 요청하고, 제거됐는지 확인합니다. **예약 IP를 지우기 전에 먼저 합니다.** 지운 IP는 다른 Oracle 고객에게 다시 배정될 수 있습니다.
2. 본인과 협업자가 각자 프록시를 종료합니다(`-O exit`).
3. Oracle 콘솔 → Compute → Instances → `hsp-qa-vm` → Actions → Terminate 를 누릅니다. "Permanently delete the attached boot volume" 을 체크하면 부팅 디스크도 함께 지워집니다.
4. Networking → IP management → Reserved public IPs → `hsp-qa-ip` → Delete.
5. (권장) Networking → Virtual cloud networks → `hsp-qa-vcn` → Delete. 서브넷, 인터넷 게이트웨이, 라우팅 테이블, 보안 목록도 같이 지워집니다.
6. 다음 목록이 모두 비었는지 확인합니다.
   - Instances (Terminated 표시는 괜찮음)
   - Block Storage → Boot volumes
   - Reserved public IPs
   - VCN
7. 맥에서 `~/.ssh/hsp-qa-vm_ed25519`, `~/.ssh/hsp-qa-vm_ed25519.pub`, `~/.ssh/hsp-qa-vm_known_hosts` 를 지웁니다. `.env` 의 `HSP_PROXY_URL` 도 뺍니다. 협업자도 자기 키와 서버 접속 기록을 지웁니다(`rm ~/.ssh/hsp-qa-collab_ed25519 ~/.ssh/hsp-qa-collab_ed25519.pub && ssh-keygen -R 168.110.28.95`).
