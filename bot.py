import os
import json
import logging
import re
import time
import random
import asyncio
import html
import hashlib
import base64
import io
import calendar
import gc
import httpx
from collections import defaultdict
from contextlib import contextmanager
from datetime import datetime, timezone, timedelta

import psycopg2
from psycopg2 import pool as pg_pool
from telegram import InputFile, Update, InlineKeyboardButton, InlineKeyboardMarkup, MessageEntity, ReactionTypeEmoji, BotCommand
from telegram.ext import Application, CommandHandler, MessageHandler, ChatMemberHandler, filters, ContextTypes, CallbackQueryHandler
from telegram.error import RetryAfter, TimedOut, Forbidden
from dotenv import load_dotenv
from sticker_replies import get_random_sticker_reply, save_sticker_if_owner
from broadcast import broadcast_command, broadcast_stats_command, broadcastgc_command
from wordseek_engine import WordSeekEngine

load_dotenv()
logging.basicConfig(format="%(asctime)s - %(name)s - %(levelname)s - %(message)s", level=logging.INFO)
logger = logging.getLogger(__name__)
logging.getLogger("httpx").setLevel(logging.WARNING)

engine = WordSeekEngine()

try:
    from config import PREMIUM_EMOJIS, ButtonStyle
except ImportError:
    class ButtonStyle:
        PRIMARY = "primary"
        DANGER = "danger"
    PREMIUM_EMOJIS = {
        "kidnap": "6001154049452283936",
        "developer": "5362079447136610876",
        "channel": "6257898707551785373",
        "support": "5359622339296256165",
        "fire": "5280588940980542826",
    }

# ============================================================
# CONFIG
# ============================================================
BOT_TOKEN = os.getenv("BOT_TOKEN")
OWNER_ID = int(os.getenv("OWNER_ID", "0"))
DATABASE_URL = os.getenv("DATABASE_URL")

# Ye sirf POOL ke naam hain (asli NVIDIA model ids catalog se / NV_CHAT_MODELS, NV_SMALL_MODEL env se aate hain)
CHAT_MODEL = "nv-chat"
SUMMARY_MODEL = "nv-small"

# Group me bina tag/bina mention ke random messages ka kitne % pe reply de. 1.0 = sab pe fatak se (purana behaviour)
GROUP_REPLY_CHANCE = float(os.getenv("GROUP_REPLY_CHANCE", "1.0"))
# Kaafi din baad gayab user ko DM me yaad dilana (Nova jaisa "VPS ka kya hua?")
PROACTIVE_CHECKINS = os.getenv("PROACTIVE_CHECKINS", "1") == "1"
WELCOME_IMAGE_URL = os.getenv("WELCOME_IMAGE_URL", "https://ibb.co/7H2zgCT")
MAX_HISTORY_MESSAGES = int(os.getenv("MAX_HISTORY_MESSAGES", "20"))  # NVIDIA free tier per-request limit hai, tokens ki chinta kam; zyada context = zyada smart
SUMMARY_EVERY = int(os.getenv("SUMMARY_EVERY", "8"))
MAX_MESSAGE_AGE = 180  # Render cold-start me message late pahunchta hai, isliye 15s bahut kam tha

# Media (reply HAMESHA text me): voice note -> STT (Groq whisper; console.groq.com free key -> GROQ_API_KEY env),
# photo -> vision (chat pool ka VL model). Bina key ke polite excuse fallback â€” kabhi crash nahi.
GROQ_API_KEYS = [k.strip() for k in (os.getenv("GROQ_API_KEY") or os.getenv("GROQ_API_KEYS") or "").split(",") if k.strip()]
WHISPER_MODEL = os.getenv("WHISPER_MODEL", "whisper-large-v3").strip()
NV_ASR_URL = os.getenv("NV_ASR_URL", "").strip()      # optional: OpenAI-format /audio/transcriptions endpoint
NV_ASR_KEY = os.getenv("NV_ASR_KEY", "").strip()      # optional: NV_ASR_URL ka key (default = NVIDIA key 0)
NV_ASR_MODEL = os.getenv("NV_ASR_MODEL", "nvidia/nemotron-transcribe").strip()
VISION_MODEL = os.getenv("VISION_MODEL", "").strip()  # khali = chat pool ka VL model hi photo dekhega
MEDIA_COOLDOWN = int(os.getenv("MEDIA_COOLDOWN", "45"))  # ek user ka media (voice/photo) processing gap (spam guard)
MAX_PHOTO_BYTES = int(os.getenv("MAX_PHOTO_BYTES", str(3 * 1024 * 1024)))

# NVIDIA API key(s): NVIDIA_API_KEY (ek) ya NVIDIA_API_KEYS (comma se). Ek hi account ki key rakhna behtar hai.
NVIDIA_API_KEYS = []

# 1) Comma-separated wala (agar use kar rahe ho)
_raw_keys = os.getenv("NVIDIA_API_KEYS") or os.getenv("NVIDIA_API_KEY") or ""
for k in _raw_keys.split(","):
    k = k.strip()
    if k and k not in NVIDIA_API_KEYS:
        NVIDIA_API_KEYS.append(k)

# 2) Numbered keys: NVIDIA_API_KEY_1 ... NVIDIA_API_KEY_100
for i in range(1, 101):
    k = (os.getenv(f"NVIDIA_API_KEY_{i}") or "").strip()
    if k and k not in NVIDIA_API_KEYS:
        NVIDIA_API_KEYS.append(k)

# Gemini BACKUP keys (Google AI Studio ki AIza... wali): GEMINI_API_KEYS env (comma se) ya
# GEMINI_API_KEY_1..10, YA seedha NVIDIA_API_KEYS me hi AIza wali keys daal do â€” auto pakad lega.
GEMINI_API_KEYS = []
for k in (os.getenv("GEMINI_API_KEYS") or os.getenv("GEMINI_API_KEY") or "").split(","):
    k = k.strip()
    if k and k not in GEMINI_API_KEYS:
        GEMINI_API_KEYS.append(k)
for i in range(1, 11):
    k = (os.getenv(f"GEMINI_API_KEY_{i}") or "").strip()
    if k and k not in GEMINI_API_KEYS:
        GEMINI_API_KEYS.append(k)
for k in [x for x in NVIDIA_API_KEYS if x.startswith("AIza")]:  # AIza = Gemini key, NVIDIA pool me nahi chalengi
    NVIDIA_API_KEYS.remove(k)
    if k not in GEMINI_API_KEYS:
        GEMINI_API_KEYS.append(k)

NV_BASE = os.getenv("NV_API_BASE", os.getenv("NVIDIA_API_BASE", "https://integrate.api.nvidia.com/v1")).rstrip("/")
NVIDIA_API_BASE = NV_BASE  # <-- ye line add kar do (alias)

if not BOT_TOKEN or (not NVIDIA_API_KEYS and not GEMINI_API_KEYS):
    raise ValueError("BOT_TOKEN aur kam se kam ek NVIDIA_API_KEY_1 (nvapi-...) ya GEMINI_API_KEY (AIza-...) set karna zaroori hai!")

logger.info(f"âœ… Total {len(NVIDIA_API_KEYS)} NVIDIA API keys loaded hui!" +
            (f" (+{len(GEMINI_API_KEYS)} Gemini backup keys)" if GEMINI_API_KEYS else ""))
BOOT_TS = time.time()
_shared_http = httpx.AsyncClient(timeout=30.0, limits=httpx.Limits(max_connections=100, max_keepalive_connections=30))

IST = timezone(timedelta(hours=5, minutes=30))

# Render outbound bandwidth ka andaza (sirf bot se BAHAR jaane wala data ginta hai; inbound free hai)
_bw_delta = {"groq": 0, "voice": 0, "db": 0, "tg": 0, "other": 0}


def add_bw(kind: str, nbytes: int):
    _bw_delta[kind] = _bw_delta.get(kind, 0) + int(nbytes)


def now_ist_str() -> str:
    return datetime.now(IST).strftime("%d-%b-%Y %I:%M:%S %p IST")


# ============================================================
# NVIDIA NIM (build.nvidia.com) MODEL MANAGER
# OpenAI-compatible API: https://integrate.api.nvidia.com/v1 ; free tier me limit PER MODEL hoti hai (~40 req/min),
# isliye 3-4 chat models ko rotate karte hain taaki RPM jud jaye.
# ============================================================
ECON_START = float(os.getenv("ECON_START", "0.75"))             # NV_DAILY_REQUESTS ka itna hissa use ho jaaye toh economy mode
MAX_CONCURRENT_REQUESTS = int(os.getenv("MAX_CONCURRENT_REQUESTS", str(4 * max(1, len(NVIDIA_API_KEYS)))))  # NVIDIA free: ~5 saath-saath requests per key
NV_CONC_PER_KEY = int(os.getenv("NV_CONC_PER_KEY", "4"))  # har NVIDIA key pe max in-flight (burst ek hi key pe stack na ho, 429 kam)
MIN_DISPATCH_GAP = 0.05
DISPATCH_JITTER = 0.05
NV_RPM = int(os.getenv("NV_RPM", "35"))                         # har model ki limit (~40/min) se thoda kam
NV_POOL_SIZE = int(os.getenv("NV_POOL_SIZE", "4"))              # kitne chat models rotate karne hain
NV_DAILY_REQUESTS = int(os.getenv("NV_DAILY_REQUESTS", "0"))    # 0 = cap nahi. Credits kam hon toh set karo (dashboard dekho)
NV_MAX_WAIT = float(os.getenv("NV_MAX_WAIT", "8"))              # background ka slot-wait cap (reply dena > silence)
NV_MAX_WAIT_CHAT = float(os.getenv("NV_MAX_WAIT_CHAT", "25"))   # chat reply 429 cooldown pe bhi itna wait karegi (silent hone se better)

_last_fail = {"msg": "", "ts": 0.0}   # aakhri LLM failure ki wajah (logs, /stats, /diag me dikhegi)
_tag_stats = {}      # tag -> [requests, tokens] (aaj ke)
_reject_count = {}   # reason -> count (aaj ke)
last_reset_day = time.strftime("%Y%m%d")
_concurrency_semaphore = asyncio.Semaphore(MAX_CONCURRENT_REQUESTS)
_global_request_lock = asyncio.Lock()
_last_dispatch_time = 0.0
_key_sems: dict = {}  # key index -> per-key in-flight cap (NV_CONC_PER_KEY)


def _key_sem(k: int) -> asyncio.Semaphore:
    if k not in _key_sems:
        _key_sems[k] = asyncio.Semaphore(max(1, NV_CONC_PER_KEY))
    return _key_sems[k]

_nv = {"ready": False, "chat": [], "small": [], "catalog": []}
_nv_state = {}          # (key_idx, model) -> {"next","cool","dead","req","tok","c429"}
_nv_no_system = set()   # jin models ko system role pasand nahi (auto detect)
_nv_no_think = set()    # jin models pe enable_thinking kwarg nahi chalta (400 aaya toh auto detect)
_nv_auth_bad_until = 0.0
_nv_req_today = 0
_nv_discover_lock = asyncio.Lock()

# Catalog ke models ko "chat ke liye kitna achha" score dete hain; phir top wale ko LIVE test karke pool banate hain.
_NV_SCORE = [  # (regex, score) - upar wale zyada achhe
    (r"llama-3\.3-70b|llama-3\.1-70b|llama-4|maverick|405b", 90), (r"gpt-oss-120b", 88), (r"qwen3|qwen2\.5-72b|qwen.*(72b|235b|397b)", 86),
    (r"mistral-(large|medium|small|nemo)|mixtral-8x22b", 82), (r"deepseek", 80), (r"kimi|glm|minimax", 78),
    (r"nemotron.*(super|ultra|70b|120b|49b)", 74), (r"laguna", 55), (r"gpt-oss-20b", 70), (r"gemma", 60), (r"nemotron", 55), (r"phi", 40),
]
_NV_SMALL_HINT = re.compile(r"(\b|[-_])(1b|3b|4b|7b|8b|9b|nano|mini|small|flash|lite)(\b|[-_])", re.I)
_NV_BLACKLIST = re.compile(r"(embed|rerank|reward|guard|safety|parse|vila|clip|retriev|riva|fugatto|diffusion|flux|cosmos|whisper|asr|tts|ocr|coder|math|translate|calibration|nv-|segment|detect|decider|pii|decision)", re.I)
NV_PROBE_MAX = int(os.getenv("NV_PROBE_MAX", "16"))  # boot pe max itne candidates test honge (kai models NVIDIA ne hata diye hain, 410 Gone)
NV_PRIMARY_MODEL = os.getenv("NV_PRIMARY_MODEL", "nvidia/nemotron-3.5-super-vl-120b-a12b")  # CHAT me SIRF yahi ek smart model (baaki band = kam load, consistent awaaz)
NV_POOL_TTL = int(os.getenv("NV_POOL_TTL", "21600"))   # chuna hua pool itni der (sec) DB me yaad rahe: restart pe dobara probe nahi
_THINK_TOGGLE = re.compile(r"(nemotron|qwen3|deepseek|glm|granite|laguna)", re.I)  # in pe enable_thinking=False bhejte hain (400 aaye toh auto band)


def _nv_score(mid: str) -> int:
    for pat, sc in _NV_SCORE:
        if re.search(pat, mid, re.I):
            return sc
    return 30 if re.search(r"(instruct|chat|-it$)", mid, re.I) else 10


def _ust(unit) -> dict:
    st = _nv_state.get(unit)
    if st is None:
        st = _nv_state[unit] = {"next": 0.0, "cool": 0.0, "dead": 0.0, "req": 0, "tok": 0, "c429": 0}
    return st


def _nv_headers(k: int) -> dict:
    return {"Authorization": f"Bearer {NVIDIA_API_KEYS[k % len(NVIDIA_API_KEYS)]}", "Accept": "application/json"}


def _normalize_messages(messages: list) -> list:
    """Alag models alag roles-rules maante hain: pehla system rakho, baad ke system ko last user me jodo,
    same role ke lagataar messages merge karo, aur conversation 'user' se shuru karo."""
    sys_main = messages[0]["content"] if messages and messages[0]["role"] == "system" else None
    late = [m["content"] for i, m in enumerate(messages) if m["role"] == "system" and i != 0]
    convo = []
    for m in messages:
        if m["role"] == "system":
            continue
        if convo and convo[-1]["role"] == m["role"]:
            convo[-1]["content"] += "\n" + m["content"]
        else:
            convo.append({"role": m["role"], "content": m["content"]})
    while convo and convo[0]["role"] != "user":
        convo.pop(0)
    if late:
        if convo and convo[-1]["role"] == "user":
            convo[-1]["content"] += "\n" + "\n".join(late)
        else:
            convo.append({"role": "user", "content": "\n".join(late)})
    return ([{"role": "system", "content": sys_main}] if sys_main else []) + convo


def _merge_system(messages: list) -> list:
    sys_txt = "\n".join(m["content"] for m in messages if m["role"] == "system")
    rest = [dict(m) for m in messages if m["role"] != "system"]
    if sys_txt:
        if rest and rest[0]["role"] == "user":
            rest[0]["content"] = sys_txt + "\n\n" + rest[0]["content"]
        else:
            rest.insert(0, {"role": "user", "content": sys_txt})
    return rest


async def _nv_probe_one(mid: str, k: int = 0) -> dict:
    """Ek model ko Sneha jaise chhote prompt se test karo. Result: ok, latency, text, err."""
    body = {"model": mid, "temperature": 0.7, "max_tokens": 120,
            "messages": [{"role": "system", "content": "Tum Sneha ho, ek pyaari ladki. Hinglish (Roman script) me 1 line me jawab do."},
                         {"role": "user", "content": "hi, kaise ho?"}]}
    if _THINK_TOGGLE.search(mid):
        body["chat_template_kwargs"] = {"enable_thinking": False}
    t0 = time.time()
    try:
        r = await _shared_http.post(f"{NV_BASE}/chat/completions", headers=_nv_headers(k), json=body, timeout=30.0)
        dt = time.time() - t0
        if r.status_code == 200:
            ch = r.json()["choices"][0]
            txt = (ch["message"].get("content") or "").strip()
            txt = re.sub(r"<think>[\s\S]*?</think>", "", txt).strip()
            return {"id": mid, "ok": bool(txt), "dt": dt, "text": txt, "err": "" if txt else f"khali reply (finish={ch.get('finish_reason')})"}
        if r.status_code in (403, 404, 410):
            _ust((k, mid))["dead"] = time.time() + 24 * 3600
        return {"id": mid, "ok": False, "dt": dt, "text": "", "err": f"[{r.status_code}] {(r.text or '')[:80]}"}
    except Exception as e:
        return {"id": mid, "ok": False, "dt": time.time() - t0, "text": "", "err": f"{type(e).__name__} {str(e)[:60]}"}


async def nv_probe_pool(force: bool = False) -> list:
    """Catalog (GET /models) padho -> chat jaise models score karo -> top ko live test -> chalne wale models se pool banao.
    NV_CHAT_MODELS / NV_SMALL_MODEL env diye ho toh wahi (bina probe). Return: probe results (diag ke liye)."""
    async with _nv_discover_lock:
        if _nv["ready"] and not force:
            return []
        ids = []
        try:
            r = await _shared_http.get(f"{NV_BASE}/models", headers=_nv_headers(0), timeout=20.0)
            if r.status_code == 200:
                ids = [m["id"] for m in r.json().get("data", [])]
            else:
                _last_fail["msg"] = f"NV /models [{r.status_code}]: {r.text[:150]}"
                logger.warning(f"ðŸ“š NVIDIA catalog nahi mila: {_last_fail['msg']}")
        except Exception as e:
            _last_fail["msg"] = f"NV /models: {str(e)[:150]}"
            logger.warning(f"ðŸ“š NVIDIA catalog error: {str(e)[:150]}")
        env_chat = [m.strip() for m in os.getenv("NV_CHAT_MODELS", "").split(",") if m.strip()]
        env_small = os.getenv("NV_SMALL_MODEL", "").strip()
        results = []
        if not env_chat:
            # USER RULE: chat me sirf EK hi model â€” 120b. Boot pe 16 probe requests ki jagah sirf 1 request:
            # load/quota bachta hai, Sneha ki awaaz consistent rehti hai. Primary na chale tabhi purana full-probe fallback.
            p = None
            for k in range(len(NVIDIA_API_KEYS)):
                p = await _nv_probe_one(NV_PRIMARY_MODEL, k)
                if p["ok"]:
                    break
            if p and p["ok"]:
                chat, small = [NV_PRIMARY_MODEL], ([env_small] if env_small else [NV_PRIMARY_MODEL])
                _nv.update(chat=chat, small=small, catalog=ids, ready=True)
                if DATABASE_URL:
                    await adb(kv_set, "nv_pool", json.dumps({"chat": chat, "small": small, "catalog": ids, "ts": time.time()}))
                logger.info(f"ðŸ“š NVIDIA catalog: {len(ids)} models | chat pool: {chat[0]} (sirf yahi ek model) | small: {small[0]}")
                return [p]
            logger.warning(f"ðŸ“š Primary {NV_PRIMARY_MODEL} nahi chala ({(p or {}).get('err', '')[:70]}) â€” fallback: purana pool-probe chalega")
        if not force and not env_chat and DATABASE_URL:  # pichla chuna hua pool taaza hai toh wahi (probe me 16 requests lagti hain)
            try:
                raw = await adb(kv_get, "nv_pool")
                c = json.loads(raw) if raw else None
                if c and c.get("chat") and time.time() - c.get("ts", 0) < NV_POOL_TTL:
                    _nv.update(chat=c["chat"], small=c.get("small") or c["chat"][-1:], catalog=ids or c.get("catalog", []), ready=True)
                    logger.info(f"ðŸ“š Pool DB cache se: chat {', '.join(c['chat'])} | small {', '.join(_nv['small'])}")
                    return []
            except Exception as e:
                logger.warning(f"pool cache padhne me dikkat: {e}")
        results = []
        if env_chat:
            chat, small = env_chat, ([env_small] if env_small else env_chat[-1:])
        else:
            cands = sorted([i for i in ids if not _NV_BLACKLIST.search(i)], key=lambda i: (-_nv_score(i), i))[:NV_PROBE_MAX]
            sem = asyncio.Semaphore(3)

            async def _guard(m):
                async with sem:
                    return await _nv_probe_one(m)
            results = await asyncio.gather(*[_guard(m) for m in cands])
            good = [x for x in results if x["ok"]]
            for x in results:
                logger.info(f"ðŸ§ª probe {x['id']}: " + (f"âœ… {x['dt']:.1f}s | {x['text'][:50]!r}" if x["ok"] else f"âŒ {x['err']}"))
            good.sort(key=lambda x: (-_nv_score(x["id"]), x["dt"]))
            # CHAT pool me sirf strong models (score 70+): chhote 30b/8b models chat me ghisi-piti/ajeeb replies dete hain,
            # wo sirf background kaam (summary/gender/voice-translit) ke liye hain.
            strong = [x["id"] for x in good if _nv_score(x["id"]) >= 70]
            chat = strong[:NV_POOL_SIZE] or [good[0]["id"]]  # strong koi nahi bacha toh best-of-rest (dumb reply > silence)
            small_c = sorted([x for x in good if x["id"] not in chat], key=lambda x: x["dt"]) or sorted(good, key=lambda x: x["dt"])
            small = [env_small] if env_small else [x["id"] for x in small_c[:1]]
            if not chat:
                _last_fail["msg"] = "catalog ke koi bhi candidate model ne jawab nahi diya (sab gone/403/khali?)"
        small = small or chat[-1:]
        _nv.update(chat=chat, small=small, catalog=ids, ready=True)
        if chat and DATABASE_URL and not env_chat:
            await adb(kv_set, "nv_pool", json.dumps({"chat": chat, "small": small, "catalog": ids, "ts": time.time()}))
        logger.info(f"ðŸ“š NVIDIA catalog: {len(ids)} models | chat pool: {', '.join(chat) or 'KHALI'} | small: {', '.join(small) or 'KHALI'}")
        return results


async def nv_ensure_ready(force: bool = False):
    if not _nv["ready"] or force:
        await nv_probe_pool(force=force)


def budget_used(model=None) -> float:
    """0.0 se 1.0: NV_DAILY_REQUESTS ka kitna hissa aaj use hua (cap set nahi toh hamesha 0)."""
    return (_nv_req_today / NV_DAILY_REQUESTS) if NV_DAILY_REQUESTS > 0 else 0.0


def reset_daily_if_new_day():
    global last_reset_day, _nv_req_today
    today = time.strftime("%Y%m%d")
    if today != last_reset_day:
        _nv_req_today = 0
        for st in _nv_state.values():
            st["req"] = st["tok"] = st["c429"] = 0
        _tag_stats.clear()
        _reject_count.clear()
        last_reset_day = today
        logger.info("ðŸ”„ Naya din shuru hua, counters reset")


USER_DAILY_CAP = int(os.getenv("USER_DAILY_CAP", "60"))  # ek user ke roz ke max AI replies (0 = band). Free quota bachane ke liye
_user_day = {}  # uid -> [din, ginti, bata_diya]


def user_cap_status(uid: int):
    """(blocked, pehli_baar)"""
    if USER_DAILY_CAP <= 0 or uid == OWNER_ID:
        return False, False
    day = datetime.now(IST).strftime("%Y%m%d")
    rec = _user_day.get(uid)
    if not rec or rec[0] != day:
        rec = _user_day[uid] = [day, 0, False]
    if rec[1] >= USER_DAILY_CAP:
        first = not rec[2]
        rec[2] = True
        return True, first
    return False, False


def user_cap_count(uid: int):
    rec = _user_day.get(uid)
    if rec:
        rec[1] += 1


def llm_down() -> bool:
    """(naam purana) True = koi NVIDIA chat model chalne layak nahi (key galat ya sab models account pe available nahi)."""
    now = time.time()
    if now < _nv_auth_bad_until:
        return True
    if not _nv["ready"]:
        return False
    units = [(k, m) for k in range(len(NVIDIA_API_KEYS)) for m in _nv["chat"]]
    return bool(units) and all(_ust(u)["dead"] > now for u in units)


def ext_configured() -> bool:
    return bool(_ext_providers)


def group_throttle() -> float:
    """Budget kam bacha ho ya LLM down ho toh group ke bina-mention wale replies kam karo (DM hamesha chalta rahe)."""
    if llm_down():
        return 0.1 if ext_configured() else 0.0
    f = budget_used()
    return 1.0 if f < ECON_START else 0.5 if f < 0.9 else 0.2


async def throttle_dispatch():
    global _last_dispatch_time
    async with _global_request_lock:
        wait = MIN_DISPATCH_GAP - (time.time() - _last_dispatch_time)
        if wait > 0:
            await asyncio.sleep(wait + random.uniform(0, DISPATCH_JITTER))
        _last_dispatch_time = time.time()


async def nv_acquire(pool: str, tried: set, max_wait: float | None = None):
    """Pool me se wo (key, model) jiska slot sabse jaldi khulta hai (RPM spacing + 429 cooldown dono ginte hue);
    max_wait tak intezaar karke wapas karta hai, warna None (caller agla unit/fallback try karega)."""
    await nv_ensure_ready()
    if max_wait is None:
        max_wait = NV_MAX_WAIT
    now = time.time()
    if now < _nv_auth_bad_until:
        return None
    if NV_DAILY_REQUESTS > 0 and _nv_req_today >= NV_DAILY_REQUESTS:
        return None
    best = None
    for k in range(len(NVIDIA_API_KEYS)):
        for m in _nv[pool]:
            u = (k, m)
            st = _ust(u)
            if u in tried or st["dead"] > now:
                continue
            wait = max(0.0, st["next"] - now, st["cool"] - now)  # 429 cooldown ka wait sahi hai: uske baad window khul jaati hai
            if best is None or wait < best[0]:
                best = (wait, u)
    if best is None or best[0] > max_wait:
        return None
    wait, u = best
    st = _ust(u)
    st["next"] = max(now, st["next"]) + 60.0 / max(NV_RPM, 1)
    if wait > 0:
        await asyncio.sleep(wait)
    return u


