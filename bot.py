#!/usr/bin/env python3
"""Uzbekistan Airways reys kuzatuvchi Telegram bot.

Termiz (TMJ) -> Toshkent (TAS), 2027-01-17, 1 kattalar, ekonom.
Kuzatuv oynasi: 2026-12-17 00:00 .. 2026-12-19 23:59 (Asia/Tashkent).

Yondashuv (saytni tahlil qilish natijasi):
  * Ochiq JSON API YO'Q. Qidiruv server-render: POST /uz/search/preview.html (CSRF cookie bilan)
    -> /uz/search/<id>.html (HTML). Shuning uchun Playwright (headless Chromium) ishlatiladi.
  * Natija sahifasi reCAPTCHA Enterprise (ko'rinmas, baho asosida) ortida; baho past bo'lsa
    ko'rinadigan CAPTCHA chiqadi. Bot CAPTCHA'ni YECHMAYDI va aylanib o'tmaydi: CAPTCHA chiqsa
    Telegramga xabar beradi. Odam CAPTCHA'dan o'tgach, sessiya cookie'lari (`--login` yoki
    Telegramda `/cookies`) orqali bot kuzatuvni davom ettiradi.

Ishga tushirish:
  python bot.py                # doimiy rejim (Railway worker)
  python bot.py --once         # bitta tekshiruv, natija konsolga (Telegramsiz)
  python bot.py --once --headed  # brauzer oynasi bilan (CAPTCHA'ni qo'lda o'tish uchun)
  python bot.py --login        # oyna ochiladi, CAPTCHA'dan o'ting, sessiya saqlanadi
"""
from __future__ import annotations

import argparse
import asyncio
import html as htmllib
import json
import logging
import os
import random
import re
import sys
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import httpx
from bs4 import BeautifulSoup

# ----------------------------------------------------------------------------- sozlamalar
ORIGIN, DEST = "TMJ", "TAS"
FLIGHT_DATE = "2027-01-17"
BASE = "https://booking.uzairways.com"
HOME_URL = f"{BASE}/uz"
TZ = ZoneInfo("Asia/Tashkent")
WATCH_START = datetime(2026, 12, 17, 0, 0, 0, tzinfo=TZ)
WATCH_END = datetime(2026, 12, 19, 23, 59, 59, tzinfo=TZ)
INTERVAL = 120          # soniya: tekshiruvlar orasidagi minimum
JITTER = (0, 20)        # tasodifiy kechikish (soniya)
HEARTBEAT = 3600
ERROR_ALERT_AT = 5
UA = ("Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) "
      "Chrome/124.0.0.0 Safari/537.36")

# Talaba chegirmasini aniqlash: tarif nomi, sahifa matni, forma maydonlari (name/id/placeholder/label)
# yoki SD50 ticket designator. Sahifadagi <script>/<style>/yashirin inputlar tashlab yuboriladi,
# shunda tasodifiy tokenlar yolg'on signal bermaydi.
STUDENT_RE = re.compile(r"talaba|студент|student|\bSD50\b", re.I)

def _load_dotenv(path: str = ".env") -> None:
    """Lokal ishga tushirish uchun oddiy .env o'qigich (mavjud env o'zgaruvchilarni bosmaydi)."""
    try:
        for line in Path(path).read_text().splitlines():
            if "=" in line and not line.lstrip().startswith("#"):
                k, v = line.split("=", 1)
                if v.strip():
                    os.environ.setdefault(k.strip(), v.strip())
    except FileNotFoundError:
        pass


_load_dotenv()
DATA_DIR = Path(os.environ.get("DATA_DIR", "./data"))
STATE_FILE = DATA_DIR / "state.json"
SESSION_FILE = DATA_DIR / "session.json"   # /cookies orqali kelgan, bir martalik
PROFILE_DIR = DATA_DIR / "profile"          # doimiy brauzer profili (sessiya shu yerda)

log = logging.getLogger("avia")


class CaptchaError(Exception):
    pass


class ParseError(Exception):
    pass


# ----------------------------------------------------------------------------- parser
def _txt(el) -> str:
    return re.sub(r"\s+", " ", el.get_text(" ", strip=True)) if el else ""


def _num(s: str) -> int | None:
    d = re.sub(r"[^\d]", "", s)
    return int(d) if d else None


