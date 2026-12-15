import base64
import datetime
import hashlib
import hmac
import os
import time
import json
import re
import numpy as np
import pandas as pd
import requests
import streamlit as st
import yfinance as yf

st.set_page_config(
    page_title="UPRO 스노우볼 전략 매매 앱",
    page_icon="❄️",
    layout="centered",
    initial_sidebar_state="collapsed",
)

# 모바일 친화적 스타일링
st.markdown(
    """
    <style>
    .block-container { padding-top: 1.5rem; padding-bottom: 3rem; max-width: 540px; }
    .order-card { background-color: #f8f9fa; border-radius: 12px; padding: 16px; border: 1px solid #e9ecef; margin-bottom: 12px; }
    .buy-box { background-color: #e8f5e9; border-radius: 10px; padding: 14px; color: #1b5e20; }
    .sell-box { background-color: #ffebee; border-radius: 10px; padding: 14px; color: #b71c1c; }
    .guide-banner { background-color: #fff3cd; color: #856404; padding: 10px 14px; border-radius: 8px; font-weight: 600; font-size: 0.9rem; margin-bottom: 14px; }
    .user-badge { background-color: #eef2ff; color: #3730a3; padding: 8px 12px; border-radius: 8px; font-size: 0.85rem; font-weight: 600; margin-bottom: 10px; }
    </style>
    """,
    unsafe_allow_html=True,
)


# --- GitHub API 영구 저장소 연동 ---
def get_github_config():
    token = st.secrets.get("GITHUB_TOKEN", "")
    repo = st.secrets.get("GITHUB_REPO", "scarecrow-droid5014/SnowballTradingShare")
    return token, repo


def sanitize_username(username: str) -> str:
    cleaned = re.sub(r"[^a-zA-Z0-9가-힣_-]", "", username.strip().lower())
    return cleaned[:30]


PIN_ITERATIONS = 600_000
AUTO_LOGIN_TTL = 30 * 24 * 60 * 60


def is_legacy_pin_hash(stored_hash: str) -> bool:
    return isinstance(stored_hash, str) and re.fullmatch(r"[0-9a-f]{64}", stored_hash) is not None


def hash_pin(pin: str) -> str:
    salt = os.urandom(16)
    digest = hashlib.pbkdf2_hmac("sha256", pin.strip().encode("utf-8"), salt, PIN_ITERATIONS)
    return f"{salt.hex()}:{digest.hex()}"


def verify_pin(pin: str, stored_hash: str) -> bool:
    if not isinstance(stored_hash, str):
        return False
    if is_legacy_pin_hash(stored_hash):
        return hmac.compare_digest(hashlib.sha256(pin.strip().encode("utf-8")).hexdigest(), stored_hash)
    if not re.fullmatch(r"[0-9a-f]{32}:[0-9a-f]{64}", stored_hash):
        return False
    salt, expected = stored_hash.split(":")
    digest = hashlib.pbkdf2_hmac("sha256", pin.strip().encode("utf-8"), bytes.fromhex(salt), PIN_ITERATIONS)
    return hmac.compare_digest(digest.hex(), expected)


def auto_login_secret():
    # Separate signing secret preferred; domain-separated fallback preserves deployment compatibility.
    secret = st.secrets.get("AUTO_LOGIN_SECRET", "") or get_github_config()[0]
    return hashlib.sha256(("snowball-share-auto-v2:" + str(secret)).encode()).digest() if secret else None


def sign_auto_token(username: str, pin_hash: str, expires: int) -> str:
    secret = auto_login_secret()
    if not secret:
        return ""
    message = json.dumps([username, pin_hash, expires], ensure_ascii=False, separators=(",", ":"))
    return hmac.new(secret, message.encode("utf-8"), hashlib.sha256).hexdigest()


def make_auto_token(username: str, pin_hash: str) -> str:
    expires = int(time.time()) + AUTO_LOGIN_TTL
    signature = sign_auto_token(username, pin_hash, expires)
    return f"v2.{expires}.{signature}" if signature else ""


def verify_auto_token(username: str, pin_hash: str, token: str) -> bool:
    if is_legacy_pin_hash(pin_hash) or not re.fullmatch(r"v2\.[0-9]{1,12}\.[0-9a-f]{64}", token):
        return False
    _, expires_text, signature = token.split(".")
    expires = int(expires_text)
    now = int(time.time())
    if not now < expires <= now + AUTO_LOGIN_TTL:
        return False
    expected = sign_auto_token(username, pin_hash, expires)
    return bool(expected) and hmac.compare_digest(expected, signature)


