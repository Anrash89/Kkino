# --- ЮНИКОД-ПАТЧ (должен быть самым первым) ---
import sys, os
if hasattr(sys.stdout, "reconfigure"):
    try:
        sys.stdout.reconfigure(encoding="utf-8")
        sys.stderr.reconfigure(encoding="utf-8")
    except Exception:
        pass
os.environ.setdefault("PYTHONIOENCODING", "utf-8")
# --- КОНЕЦ ПАТЧА ---

import asyncio
import logging
import re
import unicodedata
import difflib
from collections import OrderedDict
from time import monotonic
from dataclasses import dataclass, replace
from typing import Optional, Tuple, List, Literal, Iterable

import httpx
from aiogram import Bot, Dispatcher, F
from aiogram.filters import CommandStart
from aiogram.types import Message
from dotenv import load_dotenv

# Логи в stdout
logging.basicConfig(level=logging.INFO, handlers=[logging.StreamHandler(sys.stdout)])
logger = logging.getLogger("kkino")
logging.getLogger("httpx").setLevel(logging.WARNING)

load_dotenv()

BOT_TOKEN = os.getenv("BOT_TOKEN")
KINOPOISK_DEV_TOKEN = os.getenv("KINOPOISK_DEV_TOKEN")
if not BOT_TOKEN:
    raise RuntimeError("Не задан BOT_TOKEN в .env")
if not KINOPOISK_DEV_TOKEN:
    raise RuntimeError("Не задан KINOPOISK_DEV_TOKEN в .env (ключ kinopoisk.dev)")

# --------- Константы ---------
HEADERS_API = {
    "User-Agent": "Mozilla/5.0 (compatible; Kkino/1.4)",
    "X-API-KEY": KINOPOISK_DEV_TOKEN,
}

KINOPOISK_SEARCH = "https://api.poiskkino.dev/v1.4/movie/search"
KINOPOISK_FILTER = "https://api.poiskkino.dev/v1.4/movie"
KINOPOISK_BY_ID  = "https://api.poiskkino.dev/v1.4/movie/{id}"

WATCH_BASE = "https://kinopoisk.cx"
KP_LINK = re.compile(
    r"(?:https?://)?(?:www\.)?kinopoisk\.ru/(film|series)/([1-9][0-9]{0,11})/?(?:[?#][^\s]*)?",
    re.IGNORECASE,
)

YEAR_RE = re.compile(r"\b(19\d{2}|20\d{2}|2100)\b")
Kind = Literal["film", "series"]


@dataclass
class TitleCandidate:
    kp_id: int
    name: str
    kind: Kind
    year: Optional[int]
    score: float = 0.0


# ---------- НОРМАЛИЗАЦИЯ И ПАРСИНГ ЗАПРОСА ----------
def _strip_quotes(s: str) -> str:
    s = s.strip().strip("«»\"'“”„”")
    return s

def _normalize_title(s: str) -> str:
    s = unicodedata.normalize("NFKC", s or "")
    s = s.lower()
    s = _strip_quotes(s)
    s = re.sub(r"\b(фильм|кино|сериал|tv\s*series|series|movie)\b", " ", s, flags=re.IGNORECASE)
    s = re.sub(r"\s+", " ", s).strip()
    return s

def parse_title_and_year(q: str) -> Tuple[str, Optional[int], Optional[Kind]]:
    q = (q or "").strip()
    kind_hint: Optional[Kind] = None
    if re.search(r"\bсериал\b", q, re.IGNORECASE):
        kind_hint = "series"
    if re.search(r"\bфильм\b", q, re.IGNORECASE):
        if kind_hint is None:
            kind_hint = "film"

    years = list(YEAR_RE.finditer(q))
    year = int(years[-1].group()) if years else None

    if year:
        # «1917» и «1984» могут быть названиями, а не уточнением года.
        last = years[-1]
        rest = q[:last.start()] + q[last.end():]
        if _normalize_title(rest).strip("() "):
            q = rest.replace("()", "")
        else:
            year = None
    title = _normalize_title(q)
    return title, year, kind_hint


# ---------- ТИП ----------
def infer_kind(type_value: Optional[str], doc: dict, default: Kind = "film") -> Kind:
    # Полнометражное аниме и аниме-сериал могут иметь одинаковое поле type.
    for field in ("isSeries", "serial"):
        if isinstance(doc.get(field), bool):
            return "series" if doc[field] else "film"
    t = str(type_value or "").lower().strip()
    if "series" in t or t == "tv-show" or doc.get("seriesLength") or doc.get("seasonsInfo"):
        return "series"
    if t in {"movie", "video", "short-film"}:
        return "film"
    return default


# ---------- ОЦЕНКА ----------
def similarity(a: str, b: str) -> float:
    a, b = _normalize_title(a), _normalize_title(b)
    return difflib.SequenceMatcher(None, a, b).ratio()

