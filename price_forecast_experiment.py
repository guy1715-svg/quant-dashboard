"""
[7.144 실험 전용] AI 주가 "절대가격" 예측 실험 — macro_watcher.py 실시간 신호와 전혀 연결 안 됨.

배경: 사용자가 SBS "영재발굴단" 영상(학생이 만든 AI가 SK하이닉스 한 달 뒤 주가를 비슷하게
맞춘 사례)을 보고 "우리도 이렇게 만들 수 있나?" 질문 → "예능은 성공한 사례 1건만 보여준 것일
수 있다, 여러 종목·여러 시점으로 반복 검증 안 하면 우연과 실력을 구분 못 한다"고 설명 후
"실험용으로 만들어서 검증부터 해보자"는 조건으로 사용자 승인("응 한번 만들어봐").

이 스크립트는 그 검증을 한다:
  1) 여러 종목(기본 8종 — 한두 종목만 보면 우연히 맞을 위험이 큼)
  2) 각 종목마다 여러 과거 시점(워크포워드 — 그 시점까지의 데이터만 보고 미래를 예측,
     미래 데이터가 학습에 절대 안 섞이게 설계·테스트로 검증됨)
  3) "그냥 지금 가격 유지"라는 단순 베이스라인과 비교

베이스라인을 일관되게(대부분 종목에서) 못 이기면 "진짜 예측력 없음"으로 결론 — 그 경우
이 실험은 여기서 폐기하고 실전 신호엔 절대 연결하지 않는다.

[7.147 추가] 실제 8종목 20거래일(1개월) 지평 결과 베이스라인을 못 이겼음(HANDOFF 7.146) →
"기간을 짧게(1주~2주) 하면 더 쉬워지는지" 질문에 답하기 위해 HORIZONS_TO_TEST([5,10,20]
거래일)로 종목별·지평별 전부 비교하도록 확장. 통상 지평이 짧을수록 노이즈 비중이 커서
더 어려워지는 게 일반적이나, 실측으로 직접 확인.

⚠️ 샌드박스 제약: 이 환경(Claude Code 샌드박스)은 에이전트 프록시가 금융 데이터 호스트
(finance.yahoo.com 등)를 막고 있어 실제 네트워크 테스트는 여기서 못 함 — 로직 자체는
합성(가짜) 데이터로 전부 검증했음(test_price_forecast_experiment.py, 사용자 PC가 아닌
이 세션의 scratchpad에 있음). macro_watcher.py가 yfinance로 매크로 지수를 가져오는 것과
동일한 방식이라 사용자 PC(제약 없는 일반 네트워크)에서는 정상 동작 예상됨 — 실제 결과는
사용자 PC에서 직접 돌려봐야 확인 가능.

사용법(사용자 PC):
    pip install yfinance pandas numpy scikit-learn
    python price_forecast_experiment.py
"""
import numpy as np
import pandas as pd
from sklearn.ensemble import RandomForestRegressor

HORIZON_DAYS = 20      # 기본 예측 지평(영상 사례와 맞춤) — 단일 호출 시 기본값
HORIZONS_TO_TEST = [5, 10, 20]  # 7.147: "짧은 지평이 더 쉬운가?" 질문 검증 — 1주/2주/1개월
MIN_TRAIN_DAYS = 250   # 최소 학습 데이터(약 1년치) — 이보다 적으면 그 시점은 평가 안 함
EVAL_STRIDE_DAYS = 20  # 평가 시점 간격 — 겹치지 않게 20거래일(약 1개월)마다 1번

DEFAULT_TICKERS = [
    ("005930.KS", "삼성전자"),
    ("000660.KS", "SK하이닉스"),
    ("035420.KS", "NAVER"),
    ("035720.KS", "카카오"),
    ("005380.KS", "현대차"),
    ("373220.KS", "LG에너지솔루션"),
    ("068270.KS", "셀트리온"),
    ("005490.KS", "POSCO홀딩스"),
]   # [의도적으로 8종] 1~2종목만 보면 우연히 맞는 걸 실력으로 착각하기 쉬움(영상 사례의 한계)


