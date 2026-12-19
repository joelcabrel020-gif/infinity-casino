"""
🟢 ANIME GALAXY MANAGER — bot Telegram d'administration et de modération (français)
Fichier unique pour Vercel : api/webhook.py

Sommaire :
  1. Configuration et outils      6. Modération automatique (les règles)
  2. Base de données              7. Accueil, demandes d'adhésion, recrutement, tâches planifiées
  3. Client Telegram              8. Commandes (groupes)
  4. Graphisme (images de marque) 9. Panneau d'administration (privé) et saisies
  5. Espaces, droits, sanctions  10. Aiguillage des événements et point d'entrée Vercel
"""
import hashlib
import hmac
import io
import json
import math
import os
import random
import re
import threading
import time
import traceback
import unicodedata
import urllib.error
import urllib.request
from contextlib import contextmanager
from datetime import datetime, timedelta
from html import escape
from http.server import BaseHTTPRequestHandler
from urllib.parse import parse_qs, urlparse
from zoneinfo import ZoneInfo

import psycopg
from PIL import Image, ImageDraw, ImageFilter, ImageFont
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb


# ======================================================================
# 1. CONFIGURATION ET OUTILS
# ======================================================================

def _env_int(name):
    v = os.environ.get(name, "").strip()
    try:
        return int(v) if v else None
    except ValueError:
        return None


BOT_TOKEN = os.environ.get("BOT_TOKEN", "").strip()
WEBHOOK_SECRET = os.environ.get("WEBHOOK_SECRET", "").strip()
DATABASE_URL = os.environ.get("DATABASE_URL", "").strip()
CRON_SECRET = os.environ.get("CRON_SECRET", "").strip()
OWNER_ID = _env_int("ADMIN_ID")
# Comptes autorisés à AJOUTER le bot dans un groupe ou un canal (utile si le compte principal est restreint par Telegram).
# Ils n'ont aucun autre pouvoir : seul le propriétaire commande le bot.
ADDER_IDS = {int(x) for x in re.split(r"[,\s;]+", os.environ.get("ADDER_IDS", "")) if x.strip().lstrip("-").isdigit()}
TIMEZONE = os.environ.get("TIMEZONE", "Europe/Paris").strip() or "Europe/Paris"

BRAND = "🟢 <b>ANIME GALAXY MANAGER</b>"
LINE = "▰▰▰▰▰▰▰▰▰▰▰▰"

# Réglages par défaut de chaque espace (modifiables dans le panneau)
DEFAULTS = {
    # interrupteurs (chaque règle est indépendante)
    "antispam": True, "antiflood": True, "antilink": True, "antiinvite": True, "badwords": True,
    "mentions": True, "chars": True, "repeat": True, "newbie": True, "captcha": False,
    "clean_service": True, "welcome": True, "goodbye": False, "filters": True, "autowarn": True,
    "mods_telegram_admins": False,
    # valeurs
    "flood_msgs": 6, "flood_secs": 8, "flood_mute_min": 10,
    "repeat_max": 3, "mention_max": 5, "max_len": 1500, "max_run": 12, "max_emoji": 25,
    "newbie_hours": 24, "captcha_min": 3,
    "warn_limit": 3, "warn_action": "mute", "warn_action_min": 1440, "warn_expire_days": 30,
    "notice_ttl": 30, "welcome_ttl": 0, "welcome_image": True,
    "locked": False, "links": [], "join_auto": True, "invites": [], "pool_on": False, "pool_every": 1440,
    "recruit": {},
}

DEFAULT_WELCOME = (
    "💚 Bienvenue {nom} dans <b>{groupe}</b> !\n"
    "Ici on partage notre passion des animés : discute, recommande et propose tes coups de cœur.\n"
    "📜 Lis les règles avec le bouton ci-dessous."
)
DEFAULT_RULES = (
    "1️⃣ Respect de tous les membres.\n"
    "2️⃣ Pas de spam, de pub ni de liens non autorisés.\n"
    "3️⃣ Pas d'insultes ni de contenu choquant.\n"
    "4️⃣ Pas de flood : un message suffit.\n"
    "5️⃣ Utilise /suggest pour proposer un animé."
)
SPAM_PHRASES = [
    "gagner de l'argent", "argent facile", "investissement garanti", "forex", "signaux crypto", "crypto signal",
    "vente de comptes", "abonnes gratuits", "followers gratuits", "cliquez ici", "clique ici", "inscris toi maintenant",
    "promo exclusive", "contactez moi sur whatsapp", "contact whatsapp", "ecris moi en prive", "dm me", "earn money",
    "work from home", "bitcoin gratuit", "casino en ligne", "paris sportifs", "1xbet", "betwinner", "melbet",
    "onlyfans", "video 18+", "porn", "telegram premium gratuit", "code promo",
]

_tz = ZoneInfo(TIMEZONE)


def now_local():
    return datetime.now(_tz)


def fmt_dt(dt):
    return dt.astimezone(_tz).strftime("%d/%m/%Y %H:%M")


def uname(u):
    return escape((u.get("first_name") or u.get("username") or "Membre")[:40])


def mention(u):
    return '<a href="tg://user?id=%s">%s</a>' % (u["id"], uname(u))