def detect_student(soup: BeautifulSoup, fare_names: list[str]) -> list[str]:
    """Talaba belgilarini qidiradi va topilgan dalillar ro'yxatini qaytaradi."""
    ev: list[str] = []
    for n in fare_names:
        if STUDENT_RE.search(n):
            ev.append(f"tarif nomi: {n}")
    clone = BeautifulSoup(str(soup), "lxml")
    for t in clone(["script", "style", "noscript", "select", "option"]):
        t.decompose()
    for t in clone.select("input[type=hidden]"):
        t.decompose()
    for el in clone.find_all(["input", "label", "button", "a"]):
        blob = " ".join(str(el.get(a, "")) for a in ("name", "id", "placeholder", "value", "title", "data-name"))
        blob += " " + _txt(el)
        m = STUDENT_RE.search(blob)
        if m:
            ev.append(f"maydon/yozuv: {_txt(el)[:60] or el.get('name') or el.get('id')} [{m.group(0)}]")
    for m in re.finditer(r".{0,25}(talaba|студент|student|\bSD50\b).{0,25}", _txt(clone), re.I):
        ev.append(f"matn: …{m.group(0).strip()}…")
    return sorted(set(ev))


def parse_results(page_html: str) -> dict:
    """Natija sahifasi HTML'idan holat (snapshot) yasaydi."""
    soup = BeautifulSoup(page_html, "lxml")
    if not soup.select_one(".booking-search-page"):
        raise ParseError("Natija sahifasi tuzilishi kutilganidek emas (.booking-search-page topilmadi)")
    flights: list[dict] = []
    cur: dict | None = None
    # Hujjat tartibida: .booking-ticket-item (reys kartasi) -> unga tegishli .tariffs-row
    for el in soup.select(".booking-ticket-item, .tariffs-row"):
        cls = el.get("class", [])
        if "booking-ticket-item" in cls:
            num = _txt(el.select_one(".booking-ticket-item-number"))
            dep = _txt(el.select_one(".deptime"))
            arr = _txt(el.select_one(".arrtime"))
            if not arr:  # zaxira: ikkinchi HH:MM
                times = re.findall(r"\b\d{2}:\d{2}\b", _txt(el))
                arr = times[1] if len(times) > 1 else ""
            cur = {"number": num or "?", "dep": dep, "arr": arr, "fares": []}
            flights.append(cur)
        elif cur is not None:
            for col in el.select(".tariff-col"):
                ccls = col.get("class", [])
                if "economy" not in ccls:
                    continue
                name = _txt(col.select_one(".tariff-ffname"))
                if not name:  # "To'la" (sotuvda yo'q) belgisi
                    continue
                prices = [_txt(p) for p in col.select(".tariff-price")]
                prices = [p for p in prices if "oyiga" not in p.lower() and _num(p)]
                price = _num(prices[-1]) if prices else None
                left_txt = _txt(col.select_one(".tariff-left-places"))
                m = re.search(r"\d+", left_txt)
                cur["fares"].append({
                    "name": name,
                    "price": price,
                    "left": int(m.group(0)) if m else None,   # None => sayt ko'rsatmagan
                    "available": not ({"noshow", "noseat"} & set(ccls)) and price is not None,
                })
    names = [f["name"] for fl in flights for f in fl["fares"]]
    student = detect_student(soup, names)
    return {"flights": flights, "student": student}


# ----------------------------------------------------------------------------- brauzer
async def open_profile(p, headless: bool):
    PROFILE_DIR.mkdir(parents=True, exist_ok=True)
    return await p.chromium.launch_persistent_context(
        str(PROFILE_DIR), headless=headless, user_agent=UA, locale="uz-UZ", timezone_id="Asia/Tashkent")


async def seed_cookies(ctx) -> None:
    """Telegramdagi /cookies orqali berilgan cookie'larni profilga qo'shadi (bir martalik)."""
    if SESSION_FILE.exists():
        try:
            await ctx.add_cookies(json.loads(SESSION_FILE.read_text())["cookies"])
        finally:
            SESSION_FILE.unlink(missing_ok=True)


