# ============================================================
#  БОТ ФОНДА «КРЫМ» — версия на requests (без компиляции)
# ============================================================
import os, json, time, logging, threading, requests
from collections import defaultdict
from datetime import datetime, timedelta
from dotenv import load_dotenv
import telebot

load_dotenv()
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    handlers=[logging.FileHandler("bot.log"), logging.StreamHandler()]
)
log = logging.getLogger(__name__)

# ---------- Конфиг ----------
BOT_TOKEN = os.getenv("BOT_TOKEN")
ADMIN_ID = int(os.getenv("ADMIN_ID", "0"))
PUBLIC_CHANNEL = os.getenv("PUBLIC_CHANNEL", "@fond_krym")
PRIVATE_CHANNEL_ID = int(os.getenv("PRIVATE_CHANNEL_ID", "0"))
LLM_MODEL = os.getenv("LLM_MODEL", "llama-3.3-70b-versatile")
LLM_BASE_URL = os.getenv("LLM_BASE_URL", "https://api.groq.com/openai/v1")
LLM_API_KEY = os.getenv("LLM_API_KEY")

if not BOT_TOKEN:
    raise SystemExit("❌ BOT_TOKEN не задан в .env")
bot = telebot.TeleBot(BOT_TOKEN, threaded=True, parse_mode=None)
# ---------- Запрос к LLM через requests ----------
def ask_llm(messages, temperature=0.3):
    headers = {
        "Authorization": f"Bearer {LLM_API_KEY}",
        "Content-Type": "application/json"
    }
    payload = {
        "model": LLM_MODEL,
        "messages": messages,
        "temperature": temperature,
        "max_tokens": 600
    }
    try:
        resp = requests.post(f"{LLM_BASE_URL}/chat/completions", headers=headers, json=payload, timeout=20)
        resp.raise_for_status()
        return resp.json()["choices"][0]["message"]["content"]
    except Exception as e:
        log.error(f"LLM API error: {e}")
        raise e

# ---------- Каталог законов ----------
try:
    with open("catalog.json", encoding="utf-8") as f:
        CATALOG = json.load(f)
except Exception as e:
    log.error("Не найден catalog.json!")
    CATALOG = {"federal": [], "krym": [], "portals": []}

# ---------- Кэш и защита ----------
_cache = {}
CACHE_TTL = 3600
def cache_get(q):
    item = _cache.get(q.lower().strip())
    if item and time.time() - item[1] < CACHE_TTL: return item[0]
    return None
def cache_set(q, a): _cache[q.lower().strip()] = (a, time.time())

_last_req = defaultdict(lambda: datetime.min)
RATE_SEC = 7
def rate_ok(uid):
    now = datetime.now()
    if now - _last_req[uid] < timedelta(seconds=RATE_SEC): return False
    _last_req[uid] = now
    return True

_sub_cache = {}
def is_subscribed(uid):
    now = time.time()
    if uid in _sub_cache and now - _sub_cache[uid][1] < 60: return _sub_cache[uid][0]
    try:
        status = bot.get_chat_member(PUBLIC_CHANNEL, uid).status
        ok = status in ("member", "administrator", "creator")
    except Exception as e:
        log.warning(f"sub check failed for {uid}: {e}")
        ok = False
    _sub_cache[uid] = (ok, now)
    return ok

_history = {}
HISTORY_LIMIT = 10
_history_lock = threading.Lock()
def get_history(uid):
    with _history_lock: return list(_history.get(uid, []))
def push_history(uid, role, content):
    with _history_lock:
        h = _history.setdefault(uid, [])
        h.append({"role": role, "content": content})
        if len(h) > HISTORY_LIMIT * 2: _history[uid] = h[-HISTORY_LIMIT * 2:]

def fallback_links(text):
    t = text.lower()
    hits = []
    for group in ("federal", "krym"):
        for law in CATALOG.get(group, []):
            if any(w in t for w in law["title"].lower().split()[:3] if len(w) > 3):
                hits.append(f"• {law['title']}\n  {law['url']}")
    if not hits: hits = [f"• {p['title']}: {p['url']}" for p in CATALOG.get("portals", [])]
    return "Не удалось получить развёрнутый ответ. Официальные источники:\n\n" + "\n".join(hits[:4])