def score_doc(doc: dict, user_title: str, prefer_year: Optional[int], kind_hint: Optional[Kind]) -> TitleCandidate:
    kp_id = doc.get("id") or doc.get("kpId") or doc.get("kinopoiskId")
    name = doc.get("name") or doc.get("alternativeName") or doc.get("enName") or "?"
    alt = doc.get("alternativeName") or ""
    en  = doc.get("enName") or ""
    year = _year(doc.get("year"))
    kind = infer_kind(doc.get("type"), doc)

    sim = max(
        similarity(user_title, str(name)),
        similarity(user_title, str(alt)),
        similarity(user_title, str(en)),
    )
    score = sim * 2.0
    if prefer_year is not None:
        if year == prefer_year:
            score += 2.0
        elif year and abs(year - prefer_year) == 1:
            score += 0.5
    if kind_hint and kind == kind_hint:
        score += 0.6

    return TitleCandidate(kp_id=int(kp_id), name=str(name), year=year, kind=kind, score=score)


# ---------- API ----------
_client: Optional[httpx.AsyncClient] = None


def api_client() -> httpx.AsyncClient:
    global _client
    if _client is None or _client.is_closed:
        _client = httpx.AsyncClient(
            timeout=httpx.Timeout(5.0, connect=3.0),
            limits=httpx.Limits(max_connections=20, max_keepalive_connections=8,
                                keepalive_expiry=30),
            headers=HEADERS_API,
        )
    return _client


async def close_api() -> None:
    global _client
    if _client is not None:
        await _client.aclose()
        _client = None


def _year(value) -> Optional[int]:
    return int(value) if re.fullmatch(r"[0-9]{4}", str(value)) else None


async def api_json(url: str, params: dict) -> Optional[dict]:
    # None означает сбой, отличный от корректного пустого результата поиска.
    try:
        r = await api_client().get(url, params=params)
        if r.status_code != 200:
            logger.warning("Ответ API поиска: HTTP %s", r.status_code)
            return None
        data = r.json()
        return data if isinstance(data, dict) else None
    except (httpx.HTTPError, ValueError) as exc:
        logger.warning("Ошибка API поиска: %s", type(exc).__name__)
        return None


async def search_via_kinopoisk(
    title: str, year: Optional[int], hint: Optional[Kind]
) -> Tuple[Optional[TitleCandidate], List[TitleCandidate], bool]:
    # Одной выдачи достаточно и для выбора тайтла, и для списка связанных названий.
    queries = []
    if year:
        queries.append(api_json(KINOPOISK_FILTER, {"limit": 15, "name": title, "year": year}))
    queries.append(api_json(KINOPOISK_SEARCH, {"query": title, "limit": 50}))
    pages = await asyncio.gather(*queries)
    candidates, related = [], []
    complete = True
    for i, page in enumerate(pages):
        if not page or not isinstance(page.get("docs"), list):
            complete = False
            continue
        general = i == len(pages) - 1
        for index, doc in enumerate(page["docs"]):
            if not isinstance(doc, dict):
                continue
            kp_id = doc.get("id") or doc.get("kpId") or doc.get("kinopoiskId")
            if not re.fullmatch(r"[1-9][0-9]{0,11}", str(kp_id)):
                continue
            item = score_doc(doc, title, year, hint)
            if not general or index < 25:
                candidates.append(item)
            if general and title in _normalize_title(item.name):
                related.append(item)
    return max(candidates, key=lambda x: x.score, default=None), related, complete


async def get_min_details(kp_id: int) -> Optional[dict]:
    fields = (
        "id,name,alternativeName,enName,year,type,poster.url,rating.kp,genres.name,"
        "sequelsAndPrequels.id,sequelsAndPrequels.name,sequelsAndPrequels.year,"
        "sequelsAndPrequels.type"
    )
    return await api_json(KINOPOISK_BY_ID.format(id=kp_id), {"selectFields": fields})


def watch_url(kp_id: int, kind: Kind) -> str:
    return f"{WATCH_BASE}/{kind}/{kp_id}/"


def _compact_name(name: str) -> str:
    # чтобы список выглядел опрятно в одном сообщении
    return re.sub(r"\s+", " ", (name or "?")).strip()

def select_franchise_from_details(details: dict, main: TitleCandidate,
                                  related: List[TitleCandidate]) -> List[TitleCandidate]:
    items = {main.kp_id: main}
    for doc in details.get("sequelsAndPrequels") or []:
        if not isinstance(doc, dict):
            continue
        kp_id = str(doc.get("id"))
        if not re.fullmatch(r"[1-9][0-9]{0,11}", kp_id):
            continue
        name = doc.get("name") or doc.get("alternativeName") or "?"
        items.setdefault(int(kp_id), TitleCandidate(
            int(kp_id), _compact_name(name), infer_kind(doc.get("type"), doc),
            _year(doc.get("year")),
        ))
    if len(items) == 1:
        for item in related:
            # Одноимённые фильмы разных лет сами по себе не образуют франшизу.
            if _normalize_title(item.name) != _normalize_title(main.name):
                items.setdefault(item.kp_id, item)
    if len(items) < 2:
        return []
    return sorted(items.values(), key=lambda x: (x.year or 99999, _normalize_title(x.name)))


