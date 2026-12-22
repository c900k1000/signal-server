import os
import time
import re
import asyncio
import logging
logging.getLogger("uvicorn.access").disabled = True
from fastapi import FastAPI, Response, Request
from telethon import TelegramClient, events
from telethon.sessions import StringSession
import uvicorn

# ================= 環境變數設定 =================
API_ID = int(os.environ.get("API_ID"))
API_HASH = os.environ.get("API_HASH")
SESSION_STRING = os.environ.get("SESSION_STRING")

# 🔥🔥🔥 智能分流群組配置 🔥🔥🔥
GROUP_CONFIG = {
    # 🏆 舊通道 (Render 網址 + goldbrother-api.xyz 都拉這個,維持既有客戶不變)
    -1002249680342: {"symbol": "XAUUSD", "channel": "legacy"},
    -1003307050368: {"symbol": "BTCUSD", "channel": "legacy"},

    # 🆕 r50 通道 (r50.goldbrother-api.xyz 專用)
    -1003006310733: {"symbol": "XAUUSD", "channel": "r50"},
}

BOT_TOKEN = os.environ.get("BOT_TOKEN")
SECRET_PASS = os.environ.get("SECRET_PASS")
SIGNAL_TIMEOUT = 300

# 🆕 新防護規則（先只在測試群生效，確認沒問題再把 VIP 群 id 加進來）
#   1. 開單訊息一定要有 SL 數字，沒有就不開（避免聊天打到 buy/sell 誤開裸單）
#   2. 機器人發的開單訊息：12 小時內內容一樣只開一次（Telegram 重送不會重複開單）
#      客戶手打的訊息維持 120 秒規則，手動重打照樣開單
#   3. CLOSE 要是獨立的字才平倉（closed 之類不算）
#   4. 訊號只保留 60 秒（會員重開 EA 不會把舊訊號再開一次）
STRICT_GROUPS = {-1003006310733}
STRICT_CHANNELS = {"r50"}
STRICT_SIGNAL_TIMEOUT = 60
BOT_DEDUP_SEC = 12 * 3600

app = FastAPI()

# 🔥 給大腦穿上偽裝衣 + 🆕 連線參數加固
spy_client = TelegramClient(
    StringSession(SESSION_STRING),
    API_ID,
    API_HASH,
    device_model="iPhone 15 Pro Max",
    system_version="iOS 17.4.1",
    app_version="10.11.0",
    connection_retries=10,
    retry_delay=2,
    auto_reconnect=True,
    timeout=30,
)
bot_client = TelegramClient('bot_session', API_ID, API_HASH)

# 📦 訊號保險箱
signal_legacy = {
    "id": 0, "action": "", "symbol": "", "entry": 0.0, "sl": 0.0,
    "tp1": 0.0, "tp2": 0.0, "tp3": 0.0, "tp4": 0.0
}
signal_r50 = {
    "id": 0, "action": "", "symbol": "", "entry": 0.0, "sl": 0.0,
    "tp1": 0.0, "tp2": 0.0, "tp3": 0.0, "tp4": 0.0
}
handled_messages = set()
last_signal_text = {}  # 每個群組最後一則開單訊息與時間，用來擋 Telegram 重送造成的重複
bot_signal_seen = {}   # (群組, 訊息內容) → 時間；只記機器人發的開單訊息


# ================= A: 訊號解析邏輯 =================
def parse_signal(text, default_symbol, strict=False):
    text = text.upper()
    data = {
        "action": "", "symbol": default_symbol,
        "entry": 0.0, "sl": 0.0,
        "tp1": 0.0, "tp2": 0.0, "tp3": 0.0, "tp4": 0.0
    }

    # 換邊警告（例：⚠️AI detected high risk in S2. Please stop losses early.⚠️）→ 全部平倉
    if "HIGH RISK" in text or "STOP LOSSES EARLY" in text:
        data["action"] = "close_all"
        data["warning"] = True
    elif "BUY" in text or "做多" in text:
        data["action"] = "buy"
    elif "SELL" in text or "做空" in text:
        data["action"] = "sell"
    elif (re.search(r"(?<![A-Z])CLOSE(?![A-Z])", text) if strict else "CLOSE" in text):
        data["action"] = "close_all"

    if not data["action"]:
        return None

    symbol_match = re.search(r"(XAUUSD|BTCUSD|GOLD|BTC)", text)
    if symbol_match:
        found = symbol_match.group(1)
        if found in ["GOLD", "XAUUSD"]:
            data["symbol"] = "XAUUSD"
        elif found in ["BTC", "BTCUSD"]:
            data["symbol"] = "BTCUSD"

    sl_match = re.search(r"SL\D*(\d+(\.\d+)?)", text)
    if sl_match:
        data["sl"] = float(sl_match.group(1))

    for i in range(1, 5):
        tp_key = f"tp{i}"
        tp_match = re.search(rf"TP{i}\D*(\d+(\.\d+)?)", text)
        if tp_match:
            data[tp_key] = float(tp_match.group(1))

    # 嚴格模式：SL 要是獨立的「SL」字後面緊接 3 位數以上的價位（例：SL 3665、SL:3665）
    # 避免聊天「SL打咗 3次」被當成 SL=3 開出等同沒止損的單
    strict_sl_ok = re.search(r"(?<![A-Z])SL\s*[:：=@]?\s*\d{3,}", text) is not None
    if strict and data["action"] in ("buy", "sell") and (data["sl"] <= 0 or not strict_sl_ok):
        data["action"] = ""
        data["reject"] = "沒有 SL"

    return data