SYSTEM_PROMPT = """Ты — юридический консультант фонда «Крым» (@fond_krym).
Помогаешь детям-сиротам, лицам из числа детей-сирот и их опекунам в России и Крыму.
ПРАВИЛА:
1. Отвечай кратко, по делу, на русском.
2. Ссылайся на конкретные законы: ФЗ-159, Закон РК № 46-ЗРК/2014, Постановления Совмина Крыма.
3. Если не уверен в норме — НЕ ВЫДУМЫВАЙ. Честно скажи: «Уточните у юриста фонда».
4. Не обсуждай политику.
"""

# ---------- Хэндлеры ----------
@bot.message_handler(commands=["start"])
def cmd_start(message):
    uid = message.from_user.id
    if not is_subscribed(uid):
        bot.reply_to(message, f"👋 Здравствуйте!\nДля доступа подпишитесь на {PUBLIC_CHANNEL} и нажмите /start снова.")
        return
    bot.reply_to(message, "✅ Доступ открыт.\nЗадайте любой вопрос по правам детей-сирот (жильё, выплаты, опека).\n\n/reset — очистить память\n/laws — список законов")

@bot.message_handler(commands=["reset"])
def cmd_reset(message):
    with _history_lock: _history.pop(message.from_user.id, None)
    bot.reply_to(message, "🧹 Память диалога очищена.")

@bot.message_handler(commands=["laws"])
def cmd_laws(message):
    lines = ["📚 *Законы в базе:*\n", "*Федеральные:*"]
    for law in CATALOG.get("federal", []): lines.append(f"• {law['title']}\n  {law['url']}")
    lines.append("\n*Крым:*")
    for law in CATALOG.get("krym", []): lines.append(f"• {law['title']}\n  {law['url']}")
    bot.reply_to(message, "\n".join(lines))

_drafts = {}
@bot.message_handler(commands=["post"])
def cmd_post(message):
    if message.from_user.id != ADMIN_ID: return
    topic = message.text.replace("/post", "", 1).strip()
    if not topic: return bot.reply_to(message, "Формат: /post Тема")
    try:
        draft = ask_llm([
            {"role": "system", "content": "Ты пишешь короткие консультации для канала фонда. 5–7 предложений. Упомяни закон."},
            {"role": "user", "content": f"Тема: {topic}"}
        ], temperature=0.4)
        _drafts[message.from_user.id] = draft
        bot.reply_to(message, f"📝 Черновик:\n\n{draft}\n\nОтправить: /publish")
    except Exception as e:
        bot.reply_to(message, f"❌ Ошибка LLM: {e}")

@bot.message_handler(commands=["publish"])
def cmd_publish(message):
    if message.from_user.id != ADMIN_ID: return
    draft = _drafts.pop(message.from_user.id, None)
    if not draft: return bot.reply_to(message, "Нет черновика. Сначала /post")
    try:
        bot.send_message(PUBLIC_CHANNEL, draft)
        bot.reply_to(message, "✅ Опубликовано!")
    except Exception as e:
        bot.reply_to(message, f"❌ Не удалось опубликовать: {e}")

@bot.message_handler(func=lambda m: m.chat.type == "private", content_types=["text"])
def handle_dialog(message):
    uid = message.from_user.id
    if not is_subscribed(uid):
        return bot.reply_to(message, f"Подпишитесь на {PUBLIC_CHANNEL} и напишите снова.")
    if not rate_ok(uid):
        return bot.reply_to(message, "⏳ Слишком часто. Подождите пару секунд.")

    q = message.text.strip()
    cached = cache_get(q)
    if cached: return bot.reply_to(message, cached)

    bot.send_chat_action(message.chat.id, "typing")
    try:
        history = get_history(uid)
        messages = [{"role": "system", "content": SYSTEM_PROMPT}] + history[-HISTORY_LIMIT:] + [{"role": "user", "content": q}]
        answer = ask_llm(messages, temperature=0.3)
        push_history(uid, "user", q)
        push_history(uid, "assistant", answer)
        cache_set(q, answer)
        bot.reply_to(message, answer)
    except Exception as e:
        bot.reply_to(message, fallback_links(q))

if __name__ == "__main__":
    log.info("🚀 Бот запускается...")
    while True:
        try: bot.infinity_polling(timeout=30, long_polling_timeout=25)
        except Exception as e:
            log.error(f"Polling упал: {e}. Перезапуск через 5 сек...")
            time.sleep(5)