async def fetch_snapshot(headed: bool = False) -> dict:
    from playwright.async_api import async_playwright, Error as PWError, TimeoutError as PWTimeout

    delay = 5
    last_exc: Exception | None = None
    for attempt in range(1, 4):
        try:
            async with async_playwright() as p:
                # Doimiy profil: CAPTCHA'dan bir marta o'tilgach cookie/localStorage shu yerda qoladi.
                ctx = await open_profile(p, headless=not headed)
                try:
                    await seed_cookies(ctx)
                    page = ctx.pages[0] if ctx.pages else await ctx.new_page()
                    page.set_default_timeout(45000)
                    await page.goto(HOME_URL, wait_until="domcontentloaded")
                    await page.wait_for_selector("#bookingview")
                    async with page.expect_navigation(wait_until="domcontentloaded"):
                        await page.evaluate(
                            """([o,d,dt]) => {const f=document.getElementById('bookingview');
                               f.from_iata.value=o; f.to_iata.value=d; f.depdate.value=dt;
                               f.round.value='oneway'; f.submit();}""",
                            [ORIGIN, DEST, FLIGHT_DATE])
                    try:
                        await page.wait_for_load_state("networkidle", timeout=30000)
                    except PWTimeout:
                        pass
                    if "captcha" in page.url.lower():
                        # Himoya: AYLANIB O'TILMAYDI. Faqat xabar beramiz.
                        raise CaptchaError(page.url)
                    try:
                        await page.wait_for_selector(".booking-ticket-item, .booking-search-page", timeout=15000)
                    except PWTimeout:
                        pass
                    content = await page.content()
                finally:
                    await ctx.close()
            return parse_results(content)
        except (CaptchaError, ParseError):
            raise
        except (PWError, PWTimeout, OSError) as e:
            last_exc = e
            log.warning("Tarmoq/brauzer xatosi (urinish %d/3): %s", attempt, str(e)[:200])
            if attempt < 3:
                await asyncio.sleep(delay)
                delay *= 2
    raise RuntimeError(f"3 urinishdan keyin ham muvaffaqiyatsiz: {last_exc}")


async def interactive_login() -> None:
    """Oyna ochadi; odam CAPTCHA'dan o'tadi; sessiya saqlanadi."""
    from playwright.async_api import async_playwright
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    async with async_playwright() as p:
        ctx = await open_profile(p, headless=False)
        await seed_cookies(ctx)
        page = ctx.pages[0] if ctx.pages else await ctx.new_page()
        await page.goto(HOME_URL, wait_until="domcontentloaded")
        await page.wait_for_selector("#bookingview")
        await page.evaluate(
            """([o,d,dt]) => {const f=document.getElementById('bookingview');
               f.from_iata.value=o; f.to_iata.value=d; f.depdate.value=dt; f.submit();}""",
            [ORIGIN, DEST, FLIGHT_DATE])
        print("Brauzer oynasida CAPTCHA chiqsa, o'zingiz o'ting. Reyslar ro'yxati ochilsa oyna o'zi yopiladi (10 daqiqagacha kutaman).")
        for _ in range(300):
            await asyncio.sleep(2)
            try:
                if "captcha" not in page.url.lower() and await page.query_selector(".booking-ticket-item, .tariffs-row"):
                    break
            except Exception:  # sahifa o'tish paytida
                pass
        else:
            await ctx.close()
            sys.exit("Vaqt tugadi: natija sahifasi ochilmadi.")
        await asyncio.sleep(2)
        await ctx.close()
    print(f"Sessiya profilga saqlandi: {PROFILE_DIR}. Endi botni ishga tushiring (CAPTCHA qayta so'ralmasligi kerak).")


# ----------------------------------------------------------------------------- formatlash / diff
def fmt_price(v: int | None) -> str:
    return f"{v:,}".replace(",", " ") + " UZS" if v else "—"


def fmt_left(v: int | None) -> str:
    return str(v) if v is not None else "noma'lum"


def human(snap: dict) -> str:
    if not snap["flights"]:
        out = [f"✈️ {ORIGIN}→{DEST}, {FLIGHT_DATE}: reys topilmadi."]
    else:
        out = [f"✈️ {ORIGIN}→{DEST}, {FLIGHT_DATE}:"]
        for fl in snap["flights"]:
            out.append(f"\n<b>{htmllib.escape(fl['number'])}</b>  {fl['dep']} → {fl['arr']}")
            for f in fl["fares"]:
                st = "ochiq" if f["available"] else "YOPIQ"
                out.append(f"  • {htmllib.escape(f['name'])}: {fmt_price(f['price'])} — {st}, joy: {fmt_left(f['left'])}")
    out.append("\n🎓 Talaba chegirmasi: " + ("TOPILDI!" if snap["student"] else "yo'q"))
    return "\n".join(out)


