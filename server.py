# Запуск: python3 server.py  (index.html и admin.html лежат рядом)
import hmac, json, os, pathlib, random, re, secrets, threading, time
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler

# Перед запуском задайте ADMIN_PASSWORD и PAYMENT_DETAILS в окружении.
PASSWORD = os.environ.get("ADMIN_PASSWORD")
PAYMENT_DETAILS = os.environ.get("PAYMENT_DETAILS", "").strip()
if not PASSWORD or not PASSWORD.strip() or not PAYMENT_DETAILS:
    raise SystemExit("Задайте ADMIN_PASSWORD и PAYMENT_DETAILS")
AUTH_LOCK = threading.Lock()  # проверки по одной, чтобы замедлить подбор
ROOT = pathlib.Path(__file__).parent
DATA = pathlib.Path(os.environ.get("DATA_DIR", ROOT / "private"))
DATA.mkdir(mode=0o700,parents=True,exist_ok=True)
DB = ROOT / "orders.json" if (ROOT / "orders.json").exists() and "DATA_DIR" not in os.environ else DATA / "orders.json"
LOCK = threading.Lock()
PLANS = [("1 месяц", 150), ("3 месяца", 400), ("6 месяцев", 700), ("1 год", 1200), ("Безлимит", 9500)]
STATUSES = ["Новая", "Чек получен", "Оплачено", "Ключ выдан", "Отклонено"]
PROMO_END = 1798743600  # 01.01.2027 00:00, Екатеринбург

def load():
    return json.loads(DB.read_text("utf-8")) if DB.exists() else []

def save(rows):
    tmp = DB.with_suffix(".tmp")
    tmp.write_text(json.dumps(rows, ensure_ascii=False), "utf-8")
    tmp.replace(DB)

class Handler(BaseHTTPRequestHandler):
    timeout = 20

    def reply(self, code, body, kind="application/json"):
        data = body if isinstance(body, bytes) else json.dumps(body, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", kind + "; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        if kind == "application/octet-stream":
            self.send_header("Content-Disposition","attachment")
        self.end_headers()
        self.wfile.write(data)

    def admin(self):
        with AUTH_LOCK:
            ok = hmac.compare_digest(self.headers.get("X-Password", "").encode("latin-1"), PASSWORD.encode())
            if not ok:
                time.sleep(1)
        if not ok:
            self.reply(401, {"error": "Неверный пароль"})
        return ok

    def do_GET(self):
        path = self.path.split("?")[0]
        pages = {"/": "index.html", "/index.html": "index.html", "/admin": "admin.html"}
        if path in pages:
            page = (ROOT / pages[path]).read_text("utf-8")
            self.reply(200, page.encode("utf-8"), "text/html")
        elif path.startswith("/api/receipt/"):
            if not self.admin():
                return
            with LOCK:
                row = next((r for r in load() if r["id"] == path.split("/")[-1] and r.get("receipt")), None)
            if row:
                return self.reply(200, (DATA / (row["id"]+".bin")).read_bytes(), "application/octet-stream")
            self.reply(404, {"error":"Нет чека"})
        elif path == "/api/orders":
            if self.admin():
                with LOCK:
                    rows = load()[::-1]
                self.reply(200, rows)
        else:
            self.reply(404, {"error": "Не найдено"})

    def do_POST(self):
        try:
            size = int(self.headers.get("Content-Length", 0))
            if self.path == "/api/receipt":
                return self.receive(size)
            if not 0 < size <= 2000:
                raise ValueError
            d = json.loads(self.rfile.read(size))
            if self.path == "/api/order":
                self.new_order(d)
            elif self.path == "/api/status":
                if self.admin():
                    if d["status"] not in STATUSES:
                        raise ValueError
                    self.change(d["id"], d["status"])
            else:
                self.reply(404, {"error": "Не найдено"})
        except (ValueError, KeyError, TypeError):
            self.reply(400, {"error": "Неверные данные"})

    def receive(self, size):
        if not 0 < size <= 5242880:
            return self.reply(413, {"error":"Максимум 5 МБ"})
        key = self.headers.get("X-Order-Token")
        data = self.rfile.read(size)
        if len(data) != size:
            raise ValueError
        ext = next((ext for magic, ext in [(b"%PDF-", "pdf"),(bytes.fromhex("ffd8ff"), "jpg"),(bytes.fromhex("89504e470d0a1a0a"), "png")] if data.startswith(magic)), None)
        if not ext:
            return self.reply(415, {"error":"Неверный формат"})
        with LOCK:
            rows = load()
            r = next((r for r in rows if r["id"] == key), None)
            if not r:
                return self.reply(404, {"error":"Заказ не найден"})
            if r["status"] != "Новая" or r.get("receipt"):
                return self.reply(409, {"error":"Заказ уже обработан"})
            (DATA / (key+".bin")).write_bytes(data)
            r.update(receipt=ext, status="Чек получен")
            save(rows)
        self.reply(200, {"ok":True})

    def new_order(self, d):
        email = str(d["email"]).strip()
        phone = str(d["phone"]).strip()
        if len(phone) > 20 or not re.fullmatch(r"\+?[0-9 ()-]+", phone) or not 10 <= len(re.sub(r"[^0-9]", "", phone)) <= 15:
            raise ValueError
        tip = int(d.get("tip") or 0)
        plan, extra = (0, 0) if tip else (int(d["plan"]), int(d["extra"]))
        if len(email) > 100 or not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", email):
            raise ValueError
        if not (0 <= plan < len(PLANS) and 0 <= extra <= 20):
            raise ValueError
        name, price = PLANS[plan]
        if d.get("promo") and time.time() < PROMO_END:
            price = int(price * 0.85 + 0.5)
        total = price + extra * 65
        devices = 3 + extra
        if tip:
            if not 1 <= tip <= 1000000:
                raise ValueError
            name, total, devices = "Чаевые", tip, 0
        with LOCK:
            rows = load()
            numbers = {r.get("number") for r in rows}
            number = str(10000000 + secrets.randbelow(90000000))
            while number in numbers:
                number = str(10000000 + secrets.randbelow(90000000))
            if len(rows) >= 5000:
                return self.reply(503, {"error": "Список заявок заполнен"})
            used = {r["sum"] for r in rows if r["status"] in STATUSES[:2]}
            free = [s for s in (f"{total},{k:02d}" for k in range(1, 100)) if s not in used]
            row = {"number": number, "id": secrets.token_urlsafe(24), "time": int(time.time()), "email": email, "phone": phone,
                   "plan": name, "devices": devices, "sum": random.choice(free or [f"{total},99"]),
                   "status": "Новая"}
            save(rows + [row])
        self.reply(200, {"id": row["id"], "sum": row["sum"], "number":number,"details":PAYMENT_DETAILS})

    def change(self, order_id, status, only_from=None):
        with LOCK:
            rows = load()
            for r in rows:
                if r["id"] == order_id:
                    if only_from in (None, r["status"]):
                        r["status"] = status
                        save(rows)
                    return self.reply(200, {"ok": True})
        self.reply(404, {"error": "Заявка не найдена"})

if __name__ == "__main__":
    ThreadingHTTPServer(("0.0.0.0", int(os.environ.get("PORT", 8000))), Handler).serve_forever()
