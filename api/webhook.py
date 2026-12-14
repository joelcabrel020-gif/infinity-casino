"""
👑 AURUM CASINO — bot Telegram de casino virtuel (monnaie fictive uniquement)
Fichier unique pour Vercel : api/webhook.py

Sommaire :
  1. Configuration            6. Règles : slots / roulette / blackjack
  2. Base de données          7. Interface (textes et boutons)
  3. Niveaux et VIP           8. Graphismes (images et animations)
  4. Client Telegram          9. Parties (slots, pile ou face, dés, roulette, blackjack)
  5. Portefeuille            10. Commandes du compte
                             11. Admin, aiguillage et point d'entrée Vercel
"""
import difflib
import hmac
import io
import json
import math
import os
import random
import time
import traceback
import urllib.error
import urllib.request
from collections import Counter
from contextlib import contextmanager
from datetime import datetime, timedelta
from html import escape
from http.server import BaseHTTPRequestHandler
from zoneinfo import ZoneInfo

import psycopg
from PIL import Image, ImageDraw, ImageFilter, ImageFont
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

_rng = random.SystemRandom()


# ======================================================================
# 1. CONFIGURATION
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
ADMIN_ID = _env_int("ADMIN_ID")
ALLOWED_CHAT_ID = _env_int("ALLOWED_CHAT_ID")
TIMEZONE = os.environ.get("TIMEZONE", "Europe/Paris").strip() or "Europe/Paris"

# Réglages modifiables par l'admin (stockés en base, ceci sont les valeurs par défaut)
DEFAULT_SETTINGS = {
    "start_balance": 5000,
    "daily_base": 1000,
    "daily_step": 250,
    "daily_max_streak": 10,
    "jackpot_seed": 10000,
    "jackpot_rate_pct": 1,
    "cooldown_s": 3,
}

GAMES = {
    "slots": {"label": "Slots", "emoji": "🎰", "min": 10, "max": 50000, "enabled": True},
    "roulette": {"label": "Roulette", "emoji": "🎡", "min": 10, "max": 50000, "enabled": True},
    "blackjack": {"label": "Blackjack", "emoji": "🃏", "min": 10, "max": 50000, "enabled": True},
    "dice": {"label": "Dés", "emoji": "🎲", "min": 10, "max": 50000, "enabled": True},
    "coinflip": {"label": "Pile ou Face", "emoji": "🪙", "min": 10, "max": 50000, "enabled": True},
}

# Bonus de série de victoires (série -> pièces offertes)
STREAK_BONUS = {3: 100, 5: 300, 7: 600, 10: 1500}


# ======================================================================
# 2. BASE DE DONNÉES
# ======================================================================

def db_connect():
    return psycopg.connect(DATABASE_URL, row_factory=dict_row, connect_timeout=10)


@contextmanager
def db_tx():
    """Une transaction : tout est validé à la fin, ou tout est annulé en cas d'erreur."""
    conn = db_connect()
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def db_setting(conn, key):
    row = conn.execute("SELECT value FROM settings WHERE key=%s", (key,)).fetchone()
    return row["value"] if row else DEFAULT_SETTINGS[key]


def db_set_setting(conn, key, value):
    conn.execute(
        "INSERT INTO settings (key, value) VALUES (%s, %s) "
        "ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value",
        (key, Jsonb(value)),
    )


def db_game_cfg(conn, game):
    cfg = dict(GAMES[game])
    row = conn.execute("SELECT value FROM settings WHERE key=%s", ("game:" + game,)).fetchone()
    if row:
        cfg.update(row["value"])
    return cfg


def db_set_game_cfg(conn, game, **changes):
    cfg = {}
    row = conn.execute("SELECT value FROM settings WHERE key=%s", ("game:" + game,)).fetchone()
    if row:
        cfg.update(row["value"])
    cfg.update(changes)
    db_set_setting(conn, "game:" + game, cfg)


def db_admin_log(conn, admin_id, action, target_id=None, detail=None):
    conn.execute(
        "INSERT INTO admin_log (admin_id, action, target_id, detail) VALUES (%s,%s,%s,%s)",
        (admin_id, action, target_id, detail),
    )


# ======================================================================
# 3. NIVEAUX ET VIP
# ======================================================================

VIP_TIERS = [
    (0, "Bronze", "🥉", 1.00),
    (50_000, "Argent", "🥈", 1.10),
    (250_000, "Or", "🥇", 1.25),
    (1_000_000, "Platine", "💠", 1.50),
    (5_000_000, "Diamant", "💎", 2.00),
]