def _key(fl: dict) -> str:
    return f"{fl['number']}@{fl['dep']}"


def diff(old: dict | None, new: dict) -> tuple[list[str], list[str]]:
    """(oddiy o'zgarishlar, talaba ogohlantirishlari) qaytaradi."""
    changes: list[str] = []
    alerts: list[str] = []
    old_ev = set(old["student"]) if old else set()
    added = sorted(set(new["student"]) - old_ev)
    if added:
        alerts.append(
            "🚨🚨🚨 <b>TALABA CHEGIRMASI PAYDO BO'LDI!</b> 🚨🚨🚨\n"
            f"{ORIGIN}→{DEST}, {FLIGHT_DATE}\nDalillar:\n" +
            "\n".join("• " + htmllib.escape(e) for e in added) +
            f"\n\n{BASE}/uz")
    if old is None:
        return changes, alerts
    of = {_key(f): f for f in old["flights"]}
    nf = {_key(f): f for f in new["flights"]}
    for k, f in nf.items():
        if k not in of:
            changes.append(f"🆕 Reys paydo bo'ldi: <b>{htmllib.escape(f['number'])}</b> {f['dep']}→{f['arr']}")
    for k, f in of.items():
        if k not in nf:
            changes.append(f"❌ Reys yo'qoldi: <b>{htmllib.escape(f['number'])}</b> {f['dep']}")
    for k in nf.keys() & of.keys():
        ofares = {x["name"]: x for x in of[k]["fares"]}
        for nfare in nf[k]["fares"]:
            o = ofares.get(nfare["name"])
            tag = f"{htmllib.escape(nf[k]['number'])} {htmllib.escape(nfare['name'])}"
            if o is None:
                changes.append(f"🆕 Yangi tarif {tag}: {fmt_price(nfare['price'])}")
                continue
            if o["price"] != nfare["price"]:
                changes.append(f"💰 Narx o'zgardi {tag}: {fmt_price(o['price'])} → {fmt_price(nfare['price'])}")
            if o["left"] != nfare["left"]:
                changes.append(f"💺 Joy soni o'zgardi {tag}: {fmt_left(o['left'])} → {fmt_left(nfare['left'])}")
            if o["available"] != nfare["available"]:
                changes.append(f"🔁 {tag}: {'ochildi ✅' if nfare['available'] else 'yopildi ⛔'}")
    return changes, alerts


# ----------------------------------------------------------------------------- holat fayli
def load_state() -> dict:
    try:
        return json.loads(STATE_FILE.read_text())
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


def save_state(st: dict) -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    tmp = STATE_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(st, ensure_ascii=False, indent=1))
    tmp.replace(STATE_FILE)


# ----------------------------------------------------------------------------- Telegram
class Telegram:
    def __init__(self, token: str):
        self.url = f"https://api.telegram.org/bot{token}"
        self.http = httpx.AsyncClient(timeout=40)

    async def call(self, method: str, **params):
        delay = 2
        for attempt in range(5):
            try:
                r = await self.http.post(f"{self.url}/{method}", json=params)
                if r.status_code == 429:
                    await asyncio.sleep(r.json().get("parameters", {}).get("retry_after", 5))
                    continue
                return r.json()
            except httpx.HTTPError as e:
                log.warning("Telegram xatosi (%s): %s", method, e)
                await asyncio.sleep(delay)
                delay *= 2
        return None

    async def send(self, chat_id, text: str):
        if not chat_id:
            log.warning("chat_id yo'q (botga /start yozing); xabar yuborilmadi: %s", text[:80])
            return
        await self.call("sendMessage", chat_id=chat_id, text=text[:4000], parse_mode="HTML",
                        disable_web_page_preview=True)


def parse_cookie_header(s: str) -> list[dict]:
    out = []
    for part in s.split(";"):
        if "=" in part:
            k, v = part.strip().split("=", 1)
            if k:
                out.append({"name": k, "value": v, "domain": "booking.uzairways.com", "path": "/",
                            "secure": True, "httpOnly": False, "sameSite": "Lax"})
    return out