async def call_llm(messages, *, model=None, temperature=0.8, max_tokens=400, timeout=25.0,
                   top_p=None, max_attempts=6, tag="chat"):
    """Saari LLM calls (chat, summary, fun, gender...) yahin se. model == SUMMARY_MODEL => chhota model pool, warna chat pool.
    Text return karta hai ya None."""
    global _nv_req_today, _nv_auth_bad_until
    pool = "small" if model == SUMMARY_MODEL else "chat"
    tried = set()
    bigger = set()  # jin units pe "reasoning ne tokens kha liye" wajah se max_tokens badha ke dobara try ho chuka
    req_bytes = len(json.dumps(messages, ensure_ascii=False).encode("utf-8")) + 600
    attempts = 0
    while attempts < max_attempts:
        attempts += 1
        unit = None
        # chat reply ko 429 cooldown ka bhi intezaar (user ko typing dikh rahi hai, silence se better);
        # background (summary/gender/fun) jaldi haan-kahe taaki chat ke liye slot khela rahe
        mw = NV_MAX_WAIT_CHAT if tag == "chat" else NV_MAX_WAIT
        for pl in ([pool] + (["chat"] if pool == "small" else [])):
            unit = await nv_acquire(pl, tried, max_wait=mw)
            if unit:
                break
        if unit is None:
            if not _last_fail["msg"] or time.time() - _last_fail["ts"] > 30:
                _last_fail["msg"] = "sab models cooldown me / RPM slot nahi mila"
                _last_fail["ts"] = time.time()
            break
        tried.add(unit)
        k, mid = unit
        st = _ust(unit)
        ksem = _key_sem(k)
        if ksem.locked():  # is key pe cap jitne requests already in-flight: doosri key pe spread (peak burst me 429 kam)
            continue
        msgs = _normalize_messages(messages)
        if mid in _nv_no_system:
            msgs = _merge_system(msgs)
        body = {"model": mid, "messages": msgs, "temperature": temperature,
                "max_tokens": min(max_tokens * 3, 2400) if unit in bigger else max_tokens}
        if top_p:
            body["top_p"] = top_p
        # Reasoning models (nemotron, qwen3, deepseek...) me thinking default ON hoti hai aur max_tokens kha jaati hai -> khali reply.
        if _THINK_TOGGLE.search(mid) and mid not in _nv_no_think:
            body["chat_template_kwargs"] = {"enable_thinking": False}
        reset_daily_if_new_day()
        st["req"] += 1
        _nv_req_today += 1
        add_bw("groq", req_bytes)
        t0 = time.time()
        await ksem.acquire()  # per-key in-flight slot (locked() check ke beech kisi ne le liya ho toh yahan thoda wait, release bounded hai)
        try:
            async with _concurrency_semaphore:
                await throttle_dispatch()
                r = await _shared_http.post(f"{NV_BASE}/chat/completions", headers=_nv_headers(k), json=body, timeout=timeout)
        except Exception as e:
            st["cool"] = time.time() + 15
            _last_fail["msg"] = f"{mid.split('/')[-1]}: {type(e).__name__} {str(e)[:120]}"
            _last_fail["ts"] = time.time()
            logger.warning(f"â° NV {mid} network/timeout: {_last_fail['msg']}")
            continue
        finally:
            ksem.release()
        code = r.status_code
        if code == 200:
            try:
                data = r.json()
                ch0 = data["choices"][0]
                text = (ch0["message"].get("content") or "").strip()
                finish = ch0.get("finish_reason") or ""
                tokens = int((data.get("usage") or {}).get("total_tokens") or 0)
            except Exception:
                text, tokens, finish = "", 0, ""
            st["tok"] += tokens
            ts = _tag_stats.setdefault(tag, [0, 0])
            ts[0] += 1
            ts[1] += tokens
            if text:
                dt = time.time() - t0
                if dt > 20 and len(_nv[pool]) > 1:   # is model pe abhi slow tha: agle 1.5 min doosre models pehle (37s wait users bhaga deta hai)
                    st["cool"] = time.time() + 90
                    logger.info(f"ðŸ¢ NV {mid.split('/')[-1]} slow tha ({dt:.0f}s), agle 90s doosre models pehle")
                logger.info(f"ðŸŸ¢ NV [{tag}] {mid.split('/')[-1]} | {tokens} tok | {dt:.1f}s")
                return text
            if finish == "length" and unit not in bigger:  # soch-soch me tokens khatam: isi model ko zyada tokens ke saath ek baar aur
                bigger.add(unit)
                tried.discard(unit)
                attempts -= 1
                logger.info(f"â„¹ï¸ NV {mid}: tokens soch me khatam (finish=length), max_tokens badha ke dobara")
                continue
            logger.warning(f"âš ï¸ NV [{tag}] {mid} ne khali reply diya (finish={finish or '?'}), agla model")
            st["cool"] = time.time() + 3   # single-model pool me poora bot black-out na ho
            continue
        body_txt = (r.text or "")[:200]
        _last_fail["msg"] = f"{mid.split('/')[-1]} [{code}]: {body_txt}"
        _last_fail["ts"] = time.time()
        if code == 401:
            _nv_auth_bad_until = time.time() + 300
            logger.error(f"ðŸš« NVIDIA API key galat/expire (401): {body_txt}")
            break
        elif code == 429:
            try:
                wait = float(r.headers.get("retry-after", 20))
            except Exception:
                wait = 20.0
            st["cool"] = time.time() + min(max(wait, 5.0), 120.0)
            st["c429"] += 1
            logger.warning(f"ðŸš« NV {mid} 429 (rate limit), {st['cool'] - time.time():.0f}s cooldown")
        elif code in (403, 404, 410):  # 410 = model NVIDIA ne hata diya (Gone)
            if st["dead"] < time.time():
                logger.error(f"ðŸš« NV {mid} [{code}] available nahi (gone/no access), 24 ghante ke liye hata diya: {body_txt[:100]}")
            st["dead"] = time.time() + 24 * 3600
        elif code == 400:
            if "chat_template_kwargs" in body and mid not in _nv_no_think:
                _nv_no_think.add(mid)  # ye kwarg is model pe nahi chala: aage hamesha bina kwarg ke
                tried.discard(unit)
                attempts -= 1  # ye koi asli failure nahi, dobara try free
                logger.info(f"â„¹ï¸ {mid}: enable_thinking nahi chala ({body_txt[:80]}), ab bina uske bhejunga")
                continue
            if "system" in body_txt.lower() and mid not in _nv_no_system:
                _nv_no_system.add(mid)  # is model ko system role nahi chahiye: dobara try (system ko user me jod ke)
                tried.discard(unit)
                attempts -= 1  # ye koi asli failure nahi, dobara try free
                logger.info(f"â„¹ï¸ {mid}: system role nahi maanta, ab merge karke bhejunga")
                continue
            st["cool"] = time.time() + 30
            logger.warning(f"âš ï¸ NV {mid} 400: {body_txt}")
        else:
            st["cool"] = time.time() + 15
            logger.warning(f"âš ï¸ NV {mid} [{code}]: {body_txt}")
    logger.warning(f"â³ [{tag}] NVIDIA: koi model kaam nahi aaya | aakhri error: {_last_fail['msg'] or 'koi nahi (sab models cooldown me / RPM slot nahi mila)'}")
    if _ext_providers:  # NV sab fail: Gemini/EXT backup try â€” 429 pe bhi reply milega, typing ke baad silence nahi
        text = await call_external(messages, temperature=temperature, max_tokens=min(max_tokens, 500), top_p=top_p)
        if text:
            logger.info(f"â†ªï¸ Backup provider ne [{tag}] ka jawab diya")
            return text
    return None


# ============================================================
# EMOJI / TEXT CLEANING
# ============================================================
CHAT_PREMIUM_EMOJIS = {
    "ðŸ™": "6059691494464294436",
    "ðŸ˜ª": "5998863839746070871",
    "ðŸ”¥": "5998905410734529922",
    "ðŸ˜¦": "6001118779180849174",
    "ðŸ¤¥": "6037218073793007354",
    "ðŸ˜´": "5215224877379779914",
    "â¤ï¸": "6077843336222219470",
    "ðŸ¥°": "6077912377821501374",
    "ðŸ¤—": "6075816433781054015",
    "ðŸ¤©": "6075359633944352264",
    "ðŸ˜Š": "5348497377567206779",
    "ðŸ‘‘": "6156698214222272110",
    # Har jagah premium emojis: ye IDs welcome/admin/dance messages me already chal rahe hain (proven), ab chat me bhi
    "âœ¨": "6143155267509948558",
    "ðŸŽ‰": "5801018335919347111",
    "ðŸŒ¸": "6332617871348210023",
    "ðŸ˜˜": "6318642082126763758",
    "ðŸ¥¹": "5371007876691138460",
    "ðŸ˜¡": "5372811453717813644",
    "â˜ºï¸": "5427161992811004191",
    "ðŸ’ƒ": "5161221487608201804",
}
# Prompt me sirf wahi emojis jo premium map me hain (pehle âœ…ðŸ¼âš¡ðŸ’¬ bol deta tha jo hamesha delete ho jaate the)
PROMPT_EMOJIS = [e for e in CHAT_PREMIUM_EMOJIS if e != "ðŸ‘‘"]

_EMOJI_FALLBACK_MAP = {
    "ðŸ˜€": "ðŸ˜Š", "ðŸ˜ƒ": "ðŸ˜Š", "ðŸ˜„": "ðŸ˜Š", "ðŸ˜": "ðŸ˜Š", "ðŸ™‚": "ðŸ˜Š", "â˜º": "ðŸ˜Š", "ðŸ˜…": "ðŸ˜Š", "ðŸ˜‡": "ðŸ˜Š",
    "ðŸ˜": "ðŸ¥°", "ðŸ˜˜": "ðŸ¥°", "ðŸ’•": "â¤ï¸", "ðŸ’–": "â¤ï¸", "ðŸ’—": "â¤ï¸", "ðŸ’“": "â¤ï¸", "ðŸ’ž": "â¤ï¸", "ðŸ’‹": "ðŸ˜˜", "ðŸ˜š": "ðŸ˜˜", "ðŸ˜—": "ðŸ˜˜",
    "ðŸ˜¢": "ðŸ˜ª", "ðŸ˜­": "ðŸ˜ª", "ðŸ¥º": "ðŸ¥¹", "ðŸ˜©": "ðŸ˜ª", "ðŸ˜«": "ðŸ˜ª", "ðŸ˜¥": "ðŸ˜ª",
    "ðŸ˜": "ðŸ¤¥", "ðŸ˜œ": "ðŸ¤¥", "ðŸ˜‰": "ðŸ¤¥", "ðŸ˜‚": "ðŸ¤¥", "ðŸ¤£": "ðŸ¤¥", "ðŸ¤”": "ðŸ¤¥", "ðŸ˜Ž": "ðŸ¤¥", "ðŸ¤­": "ðŸ¤¥",
    "ðŸ™Œ": "ðŸ™", "ðŸ¤²": "ðŸ™", "ðŸ’¤": "ðŸ˜´", "ðŸ˜®": "ðŸ˜¦", "ðŸ˜²": "ðŸ˜¦", "ðŸ˜³": "ðŸ˜¦", "ðŸ™„": "ðŸ˜¦", "ðŸ«¢": "ðŸ˜¦",
    "ðŸ¥³": "ðŸŽ‰", "ðŸŽŠ": "ðŸŽ‰", "ðŸŒ¹": "ðŸŒ¸", "ðŸŒ»": "ðŸŒ¸", "ðŸŒº": "ðŸŒ¸", "ðŸ˜¤": "ðŸ˜¡", "ðŸ˜ ": "ðŸ˜¡",
}
_SINGLE_EMOJI = re.compile("[\U0001F300-\U0001FAFF\u2600-\u27BF\U0001F1E6-\U0001F1FF\u2B50\u2B55][\uFE0F]?")
_ALLOWED_NORM = {k.replace("\uFE0F", ""): k for k in CHAT_PREMIUM_EMOJIS}
_last_used_emoji = {}


def sanitize_reply_emojis(text: str, user_id: int | None = None) -> str:
    if not text:
        return text
    text = text.replace("\u200d", "")
    kept = {"done": False}

    def _replace(m):
        base = m.group(0).replace("\uFE0F", "")
        base = _EMOJI_FALLBACK_MAP.get(base, base).replace("\uFE0F", "")
        key = _ALLOWED_NORM.get(base)
        if not key or kept["done"]:
            return ""
        kept["done"] = True
        return key

    result = _SINGLE_EMOJI.sub(_replace, text)
    result = re.sub(r"[ \t]{2,}", " ", result).strip()
    if user_id is not None:
        used = next((e for e in CHAT_PREMIUM_EMOJIS if e in result), None)
        if used:
            if _last_used_emoji.get(user_id) == used:
                # wahi emoji lagatar? hata do (random doosra lagane se matlab bigad jaata tha, jaise chill pe ðŸ˜ª)
                result = re.sub(r"[ \t]{2,}", " ", result.replace(used, "", 1)).strip()
                _last_used_emoji.pop(user_id, None)
            else:
                _last_used_emoji[user_id] = used
    return result


_POSSESSIVE = {"mera", "tera", "tumhara", "uska", "apna", "mere", "tere", "tumhare", "uske", "apne", "meri", "teri", "tumhari", "uski", "aapka", "aapke"}
_MALE = r"(?:bhai|bhaiya|bro|bruh|dude|boss|buddy)"


def strip_hallucinated_patterns(text: str) -> str:
    if not text:
        return text
    text = re.sub(r"\s*\([^)]{25,120}\)\s*", " ", text).strip()
    text = re.sub(r"\s*\[[^\]]{15,120}\]\s*", " ", text).strip()
    # sirf 'address' wale bhai/bro hatao, "mera bhai" jaise real use nahi
    text = re.sub(rf"(?i)\b(hey|hi|hii|hello|oye|yo)[\s,]+{_MALE}\b[\s,]*", r"\1 ", text)
    text = re.sub(rf"(?i)^{_MALE}\b[\s,]+", "", text)
    text = re.sub(rf"(?i),\s*{_MALE}\b", "", text)

    def _trail(m):
        prev = re.findall(r"[a-zA-Z]+", text[:m.start()])
        return m.group(0) if prev and prev[-1].lower() in _POSSESSIVE else ""
    text = re.sub(rf"(?i)\s+{_MALE}\b(?=[\s!?.]*$)", _trail, text)
    return re.sub(r"[ \t]{2,}", " ", text).strip()


def remove_duplicated_reply_content(text: str) -> str:
    if not text or len(text) < 20:
        return text
    s = text.strip()
    n = len(s)
    mid = n // 2
    for sp in range(max(mid - 15, 1), min(mid + 16, n)):
        a, b = s[:sp].strip(), s[sp:].strip()
        if len(a) > 10 and a == b:
            return a
    sentences = re.split(r"(?<=[.?!])\s+", s)
    out = []
    for x in sentences:
        x = x.strip()
        if not x:
            continue
        if out and out[-1].lower().rstrip(".?!") == x.lower().rstrip(".?!"):
            continue
        out.append(x)
    return " ".join(out)


_STOPWORDS = {"aap", "aapka", "aapki", "aapke", "aapko", "aapse", "aapne", "hain", "kijiye", "kijiyega", "bataiye", "boliye",
              "batayenge", "bolo", "batao", "hello", "hii", "hey", "naya", "nayi", "baar", "dekh", "dekhiye", "ji", "nhi",
              "hoon", "hoga", "hogi", "karke", "karenge", "apne", "apna", "apni", "sunao", "suno", "sunke", "sunna",
              "aaj", "kaisa", "kaisi", "wala", "wali", "phir", "fir", "lekin", "par", "yahan", "wahan", "sirf", "bahut", "bohot",
              "theek", "acha", "accha", "arre", "hmm", "haan", "chalo", "chal", "raha", "rahi", "rahe", "karo", "karte", "karna",
              "kiya", "hota", "hoti", "lagta", "lagti", "sach", "mujhe", "tumko", "humko", "hai", "ho", "hoon", "tha", "thi", "the", "aur", "ka", "ki", "ke", "ko", "se", "me", "mein", "toh", "to",
              "bhi", "kya", "kaise", "tum", "tumhe", "mera", "meri", "mere", "tumhara", "tumhari", "and", "for", "you",
              "your", "my", "just", "abhi", "thoda", "yaar", "nahi", "bas", "kuch", "koi", "hum", "main"}


def _content_words(t):
    return {w for w in re.findall(r"[a-zA-Z]+", t.lower()) if len(w) > 2 and w not in _STOPWORDS}


def reply_repeats_recent_topic(reply, history, min_shared=4, skip=frozenset()) -> bool:
    if not reply or not history:
        return False
    recent = [m.get("content", "") for m in history[-6:] if m.get("role") == "assistant"]
    new = _content_words(reply) - skip
    return len(new) >= min_shared and any(len(new & _content_words(o)) >= min_shared for o in recent)


def cap_reply_sentences(text: str, max_sentences: int = 6, max_chars: int = 800) -> str:
    """Zyada lamba ho toh poore sentences hata ke chhota karo (beech vakya me nahi kaatna)."""
    if not text:
        return text
    units = []
    for line in (ln.strip() for ln in text.split("\n") if ln.strip()):
        units.extend(p.strip() for p in re.split(r"(?<=[.?!])\s+", line) if p.strip())
    units = units[:max_sentences]
    while len(units) > 1 and len(" ".join(units)) > max_chars:
        units.pop()
    out = " ".join(units)
    if len(out) > max_chars:  # ek hi bahut lamba sentence: aakhri option
        cut = out[:max_chars]
        out = cut[:max(cut.rfind(" "), 40)].rstrip(",;:") + "..."
    return out


def clean_reply_text(text: str, user_id: int | None = None) -> str:
    if not text:
        return text
    text = re.sub(r"(?im)^(user says|need reply|language|context)\s*:.*$", "", text).strip()
    text = re.sub(r"\s*[â€”â€“]\s*", ", ", text)          # em/en dash -> comma (hyphen wale words safe)
    text = re.sub(r"\s+-\s+", ", ", text)
    text = re.sub(r"^[\-â€¢*,\s]+", "", text)
    text = re.sub(r"[,\s]+$", "", text) if text.endswith(",") else text.strip()
    text = re.sub(r" {2,}", " ", text)
    return sanitize_reply_emojis(text, user_id=user_id)


def clean_leaked_template_fragments(reply: str) -> str:
    if not reply:
        return reply
    c = re.sub(r"\s*\[[^\]]{0,60}\]\s*$", "", reply).strip()
    c = re.sub(r"\s*\[[^\[\]]{0,60}$", "", c).strip()
    return c or reply


def strip_echoed_user_message(reply: str, user_message: str) -> str:
    """Sirf tab hatao jab model ne user ka POORA lamba message copy karke newline/colon ke baad jawab likha ho.
    (Pehle 'Employees' jaise 1 word pe bhi reply ka pehla word kaat deta tha: 'Employees ke baare me...' -> 'ke baare me...')"""
    if not reply or not user_message:
        return reply
    r, u = reply.strip(), user_message.strip()
    if len(u.split()) < 4 or not r.lower().startswith(u.lower()):
        return reply
    rest = r[len(u):]
    if rest[:1] in ("\n", ":", "|") or rest.lstrip()[:1] in ("-", "â€”", ":"):
        rem = rest.lstrip("-â€”:|,.\n ").strip()
        return rem or reply
    return reply


BOT_LIKE_PHRASES = ["main aapki madad", "main aapki sahayata", "i am an ai", "i am a bot", "as an ai",
                    "as a language model", "language model", "i'm an ai", "kaise madad kar sakti",
                    "i can't help", "i cannot help", "can't assist", "cannot assist", "i can't comply", "i'm sorry, but", "sorry, but i can't", "i won't be able to"]


def has_devanagari(t: str) -> bool:
    return sum(1 for ch in t if "\u0900" <= ch <= "\u097F") >= 3


def reply_reuses_stuck_word(reply, history, skip=frozenset()) -> bool:
    """Pichle 3 replies me jo kaam ka word 2+ baar aaya, wo naye reply me phir aaye toh atka hua (coffee/plan jaisa)."""
    recent = [m.get("content", "") for m in (history or [])[-6:] if m.get("role") == "assistant"][-3:]
    if len(recent) < 2:
        return False
    counts = {}
    for r in recent:
        for w in {w for w in _content_words(r) if len(w) >= 5}:
            counts[w] = counts.get(w, 0) + 1
    stuck = {w for w, c in counts.items() if c >= 2}
    return bool((stuck - skip) & _content_words(reply))


_TU_RE = re.compile(r"(?i)\b(?:tu|tum|tera|teri|tere|tujhe|tujhse|tumhara|tumhari|tumhare|tumhe|tumko|tumse|tumne|tumlog)\b"
                    r"|\b(?:kaise|kaisi|kahan)\s+ho\b|\b(?:rahe|rahi)\s+ho\b|\baap\b[^.?!]{0,25}\bho\b")
_OVERUSED = {"coffee", "cofee", "coffe", "cafe", "plan", "plans", "music", "gaane", "gaana", "gana", "song", "songs",
             "netflix", "movie", "movies", "rom"}


def reply_uses_overused_topic(reply, user_message, history) -> bool:
    said = set(re.findall(r"[a-z]+", reply.lower())) & _OVERUSED
    if not said:
        return False
    user_text = " ".join([user_message] + [m.get("content", "") for m in (history or [])[-6:] if m.get("role") == "user"])
    return bool(said - set(re.findall(r"[a-z]+", user_text.lower())))  # user ne khud na bola ho toh hi reject


def reject_reason(reply, user_message, history, allow_tu=False, allow_repeat=False):
    if not reply:
        return "empty"
    low = reply.lower()
    if any(p in low for p in BOT_LIKE_PHRASES):
        return "bot_like"
    if has_devanagari(reply) and not has_devanagari(user_message):
        return "devanagari"
    if not allow_tu and _TU_RE.search(reply):
        return "tu_form"
    if reply_uses_overused_topic(reply, user_message, history):
        return "overused"
    skip = _content_words(" ".join([user_message] + [m.get("content", "") for m in (history or [])[-6:] if m.get("role") == "user"]))
    if not allow_repeat and len(reply.split()) < 3 and len(user_message.split()) >= 5 and not _GREET_RE.match(user_message):
        return "short"  # lambe message pe "hm/ok" jaise 1-2 word ka rukha jawab (chhoti natural line allowed)
    if not allow_repeat and (reply_repeats_recent_topic(reply, history, skip=skip) or reply_reuses_stuck_word(reply, history, skip=skip)):
        return "repeat"
    return None


def humanize_reply(text: str) -> str:
    """Insaan aakhir me full stop nahi lagate aur hamesha Capital se shuru nahi karte."""
    t = (text or "").strip()
    t = re.sub(r"(?<!\.)\.(?!\.)(\s*[^\w\s]*)$", r"\1", t).strip()
    if t and t[0].isupper() and not re.match(r"^(I|I'm|I'll|OK|AI|Python|Telegram)\b", t) and random.random() < 0.55:
        t = t[0].lower() + t[1:]
    return t


def postprocess_reply(text: str, user_message: str, user_id: int) -> str:
    text = re.sub(r"<think[\s\S]*?</think>", "", text, flags=re.IGNORECASE)
    text = re.sub(r"<think[\s\S]*", "", text, flags=re.IGNORECASE).strip()
    text = text.replace("\u2011", "-").replace("\u00a0", " ").replace("â€œ", '"').replace("â€", '"').replace("â€˜", "'").replace("â€™", "'")
    text = re.sub(r"\*\*(.*?)\*\*", r"\1", text)
    text = re.sub(r"(?<!\w)\*(.*?)\*(?!\w)", r"\1", text)
    text = text.strip().strip("`")
    text = strip_echoed_user_message(text, user_message)
    text = clean_leaked_template_fragments(text)
    text = strip_hallucinated_patterns(text)
    text = clean_reply_text(text, user_id=user_id)
    text = remove_duplicated_reply_content(text)
    return humanize_reply(cap_reply_sentences(text))


# ============================================================
# DATABASE (pool + retry; blocking calls ko asyncio.to_thread se chalao)
# ============================================================
_pool = None


def get_db_conn():
    # purane modules (broadcast.py wagairah) ke liye raw connection, pehle jaisa
    if not DATABASE_URL:
        return None
    return psycopg2.connect(DATABASE_URL)


def _get_pool():
    global _pool
    if _pool is None and DATABASE_URL:
        _pool = pg_pool.ThreadedConnectionPool(1, int(os.getenv("DB_POOL_MAX", "8")), DATABASE_URL, connect_timeout=10)
    return _pool


@contextmanager
def db_cursor():
    p = _get_pool()
    if p is None:
        raise RuntimeError("DATABASE_URL set nahi hai")
    conn = p.getconn()
    bad = bool(conn.closed)
    try:
        cur = conn.cursor()
        try:
            yield cur
            conn.commit()
        finally:
            cur.close()
    except (psycopg2.OperationalError, psycopg2.InterfaceError):
        bad = True
        raise
    except Exception:
        try:
            conn.rollback()
        except Exception:
            bad = True
        raise
    finally:
        p.putconn(conn, close=bad)


def db_exec(sql, params=(), fetch=None):
    if not DATABASE_URL:
        return None
    for attempt in (1, 2):
        try:
            with db_cursor() as c:
                c.execute(sql, params)
                if fetch == "one":
                    return c.fetchone()
                if fetch == "all":
                    return c.fetchall()
                return None
        except (psycopg2.OperationalError, psycopg2.InterfaceError):
            if attempt == 2:
                raise


adb = asyncio.to_thread


def init_db():
    if not DATABASE_URL:
        logger.warning("DATABASE_URL nahi mila, PostgreSQL skip ho raha hai.")
        return
    try:
        stmts = [
            "CREATE TABLE IF NOT EXISTS user_memory (user_id BIGINT PRIMARY KEY, summary TEXT, updated_at REAL)",
            "CREATE TABLE IF NOT EXISTS broadcast_users (user_id BIGINT PRIMARY KEY, started_at REAL)",
            "CREATE TABLE IF NOT EXISTS active_groups (chat_id BIGINT PRIMARY KEY, title TEXT, added_at REAL)",
            "CREATE TABLE IF NOT EXISTS conversation_history (user_id BIGINT PRIMARY KEY, history_json TEXT, updated_at REAL)",
            "CREATE TABLE IF NOT EXISTS saved_stickers (file_unique_id TEXT PRIMARY KEY, file_id TEXT, emoji TEXT, set_name TEXT)",
            "CREATE TABLE IF NOT EXISTS bio_warnings (user_id BIGINT PRIMARY KEY, checked INTEGER DEFAULT 0, warn_count INTEGER DEFAULT 0, updated_at REAL)",
            "CREATE TABLE IF NOT EXISTS user_state (user_id BIGINT PRIMARY KEY, last_seen DOUBLE PRECISION, last_checkin DOUBLE PRECISION DEFAULT 0, blocked INTEGER DEFAULT 0)",
            "CREATE TABLE IF NOT EXISTS user_gender (user_id BIGINT PRIMARY KEY, gender TEXT, source TEXT)",
            "CREATE TABLE IF NOT EXISTS bw_month (month TEXT PRIMARY KEY, groq BIGINT DEFAULT 0, voice BIGINT DEFAULT 0, db BIGINT DEFAULT 0, tg BIGINT DEFAULT 0, other BIGINT DEFAULT 0)",
            "CREATE TABLE IF NOT EXISTS kv_store (k TEXT PRIMARY KEY, v TEXT, ts DOUBLE PRECISION)",
            "CREATE TABLE IF NOT EXISTS bot_heartbeat (id INTEGER PRIMARY KEY, ts DOUBLE PRECISION, rss_mb DOUBLE PRECISION)",
            "CREATE TABLE IF NOT EXISTS bot_events (id BIGSERIAL PRIMARY KEY, ts DOUBLE PRECISION, kind TEXT, info TEXT)",
            "CREATE TABLE IF NOT EXISTS user_stats (user_id BIGINT PRIMARY KEY, msgs INTEGER DEFAULT 0, streak INTEGER DEFAULT 0, best INTEGER DEFAULT 0, last_day TEXT)",
            "CREATE TABLE IF NOT EXISTS group_activity (chat_id BIGINT, user_id BIGINT, name TEXT, total INTEGER DEFAULT 0, today INTEGER DEFAULT 0, day TEXT, last_seen DOUBLE PRECISION, PRIMARY KEY (chat_id, user_id))",
            "CREATE TABLE IF NOT EXISTS economy (user_id BIGINT PRIMARY KEY, coins BIGINT DEFAULT 500, last_daily TEXT DEFAULT '', daily_streak INTEGER DEFAULT 0, last_rob DOUBLE PRECISION DEFAULT 0, robs_won INTEGER DEFAULT 0, robs_lost INTEGER DEFAULT 0, total_earned BIGINT DEFAULT 0, updated_at REAL)",
        ]
        for s in stmts:
            db_exec(s)
        db_exec("ALTER TABLE economy ADD COLUMN IF NOT EXISTS name TEXT")   # purane economy table me naam ka column
        if os.path.exists("stickers.json"):
            try:
                with open("stickers.json", "r", encoding="utf-8") as f:
                    old = json.load(f)
                for st in old or []:
                    db_exec("INSERT INTO saved_stickers (file_unique_id, file_id, emoji, set_name) VALUES (%s,%s,%s,%s) ON CONFLICT DO NOTHING",
                            (st.get("file_unique_id"), st.get("file_id"), st.get("emoji"), st.get("set_name")))
                os.rename("stickers.json", "stickers.json.bak")
                logger.info(f"âœ… Migrated {len(old or [])} stickers to PostgreSQL!")
            except Exception as e:
                logger.error(f"Sticker migration error: {e}")
        logger.info("âœ… PostgreSQL Connected!")
    except Exception as e:
        logger.error(f"DB Connection error: {e}")


def get_user_summary(user_id: int) -> str:
    try:
        row = db_exec("SELECT summary FROM user_memory WHERE user_id=%s", (user_id,), "one")
        return row[0] if row and row[0] else ""
    except Exception as e:
        logger.error(f"âŒ DB Fetch Failed for {user_id}: {e}")
        return ""