async def is_bot_message(event):
    """訊息是不是機器人（Worker）發的；查不到就當成人打的，維持舊規則"""
    try:
        sender = await asyncio.wait_for(event.get_sender(), timeout=3)
        is_bot = bool(getattr(sender, "bot", False))
        print(f"👤 發訊者: {type(sender).__name__} id={getattr(sender, 'id', None)} bot={is_bot}")
        return is_bot
    except Exception as e:
        print(f"⚠️ 查不到發訊者，當成手打: {e}")
        return False


@spy_client.on(events.NewMessage())
async def spy_handler(event):
    incoming_id = event.chat_id
    if incoming_id not in GROUP_CONFIG:
        return

    config = GROUP_CONFIG[incoming_id]
    default_sym = config["symbol"]
    channel = config["channel"]

    print(f"✅ 收到 [{channel} 通道] 原始訊息內容: {event.raw_text}")

    strict = incoming_id in STRICT_GROUPS
    result = parse_signal(event.raw_text, default_sym, strict=strict)
    if result and result.get("reject"):
        print(f"🚫 不開單 ({channel}, {result['reject']}): {event.raw_text[:60]}")
        return
    # 換邊警告：r50 測試群 + VIP 黃金群(客戶 2026-12-13 同意)生效，BTC 群先不動作
    WARNING_GROUPS = (-1003006310733, -1002249680342)
    if result and result.get("warning") and incoming_id not in WARNING_GROUPS:
        print(f"⏸ 換邊警告在 {channel} 通道不動作")
        return
    if result and result["action"]:
        # 同一個群組 120 秒內出現一模一樣的開單訊息 → 視為重送，不再給 EA（避免重複開單）
        # 只擋 buy/sell；平倉、警告一律放行
        if result["action"] in ("buy", "sell"):
            norm_text = " ".join(event.raw_text.split())
            now_m = time.monotonic()
            last = last_signal_text.get(incoming_id)
            if last and last[0] == norm_text and 0 <= now_m - last[1] < 120:
                print(f"⏭ 重複訊息略過 ({channel}): {norm_text[:40]}")
                return
            if strict and await is_bot_message(event):
                for k in [k for k, t in bot_signal_seen.items() if now_m - t >= BOT_DEDUP_SEC]:
                    del bot_signal_seen[k]
                key = (incoming_id, norm_text)
                if key in bot_signal_seen:
                    print(f"⏭ 機器人重送略過 ({channel}): {norm_text[:40]}")
                    return
                bot_signal_seen[key] = now_m
            last_signal_text[incoming_id] = (norm_text, now_m)
        if channel == "legacy":
            target_signal = signal_legacy
        elif channel == "r50":
            target_signal = signal_r50
        else:
            print(f"⚠️ 未知 channel: {channel},訊號丟棄")
            return

        target_signal.update({
            "id": int(time.time() * 1000),
            "action": result["action"],
            "symbol": result["symbol"],
            "sl": result["sl"],
            "tp1": result["tp1"],
            "tp2": result["tp2"],
            "tp3": result["tp3"],
            "tp4": result["tp4"]
        })
        print(f"🚀 訊號已鎖定 ({channel}): {result['symbol']} {result['action']} | TP1:{result['tp1']}")


# ================= B: 發貨機器人邏輯 =================
@bot_client.on(events.NewMessage(pattern='/start'))
async def start_handler(event):
    if not event.is_private:
        return
    sender = await event.get_sender()
    await event.respond(f"👋 您好 {sender.first_name}!\n請輸入密碼以獲取檔案。")


