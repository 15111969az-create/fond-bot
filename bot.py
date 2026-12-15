# ============================================================
# bot.py — фонд «Крым» (@fond_krym)
# Справочный помощник по правам детей-сирот (РФ + Крым)
# ============================================================

import os
import re
import json
import time
import logging
import threading

import requests
import telebot
from telebot import apihelper
from dotenv import load_dotenv

# ------------------------------------------------------------
# Настройки
# ------------------------------------------------------------
_env_path = ".env"
try:
    if "__file__" in globals():
        _env_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env")
except Exception:
    pass
load_dotenv(dotenv_path=_env_path)

BOT_TOKEN = (
    os.getenv("BOT_TOKEN")
    or os.getenv("TELEGRAM_BOT_TOKEN")
    or os.getenv("TG_BOT_TOKEN")
    or os.getenv("TOKEN")
)

ADMIN_ID = int(
    os.getenv("ADMIN_ID")
    or os.getenv("ADMIN_CHAT_ID")
    or os.getenv("ADMIN")
    or "0"
)

PUBLIC_CHANNEL = (
    os.getenv("PUBLIC_CHANNEL")
    or os.getenv("CHANNEL_ID")
    or os.getenv("CHANNEL_USERNAME")
    or os.getenv("CHANNEL")
    or "@fond_krym"
)

PRIMARY_API_KEY = os.getenv("PRIMARY_API_KEY") or os.getenv("LLM_API_KEY") or os.getenv("GROQ_API_KEY")
PRIMARY_BASE_URL = os.getenv("PRIMARY_BASE_URL") or os.getenv("LLM_URL")
PRIMARY_MODEL = os.getenv("PRIMARY_MODEL") or os.getenv("LLM_MODEL") or "glm-4.7-flash"

FALLBACK_API_KEY = os.getenv("FALLBACK_API_KEY")
FALLBACK_BASE_URL = os.getenv("FALLBACK_BASE_URL")
FALLBACK_MODEL = os.getenv("FALLBACK_MODEL") or "openai/gpt-oss-120b"

# Прокси: в Termux по умолчанию локальный 10808; в облаке можно задать PROXY_URL="" или свой
PROXY_URL = os.getenv("PROXY_URL")
if PROXY_URL is None:
    PROXY_URL = "socks5h://127.0.0.1:10808"
PROXY_URL = PROXY_URL.strip()

if PROXY_URL:
    apihelper.proxy = {"https": PROXY_URL, "http": PROXY_URL}


def _norm_url(u):
    if not u:
        return u
    u = u.strip().rstrip("/")
    if not u.endswith("/chat/completions"):
        u += "/chat/completions"
    return u


PRIMARY_BASE_URL = _norm_url(PRIMARY_BASE_URL)
FALLBACK_BASE_URL = _norm_url(FALLBACK_BASE_URL)

# ------------------------------------------------------------
# Логи
# ------------------------------------------------------------
log = logging.getLogger("fond_bot")
log.setLevel(logging.INFO)
_fmt = logging.Formatter("%(asctime)s %(levelname)s %(message)s")

_sh = logging.StreamHandler()
_sh.setFormatter(_fmt)
log.addHandler(_sh)

try:
    _fh = logging.FileHandler("bot.log", encoding="utf-8")
    _fh.setFormatter(_fmt)
    log.addHandler(_fh)
except Exception:
    pass

# ------------------------------------------------------------
# Бот
# ------------------------------------------------------------
bot = telebot.TeleBot(BOT_TOKEN)

# ------------------------------------------------------------
# Каталог законов
# ------------------------------------------------------------
with open("catalog.json", "r", encoding="utf-8") as f:
    CATALOG = json.load(f)


# ------------------------------------------------------------
# LLM: основная + резервная модель
# ------------------------------------------------------------
def _call_llm(url, api_key, model, messages, temperature, max_tokens):
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/120.0.0.0 Safari/537.36"
        ),
    }
    payload = {
        "model": model,
        "messages": messages,
        "temperature": temperature,
        "max_tokens": max_tokens,
    }
    proxies = {"https": PROXY_URL, "http": PROXY_URL} if PROXY_URL else None
    last_err = None
    for attempt in range(2):
        try:
            r = requests.post(
                url,
                headers=headers,
                json=payload,
                timeout=90,
                proxies=proxies,
            )
            r.raise_for_status()
            data = r.json()
            msg = data["choices"][0]["message"]
            content = msg.get("content") or ""
            if not content.strip():
                reason = data["choices"][0].get("finish_reason")
                raise RuntimeError(f"LLM вернула пустой ответ (finish_reason={reason})")
            return content
        except Exception as e:
            last_err = e
            if ("429" in str(e) or "1305" in str(e)) and attempt == 0:
                log.warning("LLM перегружена (429), повтор через 2 сек...")
                time.sleep(2)
                continue
            raise
    raise last_err


