# Запуск: python3 server.py  (index.html и admin.html лежат рядом)
import datetime, calendar
import hmac, json, os, pathlib, re, secrets, threading, time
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

def today():
    return datetime.datetime.now(datetime.timezone(datetime.timedelta(hours=5))).date()

def telegram(value):
    t = str(value or "").strip().lower()
    if re.fullmatch("[1-9][0-9]{0,15}", t):
        return t
    if re.fullmatch("@?[a-z][a-z0-9_]{3,31}", t):
        return "@" + t.lstrip("@")
    raise ValueError

def bounded_int(n, low, high):
    if type(n) is not int or not low <= n <= high:
        raise ValueError
    return n

def load():
    data = json.loads(DB.read_text("utf-8")) if DB.exists() else []
    if isinstance(data, list):
        for r in data:
            r.setdefault("extra", max(0, r["devices"] - 3))
            r.setdefault("issued", int(r["status"] == STATUSES[3]))
        return dict(orders=data, users={}, promos={"WINTER2026":dict(code="WINTER2026",percent=15,until="2026-12-31",enabled=1)})
    return data

def issue(db, row, contact):
    key = telegram(row.get("telegram") or contact)
    addon = row["plan"] == "Докупка"
    user = db["users"].get(key)
    if addon and not user:
        return False
    if not user:
        user = db["users"][key] = dict(telegram=key, until=today().isoformat(), gb=0, devices=3)
    if not addon:
        months = dict(zip([p[0] for p in PLANS], [1,3,6,12,0]))[row["plan"]]
        user["devices"] = max(user["devices"], 3)
        if months and user["until"]:
            base = max(today(), datetime.date.fromisoformat(user["until"]))
            y, m = divmod(base.month - 1 + months, 12)
            year, month = base.year + y, m + 1
            user["until"] = datetime.date(year, month, min(base.day,calendar.monthrange(year,month)[1])).isoformat()
        else:
            user["until"] = ""
    user["gb"] += row.get("gb",0)
    user["devices"] += row.get("extra",0)
    row.update(telegram=key,issued=1)
    return True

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
                row = next((r for r in load()["orders"] if r["id"] == path.split("/")[-1] and r.get("receipt")), None)
            if row:
                return self.reply(200, (DATA / (row["id"]+".bin")).read_bytes(), "application/octet-stream")
            self.reply(404, {"error":"Нет чека"})
        elif path in ("/api/orders","/api/users","/api/promos"):
            if self.admin():
                with LOCK:
                    items = load()[path[5:]]
                    rows = (items if isinstance(items,list) else list(items.values()))[::-1]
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
            if not isinstance(d,dict):
                raise ValueError
            if self.path in ("/api/users","/api/promos"):
                if self.admin():
                    self.manage(d)
            elif self.path in ("/api/order","/api/quote"):
                self.new_order(d)
            elif self.path == "/api/status":
                if self.admin():
                    if d["status"] not in STATUSES:
                        raise ValueError
                    self.change(d["id"], d["status"],d.get("telegram"))
            else:
                self.reply(404, {"error": "Не найдено"})
        except (ValueError, KeyError, TypeError, AttributeError):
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
            db = load()
            rows = db["orders"]
            r = next((r for r in rows if r["id"] == key), None)
            if not r:
                return self.reply(404, {"error":"Заказ не найден"})
            if r["status"] != "Новая" or r.get("receipt"):
                return self.reply(409, {"error":"Заказ уже обработан"})
            (DATA / (key+".bin")).write_bytes(data)
            r.update(receipt=ext, status="Чек получен")
            save(db)
        self.reply(200, {"ok":True})

    def manage(self,d):
        until = d["until"]
        if until != "" and datetime.date.fromisoformat(until).isoformat()!=until:
            raise ValueError
        with LOCK:
            db = load()
            if self.path == "/api/users":
                t = telegram(d["telegram"])
                if db["users"].get(t) != d.get("edit"):
                    return self.reply(409,{"error":"Пользователь уже существует или данные изменились"})
                db["users"][t] = dict(telegram=t,until=until,gb=bounded_int(d["gb"],0,10000000),devices=bounded_int(d["devices"],1,100000))
            else:
                code = d["code"].strip().upper()
                if not re.fullmatch("[A-Z0-9_-]{2,32}",code):
                    raise ValueError
                db["promos"][code] = dict(code=code,percent=bounded_int(d["percent"],1,99),enabled=bounded_int(d["enabled"],0,1),until=until)
            save(db)
        self.reply(200,{"ok":True})

    def new_order(self, d):
        plan = bounded_int(d["plan"],-1,4)
        extra = bounded_int(d["extra"],0,20)
        gb = bounded_int(d.get("gb",0),0,10000)
        tip = bounded_int(d.get("tip",0),0,1000000)
        code = d.get("promo","").strip().upper()
        if (plan==-1 and not (extra or gb)) or (tip and (extra or gb or code)):
            raise ValueError
        name, price = PLANS[plan] if plan>=0 else ("Докупка",0)
        devices = extra + (3 if plan>=0 else 0)
        if tip:
            name, devices = "Чаевые",0
        with LOCK:
            db = load()
            rows = db["orders"]
            percent = 0
            if code:
                promo = db["promos"].get(code)
                if not promo or not promo["enabled"] or (promo["until"] and promo["until"]<today().isoformat()):
                    return self.reply(400,{"error":"Промокод не действует"})
                percent = promo["percent"]
            total = tip or ((price + extra*65 + gb*40)*(100-percent)+50)//100
            if self.path == "/api/quote":
                return self.reply(200,dict(total=total,percent=percent))
            tg = "" if tip else telegram(d["telegram"])
            phone, email = d["phone"].strip(), d["email"].strip()
            if len(phone)>20 or not re.fullmatch(r"\+?[0-9 ()-]+",phone) or not 10<=len(re.sub("[^0-9]","",phone))<=15:
                raise ValueError
            if len(email)>100 or not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+",email):
                raise ValueError
            numbers = {r.get("number") for r in rows}
            number = str(10000000 + secrets.randbelow(90000000))
            while number in numbers:
                number = str(10000000 + secrets.randbelow(90000000))
            if len(rows) >= 5000:
                return self.reply(503, {"error": "Список заявок заполнен"})
            row = {"number": number, "id": secrets.token_urlsafe(24), "time": int(time.time()), "email": email, "phone": phone,
                   "plan": name, "devices": devices, "sum": f"{total},00",
                   "telegram":tg,"extra":extra,"gb":gb,"promo":code,"issued":0,"status":"Новая"}
            rows.append(row)
            save(db)
        self.reply(200, {"id": row["id"], "sum": row["sum"], "number":number,"details":PAYMENT_DETAILS})

    def change(self,order_id,status,contact):
        with LOCK:
            db = load()
            for row in db["orders"]:
                if row["id"] == order_id:
                    if status==STATUSES[3] and not row.get("issued") and row["plan"]!="Чаевые":
                        if not issue(db,row,contact):
                            return self.reply(409,{"error":"Сначала добавьте пользователя с этим Telegram"})
                    row["status"] = status
                    save(db)
                    return self.reply(200,{"ok":True})
        self.reply(404,{"error":"Заявка не найдена"})

if __name__ == "__main__":
    ThreadingHTTPServer(("0.0.0.0", int(os.environ.get("PORT", 8000))), Handler).serve_forever()
