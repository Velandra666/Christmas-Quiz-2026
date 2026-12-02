import csv
import hashlib
import hmac
import io
import os
import random
import re
import secrets
from datetime import date, datetime, timezone
from zoneinfo import ZoneInfo

from flask import Flask, Response, abort, jsonify, redirect, render_template, request, url_for
from reportlab.lib.colors import HexColor
from reportlab.lib.pagesizes import A4, landscape
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.pdfgen import canvas
from sqlalchemy import (Boolean, Column, DateTime, ForeignKey, Integer, MetaData,
                        PrimaryKeyConstraint, String, Table, create_engine, delete,
                        func, insert, inspect, select, text, update)
from sqlalchemy.exc import IntegrityError
from werkzeug.middleware.proxy_fix import ProxyFix

from questions import CATEGORIES, QUESTIONS
from winners import WINNERS

OSLO = ZoneInfo("Europe/Oslo")
QMAP = {q["id"]: q for q in QUESTIONS}
TOTAL = len(QUESTIONS)
SECRET = os.environ.get("SECRET_KEY", "local-development-key").encode()
NISSE_MAX = 3
NISSE_GAP_SECONDS = 30

MESSAGES = {
    "closed": {"nb": "Julequizen er stengt. Takk for interessen!",
               "en": "The Christmas quiz is closed. Thank you for your interest!"},
    "name": {"nb": "Skriv inn navnet ditt eller familienavnet.",
             "en": "Please enter your name or your family name."},
    "contact": {"nb": "Skriv inn en gyldig e-postadresse eller et mobilnummer.",
                "en": "Please enter a valid email address or mobile number."},
    "consent": {"nb": "Du må godta at kontaktinformasjonen lagres for å kunne delta.",
                "en": "You must agree to your contact details being stored in order to take part."},
    "duplicate": {"nb": "Denne e-postadressen eller dette mobilnummeret har allerede deltatt. Hver person eller familie kan levere én gang.",
                  "en": "This email address or mobile number has already taken part. Each person or family can submit once."},
    "unknown": {"nb": "Fant ikke deltakelsen. Last inn siden på nytt.",
                "en": "Your entry could not be found. Please reload the page."},
    "invalid": {"nb": "Ugyldig svar.", "en": "Invalid answer."},
    "finished": {"nb": "Du har allerede levert svarene dine.",
                 "en": "You have already submitted your answers."},
    "nisse_max": {"nb": "Du har allerede fanget nissen tre ganger!",
                  "en": "You have already caught Santa three times!"},
    "nisse_wait": {"nb": "Nissen er for rask! Vent litt.",
                   "en": "Santa is too quick! Wait a moment."},
}


def option_code(qid, index):
    return hmac.new(SECRET, f"{qid}:{index}".encode(), hashlib.sha256).hexdigest()[:10]


CODES = {q["id"]: [option_code(q["id"], i) for i in range(len(q["options"]))] for q in QUESTIONS}


def golden_qid(token):
    digest = hmac.new(SECRET, f"golden:{token}".encode(), hashlib.sha256).hexdigest()
    return QUESTIONS[int(digest, 16) % TOTAL]["id"]


def database_url():
    url = os.environ.get("DATABASE_URL", "sqlite:///julequiz.db")
    if url.startswith("postgres://"):
        url = "postgresql://" + url[len("postgres://"):]
    if url.startswith("postgresql://"):
        url = "postgresql+psycopg://" + url[len("postgresql://"):]
    return url


engine = create_engine(database_url(), pool_pre_ping=True)
meta = MetaData()

players = Table(
    "players", meta,
    Column("id", Integer, primary_key=True),
    Column("token", String(64), unique=True, nullable=False),
    Column("name", String(60), nullable=False),
    Column("contact", String(100), nullable=False),
    Column("contact_key", String(100), unique=True, nullable=False),
    Column("started_at", DateTime(timezone=True), nullable=False),
    Column("finished_at", DateTime(timezone=True)),
    Column("score", Integer),
    Column("correct", Integer),
    Column("nisse_bonus", Integer, default=0),
    Column("nisse_at", DateTime(timezone=True)),
)

answers = Table(
    "answers", meta,
    Column("player_id", Integer, ForeignKey("players.id", ondelete="CASCADE"), nullable=False),
    Column("qid", String(8), nullable=False),
    Column("choice", String(200), nullable=False),
    Column("correct", Boolean, nullable=False),
    Column("answered_at", DateTime(timezone=True), nullable=False),
    PrimaryKeyConstraint("player_id", "qid"),
)