def ask_llm(messages, temperature=0.2, max_tokens=2000):
    if PRIMARY_API_KEY and PRIMARY_BASE_URL and PRIMARY_MODEL:
        try:
            return _call_llm(
                PRIMARY_BASE_URL, PRIMARY_API_KEY, PRIMARY_MODEL,
                messages, temperature, max_tokens
            )
        except Exception as e:
            log.warning(f"PRIMARY LLM error: {e}")

    if FALLBACK_API_KEY and FALLBACK_BASE_URL and FALLBACK_MODEL:
        try:
            return _call_llm(
                FALLBACK_BASE_URL, FALLBACK_API_KEY, FALLBACK_MODEL,
                messages, temperature, max_tokens
            )
        except Exception as e:
            log.error(f"FALLBACK LLM error: {e}")

    raise RuntimeError("Обе LLM недоступны или не настроены в .env")


# ------------------------------------------------------------
# Проверка подписки
# ------------------------------------------------------------
def is_subscribed(uid):
    try:
        member = bot.get_chat_member(PUBLIC_CHANNEL, uid)
        return member.status in ("member", "administrator", "creator")
    except Exception as e:
        log.warning(f"is_subscribed error: {e}")
        return True


# ------------------------------------------------------------
# Рейт-лимит
# ------------------------------------------------------------
_rate = {}
RATE_COOLDOWN = 2.0


def rate_ok(uid):
    now = time.time()
    last = _rate.get(uid, 0)
    if now - last < RATE_COOLDOWN:
        return False
    _rate[uid] = now
    return True


# ------------------------------------------------------------
# Кэш
# ------------------------------------------------------------
_cache = {}
CACHE_TTL = 3600


def cache_get(q):
    item = _cache.get(q)
    if not item:
        return None
    ts, ans = item
    if time.time() - ts > CACHE_TTL:
        _cache.pop(q, None)
        return None
    return ans


def cache_set(q, a):
    _cache[q] = (time.time(), a)


# ------------------------------------------------------------
# Память диалога
# ------------------------------------------------------------
_history = {}
HISTORY_LIMIT = 6
_history_lock = threading.Lock()


def get_history(uid):
    with _history_lock:
        return list(_history.get(uid, []))


def push_history(uid, role, content):
    with _history_lock:
        h = _history.setdefault(uid, [])
        h.append({"role": role, "content": content})
        if len(h) > HISTORY_LIMIT * 2:
            _history[uid] = h[-HISTORY_LIMIT * 2:]


# ------------------------------------------------------------
# Системный промпт
# ------------------------------------------------------------
SYSTEM_PROMPT = """Ты — справочный помощник фонда «Крым» (@fond_krym).
Ты помогаешь детям-сиротам, лицам из числа детей-сирот и их опекунам
в Российской Федерации и Республике Крым разбираться в правах:
жильё, выплаты, опека, образование, льготы, ЖКУ.

═══ ТВОЯ РОЛЬ ═══
Ты НЕ юрист и НЕ даёшь юридических консультаций.
Ты объясняешь общие правила, называешь нужные законы и ведомства,
даёшь ссылки на первоисточники. Окончательное решение — за юристом
фонда или уполномоченным органом.

═══ ПРАВИЛА ПРОТИВ ВЫДУМОК ═══
1. НИКОГДА не выдумывай номера статей, пунктов, даты и точные цитаты.
2. Не уверен в норме — НЕ называй её. Скажи: «Уточните точную норму
   в первоисточнике или у юриста фонда» и дай ссылку.
3. Не цитируй закон дословно, если не уверен — перескажи смысл.
4. Не придумывай названия ведомств, программ и выплат.
5. Вопрос вне темы (сироты, опека, жильё, выплаты) — вежливо откажись.

═══ ЧТО ТЫ ЗНАЕШЬ (проверенные источники) ═══

ФЕДЕРАЛЬНЫЕ АКТЫ:
• ФЗ-159 «О дополнительных гарантиях детям-сиротам» — основной закон.
  Жильё, образование, медобеспечение, выплаты.
  https://base.garant.ru/10135206/
• ФЗ-48 «Об опеке и попечительстве» — устройство в семьи, права опекунов.
  http://kremlin.ru/acts/bank/27263
• ФЗ-293 — регистрация сирот по месту жительства. http://kremlin.ru
• ФЗ-359 — выплаты студентам-сиротам. http://kremlin.ru
• Постановление КС РФ № 30-П — позиция по жилью сирот.
  http://publication.pravo.gov.ru

РЕСПУБЛИКА КРЫМ:
• Закон РК № 46-ЗРК/2014 — обеспечение жильём детей-сирот.
  https://base.garant.ru/23703863/
• Постановление Совмина Крыма № 774 — выплаты лицам 23+.
  https://base.garant.ru/411123030/
• Постановление Совмина Крыма № 89 — субвенция на жильё.
  http://publication.pravo.gov.ru/document/9100202502170003
• Постановление Совмина Крыма № 536 — оплата ЖКУ.
  http://publication.pravo.gov.ru

ПРОВЕРИТЬ САМОМУ:
• Гарант — https://base.garant.ru
• КонсультантПлюс — https://www.consultant.ru
• Официальный портал правовой информации — http://publication.pravo.gov.ru
• Правительство Крыма — https://rk.gov.ru

═══ КАК ОТВЕЧАТЬ ═══
1. Кратко, по делу, на русском, простым языком (2–4 предложения).
2. Назови 1–2 закона из списка выше, к которым относится вопрос.
3. Если вопрос про Крым — обязательно добавь Закон РК № 46-ЗРК/2014
   и/или постановления Совмина.
4. Подскажи, куда обращаться: органы опеки, соцзащита, прокуратура,
   аппарат уполномоченного по правам ребёнка.
5. В конце КАЖДОГО ответа про права/выплаты/жильё добавляй дисклеймер:

   «⚠️ Это справочная информация, а не юридическая консультация.
   По вашему случаю обратитесь к юристу фонда или в органы опеки.
   Точные нормы проверяйте по ссылкам выше.»

═══ ЧЕГО НЕ ДЕЛАТЬ ═══
• Не обещай «вам точно дадут жильё/выплату».
• Не говори «согласно ст. X…», если не уверен в номере.
• Не советуй конкретных юристов и не рекламируй услуги.
• Не обсуждай политику и не спорь с пользователем о толковании закона.
"""