# ---------- ОТРИСОВКА ----------
def build_caption(details: dict, kind: Kind, link: str) -> str:
    name = details.get("name") or details.get("alternativeName") or details.get("enName") or "?"
    year = details.get("year")
    rating = (details.get("rating") or {}).get("kp")
    genres = ", ".join(g["name"] for g in (details.get("genres") or []) if isinstance(g, dict) and g.get("name")) or ""

    lines = [f"{'Сериал' if kind=='series' else 'Фильм'}: {name}"]
    if year:   lines.append(f"Год: {year}")
    if rating: lines.append(f"Рейтинг KP: {rating}")
    if genres: lines.append(f"Жанры: {genres}")
    lines.append(f"Смотреть: {link}")
    return "\n".join(lines)

def format_series_list(items: Iterable[TitleCandidate], max_items: int = 15) -> str:
    lines = ["Серия/франшиза:"]
    cnt = 0
    for it in items:
        link = watch_url(it.kp_id, it.kind)
        # Строка: "• Название (год): ссылка"
        if it.year:
            line = f"• {it.name} ({it.year}): {link}"
        else:
            line = f"• {it.name}: {link}"
        if sum(len(s) + 1 for s in lines) + len(line) > 4000:
            break
        lines.append(line)
        cnt += 1
        if cnt >= max_items:
            break
    return "\n".join(lines) if cnt else ""


@dataclass(frozen=True)
class Card:
    poster: Optional[str]
    caption: str
    series: str


# В памяти процесса хранятся только готовые карточки, без сообщений и ID чатов.
CACHE_TTL = 15 * 60
CACHE_SIZE = 256
_cache = OrderedDict()


class SearchUnavailable(Exception):
    pass


async def lookup(title: str, year: Optional[int], hint: Optional[Kind]) -> Optional[Card]:
    key = (title, year, hint)
    if key in _cache:
        deadline, card = _cache.pop(key)
        if deadline > monotonic():
            _cache[key] = deadline, card
            return card

    best, related, complete = await search_via_kinopoisk(title, year, hint)
    if not best:
        if not complete:
            raise SearchUnavailable
        return None

    details = await get_min_details(best.kp_id)
    if not details or str(details.get("id", best.kp_id)) != str(best.kp_id):
        # Даже если сервис подробностей недоступен, ссылка и название уже известны.
        complete = False
        details = {}
    kind = infer_kind(details.get("type"), details, default=best.kind)
    name = details.get("name") or details.get("alternativeName") or details.get("enName") or best.name
    best = replace(best, kind=kind, name=name, year=_year(details.get("year")) or best.year)
    details = dict(details, name=best.name, year=best.year)
    items = select_franchise_from_details(details, best, related)
    card = Card(
        poster=(details.get("poster") or {}).get("url"),
        caption=build_caption(details, kind, watch_url(best.kp_id, kind)),
        series=format_series_list(items),
    )
    if complete:
        _cache[key] = monotonic() + CACHE_TTL, card
        if len(_cache) > CACHE_SIZE:
            _cache.popitem(last=False)
    return card


# =========================  TELEGRAM BOT  =========================

bot = Bot(BOT_TOKEN)
dp = Dispatcher()


@dp.message(CommandStart())
async def on_start(m: Message):
    await m.answer("Пришли название фильма, мультфильма или сериала. Можно уточнить год или прислать ссылку с Кинопоиска.")


@dp.message(F.text & ~F.text.startswith("/"))
async def on_text(m: Message):
    q = m.text.strip()
    match = KP_LINK.fullmatch(q)
    if match:
        await m.answer(watch_url(int(match[2]), match[1].lower()), disable_web_page_preview=True)
        return
    title, year, hint = parse_title_and_year(q)
    if not title:
        await m.answer("Не понял запрос. Пример: «Пила 2004», «Гарри Поттер».")
        return
    try:
        card = await lookup(title, year, hint)
    except SearchUnavailable:
        await m.answer("Поиск временно недоступен. Попробуй ещё раз чуть позже.")
        return
    except Exception as exc:
        logger.error("Ошибка обработки запроса: %s", type(exc).__name__)
        await m.answer("Не получилось выполнить поиск. Попробуй ещё раз чуть позже.")
        return
    if card is None:
        await m.answer("Не нашёл по API Кинопоиска. Попробуй «Название ГОД».")
        return

    if card.poster and len(card.caption) <= 1024:
        try:
            await m.answer_photo(photo=card.poster, caption=card.caption)
        except Exception:
            await m.answer(card.caption, disable_web_page_preview=True)
    else:
        await m.answer(card.caption, disable_web_page_preview=True)
    if card.series:
        await m.answer(card.series, disable_web_page_preview=True)


async def main():
    try:
        await dp.start_polling(bot)
    finally:
        await close_api()


if __name__ == "__main__":
    asyncio.run(main())