winners_table = Table(
    "winners", meta,
    Column("year", Integer, primary_key=True),
    Column("name", String(60), nullable=False),
    Column("drawn_at", DateTime(timezone=True), nullable=False),
)

meta.create_all(engine)


def migrate():
    existing = {c["name"] for c in inspect(engine).get_columns("players")}
    stamp = "TIMESTAMP WITH TIME ZONE" if engine.dialect.name == "postgresql" else "TIMESTAMP"
    wanted = {"correct": "INTEGER", "nisse_bonus": "INTEGER DEFAULT 0", "nisse_at": stamp}
    with engine.begin() as conn:
        for name, ddl in wanted.items():
            if name not in existing:
                conn.execute(text(f"ALTER TABLE players ADD COLUMN {name} {ddl}"))


migrate()

app = Flask(__name__)
app.config["MAX_CONTENT_LENGTH"] = 16 * 1024
app.wsgi_app = ProxyFix(app.wsgi_app, x_proto=1, x_host=1)

FONT_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "fonts")
pdfmetrics.registerFont(TTFont("JqSerifBold", os.path.join(FONT_DIR, "DejaVuSerif-Bold.ttf")))
pdfmetrics.registerFont(TTFont("JqSans", os.path.join(FONT_DIR, "DejaVuSans.ttf")))
pdfmetrics.registerFont(TTFont("JqSansBold", os.path.join(FONT_DIR, "DejaVuSans-Bold.ttf")))


def now():
    return datetime.now(timezone.utc)


def oslo_year():
    return now().astimezone(OSLO).year


def as_utc(dt):
    if dt is None:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def closes_at():
    value = os.environ.get("QUIZ_CLOSES", "").strip()
    if value.lower() in ("never", "aldri", "off"):
        return None
    if value:
        try:
            parsed = datetime.fromisoformat(value)
            return parsed.replace(tzinfo=OSLO) if parsed.tzinfo is None else parsed
        except ValueError:
            pass
    return datetime(oslo_year(), 12, 23, 23, 59, tzinfo=OSLO)


def quiz_closed():
    closes = closes_at()
    return closes is not None and now() > closes


def contact_key(contact):
    contact = contact.strip().lower()
    if "@" in contact:
        return contact
    digits = re.sub(r"\D", "", contact)
    return digits[-8:] if len(digits) > 8 else digits


def payload():
    return request.get_json(silent=True) or {}


def lang():
    return "en" if payload().get("lang") == "en" else "nb"


def fail(code, status=400):
    return jsonify(ok=False, code=code, message=MESSAGES[code][lang()]), status


def player_by_token(conn, token):
    if not token:
        return None
    return conn.execute(select(players).where(players.c.token == str(token))).mappings().first()


def answer_info(qid, choice_index, correct):
    q = QMAP[qid]
    return {"choice": CODES[qid][choice_index], "correct": correct,
            "answer": CODES[qid][0], "fact": q["fact"]}


def answered_state(conn, player_id):
    rows = conn.execute(select(answers).where(answers.c.player_id == player_id)).mappings().all()
    state = {}
    for r in rows:
        if r["qid"] in QMAP and r["choice"].isdigit() and int(r["choice"]) < len(CODES[r["qid"]]):
            state[r["qid"]] = answer_info(r["qid"], int(r["choice"]), r["correct"])
    return state


def session_response(conn, player):
    return jsonify(ok=True, token=player["token"], name=player["name"],
                   finished=player["finished_at"] is not None, score=player["score"],
                   correct=player["correct"], total=TOTAL, golden=golden_qid(player["token"]),
                   nisse=player["nisse_bonus"] or 0, nisse_max=NISSE_MAX,
                   answered=answered_state(conn, player["id"]))


def duration_text(start, end):
    if not start or not end:
        return ""
    secs = int((as_utc(end) - as_utc(start)).total_seconds())
    hours, rest = divmod(secs, 3600)
    mins, secs = divmod(rest, 60)
    return f"{hours} t {mins} min" if hours else f"{mins} min {secs} s"


def all_winners():
    merged = {w["year"]: w["name"] for w in WINNERS}
    with engine.connect() as conn:
        for row in conn.execute(select(winners_table)).mappings():
            merged[row["year"]] = row["name"]
    return [{"year": y, "name": merged[y]} for y in sorted(merged, reverse=True)]