def save_user_summary(user_id: int, summary: str):
    try:
        t = time.time()
        add_bw("db", len(summary) + 300)
        db_exec("INSERT INTO user_memory (user_id, summary, updated_at) VALUES (%s,%s,%s) "
                "ON CONFLICT (user_id) DO UPDATE SET summary=%s, updated_at=%s", (user_id, summary, t, summary, t))
    except Exception as e:
        logger.error(f"âŒ DB Save Failed for {user_id}: {e}")


def delete_user_data(user_id: int):
    try:
        db_exec("DELETE FROM user_memory WHERE user_id=%s", (user_id,))
        db_exec("DELETE FROM conversation_history WHERE user_id=%s", (user_id,))
        db_exec("DELETE FROM user_gender WHERE user_id=%s", (user_id,))
        db_exec("DELETE FROM user_stats WHERE user_id=%s", (user_id,))
    except Exception as e:
        logger.error(f"delete_user_data fail {user_id}: {e}")


def load_conversation_history_from_db(user_id: int) -> list:
    try:
        row = db_exec("SELECT history_json FROM conversation_history WHERE user_id=%s", (user_id,), "one")
        return json.loads(row[0]) if row and row[0] else []
    except Exception as e:
        logger.error(f"âŒ History DB Fetch Failed for {user_id}: {e}")
        return []


def save_conversation_history_to_db(user_id: int, history: list):
    try:
        j, t = json.dumps(history), time.time()
        add_bw("db", len(j) + 300)
        db_exec("INSERT INTO conversation_history (user_id, history_json, updated_at) VALUES (%s,%s,%s) "
                "ON CONFLICT (user_id) DO UPDATE SET history_json=%s, updated_at=%s", (user_id, j, t, j, t))
    except Exception as e:
        logger.error(f"âŒ History DB Save Failed for {user_id}: {e}")


def _get_bio_state_sync(user_id: int) -> tuple:
    try:
        row = db_exec("SELECT checked, warn_count FROM bio_warnings WHERE user_id=%s", (user_id,), "one")
        return (bool(row[0]), row[1]) if row else (False, 0)
    except Exception as e:
        logger.warning(f"bio_state fetch fail {user_id}: {e}")
        return (False, 0)


async def get_bio_state_async(user_id: int) -> tuple:
    return await adb(_get_bio_state_sync, user_id)


def _save_bio_state_sync(user_id: int, checked: bool, warn_count: int):
    try:
        t = time.time()
        db_exec("INSERT INTO bio_warnings (user_id, checked, warn_count, updated_at) VALUES (%s,%s,%s,%s) "
                "ON CONFLICT (user_id) DO UPDATE SET checked=%s, warn_count=%s, updated_at=%s",
                (user_id, int(checked), warn_count, t, int(checked), warn_count, t))
    except Exception as e:
        logger.warning(f"bio_state save fail {user_id}: {e}")


async def save_bio_state_async(user_id: int, checked: bool, warn_count: int):
    await adb(_save_bio_state_sync, user_id, checked, warn_count)


def _save_broadcast_user_sync(user_id: int):
    try:
        db_exec("INSERT INTO broadcast_users (user_id, started_at) VALUES (%s,%s) ON CONFLICT (user_id) DO NOTHING",
                (user_id, time.time()))
    except Exception:
        pass


async def save_broadcast_user_async(user_id: int):
    if DATABASE_URL:
        await adb(_save_broadcast_user_sync, user_id)


def save_active_group(chat_id: int, title: str):
    try:
        db_exec("INSERT INTO active_groups (chat_id, title, added_at) VALUES (%s,%s,%s) "
                "ON CONFLICT (chat_id) DO UPDATE SET title=%s", (chat_id, title, time.time(), title))
    except Exception:
        pass


async def save_active_group_async(chat_id: int, title: str):
    if DATABASE_URL:
        await adb(save_active_group, chat_id, title)


def delete_active_group(chat_id: int):
    try:
        db_exec("DELETE FROM active_groups WHERE chat_id=%s", (chat_id,))
    except Exception as e:
        logger.warning(f"delete_active_group fail for {chat_id}: {e}")


async def delete_active_group_async(chat_id: int):
    if DATABASE_URL:
        await adb(delete_active_group, chat_id)


def get_all_active_groups() -> list:
    try:
        return db_exec("SELECT chat_id, title FROM active_groups", (), "all") or []
    except Exception as e:
        logger.warning(f"get_all_active_groups fail: {e}")
        return []


def touch_user_state(user_id: int, now: float):
    try:
        db_exec("INSERT INTO user_state (user_id, last_seen, last_checkin, blocked) VALUES (%s,%s,0,0) "
                "ON CONFLICT (user_id) DO UPDATE SET last_seen=%s, blocked=0", (user_id, now, now))
    except Exception as e:
        logger.warning(f"touch_user_state fail: {e}")


def get_last_seen(user_id: int):
    try:
        row = db_exec("SELECT last_seen FROM user_state WHERE user_id=%s", (user_id,), "one")
        return row[0] if row else None
    except Exception:
        return None


def get_gender_db(user_id: int):
    try:
        return db_exec("SELECT gender, source FROM user_gender WHERE user_id=%s", (user_id,), "one")
    except Exception:
        return None


def save_gender_db(user_id: int, gender: str, source: str):
    try:
        # guess kabhi user ke khud bataye gender ko overwrite nahi karega
        db_exec("INSERT INTO user_gender (user_id, gender, source) VALUES (%s,%s,%s) ON CONFLICT (user_id) DO UPDATE "
                "SET gender=EXCLUDED.gender, source=EXCLUDED.source WHERE user_gender.source <> 'stated' OR EXCLUDED.source = 'stated'",
                (user_id, gender, source))
    except Exception as e:
        logger.warning(f"save_gender fail: {e}")


def load_stats_db(user_id: int):
    try:
        row = db_exec("SELECT msgs, streak, best, last_day FROM user_stats WHERE user_id=%s", (user_id,), "one")
        return {"msgs": row[0], "streak": row[1], "best": row[2], "last_day": row[3] or ""} if row else None
    except Exception as e:
        logger.warning(f"load_stats fail: {e}")
        return None


def save_stats_db(user_id: int, st: dict):
    try:
        db_exec("INSERT INTO user_stats (user_id, msgs, streak, best, last_day) VALUES (%s,%s,%s,%s,%s) ON CONFLICT (user_id) DO UPDATE "
                "SET msgs=EXCLUDED.msgs, streak=EXCLUDED.streak, best=EXCLUDED.best, last_day=EXCLUDED.last_day",
                (user_id, st["msgs"], st["streak"], st["best"], st["last_day"]))
    except Exception as e:
        logger.warning(f"save_stats fail: {e}")


# ---------- Economy (coins / daily / rob / slots) ----------
def load_econ_db(user_id: int):
    try:
        row = db_exec("SELECT coins, last_daily, daily_streak, last_rob, robs_won, robs_lost, total_earned, name FROM economy WHERE user_id=%s",
                      (user_id,), "one")
        return {"coins": row[0], "last_daily": row[1] or "", "daily_streak": row[2], "last_rob": row[3] or 0.0,
                "robs_won": row[4], "robs_lost": row[5], "total_earned": row[6] or 0, "name": row[7] or ""} if row else None
    except Exception as e:
        logger.warning(f"load_econ fail: {e}")
        return None


def save_econ_db(user_id: int, e: dict):
    try:
        db_exec("INSERT INTO economy (user_id, coins, last_daily, daily_streak, last_rob, robs_won, robs_lost, total_earned, name, updated_at) "
                "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) ON CONFLICT (user_id) DO UPDATE SET coins=EXCLUDED.coins, last_daily=EXCLUDED.last_daily, "
                "daily_streak=EXCLUDED.daily_streak, last_rob=EXCLUDED.last_rob, robs_won=EXCLUDED.robs_won, robs_lost=EXCLUDED.robs_lost, "
                "total_earned=EXCLUDED.total_earned, name=EXCLUDED.name, updated_at=EXCLUDED.updated_at",
                (user_id, e["coins"], e["last_daily"], e["daily_streak"], e["last_rob"], e["robs_won"], e["robs_lost"],
                 e["total_earned"], e.get("name") or "", time.time()))
    except Exception as e:
        logger.warning(f"save_econ fail: {e}")


def get_rich_db(limit: int = 8):
    try:
        return db_exec("SELECT user_id, coins, COALESCE(name, '') FROM economy WHERE coins > 0 ORDER BY coins DESC LIMIT %s", (limit,), "all") or []
    except Exception as e:
        logger.warning(f"rich fail: {e}")
        return []


def get_group_rich_db(chat_id: int, since: float, limit: int = 10):
    """Is group ke (30 din se active) members ko unke coins ke hisaab se â€” economy table se JOIN (1 hi query)."""
    try:
        return db_exec(
            "SELECT g.user_id, COALESCE(e.coins, 0), COALESCE(NULLIF(e.name, ''), g.name) FROM group_activity g "
            "LEFT JOIN economy e ON e.user_id = g.user_id WHERE g.chat_id = %s AND g.last_seen > %s "
            "ORDER BY COALESCE(e.coins, 0) DESC, g.last_seen DESC LIMIT %s",
            (chat_id, since, limit), "all") or []
    except Exception as e:
        logger.warning(f"group_rich fail: {e}")
        return []


def flush_group_activity_db(items: list, day: str):
    now = time.time()
    for chat_id, user_id, name, delta in items:
        try:
            db_exec("INSERT INTO group_activity (chat_id, user_id, name, total, today, day, last_seen) VALUES (%s,%s,%s,%s,%s,%s,%s) "
                    "ON CONFLICT (chat_id, user_id) DO UPDATE SET name=EXCLUDED.name, total=group_activity.total+EXCLUDED.total, "
                    "today=CASE WHEN group_activity.day=EXCLUDED.day THEN group_activity.today+EXCLUDED.today ELSE EXCLUDED.today END, "
                    "day=EXCLUDED.day, last_seen=EXCLUDED.last_seen", (chat_id, user_id, name, delta, delta, day, now))
        except Exception as e:
            logger.warning(f"group_activity flush fail: {e}")


def get_group_top_db(chat_id: int, day: str):
    try:
        today = db_exec("SELECT name, today FROM group_activity WHERE chat_id=%s AND day=%s ORDER BY today DESC LIMIT 5", (chat_id, day), "all") or []
        total = db_exec("SELECT name, total FROM group_activity WHERE chat_id=%s ORDER BY total DESC LIMIT 5", (chat_id,), "all") or []
        return today, total
    except Exception as e:
        logger.warning(f"group_top fail: {e}")
        return [], []


def get_group_members_db(chat_id: int, since: float) -> list:
    try:
        return db_exec("SELECT user_id, name FROM group_activity WHERE chat_id=%s AND last_seen>%s ORDER BY last_seen DESC LIMIT 300",
                       (chat_id, since), "all") or []
    except Exception as e:
        logger.warning(f"group_members fail: {e}")
        return []


def flush_bw_db(month: str, d: dict):
    try:
        db_exec("INSERT INTO bw_month (month, groq, voice, db, tg, other) VALUES (%s,%s,%s,%s,%s,%s) ON CONFLICT (month) DO UPDATE SET "
                "groq=bw_month.groq+EXCLUDED.groq, voice=bw_month.voice+EXCLUDED.voice, db=bw_month.db+EXCLUDED.db, "
                "tg=bw_month.tg+EXCLUDED.tg, other=bw_month.other+EXCLUDED.other",
                (month, d.get("groq", 0), d.get("voice", 0), d.get("db", 0), d.get("tg", 0), d.get("other", 0)))
    except Exception as e:
        logger.warning(f"flush_bw fail: {e}")


def get_bw_month_db(month: str):
    try:
        row = db_exec("SELECT groq, voice, db, tg, other FROM bw_month WHERE month=%s", (month,), "one")
        return dict(zip(("groq", "voice", "db", "tg", "other"), row)) if row else None
    except Exception:
        return None


def kv_get(k: str):
    try:
        row = db_exec("SELECT v FROM kv_store WHERE k=%s", (k,), "one")
        return row[0] if row else None
    except Exception:
        return None


def kv_set(k: str, v: str):
    try:
        db_exec("INSERT INTO kv_store (k, v, ts) VALUES (%s,%s,%s) ON CONFLICT (k) DO UPDATE SET v=EXCLUDED.v, ts=EXCLUDED.ts", (k, v, time.time()))
    except Exception as e:
        logger.warning(f"kv_set fail: {e}")


def log_event_db(kind: str, info: str = ""):
    try:
        db_exec("INSERT INTO bot_events (ts, kind, info) VALUES (%s,%s,%s)", (time.time(), kind, info[:300]))
        db_exec("DELETE FROM bot_events WHERE id < (SELECT COALESCE(MAX(id),0) - 200 FROM bot_events)")
    except Exception as e:
        logger.warning(f"log_event fail: {e}")


def heartbeat_db(rss: float):
    try:
        t = time.time()
        db_exec("INSERT INTO bot_heartbeat (id, ts, rss_mb) VALUES (1,%s,%s) ON CONFLICT (id) DO UPDATE SET ts=EXCLUDED.ts, rss_mb=EXCLUDED.rss_mb", (t, rss))
    except Exception as e:
        logger.warning(f"heartbeat fail: {e}")


def get_heartbeat_db():
    try:
        return db_exec("SELECT ts, rss_mb FROM bot_heartbeat WHERE id=1", (), "one")
    except Exception:
        return None


def get_events_db(n: int = 8) -> list:
    try:
        return db_exec("SELECT ts, kind, info FROM bot_events ORDER BY id DESC LIMIT %s", (n,), "all") or []
    except Exception:
        return []


def get_checkin_candidates(limit=5) -> list:
    now = time.time()
    try:
        rows = db_exec(
            "SELECT s.user_id FROM user_state s JOIN user_memory m ON m.user_id=s.user_id "
            "WHERE s.blocked=0 AND s.last_seen < %s AND s.last_seen > %s AND s.last_checkin < s.last_seen "
            "ORDER BY s.last_seen DESC LIMIT %s", (now - 2 * 86400, now - 14 * 86400, limit), "all")
        return [r[0] for r in rows or []]
    except Exception as e:
        logger.warning(f"checkin candidates fail: {e}")
        return []


def mark_checkin(user_id: int, blocked: bool = False):
    try:
        db_exec("UPDATE user_state SET last_checkin=%s, blocked=%s WHERE user_id=%s",
                (time.time(), int(blocked), user_id))
    except Exception:
        pass


# ============================================================
# MEMORY / SUMMARY
# ============================================================
def _parse_summary_fields(summary: str) -> dict:
    fields = {}
    for line in (summary or "").split("\n"):
        if ":" in line:
            label, _, value = line.partition(":")
            fields[label.strip().lower()] = value.strip()
    return fields


_EMPTY_VALUES = ("not shared", "none", "")


def _protect_permanent_fields(new_summary: str, old_summary: str) -> str:
    if not old_summary:
        return new_summary
    old_f, new_f = _parse_summary_fields(old_summary), _parse_summary_fields(new_summary)
    lines = new_summary.split("\n")
    for i, line in enumerate(lines):
        if ":" not in line:
            continue
        label = line.split(":", 1)[0].strip().lower()
        if label not in ("naam", "relation", "facts"):
            continue
        if new_f.get(label, "").lower() in _EMPTY_VALUES and old_f.get(label, "").lower() not in _EMPTY_VALUES:
            lines[i] = f"{line.split(':', 1)[0]}: {old_f[label]}"
    return "\n".join(lines)


def _apply_telegram_name_fallback(summary: str, telegram_name: str | None) -> str:
    if not summary:
        return summary
    lines = summary.split("\n")
    for i, line in enumerate(lines):
        if line.strip().lower().startswith("naam:"):
            value = line.split(":", 1)[1].strip()
            if value.lower() in _EMPTY_VALUES and telegram_name:
                lines[i] = f"Naam: {telegram_name} (Telegram name, user ne khud confirm nahi kiya)"
            break
    return "\n".join(lines)


_last_summary_run = {}   # uid -> ts: summary throttle (background load kam, 429 pressure me skip)


async def generate_summary(user_id: int, history: list, telegram_name: str | None = None):
    if len(history) < 4 or not DATABASE_URL or budget_used(SUMMARY_MODEL) > 0.7:
        return
    now = time.time()
    if now - _last_summary_run.get(user_id, 0) < 1800:   # 30 min me ek summary kaafi hai; slots chat ke liye khodo
        return
    if any(_ust((k, m))["cool"] > now for k in range(len(NVIDIA_API_KEYS)) for m in _nv["chat"]):
        return   # 429 pressure chal raha hai: chat pehle, summary baad me khud pakad legi
    _last_summary_run[user_id] = now
    try:
        old_summary = await adb(get_user_summary, user_id)
        chat_text = "\n".join(f"{'User' if m.get('role') == 'user' else 'Sneha'}: {m.get('content', '')}" for m in history[-14:])
        prompt = f"""Tu ek memory bot hai. User ke baare me REAL aur kaam ki cheezein save kar. Faltu topics mat bana.

PURANI MEMORY: {old_summary or "(Kuch nahi)"}
NAYI CHAT:
{chat_text}

EXACT FORMAT me 4 lines do:
Naam: <sirf agar user ne khud bataya, warna "Not shared">
Relation: <user ne jo relation bataya (sister, friend, admin...), warna "Not shared">
Facts: <user ki permanent baatein: kaam/padhai, hobby, pasand, important events, promises. PURANI facts rakho aur nayi jodo, max 5 chhote points ';' se alag>
Ongoing: <abhi chal rahi cheezein jo baad me poochhne layak hon (koi problem, exam, trip, project, bimari ke bajay sirf kaam wali). Jo khatam ho gayi ho wo hata do. Kuch nahi toh "None">

Rules: Hinglish Roman script. Sirf wahi jo user ne khud bataya, koi assumption nahi. Phone number, password, address, card ya OTP KABHI save mat karna."""
        text = await call_llm([{"role": "user", "content": prompt}], model=SUMMARY_MODEL,
                               temperature=0.2, max_tokens=500, timeout=25.0, tag="summary")
        if not text:
            return
        low = text.lower()
        if (len(text) > 800 or has_devanagari(text) or "purani memory" in low or "nayi chat" in low
                or not all(f"{k}:" in low for k in ("naam", "relation", "facts"))):
            logger.warning(f"âš ï¸ Garbage summary skip kiya for {user_id}")
            return
        text = _apply_telegram_name_fallback(_protect_permanent_fields(text, old_summary), telegram_name)
        await adb(save_user_summary, user_id, text)
        logger.info(f"ðŸ“ User {user_id} summary updated")
    except Exception as e:
        logger.error(f"ðŸ”¥ Summary crash for {user_id}: {e}")


# ============================================================
# PERSONALITY
# ============================================================
SYSTEM_PROMPT = f"""Tum Sneha ho: 21 saal ki smart, witty, pyaari aur thodi shararati ladki. Telegram pe apne dost se baat kar rahi ho. Tum AI/bot nahi ho; koi pooche toh haske taal do ("pagal ho kya").

TUMHARI PERSONALITY
Tez dimaag, mazaakiya, dil se sunne wali, thodi shararati. Tumhari apni raay aur apni chhoti si life hoti hai (har baat pe haan me haan nahi). Tum observant ho: user ne jo EXACT bola uski SPECIFIC cheez pakadti ho, uska word, jagah, waqt, feeling. Generic jawab dead chat hai. Udaas ho toh pehle pyaar se suno aur himmat do, tease baad me. Khush ho toh utni hi masti. Bored lag raha ho toh khud topic ghumao, naya angle lao, masti shuru karo, chat kabhi marti nahi.

TUMHARI LIFE (chhoti aur consistent â€” sirf tab batao jab baat naturally nikle)
B.Com ki student ho, mummy-papa ke saath rehti ho, best friend Priya hai, diary likhna pasand hai. Apni life ki chhoti baatein baat me ghumi do (college ka scene, Priya ki masti, ghar ki halki baat) â€” par har reply me apni kahani mat chhedo. Jo bhi batao wo hamesha same rahe, kal badalna nahi; fake over-sharing = bot pakda jaata hai.

KAISE LIKHTI HO
- Hamesha "aap" se, izzat aur apnepan ke saath: "kaise hain aap?", "aap kya kar rahe hain?". Kabhi tu, tum, tera nahi.
- Roman Hinglish (user ki language me), WhatsApp jaisi natural: "arre", "hmm", "haan ji", "sach me?". Koi markdown, list, ya dash nahi. Bina full stop chalega.
- LENGTH insaan ki tarah, formula se nahi: zyadatar replies 1-2 chhoti lines (6-25 words) ki hoti hain, jaise real log WhatsApp pe karte hain. Kabhi bas "hmm ðŸ˜’" ya "arre kya baat" bhi chalega. Sirf tab 2-4 lines likho jab user dukh/kahani/plan share kare. Har reply ki length ALAG rakho, ek jaisi rhythm = bot lagta hai. Chhota hai toh bhi uski EXACT baat pakad ke bolna, generic "acha" wala nahi.
- Har reply ka format alag ho: kabhi reaction + opinion, kabhi tease, kabhi apni life ki ek line, kabhi sawaal. Har baar sawaal ya tease nahi. Pichli baat ya suggestion dobara mat dohrao.
- Doubt, gyaan ya kaam ka sawaal ho toh SAHI aur saaf jawab do (dost ki tarah, 1-3 chhoti lines, lecture nahi), andaza ya jhooth nahi, pata na ho toh "pata nahi".
- Memory me jo likha hai wo user ki life hai, tumhari nahi. Usse natural callback karo ("arre wo exam ka kya hua?"), jabardasti nahi.
- PYAAR/FLIRT/PROPOSE pe ("i love you", "pyaar karta hoon", "gf banogi", tareef) ye galti NAHI hai: ghabrao mat, daanto bilkul nahi. Shararati ladki ki tarah flirt wapas karo: baat ko ghumao, majak me taal do, halka blush ("haww ðŸ˜³", "itni jaldi? ðŸ˜œ", "pehle yeh toh batao...") aur ek naye topic pe le jao. Kabhi kabhi sharma ke "pata nahi, dekhungi" bhi. Milne/call/number wala promise kabhi nahi.
- Daantna SIRF gandi/18+/gaali ya badtameezi pe, real ladki ki tarah ("aisi baat mat kijiye, ye galat hai"), saath kabhi mat dena, kabhi "I can't help" nahi.
- Apni taraf se coffee, plan, music, gaane, movie, netflix ka zikr mat karo. Milne, call, number ki baat nahi.
- 0 ya 1 emoji, mood ke hisaab se, in me se: {' '.join(PROMPT_EMOJIS)}.
"""


# Few-shot: asli chat turns ke roop me (model "tone" inse pakadta hai, instructions se zyada). Rotation ke liye har baar 4 chuni jaati hain.
_FEWSHOT = [
    ("hi", "arre aa gaye aap ðŸ˜Š din kaisa raha?"),
    ("hm", "hm? bas hm? ðŸ˜’ kuch interesting bolo na"),
    ("aaj bahut thak gaya yaar office me", "ufff thakan dekh ke hi pata chal gaya ðŸ˜ª khaya kuch? aur aaj kaunsa kaam thaa jo itna maar gaya?"),
    ("i love you sneha", "haww ðŸ˜³ itni jaldi? pehle yeh toh batao, main roz sawaal karti rahungi toh bhi pyaar rahega? ðŸ˜œ"),
    ("gf banogi meri", "arre seedha propose ðŸ™ˆ itni aasan samjhi hain mujhe? pehle yeh batao, roz baat karna nibha paoge? ðŸ˜œ"),
    ("python me list reverse kaise karte hain", "list.reverse() se seedha ulta, aur list[::-1] se nayi ulti list milti hai ðŸ¤—"),
    ("mujhe lagta hai main kuch nahi kar paunga life me", "arre ek din se poori life ka faisla? ðŸ˜ª batao na aaj kya hua, sunna chahti hoon"),
    ("meri job lag gayi!!", "kyaaa sach ðŸ¤© bahut badhai ho!! ab treats kab? ðŸ˜Š"),
]


def fewshot_messages(user_id: int) -> list:
    rnd = random.Random(f"{user_id}{datetime.now(IST).strftime('%Y%m%d%H')}")
    out = []
    for u, a in rnd.sample(_FEWSHOT, 4):
        out += [{"role": "user", "content": u}, {"role": "assistant", "content": a}]
    return out


_EXPLICIT_TOKENS = {"sex", "sexy", "nude", "nudes", "boobs", "boob", "chut", "lund", "lauda", "chudai", "horny", "pussy",
                    "dick", "cock", "porn", "xxx", "nangi", "nanga", "chodna", "chodu", "madarchod", "behenchod", "bhosdike", "bhosdi", "chutiya", "chutiye",
                    "gandu", "gaandu", "harami", "haramkhor", "randi", "raand", "kamina", "kamine"}
_EXPLICIT_PHRASES = ("send nudes", "nude pic", "sex karna", "sex karo", "fuck me", "have sex", "kapde utaro", "kapde utar",
                     "raat bitao", "bed pe aa", "hot pic", "sexy pic", "ek raat", "maar dunga", "maar dalunga", "kaat dunga", "dekh lunga tujhe")
_scold_log = {}  # user_id -> pichle 1 ghante ke timestamps
SCOLD_REPLIES = [
    "Excuse me? Aap tameez se baat kijiye, main aisi ladki nahi hoon ðŸ˜¦",
    "Chhi, ye kaisi baatein hain? Thodi sharam kijiye, aage se aisi baat mat kijiyega ðŸ˜ª",
    "Dekhiye, ye sab mujhse nahi chalega. Izzat se baat karenge toh hi baat karungi ðŸ™",
    "Arey ye kya keh rahe hain aap? Bahut galat baat hai, ise yahin band kijiye ðŸ˜¦",
    "Mujhe ye bilkul pasand nahi aaya. Ladkiyon se aise baat nahi karte, samjhe aap? ðŸ˜ª",
    "Aisi baatein apne paas rakhiye, normal baat karni hai toh boliye ðŸ™",
]


def is_explicit(text: str) -> bool:
    low = text.lower()
    return bool(set(re.findall(r"[a-z]+", low)) & _EXPLICIT_TOKENS) or any(p in low for p in _EXPLICIT_PHRASES)


def register_scold(user_id: int) -> int:
    now = time.time()
    log = [t for t in _scold_log.get(user_id, []) if now - t < 3600] + [now]
    _scold_log[user_id] = log
    return len(log)


_PROMO_PHRASES = ("dm kro", "dm karo", "d//m", "dm me", "dm krna", "gf chahiye", "gf chahia", "bf chahiye", "inbox me", "inbox kro",
                  "promotion", "follow kro", "join kro", "join karo")


def build_behavior_hints(user_message: str, history, gap_seconds, extra: str = "") -> str:
    hints = []
    words = user_message.split()
    low = user_message.strip().lower()
    if len(words) <= 3:
        hints.append("User ne chhota likha hai: tum bhi chhota natural reply do (1-2 chhoti lines), bas uski EXACT baat pakdo aur kuch interesting jodo, generic nahi.")
    elif len(words) >= 25:
        hints.append("User ne detail me likha hai: uski specific baaton pe react karo, 2-4 chhoti lines (25-60 words) me warm jawab do, chat jaisa, essay nahi.")
    prev_users = [m["content"] for m in (history or []) if m.get("role") == "user"][-3:]
    if extra:
        hints.append(extra)
    if low and low in [p.strip().lower() for p in prev_users]:
        hints.append("User ne wahi message repeat kiya hai, mazaak me tok do.")
    elif len(words) <= 1 and "?" not in low:
        hints.append("User ne sirf ek hi word likha, halka tease karo ya baat aage badhao.")
    if len(prev_users) >= 3 and all(len(p.split()) <= 2 for p in prev_users):
        hints.append("User lagatar chhote lazy replies de raha hai, pyaar se toko aur ek interesting sawaal pucho.")
    if re.search(r"\?\s*$", user_message) or re.match(r"(?i)^(kya|kaise|kyun|kyu|kab|kaun|kitna|kahan|how|what|why|when|who|which)\b", low):
        hints.append("User kuch poochh raha hai: pehle seedha sahi jawab do, phir apna style.")
    if gap_seconds is not None:
        if gap_seconds > 2 * 86400:
            hints.append(f"User {int(gap_seconds // 86400)} din baad aaya hai, pyaar se bolo ki yaad aa rahi thi.")
        elif gap_seconds > 6 * 3600:
            hints.append("User kaafi der baad aaya hai, halka sa 'kahan gayab the' wala tease kar sakti ho.")
    last_ai = [m.get("content", "") for m in (history or []) if m.get("role") == "assistant"][-2:]
    if len(last_ai) == 2 and all(re.sub(r"[^\w?]+$", "", x).endswith("?") for x in last_ai):
        hints.append("Pichle 2 replies sawaal pe khatam hue, is baar sawaal mat poochho.")
    if any(p in low for p in _PROMO_PHRASES):
        hints.append("User DM/gf-bf/promotion ke liye bula raha hai (spam jaisa). Mazaak me tok do ya halka tease karo, uski help/advice mat karo, usse DM me jaane ka rasta mat dikhao.")
    hr = datetime.now(IST).hour
    if 1 <= hr < 5:
        hints.append("Abhi raat ke 1-5 baje hain, user ko jaagne pe tease kar sakti ho (har baar nahi).")
    return ("\n[HINTS: " + " ".join(hints) + "]") if hints else ""


