import os
import sys
import json
import time
import io
import numpy as np
import pandas as pd
import yfinance as yf
import requests
import jquantsapi
import gspread
from google.oauth2.service_account import Credentials
from datetime import date

import radikabu_usage_logger
import gemini_pricing
import sizing
import reorder_tabs

try:  # ローカル実行時は .env を読む(GitHub Actionsでは環境変数/Secretsがそのまま入る)
    from dotenv import load_dotenv
    load_dotenv(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env"))
except ImportError:
    pass

# DRY_RUN=true: LINE送信・スプレッドシート書き込みをせず、送る内容だけログに出す
DRY_RUN = os.environ.get("DRY_RUN", "").strip().lower() in ("1", "true", "yes")
if DRY_RUN:
    print("🧪 DRY_RUN=true → LINE送信・スプレッドシート書き込みは行いません(内容はログに表示)")
FUJIKO_CAPITAL = sizing.get_capital()


def _load_sheets_credentials(raw_value, scopes):
    """GOOGLE_SHEETS_CREDENTIALSを読む。
    ローカル実行は鍵ファイルのパス、GitHub Actionsはsecretsの中身(JSON文字列)を
    そのままenvに渡す運用のため、両方を許容する(中身が'{'で始まればJSON、それ以外はパス扱い)。"""
    raw_value = raw_value.strip()
    if raw_value.startswith("{"):
        return Credentials.from_service_account_info(json.loads(raw_value), scopes=scopes)
    return Credentials.from_service_account_file(raw_value, scopes=scopes)

# ============================================================
# ラジ株ナビMCP設定 (EDINETベース財務データ・業績予想)
# ============================================================
RADIKABUNAVI_MCP_URL = "https://radikabunavi.com/mcp"
RADIKABUNAVI_API_KEY = os.environ.get("RADIKABUNAVI_API_KEY", "")

# --- ファンダメンタルズ事前フィルタ(screen_stocks=窓口B、100リクエスト制限を消費しない)---
# scoreTotalはラジ株ナビの6軸(割安度/稼ぐ力/成長性/安全性/還元力/事業独占力)合成スコア(0-100)。
# 60はscreen_by_frameworkのvalue/growth "ok"tier(ROE>=5〜8%程度)よりやや厳しく、
# "good"tier(ROE>=10〜15%)より緩い中庸の初期値。ここでは技術シグナル側のタイミング判定に
# 委ねる余地を残すため、極端な割高(超割高)のみ除外し、割安〜適正までを通過させる。
# いずれも運用しながら調整可能(値を変えるだけでフィルタの強弱を変更できる)。
FUNDAMENTAL_SCREEN_ENABLED = True
FUNDAMENTAL_MIN_SCORE_TOTAL = 60
FUNDAMENTAL_ACCEPTABLE_VERDICTS = ["超割安", "割安", "適正"]
FUNDAMENTAL_SCREEN_PAGE_LIMIT = 100
FUNDAMENTAL_SCREEN_MAX_PAGES = 10  # 100件×10頁=最大1000銘柄(scoreTotal降順なので上位を優先)。日次100回の共用枠に収めるため50→10
# 1回の実行あたりのラジ株ナビ呼び出し合計(窓口A+窓口B、キャッシュ命中は数えない)の上限。
# ラジ株ナビは「サインが出た銘柄の補助表示(ラジ判定・メモ)」専用で、売買サインの判定には使わない
RADIKABUNAVI_RUN_BUDGET = 10
_radikabunavi_call_count = 0  # 実際にAPIへ送信したtools/call回数

# Gemini設定 (ファンダメンタルズ解説コメント生成)
GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY", "")
GEMINI_MODEL = "gemini-3.1-flash-lite"
# 月額の費用上限(円、JSTの暦月)。超えた月は以降のGemini解説生成を止める(解説は無くても日次は動く)。
# 単価・円換算は gemini_pricing.py(investor-agentの universe_scan と同じ値)。
GEMINI_MONTHLY_CAP_YEN = 100

# EDINET DB設定(スクリーニング補助。ラジ株ナビとは別サービス・別APIキー)
EDINETDB_API_KEY = os.environ.get("EDINETDB_API_KEY", "")

def _post_with_429_retry(url, label, max_retries=3, **kwargs):
    """429(レート制限)時に短時間だけリトライする。それでも解消しない場合は
    一時的な詰まりではなく日次/月次クォータ超過とみなし、呼び出し元で判断できるよう
    最後のレスポンスをそのまま返す(呼び出し元がdisabledフラグを立てる)"""
    resp = None
    for attempt in range(max_retries):
        resp = requests.post(url, **kwargs)
        if resp.status_code == 429:
            retry_after = resp.headers.get("Retry-After")
            try:
                wait = float(retry_after) if retry_after else 3 * (2 ** attempt)
            except ValueError:
                wait = 3 * (2 ** attempt)
            print(f"⚠️ {label}: 429 Too Many Requests → {wait:.0f}秒待機してリトライ({attempt + 1}/{max_retries})")
            time.sleep(wait)
            continue
        return resp
    return resp  # 最後まで429だった場合はそのまま返す(呼び出し元でクォータ超過と判断)

# ============================================================
# 131銘柄リスト
# ============================================================
TICKER_NAME_MAP = {
    "2173.T": "博展", "7080.T": "スポーツフィールド", "7120.T": "SHINKO", "5285.T": "ヤマックス",
    "7608.T": "エスケイジャパン", "5843.T": "ニッポンインシュア", "3565.T": "アセンテック",
    "7373.T": "アイドマ・ホールディングス", "6083.T": "ERIホールディングス", "6200.T": "インソース",
    "7792.T": "コラントッテ", "4374.T": "ROBOT PAYMENT", "6547.T": "グリーンズ", "4012.T": "アクシス",
    "9560.T": "プログリット", "7033.T": "マネジメントソリューションズ", "5592.T": "くすりの窓口",
    "3371.T": "ソフトクリエイトHD", "9346.T": "コベース", "7187.T": "ジェイリース", "4486.T": "ユナイトアンドグロウ",
    "3922.T": "PR TIMES", "4270.T": "BeeX", "137A.T": "Voluntas", "4932.T": "アルマード",
    "3921.T": "ネオジャパン", "2180.T": "サニーサイドアップグループ", "5575.T": "Globee", "4495.T": "アイキューブドシステムズ",
    "3771.T": "システムリサーチ", "4482.T": "ウィルズ", "3989.T": "シェアリングテクノロジー", "9343.T": "アイビス",
    "4396.T": "システムサポート", "2924.T": "イフジ産業", "6086.T": "シンプロメンテ", "4058.T": "シグマクシスHD",
    "6037.T": "楽待", "6195.T": "ホープ", "3679.T": "じげん", "4492.T": "ゼネテック", "4377.T": "ワンキャリア",
    "156A.T": "マツキヨコカラ", "3093.T": "トレジャー・ファクトリー", "6099.T": "エラン",
    "7059.T": "コプロ・ホールディングス", "5038.T": "eWeLL", "9564.T": "FCE", "3496.T": "アズーム",
    "7134.T": "みずほリース", "3484.T": "テンポイノベーション", "4415.T": "ブロードエンタープライズ",
    "4441.T": "トビラシステムズ", "6231.T": "木村工機", "4475.T": "HENNGE", "3984.T": "ユーザーローカル",
    "3939.T": "カナミックネットワーク", "4323.T": "日本システム技術", "9554.T": "AViC", "9556.T": "INTLOOP",
    "4493.T": "サイバーセキュリティクラウド", "7082.T": "ジモティー", "9325.T": "ファイズHD",
    "4431.T": "スマレジ", "4417.T": "グローバルセキュリティエキスパート", "3692.T": "FFRIセキュリティ",
    "5032.T": "ANYCOLOR", "5273.T": "三谷セキサン", "2767.T": "円谷フィールズHD", "5290.T": "ベルテクスコーポレーション",
    "2124.T": "ジェイエイシーリクルートメント", "8057.T": "内田洋行", "4776.T": "サイボウズ", "2317.T": "システナ",
    "3854.T": "アイル", "6331.T": "三菱化工機", "1952.T": "新日本空調", "6196.T": "ストライク",
    "3399.T": "丸千代山岡家", "3733.T": "ソフトウェア・サービス", "4674.T": "クレスコ", "3153.T": "八洲電機",
    "6226.T": "守谷輸送機工業", "3076.T": "トーエル", "4507.T": "塩野義製薬", "2127.T": "日本M&AセンターHD",
    "8136.T": "サンリオ", "4848.T": "フルキャストHD", "8739.T": "スパークス・グループ", "7609.T": "ダイトロン",
    "4194.T": "ビジョナル", "9552.T": "M&A総研ホールディングス", "2726.T": "パルグループHD", "6532.T": "ベイカレント・コンサルティング",
    "3762.T": "テクマトリックス", "9746.T": "TKC", "4390.T": "アイ・ピー・エス", "7218.T": "田中精密工業",
    "1969.T": "高砂熱学工業", "7003.T": "三井E&S", "4768.T": "大塚商会", "4290.T": "プレステージ・インターナショナル",
    "7936.T": "アシックス", "4071.T": "プラスアルファ・コンサルティング", "2780.T": "コメ兵ホールディングス",
    "9697.T": "カプコン", "6857.T": "アドバンテスト", "4021.T": "日産化学", "6920.T": "レーザーテック",
    "3064.T": "MonotaRO", "4413.T": "ボードルア", "7611.T": "ハイデイ日高", "6946.T": "日本アビオニクス",
    "3445.T": "RS Technologies", "6055.T": "ジャパンマテリアル", "7906.T": "ヨネックス", "8061.T": "西華産業",
    "7734.T": "理研計器", "8697.T": "日本取引所グループ", "8919.T": "カチタス", "3697.T": "SHIFT",
    "2371.T": "カカクコム", "6544.T": "ジャパンエレベーターサービスHD", "5334.T": "日本特殊陶業",
    "6777.T": "santec holdings", "5805.T": "SWCC", "4527.T": "ロート製薬", "2157.T": "コシダカHD",
    "3769.T": "GMOペイメントゲートウェイ", "4568.T": "第一三共", "9766.T": "コナミグループ"
}

# ============================================================
# 市場設定(日本株/米国株の切り替え)
# ============================================================
MARKET = os.environ.get("MARKET", "JP").upper()  # "JP" または "US"

# 米国株フォールバック用(S&P500取得失敗時の主要銘柄リスト)
US_FALLBACK_MAP = {
    "AAPL": "Apple", "MSFT": "Microsoft", "GOOGL": "Alphabet", "AMZN": "Amazon",
    "NVDA": "NVIDIA", "META": "Meta Platforms", "TSLA": "Tesla", "BRK-B": "Berkshire Hathaway",
    "AVGO": "Broadcom", "JPM": "JPMorgan Chase", "LLY": "Eli Lilly", "V": "Visa",
    "UNH": "UnitedHealth", "XOM": "Exxon Mobil", "MA": "Mastercard", "COST": "Costco",
    "HD": "Home Depot", "PG": "Procter & Gamble", "JNJ": "Johnson & Johnson", "NFLX": "Netflix",
    "ABBV": "AbbVie", "BAC": "Bank of America", "CRM": "Salesforce", "ORCL": "Oracle",
    "KO": "Coca-Cola", "MRK": "Merck", "AMD": "Advanced Micro Devices", "PEP": "PepsiCo",
    "ADBE": "Adobe", "WMT": "Walmart",
}

def get_us_tickers():
    """S&P500構成銘柄をWikipediaから取得(失敗時は主要30銘柄で代替)"""
    try:
        headers = {"User-Agent": "Mozilla/5.0 (compatible; FujikoBot/1.0; +https://github.com/purezenmaharu-eng/fujiko)"}
        resp = requests.get("https://en.wikipedia.org/wiki/List_of_S%26P_500_companies", headers=headers, timeout=15)
        resp.raise_for_status()
        tables = pd.read_html(io.StringIO(resp.text))
        df = tables[0]
        tickers = df["Symbol"].str.replace(".", "-", regex=False).tolist()
        names = df["Security"].tolist()
        name_map = dict(zip(tickers, names))
        print(f"✅ S&P500: {len(tickers)}銘柄取得成功")
        return tickers, name_map
    except Exception as e:
        print(f"⚠️ S&P500リスト取得失敗({e}) → 主要30銘柄を使用")
        return list(US_FALLBACK_MAP.keys()), US_FALLBACK_MAP

# ============================================================
# LINE通知設定 (GAS経由)
# ============================================================
GAS_URL = os.environ.get("GAS_URL", "")
GAS_TOKEN = os.environ.get("GAS_TOKEN", "")

def send_line(message):
    if DRY_RUN:
        print("🧪 [DRY_RUN] LINE送信内容 ↓\n" + message + "\n🧪 [DRY_RUN] ここまで")
        return
    if not GAS_URL:
        print("⚠️ GAS_URL未設定 → LINE通知スキップ")
        return
    try:
        res = requests.post(GAS_URL, json={"message": message, "token": GAS_TOKEN}, timeout=10)
        if res.status_code == 200:
            print("✅ LINE送信完了")
        else:
            print(f"❌ LINE送信失敗: {res.status_code}")
    except Exception as e:
        print(f"❌ LINE送信エラー: {e}")

# ============================================================
# ラジ株ナビMCP経由でEDINET財務データ・業績予想を取得
# ============================================================
_radikabunavi_session_id = None
_radikabunavi_disabled = False  # 認証エラー等で使用不可と判定したら以降スキップ

# --- 実行をまたぐ停止フラグ(Google Sheetsの専用タブに保存) ---
# 429が解消しない呼び出しが実行をまたいで連続3回に達したら、その日(JST)の以降のラジ株ナビ呼び出しをスキップする。
# Sheetsが読めない・書けないときは例外を出さず、従来どおり動かす(停止フラグが本番を止めてはならない)。
RADIKABU_STOP_SHEET = "ラジ株ナビ停止状態"
RADIKABU_STOP_HEADERS = ["日付(JST)", "連続429回数", "停止フラグ", "最終更新"]
RADIKABU_STOP_THRESHOLD = 3
_radikabu_stop_state = None  # {"date","count","stopped"}。実行内で1回だけSheetsから読む

def _radikabu_stop_now_jst():
    from datetime import datetime, timedelta, timezone
    return datetime.now(timezone(timedelta(hours=9)))

def _radikabu_stop_fresh_state(today):
    return {"date": today, "count": 0, "stopped": False}

def _radikabu_stop_get_ws(create=False):
    """停止状態タブを返す。設定なし・失敗・(create=Falseでタブなし)はNone。例外は出さない。"""
    try:
        creds_json = os.environ.get("GOOGLE_SHEETS_CREDENTIALS", "")
        spreadsheet_id = os.environ.get("SPREADSHEET_ID", "")
        if not creds_json or not spreadsheet_id:
            return None
        creds = _load_sheets_credentials(creds_json, scopes=["https://www.googleapis.com/auth/spreadsheets"])
        sh = gspread.authorize(creds).open_by_key(spreadsheet_id)
        try:
            return sh.worksheet(RADIKABU_STOP_SHEET)
        except gspread.exceptions.WorksheetNotFound:
            if not create:
                return None
            ws = sh.add_worksheet(title=RADIKABU_STOP_SHEET, rows=5, cols=len(RADIKABU_STOP_HEADERS))
            ws.append_row(RADIKABU_STOP_HEADERS)
            return ws
    except Exception as e:
        print(f"⚠️ ラジ株ナビ停止状態: シートを開けませんでした(従来どおり動作します): {e}")
        return None

def _radikabu_stop_load():
    """現在の状態を返す(実行内キャッシュ)。読めない・日付が変わったときは未停止の初期状態。"""
    global _radikabu_stop_state
    today = _radikabu_stop_now_jst().strftime("%Y-%m-%d")
    if _radikabu_stop_state is not None and _radikabu_stop_state["date"] == today:
        return _radikabu_stop_state
    state = _radikabu_stop_fresh_state(today)
    ws = _radikabu_stop_get_ws(create=False)
    if ws is not None:
        try:
            row = ws.row_values(2)
            if len(row) >= 3 and str(row[0]).strip() == today:
                state = {
                    "date": today,
                    "count": int(str(row[1]).strip() or 0),
                    "stopped": str(row[2]).strip().upper() in ("TRUE", "1", "停止"),
                }
        except Exception as e:
            print(f"⚠️ ラジ株ナビ停止状態: 読み取り失敗(従来どおり動作します): {e}")
    _radikabu_stop_state = state
    return state

def _radikabu_stop_is_active():
    """停止フラグが立っていればTrue。何があっても例外は出さない。"""
    try:
        return bool(_radikabu_stop_load()["stopped"])
    except Exception:
        return False

def _radikabu_stop_record(outcome):
    """outcome='429'(リトライしても解消せず) / 'ok'(成功)。連続回数を更新し、変化があればSheetsへ書く。"""
    try:
        state = _radikabu_stop_load()
        before = dict(state)
        if outcome == "429":
            state["count"] += 1
            if state["count"] >= RADIKABU_STOP_THRESHOLD:
                state["stopped"] = True
                print(f"🛑 ラジ株ナビ: 429が連続{state['count']}回に達したため、本日(JST)の以降の呼び出しを停止します")
        elif outcome == "ok":
            state["count"] = 0
        if state == before:
            return
        if DRY_RUN:
            print(f"🧪 [DRY_RUN] ラジ株ナビ停止状態の書き込みスキップ(連続429={state['count']}, 停止={state['stopped']})")
            return
        ws = _radikabu_stop_get_ws(create=True)
        if ws is None:
            return
        ws.batch_update([{"range": "A2:D2", "values": [[
            state["date"], state["count"], "TRUE" if state["stopped"] else "FALSE",
            _radikabu_stop_now_jst().strftime("%Y-%m-%d %H:%M:%S"),
        ]]}], value_input_option="RAW")
    except Exception as e:
        print(f"⚠️ ラジ株ナビ停止状態: 書き込み失敗(従来どおり動作します): {e}")

def _radikabunavi_request(method, params=None, request_id=1):
    global _radikabunavi_session_id
    headers = {
        "Content-Type": "application/json",
        "Accept": "application/json, text/event-stream",
    }
    if RADIKABUNAVI_API_KEY:
        headers["Authorization"] = f"Bearer {RADIKABUNAVI_API_KEY}"
    if _radikabunavi_session_id:
        headers["Mcp-Session-Id"] = _radikabunavi_session_id
    payload = {"jsonrpc": "2.0", "id": request_id, "method": method}
    if params is not None:
        payload["params"] = params
    resp = _post_with_429_retry(
        RADIKABUNAVI_MCP_URL, "ラジ株ナビ",
        json=payload, headers=headers, timeout=30,
    )
    resp.raise_for_status()
    if "Mcp-Session-Id" in resp.headers:
        _radikabunavi_session_id = resp.headers["Mcp-Session-Id"]
    content_type = resp.headers.get("Content-Type", "")
    if "text/event-stream" in content_type:
        for line in resp.text.splitlines():
            if line.startswith("data:"):
                return json.loads(line[len("data:"):].strip())
        raise RuntimeError("ラジ株ナビ: SSEレスポンスにdataが見つかりません")
    if not resp.text.strip():
        return {}
    return resp.json()

def _radikabunavi_ensure_session():
    global _radikabunavi_session_id
    if _radikabunavi_session_id:
        return
    _radikabunavi_request("initialize", {
        "protocolVersion": "2025-03-26",
        "capabilities": {},
        "clientInfo": {"name": "fujiko-bot", "version": "1.0"},
    }, request_id=1)
    try:
        _radikabunavi_request("notifications/initialized", {}, request_id=2)
    except Exception:
        pass

# テスト実行時にラジ株ナビ・Gemini呼び出しをスキップする環境変数フラグ
# GitHub Actions: 設定しない(本番実行) / ローカルテスト: SKIP_FUNDAMENTALS=1 で設定
SKIP_FUNDAMENTALS = os.environ.get("SKIP_FUNDAMENTALS", "").strip().lower() in ("1", "true", "yes")
if SKIP_FUNDAMENTALS:
    print("⚠️ SKIP_FUNDAMENTALS=true → ラジ株ナビ・Geminiの呼び出しをスキップします(テストモード)")

# ラジ株ナビAPIキャッシュ(同日の再実行でクォータを消費しない)
_CACHE_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".cache")
_CACHE_DATE = date.today().strftime("%Y-%m-%d")

