"""Filmdatabase - lille selvhostet filmsamling til Synology NAS.

SQLite + Flask. Mobilvenlig side i static/index.html.
Metadata hentes fra TMDB (kræver gratis API-nøgle i miljøvariablen TMDB_API_KEY).
"""
import json
import os
import re
import sqlite3
import threading
import time
import unicodedata
import urllib.parse
import urllib.request
from datetime import datetime, timedelta

from flask import Flask, g, jsonify, request, send_from_directory, Response

DATA_DIR = os.environ.get("DATA_DIR", os.path.join(os.path.dirname(__file__), "data"))
DB_PATH = os.path.join(DATA_DIR, "film.db")
TMDB_KEY = os.environ.get("TMDB_API_KEY", "").strip()
TMDB_LANG = os.environ.get("TMDB_LANGUAGE", "da-DK")
APP_PASSWORD = os.environ.get("APP_PASSWORD", "").strip()

FORMATS = ["DVD", "Blu-ray", "4K UHD", "Blu-ray 3D", "VHS", "Digital", "Andet"]
# Specialudgivere (boutique labels) - bruges til filter, mærke og prisforslag
SPECIAL_LABELS = ["Arrow", "Criterion", "Vinegar Syndrome", "Second Sight", "Shout Factory", "Eureka Entertainment",
                  "88 Films", "BFI Video", "Umbrella Entertainment", "Radiance Films", "Severin Films", "Kino Lorber",
                  "MUBI", "Capelight Pictures", "Network", "Artificial Eye", "Indicator", "Powerhouse Films",
                  "Masters of Cinema", "Imprint", "Synapse Films", "Blue Underground", "Scream Factory",
                  "Deaf Crocodile", "Cult Films", "Studio S"]

app = Flask(__name__, static_folder="static", static_url_path="/static")

SCHEMA = """
CREATE TABLE IF NOT EXISTS films (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    tmdb_id       INTEGER,
    title         TEXT NOT NULL,
    original_title TEXT,
    year          INTEGER,
    format        TEXT DEFAULT 'Blu-ray',
    barcode       TEXT,
    poster        TEXT,
    overview      TEXT,
    genres        TEXT,
    director      TEXT,
    actors        TEXT,
    runtime       INTEGER,
    seen          INTEGER DEFAULT 0,
    rating        INTEGER,
    notes         TEXT,
    added_at      TEXT,
    status        TEXT DEFAULT 'owned',   -- owned | ordered | wish
    supplier      TEXT,                   -- bestilt: hvor
    expected      TEXT,                   -- bestilt: forventet levering (YYYY-MM-DD)
    price         REAL,                   -- bestilt/ønske: pris
    priority      INTEGER,                -- ønske: 1 = høj, 2 = mellem, 3 = lav
    imdb_id       TEXT                    -- f.eks. tt0078748
);
CREATE TABLE IF NOT EXISTS box_items (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    box_id        INTEGER NOT NULL REFERENCES films(id) ON DELETE CASCADE,
    tmdb_id       INTEGER,
    imdb_id       TEXT,
    title         TEXT NOT NULL,
    original_title TEXT,
    year          INTEGER,
    poster        TEXT,
    sort          INTEGER DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_box_items_box ON box_items(box_id);
CREATE INDEX IF NOT EXISTS idx_films_barcode ON films(barcode);
CREATE INDEX IF NOT EXISTS idx_films_title ON films(title);
CREATE INDEX IF NOT EXISTS idx_films_tmdb ON films(tmdb_id);
"""

FIELDS = ["tmdb_id", "title", "original_title", "year", "format", "barcode", "poster",
          "overview", "genres", "director", "actors", "runtime", "seen", "rating", "notes",
          "status", "supplier", "expected", "price", "priority", "imdb_id", "no_upgrade",
          "for_sale", "sale_price", "sale_condition", "sold_price", "sold_at", "label", "location"]
STATUSES = ["owned", "ordered", "wish", "sold"]
BOX_ITEM_COLUMNS = {"overview": "TEXT", "director": "TEXT", "actors": "TEXT", "runtime": "INTEGER",
                    "genres": "TEXT", "seen": "INTEGER DEFAULT 0"}
ITEM_TMDB_KEYS = ("tmdb_id", "imdb_id", "title", "original_title", "year", "poster", "overview",
                  "director", "actors", "runtime", "genres")
NEW_COLUMNS = {"status": "TEXT DEFAULT 'owned'", "supplier": "TEXT", "expected": "TEXT",
               "price": "REAL", "priority": "INTEGER", "imdb_id": "TEXT",
               "no_upgrade": "INTEGER DEFAULT 0", "for_sale": "INTEGER DEFAULT 0", "sale_price": "REAL",
               "sale_condition": "TEXT", "sold_price": "REAL", "sold_at": "TEXT", "label": "TEXT",
               "ebay_price": "REAL", "ebay_low": "REAL", "ebay_high": "REAL", "ebay_count": "INTEGER",
               "ebay_market": "TEXT", "ebay_checked": "TEXT", "offer_price": "REAL", "offer_checked": "TEXT",
               "location": "TEXT", "radar_hit": "TEXT", "radar_checked": "TEXT", "radar_dismissed": "TEXT"}


# ---------- database ----------

def db():
    if "db" not in g:
        os.makedirs(DATA_DIR, exist_ok=True)
        g.db = sqlite3.connect(DB_PATH)
        g.db.row_factory = sqlite3.Row
        g.db.execute("PRAGMA foreign_keys = ON")
    return g.db


@app.teardown_appcontext
def close_db(_exc):
    conn = g.pop("db", None)
    if conn is not None:
        conn.close()


def init_db():
    os.makedirs(DATA_DIR, exist_ok=True)
    conn = sqlite3.connect(DB_PATH)
    conn.executescript(SCHEMA)
    # Opgrader en ældre database med nye kolonner
    have = {r[1] for r in conn.execute("PRAGMA table_info(films)")}
    for col, typ in NEW_COLUMNS.items():
        if col not in have:
            conn.execute(f"ALTER TABLE films ADD COLUMN {col} {typ}")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_films_status ON films(status)")
    have_bi = {r[1] for r in conn.execute("PRAGMA table_info(box_items)")}
    for col, typ in BOX_ITEM_COLUMNS.items():
        if col not in have_bi:
            conn.execute(f"ALTER TABLE box_items ADD COLUMN {col} {typ}")
    conn.commit()
    conn.close()


def row_to_dict(r):
    return {k: r[k] for k in r.keys()}


def clean_barcode(code):
    return re.sub(r"\D", "", code or "")


# ---------- simpel adgangskode (valgfri) ----------

@app.before_request
def check_password():
    if not APP_PASSWORD:
        return None
    auth = request.authorization
    if auth and auth.password == APP_PASSWORD:
        return None
    return Response("Login kræves", 401, {"WWW-Authenticate": 'Basic realm="Filmdatabase"'})


# ---------- sider ----------

@app.route("/")
def index():
    return send_from_directory(app.static_folder, "index.html")


@app.route("/manifest.webmanifest")
def manifest():
    return send_from_directory(app.static_folder, "manifest.webmanifest",
                               mimetype="application/manifest+json")


# ---------- API: samling ----------

@app.get("/api/films")
def list_films():
    q = (request.args.get("q") or "").strip()
    fmt = request.args.get("format") or ""
    seen = request.args.get("seen") or ""
    genre = request.args.get("genre") or ""
    sort = request.args.get("sort") or "title"
    status = request.args.get("status") or "owned"
    sql = "SELECT * FROM films WHERE 1=1"
    args = []
    if status == "forsale":
        sql += " AND COALESCE(status,'owned') = 'owned' AND for_sale = 1"
    elif status in STATUSES:
        sql += " AND COALESCE(status,'owned') = ?"
        args.append(status)
    if q:
        like = f"%{q}%"
        sql += (" AND (title LIKE ? OR original_title LIKE ? OR director LIKE ?"
                " OR actors LIKE ? OR barcode = ?"
                " OR id IN (SELECT box_id FROM box_items WHERE title LIKE ? OR original_title LIKE ?))")
        args += [like, like, like, like, clean_barcode(q) or "-", like, like]
    if fmt:
        sql += " AND (',' || REPLACE(COALESCE(format,''), ', ', ',') || ',') LIKE ?"
        args.append(f"%,{fmt},%")
    if seen in ("0", "1"):
        sql += " AND seen = ?"
        args.append(int(seen))
    if genre:
        sql += " AND genres LIKE ?"
        args.append(f"%{genre}%")
    if request.args.get("missing") == "1":
        sql += " AND tmdb_id IS NULL AND poster IS NULL"
    if request.args.get("label"):
        if request.args["label"] == "*special*":
            sp = special_labels() or ["-"]
            sql += f" AND label IN ({','.join('?' * len(sp))})"
            args += sp
        elif request.args["label"] == "-":
            sql += " AND (label IS NULL OR label = '')"
        else:
            sql += " AND label = ?"
            args.append(request.args["label"])
    if request.args.get("location"):
        if request.args["location"] == "-":
            sql += " AND (location IS NULL OR location = '')"
        else:
            sql += " AND location = ?"
            args.append(request.args["location"])
    if request.args.get("noformat") == "1":
        sql += " AND (format IS NULL OR format = '')"
    order = {
        "title": "title COLLATE NOCASE",
        "year": "year DESC",
        "added": "added_at DESC",
        "rating": "rating DESC",
        "expected": "expected IS NULL, expected",
        "priority": "priority IS NULL, priority, title COLLATE NOCASE",
        "sold": "sold_at DESC",
    }.get(sort, "title COLLATE NOCASE")
    sql += f" ORDER BY {order}"
    rows = db().execute(sql, args).fetchall()
    return jsonify([row_to_dict(r) for r in rows])


@app.get("/api/check")
def check():
    """'Har jeg den?' - til brug i butikken. Søger på stregkode eller titel."""
    q = (request.args.get("q") or "").strip()
    if not q:
        return jsonify({"owned": False, "matches": []})
    code = clean_barcode(q)
    conn = db()
    if code and len(code) >= 8 and code == q.replace(" ", ""):
        rows = conn.execute("SELECT * FROM films WHERE barcode = ?", [code]).fetchall()
        if rows:
            return jsonify(verdict(rows, "barcode"))
        # Ukendt stregkode: prøv at slå titlen op og søg på den
        title = upc_title(code)
        if title:
            rows = title_search(conn, title)
            return jsonify({**verdict(rows, "title"), "guess": title,
                            "box_hits": box_hits(conn, title, [r["id"] for r in rows])})
        return jsonify({"owned": False, "by": "barcode", "matches": []})
    rows = title_search(conn, q)
    v = verdict(rows, "title")
    v["box_hits"] = box_hits(conn, q, [r["id"] for r in rows])
    return jsonify(v)


def verdict(rows, by):
    """owned / ordered / wish / none - den 'stærkeste' status vinder."""
    matches = [row_to_dict(r) for r in rows]
    statuses = {m.get("status") or "owned" for m in matches}
    state = next((s for s in STATUSES if s in statuses), "none")
    for_sale = state == "owned" and any((m.get("status") or "owned") == "owned" and m.get("for_sale") for m in matches)
    return {"state": state, "owned": state == "owned", "for_sale": for_sale, "by": by, "matches": matches}


def title_search(conn, title):
    like = f"%{title}%"
    return conn.execute(
        "SELECT * FROM films WHERE title LIKE ? OR original_title LIKE ?"
        " OR id IN (SELECT box_id FROM box_items WHERE title LIKE ? OR original_title LIKE ?)"
        " ORDER BY title COLLATE NOCASE",
        [like, like, like, like]).fetchall()


def box_hits(conn, title, film_ids):
    """Hvilke film i boksene matcher søgningen - så siden kan skrive 'i boksen X'."""
    if not film_ids:
        return {}
    like = f"%{title}%"
    out = {}
    for r in conn.execute(
            f"SELECT box_id, title, year FROM box_items WHERE (title LIKE ? OR original_title LIKE ?)"
            f" AND box_id IN ({','.join('?' * len(film_ids))})", [like, like] + list(film_ids)):
        out.setdefault(str(r["box_id"]), []).append(f"{r['title']}" + (f" ({r['year']})" if r["year"] else ""))
    return out


@app.post("/api/films")
def add_film():
    data = request.get_json(force=True) or {}
    if not (data.get("title") or "").strip():
        return jsonify({"error": "Titel mangler"}), 400
    data["barcode"] = clean_barcode(data.get("barcode")) or None
    if data.get("status") not in STATUSES:
        data["status"] = "owned"
    vals = [data.get(f) for f in FIELDS]
    conn = db()
    cur = conn.execute(
        f"INSERT INTO films ({','.join(FIELDS)}, added_at) VALUES ({','.join('?' * len(FIELDS))}, ?)",
        vals + [datetime.now().isoformat(timespec="seconds")])
    conn.commit()
    row = conn.execute("SELECT * FROM films WHERE id = ?", [cur.lastrowid]).fetchone()
    return jsonify(row_to_dict(row)), 201


@app.put("/api/films/<int:film_id>")
def update_film(film_id):
    data = request.get_json(force=True) or {}
    if "barcode" in data:
        data["barcode"] = clean_barcode(data.get("barcode")) or None
    keys = [f for f in FIELDS if f in data]
    if not keys:
        return jsonify({"error": "Intet at opdatere"}), 400
    conn = db()
    conn.execute(f"UPDATE films SET {', '.join(k + ' = ?' for k in keys)} WHERE id = ?",
                 [data[k] for k in keys] + [film_id])
    conn.commit()
    row = conn.execute("SELECT * FROM films WHERE id = ?", [film_id]).fetchone()
    if not row:
        return jsonify({"error": "Ikke fundet"}), 404
    if (row["for_sale"] or "for_sale" in data or "status" in data or row["status"] == "wish") and shop_conf()["enabled"]:
        shop_sync_soon()   # salgssiden på hjemmesiden opdateres
    return jsonify(row_to_dict(row))