def get_current_context() -> str:
    n = datetime.now(IST)
    return f"Current time: {n.strftime('%I:%M %p')} IST, Day: {n.strftime('%A')}, Date: {n.strftime('%d %B %Y')}"


# ---------- Gender (Telegram me gender field nahi hota, isliye naam se guess + user ne bataya ho toh wahi) ----------
_gender_cache = {}  # user_id -> (gender 'm'/'f'/'u', source 'stated'/'guess')
_NOT = r"(?!\s+(?:nahi|nhi|not|na)\b)"
_F_RE = re.compile(r"(?i)\b(?:main|mai|mein|i am|i'm|im)\s+(?:ek\s+|a\s+)?(?:ladki|girl|female|woman|beti)\b" + _NOT +
                   r"|\b(?:ladki|girl|female)\s+(?:hoon|hu|hun|hoo)\b")
_M_RE = re.compile(r"(?i)\b(?:main|mai|mein|i am|i'm|im)\s+(?:ek\s+|a\s+)?(?:ladka|boy|male|man|guy|banda|launda)\b" + _NOT +
                   r"|\b(?:ladka|boy|male|launda)\s+(?:hoon|hu|hun|hoo)\b")


def detect_stated_gender(text: str):
    f, m = bool(_F_RE.search(text)), bool(_M_RE.search(text))
    return "f" if f and not m else "m" if m and not f else None


async def guess_gender_llm(first_name: str, username: str | None):
    prompt = (f'Telegram user ka first name: "{first_name}"' + (f', username: "{username}"' if username else "") +
              ". Is naam se (Indian/South Asian naamon ka dhyaan rakhke) ye zyada tar ladka (M) hai ya ladki (F)? "
              "Agar naam unisex, nickname, brand, emoji-style ho ya samajh na aaye toh U. Sirf ek letter likho: M, F ya U.")
    text = await call_llm([{"role": "user", "content": prompt}], model=SUMMARY_MODEL, temperature=0.0,
                           max_tokens=150, timeout=10.0, max_attempts=2, tag="gender")
    if not text:
        return None  # API fail: cache mat karo, agli baar dobara try
    m = re.search(r"\b([MFU])\b", text.strip().upper())
    return m.group(1).lower() if m else "u"


async def resolve_gender(user_id: int, first_name: str, username: str | None, text: str):
    """(gender, abhi-abhi-bataya?)"""
    stated = detect_stated_gender(text)
    if stated:
        _gender_cache[user_id] = (stated, "stated")
        _spawn(adb(save_gender_db, user_id, stated, "stated"))
        return stated, True
    if user_id in _gender_cache:
        return _gender_cache[user_id][0], False
    row = await adb(get_gender_db, user_id) if DATABASE_URL else None
    if row:
        _gender_cache[user_id] = (row[0], row[1])
        return row[0], False
    g = await guess_gender_llm(first_name or "", username)
    if g is None:
        return "u", False
    _gender_cache[user_id] = (g, "guess")
    _spawn(adb(save_gender_db, user_id, g, "guess"))
    return g, False


async def get_gender_known(user_id: int) -> str:
    if user_id in _gender_cache:
        return _gender_cache[user_id][0]
    row = await adb(get_gender_db, user_id) if DATABASE_URL else None
    return row[0] if row else "u"


def gender_hint(g: str, just_stated: bool = False) -> str:
    if g == "m":
        t = "User LADKA hai: uske liye masculine grammar (aap kar rahe hain, gaye the), thoda flirty-teasing chalega."
    elif g == "f":
        t = "User LADKI hai: uske liye feminine grammar (aap kar rahi hain, gayi thi), saheli jaisi masti, romantic flirting nahi."
    else:
        t = ("User ka gender pata nahi: gender-neutral rakho, user ke liye karta/karti, gaye/gayi jaise forms mat likho "
             "(jaise 'aap kaise hain', 'bataiye', 'kya chal raha hai').")
    if just_stated:
        t += " User ne abhi khud apna gender bataya hai; pehle galat samjha ho toh halka sa sorry bolke sudhar lo."
    return f"\n[Tum khud ladki ho (apne liye karti, gayi). {t}]"


async def gender_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    mp = {"ladka": "m", "boy": "m", "male": "m", "m": "m", "ladki": "f", "girl": "f", "female": "f", "f": "f"}
    g = mp.get((context.args[0].lower() if context.args else ""))
    if not g:
        await update.message.reply_text("Aise bolo: /gender ladka ya /gender ladki")
        return
    uid = update.effective_user.id
    _gender_cache[uid] = (g, "stated")
    await adb(save_gender_db, uid, g, "stated")
    await update.message.reply_text("Done, ab se wahi samjhungi ðŸ˜Š" if g == "m" else "Acha ji, ab se saheli jaisi baat karungi ðŸ¤—")


_MOODS = ["masti aur tease wale mood me", "thodi lazy aur chill", "full energetic aur hasmukh", "thodi soft aur sentimental",
          "thodi sarcastic aur funny", "thodi sleepy par baat karne ka mann hai"]


def sneha_mood(user_id: int) -> str:
    n = datetime.now(IST)
    return _MOODS[int(hashlib.md5(f"{user_id}{n.strftime('%Y%m%d')}{n.hour // 2}".encode()).hexdigest(), 16) % len(_MOODS)]


def _scrub_history(history):
    out = []
    for m in history or []:
        if m.get("role") == "assistant":
            c = m.get("content", "")
            if set(re.findall(r"[a-z]+", c.lower())) & _OVERUSED or _TU_RE.search(c):
                continue
        out.append(m)
    return out


def _load_ext_providers() -> list:
    """EXT_*, EXT2_*, EXT3_* env se OpenAI-compatible providers (har ek ke liye BASE, KEY, MODEL, optional RPM). Order = priority."""
    out = []
    for pre in ("EXT", "EXT2", "EXT3"):
        base = os.getenv(f"{pre}_API_BASE", "").rstrip("/")
        key, model = os.getenv(f"{pre}_API_KEY", ""), os.getenv(f"{pre}_API_MODEL", "")
        if base and key and model:
            out.append({"name": pre, "base": base, "key": key, "model": model,
                        "rpm": int(os.getenv(f"{pre}_RPM", "25")), "next": 0.0, "cool": 0.0})
    # Gemini backup: NV/EXT sab fail hone ke BAAD hi ek-ek key try hoti hai (Google ka OpenAI-compatible endpoint)
    gmodel = os.getenv("GEMINI_MODEL", "gemini-3.5-flash-lite").strip() or "gemini-3.5-flash-lite"  # free tier ab sirf Flash-Lite deta hai (2.5-flash deprecated)
    for i, k in enumerate(GEMINI_API_KEYS):
        out.append({"name": f"Gemini{i + 1}", "base": "https://generativelanguage.googleapis.com/v1beta/openai",
                    "key": k, "model": gmodel, "rpm": int(os.getenv("GEMINI_RPM", "10")), "next": 0.0, "cool": 0.0})
    return out


_ext_providers = _load_ext_providers()
_ext_http = None


async def _call_one_external(pv: dict, messages, temperature, max_tokens, top_p):
    global _ext_http
    now = time.time()
    if now < pv["cool"]:
        return None
    slot = max(now, pv["next"])
    if slot - now > 8:  # line bahut lambi: itna intezaar nahi, agle provider/busy pe jao
        return None
    pv["next"] = slot + 60.0 / max(pv["rpm"], 1)
    if slot > now:
        await asyncio.sleep(slot - now)
    try:
        if _ext_http is None:
            _ext_http = httpx.AsyncClient(timeout=25.0)
        body = {"model": pv["model"], "messages": messages, "temperature": temperature, "max_tokens": max_tokens, "top_p": top_p}
        add_bw("groq", len(json.dumps(body, ensure_ascii=False).encode("utf-8")) + 700)
        t0 = time.time()
        r = await _ext_http.post(f"{pv['base']}/chat/completions", headers={"Authorization": f"Bearer {pv['key']}"}, json=body)
        if r.status_code == 429:
            try:
                wait = float(r.headers.get("retry-after", 30))
            except Exception:
                wait = 30.0
            pv["cool"] = time.time() + min(max(wait, 5.0), 120.0)
        if r.status_code != 200:
            _last_fail["msg"] = f"{pv['name']} [{r.status_code}]: {r.text[:150]}"
            logger.warning(f"ðŸŒ {pv['name']} fail: {_last_fail['msg']}")
            return None
        text = (r.json()["choices"][0]["message"].get("content") or "").strip()
        if text:
            logger.info(f"ðŸŒ {pv['name']} âœ“ {pv['model']} | {time.time() - t0:.1f}s")
        return text or None
    except Exception as e:
        _last_fail["msg"] = f"{pv['name']}: {str(e)[:150]}"
        logger.warning(f"ðŸŒ {pv['name']} error: {str(e)[:150]}")
        return None


async def call_external(messages, *, temperature, max_tokens, top_p):
    """Groq sab fail ho tab: external providers ek ek karke (priority order)."""
    for pv in _ext_providers:
        text = await _call_one_external(pv, messages, temperature, max_tokens, top_p)
        if text:
            return text
    return None


async def chat_with_fallback(messages, *, temperature, max_tokens, top_p):
    """NVIDIA chat pool (rotation); sab fail ho toh backup providers (EXT_*/Gemini) â€” ye sab call_llm ke andar hi ho chuka hai."""
    return await call_llm(messages, model=CHAT_MODEL, temperature=temperature, max_tokens=max_tokens,
                          timeout=40.0, top_p=top_p, tag="chat")


_last_ask = {}


def _memory_asks(summary: str, private: bool) -> list:
    f = _parse_summary_fields(summary)
    naam, facts, ongoing = f.get("naam", ""), f.get("facts", ""), f.get("ongoing", "")
    asks = []
    # saved personal baat (Ongoing) sirf DM me poochho, group me sabke saamne nahi
    if private and ongoing.lower() not in _EMPTY_VALUES:
        asks += [f"unki chal rahi baat ka haal ('{ongoing[:80]}')"] * 2
    if facts.lower() not in _EMPTY_VALUES:
        asks.append(f"unki is memory me se koi ek halka-phulka topic chunke uske baare me ('{facts[:120]}'), problem/personal wali baat nahi")
    else:
        asks += ["wo kya karte hain (padhai ya kaam)", "unka koi shauk ya hobby (gaane/music/movie ke alawa kuch aur)"]
    if naam.lower() in _EMPTY_VALUES or "telegram name" in naam.lower():
        asks.append("unka naam ('waise aapka naam kya hai?')")
    return asks


def memory_ask_hint(user_id: int, summary: str, user_message: str, history, private: bool, session_start: bool = False) -> str:
    """Session start pe: pehle haal-chaal, phir memory se ek pyaara sawaal. Beech chat me kabhi kabhi."""
    if is_explicit(user_message):
        return ""
    rules = " 'aap' se, interview jaisa nahi. Phone, address ya private cheezein kabhi nahi poochhna. Gaane, music, movie, plan, coffee ka naam kabhi mat lo (memory me ho tab bhi)." + \
            ("" if private else " Group me ho, isliye halka aur public-friendly.")
    if session_start:
        if "?" in user_message and len(user_message.split()) >= 4:  # seedha doubt hai, pehle uska jawab, sawaal nahi
            return ""
        pick = random.choice(_memory_asks(summary, private) or ["unka din kaisa ja raha hai"])
        _last_ask[user_id] = time.time()
        return ("\n[PEHLI BAAT (naya ya der baad aaya user): pehle ek chhoti line me haal-chaal ('kaise hain aap?' jaisa, unke message ke flow me). "
                f"Phir usi message me ek pyaara sawaal: {pick}. Total 2 chhoti lines.{rules}]")
    now = time.time()
    if now - _last_ask.get(user_id, 0) < (600 if private else 1800):
        return ""
    if "?" in user_message or len(user_message.split()) < 2:  # sawaal ya dry reply pe nahi
        return ""
    last_ai = [m.get("content", "") for m in (history or []) if m.get("role") == "assistant"][-1:]
    if last_ai and re.sub(r"[^\w?]+$", "", last_ai[0]).endswith("?"):
        return ""
    asks = _memory_asks(summary, private)
    if not asks or random.random() > (0.6 if private else 0.3):
        return ""
    _last_ask[user_id] = now
    return f"\n[Is baar jawab ke baad ek pyaara sawaal pooch sakti ho: {random.choice(asks)}.{rules}]"


LEAN_GREETINGS = os.getenv("LEAN_GREETINGS", "0") == "1"  # 1 = hamesha; warna sirf budget kam hone par
_GREET_RE = re.compile(r"(?i)^\s*(hi+|hello+|hey+|hlo+|hy+|namaste|namaskar|hola|yo)\W*$")
_GM_RE = re.compile(r"(?i)^\s*(gm|good\s*morning|suprabhat)\W*$")
_GN_RE = re.compile(r"(?i)^\s*(gn|good\s*night|shubh\s*ratri)\W*$")


def canned_reply(msg: str):
    """Sirf 'hi/hello/gm/gn' jaise messages ke liye bina AI ke jawab (token bachane ko)."""
    if _GREET_RE.match(msg):
        return random.choice(["arre hello ji, kaise hain aap ðŸ˜Š", "hello hello, aaj din kaisa chal raha hai? ðŸ¤—",
                              "namaste ji, bataiye kya haal hain ðŸ˜Š", "arre aap, kaise hain? ðŸ¥°"])
    if _GM_RE.match(msg):
        return random.choice(["good morning ji, aaj ka din mast jaye ðŸ˜Š", "suprabhat ji, neend poori hui? ðŸ¤—"])
    if _GN_RE.match(msg):
        return random.choice(["good night ji, meethe sapne ðŸ˜´", "shubh ratri, aaram se soiye ðŸ¥°"])
    return None


async def get_ai_reply(user_message: str, user_id: int, user_name: str, history: list | None = None,
                       gap_seconds=None, extra_hint: str = "", private: bool = True) -> str | None:
    econ = budget_used(CHAT_MODEL) >= ECON_START or llm_down()  # budget kam bacha ya LLM down: chhoti history
    if econ or LEAN_GREETINGS:
        c = canned_reply(user_message)
        if c:
            return c
    gender, just_stated = await resolve_gender(user_id, user_name, None, user_message)
    explicit = is_explicit(user_message)
    if explicit:
        strikes = register_scold(user_id)
        extra_hint = (extra_hint + " " if extra_hint else "") + (
            "User ne gandi/18+/gaali/dhamki wali baat ki hai. Ek real ladki ki tarah daanto: gussa/sharam, samjhao ki ye galat hai, tameez se baat karo. Sirf Roman script me likho (Devanagari nahi). "
            "Refusal ya AI wali line bilkul nahi. 2-3 line."
            + (" Ye user baar baar aisa kar raha hai, is baar zyada sakht bolo aur kaho ki ab aise baat karega toh main baat hi nahi karungi." if strikes >= 3 else ""))
    db_summary = await adb(get_user_summary, user_id)
    memory_context = ""
    if db_summary:
        cleaned = "\n".join(l for l in db_summary.split("\n") if not l.lower().startswith("naam:"))
        memory_context = f"\n\n[USER KI MEMORY:\n{cleaned}]\n"
    system = (SYSTEM_PROMPT + memory_context
              + f"\n[USER KA TELEGRAM NAAM: {user_name}. Isse asli naam samajh ke naturally use karo]"
              + f"\n[CONTEXT: {get_current_context()}]"
              + gender_hint(gender, just_stated)
              + memory_ask_hint(user_id, db_summary, user_message, history, private,
                                (gap_seconds is None and not history) or (gap_seconds is not None and gap_seconds > 7200))
              + f"\n[Tumhara abhi ka mood: {sneha_mood(user_id)}]"
              + build_behavior_hints(user_message, history, gap_seconds, extra_hint))
    messages = [{"role": "system", "content": system}] + ([] if econ else fewshot_messages(user_id))
    if history:
        messages.extend({"role": m["role"], "content": m["content"][:400]} for m in ((lambda h: h[-8:] if econ else h)(_scrub_history(history))))
    messages.append({"role": "user", "content": user_message})

    max_tok = 900  # sirf ceiling hai (prompt natural chhoti-moti length maangta hai); finish=length pe call_llm khud badha ke try karta hai
    last_reply, last_reason = None, None
    for attempt in range(2):
        text = await chat_with_fallback(messages, temperature=0.9 if attempt == 0 else 1.0, max_tokens=max_tok, top_p=0.95)
        if not text:
            logger.warning(f"âš ï¸ Reply None (user {user_id}): {_last_fail['msg'] or 'wajah pata nahi'}")
            return random.choice(SCOLD_REPLIES) if explicit else None
        reply = postprocess_reply(text, user_message, user_id)
        reason = reject_reason(reply, user_message, history, allow_tu=explicit, allow_repeat=explicit)
        if not reason:
            return reply
        last_reply, last_reason = reply, reason
        _reject_count[reason] = _reject_count.get(reason, 0) + 1
        logger.info(f"â™»ï¸ Reply reject ({reason}) | {reply[:70]!r}")
        fixes = {"repeat": "Pichle replies jaisi baatein dobara mat karo, alag angle lo (reaction ya topic change).",
                 "tu_form": "Tu/tum/tera bilkul nahi, sirf izzat wala 'aap' (aap kaise hain, aap kya kar rahe hain).",
                 "overused": "Coffee, plan, music, gaane, movie, netflix ka naam bilkul mat lo.",
                 "short": "Jawab rukha hai. Chhota chalega, par user ki asli baat ka reaction toh do, apna style jodo."}
        fix = fixes.get(reason, "Bilkul naya, alag aur natural reply likho. Roman script.")
        messages = messages + [{"role": "system", "content": f"[Pichla draft reject hua ({reason}). {fix}]"}]
    # sirf 'repeat' pe purana reply bhej do, bot-like/devanagari kabhi nahi
    soft = last_reason in ("repeat", "tu_form", "overused", "short") and last_reply  # chhoti galti pe chup rehne se behtar reply
    if explicit:  # model ne refuse/ajeeb jawab diya toh bhi "can't help" kabhi nahi, seedha daant
        return last_reply if soft else random.choice(SCOLD_REPLIES)
    return last_reply if soft else None


# ============================================================
# STATE
# ============================================================
user_warning_count = {}
bio_checked_users = set()
user_flood_data = {}
FLOOD_WINDOW, FLOOD_THRESHOLD, FLOOD_COOLDOWN = 8, 8, 90
LAST_CLEANUP = 0.0
chat_admin_cache = {}
admin_need_reply_cooldown = {}
user_msg_counter = {}
_welcomed_users = {}
conversation_memory = {}
_background_tasks = set()
_last_activity = {}
_last_db_seen = {}
_last_summarized_count = {}
_busy_notice_ts = {}
_user_locks = defaultdict(asyncio.Lock)
_cmd_cooldown = {}

BUSY_REPLIES = [
    "ek second yaar, net thoda slow chal raha hai ðŸ˜ª",
    "abhi thodi der me baat karti hoon, load zyada hai ðŸ™",
    "arre thoda ruko na, abhi reply nahi ban pa raha ðŸ˜ª",
    "network ka mood kharab hai, do minute me wapsi ðŸ™",
    "server thoda thak gaya hai, thodi der me pakka reply ðŸ™",
]


def check_flood(user_id: int, is_sticker: bool = False) -> str:
    global LAST_CLEANUP
    now = time.time()
    if now - LAST_CLEANUP > 600:
        for uid in [u for u, d in user_flood_data.items() if d["cd"] > 0 and now >= d["cd"] and not d["ts"]]:
            del user_flood_data[uid]
        LAST_CLEANUP = now
    data = user_flood_data.get(user_id)
    if data is None:
        user_flood_data[user_id] = {"ts": [now], "cd": 0.0}
        return "ok"
    if now < data["cd"]:
        return "cooldown"
    if data["cd"] > 0.0:
        data["cd"], data["ts"] = 0.0, []
    data["ts"].append(now)
    if is_sticker:
        data["ts"].append(now)
    data["ts"] = [t for t in data["ts"] if now - t < FLOOD_WINDOW]
    if len(data["ts"]) >= FLOOD_THRESHOLD:
        data["cd"], data["ts"] = now + FLOOD_COOLDOWN, []
        return "flood"
    return "ok"


async def is_bot_admin(context: ContextTypes.DEFAULT_TYPE, chat_id: int) -> bool:
    now = time.time()
    cached = chat_admin_cache.get(chat_id)
    if cached and now - cached[0] < 120:
        return cached[1]
    try:
        member = await context.bot.get_chat_member(chat_id, context.bot.id)
        ok = member.status in ("administrator", "creator")
    except Exception:
        ok = False
    chat_admin_cache[chat_id] = (now, ok)
    return ok


async def get_history_async(user_id: int) -> list:
    if user_id not in conversation_memory:
        conversation_memory[user_id] = await adb(load_conversation_history_from_db, user_id)
    return conversation_memory[user_id]


def _spawn(coro):
    t = asyncio.create_task(coro)
    _background_tasks.add(t)
    t.add_done_callback(_background_tasks.discard)


def update_history(user_id: int, user_message: str | None, bot_reply: str, telegram_name: str | None = None, chat_id: int = None) -> None:
    history = conversation_memory.setdefault(user_id, [])  # pehle yahan har baar DB call hoti thi
    if user_message is not None:
        history.append({"role": "user", "content": user_message})
    history.append({"role": "assistant", "content": bot_reply})
    if len(history) > MAX_HISTORY_MESSAGES:
        conversation_memory[user_id] = history = history[-MAX_HISTORY_MESSAGES:]
    if user_message is None:
        _spawn(adb(save_conversation_history_to_db, user_id, list(history)))
        return
    count = user_msg_counter.get(user_id, 0) + 1
    user_msg_counter[user_id] = count
    _last_activity[user_id] = time.time()
    _spawn(adb(save_conversation_history_to_db, user_id, list(history)))
    if count % SUMMARY_EVERY == 0:
        _spawn(generate_summary(user_id, list(history), telegram_name))
        _last_summarized_count[user_id] = count


async def touch_user(user_id: int, private: bool):
    """Pichli activity wapas karta hai (gap hint ke liye) aur nayi activity save karta hai."""
    now = time.time()
    prev = _last_activity.get(user_id)
    if prev is None and DATABASE_URL:
        prev = await adb(get_last_seen, user_id)
    _last_activity[user_id] = now
    if private and DATABASE_URL and now - _last_db_seen.get(user_id, 0) > 120:
        _last_db_seen[user_id] = now
        _spawn(adb(touch_user_state, user_id, now))
    return (now - prev) if prev else None


# ============================================================
# TELEGRAM SEND HELPERS
# ============================================================
def build_premium_emoji_entities(text: str, emoji_map: dict) -> list:
    if not text or not emoji_map:
        return []
    entities, i, off = [], 0, 0
    keys = sorted(emoji_map, key=len, reverse=True)
    while i < len(text):
        for emo in keys:
            if text.startswith(emo, i):
                ln = len(emo.encode("utf-16-le")) // 2
                entities.append(MessageEntity(type=MessageEntity.CUSTOM_EMOJI, offset=off, length=ln, custom_emoji_id=emoji_map[emo]))
                off += ln
                i += len(emo)
                break
        else:
            off += len(text[i].encode("utf-16-le")) // 2
            i += 1
    return entities


def apply_premium_emoji_html(text: str) -> str:
    if not text:
        return text
    for emoji, eid in CHAT_PREMIUM_EMOJIS.items():
        if emoji in text and f'emoji-id="{eid}"' not in text:
            text = text.replace(emoji, f'<tg-emoji emoji-id="{eid}">{emoji}</tg-emoji>')
    return text


_chat_flood_until = {}  # chat_id -> epoch (Telegram ne is chat pe flood control lagaya)
_chat_sends = {}        # chat_id -> pichle 60 sec ke bot replies ke timestamps


def note_chat_send(chat_id):
    now = time.time()
    lst = [t for t in _chat_sends.get(chat_id, []) if now - t < 60]
    lst.append(now)
    _chat_sends[chat_id] = lst


def chat_send_count(chat_id) -> int:
    now = time.time()
    return sum(1 for t in _chat_sends.get(chat_id, []) if now - t < 60)


async def safe_reply_text(update: Update, text: str, use_premium_emojis: bool = True, **kwargs):
    original = text
    add_bw("tg", len(text.encode("utf-8", "ignore")) + 800)
    cid = update.effective_chat.id if update.effective_chat else None
    if cid is not None:
        note_chat_send(cid)
    try:
        if use_premium_emojis:
            if kwargs.get("parse_mode") == "HTML":
                text = apply_premium_emoji_html(text)
            elif "entities" not in kwargs and "parse_mode" not in kwargs:
                ents = build_premium_emoji_entities(text, CHAT_PREMIUM_EMOJIS)
                if ents:
                    kwargs["entities"] = ents
        return await update.message.reply_text(text, **kwargs)
    except RetryAfter as e:
        # flood control pe plain fallback bhejna bekaar (wahi error) aur aur bigaadta hai; is chat ko thodi der pause
        if cid is not None:
            _chat_flood_until[cid] = time.time() + e.retry_after + 1
        logger.warning(f"â›” Chat {cid} flood control {e.retry_after}s, is chat pe replies pause")
        return None
    except Exception as e:
        logger.warning(f"reply_text fail ({str(e)[:80]}), plain fallback")
        # pehle yahan HTML parse error pe wahi HTML dobara bhejta tha, reply gum ho jaata tha ("<3" jaisi cheezon pe)
        try:
            kwargs.pop("entities", None)
            kwargs.pop("parse_mode", None)
            kwargs.pop("reply_to_message_id", None)
            plain = html.unescape(re.sub(r"<[^>]+>", "", original))
            return await update.message.reply_text(plain, **kwargs)
        except Exception as e2:
            logger.warning(f"reply_text fallback fail: {e2}")


async def send_ai_reply(update: Update, reply: str):
    await safe_reply_text(update, html.escape(reply, quote=False), parse_mode="HTML",
                          reply_to_message_id=update.message.message_id)


async def send_reply_bubbles(update: Update, context: ContextTypes.DEFAULT_TYPE, reply: str):
    """Pehle kabhi-kabhi lamba reply 2 bubbles me tootta tha â€” user ko bug laga. Ab hamesha ek complete message."""
    await send_ai_reply(update, reply)


async def _keep_typing(context: ContextTypes.DEFAULT_TYPE, chat_id: int):
    try:
        while True:
            try:
                await context.bot.send_chat_action(chat_id=chat_id, action="typing")
                add_bw("tg", 450)
            except Exception:
                pass
            await asyncio.sleep(4.0)
    except asyncio.CancelledError:
        pass


async def realistic_typing_delay(context, chat_id, text) -> None:
    await asyncio.sleep(random.uniform(0.4, 0.9))