@app.get("/")
def index():
    public = []
    for q in QUESTIONS:
        options = [{"code": CODES[q["id"]][i], "nb": o["nb"], "en": o["en"]} for i, o in enumerate(q["options"])]
        random.shuffle(options)
        public.append({"id": q["id"], "cat": CATEGORIES[q["cat"]], "theme": q["cat"], "sa": q["cat"] == "sa",
                       "lvl": q["lvl"], "q": q["q"], "options": options})
    closes = closes_at()
    return render_template("index.html", questions=public, closed=quiz_closed(),
                           winners=all_winners(), current_year=oslo_year(),
                           closes_ms=int(closes.timestamp() * 1000) if closes else 0,
                           base_url=request.url_root.rstrip("/"))


@app.post("/api/start")
def api_start():
    data = payload()
    name = str(data.get("name", "")).strip()[:60]
    contact = str(data.get("contact", "")).strip()[:100]
    if quiz_closed():
        return fail("closed", 403)
    if not name:
        return fail("name")
    is_mail = re.fullmatch(r"[^\s@]+@[^\s@]+\.[^\s@]+", contact) is not None
    if not is_mail and len(re.sub(r"\D", "", contact)) < 8:
        return fail("contact")
    if not data.get("consent"):
        return fail("consent")

    key = contact_key(contact)
    with engine.begin() as conn:
        existing = conn.execute(select(players).where(players.c.contact_key == key)).mappings().first()
        if existing:
            if existing["finished_at"] is not None:
                return fail("duplicate", 409)
            return session_response(conn, existing)
        try:
            conn.execute(insert(players).values(
                token=secrets.token_urlsafe(24), name=name, contact=contact,
                contact_key=key, started_at=now(), nisse_bonus=0))
        except IntegrityError:
            pass
    with engine.connect() as conn:
        player = conn.execute(select(players).where(players.c.contact_key == key)).mappings().first()
        return session_response(conn, player)


@app.post("/api/resume")
def api_resume():
    with engine.connect() as conn:
        player = player_by_token(conn, payload().get("token"))
        if not player:
            return fail("unknown", 404)
        return session_response(conn, player)


@app.post("/api/answer")
def api_answer():
    data = payload()
    qid = str(data.get("qid", ""))
    code = str(data.get("choice", ""))
    if qid not in QMAP or code not in CODES[qid]:
        return fail("invalid")
    index = CODES[qid].index(code)
    with engine.begin() as conn:
        player = player_by_token(conn, data.get("token"))
        if not player:
            return fail("unknown", 404)
        if player["finished_at"] is not None:
            return fail("finished", 409)
        if quiz_closed():
            return fail("closed", 403)
        stored = conn.execute(select(answers).where(
            answers.c.player_id == player["id"], answers.c.qid == qid)).mappings().first()
        if not stored:
            try:
                with conn.begin_nested():
                    conn.execute(insert(answers).values(
                        player_id=player["id"], qid=qid, choice=str(index),
                        correct=(index == 0), answered_at=now()))
            except IntegrityError:
                pass
            stored = conn.execute(select(answers).where(
                answers.c.player_id == player["id"], answers.c.qid == qid)).mappings().first()
    return jsonify(ok=True, qid=qid, **answer_info(qid, int(stored["choice"]), stored["correct"]))


@app.post("/api/nisse")
def api_nisse():
    with engine.begin() as conn:
        player = player_by_token(conn, payload().get("token"))
        if not player:
            return fail("unknown", 404)
        if player["finished_at"] is not None:
            return fail("finished", 409)
        caught = player["nisse_bonus"] or 0
        if caught >= NISSE_MAX:
            return fail("nisse_max", 409)
        last = as_utc(player["nisse_at"])
        if last and (now() - last).total_seconds() < NISSE_GAP_SECONDS:
            return fail("nisse_wait", 429)
        caught += 1
        conn.execute(update(players).where(players.c.id == player["id"]).values(
            nisse_bonus=caught, nisse_at=now()))
    return jsonify(ok=True, nisse=caught, nisse_max=NISSE_MAX)


@app.post("/api/finish")
def api_finish():
    with engine.begin() as conn:
        player = player_by_token(conn, payload().get("token"))
        if not player:
            return fail("unknown", 404)
        if player["finished_at"] is None and quiz_closed():
            return fail("closed", 403)
        if player["finished_at"] is None:
            correct_ids = [r[0] for r in conn.execute(select(answers.c.qid).where(
                answers.c.player_id == player["id"], answers.c.correct.is_(True)))]
            correct = len(correct_ids)
            golden_bonus = 1 if golden_qid(player["token"]) in correct_ids else 0
            score = correct + golden_bonus + (player["nisse_bonus"] or 0)
            conn.execute(update(players).where(players.c.id == player["id"]).values(
                finished_at=now(), score=score, correct=correct))
        else:
            score = player["score"]
            correct = player["correct"] if player["correct"] is not None else score
    return jsonify(ok=True, score=score, correct=correct, bonus=score - correct, total=TOTAL)