@app.delete("/api/films/<int:film_id>")
def delete_film(film_id):
    conn = db()
    conn.execute("DELETE FROM box_items WHERE box_id = ?", [film_id])
    conn.execute("DELETE FROM films WHERE id = ?", [film_id])
    conn.commit()
    return jsonify({"ok": True})


@app.get("/api/random")
def random_film():
    """Vælg en film til i aften. Filtre: seen, format, genre, maxtime (minutter)."""
    sql = "SELECT * FROM films WHERE COALESCE(status,'owned') = 'owned'"
    args = []
    seen = request.args.get("seen") or ""
    if seen in ("0", "1"):
        sql += " AND seen = ?"
        args.append(int(seen))
    if request.args.get("format"):
        sql += " AND (',' || REPLACE(COALESCE(format,''), ', ', ',') || ',') LIKE ?"
        args.append(f"%,{request.args['format']},%")
    if request.args.get("genre"):
        sql += " AND genres LIKE ?"
        args.append(f"%{request.args['genre']}%")
    if (request.args.get("maxtime") or "").isdigit():
        sql += " AND (runtime IS NULL OR runtime <= ?)"
        args.append(int(request.args["maxtime"]))
    sql += " ORDER BY RANDOM() LIMIT 1"
    row = db().execute(sql, args).fetchone()
    return jsonify(row_to_dict(row) if row else None)


@app.get("/api/meta")
def meta():
    conn = db()
    genres = set()
    for (gs,) in conn.execute("SELECT genres FROM films WHERE genres IS NOT NULL"):
        for x in gs.split(","):
            if x.strip():
                genres.add(x.strip())
    stats = conn.execute(
        "SELECT COUNT(*) AS total, COALESCE(SUM(seen),0) AS seen FROM films"
        " WHERE COALESCE(status,'owned') = 'owned'").fetchone()
    by_format = {}
    for (fm,) in conn.execute("SELECT format FROM films WHERE COALESCE(status,'owned') = 'owned'"):
        for x in (fm or "?").split(","):
            by_format[x.strip()] = by_format.get(x.strip(), 0) + 1
    n_upg = conn.execute(
        "SELECT COUNT(*) FROM films WHERE COALESCE(status,'owned')='owned' AND COALESCE(format,'') NOT LIKE '%4K%'"
        " AND COALESCE(no_upgrade,0)=0").fetchone()[0]
    by_status = {r["s"]: r["n"] for r in conn.execute(
        "SELECT COALESCE(status,'owned') AS s, COUNT(*) AS n FROM films GROUP BY s")}
    sp = special_labels()
    labels = [{"name": r[0], "n": r[1], "special": r[0] in sp} for r in conn.execute(
        "SELECT label, COUNT(*) FROM films WHERE COALESCE(status,'owned')='owned' AND label IS NOT NULL AND label != ''"
        " GROUP BY label ORDER BY COUNT(*) DESC, label")]
    have = {l["name"] for l in labels}
    labels += [{"name": x, "n": 0, "special": True} for x in sp if x not in have]
    return jsonify({"formats": FORMATS, "genres": sorted(genres, key=str.lower),
                    "labels": labels, "special_labels": sp, "label_logos": label_logos(),
                    "total": stats["total"], "seen": stats["seen"], "by_format": by_format,
                    "ordered": by_status.get("ordered", 0), "wish": by_status.get("wish", 0),
                    "upgrades_approx": n_upg,
                    **sale_stats(conn),
                    "tmdb": bool(TMDB_KEY)})


def sale_stats(conn):
    a = conn.execute("SELECT COUNT(*), COALESCE(SUM(sale_price),0) FROM films"
                     " WHERE COALESCE(status,'owned')='owned' AND for_sale=1").fetchone()
    b = conn.execute("SELECT COUNT(*), COALESCE(SUM(sold_price),0) FROM films WHERE status='sold'").fetchone()
    return {"for_sale": a[0], "for_sale_sum": a[1], "sold": b[0], "sold_sum": b[1]}


@app.post("/api/films/<int:film_id>/sold")
def mark_sold(film_id):
    data = request.get_json(force=True) or {}
    conn = db()
    row = conn.execute("SELECT * FROM films WHERE id = ?", [film_id]).fetchone()
    if not row:
        return jsonify({"error": "Ikke fundet"}), 404
    if data.get("undo"):
        conn.execute("UPDATE films SET status='owned', for_sale=1, sold_price=NULL, sold_at=NULL WHERE id = ?", [film_id])
    else:
        price = data.get("price", row["sale_price"])
        conn.execute("UPDATE films SET status='sold', for_sale=0, sold_price=?, sold_at=? WHERE id = ?",
                     [price, datetime.now().strftime("%Y-%m-%d"), film_id])
    conn.commit()
    if shop_conf()["enabled"]:
        shop_sync_soon()
    return jsonify(row_to_dict(conn.execute("SELECT * FROM films WHERE id = ?", [film_id]).fetchone()))


# ---------- brugtpriser fra eBay ----------

EBAY_FILE = os.path.join(DATA_DIR, "ebay.json")
_ebay_token = {"value": None, "exp": 0}
_fx = {}


def ebay_conf():
    try:
        with open(EBAY_FILE, encoding="utf-8") as f:
            c = json.load(f)
        return c if c.get("client_id") and c.get("client_secret") else None
    except Exception:  # noqa: BLE001
        return None


def ebay_token(conf):
    import base64
    if _ebay_token["value"] and _ebay_token["exp"] > time.time() + 60:
        return _ebay_token["value"]
    basic = base64.b64encode(f"{conf['client_id']}:{conf['client_secret']}".encode()).decode()
    body = urllib.parse.urlencode({"grant_type": "client_credentials",
                                   "scope": "https://api.ebay.com/oauth/api_scope"}).encode()
    req = urllib.request.Request("https://api.ebay.com/identity/v1/oauth2/token", data=body, headers={
        "Content-Type": "application/x-www-form-urlencoded", "Authorization": f"Basic {basic}"})
    with urllib.request.urlopen(req, timeout=10) as r:
        d = json.loads(r.read())
    _ebay_token.update(value=d["access_token"], exp=time.time() + int(d.get("expires_in", 7200)))
    return d["access_token"]


def to_dkk(amount, cur):
    if cur == "DKK":
        return amount
    if cur not in _fx or _fx[cur][1] < time.time() - 86400:
        d = http_json(f"https://api.frankfurter.app/latest?from={cur}&to=DKK")
        _fx[cur] = (d["rates"]["DKK"], time.time())
    return amount * _fx[cur][0]


@app.get("/api/ebay/status")
def ebay_status():
    return jsonify({"configured": bool(ebay_conf())})


@app.post("/api/ebay/config")
def ebay_config():
    d = request.get_json(force=True) or {}
    cid, sec = (d.get("client_id") or "").strip(), (d.get("client_secret") or "").strip()
    if not cid or not sec:
        return jsonify({"error": "Både App ID og Cert ID skal udfyldes"}), 400
    with open(EBAY_FILE, "w", encoding="utf-8") as f:
        json.dump({"client_id": cid, "client_secret": sec}, f)
    _ebay_token.update(value=None, exp=0)
    try:
        ebay_token({"client_id": cid, "client_secret": sec})
    except Exception as e:  # noqa: BLE001
        return jsonify({"error": f"eBay afviste nøglerne: {e}"}), 400
    return jsonify({"ok": True})