@bot_client.on(events.NewMessage(incoming=True))
async def password_check(event):
    if not event.is_private or event.text.startswith('/'):
        return
    if event.id in handled_messages:
        return
    handled_messages.add(event.id)
    if len(handled_messages) > 100:
        handled_messages.pop()

    msg = event.text.strip()
    if msg == SECRET_PASS:
        await event.respond("✅ 密碼正確!正在發送檔案...")
        files = ['EA.ex5', '使用教學.pdf']
        existing_files = [f for f in files if os.path.exists(f)]
        if existing_files:
            await event.respond("🎁 這是您的檔案:", file=existing_files)
    elif msg not in ["密碼", "發送", "檔案"]:
        await event.respond("❌ 密碼錯誤")


# ================= C: 智能交通警察 (API 路由) =================
@app.get("/check_signal")
async def check_signal(request: Request, response: Response):
    host = request.headers.get("host", "")

    if "r50.goldbrother-api.xyz" in host:
        response.headers["Cache-Control"] = "no-store"
        current = signal_r50
    elif "goldbrother-api.xyz" in host:
        response.headers["Cache-Control"] = "no-store"
        current = signal_legacy
    else:
        current = signal_legacy

    now = int(time.time() * 1000)
    timeout = STRICT_SIGNAL_TIMEOUT if current is signal_r50 and "r50" in STRICT_CHANNELS else SIGNAL_TIMEOUT
    if (now - current["id"]) > (timeout * 1000):
        return {"has_signal": False, "data": {"id": current["id"], "action": "", "symbol": "", "tp1": 0, "tp4": 0}}
    return {"has_signal": True, "data": current}


# 🆕 健康檢查 endpoint - 看 spy 是否還在線
@app.get("/health")
async def health(request: Request):
    return {
        "spy_connected": spy_client.is_connected(),
        "bot_connected": bot_client.is_connected(),
        "signal_legacy_id": signal_legacy["id"],
        "signal_r50_id": signal_r50["id"],
        "now": int(time.time() * 1000),
    }


# ================= 🆕 心跳重連任務 =================
async def keep_spy_alive():
    """每 60 秒檢查 spy 連線狀態,斷了就重連 + 重新載入 dialogs"""
    while True:
        await asyncio.sleep(60)
        try:
            if not spy_client.is_connected():
                print("⚠️ spy 連線中斷,重連中...")
                await spy_client.connect()
                dialogs = await spy_client.get_dialogs(limit=200)
                print(f"✅ spy 已重連,載入 {len(dialogs)} 個對話")
            else:
                # 健康狀態下也定期 ping dialog list,刷新訂閱
                await spy_client.get_dialogs(limit=10)
        except Exception as e:
            print(f"❌ spy 心跳檢查失敗: {e}")


@app.on_event("startup")
async def startup_event():
    await spy_client.start()

    # 🆕 預載 dialogs - Telethon 對 supergroup 需要這個才會訂閱 NewMessage events
    dialogs = await spy_client.get_dialogs(limit=200)
    print(f"📋 spy 已載入 {len(dialogs)} 個對話")

    dialog_ids = set()
    for d in dialogs:
        try:
            dialog_ids.add(d.id)
        except Exception:
            pass

    for target_id in GROUP_CONFIG:
        if target_id in dialog_ids:
            print(f"   ✅ spy 在群裡: {target_id} ({GROUP_CONFIG[target_id]['channel']})")
        else:
            print(f"   ❌ spy 不在群裡(或 dialog 沒載到): {target_id}")

    await bot_client.start(bot_token=BOT_TOKEN)

    # 🆕 啟動心跳任務
    asyncio.create_task(keep_spy_alive())

    print("========================================")
    print(f"✅ 三通道分流系統啟動!(加固版)")
    print(f"🚗 舊通道 (onrender.com)          → signal_legacy")
    print(f"🚙 Cloudflare (goldbrother-api.xyz) → signal_legacy (既有客戶不動)")
    print(f"🚜 r50 (r50.goldbrother-api.xyz)    → signal_r50")
    print(f"")
    print(f"📡 監聽群組:")
    print(f"   -1002249680342 (XAUUSD legacy)")
    print(f"   -1003307050368 (BTCUSD legacy)")
    print(f"   -1003006310733 (XAUUSD r50)")
    print(f"")
    print(f"💓 spy 心跳檢查每 60 秒一次")
    print(f"🔍 健康檢查 endpoint: /health")
    print("========================================")


if __name__ == "__main__":
    port = int(os.environ.get("PORT", 8000))
    uvicorn.run(app, host="0.0.0.0", port=port, access_log=False)