def _cache_key(tool_name, arguments):
    """キャッシュ用のファイルパスを生成"""
    import hashlib
    arg_hash = hashlib.md5(json.dumps(arguments, sort_keys=True).encode()).hexdigest()[:12]
    return os.path.join(_CACHE_DIR, f"{_CACHE_DATE}_{tool_name}_{arg_hash}.json")

def _cache_read(tool_name, arguments):
    """キャッシュがあれば読み込んで返す。なければNone"""
    path = _cache_key(tool_name, arguments)
    if os.path.exists(path):
        try:
            with open(path, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            pass
    return None

def _cache_write(tool_name, arguments, data):
    """結果をキャッシュに保存"""
    if data is None:
        return
    try:
        os.makedirs(_CACHE_DIR, exist_ok=True)
        path = _cache_key(tool_name, arguments)
        with open(path, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False)
    except Exception:
        pass  # キャッシュ書き込み失敗は無視

def radikabunavi_call_tool(tool_name, arguments):
    """ラジ株ナビMCPのツールを呼び出し、結果(dict)を返す。失敗時はNone。
    同日のキャッシュがあればAPIを呼ばずに再利用する。"""
    global _radikabunavi_disabled, _radikabunavi_call_count
    if SKIP_FUNDAMENTALS:
        return None
    if not RADIKABUNAVI_API_KEY or _radikabunavi_disabled:
        return None
    # --- キャッシュ確認 ---
    cached = _cache_read(tool_name, arguments)
    if cached is not None:
        return cached
    # --- 実行をまたぐ停止フラグ(429が連続3回に達した日は呼ばない) ---
    if _radikabu_stop_is_active():
        print(f"⏭️ ラジ株ナビ: 429連続で停止中のため省略({tool_name})")
        return None
    # --- 実行あたりの合計予算(窓口A+B) ---
    if _radikabunavi_call_count >= RADIKABUNAVI_RUN_BUDGET:
        print(f"⏭️ ラジ株ナビ: 予算上限に達したため省略({tool_name}, 上限{RADIKABUNAVI_RUN_BUDGET}回/実行)")
        return None
    # --- API呼び出し ---
    try:
        _radikabunavi_call_count += 1
        radikabu_usage_logger.log_radikabu_usage(tool_name, arguments)
        _radikabunavi_ensure_session()
        result = _radikabunavi_request("tools/call", {
            "name": tool_name,
            "arguments": arguments,
        }, request_id=3)
        if "error" in result:
            print(f"⚠️ ラジ株ナビAPIエラー({tool_name}, {arguments}): {result['error']}")
            return None
        _radikabu_stop_record("ok")
        content = result.get("result", {}).get("content", [])
        for block in content:
            if block.get("type") == "text":
                try:
                    parsed = json.loads(block["text"])
                    _cache_write(tool_name, arguments, parsed)
                    return parsed
                except json.JSONDecodeError:
                    return {"raw_text": block["text"]}
        return None
    except requests.exceptions.HTTPError as e:
        status = e.response.status_code if e.response is not None else None
        if status in (401, 403):
            print(f"❌ ラジ株ナビ認証エラー({status}) → 以降のEDINET取得をスキップします")
            _radikabunavi_disabled = True
        elif status == 429:
            print("❌ ラジ株ナビ: 429が解消しないため日次/月次クォータ超過と判断 → 以降のEDINET取得をスキップします")
            _radikabunavi_disabled = True
            _radikabu_stop_record("429")
        else:
            print(f"⚠️ ラジ株ナビ呼び出し失敗({tool_name}, {arguments}): {e}")
        return None
    except Exception as e:
        print(f"⚠️ ラジ株ナビ呼び出し失敗({tool_name}, {arguments}): {e}")
        return None

def get_fundamental_data(ticker):
    """EDINET財務データ(推移+会社予想)と6軸スコア+理想株価を取得(旧earnings_forecastの代替)"""
    code = ticker.replace(".T", "")
    fin = radikabunavi_call_tool("get_edinet_financial_data", {
        "code": code,
        "metrics": ["netSales", "operatingIncome", "netIncome", "salesGrowth",
                     "operatingMargin", "eps", "per", "bps",
                     "ebitda", "marketCap", "interestBearingDebt", "netCash",
                     "equityRatio", "debtToEquityRatio", "effectiveTaxRate", "equity"],
    })
    score = radikabunavi_call_tool("get_stock_score", {"code": code})
    return fin, score

# ============================================================
# EDINET DB(スクリーニング補助。ラジ株ナビとは別サービス・別APIキー)
# ============================================================
# 無料プランは100リクエスト/日までのため、日次全銘柄ループの中では絶対に呼ばない。
# screen_fundamentally_sound_stocks()で絞り込まれた候補、またはディープダイブ対象
# (_deep_dive_tickers)のような少数の候補リストに対してのみ、get_edinetdb_screening_hint()
# で信用格付・信用スコア等の補助情報を取得する想定。
EDINETDB_BASE_URL = "https://edinetdb.jp/v1"
EDINETDB_DAILY_LIMIT = 100
EDINETDB_DAILY_SAFE_MARGIN = int(EDINETDB_DAILY_LIMIT * 0.9)  # 安全マージンを取って90回/日でスキップ

_edinetdb_disabled = False  # 401/403等で使用不可と判定したら以降スキップ

def _edinetdb_request_count_path():
    return os.path.join(_CACHE_DIR, f"edinetdb_request_count_{_CACHE_DATE}.json")

def _edinetdb_get_request_count():
    """本日のEDINET DBリクエスト回数を読み込む(ファイルが無ければ0)"""
    path = _edinetdb_request_count_path()
    if os.path.exists(path):
        try:
            with open(path, "r", encoding="utf-8") as f:
                return int(json.load(f).get("count", 0))
        except Exception:
            pass
    return 0

def _edinetdb_increment_request_count():
    """本日のEDINET DBリクエスト回数を1増やして保存する"""
    count = _edinetdb_get_request_count() + 1
    try:
        os.makedirs(_CACHE_DIR, exist_ok=True)
        with open(_edinetdb_request_count_path(), "w", encoding="utf-8") as f:
            json.dump({"count": count}, f)
    except Exception:
        pass  # カウント書き込み失敗は無視(次回呼び出し時に0から再カウントされるだけ)
    return count

def _edinetdb_call(path, params=None):
    """EDINET DB REST APIを呼び出す薄い関数。結果(dict)を返す。失敗時はNone。
    同日のキャッシュがあればAPI・リクエスト数カウントを消費せずに再利用する。
    日次リクエスト数がEDINETDB_DAILY_SAFE_MARGIN(無料プラン100回/日の90%)に
    達したら、以降はAPIを呼ばずにスキップする。"""
    global _edinetdb_disabled
    if SKIP_FUNDAMENTALS:
        return None
    if not EDINETDB_API_KEY or _edinetdb_disabled:
        return None
    params = params or {}
    # _cache_read/_cache_writeはtool_nameでキャッシュファイル名を作るため、pathを
    # そのままtool_name代わりに流用する(スラッシュはアンダースコアに変換)
    cache_tool_name = f"edinetdb_{path.strip('/').replace('/', '_')}"
    cached = _cache_read(cache_tool_name, params)
    if cached is not None:
        return cached
    request_count = _edinetdb_get_request_count()
    if request_count >= EDINETDB_DAILY_SAFE_MARGIN:
        print(f"⚠️ EDINET DB: 日次リクエスト数が上限({EDINETDB_DAILY_SAFE_MARGIN}/{EDINETDB_DAILY_LIMIT}回)に"
              f"達したため、以降の呼び出しをスキップします")
        return None
    try:
        resp = requests.get(
            f"{EDINETDB_BASE_URL}{path}",
            headers={"X-API-Key": EDINETDB_API_KEY},
            params=params,
            timeout=15,
        )
        _edinetdb_increment_request_count()
        if resp.status_code in (401, 403):
            print(f"❌ EDINET DB認証エラー({resp.status_code}) → 以降のEDINET DB取得をスキップします")
            _edinetdb_disabled = True
            return None
        if resp.status_code == 404:
            return None  # 対象コードが見つからない(非上場・データ未整備等)、エラーとはせず静かにNone
        resp.raise_for_status()
        # レスポンスがUTF-8であることを明示してデコードする(ヘッダのcharset指定に依存しない)
        data = json.loads(resp.content.decode("utf-8"))
        _cache_write(cache_tool_name, params, data)
        return data
    except Exception as e:
        print(f"⚠️ EDINET DB呼び出し失敗({path}, {params}): {e}")
        return None

def get_edinetdb_screening_hint(code):
    """絞り込み済みの少数の候補銘柄(4桁コード、.T有無どちらでも可)について、
    EDINET DBの信用格付・信用スコアを補助情報として取得する。
    【重要】日次の全銘柄ループの中では絶対に呼ばないこと。
    screen_fundamentally_sound_stocks()で絞り込まれた候補、またはディープダイブ対象の
    少数の候補リストに対してのみ呼び出す想定(1銘柄1リクエスト消費)。
    戻り値: {"credit_rating": str, "credit_score": number, "listing_status": str}
    または取得失敗時はNone"""
    sec_code = str(code).replace(".T", "")
    result = _edinetdb_call("/companies", {"sec_code": sec_code})
    if not result:
        return None
    rows = result.get("data") or []
    if not rows:
        return None
    row = rows[0]
    credit_rating = row.get("credit_rating")
    credit_score = row.get("credit_score")
    if credit_rating is None and credit_score is None:
        return None
    return {
        "credit_rating": credit_rating,
        "credit_score": credit_score,
        "listing_status": row.get("listing_status"),
    }

# ============================================================
# yfinanceベースのファンダメンタルズ取得(ラジ株ナビ依存を削減)
# ============================================================
# 【2026/09 依存削減】ラジ株ナビは「1日100件まで」の共用クォータ(他プロジェクトとも共有)
# のため、フジコだけで使い切るわけにいかない。evy_valuation/kabuojisan_valuation/
# kabuojisan_health_scoreが実際に必要としているのは、ほとんどがEDINET由来の普通の
# 財務数値(BPS・EPS・売上・EBITDA・時価総額等)と「現在株価」であり、これらはyfinanceの
# .info から無料・無制限に近い形で取得できる。ラジ株ナビ固有の値(6軸スコア・独自の
# 理想株価アルゴリズム)は代替できないため、yfinance側では作らず空のままにする。
#
# 既存のevy_valuation等の関数シグネチャ(fin_data, score_data)は変えず、
# fin_data["fiscalYears"]・score_data["idealPrice"]["pseudoPrice"]等、
# ラジ株ナビのレスポンス形式に合わせた"疑似データ"をyfinanceから組み立てて渡す。
def get_fundamental_data_yfinance(ticker):
    """yfinanceの.info等から、ラジ株ナビのget_edinet_financial_data/get_stock_scoreと
    同じ形の(fin_data, score_data)を組み立てて返す。取得失敗時は(None, None)。
    score_dataの6軸スコア(axes)は算出できないため空のまま(健全性スコア等は影響を受けない)。"""
    try:
        t = yf.Ticker(ticker)
        info = t.info or {}
        if not info or not info.get("currentPrice") and not info.get("regularMarketPrice"):
            return None, None

        current_price = info.get("currentPrice") or info.get("regularMarketPrice")
        market_cap = info.get("marketCap")
        eps_ttm = info.get("trailingEps")
        eps_fwd = info.get("forwardEps")
        bps = info.get("bookValue")
        ebitda = info.get("ebitda")
        total_debt = info.get("totalDebt")
        total_cash = info.get("totalCash")
        equity_ratio = None
        de_ratio = info.get("debtToEquity")  # yfinanceは既に%表記(例: 45.2 = 45.2%)
        net_sales = info.get("totalRevenue")
        op_margin = info.get("operatingMargins")
        op_income = (op_margin * net_sales) if (op_margin is not None and net_sales) else None
        net_income = info.get("netIncomeToCommon")

        # 自己資本比率は自前算出: 自己資本 ≒ 時価総額の簿価版が取れないため、
        # totalDebtとdebtToEquityから逆算(equity = totalDebt / (debtToEquity/100))
        if de_ratio and de_ratio > 0 and total_debt:
            equity_approx = total_debt / (de_ratio / 100)
            total_assets_approx = equity_approx + (total_debt or 0)
            if total_assets_approx > 0:
                equity_ratio = equity_approx / total_assets_approx * 100
        else:
            equity_approx = None

        # fiscalYearsは1期分(最新期)だけを疑似的に用意する。
        # 【制約】yfinanceの.infoは直近1期分の実績しか持たないため、BPS/EPSの
        # 「5期推移(右肩上がりか)」判定はyfinanceだけでは行えない(1点のみ)。
        # このため kabuojisan_health_score の bpsUp/epsUp チェックは、yfinance
        # データでは常にスキップされる(判定項目が減るだけで、エラーにはしない)。
        latest = {
            "netSales": net_sales,
            "operatingIncome": op_income,
            "netIncome": net_income,
            "eps": eps_ttm,
            "bps": bps,
            "ebitda": ebitda,
            "marketCap": market_cap,
            "interestBearingDebt": total_debt,
            "netCash": (total_cash - total_debt) if (total_cash is not None and total_debt is not None) else None,
            "equityRatio": equity_ratio,
            "debtToEquityRatio": de_ratio,
            "effectiveTaxRate": None,  # yfinanceに直接の項目なし。健全性スコア側は30%既定値にフォールバック
            "equity": equity_approx,
        }
        fin_data = {"fiscalYears": {"latest": latest}}

        score_data = {
            "sector": info.get("sector"),
            "axes": {},  # ラジ株ナビ固有の6軸スコアは代替不可のため空
            "idealPrice": {
                "pseudoPrice": current_price,
                "forecastEps": eps_fwd if (eps_fwd and eps_fwd > 0) else None,
                "epsAnchor": eps_ttm if (eps_ttm and eps_ttm > 0) else None,
                "verdict": None,
                "alphaPct": None,
            },
        }
        return fin_data, score_data
    except Exception as e:
        print(f"⚠️ yfinanceファンダメンタルズ取得失敗({ticker}): {e}")
        return None, None

# ============================================================
# 【2026/09 撤回】窓口B(screen_stocks)による一括スクリーニング機能は削除した。
# ============================================================
# 2026/08/31の検証で「screen_stocksは日次クォータを消費しない」と判断していたが、
# 2026/09/05の実際の日次実行で screen_stocks 自体が429(クォータ超過)を起こし、
# 監視銘柄18件のうち0件しか評価できない不具合が発生した。さらにラジ株ナビは
# 他プロジェクトとも共用の「1日100件まで」のAPIであることが判明したため、
# 「screen_stocksは無料で使い放題」という前提そのものを撤回し、この一括取得機能
# (get_screened_fundamentals/_screened_row_to_valuation)は削除した。
# 代わりに、監視銘柄全体の評価はyfinanceベースの get_fundamental_data_yfinance で行う
# (下記のファンダメンタルズ評価セクションを参照)。

# ============================================================
# Evy式バリュエーション(自前ロジック)
# ============================================================
def evy_valuation(fin_data, score_data):
    """EDINET財務データから Evy式適正株価を算出する。
    戻り値: dict(fairPrice, basePER, anchorEPS, discountPct, label) or None

    【2026/08修正】旧実装は fin_data.get("annuals") / .get("annual") を参照していたが、
    get_edinet_financial_data の実際のレスポンスは fiscalYears という日付キー辞書であり、
    annuals/annual キーは常に存在しない。このためEPS・売上成長率のfin_data由来フォールバックが
    常に無効化され、score_data(get_stock_scoreのidealPrice)にforecastEps/epsAnchorが
    含まれるケースだけでしか値が出ない状態になっていた(=ほぼ常に空欄)。
    今回、fiscalYears辞書を正しく参照するよう修正し、以下の優先順位に変更した:
      EPS: 会社予想(companyForecast.forecast.eps) → 直近実績(fiscalYears最新期のeps)
      売上成長率: fiscalYears複数期のnetSalesから自前でCAGR算出(salesGrowthというキー自体が
                  EDINETデータに存在しないため)
    """
    if not fin_data:
        return None
    try:
        fiscal_years = fin_data.get("fiscalYears") or {}
        if not isinstance(fiscal_years, dict) or not fiscal_years:
            return None
        years_sorted = sorted(fiscal_years.keys())
        latest_key = years_sorted[-1]
        latest = fiscal_years.get(latest_key) or {}

        # --- 確約EPS(会社予想優先 → 直近実績フォールバック) ---
        forecast_eps = None
        company_forecast = fin_data.get("companyForecast") or {}
        forecast_block = company_forecast.get("forecast") or {}
        f_eps = forecast_block.get("eps")
        if f_eps and float(f_eps) > 0:
            forecast_eps = float(f_eps)
        # score_data(get_ideal_price経由等でforecastEpsが入っているケース)もフォールバックとして許容
        if forecast_eps is None and score_data:
            ip = score_data.get("idealPrice") or {}
            se = ip.get("forecastEps")
            if se and se > 0:
                forecast_eps = float(se)

        actual_eps = None
        eps_val = latest.get("eps")
        if eps_val and float(eps_val) > 0:
            actual_eps = float(eps_val)
        if actual_eps is None and score_data:
            ip = score_data.get("idealPrice") or {}
            ae = ip.get("epsAnchor")
            if ae and ae > 0:
                actual_eps = float(ae)

        anchor_eps = None
        eps_source = None
        if forecast_eps and forecast_eps > 0:
            # Evy式ルール: 前期比2倍超の増額予想は幾何平均で緩和
            if actual_eps and actual_eps > 0 and forecast_eps > actual_eps * 2:
                anchor_eps = (forecast_eps * actual_eps) ** 0.5
                eps_source = "blended"
            else:
                anchor_eps = forecast_eps
                eps_source = "forecast"
        elif actual_eps and actual_eps > 0:
            anchor_eps = actual_eps
            eps_source = "actual"
        if not anchor_eps or anchor_eps <= 0:
            return None

        # --- 基準PER(売上高CAGRで決定。fiscalYears複数期のnetSalesから自前算出) ---
        sales_growth = None
        sales_years = [k for k in years_sorted if fiscal_years[k].get("netSales")]
        if len(sales_years) >= 2:
            # 直近最大4期分(=最大3年間のCAGR)を使用。2期しかなければ1年分のみで計算
            span_keys = sales_years[-4:]
            start_sales = fiscal_years[span_keys[0]].get("netSales")
            end_sales = fiscal_years[span_keys[-1]].get("netSales")
            n_years = len(span_keys) - 1
            if start_sales and end_sales and float(start_sales) > 0 and n_years > 0:
                sales_growth = ((float(end_sales) / float(start_sales)) ** (1 / n_years) - 1) * 100
        if sales_growth is None and score_data:
            axes = score_data.get("axes") or {}
            # growthスコアから概算(50=0%成長相当、70=5%相当、90=15%相当)
            g_score = axes.get("growth")
            if g_score is not None:
                sales_growth = max(0, (g_score - 50) * 0.375)  # 粗い近似
        if sales_growth is None:
            sales_growth = 0.0
        # 成長率→基準PERのマッピング(Evy式を参考に段階設定)
        if sales_growth >= 10:
            base_per = 20
        elif sales_growth >= 5:
            base_per = 18
        elif sales_growth >= 2:
            base_per = 16
        else:
            base_per = 14

        fair_price = round(base_per * anchor_eps, 1)
        # 擬似現在株価(score_dataから取得、なければ算出不可)
        pseudo_price = None
        if score_data:
            ip = score_data.get("idealPrice") or {}
            pseudo_price = ip.get("pseudoPrice")
        if not pseudo_price:
            return None
        discount_pct = round((fair_price - pseudo_price) / fair_price * 100, 1)
        # ラベル(割安/適正/割高)
        if discount_pct >= 20:
            label = "割安"
        elif discount_pct >= 0:
            label = "適正"
        else:
            label = "割高"
        return {
            "fairPrice": fair_price,
            "basePER": base_per,
            "anchorEPS": round(anchor_eps, 2),
            "epsSource": eps_source,
            "pseudoPrice": round(pseudo_price, 1),
            "discountPct": discount_pct,
            "label": label,
        }
    except Exception as e:
        print(f"⚠️ Evy式バリュエーション算出失敗: {e}")
        return None

# ============================================================
# 株おじさん式 理論株価(TSP: Target Stock Price)
# 出典: 株おじさんが配布しているTradingViewインジケーター「Target Stock Price」のPineロジックを移植
#   TSP = BPS + (EPS × EV/EBITDA倍率)
#   資産価値(BPS)に、事業の収益力(EPS)を市場のEV/EBITDA倍率で評価した事業価値を足し込む考え方。
#   EV/EBITDA倍率は自前算出: (時価総額 + 有利子負債 - 現金及び現金同等物) ÷ EBITDA
# ============================================================
def kabuojisan_valuation(fin_data, score_data):
    """EDINET財務データから株おじさん式理論株価(TSP)を算出する。
    戻り値: dict(targetPrice, bps, eps, evEbitda, pseudoPrice, discountPct, label) or None"""
    if not fin_data:
        return None
    try:
        fiscal_years = fin_data.get("fiscalYears") or {}
        if not isinstance(fiscal_years, dict) or not fiscal_years:
            return None
        latest_key = sorted(fiscal_years.keys())[-1]
        latest = fiscal_years.get(latest_key) or {}

        # --- BPS(直近期実績) ---
        bps = latest.get("bps")
        if not bps or float(bps) <= 0:
            return None
        bps = float(bps)

        # --- EPS(Evy式と同じ優先順位: 会社予想 → 直近実績) ---
        eps = None
        if score_data:
            ip = score_data.get("idealPrice") or {}
            forecast_eps = ip.get("forecastEps")
            actual_eps = ip.get("epsAnchor")
            if forecast_eps and forecast_eps > 0:
                eps = float(forecast_eps)
            elif actual_eps and actual_eps > 0:
                eps = float(actual_eps)
        if eps is None:
            eps_val = latest.get("eps")
            if eps_val and float(eps_val) > 0:
                eps = float(eps_val)
        if not eps or eps <= 0:
            return None

        # --- EV/EBITDA倍率(自前算出) ---
        ebitda = latest.get("ebitda")
        market_cap = latest.get("marketCap")
        ibd = latest.get("interestBearingDebt") or 0
        net_cash = latest.get("netCash")
        if not ebitda or float(ebitda) <= 0 or not market_cap:
            return None
        if net_cash is not None:
            ev = float(market_cap) - float(net_cash)
        else:
            cash = latest.get("cashAndDeposits") or 0
            ev = float(market_cap) + float(ibd) - float(cash)
        ev_ebitda = ev / float(ebitda)
        if ev_ebitda <= 0:
            return None

        target_price = round(bps + (eps * ev_ebitda), 1)
        if target_price <= 0:
            target_price = 0.0

        # --- 擬似現在株価(Evy式と同じくscore_dataから取得) ---
        pseudo_price = None
        if score_data:
            ip = score_data.get("idealPrice") or {}
            pseudo_price = ip.get("pseudoPrice")
        if not pseudo_price:
            return None
        discount_pct = round((target_price - pseudo_price) / target_price * 100, 1) if target_price > 0 else None
        if discount_pct is None:
            return None
        if discount_pct >= 20:
            label = "割安"
        elif discount_pct >= 0:
            label = "適正"
        else:
            label = "割高"
        return {
            "targetPrice": target_price,
            "bps": round(bps, 1),
            "eps": round(eps, 2),
            "evEbitda": round(ev_ebitda, 2),
            "pseudoPrice": round(pseudo_price, 1),
            "discountPct": discount_pct,
            "label": label,
        }
    except Exception as e:
        print(f"⚠️ 株おじさん式バリュエーション算出失敗: {e}")
        return None

# ============================================================
# 株おじさん式 健全性スコア(ファンダメンタル銘柄選定フレームワーク)
# 出典: 株おじさんの銘柄選び記事シリーズ(資産価値・事業価値・経営効率の3視点)
#   資産価値: BPS 5期推移(右肩上がり) / 自己資本比率50%以上 / DEレシオ1.0倍以下
#   事業価値: EPS 5期推移(右肩上がり)
#   経営効率: ROIC(製造業8%/他業種10%目安) / EV-EBITDA 11倍以下
#   単年度の数値だけでなく複数期の時系列改善を重視、という記事の考え方に沿い、
#   直近最大5期分のBPS/EPS推移で判定する。
# ============================================================
def kabuojisan_health_score(fin_data, score_data):
    """EDINET財務データから株おじさん式健全性スコアを算出する。
    戻り値: dict(passed, total, label, checks) or None"""
    if not fin_data:
        return None
    try:
        fiscal_years = fin_data.get("fiscalYears") or {}
        if not isinstance(fiscal_years, dict) or not fiscal_years:
            return None
        years_sorted = sorted(fiscal_years.keys())
        latest_key = years_sorted[-1]
        latest = fiscal_years.get(latest_key) or {}
        # 直近最大5期分(時系列トレンド判定用)
        window_keys = years_sorted[-5:] if len(years_sorted) >= 2 else years_sorted

        checks = {}

        # --- 資産価値①: BPS 5期推移(右肩上がりか) ---
        bps_series = [fiscal_years[k].get("bps") for k in window_keys if fiscal_years[k].get("bps") is not None]
        if len(bps_series) >= 2:
            checks["bpsUp"] = float(bps_series[-1]) > float(bps_series[0])

        # --- 資産価値②: 自己資本比率50%以上 ---
        equity_ratio = latest.get("equityRatio")
        if equity_ratio is not None:
            checks["equityRatioOk"] = float(equity_ratio) >= 50

        # --- 資産価値③: DEレシオ1.0倍以下(APIはパーセント表記のため100%以下で判定) ---
        de_ratio = latest.get("debtToEquityRatio")
        if de_ratio is not None:
            checks["deRatioOk"] = float(de_ratio) <= 100

        # --- 事業価値: EPS 5期推移(右肩上がりか) ---
        eps_series = [fiscal_years[k].get("eps") for k in window_keys if fiscal_years[k].get("eps") is not None]
        if len(eps_series) >= 2:
            checks["epsUp"] = float(eps_series[-1]) > float(eps_series[0])

        # --- 経営効率①: ROIC(NOPAT ÷ 投下資本、自前算出) ---
        op_income = latest.get("operatingIncome")
        equity = latest.get("equity")
        ibd = latest.get("interestBearingDebt") or 0
        if op_income is not None and equity and float(equity) > 0:
            tax_rate = latest.get("effectiveTaxRate")
            tax_rate = float(tax_rate) / 100 if tax_rate is not None else 0.30
            nopat = float(op_income) * (1 - tax_rate)
            invested_capital = float(equity) + float(ibd)
            if invested_capital > 0:
                roic = nopat / invested_capital * 100
                sector = (score_data or {}).get("sector") or ""
                roic_threshold = 8 if "製造" in sector else 10
                checks["roicOk"] = roic >= roic_threshold

        # --- 経営効率②: EV/EBITDA 11倍以下 ---
        ebitda = latest.get("ebitda")
        market_cap = latest.get("marketCap")
        net_cash = latest.get("netCash")
        if ebitda and float(ebitda) > 0 and market_cap:
            if net_cash is not None:
                ev = float(market_cap) - float(net_cash)
            else:
                cash = latest.get("cashAndDeposits") or 0
                ev = float(market_cap) + float(ibd) - float(cash)
            ev_ebitda = ev / float(ebitda)
            checks["evEbitdaOk"] = ev_ebitda <= 11

        if not checks:
            return None

        passed = sum(1 for v in checks.values() if v)
        total = len(checks)
        pct = passed / total
        if pct >= 0.8:
            label = "健全"
        elif pct >= 0.5:
            label = "普通"
        else:
            label = "注意"

        return {
            "passed": passed,
            "total": total,
            "label": label,
            "checks": checks,
        }
    except Exception as e:
        print(f"⚠️ 株おじさん式健全性スコア算出失敗: {e}")
        return None


def indicator_trap_check(fin_data, score_data):
    """指標の罠チェック: ROE DuPont 3分解(レバレッジ警告)と低PBR資産毀損チェック。
    戻り値: {"warnings": [str, ...], "dupont": {margin, turnover, leverage} or None}
    警告がなければ warnings は空リスト。"""
    warnings = []
    dupont = None
    try:
        if not fin_data:
            return {"warnings": warnings, "dupont": dupont}
        fiscal_years = (fin_data.get("fiscalYears") or {})
        latest = fiscal_years.get("latest") or (
            fiscal_years.get(max(fiscal_years.keys())) if fiscal_years else None
        )
        if not latest:
            return {"warnings": warnings, "dupont": dupont}

        # --- ROE DuPont 3分解 ---
        net_income = latest.get("netIncome")
        net_sales = latest.get("netSales")
        equity = latest.get("equity")
        equity_ratio = latest.get("equityRatio")

        # 総資産を逆算(自己資本比率から)
        total_assets = None
        if equity and equity_ratio and float(equity_ratio) > 0:
            total_assets = float(equity) / (float(equity_ratio) / 100)

        if net_income and net_sales and total_assets and equity:
            net_income_f = float(net_income)
            net_sales_f = float(net_sales)
            total_assets_f = float(total_assets)
            equity_f = float(equity)
            if net_sales_f > 0 and total_assets_f > 0 and equity_f > 0:
                margin = net_income_f / net_sales_f       # 純利益率
                turnover = net_sales_f / total_assets_f   # 総資産回転率
                leverage = total_assets_f / equity_f      # 財務レバレッジ
                dupont = {
                    "margin": round(margin * 100, 2),
                    "turnover": round(turnover, 2),
                    "leverage": round(leverage, 2),
                }
                if leverage >= 5.0:
                    warnings.append(f"⚠高レバレッジ({leverage:.1f}x): 高ROEはレバレッジ起因の可能性")

        # --- 低PBR(資産毀損)チェック ---
        pseudo_price = None
        bps = latest.get("bps")
        if score_data:
            ip = score_data.get("idealPrice") or {}
            pseudo_price = ip.get("pseudoPrice")
        if pseudo_price and bps and float(bps) > 0:
            pbr = float(pseudo_price) / float(bps)
            if pbr < 0.5:
                warnings.append(f"⚠低PBR({pbr:.2f}倍): 資産毀損・含み損の可能性")

    except Exception as e:
        print(f"⚠️ 指標の罠チェック失敗: {e}")
    return {"warnings": warnings, "dupont": dupont}


def screen_fundamentally_sound_stocks(min_score_total=FUNDAMENTAL_MIN_SCORE_TOTAL,
                                       acceptable_verdicts=FUNDAMENTAL_ACCEPTABLE_VERDICTS):
    """screen_stocks(窓口B、edinet-summary.jsonを検索するのみで100リクエスト制限を消費しない)で
    全上場企業のROE/PER/PBR/scoreTotal/verdictを一括取得し、ファンダメンタルズが良好な
    銘柄コード(4桁、.T無し)→指標dictのマップを返す。
    API未設定・呼び出し失敗時はNoneを返す(呼び出し側でフィルタなし運用を判断できるように)"""
    if not FUNDAMENTAL_SCREEN_ENABLED:
        return None
    if not RADIKABUNAVI_API_KEY or _radikabunavi_disabled:
        print("⚠️ RADIKABUNAVI_API_KEY未設定 → ファンダメンタルズ事前フィルタをスキップ")
        return None
    fundamentals = {}
    offset = 0
    for _ in range(FUNDAMENTAL_SCREEN_MAX_PAGES):
        result = radikabunavi_call_tool("screen_stocks", {
            "conditions": [{"metric": "scoreTotal", "operator": ">=", "value": min_score_total}],
            "verdict": acceptable_verdicts,
            "fields": ["roe", "per", "pbr", "scoreTotal", "verdict"],
            "sort": {"metric": "scoreTotal", "order": "desc"},
            "limit": FUNDAMENTAL_SCREEN_PAGE_LIMIT,
            "offset": offset,
        })
        if not result:
            break
        rows = result.get("results") or result.get("result") or result.get("stocks") or []
        if not rows:
            break
        for row in rows:
            code = str(row.get("code") or row.get("secCode") or row.get("ticker") or "").replace(".T", "")
            if not code:
                continue
            fundamentals[code] = {
                "roe": row.get("roe"),
                "per": row.get("per"),
                "pbr": row.get("pbr"),
                "scoreTotal": row.get("scoreTotal"),
                "verdict": row.get("verdict"),
            }
        if len(rows) < FUNDAMENTAL_SCREEN_PAGE_LIMIT:
            break
        offset += FUNDAMENTAL_SCREEN_PAGE_LIMIT
    if not fundamentals:
        print("⚠️ ファンダメンタルズ事前フィルタ: 該当銘柄0件、または取得失敗 → フィルタなしで続行")
        return None
    print(f"✅ ファンダメンタルズ事前フィルタ(screen_stocks): {len(fundamentals)}銘柄が条件を満たしました"
          f"(scoreTotal>={min_score_total}, verdict∈{acceptable_verdicts})")
    return fundamentals

_gemini_disabled = False  # 429が解消しない場合、以降のGemini呼び出しをスキップ

# --- Gemini月額上限(Google Sheetsの専用タブに保存。実行をまたいで今月の使用量を持ち越す) ---
# Sheetsが読めない・書けないときは例外を出さず従来どおり動かす(上限の仕組みが本番を止めてはならない)。
GEMINI_USAGE_SHEET = "Gemini使用量"
GEMINI_USAGE_HEADERS = ["月(JST)", "呼び出し回数", "入力トークン", "出力トークン", "費用(円)", "最終更新"]
_gemini_usage_state = None  # {"month","calls","prompt","output","cost_yen","dirty"}。実行内で1回だけSheetsから読む

def _gemini_usage_now_jst():
    from datetime import datetime, timedelta, timezone
    return datetime.now(timezone(timedelta(hours=9)))

def _gemini_usage_fresh_state(month):
    return {"month": month, "calls": 0, "prompt": 0, "output": 0, "cost_yen": 0.0, "dirty": False}

def _gemini_usage_get_ws(create=False):
    """使用量タブを返す。設定なし・失敗・(create=Falseでタブなし)はNone。例外は出さない。"""
    try:
        creds_json = os.environ.get("GOOGLE_SHEETS_CREDENTIALS", "")
        spreadsheet_id = os.environ.get("SPREADSHEET_ID", "")
        if not creds_json or not spreadsheet_id:
            return None
        creds = _load_sheets_credentials(creds_json, scopes=["https://www.googleapis.com/auth/spreadsheets"])
        sh = gspread.authorize(creds).open_by_key(spreadsheet_id)
        try:
            return sh.worksheet(GEMINI_USAGE_SHEET)
        except gspread.exceptions.WorksheetNotFound:
            if not create:
                return None
            ws = sh.add_worksheet(title=GEMINI_USAGE_SHEET, rows=5, cols=len(GEMINI_USAGE_HEADERS))
            ws.append_row(GEMINI_USAGE_HEADERS)
            return ws
    except Exception as e:
        print(f"⚠️ Gemini使用量: シートを開けませんでした(従来どおり動作します): {e}")
        return None

def _gemini_usage_load():
    """今月の使用量を返す(実行内キャッシュ)。読めない・月が変わったときは0から。"""
    global _gemini_usage_state
    month = _gemini_usage_now_jst().strftime("%Y-%m")
    if _gemini_usage_state is not None and _gemini_usage_state["month"] == month:
        return _gemini_usage_state
    state = _gemini_usage_fresh_state(month)
    ws = _gemini_usage_get_ws(create=False)
    if ws is not None:
        try:
            row = ws.row_values(2)
            if len(row) >= 5 and str(row[0]).strip() == month:
                state.update(
                    calls=int(str(row[1]).strip() or 0),
                    prompt=int(str(row[2]).strip() or 0),
                    output=int(str(row[3]).strip() or 0),
                    cost_yen=float(str(row[4]).strip() or 0),
                )
        except Exception as e:
            print(f"⚠️ Gemini使用量: 読み取り失敗(従来どおり動作します): {e}")
    _gemini_usage_state = state
    return state

def _gemini_budget_exceeded():
    """今月の費用が上限以上ならTrue。何があっても例外は出さない。"""
    try:
        return _gemini_usage_load()["cost_yen"] >= GEMINI_MONTHLY_CAP_YEN
    except Exception:
        return False

def _gemini_usage_add(usage_metadata):
    """1回分の使用量(レスポンスのusageMetadata)を今月分に足す。書き込みは _gemini_usage_flush でまとめて1回。"""
    try:
        um = usage_metadata or {}
        prompt = int(um.get("promptTokenCount") or 0)
        output = int(um.get("candidatesTokenCount") or 0) + int(um.get("thoughtsTokenCount") or 0)
        state = _gemini_usage_load()
        state["calls"] += 1
        state["prompt"] += prompt
        state["output"] += output
        state["cost_yen"] += gemini_pricing.cost_yen(prompt, output, 0)
        state["dirty"] = True
    except Exception as e:
        print(f"⚠️ Gemini使用量: 集計失敗(従来どおり動作します): {e}")

def _gemini_usage_flush():
    """今実行分の増加をSheetsへ1回書く。失敗しても例外は出さない。"""
    try:
        state = _gemini_usage_load()
        if not state["dirty"]:
            return
        print(f"Gemini使用量: 今月 calls={state['calls']} cost_yen={state['cost_yen']:.2f} cap_yen={GEMINI_MONTHLY_CAP_YEN}")
        if DRY_RUN:
            print("🧪 [DRY_RUN] Gemini使用量の書き込みスキップ")
            return
        ws = _gemini_usage_get_ws(create=True)
        if ws is None:
            return
        ws.batch_update([{"range": "A2:F2", "values": [[
            state["month"], state["calls"], state["prompt"], state["output"],
            round(state["cost_yen"], 4), _gemini_usage_now_jst().strftime("%Y-%m-%d %H:%M:%S"),
        ]]}], value_input_option="RAW")
        state["dirty"] = False
    except Exception as e:
        print(f"⚠️ Gemini使用量: 書き込み失敗(従来どおり動作します): {e}")

def generate_gemini_commentary(name, ticker, fin_data, score_data):
    """決算・業績データと6軸スコアをもとに、Geminiで短い解説コメントを生成する"""
    global _gemini_disabled
    if SKIP_FUNDAMENTALS or not GEMINI_API_KEY or _gemini_disabled:
        return ""
    if not fin_data and not score_data:
        return ""
    if _gemini_budget_exceeded():
        print(f"🛑 Gemini: 今月の費用が上限({GEMINI_MONTHLY_CAP_YEN}円)に達したため、以降の解説生成をスキップします")
        _gemini_disabled = True
        return ""
    try:
        # スコアデータから割安度判定・6軸を抽出(プロンプト用)
        score_summary = ""
        if score_data:
            axes = score_data.get("axes") or {}
            ip = score_data.get("idealPrice") or {}
            score_summary = (
                f"6軸スコア: 割安度{axes.get('valuation','-')}/稼ぐ力{axes.get('profitability','-')}"
                f"/成長性{axes.get('growth','-')}/安全性{axes.get('safety','-')}"
                f"/還元力{axes.get('shareholderReturn','-')}/事業独占力{axes.get('moat','-')}\n"
                f"理想株価判定: {ip.get('verdict','-')} (α値: {ip.get('alphaPct','-')}%)\n"
            )
        prompt = (
            f"以下は日本株「{name}」({ticker})の決算・業績データです。\n"
            "これをもとに、日本語で40〜60字程度の一言コメントを作成してください。\n"
            "条件:\n"
            "- 売上高・利益の直近の伸び率を踏まえること\n"
            "- 割安度判定がある場合はそれにも触れること\n"
            "- 「買い」「売り」など断定的な投資判断は書かず、事実ベースの短評にすること\n"
            "- 絵文字や記号装飾は使わず、文章のみで出力すること\n\n"
            f"財務データ(JSON): {json.dumps(fin_data, ensure_ascii=False)[:2000]}\n"
            f"{score_summary}"
        )
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{GEMINI_MODEL}:generateContent"
        resp = _post_with_429_retry(
            url, "Gemini",
            headers={"x-goog-api-key": GEMINI_API_KEY},
            json={"contents": [{"parts": [{"text": prompt}]}]}, timeout=30,
        )
        if resp.status_code == 429:
            print("❌ Gemini: 429が解消しないためクォータ超過と判断 → 以降の解説生成をスキップします")
            _gemini_disabled = True
            return ""
        resp.raise_for_status()
        data = resp.json()
        _gemini_usage_add(data.get("usageMetadata"))
        text = data["candidates"][0]["content"]["parts"][0]["text"].strip()
        return text.replace("\n", " ")
    except Exception as e:
        print(f"⚠️ Gemini解説生成失敗({name}): {e}")
        return ""

def select_deep_dive_tickers(ranked, signal_tickers, budget):
    """ラジ株ナビで補助深掘りする銘柄を選ぶ。サインが出た銘柄だけを、割安度の高い順に最大budget件"""
    return [t for t, _ in ranked if t in signal_tickers][:budget]

def apply_current_price(radi_fin, radi_score, yf_fin, yf_score):
    """ラジ株ナビの財務・スコアのうち、株価と時価総額だけをyfinanceの今日の値に差し替えたコピーを返す。
    ラジ株ナビの pseudoPrice と marketCap は決算期末の株価ベースで、今日の値ではない。
    そのまま使うと割安率・EV/EBITDA・PBRが古い株価で出るため。
    今日の値が取れないときは None にし、古い株価では割安率を出さない。元の辞書は書き換えない。"""
    price = ((yf_score or {}).get("idealPrice") or {}).get("pseudoPrice")
    yf_years = (yf_fin or {}).get("fiscalYears") or {}
    market_cap = (yf_years.get("latest") or {}).get("marketCap")

    fin = radi_fin
    years = (radi_fin or {}).get("fiscalYears")
    if isinstance(years, dict) and years:
        latest_key = max(years)
        latest = {**(years[latest_key] or {}), "marketCap": market_cap}
        fin = {**radi_fin, "fiscalYears": {**years, latest_key: latest}}

    score = radi_score
    if radi_score:
        ideal = {**(radi_score.get("idealPrice") or {}), "pseudoPrice": price}
        score = {**radi_score, "idealPrice": ideal}
    return fin, score

def build_fundamental_commentaries(tickers, ticker_name_map):
    """対象銘柄それぞれについて財務データ+スコアを取得し、Gemini解説とバリュエーション情報を生成する。
    【2026/09 依存削減】ラジ株ナビは複数プロジェクト共用・日次100件までのため、
    evy_valuation/kabuojisan_valuation/kabuojisan_health_score の計算に必要な財務データは
    まずyfinanceから取得する(無料・上限なし)。ラジ株ナビは「6軸スコア・理想株価判定
    (radi)」というyfinanceでは代替できない部分だけを、ラジ株ナビが利用可能な間だけ
    補助的に取得する(利用不可/クォータ超過の場合は、evy式・株おじさん式・健全性スコアは
    yfinanceデータだけで計算を続行し、radi判定だけが空欄になる)。

    戻り値: (commentaries, valuations)
      commentaries: ticker→コメント文字列
      valuations: ticker→{radi: {verdict, alphaPct, ...}(ラジ株ナビ利用可能時のみ),
                          evy: {fairPrice, discountPct, label, ...},
                          kabuojisan: {targetPrice, discountPct, label, ...},
                          kabuHealth: {passed, total, label, checks}}
    """
    commentaries = {}
    valuations = {}
    print(f"📚 ファンダメンタルズ解説+バリュエーション取得中({len(tickers)}銘柄、まずyfinanceから)...")
    for ticker in tickers:
        name = ticker_name_map.get(ticker, ticker)

        # --- 財務データはyfinanceを基本とする(無料・上限なし) ---
        fin, score = get_fundamental_data_yfinance(ticker)

        # --- ラジ株ナビ固有の6軸スコア・理想株価判定(radi)は、利用可能な時だけ補助取得 ---
        val_info = {}
        if RADIKABUNAVI_API_KEY and not _radikabunavi_disabled:
            radi_fin, radi_score = get_fundamental_data(ticker)
            if radi_score:
                ip = radi_score.get("idealPrice") or {}
                val_info["radi"] = {
                    "verdict": ip.get("verdict"),
                    "alphaPct": ip.get("alphaPct"),
                    "mid": ip.get("mid"),
                    "pseudoPrice": ip.get("pseudoPrice"),
                }
                axes = radi_score.get("axes") or {}
                val_info["scores"] = axes
                # ラジ株ナビ側に財務データが取れていれば、そちらの方が精度が高いため優先
                # (株価と時価総額だけは決算期末の値なので、yfinanceの今日の値を使う)
                now_fin, now_score = apply_current_price(radi_fin, radi_score, fin, score)
                if radi_fin:
                    fin = now_fin
                if radi_score:
                    score = now_score

        evy = evy_valuation(fin, score)
        if evy:
            val_info["evy"] = evy
        kabuojisan = kabuojisan_valuation(fin, score)
        if kabuojisan:
            val_info["kabuojisan"] = kabuojisan
        kabu_health = kabuojisan_health_score(fin, score)
        if kabu_health:
            val_info["kabuHealth"] = kabu_health
        trap_check = indicator_trap_check(fin, score)
        if trap_check and trap_check.get("warnings"):
            val_info["traps"] = trap_check
        if val_info:
            valuations[ticker] = val_info

        # --- Gemini解説 ---
        if not _gemini_disabled and GEMINI_API_KEY:
            comment = generate_gemini_commentary(name, ticker, fin, score)
            if comment:
                commentaries[ticker] = comment

        time.sleep(0.5)  # yfinance連続呼び出しの負荷軽減(ラジ株ナビのクォータ待機は不要になった)
    _gemini_usage_flush()
    print(f"✅ 解説生成完了({len(commentaries)}/{len(tickers)}銘柄)、バリュエーション取得({len(valuations)}銘柄)")
    return commentaries, valuations
# ============================================================
# スプレッドシートへの履歴書き込み
# ============================================================
def _sheets_call_with_retry(func, *args, max_retries=4, **kwargs):
    """Google Sheets APIのクォータ超過(429)時に待機して自動リトライする"""
    for attempt in range(max_retries):
        try:
            return func(*args, **kwargs)
        except gspread.exceptions.APIError as e:
            is_quota_error = "429" in str(e) or "Quota exceeded" in str(e)
            if is_quota_error and attempt < max_retries - 1:
                wait = 20 * (attempt + 1)
                print(f"⚠️ Sheets APIクォータ超過、{wait}秒待ってリトライします...({attempt + 1}/{max_retries})")
                time.sleep(wait)
            else:
                raise

def chart_url(ticker):
    """銘柄チャートへのリンク(TradingViewに統一)"""
    if MARKET == "US":
        return f"https://www.tradingview.com/symbols/{ticker}/"
    code = ticker.replace(".T", "")
    return f"https://www.tradingview.com/chart/oDVJP3xq/?symbol=TSE%3A{code}"

def yahoo_finance_url(ticker):
    """銘柄ページへのリンク(Yahoo!ファイナンス)"""
    if MARKET == "US":
        symbol = ticker.replace(".T", "")
        return f"https://finance.yahoo.com/quote/{symbol}/"
    code = ticker.replace(".T", "")
    return f"https://finance.yahoo.co.jp/quote/{code}.T"

def radi_record_cells(valuations, ticker):
    """[6軸スコア, 理想株価判定]。ラジ株ナビから取得済みの値(valuations[ticker]["scores"/"radi"])を
    書くだけで追加の呼び出しはしない。取れていない項目は「－」"""
    v = (valuations or {}).get(ticker) or {}
    axes = v.get("scores") or {}
    radi = v.get("radi") or {}
    axes_cell = "－"
    if axes:
        labels = [("valuation", "割安度"), ("profitability", "稼ぐ力"), ("growth", "成長性"),
                  ("safety", "安全性"), ("shareholderReturn", "還元力"), ("moat", "事業独占力")]
        axes_cell = "/".join(f"{lb}{'－' if axes.get(k) is None else axes[k]}" for k, lb in labels)
    ideal_cell = "－"
    if radi.get("verdict"):
        alpha = radi.get("alphaPct")
        ideal_cell = f"{radi['verdict']}({alpha}%)" if alpha is not None else str(radi["verdict"])
    return [axes_cell, ideal_cell]

YEAR_BUCKETS = [("2023年", 2023, 2023), ("2024年", 2024, 2024), ("2025年以降", 2025, None)]
# 年別成績の対象。Ace×BEPは評価表への掲載のみ(売買判断・株数計算には影響しない)
YEARLY_SIGNAL_COLS = ("Ace_Start", "King_Start", "Ace_with_BEP_Start")


def build_yearly_results(portfolio_results):
    """{シグナル列: {期間名: 指標 or None}}。資金管理後の日次資産(portfolio_results[col]["equity"])から出す"""
    return {col: {name: sizing.period_metrics(portfolio_results[col]["equity"], y0, y1) for name, y0, y1 in YEAR_BUCKETS}
            for col in YEARLY_SIGNAL_COLS if col in portfolio_results}


ACE_BEP_NOTE = "Ace×BEPも点灯(回数少なめ29回)"


def sizing_cells(infos):
    """[推奨株数, 損切り損失額, 根拠・出どころ]。点灯シグナルが無い銘柄は株数のみ(直近終値・2ATR損切りで試算)。
    株数・損切り損失額は先頭のシグナルの分だけ。他のシグナルと一緒にAce×BEPも点灯しているときだけ、根拠の列に注記を足す"""
    if not infos:
        return ["－", "－", "シグナル非点灯(ファンダメンタルズ上位として掲載)"]
    pos = infos[0]["pos"]
    shares = "見送り" if pos["skip"] else pos["shares"]
    loss = "－" if pos["skip"] else -round(pos["loss"])
    reason = " / ".join(i["reason"] for i in infos)
    if len(infos) > 1 and any(i["label"] == "Ace×BEP" for i in infos):
        reason += f" / {ACE_BEP_NOTE}"
    return [shares, loss, reason + f"【出どころ】{infos[0]['source']}"]


def _drop_existing_rows(rows, existing_values):
    """rows のうち、タブにすでにある (日付, 銘柄名)(A列・B列、前後の空白は除く)と同じ組の行を除く。(残す行, 除いた行数) を返す"""
    seen = {(str(r[0]).strip(), str(r[1]).strip()) for r in existing_values if len(r) >= 2}
    kept = [r for r in rows if (str(r[0]).strip(), str(r[1]).strip()) not in seen]
    return kept, len(rows) - len(kept)


def _summary_row_exists(existing_values, today, market):
    """サマリーに同じ (日付=A列, 市場=F列) の行がすでにあるか(書き込む行は [日付, Ace, King, ポリグラフ, Ace×BEP, 市場])"""
    return any(len(r) >= 6 and r[0].strip() == str(today).strip() and r[5].strip() == str(market).strip()
               for r in existing_values)


def _append_daily_rows(ws, rows, is_new_sheet):
    """日次タブに rows を追記する。既存のタブでは、すでにある (日付, 銘柄名) の行は追記しない(再実行しても重複しない)。
    全行が重複なら append_rows を呼ばない。追記した行数を返す"""
    if rows and not is_new_sheet:
        try:
            existing = _sheets_call_with_retry(ws.get_values, "A:B")
        except Exception as e:
            print(f"⚠️ 既存行を読めなかったため全行追記します: {type(e).__name__}: {str(e)[:80]}")
        else:
            rows, dup_n = _drop_existing_rows(rows, existing)
            if dup_n:
                print(f"重複スキップ: {dup_n}行")
    if rows:
        _sheets_call_with_retry(ws.append_rows, rows, value_input_option="USER_ENTERED")
    return len(rows)


def _append_summary_row(ws_summary, row):
    """サマリーに row([日付, Ace, King, ポリグラフ, Ace×BEP, 市場])を追記する。同じ (日付, 市場) の行があれば追記しない。
    既存行を読めなかったときは、ログに出して追記する"""
    try:
        exists = _summary_row_exists(_sheets_call_with_retry(ws_summary.get_values, "A:F"), row[0], row[5])
    except Exception as e:
        print(f"⚠️ サマリーの既存行を読めなかったため追記します: {type(e).__name__}")
        exists = False
    if exists:
        print("サマリー重複スキップ")
    else:
        _sheets_call_with_retry(ws_summary.append_row, row)


# 日次タブ・サマリーのシート書き込みが例外で失敗したら True。他の出力・追跡を終えたあと、最後の _exit_if_output_failed でエラー終了する
_sheet_write_failed = False


def write_to_spreadsheet(today, top_tickers, ticker_name_map, valuations=None, commentaries=None, signal_sets=None, signal_infos=None):
    """監視銘柄の中からファンダメンタルズ評価が高い順に選んだ上位銘柄(通常30件)を、
    日付ごとのシートに書き込む。
    【2026/09 根本改革】以前はAce/King/Polygraph/BEPが点灯した銘柄"だけ"を並べていたため、
    ファンダメンタルズ列が点灯銘柄以外は空欄だらけになり、また行を選ぶ基準もテクニカル
    シグナル頼みだった。株おじさん式の「まずファンダメンタルズで良い会社を探し、その中で
    タイミングを見極める」という方針に合わせ、行の選定基準を「ファンダメンタルズ評価上位」
    に変更した。テクニカルシグナル(Ace/King等)は行を増やす基準ではなく、「本日のテクニカル」
    という1列の参考情報(タイミングの健康診断)として添えるだけにする。
    top_tickers: 表示する銘柄のティッカーのリスト(すでにファンダメンタルズ評価順)
    signal_sets: {"Ace": {ticker,...}, "King": {...}, "ポリグラフ": {...}, "Ace×BEP": {...}}
      (本日Ace/King等が点灯したticker集合。テクニカル状態列の表示用、参考情報)"""
    commentaries = commentaries or {}
    valuations = valuations or {}
    signal_sets = signal_sets or {}
    signal_infos = signal_infos or {}
    if DRY_RUN:
        print(f"🧪 [DRY_RUN] スプレッドシート書き込みスキップ(掲載予定{len(top_tickers)}銘柄)")
        for t in top_tickers:
            if any(i["label"] == "Ace×BEP" for i in signal_infos.get(t) or []):
                print(f"🧪 [DRY_RUN] Ace×BEP点灯の根拠列: {t} {sizing_cells(signal_infos[t])}")
        for t in top_tickers:
            print(f"🧪 [DRY_RUN] 6軸/理想株価: {t} {radi_record_cells(valuations, t)}")
        return
    try:
        creds_json = os.environ.get("GOOGLE_SHEETS_CREDENTIALS", "")
        spreadsheet_id = os.environ.get("SPREADSHEET_ID", "")
        if not creds_json or not spreadsheet_id:
            print("⚠️ スプレッドシート設定未完了")
            return
        creds = _load_sheets_credentials(creds_json, scopes=["https://www.googleapis.com/auth/spreadsheets"])
        gc = gspread.authorize(creds)
        sh = gc.open_by_key(spreadsheet_id)
        # --- 日付ごとに新しいシートを作成(見やすさ対策) ---
        sheet_name = today.replace("/", "-")  # 例: "2026/07/25" → "2026-07-25"
        try:
            ws = sh.worksheet(sheet_name)
            is_new_sheet = False
        except gspread.exceptions.WorksheetNotFound:
            # 最新の日付タブを日付タブの一番左(左端にまとめた日付以外のタブの直後)に入れる
            _idx = reorder_tabs.new_date_tab_index([w.title for w in sh.worksheets()])
            ws = sh.add_worksheet(title=sheet_name, rows=500, cols=10, index=_idx)
            is_new_sheet = True

        SHEET_HEADERS = ["日付", "銘柄名", "市場", "本日のテクニカル", "Evy式適正価格", "Evy式割安率%",
                         "株おじさん式理論株価", "株おじさん式割安率%", "株おじさん健全性", "指標の罠",
                         "解説", "チャート", "Yahoo!ファイナンス",
                         "推奨株数", "損切り損失額", "根拠・出どころ", "6軸スコア", "理想株価判定"]
        if is_new_sheet or ws.row_count == 0 or ws.cell(1, 1).value != "日付":
            _sheets_call_with_retry(ws.append_row, SHEET_HEADERS)
            # 見出し行を固定し、フィルタを設定
            try:
                ws.freeze(rows=1)
                ws.set_basic_filter()
            except Exception as e:
                print(f"⚠️ 見出し固定/フィルタ設定に失敗(処理は継続): {e}")
            # 列幅・折り返し・色分け・縞模様を一括設定(視認性向上)
            try:
                sheet_id = ws.id
                # 列インデックス(0始まり): 日付0 銘柄名1 市場2 本日のテクニカル3 Evy適正価格4 Evy割安率5
                #                          株おじさん理論株価6 株おじさん割安率7 株おじさん健全性8 指標の罠9 解説10 チャート11 Yahoo!ファイナンス12
                (COL_DATE, COL_NAME, COL_MARKET, COL_TECH, COL_EVY_PRICE, COL_EVY_PCT,
                 COL_KABU_PRICE, COL_KABU_PCT, COL_KABU_HEALTH, COL_TRAPS, COL_COMMENT, COL_CHART, COL_YAHOO,
                 COL_SHARES, COL_LOSS, COL_REASON, COL_AXES, COL_IDEAL) = range(18)
                requests = []

                # --- 列幅の個別指定(自動リサイズだと解説列が広がりすぎるため固定) ---
                col_widths = {
                    COL_DATE: 95, COL_NAME: 160, COL_MARKET: 90, COL_TECH: 130,
                    COL_EVY_PRICE: 110, COL_EVY_PCT: 110,
                    COL_KABU_PRICE: 130, COL_KABU_PCT: 130, COL_KABU_HEALTH: 130,
                    COL_TRAPS: 250,
                    COL_COMMENT: 340, COL_CHART: 110, COL_YAHOO: 110,
                    COL_SHARES: 110, COL_LOSS: 110, COL_REASON: 420,
                    COL_AXES: 330, COL_IDEAL: 130,
                }
                for col_idx, width in col_widths.items():
                    requests.append({
                        "updateDimensionProperties": {
                            "range": {"sheetId": sheet_id, "dimension": "COLUMNS", "startIndex": col_idx, "endIndex": col_idx + 1},
                            "properties": {"pixelSize": width},
                            "fields": "pixelSize",
                        }
                    })

                # --- 解説列はテキスト折り返し+上揃え、行の高さも自動調整 ---
                requests.append({
                    "repeatCell": {
                        "range": {"sheetId": sheet_id, "startColumnIndex": COL_COMMENT, "endColumnIndex": COL_COMMENT + 1},
                        "cell": {"userEnteredFormat": {"wrapStrategy": "WRAP", "verticalAlignment": "TOP"}},
                        "fields": "userEnteredFormat.wrapStrategy,userEnteredFormat.verticalAlignment",
                    }
                })

                # --- 見出し行を太字+背景色で強調 ---
                requests.append({
                    "repeatCell": {
                        "range": {"sheetId": sheet_id, "startRowIndex": 0, "endRowIndex": 1},
                        "cell": {"userEnteredFormat": {
                            "textFormat": {"bold": True},
                            "backgroundColor": {"red": 0.85, "green": 0.89, "blue": 0.96},
                        }},
                        "fields": "userEnteredFormat.textFormat.bold,userEnteredFormat.backgroundColor",
                    }
                })

                # --- 縞模様(1行おきの背景色)でデータ行を見やすく ---
                requests.append({
                    "addBanding": {
                        "bandedRange": {
                            "range": {"sheetId": sheet_id, "startRowIndex": 1, "startColumnIndex": 0, "endColumnIndex": len(SHEET_HEADERS)},
                            "rowProperties": {
                                "headerColor": {"red": 0.85, "green": 0.89, "blue": 0.96},
                                "firstBandColor": {"red": 1, "green": 1, "blue": 1},
                                "secondBandColor": {"red": 0.96, "green": 0.96, "blue": 0.96},
                            },
                        }
                    }
                })

                # --- 条件付き書式: Evy式割安率%列(数値の正負で色分け) ---
                evy_pct_range = {"sheetId": sheet_id, "startRowIndex": 1, "startColumnIndex": COL_EVY_PCT, "endColumnIndex": COL_EVY_PCT + 1}
                for condition_type, threshold, color in [
                    ("NUMBER_GREATER_THAN_EQ", 20, {"red": 0.85, "green": 0.94, "blue": 0.85}),
                    ("NUMBER_LESS", -10, {"red": 0.98, "green": 0.85, "blue": 0.85}),
                ]:
                    requests.append({
                        "addConditionalFormatRule": {
                            "rule": {
                                "ranges": [evy_pct_range],
                                "booleanRule": {
                                    "condition": {"type": condition_type, "values": [{"userEnteredValue": str(threshold)}]},
                                    "format": {"backgroundColor": color},
                                },
                            },
                            "index": 0,
                        }
                    })

                # --- 条件付き書式: 株おじさん式割安率%列(数値の正負で色分け) ---
                kabu_pct_range = {"sheetId": sheet_id, "startRowIndex": 1, "startColumnIndex": COL_KABU_PCT, "endColumnIndex": COL_KABU_PCT + 1}
                for condition_type, threshold, color in [
                    ("NUMBER_GREATER_THAN_EQ", 20, {"red": 0.85, "green": 0.94, "blue": 0.85}),
                    ("NUMBER_LESS", -10, {"red": 0.98, "green": 0.85, "blue": 0.85}),
                ]:
                    requests.append({
                        "addConditionalFormatRule": {
                            "rule": {
                                "ranges": [kabu_pct_range],
                                "booleanRule": {
                                    "condition": {"type": condition_type, "values": [{"userEnteredValue": str(threshold)}]},
                                    "format": {"backgroundColor": color},
                                },
                            },
                            "index": 0,
                        }
                    })

                # --- 条件付き書式: 株おじさん健全性列(テキストに応じて色分け) ---
                kabu_health_range = {"sheetId": sheet_id, "startRowIndex": 1, "startColumnIndex": COL_KABU_HEALTH, "endColumnIndex": COL_KABU_HEALTH + 1}
                for keyword, color in [
                    ("健全", {"red": 0.85, "green": 0.94, "blue": 0.85}),
                    ("注意", {"red": 0.98, "green": 0.85, "blue": 0.85}),
                ]:
                    requests.append({
                        "addConditionalFormatRule": {
                            "rule": {
                                "ranges": [kabu_health_range],
                                "booleanRule": {
                                    "condition": {"type": "TEXT_CONTAINS", "values": [{"userEnteredValue": keyword}]},
                                    "format": {"backgroundColor": color},
                                },
                            },
                            "index": 0,
                        }
                    })

                _sheets_call_with_retry(sh.batch_update, {"requests": requests})
            except Exception as e:
                print(f"⚠️ シート装飾設定に失敗(処理は継続): {e}")

        def _chart_link(ticker):
            return f'=HYPERLINK("{chart_url(ticker)}", "チャートを見る")'

        def _yahoo_link(ticker):
            return f'=HYPERLINK("{yahoo_finance_url(ticker)}", "Yahoo!ファイナンス")'

        def _valuation_cells(ticker):
            """バリュエーション列の値を返す: [Evy式適正価格, Evy式割安率%,
            株おじさん式理論株価, 株おじさん式割安率%, 株おじさん健全性, 指標の罠]
            データが無い項目は空文字ではなく「－」で埋め、シート上の見た目を統一する"""
            v = valuations.get(ticker)
            if not v:
                return ["－", "－", "－", "－", "－", "－"]
            evy = v.get("evy") or {}
            kabuojisan = v.get("kabuojisan") or {}
            kabu_health = v.get("kabuHealth") or {}
            evy_price = evy.get("fairPrice", "－")
            evy_discount = evy.get("discountPct", "－")
            kabu_price = kabuojisan.get("targetPrice", "－")
            kabu_discount = kabuojisan.get("discountPct", "－")
            kabu_health_label = "－"
            if kabu_health.get("label") is not None:
                kabu_health_label = f"{kabu_health['label']}({kabu_health['passed']}/{kabu_health['total']})"
            # 指標の罠チェック
            trap_info = v.get("traps") or {}
            trap_warnings = trap_info.get("warnings") or []
            trap_cell = " / ".join(trap_warnings) if trap_warnings else "－"
            return [evy_price, evy_discount, kabu_price, kabu_discount, kabu_health_label, trap_cell]

        def _comment_cell(ticker):
            return commentaries.get(ticker) or "－"

        def _sizing_cells(ticker):
            return sizing_cells(signal_infos.get(ticker) or [])

        def _technical_tag(ticker):
            hit = [label for label, s in signal_sets.items() if ticker in s]
            return "/".join(hit) if hit else "－"

        rows_to_write = []
        for ticker in top_tickers:
            name = ticker_name_map.get(ticker, ticker).replace("・", "")
            rows_to_write.append(
                [today, name, get_market_label(ticker), _technical_tag(ticker)]
                + _valuation_cells(ticker)
                + [_comment_cell(ticker), _chart_link(ticker), _yahoo_link(ticker)]
                + _sizing_cells(ticker)
                + radi_record_cells(valuations, ticker)
            )
        _append_daily_rows(ws, rows_to_write, is_new_sheet)

        try:
            ws_summary = sh.worksheet("サマリー")
        except gspread.exceptions.WorksheetNotFound:
            ws_summary = sh.add_worksheet(title="サマリー", rows=1000, cols=10)
            _sheets_call_with_retry(ws_summary.append_row, ["日付", "Ace銘柄数", "King銘柄数", "ポリグラフ銘柄数", "Ace×BEP銘柄数", "市場"])
        _ace_n = len(signal_sets.get("Ace", set()))
        _king_n = len(signal_sets.get("King", set()))
        _poly_n = len(signal_sets.get("ポリグラフ", set()))
        _bep_n = len(signal_sets.get("Ace×BEP", set()))
        _append_summary_row(ws_summary, [today, _ace_n, _king_n, _poly_n, _bep_n, MARKET])

        print(f"✅ スプレッドシート書き込み完了({len(rows_to_write)}銘柄)")
    except Exception as e:
        print(f"❌ スプレッドシート書き込み失敗: {e}")
        global _sheet_write_failed
        _sheet_write_failed = True

# ============================================================
# シグナル的中率トラッキング(「追跡」シート)
# ============================================================
TRACKING_HEADERS = [
    "銘柄名", "ティッカー", "種別", "市場", "点灯日", "点灯日終値",
    "ラジ株判定", "Evy式割安率%",
    "ステータス", "判定日", "判定時終値", "騰落率%", "的中",
    "推奨株数", "損切り損失額", "根拠・出どころ",  # 後ろに足す(判定結果の書き込み位置=9〜13列目を動かさないため)
    "1306との差pt",  # 2026-12-20 追加: 同じ点灯日→判定日の1306(TOPIX連動ETF)の騰落率を引いた差。参考で、的中の判定は変えない
]
# 「1306との差pt」の比較先(日本株だけ。米国株は空欄のまま)
TRACKING_BENCH = {"JP": "1306.T"}
TRACKING_SIGNAL_COLUMNS = {
    "Ace_Start": "Ace",
    "King_Start": "King",
    "Polygraph_Start": "ポリグラフ",
    "Ace_with_BEP_Start": "Ace×BEP",
}
TRACKING_HOLD_DAYS = 10
# 新規登録で各銘柄の直近何行(営業日)まで遡って点灯を拾うか。実行が失敗した日の点灯分を後から拾うための余裕
TRACKING_LOOKBACK_DAYS = 5
# 追跡処理が例外で失敗したら True。日次の他の出力を終えたあと __main__ の最後で見て、エラー終了する
_tracking_failed = False

def _exit_if_output_failed():
    """追跡・日次タブ/サマリーの書き込みのどちらかが失敗していたら、::error:: に原因を書いて終了コード1で終わる(成功なら何もしない)"""
    if _tracking_failed:
        print("::error::シグナル的中率トラッキングが失敗しました")
    if _sheet_write_failed:
        print("::error::スプレッドシート書き込み(日次タブ・サマリー)が失敗しました")
    if _tracking_failed or _sheet_write_failed:
        sys.exit(1)

TRACKING_HIT_THRESHOLD_PCT = 2.0
# 追跡処理がレコードから読む列名(_tracking_resolve_pending_signals と existing_keys で使うもの)。
# 見出し行に空欄の列があっても get_all_records が止まらないよう、これだけを expected_headers に渡す
TRACKING_REQUIRED_HEADERS = ["ティッカー", "種別", "点灯日", "点灯日終値", "ステータス"]

def _tracking_get_records(ws):
    """「追跡」シートのレコードを読む。見出し行に TRACKING_REQUIRED_HEADERS が揃っていなければ、不足を示して止まる"""
    header_row = _sheets_call_with_retry(ws.row_values, 1)
    missing = [h for h in TRACKING_REQUIRED_HEADERS if h not in header_row]
    if missing:
        raise RuntimeError(f"「追跡」シートの見出し行に必要な列がありません: {missing}(見出し行: {header_row})")
    return _sheets_call_with_retry(ws.get_all_records, expected_headers=TRACKING_REQUIRED_HEADERS)

# ---- 追跡用の価格取得(シグナル判定用の combined_df とは別。判定の終値の取得だけに使う) ----
TRACKING_PRICE_CHUNK_SIZE = 50
TRACKING_PRICE_CHUNK_WAIT_SEC = 1.0
# 10営業日は最短でも暦14日。これより新しい点灯日の行は判定対象にならないので価格を取らない
TRACKING_MIN_CALENDAR_DAYS = 14

def _tracking_market_of(ticker):
    return "JP" if str(ticker).endswith(".T") else "US"

def _tracking_pending_tickers(records, market, known=(), today=None):
    """価格を追加で取る必要がある「追跡中」のティッカーと、その最古の点灯日を返す({ticker: Timestamp})。
    known(combined_dfに既にある銘柄)・別市場・10営業日が未経過になり得る点灯日は除く"""
    today = pd.Timestamp.today().normalize() if today is None else pd.Timestamp(today)
    cutoff = today - pd.Timedelta(days=TRACKING_MIN_CALENDAR_DAYS)
    earliest = {}
    for rec in records:
        if rec.get("ステータス") != "追跡中":
            continue
        ticker = rec.get("ティッカー")
        if not ticker or ticker in known or _tracking_market_of(ticker) != market:
            continue
        try:
            lit_date = pd.to_datetime(rec.get("点灯日"), format="%Y/%m/%d")
        except (TypeError, ValueError):
            continue
        if pd.isna(lit_date) or lit_date > cutoff:
            continue
        earliest[ticker] = min(earliest.get(ticker, lit_date), lit_date)
    return earliest

def _tracking_close_series(df, ticker):
    """yf.download の戻り値から終値の列を取り出す(重複日付は最後を残し、欠損は除く)。取れなければ None"""
    if df is None or len(df) == 0:
        return None
    sub = df
    if isinstance(df.columns, pd.MultiIndex):
        if ticker in df.columns.get_level_values(0):
            sub = df[ticker]
        else:
            sub = df.copy()
            sub.columns = df.columns.get_level_values(0)
    if "Close" not in sub.columns:
        return None
    close = sub["Close"]
    if isinstance(close, pd.DataFrame):
        close = close.iloc[:, 0]
    close = close[~close.index.duplicated(keep="last")].sort_index().dropna()
    return close if len(close) else None

def fetch_tracking_prices(tickers, start, end=None, chunk_size=None, downloader=None, sleep=None):
    """追跡の判定に使う終値だけを取得する。戻り値: ({ticker: 終値のSeries}, 取れなかったtickerのlist)。
    chunk_size 銘柄ずつ yf.download でまとめ取得し、チャンクが失敗したら(または一部が空なら)1銘柄ずつ取り直す。
    それでも取れない銘柄は警告を出して飛ばす(例外は投げない)"""
    chunk_size = chunk_size or TRACKING_PRICE_CHUNK_SIZE
    downloader = downloader or yf.download
    sleep = sleep or time.sleep
    prices, failed = {}, []
    tickers = list(tickers)
    for i in range(0, len(tickers), chunk_size):
        chunk = tickers[i:i + chunk_size]
        if i:
            sleep(TRACKING_PRICE_CHUNK_WAIT_SEC)
        try:
            df = downloader(chunk, start=start, end=end, auto_adjust=True, progress=False,
                            group_by="ticker", threads=True)
        except Exception as e:
            print(f"⚠️ 追跡用の価格まとめ取得に失敗({type(e).__name__}) → {len(chunk)}銘柄を1銘柄ずつ取り直します")
            df = None
        for t in chunk:
            close = _tracking_close_series(df, t) if df is not None else None
            if close is None:
                try:
                    close = _tracking_close_series(
                        downloader(t, start=start, end=end, auto_adjust=True, progress=False), t)
                except Exception:
                    close = None
            if close is None:
                failed.append(t)
            else:
                prices[t] = close
    if failed:
        print(f"⚠️ 追跡用の価格を取得できなかった銘柄 {len(failed)}件(判定を見送ります): {failed[:10]}{'...' if len(failed) > 10 else ''}")
    return prices, failed

def run_date():
    """この実行が対象とする日。GitHub Actions の起動が遅れても予定日のまま記録できるよう、
    ワークフローが渡す FUJIKO_RUN_DATE(YYYY-MM-DD)を優先する。無ければ実行した日"""
    value = os.environ.get("FUJIKO_RUN_DATE", "").strip()
    return date.fromisoformat(value) if value else date.today()

def _tracking_fetch_missing_prices(records, known_tickers, market, today=None, fetcher=None):
    """combined_df に無い「追跡中」の銘柄の価格を追加で取る。失敗しても空dictを返す(他の判定は続ける)"""
    try:
        earliest = _tracking_pending_tickers(records, market, known=known_tickers, today=today)
        if not earliest:
            return {}
        start = (min(earliest.values()) - pd.Timedelta(days=7)).strftime("%Y-%m-%d")
        end = (pd.Timestamp(run_date() if today is None else today) + pd.Timedelta(days=1)).strftime("%Y-%m-%d")
        prices, failed = (fetcher or fetch_tracking_prices)(sorted(earliest), start, end)
        print(f"📈 追跡用の価格を追加取得: {len(prices)}銘柄(取得失敗{len(failed)}件)")
        return prices
    except Exception as e:
        print(f"⚠️ 追跡用の価格の追加取得に失敗(監視銘柄分の判定は続けます): {type(e).__name__}: {e}")
        return {}

def _tracking_fetch_bench(records, market, today=None, fetcher=None):
    """「1306との差pt」用に比較先の終値を取る。対象が無い・取れないときは None(判定は続ける)"""
    ticker = TRACKING_BENCH.get(market)
    if not ticker:
        return None
    try:
        earliest = _tracking_pending_tickers(records, market, today=today)
        if not earliest:
            return None
        start = (min(earliest.values()) - pd.Timedelta(days=7)).strftime("%Y-%m-%d")
        end = (pd.Timestamp(run_date() if today is None else today) + pd.Timedelta(days=1)).strftime("%Y-%m-%d")
        prices, _ = (fetcher or fetch_tracking_prices)([ticker], start, end)
        return prices.get(ticker)
    except Exception as e:
        print(f"⚠️ 1306の価格の取得に失敗(「1306との差pt」は空欄のまま、判定は続けます): {type(e).__name__}: {e}")
        return None

def _tracking_register_new_signals(ws, combined_df, ticker_name_map, existing_keys, valuations=None):
    """直近 TRACKING_LOOKBACK_DAYS 行の点灯シグナルを「追跡」シートに新規登録する(古い順)。
    戻り値: (新規登録件数, うち過去日分の件数)。過去日の行には登録時点のバリュエーションを付けない"""
    valuations = valuations or {}
    new_rows = []
    past_count = 0
    for ticker, df in combined_df.groupby("Ticker"):
        if df.empty:
            continue
        last_pos = len(df) - 1
        for pos_i in range(max(0, len(df) - TRACKING_LOOKBACK_DAYS), len(df)):
            row = df.iloc[pos_i]
            is_latest = pos_i == last_pos
            lit_date_str = df.index[pos_i].strftime("%Y/%m/%d")
            close_price = row.get("Close")
            if pd.isna(close_price):
                continue
            for col, label in TRACKING_SIGNAL_COLUMNS.items():
                if col not in df.columns or not bool(row.get(col, False)):
                    continue
                key = (ticker, label, lit_date_str)
                if key in existing_keys:
                    continue
                # バリュエーション情報は最新行のみ(今日の値を過去日に付けると誤解を招くため)
                v = valuations.get(ticker, {}) if is_latest else {}
                radi = v.get("radi") or {}
                evy = v.get("evy") or {}
                radi_label = radi.get("verdict", "")
                evy_discount = evy.get("discountPct", "")
                info = sizing.build_signal_info(label, row, FUJIKO_CAPITAL)
                pos = info["pos"]
                new_rows.append([
                    ticker_name_map.get(ticker, ticker),
                    ticker,
                    label,
                    get_market_label(ticker),
                    lit_date_str,
                    round(float(close_price), 2),
                    radi_label,
                    evy_discount,
                    "追跡中", "", "", "", "",
                    "見送り" if pos["skip"] else pos["shares"],
                    "－" if pos["skip"] else -round(pos["loss"]),
                    f"{info['reason']}【出どころ】{info['source']}",
                    "",  # 1306との差pt(判定時に書く)
                ])
                existing_keys.add(key)
                if not is_latest:
                    past_count += 1
    if new_rows:
        _sheets_call_with_retry(ws.append_rows, new_rows, value_input_option="RAW")
    return len(new_rows), past_count

def _tracking_resolve_pending_signals(ws, combined_df, records, extra_prices=None, dry_run=False, stats=None, bench=None):
    """10営業日経過した「追跡中」行の的中判定を確定する。
    終値は extra_prices({ticker: 終値のSeries})にあればそれを、無ければ combined_df を使う。
    騰落率は点灯日も判定日も同じ系列(分割・配当の調整後)の終値で計算する。シートの「点灯日終値」は登録時点の値で、
    その後に分割があると系列と食い違うため計算には使わない
    dry_run=True ならシートに書かない。stats(dict)を渡すと、読み飛ばした理由ごとの件数を数える。
    bench(1306の終値のSeries)を渡すと、同じ点灯日→判定日の1306の騰落率を引いた差を17列目に書く(参考。的中の判定は変えない)。
    どちらかの日の1306の終値が無ければ書かない"""
    extra_prices = extra_prices or {}
    stats = {} if stats is None else stats

    def _skip(reason):
        stats[reason] = stats.get(reason, 0) + 1

    cells_to_update = []
    resolved_count = 0
    hit_count = 0
    for i, rec in enumerate(records):
        if rec.get("ステータス") != "追跡中":
            continue
        row_num = i + 2  # ヘッダー行の次から
        ticker = rec.get("ティッカー")
        lit_date_str = rec.get("点灯日")
        lit_close = rec.get("点灯日終値")
        if not ticker or not lit_date_str or lit_close in ("", None):
            _skip("行の値が不足")
            continue
        try:
            float(lit_close)
        except (TypeError, ValueError):
            _skip("行の値が不足")
            continue

        if ticker in extra_prices:
            closes = extra_prices[ticker]
        else:
            ticker_df = combined_df[combined_df["Ticker"] == ticker].sort_index()
            closes = None if ticker_df.empty else ticker_df["Close"]
        if closes is None or len(closes) == 0:
            _skip("価格データなし")
            continue
        try:
            lit_date = pd.to_datetime(lit_date_str, format="%Y/%m/%d")
            pos = closes.index.get_loc(lit_date)
        except KeyError:
            _skip("点灯日が価格データにない")
            continue
        if isinstance(pos, (slice, np.ndarray)):
            _skip("重複日付")
            continue  # 重複日付など異常系はスキップ

        target_pos = pos + TRACKING_HOLD_DAYS
        if target_pos >= len(closes):
            _skip("10営業日が未経過")
            continue  # まだ規定営業日数を経過していない

        base_close = closes.iloc[pos]
        if pd.isna(base_close):
            _skip("点灯日の終値が欠損")
            continue
        judge_close = closes.iloc[target_pos]
        if pd.isna(judge_close):
            _skip("判定日の終値が欠損")
            continue
        judge_date_str = closes.index[target_pos].strftime("%Y/%m/%d")
        pct_change = (judge_close - base_close) / base_close * 100
        is_hit = pct_change >= TRACKING_HIT_THRESHOLD_PCT

        resolved_count += 1
        if is_hit:
            hit_count += 1

        values = ["完了", judge_date_str, round(float(judge_close), 2),
                  round(float(pct_change), 2), "的中" if is_hit else "不的中"]
        for col_offset, value in enumerate(values):
            cells_to_update.append(gspread.Cell(row=row_num, col=9 + col_offset, value=value))
        if bench is not None:
            judge_ts = closes.index[target_pos]
            try:
                b0, b1 = bench.loc[lit_date], bench.loc[judge_ts]
            except KeyError:
                b0 = b1 = None
            if b0 is not None and not isinstance(b0, pd.Series) and not isinstance(b1, pd.Series) \
                    and pd.notna(b0) and pd.notna(b1) and b0:
                diff = float(pct_change) - (float(b1) - float(b0)) / float(b0) * 100
                cells_to_update.append(gspread.Cell(row=row_num, col=TRACKING_HEADERS.index("1306との差pt") + 1,
                                                    value=round(diff, 2)))

    if cells_to_update and not dry_run:
        _sheets_call_with_retry(ws.update_cells, cells_to_update, value_input_option="RAW")
    return resolved_count, hit_count

def run_signal_tracking(combined_df, ticker_name_map, valuations=None):
    """当日点灯シグナルの「追跡」シートへの新規登録と、10営業日経過分の的中判定確定を行う。
    戻り値: (新規登録件数, 判定確定件数, 的中件数)。スプレッドシート設定が無い場合はNone"""
    if DRY_RUN:
        print("🧪 [DRY_RUN] シグナル的中率トラッキング(追跡シート書き込み)をスキップ")
        return None
    creds_json = os.environ.get("GOOGLE_SHEETS_CREDENTIALS", "")
    spreadsheet_id = os.environ.get("SPREADSHEET_ID", "")
    if not creds_json or not spreadsheet_id:
        print("⚠️ スプレッドシート設定未完了 → シグナル的中率トラッキングをスキップ")
        return None
    try:
        creds = _load_sheets_credentials(creds_json, scopes=["https://www.googleapis.com/auth/spreadsheets"])
        gc = gspread.authorize(creds)
        sh = gc.open_by_key(spreadsheet_id)

        try:
            ws = sh.worksheet("追跡")
            is_new_sheet = False
        except gspread.exceptions.WorksheetNotFound:
            ws = sh.add_worksheet(title="追跡", rows=2000, cols=len(TRACKING_HEADERS))
            is_new_sheet = True

        if is_new_sheet or ws.row_count == 0 or ws.cell(1, 1).value != "銘柄名":
            _sheets_call_with_retry(ws.append_row, TRACKING_HEADERS)
            try:
                ws.freeze(rows=1)
                ws.set_basic_filter()
                ws.columns_auto_resize(0, len(TRACKING_HEADERS) - 1)
            except Exception as e:
                print(f"⚠️ 追跡シート書式設定に失敗(処理は継続): {e}")

        elif ws.col_count < len(TRACKING_HEADERS) or ws.cell(1, len(TRACKING_HEADERS)).value != TRACKING_HEADERS[-1]:
            # 既存の追跡シートに、後から足した列(推奨株数など)の見出しを補う
            try:
                if ws.col_count < len(TRACKING_HEADERS):
                    ws.add_cols(len(TRACKING_HEADERS) - ws.col_count)
                ws.update(range_name="N1:Q1", values=[TRACKING_HEADERS[13:]])
            except Exception as e:
                print(f"⚠️ 追跡シートの見出し追加に失敗(処理は継続): {e}")

        existing_records = _tracking_get_records(ws)
        existing_keys = {(r["ティッカー"], r["種別"], r["点灯日"]) for r in existing_records}

        new_count, past_count = _tracking_register_new_signals(ws, combined_df, ticker_name_map, existing_keys, valuations)

        records = _tracking_get_records(ws) if new_count else existing_records
        extra_prices = _tracking_fetch_missing_prices(records, set(combined_df["Ticker"].unique()), MARKET)
        bench = _tracking_fetch_bench(records, MARKET)
        resolved_count, hit_count = _tracking_resolve_pending_signals(ws, combined_df, records, extra_prices=extra_prices,
                                                                      bench=bench)

        print(f"✅ シグナル的中率トラッキング: 新規登録{new_count}件 / 判定確定{resolved_count}件 / 的中{hit_count}件(うち過去日{past_count}件)")
        return new_count, resolved_count, hit_count
    except Exception as e:
        print(f"❌ シグナル的中率トラッキング失敗: {type(e).__name__}: {e}")
        global _tracking_failed
        _tracking_failed = True
        return None

def run_tracking_dryrun(market=None):
    """TRACKING_DRYRUN=1 用。読み取り専用でシートを読み、追跡用の価格を取得して、
    判定される予定の件数・的中数・読み飛ばしの内訳だけを表示する(シートには一切書かない)"""
    market = market or MARKET
    creds_json = os.environ.get("GOOGLE_SHEETS_CREDENTIALS", "")
    spreadsheet_id = os.environ.get("SPREADSHEET_ID", "")
    if not creds_json or not spreadsheet_id:
        print("⚠️ スプレッドシート設定未完了 → dry-runを中止します")
        return None
    creds = _load_sheets_credentials(creds_json, scopes=["https://www.googleapis.com/auth/spreadsheets.readonly"])
    sh = gspread.authorize(creds).open_by_key(spreadsheet_id)
    records = _tracking_get_records(sh.worksheet("追跡"))
    watch = {f"{str(r.get('銘柄コード', '')).strip()}.T" for r in sh.worksheet("監視銘柄").get_all_records()
             if str(r.get("銘柄コード", "")).strip()}
    pending = [r for r in records if r.get("ステータス") == "追跡中"]
    mine = [r for r in pending if _tracking_market_of(r.get("ティッカー", "")) == market]
    print(f"🧪 [TRACKING_DRYRUN] 追跡中{len(pending)}行(うち{market}市場{len(mine)}行)")
    earliest = _tracking_pending_tickers(records, market)
    prices = _tracking_fetch_missing_prices(records, set(), market)
    empty = pd.DataFrame({"Ticker": [], "Close": []})
    for label, px in (("新方式(追跡中の全銘柄の価格を取得)", prices),
                      ("現行方式(監視銘柄の価格だけ)", {t: s for t, s in prices.items() if t in watch})):
        stats = {}
        resolved, hit = _tracking_resolve_pending_signals(None, empty, mine, extra_prices=px, dry_run=True, stats=stats)
        print(f"🧪 {label}: 判定される予定 {resolved}件 / 的中 {hit}件 / 読み飛ばし {stats}")
    print(f"🧪 価格を取る銘柄 {len(earliest)}件 / 取得できた銘柄 {len(prices)}件 / シートへの書き込みは行っていません")
    return prices

# ============================================================
# J-Quants APIで全上場銘柄コードを取得
# ============================================================
MARKET_SEGMENT_MAP = {}

def get_market_label(ticker):
    if MARKET == "US":
        return "US"
    return MARKET_SEGMENT_MAP.get(ticker, "JP")

def get_all_tickers(ticker_name_map):
    global MARKET_SEGMENT_MAP
    try:
        api_key = os.environ.get("JQUANTS_API_KEY", "")
        if not api_key:
            print("⚠️ JQUANTS_API_KEY未設定 → 131銘柄リストを使用")
            return list(ticker_name_map.keys()), ticker_name_map
        cli = jquantsapi.ClientV2(api_key=api_key)
        df_list = cli.get_list()
        df_stocks = df_list[df_list['S33'] != '9999'].copy()
        print(f"🔍 J-Quants列名一覧(市場区分列の特定用): {list(df_stocks.columns)}")
        tickers = [str(code)[:-1] + ".T" for code in df_stocks['Code'].astype(str)]
        names = df_stocks['CoName'].tolist()
        name_map = dict(zip(tickers, names))
        TSE_MARKET_CODE_NAMES = {
            "111": "プライム", "112": "スタンダード", "113": "グロース",
            "0111": "プライム", "0112": "スタンダード", "0113": "グロース",
            "0105": "その他", "0106": "その他", "0107": "その他",
            "0109": "その他", "0110": "その他",
        }
        for col in ["MarketCodeName", "MarketCode", "Market", "MarketName", "Mkt", "MktName", "S19", "S19Name"]:
            if col in df_stocks.columns:
                raw_values = df_stocks[col].astype(str).tolist()
                converted = [TSE_MARKET_CODE_NAMES.get(v, v) for v in raw_values]
                MARKET_SEGMENT_MAP = dict(zip(tickers, converted))
                break
        print(f"✅ J-Quants: {len(tickers)}銘柄取得成功(ETF除外済)")
        return tickers, name_map
    except Exception as e:
        print(f"⚠️ J-Quants取得失敗({e}) → 131銘柄リストを使用")
        return list(ticker_name_map.keys()), ticker_name_map

# ============================================================
# 監視銘柄リスト読み込み(Stage A: build_watchlist.pyが四半期で構築)
# ============================================================
# 株おじさんの銘柄選定手法に沿い、フジコ(Ace/King/Polygraph/BEP)は「タイミング計測ツール」
# として、事前にファンダメンタル・長期トレンド・流動性で選別された監視銘柄リストにのみ
# 適用する。「監視銘柄」タブが存在しない/空の場合は、リスト未構築とみなし全銘柄を対象に
# フォールバックする(日次運用を止めないため)。
def get_watchlist_tickers():
    """スプレッドシートの「監視銘柄」タブから銘柄コード一覧を取得し、
    ".T"付きティッカーのsetを返す。取得できない場合は空setを返す(呼び出し元でフォールバック判断)。"""
    try:
        creds_json = os.environ.get("GOOGLE_SHEETS_CREDENTIALS", "")
        spreadsheet_id = os.environ.get("SPREADSHEET_ID", "")
        if not creds_json or not spreadsheet_id:
            print("⚠️ スプレッドシート設定未完了 → 監視銘柄リストを取得できません")
            return set()
        creds = _load_sheets_credentials(creds_json, scopes=["https://www.googleapis.com/auth/spreadsheets"])
        gc = gspread.authorize(creds)
        sh = gc.open_by_key(spreadsheet_id)
        try:
            ws = sh.worksheet("監視銘柄")
        except gspread.exceptions.WorksheetNotFound:
            print("⚠️ 「監視銘柄」タブが見つかりません(build_watchlist.py未実行) → 全銘柄を対象にフォールバックします")
            return set()
        records = ws.get_all_records()
        tickers = set()
        for rec in records:
            code = str(rec.get("銘柄コード", "")).strip()
            if code:
                tickers.add(f"{code}.T")
        return tickers
    except Exception as e:
        print(f"⚠️ 監視銘柄リスト取得失敗({e}) → 全銘柄を対象にフォールバックします")
        return set()

# ============================================================
# 関数定義
# ============================================================
def detect_bullish_ep(df, lookback=10):
    prev_close  = df["Close"].shift(1)
    prev_open   = df["Open"].shift(1)
    prev_close2 = df["Close"].shift(2)
    prev_high   = df["High"].shift(1)
    prev_volume = df["Volume"].shift(1)
    rolling_low   = df["Low"].rolling(lookback).min()
    rolling_high  = df["High"].rolling(lookback).max()
    rolling_range = (rolling_high - rolling_low).replace(0, np.nan)
    df["BEP_bullish"] = (
        (prev_close < prev_close2) &
        (df["Open"] <= prev_close) & (df["Close"] > prev_open) &
        (df["Close"] > prev_high) &
        (df["Volume"] > prev_volume) &
        ((df["Low"] - rolling_low) <= rolling_range * 0.3)
    ).fillna(False)
    return df

def calculate_rsi(close, period=14):
    delta = close.diff()
    gain = delta.clip(lower=0)
    loss = -delta.clip(upper=0)
    avg_gain = gain.ewm(alpha=1 / period, adjust=False).mean()
    avg_loss = loss.ewm(alpha=1 / period, adjust=False).mean()
    rs = avg_gain / avg_loss.replace(0, np.nan)
    rsi = 100 - (100 / (1 + rs))
    return rsi.fillna(50)

def calculate_macd(close, fast=12, slow=26, signal=9):
    ema_fast = close.ewm(span=fast, adjust=False).mean()
    ema_slow = close.ewm(span=slow, adjust=False).mean()
    macd_line = ema_fast - ema_slow
    signal_line = macd_line.ewm(span=signal, adjust=False).mean()
    hist = macd_line - signal_line
    return macd_line, signal_line, hist

def calculate_base_indicators(df_stock):
    df = df_stock.copy()
    if isinstance(df.columns, pd.MultiIndex):
        df.columns = df.columns.get_level_values(0)
    df["MA50"]  = df["Close"].rolling(50).mean()
    df["MA150"] = df["Close"].rolling(150).mean()
    df["MA200"] = df["Close"].rolling(200).mean()
    df["MA200_is_rising"] = df["MA200"].diff(20) > 0
    df["MA50_is_rising"]  = df["MA50"].diff(1) > 0
    df["High52"] = df["High"].rolling(250).max()
    df["Low52"]  = df["Low"].rolling(250).min()
    df["VolMA20"]   = df["Volume"].rolling(20).mean()
    df["VolumeVCP"] = (df["Volume"] - df["VolMA20"]) / df["VolMA20"]
    prev_close = df["Close"].shift(1)
    tr = pd.concat([
        df["High"] - df["Low"],
        (df["High"] - prev_close).abs(),
        (df["Low"] - prev_close).abs(),
    ], axis=1).max(axis=1)
    df["ATR14"] = tr.rolling(14).mean()

    df["RSI14"] = calculate_rsi(df["Close"], period=14)
    df["MACD"], df["MACD_Signal"], df["MACD_Hist"] = calculate_macd(df["Close"])

    df["Trend"] = "➡️中立"
    df.loc[(df["MACD"] > df["MACD_Signal"]) & (df["RSI14"] > 50), "Trend"] = "📈上昇"
    df.loc[(df["MACD"] < df["MACD_Signal"]) & (df["RSI14"] < 50), "Trend"] = "📉下降"

    df = detect_bullish_ep(df)
    return df

def get_trend(df):
    if df is None or df.empty or "Trend" not in df.columns:
        return "➡️中立"
    val = df["Trend"].iloc[-1]
    return val if pd.notna(val) else "➡️中立"

def calc_cross_sectional_rsr(combined_df, bench_close, perf_period=63):
    combined_df = combined_df.copy()
    perf_list = []
    for ticker, df in combined_df.groupby("Ticker"):
        df = df.copy()
        bench_aligned = bench_close.reindex(df.index).ffill()
        own_ret   = df["Close"].pct_change(perf_period)
        bench_ret = bench_aligned.pct_change(perf_period)
        df["RelPerf"] = own_ret - bench_ret
        perf_list.append(df)
    combined_df = pd.concat(perf_list)
    combined_df["RSR"] = (
        combined_df.groupby(combined_df.index)["RelPerf"]
        .transform(lambda x: (x.rank(pct=True) * 98 + 1).round())
        .fillna(0)
    )
    return combined_df

def calc_signals(combined_df, rsr_momentum_period=3):
    results = []
    for ticker, df in combined_df.groupby("Ticker"):
        df = df.copy()
        df["RSR_MA"]        = df["RSR"].rolling(10).mean()
        df["RSR_Mom"]       = df["RSR_MA"].diff(rsr_momentum_period)
        df["RSR_Mom_Slope"] = df["RSR_Mom"].diff(1)
        df["Phase"] = "None"
        df.loc[(df["RSR_Mom"] <  0) & (df["RSR_Mom_Slope"] >  0), "Phase"] = "水色"
        df.loc[(df["RSR_Mom"] >= 0) & (df["RSR_Mom_Slope"] >  0), "Phase"] = "濃いピンク"
        df.loc[(df["RSR_Mom"] >= 0) & (df["RSR_Mom_Slope"] <= 0), "Phase"] = "薄いピンク"
        df.loc[(df["RSR_Mom"] <  0) & (df["RSR_Mom_Slope"] <= 0), "Phase"] = "濃い青"
        base_7 = (
            (df["Close"] > df["MA150"]) & (df["Close"] > df["MA200"]) &
            (df["MA150"] > df["MA200"]) & df["MA200_is_rising"] &
            df["MA50_is_rising"] & (df["Close"] > df["MA50"]) &
            (df["Close"] >= df["Low52"] * 1.4) &
            (df["Close"] >= df["High52"] * 0.85)
        )
        df["Ace"]  = base_7 & (df["RSR"] >= 80)
        df["King"] = base_7 & (df["RSR"] >= 65) & (df["RSR"] < 80)
        df["Polygraph"] = (
            (df["VolumeVCP"] > 1.0) &
            (df["RSR"] >= 85) &
            (df["RSR_Mom"] > 0) &
            (df["RSR_Mom"] > df["RSR_Mom"].shift(1)) &
            (df["Ace"])
        )
        df["Ace_with_BEP"] = df["Ace"] & df["BEP_bullish"]
        for col in ["Ace", "King", "Polygraph", "Ace_with_BEP", "BEP_bullish"]:
            df[f"{col}_Start"] = (df[col] == True) & (df[col].shift(1) == False)
        results.append(df)
    return pd.concat(results)

def backtest(combined_df, signal_col, ticker_name_map,
             atr_stop_mult=2.0, atr_profit_mult=4.0, max_hold_days=60, txn_cost_pct=0.2,
             trades_out=None):
    """trades_out(list)を渡すと、1回ごとの取引(資金管理シミュレーション用)を追記する"""
    all_returns, ticker_stats = [], {}
    for ticker, df in combined_df.groupby("Ticker"):
        dates = df.index
        df = df.reset_index(drop=True)
        sig_idx = np.where(df[signal_col] == True)[0]
        ticker_returns = []
        for idx in sig_idx:
            entry_idx = idx + 1
            if entry_idx >= len(df): continue
            atr = df.iloc[idx]["ATR14"]
            if pd.isna(atr) or atr <= 0: continue
            buy_p = df.iloc[entry_idx]["Open"]
            stop_loss_pct = -(atr_stop_mult * atr / buy_p) * 100
            take_profit_pct = (atr_profit_mult * atr / buy_p) * 100
            exited = False
            exit_idx = None
            for i in range(entry_idx, min(entry_idx + max_hold_days, len(df))):
                pnl = (df.iloc[i]["Close"] - buy_p) / buy_p * 100 - txn_cost_pct
                if pnl <= stop_loss_pct or pnl >= take_profit_pct:
                    all_returns.append(pnl); ticker_returns.append(pnl); exited = True; exit_idx = i; break
            if not exited:
                exit_idx = min(entry_idx + max_hold_days - 1, len(df)-1)
                pnl = (df.iloc[exit_idx]["Close"] - buy_p) / buy_p * 100 - txn_cost_pct
                all_returns.append(pnl); ticker_returns.append(pnl)
            if trades_out is not None:
                trades_out.append({
                    "ticker": ticker, "entry_date": dates[entry_idx], "exit_date": dates[exit_idx],
                    "entry_price": float(buy_p), "stop_price": float(buy_p - atr_stop_mult * atr),
                    "pnl_pct": float(pnl),
                })
        if ticker_returns:
            rets = np.array(ticker_returns)
            ticker_stats[ticker] = {
                "会社名": ticker_name_map.get(ticker, ticker),
                "シグナル回数": f"{len(rets)}回",
                "勝率": f"{np.sum(rets > 0) / len(rets) * 100:.1f}%",
                "平均リターン": f"{np.mean(rets):.2f}%",
                "_sort": np.mean(rets),
            }
    if all_returns:
        ov = np.array(all_returns)
        print(f"  [{signal_col}] 件数:{len(ov)} / 勝率:{np.sum(ov>0)/len(ov)*100:.1f}% / 平均:{np.mean(ov):.2f}%")
    else:
        print(f"  [{signal_col}] シグナル発生なし")
    return pd.DataFrame.from_dict(ticker_stats, orient="index")

def fetch_raw_opens(tickers, start, end, chunk=100):
    """資金管理バックテストの購入可否判定用に、調整なし(auto_adjust=False)の始値と株式分割をyfinanceで取る。
    {ticker: DataFrame(Open, Stock Splits)}。取れなかった銘柄は含めない(その銘柄の取引は調整済みの始値で判定のまま)。
    yfinanceの生の始値は分割調整済みなので、当時の実株価への復元は sizing.attach_actual_entry_prices で行う"""
    out = {}
    tickers = list(tickers)
    for i in range(0, len(tickers), chunk):
        part = tickers[i:i + chunk]
        try:
            raw = yf.download(part, start=start, end=end, auto_adjust=False, actions=True,
                              group_by="ticker", threads=True, progress=False)
        except Exception as e:
            print(f"⚠️ 生の始値の取得に失敗({e}) → {len(part)}銘柄は調整済み株価で判定")
            continue
        for t in part:
            try:
                sub = raw[t] if isinstance(raw.columns, pd.MultiIndex) else raw
                sub = sub[["Open", "Stock Splits"]].dropna(subset=["Open"])
                sub = sub[~sub.index.duplicated(keep="last")].sort_index()
                if len(sub):
                    out[t] = sub.astype("float64")
            except Exception:
                pass
    return out

# ファンダメンタルズ評価の件数上限(説明はメイン実行内の「ファンダメンタルズ評価」の節を参照)
FUJIKO_RADIKABUNAVI_DAILY_BUDGET = 5  # フジコの1日あたり深掘り件数(他プロジェクトとの共用に配慮)
TOP_FUNDAMENTAL_ROWS = 30  # メインシートに掲載する、ファンダメンタルズ評価上位の件数

# ============================================================
# メイン実行
# ============================================================
# import時(テスト・他プロジェクトからの関数利用)に取得・通知・シート書き込みが走らないようにする
if __name__ == "__main__":
    # リダイレクト時(cp932)に絵文字で落ちないよう、出力できない文字は置き換える
    import sys as _sys
    _sys.stdout.reconfigure(errors="replace")
    _sys.stderr.reconfigure(errors="replace")
    if os.environ.get("TRACKING_DRYRUN", "").strip().lower() in ("1", "true", "yes"):
        run_tracking_dryrun()
        sys.exit(0)
    START = "2023-01-01"
    END   = (run_date() + pd.Timedelta(days=1)).strftime("%Y-%m-%d")
    BENCH = "^GSPC" if MARKET == "US" else "1306.T"

    _watchlist_tickers = set()
    if MARKET == "US":
        target_stocks, TICKER_NAME_MAP = get_us_tickers()
    else:
        target_stocks, TICKER_NAME_MAP = get_all_tickers(TICKER_NAME_MAP)
        # --- 監視銘柄リストによる絞り込み(株おじさん式: フジコはタイミング計測のみに使う) ---
        # 米国株は対象外(株おじさんの記事は日本株の銘柄選定手法のため、米国株は従来通り全銘柄スキャン)
        # 【2026/09 根本改革】以前は監視銘柄が100銘柄未満の間、絞り込みを見送って全銘柄
        # スキャンにフォールバックしていた。しかしこれは「ファンダメンタルズで選ばれた
        # 会社だけをタイミング判定の対象にする」という株おじさん式の原則を、監視銘柄数
        # 次第で日によって有効/無効が入れ替わる不安定な状態にしてしまっていた。
        # 常に監視銘柄だけを対象にする(監視銘柄が少ない日は、対象が少ないままでよい)。
        _watchlist_tickers = get_watchlist_tickers()
        if _watchlist_tickers:
            _before_count = len(target_stocks)
            target_stocks = [t for t in target_stocks if t in _watchlist_tickers]
            print(f"🎯 監視銘柄リストで絞り込み: {_before_count}銘柄 → {len(target_stocks)}銘柄"
                  f"(build_watchlist.pyが選別した株おじさん式監視銘柄のみを対象にスキャン。"
                  f"全銘柄へのフォールバックは廃止済み)")
            if not target_stocks:
                print("⚠️ 監視銘柄リストとJ-Quantsティッカー一覧の突合結果が0件です。"
                      "本日のシグナルは0件になります(quarterly_watchlist.ymlの進捗を確認してください)")
        else:
            print("⚠️ 監視銘柄リストが空/未構築のため、本日のシグナルは0件になります"
                  "(build_watchlist.pyを四半期ワークフローで実行すると監視銘柄が構築されます)")

        # --- ファンダメンタルズ事前フィルタ(screen_stocks=窓口B)は廃止 ---
        # ラジ株ナビは日次100回の共用枠で、キーが空・429のときにサインの対象銘柄が日によって変わってしまうため、
        # 監視銘柄の全銘柄でサインを判定する。ラジ株ナビはサインが出た銘柄の補助表示(ラジ判定・メモ)にだけ使う。
        # (screen_fundamentally_sound_stocks 関数は残してあるが、ここでは呼ばない)

    print("🚀 データダウンロード開始...")
    df_bench = yf.download(BENCH, start=START, end=END, auto_adjust=True, progress=False)
    if isinstance(df_bench.columns, pd.MultiIndex):
        df_bench.columns = df_bench.columns.get_level_values(0)
    df_bench = df_bench[~df_bench.index.duplicated(keep="last")].sort_index()
    bench_close = df_bench["Close"]

    all_results, failed = [], []
    for ticker in target_stocks:
        try:
            df_s = yf.download(ticker, start=START, end=END, auto_adjust=True, progress=False)
            if isinstance(df_s.columns, pd.MultiIndex):
                df_s.columns = df_s.columns.get_level_values(0)
            # yfinanceが同じ日付を2行返すことがある(2026/10/05に資金管理バックテストがKeyErrorで停止)。
            # 重複日付は最後の行を残し、終値が欠けた行も除く(平均リターンがnan%になる原因にもなる)
            df_s = df_s[~df_s.index.duplicated(keep="last")].sort_index()
            df_s = df_s.dropna(subset=["Close"])
            if len(df_s) < 250:
                failed.append((ticker, "データ不足")); continue
            df_c = calculate_base_indicators(df_s)
            df_c["Ticker"] = ticker
            all_results.append(df_c)
        except Exception as e:
            failed.append((ticker, str(e)))

    if failed:
        print(f"\n⚠️ 取得失敗/データ不足 {len(failed)}件")

    print(f"\n✅ 有効銘柄: {len(all_results)}件")
    print("📊 RSR算出中(全銘柄横断パーセンタイルランク)...")
    combined_df = pd.concat(all_results)
    combined_df = calc_cross_sectional_rsr(combined_df, bench_close)

    print("📊 シグナル計算中...")
    combined_df = calc_signals(combined_df)

    # --- バックテスト ---
    print("\n" + "="*60)
    print("📈 バックテスト結果")
    print("="*60)
    signal_labels = {
        "Ace_Start":          "🅰️  Ace開始",
        "King_Start":         "👑 King開始",
        "Polygraph_Start":    "🎯 ポリグラフ開始",
        "Ace_with_BEP_Start": "🅰️🐢 Ace×BEP同時",
    }
    rankings = {}
    bt_trades = {}
    for col, label in signal_labels.items():
        print(f"\n--- {label} ---")
        bt_trades[col] = []
        rankings[col] = backtest(combined_df, col, TICKER_NAME_MAP, trades_out=bt_trades[col])

    # --- 資金管理ルール(1%リスク・1銘柄20%上限・100株単位)で資金を動かした場合 ---
    print("\n" + "="*60)
    print(f"💴 資金管理バックテスト(資金{FUJIKO_CAPITAL:,.0f}円、1回の損失=資金の{sizing.RISK_PCT*100:.0f}%、1銘柄上限{sizing.MAX_POSITION_PCT*100:.0f}%)")
    print("="*60)
    _closes = {t: d["Close"] for t, d in combined_df.groupby("Ticker")}
    # 購入可否(100株が資金20%上限内か・現金で買えるか)は、調整済み株価でなく当時の実株価(生の始値×分割比の累積)で判定する
    # (walkforward.py と同じ。生の始値が取れない銘柄は調整済み株価で判定のまま)
    _bt_tickers = sorted({tr["ticker"] for trs in bt_trades.values() for tr in trs})
    _raw_opens = fetch_raw_opens(_bt_tickers, START, END)
    _n_actual = sum(sizing.attach_actual_entry_prices(trs, _raw_opens) for trs in bt_trades.values())
    _n_all = sum(len(trs) for trs in bt_trades.values())
    print(f"  購入可否の判定: 実株価{_n_actual}件 / 調整済み株価{_n_all - _n_actual}件")
    portfolio_results = {}
    for col, label in signal_labels.items():
        r = sizing.simulate_portfolio(bt_trades[col], _closes, FUJIKO_CAPITAL)
        portfolio_results[col] = r
        print(f"  [{label}] 取引{r['n_trades']}件(見送り{r['n_skipped']}件) / 最終リターン:{r['final_return_pct']:+.2f}% / "
              f"最大DD:{r['max_drawdown_pct']:.2f}% / シャープ(年率):{r['sharpe']:.2f} / 同時保有最大:{r['max_concurrent']}銘柄")

    # --- 比較: TOPIX連動ETF(1306)を同じ期間で買い持ちした場合 / 年ごとの成績 ---
    _eqs = [r["equity"] for r in portfolio_results.values() if len(r["equity"])]
    bench_result, yearly_results = None, {}
    if _eqs:
        _p_start, _p_end = min(e.index[0] for e in _eqs), max(e.index[-1] for e in _eqs)
        bench_result = sizing.buy_and_hold(bench_close, FUJIKO_CAPITAL, _p_start, _p_end)
        bench_result["period"] = (_p_start, _p_end)
        print(f"  [{BENCH}買い持ち {_p_start:%Y-%m-%d}〜{_p_end:%Y-%m-%d}] 最終リターン:{bench_result['final_return_pct']:+.2f}% / "
              f"最大DD:{bench_result['max_drawdown_pct']:.2f}% / シャープ(年率):{bench_result['sharpe']:.2f}")
    yearly_results = build_yearly_results(portfolio_results)
    for _col, _buckets in yearly_results.items():
        for _name, _m in _buckets.items():
            _txt = "取引なし" if _m is None else f"最終リターン:{_m['final_return_pct']:+.2f}% / シャープ(年率):{_m['sharpe']:.2f}"
            print(f"  [{signal_labels[_col]} {_name}] {_txt}")

    # --- 優秀銘柄ランキング ---
    print("\n" + "="*60)
    print("🏆 優秀銘柄ランキング TOP10 (Ace_Start基準)")
    print("="*60)
    if not rankings["Ace_Start"].empty:
        top10 = rankings["Ace_Start"].sort_values("_sort", ascending=False).head(10)
        print(top10[["会社名","シグナル回数","勝率","平均リターン"]].to_string())

    # --- 現在シグナル点灯中 ---
    print("\n" + "="*60)
    print("🎯 直近3日以内にシグナル点灯中の銘柄")
    print("="*60)
    for col, label in signal_labels.items():
        print(f"\n{label}:")
        found = False
        for ticker, df in combined_df.groupby("Ticker"):
            if df[col].tail(3).any():
                print(f"  ・{TICKER_NAME_MAP.get(ticker, ticker)} ({ticker}) {get_trend(df)}")
                found = True
        if not found:
            print("  (該当なし)")

    # ============================================================
    # LINE通知送信
    # ============================================================
    print("\n📱 LINE通知送信中...")
    today = run_date().strftime("%Y/%m/%d")
    MARKET_LABEL = "🇺🇸 米国株" if MARKET == "US" else "🇯🇵 日本株"
    msg = f"📊 {today} フジコシグナル({MARKET_LABEL})\n"
    msg += "=" * 25 + "\n"

    # --- 根拠・推奨株数(シグナルごと。ティッカー→[情報]、ラベル別にも引けるようにする) ---
    signal_infos = {}          # ticker -> [info, ...]
    signal_info_by_label = {}  # (label, ticker) -> info
    for _col, _label in (("Ace_Start", "Ace"), ("King_Start", "King"),
                         ("Polygraph_Start", "ポリグラフ"), ("Ace_with_BEP_Start", "Ace×BEP")):
        for _t, _df in combined_df.groupby("Ticker"):
            _recent = _df[_col].tail(3)
            if not _recent.any():
                continue
            _sig_row = _df.loc[_recent[_recent].index[-1]]
            if isinstance(_sig_row, pd.DataFrame):
                _sig_row = _sig_row.iloc[-1]
            _info = sizing.build_signal_info(_label, _df.iloc[-1], FUJIKO_CAPITAL, reason_row=_sig_row)
            signal_infos.setdefault(_t, []).append(_info)
            signal_info_by_label[(_label, _t)] = _info

    # --- 全件リスト(Web・スプレッドシート用) ---
    ace_stocks_all  = [(f"・{TICKER_NAME_MAP.get(t, t)} {get_trend(df)}", t) for t, df in combined_df.groupby("Ticker") if df["Ace_Start"].tail(3).any()]
    king_stocks_all = [(f"・{TICKER_NAME_MAP.get(t, t)} {get_trend(df)}", t) for t, df in combined_df.groupby("Ticker") if df["King_Start"].tail(3).any()]
    poly_stocks_all = [(f"・{TICKER_NAME_MAP.get(t, t)} {get_trend(df)}", t) for t, df in combined_df.groupby("Ticker") if df["Polygraph_Start"].tail(3).any()]
    bep_stocks_all  = [(f"・{TICKER_NAME_MAP.get(t, t)} {get_trend(df)}", t) for t, df in combined_df.groupby("Ticker") if df["Ace_with_BEP_Start"].tail(3).any()]

    # ============================================================
    # ファンダメンタルズ評価(yfinance財務 + ラジ株スコア[補助] + Evy式)
    # ============================================================
    # 【2026/09 依存削減】2026/09の「根本改革」時点では、screen_stocks(窓口B)を
    # 「クォータを消費しない一括取得」として監視銘柄全体に毎日使う設計にしていた。
    # しかし実際の日次実行(9/5)で、その screen_stocks 自体が429(クォータ超過)を
    # 起こし、監視銘柄18件のうち0件しか評価できないという不具合が発生した。
    # 加えて、ラジ株ナビは他プロジェクトとも共用の日次100件までのAPIであることが
    # 判明したため、「フジコが監視銘柄全体をラジ株ナビで一括評価する」という設計自体を
    # 撤回する。
    #
    # 新しい設計:
    #   ステップ1(yfinance、無料・上限なし): 監視銘柄"全体"に対して、evy_valuation・
    #     kabuojisan_valuation・kabuojisan_health_scoreをyfinanceデータだけで計算する
    #     (get_fundamental_data_yfinance)。ラジ株ナビは一切使わない。
    #   ステップ2(ラジ株ナビ、日次上限あり・他プロジェクトと共用): ステップ1の
    #     割安度(discountPct)が高い順の上位銘柄だけ、ラジ株ナビ固有の6軸スコア・
    #     理想株価判定(radi)で補助的に深掘りする。1銘柄2リクエスト消費、フジコの
    #     取り分として1日30銘柄(60リクエスト)を上限とする(他プロジェクトの分を
    #     圧迫しないよう、日次100件のうち一部だけを使う)。429が出た場合は
    #     即座に打ち切り、ステップ1(yfinance)の結果はそのまま活かす。

    if MARKET == "US":
        print("⏭️ 米国株はEvy式/株おじさん式バリュエーションの対象外のためスキップします")
        fundamental_commentaries, fundamental_valuations = {}, {}
    else:
        # --- ステップ1: 監視銘柄全体をyfinanceで評価(ラジ株ナビ不使用、無料・上限なし) ---
        _watchlist_codes = {t.replace(".T", "") for t in _watchlist_tickers} if _watchlist_tickers else set()
        _eval_tickers = [f"{code}.T" for code in _watchlist_codes] if _watchlist_codes else list(target_stocks)
        print(f"📐 監視銘柄全体をyfinanceで評価中({len(_eval_tickers)}銘柄、ラジ株ナビ不使用)...")
        fundamental_valuations = {}
        for _t in _eval_tickers:
            _fin, _score = get_fundamental_data_yfinance(_t)
            _v = {}
            _evy = evy_valuation(_fin, _score)
            if _evy:
                _v["evy"] = _evy
            _kabuojisan = kabuojisan_valuation(_fin, _score)
            if _kabuojisan:
                _v["kabuojisan"] = _kabuojisan
            _kabu_health = kabuojisan_health_score(_fin, _score)
            if _kabu_health:
                _v["kabuHealth"] = _kabu_health
            if _v:
                fundamental_valuations[_t] = _v
        print(f"✅ yfinance評価完了({len(fundamental_valuations)}/{len(_eval_tickers)}銘柄)")

        # --- REVE近似(フェーズ1: ログのみ。LINE/シートには出さない) ---
        try:
            from reve import run_reve_phase1
            reve_results = run_reve_phase1(_eval_tickers, TICKER_NAME_MAP)
        except Exception as e:
            print(f"⚠️ REVE近似の評価をスキップ: {e}")

        # --- ステップ2: yfinance評価の割安度(discountPct)が高い上位銘柄だけ、ラジ株ナビで補助深掘り ---
        def _discount_pct(v):
            evy = v.get("evy") or {}
            kabuojisan = v.get("kabuojisan") or {}
            vals = [x.get("discountPct") for x in (evy, kabuojisan) if x.get("discountPct") is not None]
            return max(vals) if vals else -9999

        _ranked = sorted(fundamental_valuations.items(), key=lambda kv: _discount_pct(kv[1]), reverse=True)
        # サインが出た銘柄(Ace/King/ポリグラフ/Ace×BEP)だけが対象。キー空・401/403/429なら補助表示を空にして続行する
        _signal_tickers = {t for lst in (ace_stocks_all, king_stocks_all, poly_stocks_all, bep_stocks_all) for _, t in lst}
        _deep_dive_tickers = select_deep_dive_tickers(_ranked, _signal_tickers, FUJIKO_RADIKABUNAVI_DAILY_BUDGET)
        if _deep_dive_tickers and RADIKABUNAVI_API_KEY and not _radikabunavi_disabled:
            print(f"🔎 サイン点灯銘柄のうち割安度上位{len(_deep_dive_tickers)}銘柄をラジ株ナビで補助深掘り"
                  f"(1日{FUJIKO_RADIKABUNAVI_DAILY_BUDGET}銘柄まで、他プロジェクトとの共用に配慮)")
        elif not RADIKABUNAVI_API_KEY or _radikabunavi_disabled:
            print("⏭️ ラジ株ナビ未設定/利用不可のため、補助深掘りをスキップ(yfinance評価のみで続行)")
            _deep_dive_tickers = []
        fundamental_commentaries, _deep_valuations = build_fundamental_commentaries(_deep_dive_tickers, TICKER_NAME_MAP)
        # 深掘り結果(radi/scores/evy/kabuojisan/kabuHealthの再計算)を、ステップ1の結果にマージ(上書き)
        for _t, _v in _deep_valuations.items():
            fundamental_valuations.setdefault(_t, {}).update(_v)

        # --- ステップ3: EDINET DB(補助、ラジ株ナビとは別サービス・日次100件の無料枠) ---
        # 絞り込み済みのディープダイブ候補(_deep_dive_tickers)のみ対象。全銘柄ループでは呼ばない。
        if _deep_dive_tickers and EDINETDB_API_KEY and not _edinetdb_disabled:
            print(f"🔎 深掘り候補{len(_deep_dive_tickers)}銘柄をEDINET DBで補助確認"
                  f"(信用格付/信用スコア、日次{EDINETDB_DAILY_SAFE_MARGIN}回まで)")
            for _t in _deep_dive_tickers:
                _edinetdb_hint = get_edinetdb_screening_hint(_t)
                if not _edinetdb_hint:
                    continue
                fundamental_valuations.setdefault(_t, {})["edinetdb"] = _edinetdb_hint
                _hint_text = f"EDINET DB信用:{_edinetdb_hint.get('credit_rating', '-')}({_edinetdb_hint.get('credit_score', '-')}点)"
                if fundamental_commentaries.get(_t):
                    fundamental_commentaries[_t] += f" / {_hint_text}"
                else:
                    fundamental_commentaries[_t] = _hint_text
        elif not EDINETDB_API_KEY or _edinetdb_disabled:
            print("⏭️ EDINET DB未設定/利用不可のため、補助確認をスキップ")

    # --- シグナル的中率トラッキング(バリュエーション情報付きで登録) ---
    print("\n📊 シグナル的中率トラッキング処理中...")
    tracking_result = run_signal_tracking(combined_df, TICKER_NAME_MAP, fundamental_valuations)

    # --- LINE通知用(文字数制限があるため上位20件のみ、ヘッダーには正しい総数を表示) ---
    def _valuation_tag(t):
        """バリュエーション情報から短いタグを生成(LINE表示用)"""
        v = fundamental_valuations.get(t)
        if not v:
            return ""
        parts = []
        radi = v.get("radi") or {}
        if radi.get("verdict"):
            parts.append(f"ラジ:{radi['verdict']}")
        evy = v.get("evy") or {}
        if evy.get("label"):
            parts.append(f"Evy:{evy['label']}({evy['discountPct']:+.0f}%)")
        kabuojisan = v.get("kabuojisan") or {}
        if kabuojisan.get("label"):
            parts.append(f"株:{kabuojisan['label']}({kabuojisan['discountPct']:+.0f}%)")
        kabu_health = v.get("kabuHealth") or {}
        if kabu_health.get("label"):
            parts.append(f"健:{kabu_health['label']}{kabu_health['passed']}/{kabu_health['total']}")
        return f" [{'/'.join(parts)}]" if parts else ""

    def _line_format(t, df, label):
        base = f"{get_trend(df)} {TICKER_NAME_MAP.get(t, t)} [{get_market_label(t)}]"
        base += _valuation_tag(t)
        info = signal_info_by_label.get((label, t))
        if info:
            base += f"\n   株数: {sizing.position_text(info['pos'])}\n   根拠: {info['reason']}"
        comment = fundamental_commentaries.get(t, "")
        if comment:
            short_comment = comment[:20] + ("…" if len(comment) > 20 else "")
            base += f"\n   {short_comment}"
        return base

    ace_pairs  = [(t, df) for t, df in combined_df.groupby("Ticker") if df["Ace_Start"].tail(3).any()]
    ace_stocks = [_line_format(t, df, "Ace") for t, df in ace_pairs[:20]]
    msg += f"\n🅰️ Ace点灯中({len(ace_pairs)}銘柄、上位{len(ace_stocks)}件表示)\n"
    msg += "\n".join(ace_stocks) if ace_stocks else "  (該当なし)"

    king_pairs  = [(t, df) for t, df in combined_df.groupby("Ticker") if df["King_Start"].tail(3).any()]
    king_stocks = [_line_format(t, df, "King") for t, df in king_pairs[:20]]
    msg += f"\n\n👑 King点灯中({len(king_pairs)}銘柄、上位{len(king_stocks)}件表示)\n"
    msg += "\n".join(king_stocks) if king_stocks else "  (該当なし)"

    poly_pairs  = [(t, df) for t, df in combined_df.groupby("Ticker") if df["Polygraph_Start"].tail(3).any()]
    poly_stocks = [_line_format(t, df, "ポリグラフ") for t, df in poly_pairs[:20]]
    msg += f"\n\n🎯 ポリグラフ点灯中({len(poly_pairs)}銘柄、上位{len(poly_stocks)}件表示)\n"
    msg += "\n".join(poly_stocks) if poly_stocks else "  (該当なし)"

    bep_pairs  = [(t, df) for t, df in combined_df.groupby("Ticker") if df["Ace_with_BEP_Start"].tail(3).any()]
    bep_stocks = [_line_format(t, df, "Ace×BEP") for t, df in bep_pairs[:10]]
    msg += f"\n\n🅰️🐢 Ace×BEP同時({len(bep_pairs)}銘柄、上位{len(bep_stocks)}件表示)\n"
    msg += "\n".join(bep_stocks) if bep_stocks else "  (該当なし)"

    msg += f"\n\n💴 資金{FUJIKO_CAPITAL:,.0f}円・1回の損失は資金の1%・1銘柄は資金の20%まで(100株単位)"
    msg += f"\n📎 出どころ: {sizing.DATA_SOURCE_TEXT}"

    if tracking_result:
        _new_count, _resolved_count, _hit_count = tracking_result
        if _resolved_count > 0:
            _hit_rate = _hit_count / _resolved_count * 100
            msg += f"\n\n📊 シグナル的中率({TRACKING_HOLD_DAYS}営業日後+{TRACKING_HIT_THRESHOLD_PCT:.1f}%以上): {_hit_count}/{_resolved_count}件 ({_hit_rate:.1f}%)"

    send_line(msg)

    # スプレッドシートに履歴を書き込む
    # ============================================================
    # 【2026/09 根本改革】掲載する行は「Ace/King等が点灯した銘柄」ではなく、
    # 「監視銘柄の中でファンダメンタルズ評価が高い上位30件」に変更。テクニカル
    # シグナルは行を増やす基準ではなく、1列の参考情報(本日のテクニカル)として添える。
    signal_sets = {
        "Ace": {t for _, t in ace_stocks_all},
        "King": {t for _, t in king_stocks_all},
        "ポリグラフ": {t for _, t in poly_stocks_all},
        "Ace×BEP": {t for _, t in bep_stocks_all},
    }

    if MARKET == "US":
        # 米国株はラジ株ナビ/Evy式の対象外のため、ファンダメンタルズ順位が作れない。
        # 従来通りテクニカル点灯銘柄(重複除去)を上位30件まで掲載する。
        _seen = set()
        top_tickers = []
        for _, _t in ace_stocks_all + king_stocks_all + poly_stocks_all + bep_stocks_all:
            if _t not in _seen:
                _seen.add(_t)
                top_tickers.append(_t)
            if len(top_tickers) >= TOP_FUNDAMENTAL_ROWS:
                break
    else:
        # yfinance評価の割安度(discountPct)で並べた_rankedを流用(_rankedは(ticker, valuation)のタプル、tickerは".T"付き)
        top_tickers = [t for t, _ in _ranked[:TOP_FUNDAMENTAL_ROWS]]

    write_to_spreadsheet(today, top_tickers, TICKER_NAME_MAP, fundamental_valuations, fundamental_commentaries, signal_sets, signal_infos)

    # --- docs/ のHTML(GitHub Pages用)。日本株の実行時だけ更新する(米国株の実行で上書きしない) ---
    if MARKET != "US":
        import report_html
        _html_path = report_html.write_report(
            os.path.join(os.path.dirname(os.path.abspath(__file__)), "docs", "backtest.html"),
            today=today, capital=FUJIKO_CAPITAL, signal_labels=signal_labels,
            portfolio_results=portfolio_results, bench_result=bench_result, bench_label=BENCH,
            yearly_results=yearly_results, rankings=rankings, signal_infos=signal_infos,
            name_map=TICKER_NAME_MAP, universe_count=len(all_results))
        print(f"✅ HTML出力: {_html_path}")

    # --- 追跡が失敗していたら、他の出力をすべて終えたあとでエラー終了する(日次がsuccessのまま見落とされるのを防ぐ) ---
    _exit_if_output_failed()