@app.get("/api/films/<int:film_id>/ebay")
def ebay_price(film_id):
    conf = ebay_conf()
    if not conf:
        return jsonify({"error": "not_configured"}), 400
    conn = db()
    row = conn.execute("SELECT * FROM films WHERE id = ?", [film_id]).fetchone()
    if not row or not row["barcode"]:
        return jsonify({"error": "Filmen har ingen stregkode"}), 400
    # Gem resultatet i 7 dage, så vi ikke spørger eBay for tit
    if row["ebay_checked"] and request.args.get("force") != "1" and \
            (datetime.now() - datetime.fromisoformat(row["ebay_checked"])).days < 7:
        return jsonify({k: row[k] for k in ("ebay_price", "ebay_low", "ebay_high", "ebay_count",
                                            "ebay_market", "ebay_checked")})
    token = ebay_token(conf)
    gtin = row["barcode"].zfill(13) if len(row["barcode"]) in (12, 13) else row["barcode"]
    result = None
    try:
        items = [i for i in ebay_world(token, {"gtin": gtin, "filter": "conditions:{USED}", "limit": "50"})
                 if i.get("price", {}).get("value")]
    except Exception as e:  # noqa: BLE001
        return jsonify({"error": f"eBay-fejl: {e}"}), 502
    prices = sorted(to_dkk(float(i["price"]["value"]), i["price"]["currency"]) for i in items)
    if prices:
        mid = prices[len(prices) // 2] if len(prices) % 2 else (prices[len(prices) // 2 - 1] + prices[len(prices) // 2]) / 2
        result = {"ebay_price": round(mid), "ebay_low": round(prices[0]), "ebay_high": round(prices[-1]),
                  "ebay_count": len(prices), "ebay_market": country_summary(items)}
    if not result:
        result = {"ebay_price": None, "ebay_low": None, "ebay_high": None, "ebay_count": 0, "ebay_market": None}
    result["ebay_checked"] = datetime.now().isoformat(timespec="seconds")
    conn.execute(f"UPDATE films SET {', '.join(k + ' = ?' for k in result)} WHERE id = ?",
                 list(result.values()) + [film_id])
    conn.commit()
    return jsonify(result)


@app.get("/api/films/<int:film_id>/offers")
def ebay_offers(film_id):
    """Billigste tilbud (nye og brugte) på eBay i hele verden - til ønskelisten."""
    conf = ebay_conf()
    if not conf:
        return jsonify({"error": "not_configured"}), 400
    conn = db()
    f = conn.execute("SELECT * FROM films WHERE id = ?", [film_id]).fetchone()
    if not f:
        return jsonify({"error": "Ikke fundet"}), 404
    token = ebay_token(conf)
    fmt = (f["format"] or "").split(",")[0].strip()
    fmt_word = {"4K UHD": "4K", "Blu-ray 3D": "3D Blu-ray"}.get(fmt, fmt)
    name = f["original_title"] or f["title"]
    words = [w for w in re.findall(r"[a-z0-9]+", norm_words(name)) if len(w) > 2 and w not in ("the", "and")]

    def offer(it, exact):
        try:
            price = to_dkk(float(it["price"]["value"]), it["price"]["currency"])
            ship = None
            so = (it.get("shippingOptions") or [{}])[0].get("shippingCost")
            if so and so.get("value") is not None:
                ship = to_dkk(float(so["value"]), so["currency"])
        except Exception:  # noqa: BLE001
            return None
        return {"title": it.get("title", ""), "price": round(price),
                "shipping": round(ship) if ship is not None else None,
                "total": round(price + (ship or 0)), "condition": it.get("condition"),
                "url": it.get("itemWebUrl"), "image": (it.get("image") or {}).get("imageUrl"),
                "market": it.get("_country") or "?", "exact": exact}

    def title_ok(t):
        t = norm_words(t)
        if words and not all(w in t for w in words[:3]):
            return False
        if fmt == "4K UHD" and not re.search(r"\b(4k|uhd)\b", t):
            return False
        return True

    offers, suggestions, seen = [], [], set()
    try:
        # 1) præcis den udgave (samme EAN)
        if f["barcode"]:
            gtin = f["barcode"].zfill(13) if len(f["barcode"]) in (12, 13) else f["barcode"]
            for it in ebay_world(token, {"gtin": gtin, "limit": "50", "sort": "price"}):
                seen.add(it.get("legacyItemId") or it.get("itemId"))
                o = offer(it, True)
                if o:
                    offers.append(o)
        # 2) forslag: samme film, anden udgave (søgning på titel + format)
        for it in ebay_world(token, {"q": f"{name} {fmt_word}".strip(), "limit": "50", "sort": "price"}):
            if (it.get("legacyItemId") or it.get("itemId")) in seen or not title_ok(it.get("title", "")):
                continue
            o = offer(it, not f["barcode"])
            if o:
                (offers if o["exact"] else suggestions).append(o)
    except Exception as e:  # noqa: BLE001
        return jsonify({"error": f"eBay-fejl: {e}"}), 502
    offers.sort(key=lambda o: o["total"])
    suggestions.sort(key=lambda o: o["total"])
    offers, suggestions = offers[:8], suggestions[:8]
    best = offers[0]["total"] if offers else None
    conn.execute("UPDATE films SET offer_price = ?, offer_checked = ? WHERE id = ?",
                 [best, datetime.now().isoformat(timespec="seconds"), film_id])
    conn.commit()
    return jsonify({"offers": offers, "suggestions": suggestions, "max_price": f["price"],
                    "has_barcode": bool(f["barcode"])})


def norm_words(t):
    t = unicodedata.normalize("NFKD", (t or "").lower())
    return "".join(c for c in t if not unicodedata.combining(c))


# ---------- indstillinger (AI-nøgle, ntfy) ----------

SETTINGS_FILE = os.path.join(DATA_DIR, "settings.json")


def settings():
    try:
        with open(SETTINGS_FILE, encoding="utf-8") as f:
            return json.load(f)
    except Exception:  # noqa: BLE001
        return {}


@app.get("/api/settings")
def get_settings():
    s = settings()
    return jsonify({"anthropic": bool(s.get("anthropic_key")), "ntfy_topic": s.get("ntfy_topic", ""),
                    "worker": load_json(WORKER_FILE)})


@app.post("/api/settings")
def save_settings():
    d = request.get_json(force=True) or {}
    s = settings()
    if "anthropic_key" in d and d["anthropic_key"].strip():
        s["anthropic_key"] = d["anthropic_key"].strip()
    if "ntfy_topic" in d:
        s["ntfy_topic"] = re.sub(r"[^A-Za-z0-9_-]", "", d["ntfy_topic"] or "")
    with open(SETTINGS_FILE, "w", encoding="utf-8") as f:
        json.dump(s, f)
    if d.get("ntfy_test") and s.get("ntfy_topic"):
        notify("Filmsamling", "Test: notifikationer virker 🎬")
    return get_settings()


def load_json(path):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except Exception:  # noqa: BLE001
        return {}


def notify(title, msg, url=None):
    topic = settings().get("ntfy_topic")
    if not topic:
        return
    try:
        headers = {"Title": title.encode("utf-8").decode("latin-1", "ignore"), "Tags": "film_projector"}
        if url:
            headers["Click"] = url
        urllib.request.urlopen(urllib.request.Request(f"https://ntfy.sh/{topic}", data=msg.encode("utf-8"),
                                                      headers=headers), timeout=10)
    except Exception:  # noqa: BLE001
        pass


# ---------- placering ----------

@app.get("/api/locations")
def locations():
    rows = db().execute("SELECT location, COUNT(*) AS n FROM films WHERE COALESCE(status,'owned')='owned'"
                        " AND location IS NOT NULL AND location != '' GROUP BY location ORDER BY location").fetchall()
    missing = db().execute("SELECT COUNT(*) FROM films WHERE COALESCE(status,'owned')='owned'"
                           " AND (location IS NULL OR location='')").fetchone()[0]
    return jsonify({"locations": [{"name": r["location"], "n": r["n"]} for r in rows], "missing": missing})


@app.post("/api/place")
def place_by_barcode():
    d = request.get_json(force=True) or {}
    code, loc = clean_barcode(d.get("barcode")), (d.get("location") or "").strip()
    if not code or not loc:
        return jsonify({"error": "Stregkode og placering mangler"}), 400
    conn = db()
    rows = conn.execute("SELECT * FROM films WHERE (barcode = ? OR ltrim(barcode,'0') = ltrim(?,'0'))"
                        " AND COALESCE(status,'owned')='owned'", [code, code]).fetchall()
    if not rows:
        return jsonify({"error": f"Stregkoden {code} findes ikke i samlingen"}), 404
    for r in rows:
        conn.execute("UPDATE films SET location = ? WHERE id = ?", [loc, r["id"]])
    conn.commit()
    return jsonify({"placed": [r["title"] for r in rows], "location": loc})


# ---------- samlingens værdi ----------

BASE_PRICE = {"DVD": 15, "Blu-ray": 35, "Blu-ray 3D": 50, "4K UHD": 90, "VHS": 10}
PREMIUM_RE = re.compile(r"arrow|criterion|second sight|eureka|88 films|shout|vinegar|umbrella|bfi|radiance|"
                        r"kino lorber|severin|mubi|capelight|indicator|powerhouse|masters of cinema|studio s\b", re.I)


def rule_price(f, box_count=0):
    fmts = [x.strip() for x in (f["format"] or "").split(",") if x.strip()]
    p = max([BASE_PRICE.get(x, 0) for x in fmts] + [15])
    if (f["label"] or "") in special_labels() or PREMIUM_RE.search(f["label"] or ""):
        p *= 1.6
    if re.search(r"steelbook|mediabook|digibook", f["notes"] or "", re.I):
        p *= 1.3
    if box_count > 1:
        p *= min(1 + 0.5 * (box_count - 1), 4)
    return max(5, round(p / 5) * 5)


def estimate_all(conn):
    boxes = {r[0]: r[1] for r in conn.execute("SELECT box_id, COUNT(*) FROM box_items GROUP BY box_id")}
    out = []
    for f in conn.execute("SELECT * FROM films WHERE COALESCE(status,'owned')='owned'"):
        if f["ebay_price"]:
            v, src = f["ebay_price"], "eBay"
        else:
            v, src = rule_price(f, boxes.get(f["id"], 0)), "regel"
        out.append({"id": f["id"], "title": f["title"], "year": f["year"], "format": f["format"],
                    "label": f["label"], "barcode": f["barcode"], "value": round(v), "source": src})
    return out


@app.get("/api/value")
def value():
    est = estimate_all(db())
    by_fmt = {}
    for e in est:
        k = (e["format"] or "?").split(",")[0].strip()
        b = by_fmt.setdefault(k, {"n": 0, "sum": 0})
        b["n"] += 1
        b["sum"] += e["value"]
    n_ebay = sum(1 for e in est if e["source"] == "eBay")
    return jsonify({"total": sum(e["value"] for e in est), "n": len(est), "ebay": n_ebay,
                    "by_format": by_fmt, "top": sorted(est, key=lambda e: -e["value"])[:25]})


@app.get("/api/value.csv")
def value_csv():
    import csv
    import io
    est = sorted(estimate_all(db()), key=lambda e: e["title"].lower())
    buf = io.StringIO()
    w = csv.writer(buf, delimiter=";")
    w.writerow(["Titel", "År", "Format", "Label", "Stregkode", "Anslået værdi (kr)", "Kilde"])
    for e in est:
        w.writerow([e["title"], e["year"] or "", e["format"] or "", e["label"] or "", e["barcode"] or "",
                    e["value"], e["source"]])
    w.writerow([])
    w.writerow(["I alt", "", "", "", "", sum(e["value"] for e in est), datetime.now().strftime("%d-%m-%Y")])
    return Response("\ufeff" + buf.getvalue(), mimetype="text/csv",
                    headers={"Content-Disposition": "attachment; filename=samlingens_vaerdi.csv"})


# ---------- eksport af salgslisten (til salgsside / hjemmeside) ----------

SALE_COND = {"new": "Som ny", "good": "God stand", "used": "Brugt", "worn": "Slidt"}


def sale_rows():
    rows = db().execute("SELECT * FROM films WHERE for_sale = 1 AND COALESCE(status,'owned')='owned'"
                        " ORDER BY title COLLATE NOCASE").fetchall()
    out = []
    for r in rows:
        cover = r["poster"]
        if cover and cover.startswith("/covers/"):   # eget foto -> lægges ind i filen
            import base64
            path = os.path.join(DATA_DIR, "covers", cover.split("/covers/")[1].split("?")[0])
            try:
                with open(path, "rb") as fh:
                    ext = path.rsplit(".", 1)[-1].lower().replace("jpg", "jpeg")
                    cover = f"data:image/{ext};base64," + base64.b64encode(fh.read()).decode()
            except OSError:
                cover = None
        out.append({"title": r["title"], "original_title": r["original_title"], "year": r["year"],
                    "format": r["format"], "label": r["label"], "condition": SALE_COND.get(r["sale_condition"] or "good"),
                    "price": r["sale_price"], "note": r["notes"], "director": r["director"],
                    "cover": cover, "imdb": f"https://www.imdb.com/title/{r['imdb_id']}/" if r["imdb_id"] else None})
    return out


def sale_html(items, heading, contact):
    from html import escape as e
    cards = []
    for i in items:
        meta = " · ".join(x for x in [str(i["year"] or ""), i["format"] or "", i["label"] or ""] if x)
        cards.append(f"""<article class="card">
  {f'<img src="{e(i["cover"])}" alt="" loading="lazy">' if i["cover"] else '<div class="noimg">🎬</div>'}
  <div class="info">
    <h2>{e(i["title"])}</h2>
    <p class="meta">{e(meta)}</p>
    {f'<p class="meta">Instr.: {e(i["director"])}</p>' if i["director"] else ''}
    <p class="cond">{e(i["condition"] or "")}{(' · ' + e(i["note"])) if i["note"] else ''}</p>
    <p class="price">{int(i["price"]) if i["price"] is not None and float(i["price"]).is_integer() else (i["price"] or "")} kr</p>
  </div>
</article>""")
    total = sum(i["price"] or 0 for i in items)
    return f"""<!DOCTYPE html>
<html lang="da"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>{e(heading)}</title>
<style>
:root{{--bg:#111;--card:#1c1c1e;--txt:#f2f2f2;--mut:#9a9a9f;--acc:#e8b84a}}
*{{box-sizing:border-box}}body{{margin:0;font-family:-apple-system,system-ui,Segoe UI,Roboto,sans-serif;background:var(--bg);color:var(--txt)}}
header{{padding:28px 18px 8px;max-width:1100px;margin:auto}}h1{{margin:0 0 6px;font-size:28px}}
header p{{margin:4px 0;color:var(--mut)}}header .contact{{color:var(--acc);font-weight:600}}
input{{width:100%;margin:14px 0 4px;padding:12px;border-radius:10px;border:1px solid #333;background:#1c1c1e;color:var(--txt);font-size:16px}}
main{{max-width:1100px;margin:auto;padding:10px 18px 40px;display:grid;grid-template-columns:repeat(auto-fill,minmax(250px,1fr));gap:14px}}
.card{{background:var(--card);border-radius:14px;overflow:hidden;display:flex;gap:12px;padding:10px}}
.card img,.noimg{{width:84px;height:124px;object-fit:cover;border-radius:8px;flex:none;background:#2a2a2d;display:flex;align-items:center;justify-content:center;font-size:30px}}
.info{{min-width:0}}h2{{font-size:16px;margin:2px 0 4px}}.meta{{margin:2px 0;color:var(--mut);font-size:13px}}
.cond{{margin:6px 0 0;font-size:13px}}.price{{margin:8px 0 0;font-size:20px;font-weight:700;color:var(--acc)}}
footer{{text-align:center;color:var(--mut);font-size:12px;padding:0 0 30px}}
</style></head><body>
<header><h1>{e(heading)}</h1>
<p>{len(items)} film · samlet {int(total)} kr · opdateret {datetime.now().strftime("%d-%m-%Y")}</p>
{f'<p class="contact">{e(contact)}</p>' if contact else ''}
<input id="s" placeholder="Søg titel…" oninput="for(const c of document.querySelectorAll('.card'))c.style.display=c.textContent.toLowerCase().includes(this.value.toLowerCase())?'':'none'">
</header>
<main>
{chr(10).join(cards)}
</main>
<footer>Priser i danske kroner. Afhentning eller forsendelse efter aftale.</footer>
</body></html>"""


@app.get("/api/sale/export")
def sale_export():
    import csv
    import io
    fmt = request.args.get("fmt", "html")
    items = sale_rows()
    if fmt == "json":
        body = json.dumps({"updated": datetime.now().isoformat(timespec="seconds"), "films": items},
                          ensure_ascii=False, indent=2)
        return Response(body, mimetype="application/json",
                        headers={"Content-Disposition": "attachment; filename=film_til_salg.json"})
    if fmt == "csv":
        buf = io.StringIO()
        w = csv.writer(buf, delimiter=";")
        w.writerow(["Titel", "År", "Format", "Udgiver", "Stand", "Pris (kr)", "Note"])
        for i in items:
            w.writerow([i["title"], i["year"] or "", i["format"] or "", i["label"] or "", i["condition"] or "",
                        ("%g" % i["price"]).replace(".", ",") if i["price"] is not None else "", i["note"] or ""])
        return Response("﻿" + buf.getvalue(), mimetype="text/csv",
                        headers={"Content-Disposition": "attachment; filename=film_til_salg.csv"})
    heading = request.args.get("heading") or "Film til salg"
    contact = request.args.get("contact") or ""
    html = sale_html(items, heading, contact)
    if request.args.get("view") == "1":
        return Response(html, mimetype="text/html")
    return Response(html, mimetype="text/html",
                    headers={"Content-Disposition": "attachment; filename=film_til_salg.html"})


# ---------- udgivelsesradar + natlige eBay-priser ----------

WORKER_FILE = os.path.join(DATA_DIR, "worker.json")
WORKER_LOCK = os.path.join(DATA_DIR, "worker.lock")
BATCH = 250   # film pr. ugentlig kørsel (både priser og radar)


EBAY_MARKETS = ("EBAY_US", "EBAY_GB", "EBAY_DE")   # alle ser hele verdens annoncer; tre giver bedre dækning


def ebay_search(token, market, params):
    params = dict(params)
    params["filter"] = ",".join(x for x in (params.get("filter"), "deliveryCountry:DK") if x)
    req = urllib.request.Request(
        f"https://api.ebay.com/buy/browse/v1/item_summary/search?{urllib.parse.urlencode(params)}",
        headers={"Authorization": f"Bearer {token}", "X-EBAY-C-MARKETPLACE-ID": market, "Accept": "application/json",
                 "X-EBAY-C-ENDUSERCTX": "contextualLocation=country%3DDK"})
    with urllib.request.urlopen(req, timeout=12) as r:
        return json.loads(r.read()).get("itemSummaries") or []


def ebay_world(token, params):
    """Søger på eBay i hele verden (kun annoncer, der kan sendes til Danmark), uden dubletter."""
    seen, out = set(), []
    for m in EBAY_MARKETS:
        for it in ebay_search(token, m, params):
            key = it.get("legacyItemId") or it.get("itemId")
            if key in seen:
                continue
            seen.add(key)
            it["_country"] = ((it.get("itemLocation") or {}).get("country") or "").upper() or None
            out.append(it)
    return out


def country_summary(items):
    from collections import Counter
    c = Counter(i.get("_country") for i in items if i.get("_country"))
    return ", ".join(k for k, _ in c.most_common(3)) or None


def radar_check(conn, token, f):
    """Leder efter nye 4K-udgaver af en film, du kun har på DVD/Blu-ray."""
    name = f["original_title"] or f["title"]
    words = [w for w in re.findall(r"[a-z0-9]+", norm_words(name)) if len(w) > 2 and w not in ("the", "and")]
    if not words:
        return None
    items = sorted(ebay_world(token, {"q": f"{name} 4K UHD", "filter": "conditions:{NEW}", "limit": "25"}),
                   key=lambda i: float((i.get("price") or {}).get("value") or 1e9))
    if True:
        for it in items:
            t = norm_words(it.get("title", ""))
            if all(w in t for w in words[:4]) and re.search(r"\b(4k|uhd)\b", t) and "dvd" not in t.split():
                try:
                    price = round(to_dkk(float(it["price"]["value"]), it["price"]["currency"]))
                except Exception:  # noqa: BLE001
                    price = None
                return {"title": it.get("title"), "url": it.get("itemWebUrl"), "price": price,
                        "market": it.get("_country") or "?",
                        "found": datetime.now().strftime("%Y-%m-%d")}
    return None


def worker_run(force=False):
    import fcntl
    state = load_json(WORKER_FILE)
    if not force and state.get("last") and \
            (datetime.now() - datetime.fromisoformat(state["last"])).days < 6:
        return state   # kører højst én gang om ugen
    fh = open(WORKER_LOCK, "w")
    try:
        fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        fh.close()
        return state
    conn = sqlite3.connect(DB_PATH, timeout=30)
    conn.row_factory = sqlite3.Row
    res = {"last": datetime.now().isoformat(timespec="seconds"), "prices": 0, "radar": 0, "hits": [], "error": None}
    try:
        conf = ebay_conf()
        if not conf:
            res["error"] = "eBay er ikke sat op"
            return res
        token = ebay_token(conf)
        # 1) brugtpriser til værdiopgørelsen (ældste først)
        for f in conn.execute("SELECT * FROM films WHERE COALESCE(status,'owned')='owned' AND barcode IS NOT NULL"
                              " ORDER BY ebay_checked IS NOT NULL, ebay_checked LIMIT ?", [BATCH]).fetchall():
            gtin = f["barcode"].zfill(13) if len(f["barcode"]) in (12, 13) else f["barcode"]
            items = [i for i in ebay_world(token, {"gtin": gtin, "filter": "conditions:{USED}", "limit": "50"})
                     if i.get("price", {}).get("value")]
            prices = sorted(to_dkk(float(i["price"]["value"]), i["price"]["currency"]) for i in items)
            market = country_summary(items)
            upd = {"ebay_checked": datetime.now().isoformat(timespec="seconds"), "ebay_count": len(prices)}
            if prices:
                upd.update(ebay_price=round(prices[len(prices) // 2]), ebay_low=round(prices[0]),
                           ebay_high=round(prices[-1]), ebay_market=market)
            conn.execute(f"UPDATE films SET {', '.join(k + ' = ?' for k in upd)} WHERE id = ?",
                         list(upd.values()) + [f["id"]])
            conn.commit()
            res["prices"] += 1
            time.sleep(0.5)
        # 2) radar for opgraderingskandidater
        for f in conn.execute("SELECT * FROM films WHERE COALESCE(status,'owned')='owned'"
                              " AND COALESCE(format,'') NOT LIKE '%4K%' AND COALESCE(no_upgrade,0)=0"
                              " AND COALESCE(for_sale,0)=0 AND tmdb_id IS NOT NULL"
                              " ORDER BY radar_checked IS NOT NULL, radar_checked LIMIT ?", [BATCH]).fetchall():
            hit = radar_check(conn, token, f)
            conn.execute("UPDATE films SET radar_checked = ? WHERE id = ?",
                         [datetime.now().isoformat(timespec="seconds"), f["id"]])
            if hit and not f["radar_hit"] and not f["radar_dismissed"]:
                conn.execute("UPDATE films SET radar_hit = ? WHERE id = ?", [json.dumps(hit, ensure_ascii=False), f["id"]])
                res["hits"].append(f["title"])
            conn.commit()
            res["radar"] += 1
            time.sleep(0.5)
        if res["hits"]:
            notify("📡 Ny 4K-udgave fundet", ", ".join(res["hits"][:5]) + (" m.fl." if len(res["hits"]) > 5 else ""))
    except Exception as e:  # noqa: BLE001
        res["error"] = str(e)
    finally:
        conn.close()
        with open(WORKER_FILE, "w", encoding="utf-8") as f:
            json.dump(res, f, ensure_ascii=False)
        fh.close()
    return res


def worker_loop():
    """Én gang om ugen: mandag mellem kl. 9 og 15. Var NAS'en slukket om mandagen,
    tages kørslen næste dag mellem 9 og 15, hvor den er tændt."""
    time.sleep(120)
    while True:
        try:
            now = datetime.now()
            st = load_json(WORKER_FILE)
            days = (now - datetime.fromisoformat(st["last"])).days if st.get("last") else 999
            in_window = 9 <= now.hour < 15
            if in_window and ((now.weekday() == 0 and days >= 6) or days >= 7):
                worker_run()
        except Exception:  # noqa: BLE001
            pass
        time.sleep(1800)


@app.post("/api/worker/run")
def worker_now():
    threading.Thread(target=worker_run, kwargs={"force": True}, daemon=True).start()
    return jsonify({"ok": True})


@app.get("/api/radar")
def radar_list():
    rows = db().execute("SELECT * FROM films WHERE radar_hit IS NOT NULL AND radar_dismissed IS NULL"
                        " AND COALESCE(status,'owned')='owned' ORDER BY title COLLATE NOCASE").fetchall()
    out = []
    for r in rows:
        d = row_to_dict(r)
        d["radar"] = json.loads(r["radar_hit"])
        out.append(d)
    return jsonify(out)


@app.post("/api/films/<int:film_id>/radar")
def radar_action(film_id):
    d = request.get_json(force=True) or {}
    conn = db()
    if d.get("action") == "dismiss":      # forkert match / ikke interesseret
        conn.execute("UPDATE films SET radar_dismissed = ? WHERE id = ?", [datetime.now().strftime("%Y-%m-%d"), film_id])
    elif d.get("action") == "wish":       # læg 4K-udgaven på ønskelisten
        f = conn.execute("SELECT * FROM films WHERE id = ?", [film_id]).fetchone()
        keys = ["tmdb_id", "imdb_id", "title", "original_title", "year", "poster", "overview", "genres",
                "director", "actors", "runtime"]
        conn.execute(f"INSERT INTO films ({','.join(keys)}, format, status, priority, notes, added_at)"
                     f" VALUES ({','.join('?' * len(keys))}, '4K UHD', 'wish', 2, 'Opgradering fra radaren', ?)",
                     [f[k] for k in keys] + [datetime.now().isoformat(timespec="seconds")])
        conn.execute("UPDATE films SET radar_dismissed = ? WHERE id = ?", [datetime.now().strftime("%Y-%m-%d"), film_id])
    conn.commit()
    return jsonify({"ok": True})


# ---------- "hvad er du i humør til?" ----------

@app.post("/api/mood")
def mood():
    key = settings().get("anthropic_key")
    if not key:
        return jsonify({"error": "not_configured"}), 400
    d = request.get_json(force=True) or {}
    wish = (d.get("text") or "").strip()
    if not wish:
        return jsonify({"error": "Skriv hvad du er i humør til"}), 400
    conn = db()
    lines = []
    for f in conn.execute("SELECT id, title, original_title, year, genres, director, runtime, seen, format"
                          " FROM films WHERE COALESCE(status,'owned')='owned' AND COALESCE(for_sale,0)=0"):
        lines.append(f"{f['id']}|{f['title']}|{f['year'] or ''}|{f['genres'] or ''}|{f['director'] or ''}|"
                     f"{f['runtime'] or ''}|{'set' if f['seen'] else 'ikke set'}|{f['format'] or ''}")
    for b in conn.execute("SELECT f.id, f.title, group_concat(bi.title || ' (' || COALESCE(bi.year,'') || ')', '; ')"
                          " FROM box_items bi JOIN films f ON f.id = bi.box_id"
                          " WHERE COALESCE(f.status,'owned')='owned' GROUP BY f.id"):
        lines.append(f"{b[0]}|BOKS: {b[1]} – indeholder: {b[2]}")
    prompt = (
        "Du er en filmkyndig ven, der hjælper med at vælge en film fra en privat filmsamling.\n"
        "Samlingen (id|titel|år|genrer|instruktør|minutter|set/ikke set|format):\n" + "\n".join(lines) +
        f"\n\nØnske: {wish}\n\n"
        "Vælg de 3 film fra samlingen, der passer bedst. Vælg kun film fra listen. For en boks: nævn hvilken film i boksen.\n"
        'Svar KUN med JSON: {"picks":[{"id":123,"film":"titel","why":"1-2 sætninger på dansk"}]}')
    body = json.dumps({"model": "claude-haiku-5-5", "max_tokens": 600,
                       "messages": [{"role": "user", "content": prompt}]}).encode()
    req = urllib.request.Request("https://api.anthropic.com/v1/messages", data=body, headers={
        "x-api-key": key, "anthropic-version": "2023-06-01", "content-type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            text = json.loads(r.read())["content"][0]["text"]
        picks = json.loads(re.search(r"\{.*\}", text, re.S).group(0))["picks"]
    except Exception as e:  # noqa: BLE001
        return jsonify({"error": f"AI-fejl: {e}"}), 502
    out = []
    for p in picks[:3]:
        f = conn.execute("SELECT * FROM films WHERE id = ?", [p.get("id")]).fetchone()
        if f:
            out.append({"film": row_to_dict(f), "pick": p.get("film"), "why": p.get("why")})
    return jsonify({"picks": out})


@app.get("/api/export.csv")
def export_csv():
    import csv
    import io
    rows = db().execute("SELECT * FROM films ORDER BY status, title COLLATE NOCASE").fetchall()
    buf = io.StringIO()
    w = csv.writer(buf, delimiter=";")
    w.writerow(["id"] + FIELDS + ["added_at"])
    for r in rows:
        w.writerow([r["id"]] + [r[f] for f in FIELDS] + [r["added_at"]])
    return Response("﻿" + buf.getvalue(), mimetype="text/csv",
                    headers={"Content-Disposition": "attachment; filename=filmsamling.csv"})


# ---------- TMDB og stregkoder ----------

def http_json(url, headers=None, timeout=8):
    req = urllib.request.Request(url, headers={"Accept": "application/json",
                                               "User-Agent": "filmdatabase/1.0", **(headers or {})})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def tmdb(path, **params):
    if not TMDB_KEY:
        raise RuntimeError("TMDB_API_KEY er ikke sat")
    headers = {}
    # Lang "API Read Access Token" (v4) bruges som Bearer, kort v3-nøgle som parameter
    if len(TMDB_KEY) > 40:
        headers["Authorization"] = f"Bearer {TMDB_KEY}"
    else:
        params["api_key"] = TMDB_KEY
    params.setdefault("language", TMDB_LANG)
    url = f"https://api.themoviedb.org/3{path}?{urllib.parse.urlencode(params)}"
    return http_json(url, headers)


def poster_url(path, size="w342"):
    return f"https://image.tmdb.org/t/p/{size}{path}" if path else None


@app.get("/api/tmdb/search")
def tmdb_search():
    q = (request.args.get("q") or "").strip()
    if not q:
        return jsonify([])
    year = None
    m = re.search(r"\((\d{4})\)\s*$", q)
    if m:
        year, q = m.group(1), q[:m.start()].strip()
    try:
        params = {"query": q}
        if year:
            params["year"] = year
        res = tmdb("/search/movie", **params)
    except Exception as e:  # noqa: BLE001
        return jsonify({"error": str(e)}), 502
    out = []
    for r in res.get("results", [])[:12]:
        out.append({
            "tmdb_id": r.get("id"),
            "title": r.get("title"),
            "original_title": r.get("original_title"),
            "year": int(r["release_date"][:4]) if r.get("release_date") else None,
            "poster": poster_url(r.get("poster_path"), "w185"),
        })
    return jsonify(out)


@app.get("/api/tmdb/movie/<int:tmdb_id>")
def tmdb_movie(tmdb_id):
    try:
        return jsonify(tmdb_details(tmdb_id))
    except Exception as e:  # noqa: BLE001
        return jsonify({"error": str(e)}), 502


@app.post("/api/films/<int:film_id>/refresh")
def refresh_film(film_id):
    """Henter oplysningerne igen for SAMME film (kræver tmdb_id). Gætter aldrig ud fra titlen -
    uden tmdb_id vælger brugeren selv match via /api/tmdb/candidates + /apply."""
    conn = db()
    row = conn.execute("SELECT * FROM films WHERE id = ?", [film_id]).fetchone()
    if not row:
        return jsonify({"error": "Ikke fundet"}), 404
    if not row["tmdb_id"]:
        return jsonify({"error": "choose"}), 409
    return apply_match(conn, row, "movie", row["tmdb_id"], keep_title=True,
                       keep_cover=(row["poster"] or "").startswith("/covers/"))


@app.get("/api/tmdb/candidates")
def tmdb_candidates():
    """Mulige match til 'Opdater info': film og samlinger (bokse)."""
    q = (request.args.get("q") or "").strip()
    year = (request.args.get("year") or "").strip()
    if not q:
        return jsonify({"movies": [], "collections": []})
    try:
        params = {"query": q}
        movies = tmdb("/search/movie", **params).get("results") or []
        if year.isdigit():
            # film fra det rigtige år først
            movies.sort(key=lambda r: abs((year_of(r.get("release_date")) or 0) - int(year)))
        colls = tmdb("/search/collection", query=q).get("results") or []
    except Exception as e:  # noqa: BLE001
        return jsonify({"error": str(e)}), 502
    return jsonify({
        "movies": [{"kind": "movie", "id": r["id"], "title": r.get("title"), "original_title": r.get("original_title"),
                    "year": year_of(r.get("release_date")), "poster": poster_url(r.get("poster_path"), "w185"),
                    "overview": (r.get("overview") or "")[:160]} for r in movies[:10]],
        "collections": [{"kind": "collection", "id": r["id"], "title": r.get("name"),
                         "poster": poster_url(r.get("poster_path"), "w185"),
                         "overview": (r.get("overview") or "")[:160]} for r in colls[:5]],
    })


def apply_match(conn, row, kind, item_id, keep_title=True, keep_cover=False):
    try:
        if kind == "collection":
            c = tmdb(f"/collection/{int(item_id)}")
            d = {"poster": poster_url(c.get("poster_path")), "overview": c.get("overview") or None}
            if not keep_title:
                d["title"] = c.get("name")
            d["tmdb_id"] = None
        else:
            full = tmdb_details(int(item_id))
            keys = ["tmdb_id", "title", "original_title", "year", "poster", "overview",
                    "genres", "director", "actors", "runtime", "imdb_id"]
            d = {k: full.get(k) for k in keys}
            if keep_title:
                d.pop("title")
    except Exception as e:  # noqa: BLE001
        return jsonify({"error": str(e)}), 502
    if keep_cover:
        d.pop("poster", None)
    conn.execute(f"UPDATE films SET {', '.join(k + ' = ?' for k in d)} WHERE id = ?",
                 list(d.values()) + [row["id"]])
    conn.commit()
    return jsonify(row_to_dict(conn.execute("SELECT * FROM films WHERE id = ?", [row["id"]]).fetchone()))


@app.post("/api/films/<int:film_id>/apply")
def apply_film(film_id):
    d = request.get_json(force=True) or {}
    conn = db()
    row = conn.execute("SELECT * FROM films WHERE id = ?", [film_id]).fetchone()
    if not row or d.get("kind") not in ("movie", "collection") or not d.get("id"):
        return jsonify({"error": "Ugyldigt valg"}), 400
    return apply_match(conn, row, d["kind"], d["id"], keep_title=bool(d.get("keep_title", True)),
                       keep_cover=bool(d.get("keep_cover", False)))


# ---------- udgivere: specialudgivere, omdøb/sammenlæg, logoer ----------

def special_labels():
    s = settings()
    return s["special_labels"] if isinstance(s.get("special_labels"), list) else list(SPECIAL_LABELS)


def save_setting(key, value):
    s = settings()
    s[key] = value
    with open(SETTINGS_FILE, "w", encoding="utf-8") as f:
        json.dump(s, f, ensure_ascii=False)


@app.post("/api/labels/special")
def set_special():
    d = request.get_json(force=True) or {}
    name = (d.get("name") or "").strip()
    if not name:
        return jsonify({"error": "Navn mangler"}), 400
    lst = [x for x in special_labels() if x != name]
    if d.get("special"):
        lst.append(name)
    save_setting("special_labels", sorted(lst, key=str.lower))
    return meta()


@app.post("/api/labels/rename")
def rename_label():
    d = request.get_json(force=True) or {}
    old, new = (d.get("old") or "").strip(), (d.get("new") or "").strip()
    if not old or not new:
        return jsonify({"error": "Både gammelt og nyt navn skal udfyldes"}), 400
    conn = db()
    n = conn.execute("UPDATE films SET label = ? WHERE label = ?", [new, old]).rowcount
    conn.commit()
    lst = special_labels()
    if old in lst:
        lst = [x for x in lst if x != old] + ([new] if new not in lst else [])
        save_setting("special_labels", sorted(lst, key=str.lower))
    # flyt logoet med, hvis det nye navn ikke allerede har et
    logos = label_logos()
    if label_slug(old) in logos and label_slug(new) not in logos:
        for ext in LOGO_TYPES.values():
            src = os.path.join(LABEL_LOGO_DIR, f"{label_slug(old)}.{ext}")
            if os.path.exists(src):
                os.replace(src, os.path.join(LABEL_LOGO_DIR, f"{label_slug(new)}.{ext}"))
    resp = meta().get_json()
    resp["renamed"] = n
    return jsonify(resp)


# ---------- udgiver-logoer (brugeren uploader selv) ----------

LABEL_LOGO_DIR = os.path.join(DATA_DIR, "label-logos")
LOGO_TYPES = {"image/png": "png", "image/jpeg": "jpg", "image/webp": "webp"}


def label_slug(name):
    return re.sub(r"[^a-z0-9]+", "-", norm_words(name)).strip("-")[:60]


def label_logos():
    out = {}
    if os.path.isdir(LABEL_LOGO_DIR):
        for fn in os.listdir(LABEL_LOGO_DIR):
            slug, _, ext = fn.rpartition(".")
            if ext in LOGO_TYPES.values():
                out[slug] = f"/label-logos/{fn}?v={int(os.path.getmtime(os.path.join(LABEL_LOGO_DIR, fn)))}"
    return out


@app.get("/label-logos/<path:name>")
def label_logo_file(name):
    return send_from_directory(LABEL_LOGO_DIR, name, max_age=86400)


@app.post("/api/labels/logo")
def upload_label_logo():
    name = (request.args.get("name") or "").strip()
    ext = LOGO_TYPES.get(request.mimetype or "")
    if not name or not ext:
        return jsonify({"error": "Brug et PNG-, JPG- eller WebP-billede"}), 400
    data = request.get_data()
    if not data or len(data) > 1_000_000:
        return jsonify({"error": "Logoet er for stort (maks 1 MB)"}), 413
    os.makedirs(LABEL_LOGO_DIR, exist_ok=True)
    slug = label_slug(name)
    for old in LOGO_TYPES.values():
        try:
            os.remove(os.path.join(LABEL_LOGO_DIR, f"{slug}.{old}"))
        except OSError:
            pass
    with open(os.path.join(LABEL_LOGO_DIR, f"{slug}.{ext}"), "wb") as f:
        f.write(data)
    return jsonify({"logos": label_logos()})


@app.delete("/api/labels/logo")
def delete_label_logo():
    slug = label_slug(request.args.get("name") or "")
    for ext in LOGO_TYPES.values():
        try:
            os.remove(os.path.join(LABEL_LOGO_DIR, f"{slug}.{ext}"))
        except OSError:
            pass
    return jsonify({"logos": label_logos()})


# ---------- covers ----------

COVER_DIR = os.path.join(DATA_DIR, "covers")


@app.get("/covers/<path:name>")
def cover_file(name):
    return send_from_directory(COVER_DIR, name, max_age=86400)


@app.get("/api/films/<int:film_id>/posters")
def film_posters(film_id):
    """Covers fra TMDB til at vælge imellem (film eller samling)."""
    conn = db()
    row = conn.execute("SELECT * FROM films WHERE id = ?", [film_id]).fetchone()
    if not row:
        return jsonify({"error": "Ikke fundet"}), 404
    kind, item = request.args.get("kind"), request.args.get("id")
    if not item and row["tmdb_id"]:
        kind, item = "movie", row["tmdb_id"]
    if not item:   # en boks: find samlingen ud fra titlen
        try:
            res = tmdb("/search/collection", query=re.sub(r"[:\-–].*$", "", row["title"]).strip() or row["title"])
            res = res.get("results") or []
        except Exception:  # noqa: BLE001
            res = []
        if res:
            kind, item = "collection", res[0]["id"]
    out = []
    if item:
        try:
            imgs = tmdb(f"/{kind}/{int(item)}/images", include_image_language="da,en,null", language="")
            for p in sorted(imgs.get("posters", []), key=lambda x: -(x.get("vote_count") or 0))[:24]:
                out.append({"thumb": poster_url(p["file_path"], "w185"), "url": poster_url(p["file_path"], "w342"),
                            "lang": p.get("iso_639_1")})
        except Exception as e:  # noqa: BLE001
            return jsonify({"error": str(e)}), 502
    return jsonify({"posters": out, "kind": kind, "id": item})


@app.post("/api/films/<int:film_id>/cover")
def set_cover(film_id):
    """Eget billede (sendt som JPEG fra telefonen) eller et link: {"url": "..."}."""
    conn = db()
    if not conn.execute("SELECT 1 FROM films WHERE id = ?", [film_id]).fetchone():
        return jsonify({"error": "Ikke fundet"}), 404
    if request.mimetype and request.mimetype.startswith("image/"):
        data = request.get_data()
        if not data or len(data) > 3_000_000:
            return jsonify({"error": "Billedet er for stort (maks 3 MB)"}), 413
        os.makedirs(COVER_DIR, exist_ok=True)
        with open(os.path.join(COVER_DIR, f"{film_id}.jpg"), "wb") as f:
            f.write(data)
        url = f"/covers/{film_id}.jpg?v={int(time.time())}"
    else:
        url = ((request.get_json(force=True) or {}).get("url") or "").strip()
        if not re.match(r"^https?://", url):
            return jsonify({"error": "Linket skal starte med http:// eller https://"}), 400
    conn.execute("UPDATE films SET poster = ? WHERE id = ?", [url, film_id])
    conn.commit()
    return jsonify(row_to_dict(conn.execute("SELECT * FROM films WHERE id = ?", [film_id]).fetchone()))


# Titelregel: altid originaltitel - men engelsk titel når originalsproget er asiatisk
ASIAN_LANGS = {"ja", "zh", "cn", "ko", "th", "vi", "hi", "ta", "te", "ml", "kn", "bn", "mr", "pa", "gu",
               "ur", "id", "ms", "tl", "km", "lo", "my", "mn", "ne", "si", "bo"}


def preferred_title(kind, item_id, original, lang, fallback):
    if lang in ASIAN_LANGS:
        try:
            en = tmdb(f"/{kind}/{item_id}", language="en-US")
            return en.get("title" if kind == "movie" else "name") or fallback
        except Exception:  # noqa: BLE001
            return fallback
    return original or fallback


NON_LATIN = re.compile(r"[\u0400-\u04ff\u0590-\u06ff\u0e00-\u0e7f\u3040-\u30ff\u3400-\u9fff\uac00-\ud7af]")
_person_cache = {}


def latin_name(person):
    """Navn med latinske bogstaver (fx Kenji Misumi i stedet for 三隅研次), hvis TMDB kender et."""
    name = person.get("name") or ""
    if not NON_LATIN.search(name):
        return name
    pid = person.get("id")
    if pid not in _person_cache:
        alt = None
        try:
            p = tmdb(f"/person/{pid}", language="en-US")
            alt = next((a for a in p.get("also_known_as") or [] if a and not NON_LATIN.search(a)), None)
        except Exception:  # noqa: BLE001
            pass
        _person_cache[pid] = alt or name
    return _person_cache[pid]


def tmdb_details(tmdb_id):
    m = tmdb(f"/movie/{tmdb_id}", append_to_response="credits")
    if not m.get("overview"):   # ingen dansk beskrivelse - brug den engelske
        try:
            m["overview"] = tmdb(f"/movie/{tmdb_id}", language="en-US").get("overview")
        except Exception:  # noqa: BLE001
            pass
    m["title"] = preferred_title("movie", tmdb_id, m.get("original_title"), m.get("original_language"), m.get("title"))
    credits = m.get("credits", {})
    directors = [latin_name(c) for c in credits.get("crew", []) if c.get("job") == "Director"]
    actors = [latin_name(c) for c in credits.get("cast", [])[:10]]
    return {
        "imdb_id": m.get("imdb_id") or None,
        "tmdb_id": m.get("id"),
        "title": m.get("title"),
        "original_title": m.get("original_title"),
        "year": int(m["release_date"][:4]) if m.get("release_date") else None,
        "poster": poster_url(m.get("poster_path")),
        "overview": m.get("overview"),
        "genres": ", ".join(x["name"] for x in m.get("genres", [])),
        "director": ", ".join(directors),
        "actors": ", ".join(actors),
        "runtime": m.get("runtime"),
    }


FORMAT_WORDS = r"(blu[\s-]?ray|4k|uhd|ultra hd|dvd|steelbook|3d|digital|hd|collector'?s edition|" \
               r"special edition|widescreen|region \w+|\d+[\s-]?disc|import)"


def clean_product_title(t):
    t = re.sub(r"[\(\[][^\)\]]*[\)\]]", " ", t)          # fjern (Blu-ray) [DVD] osv.
    t = re.sub(FORMAT_WORDS, " ", t, flags=re.I)
    t = re.sub(r"\s*[-–:|+]\s*$", "", t.strip())
    return re.sub(r"\s{2,}", " ", t).strip(" -–:|+")


def upc_title(code):
    """Slår en stregkode op i upcitemdb (gratis, begrænset antal opslag pr. dag).
    Danske udgivelser findes ikke altid - så må titlen skrives i hånden."""
    try:
        res = http_json(f"https://api.upcitemdb.com/prod/trial/lookup?upc={code}", timeout=6)
        items = res.get("items") or []
        if items and items[0].get("title"):
            return clean_product_title(items[0]["title"])
    except Exception:  # noqa: BLE001
        pass
    return None


@app.get("/api/barcode/<code>")
def barcode_lookup(code):
    code = clean_barcode(code)
    owned = [row_to_dict(r) for r in db().execute(
        "SELECT * FROM films WHERE barcode = ?", [code]).fetchall()]
    return jsonify({"barcode": code, "owned": owned, "title": upc_title(code) if code else None})


# ---------- indhold i bokse ----------

@app.get("/api/films/<int:film_id>/items")
def box_items(film_id):
    rows = db().execute("SELECT * FROM box_items WHERE box_id = ? ORDER BY sort, year, title", [film_id]).fetchall()
    return jsonify([row_to_dict(r) for r in rows])


@app.post("/api/films/<int:film_id>/items")
def add_box_item(film_id):
    data = request.get_json(force=True) or {}
    item = {"title": (data.get("title") or "").strip(), "year": data.get("year")}
    if data.get("tmdb_id"):
        try:
            d = tmdb_details(int(data["tmdb_id"]))
            item = {k: d.get(k) for k in ITEM_TMDB_KEYS}
        except Exception as e:  # noqa: BLE001
            return jsonify({"error": str(e)}), 502
    if not item.get("title"):
        return jsonify({"error": "Titel mangler"}), 400
    conn = db()
    n = conn.execute("SELECT COALESCE(MAX(sort),0)+1 FROM box_items WHERE box_id = ?", [film_id]).fetchone()[0]
    keys = [k for k in item if item[k] is not None]
    conn.execute(f"INSERT INTO box_items (box_id, sort, {','.join(keys)}) VALUES (?, ?, {','.join('?' * len(keys))})",
                 [film_id, n] + [item[k] for k in keys])
    conn.commit()
    return box_items(film_id)


@app.put("/api/items/<int:item_id>")
def update_box_item(item_id):
    d = request.get_json(force=True) or {}
    conn = db()
    if "seen" in d:
        conn.execute("UPDATE box_items SET seen = ? WHERE id = ?", [1 if d["seen"] else 0, item_id])
        conn.commit()
    row = conn.execute("SELECT * FROM box_items WHERE id = ?", [item_id]).fetchone()
    return jsonify(row_to_dict(row)) if row else (jsonify({"error": "Ikke fundet"}), 404)


@app.post("/api/items/<int:item_id>/refresh")
def refresh_box_item(item_id):
    conn = db()
    row = conn.execute("SELECT * FROM box_items WHERE id = ?", [item_id]).fetchone()
    if not row or not row["tmdb_id"]:
        return jsonify({"error": "Filmen har ikke et TMDB-match"}), 400
    try:
        d = tmdb_details(row["tmdb_id"])
    except Exception as e:  # noqa: BLE001
        return jsonify({"error": str(e)}), 502
    keys = [k for k in ITEM_TMDB_KEYS if k != "tmdb_id"]
    conn.execute(f"UPDATE box_items SET {', '.join(k + ' = ?' for k in keys)} WHERE id = ?",
                 [d.get(k) for k in keys] + [item_id])
    conn.commit()
    return jsonify(row_to_dict(conn.execute("SELECT * FROM box_items WHERE id = ?", [item_id]).fetchone()))


@app.delete("/api/items/<int:item_id>")
def delete_box_item(item_id):
    conn = db()
    row = conn.execute("SELECT box_id FROM box_items WHERE id = ?", [item_id]).fetchone()
    conn.execute("DELETE FROM box_items WHERE id = ?", [item_id])
    conn.commit()
    return box_items(row["box_id"]) if row else jsonify([])


# ---------- opgraderingsliste ----------

@app.get("/api/upgrades")
def upgrades():
    """Ejede film uden 4K, hvor du ikke allerede har en 4K-udgave af samme film
    (heller ikke i en boks), og som ikke er markeret 'Ikke opgradér'."""
    conn = db()
    has4k_tmdb = {r[0] for r in conn.execute(
        "SELECT tmdb_id FROM films WHERE tmdb_id IS NOT NULL AND format LIKE '%4K%' AND COALESCE(status,'owned')='owned'"
        " UNION SELECT bi.tmdb_id FROM box_items bi JOIN films f ON f.id = bi.box_id"
        " WHERE bi.tmdb_id IS NOT NULL AND f.format LIKE '%4K%' AND COALESCE(f.status,'owned')='owned'")}
    only_dvd = request.args.get("only") == "dvd"
    hidden = request.args.get("hidden") == "1"
    rows = conn.execute(
        "SELECT * FROM films WHERE COALESCE(status,'owned')='owned' AND COALESCE(format,'') NOT LIKE '%4K%'"
        " AND COALESCE(no_upgrade,0) = ? AND COALESCE(for_sale,0) = 0 ORDER BY title COLLATE NOCASE",
        [1 if hidden else 0]).fetchall()
    out = []
    for r in rows:
        if r["tmdb_id"] and r["tmdb_id"] in has4k_tmdb:
            continue
        fm = r["format"] or ""
        if only_dvd and ("Blu-ray" in fm):
            continue
        out.append(row_to_dict(r))
    return jsonify(out)


# ---------- import fra My Movies ----------

IMPORT_FILE = os.path.join(DATA_DIR, "mymovies_import.csv")
IMPORT_LOCK = os.path.join(DATA_DIR, "import.lock")
IMPORT_STATUS = os.path.join(DATA_DIR, "import_status.json")
IMPORT = {"running": False, "done": 0, "total": 0, "matched": 0, "skipped": 0,
          "unmatched": [], "error": None, "finished": False}


def norm(t):
    t = unicodedata.normalize("NFKD", (t or "").lower())
    t = "".join(c for c in t if not unicodedata.combining(c))
    t = t.replace("&", "and")
    return re.sub(r"[^a-z0-9]", "", re.sub(r"^(the|a|an|den|det|de)\s+", "", t))


def year_of(d):
    return int(d[:4]) if d and d[:4].isdigit() else None


def tmdb_tv_details(tv_id):
    m = tmdb(f"/tv/{tv_id}", append_to_response="credits,external_ids")
    m["name"] = preferred_title("tv", tv_id, m.get("original_name"), m.get("original_language"), m.get("name"))
    return {
        "imdb_id": (m.get("external_ids") or {}).get("imdb_id") or None,
        "tmdb_id": None,  # tmdb_id bruges kun til film, så serier kan opdateres manuelt
        "title": m.get("name"),
        "original_title": m.get("original_name"),
        "year": year_of(m.get("first_air_date")),
        "poster": poster_url(m.get("poster_path")),
        "overview": m.get("overview"),
        "genres": ", ".join(x["name"] for x in m.get("genres", [])),
        "director": ", ".join(c["name"] for c in m.get("created_by", [])),
        "actors": ", ".join(c["name"] for c in (m.get("credits") or {}).get("cast", [])[:10]),
        "runtime": (m.get("episode_run_time") or [None])[0],
    }


def tmdb_match(title, year):
    """Finder et sikkert match. Returnerer detaljer eller None."""
    nt = norm(title)
    attempts = [{"query": title, "year": year}] if year else []
    attempts.append({"query": title})
    for params in attempts:
        res = tmdb("/search/movie", **{k: v for k, v in params.items() if v}).get("results") or []
        for r in res[:8]:
            ry = year_of(r.get("release_date"))
            same_title = nt in (norm(r.get("title")), norm(r.get("original_title")))
            close_year = bool(year and ry and abs(ry - year) <= 1)
            if (same_title and (close_year or not year)) or (close_year and params.get("year") and r is res[0]):
                return tmdb_details(r["id"])
    # Måske en tv-serie
    res = tmdb("/search/tv", query=title).get("results") or []
    for r in res[:5]:
        if nt in (norm(r.get("name")), norm(r.get("original_name"))):
            return tmdb_tv_details(r["id"])
    return None


def read_import_file():
    import csv
    with open(IMPORT_FILE, encoding="utf-8-sig", newline="") as f:
        return [r for r in csv.DictReader(f, delimiter=";") if (r.get("titel") or "").strip()]


def save_import_status():
    tmp = IMPORT_STATUS + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(IMPORT, f, ensure_ascii=False)
    os.replace(tmp, IMPORT_STATUS)


def load_import_status():
    try:
        with open(IMPORT_STATUS, encoding="utf-8") as f:
            return json.load(f)
    except Exception:  # noqa: BLE001
        return dict(IMPORT)


def run_import(rows, lock_fh):
    conn = sqlite3.connect(DB_PATH, timeout=30)
    conn.row_factory = sqlite3.Row
    try:
        for r in rows:
            title = r["titel"].strip()
            code = clean_barcode(r.get("stregkode")) or None
            year = int(r["aar"]) if (r.get("aar") or "").strip().isdigit() else None
            exists = conn.execute(
                "SELECT 1 FROM films WHERE (barcode = ? AND barcode IS NOT NULL) OR (barcode IS NULL AND ? IS NULL AND title = ?)",
                [code, code, title]).fetchone()
            if exists:
                IMPORT["skipped"] += 1
                IMPORT["done"] += 1
                if IMPORT["done"] % 25 == 0:
                    save_import_status()
                continue
            d = None
            if TMDB_KEY:
                try:
                    d = tmdb_match(title, year)
                except Exception as e:  # noqa: BLE001
                    IMPORT["error"] = f"TMDB-fejl ved '{title}': {e}"
                    time.sleep(2)
            film = {"title": title, "year": year, "genres": r.get("genrer") or None, "barcode": code,
                    "status": "owned", "format": None, "notes": None, "seen": 0}
            if d:
                film.update({k: v for k, v in d.items() if v})
                film["title"] = d.get("title") or title
                IMPORT["matched"] += 1
            else:
                IMPORT["unmatched"].append(title)
            keys = [k for k in FIELDS if k in film]
            conn.execute(f"INSERT INTO films ({','.join(keys)}, added_at) VALUES ({','.join('?' * len(keys))}, ?)",
                         [film[k] for k in keys] + [datetime.now().isoformat(timespec="seconds")])
            conn.commit()
            IMPORT["done"] += 1
            if IMPORT["done"] % 5 == 0:
                save_import_status()
            time.sleep(0.1)  # skån TMDB
    except Exception as e:  # noqa: BLE001
        IMPORT["error"] = str(e)
    finally:
        conn.close()
        IMPORT["running"] = False
        IMPORT["finished"] = True
        save_import_status()
        lock_fh.close()  # frigiver låsen


def try_lock():
    """Lås på tværs af processer, så importen aldrig kører to gange samtidig."""
    import fcntl
    fh = open(IMPORT_LOCK, "w")
    try:
        fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return fh
    except OSError:
        fh.close()
        return None


@app.get("/api/import/status")
def import_status():
    st = load_import_status()
    if st.get("running"):  # tjek at importen faktisk stadig kører (ikke efter en genstart)
        fh = try_lock()
        if fh:
            fh.close()
            st["running"] = False
    found = os.path.exists(IMPORT_FILE)
    count = len(read_import_file()) if found else 0
    return jsonify({**st, "file_found": found, "file_count": count, "tmdb": bool(TMDB_KEY)})


@app.post("/api/import/start")
def import_start():
    if not os.path.exists(IMPORT_FILE):
        return jsonify({"error": "Filen mymovies_import.csv ligger ikke i data-mappen"}), 404
    lock_fh = try_lock()
    if not lock_fh:
        return jsonify({"error": "Importen kører allerede"}), 409
    rows = read_import_file()
    IMPORT.update({"running": True, "done": 0, "total": len(rows), "matched": 0, "skipped": 0,
                   "unmatched": [], "error": None, "finished": False})
    save_import_status()
    threading.Thread(target=run_import, args=(rows, lock_fh), daemon=True).start()
    return jsonify({"ok": True, "total": len(rows)})


# ---------- webshop: salgsside på hjemmesiden, ordrer, mails ----------

SHOP_FILE = os.path.join(DATA_DIR, "shop.json")
SHOP_DEFAULTS = {
    "enabled": False, "open": True, "url": "https://bndr-project.netlify.app", "token": "",
    "heading": "Film til salg", "intro": "", "contact": "", "mobilepay": "",
    "pickup_text": "Afhentning efter aftale",
    "pickup_address": "", "pickup_info": "Jeg kontakter dig for at aftale et tidspunkt.",
    # DAO-priser (kr) pr. vægtgrænse i kg. Ret dem under ⚙️ → 🛒 Webshop.
    "shipping": {"shop": [[1, 29], [5, 49], [10, 69]], "home": [[1, 50], [5, 69], [10, 89]]},
    "pack_kg": 0.15, "send_days": "1–2 hverdage", "owner_email": "", "show_wishlist": True,
    "smtp": {"host": "", "port": 465, "user": "", "password": "", "from": "", "name": "BNDR Film"},
}
FORMAT_KG = {"DVD": 0.12, "Blu-ray": 0.13, "Blu-ray 3D": 0.15, "4K UHD": 0.17, "VHS": 0.25}
SHOP_LOCK = threading.Lock()
SHOP_STATE = {"last_sync": None, "last_poll": None, "error": None}
ORDER_TEXT = {"ny": "Afventer betaling", "meldt": "Kunden har meldt betaling", "betalt": "Betalt – skal sendes",
              "afsendt": "Sendt", "klar": "Klar til afhentning", "leveret": "Leveret", "annulleret": "Annulleret"}


def shop_conf():
    c = json.loads(json.dumps(SHOP_DEFAULTS))
    c.update(load_json(SHOP_FILE))
    c["smtp"] = {**SHOP_DEFAULTS["smtp"], **(c.get("smtp") or {})}
    return c


def shop_save(c):
    with open(SHOP_FILE, "w", encoding="utf-8") as f:
        json.dump(c, f, ensure_ascii=False, indent=2)
    try:
        os.chmod(SHOP_FILE, 0o600)
    except OSError:
        pass


def shop_call(path, method="GET", body=None):
    c = shop_conf()
    req = urllib.request.Request(c["url"].rstrip("/") + "/api/shop/" + path, method=method,
                                 data=json.dumps(body, ensure_ascii=False).encode() if body is not None else None,
                                 headers={"x-shop-token": c["token"], "content-type": "application/json",
                                          "user-agent": "filmdatabase-nas"})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return json.loads(r.read())
    except urllib.error.HTTPError as e:
        try:
            msg = json.loads(e.read()).get("error")
        except Exception:  # noqa: BLE001
            msg = None
        raise RuntimeError(msg or f"Hjemmesiden svarede {e.code}") from None


def film_weight(conn, r):
    fl = [x.strip() for x in (r["format"] or "").split(",") if x.strip()]
    one = max([FORMAT_KG.get(x, 0.13) for x in fl] or [0.13])
    n = conn.execute("SELECT COUNT(*) FROM box_items WHERE box_id = ?", [r["id"]]).fetchone()[0]
    return round(max(one, one * 0.8 * n) if n > 1 else one, 3)


def shop_sync():
    """Sender listen over film til salg + indstillinger til hjemmesiden."""
    c = shop_conf()
    if not c["enabled"] or not c["token"]:
        return None
    with SHOP_LOCK:
        conn = sqlite3.connect(DB_PATH, timeout=30)
        conn.row_factory = sqlite3.Row
        films = []
        for i in sale_rows_conn(conn):
            films.append(i)
        wishlist = wish_rows_conn(conn) if c.get("show_wishlist", True) else []
        conn.close()
        st = settings()
        body = {"films": films, "wishlist": wishlist, "settings": {
            k: c.get(k) for k in ("heading", "intro", "contact", "mobilepay", "pickup_text", "pickup_address", "pickup_info",
                                  "shipping", "pack_kg", "open", "show_wishlist")}}
        if st.get("ntfy_topic"):
            body["settings"]["ntfy_topic"] = st["ntfy_topic"]
        try:
            r = shop_call("sync", "PUT", body)
            SHOP_STATE.update(last_sync=datetime.now().isoformat(timespec="seconds"), error=None)
            return r
        except Exception as e:  # noqa: BLE001
            SHOP_STATE["error"] = f"Synkronisering: {e}"
            raise


def shop_sync_soon():
    threading.Thread(target=lambda: (time.sleep(2), _quiet(shop_sync)), daemon=True).start()


def _quiet(fn, *a):
    try:
        return fn(*a)
    except Exception:  # noqa: BLE001
        return None


def sale_rows_conn(conn):
    """Som sale_rows, men med egen forbindelse og vægt pr. film (til fragt)."""
    rows = conn.execute("SELECT * FROM films WHERE for_sale = 1 AND COALESCE(status,'owned')='owned'"
                        " ORDER BY title COLLATE NOCASE").fetchall()
    out = []
    for r in rows:
        cover = r["poster"]
        if cover and cover.startswith("/covers/"):
            import base64
            path = os.path.join(DATA_DIR, "covers", cover.split("/covers/")[1].split("?")[0])
            try:
                if os.path.getsize(path) <= 250_000:
                    with open(path, "rb") as fh:
                        ext = path.rsplit(".", 1)[-1].lower().replace("jpg", "jpeg")
                        cover = f"data:image/{ext};base64," + base64.b64encode(fh.read()).decode()
                else:
                    cover = None
            except OSError:
                cover = None
        out.append({"id": r["id"], "title": r["title"], "original_title": r["original_title"], "year": r["year"],
                    "format": r["format"], "label": r["label"],
                    "condition": SALE_COND.get(r["sale_condition"] or "good"), "price": r["sale_price"],
                    "note": r["notes"], "director": r["director"], "cover": cover, "weight": film_weight(conn, r)})
    return out


def order_link(o):
    return shop_conf()["url"].rstrip("/") + f"/salg/?ordre={o['no']}&k={o['key']}"


def order_mail(o, status):
    c = shop_conf()
    lines = "\n".join(f"  • {i['title']} ({i.get('format') or ''}) – {round(i['price'])} kr" for i in o["items"])
    ship = f"  • {o['shipping']['label']} – {round(o['shipping']['price'])} kr" if o["shipping"]["price"] else \
        f"  • {o['shipping']['label']}"
    summary = f"{lines}\n{ship}\n  I alt: {round(o['total'])} kr"
    link = order_link(o)
    name = (o["customer"].get("name") or "").split(" ")[0]
    sign = f"\n\nVenlig hilsen\n{c['smtp'].get('name') or 'BNDR Film'}" + (f"\n{c['contact']}" if c["contact"] else "")
    pickup = o["shipping"]["id"] == "pickup"
    where = (f"Adresse: {c['pickup_address']}\n" if c.get("pickup_address") else "") + \
        (f"{c['pickup_info']}\n" if c.get("pickup_info") else "")
    pay_here = f"Du betaler {round(o['total'])} kr ved afhentningen – med MobilePay" + \
        (f" til {c['mobilepay']}" if c.get("mobilepay") else "") + " eller kontant."
    if status == "ny" and pickup:
        subj = f"Tak for din bestilling – ordre {o['no']} (afhentning)"
        body = (f"Hej {name}\n\nTak for din bestilling! Filmene er reserveret til dig i en uge.\n\n{summary}\n\n"
                f"Afhentning:\n{where}\n{pay_here} Du skal ikke betale noget nu.\n\n"
                f"Følg din ordre her:\n{link}")
    elif status == "ny":
        subj = f"Tak for din bestilling – ordre {o['no']}"
        body = (f"Hej {name}\n\nTak for din bestilling! Filmene er reserveret til dig.\n\n{summary}\n\n"
                f"Sådan betaler du:\nSend {round(o['total'])} kr med MobilePay til {c['mobilepay'] or '(nummeret står på ordresiden)'}"
                f" og skriv \"Ordre {o['no']}\" i beskeden.\nBetal gerne inden for 3 døgn – ellers frigives filmene igen.\n\n"
                f"Følg din ordre her:\n{link}")
    elif status == "betalt":
        subj = f"Betaling modtaget – ordre {o['no']}"
        body = (f"Hej {name}\n\nTak – din betaling på {round(o['total'])} kr er modtaget.\n"
                + ("Jeg skriver til dig om et tidspunkt for afhentning." if o["shipping"]["id"] == "pickup"
                   else f"Pakken bliver sendt med DAO inden for {c['send_days']}, og du får en mail med pakkenummeret.")
                + f"\n\n{summary}\n\nFølg din ordre her:\n{link}")
    elif status == "afsendt":
        subj = f"Din pakke er på vej – ordre {o['no']}"
        body = (f"Hej {name}\n\nDin pakke er afleveret til DAO og er på vej.\n\n"
                + (f"Pakkenummer: {o['tracking']}\nFølg pakken: https://dao.as/find-din-pakke/ (indtast pakkenummeret)\n\n" if o.get("tracking") else "")
                + "Du får besked fra DAO, når pakken kan hentes eller bliver leveret.\n\n"
                f"{summary}\n\nDin ordreside:\n{link}")
    elif status == "klar":
        subj = f"Klar til afhentning – ordre {o['no']}"
        body = (f"Hej {name}\n\nDine film er pakket og klar til afhentning.\n\n{where}\n{pay_here}\n\n{summary}\n\n"
                f"Din ordreside:\n{link}")
    elif status == "leveret":
        subj = f"Tak for handlen – ordre {o['no']}"
        body = f"Hej {name}\n\nTak for handlen{' og tak fordi du kom forbi' if pickup else ''} – god fornøjelse med filmene! 🎬\n\nSe flere film til salg: {c['url'].rstrip('/')}/salg/"
    elif status == "annulleret":
        subj = f"Ordre {o['no']} er annulleret"
        body = (f"Hej {name}\n\nDin ordre {o['no']} er annulleret, og filmene er sat til salg igen. "
                f"Har du allerede betalt, så skriv – så sender jeg pengene retur med det samme.\n\n{summary}")
    else:
        return None
    return subj, body + sign


def send_mail(to, subject, body):
    import smtplib
    import ssl
    from email.message import EmailMessage
    from email.utils import formataddr, make_msgid
    s = shop_conf()["smtp"]
    if not (s["host"] and s["user"] and s["password"]):
        raise RuntimeError("Mail er ikke sat op (⚙️ → 🛒 Webshop)")
    msg = EmailMessage()
    sender = s.get("from") or s["user"]
    msg["From"] = formataddr((s.get("name") or "BNDR Film", sender))
    msg["To"] = to
    msg["Subject"] = subject
    msg["Reply-To"] = sender
    msg["Message-ID"] = make_msgid(domain=sender.split("@")[-1])
    msg.set_content(body)
    port = int(s.get("port") or 465)
    ctx = ssl.create_default_context()
    if port == 465:
        with smtplib.SMTP_SSL(s["host"], port, context=ctx, timeout=20) as m:
            m.login(s["user"], s["password"])
            m.send_message(msg)
    else:
        with smtplib.SMTP(s["host"], port, timeout=20) as m:
            m.starttls(context=ctx)
            m.login(s["user"], s["password"])
            m.send_message(msg)


def mail_order(conn, o, status):
    """Sender mail for en status én gang. Returnerer fejltekst eller None."""
    row = conn.execute("SELECT mailed FROM shop_orders WHERE no = ?", [o["no"]]).fetchone()
    mailed = json.loads(row["mailed"] or "[]") if row else []
    if status in mailed:
        return None
    m = order_mail(o, status)
    if not m or not o["customer"].get("email"):
        return None
    try:
        send_mail(o["customer"]["email"], *m)
    except Exception as e:  # noqa: BLE001
        return f"Mail kunne ikke sendes: {e}"
    mailed.append(status)
    conn.execute("UPDATE shop_orders SET mailed = ? WHERE no = ?", [json.dumps(mailed), o["no"]])
    conn.commit()
    return None


def dk_tz():
    try:
        from zoneinfo import ZoneInfo
        return ZoneInfo("Europe/Copenhagen")
    except Exception:  # noqa: BLE001
        return None


def owner_mail(conn, o, kind):
    """Mail til dig selv om en ny ordre eller meldt betaling - kun én gang pr. ordre og slags."""
    c = shop_conf()
    to = c.get("owner_email") or c["smtp"].get("from") or c["smtp"].get("user")
    if not to:
        return None
    key = "ejer_" + kind
    row = conn.execute("SELECT mailed FROM shop_orders WHERE no = ?", [o["no"]]).fetchone()
    mailed = json.loads(row["mailed"] or "[]") if row else []
    if key in mailed:
        return None
    cu = o["customer"]
    items = "\n".join(f"  • {i['title']} ({i.get('format') or ''}) – {round(i['price'])} kr" for i in o["items"])
    addr = "" if o["shipping"]["id"] == "pickup" else \
        f"\nAdresse: {cu.get('address', '')}, {cu.get('zip', '')} {cu.get('city', '')}"
    if kind == "ny" and o["shipping"]["id"] == "pickup":
        subj = f"🛒 Ny ordre {o['no']} til afhentning – {round(o['total'])} kr fra {cu.get('name', '')}"
        intro = "Der er kommet en ny ordre til afhentning. Filmene er reserveret i en uge, og kunden betaler ved afhentningen."
        todo = ("Næste skridt: Kontakt kunden og aftal et tidspunkt. Tryk 📍 Klar til afhentning i filmappen, når filmene er klar, "
                "og 🏁 Afhentet og betalt, når de er hentet.")
    elif kind == "ny":
        subj = f"🛒 Ny ordre {o['no']} – {round(o['total'])} kr fra {cu.get('name', '')}"
        intro = "Der er kommet en ny ordre på salgssiden. Filmene er reserveret."
        todo = ("Næste skridt: Tjek MobilePay for betaling med teksten \"Ordre " + o["no"] + "\", og tryk "
                "✅ Betaling modtaget under Lister → 💰 Salg → 📦 Ordrer i filmappen.")
    else:
        subj = f"💬 Ordre {o['no']} er meldt betalt – {round(o['total'])} kr"
        intro = f"{cu.get('name', '')} siger, at der er betalt {round(o['total'])} kr på MobilePay."
        todo = "Tjek MobilePay, og tryk ✅ Betaling modtaget i filmappen, når pengene er der."
    body = (f"{intro}\n\nOrdre {o['no']} · {datetime.fromisoformat(o['created'].replace('Z', '+00:00')).astimezone(dk_tz()).strftime('%d-%m-%Y %H:%M')}\n"
            f"{items}\n  • {o['shipping']['label']} – {round(o['shipping']['price'])} kr\n  I alt: {round(o['total'])} kr\n\n"
            f"Kunde: {cu.get('name', '')}\nMail: {cu.get('email', '')}\nTelefon: {cu.get('phone', '') or '-'}{addr}\n"
            + (f"Besked: {o['note']}\n" if o.get("note") else "")
            + f"\n{todo}\n\nKundens ordreside: {order_link(o)}")
    try:
        send_mail(to, subj, body)
    except Exception as e:  # noqa: BLE001
        return f"Mail til dig kunne ikke sendes: {e}"
    mailed.append(key)
    conn.execute("UPDATE shop_orders SET mailed = ? WHERE no = ?", [json.dumps(mailed), o["no"]])
    conn.commit()
    return None


def store_order(conn, o):
    conn.execute("INSERT INTO shop_orders (no, data, status, created, updated) VALUES (?, ?, ?, ?, ?)"
                 " ON CONFLICT(no) DO UPDATE SET data = excluded.data, status = excluded.status, updated = excluded.updated",
                 [o["no"], json.dumps(o, ensure_ascii=False), o["status"], o["created"], o.get("updated") or o["created"]])
    conn.commit()


def shop_poll():
    """Henter ordrer fra hjemmesiden og sender mails til kunderne."""
    c = shop_conf()
    if not c["enabled"] or not c["token"]:
        return
    r = shop_call("orders")
    conn = sqlite3.connect(DB_PATH, timeout=30)
    conn.row_factory = sqlite3.Row
    errors = []
    for o in r.get("orders", []):
        known = conn.execute("SELECT status FROM shop_orders WHERE no = ?", [o["no"]]).fetchone()
        store_order(conn, o)
        if not known:
            notify(f"Ny ordre {o['no']}", f"{round(o['total'])} kr · {len(o['items'])} film – se filmappen")
        for kind in ("ny", "meldt"):   # mail til dig selv
            if kind == "ny" or o["status"] == "meldt":
                e = owner_mail(conn, o, kind)
                if e:
                    errors.append(e)
        for st in ("ny", "annulleret"):   # mails for ting, der sker på hjemmesiden
            if st == o["status"] or (st == "ny" and o["status"] in ("ny", "meldt")):
                e = mail_order(conn, o, st)
                if e:
                    errors.append(e)
    errors += shop_poll_offers(conn)
    conn.close()
    SHOP_STATE.update(last_poll=datetime.now().isoformat(timespec="seconds"),
                      error=errors[0] if errors else None)


KEEP_DAYS = 183   # ordrer og tilbud slettes ca. 6 måneder efter sidste ændring (GDPR)


def shop_purge():
    """Sletter gamle ordrer og tilbud på NAS'en."""
    limit = (datetime.utcnow() - timedelta(days=KEEP_DAYS)).isoformat()
    conn = sqlite3.connect(DB_PATH, timeout=30)
    n = 0
    for table in ("shop_orders", "shop_offers"):
        for key, data in conn.execute(f"SELECT {'no' if table == 'shop_orders' else 'id'}, data FROM {table}").fetchall():
            try:
                o = json.loads(data)
            except Exception:  # noqa: BLE001
                continue
            if (o.get("updated") or o.get("created") or "9999") < limit:
                conn.execute(f"DELETE FROM {table} WHERE {'no' if table == 'shop_orders' else 'id'} = ?", [key])
                n += 1
    conn.commit()
    conn.close()
    return n


def shop_loop():
    time.sleep(30)
    n = 0
    while True:
        try:
            if shop_conf()["enabled"]:
                shop_poll()
                if n % 15 == 0:   # hele listen hvert 30. minut, ellers når noget ændres
                    shop_sync()
                if n % 360 == 0:   # cirka to gange i døgnet
                    shop_purge()
        except Exception as e:  # noqa: BLE001
            SHOP_STATE["error"] = str(e)
        n += 1
        time.sleep(120)


@app.get("/api/shop/settings")
def shop_get_settings():
    c = shop_conf()
    c["smtp"] = {**c["smtp"], "password": bool(c["smtp"].get("password"))}
    c["token"] = bool(c["token"])
    return jsonify({**c, "state": SHOP_STATE})


@app.post("/api/shop/settings")
def shop_set_settings():
    d = request.get_json(force=True) or {}
    c = shop_conf()
    for k in ("enabled", "open", "show_wishlist"):
        if k in d:
            c[k] = bool(d[k])
    for k in ("heading", "intro", "contact", "mobilepay", "pickup_text", "send_days", "owner_email", "pickup_address", "pickup_info"):
        if k in d:
            c[k] = str(d[k] or "").strip()[:300]
    if "shipping" in d:
        sh = {}
        for kind in ("shop", "home"):
            rows = []
            for kg, pr in (d["shipping"].get(kind) or []):
                try:
                    rows.append([float(kg), float(pr)])
                except (TypeError, ValueError):
                    pass
            sh[kind] = sorted(rows)
        c["shipping"] = sh
    if "smtp" in d:
        s = d["smtp"]
        for k in ("host", "user", "from", "name"):
            if k in s:
                c["smtp"][k] = str(s[k] or "").strip()
        if s.get("port"):
            c["smtp"]["port"] = int(s["port"])
        if s.get("password"):
            c["smtp"]["password"] = s["password"]
    shop_save(c)
    err = None
    if c["enabled"]:
        try:
            shop_sync()
        except Exception as e:  # noqa: BLE001
            err = str(e)
    out = shop_get_settings().get_json()
    out["sync_error"] = err
    return jsonify(out)


@app.post("/api/shop/rotate-key")
def shop_rotate_key():
    """Laver en ny hemmelig nøgle mellem NAS og hjemmeside. Hjemmesiden får kun aftrykket."""
    import hashlib
    import secrets
    new = secrets.token_urlsafe(32)
    try:
        shop_call("rotate", "POST", {"hash": hashlib.sha256(new.encode()).hexdigest()})
    except Exception as e:  # noqa: BLE001
        return jsonify({"error": f"Nøglen blev ikke skiftet: {e}"}), 502
    c = shop_conf()
    c["token"] = new
    shop_save(c)
    return jsonify({"ok": True})


@app.post("/api/shop/test-mail")
def shop_test_mail():
    s = shop_conf()["smtp"]
    to = (request.get_json(force=True) or {}).get("to") or s.get("from") or s.get("user")
    try:
        send_mail(to, "Test fra filmsamlingen", "Det virker! Mails til dine kunder bliver sendt herfra. 🎬")
    except Exception as e:  # noqa: BLE001
        return jsonify({"error": str(e)}), 400
    return jsonify({"ok": True, "to": to})


@app.post("/api/shop/sync")
def shop_sync_now():
    try:
        r = shop_sync() or {}
        shop_poll()
    except Exception as e:  # noqa: BLE001
        return jsonify({"error": str(e)}), 502
    return jsonify({"ok": True, "count": r.get("count", 0)})


@app.get("/api/shop/orders")
def shop_orders():
    if request.args.get("refresh") == "1":
        _quiet(shop_poll)
    rows = db().execute("SELECT data FROM shop_orders ORDER BY created DESC LIMIT 200").fetchall()
    orders = []
    for r in rows:
        o = json.loads(r["data"])
        o["link"] = order_link(o)
        o["status_text"] = ORDER_TEXT.get(o["status"], o["status"])
        orders.append(o)
    return jsonify({"orders": orders, "state": SHOP_STATE})


@app.post("/api/shop/orders/<no>/status")
def shop_order_status(no):
    d = request.get_json(force=True) or {}
    status = d.get("status")
    if status not in ORDER_TEXT:
        return jsonify({"error": "Ukendt status"}), 400
    body = {"no": no, "status": status}
    if "tracking" in d:
        body["tracking"] = re.sub(r"\s+", "", d.get("tracking") or "")
    try:
        o = shop_call("update", "POST", body)["order"]
    except Exception as e:  # noqa: BLE001
        return jsonify({"error": str(e)}), 502
    conn = db()
    store_order(conn, o)
    if status == "betalt" or (status == "leveret" and o["shipping"]["id"] == "pickup"):   # filmene er solgt
        today = datetime.now().strftime("%Y-%m-%d")
        for it in o["items"]:
            conn.execute("UPDATE films SET status='sold', for_sale=0, sold_price=?, sold_at=? WHERE id = ?",
                         [it["price"], today, it["id"]])
        conn.commit()
        shop_sync_soon()
    if status == "annulleret":   # hvis den var markeret solgt via ordren, sættes den til salg igen
        for it in o["items"]:
            conn.execute("UPDATE films SET status='owned', for_sale=1, sold_price=NULL, sold_at=NULL"
                         " WHERE id = ? AND status = 'sold'", [it["id"]])
        conn.commit()
        shop_sync_soon()
    err = mail_order(conn, o, status) if d.get("mail", True) else None
    o["link"] = order_link(o)
    o["status_text"] = ORDER_TEXT.get(o["status"], o["status"])
    return jsonify({"order": o, "mail_error": err})


# ---------- tilbud på film fra ønskelisten (fra salgssiden) ----------

def wish_rows_conn(conn):
    rows = conn.execute("SELECT * FROM films WHERE status = 'wish' ORDER BY title COLLATE NOCASE").fetchall()
    return [{"id": r["id"], "title": r["title"], "original_title": r["original_title"], "year": r["year"],
             "format": r["format"], "director": r["director"],
             "cover": r["poster"] if (r["poster"] or "").startswith("http") else None} for r in rows]


def offer_mail(o, status):
    c = shop_conf()
    name = (o["customer"].get("name") or "").split(" ")[0]
    sign = f"\n\nVenlig hilsen\n{c['smtp'].get('name') or 'BNDR Film'}" + (f"\n{c['contact']}" if c["contact"] else "")
    what = f"{o['wish']['title']}" + (f" ({o['wish']['year']})" if o["wish"].get("year") else "")
    if status == "ja":
        return (f"Ja tak – {o['wish']['title']} til {o['price']} kr",
                f"Hej {name}\n\nTak for dit tilbud på {what} til {o['price']} kr. Det siger jeg gerne ja til!\n\n"
                "Jeg skriver til dig hurtigst muligt, så vi kan aftale betaling og hvordan filmen kommer frem til mig." + sign)
    if status == "nej":
        return (f"Tak for dit tilbud – {o['wish']['title']}",
                f"Hej {name}\n\nTusind tak for dit tilbud på {what} til {o['price']} kr. "
                "Jeg siger desværre nej tak denne gang – enten har jeg fundet den andetsteds, eller også passer prisen eller udgaven ikke helt.\n\n"
                "Har du andre film fra listen, hører jeg gerne fra dig." + sign)
    return None


def shop_poll_offers(conn):
    errors = []
    try:
        offers = shop_call("offers").get("offers", [])
    except Exception as e:  # noqa: BLE001
        return [f"Tilbud: {e}"]
    for o in offers:
        known = conn.execute("SELECT mailed FROM shop_offers WHERE id = ?", [o["id"]]).fetchone()
        conn.execute("INSERT INTO shop_offers (id, data, status, created) VALUES (?, ?, ?, ?)"
                     " ON CONFLICT(id) DO UPDATE SET data = excluded.data, status = excluded.status",
                     [o["id"], json.dumps(o, ensure_ascii=False), o["status"], o["created"]])
        conn.commit()
        if not known:   # mail til dig selv om et nyt tilbud
            c = shop_conf()
            to = c.get("owner_email") or c["smtp"].get("from") or c["smtp"].get("user")
            if to and c["smtp"].get("host"):
                cu = o["customer"]
                try:
                    send_mail(to, f"💌 Tilbud: {o['wish']['title']} for {o['price']} kr",
                              f"{cu.get('name', '')} vil sælge dig {o['wish']['title']}"
                              + (f" ({o['wish']['year']})" if o["wish"].get("year") else "") + f" for {o['price']} kr.\n\n"
                              f"Stand: {o.get('condition') or '-'}\nUdgave: {o.get('edition') or '-'}\n"
                              + (f"Besked: {o['note']}\n" if o.get("note") else "")
                              + f"\nKunde: {cu.get('name', '')}\nMail: {cu.get('email', '')}\nTelefon: {cu.get('phone') or '-'}\n\n"
                              "Svar ja eller nej under Lister → ⭐ Ønsker i filmappen – så får kunden automatisk besked.")
                    conn.execute("UPDATE shop_offers SET mailed = ? WHERE id = ?", [json.dumps(["ejer"]), o["id"]])
                    conn.commit()
                except Exception as e:  # noqa: BLE001
                    errors.append(f"Mail om tilbud kunne ikke sendes: {e}")
    return errors


@app.get("/api/shop/offers")
def shop_offers():
    if request.args.get("refresh") == "1":
        _quiet(shop_poll)
    rows = db().execute("SELECT data FROM shop_offers ORDER BY created DESC LIMIT 200").fetchall()
    offers = [json.loads(r["data"]) for r in rows]
    if request.args.get("open") == "1":
        offers = [o for o in offers if o["status"] == "ny"]
    return jsonify({"offers": offers})


@app.post("/api/shop/offers/<oid>")
def shop_offer_answer(oid):
    d = request.get_json(force=True) or {}
    status = d.get("status")
    if status not in ("ja", "nej", "slet"):
        return jsonify({"error": "Ukendt svar"}), 400
    conn = db()
    row = conn.execute("SELECT data FROM shop_offers WHERE id = ?", [oid]).fetchone()
    if not row:
        return jsonify({"error": "Tilbuddet findes ikke"}), 404
    o = json.loads(row["data"])
    try:
        if status == "slet":
            shop_call("offer-update", "POST", {"id": oid, "delete": True})
            conn.execute("DELETE FROM shop_offers WHERE id = ?", [oid])
            conn.commit()
            return jsonify({"ok": True})
        o = shop_call("offer-update", "POST", {"id": oid, "status": status})["offer"]
    except Exception as e:  # noqa: BLE001
        return jsonify({"error": str(e)}), 502
    conn.execute("UPDATE shop_offers SET data = ?, status = ? WHERE id = ?", [json.dumps(o, ensure_ascii=False), status, oid])
    if status == "ja":   # filmen flyttes fra ønskelisten til Bestilt
        conn.execute("UPDATE films SET status = 'ordered', supplier = ?, price = ? WHERE id = ? AND status = 'wish'",
                     [f"Privat – {o['customer'].get('name', '')}", o["price"], o["wish"]["id"]])
    conn.commit()
    shop_sync_soon()
    err = None
    if d.get("mail", True):
        m = offer_mail(o, status)
        try:
            if m and o["customer"].get("email"):
                send_mail(o["customer"]["email"], *m)
        except Exception as e:  # noqa: BLE001
            err = f"Mail kunne ikke sendes: {e}"
    return jsonify({"offer": o, "mail_error": err})


def init_shop():
    conn = sqlite3.connect(DB_PATH, timeout=30)
    conn.execute("CREATE TABLE IF NOT EXISTS shop_orders (no TEXT PRIMARY KEY, data TEXT, status TEXT,"
                 " created TEXT, updated TEXT, mailed TEXT)")
    conn.execute("CREATE TABLE IF NOT EXISTS shop_offers (id TEXT PRIMARY KEY, data TEXT, status TEXT, created TEXT, mailed TEXT)")
    conn.commit()
    conn.close()


init_db()
threading.Thread(target=worker_loop, daemon=True).start()
init_shop()
threading.Thread(target=shop_loop, daemon=True).start()

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 8080)), debug=True)