def migrate_pin(username: str, existing_data: dict, sha: str, new_hash: str):
    # Update only the PIN field, preserving every existing investment field.
    token, repo = get_github_config()
    if not token or not sha:
        return None, "인증 전환에 필요한 저장소 정보가 없습니다."
    payload = dict(existing_data)
    payload["pin_hash"] = new_hash
    url = f"https://api.github.com/repos/{repo}/contents/user_data/{sanitize_username(username)}.json"
    body = {"message": "Upgrade PIN hash", "sha": sha,
            "content": base64.b64encode(json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8")).decode("utf-8")}
    try:
        response = requests.put(url, headers={"Authorization": f"token {token}", "Accept": "application/vnd.github.v3+json"}, json=body, timeout=10)
        if response.status_code == 200:
            new_sha = response.json().get("content", {}).get("sha")
            if new_sha:
                return new_sha, None
    except (requests.RequestException, ValueError):
        pass
    return None, "인증 전환을 저장하지 못했습니다. 기존 데이터는 덮어쓰지 않았습니다. 다시 로그인해 주세요."


def load_user_from_github(username: str):
    token, repo = get_github_config()
    if not token:
        return None, None, "Streamlit Secrets에 GITHUB_TOKEN이 설정되지 않았습니다."

    safe_user = sanitize_username(username)
    if not safe_user:
        return None, None, "올바른 닉네임을 입력해 주세요."

    url = f"https://api.github.com/repos/{repo}/contents/user_data/{safe_user}.json"
    headers = {
        "Authorization": f"token {token}",
        "Accept": "application/vnd.github.v3+json",
    }
    res = requests.get(url, headers=headers, timeout=10)
    if res.status_code == 200:
        body = res.json()
        raw_content = base64.b64decode(body["content"]).decode("utf-8")
        return json.loads(raw_content), body["sha"], None
    elif res.status_code == 404:
        return None, None, None
    else:
        return None, None, f"GitHub 조회 오류 ({res.status_code}): {res.text}"


def save_user_to_github(username: str, pin_hash: str, cfg: dict, overrides: dict, sha: str = None):
    token, repo = get_github_config()
    if not token:
        return None, "Streamlit Secrets에 GITHUB_TOKEN이 설정되지 않았습니다."

    safe_user = sanitize_username(username)
    url = f"https://api.github.com/repos/{repo}/contents/user_data/{safe_user}.json"
    headers = {
        "Authorization": f"token {token}",
        "Accept": "application/vnd.github.v3+json",
    }

    if not sha:
        check_res = requests.get(url, headers=headers, timeout=10)
        if check_res.status_code != 404:
            return None, "계정이 이미 존재하거나 조회에 실패했습니다. 다시 로그인해 주세요."

    payload_obj = {
        "username": safe_user,
        "pin_hash": pin_hash,
        "updated_at": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "cfg": cfg,
        "overrides": overrides,
    }
    encoded_content = base64.b64encode(
        json.dumps(payload_obj, ensure_ascii=False, indent=2).encode("utf-8")
    ).decode("utf-8")

    body = {
        "message": f"Update user data: {safe_user}",
        "content": encoded_content,
    }
    if sha:
        body["sha"] = sha

    put_res = requests.put(url, headers=headers, json=body, timeout=10)
    if put_res.status_code in (200, 201):
        new_sha = put_res.json().get("content", {}).get("sha")
        return new_sha, None
    elif put_res.status_code in (409, 422):
        return sha, "저장 충돌: 다시 로그인해 주세요."
    else:
        return sha, f"GitHub 저장 실패 ({put_res.status_code}): {put_res.text}"


@st.cache_data(ttl=1800)
def load_market_data() -> pd.DataFrame:
    df = yf.download("UPRO", period="5y", interval="1d", progress=False, auto_adjust=False)
    if isinstance(df.columns, pd.MultiIndex):
        df.columns = df.columns.get_level_values(0)
    df = df.reset_index()
    df["Date"] = pd.to_datetime(df["Date"]).dt.tz_localize(None)
    df = df.sort_values("Date").reset_index(drop=True)
    df["MA200"] = df["Close"].rolling(window=200).mean()

    # 원/달러 실시간 및 일별 환율(KRW=X) 연동
    fx_df = yf.download("KRW=X", period="5y", interval="1d", progress=False, auto_adjust=False)
    if isinstance(fx_df.columns, pd.MultiIndex):
        fx_df.columns = fx_df.columns.get_level_values(0)
    fx_df = fx_df.reset_index()
    fx_df["Date"] = pd.to_datetime(fx_df["Date"]).dt.tz_localize(None)
    fx_df = fx_df[["Date", "Close"]].rename(columns={"Close": "FX"}).sort_values("Date")

    merged = pd.merge_asof(df, fx_df, on="Date", direction="backward")
    merged["FX"] = merged["FX"].bfill().fillna(1350.0)
    return merged


def get_week_key(dt: pd.Timestamp) -> str:
    iso = dt.isocalendar()
    return f"{iso.year}-{iso.week:02d}"


def run_upro_simulation(
    raw_df: pd.DataFrame,
    start_date: datetime.date,
    initial_shares: int,
    initial_cash_krw: float,
    initial_cash_usd: float,
    buy_band_pct: float,
    sell_band_pct: float,
    buy_steps: int,
    sell_steps: int,
    rebalance_months: int,
    stock_ratio_pct: float,
    use_ma200: bool,
    sgov_rate_pct: float,
    use_live_fx: bool,
    fixed_fx_rate: float,
    threshold_asset: float,
    monthly_deposit: float,
    monthly_withdrawal: float,
    extra_cash_amount: float,
    extra_cash_step: int,
    manual_overrides: dict,
):
    raw_df = raw_df.copy()
    raw_df["WeekKey"] = raw_df["Date"].apply(get_week_key)

    weekly_stats = (
        raw_df.groupby("WeekKey")
        .agg(High=("High", "max"), Low=("Low", "min"))
        .to_dict("index")
    )
    all_weeks = sorted(weekly_stats.keys())

    effective_start = start_date
    if initial_shares == 0 and initial_cash_krw == 0 and initial_cash_usd == 0 and manual_overrides:
        earliest_ov_date = datetime.date.fromisoformat(min(manual_overrides.keys()))
        if earliest_ov_date < effective_start:
            effective_start = earliest_ov_date

    start_ts = pd.Timestamp(effective_start)
    prior_df = raw_df[raw_df["Date"] < start_ts]
    df = raw_df[raw_df["Date"] >= start_ts].reset_index(drop=True)

    if df.empty:
        df = raw_df.tail(1).reset_index(drop=True)

    first_price = float(df.loc[0, "Close"])
    first_fx = float(df.loc[0, "FX"]) if use_live_fx else float(fixed_fx_rate)
    first_week = df.loc[0, "WeekKey"]

    exact_prev_high = first_price
    exact_prev_low = first_price

    if not prior_df.empty:
        prior_last_week = prior_df.iloc[-1]["WeekKey"]
        if prior_last_week != first_week and prior_last_week in weekly_stats:
            exact_prev_high = weekly_stats[prior_last_week]["High"]
            exact_prev_low = weekly_stats[prior_last_week]["Low"]
    elif first_week in all_weeks:
        idx = all_weeks.index(first_week)
        if idx > 0:
            prev_wk = all_weeks[idx - 1]
            exact_prev_high = weekly_stats[prev_wk]["High"]
            exact_prev_low = weekly_stats[prev_wk]["Low"]

    # 원화/달러 예수금 독립 관리
    shares = int(initial_shares)
    cash_krw = float(initial_cash_krw)
    cash_usd = float(initial_cash_usd)
    initial_principal_krw = (shares * first_price * first_fx) + cash_krw + (cash_usd * first_fx)

    buy_band = 1.0 + (buy_band_pct / 100.0)
    sell_band = 1.0 + (sell_band_pct / 100.0)
    daily_interest = (sgov_rate_pct / 100.0) / 252.0
    stock_ratio = np.clip(stock_ratio_pct / 100.0, 0.0, 1.0)

    buy_step = 1
    sell_step = 1
    last_traded_week = ""
    has_triggered_ma200 = False
    total_extra_injected = 0.0
    total_monthly_injected = 0.0
    total_manual_principal_delta = 0.0
    total_withdrawal = 0.0

    cur_week = first_week
    cur_week_high = float(df.loc[0, "High"])
    cur_week_low = float(df.loc[0, "Low"])

    last_reb_year = df.loc[0, "Date"].year
    last_reb_month = df.loc[0, "Date"].month
    prev_month = last_reb_month

    records = []
    auto_events = []

    for i, row in df.iterrows():
        dt = row["Date"]
        date_str = dt.strftime("%Y-%m-%d")
        high = float(row["High"])
        low = float(row["Low"])
        close = float(row["Close"])
        ma200 = row["MA200"]
        day_fx = float(row["FX"]) if use_live_fx else float(fixed_fx_rate)
        week_num = row["WeekKey"]

        if week_num != cur_week:
            exact_prev_high = cur_week_high
            exact_prev_low = cur_week_low
            cur_week_high = high
            cur_week_low = low
            cur_week = week_num
        else:
            cur_week_high = max(cur_week_high, high)
            cur_week_low = min(cur_week_low, low)

        if i > 0:
            cash_krw += cash_krw * daily_interest
            cash_usd += cash_usd * daily_interest

        day_actions = []
        if dt.month != prev_month:
            current_total_asset = cash_krw + ((cash_usd + shares * close) * day_fx)
            if current_total_asset < threshold_asset:
                if monthly_deposit > 0:
                    cash_krw += monthly_deposit
                    total_monthly_injected += monthly_deposit
                    day_actions.append(f"💰 적립 +{monthly_deposit:,.0f}원")
            else:
                if monthly_withdrawal > 0:
                    rem_withdraw = monthly_withdrawal
                    if cash_krw >= rem_withdraw:
                        cash_krw -= rem_withdraw
                        rem_withdraw = 0.0
                    else:
                        rem_withdraw -= cash_krw
                        cash_krw = 0.0

                    if rem_withdraw > 0:
                        usd_available_krw = cash_usd * day_fx
                        if usd_available_krw >= rem_withdraw:
                            cash_usd -= rem_withdraw / day_fx
                            rem_withdraw = 0.0
                        else:
                            rem_withdraw -= usd_available_krw
                            cash_usd = 0.0

                    if rem_withdraw > 0:
                        sell_for_withdraw = int(np.ceil(rem_withdraw / (close * day_fx)))
                        actual_sold = min(shares, sell_for_withdraw)
                        shares -= actual_sold
                        leftover_krw = (actual_sold * close * day_fx) - rem_withdraw
                        if leftover_krw > 0:
                            cash_krw += leftover_krw
                        day_actions.append(f"💸 인출 -{monthly_withdrawal:,.0f}원({actual_sold}주 매도)")
                    else:
                        day_actions.append(f"💸 인출 -{monthly_withdrawal:,.0f}원")
                    total_withdrawal += monthly_withdrawal
        prev_month = dt.month

        trade_note = ""

        # 1. 사용자가 수정(덮어쓰기) 또는 수동 입력한 날짜
        if date_str in manual_overrides:
            ov = manual_overrides[date_str]
            action_type = ov.get("action", "auto")

            if action_type == "skip":
                trade_note = "🚫 미체결 처리 (자동 체결 건너뜀)"
            else:
                prev_tot_val = cash_krw + ((cash_usd + shares * close) * day_fx)
                new_shares = int(ov["shares"])
                ov_krw = float(ov.get("cash_krw", ov.get("cash", 0)))
                ov_usd = float(ov.get("cash_usd", 0.0))
                new_tot_val = ov_krw + ((ov_usd + new_shares * close) * day_fx)

                cash_desc = f"{ov_krw:,.0f}원 + ${ov_usd:,.2f}" if ov_usd > 0 else f"{ov_krw:,.0f}원"

                if action_type == "deposit":
                    delta_val = new_tot_val - prev_tot_val
                    total_manual_principal_delta += delta_val
                    sign = "+" if delta_val >= 0 else ""
                    trade_note = f"💵 입출금 원금반영 ({sign}{delta_val:,.0f}원 → {new_shares:,}주 / {cash_desc})"
                elif action_type == "buy" or (action_type == "auto" and new_shares > shares):
                    if prev_tot_val == 0 and new_tot_val > 0:
                        total_manual_principal_delta += new_tot_val
                    disp_step = min(buy_step, buy_steps)
                    trade_note = f"✏️ 실전 매수 {disp_step}단계 반영 ({new_shares:,}주 / {cash_desc})"
                    buy_step = min(buy_steps + 1, buy_step + 1)
                    sell_step = 1
                    last_traded_week = week_num
                elif action_type == "sell" or (action_type == "auto" and new_shares < shares):
                    trade_note = f"✏️ 실전 매도 {sell_step}회차 반영 ({new_shares:,}주 / {cash_desc})"
                    if new_shares == 0:
                        sell_step = 1
                    else:
                        sell_step = 1 if sell_step >= sell_steps else sell_step + 1
                    buy_step = 1
                    has_triggered_ma200 = False
                    last_traded_week = week_num
                elif action_type == "rebal":
                    trade_note = f"⚖️ 실전 리밸런싱 ({new_shares:,}주 / {cash_desc})"
                    buy_step = 1
                    sell_step = 1
                    has_triggered_ma200 = False
                    last_traded_week = week_num
                else:
                    delta_val = new_tot_val - prev_tot_val
                    if abs(delta_val) >= 1000:
                        total_manual_principal_delta += delta_val
                        sign = "+" if delta_val >= 0 else ""
                        trade_note = f"✏️ 실전 잔고·원금 반영 ({sign}{delta_val:,.0f}원 · {new_shares:,}주 / {cash_desc})"
                    else:
                        trade_note = f"✏️ 실전 잔고 보정 ({new_shares:,}주 / {cash_desc})"

                shares = new_shares
                cash_krw = ov_krw
                cash_usd = ov_usd

        # 2. 수정되지 않은 날짜는 계속 자동 체결 엔진 작동
        elif i > 0:
            target_buy = exact_prev_low * buy_band
            target_sell = exact_prev_high * sell_band

            is_cross_ma200 = False
            if use_ma200 and not has_triggered_ma200 and buy_step == 1:
                prev_row = df.iloc[i - 1]
                if pd.notna(prev_row["MA200"]) and pd.notna(ma200):
                    if prev_row["Close"] <= prev_row["MA200"] and close > ma200:
                        is_cross_ma200 = True

            if rebalance_months > 0 and (shares > 0 or cash_krw > 0 or cash_usd > 0):
                months_passed = (dt.year - last_reb_year) * 12 + (dt.month - last_reb_month)
                if months_passed >= rebalance_months:
                    total_asset_usd = (cash_krw / day_fx) + cash_usd + (shares * close)
                    target_shares = int(np.floor((total_asset_usd * stock_ratio) / close))
                    delta_shares = target_shares - shares

                    if delta_shares > 0:
                        cost_usd = delta_shares * close
                        if cash_usd >= cost_usd:
                            cash_usd -= cost_usd
                        else:
                            needed_usd = cost_usd - cash_usd
                            cash_usd = 0.0
                            cash_krw = max(0.0, cash_krw - (needed_usd * day_fx))
                    elif delta_shares < 0:
                        cash_usd += abs(delta_shares) * close

                    shares = target_shares
                    buy_step = 1
                    sell_step = 1
                    has_triggered_ma200 = False
                    last_reb_year = dt.year
                    last_reb_month = dt.month
                    last_traded_week = week_num
                    trade_note = f"⚖️ 정기 리밸런싱({int(stock_ratio_pct)}:{int(100 - stock_ratio_pct)})"
                    auto_events.append({
                        "date": date_str,
                        "note": trade_note,
                        "shares": shares,
                        "cash_krw": round(cash_krw),
                        "cash_usd": round(cash_usd, 2),
                        "action": "rebal",
                    })

            if trade_note == "" and week_num != last_traded_week:
                is_grid_buy = low <= target_buy
                can_extra_inject = extra_cash_step > 0 and buy_step == extra_cash_step and extra_cash_amount > 0
                total_cash_usd_equiv = cash_usd + (cash_krw / day_fx)

                if buy_step <= buy_steps and (is_grid_buy or is_cross_ma200) and (total_cash_usd_equiv > 0 or can_extra_inject):
                    if can_extra_inject:
                        cash_krw += extra_cash_amount
                        total_extra_injected += extra_cash_amount
                        day_actions.append(f"🆘 위기투입 +{extra_cash_amount:,.0f}원")

                    total_cash_usd_equiv = cash_usd + (cash_krw / day_fx)
                    frac = 1.0 / (buy_steps - buy_step + 1)
                    buy_price = close if is_cross_ma200 else target_buy
                    bought = int(np.floor((total_cash_usd_equiv * frac) / buy_price))

                    if bought > 0:
                        cost_usd = bought * buy_price
                        # 달러 예수금 우선 차감 후 부족분만 당일 환율로 원화 자동 환전
                        if cash_usd >= cost_usd:
                            cash_usd -= cost_usd
                        else:
                            needed_usd = cost_usd - cash_usd
                            cash_usd = 0.0
                            cash_krw = max(0.0, cash_krw - (needed_usd * day_fx))

                        shares += bought
                        if is_cross_ma200:
                            has_triggered_ma200 = True
                        reason = "200일선 돌파" if is_cross_ma200 else f"목표가 ${target_buy:.2f}"
                        trade_note = f"🟢 매수 {buy_step}단계 ({bought}주 · {reason} · @{day_fx:,.0f}원)"
                        auto_events.append({
                            "date": date_str,
                            "note": trade_note,
                            "shares": shares,
                            "cash_krw": round(cash_krw),
                            "cash_usd": round(cash_usd, 2),
                            "action": "buy",
                        })
                        buy_step += 1
                        sell_step = 1
                        last_traded_week = week_num

                elif high >= target_sell and shares > 0:
                    s_frac = 1.0 if (sell_step == sell_steps or sell_steps == 1) else (1.0 / (sell_steps - sell_step + 1))
                    sold = int(np.floor(shares * s_frac))
                    if sold > 0:
                        shares -= sold
                        # 매도 대금은 달러 예수금으로 입금
                        cash_usd += sold * target_sell
                        trade_note = f"🔴 매도 {sell_step}회차 ({sold}주 · 목표가 ${target_sell:.2f} · @{day_fx:,.0f}원)"
                        auto_events.append({
                            "date": date_str,
                            "note": trade_note,
                            "shares": shares,
                            "cash_krw": round(cash_krw),
                            "cash_usd": round(cash_usd, 2),
                            "action": "sell",
                        })
                        last_traded_week = week_num
                        sell_step = 1 if sell_step >= sell_steps else sell_step + 1
                        buy_step = 1
                        has_triggered_ma200 = False

        if day_actions:
            prefix = "[" + " / ".join(day_actions) + "]"
            trade_note = f"{trade_note} {prefix}".strip()

        total_cash_krw_equiv = cash_krw + (cash_usd * day_fx)
        total_val_krw = total_cash_krw_equiv + (shares * close * day_fx)
        real_total_val_krw = total_val_krw + total_withdrawal
        real_total_val_usd = real_total_val_krw / day_fx if day_fx > 0 else 0.0

        records.append(
            {
                "날짜": date_str,
                "종가($)": round(close, 2),
                "환율(원)": round(day_fx, 1),
                "보유수량": shares,
                "달러예수금($)": round(cash_usd, 2),
                "원화예수금(원)": round(cash_krw),
                "예수금합계(원)": round(total_cash_krw_equiv),
                "실질총자산(원)": round(real_total_val_krw),
                "실질총자산($)": round(real_total_val_usd, 2),
                "매매기록": trade_note,
            }
        )

    res_df = pd.DataFrame(records)
    res_df["전고점"] = res_df["실질총자산(원)"].cummax()
    res_df["낙폭(%)"] = np.where(
        res_df["전고점"] > 0,
        ((res_df["실질총자산(원)"] - res_df["전고점"]) / res_df["전고점"]) * 100.0,
        0.0,
    )

    latest_fx = float(df.iloc[-1]["FX"]) if use_live_fx else float(fixed_fx_rate)

    now_ny = pd.Timestamp.now(tz="America/New_York").tz_localize(None)
    this_week = get_week_key(now_ny)
    is_weekend_or_new_week = (this_week != cur_week) or (now_ny.weekday() >= 5)

    cur_week_full = weekly_stats.get(cur_week, {"High": cur_week_high, "Low": cur_week_low})
    prev_week_full = {"High": exact_prev_high, "Low": exact_prev_low}
    if cur_week in all_weeks:
        c_idx = all_weeks.index(cur_week)
        if c_idx > 0:
            prev_week_full = weekly_stats[all_weeks[c_idx - 1]]

    ref_high = cur_week_full["High"] if is_weekend_or_new_week else prev_week_full["High"]
    ref_low = cur_week_full["Low"] if is_weekend_or_new_week else prev_week_full["Low"]

    next_buy_price = ref_low * buy_band
    next_sell_price = ref_high * sell_band

    total_latest_cash_usd = cash_usd + (cash_krw / latest_fx)
    if buy_step <= buy_steps and next_buy_price > 0:
        next_buy_amt_usd = total_latest_cash_usd * (1.0 / (buy_steps - buy_step + 1))
        next_buy_qty = max(0, int(np.floor(next_buy_amt_usd / next_buy_price)))
    else:
        next_buy_qty = 0

    next_sell_frac = 1.0 if (sell_step == sell_steps or sell_steps == 1) else (1.0 / (sell_steps - sell_step + 1))
    next_sell_qty = max(0, int(np.floor(shares * next_sell_frac)))

    principal = (
        initial_principal_krw
        + total_monthly_injected
        + total_extra_injected
        + total_manual_principal_delta
    )
    principal = max(0.0, principal)
    final_asset = float(res_df.iloc[-1]["실질총자산(원)"])
    final_asset_usd = float(res_df.iloc[-1]["실질총자산($)"])
    total_ret = ((final_asset - principal) / principal * 100.0) if principal > 0 else 0.0
    days = (df.iloc[-1]["Date"] - df.iloc[0]["Date"]).days
    cagr = ((final_asset / principal) ** (365.25 / days) - 1) * 100.0 if (days > 0 and principal > 0) else 0.0
    mdd = float(res_df["낙폭(%)"].min())

    return {
        "df": res_df,
        "ref_high": ref_high,
        "ref_low": ref_low,
        "next_buy_price": next_buy_price,
        "next_sell_price": next_sell_price,
        "next_buy_qty": next_buy_qty,
        "next_sell_qty": next_sell_qty,
        "buy_step": buy_step,
        "sell_step": sell_step,
        "latest_fx": latest_fx,
        "principal": round(principal),
        "principal_usd": round(principal / latest_fx, 2) if latest_fx > 0 else 0.0,
        "final_asset": round(final_asset),
        "final_asset_usd": round(final_asset_usd, 2),
        "total_withdrawal": round(total_withdrawal),
        "total_withdrawal_usd": round(total_withdrawal / latest_fx, 2) if latest_fx > 0 else 0.0,
        "total_ret": total_ret,
        "cagr": cagr,
        "mdd": mdd,
        "auto_events": auto_events,
    }


# --- UI 렌더링 ---
st.title("❄️ UPRO 스노우볼 매매 앱")

try:
    raw_df = load_market_data()
except Exception as e:
    st.error(f"시장 데이터를 불러오지 못했습니다: {e}")
    st.stop()

latest_db_date = raw_df.iloc[-1]["Date"].strftime("%Y-%m-%d")
current_live_fx = float(raw_df.iloc[-1]["FX"])
min_db_date = raw_df.iloc[0]["Date"].date()
max_db_date = raw_df.iloc[-1]["Date"].date()
st.caption(f"야후 파이낸스 UPRO · 원/달러({current_live_fx:,.1f}원) 실시간 연동 · 기준일: {latest_db_date}")

DEFAULT_CFG = {
    "sd": max_db_date.isoformat(),
    "sh": 0,
    "ca": 0,
    "ca_usd": 0.0,
    "bb": -5.0,
    "sb": 5.0,
    "bs": 5,
    "ss": 4,
    "rm": 12,
    "sr": 50,
    "ma": True,
    "live_fx": True,
    "fx": 1350,
    "sg": 4.5,
    "th": 100000000,
    "md": 0,
    "mw": 0,
    "ea": 0,
    "es": 0,
}

if "logged_user" not in st.session_state:
    st.session_state.logged_user = ""
if "pin_hash" not in st.session_state:
    st.session_state.pin_hash = ""
if "file_sha" not in st.session_state:
    st.session_state.file_sha = None
if "saved_cfg" not in st.session_state:
    st.session_state.saved_cfg = DEFAULT_CFG.copy()
if "manual_overrides" not in st.session_state:
    st.session_state.manual_overrides = {}

# --- 자동 로그인 처리 (?u=닉네임&k=인증키) ---
qp_user = st.query_params.get("u", "")
qp_key = st.query_params.get("k", "")
if not st.session_state.logged_user and qp_user and qp_key:
    safe_u = sanitize_username(qp_user)
    if safe_u:
        existing_data, sha, err = load_user_from_github(safe_u)
        if existing_data and not err:
            stored_hash = existing_data.get("pin_hash", "")
            if verify_auto_token(safe_u, stored_hash, qp_key):
                merged = DEFAULT_CFG.copy()
                merged.update(existing_data.get("cfg", {}))
                st.session_state.logged_user = safe_u
                st.session_state.pin_hash = stored_hash
                st.session_state.file_sha = sha
                st.session_state.saved_cfg = merged
                st.session_state.manual_overrides = existing_data.get("overrides", {})
    if not st.session_state.logged_user:
        st.query_params.clear()

# --- 상단 내 계좌 불러오기 / 로그인 바 ---
if not st.session_state.logged_user:
    with st.expander("🔑 내 계좌 설정·기록 불러오기 (또는 새 사용자 등록)", expanded=True):
        st.caption("닉네임과 비밀번호(PIN)를 입력하면 클라우드에 내 설정과 매매 기록이 영구 저장됩니다.")
        with st.form("user_login_form"):
            lc1, lc2 = st.columns(2)
            in_user = lc1.text_input("닉네임 (영문/한글/숫자)", placeholder="예: lucas")
            in_pin = lc2.text_input("비밀번호 (PIN)", type="password", placeholder="4자리 이상")
            remember_me = st.checkbox("📱 이 기기에서 자동 로그인 유지 (홈 화면 추가/북마크용)", value=True, help="자동 로그인 링크는 30일 동안 유효합니다. 이전 링크는 PIN을 다시 입력해야 합니다.")
            login_btn = st.form_submit_button("📂 불러오기 / 새 계좌 시작", use_container_width=True)

            if login_btn:
                safe_u = sanitize_username(in_user)
                if not safe_u or len(in_pin.strip()) < 4:
                    st.warning("닉네임과 4자리 이상의 비밀번호(PIN)를 입력해 주세요.")
                else:
                    existing_data, sha, err = load_user_from_github(safe_u)
                    if err:
                        st.error(err)
                    elif existing_data is not None:
                        stored_hash = existing_data.get("pin_hash", "")
                        if not verify_pin(in_pin, stored_hash):
                            st.error("비밀번호(PIN)가 일치하지 않습니다.")
                        else:
                            p_hash = stored_hash
                            if is_legacy_pin_hash(stored_hash):
                                p_hash = hash_pin(in_pin)
                                sha, migration_error = migrate_pin(safe_u, existing_data, sha, p_hash)
                                if migration_error:
                                    st.error(migration_error)
                                    st.stop()
                            merged = DEFAULT_CFG.copy()
                            merged.update(existing_data.get("cfg", {}))
                            st.session_state.logged_user = safe_u
                            st.session_state.pin_hash = p_hash
                            st.session_state.file_sha = sha
                            st.session_state.saved_cfg = merged
                            st.session_state.manual_overrides = existing_data.get("overrides", {})
                            if remember_me:
                                st.query_params["u"] = safe_u
                                st.query_params["k"] = make_auto_token(safe_u, p_hash)
                            st.rerun()
                    else:
                        p_hash = hash_pin(in_pin)
                        new_sha, save_err = save_user_to_github(safe_u, p_hash, DEFAULT_CFG.copy(), {}, None)
                        if save_err:
                            st.error(save_err)
                        else:
                            st.session_state.logged_user = safe_u
                            st.session_state.pin_hash = p_hash
                            st.session_state.file_sha = new_sha
                            st.session_state.saved_cfg = DEFAULT_CFG.copy()
                            st.session_state.manual_overrides = {}
                            if remember_me:
                                st.query_params["u"] = safe_u
                                st.query_params["k"] = make_auto_token(safe_u, p_hash)
                            st.rerun()
else:
    uc1, uc2 = st.columns([3, 1])
    uc1.markdown(
        f'<div class="user-badge">👤 접속 계정: <b>{st.session_state.logged_user}</b> (클라우드 자동 동기화 중)</div>',
        unsafe_allow_html=True,
    )
    if uc2.button("로그아웃", use_container_width=True):
        st.session_state.logged_user = ""
        st.session_state.pin_hash = ""
        st.session_state.file_sha = None
        st.session_state.saved_cfg = DEFAULT_CFG.copy()
        st.session_state.manual_overrides = {}
        st.query_params.clear()
        st.rerun()

saved_cfg = st.session_state.saved_cfg

tab_order, tab_cfg, tab_stats = st.tabs(["📋 실전 주문서", "⚙️ 내 투자 설정", "📊 성과 및 기록"])

with tab_cfg:
    st.subheader("내 계좌 및 전략 파라미터")
    if st.session_state.logged_user:
        st.caption(f"**{st.session_state.logged_user}** 계정의 설정과 잔고는 저장 시 GitHub 클라우드에 영구 기록됩니다.")
    else:
        st.warning("상단에서 닉네임과 PIN으로 로그인하면 설정과 매매 기록이 영구 저장됩니다.")

    try:
        parsed_sd = datetime.date.fromisoformat(saved_cfg["sd"])
        default_start = min(max(parsed_sd, min_db_date), max_db_date)
    except Exception:
        default_start = max_db_date

    with st.form("strategy_cfg_form"):
        c0_1, c0_2 = st.columns(2)
        start_date = c0_1.date_input(
            "투자 시작일",
            value=default_start,
            min_value=min_db_date,
            max_value=max_db_date,
        )
        initial_shares = c0_2.number_input("초기 UPRO 수량 (주)", min_value=0, value=int(saved_cfg["sh"]), step=1)

        c1, c2 = st.columns(2)
        initial_cash_krw = c1.number_input("초기 원화 예수금 (원)", min_value=0, value=int(saved_cfg.get("ca", 0)), step=500000)
        initial_cash_usd = c2.number_input("초기 달러 예수금 ($)", min_value=0.0, value=float(saved_cfg.get("ca_usd", 0.0)), step=100.0, format="%.2f")

        c3, c4 = st.columns(2)
        buy_band_pct = c3.number_input("매수 밴드 (전주 저가 %)", value=float(saved_cfg["bb"]), step=1.0)
        sell_band_pct = c4.number_input("매도 밴드 (전주 고가 %)", value=float(saved_cfg["sb"]), step=1.0)

        c5, c6 = st.columns(2)
        buy_steps = c5.number_input("매수 분할 횟수", min_value=1, max_value=20, value=int(saved_cfg["bs"]), step=1)
        sell_steps = c6.number_input("매도 분할 횟수", min_value=1, max_value=20, value=int(saved_cfg["ss"]), step=1)

        c7, c8 = st.columns(2)
        rebalance_months = c7.number_input("정기 리밸런싱 주기 (개월)", min_value=0, max_value=60, value=int(saved_cfg["rm"]), step=1)
        stock_ratio_pct = c8.number_input("리밸런싱 주식 비중 (%)", min_value=0, max_value=100, value=int(saved_cfg["sr"]), step=5)

        c9, c10 = st.columns(2)
        ma200_idx = 0 if saved_cfg["ma"] else 1
        use_ma200 = c9.selectbox("200일선 상향 돌파 매수", options=[True, False], index=ma200_idx, format_func=lambda x: "사용함" if x else "미사용")
        fx_mode_idx = 0 if saved_cfg.get("live_fx", True) else 1
        use_live_fx = c10.selectbox(
            "환율 적용 방식",
            options=[True, False],
            index=fx_mode_idx,
            format_func=lambda x: f"실시간 환율 ({current_live_fx:,.1f}원)" if x else "고정 환율 직접입력",
        )

        c11, c12 = st.columns(2)
        fixed_fx_rate = c11.number_input("고정 환율 (고정 선택 시)", min_value=900, max_value=2000, value=int(saved_cfg["fx"]), step=10)
        sgov_rate_pct = c12.number_input("예수금 연이자율 (%)", min_value=0.0, max_value=15.0, value=float(saved_cfg["sg"]), step=0.1)

        c13, c14 = st.columns(2)
        threshold_asset = c13.number_input("적립/인출 기준 자산 (원)", min_value=0, value=int(saved_cfg["th"]), step=10000000)
        monthly_deposit = c14.number_input("월별 적립금 (기준 미만 시)", min_value=0, value=int(saved_cfg["md"]), step=100000)

        c15, c16 = st.columns(2)
        monthly_withdrawal = c15.number_input("월별 인출금 (기준 이상 시)", min_value=0, value=int(saved_cfg["mw"]), step=100000)
        extra_cash_step = c16.number_input("위기 추가투입 단계 (0=미사용)", min_value=0, max_value=20, value=int(saved_cfg["es"]), step=1)

        extra_cash_amount = st.number_input("위기 추가투입금 (원)", min_value=0, value=int(saved_cfg["ea"]), step=500000)

        save_cfg_btn = st.form_submit_button("💾 투자 설정 저장하기", use_container_width=True)
        if save_cfg_btn:
            new_cfg = {
                "sd": start_date.isoformat(),
                "sh": int(initial_shares),
                "ca": int(initial_cash_krw),
                "ca_usd": float(initial_cash_usd),
                "bb": float(buy_band_pct),
                "sb": float(sell_band_pct),
                "bs": int(buy_steps),
                "ss": int(sell_steps),
                "rm": int(rebalance_months),
                "sr": int(stock_ratio_pct),
                "ma": bool(use_ma200),
                "live_fx": bool(use_live_fx),
                "fx": int(fixed_fx_rate),
                "sg": float(sgov_rate_pct),
                "th": int(threshold_asset),
                "md": int(monthly_deposit),
                "mw": int(monthly_withdrawal),
                "ea": int(extra_cash_amount),
                "es": int(extra_cash_step),
            }
            st.session_state.saved_cfg = new_cfg
            if st.session_state.logged_user:
                new_sha, err = save_user_to_github(
                    st.session_state.logged_user,
                    st.session_state.pin_hash,
                    new_cfg,
                    st.session_state.manual_overrides,
                    st.session_state.file_sha,
                )
                if err:
                    st.error(err)
                else:
                    st.session_state.file_sha = new_sha
                    st.success("클라우드에 설정이 저장되었습니다!")
                    st.rerun()
            else:
                st.rerun()

    st.divider()
    st.subheader("🔗 앱 공유 링크")
    st.caption("지인에게 공유할 때는 아래 기본 주소를 복사해 보내세요 (내 계정 정보는 포함되지 않습니다).")
    st.code("https://snowballtradingshare.streamlit.app", language=None)

    if st.button("🔄 모든 설정 및 기록 초기화", use_container_width=True):
        st.session_state.saved_cfg = DEFAULT_CFG.copy()
        st.session_state.manual_overrides = {}
        if st.session_state.logged_user:
            new_sha, _ = save_user_to_github(
                st.session_state.logged_user,
                st.session_state.pin_hash,
                DEFAULT_CFG.copy(),
                {},
                st.session_state.file_sha,
            )
            st.session_state.file_sha = new_sha
        st.rerun()

res = run_upro_simulation(
    raw_df=raw_df,
    start_date=start_date,
    initial_shares=initial_shares,
    initial_cash_krw=initial_cash_krw,
    initial_cash_usd=initial_cash_usd,
    buy_band_pct=buy_band_pct,
    sell_band_pct=sell_band_pct,
    buy_steps=buy_steps,
    sell_steps=sell_steps,
    rebalance_months=rebalance_months,
    stock_ratio_pct=stock_ratio_pct,
    use_ma200=use_ma200,
    sgov_rate_pct=sgov_rate_pct,
    use_live_fx=use_live_fx,
    fixed_fx_rate=fixed_fx_rate,
    threshold_asset=threshold_asset,
    monthly_deposit=monthly_deposit,
    monthly_withdrawal=monthly_withdrawal,
    extra_cash_amount=extra_cash_amount,
    extra_cash_step=extra_cash_step,
    manual_overrides=st.session_state.manual_overrides,
)

latest_row = res["df"].iloc[-1]
active_fx = res["latest_fx"]
auto_events = res["auto_events"]

# 실전 잔고 입력 폼 기본값 (달러·원화 예수금 분리 유지)
default_m_date = datetime.date.fromisoformat(latest_row["날짜"])
default_m_shares = int(latest_row["보유수량"])
default_m_krw = int(latest_row["원화예수금(원)"])
default_m_usd = float(latest_row["달러예수금($)"])

if auto_events:
    last_ev = auto_events[-1]
    default_m_date = datetime.date.fromisoformat(last_ev["date"])
    default_m_shares = int(last_ev["shares"])
    default_m_krw = int(last_ev["cash_krw"])
    default_m_usd = float(last_ev["cash_usd"])
elif st.session_state.manual_overrides:
    last_ov_key = max(st.session_state.manual_overrides.keys())
    last_ov = st.session_state.manual_overrides[last_ov_key]
    default_m_date = datetime.date.fromisoformat(last_ov_key)
    default_m_shares = int(last_ov.get("shares", default_m_shares))
    default_m_krw = int(last_ov.get("cash_krw", last_ov.get("cash", 0)))
    default_m_usd = float(last_ov.get("cash_usd", 0.0))

with tab_order:
    fx_label = f"실시간 {active_fx:,.1f}원" if use_live_fx else f"고정 {active_fx:,.0f}원"
    cur_account_krw = latest_row["실질총자산(원)"] - res["total_withdrawal"]
    cur_account_usd = cur_account_krw / active_fx if active_fx > 0 else 0.0

    st.markdown(
        f"""
        <div class="order-card">
            <div style="display:flex; justify-content:space-between; color:#6c757d; font-size:0.85rem; margin-bottom:4px;">
                <span>UPRO 최근 종가 ({latest_row['날짜']})</span>
                <span>환율 {fx_label}</span>
            </div>
            <div style="font-size:2rem; font-weight:800; margin-bottom:4px;">${latest_row['종가($)']:.2f}</div>
            <div style="font-size:0.85rem; color:#495057; margin-bottom:4px;">
                보유 <b>{latest_row['보유수량']:,}주</b> · 달러 <b>${latest_row['달러예수금($)']:,.2f}</b> · 원화 <b>{latest_row['원화예수금(원)']:,}원</b>
            </div>
            <div style="font-size:0.85rem; color:#212529; margin-bottom:10px;">
                총 평가자산: <b>{cur_account_krw:,}원</b> (<b>${cur_account_usd:,.2f}</b>)
            </div>
            <div class="guide-banner">
                {latest_row['매매기록'] if latest_row['매매기록'] else '🔍 관망 (그리드 목표가 도달 대기 중)'}
            </div>
        </div>
        """,
        unsafe_allow_html=True,
    )

    buy_est_usd = res["next_buy_price"] * res["next_buy_qty"]
    buy_est_krw = round(buy_est_usd * active_fx)
    sell_est_usd = res["next_sell_price"] * res["next_sell_qty"]
    sell_est_krw = round(sell_est_usd * active_fx)

    buy_step_label = f"{res['buy_step']}단계" if res["buy_step"] <= buy_steps else "분할완료"

    col_b, col_s = st.columns(2)
    with col_b:
        st.markdown(
            f"""
            <div class="buy-box">
                <div style="font-size:0.8rem;">전주 저가(${res['ref_low']:.2f}) {buy_band_pct:+.0f}%</div>
                <div style="font-size:1.5rem; font-weight:800; margin:4px 0;">${res['next_buy_price']:.2f}</div>
                <div style="font-weight:700; font-size:0.9rem;">🛒 매수 {res['next_buy_qty']}주 ({buy_step_label})</div>
                <div style="font-size:0.75rem; margin-top:4px; opacity:0.85;">예상 ${buy_est_usd:,.1f} (약 {buy_est_krw:,}원)</div>
            </div>
            """,
            unsafe_allow_html=True,
        )
    with col_s:
        st.markdown(
            f"""
            <div class="sell-box">
                <div style="font-size:0.8rem;">전주 고가(${res['ref_high']:.2f}) {sell_band_pct:+.0f}%</div>
                <div style="font-size:1.5rem; font-weight:800; margin:4px 0;">${res['next_sell_price']:.2f}</div>
                <div style="font-weight:700; font-size:0.9rem;">🎯 매도 {res['next_sell_qty']}주 ({res['sell_step']}회차)</div>
                <div style="font-size:0.75rem; margin-top:4px; opacity:0.85;">예상 ${sell_est_usd:,.1f} (약 {sell_est_krw:,}원)</div>
            </div>
            """,
            unsafe_allow_html=True,
        )

    st.divider()
    st.subheader("✏️ 자동 체결 내역 수정 및 실전 잔고 반영")
    st.caption(f"달러 예수금 우선 사용 후 부족분만 당일 환율로 자동 환전됩니다. (현재 기준환율 {active_fx:,.1f}원)")

    if auto_events:
        last_ev = auto_events[-1]
        st.info(f"💡 최근 자동 체결 감지: **{last_ev['date']}** ({last_ev['note']}) — 해당 날짜로 아래 값을 수정하면 중복 없이 덮어씁니다.")

    with st.form("manual_trade_form"):
        fc1, fc2 = st.columns(2)
        m_date = fc1.date_input(
            "체결 기준일",
            value=default_m_date,
            min_value=min_db_date,
            max_value=max_db_date,
        )
        m_action = fc2.selectbox(
            "체결 구분",
            options=["auto", "deposit", "buy", "sell", "rebal", "skip", "adjust"],
            format_func=lambda x: {
                "auto": "자동판별 (증감반영)",
                "deposit": "💵 입출금 (원금반영)",
                "buy": "🟢 매수체결 (덮어쓰기)",
                "sell": "🔴 매도체결 (덮어쓰기)",
                "rebal": "⚖️ 리밸런싱",
                "skip": "🚫 미체결 (자동취소)",
                "adjust": "🔧 단순 잔고보정",
            }[x],
        )

        mc1, mc2, mc3 = st.columns(3)
        m_shares = mc1.number_input("실제 보유 수량(주)", min_value=0, value=default_m_shares, step=1)
        m_cash_krw = mc2.number_input("원화 예수금(원)", min_value=0, value=default_m_krw, step=10000)
        m_cash_usd = mc3.number_input("달러 예수금($)", min_value=0.0, value=default_m_usd, step=10.0, format="%.2f")

        submitted = st.form_submit_button("💾 수정 / 실전 잔고 적용하기", use_container_width=True)
        if submitted:
            st.session_state.manual_overrides[m_date.strftime("%Y-%m-%d")] = {
                "shares": int(m_shares),
                "cash_krw": int(m_cash_krw),
                "cash_usd": float(m_cash_usd),
                "action": m_action,
            }
            if st.session_state.logged_user:
                new_sha, err = save_user_to_github(
                    st.session_state.logged_user,
                    st.session_state.pin_hash,
                    st.session_state.saved_cfg,
                    st.session_state.manual_overrides,
                    st.session_state.file_sha,
                )
                if err:
                    st.error(err)
                else:
                    st.session_state.file_sha = new_sha
                    st.rerun()
            else:
                st.rerun()

    if st.session_state.manual_overrides:
        with st.expander("📝 수동 수정된 내역 관리 (개별 복구 가능)", expanded=False):
            for d_str in sorted(st.session_state.manual_overrides.keys(), reverse=True):
                item = st.session_state.manual_overrides[d_str]
                krw_val = item.get("cash_krw", item.get("cash", 0))
                usd_val = item.get("cash_usd", 0.0)
                act_val = item.get("action", "auto")
                c_info, c_del = st.columns([4, 1])
                c_info.write(
                    f"**{d_str}** · {item.get('shares', 0)}주 · "
                    f"{krw_val:,}원 / ${usd_val:.2f} ({act_val})"
                )
                if c_del.button("삭제", key=f"del_{d_str}"):
                    del st.session_state.manual_overrides[d_str]
                    if st.session_state.logged_user:
                        new_sha, _ = save_user_to_github(
                            st.session_state.logged_user,
                            st.session_state.pin_hash,
                            st.session_state.saved_cfg,
                            st.session_state.manual_overrides,
                            st.session_state.file_sha,
                        )
                        st.session_state.file_sha = new_sha
                    st.rerun()

            if st.button("🗑️ 모든 수동 수정 기록 초기화 (100% 자동 시뮬레이션 복귀)", use_container_width=True):
                st.session_state.manual_overrides = {}
                if st.session_state.logged_user:
                    new_sha, _ = save_user_to_github(
                        st.session_state.logged_user,
                        st.session_state.pin_hash,
                        st.session_state.saved_cfg,
                        {},
                        st.session_state.file_sha,
                    )
                    st.session_state.file_sha = new_sha
                st.rerun()

with tab_stats:
    m1, m2 = st.columns(2)
    m1.metric("실질 총자산 (원화)", f"{res['final_asset']:,}원", f"{res['total_ret']:+.2f}%")
    m2.metric("실질 총자산 (달러)", f"${res['final_asset_usd']:,.2f}", f"환율 {active_fx:,.1f}원", delta_color="off")

    m3, m4 = st.columns(2)
    m3.metric("연복리 수익률 (CAGR)", f"{res['cagr']:.2f}%")
    m4.metric("최대 낙폭 (MDD)", f"{res['mdd']:.2f}%")

    st.write(
        f"**총 투입 원금:** {res['principal']:,}원 (${res['principal_usd']:,.2f}) · "
        f"**누적 인출액:** {res['total_withdrawal']:,}원 (${res['total_withdrawal_usd']:,.2f})"
    )
    st.line_chart(res["df"].set_index("날짜")[["실질총자산(원)", "전고점"]])

    st.subheader("최근 매매 및 잔고 내역")
    st.dataframe(
        res["df"].iloc[::-1].head(30),
        use_container_width=True,
        hide_index=True,
    )