# ----------------------------------------------------------------------------- asosiy bot
class Bot:
    def __init__(self, tg: Telegram):
        self.tg = tg
        self.state = load_state()
        env_chat = os.environ.get("TELEGRAM_CHAT_ID")
        if env_chat:
            self.state["chat_id"] = env_chat
        self.lock = asyncio.Lock()
        self.wake = asyncio.Event()

    @property
    def chat(self):
        return self.state.get("chat_id")

    async def check(self, notify: bool = True) -> dict | None:
        """Bitta tekshiruv. Muvaffaqiyatli bo'lsa snapshot qaytaradi."""
        async with self.lock:
            st = self.state
            try:
                snap = await fetch_snapshot()
            except CaptchaError:
                st["errors"] = st.get("errors", 0) + 1
                now = datetime.now(TZ).timestamp()
                log.error("CAPTCHA chiqdi")
                if notify and now - st.get("captcha_alert_ts", 0) > HEARTBEAT:
                    st["captcha_alert_ts"] = now
                    await self.tg.send(self.chat,
                        "⚠️ <b>Saytda CAPTCHA chiqdi.</b> Bot uni aylanib o'tmaydi, kuzatuv to'xtab turibdi.\n"
                        "Brauzerda <code>booking.uzairways.com</code> da qidiruvdan o'ting va sessiya cookie'larini "
                        "<code>/cookies name=value; name2=value2</code> ko'rinishida yuboring (yoki lokalda "
                        "<code>python bot.py --login</code>).")
                save_state(st)
                return None
            except Exception as e:  # noqa: BLE001
                st["errors"] = st.get("errors", 0) + 1
                log.error("Tekshiruv xatosi (#%d ketma-ket): %s", st["errors"], e)
                if notify and st["errors"] >= ERROR_ALERT_AT and (st["errors"] - ERROR_ALERT_AT) % 15 == 0:
                    await self.tg.send(self.chat, f"⚠️ Ketma-ket {st['errors']} marta xato: "
                                                  f"<code>{htmllib.escape(str(e)[:300])}</code>")
                save_state(st)
                return None
            if st.get("errors", 0) >= ERROR_ALERT_AT and notify:
                await self.tg.send(self.chat, "✅ Xatolar tugadi, tekshiruv tiklandi.")
            st["errors"] = 0
            st["captcha_alert_ts"] = 0
            snap["checked_at"] = datetime.now(TZ).isoformat(timespec="seconds")
            old = st.get("last")
            changes, alerts = diff(old, snap)
            st["last"] = snap
            save_state(st)
            log.info("OK: %d reys, talaba=%s, o'zgarishlar=%d",
                     len(snap["flights"]), bool(snap["student"]), len(changes))
            if notify:
                for a in alerts:
                    await self.tg.send(self.chat, a)
                if changes:
                    await self.tg.send(self.chat, "🔔 <b>O'zgarish</b>\n" + "\n".join(changes) + "\n\n" + human(snap))
                if old is None:
                    await self.tg.send(self.chat, "🟢 Kuzatuv boshlandi.\n\n" + human(snap))
            return snap

    # -- Telegram buyruqlari
    async def poll_commands(self):
        offset = self.state.get("offset", 0)
        while True:
            res = await self.tg.call("getUpdates", offset=offset, timeout=30, allowed_updates=["message"])
            if not res or not res.get("ok"):
                await asyncio.sleep(5)
                continue
            for u in res["result"]:
                offset = u["update_id"] + 1
                self.state["offset"] = offset
                msg = u.get("message") or {}
                text = (msg.get("text") or "").strip()
                cid = (msg.get("chat") or {}).get("id")
                if not text or cid is None:
                    continue
                try:
                    await self.handle(text, cid, msg)
                except Exception:  # noqa: BLE001
                    log.exception("Buyruqni qayta ishlashda xato")
            save_state(self.state)

    async def handle(self, text: str, cid, msg):
        cmd = text.split()[0].split("@")[0].lower()
        if cmd == "/start":
            self.state["chat_id"] = str(cid)
            save_state(self.state)
            await self.tg.send(cid, "👋 Salom! Chat saqlandi. Kuzatuv: Termiz→Toshkent, 17.01.2027.\n"
                                    "/status — hozir tekshirib holatni yuboradi.\n"
                                    "/cookies &lt;cookie qatori&gt; — CAPTCHA'dan keyin sessiyani yangilash.")
        elif str(cid) != str(self.chat):
            await self.tg.send(cid, "Avval /start yozing.")
        elif cmd == "/status":
            await self.tg.send(cid, "⏳ Tekshiryapman…")
            snap = await self.check(notify=True)
            if snap:
                await self.tg.send(cid, "📊 <b>Holat</b>\n" + human(snap))
            else:
                await self.tg.send(cid, "❌ Hozir tekshirib bo'lmadi (CAPTCHA yoki xato). Loglarni ko'ring.")
        elif cmd == "/cookies":
            raw = text.partition(" ")[2].strip()
            cookies = parse_cookie_header(raw)
            await self.tg.call("deleteMessage", chat_id=cid, message_id=msg["message_id"])  # maxfiylik
            if not cookies:
                await self.tg.send(cid, "Format: <code>/cookies name=value; name2=value2</code>")
                return
            DATA_DIR.mkdir(parents=True, exist_ok=True)
            SESSION_FILE.write_text(json.dumps({"cookies": cookies, "origins": []}))
            self.state["captcha_alert_ts"] = 0
            save_state(self.state)
            await self.tg.send(cid, f"🍪 {len(cookies)} ta cookie saqlandi. Tekshiryapman…")
            self.wake.set()

    # -- jadval
    async def run(self):
        asyncio.create_task(self.poll_commands())
        started = False
        while True:
            now = datetime.now(TZ)
            if now > WATCH_END:
                break
            if now < WATCH_START:
                wait = (WATCH_START - now).total_seconds()
                log.info("Kuzatuv boshlanishiga %.0f s", wait)
                await asyncio.sleep(min(wait, 300))
                continue
            if not started:
                started = True
                await self.tg.send(self.chat, "🤖 Bot ishga tushdi, kuzatuv boshlandi.")
            await self.check()
            if time_for_heartbeat(self.state):
                self.state["last_heartbeat"] = datetime.now(TZ).timestamp()
                save_state(self.state)
                snap = self.state.get("last")
                await self.tg.send(self.chat, "💚 Bot ishlayapti.\n" + (human(snap) if snap else "Hali natija yo'q."))
            sleep = INTERVAL + random.uniform(*JITTER)
            try:
                await asyncio.wait_for(self.wake.wait(), timeout=sleep)
                self.wake.clear()
            except asyncio.TimeoutError:
                pass
        snap = await self.check(notify=False) or self.state.get("last")
        await self.tg.send(self.chat, "🏁 <b>Kuzatuv tugadi.</b> Yakuniy holat:\n" +
                           (human(snap) if snap else "Natija yo'q."))
        log.info("Kuzatuv tugadi.")