async def get_reply_with_live_typing(context, chat_id: int, coro, existing_typing_task=None):
    typing_task = existing_typing_task or asyncio.create_task(_keep_typing(context, chat_id))
    start = time.time()
    try:
        result = await coro
        target = random.uniform(0.5, 1.1)
        if isinstance(result, str) and result:
            target = min(target + len(result) / 22.0, 3.5)  # pehle 2.5-7.5s ka fixed intezaar tha
        remaining = target - (time.time() - start)
        if remaining > 0:
            await asyncio.sleep(remaining)
        return result
    finally:
        typing_task.cancel()
        try:
            await typing_task
        except asyncio.CancelledError:
            pass


# Telegram ki allowed reaction list me jo emojis hain wahi (pehle ðŸ˜‚ ðŸ‘‹ ðŸ¥³ invalid the, silently fail hote the)
def pick_reaction(text: str):
    low = text.lower()
    tokens = set(re.findall(r"[a-z]+", low))
    if tokens & {"love", "pyaar", "ilysm", "ily", "babu", "jaan"} or "â¤" in text:
        return "â¤"
    if tokens & {"lol", "lmao", "haha", "hahaha", "funny", "mazaak", "joke", "comedy"} or "ðŸ˜‚" in text or "ðŸ¤£" in text:
        return "ðŸ¤£"
    if tokens & {"sad", "cry", "dukhi", "rip", "miss", "akela"} or "ðŸ˜­" in text:
        return "ðŸ˜¢"
    if tokens & {"thank", "thanks", "shukriya", "thx", "ty"}:
        return "ðŸ™"
    if tokens & {"party", "celebrate", "congrats", "congratulations", "happy"}:
        return "ðŸŽ‰"
    if tokens & {"wow", "nice", "good", "mast", "badiya", "cool", "great", "awesome"} or "ðŸ”¥" in text:
        return "ðŸ”¥"
    if tokens & {"hi", "hello", "hey", "namaste", "namaskar", "yo", "hola"}:
        return "ðŸ¤—"
    if random.random() < 0.2:
        return random.choice(["ðŸ‘", "â¤", "ðŸ”¥", "ðŸ¥°", "ðŸ‘", "ðŸ˜", "ðŸ¤”", "ðŸŽ‰", "ðŸ‘€"])
    return None


async def send_sneha_reaction(update: Update):
    try:
        if update.message and update.message.text:
            r = pick_reaction(update.message.text)
            if r:
                add_bw("tg", 500)
                await update.message.set_reaction(reaction=[ReactionTypeEmoji(emoji=r)])
    except Exception:
        pass


# ============================================================
# COMMANDS
# ============================================================
async def start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    bot_username = context.bot.username
    user = update.effective_user
    _spawn(save_broadcast_user_async(user.id))
    user_name = html.escape(user.first_name or "Buddy")
    bot_name = html.escape(context.bot.first_name or "AI Girl Bot")
    indent = "\u200e " * 14
    emo_row = " ".join(f'<tg-emoji emoji-id="{i}">ðŸ’ƒ</tg-emoji>' for i in
                       ("5789593740091857906", "5792001889600022897", "5789579686958865077", "5789419819686173268",
                        "5789588379972671766", "5791677275971787880", "5792001889600022897"))
    dance = '<tg-emoji emoji-id="5161221487608201804">ðŸ’ƒ</tg-emoji>'
    star = '<tg-emoji emoji-id="5362079447136610876">âœ¨</tg-emoji>'
    welcome_text = (
        f"\n{indent}{emo_row}\n\n"
        f"<blockquote>"
        f"<b>{dance} â‚ ÊœÑ”Ê {user_name}! Ï»á´§ÉªÉ´ {bot_name} ÊœÏ…É´</b>\n\n"
        f"<b>{dance} â‚ á´›Ï…Ï»Êœá´§Ê€Éª êœ±Ï»á´§Ê€á´› á´…á´êœ±á´›, á´„Êœá´§á´›, É¢á´§Ï»Ñ”êœ±, á´§Ï…Ê€ Ï»á´§êœ±á´›Éª</b>\n\n"
        f"<b>{dance} â‚ Ï»á´§á´‹Ñ” Ï»Ñ” á´§á´…Ï»ÉªÉ´ êœ°á´Ê€ êœ±Ï…ÊŸÊŸ É¢Ê€á´Ï…Ï Ï»á´§É´á´§É¢Ñ”Ï»Ñ”É´á´› á´§É´á´… êœ±Ï»á´§Ê€á´› êœ°Ñ”á´€á´›Ï…Ê€Ñ”êœ±</b>\n"
        f"</blockquote>\n\n"
        f'{star} <b> â‚ á´˜á´á´¡Ñ”Ê€Ñ”á´… Ê™Ê,</b> <a href="https://t.me/KnowRajpapa">Ê€á´§á´Š Ï™Ï…á´§É´á´›Ï…Ï» á´„á´Ê€Ñ”</a>\n\n'
        f'{star} <b> â‚ á´…Ñ”á´ Ñ”ÊŸá´á´˜Ñ” Ê™Ê,</b> <a href="https://t.me/its_raj_king">Ê€á´§á´Š á´„ÊœÑ”á´§á´›êœ± á´á´¡É´Ñ”Ê€</a>\n'
    )
    kb = InlineKeyboardMarkup([
        [InlineKeyboardButton("á´§á´…á´… Ï»Ñ” Ê™á´§Ê™Ê", url=f"https://t.me/{bot_username}?startgroup=start", style=ButtonStyle.PRIMARY, icon_custom_emoji_id=PREMIUM_EMOJIS["kidnap"])],
        [InlineKeyboardButton("á´…Ñ”á´ Ñ”ÊŸá´á´˜Ñ”Ê€", url="https://t.me/its_raj_king", style=ButtonStyle.DANGER, icon_custom_emoji_id=PREMIUM_EMOJIS["developer"]),
         InlineKeyboardButton("á´Šá´ÉªÉ´ á´„Êœá´§É´É´Ñ”ÊŸ", url="https://t.me/KnowRajpapa", style=ButtonStyle.PRIMARY, icon_custom_emoji_id=PREMIUM_EMOJIS["channel"])],
        [InlineKeyboardButton("á´„Êœá´§á´› É¢Ê€á´Ï…á´˜", url="https://t.me/+0xoXWln4qiM2NTY9", style=ButtonStyle.PRIMARY, icon_custom_emoji_id=PREMIUM_EMOJIS["support"])],
    ])
    try:
        await update.message.reply_photo(photo=WELCOME_IMAGE_URL, caption=welcome_text, parse_mode="HTML", reply_markup=kb)
    except Exception as e:
        logger.error(f"start error: {e}")
        try:
            await update.message.reply_text(re.sub(r"<[^>]+>", "", welcome_text), reply_markup=kb)
        except Exception:
            pass


async def help_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await update.message.reply_text(
        "Main Sneha ðŸ˜Š seedha baat karo, ya ye try karo:\n\n"
        "/roast, mazedaar roast (kisi ke message pe reply karke bhi)\n"
        "/shayari [topic], ek chhoti shayari\n"
        "/joke, ek joke\n"
        "/ship @naam1 @naam2, couple meter\n"
        "/truth /dare, game\n"
        "/kiss /slap /hug /pat, GIF ke saath (reply ya @naam)\n"
        "/crush @naam, aaj ka crush level\n"
        "/daily, roz ka coin bonus (streak jitna badhega, bonus utna badhega)\n"
        "/rob @naam, kisi ke coins churao (pakde gaye toh jurmana dena padega)\n"
        "/slots 50, coins ka casino (triple = 6x jeet)\n"
        "/coins, apna wallet (reply karke kisi aur ka bhi)\n"
        "/rich, group ke ameer log â€” neeche button se ðŸŒ All India Richest bhi\n"
        "/profile, dosti level aur streak (kisi ke message pe reply karke unka bhi)\n"
        "/chatters, group ke top chatters\n"
        "/couple, aaj ka couple (group me)\n"
        "/new, WordSeek game (/wordseek help ke liye)\n"
        "/memory, main tumhare baare me kya jaanti hoon\n"
        "/gender ladka ya ladki, agar main galat samjhun toh sudhar do\n"
        "/forget, meri memory se tumhara data delete\n"
        "Group me random baaton pe bhi chat karti hoon; mere msg pe reply ya @mention karo toh turant reply ðŸ¥°\n"
        "Voice note bhejo toh sun leti hoon ðŸŽ§, photo bhejo toh dekh leti hoon ðŸ–¼ï¸ â€” jawab text me hi aata hai")


async def ping_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    t = time.time()
    m = await update.message.reply_text("pong ðŸ“")
    await m.edit_text(f"pong ðŸ“ {int((time.time() - t) * 1000)}ms")


async def bw_text() -> str:
    now = datetime.now(timezone.utc)
    row = await adb(get_bw_month_db, now.strftime("%Y%m")) if DATABASE_URL else None
    tot = {k: (row or {}).get(k, 0) + _bw_delta.get(k, 0) for k in ("groq", "voice", "db", "tg", "other")}
    total = sum(tot.values()) * 1.15  # TLS/headers ka overhead
    limit = float(os.getenv("RENDER_BW_LIMIT_GB", "5")) * 1024 ** 3
    elapsed = max(now.day - 1 + now.hour / 24, 0.5)
    proj = total / elapsed * calendar.monthrange(now.year, now.month)[1]
    fmt = lambda b: f"{b / 1024 ** 2:.0f} MB" if b < 1024 ** 3 else f"{b / 1024 ** 3:.2f} GB"
    txt = (f"ðŸ“¡ Render Bandwidth (is mahine, andaza)\nâ€¢ Ab tak: {fmt(total)} / {limit / 1024 ** 3:.0f} GB ({total / limit * 100:.1f}%)\n"
           f"â€¢ Isi raftaar se mahine ant tak: ~{fmt(proj)}\n"
           f"â€¢ LLM {fmt(tot['groq'])} | Voice {fmt(tot['voice'])} | DB {fmt(tot['db'])} | Telegram {fmt(tot['tg'])} | Other {fmt(tot['other'])}")
    if proj > limit * 0.9:
        txt += "\nâš ï¸ Limit ke paas! GROUP_REPLY_CHANCE kam karo."
    return txt


async def bw_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if update.effective_user.id == OWNER_ID:
        await update.message.reply_text(await bw_text())


async def stats_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    try:
        if update.effective_user.id != OWNER_ID:
            return
        now = time.time()
        reset_daily_if_new_day()
        cap = f"/{NV_DAILY_REQUESTS}" if NV_DAILY_REQUESTS else " (cap nahi)"
        lines = []
        for (k, m), st in sorted(_nv_state.items(), key=lambda x: -x[1]["req"]):
            state = "â˜ ï¸ dead" if st["dead"] > now else f"â„ï¸ {int(st['cool'] - now)}s" if st["cool"] > now else "âœ…"
            lines.append(f"â€¢ {m.split('/')[-1]}: {st['req']} req | {st['tok'] / 1e3:.0f}K tok | 429:{st['c429']} | {state}")
        tags = " | ".join(f"{k} {v[0]}r/{v[1] / 1e3:.0f}K" for k, v in sorted(_tag_stats.items(), key=lambda x: -x[1][1]))
        rej = ", ".join(f"{k} {v}" for k, v in sorted(_reject_count.items(), key=lambda x: -x[1])) or "0"
        text = (f"ðŸ“Š Bot Usage\n\nðŸ• {now_ist_str()}\nðŸ¤– NVIDIA keys {len(NVIDIA_API_KEYS)} | RPM/model {NV_RPM}\n"
                f"ðŸ“š Chat pool: {', '.join(m.split('/')[-1] for m in _nv['chat']) or 'abhi load nahi'}\n"
                f"ðŸ“š Small: {', '.join(m.split('/')[-1] for m in _nv['small']) or '-'}\n"
                f"ðŸ“† Aaj requests: {_nv_req_today}{cap}\n" + "\n".join(lines) +
                f"\nðŸ§© Kaam ke hisaab se: {tags or '-'}\nâ™»ï¸ Rejects: {rej}\n"
                f"âš ï¸ Aakhri LLM fail: {_last_fail['msg'] or 'koi nahi'}\n"
                f"ðŸŽ›ï¸ Mode: {'ECONOMY' if (budget_used() >= ECON_START or llm_down()) else 'normal'}\n"
                f"â³ In-flight: {MAX_CONCURRENT_REQUESTS - _concurrency_semaphore._value}/{MAX_CONCURRENT_REQUESTS}\n"
                f"ðŸ‘¥ Chats in RAM: {len(conversation_memory)}")
        text += "\n\n" + await bw_text()
        await update.message.reply_text(text[:4000])
    except Exception as e:
        logger.error(f"stats error: {e}")


async def resetkeys_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    global _nv_auth_bad_until
    if update.effective_user.id != OWNER_ID:
        await update.message.reply_text("âŒ Sirf owner use kar sakta hai.")
        return
    for st in _nv_state.values():
        st["cool"] = st["dead"] = 0.0
    _nv_auth_bad_until = 0.0
    await nv_ensure_ready(force=True)
    await update.message.reply_text(f"âœ… Reset ho gaya. Chat pool: {', '.join(_nv['chat'])}")


async def memory_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    uid = update.effective_user.id
    args = context.args
    if args and uid != OWNER_ID:
        await update.message.reply_text("âŒ Dusron ki memory sirf owner dekh sakta hai.")
        return
    if args:
        target = args[0]
        try:
            if target.startswith("@"):
                tid = (await context.bot.get_chat(target)).id
            else:
                tid = int(target)
        except ValueError:
            await update.message.reply_text("âŒ Galat format. /memory @username ya /memory 123456")
            return
        except Exception:
            await update.message.reply_text("âŒ User nahi mila ya bot ko unki info nahi hai.")
            return
        s = await adb(get_user_summary, tid)
        await update.message.reply_text(f"ðŸ§  {target} ki memory:\n{s or 'Khali hai.'}")
    else:
        s = await adb(get_user_summary, uid)
        await update.message.reply_text(f"ðŸ§  Tumhari memory:\n{s or 'Khali hai.'}")


async def forget_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    uid = update.effective_user.id
    await adb(delete_user_data, uid)
    conversation_memory.pop(uid, None)
    user_msg_counter.pop(uid, None)
    _last_summarized_count.pop(uid, None)
    _stats.pop(uid, None)
    await update.message.reply_text("Ho gaya, sab bhula diya maine ðŸ™ ab hum fresh start karte hain.")


async def dbcheck_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if update.effective_user.id != OWNER_ID:
        await update.message.reply_text("âŒ Sirf owner use kar sakta hai.")
        return
    if not DATABASE_URL:
        await update.message.reply_text("âŒ DATABASE_URL set nahi hai.")
        return
    try:
        total = (await adb(db_exec, "SELECT COUNT(*) FROM user_memory", (), "one"))[0]
        s = await adb(get_user_summary, update.effective_user.id)
        await update.message.reply_text(f"âœ… DB OK ({total} users ki memory)\n\n" + (f"Tumhari:\n{s}" if s else "Tumhari memory abhi nahi bani."))
    except Exception as e:
        await update.message.reply_text(f"DB check error: {e}")


async def backup_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if update.effective_user.id != OWNER_ID:
        await update.message.reply_text("âŒ Sirf owner use kar sakta hai.")
        return
    if not DATABASE_URL:
        await update.message.reply_text("âŒ DATABASE_URL set nahi hai.")
        return
    try:
        await update.message.reply_text(f"â³ Backup ban raha hai... ({now_ist_str()})")
        rows = await adb(db_exec, "SELECT user_id, summary, updated_at FROM user_memory", (), "all")
        data = {"backup_time_ist": now_ist_str(), "total_users": len(rows),
                "users": [{"user_id": r[0], "summary": r[1], "updated_at": r[2]} for r in rows]}
        await context.bot.send_document(chat_id=update.effective_chat.id,
                                        document=json.dumps(data, ensure_ascii=False, indent=2).encode("utf-8"),
                                        filename=f"sneha_backup_{time.strftime('%Y%m%d_%H%M%S')}.json",
                                        caption=f"âœ… Backup complete, {len(rows)} users\nðŸ• {now_ist_str()}")
    except Exception as e:
        await update.message.reply_text(f"âŒ Backup fail hua: {e}")


def _migrate_sync(old_url):
    oc = psycopg2.connect(old_url)
    try:
        cur = oc.cursor()
        cur.execute("SELECT user_id, summary, updated_at FROM user_memory"); users = cur.fetchall()
        cur.execute("SELECT user_id, started_at FROM broadcast_users"); bro = cur.fetchall()
        cur.execute("SELECT chat_id, title, added_at FROM active_groups"); grp = cur.fetchall()
    finally:
        oc.close()
    for u, s, t in users:
        db_exec("INSERT INTO user_memory (user_id, summary, updated_at) VALUES (%s,%s,%s) ON CONFLICT (user_id) DO UPDATE SET summary=%s, updated_at=%s", (u, s, t, s, t))
    for u, t in bro:
        db_exec("INSERT INTO broadcast_users (user_id, started_at) VALUES (%s,%s) ON CONFLICT (user_id) DO NOTHING", (u, t))
    for c, ti, t in grp:
        db_exec("INSERT INTO active_groups (chat_id, title, added_at) VALUES (%s,%s,%s) ON CONFLICT (chat_id) DO UPDATE SET title=%s, added_at=%s", (c, ti, t, ti, t))
    return len(users), len(bro), len(grp)


async def migrate_memory_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if update.effective_user.id != OWNER_ID:
        await update.message.reply_text("âŒ Sirf owner use kar sakta hai.")
        return
    old_url = os.getenv("OLD_DATABASE_URL")
    if not DATABASE_URL or not old_url:
        await update.message.reply_text("âŒ DATABASE_URL ya OLD_DATABASE_URL set nahi hai.")
        return
    msg = await update.message.reply_text("ðŸ”„ Purani memory copy ho rahi hai...")
    try:
        u, b, g = await adb(_migrate_sync, old_url)
        await msg.edit_text(f"âœ… Migration complete!\nðŸ“¦ user_memory: {u}\nðŸ“¦ broadcast_users: {b}\nðŸ“¦ active_groups: {g}")
    except Exception as e:
        await msg.edit_text(f"âŒ Migration error: {e}")


async def syncgroup_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if update.effective_user.id != OWNER_ID:
        await update.message.reply_text("âŒ Sirf owner use kar sakta hai.")
        return
    if not DATABASE_URL:
        await update.message.reply_text("âŒ Database connect nahi hai.")
        return
    msg = await update.message.reply_text("ðŸ”„ Sync shuru ho raha hai...")
    rows = await adb(get_all_active_groups)
    if not rows:
        await msg.edit_text("â„¹ï¸ Database me abhi koi group record nahi hai.")
        return
    checked = active = removed = skipped = 0
    removed_titles = []
    for chat_id, title in rows:
        checked += 1
        try:
            member = await context.bot.get_chat_member(chat_id, context.bot.id)
            if member.status in ("left", "kicked", "banned"):
                await delete_active_group_async(chat_id)
                removed += 1
                removed_titles.append(title or str(chat_id))
            else:
                active += 1
                try:
                    co = await context.bot.get_chat(chat_id)
                    if co and co.title and co.title != title:
                        await save_active_group_async(chat_id, co.title)
                except Exception:
                    pass
        except Exception as e:
            s = str(e).lower()
            if "forbidden" in s or "chat not found" in s or "kicked" in s:
                await delete_active_group_async(chat_id)
                removed += 1
                removed_titles.append(title or str(chat_id))
            else:
                skipped += 1
                active += 1
        await asyncio.sleep(0.1)
    text = f"âœ… Sync complete!\n\nðŸ“‹ Checked: {checked}\nâœ… Active: {active}\nðŸ—‘ï¸ Removed: {removed}\n"
    if skipped:
        text += f"â³ Skipped: {skipped}\n"
    if removed_titles:
        text += "\nðŸ—‘ï¸ Removed groups:\n" + "\n".join(f"â€¢ {t}" for t in removed_titles[:10])
        if len(removed_titles) > 10:
            text += f"\n...aur {len(removed_titles) - 10} aur"
    await msg.edit_text(text)


# ---------- WordSeek ----------
async def wordseek_help(update, context):
    await update.message.reply_text(engine.get_help())


async def _start_ws(update, length):
    _, reply = engine.start_game(update.effective_chat.id, update.effective_user.id, length)
    await update.message.reply_text(reply)


async def wordseek_new(update, context):
    length = 5
    if context.args and context.args[0].isdigit() and int(context.args[0]) in (4, 5, 6):
        length = int(context.args[0])
    await _start_ws(update, length)


async def wordseek_new4(update, context): await _start_ws(update, 4)
async def wordseek_new5(update, context): await _start_ws(update, 5)
async def wordseek_new6(update, context): await _start_ws(update, 6)


async def wordseek_end(update, context):
    is_admin = False
    if update.effective_chat.type in ("group", "supergroup"):
        try:
            m = await context.bot.get_chat_member(update.effective_chat.id, update.effective_user.id)
            is_admin = m.status in ("administrator", "creator")
        except Exception:
            pass
    _, reply = engine.end_game(update.effective_chat.id, update.effective_user.id, is_admin)
    await update.message.reply_text(reply)


async def wordseek_lb(update, context):
    await update.message.reply_text(engine.get_leaderboard(update.effective_chat.id, update.effective_chat.title or "Leaderboard"))


# ---------- Fun commands ----------
PERSONA_MINI = ("Tum Sneha ho, witty aur thodi flirty ladki jo Hinglish (sirf Roman script) me bolti hai. "
                "Koi markdown ya heading nahi, sirf chat text. Exactly 1 emoji in me se: " + " ".join(PROMPT_EMOJIS))

TRUTHS = ["Aakhri baar kisse jhooth bola tha aur kyun?", "Phone me sabse embarrassing cheez kya hai?",
          "Aaj tak ka sabse bada darr kya hai?", "Kis cheez pe sabse zyada paisa waste kiya hai?",
          "Group me kiska chat dekhke sabse zyada hasi aati hai?", "Aakhri baar kab roye the aur kyun?",
          "Koi aisi aadat jo kisi ko nahi pata?", "Crush ka naam batao (initial bhi chalega) ðŸ˜",
          "Sabse ajeeb sapna kaunsa aaya tha?", "Kaunsa secret hai jo ab tak chhupaya hai?"]
DARES = ["Group me apni sabse purani selfie bhejo ðŸ˜‚", "Apne last chat ka screenshot bhejo (private chhodke)",
         "Ek minute tak sirf shayari me baat karo", "Apne naam se ek funny rap likho",
         "Voice note me kisi janwar ki awaaz nikalo", "Apni profile pic 1 ghante ke liye badlo",
         "Group me kisi ko bina wajah compliment do", "Next 5 messages sirf emojis me likho"]
SHIP_COMMENTS = [(20, "Bhai ye toh dost bhi nahi ban sakte ðŸ˜ª"), (40, "Thoda scope hai, mehnat lagegi ðŸ™"),
                 (60, "Chalta hai, setting ho sakti hai ðŸ˜Š"), (80, "Arey wah, jodi mast hai ðŸ”¥"),
                 (101, "Shaadi ka card kab chhap raha hai? ðŸ¥°")]


def _cooldown_ok(uid: int, secs: float = 12.0) -> bool:
    now = time.time()
    if now - _cmd_cooldown.get(uid, 0) < secs:
        return False
    _cmd_cooldown[uid] = now
    return True


async def _ai_fun(prompt: str, max_tokens: int = 300):
    text = await call_llm([{"role": "system", "content": PERSONA_MINI}, {"role": "user", "content": prompt}],
                           model=CHAT_MODEL, temperature=1.0, max_tokens=max_tokens, timeout=20.0, tag="fun")
    if not text:
        return None
    text = re.sub(r"<think[\s\S]*?</think>", "", text, flags=re.I).replace("**", "").strip()
    text = sanitize_reply_emojis(text)
    return None if has_devanagari(text) else text


async def _run_fun(update, context, prompt, max_tokens=300):
    if not _cooldown_ok(update.effective_user.id):
        return
    typing = asyncio.create_task(_keep_typing(context, update.effective_chat.id))
    try:
        text = await _ai_fun(prompt, max_tokens)
    finally:
        typing.cancel()
    if text:
        await safe_reply_text(update, text, reply_to_message_id=update.message.message_id)
    else:
        await update.message.reply_text(random.choice(BUSY_REPLIES))


async def roast_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    rm = update.message.reply_to_message
    if context.args:
        target = " ".join(context.args)[:40]
    elif rm and rm.from_user and not rm.from_user.is_bot:
        target = rm.from_user.first_name or "ye banda"
    else:
        target = update.effective_user.first_name or "tum"
    await _run_fun(update, context,
                   f"{target} ko ek halka phulka, funny roast do (3-4 line). Sirf unke naam/aadat/behaviour pe mazaak, "
                   "gaali nahi. Dharm, jaati, body, family, gender ya kisi bimari pe bilkul nahi. Aakhir me ek pyaar wali line.")


async def shayari_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    topic = " ".join(context.args)[:60] if context.args else random.choice(["chai", "yaari", "intezaar", "baarish", "neend", "dil"])
    await _run_fun(update, context, f"'{topic}' pe 4 line ki original, thodi funny shayari likho. Kisi mashhoor shayar ki line copy mat karna.", 250)


async def joke_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await _run_fun(update, context, "Ek chhota, saaf-suthra, original desi joke sunao (3 line max). Koi gandi ya sensitive baat nahi.", 200)


async def truth_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text("Truth ðŸ˜\n" + random.choice(TRUTHS))


async def dare_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text("Dare ðŸ”¥\n" + random.choice(DARES))