MONTHS = {
    "nb": ["januar", "februar", "mars", "april", "mai", "juni", "juli", "august",
           "september", "oktober", "november", "desember"],
    "en": ["January", "February", "March", "April", "May", "June", "July", "August",
           "September", "October", "November", "December"],
}
DIPLOMA_TEXT = {
    "nb": {"title": "Julediplom", "quiz": "Julequiz for Songdalen {y}", "goes": "Dette diplomet går til",
           "for": "for strålende innsats i årets julequiz, med", "pts": "{s} poeng",
           "detail": "{c} av {n} riktige svar og {b} bonuspoeng", "place": "Nodeland, {d}",
           "sign": "Nordpolen", "foot": "God jul og godt nytt år!",
           "date": "{day}. {month} {year}"},
    "en": {"title": "Christmas Diploma", "quiz": "Christmas Quiz for Songdalen {y}", "goes": "This diploma is awarded to",
           "for": "for a brilliant effort in this year's Christmas quiz, scoring", "pts": "{s} points",
           "detail": "{c} of {n} correct answers and {b} bonus points", "place": "Nodeland, {d}",
           "sign": "North Pole", "foot": "Merry Christmas and a Happy New Year!",
           "date": "{day} {month} {year}"},
}


def fit_font(c, text, font, size, max_width, min_size=16):
    while size > min_size and c.stringWidth(text, font, size) > max_width:
        size -= 1
    return size


def draw_star(c, x, y, r, color):
    import math
    path = c.beginPath()
    for k in range(10):
        ang = math.pi / 2 + k * math.pi / 5
        rad = r if k % 2 == 0 else r * 0.42
        px, py = x + rad * math.cos(ang), y + rad * math.sin(ang)
        if k == 0:
            path.moveTo(px, py)
        else:
            path.lineTo(px, py)
    path.close()
    c.setFillColor(color)
    c.drawPath(path, fill=1, stroke=0)


def draw_tree(c, cx, base, s):
    greens = ["#2f8a55", "#256f45", "#1d5a38"]
    tiers = [(150, 105, 38), (110, 55, 55), (70, 0, 72)]
    for (top, bottom, half), col in zip(tiers, greens):
        p = c.beginPath()
        p.moveTo(cx, base + top * s); p.lineTo(cx + half * s, base + bottom * s); p.lineTo(cx - half * s, base + bottom * s); p.close()
        c.setFillColor(HexColor(col)); c.drawPath(p, fill=1, stroke=0)
    c.setFillColor(HexColor("#7a4a24")); c.rect(cx - 8 * s, base - 22 * s, 16 * s, 22 * s, fill=1, stroke=0)
    cols = ["#e33b45", "#f5c33b", "#4aa3e8", "#ffffff", "#c06bff"]
    for i, (x, y) in enumerate([(-14, 118), (12, 128), (-24, 80), (22, 72), (0, 95), (-40, 30), (38, 22), (-10, 45), (16, 40)]):
        c.setFillColor(HexColor(cols[i % len(cols)])); c.circle(cx + x * s, base + y * s, 4.2 * s, fill=1, stroke=0)
    draw_star(c, cx, base + 158 * s, 13 * s, HexColor("#f2b705"))