def time_for_heartbeat(st: dict) -> bool:
    last = st.get("last_heartbeat")
    if last is None:  # birinchi tekshiruvdan keyin soat sanashni boshlaymiz
        st["last_heartbeat"] = datetime.now(TZ).timestamp()
        return False
    return datetime.now(TZ).timestamp() - last >= HEARTBEAT


# ----------------------------------------------------------------------------- kirish nuqtasi
async def amain(args):
    if args.login:
        await interactive_login()
        return
    if args.once:
        snap = await fetch_snapshot(headed=args.headed)
        print(json.dumps(snap, ensure_ascii=False, indent=2))
        print("\n" + re.sub(r"</?b>", "", human(snap)))
        return
    token = os.environ.get("TELEGRAM_BOT_TOKEN")
    if not token:
        sys.exit("TELEGRAM_BOT_TOKEN o'rnatilmagan")
    await Bot(Telegram(token)).run()


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--once", action="store_true", help="bitta tekshiruv, konsolga chiqarish")
    ap.add_argument("--headed", action="store_true", help="brauzer oynasi bilan")
    ap.add_argument("--login", action="store_true", help="qo'lda CAPTCHA'dan o'tib sessiyani saqlash")
    args = ap.parse_args()
    logging.basicConfig(stream=sys.stdout, level=logging.INFO,
                        format="%(asctime)s %(levelname)s %(message)s", datefmt="%Y-%m-%d %H:%M:%S")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    try:
        asyncio.run(amain(args))
    except CaptchaError as e:
        print(f"\n⚠️ CAPTCHA chiqdi ({e}). Bot uni aylanib o'tmaydi. "
              "`python bot.py --login` bilan qo'lda o'ting.", file=sys.stderr)
        sys.exit(2)


if __name__ == "__main__":
    main()