def fetch_history(ticker, period="5y"):
    """실제 일봉 데이터(야후 파이낸스, yfinance). 수집 실패 시 None(지어내지 않음)."""
    import yfinance as yf
    df = yf.download(ticker, period=period, interval="1d", progress=False, auto_adjust=True)
    if df is None or df.empty:
        return None
    if isinstance(df.columns, pd.MultiIndex):
        df.columns = df.columns.get_level_values(0)
    df = df[["Open", "High", "Low", "Close", "Volume"]].dropna()
    return df if len(df) else None


def build_features(df):
    """OHLCV → 피처. shift()·rolling()만 사용 — 전부 '그 날짜까지'의 과거 데이터만 반영
    (미래 데이터 누수 없음 — test_price_forecast_experiment.py에서 직접 검증)."""
    f = pd.DataFrame(index=df.index)
    close = df["Close"]
    vol = df["Volume"]
    for n in (1, 5, 10, 20, 60):
        f[f"ret_{n}"] = close.pct_change(n)
    for n in (5, 20, 60):
        f[f"ma_ratio_{n}"] = close / close.rolling(n).mean() - 1
    f["vol_chg_20"] = vol.pct_change(20)
    f["volatility_20"] = close.pct_change().rolling(20).std()
    delta = close.diff()
    up = delta.clip(lower=0).rolling(14).mean()
    down = (-delta.clip(upper=0)).rolling(14).mean()
    rs = up / down.replace(0, np.nan)
    f["rsi_14"] = 100 - (100 / (1 + rs))
    return f


def make_target(df, horizon):
    """N거래일 뒤 수익률 — 정답(학습 피처로는 절대 쓰지 않음, 평가 때만 사용)."""
    return df["Close"].shift(-horizon) / df["Close"] - 1


def _wf_splits(n, horizon, min_train, stride):
    """워크포워드 분할 — (학습구간 끝 위치, 평가 위치) 리스트.
    핵심 불변식: eval_pos - train_end >= horizon. 학습행의 타깃은 '그 행 시점+horizon'일의
    가격을 보는데, 이게 평가 시점(eval_pos)보다 미래면 평가 시점 기준 "아직 모르는 미래
    정보"가 학습에 섞이는 누수가 됨 — 그래서 학습구간을 eval_pos-horizon까지로 제한."""
    splits = []
    i = min_train
    while i < n:
        train_end = i - horizon
        if train_end >= min_train:
            splits.append((train_end, i))
        i += stride
    return splits


def walk_forward_eval(df, horizon=HORIZON_DAYS, min_train=MIN_TRAIN_DAYS, stride=EVAL_STRIDE_DAYS):
    """워크포워드 백테스트 본체. 각 평가시점에서 [0, train_end) 데이터만으로 새로 학습 후
    평가시점의 N일뒤 수익률을 예측, 실제값과 비교."""
    feats = build_features(df)
    target = make_target(df, horizon)
    # 거래량 0인 날 뒤에 pct_change가 무한대(inf)를 만들 수 있음(dropna()는 안 걸러짐) → 여기서 제거
    data = feats.join(target.rename("target")).replace([np.inf, -np.inf], np.nan).dropna()
    n = len(data)
    results = []
    for train_end, eval_pos in _wf_splits(n, horizon, min_train, stride):
        train = data.iloc[:train_end]
        X_train, y_train = train.drop(columns=["target"]), train["target"]
        X_eval = data.iloc[[eval_pos]].drop(columns=["target"])
        model = RandomForestRegressor(n_estimators=200, max_depth=5, random_state=0, n_jobs=-1)
        model.fit(X_train, y_train)
        pred_ret = float(model.predict(X_eval)[0])
        actual_ret = float(data.iloc[eval_pos]["target"])
        results.append({"date": data.index[eval_pos], "pred_ret": pred_ret,
                        "actual_ret": actual_ret, "naive_ret": 0.0})
    return pd.DataFrame(results)