@app.get("/diplom")
def diploma():
    lang_code = "en" if request.args.get("lang") == "en" else "nb"
    tx = DIPLOMA_TEXT[lang_code]
    with engine.connect() as conn:
        player = player_by_token(conn, request.args.get("token"))
    if not player or player["finished_at"] is None:
        abort(404)
    score = player["score"] or 0
    correct = player["correct"] if player["correct"] is not None else score
    when = as_utc(player["finished_at"]).astimezone(OSLO)
    date_text = tx["date"].format(day=when.day, month=MONTHS[lang_code][when.month - 1], year=when.year)

    buf = io.BytesIO()
    W, H = landscape(A4)
    c = canvas.Canvas(buf, pagesize=(W, H))
    c.setTitle(tx["title"] + " - " + player["name"])
    c.setFillColor(HexColor("#fbf7f0")); c.rect(0, 0, W, H, fill=1, stroke=0)
    c.setStrokeColor(HexColor("#b3202a")); c.setLineWidth(7); c.roundRect(18, 18, W - 36, H - 36, 14, fill=0, stroke=1)
    c.setStrokeColor(HexColor("#1f5c3a")); c.setLineWidth(2); c.roundRect(32, 32, W - 64, H - 64, 10, fill=0, stroke=1)
    c.setStrokeColor(HexColor("#d4a017")); c.setLineWidth(1); c.setDash(4, 4); c.roundRect(40, 40, W - 80, H - 80, 8, fill=0, stroke=1); c.setDash()

    import math
    bulbs = ["#e33b45", "#f5c33b", "#2fa565", "#4aa3e8"]
    c.setStrokeColor(HexColor("#4a3b2a")); c.setLineWidth(1.2)
    pts = [(70 + i * (W - 140) / 22, H - 62 - 14 * math.sin(i / 22 * math.pi)) for i in range(23)]
    for a, b in zip(pts, pts[1:]):
        c.line(a[0], a[1], b[0], b[1])
    for i, (x, y) in enumerate(pts):
        c.setFillColor(HexColor("#4a3b2a")); c.rect(x - 2.5, y - 5, 5, 5, fill=1, stroke=0)
        c.setFillColor(HexColor(bulbs[i % 4])); c.ellipse(x - 5, y - 19, x + 5, y - 4, fill=1, stroke=0)

    draw_tree(c, W - 120, 70, 1.0)
    for x, y, r in [(95, 120, 9), (130, 165, 6), (80, 200, 5), (W - 210, 210, 6), (150, 95, 5)]:
        draw_star(c, x, y, r, HexColor("#d4a017"))

    cx = W / 2
    c.setFillColor(HexColor("#b3202a")); c.setFont("JqSerifBold", 50); c.drawCentredString(cx, H - 150, tx["title"])
    c.setFillColor(HexColor("#1f5c3a")); c.setFont("JqSansBold", 17); c.drawCentredString(cx, H - 180, tx["quiz"].format(y=when.year))
    c.setFillColor(HexColor("#6b645b")); c.setFont("JqSans", 15); c.drawCentredString(cx, H - 228, tx["goes"])
    name = player["name"]
    size = fit_font(c, name, "JqSerifBold", 42, W - 300)
    c.setFillColor(HexColor("#23201c")); c.setFont("JqSerifBold", size); c.drawCentredString(cx, H - 280, name)
    c.setStrokeColor(HexColor("#d4a017")); c.setLineWidth(1.5); c.line(cx - 220, H - 294, cx + 220, H - 294)
    c.setFillColor(HexColor("#6b645b")); c.setFont("JqSans", 14); c.drawCentredString(cx, H - 326, tx["for"])
    c.setFillColor(HexColor("#1f5c3a")); c.setFont("JqSerifBold", 34); c.drawCentredString(cx, H - 368, tx["pts"].format(s=score))
    c.setFillColor(HexColor("#6b645b")); c.setFont("JqSans", 13)
    c.drawCentredString(cx, H - 392, tx["detail"].format(c=correct, n=TOTAL, b=score - correct))

    c.setStrokeColor(HexColor("#23201c")); c.setLineWidth(0.8)
    c.line(150, 118, 330, 118); c.line(W - 400, 118, W - 220, 118)
    c.setFillColor(HexColor("#23201c")); c.setFont("JqSans", 12)
    c.drawCentredString(240, 102, tx["place"].format(d=date_text))
    c.drawCentredString(W - 310, 102, tx["sign"])
    c.setFont("JqSerifBold", 16); c.drawCentredString(W - 310, 124, "Nissen" if lang_code == "nb" else "Santa")
    c.setFillColor(HexColor("#b3202a")); c.setFont("JqSansBold", 13); c.drawCentredString(cx, 66, tx["foot"])
    c.setFillColor(HexColor("#8c8378")); c.setFont("JqSans", 9); c.drawCentredString(cx, 50, request.url_root.rstrip("/").replace("https://", "").replace("http://", ""))
    c.showPage(); c.save()
    filename = ("julediplom" if lang_code == "nb" else "christmas-diploma") + ".pdf"
    return Response(buf.getvalue(), mimetype="application/pdf",
                    headers={"Content-Disposition": f'inline; filename="{filename}"'})


def db_expiry():
    value = os.environ.get("DB_EXPIRES", "").strip()
    if not value:
        return None
    try:
        expires = date.fromisoformat(value[:10])
    except ValueError:
        return None
    return {"date": expires.strftime("%d.%m.%Y"), "days": (expires - now().astimezone(OSLO).date()).days}