def human_minutes(m):
    m = int(m)
    if m <= 0:
        return "définitif"
    if m < 60:
        return "%d min" % m
    if m < 1440:
        return "%d h" % (m // 60) if m % 60 == 0 else "%d h %02d" % (m // 60, m % 60)
    d = m // 1440
    return "%d j" % d if m % 1440 == 0 else "%d j %d h" % (d, (m % 1440) // 60)


_DUR_RE = re.compile(r"^(\d+)\s*(m|min|h|j|d|w|s)$", re.I)


def parse_duration(s):
    """'10m', '2h', '3j', '1w' -> minutes (None si invalide)."""
    m = _DUR_RE.match((s or "").strip())
    if not m:
        return None
    n, u = int(m.group(1)), m.group(2).lower()
    return n * {"m": 1, "min": 1, "h": 60, "j": 1440, "d": 1440, "w": 10080, "s": 1}[u] if u != "s" else max(1, n // 60)


def norm(text):
    """Minuscules sans accents, pour comparer les mots interdits."""
    t = unicodedata.normalize("NFKD", (text or "").lower())
    t = "".join(c for c in t if not unicodedata.combining(c))
    return t.translate(str.maketrans({"0": "o", "1": "i", "3": "e", "4": "a", "5": "s", "@": "a", "$": "s", "’": "'"}))


def short(text, n=60):
    text = (text or "").replace("\n", " ")
    return text if len(text) <= n else text[: n - 1] + "…"


# ======================================================================
# 2. BASE DE DONNÉES
# ======================================================================

_local = threading.local()


def db_connect():
    # prepare_threshold=None : compatible avec le "pooler" de Neon
    return psycopg.connect(DATABASE_URL, row_factory=dict_row, connect_timeout=10, prepare_threshold=None)


def _db_conn():
    """Réutilise la connexion tant que l'instance Vercel reste active (moins de calcul à chaque message)."""
    c = getattr(_local, "conn", None)
    if c is not None and c.closed:
        c = None
    if c is not None and time.time() - getattr(_local, "last", 0) > 5:
        try:
            c.execute("SELECT 1")
            c.commit()
        except Exception:
            try:
                c.close()
            except Exception:
                pass
            c = None
    if c is None:
        c = db_connect()
        _local.conn = c
    _local.last = time.time()
    return c


@contextmanager
def db_tx():
    """Une transaction : tout est validé à la fin, ou tout est annulé en cas d'erreur."""
    depth = getattr(_local, "depth", 0)
    conn = _db_conn()
    _local.depth = depth + 1
    try:
        yield conn
        if depth == 0:
            conn.commit()
    except Exception:
        try:
            conn.rollback()
        except Exception:
            _local.conn = None
        raise
    finally:
        _local.depth = depth
        _local.last = time.time()


def kv_get(conn, key, default=None):
    r = conn.execute("SELECT value FROM kv WHERE key=%s", (key,)).fetchone()
    return r["value"] if r else default


def kv_set(conn, key, value):
    conn.execute("INSERT INTO kv (key, value) VALUES (%s,%s) ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value",
                 (key, Jsonb(value)))


def log_action(conn, chat_id, actor_id, target_id, action, reason=None):
    conn.execute("INSERT INTO mod_log (chat_id, actor_id, target_id, action, reason) VALUES (%s,%s,%s,%s,%s)",
                 (chat_id, actor_id, target_id, action, (reason or "")[:300]))


# ======================================================================
# 3. CLIENT TELEGRAM
# ======================================================================

class TelegramError(Exception):
    def __init__(self, msg, code=None, retry=None):
        Exception.__init__(self, msg)
        self.code, self.retry = code, retry


def _post(url, data, headers, timeout):
    req = urllib.request.Request(url, data=data, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.load(r)
    except urllib.error.HTTPError as e:
        try:
            return json.loads(e.read() or b"{}")
        except ValueError:
            return {}


def tg_call(method, **params):
    url = "https://api.telegram.org/bot%s/%s" % (BOT_TOKEN, method)
    body = json.dumps(params).encode()
    for attempt in (1, 2):
        res = _post(url, body, {"Content-Type": "application/json"}, 15)
        if res.get("ok"):
            return res["result"]
        retry = (res.get("parameters") or {}).get("retry_after")
        if res.get("error_code") == 429 and retry and attempt == 1 and retry <= 4:
            time.sleep(retry + 0.2)
            continue
        raise TelegramError("%s: %s" % (method, res.get("description")), res.get("error_code"), retry)


def tg_upload(method, fields, files):
    boundary = "----galaxy" + os.urandom(8).hex()
    body = bytearray()
    for k, v in fields.items():
        body += ('--%s\r\nContent-Disposition: form-data; name="%s"\r\n\r\n%s\r\n' % (boundary, k, v)).encode()
    for name, (filename, data, ctype) in files.items():
        body += ('--%s\r\nContent-Disposition: form-data; name="%s"; filename="%s"\r\nContent-Type: %s\r\n\r\n'
                 % (boundary, name, filename, ctype)).encode()
        body += data + b"\r\n"
    body += ("--%s--\r\n" % boundary).encode()
    res = _post("https://api.telegram.org/bot%s/%s" % (BOT_TOKEN, method), bytes(body),
                {"Content-Type": "multipart/form-data; boundary=" + boundary}, 40)
    if not res.get("ok"):
        raise TelegramError("%s: %s" % (method, res.get("description")), res.get("error_code"))
    return res["result"]


def tg_send(chat_id, text, kb=None, reply_to=None, **extra):
    p = {"chat_id": chat_id, "text": text, "parse_mode": "HTML", "link_preview_options": {"is_disabled": True}}
    p.update(extra)
    if kb:
        p["reply_markup"] = kb
    if reply_to:
        p["reply_parameters"] = {"message_id": reply_to, "allow_sending_without_reply": True}
    try:
        return tg_call("sendMessage", **p)
    except TelegramError as e:
        if "parse entities" in str(e):          # texte saisi avec une balise HTML incorrecte
            p.pop("parse_mode")
            return tg_call("sendMessage", **p)
        raise


def tg_edit(chat_id, msg_id, text, kb=None):
    try:
        return tg_call("editMessageText", chat_id=chat_id, message_id=msg_id, text=text, parse_mode="HTML",
                       link_preview_options={"is_disabled": True}, reply_markup=kb or {"inline_keyboard": []})
    except TelegramError as e:
        s = str(e)
        if "not modified" in s:
            return None
        if "no text in the message" in s:
            return tg_call("editMessageCaption", chat_id=chat_id, message_id=msg_id, caption=text, parse_mode="HTML",
                           reply_markup=kb or {"inline_keyboard": []})
        raise


def tg_answer(cb_id, text=None, alert=False):
    try:
        p = {"callback_query_id": cb_id}
        if text:
            p["text"] = text[:190]
            p["show_alert"] = alert
        tg_call("answerCallbackQuery", **p)
    except TelegramError:
        pass


def tg_delete(chat_id, ids):
    """Supprime des messages (par paquets de 100). Retourne le nombre de messages visés.
    Lève une erreur si Telegram refuse faute de droits d'administrateur."""
    ids = sorted(set(int(i) for i in ids if i and int(i) > 0))
    rights_error = None
    for i in range(0, len(ids), 100):
        chunk = ids[i:i + 100]
        try:
            tg_call("deleteMessages", chat_id=chat_id, message_ids=chunk)
        except TelegramError:
            for mid in chunk:                      # secours : un par un
                try:
                    tg_call("deleteMessage", chat_id=chat_id, message_id=mid)
                except TelegramError as e:
                    if "right" in str(e).lower():
                        rights_error = e
    if rights_error:
        raise rights_error
    return len(ids)


def tg_send_photo(chat_id, photo, caption, kb=None, reply_to=None):
    if isinstance(photo, str):                      # identifiant de fichier déjà connu de Telegram
        p = {"chat_id": chat_id, "photo": photo, "caption": caption, "parse_mode": "HTML"}
        if kb:
            p["reply_markup"] = kb
        if reply_to:
            p["reply_parameters"] = {"message_id": reply_to, "allow_sending_without_reply": True}
        return tg_call("sendPhoto", **p)
    f = {"chat_id": str(chat_id), "caption": caption, "parse_mode": "HTML"}
    if kb:
        f["reply_markup"] = json.dumps(kb)
    if reply_to:
        f["reply_parameters"] = json.dumps({"message_id": reply_to, "allow_sending_without_reply": True})
    return tg_upload("sendPhoto", f, {"photo": ("galaxy.png", photo, "image/png")})


_me = {}


def tg_me():
    if "me" not in _me:
        try:
            _me["me"] = tg_call("getMe")
        except TelegramError:
            return {"id": 0, "username": ""}
    return _me["me"]


_member_cache = {}


def tg_member(chat_id, user_id, ttl=60):
    """Statut d'un membre (mis en cache une minute)."""
    k = (chat_id, user_id)
    hit = _member_cache.get(k)
    if hit and time.time() - hit[0] < ttl:
        return hit[1]
    try:
        m = tg_call("getChatMember", chat_id=chat_id, user_id=user_id)
    except TelegramError:
        m = None
    _member_cache[k] = (time.time(), m)
    return m


def btn(text, data=None, url=None):
    b = {"text": text}
    if url:
        b["url"] = url
    else:
        b["callback_data"] = data
    return b


def kbd(*rows):
    return {"inline_keyboard": [list(r) for r in rows if r]}


# ======================================================================
# 4. GRAPHISME : bannière galaxie (générée une seule fois puis réutilisée)
# ======================================================================

_FONTS = {}


def font(size):
    size = int(size)
    if size not in _FONTS:
        try:
            _FONTS[size] = ImageFont.load_default(size=size)
        except TypeError:
            _FONTS[size] = ImageFont.load_default()
    return _FONTS[size]


def gfx_text(d, xy, s, size, fill, spacing=0, bold=0):
    f = font(size)
    total = sum(d.textlength(ch, font=f) for ch in s) + spacing * (len(s) - 1)
    x = xy[0] - total / 2
    for ch in s:
        d.text((x, xy[1]), ch, font=f, fill=fill, anchor="lm", stroke_width=bold, stroke_fill=fill)
        x += d.textlength(ch, font=f) + spacing


GREEN = (48, 255, 120)
GREEN_D = (0, 110, 52)
GREEN_M = (24, 190, 90)


def _matrix_bg(W, H, seed=7, glow=(0.3, 0.5)):
    """Fond noir à pluie de chiffres verts, dégradé lumineux et points façon trame."""
    rnd = random.Random(seed)
    im = Image.new("RGB", (W, H), (2, 8, 5))
    g = Image.radial_gradient("L").resize((W, H))
    glow_img = Image.new("RGB", (W, H), (10, 70, 36))
    glow_mask = g.point(lambda v: max(0, 150 - v)).transform((W, H), Image.AFFINE, (1, 0, -W * (glow[0] - 0.5), 0, 1, -H * (glow[1] - 0.5)))
    im.paste(glow_img, (0, 0), glow_mask)
    im = im.convert("RGBA")
    layer = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    d = ImageDraw.Draw(layer)
    f = font(max(11, W // 70))
    step = max(13, W // 56)
    for x in range(0, W, step):
        y = rnd.randint(-H, H)
        n = rnd.randint(5, 16)
        for k in range(n):
            a = int(120 * (1 - k / n) ** 1.6)
            col = (190, 255, 210, a) if k == 0 else (30, 220, 100, a)
            d.text((x, y + k * step), rnd.choice("0123456789ABCDEF"), font=f, fill=col)
    im.alpha_composite(layer)
    dots = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    dd = ImageDraw.Draw(dots)
    for cx, cy in ((W, H), (0, H)):
        for i in range(0, 15):
            for j in range(0, 15):
                px = cx + (-1 if cx else 1) * i * 15
                py = cy - j * 15
                r = 6.0 * (1 - math.hypot(i, j) / 15)
                if r > 0.8:
                    dd.ellipse((px - r, py - r, px + r, py + r), fill=(40, 230, 110, 170))
    im.alpha_composite(dots)
    arcs = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    ad = ImageDraw.Draw(arcs)
    ad.arc((-W * 0.55, -H * 0.2, W * 0.35, H * 1.2), 270, 90, fill=(20, 170, 80, 200), width=max(10, W // 60))
    ad.arc((-W * 0.5, -H * 0.1, W * 0.3, H * 1.1), 270, 90, fill=(60, 255, 130, 140), width=max(3, W // 220))
    im.alpha_composite(arcs.filter(ImageFilter.GaussianBlur(1)))
    return im


def _neon(im, xy, s, size, fill=GREEN, spacing=0, bold=3, glow=True):
    if glow:
        gl = Image.new("RGBA", im.size, (0, 0, 0, 0))
        gfx_text(ImageDraw.Draw(gl), xy, s, size, (40, 255, 120, 255), spacing=spacing, bold=bold + 3)
        im.alpha_composite(gl.filter(ImageFilter.GaussianBlur(9)))
    d = ImageDraw.Draw(im)
    gfx_text(d, (xy[0] + 3, xy[1] + 5), s, size, (0, 60, 28, 255), spacing=spacing, bold=bold + 1)
    gfx_text(d, xy, s, size, fill, spacing=spacing, bold=bold)


def _ribbon(im, cx, cy, w, h, label, size):
    d = ImageDraw.Draw(im)
    d.rounded_rectangle((cx - w / 2, cy - h / 2, cx + w / 2, cy + h / 2), h // 2, fill=(4, 40, 20, 235), outline=GREEN, width=3)
    gfx_text(d, (cx, cy), label, size, (230, 255, 240, 255), spacing=4)


def _png(im):
    buf = io.BytesIO()
    im.convert("RGB").save(buf, "PNG", optimize=True)
    return buf.getvalue()


def brand_banner():
    """Bannière d'accueil (messages de bienvenue, menu du propriétaire)."""
    W, H = 1000, 460
    im = _matrix_bg(W, H, 11, (0.5, 0.45))
    _neon(im, (W / 2, 125), "ANIME", 104, spacing=10)
    _neon(im, (W / 2, 245), "GALAXY", 138, spacing=8)
    _ribbon(im, W / 2, 352, 560, 58, "COMMUNAUTE  ·  VF  ·  VOSTFR", 24)
    ImageDraw.Draw(im).rounded_rectangle((14, 14, W - 15, H - 15), 26, outline=(40, 230, 110, 200), width=3)
    return _png(im)


def recruit_banner():
    """Image de l'annonce de recrutement postée dans les canaux."""
    W, H = 1000, 560
    im = _matrix_bg(W, H, 23, (0.5, 0.5))
    _ribbon(im, W / 2, 70, 560, 60, "GROUPE OFFICIEL  ·  ANIME GALAXY", 24)
    _neon(im, (W / 2, 190), "REJOINS", 118, spacing=10)
    _neon(im, (W / 2, 320), "LA GALAXIE", 118, spacing=8)
    d = ImageDraw.Draw(im)
    gfx_text(d, (W / 2, 415), "DISCUTE  ·  PROPOSE  ·  PARTICIPE", 28, (200, 255, 220, 255), spacing=5)
    d.polygon([(W / 2 - 44, 462), (W / 2 + 44, 462), (W / 2, 520)], fill=GREEN, outline=GREEN_D)
    d.rounded_rectangle((14, 14, W - 15, H - 15), 26, outline=(40, 230, 110, 200), width=3)
    return _png(im)


def bot_avatar():
    """Photo de profil du bot (carré)."""
    S = 640
    im = _matrix_bg(S, S, 5, (0.5, 0.5))
    d = ImageDraw.Draw(im)
    d.ellipse((60, 60, S - 60, S - 60), fill=(2, 20, 10, 235), outline=GREEN, width=8)
    d.ellipse((84, 84, S - 84, S - 84), outline=GREEN_D, width=4)
    _neon(im, (S / 2, S / 2 - 30), "AG", 250, spacing=4, bold=4)
    _ribbon(im, S / 2, S / 2 + 175, 300, 50, "MANAGER", 26)
    return _png(im)


def bot_cover():
    """Image de description du bot (640 x 360, à régler avec BotFather)."""
    W, H = 640, 360
    im = _matrix_bg(W, H, 31, (0.5, 0.45))
    _neon(im, (W / 2, 95), "ANIME GALAXY", 78, spacing=4, bold=2)
    _neon(im, (W / 2, 178), "MANAGER", 66, spacing=12, bold=2)
    _ribbon(im, W / 2, 268, 430, 46, "MODERATION  ·  COMMUNAUTE", 20)
    ImageDraw.Draw(im).rounded_rectangle((10, 10, W - 11, H - 11), 18, outline=(40, 230, 110, 200), width=2)
    return _png(im)


_IMAGES = {"brand": brand_banner, "recruit": recruit_banner}


def send_image(chat_id, key, caption, kb=None, reply_to=None):
    """Envoie une image de la marque (générée une fois, puis identifiant de fichier réutilisé)."""
    fid = None
    try:
        with db_tx() as conn:
            fid = kv_get(conn, "img_" + key)
    except Exception:
        fid = None
    if fid:
        try:
            return tg_send_photo(chat_id, fid, caption, kb, reply_to)
        except TelegramError:
            pass
    try:
        m = tg_send_photo(chat_id, _IMAGES[key](), caption, kb, reply_to)
        try:
            with db_tx() as conn:
                kv_set(conn, "img_" + key, m["photo"][-1]["file_id"])
        except Exception:
            pass
        return m
    except Exception:
        return tg_send(chat_id, caption, kb, reply_to)


def send_banner(chat_id, caption, kb=None, reply_to=None):
    return send_image(chat_id, "brand", caption, kb, reply_to)


# ======================================================================
# 5. ESPACES, DROITS, SANCTIONS
# ======================================================================

_space_cache = {}
SPACE_TTL = 30


def _build_space(row, lists):
    st = dict(DEFAULTS)
    st.update(row["settings"] or {})
    lst = {"badword": set(), "whitelist": set(), "blacklist": set(), "filter": {}, "mod": set(), "pool": set()}
    for r in lists:
        k = r["kind"]
        if k == "filter":
            lst["filter"][r["value"]] = r["extra"] or ""
        elif k == "mod":
            lst["mod"].add(int(r["value"]))
        elif k in lst:
            lst[k].add(r["value"])
    return {"chat_id": row["chat_id"], "type": row["type"], "title": row["title"] or str(row["chat_id"]),
            "active": row["active"], "settings": st, "rules": row["rules"], "welcome": row["welcome"],
            "goodbye": row["goodbye"], "lists": lst, "added_by": row["added_by"]}


def space_get(chat_id, force=False):
    hit = _space_cache.get(chat_id)
    if hit and not force and time.time() - hit[0] < SPACE_TTL:
        return hit[1]
    with db_tx() as conn:
        row = conn.execute("SELECT * FROM spaces WHERE chat_id=%s", (chat_id,)).fetchone()
        sp = None
        if row:
            sp = _build_space(row, conn.execute("SELECT kind, value, extra FROM space_lists WHERE chat_id=%s",
                                                (chat_id,)).fetchall())
    _space_cache[chat_id] = (time.time(), sp)
    return sp


def space_forget(chat_id):
    _space_cache.pop(chat_id, None)


def space_register(chat, added_by):
    kind = "channel" if chat["type"] == "channel" else "group"
    with db_tx() as conn:
        conn.execute(
            """INSERT INTO spaces (chat_id, type, title, active, added_by) VALUES (%s,%s,%s,true,%s)
               ON CONFLICT (chat_id) DO UPDATE SET title = EXCLUDED.title, type = EXCLUDED.type, active = true""",
            (chat["id"], kind, chat.get("title") or str(chat["id"]), added_by))
        log_action(conn, chat["id"], added_by, None, "space_add", chat.get("title"))
    space_forget(chat["id"])


def space_deactivate(chat_id):
    with db_tx() as conn:
        conn.execute("UPDATE spaces SET active=false WHERE chat_id=%s", (chat_id,))
    space_forget(chat_id)


def space_set(chat_id, **changes):
    with db_tx() as conn:
        conn.execute("UPDATE spaces SET settings = settings || %s WHERE chat_id=%s", (Jsonb(changes), chat_id))
    space_forget(chat_id)


def space_text(chat_id, field, value):
    if field not in ("rules", "welcome", "goodbye"):
        return
    with db_tx() as conn:
        conn.execute("UPDATE spaces SET %s = %%s WHERE chat_id=%%s" % field, (value, chat_id))
    space_forget(chat_id)


def list_add(chat_id, kind, value, extra=None):
    with db_tx() as conn:
        conn.execute("INSERT INTO space_lists (chat_id, kind, value, extra) VALUES (%s,%s,%s,%s) "
                     "ON CONFLICT (chat_id, kind, value) DO UPDATE SET extra = EXCLUDED.extra",
                     (chat_id, kind, value, extra))
    space_forget(chat_id)


def list_del(chat_id, kind, value):
    with db_tx() as conn:
        n = conn.execute("DELETE FROM space_lists WHERE chat_id=%s AND kind=%s AND value=%s",
                         (chat_id, kind, value)).rowcount
    space_forget(chat_id)
    return n


def all_spaces():
    with db_tx() as conn:
        return conn.execute("SELECT chat_id, type, title, active FROM spaces ORDER BY type, title").fetchall()


def level(sp, user_id):
    """3 = propriétaire, 2 = modérateur autorisé, 1 = membre."""
    if OWNER_ID and user_id == OWNER_ID:
        return 3
    if user_id in sp["lists"]["mod"]:
        return 2
    if sp["settings"]["mods_telegram_admins"]:
        m = tg_member(sp["chat_id"], user_id)
        if m and m.get("status") in ("administrator", "creator"):
            return 2
    return 1


# ---------- cibles des commandes ----------

def find_user(msg, args):
    """Cible d'une commande : réponse à un message, mention, @pseudo ou identifiant. -> (user ou None, reste)."""
    reply = msg.get("reply_to_message")
    if reply and reply.get("from") and reply["from"].get("id") not in (777000, 1087968824):
        return reply["from"], args
    toks = (args or "").split()
    for ent in msg.get("entities") or []:
        if ent.get("type") == "text_mention" and ent.get("user"):
            rest = [t for t in toks if not t.startswith("@")]
            return ent["user"], " ".join(rest[1:] if rest and not rest[0].isdigit() else rest)
    if not toks:
        return None, ""
    t = toks[0]
    rest = " ".join(toks[1:])
    with db_tx() as conn:
        if t.lstrip("-").isdigit():
            r = conn.execute("SELECT user_id, username, first_name FROM activity WHERE user_id=%s ORDER BY last_seen DESC LIMIT 1",
                             (int(t),)).fetchone()
            if r:
                return {"id": r["user_id"], "username": r["username"], "first_name": r["first_name"] or t}, rest
            return {"id": int(t), "first_name": t}, rest
        if t.startswith("@"):
            r = conn.execute("SELECT user_id, username, first_name FROM activity WHERE lower(username)=lower(%s) "
                             "ORDER BY last_seen DESC LIMIT 1", (t[1:],)).fetchone()
            if r:
                return {"id": r["user_id"], "username": r["username"], "first_name": r["first_name"] or t}, rest
    return None, args


def protected(sp, uid):
    """Qui ne peut jamais être sanctionné par le bot."""
    return (OWNER_ID and uid == OWNER_ID) or uid == tg_me().get("id")


# ---------- exécution des sanctions ----------

ALL_PERMS = {"can_send_messages": True, "can_send_audios": True, "can_send_documents": True, "can_send_photos": True,
             "can_send_videos": True, "can_send_video_notes": True, "can_send_voice_notes": True,
             "can_send_polls": True, "can_send_other_messages": True, "can_add_web_page_previews": True,
             "can_invite_users": True}
NO_PERMS = {k: False for k in ALL_PERMS}


def friendly_error(e):
    s = str(e).lower()
    if "not enough rights" in s or "rights" in s and "need" in s or "have no rights" in s:
        return "Il me manque un droit d'administrateur (bannir, restreindre ou supprimer des messages)."
    if "administrator" in s or "owner" in s:
        return "Impossible : cette personne est administratrice du groupe."
    if "participant_id_invalid" in s or "user not found" in s:
        return "Membre introuvable."
    if "chat not found" in s or "kicked" in s or "bot was" in s:
        return "Je n'ai plus accès à ce groupe."
    return "Erreur Telegram : " + str(e)[:120]


def _until(minutes):
    return int(time.time() + minutes * 60) if minutes and minutes > 0 else 0


def san_mute(chat_id, uid, minutes=0):
    tg_call("restrictChatMember", chat_id=chat_id, user_id=uid, permissions=NO_PERMS, until_date=_until(minutes))


def san_unmute(chat_id, uid):
    tg_call("restrictChatMember", chat_id=chat_id, user_id=uid, permissions=ALL_PERMS, until_date=0)


def san_ban(chat_id, uid, minutes=0):
    tg_call("banChatMember", chat_id=chat_id, user_id=uid, until_date=_until(minutes))


def san_unban(chat_id, uid):
    tg_call("unbanChatMember", chat_id=chat_id, user_id=uid, only_if_banned=True)


def san_kick(chat_id, uid):
    tg_call("banChatMember", chat_id=chat_id, user_id=uid)
    tg_call("unbanChatMember", chat_id=chat_id, user_id=uid, only_if_banned=True)


def attempt(fn, *a, **kw):
    """Exécute une action Telegram. -> (True, None) ou (False, message lisible)."""
    try:
        fn(*a, **kw)
        return True, None
    except TelegramError as e:
        return False, friendly_error(e)


# ---------- avertissements ----------

def warn_count(conn, sp, uid):
    days = int(sp["settings"]["warn_expire_days"])
    if days > 0:
        r = conn.execute("SELECT count(*) AS n FROM warns WHERE chat_id=%s AND user_id=%s "
                         "AND created_at > now() - (%s * interval '1 day')", (sp["chat_id"], uid, days)).fetchone()
    else:
        r = conn.execute("SELECT count(*) AS n FROM warns WHERE chat_id=%s AND user_id=%s", (sp["chat_id"], uid)).fetchone()
    return r["n"]


def warn_add(sp, uid, by, reason):
    """Ajoute un avertissement ; applique la sanction si la limite est atteinte.
    -> (compte, limite, texte_sanction_ou_None)."""
    st = sp["settings"]
    limit = int(st["warn_limit"])
    with db_tx() as conn:
        conn.execute("INSERT INTO warns (chat_id, user_id, by_id, reason) VALUES (%s,%s,%s,%s)",
                     (sp["chat_id"], uid, by, (reason or "")[:200]))
        n = warn_count(conn, sp, uid)
        log_action(conn, sp["chat_id"], by, uid, "warn", "%s (%d/%d)" % (reason or "", n, limit))
    if n < limit or protected(sp, uid):
        return n, limit, None
    act, minutes = st["warn_action"], int(st["warn_action_min"])
    if act == "ban":
        ok, err = attempt(san_ban, sp["chat_id"], uid, 0)
        label = "banni définitivement"
    elif act == "kick":
        ok, err = attempt(san_kick, sp["chat_id"], uid)
        label = "expulsé"
    else:
        ok, err = attempt(san_mute, sp["chat_id"], uid, minutes)
        label = "rendu muet (%s)" % human_minutes(minutes)
    if not ok:
        return n, limit, "⚠️ Limite atteinte mais sanction impossible : " + err
    with db_tx() as conn:
        conn.execute("DELETE FROM warns WHERE chat_id=%s AND user_id=%s", (sp["chat_id"], uid))
        log_action(conn, sp["chat_id"], by, uid, "auto_" + act, "limite d'avertissements atteinte")
    return n, limit, "🚫 Limite d'avertissements atteinte : membre %s." % label


def notice(sp, chat_id, text, kb=None, ttl=None, reply_to=None):
    """Message court du bot dans le groupe, supprimé automatiquement après quelques secondes."""
    try:
        m = tg_send(chat_id, text, kb, reply_to)
    except TelegramError:
        return None
    ttl = int(sp["settings"]["notice_ttl"]) if ttl is None and sp else (ttl or 0)
    if ttl > 0:
        try:
            with db_tx() as conn:
                job_add(conn, "del", {"chat_id": chat_id, "ids": [m["message_id"]]}, in_seconds=ttl)
        except Exception:
            pass
    return m


# ---------- tâches planifiées ----------

def job_add(conn, kind, payload, in_seconds=0, at=None):
    if at is not None:
        conn.execute("INSERT INTO jobs (run_at, kind, payload) VALUES (%s,%s,%s)", (at, kind, Jsonb(payload)))
    else:
        conn.execute("INSERT INTO jobs (run_at, kind, payload) VALUES (now() + (%s * interval '1 second'),%s,%s)",
                     (int(in_seconds), kind, Jsonb(payload)))


# ---------- saisies guidées du propriétaire (panneau) ----------

def state_get(uid):
    with db_tx() as conn:
        r = conn.execute("SELECT kind, data FROM owner_state WHERE user_id=%s AND updated_at > now() - interval '30 minutes'",
                         (uid,)).fetchone()
    return (r["kind"], r["data"]) if r else (None, None)


def state_set(uid, kind, data=None):
    with db_tx() as conn:
        conn.execute("INSERT INTO owner_state (user_id, kind, data, updated_at) VALUES (%s,%s,%s,now()) "
                     "ON CONFLICT (user_id) DO UPDATE SET kind=EXCLUDED.kind, data=EXCLUDED.data, updated_at=now()",
                     (uid, kind, Jsonb(data or {})))


def state_clear(uid):
    with db_tx() as conn:
        conn.execute("DELETE FROM owner_state WHERE user_id=%s", (uid,))


# ======================================================================
# 6. MODÉRATION AUTOMATIQUE
# ======================================================================

URL_RE = re.compile(
    r"(?i)(?:https?://|www\.)[^\s<>\"']+|\b(?:[a-z0-9][a-z0-9-]{0,40}\.)+(?:com|net|org|io|me|co|tv|xyz|info|fr|ru|cc|ly|gg|"
    r"app|link|site|online|top|club|shop|to|sh|be|ws|cloud|live|store|vip|bet|win|pro|dev|ai|su|ink|click)\b(?:/[^\s<>\"']*)?")
TG_HOSTS = ("t.me", "telegram.me", "telegram.dog")
EMOJI_RE = re.compile("[\U0001F300-\U0001FAFF\u2600-\u27BF\u2B50\u2B06\u2764]")
RUN_RE = re.compile(r"(.)\1{%d,}")


def norm_link(u):
    u = (u or "").strip().lower()
    u = re.sub(r"^[a-z][a-z0-9+.-]*://", "", u)
    u = re.sub(r"^www\.", "", u)
    u = re.split(r"[?#]", u)[0].rstrip("/.,;:!)")
    return u


def extract_links(msg):
    """Liens d'un message (entités Telegram + détection des adresses écrites à la main)."""
    text = msg.get("text") or msg.get("caption") or ""
    ents = msg.get("entities") or msg.get("caption_entities") or []
    found = []
    for e in ents:
        if e.get("type") == "url":
            found.append(text.encode("utf-16-le")[e["offset"] * 2:(e["offset"] + e["length"]) * 2].decode("utf-16-le"))
        elif e.get("type") == "text_link" and e.get("url"):
            found.append(e["url"])
    for m in URL_RE.finditer(text):
        found.append(m.group(0))
    out, seen = [], set()
    for f in found:
        n = norm_link(f)
        if n and n not in seen and "." in n.split("/")[0]:
            seen.add(n)
            out.append(n)
    return out


def link_matches(link, entry):
    e = norm_link(entry)
    if not e:
        return False
    if "/" in e:
        return link == e or link.startswith(e + "/")
    host = link.split("/")[0]
    return host == e or host.endswith("." + e)


def is_tg_link(link):
    return link.split("/")[0] in TG_HOSTS


_bad_cache = {}


def bad_regex(words):
    key = tuple(sorted(words))
    if key not in _bad_cache:
        parts = []
        for w in key:
            w = norm(w).strip()
            if not w:
                continue
            parts.append(re.escape(w) if " " in w else r"(?<![a-z0-9])" + re.escape(w) + r"(?![a-z0-9])")
        _bad_cache[key] = re.compile("|".join(parts)) if parts else None
        if len(_bad_cache) > 50:
            _bad_cache.pop(next(iter(_bad_cache)))
    return _bad_cache[key]


_SPAM_NORM = [norm(p).replace("'", " ").replace("-", " ") for p in SPAM_PHRASES]


def msg_hash(msg, text):
    t = norm(text).strip()
    if len(t) >= 4:
        return hashlib.md5(t.encode()).hexdigest()[:12]
    for k in ("sticker", "animation", "video", "document", "voice", "audio"):
        if msg.get(k):
            return (msg[k].get("file_unique_id") or "")[:12] or None
    if msg.get("photo"):
        return (msg["photo"][-1].get("file_unique_id") or "")[:12] or None
    return None


def is_forwarded(msg):
    return bool(msg.get("forward_origin") or msg.get("forward_from") or msg.get("forward_from_chat") or msg.get("forward_date"))


RULE_INFO = {
    "antiinvite": ("🔗 invitation vers un autre groupe ou canal", True),
    "blacklist": ("🚫 lien interdit", True),
    "antilink": ("🔗 lien non autorisé", True),
    "badwords": ("🤬 mot interdit", True),
    "antispam": ("📢 publicité / spam", True),
    "mentions": ("📣 trop de mentions", True),
    "chars": ("🔠 caractères excessifs", False),
    "repeat": ("♻️ message répété", True),
    "antiflood": ("⚡ flood (trop de messages)", False),
    "newbie": ("🆕 nouveau membre : liens et transferts interdits au début", False),
}


def activity_touch(sp, user, h):
    st = sp["settings"]
    uname_ = user.get("username")
    r = db_exec_one(
        """WITH s AS (INSERT INTO stats_daily (chat_id, day, messages) VALUES (%(c)s, (now() AT TIME ZONE %(tz)s)::date, 1)
                      ON CONFLICT (chat_id, day) DO UPDATE SET messages = stats_daily.messages + 1)
           INSERT INTO activity (chat_id, user_id, win_start, win_count, last_hash, repeat_count, first_seen, last_seen, username, first_name)
           VALUES (%(c)s, %(u)s, now(), 1, %(h)s, 1, now(), now(), %(un)s, %(fn)s)
           ON CONFLICT (chat_id, user_id) DO UPDATE SET
             win_count = CASE WHEN activity.win_start < now() - (%(w)s * interval '1 second') THEN 1 ELSE activity.win_count + 1 END,
             win_start = CASE WHEN activity.win_start < now() - (%(w)s * interval '1 second') THEN now() ELSE activity.win_start END,
             repeat_count = CASE WHEN activity.last_hash IS NOT NULL AND activity.last_hash = EXCLUDED.last_hash
                                 THEN activity.repeat_count + 1 ELSE 1 END,
             last_hash = EXCLUDED.last_hash, last_seen = now(),
             username = EXCLUDED.username, first_name = EXCLUDED.first_name
           RETURNING win_count, repeat_count, EXTRACT(EPOCH FROM (now() - first_seen)) AS age_s""",
        {"c": sp["chat_id"], "u": user["id"], "h": h, "un": uname_, "fn": user.get("first_name"),
         "w": int(st["flood_secs"]), "tz": TIMEZONE})
    return r


def db_exec_one(sql, params):
    with db_tx() as conn:
        return conn.execute(sql, params).fetchone()


def check_rules(sp, msg, text, act):
    """Retourne (règle, détail) si le message enfreint une règle, sinon None."""
    st, lst = sp["settings"], sp["lists"]
    links = extract_links(msg)
    ntext = norm(text)
    tg_links = [l for l in links if is_tg_link(l)]
    other = [l for l in links if not is_tg_link(l)]
    allowed = lambda l: any(link_matches(l, w) for w in lst["whitelist"])
    # 1. invitations vers d'autres groupes ou canaux
    if st["antiinvite"]:
        bad = [l for l in tg_links if not allowed(l)]
        if bad:
            return "antiinvite", bad[0]
    # 2. liens interdits (liste noire) et liens non autorisés
    if st["antilink"]:
        for l in links:
            if any(link_matches(l, b) for b in lst["blacklist"]):
                return "blacklist", l
        bad = [l for l in other if not allowed(l)]
        if bad:
            return "antilink", bad[0]
    # 3. mots interdits
    if st["badwords"] and lst["badword"]:
        rx = bad_regex(lst["badword"])
        if rx:
            m = rx.search(ntext)
            if m:
                return "badwords", m.group(0)
    # 4. publicité / spam
    if st["antispam"]:
        nsp = ntext.replace("'", " ").replace("-", " ")
        for p in _SPAM_NORM:
            if p in nsp:
                return "antispam", p
        if len(links) >= 3:
            return "antispam", "trop de liens"
        if re.search(r"\+?\d[\d .-]{8,}\d", text) and re.search(r"whats?app|telegram|contact", ntext):
            return "antispam", "numéro de contact"
    # 5. mentions abusives
    if st["mentions"]:
        n = sum(1 for e in (msg.get("entities") or []) if e.get("type") in ("mention", "text_mention"))
        if n > int(st["mention_max"]):
            return "mentions", "%d mentions" % n
    # 6. caractères excessifs
    if st["chars"]:
        if len(text) > int(st["max_len"]):
            return "chars", "message trop long"
        run = int(st["max_run"])
        if run >= 3 and re.search(RUN_RE.pattern % (run - 1), text):
            return "chars", "caractère répété"
        if len(EMOJI_RE.findall(text)) > int(st["max_emoji"]):
            return "chars", "trop d'emojis"
        letters = [c for c in text if c.isalpha()]
        if len(letters) >= 25 and sum(1 for c in letters if c.isupper()) / len(letters) > 0.8:
            return "chars", "tout en majuscules"
    # 7. nouveaux membres : pas de liens ni de transferts au début
    hours = int(st["newbie_hours"])
    if st["newbie"] and hours > 0 and act and act["age_s"] < hours * 3600 and (links or is_forwarded(msg)):
        if not (links and all(allowed(l) for l in links) and not is_forwarded(msg)):
            return "newbie", "nouveau membre"
    # 8. messages répétés
    if st["repeat"] and act and act["repeat_count"] >= int(st["repeat_max"]):
        return "repeat", "%d fois" % act["repeat_count"]
    # 9. flood
    if st["antiflood"] and act and act["win_count"] > int(st["flood_msgs"]):
        return "antiflood", "%d messages / %d s" % (act["win_count"], int(st["flood_secs"]))
    return None


_last_notice = {}
_last_rights_alert = {}


def punish(sp, msg, rule, detail):
    chat_id, user, st = sp["chat_id"], msg["from"], sp["settings"]
    label, do_warn = RULE_INFO[rule]
    try:
        tg_delete(chat_id, [msg["message_id"]])
        deleted = True
    except Exception:  # noqa: BLE001
        deleted = False
    with db_tx() as conn:
        log_action(conn, chat_id, tg_me().get("id"), user["id"], "auto_" + rule, short(detail, 120))
        conn.execute("INSERT INTO stats_daily (chat_id, day, deleted) VALUES (%s, (now() AT TIME ZONE %s)::date, 1) "
                     "ON CONFLICT (chat_id, day) DO UPDATE SET deleted = stats_daily.deleted + 1", (chat_id, TIMEZONE))
    if not deleted and OWNER_ID and time.time() - _last_rights_alert.get(chat_id, 0) > 3600:
        _last_rights_alert[chat_id] = time.time()
        try:
            tg_send(OWNER_ID, "⚠️ Je ne peux pas supprimer de messages dans <b>%s</b>. Vérifie que je suis administrateur avec le droit "
                              "« Supprimer des messages »." % escape(sp["title"]))
        except TelegramError:
            pass
    text = None
    if rule == "antiflood":
        minutes = int(st["flood_mute_min"])
        if not protected(sp, user["id"]):
            ok, e2 = attempt(san_mute, chat_id, user["id"], minutes)
            if ok:
                with db_tx() as conn:
                    conn.execute("UPDATE activity SET win_count=0 WHERE chat_id=%s AND user_id=%s", (chat_id, user["id"]))
                    log_action(conn, chat_id, tg_me().get("id"), user["id"], "auto_mute", "flood %s" % human_minutes(minutes))
                text = "⚡ %s est rendu muet %s (flood)." % (mention(user), human_minutes(minutes))
    elif do_warn and st["autowarn"]:
        n, limit, sanction = warn_add(sp, user["id"], tg_me().get("id"), label)
        text = "⚠️ %s : message supprimé (%s)\nAvertissement <b>%d/%d</b>" % (mention(user), label, n, limit)
        if sanction:
            text += "\n" + sanction
    else:
        text = "🧹 %s : message supprimé (%s)." % (mention(user), label)
    if text and time.time() - _last_notice.get((chat_id, user["id"]), 0) > 8:
        _last_notice[(chat_id, user["id"])] = time.time()
        notice(sp, chat_id, text)


_filter_last = {}


def run_filters(sp, msg, text):
    if not sp["settings"]["filters"] or not sp["lists"]["filter"]:
        return
    nt = norm(text)
    for key, reply in sp["lists"]["filter"].items():
        k = norm(key).strip()
        if not k:
            continue
        hit = (k in nt) if " " in k else re.search(r"(?<![a-z0-9])" + re.escape(k) + r"(?![a-z0-9])", nt)
        if hit and time.time() - _filter_last.get((sp["chat_id"], k), 0) > 20:
            _filter_last[(sp["chat_id"], k)] = time.time()
            try:
                tg_send(sp["chat_id"], reply, reply_to=msg["message_id"])
            except TelegramError:
                pass
            return


def moderate(sp, msg, edited=False):
    """Examine un message ordinaire d'un membre dans un groupe."""
    user = msg["from"]
    text = msg.get("text") or msg.get("caption") or ""
    if user.get("is_bot"):
        return
    act = None if edited else activity_touch(sp, user, msg_hash(msg, text))
    hit = check_rules(sp, msg, text, act)
    if hit:
        punish(sp, msg, hit[0], hit[1])
    elif text:
        run_filters(sp, msg, text)


# ======================================================================
# 7. ACCUEIL, VÉRIFICATION ANTI-ROBOT, TÂCHES PLANIFIÉES
# ======================================================================

def welcome_buttons(sp):
    rows = [[btn("📜 Règles", "ru:%d" % sp["chat_id"])]]
    links = sp["settings"].get("links") or []
    row = []
    for l in links:
        row.append(btn(l["t"][:30], url=l["u"]))
        if len(row) == 2:
            rows.append(row)
            row = []
    if row:
        rows.append(row)
    return kbd(*rows)


def fill(text, sp, user):
    return (text.replace("{nom}", mention(user)).replace("{groupe}", escape(sp["title"]))
            .replace("{id}", str(user["id"])).replace("{prenom}", uname(user)))


def send_welcome(sp, user):
    text = fill(sp["welcome"] or DEFAULT_WELCOME, sp, user)
    kb = welcome_buttons(sp)
    try:
        if sp["settings"]["welcome_image"]:
            m = send_banner(sp["chat_id"], text, kb)
        else:
            m = tg_send(sp["chat_id"], text, kb)
    except TelegramError:
        return
    ttl = int(sp["settings"]["welcome_ttl"])
    if ttl > 0 and m:
        with db_tx() as conn:
            job_add(conn, "del", {"chat_id": sp["chat_id"], "ids": [m["message_id"]]}, in_seconds=ttl)


def suspicious_name(user):
    name = "%s %s" % (user.get("first_name") or "", user.get("last_name") or "")
    n = norm(name)
    return bool(URL_RE.search(name) or "t.me/" in n or "telegram.me" in n or any(p in n.replace("'", " ") for p in _SPAM_NORM))


def on_join(sp, user, source=None):
    st = sp["settings"]
    if user.get("is_bot") or sp["type"] != "group":
        return
    captcha = bool(st["captcha"])
    with db_tx() as conn:
        ins = conn.execute("INSERT INTO members (chat_id, user_id, verified, source) VALUES (%s,%s,%s,"
                           "COALESCE((SELECT source FROM join_requests WHERE chat_id=%s AND user_id=%s AND status='approved'), %s)) "
                           "ON CONFLICT DO NOTHING RETURNING user_id",
                           (sp["chat_id"], user["id"], not captcha, sp["chat_id"], user["id"], source or "direct")).fetchone()
        if not ins:
            return
        conn.execute("INSERT INTO activity (chat_id, user_id, first_seen, last_seen, username, first_name) "
                     "VALUES (%s,%s,now(),now(),%s,%s) ON CONFLICT (chat_id, user_id) DO UPDATE SET first_seen=now(), "
                     "last_seen=now(), username=EXCLUDED.username, first_name=EXCLUDED.first_name",
                     (sp["chat_id"], user["id"], user.get("username"), user.get("first_name")))
    if st["antispam"] and suspicious_name(user) and not protected(sp, user["id"]):
        ok, _e = attempt(san_kick, sp["chat_id"], user["id"])
        with db_tx() as conn:
            log_action(conn, sp["chat_id"], tg_me().get("id"), user["id"], "auto_kick", "nom suspect (publicité)")
            conn.execute("DELETE FROM members WHERE chat_id=%s AND user_id=%s", (sp["chat_id"], user["id"]))
        return
    if captcha:
        ok, _e = attempt(san_mute, sp["chat_id"], user["id"], 0)
        minutes = int(st["captcha_min"])
        try:
            m = tg_send(sp["chat_id"], "🛡️ %s, bienvenue ! Appuie sur le bouton dans les <b>%d min</b> pour prouver que tu n'es pas un robot."
                        % (mention(user), minutes),
                        kbd([btn("✅ Je ne suis pas un robot", "cap:%d:%d" % (sp["chat_id"], user["id"]))]))
        except TelegramError:
            return
        with db_tx() as conn:
            job_add(conn, "cap", {"chat_id": sp["chat_id"], "user_id": user["id"], "msg": m["message_id"]},
                    in_seconds=minutes * 60)
        return
    if st["welcome"]:
        send_welcome(sp, user)


def on_leave(sp, user):
    with db_tx() as conn:
        tracked = conn.execute("DELETE FROM members WHERE chat_id=%s AND user_id=%s RETURNING user_id", (sp["chat_id"], user["id"])).fetchone()
    if tracked and sp["settings"]["goodbye"] and not user.get("is_bot") and sp["type"] == "group":
        text = fill(sp["goodbye"] or "👋 {prenom} a quitté la galaxie.", sp, user)
        notice(sp, sp["chat_id"], text, ttl=int(sp["settings"]["welcome_ttl"]) or 60)


# ---------- demandes d'adhésion (groupes privés) ----------

def on_join_request(ev):
    chat, user = ev["chat"], ev["from"]
    sp = space_get(chat["id"])
    if not sp or not sp["active"] or sp["type"] != "group" or not sp["settings"]["join_auto"]:
        return
    src = (ev.get("invite_link") or {}).get("name") or "autre"
    uid = user["id"]
    with db_tx() as conn:
        conn.execute("INSERT INTO join_requests (chat_id, user_id, source, status) VALUES (%s,%s,%s,'pending') "
                     "ON CONFLICT (chat_id, user_id) DO UPDATE SET source=EXCLUDED.source, status='pending', created_at=now()",
                     (chat["id"], uid, src))

    def decide(status, approve, why):
        with db_tx() as conn:
            conn.execute("UPDATE join_requests SET status=%s WHERE chat_id=%s AND user_id=%s", (status, chat["id"], uid))
            log_action(conn, chat["id"], tg_me().get("id"), uid, "join_" + status, "%s · %s" % (src, why))
        attempt(tg_call, "approveChatJoinRequest" if approve else "declineChatJoinRequest", chat_id=chat["id"], user_id=uid)

    if user.get("is_bot") or (sp["settings"]["antispam"] and suspicious_name(user)):
        return decide("declined", False, "profil suspect")
    if level(sp, uid) >= 2:
        return decide("approved", True, "équipe")
    rules = sp["rules"] or DEFAULT_RULES
    text = ("🟢 <b>%s</b>\n%s\nSalut %s ! Avant d'entrer, lis les règles de la communauté :\n\n%s\n\n"
            "👇 Appuie sur le bouton pour confirmer : tu es accepté tout de suite." % (escape(sp["title"]), LINE, uname(user), rules[:1500]))
    dm = ev.get("user_chat_id") or uid
    try:
        m = tg_send(dm, text, kbd([btn("✅ J'accepte les règles et je rejoins", "jr:%d:%d" % (chat["id"], uid))]))
    except TelegramError:
        return decide("approved", True, "message privé impossible")
    with db_tx() as conn:
        job_add(conn, "jr", {"chat_id": chat["id"], "user_id": uid, "dm": dm, "msg": m["message_id"]}, in_seconds=15 * 60)


def cb_joinreq(cb, chat_id, uid):
    if cb["from"]["id"] != uid:
        return tg_answer(cb["id"], "Ce bouton n'est pas pour toi 🙂")
    sp = space_get(chat_id)
    with db_tx() as conn:
        r = conn.execute("UPDATE join_requests SET status='approved' WHERE chat_id=%s AND user_id=%s AND status='pending' RETURNING source",
                         (chat_id, uid)).fetchone()
        if r:
            log_action(conn, chat_id, uid, uid, "join_approved", r["source"])
    if not r:
        tg_answer(cb["id"], "Cette demande a expiré. Refais une demande depuis le lien.", True)
        return
    ok, err = attempt(tg_call, "approveChatJoinRequest", chat_id=chat_id, user_id=uid)
    if not ok:
        with db_tx() as conn:
            conn.execute("UPDATE join_requests SET status='pending' WHERE chat_id=%s AND user_id=%s", (chat_id, uid))
        return tg_answer(cb["id"], err, True)
    tg_answer(cb["id"], "✅ Bienvenue !")
    try:
        tg_edit(cb["message"]["chat"]["id"], cb["message"]["message_id"],
                "✅ <b>Bienvenue dans %s !</b>\nOuvre le groupe depuis ta liste de discussions. 💚" % escape(sp["title"] if sp else "le groupe"))
    except TelegramError:
        pass


# ---------- liens d'invitation, annonce de recrutement, contenu régulier ----------

def invite_create(chat_id, name):
    r = tg_call("createChatInviteLink", chat_id=chat_id, name=name[:32], creates_join_request=True)
    return r["invite_link"]


def invites_setup(sp):
    """Crée un lien d'invitation (avec demande d'adhésion) par canal : VF et VOSTFR."""
    inv = list(sp["settings"].get("invites") or [])
    have = {i["n"] for i in inv}
    for name in ("VF", "VOSTFR"):
        if name not in have:
            inv.append({"n": name, "u": invite_create(sp["chat_id"], name)})
    space_set(sp["chat_id"], invites=inv)
    return inv


def invite_regen(sp, idx):
    inv = list(sp["settings"].get("invites") or [])
    old = inv[idx]
    attempt(tg_call, "revokeChatInviteLink", chat_id=sp["chat_id"], invite_link=old["u"])
    inv[idx] = {"n": old["n"], "u": invite_create(sp["chat_id"], old["n"])}
    space_set(sp["chat_id"], invites=inv)


def invite_url(gsp, name):
    inv = gsp["settings"].get("invites") or []
    for i in inv:
        if i["n"] == name:
            return i["u"]
    return inv[0]["u"] if inv else None


DEFAULT_RECRUIT = (
    "🟢 <b>LE GROUPE OFFICIEL EST OUVERT !</b>\n"
    "▰▰▰▰▰▰▰▰▰▰▰▰\n\n"
    "Tu aimes <b>{canal}</b> ? Rejoins <b>{groupe}</b>, la communauté privée des fans d'animés :\n\n"
    "💬 Discute de tes animés préférés\n"
    "🎯 Sondages, quiz et défis chaque semaine\n"
    "💡 Propose les prochains animés à suivre\n"
    "🎁 Événements et surprises pour les membres\n"
    "🛡️ Une ambiance respectueuse, modérée 24 h/24\n\n"
    "👇 Appuie sur le bouton, valide les règles et bienvenue dans la galaxie !"
)


def recruit_post(csp, draft, pin=False):
    gsp = space_get(draft.get("group") or 0, force=True)
    url = invite_url(gsp, draft.get("link")) if gsp else None
    if not url:
        raise TelegramError("lien d'invitation introuvable : crée-le dans le groupe (Recrutement)")
    text = (draft.get("text") or DEFAULT_RECRUIT).replace("{groupe}", escape(gsp["title"])).replace("{canal}", escape(csp["title"]))
    kb = kbd([btn("🚀 Rejoindre le groupe", url=url)])
    cid = csp["chat_id"]
    if len(re.sub(r"<[^>]+>", "", text)) <= 1000:
        m = send_image(cid, "recruit", text, kb)
    else:
        m = tg_send(cid, text, kb)
    if pin:
        attempt(tg_call, "pinChatMessage", chat_id=cid, message_id=m["message_id"], disable_notification=False)
    with db_tx() as conn:
        log_action(conn, cid, OWNER_ID, None, "recrutement", "%s via %s" % (gsp["title"], draft.get("link")))
    return m


POOL_IDEAS = [
    "🔥 <b>Question du jour</b> : quel anime pourrais-tu revoir 100 fois sans te lasser ?",
    "🎬 Et toi, tu regardes quoi ce soir ? Dis-nous tout !",
    "💡 Un anime à nous conseiller ? Tape <code>/suggest Nom de l'anime</code> et notre équipe étudie ta proposition.",
    "🏆 <b>Défi</b> : décris ton opening préféré sans citer l'anime. Les autres devinent !",
    "⚔️ <b>Débat</b> : le meilleur shonen de tous les temps ? Argumente !",
    "🌙 Anime culte ou pépite méconnue ? Partage ta plus belle découverte.",
    "🎧 Quel est ton ending préféré ? Donne le titre !",
    "🤝 Rappel : respect et bonne humeur dans la galaxie. Tape /rules pour relire les règles.",
]


def pool_schedule(chat_id, every):
    with db_tx() as conn:
        conn.execute("UPDATE jobs SET status='failed' WHERE kind='pool' AND status='pending' AND payload->>'chat_id' = %s", (str(chat_id),))
        job_add(conn, "pool", {"chat_id": chat_id, "every": int(every)}, in_seconds=int(every) * 60)


def pool_cancel(chat_id):
    with db_tx() as conn:
        conn.execute("UPDATE jobs SET status='failed' WHERE kind='pool' AND status='pending' AND payload->>'chat_id' = %s", (str(chat_id),))


def pool_publish(sp):
    pool = sorted(sp["lists"]["pool"])
    if not pool:
        return None
    return tg_send(sp["chat_id"], random.choice(pool))


def cb_captcha(cb, chat_id, uid):
    if cb["from"]["id"] != uid:
        return tg_answer(cb["id"], "Ce bouton n'est pas pour toi 🙂")
    sp = space_get(chat_id)
    if not sp:
        return tg_answer(cb["id"])
    with db_tx() as conn:
        ok = conn.execute("UPDATE members SET verified=true WHERE chat_id=%s AND user_id=%s AND verified=false "
                          "RETURNING user_id", (chat_id, uid)).fetchone()
        if ok:
            log_action(conn, chat_id, uid, uid, "captcha_ok")
    tg_answer(cb["id"], "✅ Vérifié, bienvenue !")
    if not ok:
        return
    attempt(san_unmute, chat_id, uid)
    try:
        tg_delete(chat_id, [cb["message"]["message_id"]])
    except Exception:  # noqa: BLE001
        pass
    if sp["settings"]["welcome"]:
        send_welcome(sp, cb["from"])


_rules_last = {}


def cb_rules(cb, chat_id):
    tg_answer(cb["id"])
    sp = space_get(chat_id)
    if not sp or time.time() - _rules_last.get(chat_id, 0) < 15:
        return
    _rules_last[chat_id] = time.time()
    notice(sp, chat_id, "📜 <b>Règles de %s</b>\n%s\n%s" % (escape(sp["title"]), LINE, sp["rules"] or DEFAULT_RULES), ttl=90)


# ---------- tâches planifiées ----------

def lock_group(chat_id, minutes=0):
    tg_call("setChatPermissions", chat_id=chat_id, permissions=NO_PERMS)
    space_set(chat_id, locked=True)
    if minutes and minutes > 0:
        with db_tx() as conn:
            job_add(conn, "unlock", {"chat_id": chat_id}, in_seconds=minutes * 60)


def unlock_group(chat_id):
    tg_call("setChatPermissions", chat_id=chat_id, permissions=ALL_PERMS)
    space_set(chat_id, locked=False)


def handle_job(job):
    k, p = job["kind"], job["payload"]
    if k == "del":
        tg_delete(p["chat_id"], p["ids"])
    elif k == "unlock":
        unlock_group(p["chat_id"])
    elif k == "cap":
        with db_tx() as conn:
            r = conn.execute("DELETE FROM members WHERE chat_id=%s AND user_id=%s AND verified=false RETURNING user_id",
                             (p["chat_id"], p["user_id"])).fetchone()
            if r:
                log_action(conn, p["chat_id"], tg_me().get("id"), p["user_id"], "captcha_fail", "pas de réponse")
        if r:
            attempt(san_kick, p["chat_id"], p["user_id"])
            try:
                tg_delete(p["chat_id"], [p["msg"]])
            except Exception:  # noqa: BLE001
                pass
    elif k == "jr":
        with db_tx() as conn:
            r = conn.execute("UPDATE join_requests SET status='expired' WHERE chat_id=%s AND user_id=%s AND status='pending' RETURNING user_id",
                             (p["chat_id"], p["user_id"])).fetchone()
            if r:
                log_action(conn, p["chat_id"], tg_me().get("id"), p["user_id"], "join_expired")
        if r:
            attempt(tg_call, "declineChatJoinRequest", chat_id=p["chat_id"], user_id=p["user_id"])
            try:
                tg_edit(p["dm"], p["msg"], "⌛ Demande expirée. Refais une demande depuis le lien pour rejoindre le groupe.")
            except TelegramError:
                pass
    elif k == "recruit":
        csp = space_get(p["chat_id"], force=True)
        try:
            if csp:
                recruit_post(csp, p, p.get("pin"))
        except TelegramError as e:
            if OWNER_ID:
                tg_send(OWNER_ID, "❌ Annonce de recrutement impossible : %s" % escape(friendly_error(e)))
        _repeat(job, p)
    elif k == "pool":
        sp = space_get(p["chat_id"], force=True)
        if sp and sp["active"] and sp["settings"]["pool_on"]:
            try:
                pool_publish(sp)
            except TelegramError:
                pass
            _repeat(job, {**p, "repeat_min": p["every"]})
    elif k == "post":
        try:
            m = tg_send(p["chat_id"], p["text"])
            if p.get("pin"):
                attempt(tg_call, "pinChatMessage", chat_id=p["chat_id"], message_id=m["message_id"], disable_notification=False)
            with db_tx() as conn:
                log_action(conn, p["chat_id"], OWNER_ID, None, "post_planifie", short(p["text"], 80))
        except TelegramError as e:
            if OWNER_ID:
                tg_send(OWNER_ID, "❌ Publication programmée impossible : %s" % escape(friendly_error(e)))
        _repeat(job, p)


def _repeat(job, p):
    """Replanifie une tâche répétitive (chaque jour, chaque semaine…)."""
    rep = int(p.get("repeat_min") or 0)
    if rep <= 0:
        return
    nxt = job["run_at"] + timedelta(minutes=rep)
    while nxt < datetime.now(nxt.tzinfo):
        nxt += timedelta(minutes=rep)
    with db_tx() as conn:
        job_add(conn, job["kind"], {k: v for k, v in p.items()}, at=nxt)


_jobs_checked = [0.0]


def run_due_jobs(limit=8):
    _jobs_checked[0] = time.time()
    with db_tx() as conn:
        rows = conn.execute(
            "UPDATE jobs SET status='running', attempts = attempts + 1 WHERE id IN ("
            "SELECT id FROM jobs WHERE status='pending' AND run_at <= now() ORDER BY run_at LIMIT %s FOR UPDATE SKIP LOCKED) "
            "RETURNING *", (limit,)).fetchall()
    n = 0
    for job in rows:
        try:
            handle_job(job)
            status = "done"
        except Exception:  # noqa: BLE001
            traceback.print_exc()
            status = "pending" if job["attempts"] < 3 else "failed"
        with db_tx() as conn:
            if status == "pending":
                conn.execute("UPDATE jobs SET status='pending', run_at = now() + interval '1 minute' WHERE id=%s", (job["id"],))
            else:
                conn.execute("UPDATE jobs SET status=%s WHERE id=%s", (status, job["id"]))
        n += 1
    return n


def maybe_run_jobs():
    """Exécute les tâches échues pendant l'activité du bot (au plus toutes les 25 secondes)."""
    if time.time() - _jobs_checked[0] > 25:
        try:
            run_due_jobs(5)
        except Exception:  # noqa: BLE001
            traceback.print_exc()


def daily_maintenance():
    """Une fois par jour : relevé des abonnés et nettoyage de la base."""
    today = now_local().strftime("%Y-%m-%d")
    with db_tx() as conn:
        if kv_get(conn, "daily_last") == today:
            return False
        kv_set(conn, "daily_last", today)
    for s in all_spaces():
        if not s["active"]:
            continue
        try:
            n = tg_call("getChatMemberCount", chat_id=s["chat_id"])
            with db_tx() as conn:
                conn.execute("INSERT INTO stats_daily (chat_id, day, members) VALUES (%s, (now() AT TIME ZONE %s)::date, %s) "
                             "ON CONFLICT (chat_id, day) DO UPDATE SET members = EXCLUDED.members", (s["chat_id"], TIMEZONE, n))
        except TelegramError:
            pass
    with db_tx() as conn:
        conn.execute("DELETE FROM processed_updates WHERE created_at < now() - interval '3 days'")
        conn.execute("DELETE FROM jobs WHERE status IN ('done','failed') AND created_at < now() - interval '7 days'")
        conn.execute("UPDATE jobs SET status='pending' WHERE status='running' AND run_at < now() - interval '10 minutes'")
    return True


# ======================================================================
# 8. COMMANDES (GROUPES)
# ======================================================================

def parse_dur_reason(rest):
    toks = (rest or "").split()
    minutes = 0
    if toks and parse_duration(toks[0]) is not None:
        minutes = parse_duration(toks[0])
        toks = toks[1:]
    return minutes, " ".join(toks)


def parse_when(s):
    """Date de programmation : '+2h', '18:30', '20/12 18:30', '20/12/2026 18:30'. -> datetime ou None."""
    s = (s or "").strip().lower()
    now = now_local()
    m = re.match(r"^\+(\d+)\s*(m|min|h|j|d)$", s)
    if m:
        n, u = int(m.group(1)), m.group(2)
        return now + timedelta(minutes=n * {"m": 1, "min": 1, "h": 60, "j": 1440, "d": 1440}[u])
    m = re.match(r"^(?:(\d{1,2})/(\d{1,2})(?:/(\d{4}))?\s+)?(\d{1,2})[h:](\d{2})$", s)
    if not m:
        return None
    d, mo, y, hh, mm = m.groups()
    try:
        if d:
            dt = datetime(int(y or now.year), int(mo), int(d), int(hh), int(mm), tzinfo=_tz)
        else:
            dt = now.replace(hour=int(hh), minute=int(mm), second=0, microsecond=0)
            if dt <= now:
                dt += timedelta(days=1)
    except ValueError:
        return None
    return dt


def say(msg, text, kb=None, ttl=None, sp=None):
    """Réponse courte du bot à une commande (supprimée automatiquement)."""
    return notice(sp, msg["chat"]["id"], text, kb, ttl=ttl if ttl is not None else (int(sp["settings"]["notice_ttl"]) if sp else 30))


def drop_cmd(msg):
    try:
        tg_call("deleteMessage", chat_id=msg["chat"]["id"], message_id=msg["message_id"])
    except TelegramError:
        pass


def help_text(lvl):
    t = ["%s\n%s\n<b>Pour tout le monde</b>\n/rules · règles du groupe\n/report · signaler (en réponse à un message)\n"
         "/suggest &lt;texte&gt; · proposer un animé\n/warnings · mes avertissements\n/id · mes identifiants" % (BRAND, LINE)]
    if lvl >= 2:
        t.append("\n<b>Modérateurs</b>\n/warn · /unwarn · /warnings\n/mute [durée] · /unmute\n/ban [durée] · /unban · /kick\n"
                 "/clear N · /purge (en réponse) · /del\n/lock [durée] · /unlock\n/pin · /unpin\n/poll Q | A | B · /quiz Q | *bonne | autre\n/stats\n"
                 "<i>Durées : 30m, 2h, 3j, 1w. Réponds à un message ou donne @pseudo / ID.</i>")
    if lvl >= 3:
        t.append("\n<b>Propriétaire</b>\n/admin · panneau complet\n/setrules · /welcome · /setwelcome · /setgoodbye\n"
                 "/filter mot réponse · /unfilter · /filters\n/antispam · /antilink · /blacklist · /whitelist\n"
                 "/addmod · /delmod · /mods · /modmode\n/announce texte · /schedule date texte")
    return "\n".join(t)


# ---------- commandes pour tous ----------

def cmd_rules(msg, sp, lvl, args):
    notice(sp, msg["chat"]["id"], "📜 <b>Règles de %s</b>\n%s\n%s" % (escape(sp["title"]), LINE, sp["rules"] or DEFAULT_RULES),
           ttl=90)


def cmd_id(msg, sp, lvl, args):
    u = (msg.get("reply_to_message") or {}).get("from") or msg["from"]
    say(msg, "🆔 <b>Identifiants</b>\nMembre : <code>%s</code>\nGroupe : <code>%s</code>" % (u["id"], msg["chat"]["id"]), sp=sp, ttl=40)


def cmd_warnings(msg, sp, lvl, args):
    target, _r = find_user(msg, args)
    if not target or lvl < 2:
        target = msg["from"]
    with db_tx() as conn:
        n = warn_count(conn, sp, target["id"])
        rows = conn.execute("SELECT reason, created_at FROM warns WHERE chat_id=%s AND user_id=%s ORDER BY id DESC LIMIT 5",
                            (sp["chat_id"], target["id"])).fetchall()
    lines = ["⚠️ <b>Avertissements de %s</b> : %d/%d" % (mention(target), n, int(sp["settings"]["warn_limit"]))]
    for r in rows:
        lines.append("• %s — %s" % (escape(r["reason"] or "—"), fmt_dt(r["created_at"])))
    say(msg, "\n".join(lines), sp=sp, ttl=45)


def msg_link(msg):
    cid = msg["chat"]["id"]
    if msg["chat"].get("username"):
        return "https://t.me/%s/%d" % (msg["chat"]["username"], msg["message_id"])
    s = str(cid)
    return "https://t.me/c/%s/%d" % (s[4:] if s.startswith("-100") else s.lstrip("-"), msg["message_id"])


def cmd_report(msg, sp, lvl, args):
    rep = msg.get("reply_to_message")
    drop_cmd(msg)
    if not rep or not rep.get("from"):
        return say(msg, "🚨 Réponds au message à signaler avec /report.", sp=sp, ttl=10)
    target = rep["from"]
    if protected(sp, target["id"]) or target.get("is_bot") or level(sp, target["id"]) >= 2:
        return say(msg, "Ce message ne peut pas être signalé.", sp=sp, ttl=8)
    text = rep.get("text") or rep.get("caption") or "[média]"
    with db_tx() as conn:
        rid = conn.execute("INSERT INTO reports (chat_id, reporter_id, target_id, message_id, text, reason) "
                           "VALUES (%s,%s,%s,%s,%s,%s) RETURNING id",
                           (sp["chat_id"], msg["from"]["id"], target["id"], rep["message_id"], text[:500], args[:200])).fetchone()["id"]
    say(msg, "🚨 Merci %s, le signalement #%d a été transmis aux modérateurs." % (mention(msg["from"]), rid), sp=sp, ttl=10)
    body = ("🚨 <b>Signalement #%d</b> · %s\n%s\nSignalé par %s\nMembre visé : %s\n« %s »\n%s%s" % (
        rid, escape(sp["title"]), LINE, mention(msg["from"]), mention(target), escape(short(text, 300)),
        ("Motif : %s\n" % escape(args[:150])) if args else "", '<a href="%s">Voir le message</a>' % msg_link(rep)))
    kb = kbd([btn("🗑 Supprimer + avertir", "rp:%d:w" % rid), btn("🔨 Bannir", "rp:%d:b" % rid)],
             [btn("🗑 Supprimer seul", "rp:%d:d" % rid), btn("✅ Ignorer", "rp:%d:o" % rid)])
    for uid in {OWNER_ID} | set(sp["lists"]["mod"]):
        if uid:
            try:
                tg_send(uid, body, kb)
            except TelegramError:
                pass


def cmd_suggest(msg, sp, lvl, args):
    drop_cmd(msg)
    text = args.strip()
    if len(text) < 3:
        return say(msg, "💡 Écris ta proposition après la commande : <code>/suggest Nom de l'animé</code>", sp=sp, ttl=12)
    u = msg["from"]
    with db_tx() as conn:
        recent = conn.execute("SELECT 1 FROM suggestions WHERE chat_id=%s AND user_id=%s AND created_at > now() - interval '3 minutes'",
                              (sp["chat_id"], u["id"])).fetchone()
        if recent and lvl < 2:
            return say(msg, "⏳ Patiente quelques minutes avant une nouvelle suggestion.", sp=sp, ttl=8)
        sid = conn.execute("INSERT INTO suggestions (chat_id, user_id, user_name, text) VALUES (%s,%s,%s,%s) RETURNING id",
                           (sp["chat_id"], u["id"], u.get("first_name") or "", text[:500])).fetchone()["id"]
    say(msg, "💡 Merci %s ! Ta suggestion <b>#%d</b> a été transmise." % (mention(u), sid), sp=sp, ttl=12)
    if OWNER_ID:
        try:
            tg_send(OWNER_ID, "💡 <b>Suggestion #%d</b> · %s\n%s\nDe %s :\n« %s »" % (sid, escape(sp["title"]), LINE, mention(u), escape(text[:400])),
                    kbd([btn("✅ Accepter", "sg:%d:y" % sid), btn("❌ Refuser", "sg:%d:n" % sid)]))
        except TelegramError:
            pass


# ---------- sanctions ----------

def _target_or_fail(msg, sp, lvl, args, usage):
    target, rest = find_user(msg, args)
    drop_cmd(msg)
    if not target:
        say(msg, "Utilisation : %s\n<i>Réponds au message du membre ou donne @pseudo / ID.</i>" % usage, sp=sp, ttl=15)
        return None, ""
    if protected(sp, target["id"]):
        say(msg, "🛡️ Je ne sanctionne jamais le propriétaire ni moi-même.", sp=sp, ttl=10)
        return None, ""
    if lvl < 3 and level(sp, target["id"]) >= 2:
        say(msg, "🛡️ Seul le propriétaire peut sanctionner un modérateur.", sp=sp, ttl=10)
        return None, ""
    return target, rest


def _sanction(msg, sp, lvl, args, name, usage):
    target, rest = _target_or_fail(msg, sp, lvl, args, usage)
    if not target:
        return
    actor, cid = msg["from"], sp["chat_id"]
    minutes, reason = parse_dur_reason(rest) if name in ("ban", "mute") else (0, rest.strip())
    if name == "ban":
        ok, err = attempt(san_ban, cid, target["id"], minutes)
        done = "🔨 %s est banni %s" % (mention(target), ("pour " + human_minutes(minutes)) if minutes else "définitivement")
    elif name == "unban":
        ok, err = attempt(san_unban, cid, target["id"])
        done = "✅ %s est débanni" % mention(target)
    elif name == "kick":
        ok, err = attempt(san_kick, cid, target["id"])
        done = "👢 %s est expulsé" % mention(target)
    elif name == "mute":
        ok, err = attempt(san_mute, cid, target["id"], minutes)
        done = "🔇 %s est muet %s" % (mention(target), ("pour " + human_minutes(minutes)) if minutes else "jusqu'à nouvel ordre")
    else:
        ok, err = attempt(san_unmute, cid, target["id"])
        done = "🔊 %s peut de nouveau écrire" % mention(target)
    if not ok:
        return say(msg, "❌ " + err, sp=sp)
    with db_tx() as conn:
        log_action(conn, cid, actor["id"], target["id"], name, ("%s %s" % (human_minutes(minutes) if minutes else "", reason)).strip())
    say(msg, done + (" · motif : %s" % escape(reason) if reason else "") + "\n<i>par %s</i>" % uname(actor), sp=sp)


def cmd_warn(msg, sp, lvl, args):
    target, rest = _target_or_fail(msg, sp, lvl, args, "<code>/warn motif</code> (en réponse)")
    if not target:
        return
    n, limit, sanction = warn_add(sp, target["id"], msg["from"]["id"], rest.strip() or "avertissement du modérateur")
    text = "⚠️ %s reçoit un avertissement <b>%d/%d</b>%s" % (mention(target), n, limit, (" · " + escape(rest.strip())) if rest.strip() else "")
    if sanction:
        text += "\n" + sanction
    say(msg, text, sp=sp)


def cmd_unwarn(msg, sp, lvl, args):
    target, _r = _target_or_fail(msg, sp, lvl, args, "<code>/unwarn</code> (en réponse)")
    if not target:
        return
    with db_tx() as conn:
        conn.execute("DELETE FROM warns WHERE id = (SELECT id FROM warns WHERE chat_id=%s AND user_id=%s ORDER BY id DESC LIMIT 1)",
                     (sp["chat_id"], target["id"]))
        n = warn_count(conn, sp, target["id"])
        log_action(conn, sp["chat_id"], msg["from"]["id"], target["id"], "unwarn")
    say(msg, "✅ Un avertissement retiré à %s (reste %d)." % (mention(target), n), sp=sp)


def cmd_clear(msg, sp, lvl, args):
    drop_cmd(msg)
    try:
        n = max(1, min(int(args.split()[0]), 200))
    except (ValueError, IndexError):
        return say(msg, "Utilisation : <code>/clear 20</code> (jusqu'à 200 messages)", sp=sp, ttl=10)
    top = msg["message_id"]
    tg_delete(sp["chat_id"], range(max(1, top - n), top))
    with db_tx() as conn:
        log_action(conn, sp["chat_id"], msg["from"]["id"], None, "clear", str(n))
    say(msg, "🧹 Nettoyage des %d derniers messages effectué." % n, sp=sp, ttl=8)


def cmd_purge(msg, sp, lvl, args):
    rep = msg.get("reply_to_message")
    drop_cmd(msg)
    if not rep:
        return say(msg, "Utilisation : réponds au premier message à effacer avec /purge", sp=sp, ttl=10)
    start = rep["message_id"]
    top = msg["message_id"]
    if top - start > 400:
        start = top - 400
    n = tg_delete(sp["chat_id"], range(start, top))
    with db_tx() as conn:
        log_action(conn, sp["chat_id"], msg["from"]["id"], None, "purge", str(n))
    say(msg, "🧹 %d messages nettoyés." % n, sp=sp, ttl=8)


def cmd_del(msg, sp, lvl, args):
    rep = msg.get("reply_to_message")
    drop_cmd(msg)
    if rep:
        tg_delete(sp["chat_id"], [rep["message_id"]])


def cmd_lock(msg, sp, lvl, args):
    drop_cmd(msg)
    minutes = parse_duration(args.split()[0]) if args.split() else 0
    ok, err = attempt(lock_group, sp["chat_id"], minutes or 0)
    if not ok:
        return say(msg, "❌ " + err, sp=sp)
    with db_tx() as conn:
        log_action(conn, sp["chat_id"], msg["from"]["id"], None, "lock", human_minutes(minutes or 0))
    say(msg, "🔒 Groupe fermé %s." % (("pour " + human_minutes(minutes)) if minutes else "jusqu'à /unlock"), sp=sp, ttl=20)


def cmd_unlock(msg, sp, lvl, args):
    drop_cmd(msg)
    ok, err = attempt(unlock_group, sp["chat_id"])
    if not ok:
        return say(msg, "❌ " + err, sp=sp)
    with db_tx() as conn:
        log_action(conn, sp["chat_id"], msg["from"]["id"], None, "unlock")
    say(msg, "🔓 Groupe rouvert. Bonne discussion !", sp=sp, ttl=20)


def cmd_pin(msg, sp, lvl, args):
    rep = msg.get("reply_to_message")
    drop_cmd(msg)
    if not rep:
        return say(msg, "Réponds au message à épingler avec /pin", sp=sp, ttl=8)
    ok, err = attempt(tg_call, "pinChatMessage", chat_id=sp["chat_id"], message_id=rep["message_id"], disable_notification=False)
    if not ok:
        say(msg, "❌ " + err, sp=sp)


def cmd_unpin(msg, sp, lvl, args):
    rep = msg.get("reply_to_message")
    drop_cmd(msg)
    kw = {"message_id": rep["message_id"]} if rep else {}
    ok, err = attempt(tg_call, "unpinChatMessage", chat_id=sp["chat_id"], **kw)
    if not ok:
        say(msg, "❌ " + err, sp=sp)


def _poll(msg, sp, quiz):
    drop_cmd(msg)
    parts = [p.strip() for p in msg.get("_args", "").split("|") if p.strip()]
    if len(parts) < 3:
        return say(msg, "Utilisation : <code>/%s Question | choix 1 | choix 2</code>%s" % (
            "quiz" if quiz else "poll", "\n<i>Marque la bonne réponse avec *</i>" if quiz else ""), sp=sp, ttl=15)
    q, opts = parts[0], parts[1:11]
    p = {"chat_id": sp["chat_id"], "question": q[:300], "is_anonymous": bool(quiz)}
    if quiz:
        correct = [i for i, o in enumerate(opts) if o.startswith("*")]
        opts = [o.lstrip("*").strip() for o in opts]
        p.update(type="quiz", correct_option_id=correct[0] if correct else 0)
    p["options"] = [{"text": o[:100]} for o in opts]
    ok, err = attempt(tg_call, "sendPoll", **p)
    if not ok:
        say(msg, "❌ " + err, sp=sp)


def cmd_poll(msg, sp, lvl, args):
    msg["_args"] = args
    _poll(msg, sp, False)


def cmd_quiz(msg, sp, lvl, args):
    msg["_args"] = args
    _poll(msg, sp, True)


def stats_text(sp):
    cid = sp["chat_id"]
    with db_tx() as conn:
        t = conn.execute("SELECT COALESCE(messages,0) AS m, COALESCE(deleted,0) AS d FROM stats_daily "
                         "WHERE chat_id=%s AND day=(now() AT TIME ZONE %s)::date", (cid, TIMEZONE)).fetchone() or {"m": 0, "d": 0}
        w = conn.execute("SELECT COALESCE(sum(messages),0) AS m, COALESCE(sum(deleted),0) AS d FROM stats_daily "
                         "WHERE chat_id=%s AND day > (now() AT TIME ZONE %s)::date - 7", (cid, TIMEZONE)).fetchone()
        snap = conn.execute("SELECT members FROM stats_daily WHERE chat_id=%s AND members IS NOT NULL AND day < (now() AT TIME ZONE %s)::date "
                            "ORDER BY day DESC LIMIT 1", (cid, TIMEZONE)).fetchone()
        acts = conn.execute("SELECT action, count(*) AS n FROM mod_log WHERE chat_id=%s AND created_at > now() - interval '7 days' "
                            "GROUP BY action ORDER BY n DESC LIMIT 8", (cid,)).fetchall()
    try:
        members = tg_call("getChatMemberCount", chat_id=cid)
    except TelegramError:
        members = None
    lines = ["📊 <b>Statistiques · %s</b>\n%s" % (escape(sp["title"]), LINE)]
    if members is not None:
        delta = "" if not snap or snap["members"] is None else " (%+d depuis le dernier relevé)" % (members - snap["members"])
        lines.append("👥 %s : <b>%s</b>%s" % ("Abonnés" if sp["type"] == "channel" else "Membres", fmt_num(members), delta))
    if sp["type"] == "group":
        lines.append("💬 Messages : aujourd'hui <b>%s</b> · 7 jours <b>%s</b>" % (fmt_num(t["m"]), fmt_num(w["m"])))
        lines.append("🧹 Supprimés : aujourd'hui <b>%s</b> · 7 jours <b>%s</b>" % (fmt_num(t["d"]), fmt_num(w["d"])))
    if acts:
        lines.append("⚖️ Actions (7 j) : " + " · ".join("%s %d" % (ACTION_LABEL.get(a["action"], a["action"]), a["n"]) for a in acts))
    return "\n".join(lines)


def fmt_num(n):
    return "{:,}".format(int(n)).replace(",", "\u202f")


ACTION_LABEL = {"warn": "avert.", "ban": "ban", "mute": "mute", "kick": "kick", "unban": "déban", "unmute": "démute",
                "auto_antilink": "liens", "auto_antiinvite": "invitations", "auto_badwords": "mots", "auto_antispam": "spam",
                "auto_mentions": "mentions", "auto_chars": "caractères", "auto_repeat": "répétitions", "auto_antiflood": "flood",
                "auto_newbie": "nouveaux", "auto_blacklist": "liens interdits", "auto_mute": "mute auto", "auto_ban": "ban auto",
                "auto_kick": "kick auto", "join_approved": "adhésions", "join_declined": "adhésions refusées", "join_expired": "demandes expirées",
                "recrutement": "annonce recrutement", "clear": "clear", "purge": "purge", "lock": "lock", "captcha_fail": "captcha raté"}


def cmd_stats(msg, sp, lvl, args):
    drop_cmd(msg)
    say(msg, stats_text(sp), sp=sp, ttl=60)


# ---------- réglages (propriétaire) ----------

ONOFF = {"on": True, "off": False, "oui": True, "non": False, "1": True, "0": False}


def _toggle_cmd(msg, sp, key, label, args):
    drop_cmd(msg)
    a = args.strip().lower()
    if a in ONOFF:
        space_set(sp["chat_id"], **{key: ONOFF[a]})
        with db_tx() as conn:
            log_action(conn, sp["chat_id"], msg["from"]["id"], None, "set_" + key, a)
        return say(msg, "%s %s : <b>%s</b>" % ("✅" if ONOFF[a] else "⛔", label, "activé" if ONOFF[a] else "désactivé"), sp=sp, ttl=15)
    cur = sp["settings"][key]
    say(msg, "%s : <b>%s</b>\nUtilise <code>/%s on</code> ou <code>/%s off</code>." % (
        label, "activé" if cur else "désactivé", msg["_cmd"], msg["_cmd"]), sp=sp, ttl=15)


def cmd_antispam(msg, sp, lvl, args):
    _toggle_cmd(msg, sp, "antispam", "Anti-spam", args)


def cmd_antilink(msg, sp, lvl, args):
    _toggle_cmd(msg, sp, "antilink", "Anti-liens", args)


def cmd_welcome(msg, sp, lvl, args):
    _toggle_cmd(msg, sp, "welcome", "Message de bienvenue", args)


def cmd_modmode(msg, sp, lvl, args):
    _toggle_cmd(msg, sp, "mods_telegram_admins", "Les admins Telegram du groupe peuvent modérer", args)


def _set_text(msg, sp, field, label, args):
    drop_cmd(msg)
    if not args.strip():
        return say(msg, "Utilisation : <code>/%s ton texte</code>\n<i>Variables : {nom} {prenom} {groupe}</i>" % msg["_cmd"], sp=sp, ttl=15)
    space_text(sp["chat_id"], field, args.strip())
    with db_tx() as conn:
        log_action(conn, sp["chat_id"], msg["from"]["id"], None, "set_" + field)
    say(msg, "✅ %s mis à jour." % label, sp=sp, ttl=10)


def cmd_setrules(msg, sp, lvl, args):
    _set_text(msg, sp, "rules", "Règles", args)


def cmd_setwelcome(msg, sp, lvl, args):
    _set_text(msg, sp, "welcome", "Message de bienvenue", args)


def cmd_setgoodbye(msg, sp, lvl, args):
    _set_text(msg, sp, "goodbye", "Message de départ", args)


def cmd_filter(msg, sp, lvl, args):
    drop_cmd(msg)
    parts = args.strip().split(None, 1)
    if len(parts) < 2:
        return say(msg, "Utilisation : <code>/filter mot réponse automatique</code>", sp=sp, ttl=15)
    list_add(sp["chat_id"], "filter", parts[0].lower(), parts[1])
    say(msg, "✅ Filtre ajouté : « %s »" % escape(parts[0]), sp=sp, ttl=10)


def cmd_unfilter(msg, sp, lvl, args):
    drop_cmd(msg)
    n = list_del(sp["chat_id"], "filter", args.strip().lower())
    say(msg, "✅ Filtre supprimé." if n else "Ce filtre n'existe pas.", sp=sp, ttl=10)


def cmd_filters(msg, sp, lvl, args):
    drop_cmd(msg)
    keys = sorted(sp["lists"]["filter"])
    say(msg, "🔎 <b>Filtres</b> : " + (", ".join(escape(k) for k in keys) if keys else "aucun"), sp=sp, ttl=30)


def _list_cmd(msg, sp, kind, label, args):
    drop_cmd(msg)
    toks = args.strip().split(None, 1)
    action = toks[0].lower() if toks else "list"
    value = toks[1].strip().lower() if len(toks) > 1 else ""
    if action in ("add", "ajouter") and value:
        for v in [x.strip() for x in re.split(r"[,\n]", value) if x.strip()]:
            list_add(sp["chat_id"], kind, norm_link(v) if kind != "badword" else norm(v))
        return say(msg, "✅ Ajouté à la liste (%s)." % label, sp=sp, ttl=10)
    if action in ("del", "remove", "supprimer") and value:
        n = sum(list_del(sp["chat_id"], kind, norm_link(v) if kind != "badword" else norm(v)) for v in re.split(r"[,\n]", value) if v.strip())
        return say(msg, "✅ Retiré." if n else "Introuvable dans la liste.", sp=sp, ttl=10)
    items = sorted(sp["lists"][{"badword": "badword", "whitelist": "whitelist", "blacklist": "blacklist"}[kind]])
    say(msg, "📋 <b>%s</b> : %s\n<i>/%s add mot · /%s del mot</i>" % (label, escape(", ".join(items)) if items else "vide",
                                                                      msg["_cmd"], msg["_cmd"]), sp=sp, ttl=40)


def cmd_blacklist(msg, sp, lvl, args):
    _list_cmd(msg, sp, "badword", "Mots interdits", args)


def cmd_whitelist(msg, sp, lvl, args):
    _list_cmd(msg, sp, "whitelist", "Liens autorisés", args)


def cmd_addmod(msg, sp, lvl, args):
    target, _r = find_user(msg, args)
    drop_cmd(msg)
    if not target or target.get("is_bot"):
        return say(msg, "Utilisation : <code>/addmod</code> en réponse à un message (ou @pseudo / ID)", sp=sp, ttl=12)
    list_add(sp["chat_id"], "mod", str(target["id"]))
    with db_tx() as conn:
        log_action(conn, sp["chat_id"], msg["from"]["id"], target["id"], "addmod")
    say(msg, "👮 %s est maintenant modérateur de cet espace." % mention(target), sp=sp, ttl=15)


def cmd_delmod(msg, sp, lvl, args):
    target, _r = find_user(msg, args)
    drop_cmd(msg)
    if not target:
        return say(msg, "Utilisation : <code>/delmod</code> en réponse à un message (ou @pseudo / ID)", sp=sp, ttl=12)
    n = list_del(sp["chat_id"], "mod", str(target["id"]))
    say(msg, "✅ %s n'est plus modérateur." % mention(target) if n else "Cette personne n'est pas modératrice.", sp=sp, ttl=12)


def cmd_mods(msg, sp, lvl, args):
    drop_cmd(msg)
    ids = sorted(sp["lists"]["mod"])
    say(msg, "👮 <b>Modérateurs</b> : " + (", ".join('<a href="tg://user?id=%d">%d</a>' % (i, i) for i in ids) if ids else "aucun")
        + ("\n<i>Les admins Telegram du groupe %s.</i>" % ("peuvent aussi modérer" if sp["settings"]["mods_telegram_admins"] else "ne modèrent pas (/modmode on)")),
        sp=sp, ttl=30)


def cmd_announce(msg, sp, lvl, args):
    drop_cmd(msg)
    if not args.strip():
        return say(msg, "Utilisation : <code>/announce ton annonce</code>", sp=sp, ttl=10)
    m = tg_send(sp["chat_id"], "📢 <b>ANNONCE</b>\n%s\n%s" % (LINE, args.strip()))
    attempt(tg_call, "pinChatMessage", chat_id=sp["chat_id"], message_id=m["message_id"], disable_notification=False)
    with db_tx() as conn:
        log_action(conn, sp["chat_id"], msg["from"]["id"], None, "announce", short(args, 80))


def cmd_schedule(msg, sp, lvl, args):
    drop_cmd(msg)
    m = re.match(r"^(\+\d+\s*[a-z]+|(?:\d{1,2}/\d{1,2}(?:/\d{4})?\s+)?\d{1,2}[h:]\d{2})\s+(.+)$", args.strip(), re.S)
    when = parse_when(m.group(1)) if m else None
    if not when:
        return say(msg, "Utilisation : <code>/schedule 20/12 18:30 texte</code> ou <code>/schedule +2h texte</code>", sp=sp, ttl=20)
    with db_tx() as conn:
        job_add(conn, "post", {"chat_id": sp["chat_id"], "text": m.group(2).strip(), "pin": False}, at=when)
        log_action(conn, sp["chat_id"], msg["from"]["id"], None, "schedule", fmt_dt(when))
    say(msg, "⏰ Message programmé pour le <b>%s</b>." % fmt_dt(when), sp=sp, ttl=15)


def cmd_admin_group(msg, sp, lvl, args):
    drop_cmd(msg)
    link = "https://t.me/%s?start=sp_%d" % (tg_me().get("username", ""), sp["chat_id"])
    say(msg, "🌌 Le panneau d'administration s'ouvre en privé :", kbd([btn("🛠 Ouvrir le panneau", url=link)]), sp=sp, ttl=30)


# nom -> (niveau minimum, fonction)
COMMANDS = {
    "rules": (1, cmd_rules), "regles": (1, cmd_rules), "règles": (1, cmd_rules),
    "id": (1, cmd_id), "report": (1, cmd_report), "signaler": (1, cmd_report),
    "suggest": (1, cmd_suggest), "suggestion": (1, cmd_suggest), "proposer": (1, cmd_suggest),
    "warnings": (1, cmd_warnings), "avertissements": (1, cmd_warnings),
    "warn": (2, cmd_warn), "unwarn": (2, cmd_unwarn),
    "ban": (2, lambda m, s, l, a: _sanction(m, s, l, a, "ban", "<code>/ban 7j motif</code>")),
    "unban": (2, lambda m, s, l, a: _sanction(m, s, l, a, "unban", "<code>/unban</code>")),
    "kick": (2, lambda m, s, l, a: _sanction(m, s, l, a, "kick", "<code>/kick motif</code>")),
    "mute": (2, lambda m, s, l, a: _sanction(m, s, l, a, "mute", "<code>/mute 30m motif</code>")),
    "unmute": (2, lambda m, s, l, a: _sanction(m, s, l, a, "unmute", "<code>/unmute</code>")),
    "clear": (2, cmd_clear), "purge": (2, cmd_purge), "del": (2, cmd_del),
    "lock": (2, cmd_lock), "unlock": (2, cmd_unlock), "pin": (2, cmd_pin), "unpin": (2, cmd_unpin),
    "poll": (2, cmd_poll), "sondage": (2, cmd_poll), "quiz": (2, cmd_quiz), "stats": (2, cmd_stats),
    "admin": (3, cmd_admin_group),
    "setrules": (3, cmd_setrules), "welcome": (3, cmd_welcome), "setwelcome": (3, cmd_setwelcome),
    "setgoodbye": (3, cmd_setgoodbye), "filter": (3, cmd_filter), "unfilter": (3, cmd_unfilter), "filters": (2, cmd_filters),
    "antispam": (3, cmd_antispam), "antilink": (3, cmd_antilink), "blacklist": (3, cmd_blacklist),
    "whitelist": (3, cmd_whitelist), "addmod": (3, cmd_addmod), "delmod": (3, cmd_delmod), "mods": (3, cmd_mods),
    "modmode": (3, cmd_modmode), "announce": (3, cmd_announce), "schedule": (3, cmd_schedule),
}
PRIVATE_HINT = "Cette commande s'utilise dans un groupe. Ici, ouvre le panneau avec /admin."


def handle_group_command(msg, sp, lvl, cmd, args):
    if cmd in ("start", "help", "aide"):
        drop_cmd(msg) if cmd != "start" else None
        return say(msg, help_text(lvl) if cmd != "start" else "🌌 <b>Anime Galaxy Manager</b> veille sur ce groupe. Tape /help.",
                   sp=sp, ttl=40)
    entry = COMMANDS.get(cmd)
    if not entry:
        return
    need, fn = entry
    if lvl < need:
        drop_cmd(msg)
        return say(msg, "⛔ Commande réservée aux %s." % ("modérateurs" if need == 2 else "propriétaires"), sp=sp, ttl=6)
    msg["_cmd"] = cmd
    try:
        fn(msg, sp, lvl, args)
    except TelegramError as e:
        say(msg, "❌ " + friendly_error(e), sp=sp)


# ======================================================================
# 9. PANNEAU D'ADMINISTRATION (privé) ET SAISIES GUIDÉES
# ======================================================================

TOGGLES = {
    "as": ("antispam", "📢 Anti-spam"), "fl": ("antiflood", "⚡ Anti-flood"), "al": ("antilink", "🔗 Anti-liens"),
    "ai": ("antiinvite", "📨 Anti-invitations"), "bw": ("badwords", "🤬 Mots interdits"), "mn": ("mentions", "📣 Mentions"),
    "ch": ("chars", "🔠 Caractères excessifs"), "rp": ("repeat", "♻️ Messages répétés"), "nb": ("newbie", "🆕 Protection nouveaux"),
    "cp": ("captcha", "🛡️ Vérif. anti-robot"), "aw": ("autowarn", "⚠️ Avertissement auto"),
    "cs": ("clean_service", "🧽 Masquer arrivées/départs"), "ft": ("filters", "🔎 Filtres auto"),
    "wl": ("welcome", "👋 Bienvenue"), "gb": ("goodbye", "🚪 Message de départ"), "wi": ("welcome_image", "🖼 Bannière d'accueil"),
    "ma": ("mods_telegram_admins", "👑 Admins Telegram = modérateurs"),
    "ja": ("join_auto", "🚪 Accueil auto des demandes"),
}
MOD_TOGGLES = ["as", "fl", "al", "ai", "bw", "mn", "ch", "rp", "nb", "cp", "aw", "cs", "ft"]
MIN_PRESETS = [1, 5, 10, 30, 60, 180, 360, 720, 1440, 4320, 10080, 43200]
PARAMS = {
    "fm": ("flood_msgs", "⚡ Flood : messages max", 3, 20, 1, None, "{}"),
    "fs": ("flood_secs", "⚡ Flood : sur combien de s", 3, 30, 1, None, "{} s"),
    "fx": ("flood_mute_min", "⚡ Flood : durée du mute", 1, 43200, 0, MIN_PRESETS, "min"),
    "rm": ("repeat_max", "♻️ Répétitions tolérées", 2, 10, 1, None, "{}"),
    "mm": ("mention_max", "📣 Mentions max", 2, 20, 1, None, "{}"),
    "ml": ("max_len", "🔠 Longueur max", 200, 4000, 100, None, "{} car."),
    "nh": ("newbie_hours", "🆕 Période « nouveau » (h)", 0, 168, 6, None, "{} h"),
    "cm": ("captcha_min", "🛡️ Délai anti-robot (min)", 1, 30, 1, None, "{} min"),
    "wm": ("warn_limit", "⚠️ Avertissements avant sanction", 2, 10, 1, None, "{}"),
    "wd": ("warn_expire_days", "⚠️ Expiration avert. (jours, 0=jamais)", 0, 365, 5, None, "{} j"),
    "wx": ("warn_action_min", "⚠️ Durée du mute (limite atteinte)", 1, 43200, 0, MIN_PRESETS, "min"),
    "nt": ("notice_ttl", "🧹 Suppression des alertes (s)", 0, 300, 10, None, "{} s"),
}
WARN_ACTIONS = ["mute", "kick", "ban"]
ACTION_NAMES = {"mute": "🔇 mute", "kick": "👢 expulsion", "ban": "🔨 bannissement"}


def onoff(v):
    return "✅" if v else "❌"


def header(sp, title=None):
    icon = "📺" if sp["type"] == "channel" else "🪐"
    return "%s <b>%s</b>%s\n%s\n" % (icon, escape(sp["title"]), ("  ›  " + title) if title else "", LINE)


def back_row(chat_id, page=None):
    return [btn("⬅️ Retour", ("pg:%d:%s" % (chat_id, page)) if page else "sp:%d" % chat_id)]


def main_menu():
    n = len([s for s in all_spaces() if s["active"]])
    text = ("%s\n%s\nBienvenue, commandant 👑\nEspaces gérés : <b>%d</b>\n\n"
            "Ajoute-moi comme administrateur dans un groupe ou un canal : je le détecte tout seul.\n"
            "Les membres n'ont jamais accès à ce panneau." % (BRAND, LINE, n))
    return text, kbd([btn("🪐 Mes espaces", "m:spaces")], [btn("📖 Aide et commandes", "m:help")])


def spaces_page():
    rows = []
    for s in all_spaces():
        if s["active"]:
            rows.append([btn("%s %s" % ("📺" if s["type"] == "channel" else "🪐", s["title"][:40]), "sp:%d" % s["chat_id"])])
    text = "%s\n%s\n<b>Tes espaces</b>\n" % (BRAND, LINE)
    text += "Choisis celui que tu veux gérer." if rows else "Aucun espace pour l'instant.\nAjoute-moi comme administrateur dans un groupe ou un canal."
    rows.append([btn("⬅️ Menu", "m:main")])
    return text, kbd(*rows)


def space_page(sp):
    st = sp["settings"]
    active = sum(1 for c in MOD_TOGGLES if st[TOGGLES[c][0]])
    if sp["type"] == "channel":
        text = header(sp) + "Canal · je peux publier, programmer et suivre les abonnés."
        kb = kbd([btn("🚀 Annonce du groupe", "pg:%d:rec" % sp["chat_id"])],
                 [btn("📢 Annonces", "pg:%d:ann" % sp["chat_id"]), btn("📊 Stats", "pg:%d:sta" % sp["chat_id"])],
                 [btn("🧾 Journal", "pg:%d:log:0" % sp["chat_id"])], [btn("⬅️ Espaces", "m:spaces")])
        return text, kb
    text = header(sp) + ("🛡️ Règles actives : <b>%d/%d</b>\n👮 Modérateurs : <b>%d</b>\n⚠️ Limite : %d avert. → %s (%s)\n🔒 Groupe : %s"
                         % (active, len(MOD_TOGGLES), len(sp["lists"]["mod"]), st["warn_limit"], ACTION_NAMES[st["warn_action"]],
                            human_minutes(st["warn_action_min"]) if st["warn_action"] == "mute" else "—",
                            "fermé" if st["locked"] else "ouvert"))
    c = sp["chat_id"]
    kb = kbd([btn("🛡️ Modération", "pg:%d:mod" % c), btn("🎚 Réglages", "pg:%d:par" % c)],
             [btn("👋 Accueil & règles", "pg:%d:wel" % c), btn("🚫 Filtres & listes", "pg:%d:lst" % c)],
             [btn("👮 Équipe", "pg:%d:team" % c), btn("⚠️ Sanctions", "pg:%d:san" % c)],
             [btn("🔗 Recrutement", "pg:%d:inv" % c), btn("🎲 Contenu régulier", "pg:%d:pool" % c)],
             [btn("📢 Annonces", "pg:%d:ann" % c), btn("📊 Stats", "pg:%d:sta" % c)],
             [btn("🧾 Journal", "pg:%d:log:0" % c), btn("💡 Suggestions", "pg:%d:sug" % c)],
             [btn("🔓 Rouvrir" if st["locked"] else "🔒 Fermer le groupe", "lk:%d:%d" % (c, 0 if st["locked"] else 1))],
             [btn("⬅️ Espaces", "m:spaces")])
    return text, kb


def toggle_rows(sp, codes, page):
    rows, row = [], []
    for c in codes:
        key, label = TOGGLES[c]
        row.append(btn("%s %s" % (onoff(sp["settings"][key]), label.split(" ", 1)[1] if len(label) > 3 else label),
                       "tg:%d:%s:%s" % (sp["chat_id"], c, page)))
        if len(row) == 2:
            rows.append(row)
            row = []
    if row:
        rows.append(row)
    return rows


def page_mod(sp):
    text = header(sp, "Modération") + "Touche une règle pour l'activer ✅ ou la désactiver ❌.\nChaque règle est indépendante."
    rows = toggle_rows(sp, MOD_TOGGLES, "mod") + [back_row(sp["chat_id"])]
    return text, kbd(*rows)


def fmt_param(code, v):
    fmtp = PARAMS[code][6]
    return human_minutes(v) if fmtp == "min" else fmtp.format(v)


def page_par(sp):
    st = sp["settings"]
    lines = [header(sp, "Réglages"), "Ajuste les seuils avec − et +."]
    rows = []
    for code, (key, label, lo, hi, step, presets, _f) in PARAMS.items():
        rows.append([btn("−", "st:%d:%s:m" % (sp["chat_id"], code)), btn("%s : %s" % (label, fmt_param(code, st[key])), "noop"),
                     btn("+", "st:%d:%s:p" % (sp["chat_id"], code))])
    rows.append([btn("⚖️ À la limite : %s" % ACTION_NAMES[st["warn_action"]], "cy:%d:wa" % sp["chat_id"])])
    rows.append(back_row(sp["chat_id"]))
    return "\n".join(lines), kbd(*rows)


def page_wel(sp):
    c = sp["chat_id"]
    text = header(sp, "Accueil & règles") + ("👋 Bienvenue : %s · 🚪 Départ : %s · 🖼 Bannière : %s\n🔗 Boutons : <b>%d</b>"
                                              % (onoff(sp["settings"]["welcome"]), onoff(sp["settings"]["goodbye"]),
                                                 onoff(sp["settings"]["welcome_image"]), len(sp["settings"]["links"])))
    rows = toggle_rows(sp, ["wl", "gb", "wi"], "wel")
    rows += [[btn("✏️ Message d'accueil", "ed:%d:wel" % c), btn("👁 Aperçu", "pv:%d:w" % c)],
             [btn("✏️ Règles", "ed:%d:rul" % c), btn("👁 Voir les règles", "pv:%d:r" % c)],
             [btn("✏️ Message de départ", "ed:%d:gbt" % c), btn("🔗 Boutons de liens", "ed:%d:lnk" % c)],
             back_row(c)]
    return text, kbd(*rows)


def page_lst(sp):
    c, lst = sp["chat_id"], sp["lists"]
    text = header(sp, "Filtres & listes") + ("🤬 Mots interdits : <b>%d</b>\n✅ Liens autorisés : <b>%d</b>\n🚫 Liens interdits : <b>%d</b>\n🔎 Filtres auto : <b>%d</b>"
                                              % (len(lst["badword"]), len(lst["whitelist"]), len(lst["blacklist"]), len(lst["filter"])))
    rows = [[btn("➕ Mot interdit", "ed:%d:bwa" % c), btn("➖ Retirer", "ed:%d:bwd" % c)],
            [btn("➕ Lien autorisé", "ed:%d:wla" % c), btn("➖ Retirer", "ed:%d:wld" % c)],
            [btn("➕ Lien interdit", "ed:%d:bla" % c), btn("➖ Retirer", "ed:%d:bld" % c)],
            [btn("➕ Filtre auto", "ed:%d:fta" % c), btn("➖ Retirer", "ed:%d:ftd" % c)],
            [btn("📋 Voir tout", "pg:%d:lsv" % c)], back_row(c)]
    return text, kbd(*rows)


def page_lsv(sp):
    lst = sp["lists"]
    j = lambda s: escape(", ".join(sorted(s))) if s else "—"
    text = (header(sp, "Listes") + "🤬 <b>Mots interdits</b>\n%s\n\n✅ <b>Liens autorisés</b>\n%s\n\n🚫 <b>Liens interdits</b>\n%s\n\n🔎 <b>Filtres</b>\n%s"
            % (j(lst["badword"]), j(lst["whitelist"]), j(lst["blacklist"]),
               escape("\n".join("%s ➜ %s" % (k, short(v, 40)) for k, v in sorted(lst["filter"].items()))) or "—"))
    return text[:3900], kbd(back_row(sp["chat_id"], "lst"))


def page_team(sp):
    c = sp["chat_id"]
    ids = sorted(sp["lists"]["mod"])
    names = {}
    if ids:
        with db_tx() as conn:
            for r in conn.execute("SELECT DISTINCT ON (user_id) user_id, first_name, username FROM activity WHERE user_id = ANY(%s) "
                                  "ORDER BY user_id, last_seen DESC", (ids,)).fetchall():
                names[r["user_id"]] = r["first_name"] or r["username"] or str(r["user_id"])
    lines = ["• %s (<code>%d</code>)" % (escape(names.get(i, "membre")), i) for i in ids]
    text = header(sp, "Équipe") + ("Modérateurs autorisés :\n" + "\n".join(lines) if lines else "Aucun modérateur autorisé : toi seul peux sanctionner.") + \
        "\n\n<i>Un modérateur peut sanctionner et nettoyer, mais ne touche pas aux réglages.</i>"
    rows = [[btn("➕ Ajouter", "ed:%d:moda" % c), btn("➖ Retirer", "ed:%d:modd" % c)]] + toggle_rows(sp, ["ma"], "team") + [back_row(c)]
    return text, kbd(*rows)


def page_san(sp):
    c = sp["chat_id"]
    with db_tx() as conn:
        top = conn.execute("SELECT w.user_id, count(*) AS n, max(a.first_name) AS fn FROM warns w "
                           "LEFT JOIN activity a ON a.chat_id = w.chat_id AND a.user_id = w.user_id "
                           "WHERE w.chat_id=%s GROUP BY w.user_id ORDER BY n DESC LIMIT 5", (c,)).fetchall()
        last = conn.execute("SELECT action, target_id, reason, created_at FROM mod_log WHERE chat_id=%s AND action IN "
                            "('ban','mute','kick','warn','auto_ban','auto_mute','auto_kick') ORDER BY id DESC LIMIT 6", (c,)).fetchall()
    text = header(sp, "Sanctions") + "<b>Membres avertis</b>\n"
    rows = []
    if top:
        for r in top:
            text += "• %s : %d avert.\n" % (escape(r["fn"] or str(r["user_id"])), r["n"])
            rows.append([btn("♻️ Remettre à zéro : %s" % (r["fn"] or r["user_id"])[:20], "uw:%d:%d" % (c, r["user_id"]))])
    else:
        text += "Aucun avertissement.\n"
    text += "\n<b>Dernières sanctions</b>\n" + ("\n".join("• %s · %s · %s" % (ACTION_LABEL.get(r["action"], r["action"]), r["target_id"] or "—",
                                                                          fmt_dt(r["created_at"])) for r in last) or "Aucune.")
    rows.append(back_row(c))
    return text, kbd(*rows)


def page_ann(sp):
    c = sp["chat_id"]
    with db_tx() as conn:
        n = conn.execute("SELECT count(*) AS n FROM jobs WHERE kind IN ('post','recruit') AND status='pending' AND payload->>'chat_id' = %s", (str(c),)).fetchone()["n"]
    text = header(sp, "Annonces") + "Publie un message maintenant ou programme-le (une fois, chaque jour ou chaque semaine).\n⏰ Programmés : <b>%d</b>" % n
    return text, kbd([btn("📢 Publier maintenant", "ed:%d:ann" % c)], [btn("⏰ Programmer", "ed:%d:sch" % c)],
                     [btn("📅 Voir les programmés", "pg:%d:sjl" % c)], back_row(c))


def page_sjl(sp):
    c = sp["chat_id"]
    with db_tx() as conn:
        rows_ = conn.execute("SELECT id, kind, run_at, payload FROM jobs WHERE kind IN ('post','recruit') AND status='pending' AND payload->>'chat_id' = %s "
                             "ORDER BY run_at LIMIT 8", (str(c),)).fetchall()
    text = header(sp, "Programmés")
    rows = []
    for r in rows_:
        rep = r["payload"].get("repeat_min")
        text += "• %s%s\n  %s « %s »\n" % (fmt_dt(r["run_at"]), (" · tous les %s" % human_minutes(rep)) if rep else "",
                                          "🚀" if r["kind"] == "recruit" else "📝", escape(short(r["payload"].get("text") or "annonce de recrutement", 50)))
        rows.append([btn("🗑 Annuler #%d" % r["id"], "jc:%d:%d" % (r["id"], c))])
    if not rows_:
        text += "Aucune publication programmée."
    rows.append(back_row(c, "ann"))
    return text, kbd(*rows)


def page_log(sp, offset):
    c = sp["chat_id"]
    with db_tx() as conn:
        rows_ = conn.execute("SELECT action, actor_id, target_id, reason, created_at FROM mod_log WHERE chat_id=%s ORDER BY id DESC "
                             "LIMIT 9 OFFSET %s", (c, offset)).fetchall()
    more = len(rows_) > 8
    text = header(sp, "Journal") + ("\n".join("• <i>%s</i> · %s%s%s" % (
        fmt_dt(r["created_at"]), ACTION_LABEL.get(r["action"], r["action"]), (" · cible %s" % r["target_id"]) if r["target_id"] else "",
        (" · " + escape(short(r["reason"], 40))) if r["reason"] else "") for r in rows_[:8]) or "Journal vide.")
    nav = []
    if offset > 0:
        nav.append(btn("◀️", "pg:%d:log:%d" % (c, max(0, offset - 8))))
    if more:
        nav.append(btn("▶️", "pg:%d:log:%d" % (c, offset + 8)))
    return text, kbd(nav, back_row(c))


def page_sug(sp):
    c = sp["chat_id"]
    with db_tx() as conn:
        rows_ = conn.execute("SELECT id, user_name, text FROM suggestions WHERE chat_id=%s AND status='open' ORDER BY id LIMIT 5", (c,)).fetchall()
    text = header(sp, "Suggestions")
    rows = []
    for r in rows_:
        text += "#%d · %s : « %s »\n" % (r["id"], escape(r["user_name"] or "membre"), escape(short(r["text"], 80)))
        rows.append([btn("✅ #%d" % r["id"], "sg:%d:y" % r["id"]), btn("❌ #%d" % r["id"], "sg:%d:n" % r["id"])])
    if not rows_:
        text += "Aucune suggestion en attente."
    rows.append(back_row(c))
    return text, kbd(*rows)


def page_inv(sp):
    c = sp["chat_id"]
    inv = sp["settings"].get("invites") or []
    with db_tx() as conn:
        stats = conn.execute("SELECT source, status, count(*) AS n FROM join_requests WHERE chat_id=%s GROUP BY source, status", (c,)).fetchall()
    by = {}
    for r in stats:
        by.setdefault(r["source"], {})[r["status"]] = r["n"]
    text = header(sp, "Recrutement") + ("Un lien par canal, avec <b>demande d'adhésion</b> : chaque personne reçoit un message du bot, "
                                         "accepte les règles et entre automatiquement. Les robots sont filtrés.\n\n")
    rows = []
    if not inv:
        text += "Aucun lien pour l'instant."
        rows.append([btn("➕ Créer les liens VF et VOSTFR", "iv:%d:setup" % c)])
    for i, l in enumerate(inv):
        d = by.get(l["n"], {})
        text += "🔗 <b>%s</b>\n%s\nDemandes : %d · entrées : %d · expirées : %d\n\n" % (
            escape(l["n"]), escape(l["u"]), sum(d.values()), d.get("approved", 0), d.get("expired", 0))
        rows.append([btn("♻️ Régénérer « %s »" % l["n"][:18], "ir:%d:%d" % (c, i))])
    if inv:
        rows.append([btn("➕ Autre lien", "ed:%d:inva" % c)])
    rows += toggle_rows(sp, ["ja"], "inv") + [back_row(c)]
    return text, kbd(*rows)


def _groups():
    return [s for s in all_spaces() if s["active"] and s["type"] == "group"]


def _link_for(gsp, channel_title):
    inv = gsp["settings"].get("invites") or []
    for i in inv:
        if i["n"].upper() in channel_title.upper().replace("VOSTFR", "VOSTFR "):
            return i["n"]
    return inv[0]["n"] if inv else None


def page_rec(sp):
    c = sp["chat_id"]
    d = sp["settings"].get("recruit") or {}
    g = space_get(d["group"]) if d.get("group") else None
    text = header(sp, "Annonce du groupe") + ("Groupe cible : <b>%s</b>\nLien : <b>%s</b>\nTexte : %s\n\n"
                                              "L'annonce contient une image, ton texte et un bouton « Rejoindre le groupe »."
                                              % (escape(g["title"]) if g else "—", escape(d.get("link") or "—"),
                                                 "personnalisé" if d.get("text") else "modèle accrocheur par défaut"))
    rows = [[btn("🎯 Groupe cible", "pg:%d:recg" % c), btn("🔗 Lien", "pg:%d:recl" % c)],
            [btn("✏️ Texte", "ed:%d:rect" % c), btn("👁 Aperçu", "pv:%d:p" % c)]]
    if g and d.get("link"):
        rows += [[btn("🚀 Publier", "rc:%d:0" % c), btn("📌 Publier + épingler", "rc:%d:1" % c)],
                 [btn("⏰ Programmer / répéter", "ed:%d:recs" % c)]]
    rows += [[btn("📅 Programmés", "pg:%d:sjl" % c)], back_row(c)]
    return text, kbd(*rows)


def page_recg(sp):
    c = sp["chat_id"]
    gs = _groups()
    text = header(sp, "Groupe cible") + ("Choisis le groupe à annoncer." if gs else "Aucun groupe géré pour l'instant : ajoute-moi d'abord dans ton groupe.")
    rows = [[btn("🪐 %s" % g["title"][:40], "rg:%d:%d" % (c, g["chat_id"]))] for g in gs]
    rows.append(back_row(c, "rec"))
    return text, kbd(*rows)


def page_recl(sp):
    c = sp["chat_id"]
    d = sp["settings"].get("recruit") or {}
    g = space_get(d["group"]) if d.get("group") else None
    inv = (g["settings"].get("invites") if g else None) or []
    text = header(sp, "Lien d'invitation") + ("Choisis le lien utilisé par le bouton." if inv else "Choisis d'abord un groupe qui a des liens (menu Recrutement du groupe).")
    rows = [[btn("🔗 %s" % i["n"], "rl:%d:%d" % (c, k))] for k, i in enumerate(inv)]
    rows.append(back_row(c, "rec"))
    return text, kbd(*rows)


POOL_EVERY = [(360, "6 h"), (720, "12 h"), (1440, "24 h"), (2880, "48 h"), (10080, "7 j")]


def page_pool(sp):
    st, c = sp["settings"], sp["chat_id"]
    n = len(sp["lists"]["pool"])
    text = header(sp, "Contenu régulier") + ("Le bot publie tout seul un message tiré au hasard dans ta liste (questions, défis, rappels…).\n\n"
                                              "Statut : %s%s\nMessages dans la liste : <b>%d</b>" % (
                                                  "✅ actif" if st["pool_on"] else "❌ arrêté",
                                                  (" · toutes les %s" % human_minutes(st["pool_every"])) if st["pool_on"] else "", n))
    rows = [[btn("%s Messages automatiques" % onoff(st["pool_on"]), "po:%d:%d" % (c, 0 if st["pool_on"] else 1))],
            [btn(("• " if st["pool_every"] == m else "") + lab, "pf:%d:%d" % (c, m)) for m, lab in POOL_EVERY[:3]],
            [btn(("• " if st["pool_every"] == m else "") + lab, "pf:%d:%d" % (c, m)) for m, lab in POOL_EVERY[3:]],
            [btn("➕ Ajouter des messages", "ed:%d:poola" % c), btn("📥 Idées prêtes", "pd:%d" % c)],
            [btn("🎲 Publier un message maintenant", "pn:%d" % c)],
            [btn("🗑 Tout effacer", "pc:%d" % c)], back_row(c)]
    return text, kbd(*rows)


def render_page(sp, page, arg=None):
    if page == "mod":
        return page_mod(sp)
    if page == "par":
        return page_par(sp)
    if page == "wel":
        return page_wel(sp)
    if page == "lst":
        return page_lst(sp)
    if page == "lsv":
        return page_lsv(sp)
    if page == "team":
        return page_team(sp)
    if page == "san":
        return page_san(sp)
    if page == "ann":
        return page_ann(sp)
    if page == "sjl":
        return page_sjl(sp)
    if page == "sta":
        return stats_text(sp), kbd([btn("🔄 Actualiser", "pg:%d:sta" % sp["chat_id"])], back_row(sp["chat_id"]))
    if page == "log":
        return page_log(sp, int(arg or 0))
    if page == "sug":
        return page_sug(sp)
    if page == "inv":
        return page_inv(sp)
    if page == "rec":
        return page_rec(sp)
    if page == "recg":
        return page_recg(sp)
    if page == "recl":
        return page_recl(sp)
    if page == "pool":
        return page_pool(sp)
    return space_page(sp)


# ---------- affichage (modifie le message du bouton) ----------

def panel_show(cb, text, kb):
    msg = cb["message"]
    if msg.get("photo"):                 # la bannière du menu : on la remplace par une page texte
        try:
            tg_call("deleteMessage", chat_id=msg["chat"]["id"], message_id=msg["message_id"])
        except TelegramError:
            pass
        return tg_send(msg["chat"]["id"], text, kb)
    return tg_edit(msg["chat"]["id"], msg["message_id"], text, kb)


STATE_PROMPTS = {
    "wel": ("Envoie le <b>nouveau message d'accueil</b>.\nVariables : {nom} {prenom} {groupe}", "welcome"),
    "rul": ("Envoie les <b>nouvelles règles</b> (plusieurs lignes possibles).", "rules"),
    "gbt": ("Envoie le <b>message de départ</b>. Variables : {nom} {prenom} {groupe}", "goodbye"),
    "bwa": ("Envoie les <b>mots interdits à ajouter</b> (séparés par une virgule ou un retour à la ligne).", None),
    "bwd": ("Envoie les <b>mots à retirer</b> de la liste.", None),
    "wla": ("Envoie les <b>liens ou domaines autorisés</b> (ex. <code>t.me/MonCanal</code>, <code>youtube.com</code>).", None),
    "wld": ("Envoie les <b>liens à retirer</b> des autorisés.", None),
    "bla": ("Envoie les <b>liens ou domaines interdits</b> (toujours bloqués).", None),
    "bld": ("Envoie les <b>liens à retirer</b> des interdits.", None),
    "fta": ("Envoie le filtre sous la forme : <code>mot ➜ réponse automatique</code>\n(ex. <code>règles ➜ Tape /rules</code>)", None),
    "ftd": ("Envoie le <b>mot du filtre à supprimer</b>.", None),
    "moda": ("Envoie l'<b>ID</b> ou le <b>@pseudo</b> du futur modérateur, ou <b>transfère-moi un de ses messages</b>.", None),
    "modd": ("Envoie l'<b>ID</b> ou le <b>@pseudo</b> du modérateur à retirer.", None),
    "lnk": ("Envoie les <b>boutons de liens</b> de l'accueil, un par ligne :\n<code>Canal VOSTFR | https://t.me/...</code>\n<code>Canal VF | https://t.me/...</code>\n(Ces liens deviennent automatiquement autorisés.)", None),
    "ann": ("Envoie le <b>texte de l'annonce</b> (HTML autorisé : &lt;b&gt;gras&lt;/b&gt;).", None),
    "sch": ("Quand publier ? Exemples : <code>+2h</code> · <code>18:30</code> · <code>20/12 18:30</code>", None),
    "inva": ("Envoie le <b>nom</b> du nouveau lien d'invitation (ex. <code>Affiches</code>, 32 caractères max).", None),
    "rect": ("Envoie le <b>texte de l'annonce</b> (HTML autorisé, 900 caractères max).\nVariables : {groupe} {canal}", None),
    "recs": ("Quand publier l'annonce ? Exemples : <code>+2h</code> · <code>18:30</code> · <code>20/12 18:30</code>", None),
    "poola": ("Envoie les <b>messages à ajouter</b>. Sépare-les par une ligne contenant seulement <code>---</code>.", None),
}
STATE_BACK = {"wel": "wel", "rul": "wel", "gbt": "wel", "bwa": "lst", "bwd": "lst", "wla": "lst", "wld": "lst", "bla": "lst", "bld": "lst",
              "fta": "lst", "ftd": "lst", "moda": "team", "modd": "team", "lnk": "wel", "ann": "ann", "sch": "ann",
              "inva": "inv", "rect": "rec", "recs": "rec", "poola": "pool"}


def start_state(cb, chat_id, kind):
    state_set(OWNER_ID, kind, {"chat_id": chat_id})
    text, _f = STATE_PROMPTS[kind]
    tg_answer(cb["id"])
    panel_show(cb, text + "\n\n<i>Envoie /annuler pour abandonner.</i>", kbd([btn("✖️ Annuler", "xx:%d:%s" % (chat_id, STATE_BACK[kind]))]))


def _words(s):
    return [x.strip() for x in re.split(r"[,\n]", s) if x.strip()]


def finish_input(chat_id, kind, text):
    state_clear(OWNER_ID)
    tg_send(OWNER_ID, text, kbd(back_row(chat_id, STATE_BACK[kind])))


def resolve_user_text(msg):
    """Identifiant d'un membre depuis un message transféré, un ID ou un @pseudo."""
    f = msg.get("forward_from") or ((msg.get("forward_origin") or {}).get("sender_user"))
    if f:
        return f["id"]
    t = (msg.get("text") or "").strip()
    if t.lstrip("-").isdigit():
        return int(t)
    if t.startswith("@"):
        r = db_exec_one("SELECT user_id FROM activity WHERE lower(username)=lower(%s) ORDER BY last_seen DESC LIMIT 1", (t[1:],))
        return r["user_id"] if r else None
    return None


def handle_state_input(msg, kind, data):
    chat_id = data.get("chat_id")
    sp = space_get(chat_id, force=True) if chat_id else None
    text = (msg.get("text") or "").strip()
    if not sp:
        state_clear(OWNER_ID)
        return tg_send(OWNER_ID, "Cet espace n'existe plus. /admin pour recommencer.")
    c = chat_id
    if kind in ("wel", "rul", "gbt"):
        space_text(c, STATE_PROMPTS[kind][1], text)
        return finish_input(c, kind, "✅ Texte enregistré.")
    if kind in ("bwa", "bwd", "wla", "wld", "bla", "bld"):
        lk = {"bw": "badword", "wl": "whitelist", "bl": "blacklist"}[kind[:2]]
        words = _words(text)
        if kind.endswith("a"):
            for w in words:
                list_add(c, lk, norm(w) if lk == "badword" else norm_link(w))
            return finish_input(c, kind, "✅ %d élément(s) ajouté(s)." % len(words))
        n = sum(list_del(c, lk, norm(w) if lk == "badword" else norm_link(w)) for w in words)
        return finish_input(c, kind, "✅ %d élément(s) retiré(s)." % n)
    if kind == "fta":
        m = re.split(r"\s*(?:➜|->|=>)\s*", text, maxsplit=1)
        if len(m) != 2 or not m[0].strip() or not m[1].strip():
            return tg_send(OWNER_ID, "Format : <code>mot ➜ réponse</code>. Réessaie ou /annuler.")
        list_add(c, "filter", m[0].strip().lower(), m[1].strip())
        return finish_input(c, kind, "✅ Filtre « %s » ajouté." % escape(m[0].strip()))
    if kind == "ftd":
        n = list_del(c, "filter", text.lower())
        return finish_input(c, kind, "✅ Filtre supprimé." if n else "Filtre introuvable.")
    if kind in ("moda", "modd"):
        uid = resolve_user_text(msg)
        if not uid:
            return tg_send(OWNER_ID, "Je ne trouve pas ce membre. Envoie son ID, ou transfère-moi un de ses messages.")
        if kind == "moda":
            list_add(c, "mod", str(uid))
            return finish_input(c, kind, "✅ <code>%d</code> est modérateur." % uid)
        n = list_del(c, "mod", str(uid))
        return finish_input(c, kind, "✅ Retiré." if n else "Cette personne n'était pas modératrice.")
    if kind == "lnk":
        links, bad = [], []
        for line in text.split("\n"):
            if "|" in line:
                t, u = [x.strip() for x in line.split("|", 1)]
                if t and re.match(r"^https?://", u):
                    links.append({"t": t[:30], "u": u})
                    continue
            if line.strip():
                bad.append(line)
        if bad or not links:
            return tg_send(OWNER_ID, "Format : <code>Texte | https://lien</code> (un par ligne). Réessaie ou /annuler.")
        space_set(c, links=links)
        for l in links:
            list_add(c, "whitelist", norm_link(l["u"]))
        return finish_input(c, kind, "✅ %d bouton(s) enregistré(s)." % len(links))
    if kind == "ann":
        if not text:
            return tg_send(OWNER_ID, "Envoie le texte de l'annonce.")
        state_set(OWNER_ID, "ann_ok", {"chat_id": c, "text": text})
        return tg_send(OWNER_ID, "👁 <b>Aperçu</b>\n%s\n%s\n\nPublier dans <b>%s</b> ?" % (LINE, text, escape(sp["title"])),
                       kbd([btn("📢 Publier", "pub:%d:0" % c), btn("📌 Publier + épingler", "pub:%d:1" % c)],
                           [btn("✖️ Annuler", "xx:%d:ann" % c)]))
    if kind == "sch":
        when = parse_when(text)
        if not when:
            return tg_send(OWNER_ID, "Date non comprise. Exemples : <code>+2h</code> · <code>18:30</code> · <code>20/12 18:30</code>")
        state_set(OWNER_ID, "sch2", {"chat_id": c, "when": when.isoformat()})
        return tg_send(OWNER_ID, "⏰ Publication prévue le <b>%s</b>.\nEnvoie maintenant le <b>texte</b> à publier." % fmt_dt(when))
    if kind == "inva":
        try:
            inv = list(sp["settings"].get("invites") or [])
            inv.append({"n": text[:32], "u": invite_create(c, text)})
            space_set(c, invites=inv)
        except TelegramError as e:
            return tg_send(OWNER_ID, "❌ %s\n(Il me faut le droit « Inviter des utilisateurs » dans ce groupe.)" % escape(friendly_error(e)))
        return finish_input(c, kind, "✅ Lien « %s » créé." % escape(text[:32]))
    if kind == "rect":
        if len(re.sub(r"<[^>]+>", "", text)) > 900:
            return tg_send(OWNER_ID, "Texte trop long (900 caractères visibles max). Raccourcis-le ou /annuler.")
        d = dict(sp["settings"].get("recruit") or {})
        d["text"] = text
        space_set(c, recruit=d)
        return finish_input(c, kind, "✅ Texte de l'annonce enregistré.")
    if kind == "recs":
        when = parse_when(text)
        if not when:
            return tg_send(OWNER_ID, "Date non comprise. Exemples : <code>+2h</code> · <code>18:30</code> · <code>20/12 18:30</code>")
        state_set(OWNER_ID, "recs2", {"chat_id": c, "when": when.isoformat()})
        return tg_send(OWNER_ID, "⏰ Annonce prévue le <b>%s</b>. Répéter ?" % fmt_dt(when), kbd(
            [btn("1️⃣ Une fois", "rcs:%d:0" % c)], [btn("📆 Chaque semaine", "rcs:%d:10080" % c), btn("🗓 Tous les 3 jours", "rcs:%d:4320" % c)],
            [btn("✖️ Annuler", "xx:%d:rec" % c)]))
    if kind == "poola":
        msgs = [m.strip() for m in re.split(r"\n\s*---\s*\n", text) if m.strip()]
        for m in msgs:
            list_add(c, "pool", m[:1000])
        return finish_input(c, kind, "✅ %d message(s) ajouté(s)." % len(msgs))
    if kind == "sch2":
        state_set(OWNER_ID, "sch3", {"chat_id": c, "when": data["when"], "text": text})
        return tg_send(OWNER_ID, "Répéter cette publication ?", kbd(
            [btn("1️⃣ Une seule fois", "sc:%d:0" % c)], [btn("📆 Chaque jour", "sc:%d:1440" % c), btn("🗓 Chaque semaine", "sc:%d:10080" % c)],
            [btn("✖️ Annuler", "xx:%d:ann" % c)]))
    tg_send(OWNER_ID, "Utilise les boutons ci-dessus, ou /annuler.")


# ---------- clics du panneau (propriétaire) ----------

def panel_callback(cb, data):
    p = data.split(":")
    k = p[0]
    if k == "noop":
        return tg_answer(cb["id"])
    if k == "m":
        tg_answer(cb["id"])
        if p[1] == "main":
            state_clear(OWNER_ID)
            return panel_show(cb, *main_menu())
        if p[1] == "spaces":
            return panel_show(cb, *spaces_page())
        if p[1] == "help":
            return panel_show(cb, help_text(3), kbd([btn("⬅️ Menu", "m:main")]))
        return
    chat_id = int(p[1]) if len(p) > 1 and p[1].lstrip("-").isdigit() else None
    sp = space_get(chat_id, force=True) if chat_id else None
    if k not in ("jc", "uw", "sg", "rp") and not sp:
        return tg_answer(cb["id"], "Espace introuvable.")
    if k == "sp":
        tg_answer(cb["id"])
        return panel_show(cb, *space_page(sp))
    if k == "pg":
        tg_answer(cb["id"])
        return panel_show(cb, *render_page(sp, p[2], p[3] if len(p) > 3 else None))
    if k == "tg":
        key, label = TOGGLES[p[2]]
        new = not sp["settings"][key]
        space_set(chat_id, **{key: new})
        with db_tx() as conn:
            log_action(conn, chat_id, OWNER_ID, None, "set_" + key, "on" if new else "off")
        tg_answer(cb["id"], "%s %s" % (label, "activé" if new else "désactivé"))
        return panel_show(cb, *render_page(space_get(chat_id, force=True), p[3]))
    if k == "st":
        key, label, lo, hi, step, presets, _f = PARAMS[p[2]]
        cur = sp["settings"][key]
        if presets:
            nxt = [x for x in presets if x > cur][:1] if p[3] == "p" else [x for x in presets if x < cur][-1:]
            new = nxt[0] if nxt else cur
        else:
            new = cur + step if p[3] == "p" else cur - step
        new = max(lo, min(hi, new))
        if new != cur:
            space_set(chat_id, **{key: new})
        tg_answer(cb["id"], "%s : %s" % (label, fmt_param(p[2], new)))
        return panel_show(cb, *page_par(space_get(chat_id, force=True)))
    if k == "cy":
        cur = sp["settings"]["warn_action"]
        space_set(chat_id, warn_action=WARN_ACTIONS[(WARN_ACTIONS.index(cur) + 1) % 3])
        tg_answer(cb["id"])
        return panel_show(cb, *page_par(space_get(chat_id, force=True)))
    if k == "ed":
        return start_state(cb, chat_id, p[2])
    if k == "xx":
        state_clear(OWNER_ID)
        tg_answer(cb["id"], "Annulé")
        return panel_show(cb, *render_page(sp, p[2]))
    if k == "pv":
        tg_answer(cb["id"])
        if p[2] == "p":
            d = sp["settings"].get("recruit") or {}
            g = space_get(d.get("group") or 0)
            url = invite_url(g, d.get("link")) if g else None
            if not url:
                return tg_send(cb["message"]["chat"]["id"], "Choisis d'abord le groupe et le lien (boutons « Groupe cible » et « Lien »).")
            text = (d.get("text") or DEFAULT_RECRUIT).replace("{groupe}", escape(g["title"])).replace("{canal}", escape(sp["title"]))
            return send_image(cb["message"]["chat"]["id"], "recruit", text, kbd([btn("🚀 Rejoindre le groupe", url=url)]))
        if p[2] == "w":
            text = "👁 <b>Aperçu de l'accueil</b>\n%s\n%s" % (LINE, fill(sp["welcome"] or DEFAULT_WELCOME, sp, cb["from"]))
            return tg_send(cb["message"]["chat"]["id"], text, welcome_buttons(sp))
        return tg_send(cb["message"]["chat"]["id"], "📜 <b>Règles</b>\n%s\n%s" % (LINE, sp["rules"] or DEFAULT_RULES))
    if k == "lk":
        ok, err = attempt(lock_group, chat_id, 0) if p[2] == "1" else attempt(unlock_group, chat_id)
        tg_answer(cb["id"], ("🔒 Groupe fermé" if p[2] == "1" else "🔓 Groupe rouvert") if ok else err, not ok)
        if ok:
            with db_tx() as conn:
                log_action(conn, chat_id, OWNER_ID, None, "lock" if p[2] == "1" else "unlock")
        return panel_show(cb, *space_page(space_get(chat_id, force=True)))
    if k == "pub":
        kind, data_ = state_get(OWNER_ID)
        if kind != "ann_ok" or data_.get("chat_id") != chat_id:
            return tg_answer(cb["id"], "Brouillon expiré. Recommence l'annonce.", True)
        state_clear(OWNER_ID)
        try:
            m = tg_send(chat_id, data_["text"])
            if p[2] == "1":
                attempt(tg_call, "pinChatMessage", chat_id=chat_id, message_id=m["message_id"], disable_notification=False)
        except TelegramError as e:
            tg_answer(cb["id"], friendly_error(e), True)
            return
        with db_tx() as conn:
            log_action(conn, chat_id, OWNER_ID, None, "announce", short(data_["text"], 80))
        tg_answer(cb["id"], "✅ Publié")
        return panel_show(cb, "✅ Annonce publiée dans <b>%s</b>." % escape(sp["title"]), kbd(back_row(chat_id, "ann")))
    if k == "sc":
        kind, data_ = state_get(OWNER_ID)
        if kind != "sch3" or data_.get("chat_id") != chat_id:
            return tg_answer(cb["id"], "Brouillon expiré. Recommence.", True)
        state_clear(OWNER_ID)
        when = datetime.fromisoformat(data_["when"])
        rep = int(p[2])
        with db_tx() as conn:
            job_add(conn, "post", {"chat_id": chat_id, "text": data_["text"], "pin": False, "repeat_min": rep}, at=when)
            log_action(conn, chat_id, OWNER_ID, None, "schedule", fmt_dt(when))
        tg_answer(cb["id"], "⏰ Programmé")
        return panel_show(cb, "⏰ Publication programmée pour le <b>%s</b>%s." % (fmt_dt(when), (" · répétée tous les %s" % human_minutes(rep)) if rep else ""),
                          kbd(back_row(chat_id, "ann")))
    if k == "jc":
        jid = int(p[1])
        with db_tx() as conn:
            conn.execute("UPDATE jobs SET status='failed' WHERE id=%s AND status='pending'", (jid,))
        tg_answer(cb["id"], "Annulé")
        sp2 = space_get(int(p[2]), force=True)
        return panel_show(cb, *page_sjl(sp2)) if sp2 else None
    if k == "uw":
        uid = int(p[2])
        with db_tx() as conn:
            conn.execute("DELETE FROM warns WHERE chat_id=%s AND user_id=%s", (chat_id, uid))
            log_action(conn, chat_id, OWNER_ID, uid, "unwarn_all")
        tg_answer(cb["id"], "Avertissements remis à zéro")
        return panel_show(cb, *page_san(sp))
    if k == "sg":
        return cb_suggestion(cb, int(p[1]), p[2])
    if k == "iv":
        try:
            invites_setup(sp)
        except TelegramError as e:
            return tg_answer(cb["id"], friendly_error(e) + " (droit « Inviter des utilisateurs » requis)", True)
        tg_answer(cb["id"], "✅ Liens créés")
        return panel_show(cb, *page_inv(space_get(chat_id, force=True)))
    if k == "ir":
        try:
            invite_regen(sp, int(p[2]))
        except (TelegramError, IndexError) as e:
            return tg_answer(cb["id"], friendly_error(e) if isinstance(e, TelegramError) else "Lien introuvable", True)
        tg_answer(cb["id"], "♻️ Nouveau lien créé")
        return panel_show(cb, *page_inv(space_get(chat_id, force=True)))
    if k == "rg":
        g = space_get(int(p[2]), force=True)
        d = dict(sp["settings"].get("recruit") or {})
        d["group"] = int(p[2])
        d["link"] = _link_for(g, sp["title"]) if g else None
        space_set(chat_id, recruit=d)
        tg_answer(cb["id"], "Groupe choisi")
        return panel_show(cb, *page_rec(space_get(chat_id, force=True)))
    if k == "rl":
        d = dict(sp["settings"].get("recruit") or {})
        g = space_get(d.get("group") or 0)
        inv = (g["settings"].get("invites") if g else None) or []
        if int(p[2]) < len(inv):
            d["link"] = inv[int(p[2])]["n"]
            space_set(chat_id, recruit=d)
        tg_answer(cb["id"], "Lien choisi")
        return panel_show(cb, *page_rec(space_get(chat_id, force=True)))
    if k == "rc":
        try:
            recruit_post(sp, sp["settings"].get("recruit") or {}, p[2] == "1")
        except TelegramError as e:
            return tg_answer(cb["id"], friendly_error(e), True)
        tg_answer(cb["id"], "✅ Annonce publiée")
        return panel_show(cb, "✅ Annonce publiée dans <b>%s</b>." % escape(sp["title"]), kbd(back_row(chat_id, "rec")))
    if k == "rcs":
        kind, data_ = state_get(OWNER_ID)
        if kind != "recs2" or data_.get("chat_id") != chat_id:
            return tg_answer(cb["id"], "Brouillon expiré. Recommence.", True)
        state_clear(OWNER_ID)
        when = datetime.fromisoformat(data_["when"])
        d = dict(sp["settings"].get("recruit") or {})
        d.update({"chat_id": chat_id, "pin": True, "repeat_min": int(p[2])})
        with db_tx() as conn:
            job_add(conn, "recruit", d, at=when)
            log_action(conn, chat_id, OWNER_ID, None, "schedule", "recrutement " + fmt_dt(when))
        tg_answer(cb["id"], "⏰ Programmé")
        return panel_show(cb, "⏰ Annonce programmée pour le <b>%s</b>%s." % (fmt_dt(when), (" · répétée tous les %s" % human_minutes(int(p[2]))) if int(p[2]) else ""),
                          kbd(back_row(chat_id, "rec")))
    if k == "po":
        if p[2] == "1":
            if not sp["lists"]["pool"]:
                return tg_answer(cb["id"], "Ajoute d'abord des messages dans la liste.", True)
            space_set(chat_id, pool_on=True)
            pool_schedule(chat_id, sp["settings"]["pool_every"])
        else:
            space_set(chat_id, pool_on=False)
            pool_cancel(chat_id)
        tg_answer(cb["id"], "Messages automatiques " + ("activés" if p[2] == "1" else "arrêtés"))
        return panel_show(cb, *page_pool(space_get(chat_id, force=True)))
    if k == "pf":
        every = int(p[2])
        space_set(chat_id, pool_every=every)
        if sp["settings"]["pool_on"]:
            pool_schedule(chat_id, every)
        tg_answer(cb["id"], "Fréquence : %s" % human_minutes(every))
        return panel_show(cb, *page_pool(space_get(chat_id, force=True)))
    if k == "pd":
        for m in POOL_IDEAS:
            list_add(chat_id, "pool", m)
        tg_answer(cb["id"], "%d idées ajoutées" % len(POOL_IDEAS))
        return panel_show(cb, *page_pool(space_get(chat_id, force=True)))
    if k == "pc":
        with db_tx() as conn:
            conn.execute("DELETE FROM space_lists WHERE chat_id=%s AND kind='pool'", (chat_id,))
        space_forget(chat_id)
        tg_answer(cb["id"], "Liste effacée")
        return panel_show(cb, *page_pool(space_get(chat_id, force=True)))
    if k == "pn":
        try:
            m = pool_publish(sp)
        except TelegramError as e:
            return tg_answer(cb["id"], friendly_error(e), True)
        return tg_answer(cb["id"], "🎲 Publié" if m else "La liste est vide.", not m)
    tg_answer(cb["id"])


def cb_suggestion(cb, sid, act):
    with db_tx() as conn:
        r = conn.execute("UPDATE suggestions SET status=%s, decided_by=%s WHERE id=%s AND status='open' RETURNING *",
                         ("accepted" if act == "y" else "refused", cb["from"]["id"], sid)).fetchone()
    if not r:
        return tg_answer(cb["id"], "Déjà traitée.")
    tg_answer(cb["id"], "Suggestion %s" % ("acceptée ✅" if act == "y" else "refusée ❌"))
    who = '<a href="tg://user?id=%d">%s</a>' % (r["user_id"], escape(r["user_name"] or "membre"))
    if act == "y":
        txt = "✅ <b>Suggestion #%d acceptée !</b>\n%s\n%s, ta proposition « %s » a été retenue. Merci ! 🌠" % (sid, LINE, who, escape(short(r["text"], 120)))
    else:
        txt = "💬 Suggestion #%d : %s, ta proposition « %s » n'a pas été retenue pour le moment. Merci de participer !" % (sid, who, escape(short(r["text"], 120)))
    try:
        tg_send(r["chat_id"], txt)
    except TelegramError:
        pass
    try:
        if cb["message"]["chat"]["id"] == OWNER_ID and "Suggestion #" in (cb["message"].get("text") or ""):
            tg_edit(cb["message"]["chat"]["id"], cb["message"]["message_id"],
                    "💡 Suggestion #%d · %s" % (sid, "✅ acceptée" if act == "y" else "❌ refusée"))
        elif cb["message"]["chat"]["id"] == OWNER_ID:
            pass
    except TelegramError:
        pass


def cb_report(cb, rid, act):
    with db_tx() as conn:
        r = conn.execute("SELECT * FROM reports WHERE id=%s", (rid,)).fetchone()
    if not r:
        return tg_answer(cb["id"], "Signalement introuvable.")
    sp = space_get(r["chat_id"])
    if not sp or level(sp, cb["from"]["id"]) < 2:
        return tg_answer(cb["id"], "⛔ Réservé aux modérateurs.", True)
    with db_tx() as conn:
        done = conn.execute("UPDATE reports SET status=%s, handled_by=%s WHERE id=%s AND status='open' RETURNING id",
                            ("done", cb["from"]["id"], rid)).fetchone()
    if not done:
        return tg_answer(cb["id"], "Déjà traité par un autre modérateur.")
    result = "ignoré"
    if act in ("w", "d", "b"):
        try:
            tg_delete(r["chat_id"], [r["message_id"]])
        except Exception:  # noqa: BLE001
            pass
        result = "message supprimé"
    if act == "w":
        n, limit, sanction = warn_add(sp, r["target_id"], cb["from"]["id"], "signalement #%d" % rid)
        result += " + avertissement %d/%d" % (n, limit)
    elif act == "b":
        ok, err = attempt(san_ban, r["chat_id"], r["target_id"], 0)
        result += " + " + ("banni" if ok else "bannissement impossible (%s)" % err)
        with db_tx() as conn:
            log_action(conn, r["chat_id"], cb["from"]["id"], r["target_id"], "ban", "signalement #%d" % rid)
    tg_answer(cb["id"], "Signalement traité : " + result, True)
    try:
        tg_edit(cb["message"]["chat"]["id"], cb["message"]["message_id"], "🚨 Signalement #%d · ✅ %s (par %s)" % (rid, result, uname(cb["from"])))
    except TelegramError:
        pass


def handle_private(msg):
    """Conversation privée : réservée au propriétaire. Les autres personnes sont ignorées."""
    user = msg.get("from")
    if not user or not OWNER_ID or user["id"] != OWNER_ID:
        return
    text = (msg.get("text") or "").strip()
    chat_id = msg["chat"]["id"]
    if text.startswith("/"):
        cmd, _, args = text.partition(" ")
        cmd = cmd[1:].split("@")[0].lower()
        args = args.strip()
        if cmd == "start":
            state_clear(OWNER_ID)
            if args.startswith("sp_"):
                try:
                    sp = space_get(int(args[3:]), force=True)
                except ValueError:
                    sp = None
                if sp:
                    return tg_send(chat_id, *space_page(sp))
            t, kb = main_menu()
            return send_banner(chat_id, t, kb)
        if cmd in ("admin", "panel", "menu"):
            state_clear(OWNER_ID)
            return tg_send(chat_id, *spaces_page())
        if cmd in ("help", "aide"):
            return tg_send(chat_id, help_text(3))
        if cmd == "annuler":
            state_clear(OWNER_ID)
            return tg_send(chat_id, "✖️ Saisie annulée. /admin pour continuer.")
        if cmd == "id":
            return tg_send(chat_id, "🆔 Ton identifiant : <code>%d</code>" % user["id"])
        if cmd in COMMANDS or cmd in ("start", "help"):
            return tg_send(chat_id, PRIVATE_HINT)
        return
    kind, data = state_get(OWNER_ID)
    if kind:
        return handle_state_input(msg, kind, data)
    tg_send(chat_id, "🌌 Utilise /admin pour ouvrir le panneau.")


# ======================================================================
# 10. AIGUILLAGE DES ÉVÉNEMENTS ET POINT D'ENTRÉE VERCEL
# ======================================================================

_seen_ids = []


def seen_locally(update_id):
    if update_id in _seen_ids:
        return True
    _seen_ids.append(update_id)
    if len(_seen_ids) > 3000:
        del _seen_ids[:1000]
    return False


def first_time(update_id):
    """Anti-doublon fiable (base de données) pour les commandes, clics et événements."""
    if getattr(_local, "retry", False):
        return True
    return db_exec_one("INSERT INTO processed_updates (update_id) VALUES (%s) ON CONFLICT DO NOTHING RETURNING update_id",
                       (update_id,)) is not None


def split_command(text):
    parts = re.split(r"\s", text, maxsplit=1)
    word = parts[0][1:]
    args = parts[1].strip() if len(parts) > 1 else ""
    bot = ""
    if "@" in word:
        word, bot = word.split("@", 1)
    return word.lower(), args, bot.lower()


def on_group_message(update, msg, edited):
    chat = msg["chat"]
    sp = space_get(chat["id"])
    if not sp or not sp["active"]:
        return
    st = sp["settings"]
    if msg.get("new_chat_members"):
        for u in msg["new_chat_members"]:
            on_join(sp, u)
        if st["clean_service"]:
            attempt(tg_delete, chat["id"], [msg["message_id"]])
        return
    if msg.get("left_chat_member"):
        on_leave(sp, msg["left_chat_member"])
        if st["clean_service"]:
            attempt(tg_delete, chat["id"], [msg["message_id"]])
        return
    user = msg.get("from")
    if not user or msg.get("is_automatic_forward"):
        return
    if msg.get("sender_chat") and msg["sender_chat"].get("id") == chat["id"]:
        return                                  # administrateur anonyme du groupe
    text = msg.get("text") or ""
    ents = msg.get("entities") or []
    if text.startswith("/") and not edited and any(e.get("type") == "bot_command" and e.get("offset") == 0 for e in ents):
        if not first_time(update["update_id"]):
            return
        cmd, args, bot = split_command(text)
        if bot and bot != tg_me().get("username", "").lower():
            return
        handle_group_command(msg, sp, level(sp, user["id"]), cmd, args)
        return maybe_run_jobs()
    if level(sp, user["id"]) >= 2:
        return maybe_run_jobs()
    moderate(sp, msg, edited)
    maybe_run_jobs()


RIGHTS_GROUP = [("can_delete_messages", "supprimer des messages"), ("can_restrict_members", "restreindre / bannir"),
                ("can_invite_users", "inviter"), ("can_pin_messages", "épingler")]


def on_my_chat_member(ev):
    chat, who, new = ev["chat"], ev["from"], ev["new_chat_member"]
    status = new["status"]
    if chat["type"] == "private":
        return
    title = escape(chat.get("title") or str(chat["id"]))
    if status in ("member", "administrator"):
        if not OWNER_ID or (who["id"] != OWNER_ID and who["id"] not in ADDER_IDS):
            _notify_owner("🚨 <b>%s</b> (%s) a tenté de m'ajouter dans « %s ». Je quitte ce groupe." % (uname(who), who["id"], title))
            try:
                tg_call("leaveChat", chat_id=chat["id"])
            except TelegramError:
                pass
            return
        space_register(chat, who["id"])
        if who["id"] != OWNER_ID:
            title += " (ajouté par un compte autorisé)"
        if status == "administrator":
            if chat["type"] == "channel":
                missing = [] if new.get("can_post_messages") else ["publier des messages"]
            else:
                missing = [lbl for k, lbl in RIGHTS_GROUP[:2] if not new.get(k)]
            text = "✅ <b>%s</b> est maintenant sous ma garde (%s).\n" % (title, "canal" if chat["type"] == "channel" else "groupe")
            text += ("⚠️ Il me manque le droit de : %s." % ", ".join(missing)) if missing else "Tous les droits nécessaires sont là. 🌠"
        else:
            text = ("✅ <b>%s</b> ajouté. Promeus-moi <b>administrateur</b> (supprimer des messages, restreindre des membres) pour que je puisse modérer."
                    % title)
        space_get(chat["id"], force=True)
        _notify_owner(text, kbd([btn("🛠 Gérer cet espace", "sp:%d" % chat["id"])]))
    elif status in ("left", "kicked"):
        space_deactivate(chat["id"])
        _notify_owner("ℹ️ Je ne fais plus partie de <b>%s</b> : espace désactivé." % title)


def _notify_owner(text, kb=None):
    if OWNER_ID:
        try:
            tg_send(OWNER_ID, text, kb)
        except TelegramError:
            pass


def on_chat_member(ev):
    chat = ev["chat"]
    sp = space_get(chat["id"])
    if not sp or not sp["active"] or sp["type"] != "group":
        return
    old, new = ev["old_chat_member"]["status"], ev["new_chat_member"]["status"]
    user = ev["new_chat_member"]["user"]
    if old in ("left", "kicked") and new in ("member", "restricted"):
        on_join(sp, user, (ev.get("invite_link") or {}).get("name"))
    elif new in ("left", "kicked") and old not in ("left", "kicked"):
        on_leave(sp, user)


def on_callback(update, cb):
    data = cb.get("data") or ""
    if not cb.get("message") or not first_time(update["update_id"]):
        return tg_answer(cb["id"]) if not cb.get("message") else None
    user = cb["from"]
    try:
        if data.startswith("cap:"):
            _k, c, u = data.split(":")
            return cb_captcha(cb, int(c), int(u))
        if data.startswith("jr:"):
            _k, c, u = data.split(":")
            return cb_joinreq(cb, int(c), int(u))
        if data.startswith("ru:"):
            return cb_rules(cb, int(data.split(":")[1]))
        if data.startswith("rp:"):
            _k, rid, act = data.split(":")
            return cb_report(cb, int(rid), act)
        if not OWNER_ID or user["id"] != OWNER_ID:
            return tg_answer(cb["id"], "⛔ Réservé au propriétaire.", True)
        panel_callback(cb, data)
    except TelegramError as e:
        tg_answer(cb["id"], friendly_error(e), True)


def process_update(update):
    uid = update.get("update_id")
    if uid is None or (seen_locally(uid) and not getattr(_local, "retry", False)):
        return
    if "message" in update or "edited_message" in update:
        msg = update.get("message") or update["edited_message"]
        ctype = msg["chat"]["type"]
        if ctype == "private":
            if msg.get("from", {}).get("id") != OWNER_ID or not first_time(uid):
                return
            return handle_private(msg)
        if ctype in ("group", "supergroup"):
            return on_group_message(update, msg, "edited_message" in update)
        return
    if "callback_query" in update:
        return on_callback(update, update["callback_query"])
    if "my_chat_member" in update:
        if first_time(uid):
            on_my_chat_member(update["my_chat_member"])
        return
    if "chat_member" in update:
        if first_time(uid):
            on_chat_member(update["chat_member"])
        return
    if "chat_join_request" in update:
        if first_time(uid):
            on_join_request(update["chat_join_request"])


class handler(BaseHTTPRequestHandler):
    """Point d'entrée Vercel : Telegram envoie ici chaque événement (webhook)."""

    def _reply(self, code, text="ok"):
        self.send_response(code)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.end_headers()
        self.wfile.write(text.encode())

    def do_GET(self):
        q = parse_qs(urlparse(self.path).query)
        if "tick" not in q:
            return self._reply(200, "ANIME GALAXY MANAGER est en ligne 🌌")
        auth = self.headers.get("Authorization", "")
        key = (q.get("key") or [""])[0]
        if not CRON_SECRET or not (hmac.compare_digest(auth, "Bearer " + CRON_SECRET) or hmac.compare_digest(key, CRON_SECRET)):
            return self._reply(403, "forbidden")
        try:
            n = 0
            for _ in range(4):
                done = run_due_jobs(20)
                n += done
                if done < 20:
                    break
            daily = daily_maintenance()
            self._reply(200, "ok jobs=%d daily=%s" % (n, daily))
        except Exception:
            traceback.print_exc()
            self._reply(500, "error")

    def do_POST(self):
        # 1) Vérifie que la requête vient bien de Telegram (secret du webhook)
        secret = self.headers.get("X-Telegram-Bot-Api-Secret-Token", "")
        if not WEBHOOK_SECRET or not hmac.compare_digest(secret, WEBHOOK_SECRET):
            return self._reply(403, "forbidden")
        try:
            length = int(self.headers.get("Content-Length", 0))
            update = json.loads(self.rfile.read(length) or b"{}")
        except (ValueError, TypeError):
            return self._reply(400, "bad request")
        # 2) Traite l'événement. On répond toujours 200 pour éviter que Telegram renvoie en boucle.
        try:
            try:
                process_update(update)
            except (psycopg.OperationalError, psycopg.InterfaceError):
                # connexion à la base coupée pendant l'inactivité : on se reconnecte et on réessaie une fois
                _local.conn = None
                _local.retry = True
                try:
                    process_update(update)
                finally:
                    _local.retry = False
        except Exception:
            traceback.print_exc()
        self._reply(200)