def summarize(results, name):
    """모델 vs 베이스라인(변동없음 가정) 비교 — 평균절대오차·방향성 적중률."""
    if results.empty:
        print(f"{name}: 평가 가능한 시점 없음(데이터 부족)")
        return None
    model_err = (results["pred_ret"] - results["actual_ret"]).abs()
    naive_err = (results["naive_ret"] - results["actual_ret"]).abs()
    model_dir = (np.sign(results["pred_ret"]) == np.sign(results["actual_ret"])).mean()
    beat = bool(model_err.mean() < naive_err.mean())
    print(f"\n=== {name} ({len(results)}개 평가시점) ===")
    print(f"모델  평균절대오차: {model_err.mean()*100:.2f}%p")
    print(f"베이스라인(무변동 가정) 평균절대오차: {naive_err.mean()*100:.2f}%p")
    print(f"모델 방향성(상승/하락) 적중률: {model_dir*100:.1f}%")
    print(f"→ 모델이 베이스라인보다 {'더 정확함' if beat else '더 정확하지 않음'}")
    return {"name": name, "model_mae": float(model_err.mean()), "naive_mae": float(naive_err.mean()),
            "model_dir_acc": float(model_dir), "beat_naive": beat}


def main(horizons=None):
    """지평(horizon)별로 비교 — 짧은 지평(1주)이 긴 지평(1개월)보다 더 맞히기 쉬운지도 확인."""
    horizons = horizons if horizons is not None else HORIZONS_TO_TEST
    all_summary_by_horizon = {h: [] for h in horizons}
    for ticker, name in DEFAULT_TICKERS:
        print(f"\n[{name}({ticker})] 데이터 수집 중...")
        df = fetch_history(ticker)
        if df is None:
            print("  데이터 수집 실패 — 건너뜀")
            continue
        for h in horizons:
            if len(df) < MIN_TRAIN_DAYS + h + EVAL_STRIDE_DAYS:
                print(f"  [{h}거래일 지평] 데이터 부족 — 건너뜀")
                continue
            results = walk_forward_eval(df, horizon=h)
            s = summarize(results, f"{name} — {h}거래일 뒤")
            if s:
                all_summary_by_horizon[h].append(s)

    print("\n\n=== 지평(horizon)별 종합 결론 ===")
    any_evaluated = False
    for h in horizons:
        summaries = all_summary_by_horizon[h]
        if not summaries:
            print(f"{h}거래일 뒤: 평가된 종목 없음")
            continue
        any_evaluated = True
        beat_count = sum(1 for s in summaries if s["beat_naive"])
        avg_dir_acc = sum(s["model_dir_acc"] for s in summaries) / len(summaries)
        print(f"{h}거래일 뒤: 베이스라인보다 나은 종목 {beat_count}/{len(summaries)}"
              f" · 평균 방향성적중률 {avg_dir_acc*100:.1f}%")

    if not any_evaluated:
        print("\n평가된 종목 없음 — 네트워크/데이터 확인 필요")
        return
    print("\n※ 1~2종목만 잘 맞는 건 우연일 수 있음 — 대부분 종목·대부분 지평에서 일관되게")
    print("  베이스라인을 이겨야 '진짜 예측력'으로 볼 수 있음(영상 속 1종목 성공 사례는 증거로는 약함).")
    print("  방향성적중률이 50%(동전던지기) 근처면, 지평을 더 줄여도 예측력은 없다고 봐야 함.")
    print("※ 모든 지평에서 베이스라인을 못 이기면, 이 실험은 폐기하고 실전 신호엔 연결하지 않습니다.")


if __name__ == "__main__":
    main()