def admin_ok():
    password = os.environ.get("ADMIN_PASSWORD", "")
    auth = request.authorization
    return bool(password) and auth is not None and hmac.compare_digest(
        (auth.password or "").encode(), password.encode())


def require_admin():
    return Response("Innlogging kreves.", 401, {"WWW-Authenticate": 'Basic realm="Julequiz admin"'})


def results():
    with engine.connect() as conn:
        done = conn.execute(select(players).where(players.c.finished_at.is_not(None))).mappings().all()
        unfinished = conn.execute(select(func.count()).select_from(players).where(
            players.c.finished_at.is_(None))).scalar_one()
    rows = []
    for p in done:
        secs = (as_utc(p["finished_at"]) - as_utc(p["started_at"])).total_seconds()
        correct = p["correct"] if p["correct"] is not None else p["score"]
        rows.append({
            "name": p["name"], "contact": p["contact"], "score": p["score"], "correct": correct,
            "bonus": p["score"] - correct, "seconds": int(secs),
            "duration": duration_text(p["started_at"], p["finished_at"]),
            "finished": as_utc(p["finished_at"]).astimezone(OSLO).strftime("%d.%m.%Y %H:%M"),
        })
    rows.sort(key=lambda r: (-r["score"], r["seconds"]))
    place, last = 0, None
    for i, r in enumerate(rows):
        if r["score"] != last:
            place, last = i + 1, r["score"]
        r["place"] = place
    return rows, unfinished


def this_year_winner():
    with engine.connect() as conn:
        row = conn.execute(select(winners_table).where(winners_table.c.year == oslo_year())).mappings().first()
    return dict(row) if row else None


@app.get("/admin")
def admin():
    if not admin_ok():
        return require_admin()
    rows, unfinished = results()
    top = rows[0]["score"] if rows else None
    candidates = [r["name"] for r in rows if r["score"] == top]
    closes = closes_at()
    return render_template("admin.html", rows=rows, unfinished=unfinished, total=TOTAL,
                           top=top, candidates=candidates, year=oslo_year(),
                           winner=this_year_winner(), closed=quiz_closed(),
                           closes=closes.strftime("%d.%m.%Y kl. %H:%M") if closes else "",
                           expiry=db_expiry(), deleted=request.args.get("deleted"))


@app.post("/admin/draw")
def admin_draw():
    if not admin_ok():
        return require_admin()
    rows, _ = results()
    if not rows:
        return jsonify(ok=False, message="Ingen har levert ennå."), 400
    top = rows[0]["score"]
    candidates = [r["name"] for r in rows if r["score"] == top]
    name = random.SystemRandom().choice(candidates)
    year = oslo_year()
    with engine.begin() as conn:
        conn.execute(delete(winners_table).where(winners_table.c.year == year))
        conn.execute(insert(winners_table).values(year=year, name=name, drawn_at=now()))
    return jsonify(ok=True, winner=name, year=year, candidates=candidates, score=top)


@app.post("/admin/winner/remove")
def admin_winner_remove():
    if not admin_ok():
        return require_admin()
    with engine.begin() as conn:
        conn.execute(delete(winners_table).where(winners_table.c.year == oslo_year()))
    return redirect(url_for("admin"))


@app.get("/admin/export.csv")
def admin_export():
    if not admin_ok():
        return require_admin()
    rows, _ = results()
    buf = io.StringIO()
    writer = csv.writer(buf, delimiter=";")
    writer.writerow(["Plass", "Navn", "Kontakt", "Poeng", "Riktige", "Bonus", "Av", "Tid brukt", "Levert"])
    for r in rows:
        writer.writerow([r["place"], r["name"], r["contact"], r["score"], r["correct"], r["bonus"],
                         TOTAL, r["duration"], r["finished"]])
    return Response("﻿" + buf.getvalue(), mimetype="text/csv",
                    headers={"Content-Disposition": "attachment; filename=julequiz-resultater.csv"})


@app.post("/admin/delete-all")
def admin_delete_all():
    if not admin_ok():
        return require_admin()
    if request.form.get("confirm") != "SLETT":
        return redirect(url_for("admin"))
    with engine.begin() as conn:
        conn.execute(delete(answers))
        conn.execute(delete(players))
    return redirect(url_for("admin", deleted=1))


@app.get("/healthz")
def healthz():
    return "ok"


if __name__ == "__main__":
    app.run(debug=True)
