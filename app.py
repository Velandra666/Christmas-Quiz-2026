import csv
import hashlib
import hmac
import io
import os
import random
import re
import secrets
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

from flask import Flask, Response, jsonify, redirect, render_template, request, url_for
from sqlalchemy import (Boolean, Column, DateTime, ForeignKey, Integer, MetaData,
                        PrimaryKeyConstraint, String, Table, create_engine, delete,
                        func, insert, inspect, select, text, update)
from sqlalchemy.exc import IntegrityError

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


def now():
    return datetime.now(timezone.utc)


def oslo_year():
    return now().astimezone(OSLO).year


def as_utc(dt):
    if dt is None:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def quiz_closed():
    closes = os.environ.get("QUIZ_CLOSES", "").strip()
    if not closes:
        return False
    try:
        return now() > as_utc(datetime.fromisoformat(closes))
    except ValueError:
        return False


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
    return render_template("index.html", questions=public, closed=quiz_closed(),
                           winners=all_winners(), current_year=oslo_year())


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
    return render_template("admin.html", rows=rows, unfinished=unfinished, total=TOTAL,
                           top=top, candidates=candidates, year=oslo_year(),
                           winner=this_year_winner(), closed=quiz_closed(),
                           closes=os.environ.get("QUIZ_CLOSES", "").strip(),
                           deleted=request.args.get("deleted"))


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