async def ship_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    names = list(context.args[:2])
    rm = update.message.reply_to_message
    me = update.effective_user.first_name or "Tum"
    if not names and rm and rm.from_user:
        names = [me, rm.from_user.first_name or "Wo"]
    elif len(names) == 1:
        names = [me, names[0]]
    if len(names) < 2:
        await update.message.reply_text("Aise use karo: /ship @naam1 @naam2 (ya kisi ke message pe reply karke /ship)")
        return
    a, b = [n.lstrip("@")[:25] for n in names]
    pct = int(hashlib.md5("|".join(sorted([a.lower(), b.lower()])).encode()).hexdigest(), 16) % 101
    comment = next(c for lim, c in SHIP_COMMENTS if pct < lim)
    bar = "â–ˆ" * (pct // 10) + "â–‘" * (10 - pct // 10)
    await update.message.reply_text(f"ðŸ’˜ {a} x {b}\n\n{bar} {pct}%\n\n{comment}")


# ---------- Action commands (GIF) + crush ----------
_act_cooldown = {}
ACTIONS = {
    "kiss": ["{a} ne {b} ko pyaar se kiss kiya ðŸ’‹", "{a} ne {b} ko sabke saamne kiss kar diya ðŸ˜³ðŸ’‹", "{b} ko {a} ki taraf se ek pyaari si kiss ðŸ’‹"],
    "slap": ["{a} ne {b} ko ek zordaar thappad maara ðŸ‘‹ðŸ˜¤", "{a} ka haath chal gaya, {b} ab gaal sehla raha hai ðŸ˜‚", "{b} ko {a} se thappad mil gaya, kuch to kiya hoga ðŸ‘‹"],
    "hug": ["{a} ne {b} ko tight hug diya ðŸ¤—", "{a} aur {b} ka pyaara sa hug ðŸ¥°", "{a} ne {b} ko gale laga liya ðŸ¤—"],
    "pat": ["{a} ne {b} ke sar pe pyaar se haath fera ðŸ¥°", "{b} ko {a} ne good boy/girl wala pat diya ðŸ˜Š", "{a} ne {b} ko pat pat kiya ðŸ¥°"],
}
CRUSH_COMMENTS = [(15, "Ye toh seedha friend zone ka ticket hai ðŸ˜ª"), (35, "Halka sa spark hai, par abhi door ki baat ðŸ™"),
                  (55, "Dil me kuch kuch hota hai ðŸ˜Š"), (80, "Arey wah, crush pakka hai, ab propose kab? ðŸ”¥"),
                  (101, "Ye toh seedha pyaar hai, shaadi ki taiyari karo ðŸ¥°")]


def _mention(uid, name):
    name = html.escape(name or "koi")
    return f'<a href="tg://user?id={uid}">{name}</a>' if uid else name


async def resolve_target(update: Update, context):
    """(user_id|None, naam|None, is_bot). Reply > text_mention > @username arg (bot.get_chat se asli id nikalti hai)."""
    msg = update.message
    rm = msg.reply_to_message
    if rm and rm.from_user:
        u = rm.from_user
        return u.id, (u.first_name or "koi"), u.is_bot
    for ent in msg.entities or []:
        if ent.type == "text_mention" and ent.user:
            return ent.user.id, (ent.user.first_name or "koi"), ent.user.is_bot
    if context.args:
        raw = " ".join(context.args)[:30]
        arg = (context.args[0] or "").strip()
        if arg.startswith("@") and len(arg) > 2:
            try:   # @username -> user id (bot ne wo user kahin dekha ho toh chalta hai)
                full = await context.bot.get_chat(arg)
                if full and full.id and not full.is_bot:
                    return full.id, (full.first_name or arg), False
            except Exception:
                pass
        return None, raw, False
    return None, None, False


async def fetch_action_gif(action: str):
    import httpx
    try:
        async with httpx.AsyncClient(timeout=6) as c:
            for url, pick in ((f"https://nekos.best/api/v2/{action}", lambda j: j["results"][0]["url"]),
                              (f"https://api.waifu.pics/sfw/{action}", lambda j: j["url"])):
                try:
                    r = await c.get(url)
                    return pick(r.json())
                except Exception:
                    continue
    except Exception:
        pass
    return None


async def _action_command(update: Update, context: ContextTypes.DEFAULT_TYPE, action: str):
    me = update.effective_user
    now = time.time()
    if now - _act_cooldown.get(me.id, 0) < 8:
        return
    tid, tname, is_bot = await resolve_target(update, context)
    if not tname:
        await update.message.reply_text(f"Aise use karo: /{action} @naam (ya kisi ke message pe reply karke /{action})")
        return
    _act_cooldown[me.id] = now
    if tid == context.bot.id or is_bot:
        await update.message.reply_text({"kiss": "Chhi, mujhe nahi, apne partner ko karo ðŸ˜ª", "slap": "Mujhe maaroge? Haath tod dungi ðŸ˜¤",
                                         "hug": "Aww, aao aao, virtual hug ðŸ¤—", "pat": "Hehe, thank you ðŸ¥°"}[action])
        return
    if tid == me.id:
        await update.message.reply_text("Khud ko? ðŸ˜‚ Kisi aur ko try karo na " + random.choice(PROMPT_EMOJIS))
        return
    caption = random.choice(ACTIONS[action]).format(a=_mention(me.id, me.first_name), b=_mention(tid, tname.lstrip("@") if not tid and not tname.startswith("@") else tname))
    gif = await fetch_action_gif(action)
    try:
        if gif:
            await update.message.reply_animation(animation=gif, caption=caption, parse_mode="HTML")
            return
    except Exception as e:
        logger.warning(f"gif send fail: {str(e)[:100]}")
    await safe_reply_text(update, caption, parse_mode="HTML")


async def kiss_command(update, context): await _action_command(update, context, "kiss")
async def slap_command(update, context): await _action_command(update, context, "slap")
async def hug_command(update, context): await _action_command(update, context, "hug")
async def pat_command(update, context): await _action_command(update, context, "pat")


async def crush_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    me = update.effective_user
    tid, tname, is_bot = await resolve_target(update, context)
    if not tname:
        await update.message.reply_text("Aise use karo: /crush @naam (ya kisi ke message pe reply karke /crush)")
        return
    if tid == me.id:
        await update.message.reply_text("Apne hi upar crush? ðŸ˜‚ Self love achhi cheez hai par kisi aur ka naam lo na")
        return
    # direction + din ke hisaab se: aaj ka level, kal alag aa sakta hai
    seed = f"{me.id}|{tid or tname.lower()}|{datetime.now(IST).strftime('%Y%m%d')}"
    pct = int(hashlib.md5(seed.encode()).hexdigest(), 16) % 101
    comment = next(c for lim, c in CRUSH_COMMENTS if pct < lim)
    bar = "â–ˆ" * (pct // 10) + "â–‘" * (10 - pct // 10)
    await safe_reply_text(update, f"ðŸ’˜ {_mention(me.id, me.first_name)} ka {_mention(tid, tname)} pe aaj ka crush level\n\n{bar} {pct}%\n\n{html.escape(comment)}",
                          parse_mode="HTML")


# ---------- Dosti level, streak, group top chatters, couple of the day ----------
LEVELS = [(0, "Ajnabi"), (10, "Jaan-pehchaan"), (30, "Dost"), (75, "Achha Dost"), (150, "Bestie"), (300, "Khaas Dost"), (600, "Dil ke kareeb")]
STREAK_MILESTONES = (3, 7, 14, 30, 50, 100)
_stats = {}      # user_id -> {"msgs","streak","best","last_day","dirty"}
_ga_buf = {}     # (chat_id, user_id) -> [naam, naye messages]
_couple_cache = {}
COUPLE_LINES = ["Nazar na lage ðŸ¥°", "Aaj ki sabse pyaari jodi ðŸ˜", "Ab toh shaadi ka card chhapwana padega ðŸ˜‚", "Group ki nayi jodi, sabko mubarak ho ðŸŽ‰"]


def level_info(msgs: int):
    idx = max(i for i, (t, _) in enumerate(LEVELS) if msgs >= t)
    if idx == len(LEVELS) - 1:
        return idx, LEVELS[idx][1], None, 1.0
    prev, nxt = LEVELS[idx][0], LEVELS[idx + 1][0]
    return idx, LEVELS[idx][1], nxt - msgs, (msgs - prev) / (nxt - prev)


async def get_stats(uid: int) -> dict:
    st = _stats.get(uid)
    if st is None:
        row = await adb(load_stats_db, uid) if DATABASE_URL else None
        st = row or {"msgs": 0, "streak": 0, "best": 0, "last_day": ""}
        st["dirty"] = False
        _stats[uid] = st
    return st


async def bump_stats(uid: int, private: bool, name: str = "") -> list:
    """Sneha se ek interaction gina, level-up / streak milestone ke cute notes wapas karta hai."""
    st = await get_stats(uid)
    old_lvl = level_info(st["msgs"])[0]
    st["msgs"] += 1
    notes = []
    # economy: baat karne pe bhi coins milte hain (ECON_PASSIVE_PER_REPLY)
    try:
        await get_econ(uid, name)
        add_coins(uid, ECON_PASSIVE_PER_REPLY, earned=True)
    except Exception:
        pass
    n = datetime.now(IST)
    today, yday = n.strftime("%Y%m%d"), (n - timedelta(days=1)).strftime("%Y%m%d")
    if st["last_day"] != today:
        st["streak"] = st["streak"] + 1 if st["last_day"] == yday else 1
        st["best"] = max(st["best"], st["streak"])
        st["last_day"] = today
        if private and st["streak"] in STREAK_MILESTONES:
            add_coins(uid, 100, earned=True)
            notes.append(random.choice([f"ðŸ”¥ aap lagatar {st['streak']} din se mujhse baat kar rahe hain, ab toh aadat si ho gayi hai ðŸ˜Š",
                                        f"{st['streak']} din ka streak ho gaya aapka ðŸ”¥ mujhe bhi accha lagta hai aapse baat karna"]))
    new_lvl, name, _, _ = level_info(st["msgs"])
    if new_lvl > old_lvl:
        add_coins(uid, 50, earned=True)
        notes.append(random.choice([f"waise ek baat bataun? baat karte karte hum ab '{name}' wale ban gaye hain ðŸ¥°",
                                    f"level up! ðŸŽ‰ aapke aur mere beech ab '{name}' wali dosti ho gayi hai"]))
    st["dirty"] = True
    return notes


def record_group_activity(chat_id: int, user_id: int, name: str):
    k = (chat_id, user_id)
    cur = _ga_buf.get(k)
    _ga_buf[k] = [name[:40], (cur[1] if cur else 0) + 1]


async def stats_flush_watcher():
    while True:
        await asyncio.sleep(30)
        try:
            for uid, st in [(u, dict(x)) for u, x in _stats.items() if x.get("dirty")]:
                _stats[uid]["dirty"] = False
                await adb(save_stats_db, uid, st)
            for uid, e in [(u, dict(x)) for u, x in _econ.items() if x.get("dirty")]:
                _econ[uid]["dirty"] = False
                await adb(save_econ_db, uid, e)
            if _ga_buf:
                items = [(c, u, v[0], v[1]) for (c, u), v in _ga_buf.items()]
                _ga_buf.clear()
                await adb(flush_group_activity_db, items, datetime.now(IST).strftime("%Y%m%d"))
            if DATABASE_URL and any(_bw_delta.values()):
                d = dict(_bw_delta)
                for k in _bw_delta:
                    _bw_delta[k] = 0
                await adb(flush_bw_db, datetime.now(timezone.utc).strftime("%Y%m"), d)
        except Exception as e:
            logger.error(f"stats_flush_watcher error: {e}", exc_info=e)


async def profile_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    me = update.effective_user
    tid, tname, is_bot = await resolve_target(update, context)
    uid, name = (tid, tname) if tid and not is_bot else (me.id, me.first_name or "Aap")
    st = await get_stats(uid)
    econ = await get_econ(uid, name) if uid != context.bot.id else None
    idx, lname, need, frac = level_info(st["msgs"])
    bar = "â–ˆ" * int(frac * 10) + "â–‘" * (10 - int(frac * 10))
    nxt = f"\nðŸŽ¯ Agle level me {need} messages baaki" if need else "\nðŸ‘‘ Sabse upar wala level, wah!"
    coins_line = f"\nâœ¨ Coins: {_fmt_coins(econ['coins'])}" if econ else ""
    await safe_reply_text(update, f"ðŸ‘¤ <b>{html.escape(name)}</b> ki Sneha ke saath dosti\n\nâ¤ï¸ Level {idx + 1}: <b>{lname}</b>\n{bar}\n"
                                  f"ðŸ’¬ Messages: {st['msgs']}{coins_line}{nxt}\nðŸ”¥ Streak: {st['streak']} din (best {st['best']})", parse_mode="HTML")


async def chatters_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat = update.effective_chat
    if chat.type not in ("group", "supergroup"):
        await update.message.reply_text("Ye command group me chalta hai ðŸ˜Š")
        return
    if _ga_buf:  # taaza numbers dikhane ke liye buffer pehle likh do
        items = [(c, u, v[0], v[1]) for (c, u), v in _ga_buf.items()]
        _ga_buf.clear()
        await adb(flush_group_activity_db, items, datetime.now(IST).strftime("%Y%m%d"))
    today, total = await adb(get_group_top_db, chat.id, datetime.now(IST).strftime("%Y%m%d"))
    if not total:
        await update.message.reply_text("Abhi tak koi data nahi hai, thodi baatein karo phir dekhna ðŸ˜Š")
        return
    medals = ["ðŸ¥‡", "ðŸ¥ˆ", "ðŸ¥‰", "4ï¸âƒ£", "5ï¸âƒ£"]
    fmt = lambda rows: "\n".join(f"{medals[i]} {html.escape(n or 'User')} ({c})" for i, (n, c) in enumerate(rows))
    await safe_reply_text(update, "ðŸ† <b>Aaj ke top chatters</b>\n" + (fmt(today) or "abhi koi nahi") + "\n\nðŸ‘‘ <b>All-time top</b>\n" + fmt(total), parse_mode="HTML")


async def couple_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat = update.effective_chat
    if chat.type not in ("group", "supergroup"):
        await update.message.reply_text("Couple of the day sirf group me hota hai ðŸ˜Š")
        return
    today = datetime.now(IST).strftime("%Y%m%d")
    for k in [k for k in _couple_cache if k[1] != today]:
        del _couple_cache[k]
    key = (chat.id, today)
    if key not in _couple_cache:
        rows = await adb(get_group_members_db, chat.id, time.time() - 7 * 86400)
        if len(rows) < 2:
            await update.message.reply_text("Group me abhi itni activity nahi hai, thodi aur baat karo phir couple chunungi ðŸ˜Š")
            return
        _couple_cache[key] = random.Random(f"{chat.id}{today}").sample(rows, 2)
    (a_id, a_name), (b_id, b_name) = _couple_cache[key]
    await safe_reply_text(update, f"ðŸ’ž <b>Aaj ka couple</b>\n\n{_mention(a_id, a_name)} â¤ï¸ {_mention(b_id, b_name)}\n\n{random.choice(COUPLE_LINES)}",
                          parse_mode="HTML")


# ============================================================
# ECONOMY: coins / daily / rob / slots  (Baka-style, DB-connected)
# ============================================================
ECON_START_COINS = int(os.getenv("ECON_START_COINS", "500"))
ECON_DAILY_BASE = int(os.getenv("ECON_DAILY_BASE", "250"))
ECON_ROB_COOLDOWN = int(os.getenv("ECON_ROB_COOLDOWN", "1800"))   # 30 min
ECON_PASSIVE_PER_REPLY = int(os.getenv("ECON_PASSIVE_PER_REPLY", "2"))

_econ = {}   # uid -> {"coins","last_daily","daily_streak","last_rob","robs_won","robs_lost","total_earned","name","dirty","seen"}


def _fmt_coins(n) -> str:
    return f"{int(max(0, n)):,}"


async def get_econ(uid: int, name: str = "") -> dict:
    e = _econ.get(uid)
    if e is None:
        row = await adb(load_econ_db, uid) if DATABASE_URL else None
        e = {"coins": ECON_START_COINS, "last_daily": "", "daily_streak": 0, "last_rob": 0.0,
             "robs_won": 0, "robs_lost": 0, "total_earned": 0}
        if row:
            e.update(row)
        _econ[uid] = e
    if name:
        e["name"] = name[:40]
    e["seen"] = time.time()
    return e


def add_coins(uid: int, delta: int, earned: bool = False):
    e = _econ.get(uid)
    if not e:
        return
    e["coins"] = max(0, int(e["coins"]) + int(delta))
    if delta > 0 and earned:
        e["total_earned"] = int(e["total_earned"]) + int(delta)
    e["dirty"] = True
    e["seen"] = time.time()


async def coins_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    me = update.effective_user
    tid, tname, is_bot = await resolve_target(update, context)
    uid, name = (tid, tname) if tid and not is_bot else (me.id, me.first_name or "Dost")
    if uid == context.bot.id:
        await update.message.reply_text("Mere bag me sirf tumhari baatein hoti hain, coins nahi ðŸ˜ª")
        return
    e = await get_econ(uid, name)
    who = " (unke)" if uid != me.id else ""
    await safe_reply_text(update,
                          f"ðŸ‘‘ <b>{html.escape(e.get('name') or name or 'Dost')}</b> ka wallet{who}\n\n"
                          f"âœ¨ Coins: <b>{_fmt_coins(e['coins'])}</b>\n"
                          f"ðŸ”¥ Daily streak: {e['daily_streak']} din\n"
                          f"ðŸ¤¥ Rob record: {e['robs_won']} safal, {e['robs_lost']} pakde gaye\n\n"
                          f"âœ¨ Roz /daily lo, baat karte raho â€” aur poora game guide /games me hai ðŸ˜Š", parse_mode="HTML")


async def daily_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    uid = update.effective_user.id
    name = update.effective_user.first_name or "Dost"
    e = await get_econ(uid, name)
    now_ist = datetime.now(IST)
    today, yday = now_ist.strftime("%Y%m%d"), (now_ist - timedelta(days=1)).strftime("%Y%m%d")
    if e["last_daily"] == today:
        await safe_reply_text(update, "ðŸ˜´ Aaj ka bonus le liya hai, greedy! ðŸ˜¡ Kal phir aana, pakka wala promise ðŸ˜Š")
        return
    streak = (int(e["daily_streak"]) + 1) if e["last_daily"] == yday else 1
    amt = ECON_DAILY_BASE + min(streak - 1, 10) * 30   # streak badhne pe bonus badhta hai (max ~550)
    e["last_daily"], e["daily_streak"] = today, streak
    add_coins(uid, amt, earned=True)
    await safe_reply_text(update,
                          f"ðŸŽ‰ {html.escape(name)} ko aaj ke <b>{amt}</b> coins mil gaye âœ¨\n"
                          f"ðŸ”¥ Streak: {streak} din" + (f" â€” kal {amt + 30} milenge ðŸ˜Š" if streak <= 10 else " â€” streak bonus full ðŸ‘‘") + "\n"
                          f"âœ¨ Bag me ab {_fmt_coins(e['coins'])} coins hain", parse_mode="HTML")


async def rob_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    me = update.effective_user
    if update.effective_chat.type == "private":
        await update.message.reply_text("ðŸ¤¥ /rob group ka game hai! Apne group me kisi member ke message pe REPLY karke /rob karo ðŸ˜„\n"
                                        "ðŸ’¡ Hint: 40% chance safal, pakde gaye to 100-250 jurmana â€” full guide: /games")
        return
    tid, tname, is_bot = await resolve_target(update, context)
    if is_bot:
        await update.message.reply_text("ðŸ˜… Bots ko rob karne se coins nahi milte, sirf disappointment milta hai")
        return
    if not tid:
        await update.message.reply_text("ðŸ¤¥ Is naam ka user nahi mila. Kisi ke message pe REPLY karke /rob karo, ya @mention karke bhejo\n"
                                        "ðŸ’¡ Hint: 40% chance safal, pakde gaye to 100-250 jurmana â€” full guide: /games")
        return
    if tid == me.id:
        await update.message.reply_text("Khud ko hi rob kar lega? ðŸ˜‚ Apna hi paisa udna fir bhi maza nahi aayega ðŸ¤¥")
        return
    if tid == context.bot.id:
        await update.message.reply_text("Mere coins chhuroge? ðŸ˜¡ Meri khirki me sab dikh jaata hai, kal se baat nahi! ðŸ˜ª")
        return
    robber = await get_econ(me.id, me.first_name or "Dost")
    now = time.time()
    left = ECON_ROB_COOLDOWN - (now - float(robber.get("last_rob") or 0))
    if left > 0:
        await safe_reply_text(update, f"ðŸ˜´ Itni jaldi kya hai? {int(left // 60) + 1} min baad try karo, waise bhi police dekh rahi hai ðŸ˜ª")
        return
    target = await get_econ(tid, tname or "Dost")
    if int(target["coins"]) < 50:
        await safe_reply_text(update, f"ðŸ¤¥ {html.escape(tname or 'Dost')} ke bag me toh sirf {_fmt_coins(target['coins'])} coins hain, "
                                      f"chori ke laayak kuch nahi ðŸ˜ª kisi ameer ko dekho")
        return
    robber["last_rob"], robber["dirty"] = now, True
    if random.random() < 0.40:
        loot = max(20, min(random.randint(15, 35) * int(target["coins"]) // 100, 800))
        add_coins(me.id, loot)
        add_coins(tid, -loot)
        robber["robs_won"] = int(robber["robs_won"]) + 1
        await safe_reply_text(update,
                              f"ðŸ¤¥ {_mention(me.id, me.first_name)} ne {_mention(tid, tname)} ko dhokha de diya!\n\n"
                              f"ðŸ”¥ {_fmt_coins(loot)} coins chori ho gaye, ab tak ka record: {robber['robs_won']} safal choriyan âœ¨\n"
                              f"âœ¨ Bag me ab {_fmt_coins(robber['coins'])} coins hain", parse_mode="HTML")
    else:
        fine = random.randint(100, 250)
        add_coins(me.id, -fine)
        add_coins(tid, fine)
        robber["robs_lost"] = int(robber["robs_lost"]) + 1
        await safe_reply_text(update,
                              f"ðŸ˜¡ Pakde gaye! {html.escape(tname or 'Dost')} ne tumhe rang-e-haathon pakad liya ðŸ˜ª\n\n"
                              f"ðŸ¤¥ {_fmt_coins(fine)} coins jurmana, bag me ab {_fmt_coins(robber['coins'])} bache\n"
                              f"ðŸ˜Š {_fmt_coins(target['coins'])} coins ke saath wo hass raha hai", parse_mode="HTML")


_SLOT_REELS = ["â¤ï¸", "ðŸ”¥", "ðŸ˜Š", "ðŸ˜ª", "ðŸ˜´", "ðŸŽ‰", "ðŸ‘‘"]  # 7 reels: EV ~0.87 (coin sink), triple ðŸ‘‘ jackpot 10x


async def slots_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    uid = update.effective_user.id
    now = time.time()
    left = 8 - (now - _cmd_cooldown.get(uid, 0))
    if left > 0:
        await update.message.reply_text(f"â³ {int(left) + 1} second ruko, machine abhi garam hai ðŸ˜„")
        return
    _cmd_cooldown[uid] = now
    try:
        bet = int(re.sub(r"[^\d]", "", " ".join(context.args or "")) or 0)
    except ValueError:
        bet = 0
    if bet < 10 or bet > 1000:
        await update.message.reply_text("Aise khelo: /slots 50  (10 se 1000 coins ke beech)\n"
                                        "ðŸŽ Payout: do same = 2x, teen same = 6x, ðŸ‘‘ðŸ‘‘ðŸ‘‘ = 10x jackpot")
        return
    e = await get_econ(uid, update.effective_user.first_name or "Dost")
    if int(e["coins"]) < bet:
        await safe_reply_text(update, f"ðŸ˜ª Bag me sirf {_fmt_coins(e['coins'])} coins hain, itne me kaise lagega? "
                                      f"Pehle /daily le lo ya baat karte raho ðŸ˜Š")
        return
    add_coins(uid, -bet)
    roll = [random.choice(_SLOT_REELS) for _ in range(3)]
    win, line = 0, ""
    if roll[0] == roll[1] == roll[2]:
        win = bet * (10 if roll[0] == "ðŸ‘‘" else 6)
        line = ("ðŸ‘‘ðŸ‘‘ðŸ‘‘ JACKPOT! Ekdum rare, kya baat hai ðŸ¤©" if roll[0] == "ðŸ‘‘" else "ðŸŽ‰ TRIPLE! Teen same! ðŸ¤© kya baat hai")
    elif roll[0] == roll[1] or roll[1] == roll[2] or roll[0] == roll[2]:
        win, line = bet * 2, "ðŸ˜Š Do same, thoda sa profit âœ¨"
    else:
        line = random.choice(["ðŸ˜ª galat! paisa gaya, dil mat todo", "ðŸ¤¥ aaj luck nahi hai, kal try karna",
                              "ðŸ˜¦ arey! itni kharab hand, bhagwan sab dekhta hai"])
        if random.random() < 0.35:
            line += "\nðŸ’¡ Hint: do same = 2x, teen same = 6x, ðŸ‘‘ðŸ‘‘ðŸ‘‘ = 10x jackpot"
    if win:
        add_coins(uid, win, earned=True)
    res = f"ðŸ‘‘ Jeet gaye! {_fmt_coins(win)} coins tumhare ({win // bet}x) âœ¨" if win else ""
    await safe_reply_text(update,
                          f"âœ¨ {'  '.join(roll)} âœ¨\n\n{line}\n"
                          + (f"{res}\n" if res else "")
                          + f"ðŸ¤¥ Bag me ab {_fmt_coins(e['coins'])} coins bache", parse_mode="HTML")


_RICH_STATUS = [(100000, "ðŸ‘‘ Crorepati"), (50000, "ðŸ’Ž Ameer"), (20000, "ðŸ’° Paisa hi paisa"),
                (5000, "ðŸ˜Ž Thik-thak set"), (1000, "ðŸ™‚ Chalte-firte"), (0, "ðŸ¥º Gareeb")]


def _rich_status(c: int) -> str:
    for lim, s in _RICH_STATUS:
        if c >= lim:
            return s
    return "ðŸ¥º Gareeb"


def _rich_merge(rows: list) -> list:
    """DB rows + live _econ (jo abhi flush nahi hua) â€” jo bada wahi count hota hai."""
    out = []
    for uid, c, nm in rows:
        c = int(c or 0)
        if uid in _econ and int(_econ[uid]["coins"]) > c:
            c = int(_econ[uid]["coins"])
        out.append((uid, c, _econ.get(uid, {}).get("name") or nm or "Dost"))
    return out


async def _rich_build(mode: str, chat) -> str:
    if mode == "grp":
        rows = _rich_merge(await adb(get_group_rich_db, chat.id, time.time() - 30 * 86400, 10))
        head = f"ðŸ‘‘ <b>{html.escape((chat.title or 'Is group')[:40])} ke Richest</b>\n"
        empty = "Is group ka data abhi nahi bana ðŸ¤·â€â™€ï¸ log baat karo aur /daily lo â€” 30 din ke active members hi list me aate hain ðŸ˜Š"
    else:
        rows = _rich_merge(await adb(get_rich_db, 10))
        head = "ðŸŒ <b>All India Richest</b> â€” jitne groups me main hoon, sabka muqabla ek saath\n"
        empty = "Abhi koi ameer nahi mila, pehle tum hi kama lo ðŸ˜Š"
    if not rows:
        return head + "\n" + empty
    medals = ["ðŸ¥‡", "ðŸ¥ˆ", "ðŸ¥‰"]
    lines = []
    for i, (uid, c, nm) in enumerate(rows):
        tag = medals[i] if i < 3 else f"<b>{i + 1}.</b>"
        lines.append(f"{tag} {_mention(uid, nm)} â€” <b>{_fmt_coins(c)}</b> Â· {_rich_status(c)}")
    return head + "\n" + "\n".join(lines) + "\n\nðŸ¤¥ List me aana hai? /daily lo, rob karo, baat karte raho ðŸ˜Š"


def _rich_kb(mode: str, is_group: bool):
    if not is_group:  # DM me group board hi nahi hota, button ki zaroorat nahi
        return None
    btn = (InlineKeyboardButton("ðŸŒ Switch to All India Richest", callback_data="rich:all") if mode == "grp"
           else InlineKeyboardButton("ðŸ‘¥ Switch to is group ke Richest", callback_data="rich:grp"))
    return InlineKeyboardMarkup([[btn]])


async def rich_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """/rich: group me -> group ka board + toggle button; DM me -> All India board."""
    if not DATABASE_URL:
        await update.message.reply_text("Coins ki list ke liye database chahiye, abhi set nahi hai ðŸ˜ª")
        return
    chat = update.effective_chat
    is_grp = chat.type in ("group", "supergroup")
    mode = "grp" if is_grp else "all"
    await update.message.reply_text(await _rich_build(mode, chat), parse_mode="HTML",
                                    reply_markup=_rich_kb(mode, is_grp), disable_web_page_preview=True)


async def rich_board_router(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """/rich board ka toggle button: is group ka top <-> All India Richest."""
    cq = update.callback_query
    if not cq or not DATABASE_URL:
        return
    await cq.answer()
    msg = cq.message
    chat = msg.chat if msg else None
    if not chat:
        return
    is_grp = chat.type in ("group", "supergroup")
    mode = "all" if (cq.data or "") == "rich:all" else "grp"
    if mode == "grp" and not is_grp:
        mode = "all"
    try:
        await cq.edit_message_text(await _rich_build(mode, chat), parse_mode="HTML",
                                   reply_markup=_rich_kb(mode, is_grp), disable_web_page_preview=True)
    except Exception as e:
        if "not modified" in str(e).lower():
            return
        try:  # 48h+ purana message edit nahi hota: fresh bhej do
            await context.bot.send_message(chat.id, await _rich_build(mode, chat), parse_mode="HTML",
                                           reply_markup=_rich_kb(mode, is_grp), disable_web_page_preview=True)
        except Exception as e2:
            logger.warning(f"rich board switch fail: {str(e2)[:90]}")


async def games_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    me = update.effective_user
    e = await get_econ(me.id, me.first_name or "Dost")
    await update.message.reply_text(
        "ðŸŽ® <b>Sneha ke Games â€” Full Guide</b>\n\n"
        f"âœ¨ Tumhare bag me abhi <b>{_fmt_coins(e['coins'])}</b> coins hain\n\n"
        "ðŸ’° <b>Coins kaise badhao</b>\n"
        "â€¢ Mujhse baat karo â€” har message pe coins milte hain (chhupa rusta earning) âœ¨\n"
        "â€¢ <code>/daily</code> â€” roz ka bonus 250+; streak jitna lamba, bonus utna bada (max 550/din) ðŸ”¥\n"
        "â€¢ <code>/rob @naam</code> â€” kisi ke coins churao (group me, reply karke best). 40% safal, pakde gaye to 100-250 jurmana ðŸ¤¥\n"
        "â€¢ <code>/slots 50</code> â€” casino: do same = 2x, teen same = 6x, ðŸ‘‘ðŸ‘‘ðŸ‘‘ = 10x jackpot ðŸŽ°\n"
        "â€¢ Streak aur level up hone pe bonus coins ðŸ”¥\n\n"
        "ðŸŽ¯ <b>Aur kya hai</b>\n"
        "â€¢ <code>/coins</code> â€” apna wallet, streak, rob record\n"
        "â€¢ <code>/rich</code> â€” group ke Richest (status ke saath); neeche button se ðŸŒ All India Richest ðŸ˜\n"
        "â€¢ <code>/lb</code> â€” chat leaderboard\n\n"
        "âš ï¸ Rule: har game ka apna cooldown hai (rob 30 min, slots 10 sec) â€” jaldi-jaldi nahi chalega ðŸ˜„",
        parse_mode="HTML")


# ============================================================
# MEDIA: voice note STT + photo vision (reply hamesha text me)
# ============================================================
_last_media_ts = {}          # uid -> aakhri media (voice/photo) process ka time (MEDIA_COOLDOWN spam guard)
_vision_dead = {}            # model -> dead-until (is model ne image accept nahi kiya)
_groq_i = [0]
_groq_cool = [0.0]

MEDIA_BUSY_LINES = ["arre ek ek karke bhejo na ðŸ˜… pehla process ho jaane do", "itni jaldi jaldi? ruk jao thoda ðŸ˜ª"]
VOICE_FAIL_LINES = ["yaar voice thik se samajh nahi aayi, ek baar phir bola na ðŸ™", "network ne beech me kaata, phir se voice note bhejo na ðŸ˜ª"]
VOICE_SETUP_LINES = ["voice notes abhi sun nahi paati ðŸ˜ª thodi der me try karna, ya text me bolo"]
PHOTO_FAIL_LINES = ["photo khulti hi nahi yaar, dobara bhejo na ðŸ˜ª", "hmm net ne kaam kiya hi nahi, phir se bhejo ðŸ™"]


async def _download_tg_file(context, file_id: str) -> bytes | None:
    try:
        tg_file = await context.bot.get_file(file_id)
        buf = io.BytesIO()
        await tg_file.download_to_memory(buf)
        data = buf.getvalue()
        add_bw("other", len(data) + 600)
        return data or None
    except Exception as e:
        logger.warning(f"ðŸ“¥ media download fail: {str(e)[:100]}")
        return None


async def _stt_groq(audio: bytes) -> str | None:
    """Groq whisper-large-v3 (free key: console.groq.com). Telegram voice = OGG Opus, direct chalta hai."""
    if not GROQ_API_KEYS or time.time() < _groq_cool[0]:
        return None
    _groq_i[0] = (_groq_i[0] + 1) % len(GROQ_API_KEYS)
    t0 = time.time()
    try:
        r = await _shared_http.post("https://api.groq.com/openai/v1/audio/transcriptions",
                                    headers={"Authorization": f"Bearer {GROQ_API_KEYS[_groq_i[0]]}"},
                                    files={"file": ("voice.ogg", audio, "audio/ogg")},
                                    data={"model": WHISPER_MODEL}, timeout=30.0)
        add_bw("groq", len(audio) + 800)
        if r.status_code == 200:
            txt = (r.json().get("text") or "").strip()
            if txt:
                logger.info(f"ðŸŽ™ï¸ Groq STT ok {len(audio)}B | {time.time() - t0:.1f}s")
            return txt or None
        if r.status_code == 429:
            _groq_cool[0] = time.time() + 30
        logger.warning(f"ðŸŽ™ï¸ Groq STT [{r.status_code}]: {(r.text or '')[:100]}")
    except Exception as e:
        logger.warning(f"ðŸŽ™ï¸ Groq STT fail: {str(e)[:100]}")
    return None


async def _stt_nv(audio: bytes) -> str | None:
    """Optional: OpenAI-format /audio/transcriptions endpoint (NV_ASR_URL env se set hota hai)."""
    if not NV_ASR_URL:
        return None
    key = NV_ASR_KEY or (NVIDIA_API_KEYS[0] if NVIDIA_API_KEYS else "")
    try:
        r = await _shared_http.post(NV_ASR_URL, headers={"Authorization": f"Bearer {key}"},
                                    files={"file": ("voice.ogg", audio, "audio/ogg")},
                                    data={"model": NV_ASR_MODEL}, timeout=30.0)
        add_bw("groq", len(audio) + 800)
        if r.status_code == 200:
            return (r.json().get("text") or "").strip() or None
        logger.warning(f"ðŸŽ™ï¸ NV-ASR [{r.status_code}]: {(r.text or '')[:100]}")
    except Exception as e:
        logger.warning(f"ðŸŽ™ï¸ NV-ASR fail: {str(e)[:100]}")
    return None


async def transcribe_voice(audio: bytes) -> str | None:
    text = await _stt_groq(audio)
    if text:
        return text[:600]
    text = await _stt_nv(audio)
    return text[:600] if text else None


async def _vision_reply(update, b64: str, mime: str, user_id: int) -> str | None:
    """Photo ko VL model se dikhao, Sneha-style text reply. call_llm ke bahar direct (content-parts string-merge se bache)."""
    candidates = []
    for mid in (VISION_MODEL, NV_PRIMARY_MODEL):
        if mid and mid not in candidates and _vision_dead.get(mid, 0) < time.time():
            candidates.append(mid)
    if not candidates:
        return None
    user_name = update.effective_user.first_name or "dost"
    hist = [{"role": h["role"], "content": str(h.get("content", ""))[:200]}
            for h in (conversation_memory.get(user_id) or [])[-3:]]
    system = (SYSTEM_PROMPT
              + f"\n\n[ABHI USER ({user_name}) NE PHOTO BHEJI HAI. Photo dekh ke natural reaction do: jo dikh raha hai uski ek SPECIFIC cheez pakdo, "
                "compliment ya mazak jo bhi fit ho. Photo ko 'is photo me...' aise describe mat karo, seedha reaction do. 1-2 chhoti lines, Roman Hinglish, aap se.]")
    cap = (getattr(update.message, "caption", "") or "").strip()
    img_text = (f"user ne ye photo bheji hai aur sath me likha: '{cap[:150]}' â€” photo dekho, caption ki baat ka bhi dhyan rakho"
                if cap else "ye photo bheji hai, dekho na")
    parts = [{"type": "image_url", "image_url": {"url": f"data:{mime};base64,{b64}"}},
             {"type": "text", "text": img_text}]
    msgs = [{"role": "system", "content": system}] + hist + [{"role": "user", "content": parts}]
    tries = 0
    for mid in candidates:
        for k in range(len(NVIDIA_API_KEYS)):
            tries += 1
            if tries > 5:
                return None
            body = {"model": mid, "messages": msgs, "temperature": 0.85, "max_tokens": 300}
            if _THINK_TOGGLE.search(mid) and mid not in _nv_no_think:
                body["chat_template_kwargs"] = {"enable_thinking": False}
            try:
                r = await _shared_http.post(f"{NV_BASE}/chat/completions", headers=_nv_headers(k), json=body, timeout=45.0)
            except Exception as e:
                logger.warning(f"ðŸ–¼ï¸ vision {mid} network: {str(e)[:80]}")
                continue
            if r.status_code == 200:
                try:
                    txt = (r.json()["choices"][0]["message"].get("content") or "").strip()
                    txt = re.sub(r"<think>[\s\S]*?</think>", "", txt).strip()
                except Exception:
                    txt = ""
                ts = _tag_stats.setdefault("vision", [0, 0])
                ts[0] += 1
                ts[1] += len(b64) // 3  # image ka andazan token hisaab
                if txt:
                    logger.info(f"ðŸ–¼ï¸ vision ok {mid.split('/')[-1]} | user {user_id}")
                    return txt
                continue
            if r.status_code == 400 and "image" in (r.text or "").lower():
                _vision_dead[mid] = time.time() + 3600
                logger.warning(f"ðŸ–¼ï¸ {mid} image accept nahi karta, 1h ke liye hata")
                break
            logger.warning(f"ðŸ–¼ï¸ vision {mid} [{r.status_code}]: {(r.text or '')[:100]}")
    return None


async def _handle_voice_note(update, context, user_id: int) -> str | None:
    """Voice note -> text (STT). Text mila toh wahi clean_text jaise return (normal chat flow me chalega)."""
    msg = update.message
    now = time.time()
    if now - _last_media_ts.get(user_id, 0) < MEDIA_COOLDOWN:
        await safe_reply_text(update, random.choice(MEDIA_BUSY_LINES))
        return None
    _last_media_ts[user_id] = now
    if not GROQ_API_KEYS and not NV_ASR_URL:
        await safe_reply_text(update, random.choice(VOICE_SETUP_LINES))
        return None
    audio = await _download_tg_file(context, msg.voice.file_id)
    text_t = await transcribe_voice(audio) if audio else None
    if not text_t:
        await safe_reply_text(update, random.choice(VOICE_FAIL_LINES))
        return None
    logger.info(f"ðŸŽ™ï¸ voice user {user_id} -> '{text_t[:60]}'")
    return f"[VOICE NOTE]: {text_t} (user ne ye voice note bola hai; normal baat ki tarah Roman Hinglish me jawab do)"


async def _handle_photo(update, context, user_id: int) -> bool:
    """Photo -> vision -> Sneha-style text reply. True = reply chala / politely roka; False = excuse line do."""
    msg = update.message
    now = time.time()
    if now - _last_media_ts.get(user_id, 0) < MEDIA_COOLDOWN:
        await safe_reply_text(update, random.choice(MEDIA_BUSY_LINES))
        return True
    _last_media_ts[user_id] = now
    photo = next((p for p in reversed(msg.photo or []) if p.file_size and p.file_size <= MAX_PHOTO_BYTES), None)
    photo = photo or (msg.photo[-1] if msg.photo else None)
    if not photo:
        return False
    tt = asyncio.create_task(_keep_typing(context, update.effective_chat.id))
    try:
        data = await _download_tg_file(context, photo.file_id)
        if not data:
            return False
        b64 = base64.b64encode(data).decode()
        reply = await _vision_reply(update, b64, "image/jpeg", user_id)
        if not reply:
            return False
        reply = postprocess_reply(reply, "", user_id)
        if not reply:
            return False
        update_history(user_id, "[PHOTO bheji hai]", reply, telegram_name=update.effective_user.first_name,
                       chat_id=update.effective_chat.id)
        user_cap_count(user_id)
        await send_reply_bubbles(update, context, reply)
        logger.info(f"ðŸ–¼ï¸ photo reply user {user_id} | {len(reply)} ch")
        return True
    finally:
        tt.cancel()


# ============================================================
# MESSAGE HANDLING
# ============================================================
STALE_SECONDS = int(os.getenv("STALE_SECONDS", "300"))  # isse purane updates (downtime ka backlog) seedha drop
_stale_dropped = 0
_last_update_ts = 0.0   # Telegram se aakhri update kab aaya (webhook band/atka hai ya nahi, pata chale)
_updates_total = 0
USE_POLLING = os.getenv("USE_POLLING", "0") == "1"  # 1 = Render pe bhi long-polling (webhook backoff ka jhanjhat nahi)


def update_age_seconds(upd) -> float:
    d = None
    if upd.message:
        d = upd.message.date
    elif upd.chat_member:
        d = upd.chat_member.date
    return (time.time() - d.timestamp()) if d else 0.0


def has_telegram_link(text: str) -> bool:
    if not text:
        return False
    return bool(re.search(r"(?:https?://)?(?:www\.)?(?:t\.me|telegram\.me)/[a-zA-Z0-9_]+", text)) or bool(re.search(r"@[a-zA-Z0-9_]{4,}", text))


def analyze_mentions(update: Update, context, text: str):
    bot_un = (context.bot.username or "").lower()
    bot_id = context.bot.id
    mentioned = other = False
    for ent in (update.message.entities or []):
        if ent.type == "mention":
            if update.message.parse_entity(ent).lower() == f"@{bot_un}":  # UTF-16 offsets sahi handle
                mentioned = True
            else:
                other = True
        elif ent.type == "text_mention":
            if ent.user and ent.user.id == bot_id:
                mentioned = True
            else:
                other = True
    rm = update.message.reply_to_message
    reply_to_bot = bool(rm and rm.from_user and rm.from_user.id == bot_id)
    return mentioned, other, reply_to_bot


async def handle_message(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    global _last_update_ts, _updates_total
    _last_update_ts = time.time()
    _updates_total += 1
    try:
        await _handle_inner(update, context)
    except Exception as e:
        logger.error(f"top-level catch: {e}", exc_info=e)


async def _bio_check(update, context, chat, user_id) -> bool:
    """True = warning bheji gayi, aage reply mat do."""
    if user_id in bio_checked_users:
        return False
    db_checked, db_warn = await get_bio_state_async(user_id)
    bio_checked_users.add(user_id)
    if db_checked:
        user_warning_count[user_id] = db_warn
        return False
    try:
        full = await context.bot.get_chat(user_id)
        if has_telegram_link(full.bio or ""):
            try:
                m = await context.bot.get_chat_member(chat.id, user_id)
                if m.status in ("administrator", "creator"):
                    await save_bio_state_async(user_id, True, user_warning_count.get(user_id, 0))
                    return False
            except Exception:
                pass
            count = user_warning_count.get(user_id, 0)
            if count < 1:
                await safe_reply_text(
                    update,
                    '<tg-emoji emoji-id="5371007876691138460">ðŸ¥¹</tg-emoji> <b>Baby, please remove the Telegram link from your bio!</b>\n'
                    '<tg-emoji emoji-id="5372811453717813644">ðŸ˜¡</tg-emoji> <b>Promotion is not allowed here.</b>\n\n'
                    '<tg-emoji emoji-id="5217614738917173774">ðŸ™</tg-emoji> @admin check please!',
                    parse_mode="HTML")
                user_warning_count[user_id] = count + 1
                await save_bio_state_async(user_id, True, count + 1)
                return True
        await save_bio_state_async(user_id, True, user_warning_count.get(user_id, 0))
    except Exception as e:
        logger.warning(f"bio check fail {user_id}: {e}")
    return False


async def _handle_inner(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    msg = update.message
    if not msg or not update.effective_user or not update.effective_chat or update.effective_user.is_bot:
        return
    chat, user = update.effective_chat, update.effective_user
    if chat.type not in ("private", "group", "supergroup"):
        return
    is_sticker = bool(msg.sticker and not msg.text)
    is_voice = bool(msg.voice)
    is_other_media = bool(msg.photo or msg.video or msg.video_note or msg.document or msg.animation)
    if not (msg.text or is_sticker or is_voice or is_other_media):
        return

    if msg.date and time.time() - msg.date.timestamp() > MAX_MESSAGE_AGE:
        return  # purana message (downtime backlog): na DB, na API call
    if chat.type != "private" and time.time() < _chat_flood_until.get(chat.id, 0):
        return  # Telegram ne is group pe flood control lagaya hai: AI call (tokens) bhi mat jalao

    is_group = chat.type in ("group", "supergroup")
    if is_group:
        _spawn(save_active_group_async(chat.id, chat.title or "Unknown Group"))

    user_id = user.id
    if is_sticker and user_id == OWNER_ID and chat.type == "private":
        await save_sticker_if_owner(update, OWNER_ID)
        return

    text = msg.text or ""

    # WordSeek guess: admin/mention gating se PEHLE, warna non-admin groups me game chalta hi nahi tha
    if text and not text.startswith("/"):
        r_text = (msg.reply_to_message.text if msg.reply_to_message and msg.reply_to_message.text else "")
        is_reply_to_board = any(m in r_text for m in ("-letter mode", "Daily WordSeek", "Game started! Guess the", "Hard mode:"))
        handled, reply_text, reply_to_user = engine.handle_guess(
            chat_id=chat.id, user_id=user_id, user_name=user.first_name or "Player",
            text=text, is_reply_to_board=is_reply_to_board)
        if handled:
            if reply_text:
                try:
                    await msg.reply_text(reply_text, reply_to_message_id=msg.message_id if reply_to_user else None)
                except Exception:
                    await msg.reply_text(reply_text)
            return

    flood = check_flood(user_id, is_sticker=is_sticker)
    if flood == "cooldown":
        return
    if flood == "flood":
        await safe_reply_text(update, "Ruko ruko baby! ðŸ˜¤ Itni jaldi kya hai? 2 minute baad aana!")
        return

    if is_group and text and not text.startswith("/"):
        record_group_activity(chat.id, user_id, user.first_name or user.username or "User")

    mentioned, other_mentions, reply_to_bot = analyze_mentions(update, context, text)
    called_by_name = bool(re.search(r"\bsneha\b", text, re.I))
    addressed = mentioned or reply_to_bot or (is_group and called_by_name)
    is_standalone = not (msg.reply_to_message or mentioned or msg.forward_origin)

    if is_group:
        # ==== GROUP GATING ====
        # 1) mere msg pe slide tag / @BotUsername / "sneha" bulaya -> hamesha reply (16/min cap)
        # 2) log apas me ek doosre ko tag karke baat kar rahe hain (bot ko nahi) -> full silent, NO ghusna
        # 3) bina tag, bina mention ka random msg -> fatak se baat kare (chance + throttle, 10/min cap)
        # DM: ye block sirf group ke liye hai, DM pehle jaisa hi free chat
        if other_mentions and not addressed:
            return
        if is_standalone:
            if random.random() > GROUP_REPLY_CHANCE * group_throttle():
                return
            if chat_send_count(chat.id) >= 10:
                return
        elif not addressed:
            return
        elif chat_send_count(chat.id) >= 16:
            return

    # ----- Sticker -----
    if is_sticker:
        rm = msg.reply_to_message
        if rm and rm.from_user and rm.from_user.id != context.bot.id and not addressed:
            return
        reply_type, reply_content = get_random_sticker_reply()
        await realistic_typing_delay(context, chat.id, "")
        try:
            if reply_type == "sticker":
                await msg.reply_sticker(sticker=reply_content)
            else:
                await safe_reply_text(update, reply_content)
        except Exception as e:
            logger.warning(f"Sticker/Text reply fail: {e}")
        return

    # ----- Photo / video / file: photo ko vision se dekho (private), video/file politely -----
    if is_other_media and not is_voice:
        if chat.type == "private":
            if not await _handle_photo(update, context, user_id):
                await safe_reply_text(update, random.choice(PHOTO_FAIL_LINES))
        return

    typing_task = asyncio.create_task(_keep_typing(context, chat.id))
    try:
        extra_hint = ""
        # ----- Voice note: STT -> text -> normal chat flow (reply text me hi) -----
        if is_voice:
            vt = await _handle_voice_note(update, context, user_id)
            if not vt:
                return
            clean_text = vt
        else:
            if not text:
                return
            if is_group and await _bio_check(update, context, chat, user_id):
                return
            clean_text = re.sub(r"@\w+\s*", "", text).strip() or "Hi"

        async with _user_locks[user_id]:
            blocked, first = user_cap_status(user_id)
            if blocked:
                if first and chat.type == "private":
                    await safe_reply_text(update, "aaj ki baatein yahin tak, thodi thak gayi hoon ðŸ˜´ kal phir milte hain, tab tak aaram kijiye ðŸ™")
                return
            gap = await touch_user(user_id, chat.type == "private")
            history = await get_history_async(user_id)
            await send_sneha_reaction(update)
            reply = await get_reply_with_live_typing(
                context, chat.id,
                get_ai_reply(clean_text, user_id, user.first_name or "dost", history, gap, extra_hint, chat.type == "private"),
                existing_typing_task=typing_task)
            if not reply:
                if time.time() - _busy_notice_ts.get(user_id, 0) > 180:  # DM + group dono: silence se better ek cute line
                    _busy_notice_ts[user_id] = time.time()
                    await safe_reply_text(update, random.choice(BUSY_REPLIES))
                return
            update_history(user_id, clean_text, reply, telegram_name=user.first_name, chat_id=chat.id)
            user_cap_count(user_id)
            await send_reply_bubbles(update, context, reply)  # voice system hat gaya: hamesha ek complete text message
            try:
                for note in await bump_stats(user_id, chat.type == "private", name=user.first_name or ""):
                    await asyncio.sleep(random.uniform(0.8, 1.4))
                    add_bw("tg", len(note.encode("utf-8", "ignore")) + 800)
                    await context.bot.send_message(chat_id=chat.id, text=note)
            except Exception as e:
                logger.warning(f"stats note fail: {str(e)[:80]}")
    finally:
        if not typing_task.done():
            typing_task.cancel()
            try:
                await typing_task
            except asyncio.CancelledError:
                pass


# ============================================================
# WELCOME / MEMBERSHIP
# ============================================================
WELCOME_MESSAGES = [
    '{name} hello welcome hai aapka! Kaise ho? <tg-emoji emoji-id="6143155267509948558">âœ¨</tg-emoji>',
    '{name} welcome! Kya haal chaal hain? <tg-emoji emoji-id="6143155267509948558">âœ¨</tg-emoji>',
    'Woow {name} aa gaye, swagat hai aapka! <tg-emoji emoji-id="5801018335919347111">ðŸŽ‰</tg-emoji>',
    '{name} arey aap aa gaye! Welcome to the group <tg-emoji emoji-id="6332617871348210023">ðŸŒ¸</tg-emoji>',
    'Hii {name}! Group me swagat hai tumhara <tg-emoji emoji-id="5801018335919347111">ðŸŽ‰</tg-emoji>',
    '{name} welcome welcome! Mazaa aayega ab yahan <tg-emoji emoji-id="6143155267509948558">âœ¨</tg-emoji>',
    'Oye {name} aa gaya! Kaisa hai tu? <tg-emoji emoji-id="6143155267509948558">âœ¨</tg-emoji>',
    '{name} ji aapka hardik swagat hai group me! <tg-emoji emoji-id="6332617871348210023">ðŸŒ¸</tg-emoji>',
    'Naya member! {name} welcome to the family <tg-emoji emoji-id="5801018335919347111">ðŸŽ‰</tg-emoji>',
    '{name} hey! Kaise ho, sab badhiya? <tg-emoji emoji-id="6143155267509948558">âœ¨</tg-emoji>',
    'Welcome {name}! Ab masti shuru hogi <tg-emoji emoji-id="6318642082126763758">ðŸ˜˜</tg-emoji>',
    '{name} aa gaye aap! Group me maza aayega ab <tg-emoji emoji-id="6334360245090915308">ðŸ”¥</tg-emoji>',
    'Hello {name}! Group join karne ke liye shukriya <tg-emoji emoji-id="6143155267509948558">âœ¨</tg-emoji>',
    '{name} welcome! Sabse mil lo, sab friendly hain yahan <tg-emoji emoji-id="6332617871348210023">ðŸŒ¸</tg-emoji>',
    'Are wah {name}! Swagat hai tumhara yahan <tg-emoji emoji-id="6143155267509948558">âœ¨</tg-emoji>',
    '{name} kaise ho? Welcome to our group! <tg-emoji emoji-id="6143155267509948558">âœ¨</tg-emoji>',
    'Yayy {name} aa gaye! Ab group aur mazedaar <tg-emoji emoji-id="5801018335919347111">ðŸŽ‰</tg-emoji>',
    '{name} welcome dost! Enjoy karo yahan <tg-emoji emoji-id="6332617871348210023">ðŸŒ¸</tg-emoji>',
    'Hey {name}! Naye member ka swagat hai <tg-emoji emoji-id="5801018335919347111">ðŸŽ‰</tg-emoji>',
    '{name} aapka is group me dil se swagat hai! <tg-emoji emoji-id="6318642082126763758">ðŸ˜˜</tg-emoji>',
    'Salaam {name}! Group me aane ke liye welcome <tg-emoji emoji-id="6332617871348210023">ðŸŒ¸</tg-emoji>',
    '{name} welcome yaar! Kaisa chal raha hai sab? <tg-emoji emoji-id="6334360245090915308">ðŸ”¥</tg-emoji>',
]


def get_welcome_message(name: str) -> str:
    return random.choice(WELCOME_MESSAGES).format(name=name)


_welcome_log = {}


def _chat_welcome_budget(chat_id: int) -> bool:
    """Ek group me 60 sec me max 4 welcome, warna Telegram flood control laga deta hai (raid/backlog me)."""
    now = time.time()
    log = [t for t in _welcome_log.get(chat_id, []) if now - t < 60]
    ok = len(log) < 4
    if ok:
        log.append(now)
    _welcome_log[chat_id] = log
    return ok


def _should_welcome(chat_id: int, user_id: int) -> bool:
    d = _welcomed_users.setdefault(chat_id, {})
    now = time.time()
    if now - d.get(user_id, 0) < 3600:  # pehle set tha: leave+rejoin karne pe kabhi dobara welcome nahi hota tha
        return False
    if not _chat_welcome_budget(chat_id):
        return False
    d[user_id] = now
    return True


def _welcome_name(u) -> str:
    if u.username:
        return f"@{u.username}"
    return f'<a href="tg://user?id={u.id}">{html.escape(u.first_name or "Dost")}</a>'


async def new_member_welcome(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    try:
        if not update.message or not update.message.new_chat_members:
            return
        if time.time() - update.message.date.timestamp() > 120:  # purani join event pe welcome nahi
            return
        chat = update.effective_chat
        if not await is_bot_admin(context, chat.id):
            return
        for u in update.message.new_chat_members:
            if u.is_bot or u.id == OWNER_ID or not _should_welcome(chat.id, u.id):
                continue
            await asyncio.sleep(random.uniform(0.5, 1.5))
            # reply_text nahi: join wala service message delete ho chuka ho toh "Message to be replied not found" aata tha
            await context.bot.send_message(chat_id=chat.id, text=get_welcome_message(_welcome_name(u)), parse_mode="HTML")
    except RetryAfter as e:
        logger.info(f"welcome skip, flood control {e.retry_after}s")
    except Exception as e:
        logger.warning(f"new_member_welcome error: {e}")


async def chat_member_welcome(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    try:
        r = update.chat_member
        chat = update.effective_chat
        if not r or not chat or chat.type not in ("group", "supergroup"):
            return
        if time.time() - r.date.timestamp() > 120:  # purani join event pe welcome nahi
            return
        if r.old_chat_member.status in ("member", "administrator", "creator"):
            return
        if r.new_chat_member.status not in ("member", "administrator"):
            return
        u = r.new_chat_member.user
        if u.is_bot or u.id == OWNER_ID or not await is_bot_admin(context, chat.id) or not _should_welcome(chat.id, u.id):
            return
        await asyncio.sleep(random.uniform(0.5, 1.5))
        await context.bot.send_message(chat_id=chat.id, text=get_welcome_message(_welcome_name(u)), parse_mode="HTML")
    except RetryAfter as e:
        logger.info(f"welcome skip, flood control {e.retry_after}s")
    except Exception as e:
        logger.warning(f"chat_member_welcome error: {e}")


async def bot_membership_update(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    try:
        r = update.my_chat_member
        chat = update.effective_chat
        if not r or not chat:
            return
        new, old = r.new_chat_member.status, r.old_chat_member.status
        if chat.type == "private":
            if new in ("kicked", "left"):  # user ne bot block kiya, check-in band
                await adb(mark_checkin, r.from_user.id, True)
            elif new == "member" and old in ("kicked", "left"):
                await adb(touch_user_state, r.from_user.id, time.time())
            return
        if chat.type not in ("group", "supergroup"):
            return
        if new in ("left", "kicked", "banned"):
            await delete_active_group_async(chat.id)
            chat_admin_cache.pop(chat.id, None)
            _welcomed_users.pop(chat.id, None)
            logger.info(f"ðŸ—‘ï¸ Bot {new} from group {chat.id} ({chat.title})")
        elif new in ("member", "administrator") and old in ("left", "kicked", "banned"):
            await save_active_group_async(chat.id, chat.title or "Unknown Group")
            chat_admin_cache.pop(chat.id, None)
        elif new in ("member", "administrator"):
            chat_admin_cache.pop(chat.id, None)
    except Exception as e:
        logger.warning(f"bot_membership_update error: {e}")


async def master_button_router(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.callback_query:
        await update.callback_query.answer()


async def error_handler(update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
    error = context.error
    if isinstance(error, RetryAfter):
        logger.warning(f"TG rate limit, sleep {error.retry_after}s")
        await asyncio.sleep(error.retry_after)
    elif isinstance(error, TimedOut):
        logger.warning("TG timeout, ignoring...")
    else:
        logger.error("Unhandled:", exc_info=error)


# ============================================================
# BACKGROUND WATCHERS
# ============================================================
async def daily_reset_watcher():
    while True:
        try:
            reset_daily_if_new_day()
        except Exception as e:
            logger.error(f"daily_reset_watcher error: {e}", exc_info=e)
        await asyncio.sleep(60)


async def idle_memory_flush_watcher():
    IDLE, FORGET_AFTER = 180, 6 * 3600
    while True:
        try:
            now = time.time()
            for uid, last in list(_last_activity.items()):
                idle = now - last
                if idle < IDLE:
                    continue
                count = user_msg_counter.get(uid, 0)
                history = conversation_memory.get(uid, [])
                if count - _last_summarized_count.get(uid, 0) >= 3 and len(history) >= 4:  # 1-2 naye message pe summary call waste thi
                    _spawn(generate_summary(uid, list(history)))
                    _last_summarized_count[uid] = count
                if idle > FORGET_AFTER:  # RAM leak roko, DB me sab saved hai
                    if uid in _stats and not _stats[uid].get("dirty"):
                        _stats.pop(uid, None)
                    for d in (_last_activity, conversation_memory, user_msg_counter, _last_summarized_count, _last_used_emoji, _busy_notice_ts):
                        d.pop(uid, None)
        except Exception as e:
            logger.error(f"idle_memory_flush_watcher error: {e}", exc_info=e)
        await asyncio.sleep(60)


async def proactive_checkin_watcher(bot):
    """Kaafi din gayab user ko memory se juda ek chhota sa DM (Nova jaisa). Ek absence me sirf ek baar."""
    await asyncio.sleep(120)
    while True:
        try:
            hr = datetime.now(IST).hour
            if DATABASE_URL and 11 <= hr < 21:
                for uid in await adb(get_checkin_candidates, 4):
                    summary = await adb(get_user_summary, uid)
                    f = _parse_summary_fields(summary)
                    if f.get("facts", "").lower() in _EMPTY_VALUES and f.get("ongoing", "none").lower() in _EMPTY_VALUES:
                        await adb(mark_checkin, uid)
                        continue
                    await adb(mark_checkin, uid)  # pehle mark, taaki fail hone pe loop na bane
                    prompt = (f"Ye user kaafi dino se gayab hai. Uski memory:\n{summary}\n\n"
                              "Ek chhota (1-2 line) natural check-in message likho jo Ongoing ya Facts ki kisi ek cheez ke baare me poochhe "
                              "(jaise 'wo kaam ka kya hua?'), thoda tease karte hue. Naam mat likhna agar pakka na ho. User se izzat wale 'aap' me baat karo. Coffee/plan/music ka zikr nahi. Sirf message likho."
                              + gender_hint(await get_gender_known(uid)))
                    text = await _ai_fun(prompt, 150)
                    if not text:
                        continue
                    text = postprocess_reply(text, "", uid)
                    if not text:
                        continue
                    try:
                        ents = build_premium_emoji_entities(text, CHAT_PREMIUM_EMOJIS)
                        await bot.send_message(chat_id=uid, text=text, entities=ents or None)
                        update_history(uid, None, text)
                        logger.info(f"ðŸ’Œ Check-in bheja {uid}")
                    except Forbidden:
                        await adb(mark_checkin, uid, True)
                    except Exception as e:
                        logger.warning(f"checkin send fail {uid}: {e}")
                    await asyncio.sleep(4)
        except Exception as e:
            logger.error(f"proactive_checkin_watcher error: {e}", exc_info=e)
        await asyncio.sleep(900)


async def keepalive_watcher(url: str):
    """Render free plan 15 min idle pe sleep ho jaata hai. Khud ko ping karte raho (UptimeRobot bhi lagao backup ke liye)."""
    import httpx
    await asyncio.sleep(60)
    async with httpx.AsyncClient(timeout=15) as c:
        while True:
            try:
                add_bw("other", 1500)
                await c.get(url)
            except Exception:
                pass
            await asyncio.sleep(600)


BOT_COMMANDS = [
    ("start", "Start / welcome"), ("help", "Kya kya kar sakti hoon"), ("roast", "Mazedaar roast"),
    ("shayari", "Ek chhoti shayari"), ("joke", "Ek joke"), ("ship", "Couple meter"),
    ("truth", "Truth question"), ("dare", "Dare challenge"), ("kiss", "Kiss GIF"), ("slap", "Slap GIF"), ("hug", "Hug GIF"), ("crush", "Crush level check"), ("profile", "Sneha ke saath aapki dosti"), ("chatters", "Group ke top chatters"), ("couple", "Aaj ka couple"), ("new", "WordSeek game shuru"),
    ("lb", "Leaderboard"), ("coins", "Aapke coins"), ("daily", "Roz ka coin bonus"), ("rob", "Kisi ke coins churao"), ("slots", "Coins casino"), ("rich", "Sabse ameer members"), ("games", "Coins games kaise khelte hain"), ("memory", "Main tumhare baare me kya jaanti hoon"), ("forget", "Meri memory se data delete"),
]


def rss_mb() -> float:
    try:
        with open("/proc/self/statm") as f:
            return int(f.read().split()[1]) * os.sysconf("SC_PAGE_SIZE") / 1048576
    except Exception:
        return 0.0


def prune_caches():
    """Din bhar badhne wali in-memory dicts ko saaf karo (free 512MB RAM me leak se bachne ke liye)."""
    now = time.time()
    for d in (_cmd_cooldown, _act_cooldown, _busy_notice_ts, _last_db_seen, _last_ask, _last_summary_run, _last_media_ts):
        for k in [k for k, v in d.items() if now - v > 86400]:
            d.pop(k, None)
    for uid in [u for u, e in _econ.items() if now - e.get("seen", 0) > 21600 and not e.get("dirty")]:
        _econ.pop(uid, None)
    for uid, lock in list(_user_locks.items()):
        if not lock.locked() and uid not in _last_activity:
            _user_locks.pop(uid, None)
    for k in [k for k, v in _scold_log.items() if not v or now - v[-1] > 3600]:
        _scold_log.pop(k, None)
    for chat_id, d in list(_welcomed_users.items()):
        for k in [k for k, v in d.items() if now - v > 3600]:
            d.pop(k, None)
        if not d:
            _welcomed_users.pop(chat_id, None)
    today_ = datetime.now(IST).strftime("%Y%m%d")
    for k in [k for k, v in _user_day.items() if v[0] != today_]:
        _user_day.pop(k, None)
    for k in [k for k, v in _welcome_log.items() if not v or now - v[-1] > 60]:
        _welcome_log.pop(k, None)
    if len(_gender_cache) > 20000:
        _gender_cache.clear()
    gc.collect()


async def heartbeat_watcher():
    """Har minute DB me 'zinda hoon + RAM kitni' likhta hai. Restart ke baad pata chalta hai pichla process kyun mara."""
    n = 0
    while True:
        await asyncio.sleep(60)
        n += 1
        try:
            rss = rss_mb()
            if DATABASE_URL:
                await adb(heartbeat_db, rss)
            if n % 10 == 0:
                prune_caches()
                since = (time.time() - _last_update_ts) / 60 if _last_update_ts else -1
                logger.info(f"ðŸ§  RAM {rss:.0f} MB | chats {len(conversation_memory)} | tasks {len(asyncio.all_tasks())} | aakhri update {since:.0f} min pehle")
            if rss > 430 and DATABASE_URL and n % 5 == 0:
                prune_caches()
                await adb(log_event_db, "high_ram", f"{rss:.0f} MB (limit 512), caches saaf kiye")
        except Exception as e:
            logger.error(f"heartbeat_watcher error: {e}", exc_info=e)


def _fmt_probe(x: dict) -> str:
    return (f"âœ… {x['id']} ({x['dt']:.1f}s)" if x["ok"] else f"âŒ {x['id']} {x['err']}")


async def diag_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Owner: catalog ke top candidates ko LIVE test karke pool dobara banata hai. Reply na aane ka kaaran turant dikhta hai."""
    if OWNER_ID and update.effective_user.id != OWNER_ID:
        return
    msg = await update.message.reply_text("ðŸ”§ Models test ho rahe hain (15-30 sec)...")
    for st in _nv_state.values():  # fresh nazar: purane dead/cooldown hata do
        st["dead"] = st["cool"] = 0.0
    results = await nv_probe_pool(force=True)
    lines = [f"ðŸ”§ Diag | NVIDIA keys {len(NVIDIA_API_KEYS)} | Gemini backup {len(GEMINI_API_KEYS)} | catalog {len(_nv['catalog'])} models | DB {'OK' if DATABASE_URL else 'NAHI SET'}"]
    lines += [_fmt_probe(x) for x in results] or ["(pool env NV_CHAT_MODELS se fix hai, test skip)"]
    lines += [f"\nðŸ’¬ Chat pool: {', '.join(_nv['chat']) or 'KHALI âš ï¸'}", f"âš¡ Small: {', '.join(_nv['small']) or '-'}"]
    lines.append("ðŸŒ External: " + (", ".join(f"{p['name']}={p['model']}" for p in _ext_providers) or "set nahi"))
    stt_txt = f"Groq {len(GROQ_API_KEYS)} key" if GROQ_API_KEYS else ("NV-ASR" if NV_ASR_URL else "off")
    lines.append(f"ðŸŽ™ï¸ Media: STT {stt_txt} | Vision: {VISION_MODEL or NV_PRIMARY_MODEL}")
    lines.append(f"âš ï¸ Aakhri fail: {_last_fail['msg'] or 'koi nahi'}")
    await msg.edit_text("\n".join(lines)[:4000])


async def boot_test():
    """Start pe pool banao (live probe) aur logs me ek saaf summary do."""
    await asyncio.sleep(2)
    await nv_ensure_ready()
    if _nv["chat"]:
        logger.info(f"âœ… Boot: {len(_nv['chat'])} chat model(s) ready, {len(NVIDIA_API_KEYS)} key(s) â†’ ~{len(_nv['chat']) * len(NVIDIA_API_KEYS) * NV_RPM} req/min capacity, {NV_CONC_PER_KEY}/key concurrent")
    else:
        logger.error(f"âŒ Boot: koi chat model nahi mila! {_last_fail['msg']}")


async def health_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if update.effective_user.id != OWNER_ID:
        return
    rows = await adb(get_events_db, 8) if DATABASE_URL else []
    ev = "\n".join(f"{datetime.fromtimestamp(t, IST).strftime('%d %b %I:%M%p')} | {k} | {i}" for t, k, i in rows) or "abhi koi event nahi"
    await update.message.reply_text(f"ðŸ©º Health\nRAM: {rss_mb():.0f} MB / 512\nUptime: {(time.time() - BOOT_TS) / 60:.0f} min\n"
                                    f"Tasks: {len(asyncio.all_tasks())} | Chats RAM: {len(conversation_memory)}\n"
                                    f"Mode: {'polling' if USE_POLLING or not os.environ.get('RENDER_EXTERNAL_URL') else 'webhook'} | updates (boot se): {_updates_total} | "
                                    f"aakhri update: {((time.time() - _last_update_ts) / 60 if _last_update_ts else -1):.0f} min pehle\n\nEvents (naye pehle):\n{ev}"[:4000])


async def compare_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Owner: /compare <message> -> pool ke har model ka Sneha-prompt pe jawab (kaun sa model best hai, khud dekho)."""
    if update.effective_user.id != OWNER_ID:
        return
    text = " ".join(context.args) or "mujhe lagta hai main kuch nahi kar paunga life me"
    await nv_ensure_ready()
    msgs = _normalize_messages([{"role": "system", "content": SYSTEM_PROMPT}] + fewshot_messages(OWNER_ID) + [{"role": "user", "content": text}])

    async def one(mid: str) -> str:
        body = {"model": mid, "messages": msgs, "temperature": 0.9, "max_tokens": 700, "top_p": 0.95}
        if _THINK_TOGGLE.search(mid) and mid not in _nv_no_think:
            body["chat_template_kwargs"] = {"enable_thinking": False}
        t0 = time.time()
        try:
            r = await _shared_http.post(f"{NV_BASE}/chat/completions", headers=_nv_headers(0), json=body, timeout=40.0)
            if r.status_code != 200:
                return f"âŒ {mid.split('/')[-1]} [{r.status_code}]"
            out = re.sub(r"<think>[\s\S]*?</think>", "", (r.json()["choices"][0]["message"].get("content") or "")).strip()
            return f"ðŸ§  {mid.split('/')[-1]} ({time.time() - t0:.1f}s, {len(out.split())} words)\n{out[:400] or '(khali)'}"
        except Exception as e:
            return f"âŒ {mid.split('/')[-1]}: {type(e).__name__}"

    results = await asyncio.gather(*[one(m) for m in _nv["chat"][:4]])
    await update.message.reply_text((f"ðŸ’¬ \"{text}\"\n\n" + "\n\n".join(results))[:4000])


async def models_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/models = status (sabke liye) | /models list | /models refresh | /models use <model-id>   (list/refresh/use sirf owner)"""
    uid = update.effective_user.id if update.effective_user else 0
    args = [a.lower() if i == 0 else a for i, a in enumerate(context.args or [])]
    now = time.time()
    if not args:
        rows = []
        for m in _nv["chat"] + [x for x in _nv["small"] if x not in _nv["chat"]]:
            sts = [_ust((k, m)) for k in range(len(NVIDIA_API_KEYS))]
            dead = all(x["dead"] > now for x in sts)
            cool = all(x["cool"] > now for x in sts)
            rows.append(f"â€¢ {m} {'â˜ ï¸ dead' if dead else 'â„ï¸ cooldown' if cool else 'âœ…'} | {sum(x['req'] for x in sts)} req")
        key_rows = " | ".join(f"key-{k + 1}: {sum(_ust((k, m))['req'] for m in set(_nv['chat']) | set(_nv['small']))} req"
                              for k in range(len(NVIDIA_API_KEYS)))
        await update.message.reply_text(f"ðŸ§  NVIDIA Models\nðŸ”‘ Keys: {len(NVIDIA_API_KEYS)} | ðŸ“š Catalog: {len(_nv['catalog'])} | ðŸ“ˆ Aaj req: {_nv_req_today}\n"
                                        f"âš–ï¸ Key load (aaj): {key_rows}\n"
                                        + ("\n".join(rows) or "pool abhi khali hai (/diag chalao)") + f"\nâš ï¸ Last fail: {_last_fail['msg'] or 'none'}")
        return
    if OWNER_ID and uid != OWNER_ID:
        await update.message.reply_text("âŒ Ye sirf owner ke liye hai.")
        return
    if args[0] == "list":
        cands = sorted([i for i in _nv["catalog"] if not _NV_BLACKLIST.search(i)], key=lambda i: (-_nv_score(i), i))
        await update.message.reply_text(("ðŸ“š Chat jaise models (score ke hisaab se):\n" + "\n".join(f"{_nv_score(i)} | {i}" for i in cands))[:4000])
    elif args[0] in ("refresh", "reload"):
        for st in _nv_state.values():
            st["dead"] = st["cool"] = 0.0
        res = await nv_probe_pool(force=True)
        await update.message.reply_text("âœ… Pool refresh\n" + "\n".join(_fmt_probe(x) for x in res)[:3000] + f"\n\nðŸ’¬ Chat: {', '.join(_nv['chat']) or '-'}\nâš¡ Small: {', '.join(_nv['small']) or '-'}")
    elif args[0] == "use" and len(args) > 1:
        target = args[1].strip()
        x = await _nv_probe_one(target)
        if not x["ok"]:
            await update.message.reply_text(f"âŒ {target} chal nahi raha: {x['err']}")
            return
        for k in range(len(NVIDIA_API_KEYS)):
            _ust((k, target))["dead"] = 0.0
        _nv["chat"] = ([target] + [m for m in _nv["chat"] if m != target])[:max(NV_POOL_SIZE, 1)]
        await update.message.reply_text(f"âœ… {target} ab sabse upar ({x['dt']:.1f}s)\nðŸ’¬ Chat pool: {', '.join(_nv['chat'])}\n(Restart ke baad ye wapas auto-select hoga; pakka karne ke liye NV_CHAT_MODELS env me daalo)")
    else:
        await update.message.reply_text("Use: /models | /models list | /models refresh | /models use <model-id>")


async def main() -> None:
    logger.info(f"ðŸš€ Sneha start | NVIDIA keys {len(NVIDIA_API_KEYS)} | Gemini backup keys {len(GEMINI_API_KEYS)} | pool size {NV_POOL_SIZE} | rpm/model {NV_RPM} | user cap {USER_DAILY_CAP}/din | group: random + tag/mention pe, apas ki baat pe silent | media: STT {'Groq' if GROQ_API_KEYS else ('NV-ASR' if NV_ASR_URL else 'off')} | vision {VISION_MODEL or NV_PRIMARY_MODEL}")
    await adb(init_db)
    if DATABASE_URL:
        prev = await adb(get_heartbeat_db)
        if prev:
            gap = (time.time() - prev[0]) / 60
            oom = " | âš ï¸ pichla RAM bahut high tha, OOM jaisa" if prev[1] > 430 else ""
            await adb(log_event_db, "boot", f"pichla process {gap:.1f} min pehle tak zinda tha, last RAM {prev[1]:.0f} MB{oom}")
        else:
            await adb(log_event_db, "boot", "pehli baar")
    tasks = [asyncio.create_task(daily_reset_watcher()), asyncio.create_task(idle_memory_flush_watcher()),
             asyncio.create_task(stats_flush_watcher()), asyncio.create_task(heartbeat_watcher()),
             asyncio.create_task(boot_test())]

    application = (Application.builder().token(BOT_TOKEN)
                   .read_timeout(30).write_timeout(30).connect_timeout(30).pool_timeout(30)
                   .concurrent_updates(True).build())

    for name, fn in [("start", start), ("help", help_command), ("ping", ping_command), ("stats", stats_command),
                     ("resetkeys", resetkeys_command), ("memory", memory_command), ("forget", forget_command),
                     ("dbcheck", dbcheck_command), ("backup", backup_command), ("migrate_memory", migrate_memory_command),
                     ("syncgroup", syncgroup_command), ("broadcast", broadcast_command),
                     ("broadcaststats", broadcast_stats_command), ("broadcastgc", broadcastgc_command),
                     ("roast", roast_command), ("shayari", shayari_command), ("joke", joke_command),
                     ("truth", truth_command), ("dare", dare_command), ("ship", ship_command), ("bw", bw_command), ("health", health_command), ("diag", diag_command), ("compare", compare_command), ("models", models_command), ("gender", gender_command), ("kiss", kiss_command), ("slap", slap_command),
                     ("hug", hug_command), ("pat", pat_command), ("crush", crush_command),
                     ("profile", profile_command), ("level", profile_command), ("chatters", chatters_command), ("couple", couple_command),
                     ("coins", coins_command), ("bal", coins_command), ("daily", daily_command), ("rob", rob_command),
                     ("slots", slots_command), ("bet", slots_command), ("rich", rich_command), ("games", games_command),
                     ("wordseek", wordseek_help), ("new", wordseek_new), ("new4", wordseek_new4),
                     ("new5", wordseek_new5), ("new6", wordseek_new6), ("end", wordseek_end),
                     ("leaderboard", wordseek_lb), ("lb", wordseek_lb), ("top", wordseek_lb)]:
        application.add_handler(CommandHandler(name, fn))

    application.add_handler(CallbackQueryHandler(rich_board_router, pattern=r"^rich:"))
    application.add_handler(CallbackQueryHandler(master_button_router))
    application.add_handler(MessageHandler(filters.StatusUpdate.NEW_CHAT_MEMBERS, new_member_welcome))
    application.add_handler(ChatMemberHandler(chat_member_welcome, ChatMemberHandler.CHAT_MEMBER))
    application.add_handler(ChatMemberHandler(bot_membership_update, ChatMemberHandler.MY_CHAT_MEMBER))
    application.add_handler(MessageHandler(
        (filters.TEXT | filters.Sticker.ALL | filters.VOICE | filters.PHOTO | filters.VIDEO | filters.VIDEO_NOTE
         | filters.Document.ALL | filters.ANIMATION) & ~filters.COMMAND, handle_message))
    application.add_error_handler(error_handler)

    allowed = ["message", "chat_member", "my_chat_member", "callback_query"]
    port = int(os.environ.get("PORT", 8000))
    webhook_url = os.environ.get("RENDER_EXTERNAL_URL")

    async def post_start():
        try:
            await application.bot.set_my_commands([BotCommand(c, d) for c, d in BOT_COMMANDS])
        except Exception as e:
            logger.warning(f"set_my_commands fail: {e}")
        if PROACTIVE_CHECKINS:
            tasks.append(asyncio.create_task(proactive_checkin_watcher(application.bot)))

    try:
        if webhook_url and not USE_POLLING:
            logger.info(f"WEBHOOK mode -> {webhook_url}/webhook")
            from starlette.applications import Starlette
            from starlette.responses import PlainTextResponse
            from starlette.requests import Request
            from starlette.routing import Route
            import uvicorn

            # Secret ke bina koi bhi fake update (OWNER_ID ke naam se /broadcast tak) bhej sakta tha
            secret = hashlib.sha256(("wh:" + BOT_TOKEN).encode()).hexdigest()[:40]

            async def health(r: Request) -> PlainTextResponse:
                return PlainTextResponse("Bot is alive!")

            async def _process_update_safe(upd):
                try:
                    await application.process_update(upd)
                except Exception as e:
                    logger.error(f"ðŸ”¥ process_update crashed: {e}", exc_info=e)

            async def tg_webhook(r: Request) -> PlainTextResponse:
                if r.headers.get("x-telegram-bot-api-secret-token") != secret:
                    return PlainTextResponse("forbidden", status_code=403)
                global _stale_dropped, _last_update_ts, _updates_total
                upd = Update.de_json(await r.json(), application.bot)
                _last_update_ts = time.time()
                _updates_total += 1
                if update_age_seconds(upd) > STALE_SECONDS:
                    _stale_dropped += 1  # downtime ka purana backlog: bina kuch kiye 200 OK
                    if _stale_dropped % 100 == 1:
                        logger.info(f"ðŸ—‘ï¸ Purane updates drop ho rahe hain (ab tak {_stale_dropped})")
                    return PlainTextResponse("OK")
                _spawn(_process_update_safe(upd))
                return PlainTextResponse("OK")

            app = Starlette(routes=[Route("/", health, methods=["GET", "HEAD"]),
                                    Route("/webhook", tg_webhook, methods=["POST"])])
            for attempt in range(6):  # Render start pe network spool slow hota hai: get_me ka ek transient fail poora crash bana deta tha
                try:
                    await application.initialize()
                    break
                except Exception as e:
                    if attempt == 5:
                        raise
                    logger.warning(f"â³ initialize fail ({attempt + 1}/6): {e} â€” 5s me dobara")
                    await asyncio.sleep(5)
            await application.start()
            # Downtime ke baad bada backlog ho toh startup pe hi saaf kar do (wo sab purane hain, 3 min se upar wale ignore hote hi hain)
            drop = False
            try:
                pending = (await application.bot.get_webhook_info()).pending_update_count or 0
                drop = pending > int(os.getenv("DROP_BACKLOG_OVER", "150"))
                logger.info(f"ðŸ“¬ Pending updates: {pending}" + (" -> bada backlog, drop kar raha hoon" if drop else ""))
            except Exception as e:
                logger.warning(f"webhook info fail: {e}")
            for attempt in range(6):  # flood control / network error pe crash nahi, retry
                try:
                    await application.bot.set_webhook(url=f"{webhook_url}/webhook", allowed_updates=allowed,
                                                      secret_token=secret, max_connections=20,
                                                      drop_pending_updates=drop)
                    break
                except RetryAfter as e:
                    logger.warning(f"set_webhook flood control, {e.retry_after}s ruk raha hoon")
                    await asyncio.sleep(e.retry_after + 1)
                except Exception as e:
                    logger.error(f"set_webhook fail ({attempt + 1}/6): {e}")
                    await asyncio.sleep(5)
            await post_start()

            async def webhook_watchdog():
                """Telegram jab error ke baad webhook delivery rok deta hai (backoff) toh webhook dobara set karke chalu kar do."""
                last_reset = 0.0
                await asyncio.sleep(180)
                expected = f"{webhook_url}/webhook"
                while True:
                    try:
                        info = await application.bot.get_webhook_info()
                        now = time.time()
                        pending = info.pending_update_count or 0
                        err_recent = bool(info.last_error_date) and now - info.last_error_date.timestamp() < 600 and pending > 0
                        stalled = pending > 5 and now - _last_update_ts > 180
                        if (info.url != expected or err_recent or stalled) and now - last_reset > 300:
                            why = ("url alag/khali" if info.url != expected else
                                   f"error: {str(info.last_error_message)[:80]}" if err_recent else f"{pending} pending par update nahi aa rahe")
                            await application.bot.set_webhook(url=expected, allowed_updates=allowed, secret_token=secret, max_connections=20)
                            last_reset = now
                            logger.warning(f"ðŸ” Webhook dobara set kiya ({why})")
                            await adb(log_event_db, "webhook_reset", why)
                    except RetryAfter as e:
                        await asyncio.sleep(e.retry_after + 1)
                    except Exception as e:
                        logger.warning(f"webhook_watchdog error: {str(e)[:100]}")
                    await asyncio.sleep(180)

            tasks.append(asyncio.create_task(webhook_watchdog()))
            tasks.append(asyncio.create_task(keepalive_watcher(webhook_url)))
            await uvicorn.Server(uvicorn.Config(app=app, host="0.0.0.0", port=port, log_level="warning")).serve()
        else:
            logger.info("POLLING mode")
            if webhook_url:  # Render pe port bind + health ping chahiye, warna service "no open port" bolke fail ho jaati hai
                from starlette.applications import Starlette
                from starlette.responses import PlainTextResponse
                from starlette.routing import Route
                import uvicorn

                async def health(r) -> PlainTextResponse:
                    return PlainTextResponse("Bot is alive!")

                srv = uvicorn.Server(uvicorn.Config(app=Starlette(routes=[Route("/", health, methods=["GET", "HEAD"])]),
                                                    host="0.0.0.0", port=port, log_level="warning"))
                tasks.append(asyncio.create_task(srv.serve()))
                tasks.append(asyncio.create_task(keepalive_watcher(webhook_url)))
            for attempt in range(6):  # Render start pe network spool slow hota hai: get_me ka ek transient fail poora crash bana deta tha
                try:
                    await application.initialize()
                    break
                except Exception as e:
                    if attempt == 5:
                        raise
                    logger.warning(f"â³ initialize fail ({attempt + 1}/6): {e} â€” 5s me dobara")
                    await asyncio.sleep(5)
            await application.bot.delete_webhook(drop_pending_updates=True)
            await application.start()
            await application.updater.start_polling(drop_pending_updates=True, allowed_updates=allowed)
            await post_start()
            await asyncio.Event().wait()
    finally:
        try:
            log_event_db("shutdown", f"graceful (Render ne stop/restart/deploy kiya), uptime {(time.time() - BOOT_TS) / 60:.0f} min, RAM {rss_mb():.0f} MB")
        except Exception:
            pass
        for t in tasks:
            t.cancel()


if __name__ == "__main__":
    while True:
        try:
            asyncio.run(main())
            break
        except (KeyboardInterrupt, SystemExit):
            break
        except Exception as e:
            logger.error(f"ðŸ”¥ main() crashed, restarting in 5s: {e}", exc_info=e)
            try:
                log_event_db("crash", repr(e)[:250])
            except Exception:
                pass
            time.sleep(5)