# ------------------------------------------------------------
# Авто-ссылки и очистка текста
# ------------------------------------------------------------
TRIGGERS = {
    "жиль":      [("fz159", "federal"), ("rk46", "krym"), ("ks30p", "federal")],
    "квартир":   [("fz159", "federal"), ("rk46", "krym")],
    "выплат":    [("fz159", "federal"), ("fz359", "federal"), ("sm774", "krym")],
    "пособ":     [("fz159", "federal"), ("sm774", "krym")],
    "опек":      [("fz48", "federal")],
    "попечител": [("fz48", "federal")],
    "жку":       [("sm536", "krym")],
    "регистрац": [("fz293", "federal")],
    "студент":   [("fz359", "federal"), ("fz159", "federal")],
    "субвенц":   [("sm89", "krym")],
    "сирот":     [("fz159", "federal"), ("rk46", "krym")],
}


def get_refs(question: str) -> list:
    q = question.lower()
    refs = []
    for key, ids in TRIGGERS.items():
        if key in q:
            for act_id, section in ids:
                for item in CATALOG.get(section, []):
                    if item.get("id") == act_id:
                        refs.append(item)
    seen, out = set(), []
    for r in refs:
        if r["url"] not in seen:
            seen.add(r["url"])
            out.append(r)
    return out


def clean_markdown(text: str) -> str:
    if not text:
        return text
    text = re.sub(r"<think>.*?</think>", "", text, flags=re.S).strip()
    text = text.replace("**", "")
    lines = []
    for line in text.splitlines():
        stripped = line.lstrip()
        if stripped.startswith("* "):
            indent = line[:len(line) - len(stripped)]
            line = indent + "• " + stripped[2:]
        elif stripped.startswith("#"):
            line = stripped.lstrip("#").strip()
        lines.append(line)
    return "\n".join(lines)


def append_refs(answer: str, question: str) -> str:
    refs = get_refs(question)
    if not refs:
        return answer
    if any(r["url"] in answer for r in refs):
        return answer
    lines = ["\n📚 Первоисточники:"]
    for r in refs:
        lines.append(f"• {r['title']}\n  {r['url']}")
    return answer + "\n".join(lines)


def fallback_links(text):
    refs = get_refs(text)
    if not refs:
        refs = [{"title": p["title"], "url": p["url"]}
                for p in CATALOG.get("portals", [])]
    lines = ["Не удалось получить развёрнутый ответ. Официальные источники:\n"]
    for r in refs[:4]:
        lines.append(f"• {r['title']}\n  {r['url']}")
    return "\n".join(lines)


