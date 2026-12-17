# Uzbekistan Airways reys kuzatuvchi bot

Termiz (TMJ) → Toshkent (TAS), **2027-01-17**, 1 kattalar, ekonom. Kuzatuv faqat
**2026-12-17 … 2026-12-19 23:59** (Asia/Tashkent) oralig'ida ishlaydi, har ~2 daqiqada (+0–20 s tasodifiy
kechikish) tekshiradi va o'zgarishlarni Telegramga yuboradi. Talaba chegirmasi paydo bo'lsa — 🚨 alohida xabar.

## Muhim: CAPTCHA
Sayt qidiruv natijasini reCAPTCHA Enterprise ortiga yashirgan. Bot CAPTCHA'ni **yechmaydi va aylanib o'tmaydi**.
CAPTCHA chiqsa, Telegramga ogohlantirish keladi. Siz brauzerda o'tib, sessiya cookie'larini botga berasiz:

- Telegramda: `/cookies name=value; name2=value2` (DevTools → Application → Cookies, `booking.uzairways.com`
  uchun barcha cookie'lar; xabar yuborilgach bot uni chatdan o'chiradi), yoki
- lokalda: `python bot.py --login` (oyna ochiladi, o'zingiz o'tasiz, `data/session.json` saqlanadi).

Cookie qancha yashashi noma'lum — tugasa bot yana so'raydi.

## Lokal ishga tushirish
```bash
python -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt && playwright install chromium
python bot.py --once            # bitta tekshiruv, natija konsolga
python bot.py --once --headed   # oyna bilan (CAPTCHA'ni qo'lda o'tish uchun)
python -m pytest tests          # parser testlari
```

## 1. BotFather'da bot yaratish
1. Telegramda **@BotFather** ni oching → `/newbot`.
2. Nom va `..._bot` bilan tugaydigan username bering.
3. Berilgan **tokenni** saqlang (hech kimga ko'rsatmang, GitHub'ga yozmang).

## 2. GitHub'ga yuklash
```bash
git init && git add . && git commit -m "avia bot"
git branch -M main
git remote add origin https://github.com/<foydalanuvchi>/<repo>.git
git push -u origin main
```
`.env`, `data/` va `.venv/` `.gitignore` da — ular yuklanmaydi. Repo **private** bo'lgani yaxshi.

## 3. Railway'ga ulash
1. railway.app → **New Project → Deploy from GitHub repo** → repongizni tanlang (Dockerfile avtomatik topiladi).
2. Servis **Settings** da: faqat worker (domen/port kerak emas).
3. **Volume** qo'shing va mount path `/data` qiling (holat va sessiya qayta ishga tushganda yo'qolmasligi uchun).

## 4. Variables
Servisning **Variables** bo'limida:

| O'zgaruvchi | Qiymat |
|---|---|
| `TELEGRAM_BOT_TOKEN` | BotFather tokeni |
| `TELEGRAM_CHAT_ID` | ixtiyoriy (bo'lmasa `/start` orqali olinadi) |
| `DATA_DIR` | `/data` (Dockerfile'da standart) |

Saqlagach Railway qayta deploy qiladi.

## 5. Botga /start yozing
Telegramda botingizni oching → `/start`. Bot chat'ni saqlaydi. `/status` — darhol tekshirib holatni yuboradi.

## Xabarlar
- O'zgarish (reys paydo bo'ldi/yo'qoldi, narx, joy soni) — darhol.
- 🚨 Talaba chegirmasi — alohida xabar.
- Har soatda «Bot ishlayapti» + qisqa holat.
- Ketma-ket 5 xato yoki CAPTCHA — ogohlantirish.
- Kuzatuv tugaganda yakuniy hisobot.

## Talaba chegirmasi qanday aniqlanadi
`bot.py` dagi `STUDENT_RE`: tarif nomida, sahifa matnida yoki forma maydonlarida (name/id/placeholder/label)
`talaba | студент | student` yoki `SD50` uchrasa. Skript/stil/yashirin maydonlar hisobga olinmaydi.
«Qolgan joylar» sayt ko'rsatsa raqam, aks holda «noma'lum» deb yoziladi.
