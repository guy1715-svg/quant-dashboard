"""
📡 매크로 + 수급 상시 감시 → 텔레그램 폰 알림 (대시보드 안 켜도 백그라운드로 동작)

알림 종류:
  1) 매크로 국면 개선  🔴리스크오프 → 🟡중립/🟢진입허용
  2) 🚀 전조 시그널    섹터 자금 대이동(이탈원→유입처) + 매크로 정상
  3) 🥇 A급 종목       자금 유입처 × 연기금 포착 교집합(신규 등장 시)

데이터:
  - 매크로: yfinance (NQ=F/^SOX/NVDA/AVGO/MU/CL=F)  ← 항상 동작
  - 수급(전조·A급): KIS API  ← .streamlit/secrets.toml 의 KIS_APP_KEY/KIS_APP_SECRET 필요
    · 연기금 겹침은 pension_track_log.json(대시보드가 쌓는 파일) 사용

사용법 (윈도우):
  1) pip install yfinance requests
  2) set TELEGRAM_BOT_TOKEN=봇토큰
     set TELEGRAM_CHAT_ID=내chat_id
  3) py macro_watcher.py --interval 300
  (start_watcher.bat 더블클릭으로도 실행 가능)
"""
import os
import sys
import json
import time
import atexit
import argparse
import datetime
import tempfile
import traceback
import warnings
import subprocess
import logging
warnings.filterwarnings("ignore")
# [V25.6x] google-genai SDK가 generate_content 직접 호출 시 매번 찍는 "AFC 비권장" 안내 로그 억제
#   — 에러 아닌 정보성 문구인데 크래시 로그 직후 보면 오해하기 쉬워 소음 제거.
for _gl in ("google_genai", "google.genai", "google.generativeai"):
    logging.getLogger(_gl).setLevel(logging.ERROR)

# [V25.22] stdout/stderr을 UTF-8로 강제 — GUI/일반 콘솔(cp949)에서 print(—·특수문자) 크래시 방지.
#   (tools.bat은 chcp 65001로 됐지만 GUI subprocess·기본 콘솔은 cp949라 UnicodeEncodeError 발생)
for _s in (sys.stdout, sys.stderr):
    try:
        _s.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

try:
    import requests
except ImportError:
    print("requests 필요: py -m pip install requests"); sys.exit(1)
try:
    import yfinance as yf
except ImportError:
    print("yfinance 필요: py -m pip install yfinance"); sys.exit(1)

BASE = os.path.dirname(os.path.abspath(__file__))
STATE_FILE = os.path.join(BASE, "macro_watcher_state.json")
LOCK_FILE = os.path.join(BASE, "macro_watcher.lock")
_LOCK_STALE_SEC = 600   # [V26.2] 사용자 제보 — 감시가 중복 실행돼 텔레그램이 두 번씩 오는 문제.
                        # 윈도우 TerminateProcess(tools_gui "감시 중지")는 정상종료 훅을 안 태우므로
                        # atexit을 믿을 수 없음 — '파일 존재'가 아니라 'mtime이 최근인가(하트비트)'로
                        # 판정해야 강제종료 후에도 다음 실행이 스스로 회복됨(루프 최대주기 180초·
                        # 촘촘구간 60초보다 충분히 넉넉하게 600초).


def _acquire_watch_lock():
    """감시 루프 진입 직전 1회 호출. 최근(600초 내) 갱신된 락이 있으면 이미 다른 감시가
    켜져 있다고 보고 False. 락 파일을 못 쓰는 환경(권한 등)이면 중복차단보다 정상동작을 우선해 True."""
    try:
        if os.path.exists(LOCK_FILE) and (time.time() - os.path.getmtime(LOCK_FILE)) < _LOCK_STALE_SEC:
            return False
        with open(LOCK_FILE, "w") as f:
            f.write(str(os.getpid()))
        return True
    except OSError:
        return True


def _touch_watch_lock():
    """루프 반복마다 호출 — 락 파일 mtime을 갱신해 '아직 살아있음'을 기록(하트비트)."""
    try:
        os.utime(LOCK_FILE, None)
    except OSError:
        pass


def _release_watch_lock():
    """정상 종료 시(atexit) 락 해제 — 강제종료(윈도우 TerminateProcess 등) 때는 호출 안 될 수 있으나
    그 경우도 _LOCK_STALE_SEC 지나면 자동 회복되므로 안전."""
    try:
        os.remove(LOCK_FILE)
    except OSError:
        pass
# secrets.toml 탐색 후보: 프로젝트 .streamlit → 홈 .streamlit
SECRETS_CANDIDATES = [
    os.path.join(BASE, ".streamlit", "secrets.toml"),
    os.path.join(os.path.expanduser("~"), ".streamlit", "secrets.toml"),
]
SECRETS_FILE = next((p for p in SECRETS_CANDIDATES if os.path.exists(p)), SECRETS_CANDIDATES[0])
PENSION_FILE = os.path.join(BASE, "pension_track_log.json")
KIS_BASE = "https://openapi.koreainvestment.com:9443"

NQ_BLOCK, NQ_GO, WTI_RISK = -0.2, 0.5, 2.0

# [V25.65] 20일선 이격(과열도) 공용 기준 — 감사 결과, 같은 '과열' 개념을 함수마다 7/10/12%로
# 제각각 판정해서 이격 +8~11% 종목에 한 함수는 "추격금지"·다른 함수는 "지금 매수"를 동시에
# 보내던 모순이 있었음. `_deep_stock`(종목해석)이 이미 쓰던 라벨 기준(과열=7%·심한과열=12%)에
# 나머지 함수들을 맞춤 — 새 숫자를 만들지 않고 기존에 이미 있던 기준으로 통일.
DISP_WARN = 7.0     # 이격 +7%↑ = "과열 주의"(소량·타이트 손절 권고 등급)
DISP_BLOCK = 12.0   # 이격 +12%↑ = "심한 과열"(신규 추격 완전 차단 등급)

# 코스피200 선물 근월물 단축코드(KIS 국내선물옵션 inquire-price용) — 분기 만기(3·6·9·12월 두번째 목요일)마다 롤오버.
# 만기 지나면 KIS 공식 예시 코드 갱신(예: 101W09→차월물)하거나 kospi_fut.json로 덮어쓰기. 잘못되면 데이터 None(가짜 안 씀).
KOSPI200_FUT_CODE = "101W09"
KOSPI_FUT_CFG = os.path.join(BASE, "kospi_fut.json")

# 섹터 구성(대시보드 _BRIEF_SECTORS 동일)
SECTORS = {
    "반도체": [("000660", "SK하이닉스"), ("005930", "삼성전자"), ("042700", "한미반도체")],
    "2차전지": [("373220", "LG에너지솔루션"), ("006400", "삼성SDI"), ("247540", "에코프로비엠")],
    "바이오": [("207940", "삼성바이오로직스"), ("068270", "셀트리온"), ("196170", "알테오젠")],
    "방산/우주": [("012450", "한화에어로스페이스"), ("047810", "한국항공우주"), ("272210", "한화시스템")],
    "원전/우라늄": [("034020", "두산에너빌리티"), ("052690", "한전기술"), ("051600", "한전KPS")],
    "인터넷/빅테크": [("035420", "NAVER"), ("035720", "카카오")],
}


def _sector_companions(code):
    """[7.119] 사용자 요청("특정 종목 속보가 뜨면 같은 테마의 다른 종목들도 같이 알려줌") —
    SECTORS(6대 거시테마, KIS 호출 없는 정적 목록)에서 이 종목이 속한 테마와 같은 테마의
    동반종목을 찾는다. 새 테마·키워드 매핑을 만들지 않고 이미 있는 SECTORS 그대로 재사용
    (HANDOFF "대장주 갭업 시 세부테마 2등주 자동추적"은 MLCC급 세부 매핑이 필요해 과최적화
    위험으로 보류해둔 항목이지만, 이건 그보다 훨씬 거친 수준 — 기존 6대 거시테마 멤버십만
    보여주는 것이라 새로 끼워맞추는 게 없음). 반환 (테마명, [(code,name),...]) — 속하는
    테마가 없으면 (None, [])."""
    for _theme, _stocks in SECTORS.items():
        if code in {c for c, _n in _stocks}:
            return _theme, [(c, n) for c, n in _stocks if c != code]
    return None, []


# ── 유틸 ────────────────────────────────────────────────────────────────────
def _to_int(v, d=0):
    try:
        if v is None:
            return d
        s = str(v).replace(",", "").replace("+", "").strip()
        return int(float(s)) if s not in ("", "-", "N/A", "None") else d
    except Exception:
        return d


def _atomic_write_json(path, obj, indent=None):
    """[실전투자 안정성] JSON을 임시파일에 쓴 뒤 os.replace로 원자적 교체.
    감시 중지·정전·강제종료가 저장 도중 발생해도 절반만 써진 파일이 남지 않게 함
    (기존 방식은 쓰기 중 죽으면 파일이 깨지고, load 쪽 except가 조용히 {}로 리셋해
    당일 중복알림·성적기록(signal_scorecard 등) 유실을 못 알아채는 문제가 있었음).
    반환: 성공 True / 실패 False."""
    _d = os.path.dirname(path) or "."
    _tmp = None
    try:
        with tempfile.NamedTemporaryFile("w", encoding="utf-8", dir=_d, delete=False,
                                         suffix=".tmp") as f:
            _tmp = f.name
            json.dump(obj, f, ensure_ascii=False, indent=indent)
        os.replace(_tmp, path)                          # 같은 파일시스템 내 rename = 원자적(Windows도 3.3+ 지원)
        return True
    except Exception as _e:
        print(f"[저장 진단] {os.path.basename(path)} 저장 실패: {type(_e).__name__}: {_e}")
        if _tmp and os.path.exists(_tmp):
            try:
                os.remove(_tmp)
            except OSError:
                pass
        return False


def _atomic_write_text(path, text):
    """_atomic_write_json과 동일한 원자적 교체를 텍스트 파일(market_review.md 등)에 적용."""
    _d = os.path.dirname(path) or "."
    _tmp = None
    try:
        with tempfile.NamedTemporaryFile("w", encoding="utf-8", dir=_d, delete=False,
                                         suffix=".tmp") as f:
            _tmp = f.name
            f.write(text)
        os.replace(_tmp, path)
        return True
    except Exception as _e:
        print(f"[저장 진단] {os.path.basename(path)} 저장 실패: {type(_e).__name__}: {_e}")
        if _tmp and os.path.exists(_tmp):
            try:
                os.remove(_tmp)
            except OSError:
                pass
        return False


def load_state():
    try:
        with open(STATE_FILE, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def save_state(d):
    _atomic_write_json(STATE_FILE, d)


# [1단계] 초고속 웹 속보판(live_dashboard.html)이 읽을 스냅샷 — 매 루프마다 최신값 저장.
#   대시보드(Streamlit)의 무거운 재계산/콜드스타트를 우회해 <1초 로딩을 가능케 한다.
SNAPSHOT_FILE = os.path.join(BASE, "snapshot.json")


def save_snapshot(snap):
    _atomic_write_json(SNAPSHOT_FILE, snap)


# [1단계-b] snapshot.json을 GitHub 'data' 브랜치에 업로드 → GitHub Pages 속보판이 읽는다.
#   git 설치와 무관하게 동작하도록 GitHub Contents API 사용. 필요 환경변수:
#     GITHUB_TOKEN : repo 권한 Personal Access Token (start_watcher.bat에서 set)
#     GH_REPO      : "owner/repo" (기본 guy1715-svg/quant-dashboard)
#   토큰 없으면 조용히 건너뜀(로컬 파일만 갱신) → 텔레그램/수급 로직엔 영향 없음.
import base64 as _b64

_GH_REPO   = os.environ.get("GH_REPO", "guy1715-svg/quant-dashboard")
_GH_BRANCH = os.environ.get("GH_DATA_BRANCH", "data")
_gh_warned = {"done": False}


def _gh_headers(token):
    return {"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json"}


def _gh_hint(code):
    return {401: "토큰이 틀렸거나 만료(재발급 필요)",
            403: "권한 부족 — classic PAT면 'repo' 체크, fine-grained면 이 저장소 선택 + Contents: Read and write",
            404: "저장소 접근 불가 — GH_REPO 오타이거나 토큰에 이 저장소 권한 없음"}.get(code, "")


def _gh_ensure_branch(token):
    """data 브랜치가 없으면 기본 브랜치 HEAD에서 생성. 이미 있으면 무시. 실패 시 원인 출력."""
    base = f"https://api.github.com/repos/{_GH_REPO}"
    try:
        r = requests.get(f"{base}/git/ref/heads/{_GH_BRANCH}", headers=_gh_headers(token), timeout=8)
        if r.status_code == 200:
            return True
        # 저장소 접근/기본 브랜치 확인
        rp = requests.get(base, headers=_gh_headers(token), timeout=8)
        if rp.status_code != 200:
            print(f"   ↳ 저장소 조회 실패 {rp.status_code}: {_gh_hint(rp.status_code)} (repo={_GH_REPO})")
            return False
        default = rp.json().get("default_branch", "main")
        head = requests.get(f"{base}/git/ref/heads/{default}", headers=_gh_headers(token), timeout=8)
        sha = head.json().get("object", {}).get("sha") if head.status_code == 200 else None
        if not sha:
            print(f"   ↳ 기본 브랜치({default}) HEAD 조회 실패 {head.status_code}")
            return False
        cr = requests.post(f"{base}/git/refs", headers=_gh_headers(token), timeout=8,
                           json={"ref": f"refs/heads/{_GH_BRANCH}", "sha": sha})
        if cr.status_code in (200, 201):
            print(f"   ↳ '{_GH_BRANCH}' 브랜치 생성 완료")
            return True
        print(f"   ↳ 브랜치 생성 실패 {cr.status_code}: {cr.json().get('message','')[:80]} · {_gh_hint(cr.status_code)}")
        return False
    except Exception as e:
        print("   ↳ 브랜치 확인 오류:", e)
        return False


def push_snapshot_github(json_str, filename="snapshot.json"):
    """[V26.9] filename 파라미터 추가 — snapshot.json 외에 pick_history.json도 같은 방식으로
    'data' 브랜치에 올리기 위해 일반화(대시보드가 클라우드에서 로컬 pick_history.json에
    접근 못 해 '종배픽·재료등급' 탭·장세판독이 항상 빈 상태였던 문제 대응)."""
    token = os.environ.get("GITHUB_TOKEN")
    if not token:
        if not _gh_warned["done"]:
            print("ℹ️ GITHUB_TOKEN 미설정 — 스냅샷 GitHub 업로드 건너뜀(로컬 파일만). 웹 속보판 쓰려면 토큰 설정.")
            _gh_warned["done"] = True
        return
    base = f"https://api.github.com/repos/{_GH_REPO}/contents/{filename}"
    try:
        # 기존 파일 sha 조회(업데이트에 필요). 없으면(404) 신규 생성.
        g = requests.get(f"{base}?ref={_GH_BRANCH}", headers=_gh_headers(token), timeout=8)
        sha = g.json().get("sha") if g.status_code == 200 else None
        if g.status_code == 404 and not _gh_ensure_branch(token):
            print("⚠️ data 브랜치 생성 실패 — 토큰 권한(repo) 확인 필요"); return
        payload = {
            "message": f"data: {filename} {datetime.datetime.utcnow().strftime('%m/%d %H:%M')}Z",
            "content": _b64.b64encode(json_str.encode("utf-8")).decode("ascii"),
            "branch": _GH_BRANCH,
        }
        if sha:
            payload["sha"] = sha
        p = requests.put(base, headers=_gh_headers(token), json=payload, timeout=10)
        if p.status_code in (200, 201):
            if not _gh_warned.get("ok"):
                print(f"✅ 스냅샷 업로드 OK → {_GH_REPO} ({_GH_BRANCH} 브랜치)"); _gh_warned["ok"] = True
        else:
            print(f"⚠️ 스냅샷({filename}) 업로드 실패 {p.status_code}: {p.json().get('message','')[:80]} · {_gh_hint(p.status_code)}")
    except Exception as e:
        print("스냅샷 업로드 오류:", e)


_ALERT_FEED = []      # [V13.2] 모든 텔레그램 알람의 당일 버퍼 — 메인 루프가 스냅샷으로 flush(대시보드 타임라인용)


def _send_telegram_one(token, chat_id, text):
    """[7.141] send_telegram의 기존 본문을 그대로 분리 — 채팅방 1개에 보내는 로직만 담당
    (재시도·청크분할 동작은 전혀 안 바꿈). 여러 채팅방 동시발송(send_telegram)이 이 함수를
    채팅방 수만큼 호출."""
    # [실전투자 안전장치] 텔레그램이 유일한 알림 채널인데 재시도가 없어서, 순간 네트워크 끊김·
    # 텔레그램 서버 일시 5xx 한 번에 손절 알림 같은 중요 메시지가 그냥 유실됐음. 청크별 최대 3회 재시도.
    _ok = False
    try:
        # [V21.8] POST 방식 + 4096자 초과 자동 분할 — 긴 브리핑(뉴스+차트검증)도 안전 전송.
        #   (기존 GET은 긴 한글 URL 초과로 전송 실패/누락 발생)
        _chunks = []
        _t = text or ""
        while _t:
            _chunks.append(_t[:3900]); _t = _t[3900:]
        _ok = True
        for _c in _chunks:
            _seg_ok = False
            for _attempt in range(3):
                try:
                    _r = requests.post(f"https://api.telegram.org/bot{token}/sendMessage",
                                       data={"chat_id": chat_id, "text": _c}, timeout=8)
                    _seg_ok = bool(_r.status_code == 200 and (_r.json() or {}).get("ok"))
                    if _seg_ok:
                        break
                    print(f"텔레그램 전송 실패({_attempt+1}/3): HTTP {_r.status_code} {_r.text[:200]}")
                except Exception as _re2:
                    print(f"텔레그램 전송 예외({_attempt+1}/3): {type(_re2).__name__}: {_re2}")
                if _attempt < 2:
                    time.sleep(2)
            if not _seg_ok:
                _ok = False
                break
    except Exception as e:
        print("텔레그램 전송 실패:", e)
        _ok = False
    return _ok


def send_telegram(token, chat_id, text):
    """[7.141] 사용자 요청 — "지인 초대가 안 돼서 새로 그룹 채팅방을 만들었는데 거기도
    메세지가 오게 할 수 있냐". TELEGRAM_CHAT_ID에 쉼표로 여러 개를 넣으면("111,222") 그
    전부에게 같은 메시지를 보냄 — 수백 곳의 기존 호출부(send_telegram(token_tg, chat_id, ...))
    는 전혀 안 건드리고 이 함수 안에서만 분기. 하나라도 실패하면 전체 반환값은 False(기존과
    동일하게 '문제 있었다'는 신호는 유지하되, 성공한 채팅방엔 메시지가 정상적으로 감)."""
    _chat_ids = [c.strip() for c in str(chat_id).split(",") if c.strip()]
    if not _chat_ids:
        return False
    _ok = True
    for _cid in _chat_ids:
        if not _send_telegram_one(token, _cid, text):
            _ok = False
    # 발송 성공/실패 무관하게 피드에 1회만 기록(대시보드에서 오늘 알람 타임라인으로 표시 —
    # 채팅방 여러 개로 보내도 같은 메시지가 중복으로 찍히면 안 됨)
    try:
        _n = datetime.datetime.utcnow() + datetime.timedelta(hours=9)
        _ALERT_FEED.append({"day": _n.strftime("%Y%m%d"), "t": _n.strftime("%H:%M"), "text": text})
    except Exception:
        pass
    return _ok


# [V13.2] 통일 매수/매도 배지 — 모든 알림 첫 줄에 붙여 '지금 사라/팔라/기다려라'를 한눈에.
SIG_BUY = "🟢 매수검토"          # 단일 매수 신호
SIG_BUY_STRONG = "🟢🟢 매수(강)"  # 다중 확인·실행 타이밍(3조건·대장정렬·A급 등)
SIG_SELL = "🔴 매도·손절점검"     # 수급 이탈 등 청산 검토
SIG_CAUTION = "🔴 경계"          # 신규매수 주의(리스크↑)
SIG_WATCH = "🟡 관망"            # 보조·대기
SIG_INFO = "⚪ 정보"             # 시스템·요약


KEY_ALIASES = {"kis_app_key", "kis_key", "app_key", "kis_appkey"}
SECRET_ALIASES = {"kis_app_secret", "kis_secret", "app_secret", "kis_appsecret"}


def read_kis_keys():
    """KIS App Key/Secret 탐색 — 환경변수 → secrets.toml(프로젝트/홈, 앱과 동일 별칭·섹션). 없으면 (None,None)."""
    key = secret = None
    # 0) 환경변수(배치에서 set 가능)
    for _n in ("KIS_APP_KEY", "KIS_KEY", "APP_KEY", "KIS_APPKEY"):
        if not key and os.environ.get(_n):
            key = os.environ[_n].strip()
    for _n in ("KIS_APP_SECRET", "KIS_SECRET", "APP_SECRET", "KIS_APPSECRET"):
        if not secret and os.environ.get(_n):
            secret = os.environ[_n].strip()
    if key and secret:
        return key, secret
    try:
        data = None
        try:
            import tomllib
            with open(SECRETS_FILE, "rb") as f:
                data = tomllib.load(f)
        except Exception:
            data = None
        if isinstance(data, dict):
            def _walk(d):
                nonlocal key, secret
                for k, v in d.items():
                    kl = str(k).lower()
                    if isinstance(v, dict):
                        _walk(v)
                    elif kl in KEY_ALIASES and not key and isinstance(v, str):
                        key = v.strip()
                    elif kl in SECRET_ALIASES and not secret and isinstance(v, str):
                        secret = v.strip()
            _walk(data)
        if not (key and secret):   # tomllib 실패/부재 → 라인 파싱 폴백
            with open(SECRETS_FILE, encoding="utf-8") as f:
                for line in f:
                    if "=" not in line or line.strip().startswith("#"):
                        continue
                    name = line.split("=", 1)[0].strip().lower()
                    val = line.split("=", 1)[1].strip().strip('"').strip("'")
                    if name in KEY_ALIASES and not key:
                        key = val
                    elif name in SECRET_ALIASES and not secret:
                        secret = val
    except Exception:
        pass
    return key, secret


# ── 매크로 ──────────────────────────────────────────────────────────────────
def _pct(sym, _retry=True):
    # [실사용 발견] 실제로 NQ=F·^SOX·NVDA 등 활성 종목 전부가 동시에 "possibly delisted"로
    # 실패하는 경우 확인 — yfinance/Yahoo 쪽 일시적 네트워크·레이트리밋일 가능성이 높아 1회 재시도.
    try:
        fi = yf.Ticker(sym).fast_info
        l, p = float(fi.last_price), float(fi.previous_close)
        if l > 0 and p > 0:
            return (l / p - 1) * 100
    except Exception:
        if _retry:
            time.sleep(1)
            return _pct(sym, _retry=False)
    return None


def _hist_pct(sym, _retry=True):
    """일봉 종가 2개로 전일대비% — fast_info.previous_close가 튀는 지수(코스피 등)용 안정 산출."""
    try:
        h = yf.Ticker(sym).history(period="5d")["Close"].dropna()
        if len(h) >= 2:
            return (float(h.iloc[-1]) / float(h.iloc[-2]) - 1) * 100
    except Exception:
        if _retry:
            time.sleep(1)
            return _hist_pct(sym, _retry=False)
    return None


def _wti_pct():
    return _hist_pct("CL=F")


def _us_fut_pct(state, now_kst, ttl=600):
    """[V25.33] 나스닥100 선물 전일대비%(10분 캐시) — 눌림/낙주 '오버나이트 게이트'용.
    강의: 눌림 홀딩은 밤사이 미국장이 받쳐줄 때만. 한국 장중 NQ=F=오늘밤 미국장 방향 선반영. None 가능."""
    c = state.get("_usfut_cache") or {}
    ts = int(now_kst.timestamp())
    if c.get("ts") and (ts - c["ts"]) < ttl and "nq" in c:
        return c["nq"]
    nq = _pct("NQ=F")
    state["_usfut_cache"] = {"ts": ts, "nq": nq}
    return nq


def _overnight_note(nq):
    """미국선물%로 오버나이트(홀딩) 여건 한 줄. (태그문자열, 홀딩가능bool)."""
    if nq is None:
        return "", True                                   # 데이터 없음 → 판단보류(막지 않음)
    if abs(nq) < 0.05:                                    # [V25.45] 사실상 0 = 미국 휴장/데이터없음 → '약세' 오해 방지
        return "\n🌙 미국선물 데이터 없음(미 휴장 가능) — 오버나이트 판단 보류", True
    if nq <= -0.7:
        return f"\n🌙 미국선물 {nq:+.1f}% 약세 — 오버나이트 비권장, 당일 청산 우선", False
    if nq >= 0.2:
        return f"\n🌙 미국선물 {nq:+.1f}% — 홀딩 여건 OK(눌림 종배 가능)", True
    return f"\n🌙 미국선물 {nq:+.1f}% 보합 — 홀딩은 소량만", True


def compute_macro(kis_token=None, kis_key=None, kis_secret=None):
    nq, sox = _pct("NQ=F"), _pct("^SOX")
    peers = [x for x in (_pct("NVDA"), _pct("AVGO"), _pct("MU")) if x is not None]
    wti = _wti_pct()
    ups = sum(1 for v in peers if v > 0)
    semi_sync = (sox is not None and sox > 0) and (len(peers) > 0 and ups >= max(1, round(len(peers) * 0.6)))
    riskoff = (wti is not None and wti >= WTI_RISK)
    # [SOX 방어막] K-국장은 반도체 시총 비중 커 SOX 급락에 종속 동조 → −5% 폭락=차단 / −3% 조정=경고
    sox_crash = (sox is not None and sox <= -5.0)
    sox_warn  = (sox is not None and sox <= -3.0)
    # [SOX 예외] 나스닥이 '완만한 음전'(NQ_BLOCK~-0.8%)뿐인데 SOX가 강세(+1%↑)면 반도체 장세로 보고
    #   리스크오프→중립으로 완화(반도체 선별 서치 허용). WTI 리스크오프·SOX 폭락·나스닥 급락(-0.8%↓)은 차단 유지.
    sox_strong = (sox is not None and sox >= 1.0)
    nq_mild = (nq is not None and NQ_BLOCK >= nq > -0.8)
    sox_rescue = (nq_mild and sox_strong and semi_sync and not riskoff and not sox_crash)
    # [V24.9] fail-safe — 미국 3대 지표(나스닥·SOX·WTI)가 전부 None(데이터 outage)이면
    #   킬스위치가 '중립(sev1)'으로 열려버리는 fail-open 방지: 보수적으로 sev=2(신규매수 억제).
    if nq is None and sox is None and wti is None:
        _us = "미국지표 조회 실패(데이터 지연·보수적 차단)"
        ks_fs = _kospi_index_kis(kis_token, kis_key, kis_secret)
        if ks_fs is None:
            ks_fs = _hist_pct("^KS11")
            if ks_fs is not None and abs(ks_fs) > 4.0:
                ks_fs = None
        ewy_fs = _pct("EWY"); fxl_fs, fxc_fs = _level("USDKRW=X")
        _kr_fs = ("코스피 " + (f"{ks_fs:+.2f}%" if ks_fs is not None else "—")
                  + " · 야간(EWY) " + (f"{ewy_fs:+.2f}%" if ewy_fs is not None else "—")
                  + " · 환율 " + (f"{fxl_fs:,.0f}({fxc_fs:+.2f}%)" if (fxl_fs is not None and fxc_fs is not None) else "—"))
        return 2, "🔴 데이터 outage · 신규매수 보수적 차단(지표 조회 실패)", f"🇺🇸 미국(밤) {_us}\n🇰🇷 한국    {_kr_fs}", "outage"
    if (riskoff or (nq is not None and nq <= NQ_BLOCK) or sox_crash) and not sox_rescue:
        sev = 2
        text = "🔴 리스크오프 · 신규매수 차단" + (f" (반도체 폭락 SOX {sox:+.1f}%)" if sox_crash else "")
    elif sox_rescue:
        sev = 1
        text = f"🟠 나스닥 약보합({nq:+.1f}%)이나 SOX 강세({sox:+.1f}%) — 반도체 선별 진입"
    elif (nq is not None and nq >= NQ_GO) and semi_sync and not sox_warn:
        sev, text = 0, "🟢 진입 허용 (매크로 3대 양호)"
    elif sox_warn:
        sev, text = 1, f"🟠 경고 · 반도체 조정(SOX {sox:+.1f}%) — 한도 50%"
    else:
        sev, text = 1, "🟡 중립 · 선별 진입"
    # [V25.45] 미국 휴장/데이터없음 감지 — 24시간 거래되는 NQ선물·WTI가 둘 다 사실상 0.00%면
    #   미국 휴장(예: 노동절·추수감사절) 또는 데이터 스테일. SOX(지수)는 휴장일에도 직전 종가라 오해 유발 → 라벨로 명시.
    _us_stale = (nq is not None and wti is not None and abs(nq) < 0.05 and abs(wti) < 0.05)
    if _us_stale:
        _us = f"🌙미국 휴장/데이터없음(판단보류) · SOX {sox:+.2f}%(스테일)" if sox is not None else "🌙미국 휴장/데이터없음(판단보류)"
    else:
        _us = (f"나스닥 {nq:+.2f}% · SOX {sox:+.2f}% · WTI {wti:+.2f}%"
               if None not in (nq, sox, wti) else "미국지표 대기")
    # [V20.1] 코스피 주간(^KS11)·야간 프록시(EWY 美상장 한국ETF)·원달러 환율 추가.
    #   EWY=한국 밤(美장중) 거래 → 익일 갭 선행. 환율↑=외국인 이탈 압력.
    #   코스피는 fast_info.previous_close가 튀는 케이스(+5%대 오류) 있어 히스토리 기반으로 산출.
    # [V24.9] 코스피는 KIS 지수 우선(yfinance ^KS11 하루 지연 버그 회피), 실패 시 yfinance 폴백
    ks = _kospi_index_kis(kis_token, kis_key, kis_secret)
    if ks is None:
        ks = _hist_pct("^KS11")
        if ks is not None and abs(ks) > 4.0:          # 코스피 하루 ±4% 초과=데이터 이상 → 표기 제외
            ks = None
    ewy = _pct("EWY")
    fxl, fxc = _level("USDKRW=X")
    _kr = ("코스피 " + (f"{ks:+.2f}%" if ks is not None else "—")
           + " · 야간(EWY) " + (f"{ewy:+.2f}%" if ewy is not None else "—")
           + " · 환율 " + (f"{fxl:,.0f}({fxc:+.2f}%)" if (fxl is not None and fxc is not None) else "—"))
    # 미국(밤)/한국 두 그룹으로 줄 분리 — 한눈에 구분되게(heartbeat·텔레그램 공통)
    detail = f"🇺🇸 미국(밤) {_us}\n🇰🇷 한국    {_kr}"
    # [V25.1] data_state: "ok"(3대 지표 정상) / "partial"(일부 None — sev 튈 수 있어 직전 유지)
    #   full outage(전부 None)는 위에서 별도 처리(sev=2 fail-safe·"outage").
    data_state = "ok" if (nq is not None and sox is not None and wti is not None) else "partial"
    return sev, text, detail, data_state


def _level(sym):
    """현재가/전일대비% 반환 (환율·VIX처럼 '값+변화' 지표용). (last, chg%) 또는 (None,None)."""
    try:
        fi = yf.Ticker(sym).fast_info
        l, p = float(fi.last_price), float(fi.previous_close)
        if l > 0 and p > 0:
            return l, (l / p - 1) * 100
    except Exception:
        pass
    return None, None


def _last(sym):
    """절대 가격만 반환(야간 변동 추적용). float 또는 None."""
    try:
        l = float(yf.Ticker(sym).fast_info.last_price)
        return l if l > 0 else None
    except Exception:
        return None


def track_overnight_futures(now_kst, state):
    """국장 넥스트레이드 마감(20:00) → 익일 07:00 나스닥100 선물 야간 변동 추적.
    20:00~20:20 창에서 NQ 가격을 '야간 기준'으로 고정, 07:00~07:20 창에서 아침 가격 캡처.
    송출은 send_morning_brief가 담당. 반환: 없음(state에 기록)."""
    m = now_kst.hour * 60 + now_kst.minute
    today = now_kst.strftime("%Y%m%d")
    # ① 20:00~20:20 — 국장 야간 마감 기준가 고정(당일 1회)
    if (20 * 60) <= m <= (20 * 60 + 20) and state.get("nq2000_day") != today:
        px = _last("NQ=F")
        if px:
            state["nq2000"] = px
            state["nq2000_day"] = today
            print(f"           🌙 나스닥선물 야간기준(20:00) 고정: {px:,.1f}")
    # ② 07:00~07:20 — 익일 아침 가격 캡처(당일 1회)
    if (7 * 60) <= m <= (7 * 60 + 20) and state.get("nq0700_day") != today:
        px = _last("NQ=F")
        if px:
            state["nq0700"] = px
            state["nq0700_day"] = today
            print(f"           🌙 나스닥선물 아침(07:00) 캡처: {px:,.1f}")


def _overnight_nq_line(state, today):
    """20:00→07:00 야간 변동 브리핑 한 줄. 기준·아침가 둘 다 있고 아침 캡처가 오늘이면 반환, 아니면 None."""
    base = state.get("nq2000"); morn = state.get("nq0700")
    if base and morn and state.get("nq0700_day") == today:
        pct = (morn / base - 1) * 100
        icon = "🟢" if pct >= 0 else "🔴"
        return f"🌙 나스닥선물 야간(20:00→07:00): {pct:+.2f}% {icon}  ({base:,.0f}→{morn:,.0f})"
    return None


def compute_indicators():
    """속보판 '지표 세부' 카드용 — 나스닥·SOX·WTI(등락%)·원달러 환율·VIX(값+변화).
    tone: 'up'(호재/초록) · 'down'(악재/빨강) · 'flat'. 환율·VIX는 상승이 리스크라 반대로 색칠."""
    out = []
    nq, sox, wti = _pct("NQ=F"), _pct("^SOX"), _wti_pct()
    for lbl, v, unit in (("나스닥선물", nq, "%"), ("필라델피아반도체", sox, "%"), ("WTI 유가", wti, "%")):
        if v is not None:
            out.append({"label": lbl, "value": f"{v:+.2f}", "unit": unit,
                        "tone": "up" if v > 0 else "down" if v < 0 else "flat"})
    krw, krw_c = _level("KRW=X")
    if krw is not None:
        out.append({"label": "원/달러 환율", "value": f"{krw:,.1f}", "unit": f" ({krw_c:+.2f}%)",
                    "tone": "down" if krw_c > 0.1 else "up" if krw_c < -0.1 else "flat"})  # 환율↑=리스크
    vix, vix_c = _level("^VIX")
    if vix is not None:
        out.append({"label": "VIX 공포지수", "value": f"{vix:,.1f}", "unit": f" ({vix_c:+.1f}%)",
                    "tone": "down" if vix_c > 0 else "up" if vix_c < 0 else "flat"})   # VIX↑=리스크
    return out


# ── KIS 수급(금액 기준) ─────────────────────────────────────────────────────
# [토큰 폭주 방지] KIS 접근토큰은 서버측 24h 유효 + '발급 1분1회'(EGW00133) 제한.
#   5분 루프마다 새로 발급하면 카톡 발급알림이 쏟아지고 API가 막힐 수 있어 반드시 재사용한다.
#   대시보드(quant_dashboard.py)와 동일한 kis_token_cache.json 포맷({fp,token,exp})을 공유 →
#   같은 PC면 대시보드와 토큰을 함께 재사용(하루 1회 발급으로 수렴).
TOKEN_FILE = os.path.join(BASE, "kis_token_cache.json")


def kis_token(key, secret):
    _fp = f"{key[:8]}|False"          # 실전 도메인(openapi:9443) → 대시보드 real-mode fp와 일치
    _now = time.time()
    # 1) 캐시(파일)에서 유효 토큰 재사용 — 만료 60초 여유
    try:
        with open(TOKEN_FILE, encoding="utf-8") as f:
            _d = json.load(f)
        if _d.get("fp") == _fp and _d.get("token") and float(_d.get("exp", 0)) > _now + 60:
            return _d["token"]
    except Exception:
        pass
    # 2) 없거나 만료 → 신규 발급 후 저장
    try:
        r = requests.post(f"{KIS_BASE}/oauth2/tokenP",
                          json={"grant_type": "client_credentials", "appkey": key, "appsecret": secret},
                          timeout=8)
        _j = r.json()
        _tok = _j.get("access_token")
        if not _tok:
            return None
        _exp = _now + int(_j.get("expires_in", 86400))
        _atomic_write_json(TOKEN_FILE, {"fp": _fp, "token": _tok, "exp": _exp})
        return _tok
    except Exception:
        return None


def sector_moneyflow(token, key, secret):
    """섹터별 순매수 거래대금(원) + 종목별 세부. 실패 항목은 격리."""
    hdr = {"authorization": f"Bearer {token}", "appkey": key, "appsecret": secret}
    out = {}
    for sname, stocks in SECTORS.items():
        net_amt, detail = 0, []
        for code, nm in stocks:
            qty = None
            try:
                r = requests.get(f"{KIS_BASE}/uapi/domestic-stock/v1/quotations/investor-trend-estimate",
                                 headers={**hdr, "tr_id": "HHPTJ04160200"},
                                 params={"MKSC_SHRN_ISCD": code}, timeout=6)
                o2 = r.json().get("output2", [])
                if isinstance(o2, list) and o2:
                    for row in reversed(o2):
                        if isinstance(row, dict) and (_to_int(row.get("frgn_fake_ntby_qty")) or _to_int(row.get("orgn_fake_ntby_qty"))):
                            qty = _to_int(row.get("frgn_fake_ntby_qty")) + _to_int(row.get("orgn_fake_ntby_qty"))
                            break
            except Exception:
                pass
            price = None
            try:
                rp = requests.get(f"{KIS_BASE}/uapi/domestic-stock/v1/quotations/inquire-price",
                                  headers={**hdr, "tr_id": "FHKST01010100"},
                                  params={"fid_cond_mrkt_div_code": "J", "fid_input_iscd": code}, timeout=6)
                price = _to_int(rp.json().get("output", {}).get("stck_prpr"))
            except Exception:
                pass
            amt = (qty * price) if (qty is not None and price) else None
            detail.append({"code": code, "name": nm, "amt": amt})
            if amt is not None:
                net_amt += amt
        out[sname] = {"net": net_amt, "stocks": detail}
    return out


ACE_AMT_MIN = 5_000_000_000   # [V13.9] 연기금 파일 없을 때 A급 대체 기준: 순매수 500억↑


def pension_codes():
    try:
        with open(PENSION_FILE, encoding="utf-8") as f:
            return {r.get("code") for r in json.load(f).get("records", [])}
    except Exception:
        return set()


def _cash_guide(sev):
    """현금비중·대응 권장 — 매크로 신호등(sev) 직결. 대시보드 '현금비중 신호등'과 동일 원칙."""
    return {
        2: {"level": "🔴 경고", "ratio": "현금 50%+", "msg": "미수/신용 금지 · 무포지션 권장", "tone": "down"},
        1: {"level": "🟡 주의", "ratio": "현금 30%+", "msg": "선별 진입 · 분할 대응", "tone": "flat"},
        0: {"level": "🟢 양호", "ratio": "정상 대응", "msg": "원칙 매매 유지", "tone": "up"},
    }.get(sev, {"level": "🟡 주의", "ratio": "현금 30%+", "msg": "선별 진입", "tone": "flat"})


# ── [V12.1] 09:10 시가저격 텔레그램 — 만쥬 라인업(외부 JSON, 매일 교체 가능) ──
# 기본값(파일 없을 때 폴백). 실제 감시 대상은 manju_watchlist.json에서 매 루프 로드.
MANJU_LINEUP_DEFAULT = [
    ("207940", "삼성바이오로직스"), ("068270", "셀트리온"),
    ("011070", "LG이노텍"),        ("090460", "비에이치"),
    ("103140", "풍산"),            ("010130", "고려아연"),
]
WATCHLIST_FILE = os.path.join(BASE, "manju_watchlist.json")


def load_lineup():
    """manju_watchlist.json에서 감시 라인업 로드 — 매 루프 호출(핫리로드, 재시작 불필요).
    포맷: {"lineup": [["207940","삼성바이오로직스"], ...]}. 없거나 깨지면 기본값."""
    try:
        with open(WATCHLIST_FILE, encoding="utf-8") as f:
            _d = json.load(f)
        _lst = _d.get("lineup") if isinstance(_d, dict) else _d
        _out = []
        for _it in (_lst or []):
            if isinstance(_it, (list, tuple)) and len(_it) >= 2:
                _code = str(_it[0]).strip().zfill(6)
                _name = str(_it[1]).strip()
                if _code and _code.isdigit():
                    _out.append((_code, _name or _code))
            elif isinstance(_it, dict) and _it.get("code"):
                _code = str(_it["code"]).strip().zfill(6)
                _out.append((_code, str(_it.get("name", _code)).strip() or _code))
        return _out or MANJU_LINEUP_DEFAULT
    except Exception:
        return MANJU_LINEUP_DEFAULT


def watchlist_is_auto():
    """manju_watchlist.json의 'auto' 플래그 — True면 매일 자동 편입."""
    try:
        with open(WATCHLIST_FILE, encoding="utf-8") as f:
            return bool(json.load(f).get("auto"))
    except Exception:
        return False


def auto_lineup_from_secs(secs, n=6):
    """[완전 자동] 섹터 수급에서 순매수 금액(자금유입) 상위 n종을 라인업으로 선정.
    주도 섹터 curated pool 내 실측 순매수액 상위 → 잡주 배제. 반환 [(code,name),...]."""
    _cands = []
    for _sname, _info in (secs or {}).items():
        for _s in _info.get("stocks", []):
            _amt = _s.get("amt")
            if _amt and _amt > 0:
                _cands.append((_amt, str(_s.get("code", "")).zfill(6), _s.get("name", "")))
    _cands.sort(reverse=True)
    _seen, _out = set(), []
    for _amt, _cd, _nm in _cands:
        if _cd and _cd not in _seen:
            _seen.add(_cd); _out.append((_cd, _nm or _cd))
        if len(_out) >= n:
            break
    return _out


def save_auto_lineup(pairs, desc="완전자동 — 매일 장중 자금유입 상위 6종 자동 편입(watcher가 갱신)."):
    """자동 선정 라인업을 manju_watchlist.json에 기록(대시보드와 공유). auto 플래그 유지."""
    _payload = {"auto": True, "_설명": desc,
                "lineup": [[c, n] for c, n in pairs]}
    return _atomic_write_json(WATCHLIST_FILE, _payload, indent=2)


SNIPER_LARGE = 30_000_000_000   # 대형주 임계 300억
SNIPER_SMALL = 15_000_000_000   # 중소형주 임계 150억
SNIPER_LARGECAP_PX = 50_000     # 현재가 ≥ 5만 → 대형주 판정


def _price_and_turnover(token, key, secret, code, mrkt="J"):
    """종목 현재가·등락률·누적거래대금(원) — inquire-price. (px, chg, turnover) 또는 (None,None,None).
    mrkt: J=KRX(정규장) · NX=넥스트레이드(NXT 야간) · UN=통합. 넥장 타점은 'NX'로 야간 세션 조회."""
    try:
        r = requests.get(f"{KIS_BASE}/uapi/domestic-stock/v1/quotations/inquire-price",
                         headers={"authorization": f"Bearer {token}", "appkey": key,
                                  "appsecret": secret, "tr_id": "FHKST01010100"},
                         params={"fid_cond_mrkt_div_code": mrkt, "fid_input_iscd": code}, timeout=6)
        o = r.json().get("output", {})
        if isinstance(o, dict) and o:
            return (_to_int(o.get("stck_prpr")),
                    float(str(o.get("prdy_ctrt", 0)).replace(",", "") or 0),
                    _to_int(o.get("acml_tr_pbmn")))
    except Exception:
        pass
    return None, None, None


def _price_turnover_vol(token, key, secret, code, mrkt="J"):
    """[V26.7] _price_and_turnover와 동일 API(inquire-price) 한 번으로 누적거래량(주식수)까지 함께
    추출 — (px, chg, turnover원, vol주) 또는 (None,None,None,None). 대체종배가 "거래대금(원화)
    비율"이 아니라 사용자가 실제로 말한 "거래량(주식수) 비율" 기준으로 판정해야 해서 신설
    (실사례 9/23 에스투더블유로 대조: 거래대금 비율은 0.43배로 기준 미달, 거래량 비율은 3.52배로
    기준 충족 — 두 지표가 다른 결론을 냄. 원화금액은 가격×거래량이라 등락에 따라 왜곡될 수 있어
    "거래량이 압도"라는 원래 표현 그대로 주식수로 비교해야 정확함).
    [V26.26] rt_cd(API 성공여부) 검증 추가 — 이 코드베이스에 이미 한 번 확인된 결함
    (`_price_full` 주석 참고: rt_cd 확인 없이 'output 비어있지 않으면 성공'으로만 판정해 레이트
    리밋 등으로 실패한 호출도 조용히 신뢰하던 문제)이 대체종배의 핵심 함수인 여기도 그대로
    있었음 — 대체종배는 종목당 이 함수를 2번(KRX·NXT)씩, 많게는 한 스캔에 300~400회 호출해
    레이트리밋에 더 취약함. 실패를 조용히 삼키지 않고 콘솔에 남김."""
    try:
        r = requests.get(f"{KIS_BASE}/uapi/domestic-stock/v1/quotations/inquire-price",
                         headers={"authorization": f"Bearer {token}", "appkey": key,
                                  "appsecret": secret, "tr_id": "FHKST01010100"},
                         params={"fid_cond_mrkt_div_code": mrkt, "fid_input_iscd": code}, timeout=6)
        j = r.json()
        _rt = str(j.get("rt_cd", "")).strip()
        if _rt not in ("0", ""):
            print(f"[진단-시세조회] {code}({mrkt}) rt_cd={_rt!r} msg={j.get('msg1', '')!r} — 조회 실패")
            return None, None, None, None
        o = j.get("output", {})
        if isinstance(o, dict) and o:
            return (_to_int(o.get("stck_prpr")),
                    float(str(o.get("prdy_ctrt", 0)).replace(",", "") or 0),
                    _to_int(o.get("acml_tr_pbmn")), _to_int(o.get("acml_vol")))
    except Exception:
        pass
    return None, None, None, None


def _ma20_disparity(token, key, secret, code, px):
    """현재가의 20일선 이격도(%) — inquire-daily-price 최근 20 종가 평균 기준. 실패 시 None.
    이격 = (현재가/20일선 −1)×100. 양수 클수록 과열(눌림 위험)."""
    try:
        r = requests.get(f"{KIS_BASE}/uapi/domestic-stock/v1/quotations/inquire-daily-price",
                         headers={"authorization": f"Bearer {token}", "appkey": key,
                                  "appsecret": secret, "tr_id": "FHKST01010400"},
                         params={"fid_cond_mrkt_div_code": "J", "fid_input_iscd": code,
                                 "fid_period_div_code": "D", "fid_org_adj_prc": "1"}, timeout=6)
        o = r.json().get("output", [])
        closes = [_to_int(row.get("stck_clpr")) for row in (o or []) if isinstance(row, dict)]
        closes = [c for c in closes if c][:20]
        if len(closes) >= 5 and px:
            ma20 = sum(closes) / len(closes)
            if ma20:
                return round((px / ma20 - 1) * 100, 1)
    except Exception:
        pass
    return None


SCORECARD_FILE = os.path.join(BASE, "signal_scorecard.json")


def _scorecard_append(now_kst, kind, code, name, px):
    """[V17.6] 신호별 자동 성적표(대시보드 공유 파일)에 적립 — 종류별 날짜당 1회. 예외 전파 없음.
    [V26.12] 기존엔 이미 (날짜,종류,종목)이 있으면 조용히 무시해서, 같은 종목이 같은 날 강제실행
    등으로 다른 가격에 다시 확정픽 발송돼도 '오늘 등록' 성적표엔 옛날(첫) 가격이 그대로 남아
    실제 텔레그램 진입가와 어긋났음(사용자 로그로 확인: 확정픽 발송가와 성적표 등록가 불일치).
    이제 같은 (날짜,종류,종목)이면 최신 호출값(가격·시각)으로 덮어써 실제 마지막 발송과 일치시킴."""
    if not code or not kind or not px:
        return
    today = now_kst.strftime("%Y-%m-%d")
    cd = str(code).zfill(6)
    try:
        with open(SCORECARD_FILE, encoding="utf-8") as f:
            rows = json.load(f)
        if not isinstance(rows, list):
            rows = []
    except Exception:
        rows = []
    idx = next((i for i, r in enumerate(rows)
                if r.get("date") == today and r.get("kind") == kind and r.get("code") == cd), None)
    if idx is not None:
        rows[idx] = {"date": today, "t": now_kst.strftime("%H:%M"), "kind": kind,
                     "code": cd, "name": name or "", "px": int(px or 0), "r1": None, "r3": None}
        _atomic_write_json(SCORECARD_FILE, rows[-2000:])
        return
    rows.append({"date": today, "t": now_kst.strftime("%H:%M"), "kind": kind,
                 "code": cd, "name": name or "", "px": int(px or 0), "r1": None, "r3": None})
    _atomic_write_json(SCORECARD_FILE, rows[-2000:])


_DAYTRADE_KINDS = ("시가저격", "진입", "조기포착", "급증진입", "돌파초입", "공시발굴", "거래량급증", "15분봉", "눌림타점", "레인지매매", "과매도낙주", "재료투매반등", "시간외단일가", "시가배팅", "윌리엄스바닥")
# [7.112] 사용자가 아침 갭상승 역분석에서 "어제 브리핑/종배 적중 0/3종"을 보고 제보 — 코드 점검
# 중 발견. "대체종배"(check_nxt_premium_pick)도 브리핑·종배픽과 동일하게 "장마감 후 예측해서
# 익일 결과를 보는" 오버나이트 픽인데, 이 상수가 만들어진 뒤 대체종배가 추가되면서 여기
# 갱신을 놓쳤음 — _scorecard_report(📋 추천 성적표)·check_gap_analysis(🌅 갭상승 역분석)·
# check_premarket(조기감지 유니버스) 세 곳 전부 이 상수(또는 복제한 동일 튜플)를 써서 "어제
# 예측했었나" 판정을 하는데, 대체종배가 지금은 가장 자주 도는 저녁 예측인데도 세 곳 다
# 누락돼 있었음 — 적중 종목을 "놓침"으로 잘못 세는 과소집계 버그.
_OVERNIGHT_KINDS = ("종배픽", "브리핑", "대체종배")

# [7.154] 갭상승 역분석(check_gap_analysis)에서 실제 갭상승 역분석 리포트 제보로 발견 — AP위성·
#   화신정공처럼 check_dart_disclosures가 전날 "공시발굴"(🎯진입후보)·"자사주반전"(판정B)으로
#   이미 잡아둔 종목도, _OVERNIGHT_KINDS에 이 두 kind가 없어서 "❓미예측(놓침)"으로 과소집계되는
#   문제(7.112와 같은 결함 유형: 판정 kind 목록이 실제 발신 kind 전체를 못 따라감). 공시 캐치는
#   check_dart_disclosures 자체 설명대로 "마감후 공시는 익일 대응 가치 큼"이라 성격상 오버나이트
#   픽과 동일하게 "전날 잡아서 다음날 결과보는" 신호 — check_gap_analysis의 적중 판정에만 한정
#   적용(scorecard_report의 "🌒 어제 저녁 종배·브리핑" 라벨·check_premarket 유니버스는 영향 없음
#   — 둘 다 그대로 두는 게 맞는지는 별개 판단 필요해 이번엔 건드리지 않음).
_GAP_PRED_KINDS = _OVERNIGHT_KINDS + ("공시발굴", "자사주반전")

# [7.152] 사용자 요청("저성과 신호 발송 축소/중단") — 7.150 버그수정 후 실측된 --analyze 승률·평균수익
#   기준으로 승률<50%·평균 손실인 신호들의 텔레그램 발송만 끈다: 진입(54건·31%·-3.2%),
#   시가저격(501건·42%·-2.0%), 15분봉(306건·39%·-2.5%), 재료투매반등(86건·35%·-2.5%),
#   브리핑(126건·32%·-1.3%, 단 브리핑은 종배픽 테마가점(_recent_brief_codes)의 입력데이터라
#   해당 내부 로직엔 영향 없음 — 발송만 끔). _log_signal/scorecard 기록은 그대로 유지해
#   --analyze 데이터 연속성 보존(장세 변화로 성과가 개선되는지 계속 추적 가능하도록).
#   필요시 이 집합에서 이름을 빼면 즉시 재개(함수 로직 변경 불필요).
MUTED_SIGNALS = {"진입", "시가저격", "15분봉", "재료투매반등", "브리핑"}


def _prev_trading_day_str(now_kst, fmt="%Y-%m-%d"):
    """[실전투자 점검 발견] 직전 거래일(주말 제외) 문자열 — 단순 date-1은 월요일 아침에 '어제'가
    일요일이 되어, 실제 참고해야 할 금요일 종배·브리핑 기록을 못 찾는 문제가 있었음(성적표·갭분석·
    프리마켓 유니버스 3곳에서 반복 확인). 공휴일까지는 미대응(트레이딩 캘린더 없이는 판정 불가) —
    최소한 매주 월요일마다 재발하던 다수 케이스는 해결."""
    d = now_kst.date() - datetime.timedelta(days=1)
    while d.weekday() >= 5:                # 5=토, 6=일
        d -= datetime.timedelta(days=1)
    return d.strftime(fmt)


def _scorecard_report(token, key, secret, now_kst, token_tg, chat_id):
    """[V23.3] 추천 종목 성적표 — signal_scorecard+pick_history 읽어 현재가 대조.
    🌅 오늘 아침(당일단타) / 🌒 어제 저녁(종배·브리핑) 구분해 텔레그램 1건. 복붙 불필요."""
    today = now_kst.strftime("%Y-%m-%d")
    yday = _prev_trading_day_str(now_kst)  # [실전투자 점검] 주말 제외 직전 거래일
    try:
        with open(SCORECARD_FILE, encoding="utf-8") as f:
            rows = json.load(f)
        if not isinstance(rows, list):
            rows = []
    except Exception:
        rows = []

    _mcache = {}

    def _metrics(r):
        """[V25.48] 종가만 아니라 장중 고/저까지 — '올랐다 빠졌는지' + 익절(+3%)/손절(-2%) 도달 여부 판정."""
        _ck = r["code"]
        if _ck in _mcache:
            return _mcache[_ck]
        base = r.get("px")
        _pf = None
        try:
            _pf = _price_full(token, key, secret, _ck)
        except Exception:
            pass
        # [실전투자 점검] _price_full()은 실패해도 (None,None,None,None,None) '튜플'을 반환하는데
        # 튜플 자체는 항상 참(truthy)이라 "if not _pf"가 죽은 코드였음 — 실패 시 _cur=None으로
        # 이어져 아래 (None/base) 나눗셈에서 크래시할 수 있었음(원래는 크래시로 드러났어야 할 실패가
        # 숨어있던 셈). base 다음 _cur 자체를 명시적으로 확인.
        if not base:
            _mcache[_ck] = None
            return None
        _cur, _, _o, _hi, _lo = _pf
        if _cur is None:
            _mcache[_ck] = None
            return None
        # [실사용 발견] 여러 종목에서 현재가가 추천가와 원 단위까지 완전히 동일한데 장중 고/저는
        # 실제로 크게 움직인 값이 나오는 모순 사례 확인(예: 우리기술 -16.6%까지 밀렸는데 '현재'는
        # 추천가와 정확히 일치) — KIS API가 특정 상황에서 최신 체결가 대신 다른 값(기준가 등)을
        # 반환하는 것으로 의심되나 원본 응답 없이는 확정 불가. 값은 그대로 쓰되 재현 시 원인 추적용
        # 진단 로그만 남김.
        if _cur == base and _hi and _lo and (_hi != base or _lo != base):
            print(f"[성적표 진단] {r.get('name', _ck)}({_ck}) 현재가==추천가({base:,})인데 "
                  f"고{_hi:,}/저{_lo:,}는 다름 — API 응답 이상 의심")
        _m = {"cur": _cur, "pct": (_cur / base - 1) * 100,
              "hipct": ((_hi / base - 1) * 100 if _hi else None),
              "lopct": ((_lo / base - 1) * 100 if _lo else None),
              "hit_t": bool(_hi and _hi >= base * 1.03),      # 장중 익절가(+3%) 도달
              "hit_s": bool(_lo and _lo <= base * 0.98)}      # 장중 손절가(-2%) 이탈
        _mcache[_ck] = _m
        return _m

    def _fmt(r):
        _m = _metrics(r)
        if _m is None:
            return f"• {r.get('name', r['code'])} ({r.get('t', '')}) 추천 {r.get('px', 0):,} → 조회실패"
        _pct = _m["pct"]
        _ic = "🔴" if _pct < 0 else "🟢" if _pct > 0 else "⚪"
        _rng = (f" · 장중 고{_m['hipct']:+.1f}%/저{_m['lopct']:+.1f}%"
                if (_m["hipct"] is not None and _m["lopct"] is not None) else "")
        _tag = ""
        if _m["hit_t"]:
            _tag += " 🎯익절도달"                            # 장중 +3% 찍음 = 규칙대로면 익절 성공
        if _m["hit_s"]:
            _tag += " ✂️손절이탈"
        return (f"{_ic} {r.get('name', r['code'])} ({r.get('t', '')}) 추천 {r.get('px', 0):,} "
                f"→ 현재 {_m['cur']:,} ({_pct:+.1f}%){_rng}{_tag}")

    def _summary(rows_):
        """평균(종가) · 종가승률 · 익절도달률(장중 +3% 찍은 비율)."""
        _ms = [_metrics(r) for r in rows_]
        _ms = [x for x in _ms if x]
        if not _ms:
            return ""
        _avg = sum(x["pct"] for x in _ms) / len(_ms)
        _wr = sum(1 for x in _ms if x["pct"] > 0) / len(_ms) * 100
        _tr = sum(1 for x in _ms if x["hit_t"]) / len(_ms) * 100
        return f"   → 평균 {_avg:+.1f}% · 종가승률 {_wr:.0f}% · 🎯장중 익절도달 {_tr:.0f}%"

    _morning = [r for r in rows if r.get("date") == today and r.get("kind") in _DAYTRADE_KINDS]
    _evening = [r for r in rows if r.get("date") == yday and r.get("kind") in _OVERNIGHT_KINDS]
    _today_on = [r for r in rows if r.get("date") == today and r.get("kind") in _OVERNIGHT_KINDS]
    if not rows:
        send_telegram(token_tg, chat_id,
                      "📋 추천 성적표 — 기록 없음\n"
                      "signal_scorecard.json이 비어있어. ①감시(옵션3)를 장중(09~15시) 켜둬야 신호가 쌓임 "
                      "②기록 파일은 PC마다 따로(집/회사 다름). 감시 며칠 돌린 PC에서 --report 하세요.")
        print("[성적표] 기록 파일 비어있음(0건)")
        return
    _lines = ["📋 추천 종목 성적표"]
    _lines.append(f"\n🌅 오늘 아침 당일단타 ({today})")
    if _morning:
        _lines += [_fmt(r) for r in _morning[:15]]
        _s = _summary(_morning)
        if _s:
            _lines.append(_s)
    else:
        _lines.append("   (신호 없음)")
    _lines.append(f"\n🌒 어제 저녁 종배·브리핑 ({yday} → 오늘 결과)")
    if _evening:
        _lines += [_fmt(r) for r in _evening[:15]]
        _s = _summary(_evening)
        if _s:
            _lines.append(_s)
    else:
        _lines.append("   (기록 없음)")
    if _today_on:                                   # 오늘 수동/자동 등록된 종배·브리핑(결과는 내일)
        _lines.append(f"\n📌 오늘 등록 종배·브리핑 ({today} · 결과는 내일)")
        _lines += [f"• {r.get('name', r['code'])} [{r.get('kind')}] 등록가 {r.get('px', 0):,}" for r in _today_on[:15]]
    _lines.append("\n※ 현재가+장중 고/저 대조 · 🎯익절도달=장중 +3% 찍음(규칙대로면 익절 성공) · ✂️손절이탈=장중 -2% 터치")
    send_telegram(token_tg, chat_id, "\n".join(_lines))
    print(f"[성적표] 아침 {len(_morning)}건 · 저녁 {len(_evening)}건 · 오늘등록 {len(_today_on)}건 발송")


def _daily_ohlc(token, key, secret, code, date_from=None, date_to=None):
    """종목 일봉 {YYYYMMDD: {'o':시가,'h':고가,'c':종가}} — 청산 타이밍 분석용(1콜). 실패 시 {}.
    [7.150] date_from/date_to(YYYYMMDD) 지정 시 기간별시세(inquire-daily-itemchartprice,
    FHKST03010100 — `_index_daily_range`에서 이미 쓰는 동일 패턴)로 해당 구간 전체 조회.
    미지정 시 기존처럼 inquire-daily-price(날짜범위 없음 → 최근 ~30거래일만, V26.32 확인됨)."""
    try:
        if date_from:
            r = requests.get(f"{KIS_BASE}/uapi/domestic-stock/v1/quotations/inquire-daily-itemchartprice",
                             headers={"authorization": f"Bearer {token}", "appkey": key,
                                      "appsecret": secret, "tr_id": "FHKST03010100"},
                             params={"fid_cond_mrkt_div_code": "J", "fid_input_iscd": code,
                                     "fid_input_date_1": date_from, "fid_input_date_2": date_to,
                                     "fid_period_div_code": "D", "fid_org_adj_prc": "1"}, timeout=8)
            _rows = r.json().get("output2", []) or []
        else:
            r = requests.get(f"{KIS_BASE}/uapi/domestic-stock/v1/quotations/inquire-daily-price",
                             headers={"authorization": f"Bearer {token}", "appkey": key,
                                      "appsecret": secret, "tr_id": "FHKST01010400"},
                             params={"fid_cond_mrkt_div_code": "J", "fid_input_iscd": code,
                                     "fid_period_div_code": "D", "fid_org_adj_prc": "1"}, timeout=6)
            _rows = r.json().get("output", []) or []
        out = {}
        for x in _rows:
            if isinstance(x, dict):
                _d = x.get("stck_bsop_date")
                _o, _h, _c = _to_int(x.get("stck_oprc")), _to_int(x.get("stck_hgpr")), _to_int(x.get("stck_clpr"))
                if _d and _o and _c:
                    out[_d] = {"o": _o, "h": _h or _c, "c": _c}
        if date_from and _rows and not out:
            print(f"[일봉기간조회 진단] 응답은 왔으나 파싱 0건({code}) — 필드명 확인 필요: {list(_rows[0].keys())[:10]}")
        return out
    except Exception:
        return {}


def _daily_opens(token, key, secret, code):
    """종목 최근 일봉 시가 맵 {YYYYMMDD: 시가} — 종배(익일 시가 청산) 갭 측정용. 실패 시 {}."""
    try:
        r = requests.get(f"{KIS_BASE}/uapi/domestic-stock/v1/quotations/inquire-daily-price",
                         headers={"authorization": f"Bearer {token}", "appkey": key,
                                  "appsecret": secret, "tr_id": "FHKST01010400"},
                         params={"fid_cond_mrkt_div_code": "J", "fid_input_iscd": code,
                                 "fid_period_div_code": "D", "fid_org_adj_prc": "1"}, timeout=6)
        out = {}
        for x in (r.json().get("output", []) or []):
            if isinstance(x, dict):
                _d = x.get("stck_bsop_date"); _o = _to_int(x.get("stck_oprc"))
                if _d and _o:
                    out[_d] = _o
        return out
    except Exception:
        return {}


def _daily_closes(token, key, secret, code, date_from=None, date_to=None):
    """종목 일봉 종가 맵 {YYYYMMDD: 종가} — inquire-daily-price. 실패 시 {}.
    [7.150] date_from/date_to(YYYYMMDD) 지정 시 기간별시세(inquire-daily-itemchartprice,
    FHKST03010100)로 해당 구간 전체 조회 — 미지정 시 기존처럼 최근 ~30거래일만(V26.32 확인됨).
    배경: `_analyze_history`(--analyze/`/신호분석`)가 날짜범위 없이 이 함수를 써서, 신호일이
    ~30거래일보다 오래되면 '다음 거래일'을 못 찾고 그 대신 현재 시점 기준 가장 오래된 조회일
    (실제로는 신호일로부터 몇 주~몇 달 뒤)을 엉뚱하게 '다음날 종가'로 쓰던 버그 수정용."""
    try:
        if date_from:
            r = requests.get(f"{KIS_BASE}/uapi/domestic-stock/v1/quotations/inquire-daily-itemchartprice",
                             headers={"authorization": f"Bearer {token}", "appkey": key,
                                      "appsecret": secret, "tr_id": "FHKST03010100"},
                             params={"fid_cond_mrkt_div_code": "J", "fid_input_iscd": code,
                                     "fid_input_date_1": date_from, "fid_input_date_2": date_to,
                                     "fid_period_div_code": "D", "fid_org_adj_prc": "1"}, timeout=8)
            _rows = r.json().get("output2", []) or []
        else:
            r = requests.get(f"{KIS_BASE}/uapi/domestic-stock/v1/quotations/inquire-daily-price",
                             headers={"authorization": f"Bearer {token}", "appkey": key,
                                      "appsecret": secret, "tr_id": "FHKST01010400"},
                             params={"fid_cond_mrkt_div_code": "J", "fid_input_iscd": code,
                                     "fid_period_div_code": "D", "fid_org_adj_prc": "1"}, timeout=6)
            _rows = r.json().get("output", []) or []
        out = {}
        for x in _rows:
            if isinstance(x, dict):
                _d = x.get("stck_bsop_date"); _c = _to_int(x.get("stck_clpr"))
                if _d and _c:
                    out[_d] = _c
        if date_from and _rows and not out:
            print(f"[일봉기간조회 진단] 응답은 왔으나 파싱 0건({code}) — 필드명 확인 필요: {list(_rows[0].keys())[:10]}")
        return out
    except Exception:
        return {}


def _analyze_history(token, key, secret, now_kst, token_tg, chat_id):
    """[V24.2] 과거 누적 신호 종합 분석 — signal_scorecard+pick_history 전체를 KIS 일봉으로
    익일 종가 대조, 신호 종류별 승률·평균수익 집계. 이미 쌓인 데이터로 '뭐가 먹히나' 판정."""
    try:
        with open(SCORECARD_FILE, encoding="utf-8") as f:
            rows = json.load(f)
        if not isinstance(rows, list):
            rows = []
    except Exception:
        rows = []
    # [V26.18] 사용자 제보 로그에서 발견 — "종배픽"·"대체종배"가 "종배픽(NXT)"/"종배픽(NXT미거래)"·
    # "대체종배(NXT거래량압도)"와 별도 항목으로 떠서 건수가 거의 맞아떨어짐(12건 vs 10+1건 등)을 확인.
    # 원인: check_dolpanty_pick·check_nxt_premium_pick 둘 다 확정픽 1건마다 _log_pick(pick_history.json,
    # signal="dolpanty"/"dolpanty_nonxt"/"dolpanty_nxtprem")과 _log_signal(state,...,"종배픽"/"대체종배",...)
    # 를 같이 호출 — 후자는 내부에서 _scorecard_append(signal_scorecard.json, kind="종배픽"/"대체종배")도
    # 호출해, 같은 확정픽 1건이 두 파일에 서로 다른 이름으로 중복 기록됨. 아래에서 pick_history.json
    # 쪽(_kmap으로 더 구체적인 이름 부여)을 신뢰 소스로 쓰고, signal_scorecard.json의 중복 라벨("종배픽"/
    # "대체종배")은 이 집계에서만 제외 — _scorecard_report(--report, "오늘 등록" 성적표)는 이 두 kind를
    # 그대로 써야 하는 별개 용도라 그쪽 파일 자체나 다른 함수는 건드리지 않음.
    rows = [r for r in rows if r.get("kind") not in ("종배픽", "대체종배")]
    # pick_history(종배/그림자)도 합침 — signal→kind 매핑
    _kmap = {"dolpanty": "종배픽(NXT)", "dolpanty_nonxt": "종배픽(NXT미거래)",
             "dolpanty_div": "종배분산", "dolpanty_shadow": "종배그림자",
             "dolpanty_nxtprem": "대체종배(NXT거래량압도)"}
    for p in _pick_read():
        rows.append({"date": p.get("date"), "code": p.get("code"), "name": p.get("name"),
                     "px": p.get("px"), "kind": _kmap.get(p.get("signal"), p.get("signal", "종배"))})
    if not rows:
        send_telegram(token_tg, chat_id, "📊 신호 분석 — 기록 없음(signal_scorecard/pick_history 비어있음). 감시 며칠 돌린 PC에서.")
        return
    from collections import defaultdict
    _by_kind = defaultdict(list)
    # [V26.7] 사용자 제보("브리핑 건수가 계속 줄어든다") — 예전엔 '전체 통틀어 최근 200건'만 봐서,
    # 시가배팅·종배그림자처럼 자주 뜨는 신호가 계속 쌓이면 브리핑·눌림타점처럼 드물게 뜨는 신호가
    # 그 200건 창에서 밀려나 분석에서 빠지는 문제가 있었음(종류별이 아니라 전체 기준 슬라이스라
    # 발생빈도 낮은 신호일수록 불리). 종목코드별로 _daily_closes를 캐싱해 재조회를 막고 있어서
    # 전체를 다 봐도 API 비용은 '고유 종목 수'에 비례할 뿐 — SCORECARD_FILE 자체가 이미 2000건
    # 상한이 있어 무한정 커지지 않으므로 별도 슬라이스 없이 그대로 처리.
    _valid = []                                     # (code, ymd, px, kind)
    _min_date_by_code = {}
    for r in rows:
        code, date, px, kind = str(r.get("code", "")).zfill(6), r.get("date", ""), r.get("px"), r.get("kind")
        if not (code.isdigit() and px and kind and date):
            continue
        _ymd = date.replace("-", "")
        _valid.append((code, _ymd, px, kind))
        if code not in _min_date_by_code or _ymd < _min_date_by_code[code]:
            _min_date_by_code[code] = _ymd
    # [7.150 버그수정] 기존엔 날짜범위 없이 _daily_closes(code)를 호출해 inquire-daily-price가
    # 주는 '현재 시점 기준 최근 ~30거래일'만 받았음(V26.32에 이미 문서화된 동작). 신호일이 그보다
    # 오래되면 그 구간 안엔 신호 다음날이 전혀 없는데도 "_later = 구간 내 신호일보다 큰 날짜 전부"가
    # 비어있지 않아서, 엉뚱하게 '현재 기준 ~30거래일 전(=신호일로부터 몇 주~몇 달 뒤)'을 '다음날
    # 종가'로 써버림 — 실측 결과가 전 신호군에서 일관되게 비정상적으로 나쁘게(-10~-40%대) 나온 원인.
    # 수정: 종목별로 '그 종목의 가장 오래된 신호일'부터 오늘까지 기간별시세(_daily_closes date_from
    # 지정)로 조회해 실제 다음 거래일을 받음.
    _today_ymd = now_kst.strftime("%Y%m%d")
    _cache = {code: _daily_closes(token, key, secret, code, date_from=_md, date_to=_today_ymd)
              for code, _md in _min_date_by_code.items()}
    for code, _ymd, px, kind in _valid:
        _cl = _cache.get(code) or {}
        _later = sorted(d for d in _cl if d > _ymd)   # 신호 다음 거래일들
        if not _later:
            continue
        _next = _later[0]
        # [7.150 안전장치] 기간별시세 조회가 어떤 이유로든(공휴일 데이터 누락·API 쪽 범위 제한 등)
        # 신호일 바로 다음 거래일을 못 받았다면, '한참 뒤 날짜'를 다음날로 오인하던 원래 버그가
        # 재발할 수 있음 — 신호일로부터 10일(달력일, 연휴 감안) 넘게 떨어진 날짜는 아예 집계 제외
        # (틀린 숫자를 내느니 "모른다"가 안전).
        _gap_days = (datetime.datetime.strptime(_next, "%Y%m%d") - datetime.datetime.strptime(_ymd, "%Y%m%d")).days
        if _gap_days > 10:
            continue
        _by_kind[kind].append((_cl[_next] / px - 1) * 100)   # 익일 종가 대비 %
    if not any(_by_kind.values()):
        send_telegram(token_tg, chat_id, "📊 신호 분석 — 익일 결과 대조 가능한 기록이 아직 없음(최근 신호는 내일 이후 집계).")
        return
    _lines = ["📊 신호별 종합 성적 (과거 누적 · 익일 종가 대비)"]
    for kind, rets in sorted(_by_kind.items(), key=lambda x: -len(x[1])):
        if rets:
            _wr = sum(1 for x in rets if x > 0) / len(rets) * 100
            _avg = sum(rets) / len(rets)
            _ic = "🟢" if _avg > 0 else "🔴"
            # [V25.6x] 표본 10건 미만은 노이즈로 뒤집히기 쉬움 — 실행중단 판단에 오용 방지 라벨.
            _warn = " ⚠️표본작음(참고용)" if len(rets) < 10 else ""
            _lines.append(f"{_ic} {kind}: {len(rets)}건 · 승률 {_wr:.0f}% · 평균 {_avg:+.1f}%{_warn}")
    _lines.append("\n💡 승률↑·평균+ 신호는 살리고, 승률↓·평균− 신호는 실행 중단 판단 근거"
                  "\n   (단, ⚠️표본작음 신호는 10건 이상 쌓일 때까지 판단 보류)")
    send_telegram(token_tg, chat_id, "\n".join(_lines))
    print(f"[신호분석] {sum(len(v) for v in _by_kind.values())}건 집계 · {len(_by_kind)}종류")


def _analyze_exit_timing(token, key, secret, now_kst, token_tg, chat_id):
    """[V25.18] 종배 청산 타이밍 분석 — 쌓인 종배픽으로 '익일 시가 청산 vs 익일 종가 청산'을
    KIS 일봉(시가·종가)으로 소급 대조 + NXT거래/미거래 분리. '조기(시가)가 나은가 홀딩(종가)이 나은가' 답.
    ※ NXT 애프터 그날저녁가는 과거 미저장이라 소급 불가(시가/종가만)."""
    _picks = [p for p in _pick_read()
              if p.get("signal") in ("dolpanty", "dolpanty_nonxt", "dolpanty_div", "dolpanty_shadow")]
    if not _picks:
        send_telegram(token_tg, chat_id, "📊 종배 청산분석 — 종배 기록 없음(감시 며칠 돌린 PC에서).")
        return
    # [7.150 버그수정] _analyze_history와 동일한 결함 — 날짜범위 없이 _daily_ohlc(code)를 부르면
    # '현재 기준 최근 ~30거래일'만 받아서, 신호일이 그보다 오래되면 한참 뒤 날짜를 '다음날'로
    # 오인했음. 종목별 '가장 오래된 신호일'부터 오늘까지 기간별시세로 미리 전부 받아둠.
    _today_ymd = now_kst.strftime("%Y%m%d")
    _min_date_by_code = {}
    for p in _picks:
        cd = str(p.get("code", "")).zfill(6)
        _pdate = str(p.get("date", "")).replace("-", "")
        if cd.isdigit() and _pdate and (cd not in _min_date_by_code or _pdate < _min_date_by_code[cd]):
            _min_date_by_code[cd] = _pdate
    _ohlc = {cd: _daily_ohlc(token, key, secret, cd, date_from=_md, date_to=_today_ymd)
             for cd, _md in _min_date_by_code.items()}
    _nxt_cache = {}
    _agg = {k: {"open": [], "high": [], "close": []} for k in ("전체", "NXT거래", "NXT미거래")}
    for p in _picks:
        cd = str(p.get("code", "")).zfill(6); px = p.get("px") or 0
        if not px:
            continue
        _pdate = str(p.get("date", "")).replace("-", "")
        _nx = next((d for d in sorted(_ohlc.get(cd) or {}) if d > _pdate), None)
        if not _nx:
            continue
        # [7.150 안전장치] _analyze_history와 동일 — 신호일로부터 10일(달력일) 넘게 떨어진 날짜는
        # 조회 누락 등으로 '다음 거래일'이 아닐 수 있어 집계 제외(틀린 숫자보다 "모른다"가 안전).
        if (datetime.datetime.strptime(_nx, "%Y%m%d") - datetime.datetime.strptime(_pdate, "%Y%m%d")).days > 10:
            continue
        _bar = _ohlc[cd][_nx]
        _gopen = (_bar["o"] / px - 1) * 100
        _ghigh = (_bar["h"] / px - 1) * 100
        _gclose = (_bar["c"] / px - 1) * 100
        if cd not in _nxt_cache:
            _nxt_cache[cd] = _nxt_tradable(token, key, secret, cd)
        _buckets = ["전체"] + (["NXT거래"] if _nxt_cache[cd] is True else ["NXT미거래"] if _nxt_cache[cd] is False else [])
        for _b in _buckets:
            _agg[_b]["open"].append(_gopen)
            _agg[_b]["high"].append(_ghigh)
            _agg[_b]["close"].append(_gclose)

    def _stat(xs):
        if not xs:
            return None
        _w = sum(1 for x in xs if x > 0) / len(xs) * 100
        return (len(xs), _w, sum(xs) / len(xs))
    _lines = ["📊 종배 청산 타이밍 분석 (쌓인 데이터)"]
    for _b in ("전체", "NXT거래", "NXT미거래"):
        _so, _sh, _sc = _stat(_agg[_b]["open"]), _stat(_agg[_b]["high"]), _stat(_agg[_b]["close"])
        if not _so:
            continue
        # [일관성] --analyze와 같은 기준 — 소표본으로 청산방식(조기 vs 홀딩)을 성급히 바꾸지 않도록.
        _bwarn = " ⚠️표본작음(참고용)" if _so[0] < 10 else ""
        _lines.append(f"\n■ {_b} ({_so[0]}건){_bwarn}")
        _lines.append(f"  ⏱️ 9시 시초가: 승률 {_so[1]:.0f}% · 평균 {_so[2]:+.1f}%")
        if _sh:
            _lines.append(f"  🚀 익일 고가(팝 완벽청산): 승률 {_sh[1]:.0f}% · 평균 {_sh[2]:+.1f}%")
        if _sc:
            _lines.append(f"  🌆 종가(하루홀딩): 승률 {_sc[1]:.0f}% · 평균 {_sc[2]:+.1f}%")
        if _sh:
            _lines.append(f"  → 팝 여력(시초가→고가): {_sh[2] - _so[2]:+.1f}%p (아침 튐 노려 팔 여지)")
    _lines.append("\n※ 고가=당일 최고가 완벽 청산(상한선) · 네 방식(9~9:30 팝 매도)은 시초가~고가 사이 · 종가=하루홀딩")
    send_telegram(token_tg, chat_id, "\n".join(_lines))
    print("[청산분석] 발송:", " / ".join(_lines).replace("\n", " "))


def _deep_stock(token, key, secret, code, name="", gemini_key=None):
    """[V24.6] 특정종목 종합 해석 — 차트(이격·정배열·거래량)+수급(외인·기관)+큰추세(60분)+뉴스(AI)+타점.
    '이 종목 어때?' 한 방 분석. 반환: 텔레그램용 텍스트."""
    px, chg, turn = _price_and_turnover(token, key, secret, code)
    if not px:
        return f"❌ {code} — 시세 조회 실패(코드 확인)"
    ds = _daily_setup(token, key, secret, code, px) or {}
    _ma5, _ma20, _disp = ds.get("ma5"), ds.get("ma20"), ds.get("disp")
    _align = "🟢정배열(5>20MA↑)" if (_ma5 and _ma20 and px > _ma5 > _ma20) else "🔴비정배열"
    _vr = _vol_ratio_5d(token, key, secret, code)
    _vt = f"{_vr[2]:.1f}배" if _vr else "–"
    # [실전투자 점검] distinguish_fail=True로 조회실패를 "외인 0·기관 0"(순매수 없음)이 아니라
    # 명시적 미확인으로 표시 — 안 그러면 API 실패가 '수급 중립'처럼 보여 오판 유발 가능.
    _f, _o = _investor_est(token, key, secret, code, distinguish_fail=True)
    if _f is None or _o is None:
        _sup = "수급 ⚠️미확인(조회 실패)"
    else:
        _sup = f"외인 {_f*px/1e8:+.0f}억·기관 {_o*px/1e8:+.0f}억 " + ("✅유입" if (_f + _o) > 0 else "⚠️이탈")
    _bt = _big_trend_tag(token, key, secret, code, px).strip() or "60분 추세 –"
    _ng, _nbad = _news_grade(code)
    _ngt = "🔴악재" if _nbad else ("🔥재료S급" if _ng == "S" else "🟢재료A급" if _ng == "A" else "⚠️재료 미확인")
    _dispt = f"{_disp:+.0f}%" if _disp is not None else "–"
    _heat = "🔴심한과열" if (_disp or 0) >= 12 else "🟠과열" if (_disp or 0) >= 7 else "🟢정상" if (_disp or 0) >= -2 else "🔵낙폭과대"
    _pull = _pullback_levels(token, key, secret, code, px, chg, ds)
    _stop = int(px * 0.98); _t1 = int(px * 1.03)
    _lines = [f"🔎 [종목 해석] {name or code} ({code})",
              f"현재 {px:,}({(chg or 0):+.1f}%) · 거래대금 {(turn or 0)/1e8:,.0f}억 · 거래량 {_vt}(5일평균)",
              f"📊 20MA 이격 {_dispt} {_heat} · {_align}",
              f"💰 수급: {_sup}",
              f"📈 {_bt} · 재료: {_ngt}"]
    if _pull:
        _lines.append(_pull.strip())
    _lines.append(f"진입 {px:,} · 손절 {_stop:,}(−2%) · 익절 {_t1:,}(+3%)")
    if gemini_key:
        _ai = _gemini_stock_news_verdict(gemini_key, code, name or code)
        if _ai:
            _lines.append(_ai.strip())
    return "\n".join(_lines)


def _claim_daily_signal(state, category, code, now_kst):
    """[V25.65] 중복알림 방지 락 — 감사 결과, '눌림 반등'을 5개 함수(check_pullback_scan·
    check_rsi_cmf_macd_recovery·check_a_grade_pullback·check_material_washout·check_my_watch)가
    각자 다른 수학(일봉MA/RSI·CMF·MACD/5분봉VWAP/고점대비눌림)으로 따로 검사하고 있어서, 조건
    맞는 종목 하나에 서로 다른 이름의 알림이 동시에 3~4건 나갈 수 있었음(같은 문제가 '돌파' 계열
    4개 함수에도 있음). 각 함수의 판정 로직 자체는 안 건드리고, 그날 그 카테고리에서 이 종목을
    먼저 잡은 함수만 발송하게 막는 공용 락. category 예: "pullback"(눌림 계열), "breakout"(돌파 계열).
    반환 True=이번이 처음(발송 가능), False=오늘 이미 다른 함수가 같은 종목·카테고리로 보냄(스킵)."""
    today = now_kst.strftime("%Y%m%d")
    _claims = state.get("_signal_claims", {})
    if _claims.get("_day") != today:
        _claims = {"_day": today}
    _key = f"{category}:{code}"
    if _claims.get(_key):
        return False
    _claims[_key] = True
    state["_signal_claims"] = _claims
    return True


def _log_signal(state, now_kst, kind, name, code, px):
    """[V13.2] 매수 알림을 시각·가격과 함께 당일 기록 — '알림 성적'(진입했다면?) 추적용. 날짜 바뀌면 초기화."""
    today = now_kst.strftime("%Y%m%d")
    sl = state.get("signal_log", {})
    if sl.get("_day") != today:
        sl = {"_day": today, "items": []}
    sl.setdefault("items", []).append(
        {"t": now_kst.strftime("%H:%M"), "kind": kind, "name": name, "code": code, "px": px})
    sl["items"] = sl["items"][-120:]          # 최근 120건만 유지
    state["signal_log"] = sl
    try:
        _scorecard_append(now_kst, kind, code, name, px)   # [V17.6] 다중일 성적표에도 적립
    except Exception:
        pass


def _recent_high(token, key, secret, code, days=20, exclude_today=False):
    """최근 N일 고가 — inquire-daily-price. 실패 시 None.
    exclude_today=True면 오늘 봉(o[0]) 제외한 '직전 N일 전고' 반환(돌파 판정용 — 오늘 고가 포함 시
    px>=전고가 HOD에서만 참이 되는 버그 방지)."""
    try:
        r = requests.get(f"{KIS_BASE}/uapi/domestic-stock/v1/quotations/inquire-daily-price",
                         headers={"authorization": f"Bearer {token}", "appkey": key,
                                  "appsecret": secret, "tr_id": "FHKST01010400"},
                         params={"fid_cond_mrkt_div_code": "J", "fid_input_iscd": code,
                                 "fid_period_div_code": "D", "fid_org_adj_prc": "1"}, timeout=6)
        o = r.json().get("output", [])
        _rows = (o or [])[1:days + 1] if exclude_today else (o or [])[:days]
        highs = [_to_int(row.get("stck_hgpr")) for row in _rows if isinstance(row, dict)]
        highs = [h for h in highs if h]
        return max(highs) if highs else None
    except Exception:
        pass
    return None


def _prev_3min_high(token, key, secret, code):
    """직전 3분봉(완성) 고가 — inquire-time-itemchartprice(1분봉) 3개 집계. 실패 시 None.
    현재 형성 중 봉을 제외하고, 직전 3분(완성 구간)의 최고가를 반환. '3분봉 전고 돌파' 판정용."""
    try:
        r = requests.get(f"{KIS_BASE}/uapi/domestic-stock/v1/quotations/inquire-time-itemchartprice",
                         headers={"authorization": f"Bearer {token}", "appkey": key,
                                  "appsecret": secret, "tr_id": "FHKST03010200"},
                         params={"fid_etc_cls_code": "", "fid_cond_mrkt_div_code": "J",
                                 "fid_input_iscd": code, "fid_input_hour_1": "",
                                 "fid_pw_data_incu_yn": "N"}, timeout=6)
        o2 = r.json().get("output2", [])
        if isinstance(o2, list) and len(o2) >= 4:
            # o2[0] = 현재 형성 중(가장 최근) 1분봉 → 제외. o2[1..3] = 직전 완성 3분.
            highs = [_to_int(row.get("stck_hgpr")) for row in o2[1:4]]
            highs = [h for h in highs if h]
            if highs:
                return max(highs)
    except Exception:
        pass
    return None


def _nxt_tradable(token, key, secret, code):
    """[V25.17] 넥스트레이드(NXT) 거래 가능 종목인지 — NX 시세 조회로 판별. True/False/None(미확인).
    NXT 거래 종목: 밤 재료가 NXT에 흡수돼 9시 갭 작음·대신 NXT서 오버나이트 청산 가능.
    NXT 미거래 종목: 9시 갭 엣지 살아있으나 밤새 탈출 불가(풀노출) → 소액·손절 철저.
    ※ 정규장~애프터 사이(15:30~16:00 등)엔 NX 시세가 비어 None(미확인) 나올 수 있음."""
    try:
        _p, _c, _t = _price_and_turnover(token, key, secret, code, mrkt="NX")
        return bool(_p and _p > 0)
    except Exception:
        return None


# [V13.2] 시가저격에 '3분봉 전고 돌파'를 필수 조건으로 강제할지. 기본 False = 태그 표시만(거래대금 임계 유지).
#   실전 하루 관찰 후 오발이 적으면 True로 승격(직전 3분 고가 돌파 시에만 격발).
SNIPER_REQUIRE_BREAKOUT = False


def _kospi_fut_code():
    """근월물 코스피200 선물 단축코드 — kospi_fut.json({"code":"..."}) 있으면 우선, 없으면 상수."""
    try:
        if os.path.exists(KOSPI_FUT_CFG):
            c = (json.load(open(KOSPI_FUT_CFG, encoding="utf-8")) or {}).get("code")
            if c:
                return str(c).strip()
    except Exception:
        pass
    return KOSPI200_FUT_CODE


def kospi200_futures(token, key, secret):
    """코스피200 선물 실측(KIS 국내선물옵션 inquire-price·FHMIF10000000). 주간·야간 세션 모두 현재가/등락% 반환.
    반환: {"px":float,"chg":float,"code":str} 또는 None(데이터 없음=가짜 안 씀)."""
    code = _kospi_fut_code()
    try:
        r = requests.get(f"{KIS_BASE}/uapi/domestic-futureoption/v1/quotations/inquire-price",
                         headers={"authorization": f"Bearer {token}", "appkey": key,
                                  "appsecret": secret, "tr_id": "FHMIF10000000"},
                         params={"fid_cond_mrkt_div_code": "F", "fid_input_iscd": code}, timeout=6)
        o = r.json().get("output1") or r.json().get("output") or {}
        if isinstance(o, dict) and o.get("futs_prpr") not in (None, "", "0"):
            px = float(str(o.get("futs_prpr", 0)).replace(",", "") or 0)
            chg = float(str(o.get("futs_prdy_ctrt", 0)).replace(",", "") or 0)
            if px > 0:
                return {"px": px, "chg": chg, "code": code}
    except Exception:
        pass
    return None


def _kospi_index_kis(token, key, secret):
    """[V24.9] 코스피 종합지수 전일대비% — KIS 국내업종 현재가(FHPUP02100000, U/0001).
    yfinance ^KS11은 일봉이 하루 밀려(stale) 목요일값을 금요일로 오산하는 버그가 있어 KIS로 대체.
    반환: float(%) 또는 None(키·데이터 없음)."""
    if not (token and key and secret):
        return None
    try:
        r = requests.get(f"{KIS_BASE}/uapi/domestic-stock/v1/quotations/inquire-index-price",
                         headers={"authorization": f"Bearer {token}", "appkey": key,
                                  "appsecret": secret, "tr_id": "FHPUP02100000"},
                         params={"fid_cond_mrkt_div_code": "U", "fid_input_iscd": "0001"}, timeout=6)
        o = r.json().get("output") or {}
        if isinstance(o, dict):
            _c = str(o.get("bstp_nmix_prdy_ctrt", "")).replace(",", "").strip()
            if _c not in ("", None):
                return float(_c)
    except Exception as _e:
        print(f"[KIS코스피 진단] {type(_e).__name__}: {_e}")
    return None


def _index_snapshot(token, key, secret, iscd="0001"):
    """[V25.51 C] 지수 스냅샷 — 현재·등락%·시가·고가·저가(FHPUP02100000). iscd 0001=코스피 1001=코스닥.
    마감 복기용 '오전 강세→오후 반전' 감지에 쓰임. 반환 dict 또는 None."""
    if not (token and key and secret):
        return None
    try:
        r = requests.get(f"{KIS_BASE}/uapi/domestic-stock/v1/quotations/inquire-index-price",
                         headers={"authorization": f"Bearer {token}", "appkey": key,
                                  "appsecret": secret, "tr_id": "FHPUP02100000"},
                         params={"fid_cond_mrkt_div_code": "U", "fid_input_iscd": iscd}, timeout=6)
        o = r.json().get("output") or {}
        if not isinstance(o, dict):
            return None

        def _f(k):
            _v = str(o.get(k, "")).replace(",", "").strip()
            try:
                return float(_v) if _v not in ("", "None") else None
            except ValueError:
                return None
        _cur, _hi = _f("bstp_nmix_prpr"), _f("bstp_nmix_hgpr")
        return {"chg": _f("bstp_nmix_prdy_ctrt"), "cur": _cur,
                "open": _f("bstp_nmix_oprc"), "hi": _hi, "lo": _f("bstp_nmix_lwpr"),
                # 오후 반전% = 고가 대비 종가 하락폭(윗꼬리) — 오전 강세→마감 밀림 감지
                "fade": (((_cur / _hi) - 1) * 100 if (_cur and _hi) else None)}
    except Exception:
        return None


def _index_daily_range(token, key, secret, iscd, date_from, date_to):
    """[피드백 반영] 지수 과거 일별시세(실측) — inquire-daily-indexchartprice(FHKUP03500100).
    date_from/date_to는 'YYYYMMDD' 문자열. iscd 0001=코스피 1001=코스닥.
    반환 {'YYYYMMDD': {'close','chg','open','hi','lo'}, ...} — 해당일이 없으면(휴장/주말) 키 자체가 없음.
    (KIS가 실제로 거래일에만 행을 주므로, 날짜가 맵에 없다는 것 자체가 '휴장' 판정 근거가 됨)
    실패 시 {} — Gemini 추측 대신 실측 수치로 backfill 신뢰도를 올리기 위한 함수."""
    if not (token and key and secret):
        return {}
    try:
        r = requests.get(f"{KIS_BASE}/uapi/domestic-stock/v1/quotations/inquire-daily-indexchartprice",
                         headers={"authorization": f"Bearer {token}", "appkey": key,
                                  "appsecret": secret, "tr_id": "FHKUP03500100"},
                         params={"fid_cond_mrkt_div_code": "U", "fid_input_iscd": iscd,
                                  "fid_input_date_1": date_from, "fid_input_date_2": date_to,
                                  "fid_period_div_code": "D"}, timeout=8)
        rows = [x for x in (r.json().get("output2") or []) if isinstance(x, dict)]
    except Exception as _e:
        print(f"[지수일별시세 진단] 조회 실패({iscd}): {type(_e).__name__}: {_e}")
        return {}

    def _f(o, k):
        _v = str(o.get(k, "")).replace(",", "").strip()
        try:
            return float(_v) if _v not in ("", "None") else None
        except ValueError:
            return None
    out = {}
    for _o in rows:
        _dt = str(_o.get("stck_bsop_date", "")).strip()
        if len(_dt) == 8 and _dt.isdigit():
            out[_dt] = {"close": _f(_o, "bstp_nmix_prpr"), "chg": _f(_o, "bstp_nmix_prdy_ctrt"),
                        "open": _f(_o, "bstp_nmix_oprc"), "hi": _f(_o, "bstp_nmix_hgpr"),
                        "lo": _f(_o, "bstp_nmix_lwpr")}
    if not out and rows:
        print(f"[지수일별시세 진단] 응답은 왔으나 파싱 0건({iscd}) — 필드명 확인 필요: {list(rows[0].keys())[:10]}")
    # [실사용 발견 — 등락률(chg) 필드가 전건 None이었음] 필드명 확정 전이라도, 같은 응답 안의
    # 연속 종가로 등락률을 직접 계산하면 필드명 문제와 무관하게 정확한 값을 얻을 수 있음.
    _prev_close = None
    for _dt in sorted(out):
        _row = out[_dt]
        if _row["chg"] is None and _row["close"] is not None and _prev_close:
            _row["chg"] = (_row["close"] / _prev_close - 1) * 100
        if _row["close"] is not None:
            _prev_close = _row["close"]
    _no_chg = sum(1 for v in out.values() if v["close"] is not None and v["chg"] is None)
    if _no_chg:
        print(f"[지수일별시세 진단] close는 있는데 등락률(chg) 원본필드+전일종가계산 둘 다 실패 {_no_chg}건"
              f"({iscd}, 대부분 범위 첫날이라 전일종가 없어서일 수 있음) "
              f"— bstp_nmix_prdy_ctrt 필드명/값 확인 필요: {list(rows[0].keys())[:10]}")
    return out


def _kospi_fut_session(now_kst):
    """코스피200 선물 거래 세션 태그 — 주간(09:00~15:45)/야간(18:00~익일05:00)/휴장."""
    m = now_kst.hour * 60 + now_kst.minute
    if (9 * 60) <= m <= (15 * 60 + 45):
        return "주간"
    if m >= (18 * 60) or m <= (5 * 60):
        return "야간"
    return "휴장"


# ══════════════════════════════════════════════════════════════════════════
# [V18.4] DART 실시간 공시 감시 — 금감원 전자공시 OpenAPI. 공시는 기사보다 정확·선행.
#   수주·계약·실적·특허 = 호재 / 유증·감자·소송·거래정지 = 악재. 무료 키(open.dart.fss.or.kr).
# ══════════════════════════════════════════════════════════════════════════
def read_dart_key():
    """DART OpenAPI 키 탐색 — 환경변수 → secrets.toml. 없으면 None."""
    for _n in ("DART_API_KEY", "DART_KEY", "OPENDART_KEY", "DART_APP_KEY", "DART_APPKEY"):
        if os.environ.get(_n):
            return os.environ[_n].strip()
    _al = {"dart_api_key", "dart_key", "opendart_key", "dart_appkey", "dart"}
    try:
        import tomllib
        with open(SECRETS_FILE, "rb") as f:
            _d = tomllib.load(f)
        _found = [None]

        def _w(o):
            if isinstance(o, dict):
                for k, v in o.items():
                    if isinstance(v, dict):
                        _w(v)
                    elif str(k).lower() in _al and isinstance(v, str) and not _found[0]:
                        _found[0] = v.strip()
        if isinstance(_d, dict):
            _w(_d)
        if _found[0]:
            return _found[0]
    except Exception:
        pass
    try:
        with open(SECRETS_FILE, encoding="utf-8") as f:
            for line in f:
                if "=" in line and line.split("=", 1)[0].strip().lower() in _al:
                    return line.split("=", 1)[1].strip().strip('"').strip("'")
    except Exception:
        pass
    return None


# ── [V21.4] 뉴스 시황 — 네이버 검색 API + Gemini 판정 ──────────────────────────
def read_naver_keys():
    """네이버 검색 API Client ID/Secret — 환경변수 우선. 없으면 (None,None)."""
    return (os.environ.get("NAVER_CLIENT_ID"), os.environ.get("NAVER_CLIENT_SECRET"))


def _read_secret_alias(aliases):
    """secrets.toml에서 별칭 키 값 탐색(공용). 없으면 None."""
    _al = {a.lower() for a in aliases}
    try:
        import tomllib
        with open(SECRETS_FILE, "rb") as f:
            _d = tomllib.load(f)
        _found = [None]

        def _w(o):
            if isinstance(o, dict):
                for k, v in o.items():
                    if isinstance(v, dict):
                        _w(v)
                    elif str(k).lower() in _al and isinstance(v, str) and not _found[0]:
                        _found[0] = v.strip()
        if isinstance(_d, dict):
            _w(_d)
        if _found[0]:
            return _found[0]
    except Exception:
        pass
    return None


def read_gemini_key():
    """Gemini API 키 — 환경변수 → secrets.toml. 없으면 None(뉴스 브리핑은 헤드라인만)."""
    for _n in ("GEMINI_API_KEY", "GOOGLE_API_KEY", "GEMINI_KEY", "GOOGLE_GEMINI_API_KEY"):
        if os.environ.get(_n):
            return os.environ[_n].strip()
    return _read_secret_alias({"gemini_api_key", "google_api_key", "gemini_key", "gemini"})


def read_youtube_key():
    """[7.120] YouTube Data API 키 — 환경변수 → secrets.toml. 없으면 None(유튜브 정리본 OFF).
    GOOGLE_API_KEY도 후보에 포함 — 구글 클라우드 콘솔에서 키 하나에 여러 API(Gemini·YouTube
    Data API)를 같이 활성화해 쓰는 경우가 흔해서, Gemini용으로 이미 받은 키를 그대로 재사용해도
    되게 함."""
    for _n in ("YOUTUBE_API_KEY", "YOUTUBE_KEY", "GOOGLE_API_KEY"):
        if os.environ.get(_n):
            return os.environ[_n].strip()
    return _read_secret_alias({"youtube_api_key", "youtube_key", "youtube"})


def _factcheck_avoid_codes(report, fc):
    """[V25.44] 팩트체크 '🚫강등/제외' 종목의 코드 추출 — 종배가 회피하도록. 반환 코드 리스트.
    이름→코드 맵은 브리핑 본문의 '이름(123456)' 패턴에서 만든다. 실패 시 []."""
    if not fc:
        return []
    import re as _re
    name2code = {}
    for _m in _re.finditer(r'([가-힣A-Za-z0-9·&]+)\s*\((\d{6})\)', report or ""):
        name2code[_m.group(1)] = _m.group(2)
    _seg = ""
    for _mk in ("🚫", "강등/제외", "강등"):
        _i = fc.find(_mk)
        if _i >= 0:
            _seg = fc[_i:_i + 800]                     # 강등 섹션 이후 일부
            break
    if not _seg:
        return []
    codes = set(_re.findall(r'\((\d{6})\)', _seg))     # 섹션 내 직접 코드
    for _nm, _cd in name2code.items():                 # 섹션 내 이름 → 코드
        if len(_nm) >= 2 and _nm in _seg:
            codes.add(_cd)
    return list(codes)


def _gemini_factcheck(gkey, brief, mdetail=""):
    """[V24.8] Gemini 브리핑을 Gemini+구글검색(grounding)으로 팩트체크·보정.
    Perplexity API(유료) 대신 기존 Gemini 키로 실시간 검색 교차검증. grounding 미지원 시
    검색 없이 실측데이터 대조로 폴백(최소한 유가 '급등' 등 실측과 안 맞는 오탐은 잡음).
    반환: 텔레그램용 간결 텍스트. 키 없거나 실패 시 ''(브리핑은 그대로 발송)."""
    if not gkey or not brief:
        return ""
    _today = (datetime.datetime.utcnow() + datetime.timedelta(hours=9)).strftime("%Y-%m-%d")
    _prompt = (
        f"★오늘 날짜는 {_today}(KST)다. 모든 뉴스 최신성을 이 날짜 기준으로 판단하라.★\n"
        "너는 한국 주식 트레이더의 애널리스트다. 아래 [1차 브리핑]은 다른 패스가 RSS 뉴스로 만든 것이라 "
        "팩트 오류·과장이 있을 수 있다. 구글 검색으로 교차검증하라.\n"
        "★중립 규칙: 사용자가 '듣고 싶어할 답'이 아니라 '사실'만 말하라. 매수를 유도하지 말고, "
        "좋은 픽이 없으면 '오늘은 살 것 없음'이라고 솔직히 결론내라(억지 추천 금지).★\n"
        f"★날짜 규칙(중요): 각 재료의 '발생일'을 반드시 확인하라. 오늘({_today})로부터 2일 넘게 지난 뉴스는 "
        "이미 주가에 선반영됐거나 재료 소멸이다 → 보정 우선순위에 올리지 말고 '⚠️구뉴스(N일 전·선반영)'로 강등하라. "
        "며칠·몇달 전 뉴스를 '오늘 나와서 선반영 덜 됨'이라고 절대 쓰지 마라(치명적 오류). "
        "발생일이 불확실하면 검색으로 확인하고, 각 재료 옆에 발생일(MM/DD)을 명시하라.★\n"
        "규칙: ①지수 등락·유가·실적·수주·인물발언 등 구체 수치/사실을 검증하고 틀리면 실제값으로 보정. "
        "②각 핵심 주장(재료)은 반드시 구글 검색을 실제로 실행해 '✅확인/⚠️부분확인/❌반박' 중 하나로 판정하고, "
        "확인되면 근거(회사·금액·날짜)를 1줄로 요약하라. '❓미확인'은 검색을 진짜 해봐도 근거가 안 나올 때만 쓰고 남발 금지. "
        "확인 가능한 재료를 게을러서 미확인으로 뭉개지 마라(실제 호재를 놓치면 손해다). "
        "③뉴스만 있고 수주·계약·공시 근거 없는 테마는 '추격주의'로 강등. "
        "★선반영 규칙(가장 중요): 재료가 '진짜'인 것과 '지금 살 만한 것'은 다르다. "
        "각 종목마다 검색으로 '그 재료가 언제 나왔고, 그 뒤 주가가 이미 크게 올랐는지'를 확인하라. "
        "재료가 며칠 전 뉴스이고 주가가 이미 급등했으면 = 선반영 → '⚠️선반영(추격금지)'로 표시하고 보정 우선순위에서 제외/강등하라. "
        "보정 우선순위 TOP3는 '재료가 확인되면서도 아직 주가에 덜 반영된(선반영 안 된)' 종목만 올려라. 확인만 됐다고 이미 오른 종목을 1위로 올리지 마라.★ "
        "④[실측 시장데이터]와 브리핑이 다르면 실측을 정답으로 간주. "
        "특히 유가·지수는 '인트라데이 등락'과 '최종/주간 종가'가 다를 수 있으니, 검색으로 최종 종가를 확인해 방향을 재판정하라.\n"
        "★★재료 분류(각 종목·테마마다 필수)★★\n"
        "⑤직접성: [직접수혜(그 기업의 공시·계약·실적·수주)] / [산업수혜(공급망·업황)] / [심리수혜(정책발언·지정학·해외사례)] / [무관·억지연결] 중 하나로 분류.\n"
        "⑥등급: A=공시·계약·실적·정부확정 / B=Reuters·Bloomberg 등 구체 산업뉴스 / C=정책·지정학·해외사례(심리) / D=루머·과거뉴스·직접수혜 미확인. A·B만 매매 근거로, C는 심리 참고, D는 사용 금지.\n"
        "⑦테마금지: 해외 전쟁·방공계약→국내 방산, 해외 로봇·자율주행→국내 로봇·전장, 재난·유가→국내 건설·정유 — 이런 연결은 "
        "국내 기업의 '직접 계약·공급관계·공시'가 검색으로 확인되지 않으면 절대 '직접수혜'로 쓰지 말고 '심리수혜(C)'로 강등하라.\n"
        "★안전규칙: 검색 결과가 없을 때만, 뉴스의 '시점·최신성·진위'를 단정하지 마라. "
        "특히 학습기억으로 '과거 뉴스다/몇년도 일이다'라고 추측해 실제 오늘 재료를 가짜로 몰지 마라(과거 사건이 지금 재발할 수도 있음). "
        "이 경우에만 '❓미확인(개장 후 확인)'으로 표기.★\n\n"
        f"[실측 시장데이터]\n{mdetail}\n\n[1차 브리핑]\n{brief}\n\n"
        "★출력 규칙: 검색·분석 과정이나 서론을 절대 쓰지 마라. 아래 4개 항목만, 딱 한 번씩, "
        "정확히 이 순서·이 제목으로 출력하라(항목 제목이나 형식을 반복 출력 금지). 텔레그램용으로 간결하게.★\n"
        "🔎 팩트체크: (틀린/과장된 수치·주장 2~4개를 '주장→✅확인/⚠️부분/❌반박(근거 1줄)'로)\n"
        "🏆 보정 우선순위 TOP3: (재료 확인+선반영 안 된 종목만·딱 3개 — '종목명 [등급A~D·직접성] 재료(발생일) / ⚡반대근거:안 갈 이유 1개' 형식)\n"
        "🚫 강등/제외: (억지 테마연결·심리수혜(C)·이미 급등한 선반영·D등급 — 종목/테마·이유 1줄)\n"
        "🔴 자기비평: (위 보정안을 비평가 입장에서 다시 봐 — 이 판단이 틀릴 수 있는 최대 약점 1개를 솔직히)\n"
        "한 줄 결론:")
    _errs = []
    # ── 1순위: 신버전 SDK(google-genai) + 구글검색 grounding (Gemini 2.x 정식 방식) ──
    try:
        from google import genai as _ng
        from google.genai import types as _nt
        # [실사용 무응답 수정] 신SDK 클라이언트에 타임아웃 미설정 시 네트워크 문제로 영구 대기(먹통) 가능 —
        #   구SDK 경로처럼 60초 타임아웃 강제(ms 단위).
        _client = _ng.Client(api_key=gkey, http_options=_nt.HttpOptions(timeout=60_000))
        for _mn in ("gemini-2.5-flash", "gemini-2.5-pro"):
            try:
                _resp = _client.models.generate_content(
                    model=_mn, contents=_prompt,
                    config=_nt.GenerateContentConfig(
                        tools=[_nt.Tool(google_search=_nt.GoogleSearch())]))
                _txt = getattr(_resp, "text", None)
                if _txt:
                    return _txt.strip() + "\n🌐(구글검색 grounding)"
            except Exception as _ne:
                _errs.append(f"신SDK/{_mn}:{type(_ne).__name__}")
    except Exception as _nie:
        _errs.append(f"신SDK미설치:{type(_nie).__name__}")
    # ── 2순위: 구버전 SDK(google-generativeai) — grounding 시도 후 실패 시 검색 없이 폴백 ──
    try:
        import google.generativeai as genai
        genai.configure(api_key=gkey)
        _tool_variants = ("google_search_retrieval", [{"google_search_retrieval": {}}], None)
        for _mn in ("gemini-2.5-flash", "gemini-flash-latest", "gemini-2.5-pro"):
            for _tv in _tool_variants:
                try:
                    _kw = {"request_options": {"timeout": 60}}
                    if _tv is not None:
                        _kw["tools"] = _tv
                    _resp = genai.GenerativeModel(_mn).generate_content(_prompt, **_kw)
                    _txt = getattr(_resp, "text", None)
                    if _txt:
                        return _txt.strip() + ("\n🌐(구글검색 grounding)" if _tv is not None
                                               else "\n(검색 미지원 — 실측 대조만·구SDK)")
                except Exception as _ge:
                    _errs.append(f"구SDK/{_mn}/{('검색' if _tv else '기본')}:{type(_ge).__name__}")
    except Exception as _oie:
        _errs.append(f"구SDK설정:{type(_oie).__name__}")
    print(f"[팩트체크 진단] 전 시도 실패 — {' / '.join(_errs)[:300]}")
    return ""


def _gemini_grounded(gkey, prompt, diag=True):
    """[V25.52] 구글검색 grounding 범용 생성(팩트체크와 동일 SDK 폴백) — 과거 복기 등 실시간 검색용.
    실패 시 '' + 진단 출력(diag). 429(쿼터)면 자동 재시도(간격↑)."""
    if not gkey or not prompt:
        return ""
    _errs = []
    # ── 신SDK(google-genai) + grounding — 429/일시오류는 짧은 대기 후 재시도 ──
    try:
        from google import genai as _ng
        from google.genai import types as _nt
        # [실사용 무응답 수정] 신SDK 클라이언트에 타임아웃 미설정 시 네트워크 문제로 영구 대기(먹통) 가능 —
        #   구SDK 경로처럼 60초 타임아웃 강제(ms 단위).
        _client = _ng.Client(api_key=gkey, http_options=_nt.HttpOptions(timeout=60_000))
        for _mn in ("gemini-2.5-flash", "gemini-2.5-pro"):
            for _attempt in range(2):
                try:
                    _resp = _client.models.generate_content(
                        model=_mn, contents=prompt,
                        config=_nt.GenerateContentConfig(tools=[_nt.Tool(google_search=_nt.GoogleSearch())]))
                    if getattr(_resp, "text", None):
                        return _resp.text.strip()
                    _errs.append(f"신/{_mn}:빈응답")
                    break
                except Exception as _ne:
                    _msg = str(_ne)
                    _errs.append(f"신/{_mn}:{type(_ne).__name__}")
                    if ("429" in _msg or "quota" in _msg.lower() or "resource" in _msg.lower()) and _attempt == 0:
                        time.sleep(12); continue          # 쿼터/레이트 → 12초 대기 후 1회 재시도
                    break
    except Exception as _nie:
        _errs.append(f"신SDK미설치:{type(_nie).__name__}")
    # ── 구SDK 폴백 ──
    try:
        import google.generativeai as genai
        genai.configure(api_key=gkey)
        for _mn in ("gemini-2.5-flash", "gemini-flash-latest"):
            for _tv in ("google_search_retrieval", None):
                try:
                    _kw = {"request_options": {"timeout": 60}}
                    if _tv:
                        _kw["tools"] = _tv
                    _resp = genai.GenerativeModel(_mn).generate_content(prompt, **_kw)
                    if getattr(_resp, "text", None):
                        return _resp.text.strip()
                except Exception as _ge:
                    _errs.append(f"구/{_mn}/{'검색' if _tv else '기본'}:{type(_ge).__name__}")
    except Exception as _oie:
        _errs.append(f"구SDK:{type(_oie).__name__}")
    if diag:
        print(f"[grounded 진단] 실패 — {' / '.join(_errs)[:250]}")
    return ""


_WKD_KO = ["월", "화", "수", "목", "금", "토", "일"]

# [피드백 반영] Gemini가 지식컷 경계 때문에 실제 지난 과거 날짜를 "아직 안 온 미래"로
# 착각해 검색을 포기하는 응답을 걸러내기 위한 키워드. 이런 응답은 저장하지 않고 스킵.
_FUTURE_CONFUSION_MARKERS = (
    "아직 도래하지 않", "아직 오지 않은 날짜", "미래의 날짜", "발생하지 않은 날짜",
    "아직 일어나지 않", "예정된 미래", "확인할 수 없는 미래", "미래 날짜이므로", "아직 도래하지 않은",
    # [실사용 발견 — 2026-08-28 복기에서 확인] 같은 지식컷 착각을 다른 문구로 표현한 케이스 추가.
    "실시간 미래 데이터", "미래 데이터 검색", "정보 접근 한계",
)


def _is_future_confused(text):
    """Gemini 응답이 '이 날짜는 아직 안 왔다'는 지식컷 착각 문구를 담고 있는지 감지."""
    return any(_m in (text or "") for _m in _FUTURE_CONFUSION_MARKERS)


def _mr_read_all():
    """market_review.md 전체를 (일별블록 dict{'YYYY-MM-DD': 헤더제외 본문}, 기타블록 list[본문])으로 파싱.
    [실사용 리뷰 반영] 예전엔 backfill/일일복기/주간메타복기가 각자 파일 끝에 append만 해서, 실행
    순서에 따라 날짜가 뒤죽박죽 섞인 로그가 됨(9/7 다음에 9/3이 오는 식). '# ── 과거 backfill
    N일(생성 ...) ──' 구분줄은 정렬에 쓸 날짜가 없는 생성이력일 뿐이라 다시 쓰지 않고 버린다
    (각 '## 날짜' 블록이 이미 자기 날짜를 헤더에 갖고 있어 없어도 정보 손실 없음)."""
    _daily, _other = {}, []
    if not os.path.exists(MARKET_REVIEW_FILE):
        return _daily, _other
    import re as _re
    try:
        with open(MARKET_REVIEW_FILE, encoding="utf-8") as _f:
            _txt = _f.read()
    except OSError:
        return _daily, _other
    for _p in _txt.split("\n## ")[1:]:
        # 구버전 '# ── 과거 backfill ... ──' 구분줄은 "\n## "로 안 갈라져서 앞 블록 끝에 그대로
        # 붙어있음 — 정보 없는 생성이력이니 어디 붙어있든 제거(안 지우면 재작성마다 계속 남음).
        _p = _re.sub(r"\n# ── [^\n]*──\s*$", "", _p.rstrip("\n"))
        if not _p.strip():
            continue
        _m = _re.match(r"(\d{4}-\d{2}-\d{2})", _p)
        if _m:
            _daily[_m.group(1)] = _p               # 같은 날짜 재등장 시 마지막 것으로 자동 교체(dedup)
        else:
            _other.append(_p)
    return _daily, _other


def _mr_write_all(daily, other):
    """일별 블록은 날짜 오름차순으로 위에, 그 외(주간메타복기 등)는 아래에 몰아서 market_review.md를
    통째로 재작성 — 실행 순서와 무관하게 항상 날짜순 원장 상태를 유지. 성공 시 True."""
    _txt = "# 시장 복기 원장 (market_review.md)\n"
    for _d in sorted(daily):
        _txt += "\n## " + daily[_d] + "\n"
    for _o in other:
        _txt += "\n## " + _o + "\n"
    return _atomic_write_text(MARKET_REVIEW_FILE, _txt)


def backfill_market_review(gemini_key, days=10, kis_key=None, kis_secret=None):
    """[V25.53 C-backfill] 과거 N거래일 시장 복기 미리학습 → market_review.md 누적.
    [피드백 반영] KIS 지수 일별시세(inquire-daily-indexchartprice)가 있으면 코스피/코스닥 종가·등락률은
    그 실측치를 쓰고(Gemini 추측 금지), 그 날짜가 KIS 응답에 아예 없으면 '휴장/데이터없음'으로 확정 처리
    (Gemini가 임의로 지어내지 않음). Gemini/웹검색은 '왜 그렇게 움직였나'라는 해석에만 쓰고,
    사실(숫자)과 해석을 분리해 기록한다. KIS 키가 없으면 예전처럼 Gemini 단독 추정으로 폴백.
    ①오늘 실제 날짜를 명시해 과거 날짜를 미래로 착각하는 지식컷 오류 방지
    ②단일 원인 단정을 금지(가능성 언어 강제)."""
    if not gemini_key:
        print("[backfill] Gemini 키 없음 — 웹검색 복기 불가"); return
    _now = datetime.datetime.utcnow() + datetime.timedelta(hours=9)
    _today_str = _now.strftime("%Y년 %m월 %d일")
    _dates, _d = [], _now.date()
    while len(_dates) < days:                          # 최근 N개 평일(주말은 미리 제외; 공휴일은 KIS 실데이터로 판정)
        _d -= datetime.timedelta(days=1)
        if _d.weekday() < 5:
            _dates.append(_d)
    _dates.reverse()                                   # 오래된→최신

    _ks_map, _kq_map = {}, {}
    if kis_key and kis_secret:
        _tok = kis_token(kis_key, kis_secret)
        # [실사용 발견] _d1을 요청 범위의 첫날로 잡으면 그 날은 '전일 종가'가 없어 등락률 자체계산
        # 폴백이 못 먹힘(실제로 매 backfill마다 그 배치의 첫날이 "등락률 미확인"으로 남는 걸 확인) —
        # 여유분 7일 앞서 조회해서 항상 계산용 전일 종가를 확보.
        _d1 = (_dates[0] - datetime.timedelta(days=7)).strftime("%Y%m%d")
        _d2 = _now.strftime("%Y%m%d")
        _ks_map = _index_daily_range(_tok, kis_key, kis_secret, "0001", _d1, _d2)
        _kq_map = _index_daily_range(_tok, kis_key, kis_secret, "1001", _d1, _d2)
        print(f"[backfill] KIS 지수 실측 {len(_ks_map)}일(코스피)/{len(_kq_map)}일(코스닥) 확보(여유분 포함)")
    else:
        print("[backfill] KIS 키 없음 — 지수 실측 불가, Gemini 추정으로 폴백(신뢰도 낮음)")

    _out = []
    for _dd in _dates:
        _dstr = _dd.strftime("%Y-%m-%d") + f"({_WKD_KO[_dd.weekday()]})"
        _ds8 = _dd.strftime("%Y%m%d")
        _ks, _kq = _ks_map.get(_ds8), _kq_map.get(_ds8)
        _has_kis = bool(_ks_map or _kq_map)             # KIS 조회 자체는 시도했는가

        if _has_kis and not _ks and not _kq:
            # KIS 실측 응답에 해당일이 없음 = 휴장(주말 아닌 평일 공휴일) — 추측하지 않고 확정 기록
            _out.append((_dd.strftime("%Y-%m-%d"), f"{_dstr}\n[데이터 상태] 휴장(KIS 지수 데이터 없음 — 실측 기준)"))
            print(f"[backfill] {_dstr} 휴장(KIS 데이터 없음) — Gemini 호출 생략")
            continue

        _fact_line = ""
        if _ks or _kq:
            def _one(nm, s):
                # [실사용 크래시 수정] close는 파싱됐는데 chg만 None인 날이 실측 확인됨 — 둘 다 있어야 안전.
                if not s or s.get("close") is None:
                    return f"{nm} —"
                _chgtxt = f"{s['chg']:+.2f}%" if s.get("chg") is not None else "등락률 미확인"
                return f"{nm} {s['close']:,.2f}({_chgtxt})"
            _fact_line = f"[확인된 사실](KIS 실측) {_one('코스피', _ks)} · {_one('코스닥', _kq)}"

        if _fact_line:
            _pr = (f"오늘은 {_today_str}이다. {_dstr}는 오늘보다 이전인 실제 지난 과거 거래일이다 — "
                   "이 날짜를 '아직 발생하지 않은 미래'로 판단하지 말고 반드시 지난 일로 취급하라.\n"
                   f"{_dstr} 한국 증시 마감 복기. 아래 지수 수치는 이미 실측 확인된 사실이니 그대로 인정하고, "
                   f"이 결과가 나온 이유만 구글 검색으로 찾아라: {_fact_line}\n"
                   "★출력에 서론·요약 문단을 쓰지 마라 — 지수 수치·등락률은 위에 이미 나왔으니 네가 다시 "
                   "언급하거나 재계산하지 마라(특히 '등락률 미확인'인 값을 네가 검색으로 대신 채워 넣지 마라 — "
                   "숫자가 없으면 없는 대로 두고 원인 해석만 하라). 아래 두 섹션만, 각 한 번씩 출력해라.★\n"
                   "[시장 해석] 왜 그렇게 움직였나(오전 강세→오후 반전이면 그 원인 포함) · 어떤 뉴스/테마가 반응했나 — "
                   "단일 원인으로 단정하지 말고 '~가 기여했을 가능성' 같은 가능성 언어로만 서술(1~2줄).\n"
                   "[다음 참고] 교훈 1가지.\n"
                   "간결·이모지. 검색으로도 확인 안 되면 추측하지 말고 '확인 불가' 명시.")
        else:
            # KIS 실측 실패(키 없음/API 오류) — 예전처럼 Gemini 단독 추정(신뢰도 낮음, 명시)
            _pr = (f"오늘은 {_today_str}이다. {_dstr}는 오늘보다 이전인 실제 지난 과거 거래일이다 — "
                   "이 날짜를 '아직 발생하지 않은 미래'로 판단하지 말고 반드시 지난 일로 취급해 "
                   f"구글 검색으로 그날 실제를 확인하라. {_dstr} 한국 증시 마감 복기.\n"
                   "[확인된 사실](검색 기반 추정 — KIS 실측 아님) 코스피·코스닥 등락%, 공식 보도만(숫자 위주 1~2줄).\n"
                   "[시장 해석] 왜 그렇게 움직였나 · 어떤 뉴스/테마가 반응했나 — "
                   "단일 원인으로 단정하지 말고 '~가 기여했을 가능성' 같은 가능성 언어로만 서술(1~2줄).\n"
                   "[다음 참고] 교훈 1가지.\n"
                   "간결·이모지. 그날 휴장이면 '휴장'만 적어라. 검색으로도 확인 안 되면 추측하지 말고 '확인 불가' 명시.")

        _wv = _gemini_grounded(gemini_key, _pr)
        if _wv and _is_future_confused(_wv):
            print(f"[backfill] {_dstr} 미래착각 응답 감지(스킵) — 지식컷 경계: {_wv[:80]!r}")
        elif _wv:
            _body = f"{_dstr}\n"
            if _fact_line:
                _body += _fact_line + "\n"
            _out.append((_dd.strftime("%Y-%m-%d"), _body + _wv.strip()))
            print(f"[backfill] {_dstr} 복기 완료" + (" (KIS 실측 반영)" if _fact_line else ""))
        else:
            print(f"[backfill] {_dstr} Gemini 실패(스킵) — 위 [grounded 진단] 참조")
        time.sleep(6)                                 # grounding 무료쿼터 배려
    if _out:
        try:
            # [실사용 리뷰 반영 — 날짜 뒤죽박죽 문제] 예전엔 파일 끝에 append만 해서 backfill을
            # 여러 번 실행하면 날짜 순서가 뒤섞였음. 이제 기존 파일 전체를 읽어 이번에 만든 날짜를
            # dict에 덮어쓴 뒤(자동 dedup) 날짜 오름차순으로 통째로 재작성 — 항상 정렬 상태 유지.
            _daily, _other = _mr_read_all()
            for _ds, _body in _out:
                _daily[_ds] = _body
            if _mr_write_all(_daily, _other):
                print(f"[backfill] market_review.md에 {len(_out)}일치 저장 완료(날짜순 재정렬)")
        except OSError as _e:
            print("[backfill] 저장 실패:", _e)


def _naver_news(cid, csec, query, display=10):
    """네이버 뉴스 검색 최신순 — [{title,description,link}]. 실패 시 [](진단 출력)."""
    try:
        r = requests.get("https://openapi.naver.com/v1/search/news.json",
                         headers={"X-Naver-Client-Id": cid, "X-Naver-Client-Secret": csec},
                         params={"query": query, "display": display, "sort": "date"}, timeout=6)
        if r.status_code == 200:
            return r.json().get("items", []) or []
        print(f"[네이버뉴스 진단] '{query}' HTTP {r.status_code} · 응답: {r.text[:200]}")
    except Exception as _e:
        print(f"[네이버뉴스 진단] '{query}' 예외: {type(_e).__name__}: {_e}")
    return []


# [V21.5] RSS 폴백 — 네이버 검색 스코프 없거나 실패 시 국내 경제 RSS로 뉴스 수집(키 불필요).
_RSS_FEEDS = (
    ("증권", "https://www.yna.co.kr/rss/market.xml"),         # 국내 증권(재료 밀집) — 핵심
    ("세계", "https://www.yna.co.kr/rss/international.xml"),   # 세계 메인(미국장·지정학·중국·유가)
    ("산업", "https://www.yna.co.kr/rss/industry.xml"),       # 산업(반도체·기업 글로벌)
    # [V25.49 B] 특징주 '사유' 소스 — "왜 올랐나"(뉴스→심리 연결). 실패해도 graceful(연합만으로도 동작).
    ("한경증권", "https://www.hankyung.com/feed/finance"),     # 한국경제 금융·증권
    ("한경마켓", "https://www.hankyung.com/feed/economy"),     # 한국경제 경제(시황·정책)
    ("이데일리증권", "https://rss.edaily.co.kr/stock_news.xml"),  # 이데일리 증권(특징주 밀집)
)   # [V21.9] 경제 일반(정치·부고 노이즈) 제외 — 연합 증권+세계+산업 + 한경·이데일리 특징주(V25.49)


# [V25.50 D] 뉴스 화제성 — 수집 기사에서 테마 키워드 반복 빈도로 '오늘 시장이 많이 떠든 테마' 근사.
#   조회수 직접수집은 소스 한계로 불안정 → '여러 매체가 반복 언급=화제=개미 관심 몰림'으로 대체.
_BUZZ_THEMES = {
    "반도체/AI": ("반도체", "HBM", "D램", "디램", "엔비디아", "AI ", "인공지능", "파운드리", "온디바이스", "메모리"),
    "원전/SMR": ("원전", "SMR", "소형모듈", "한수원", "웨스팅하우스", "우라늄"),
    "방산/우주": ("방산", "자주포", "K9", "천무", "무기", "전차", "항공우주", "누리호", "위성"),
    "2차전지": ("2차전지", "배터리", "양극재", "음극재", "전해질", "리튬", "전기차", "LFP"),
    "바이오/제약": ("바이오", "제약", "임상", "신약", "FDA", "기술수출", "항체", "비만치료", "위고비"),
    "조선/해운": ("조선", "선박", "LNG운반", "해운", "한화오션"),
    "로봇": ("로봇", "휴머노이드", "협동로봇"),
    "전력/데이터센터": ("데이터센터", "전력", "냉각", "변압기", "전선", "송전"),
    "정책/정부": ("정책", "예산", "국회", "법안", "규제완화", "정부 지원"),
    "지정학/에너지": ("이란", "호르무즈", "중동", "유가", "이스라엘", "원유"),
}


def _topic_buzz(arts, top=6):
    """[V25.50 D] 수집 기사에서 테마 키워드 등장 빈도 집계 → 화제성 랭킹 문자열. '많이 다뤄짐=심리 몰림' 근사."""
    if not arts:
        return ""
    _blob = " ".join(arts)
    _cnt = {}
    for _th, _kws in _BUZZ_THEMES.items():
        _n = sum(_blob.count(_k) for _k in _kws)
        if _n:
            _cnt[_th] = _n
    if not _cnt:
        return ""
    _rank = sorted(_cnt.items(), key=lambda x: x[1], reverse=True)[:top]
    return " · ".join(f"{_th} {_n}건" for _th, _n in _rank)


def _naver_ranking_news(top=15):
    """[피드백 반영] 네이버 금융 '많이 본 뉴스' 실제 클릭 랭킹 — finance.naver.com/news 스크랩.
    _topic_buzz(여러 매체 반복언급=화제성 근사)와 달리, 이건 독자가 실제로 많이 '클릭'한 뉴스라
    개미 심리(뭘 실제로 찾아봤나)에 더 직접적인 신호. 반환 제목 리스트(최신 랭킹순), 실패 시 [].
    ⚠️ finance.naver.com 구버전 페이지 구조 기반(HTML 바뀌면 깨질 수 있음) — 0건이면 진단 로그 확인."""
    import re as _re
    import html as _html_mod
    _hdr = {"User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                           "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"),
            "Referer": "https://finance.naver.com/news/", "Accept-Language": "ko-KR,ko;q=0.9"}
    try:
        _r = requests.get("https://finance.naver.com/news/news_list.naver?mode=RANK",
                          headers=_hdr, timeout=8)
        _r.encoding = "euc-kr"
        _html = _r.text
    except Exception as _e:
        print(f"[많이본뉴스 진단] 요청 실패: {type(_e).__name__}: {_e}")
        return []
    # 기사 링크(/news/news_read.naver?... 또는 /news/read.naver?...) 안의 텍스트만 제목 후보로 추출.
    # 클래스명 등 마크업이 바뀌어도 안 깨지게 href 패턴(구조)만으로 매칭 — _market_investor()와 동일 전략.
    # (.*?)는 DOTALL로 <a>...</a> 내부의 중첩 태그(예: 말줄임 아이콘 <span>)까지 통째로 잡은 뒤
    # 아래서 태그를 벗겨낸다 — [^<]+로 첫 중첩 태그에서 끊기면 제목이 잘리는 문제 방지.
    _cands = _re.findall(r'<a[^>]+href="[^"]*news_read\.naver\?[^"]*"[^>]*>(.*?)</a>', _html, _re.S)
    if not _cands:
        _cands = _re.findall(r'<a[^>]+href="[^"]*/news/read\.naver\?[^"]*"[^>]*>(.*?)</a>', _html, _re.S)
    titles, seen = [], set()
    for _t in _cands:
        _t = _re.sub(r"<[^>]+>", "", _t)                # 중첩 태그 제거
        _t = _html_mod.unescape(_t)                      # &hellip;·&ldquo; 등 HTML 엔티티 디코딩
        _t = _re.sub(r"\s+", " ", _t).strip()
        if len(_t) < 6 or _t in seen:                  # 너무 짧은 건 아이콘·번호 텍스트일 가능성
            continue
        seen.add(_t); titles.append(_t)
        if len(titles) >= top:
            break
    if not titles:
        print(f"[많이본뉴스 진단] 파싱 0건 — 페이지 구조 확인 필요(응답 {len(_html)}자)")
    return titles


def _rss_news(per_feed=40, hours=12):
    """국내 증권 + 세계/산업 RSS에서 최근 `hours`시간 이내 뉴스 수집(피드별 상한 per_feed).
    [{title,description,src,time,ts}]. pubDate로 12시간 필터 → 최신순. feedparser 없이 stdlib 파싱."""
    import xml.etree.ElementTree as _ET
    import re as _re
    from email.utils import parsedate_to_datetime as _pdt
    _kst = datetime.datetime.utcnow() + datetime.timedelta(hours=9)
    _cutoff = _kst - datetime.timedelta(hours=hours)
    arts = []
    for _nm, _url in _RSS_FEEDS:
        try:
            r = requests.get(_url, timeout=6, headers={"User-Agent": "Mozilla/5.0"})
            if r.status_code != 200:
                print(f"[RSS 진단] {_nm} HTTP {r.status_code}")
                continue
            _root = _ET.fromstring(r.content)
            _cnt = 0
            for _it in _root.iter("item"):
                if _cnt >= per_feed:
                    break
                _t = (_it.findtext("title") or "").strip()
                _d = _re.sub(r"<[^>]+>", "", _it.findtext("description") or "").strip()
                _pd = _it.findtext("pubDate") or ""
                _tm, _ts = "", None
                try:
                    _dt = _pdt(_pd)                        # RFC822 → datetime
                    if _dt.tzinfo:
                        _dt = _dt.astimezone(datetime.timezone(datetime.timedelta(hours=9))).replace(tzinfo=None)
                    _ts = _dt
                    _tm = _dt.strftime("%H:%M")
                except Exception:
                    pass
                if _ts is not None and _ts < _cutoff:     # 12시간 초과된 오래된 뉴스 제외
                    continue
                if _t:
                    arts.append({"title": _t, "description": _d, "src": _nm, "time": _tm, "ts": _ts})
                    _cnt += 1
            print(f"[RSS 진단] {_nm} {_cnt}건(최근 {hours}h)")
        except Exception as _e:
            print(f"[RSS 진단] {_nm} 예외: {type(_e).__name__}")
    # 최신순 정렬(시각 있는 것 우선)
    arts.sort(key=lambda a: a.get("ts") or datetime.datetime(1970, 1, 1), reverse=True)
    return arts


# [실사용 발견] 콘솔 [Gemini 진단]에서 "gemini-2.5-pro:NotFound" 확인 — 이 계정/API 버전에서
# 모델명 자체가 안 잡힘(할당량과 무관한 영구 실패). 쿼터 상황과 무관하게 항상 시도해볼 안정적인
# 모델을 폴백에 추가(gemini-2.5-flash의 ResourceExhausted는 오늘 테스트로 인한 일시적 쿼터 소진으로 추정).
_GEMINI_MODELS = ("gemini-2.5-flash", "gemini-flash-latest", "gemini-2.0-flash", "gemini-2.5-pro")


def _gemini_generate(gkey, prompt):
    """Gemini 텍스트 생성 — 모델 후보 순차 시도. 실패/미설치 시 None(진단 출력)."""
    try:
        import google.generativeai as genai
    except Exception as _ie:
        print(f"[Gemini 진단] 라이브러리 미설치 → py -m pip install google-generativeai  ({_ie})")
        return None
    try:
        genai.configure(api_key=gkey)
    except Exception as _ce:
        print(f"[Gemini 진단] 설정 오류: {_ce}")
        return None
    _errs = []
    for _mn in _GEMINI_MODELS:
        try:
            _resp = genai.GenerativeModel(_mn).generate_content(
                prompt, request_options={"timeout": 60})   # 큰 프롬프트 대비(무한대기 방지)
            _txt = getattr(_resp, "text", None)
            if _txt:
                return _txt.strip()
            _errs.append(f"{_mn}:빈응답")
        except Exception as _ge:
            _errs.append(f"{_mn}:{type(_ge).__name__}")
    print(f"[Gemini 진단] 전 모델 실패 — {' / '.join(_errs)[:250]}")
    return None


_NEWS_KEYWORDS = ("특징주", "수주", "실적", "신약 임상", "정책 수혜")


def _stock_news_titles(code, n=10):
    """종목 최근 뉴스 제목 리스트 — 네이버 모바일 뉴스 API. 실패 시 []."""
    titles = []
    try:
        r = requests.get(f"https://m.stock.naver.com/api/news/stock/{code}?pageSize={n}&page=1",
                         headers={"User-Agent": "Mozilla/5.0", "Referer": "https://m.stock.naver.com/"},
                         timeout=5)
        _j = r.json()

        def _w(o):
            if isinstance(o, dict):
                for k, v in o.items():
                    if k in ("title", "titleText", "aiTitle") and isinstance(v, str):
                        titles.append(v)
                    else:
                        _w(v)
            elif isinstance(o, list):
                for it in o:
                    _w(it)
        _w(_j)
    except Exception:
        pass
    # 중복 제거·상한
    _out = []
    for t in titles:
        if t not in _out:
            _out.append(t)
    return _out[:n]


def _gemini_stock_news_verdict(gemini_key, code, name):
    """[V21.7] 종배 확정픽 AI 뉴스판정 — 최근 뉴스 제목을 Gemini가 읽고 오버나이트 적합성 한 줄.
    반환: '\\n🤖 AI뉴스: ...' or ''. Gemini/뉴스 없으면 빈 문자열(무영향)."""
    if not gemini_key:
        return ""
    _titles = _stock_news_titles(code, 10)
    if not _titles:
        return ""
    _prompt = (f"종목 {name}({code})의 최근 뉴스 제목이야. "
               "종가배팅(오늘 종가 매수→내일 아침 시가에 익절하는 오버나이트 단타)에 적합한지 딱 한 줄로 판정해.\n"
               "[뉴스제목]\n" + "\n".join("- " + t for t in _titles) + "\n"
               "[출력 형식·한 줄]: 판정(호재/중립/악재) · 재료강도(상/중/하) · "
               "오버나이트적합(적합/주의/부적합) · 핵심이유(짧게). "
               "이미 재료로 급등해 차익실현 위험이면 '주의', 악재면 '부적합'.")
    _v = _gemini_generate(gemini_key, _prompt)
    return f"\n🤖 AI뉴스: {_v.strip()}" if _v else ""


def _watchlist_check(token, key, secret, code, px, chg, turn, ng=None):
    """[V22.6] 관심종목 10대 기준 중 자동측정 가능 항목 체크(사용자 매매원칙 적용).
    측정: ①거래대금상위 ②500억+ ③외인/기관수급 ⑤정배열·전고/신고 ⑥재료 ⑨끼(변동성). 반환: 통과 리스트."""
    _p = []
    try:
        if turn and turn >= 50_000_000_000:                 # ② 거래대금 500억+
            _p.append("거래대금500억+")
        if code in {s["code"] for s in _volume_rank(token, key, secret, top=40)}:  # ① 거래대금 상위
            _p.append("거래대금상위")
        _f, _o = _investor_est(token, key, secret, code)    # ③ 외인/기관 수급(+)
        if (_f + _o) > 0:
            _p.append("수급유입")
        ds = _daily_setup(token, key, secret, code, px)     # ⑤ 정배열(px>5MA>20MA)
        if ds and ds.get("ma5") and ds.get("ma20") and px > ds["ma5"] > ds["ma20"]:
            _p.append("정배열")
        _rh = _recent_high(token, key, secret, code, 20)    # ⑤ 전고 근접/신고가
        if _rh and px >= _rh:
            _p.append("신고가")
        elif _rh and px >= _rh * 0.98:
            _p.append("전고근접")
        if ng in ("S", "A"):                                # ⑥ 재료 모멘텀
            _p.append(f"재료{ng}급")
    except Exception:
        pass
    return _p


def _verify_news_picks(token, key, secret, report):
    """[V21.6] Gemini 브리핑에서 6자리 종목코드 추출 → KIS로 오늘 차트상태 검증(선반영/거래대금).
    반환: 검증 텍스트 or ''. 뉴스픽이 이미 급등했으면 sell-the-news, 안 움직였으면 내일 여지."""
    if not (token and report):
        return ""
    import re as _re
    # [V25.14] 추천 구간(📌 주목 테마 ~ ⚠️피할것 앞)만 검증 — 피할것·주도주 서술 종목을
    #   '✅내일 주목'으로 표시하던 모순 제거(브리핑 성적표 기록과 동일 기준).
    _c1 = report.find("📌"); _c2 = report.find("⚠️")
    if _c2 < 0:
        _c2 = report.find("피할")
    _region = report[(_c1 if _c1 >= 0 else 0):(_c2 if _c2 > 0 else len(report))]
    # '종목명(코드)' 쌍에서 이름 맵 추출 → 검증줄에 코드 대신 종목명 표시
    _name_map = {}
    for _nm, _cd in _re.findall(r"([가-힣A-Za-z0-9·&.\-]{2,20}?)\s*\((\d{6})\)", _region):
        _name_map.setdefault(_cd, _nm.strip())
    _codes = []
    for _c in _re.findall(r"\(?(\d{6})\)?", _region):        # 괄호 안/밖 6자리(추천 구간만)
        if _c not in _codes:
            _codes.append(_c)
    _codes = _codes[:8]
    if not _codes:
        return ""
    _lines = []
    for _cd in _codes:
        try:
            _px, _chg, _turn = _price_and_turnover(token, key, secret, _cd)
            if not _px:
                continue
            _disp = _ma20_disparity(token, key, secret, _cd, _px)
            _dt = f"이격 {_disp:+.0f}%" if _disp is not None else "이격 –"
            _tk = f"거래대금 {(_turn or 0)/1e8:,.0f}억"
            # 판정: 이미 급등(등락≥5 or 이격 심한과열) = sell-the-news / 저조 거래 = 관심밖 / 그 외 = 주목
            if (_chg or 0) >= 5.0 or (_disp is not None and _disp >= DISP_BLOCK):
                _vd = "⚠️이미 급등(선반영·추격주의)"
            elif (_turn or 0) < 10_000_000_000:
                _vd = "💤거래 저조(관심 유입 확인 필요)"
            else:
                _vd = "✅거래 받쳐줌(내일 주목)"
            _dn = _name_map.get(_cd, _cd)              # 종목명(없으면 코드)
            _lines.append(f"• {_dn} {_px:,}({(_chg or 0):+.1f}%)·{_dt}·{_tk} → {_vd}")
        except Exception:
            continue
    if not _lines:
        return ""
    return "\n🔍 뉴스픽 차트검증(오늘 종가 기준)\n" + "\n".join(_lines)


_YOUTUBE_CHANNEL_HANDLE = "hkwowtv"      # [7.120] 사용자 지정 — 한국경제TV 공식 유튜브
_YOUTUBE_CHANNEL_ID_CACHE_FILE = os.path.join(BASE, "youtube_channel_id_cache.json")
_YOUTUBE_MAX_VIDEOS = 12          # 한 번에 요약할 영상 수 상한(Gemini 토큰·처리시간 보호)
_YOUTUBE_TRANSCRIPT_CHARS_CAP = 4000   # 영상당 자막 글자수 상한(장시간 라이브 하이라이트 대비)


def _youtube_resolve_channel_id(handle):
    """[7.120] 유튜브 채널 핸들(@hkwowtv) → 채널ID(UC...) 변환. 공식 API의 channels.list가
    최근엔 forHandle 파라미터도 지원하지만, 이 코드가 호출하는 시점에 그 기능이 확실히
    동작한다고 보장 못 해서(추측 안 함) 대신 채널 페이지 HTML에 항상 박혀있는
    "channelId":"UC..." 값을 직접 추출(네이버 스크래핑과 같은 성격 — 비공식이지만 구조가
    단순해 안정적). 채널ID는 한번 정해지면 안 바뀌므로 성공하면 영구 캐시(TTL 없음 —
    KRX 마스터처럼 주기적으로 다시 받을 필요가 없음). 실패 시 None.
    [7.129] 사용자 실사용 중 "채널ID 파싱 0건" 확인 — 이 샌드박스는 youtube.com 자체가
    네트워크 정책상 막혀있어 실제 페이지 구조를 직접 들여다보고 원인을 못 박진 못했음(추측 안
    함). 대신 YouTube 채널 페이지에 "channelId" 외에도 흔히 같이 박혀있는 필드
    (canonical 링크의 /channel/UC..., "externalId", "browseId")까지 순서대로 시도해 견고성을
    높이고, 전부 실패하면 다음 재현 때 바로 원인을 알 수 있게 상태코드·최종 URL·페이지
    길이를 로그에 남김(이전엔 "0건"이라고만 찍혀 사용자가 직접 페이지소스를 열어봐야 했음)."""
    try:
        with open(_YOUTUBE_CHANNEL_ID_CACHE_FILE, encoding="utf-8") as f:
            _c = json.load(f)
        if _c.get("handle") == handle and _c.get("channel_id"):
            return _c["channel_id"]
    except Exception:
        pass
    import re as _re
    try:
        r = requests.get(f"https://www.youtube.com/@{handle}",
                         headers={"User-Agent": "Mozilla/5.0"}, timeout=10)
    except Exception as _e:
        print(f"[유튜브정리] 채널ID 조회 실패: {type(_e).__name__}")
        return None
    _m = (_re.search(r'"channelId":"(UC[a-zA-Z0-9_-]{22})"', r.text)
          or _re.search(r'rel="canonical" href="https://www\.youtube\.com/channel/(UC[a-zA-Z0-9_-]{22})"', r.text)
          or _re.search(r'"externalId":"(UC[a-zA-Z0-9_-]{22})"', r.text)
          or _re.search(r'"browseId":"(UC[a-zA-Z0-9_-]{22})"', r.text))
    if not _m:
        print(f"[유튜브정리] 채널ID 파싱 0건 — status={r.status_code} 최종URL={r.url} "
              f"응답길이={len(r.text)}자 (페이지 구조 확인 필요)")
        return None
    _cid = _m.group(1)
    try:
        _atomic_write_json(_YOUTUBE_CHANNEL_ID_CACHE_FILE, {"handle": handle, "channel_id": _cid})
    except Exception:
        pass
    return _cid


def _youtube_recent_videos(api_key, channel_id, hours=24):
    """[7.120] 공식 YouTube Data API(search.list)로 최근 hours시간 내 업로드 영상 목록
    (제목·video_id·업로드시각) 조회 — 공식 API라 안정적. 자막(실제 발언 내용)은 이 API로
    못 가져옴(제3자 영상은 OAuth 없이 captions.download 불가 — 구글 공식 정책, 아래
    _youtube_transcript 독스트링 참고) — 그래서 영상 목록만 이 함수로, 자막은 따로. 실패 시 []."""
    _since = (datetime.datetime.utcnow() - datetime.timedelta(hours=hours)).strftime("%Y-%m-%dT%H:%M:%SZ")
    try:
        r = requests.get("https://www.googleapis.com/youtube/v3/search",
                         params={"key": api_key, "channelId": channel_id, "part": "snippet",
                                 "order": "date", "type": "video", "maxResults": 50,
                                 "publishedAfter": _since}, timeout=10)
        j = r.json()
    except Exception as _e:
        print(f"[유튜브정리] 영상 목록 조회 실패: {type(_e).__name__}")
        return []
    if "error" in j:
        print(f"[유튜브정리] API 오류: {str(j['error'].get('message', ''))[:100]}")
        return []
    out = []
    for it in j.get("items", []):
        _vid = (it.get("id") or {}).get("videoId")
        _sn = it.get("snippet") or {}
        if _vid:
            out.append({"video_id": _vid, "title": _sn.get("title", ""),
                       "published_at": _sn.get("publishedAt", "")})
    return out


def _extract_balanced_json_array(html, key):
    """[7.130] "key":[ 뒤에 오는 JSON 배열을 괄호 깊이 추적으로 정확히 추출.
    사용자 실사용 중 "영상은 찾았지만 자막을 하나도 가져오지 못함"이 전수(全) 영상에서
    재현돼 비탐욕 정규식 (\\[.*?\\])을 재검증한 결과 확인된 버그 — captionTracks 원소의
    "name" 필드가 {"simpleText":...} 대신 {"runs":[...]} 형식(둘 다 YouTube가 실제 쓰는
    형식)이면 중첩 대괄호 때문에 정규식이 그 배열의 첫 ']'에서 끊겨 불완전한 JSON이 되고
    json.loads가 실패함(실제 재현 확인) — 그래서 자막 유무와 무관하게 거의 모든 영상에서
    조용히 실패했을 가능성이 큼. 문자열 리터럴 안의 대괄호는 깊이 계산에서 제외. 못 찾으면
    None."""
    _marker = f'"{key}":['
    _start = html.find(_marker)
    if _start == -1:
        return None
    _i = _start + len(_marker) - 1    # '[' 위치
    _depth = 0
    _in_str = False
    _esc = False
    for _j in range(_i, len(html)):
        _c = html[_j]
        if _in_str:
            if _esc:
                _esc = False
            elif _c == "\\":
                _esc = True
            elif _c == '"':
                _in_str = False
            continue
        if _c == '"':
            _in_str = True
        elif _c == "[":
            _depth += 1
        elif _c == "]":
            _depth -= 1
            if _depth == 0:
                return html[_i:_j + 1]
    return None


def _youtube_transcript(video_id):
    """[7.120] 비공식 자막 추출 — 영상 시청 페이지 HTML에 박혀있는 captionTracks 목록에서
    한국어(사람이 올린 자막 우선, 없으면 자동생성) 트랙의 baseUrl을 찾아 자막 텍스트를 가져옴.
    공식 API(captions.download)는 제3자(채널 소유자 아닌) 영상에는 OAuth 없이 쓸 수 없음
    (구글 공식 문서 — "Your request must be authorized using OAuth 2.0", API 키만으론 403) —
    그래서 영상 목록은 공식 API로, 자막만 어쩔 수 없이 비공식 경로로(네이버 스크래핑과 같은
    성격 — 페이지 구조가 바뀌면 깨질 수 있음, 그때그때 영상 하나만 건너뛰고 나머지는 계속
    처리). 실패 시 빈 문자열.
    [7.130] captionTracks 배열 추출을 비탐욕 정규식에서 괄호 깊이 추적(_extract_balanced_
    json_array)으로 교체(아래 그 함수 독스트링 참고 — 실제 확인된 파싱 버그). 각 실패
    지점에 진단 로그 추가 — 이전엔 어느 단계에서 왜 실패했는지 전혀 안 보였음."""
    import re as _re
    import html as _html_mod
    try:
        r = requests.get(f"https://www.youtube.com/watch?v={video_id}",
                         headers={"User-Agent": "Mozilla/5.0", "Accept-Language": "ko-KR,ko;q=0.9"},
                         timeout=10)
        _html = r.text
    except Exception as _e:
        print(f"[유튜브정리] {video_id} 시청페이지 조회 실패: {type(_e).__name__}")
        return ""
    _arr = _extract_balanced_json_array(_html, "captionTracks")
    if _arr is None:
        print(f"[유튜브정리] {video_id} captionTracks 없음(자막 미제공 영상이거나 "
              f"페이지 구조 변경 — status={r.status_code} 응답길이={len(_html)}자)")
        return ""
    try:
        _tracks = json.loads(_arr)
    except Exception as _e:
        print(f"[유튜브정리] {video_id} captionTracks JSON 파싱 실패: {type(_e).__name__}")
        return ""
    if not _tracks:
        print(f"[유튜브정리] {video_id} captionTracks 배열은 찾았으나 원소 0개(자막 미제공)")
        return ""
    _track = (next((t for t in _tracks if t.get("languageCode") == "ko" and t.get("kind") != "asr"), None)
             or next((t for t in _tracks if t.get("languageCode") == "ko"), None)
             or _tracks[0])
    _base = _track.get("baseUrl")
    if not _base:
        print(f"[유튜브정리] {video_id} 자막 트랙은 찾았으나 baseUrl 없음")
        return ""
    try:
        _tr = requests.get(_base.replace("\\u0026", "&"), headers={"User-Agent": "Mozilla/5.0"}, timeout=10)
        _xml = _tr.text
    except Exception as _e:
        print(f"[유튜브정리] {video_id} 자막 다운로드 실패: {type(_e).__name__}")
        return ""
    # [7.131] 7.130으로 captionTracks 파싱은 고쳤는데도 사용자 재현에서 여전히 "자막을 하나도
    # 못 가져옴" — 7.130 진단 로그가 하나도 안 찍힌 걸 보면 이 지점(baseUrl까지는 정상 도달,
    # 그런데 XML에서 <text> 태그를 못 찾음)에서 조용히 비어있는 문자열이 나가고 있었을 가능성이
    # 큼. baseUrl 기본 포맷이 TTML이 아닐 수 있어(예: WebVTT 등 다른 포맷) 이 정규식과 안 맞을
    # 수 있음 — 추측 대신 실제 응답 상태코드·길이·앞부분을 로그에 남겨 다음 재현 때 바로 확인.
    _lines = _re.findall(r"<text[^>]*>(.*?)</text>", _xml, _re.S)
    if not _lines:
        print(f"[유튜브정리] {video_id} 자막 XML에서 <text> 태그 0개 — "
              f"status={_tr.status_code} 응답길이={len(_xml)}자 "
              f"앞부분={_xml[:150]!r}")
        return ""
    _text = " ".join(_html_mod.unescape(_re.sub(r"<[^>]+>", "", l)) for l in _lines)
    return _re.sub(r"\s+", " ", _text).strip()


def _gemini_youtube_video_text(gkey, video_url):
    """[7.132] 사용자 제보 — 막 올라온(업로드 수십분 이내) 영상은 YouTube 자동자막이 아직
    생성되지 않아 _youtube_transcript(공식 자막 스크래핑)가 항상 빈 문자열을 반환함(실제
    확인됨 — 실패한 영상을 사용자가 직접 열어 CC 버튼에 자막 자체가 없었음을 확인). Gemini
    API가 유튜브 영상 URL을 직접 받아(file_data.file_uri) 음성·화면을 이해하는 공식 기능을
    이용해, 공식 자막 유무와 무관하게 영상 내용을 텍스트로 받아오는 폴백. 자막 스크래핑보다
    비용(Gemini 호출)이 들어 _youtube_fetch_highlights에서 자막이 없을 때만 보조적으로 호출.
    실패 시 None(호출부가 "그래도 못 가져옴"으로 처리)."""
    try:
        import google.generativeai as genai
    except Exception as _ie:
        print(f"[유튜브정리] Gemini 영상이해 폴백 — 라이브러리 미설치: {_ie}")
        return None
    try:
        genai.configure(api_key=gkey)
    except Exception as _ce:
        print(f"[유튜브정리] Gemini 영상이해 폴백 — 설정 오류: {_ce}")
        return None
    _prompt = ("이 유튜브 영상에서 사람이 말하는 내용을 핵심 위주로 한국어 텍스트로 정리해줘 "
               "(자막 대용 — 전부 받아적을 필요는 없고 언급된 종목·테마·전망·근거 중심으로).")
    _errs = []
    for _mn in _GEMINI_MODELS:
        try:
            _resp = genai.GenerativeModel(_mn).generate_content(
                [{"file_data": {"file_uri": video_url}}, _prompt],
                request_options={"timeout": 90})   # 영상 처리라 텍스트 전용보다 넉넉히
            _txt = getattr(_resp, "text", None)
            if _txt:
                return _txt.strip()
            _errs.append(f"{_mn}:빈응답")
        except Exception as _ge:
            _errs.append(f"{_mn}:{type(_ge).__name__}")
    print(f"[유튜브정리] Gemini 영상이해 폴백 전 모델 실패 — {' / '.join(_errs)[:250]}")
    return None


def _youtube_fetch_highlights(youtube_key, hours=24, gemini_key=None):
    """[7.121] check_youtube_digest(예약 실행)와 대시보드 "지금 정리하기" 버튼(수동 실행)이
    같은 수집 로직을 공유하도록 분리 — 채널ID 확인 → 최근 영상 목록(공식 API) → 영상별 자막
    (비공식 경로, 실패한 영상은 건너뜀) 수집까지 한 번에 처리. 반환 (video_rows, parts):
    video_rows=[{"title","video_id","published_at","transcript_ok","source"}, ...](화면
    표시용, 자막 추출 성공 여부 + 출처 포함), parts=["[제목]\\n자막...", ...](Gemini
    프롬프트용, 자막 확보한 것만). 채널ID 확인 실패 시 (None, []).
    [7.132] gemini_key가 있으면, 자막 스크래핑이 빈 결과일 때(주로 업로드 직후라 YouTube
    자동자막이 아직 안 만들어진 경우) _gemini_youtube_video_text로 한 번 더 시도 — 자막이
    있는 영상엔 추가 호출을 하지 않아(스크래핑 성공 시 바로 패스) 비용이 불필요하게 늘지
    않음."""
    _cid = _youtube_resolve_channel_id(_YOUTUBE_CHANNEL_HANDLE)
    if not _cid:
        return None, []
    _vids = _youtube_recent_videos(youtube_key, _cid, hours=hours)
    video_rows, parts = [], []
    for v in _vids[:_YOUTUBE_MAX_VIDEOS]:
        _tr = _youtube_transcript(v["video_id"])
        _source = "captions" if _tr else None
        if not _tr and gemini_key:
            _tr = _gemini_youtube_video_text(gemini_key, f"https://www.youtube.com/watch?v={v['video_id']}")
            _source = "gemini_video" if _tr else None
        video_rows.append({"title": v["title"], "video_id": v["video_id"],
                           "published_at": v.get("published_at", ""), "transcript_ok": bool(_tr),
                           "source": _source})
        if _tr:
            parts.append(f"[{v['title']}]\n{_tr[:_YOUTUBE_TRANSCRIPT_CHARS_CAP]}")
    return video_rows, parts


def _youtube_digest_prompt(parts, slot_label):
    """[7.121] 한국경제TV 하이라이트 자막 모음(parts) + 시점 라벨 → Gemini 프롬프트 문자열.
    check_youtube_digest·대시보드 버튼 공용(문구 중복 방지).
    [7.133] 사용자 피드백 — "엔비디아 실적발표일·앤트로픽 IPO 등 참고할수록 내용이 더 있었으면
    좋겠다", "핵심내용이 한눈에 보이게", "추천종목에 대한 설명도 좀더". 기존 "5~8줄 이내로
    간결하게"가 오히려 구체적 날짜·종목별 근거를 깎아내고 있었음 — 3개 이모지 섹션(일정/전망/
    종목)으로 구조화하고 날짜는 지어내지 말라는 가드만 추가. 또한 send_telegram이 일반
    텍스트 모드(parse_mode 없음)라 Gemini가 쓰는 마크다운(**굵게**)이 별표 그대로 찍히는
    것도 같이 확인돼 마크다운 금지 지시 추가."""
    return (
        f"다음은 한국경제TV 유튜브 채널에 최근 24시간 내 올라온 증권 방송 하이라이트 영상들의 "
        f"자막(음성을 텍스트로 변환한 것이라 오탈자가 있을 수 있음)입니다. {slot_label} 기준으로 "
        f"한국 개인 투자자가 참고할 만한 내용을 아래 형식 그대로 정리해주세요. 텔레그램에 일반 "
        f"텍스트로 전송되니 마크다운 기호(**, #, - 등)는 쓰지 말고 아래 이모지 제목만 그대로 "
        f"쓰세요.\n\n"
        f"📅 주요 일정\n"
        f"실적발표일·IPO·이벤트 등 영상에서 언급된 구체적 날짜·시점을 놓치지 말고 그대로 "
        f"적어주세요(예: 'OOO 실적발표 11/19'). 영상에 날짜가 명확히 안 나왔으면 "
        f"'일정 미확정'이라고만 쓰고 지어내지 마세요.\n\n"
        f"📊 시장 전망\n"
        f"전문가가 제시한 전망·근거를 요약(단정적 매수/매도 권유가 아니라 참고 의견으로 표현).\n\n"
        f"🎯 관심 종목\n"
        f"영상에서 언급된 종목·테마마다 '종목명 — 언급된 이유'를 한 줄씩(이름만 나열하지 말고 "
        f"왜 거론됐는지 구체적으로).\n\n"
        f"영상별로 나누지 말고 주제별로 통합해서 정리하세요.\n\n" + "\n\n".join(parts)[:30000]
    )


def check_youtube_digest(now_kst, state, token_tg, chat_id, youtube_key, gemini_key):
    """[7.120] 한국경제TV 유튜브 채널 하이라이트 정리본 — 사용자 요청("한국경제TV 유튜브
    에 나오는 정보가 괜찮아서 정리본을 받아보고 싶다")·확정된 운영 방식("최신 시간 기준으로
    정리, 24시간 넘어가는건 패스, 미장/국장 기준 하루 2번"). 최근 24시간 내 업로드된 영상을
    모아 자막을 Gemini로 요약해, 미장 마감 후 아침(07:00~08:35, check_morning_lineup_finalize
    와 동일 창)과 국장 마감 후 저녁(17:00~22:00, check_evening_news와 동일 창) 하루 2번 발송
    (각 창마다 당일 1회). 영상 목록은 공식 YouTube Data API, 자막은 비공식 경로
    (_youtube_transcript 독스트링 참고 — 공식 API는 제3자 영상 자막을 못 가져옴).
    [7.121] 수집·프롬프트 로직은 _youtube_fetch_highlights·_youtube_digest_prompt로 분리해
    대시보드 "지금 정리하기" 버튼과 공유(이 함수 자체 동작은 분리 전과 동일)."""
    if not (youtube_key and gemini_key):
        return
    m = now_kst.hour * 60 + now_kst.minute
    _morning = (7 * 60) <= m <= (8 * 60 + 35)
    _evening = (17 * 60) <= m <= (22 * 60)
    if not (_morning or _evening):
        return
    _slot = "morning" if _morning else "evening"
    today = now_kst.strftime("%Y%m%d")
    _done_key = f"yt_digest_{_slot}_day"
    if state.get(_done_key) == today:
        return
    _rows, _parts = _youtube_fetch_highlights(youtube_key, hours=24, gemini_key=gemini_key)
    if _rows is None:
        return                                    # 채널ID 확인 실패 — 이번 틱만 조용히 재시도 대기
    if not _rows:
        print("[유튜브정리] 최근 24시간 내 업로드 영상 없음")
        state[_done_key] = today
        return
    if not _parts:
        print("[유튜브정리] 자막 추출 전부 실패 — 건너뜀")
        state[_done_key] = today
        return
    _slot_label = "아침(미장 마감 후)" if _morning else "저녁(국장 마감 후)"
    _summary = _gemini_generate(gemini_key, _youtube_digest_prompt(_parts, _slot_label))
    if not _summary:
        state[_done_key] = today
        return
    send_telegram(token_tg, chat_id,
                  f"{SIG_INFO}\n📺 [한국경제TV 정리본·{_slot_label}]\n"
                  f"최근 24시간 하이라이트 {len(_parts)}건 요약\n\n{_summary}")
    state[_done_key] = today


def check_evening_news(now_kst, state, token_tg, chat_id, naver_id, naver_secret, gemini_key,
                       kis_key=None, kis_secret=None):
    """[V21.4] 저녁 뉴스 시황 스캐너(17:00~22:00, 당일 1회) — 마감 후 뉴스는 내일 갭·수급 선행지표.
    네이버/RSS 뉴스 수집 → Gemini가 '내일 주목 테마·대장주·해외변수·선반영주의' 브리핑 → KIS 차트검증 첨부.
    매수 아님(참고)."""
    m = now_kst.hour * 60 + now_kst.minute
    if not ((17 * 60) <= m <= (22 * 60)):
        return
    today = now_kst.strftime("%Y%m%d")
    if state.get("evening_news_day") == today:
        return
    import re as _re
    seen = set(); arts = []
    # [V22.1] 네이버 검색 API는 스코프 막힘(401 영구) → 시도 스킵, RSS만 사용(국내+세계 피드별 골고루)
    _src = "RSS"
    # [V22.8] 뉴스 기간 — 평일 24h(신선 재료). 월요일은 주말·금요일 마감후 뉴스 커버 위해 72h로 자동 확대.
    # [V25.9] 저녁 브리핑은 '항상 다음 거래일용' → 언제나 24h(최신 재료).
    #   월요일 저녁도 화요일용이라 주말(72h) 뉴스는 이미 월요일 장에 소화돼 노이즈일 뿐. 주말 커버는 '월요일 아침' 몫.
    _news_hours = 24
    for it in _rss_news(50, _news_hours):                 # 피드별 최대 50건·최근 N시간
        _t = it.get("title", "").replace("&quot;", '"').replace("&amp;", "&")
        _d = it.get("description", "")
        _k = _t[:40]
        if not _t or _k in seen:
            continue
        _tg = f"{it.get('src', '')} {it.get('time', '')}".strip()
        seen.add(_k); arts.append(f"[{_tg}] {_t} :: {_d}")   # [출처 시각] 태그(최근·구분)
    if not arts:
        print("[저녁뉴스] 수집 0건 — 네이버·RSS 모두 실패(네트워크/피드 확인)")
        # [V26.17] 사용자 제보 — "어제 저녁 브리핑 메시지를 못 받은 것 같다". 원인 추적: RSS 수집이
        # 0건이면 evening_news_day를 세팅하지 않고 그냥 return해서 다음 루프에 재시도는 하지만,
        # 그 사이 사용자에게는 아무 메시지도 안 감 — 대체종배·시가배팅 등의 "0건 침묵" 패턴과 같은
        # 결함인데, 저건 "후보 없음"(콘솔 로그만으로 충분)인 반면 이건 "오늘 저녁 브리핑 자체가
        # 통째로 안 나갈 수 있다"는 더 심각한 사안이라 텔레그램 고지가 필요하다고 판단. 같은 저녁에
        # 재시도마다 스팸 가지 않도록 하루 1회만 발송(실패가 풀려서 나중에 정상 브리핑이 가면 그건
        # 그것대로 또 감 — evening_news_day는 여기서 안 건드리므로 재시도·정상발송 동작은 그대로 유지).
        if state.get("evening_news_fail_day") != today:
            if send_telegram(token_tg, chat_id,
                             "⚠️[저녁뉴스] 오늘 저녁 브리핑 수집 실패(RSS 피드 0건 — 네트워크/피드 문제로 "
                             "추정) · 이후 주기마다 자동 재시도하며, 수집되면 정상 브리핑이 나갑니다. "
                             "22시까지 계속 실패하면 오늘은 브리핑이 아예 안 나갈 수 있습니다."):
                state["evening_news_fail_day"] = today
        return
    print(f"[저녁뉴스] 소스={_src} · 수집 {len(arts)}건(최근 {_news_hours}h)")
    _batch = "\n".join(arts[:80])
    # [V22.2] 실측 시장데이터 주입 — AI가 뉴스 서사로 방향 상상(예:'유가 상승') 못 하게, 실제 수치를 우선시키게.
    try:
        _ct = kis_token(kis_key, kis_secret) if (kis_key and kis_secret) else None
        _, _, _mdetail, _ = compute_macro(_ct, kis_key, kis_secret)
    except Exception:
        _mdetail = ""
    # [V22.4] 오늘 거래대금 상위 20종 주입 — 뉴스 테마 vs 실제 자금 몰린 종목 교차(거래대금이 먼저)
    _vtok = kis_token(kis_key, kis_secret) if (kis_key and kis_secret) else None
    _vrank_txt = ""; _vlead_news = ""; _affl_txt = ""
    try:
        if _vtok:
            _vr = _volume_rank(_vtok, kis_key, kis_secret, top=20)
            # [실사용 발견 — 우리기술 사례] 전일+21.2%·이격+22%·재료불명 종목이 추천 후 장중 -16.6%까지
            # 밀린 실제 사례 확인. Gemini가 재료직접성만으로 과열도를 스스로 계산하긴 어려워서, 이미
            # 계산돼있는 등락률에 과열 여부를 직접 태그로 박아 판단 부담을 줄임(중요7의 근거 데이터로 사용).
            _vrank_txt = "\n".join(
                f"- {s['name']}({s['code']}) {s['chg']:+.1f}%"
                + (" ⚠️단기과열(전일+15%↑)" if s['chg'] >= 15 else "")
                + f" 거래대금 {s['turnover']/1e8:,.0f}억"
                for s in _vr if s.get("turnover"))
            # [V22.5] 역방향 — 거래대금 상위 8종의 종목뉴스 조회(돈 몰린 이유·모멘텀 지속성 분석용)
            _lead = []
            _affl_master = _krx_master_cached()   # [7.153] 7일 캐시 — 매 실행마다 새로 받지 않음
            _affl_lines = []
            for s in [x for x in _vr if x.get("turnover")][:8]:
                _tt = _stock_news_titles(s["code"], 3)
                if _tt:
                    _lead.append(f"● {s['name']}({s['code']}) {s['chg']:+.1f}%·{s['turnover']/1e8:,.0f}억: "
                                 + " / ".join(_tt[:3]))
                    # [7.153] 사용자 요청 — 모회사-자회사 실적 괴리 스크리닝. 거래대금 상위 종목의
                    # 뉴스가 이미 재료등급 'A'(실적·영업이익·흑자전환 등 — _NEWS_A_KW)면, 같은 계열명으로
                    # 시작하는 다른 상장사(KRX 마스터 실제 매칭, 추측 아님)를 계열 후보로 찾아 Gemini에
                    # 참고자료로 전달(화신 실적 호조→화신정공 갭상승을 놓쳤던 12/22 실사례에서 착안).
                    if _affl_master:
                        _g, _gbad = _classify_catalyst_titles(_tt)
                        if _g == "A" and not _gbad:
                            _aff = _group_affiliate_candidates(s["name"], _affl_master)
                            if _aff:
                                _affl_lines.append(f"- {s['name']}({s['code']}) 실적 뉴스 → 계열 후보: "
                                                    + ", ".join(f"{n}({c})" for n, c in _aff))
            _vlead_news = "\n".join(_lead)
            _affl_txt = "\n".join(_affl_lines)
    except Exception as _vre:
        print("거래대금랭킹 주입 오류:", _vre)
    _buzz = _topic_buzz(arts)                              # [V25.50 D] 뉴스 화제성 랭킹(반복 언급=심리 몰림)
    if _buzz:
        print(f"[저녁뉴스] 화제성 랭킹: {_buzz}")
    # [피드백 반영] 네이버 '많이 본 뉴스' 실제 클릭 랭킹 — _buzz(매체 반복언급)와 다른 신호(독자 실제 클릭).
    _ranking = _naver_ranking_news(15)
    if _ranking:
        print(f"[저녁뉴스] 많이본뉴스 {len(_ranking)}건 확보")
    _ranking_txt = "\n".join(f"{_i}. {_t}" for _i, _t in enumerate(_ranking, 1)) or "(수집 실패)"
    report = None
    if gemini_key:
        _prompt = ("너는 한국 주식 실전 트레이더야. 아래는 오늘 장 마감 후 뉴스(각 줄 앞 [출처 시각] — 증권/세계/산업). "
                   "★장 마감(15:30) 이후 나온 최근 뉴스일수록 내일 갭·수급에 더 직접적이니 우선 고려해★ "
                   "한국 증시는 미국장·반도체 글로벌·지정학·환율에 크게 좌우되니 "
                   "★[세계] 뉴스가 내일 한국장(코스피/코스닥)에 미칠 영향을 반드시 반영해★ 내일 주목 종목/테마를 골라줘. "
                   "이미 오늘 크게 오른 재료는 sell-the-news 주의, 불확실하면 솔직히 '재료 약함'이라고 해.\n\n"
                   "★★중요1: 아래 [실측 시장데이터]가 실제 현재 수치야. 뉴스에서 '유가 상승·환율 급등' 같은 방향을 "
                   "네 마음대로 추론하지 말고, 반드시 이 실측값을 우선해. 뉴스 서사와 실측이 다르면(예: 지정학 우려 뉴스지만 "
                   "WTI 실제 하락) 실측을 따르고 그 괴리를 명시해.★★\n"
                   "★★중요2: 주가는 팩트보다 '개인투자자(개미) 군중심리'로 움직여. 각 재료가 개미에게 어떤 감정"
                   "(공포/탐욕/추격/기대/실망)을 유발할지, 그래서 내일 수급이 몰릴지(매수 유입) 빠질지(회피) 예측해. "
                   "단, 심리는 추정이니 실측·차트와 충돌하면 무리한 낙관 금지.★★\n"
                   "★★중요3: [오늘 거래대금 상위]가 오늘 실제 자금이 몰린 종목이야. 뉴스 테마가 여기 상위 종목과 겹치면 "
                   "'실제 수급 확인=강한 재료', 뉴스만 있고 거래대금 상위에 없으면 '재료만·자금 미유입=약함'으로 판정해. "
                   "거래대금 상위인데 관련 뉴스 없으면 '숨은 주도주'로 이유를 추정해봐.★★\n"
                   "★★중요4: [거래대금 주도주 뉴스]는 오늘 실제 돈이 몰린 종목의 뉴스야. 각 종목이 오늘 왜 올랐는지(재료), "
                   "그 모멘텀이 단발인지 며칠 갈지(지속성), 내일도 자금이 더 들어올지 판정해. 이게 '정답(자금)을 먼저 보고 이유를 찾는' 방식이야.★★\n"
                   "★★중요5: [뉴스 화제성 랭킹]은 오늘 여러 매체가 반복 언급한 테마(=개미 관심 몰림) 순위야. 상위 테마일수록 "
                   "내일 개미 수급이 붙기 쉬우니 TOP3 선정 시 가중치를 높여. 단 이미 급등·선반영이면 오히려 차익실현 경계로 판단해.★★\n"
                   "★★중요6: [네이버 많이 본 뉴스]는 매체 보도량이 아니라 '독자가 실제로 클릭해서 읽은' 순위야 — "
                   "화제성 랭킹보다 더 직접적인 개미 관심 지표. 단, 이건 '개미가 뭘 보고 있나'라는 심리 보조지표일 뿐 "
                   "사실 등급이 아니야 — 🧠시장심리 문단에서만 참고하고, 📌주목 테마(대장주 선정)의 근거로 직접 쓰지 마. "
                   "(예: K뷰티가 많이 본 뉴스 상위여도 그 자체로 K뷰티를 주목 테마에 넣을 근거는 안 됨).★★\n"
                   "★★중요7: 재료의 '직접성'을 구분해 — 같은 '호재처럼 보이는' 뉴스도 종류에 따라 등급이 다르다:\n"
                   "  A(직접): DART 공시·확정 공급계약/수주·실적 발표·임상·허가 결과 — 금액·상대방·기간이 명확\n"
                   "  A-(직접 임박): 계약 체결 예정·구체적 파트너십·투자 라운드 주도\n"
                   "  B(간접): 산업 전반 수혜 가능성·증권사 리포트(목표가는 의견일 뿐 계약 아님)·경쟁사 이슈\n"
                   "  C(거시/테마): 유가·환율·금리·지정학 뉴스로 인한 국내 테마 반응(해당 종목의 직접 계약이 없으면 여기)\n"
                   "  D: 루머·출처불명·오래된 재탕\n"
                   "  ★특히 아래는 실무에서 자주 과대평가되니 주의: "
                   "① ETF 편입은 그 종목의 매출·실적 계약이 아니다(설정액·순유입 불명이면 B, A급 아님) "
                   "② 오너家 등 특수관계인 간 장외 지분매매는 정규시장 장내 매도 물량·거래대금 증가와 다른 이벤트다(수급 영향 직접 연결 금지) "
                   "③ 국내기업의 해외기업 투자 라운드 참여는, 개별 투자금·지분율·공급계약이 공개 안 됐으면 '확인 불가'이지 확정 매출 호재가 아니다 "
                   "④ 유가 급등 뉴스 하나로 관련 테마주 전체를 강한 재료로 묶지 마라 — 실제 거래대금·이격 확인 전엔 신규 추격 근거 약함 "
                   "⑤ 구글·MS·아마존 등 해외 대기업의 데이터센터·AI·클라우드 투자 발표는, 그 국내 종목의 직접 납품·공급계약이 "
                   "공시·IR로 확인 안 됐으면 자동으로 그 종목 수혜(A/A-)로 연결 금지 — 확인 안 되면 B 이하 간접 테마일 뿐 "
                   "⑥ 서로 다른 두 종목을 하나의 재료로 묶지 마라 — B종목을 추천하려면 B종목 자체의 당일 직접 뉴스·공시가 있어야 한다 "
                   "(예: '경쟁사/동종업계 A종목에 호재가 있으니 B종목도 좋다'는 식으로 무관한 종목에 재료를 갖다 붙이는 것 금지) "
                   "⑦ [뉴스] 각 줄 앞 [출처 시각]을 확인해 — 오늘/전날 뉴스가 아니라 며칠 전(3거래일↑) 뉴스면 "
                   "'오늘 새로 나온 신규 트리거'로 쓰지 말고 기존 재료의 지속성 참고 정도로만 등급을 낮춰서 반영해 "
                   "⑧ [오늘 거래대금 상위]에 '⚠️단기과열' 태그가 붙은 종목(전일 +15%↑ 급등)은, 직접재료(A/A-)가 "
                   "명확히 확인되지 않으면 📌주목 테마에서 반드시 제외해라 — 거래대금·모멘텀만으로는 재진입 근거 부족하다 "
                   "(실사용에서 확인된 실패 사례: 전일+21%·이격+22%·재료불명 종목을 추천했다가 다음날 장중 -16.6%까지 밀림).★★\n"
                   "★★중요8: [계열사 실적 괴리 후보]는 오늘 거래대금 상위 종목 중 실적(영업이익·흑자전환 등) 호재 "
                   "뉴스가 있던 종목과 이름이 같은 계열(상호 접두어 공유)로 추정되는 다른 상장사 목록이야(KRX 상장사 "
                   "명부 실제 매칭 — 추측 아님). 모회사 실적 발표 때 자회사 실적도 함께 언급되거나, 그 여파로 자회사가 "
                   "다음날 갭상승하는 경우가 있어(실사례: 화신 실적 호조 다음날 화신정공 갭상승을 놓침). 단, 이름이 "
                   "비슷하다는 이유만으로 추천하지 마라 — 그 계열사 자체의 당일 거래대금·추가 공시/뉴스가 뒷받침될 "
                   "때만 📌주목 테마에 반영하고, 뒷받침이 없으면 참고 수준으로만 한 줄 언급해라.★★\n"
                   f"[실측 시장데이터]\n{_mdetail}\n\n"
                   f"[계열사 실적 괴리 후보]\n{_affl_txt or '(해당 없음)'}\n\n"
                   f"[뉴스 화제성 랭킹]\n{_buzz or '(집계 없음)'}\n\n"
                   f"[네이버 많이 본 뉴스]\n{_ranking_txt}\n\n"
                   f"[오늘 거래대금 상위]\n{_vrank_txt or '(조회 실패)'}\n\n"
                   f"[거래대금 주도주 뉴스]\n{_vlead_news or '(조회 실패)'}\n\n"
                   f"[뉴스]\n{_batch}\n\n"
                   "[출력: 텔레그램용·간결·이모지]\n"
                   "🌍 해외 변수: (미국장·반도체·지정학·환율 중 내일 국장에 영향줄 것 1~2줄, 실측 기준)\n"
                   "🧠 시장심리: (내일 개미 심리 방향 — 공포/탐욕/관망 중 + 자금 몰릴 섹터 vs 회피할 섹터, 1~2줄)\n"
                   "💰 거래대금 주도주 모멘텀: (오늘 자금 몰린 상위 종목 2~3개 — 각: 종목 · 오른 이유 · 지속성(단발/며칠+) · 내일 추격가능?)\n"
                   "🌙 내일 시황 브리핑\n"
                   "📌 주목 테마 TOP 3 — 최대 3개(집중·고확신). 각: 테마 · 대장주(반드시 종목명 옆에 6자리 종목코드 괄호로! 예: 두산에너빌리티(034020)) · "
                   "재료등급(A/A-/B/C/D, 위 중요7 기준) · 직접성 한줄(예: 'DART 공급계약 확정' vs 'ETF편입·간접') · "
                   "지속성(단발/며칠) · 개미심리(몰릴/빠질) · 선반영주의 · "
                   "★반대근거(이 종목이 안 갈/빠질 이유 1개 — 선반영·수급이탈·재료약함·차익실현 등 반드시 명시)★\n"
                   "   ※C·D등급 재료만 있는 종목은 실제 거래대금·이격이 뒷받침 안 되면 3개에서 빼라(진짜 확신 3개만). "
                   "★고확신 종목이 2개면 2개만, 1개면 1개만, 0개면 '고확신 신규 없음(관망)'이라고 써라 — "
                   "개수를 채우려고 약한 재료를 억지로 끼워넣지 마라. 추천 0개도 정상적인 결과다.★\n"
                   "⚠️ 피할 것 (재료소멸·이미급등·악재·심리악화)\n"
                   "한 줄 총평.")
        print("[저녁뉴스] 🤖 Gemini 판정 중... (5~20초 소요)")
        report = _gemini_generate(gemini_key, _prompt)
        print(f"[저녁뉴스] Gemini 판정 {'완료' if report else '실패→헤드라인'}")
    if report:
        _verify = ""
        try:
            _verify = _verify_news_picks(_vtok, kis_key, kis_secret, report)   # 위에서 만든 토큰 재사용
            if _verify:
                print("[저녁뉴스] 차트검증 첨부 완료")
        except Exception as _ve:
            print("차트검증 오류:", _ve)
        # [V25.14] 브리핑 픽 기록 — ★'📌 주목 테마 TOP5(대장주)' 구간만★ 성적표에 적립.
        #   (버그: 이전엔 리포트 전체를 긁어 ⚠️피할것·거래대금 주도주 서술의 종목까지 '브리핑 픽'으로
        #    저장 → 추천 안 한/경고한 종목이 '적중'으로 찍히고 --analyze 승률 오염. 추천 구간만 기록.)
        try:
            import re as _re2
            _c1 = report.find("📌")                       # 주목 테마 시작
            _c2 = report.find("⚠️")                       # 피할 것 시작(그 앞까지가 추천)
            if _c2 < 0:
                _c2 = report.find("피할")
            _pick_region = report[(_c1 if _c1 >= 0 else 0):(_c2 if _c2 > 0 else len(report))]
            _seen_bc = set()
            _lineup_pairs = []
            for _bn, _bc in _re2.findall(r"([가-힣A-Za-z0-9·&.\-]{2,20}?)\s*\((\d{6})\)", _pick_region):
                if _bc in _seen_bc:
                    continue
                _seen_bc.add(_bc)
                _bp, _, _ = _price_and_turnover(_vtok, kis_key, kis_secret, _bc) if _vtok else (None, None, None)
                if _bp:
                    _scorecard_append(now_kst, "브리핑", _bc, _bn.strip(), _bp)
                    _lineup_pairs.append((_bc, _bn.strip()))
            # [사용자 요청 — 라인업 선정 기준 전면 교체] 미국장·뉴스·거래대금 기반 저녁 브리핑이
            # "내일 감시 라인업"을 직접 결정하도록 함(기존 고정 15종목 자금유입 상위 방식은 이 선정이
            # 실패할 때만 쓰는 폴백으로 강등). auto_day를 '내일' 날짜로 찍어 폴백이 이미 됐다고 보고
            # 스킵하게 함 — 폴백은 gemini_key 미설정·뉴스 수집 실패 등으로 여기서 못 정했을 때만 작동.
            if _lineup_pairs and save_auto_lineup(
                    _lineup_pairs,
                    desc=f"저녁뉴스 브리핑 기반 자동 편입({now_kst.strftime('%m/%d')} 저녁 선정 — "
                         "미국장·뉴스·거래대금 근거, 최종수단 폴백=자금유입 상위)."):
                state["auto_day"] = (now_kst + datetime.timedelta(days=1)).strftime("%Y%m%d")
                print(f"[저녁뉴스] 내일 감시 라인업 갱신: {', '.join(n for _, n in _lineup_pairs)}")
        except Exception as _be:
            print("브리핑 성적표 기록 오류:", _be)
        # [V24.8] 팩트체크 레이어 — Gemini+구글검색(grounding)으로 1차 브리핑 교차검증·보정
        _fc = ""
        try:
            if gemini_key:
                print("[저녁뉴스] 🔎 Gemini 검색 팩트체크 중... (10~40초)")
                _fc = _gemini_factcheck(gemini_key, report, _mdetail)
                print(f"[저녁뉴스] 팩트체크 {'완료' if _fc else '실패/생략'}")
        except Exception as _fce:
            print("팩트체크 오류:", _fce)
        # [V25.44] 팩트체크 강등/제외 종목 저장 → 종배가 회피(흥구석유式: 아침엔 제외인데 오후 종배 원톱 모순 방지)
        try:
            _avoid = _factcheck_avoid_codes(report, _fc)
            if _avoid:
                state["factcheck_avoid"] = {"ts": int(now_kst.timestamp()), "codes": _avoid}
                print(f"[저녁뉴스] 팩트체크 강등 저장(종배 회피): {_avoid}")
        except Exception as _ae:
            print("팩트체크 강등 저장 오류:", _ae)
        _fc_block = f"\n\n━━ 🔎 검색 교차검증 ━━\n{_fc}" if _fc else ""
        _rank_block = f"\n\n📌 네이버 많이 본 뉴스(개미 관심)\n{_ranking_txt}" if _ranking else ""
        _msg = (f"{SIG_WATCH}\n{report}\n{_verify}{_fc_block}{_rank_block}\n\n"
                "※ AI 참고용 — 개장 후 거래대금·수급 확인 필수(뉴스는 보조·후행 가능)")
    else:
        _heads = "\n".join("• " + a.split(" :: ")[0] for a in arts[:8])
        # [피드백 반영] 키는 있는데 호출만 실패한 경우와 "키 자체가 없음"을 구분 — 콘솔의
        # [Gemini 진단] 로그(모델별 실패 사유)를 봐야 하는 상황을 메시지에서부터 명확히 안내.
        _reason = "Gemini 키 없음" if not gemini_key else "Gemini 호출 실패(콘솔 [Gemini 진단] 로그 확인)"
        _rank_block = f"\n\n📌 네이버 많이 본 뉴스(개미 관심)\n{_ranking_txt}" if _ranking else ""
        _msg = (f"{SIG_WATCH}\n🌙 내일 참고 뉴스(헤드라인)\n{_heads}{_rank_block}\n"
                f"※ AI 판정 미가동({_reason}) — 헤드라인만")
    # [7.152] 저성과 신호 발송 축소 — "브리핑" 발송만 끔(위 _scorecard_append/save_auto_lineup은
    #   이미 이 지점보다 앞에서, 발송 성공 여부와 무관하게 끝나 있으므로 종배픽 테마가점
    #   파이프라인(_recent_brief_codes)엔 영향 없음). state["evening_news_day"]는 발송 여부와
    #   무관하게 오늘자로 찍어야 함 — 안 찍으면 다음 폴링마다 Gemini 파이프라인이 중복 재실행되고
    #   scorecard에 같은 브리핑이 여러 번 쌓여 --analyze 통계가 오염됨.
    if "브리핑" in MUTED_SIGNALS or send_telegram(token_tg, chat_id, _msg):
        state["evening_news_day"] = today
        print(f"[저녁뉴스] 브리핑 발송{'(뮤트)' if '브리핑' in MUTED_SIGNALS else ''} — "
              f"수집 {len(arts)}건 · AI {'ON' if report else 'OFF'}")


_DART_POS = ("공급계약체결", "단일판매", "수주", "기술이전", "특허권취득", "품목허가", "임상시험결과",
             "자기주식취득결정", "무상증자결정", "시설투자", "타법인주식및출자증권취득")
# [V26.3] 실전 갭상승 역분석(9/18)에서 가온전선(+6.0%)이 "장마감 후 대규모 미국 설비투자 공시로
# 전날 감지 가능했다"고 나왔는데, 당시 _DART_POS에 시설투자 계열 키워드가 아예 없어서
# _neg/_pos/_perf/_is_agm 전부 False → 아래 `continue`로 조용히 통째로 스킵되고 있었음
# (다른 재료 유형은 다 있는데 이것만 빠져있던 사각지대). 금액 기반 등급 세분화는 하지 않음
# — _dart_material_grade의 계약금액 파싱(_contract_detail)이 공급계약 서식 전용이라, 시설투자
# 서식에 그대로 재사용하면 파싱 실패 위험 → 일단 뉴스등급 기반 기본 판정(🟢보통재료)으로 유입만 시킴.
# [V18.8] 악재는 '진짜 중대'만 — 안내/조정 류 오탐 제거(전환가액조정 등 잡음 컷)
_DART_NEG = ("유상증자결정", "감자결정", "상장폐지", "매매거래정지", "감사의견거절", "감사의견한정",
             "횡령", "배임", "회생절차", "관리종목지정", "불성실공시법인지정", "영업정지")
# [V18.6/8] 형식·노이즈 공시 제외 — 증권발행실적·안내·정기보고서·가액조정 등(재료 아님)
_DART_SKIP = ("증권발행실적", "발행실적보고", "증권신고서", "투자설명서", "일괄신고", "자산유동화",
              "소액공모", "합병등종료", "조회공시", "자율공시)", "주식등의대량보유", "특정증권",
              "의결권대리행사", "가액조정", "안내공시", "부속명세", "결산", "감사보고서",
              "사업보고서", "분기보고서", "반기보고서", "주주총회", "주식명의개서", "권리행사")
# 실적 공시(내용 판단 불가 → V18.8부터 발송 OFF, 노이즈 폭주 방지)
_DART_PERF = ("영업(잠정)실적", "잠정실적", "매출액또는손익구조")
# [V25.60] 임시주총(비정기)만 — 정기주총(매년 결산·이사선임 등 형식적)은 _DART_SKIP의 "주주총회"로
# 계속 걸러짐. 실전 갭상승 역분석(9/16)에서 빛과전자 +8.0%가 "임시주총 안건(사명변경 등)으로
# 전날 감지 가능했다"고 나왔는데, 기존엔 "주주총회"가 통째로 스킵 키워드라 이런 안건까지 다 놓치고 있었음.
_DART_AGM_KW = ("임시주주총회소집",)
_AGM_INTEREST_KW = ("사명변경", "상호변경", "사업목적", "액면분할", "무상증자", "유상증자",
                    "인적분할", "물적분할", "최대주주변경", "경영권", "자기주식")


def _sector_name(token, key, secret, code):
    """종목 업종명 — inquire-price bstp_kor_isnm. 종배 분산(다른 섹터) 판정용. 실패 시 ''."""
    try:
        r = requests.get(f"{KIS_BASE}/uapi/domestic-stock/v1/quotations/inquire-price",
                         headers={"authorization": f"Bearer {token}", "appkey": key,
                                  "appsecret": secret, "tr_id": "FHKST01010100"},
                         params={"fid_cond_mrkt_div_code": "J", "fid_input_iscd": code}, timeout=6)
        o = r.json().get("output", {})
        if isinstance(o, dict):
            return (o.get("bstp_kor_isnm") or "").strip()
    except Exception:
        pass
    return ""


def _market_cap(token, key, secret, code):
    """시가총액(억원) — inquire-price hts_avls. 실패 시 None. 수주 임팩트 = 계약금액/시총 판정용."""
    try:
        r = requests.get(f"{KIS_BASE}/uapi/domestic-stock/v1/quotations/inquire-price",
                         headers={"authorization": f"Bearer {token}", "appkey": key,
                                  "appsecret": secret, "tr_id": "FHKST01010100"},
                         params={"fid_cond_mrkt_div_code": "J", "fid_input_iscd": code}, timeout=6)
        o = r.json().get("output", {})
        if isinstance(o, dict):
            return _to_int(o.get("hts_avls"))     # 억원 단위
    except Exception:
        pass
    return None


def _contract_detail(dart_key, rcept_no):
    """[Phase2] DART 공급계약 상세문서에서 '최근매출액 대비(%)'·계약기간(년) 추출(best-effort).
    반환 {'sales_ratio': float|None, 'years': float|None, 'amount': float|None(억원)}. 파싱 실패 시 None."""
    out = {"sales_ratio": None, "years": None, "amount": None}
    try:
        import io as _io, zipfile as _zip, re as _re
        r = requests.get("https://opendart.fss.or.kr/api/document.xml",
                         params={"crtfc_key": dart_key, "rcept_no": rcept_no}, timeout=8)
        if r.status_code != 200 or not r.content:
            return out
        try:
            _zf = _zip.ZipFile(_io.BytesIO(r.content))
            _raw = b"".join(_zf.read(n) for n in _zf.namelist())
        except Exception:
            _raw = r.content
        try:
            txt = _raw.decode("utf-8", "ignore")
        except Exception:
            txt = _raw.decode("cp949", "ignore")
        txt = _re.sub(r"<[^>]+>", " ", txt)       # 태그 제거
        txt = _re.sub(r"\s+", " ", txt)
        # 최근 매출액 대비(%) — 라벨 뒤 첫 숫자
        m = _re.search(r"매출액\s*대비[^0-9\-]{0,15}([0-9]+(?:\.[0-9]+)?)", txt)
        if m:
            out["sales_ratio"] = float(m.group(1))
        # [V25.16] 계약금액(절대액) — 대형주라도 절대 규모 크면 강신호 유지용(삼성전기 1조722억 놓침 대응)
        ma = _re.search(r"계약금액[^0-9]{0,20}([0-9][0-9,]{7,})", txt)   # 8자리↑(천만원↑) 숫자
        if ma:
            try:
                out["amount"] = int(ma.group(1).replace(",", "")) / 1e8    # 원 → 억원
            except Exception:
                pass
        # 계약기간: 시작~종료일(YYYY.MM.DD 또는 YYYY-MM-DD 2개)로 연수 추정
        ds = _re.findall(r"(20[0-9]{2})[.\-/ ]\s*([01]?[0-9])[.\-/ ]\s*([0-3]?[0-9])", txt)
        if len(ds) >= 2:
            try:
                y0, m0, d0 = map(int, ds[0]); y1, m1, d1 = map(int, ds[-1])
                _days = (datetime.date(y1, m1, d1) - datetime.date(y0, m0, d0)).days
                if _days > 0:
                    out["years"] = round(_days / 365.0, 1)
            except Exception:
                pass
    except Exception:
        pass
    return out


def _agm_agenda_check(dart_key, rcept_no):
    """[V25.60] 임시주총 소집공고 상세문서에서 '재료성 있는 안건'(사명변경·신규사업목적 추가·
    액면분할·무상증자 등)이 포함돼 있는지 확인 — 그냥 감사위원 선임 같은 형식적 안건뿐이면 노이즈라
    None 반환(스팸 방지). 발견 시 매칭된 안건 키워드들을 콤마로 이어붙여 반환."""
    try:
        import io as _io, zipfile as _zip, re as _re
        r = requests.get("https://opendart.fss.or.kr/api/document.xml",
                         params={"crtfc_key": dart_key, "rcept_no": rcept_no}, timeout=8)
        if r.status_code != 200 or not r.content:
            return None
        try:
            _zf = _zip.ZipFile(_io.BytesIO(r.content))
            _raw = b"".join(_zf.read(n) for n in _zf.namelist())
        except Exception:
            _raw = r.content
        try:
            txt = _raw.decode("utf-8", "ignore")
        except Exception:
            txt = _raw.decode("cp949", "ignore")
        txt = _re.sub(r"<[^>]+>", " ", txt)
        _hits = [kw for kw in _AGM_INTEREST_KW if kw in txt]
        return ", ".join(_hits) if _hits else None
    except Exception:
        return None


def _dart_material_grade(dart_key, rcp, nm, stock, tok, key, secret):
    """[V25.57] 공시 재료등급 — 가격조건(과열·리스크오프·하락중 등)과 무관하게 '재료 자체가 좋은지'를
    항상 같은 기준으로 라벨링(🔥강한재료/🟢보통재료/🌱약한재료). 사용자 피드백 — "모든 공시가 다 관망이라
    어떤 게 좋은 공시인지 안 보인다" 반영: 아래로 갈 관망 분기 전부에 이 라벨을 붙여서, 강매수가 안 뜨는
    이유(타이밍 문제)와 재료 자체 품질(약함)을 구분해서 한눈에 보이게 함.
    공급계약/단일판매/수주=매출대비%로 정량 판정(기존 임팩트 로직 그대로 재사용), 그 외(기술이전·특허권취득·
    품목허가·임상시험결과 등 금액 파싱 불가한 유형)=뉴스등급(_news_grade)으로 보조판정.
    반환 (label, impact_txt)."""
    if any(k in nm for k in ("공급계약", "단일판매", "수주")):
        _cd = _contract_detail(dart_key, rcp)
        _ratio, _yrs, _amt = _cd.get("sales_ratio"), _cd.get("years"), _cd.get("amount")
        if _ratio is not None:
            _eff = _ratio / max(_yrs or 1.0, 1.0)             # 연환산 매출대비%
            _txt = f" · 매출대비 {_ratio:.0f}%" + (f"·{_yrs:.0f}년→연 {_eff:.1f}%" if _yrs else "")
            return ("🔥강한재료" if _eff >= 5.0 else "🌱약한재료"), _txt
        if _amt is not None and _amt >= 3000:                 # 계약금액 3천억+ = 절대규모 큼(대형주라도 강신호)
            _txt = f" · 계약 {_amt/10000:.2f}조(대형)" if _amt >= 10000 else f" · 계약 {_amt:,.0f}억(대형)"
            return "🔥강한재료", _txt
        _mc = _market_cap(tok, key, secret, stock) if tok else None
        if _mc and _mc >= 50_000:                             # 시총 5조+ 대형주 = 수주 임팩트 작음
            return "🌱약한재료", f" · 시총 {_mc/10000:.0f}조(대형주·임팩트작음)"
        return "🟢보통재료", (f" · 시총 {_mc/10000:.1f}조" if _mc else "")
    _ng, _ = _news_grade(stock)
    if _ng == "S":
        return "🔥강한재료", " · 뉴스등급S"
    if _ng == "A":
        return "🟢보통재료", " · 뉴스등급A"
    return "🟢보통재료", ""


def check_dart_disclosures(now_kst, state, token_tg, chat_id, dart_key, kis_key=None, kis_secret=None, sev=1):
    """DART 당일 신규 공시 폴링 → 호재 공시는 우리 엔진(거래대금·이격)으로 교차검증해 '진입후보 선정'.
    악재=경고 / 실적=내용확인 / 호재=거래대금·비과열이면 🎯진입후보, 아니면 관망·선점. 예외 전파 없음.
    [V20.5] 승률 개선: 계약 해지/철회=악재 재분류 · 거래대금 0/미미=선점만 · 리스크오프(sev2)=강매수 억제 ·
            하락과대(-3%↓)·낙폭과대(이격-15%↓)=강매수 금지(관망).
    [V25.57] 모든 관망 분기에 재료등급(_dart_material_grade) 라벨 부착 — 재료 품질과 타이밍 보류 사유를 분리해서 표시."""
    if not dart_key:
        return
    m = now_kst.hour * 60 + now_kst.minute
    # [V25.16] 창 확대 07:00~20:00 — 대형 공급계약·수주는 장 마감 후(16~18시) 공시 많음(삼성전기 놓침 대응).
    #   마감후 공시는 종가 매수 불가지만 NXT(16~20시)/익일 대응 가능 → 알림 가치 큼.
    if not ((7 * 60) <= m <= (20 * 60)):
        return
    today = now_kst.strftime("%Y%m%d")
    sent = state.get("dart_sent", {})
    if sent.get("_day") != today:
        sent = {"_day": today}
    try:
        r = requests.get("https://opendart.fss.or.kr/api/list.json",
                         params={"crtfc_key": dart_key, "bgn_de": today, "end_de": today,
                                 "page_no": "1", "page_count": "100",
                                 "sort": "date", "sort_mth": "desc"}, timeout=8)
        j = r.json()
    except Exception:
        return
    _status = j.get("status")
    if _status not in ("000", "013"):           # 013=데이터없음 / 그 외=키·한도 오류
        if not state.get("dart_err_warned"):
            send_telegram(token_tg, chat_id, f"⚠️ DART 공시 조회 실패 (status={_status}, {j.get('message','')}) — 키 확인")
            state["dart_err_warned"] = True
        return
    state["dart_err_warned"] = False
    _tok = kis_token(kis_key, kis_secret) if (kis_key and kis_secret) else None
    _vrank_codes = None                            # [V21.0] 당일 거래대금 랭킹 top40(주도주 교차검증용·지연조회)
    for _it in (j.get("list") or []):
        _rcp = _it.get("rcept_no")
        _stock = (_it.get("stock_code") or "").strip()
        if not _rcp or not _stock or sent.get(_rcp):
            continue                            # 신규·상장사(종목코드 有)만
        _nm = _it.get("report_nm", "") or ""
        _corp = _it.get("corp_name", "")
        _neg = any(k in _nm for k in _DART_NEG)
        _pos = any(k in _nm for k in _DART_POS)
        _perf = any(k in _nm for k in _DART_PERF)  # [V18.6] 진짜 잠정실적만(증권발행실적 오탐 제거)
        # [V25.60] 임시주총(비정기)만 별도 처리 — "주주총회"가 _DART_SKIP에 있어 그동안 정기든 임시든
        #   전부 무시됐는데, 실제 갭상승 역분석에서 임시주총 안건(사명변경 등)이 전날 감지 가능한
        #   선행지표였던 사례 확인(9/16 빛과전자 +8.0%). 정기주총(결산·이사선임 등)은 계속 노이즈로 스킵.
        _is_agm = any(k in _nm for k in _DART_AGM_KW)
        # [V25.16] SKIP은 '호재·악재·임시주총 키워드 없을 때만' 적용 — "단일판매ㆍ공급계약체결(자율공시)"가
        #   '자율공시)'에 걸려 스킵되던 버그(삼성전기 1조722억 놓침). 진짜 재료면 자율공시여도 처리.
        if any(k in _nm for k in _DART_SKIP) and not (_pos or _neg or _is_agm):
            sent[_rcp] = True
            continue
        # [V20.5 버그수정] 호재 키워드라도 '해지·철회·취소·무산·불발·중단' 붙으면 계약 무산 = 악재로 재분류
        #   예: "단일판매공급계약해지" → '단일판매'로 호재 오탐 → 실제론 악재
        if _pos and any(k in _nm for k in ("해지", "철회", "취소", "무산", "불발", "중단")):
            _pos = False
            _neg = True
        # [V20.5] '매매거래정지해제'=거래재개(악재 아님) → 악재 오탐 제거
        if _neg and ("매매거래정지" in _nm) and ("해제" in _nm):
            _neg = False
        if not (_neg or _pos or _perf or _is_agm):
            continue
        sent[_rcp] = True
        # [7.149] 사용자 요청 — 시총 1000억원 이하 소형주 공시는 전부 스킵(노이즈 회피).
        #   아래 자사주반전 분기에서도 이 값을 재사용(시총 중복조회 방지).
        _mc = None
        if _tok:
            try:
                _mc = _market_cap(_tok, kis_key, kis_secret, _stock)
            except Exception:
                _mc = None
            if _mc is not None and _mc <= 1000:
                continue
        _url = f"https://dart.fss.or.kr/dsaf001/main.do?rcpNo={_rcp}"
        # ── 악재/실적은 정보 알림 ──
        if _neg:
            send_telegram(token_tg, chat_id,
                          f"{SIG_CAUTION}\n📢 [DART 악재공시] {_corp}({_stock})\n{_nm}\n"
                          f"⚠️ 유증/감자/소송 등 악재성 — 보유 시 점검·신규 진입 주의\n{_url}")
            continue
        if _perf and not (_pos or _neg):
            continue                            # [V18.8] 실적 공시 발송 OFF — 내용판단 불가·노이즈 폭주 방지
        if _is_agm and not (_pos or _neg):
            _agenda = _agm_agenda_check(dart_key, _rcp)
            if _agenda:                         # 사명변경·신규사업목적 등 재료성 안건만(형식적 안건은 조용히 무시)
                send_telegram(token_tg, chat_id,
                              f"{SIG_WATCH}\n📋 [임시주총 안건 감지] {_corp}({_stock})\n"
                              f"안건: {_agenda}\n"
                              f"※ 안건 통과 시 테마 재부각 가능 — 개회일 전후 거래대금·뉴스 확인\n{_url}")
                print(f"[임시주총감지] {_corp}({_stock}) — {_agenda}")
            continue
        # ── 호재 공시 → 우리 엔진으로 교차검증 후 '종목 선정' ──
        _mat_label, _mat_impact = _dart_material_grade(dart_key, _rcp, _nm, _stock, _tok, kis_key, kis_secret)
        _lvl = {"🔥강한재료": "S", "🟢보통재료": "A", "🌱약한재료": "T"}.get(_mat_label, "A")
        _px = _chg = _turn = None
        if _tok:
            try:
                _px, _chg, _turn = _price_and_turnover(_tok, kis_key, kis_secret, _stock)
            except Exception:
                pass
        if not _px:                             # 장외/거래 전 → 선점 후보(재료만)
            send_telegram(token_tg, chat_id,
                          f"{SIG_WATCH}\n👀 [{_mat_label}·판정C·공시 관찰·선점] {_corp}({_stock})\n"
                          f"공시: {_nm}{_mat_impact}\n"
                          f"🔥 장외/거래 전 — 개장 후 거래대금 붙는지 확인 · 아직 매수 아님\n{_url}")
            continue
        _disp = None
        try:
            _disp = _ma20_disparity(_tok, kis_key, kis_secret, _stock, _px)
        except Exception:
            pass
        _dtxt = f" · 이격 {_disp:+.0f}%" if _disp is not None else ""
        _st = f"지금 {_px:,}({(_chg or 0):+.1f}%) 상승중" if (_chg or 0) > 0 else f"지금 {_px:,}({(_chg or 0):+.1f}%)"
        # [V25.54] 자사주 반전 신호(복기 학습 8/25·9/1·9/3) — 급락(-2%↓) 중 자기주식취득 공시 =
        #   기타법인 수급으로 V자 반전 동력. 일반 호재보다 우선 처리(급락+자사주 조합).
        _is_buyback = ("자기주식" in _nm and "취득" in _nm
                       and not any(k in _nm for k in ("해지", "처분", "매도", "반대매매", "종료")))
        if _is_buyback and ((_chg or 0) <= -2.0):     # 취득(매입)만 — 신탁해지·처분은 오히려 매입중단(제외)
            _big = " · 대형주(반전 탄력↑)" if (_mc and _mc >= 10000) else ""
            _bstop = int(_px * 0.97)
            send_telegram(token_tg, chat_id,
                          f"{SIG_WATCH}\n🔄 [{_mat_label}·판정B·자사주 반전 주목] {_corp}({_stock}) — 급락 중 자기주식취득 공시\n"
                          f"{_st}{_dtxt}{_big}\n"
                          f"📚 복기: 급락 대형주 자사주 매입은 기타법인 수급으로 V자 반전 동력(8/25·9/3 사례)\n"
                          f"※ 저가 분할 관찰 · 손절 {_bstop:,}(−3%) · 지수/미선물 추가급락 지속시 보류 · 확인 후 진입\n{_url}")
            _log_signal(state, now_kst, "자사주반전", _corp, _stock, _px)
            continue
        # [V20.5 버그2] 거래대금 0/미미(50억↓) = 거래 안 붙음 → 강매수 금지, '관찰'로만(장전 0억 강매수 오발 차단)
        if (not _turn) or _turn < 5_000_000_000:
            send_telegram(token_tg, chat_id,
                          f"{SIG_WATCH}\n👀 [{_mat_label}·판정C·공시 관찰·선점] {_corp}({_stock})\n"
                          f"공시: {_nm}{_mat_impact}\n"
                          f"{_st}{_dtxt} · 거래대금 {((_turn or 0)/1e8):,.0f}억(미형성/미미)\n"
                          f"🔥 거래 붙는지 확인 후 — 아직 매수 아님\n{_url}")
            continue
        _overheat = ((_chg or 0) >= 10.0) or (_disp is not None and _disp >= DISP_BLOCK)
        if _overheat:                            # 이미 급등 → 추격 금지
            _v = _verdict_tag(_lvl, price_bad=True)
            send_telegram(token_tg, chat_id,
                          f"{SIG_WATCH}\n📢 [{_mat_label}·판정{_v}·공시 과열] {_corp}({_stock})\n"
                          f"공시: {_nm}{_mat_impact}\n{_st}{_dtxt} — 이미 급등, 추격 금지·눌림 대기\n{_url}")
            continue
        # [V20.5 버그3] 리스크오프(sev2) = 강매수 억제(모순 방지) — 관망 정보만
        if sev == 2:
            _v = _verdict_tag(_lvl, price_bad=True)
            send_telegram(token_tg, chat_id,
                          f"{SIG_WATCH}\n📢 [{_mat_label}·판정{_v}·리스크오프 관망] {_corp}({_stock})\n"
                          f"공시: {_nm}{_mat_impact}\n{_st}{_dtxt} — 매크로 리스크오프라 강매수 보류(재료만 참고)\n{_url}")
            continue
        # [V20.5 버그4] 하락과대(-3%↓)·낙폭과대(이격 -15%↓) = 떨어지는 칼 → 강매수 금지, 관망
        if ((_chg or 0) <= -3.0) or (_disp is not None and _disp <= -15.0):
            _v = _verdict_tag(_lvl, price_bad=True)
            send_telegram(token_tg, chat_id,
                          f"{SIG_WATCH}\n📢 [{_mat_label}·판정{_v}·하락중 관망] {_corp}({_stock})\n"
                          f"공시: {_nm}{_mat_impact}\n{_st}{_dtxt} — 호재나 하락/낙폭과대 중, 추격 금지·반등 확인 후\n{_url}")
            continue
        # [V25.57] 재료등급이 '약함'(연매출임팩트<5% 또는 대형주라 임팩트작음)인 계약공시는 강신호 아님 — 관망
        if _mat_label == "🌱약한재료" and any(k in _nm for k in ("공급계약", "단일판매", "수주")):
            _v = _verdict_tag(_lvl, price_bad=False)
            send_telegram(token_tg, chat_id,
                          f"{SIG_WATCH}\n📢 [{_mat_label}·판정{_v}·임팩트 약함 관망] {_corp}({_stock})\n"
                          f"공시: {_nm}{_mat_impact} — 강신호 아님(참고만)\n{_st}{_dtxt}\n{_url}")
            continue
        # [V23.5] 거래대금 랭킹은 '태그'로만 — 공시는 선행 재료라 아직 거래대금 안 붙은 게 정상.
        #   랭킹 강등(V21.0)은 공시 선행성과 모순 → 매수(강)은 유지하고 주도/비주도만 표시.
        if _vrank_codes is None:
            _vrank_codes = {s["code"] for s in _volume_rank(_tok, kis_key, kis_secret, top=100)}
        _lead_tag = "🔥주도주(거래대금 랭킹 內)" if _stock in _vrank_codes else "🌱비주도(선행 재료·거래 확인 필요)"
        # 🎯 진입후보 선정 — 호재 + 거래대금 50억↑ + 비과열 + 비하락 + 매크로 양호 + 임팩트 유효
        _stop = int(_px * 0.98); _t1 = int(_px * 1.03)
        _pull = _pullback_levels(_tok, kis_key, kis_secret, _stock, _px, _chg) if (_disp is not None and _disp >= DISP_WARN) else ""
        _v = _verdict_tag(_lvl, price_bad=False)
        send_telegram(token_tg, chat_id,
                      f"{SIG_BUY_STRONG}\n🎯 [{_mat_label}·판정{_v}·공시 발굴 진입후보]{_elite_tag(_tok, kis_key, kis_secret, _stock)} {_corp}({_stock})\n"
                      f"공시: {_nm} (호재·선행 재료)\n"
                      f"{_st}{_dtxt} · 거래대금 {_turn/1e8:,.0f}억{_mat_impact} · {_lead_tag} · 비과열 ✅\n"
                      f"진입 {_px:,} · 손절 {_stop:,}(−2%) · 1차익절 {_t1:,}(+3%){_pull}\n"
                      f"⚠️ 소액·칼손절 · 공시=선행이라 빠름 · {_url}")
        _log_signal(state, now_kst, "공시발굴", _corp, _stock, _px)
    state["dart_sent"] = sent


def test_buyback_scan(now_kst, token_tg, chat_id, dart_key, kis_key=None, kis_secret=None):
    """[V25.54] 자사주 반전 신호 테스트 — 오늘 실제 DART '자기주식취득' 공시를 스캔해
    각 종목 현재 등락·조건충족(-2%↓) 여부를 보여줌. 파이프라인(DART감지→급락판정) 확인용. --test-buyback."""
    if not dart_key:
        send_telegram(token_tg, chat_id, "⚠️ DART 키 없음 — 자사주 테스트 불가"); return
    today = now_kst.strftime("%Y%m%d")
    try:
        r = requests.get("https://opendart.fss.or.kr/api/list.json",
                         params={"crtfc_key": dart_key, "bgn_de": today, "end_de": today,
                                 "page_no": "1", "page_count": "100", "sort": "date", "sort_mth": "desc"}, timeout=8)
        j = r.json()
    except Exception as _e:
        send_telegram(token_tg, chat_id, f"⚠️ DART 조회 실패: {type(_e).__name__}"); return
    if j.get("status") not in ("000", "013"):
        send_telegram(token_tg, chat_id, f"⚠️ DART status={j.get('status')} {j.get('message','')}"); return
    _tok = kis_token(kis_key, kis_secret) if (kis_key and kis_secret) else None
    _hits = [x for x in (j.get("list") or []) if "자기주식" in (x.get("report_nm") or "") and (x.get("stock_code") or "").strip()]

    def _is_bb(nm):                                   # 진짜 매입(취득)만 — 해지·처분·매도는 매입중단(제외)
        return ("자기주식" in nm and "취득" in nm
                and not any(k in nm for k in ("해지", "처분", "매도", "반대매매", "종료")))
    if not _hits:
        send_telegram(token_tg, chat_id,
                      f"🔄 [자사주 반전 테스트] 오늘({today}) 자기주식 공시 0건 — 실제 공시 나오는 날 발동.\n"
                      "※ 신호 조건: 자기주식취득 공시 + 종목 급락(-2%↓). 둘 다여야 뜸(평소엔 안 뜨는 게 정상).")
        print("[자사주테스트] 자기주식 공시 0건"); return
    _lines = [f"🔄 [자사주 반전 테스트] 오늘 자기주식 공시 {len(_hits)}건 — 조건(-2%↓) 충족 여부:"]
    for x in _hits[:12]:
        _cd = x["stock_code"].strip(); _cp = x.get("corp_name", ""); _rn = x.get("report_nm", "")
        _chg = None
        if _tok:
            try:
                _, _chg, _ = _price_and_turnover(_tok, kis_key, kis_secret, _cd)
            except Exception:
                pass
        if not _is_bb(_rn):
            _mark = "🚫제외(해지·처분=매입중단, 반전 아님)"
        elif _chg is None:
            _mark = "❔시세없음"
        elif _chg <= -2.0:
            _mark = "✅발동(급락+자사주 매입)"
        else:
            _mark = "⚪조건미달(급락 아님)"
        _lines.append(f"• {_cp}({_cd}) {(f'{_chg:+.1f}%' if _chg is not None else '—')} · {_rn[:24]} → {_mark}")
    _lines.append("\n※ ✅=실제 발동 / ⚪=자사주 매입공시 정상감지지만 급락 아님 / 🚫=해지·처분(매입중단이라 반전 아님).")
    send_telegram(token_tg, chat_id, "\n".join(_lines))
    print(f"[자사주테스트] 자기주식 공시 {len(_hits)}건 발송")


# [V18.3] 종목 뉴스 재료 등급 — watcher 시가저격/진입에 뉴스 확인 연계(악재 스킵·재료 태그).
_NEWS_S_KW = ("수주", "계약 체결", "공급 계약", "납품", "수출 계약", "어닝 서프라이즈",
              "예상 상회", "컨센 상회", "목표주가 상향", "목표가 상향", "투자의견 상향", "기술수출", "FDA 승인")
_NEWS_A_KW = ("실적", "영업이익", "순이익", "흑자전환", "역대 최대", "호실적", "신약", "임상")
# [V25.61] 근본원인 분석(9/16 갭상승 역분석) — 그날 갭상승 6종 중 다수(금호전기·한국첨단소재·가온전선 등)가
#   '테마 재부각·정책 수혜' 류였는데, S/A는 '직접 계약/실적'만 인식해 시가배팅(09:00~09:10 라이브 스캔)의
#   재료 게이트에서 전부 걸러지고 있었음(거래대금 상위엔 잡혔어도 재료 미확인으로 진입후보 탈락).
#   S/A(확정 재료)와 분리된 별도 등급 'T'(테마·정책)로 신설 — 기존 S/A 로직·다른 소비처는 전혀 안 건드림.
_NEWS_T_KW = ("테마", "수혜주", "클러스터", "정책 수혜", "정부 지원", "국책과제", "사업목적", "신규사업",
              "사명변경", "상호변경", "업종변경", "밸류업", "예산 반영")
_NEWS_NEG_KW = ("무산", "해지", "철회", "횡령", "배임", "상장폐지", "감자", "유상증자", "적자전환",
                "소송", "불성실공시", "분식", "거래정지", "관리종목", "리콜")

# [지시서 P0-8] 종목 개별 재료가 아니라 전체 시황(지수·환율·금리 등)을 다루는 기사를 가려내기 위한
# 키워드 — 해당 종목 고유 이슈가 아니라 "오늘 코스피 왜 빠졌나" 류 기사를 상승이유 표에서
# 회색으로 구분 표시하기 위함(네이버 뉴스 API가 기사 분류 메타데이터를 안정적으로 안 줘서,
# 기존 _NEWS_S/A/T_KW와 같은 제목 키워드 매칭 방식을 그대로 재사용).
_NEWS_MARKET_WIDE_KW = ("코스피", "코스닥", "다우", "나스닥", "S&P", "뉴욕증시", "국내증시", "아시아증시",
                        "글로벌증시", "환율", "국채금리", "기준금리", "연준", "FOMC", "유가")


_NEWS_GRADE_CACHE = {}   # [V25.23] {code_YYYYMMDD: (grade, is_bad)} — 일당 캐시로 판정 안정화


def _classify_catalyst_titles(titles):
    """[7.116] _news_grade의 핵심 키워드 판정부만 분리 — 제목 리스트 → (grade, is_bad).
    grade: 'S'/'A'/'T'/'none'. _news_grade(종목코드별 일당 캐시·강등방지 포함)와, 실시간
    속보감시(check_breaking_news, 캐시 없이 기사 하나하나 즉시 판정) 양쪽이 같은 로직을
    공유하기 위해 떼어냄 — 분리 자체는 동작을 전혀 바꾸지 않음(로직 100% 그대로 이동).
    [7.118] 실전 사용 중 발견된 오분류 버그 수정 — "시프트업, 3분기 영업이익 급감에 장초반
    8%대↓", "네오위즈, 신작 공백에 3분기 영업이익 63.7%↓" 같은 '실적 악화' 기사가 _NEWS_A_KW의
    "영업이익"/"실적" 키워드만 보고 그대로 "🟢 실적·호재"로 잘못 표시되던 문제(check_breaking_news
    가 등급을 사용자에게 직접 보여주면서 드러남 — _news_grade는 원래 내부 게이트용이라 눈에 덜
    띄었을 뿐, 같은 버그가 이미 있었음). "영업이익/순이익/매출/실적" 뒤 20자 안에 "급감/감소/
    하락/쇼크/부진/적자" 또는 "숫자%↓" 패턴이 붙으면(실적 '증가'가 아니라 '악화'로 보고하는
    기사) 악재로 분류 — _NEWS_NEG_KW와 별개로 '실적 수치가 나쁜 방향'인 경우만 추가로 잡음
    (무관한 "거래량 급감" 같은 기사까지 악재로 오판하지 않도록 실적 단어와의 동시 등장을 요구)."""
    import re as _re
    _perf_neg_re = _re.compile(
        r"(영업이익|순이익|매출)[^.\n]{0,20}(급감|감소|하락|쇼크|부진|적자|\d+(?:\.\d+)?\s*%\s*[↓↘])")
    _res = ("none", False)
    for t in titles:
        if any(n in t for n in _NEWS_NEG_KW) or _perf_neg_re.search(t):
            _res = ("none", True); break                      # 제목 하나라도 악재 → 악재 판정
    else:
        blob = " ".join(titles)
        if any(k in blob for k in _NEWS_S_KW):
            _res = ("S", False)
        elif any(k in blob for k in _NEWS_A_KW):
            _res = ("A", False)
        elif any(k in blob for k in _NEWS_T_KW):
            _res = ("T", False)
    return _res


def _news_grade(code):
    """종목 뉴스 재료 등급 — 네이버 모바일 뉴스 제목 키워드. 반환 (grade, is_bad).
    grade: 'S'/'A'/'T'/'none'(S/A=직접 계약·실적 확정 재료, T=테마·정책 재부각 — 확정 재료보단 약하지만
    실전에서 갭상승 다수를 차지). is_bad: 악재. [V25.23] 일당 캐시 — 조회 실패/빈응답이면 그날 성공한
    등급을 재사용(같은 날 판정이 A→none 뒤집히던 버그 방지). 성공 결과만 캐시."""
    _key = code + (datetime.datetime.utcnow() + datetime.timedelta(hours=9)).strftime("%Y%m%d")
    titles = []
    try:
        r = requests.get(f"https://m.stock.naver.com/api/news/stock/{code}?pageSize=15&page=1",
                         headers={"User-Agent": "Mozilla/5.0", "Referer": "https://m.stock.naver.com/"},
                         timeout=7)
        _j = r.json()

        def _walk(o):
            if isinstance(o, dict):
                for k, v in o.items():
                    if k in ("title", "titleText", "aiTitle") and isinstance(v, str):
                        titles.append(v)
                    else:
                        _walk(v)
            elif isinstance(o, list):
                for it in o:
                    _walk(it)
        _walk(_j)
    except Exception:
        return _NEWS_GRADE_CACHE.get(_key, ("none", False))   # 조회 실패 → 그날 캐시 재사용(판정 안정)
    if not titles:
        return _NEWS_GRADE_CACHE.get(_key, ("none", False))   # 빈응답(일시적) → 캐시 우선
    _res = _classify_catalyst_titles(titles)
    # [V25.47] 등급 안정화 — 뉴스 피드가 하루 종일 갱신돼 등급이 S/A→none으로 튀던 문제(삼성전자 none→A→S 널뛰기).
    #   그날 이미 잡힌 등급은 '강등' 안 함(재료는 사라지지 않음). 업그레이드(none→A→S)만 허용. 악재는 sticky(하루 유지).
    _prev = _NEWS_GRADE_CACHE.get(_key)
    if (_prev and _prev[1]) or _res[1]:                       # 이전 or 이번이 악재 → 악재 유지
        _res = ("none", True)
    elif _prev:
        _rank = {"S": 3, "A": 2, "T": 1, "none": 0}
        if _rank.get(_prev[0], 0) > _rank.get(_res[0], 0):    # 캐시가 더 강하면 강등 방지
            _res = _prev
    _NEWS_GRADE_CACHE[_key] = _res                            # 최강 등급 유지(강등 차단·업그레이드 허용)
    return _res


def _naver_latest_news(top=30):
    """[7.116] 사용자 요청("네이버에 새로운 뉴스가 뜨면 확인 하는 방식이면 좋겠네")대로 네이버
    금융 '최신뉴스' 목록 스크랩 — _naver_ranking_news(인기 랭킹, mode=RANK)와 같은 페이지
    템플릿을 그대로 재사용하되 mode만 다르게 줌(LSS2D=최신순으로 추정 — 네이버가 공식 문서를
    안 주는 비공식 페이지라 모드 값 자체를 100% 확신 못 함).
    ⚠️ 확인 못한 부분: 이 mode/파라미터 조합은 샌드박스가 finance.naver.com 접속 자체를 막고
    있어(KRX 마스터파일 때와 동일한 네트워크 제약) 라이브 검증 불가 — 사용자 실제 환경에서
    0건이 계속 나오면 모드 값 재확인 필요. 그래도 check_breaking_news는 이 함수가 0건이어도
    _rss_news(기존에 이미 검증된 경로)를 같이 쓰므로 기능 자체가 멈추지는 않음.
    반환 [{"title","link"}], 실패·파싱 0건이면 []."""
    import re as _re
    import html as _html_mod
    _hdr = {"User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                           "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"),
            "Referer": "https://finance.naver.com/news/", "Accept-Language": "ko-KR,ko;q=0.9"}
    try:
        _r = requests.get("https://finance.naver.com/news/news_list.naver"
                          "?mode=LSS2D&section_id=101&section_id2=258",
                          headers=_hdr, timeout=8)
        _r.encoding = "euc-kr"
        _html = _r.text
    except Exception as _e:
        print(f"[속보감시 진단] 네이버 최신뉴스 요청 실패: {type(_e).__name__}: {_e}")
        return []
    _cands = _re.findall(r'<a[^>]+href="([^"]*news_read\.naver\?[^"]*)"[^>]*>(.*?)</a>', _html, _re.S)
    if not _cands:
        _cands = _re.findall(r'<a[^>]+href="([^"]*/news/read\.naver\?[^"]*)"[^>]*>(.*?)</a>', _html, _re.S)
    out, seen = [], set()
    for _href, _t in _cands:
        _t = _re.sub(r"<[^>]+>", "", _t)
        _t = _html_mod.unescape(_t)
        _t = _re.sub(r"\s+", " ", _t).strip()
        if len(_t) < 6 or _t in seen:
            continue
        seen.add(_t)
        _link = _href if _href.startswith("http") else "https://finance.naver.com" + _href
        out.append({"title": _t, "link": _link})
        if len(out) >= top:
            break
    if not out:
        print(f"[속보감시 진단] 네이버 최신뉴스 파싱 0건 — 페이지 구조/모드 확인 필요(응답 {len(_html)}자)")
    return out


def _find_stock_in_title(title, sorted_names, master):
    """[7.116] 기사 제목 안에 KRX 마스터(7.113에서 구축) 등록 종목명이 실제로 등장하는지
    역방향 매칭(_krx_name_to_code는 '이름→코드 정확매칭'인데, 여기선 '긴 텍스트 안에서
    이름을 찾기'라 반대 방향). 짧은 종목명이 더 긴 다른 단어 안에 우연히 끼어 있는 오탐
    (예: "현대성장" 안의 "대성")을 줄이려고: ①긴 이름부터 먼저 매칭(sorted_names는 호출부가
    길이 내림차순으로 미리 정렬해 넘김 — 기사마다 매번 다시 정렬하는 비용 방지) ②이미 매칭된
    구간과 겹치면 스킵 ③매칭 구간 바로 앞뒤가 한글 음절로 이어지면(=더 큰 단어의 일부일
    가능성) 제외. 그래도 완벽하진 않음 — 호출부가 재료 키워드 동시 등장까지 같이 요구해
    오탐 가능성을 한 번 더 줄임. 반환 [(name, code), ...]."""
    import re as _re
    _spans = []
    _hits = []
    for name in sorted_names:
        _start = 0
        while True:
            _i = title.find(name, _start)
            if _i == -1:
                break
            _end = _i + len(name)
            _start = _end
            if any(s <= _i < e or s < _end <= e for s, e in _spans):
                continue
            _before = title[_i - 1] if _i > 0 else ""
            _after = title[_end] if _end < len(title) else ""
            if _re.match(r"[가-힣]", _before) or _re.match(r"[가-힣]", _after):
                continue
            _spans.append((_i, _end))
            _hits.append((name, master[name]))
    return _hits


_BREAKING_NEWS_COOLDOWN_SEC = 3600   # [7.116] 종목당 쿨다운(1시간) — 같은 기사 재알림(제목 기준
                                      # 당일 캐시)과는 별개로, 같은 종목에 짧은 시간 안에 여러 매체가
                                      # 비슷한 기사를 쏟아낼 때 알림이 연달아 터지는 것만 억제. 하루
                                      # 1회만 허용하는 _claim_daily_signal과 달리 — 아침 재료와 오후
                                      # 재료는 서로 '다른 뉴스'라 둘 다 알려야 하므로 날짜 단위가
                                      # 아니라 시간 단위 쿨다운을 새로 둠.


def check_breaking_news(now_kst, state, token_tg, chat_id):
    """[7.116] 실시간 재료 뉴스 속보 — 사용자 요청("뉴스가 있는 재료가 있는 종목을 선별해서
    실시간으로 메세지 오게 하고싶어. 공시만으로 부족한거 같아... 네이버 뉴스를 1분마다 확인
    하게 하던지") 반영. check_dart_disclosures(공시)·check_evening_news(저녁 1회 다이제스트)
    사이의 빈틈이었던 "장중에 뜨는 개별 종목 재료 뉴스 실시간 알림"을 메인 루프 틱(장중
    ~60초)마다 감시. 네이버 금융 최신뉴스(_naver_latest_news, 1차·사용자 요청대로) + 기존
    _rss_news(연합/한경/이데일리 증권, 2차·안전망 — 네이버 쪽이 깨져도 기능은 안 죽게) 두
    소스를 합쳐서 스캔.
    전체 상장종목을 하나하나 조회하는 대신(KIS 호출 예산 문제 — 다른 모든 스캐너가 거래대금
    상위 40종목으로 좁히는 것과 같은 이유), 기사 '제목'에 KRX 마스터 종목명이 등장하는지
    로컬 문자열 매칭만으로 먼저 거르고(API 호출 전혀 없음 — 순수 문자열 연산), 매칭된
    종목만 기존 S/A/T/악재 키워드(_classify_catalyst_titles — _news_grade와 동일 로직 재사용,
    새 키워드 테이블 안 만듦)로 재료 여부를 재판정. 'none'(재료 키워드도 악재 키워드도 없음)
    은 조용히 버림 — 다른 신호들과 같은 "재료 미확인=노이즈" 철학.
    같은 기사 중복 알림 방지는 제목 텍스트 기준 당일 캐시, 같은 종목 알림 폭주 방지는 종목당
    1시간 쿨다운(_BREAKING_NEWS_COOLDOWN_SEC — 하루 1회만 막는 _claim_daily_signal과는 다른
    목적이라 그걸 그대로 못 씀. 위 상수 주석 참고)."""
    m = now_kst.hour * 60 + now_kst.minute
    if not ((7 * 60) <= m <= (20 * 60)):     # DART 감시와 동일 창 — 마감후 재료도 NXT/익일 대응 가치 있음
        return
    today = now_kst.strftime("%Y%m%d")
    seen = state.get("news_catalyst_seen", {})
    if seen.get("_day") != today:
        seen = {"_day": today, "titles": []}
    _seen_set = set(seen.get("titles") or [])
    last_alert = state.get("news_catalyst_last", {})
    if last_alert.get("_day") != today:
        last_alert = {"_day": today}

    arts = []
    try:
        arts += _naver_latest_news(30)
    except Exception as _e:
        print(f"[속보감시] 네이버 최신뉴스 조회 실패: {type(_e).__name__}")
    try:
        arts += _rss_news(40, 1)          # 최근 1시간만(피드별 최대 40건) — 1분 안팎 틱에 맞춘 좁은 창
    except Exception as _e:
        print(f"[속보감시] RSS 조회 실패: {type(_e).__name__}")
    if not arts:
        return

    master = _krx_master_cached()
    if not master:
        return                             # 마스터 없으면 종목명 역매칭 불가 — 추측 안 하고 조용히 skip
    _sorted_names = sorted(master.keys(), key=len, reverse=True)

    _alerted = 0
    for a in arts:
        _t = (a.get("title") or "").strip()
        if not _t or _t in _seen_set:
            continue
        _seen_set.add(_t)
        _hits = _find_stock_in_title(_t, _sorted_names, master)
        if not _hits:
            continue
        _grade, _bad = _classify_catalyst_titles([_t])
        if _grade == "none" and not _bad:
            continue
        _tag = "🔴 악재" if _bad else {"S": "🔥 확정재료", "A": "🟢 실적·호재",
                                       "T": "🟡 테마·정책"}.get(_grade, "")
        _sig = SIG_CAUTION if _bad else SIG_WATCH
        _link = a.get("link")
        for _name, _code in _hits:
            _last_ts = last_alert.get(_code)
            if _last_ts and (now_kst.timestamp() - _last_ts) < _BREAKING_NEWS_COOLDOWN_SEC:
                continue
            _msg = f"{_sig}\n📰 [속보] {_name}({_code}) {_tag}\n{_t}"
            if _link:
                _msg += f"\n{_link}"
            _theme, _comp = _sector_companions(_code)
            if _theme and _comp:
                _msg += f"\n🧩 같은 테마({_theme}): {', '.join(n for _c, n in _comp)}"
            send_telegram(token_tg, chat_id, _msg)
            last_alert[_code] = now_kst.timestamp()
            _alerted += 1
    seen["titles"] = list(_seen_set)[-500:]   # 무한 증식 방지(최근 500건만 유지)
    state["news_catalyst_seen"] = seen
    state["news_catalyst_last"] = last_alert
    if _alerted:
        print(f"[속보감시] {_alerted}건 발송 (수집 {len(arts)}건)")


_KOSPI200_REBAL_KW = ("코스피200", "코스피 200")
_KOSPI200_REBAL_ACTION_KW = ("정기변경", "편입", "편출", "구성종목 변경")


def check_kospi200_rebalance_watch(now_kst, state, token_tg, chat_id):
    """[7.142] 사용자가 전달한 텔레그램 갭상승 역분석 리포트에서 Gemini가 제안한 개선안
    "코스피200 정기변경 편입 예정 공시" 감지 기능 — 사용자 승인("응, 만들어줘") 후 구현.

    조사 결과(절대 추측 금지 원칙 반영): KRX가 편입/편출 '예정' 종목을 공식적으로
    하루 전에 미리 공개하는 공식 데이터는 존재하지 않음(증권사 리서치의 사전 추정만 있고,
    KIS API에도 관련 TR 없음) — 확인됨, 재조사 불필요. 대신 실제로 buildable한 것은
    "공식 발표 당일(매년 6월/12월 중 하루, 주가지수운영위원회 심의 다음날) 뉴스를 감지해
    바로 알림"으로, 실제 지수 반영일까지 통상 3~4주의 선행매수 포착 기간을 알려줄 수 있음
    (뉴스 보도 사례 기준 — 심의 다음날 발표, 발표 후 약 3~4주 뒤 반영).

    종목명을 기사 제목에서 직접 파싱해 추출하지 않음("코스피200에 N종목 신규 편입" 식으로
    기사 제목에 전체 리스트가 다 나오지 않는 경우가 흔해 일부만 뽑으면 오히려 더 위험한
    정보 누락 — 추측 금지 원칙) — 발표 사실 자체만 감지해 기사 원문 링크와 함께 알리고,
    실제 편입/편출 종목 확인은 사용자가 링크를 눌러 직접 보도록 함.

    감시 소스는 check_breaking_news(7.116)와 동일한 2개 경로 재사용(_naver_latest_news
    1차 + _rss_news 2차 안전망) — _naver_news(네이버 공식 검색 API)는 이 계정에서 이미
    401 스코프 막힘으로 영구 확인됐으므로(3419행 주석) 쓰지 않음.

    발표는 반기(상/하반기)당 1회뿐이라 중복 알림 방지는 '반기' 단위(예: "2026H2")로 처리 —
    같은 반기 안에서 같은 발표를 다루는 후속 기사가 더 나와도 추가 알림 안 보냄."""
    mon = now_kst.month
    if mon not in (5, 6, 11, 12):
        return    # 발표 역사적 패턴(5월·11월 심의 → 6월·12월 반영) 밖은 스캔할 이유 없음
    if mon in (6, 12) and now_kst.day > 15:
        return    # 반영월 전반(상순)까지만 — 발표가 늦어지는 경우 대비 여유, 그 이후는 이미 다음 주기
    m = now_kst.hour * 60 + now_kst.minute
    if not ((7 * 60) <= m <= (20 * 60)):
        return

    half = "H1" if mon <= 6 else "H2"
    year_half = f"{now_kst.year}{half}"
    if state.get("kospi200_rebal_alerted") == year_half:
        return    # 이번 반기분은 이미 감지·알림 완료

    seen = state.get("kospi200_rebal_seen", {})
    if seen.get("_half") != year_half:
        seen = {"_half": year_half, "titles": []}
    _seen_set = set(seen.get("titles") or [])

    arts = []
    try:
        arts += _naver_latest_news(30)
    except Exception as _e:
        print(f"[코스피200정기변경감시] 네이버 최신뉴스 조회 실패: {type(_e).__name__}")
    try:
        arts += _rss_news(40, 20)   # 하루 1회성 체크라 속보감시(1시간 창)보다 넓게(20시간)
    except Exception as _e:
        print(f"[코스피200정기변경감시] RSS 조회 실패: {type(_e).__name__}")
    if not arts:
        return

    for a in arts:
        _t = (a.get("title") or "").strip()
        if not _t or _t in _seen_set:
            continue
        _seen_set.add(_t)
        if not (any(k in _t for k in _KOSPI200_REBAL_KW)
                and any(k in _t for k in _KOSPI200_REBAL_ACTION_KW)):
            continue
        _link = a.get("link") or ""
        _msg = (f"{SIG_INFO}\n📊 코스피200 정기변경 공식발표 감지\n{_t}"
                + (f"\n{_link}" if _link else "")
                + "\n→ 실제 지수 반영일까지 통상 3~4주 선행 매수세 유입 패턴(과거 사례 기준)."
                  " 편입/편출 확정 종목은 기사 원문에서 직접 확인(여기서 종목 추정·자동매수 안 함).")
        send_telegram(token_tg, chat_id, _msg)
        state["kospi200_rebal_alerted"] = year_half
        print(f"[코스피200정기변경감시] 발표 감지 → 알림 발송: {_t}")
        break   # 반기당 1회만 알리면 충분 — 같은 발표를 다룬 중복기사로 스팸 방지

    seen["titles"] = list(_seen_set)[-200:]
    state["kospi200_rebal_seen"] = seen


# [7.143] 사용자 요청 — "GUI 버튼들을 텔레그램에서도 눌러서 할 수 있나?" tools_gui.py의
# _specs 버튼 목록과 1:1 대응(라벨만 한글 명령어로 단순화 — "/"는 텔레그램 명령어 관례).
# "📓 시장복기 보기"는 CLI 플래그가 없는 순수 로컬 GUI 파일뷰어라 대응 제외.
_TG_CMD_MAP = {
    "종배픽": ["--force-pick"],
    "저녁뉴스": ["--test-news"],
    "성적표": ["--report"],
    "신호분석": ["--analyze"],
    "변동성": ["--volatility"],
    "장세판독": ["--regime"],
    "보유종목": ["--holdings"],
    "과거복기": ["--backfill-review", "10"],
    "주간복기": ["--weekly-review"],
    "유튜브정리": ["--youtube-digest"],
}
_TG_CMD_HELP = ("🤖 사용 가능한 명령어\n" + "\n".join(f"/{k}" for k in _TG_CMD_MAP) + "\n/도움말")


def check_telegram_commands(token_tg, chat_id, state):
    """[7.143] 텔레그램 채팅방에서 "/명령어"를 보내면 tools_gui.py GUI 버튼과 동일한 동작을
    원격 실행 — 사용자 승인("두 채팅방 모두 허용", 보유종목 등 개인 금융정보가 그룹의 지인에게도
    보일 수 있음을 설명하고 확인받음)에 따라 TELEGRAM_CHAT_ID에 등록된 채팅방이면 어디서 와도
    허용.

    실행 자체는 각 기능 함수를 이 프로세스 안에서 직접 호출하는 대신, tools_gui.py의 _run()과
    똑같이 "이 스크립트를 해당 --플래그로 재실행하는 별도 프로세스"를 fire-and-forget(Popen,
    대기 안 함)으로 띄움 — 이유 둘: ①GUI 버튼과 완전히 동일한 코드 경로라 동작이 100% 일치
    보장(로직 중복·분기로 인한 미묘한 차이 위험 없음) ②일부 명령(과거복기 10일 등)은 오래
    걸릴 수 있는데, 메인 루프 안에서 직접 실행하면 그동안 다른 실시간 매매신호 감지가 전부
    멈춰버림 — Popen은 호출 즉시 반환되므로 메인 루프는 안 막힘. (중복실행 방지용
    macro_watcher.lock은 상시감시 루프 진입 시에만 체크되고 이런 1회성 --플래그 실행에는
    적용 안 됨 — 지금도 감시가 켜진 채로 GUI 버튼을 눌러 쓰는 기존 사용 방식과 동일.)

    오프셋(`state["tg_cmd_offset"]`)이 처음 생성되는 시점엔 과거에 쌓여있던 메시지들을
    명령으로 오인해 실행하지 않도록, 현재 쌓인 업데이트까지는 전부 건너뛰고 번호만 맞춰둠
    (그 이후 새로 오는 메시지부터 명령으로 인식 — 지어내서 과거 메시지에 반응하지 않음)."""
    try:
        _off = state.get("tg_cmd_offset")
        _r = requests.get(f"https://api.telegram.org/bot{token_tg}/getUpdates",
                          params=({"offset": _off, "timeout": 0} if _off is not None else {"timeout": 0}),
                          timeout=8)
        if _r.status_code != 200:
            print(f"[텔레그램명령] getUpdates HTTP {_r.status_code}")
            return
        _updates = (_r.json() or {}).get("result", []) or []
    except Exception as _e:
        print(f"[텔레그램명령] getUpdates 실패: {type(_e).__name__}")
        return

    _max_id = (_off - 1) if _off is not None else -1
    for _u in _updates:
        _uid = _u.get("update_id")
        if isinstance(_uid, int) and _uid > _max_id:
            _max_id = _uid
    if _off is None:
        state["tg_cmd_offset"] = _max_id + 1    # 최초 1회 — 과거 쌓인 메시지는 실행 없이 건너뜀만
        return

    _allowed = set(c.strip() for c in str(chat_id).split(",") if c.strip())
    for _u in _updates:
        _msg = _u.get("message") or {}
        _text = (_msg.get("text") or "").strip()
        _cid = str((_msg.get("chat") or {}).get("id") or "")
        if not _text.startswith("/") or _cid not in _allowed:
            continue
        _cmd = _text[1:].split("@")[0].split()[0] if len(_text) > 1 else ""
        if _cmd in ("도움말", "help", "명령어"):
            send_telegram(token_tg, _cid, _TG_CMD_HELP)
            continue
        _args = _TG_CMD_MAP.get(_cmd)
        if not _args:
            continue
        print(f"[텔레그램명령] '/{_cmd}' 수신(chat {_cid}) → {' '.join(_args)} 실행")
        try:
            subprocess.Popen([sys.executable, os.path.abspath(__file__), *_args],
                             cwd=BASE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except Exception as _e:
            print(f"[텔레그램명령] '/{_cmd}' 실행 실패: {type(_e).__name__}: {_e}")
    state["tg_cmd_offset"] = _max_id + 1


_NEWS_DATE_KEYS = ("datetime", "pubDate", "ptDateTime", "regDt", "writeDate", "date", "dt")
_NEWS_SOURCE_KEYS = ("officeName", "office", "press", "source", "provider")


# ════════════════════════════════════════════════════════════════════════════
# [V26.54] 7.110 — "등락률 상위 10종목 — 등락 관련 뉴스 · 섹터" 전면 개선(사용자 지시서, 15섹션).
# _news_headlines(제목/날짜원문/출처/시황이진분류만 반환, URL 없음, 최신 3건 고정)를 대체 —
# 이 화면 전용이었던 단일 호출부(quant_dashboard.py)만 교체 대상이고, 기존 순위산출·종배추천
# 로직(check_nxt_premium_pick 등)·다른 뉴스 기능(_news_grade·_gemini_stock_news_verdict·
# _naver_ranking_news·_rss_news·evening_news)은 전부 미변경.
#
# 조사 결과 반영한 설계 제약(추측 금지 원칙 — 확인 안 된 건 확인 안 됐다고 표시):
#   · 이 비공식 API(m.stock.naver.com)는 제목만 주고 본문을 안 줌 → classification_basis는
#     항상 "title"(지시서 4번 "본문 확인 불가하면 제목 기준 분류 표시").
#   · 공식 네이버 뉴스 검색 API(_naver_news, originallink/link 필드 보장)는 이 코드베이스에서
#     이미 "스코프 막힘(401 영구)"로 판명돼 check_evening_news가 쓰지 않음(macro_watcher.py 2179행
#     주석) — 되살려 쓰지 않음. 이 비공식 API가 URL 필드를 실제로 주는지는 라이브 미검증이라,
#     흔히 쓰이는 후보 키들을 시도해보고 못 찾으면 "링크 미확인"으로 degrade(지시서 3번 — URL을
#     생성·추정하지 말 것. officeId+articleId로 URL을 조립하는 것도 "생성"에 해당하므로 안 함).
#   · 제목 유사도 기반 사건 그룹핑은 "서로 다른 뉴스를 합치지 말 것"(지시서 8번)과 상충할 위험이
#     커서 구현 안 함 — URL/officeId+articleId/완전 동일 제목일 때만 같은 사건으로 묶음(보수적).

_NEWS_URL_KEYS = ("originallink", "originalLink", "link", "url", "landingUrl", "articleUrl",
                  "officeUrl", "mobileUrl", "pcLink", "contentUrl")
_NEWS_DIGEST_KW = ("다이제스트", "모닝브리프", "공시모음", "오늘의 공시", "한눈에", "데일리 브리핑",
                   "이 시각 주요뉴스", "마켓인덱스", "오늘의 증시", "주요뉴스 브리핑", "종목뉴스 모음")
_NEWS_DIRECT_KW = ("공시", "계약", "수주", "낙찰", "인수", "합병", "특허", "승인", "허가", "임상",
                   "흑자전환", "적자전환", "역대 최대", "역대최대", "잠정실적", "영업이익", "당기순이익",
                   "전환사채", "유상증자", "무상증자", "자사주", "신규 수주", "공급계약", "양산",
                   "단독 공급", "투자 유치", "지분 인수")
_NEWS_SURGE_KW = ("급등", "급락", "강세", "약세", "특징주", "강보합", "약보합", "상한가", "하한가",
                  "신고가", "단기과열")
_NEWS_SECTOR_MARK_KW = ("관련주", "수혜주", "테마주", "관련 기업", "관심종목", "밸류체인")
_NEWS_POSITIVE_KW = ("역대 최대", "역대최대", "흑자전환", "수주", "체결", "공급계약", "승인", "허가",
                     "출시", "달성", "증가", "확대", "급증", "신고가", "호재", "인수", "낙찰",
                     "투자 유치")
_NEWS_NEGATIVE_KW = ("적자", "감소", "하락", "소송", "제재", "리콜", "결함", "유출", "횡령",
                     "거래정지", "상장폐지", "관리종목", "급락", "부진", "경고", "악재", "불확실",
                     "과징금", "구속")
_NEWS_HEDGE_KW = ("검토", "추진", "유력", "기대", "전망", "가능성", "타진", "예정")
_NEWS_MIXED_MARK_KW = ("전환사채", "유상증자", "무상증자", "CB ", "희석")
_RELEVANCE_RANK = {"직접": 0, "업종": 2, "등락보도": 3, "시황": 4, "낮은관련성": 5}
# [9번] 사용자가 지시서에서 직접 예시로 든 종목만 우선 포함(확신 가능한 것만, 종목코드 대신
# 종목명으로 매칭 — 코드를 잘못 기억해 엉뚱한 종목에 태그가 붙는 위험을 피함). 나머지 전부
# "사업 태그 미확인"으로 비워둠(모르는 걸 추정해서 채우지 않음 — 목록은 사용자가 종목을 더
# 지정해줄 때마다 늘림).
_BUSINESS_TAGS_BY_NAME = {
    "삼성SDI": ("배터리", "ESS"),
    "HMM": ("해운", "컨테이너 운임"),
    "에이피알": ("뷰티", "홈뷰티기기"),
    "대한제강": ("철강", "철근"),
    "가온전선": ("전선", "전력 인프라"),
}


def _market_session_tag(dt):
    """장전/장중/장후 태그 — KST 정규장 09:00~15:30 경계(이 코드베이스 다른 곳(예: _reg =
    (9*60) <= m <= (15*60+30), macro_watcher.py 여러 곳)와 동일 경계 재사용). dt는 KST
    naive datetime. 반환: "정규장 전"/"정규장 중"/"정규장 마감 후"."""
    m = dt.hour * 60 + dt.minute
    if m < 9 * 60:
        return "정규장 전"
    if m <= 15 * 60 + 30:
        return "정규장 중"
    return "정규장 마감 후"


def _parse_news_dt(raw):
    """[지시서 7번] 기사 원문 날짜 문자열(포맷 불확정 — 비공식 API) → KST naive datetime.
    실패 시 None(절대 추측 안 함 — 확인되지 않는 날짜는 호출부가 "게시 시각 미확인"으로 표시).
    사용자가 실제로 본 "202610141738"(구분자 없는 12자리 yyyyMMddHHMM) 포맷과 14자리(초 포함)
    버전을 최우선 시도하고, 이어서 흔한 구분자 포맷·ISO8601·RFC822(pubDate)를 순서대로 시도."""
    if not raw or not isinstance(raw, str):
        return None
    s = raw.strip()
    if not s:
        return None
    if s.isdigit() and len(s) in (14, 12, 8):
        _fmt = {14: "%Y%m%d%H%M%S", 12: "%Y%m%d%H%M", 8: "%Y%m%d"}[len(s)]
        try:
            return datetime.datetime.strptime(s, _fmt)
        except ValueError:
            pass
    _iso = s[:-1] + "+00:00" if s.endswith("Z") else s
    try:
        _d = datetime.datetime.fromisoformat(_iso)
        if _d.tzinfo is not None:
            _d = _d.astimezone(datetime.timezone(datetime.timedelta(hours=9))).replace(tzinfo=None)
        return _d
    except ValueError:
        pass
    for _fmt in ("%Y.%m.%d %H:%M:%S", "%Y.%m.%d %H:%M", "%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M"):
        try:
            return datetime.datetime.strptime(s, _fmt)
        except ValueError:
            continue
    try:
        from email.utils import parsedate_to_datetime as _pdt
        _d = _pdt(s)
        if _d is not None:
            if _d.tzinfo is not None:
                _d = _d.astimezone(datetime.timezone(datetime.timedelta(hours=9))).replace(tzinfo=None)
            return _d
    except Exception:
        pass
    return None


def _fmt_news_dt(dt):
    """사람이 읽는 표시 포맷 — "10/14 17:38"(지시서 7번, 원래 "202610141738" 원시 포맷 대체)."""
    return dt.strftime("%m/%d %H:%M")


_IMG_URL_KEY_HINT = ("img", "image", "thumb", "photo", "picture", "banner", "logo")
_IMG_URL_EXT = (".jpg", ".jpeg", ".png", ".gif", ".webp", ".bmp", ".svg")


def _is_probable_image_url(key, value):
    """[7.111] 넓게 찾은 URL 후보 중 썸네일·이미지로 보이는 것 제외용(키 이름에 img/image/
    thumb 등이 들어있거나, 경로가 이미지 확장자로 끝나면 이미지로 간주)."""
    if any(h in key.lower() for h in _IMG_URL_KEY_HINT):
        return True
    return value.split("?")[0].lower().endswith(_IMG_URL_EXT)


def _split_news_urls(urls):
    """[지시서 3번] 수집된 URL 후보들(API가 실제로 준 값 그대로 — 생성·추정 없음)을 네이버
    도메인 여부로 원문(original_url)/네이버(portal_url) 구분. http/https 스킴만 인정, 그 외
    (예: javascript:, 상대경로)는 버림. 후보가 전혀 없으면 (None, None) — 호출부가 "링크 미확인"
    으로 표시."""
    import urllib.parse as _up
    original = portal = None
    for u in urls:
        if not isinstance(u, str):
            continue
        try:
            _p = _up.urlparse(u)
        except Exception:
            continue
        if _p.scheme not in ("http", "https") or not _p.netloc:
            continue
        if "naver.com" in _p.netloc.lower():
            if portal is None:
                portal = u
        else:
            if original is None:
                original = u
    return original, portal


def _classify_news_relevance(title, name):
    """[지시서 4번] 제목 기준 관련성 분류 — 직접(A)/업종(B)/시황(C)/등락보도(D)/낮은관련성(E).
    본문 접근 불가(비공식 API가 제목만 줌)라 classification_basis는 호출부에서 항상 "title"로
    고정. 종목명이 제목에 있다는 사실만으로 "직접"을 주지 않음 — 공시·계약·실적 등 실제 '당사자'
    행위 키워드가 같이 있어야 함(지시서: "종목명 포함만으로 직접을 부여하지 말 것"). 반환:
    (relevance_type, evidence_text)."""
    if any(k in title for k in _NEWS_DIGEST_KW):
        return "낮은관련성", "다이제스트/모음성 기사 패턴 감지"
    _name_in = bool(name) and name in title
    _direct_hit = next((k for k in _NEWS_DIRECT_KW if k in title), None)
    _surge_hit = next((k for k in _NEWS_SURGE_KW if k in title), None)
    _has_sector_mark = any(k in title for k in _NEWS_SECTOR_MARK_KW)
    _has_buzz_theme = any(any(kw in title for kw in kws) for kws in _BUZZ_THEMES.values())
    if _direct_hit and _name_in:
        _ev = f"직접 재료 키워드('{_direct_hit}') + 종목명 제목 포함"
        if _surge_hit:
            _ev += " · 등락 서술 동반"
        return "직접", _ev
    if _surge_hit and not _direct_hit:
        return "등락보도", f"가격 움직임 서술('{_surge_hit}') — 원재료 미언급"
    # [7.111] 사용자 실측 제보 — 대한제강(철강)에 반도체 소부장 기사가 "업종"으로 잘못 떠서
    # 실제 관련 기사(알래스카 LNG)보다 위에 노출됨. 원인: _has_buzz_theme가 종목 고유성 검증
    # 없이(제목에 종목명도 없는데) 아무 테마 키워드나 매치되면 바로 "업종"으로 승격시켰음
    # (_BUZZ_THEMES는 원래 저녁뉴스 "오늘 전체 시장이 떠든 테마"용 딕셔너리라, 이 종목과 무관한
    # 산업 기사에도 흔히 매치됨 — 지시서 2번이 경고한 "검색 결과에 종목명이 잡혀도 실제 본문은
    # 다른 종목·전체 시장 기사일 수 있음"이 그대로 재현된 사례). 테마 키워드 단독 매치는 더 이상
    # "업종" 근거로 인정하지 않고, 종목명이 제목에 있을 때만(=이 테마가 실제로 이 종목 얘기와
    # 같이 등장) 인정 — 명시적 그룹핑 표현(관련주/테마주 등)이나 직접 키워드는 종목명 없이도 그대로 인정.
    if _has_sector_mark or _direct_hit or (_has_buzz_theme and _name_in):
        return "업종", "업종·테마 그룹 언급(종목 자신이 당사자로 직접 언급되진 않음)"
    if any(k in title for k in _NEWS_MARKET_WIDE_KW):
        return "시황", "전체 시장 시황 키워드(코스피/환율/금리 등)"
    return "낮은관련성", ("종목명 언급은 있으나 직접 재료 키워드 없음" if _name_in
                       else "종목명이 제목에 없고 명시적 그룹핑 표현도 없음 — 다른 종목·산업 기사일 가능성")


def _classify_news_direction(title, relevance_type):
    """[지시서 6번] 방향(Positive/Negative/Mixed/Neutral/Unknown) — 관련성과 별도 필드.
    계약체결 등 양성 키워드가 있어도 '검토/추진/유력/기대' 같은 헤지 표현이 같이 있으면 확정
    재료로 보지 않고 Unknown(미확정)으로 내림. 전환사채·유상증자는 투자재원 확보와 희석 위험이
    공존하므로 항상 Mixed로 고정(지시서 대주전자재료 CB 예시). 반환: (direction, certainty)
    — certainty는 "확정"/"미확정"/"불명"(사건이 확정됐는지, 헤지 표현이 섞였는지)."""
    _has_pos = any(k in title for k in _NEWS_POSITIVE_KW)
    _has_neg = any(k in title for k in _NEWS_NEGATIVE_KW)
    _has_hedge = any(k in title for k in _NEWS_HEDGE_KW)
    _has_mixed = any(k in title for k in _NEWS_MIXED_MARK_KW)
    if _has_mixed or (_has_pos and _has_neg):
        return "Mixed", ("미확정" if _has_hedge else "확정")
    if _has_pos and _has_hedge:
        return "Unknown", "미확정"
    if _has_pos:
        return "Positive", "확정"
    if _has_neg:
        return "Negative", ("미확정" if _has_hedge else "확정")
    if relevance_type in ("직접", "업종") and not _has_hedge:
        return "Neutral", "확정"
    return "Unknown", "불명"


def _dedup_news_events(articles):
    """[지시서 8번] 동일 기사/사건 정리 — URL 또는 officeId+articleId(네이버 기사 고유 식별자,
    받은 그대로 식별용으로만 쓰고 URL 조립에는 쓰지 않음) 또는 완전히 동일한 제목일 때만 같은
    사건으로 묶음. 제목 유사도(fuzzy) 매칭은 하지 않음 — 본문 없이는 "같은 사건의 다른 보도"와
    "완전히 다른 사건"을 안전하게 구분할 수 없어서(지시서: "제목 유사도만으로 서로 다른 뉴스를
    합치지 말 것"), 보수적으로 "정확히 같다고 확인되는 경우만" 묶음. 대표 기사(게시 시각이 가장
    이른 것, 전부 미확인이면 첫 번째)를 고르고 event_group_id·related_report_count를 부여."""
    groups = {}
    order = []
    for a in articles:
        if a.get("original_url"):
            key = f"url:{a['original_url']}"
        elif a.get("portal_url"):
            key = f"url:{a['portal_url']}"
        elif a.get("_office_id") and a.get("_article_id"):
            key = f"oid:{a['_office_id']}:{a['_article_id']}"
        else:
            key = f"title:{a['headline'].strip()}"
        if key not in groups:
            groups[key] = []
            order.append(key)
        groups[key].append(a)
    out = []
    for key in order:
        members = groups[key]
        _dated = [m for m in members if m.get("published_at")]
        rep = dict(min(_dated, key=lambda m: m["published_at"]) if _dated else members[0])
        rep["event_group_id"] = key
        rep["related_report_count"] = len(members)
        out.append(rep)
    return out


def _news_sort_key(a):
    """[지시서 5번] 기본 정렬 — 1)직접(확정) 2)직접(미확정/혼합 등 자금조달·리스크성) 3)업종·테마
    4)등락 결과 보도 5)시황 6)낮은 관련성. 같은 관련성 안에서는 원문 확인 가능(링크 있음) 우선,
    최신 게시 시각 우선(지시서: "신뢰할 수 있는 원문·공식 자료 우선 · 최신 게시 시각 우선"). 악재·
    혼합 재료를 이 정렬로 밀어내리지 않음 — 그건 별도 경고 영역에서 처리(지시서: "숨기지 말 것")."""
    _base = _RELEVANCE_RANK.get(a["relevance_type"], 5)
    if a["relevance_type"] == "직접":
        _base = 0 if a.get("certainty") == "확정" else 1
    _has_url = 0 if (a.get("original_url") or a.get("portal_url")) else 1
    _pub = a.get("published_at")
    _recency = -_pub.timestamp() if _pub else 0.0
    return (_base, _has_url, _recency)


def _today_theme_tags(articles):
    """[지시서 9번] 당일 연관 테마("뉴스상 연관 테마") — 이 종목의 수집 기사 중 관련성 분류를
    이미 통과한("직접"/"업종") 기사의 제목에서만 _BUZZ_THEMES(화제성 랭킹에 쓰는 테마 키워드
    그룹, _topic_buzz와 동일 딕셔너리 재사용)와 겹치는 테마를 추출. [7.111] 원래는 수집된
    모든 기사 제목을 그대로 스캔했는데, 이 종목과 무관한 기사(예: 반도체 산업 기사가 철강
    종목 쿼리에 섞여 들어온 경우)의 테마 키워드까지 "당일 연관 테마"로 잘못 노출되는 문제가
    실측으로 확인돼(대한제강 카드에 "반도체/AI" 표시) — 관련성 필터를 먼저 거치게 함. 확인된
    사업분류가 아니라 '관련 기사 제목에 등장한 테마어'일 뿐이므로 라벨은 항상 "뉴스상 연관
    테마"로 고정(공식 사업 태그와 혼동 안 되게)."""
    _relevant = [a for a in articles if a.get("relevance_type") in ("직접", "업종")]
    if not _relevant:
        return []
    _blob = " ".join(a["headline"] for a in _relevant)
    return [theme for theme, kws in _BUZZ_THEMES.items() if any(kw in _blob for kw in kws)]


def _business_tags(name):
    """[지시서 9번] 사업·테마 태그(공식 업종과 별도) — 확신 가능한 소수 종목만 수록된 수동 큐레이션
    표(_BUSINESS_TAGS_BY_NAME). 언론이 특정 테마로 묶었다고 주력사업을 자동 추정하지 않음 — 표에
    없으면 호출부가 "사업 태그 미확인"으로 표시."""
    return _BUSINESS_TAGS_BY_NAME.get(name)


def _news_relation_summary(articles, name):
    """[지시서 10번] "관련 재료 요약" — 수집한 기사 범위 안에서만 사실 기반 한 줄 생성(LLM이
    수치·계약 내용을 창작하지 않음 — 최상위 기사의 헤드라인을 그대로 보여주고, 관련성에 따라
    "직접 재료 여부 미확인" 같은 사실 기반 단서만 덧붙임). 직접 재료가 없으면 그렇다고 명시."""
    if not articles:
        return "확인된 관련 뉴스 없음"
    top = articles[0]
    if top["relevance_type"] == "직접":
        _note = "" if (top.get("original_url") or top.get("portal_url")) else " (원문 링크 미확인)"
        return top["headline"] + _note
    if top["relevance_type"] == "업종":
        return f"{top['headline']} — {name}의 직접 재료 여부는 미확인"
    return "확인된 직접 재료 없음"


def _stock_news_detail(code, name, n=10):
    """[7.110] "등락률 상위 10종목 — 등락 관련 뉴스 · 섹터" 전용 뉴스 수집·분류·정리 — 기존
    _news_headlines를 대체(단일 호출부였던 quant_dashboard.py만 썼음, 다른 기능 영향 없음).
    같은 비공식 API(m.stock.naver.com)를 쓰되: URL 후보 필드를 추가로 찾고(없으면 "링크 미확인"
    으로 degrade — 생성·추정 안 함), 날짜 원문을 파싱해 사람이 읽는 포맷 전용으로 제공하고,
    5단계 관련성·방향·사건 그룹을 부여하고, 지시서 5번 우선순위로 정렬해서 반환.
    반환: (articles, diag) — articles: 지시서 13번 스키마에 맞춘 dict 리스트(사건 단위로 정리된
    대표 기사들, 최대 n개). diag: {"ok": bool, "error": str|None} — "기사 0건"과 "수집 자체 실패"
    를 구분하기 위함(지시서 7·14번 — 실패와 '기사 없음'을 같은 문구로 보여주지 말 것)."""
    now_kst = datetime.datetime.utcnow() + datetime.timedelta(hours=9)
    raw = []
    try:
        r = requests.get(f"https://m.stock.naver.com/api/news/stock/{code}?pageSize={max(n, 20)}&page=1",
                         headers={"User-Agent": "Mozilla/5.0", "Referer": "https://m.stock.naver.com/"},
                         timeout=7)
        _j = r.json()

        def _walk(o):
            if isinstance(o, dict):
                _title = next((o[k] for k in ("title", "titleText", "aiTitle")
                               if isinstance(o.get(k), str) and o.get(k)), None)
                if _title:
                    _date_raw = next((o[dk] for dk in _NEWS_DATE_KEYS
                                      if isinstance(o.get(dk), str) and 0 < len(o[dk]) <= 20), None)
                    _src = next((o[sk] for sk in _NEWS_SOURCE_KEYS
                                if isinstance(o.get(sk), str) and 0 < len(o[sk]) <= 20), None)
                    _urls = [o[uk] for uk in _NEWS_URL_KEYS if isinstance(o.get(uk), str) and o[uk]]
                    # [7.111] 사용자 실측 — 고정 후보 키 목록으로는 URL을 하나도 못 찾는 게
                    # 확인됨(실제 라이브 응답에 어떤 필드가 오는지 이 샌드박스에서 끝까지 검증은
                    # 못 함). 키 이름을 더 추측하는 대신, 이 dict 안의 모든 값 중 http(s)로
                    # 시작하는 문자열이면 키 이름과 무관하게 후보로 잡음(썸네일/이미지로 보이는
                    # 것만 제외) — 그래도 하나도 안 잡히면 여전히 "링크 미확인"으로 정직하게 둠.
                    for _k2, _v2 in o.items():
                        if (isinstance(_v2, str) and _v2.startswith(("http://", "https://"))
                                and _v2 not in _urls and not _is_probable_image_url(_k2, _v2)):
                            _urls.append(_v2)
                    raw.append({"title": _title, "date_raw": _date_raw, "source": _src, "urls": _urls,
                               "office_id": o.get("officeId"), "article_id": o.get("articleId")})
                for v in o.values():
                    _walk(v)
            elif isinstance(o, list):
                for it in o:
                    _walk(it)
        _walk(_j)
    except Exception as e:
        return [], {"ok": False, "error": f"{type(e).__name__}: {e}"}
    if not raw:
        return [], {"ok": True, "error": None}
    seen_titles = set()
    articles = []
    for a in raw:
        if a["title"] in seen_titles:
            continue
        seen_titles.add(a["title"])
        original_url, portal_url = _split_news_urls(a["urls"])
        pub_dt = _parse_news_dt(a["date_raw"])
        relevance_type, evidence = _classify_news_relevance(a["title"], name)
        direction, certainty = _classify_news_direction(a["title"], relevance_type)
        articles.append({
            "headline": a["title"], "publisher": a["source"],
            "original_url": original_url, "portal_url": portal_url,
            "published_at": pub_dt, "published_at_raw": a["date_raw"], "updated_at": None,
            "fetched_at": now_kst, "first_seen_at": now_kst, "event_date": None,
            "market_session": _market_session_tag(pub_dt) if pub_dt else None,
            "relevance_type": relevance_type, "direction": direction, "certainty": certainty,
            "classification_basis": "title", "evidence_text": evidence,
            "confidence": ("high" if relevance_type == "직접" else
                          "medium" if relevance_type in ("업종", "등락보도") else "low"),
            "_office_id": a["office_id"], "_article_id": a["article_id"],
        })
    grouped = _dedup_news_events(articles)
    grouped.sort(key=_news_sort_key)
    return grouped[:n], {"ok": True, "error": None}


# ════════════════════════════════════════════════════════════════════════════
# [7.113] 백용현 자문역 카카오톡 피드 — 사용자가 참여 중인 투자자문 단톡방의 대화 내보내기
# (.txt)를 파싱해 ①종목진단(#종목명 + 긍정/부정/중립적인 의견입니다 + 근거문단) ②모닝브리핑
# (해외시황, 섹터별 코멘트)·마감브리핑(코스피/코스닥 등락)을 구조화된 데이터로 추출.
# 라이브 API가 아니라 사용자가 주기적으로 대화를 다시 내보내 대시보드에 올려주는 배치
# 파이프라인 — 날짜·시각·내용 기준으로 중복 제거해 여러 번 재업로드해도 안전.
# 실제 대화 원문 확인 결과 본인이 "적합성원칙에 따라 목표가·손절가는 말씀 못 드린다"고 명시
# 했음(2026-11-03 내보내기 8385줄) — 매수 신호가 아니라 의견/시장흐름 참고 자료로만 다룸.
# 기존 종배픽·대체종배 로직과는 완전히 독립(사용자 결정 — 당장은 교차 연동 안 함).

_ADVISOR_SENTIMENT_MAP = {"긍정적인 의견입니다": "Positive", "부정적인 의견입니다": "Negative",
                          "중립적인 의견입니다": "Neutral"}
_ADVISOR_SESSION_END_KW = ("마치겠습니다", "신청은 마감했어요", "선착순으로 종목진단 신청")
_KRX_MASTER_URLS = {
    "코스피": "https://new.real.download.dws.co.kr/common/master/kospi_code.mst.zip",
    "코스닥": "https://new.real.download.dws.co.kr/common/master/kosdaq_code.mst.zip",
}
KRX_MASTER_CACHE_FILE = os.path.join(BASE, "krx_master_cache.json")


def _parse_kakao_export(text):
    """[7.113] 카카오톡 "대화 내보내기" .txt 파싱 — 날짜 구분선("--------------- Wednesday,
    September 16, 2026 ---------------") + "[발신자] [시간] 내용" 메시지 시작줄 + 후속 줄(다음
    메시지 시작 전까지 같은 메시지의 연속)로 이뤄진 표준 내보내기 포맷. 반환:
    [{"date":"YYYY-MM-DD","time":"2:06 PM","sender":str,"text":str}, ...] — text는 한
    논리적 메시지 전체를 줄바꿈으로 이어붙인 것(여러 줄짜리 메시지 지원)."""
    import re as _re
    _msg_re = _re.compile(r"^\[([^\]]+)\] \[(\d{1,2}:\d{2} (?:AM|PM))\] (.*)$")
    _date_re = _re.compile(r"^-{3,}\s*\w+,\s*(\w+)\s+(\d{1,2}),\s*(\d{4})\s*-{3,}$")
    _month = {"January": 1, "February": 2, "March": 3, "April": 4, "May": 5, "June": 6,
              "July": 7, "August": 8, "September": 9, "October": 10, "November": 11, "December": 12}
    out = []
    cur_date = None
    cur = None
    for raw in text.splitlines():
        line = raw.rstrip("\r")
        _dm = _date_re.match(line.strip())
        if _dm:
            if cur:
                out.append(cur)
                cur = None
            _mon = _month.get(_dm.group(1))
            if _mon:
                cur_date = f"{_dm.group(3)}-{_mon:02d}-{int(_dm.group(2)):02d}"
            continue
        _mm = _msg_re.match(line)
        if _mm:
            if cur:
                out.append(cur)
            cur = {"date": cur_date, "time": _mm.group(2), "sender": _mm.group(1), "text": _mm.group(3)}
        elif cur is not None:
            cur["text"] += "\n" + line
    if cur:
        out.append(cur)
    return out


def _is_advisor_stock_call_header(text):
    """[7.113] 메시지 첫 줄이 종목진단 헤더(공백·콜론 없는 "#종목명")이고 둘째 줄(공백 아닌 첫
    줄)이 긍정/부정/중립적인 의견입니다 중 하나인지 — 모닝브리핑의 "#메모리: ..."(콜론 포함)나
    "#주요 이슈"(공백 포함) 같은 제목성 해시태그와 자연스럽게 구분됨(둘 다 조건에 안 걸림)."""
    lines = text.split("\n")
    _first = lines[0]
    if not _first.startswith("#") or " " in _first or ":" in _first:
        return False
    _rest = [l for l in lines[1:] if l.strip()]
    return bool(_rest) and _rest[0].strip().rstrip(".~ ") in _ADVISOR_SENTIMENT_MAP


def _is_advisor_session_end(text):
    return any(k in text for k in _ADVISOR_SESSION_END_KW)


def _extract_advisor_stock_calls(messages, sender="백용현 자문역"):
    """[7.113] 종목진단 추출. 반환: [{"date","time","stock_name","direction","reasoning"}]
    — direction은 Positive/Negative/Neutral(7.110 뉴스 방향 분류와 동일 영문 표기 재사용)."""
    out = []
    for m in messages:
        if m["sender"] != sender or not _is_advisor_stock_call_header(m["text"]):
            continue
        lines = m["text"].split("\n")
        _name = lines[0][1:].strip()
        if not _name:
            continue
        _rest = [l for l in lines[1:] if l.strip()]
        _direction = _ADVISOR_SENTIMENT_MAP[_rest[0].strip().rstrip(".~ ")]
        out.append({"date": m["date"], "time": m["time"], "stock_name": _name,
                    "direction": _direction, "reasoning": "\n".join(_rest[1:]).strip()})
    return out


def _parse_index_pct(text):
    """[7.113] 마감브리핑 문장에서 코스피/코스닥 등락률(%) 베스트에포트 추출 — 실제 원문
    표현이 날마다 제각각이라(부호 명시 "-0.04%", "숫자% 상승/하락"이 지수명과 떨어져 있는
    경우 — "코스닥은 장중 약세를 이겨내고 결국 0.38% 상승으로 마무리했고, 코스피는 0.27%
    하락" 식 — 지수 레벨 뒤 괄호 안 부호, 아예 %를 안 주는 날 등) 확인되는 패턴만 쓰고
    나머지는 None(추측 안 함 — 원문 text는 항상 같이 보존되므로 호출부에서 사람이 직접
    읽을 수 있음). 우선순위:
    ①"숫자%(상승|하락)"가 나오면 그 앞에서 가장 가까이 등장한 지수명(코스피/코스닥)에 배정
      (지수명과 숫자 사이에 다른 말이 끼어 있어도 대응 — 두 지수가 반대로 움직인 날도 처리)
    ②아직 못 찾은 지수는 "지수 레벨(+-N%)" 괄호 패턴("코스피는 5,638.34(+3.09%)" 식)
    ③아직 못 찾은 지수는 숫자 자체에 부호(+/-)가 이미 있는 경우
    ④그래도 못 찾았으면, "코스피"/"코스닥"이 실제로 들어있는 문단 안에서만 상승/하락 단어가
    정확히 한 종류만 등장할 때 두 지수 모두에 적용(전체 본문으로 넓히면 뒷부분 다른 맥락의
    상승/하락 단어 때문에 거짓 모호성이 생겨 그 문단으로 범위를 좁힘)."""
    import re as _re
    _blob = text.replace("\n", " ")
    # 지수 수치는 보통 헤더("#YYMMDD 마감브리핑") 다음 문단에 나오지, 헤더 자신의 문단(첫
    # \n\n 조각)에는 없음 — "코스피"가 실제로 들어있는 문단을 찾아 그 범위로만 애매성 체크를
    # 좁힘(전체 본문으로 넓히면 뒷부분 다른 맥락의 "하락" 같은 단어 때문에 거짓 모호성 발생).
    _paras = text.split("\n\n")
    _report_para = next((p.replace("\n", " ") for p in _paras if "코스피" in p or "코스닥" in p), _blob)

    def _nearest_index_before(pos, blob):
        _k, _q = blob.rfind("코스피", 0, pos), blob.rfind("코스닥", 0, pos)
        if _k == -1 and _q == -1:
            return None
        return "코스피" if _k > _q else "코스닥"

    result = {}
    for _m in _re.finditer(r"([+-]?[\d.]+)\s*%\s*(상승|하락)", _report_para):
        _idx = _nearest_index_before(_m.start(), _report_para)
        if _idx and _idx not in result:
            _v = abs(float(_m.group(1)))
            result[_idx] = -_v if _m.group(2) == "하락" else _v
    for _idx_name in ("코스피", "코스닥"):
        if _idx_name in result:
            continue
        _m = _re.search(_idx_name + r"[는은이가]?\s*[\d,]+\.?\d*\s*\(([+-][\d.]+)%\)", _blob)
        if _m:
            result[_idx_name] = float(_m.group(1))
    for _idx_name in ("코스피", "코스닥"):
        if _idx_name in result:
            continue
        _m = _re.search(_idx_name + r"[는은이가]?\s*([+-][\d.]+)\s*%", _blob)
        if _m:
            result[_idx_name] = float(_m.group(1))
    if "코스피" not in result or "코스닥" not in result:
        _dirs = set(_re.findall(r"상승|하락", _report_para))
        if len(_dirs) == 1:
            _sign = -1 if "하락" in _dirs else 1
            for _idx_name in ("코스피", "코스닥"):
                if _idx_name in result:
                    continue
                _m = _re.search(_idx_name + r"[는은이가]?\s*([+-]?[\d.]+)\s*%", _report_para)
                if _m:
                    result[_idx_name] = _sign * abs(float(_m.group(1)))
    return result.get("코스피"), result.get("코스닥")


def _extract_advisor_closing_briefing(messages, sender="백용현 자문역"):
    """[7.113] "#YYMMDD 마감브리핑" 헤더 메시지(코스피/코스닥 등락률 + 섹터 코멘트 전체)를
    구조화. 반환: [{"date","kospi_pct","kosdaq_pct","text"}]."""
    import re as _re
    _hdr_re = _re.compile(r"^#(\d{6}) 마감브리핑")
    out = []
    for m in messages:
        if m["sender"] != sender or not _hdr_re.match(m["text"]):
            continue
        kospi, kosdaq = _parse_index_pct(m["text"])
        out.append({"date": m["date"], "kospi_pct": kospi, "kosdaq_pct": kosdaq, "text": m["text"]})
    return out


def _extract_advisor_market_sections(messages, sender="백용현 자문역"):
    """[7.113] 모닝브리핑(해외시황)의 섹터/주제별 구간 추출 — "#구분: 설명"(예: "#메모리: ...")
    또는 "#주요 이슈"/"#특징 섹터" 같은 제목성 bare 해시태그(종목진단 헤더가 아닌 것)를 새
    구간 시작으로 보고, 다음 구간 헤더·종목진단 헤더·세션 종료 멘트가 나오기 전까지 그 뒤
    메시지들(같은 날짜)을 이어붙임. 완벽한 세션 경계 판정 대신 "구간 헤더가 나오면 새로 시작,
    종목진단/세션종료가 나오면 끊는다"는 단순한 규칙만 씀 — 모닝/마감브리핑을 명시적으로
    구분하려 하지 않음(마감브리핑도 자체 헤더라 여기선 그냥 하나의 구간으로 같이 잡힘 —
    _extract_advisor_closing_briefing이 그 안의 코스피/코스닥 수치를 별도로 더 정확히 뽑음).
    반환: [{"date","tag","start_time","text"}].
    [7.114] 헤더 판정 보강 — 콜론이 있어도 "#"에서 20자 넘게 떨어져 있으면(=콜론 앞이
    문장 일부일 뿐인 경우) 헤더로 보지 않고, 콜론이 아예 없으면 "#" 직후 전체가 12자
    이하이면서 문장부호가 없을 때만 헤더로 봄 — "#2차전지가 그렇습니다. 오늘 주가는 꽤
    밀리고 있지만...~^^" 같은 평범한 답장 문장(공백은 있지만 콜론 없고 매우 김)이
    섹션 헤더로 오인돼 전체 문장이 태그명으로 쓰이던 버그 수정(사용자 스크린샷으로 발견)."""
    out = []
    cur = None
    for m in messages:
        if m["sender"] != sender:
            continue
        _text = m["text"]
        _first = _text.split("\n", 1)[0]
        if _is_advisor_stock_call_header(_text) or _is_advisor_session_end(_text):
            if cur:
                out.append({"date": cur["date"], "tag": cur["tag"], "start_time": cur["start_time"],
                           "text": "\n".join(cur["parts"])})
                cur = None
            continue
        _colon_pos = _first.find(":")
        if _colon_pos != -1 and _colon_pos <= 20:
            _is_section_hdr, _tag = True, _first[1:_colon_pos].strip()
        elif (_colon_pos == -1 and " " in _first and len(_first) <= 12
              and not any(ch in _first for ch in ".,!?~…“”\"'")):
            _is_section_hdr, _tag = True, _first[1:].strip()
        else:
            _is_section_hdr = False
        if _is_section_hdr:
            if cur:
                out.append({"date": cur["date"], "tag": cur["tag"], "start_time": cur["start_time"],
                           "text": "\n".join(cur["parts"])})
            cur = {"date": m["date"], "tag": _tag, "start_time": m["time"], "parts": [_text]}
        elif cur and cur["date"] == m["date"]:
            cur["parts"].append(_text)
    if cur:
        out.append({"date": cur["date"], "tag": cur["tag"], "start_time": cur["start_time"],
                   "text": "\n".join(cur["parts"])})
    return out


def _resolve_advisor_mention(token, master):
    """[7.114] 해시태그 원문 토큰(조사가 바로 붙어 공백 없이 캡처되는 경우가 많음 — 예:
    "리노공업은", "삼성SDI보다는")에서 KRX 마스터(종목명→코드)에 실제 등록된 종목명과
    정확히 일치하거나 그 종목명이 토큰의 접두사인 가장 긴 이름을 찾아 (이름, 코드) 반환.
    못 찾으면 (None, None) — "#반도체"/"#AI가속기"/"#매크로" 같은 섹터·주제 해시태그를
    하드코딩 블록리스트 없이 자연스럽게 걸러냄(마스터에 그런 이름의 종목이 없으므로)."""
    if token in master:
        return token, master[token]
    best = None
    for name in master:
        if len(name) >= 2 and token.startswith(name) and (best is None or len(name) > len(best)):
            best = name
    return (best, master[best]) if best else (None, None)


def _extract_advisor_stock_mentions(messages, sender="백용현 자문역", master=None):
    """[7.114] 사용자 피드백("종목을 찾아줘야되는거아냐??") 반영 — 종목진단(#종목명\\n긍정/
    부정/중립적인 의견입니다)과 별개로, 마감브리핑·시장노트 등 일반 대화 전체에서 "#종목명"
    형태로 inline 언급된 모든 종목을 찾아 모음(기존엔 날짜별 원문 텍스트로만 묻혀 있어 읽지
    않으면 어떤 종목이 언급됐는지 알 수 없었음). 두 가지 패턴만 신뢰도 있게 인정:
    ①"#이름(티커, ±N.NN%)" 또는 "#티커(±N.NN%)" — 국내외 종목 모두, 등락률까지 확정적으로
    같이 나오는 경우만(예: "#샌디스크(SNDK, +6.82%)", "#RTX(+3.39%)").
    ②순수 "#한글종목명" — KRX 마스터에 실제 등록된 이름(또는 그 접두사)과 일치할 때만 종목
    으로 인정(예: "#삼성전자 수익권이시면" → "삼성전자"). 마스터에 없는 "#AI가속기"/"#매크로"
    같은 주제 해시태그는 자동으로 제외됨 — 별도 블록리스트 불필요.
    종목진단 헤더 메시지 자체는 이미 _extract_advisor_stock_calls가 다루므로 여기서는 제외
    (중복 방지). 반환: [{"date","time","stock_name","ticker","pct","code","snippet"}]."""
    import re as _re
    _paren_re = _re.compile(r"#([가-힣A-Za-z0-9&·\-]+)\(([A-Za-z0-9]*)[,·]?\s*([+-]\d+\.?\d*)%\)")
    _hashtag_re = _re.compile(r"#([가-힣A-Za-z0-9&·\-]+)")
    master = master or {}
    out = []
    for m in messages:
        if m["sender"] != sender or _is_advisor_stock_call_header(m["text"]):
            continue
        text = m["text"]
        spans = []
        for mt in _paren_re.finditer(text):
            raw, ticker, pct = mt.group(1), mt.group(2) or None, float(mt.group(3))
            if not ticker and raw.isupper() and raw.isalnum():
                ticker = raw
            out.append({"date": m["date"], "time": m["time"], "stock_name": raw, "ticker": ticker,
                        "pct": pct, "code": master.get(raw),
                        "snippet": text[max(0, mt.start() - 10):mt.end() + 60].strip()})
            spans.append((mt.start(), mt.end()))
        for mt in _hashtag_re.finditer(text):
            if any(s <= mt.start() < e for s, e in spans):
                continue
            name, code = _resolve_advisor_mention(mt.group(1), master)
            if not name:
                continue
            out.append({"date": m["date"], "time": m["time"], "stock_name": name, "ticker": None,
                        "pct": None, "code": code,
                        "snippet": text[max(0, mt.start() - 10):mt.end() + 60].strip()})
    return out


def _extract_advisor_view_theme_stocks(sections, master=None):
    """[7.115] 사용자 피드백("용뷰에서 나온 내용으로 종목을 서치해보자는 거잖아") 반영 —
    "#용view N/5"로 이어지는 교육 콘텐츠 구간(이미 _extract_advisor_market_sections가
    태그 "용view N/5"로 묶어둠)에서만 "#종목명 ... 설명" 형태로 언급된 종목을 뽑는다.
    가격 반응성 멘트(예: "#애플(AAPL,-1.9%) 하락")와 달리, 용view는 "이 테마에서 이
    회사가 어떤 역할을 하는지"를 차분히 설명하는 콘텐츠라 테마별 "찾아볼 후보" 성격에
    더 가깝다는 지적 반영 — 전체 언급 종목(_extract_advisor_stock_mentions)과는 분리된
    별도 추출기로 둠(서로 다른 목적의 리스트를 섞으면 다시 "복잡하다" 문제로 돌아감).
    반환: [{"date","session_tag","stock_name","code","sentence"}] — sentence는 그 종목이
    처음 언급된 문장 전체(설명 맥락 보존). 같은 날짜에 같은 종목이 또 나오면 처음 것만
    유지(추측 안 함 — _krx_name_to_code류와 동일 원칙: 모르면 비워둔다)."""
    import re as _re
    master = master or {}
    _tag_re = _re.compile(r"^용view\s*\d+/\d+$")
    _paren_re = _re.compile(r"#([가-힣A-Za-z0-9&·\-]+)\(([A-Za-z0-9]*)[,·]?\s*([+-]\d+\.?\d*)%\)")
    _hashtag_re = _re.compile(r"#([가-힣A-Za-z0-9&·\-]+)")
    out = []
    seen = set()
    for s in sections:
        if not _tag_re.match(s["tag"]):
            continue
        for sent in _re.split(r"(?<=[.!?~])\s+|\n+", s["text"]):
            if "#" not in sent:
                continue
            spans = []
            for mt in _paren_re.finditer(sent):
                name = mt.group(1)
                key = (s["date"], name)
                if key not in seen:
                    seen.add(key)
                    out.append({"date": s["date"], "session_tag": s["tag"], "stock_name": name,
                                "code": master.get(name), "sentence": sent.strip()})
                spans.append((mt.start(), mt.end()))
            for mt in _hashtag_re.finditer(sent):
                if any(a <= mt.start() < b for a, b in spans):
                    continue
                name, code = _resolve_advisor_mention(mt.group(1), master)
                key = (s["date"], name)
                if not name or key in seen:
                    continue
                seen.add(key)
                out.append({"date": s["date"], "session_tag": s["tag"], "stock_name": name,
                            "code": code, "sentence": sent.strip()})
    return out


def _krx_master_download():
    """[7.113] KOSPI/KOSDAQ 전체 상장종목 마스터파일(종목명↔코드) — 한국투자증권 공식 공개
    URL(인증 불필요, KIS 공식 예제 저장소 backtester/scripts/download_master.py와 동일 출처·
    형식). ZIP 안 EUC-KR 고정폭 텍스트: 앞 9바이트가 단축코드(뒤 6자리가 실제 종목코드),
    21~61바이트가 한글종목명. 종목명 → 코드 딕셔너리로 반환(동명이인 있으면 먼저 찾은 것
    유지). 실패 시 {} — LLM 추측으로 채우지 않고 호출부가 "코드 미확인"으로 표시하게 함."""
    import zipfile
    from io import BytesIO
    out = {}
    for _mkt, _url in _KRX_MASTER_URLS.items():
        try:
            r = requests.get(_url, timeout=20)
            if r.status_code != 200:
                continue
            try:
                with zipfile.ZipFile(BytesIO(r.content)) as zf:
                    content = zf.read(zf.namelist()[0])
            except zipfile.BadZipFile:
                content = r.content
            for line in content.split(b"\n"):
                if len(line) < 61:
                    continue
                code = line[0:9].decode("euc-kr", errors="ignore").strip()
                name = line[21:61].decode("euc-kr", errors="ignore").strip()
                if len(code) > 6:
                    code = code[-6:]
                if code.isdigit() and name and name not in out:
                    out[name] = code
        except Exception as e:
            print(f"[자문역피드] KRX 마스터파일({_mkt}) 다운로드 실패: {type(e).__name__}: {e}")
    return out


def _krx_master_cached():
    """[7.113] KRX 마스터파일을 매번 새로 받지 않도록 로컬에 캐시(7일 유효 — 상장폐지 등
    드문 변경까지 실시간 반영할 필요는 없는 용도). 캐시 실패·다운로드 실패 시 {}."""
    try:
        with open(KRX_MASTER_CACHE_FILE, encoding="utf-8") as f:
            _c = json.load(f)
        if time.time() - _c.get("ts", 0) < 7 * 24 * 3600 and _c.get("map"):
            return _c["map"]
    except Exception:
        pass
    _m = _krx_master_download()
    if _m:
        try:
            _atomic_write_json(KRX_MASTER_CACHE_FILE, {"ts": time.time(), "map": _m})
        except Exception:
            pass
    return _m


def _krx_name_to_code(name, master):
    """[7.113] 종목명 → 코드 — 정확히 일치하는 경우만 인정(추측 매칭 안 함). 못 찾으면 None
    → 호출부가 "코드 미확인"으로 표시(틀린 코드를 자신 있게 붙이는 것보다 안전)."""
    return master.get(name.strip()) if name else None


def _group_affiliate_candidates(name, master, max_n=5):
    """[7.153] 사용자 요청("모회사-자회사 실적 괴리율 스크리닝") — 화신(모회사) 실적 호조 뉴스가
    있던 날, 화신정공(자회사)이 갭상승했는데 시스템이 놓친 실사례(갭상승 역분석 12/22)에서 착안.
    추측 매핑표를 만들지 않고(틀린 계열관계를 단정하는 리스크 회피), KRX 전체 상장사 마스터
    (master=_krx_master_cached(), 실제 명칭→코드 — _krx_name_to_code와 동일 데이터 소스)에서
    name으로 시작하면서 더 긴 다른 상장사명을 "계열 후보"로 찾는다(예: '화신'→'화신정공').
    name 자체가 2자 미만이면 매칭 과다(노이즈) 위험이 커 스킵. 우선주(접미사 '우'/'N우'/'N우B')는
    같은 회사의 다른 주식일 뿐 별도 계열사가 아니므로 제외. 반환은 파생명이 짧은(=더 직접적일
    가능성이 높은) 순 최대 max_n개 — 참고용 후보일 뿐 자동매수 근거 아님(호출부에서 Gemini에게
    '계열이란 이유만으로 추천 금지' 캐벗과 함께 전달)."""
    import re as _re3
    name = (name or "").strip()
    if len(name) < 2:
        return []
    _pref_re = _re3.compile(r"^" + _re3.escape(name) + r"\d*우[A-Z]?$")
    out = []
    for nm, cd in master.items():
        if nm == name or not nm.startswith(name) or len(nm) <= len(name):
            continue
        if _pref_re.match(nm):                     # 우선주는 계열사 아님(동일회사 다른 주식)
            continue
        out.append((nm, cd))
    out.sort(key=lambda x: len(x[0]))
    return out[:max_n]


def _verdict_tag(level, price_bad=False, is_bad=False, quant_basis=False):
    """[V26.1] 사용자 학습 프레임(사건→전이경로→기업→가격, 재료 직접성 + 가격 자리로 A~D 판정) 반영 —
    텔레그램 신호 메시지에 한 글자 판정을 붙여 대시보드 분석저널의 '판정' 필드와 바로 대조 가능하게 함.
    level: 재료 직접성 — _news_grade와 동일 체계(S/A=직접 계약·실적, T=테마·정책, none=재료 미확인).
    price_bad: 가격 자리 미충족(과열 추격·낙폭과대 등 진입 타이밍 문제).
    quant_basis: 뉴스 재료는 없지만 수급·선물동조 등 정량적 근거는 있는 경우(level=none일 때만 의미).
    A: 직접재료(S/A) + 가격자리 양호   B: 직접재료(S/A)+가격자리 미충족, 또는 테마(T)+가격자리 양호
    C: 테마(T)+가격자리 미충족, 또는 재료 미확인이나 정량 근거는 있음   D: 악재 또는 근거 없음."""
    if is_bad:
        return "D"
    if level in ("S", "A"):
        return "B" if price_bad else "A"
    if level == "T":
        return "C" if price_bad else "B"
    return "C" if quant_basis else "D"


# [지시서 반영] 사용자가 퍼플렉시티에 종배픽 분석을 맡긴 뒤 요청한 "entry_status 상태머신"
# (지시서 섹션8 의사코드를 그대로 코드화). DATA_BLOCKED > MARKET_BLOCKED > INVALIDATED >
# MATERIAL_PENDING 순으로 우선순위 고정, 그 아래서 가격·유동성·위험계획이 전부 충족돼야
# ELIGIBLE, 아니면 WATCH. 새 데이터 소스나 새 임계값을 만들지 않고, 호출부가 이미 계산해둔
# 불리언 신호만 받아 상태 하나(entry_status)와 reason_codes(복수, 한글 설명)로 재표현하는
# 순수 함수 — check_dolpanty_pick·check_nxt_premium_pick 양쪽에서 재사용.
_ENTRY_STATUS_RANK = {"DATA_BLOCKED": 0, "MARKET_BLOCKED": 1, "INVALIDATED": 2,
                      "MATERIAL_PENDING": 3, "WATCH": 4, "ELIGIBLE": 5}


def _entry_status_classify(data_blocked=False, market_blocked=False, material_negative=False,
                            material_pending=False, price_ok=True, liquidity_ok=True,
                            risk_plan_ok=True, reasons=None):
    """entry_status 하나 + reason_codes(리스트)를 반환. "ELIGIBLE"은 매수 권유·수익 보장이
    아니라 설정된 조건을 충족했다는 뜻(지시서 명시 요구사항)."""
    reasons = list(reasons or [])
    if data_blocked:
        return "DATA_BLOCKED", reasons
    if market_blocked:
        return "MARKET_BLOCKED", reasons
    if material_negative:
        return "INVALIDATED", reasons
    if material_pending:
        return "MATERIAL_PENDING", reasons
    if price_ok and liquidity_ok and risk_plan_ok:
        return "ELIGIBLE", reasons
    return "WATCH", reasons


# ══════════════════════════════════════════════════════════════════════════
# [V18.7] 조기 포착·급증진입을 watcher로 이관 — 대시보드 없이 상시 텔레그램(초입 신호).
#   거래대금 랭킹 → 일봉 셋업(기준선·5일선·이격·급증배수) → 조기포착/급증진입 판정 + 뉴스.
# ══════════════════════════════════════════════════════════════════════════
_EARLY_ETF_KW = ("ETN", "ETF", "선물", "레버리지", "인버스", "KODEX", "TIGER", "PLUS",
                 "ACE", "SOL", "KBSTAR", "리츠", "스팩", "채권",
                 "RISE", "KoAct", "히어로즈", "마이티", "WON", "BNK", "TIMEFOLIO",
                 "1Q", "FOCUS", "파워", "KIWOOM", "HANARO", "액티브", "커버드콜")   # [V22.9] 신규 ETF 브랜드 추가


def _volume_rank(token, key, secret, top=40, mrkt="J"):
    """당일 거래대금 상위 종목 — volume-rank(FHPST01710000). [{code,name,px,chg,turnover}]. 실패 시 [].
    [V26.19] 사용자가 실전 로그로 "거래대금 상위 100종" 기준으로 설계된 수급상위가 실제론 "29종
    스캔"으로 찍힌 걸 제보 — top=100을 요청해도 항상 한 페이지 분량(~29~30종)만 받고 있었음.
    공식 KIS 예제 저장소(volume_rank.py)로 재확인한 결과, 이 API는 응답을 페이지 단위로 끊어 주고
    (응답 헤더 tr_cont='M'/'F'면 다음 페이지가 더 있다는 뜻, 다음 요청 헤더에 tr_cont='N'을 실어
    보내야 이어받음) 기존 코드는 첫 페이지 한 번만 요청하고 있었음. top개를 채울 때까지(또는
    다음 페이지가 더 없을 때까지) 이어서 요청하도록 수정 — 이 함수를 공유해서 쓰는 대체종배·
    수급상위·거래량급증·시가저격 라인업 전부가 이 수정 하나로 함께 "진짜 top개"를 받게 됨.
    [V26.20] mrkt 파라미터 추가 — "J"(KRX 정규장, 기존 기본값) 외에 "NX"(NXT)도 지원. 사용자가
    실전 MTS의 "애프터마켓등락률상위" 화면과 우리 KRX거래대금 상위 100종을 대조해보니, 그 화면
    상위권 종목 대부분이 KRX 거래대금 100위 안에 아예 안 들어서 대체종배 후보 모집단에서 원천
    배제되고 있었음을 발견 — mrkt="NX"로 호출하면 이 공식 KIS API가 그대로 NXT 쪽 거래대금 상위를
    주므로, 새 엔드포인트 없이 이 함수 재사용만으로 "밤에만 활발한" 종목도 모집단에 포함 가능."""
    rows = []
    tr_cont = ""
    for _ in range(10):                      # 안전장치 — 페이지 10개(최대 약 300종)면 top=100도 충분
        try:
            r = requests.get(f"{KIS_BASE}/uapi/domestic-stock/v1/quotations/volume-rank",
                             headers={"authorization": f"Bearer {token}", "appkey": key,
                                      "appsecret": secret, "tr_id": "FHPST01710000",
                                      "tr_cont": tr_cont},
                             params={"fid_cond_mrkt_div_code": mrkt, "fid_cond_scr_div_code": "20171",
                                     "fid_input_iscd": "0000", "fid_div_cls_code": "0",
                                     "fid_blng_cls_code": "3", "fid_trgt_cls_code": "111111111",
                                     "fid_trgt_exls_cls_code": "000000", "fid_input_price_1": "",
                                     "fid_input_price_2": "", "fid_vol_cnt": "", "fid_input_date_1": ""},
                             timeout=6)
            out = r.json().get("output", []) or []
        except Exception:
            break
        if not out:
            break
        for x in out:
            if not isinstance(x, dict):
                continue
            cd = str(x.get("mksc_shrn_iscd", "")).zfill(6)
            px = _to_int(x.get("stck_prpr"))
            if not (cd.isdigit() and len(cd) == 6 and px):
                continue
            rows.append({"code": cd, "name": x.get("hts_kor_isnm", cd), "px": px,
                         "chg": float(str(x.get("prdy_ctrt", 0)).replace(",", "") or 0),
                         "turnover": _to_int(x.get("acml_tr_pbmn"))})
        if len(rows) >= top or r.headers.get("tr_cont", "") not in ("M", "F"):
            break
        tr_cont = "N"
        time.sleep(0.1)                      # 레이트리밋 배려(짧은 지연)
    return rows[:top]


def _lineup_plus_turnover(token, key, secret, lineup, top=40):
    """[V26.4] 라인업(보통 6종 고정) + 당일 거래대금 상위 top종을 합친 감시 유니버스.
    라인업만 보던 상시 스캐너들(시가저격/진입/15분봉/수급전환)이 그 밖의 '깜짝 주도주'를
    놓치던 문제(check_nxt_after 사용자 제보로 발견한 것과 동일 유형) 대응. [(code,name),...]."""
    _seen, _out = set(), []
    for c, n in lineup:
        if c not in _seen:
            _seen.add(c); _out.append((c, n))
    for s in _volume_rank(token, key, secret, top=top):
        if s["code"] not in _seen:
            _seen.add(s["code"]); _out.append((s["code"], s.get("name", s["code"])))
    return _out


# [V26.52] 사용자 지시서 — "ETF별 편입 비중 상위 10종목 기준"으로 분석 범위 재설계. 핵심 변경:
#   ① ETF '선정'(어떤 ETF를 볼지)은 더 이상 코스피/코스닥으로 나누지 않고 거래대금 상위 하나의
#      풀에서 뽑음("코스피 10개+코스닥 10개를 각각 추출하지 말 것" 요구사항).
#   ② 대신 각 ETF '내부'에서 편입 비중 상위 N종목만 집계 대상으로 삼음(비중 많은 ETF의 꼬리
#      소액 종목까지 전부 집계돼 중복이 과대 집계되는 문제 방지 — 지시서의 핵심 동기).
#   ③ 종목코드 기준 중복 집계까지 끝낸 뒤, 마지막에 그 결과를 종목 자신의 상장시장(코스피/
#      코스닥)별로 나눠서 보여줌(ETF 선정 단계가 아니라 결과 표시 단계에서 시장 분리).
_ETF_OPERATOR_BY_BRAND = {
    # [사용자 확인] KIS API엔 운용사 메타데이터가 없어 공개적으로 잘 알려진 ETF 브랜드→운용사
    # 매핑으로 대체하기로 확정(사용자가 "상품명 그대로"를 테마·전략 칸에, 운용사는 브랜드
    # 매핑으로 채우는 방향에 동의). 확신이 낮은 브랜드(KoAct=복수 운용사 공용 브랜드 등)는
    # 틀린 정보를 주느니 아예 빼고 "미상"으로 둠 — 잘 알려진 주요 브랜드만 포함.
    "KODEX": "삼성자산운용", "TIGER": "미래에셋자산운용", "KBSTAR": "KB자산운용",
    "ACE": "한국투자신탁운용", "SOL": "신한자산운용", "RISE": "NH-아문디자산운용",
    "HANARO": "NH-아문디자산운용", "PLUS": "한화자산운용", "WON": "우리자산운용",
    "KIWOOM": "키움투자자산운용", "BNK": "BNK자산운용", "TIMEFOLIO": "타임폴리오자산운용",
}


def _etf_operator(name):
    """ETF 이름 맨 앞 브랜드 토큰으로 운용사 추정(_ETF_OPERATOR_BY_BRAND). 확신 없는 브랜드나
    매핑에 없는 경우 "미상"(추측해서 틀린 정보를 주지 않음)."""
    _first = str(name).strip().split()[0] if str(name).strip() else ""
    return _ETF_OPERATOR_BY_BRAND.get(_first, "미상")


def _etf_universe(token, key, secret, n=30, scan_top=200):
    """[V26.52] 거래대금 상위 ETF n종 — 코스피/코스닥 구분 없는 단일 풀(지시서: "코스피 10개+
    코스닥 10개를 각각 추출하지 말 것"). 기존 _EARLY_ETF_KW(16곳에서 ETF '제외' 용도로 쓰이던
    키워드)를 거꾸로 '포함' 필터로 재사용 — 새 엔드포인트 불필요.
    '적격 국내 주식형 ETF만 선정'(지시서 2번 1단계)은 여기서 이름 키워드로 미리 추측해 거르지
    않고, 다음 단계(_etf_component_stocks)가 실제로 비중 있는 구성종목을 주는지로 사후 판정함
    — 인버스·레버리지선물·해외지수·합성형 ETF는 이 TR 자체가 빈 응답을 주는 것으로 7.100에서
    이미 실측 확인됐고, 이름 키워드 추측보다 훨씬 신뢰할 수 있는 판정 방식이기 때문."""
    rows = _volume_rank(token, key, secret, top=scan_top)
    etfs = [r for r in rows if any(k in str(r["name"]) for k in _EARLY_ETF_KW)]
    etfs.sort(key=lambda r: r["turnover"], reverse=True)
    return etfs[:n]


def _etf_component_stocks(token, key, secret, etf_code, _diag=False):
    """ETF 구성종목(PDF) 코드·종목명·편입비중 — 공식 KIS inquire-component-stock-price
    (FHKST121600C0), 한국투자 HTS [0245] 'ETF/ETN 구성종목시세' 화면과 동일 데이터.
    [V26.52] 지시서("ETF별 편입 비중 상위 10종목 기준") 대응 — 비중 필드(etf_cnfg_issu_rlim)를
    새로 추출. 이 필드명은 7.99 때 그 예제 파일의 COLUMN_MAPPING 딕셔너리 전체가 한 칸씩
    밀려있어 신뢰 못 하겠다고 판단해 일부러 안 썼었으나, 재검토 결과 stck_shrn_iscd부터
    끝까지(이 필드 포함)는 이 코드베이스 다른 TR에서 이미 검증된 표준 필드명(acml_vol·
    acml_tr_pbmn·hts_avls 등)과 정확히 일치하는 자기일관적 구간이고 앞부분만 밀려있던 것으로
    재확인 — 그래도 틀렸을 가능성에 대비해 _diag로 "비중 결측" 여부가 바로 드러나게 함.
    동일 ETF 내 동일 종목코드 중복 행은 비중을 합산해 하나로 정리(지시서 2번 3단계).
    반환: [{"code","name","weight"}] (weight: float% 또는 None), 비중 내림차순·동률은
    종목코드 오름차순 정렬(지시서 7번 — 동점 처리 재현 가능하게)."""
    try:
        r = requests.get(f"{KIS_BASE}/uapi/etfetn/v1/quotations/inquire-component-stock-price",
                         headers={"authorization": f"Bearer {token}", "appkey": key,
                                  "appsecret": secret, "tr_id": "FHKST121600C0"},
                         params={"fid_cond_mrkt_div_code": "J", "fid_input_iscd": etf_code,
                                 "fid_cond_scr_div_code": "11216"},
                         timeout=7)
        j = r.json()
        if j.get("rt_cd") != "0":
            reason = f"rt_cd={j.get('rt_cd')} msg={j.get('msg1')}"
            return ([], reason) if _diag else []
        out2 = j.get("output2") or []
        _by_code = {}
        for x in out2:
            if not isinstance(x, dict):
                continue
            cd = str(x.get("stck_shrn_iscd", "")).zfill(6)
            nm = x.get("hts_kor_isnm", "")
            if not (cd.isdigit() and len(cd) == 6 and nm):
                continue
            w = None
            _wraw = x.get("etf_cnfg_issu_rlim")
            if _wraw not in (None, ""):
                try:
                    w = float(str(_wraw).replace(",", ""))
                except Exception:
                    w = None
            if cd in _by_code:
                _prev = _by_code[cd]
                _wsum = None
                if _prev["weight"] is not None or w is not None:
                    _wsum = (_prev["weight"] or 0) + (w or 0)
                _by_code[cd] = {"code": cd, "name": nm, "weight": _wsum}
            else:
                _by_code[cd] = {"code": cd, "name": nm, "weight": w}
        rows = list(_by_code.values())
        rows.sort(key=lambda row: (-(row["weight"] if row["weight"] is not None else -1), row["code"]))
        if rows:
            reason = None
        elif out2:
            reason = f"output2 {len(out2)}건 수신했으나 종목코드·종목명 형식이 전부 안 맞아 전부 걸러짐(해외지수·합성형 ETF라 코드가 KRX 6자리 형식이 아닐 가능성)"
        else:
            reason = "output2 비어있음(0건) — 구성종목 데이터 자체가 없음(인버스·레버리지·합성형처럼 종목 단위 PDF가 없는 상품 구조일 가능성, 또는 레이트리밋)"
        return (rows, reason) if _diag else rows
    except Exception as e:
        return ([], f"exception: {e}") if _diag else []


def _price_and_market(token, key, secret, code):
    """현재가(inquire-price) + 상장시장(코스피/코스닥, search-stock-info) — 실패 시 (None, None).
    [V26.53] 7.109 — 사용자가 실측으로 제보: inquire-price의 rprs_mrkt_kor_name 필드로 코스피/
    코스닥을 판정했더니(7.107) 실제 코스닥 종목(주성엔지니어링·이오테크닉스·리노공업·원익IPS 등)이
    전부 "코스피" 표에 나오고 코스닥 표는 통째로 비어 집계됨 — 이 필드(또는 그 값 포맷)를 신뢰할
    수 없다고 판단해 교체. 대신 주식기본조회(search-stock-info, CTPF1002R)의 유가증권시장·코스닥
    시장 상장일자/상장폐지일자 필드로 판정 — "그 시장 상장일자가 있고 상장폐지일자가 없으면 그
    시장에 현재 상장돼 있다"는 날짜 존재 여부 판정이라, 불확실한 한글 라벨 문자열 매칭보다 포맷
    리스크가 훨씬 적음. 가격·시장을 각각 다른 TR로 조회(해서 호출 1회 늘지만, 이 함수 자체가
    overlap_n<=30 상한 안에서만 호출돼 비용은 제한적)."""
    px = None
    try:
        r = requests.get(f"{KIS_BASE}/uapi/domestic-stock/v1/quotations/inquire-price",
                         headers={"authorization": f"Bearer {token}", "appkey": key,
                                  "appsecret": secret, "tr_id": "FHKST01010100"},
                         params={"fid_cond_mrkt_div_code": "J", "fid_input_iscd": code}, timeout=6)
        j = r.json()
        if str(j.get("rt_cd", "")).strip() in ("0", ""):
            o = j.get("output", {})
            if isinstance(o, dict) and o:
                px = _to_int(o.get("stck_prpr"))
    except Exception:
        pass
    market = None
    try:
        r2 = requests.get(f"{KIS_BASE}/uapi/domestic-stock/v1/quotations/search-stock-info",
                          headers={"authorization": f"Bearer {token}", "appkey": key,
                                   "appsecret": secret, "tr_id": "CTPF1002R"},
                          params={"prdt_type_cd": "300", "pdno": code}, timeout=6)
        j2 = r2.json()
        if str(j2.get("rt_cd", "")).strip() in ("0", ""):
            o2 = j2.get("output") or {}
            if isinstance(o2, dict) and o2:
                _kosdaq_on = bool(o2.get("kosdaq_mket_lstg_dt")) and not o2.get("kosdaq_mket_lstg_abol_dt")
                _kospi_on = bool(o2.get("scts_mket_lstg_dt")) and not o2.get("scts_mket_lstg_abol_dt")
                if _kosdaq_on:
                    market = "코스닥"
                elif _kospi_on:
                    market = "코스피"
    except Exception:
        pass
    return px, market


_ETF_TOP_N_CHOICES = (5, 10, 20, None)   # None = 전체 구성종목(지시서 4번 "분석 범위 선택")


def etf_raw_scan(token, key, secret, etf_n=30):
    """[V26.52] 지시서 1번 "수집과 분석을 분리" — 1단계(수집): 거래대금 상위 ETF etf_n종의
    전체 구성종목을 비중 포함 원본 그대로 가져옴(아무것도 상위 N으로 자르지 않음). 이 결과를
    대시보드가 세션에 캐싱해두면, 사용자가 '분석 범위'(상위 5/10/20/전체)를 바꿀 때마다
    etf_overlap_aggregate를 다시 불러 KIS 재호출 없이(=ETF 구성종목 재수집 없이) 즉시
    재계산할 수 있음 — 수집(비용 큰 부분, ETF당 1회 호출)과 분석(순수 파이썬 집계)을 분리한
    핵심 이유. 반환: {"etfs":[...], "etf_holdings": {etf_code: {"name","operator","holdings":
    [{"code","name","weight"}],"has_weight":bool}}, "etf_diag":[...]}."""
    etfs = _etf_universe(token, key, secret, n=etf_n)
    if not etfs:
        return {"etfs": [], "etf_holdings": {}, "etf_diag": []}
    etf_holdings = {}
    etf_diag = []
    for i, e in enumerate(etfs):
        holdings, reason = _etf_component_stocks(token, key, secret, e["code"], _diag=True)
        _has_weight = any(h["weight"] is not None for h in holdings)
        etf_diag.append({"code": e["code"], "name": e["name"], "holdings_count": len(holdings),
                          "has_weight": _has_weight, "reason": reason})
        etf_holdings[e["code"]] = {"name": e["name"], "operator": _etf_operator(e["name"]),
                                    "holdings": holdings, "has_weight": _has_weight}
        if i < len(etfs) - 1:
            time.sleep(0.15)                 # 레이트리밋 배려(짧은 지연) — _volume_rank와 동일 취지
    return {"etfs": etfs, "etf_holdings": etf_holdings, "etf_diag": etf_diag}


def etf_overlap_aggregate(raw, token, key, secret, top_n=10, min_overlap=2, overlap_n=30):
    """[V26.52] 지시서 1번 "수집과 분석을 분리" — 2단계(분석): etf_raw_scan이 이미 받아둔 원본
    구성종목에서 상위 top_n(5/10/20/None=전체)만 골라 집계. ETF 구성종목을 다시 조회하지
    않으므로 '분석 범위' 변경은 KIS 호출 없이 즉시 재계산됨(지시서 4번) — 단, 결과로 어떤
    종목이 겹치는지가 top_n에 따라 바뀌므로, 그 종목들의 상장시장·수급(KIS 호출 필요)은
    top_n이 바뀔 때마다 다시 조회함(겹침 결과 집합 자체가 달라지는 이상 불가피).

    계산 순서(지시서 2번):
      3) ETF별로 이미 비중 내림차순 정렬된 구성종목에서 상위 top_n개만 선택(top_n=None이면
         전체) — 원본 비중은 그대로 두고 재정규화하지 않음(지시서 7번). 비중 결측 ETF는
         "상위 N 판정 불가"로 기본 집계에서 제외, excluded_no_weight에 사유와 함께 남김
      4) 선택된 종목을 종목코드 기준으로 교차 집계 — "중복 ETF 수"는 그 종목이 선택 구간
         (top_n) 안에 든 고유 ETF 개수만 셈(지시서 3번 — 상위 N 밖에 걸친 ETF는 안 셈).
         min_overlap(기본 2) 미만은 기본 결과에서 제외
      5) 집계가 끝난 뒤에야 종목 '자신'의 상장시장(코스피/코스닥)을 조회해 결과를 분리
         (지시서 "중요" — ETF 선정 단계가 아니라 여기서 시장을 나눔)

    반환: {"etfs":[...], "overlap_kospi":[...], "overlap_kosdaq":[...], "etf_diag":[...],
    "excluded_no_weight":[...], "etf_count":int, "excluded_count":int, "top_n":top_n}.
    overlap 항목: {"code","name","count","best_rank","avg_rank","avg_weight","max_weight",
    "px","foreign_eok","inst_eok","members":[{"etf_code","etf_name","operator","rank","weight",
    "etf_total_domestic","etf_selected_sum_pct"}]} — members가 지시서 6번 "종목 상세표"의 재료.
    overlap_n(기본 30)은 수급 조회(종목당 2회 KIS 호출) 비용을 제한하기 위한 표시 상한 —
    지시서엔 명시적 상한이 없으나, 최소 2개 ETF 조건을 통과하는 종목이 많을 경우 전부에
    수급을 조회하면 비용이 통제 불가능해져 실용적으로 추가."""
    etf_holdings = raw.get("etf_holdings") or {}
    agg = {}   # code -> {"name":, "members":[...]}
    excluded_no_weight = []
    for etf_code, info in etf_holdings.items():
        holdings = info.get("holdings") or []
        if not holdings:
            continue
        if not info.get("has_weight"):
            excluded_no_weight.append({"code": etf_code, "name": info["name"],
                                        "reason": "비중 미제공(etf_cnfg_issu_rlim 필드 없음) — "
                                                   "상위 종목 판정 불가해 기본 분석에서 제외"})
            continue
        _total_domestic = len(holdings)
        _selected = holdings if top_n is None else holdings[:top_n]
        _selected_sum_pct = round(sum((h["weight"] or 0) for h in _selected), 2)
        for rank, h in enumerate(_selected, start=1):
            slot = agg.setdefault(h["code"], {"name": h["name"], "members": []})
            slot["members"].append({
                "etf_code": etf_code, "etf_name": info["name"], "operator": info["operator"],
                "rank": rank, "weight": h["weight"],
                "etf_total_domestic": _total_domestic, "etf_selected_sum_pct": _selected_sum_pct,
            })
    ranked = []
    for code, info in agg.items():
        members = info["members"]
        cnt = len(members)
        if cnt < min_overlap:
            continue
        ranks = [m["rank"] for m in members]
        weights = [m["weight"] for m in members if m["weight"] is not None]
        ranked.append({"code": code, "name": info["name"], "count": cnt,
                       "best_rank": min(ranks), "avg_rank": round(sum(ranks) / len(ranks), 1),
                       "avg_weight": round(sum(weights) / len(weights), 2) if weights else None,
                       "max_weight": round(max(weights), 2) if weights else None,
                       "members": members})
    ranked.sort(key=lambda r: (-r["count"], r["code"]))
    ranked = ranked[:overlap_n]
    overlap_kospi, overlap_kosdaq = [], []
    for idx, r in enumerate(ranked):
        try:
            px, mkt_name = _price_and_market(token, key, secret, r["code"])
        except Exception:
            px, mkt_name = None, None
        fa = oa = None
        if px:
            try:
                f, o = _investor_est(token, key, secret, r["code"], distinguish_fail=False)
                fa, oa = round(f * px / 1e8, 1), round(o * px / 1e8, 1)
            except Exception:
                fa = oa = None
        r["px"], r["foreign_eok"], r["inst_eok"] = px, fa, oa
        (overlap_kosdaq if mkt_name == "코스닥" else overlap_kospi).append(r)
        if idx < len(ranked) - 1:
            time.sleep(0.1)
    return {"etfs": raw.get("etfs") or [], "overlap_kospi": overlap_kospi, "overlap_kosdaq": overlap_kosdaq,
            "etf_diag": raw.get("etf_diag") or [], "excluded_no_weight": excluded_no_weight,
            "etf_count": len(raw.get("etfs") or []), "excluded_count": len(excluded_no_weight),
            "top_n": top_n}


def etf_overlap_scan(token, key, secret, etf_n=30, top_n=10, min_overlap=2, overlap_n=30):
    """편의 함수 — etf_raw_scan + etf_overlap_aggregate를 한 번에 수행(대시보드처럼 '분석 범위'를
    바꿔가며 보는 인터랙션이 필요 없는 PC 감시 루프·실전속보 스냅샷용). 대시보드는 이 둘을
    분리해서 직접 호출해, 분석 범위를 바꿀 때마다 ETF 구성종목 수집을 반복하지 않게 함."""
    raw = etf_raw_scan(token, key, secret, etf_n=etf_n)
    return etf_overlap_aggregate(raw, token, key, secret, top_n=top_n,
                                  min_overlap=min_overlap, overlap_n=overlap_n)


def _vol_ratio_5d(token, key, secret, code):
    """[V22.7] 오늘 거래량 / 최근 5거래일(전일까지) 평균 거래량 배수. (오늘vol, 5일평균, 배수) or None."""
    try:
        r = requests.get(f"{KIS_BASE}/uapi/domestic-stock/v1/quotations/inquire-daily-price",
                         headers={"authorization": f"Bearer {token}", "appkey": key,
                                  "appsecret": secret, "tr_id": "FHKST01010400"},
                         params={"fid_cond_mrkt_div_code": "J", "fid_input_iscd": code,
                                 "fid_period_div_code": "D", "fid_org_adj_prc": "1"}, timeout=6)
        rows = [x for x in (r.json().get("output", []) or []) if isinstance(x, dict)]
        vols = [_to_int(x.get("acml_vol")) for x in rows]      # 최신순(오늘=[0])
        if len(vols) >= 6 and vols[0]:
            _avg5 = sum(vols[1:6]) / 5.0                        # 전일부터 5거래일 평균
            if _avg5 > 0:
                return vols[0], _avg5, vols[0] / _avg5
    except Exception:
        pass
    return None


def check_vol_surge(token, key, secret, now_kst, state, token_tg, chat_id, sev=1):
    """[V22.7] 거래량 급증 서치(마감권 15:00~15:25, 당일 1회) — 거래대금 상위 중
    '오늘 거래량 > 5일평균 2배' 종목을 거래대금 순위와 함께 알림. 관심종목 발굴용(매수 아님)."""
    m = now_kst.hour * 60 + now_kst.minute
    if not ((15 * 60) <= m <= (15 * 60 + 25)):
        return
    today = now_kst.strftime("%Y%m%d")
    if state.get("volsurge_day") == today:
        return
    hits = []
    for _i, s in enumerate(_volume_rank(token, key, secret, top=40), start=1):
        if any(k in str(s["name"]) for k in _EARLY_ETF_KW):
            continue
        _vr = _vol_ratio_5d(token, key, secret, s["code"])
        if not _vr:
            continue
        _tv, _avg5, _mult = _vr
        if _mult >= 2.0:                                    # 오늘 거래량이 5일평균의 2배+
            hits.append((_mult, f"• {s['name']} {s['chg']:+.1f}% · 거래량 {_mult:.1f}배(5일평균) · "
                                f"거래대금 {s['turnover']/1e8:,.0f}억(거래대금 {_i}위)"))
        if len(hits) >= 15:
            break
    if hits:
        hits.sort(reverse=True)                             # 급증 배수 큰 순
        _body = "\n".join(h[1] for h in hits[:12])
        if send_telegram(token_tg, chat_id,
                         f"{SIG_WATCH}\n📊 [거래량 급증 서치] 오늘 거래량 > 5일평균 2배 + 거래대금 상위\n"
                         f"{_body}\n※ 관심종목 후보 — 개장 후/익일 수급·차트 확인(매수 아님)"):
            state["volsurge_day"] = today
        print(f"[거래량급증] {len(hits)}종 발송")
    else:
        state["volsurge_day"] = today
        print("[거래량급증] 해당 종목 없음")


# [V26.21] 진단 전용(텔레그램 미발송, 필터·점수 로직 변경 없음) — 2026-09-14 KRX가 자체 애프터마켓
# (16:00~20:00 실시간 체결, 기존 16~18시 시간외단일가 폐지)을 열면서 NXT와 밤 시간 유동성을 양분하게
# 됨. 대체종배가 쓰는 "KRX 당일 누적거래량"(_price_turnover_vol mrkt="J")을 18~19시대에 조회하면
# 이 KRX 애프터마켓 거래량까지 이미 합산돼서 커져있을 수 있음(그러면 "NXT거래량/KRX거래량" 비율의
# 분모가 저녁 내내 같이 커져서 1.0 기준을 넘기 더 어려워짐) — 외부 AI 교차검증에서 지적받고
# 사실관계(KRX 애프터마켓 동시 개장)는 확인했으나, 우리 KIS API 응답이 실제로 이걸 포함하는지는
# 이 샌드박스에 라이브 KIS 접속이 없어 확인 불가. 정규장 마감(15:30) 직후 KRX 애프터마켓이 열리기
# (16:00) 전인 15:31~15:40에 거래대금 상위 100종의 KRX 누적거래량을 1회 스냅샷으로 저장해두고,
# check_nxt_premium_pick이 저녁에 같은 종목을 다시 조회할 때 이 값과 비교해 증가분을 콘솔에만
# 로그로 남김 — 사용자가 실제 PC에서 증가분을 직접 확인한 뒤 분모 계산 방식을 고칠지 판단하기 위함.
_KRX_VOL_SNAP_START, _KRX_VOL_SNAP_END = 15 * 60 + 31, 15 * 60 + 40
KRX_VOL_SNAPSHOT_FILE = os.path.join(BASE, "krx_vol_snapshot.json")


def check_krx_vol_snapshot(token, key, secret, now_kst, state):
    """[V26.21] 진단용 — 정규장 마감 직후(15:31~15:40, KRX 애프터마켓 개장 전) 거래대금 상위
    100종의 KRX 누적거래량을 날짜별로 1회 저장. 텔레그램 발송 없음, 당일 1회."""
    m = now_kst.hour * 60 + now_kst.minute
    if not (_KRX_VOL_SNAP_START <= m <= _KRX_VOL_SNAP_END):
        return
    today = now_kst.strftime("%Y%m%d")
    if state.get("krx_vol_snap_day") == today:
        return
    snap = {}
    for s in _volume_rank(token, key, secret, top=100):
        _, _, _, vol = _price_turnover_vol(token, key, secret, s["code"], mrkt="J")
        if vol:
            snap[s["code"]] = vol
    state["krx_vol_snap_day"] = today
    if snap:
        _atomic_write_json(KRX_VOL_SNAPSHOT_FILE, {"date": today, "vols": snap})
        print(f"[진단-KRX애프터영향] 정규장마감 직후 KRX 누적거래량 스냅샷 {len(snap)}종 저장")


def _krx_vol_snapshot_read():
    try:
        with open(KRX_VOL_SNAPSHOT_FILE, encoding="utf-8") as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except Exception:
        return {}


# [7.140] 사용자 요청 — "전일 거래량이 1,709,078인데 현재 09:24 기준 151,847, 전일 대비
# 오늘 시간기준으로 비교하고 싶다". KIS API는 '오늘' 분봉만 제공하고(_prev_3min_high가 쓰는
# inquire-time-itemchartprice는 당일 전용) 과거 날짜의 분 단위 누적거래량을 사후 조회할 방법이
# 없음 — 그래서 check_krx_vol_snapshot(V26.21, 장마감 직후 1회)과 같은 패턴으로, 앞으로
# 직접 쌓아가는 방식을 택함(오늘 기록분은 내일부터 비교 대상이 됨). 사용자가 선택한 범위
# ("시스템이 감시하는 종목만")에 맞춰, 다른 상시 스캐너와 동일한 모집단(_lineup_plus_turnover,
# 라인업+거래대금상위 top40)을 5분 간격으로 기록 — 매 60초 사이클마다 전부 재조회하면 API
# 호출이 과도해져 5분 버킷당 1회로 제한.
_VOL_SNAP_BUCKET_MIN = 5
_VOL_SNAP_WINDOW = (9 * 60, 15 * 60 + 30)        # 정규장(09:00~15:30)만
_INTRADAY_VOL_LOG_KEEP_DAYS = 10                 # 최근 10거래일치만 보관(용량 관리)
INTRADAY_VOL_LOG_FILE = os.path.join(BASE, "intraday_vol_log.json")


def _intraday_vol_log_read():
    try:
        with open(INTRADAY_VOL_LOG_FILE, encoding="utf-8") as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except Exception:
        return {}


def check_intraday_vol_snapshot(token, key, secret, now_kst, state, lineup):
    """[7.140] 정규장(09:00~15:30) 동안 5분 간격으로 감시 종목(라인업+거래대금상위 top40)의
    누적거래량을 날짜·시각별로 기록 — '전일 동시각 대비 거래량 비율'을 나중에 계산할 수 있게
    함(_vol_same_time_ratio). 텔레그램 발송 없음."""
    m = now_kst.hour * 60 + now_kst.minute
    if not (_VOL_SNAP_WINDOW[0] <= m <= _VOL_SNAP_WINDOW[1]):
        return
    if m % _VOL_SNAP_BUCKET_MIN != 0:
        return
    today = now_kst.strftime("%Y-%m-%d")
    bucket = now_kst.strftime("%H:%M")
    _marker = f"{today} {bucket}"
    if state.get("vol_snap_bucket") == _marker:
        return                                   # 이미 이 버킷 기록함(같은 분 중복 사이클 방지)
    state["vol_snap_bucket"] = _marker
    codes = _lineup_plus_turnover(token, key, secret, lineup, top=40)
    snap = {}
    for code, _name in codes:
        _, _, _, vol = _price_turnover_vol(token, key, secret, code, mrkt="J")
        if vol:
            snap[code] = vol
    if not snap:
        return
    log = _intraday_vol_log_read()
    log.setdefault(today, {})[bucket] = snap
    for d in sorted(log)[:-_INTRADAY_VOL_LOG_KEEP_DAYS]:
        del log[d]
    _atomic_write_json(INTRADAY_VOL_LOG_FILE, log)


def _vol_same_time_ratio(log, code, now_kst, today_vol):
    """'오늘 지금까지의 누적거래량'(today_vol, 호출부가 이미 조회한 값을 받음 — 중복 API 호출
    방지)을 '가장 최근 기록된 거래일의 같은 시각(이하 가장 가까운 버킷)까지의 누적거래량'과
    비교. 기록이 없으면(이 종목을 처음 지켜보는 경우·기록 시작 당일 등) 지어내지 않고 None.
    반환: {"ratio_pct", "prev_day", "prev_bucket", "prev_vol"} 또는 None."""
    if not log or not today_vol:
        return None
    today = now_kst.strftime("%Y-%m-%d")
    bucket = now_kst.strftime("%H:%M")
    prev_days = sorted(d for d in log if d < today)
    if not prev_days:
        return None
    prev_day = prev_days[-1]
    day_log = log.get(prev_day) or {}
    candidates = sorted(b for b in day_log if b <= bucket)
    if not candidates:
        return None
    prev_bucket = candidates[-1]
    prev_vol = (day_log.get(prev_bucket) or {}).get(code)
    if not prev_vol:
        return None
    return {"ratio_pct": round(today_vol / prev_vol * 100), "prev_day": prev_day,
            "prev_bucket": prev_bucket, "prev_vol": prev_vol}


def _daily_setup(token, key, secret, code, px):
    """일봉 셋업 — inquire-daily-price 최근 30일. ma5/ma20/이격/기준선(26)/돌파·근접/5일선위/20일평균거래대금."""
    try:
        r = requests.get(f"{KIS_BASE}/uapi/domestic-stock/v1/quotations/inquire-daily-price",
                         headers={"authorization": f"Bearer {token}", "appkey": key,
                                  "appsecret": secret, "tr_id": "FHKST01010400"},
                         params={"fid_cond_mrkt_div_code": "J", "fid_input_iscd": code,
                                 "fid_period_div_code": "D", "fid_org_adj_prc": "1"}, timeout=6)
        rows = [x for x in (r.json().get("output", []) or []) if isinstance(x, dict)]
        if len(rows) < 26:
            return None
        clpr = [_to_int(x.get("stck_clpr")) for x in rows]     # 최신순
        hgpr = [_to_int(x.get("stck_hgpr")) for x in rows]
        lwpr = [_to_int(x.get("stck_lwpr")) for x in rows]
        vol = [_to_int(x.get("acml_vol")) for x in rows]
        if not all(clpr[:26]):
            return None
        ma5 = sum(clpr[:5]) / 5.0
        ma20 = sum(clpr[:20]) / 20.0
        kijun = ((max(hgpr[:26]) + min(lwpr[:26])) / 2.0) if (all(hgpr[:26]) and all(lwpr[:26])) else 0
        prevc = clpr[1] if len(clpr) >= 2 else px
        _turns = [clpr[i] * vol[i] for i in range(1, min(21, len(clpr))) if clpr[i] and vol[i]]
        turnavg = (sum(_turns) / len(_turns)) if _turns else 0
        _hi20 = max([h for h in hgpr[1:21] if h]) if any(hgpr[1:21]) else 0   # 전고점(오늘 제외 최근20일 최고가)
        return {"ma5": ma5, "ma20": ma20,
                "disp": ((px / ma20 - 1) * 100) if ma20 else 0,
                "above5": bool(ma5 and px >= ma5),
                "kij_cross": bool(kijun and prevc < kijun <= px),
                "kij_near": bool(kijun and abs(px / kijun - 1) <= 0.02),
                "turnavg": turnavg, "hi20": _hi20,
                "prevlow": (lwpr[1] if len(lwpr) >= 2 and lwpr[1] else 0)}   # 전일 저점(익일 무효화 기준)
    except Exception:
        return None


def _big_trend_tag(token, key, secret, code, px):
    """[V23.7] MTF 큰추세 필터(방식B) — 일봉 정배열로 큰 방향 판정, 진입신호에 태그.
    큰 봉(추세)이 방향, 작은 봉이 타점 — 신호 떠도 큰추세 하락이면 '역방향 주의'로 걸러줌. 실패 시 ''."""
    try:
        ds = _daily_setup(token, key, secret, code, px)
        if not ds:
            return ""
        _ma5, _ma20 = ds.get("ma5"), ds.get("ma20")
        if not (_ma5 and _ma20):
            return ""
        if px > _ma5 > _ma20:
            return "\n📈 큰추세(일봉): 상승 ✅ (진입 방향 일치 — 큰 봉이 허락)"
        if px < _ma5 < _ma20:
            return "\n📉 큰추세(일봉): 하락 ⚠️ (역방향 진입 — 속임수 주의·보류 권장)"
        return "\n➖ 큰추세(일봉): 횡보 (방향 불명확 — 신중)"
    except Exception:
        return ""


def _weekly_volatility(token, key, secret, code):
    """[V25.0] 이번주(최근 5거래일) 변동성 — 주간 레인지%·5일 수익률·최신 종가.
    변동성 = (5일 최고가 − 5일 최저가) / 5일 최저가 × 100. 실패 시 None."""
    try:
        r = requests.get(f"{KIS_BASE}/uapi/domestic-stock/v1/quotations/inquire-daily-price",
                         headers={"authorization": f"Bearer {token}", "appkey": key,
                                  "appsecret": secret, "tr_id": "FHKST01010400"},
                         params={"fid_cond_mrkt_div_code": "J", "fid_input_iscd": code,
                                 "fid_period_div_code": "D", "fid_org_adj_prc": "1"}, timeout=6)
        rows = [x for x in (r.json().get("output", []) or []) if isinstance(x, dict)][:5]
        if len(rows) < 3:
            return None
        highs = [_to_int(x.get("stck_hgpr")) for x in rows]
        lows = [_to_int(x.get("stck_lwpr")) for x in rows]
        clos = [_to_int(x.get("stck_clpr")) for x in rows]
        if not (all(highs) and all(lows) and all(clos)):
            return None
        hi, lo = max(highs), min(lows)
        vol_pct = ((hi - lo) / lo * 100) if lo else 0
        ret5 = ((clos[0] / clos[-1] - 1) * 100) if clos[-1] else 0   # 최신순: [0]=오늘 [-1]=주초
        return {"vol": vol_pct, "ret5": ret5, "close": clos[0], "hi": hi, "lo": lo}
    except Exception:
        return None


def _volatility_scan(token, key, secret, gemini_key=None, top_n=8):
    """[V25.0] 주간 변동성 상위 스캐너(래리 윌리엄스式 물색). 거래대금 상위 유니버스에서
    이번주 변동성 큰 종목을 랭킹 → 재료/선반영/수급/눌림 필터 태그 첨부.
    ★매수신호 아님 — '관찰 후보 리스트'. 진입은 필터 통과분만.★ 반환: 텔레그램 텍스트."""
    cands = []
    _budget = 0
    for s in _volume_rank(token, key, secret, top=40):
        cd, nm, px, chg = s["code"], s["name"], s["px"], s["chg"]
        if not px or any(k in str(nm) for k in _EARLY_ETF_KW):
            continue
        _budget += 1
        if _budget > 32:
            break
        wv = _weekly_volatility(token, key, secret, cd)
        if not wv:
            continue
        cands.append({"code": cd, "name": nm, "px": px, "chg": chg, **wv})
    if not cands:
        return "📊 주간 변동성 스캐너 — 후보 없음(데이터 조회 실패/휴장)."
    cands.sort(key=lambda c: c["vol"], reverse=True)
    lines = ["📊 주간 변동성 상위 (래리 윌리엄스式 물색 · 이번주 5일 레인지)",
             "⚠️ 매수신호 아님 — 관찰 후보. 재료·수급·눌림 필터 통과분만 진입.", ""]
    for i, c in enumerate(cands[:top_n], 1):
        ds = _daily_setup(token, key, secret, c["code"], c["px"])
        disp = ds["disp"] if ds else None
        # [V25.2] 재료(키워드) 태그 제거 — 오탐 많음(삼성전기 '악재' 등). 대신 신뢰도 높은 수급 표시.
        #   재료 확인은 --stock / 저녁브리핑 팩트체크(검색 grounding)가 정확.
        _sup = ""
        try:
            # [실전투자 점검] distinguish_fail=True 없이는 조회실패도 (0,0)이라 아래 None 체크가
            # 죽은 코드였음 — 실패가 "수급 0억✅"로 잘못 표시되던 문제.
            _f, _o = _investor_est(token, key, secret, c["code"], distinguish_fail=True)
            if _f is not None and _o is not None:
                _net = (_f + _o) * c["px"] / 1e8
                _sup = f" · 수급 {_net:+.0f}억" + ("✅" if _net >= 0 else "⚠️")
        except Exception:
            pass
        if c["ret5"] >= 15 or (disp is not None and disp >= DISP_BLOCK):
            _pre = " ⚠️선반영(이미급등·추격주의)"
        elif disp is not None and 0 <= disp <= 4:
            _pre = " 🟢눌림권(진입 여지)"
        else:
            _pre = ""
        lines.append(f"{i}. {c['name']}({c['code']}) {c['px']:,}({c['chg']:+.1f}%)")
        lines.append(f"   변동성 {c['vol']:.0f}% · 주간 {c['ret5']:+.0f}%"
                     + (f" · 20MA이격 {disp:+.0f}%" if disp is not None else "")
                     + f"{_sup}{_pre}")
    lines.append("\n※ 변동성=물색만. 재료는 --stock/저녁브리핑 팩트체크로 확인 · 선반영 회피 · 눌림 타점 필수")
    return "\n".join(lines)


MY_WATCH_FILE = os.path.join(BASE, "my_watch.json")


def _read_my_watch():
    """내 관심종목 — my_watch.json({"on":true,"stocks":[{"code","name"}]}). off/없으면 []."""
    try:
        with open(MY_WATCH_FILE, encoding="utf-8-sig") as f:  # utf-8-sig: 메모장 BOM 허용
            d = json.load(f)
        if isinstance(d, dict) and d.get("on") and isinstance(d.get("stocks"), list):
            return d["stocks"]
    except Exception:
        pass
    return []


def check_my_watch(token, key, secret, now_kst, state, token_tg, chat_id):
    """[V23.8] 내 관심종목 타점 검색기 — my_watch.json 종목을 장중 실시간 감시.
    큰추세(일봉 정배열) 상승 + ①모멘텀(거래량 급증·양전) or ②5일선 눌림반등이면 타점 알림. 종목별 30분 쿨다운.
    감시창: 정규장 09:00~15:30 + NXT 야간 18:00~20:00(넥스트레이드 실시간가)."""
    m = now_kst.hour * 60 + now_kst.minute
    _reg = (9 * 60) <= m <= (15 * 60 + 30)
    _nxt = (18 * 60) <= m <= (20 * 60)
    if not (_reg or _nxt):
        return
    _mrkt = "NX" if _nxt else "J"                        # NXT는 넥스트레이드 실시간가
    stocks = _read_my_watch()
    if not stocks:
        return
    today = now_kst.strftime("%Y%m%d")
    mw = state.get("my_watch_ts", {})
    if mw.get("_day") != today:
        mw = {"_day": today}
    # [7.117] 사용자 요청("실시간 수급추정치... 특정 종목으로 할수 있게") — 지금까지 check_my_watch는
    # 가격·거래량·이평선만 보고 수급(외국인/기관 순매수 추정)은 전혀 안 봤음. my_watch.json 종목은
    # "check_my_watch가 담당"(위 주석들 참고)이라 다른 스캐너(check_supply_turn 등)에서 아예
    # 제외돼 있었는데, 정작 그 담당 함수엔 수급 로직이 없어서 "내가 직접 지정한 종목"만 수급 전환
    # 알림을 영영 못 받는 빈틈이었음. check_supply_turn(시장 라인업용)의 수급 전환 감지를
    # _supply_turn_check_one으로 분리해 여기서도 그대로 재사용(새 로직 없음 — 이미 실전 검증된
    # 완충대·연속확인 로직 그대로). _investor_est(장중 추정치)는 NXT 야간엔 의미 없는 값(브로커가
    # 장중에만 입력)이라 정규장(_reg)에서만 돌림.
    _sp_prev = state.get("supply_prev", {})
    _sp_sent = state.get("supply_turn_sent", {})
    _sp_pend = state.get("supply_pending", {})
    if _sp_prev.get("_day") != today: _sp_prev = {"_day": today}
    if _sp_sent.get("_day") != today: _sp_sent = {"_day": today}
    if _sp_pend.get("_day") != today: _sp_pend = {"_day": today}
    for s in stocks:
        code = str(s.get("code", "")).zfill(6); name = s.get("name", code)
        if not (code.isdigit() and len(code) == 6):
            continue
        px, chg, turn = _price_and_turnover(token, key, secret, code, mrkt=_mrkt)
        if not px:
            continue
        if _reg:
            try:
                _supply_turn_check_one(code, name, px, chg, token, key, secret, now_kst,
                                       _sp_prev, _sp_sent, _sp_pend, token_tg, chat_id)
            except Exception as _ste:
                print(f"[내관심타점] {name} 수급 전환 체크 오류: {_ste}")
        ds = _daily_setup(token, key, secret, code, px)
        if not ds:
            continue
        _ma5, _ma20 = ds.get("ma5"), ds.get("ma20")
        _up = bool(_ma5 and _ma20 and px > _ma5 > _ma20)         # 큰추세 상승(정배열)
        _vr = _vol_ratio_5d(token, key, secret, code)
        _mult = _vr[2] if _vr else 0
        # [V25.4] 🚀 돌파 확인 알림 — 20일 전고 돌파 + 거래량 2배↑(가짜돌파 필터). 별도 쿨다운(60분).
        #   ※ 진짜 돌파 조건: 전고 위 + 거래량 동반. 장중 잠깐 찍는 속임수 걸러내려 배수 게이트.
        _bk = code + "_brk"
        _rhigh = _recent_high(token, key, secret, code, days=20, exclude_today=True)  # 직전 20일 전고(오늘 제외)
        # [V25.65] 돌파 계열 4개 함수 중복알림 방지 — 같은 종목을 오늘 다른 함수가 먼저 잡았으면 스킵
        if (_rhigh and px >= _rhigh and _mult >= 2.0
                and (int(now_kst.timestamp()) - int(mw.get(_bk, 0))) >= 60 * 60
                and _claim_daily_signal(state, "breakout", code, now_kst)):
            _bstop = int(_rhigh * 0.98); _bt1 = int(px * 1.05)
            _sess_b = "NXT 야간 실시간" if _nxt else "정규장"
            if send_telegram(token_tg, chat_id,
                             f"{SIG_BUY}\n🚀 [돌파 확인·{_sess_b}] {name} — 20일 전고 돌파!\n"
                             f"현재 {px:,}({(chg or 0):+.1f}%) · 전고 {_rhigh:,} 상향 · 거래량 {_mult:.1f}배 동반\n"
                             f"진입 {px:,} · 손절 {_bstop:,}(전고 아래 −2%) · 익절 {_bt1:,}(+5%)\n"
                             f"⚠️ 종가로 돌파 굳는지 확인 · 눌림 없이 급하면 소액 · 거래량 빠지면 속임수 주의"):
                mw[_bk] = int(now_kst.timestamp())
                print(f"[돌파확인] {name} {px:,} 전고 {_rhigh:,} 돌파(거래량 {_mult:.1f}배)")
        if (int(now_kst.timestamp()) - int(mw.get(code, 0))) < 120 * 60:  # [V25.15] 쿨다운 30→120분(같은 종목 반복 발송 방지)
            continue
        if not _up:
            continue                                              # 큰추세 하락/횡보 = 타점 아님(역추세 회피)
        # [V25.15] 눌림도 '반등 확인'(저가 5일선 터치 후 현재가 회복)일 때만 — 5일선 근처 하루종일 맴돌 때
        #   반복 발송(SK하이닉스 등)하던 문제 해결. 시장 눌림 스캐너와 동일 기준.
        _pf = _price_full(token, key, secret, code)
        _low = _pf[4] if _pf else None
        _sig = None
        if (chg or 0) > 0 and _mult >= 1.5:
            _sig = ("🎯 모멘텀 타점", f"큰추세 상승 + 오늘 {(chg or 0):+.1f}% + 거래량 {_mult:.1f}배 급증 → 상승 초입")
        elif (_ma5 and _low and _low <= _ma5 * 1.005 and px >= _ma5 * 0.998
                and px > _low * 1.002 and (chg or 0) >= -1.0):
            _sig = ("🎯 눌림 반등", f"큰추세 상승 · 저가 {int(_low):,}(5일선 터치) → 현재 5일선 회복 · 반등 확인")
        # [V25.65] 눌림·반등 계열 5개 함수 중복알림 방지 — 같은 종목을 오늘 다른 함수가 먼저 잡았으면 스킵
        if _sig and _claim_daily_signal(state, "pullback", code, now_kst):
            _stop = int(px * 0.98); _t1 = int(px * 1.03)
            _sess = "NXT 야간 실시간" if _nxt else "정규장"
            if send_telegram(token_tg, chat_id,
                             f"{SIG_BUY}\n👁️ [내 관심종목 타점·{_sess}] {name} — {_sig[0]}\n"
                             f"{_sig[1]}\n현재 {px:,}({(chg or 0):+.1f}%) · 거래대금 {(turn or 0)/1e8:,.0f}억\n"
                             f"진입 {px:,} · 손절 {_stop:,}(−2%) · 익절 {_t1:,}(+3%)\n"
                             f"※ 니가 지정한 관심종목 타점 · 개장 후 수급 확인 · -2% 손절"):
                mw[code] = int(now_kst.timestamp())
                print(f"[내관심타점] {name} — {_sig[0]}")
    state["my_watch_ts"] = mw
    state["supply_prev"] = _sp_prev
    state["supply_turn_sent"] = _sp_sent
    state["supply_pending"] = _sp_pend


HOLDINGS_FILE = os.path.join(BASE, "my_holdings.json")


def _read_holdings():
    """보유종목 — my_holdings.json({"on":true,"stocks":[{code,name,avg,qty,stop?,target?}]}). off/없으면 []."""
    try:
        with open(HOLDINGS_FILE, encoding="utf-8-sig") as f:
            d = json.load(f)
        if isinstance(d, dict) and d.get("on") and isinstance(d.get("stocks"), list):
            return d["stocks"]
    except Exception as _e:
        # [실전투자 안전장치] 예전엔 여기서 그냥 조용히 []을 반환 — 메모장으로 손절값 고치다
        # JSON 문법을 깨뜨리면 손절/익절 감시 전체가 '아무 표시도 없이' 영구히 꺼져버렸음.
        print(f"[보유종목 진단] my_holdings.json 파싱 실패: {type(_e).__name__}: {_e}")
    return []


def _holdings_health_check(now_kst, state, token_tg, chat_id):
    """[실전투자 안전장치] my_holdings.json이 '의도적으로 off/빈 상태'가 아니라 문법 깨짐 등으로
    조용히 감시 불능이 된 경우를 매일 1회(장 시작 무렵) 잡아내 텔레그램으로 경고. off:false를
    사용자가 일부러 껐을 수도 있어 그건 경고하지 않고, 파싱 자체가 실패할 때만 경고."""
    today = now_kst.strftime("%Y%m%d")
    if state.get("holdings_health_day") == today:
        return
    m = now_kst.hour * 60 + now_kst.minute
    if not ((8 * 60 + 30) <= m <= (9 * 60 + 30)):        # 장 시작 무렵 하루 1회면 충분
        return
    state["holdings_health_day"] = today                 # 결과 무관 오늘은 1회만 시도
    if not os.path.exists(HOLDINGS_FILE):
        return                                            # 파일 자체가 없으면 애초에 미사용(정상)
    try:
        with open(HOLDINGS_FILE, encoding="utf-8-sig") as f:
            _raw = f.read()
        json.loads(_raw)                                  # 파싱만 검증(스키마는 _read_holdings 몫)
    except Exception as _e:
        send_telegram(token_tg, chat_id,
                      f"{SIG_CAUTION}\n⚠️ [보유관리] my_holdings.json 파싱 실패({type(_e).__name__}) — "
                      "손절/익절 자동감시가 전체적으로 꺼져 있을 수 있습니다. 파일 문법을 확인하세요.")
        print(f"[보유종목 진단] 일일 헬스체크 실패 경보 발송: {_e}")


def _holding_judge(token, key, secret, code, px, prev_close, ret=None, stop=None):
    """[V25.21] 보유종목 오버나이트 홀딩 판정 — 4요인(재료질·수급·선반영·밤사이등락)으로
    '9시까지 보유 vs 지금 매도'. 반환: 텔레그램 1줄 판정 텍스트.
    [피드백 반영] ret(매수평균 대비 수익률)·stop(손절 기준)을 넘기면, 이미 손절선을
    이탈한 상태에서 "재료 좋으니 9시까지 보유"라고 결론 내던 모순을 막는다 — 같은 시각에
    '홀딩 판정: 보유하라'와 '손절 알림: 정리하라'가 동시에 발송돼 사용자가 혼란스러워하던 문제
    (예: 알테오젠 -5.2%인데 홀딩판정은 '9시까지 보유'). 손절선 이탈 시엔 재료가 아무리 좋아도
    손절 원칙(칼손절·존버 금지)이 최우선이라는 걸 결론에 명시한다."""
    _ng, _nbad = _news_grade(code)
    _strong = _ng in ("S", "A")
    _sup_pos = None
    try:
        # [실전투자 점검] distinguish_fail=True 없이는 조회실패도 (0,0)이라 이 None 체크가 죽은
        # 코드였음 — API 실패가 "수급 확인됨(0>=0 True)·✅유입"으로 잘못 표시되던 문제
        # (보유 판정에 쓰이는 함수라 거짓 안심 표시는 특히 위험).
        _f, _o = _investor_est(token, key, secret, code, distinguish_fail=True)
        if _f is not None and _o is not None:
            _sup_pos = (_f + _o) >= 0
    except Exception:
        pass
    _g = ((px / prev_close - 1) * 100) if prev_close else 0
    _reflected = _g >= 3.0
    _nxt_weak = _g <= -2.0                                 # [V25.46] NXT 밤사이 명확한 약세(-2%↓). 8시 NXT는 얇아 노이즈 고려해 보수적
    # [V25.46] 완화 — '재료 A급 아님' 단독으로는 매도 판정 안 함(삼성전기式: 기존 계약 있어도 신규없어 none 분류될 수 있음).
    #   매도 검토 = ①선반영(밤 +3%↑) ②수급 이탈 ③(재료 약함 AND NXT 약세) 中 하나. 그 외 재료약함은 '9시 수급 확인 후 판단'.
    _why = []; _sell = False
    if _reflected:
        _sell = True; _why.append(f"밤사이 +{_g:.1f}%(선반영)")
    if _sup_pos is False:
        _sell = True; _why.append("수급 이탈")
    if (not _strong) and _nxt_weak:
        _sell = True; _why.append(f"신규재료 없음+NXT약세({_g:+.1f}%)")
    if _sell:
        _verdict = "🔴 지금(8시 NXT) 매도 검토 (" + "·".join(_why) + ")"
    elif _strong:
        _verdict = "🟢 9시까지 보유 (A급재료+수급+선반영無 → 9시 갭·장중 여력)"
    else:
        _verdict = ("🟡 신규재료 없음 — 9시 첫 5~10분 수급 확인 후 판단 "
                    "(NXT 지지·수급 유입 중이면 성급한 8시 매도 금지 · 기존 계약/재료 있으면 유지)")
    # [피드백 반영] 이 함수는 원래 '밤사이 등락'만 보고 판단해서, 매수평균 대비 이미 손절선을
    # 넘긴 종목에도 "재료 좋으니 9시까지 보유"라고 결론 내는 모순이 있었다(같은 시각에 별도
    # 발송되는 손절 알림과 정면 충돌). 손절선 이탈이 확인되면 재료 판단과 무관하게 결론을 덮어쓴다.
    if ret is not None and stop is not None and ret <= stop:
        _verdict = (f"🔴 단, 이미 손절선({stop:+.0f}%) 이탈(수익률 {ret:+.1f}%) — "
                     "재료·수급이 좋아도 손절 원칙이 우선(존버 금지). 위 판단은 '재진입 시점' 참고용으로만.")
    _supmark = "✅유입" if _sup_pos else ("⚠️이탈" if _sup_pos is False else "미확인")
    return f"재료:{_ng or '없음'} · 수급:{_supmark} · 밤사이:{_g:+.1f}%(선반영 {'예' if _reflected else '아니오'})\n→ {_verdict}"


def check_holdings(token, key, secret, now_kst, state, token_tg, chat_id):
    """[V25.20] 보유종목 관리 알림 — my_holdings.json의 매수평균 대비 손절/익절 감시.
    수익률 ≤ 손절%(기본-2) → 🔴손절 / ≥ 익절%(기본+3) → 🟢익절 / 손절 근접(-1.5%) → ⚠️경고.
    감시창: 정규장 09:00~15:30 + NXT 프리(08:00~08:50)·애프터(16:00~20:00). 종목·상태별 60분 쿨다운."""
    m = now_kst.hour * 60 + now_kst.minute
    _reg = (9 * 60) <= m <= (15 * 60 + 30)
    _pre = (8 * 60) <= m <= (8 * 60 + 50)
    _aft = (16 * 60) <= m <= (20 * 60)
    if not (_reg or _pre or _aft):
        return
    _mrkt = "J" if _reg else "NX"
    _holdings_health_check(now_kst, state, token_tg, chat_id)
    hold = _read_holdings()
    if not hold:
        return
    today = now_kst.strftime("%Y%m%d")
    hs = state.get("holdings_sent", {})
    if hs.get("_day") != today:
        hs = {"_day": today}
    # [실전투자 안전장치] 시세 조회 실패 시 그냥 continue로 넘어가면 손절·익절 감시가
    # "조용히" 멈춘다 — 사용자는 "알림이 없으니 괜찮다"고 착각할 위험이 커서 가장 위험한 침묵 실패.
    # 종목별 연속 실패를 세다가 임계 넘으면(=수 분간 지속) 딱 1번 "감시 중단 중" 경보를 보낸다(쿨다운 60분).
    _hf = state.get("holdings_fail", {})
    # [V25.58] 버그수정 — 예전엔 NXT거래가능 여부를 _nxt_tradable() 1회 판정으로 캐싱했는데, 그 1회
    # 판정 시점에 하필 시세가 비는 경계(15:30~16:00 등)와 겹치면 오판정이 그대로 하루종일 굳어버려
    # (서산·머큐리가 실제로 54회 연속경보까지 간 사례로 확인) 이번엔 '오늘 NX에서 유효가를 한번이라도
    # 실제로 본 적 있는가'라는 누적 증거 기반으로 바꿈 — 1회 판정에 기대지 않고 계속 자기교정된다.
    _nxt_seen = state.get("holdings_nxt_seen", {})
    if _nxt_seen.get("_day") != today:
        _nxt_seen = {"_day": today}
    # [V26.2] 사용자 재제보 — "서산·머큐리 시세 조회 3회 연속 실패"가 16:04(NXT 애프터 시작 직후)에
    # 다시 발생. 원인: _nxt_seen이 하루 통틀어 1개 키(code)만 썼는데, NXT 프리(8시)와 애프터(16~20시)는
    # 서로 다른 세션이라 각자 개장 직후 호가가 비는 구간이 있음 — 아침에 프리에서 유효가를 한번
    # 봤다는 이유로 저녁 애프터 개장 직후의 '아직 이 세션에서는 못 봄' 상태까지 유예 없이 바로
    # 실패로 세고 있었음(세션 구분 없이 '오늘 한번이라도'로 뭉뚱그린 게 문제). code_세션 키로 분리.
    _sesskey = "pre" if _pre else "aft"
    for s in hold:
        code = str(s.get("code", "")).zfill(6); name = s.get("name", code)
        avg = s.get("avg") or 0
        if not (code.isdigit() and len(code) == 6) or not avg:
            continue
        qty = s.get("qty") or 0
        _stop = float(s.get("stop", -2.0)); _target = float(s.get("target", 3.0))
        try:
            px, chg, _ = _price_and_turnover(token, key, secret, code, mrkt=_mrkt)
        except Exception:
            px = None
        if px and _mrkt == "NX":
            _nxt_seen[f"{code}_{_sesskey}"] = True
        # [실전투자 안전장치] 이번 NXT 세션(프리 또는 애프터, 서로 별개)에서 단 한번도 유효 시세를
        # 못 봤다면 NXT 비거래 종목이거나 세션 개장 직후라 호가가 아직 안 잡히는 경우일 가능성이
        # 높다 — 이건 API 장애가 아니라 정상 상태이므로 실패로 카운트하지 않는다. 반대로 '이번
        # 세션에서 이미 한번 이상 봤는데 갑자기 안 나옴'은 진짜 조회 장애일 확률이 높아 그대로 카운트.
        if not px and _mrkt == "NX" and not _nxt_seen.get(f"{code}_{_sesskey}"):
            continue
        if not px:
            _fe = _hf.get(code, {"n": 0, "warned_ts": 0})
            _fe["n"] = _fe.get("n", 0) + 1
            _now_ts0 = int(now_kst.timestamp())
            if _fe["n"] >= 3 and (_now_ts0 - _fe.get("warned_ts", 0)) > 3600:
                if send_telegram(token_tg, chat_id,
                                 f"{SIG_CAUTION}\n⚠️ [보유관리] {name} 시세 조회 {_fe['n']}회 연속 실패 — "
                                 "손절/익절 자동감시가 안 되고 있습니다. HTS/앱으로 직접 확인하세요."):
                    _fe["warned_ts"] = _now_ts0
                    print(f"[보유관리] {name} 시세조회 연속실패 경보 발송({_fe['n']}회)")
            _hf[code] = _fe
            continue
        if code in _hf:
            del _hf[code]                                 # 성공하면 실패 카운트 리셋
        _ret = (px / avg - 1) * 100
        _pl = int((px - avg) * qty) if qty else 0
        # [V25.21] 8시 프리마켓 오버나이트 홀딩 판정 — 보유 전체에 '9시 보유 vs 8시 매도'(당일 1회/종목)
        if _pre:
            _jk = code + "_judge"
            if hs.get(_jk) != today:
                try:
                    _cl = _daily_closes(token, key, secret, code)
                    _prevc = _cl[sorted(_cl)[-1]] if _cl else avg
                    _jtxt = _holding_judge(token, key, secret, code, px, _prevc, ret=_ret, stop=_stop)
                    send_telegram(token_tg, chat_id,
                                  f"{SIG_WATCH}\n🌅 보유 홀딩 판정(8시) — {name}\n"
                                  f"현재 {px:,}({(chg or 0):+.1f}%) · 평단 {avg:,} · 수익률 {_ret:+.1f}%\n{_jtxt}\n"
                                  f"※ 8시 NXT 하락은 얇아 가짜일 수 있음 — 애매하면 9시 첫10분 저점 확인")
                    hs[_jk] = today
                    print(f"[보유판정] {name} 8시 홀딩판정")
                except Exception as _je:
                    print("보유판정 오류:", _je)
        _kind = None
        if _ret <= _stop:
            _kind = ("🔴 손절선 이탈", f"손절 기준({_stop:+.0f}%) 이탈 — 규칙대로 정리 검토(존버 금지)")
        elif _ret >= _target:
            _kind = ("🟢 익절 도달", f"익절 목표({_target:+.0f}%) 도달 — 분할 익절·이익 확보 검토")
        elif _ret <= _stop + 0.5:
            _kind = ("⚠️ 손절 근접", f"손절선({_stop:+.0f}%) 0.5%p 이내 — 이탈 시 정리 준비")
        if not _kind:
            continue
        # [V25.47] 손절 알림 통합 — 근접·이탈을 '손절' 한 키로 묶어 종목당 스팸(근접2+이탈2=4회) 방지.
        #   단 근접→이탈 '에스컬레이션'은 1회 허용(경고 뒤 실제 이탈은 알려줘야 함). 익절은 별도 키.
        _is_exit = _kind[0].startswith("🔴")
        _fam = "익절" if _kind[0].startswith("🟢") else "손절"
        _ck = f"{code}_{_fam}"
        _now_ts = int(now_kst.timestamp())
        _prev = hs.get(_ck)
        _within = False
        _prev_st = None
        if isinstance(_prev, dict):
            _within = (_now_ts - int(_prev.get("ts", 0))) < 4 * 60 * 60
            _prev_st = _prev.get("st")
        elif isinstance(_prev, (int, float)):                # 구버전 int 호환
            _within = (_now_ts - int(_prev)) < 4 * 60 * 60
        if _within and not (_is_exit and _prev_st == "근접"):   # 쿨다운 중 — 단 근접→이탈 에스컬레이션만 통과
            continue
        _sess = "정규장" if _reg else "NXT 프리(8시)" if _pre else "NXT 애프터"
        if send_telegram(token_tg, chat_id,
                         f"{SIG_CAUTION}\n💼 [보유관리·{_sess}] {name} — {_kind[0]}\n"
                         f"현재 {px:,}({(chg or 0):+.1f}%) · 평단 {avg:,} · 수익률 {_ret:+.1f}%"
                         + (f" · 평가손익 {_pl:+,}원" if qty else "") + "\n"
                         f"{_kind[1]}"):
            hs[_ck] = {"ts": _now_ts, "st": ("이탈" if _is_exit else "근접" if _fam == "손절" else "익절")}
            print(f"[보유관리] {name} {_ret:+.1f}% — {_kind[0]}")
    state["holdings_sent"] = hs
    state["holdings_fail"] = _hf
    state["holdings_nxt_seen"] = _nxt_seen


def _holdings_report(token, key, secret, now_kst, token_tg, chat_id):
    """[V25.21] 보유종목 수동 조회 — 전 보유종목 수익률·평가손익 + 오버나이트 홀딩 판정. --holdings."""
    hold = _read_holdings()
    if not hold:
        send_telegram(token_tg, chat_id, "💼 보유종목 없음 — my_holdings.json 확인(on:true·stocks 등록).")
        return
    m = now_kst.hour * 60 + now_kst.minute
    _mrkt = "J" if ((9 * 60) <= m <= (15 * 60 + 30)) else "NX"
    _lines = ["💼 보유종목 현황·판정"]
    _tot = 0
    for s in hold:
        code = str(s.get("code", "")).zfill(6); name = s.get("name", code); avg = s.get("avg") or 0
        qty = s.get("qty") or 0
        if not avg:
            continue
        try:
            px, chg, _ = _price_and_turnover(token, key, secret, code, mrkt=_mrkt)
        except Exception:
            px = None
        if not px:
            _lines.append(f"\n■ {name} — 시세 조회 실패")
            continue
        _ret = (px / avg - 1) * 100; _pl = int((px - avg) * qty) if qty else 0
        _tot += _pl
        _stop = float(s.get("stop", -2.0))
        try:
            _cl = _daily_closes(token, key, secret, code)
            _prevc = _cl[sorted(_cl)[-1]] if _cl else avg
            _j = _holding_judge(token, key, secret, code, px, _prevc, ret=_ret, stop=_stop)
        except Exception:
            _j = "판정 조회 실패"
        _lines.append(f"\n■ {name} {px:,}({(chg or 0):+.1f}%) · 평단 {avg:,} · {_ret:+.1f}%"
                      + (f" · {_pl:+,}원" if qty else "") + f"\n  {_j}")
    _lines.append(f"\n💰 총 평가손익 {_tot:+,}원")
    send_telegram(token_tg, chat_id, "\n".join(_lines))
    print(f"[보유조회] {len(hold)}종 · 총손익 {_tot:+,}")


def _box_range(token, key, secret, code, days=20):
    """[V25.29] 박스권 범위 — 최근 N일 고가최고(상단)·저가최저(하단)·ma5·ma20. 실패 시 None."""
    try:
        r = requests.get(f"{KIS_BASE}/uapi/domestic-stock/v1/quotations/inquire-daily-price",
                         headers={"authorization": f"Bearer {token}", "appkey": key,
                                  "appsecret": secret, "tr_id": "FHKST01010400"},
                         params={"fid_cond_mrkt_div_code": "J", "fid_input_iscd": code,
                                 "fid_period_div_code": "D", "fid_org_adj_prc": "1"}, timeout=6)
        rows = [x for x in (r.json().get("output", []) or []) if isinstance(x, dict)][:days]
        if len(rows) < 15:
            return None
        highs = [_to_int(x.get("stck_hgpr")) for x in rows]
        lows = [_to_int(x.get("stck_lwpr")) for x in rows]
        clos = [_to_int(x.get("stck_clpr")) for x in rows]
        if not (all(highs) and all(lows) and all(clos)):
            return None
        return {"top": max(highs), "bottom": min(lows),
                "ma5": sum(clos[:5]) / 5.0, "ma20": sum(clos) / len(clos)}
    except Exception:
        return None


def check_range_trade(token, key, secret, now_kst, state, token_tg, chat_id, sev=1, force=False):
    """[V25.29] 레인지(박스) 매매 — 박스장 전용 무기. 횡보 종목이 박스 하단 지지에서 반등하면
    '하단 매수→상단 목표' 알림. 추세장 종목은 배제(ma5≈ma20 횡보만). 09:05~15:20, 리스크오프 억제, 종목별 당일1회.
    force=True: 시간창·쿨다운·당일락 무시(수동 테스트, --range)."""
    m = now_kst.hour * 60 + now_kst.minute
    if not force and (not ((9 * 60 + 5) <= m <= (15 * 60 + 20)) or sev == 2):
        return
    today = now_kst.strftime("%Y%m%d")
    sent = state.get("range_sent", {})
    if force:
        sent = {"_day": today}                        # 강제: 당일락 무시하고 새로 스캔
    elif sent.get("_day") != today:
        sent = {"_day": today}
    _budget = 0
    for s in _volume_rank(token, key, secret, top=40):
        cd, nm, px, chg, turn = s["code"], s["name"], s["px"], s["chg"], s["turnover"]
        if not px or not turn or any(k in str(nm) for k in _EARLY_ETF_KW) or sent.get(cd):
            continue
        if not (-2.5 <= (chg or 0) <= 3.0):          # 급락(박스깨짐)·급등(상단탈출) 사전 컷
            continue
        _budget += 1
        if _budget > 24:
            break
        br = _box_range(token, key, secret, cd)
        if not br:
            continue
        _top, _bot, _ma5, _ma20 = br["top"], br["bottom"], br["ma5"], br["ma20"]
        if not (_bot and _top and _ma20):
            continue
        _width = (_top / _bot - 1) * 100
        if not (8.0 <= _width <= 35.0):              # 박스다운 폭(너무 좁으면 무의미·너무 넓으면 추세)
            continue
        if abs(_ma5 / _ma20 - 1) * 100 > 3.5:        # 횡보 확인 — 추세장(정/역배열 강함) 배제
            continue
        _d_bot = (px / _bot - 1) * 100               # 박스 하단 이격
        if not (0 <= _d_bot <= 5.0):                 # 하단 5% 이내(지지 근처)만
            continue
        if px <= _bot * 0.98:                        # 하단 이탈(박스 붕괴) → 매수 아님
            continue
        _pf = _price_full(token, key, secret, cd)
        _low = _pf[4] if _pf else None
        if not _low or _low > _bot * 1.03 or px <= _low * 1.002:   # 저가 하단 터치 + 현재가 반등 확인
            continue
        _exp = (_top / px - 1) * 100                 # 상단까지 여력
        if _exp < 3.0:                               # 먹을 여력 3%+ 있어야 의미
            continue
        _ng, _nbad = _news_grade(cd)
        if _nbad:
            continue
        _stop = max(int(px * 0.965), int(_bot * 0.97)); _t1 = int(_top)    # [V25.30] 손절 -3.5% 상한(하단 멀면)·목표=박스 상단
        if send_telegram(token_tg, chat_id,
                         f"{SIG_BUY}\n📦 [레인지 매매·박스하단] {nm} {px:,}({(chg or 0):+.1f}%)\n"
                         f"박스 {int(_bot):,}~{int(_top):,}({_width:.0f}%) · 하단 지지 반등(하단+{_d_bot:.1f}%) · 상단여력 +{_exp:.0f}%\n"
                         f"진입 {px:,} · 손절 {_stop:,}(하단 이탈) · 목표 {_t1:,}(박스 상단)\n"
                         f"※ 박스장 무기 — 상단서 익절·하단 깨지면 손절 · 횡보 종목 전용"):
            sent[cd] = True
            _log_signal(state, now_kst, "레인지매매", nm, cd, px)
            print(f"[레인지매매] {nm} {px:,} 박스 {int(_bot):,}~{int(_top):,}")
    state["range_sent"] = sent


def check_pullback_scan(token, key, secret, now_kst, state, token_tg, chat_id, sev=1):
    """[V25.7] 눌림 타점 스캐너(시장 전역) — 저갭 장세의 주력 무기. 거래대금 상위 중
    정배열(큰추세 상승·ma5>ma20) 종목이 지지선(5일선/20일선)까지 눌렸다가 지지·반등하면 타점 알림.
    ★하락추세 종목은 제외(떨어지는 칼 방지) — 정배열만.★ 09:05~15:20, 리스크오프 억제. 종목별 40분 쿨다운."""
    m = now_kst.hour * 60 + now_kst.minute
    if not ((9 * 60 + 5) <= m <= (15 * 60 + 20)) or sev == 2:
        return
    today = now_kst.strftime("%Y%m%d")
    sent = state.get("pullback_sent", {})
    if sent.get("_day") != today:
        sent = {"_day": today}
    _onote, _ = _overnight_note(_us_fut_pct(state, now_kst))   # [V25.33] 미국선물 오버나이트 게이트(안내)
    # [V25.43] my_watch 종목은 check_my_watch(내관심타점)가 담당 → 중복 발송 방지 위해 여기서 제외
    _mywatch = {str(s.get("code", "")).zfill(6) for s in (_read_my_watch() or [])}
    _budget = 0
    _sent_n = 0
    for s in _volume_rank(token, key, secret, top=40):
        cd, nm, px, chg, turn = s["code"], s["name"], s["px"], s["chg"], s["turnover"]
        if not px or not turn or any(k in str(nm) for k in _EARLY_ETF_KW):
            continue
        if cd in _mywatch:                            # 내관심타점이 처리 → 중복 억제
            continue
        if sent.get(cd):                              # [V25.30] 같은 종목 하루 1회(40분 반복 스팸 해결)
            continue
        if not (-2.0 <= (chg or 0) <= 4.0):          # 급락(칼)·급등(눌림 아님) 사전 컷 → 일봉조회 절약
            continue
        _budget += 1
        if _budget > 24:
            break
        ds = _daily_setup(token, key, secret, cd, px)
        if not ds:
            continue
        _ma5, _ma20 = ds.get("ma5"), ds.get("ma20")
        if not (_ma5 and _ma20 and _ma5 > _ma20):    # 정배열(큰추세 상승) 필수 — 하락추세 눌림 금지
            continue
        _disp = ds.get("disp", 0)
        if _disp >= DISP_BLOCK:                      # 과열은 '눌림' 아님(공용 심한과열 기준)
            continue
        _d5 = (px / _ma5 - 1) * 100                  # 5일선 이격
        _d20 = (px / _ma20 - 1) * 100                # 20일선 이격
        # [V25.10] 반등 확인 — '지지선 근처'만으로 발송하면 떨어지는 칼을 잡음(감사 지적).
        #   진짜 눌림 = 오늘 저가가 지지선(MA) 근처까지 눌렸다가 현재가가 그 위로 회복(반등)한 것.
        _pf = _price_full(token, key, secret, cd)     # (현재가,등락,시가,고가,저가)
        _low = _pf[4] if _pf else None
        if not _low or (chg or 0) < -1.5:             # 저가 미확보 or 오늘 크게 밀리는 중 → 반등 아님
            continue
        _sig = None
        if (_low <= _ma5 * 1.005 and px >= _ma5 * 0.998   # 저가 5일선 터치 + 현재가 5일선 회복(반등)
                and px > _low * 1.002 and _d5 <= 3.0):
            _sig = ("5일선 눌림반등", f"큰추세 상승 · 저가 {int(_low):,}(5일선 터치) → 현재 5일선 회복 · 반등 확인")
        elif (px < _ma5 and _low <= _ma20 * 1.01 and px >= _ma20 * 0.998   # 5일선 아래 조정 후 20일선 반등
                and px > _low * 1.002):
            _sig = ("20일선 눌림반등", f"큰추세 상승 · 저가 {int(_low):,}(20일선 터치) → 현재 20일선 회복 · 반등 확인")
        if not _sig:
            continue
        _ng, _nbad = _news_grade(cd)                 # 악재 제외
        if _nbad:
            continue
        # ── [V25.32] 수급 게이트(강의 핵심) ──────────────────────────────
        #   수급단타왕: "외국인·기관 수급주 위주로만 눌림. 무수급 재료·테마주 눌림은 떨어지는 칼."
        #   당일 외인+기관 추정 순매수 유입 OR 일별 연속매수 中 하나는 반드시 있어야 발송.
        #   (수급 fetch 1회로 게이트·연속성·평단·정예태그 전부 처리 — _elite_tag 중복호출 제거)
        _fe, _oe = _investor_est(token, key, secret, cd)          # 당일 추정 순매수(수량)
        _idaily = _investor_daily(token, key, secret, cd, days=5)  # 일별 순매수(연속성·평단)
        _stag, _strong = _supply_daily_tag_from(_idaily)
        _today_in = ((_fe or 0) + (_oe or 0)) > 0
        if not (_today_in or _stag):                 # 당일 유입도, 일별 연속도 없음 → 무수급 → 눌림 금지
            continue
        # ── [V25.32] 주포 매도→매수 전환 확인 ────────────────────────────
        #   강의: 프로그램(주포)이 매도 소진 후 매수 전환하는 자리가 눌림 급소. 당일 프로그램 순매수(+)면 강신호.
        _prog = _program_net(token, key, secret, cd)              # 당일 프로그램 순매수 금액(원)
        _prog_tag = ""
        if _prog and _prog > 0:
            _prog_tag = f" · 🟩프로그램 매수전환 +{_prog/1e8:,.0f}억"
        # ── [V25.32] 외인/기관 평단 아래 = 추가매수 급소 ──────────────────
        _avg = _supply_avgprice(_idaily)
        _avg_tag = ""
        if _avg and px <= _avg * 1.005:              # 현재가가 수급 평단 이하(±0.5%) → 강의 '평단 아래 매수' 자리
            _avg_tag = f"\n💡 외인/기관 평단(~{_avg:,}) 이하 — 세력 원가 구간(강의 '평단 아래 매수')"
        _pull = _pullback_levels(token, key, secret, cd, px, chg, ds) or ""
        # [V25.30] 손절폭 -3% 상한 — '20일선 아래'가 멀면 -9%까지 가던 문제(삼성SDI 등). 20일선/−3% 中 높은쪽.
        _stop = max(int(px * 0.97), int(_ma20 * 0.98))
        _stoppct = (_stop / px - 1) * 100
        _t1 = int(px * 1.03)
        _mat = "🔥재료S" if _ng == "S" else "🟢재료A" if _ng == "A" else ""
        # 정예 태그 인라인(이미 가져온 수급으로 판정 — _elite_tag 재조회 안 함)
        _elite = ""
        if _ng in ("S", "A") and _today_in:
            _elite = f" ⭐⭐정예(수급강){_stag}" if _strong else f" ⭐정예{_stag}"
        elif _stag:                                  # 재료는 약해도 수급 연속이면 표시
            _elite = _stag
        # [V25.65] 눌림·반등 계열 5개 함수 중복알림 방지 — 같은 종목을 오늘 다른 함수가 먼저 잡았으면 스킵
        if not _claim_daily_signal(state, "pullback", cd, now_kst):
            continue
        if send_telegram(token_tg, chat_id,
                         f"{SIG_BUY}\n🎯 [눌림 타점·정배열]{_elite} {nm} — {_sig[0]}\n"
                         f"{_sig[1]}\n현재 {px:,}({(chg or 0):+.1f}%) · 거래대금 {(turn or 0)/1e8:,.0f}억"
                         + (f" · {_mat}" if _mat else "") + _prog_tag + _avg_tag + "\n"
                         f"진입 {px:,} · 손절 {_stop:,}({_stoppct:+.1f}%·지지이탈시 전량) · 익절 {_t1:,}(+3%){_pull}"
                         + _onote + "\n"
                         f"※ 수급주 눌림 · 10분할로 나눠 담고 다음날 갭하락 대비 총알 일부 남길 것"):
            sent[cd] = int(now_kst.timestamp())
            _sent_n += 1
            _log_signal(state, now_kst, "눌림타점", nm, cd, px)
            print(f"[눌림타점] {nm} {px:,} — {_sig[0]}")
    state["pullback_sent"] = sent
    if _sent_n == 0:
        # [진단] "감시가 안 돌았다" vs "돌았는데 조건 맞는 종목이 없었다"를 로그로 구분(시가배팅과 동일 패턴).
        print(f"[눌림타점] {now_kst.strftime('%H:%M')} 스캔 완료 — 등락 -2~4%대 후보 {_budget}종 중 발송 0건"
              + ("(후보 자체가 없음)" if _budget == 0 else "(정배열·반등확인·수급·악재필터 등 후속 게이트 미충족)"))


def check_oversold_bounce(token, key, secret, now_kst, state, token_tg, chat_id, sev=1):
    """[V25.32] 과매도 낙주 반등(강의 ⑧, 조건부) — 지수 급락일 전용 별도 경로.
    수급단타왕: "지수/미국 급락일에 대형주가 악재 아닌 이유로 -5~-9% 낙폭과대 → 수급 받쳐주고 반등하면 최고 기회
    (8/5 서킷·모건스탠리 리포트式)." 평상시 눌림스캐너는 -2% 밑을 '떨어지는 칼'로 컷하므로 이 경로만 예외 허용.
    엄격 게이트: ①지수 급락일 ②시총 대형(≥1조) ③낙폭과대(-4%↓) ④저가대비 반등확인 ⑤당일 수급유입 ⑥악재無.
    09:05~14:30, 종목별 하루 1회. 손절 오늘 저가 이탈시 전량(타이트)."""
    m = now_kst.hour * 60 + now_kst.minute
    if not ((9 * 60 + 5) <= m <= (14 * 60 + 30)):
        return
    # ① 지수 급락일 게이트 — 코스피 당일 등락률 -1.3% 이하일 때만 낙주 경로 활성(과매도 국면)
    _kospi = _kospi_index_kis(token, key, secret)
    if _kospi is None or _kospi > -1.3:
        return
    today = now_kst.strftime("%Y%m%d")
    sent = state.get("oversold_sent", {})
    if sent.get("_day") != today:
        sent = {"_day": today}
    _onote, _ = _overnight_note(_us_fut_pct(state, now_kst))   # [V25.33] 미국선물 게이트 — 급락일 홀딩 위험판정
    _budget = 0
    for s in _volume_rank(token, key, secret, top=40):
        cd, nm, px, chg, turn = s["code"], s["name"], s["px"], s["chg"], s["turnover"]
        if not px or not turn or any(k in str(nm) for k in _EARLY_ETF_KW):
            continue
        if sent.get(cd):
            continue
        # ③ 낙폭과대 — 오늘 -4%↓(과열/약보합 배제). -15%보다 더 빠지는 건 진짜 악재 가능 → 하한 -13%.
        if not (-13.0 <= (chg or 0) <= -4.0):
            continue
        _budget += 1
        if _budget > 20:
            break
        # ② 시총 대형(≥1조=10000억) — 호가 탄탄한 대장주/주도주만(강의: 초대형주는 1억 사도 티도 안 남)
        _cap = _market_cap(token, key, secret, cd)
        if not _cap or _cap < 10000:
            continue
        # ④ 반등 확인 — 오늘 저가 대비 현재가 +1%↑ 회복(바닥에서 올라오는 중). 저가=현재면 아직 칼.
        _pf = _price_full(token, key, secret, cd)
        _low = _pf[4] if _pf else None
        if not _low or px < _low * 1.01:
            continue
        # ⑥ 악재 컷 — 진짜 악재로 빠진 거면 배제(강의: 악재가 선반영/실질무영향일 때만). 등급 악재면 스킵.
        _ng, _nbad = _news_grade(cd)
        if _nbad:
            continue
        # ⑤ 수급 유입 필수 — 급락 속에서도 외인/기관이 받는 종목만(8/5식 양매수). 이게 승부 필터.
        _fe, _oe = _investor_est(token, key, secret, cd)
        if ((_fe or 0) + (_oe or 0)) <= 0:
            continue
        _prog = _program_net(token, key, secret, cd)          # 프로그램 받침(보너스)
        _prog_tag = f" · 🟩프로그램 +{_prog/1e8:,.0f}억" if (_prog and _prog > 0) else ""
        _who = "외인+기관" if (_fe or 0) > 0 and (_oe or 0) > 0 else ("외인" if (_fe or 0) > 0 else "기관")
        # 손절 = 오늘 저가 -1.5%(지지 이탈시 전량, 강의 만주式 타이트). 익절 +2.5%(반등 2%만 먹기).
        _stop = int(_low * 0.985)
        _stoppct = (_stop / px - 1) * 100
        _t1 = int(px * 1.025)
        if send_telegram(token_tg, chat_id,
                         f"{SIG_BUY}\n🩸 [과매도 낙주·반등] {nm} — 지수급락({_kospi:+.1f}%)일 낙폭과대\n"
                         f"현재 {px:,}({(chg or 0):+.1f}%) · 저가 {int(_low):,} 대비 반등 · 시총 {_cap/10000:,.1f}조\n"
                         f"💧 급락 속 {_who} 수급 유입{_prog_tag}\n"
                         f"진입 {px:,} · 손절 {_stop:,}({_stoppct:+.1f}%·저가이탈시 전량) · 익절 {_t1:,}(+2.5%)"
                         + _onote + "\n"
                         f"※ 악재性 급락 아닌지 반드시 확인 · 시가/저가 분할 · 미국선물 급락 지속시 당일 청산"):
            sent[cd] = True
            _log_signal(state, now_kst, "과매도낙주", nm, cd, px)
            print(f"[과매도낙주] {nm} {px:,} ({chg:+.1f}%) 지수{_kospi:+.1f}%")
    state["oversold_sent"] = sent


def _daily_ohlcv(token, key, secret, code, _diag=False):
    """[V25.56] 일봉 시계열(과거→최근순) — inquire-daily-price(_daily_setup과 동일 TR, 최신순 응답을 뒤집음).
    RSI/MACD/CMF/윌리엄스%R 등 지표 계산용. 최소 26거래일 미만이면 None.
    [V26.27] rt_cd 검증 추가(이 코드베이스에 이미 한 번 확인된 결함 — `_price_full` 참고) +
    시가(open) 필드 추가(윌리엄스%R 바닥반전 신호의 양봉 판정용).
    [V26.31] _diag=True면 실패 시 (None, 실패사유 문자열) 튜플을 반환 — 기본값 False(기존 호출부
    전부 무변경, 그냥 None만 반환)는 그대로 둠. 대시보드 추천픽 차트에서 "데이터를 못 가져왔다"는
    말만으로는 rt_cd 실패/거래일 부족/가격필드 이상 중 뭐가 원인인지 알 수 없다는 사용자 제보
    대응 — 화면에 실제 원인을 보여주기 위해 추가.
    [V26.32] 최소 거래일 기준 40→26으로 수정 — 날짜범위를 안 주면 이 엔드포인트는 최근 "30일치"만
    주는 게 정상 동작(API 버그 아님, 이미 같은 TR을 쓰는 `_daily_setup`이 "최근 30일"이라 문서화해
    두고 26개 이상이면 통과시키고 있었음). 이 함수를 새로 만들 때 그 전제를 확인 안 하고 40으로
    잡아서, 정상적으로 30개를 받고도 매번 '데이터 부족'으로 실패하고 있었음(실사용 제보로 발견)."""
    def _ret(data, reason=None):
        return (data, reason) if _diag else data
    try:
        r = requests.get(f"{KIS_BASE}/uapi/domestic-stock/v1/quotations/inquire-daily-price",
                         headers={"authorization": f"Bearer {token}", "appkey": key,
                                  "appsecret": secret, "tr_id": "FHKST01010400"},
                         params={"fid_cond_mrkt_div_code": "J", "fid_input_iscd": code,
                                 "fid_period_div_code": "D", "fid_org_adj_prc": "1"}, timeout=6)
        j = r.json()
        _rt = str(j.get("rt_cd", "")).strip()
        if _rt not in ("0", ""):
            return _ret(None, f"API 조회 실패(rt_cd={_rt!r}, msg={j.get('msg1', '')!r})")
        rows = [x for x in (j.get("output", []) or []) if isinstance(x, dict)]
        if len(rows) < 26:
            return _ret(None, f"거래일 데이터 부족({len(rows)}개 수신, 26개 이상 필요)")
        rows = rows[::-1]                       # 최신순 → 과거→최근순(지표 계산은 시간순 필요)
        clpr = [_to_int(x.get("stck_clpr")) for x in rows]
        hgpr = [_to_int(x.get("stck_hgpr")) for x in rows]
        lwpr = [_to_int(x.get("stck_lwpr")) for x in rows]
        oppr = [_to_int(x.get("stck_oprc")) for x in rows]
        vol = [_to_int(x.get("acml_vol")) for x in rows]
        dt = [str(x.get("stck_bsop_date") or "") for x in rows]   # 영업일자(YYYYMMDD) — 차트 x축 표기용
        if not (all(clpr) and all(hgpr) and all(lwpr) and all(oppr)):
            return _ret(None, "일부 거래일의 가격 필드가 0 또는 누락(데이터 이상)")
        return _ret({"close": clpr, "high": hgpr, "low": lwpr, "open": oppr, "volume": vol, "date": dt})
    except Exception as e:
        return _ret(None, f"예외 발생({type(e).__name__}: {e})")


def check_rsi_cmf_macd_recovery(token, key, secret, now_kst, state, token_tg, chat_id, sev=1):
    """[V25.56] RSI·CMF·MACD 3중 확인 반등 검색기(사용자 요청 — 순차 확인형).
    ①RSI(Wilder14) 최근 과매도(≤30) 이후 반등 전환 ②CMF20(OBV 대체 — indicators.py에서 이미
    'OBV 폐기→CMF 교체' 확정) 3일 연속 상승(매집 전환) ③MACD가 저점(≤-10)을 찍은 뒤
    -5 구간을 통과해 0 부근까지 순차 회복(우상향 유지) — 3가지 전부 동시 충족해야 발송(AND, 확인됨).
    거래대금 상위(유니버스) + 거래량 회복(최근 5일평균 대비) 게이트 동반 — '거래대금·거래량도 중요'.
    09:05~15:20, 종목별 하루 1회, 리스크오프(sev2) 억제. 일봉 기반 신호라 시간쿨다운 대신 당일 1회 게이트.
    ※ indicators.py 재사용(신규 재구현 금지 원칙) — RSI/MACD/CMF 계산은 이 모듈에 위임."""
    m = now_kst.hour * 60 + now_kst.minute
    if not ((9 * 60 + 5) <= m <= (15 * 60 + 20)) or sev == 2:
        return
    try:
        import pandas as pd
        from indicators import calc_rsi_wilder, calc_macd, calc_cmf
    except Exception as _ie:
        print(f"[RSI·CMF·MACD검색] indicators 모듈 로드 실패 — 스킵: {_ie}")
        return
    today = now_kst.strftime("%Y%m%d")
    sent = state.get("rsi_cmf_macd_sent", {})
    if sent.get("_day") != today:
        sent = {"_day": today}
    _mywatch = {str(s.get("code", "")).zfill(6) for s in (_read_my_watch() or [])}
    _budget = 0
    _sent_n = 0
    # [V25.63] "왜 신호가 안 왔는지" 단계별 진단 카운터 — 3조건 중 어디서 대부분 걸러지는지 구분하기 위함
    #   (RSI/CMF/MACD 3개 동시충족은 원래도 드문 조합이라, 0건 자체보다 '어느 단계까지 왔었는지'가 중요).
    _cnt = {"budget": 0, "rsi_ok": 0, "cmf_ok": 0, "macd_ok": 0, "newsbad": 0}
    for s in _volume_rank(token, key, secret, top=40):
        cd, nm, px, chg, turn = s["code"], s["name"], s["px"], s["chg"], s["turnover"]
        if not px or not turn or any(k in str(nm) for k in _EARLY_ETF_KW):
            continue
        if cd in _mywatch or sent.get(cd):            # 내관심타점 중복방지 + 하루 1회
            continue
        if not (-8.0 <= (chg or 0) <= 5.0):           # 극단적 급락/급등 제외(반등 신호 취지에 안 맞음)
            continue
        if (turn or 0) < 30 * 1e8:                    # 거래대금 30억↓ 제외 — '거래대금도 중요' 게이트
            continue
        _budget += 1
        _cnt["budget"] += 1
        if _budget > 30:
            break
        _vr = _vol_ratio_5d(token, key, secret, cd)   # (오늘거래량, 5일평균, 배수)
        if not _vr or _vr[2] < 1.0:                   # 거래량이 최근 5일평균보다 못하면 반등 힘 부족
            continue
        oh = _daily_ohlcv(token, key, secret, cd)
        if not oh:
            continue
        try:
            close = pd.Series(oh["close"], dtype=float)
            high = pd.Series(oh["high"], dtype=float)
            low = pd.Series(oh["low"], dtype=float)
            vol = pd.Series(oh["volume"], dtype=float)
            rsi = calc_rsi_wilder(close)
            macd, _sig, _hist = calc_macd(close)
            cmf = calc_cmf(high, low, close, vol, period=20)
        except Exception:
            continue
        if len(rsi) < 6 or rsi.iloc[-6:].isna().any():
            continue
        # ① RSI: 최근 5거래일(오늘 제외) 중 과매도(≤30) 진입 이력 + 오늘 반등 전환(전일대비 상승) + 과열 전 구간
        _rsi_recent_min = float(rsi.iloc[-6:-1].min())
        _rsi_now, _rsi_prev = float(rsi.iloc[-1]), float(rsi.iloc[-2])
        if _rsi_recent_min > 30 or not (_rsi_now > _rsi_prev) or _rsi_now > 50:
            continue
        _cnt["rsi_ok"] += 1
        # ② CMF20: 최근 3일 연속 상승 = 수급(매집) 전환 확인(OBV 대체)
        if len(cmf) < 4 or cmf.iloc[-4:].isna().any():
            continue
        _c1, _c2, _c3 = float(cmf.iloc[-1]), float(cmf.iloc[-2]), float(cmf.iloc[-3])
        if not (_c1 > _c2 > _c3):
            continue
        _cnt["cmf_ok"] += 1
        # ③ MACD: 최근 저점 -10 이하 → 이후 -5 통과 → 현재 0 부근(우상향 유지) 순차 회복
        if len(macd) < 11 or macd.iloc[-11:].isna().any():
            continue
        _window = macd.iloc[-11:-1].tolist()          # 오늘 제외 직전 10거래일
        _trough_i = min(range(len(_window)), key=lambda i: _window[i])
        _trough = _window[_trough_i]
        if _trough > -10:                              # 저점이 -10을 못 찍었으면 '순차 회복' 아님
            continue
        _post = _window[_trough_i + 1:] + [float(macd.iloc[-1])]
        if not any(v >= -5 for v in _post):            # -5 구간 통과 이력 없음
            continue
        _macd_now, _macd_prev = float(macd.iloc[-1]), float(macd.iloc[-2])
        if not (-2.0 <= _macd_now <= 5.0 and _macd_now > _macd_prev):   # 0 부근 도달 + 아직 우상향
            continue
        _cnt["macd_ok"] += 1
        _ng, _nbad = _news_grade(cd)                    # 악재 종목 제외(품질 게이트)
        if _nbad:
            _cnt["newsbad"] += 1
            continue
        _mat = "🔥재료S" if _ng == "S" else "🟢재료A" if _ng == "A" else ""
        _stop = int(px * 0.96)
        _t1 = int(px * 1.05)
        # [V25.65] 눌림·반등 계열 5개 함수 중복알림 방지 — 같은 종목을 오늘 다른 함수가 먼저 잡았으면 스킵
        if not _claim_daily_signal(state, "pullback", cd, now_kst):
            continue
        if send_telegram(token_tg, chat_id,
                         f"{SIG_BUY}\n📐 [RSI·CMF·MACD 3중 반등] {nm} — 순차 확인 완료\n"
                         f"RSI {_rsi_recent_min:.0f}→{_rsi_now:.0f}(과매도 반등) · "
                         f"CMF20 {_c3:+.2f}→{_c2:+.2f}→{_c1:+.2f}(매집 전환) · "
                         f"MACD {_trough:+.0f}→-5권→{_macd_now:+.0f}(0 회복 중)\n"
                         f"현재 {px:,}({(chg or 0):+.1f}%) · 거래대금 {(turn or 0)/1e8:,.0f}억 · "
                         f"거래량 5일평균 {_vr[2]:.1f}배" + (f" · {_mat}" if _mat else "") + "\n"
                         f"진입 {px:,} · 손절 {_stop:,}(-4%) · 익절 {_t1:,}(+5%)\n"
                         f"※ 지표 3중 확인일 뿐 매수확정 아님 — 분할매수 · 손절 엄수"):
            sent[cd] = True
            _sent_n += 1
            _log_signal(state, now_kst, "RSI·CMF·MACD반등", nm, cd, px)
            print(f"[RSI·CMF·MACD검색] {nm} {px:,} — RSI{_rsi_now:.0f} CMF{_c1:+.2f} MACD{_macd_now:+.0f}")
    state["rsi_cmf_macd_sent"] = sent
    if _sent_n == 0:
        print(f"[RSI·CMF·MACD검색] {now_kst.strftime('%H:%M')} 스캔 완료 — 1차후보 {_cnt['budget']}종 중 "
              f"RSI조건통과 {_cnt['rsi_ok']}종 → CMF조건통과 {_cnt['cmf_ok']}종 → MACD조건통과 {_cnt['macd_ok']}종"
              f"(그중 악재제외 {_cnt['newsbad']}종) → 발송 0건"
              + ("(1차후보 자체가 없음 — 거래대금30억↑·변동폭조건 통과 종목 없음)" if _cnt["budget"] == 0 else ""))


def check_williams_bottom_reversal(token, key, secret, now_kst, state, token_tg, chat_id, sev=1):
    """[V26.27] 윌리엄스%R 바닥 반전 검색기 — 사용자가 키움 HTS에서 윌리엄스%R 단독 신호를
    쓰는데 "신호가 너무 많이 온다"며, 차트의 특정 저점 반등 지점(지지선 터치 후 아래꼬리 양봉
    반등)만 잡고 싶다고 요청. check_rsi_cmf_macd_recovery와 같은 "다중 확인(AND)으로 단독
    지표의 과다신호를 줄인다" 철학을 윌리엄스%R에 적용 — 아래 4가지를 전부 충족해야 발송:
    ①윌리엄스%R(14) 최근 과매도(≤-80) 터치 이력 + 오늘 반등 전환(전일대비 상승) + 아직
    과매수권 전(-50 이하, 쫓아가기 방지) ②오늘 저가가 최근 20일 최저가 대비 +3% 이내(진짜
    저점권에서 반등인지 — 차트의 '지지선 터치'에 해당) ③오늘 캔들이 양봉이면서 당일 변동폭의
    상단 60% 이상에서 마감(아래꼬리 달고 올라온 반전캔들) ④거래량이 최근 5일평균 이상(받쳐주는
    매수세). 09:05~15:20, 종목별 하루 1회, 리스크오프(sev2) 억제, '눌림' 계열 공용 중복방지
    락(_claim_daily_signal) 적용 — RSI·CMF·MACD반등 등 다른 바닥반등 신호와 같은 종목에
    중복 발송 안 함."""
    m = now_kst.hour * 60 + now_kst.minute
    if not ((9 * 60 + 5) <= m <= (15 * 60 + 20)) or sev == 2:
        return
    try:
        import pandas as pd
        from indicators import calc_williams_r
    except Exception as _ie:
        print(f"[윌리엄스바닥] indicators 모듈 로드 실패 — 스킵: {_ie}")
        return
    today = now_kst.strftime("%Y%m%d")
    sent = state.get("williams_bottom_sent", {})
    if sent.get("_day") != today:
        sent = {"_day": today}
    _mywatch = {str(s.get("code", "")).zfill(6) for s in (_read_my_watch() or [])}
    _cnt = {"budget": 0, "wr_ok": 0, "low_ok": 0, "candle_ok": 0, "newsbad": 0}
    _sent_n = 0
    for s in _volume_rank(token, key, secret, top=40):
        cd, nm, px, chg, turn = s["code"], s["name"], s["px"], s["chg"], s["turnover"]
        if not px or not turn or any(k in str(nm) for k in _EARLY_ETF_KW):
            continue
        if cd in _mywatch or sent.get(cd):
            continue
        if (turn or 0) < 30 * 1e8:                    # 거래대금 30억↓ 제외(과다신호 방지 취지와 일관)
            continue
        _cnt["budget"] += 1
        if _cnt["budget"] > 30:
            break
        oh = _daily_ohlcv(token, key, secret, cd)
        if not oh:
            continue
        try:
            high = pd.Series(oh["high"], dtype=float)
            low = pd.Series(oh["low"], dtype=float)
            close = pd.Series(oh["close"], dtype=float)
            openp = pd.Series(oh["open"], dtype=float)
            wr = calc_williams_r(high, low, close, period=14)
        except Exception:
            continue
        if len(wr) < 6 or wr.iloc[-6:].isna().any() or len(low) < 21:
            continue
        # ① 윌리엄스%R — 최근 5거래일(오늘 제외) 중 과매도(≤-80) 터치 + 오늘 반등 전환 + 과매수권 전
        _wr_recent_min = float(wr.iloc[-6:-1].min())
        _wr_now, _wr_prev = float(wr.iloc[-1]), float(wr.iloc[-2])
        if _wr_recent_min > -80 or not (_wr_now > _wr_prev) or _wr_now > -50:
            continue
        _cnt["wr_ok"] += 1
        # ② 저점권 — 오늘 저가가 최근 20일(오늘 제외) 최저가 대비 +3% 이내(차트의 '지지선 터치')
        _today_hi, _today_lo = float(high.iloc[-1]), float(low.iloc[-1])
        _recent_low = float(low.iloc[-21:-1].min())
        if _today_lo > _recent_low * 1.03:
            continue
        _cnt["low_ok"] += 1
        # ③ 반전 캔들 — 양봉 + 당일 변동폭의 상단 60%↑에서 마감(아래꼬리 반전캔들)
        _today_cl, _today_op = float(close.iloc[-1]), float(openp.iloc[-1])
        _rng = _today_hi - _today_lo
        if _rng <= 0 or _today_cl <= _today_op:
            continue
        _close_pos = (_today_cl - _today_lo) / _rng
        if _close_pos < 0.6:
            continue
        _cnt["candle_ok"] += 1
        # ④ 거래량 확인 — 최근 5일평균 이상(받쳐주는 매수세)
        _vr = _vol_ratio_5d(token, key, secret, cd)
        if not _vr or _vr[2] < 1.0:
            continue
        _ng, _nbad = _news_grade(cd)
        if _nbad:
            _cnt["newsbad"] += 1
            continue
        _mat = "🔥재료S" if _ng == "S" else "🟢재료A" if _ng == "A" else ""
        _stop = int(_today_lo * 0.985)                 # 손절 = 오늘 저가 이탈(반전 무효화 기준)
        _stoppct = (_stop / px - 1) * 100
        _t1 = int(px * 1.04)
        if not _claim_daily_signal(state, "pullback", cd, now_kst):   # 눌림 계열 공용 중복방지
            continue
        if send_telegram(token_tg, chat_id,
                         f"{SIG_BUY}\n🩹 [윌리엄스 바닥반전] {nm} — 저점권 반전캔들 확인\n"
                         f"윌리엄스%R {_wr_recent_min:.0f}→{_wr_now:.0f}(과매도 반등) · "
                         f"저가 {int(_today_lo):,}(최근20일 최저 {int(_recent_low):,} 근접) · "
                         f"종가위치 {_close_pos*100:.0f}%(아래꼬리 양봉) · 거래량 5일평균 {_vr[2]:.1f}배"
                         + (f" · {_mat}" if _mat else "") + "\n"
                         f"현재 {px:,}({(chg or 0):+.1f}%)\n"
                         f"진입 {px:,} · 손절 {_stop:,}({_stoppct:+.1f}%·오늘 저가 이탈시) · 익절 {_t1:,}(+4%)\n"
                         f"※ 지표·캔들·거래량 다중 확인일 뿐 매수확정 아님 — 분할매수 · 손절 엄수"):
            sent[cd] = True
            _sent_n += 1
            _log_signal(state, now_kst, "윌리엄스바닥", nm, cd, px)
            print(f"[윌리엄스바닥] {nm} {px:,} — %R{_wr_now:.0f} 종가위치{_close_pos*100:.0f}%")
    state["williams_bottom_sent"] = sent
    if _sent_n == 0:
        print(f"[윌리엄스바닥] {now_kst.strftime('%H:%M')} 스캔 완료 — 1차후보 {_cnt['budget']}종 중 "
              f"%R조건통과 {_cnt['wr_ok']}종 → 저점권통과 {_cnt['low_ok']}종 → 반전캔들통과 {_cnt['candle_ok']}종"
              f"(그중 악재제외 {_cnt['newsbad']}종) → 발송 0건")


def check_material_washout(token, key, secret, now_kst, state, token_tg, chat_id, sev=1):
    """[V25.33] 강한 재료주 일시 투매 반등(강의 유형4) — 당일청산 전용(오버나이트 금지).
    수급단타왕/만주: 강한 재료(계약·실적)로 장중 크게 오른 주도주가 일시 투매로 눌렸지만
    프로그램/수급·호가가 지지하면 짧은 되돌림(1~2%)만 먹고 빠르게 청산. 종배와 달리 밤 안 넘김.
    09:10~14:40, 종목별 하루 1회, 리스크오프(sev2) 억제. 게이트: 강한재료(S/A)+당일고점 +5%↑+
    고점대비 2~7% 눌림+저가대비 반등+프로그램/수급 지지+거래대금 큼."""
    m = now_kst.hour * 60 + now_kst.minute
    if not ((9 * 60 + 10) <= m <= (14 * 60 + 40)) or sev == 2:
        return
    today = now_kst.strftime("%Y%m%d")
    sent = state.get("washout_sent", {})
    if sent.get("_day") != today:
        sent = {"_day": today}
    _budget = 0
    for s in _volume_rank(token, key, secret, top=40):
        cd, nm, px, chg, turn = s["code"], s["name"], s["px"], s["chg"], s["turnover"]
        if not px or not turn or any(k in str(nm) for k in _EARLY_ETF_KW):
            continue
        if sent.get(cd):
            continue
        if not (2.0 <= (chg or 0) <= 9.0):           # 아직 강세 유지 중(눌렸어도 +) · 이미 죽은 종목 제외
            continue
        if turn < 5_000_000_000:                     # 거래대금 50억+ (주도주·유동성)
            continue
        _budget += 1
        if _budget > 20:
            break
        _ng, _nbad = _news_grade(cd)                 # 강한 재료 필수 — 재료 없는 급등락은 제외(강의: 재료 살아있을 때만)
        if _nbad or _ng not in ("S", "A"):
            continue
        _pf = _price_full(token, key, secret, cd)     # (현재가,등락,시가,고가,저가)
        if not _pf:
            continue
        _high, _low = _pf[3], _pf[4]
        _prev = px / (1 + (chg or 0) / 100) if chg else None
        if not (_prev and _high and _low):
            continue
        _high_pct = (_high / _prev - 1) * 100          # 당일 고점 등락률
        if _high_pct < 5.0:                            # 오늘 +5%↑ 강하게 올랐어야(강한 재료주)
            continue
        _pull = (_high - px) / _high * 100             # 고점 대비 현재 되돌림%
        if not (2.0 <= _pull <= 7.0):                  # 2~7% 눌림 = '일시 투매'(너무 얕으면 그냥 강세, 깊으면 붕괴)
            continue
        if px < _low * 1.005:                          # 저가 대비 반등 확인(아직 흘러내리면 제외)
            continue
        _prog = _program_net(token, key, secret, cd)   # 프로그램 지지
        _fe, _oe = _investor_est(token, key, secret, cd)
        _prog_ok = bool(_prog and _prog > 0)
        if not (_prog_ok or ((_fe or 0) + (_oe or 0) > 0)):   # 프로그램 or 당일 수급 지지 필수
            continue
        _mat = "🔥재료S" if _ng == "S" else "🟢재료A"
        _prog_tag = f" · 🟩프로그램 +{_prog/1e8:,.0f}억" if _prog_ok else ""
        _stop = int(_low * 0.99)                        # 저가 이탈시(타이트)
        _stoppct = (_stop / px - 1) * 100
        _t1 = int(px * 1.02)                            # +2% 짧게
        # [V25.65] 눌림·반등 계열 5개 함수 중복알림 방지 — 같은 종목을 오늘 다른 함수가 먼저 잡았으면 스킵
        if not _claim_daily_signal(state, "pullback", cd, now_kst):
            continue
        # [7.152] 저성과 신호 발송 축소 — "재료투매반등" in MUTED_SIGNALS면 send_telegram 호출 자체를
        #   건너뜀(단락평가로 메시지 포맷팅도 생략). 로깅은 발송 여부와 무관하게 그대로 유지.
        if "재료투매반등" in MUTED_SIGNALS or send_telegram(token_tg, chat_id,
                         f"{SIG_BUY}\n⚡ [재료주 투매반등·당일청산] {nm} — 고점 {int(_high):,}(+{_high_pct:.0f}%) 대비 −{_pull:.1f}% 눌림\n"
                         f"현재 {px:,}({(chg or 0):+.1f}%) · {_mat}{_prog_tag} · 거래대금 {(turn or 0)/1e8:,.0f}억\n"
                         f"진입 {px:,} · 손절 {_stop:,}({_stoppct:+.1f}%·저가이탈) · 익절 {_t1:,}(+2%·짧게)\n"
                         f"⚠️ 오버나이트 금지! 당일 되돌림 1~2%만 먹고 청산 · 재료 소멸/투매 재개시 즉시 정리"):
            sent[cd] = True
            _log_signal(state, now_kst, "재료투매반등", nm, cd, px)
            print(f"[재료투매반등] {nm} {px:,} 고점대비 −{_pull:.1f}%")
    state["washout_sent"] = sent


def check_afterhours(token, key, secret, now_kst, state, token_tg, chat_id, sev=1):
    """[V25.35] 시간외 단일가(강의 3강) — 17:00~18:30, 후반(17:30+)까지 '실제 체결'이 이어지는 대장주 알림.
    강의 핵심: 시간외 등락률(허수)이 아니라 10분당 실제 체결대금이 지속·증가하는지가 관건.
    → 누적거래대금(acml_tr_pbmn)은 항상 증가하므로, 시간간격 델타(≈10분)로 실체결 지속을 판정.
    게이트: 정규장 거래대금 상위 + 강한재료(S/A) or 브리핑테마 + NXT 등락 강세(+1.5%↑) + 10분 델타 3억↑.
    등급 A(재료S/A)·B(브리핑). 종목당 하루 1회. 리스크오프(sev2) 억제. 5분 스로틀로 API 절약."""
    m = now_kst.hour * 60 + now_kst.minute
    if not ((17 * 60) <= m <= (18 * 60 + 30)) or sev == 2:
        return
    _nowts = int(now_kst.timestamp())
    _last = state.get("afterhours_scan_ts", 0)
    if _nowts - _last < 300:                      # 5분 스로틀(스냅샷 간격 확보 + API 절약)
        return
    state["afterhours_scan_ts"] = _nowts
    today = now_kst.strftime("%Y%m%d")
    sent = state.get("afterhours_sent", {})
    if sent.get("_day") != today:
        sent = {"_day": today}
    snap = state.get("afterhours_snap", {})
    if snap.get("_day") != today:
        snap = {"_day": today}
    _late = m >= (17 * 60 + 30)                   # 후반(17:30+) — 강의가 선호하는 구간
    _brief = _recent_brief_codes(now_kst)
    _budget = 0
    for s in _volume_rank(token, key, secret, top=40):
        cd, nm, turn0 = s["code"], s["name"], s["turnover"]
        if not turn0 or any(k in str(nm) for k in _EARLY_ETF_KW):
            continue
        if turn0 < 30_000_000_000:                # 정규장 거래대금 300억 미달 = 유동성 부족 컷
            continue
        _budget += 1
        if _budget > 20:
            break
        npx, nchg, nturn = _price_and_turnover(token, key, secret, cd, mrkt="NX")   # NXT 실시간
        if not npx or nchg is None:
            continue
        # ── 실체결 지속 판정: 8분↑ 간격 델타(≈10분당 체결) ──
        _pv = snap.get(cd)
        _delta = None
        if isinstance(_pv, dict) and (_nowts - _pv.get("t", 0)) >= 480:
            _delta = (nturn or 0) - _pv.get("v", 0)
            snap[cd] = {"t": _nowts, "v": nturn or 0}     # 앵커 갱신(최근 10분 델타 유지)
        elif not isinstance(_pv, dict):
            snap[cd] = {"t": _nowts, "v": nturn or 0}     # 첫 관측 — 저장만
        if sent.get(cd):
            continue
        if (nchg or 0) < 1.5:                     # 시간외 강세 아님
            continue
        if _delta is None:                        # 아직 델타 측정 전(다음 스캔서 판정)
            continue
        if _delta < 300_000_000:                  # 10분당 실체결 3억 미달 = 꺼지는 중(허수/일회성)
            continue
        _ng, _nbad = _news_grade(cd)
        if _nbad:
            continue
        _isbrief = cd in _brief
        if not (_ng in ("S", "A") or _isbrief):   # 재료·테마 없는 시간외 급등 배제(강의: 뉴스 없는 급등 위험)
            continue
        _grade = "A" if _ng in ("S", "A") else "B"    # A=강한재료 / B=브리핑테마성
        _mat = "🔥재료S" if _ng == "S" else "🟢재료A" if _ng == "A" else "🎯브리핑테마"
        _stop = int(npx * 0.98)
        _t1 = int(npx * 1.03)
        _late_tag = " · 후반매수(17:30+·강의선호)" if _late else " · 초반(허수 주의)"
        if send_telegram(token_tg, chat_id,
                         f"{SIG_BUY}\n🌆 [시간외 단일가·{_grade}등급] {nm} — 실체결 지속(10분 {_delta/1e8:,.1f}억)\n"
                         f"NXT {npx:,}({(nchg or 0):+.1f}%) · 정규장 거래대금 {(turn0 or 0)/1e8:,.0f}억 · {_mat}{_late_tag}\n"
                         f"진입 {npx:,} · 손절 {_stop:,}(−2%) · 익절 {_t1:,}(+3%)\n"
                         f"🚫 익일 무효화: 시초가 이탈 · 재료 무효화 → 즉시 정리\n"
                         f"※ 예상체결(허수) 말고 마지막 실체결 확인 · 분할 · 갭하락 전제 소액 · NXT +3%↑면 갭엣지↓(일부 확정)"):
            sent[cd] = True
            _log_signal(state, now_kst, "시간외단일가", nm, cd, npx)
            print(f"[시간외단일가] {nm} NXT {npx:,}({(nchg or 0):+.1f}%) 10분델타 {_delta/1e8:,.1f}억")
    state["afterhours_sent"] = sent
    state["afterhours_snap"] = snap


def check_opening_bet(token, key, secret, now_kst, state, token_tg, chat_id, sev=1):
    """[V25.36] 시가배팅(강의 4강) — 09:00~09:10, 장초반 5~10분 변동성 단기 공략(당일).
    강의: 갭 추격이 아니라 '밤사이 신규재료 + 시간외 강도 + 시초 프로그램 수급'이 재료를 확인해줄 때만 진입.
    4유형 통합: ①장전 신규뉴스(재료S/A 갭상) ②해외발(미선물 강세 동조) ③시간외 강세 연장 ④갭하락 과매도(대형주+수급).
    시초가 이탈 -1.5% 손절·물타기 금지·첫 슈팅 분할익절. 종목당 하루 1회, 리스크오프(sev2)는 갭하락 과매도만 허용."""
    m = now_kst.hour * 60 + now_kst.minute
    if not ((9 * 60) <= m <= (9 * 60 + 10)):
        return
    _nowts = int(now_kst.timestamp())                # [V25.39] 90초 스로틀(API 부하·반복스캔 절감)
    if _nowts - state.get("openbet_scan_ts", 0) < 90:
        return
    state["openbet_scan_ts"] = _nowts
    today = now_kst.strftime("%Y%m%d")
    sent = state.get("openbet_sent", {})
    if sent.get("_day") != today:
        sent = {"_day": today}
    _nq = _us_fut_pct(state, now_kst)                 # 미국 나스닥선물%(해외발 동조 판정)
    _brief = _recent_brief_codes(now_kst)
    _budget = 0
    _sent_n = 0
    for s in _volume_rank(token, key, secret, top=40):
        cd, nm, px, chg, turn = s["code"], s["name"], s["px"], s["chg"], s["turnover"]
        if not px or not turn or any(k in str(nm) for k in _EARLY_ETF_KW):
            continue
        if sent.get(cd) or turn < 3_000_000_000:      # 거래대금 30억 미달(초반이라 낮춤) 컷
            continue
        _is_gapdown = (-13.0 <= (chg or 0) <= -4.0)   # 유형④ 갭하락 과매도
        _is_gapup = (1.0 <= (chg or 0) <= 8.0)        # ①②③ 갭상(과열 추격 배제: +8%↑ 제외)
        if not (_is_gapup or _is_gapdown):
            continue
        if sev == 2 and not _is_gapdown:              # 리스크오프 땐 갭하락 과매도만
            continue
        _budget += 1
        if _budget > 18:
            break
        _pf = _price_full(token, key, secret, cd)      # (현재가,등락,시가,고가,저가)
        if not _pf:
            continue
        _open, _low = _pf[2], _pf[4]
        if not _open:
            continue
        _ng, _nbad = _news_grade(cd)
        if _nbad:
            continue
        _prog = _program_net(token, key, secret, cd)   # 시초 프로그램 순매수(매수전환 확인)
        _prog_ok = bool(_prog and _prog > 0)
        _isbrief = cd in _brief
        _fe, _oe = _investor_est(token, key, secret, cd)
        _supply_ok = ((_fe or 0) + (_oe or 0)) > 0
        _vol_mult = None    # 갭상승(①②③) 분기에서만 계산 — 갭하락(④) 분기는 그대로 None 유지
        if _is_gapdown:
            # 유형④ — 대형주 낙폭과대 + 수급/프로그램 반등 + 저가대비 회복
            _cap = _market_cap(token, key, secret, cd)
            if not _cap or _cap < 10000:               # 시총 1조↑ 대형주만
                continue
            if not (_supply_ok or _prog_ok):           # 급락 속 수급/프로그램 받침 필수
                continue
            if _low and px < _low * 1.005:             # 저가 대비 반등 확인
                continue
            _type = "갭하락 과매도"
            _stop = int((_low or px) * 0.985); _t1 = int(px * 1.025)
        else:
            # ①②③ 갭상 — 재료S/A or 브리핑 or (미선물 강세+프로그램) or (테마·정책+수급/프로그램)
            #   or (거래량 급증+수급/프로그램) 中 하나 필수
            _overseas = (_nq is not None and _nq >= 0.5)
            # [V25.61] T(테마·정책)등급은 S/A(직접계약·실적)보다 근거가 약해 단독으론 못 믿고
            #   수급/프로그램 뒷받침이 있을 때만 진입후보로 인정(무근거 테마 추격 방지).
            _is_theme = (_ng == "T") and (_prog_ok or _supply_ok)
            # [V26.6] 사용자 요청("갭상승+거래량+시초가 위치로 타점") — 재료(뉴스) 없이 순수
            # 거래량으로 붙는 갭상승도 잡되, 무근거 추격을 막기 위해 _is_theme와 동일한 원칙으로
            # 수급/프로그램 뒷받침을 같이 요구. 배수 기준(2배)은 check_vol_surge가 이미 쓰는
            # "오늘 거래량 > 5일평균 2배" 기준 그대로 재사용(새 숫자 발명 안 함).
            _vr = _vol_ratio_5d(token, key, secret, cd)
            if _vr:
                _vol_mult = _vr[2]
            _is_vol_surge = (_vol_mult is not None and _vol_mult >= 2.0) and (_prog_ok or _supply_ok)
            if not (_ng in ("S", "A") or _isbrief or (_overseas and _prog_ok) or _is_theme or _is_vol_surge):
                continue
            if px < _open * 0.99:                       # 시초가 이미 이탈 중이면 진입 안 함
                continue
            _type = ("장전 신규뉴스" if _ng in ("S", "A") else
                     "테마·정책 재부각" if _is_theme else
                     "거래량 급증" if _is_vol_surge else
                     "해외발 동조" if _overseas else "시간외/테마 연장")
            _stop = int(_open * 0.985); _t1 = int(px * 1.02)
        _stoppct = (_stop / px - 1) * 100
        _mat = ("🔥재료S" if _ng == "S" else "🟢재료A" if _ng == "A" else "🔵재료T(테마)" if _ng == "T"
                else ("🎯브리핑" if _isbrief else "⚪재료미확인"))
        _tags = _mat
        if _vol_mult is not None and _vol_mult >= 2.0:
            _tags += f" · 📊거래량 {_vol_mult:.1f}배(5일평균)"
        if _prog_ok:
            _tags += f" · 🟩프로그램 매수전환 +{_prog/1e8:,.0f}억"
        if _supply_ok:
            _tags += " · 💧수급유입"
        if _nq is not None:
            _tags += f" · 美선물 {_nq:+.1f}%"
        # [V26.1] 판정 태그 — ng S/A는 직접재료, T(테마)는 수급/프로그램 뒷받침 확인된 경우만 여기 도달,
        # 브리핑은 이미 팩트체크 거친 픽이라 직접재료급, 나머지(해외발 동조)는 뉴스 없이 정량 근거만 있는 경우.
        _vlvl = "S" if _ng == "S" else "A" if (_ng == "A" or _isbrief) else "T" if _ng == "T" else "none"
        _v = _verdict_tag(_vlvl, quant_basis=(_vlvl == "none"))
        if send_telegram(token_tg, chat_id,
                         f"{SIG_BUY}\n🌅 [시가배팅·판정{_v}·{_type}] {nm} {px:,}({(chg or 0):+.1f}%) · 거래대금 {(turn or 0)/1e8:,.0f}억\n"
                         f"{_tags}\n"
                         f"진입 {px:,} · 손절 {_stop:,}({_stoppct:+.1f}%·시초가 이탈시) · 1차익절 {_t1:,}\n"
                         f"⚠️ 첫 슈팅 분할익절 · 물타기 금지 · 시초가 이탈 후 회복 실패면 즉시 손절(스윙 전환 금지)"):
            sent[cd] = True
            _sent_n += 1
            _log_signal(state, now_kst, "시가배팅", nm, cd, px)
            print(f"[시가배팅·{_type}] {nm} {px:,}({(chg or 0):+.1f}%)")
    state["openbet_sent"] = sent
    if _sent_n == 0:
        # [진단] 아무것도 안 보냈을 때도 흔적을 남긴다 — "감시가 안 돌았다"와 "돌았는데 조건 맞는
        # 종목이 없었다"를 로그만으로 구분 못 하던 사각지대(사용자가 "왜 신호가 없냐" 문의해서 발견).
        print(f"[시가배팅] {now_kst.strftime('%H:%M')} 스캔 완료 — 갭 조건(상 1~8%/하 -13~-4%,"
              f"거래대금30억+) 통과 후보 {_budget}종 중 발송 0건"
              + ("(후보 자체가 없음)" if _budget == 0 else "(재료·수급·프로그램 등 후속 게이트 미충족)"))


def _round_level(px):
    """[V25.37] 라운드 피겨(심리적 매물대) — px 바로 아래 라운드 레벨과 스텝. (level, step)."""
    if px < 10000:
        step = 1000
    elif px < 50000:
        step = 5000
    elif px < 100000:
        step = 10000
    elif px < 500000:
        step = 50000
    else:
        step = 100000
    return (int(px) // step) * step, step


def check_breakout(token, key, secret, now_kst, state, token_tg, chat_id, sev=1):
    """[V25.37] 돌파매매(강의 5강) — 시장 전역. 09:10~15:00, 저갭/리스크오프 억제.
    강의: '고점 추격'이 아니라 '저항 돌파가 확인된 뒤의 추세 참여'. 매도물량 흡수하며 전고점·라운드피겨·신고가 돌파.
    게이트: 20MA위 + (전고점 hi20 돌파 or 라운드피겨 돌파) + 거래량 2배↑ + 프로그램 순매수(+) or 재료 + 악재無.
    손절 돌파기준가 아래 -2%(돌파실패=근거훼손·스윙전환 금지). 종목당 하루 2회까지(3번째 돌파 회피). 종목당 쿨다운 없음(2회 상한)."""
    m = now_kst.hour * 60 + now_kst.minute
    if not ((9 * 60 + 11) <= m <= (15 * 60)) or sev == 2:   # 09:11+ (시가배팅과 1분 겹침 제거)
        return
    _nowts = int(now_kst.timestamp())                # [V25.39] 180초 스로틀(6시간 매분 스캔 → API 폭주 방지)
    if _nowts - state.get("breakout_scan_ts", 0) < 180:
        return
    state["breakout_scan_ts"] = _nowts
    if _regime_today(token, key, secret, now_kst, state) == "lowgap":   # 저갭/박스장 돌파 억제
        return
    today = now_kst.strftime("%Y%m%d")
    cnt = state.get("breakout_cnt", {})
    if cnt.get("_day") != today:
        cnt = {"_day": today}
    _budget = 0
    _sent_n = 0
    for s in _volume_rank(token, key, secret, top=40):
        cd, nm, px, chg, turn = s["code"], s["name"], s["px"], s["chg"], s["turnover"]
        if not px or not turn or any(k in str(nm) for k in _EARLY_ETF_KW):
            continue
        if cnt.get(cd, 0) >= 2:                        # 하루 2회 상한(강의: 3번째 돌파 회피)
            continue
        if not (1.0 <= (chg or 0) <= 12.0) or turn < 5_000_000_000:   # 오르는 중·과추격 제외·거래대금 50억+
            continue
        _budget += 1
        if _budget > 22:
            break
        ds = _daily_setup(token, key, secret, cd, px)
        if not ds or not ds.get("ma20"):
            continue
        if px <= ds["ma20"] or (ds.get("disp") or 0) >= DISP_BLOCK:   # 20MA위(추세) + 과열 상한
            continue
        _pf = _price_full(token, key, secret, cd)      # (현재가,등락,시가,고가,저가)
        if not _pf:
            continue
        _open = _pf[2]
        _hi20 = ds.get("hi20") or 0
        _lvl, _step = _round_level(px)
        # 돌파 판정 — ①전고점(hi20) 돌파/신고가 ②라운드피겨(시가 아래→현재 위 관통)
        _bpx, _btype = None, None
        if _hi20 and px >= _hi20:
            _bpx, _btype = _hi20, "전고점/신고가"
        elif _lvl and _open and _open < _lvl <= px and (px - _lvl) / _lvl <= 0.02:
            _bpx, _btype = _lvl, f"라운드피겨({_lvl:,})"
        if not _bpx:
            continue
        _vr = _vol_ratio_5d(token, key, secret, cd)
        _mult = _vr[2] if _vr else 0
        if _mult < 2.0:                                # 거래량 2배 미달 = 가짜돌파 위험
            continue
        _ng, _nbad = _news_grade(cd)
        if _nbad:
            continue
        _prog = _program_net(token, key, secret, cd)
        _prog_ok = bool(_prog and _prog > 0)
        if not (_prog_ok or _ng in ("S", "A")):        # 프로그램 순매수(방향일치) or 재료 필수
            continue
        _stop = int(_bpx * 0.98)                        # 돌파기준가 아래 -2%
        _stoppct = (_stop / px - 1) * 100
        _t1 = int(px * 1.03)
        _mat = "🔥재료S" if _ng == "S" else "🟢재료A" if _ng == "A" else ""
        _prog_tag = f" · 🟩프로그램 +{_prog/1e8:,.0f}억" if _prog_ok else ""
        _nth = cnt.get(cd, 0) + 1
        # [V25.65] 돌파 계열 4개 함수 중복알림 방지 — 이 종목 오늘 '첫' 돌파일 때만 다른 함수 선점 여부 확인
        #   (check_breakout 자체의 '하루 2회까지' 재돌파는 이미 자기 것이므로 재확인 없이 통과)
        if _nth == 1 and not _claim_daily_signal(state, "breakout", cd, now_kst):
            continue
        if send_telegram(token_tg, chat_id,
                         f"{SIG_BUY}\n🚀 [돌파매매·{_btype}] {nm} {px:,}({(chg or 0):+.1f}%) · {_nth}차 돌파\n"
                         f"돌파기준 {_bpx:,} 상향 · 거래량 {_mult:.1f}배 동반"
                         + (f" · {_mat}" if _mat else "") + _prog_tag + "\n"
                         f"진입 {px:,} · 손절 {_stop:,}({_stoppct:+.1f}%·돌파기준 아래) · 익절 {_t1:,}(+3%)\n"
                         f"⚠️ 돌파 안착 확인 후 분할(불타기)·거래량 빠지면 속임수 · 돌파 실패시 즉시 손절(스윙 전환 금지)"):
            cnt[cd] = _nth
            _sent_n += 1
            _log_signal(state, now_kst, "돌파초입", nm, cd, px)
            print(f"[돌파매매] {nm} {px:,} {_btype} {_nth}차(거래량 {_mult:.1f}배)")
    state["breakout_cnt"] = cnt
    if _sent_n == 0:
        print(f"[돌파매매] {now_kst.strftime('%H:%M')} 스캔 완료 — 상승 1~12%대 후보 {_budget}종 중 발송 0건"
              + ("(후보 자체가 없음)" if _budget == 0 else "(20MA/전고돌파/거래량2배/프로그램·재료 등 후속 게이트 미충족)"))


_SUPPLY_RISK_KW = ("유상증자", "전환사채", "신주인수권", "교환사채", "추가상장", "최대주주",
                   "지분매각", "블록딜", "블록 딜", "감자", "CB", "BW", "보호예수 해제", "오버행")


def _supply_risk_news(code):
    """[V25.38] 공급 악재(잠재 매물) 뉴스 감지 — 유증·CB·추가상장·대주주매도 등. 스윙 배제용. 감지 시 키워드."""
    try:
        for _t in (_stock_news_titles(code, 8) or []):
            for _k in _SUPPLY_RISK_KW:
                if _k in str(_t):
                    return _k
    except Exception:
        pass
    return None


def check_swing_scan(token, key, secret, now_kst, state, token_tg, chat_id, sev=1):
    """[V25.38] 단기스윙(강의 9강) — 15:00~15:25 당일 1회. 며칠~수주 조건부 보유 후보.
    강의: 저가 장기보유가 아니라 '외인/기관 연속 매수 + 살아있는 재료'를 확인해 분할 진입, 수급 약화·공급악재 시 청산.
    게이트(추세형): 정배열 + 일별 수급 연속(2일↑) + 재료(S/A or 브리핑) + 지수 대비 상대강세 + 공급악재(유증·CB) 無.
    ※ 바닥권 매집형은 거래대금 랭킹 밖이라 이 스캔이 못 잡음(한계). 하루 최대 3종. 종배자금과 분리 안내."""
    m = now_kst.hour * 60 + now_kst.minute
    if not ((15 * 60) <= m <= (15 * 60 + 25)) or sev == 2:
        return
    today = now_kst.strftime("%Y%m%d")
    if state.get("swing_scan_day") == today:
        return
    _kospi = _kospi_index_kis(token, key, secret)      # 상대강도 기준(지수 등락)
    _kchg = _kospi if _kospi is not None else 0.0
    _brief = _recent_brief_codes(now_kst)
    _picks, _budget = [], 0
    for s in _volume_rank(token, key, secret, top=40):
        cd, nm, px, chg, turn = s["code"], s["name"], s["px"], s["chg"], s["turnover"]
        if not px or not turn or any(k in str(nm) for k in _EARLY_ETF_KW):
            continue
        if turn < 30_000_000_000:                      # 거래대금 300억+ (유동성)
            continue
        if (chg or 0) <= _kchg:                         # 지수 대비 상대강세 필수(강의: 상대강도)
            continue
        _budget += 1
        if _budget > 24:
            break
        ds = _daily_setup(token, key, secret, cd, px)
        if not ds or not ds.get("ma20"):
            continue
        _ma5, _ma20 = ds.get("ma5"), ds.get("ma20")
        if not (_ma5 and _ma20 and _ma5 > _ma20 and px > _ma20):   # 정배열·20MA 위(추세)
            continue
        _stag, _strong = _supply_daily_tag(token, key, secret, cd)   # 일별 수급 연속(핵심)
        if not _stag:                                  # 연속 수급 없음 → 스윙 부적합
            continue
        _ng, _nbad = _news_grade(cd)
        if _nbad:
            continue
        _isbrief = cd in _brief
        if not (_ng in ("S", "A") or _isbrief):        # 살아있는 재료 필수
            continue
        _risk = _supply_risk_news(cd)                  # 공급악재(유증·CB·추가상장) 배제
        if _risk:
            print(f"[단기스윙] {nm} 제외 — 공급악재 뉴스({_risk})")
            continue
        _score = (12 if _strong else 6) + (10 if _ng == "S" else 6 if _ng == "A" else 0) + (8 if _isbrief else 0)
        _picks.append({"code": cd, "name": nm, "px": px, "chg": chg, "turn": turn,
                       "stag": _stag, "strong": _strong, "ng": _ng, "brief": _isbrief, "score": _score,
                       "ma20": _ma20})
    state["swing_scan_day"] = today
    if not _picks:
        print("[단기스윙] 후보 0종")
        return
    _picks.sort(key=lambda x: x["score"], reverse=True)
    for p in _picks[:3]:                                # 하루 최대 3종
        _stop = int(p["ma20"] * 0.98)                   # 무효화: 20일선 이탈
        _t1 = int(p["px"] * 1.10); _t2 = int(p["px"] * 1.18)
        _mat = "🔥재료S" if p["ng"] == "S" else "🟢재료A" if p["ng"] == "A" else "🎯브리핑"
        if send_telegram(token_tg, chat_id,
                         f"{SIG_WATCH}\n📈 [단기스윙 후보] {p['name']} {p['px']:,}({(p['chg'] or 0):+.1f}%) · 지수대비 강세\n"
                         f"{_mat} · 수급{p['stag']} · 거래대금 {(p['turn'] or 0)/1e8:,.0f}억\n"
                         f"분할진입(며칠~수주 보유) · 1차익절 {_t1:,}(+10%·절반) · 2차 {_t2:,}(+18%)\n"
                         f"🚫 무효화(즉시청산): 20일선 {int(p['ma20']):,} 이탈 · 수급 대량매도 전환 · 재료 훼손\n"
                         f"※ 종배자금과 분리 · 물타기 금지(불타기만) · 공급악재(유증·CB) 공시 시 청산"):
            _log_signal(state, now_kst, "단기스윙", p["name"], p["code"], p["px"])
            print(f"[단기스윙] {p['name']} {p['px']:,} 수급{p['stag']}")


def check_limitup_follow(token, key, secret, now_kst, state, token_tg, chat_id, sev=1):
    """[V25.40] 상따 관찰용(강의 8강) — ⚠️매수신호 아님, 관찰·극소액 실습용 경보.
    실시간 상한가 잔량·풀림·VI·허수는 KIS 실시간 웹소켓 없이는 못 봐서, '첫테마·대장·거래대금'만 근사한다.
    상한가 근접(+25%↑) + 강한재료/브리핑 + 거래대금 충분 종목을 관찰 대상으로 알림. 09:30~15:20, 하루 1회, 리스크오프 억제.
    강의 경고: 2번 이상 풀리면 포기 · -1~2% 빠른손절 · 극소액 · 직장인/모바일 부적합."""
    m = now_kst.hour * 60 + now_kst.minute
    if not ((9 * 60 + 30) <= m <= (15 * 60 + 20)) or sev == 2:
        return
    _nowts = int(now_kst.timestamp())
    if _nowts - state.get("limitup_scan_ts", 0) < 180:      # 3분 스로틀
        return
    state["limitup_scan_ts"] = _nowts
    today = now_kst.strftime("%Y%m%d")
    sent = state.get("limitup_sent", {})
    if sent.get("_day") != today:
        sent = {"_day": today}
    _brief = _recent_brief_codes(now_kst)
    _cand = 0
    _sent_n = 0
    for s in _volume_rank(token, key, secret, top=40):
        cd, nm, px, chg, turn = s["code"], s["name"], s["px"], s["chg"], s["turnover"]
        if not px or any(k in str(nm) for k in _EARLY_ETF_KW) or sent.get(cd):
            continue
        if (chg or 0) < 25.0 or (turn or 0) < 10_000_000_000:   # 상한가 근접(+25%↑) + 거래대금 100억+
            continue
        _cand += 1
        _ng, _nbad = _news_grade(cd)
        if _nbad:
            continue
        _isbrief = cd in _brief
        if not (_ng in ("S", "A") or _isbrief):     # 첫테마/강한재료 근사(뉴스 없는 상한가 배제)
            continue
        _sec = _sector_name(token, key, secret, cd) or ""
        _mat = "🔥재료S" if _ng == "S" else "🟢재료A" if _ng == "A" else "🎯브리핑"
        _stop = int(px * 0.98)
        if send_telegram(token_tg, chat_id,
                         f"{SIG_WATCH}\n🔺 [상따 관찰·매수아님] {nm} +{(chg or 0):.1f}% 상한가 근접"
                         + (f" · {_sec}" if _sec else "") + "\n"
                         f"{_mat} · 거래대금 {(turn or 0)/1e8:,.0f}억\n"
                         f"⚠️ 관찰용 — 실시간 상한가 잔량·풀림·VI·허수 확인 불가(API 한계). HTS에서 직접 확인 필수\n"
                         f"강의: 2회↑ 풀리면 포기 · 극소액 · 손절 −1~2% · 익일 갭 대응 · 직장인/모바일 부적합\n"
                         f"참고 손절선 {_stop:,}(−2%)"):
            sent[cd] = True
            _sent_n += 1
            _log_signal(state, now_kst, "상따관찰", nm, cd, px)
            print(f"[상따관찰] {nm} +{(chg or 0):.1f}% 상한가 근접")
    state["limitup_sent"] = sent
    if _sent_n == 0:
        print(f"[상따관찰] {now_kst.strftime('%H:%M')} 스캔 완료 — 상한가근접(+25%↑) 후보 {_cand}종 중 발송 0건"
              + ("(그런 종목 자체가 없음 — 정상, +25%↑는 원래 드묾)" if _cand == 0 else "(재료·브리핑 필터 미충족)"))


def check_pair_trade(token, key, secret, now_kst, state, token_tg, chat_id, sev=1):
    """[V25.40] 짝꿍 관찰용(강의 7강) — ⚠️매수신호 아님, 관찰·극소액 실습용 경보.
    실시간 상한가 잔량·VI 해제시각·호가 흡수는 API로 못 봐서, '강한 섹터 대장 급등 → 같은 섹터 2등주'만 근사한다.
    섹터 내 대장(거래대금 1위+급등 +15%↑) 형성 시 2등주(2위)를 관찰 대상으로 알림. 09:30~15:00, 하루 1회, 저갭/리스크오프 억제.
    강의: 후속주 5분 이내 청산 · 대장 꺾이면 즉시 매도 · 3등↓ 금지 · 초보 난도 높음."""
    m = now_kst.hour * 60 + now_kst.minute
    if not ((9 * 60 + 30) <= m <= (15 * 60)) or sev == 2:
        return
    if _regime_today(token, key, secret, now_kst, state) == "lowgap":   # 테마장세 아니면 짝꿍 무의미
        return
    _nowts = int(now_kst.timestamp())
    if _nowts - state.get("pair_scan_ts", 0) < 300:         # 5분 스로틀(섹터조회 비용)
        return
    state["pair_scan_ts"] = _nowts
    today = now_kst.strftime("%Y%m%d")
    sent = state.get("pair_sent", {})
    if sent.get("_day") != today:
        sent = {"_day": today}
    # 급등 무버(+5%↑)만 섹터 그룹핑(대장·2등 판정) — API 절약 위해 무버로 한정
    _movers, _budget = [], 0
    for s in _volume_rank(token, key, secret, top=40):
        cd, nm, px, chg, turn = s["code"], s["name"], s["px"], s["chg"], s["turnover"]
        if not px or not turn or any(k in str(nm) for k in _EARLY_ETF_KW):
            continue
        if (chg or 0) < 5.0 or (turn or 0) < 5_000_000_000:
            continue
        _budget += 1
        if _budget > 16:
            break
        _sec = _sector_name(token, key, secret, cd)
        if _sec:
            _movers.append({"code": cd, "name": nm, "px": px, "chg": chg, "turn": turn, "sec": _sec})
    _by_sec = {}
    for mv in _movers:
        _by_sec.setdefault(mv["sec"], []).append(mv)
    _sent_n = 0
    for _sec, mem in _by_sec.items():
        if len(mem) < 2:
            continue
        mem.sort(key=lambda x: x["turn"], reverse=True)     # 거래대금 순 = 대장/2등
        _lead, _second = mem[0], mem[1]
        if (_lead["chg"] or 0) < 15.0:                       # 대장이 강하게(+15%↑) 움직여야 짝꿍 성립
            continue
        if sent.get(_second["code"]):
            continue
        _ng2, _nbad2 = _news_grade(_second["code"])
        if _nbad2:
            continue
        _stop = int(_second["px"] * 0.98)
        if send_telegram(token_tg, chat_id,
                         f"{SIG_WATCH}\n🔗 [짝꿍 관찰·매수아님] {_sec} 테마\n"
                         f"대장 {_lead['name']} +{(_lead['chg'] or 0):.1f}% → 2등주 {_second['name']} +{(_second['chg'] or 0):.1f}% 관찰\n"
                         f"⚠️ 관찰용 — 실시간 상한가 잔량·VI 확인 불가(API 한계). 대장 상한가 유지/풀림은 HTS로 직접\n"
                         f"강의: 후속주 5분 내 청산 · 대장 꺾이면 즉시 매도 · 극소액 · 3등↓ 금지\n"
                         f"참고 손절선 {_stop:,}(−2%)"):
            sent[_second["code"]] = True
            _sent_n += 1
            _log_signal(state, now_kst, "짝꿍관찰", _second["name"], _second["code"], _second["px"])
            print(f"[짝꿍관찰] {_sec} 대장 {_lead['name']}+{(_lead['chg'] or 0):.1f}% → 2등 {_second['name']}")
    state["pair_sent"] = sent
    if _sent_n == 0:
        _sec_n = sum(1 for mem in _by_sec.values() if len(mem) >= 2)
        print(f"[짝꿍관찰] {now_kst.strftime('%H:%M')} 스캔 완료 — 급등무버(+5%↑) {_budget}종·2종+겹친 섹터 "
              f"{_sec_n}개 중 발송 0건"
              + ("(무버 자체가 없음)" if _budget == 0 else "(대장 +15%↑ 조건 등 미충족 — 원래 자주 안 뜸)"))


def check_gap_analysis(token, key, secret, now_kst, state, token_tg, chat_id, gemini_key=None):
    """[V24.0] 아침 갭상승 원인 역분석(09:03~09:12, 당일 1회) — 오늘 실제 갭상승 종목을 역추적.
    ①어제 브리핑/종배픽/대체종배 예측 적중 여부(검증) ②Gemini로 공통 원인(테마·뉴스·미국장) 분석(학습).
    [7.112] 적중 판정 기준을 _OVERNIGHT_KINDS로 교체 — 전엔 "브리핑"·"종배픽"만 봐서, 더 자주
    도는 대체종배가 전날 저녁에 이미 잡은 종목도 "미예측(놓침)"으로 과소집계되고 있었음.
    [7.154] 적중 판정을 _GAP_PRED_KINDS(=_OVERNIGHT_KINDS + "공시발굴"·"자사주반전")로 재확대 —
    DART 공시로 전날 이미 잡은 종목도 "미예측(놓침)"으로 과소집계되던 문제 수정."""
    m = now_kst.hour * 60 + now_kst.minute
    if not ((9 * 60 + 3) <= m <= (9 * 60 + 12)):
        return
    today = now_kst.strftime("%Y%m%d")
    if state.get("gap_analysis_day") == today:
        return
    _gaps = [s for s in _volume_rank(token, key, secret, top=40)
             if (s.get("chg") or 0) >= 3.0 and not any(k in str(s["name"]) for k in _EARLY_ETF_KW)]
    _gaps = sorted(_gaps, key=lambda x: x.get("chg", 0), reverse=True)[:8]
    if not _gaps:
        state["gap_analysis_day"] = today
        print("[갭분석] 갭상승 3%+ 종목 없음")
        return
    yday = _prev_trading_day_str(now_kst)  # [실전투자 점검] 주말 제외 직전 거래일
    _pred = set()
    try:
        with open(SCORECARD_FILE, encoding="utf-8") as f:
            _sc = json.load(f)
        _pred = {r["code"] for r in _sc if r.get("date") == yday and r.get("kind") in _GAP_PRED_KINDS}
    except Exception:
        pass
    _lines, _hit_n = [], 0
    for s in _gaps:
        _hit = s["code"] in _pred
        _hit_n += 1 if _hit else 0
        # [V25.49 A] 개미 심리 지표 — 개인 근사 순매수(=−(외인+기관))로 '개미가 몰렸나' 표시(뉴스→심리 연결)
        _psy = ""
        try:
            _fe, _oe = _investor_est(token, key, secret, s["code"])
            _px0 = s.get("px") or 0
            _retail = -((_fe or 0) + (_oe or 0)) * _px0 / 1e8      # 개인 근사(억원)
            if _px0 and abs(_retail) >= 5:
                _psy = f" · {'🔥개미 몰림' if _retail > 0 else '개미 이탈'} {_retail:+.0f}억"
        except Exception:
            pass
        _lines.append(f"• {s['name']} +{s['chg']:.1f}% {'🎯예측적중' if _hit else '❓미예측(놓침)'}{_psy}")
    _msg = (f"{SIG_WATCH}\n🌅 오늘 갭상승 원인 역분석\n"
            f"📊 갭상승(+3%↑) {len(_gaps)}종 · 어제 브리핑/종배 적중 {_hit_n}/{len(_gaps)}종\n"
            + "\n".join(_lines))
    if gemini_key:
        # [V25.15 B] 놓친 종목(미예측) 재료 분석 강화 — 왜 놓쳤나·감지 가능했나·다음에 잡을 카테고리.
        _missed = [s for s in _gaps if s["code"] not in _pred][:6]
        _batch = []
        for s in (_missed or _gaps[:6]):
            _tt = _stock_news_titles(s["code"], 3)
            _batch.append(f"{s['name']}(+{s['chg']:.1f}%): " + (" / ".join(_tt[:3]) if _tt else "뉴스없음"))
        _prompt = ("아래는 오늘 갭상승했는데 우리 예측이 '놓친' 종목들과 최근 뉴스야. 각 종목마다:\n"
                   "① 갭 원인 재료를 분류: [신약/임상] [정책/정부] [수주/계약] [실적] [테마순환] [미국연동] [수급/세력] [불명] 중 하나\n"
                   "② 그 재료가 '전날 미리 감지 가능'했나(전날 공시·거래대금 조짐 존재) vs '당일 사후성'인가\n"
                   "③ 맨 끝에 '다음에 잡으려면 강화할 감지 1가지' 제안(예: DART 임상공시 감시, 정책수혜 키워드 등).\n"
                   "종목당 1줄, 총 6줄 이내. 학습용이니 간결히.\n\n" + "\n".join(_batch))
        _v = _gemini_generate(gemini_key, _prompt)
        if _v:
            _msg += f"\n\n🧠 놓친 종목 원인·감지개선:\n{_v.strip()}"
    if send_telegram(token_tg, chat_id, _msg):
        state["gap_analysis_day"] = today
        print(f"[갭분석] {len(_gaps)}종 · 예측적중 {_hit_n}")


def check_early_catch(token, key, secret, now_kst, state, token_tg, chat_id, sev=1):
    """[V18.7] 조기 포착(기준선 초입)·급증진입 — 거래대금 랭킹 상시 스캔. 09:00~15:20, 리스크오프 억제."""
    m = now_kst.hour * 60 + now_kst.minute
    if not ((9 * 60) <= m <= (15 * 60 + 20)) or sev == 2:
        return
    if _regime_today(token, key, secret, now_kst, state) == "lowgap":   # [V25.26] 저갭/박스장 아침단타 억제
        return
    today = now_kst.strftime("%Y%m%d")
    sent = state.get("early_sent", {})
    if sent.get("_day") != today:
        sent = {"_day": today}
    _budget = 0
    for s in _volume_rank(token, key, secret, top=40):
        cd, nm, px, chg, turn = s["code"], s["name"], s["px"], s["chg"], s["turnover"]
        if sent.get(cd) or not px or not turn:
            continue
        if any(k in str(nm) for k in _EARLY_ETF_KW):
            continue
        if not (-2.0 <= chg <= 15.0) or turn < 3_000_000_000:   # 급락·이미급등·거래미미 사전 컷(일봉조회 절약)
            continue
        _budget += 1
        if _budget > 22:                          # API 절약(루프당 일봉조회 상한)
            break
        ds = _daily_setup(token, key, secret, cd, px)
        if not ds or ds["turnavg"] <= 0:
            continue
        mult = turn / ds["turnavg"]; disp = ds["disp"]; above5 = ds["above5"]
        # [V24.7] 급증진입 OFF — 누적성적 0%·평균 -6.2%(실행 중단). 조기포착만 유지.
        if (ds["kij_cross"] or ds["kij_near"]) and mult >= 1.2 and disp < DISP_WARN and -1.0 <= chg <= 8.0:
            _kind, _label = "조기포착", "🟢 [조기 포착·기준선]"
            _kt = " · 일목 " + ("기준선 돌파✅" if ds["kij_cross"] else "기준선 걸침(±2%)")
        else:
            continue
        _ng, _nbad = _news_grade(cd)               # 뉴스 재료 확인(악재 스킵)
        if _nbad:
            continue
        _mat = "🔥재료 강함(S급)" if _ng == "S" else "🟢재료 있음(A급)" if _ng == "A" else "⚠️재료 미확인"
        _stop = int(px * 0.98); _t1 = int(px * 1.03)
        # [V25.65] 돌파 계열 4개 함수 중복알림 방지 — 같은 종목을 오늘 다른 함수가 먼저 잡았으면 스킵
        if not _claim_daily_signal(state, "breakout", cd, now_kst):
            continue
        if send_telegram(token_tg, chat_id,
                         f"{SIG_BUY}\n🌅[장중단타·당일청산] {_label} {nm} {px:,}({chg:+.1f}%) · 거래대금 {mult:.1f}배{_kt}\n"
                         f"{_mat} · 20MA 이격 {disp:+.0f}%\n"
                         f"진입 {px:,} · 손절 {_stop:,}(−2%) · 1차익절 {_t1:,}(+3%)\n"
                         f"⚠️ 초입 신호=빠르지만 가짜 가능 · 소액·거래대금 계속 붙는지 확인"):
            sent[cd] = True
            _log_signal(state, now_kst, _kind, nm, cd, px)
    state["early_sent"] = sent


# ══════════════════════════════════════════════════════════════════════════
# [V20.0] 종가베팅 픽을 watcher로 이관 — 대시보드 없이 장 마감 직전 자동 선정·발송.
#   거래대금 상위 → 20MA↑·비과열·악재無 → 원톱 + 분산 2·3위. pick_history.json 공유
#   (대시보드 backfill_pick_outcomes/명중률이 그대로 익일 갭 대조·집계).
# ══════════════════════════════════════════════════════════════════════════
PICK_FILE = os.path.join(BASE, "pick_history.json")


def _pick_read():
    try:
        with open(PICK_FILE, encoding="utf-8") as f:
            d = json.load(f)
            return d if isinstance(d, list) else []
    except Exception:
        return []


def _pick_write(rows):
    _atomic_write_json(PICK_FILE, rows[-1500:])


def _log_pick(now_kst, code, name, score, px, nq=None, signal="dolpanty",
              sell_ratio_frgn=None, sell_ratio_orgn=None, entry_status=None, reason_codes=None):
    """대시보드 log_dolpanty_pick와 동일 포맷으로 당일 종목별 1회 기록(백필·명중률 공유).
    [V26.12] 사용자 제보 로그 검토 중 발견 — 기존엔 (날짜,종목코드)가 이미 있으면 무조건
    조용히 무시했음. 문제: ①그림자(_shadow)로 먼저 찍힌 종목이 같은 날 나중에 진짜 확정픽이
    돼도 영영 그림자로만 남음(실제 텔레그램 확정픽 발송됐는데 기록엔 안 잡힘) ②강제실행
    (--force-pick 등)으로 같은 종목이 같은 날 다른 가격에 다시 확정픽 발송되면, 실제로 나간
    텔레그램 진입가와 기록된 등록가가 서로 달라짐(성적표 대조가 옛날 가격 기준으로 틀어짐).
    이제: 그림자→확정 승격은 항상 반영, 확정→그림자 강등은 막고(이미 나간 확정픽 기록 보존),
    그 외(둘 다 그림자 또는 둘 다 확정)는 최신 호출값으로 덮어써 실제 마지막 발송과 기록을 일치.
    [V26.39] sell_ratio_frgn/orgn(매도율, %) 선택적 기록 추가 — 1단계(관찰용, 점수 미반영)로
    pick_history.json에 같이 쌓아뒀다가, 나중에 실제 승률과 상관관계가 있는지(2단계) 검증하기
    위함. None이면(옛 호출부·조회 실패) 그냥 null로 기록됨.
    [V26.40~41에서 sell_ratio_{frgn,orgn}_nxt를 추가했다가, V26.42에서 실측 확인 후 제거함
    — 투자자 분류(외국인/기관/개인)는 체결 거래소(KRX/NXT)와 무관한 개념이라 이 TR은 mrkt
    값과 무관하게 항상 같은 데이터를 반환함(_investor_daily 독스트링 참고). "NXT 전용 수급"은
    이 API로는 확인 불가능하다는 결론.]
    [지시서 반영] entry_status/reason_codes(_entry_status_classify 결과) 선택적 기록 추가 —
    None이면(옛 호출부) null로 기록돼 기존 구조와 호환."""
    if not code or not score:
        return
    today = now_kst.strftime("%Y-%m-%d")          # 대시보드와 동일한 날짜 포맷
    rows = _pick_read()
    idx = next((i for i, r in enumerate(rows)
                if r.get("date") == today and r.get("code") == str(code)), None)
    if idx is not None:
        _old_shadow = str(rows[idx].get("signal", "")).endswith("_shadow")
        _new_shadow = str(signal).endswith("_shadow")
        if not _old_shadow and _new_shadow:            # 확정픽을 그림자로 강등 금지
            return
        rows[idx] = {"date": today, "code": str(code), "name": name or "",
                     "score": round(float(score), 1), "px": int(px or 0),
                     "regime": "", "signal": signal,
                     "nq": (round(float(nq), 2) if isinstance(nq, (int, float)) else None),
                     "open_next": None, "gap": None,
                     "sell_ratio_frgn": sell_ratio_frgn, "sell_ratio_orgn": sell_ratio_orgn,
                     "entry_status": entry_status, "reason_codes": reason_codes}
        _pick_write(rows)
        return
    rows.append({"date": today, "code": str(code), "name": name or "",
                 "score": round(float(score), 1), "px": int(px or 0),
                 "regime": "", "signal": signal,
                 "nq": (round(float(nq), 2) if isinstance(nq, (int, float)) else None),
                 "open_next": None, "gap": None,
                 "entry_status": entry_status, "reason_codes": reason_codes,
                 "sell_ratio_frgn": sell_ratio_frgn, "sell_ratio_orgn": sell_ratio_orgn})
    _pick_write(rows)


NXT_SCAN_LOG_FILE = os.path.join(BASE, "nxt_scan_log.json")


def _nxt_scan_log_read():
    try:
        with open(NXT_SCAN_LOG_FILE, encoding="utf-8") as f:
            d = json.load(f)
            return d if isinstance(d, list) else []
    except Exception:
        return []


def _nxt_scan_log_append(now_kst, full_rows):
    """[V26.11] 사용자 요청 — 9/23 엑셀로 만들어드렸던 '괴리율·거래대금' 표(당시엔 사용자가 준
    스크린샷/엑셀 원본 데이터를 수작업으로 정리)를, 이제 대체종배가 스캔 때마다 직접 계산하는
    괴리율(NXT가/KRX가)·거래량비율·NXT거래대금 데이터로 날짜별 자동 기록 — 대시보드에서 날짜 골라
    그날 스캔한 후보 전체(비율 1.0 미달 포함)를 훑어볼 수 있게 함. 같은 날 재스캔(강제실행 등) 시
    그날 항목을 최신 결과로 덮어씀. 최근 30일치만 보관."""
    today = now_kst.strftime("%Y-%m-%d")
    log = [e for e in _nxt_scan_log_read() if e.get("date") != today]
    log.append({"date": today, "time": now_kst.strftime("%H:%M"), "rows": full_rows})
    _atomic_write_json(NXT_SCAN_LOG_FILE, log[-30:])


INVESTOR_FLOW_LOG_FILE = os.path.join(BASE, "investor_flow_log.json")
_INVESTOR_FLOW_START, _INVESTOR_FLOW_END = 18 * 60, 19 * 60 + 50   # 대체종배와 같은 저녁 리뷰 시간대


def _investor_flow_log_read():
    try:
        with open(INVESTOR_FLOW_LOG_FILE, encoding="utf-8") as f:
            d = json.load(f)
            return d if isinstance(d, list) else []
    except Exception:
        return []


def _investor_flow_log_append(now_kst, rows):
    """[V26.15] 날짜별 전체 스캔(괴리율·거래대금)과 같은 패턴 — 키움 '파워맵'(유료) 없이도
    거래대금 상위 종목의 외국인/기관 순매수를 매일 자동으로 랭킹 형태로 남겨 대시보드에서 확인
    가능하게 함. 같은 날 재스캔 시 최신 결과로 덮어씀. 최근 30일치만 보관."""
    today = now_kst.strftime("%Y-%m-%d")
    log = [e for e in _investor_flow_log_read() if e.get("date") != today]
    log.append({"date": today, "time": now_kst.strftime("%H:%M"), "rows": rows})
    _atomic_write_json(INVESTOR_FLOW_LOG_FILE, log[-30:])


def check_investor_flow_rank(token, key, secret, now_kst, state, force=False, top=100):
    """[V26.15] 사용자 요청 — "거래대금 상위처럼 수급(외국인/기관 순매수)도 종목별로 쭉 순위로
    보고 싶다"는 요청에 대응. 키움 HTS의 "파워맵" 같은 유료 실시간 수급분석 서비스를 쓰지 않고,
    이미 봇이 갖고 있는 KIS API 접근(_volume_rank로 거래대금 상위 유니버스, _investor_est로 종목별
    외국인/기관 순매수 추정치)만으로 같은 걸 무료로 자동 생성. 대체종배와 달리 NXT 참여 여부로
    거르지 않음(순수 거래대금 상위 전체가 대상 — "거래대금 상위" 화면과 동일한 유니버스여야
    사용자 의도에 맞음). force=True: 시간창·당일락 무시(수동 테스트). 반환: 스냅샷용 리스트."""
    m = now_kst.hour * 60 + now_kst.minute
    if not force and not (_INVESTOR_FLOW_START <= m <= _INVESTOR_FLOW_END):
        return []
    today = now_kst.strftime("%Y%m%d")
    if not force and state.get("investor_flow_day") == today:      # 당일 1회
        return []
    rows = []
    for s in _volume_rank(token, key, secret, top=top):
        # [V26.22] 사용자가 실제 대시보드 출력을 캡처해서 제보 — "수급 상위" 표 중간에
        # KODEX/TIGER 등 ETF 17종이 전부 외인/기관 순매수 0으로 끼어 있어 표가 지저분했음.
        # ETF는 개별 투자자유형별 순매수 집계 대상이 아니라 늘 0/0으로만 잡혀 이 랭킹에서는
        # 의미가 없음 — 다른 16개 스캔 함수가 이미 쓰는 _EARLY_ETF_KW 필터를 여기만 빠뜨렸던 것.
        if any(k in str(s["name"]) for k in _EARLY_ETF_KW):
            continue
        # [V26.16] 사용자 제보 — 100종을 스캔했는데 10~11종만 나옴. 원인: distinguish_fail=True로
        # 부르면 "이 종목 관련 행에서 외국인·기관 둘 다 0(눈에 띄는 수급 없음)"인 경우도 "조회 실패"로
        # 취급돼(_investor_est 자체가 (None,None) 반환) continue로 통째로 빠졌음 — 회전율 상위권
        # 밖(11위 이후)은 그 시각에 외국인/기관 둘 다 뚜렷한 순매수가 없는 경우가 흔해서 90종 가까이
        # 누락됐던 것. 이 랭킹은 "교차용으로 상위 100종 전체가 다 나와야" 의미가 있으므로,
        # distinguish_fail=False로 바꿔 "수급 뚜렷한 거 없음"은 0/0으로 정상 포함시키고, 진짜
        # API 예외일 때만 스킵.
        try:
            _f, _o = _investor_est(token, key, secret, s["code"], distinguish_fail=False)
        except Exception:
            continue
        _fa = round(_f * s["px"] / 1e8, 1)     # 외국인 순매수(억원)
        _oa = round(_o * s["px"] / 1e8, 1)     # 기관 순매수(억원)
        rows.append({"code": s["code"], "name": s["name"], "px": s["px"], "chg": s["chg"],
                    "turnover": s["turnover"], "foreign_eok": _fa, "inst_eok": _oa,
                    "total_eok": round(_fa + _oa, 1)})
    state["investor_flow_day"] = today
    if not rows:
        print("[수급상위] 조회 실패 — 데이터 없음")
        return []
    rows.sort(key=lambda r: r["total_eok"], reverse=True)    # 기본 정렬(외국인+기관 합산 순매수 내림차순)
    try:
        _investor_flow_log_append(now_kst, rows)
    except Exception as _ife:
        print("[수급상위] 스캔로그 저장 오류:", _ife)
    print(f"[수급상위] {len(rows)}종 스캔 완료 — 1위 {rows[0]['name']}(외인{rows[0]['foreign_eok']:+.0f}억"
          f"·기관{rows[0]['inst_eok']:+.0f}억)")
    return rows


def _elite_tag(token, key, secret, code):
    """[V25.31] ⭐정예 판정 — 재료 A/S급 + 당일 수급 유입 필수. 여기에 '일별 수급 연속성'을 얹어
    ⭐정예(기본) / ⭐⭐정예(수급 3일연속·전일比급증) 2단계. 신호에 붙여 확신 강도 표시. 미달 시 ''."""
    _ng, _nbad = _news_grade(code)
    if _nbad or _ng not in ("S", "A"):
        return ""
    try:
        # [실전투자 점검] distinguish_fail=True — 독스트링·주석이 "당일 수급 미확인 → 정예 아님"이라고
        # 명시했는데 distinguish_fail 없이는 실패도 (0,0)이라 이 None 체크가 죽은 코드였음(조회
        # 실패 시에도 (0+0)<0이 False라 정예 태그가 그대로 붙어버림 — 문서화된 의도와 정반대 동작).
        _f, _o = _investor_est(token, key, secret, code, distinguish_fail=True)
        if _f is None or _o is None or (_f + _o) < 0:   # 당일 수급 미확인 or 이탈 → 정예 아님
            return ""
    except Exception:
        return ""
    _stag, _strong = _supply_daily_tag(token, key, secret, code)   # 일별 연속성·강도
    if _strong:
        return f" ⭐⭐정예(수급강){_stag}"                          # 재료A + 수급 연속/급증 = 최상위
    return f" ⭐정예{_stag}"                                        # 재료A + 당일 유입(+2일연속 있으면 태그)


def _regime_today(token, key, secret, now_kst, state):
    """[V25.26] 당일 장세 상태 캐시 — _regime_detect를 하루 1회만 계산(API 절약), 이후 재사용.
    반환: 'gap'/'neutral'/'lowgap'/'unknown'. 아침 단타 억제 게이트용."""
    today = now_kst.strftime("%Y%m%d")
    _rc = state.get("regime_cache") or {}
    if _rc.get("day") == today and _rc.get("state"):
        return _rc["state"]
    try:
        _r = _regime_detect(token, key, secret, now_kst)
        _st = _r.get("state", "unknown")
    except Exception:
        _st = "unknown"
    state["regime_cache"] = {"day": today, "state": _st}
    return _st


def _regime_detect(token, key, secret, now_kst, lookback_days=21, min_n=6, picks=None):
    """[V25.10] 장세 판독기 — 최근 종배(픽+그림자)의 '익일 시가 갭'(종배 실제 청산가) 중앙값으로
    지금이 종배 통하는 장인지 판정. 갭 잘 뜨는 장(+)=종배 유효 / 저갭·불리 장(−)=종배 억제·대형주 눌림.
    ★익일 종가가 아닌 익일 시가로 측정(종배=종가매수→익일 시가청산). 이상치엔 중앙값으로 강건.★
    반환 {state,avg,n,text,tag}. 데이터 부족 시 state='unknown'.
    [V26.9] picks 파라미터 추가 — 대시보드(클라우드 배포)가 GitHub에서 받아온 pick 목록을
    그대로 넣어 판정할 수 있게 함(None이면 기존처럼 로컬 pick_history.json 직접 읽음)."""
    from datetime import timedelta
    _cut = (now_kst - timedelta(days=lookback_days)).strftime("%Y-%m-%d")
    gaps, _cache = [], {}
    for p in (picks if picks is not None else _pick_read()):
        if p.get("signal") not in ("dolpanty", "dolpanty_shadow", "dolpanty_div"):
            continue
        if str(p.get("date", "")) < _cut:
            continue
        cd = str(p.get("code", "")).zfill(6); px = p.get("px") or 0
        if not px:
            continue
        opens = _cache.get(cd)
        if opens is None:
            opens = _daily_opens(token, key, secret, cd); _cache[cd] = opens
        _pdate = str(p.get("date", "")).replace("-", "")
        _nxt = next((d for d in sorted(opens.keys()) if d > _pdate), None)
        if _nxt and opens.get(_nxt):
            gaps.append((opens[_nxt] / px - 1) * 100)     # 익일 시가 갭 = 종배 실제 수익
    n = len(gaps)
    if n < min_n:
        return {"state": "unknown", "avg": None, "n": n,
                "text": f"🌫️ 장세판독 데이터 부족(종배 표본 {n}<{min_n}) — 며칠 더 축적", "tag": ""}
    gaps.sort()
    avg = gaps[n // 2] if n % 2 else (gaps[n // 2 - 1] + gaps[n // 2]) / 2   # 중앙값(이상치 강건)
    if avg >= 0.5:
        return {"state": "gap", "avg": avg, "n": n,
                "text": f"🟢 갭 장세(종배 유효) — 최근 종배 익일 시가갭(중앙값) {avg:+.1f}% (n={n})", "tag": "🟢종배유효장세"}
    if avg <= -0.5:
        return {"state": "lowgap", "avg": avg, "n": n,
                "text": f"🔵 저갭 장세(종배 불리) — 최근 종배 익일 시가갭(중앙값) {avg:+.1f}% (n={n}) · 대형주 눌림·인버스 권장",
                "tag": "🔵저갭장세(종배 억제)"}
    return {"state": "neutral", "avg": avg, "n": n,
            "text": f"🟡 중립 장세 — 최근 종배 익일 시가갭(중앙값) {avg:+.1f}% (n={n})", "tag": "🟡중립장세"}


_NXT_PREM_GAP_FLAT_BAND = 0.3   # 익일 시가 갭 ±이 범위 안이면 "보합"으로 분류


def _nxt_prem_gap_stats(token, key, secret, now_kst, lookback_days=30, picks=None, min_n=8):
    """[사용자 요청] "오늘의 추천 픽에 내일 갭상승/갭하락 확률 같은 예측 시나리오가 있으면
    좋겠다"는 요청 — 종목별로 다른 예측을 만들 근거는 없음(매번 같은 신호 유형이 똑같은
    방식으로 판단되는 것뿐이라 '이 종목은 특별히 더 오른다'고 말할 근거가 없음). 대신
    _regime_detect(장세 판독기)가 이미 쓰는 "익일 시가 갭"(종배 실제 청산가) 계산을 재사용해,
    대체종배(dolpanty_nxtprem) 신호 전체의 과거 실제 결과를 갭상승/보합/갭하락 비율로 집계 —
    이 종목이 아니라 '이 신호 유형'의 과거 실적이라는 걸 명확히 함(추측·예측 아님, 실측 통계).
    반환 {n, up_pct, flat_pct, down_pct, avg, text}. 표본 부족 시 n<min_n, text에 안내만."""
    from datetime import timedelta
    _cut = (now_kst - timedelta(days=lookback_days)).strftime("%Y-%m-%d")
    gaps, _cache = [], {}
    for p in (picks if picks is not None else _pick_read()):
        if p.get("signal") != "dolpanty_nxtprem":
            continue
        if str(p.get("date", "")) < _cut:
            continue
        cd = str(p.get("code", "")).zfill(6); px = p.get("px") or 0
        if not px:
            continue
        opens = _cache.get(cd)
        if opens is None:
            opens = _daily_opens(token, key, secret, cd); _cache[cd] = opens
        _pdate = str(p.get("date", "")).replace("-", "")
        _nxt = next((d for d in sorted(opens.keys()) if d > _pdate), None)
        if _nxt and opens.get(_nxt):
            gaps.append((opens[_nxt] / px - 1) * 100)
    n = len(gaps)
    if n < min_n:
        return {"n": n, "up_pct": None, "flat_pct": None, "down_pct": None, "avg": None,
                "text": f"대체종배 과거 실적 표본 부족({n}<{min_n}) — 며칠 더 쌓이면 표시됩니다."}
    up = sum(1 for g in gaps if g > _NXT_PREM_GAP_FLAT_BAND)
    down = sum(1 for g in gaps if g < -_NXT_PREM_GAP_FLAT_BAND)
    flat = n - up - down
    avg = sum(gaps) / n
    _up_pct, _flat_pct, _down_pct = round(up / n * 100), round(flat / n * 100), round(down / n * 100)
    return {"n": n, "up_pct": _up_pct, "flat_pct": _flat_pct, "down_pct": _down_pct, "avg": round(avg, 2),
            "text": (f"📊 대체종배 신호 과거 실적(n={n}, 익일 시가 갭 기준 — 종목 개별 예측 아님): "
                     f"갭상승 {_up_pct}% · 보합 {_flat_pct}% · 갭하락 {_down_pct}% · 평균 {avg:+.1f}%")}


def _recent_brief_codes(now_kst, days=2):
    """[V24.7] 최근 브리핑(선행 테마) 종목 — 종배 재설계용 우선 유니버스.
    데이터상 브리핑(55%·+1.1%)이 종배픽(36%·-3.3%)보다 압도적. 종배도 이 종목풀에서 뽑는다.
    최근 days일 내 kind=='브리핑' 종목의 {code:name} 반환(중복 제거)."""
    out = {}
    try:
        from datetime import timedelta
        _cut = (now_kst - timedelta(days=days)).strftime("%Y-%m-%d")
        with open(SCORECARD_FILE, encoding="utf-8") as f:
            rows = json.load(f)
        for r in rows if isinstance(rows, list) else []:
            if r.get("kind") == "브리핑" and str(r.get("date", "")) >= _cut:
                cd = str(r.get("code", "")).zfill(6)
                if cd and cd != "000000":
                    out[cd] = r.get("name", "")
    except Exception:
        pass
    return out


def _pick_supply_score(token, key, secret, code):
    """[V25.34] 종배 수급 가점(강의 1강 ②·④ 핵심) — 당일 외인/기관 유입 + 일별 연속성 + 프로그램 매수전환.
    무수급이면 감점(강의: 수급 없는 종목 종배 부적합). 반환 (점수델타, 태그문자열)."""
    delta = 0.0
    _fe, _oe = _investor_est(token, key, secret, code)             # 당일 추정 순매수(수량)
    _today_in = ((_fe or 0) + (_oe or 0)) > 0
    _stag, _strong = _supply_daily_tag(token, key, secret, code)   # 일별 연속성·강도
    _prog = _program_net(token, key, secret, code)                 # 프로그램 순매수(금액)
    if _today_in:
        delta += 8
    if _strong:                                                   # 3일연속·급증
        delta += 12
    elif _stag:                                                   # 2일연속·급증
        delta += 6
    if _prog and _prog > 0:
        delta += 6
    if not (_today_in or _stag):                                  # 당일도 일별도 수급 없음 → 종배 부적합
        delta -= 10
    tag = (_stag or "").strip()
    if _prog and _prog > 0:
        tag = (tag + " 🟩프로그램+").strip()
    if not (_today_in or _stag):
        tag = "⚠️무수급"
    return delta, tag


def _valuation(token, key, secret, code):
    """[V25.34] 기본 체력 — inquire-price에서 시총(억)·EPS. 적자주 판정용(강의 1강 ⑥ 재무 안전장치).
    반환 (mcap억|None, eps|None). EPS<0 = 적자. 실패 시 (None,None)."""
    try:
        r = requests.get(f"{KIS_BASE}/uapi/domestic-stock/v1/quotations/inquire-price",
                         headers={"authorization": f"Bearer {token}", "appkey": key,
                                  "appsecret": secret, "tr_id": "FHKST01010100"},
                         params={"fid_cond_mrkt_div_code": "J", "fid_input_iscd": code}, timeout=6)
        o = r.json().get("output", {})
        if isinstance(o, dict):
            return _to_int(o.get("hts_avls")), _to_int(o.get("eps"))
    except Exception:
        pass
    return None, None


def _pick_extra_score(token, key, secret, code, px, turn, ds):
    """[V25.34] 종배 추가 가점 통합(강의 1강) — 수급 연속성 + 재무(적자 감점) + 거래대금 상대증가 + 전고점.
    반환 (점수델타, 태그문자열). ds=_daily_setup 결과(turnavg·hi20 재사용)."""
    delta, tag = _pick_supply_score(token, key, secret, code)      # ② 수급
    # [V25.41] 블록딜성 '가짜 수급' 차단(동주 일지 9/4) — 기관 대량매수처럼 보여도 블록딜·유증·CB·추가상장이면
    #   진짜 매집이 아니라 이미 정해진 물량. 수급 가점을 상쇄하고 감점. (강의: "수급만 보면 기관대량매수=블록딜")
    _srisk = _supply_risk_news(code)
    if _srisk:
        delta = min(delta, 0.0) - 12                              # 수급 가점 무효화 + 공급악재 감점
        tag = (tag + f" ⚠️{_srisk}(가짜수급)").strip()
    _mc, _eps = _valuation(token, key, secret, code)               # ⑥ 재무 체력
    if _eps is not None and _eps < 0:                             # 적자주 → 강의: 적자 테마주보다 이익주 우선
        delta -= 12
        tag = (tag + " ⚠️적자").strip()
    if ds and ds.get("turnavg") and turn >= ds["turnavg"] * 2:    # ① 평소比 거래대금 2배↑(자금 신규 유입)
        delta += 6
        tag = (tag + " 💵대금급증").strip()
    _hi20 = ds.get("hi20") if ds else 0
    if _hi20 and px >= _hi20 * 0.99:                              # ④ 전고점 근접/돌파(신고가 흐름)
        delta += 6
        tag = (tag + " 📈전고돌파").strip()
    # [7.151] 사용자 요청 — NXT 미거래 종목 가점. 7.150 버그수정 후 실측된 --analyze 청산타이밍 데이터:
    #   NXT미거래가 NXT거래 대비 시초가·익일고가·종가 전 구간에서 우위(예: 익일고가 평균 +4.6% vs +2.3%,
    #   NXT거래는 밤 재료가 NXT에 선반영돼 9시 갭이 작아지는 반면 미거래는 풀갭이 살아있기 때문으로 추정).
    #   미확인(None, 넥스트레이드 시세 조회 실패 등)은 가점 없음 — "모른다"는 "거래가능"과 다르게 취급(안전).
    if _nxt_tradable(token, key, secret, code) is False:
        delta += 6
        tag = (tag + " 🔴NXT미거래가점").strip()
    return delta, tag


def _overnight_event_risk(gemini_key, now_kst):
    """[V25.62] 사용자 요청(뉴스 소스 가이드 #6 이벤트 차단) — 밤사이(오늘 종가~익일 개장 09시)
    미국 핵심 이벤트(FOMC·CPI·PPI·고용보고서·연준 고위인사 연설·초대형 기업 실적) 예정 여부를
    구글검색 grounding으로 실제 확인. 종배(오버나이트) 확정픽 발송 전 게이트 — 있으면 확정픽 대신
    관찰목록(그림자 로깅)으로 전환해 오버나이트 리스크를 피한다. 반환 (has_event, detail).
    키 없음/검색 실패/미래착각 응답이면 보수적으로 (False, '') — 과도한 발송 억제 방지."""
    if not gemini_key:
        return False, ""
    _today = now_kst.strftime("%Y-%m-%d(%a)")
    _prompt = (f"오늘은 {_today}, 한국시간(KST) 기준이다. 지금부터 내일 한국 증시 개장 시각(오전 9시)까지 "
               "사이에 아래 중 확정적으로 예정된 미국발 핵심 이벤트가 있는지 구글 검색으로 실제 확인해줘:\n"
               "- FOMC 정례회의 결과·점도표 발표\n- 미국 CPI·PPI 발표\n- 미국 고용보고서(비농업고용지표)\n"
               "- 파월 연준 의장 등 연준 고위인사의 예정된 공개 연설\n- 엔비디아 등 시가총액 최상위권 기업의 실적 발표\n\n"
               "출력은 정확히 아래 한 줄 형식만(그 외 설명 금지):\n"
               "이벤트: (있으면 '이벤트명 · HH:MM(한국시간)' 형식으로, 여러 개면 세미콜론으로 구분 / 확정된 게 없으면 '없음')")
    _resp = _gemini_grounded(gemini_key, _prompt, diag=False)
    if not _resp or _is_future_confused(_resp):
        return False, ""
    import re as _re5
    _m = _re5.search(r"이벤트\s*[:：]\s*(.+)", _resp)
    _txt = (_m.group(1) if _m else _resp.splitlines()[0]).strip()
    if not _txt or _txt[:2] == "없음" or _txt in ("-", "無"):
        return False, ""
    return True, _txt[:120]


def check_macro_event_brief(now_kst, state, token_tg, chat_id, gemini_key, kis_key=None, kis_secret=None, kis_on=True):
    """[V26.1] 사용자 요청 — FOMC/CPI 등 예정 이벤트를 '동결=매수·인상=매도' 식 이분법으로 보지 말고
    결과×가이던스 조합의 조건부 대응으로 준비하라는 학습 프레임 반영. 새로 스캔하지 않고 기존
    _overnight_event_risk(오버나이트 종배 게이트용으로 이미 만든 이벤트 감지)를 그대로 재사용해,
    감지되면 마감복기 시점(15:35~15:50)에 하루 1회 대응 체크리스트를 미리 발송. 예측이 아니라
    '무엇을 확인해야 하는지'만 안내 — check_dolpanty_pick은 이 이벤트를 이미 오버나이트 확정픽
    차단 사유로 쓰고 있으므로(중복 로직 아님, 같은 감지를 사용자 안내용으로 한 번 더 소비).
    [V26.2] 사용자 요청("분석→종목선정까지 물 흐르듯") — 다만 거시 서사만으로 새 종목을 찍어내는
    예측 로직은 추가하지 않는다(구조적으로 불가능하다고 이미 여러 번 확인됨). 대신 기존에 검증된
    거래대금랭킹(_volume_rank)+재료등급(_news_grade)+비과열(_ma20_disparity)을 그대로 재사용해
    '오늘 이미 조건을 충족한 종목' 스냅샷만 붙인다 — 최종 매수 확정은 여전히 종배픽/시가배팅의
    별도 게이트를 통과해야 한다(이 스냅샷은 참고용 관찰 목록일 뿐 확정픽이 아님)."""
    if not gemini_key:
        return
    m = now_kst.hour * 60 + now_kst.minute
    if not ((15 * 60 + 35) <= m <= (15 * 60 + 50)):
        return
    today = now_kst.strftime("%Y%m%d")
    if state.get("macro_event_brief_day") == today:
        return
    state["macro_event_brief_day"] = today          # 이벤트 없어도 오늘은 1회 확인 완료(중복조회 방지)
    has_event, detail = _overnight_event_risk(gemini_key, now_kst)
    if not has_event:
        return
    _cand_txt = ""
    if kis_on and kis_key and kis_secret:
        try:
            _tok = kis_token(kis_key, kis_secret)
            _cands = []
            for s in _volume_rank(_tok, kis_key, kis_secret, top=25):
                _ng, _nbad = _news_grade(s["code"])
                if _nbad or _ng not in ("S", "A", "T"):
                    continue
                _disp = _ma20_disparity(_tok, kis_key, kis_secret, s["code"], s["px"])
                if _disp is not None and _disp >= DISP_WARN:
                    continue
                _cands.append((s, _ng))
                if len(_cands) >= 3:
                    break
            if _cands:
                _lines = "\n".join(
                    f"  · {s['name']}({s['code']}) {s['px']:,}({s['chg']:+.1f}%) · 재료{ng} · "
                    f"거래대금 {s['turnover']/1e8:,.0f}억"
                    for s, ng in _cands)
                _cand_txt = (f"\n\n📋 오늘 조건 충족(거래대금 상위+재료+비과열) 후보:\n{_lines}\n"
                             "※ 확정픽 아님(예측 아님) — 사건→산업→기업까지 연결한 참고 스냅샷일 뿐, "
                             "최종 매수는 종배픽/시가배팅의 별도 확정 게이트를 통과해야 함")
        except Exception:
            pass
    _msg = (f"🗓️ [이벤트 브리핑] 밤사이 핵심 일정 감지: {detail}\n\n"
            "결과 하나로 방향을 단정하지 말고 아래 4가지를 같이 확인하세요(동결=매수·인상=매도 이분법 금지):\n"
            "① 정책결정: 동결/25bp/50bp — 시장 예상과 일치했나?\n"
            "② 성명서: 물가·고용·위험 요인 표현이 강화됐나 완화됐나?\n"
            "③ 점도표·전망(있으면): 향후 경로가 예상보다 매파적/비둘기적인가?\n"
            "④ 시장 반응: 10년물 금리·달러·나스닥이 같은 방향으로 안정되는지\n\n"
            "※ 제목보다 ④가 실제 대응 신호 — 종배 오버나이트 확정픽은 이 이벤트 때문에 이미 관망/그림자로 "
            "전환된 상태이니, 익일 개장 후 방향 확인하고 대응하세요."
            + _cand_txt)
    if send_telegram(token_tg, chat_id, _msg):
        print(f"[이벤트브리핑] 발송 완료 — {detail}")


def check_dolpanty_pick(token, key, secret, now_kst, state, token_tg, chat_id, sev=1, nq=None, force=False,
                        gemini_key=None, data_state="ok"):
    """[V20.4] 종가베팅 픽 — 거래대금 상위 중 20MA↑·비과열(등락<7·이격<7)·악재無 자동 선정.
    창을 15:05~19:50로 확대(정규장 마감~NXT 야간). 종목 선정은 정규장 거래대금 랭킹 기준이나,
    NXT 시간대(18:00~19:50)엔 각 후보의 현재가를 NX(넥스트레이드)로 실시간 갱신 — 종가 아닌 실시간가로 판정.
    force=True: 시간창·당일락 무시(수동 강제). 리스크오프(sev2)면 관망.
    data_state: compute_macro()의 4번째 반환값("ok"/"partial"/"outage") — sev=2가 진짜 리스크오프인지
    야후파이낸스 등 지표 조회 자체가 실패한 'outage'인지 구분해 메시지를 다르게 보내기 위함
    (실사용 로그에서 NQ=F·^SOX·NVDA 등 전종목이 동시에 "possibly delisted"로 실패해 sev=2가 됐는데
    텔레그램엔 "리스크오프"라고 나가서 실제 시황과 무관한 메시지로 오인될 수 있음이 확인됨)."""
    m = now_kst.hour * 60 + now_kst.minute
    # 정규장 마감권(15:05~15:30) 또는 NXT 야간(18:00~19:50). 그 사이 휴장 갭(15:30~18:00)은 스킵.
    if not force and not (((15 * 60 + 5) <= m <= (15 * 60 + 30)) or ((18 * 60) <= m <= (19 * 60 + 50))):
        return
    _in_nxt = (18 * 60) <= m <= (19 * 60 + 50)       # NXT 야간창이면 실시간 NX가로 갱신
    today = now_kst.strftime("%Y%m%d")
    if not force and state.get("dolpanty_pick_day") == today:      # 당일 1회(flip-flop 방지)
        return
    # [V20.9] 리스크오프(sev2)여도 그림자 로깅은 계속 — "관망이 옳았나(상위주가 익일 빠졌나)" 검증 데이터.
    #   발송은 관망 그대로, 아래 스캔 후 그림자만 기록하고 리턴.
    cands = []
    raw = []                                          # [검증] 필터 통과 여부 무관 거래대금 상위(그림자 로깅용)
    _budget = 0
    _brief = _recent_brief_codes(now_kst)             # [V24.7] 최근 브리핑 테마(선행) — 종배 우선 유니버스
    _seen = set()                                     # 이미 스코어링한 종목(브리핑 보강 루프 중복 방지)
    # [V25.44] 아침 팩트체크 강등/제외 종목 회피 — 선반영·억지테마·D등급으로 걸러진 종목은 종배 후보 배제
    _fc_avoid = set()
    try:
        _fa = state.get("factcheck_avoid") or {}
        if _fa.get("codes") and (int(now_kst.timestamp()) - int(_fa.get("ts", 0))) < 4 * 24 * 3600:
            _fc_avoid = {str(c).zfill(6) for c in _fa["codes"]}
    except Exception:
        pass
    for s in _volume_rank(token, key, secret, top=40):
        cd, nm, px, chg, turn = s["code"], s["name"], s["px"], s["chg"], s["turnover"]
        if not px or not turn:
            continue
        if any(k in str(nm) for k in _EARLY_ETF_KW):
            continue
        if cd in _fc_avoid:                          # [V25.44] 팩트체크 강등(선반영·억지테마·D) → 종배 배제
            continue
        if turn < 50_000_000_000:                    # 거래대금 500억 미달 컷
            continue
        if _in_nxt:                                  # NXT 야간 — 종가 대신 넥스트레이드 실시간가로 갱신
            _npx, _nchg, _nturn = _price_and_turnover(token, key, secret, cd, mrkt="NX")
            if _npx:
                px, chg = _npx, _nchg                # 현재가·등락은 NXT 실시간(거래대금은 정규장 랭킹 유지)
        raw.append({"code": cd, "name": nm, "px": px, "chg": chg, "turn": turn})
        if sev == 2:                                 # 리스크오프 — raw(그림자용)만 모으고 스코어링 스킵
            continue
        if chg >= 7.0:                               # 이미 과열 — 추격 금지
            continue
        if chg < -2.0:                               # 하락 과대(떨어지는 칼) — 종배 제외
            continue
        _budget += 1
        if _budget > 24:                             # API 절약(루프당 일봉조회 상한)
            break
        ds = _daily_setup(token, key, secret, cd, px)
        if not ds or not ds.get("ma20"):
            continue
        disp = ds["disp"]
        if px <= ds["ma20"]:                          # 20MA↑ 필수(종배 정석)
            continue
        if disp >= DISP_WARN:                               # 20MA 이격 과열
            continue
        ng, nbad = _news_grade(cd)                    # 악재 종목 제외
        if nbad:
            continue
        score = 40.0                                  # 거래대금 관문 통과 기본
        if ds.get("above5"):
            score += 8
        if ds.get("kij_cross"):
            score += 12
        elif ds.get("kij_near"):
            score += 6
        # [V24.3] 재료(뉴스·테마) 가점 대폭↑ — 데이터상 브리핑(재료·선행)이 종배픽(거래대금·후행)보다 승률 3배.
        #   종배도 재료 있는 종목을 우선하도록 S/A 가점을 2배로.
        if ng == "S":
            score += 20
        elif ng == "A":
            score += 12
        if 0 <= disp <= 3:                            # 20일선 눌림 근처(과열 아닌 초입) 가점
            score += 5
        # [V24.3] 초대형주 페널티 — 거래대금 초상위 대형주(삼성/하이닉스급)는 지수종속·갭 작아 종배 부적합.
        if turn >= 300_000_000_000:                   # 3천억↑ = 초대형(지수 대장주)
            score -= 12
        # [V24.7→V25.55 가중치↑] 브리핑 테마 가점 — 종배 재설계 핵심. 검증된 선행 신호와 겹치면 강한 우선순위.
        #   (사용자 요청: 저녁뉴스 품질 개선 후 브리핑 우선순위를 더 세게 반영 — 25→35)
        _isbrief = cd in _brief
        if _isbrief:
            score += 35
        # [V25.34] 강의 1강 반영 — 수급 연속성·재무(적자감점)·거래대금 상대증가·전고점 가감점
        _ex, _extag = _pick_extra_score(token, key, secret, cd, px, turn, ds)
        score += _ex
        if ng not in ("S", "A"):                       # [V25.42] 재료 미확인 점수 상한 49(<발송임계 50) —
            score = min(score, 49.0)                   #   브리핑겹침·수급만으로 99점 원톱 되던 것 차단(흥구석유式).
            #   → 확정픽/분산 자격 없음, 그림자로만 검증. 강의 2강: 종배 핵심=재료 지속성
        _seen.add(cd)
        cands.append({"code": cd, "name": nm, "px": px, "chg": chg, "turn": turn, "disp": disp,
                      "score": score, "ng": ng, "brief": _isbrief, "xtag": _extag})
    # [V24.7] 브리핑 테마 보강 — 거래대금 top40에 아직 안 든 선행 테마주도 종배 후보로.
    #   종배픽이 진 이유=후행 대형주만 담아서. 선행 테마주는 거래대금 낮아도(500억 floor 면제) 넣는다.
    if sev != 2:
        for _bc, _bn in _brief.items():
            if _bc in _seen or _budget > 30:
                continue
            if _bc in _fc_avoid:                        # [V25.44] 팩트체크 강등 종목은 브리핑 유니버스여도 배제
                continue
            _bpx, _bchg, _bturn = _price_and_turnover(token, key, secret, _bc,
                                                       mrkt=("NX" if _in_nxt else "J"))
            if not _bpx or _bchg is None:              # [V24.9] 등락 미확인이면 컷(과거: chg=0.0으로 위장돼 급락 우회)
                continue
            if _bchg >= 7.0 or _bchg < -2.0:           # 과열·급락 컷(본 루프와 동일)
                continue
            _budget += 1
            _bds = _daily_setup(token, key, secret, _bc, _bpx)
            if not _bds or not _bds.get("ma20") or _bpx <= _bds["ma20"]:  # 20MA↑ 필수
                continue
            _bdisp = _bds["disp"]
            if _bdisp >= DISP_WARN:
                continue
            _bng, _bnbad = _news_grade(_bc)
            if _bnbad:
                continue
            _bscore = 40.0 + 35                        # 기본 + 브리핑(선행) 가점(V25.55 가중치↑, 위 본루프와 동일)
            if _bds.get("above5"):
                _bscore += 8
            if _bds.get("kij_cross"):
                _bscore += 12
            elif _bds.get("kij_near"):
                _bscore += 6
            if _bng == "S":
                _bscore += 20
            elif _bng == "A":
                _bscore += 12
            if 0 <= _bdisp <= 3:
                _bscore += 5
            _bex, _bextag = _pick_extra_score(token, key, secret, _bc, _bpx, _bturn or 0, _bds)
            _bscore += _bex
            if _bng not in ("S", "A"):                  # [V25.42] 재료 미확인 점수 상한 49(<발송임계)
                _bscore = min(_bscore, 49.0)
            _seen.add(_bc)
            cands.append({"code": _bc, "name": _bn or "", "px": _bpx, "chg": _bchg or 0.0,
                          "turn": _bturn or 0, "disp": _bdisp, "score": _bscore,
                          "ng": _bng, "brief": True, "xtag": _bextag})

    def _log_shadow(exclude=()):
        # [검증] 그림자 픽 — "우리가 뽑을 뻔한 후보"를 텔레그램 없이 로깅. 대시보드 백필이 익일 갭 대조.
        #   [V22.9] 점수 있는 후보(cands) 우선 — 매일 삼성/하이닉스 거래대금 top만 찍히던 문제 해결.
        #   cands 있으면 점수 상위(실제픽 제외)를, 없으면(리스크오프/미형성) 거래대금 상위로 폴백.
        if cands:
            _pool = sorted(cands, key=lambda c: c["score"], reverse=True)
        else:
            # [V25.11] 폴백도 초대형주(3천억↑ 지수 대장주) 제외 — 만년 삼성/하이닉스만 찍히던 노이즈 차단.
            #   종배로 뽑을 일 없는 종목을 그림자에 남기면 검증 데이터가 오염됨. 없으면 로깅 스킵.
            _pool = sorted([x for x in raw if x["turn"] < 300_000_000_000],
                           key=lambda x: x["turn"], reverse=True)
        _sh = [c for c in _pool if c["code"] not in exclude][:3]
        for c in _sh:
            _log_pick(now_kst, c["code"], c["name"], 30.0, c["px"], nq, "dolpanty_shadow")
        if _sh:
            print(f"[종배픽] 그림자 로깅 {len(_sh)}종({'NXT실시간' if _in_nxt else '종가'}): "
                  + ", ".join(f"{c['name']} {c['px']:,}({c['chg']:+.1f}%)" for c in _sh))

    if sev == 2:                                     # [V20.9] 리스크오프 — 관망 발송 + 그림자만 로깅(검증 유지)
        _log_shadow()
        if data_state == "outage":
            # [실사용 발견] 야후파이낸스 지표(나스닥·SOX·유가 등) 전체 조회 실패로 sev=2가 된 경우.
            # 실제 리스크오프인지 알 수 없는 상태라 '리스크오프'라고 단정하면 오해를 일으킴 — 구분 발송.
            _msg = ("🌒[종배] 매크로 지표(야후파이낸스) 조회 실패로 판단 보류 — "
                    "실제 리스크오프 여부 불명, 데이터 소스 장애로 종가베팅 스킵(현금 방어).")
        else:
            _msg = ("🌒[종배] 오늘은 리스크오프 — 종가베팅 관망(현금 방어). "
                    "매크로 🟢 전환·낙폭 진정 후 재산출.")
        if send_telegram(token_tg, chat_id, _msg):
            state["dolpanty_pick_day"] = today
        print(f"[종배픽] {'데이터 장애' if data_state == 'outage' else '리스크오프'} 관망 — 그림자만 로깅")
        return
    if not cands:
        _log_shadow()                                # 관망 날에도 검증 데이터 축적
        if send_telegram(token_tg, chat_id,
                         "🌒[종배] 후보 미형성 — 거래대금 500억↑·20MA↑·비과열 통과 종목 없음(관망)."):
            state["dolpanty_pick_day"] = today
        print("[종배픽] 후보 0종 — 관망")
        return
    # [V25.35] 테마(섹터) 대장/2등 순위(강의 1·2강) — 같은 테마에 후보 2개↑ 몰릴 때(=테마 형성)만
    #   거래대금 순위로 대장 +10 / 2등 +5 / 3등↓ 후발주 -8. 단독 섹터는 중립(테마 아님).
    _by_sec = {}
    for _c in cands:
        _c["sector"] = _sector_name(token, key, secret, _c["code"])   # 이후 분산선정에서도 재사용
        if _c["sector"]:
            _by_sec.setdefault(_c["sector"], []).append(_c)
    for _sec, _members in _by_sec.items():
        if len(_members) < 2:
            continue                                                 # 단독 = 테마 아님 → 중립
        _members.sort(key=lambda c: c["turn"], reverse=True)
        for _rk, _c in enumerate(_members, 1):
            if _rk == 1:
                _c["score"] += 10; _c["theme_rank"] = "🥇대장"
            elif _rk == 2:
                _c["score"] += 5;  _c["theme_rank"] = "🥈2등"
            else:
                _c["score"] -= 8;  _c["theme_rank"] = "🔻후발"
            _c["xtag"] = (_c.get("xtag", "") + " " + _c["theme_rank"]).strip()
    cands.sort(key=lambda c: c["score"], reverse=True)
    # [V20.7] 금요일 종배 억제 — 금요일 픽은 주말(3일 밤) 홀딩이라 주말 이벤트 리스크 폭증
    #   (예: 삼성생명 금 +10%→월 -11%). 확정픽 발송 금지, 그림자만 로깅(검증 데이터 유지).
    if now_kst.weekday() == 4:                    # 월0~금4 · 금요일
        _log_shadow()
        if send_telegram(token_tg, chat_id,
                         "🌒[종배] 금요일 — 종가베팅 억제(주말 3일 홀딩=이벤트 리스크). "
                         "월요일 장 재개 후 재산출 권장."):
            state["dolpanty_pick_day"] = today
        print("[종배픽] 금요일 억제 — 주말 리스크 회피(그림자만 로깅)")
        return
    # [V25.6] 장세 판독 — 저갭 장세(종배 불리)면 임계 상향(50→60): 강한 픽만 발송, 나머지 관망.
    #   (모카 교훈: 갭 안 뜨는 장에선 종배 자체를 쉬어라. 데이터로 장세 감지해 자동 억제.)
    _regime = _regime_detect(token, key, secret, now_kst)
    _thr = 60 if _regime["state"] == "lowgap" else 50
    if cands[0]["score"] < _thr:
        _log_shadow()
        _rmsg = (f" · {_regime['tag']}" if _regime.get("tag") else "")
        if send_telegram(token_tg, chat_id,
                         f"🌒[종배] 확정픽 없음 — 최상위({cands[0]['name']} {cands[0]['score']:.0f}점) "
                         f"기준({_thr}점) 미달{_rmsg}. 강한 셋업 아님(관망).\n{_regime['text']}"):
            state["dolpanty_pick_day"] = today
        print(f"[종배픽] 확정픽 없음 — 최고 {cands[0]['name']}({cands[0]['score']:.0f}) < {_thr} · {_regime['state']} · 관망")
        return
    pick = cands[0]
    # [V23.2] 분산 후보는 '다른 섹터'로 — 같은 섹터면 동반 갭다운이라 분산 효과 없음(사용자 룰).
    _pick_sec = pick.get("sector") or _sector_name(token, key, secret, pick["code"])
    pick["sector"] = _pick_sec
    _used_sec = {_pick_sec} if _pick_sec else set()
    div = []
    for c in cands[1:]:
        if c["score"] < _thr:                        # [V25.10] 분산 후보도 장세 임계(_thr) 적용 — 저갭엔 약한 분산 금지
            continue
        _csec = c.get("sector") or _sector_name(token, key, secret, c["code"])
        if _csec and _csec in _used_sec:            # 이미 담은 섹터(원톱 포함) → 스킵
            continue
        c["sector"] = _csec
        div.append(c)
        if _csec:
            _used_sec.add(_csec)
        if len(div) >= 2:
            break
    _mat = {"S": "🔥재료 강함(S급)", "A": "🟢재료 있음(A급)"}.get(pick["ng"], "⚠️재료 미확인")
    # [V25.34] 익일 무효화 조건(강의 2강 필수 출력항목 ④) — 전일 저점 기준 + 시초가 이탈 + 재료 훼손.
    #   손절도 고정 -2% 대신 '전일 저점 이탈'을 무효화 가격으로(변동성 반영), −3% 상한으로 캡.
    _pds = _daily_setup(token, key, secret, pick["code"], pick["px"])
    _plow = (_pds or {}).get("prevlow") or 0
    if _plow and _plow < pick["px"]:
        _stop = max(int(_plow), int(pick["px"] * 0.97))   # 전일저점/−3% 中 높은쪽(무효화 가격)
    else:
        _stop = int(pick["px"] * 0.98)
    _stoppct = (_stop / pick["px"] - 1) * 100
    _t1 = int(pick["px"] * 1.03)
    _invalidate = ("\n🚫 익일 무효화(즉시 청산): ①9시 시초가 이탈 "
                   + (f"②전일 저점 {int(_plow):,} 이탈 " if _plow else "②전일 저점 이탈 ")
                   + "③재료 뒤집는 공시/뉴스(논리 훼손)")
    _pbasis = "NXT 실시간가" if _in_nxt else "종가"       # 가격 기준 표기
    # [V21.7] 확정픽 AI 뉴스판정(Gemini) — 최종 1종만 뉴스 본문 읽어 오버나이트 적합성 첨부(비용 미미)
    _ai_news = ""
    try:
        _ai_news = _gemini_stock_news_verdict(gemini_key, pick["code"], pick["name"])
    except Exception:
        pass
    # [V22.6] 관심종목 10대 기준(사용자 매매원칙) 자동 체크 첨부
    _wl = ""
    try:
        _wlp = _watchlist_check(token, key, secret, pick["code"], pick["px"], pick["chg"],
                                pick["turn"], pick["ng"])
        if _wlp:
            _wl = f"\n📋 관심기준 {len(_wlp)}개 충족: {'·'.join(_wlp)}"
    except Exception:
        pass
    # [V23.4 종배룰 #3] 외인·기관 수급 방향
    _sup = ""; _supply_neg = False
    try:
        # [실전투자 점검] distinguish_fail=True로 조회실패(None)와 실제 0 순매수를 구분 —
        # 예전엔 _investor_est가 실패해도 (0,0)을 반환해 이 None 체크가 죽은 코드였음.
        _f, _o = _investor_est(token, key, secret, pick["code"], distinguish_fail=True)
        if _f is None or _o is None:
            raise ValueError("수급 데이터 없음")
        _fa, _oa = _f * pick["px"] / 1e8, _o * pick["px"] / 1e8
        _supply_neg = (_f + _o) < 0
        _sup = f"\n💰 수급: 외인 {_fa:+.0f}억 · 기관 {_oa:+.0f}억" + (" ✅유입" if not _supply_neg else " ⚠️이탈")
    except Exception:
        # [V24.9] 수급 조회 실패를 조용히 '이상무'로 넘기지 말고 명시(사람이 소액·확인 판단)
        _sup = "\n💰 수급: ⚠️미확인(조회 실패 — 개장 후 외인/기관 직접 확인·소액 대응)"
    # [V23.6] 자기모순 방지 — AI뉴스가 '부적합/악재'거나 수급 이탈이면 확정픽(매수) 강등 → 관망.
    #   (SK스퀘어 실패 케이스: AI '부적합'인데 확정픽 발송 → 다음날 하락. 데이터로 검증된 강등 규칙.)
    _ai_bad = ("부적합" in _ai_news) or ("악재" in _ai_news)
    # [V25.12 B] 저갭 장세에선 '재료 없는 종배' 금지 — 이 장에서 갭 나는 건 강한 개별 재료(공시·실적·브리핑)뿐.
    #   무재료(ng 없음 + 브리핑 아님) 픽은 저갭 장세에 오버나이트 근거 없음 → 강등(관망).
    _regime_block = (_regime["state"] == "lowgap"
                     and pick.get("ng") not in ("S", "A") and not pick.get("brief"))
    # [V25.42] 재료 미확인 원톱 강등 — 브리핑 겹침만으로 재료 없이 원톱 확정되던 문제(흥구석유式).
    #   강의 2강: 종배 핵심=재료 지속성. 재료 미확인(ng none)은 원톱 자격 없음 → 관망(분산 후보로는 잔존).
    _nograde_block = pick.get("ng") not in ("S", "A")
    # [V25.62] 사용자 요청 — 밤사이 FOMC·CPI 등 핵심 이벤트 예정이면 오버나이트 확정픽 자체를 만들지 않는다
    # (재료가 아무리 좋아도 밤사이 방향이 이벤트에 뒤집힐 수 있음 → 확정픽 대신 관찰목록/그림자로만 전환).
    _event_risk, _event_detail = _overnight_event_risk(gemini_key, now_kst)
    # [지시서 반영] 위 5개 불리언(기존 로직 그대로, 새로 추가한 신호 없음)을 entry_status
    # 상태머신에 넣어 재표현 — "ELIGIBLE이 아니면 강등"은 기존 `if _ai_bad or ... :`과
    # 완전히 동일한 조건(모의테스트로 동치 검증)이라 실제 발송 여부는 바뀌지 않음.
    _reasons = []
    if _ai_bad:
        _reasons.append("AI 부적합/악재")
    if _supply_neg:
        _reasons.append("수급 이탈")
    if _regime_block:
        _reasons.append("저갭 장세+무재료(갭 근거 없음)")
    if _nograde_block:
        _reasons.append("재료 미확인(오버나이트 근거 약함)")
    if _event_risk:
        _reasons.append(f"밤사이 핵심이벤트({_event_detail})")
    _entry_status, _reason_codes = _entry_status_classify(
        market_blocked=_regime_block, material_negative=_ai_bad, material_pending=_nograde_block,
        liquidity_ok=not _supply_neg, risk_plan_ok=not _event_risk, reasons=_reasons)
    if _entry_status != "ELIGIBLE":
        _why = _reason_codes
        send_telegram(token_tg, chat_id,
                      f"{SIG_WATCH}\n🌒[종배·관망·{_entry_status}] {pick['name']} {pick['px']:,} — 확정픽 강등\n"
                      f"점수 {pick['score']:.0f}이나 {'·'.join(_why)}로 오버나이트 부적합 → 매수 보류(관망).{_ai_news}{_sup}\n"
                      + (f"⚠️ 밤사이 이벤트 리스크 — 후보로만 저장, 익일 개장 후 재확인 권장\n" if _event_risk else "")
                      + f"※ 기술적 셋업은 있으나 " + ("이벤트 리스크" if _event_risk and not (_ai_bad or _supply_neg) else "뉴스/수급이 반대")
                      + " — 종배는 쉬는 게 정답")
        _log_shadow(exclude={pick["code"], *[c["code"] for c in div]})   # 강등돼도 검증 데이터는 남김
        _log_pick(now_kst, pick["code"], pick["name"], 30.0, pick["px"], nq, "dolpanty_shadow",
                  entry_status=_entry_status, reason_codes=_reason_codes)  # 강등=그림자
        state["dolpanty_pick_day"] = today
        print(f"[종배픽] 확정픽 강등(관망·{_entry_status}) — {pick['name']}: {'·'.join(_why)}")
        return
    # [V25.17] NXT 거래 여부 판별 → 태그·청산 가이드. 로깅 시 NXT/미거래 분리(--analyze 비교용).
    def _nxt_label(_st):
        if _st is True:
            return ("🟢NXT거래", "청산: NXT(16~20시·8시)서 +3% 뜨면 즉시(밤 재료 NXT 흡수)·안 뜨면 9시 시가")
        if _st is False:
            return ("🔴NXT미거래", "⚠️밤새 탈출 불가(풀노출)·9시 시가만 청산 — 소액·손절 철저 / 단 9시 갭엣지는 살아있음")
        return ("⚪NXT미확인", "청산: NXT 조회되면 +3%서, 아니면 9시 시가")
    _pick_nxt = _nxt_tradable(token, key, secret, pick["code"])
    _pick_sig = "dolpanty_nonxt" if _pick_nxt is False else "dolpanty"    # 미확인/거래=dolpanty
    # 통과 — 확정픽 로깅(NXT 여부별 분리 저장)
    _log_pick(now_kst, pick["code"], pick["name"], pick["score"], pick["px"], nq, _pick_sig,
              entry_status="ELIGIBLE")
    for c in div:
        _log_pick(now_kst, c["code"], c["name"], c["score"], c["px"], nq, "dolpanty_div")
    _log_shadow(exclude={pick["code"], *[c["code"] for c in div]})
    # [V23.4 종배룰 #5] 시황 선반영 판정 — 美선물 상승분을 한국이 이미 따라왔나(대형주 종배 여지)
    _mkt = ""
    try:
        _nqp = _pct("NQ=F")
        _ksp = _kospi_index_kis(token, key, secret)      # [V24.9] KIS 우선(yfinance 지연 회피)
        if _ksp is None:
            _ksp = _hist_pct("^KS11")
            if _ksp is not None and abs(_ksp) > 4.0:
                _ksp = None
        if _nqp is not None and abs(_nqp) < 0.05:        # [V25.45] 美선물 0 = 미국 휴장/데이터없음 → '지지없음' 오해 방지
            _mkt = "\n📊 시황: 🌙미국 휴장/데이터없음 — 익일 갭은 국내 수급·시초가로만 판단(美 방향 참고 불가)"
        elif _nqp is not None and _ksp is not None:
            _mhead = f"\n📊 시황: 美선물 {_nqp:+.1f}% vs 코스피 {_ksp:+.1f}%"
            if _nqp > 0.3 and _ksp >= _nqp * 0.8:
                _mkt = _mhead + " → ⚠️선반영(지수 이미 따라옴·대형주 종배 여지↓)"
            elif _nqp > 0.5 and _ksp <= 0.1:
                _mkt = _mhead + " → 🔴갭하락 위험(美↑ 한국 보합)"
            elif _nqp <= 0.1 and _ksp >= 0.5:            # 미국 지지 없이 한국만 올랐다 = 갭 여지 적음
                _mkt = _mhead + " → ⚠️한국 단독 상승(美 지지 없음·다음날 갭 여지↓)"
            elif _nqp > 0 and _ksp < _nqp * 0.5:
                _mkt = _mhead + " → 🟢여지 있음(한국 덜 따라옴·내일 갭업 여지)"
            else:
                _mkt = _mhead
    except Exception:
        pass
    _psec_txt = f"[{_pick_sec}] " if _pick_sec else ""
    _brief_tag = " 🎯브리핑테마(선행)" if pick.get("brief") else ""   # [V24.7] 재설계: 브리핑 겹침 표시
    _elite_j = " ⭐정예" if ((pick.get("ng") in ("S", "A") or pick.get("brief")) and not _supply_neg) else ""
    _ntag, _nguide = _nxt_label(_pick_nxt)
    _divtxt = ("\n🌒 분산(다른 섹터): "
               + " · ".join(f"{c['name']}[{c.get('sector','')}]{(' '+c['theme_rank']) if c.get('theme_rank') else ''} "
                            f"{c['px']:,}({c['chg']:+.1f}%)"
                            for c in div)) if div else "\n🌒 분산: 다른 섹터 후보 없음(원톱만)"
    _prank = f" {pick['theme_rank']}" if pick.get("theme_rank") else ""   # 원톱 테마 순위
    # [V26.1] 판정 태그 — 여기 도달했다는 건 이미 _nograde_block(ng not in S/A)에서 걸러진 뒤라 ng는 항상 S/A,
    # 후보 스코어링 자체가 '비과열(이격<7)'을 요구하므로 price_bad=False.
    _v = _verdict_tag(pick.get("ng"), price_bad=False)
    if send_telegram(token_tg, chat_id,
                     f"{SIG_BUY}\n🌒[종배·오버나이트·판정{_v}·ELIGIBLE] 확정픽 {_psec_txt}{pick['name']}{_prank}{_brief_tag}{_elite_j} {_ntag} "
                     f"{pick['px']:,}({pick['chg']:+.1f}%) · {_pbasis}\n"
                     f"{_mat} · 20MA 이격 {pick['disp']:+.0f}% · 점수 {pick['score']:.0f}"
                     + (f" · {pick['xtag']}" if pick.get("xtag") else "")
                     + f"{_ai_news}{_wl}{_sup}{_mkt}\n"
                     f"🧭 {_regime['text']}\n"
                     f"진입 {pick['px']:,} · 손절 {_stop:,}({_stoppct:+.1f}%·전일저점/−3%) · 익절 {_t1:,}(+3%)"
                     f"{_invalidate}"
                     f"{_divtxt}\n"
                     f"⚠️ 종가 굳는 것 확인 후 매수 · 극소액 분산(몰빵 금지)"
                     + (" · 🔵저갭장세라 소액·신중" if _regime['state'] == 'lowgap' else "") + "\n"
                     f"★{_nguide}★"):
        state["dolpanty_pick_day"] = today
        _log_signal(state, now_kst, "종배픽", pick["name"], pick["code"], pick["px"])
        state["dolpanty_pick_info"] = {"day": today, "code": pick["code"], "name": pick["name"],
                                       "px": pick["px"], "stop": _stop, "t1": _t1, "reminded": False,
                                       "ng": pick.get("ng"), "brief": bool(pick.get("brief")),
                                       "entry_status": "ELIGIBLE"}  # [V25.19] 홀딩판정용
    # [V25.17] 비교 종배픽 — 원톱과 '반대 NXT 유형' 최고 후보 1종 추가(둘 다 선정·검증 비교용).
    #   NXT거래 vs 미거래 어느 쪽 종배가 이기나 --analyze로 대조. 소액 실험.
    _used = {pick["code"], *[c["code"] for c in div]}
    _cmp = None
    for c in cands:
        if c["code"] in _used or c["score"] < _thr:
            continue
        _cst = _nxt_tradable(token, key, secret, c["code"])
        if _cst is not None and _cst != bool(_pick_nxt):     # 원톱과 반대 유형
            c["nxt"] = _cst
            _cmp = c
            break
    if _cmp:
        _ct2, _cg2 = _nxt_label(_cmp["nxt"])
        _cstop = int(_cmp["px"] * 0.98); _ct1 = int(_cmp["px"] * 1.03)
        _csig = "dolpanty_nonxt" if _cmp["nxt"] is False else "dolpanty"
        _log_pick(now_kst, _cmp["code"], _cmp["name"], _cmp["score"], _cmp["px"], nq, _csig)
        send_telegram(token_tg, chat_id,
                      f"{SIG_WATCH}\n🌒[종배·비교픽({_ct2})] {_cmp['name']} {_cmp['px']:,}({_cmp['chg']:+.1f}%) · 점수 {_cmp['score']:.0f}\n"
                      f"원톱({_ntag})과 반대 유형 — 어느 종배가 이기나 검증용 소액\n"
                      f"진입 {_cmp['px']:,} · 손절 {_cstop:,}(−2%) · 익절 {_ct1:,}(+3%)\n★{_cg2}★")
        print(f"[종배픽] 비교픽 {_cmp['name']} ({_ct2})")
    print(f"[종배픽] 후보 {len(cands)}종 · 원톱 {pick['name']}({pick['score']:.0f}·{_ntag}) · 분산 {len(div)}종")


def check_dolpanty_entry(token, key, secret, now_kst, state, token_tg, chat_id):
    """[V23.1] 종배 진입 타이밍 상시 감시 — 종가(15:23~15:30)+NXT(18:00~19:50) 동안 오늘 확정픽을
    실시간 조회해 '진입 좋은 자리'면 알림. 20분 쿨다운(스팸 방지). 8시 NXT 마감까지 커버.
    판정: 진입가 이하·안정=적정 / 이미 오름=추격주의 / 급락=갭다운주의."""
    m = now_kst.hour * 60 + now_kst.minute
    _close = (15 * 60 + 23) <= m <= (15 * 60 + 30)       # 종가 동시호가
    _nxt = (18 * 60) <= m <= (19 * 60 + 50)              # NXT 야간
    if not (_close or _nxt):
        return
    today = now_kst.strftime("%Y%m%d")
    _info = state.get("dolpanty_pick_info") or {}
    if _info.get("day") != today:
        return
    # 20분 쿨다운
    _last = _info.get("entry_ts", 0)
    if (int(now_kst.timestamp()) - int(_last)) < 20 * 60:
        return
    _base = _info["px"]                                   # 종가 확정픽 진입가 기준
    _mrkt = "NX" if _nxt else "J"
    try:
        _cur, _chg, _turn = _price_and_turnover(token, key, secret, _info["code"], mrkt=_mrkt)
    except Exception:
        _cur = None
    if not _cur:
        return
    _gap = (_cur / _base - 1) * 100                       # 종가픽 대비 현재가 괴리
    _stop = int(_cur * 0.98); _t1 = int(_cur * 1.03)
    _when = "종가 동시호가" if _close else "NXT 야간"
    if _gap <= -2.0:
        _vd = ("🔴 NXT 약세 — 갭다운 주의", f"진입가 대비 {_gap:+.1f}% 하락. 지금 잡으면 싸지만 약세 신호 — 재고 권장.")
    elif _gap <= 0.5:
        _vd = ("🟢 진입 적정 자리", f"진입가 근처({_gap:+.1f}%) — 안 비싸게 잡을 자리. 극소액·-2% 손절.")
    elif _gap <= 2.0:
        _vd = ("🟡 소폭 상승", f"진입가 대비 {_gap:+.1f}% — 살짝 올랐지만 아직 추격은 아님. 눌림 보며.")
    else:
        _vd = ("⚠️ 추격 주의", f"진입가 대비 {_gap:+.1f}% 급등 — 지금 추격 금물, 눌림 대기.")
    if send_telegram(token_tg, chat_id,
                     f"{SIG_WATCH}\n🌒⏰ 종배 진입타이밍({_when}) — {_info['name']}\n"
                     f"{_vd[0]} · 현재 {_cur:,}({_chg:+.1f}%)\n{_vd[1]}\n"
                     f"진입 {_cur:,} · 손절 {_stop:,}(−2%) · 익절 {_t1:,}(+3%) · 청산 내일 9시 시가"):
        _info["entry_ts"] = int(now_kst.timestamp())
        state["dolpanty_pick_info"] = _info
        print(f"[종배픽] 진입타이밍 알림({_when}) — {_info['name']} {_gap:+.1f}%")


def check_dolpanty_exit(token, key, secret, now_kst, state, token_tg, chat_id):
    """[V25.12 A] 종배 NXT 청산 알림 — 종배 근본문제(NXT가 오버나이트 갭을 9시 전에 흡수) 대응.
    NXT 애프터(16:00~20:00, 픽 당일)·프리마켓(08:00~08:50, 익일)에서 종배픽이 목표(+3%) 도달하면
    '9시 기다리지 말고 지금 NXT 청산'(갭은 NXT서 이미 남), 손절선 이탈이면 'NXT 손절' 알림. 픽당 1회."""
    m = now_kst.hour * 60 + now_kst.minute
    _after = (16 * 60) <= m <= (20 * 60)                  # 당일 NXT 애프터
    _pre = (8 * 60) <= m <= (8 * 60 + 50)                 # 익일 NXT 프리마켓
    if not (_after or _pre):
        return
    _info = state.get("dolpanty_pick_info") or {}
    if not _info.get("code") or _info.get("exit_done"):
        return
    today = now_kst.strftime("%Y%m%d")
    if _after and _info.get("day") != today:             # 애프터는 픽 당일만
        return
    if _pre and _info.get("day") == today:               # 프리마켓은 픽 익일(당일 픽이면 아직 애프터)
        return
    _base = _info["px"]
    _t1 = _info.get("t1") or int(_base * 1.03)
    _stop = _info.get("stop") or int(_base * 0.98)
    try:
        _cur, _chg, _ = _price_and_turnover(token, key, secret, _info["code"], mrkt="NX")
    except Exception:
        _cur = None
    if not _cur:
        return
    _g = (_cur / _base - 1) * 100
    _when = "NXT 애프터(16~20시)" if _after else "NXT 프리마켓(8시)"
    _sig = None
    if _cur >= _t1:
        _sig = ("🎯 NXT 청산 타이밍!", f"목표 +{_g:.1f}% 도달({_cur:,}) — 갭은 NXT서 이미 남. 9시 시가 기다리다 사라지기 전에 지금 익절 검토")
    elif _cur <= _stop:
        _sig = ("🔴 NXT 손절", f"진입가 대비 {_g:+.1f}%({_cur:,}) 손절선 이탈 — NXT서 손절해 밤/갭다운 리스크 차단")
    # [V25.19] 8시 프리마켓 '매도 vs 홀딩' 자동판정 — 목표(+3%)·손절 사이 애매 구간(사용자 핵심 고민).
    #   4요인: 재료질(A급) · 수급(순매수) · 선반영(+3%↑) · NXT 미거래. 픽당 1회.
    if _pre and not _sig and not _info.get("hold_judged"):
        _ng = _info.get("ng"); _isbrief = _info.get("brief")
        _strong_mat = (_ng in ("S", "A")) or _isbrief
        _sup_pos = None
        try:
            # [실전투자 점검] distinguish_fail=True — 위 _holding_judge와 동일한 죽은 코드 버그
            # (조회실패가 "수급 확인·유입"으로 잘못 표시되던 문제).
            _f, _o = _investor_est(token, key, secret, _info["code"], distinguish_fail=True)
            if _f is not None and _o is not None:
                _sup_pos = (_f + _o) >= 0
        except Exception:
            pass
        _reflected = _g >= 3.0
        _why = []
        _hold = True
        if _reflected:
            _hold = False; _why.append(f"이미 +{_g:.1f}%(선반영)")
        if not _strong_mat:
            _hold = False; _why.append("재료 약함(A급/브리핑 아님)")
        if _sup_pos is False:
            _hold = False; _why.append("수급 이탈")
        _verdict = ("🟢 9시까지 보유 (A급재료+수급+선반영無 → 9시 갭·장중 추가 여력)" if _hold
                    else "🔴 8시 NXT 매도 (" + "·".join(_why) + " → 홀딩 근거 약함)")
        _supmark = "✅유입" if _sup_pos else ("⚠️이탈" if _sup_pos is False else "미확인")
        if send_telegram(token_tg, chat_id,
                         f"{SIG_WATCH}\n🌅 종배 홀딩 판정(8시 프리마켓) — {_info['name']}\n"
                         f"현재 {_cur:,}({(_chg or 0):+.1f}%) · 진입대비 {_g:+.1f}%\n"
                         f"재료:{_ng or '없음'}{'·브리핑' if _isbrief else ''} · 수급:{_supmark} · 선반영:{'예' if _reflected else '아니오'}\n"
                         f"→ {_verdict}\n"
                         f"※ 8시 NXT 하락은 유동성 얇아 가짜일 수 있음 — 애매하면 9시 첫10분 저점 확인 후 판단(NXT 미거래 종목은 승률 낮으니 특히 소액)"):
            _info["hold_judged"] = True
            state["dolpanty_pick_info"] = _info
            print(f"[종배홀딩판정] {_info['name']} {_g:+.1f}% — {'보유' if _hold else '매도'}")
        return
    if not _sig:
        return
    if send_telegram(token_tg, chat_id,
                     f"{SIG_WATCH}\n🌙💰 종배 청산 알림({_when}) — {_info['name']}\n"
                     f"{_sig[0]} · 현재 {_cur:,}({(_chg or 0):+.1f}%)\n{_sig[1]}"):
        _info["exit_done"] = True
        state["dolpanty_pick_info"] = _info
        print(f"[종배청산] {_info['name']} {_g:+.1f}% — {_sig[0]}")


# ── [대체종배] NXT 애프터마켓 거래량이 당일 정규장 거래량을 압도하는 종목 기반 NXT 전용 픽 ──
#   [V26.5] 사용자 제보 — 증권사 MTS "순위검색 → KRX/NXT 괴리율 순위" · "당일거래 상위 → 애프터마켓
#   → 거래대금" 두 화면을 겹쳐서 후보를 뽑고 싶다는 요청으로 처음 만들었으나(당시 버전: 괴리율×
#   거래대금 교집합), 사용자가 실제 보내준 9/23 KRX/NXT 괴리율 상위 30위 원본 데이터에 동기부여
#   사례였던 종목(에스투더블유)이 아예 없는 것으로 확인됨 — 그 종목의 특징은 "가격 괴리"가 아니라
#   "NXT 거래량이 당일 총거래량을 압도"였던 것.
#   [V26.6] "NXT거래대금이 그 종목 당일 정규장 거래대금 대비 몇 배인가"(원화 금액 비율)로 1차
#   재설계했으나, 사용자가 준 9/23 엑셀 원본 데이터로 에스투더블유를 직접 대조한 결과 거래대금
#   비율은 0.43배(기준 미달)인데 거래량(주식수) 비율은 3.52배(기준 충족)로 서로 다른 결론이 남 —
#   가격×거래량인 거래대금은 등락률에 따라 왜곡되고, 사용자가 실제로 말한 건 "거래량"(주식수) 그
#   자체였음.
#   [V26.7] 그래서 원화 금액 비율이 아니라 순수 거래량(주식수) 비율로 최종 재설계.
_NXT_PREM_START, _NXT_PREM_END = 18 * 60, 19 * 60 + 50   # 넥장 후반(애프터마켓 거래량이 쌓인 뒤)
_NXT_PREM_MIN_RATIO = 1.0    # NXT거래량이 당일 정규장 거래량을 이미 넘어선(비율>1) 종목만
_NXT_PREM_ENRICH_N = 10      # [V26.18] 수급·AI뉴스·관심기준 풀체크를 붙일 상위 종목 수 —
                              # 사용자 재요청으로 3 → 10(=표시 후보 전체)으로 확대
# [지시서 반영] 사용자가 이 탭 내용을 퍼플렉시티에 분석시킨 결과 — 코드를 직접 추적해보니
# check_nxt_premium_pick은 당일 첫 루프틱(보통 18:00 직후, "nxt_prem_pick_day" 당일락) 가격으로
# 확정픽을 보내고 그날은 다시 안 돎. 즉 실제로는 "넥장 후반(막판)" 흐름을 전혀 못 본 채 창(window)
# 시작 시점 스냅샷만으로 끝남 — 퍼플렉시티가 지적한 "19:20~19:50 흐름 확인 없이 판단" 문제의
# 실제 코드상 원인. 분봉 단위 추적 전체를 새로 만드는 대신(이번 범위 밖), 픽 당시 가격을 저장해뒀다가
# 막판 창(19:20~19:50)에 한 번 더 조회해 종가대비·픽 대비 가격이 유지됐는지만 재확인하는 가벼운
# 보강을 추가(check_nxt_premium_reconfirm).
_NXT_PREM_RECONFIRM_START, _NXT_PREM_RECONFIRM_END = 19 * 60 + 20, 19 * 60 + 50
_NXT_PREM_RECONFIRM_PULLBACK_WARN = -1.5    # 픽 대비 이 이상(%) 밀리면 "되밀림" 경고
_NXT_PREM_RECONFIRM_MAX_ITEMS = 5           # 재확인 추적 상한(API 절약 — 상위 5종만)


def _nxt_prem_enrich_block(token, key, secret, gemini_key, o):
    """[V26.13] 대체종배 상위 후보용 수급(외인/기관/개인추정)·AI뉴스·관심기준 — 확정픽
    (check_dolpanty_pick)이 쓰는 함수를 그대로 재사용. 개인 순매수는 KIS가 별도로 안 주므로
    외인+기관 합산의 반대부호로 근사(추정치임을 표기). 예외는 개별 항목만 조용히 생략."""
    # [지시서 반영] check_nxt_premium_pick의 out 생성 루프에서 이미 계산해둔 값을 재사용 —
    # 여기서 다시 _investor_est를 부르면 같은 종목에 API 호출이 중복됨(ai_verdict와 동일 패턴).
    _lines = []
    _fa, _oa, _ind = o.get("supply_frgn_eok"), o.get("supply_orgn_eok"), o.get("supply_indiv_eok")
    if _fa is None or _oa is None:
        _lines.append("   💰 수급: ⚠️미확인(조회 실패)")
    else:
        _lines.append(f"   💰 수급: 외인 {_fa:+.1f}억 · 기관 {_oa:+.1f}억 · 개인(추정) {_ind:+.1f}억"
                      + (" ✅유입" if (_fa + _oa) > 0 else " ⚠️이탈"))
    # [V26.39] 매도율(사용자 제보 — 유튜브 수급 강의) — check_nxt_premium_pick에서 이미 계산해
    # o에 담아준 값을 그대로 표시만 함(추가 API 호출 없음). 1단계: 참고용 표시만, 점수 미반영.
    # [V26.40~41에서 NXT 쪽도 따로 보여주려 했으나 V26.42에서 실측 결과 이 TR은 거래소 구분이
    # 안 된다는 게 확인돼 제거 — _investor_daily 독스트링 참고.]
    try:
        _fsr, _osr = o.get("sell_ratio_frgn"), o.get("sell_ratio_orgn")
        if _fsr is not None or _osr is not None:
            _parts = []
            if _fsr is not None:
                _parts.append(f"외인 {_fsr:.0f}%")
            if _osr is not None:
                _parts.append(f"기관 {_osr:.0f}%")
            _lines.append(f"   📊 매도율(참고용·낮을수록 매수세 깨끗): {' · '.join(_parts)}")
    except Exception:
        pass
    # [지시서 반영] check_nxt_premium_pick의 out 생성 루프에서 이미 계산해둔 값을 재사용 —
    # 여기서 다시 _gemini_stock_news_verdict를 부르면 같은 종목에 Gemini 호출이 중복됨.
    _ai = o.get("ai_verdict") or ""
    if _ai:
        _lines.append("   " + _ai.strip())
    try:
        _wlp = _watchlist_check(token, key, secret, o["code"], o["nxt_px"], 0.0, o["nxt_turn"], o.get("news"))
        if _wlp:
            _lines.append(f"   📋 관심기준 {len(_wlp)}개 충족: {'·'.join(_wlp)}")
    except Exception:
        pass
    return "\n".join(_lines)


def check_nxt_premium_pick(token, key, secret, now_kst, state, token_tg, chat_id, sev=1, force=False,
                           gemini_key=None, notify=True, full_out=None):
    """[V26.7] 대체종배 — (KRX 거래대금 상위 100종 + NXT 거래대금 상위 100종을 합친 모집단, 중복제거)
    중 NXT거래대금 50억↑(노이즈 컷) AND (NXT거래량/정규장 당일거래량) 비율 1배↑(=NXT 거래량이
    당일 정규장 거래량을 이미 압도)인 종목을 비율 내림차순 최대 10종 추려 뉴스(재료) 확인 후
    종목별 당일 1회 텔레그램. 거래량(주식수) 비율 기준이라 종목 크기·가격 등락률에 좌우되지 않음.
    force=True: 시간창·당일락 무시(수동 테스트, --force-pick). 반환: 스냅샷용 리스트.
    [V26.20] 모집단을 KRX 거래대금 상위뿐 아니라 NXT 거래대금 상위도 합치도록 확장 — 사유는 아래
    참조.
    [V26.13] 사용자 요청 — 확정픽(check_dolpanty_pick)에만 있던 수급(외인/기관)·AI뉴스·관심기준
    체크리스트를 대체종배 후보에도 보고 싶다는 요청.
    [V26.18] 사용자 재요청 — "텔레그램으로 메세지도 보내주고 1위부터 10위까지만 나오게 해주고
    그에대한 뉴스나 근거이유도 함께 설명해주면 좋겠어": 후보 상한을 15→10으로 줄이고, 수급·
    AI뉴스·관심기준 풀체크(뉴스·근거이유 설명)를 상위 3종이 아니라 10종(=표시되는 후보 전체)에
    모두 붙이도록 확대. API 호출이 늘지만(Gemini 뉴스판정 등 종목당 수회 추가 호출) 수동으로
    누를 때만 발생하는 비용이라 허용.
    [V26.17] 대시보드 "내가 보고싶은 시간때" 온디맨드 새로고침 지원 — notify=False면 텔레그램 발송과
    성적표(pick_history/signal_scorecard) 기록을 모두 건너뛰고 계산만 함(장중 미확정가 기준 미리보기가
    저녁 확정픽 승률 통계와 섞이지 않게). nxt_scan_log.json(날짜별 전체 스캔 표)은 어차피 같은 날짜면
    덮어쓰므로 notify와 무관하게 항상 최신화. full_out에 리스트를 넘기면 비율순 상위 30종 전체를
    그 리스트에 채워줌(대시보드가 1~30위 전체를 보여주고 싶을 때 씀 — out은 뉴스필터 후 최대 15종뿐).
    호출 시 state에는 반드시 '매번 새로 만든 빈 dict({})'를 넘길 것 — 감시 프로세스가 쓰는 공유
    macro_watcher_state.json을 그대로 넘기면 당일락(nxt_prem_pick_day)이 온디맨드 호출로 선점되어
    저녁 정규 스캔이 당일 스킵될 수 있음."""
    m = now_kst.hour * 60 + now_kst.minute
    if not force and not (_NXT_PREM_START <= m <= _NXT_PREM_END):
        return []
    today = now_kst.strftime("%Y%m%d")
    if not force and state.get("nxt_prem_pick_day") == today:      # 당일 1회
        return []
    # [V26.20] 사용자가 실전 MTS의 "애프터마켓등락률상위"와 우리 모집단(KRX 거래대금 상위 100종)을
    # 직접 대조 — 10/3 상위 15종 중 10종이 KRX 거래대금 100위 안에 아예 없었음(낮엔 조용하다가
    # NXT에서만 크게 움직인 종목들, 에스투더블유가 9/23에 이미 보여준 것과 같은 패턴). KRX
    # 거래대금 상위만으로는 이런 종목이 후보 모집단에 원천적으로 들어오지 못해 비율 기준을
    # 아무리 조정해도 못 잡음 — NXT 거래대금 상위 100종도 같이 모집단에 합침(같은 API를
    # mrkt="NX"로 한 번 더 호출, 신규 엔드포인트 불필요). 종목코드로 중복 제거.
    _universe = {}
    for s in _volume_rank(token, key, secret, top=100):
        _universe[s["code"]] = s
    for s in _volume_rank(token, key, secret, top=100, mrkt="NX"):
        _universe.setdefault(s["code"], s)
    # [V26.21] 진단 — 정규장 마감 직후(15:31~15:40) 스냅샷과 비교해 "KRX 애프터마켓 개장 이후
    # KRX 당일 누적거래량이 저녁에도 계속 늘어나는가"를 콘솔 로그로만 확인(텔레그램 미발송,
    # 아래 필터·비율·점수 계산에는 전혀 관여하지 않음 — 순수 관측용).
    _krx_snap_data = _krx_vol_snapshot_read()
    _krx_snap = _krx_snap_data.get("vols", {}) if _krx_snap_data.get("date") == today else {}
    full_rows = []
    for s in _universe.values():
        krx_px, _kchg, _kturn, krx_vol = _price_turnover_vol(token, key, secret, s["code"], mrkt="J")
        if not krx_vol:
            continue
        _snap_vol = _krx_snap.get(s["code"])
        if _snap_vol and krx_vol > _snap_vol:
            print(f"[진단-KRX애프터영향] {s['name']}({s['code']}) 15:30직후 {_snap_vol:,}주 → 지금 "
                  f"{krx_vol:,}주 (+{krx_vol - _snap_vol:,}, {(krx_vol / _snap_vol - 1) * 100:+.1f}%)")
        nxt_px, _nchg, nxt_turn, nxt_vol = _price_turnover_vol(token, key, secret, s["code"], mrkt="NX")
        if not nxt_px or not nxt_turn or not nxt_vol or nxt_turn < _NXT_MIN_TURN:  # 50억 미달은 노이즈로 컷
            continue
        _ratio = nxt_vol / krx_vol
        # [V26.51] 사용자 지적 — "우리는 거래대금괴리율이 필요한게 아니야 거래량비율이 필요한거야".
        # V26.46에서 가격 기준 괴리율을 거래대금 기준으로 바꿨었으나, 선정 기준은 처음부터
        # 거래량비율(_ratio) 하나뿐이고 이 괴리율은 순위에 전혀 안 쓰이는 참고용 컬럼이라 사용자가
        # 혼란만 준다고 판단해 완전히 삭제 — disparity_pct 계산·저장 자체를 제거. KRX거래대금
        # (_kturn)은 NXT거래대금과 나란히 비교해보는 원시 수치로는 여전히 쓸모 있어 그대로 유지.
        # [V26.14] 사용자 제안 — "거래량비율만으로는 소형주가 유리하고, 삼성전기처럼 거래량비율은
        # 낮아도 절대 거래대금이 큰 종목을 놓친다"는 지적 반영. NXT 애프터거래대금을 절대금액이
        # 아니라 '그 종목 평소(최근 20일 평균) 정규장 거래대금 대비 몇 %인가'로도 같이 보여줘서,
        # 소형주의 거래량비율 착시와 대형주의 절대금액 착시를 둘 다 보정. _daily_setup이 이미
        # 20일평균거래대금(turnavg)을 계산하고 있어 재사용(신규 API 불필요, 함수만 추가 호출).
        _ds = _daily_setup(token, key, secret, s["code"], krx_px)
        _turnavg = (_ds or {}).get("turnavg") or 0
        _avg_turn_ratio = round(nxt_turn / _turnavg, 3) if _turnavg else None
        # [지시서 반영] 사용자가 퍼플렉시티에 종배픽 표를 분석시켰더니 "CLV(가격위치)가 높아도
        # 정규장 종가 아래일 수 있는데 그게 화면에 안 보인다"고 지적 — krx_px·nxt_px를 이미
        # 조회해놓고도 괴리율을 계산도 표시도 안 하고 있었음(V26.51에서 참고용 괴리율 컬럼을
        # 지운 적은 있으나 그건 거래대금 기준이었고, 이건 종가 대비 가격 기준으로 별개 지표).
        _premium_pct = round((nxt_px / krx_px - 1) * 100, 2) if krx_px else None
        full_rows.append({"code": s["code"], "name": s["name"], "krx_px": krx_px, "nxt_px": nxt_px,
                          "krx_turn": _kturn, "krx_vol": krx_vol,
                          "nxt_vol": nxt_vol, "nxt_turn": nxt_turn, "ratio": round(_ratio, 3),
                          "avg_turn_ratio": _avg_turn_ratio, "chg": _kchg,
                          "premium_pct": _premium_pct,
                          "pass": _ratio >= _NXT_PREM_MIN_RATIO})
    state["nxt_prem_pick_day"] = today
    full_rows.sort(key=lambda r: r["ratio"], reverse=True)
    if full_out is not None:                           # [V26.17] 대시보드 온디맨드용 — 비율순 상위 30종 그대로 전달
        full_out.extend(full_rows[:30])
    if full_rows:                                     # [V26.11] 비율 미달 포함 전체 스캔 결과를 날짜별로 남김
        try:                                           # (대시보드 "날짜별 전체 스캔" 표 — 9/23 엑셀의 자동/매일 버전)
            _nxt_scan_log_append(now_kst, full_rows[:50])
        except Exception as _nle:
            print("[대체종배] 스캔로그 저장 오류:", _nle)
    rows = [r for r in full_rows if r["pass"]]
    if not rows:
        print("[대체종배] 조건 충족 종목 없음(NXT거래대금 50억↑·거래량비율 1배↑ 동시충족 종목 없음)")
        return []
    out = []
    for r in rows:
        if len(out) >= 10:          # [V26.18] 15 → 10(사용자 재요청: "1위부터 10위까지만")
            break
        ng, nbad = _news_grade(r["code"])              # 사용자 요청: 이 후보군에 한해서만 뉴스 확인
        if nbad:
            continue
        _score = 50 + min(30, round((r["ratio"] - 1) * 15)) + (20 if ng == "S" else 12 if ng == "A" else 0)
        # [V26.17] 쌍끌이(외국인+기관 동시 순매수) 2주 이력 + 최근 거래량 추세(5일 평균 대비 배수) —
        # 사용자가 직접 승인한 추가 체크 2종. 후보(최대 10종)에만 붙여 API 호출을 제한.
        _ss2w, _ss3d = _ssangkkuli_check(_investor_daily_flow_history(token, key, secret, r["code"], now_kst))
        _vr5 = _vol_ratio_5d(token, key, secret, r["code"])
        # [V26.39] 사용자 제보(유튜브 강의 "매도율") — 순매수가 같아도 매수·매도 총량(회전)이
        # 다르면 수급의 질이 다르다는 개념. 1단계: 표시·기록만(점수 미반영) — 이 함수가 평가하는
        # 후보는 최대 10종이라 쌍끌이·거래량추세와 같은 방식으로 종목당 API 1회 추가 허용.
        # 대체종배는 18:00~19:50(정규장 마감 후)에만 돌아 inquire-investor의 "장마감 후 확정"
        # 오늘자 데이터가 이미 준비돼 있음(장중 가집계 _investor_est와 달리 확정치라 더 신뢰 가능).
        _idy = _investor_daily(token, key, secret, r["code"], days=1)
        _sr_frgn = _sell_ratio(_idy[0].get("frgn_shnu_vol"), _idy[0].get("frgn_seln_vol")) if _idy else None
        _sr_orgn = _sell_ratio(_idy[0].get("orgn_shnu_vol"), _idy[0].get("orgn_seln_vol")) if _idy else None
        # [V26.40~41] mrkt="NX"로 "진짜 NXT 수급"을 따로 보려던 시도는 [V26.42]에서 실측으로
        # 폐기됨 — 외국인/기관/개인 투자자 분류는 체결 거래소(KRX/NXT)와 무관한 개념이라 이
        # TR은 mrkt 값과 무관하게 항상 같은 데이터를 반환함(사용자가 실제 캡처로 확인: 4종목
        # 전부 "정규장"·"NXT" 수치가 완전히 동일). API 호출만 2배로 늘고 추가 정보가 없어 제거.
        # [V26.43] 사용자 재요청 — "외국인/기관 구분 없이는 (NXT 매수/매도 추정) 가능하냐" →
        # 투자자 분류 없이 그 세션 고가·저가·현재가로 매수/매도 압력을 추정하는 건 가격·거래량계
        # TR(_price_full, 7.96에서 mrkt별로 실제 다른 값을 준다고 확인된 종류)로 가능 — NXT
        # 세션의 시가·고가·저가·현재가를 조회해 Money Flow Multiplier로 근사.
        _nxt_px2, _nxt_chg2, _nxt_open, _nxt_high, _nxt_low = _price_full(token, key, secret, r["code"], mrkt="NX")
        _nxt_buy_pct = (_buy_pressure_pct(_nxt_high, _nxt_low, _nxt_px2)
                        if all(v is not None for v in (_nxt_high, _nxt_low, _nxt_px2)) else None)
        # [지시서 반영] AI뉴스판정(Gemini)은 원래도 매번 계산되고 있었으나(아래 _nxt_prem_enrich_block
        # 호출용) out에 안 담겨 대시보드(notify=False 호출)에선 그 결과가 버려지고 있었음 — 여기서
        # 미리 계산해 out에 저장하고, _nxt_prem_enrich_block에는 이 값을 그대로 넘겨 중복 호출 방지.
        _ai_verdict = ""
        if (len(out) + 1) <= _NXT_PREM_ENRICH_N or _ss3d:
            try:
                _ai_verdict = _gemini_stock_news_verdict(gemini_key, r["code"], r["name"])
            except Exception:
                pass
        # [사용자 요청] "추천 픽 종목에 대한 수급이 보였으면 좋겠다(개인/외국인/기관)" — 이것도
        # ai_verdict와 똑같은 패턴의 버그였음: _nxt_prem_enrich_block이 이미 외인/기관(+개인은
        # KIS가 안 주니 외인+기관 합산의 반대부호로 근사)을 계산하고 있었는데 텔레그램 메시지
        # 텍스트로만 쓰이고 out엔 안 담겨 대시보드(notify=False 호출)에선 버려지고 있었음.
        # API 1번(investor-trend-estimate)으로 외인·기관이 같이 나와 "복잡"하지 않음.
        _supply_frgn_eok = _supply_orgn_eok = _supply_indiv_eok = None
        if (len(out) + 1) <= _NXT_PREM_ENRICH_N or _ss3d:
            try:
                _sf, _so = _investor_est(token, key, secret, r["code"], distinguish_fail=True)
                if _sf is not None and _so is not None:
                    _supply_frgn_eok = round(_sf * r["nxt_px"] / 1e8, 1)
                    _supply_orgn_eok = round(_so * r["nxt_px"] / 1e8, 1)
                    _supply_indiv_eok = round(-(_supply_frgn_eok + _supply_orgn_eok), 1)
            except Exception:
                pass
        # [지시서 반영] entry_status — 이 함수는 원래 재료등급(S/A/T/미확인)만 알파벳으로 보여주고
        # 실제 "진입해도 되는 상태인가"는 안 보여줬음(nbad 악재만 걸러내는 이진 필터뿐). 새 데이터는
        # 안 만들고 이미 계산된 ng(재료등급)·premium_pct(7.125)만으로 재표현 — 후보가 out에 포함되고
        # 텔레그램에 발송되는지(아래 notify 분기) 자체는 그대로, ✅ELIGIBLE이 "매수하라"는 뜻은 아님
        # (기존에도 메시지 말미에 "확정픽 아님 — 진입은 개별 검토 후 결정"이라고 명시돼 있었음).
        _material_pending = ng not in ("S", "A")
        _premium_pct = r.get("premium_pct")
        _price_ok = _premium_pct is not None and _premium_pct >= 0
        _reason_codes = []
        if _material_pending:
            _reason_codes.append("재료 미확인(S/A 아님)")
        if not _price_ok:
            _reason_codes.append("종가대비 음수(정규장 종가 아래)" if _premium_pct is not None
                                 else "종가대비 미확인")
        _entry_status, _reason_codes = _entry_status_classify(
            material_pending=_material_pending, price_ok=_price_ok, reasons=_reason_codes)
        out.append({"rank": len(out) + 1, "code": r["code"], "name": r["name"], "nxt_px": r["nxt_px"],
                    "krx_px": r.get("krx_px"), "premium_pct": r.get("premium_pct"),
                    "krx_vol": r["krx_vol"], "nxt_vol": r["nxt_vol"], "nxt_turn": r["nxt_turn"],
                    "nxt_turn_eok": round(r["nxt_turn"] / 1e8, 0), "ratio": round(r["ratio"], 2),
                    "avg_turn_ratio": r.get("avg_turn_ratio"),
                    "news": ng, "score": _score,
                    "ssangkkuli_2w": _ss2w, "ssangkkuli_3d": _ss3d,
                    "vol_trend_x": round(_vr5[2], 2) if _vr5 else None,
                    "sell_ratio_frgn": _sr_frgn, "sell_ratio_orgn": _sr_orgn,
                    "nxt_buy_pct": _nxt_buy_pct, "ai_verdict": _ai_verdict,
                    "entry_status": _entry_status, "reason_codes": _reason_codes,
                    "supply_frgn_eok": _supply_frgn_eok, "supply_orgn_eok": _supply_orgn_eok,
                    "supply_indiv_eok": _supply_indiv_eok})
        if notify:        # [V26.17] 온디맨드 미리보기(notify=False)는 성적표에 안 남김 — 장중
                          # 미확정가 미리보기가 저녁 확정픽 승률 통계와 섞이는 걸 방지
            _log_pick(now_kst, r["code"], r["name"], _score, r["nxt_px"], signal="dolpanty_nxtprem",
                      sell_ratio_frgn=_sr_frgn, sell_ratio_orgn=_sr_orgn,
                      entry_status=_entry_status, reason_codes=_reason_codes)
            _log_signal(state, now_kst, "대체종배", r["name"], r["code"], r["nxt_px"])  # 대시보드 "오늘 신호" 타임라인 반영
    if not out:
        print(f"[대체종배] 조건 충족 {len(rows)}종 있었으나 전부 악재 뉴스로 제외됨")
        return []
    if sev == 2:                                      # 리스크오프 — 후보 로깅은 하되 발송은 억제
        print(f"[대체종배] 리스크오프(sev=2) — 후보 {len(out)}종 확보했으나 발송 억제(로깅만)")
        return out
    _line_parts = []
    for o in out:
        _avr = o.get("avg_turn_ratio")                  # [V26.14] 평소(20일평균) 정규장 거래대금 대비 애프터거래대금 비율
        if _avr is None:
            _avr_tag = ""
        elif _avr >= 0.5:
            _avr_tag = f" · 평소대비 {_avr*100:.0f}%🔥"
        elif _avr >= 0.3:
            _avr_tag = f" · 평소대비 {_avr*100:.0f}%💪"
        elif _avr >= 0.1:
            _avr_tag = f" · 평소대비 {_avr*100:.0f}%"
        else:
            _avr_tag = f" · 평소대비 {_avr*100:.0f}%(약함)"
        # [V26.17] 쌍끌이(외국인+기관 동시 순매수) · 최근 거래량 추세 태그
        if o.get("ssangkkuli_3d"):
            _ss_tag = " · 🧲쌍끌이3일연속"
        elif o.get("ssangkkuli_2w"):
            _ss_tag = " · 🧲쌍끌이(2주내)"
        else:
            _ss_tag = ""
        _vx = o.get("vol_trend_x")
        _vol_tag = f" · 거래량 5일평균대비 {_vx:.1f}배" if _vx else ""
        # [지시서 반영] 종가대비 괴리율 — 음수면 NXT가가 아직 당일 KRX 정규장 확정종가를 못 밑돈
        # 상태(가격위치(CLV)가 높아도 종가를 회복 못했을 수 있음)라 경고 태그를 붙임.
        _prem = o.get("premium_pct")
        if _prem is None:
            _prem_tag = ""
        elif _prem < 0:
            _prem_tag = f" · 종가대비 {_prem:+.2f}%⚠️종가밑"
        else:
            _prem_tag = f" · 종가대비 {_prem:+.2f}%"
        _base = (f"{o['rank']}. {o['name']} · NXT거래량이 당일 정규장의 {o['ratio']:.1f}배"
                 f"({o['nxt_vol']:,}주 vs {o['krx_vol']:,}주) · NXT거래대금 {o['nxt_turn_eok']:,.0f}억{_avr_tag}{_prem_tag}"
                 f"{_ss_tag}{_vol_tag} "
                 f"· {('🔥재료S' if o['news']=='S' else '🟢재료A' if o['news']=='A' else '🟡테마' if o['news']=='T' else '⚪미확인')}"
                 f" · [{o.get('entry_status', '')}]")
        # [V26.18] _NXT_PREM_ENRICH_N(10) == 후보 상한(10)이라 사실상 전체 후보에 뉴스·근거이유
        # 풀체크가 붙음(사용자 재요청). ssangkkuli_3d 조건은 N을 다시 줄이게 되더라도 쌍끌이
        # 3일연속 종목만큼은 계속 풀체크되도록 남겨둠.
        if o["rank"] <= _NXT_PREM_ENRICH_N or o.get("ssangkkuli_3d"):
            _enrich = _nxt_prem_enrich_block(token, key, secret, gemini_key, o)
            if _enrich:
                _base += "\n" + _enrich
        _line_parts.append(_base)
    _lines = "\n".join(_line_parts)
    if notify:
        _sent_ok = send_telegram(token_tg, chat_id,
                      f"{SIG_INFO}\n🌙📊 대체종배 후보 — NXT 거래량이 당일 정규장을 압도한 종목 (총 {len(out)}종)\n"
                      f"{_lines}\n"
                      f"※ 확정픽 아님 — 뉴스만 확인된 후보 목록. 진입은 개별 검토 후 결정 · 신규 신호(표본 적음)")
        print(f"[대체종배] {len(out)}종 후보 발송")
        # [지시서 반영] 위 발송 시점(당일 첫 루프틱) 가격을 저장 — check_nxt_premium_reconfirm이
        # 19:20~19:50에 다시 조회해 종가대비·픽 대비 변동률을 재확인하는 데 씀.
        if _sent_ok:
            state["nxt_prem_pick_snapshot"] = {
                "date": now_kst.strftime("%Y-%m-%d"), "picked_at": now_kst.strftime("%H:%M"),
                "items": [{"code": o["code"], "name": o["name"], "nxt_px": o["nxt_px"],
                           "krx_px": o.get("krx_px"), "premium_pct": o.get("premium_pct")}
                          for o in out[:_NXT_PREM_RECONFIRM_MAX_ITEMS]],
            }
    else:
        print(f"[대체종배] {len(out)}종 후보 확인(온디맨드 미리보기 — 텔레그램 발송·성적표 기록 생략)")
    return out


NXT_PREM_RECONFIRM_LOG_FILE = os.path.join(BASE, "nxt_prem_reconfirm_log.json")


def _nxt_prem_reconfirm_log_read():
    try:
        with open(NXT_PREM_RECONFIRM_LOG_FILE, encoding="utf-8") as f:
            d = json.load(f)
            return d if isinstance(d, list) else []
    except Exception:
        return []


def _nxt_prem_reconfirm_log_append(now_kst, rows):
    """[지시서 반영] 대체종배 막판 재확인 결과 — pick_history.json(_log_pick)과는 분리된 별도
    로그. _log_pick은 (날짜,종목코드) 1행 유일성을 전제로 승률 검증에 쓰이는데, 재확인 가격으로
    같은 키에 _log_pick을 다시 부르면 이미 쌓인 확정픽 기록(진입가 기준)이 재확인 가격으로
    덮어써져 성적표가 틀어질 위험이 있음 — 그래서 nxt_scan_log.json과 같은 날짜별 append 방식의
    새 파일로 분리."""
    data = _nxt_prem_reconfirm_log_read()
    data.append({"date": now_kst.strftime("%Y-%m-%d"), "time": now_kst.strftime("%H:%M"), "rows": rows})
    data = data[-60:]
    try:
        with open(NXT_PREM_RECONFIRM_LOG_FILE, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
    except Exception as e:
        print("[대체종배 재확인] 로그 저장 오류:", e)


def check_nxt_premium_reconfirm(token, key, secret, now_kst, state, token_tg, chat_id):
    """[지시서 반영] check_nxt_premium_pick은 당일 첫 루프틱(보통 18:00 직후) 가격으로 확정픽을
    보내고 그날은 다시 안 돎 — 퍼플렉시티가 지적한 "19:20~19:50 막판 흐름을 안 보고 판단" 문제의
    실제 원인. 19:20~19:50 윈도에 당일 1회, 픽 당시 저장해둔 스냅샷의 종목들 NXT가를 다시 조회해
    종가대비·픽 대비 변동률을 재확인, 텔레그램으로 알려줌(새 매수신호 아님 — 관찰·기록용)."""
    m = now_kst.hour * 60 + now_kst.minute
    if not (_NXT_PREM_RECONFIRM_START <= m <= _NXT_PREM_RECONFIRM_END):
        return
    today = now_kst.strftime("%Y%m%d")
    if state.get("nxt_prem_reconfirm_day") == today:
        return
    _snap = state.get("nxt_prem_pick_snapshot") or {}
    if _snap.get("date") != now_kst.strftime("%Y-%m-%d"):
        state["nxt_prem_reconfirm_day"] = today     # 오늘 확정픽 자체가 없었던 날(관망 등) — 조용히 스킵
        return
    _items = _snap.get("items") or []
    if not _items:
        state["nxt_prem_reconfirm_day"] = today
        return
    _rows, _msg_lines = [], []
    for it in _items:
        _npx, _nchg, _nturn = _price_and_turnover(token, key, secret, it["code"], mrkt="NX")
        _krx_px = it.get("krx_px")
        if not _npx:
            _msg_lines.append(f"• {it['name']} — ⚠️재조회 실패(종가/거래 미확인)")
            _rows.append({**it, "reconfirm_px": None, "status": "조회실패"})
            continue
        _prem_now = round((_npx / _krx_px - 1) * 100, 2) if _krx_px else None
        _chg_since_pick = round((_npx / it["nxt_px"] - 1) * 100, 2) if it.get("nxt_px") else None
        if _prem_now is not None and _prem_now < 0:
            _status = "🔻종가이탈"
        elif _chg_since_pick is not None and _chg_since_pick <= _NXT_PREM_RECONFIRM_PULLBACK_WARN:
            _status = f"⚠️되밀림({_chg_since_pick:+.1f}%)"
        else:
            _status = "✅유지"
        _prem_txt = f"{_prem_now:+.2f}%" if _prem_now is not None else "미확인"
        _chg_txt = f"{_chg_since_pick:+.1f}%" if _chg_since_pick is not None else "미확인"
        _msg_lines.append(f"• {it['name']} — 픽 {it['nxt_px']:,} → 지금 {_npx:,}({_chg_txt}) "
                          f"· 종가대비 {_prem_txt} · {_status}")
        _rows.append({**it, "reconfirm_px": _npx, "premium_pct_now": _prem_now,
                      "chg_since_pick": _chg_since_pick, "status": _status})
    send_telegram(token_tg, chat_id,
                  f"{SIG_INFO}\n🌙⏱️ 대체종배 막판 재확인({_snap.get('picked_at', '')} 픽 → "
                  f"{now_kst.strftime('%H:%M')} 재조회)\n" + "\n".join(_msg_lines) +
                  "\n※ 새 매수신호 아님 — 픽 당시 가격이 막판까지 유지됐는지 참고용 확인")
    _nxt_prem_reconfirm_log_append(now_kst, _rows)
    state["nxt_prem_reconfirm_day"] = today
    print(f"[대체종배 재확인] {len(_rows)}종 재확인 발송")


def check_snipers(token, key, secret, now_kst, state, token_tg, chat_id, lineup, sev=1):
    """09:00~09:10 KST 창에서 라인업 거래대금이 임계 돌파 시 종목별 1회 텔레그램.
    반환: 스냅샷용 리스트 [{name,code,px,chg,turnover_eok,cap}]. state['sniper_sent']로 당일 중복 차단.
    [V16.9 다이어트] sev==2(리스크오프)면 텔레그램 발송 억제 — 규제와 모순되는 매수 신호 차단(스냅샷엔 남김)."""
    m = now_kst.hour * 60 + now_kst.minute
    # [V13.2 투트랙] 마의 구간(09:00~09:15)은 초단타 시가저격 전용 — 창을 09:15까지 확대(기존 09:10)
    in_window = (9 * 60) <= m <= (9 * 60 + 15)
    today = now_kst.strftime("%Y%m%d")
    sent = state.get("sniper_sent", {})
    if sent.get("_day") != today:               # 날짜 바뀌면 초기화
        sent = {"_day": today}
    out = []
    if not in_window:
        state["sniper_sent"] = sent
        return out
    if _regime_today(token, key, secret, now_kst, state) == "lowgap":   # [V25.26] 저갭/박스장 시가저격 억제
        # 하루 1회 안내(왜 아침 신호가 없는지)
        if not sent.get("_lowgap_note"):
            send_telegram(token_tg, chat_id,
                          "🔵[박스장] 저갭 장세 — 아침 당일단타(시가저격·진입·조기포착) 억제.\n"
                          "박스장은 아침 추격 승률 낮음(오늘 23%) → 저녁 브리핑 테마·눌림 위주로.")
            sent["_lowgap_note"] = True
        state["sniper_sent"] = sent
        return out
    for code, name in _lineup_plus_turnover(token, key, secret, lineup):
        px, chg, turn = _price_and_turnover(token, key, secret, code)
        if not px or not turn:
            continue
        need = SNIPER_LARGE if px >= SNIPER_LARGECAP_PX else SNIPER_SMALL
        cap = "대형" if px >= SNIPER_LARGECAP_PX else "중소형"
        if turn >= need:
            # [V13.2] 3분봉 전고 돌파 확인 — 태그용(기본) 또는 필수조건(SNIPER_REQUIRE_BREAKOUT=True)
            _p3h = _prev_3min_high(token, key, secret, code)
            _broke = (_p3h is not None and px > _p3h)
            if SNIPER_REQUIRE_BREAKOUT and _p3h is not None and not _broke:
                continue                        # 강제 모드: 전고 미돌파면 격발 보류
            _bk = ("3분봉 전고 돌파✅" if _broke else
                   "전고 미돌파(관망)" if _p3h is not None else "분봉 확인불가")
            out.append({"name": name, "code": code, "px": px, "chg": chg,
                        "turnover_eok": round(turn / 1e8, 0), "cap": cap, "breakout": _broke})
            if sev == 2:                        # [V16.9] 리스크오프 — 매수 신호 억제(모순 방지). 스냅샷만.
                continue
            # [V17.1] 낙폭과대 급락주(떨어지는 칼) 차단 — 거래대금만으로 격발되던 sniper에 방향 게이트 추가.
            _sdisp = _ma20_disparity(token, key, secret, code, px)
            if _sdisp is not None and _sdisp <= -10.0 and (chg or 0) < -1.0:
                continue                        # 20MA -10%↓ + 하락 중 = 시가저격 매수 보류
            if not sent.get(code):              # 당일 첫 돌파만 발송
                # [V18.3] 뉴스 재료 확인 — 악재면 시가저격 스킵, 재료 등급은 메시지에 표기
                _ng, _nbad = _news_grade(code)
                if _nbad:
                    continue                    # 악재 감지 → 시가저격 매수 보류
                _mattxt = ("🔥재료 강함(S급)" if _ng == "S" else "🟢재료 있음(A급)" if _ng == "A"
                           else "⚠️재료 미확인(기술적)")
                _stop = int(px * 0.98); _res = _recent_high(token, key, secret, code)
                if _res and _res > px:
                    _res_line = (f"🚀 돌파 홀딩 기준: {_res:,}원 (뚫으면 계속 보유)\n"
                                 f"🔻 돌파 후 하락 매도: {int(_res*0.99):,}원 (뚫었다 다시 밑이면 매도)")
                else:
                    _res_line = "🚀 신고가권(뚜렷한 저항 없음) — 고점 갱신 실패 시 매도"
                _bt = _big_trend_tag(token, key, secret, code, px)
                _sdisp = _ma20_disparity(token, key, secret, code, px)   # [V24.5] 과열이면 눌림 목표
                _pull = _pullback_levels(token, key, secret, code, px, chg) if (_sdisp is not None and _sdisp >= DISP_WARN) else ""
                # [7.152] 저성과 신호 발송 축소 — "시가저격" in MUTED_SIGNALS면 send_telegram 호출 자체를
                #   건너뜀(단락평가로 메시지 포맷팅도 생략). 로깅은 발송 여부와 무관하게 그대로 유지하되,
                #   발송 안 끈 경우엔 기존대로 실제 전송 성공 시에만 로깅(동일 가드 유지).
                if "시가저격" in MUTED_SIGNALS or send_telegram(token_tg, chat_id,
                              f"{SIG_BUY}\n🌅[아침단타·당일청산] 🎯 시가저격 (마의구간 09:00~09:15) — {name}\n"
                              f"거래대금 {turn/1e8:,.0f}억 (임계 {need/1e8:,.0f}억·{cap}) 돌파 · {_bk} · {_mattxt}{_bt}\n"
                              f"• 현재가 {px:,}원 ({chg:+.2f}%) · {now_kst.strftime('%H:%M')} KST{_pull}\n"
                              f"─── 가격표 ───\n"
                              f"🎯 매수가(현재): {px:,}원\n"
                              f"✂️ 손절가: {_stop:,}원 (−2%)\n"
                              f"{_res_line}\n"
                              f"─────────\n"
                              f"🔌 HTS 열어 금액 3종(프로그램·외인·기관) 모두 (+) 확인 → 타격"):
                    sent[code] = True
                    _log_signal(state, now_kst, "시가저격", name, code, px)
    state["sniper_sent"] = sent
    return out


def _investor_daily(token, key, secret, code, days=5, mrkt="J", _diag=False):
    """[V25.32] 종목 일별 외국인/기관 순매수 최근 N일 — inquire-investor(FHKST01010900).
    최신순 [{frgn,orgn(수량), frgn_amt,orgn_amt(금액원)}]. 수급 연속성·강도·평단 판정용. 실패 시 [].
    [V26.39] 사용자 제보(유튜브 강의 "매도율" 개념) — 매도율(매도거래량÷매수거래량) 계산용으로
    매수·매도 거래량 필드 추가. 이 TR(FHKST01010900)이 순매수 수량·금액 말고도 투자자별 매수·매도
    거래량을 각각 제공한다는 걸 KIS 공식 예제 저장소(examples_llm/domestic_stock/inquire_investor/
    chk_inquire_investor.py의 COLUMN_MAPPING)로 직접 확인함 — frgn_shnu_vol(외국인 매수 거래량)·
    frgn_seln_vol(외국인 매도 거래량)·orgn_shnu_vol·orgn_seln_vol. 기존 호출부
    (_supply_avgprice, _supply_daily_tag_from)는 frgn/orgn/frgn_amt/orgn_amt 키만 읽으므로
    새 키 추가는 기존 동작에 영향 없음.
    [V26.40] mrkt 파라미터 추가(기본값 "J"=KRX, 기존 호출부 전부 무변경) — KIS 공식 예제
    (inquire_investor.py 독스트링)에 이 TR이 fid_cond_mrkt_div_code="NX"(NXT)도 지원한다고
    명시돼 있어 대체종배 후보의 "진짜(NXT) 수급"을 보려고 시도.
    [V26.41] _diag=True면 (data, 실패사유) 튜플 반환(_daily_ohlcv와 동일 패턴) — 추가.
    [V26.42] **실측 확인 완료 — mrkt="NX"는 이 TR에서 사실상 무의미함.** 사용자가 실제
    환경에서 "정규장"과 "NXT" 두 컬럼이 4종목 전부 소수점까지 완전히 동일하게 나오는 걸
    캡처로 확인해줌 — 에러도 아니고 rt_cd=0으로 "정상 성공"하는데 "J"와 "NX"가 완전히 같은
    데이터를 반환함. 원인: 외국인/기관/개인이라는 "투자자 분류"는 체결 거래소(KRX vs NXT)가
    아니라 계좌·결제 주체 성격으로 정해지는 개념이라, 이 TR 자체가 애초에 거래소 단위로
    쪼개서 주는 구조가 아님(가격·거래량과 달리 투자자 분류는 거래소별 개념이 아님). KIS
    문서의 "NX도 지원"은 다른(가격·거래량계) TR들에 공통으로 쓰는 파라미터 설명을 그대로
    복붙해놓은 것으로 보이며, 이 TR에는 실질적으로 적용 안 됨. 그래서 check_nxt_premium_pick
    에서 mrkt="NX" 호출은 제거했음(API 호출만 2배로 늘고 추가 정보 없음) — mrkt 파라미터
    자체는 범용 인프라로 남겨둠(혹시 다른 TR에서 쓸 일 있을 수 있어 제거 안 함)."""
    def _ret(data, reason=None):
        return (data, reason) if _diag else data
    try:
        r = requests.get(f"{KIS_BASE}/uapi/domestic-stock/v1/quotations/inquire-investor",
                         headers={"authorization": f"Bearer {token}", "appkey": key,
                                  "appsecret": secret, "tr_id": "FHKST01010900"},
                         params={"FID_COND_MRKT_DIV_CODE": mrkt, "FID_INPUT_ISCD": code}, timeout=6)
        j = r.json()
        _rt = str(j.get("rt_cd", "")).strip()
        if _rt not in ("0", ""):
            return _ret([], f"API 조회 실패(rt_cd={_rt!r}, msg={j.get('msg1', '')!r})")
        raw = [x for x in (j.get("output") or []) if isinstance(x, dict)]
        if not raw:
            return _ret([], f"응답 성공(rt_cd=0)이지만 output이 비어있음(market={mrkt!r})")
        out = []
        for x in raw[:days]:
            out.append({"frgn": _to_int(x.get("frgn_ntby_qty")), "orgn": _to_int(x.get("orgn_ntby_qty")),
                        "frgn_amt": _to_int(x.get("frgn_ntby_tr_pbmn")),
                        "orgn_amt": _to_int(x.get("orgn_ntby_tr_pbmn")),
                        "frgn_shnu_vol": _to_int(x.get("frgn_shnu_vol")),
                        "frgn_seln_vol": _to_int(x.get("frgn_seln_vol")),
                        "orgn_shnu_vol": _to_int(x.get("orgn_shnu_vol")),
                        "orgn_seln_vol": _to_int(x.get("orgn_seln_vol"))})
        return _ret(out)
    except Exception as e:
        return _ret([], f"예외 발생({type(e).__name__}: {e})")


def _sell_ratio(shnu_vol, seln_vol):
    """[V26.39] "매도율"(사용자가 접한 유튜브 수급 강의 개념) = 매도거래량÷매수거래량×100.
    순매수가 같아도 총 매수·매도 규모(회전)가 다르면 수급의 '질'이 다르다는 관찰 —
    매도율이 낮을수록 저항 없이 깨끗하게 들어왔다고 해석. 매수거래량이 0(또는 미확인)이면
    0으로 나누기라 None 반환. 1단계: 관찰/표시·기록용으로만 쓰고 점수·필터에는 아직 반영
    안 함 — pick_history.json에 같이 쌓아 2단계(며칠 뒤 실제 승률과 상관관계 검증)·3단계
    (검증되면 점수 반영) 순서로 진행 예정(HANDOFF.md 참고)."""
    if not shnu_vol:
        return None
    return round((seln_vol or 0) / shnu_vol * 100, 1)


def _supply_avgprice(rows):
    """[V25.32] 외인/기관 '평단' 근사 — 최근 연속 순매수 구간의 Σ순매수금액/Σ순매수수량(원).
    강의(수급단타왕) '평단 아래서 추가매수' 규칙용. 금액필드 없거나 계산불가 시 None."""
    if not rows:
        return None
    best = None
    for k, amt_k in (("frgn", "frgn_amt"), ("orgn", "orgn_amt")):
        tot_qty = tot_amt = 0
        for row in rows:                              # 최신→과거, 순매수(+)인 날만 누적(매도전환 만나면 중단)
            q, a = row.get(k, 0), row.get(amt_k, 0)
            if q > 0 and a:
                tot_qty += q
                tot_amt += abs(a)
            else:
                break
        if tot_qty > 0 and tot_amt > 0:
            avg = tot_amt / tot_qty
            best = avg if best is None else min(best, avg)   # 더 낮은(보수적) 평단 채택
    return int(best) if best else None


def _supply_daily_tag(token, key, secret, code):
    """[V25.31] 수급 연속성·강도 태그 — 외인/기관 연속 순매수 일수 + 최근 급증. 반환 (tag, strong)."""
    return _supply_daily_tag_from(_investor_daily(token, key, secret, code, days=5))


def _supply_daily_tag_from(d):
    """[V25.32] 위와 동일하나 이미 조회한 일별수급(rows)으로 판정 — 중복 API 호출 방지."""
    if not d:
        return "", False

    def _consec(k):
        n = 0
        for row in d:
            if row.get(k, 0) > 0:
                n += 1
            else:
                break
        return n
    _fc, _oc = _consec("frgn"), _consec("orgn")
    _best = max(_fc, _oc)
    _who = "외인" if _fc >= _oc else "기관"
    # 전일대비 급증: 최신일 순매수 > 직전 3일 평균 절대값 × 2 (외인 or 기관)
    _surge = False
    try:
        for _k in ("frgn", "orgn"):
            _today = d[0].get(_k, 0)
            _prev = [abs(r.get(_k, 0)) for r in d[1:4]]
            _avg = sum(_prev) / len(_prev) if _prev else 0
            if _today > 0 and _avg > 0 and _today >= _avg * 2:
                _surge = True
    except Exception:
        pass
    if _best >= 3:
        return f" 🔥{_who}{_best}일연속매수" + ("·전일比급증" if _surge else ""), True
    if _best == 2 or _surge:
        return f" 🟢{_who}{'2일연속' if _best >= 2 else '수급급증'}", False
    return "", False


def _investor_est(token, key, secret, code, distinguish_fail=False):
    """종목 장중 외국인/기관 추정 순매수 '수량' — investor-trend-estimate. (frn_qty, org_qty).
    [실전투자 점검 발견] 기본값(distinguish_fail=False)은 기존 그대로 실패 시 (0,0) 반환 —
    이 함수를 쓰는 기존 18개 호출부 대부분은 '조회 실패=0'을 점수 보너스 미부여 정도로만 써서
    안전하지만, check_dolpanty_pick처럼 "수급 조회 실패"를 "확인된 0" 대신 명시적으로 경고해야
    하는 호출부는 distinguish_fail=True로 넘겨 실패 시 (None, None)을 받아야 함
    (기존엔 항상 (0,0)이라 '조회 실패 시 명시' 로직이 죽은 코드였음 — 진짜 실패를 실제 0 순매수와
    구분 못 하고 있었음)."""
    try:
        r = requests.get(f"{KIS_BASE}/uapi/domestic-stock/v1/quotations/investor-trend-estimate",
                         headers={"authorization": f"Bearer {token}", "appkey": key,
                                  "appsecret": secret, "tr_id": "HHPTJ04160200"},
                         params={"MKSC_SHRN_ISCD": code}, timeout=6)
        o2 = r.json().get("output2", [])
        if isinstance(o2, list) and o2:
            for row in reversed(o2):
                if isinstance(row, dict) and (_to_int(row.get("frgn_fake_ntby_qty")) or _to_int(row.get("orgn_fake_ntby_qty"))):
                    return _to_int(row.get("frgn_fake_ntby_qty")), _to_int(row.get("orgn_fake_ntby_qty"))
    except Exception:
        pass
    return (None, None) if distinguish_fail else (0, 0)


# [V26.17] "쌍끌이"(외국인+기관 동시 순매수) 판정용 — 사용자 제보: "수급에서 쌍끌이란 외국인과
# 기관이 매수가 들어왔는지를 확인하는건데... 2주 동안 3일연속 외국인과 기관이 수급이 연속적으로
# 들어왔는지 체크하는걸 말한건데"(상한가/가격제한폭과 무관함 — 처음엔 상한가로 오해했다가 정정됨).
# _investor_est(investor-trend-estimate)는 증권사 직원이 하루 중 정해진 시각에만 입력하는 장중
# 가집계라 날짜 간 비교(쌍끌이 이력)엔 부적합 — 장마감 후 확정되는 일별 데이터인
# investor-trade-by-stock-daily(FHPTJ04160001)를 대신 씀.
def _investor_daily_flow_history(token, key, secret, code, now_kst):
    """종목별 투자자매매동향(일별) — 장마감 후 확정된 일별 외국인/기관계 순매수 '수량' 이력을
    최신순으로 반환: [{"date":"YYYYMMDD","frgn":수량,"orgn":수량}, ...]. 실패 시 [].
    [V26.26] 사용자가 실제 대시보드에서 쌍끌이 후보 10종 전부가 "—"(이력 없음)로 나오는 걸
    제보 — 10종 전부 쌍끌이가 없는 건 통계적으로 부자연스러워 재점검. 이 코드베이스에
    기존에 한 번 확인된 바로 그 결함(`_price_full`·`_intraday_snapshot` 주석 참고) — rt_cd
    (API 성공여부)를 확인 안 하고 output이 비어있으면 그냥 "데이터 없음"으로만 처리해서, 레이트
    리밋 등으로 호출이 실패해도 조용히 빈 리스트를 반환해 매번 "—"로만 보이게 하고 있었을 가능성.
    rt_cd 검증과 output1/output2 둘 다 확인(어느 쪽에 일별 리스트가 오는지 라이브로 검증 못한
    상태라 둘 다 받아봄)을 추가하고, 실패 시 원인을 콘솔에 남겨 실제 원인(API 실패 vs 진짜
    쌍끌이 없음)을 구분할 수 있게 함."""
    try:
        r = requests.get(f"{KIS_BASE}/uapi/domestic-stock/v1/quotations/investor-trade-by-stock-daily",
                         headers={"authorization": f"Bearer {token}", "appkey": key,
                                  "appsecret": secret, "tr_id": "FHPTJ04160001"},
                         params={"FID_COND_MRKT_DIV_CODE": "J", "FID_INPUT_ISCD": code,
                                 "FID_INPUT_DATE_1": now_kst.strftime("%Y%m%d"),
                                 "FID_ORG_ADJ_PRC": "", "FID_ETC_CLS_CODE": ""}, timeout=6)
        j = r.json()
        _rt = str(j.get("rt_cd", "")).strip()
        if _rt not in ("0", ""):
            print(f"[진단-쌍끌이] {code} API 실패 rt_cd={_rt!r} msg={j.get('msg1', '')!r} — "
                  "이력 조회 안 됨(진짜 쌍끌이 없음이 아니라 API 호출 실패)")
            return []
        rows = j.get("output2") or j.get("output1") or []
        if isinstance(rows, dict):
            rows = [rows]
        out = []
        for row in rows:
            if not isinstance(row, dict):
                continue
            d = row.get("stck_bsop_date")
            if not d:
                continue
            out.append({"date": d, "frgn": _to_int(row.get("frgn_ntby_qty")),
                        "orgn": _to_int(row.get("orgn_ntby_qty"))})
        out.sort(key=lambda x: x["date"], reverse=True)
        if not out:
            print(f"[진단-쌍끌이] {code} rt_cd=0(성공)인데 날짜별 이력을 못 찾음 — "
                  f"output1 {len(j.get('output1') or [])}건·output2 {len(j.get('output2') or [])}건 "
                  "(필드명 불일치 의심)")
        return out
    except Exception as _e:
        print(f"[진단-쌍끌이] {code} 조회 예외: {type(_e).__name__}: {_e}")
        return []


def _ssangkkuli_check(hist):
    """'쌍끌이'(외국인+기관계 동시 순매수) 판정. hist는 _investor_daily_flow_history 반환값(최신순).
    최근 10거래일(약 2주)을 보고 (최근 10거래일 내 1회 이상 쌍끌이 여부, 3거래일 연속 쌍끌이 여부)."""
    recent = hist[:10]
    if not recent:
        return False, False
    flags = [(h["frgn"] > 0 and h["orgn"] > 0) for h in recent]
    any2w = any(flags)
    streak3 = any(flags[i] and flags[i + 1] and flags[i + 2] for i in range(len(flags) - 2))
    return any2w, streak3


# [V17.2] 종목별 프로그램매매 순매수 금액(원) — 진단(diag_program_trade)으로 실전 검증한 엔드포인트.
#   기존 program-trade-by-stock/FHPPG04650200은 rt_cd=2(FID_INPUT_DATE_1 없음)로 거부됐음 →
#   대시보드와 동일한 comp-program-trade-today/FHPPG04650101로 통일. 실값 필드: whol_smtn_ntby_tr_pbmn(원).
PROGRAM_TR_ID = "FHPPG04650101"       # 프로그램매매 종합현황(당일 시간대별). 실전 검증 완료.


def _program_net(token, key, secret, code):
    """종목 당일 프로그램 순매수 '금액(원)' — 최신 시간대(맨 앞) 누적 순매수대금. 실패 시 None."""
    try:
        r = requests.get(f"{KIS_BASE}/uapi/domestic-stock/v1/quotations/comp-program-trade-today",
                         headers={"authorization": f"Bearer {token}", "appkey": key,
                                  "appsecret": secret, "tr_id": PROGRAM_TR_ID},
                         params={"FID_COND_MRKT_DIV_CODE": "J", "FID_INPUT_ISCD": code}, timeout=6)
        j = r.json()
        rows = j.get("output") or j.get("output1") or j.get("output2") or []
        if isinstance(rows, dict):
            rows = [rows]
        for row in rows:                          # 최신(맨 앞)부터 비영 값 채택 — 이미 원(元) 단위
            if not isinstance(row, dict):
                continue
            _v = _to_int(row.get("whol_smtn_ntby_tr_pbmn"))
            if _v:
                return _v                         # whol_smtn_ntby_tr_pbmn = 프로그램 순매수 대금(원)
    except Exception:
        pass
    return None


def _program_cum(token, key, secret, code):
    """종목 당일 프로그램 누적 순매수 (금액원, 수량주) — 최신(맨 앞) 비영 행. 실패 시 (None,None)."""
    try:
        r = requests.get(f"{KIS_BASE}/uapi/domestic-stock/v1/quotations/comp-program-trade-today",
                         headers={"authorization": f"Bearer {token}", "appkey": key,
                                  "appsecret": secret, "tr_id": PROGRAM_TR_ID},
                         params={"FID_COND_MRKT_DIV_CODE": "J", "FID_INPUT_ISCD": code}, timeout=6)
        j = r.json()
        rows = j.get("output") or j.get("output1") or j.get("output2") or []
        if isinstance(rows, dict):
            rows = [rows]
        for row in rows:
            if not isinstance(row, dict):
                continue
            _a = _to_int(row.get("whol_smtn_ntby_tr_pbmn"))
            _q = _to_int(row.get("whol_smtn_ntby_qty"))
            if _a or _q:
                return _a, _q
    except Exception:
        pass
    return None, None


# [V17.3] 프로그램 누적 시간대 기록 — KIS API는 최근 수분 스냅샷만 줘 하루 시간대 분할 불가.
#   watcher가 3분마다 라인업 종목의 '누적 순매수'를 파일에 적립 → 대시보드가 오전/오후 추세 판독.
PROG_HIST_FILE = os.path.join(BASE, "program_history.json")


def log_program_history(now_kst, token, key, secret, lineup):
    """정규장(09:00~15:30) 동안 라인업 종목의 프로그램 누적 순매수를 시계열로 적립. 예외 전파 없음."""
    m = now_kst.hour * 60 + now_kst.minute
    if not ((9 * 60) <= m <= (15 * 60 + 30)):
        return
    today = now_kst.strftime("%Y%m%d")
    try:
        with open(PROG_HIST_FILE, encoding="utf-8") as f:
            hist = json.load(f)
    except Exception:
        hist = {}
    if hist.get("day") != today:
        hist = {"day": today, "codes": {}}
    codes = hist.setdefault("codes", {})
    for code, _name in lineup:
        try:
            _a, _q = _program_cum(token, key, secret, code)
        except Exception:
            _a = _q = None
        if _a is None and _q is None:
            continue
        ser = codes.setdefault(code, [])
        if not ser or (m - ser[-1][0]) >= 3:          # 최소 3분 간격 적립(중복 방지)
            ser.append([m, int(_a or 0), int(_q or 0)])
            codes[code] = ser[-200:]                   # 하루 상한
    _atomic_write_json(PROG_HIST_FILE, hist)


# [V13.2 오신호 차단] 수급 전환 격발 임계 —
#   ① 완충대: |순매수 금액| ≥ 20억 넘어야 인정(0선 근처 +0.0억 진동 무시)
#   ② 2루프 연속 확인: 조건이 연속 2회 유지돼야 발송(단발 스파이크 무시)
#   ③ 하락 컷: 매수전환은 현재가 −3%보다 더 빠지는 중이면 억제(급락 중 데드캣 방지)
SUPPLY_FLIP_MIN_EOK = 20        # 완충대(억)
SUPPLY_FLIP_CONFIRM = 2         # 연속 확인 루프 수
SUPPLY_BUY_DROP_CUT = -3.0      # 매수전환 하락 컷(%)


def _supply_turn_check_one(code, name, px, chg, token, key, secret, now_kst,
                           prev, sent, pend, token_tg, chat_id, sev=1):
    """[7.117] check_supply_turn(시장 라인업)의 단일 종목 수급 전환(음→양/양→음) 감지 +
    개인 홀로매수 경고 로직을 그대로 떼어냄(분리만 — 동작 변화 없음, 회귀 테스트로 확인) —
    check_my_watch(개인 관심종목, 7.117에서 신규 연결)와 공유하기 위함. prev/sent/pend는
    호출부가 이미 오늘자로 리셋해 들고 있는 state 딕셔너리를 그대로 전달받아 내부에서
    직접 수정(같은 종목 코드가 두 호출부에 동시에 있어도 중복 알림 없이 자연스럽게 공유됨 —
    실제로는 같은 종목의 같은 실시간 수급 숫자라 공유가 오히려 맞음).
    반환 (flips, watch_row) — flips: 이번 호출에서 새로 확정된 전환 0~2개, watch_row: 관측용
    한 줄 dict."""
    _TH = SUPPLY_FLIP_MIN_EOK * 1e8

    def _trend_of(cur, pv):
        if cur >= 0:            return "pos"          # 🟢 순매수(양전)
        if pv is not None and cur > pv:  return "up"  # 🟡 개선 중(매도 둔화)
        if pv is not None and cur < pv:  return "down"
        return "flat"

    flips = []
    frn_q, org_q = _investor_est(token, key, secret, code)
    _frn, _org = frn_q * px, org_q * px           # 외인·기관 순매수 금액(원) — 각각
    _pv = prev.get(code)                            # [frn_prev, org_prev]
    if not isinstance(_pv, (list, tuple)) or len(_pv) < 2:   # 옛 state(숫자) 방어
        _pv = [None, None]
    _fp, _op = _pv[0], _pv[1]
    # [V13.2] 4주체 분해 — 개인은 근사(= −(외인+기관)), 프로그램은 진짜 API(_program_net)
    _prog = _program_net(token, key, secret, code)   # 원 or None
    _indiv = -(_frn + _org)                          # 개인 근사(순매수 총합≈0 가정)
    # 관측용 추세 — 기관·외인 각각 + 개인/프로그램 값
    watch_row = {"name": name, "org_eok": round(_org / 1e8, 1), "frn_eok": round(_frn / 1e8, 1),
                "org_trend": _trend_of(_org, _op), "frn_trend": _trend_of(_frn, _fp),
                "indiv_eok": round(_indiv / 1e8, 1),
                "prog_eok": (round(_prog / 1e8, 1) if _prog is not None else None),
                "px": px, "chg": round(chg or 0.0, 2)}
    # 🚨 [V13.2] 개인털이 경고 — 개인만 사고 외인·기관 둘 다 파는 자리(완충대↑) → 추격 금지
    if (_indiv >= _TH and _frn <= -_TH and _org <= -_TH
            and not sent.get(code + "_solo")):
        send_telegram(token_tg, chat_id,
                      f"{SIG_CAUTION}\n🚨 개인 홀로 매수 — {name}\n"
                      f"개인(근사) {_indiv/1e8:+,.0f}억 매수인데 외인 {_frn/1e8:+,.0f}억·기관 {_org/1e8:+,.0f}억 동반 매도\n"
                      f"현재가 {px:,} ({(chg or 0):+.2f}%) · {now_kst.strftime('%H:%M')} KST\n"
                      f"⚠️ 세력 이탈 자리 — 개인 추격매수 금지")
        sent[code + "_solo"] = True
    # 텔레그램 격발 — 주체(기관/외인)별. [V13.2] 완충대(±20억) + 2루프 연속 + 하락컷으로 오신호 차단.
    def _flip(who, cur, kb, hint_up, hint_dn):
        # 전환 이력 추적: 오늘 한 번이라도 음(-)/양(+) 완충대를 밟았는지(진짜 '전환'만 인정)
        if cur <= -_TH: pend[kb + "_negseen"] = True
        if cur >= _TH:  pend[kb + "_posseen"] = True
        # 매수전환(음→양): 완충대 양수 + 하락컷 미해당 → 연속 카운트
        _up_ok = (cur >= _TH) and (chg is None or chg > SUPPLY_BUY_DROP_CUT)
        pend[kb + "_upc"] = (pend.get(kb + "_upc", 0) + 1) if _up_ok else 0
        if (pend.get(kb + "_negseen") and pend.get(kb + "_upc", 0) >= SUPPLY_FLIP_CONFIRM
                and not sent.get(kb + "_up")):
            flips.append({"name": name, "code": code, "who": who, "dir": "up", "net_eok": round(cur / 1e8, 1)})
            if sev != 2:              # [V17.1] 리스크오프면 매수전환 텔레그램 억제(스냅샷엔 유지·해제 시 재발송)
                send_telegram(token_tg, chat_id,
                              f"{SIG_BUY}\n🔄 {who} 수급 전환(+) — {name}\n"
                              f"{who} 순매수 음(-)→양(+) 전환 (완충대 통과·{SUPPLY_FLIP_CONFIRM}루프 확인)\n"
                              f"{who} 순매수 {cur/1e8:+,.0f}억 · 현재가 {px:,} ({(chg or 0):+.2f}%) · {now_kst.strftime('%H:%M')} KST\n{hint_up}")
                sent[kb + "_up"] = True
        # 매도전환(양→음): 완충대 음수 → 연속 카운트(하락컷 없음 — 급락 중 이탈은 유효)
        _dn_ok = (cur <= -_TH)
        pend[kb + "_dnc"] = (pend.get(kb + "_dnc", 0) + 1) if _dn_ok else 0
        if (pend.get(kb + "_posseen") and pend.get(kb + "_dnc", 0) >= SUPPLY_FLIP_CONFIRM
                and not sent.get(kb + "_dn")):
            flips.append({"name": name, "code": code, "who": who, "dir": "down", "net_eok": round(cur / 1e8, 1)})
            send_telegram(token_tg, chat_id,
                          f"{SIG_SELL}\n⚠️ {who} 수급 이탈(-) — {name}\n"
                          f"{who} 순매수 양(+)→음(-) 전환 (완충대 통과·{SUPPLY_FLIP_CONFIRM}루프 확인)\n"
                          f"{who} 순매수 {cur/1e8:+,.0f}억 · 현재가 {px:,} ({(chg or 0):+.2f}%) · {now_kst.strftime('%H:%M')} KST\n{hint_dn}")
            sent[kb + "_dn"] = True

    _flip("기관", _org, code + "_org", "👀 빨간선(기관) 고개 — 외인도 붙는지 확인", "🛡️ 보유 시 탈출/손절 점검 — 빨간선 꺾임")
    _flip("외인", _frn, code + "_frn", "👀 파란선(외인) 고개 — 기관과 쌍끌이면 강력", "🛡️ 보유 시 탈출/손절 점검 — 파란선 꺾임")
    prev[code] = [_frn, _org]                      # 다음 루프 비교용(각각·관측 trend에 사용)
    return flips, watch_row


def check_supply_turn(token, key, secret, now_kst, state, token_tg, chat_id, lineup, sev=1):
    """[이원화] 텔레그램은 '음(-)→양(+) 확정 전환'만(격발용). 대시보드 속보판엔 종목별 추세(관측용) 제공.
    반환 (flips, watch):
      flips = 이번에 양전 확정된 종목(텔레그램 발송분)
      watch = 라인업 전 종목 추세 [{name, net_eok, trend}] — trend: pos(🟢양전)/up(🟡개선중,매도둔화)/down(🔻악화)/flat"""
    m = now_kst.hour * 60 + now_kst.minute
    if not ((9 * 60) <= m <= (15 * 60 + 30)):        # 정규장 시간대만
        return [], []
    today = now_kst.strftime("%Y%m%d")
    prev = state.get("supply_prev", {})
    sent = state.get("supply_turn_sent", {})
    if prev.get("_day") != today:
        prev = {"_day": today}
    if sent.get("_day") != today:
        sent = {"_day": today}
    pend = state.get("supply_pending", {})          # 완충대·연속확인·전환이력 추적
    if pend.get("_day") != today:
        pend = {"_day": today}

    flips, watch = [], []
    for code, name in _lineup_plus_turnover(token, key, secret, lineup):
        px, chg, _turn = _price_and_turnover(token, key, secret, code)
        if not px:
            continue
        _flips, _row = _supply_turn_check_one(code, name, px, chg, token, key, secret, now_kst,
                                              prev, sent, pend, token_tg, chat_id, sev)
        flips += _flips
        watch.append(_row)
    state["supply_prev"] = prev
    state["supply_turn_sent"] = sent
    state["supply_pending"] = pend
    return flips, watch


def _market_investor():
    """[시장 전체] 코스피 당일 누적 외국인·기관 순매수(원) — 네이버 일별 투자자 동향 스크랩.
    반환 (외인_원, 기관_원, 기준일) 또는 (None,None,None). watcher는 PC에서 돌아 네이버 접근 가능."""
    import re as _re
    _hdr = {"User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                           "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"),
            "Referer": "https://finance.naver.com/sise/",
            "Accept-Language": "ko-KR,ko;q=0.9"}
    for _url in ("https://finance.naver.com/sise/investorDealTrendDay.naver",
                 "https://finance.naver.com/sise/sise_deal_trend_day.naver"):
        try:
            _r = requests.get(_url, headers=_hdr, timeout=8)
            _r.encoding = "euc-kr"
            _html = _r.text
        except Exception:
            continue
        for _row in _re.findall(r"<tr[^>]*>(.*?)</tr>", _html, _re.S):
            _cells = _re.findall(r"<td[^>]*>(.*?)</td>", _row, _re.S)
            _clean = [_re.sub(r"<[^>]+>", "", _c).replace("&nbsp;", "").strip().replace(",", "")
                      for _c in _cells]
            # 컬럼: 날짜 | 개인 | 외국인 | 기관계 ...
            if len(_clean) >= 4 and _re.match(r"\d{2}[.\-/]\d{2}", _clean[0] or ""):
                def _num(_s):
                    try:
                        return float(_s) if _s.lstrip("+-").replace(".", "").isdigit() else None
                    except Exception:
                        return None
                _frn, _org = _num(_clean[2]), _num(_clean[3])
                if _frn is not None and _org is not None:
                    return _frn * 1e8, _org * 1e8, _clean[0]
    return None, None, None


def check_market_supply_turn(now_kst, state, token_tg, chat_id, sev=1):
    """[시장 전체] 코스피 기관·외인 순매수 음↔양 전환 알림 — 순환매/시장 바닥·꼭지 신호.
    방향·주체별 당일 1회. 반환 스냅샷용 dict 또는 None."""
    m = now_kst.hour * 60 + now_kst.minute
    if not ((9 * 60) <= m <= (15 * 60 + 30)):
        return None
    _frn, _org, _basis = _market_investor()
    if _org is None:
        return None
    today = now_kst.strftime("%Y%m%d")
    prev = state.get("mkt_prev", {}); sent = state.get("mkt_sent", {})
    if prev.get("_day") != today: prev = {"_day": today}
    if sent.get("_day") != today: sent = {"_day": today}
    _op, _fp = prev.get("org"), prev.get("frn")
    _stamp = now_kst.strftime("%H:%M")

    def _emit(cond_up, cond_dn, key, who, val):
        if cond_up and sev != 2 and not sent.get(key + "_up"):   # [V17.1] 리스크오프 매수 억제
            send_telegram(token_tg, chat_id,
                          f"{SIG_BUY}\n📈 시장 전체 {who} 순매수 전환(+) — 코스피\n"
                          f"코스피 {who} 순매수 음(-)→양(+) 전환\n"
                          f"시장 {who} {val/1e8:+,.0f}억 · {_stamp} KST\n"
                          f"👀 순환매 시작·시장 바닥 반등 초입 — 오늘 판 깔기 좋은 자리")
            sent[key + "_up"] = True
        if cond_dn and not sent.get(key + "_dn"):
            send_telegram(token_tg, chat_id,
                          f"{SIG_SELL}\n⚠️ 시장 전체 {who} 이탈(-) — 코스피\n"
                          f"코스피 {who} 순매수 양(+)→음(-) 전환\n"
                          f"시장 {who} {val/1e8:+,.0f}억 · {_stamp} KST\n"
                          f"🛡️ 시장 전체 매도 전환 — 신규 진입 자제·비중 축소 점검")
            sent[key + "_dn"] = True

    _emit(_op is not None and _op < 0 <= _org, _op is not None and _op >= 0 > _org, "org", "기관", _org)
    _emit(_fp is not None and _fp < 0 <= _frn, _fp is not None and _fp >= 0 > _frn, "frn", "외인", _frn)
    prev["org"], prev["frn"] = _org, _frn
    state["mkt_prev"], state["mkt_sent"] = prev, sent
    return {"org_eok": round(_org / 1e8), "frn_eok": round(_frn / 1e8), "basis": _basis}


# [2-Tier] 6대 코어 섹터 원톱 대장주 — 섹터 순환매 선도 감지용
SECTOR_LEADERS = {
    "반도체":   [("005930", "삼성전자"), ("000660", "SK하이닉스")],
    "바이오":   [("196170", "알테오젠"), ("068270", "셀트리온"), ("207940", "삼성바이오로직스")],
    "2차전지":  [("373220", "LG에너지솔루션"), ("247540", "에코프로비엠")],
    "원전":     [("034020", "두산에너빌리티")],
    "방산":     [("012450", "한화에어로스페이스")],
    "인터넷":   [("035420", "NAVER")],
}


def check_sector_leaders(token, key, secret, now_kst, state, token_tg, chat_id, market_positive, sev=1):
    """[2-Tier + Confluence] 6대 섹터 대장주 실측 수급 관측(속보판) + 시장·섹터 '정렬' 시에만 텔레그램.
    개별 대장주 단순 양전 알림은 발송 안 함(소음 차단). market_positive=시장 전체 양전 여부.
    반환: 관측용 리스트 [{sector,name,code,net_eok,positive}]."""
    m = now_kst.hour * 60 + now_kst.minute
    if not ((9 * 60) <= m <= (15 * 60 + 30)):
        return []
    today = now_kst.strftime("%Y%m%d")
    sent = state.get("confluence_sent", {})
    if sent.get("_day") != today:
        sent = {"_day": today}
    observe = []
    for sector, leaders in SECTOR_LEADERS.items():
        _best = None      # 섹터 내 순매수액 최대 대장주
        for code, name in leaders:
            px, chg, _turn = _price_and_turnover(token, key, secret, code)
            if not px:
                continue
            frn_q, org_q = _investor_est(token, key, secret, code)
            _net = (frn_q + org_q) * px
            observe.append({"sector": sector, "name": name, "code": code,
                            "net_eok": round(_net / 1e8, 1), "positive": _net >= 0})
            if _best is None or _net > _best[0]:
                _best = (_net, name, code, px, chg)
        # Confluence: 시장 전체 양전 + 이 섹터 대장 양전 정렬 → 섹터별 당일 1회
        if _best and _best[0] >= 0 and market_positive and sev != 2 and not sent.get(sector):   # [V17.1] 리스크오프 매수(강) 억제
            _net, _nm, _cd, _px, _chg = _best
            send_telegram(token_tg, chat_id,
                          f"{SIG_BUY_STRONG}\n🎯 [정렬 신호] 시장 + {sector} 대장 동시 양전!\n"
                          f"시장 전체 자금 유입 + {sector} 대장({_nm}) 수급 양전 정렬\n"
                          f"{_nm} 외인+기관 {_net/1e8:+,.0f}억 · {_px:,} ({_chg:+.2f}%) · {now_kst.strftime('%H:%M')} KST\n"
                          f"🚀 {sector} 소부장·테마 사격 준비 — 라인업 개별 양전 대기")
            sent[sector] = True
    state["confluence_sent"] = sent
    return observe


# ── [V21.3] 장전 예열 스캔(08:00~08:55) — NXT 프리마켓/예상체결가로 09시 갭 미리 포착 ──
_PREMKT_START, _PREMKT_END = 8 * 60, 8 * 60 + 55
_PREMKT_GAP_UP, _PREMKT_GAP_DN = 2.0, -2.0


def _expected_price(token, key, secret, code):
    """장전 동시호가 예상체결가·예상등락% — inquire-price(antc_cnpr/antc_cntg_prdy_ctrt).
    필드 없으면 (None,None) → 호출부가 NXT로 대체. KIS 제공 여부 실전 검증용."""
    try:
        r = requests.get(f"{KIS_BASE}/uapi/domestic-stock/v1/quotations/inquire-price",
                         headers={"authorization": f"Bearer {token}", "appkey": key,
                                  "appsecret": secret, "tr_id": "FHKST01010100"},
                         params={"fid_cond_mrkt_div_code": "J", "fid_input_iscd": code}, timeout=6)
        o = r.json().get("output", {})
        if isinstance(o, dict):
            ap = _to_int(o.get("antc_cnpr"))                  # 예상체결가
            ac = o.get("antc_cntg_prdy_ctrt")                 # 예상체결 전일대비율
            if ap:
                return ap, float(str(ac or 0).replace(",", "") or 0)
    except Exception:
        pass
    return None, None


def check_premarket(token, key, secret, now_kst, state, token_tg, chat_id, lineup, sev=1):
    """[V21.3] 장전 예열 스캔(08:00~08:55) — 라인업을 NXT 프리마켓/예상체결가로 조회.
    갭업(+2%↑)=09시 시가저격 주목 예고 / 갭다운(-2%↓)=보유 대응 경고. 종목별 당일 1회.
    ※ 매수 신호 아님(관망/경계 등급) — 개장 후 거래대금·수급 확인이 원칙."""
    m = now_kst.hour * 60 + now_kst.minute
    if not (_PREMKT_START <= m <= _PREMKT_END):
        return
    today = now_kst.strftime("%Y%m%d")
    sent = state.get("premkt_sent", {})
    if sent.get("_day") != today:
        sent = {"_day": today}
    # [V24.1] 1차 조기감지 유니버스 = 라인업 + 어제 브리핑/종배 예측 + 내 관심종목(예측이 8시 NXT에 벌써 반응하나)
    # [7.155] 사용자 요청 — DART 공시발굴·자사주반전(check_dart_disclosures가 전날 실제로 캐치해
    #   알림까지 보낸 종목)도 "어제예측" 유니버스에 포함. _GAP_PRED_KINDS(7.154에서 같은 목적으로
    #   신설)를 그대로 재사용 — _OVERNIGHT_KINDS 자체를 바꾸면 다른 사용처(_scorecard_report의
    #   "어제 저녁" 라벨)까지 영향받아 지난번엔 범위를 좁혀뒀었는데, 이번엔 사용자가 조기감지
    #   유니버스 확장을 명시적으로 요청해 여기서만 _GAP_PRED_KINDS로 교체.
    _univ, _seen = [], set()
    for _c, _n in lineup:
        if _c not in _seen:
            _univ.append((_c, _n, "라인업")); _seen.add(_c)
    yday = _prev_trading_day_str(now_kst)  # [실전투자 점검] 주말 제외 직전 거래일
    try:
        with open(SCORECARD_FILE, encoding="utf-8") as f:
            _sc = json.load(f)
        for r in _sc:
            if r.get("date") == yday and r.get("kind") in _GAP_PRED_KINDS and r.get("code") not in _seen:
                _univ.append((r["code"], r.get("name", r["code"]), "어제예측")); _seen.add(r["code"])
    except Exception:
        pass
    for s in _read_my_watch():
        _c = str(s.get("code", "")).zfill(6)
        if _c.isdigit() and len(_c) == 6 and _c not in _seen:
            _univ.append((_c, s.get("name", _c), "내관심")); _seen.add(_c)
    for code, name, _origin in _univ:
        if sent.get(code):
            continue
        # 1) NXT 프리마켓 실가(08:00~08:50) 우선
        px, chg, turn = _price_and_turnover(token, key, secret, code, mrkt="NX")
        _src = "NXT"
        if not (px and chg is not None):
            _ap, _ac = _expected_price(token, key, secret, code)   # 2) NXT 미거래 → 예상체결가
            if _ap and _ac is not None:
                px, chg, _src = _ap, _ac, "예상체결"
        if not (px and chg is not None):
            continue
        if chg >= _PREMKT_GAP_UP:
            _ot = "🎯어제예측 조기반응" if _origin == "어제예측" else ("👁️내 관심종목" if _origin == "내관심" else "라인업")
            send_telegram(token_tg, chat_id,
                          f"{SIG_WATCH}\n🌅 [장전 조기감지·8시NXT] {name} 갭업 {chg:+.1f}% ({_src}) · {_ot}\n"
                          f"현재 {px:,} · {now_kst.strftime('%H:%M')} KST\n"
                          f"👀 9시 갭업 예고 — 개장(2차) 거래대금·수급 확인 후 대응(추격 금지)")
            sent[code] = True
        elif chg <= _PREMKT_GAP_DN:
            send_telegram(token_tg, chat_id,
                          f"{SIG_CAUTION}\n🌅 [장전 예열] {name} 갭다운 {chg:+.1f}% ({_src})\n"
                          f"현재 {px:,} · {now_kst.strftime('%H:%M')} KST\n"
                          f"⚠️ 보유 시 09시 대응 준비 — 갭다운 출발 가능")
            sent[code] = True
    state["premkt_sent"] = sent


# ── [V6.1-B] 14:30 V자 턴어라운드 (watcher 이관) ──
TA_UNIVERSE = [("005930", "삼성전자"), ("000660", "SK하이닉스"), ("042700", "한미반도체"),
               ("196170", "알테오젠"), ("068270", "셀트리온"), ("207940", "삼성바이오로직스"),
               ("373220", "LG에너지솔루션"), ("247540", "에코프로비엠"), ("034020", "두산에너빌리티"),
               ("012450", "한화에어로스페이스"), ("035420", "NAVER")]


def _price_full(token, key, secret, code, mrkt="J"):
    """현재가·등락률·시가·고가·저가 — inquire-price. 실패 시 (None,...).
    [실전투자 점검 — 성적표 이상현상 추적] rt_cd 검증 없이 'output이 비어있지 않으면 성공'으로만
    판정했었음 — 이 코드베이스 전체에서 rt_cd를 확인하는 곳이 단 한 곳도 없었음(레이트리밋 등으로
    rt_cd!=0인데 output에 정상처럼 보이는(그러나 실은 stale/기본값) 데이터가 들어있는 응답을 그대로
    신뢰했을 가능성). 실제 성적표에서 5종목이 '현재가==추천가(원단위 일치)인데 고/저는 실제로 다름'
    이라는, 우연으론 설명 안 되는 모순이 재현 확인됨 — rt_cd 검증을 추가해 실제 원인인지 확인.
    [V26.43] mrkt 파라미터 추가(기본값 "J"=KRX, 기존 호출부 전부 무변경) — 사용자 요청
    "NXT 매수우세%"(투자자 구분 없는 근사 매수/매도 압력) 계산용 NXT 시가·고가·저가·현재가
    조회에 재사용. `_price_turnover_vol`이 이미 mrkt="NX"로 NXT 가격·거래량을 정상 조회 중
    (대체종배 핵심 로직 — 같은 inquire-price TR) — 가격·거래량계 TR은 7.96 조사에서 투자자
    매매동향 TR과 달리 거래소별로 실제 다른 값을 준다고 확인됐으므로 이 TR의 mrkt 세그멘테이션은
    신뢰 가능."""
    try:
        r = requests.get(f"{KIS_BASE}/uapi/domestic-stock/v1/quotations/inquire-price",
                         headers={"authorization": f"Bearer {token}", "appkey": key,
                                  "appsecret": secret, "tr_id": "FHKST01010100"},
                         params={"fid_cond_mrkt_div_code": mrkt, "fid_input_iscd": code}, timeout=6)
        _j = r.json()
        _rt = str(_j.get("rt_cd", "")).strip()
        o = _j.get("output", {})
        if _rt not in ("0", ""):
            _osnap = ({k: o.get(k) for k in ("stck_prpr", "stck_hgpr", "stck_lwpr")}
                      if isinstance(o, dict) else o)
            print(f"[시세조회 진단] {code} rt_cd={_rt!r} msg={_j.get('msg1', '')!r} "
                  f"— 정상 아닌데 output={_osnap}")
            return None, None, None, None, None
        if isinstance(o, dict) and o:
            return (_to_int(o.get("stck_prpr")),
                    float(str(o.get("prdy_ctrt", 0)).replace(",", "") or 0),
                    _to_int(o.get("stck_oprc")), _to_int(o.get("stck_hgpr")), _to_int(o.get("stck_lwpr")))
    except Exception:
        pass
    return None, None, None, None, None


def _buy_pressure_pct(high, low, close):
    """[V26.43] 사용자 요청 — "외국인/기관 구분 없이, NXT에서 그냥 매수세/매도세 어느 쪽이
    강한지" 근사치. 실제 체결 매수/매도 데이터가 아니라 그 세션 고가·저가 범위 중 현재가 위치로
    추정(Money Flow Multiplier 공식 — quant_dashboard.py `_render_pick_chart`의 거래량
    매수/매도 추정 게이지와 동일 아이디어 재사용, 신규 수식 아님). 고가==저가(거래 희박 등)면
    분모 0이라 중립값 50.0 반환. 값이 50보다 높을수록 매수 우세, 낮을수록 매도 우세로 해석."""
    rng = high - low
    if rng <= 0:
        return 50.0
    mfm = ((close - low) - (high - close)) / rng
    return round((mfm + 1) / 2 * 100, 1)


def _pullback_levels(token, key, secret, code, px, chg, ds=None):
    """[V24.4] 과열 종목 눌림 매수 목표 — 현재가 아래 지지선(5일선·20일선·오늘시가·전일종가) 텍스트.
    '눌림 기다려'만 하지 말고 구체적 재진입 자리를 제시. 지지선 없으면 ''."""
    _lv = []
    if ds is None:
        ds = _daily_setup(token, key, secret, code, px)
    if ds:
        if ds.get("ma5"):
            _lv.append(("5일선", int(ds["ma5"])))
        if ds.get("ma20"):
            _lv.append(("20일선", int(ds["ma20"])))
    try:
        _p, _c, _o, _h, _l = _price_full(token, key, secret, code)
        if _o:
            _lv.append(("오늘시가", _o))
        if chg is not None and px:
            _lv.append(("전일종가", int(px / (1 + (chg or 0) / 100.0))))
    except Exception:
        pass
    _below = sorted({(_n, _v) for _n, _v in _lv if _v and _v < px}, key=lambda x: -x[1])  # 현재가 아래·가까운 순
    if not _below:
        return ""
    _txt = "\n🎯 눌림 매수 목표(추격 대신 여기서 재진입):"
    for _n, _v in _below[:4]:
        _txt += f"\n  • {_n} {_v:,} ({(_v / px - 1) * 100:+.1f}%)"
    _txt += "\n  → 이 지지선 근처로 눌리면 진입 검토 · 못 지키면 손절"
    return _txt


def _tail_ok(o, h, l, c, ratio=0.33):
    """아래꼬리 판정 — (min(시,종)-저) ≥ 범위×ratio."""
    if not all(isinstance(v, (int, float)) and v > 0 for v in (o, h, l, c)):
        return False
    rng = h - l
    return bool(rng > 0 and (min(o, c) - l) >= rng * ratio)


def check_turnaround(token, key, secret, now_kst, state, token_tg, chat_id, sev=1):
    """[V6.1-B] 14:15~15:20 정렬 대기 + 15:20 동시호가 타격 2단계 폰 알림(대시보드 불필요).
    4대 정렬: ①패닉셀(당일저점≤-7%) ②나스닥선물≥-0.5% ③매도둔화(순매수 기울기0↑) ④아래꼬리 지지.
    반환: 스냅샷용 리스트.
    [V26.4] 감시 유니버스 = TA_UNIVERSE(대형주 11종 고정) + 당일 거래대금 상위 40종 — 다른 상시
    스캐너들과 같은 이유(고정 목록 밖 종목의 패닉셀 반등을 놓치던 문제)로 확장."""
    m = now_kst.hour * 60 + now_kst.minute
    if not ((14 * 60 + 15) <= m <= (15 * 60 + 22)):
        return []
    _strike = (15 * 60 + 20) <= m <= (15 * 60 + 22)
    nq = _pct("NQ=F")
    _macro_ok = (nq is not None and nq >= -0.5)
    today = now_kst.strftime("%Y%m%d")
    prev = state.get("ta_prev", {}); sent = state.get("ta_sent", {})
    if prev.get("_day") != today: prev = {"_day": today}
    if sent.get("_day") != today: sent = {"_day": today}
    out = []
    for code, name in _lineup_plus_turnover(token, key, secret, TA_UNIVERSE):
        px, chg, o, h, l = _price_full(token, key, secret, code)
        if not px:
            continue
        _prev_close = px / (1 + (chg or 0) / 100.0) if chg is not None else 0
        _panic = bool(_prev_close > 0 and l and (l / _prev_close - 1) * 100 <= -7.0)
        frn_q, org_q = _investor_est(token, key, secret, code)
        _cur_net = frn_q + org_q
        _pv = prev.get(code)
        _supply = bool(_cur_net >= 0 or (_pv is not None and _cur_net >= _pv))
        prev[code] = _cur_net
        _tail = _tail_ok(o, h, l, px)
        if not (_panic and _macro_ok and _supply and _tail):
            continue
        out.append({"name": name, "code": code, "px": px, "chg": chg or 0.0})
        _ps = f"{px:,} ({(chg or 0):+.2f}%)"
        if not _strike and sev != 2 and not sent.get(code + "_wait"):   # [V17.1] 리스크오프 매수 억제
            send_telegram(token_tg, chat_id,
                          f"{SIG_BUY}\n🔥 14:30 턴어라운드 정렬 — {name}\n"
                          f"패닉셀 멈춤+나스닥선물 반등+지지 정렬\n"
                          f"현재가 {_ps} · {now_kst.strftime('%H:%M')} KST\n"
                          f"⏳ 지금은 관망 · 15:20 정각 동시호가 대기 (섣부른 진입 금지)")
            sent[code + "_wait"] = True
        if _strike and sev != 2 and not sent.get(code + "_strike"):   # [V17.1] 리스크오프 매수(강) 억제
            send_telegram(token_tg, chat_id,
                          f"{SIG_BUY_STRONG}\n⏰ 지금 타격 — {name} (15:20 동시호가)\n"
                          f"TURNAROUND_STRIKE 정렬 확정\n"
                          f"현재가 {_ps} · {now_kst.strftime('%H:%M')} KST\n"
                          f"🎯 여러 후보 중 하나만! 동시호가 시장가 '딱 1주'(테스트)~최대 50%(HALF_CAPS)\n"
                          f"⚠️ 저점 이탈 시 −2% 손절")
            sent[code + "_strike"] = True
    state["ta_prev"], state["ta_sent"] = prev, sent
    return out


# ── [넥장] 넥스트레이드 야간 애프터마켓(16:00~20:00) 급등 타점 ──
#   ⚠️ 야간엔 외인/기관 수급 추정 API가 안 나옴(정규장 전용) → 가격 급등 + 거래대금 급증만으로 잡음.
#   야간 유동성 얇아 착시 위험 → ①야간 시작가 대비 급등 ②거래대금 바닥값 이상 ③거래대금 증가 3중 게이트.
_NXT_START, _NXT_END = 16 * 60, 19 * 60 + 50   # 넥장 감시창(16:00~19:50 KST)
_NXT_JUMP_PCT = 1.5          # 야간 시작가(16시경) 대비 상승 몸통 기준(%)
_NXT_MIN_TURN = 5_000_000_000  # NXT 야간 누적거래대금 바닥값 50억(얇은 유동성 노이즈 컷)


def check_nxt_after(token, key, secret, now_kst, state, token_tg, chat_id, lineup, sev=1):
    """넥장(넥스트레이드 야간) 급등 타점 — 16:00~19:50, 라인업+당일 거래대금 상위 40종을 'NX' 시장코드로 야간 조회.
    야간 시작가 대비 +1.5%↑ AND 거래대금 50억↑·증가 시 종목별 당일 1회 텔레그램. 반환: 스냅샷용 리스트.
    ※ 수급 확인 불가(야간 미제공) — 가격/거래대금 기반 급등 신호.
    [V26.3] 사용자 제보(실사례: 에스투더블유) — 라인업(보통 6종 고정)만 보면 당일 거래대금
    상위권에도 있던 종목의 NXT 급등을 그냥 놓친다. 다른 정규장 스캐너들이 이미 쓰는
    _volume_rank(top=40) 유니버스를 라인업에 합쳐서 감시 범위를 넓힌다."""
    m = now_kst.hour * 60 + now_kst.minute
    if not (_NXT_START <= m <= _NXT_END):
        return []
    today = now_kst.strftime("%Y%m%d")
    base = state.get("nxt_base", {})
    sent = state.get("nxt_sent", {})
    if base.get("_day") != today: base = {"_day": today}
    if sent.get("_day") != today: sent = {"_day": today}
    out = []
    _univ = dict(lineup)          # {code: name} — 라인업 먼저
    _day_turn = {}                 # {code: 정규장 당일 누적거래대금(원)} — 상위40 출처만 채워짐
    for s in _volume_rank(token, key, secret, top=40):
        _univ.setdefault(s["code"], s.get("name", s["code"]))
        _day_turn[s["code"]] = s.get("turnover") or 0
    for code, name in _univ.items():
        px, chg, turn = _price_and_turnover(token, key, secret, code, mrkt="NX")
        if not px:
            continue
        _b = base.get(code)
        # 야간 시작 기준가 최초 1회 고정(16시 첫 관측가)
        if not _b:
            base[code] = {"px": px, "turn": turn or 0}
            continue
        _move = (px / _b["px"] - 1) * 100
        _tdelta = (turn - _b.get("turn", 0)) if turn else 0
        if (_move >= _NXT_JUMP_PCT and turn and turn >= _NXT_MIN_TURN
                and _tdelta > 0 and not sent.get(code)):
            out.append({"name": name, "code": code, "px": px, "chg": chg or 0.0,
                        "night_move": round(_move, 2), "turnover_eok": round(turn / 1e8, 0)})
            if sev != 2:              # [V17.1] 리스크오프면 야간 매수 억제(스냅샷엔 유지)
                _dturn = _day_turn.get(code, 0)
                _over_tag = (f"\n🔥 NXT 거래대금이 정규장 당일거래대금({_dturn/1e8:,.0f}억)을 이미 초과"
                             if _dturn and turn > _dturn else "")
                send_telegram(token_tg, chat_id,
                              f"{SIG_BUY}\n🌙[야간·NXT소액] 넥장 급등 타점 — {name}\n"
                              f"야간 시작가 대비 +{_move:.1f}% · NXT 거래대금 {turn/1e8:,.0f}억{_over_tag}\n"
                              f"현재가 {px:,} (전일 {(chg or 0):+.2f}%) · {now_kst.strftime('%H:%M')} KST\n"
                              f"⚠️ 야간=수급확인 불가·유동성 얇음 → 소액·−2% 손절 필수 · 추격 금지")
                sent[code] = True
    state["nxt_base"], state["nxt_sent"] = base, sent
    return out


# ── [김팀장式] 15분봉 강한 양봉 확정 → 다음 봉 진입 신호 ──
_BAR15_PCT = 1.0   # 15분 구간 상승 몸통 기준(%) — 김팀장 2%는 대형주엔 빡세 1.0%부터(조정 가능)


def check_bar15(token, key, secret, now_kst, state, token_tg, chat_id, lineup, sev=1):
    """15분봉 강한 양봉 확정 감지 — 15분 경계(09:15,09:30…)마다 직전 15분 구간 상승/거래대금 증가 판정.
    강한 양봉 마감 시 '다음 봉 진입' 알림(종목·봉별 당일 1회). ※ 현재가·거래대금 기반 근사(진짜 캔들 아님).
    반환: 스냅샷용 리스트."""
    m = now_kst.hour * 60 + now_kst.minute
    # [V13.2 투트랙] 마의 구간(09:00~09:15)은 시가저격(3분봉) 전용 → 15분봉 확정 알림은 09:15부터 가동.
    if not ((9 * 60 + 15) <= m <= (15 * 60 + 20)):
        return []
    today = now_kst.strftime("%Y%m%d")
    # [V21.2] 시간대 적응형 봉 — 수급 몰리는 창(09:15~10:00·14:00~15:00)은 5분봉(빠른 포착),
    #   그 외(지루한 midday)는 15분봉(노이즈↓). 봉 크기·임계는 시간대 따라 자동 전환.
    _bsize = 5 if (((9 * 60 + 15) <= m <= (10 * 60)) or ((14 * 60) <= m <= (15 * 60))) else 15
    _bidx = m // _bsize                              # 현재 봉 버킷 인덱스(5 or 15분)
    _nq = _pct("NQ=F")                               # 나스닥100 선물 — 김팀장式 '선물 동조' 확인
    _nq_pv = state.get("bar15_nq_prev")              # 직전 루프 NQ (상승 기울기 판정용)
    _nq_rising = (_nq_pv is None) or (_nq is None) or (_nq >= _nq_pv)   # 선물이 오르는 중(기울기 ≥ 0)
    _nq_sync = (_nq is None) or (_nq >= 0 and _nq_rising)  # 0선↑ AND 상승 기울기 = 진짜 동조
    state["bar15_nq_prev"] = _nq
    mark = state.get("bar15_mark", {})
    sent = state.get("bar15_sent", {})
    if mark.get("_day") != today: mark = {"_day": today}
    if sent.get("_day") != today: sent = {"_day": today}
    out = []
    _vrank_b15 = None                                # [V21.1] 주도주 교차검증용 거래대금 랭킹(지연조회)
    for code, name in _lineup_plus_turnover(token, key, secret, lineup):
        px, chg, turn = _price_and_turnover(token, key, secret, code)
        if not px:
            continue
        _mk = mark.get(code)
        # 버킷이 바뀌었다 = 직전 15분봉 마감 → 그 구간 상승/거래대금 증가 평가
        if _mk and _mk.get("bidx") != _bidx and _mk.get("px"):
            _move = (px / _mk["px"] - 1) * 100
            _tdelta = (turn - _mk.get("turn", 0)) if turn else 0
            _key = f"{code}_{_bidx}"
            # 김팀장式 3요건: ①15분 +1%↑ 강양봉 ②거래대금 증가 ③나스닥선물 동조(0선↑)
            if _move >= _BAR15_PCT and _tdelta > 0 and _nq_sync and not sent.get(_key):
                _nqtxt = (f"나스닥선물 {_nq:+.2f}% 상승동조🟢" if _nq is not None else "나스닥선물 확인불가")
                # 20일선 이격 — 과열(추격) 자리인지 친절히 안내
                _disp = _ma20_disparity(token, key, secret, code, px)
                _res = _recent_high(token, key, secret, code)     # 저항선(최근 20일 고가)
                out.append({"name": name, "code": code, "px": px, "chg": chg or 0.0,
                            "bar_move": round(_move, 2), "nq": _nq, "disp": _disp, "res": _res})
                _buy = px
                _stop = int(px * 0.98)                             # 손절 −2%
                if _disp is None:
                    _warn = "• 이격: 확인불가 (HTS에서 20일선 위치 확인)"
                elif _disp >= DISP_BLOCK:
                    _warn = f"• ⚠️ 20일선 이격 +{_disp:.1f}% = 심한 과열! 지금은 추격 자리 — 눌림 기다리기 권장"
                elif _disp >= DISP_WARN:
                    _warn = f"• ⚠️ 20일선 이격 +{_disp:.1f}% = 과열 주의 — 소량·타이트 손절만"
                else:
                    _warn = f"• 20일선 이격 +{_disp:.1f}% = 아직 여유 있음(추격 아님)"
                # 돌파 기준가(저항선) & 돌파 후 하락 매도가
                if _res and _res > px:
                    _hold = _res                                   # 이 가격 뚫으면(돌파) 홀딩
                    _resell = int(_res * 0.99)                     # 뚫었다 다시 이 밑으로 내려오면 매도
                    _res_line = (f"🚀 돌파 홀딩 기준: {_hold:,}원 (이 위로 뚫으면 계속 보유)\n"
                                 f"🔻 돌파 후 하락 매도: {_resell:,}원 (뚫었다 다시 이 밑이면 매도)")
                else:
                    _res_line = "🚀 저항 위 = 신고가권(뚜렷한 저항 없음) — 고점 갱신 실패 시 매도"
                # [V21.1 주도주 교차검증] 당일 거래대금 랭킹(top40) 밖 = 비주도주 → 15분봉 매수 억제(손절 확률↑)
                if _vrank_b15 is None:
                    _vrank_b15 = {s["code"] for s in _volume_rank(token, key, secret, top=40)}
                _is_leader = code in _vrank_b15
                # [V25.65] 돌파 계열 4개 함수 중복알림 방지 — 같은 종목을 오늘 다른 함수가 먼저 잡았으면 스킵
                #   (claim은 실제 발송 분기에서만 호출 — 발송 안 하는 분기에서 미리 점유하면 안 됨)
                if (sev != 2 and _is_leader
                        and _claim_daily_signal(state, "breakout", code, now_kst)):   # [V17.1][V21.1] 리스크오프 억제·주도주만
                    _bt = _big_trend_tag(token, key, secret, code, px)
                    # [V25.43] 이격 과열(+7%↑)이면 매수검토→관찰로 강등(고점 추격 방지). 눌림 목표만 제시.
                    _hot = _disp is not None and _disp >= DISP_WARN
                    _pull = _pullback_levels(token, key, secret, code, px, chg) if _hot else ""
                    _prefix = SIG_WATCH if _hot else SIG_BUY
                    _htag = "관찰(과열·추격금지)" if _hot else "매수검토"
                    _foot = ("👉 지금은 추격 금지 — 위 눌림 목표까지 빠지면 그때 소량·타이트 손절"
                             if _hot else "👉 HTS 열어 ①기관 붙었나 ②이격 과열 아닌가 확인 후 타격")
                    # [7.152] 저성과 신호 발송 축소 — 발송은 끄되 로깅은 그대로(발송 안 끈 경우는 기존대로
                    #   실제 전송 성공 시에만 로깅, 단 send_telegram의 bool 반환을 and로 흡수).
                    _muted15 = "15분봉" in MUTED_SIGNALS
                    if _muted15 or send_telegram(token_tg, chat_id,
                                  f"{_prefix}\n🌅[장중단타·당일청산] 📊 {_bsize}분봉 강한 양봉 — {name} [{_htag}]\n"
                                  f"방금 막 끝난 {_bsize}분봉이 +{_move:.1f}% 강하게 올랐고 거래대금도 늘었어요.\n"
                                  f"{_nqtxt} · 🔥주도주(거래대금 랭킹 內){_bt}\n"
                                  f"• 현재가 {px:,}원 ({(chg or 0):+.2f}%) · {now_kst.strftime('%H:%M')} KST\n"
                                  f"{_warn}{_pull}\n"
                                  f"─── 가격표 ───\n"
                                  f"🎯 매수가(현재): {_buy:,}원\n"
                                  f"✂️ 손절가: {_stop:,}원 (−2%)\n"
                                  f"{_res_line}\n"
                                  f"─────────\n"
                                  f"{_foot}"):
                        sent[_key] = True
                        # [V25.65 버그수정] 실제 발송(주도주) 분기에 _log_signal이 없고 발송 억제(비주도주)
                        #   분기에만 있어서, 성적표가 "실제로 안 보낸 신호"만 기록하는 정반대 상태였음(감사로 발견).
                        _log_signal(state, now_kst, "15분봉", name, code, px)
                elif sev != 2 and not _is_leader:
                    sent[_key] = True             # 비주도주 — 발송 억제(중복 방지 위해 마킹만, 기록 안 함)
        # 새 버킷이면 기준점(봉 시작가·거래대금) 갱신
        if not _mk or _mk.get("bidx") != _bidx:
            mark[code] = {"bidx": _bidx, "px": px, "turn": turn or 0}
    state["bar15_mark"], state["bar15_sent"] = mark, sent
    return out


def _intraday_snapshot(token, key, secret, code):
    """[V25.64] 장중 스냅샷 통합조회 — 현재가·등락률·시가·고가·저가·누적거래량·누적거래대금을
    inquire-price 1회 호출로 전부 추출(중복 API호출 절감, _price_full/_price_and_turnover가
    각자 따로 부르던 걸 한 번에). VWAP(=누적거래대금/누적거래량)도 함께 계산. 실패 시 None."""
    try:
        r = requests.get(f"{KIS_BASE}/uapi/domestic-stock/v1/quotations/inquire-price",
                         headers={"authorization": f"Bearer {token}", "appkey": key,
                                  "appsecret": secret, "tr_id": "FHKST01010100"},
                         params={"fid_cond_mrkt_div_code": "J", "fid_input_iscd": code}, timeout=6)
        _j = r.json()
        if str(_j.get("rt_cd", "")).strip() not in ("0", ""):
            return None
        o = _j.get("output", {})
        if not (isinstance(o, dict) and o):
            return None
        _vol = _to_int(o.get("acml_vol"))
        _turn = _to_int(o.get("acml_tr_pbmn"))
        return {"px": _to_int(o.get("stck_prpr")),
                "chg": float(str(o.get("prdy_ctrt", 0)).replace(",", "") or 0),
                "open": _to_int(o.get("stck_oprc")), "high": _to_int(o.get("stck_hgpr")),
                "low": _to_int(o.get("stck_lwpr")), "vol": _vol, "turn": _turn,
                "vwap": (_turn / _vol) if (_turn and _vol) else None}
    except Exception:
        return None


def check_a_grade_pullback(token, key, secret, now_kst, state, token_tg, chat_id, sev=1):
    """[V25.64] A급 눌림 매매(사용자 요청 — 퍼플렉시티 상담 검토 반영) — 기존 눌림매매
    (check_pullback_scan)는 일봉 5/20일선을 지지 기준으로 쓰는데, 이건 '오늘 당일' 형성된
    지지존만 본다: 전일종가·당일시가·오늘 첫 상승파동의 50%되돌림(당일 고저 중간값 근사)·
    VWAP 중 2개 이상이 겹치는 가격대에서 지지가 확인된 뒤, 직전 5분봉 고점을 거래량 재증가와
    함께 돌파할 때만 알림 — 매수확정 아님, 관찰·알림용(자동매수 없음, 강의 원칙과 동일).
    종목조건: 당일 +5~15%(15%초과=추격금지·관찰만 다른 스캐너가 담당) · 재료확인(S/A/T 중 하나,
    무재료 제외) · 거래대금 100억+ 유지 · 코스피/코스닥 급락(-1%↓) 아님.
    ※ 5분봉은 스냅샷 가격을 5분 버킷별로 누적한 근사(진짜 캔들 API 아님, check_bar15와 동일 기법).
    1분봉 정밀 진입 확인은 사용자가 HTS로 직접(강의 원칙: 알림만).
    09:15~15:00, 종목별 하루 1회, 리스크오프 억제."""
    m = now_kst.hour * 60 + now_kst.minute
    if not ((9 * 60 + 15) <= m <= (15 * 60)) or sev == 2:
        return
    _kospi = _kospi_index_kis(token, key, secret)
    # [V25.65] 감사 결과 — check_oversold_bounce는 코스피 ≤-1.3%부터 '이때가 기회'로 활성화되는데,
    # 이 함수는 -1.0%부터 '신규 단타 금지'로 멈춰서, -1.0~-1.3% 구간과 그 이하에서 두 함수가
    # 동시에 정반대 메시지를 보낼 수 있었음. 같은 코스피 급락 기준선(-1.3%)으로 맞춤(퍼플렉시티
    # 조건의 취지는 유지 — 급락 이후엔 '무작정 단타 신규진입'만 멈추고, 그 이하 구간은
    # oversold_bounce의 엄격 게이트(대형주·수급확인 등) 통과분만 예외로 허용).
    if _kospi is not None and _kospi <= -1.3:          # 코스피 급락일 신규 단타 보류(퍼플렉시티 조건)
        return
    today = now_kst.strftime("%Y%m%d")
    sent = state.get("a_pullback_sent", {})
    if sent.get("_day") != today:
        sent = {"_day": today}
    track = state.get("a_pullback_track", {})
    if track.get("_day") != today:
        track = {"_day": today}
    _bidx = m // 5
    _budget = 0
    _sent_n = 0
    for s in _volume_rank(token, key, secret, top=40):
        cd, nm, px0, chg, turn = s["code"], s["name"], s["px"], s["chg"], s["turnover"]
        if not px0 or not turn or any(k in str(nm) for k in _EARLY_ETF_KW):
            continue
        if sent.get(cd):
            continue
        if not (5.0 <= (chg or 0) <= 15.0):             # +5~15%만(15%초과 추격금지 — 퍼플렉시티 조건)
            continue
        if turn < 10_000_000_000:                       # 거래대금 100억+ 유지(급등주 기준)
            continue
        _budget += 1
        if _budget > 20:
            break
        _ng, _nbad = _news_grade(cd)
        if _nbad or _ng not in ("S", "A", "T"):         # 직접재료·테마재료 확인 필수(무재료 추격 금지)
            continue
        snap = _intraday_snapshot(token, key, secret, cd)
        if not snap or not snap.get("px"):
            continue
        px = snap["px"]
        _t = track.get(cd)
        if not _t or _t.get("bidx") != _bidx:
            _hist = list(_t.get("hist", [])) if _t else []
            if _t and _t.get("bidx") is not None:       # 직전 버킷 완성 — 기록에 추가
                _hist.append({"high": _t["cur_high"],
                              "vd": max(0, (snap.get("vol") or 0) - (_t.get("vol0") or 0))})
                _hist = _hist[-6:]
            track[cd] = {"bidx": _bidx, "cur_high": px, "vol0": snap.get("vol") or 0, "hist": _hist}
            if len(_hist) >= 2:
                _last, _prev = _hist[-1], _hist[-2]
                _avgvd = sum(h["vd"] for h in _hist[:-1]) / max(1, len(_hist) - 1)
                _breakout = (_last["high"] > _prev["high"]) and (_last["vd"] > _avgvd)
                if _breakout:
                    _prevclose = px / (1 + (chg or 0) / 100) if (chg or 0) != -100 else None
                    _wave_mid = (((snap.get("high") or px) + (snap.get("low") or px)) / 2)
                    _zones = [z for z in (_prevclose, snap.get("open"), _wave_mid, snap.get("vwap")) if z]
                    _near = sum(1 for z in _zones if abs(px / z - 1) <= 0.015)
                    # [V25.65] 눌림·반등 계열 5개 함수 중복알림 방지 — 오늘 다른 함수가 이 종목을 먼저 잡았으면 스킵
                    if _near >= 2 and _claim_daily_signal(state, "pullback", cd, now_kst):
                        _stop = int(px * 0.98); _t1 = int(px * 1.03)
                        _mat = "🔥재료S" if _ng == "S" else "🟢재료A" if _ng == "A" else "🔵재료T(테마)"
                        if send_telegram(token_tg, chat_id,
                                         f"{SIG_BUY}\n📐 [A급 눌림·5분봉 재돌파] {nm} {px:,}({(chg or 0):+.1f}%)\n"
                                         f"지지존 {_near}개 겹침(전일종가·시가·파동50%·VWAP 中) · "
                                         f"직전 5분봉 고점 {_prev['high']:,} 거래량 재증가와 돌파\n"
                                         f"거래대금 {(turn or 0)/1e8:,.0f}억 · {_mat}\n"
                                         f"진입 {px:,} · 손절 {_stop:,}(-2%) · 1차익절 {_t1:,}(+3%·절반)\n"
                                         f"⚠️ 1분봉에서 눌림·재돌파 재확인 후 지정가 진입(자동매수 아님) · "
                                         f"+3% 도달 후 잔여분 손절선 진입가로 상향 · 직전 5분봉 저점 이탈시 잔여 정리 · "
                                         f"하루 1회 손절 시 같은 유형 재진입 금지"):
                            sent[cd] = True
                            _sent_n += 1
                            _log_signal(state, now_kst, "A급눌림", nm, cd, px)
                            print(f"[A급눌림] {nm} {px:,} — 지지존{_near}개·5분봉재돌파(거래량{_last['vd']:,.0f} "
                                  f"> 평균{_avgvd:,.0f})")
        else:
            _t["cur_high"] = max(_t["cur_high"], px)
    state["a_pullback_sent"] = sent
    state["a_pullback_track"] = track
    if _sent_n == 0:
        print(f"[A급눌림] {now_kst.strftime('%H:%M')} 스캔 완료 — 1차후보(재료확인+거래대금 통과) {_budget}종 "
              f"중 발송 0건"
              + ("(후보 자체가 없음)" if _budget == 0 else "(지지존·5분봉재돌파 조건 미충족 — 버킷 데이터 축적 중일 수도)"))


def check_entries(token, key, secret, now_kst, state, token_tg, chat_id, lineup, sev=1):
    """진입(초록) 3-조건 상시 감시 — 라인업, 제로아워(09:00~10:00) 창.
    조건: 거래대금 ≥ 임계(대형300/중소150억) AND 프로그램·외인·기관 추정금액 모두 (+).
    신규 충족 종목만 종목별 당일 1회 텔레그램. 반환: 스냅샷용 리스트.
    [V16.9 다이어트] sev==2(리스크오프) 또는 낙폭과대 급락주(이격≤-10%+하락)면 발송 억제(스냅샷엔 남김)."""
    m = now_kst.hour * 60 + now_kst.minute
    if not ((9 * 60) <= m <= (10 * 60)):            # 만쥬 제로아워 밖 → 감시 안 함
        return []
    if _regime_today(token, key, secret, now_kst, state) == "lowgap":   # [V25.26] 저갭/박스장 진입 억제
        return []
    today = now_kst.strftime("%Y%m%d")
    sent = state.get("entry_sent", {})
    if sent.get("_day") != today:
        sent = {"_day": today}
    out = []
    for code, name in _lineup_plus_turnover(token, key, secret, lineup):
        px, chg, turn = _price_and_turnover(token, key, secret, code)
        if not px or not turn:
            continue
        need = SNIPER_LARGE if px >= SNIPER_LARGECAP_PX else SNIPER_SMALL
        frn_q, org_q = _investor_est(token, key, secret, code)
        prog_amt, frn_amt, org_amt = (frn_q + org_q) * px, frn_q * px, org_q * px
        # [V13.9] 급등 대장주 역설 해소 — '외인·기관 모두 +'(and)는 갭상승 급등주에서 기관 차익실현(-)에 걸려 탈락.
        #   → 외인 순매수(+) 필수 & 외인+기관 순매수 합(+)이면 통과(기관 매도해도 외인이 더 크면 진입).
        entry_ok = (turn >= need and frn_amt > 0 and prog_amt > 0)
        if not entry_ok:
            continue
        _org_txt = "외인·기관 동반(+)" if org_amt > 0 else "외인 주도(기관 차익실현 中)"
        # [V16.1] 과열 게이트 — 이미 +5%↑ 급등 or 20MA 이격 7%↑면 '매수(강)' 대신 '관찰(눌림 대기)'.
        #   추격 방지: 수급 확인형 신호는 늦어서 이미 오른 뒤 뜸 → 과열이면 눌림에서 재진입.
        _disp = None
        try:
            _disp = _ma20_disparity(token, key, secret, code, px)
        except Exception:
            pass
        _overheat = ((chg is not None and chg >= 5.0) or (_disp is not None and _disp >= DISP_WARN))
        # [V16.9] 낙폭과대 급락주(떨어지는 칼) — 이격 -10%↓ + 당일 하락. 수급(+)이어도 추격 금지.
        _falling = (_disp is not None and _disp <= -10.0 and (chg or 0) < -1.0)
        _disp_txt = f" · 20MA 이격 {_disp:+.1f}%" if _disp is not None else ""
        out.append({"name": name, "code": code, "px": px, "chg": chg,
                    "turnover_eok": round(turn / 1e8, 0),
                    "prog_eok": round(prog_amt / 1e8, 1)})
        if sev == 2 or _falling:               # [V16.9] 리스크오프·낙폭과대 → 매수 신호 억제(모순/추격 방지)
            continue
        if _overheat:
            _wkey = "w_" + code
            if not sent.get(_wkey):
                send_telegram(token_tg, chat_id,
                              f"{SIG_WATCH}\n🟡 관찰(과열) — {name}\n"
                              f"이미 +{(chg or 0):.1f}% 급등{_disp_txt} — 추격 금지, 눌림(20MA/전고 지지) 대기\n"
                              f"수급: 외인 {frn_amt/1e8:+,.0f}억 · 거래대금 {turn/1e8:,.0f}억 · {px:,} · {now_kst.strftime('%H:%M')} KST\n"
                              f"※눌림 와서 과열 풀리면 '진입 시그널' 재발송")
                sent[_wkey] = True
        elif not sent.get(code):
            # [V18.3] 뉴스 재료 확인 — 악재면 진입 스킵, 재료 등급은 메시지에 표기
            _eng, _ebad = _news_grade(code)
            if _ebad:
                continue                          # 악재 감지 → 진입 보류
            _emat = ("🔥재료 강함(S급)" if _eng == "S" else "🟢재료 있음(A급)" if _eng == "A"
                     else "⚠️재료 미확인(순수 수급)")
            _bt = _big_trend_tag(token, key, secret, code, px)
            # [7.152] 저성과 신호 발송 축소 — 발송은 끄되 로깅(dedup 마킹 포함)은 그대로 유지.
            if "진입" not in MUTED_SIGNALS:
                send_telegram(token_tg, chat_id,
                              f"{SIG_BUY_STRONG}\n🌅[아침단타·당일청산] 🟢 진입 시그널 — {name}\n"
                              f"거래대금 {turn/1e8:,.0f}억(임계 {need/1e8:,.0f}↑) · {_org_txt} · 순매수 합 (+){_disp_txt} · {_emat}{_bt}\n"
                              f"외인 {frn_amt/1e8:+,.0f}억 · 기관 {org_amt/1e8:+,.0f}억 · 현재가 {px:,} ({(chg or 0):+.2f}%) · {now_kst.strftime('%H:%M')} KST\n"
                              f"🔌 HTS 동기화 후 원클릭 타격 · -1R 손절 세팅")
            sent[code] = True
            _log_signal(state, now_kst, "진입", name, code, px)   # [V17.6] 성적표 적립
    state["entry_sent"] = sent
    return out


def check_nq_cross(now_kst, state, token_tg, chat_id):
    """나스닥선물 0선 돌파 알림 — 음(-)→양(+) 반등 / 양(+)→음(-) 악화. 방향별 120분 쿨다운(출렁임 방지).
    장 관련 시간(08:00~20:00)만. 반환: 현재 nq%(스냅샷 참고용) 또는 None."""
    m = now_kst.hour * 60 + now_kst.minute
    if not ((8 * 60) <= m <= (20 * 60)):
        return None
    nq = _pct("NQ=F")
    if nq is None:
        return None
    _prev = state.get("nq_prev")
    _now_ts = int(now_kst.timestamp())
    # [V16.9 다이어트] 0선 데드밴드 — |nq| < 0.15%면 '돌파'로 안 침(0.00% 근처 진동 무시).
    #   + 반전 가드: 직전 반대방향 크로스로부터 30분 이내면 발송 안 함(양↔음 핑퐁 차단).
    _NQ_DEAD = 0.15
    _last_cross_ts = max(int(state.get("nq_up_ts", 0)), int(state.get("nq_dn_ts", 0)))
    _reversal_ok = (_now_ts - _last_cross_ts) >= 1800
    if _prev is not None:
        if _prev < 0 <= nq and nq >= _NQ_DEAD and _reversal_ok and (_now_ts - int(state.get("nq_up_ts", 0))) >= 7200:
            send_telegram(token_tg, chat_id,
                          f"{SIG_INFO}\n📈 나스닥선물 양전(+) — 0선 상향 돌파\n"
                          f"나스닥100 선물 {nq:+.2f}% (음→양 전환)\n"
                          f"{now_kst.strftime('%m/%d %H:%M')} KST · 익일 갭상승 힌트·위험선호 회복")
            state["nq_up_ts"] = _now_ts
        elif _prev >= 0 > nq and nq <= -_NQ_DEAD and _reversal_ok and (_now_ts - int(state.get("nq_dn_ts", 0))) >= 7200:
            send_telegram(token_tg, chat_id,
                          f"{SIG_CAUTION}\n📉 나스닥선물 음전(-) — 0선 하향 돌파\n"
                          f"나스닥100 선물 {nq:+.2f}% (양→음 전환)\n"
                          f"{now_kst.strftime('%m/%d %H:%M')} KST · 위험회피↑·신규매수 주의")
            state["nq_dn_ts"] = _now_ts
    state["nq_prev"] = nq
    return nq


NQ_SUPPORT_MIN = 15   # 저점 근처에서 신저가 없이 이 분(分)만큼 버티면 '지지(하락 멈춤)' 예고


def check_nq_rebound(now_kst, state, token_tg, chat_id):
    """[V14.5/V14.7] 나스닥선물 2단계 — ①지지(하락 멈춤) 예고 → ②반등 확정. 반도체 선행지표.
    저점 -0.5%↓ 빠진 뒤: 15분+ 신저가 없으면 🟡지지 예고, +0.4%p 회복하면 🔔반등 확정. 08:00~20:00만."""
    m = now_kst.hour * 60 + now_kst.minute
    if not ((8 * 60) <= m <= (20 * 60)):
        return None
    nq = _pct("NQ=F")
    if nq is None:
        return None
    now_ts = int(now_kst.timestamp())
    today = now_kst.strftime("%Y%m%d")
    r = state.get("nq_reb") or {}
    if r.get("day") != today:
        r = {"day": today, "low": nq, "low_ts": now_ts, "alerted": False, "support": False}
    if nq < r.get("low", nq):                        # 새 저점 → 지지·반등 둘 다 재무장
        r["low"] = nq; r["low_ts"] = now_ts; r["alerted"] = False; r["support"] = False
    low = r.get("low", nq); reb = nq - low
    try:
        wti = _wti_pct()
    except Exception:
        wti = None
    wti_txt = f" · WTI {wti:+.2f}%" if isinstance(wti, (int, float)) else ""
    # ① 지지(하락 멈춤) 예고 — 저점 -0.5%↓ + 신저가 15분+ 없음 + 아직 반등확정 전(예고일 뿐, 매수 아님)
    if (low <= -0.5 and not r.get("support") and not r.get("alerted")
            and reb < 0.4 and (now_ts - r.get("low_ts", now_ts)) >= NQ_SUPPORT_MIN * 60):
        send_telegram(token_tg, chat_id,
                      f"{SIG_WATCH}\n🟡 나스닥선물 하락 멈춤(지지) — 저점 {low:+.2f}% 근처 {NQ_SUPPORT_MIN}분+ 버팀{wti_txt}\n"
                      f"반도체 대장주 반등 '준비' 단계 (아직 매수 아님 — 반등 확정 대기)\n"
                      f"{now_kst.strftime('%m/%d %H:%M')} KST")
        r["support"] = True
    # ② 반등 확정 — 저점 대비 +0.4%p 회복
    if low <= -0.5 and reb >= 0.4 and not r.get("alerted"):
        send_telegram(token_tg, chat_id,
                      f"{SIG_WATCH}\n🔔 나스닥선물 반등 확정 — 저점 {low:+.2f}% → 현재 {nq:+.2f}% (+{reb:.2f}%p){wti_txt}\n"
                      f"반도체 대장주(삼성전자·SK하이닉스) 반등 초입 주목\n"
                      f"{now_kst.strftime('%m/%d %H:%M')} KST · 나선 따라 반도체 반등 가능 — 수급 확인 후 대응")
        r["alerted"] = True
    state["nq_reb"] = r
    return nq


def check_index_rebound(now_kst, state, token_tg, chat_id):
    """[V14.6] 지수(코스피/코스닥) 오후 저점 대비 반등 알림 — 종가베팅 타이밍.
    오후 12:00~15:20 집중. 지수 -0.7%↓ 빠진 뒤 +0.3%p 회복 시 1회 알림(새 저점 시 재무장)."""
    m = now_kst.hour * 60 + now_kst.minute
    if not ((12 * 60) <= m <= (15 * 60 + 20)):     # 오후(점심 후~종가전)만
        return None
    kp = _pct("^KS11"); kq = _pct("^KQ11")
    vals = [x for x in (kp, kq) if x is not None]
    if not vals:
        return None
    idx = sum(vals) / len(vals)
    today = now_kst.strftime("%Y%m%d")
    r = state.get("idx_reb") or {}
    if r.get("day") != today:
        r = {"day": today, "low": idx, "alerted": False}
    if idx < r.get("low", idx):
        r["low"] = idx; r["alerted"] = False       # 새 저점 → 재무장
    low = r.get("low", idx); reb = idx - low
    if low <= -0.7 and reb >= 0.3 and not r.get("alerted"):
        kp_txt = f"코스피 {kp:+.2f}%" if kp is not None else ""
        kq_txt = f"코스닥 {kq:+.2f}%" if kq is not None else ""
        _both = " · ".join(x for x in (kp_txt, kq_txt) if x)
        send_telegram(token_tg, chat_id,
                      f"{SIG_WATCH}\n🔔 지수 오후 반등 — 저점 {low:+.2f}% → 현재 {idx:+.2f}% (+{reb:.2f}%p)\n"
                      f"{_both}\n오후 저점 반등 = 종가베팅 타이밍 주목 · 수급(외인·기관)·종목 확인 후 대응\n"
                      f"{now_kst.strftime('%m/%d %H:%M')} KST")
        r["alerted"] = True
    state["idx_reb"] = r
    return idx


# [V13.7] 야간 미장 흐름 알림 — 20:00~익일 08:00(미국장 22:30~05:00 KST 커버).
US_OVN_SOX_THR = 2.0   # SOX ±2% 돌파 시 야간 알림(내일 아침 반도체 갭 힌트)


def check_us_overnight(now_kst, state, token_tg, chat_id):
    """미장 야간 흐름 알림 — 20:00~08:00. 반도체(SOX) 중심 강/약 이벤트 + 나스닥선물·주요 반도체 맥락.
    SOX ±2% 돌파 시 방향별 120분 쿨다운으로 1회 알림(스팸 방지). 국장 종배·아침 대응 힌트.
    ※ 20:00~22:30은 미국 현물 개장 전이라 SOX가 전일 종가일 수 있음(나스닥선물은 야간 실시간)."""
    m = now_kst.hour * 60 + now_kst.minute
    if not (m >= 20 * 60 or m <= 8 * 60):   # 야간 창(20:00~익일 08:00)만
        return None
    sox = _pct("^SOX")
    nq = _pct("NQ=F")
    if sox is None:
        return None
    # [V25.1] 미국 현물 개장(약 22:30 KST) 전 20:00~22:30은 SOX가 전일 종가(stale) → 알림 억제.
    #   (개장 전 어제 SOX로 '미장 반도체 강/약세' 헛알림 방지. 나스닥선물 실시간은 check_nq_cross가 담당.)
    if (20 * 60) <= m < (22 * 60 + 30):
        return sox
    _now_ts = int(now_kst.timestamp())
    # [V16.9 다이어트] '밤당 1회(방향별)' — 같은 SOX 약세/강세를 새벽 내내 반복 발송하던 스팸 제거.
    #   밤 id: 새벽(08시 이전)은 전날 저녁 세션 소속 → 전일 날짜로 묶음.
    _night = (now_kst - datetime.timedelta(days=1)).strftime("%Y%m%d") if m <= 8 * 60 else now_kst.strftime("%Y%m%d")

    def _semis_txt():
        _parts = []
        for _tk, _nm in (("NVDA", "엔비디아"), ("AVGO", "브로드컴"), ("MU", "마이크론")):
            _v = _pct(_tk)
            if _v is not None:
                _parts.append(f"{_nm} {_v:+.1f}%")
        return " · ".join(_parts)

    _nqtxt = f"나스닥선물 {nq:+.2f}%" if nq is not None else "나스닥선물 확인불가"
    if sox >= US_OVN_SOX_THR and state.get("us_ovn_up_night") != _night:
        _semis = _semis_txt()
        send_telegram(token_tg, chat_id,
                      f"{SIG_BUY}\n🌙🟢 미장 반도체 강세 — SOX {sox:+.2f}%\n"
                      f"{_nqtxt}" + (f" · {_semis}" if _semis else "") + "\n"
                      f"{now_kst.strftime('%m/%d %H:%M')} KST · 내일 아침 반도체 갭상승 우호")
        state["us_ovn_up_night"] = _night
    elif sox <= -US_OVN_SOX_THR and state.get("us_ovn_dn_night") != _night:
        _semis = _semis_txt()
        send_telegram(token_tg, chat_id,
                      f"{SIG_CAUTION}\n🌙🔴 미장 반도체 약세 — SOX {sox:+.2f}%\n"
                      f"{_nqtxt}" + (f" · {_semis}" if _semis else "") + "\n"
                      f"{now_kst.strftime('%m/%d %H:%M')} KST · 내일 아침 갭하락 주의·종배 비중 축소")
        state["us_ovn_dn_night"] = _night
    return sox


def check_morning_riskoff(now_kst, state, token_tg, chat_id):
    """[V25.5] 아침 비상 점검 넛지 — 밤사이 미국 급락 시 08:00~08:15 보유 점검 알림(당일 1회).
    나스닥선물 -1.5%↓(또는 SOX -3%↓)면 발송. ★강제 손절 아님 — '점검·약한 종목 우선 정리 검토·
    손절선 확인'을 유도해 감정적 경직(존버) 방지. NXT 프리마켓(08:00~08:50)에 대응 가능.★"""
    m = now_kst.hour * 60 + now_kst.minute
    if not ((8 * 60) <= m <= (8 * 60 + 15)):
        return
    today = now_kst.strftime("%Y%m%d")
    if state.get("morning_riskoff_day") == today:
        return
    nq = _pct("NQ=F"); sox = _pct("^SOX")
    _crash = (nq is not None and nq <= -1.5) or (sox is not None and sox <= -3.0)
    if not _crash:
        return
    _us = []
    if nq is not None:
        _us.append(f"나스닥선물 {nq:+.1f}%")
    if sox is not None:
        _us.append(f"SOX {sox:+.1f}%")
    if send_telegram(token_tg, chat_id,
                     f"{SIG_CAUTION}\n🚨 아침 비상 점검 — 밤사이 미국 급락\n"
                     f"{' · '.join(_us)}\n"
                     f"① 보유 종목 손절선(−2%) 재확인 ② 비주도주·약한 종목 우선 정리 검토 "
                     f"③ NXT 프리마켓(08:00~08:50)에서 미리 대응 가능\n"
                     f"⚠️ 강제 매도 아님 — 8시 선물은 9시 개장가와 다를 수 있음. "
                     f"감정적 경직 말고 '계획대로' 대응 · 물타기 금지\n{now_kst.strftime('%m/%d %H:%M')} KST"):
        state["morning_riskoff_day"] = today
        print(f"[아침비상] 미국 급락 점검 알림 발송 — {' · '.join(_us)}")


def check_morning_lineup_finalize(now_kst, state, token_tg, chat_id, gemini_key, kis_key=None, kis_secret=None):
    """[V25.59] 아침 라인업 최종점검(사용자 요청) — 저녁 브리핑(17~22시)은 미국장이 열리기도 전
    데이터(선물 지표일 뿐)로 내일 라인업을 고른다. 07:00~08:35(장전브리핑 08:40 이전)에 '실제로
    마감된' 미국장 실측 + 간밤 신규뉴스로 그 선정을 한 번 더 검증해 최종 확정한다.
    ★새 종목을 새로 추가하지 않음 — 저녁 라인업 안에서 '유지/제외'만 판단(간밤 악재·미국장 반대방향
    확인 시 제외). Gemini 없으면 간밤 악재 뜬 종목만 기계적으로 제외(최소 안전장치).
    당일 1회, 저녁브리핑이 성공적으로 오늘 라인업을 세팅했을 때만(auto_day==오늘) 동작·
    사용자가 수동 지정한 라인업은 건드리지 않음."""
    m = now_kst.hour * 60 + now_kst.minute
    if not ((7 * 60) <= m <= (8 * 60 + 35)):
        return
    today = now_kst.strftime("%Y%m%d")
    if state.get("morning_lineup_day") == today:
        return
    if state.get("auto_day") != today or not watchlist_is_auto():
        return                              # 저녁 라인업이 오늘 것으로 세팅 안 됐거나 수동 라인업 → 스킵
    lineup = load_lineup()
    if not lineup:
        return
    state["morning_lineup_day"] = today     # 실패해도 하루 1회만 시도(API 낭비 방지)
    try:
        _ct = kis_token(kis_key, kis_secret) if (kis_key and kis_secret) else None
        _, _, _mdetail, _ = compute_macro(_ct, kis_key, kis_secret)
    except Exception:
        _mdetail = ""
    _news = _rss_news(50, hours=14)         # 저녁브리핑 이후~오늘 아침(간밤 신규뉴스)
    _news_batch = "\n".join(f"[{a.get('src', '')} {a.get('time', '')}] {a['title']}" for a in _news[:60])
    _bad_codes = set()
    _stock_lines = []
    for cd, nm in lineup:
        _ng, _nbad = _news_grade(cd)
        if _nbad:
            _bad_codes.add(cd)
        _tt = _stock_news_titles(cd, 3)
        _stock_lines.append(f"- {nm}({cd}): " + (" / ".join(_tt[:3]) if _tt else "(간밤 신규뉴스 없음)"))
    _stock_block = "\n".join(_stock_lines)
    _final = list(lineup)
    _reason = ""
    if gemini_key:
        _prompt = ("너는 한국 주식 실전 트레이더야. 어젯밤(장 마감 후) 아래 종목들을 '오늘 감시 라인업'으로 "
                   "선정해뒀는데, 지금은 개장 전 아침이고 미국장이 실제로 마감된 뒤야. 아래 [오늘 아침 "
                   "실측 시장데이터](미국장 실제 마감 결과)와 [간밤 신규뉴스]를 반영해서 이 라인업을 "
                   "최종 점검해줘. ★새 종목을 추가하지 말고, 기존 라인업 안에서만 유지/제외를 판단해★ "
                   "(제외 사유: 간밤 악재·미국장 실측이 재료와 반대방향·재료 소멸/선반영).\n\n"
                   f"[오늘 아침 실측 시장데이터(미국장 실제 마감)]\n{_mdetail}\n\n"
                   f"[어제 저녁 선정 라인업]\n" + "\n".join(f"- {nm}({cd})" for cd, nm in lineup) + "\n\n"
                   f"[각 종목 간밤 신규뉴스]\n{_stock_block}\n\n"
                   f"[간밤 전체 뉴스 헤드라인]\n{_news_batch}\n\n"
                   "[출력 — 라인업 종목만, 한 줄씩, 반드시 종목명(6자리코드) 포함]\n"
                   "✅ 유지: 종목명(코드) — 한줄사유\n"
                   "❌ 제외: 종목명(코드) — 한줄사유")
        _resp = _gemini_generate(gemini_key, _prompt)
        if _resp:
            import re as _re3
            _excluded = {_m.group(1) for _line in _resp.splitlines() if _line.strip().startswith("❌")
                        for _m in [_re3.search(r"\((\d{6})\)", _line)] if _m}
            if _excluded:
                _final = [(cd, nm) for cd, nm in lineup if cd not in _excluded]
                _reason = _resp
    if not _reason and _bad_codes:          # Gemini 미가동/무변경 시 최소 안전장치 — 간밤 악재만 기계적 제외
        _final = [(cd, nm) for cd, nm in lineup if cd not in _bad_codes]
    if not _final:                          # 전부 제외됐으면 공백 방지 — 원래 라인업 유지
        _final = list(lineup)
    if _final != lineup:
        save_auto_lineup(_final, desc=f"아침 최종화({now_kst.strftime('%m/%d')} — 미국장 마감 실측+간밤뉴스 "
                                       "반영, 저녁브리핑 원안에서 일부 제외)")
        _removed = [nm for cd, nm in lineup if cd not in {c for c, _ in _final}]
        send_telegram(token_tg, chat_id,
                      f"{SIG_WATCH}\n🌅 [아침 라인업 최종점검] 간밤 미국장·뉴스 반영\n"
                      f"❌ 제외: {', '.join(_removed)}\n"
                      f"✅ 최종 라인업: {', '.join(nm for _, nm in _final) if _final else '(없음)'}"
                      + (f"\n\n{_reason[:800]}" if _reason else ""))
        print(f"[아침라인업최종화] 제외 {len(_removed)}종 — 최종 {len(_final)}종")
    else:
        print(f"[아침라인업최종화] 변경없음 — {len(lineup)}종 그대로 유지")


def _pick_mode(now_kst):
    """현재 KST 시각 기준 오늘의 픽 성격. 만쥬=오전 초단타(09~10), 돌팬티=오후 종가베팅(13~15:30)."""
    m = now_kst.hour * 60 + now_kst.minute
    if 9 * 60 <= m <= 10 * 60:
        return {"tag": "만쥬式", "when": "오전 초단타 (09~10시 승부처)"}
    if 13 * 60 <= m <= 15 * 60 + 30:
        return {"tag": "돌팬티式", "when": "오후 종가베팅 구간"}
    return {"tag": "참고", "when": "픽 유효 시간대 아님 (참고용)"}


# ══════════════════════════════════════════════════════════════════════════
# 📓 매매일지 & 복기 — 초보용 자동 브리핑(08:50) + 복기 리포트(15:35)
#   하루 동안 뜬 신호(시가저격·진입·전조·A급·매크로 국면)를 state['journal']에 누적,
#   장전엔 '오늘 판', 마감엔 '오늘 복기'를 텔레그램으로 한 방에 정리. 어려운 용어 X.
# ══════════════════════════════════════════════════════════════════════════
def journal_reset_if_needed(state, today):
    j = state.get("journal") or {}
    if j.get("_day") != today:
        j = {"_day": today, "snipers": [], "entries": [], "precursors": [],
             "aces": [], "supply_turns": [], "sev_hi": 0, "sev_lo": 2, "macro_last": "",
             "outage_at_hi": False}
    state["journal"] = j
    return j


def journal_accumulate(state, snap):
    """매 루프 결과(snap)를 오늘 일지에 누적 — 중복 종목/시그널은 1회만."""
    j = state.get("journal") or {}
    def _addname(key, name):
        if name and name not in j.get(key, []):
            j.setdefault(key, []).append(name)
    for s in (snap.get("snipers") or []):
        _addname("snipers", s.get("name"))
    for e in (snap.get("entries") or []):
        _addname("entries", e.get("name"))
    for t in (snap.get("supply_turns") or []):
        _addname("supply_turns", t.get("name"))
    if snap.get("precursor"):
        _pc = f"{snap['precursor'].get('from')}→{snap['precursor'].get('to')}"
        _addname("precursors", _pc)
    for a in (snap.get("ace") or []):
        _addname("aces", a.get("name"))
    _macro = snap.get("macro") or {}
    _sev = _macro.get("sev")
    if isinstance(_sev, int):
        # [V26.4] 사용자 제보 반영 — "데이터 outage"로 sev=2가 된 날인데 실제로는 신호가 다 뜨고
        # 라인업 성적도 좋았는데(9/18 SK하이닉스 +6.42%), 마감복기 결론이 "무포지션이 정답"이라고
        # 나와서 실제 결과와 반대되는 코칭을 하고 있었음. sev_hi를 갱신하는 그 순간의 원인이
        # outage였는지를 같이 기록해, 결론 문구가 진짜 리스크오프와 데이터 장애를 구분하게 함.
        if _sev > j.get("sev_hi", 0):
            j["outage_at_hi"] = "outage" in (_macro.get("text") or "")
        j["sev_hi"] = max(j.get("sev_hi", 0), _sev)   # 오늘 최악 국면
        j["sev_lo"] = min(j.get("sev_lo", 2), _sev)   # 오늘 최선 국면
    j["macro_last"] = _macro.get("text", "")
    state["journal"] = j


def _lineup_perf(token, key, secret, lineup):
    """라인업 종목 등락률·거래대금 스냅 — 브리핑/복기 성적표용. [{name,chg,turn_eok}]."""
    rows = []
    if not token:
        return rows
    for code, name in lineup:
        px, chg, turn = _price_and_turnover(token, key, secret, code)
        if px:
            rows.append({"name": name, "chg": chg or 0.0, "turn_eok": round((turn or 0) / 1e8, 0)})
    return rows


_SEV_ICON = {0: "🟢 양호", 1: "🟡 중립", 2: "🔴 리스크오프"}


def send_interval_brief(now_kst, state, token_tg, chat_id, snap):
    """[V13.2 스팸 방지] 정규장(09:00~15:20) 30분 주기 '요약 브리핑' 1건.
    개별 격발(시가저격·15분봉 등)은 그대로 두고, 상태 변화가 없어도 30분마다 한 줄 현황만 발송.
    → 분 단위 체감 폭주를 억제하고 '지금 시장이 어떤 국면인지'를 정기적으로 상기."""
    m = now_kst.hour * 60 + now_kst.minute
    if not ((9 * 60) <= m <= (15 * 60 + 20)):
        return
    today = now_kst.strftime("%Y%m%d")
    _last = state.get("interval_brief_ts", 0)
    if state.get("interval_brief_day") != today:
        _last = 0
        state["interval_brief_sig"] = None            # 날짜 바뀌면 시그니처도 초기화
    if (int(now_kst.timestamp()) - int(_last)) < 1800:      # 30분 쿨다운(발송 최소 간격)
        return
    macro = snap.get("macro") or {}
    sev = macro.get("sev")
    _mtxt = macro.get("text") or _SEV_ICON.get(sev, "—")
    _sup = snap.get("supply") or {}
    _inf = _sup.get("inflow"); _outf = _sup.get("outflow")
    _flow = (f"{_outf['sector']}➡️{_inf['sector']}(+{_inf['net_eok']:,.0f}억)"
             if (_inf and _outf) else "특이 자금이동 없음")
    _ace_n = len(snap.get("ace") or [])
    _entry_n = len(snap.get("entries") or [])
    _top = snap.get("top_pick") or {}
    _topn = f"{_top.get('name')}(+{_top.get('amt_eok'):,.0f}억)" if _top else "—"
    # [V16.9 다이어트] 상태가 바뀔 때만 발송 — sev·자금흐름·A급수·진입수·원톱이 직전과 같으면 침묵.
    #   → 하루 11개 '리스크오프·0종' 복붙 스팸 제거. (첫 브리핑은 항상 1회 발송)
    # [V25.30] 시그니처엔 '변하는 금액' 빼고 구조(섹터·종목명·개수)만 — 금액 미세변동으로 30분마다
    #   재발송되던 스팸 해결. 원톱 종목명·수급 방향 섹터·개수 바뀔 때만 발송.
    _flow_sig = (f"{_outf['sector']}>{_inf['sector']}" if (_inf and _outf) else "none")
    _sig = f"{sev}|{_flow_sig}|{_ace_n}|{_entry_n}|{_top.get('name', '—')}|{1 if macro.get('overheat') else 0}"
    if state.get("interval_brief_sig") == _sig:
        state["interval_brief_ts"] = int(now_kst.timestamp())   # 침묵해도 타이머는 갱신(다음 판정 30분 뒤)
        return
    _msg = (f"{SIG_INFO}\n📋 요약 브리핑(변동) · {now_kst.strftime('%H:%M')} KST\n"
            f"매크로: {_mtxt}\n"
            f"수급흐름: {_flow}\n"
            f"A급 {_ace_n}종 · 진입후보 {_entry_n}종 · 원톱 {_topn}")
    if macro.get("overheat"):
        _msg += "\n🔥 주도주 과열 — 눌림목 대기(추격 금지)"
    if send_telegram(token_tg, chat_id, _msg):
        state["interval_brief_ts"] = int(now_kst.timestamp())
        state["interval_brief_day"] = today
        state["interval_brief_sig"] = _sig


def send_morning_brief(now_kst, state, token_tg, chat_id, kis_key, kis_secret, kis_on):
    """08:40~08:55 장전 브리핑 1회 — 오늘 국면·현금비중·라인업 어제 마감 상태."""
    m = now_kst.hour * 60 + now_kst.minute
    if not ((8 * 60 + 40) <= m <= (8 * 60 + 55)):
        return
    today = now_kst.strftime("%Y%m%d")
    if state.get("brief_day") == today:
        return
    _ct = kis_token(kis_key, kis_secret) if (kis_key and kis_secret) else None
    sev, mtext, mdetail, _ = compute_macro(_ct, kis_key, kis_secret)
    cg = _cash_guide(sev)
    lines = [f"📅 오늘의 판 — {now_kst.strftime('%m/%d')}({_WKD_KO[now_kst.weekday()]}) 장전 브리핑",
             f"",
             f"① 국면: {mtext}",
             f"   {mdetail}",
             f"② 현금비중: {cg['level']} · {cg['ratio']} — {cg['msg']}"]
    _ovn = _overnight_nq_line(state, today)
    if _ovn:
        lines.append(_ovn)   # 국장 야간 마감(20:00)→아침(07:00) 나스닥선물 흐름
    _kn = state.get("kfut_night") or {}   # 간밤 코스피200 선물 야간 세션 마지막 등락(18:00~05:00)
    _yday = (now_kst - datetime.timedelta(days=1)).strftime("%Y%m%d")
    if _kn.get("chg") is not None and _kn.get("day") in (today, _yday):
        _ki = "🟢" if _kn["chg"] >= 0 else "🔴"
        lines.append(f"🇰🇷 간밤 코스피200 선물(야간): {_kn['chg']:+.2f}% {_ki}  ({_kn.get('hm','')} 기준)")
    if kis_on:
        tok = kis_token(kis_key, kis_secret)
        perf = _lineup_perf(tok, kis_key, kis_secret, load_lineup())
        if perf:
            lines.append("③ 오늘 감시 라인업 (개장 후 실시간 갱신):")
            for p in perf:
                if (p.get("turn_eok") or 0) == 0 and abs(p.get("chg") or 0) < 0.01:
                    lines.append(f"   · {p['name']} — ⏳ 개장 대기(09시 후 거래 시작)")   # 장전=거래 전이라 0
                else:
                    lines.append(f"   · {p['name']} {p['chg']:+.2f}% · 거래대금 {p['turn_eok']:,.0f}억")
    lines += ["", "🧭 초보 가이드: 09~10시 '시가저격/진입' 알림 뜨면 그때 움직여요.",
              "   신호 전엔 관망! 급등 추격 금지 · 진입하면 −3% 칼손절부터."]
    if send_telegram(token_tg, chat_id, "\n".join(lines)):
        state["brief_day"] = today


MARKET_REVIEW_FILE = os.path.join(BASE, "market_review.md")


def send_daily_review(now_kst, state, token_tg, chat_id, kis_key, kis_secret, kis_on, gemini_key=None):
    """15:35~15:50 마감 복기 리포트 1회 — 오늘 뜬 신호 총정리 + 라인업 성적 + 코칭.
    [V25.51 C] + 시장 복기 학습: 지수 궤적(오전강세→오후반전)·화제 테마·급등주로 'Gemini 왜 이렇게 움직였나' 분석·누적저장."""
    m = now_kst.hour * 60 + now_kst.minute
    if not ((15 * 60 + 35) <= m <= (15 * 60 + 50)):
        return
    today = now_kst.strftime("%Y%m%d")
    if state.get("review_day") == today:
        return
    j = state.get("journal") or {}
    _SEVN = {0: "🟢 양호", 1: "🟡 중립/경고", 2: "🔴 리스크오프"}
    lines = [f"📓 오늘의 복기 — {now_kst.strftime('%m/%d')}({_WKD_KO[now_kst.weekday()]}) 마감 리포트",
             f"",
             f"■ 매크로 국면: 최선 {_SEVN.get(j.get('sev_lo',1))} ~ 최악 {_SEVN.get(j.get('sev_hi',1))}",
             f"   마감: {j.get('macro_last','—')}"]
    _snp = j.get("snipers") or []; _ent = j.get("entries") or []
    _prc = j.get("precursors") or []; _ace = j.get("aces") or []
    lines.append(f"■ 오늘 뜬 신호:")
    lines.append(f"   🎯 시가저격: {', '.join(_snp) if _snp else '없음'}")
    lines.append(f"   🟢 진입: {', '.join(_ent) if _ent else '없음'}")
    lines.append(f"   🚀 전조: {', '.join(_prc) if _prc else '없음'}")
    lines.append(f"   🔄 수급전환: {', '.join(j.get('supply_turns') or []) if (j.get('supply_turns')) else '없음'}")
    lines.append(f"   🥇 A급: {', '.join(_ace) if _ace else '없음'}")
    if kis_on:
        tok = kis_token(kis_key, kis_secret)
        perf = _lineup_perf(tok, kis_key, kis_secret, load_lineup())
        if perf:
            _best = max(perf, key=lambda p: p["chg"]); _worst = min(perf, key=lambda p: p["chg"])
            lines.append(f"■ 라인업 성적: 최고 {_best['name']} {_best['chg']:+.2f}% / "
                         f"최저 {_worst['name']} {_worst['chg']:+.2f}%")
    # [V16.9 다이어트] 한 줄 결론 — "오늘 뭘 했어야 했나"를 국면·신호 기준으로 명확히.
    _sev_hi = j.get("sev_hi", 1)
    _real = bool(_snp or _ent or _ace)     # 실제 액션 가능 신호가 하나라도 떴나
    _outage = j.get("outage_at_hi", False)  # 오늘 최악 국면이 진짜 리스크오프가 아니라 데이터 장애였나
    if _sev_hi >= 2 and _outage and _real:
        # [V26.4] "데이터 outage"인데 신호는 정상 발송된 날 — 진짜 리스크오프처럼 "무포지션이 정답"이라
        # 단정하면 실제 라인업 성적(위에 표시됨)과 반대되는 코칭이 됨. 장애로 신규매수만 보수적으로
        # 막혔을 뿐 신호 자체는 살아있었다는 걸 구분해서 알려준다.
        _verdict = ("🟠 오늘 결론: 지표 조회 장애로 신규매수만 보수적으로 막힌 날 — 진짜 리스크오프는 "
                    "아니었을 수 있음. 위 라인업 성적으로 실제 결과 확인하고, 장애 아니었으면 어땠을지 복기하세요.")
    elif _sev_hi >= 2 and _outage:
        _verdict = "🟠 오늘 결론: 지표 조회 장애로 판단을 못 내린 날 — 무리한 진입은 피한 게 맞지만 진짜 리스크오프는 아니었을 수 있음."
    elif _sev_hi >= 2:
        _verdict = "🔴 오늘 결론: 리스크오프 — 무포지션이 정답. 매수(강) 신호 떠도 규제 우선(관망)."
    elif _real:
        _verdict = "🟢 오늘 결론: 진입 신호 있던 날 — 신호 종목만, 눌림 진입·−2% 손절 지켰으면 성공."
    else:
        _verdict = "🟡 오늘 결론: 뚜렷한 진입 신호 없던 날 — 안 산 게 정답. 감으로 산 게 있다면 반성."
    lines += ["", _verdict,
              "🧭 복기 체크(초보): ①신호 종목 실제로 올랐나? ②감으로 산 것 없나? ③손절 지켰나?",
              "   신호+원칙만 반복하면 실력 늡니다. 오늘도 수고했어요 👏"]
    # [V25.51 C] 시장 복기 학습 — 지수 궤적+화제테마+급등주 → Gemini '왜 이렇게 움직였나' 분석·누적 저장(market_review.md)
    if gemini_key and kis_on:
        try:
            _tk = kis_token(kis_key, kis_secret)
            _ks = _index_snapshot(_tk, kis_key, kis_secret, "0001")
            _kq = _index_snapshot(_tk, kis_key, kis_secret, "1001")
            _mv = _volume_rank(_tk, kis_key, kis_secret, top=30) or []
            _up = sorted([x for x in _mv if (x.get("chg") or 0) > 0], key=lambda x: x["chg"], reverse=True)[:6]
            _dn = sorted([x for x in _mv if (x.get("chg") or 0) < 0], key=lambda x: x["chg"])[:4]
            _arts = [a.split(" :: ")[0].split("] ")[-1] for a in
                     [f"[x] {it.get('title','')}" for it in _rss_news(30, 12)]][:40]
            _buzz2 = _topic_buzz(_arts)

            def _ixtxt(nm, s):
                if not s or s.get("chg") is None:
                    return f"{nm} —"
                _fd = ""
                if s.get("fade") is not None:
                    _fd = f"·고점대비 {s['fade']:+.1f}%({'오후반전' if s['fade'] <= -1 else '강세유지'})"
                return f"{nm} {s['chg']:+.2f}%{_fd}"
            _uptxt = ", ".join(f"{x['name']}+{x['chg']:.0f}%" for x in _up) or "—"
            _dntxt = ", ".join(f"{x['name']}{x['chg']:.0f}%" for x in _dn) or "—"
            _idxtxt = f"{_ixtxt('코스피', _ks)} / {_ixtxt('코스닥', _kq)}"
            _pr = ("오늘 한국증시 마감 복기. 아래 수치는 실제 확인된 사실이다: "
                   f"지수: {_idxtxt}. 화제 테마(반복언급): {_buzz2 or '—'}. "
                   f"급등: {_uptxt}. 급락: {_dntxt}. "
                   "→ ① 오늘 시장이 왜 이렇게 움직였나(특히 오전 강세→오후 반전이면 그 원인) — "
                   "단일 원인으로 단정하지 말고 '~가 기여했을 가능성' 같은 가능성 언어로 서술 "
                   "② 어떤 뉴스/이슈에 개미가 반응했나(출처 불명확하면 '추정' 명시) "
                   "③ 내일 참고할 교훈 1가지(가능하면 IF~THEN 행동 규칙 형태로). "
                   "각 1~2줄·간결·이모지. 근거 없으면 '불명'.")
            _wv = _gemini_generate(gemini_key, _pr)
            if _wv:
                lines.append(f"\n🧠 시장 복기(왜 이렇게 움직였나):\n{_wv.strip()}")
                try:
                    # [실사용 리뷰 반영] 파일 끝 append 대신 날짜순 재작성 — backfill/주간메타복기와
                    # 실행 순서가 섞여도 market_review.md는 항상 날짜 오름차순 유지.
                    _ds = now_kst.strftime("%Y-%m-%d")
                    _dstr = _ds + f"({_WKD_KO[now_kst.weekday()]})"
                    _body = (f"{_dstr}\n- 지수: {_idxtxt}\n- 화제: {_buzz2 or '—'}\n"
                             f"- 급등: {_uptxt}\n- 급락: {_dntxt}\n{_wv.strip()}")
                    _daily, _other = _mr_read_all()
                    _daily[_ds] = _body
                    if _mr_write_all(_daily, _other):
                        print("[복기] market_review.md 누적 저장(날짜순)")
                except OSError:
                    pass
        except Exception as _rve:
            print("시장복기 오류:", _rve)
    if send_telegram(token_tg, chat_id, "\n".join(lines)):
        state["review_day"] = today


_WEEKLY_META_TAG = "📊 주간 메타복기"


def _load_review_blocks(days_back=7):
    """market_review.md에서 최근 days_back일 이내 '## YYYY-MM-DD...' 일일 블록만 추출.
    직전 주간 메타복기 블록(_WEEKLY_META_TAG)은 재료로 재사용하지 않도록 제외."""
    import re as _re
    if not os.path.exists(MARKET_REVIEW_FILE):
        return []
    try:
        with open(MARKET_REVIEW_FILE, encoding="utf-8") as _f:
            _txt = _f.read()
    except OSError:
        return []
    _cutoff = (datetime.datetime.utcnow() + datetime.timedelta(hours=9)).date() - datetime.timedelta(days=days_back)
    _out = []
    for _blk in _txt.split("\n## "):
        _m = _re.match(r"(\d{4}-\d{2}-\d{2})", _blk.strip())
        if not _m or _WEEKLY_META_TAG in _blk[:40]:
            continue
        try:
            _bd = datetime.datetime.strptime(_m.group(1), "%Y-%m-%d").date()
        except ValueError:
            continue
        if _bd >= _cutoff:
            _out.append((_bd, _blk.strip()))
    _out.sort(key=lambda x: x[0])
    return _out


def weekly_signal_report(now_kst, state, token_tg, chat_id, kis_key, kis_secret, kis_on):
    """[V25.66] 사용자 요청("계속 지켜보기만 할거야? 한 달 데이터면 방향 잡았어야지") 반영 —
    신호별 누적 승률(_analyze_history)·청산타이밍(_analyze_exit_timing)을 매주 금요일 마감복기
    시점에 자동으로 텔레그램 발송. 예전엔 사용자가 tools_gui 버튼을 직접 눌러야만 봤는데,
    그러면 '보는 걸 잊어버리면 데이터가 쌓여도 아무도 안 보는' 상태가 됨 — 이제 자동으로 매주
    날아오니 승률 확인이 습관이 아니라 시스템의 일부가 됨. weekly_meta_review와 동일 주기."""
    if not kis_on:
        return
    m = now_kst.hour * 60 + now_kst.minute
    if not ((15 * 60 + 35) <= m <= (15 * 60 + 50)):
        return
    if now_kst.weekday() != 4:                        # 금요일만(주 1회)
        return
    _wk = now_kst.strftime("%G-W%V")
    if state.get("weekly_signal_report_week") == _wk:
        return
    state["weekly_signal_report_week"] = _wk          # 실패해도 이번 주는 1회만 시도(API 낭비 방지)
    try:
        _tok = kis_token(kis_key, kis_secret)
        send_telegram(token_tg, chat_id, "📊 [주간 자동] 이번 주 신호별 성적 확인 — 아래 두 리포트 참고")
        _analyze_history(_tok, kis_key, kis_secret, now_kst, token_tg, chat_id)
        _analyze_exit_timing(_tok, kis_key, kis_secret, now_kst, token_tg, chat_id)
        print("[주간신호리포트] 자동 발송 완료")
    except Exception as _wsre:
        print("주간신호리포트 오류:", _wsre)


def weekly_meta_review(now_kst, state, token_tg, chat_id, gemini_key, force=False):
    """[다음 작업 1호] 주1회(금요일 마감복기 시점) market_review.md 최근 누적분을 Gemini로 재분석해
    '최근 장세 패턴 요약'(메타 복기) 생성 — 반복 패턴·잘 먹힌 신호·다음주 포커스·규칙원장 반영 후보 제시."""
    if not force:
        m = now_kst.hour * 60 + now_kst.minute
        if not ((15 * 60 + 35) <= m <= (15 * 60 + 50)):
            return
        if now_kst.weekday() != 4:                        # 금요일(마지막 거래일 가정)만
            return
        _wk = now_kst.strftime("%G-W%V")
        if state.get("weekly_review_week") == _wk:
            return
    if not gemini_key:
        print("[주간메타복기] Gemini 키 없음 — 스킵"); return
    _blocks = _load_review_blocks(days_back=7)
    if len(_blocks) < 3:
        print(f"[주간메타복기] 누적 데이터 부족({len(_blocks)}일치, 최소 3일 필요) — 스킵")
        return
    _start, _end = _blocks[0][0], _blocks[-1][0]
    _body = "\n\n".join(b for _, b in _blocks)[:6000]     # 프롬프트 과다 방지
    _pr = (f"아래는 한국 증시 최근 {_start}~{_end} 일별 마감 복기 기록입니다. 이걸 종합해서 "
           "① 이번 주 반복된 시장 패턴·테마(있다면) ② 어떤 신호·조건이 실제로 잘 먹혔나(반복 검증된 것) "
           "③ 다음 주 참고할 포커스 1~2가지 ④ 규칙원장(rules_ledger) 반영을 검토할만한 신규 규칙 후보(없으면 '없음') "
           "각 항목 1~3줄·간결·이모지. 단일 사례로 일반화하지 말고(최소 2~3회 반복 확인된 것만 '패턴'), "
           "원인은 '~가 기여했을 가능성' 같은 가능성 언어로. 근거 부족하면 '불명' 명시.\n\n" + _body)
    _wv = _gemini_generate(gemini_key, _pr)
    if not _wv:
        print("[주간메타복기] Gemini 생성 실패 — 스킵"); return
    _hdr = f"{_WEEKLY_META_TAG} ({_start}~{_end}, {len(_blocks)}일치)"
    _msg = f"{_hdr}\n\n{_wv.strip()}"
    if send_telegram(token_tg, chat_id, _msg):
        # [피드백 반영] 예전엔 append만 해서, 같은 주(_start~_end)에 버튼을 여러 번 누르거나
        # 수동 테스트+자동실행이 겹치면 market_review.md에 똑같은 주간요약이 중복 저장됐음
        # (실사용에서 확인됨). 같은 날짜범위의 기존 블록을 지우고 교체 — 재실행해도 1개만 유지.
        # [실사용 리뷰 반영] 일별 블록과 같은 날짜순 재작성 방식(_mr_read_all/_mr_write_all)으로 통일 —
        # 주간메타복기는 '기타' 섹션(파일 하단)에 모여서 일별 원장과 뒤섞이지 않음.
        _new_block = f"{_hdr}\n{_wv.strip()}"
        _range_tag = f"({_start}~{_end}"
        try:
            _daily, _other = _mr_read_all()
            _other = [p for p in _other
                      if not (p.startswith(_WEEKLY_META_TAG) and _range_tag in p[:60])]
            _other.append(_new_block)
            if _mr_write_all(_daily, _other):
                print("[주간메타복기] market_review.md 누적 저장(중복 제거)")
        except OSError as _e:
            print("[주간메타복기] 저장 실패:", _e)
        state["weekly_review_week"] = now_kst.strftime("%G-W%V")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--interval", type=int, default=180, help="체크 주기(초), 기본 180=3분")
    ap.add_argument("--notify-worse", action="store_true", help="[구] 악화 알림 플래그(이제 기본 ON)")
    ap.add_argument("--no-worse", action="store_true", help="매크로 악화 알림 끄기(개선만)")
    ap.add_argument("--force-pick", action="store_true",
                    help="종가베팅 픽을 시간창 무시하고 지금 즉시 1회 발송 후 종료(수동 강제)")
    ap.add_argument("--test-news", action="store_true",
                    help="저녁 뉴스 시황 스캐너를 시간창 무시하고 지금 즉시 1회 실행 후 종료(키 테스트)")
    ap.add_argument("--report", action="store_true",
                    help="추천 종목 성적표(아침 당일단타/어제 저녁 종배·브리핑) 현재가 대조 후 텔레그램 발송·종료")
    ap.add_argument("--analyze", action="store_true",
                    help="과거 누적 신호 종합 분석 — 신호종류별 승률·평균수익(익일 종가 대비) 텔레그램·종료")
    ap.add_argument("--stock", nargs="?", const="__WATCH__", default=None,
                    help="특정종목 종합 해석(차트+수급+뉴스+타점). --stock 005930=그 종목 / --stock=my_watch 전체")
    ap.add_argument("--volatility", action="store_true",
                    help="주간 변동성 상위 스캐너(래리 윌리엄스式 물색) — 재료·선반영·눌림 태그 첨부 텔레그램·종료")
    ap.add_argument("--regime", action="store_true",
                    help="장세 판독기 — 최근 종배 익일 수익으로 종배 유효/저갭 장세 판정 텔레그램·종료")
    ap.add_argument("--range", dest="range_scan", action="store_true",
                    help="레인지(박스) 매매 강제 스캔 — 시간창 무시하고 박스 하단 반등 종목 텔레그램·종료")
    ap.add_argument("--holdings", action="store_true",
                    help="보유종목 현황·홀딩판정(my_holdings.json) 텔레그램·종료")
    ap.add_argument("--exit-analysis", dest="exit_analysis", action="store_true",
                    help="종배 청산 타이밍 분석 — 익일 시가청산 vs 종가청산, NXT거래/미거래 분리(쌓인 데이터)")
    ap.add_argument("--backfill-review", dest="backfill_review", type=int, metavar="N", nargs="?",
                    const=10, default=None,
                    help="과거 N거래일 시장 복기 미리학습(KIS 지수 실측+Gemini 웹검색 해석) → market_review.md 누적(기본 10)")
    ap.add_argument("--test-buyback", dest="test_buyback", action="store_true",
                    help="자사주 반전 신호 테스트 — 오늘 자기주식 공시 스캔·조건충족 여부 텔레그램·종료")
    ap.add_argument("--weekly-review", dest="weekly_review", action="store_true",
                    help="주간 메타복기 강제 실행 — market_review.md 최근 7일 재분석(패턴·먹힌신호·규칙후보) 텔레그램·종료")
    ap.add_argument("--youtube-digest", dest="youtube_digest", action="store_true",
                    help="[7.122] 한국경제TV 유튜브 정리본 — 시간창 무시하고 지금 즉시 최근 24시간 "
                         "하이라이트 영상 자막 요약 1회 발송 후 종료(GUI 버튼용)")
    args = ap.parse_args()
    token_tg = os.environ.get("TELEGRAM_BOT_TOKEN")
    chat_id = os.environ.get("TELEGRAM_CHAT_ID")
    if not token_tg or not chat_id:
        print("환경변수 TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID 설정 필요"); sys.exit(1)
    kis_key, kis_secret = read_kis_keys()
    kis_on = bool(kis_key and kis_secret)

    if args.test_buyback:                         # [V25.54] 자사주 반전 신호 테스트
        _bnow = datetime.datetime.utcnow() + datetime.timedelta(hours=9)
        test_buyback_scan(_bnow, token_tg, chat_id, read_dart_key(), kis_key, kis_secret)
        sys.exit(0)

    if args.weekly_review:                        # 주간 메타복기 강제 실행
        _gk = read_gemini_key()
        _wnow = datetime.datetime.utcnow() + datetime.timedelta(hours=9)
        _wst = load_state()
        weekly_meta_review(_wnow, _wst, token_tg, chat_id, _gk, force=True)
        # [피드백 반영] state를 저장 안 해서 "이번 주는 이미 만듦" 표시가 디스크에 안 남았고,
        # 버튼을 여러 번 누르면 market_review.md에 같은 주 요약이 계속 중복 저장됐음(실사용에서 확인됨).
        save_state(_wst)
        sys.exit(0)

    if args.youtube_digest:                       # [7.122] 한국경제TV 정리본 수동 실행(GUI 버튼)
        _ytk, _gk = read_youtube_key(), read_gemini_key()
        if not (_ytk and _gk):
            _missing = " · ".join(n for n, k in (("YouTube API 키", _ytk), ("Gemini API 키", _gk)) if not k)
            print(f"⚠️ {_missing} 없음 — 정리본 생성 불가"); sys.exit(1)
        _rows, _parts = _youtube_fetch_highlights(_ytk, hours=24, gemini_key=_gk)
        if _rows is None:
            print("⚠️ 채널 정보를 확인하지 못했습니다"); sys.exit(1)
        if not _rows:
            print("[유튜브정리] 최근 24시간 내 업로드된 영상이 없습니다"); sys.exit(0)
        if not _parts:
            print("[유튜브정리] 영상은 찾았지만 자막을 하나도 가져오지 못했습니다"); sys.exit(0)
        _summary = _gemini_generate(_gk, _youtube_digest_prompt(_parts, "조회 시점 기준"))
        if not _summary:
            print("⚠️ Gemini 요약 실패"); sys.exit(1)
        send_telegram(token_tg, chat_id,
                      f"{SIG_INFO}\n📺 [한국경제TV 정리본·수동 실행]\n"
                      f"최근 24시간 하이라이트 {len(_parts)}건 요약\n\n{_summary}")
        print(f"[유튜브정리] 발송 완료 — 하이라이트 {len(_parts)}건 요약")
        sys.exit(0)

    if args.backfill_review is not None:          # [V25.52] 과거 시장 복기 미리학습 → market_review.md
        _gk = read_gemini_key()
        if not _gk:
            print("⚠️ Gemini 키 없음 — 웹검색 복기 불가"); sys.exit(1)
        backfill_market_review(_gk, args.backfill_review, kis_key, kis_secret)
        sys.exit(0)

    if args.report:                               # [V23.3] 추천 성적표 수동 발송
        if not kis_on:
            print("⚠️ KIS 키 없음 — 성적표 현재가 대조 불가"); sys.exit(1)
        _rt = kis_token(kis_key, kis_secret)
        _rnow = datetime.datetime.utcnow() + datetime.timedelta(hours=9)
        _scorecard_report(_rt, kis_key, kis_secret, _rnow, token_tg, chat_id)
        sys.exit(0)

    if args.analyze:                              # [V24.2] 과거 누적 신호 종합 분석(신호종류별 승률)
        if not kis_on:
            print("⚠️ KIS 키 없음 — 신호 분석 일봉대조 불가"); sys.exit(1)
        _at = kis_token(kis_key, kis_secret)
        _anow = datetime.datetime.utcnow() + datetime.timedelta(hours=9)
        _analyze_history(_at, kis_key, kis_secret, _anow, token_tg, chat_id)
        # [GUI 정리] 종배 청산분석 버튼을 따로 안 두고 신호분석에 합침 — 버튼 한 번으로 둘 다 확인.
        _analyze_exit_timing(_at, kis_key, kis_secret, _anow, token_tg, chat_id)
        sys.exit(0)

    if args.exit_analysis:                        # [V25.18] 종배 청산 타이밍 분석(시가 vs 종가·NXT별)
        if not kis_on:
            print("⚠️ KIS 키 없음 — 청산분석 일봉대조 불가"); sys.exit(1)
        _et = kis_token(kis_key, kis_secret)
        _enow = datetime.datetime.utcnow() + datetime.timedelta(hours=9)
        _analyze_exit_timing(_et, kis_key, kis_secret, _enow, token_tg, chat_id)
        sys.exit(0)

    if args.stock is not None:                    # [V24.6] 특정종목 종합 해석
        if not kis_on:
            print("⚠️ KIS 키 없음 — 종목 해석 불가"); sys.exit(1)
        _st = kis_token(kis_key, kis_secret)
        _gk = read_gemini_key()
        if args.stock == "__WATCH__":             # 인자 없으면 my_watch 전체
            print(f"[진단] my_watch 경로: {MY_WATCH_FILE}")
            print(f"[진단] 파일 존재: {os.path.exists(MY_WATCH_FILE)}")
            try:
                with open(MY_WATCH_FILE, encoding="utf-8-sig") as _f:
                    _raw = json.load(_f)
                print(f"[진단] on={_raw.get('on')!r}, stocks={len(_raw.get('stocks') or [])}개")
            except Exception as _e:
                print(f"[진단] 읽기 실패: {type(_e).__name__}: {_e}")
            _targets = [(str(s.get("code", "")).zfill(6), s.get("name", "")) for s in _read_my_watch()]
            if not _targets:
                print("⚠️ my_watch.json 비어있음 — 위 진단 확인 / 종목코드 지정: --stock 005930"); sys.exit(1)
        else:
            _targets = [(str(args.stock).zfill(6), "")]
        for _cd, _nm in _targets:
            _rep = _deep_stock(_st, kis_key, kis_secret, _cd, _nm, _gk)
            send_telegram(token_tg, chat_id, f"{SIG_WATCH}\n{_rep}")
            print(f"[종목해석] {_nm or _cd} 발송")
        sys.exit(0)

    if args.volatility:                           # [V25.0] 주간 변동성 상위 스캐너
        if not kis_on:
            print("⚠️ KIS 키 없음 — 변동성 스캔 불가"); sys.exit(1)
        _st = kis_token(kis_key, kis_secret)
        print("[변동성] 주간 변동성 상위 스캔 중... (거래대금 상위 일봉 조회)")
        _rep = _volatility_scan(_st, kis_key, kis_secret, read_gemini_key())
        send_telegram(token_tg, chat_id, f"{SIG_WATCH}\n{_rep}")
        print("[변동성] 발송 완료")
        sys.exit(0)

    if args.range_scan:                           # [V25.29] 레인지(박스) 매매 강제 스캔
        if not kis_on:
            print("⚠️ KIS 키 없음 — 레인지 스캔 불가"); sys.exit(1)
        _st = kis_token(kis_key, kis_secret)
        _rnow = datetime.datetime.utcnow() + datetime.timedelta(hours=9)
        print("[레인지] 박스권 하단 반등 강제 스캔 중...")
        _cnt0 = len(load_state().get("range_sent", {}))
        _stt = load_state()
        check_range_trade(_st, kis_key, kis_secret, _rnow, _stt, token_tg, chat_id, sev=1, force=True)
        _found = len([k for k in _stt.get("range_sent", {}) if k != "_day"])
        if _found == 0:
            send_telegram(token_tg, chat_id, "📦 레인지 매매 — 조건 통과 종목 없음(횡보+하단반등+상단여력 3%↑ 통과 없음).")
        print(f"[레인지] 강제 스캔 완료 — {_found}종")
        sys.exit(0)

    if args.holdings:                             # [V25.21] 보유종목 현황·홀딩판정
        if not kis_on:
            print("⚠️ KIS 키 없음 — 보유 조회 불가"); sys.exit(1)
        _ht = kis_token(kis_key, kis_secret)
        _hnow = datetime.datetime.utcnow() + datetime.timedelta(hours=9)
        _holdings_report(_ht, kis_key, kis_secret, _hnow, token_tg, chat_id)
        sys.exit(0)

    if args.regime:                               # [V25.6] 장세 판독기
        if not kis_on:
            print("⚠️ KIS 키 없음 — 장세 판독 불가"); sys.exit(1)
        _st = kis_token(kis_key, kis_secret)
        _rg = _regime_detect(_st, kis_key, kis_secret, datetime.datetime.utcnow() + datetime.timedelta(hours=9))
        send_telegram(token_tg, chat_id, f"{SIG_WATCH}\n🧭 장세 판독\n{_rg['text']}\n"
                      + ("→ 종배 임계 상향(강한 픽만)·대형주 눌림 위주 권장" if _rg['state'] == 'lowgap'
                         else "→ 종배 정상 운용" if _rg['state'] == 'gap' else "→ 선별 운용"))
        print(f"[장세판독] {_rg['state']} · {_rg['text']}")
        sys.exit(0)

    if args.test_news:                            # [V21.4] 저녁 뉴스 강제 테스트 — 시간창·당일락 무시
        _nid, _nsec = read_naver_keys()
        _gk = read_gemini_key()
        print(f"[테스트] 저녁뉴스 — 네이버 {'OK' if (_nid and _nsec) else '키없음(RSS폴백)'} · "
              f"Gemini {'OK' if _gk else '키없음(헤드라인만)'}")
        _st = load_state(); _st.pop("evening_news_day", None)
        _now = datetime.datetime.utcnow() + datetime.timedelta(hours=9)
        _now = _now.replace(hour=18, minute=0)    # 저녁 창(17~22) 안으로 강제
        check_evening_news(_now, _st, token_tg, chat_id, _nid, _nsec, _gk, kis_key, kis_secret)
        save_state(_st)
        sys.exit(0)

    if args.force_pick:                           # [V20.0] 수동 강제 — 시간창·당일락 무시하고 즉시 종배픽
        if not kis_on:
            print("⚠️ KIS 키 없음 — 종배픽 강제 실행 불가"); sys.exit(1)
        _now = datetime.datetime.utcnow() + datetime.timedelta(hours=9)   # 실제 현재시각 사용
        _m = _now.hour * 60 + _now.minute
        # NXT 야간창(18:00~19:50)이면 실제 시각 그대로 → NX 실시간가 판정. 그 외엔 종가 기준(15:15로 표기).
        _nxt_now = (18 * 60) <= _m <= (19 * 60 + 50)
        if not _nxt_now:
            _now = _now.replace(hour=15, minute=15)   # 정규장 종가 기준 판정
        st = load_state()
        st.pop("dolpanty_pick_day", None)         # 당일락 해제(강제 재발송)
        st.pop("nxt_prem_pick_day", None)         # [V26.8] 대체종배도 같이 강제 재발송(당일락 해제)
        _tok = kis_token(kis_key, kis_secret)
        _sev, _, _, _dstate_fp = compute_macro(_tok, kis_key, kis_secret)
        _gk_fp = read_gemini_key()                # AI 뉴스판정용
        print(f"[강제] 종배픽 실행 — sev={_sev}({_dstate_fp}) · {_now.strftime('%H:%M')} 기준"
              + (" · NXT 실시간가" if _nxt_now else " · 종가"))
        check_dolpanty_pick(_tok, kis_key, kis_secret, _now, st, token_tg, chat_id, _sev, force=True,
                            gemini_key=_gk_fp, data_state=_dstate_fp)
        print("[강제] 대체종배 실행 — NXT거래량/정규장거래량 비율 기준")
        check_nxt_premium_pick(_tok, kis_key, kis_secret, _now, st, token_tg, chat_id, _sev, force=True,
                               gemini_key=_gk_fp)
        print("[강제] 수급상위 실행 — 거래대금 상위 종목 외국인/기관 순매수 랭킹")
        check_investor_flow_rank(_tok, kis_key, kis_secret, _now, st, force=True)
        save_state(st)
        sys.exit(0)
    if not kis_on:
        if not os.path.exists(SECRETS_FILE):
            print(f"⚠️ secrets.toml 없음: {SECRETS_FILE}")
        else:
            print(f"⚠️ secrets.toml 있으나 KIS 키(KIS_APP_KEY/KIS_APP_SECRET 등) 못 찾음")
    dart_key = read_dart_key()                    # [V18.4] DART 공시 감시 키(없으면 자동 OFF)
    naver_id, naver_secret = read_naver_keys()    # [V21.4] 네이버 뉴스 검색(없으면 저녁 뉴스 OFF)
    gemini_key = read_gemini_key()                # [V21.4] Gemini 판정(없으면 헤드라인만)
    youtube_key = read_youtube_key()              # [7.120] 한국경제TV 유튜브 정리본(없으면 자동 OFF)
    print(f"📡 감시 시작 — {args.interval}초 · 매크로 ON · 수급 {'ON' if kis_on else 'OFF'} · "
          f"DART공시 {'ON' if dart_key else 'OFF(키없음)'} · "
          f"저녁뉴스 {'ON' if (naver_id and naver_secret) else 'OFF(네이버키없음)'}"
          f"{'·AI' if gemini_key else '·헤드라인만'} · "
          f"유튜브정리본 {'ON' if (youtube_key and gemini_key) else 'OFF(키없음)'}")
    # [V26.2] 감시 중복 실행 방지 — 사용자 제보("메시지가 두 번씩 온다") 반영. GUI에서 이미 켜진 걸
    # 모르고 또 켜거나, 콘솔 직접 실행 + GUI 둘 다 켜진 경우를 차단(같은 알림을 두 프로세스가 각자 보냄).
    if not _acquire_watch_lock():
        _dup_msg = (f"⚠️ 감시 중복 실행 감지 — 이미 다른 감시 프로세스가 켜져 있어 이번 실행은 시작하지 않습니다.\n"
                    f"실제로는 하나도 안 켜져 있는데 계속 이 메시지가 뜨면 {os.path.basename(LOCK_FILE)} 파일을 지우고 다시 시작하세요.")
        print(_dup_msg)
        send_telegram(token_tg, chat_id, _dup_msg)
        sys.exit(1)
    atexit.register(_release_watch_lock)

    send_telegram(token_tg, chat_id,
                  f"📡 감시 시작 — 국면 개선·전조·A급 알림 대기중\n수급 감시 {'ON' if kis_on else 'OFF(KIS키 없음)'}")

    while True:
        _touch_watch_lock()
        st = load_state()
        try:
            now = datetime.datetime.utcnow() + datetime.timedelta(hours=9)
            stamp = now.strftime("%m/%d %H:%M")
            journal_reset_if_needed(st, now.strftime("%Y%m%d"))   # 날짜 바뀌면 일지 초기화

            # [V15.8] 주말(토/일) 국장·NXT·미선물 휴장 — 알림 전면 스킵(스팸 방지). 월0~금4, 토5·일6.
            if now.weekday() >= 5:
                print(f"[{stamp}] 주말 휴장 — 알림 대기")
                time.sleep(max(60, args.interval))
                continue

            # [V25.1] 공휴일 감지 — 평일 장중(09:10~15:20)인데 KIS 거래대금 랭킹이 0건이면 휴장 추정.
            #   하드코딩 공휴일 리스트(매년 갱신·오류 위험) 대신 실데이터 자기교정. 정규장 신호만 스킵
            #   (저녁 브리핑·야간 미장은 그대로 — 다음 거래일 대비). 일시적 조회 실패면 다음 사이클 자동 복구.
            _mm0 = now.hour * 60 + now.minute
            if kis_on and (9 * 60 + 10) <= _mm0 <= (15 * 60 + 20):
                try:
                    _htok = kis_token(kis_key, kis_secret)
                    if _htok and len(_volume_rank(_htok, kis_key, kis_secret, top=5)) == 0:
                        print(f"[{stamp}] 휴장 추정(거래대금 랭킹 0건) — 정규장 신호 스킵")
                        time.sleep(max(60, args.interval))
                        continue
                except Exception as _hce:
                    print(f"[{stamp}] 휴장 감지 조회 오류(무시): {_hce}")

            # 1) 매크로 (코스피는 KIS 지수 우선 — yfinance 지연 버그 회피)
            _ct = kis_token(kis_key, kis_secret) if (kis_key and kis_secret) else None
            sev, mtext, mdetail, _dstate = compute_macro(_ct, kis_key, kis_secret)
            prev_sev = st.get("sev")
            # [V25.1] 부분 outage(지표 일부 None)면 sev가 튈 수 있어 → 직전 sev 유지·알림 억제.
            #   (예: WTI만 None → riskoff 풀려 가짜 '개선' 알림.) full outage("outage")는 sev=2 유지(방어).
            if _dstate == "partial":
                if prev_sev is not None:
                    print(f"[{stamp}] ⚠️ 지표 일부 조회 실패 — sev 판정 보류(직전 {prev_sev} 유지)")
                    sev = prev_sev
                elif sev < 1:                          # [V25.10] 콜드스타트+부분결측이면 초록(진입허용) 금지(보수)
                    print(f"[{stamp}] ⚠️ 첫 사이클 지표 일부 결측 — 보수적으로 sev {sev}→1")
                    sev = 1
            # [스팸 차단] 매크로 알림은 (a)장 관련 시간(08:00~20:00)에만 (b)60분 쿨다운.
            #   나스닥선물이 차단기준(-0.2%) 근처서 출렁이면 sev가 🔴↔🟡 오락가락 → 야간 알림 폭주 방지.
            _mm = now.hour * 60 + now.minute
            _in_hours = (8 * 60) <= _mm <= (20 * 60)
            _last_ts = st.get("macro_alert_ts", 0)
            _cooldown_ok = (int(now.timestamp()) - int(_last_ts)) >= 3600   # 60분
            # 개선·악화 모두 알림(악화 기본 ON — 리스크 경보). --no-worse면 개선만.
            _worse_on = not args.no_worse
            if prev_sev is not None and sev != prev_sev and _in_hours and _cooldown_ok:
                if sev < prev_sev or _worse_on:
                    icon = "📈 매크로 개선!" if sev < prev_sev else "📉 매크로 악화 — 리스크↑"
                    _mbadge = SIG_WATCH if sev < prev_sev else SIG_CAUTION
                    # [V21.0] 리스크오프로 '전환'되면 보유 종목 손절라인 점검 경고 추가(오늘 -3% 크래시 교훈)
                    _hold = ("\n🚨 보유 종목 점검 — 리스크오프 전환! 손절 라인(−2%) 확인·비주도주 우선 정리 검토"
                             if sev >= 2 and prev_sev < 2 else "")
                    if send_telegram(token_tg, chat_id, f"{_mbadge}\n{icon}\n{mtext}\n{mdetail}{_hold}\n{stamp} KST"):
                        st["macro_alert_ts"] = int(now.timestamp())
            st["sev"] = sev
            # 🌙 나스닥100 선물 야간 변동 추적(20:00 기준 → 07:00 아침) — 브리핑에서 송출
            try:
                track_overnight_futures(now, st)
            except Exception as _one:
                print("야간선물 추적 오류:", _one)
            # 나스닥선물 0선 돌파 알림(음↔양) — 방향별 120분 쿨다운(주간 08:00~20:00)
            try:
                check_nq_cross(now, st, token_tg, chat_id)
            except Exception as _nqe:
                print("나스닥 크로스 오류:", _nqe)
            # [V14.5] 나스닥선물 저점 대비 반등(음수권 반등) — 반도체 대장주 매수타이밍
            try:
                check_nq_rebound(now, st, token_tg, chat_id)
            except Exception as _nqre:
                print("나스닥 반등 오류:", _nqre)
            # [V14.6] 지수(코스피/코스닥) 오후 저점 대비 반등 — 종가베팅 타이밍
            try:
                check_index_rebound(now, st, token_tg, chat_id)
            except Exception as _ixre:
                print("지수 반등 오류:", _ixre)
            # 🌙 야간 미장 흐름 알림(20:00~08:00) — SOX ±2% 강/약 이벤트(방향별 120분 쿨다운)
            try:
                check_us_overnight(now, st, token_tg, chat_id)
            except Exception as _uoe:
                print("야간 미장 알림 오류:", _uoe)
            # 🚨 [V25.5] 아침 비상 점검(08:00~08:15) — 밤사이 미국 급락 시 보유 점검 넛지
            try:
                check_morning_riskoff(now, st, token_tg, chat_id)
            except Exception as _mre:
                print("아침 비상 점검 오류:", _mre)
            # 🌅 [V25.59] 아침 라인업 최종점검(07:00~08:35, 장전브리핑 이전) — 저녁엔 미국장 열리기 전
            # 데이터였으니, 실제 마감 실측+간밤뉴스로 오늘 라인업을 한 번 더 검증해 최종 확정
            try:
                check_morning_lineup_finalize(now, st, token_tg, chat_id, gemini_key, kis_key, kis_secret)
            except Exception as _mlfe:
                print("아침 라인업 최종화 오류:", _mlfe)
            # 📺 [7.120] 한국경제TV 유튜브 정리본(07:00~08:35 아침·17:00~22:00 저녁, 각 창 당일 1회)
            try:
                check_youtube_digest(now, st, token_tg, chat_id, youtube_key, gemini_key)
            except Exception as _yte:
                print("유튜브 정리본 오류:", _yte)
            # 📢 [V18.4] DART 실시간 공시 감시(07:00~17:00) — 호재 공시를 우리 엔진으로 교차검증해 진입후보 선정
            try:
                check_dart_disclosures(now, st, token_tg, chat_id, dart_key, kis_key, kis_secret, sev)
            except Exception as _dqe:
                print("DART 공시 감시 오류:", _dqe)
            # 📰 [7.116] 실시간 재료 뉴스 속보 감시(07:00~20:00, 매 틱) — 사용자 요청("공시만으론
            # 부족하다, 네이버 뉴스를 실시간으로 확인해달라") 반영. DART(공시)와 겹치지 않는
            # 순수 뉴스발 재료를 커버.
            try:
                check_breaking_news(now, st, token_tg, chat_id)
            except Exception as _bne:
                print("속보감시 오류:", _bne)
            # 📊 [7.142] 코스피200 정기변경 공식발표 감지(5월/11월 + 6월/12월 상순) — 사용자가
            # 전달한 갭상승 역분석 리포트의 Gemini 제안 반영(사용자 승인 "응, 만들어줘").
            try:
                check_kospi200_rebalance_watch(now, st, token_tg, chat_id)
            except Exception as _kre:
                print("코스피200정기변경감시 오류:", _kre)
            # 🤖 [7.143] 텔레그램에서 "/보유종목" 등 명령어로 GUI 버튼 원격 실행 — 사용자 요청
            # ("이 버튼을 텔레그램에서도 눌러서 할 수 있나?"), 두 채팅방 모두 허용으로 확정.
            try:
                check_telegram_commands(token_tg, chat_id, st)
            except Exception as _tce:
                print("텔레그램명령 감시 오류:", _tce)
            # 🌙 [V21.4] 저녁 뉴스 시황 스캐너(17:00~22:00, 당일 1회) — 내일 주목 테마·대장주 브리핑
            try:
                check_evening_news(now, st, token_tg, chat_id, naver_id, naver_secret, gemini_key,
                                   kis_key, kis_secret)
            except Exception as _ene:
                print("저녁 뉴스 스캐너 오류:", _ene)
            print(f"[{stamp}] 매크로 sev={sev} {mtext}")
            for _dl in mdetail.split("\n"):           # 미국/한국 그룹을 들여쓰기해 한눈에 구분
                print(f"           {_dl}")

            # [1단계] 웹 속보판용 스냅샷 — 매크로는 항상, 수급/A급은 KIS ON일 때 채운다.
            snap = {
                "updated": stamp,
                "updated_ts": int(now.timestamp()),
                "kis_on": kis_on,
                "macro": {"sev": sev, "text": mtext, "detail": mdetail},
                "cash_guide": _cash_guide(sev),       # 현금비중·대응 권장(sev 기반)
                "indicators": compute_indicators(),   # 환율·VIX·지수 세부
                "supply": None,
                "precursor": None,                    # 전조 시그널(자금 이동)
                "ace": [],
                "top_pick": None,                     # 원톱 픽(수급 최상위 종목)
                "pick_mode": _pick_mode(now),         # 시간대: 만쥬(오전)/돌팬티(오후)/참고
                "snipers": [],                        # 09:10 시가저격 돌파 종목
                "entries": [],                        # 진입 3-조건 충족 종목(상시)
                "supply_turns": [],                   # 수급 전환(음→양) 종목(텔레그램 격발분)
                "supply_watch": [],                   # 라인업 수급 추세(관측용): pos/up/down
                "lineup": [],                         # 오늘의 감시 라인업(대시보드 동기화)
                "turnaround": [],                     # 14:30 V자 턴어라운드 정렬 종목
                "bar15": [],                          # 15분봉 강한 양봉 확정 종목(김팀장式)
                "market_supply": None,                # 시장 전체(코스피) 기관·외인 순매수
                "sector_leaders": [],                 # 2-Tier 6대 섹터 대장주 수급 관측
                "kospi_fut": None,                    # 코스피200 선물 실측(주간/야간 세션·KIS)
                "nxt_after": [],                      # 넥장(넥스트레이드 야간 16~20시) 급등 타점
                "nxt_premium_pick": [],                # 대체종배(NXT거래량/정규장 당일거래량 비율 압도 종목)
                "etf_overlap": None,                   # [사용자 요청] 상위 ETF 구성종목 겹침 분석(코스피/코스닥)
            }
            # 시장 전체(코스피) 기관·외인 전환 알림 — 네이버 소스(KIS 무관, 정규장만)
            try:
                snap["market_supply"] = check_market_supply_turn(now, st, token_tg, chat_id, sev)
            except Exception as _mse:
                print("시장수급 체크 오류:", _mse)
            # 시장 전체 양전 여부(외인+기관 합 ≥ 0) → 2-Tier 대장주 정렬 판정에 사용
            _mkt = snap.get("market_supply") or {}
            _mkt_pos = ((_mkt.get("org_eok", 0) + _mkt.get("frn_eok", 0)) >= 0) if _mkt else False

            # 2)/3) 수급 전조·A급 (KIS 있을 때 + 매크로가 리스크오프 아닐 때만 유의미)
            if kis_on:
                tok = kis_token(kis_key, kis_secret)
                if tok:
                    # 🇰🇷 코스피200 선물 실측(주간/야간) — KIS 국내선물옵션. 세션 태그 붙여 스냅샷/지표에 반영.
                    try:
                        _kf = kospi200_futures(tok, kis_key, kis_secret)
                        _sess = _kospi_fut_session(now)
                        if _kf and _sess != "휴장":
                            snap["kospi_fut"] = {"chg": _kf["chg"], "px": _kf["px"], "session": _sess}
                            _kt = "up" if _kf["chg"] > 0 else "down" if _kf["chg"] < 0 else "flat"
                            snap["indicators"].append(
                                {"label": f"코스피200선물({_sess})", "value": f"{_kf['chg']:+.2f}",
                                 "unit": "%", "tone": _kt})
                            # 야간 세션 마지막 등락을 저장 → 장전 브리핑에서 '간밤 코스피선물' 표기
                            if _sess == "야간":
                                st["kfut_night"] = {"chg": _kf["chg"], "day": now.strftime("%Y%m%d"),
                                                    "hm": now.strftime("%H:%M")}
                    except Exception as _kfe:
                        print("코스피선물 체크 오류:", _kfe)
                    secs = sector_moneyflow(tok, kis_key, kis_secret)
                    rows = sorted(secs.items(), key=lambda kv: kv[1]["net"], reverse=True)
                    inflow = rows[0] if rows else None
                    outflow = rows[-1] if rows else None
                    # [V13.8] 장중 판정 — KIS 추정 순매수는 정규장(09:00~15:30)만 실시간.
                    #   장외(새벽 등)엔 전일 마감값이 얼어붙어 재전송되므로: 텔레그램은 장중에만, 라벨로 기준 명시.
                    _pm = now.hour * 60 + now.minute
                    _mkt_hours = (9 * 60) <= _pm <= (15 * 60 + 30)
                    _basis = "장중 실시간" if _mkt_hours else "전일 마감 기준"
                    # 전조 시그널
                    if (inflow and outflow and inflow[0] != outflow[0]
                            and inflow[1]["net"] > 0 and outflow[1]["net"] < 0 and sev != 2):
                        snap["precursor"] = {"from": outflow[0], "to": inflow[0],
                                             "inflow_eok": round(inflow[1]["net"] / 1e8, 1),
                                             "basis": _basis, "live": _mkt_hours}
                        # [V16.3] 도배 차단 — '섹터별' 60분 쿨다운(바이오↔방산 번갈아 떠도 각각 1회/시간).
                        #   기존 단일 tour_key는 유입처가 매분 flip-flop하면 매번 재발송되던 버그.
                        _today3 = now.strftime("%Y%m%d")
                        key = inflow[0]
                        _tour = st.get("tour_sent") or {}
                        if _tour.get("_day") != _today3:
                            _tour = {"_day": _today3}
                        # [V25.30] 섹터별 60분 → '같은 유입섹터 하루 1회'(매시간 반복 스팸 해결)
                        if _mkt_hours and not _tour.get(key):
                            send_telegram(token_tg, chat_id,
                                          f"{SIG_BUY}\n🚀 전조 시그널!\n자금 {outflow[0]} 이탈 → {inflow[0]} 유입\n"
                                          f"유입 {inflow[1]['net']/1e8:,.0f}억 · {stamp} KST\n폭등 前 선취 후보 — 대시보드 확인")
                            _tour[key] = int(now.timestamp())
                        st["tour_sent"] = _tour
                    # [V13.9] A급 — 연기금 파일 있으면 (유입 종목 ∩ 연기금), 없으면 '순매수 500억↑' 실용 대체.
                    #   pension_track_log.json 미존재 시 A급이 영구 0이던 구조적 결함 해소.
                    pens = pension_codes()
                    _ace_reason = "자금유입 × 연기금 겹침" if pens else "자금유입 상위 · 순매수 500억↑(대금 폭발)"
                    ace_now = []
                    for sname, info in secs.items():
                        if info["net"] <= 0:
                            continue
                        for s in info["stocks"]:
                            if not (s["amt"] and s["amt"] > 0):
                                continue
                            _is_ace = (s["code"] in pens) if pens else (s["amt"] >= ACE_AMT_MIN)
                            if _is_ace:
                                ace_now.append((s["code"], s["name"], sname, s["amt"]))
                    # [V16.3] A급 종목별 '당일 1회' 발송 — 순간 리스트 이탈→재진입 시 재발송되던 버그 수정.
                    #   기존 prev_ace(직전 스냅) 방식은 종목이 잠깐 빠지면 '신규'로 오인 → 재알림. 당일 sent set으로 고정.
                    _today3 = now.strftime("%Y%m%d")
                    _ace_sent = st.get("ace_sent") or {}
                    if _ace_sent.get("_day") != _today3:
                        _ace_sent = {"_day": _today3}
                    new_ace = [a for a in ace_now if a[0] not in _ace_sent]
                    if new_ace and sev != 2 and _mkt_hours:
                        lines = "\n".join(f"• {n} ({sn}) +{amt/1e8:,.0f}억" for _c, n, sn, amt in new_ace)
                        send_telegram(token_tg, chat_id,
                                      f"{SIG_BUY_STRONG}\n🥇 A급 종목 신규 포착!\n{lines}\n{stamp} KST\n({_ace_reason})")
                        for _c, _n2, _sn, _amt in new_ace:
                            _ace_sent[_c] = True
                    if _mkt_hours:
                        st["ace_sent"] = _ace_sent
                        st["ace"] = [a[0] for a in ace_now]     # 스냅샷용 현재 A급 목록
                    print(f"           수급: 유입 {inflow[0] if inflow else '-'} / 이탈 {outflow[0] if outflow else '-'} · A급 {len(ace_now)}")

                    # 스냅샷 수급/A급 채우기 (억원 단위)
                    snap["supply"] = {
                        "ranking": [{"sector": s, "net_eok": round(info["net"] / 1e8, 1)}
                                    for s, info in rows],
                        "inflow": ({"sector": inflow[0], "net_eok": round(inflow[1]["net"] / 1e8, 1)}
                                   if inflow else None),
                        "outflow": ({"sector": outflow[0], "net_eok": round(outflow[1]["net"] / 1e8, 1)}
                                    if outflow else None),
                    }
                    snap["ace"] = [{"code": _c, "name": n, "sector": sn, "amt_eok": round(amt / 1e8, 1)}
                                   for _c, n, sn, amt in ace_now]

                    # 원톱 픽 — 유입 섹터 종목 중 순매수 금액 최대(단 하나). 리스크오프면 표시 안 함.
                    _cands = []
                    for _sn, _info in secs.items():
                        if _info["net"] <= 0:
                            continue
                        for _s in _info["stocks"]:
                            if _s["amt"] and _s["amt"] > 0:
                                _cands.append((_s["amt"], _s["name"], _s["code"], _sn))
                    if _cands and sev != 2:
                        _cands.sort(reverse=True)
                        _amt, _nm, _cd, _sc = _cands[0]
                        snap["top_pick"] = {"name": _nm, "code": _cd, "sector": _sc,
                                            "amt_eok": round(_amt / 1e8, 1),
                                            "pension": _cd in pens}

                    # [완전 자동] auto 모드면 매일 1회(장중) 자금유입 상위 6종을 라인업으로 자동 편입
                    _today_str = now.strftime("%Y%m%d")
                    if watchlist_is_auto() and st.get("auto_day") != _today_str and (9 * 60) <= (now.hour * 60 + now.minute) <= (15 * 60):
                        _auto = auto_lineup_from_secs(secs, 6)
                        if len(_auto) >= 3 and save_auto_lineup(_auto):
                            st["auto_day"] = _today_str
                            print(f"           🔄 라인업 자동 편입: {', '.join(n for _c, n in _auto)}")
                            send_telegram(token_tg, chat_id,
                                          "🔄 오늘의 감시 라인업 자동 편입\n"
                                          + " · ".join(f"{n}" for _c, n in _auto)
                                          + f"\n(자금유입 상위 {len(_auto)}종 · {now.strftime('%m/%d %H:%M')} KST)")
                    # 라인업 핫리로드(manju_watchlist.json) — 파일만 고치면 재시작 없이 반영
                    _lineup = load_lineup()
                    snap["lineup"] = [[c, n] for c, n in _lineup]   # 대시보드 동기화용(GitHub 스냅샷에 실림)
                    # [V21.3] 장전 예열 스캔(08:00~08:55) — NXT 프리마켓/예상체결가로 09시 갭 미리 포착
                    try:
                        check_premarket(tok, kis_key, kis_secret, now, st, token_tg, chat_id, _lineup, sev)
                    except Exception as _pme:
                        print("장전 예열 오류:", _pme)
                    # [V25.36] 시가배팅(강의 4강) — 09:00~09:10 장초반 갭·재료·시초수급 단기 공략
                    try:
                        check_opening_bet(tok, kis_key, kis_secret, now, st, token_tg, chat_id, sev)
                    except Exception as _obe2:
                        print("시가배팅 오류:", _obe2)
                    # 09:10 시가저격 — 라인업 거래대금 임계 돌파 시 종목별 1회 텔레그램
                    try:
                        snap["snipers"] = check_snipers(tok, kis_key, kis_secret, now, st,
                                                        token_tg, chat_id, _lineup, sev)
                    except Exception as _se:
                        print("시가저격 체크 오류:", _se)
                    # 진입 3-조건 상시 알림 — 제로아워(09~10) 거래대금+수급 모두(+) 충족 시 텔레그램
                    try:
                        snap["entries"] = check_entries(tok, kis_key, kis_secret, now, st,
                                                        token_tg, chat_id, _lineup, sev)
                    except Exception as _ee:
                        print("진입 체크 오류:", _ee)
                    # [V18.7] 조기 포착·급증진입 — 대시보드 없이 거래대금 랭킹 상시 스캔(초입 신호)
                    try:
                        check_early_catch(tok, kis_key, kis_secret, now, st, token_tg, chat_id, sev)
                    except Exception as _ece:
                        print("조기 포착 오류:", _ece)
                    # [V25.37] 돌파매매(강의 5강) — 시장전역 전고점·라운드피겨·신고가 돌파(거래량2배+프로그램)
                    try:
                        check_breakout(tok, kis_key, kis_secret, now, st, token_tg, chat_id, sev)
                    except Exception as _bke:
                        print("돌파매매 오류:", _bke)
                    # [V25.40] 짝꿍·상따 관찰용(강의 7·8강) — 실시간 상한가/VI 못봐 관찰 경보만(매수신호 아님)
                    try:
                        check_limitup_follow(tok, kis_key, kis_secret, now, st, token_tg, chat_id, sev)
                    except Exception as _lue:
                        print("상따관찰 오류:", _lue)
                    try:
                        check_pair_trade(tok, kis_key, kis_secret, now, st, token_tg, chat_id, sev)
                    except Exception as _pte:
                        print("짝꿍관찰 오류:", _pte)
                    # [V22.7] 거래량 급증 서치(마감권) — 오늘 거래량>5일평균 2배 + 거래대금 상위 종목 알림
                    try:
                        check_vol_surge(tok, kis_key, kis_secret, now, st, token_tg, chat_id, sev)
                    except Exception as _vse:
                        print("거래량 급증 오류:", _vse)
                    # [V26.21] 진단 — KRX 애프터마켓(16~20시) 개장 이후 "KRX 당일 누적거래량"이
                    # 저녁에도 계속 늘어나는지 확인용 스냅샷(15:31~15:40, 텔레그램 미발송)
                    try:
                        check_krx_vol_snapshot(tok, kis_key, kis_secret, now, st)
                    except Exception as _kvse:
                        print("KRX거래량 스냅샷 오류:", _kvse)
                    # [7.140] 사용자 요청 — "전일 동시각 대비 거래량 비율"을 대시보드에서 보고
                    # 싶다는 요청 대응. 정규장 동안 5분 간격으로 감시 종목 누적거래량 기록(함수
                    # 내부에서 윈도·버킷 중복을 직접 체크하므로 매 사이클 호출해도 안전).
                    try:
                        check_intraday_vol_snapshot(tok, kis_key, kis_secret, now, st, _lineup)
                    except Exception as _ivse:
                        print("동시각 거래량 스냅샷 오류:", _ivse)
                    # [V23.8] 내 관심종목 타점 검색기 — my_watch.json 종목 실시간 감시
                    try:
                        check_my_watch(tok, kis_key, kis_secret, now, st, token_tg, chat_id)
                    except Exception as _mwe:
                        print("내관심타점 오류:", _mwe)
                    # [V25.7] 눌림 타점 스캐너(시장 전역) — 저갭 장세 주력 무기(정배열 지지선 눌림)
                    try:
                        check_pullback_scan(tok, kis_key, kis_secret, now, st, token_tg, chat_id, sev)
                    except Exception as _pbe:
                        print("눌림타점 스캐너 오류:", _pbe)
                    # [V25.64] A급 눌림 매매(사용자 요청·퍼플렉시티 상담 반영) — 당일 지지존+5분봉 재돌파
                    try:
                        check_a_grade_pullback(tok, kis_key, kis_secret, now, st, token_tg, chat_id, sev)
                    except Exception as _agpe:
                        print("A급눌림 오류:", _agpe)
                    # [V25.32] 과매도 낙주 반등 — 지수 급락일 전용(대형주 낙폭과대+수급유입+반등)
                    try:
                        check_oversold_bounce(tok, kis_key, kis_secret, now, st, token_tg, chat_id, sev)
                    except Exception as _obe:
                        print("과매도 낙주 오류:", _obe)
                    # [V25.33] 재료주 일시 투매 반등 — 당일청산(강한 재료주 급등 후 눌림 되돌림)
                    try:
                        check_material_washout(tok, kis_key, kis_secret, now, st, token_tg, chat_id, sev)
                    except Exception as _mwe2:
                        print("재료투매반등 오류:", _mwe2)
                    # [V25.56] RSI·CMF·MACD 3중 확인 반등 검색기(사용자 요청 — 순차 확인형)
                    try:
                        check_rsi_cmf_macd_recovery(tok, kis_key, kis_secret, now, st, token_tg, chat_id, sev)
                    except Exception as _rcme:
                        print("RSI·CMF·MACD검색 오류:", _rcme)
                    # [V26.27] 윌리엄스%R 바닥 반전 검색기(사용자 요청 — 키움 윌리엄스%R 단독 신호가
                    # 너무 잦아서, 저점권+반전캔들+거래량까지 다 맞을 때만 걸러내고 싶다는 요청)
                    try:
                        check_williams_bottom_reversal(tok, kis_key, kis_secret, now, st, token_tg, chat_id, sev)
                    except Exception as _wbe:
                        print("윌리엄스바닥 오류:", _wbe)
                    # [V25.29] 레인지(박스) 매매 — 박스장 전용(횡보 종목 하단 지지 반등)
                    try:
                        check_range_trade(tok, kis_key, kis_secret, now, st, token_tg, chat_id, sev)
                    except Exception as _rte:
                        print("레인지매매 오류:", _rte)
                    # [V25.20] 보유종목 관리 — my_holdings.json 매수평균 대비 손절/익절 알림
                    try:
                        check_holdings(tok, kis_key, kis_secret, now, st, token_tg, chat_id)
                    except Exception as _hde:
                        print("보유관리 오류:", _hde)
                    # [V24.0] 아침 갭상승 원인 역분석(09:03~09:12) — 브리핑 적중률 검증 + 원인 학습
                    try:
                        check_gap_analysis(tok, kis_key, kis_secret, now, st, token_tg, chat_id, gemini_key)
                    except Exception as _gae:
                        print("갭분석 오류:", _gae)
                    # [V25.38] 단기스윙 후보(강의 9강) — 15:00~15:25 수급연속+재료+상대강세+공급악재無
                    try:
                        check_swing_scan(tok, kis_key, kis_secret, now, st, token_tg, chat_id, sev)
                    except Exception as _swe:
                        print("단기스윙 오류:", _swe)
                    # [V20.0] 종가베팅 픽 — 장 마감 직전(15:05~15:22) 자동 선정·발송(대시보드 없이)
                    try:
                        check_dolpanty_pick(tok, kis_key, kis_secret, now, st, token_tg, chat_id, sev,
                                            gemini_key=gemini_key, data_state=_dstate)
                    except Exception as _dpe:
                        print("종배픽 오류:", _dpe)
                    # [V23.0] 종배 진입 타이밍 리마인더(15:23~15:29 종가 동시호가)
                    try:
                        check_dolpanty_entry(tok, kis_key, kis_secret, now, st, token_tg, chat_id)
                    except Exception as _dee:
                        print("종배 진입알림 오류:", _dee)
                    # [V25.12 A] 종배 NXT 청산 알림 — 갭이 NXT서 나므로 목표 도달 시 9시 전 청산
                    try:
                        check_dolpanty_exit(tok, kis_key, kis_secret, now, st, token_tg, chat_id)
                    except Exception as _dxe:
                        print("종배 청산알림 오류:", _dxe)
                    # [V25.35] 시간외 단일가(강의 3강) — 17~18:30 실체결 지속 대장주(10분 델타 기반)
                    try:
                        check_afterhours(tok, kis_key, kis_secret, now, st, token_tg, chat_id, sev)
                    except Exception as _ahe:
                        print("시간외 단일가 오류:", _ahe)
                    # [V17.3] 프로그램 누적 시간대 적립 — 대시보드가 오전/오후 추세로 종배 판독
                    try:
                        log_program_history(now, tok, kis_key, kis_secret, _lineup)
                    except Exception as _phe:
                        print("프로그램 이력 적립 오류:", _phe)
                    # 수급 전환(격발용 텔레그램) + 추세 관측(대시보드용) 이원화
                    try:
                        snap["supply_turns"], snap["supply_watch"] = check_supply_turn(
                            tok, kis_key, kis_secret, now, st, token_tg, chat_id, _lineup, sev)
                    except Exception as _ste:
                        print("수급전환 체크 오류:", _ste)
                    # 14:30 V자 턴어라운드 — 정렬 대기 + 15:20 동시호가 타격(폰 자동)
                    try:
                        snap["turnaround"] = check_turnaround(tok, kis_key, kis_secret, now, st, token_tg, chat_id, sev)
                    except Exception as _tae:
                        print("턴어라운드 체크 오류:", _tae)
                    # 김팀장式 15분봉 강한 양봉 확정 → 다음 봉 진입 신호
                    try:
                        snap["bar15"] = check_bar15(tok, kis_key, kis_secret, now, st, token_tg, chat_id, _lineup, sev)
                    except Exception as _b15e:
                        print("15분봉 체크 오류:", _b15e)
                    # 넥장(넥스트레이드 야간 16~20시) 급등 타점 — NX 시장코드·가격/거래대금 기반
                    try:
                        snap["nxt_after"] = check_nxt_after(tok, kis_key, kis_secret, now, st, token_tg, chat_id, _lineup, sev)
                    except Exception as _nxe:
                        print("넥장 체크 오류:", _nxe)
                    # 대체종배(NXT거래량이 당일 정규장 거래량을 압도한 종목) — 넥장 후반(18~19:50) 1회
                    _today_str = now.strftime("%Y%m%d")
                    try:
                        _npp_live = check_nxt_premium_pick(tok, kis_key, kis_secret, now, st, token_tg, chat_id, sev,
                                                            gemini_key=gemini_key)
                        # [사용자 요청] 실전속보(live_dashboard.html)에 매도율·NXT가격위치(CLV)를
                        # 보여달라는 요청 — check_nxt_premium_pick은 당일 첫 호출(18:00~19:50 윈도)
                        # 때만 실제 값을 반환하고 그 이후 같은 날의 모든 루프는 당일락으로 []를
                        # 돌려줌. snap을 그대로 덮으면 계산 직후 몇 분만 반짝 보이고 그날 저녁
                        # 내내·다음날 아침까지 빈 카드로 보임 — st(영속 상태, macro_watcher_state.
                        # json)에 당일 결과를 캐싱해 그날 안에는 계속 마지막 값을 보여주게 함.
                        if _npp_live:
                            st["nxt_premium_pick_cache"] = {"date": _today_str, "items": _npp_live}
                        _npp_cache = st.get("nxt_premium_pick_cache") or {}
                        snap["nxt_premium_pick"] = (_npp_cache.get("items") or []
                                                     if _npp_cache.get("date") == _today_str else [])
                    except Exception as _npe:
                        print("대체종배 체크 오류:", _npe)
                    try:
                        check_nxt_premium_reconfirm(tok, kis_key, kis_secret, now, st, token_tg, chat_id)
                    except Exception as _npre:
                        print("대체종배 재확인 오류:", _npre)
                    # [사용자 요청] 실전속보에 ETF 겹침 분석(상위 ETF들의 편입비중 상위종목 교집합)도
                    # 같이 보여달라는 요청. [V26.52] 지시서 재설계로 코스피/코스닥을 ETF 선정
                    # 단계에서 나누지 않고 단일 풀(etf_n=30)로 한 번만 스캔 — ETF 구성종목은
                    # 실시간성이 필요 없고(하루 중 거의 안 바뀜) 비용이 커서(최대 약 30~90회 KIS
                    # 호출), 대체종배와 같은 저녁 시간대에 하루 1회만 계산하고 st에 캐싱해 그날
                    # 내내 마지막 값을 보여줌.
                    try:
                        if (_NXT_PREM_START <= (now.hour * 60 + now.minute) <= _NXT_PREM_END
                                and st.get("etf_overlap_day") != _today_str):
                            snap["etf_overlap"] = etf_overlap_scan(tok, kis_key, kis_secret)
                            st["etf_overlap_day"] = _today_str
                            st["etf_overlap_cache"] = snap["etf_overlap"]
                        else:
                            snap["etf_overlap"] = (st.get("etf_overlap_cache")
                                                    if st.get("etf_overlap_day") == _today_str else None)
                    except Exception as _eoe:
                        print("ETF 겹침분석 오류:", _eoe)
                    # [V26.15] 수급상위 — 키움 파워맵(유료) 대체용, 거래대금 상위 종목 외국인/기관 순매수 랭킹
                    try:
                        snap["investor_flow_rank"] = check_investor_flow_rank(tok, kis_key, kis_secret, now, st)
                    except Exception as _ife:
                        print("수급상위 체크 오류:", _ife)
                    # 2-Tier 대장주 관측 + 시장·섹터 정렬 시에만 텔레그램(Confluence)
                    try:
                        snap["sector_leaders"] = check_sector_leaders(
                            tok, kis_key, kis_secret, now, st, token_tg, chat_id, _mkt_pos, sev)
                    except Exception as _sle:
                        print("섹터대장 체크 오류:", _sle)

            # 🔥 [V13.2] 과열 경고 — 매크로 🟢(진입 허용)이나 타겟이 이미 올라 A급/진입후보 0개면
            #   "진입 허용"을 "과열·눌림목 대기"로 바꿔 뇌동 추격매수 통제. (제로아워~장중, 대시보드 문구만 오버라이드)
            _mm2 = now.hour * 60 + now.minute
            if sev == 0 and (9 * 60) <= _mm2 <= (15 * 60 + 20):
                _no_ace = not snap.get("ace") and not snap.get("entries")
                if _no_ace:
                    _kf_chg = ((snap.get("kospi_fut") or {}).get("chg") or 0.0)
                    _mkt_up = _mkt_pos or _kf_chg > 0     # 시장은 오르는데 후보 0개 = 진짜 과열
                    if _mkt_up:
                        snap["macro"]["text"] = "🔥 매크로 양호하나 주도주 과열 — 눌림목(조정) 대기"
                        snap["macro"]["overheat"] = True
                    else:
                        snap["macro"]["text"] = "🟡 매크로 양호하나 진입 후보 없음 — 관망"
                        snap["macro"]["overheat"] = False

            # 📋 [V13.2] 30분 주기 요약 브리핑(정규장) — 개별 격발과 별개로 정기 현황만
            try:
                send_interval_brief(now, st, token_tg, chat_id, snap)
            except Exception as _ibe:
                print("요약 브리핑 오류:", _ibe)

            # 📍 [V13.2] 오늘 매수 알림 로그(시각·가격) — 대시보드 '알림 성적'용
            # [V26.5] 사용자 제보("대시보드에서 이거 오늘 꺼 맞아?") — signal_log는 _log_signal()이
            # 새 신호를 기록할 때만 날짜가 바뀌어 초기화되는데, 오늘 아직 신호가 하나도 안 뜬 시점
            # (예: 장 시작 전, 또는 신호가 아예 없는 조용한 날)엔 어제 signal_log가 그대로 남아있어
            # 스냅샷에 '오늘 신호'로 잘못 실릴 수 있었음. alert_feed(바로 아래)와 같은 방식으로
            # 스냅샷 만들 때마다 날짜를 직접 대조해 방어.
            _sl = st.get("signal_log") or {}
            snap["signal_log"] = _sl.get("items", []) if _sl.get("_day") == now.strftime("%Y%m%d") else []

            # 🗒️ [V13.2] 오늘 온 모든 알람 메시지 타임라인 — send_telegram 버퍼를 당일 누적
            _today_af = now.strftime("%Y%m%d")
            _af = st.get("alert_feed", {})
            if _af.get("_day") != _today_af:
                _af = {"_day": _today_af, "items": []}
            for _m in list(_ALERT_FEED):
                if _m.get("day") == _today_af:
                    _af.setdefault("items", []).append({"t": _m["t"], "text": _m["text"]})
            _ALERT_FEED.clear()
            _af["items"] = _af.get("items", [])[-200:]     # 최근 200건만 유지
            st["alert_feed"] = _af
            snap["alert_feed"] = _af["items"]

            # 📓 매매일지 누적 + 장전 브리핑(08:50)·마감 복기(15:35) 발송
            journal_accumulate(st, snap)
            try:
                send_morning_brief(now, st, token_tg, chat_id, kis_key, kis_secret, kis_on)
                send_daily_review(now, st, token_tg, chat_id, kis_key, kis_secret, kis_on, gemini_key)
                weekly_meta_review(now, st, token_tg, chat_id, gemini_key)
                weekly_signal_report(now, st, token_tg, chat_id, kis_key, kis_secret, kis_on)
                check_macro_event_brief(now, st, token_tg, chat_id, gemini_key)
            except Exception as _je:
                print("일지/복기 발송 오류:", _je)

            _snap_str = json.dumps(snap, ensure_ascii=False)
            save_snapshot(snap)
            push_snapshot_github(_snap_str)   # GitHub 'data' 브랜치 업로드(토큰 있을 때만)
            # [V26.9] 사용자 제보 — 대시보드 "종배픽·재료등급" 탭이 클라우드에서 항상 "기록 없음"
            # (장세판독도 "표본 0<6")으로 뜸. 원인: 그 탭이 mw._pick_read()로 pick_history.json을
            # 로컬 파일로 직접 읽는데, 클라우드 배포엔 그 파일이 없음(7.45에서 signal_log는 이미
            # 고쳤으나 이 탭은 놓침). 최근 300건만 같은 방식으로 GitHub에 같이 올려 대시보드가
            # 읽어갈 수 있게 함(21일치 장세판독 lookback에 충분한 여유).
            try:
                push_snapshot_github(json.dumps(_pick_read()[-300:], ensure_ascii=False),
                                     filename="pick_history.json")
            except Exception as _pge:
                print("종배픽 기록 업로드 오류:", _pge)
            # [V26.11] 사용자 요청 — 9/23 엑셀(괴리율·거래대금)처럼 대체종배 스캔 전체를 날짜별로
            # 대시보드에서 보고 싶다는 요청 대응. nxt_scan_log.json(최근 30일치)도 같은 방식으로 업로드.
            try:
                push_snapshot_github(json.dumps(_nxt_scan_log_read(), ensure_ascii=False),
                                     filename="nxt_scan_log.json")
            except Exception as _nse:
                print("대체종배 스캔로그 업로드 오류:", _nse)
            # [지시서 반영] 대체종배 막판 재확인 로그도 같은 방식으로 업로드 — 대시보드가
            # "초기픽 vs 막판 재확인" 비교를 보려면 클라우드 배포본도 이 파일을 읽어야 함.
            try:
                push_snapshot_github(json.dumps(_nxt_prem_reconfirm_log_read(), ensure_ascii=False),
                                     filename="nxt_prem_reconfirm_log.json")
            except Exception as _nre2:
                print("대체종배 재확인로그 업로드 오류:", _nre2)
            # [V26.15] 수급상위(investor_flow_log.json)도 같은 방식으로 업로드
            try:
                push_snapshot_github(json.dumps(_investor_flow_log_read(), ensure_ascii=False),
                                     filename="investor_flow_log.json")
            except Exception as _ifle:
                print("수급상위 스캔로그 업로드 오류:", _ifle)
            # [7.140] 동시각 거래량 로그(intraday_vol_log.json)도 같은 방식으로 업로드 — 대시보드가
            # 클라우드에서 "전일 동시각 대비" 비율을 계산하려면 이 파일을 읽어야 함.
            try:
                push_snapshot_github(json.dumps(_intraday_vol_log_read(), ensure_ascii=False),
                                     filename="intraday_vol_log.json")
            except Exception as _ivle:
                print("동시각 거래량로그 업로드 오류:", _ivle)
        except Exception as e:
            # [V26.10] 사용자 제보 — 같은 종목·같은 알림이 몇 분 간격으로 5~7번씩 중복 발송됨
            # (재료주 투매반등·시가배팅·레인지매매 등). 원인: 기존엔 이 while 루프 한 사이클 전체가
            # 하나의 try 블록이었고 save_state(st)가 그 블록 '맨 끝'에만 있어서, 사이클 중간 아무
            # 함수에서든 예외가 나면 그 사이클에 각 check_* 함수가 이미 해놓은 "오늘 이 종목 보냄"
            # 표시(washout_sent/_signal_claims 등, state는 in-memory에서 참조로 공유돼 이미 바뀐
            # 상태였음)가 디스크에 저장되지 못하고 통째로 유실됐음. 다음 사이클이 load_state()로
            # 다시 읽으면 "안 보낸 것"으로 되돌아가 있어, 같은 예외가 반복되는 동안(보통 특정 종목의
            # 일시적 API 오류) 같은 알림이 사이클마다(장중 60초 간격) 계속 다시 나감.
            # 아래 finally에서 예외 발생 여부와 무관하게 항상 저장하도록 옮겨 해결 — 이 사이클에서
            # 예외 전까지 이미 완료된 함수들의 "발송 완료" 표시는 그대로 지켜짐.
            print("체크 오류:", e)
            print(traceback.format_exc())
        finally:
            try:
                save_state(st)
            except Exception as _se:
                print("state 저장 오류:", _se)
        # 주요 시간대(장전 08:40~·제로아워 09~10·마감 15:30~)엔 60초로 촘촘히, 그 외엔 지정 간격
        _kn = datetime.datetime.utcnow() + datetime.timedelta(hours=9)
        _km = _kn.hour * 60 + _kn.minute
        # 15분봉 경계·시가저격·턴어라운드 정확도 위해 정규장(09:00~15:22)은 60초, 마감복기 60초
        _tight = (((8 * 60) <= _km <= (15 * 60 + 22))          # [V21.3] 장전 예열(08:00~) 위해 08시부터 60초
                  or ((15 * 60 + 30) <= _km <= (15 * 60 + 50))
                  or ((16 * 60) <= _km <= (19 * 60 + 50)))   # 넥장 급등 타점 정확도 위해 야간도 60초
        _iv = 60 if _tight else args.interval
        time.sleep(max(30, _iv))


if __name__ == "__main__":
    main()