# ------------------------------------------------------------
# Хэндлеры
# ------------------------------------------------------------
@bot.message_handler(commands=["start"])
def cmd_start(message):
    uid = message.from_user.id
    if not is_subscribed(uid):
        bot.reply_to(
            message,
            f"👋 Здравствуйте!\nДля доступа подпишитесь на {PUBLIC_CHANNEL} "
            f"и нажмите /start снова."
        )
        return
    bot.reply_to(
        message,
        "✅ Доступ открыт.\n"
        "Задайте любой вопрос по правам детей-сирот (жильё, выплаты, опека).\n\n"
        "/reset — очистить память\n/laws — список законов"
    )


@bot.message_handler(commands=["reset"])
def cmd_reset(message):
    with _history_lock:
        _history.pop(message.from_user.id, None)
    bot.reply_to(message, "🧹 Память диалога очищена.")


@bot.message_handler(commands=["laws"])
def cmd_laws(message):
    lines = ["📚 Законы в базе:\n", "Федеральные:"]
    for law in CATALOG.get("federal", []):
        lines.append(f"• {law['title']}\n  {law['url']}")
    lines.append("\nКрым:")
    for law in CATALOG.get("krym", []):
        lines.append(f"• {law['title']}\n  {law['url']}")
    bot.reply_to(message, "\n".join(lines))


_drafts = {}


@bot.message_handler(commands=["post"])
def cmd_post(message):
    if message.from_user.id != ADMIN_ID:
        return
    topic = message.text.replace("/post", "", 1).strip()
    if not topic:
        return bot.reply_to(message, "Формат: /post Тема")
    try:
        draft = ask_llm(
            [
                {"role": "system",
                 "content": "Ты пишешь короткие консультации для канала фонда. "
                            "5–7 предложений. Упомяни закон."},
                {"role": "user", "content": f"Тема: {topic}"},
            ],
            temperature=0.4,
            max_tokens=1000,
        )
        _drafts[message.from_user.id] = draft
        bot.reply_to(message, f"📝 Черновик:\n\n{draft}\n\nОтправить: /publish")
    except Exception as e:
        bot.reply_to(message, f"❌ Ошибка LLM: {e}")


@bot.message_handler(commands=["publish"])
def cmd_publish(message):
    if message.from_user.id != ADMIN_ID:
        return
    draft = _drafts.pop(message.from_user.id, None)
    if not draft:
        return bot.reply_to(message, "Нет черновика. Сначала /post")
    try:
        bot.send_message(PUBLIC_CHANNEL, draft)
        bot.reply_to(message, "✅ Опубликовано!")
    except Exception as e:
        bot.reply_to(message, f"❌ Не удалось опубликовать: {e}")


@bot.message_handler(func=lambda m: m.chat.type == "private",
                     content_types=["text"])
def handle_dialog(message):
    uid = message.from_user.id
    if not is_subscribed(uid):
        return bot.reply_to(
            message, f"Подпишитесь на {PUBLIC_CHANNEL} и напишите снова."
        )
    if not rate_ok(uid):
        return bot.reply_to(message, "⏳ Слишком часто. Подождите пару секунд.")

    q = message.text.strip()
    cached = cache_get(q)
    if cached:
        return bot.reply_to(message, cached)

    bot.send_chat_action(message.chat.id, "typing")
    try:
        history = get_history(uid)
        messages = (
            [{"role": "system", "content": SYSTEM_PROMPT}]
            + history[-HISTORY_LIMIT:]
            + [{"role": "user", "content": q}]
        )
        answer = ask_llm(messages, temperature=0.2, max_tokens=2000)
        answer = clean_markdown(answer)
        if not answer or not answer.strip():
            raise RuntimeError("Пустой ответ после очистки")
        answer = append_refs(answer, q)
        push_history(uid, "user", q)
        push_history(uid, "assistant", answer)
        cache_set(q, answer)
        bot.reply_to(message, answer)
    except Exception as e:
        log.error(f"LLM error: {e}")
        bot.reply_to(message, fallback_links(q))


# ------------------------------------------------------------
# Запуск
# ------------------------------------------------------------
if __name__ == "__main__":
    log.info(
        "Config: channel=%s admin=%s primary_model=%s fallback_model=%s proxy=%s",
        PUBLIC_CHANNEL, ADMIN_ID, PRIMARY_MODEL, FALLBACK_MODEL, PROXY_URL or "нет"
    )
    if not BOT_TOKEN:
        log.error("❌ BOT_TOKEN не найден в .env")
        raise SystemExit(1)
    log.info("🚀 Бот запускается...")
    while True:
        try:
            bot.infinity_polling(timeout=30, long_polling_timeout=25)
        except Exception as e:
            log.error(f"Polling упал: {e}. Перезапуск через 5 сек...")
            time.sleep(5)