def level_from_xp(xp):
    return math.isqrt(int(xp) // 50) + 1


def xp_for_level(level):
    return 50 * (level - 1) ** 2


def level_bonus(level):
    return 250 * level


def xp_for_round(bet):
    return 5 + min(int(bet) // 50, 200)


def vip_tier(total_wagered):
    """Retourne (index, nom, emoji, multiplicateur_bonus, prochain_palier_ou_None)."""
    idx = 0
    for i, (threshold, *_rest) in enumerate(VIP_TIERS):
        if total_wagered >= threshold:
            idx = i
    _t, name, emoji, mult = VIP_TIERS[idx]
    nxt = VIP_TIERS[idx + 1][0] if idx + 1 < len(VIP_TIERS) else None
    return idx, name, emoji, mult, nxt


def level_bar(current, total, size=10):
    total = max(total, 1)
    filled = max(0, min(size, int(size * current / total)))
    return "▰" * filled + "▱" * (size - filled)


# ======================================================================
# 4. CLIENT TELEGRAM
# ======================================================================

class TelegramError(Exception):
    pass


def tg_call(method, **params):
    url = "https://api.telegram.org/bot%s/%s" % (BOT_TOKEN, method)
    req = urllib.request.Request(
        url, data=json.dumps(params).encode(), headers={"Content-Type": "application/json"}
    )
    try:
        with urllib.request.urlopen(req, timeout=15) as r:
            body = json.load(r)
    except urllib.error.HTTPError as e:
        try:
            body = json.loads(e.read() or b"{}")
        except ValueError:
            body = {}
    if not body.get("ok"):
        raise TelegramError("%s: %s" % (method, body.get("description")))
    return body["result"]


def tg_send(chat_id, text, kbd=None, reply_to=None):
    p = {"chat_id": chat_id, "text": text, "parse_mode": "HTML", "disable_web_page_preview": True}
    if kbd:
        p["reply_markup"] = kbd
    if reply_to:
        p["reply_parameters"] = {"message_id": reply_to, "allow_sending_without_reply": True}
    return tg_call("sendMessage", **p)


def tg_edit(chat_id, msg_id, text, kbd=None):
    try:
        return tg_call(
            "editMessageText", chat_id=chat_id, message_id=msg_id, text=text, parse_mode="HTML",
            disable_web_page_preview=True, reply_markup=kbd or {"inline_keyboard": []},
        )
    except TelegramError as e:
        msg = str(e)
        if "not modified" in msg:
            return None
        if "no text in the message" in msg:      # le message est une photo/animation : on change sa légende
            return tg_edit_caption(chat_id, msg_id, text, kbd)
        raise


def tg_strip_kb(chat_id, msg_id):
    try:
        tg_call("editMessageReplyMarkup", chat_id=chat_id, message_id=msg_id,
             reply_markup={"inline_keyboard": []})
    except TelegramError:
        pass


def tg_send_dice(chat_id, emoji, reply_to=None):
    p = {"chat_id": chat_id, "emoji": emoji}
    if reply_to:
        p["reply_parameters"] = {"message_id": reply_to, "allow_sending_without_reply": True}
    return tg_call("sendDice", **p)


def tg_answer(cb_id, text=None, alert=False):
    try:
        p = {"callback_query_id": cb_id}
        if text:
            p["text"] = text
            p["show_alert"] = alert
        tg_call("answerCallbackQuery", **p)
    except TelegramError:
        pass


_me = {}


def tg_bot_username():
    if "u" not in _me:
        try:
            _me["u"] = (tg_call("getMe").get("username") or "").lower()
        except TelegramError:
            return ""
    return _me["u"]


def tg_upload(method, fields, files):
    """Envoi de fichiers (images, animations) à Telegram."""
    boundary = "----aurum" + os.urandom(8).hex()
    body = bytearray()
    for k, v in fields.items():
        body += ('--%s\r\nContent-Disposition: form-data; name="%s"\r\n\r\n%s\r\n' % (boundary, k, v)).encode()
    for name, (filename, data, ctype) in files.items():
        body += ('--%s\r\nContent-Disposition: form-data; name="%s"; filename="%s"\r\nContent-Type: %s\r\n\r\n'
                 % (boundary, name, filename, ctype)).encode()
        body += data + b"\r\n"
    body += ("--%s--\r\n" % boundary).encode()
    url = "https://api.telegram.org/bot%s/%s" % (BOT_TOKEN, method)
    req = urllib.request.Request(url, data=bytes(body),
                                 headers={"Content-Type": "multipart/form-data; boundary=" + boundary})
    try:
        with urllib.request.urlopen(req, timeout=40) as r:
            res = json.load(r)
    except urllib.error.HTTPError as e:
        try:
            res = json.loads(e.read() or b"{}")
        except ValueError:
            res = {}
    if not res.get("ok"):
        raise TelegramError("%s: %s" % (method, res.get("description")))
    return res["result"]


def _tg_reply_fields(chat_id, caption, kbd, reply_to):
    f = {"chat_id": str(chat_id), "caption": caption, "parse_mode": "HTML"}
    if kbd:
        f["reply_markup"] = json.dumps(kbd)
    if reply_to:
        f["reply_parameters"] = json.dumps({"message_id": reply_to, "allow_sending_without_reply": True})
    return f


def tg_send_photo(chat_id, png, caption, kbd=None, reply_to=None):
    return tg_upload("sendPhoto", _tg_reply_fields(chat_id, caption, kbd, reply_to), {"photo": ("aurum.png", png, "image/png")})


def tg_send_animation(chat_id, gif, caption, size, kbd=None, reply_to=None):
    f = _tg_reply_fields(chat_id, caption, kbd, reply_to)
    f["width"], f["height"] = str(size), str(size)
    return tg_upload("sendAnimation", f, {"animation": ("aurum.gif", gif, "image/gif")})


def tg_edit_photo(chat_id, msg_id, png, caption, kbd=None):
    media = {"type": "photo", "media": "attach://photo", "caption": caption, "parse_mode": "HTML"}
    f = {"chat_id": str(chat_id), "message_id": str(msg_id), "media": json.dumps(media),
         "reply_markup": json.dumps(kbd or {"inline_keyboard": []})}
    try:
        return tg_upload("editMessageMedia", f, {"photo": ("aurum.png", png, "image/png")})
    except TelegramError as e:
        if "not modified" in str(e):
            return None
        raise


def tg_edit_caption(chat_id, msg_id, caption, kbd=None):
    try:
        return tg_call("editMessageCaption", chat_id=chat_id, message_id=msg_id, caption=caption, parse_mode="HTML",
                    reply_markup=kbd or {"inline_keyboard": []})
    except TelegramError as e:
        if "not modified" in str(e):
            return None
        raise


# ======================================================================
# 5. PORTEFEUILLE (toute la monnaie virtuelle passe ici)
# ======================================================================

def fmt(n):
    return "{:,}".format(int(n)).replace(",", "\u00a0")


def _log(conn, uid, delta, balance_after, kind, ref=None):
    conn.execute(
        "INSERT INTO ledger (user_id, delta, balance_after, kind, ref) VALUES (%s,%s,%s,%s,%s)",
        (uid, delta, balance_after, kind, None if ref is None else str(ref)),
    )


def ensure_user(conn, u):
    """Crée le joueur s'il n'existe pas (avec son capital de départ) et met son nom à jour."""
    start = int(db_setting(conn, "start_balance"))
    row = conn.execute(
        """INSERT INTO users (id, username, first_name, balance) VALUES (%s,%s,%s,%s)
           ON CONFLICT (id) DO UPDATE SET username = EXCLUDED.username,
                                          first_name = EXCLUDED.first_name
           RETURNING *, (xmax = 0) AS inserted""",
        (u["id"], u.get("username"), u.get("first_name") or "Joueur", start),
    ).fetchone()
    if row["inserted"]:
        _log(conn, u["id"], start, start, "welcome")
    return row


def get_user(conn, uid, lock=False):
    return conn.execute(
        "SELECT * FROM users WHERE id=%s" + (" FOR UPDATE" if lock else ""), (uid,)
    ).fetchone()


def debit(conn, uid, amount, kind, ref=None):
    """Retire des pièces SEULEMENT si le solde suffit. Retourne le nouveau solde ou None."""
    if amount <= 0:
        return None
    row = conn.execute(
        "UPDATE users SET balance = balance - %s WHERE id=%s AND balance >= %s AND NOT banned "
        "RETURNING balance",
        (amount, uid, amount),
    ).fetchone()
    if not row:
        return None
    _log(conn, uid, -amount, row["balance"], kind, ref)
    return row["balance"]


def credit(conn, uid, amount, kind, ref=None):
    if amount <= 0:
        row = conn.execute("SELECT balance FROM users WHERE id=%s", (uid,)).fetchone()
        return row["balance"]
    row = conn.execute(
        "UPDATE users SET balance = balance + %s WHERE id=%s RETURNING balance", (amount, uid)
    ).fetchone()
    _log(conn, uid, amount, row["balance"], kind, ref)
    return row["balance"]


def jackpot_amount(conn):
    return conn.execute("SELECT amount FROM jackpot WHERE id=1").fetchone()["amount"]


def jackpot_add(conn, bet):
    pct = int(db_setting(conn, "jackpot_rate_pct"))
    add = max(1, int(bet) * pct // 100) if pct > 0 else 0
    if add:
        conn.execute("UPDATE jackpot SET amount = amount + %s WHERE id=1", (add,))


def jackpot_take(conn):
    """Retire la cagnotte (la remet à sa valeur de départ) et retourne son montant."""
    seed = int(db_setting(conn, "jackpot_seed"))
    row = conn.execute("SELECT amount FROM jackpot WHERE id=1 FOR UPDATE").fetchone()
    conn.execute("UPDATE jackpot SET amount=%s WHERE id=1", (seed,))
    return row["amount"]


def precheck(conn, uid, game, bet):
    """Vérifie une mise SANS la prélever. Retourne un message d'erreur ou None."""
    cfg = db_game_cfg(conn, game)
    if not cfg["enabled"]:
        return "🚧 Ce jeu est fermé pour le moment."
    if bet < cfg["min"] or bet > cfg["max"]:
        return "Mise autorisée : %s à %s AC." % (fmt(cfg["min"]), fmt(cfg["max"]))
    u = get_user(conn, uid)
    if not u or u["banned"]:
        return "⛔ Ton accès au casino est suspendu."
    if u["balance"] < bet:
        return "💸 Solde insuffisant (%s AC)." % fmt(u["balance"])
    return None


def place_bet(conn, uid, game, bet):
    """Prélève la mise de façon atomique et ouvre une partie.
    Retourne (round_id, nouveau_solde) ou (None, message_erreur)."""
    err = precheck(conn, uid, game, bet)
    if err:
        return None, err
    cd = int(db_setting(conn, "cooldown_s"))
    ok = conn.execute(
        "UPDATE users SET last_play_at = now() WHERE id=%s AND "
        "(last_play_at IS NULL OR last_play_at < now() - (%s * interval '1 second')) RETURNING id",
        (uid, cd),
    ).fetchone()
    if not ok:
        return None, "⏳ Doucement, une partie à la fois !"
    bal = debit(conn, uid, bet, "bet:" + game)
    if bal is None:
        return None, "💸 Solde insuffisant."
    rid = conn.execute(
        "INSERT INTO rounds (user_id, game, bet) VALUES (%s,%s,%s) RETURNING id", (uid, game, bet)
    ).fetchone()["id"]
    jackpot_add(conn, bet)
    return rid, bal


def settle(conn, rid, payout, detail=None):
    """Clôture une partie : verse le gain, met à jour stats, XP, niveau, séries.
    Ne peut être exécuté qu'une seule fois par partie (anti double-gain)."""
    r = conn.execute(
        "SELECT * FROM rounds WHERE id=%s AND status='open' FOR UPDATE", (rid,)
    ).fetchone()
    if not r:
        return None
    uid, bet, game = r["user_id"], r["bet"], r["game"]
    conn.execute(
        "UPDATE rounds SET payout=%s, status='done', detail=%s, settled_at=now() WHERE id=%s",
        (payout, Jsonb(detail) if detail is not None else None, rid),
    )
    if payout > 0:
        credit(conn, uid, payout, "win:" + game, rid)
    outcome = 1 if payout > bet else (0 if payout == bet else -1)
    u = conn.execute(
        """UPDATE users SET
             total_wagered = total_wagered + %(bet)s,
             total_won = total_won + %(pay)s,
             games_played = games_played + 1,
             win_streak = CASE WHEN %(o)s = 1 THEN win_streak + 1
                               WHEN %(o)s = 0 THEN win_streak ELSE 0 END,
             best_streak = GREATEST(best_streak,
                               CASE WHEN %(o)s = 1 THEN win_streak + 1 ELSE win_streak END),
             biggest_win = GREATEST(biggest_win, %(net)s),
             xp = xp + %(xp)s
           WHERE id = %(uid)s RETURNING *""",
        {"bet": bet, "pay": payout, "o": outcome, "net": max(0, payout - bet),
         "xp": xp_for_round(bet), "uid": uid},
    ).fetchone()

    bonuses = []
    new_level = level_from_xp(u["xp"])
    if new_level > u["level"]:
        for lv in range(u["level"] + 1, new_level + 1):
            credit(conn, uid, level_bonus(lv), "levelup", lv)
        conn.execute("UPDATE users SET level=%s WHERE id=%s", (new_level, uid))
        bonuses.append(("level", new_level, sum(level_bonus(l) for l in range(u["level"] + 1, new_level + 1))))
    if outcome == 1 and u["win_streak"] in STREAK_BONUS:
        amt = STREAK_BONUS[u["win_streak"]]
        credit(conn, uid, amt, "streak", u["win_streak"])
        bonuses.append(("streak", u["win_streak"], amt))
    bal = conn.execute("SELECT balance FROM users WHERE id=%s", (uid,)).fetchone()["balance"]
    return {"balance": bal, "net": payout - bet, "streak": u["win_streak"], "bonuses": bonuses,
            "user": u}


def refund(conn, rid, reason="refund"):
    """Rembourse une partie ouverte (panne, partie bloquée)."""
    r = conn.execute(
        "SELECT * FROM rounds WHERE id=%s AND status='open' FOR UPDATE", (rid,)
    ).fetchone()
    if not r:
        return False
    conn.execute("UPDATE rounds SET status='refunded', payout=bet, settled_at=now() WHERE id=%s", (rid,))
    credit(conn, r["user_id"], r["bet"], reason + ":" + r["game"], rid)
    return True


# ======================================================================
# 6. RÈGLES DES JEUX : machine à sous, roulette, blackjack
# ======================================================================

SLOT_SYMBOLS = ["BAR", "🍇", "🍋", "7️⃣"]
SLOT_TRIPLE = {0: 9, 1: 6, 2: 4, 3: 15}   # multiplicateurs (mise incluse)
SLOT_TWO_SEVENS = 1.5
SLOT_PAIR = 0.5
SLOT_JACKPOT_SYMBOL = 3


def slots_decode(value):
    v = int(value) - 1
    return v % 4, (v // 4) % 4, v // 16


def slots_evaluate(value):
    """Retourne (multiplicateur, titre, symboles, est_jackpot)."""
    a, b, c = slots_decode(value)
    syms = [SLOT_SYMBOLS[a], SLOT_SYMBOLS[b], SLOT_SYMBOLS[c]]
    cnt = Counter((a, b, c))
    if a == b == c:
        if a == SLOT_JACKPOT_SYMBOL:
            return SLOT_TRIPLE[a], "🚨 JACKPOT 777 🚨", syms, True
        return SLOT_TRIPLE[a], "✨ Triple %s !" % SLOT_SYMBOLS[a], syms, False
    sevens = cnt.get(SLOT_JACKPOT_SYMBOL, 0)
    if sevens == 2:
        return SLOT_TWO_SEVENS, "🔥 Double 7 !", syms, False
    if sevens < 2 and max(cnt.values()) == 2:
        return SLOT_PAIR, "👌 Une paire, mise à moitié sauvée", syms, False
    return 0, "💨 Pas cette fois", syms, False


def slots_rtp():
    return sum(slots_evaluate(v)[0] for v in range(1, 65)) / 64


ROULETTE_RED = {1, 3, 5, 7, 9, 12, 14, 16, 18, 19, 21, 23, 25, 27, 30, 32, 34, 36}

# type -> (libellé, multiplicateur total mise incluse)
ROULETTE_BETS = {
    "red": ("🔴 Rouge", 2), "black": ("⚫ Noir", 2),
    "even": ("Pair", 2), "odd": ("Impair", 2),
    "low": ("Manque 1-18", 2), "high": ("Passe 19-36", 2),
    "d1": ("1ère douzaine 1-12", 3), "d2": ("2ème douzaine 13-24", 3),
    "d3": ("3ème douzaine 25-36", 3),
}


def roulette_spin():
    return _rng.randint(0, 36)


def roulette_color(n):
    if n == 0:
        return "🟢"
    return "🔴" if n in ROULETTE_RED else "⚫"


def roulette_label(bet_type):
    if bet_type.startswith("n"):
        return "Numéro %s" % bet_type[1:], 36
    return ROULETTE_BETS[bet_type]


def roulette_wins(bet_type, n):
    if bet_type.startswith("n"):
        return n == int(bet_type[1:])
    if n == 0:
        return False
    return {
        "red": n in ROULETTE_RED, "black": n not in ROULETTE_RED,
        "even": n % 2 == 0, "odd": n % 2 == 1,
        "low": n <= 18, "high": n >= 19,
        "d1": n <= 12, "d2": 13 <= n <= 24, "d3": n >= 25,
    }[bet_type]


def roulette_valid(bet_type):
    if bet_type.startswith("n"):
        return bet_type[1:].isdigit() and 0 <= int(bet_type[1:]) <= 36
    return bet_type in ROULETTE_BETS


BJ_SUITS = "♠♥♦♣"
BJ_RANKS = ["A", "2", "3", "4", "5", "6", "7", "8", "9", "10", "J", "Q", "K"]


def bj_new_deck():
    deck = list(range(52))
    _rng.shuffle(deck)
    return deck


def bj_card_str(c):
    return "%s%s" % (BJ_RANKS[c % 13], BJ_SUITS[c // 13])


def bj_hand_str(cards, hide_second=False):
    if hide_second and len(cards) >= 2:
        return "%s ❓" % bj_card_str(cards[0])
    return " ".join(bj_card_str(c) for c in cards)


def bj_value(cards):
    total, aces = 0, 0
    for c in cards:
        r = c % 13
        if r == 0:
            aces += 1
            total += 11
        elif r >= 9:
            total += 10
        else:
            total += r + 1
    while total > 21 and aces:
        total -= 10
        aces -= 1
    return total


def bj_is_blackjack(cards):
    return len(cards) == 2 and bj_value(cards) == 21


def bj_dealer_play(deck, dealer):
    while bj_value(dealer) < 17:
        dealer.append(deck.pop())
    return dealer


def bj_payout(bet, player, dealer, doubled_bet=None):
    """Retourne (gain_total_verse, resultat). 'bet' = mise totale engagée (doublage inclus)."""
    pv, dv = bj_value(player), bj_value(dealer)
    if bj_is_blackjack(player):
        if bj_is_blackjack(dealer):
            return bet, "push"
        return bet + bet * 3 // 2, "blackjack"
    if pv > 21:
        return 0, "bust"
    if bj_is_blackjack(dealer):
        return 0, "lose"
    if dv > 21 or pv > dv:
        return bet * 2, "win"
    if pv == dv:
        return bet, "push"
    return 0, "lose"


# ======================================================================
# 7. INTERFACE : textes et boutons
# ======================================================================

LINE = "━━━━━━━━━━━━━━"
BRAND = "👑 <b>AURUM CASINO</b>"


def uname(u):
    return escape(u.get("first_name") or u.get("username") or "Joueur")


def mention(u):
    return '<a href="tg://user?id=%s">%s</a>' % (u["id"], uname(u))


def btn(text, data):
    return {"text": text, "callback_data": data}


def kb(*rows):
    return {"inline_keyboard": [list(r) for r in rows]}


# ---------- Menus ----------

def main_menu_kb():
    return kb(
        [btn("🎰 Jouer", "m:games"), btn("🎁 Bonus du jour", "m:daily")],
        [btn("👤 Mon profil", "m:profile"), btn("🏆 Classement", "m:top:fortune")],
        [btn("📖 Règles", "m:rules"), btn("🎓 Tutoriel", "m:tuto:1")],
    )


def games_kb(uid):
    g = GAMES
    return kb(
        [btn("%s Slots" % g["slots"]["emoji"], "p:slots:%s" % uid),
         btn("%s Roulette" % g["roulette"]["emoji"], "p:roulette:%s" % uid)],
        [btn("%s Blackjack" % g["blackjack"]["emoji"], "p:blackjack:%s" % uid),
         btn("%s Dés" % g["dice"]["emoji"], "p:dice:%s" % uid)],
        [btn("%s Pile ou Face" % g["coinflip"]["emoji"], "p:coinflip:%s" % uid),
         btn("💎 Jackpot", "m:jackpot")],
        [btn("⬅️ Menu", "m:main")],
    )


def welcome_text(u, start_balance):
    return (
        "%s\n%s\n"
        "Bienvenue %s ! 🎩\n\n"
        "Ici, on joue avec les <b>Aurum Coins (AC)</b>, une monnaie 100 %% virtuelle.\n"
        "🎁 Capital de départ : <b>%s AC</b>\n\n"
        "Gagne des pièces, monte en niveau, grimpe dans le classement et décroche le jackpot.\n"
        "👇 Choisis une option :"
    ) % (BRAND, LINE, mention(u), fmt(start_balance))


def menu_text():
    return "%s\n%s\nQue souhaites-tu faire ?" % (BRAND, LINE)


# ---------- Mises ----------

def chips_kb(game, uid, cfg, balance):
    amounts = [a for a in (100, 500, 1000, 5000, 10000, 25000) if cfg["min"] <= a <= cfg["max"]]
    rows, row = [], []
    for a in amounts:
        row.append(btn(_short(a), "g:%s:%s:%s" % (game, uid, a)))
        if len(row) == 3:
            rows.append(row)
            row = []
    if row:
        rows.append(row)
    rows.append([btn("💯 Tout miser", "g:%s:%s:all" % (game, uid)),
                 btn("📖 Règles", "m:rule:%s" % game)])
    rows.append([btn("⬅️ Jeux", "m:games")])
    return kb(*rows)


def _short(a):
    if a >= 1000 and a % 1000 == 0:
        return "%dk" % (a // 1000)
    return str(a)


def bet_prompt(game, u, bal, cfg):
    return (
        "%s <b>%s</b>\n%s\n👤 %s\n💰 Solde : <b>%s AC</b>\n"
        "Mise : %s – %s AC\n\n👇 Choisis ta mise (ou tape <code>/%s 500</code>)"
    ) % (cfg["emoji"], cfg["label"].upper(), LINE, mention(u), fmt(bal), fmt(cfg["min"]),
         fmt(cfg["max"]), COMMAND_NAME[game])


COMMAND_NAME = {"slots": "slots", "roulette": "roulette", "blackjack": "blackjack",
                "dice": "de", "coinflip": "pf"}


def after_game_kb(game, uid, bet, balance):
    row = [btn("🔁 Rejouer %s" % _short(bet), "r:%s:%s:%s" % (game, uid, bet))]
    if bet * 2 <= balance:
        row.append(btn("⏫ x2", "r:%s:%s:%s" % (game, uid, bet * 2)))
    return kb(row, [btn("🎮 Jeux", "m:games"), btn("👤 Profil", "m:profile")])


# ---------- Résultats ----------

def result_lines(bet, payout, balance):
    net = payout - bet
    if net > 0:
        head = "✅ <b>GAGNÉ +%s AC</b>" % fmt(net)
    elif net == 0:
        head = "🤝 <b>Mise remboursée</b>"
    else:
        head = "❌ <b>Perdu -%s AC</b>" % fmt(-net)
    return "%s\n💸 Mise : %s   🏆 Reçu : %s\n💰 Solde : <b>%s AC</b>" % (
        head, fmt(bet), fmt(payout), fmt(balance))


def bonus_lines(res):
    out = []
    for kind, a, amt in res["bonuses"]:
        if kind == "level":
            out.append("⭐ <b>Niveau %s atteint !</b> Bonus +%s AC" % (a, fmt(amt)))
        elif kind == "streak":
            out.append("🔥 <b>Série de %s victoires !</b> Bonus +%s AC" % (a + 1, fmt(amt)))
    return ("\n" + "\n".join(out)) if out else ""


def bigwin_text(u, game_label, net, mult):
    return (
        "🚨🚨 <b>BIG WIN</b> 🚨🚨\n%s\n%s vient de remporter <b>+%s AC</b> au %s (×%s) !\n"
        "🥂 Bravo, la salle applaudit !" % (LINE, mention(u), fmt(net), game_label, mult)
    )


# ---------- Profil ----------

def profile_text(u, rank):
    lvl = u["level"]
    lo, hi = xp_for_level(lvl), xp_for_level(lvl + 1)
    _i, vname, vemoji, vmult, vnext = vip_tier(u["total_wagered"])
    vip_line = "%s <b>%s</b>" % (vemoji, vname)
    if vnext:
        vip_line += "  (prochain palier : %s AC misés)" % fmt(vnext)
    return (
        "%s\n%s\n👤 %s  ·  %s\n%s\n"
        "💰 Solde : <b>%s AC</b>\n"
        "⭐ Niveau <b>%s</b>  %s  %s/%s XP\n"
        "🏅 Classement : <b>#%s</b>\n%s\n"
        "🎮 Parties : %s   🔥 Série : %s (record %s)\n"
        "💸 Misé : %s   🏆 Gagné : %s\n"
        "🚀 Plus gros gain : %s AC"
    ) % (BRAND, LINE, mention(u), vip_line, LINE, fmt(u["balance"]), lvl,
         level_bar(u["xp"] - lo, hi - lo), fmt(u["xp"] - lo), fmt(hi - lo), rank, LINE,
         fmt(u["games_played"]), u["win_streak"], u["best_streak"], fmt(u["total_wagered"]),
         fmt(u["total_won"]), fmt(u["biggest_win"]))


# ---------- Règles & tutoriel ----------

RULES = {
    "slots": (
        "🎰 <b>SLOTS</b>\nLance la machine : 3 rouleaux, 4 symboles.\n\n"
        "7️⃣7️⃣7️⃣ <b>JACKPOT</b> : ×15 + toute la cagnotte 💎\n"
        "BAR BAR BAR ×9  ·  🍇🍇🍇 ×6  ·  🍋🍋🍋 ×4\n"
        "Double 7 ×1,5  ·  Une paire ×0,5\n"
        "Chaque mise alimente le jackpot. Retour théorique ≈ 96 %."
    ),
    "roulette": (
        "🎡 <b>ROULETTE EUROPÉENNE</b>\n37 cases (0 à 36), un seul zéro.\n\n"
        "🔴/⚫ Rouge ou Noir, Pair/Impair, 1-18/19-36 : ×2\n"
        "Douzaines (1-12, 13-24, 25-36) : ×3\n"
        "Numéro plein : ×36\nLe 0 fait perdre les mises extérieures.\nRetour théorique 97,3 %."
    ),
    "blackjack": (
        "🃏 <b>BLACKJACK</b>\nApproche 21 sans le dépasser et bats le croupier.\n\n"
        "➕ Tirer : une carte de plus\n✋ Rester : tu gardes ta main\n"
        "⏫ Doubler : mise doublée, une seule carte de plus (2 premières cartes)\n"
        "Blackjack (As + 10) payé <b>3:2</b>. Victoire ×2. Égalité = mise rendue.\n"
        "Le croupier tire jusqu'à 17 et reste sur 17."
    ),
    "dice": (
        "🎲 <b>DÉS</b>\nUn dé est lancé.\n\n"
        "Bas (1-3) ou Haut (4-6) : ×1,94\nNuméro exact (1 à 6) : ×5,7"
    ),
    "coinflip": (
        "🪙 <b>PILE OU FACE</b>\nChoisis ton côté.\n\nBonne pièce = <b>×1,96</b>."
    ),
}


def rules_kb():
    g = GAMES
    return kb(
        [btn("%s Slots" % g["slots"]["emoji"], "m:rule:slots"),
         btn("%s Roulette" % g["roulette"]["emoji"], "m:rule:roulette")],
        [btn("%s Blackjack" % g["blackjack"]["emoji"], "m:rule:blackjack"),
         btn("%s Dés" % g["dice"]["emoji"], "m:rule:dice")],
        [btn("%s Pile ou Face" % g["coinflip"]["emoji"], "m:rule:coinflip")],
        [btn("⬅️ Menu", "m:main")],
    )


TUTO = [
    ("🎓 <b>TUTORIEL 1/3 — Tes pièces</b>\n\nTu as reçu un capital de départ en Aurum Coins (AC).\n"
     "Ces pièces sont <b>virtuelles</b> : elles ne valent rien en vrai et ne servent qu'à jouer.\n\n"
     "👉 Tape <code>/solde</code> pour voir ton profil."),
    ("🎓 <b>TUTORIEL 2/3 — Gagner des pièces</b>\n\n"
     "🎁 <code>/daily</code> : un bonus chaque jour. Plus tu reviens, plus il grossit !\n"
     "🔥 Enchaîne les victoires pour des bonus de série.\n"
     "⭐ Chaque niveau gagné offre aussi des pièces."),
    ("🎓 <b>TUTORIEL 3/3 — Jouer</b>\n\n"
     "Tape <code>/slots</code> et choisis ta mise avec les boutons.\n"
     "Ou directement : <code>/slots 500</code>, <code>/roulette 200</code>, <code>/blackjack 1000</code>, "
     "<code>/de 100</code>, <code>/pf 300</code>.\n\n"
     "Tape <code>/aide</code> à tout moment. Bonne chance ! 🍀"),
]


def tuto_kb(n):
    row = []
    if n > 1:
        row.append(btn("⬅️", "m:tuto:%s" % (n - 1)))
    if n < len(TUTO):
        row.append(btn("Suivant ➡️", "m:tuto:%s" % (n + 1)))
    else:
        row.append(btn("🎰 Jouer", "m:games"))
    return kb(row, [btn("🏠 Menu", "m:main")])


# ---------- Classement ----------

MEDALS = ["🥇", "🥈", "🥉"]


def top_text(rows, tab):
    title = "💰 FORTUNES" if tab == "fortune" else "📈 GAINS DE LA SEMAINE"
    lines = ["%s\n%s\n🏆 <b>%s</b>\n%s" % (BRAND, LINE, title, LINE)]
    if not rows:
        lines.append("Personne dans le classement pour l'instant.")
    for i, r in enumerate(rows):
        medal = MEDALS[i] if i < 3 else "%d." % (i + 1)
        sign = "+" if tab == "week" and r["score"] > 0 else ""
        lines.append("%s %s — <b>%s%s AC</b>" % (medal, escape(r["first_name"]), sign, fmt(r["score"])))
    return "\n".join(lines)


def top_kb(tab):
    return kb(
        [btn(("• " if tab == "fortune" else "") + "💰 Fortunes", "m:top:fortune"),
         btn(("• " if tab == "week" else "") + "📈 Semaine", "m:top:week")],
        [btn("⬅️ Menu", "m:main")],
    )


# ======================================================================
# 8. GRAPHISMES : images et animations (bannière, table, roulette, pièce)
# ======================================================================

def gfx_fmt(n):
    return "{:,}".format(int(n)).replace(",", " ")


gfx_GOLD = (212, 175, 55)
gfx_GOLD_L = (246, 220, 130)
gfx_GOLD_D = (140, 105, 22)
gfx_BLACK = (10, 10, 14)
gfx_INK = (24, 24, 30)
gfx_FELT = (16, 104, 66)
gfx_FELT_D = (6, 46, 30)
gfx_CRIMSON = (176, 20, 44)
gfx_IVORY = (250, 247, 238)
gfx_LANCZOS = Image.LANCZOS

gfx_FONTS = {}


def gfx_font(size):
    size = int(size)
    if size not in gfx_FONTS:
        try:
            gfx_FONTS[size] = ImageFont.load_default(size=size)
        except TypeError:
            gfx_FONTS[size] = ImageFont.load_default()
    return gfx_FONTS[size]


def gfx_text(d, xy, s, size, fill, anchor="mm", bold=0, spacing=0, shadow=False):
    f = gfx_font(size)
    if shadow:
        gfx_text(d, (xy[0] + 2, xy[1] + 3), s, size, (0, 0, 0), anchor, bold, spacing)
    if not spacing:
        d.text(xy, s, font=f, fill=fill, anchor=anchor, stroke_width=bold, stroke_fill=fill)
        return
    total = sum(d.textlength(ch, font=f) for ch in s) + spacing * (len(s) - 1)
    x = xy[0] - total / 2 if anchor[0] == "m" else xy[0]
    for ch in s:
        d.text((x, xy[1]), ch, font=f, fill=fill, anchor="l" + anchor[1], stroke_width=bold, stroke_fill=fill)
        x += d.textlength(ch, font=f) + spacing


def gfx_to_png(im):
    buf = io.BytesIO()
    im.convert("RGB").save(buf, "PNG", optimize=True)
    return buf.getvalue()


def gfx_radial(w, h, inner, outer):
    g = Image.radial_gradient("L").resize((w, h), gfx_LANCZOS)
    return Image.composite(Image.new("RGB", (w, h), outer), Image.new("RGB", (w, h), inner), g)


def gfx_gold_frame(d, w, h, pad=16, r=26):
    d.rounded_rectangle((pad, pad, w - pad, h - pad), r, outline=gfx_GOLD, width=4)
    d.rounded_rectangle((pad + 10, pad + 10, w - pad - 10, h - pad - 10), r - 6, outline=gfx_GOLD_D, width=2)


# ---------- symboles de cartes ----------

def gfx_suit(d, cx, cy, s, kind, color):
    """Dessine ♠ ♥ ♦ ♣ avec des formes (pas de police spéciale nécessaire)."""
    if kind == "♥" or kind == "♠":
        sign = 1 if kind == "♥" else -1
        for dx in (-0.27, 0.27):
            x, y, r = cx + dx * s, cy - sign * 0.14 * s, 0.30 * s
            d.ellipse((x - r, y - r, x + r, y + r), fill=color)
        d.polygon([(cx - 0.55 * s, cy - sign * 0.05 * s), (cx + 0.55 * s, cy - sign * 0.05 * s),
                   (cx, cy + sign * 0.62 * s)], fill=color)
        if kind == "♠":
            d.polygon([(cx, cy + 0.05 * s), (cx - 0.22 * s, cy + 0.66 * s), (cx + 0.22 * s, cy + 0.66 * s)], fill=color)
    elif kind == "♦":
        d.polygon([(cx, cy - 0.68 * s), (cx + 0.46 * s, cy), (cx, cy + 0.68 * s), (cx - 0.46 * s, cy)], fill=color)
    else:
        for dx, dy in ((0, -0.30), (-0.30, 0.06), (0.30, 0.06)):
            x, y, r = cx + dx * s, cy + dy * s, 0.29 * s
            d.ellipse((x - r, y - r, x + r, y + r), fill=color)
        d.polygon([(cx, cy - 0.05 * s), (cx - 0.22 * s, cy + 0.68 * s), (cx + 0.22 * s, cy + 0.68 * s)], fill=color)


gfx_SUITS = "♠♥♦♣"
gfx_RANKS = ["A", "2", "3", "4", "5", "6", "7", "8", "9", "10", "J", "Q", "K"]


def gfx_card(c, w=150, h=212):
    """Une carte (entier 0-51) sous forme d'image RGBA."""
    S = 3
    W, H = w * S, h * S
    im = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    d = ImageDraw.Draw(im)
    d.rounded_rectangle((0, 0, W - 1, H - 1), 16 * S, fill=gfx_IVORY, outline=(176, 168, 150), width=2 * S)
    rank, kind = gfx_RANKS[c % 13], gfx_SUITS[c // 13]
    color = gfx_CRIMSON if kind in "♥♦" else gfx_INK
    corner = Image.new("RGBA", (50 * S, 76 * S), (0, 0, 0, 0))
    cd = ImageDraw.Draw(corner)
    gfx_text(cd, (25 * S, 20 * S), rank, 32 * S if len(rank) == 1 else 27 * S, color, bold=S // 2)
    gfx_suit(cd, 25 * S, 52 * S, 15 * S, kind, color)
    im.alpha_composite(corner, (7 * S, 5 * S))
    im.alpha_composite(corner.rotate(180), (W - 57 * S, H - 81 * S))
    if gfx_RANKS.index(rank) >= 10:
        d.rounded_rectangle((38 * S, 52 * S, W - 38 * S, H - 52 * S), 10 * S, outline=color, width=2 * S)
        gfx_text(d, (W / 2, H / 2 - 8 * S), rank, 70 * S, color, bold=S)
        gfx_suit(d, W / 2, H / 2 + 42 * S, 24 * S, kind, color)
    else:
        gfx_suit(d, W / 2, H / 2, 44 * S, kind, color)
    return im.resize((w, h), gfx_LANCZOS)


def gfx_card_back(w=150, h=212):
    S = 3
    W, H = w * S, h * S
    im = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    d = ImageDraw.Draw(im)
    d.rounded_rectangle((0, 0, W - 1, H - 1), 16 * S, fill=gfx_IVORY)
    d.rounded_rectangle((8 * S, 8 * S, W - 8 * S, H - 8 * S), 11 * S, fill=(120, 14, 34))
    d.rounded_rectangle((15 * S, 15 * S, W - 15 * S, H - 15 * S), 8 * S, outline=gfx_GOLD, width=2 * S)
    pat = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    pd = ImageDraw.Draw(pat)
    for k in range(-8, 9):
        pd.line((0, H / 2 + k * 26 * S - W / 2, W, H / 2 + k * 26 * S + W / 2), fill=(150, 24, 48), width=2 * S)
        pd.line((0, H / 2 + k * 26 * S + W / 2, W, H / 2 + k * 26 * S - W / 2), fill=(150, 24, 48), width=2 * S)
    mask = Image.new("L", (W, H), 0)
    ImageDraw.Draw(mask).rounded_rectangle((16 * S, 16 * S, W - 16 * S, H - 16 * S), 7 * S, fill=255)
    im.paste(pat, (0, 0), Image.composite(pat.split()[3], Image.new("L", (W, H), 0), mask))
    d.rounded_rectangle((15 * S, 15 * S, W - 15 * S, H - 15 * S), 8 * S, outline=gfx_GOLD, width=2 * S)
    d.ellipse((W / 2 - 34 * S, H / 2 - 34 * S, W / 2 + 34 * S, H / 2 + 34 * S), fill=(90, 8, 26), outline=gfx_GOLD, width=3 * S)
    gfx_text(d, (W / 2, H / 2), "A", 44 * S, gfx_GOLD_L, bold=S)
    return im.resize((w, h), gfx_LANCZOS)


def gfx_chip(d, cx, cy, r, color):
    d.ellipse((cx - r, cy - r + 4, cx + r, cy + r + 4), fill=(0, 0, 0))
    d.ellipse((cx - r, cy - r, cx + r, cy + r), fill=color)
    for i in range(8):
        d.pieslice((cx - r, cy - r, cx + r, cy + r), i * 45 - 8, i * 45 + 8, fill=gfx_IVORY)
    ri = r * 0.74
    d.ellipse((cx - ri, cy - ri, cx + ri, cy + ri), fill=color, outline=gfx_IVORY, width=2)
    ri = r * 0.5
    d.ellipse((cx - ri, cy - ri, cx + ri, cy + ri), outline=gfx_GOLD_L, width=2)


# ---------- Bannière d'accueil ----------

def gfx_banner():
    W, H = 1000, 460
    im = gfx_radial(W, H, (38, 30, 12), gfx_BLACK)
    d = ImageDraw.Draw(im)
    gfx_gold_frame(d, W, H)
    for kind, x, y in (("♠", 90, 110), ("♥", 910, 110), ("♦", 90, 350), ("♣", 910, 350)):
        gfx_suit(d, x, y, 34, kind, gfx_CRIMSON if kind in "♥♦" else gfx_GOLD)
    d.line((250, 215, 750, 215), fill=gfx_GOLD_D, width=2)
    d.line((250, 245, 750, 245), fill=gfx_GOLD_D, width=2)
    for kind, x in zip(gfx_SUITS, (410, 470, 530, 590)):
        gfx_suit(d, x, 230, 11, kind, gfx_CRIMSON if kind in "♥♦" else gfx_GOLD)
    gfx_text(d, (W / 2, 150), "A U R U M", 120, gfx_GOLD_L, bold=2, spacing=14, shadow=True)
    gfx_text(d, (W / 2, 330), "C A S I N O", 82, gfx_GOLD, bold=1, spacing=18, shadow=True)
    return gfx_to_png(im)


# ---------- Table de blackjack ----------

def gfx_blackjack_table(player, dealer, hide_dealer, bet, result=None, pv=None, dv=None):
    W, H = 1000, 640
    im = gfx_radial(W, H, gfx_FELT, gfx_FELT_D).convert("RGBA")
    d = ImageDraw.Draw(im)
    gfx_gold_frame(d, W, H, 14, 30)
    gfx_text(d, (W / 2, 62), "A U R U M   C A S I N O", 28, gfx_GOLD, spacing=8)
    if not result:
        gfx_text(d, (W / 2, 334), "BLACKJACK PAIE 3 POUR 2", 26, (214, 190, 110), spacing=5)
        d.line((120, 334, 270, 334), fill=gfx_GOLD_D, width=2)
        d.line((730, 334, 880, 334), fill=gfx_GOLD_D, width=2)

    def hand(cards, y, hide=False):
        n = len(cards)
        step = 82 if n > 4 else 96
        total_w = 150 + step * (n - 1)
        x0 = (W - total_w) // 2
        for i, c in enumerate(cards):
            img = gfx_card_back() if (hide and i == 1) else gfx_card(c)
            sh = Image.new("RGBA", (W, H), (0, 0, 0, 0))
            ImageDraw.Draw(sh).rounded_rectangle((x0 + i * step + 6, y + 8, x0 + i * step + 156, y + 222), 16, fill=(0, 0, 0, 110))
            im.alpha_composite(sh.filter(ImageFilter.GaussianBlur(7)))
            im.alpha_composite(img, (x0 + i * step, y))

    hand(dealer, 84, hide_dealer)
    hand(player, 372)
    dd = ImageDraw.Draw(im)

    def badge(x, y, label, val):
        dd.rounded_rectangle((x - 118, y - 26, x + 118, y + 26), 26, fill=(0, 0, 0, 170), outline=gfx_GOLD, width=2)
        gfx_text(dd, (x - 38, y), label, 22, gfx_GOLD_L, spacing=3)
        gfx_text(dd, (x + 78, y), str(val), 30, gfx_IVORY, bold=1)

    badge(150, 192, "CROUPIER", dv if dv is not None else "?")
    badge(150, 480, "JOUEUR", pv if pv is not None else "?")
    # mise (pile de jetons)
    cx, cy = 880, 500
    for k, col in enumerate(((176, 20, 44), (30, 90, 160), (176, 20, 44))):
        gfx_chip(dd, cx, cy - k * 14, 46, col)
    dd.rounded_rectangle((cx - 78, cy + 52, cx + 78, cy + 90), 18, fill=(0, 0, 0, 190), outline=gfx_GOLD, width=2)
    gfx_text(dd, (cx, cy + 71), gfx_fmt(bet) + " AC", 24, gfx_GOLD_L, bold=1)

    if result:
        label, col = result
        band = Image.new("RGBA", (W, 76), (0, 0, 0, 0))
        bd = ImageDraw.Draw(band)
        bd.rounded_rectangle((120, 2, W - 120, 74), 36, fill=(0, 0, 0, 225), outline=col, width=4)
        gfx_text(bd, (W / 2, 38), label, 46, col, bold=1, spacing=10)
        im.alpha_composite(band, (0, 297))
    return gfx_to_png(im)


# ---------- Roulette animée ----------

gfx_ORDER = [0, 32, 15, 19, 4, 21, 2, 25, 17, 34, 6, 27, 13, 36, 11, 30, 8, 23, 10, 5, 24, 16, 33, 1, 20, 14, 31, 9, 22, 18, 29, 7, 28, 12, 35, 3, 26]
gfx_REDS = {1, 3, 5, 7, 9, 12, 14, 16, 18, 19, 21, 23, 25, 27, 30, 32, 34, 36}


def gfx_num_color(n):
    return (24, 120, 60) if n == 0 else (gfx_CRIMSON if n in gfx_REDS else (20, 20, 24))


def gfx_wheel(size):
    S = 2
    W = size * S
    R = W / 2
    im = Image.new("RGBA", (W, W), (0, 0, 0, 0))
    d = ImageDraw.Draw(im)

    def circ(r, **kw):
        d.ellipse((R - r, R - r, R + r, R + r), **kw)

    circ(R - 2, fill=(70, 40, 20))
    circ(R * 0.965, fill=(104, 62, 30))
    circ(R * 0.93, fill=gfx_GOLD_D)
    circ(R * 0.915, fill=gfx_GOLD)
    circ(R * 0.90, fill=(26, 26, 32))
    circ(R * 0.80, fill=(36, 36, 44))
    n = len(gfx_ORDER)
    w = 360 / n
    r_out, r_in = R * 0.76, R * 0.50
    for i, num in enumerate(gfx_ORDER):
        b = i * w - 90
        d.pieslice((R - r_out, R - r_out, R + r_out, R + r_out), b - w / 2, b + w / 2, fill=gfx_num_color(num), outline=gfx_GOLD, width=2)
    circ(r_in, fill=(30, 26, 34))
    for i, num in enumerate(gfx_ORDER):
        a = math.radians(i * w)
        t = Image.new("RGBA", (70 * S // 2, 40 * S // 2), (0, 0, 0, 0))
        gfx_text(ImageDraw.Draw(t), (t.width / 2, t.height / 2), str(num), 17 * S, gfx_IVORY, bold=0)
        t = t.rotate(-i * w, expand=True, resample=Image.BICUBIC)
        rr = R * 0.66
        im.alpha_composite(t, (int(R + rr * math.sin(a) - t.width / 2), int(R - rr * math.cos(a) - t.height / 2)))
    circ(r_in, outline=gfx_GOLD, width=3)
    circ(R * 0.46, fill=(54, 34, 20))
    circ(R * 0.40, fill=gfx_GOLD_D)
    for k in range(4):
        a = math.radians(k * 90 + 45)
        d.line((R, R, R + R * 0.40 * math.sin(a), R - R * 0.40 * math.cos(a)), fill=gfx_GOLD_L, width=5)
    circ(R * 0.17, fill=gfx_GOLD)
    circ(R * 0.10, fill=gfx_GOLD_L)
    return im.resize((size, size), gfx_LANCZOS)


def gfx_roulette_gif(number, size=360):
    wheel = gfx_wheel(size)
    bg = gfx_radial(size, size, (46, 36, 14), gfx_BLACK).convert("RGBA")
    bd = ImageDraw.Draw(bg)
    bd.rounded_rectangle((6, 6, size - 7, size - 7), 22, outline=gfx_GOLD_D, width=3)
    idx = gfx_ORDER.index(number)
    phi_f = (-idx * 360 / len(gfx_ORDER)) % 360 + 360 * 2
    n_frames = 38
    c = size / 2
    frames, durations = [], []
    for k in range(n_frames):
        p = k / (n_frames - 1)
        e_w = 1 - (1 - p) ** 2.4
        e_b = 1 - (1 - p) ** 1.9
        phi = phi_f - 360 * 2.2 * (1 - e_w)
        theta = 360 * 4.0 * (1 - e_b)
        drop = min(1.0, max(0.0, (p - 0.50) / 0.30))
        drop = drop * drop * (3 - 2 * drop)
        wob = math.sin(p * 40) * 0.025 * (1 - p) ** 1.5 * size
        r = (0.80 - 0.15 * drop) * c * 0.98 + wob
        fr = bg.copy()
        w2 = wheel.rotate(-phi, resample=Image.BICUBIC)
        fr.alpha_composite(w2, (0, 0))
        fd = ImageDraw.Draw(fr)
        bx, by = c + r * math.sin(math.radians(theta)), c - r * math.cos(math.radians(theta))
        br = size * 0.022
        fd.ellipse((bx - br + 2, by - br + 3, bx + br + 2, by + br + 3), fill=(0, 0, 0, 120))
        fd.ellipse((bx - br, by - br, bx + br, by + br), fill=(250, 250, 250))
        fd.ellipse((bx - br * 0.5, by - br * 0.6, bx, by - br * 0.1), fill=(255, 255, 255))
        gfx_text(fd, (c, size - 22), "LES JEUX SONT FAITS", 15, gfx_GOLD_L, spacing=3)
        frames.append(fr)
        durations.append(int(55 + 110 * p * p))
    final = frames[-1].copy()
    fd = ImageDraw.Draw(final)
    col = gfx_num_color(number)
    fd.ellipse((c - 44, c - 44, c + 44, c + 44), fill=col, outline=gfx_GOLD, width=4)
    gfx_text(fd, (c, c), str(number), 46, gfx_IVORY, bold=1)
    frames += [final, final]
    durations += [600, 7000]
    pal = [f.convert("RGB").quantize(colors=64, method=Image.MEDIANCUT, dither=Image.NONE) for f in frames]
    buf = io.BytesIO()
    pal[0].save(buf, "GIF", save_all=True, append_images=pal[1:], duration=durations, loop=0, optimize=False, disposal=1)
    return buf.getvalue()


# ---------- Pièce ----------

def gfx_coin_face(kind, R):
    S = 2
    W = R * 2 * S
    im = Image.new("RGBA", (W, W), (0, 0, 0, 0))
    d = ImageDraw.Draw(im)
    c = W / 2
    for i in range(R * S, 0, -2):
        t = 1 - i / (R * S)
        col = (int(gfx_GOLD_D[0] + (gfx_GOLD_L[0] - gfx_GOLD_D[0]) * t * 1.0), int(gfx_GOLD_D[1] + (gfx_GOLD_L[1] - gfx_GOLD_D[1]) * t * 1.0), int(gfx_GOLD_D[2] + (gfx_GOLD_L[2] - gfx_GOLD_D[2]) * t * 1.0))
        d.ellipse((c - i, c - i, c + i, c + i), fill=col)
    d.ellipse((c - R * S + 2, c - R * S + 2, c + R * S - 2, c + R * S - 2), outline=(110, 80, 14), width=6)
    ri = R * S * 0.82
    d.ellipse((c - ri, c - ri, c + ri, c + ri), outline=(110, 80, 14), width=5)
    for k in range(48):
        a = math.radians(k * 7.5)
        d.line((c + R * S * 0.86 * math.sin(a), c - R * S * 0.86 * math.cos(a), c + R * S * 0.95 * math.sin(a), c - R * S * 0.95 * math.cos(a)), fill=(110, 80, 14), width=4)
    dark = (96, 68, 10)
    if kind == "F":
        s = R * S
        d.polygon([(c - 0.52 * s, c + 0.28 * s), (c - 0.60 * s, c - 0.30 * s), (c - 0.28 * s, c - 0.02 * s), (c, c - 0.46 * s),
                   (c + 0.28 * s, c - 0.02 * s), (c + 0.60 * s, c - 0.30 * s), (c + 0.52 * s, c + 0.28 * s)], fill=dark)
        d.rectangle((c - 0.52 * s, c + 0.30 * s, c + 0.52 * s, c + 0.42 * s), fill=dark)
        for x, y in ((-0.60, -0.34), (0, -0.50), (0.60, -0.34)):
            d.ellipse((c + x * s - 0.07 * s, c + y * s - 0.07 * s, c + x * s + 0.07 * s, c + y * s + 0.07 * s), fill=dark)
        gfx_text(d, (c, c + 0.66 * s), "FACE", int(0.2 * s), dark, bold=1, spacing=10)
    else:
        s = R * S
        gfx_text(d, (c, c - 0.02 * s), "AC", int(0.78 * s), dark, bold=3)
        gfx_text(d, (c, c - 0.58 * s), "AURUM", int(0.17 * s), dark, bold=1, spacing=8)
        gfx_text(d, (c, c + 0.58 * s), "PILE", int(0.2 * s), dark, bold=1, spacing=10)
    return im.resize((R * 2, R * 2), gfx_LANCZOS)


def gfx_coin_gif(side, size=340):
    R = int(size * 0.28)
    front, back = gfx_coin_face("P", R), gfx_coin_face("F", R)
    bg = gfx_radial(size, size, (52, 40, 14), gfx_BLACK).convert("RGBA")
    ImageDraw.Draw(bg).rounded_rectangle((6, 6, size - 7, size - 7), 22, outline=gfx_GOLD_D, width=3)
    n_frames = 32
    total = 2 * math.pi * 4 + (0 if side == "P" else math.pi)
    ground = size * 0.78
    frames, durations = [], []
    for k in range(n_frames):
        p = k / (n_frames - 1)
        e = 1 - (1 - p) ** 2.2
        th = total * e
        height = 4 * p * (1 - p) * size * 0.34
        cy = ground - R - height
        sy = abs(math.cos(th))
        face = front if math.cos(th) >= 0 else back
        h = max(3, int(2 * R * sy))
        fr = bg.copy()
        sh = Image.new("RGBA", (size, size), (0, 0, 0, 0))
        sw = int(R * (1.0 - 0.45 * (height / (size * 0.34 + 1))))
        ImageDraw.Draw(sh).ellipse((size / 2 - sw, ground - 8, size / 2 + sw, ground + 14), fill=(0, 0, 0, 150))
        fr.alpha_composite(sh.filter(ImageFilter.GaussianBlur(5)))
        img = face.resize((2 * R, h), gfx_LANCZOS)
        if sy < 0.12:
            rim = Image.new("RGBA", (2 * R, h), gfx_GOLD_D)
            m = Image.new("L", (2 * R, h), 0)
            ImageDraw.Draw(m).ellipse((0, 0, 2 * R - 1, h - 1), fill=255)
            img = Image.composite(rim, Image.new("RGBA", (2 * R, h), (0, 0, 0, 0)), m)
        fr.alpha_composite(img, (int(size / 2 - R), int(cy - h / 2)))
        frames.append(fr)
        durations.append(int(50 + 90 * p * p))
    final = frames[-1].copy()
    gfx_text(ImageDraw.Draw(final), (size / 2, size - 28), "PILE" if side == "P" else "FACE", 26, gfx_GOLD_L, bold=1, spacing=10)
    frames += [final, final]
    durations += [500, 7000]
    pal = [f.convert("RGB").quantize(colors=64, method=Image.MEDIANCUT, dither=Image.NONE) for f in frames]
    buf = io.BytesIO()
    pal[0].save(buf, "GIF", save_all=True, append_images=pal[1:], duration=durations, loop=0, optimize=False, disposal=1)
    return buf.getvalue()


# ---------- Bannières de gros gains ----------

def gfx_win_banner(amount, jackpot=False):
    W, H = 1000, 520
    im = gfx_radial(W, H, (70, 50, 10) if not jackpot else (90, 12, 30), gfx_BLACK).convert("RGBA")
    ov = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    od = ImageDraw.Draw(ov)
    cx, cy = W / 2, H / 2
    for i in range(24):
        a0 = math.radians(i * 15)
        a1 = math.radians(i * 15 + 7)
        L = 900
        od.polygon([(cx, cy), (cx + L * math.sin(a0), cy - L * math.cos(a0)), (cx + L * math.sin(a1), cy - L * math.cos(a1))], fill=(246, 220, 130, 26))
    im.alpha_composite(ov)
    d = ImageDraw.Draw(im)
    gfx_gold_frame(d, W, H, 14, 30)
    rnd = random.Random(7)
    for _ in range(34):
        x, y, r = rnd.randint(50, W - 50), rnd.randint(40, H - 40), rnd.randint(8, 20)
        if abs(x - cx) < 330 and abs(y - cy) < 120:
            continue
        d.ellipse((x - r, y - r, x + r, y + r), fill=gfx_GOLD, outline=gfx_GOLD_D, width=3)
        d.ellipse((x - r * 0.55, y - r * 0.55, x + r * 0.55, y + r * 0.55), outline=gfx_GOLD_L, width=2)
    if jackpot:
        gfx_text(d, (cx, 120), "J A C K P O T", 112, gfx_GOLD_L, bold=3, spacing=8, shadow=True)
        gfx_text(d, (cx, 245), "7  7  7", 120, gfx_CRIMSON, bold=4, spacing=30, shadow=True)
    else:
        gfx_text(d, (cx, 145), "B I G   W I N", 120, gfx_GOLD_L, bold=3, spacing=10, shadow=True)
    gfx_text(d, (cx, 380), "+" + gfx_fmt(amount) + " AC", 104, gfx_IVORY, bold=2, shadow=True)
    gfx_text(d, (cx, 470), "A U R U M   C A S I N O", 24, gfx_GOLD, spacing=8)
    return gfx_to_png(im)


# ======================================================================
# 9. PARTIES : slots, pile ou face, dés, roulette, blackjack
# ======================================================================



# ---------- outils ----------

def parse_bet(arg, balance, cfg):
    a = (arg or "").strip().lower().replace("_", "").replace(" ", "")
    if a in ("all", "tout", "max", "allin"):
        return max(0, min(balance, cfg["max"]))
    mult = 1
    if a.endswith("k"):
        mult, a = 1000, a[:-1]
    elif a.endswith("m"):
        mult, a = 1_000_000, a[:-1]
    try:
        return int(float(a.replace(",", ".")) * mult)
    except ValueError:
        return None


def deny(ctx, text):
    if ctx.get("ack"):
        ctx["ack"](text, True)
    else:
        tg_send(ctx["chat_id"], text, reply_to=ctx.get("reply_to"))


def show(ctx, text, kbd=None):
    """Envoie un message, ou modifie celui du menu en cours (utile pour animer)."""
    mid = ctx.get("edit_msg")
    if mid:
        tg_edit(ctx["chat_id"], mid, text, kbd)
        return mid
    m = tg_send(ctx["chat_id"], text, kbd, ctx.get("reply_to"))
    ctx["edit_msg"] = m["message_id"]
    return m["message_id"]


def _guard(ctx, rid):
    """Si une erreur survient après la mise, on rembourse pour ne jamais perdre de pièces."""
    try:
        with db_tx() as conn:
            refund(conn, rid, "error")
    except Exception:
        pass


def _maybe_bigwin(ctx, game, net, bet, mult):
    if net >= 5000 and net >= 10 * bet:
        label = GAMES[game]["label"]
        text = bigwin_text(ctx["user"], label, net, mult)
        try:
            tg_send_photo(ctx["chat_id"], gfx_win_banner(net), text)
        except Exception:
            tg_send(ctx["chat_id"], text)


def _jackpot_announce(ctx, pool):
    u = ctx["user"]
    text = "💎🚨 <b>JACKPOT !</b> 🚨💎\n%s\n%s remporte la cagnotte : <b>+%s AC</b> !" % (LINE, mention(u), fmt(pool))
    try:
        tg_send_photo(ctx["chat_id"], gfx_win_banner(pool, True), text)
    except Exception:
        tg_send(ctx["chat_id"], text)


# ---------- point d'entrée ----------

def bet_menu(ctx, game):
    u = ctx["user"]
    with db_tx() as conn:
        row = ensure_user(conn, u)
        cfg = db_game_cfg(conn, game)
    if not cfg["enabled"]:
        return deny(ctx, "🚧 Ce jeu est fermé pour le moment.")
    if ctx.get("ack"):
        ctx["ack"]()
    show(ctx, bet_prompt(game, u, row["balance"], cfg), chips_kb(game, u["id"], cfg, row["balance"]))


def play_start(ctx, game, bet_arg):
    """bet_arg : texte saisi ('500', '2k', 'all') ou entier."""
    u = ctx["user"]
    with db_tx() as conn:
        row = ensure_user(conn, u)
        cfg = db_game_cfg(conn, game)
        bet = bet_arg if isinstance(bet_arg, int) else parse_bet(bet_arg, row["balance"], cfg)
        err = "Mise invalide. Exemple : /%s 500" % COMMAND_NAME[game] if bet is None else (
            precheck(conn, u["id"], game, bet))
    if err:
        return deny(ctx, err)
    if ctx.get("ack"):
        ctx["ack"]()
    if game == "slots":
        return play_slots(ctx, bet)
    if game == "blackjack":
        return bj_start(ctx, bet)
    if game == "coinflip":
        return show(ctx, "🪙 <b>PILE OU FACE</b>\n%s\nMise : <b>%s AC</b>\nChoisis ton côté :" % (LINE, fmt(bet)),
                    kb([btn("🪙 Pile", "cf:%s:%s:P" % (u["id"], bet)), btn("👑 Face", "cf:%s:%s:F" % (u["id"], bet))],
                       [btn("⬅️ Changer la mise", "p:coinflip:%s" % u["id"])]))
    if game == "dice":
        uid = u["id"]
        return show(ctx, "🎲 <b>DÉS</b>\n%s\nMise : <b>%s AC</b>\nPrédis le résultat :" % (LINE, fmt(bet)),
                    kb([btn("⬇️ Bas 1-3 (×1,94)", "dc:%s:%s:L" % (uid, bet)),
                        btn("⬆️ Haut 4-6 (×1,94)", "dc:%s:%s:H" % (uid, bet))],
                       [btn(str(i), "dc:%s:%s:%s" % (uid, bet, i)) for i in range(1, 7)],
                       [btn("⬅️ Changer la mise", "p:dice:%s" % uid)]))
    if game == "roulette":
        return roulette_menu(ctx, bet)


# ---------- Slots ----------

def play_slots(ctx, bet):
    u, chat = ctx["user"], ctx["chat_id"]
    with db_tx() as conn:
        rid, bal = place_bet(conn, u["id"], "slots", bet)
    if rid is None:
        return deny(ctx, bal)
    try:
        if ctx.get("edit_msg"):
            tg_edit(chat, ctx["edit_msg"], "🎰 <b>SLOTS</b> · mise <b>%s AC</b>" % fmt(bet))
        dm = tg_send_dice(chat, "🎰", ctx.get("reply_to"))
        value = dm["dice"]["value"]
        mult, title, syms, jack = slots_evaluate(value)
        time.sleep(3.3)
        with db_tx() as conn:
            payout, pool = int(bet * mult), 0
            if jack:
                pool = jackpot_take(conn)
                payout += pool
            res = settle(conn, rid, payout, {"dice": value, "mult": mult, "jackpot": pool})
            jp = jackpot_amount(conn)
    except Exception:
        _guard(ctx, rid)
        raise
    text = (
        "🎰 <b>AURUM SLOTS</b>\n%s\n👤 %s\n┃ %s ┃ %s ┃ %s ┃\n<b>%s</b>\n%s\n%s\n💎 Jackpot : %s AC%s"
    ) % (LINE, mention(u), syms[0], syms[1], syms[2], title, LINE,
         result_lines(bet, payout, res["balance"]), fmt(jp), bonus_lines(res))
    tg_send(chat, text, after_game_kb("slots", u["id"], bet, res["balance"]), dm["message_id"])
    if jack:
        _jackpot_announce(ctx, pool)
    else:
        _maybe_bigwin(ctx, "slots", res["net"], bet, mult)


# ---------- Pile ou Face ----------

def play_coinflip(ctx, bet, side):
    u = ctx["user"]
    with db_tx() as conn:
        rid, bal = place_bet(conn, u["id"], "coinflip", bet)
    if rid is None:
        return deny(ctx, bal)
    if ctx.get("ack"):
        ctx["ack"]()
    chosen = "Pile" if side == "P" else "Face"
    try:
        outcome = _rng.choice(["P", "F"])
        win = outcome == side
        payout = int(bet * 1.96) if win else 0
        head = "🪙 <b>PILE OU FACE</b>\n%s\n👤 %s · tu choisis <b>%s</b>\n" % (LINE, mention(u), chosen)
        anim = None
        try:
            if ctx.get("edit_msg"):
                tg_edit(ctx["chat_id"], ctx["edit_msg"], "🪙 <b>PILE OU FACE</b> · mise <b>%s AC</b> · <b>%s</b>" % (fmt(bet), chosen))
            anim = tg_send_animation(ctx["chat_id"], gfx_coin_gif(outcome), head + "🌀 La pièce est lancée…", 340,
                                     None, ctx.get("reply_to"))
            time.sleep(3.2)
        except Exception:
            anim = None
        with db_tx() as conn:
            res = settle(conn, rid, payout, {"side": side, "outcome": outcome})
    except Exception:
        _guard(ctx, rid)
        raise
    text = head + "La pièce tombe sur <b>%s</b> %s\n%s\n%s%s" % (
        "Pile" if outcome == "P" else "Face", "🪙" if outcome == "P" else "👑", LINE,
        result_lines(bet, payout, res["balance"]), bonus_lines(res))
    kbd = after_game_kb("coinflip", u["id"], bet, res["balance"])
    if anim:
        tg_edit_caption(ctx["chat_id"], anim["message_id"], text, kbd)
    else:
        show(ctx, text, kbd)
    if win:
        _maybe_bigwin(ctx, "coinflip", res["net"], bet, 1.96)


# ---------- Dés ----------

def play_dice(ctx, bet, choice):
    u, chat = ctx["user"], ctx["chat_id"]
    if choice not in ("L", "H") and not (choice.isdigit() and 1 <= int(choice) <= 6):
        return deny(ctx, "Choix invalide.")
    with db_tx() as conn:
        rid, bal = place_bet(conn, u["id"], "dice", bet)
    if rid is None:
        return deny(ctx, bal)
    if ctx.get("ack"):
        ctx["ack"]()
    label = {"L": "Bas (1-3)", "H": "Haut (4-6)"}.get(choice, "le %s" % choice)
    try:
        show(ctx, "🎲 <b>DÉS</b> · mise <b>%s AC</b> · ton pari : <b>%s</b>" % (fmt(bet), label))
        dm = tg_send_dice(chat, "🎲", ctx.get("reply_to"))
        value = dm["dice"]["value"]
        time.sleep(3.0)
        if choice == "L":
            mult, win = 1.94, value <= 3
        elif choice == "H":
            mult, win = 1.94, value >= 4
        else:
            mult, win = 5.7, value == int(choice)
        payout = int(bet * mult) if win else 0
        with db_tx() as conn:
            res = settle(conn, rid, payout, {"choice": choice, "dice": value})
    except Exception:
        _guard(ctx, rid)
        raise
    text = "🎲 <b>DÉS</b>\n%s\n👤 %s · pari : %s\nRésultat : <b>%s</b>\n%s\n%s%s" % (
        LINE, mention(u), label, value, LINE, result_lines(bet, payout, res["balance"]), bonus_lines(res))
    tg_send(chat, text, after_game_kb("dice", u["id"], bet, res["balance"]), dm["message_id"])
    if win:
        _maybe_bigwin(ctx, "dice", res["net"], bet, mult)


# ---------- Roulette ----------

def roulette_menu(ctx, bet):
    uid = ctx["user"]["id"]

    def b(txt, t):
        return btn(txt, "rl:%s:%s:%s" % (uid, bet, t))

    return show(
        ctx, "🎡 <b>ROULETTE</b>\n%s\nMise : <b>%s AC</b>\nSur quoi paries-tu ?" % (LINE, fmt(bet)),
        kb([b("🔴 Rouge ×2", "red"), b("⚫ Noir ×2", "black")],
           [b("Pair ×2", "even"), b("Impair ×2", "odd")],
           [b("1-18 ×2", "low"), b("19-36 ×2", "high")],
           [b("1-12 ×3", "d1"), b("13-24 ×3", "d2"), b("25-36 ×3", "d3")],
           [btn("🎯 Numéro plein ×36", "rn:%s:%s" % (uid, bet))],
           [btn("⬅️ Changer la mise", "p:roulette:%s" % uid)]))


def roulette_numbers(ctx, bet):
    uid = ctx["user"]["id"]
    rows = [[btn("🟢 0", "rl:%s:%s:n0" % (uid, bet))]]
    nums = list(range(1, 37))
    for i in range(0, 36, 6):
        rows.append([btn("%s%d" % ("🔴" if n in ROULETTE_RED else "⚫", n), "rl:%s:%s:n%d" % (uid, bet, n))
                     for n in nums[i:i + 6]])
    rows.append([btn("⬅️ Retour", "g:roulette:%s:%s" % (uid, bet))])
    return show(ctx, "🎯 <b>NUMÉRO PLEIN</b> · mise <b>%s AC</b> · gain ×36\nChoisis ton numéro :" % fmt(bet), kb(*rows))


def play_roulette(ctx, bet, bet_type):
    u = ctx["user"]
    if not roulette_valid(bet_type):
        return deny(ctx, "Pari invalide.")
    with db_tx() as conn:
        rid, bal = place_bet(conn, u["id"], "roulette", bet)
    if rid is None:
        return deny(ctx, bal)
    if ctx.get("ack"):
        ctx["ack"]()
    label, mult = roulette_label(bet_type)
    head = "🎡 <b>ROULETTE EUROPÉENNE</b>\n%s\n👤 %s\nPari : <b>%s</b> · mise %s AC\n" % (LINE, mention(u), label, fmt(bet))
    try:
        n = roulette_spin()
        win = roulette_wins(bet_type, n)
        payout = bet * mult if win else 0
        anim = None
        try:
            if ctx.get("edit_msg"):
                tg_edit(ctx["chat_id"], ctx["edit_msg"], "🎡 <b>ROULETTE</b> · mise <b>%s AC</b> · <b>%s</b>" % (fmt(bet), label))
            anim = tg_send_animation(ctx["chat_id"], gfx_roulette_gif(n), head + "⚪ La bille tourne…", 360,
                                     None, ctx.get("reply_to"))
            time.sleep(4.0)
        except Exception:
            anim = None
        with db_tx() as conn:
            res = settle(conn, rid, payout, {"bet_type": bet_type, "number": n})
    except Exception:
        _guard(ctx, rid)
        raise
    text = head + "La bille s'arrête sur\n%s <b>%d</b>\n%s\n%s%s" % (
        roulette_color(n), n, LINE, result_lines(bet, payout, res["balance"]), bonus_lines(res))
    kbd = after_game_kb("roulette", u["id"], bet, res["balance"])
    if anim:
        tg_edit_caption(ctx["chat_id"], anim["message_id"], text, kbd)
    else:
        show(ctx, text, kbd)
    if win:
        _maybe_bigwin(ctx, "roulette", res["net"], bet, mult)


# ---------- Blackjack ----------

def _bj_text(u, g, finished=False, outcome=None, pay=0, res=None):
    player, dealer, bet = g["player"], g["dealer"], g["bet"]
    dv = bj_value(dealer) if finished else bj_value(dealer[:1])
    head = "🃏 <b>BLACKJACK</b> · mise <b>%s AC</b>%s\n%s\n" % (fmt(bet), " (doublée)" if g["doubled"] else "", LINE)
    body = "🎩 Croupier (%s) : <code>%s</code>\n👤 %s (%s) : <code>%s</code>\n%s\n" % (
        dv, bj_hand_str(dealer, hide_second=not finished), uname(u), bj_value(player),
        bj_hand_str(player), LINE)
    if not finished:
        return head + body + "👇 À toi de jouer !"
    titles = {"blackjack": "🎉 <b>BLACKJACK !</b> (paiement 3:2)", "win": "🏆 <b>Tu bats le croupier !</b>",
              "push": "🤝 <b>Égalité</b>", "bust": "💥 <b>Tu dépasses 21</b>", "lose": "😬 <b>Le croupier gagne</b>"}
    return head + body + titles[outcome] + "\n" + result_lines(g["bet"], pay, res["balance"]) + bonus_lines(res)


BJ_RESULT = {"blackjack": ("BLACKJACK !", gfx_GOLD_L), "win": ("GAGNE !", (126, 231, 150)),
             "push": ("EGALITE", (232, 232, 232)), "bust": ("BUST", (240, 96, 96)), "lose": ("PERDU", (240, 96, 96))}
BJ_TITLES = {"blackjack": "🎉 <b>BLACKJACK !</b> (paiement 3:2)", "win": "🏆 <b>Tu bats le croupier !</b>",
             "push": "🤝 <b>Égalité</b>", "bust": "💥 <b>Tu dépasses 21</b>", "lose": "😬 <b>Le croupier gagne</b>"}


def _bj_caption(u, g, finished=False, outcome=None, pay=0, res=None):
    head = "🃏 <b>BLACKJACK</b> · mise <b>%s AC</b>%s\n%s\n👤 %s\n" % (
        fmt(g["bet"]), " (doublée)" if g["doubled"] else "", LINE, mention(u))
    if not finished:
        return head + "👇 À toi de jouer !"
    return head + BJ_TITLES[outcome] + "\n" + result_lines(g["bet"], pay, res["balance"]) + bonus_lines(res)


def _bj_image(g, finished=False, outcome=None):
    p, dl = g["player"], g["dealer"]
    return gfx_blackjack_table(p, dl, not finished, g["bet"], BJ_RESULT[outcome] if finished else None,
                               bj_value(p), bj_value(dl) if finished else bj_value(dl[:1]))


def _bj_update(chat, mid, u, g, kbd, finished=False, outcome=None, pay=0, res=None):
    """Met à jour la table (image). Si l'image échoue, on retombe sur la version texte."""
    try:
        tg_edit_photo(chat, mid, _bj_image(g, finished, outcome), _bj_caption(u, g, finished, outcome, pay, res), kbd)
    except Exception:
        tg_edit(chat, mid, _bj_text(u, g, finished, outcome, pay, res), kbd)


def _bj_kb(gid, n_cards, can_double):
    row = [btn("➕ Tirer", "bj:%s:h:%s" % (gid, n_cards)), btn("✋ Rester", "bj:%s:s:%s" % (gid, n_cards))]
    rows = [row]
    if can_double:
        rows.append([btn("⏫ Doubler", "bj:%s:d:%s" % (gid, n_cards))])
    return kb(*rows)


def _bj_apply(conn, g, action):
    """Applique une action. Retourne un dict : error | (finished, outcome, pay, res, g)."""
    deck, player, dealer = g["deck"], g["player"], g["dealer"]
    bet, doubled, uid = g["bet"], g["doubled"], g["user_id"]
    finished = False
    if action == "d":
        if len(player) != 2 or doubled:
            return {"error": "Tu ne peux doubler qu'avec tes 2 premières cartes."}
        if debit(conn, uid, bet, "double:blackjack", g["round_id"]) is None:
            return {"error": "💸 Solde insuffisant pour doubler."}
        conn.execute("UPDATE rounds SET bet = bet + %s WHERE id=%s", (bet, g["round_id"]))
        jackpot_add(conn, bet)
        bet, doubled = bet * 2, True
        player.append(deck.pop())
        finished = True
    elif action == "h":
        player.append(deck.pop())
        finished = bj_value(player) >= 21
    elif action == "s":
        finished = True
    g = dict(g, bet=bet, doubled=doubled, deck=deck, player=player, dealer=dealer)
    if not finished:
        conn.execute("UPDATE bj_games SET deck=%s, player=%s WHERE id=%s",
                     (Jsonb(deck), Jsonb(player), g["id"]))
        return {"finished": False, "g": g}
    if bj_value(player) <= 21 and not bj_is_blackjack(player):
        bj_dealer_play(deck, dealer)
    pay, outcome = bj_payout(bet, player, dealer)
    res = settle(conn, g["round_id"], pay, {"player": player, "dealer": dealer, "outcome": outcome})
    conn.execute("UPDATE bj_games SET status='done', deck=%s, player=%s, dealer=%s, doubled=%s, bet=%s WHERE id=%s",
                 (Jsonb(deck), Jsonb(player), Jsonb(dealer), doubled, bet, g["id"]))
    return {"finished": True, "outcome": outcome, "pay": pay, "res": res, "g": g}


def bj_start(ctx, bet):
    u, chat = ctx["user"], ctx["chat_id"]
    with db_tx() as conn:
        old = conn.execute("SELECT * FROM bj_games WHERE user_id=%s AND status='active' FOR UPDATE",
                           (u["id"],)).fetchone()
        stale_msg = None
        if old:
            age = conn.execute("SELECT EXTRACT(EPOCH FROM now() - %s)::int AS s", (old["created_at"],)).fetchone()["s"]
            if age < 600:
                return deny(ctx, "🃏 Tu as déjà une partie en cours : termine-la d'abord !")
            out = _bj_apply(conn, old, "s")          # partie abandonnée : on la clôt
            stale_msg = (old["chat_id"], old["message_id"],
                         _bj_caption(u, out["g"], True, out["outcome"], out["pay"], out["res"]))
            conn.execute("UPDATE users SET last_play_at = NULL WHERE id=%s", (u["id"],))
        rid, bal = place_bet(conn, u["id"], "blackjack", bet)
        if rid is None:
            return deny(ctx, bal)
        deck = bj_new_deck()
        player, dealer = [deck.pop(), deck.pop()], [deck.pop(), deck.pop()]
        gid = conn.execute(
            "INSERT INTO bj_games (round_id, user_id, chat_id, bet, deck, player, dealer) "
            "VALUES (%s,%s,%s,%s,%s,%s,%s) RETURNING id",
            (rid, u["id"], chat, bet, Jsonb(deck), Jsonb(player), Jsonb(dealer))).fetchone()["id"]
        g = {"id": gid, "round_id": rid, "user_id": u["id"], "bet": bet, "deck": deck, "player": player,
             "dealer": dealer, "doubled": False}
        natural = bj_is_blackjack(player) or bj_is_blackjack(dealer)
        out = _bj_apply(conn, g, "s") if natural else None
    if stale_msg and stale_msg[1]:
        try:
            tg_edit(stale_msg[0], stale_msg[1], stale_msg[2])
        except TelegramError:
            pass
    if ctx.get("ack"):
        ctx["ack"]()
    try:
        if ctx.get("edit_msg"):
            tg_edit(chat, ctx["edit_msg"], "🃏 <b>BLACKJACK</b> · mise <b>%s AC</b>" % fmt(bet))
        if natural:
            g2 = out["g"]
            kbd = after_game_kb("blackjack", u["id"], bet, out["res"]["balance"])
            try:
                m = tg_send_photo(chat, _bj_image(g2, True, out["outcome"]),
                                  _bj_caption(u, g2, True, out["outcome"], out["pay"], out["res"]), kbd, ctx.get("reply_to"))
            except Exception:
                m = tg_send(chat, _bj_text(u, g2, True, out["outcome"], out["pay"], out["res"]), kbd, ctx.get("reply_to"))
        else:
            kbd = _bj_kb(gid, 2, bal >= bet)
            try:
                m = tg_send_photo(chat, _bj_image(g), _bj_caption(u, g), kbd, ctx.get("reply_to"))
            except Exception:
                m = tg_send(chat, _bj_text(u, g), kbd, ctx.get("reply_to"))
            with db_tx() as conn:
                conn.execute("UPDATE bj_games SET message_id=%s WHERE id=%s", (m["message_id"], gid))
    except Exception:
        with db_tx() as conn:
            conn.execute("UPDATE bj_games SET status='done' WHERE id=%s", (gid,))
            refund(conn, rid, "error")
        raise


def bj_action(ctx, gid, action, n_cards):
    u, chat = ctx["user"], ctx["chat_id"]
    with db_tx() as conn:
        g = conn.execute("SELECT * FROM bj_games WHERE id=%s FOR UPDATE", (gid,)).fetchone()
        if not g or g["status"] != "active":
            if ctx.get("msg_id"):
                tg_strip_kb(chat, ctx["msg_id"])
            return ctx["ack"]("Cette partie est terminée.", False)
        if g["user_id"] != u["id"]:
            return ctx["ack"]("🎩 Ce n'est pas ta partie ! Lance la tienne avec /blackjack", False)
        if len(g["player"]) != n_cards:
            return ctx["ack"]("Action déjà prise en compte ✅", False)
        out = _bj_apply(conn, g, action)
    if "error" in out:
        return ctx["ack"](out["error"], True)
    ctx["ack"]()
    g = out["g"]
    if out["finished"]:
        _bj_update(chat, ctx["msg_id"], u, g,
                   after_game_kb("blackjack", u["id"], g["bet"] if not g["doubled"] else g["bet"] // 2, out["res"]["balance"]),
                   True, out["outcome"], out["pay"], out["res"])
        _maybe_bigwin(ctx, "blackjack", out["res"]["net"], g["bet"], 2)
    else:
        _bj_update(chat, ctx["msg_id"], u, g, _bj_kb(gid, len(g["player"]), False))


# ======================================================================
# 10. COMMANDES DU COMPTE
# ======================================================================

GAME_ICON = {g: v["emoji"] for g, v in GAMES.items()}


def acc_reply(ctx, text, kbd=None):
    """Répond en modifiant le message du menu (callback) ou en envoyant un nouveau message."""
    if ctx.get("ack"):
        ctx["ack"]()
    if ctx.get("msg_id"):
        try:
            return tg_edit(ctx["chat_id"], ctx["msg_id"], text, kbd)
        except TelegramError:
            pass
    return tg_send(ctx["chat_id"], text, kbd, ctx.get("reply_to"))


_BANNER = {}


def lobby(ctx, text, kbd):
    """Accueil avec la bannière dorée (nouveau message) ou mise à jour du menu (bouton)."""
    if ctx.get("msg_id"):
        return acc_reply(ctx, text, kbd)
    if ctx.get("ack"):
        ctx["ack"]()
    try:
        if "png" not in _BANNER:
            _BANNER["png"] = gfx_banner()
        return tg_send_photo(ctx["chat_id"], _BANNER["png"], text, kbd, ctx.get("reply_to"))
    except Exception:
        return tg_send(ctx["chat_id"], text, kbd, ctx.get("reply_to"))


def acc_welcome(ctx):
    with db_tx() as conn:
        ensure_user(conn, ctx["user"])
        start = db_setting(conn, "start_balance")
    lobby(ctx, welcome_text(ctx["user"], start), main_menu_kb())


def acc_menu(ctx):
    lobby(ctx, menu_text(), main_menu_kb())


def acc_games(ctx):
    with db_tx() as conn:
        ensure_user(conn, ctx["user"])
    acc_reply(ctx, "%s\n%s\n🎮 <b>Choisis ton jeu</b>" % (BRAND, LINE), games_kb(ctx["user"]["id"]))


def acc_profile(ctx):
    with db_tx() as conn:
        u = ensure_user(conn, ctx["user"])
        rank = conn.execute("SELECT count(*) + 1 AS r FROM users WHERE balance > %s AND NOT banned",
                            (u["balance"],)).fetchone()["r"]
    acc_reply(ctx, profile_text(u, rank), kb([btn("🎁 Bonus", "m:daily"), btn("🕘 Historique", "m:hist")],
                                           [btn("🎮 Jouer", "m:games"), btn("🏠 Menu", "m:main")]))


def acc_daily(ctx):
    tz = ZoneInfo(TIMEZONE)
    today = datetime.now(tz).date()
    with db_tx() as conn:
        u = ensure_user(conn, ctx["user"])
        if u["banned"]:
            return acc_reply(ctx, "⛔ Ton accès au casino est suspendu.")
        if u["last_daily"] == today:
            return acc_reply(ctx, "%s\n%s\n⏳ Tu as déjà récupéré ton bonus aujourd'hui.\n🔥 Série en cours : <b>%s jour(s)</b>\n"
                              "Reviens demain pour l'augmenter !" % (BRAND, LINE, u["daily_streak"]),
                         kb([btn("🎮 Jouer", "m:games"), btn("🏠 Menu", "m:main")]))
        streak = u["daily_streak"] + 1 if u["last_daily"] == today - timedelta(days=1) else 1
        base = int(db_setting(conn, "daily_base"))
        step = int(db_setting(conn, "daily_step"))
        cap = int(db_setting(conn, "daily_max_streak"))
        _i, vname, vemoji, vmult, _n = vip_tier(u["total_wagered"])
        amount = int((base + step * (min(streak, cap) - 1)) * vmult)
        claimed = conn.execute(
            "UPDATE users SET last_daily=%s, daily_streak=%s WHERE id=%s "
            "AND (last_daily IS NULL OR last_daily < %s) RETURNING id", (today, streak, u["id"], today)).fetchone()
        if not claimed:
            return acc_reply(ctx, "⏳ Bonus déjà récupéré.")
        bal = credit(conn, u["id"], amount, "daily", streak)
    vip_txt = "  (%s %s ×%s)" % (vemoji, vname, vmult) if vmult > 1 else ""
    acc_reply(ctx, "%s\n%s\n🎁 <b>BONUS QUOTIDIEN</b>\n+<b>%s AC</b>%s\n🔥 Série : <b>%s jour(s)</b>\n"
               "💰 Solde : <b>%s AC</b>\n\n<i>Reviens demain, le bonus grandit chaque jour !</i>" % (
        BRAND, LINE, fmt(amount), vip_txt, streak, fmt(bal)),
          kb([btn("🎮 Jouer", "m:games"), btn("🏠 Menu", "m:main")]))


def acc_top(ctx, tab="fortune"):
    with db_tx() as conn:
        ensure_user(conn, ctx["user"])
        if tab == "week":
            rows = conn.execute(
                "SELECT u.first_name, SUM(r.payout - r.bet)::bigint AS score FROM rounds r "
                "JOIN users u ON u.id = r.user_id WHERE r.status='done' AND NOT u.banned "
                "AND r.created_at > now() - interval '7 days' GROUP BY u.id, u.first_name "
                "ORDER BY score DESC LIMIT 10").fetchall()
        else:
            tab = "fortune"
            rows = conn.execute("SELECT first_name, balance AS score FROM users WHERE NOT banned "
                                "ORDER BY balance DESC LIMIT 10").fetchall()
    acc_reply(ctx, top_text(rows, tab), top_kb(tab))


def acc_history(ctx):
    tz = ZoneInfo(TIMEZONE)
    with db_tx() as conn:
        ensure_user(conn, ctx["user"])
        rows = conn.execute("SELECT game, bet, payout, status, created_at FROM rounds WHERE user_id=%s "
                            "AND status <> 'open' ORDER BY id DESC LIMIT 10", (ctx["user"]["id"],)).fetchall()
    lines = ["%s\n%s\n🕘 <b>TES 10 DERNIÈRES PARTIES</b>\n%s" % (BRAND, LINE, LINE)]
    if not rows:
        lines.append("Aucune partie pour l'instant. Lance-toi ! 🎰")
    for r in rows:
        net = r["payout"] - r["bet"]
        sign = "🟢 +" if net > 0 else ("⚪ " if net == 0 else "🔴 ")
        lines.append("%s %s  %s%s AC  <i>%s</i>" % (
            GAME_ICON.get(r["game"], "🎲"), GAMES.get(r["game"], {}).get("label", r["game"]),
            sign, fmt(net), r["created_at"].astimezone(tz).strftime("%d/%m %H:%M")))
    acc_reply(ctx, "\n".join(lines), kb([btn("👤 Profil", "m:profile"), btn("🏠 Menu", "m:main")]))


def acc_jackpot(ctx):
    with db_tx() as conn:
        ensure_user(conn, ctx["user"])
        amount = jackpot_amount(conn)
    acc_reply(ctx, "%s\n%s\n💎 <b>JACKPOT</b>\nLa cagnotte grossit à chaque mise !\n\n💰 <b>%s AC</b>\n\n"
               "Pour la décrocher : 7️⃣7️⃣7️⃣ aux Slots." % (BRAND, LINE, fmt(amount)),
          kb([btn("🎰 Tenter ma chance", "p:slots:%s" % ctx["user"]["id"]), btn("🏠 Menu", "m:main")]))


def acc_rules(ctx, game=None):
    if game in RULES:
        return acc_reply(ctx, RULES[game], kb([btn("⬅️ Règles", "m:rules"), btn("🎮 Jouer", "p:%s:%s" % (game, ctx["user"]["id"]))]))
    acc_reply(ctx, "%s\n%s\n📖 <b>RÈGLES</b>\nChoisis un jeu :" % (BRAND, LINE), rules_kb())


def acc_tuto(ctx, n=1):
    n = max(1, min(len(TUTO), n))
    acc_reply(ctx, TUTO[n - 1], tuto_kb(n))


# ======================================================================
# 11. ADMINISTRATION, AIGUILLAGE ET POINT D'ENTRÉE
# ======================================================================

def is_admin(user):
    return ADMIN_ID is not None and user and user.get("id") == ADMIN_ID


ADMIN_HELP = (
    "🛠 <b>COMMANDES ADMIN</b>\n%s\n"
    "<code>/give [@pseudo|id] montant</code>\n<code>/take [@pseudo|id] montant</code>\n"
    "<code>/ban [@pseudo|id]</code>  ·  <code>/unban [@pseudo|id]</code>\n"
    "<code>/user [@pseudo|id]</code> : fiche d'un joueur\n"
    "<code>/setdaily base pas</code> : bonus quotidien (ex. 1000 250)\n"
    "<code>/setstart montant</code> : capital de départ\n"
    "<code>/setgame jeu min max</code> : limites (jeux : slots roulette blackjack dice coinflip)\n"
    "<code>/setjackpot montant</code>\n<code>/logs</code> : journal admin\n\n"
    "💡 Tu peux aussi <b>répondre au message d'un joueur</b> avec /give 5000 (sans pseudo)."
) % LINE


def admin_panel_kb():
    return kb(
        [btn("📊 Stats", "a:stats"), btn("👥 Joueurs", "a:players")],
        [btn("🎮 Jeux on/off", "a:games"), btn("🧹 Rembourser bloquées", "a:refund")],
        [btn("🧾 Journal", "a:logs"), btn("❓ Commandes", "a:help")],
    )


def _stats(conn):
    n = conn.execute("SELECT count(*) AS n, COALESCE(sum(balance),0)::bigint AS bal FROM users").fetchone()
    d = conn.execute("SELECT count(*) AS n, COALESCE(sum(bet),0)::bigint AS bet, COALESCE(sum(payout),0)::bigint AS pay "
                     "FROM rounds WHERE status='done' AND created_at > now() - interval '24 hours'").fetchone()
    opened = conn.execute("SELECT count(*) AS n FROM rounds WHERE status='open'").fetchone()["n"]
    return (
        "📊 <b>STATISTIQUES</b>\n%s\n👥 Joueurs : <b>%s</b>\n💰 Pièces en circulation : <b>%s AC</b>\n"
        "🎮 Parties (24 h) : <b>%s</b>\n💸 Misé (24 h) : %s AC\n🏦 Résultat maison (24 h) : <b>%s AC</b>\n"
        "💎 Jackpot : %s AC\n⏳ Parties ouvertes : %s"
    ) % (LINE, n["n"], fmt(n["bal"]), d["n"], fmt(d["bet"]), fmt(d["bet"] - d["pay"]), fmt(jackpot_amount(conn)), opened)


def _games_kb(conn):
    rows = []
    for g, base in GAMES.items():
        cfg = db_game_cfg(conn, g)
        rows.append([btn("%s %s %s  (%s-%s)" % ("🟢" if cfg["enabled"] else "🔴", cfg["emoji"], cfg["label"],
                                                fmt(cfg["min"]), fmt(cfg["max"])), "a:tg:%s" % g)])
    rows.append([btn("⬅️ Panneau", "a:panel")])
    return kb(*rows)


def _resolve(conn, msg, tokens):
    """Retourne (joueur ou None, tokens_restants). Cible : réponse à un message, id ou @pseudo."""
    reply = (msg or {}).get("reply_to_message")
    if reply and reply.get("from") and not reply["from"].get("is_bot"):
        return ensure_user(conn, reply["from"]), tokens
    if not tokens:
        return None, tokens
    t = tokens[0]
    if t.lstrip("-").isdigit():
        return get_user(conn, int(t)), tokens[1:]
    if t.startswith("@"):
        return conn.execute("SELECT * FROM users WHERE lower(username)=lower(%s)", (t[1:],)).fetchone(), tokens[1:]
    return None, tokens


def _pint(s):
    try:
        v = int(str(s).replace("k", "000").replace("_", ""))
        return v if v > 0 else None
    except (TypeError, ValueError):
        return None


def admin_command(ctx, cmd, args, msg):
    chat, aid = ctx["chat_id"], ctx["user"]["id"]
    reply_to = ctx.get("reply_to")
    tokens = args.split()

    def say(text, kbd=None):
        return tg_send(chat, text, kbd, reply_to)

    if cmd == "admin":
        with db_tx() as conn:
            return say("🛠 <b>PANNEAU ADMIN</b>\n%s\n%s" % (LINE, _stats(conn)), admin_panel_kb())
    if cmd == "logs":
        return say(_logs_text(), kb([btn("🛠 Panneau", "a:panel")]))
    with db_tx() as conn:
        if cmd in ("give", "take"):
            target, rest = _resolve(conn, msg, tokens)
            amount = _pint(rest[0]) if rest else None
            if not target or not amount:
                return say("Usage : <code>/give @pseudo 5000</code> (ou en réponse à un message).")
            if cmd == "give":
                bal = credit(conn, target["id"], amount, "admin:give", aid)
            else:
                amount = min(amount, target["balance"])
                bal = debit(conn, target["id"], amount, "admin:take", aid) if amount else target["balance"]
                if bal is None:
                    bal = target["balance"]
            db_admin_log(conn, aid, cmd, target["id"], str(amount))
            return say("✅ %s : <b>%s%s AC</b> pour %s\n💰 Nouveau solde : %s AC" % (
                "Ajouté" if cmd == "give" else "Retiré", "+" if cmd == "give" else "-", fmt(amount),
                mention(target), fmt(bal)))
        if cmd in ("ban", "unban"):
            target, _r = _resolve(conn, msg, tokens)
            if not target:
                return say("Joueur introuvable.")
            conn.execute("UPDATE users SET banned=%s WHERE id=%s", (cmd == "ban", target["id"]))
            db_admin_log(conn, aid, cmd, target["id"])
            return say("%s %s" % ("⛔ Suspendu :" if cmd == "ban" else "✅ Réactivé :", mention(target)))
        if cmd == "user":
            target, _r = _resolve(conn, msg, tokens)
            if not target:
                return say("Joueur introuvable.")
            last = conn.execute("SELECT game, bet, payout FROM rounds WHERE user_id=%s AND status='done' "
                                "ORDER BY id DESC LIMIT 5", (target["id"],)).fetchall()
            hist = "\n".join("• %s %s → %s" % (r["game"], fmt(r["bet"]), fmt(r["payout"])) for r in last) or "—"
            return say("👤 %s (<code>%s</code>)%s\n💰 %s AC · ⭐ niv. %s · 🎮 %s parties\n💸 misé %s · 🏆 gagné %s\n%s" % (
                mention(target), target["id"], " ⛔" if target["banned"] else "", fmt(target["balance"]),
                target["level"], target["games_played"], fmt(target["total_wagered"]), fmt(target["total_won"]), hist))
        if cmd == "setdaily":
            base, step = (_pint(tokens[0]) if tokens else None), (_pint(tokens[1]) if len(tokens) > 1 else None)
            if not base or not step:
                return say("Usage : <code>/setdaily 1000 250</code> (base, pas par jour de série)")
            db_set_setting(conn, "daily_base", base)
            db_set_setting(conn, "daily_step", step)
            db_admin_log(conn, aid, "setdaily", None, "%s %s" % (base, step))
            return say("✅ Bonus quotidien : %s AC + %s AC par jour de série." % (fmt(base), fmt(step)))
        if cmd == "setstart":
            v = _pint(tokens[0]) if tokens else None
            if not v:
                return say("Usage : <code>/setstart 5000</code>")
            db_set_setting(conn, "start_balance", v)
            db_admin_log(conn, aid, "setstart", None, str(v))
            return say("✅ Capital de départ : %s AC (nouveaux joueurs)." % fmt(v))
        if cmd == "setgame":
            if len(tokens) != 3 or tokens[0] not in GAMES or not _pint(tokens[1]) or not _pint(tokens[2]):
                return say("Usage : <code>/setgame slots 10 50000</code>\nJeux : %s" % " ".join(GAMES))
            db_set_game_cfg(conn, tokens[0], min=_pint(tokens[1]), max=_pint(tokens[2]))
            db_admin_log(conn, aid, "setgame", None, " ".join(tokens))
            return say("✅ %s : mise %s à %s AC." % (tokens[0], fmt(_pint(tokens[1])), fmt(_pint(tokens[2]))))
        if cmd == "setjackpot":
            v = _pint(tokens[0]) if tokens else None
            if not v:
                return say("Usage : <code>/setjackpot 50000</code>")
            conn.execute("UPDATE jackpot SET amount=%s WHERE id=1", (v,))
            db_admin_log(conn, aid, "setjackpot", None, str(v))
            return say("✅ Jackpot fixé à %s AC." % fmt(v))
    say(ADMIN_HELP)


def _logs_text():
    with db_tx() as conn:
        rows = conn.execute("SELECT * FROM admin_log ORDER BY id DESC LIMIT 15").fetchall()
    lines = ["🧾 <b>JOURNAL ADMIN</b>\n%s" % LINE]
    for r in rows:
        lines.append("%s · %s · cible %s · %s" % (r["created_at"].strftime("%d/%m %H:%M"), r["action"],
                                                 r["target_id"] or "—", escape(r["detail"] or "")))
    return "\n".join(lines) if rows else lines[0] + "\nAucune action."


def admin_callback(ctx, data):
    ctx["ack"]()
    chat, mid = ctx["chat_id"], ctx["msg_id"]
    parts = data.split(":")
    act = parts[1]
    with db_tx() as conn:
        if act == "panel":
            return tg_edit(chat, mid, "🛠 <b>PANNEAU ADMIN</b>\n%s\n%s" % (LINE, _stats(conn)), admin_panel_kb())
        if act == "stats":
            return tg_edit(chat, mid, _stats(conn), kb([btn("🔄 Actualiser", "a:stats"), btn("⬅️", "a:panel")]))
        if act == "players":
            rows = conn.execute("SELECT id, first_name, balance, banned FROM users ORDER BY balance DESC LIMIT 15").fetchall()
            txt = "👥 <b>JOUEURS (top 15)</b>\n%s\n" % LINE + "\n".join(
                "%s<b>%s</b> · %s AC · <code>%s</code>" % ("⛔ " if r["banned"] else "", escape(r["first_name"]), fmt(r["balance"]), r["id"])
                for r in rows)
            return tg_edit(chat, mid, txt, kb([btn("⬅️", "a:panel")]))
        if act == "games":
            return tg_edit(chat, mid, "🎮 <b>JEUX</b> (touche pour activer/désactiver)", _games_kb(conn))
        if act == "tg" and parts[2] in GAMES:
            cfg = db_game_cfg(conn, parts[2])
            db_set_game_cfg(conn, parts[2], enabled=not cfg["enabled"])
            db_admin_log(conn, ctx["user"]["id"], "toggle_game", None, "%s -> %s" % (parts[2], not cfg["enabled"]))
            return tg_edit(chat, mid, "🎮 <b>JEUX</b> (touche pour activer/désactiver)", _games_kb(conn))
        if act == "refund":
            ids = conn.execute("SELECT id FROM rounds WHERE status='open' AND game <> 'blackjack' "
                               "AND created_at < now() - interval '5 minutes'").fetchall()
            n = sum(1 for r in ids if refund(conn, r["id"], "admin_refund"))
            db_admin_log(conn, ctx["user"]["id"], "refund_stuck", None, str(n))
            return tg_edit(chat, mid, "🧹 %s partie(s) bloquée(s) remboursée(s)." % n, kb([btn("⬅️", "a:panel")]))
    if act == "logs":
        return tg_edit(chat, mid, _logs_text(), kb([btn("⬅️", "a:panel")]))
    if act == "help":
        return tg_edit(chat, mid, ADMIN_HELP, kb([btn("⬅️", "a:panel")]))


COMMANDS = {
    "start": "welcome", "help": "menu", "aide": "menu", "menu": "menu",
    "jeux": "games", "games": "games", "solde": "profile", "profil": "profile", "profile": "profile",
    "daily": "daily", "bonus": "daily", "top": "top", "classement": "top",
    "historique": "history", "jackpot": "jackpot", "tuto": "tuto", "tutoriel": "tuto",
}
GAME_CMDS = {"slots": "slots", "slot": "slots", "roulette": "roulette", "blackjack": "blackjack", "bj": "blackjack",
             "de": "dice", "dé": "dice", "des": "dice", "dice": "dice", "pf": "coinflip", "coinflip": "coinflip",
             "pile": "coinflip"}
ADMIN_CMDS = {"admin", "give", "take", "ban", "unban", "user", "setdaily", "setstart", "setgame", "setjackpot", "logs"}
RULE_ALIAS = {"slot": "slots", "bj": "blackjack", "de": "dice", "dé": "dice", "des": "dice", "pf": "coinflip",
              "pile": "coinflip", "pileouface": "coinflip", "dés": "dice"}
ALL_CMDS = list(COMMANDS) + list(GAME_CMDS) + ["regles"]


def gate(chat, user):
    """'ok' (groupe autorisé) | 'admin' (admin hors groupe) | 'setup' (pas de groupe configuré) | 'deny'."""
    if ALLOWED_CHAT_ID is None:
        return "setup" if user["id"] == ADMIN_ID else "ignore"
    if chat["id"] == ALLOWED_CHAT_ID:
        return "ok"
    if user["id"] == ADMIN_ID:
        return "admin"
    return "deny"


def _first_time(update_id):
    with db_tx() as conn:
        row = conn.execute("INSERT INTO processed_updates (update_id) VALUES (%s) ON CONFLICT DO NOTHING "
                           "RETURNING update_id", (update_id,)).fetchone()
        if random.random() < 0.02:
            conn.execute("DELETE FROM processed_updates WHERE created_at < now() - interval '3 days'")
    return row is not None


def process_update(update):
    if "update_id" not in update:
        return
    if not _first_time(update["update_id"]):
        return
    if "my_chat_member" in update:
        return on_membership(update["my_chat_member"])
    if "callback_query" in update:
        return on_callback(update["callback_query"])
    if "message" in update:
        return on_message(update["message"])


def on_membership(ev):
    chat, who = ev["chat"], ev["from"]
    joined = ev["new_chat_member"]["status"] in ("member", "administrator")
    if not joined or chat["type"] == "private" or ALLOWED_CHAT_ID is None:
        return
    if chat["id"] != ALLOWED_CHAT_ID and who["id"] != ADMIN_ID:
        _leave(chat["id"])


def _leave(chat_id):
    try:
        tg_call("leaveChat", chat_id=chat_id)
    except TelegramError:
        pass


def on_message(msg):
    user, chat = msg.get("from"), msg["chat"]
    text = (msg.get("text") or "").strip()
    if not user or user.get("is_bot") or not text.startswith("/"):
        return
    word, _, args = text.partition(" ")
    cmd = word[1:]
    if "@" in cmd:
        cmd, _, target = cmd.partition("@")
        if target.lower() != tg_bot_username():
            return
    cmd, args = cmd.lower(), args.strip()
    status = gate(chat, user)
    ctx = {"chat_id": chat["id"], "user": user, "reply_to": msg["message_id"]}

    if status == "ignore":
        return
    if cmd == "id" and user["id"] == ADMIN_ID:
        return tg_send(chat["id"], "🆔 <b>Identifiants</b>\nGroupe/chat : <code>%s</code>\nToi : <code>%s</code>" % (
            chat["id"], user["id"]), reply_to=msg["message_id"])
    if status == "setup":
        return
    if status == "deny":
        if chat["type"] in ("group", "supergroup"):
            _leave(chat["id"])
        elif chat["type"] == "private":
            tg_send(chat["id"], "🔒 <b>AURUM CASINO</b> est un club privé.\nCe bot n'est pas disponible ici.")
        return
    if cmd in ADMIN_CMDS:
        if user["id"] == ADMIN_ID:
            admin_command(ctx, cmd, args, msg)
        return
    if status == "admin":     # l'admin hors du groupe n'a accès qu'aux outils admin
        return
    dispatch(ctx, cmd, args)


def dispatch(ctx, cmd, args):
    if cmd in GAME_CMDS:
        game = GAME_CMDS[cmd]
        return play_start(ctx, game, args.split()[0]) if args else bet_menu(ctx, game)
    if cmd == "regles" or cmd == "règles":
        key = args.lower().replace(" ", "")
        return acc_rules(ctx, RULE_ALIAS.get(key, key))
    name = COMMANDS.get(cmd)
    if name:
        return globals()["acc_" + name](ctx)
    close = difflib.get_close_matches(cmd, ALL_CMDS, n=1, cutoff=0.6)
    if close:
        tg_send(ctx["chat_id"], "🤔 Commande inconnue. Tu voulais dire <code>/%s</code> ?" % close[0],
                reply_to=ctx["reply_to"])


def on_callback(cb):
    msg = cb.get("message")
    user = cb["from"]
    if not msg or user.get("is_bot"):
        return
    chat = msg["chat"]
    state = {"done": False}

    def ack(text=None, alert=False):
        if not state["done"]:
            state["done"] = True
            tg_answer(cb["id"], text, alert)

    status = gate(chat, user)
    data = cb.get("data") or ""
    ctx = {"chat_id": chat["id"], "user": user, "msg_id": msg["message_id"], "reply_to": msg["message_id"],
           "cb_id": cb["id"], "ack": ack}
    try:
        if data.startswith("a:") and status in ("ok", "admin"):
            if user["id"] != ADMIN_ID:
                return ack("⛔ Réservé à l'administrateur.", True)
            return admin_callback(ctx, data)
        if status != "ok":
            return ack("🔒 Club privé.", True)
        route(ctx, data)
    finally:
        ack()


def _owner_ok(ctx, uid):
    if int(uid) != ctx["user"]["id"]:
        ctx["ack"]("🎩 Ce n'est pas ta partie ! Lance la tienne avec /jeux", False)
        return False
    return True


def route(ctx, data):
    p = data.split(":")
    k = p[0]
    ctx["edit_msg"] = ctx["msg_id"]
    if k == "m":
        ctx["edit_msg"] = None
        page = p[1]
        if page == "main":
            return acc_menu(ctx)
        if page == "games":
            return acc_games(ctx)
        if page == "daily":
            return acc_daily(ctx)
        if page == "profile":
            return acc_profile(ctx)
        if page == "hist":
            return acc_history(ctx)
        if page == "jackpot":
            return acc_jackpot(ctx)
        if page == "top":
            return acc_top(ctx, p[2] if len(p) > 2 else "fortune")
        if page == "rules":
            return acc_rules(ctx)
        if page == "rule":
            return acc_rules(ctx, p[2])
        if page == "tuto":
            return acc_tuto(ctx, int(p[2]) if len(p) > 2 else 1)
        return
    if k == "bj":
        return bj_action(ctx, int(p[1]), p[2], int(p[3]))
    if k in ("p", "g", "r", "cf", "dc", "rl", "rn"):
        uid = p[2] if k in ("p", "g", "r") else p[1]
        if not _owner_ok(ctx, uid):
            return
    if k == "p":
        return bet_menu(ctx, p[1])
    if k in ("g", "r"):
        if k == "r":                      # "Rejouer" depuis un résultat : nouveau message
            tg_strip_kb(ctx["chat_id"], ctx["msg_id"])
            ctx["edit_msg"] = None
        bet = p[3] if p[3] == "all" else int(p[3])
        return play_start(ctx, p[1], bet)
    if k == "cf":
        return play_coinflip(ctx, int(p[2]), p[3])
    if k == "dc":
        return play_dice(ctx, int(p[2]), p[3])
    if k == "rn":
        return roulette_numbers(ctx, int(p[2]))
    if k == "rl":
        return play_roulette(ctx, int(p[2]), p[3])


class handler(BaseHTTPRequestHandler):
    """Point d'entrée Vercel : Telegram envoie ici chaque message du groupe (webhook)."""

    def _reply(self, code, text="ok"):
        self.send_response(code)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.end_headers()
        self.wfile.write(text.encode())

    def do_GET(self):
        self._reply(200, "AURUM CASINO est en ligne 👑")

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
        # 2) Traite la mise à jour. On répond toujours 200 pour éviter que Telegram renvoie en boucle.
        try:
            process_update(update)
        except Exception:
            traceback.print_exc()
        self._reply(200)
