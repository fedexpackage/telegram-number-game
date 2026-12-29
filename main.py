import os
import sys
sys.stdout.reconfigure(line_buffering=True)

import json
import hmac
import hashlib
import threading
import asyncio
import secrets
import re
import time
import logging
import urllib.request
import urllib.parse
import urllib.error
from datetime import datetime, timezone
from urllib.parse import parse_qsl

from flask import Flask, request, jsonify, send_file
from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup, WebAppInfo
from telegram.ext import (
    Application,
    CommandHandler,
    ContextTypes,
    ConversationHandler,
    MessageHandler,
    filters,
)

from i18n import t, get_user_lang, DEFAULT_LANG, SUPPORTED_LANGS

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s %(message)s",
)
logger = logging.getLogger(__name__)

BOT_TOKEN = os.environ["BOT_TOKEN"]
GOOGLE_SCRIPT_URL = os.environ["GOOGLE_SCRIPT_URL"]
ADMIN_CHAT_ID = os.environ["ADMIN_CHAT_ID"]
PORT = int(os.environ.get("PORT", "10000"))
GAME_URL = os.environ.get("GAME_URL", "")
BOT_USERNAME = os.environ.get("BOT_USERNAME", "Fedexpackage_bot")
WEBAPP_ORIGIN = os.environ.get("WEBAPP_ORIGIN", "*")

ADMIN_IDS_STR = os.environ.get("ADMIN_IDS", "")
ADMIN_IDS = [x.strip() for x in ADMIN_IDS_STR.split(",") if x.strip()]

app = Flask(__name__)

CLAIM_NOM = 1
CLAIM_TELEPHONE = 2
CLAIM_EMAIL = 3

GAMES = {}
GAMES_LOCK = threading.Lock()
COMPLETED_GAMES = {}
COMPLETED_TTL = int(os.environ.get("COMPLETED_TTL", "86400"))
CLAIM_INTENT_LAST = {}
CLAIM_INTENT_COOLDOWN = 60

# Regex validations
NOM_RE = re.compile(r"[A-Za-zÀ-ÿ][A-Za-zÀ-ÿ' -]{1,79}")
EMAIL_RE = re.compile(r"[^@\s]+@[^@\s]+\.[^@\s]+")


def notify_admin(message: str) -> None:
    try:
        url = f"https://api.telegram.org/bot{BOT_TOKEN}/sendMessage"
        data = urllib.parse.urlencode({
            "chat_id": ADMIN_CHAT_ID,
            "text": message,
        }).encode("utf-8")
        req = urllib.request.Request(url, data=data, method="POST")
        with urllib.request.urlopen(req, timeout=20) as r:
            logger.info("Admin notifié: %s", r.read().decode()[:100])
    except Exception as e:
        logger.error("Erreur notification admin: %r", e)


def send_telegram_message(chat_id, text, button_text=None, button_url=None) -> None:
    try:
        url = f"https://api.telegram.org/bot{BOT_TOKEN}/sendMessage"
        payload = {"chat_id": chat_id, "text": text}
        if button_text and button_url:
            payload["reply_markup"] = json.dumps({
                "inline_keyboard": [[{"text": button_text, "url": button_url}]]
            })
        data = urllib.parse.urlencode(payload).encode("utf-8")
        req = urllib.request.Request(url, data=data, method="POST")
        with urllib.request.urlopen(req, timeout=20) as r:
            logger.info("Message envoyé à %s: %s", chat_id, r.read().decode()[:100])
    except Exception as e:
        logger.error("Erreur send_telegram_message: %r", e)


def notify_admin_async(message: str) -> None:
    threading.Thread(target=notify_admin, args=(message,), daemon=True).start()


def send_telegram_message_async(chat_id, text, button_text=None, button_url=None) -> None:
    threading.Thread(
        target=send_telegram_message,
        args=(chat_id, text, button_text, button_url),
        daemon=True,
    ).start()


def send_to_google(data: dict) -> dict:
    """POST vers Apps Script avec 1 retry en cas d'erreur transitoire."""
    action = data.get("action")
    logger.info("GOOGLE ENVOI: action=%s", action)
    for attempt in range(2):
        try:
            payload = json.dumps(data).encode("utf-8")
            req = urllib.request.Request(
                GOOGLE_SCRIPT_URL,
                data=payload,
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=15) as r:
                result = r.read().decode("utf-8")
                logger.info("GOOGLE REPONSE (%s): %s", action, result[:200])
                return json.loads(result)
        except urllib.error.HTTPError as e:
            logger.error("GOOGLE HTTP %d: %s", e.code, e.reason)
            if e.code >= 500 and attempt == 0:
                time.sleep(0.5)
                continue
            return {"success": False}
        except Exception as e:
            logger.error("GOOGLE EXC: %r", e)
            if attempt == 0:
                time.sleep(0.5)
                continue
            return {"success": False}
    return {"success": False}


# =========================================================
# BOT TELEGRAM
# =========================================================

async def start_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not update.message:
        return ConversationHandler.END

    lang = get_user_lang(update)
    context.user_data["lang"] = lang
    args = context.args or []

    if args and args[0].lower() == "claim":
        # NOUVEAU : vérifier l'éligibilité AVANT de demander les infos
        telegram_id = str(update.effective_user.id)
        info = send_to_google({"action": "get_player", "telegram_id": telegram_id})
        if not info.get("success", True):
            await update.message.reply_text(t("error_server", lang))
            return ConversationHandler.END
        if info.get("resultat") != "gagne":
            await update.message.reply_text(t("not_eligible", lang))
            return ConversationHandler.END
        if info.get("alreadyClaimed"):
            await update.message.reply_text(t("already_claimed", lang))
            return ConversationHandler.END

        context.user_data.clear()
        context.user_data["lang"] = lang
        await update.message.reply_text(t("claim_intro", lang))
        return CLAIM_NOM

    keyboard = [[
        InlineKeyboardButton(
            t("play_button", lang),
            web_app=WebAppInfo(url=f"{GAME_URL}?lang={lang}"),
        )
    ]]
    await update.message.reply_text(
        t("welcome", lang),
        reply_markup=InlineKeyboardMarkup(keyboard),
    )
    return ConversationHandler.END


async def claim_nom(update: Update, context: ContextTypes.DEFAULT_TYPE):
    lang = context.user_data.get("lang", DEFAULT_LANG)
    nom = update.message.text.strip()
    if not NOM_RE.fullmatch(nom):
        await update.message.reply_text(t("invalid_nom", lang))
        return CLAIM_NOM
    context.user_data["claim_nom"] = nom
    await update.message.reply_text(t("ask_tel", lang))
    return CLAIM_TELEPHONE


async def claim_telephone(update: Update, context: ContextTypes.DEFAULT_TYPE):
    lang = context.user_data.get("lang", DEFAULT_LANG)
    tel = update.message.text.strip()
    if not tel or len(tel) < 6:
        await update.message.reply_text(t("invalid_tel", lang))
        return CLAIM_TELEPHONE
    context.user_data["claim_tel"] = tel
    await update.message.reply_text(t("ask_email", lang))
    return CLAIM_EMAIL


async def claim_email(update: Update, context: ContextTypes.DEFAULT_TYPE):
    lang = context.user_data.get("lang", DEFAULT_LANG)
    email = update.message.text.strip()
    if not EMAIL_RE.fullmatch(email):
        await update.message.reply_text(t("invalid_email", lang))
        return CLAIM_EMAIL

    nom = context.user_data.get("claim_nom", "")
    tel = context.user_data.get("claim_tel", "")
    telegram_id = str(update.effective_user.id)

    response = send_to_google({
        "action": "claim",
        "telegram_id": telegram_id,
        "nom_complet": nom,
        "telephone": tel,
        "email": email,
    })

    # NOUVEAU : distinguer erreur serveur et "pas éligible"
    if not response.get("success", True):
        await update.message.reply_text(t("error_server", lang))
        return CLAIM_EMAIL  # redemander l'email, pas tout perdre

    if response.get("alreadyClaimed"):
        await update.message.reply_text(t("already_claimed", lang))
        context.user_data.clear()
        return ConversationHandler.END

    if not response.get("eligible"):
        await update.message.reply_text(t("not_eligible", lang))
        context.user_data.clear()
        return ConversationHandler.END

    notify_admin_async(
        "NOUVELLE RECLAMATION DE GAIN (FORMULAIRE COMPLETE)\n\n"
        f"Nom : {nom}\n"
        f"Telephone : {tel}\n"
        f"Email : {email}\n\n"
        f"Telegram ID : {telegram_id}\n\n"
        f"Resultat Google Sheets : {response.get('resultat', '')}"
    )

    await update.message.reply_text(t("claim_success", lang))
    context.user_data.clear()
    return ConversationHandler.END


async def cancel_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    lang = context.user_data.get("lang", DEFAULT_LANG)
    context.user_data.clear()
    if update.message:
        await update.message.reply_text(t("cancelled", lang))
    return ConversationHandler.END


async def _fallback_text(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Message reçu hors conversation (ex : timeout)."""
    lang = context.user_data.get("lang", DEFAULT_LANG)
    await update.message.reply_text(t("use_start", lang))
    return ConversationHandler.END


async def run_telegram_bot():
    telegram_app = Application.builder().token(BOT_TOKEN).build()

    claim_conversation = ConversationHandler(
        entry_points=[CommandHandler("start", start_command)],
        states={
            CLAIM_NOM: [MessageHandler(filters.TEXT & ~filters.COMMAND, claim_nom)],
            CLAIM_TELEPHONE: [MessageHandler(filters.TEXT & ~filters.COMMAND, claim_telephone)],
            CLAIM_EMAIL: [MessageHandler(filters.TEXT & ~filters.COMMAND, claim_email)],
        },
        fallbacks=[
            CommandHandler("cancel", cancel_command),
            MessageHandler(filters.TEXT, _fallback_text),
        ],
        conversation_timeout=600,
    )

    telegram_app.add_handler(claim_conversation)
    logger.info("Bot Telegram démarré.")
    await telegram_app.initialize()
    await telegram_app.start()
    await telegram_app.updater.start_polling()
    await asyncio.Event().wait()


def start_telegram_thread():
    asyncio.run(run_telegram_bot())


# =========================================================
# SÉCURITÉ
# =========================================================

def verify_telegram_data(init_data: str) -> bool:
    if not init_data:
        return False
    try:
        data = dict(parse_qsl(init_data, keep_blank_values=True))
        received_hash = data.pop("hash", None)
        if not received_hash:
            return False

        auth_date = int(data.get("auth_date", 0))
        age = time.time() - auth_date
        if age < 0:
            logger.warning("VERIFY: auth_date dans le futur")
            return False
        if age > 3600:
            logger.info("VERIFY: init_data expiré (%ds)", age)
            return False

        data_check_string = "\n".join(f"{k}={data[k]}" for k in sorted(data))
        secret_key = hmac.new(b"WebAppData", BOT_TOKEN.encode(), hashlib.sha256).digest()
        calculated = hmac.new(secret_key, data_check_string.encode(), hashlib.sha256).hexdigest()
        return hmac.compare_digest(calculated, received_hash)
    except Exception as e:
        logger.error("VERIFY erreur: %r", e)
        return False


def get_telegram_user_id(init_data: str):
    try:
        data = dict(parse_qsl(init_data, keep_blank_values=True))
        user = json.loads(data.get("user", "{}"))
        uid = user.get("id")
        return str(uid) if uid else None
    except Exception:
        return None


def get_telegram_lang(init_data: str) -> str:
    try:
        data = dict(parse_qsl(init_data, keep_blank_values=True))
        user = json.loads(data.get("user", "{}"))
        code = (user.get("language_code") or "en").lower()[:2]
        return code if code in SUPPORTED_LANGS else DEFAULT_LANG
    except Exception:
        return DEFAULT_LANG


# =========================================================
# CACHE / CLEANUP
# =========================================================

def _remember_completed(uid: str, resultat: str, winning: list, played: list) -> None:
    COMPLETED_GAMES[uid] = {
        "resultat": resultat,
        "winning": list(winning),
        "played": list(played),
        "ts": time.time(),
    }


def _get_completed(uid: str):
    entry = COMPLETED_GAMES.get(uid)
    if not entry:
        return None
    if time.time() - entry["ts"] > COMPLETED_TTL:
        COMPLETED_GAMES.pop(uid, None)
        return None
    return entry


def _cleanup_loop():
    while True:
        time.sleep(1800)
        now = time.time()
        with GAMES_LOCK:
            for k in list(GAMES):
                if now - GAMES[k].get("created_ts", now) > 3600:
                    GAMES.pop(k, None)
        for k in list(COMPLETED_GAMES):
            if now - COMPLETED_GAMES[k].get("ts", now) > COMPLETED_TTL:
                COMPLETED_GAMES.pop(k, None)
        for k in list(CLAIM_INTENT_LAST):
            if now - CLAIM_INTENT_LAST[k] > 3600:
                CLAIM_INTENT_LAST.pop(k, None)
        logger.info(
            "cleanup: GAMES=%d COMPLETED=%d CLAIM=%d",
            len(GAMES), len(COMPLETED_GAMES), len(CLAIM_INTENT_LAST),
        )


# =========================================================
# FLASK
# =========================================================

@app.after_request
def add_cors(response):
    if WEBAPP_ORIGIN == "*":
        response.headers["Access-Control-Allow-Origin"] = "*"
    else:
        req_origin = request.headers.get("Origin", "")
        if req_origin in WEBAPP_ORIGIN.split(","):
            response.headers["Access-Control-Allow-Origin"] = req_origin
    response.headers["Access-Control-Allow-Headers"] = "Content-Type"
    response.headers["Access-Control-Allow-Methods"] = "GET, POST, OPTIONS"
    return response


@app.route("/api/register", methods=["POST", "OPTIONS"])
def api_register():
    if request.method == "OPTIONS":
        return jsonify({"ok": True})

    try:
        body = request.get_json(silent=True) or {}
        init_data = body.get("initData", "")

        if not init_data:
            return jsonify({"ok": False, "message": "initData manquant"}), 403
        if not verify_telegram_data(init_data):
            return jsonify({"ok": False, "message": "Données Telegram invalides."}), 403

        telegram_id = get_telegram_user_id(init_data)
        lang = get_telegram_lang(init_data)

        nom = str(body.get("nom_complet", "")).strip()
        tel = str(body.get("telephone", "")).strip()
        adresse = str(body.get("adresse", "")).strip()
        email = str(body.get("email", "")).strip()

        if not NOM_RE.fullmatch(nom):
            return jsonify({"ok": False, "message": t("register_error_nom", lang)}), 400
        if not tel or len(tel) < 6:
            return jsonify({"ok": False, "message": t("register_error_tel", lang)}), 400
        if len(adresse) < 3:
            return jsonify({"ok": False, "message": t("register_error_adresse", lang)}), 400
        if not EMAIL_RE.fullmatch(email):
            return jsonify({"ok": False, "message": t("register_error_email", lang)}), 400

        response = send_to_google({
            "action": "register",
            "telegram_id": telegram_id,
            "nom_complet": nom,
            "telephone": tel,
            "adresse": adresse,
            "email": email,
            "lang": lang,
            "date": datetime.now(timezone.utc).isoformat(),
        })

        if not response.get("success", True):
            return jsonify({"ok": False, "message": t("error_server", lang)}), 502

        if response.get("alreadyRegistered"):
            return jsonify({
                "ok": False,
                "alreadyRegistered": True,
                "message": t("register_already", lang),
            }), 409

        return jsonify({"ok": True, "message": t("register_success", lang)}), 200

    except Exception as e:
        logger.exception("api/register")
        return jsonify({"ok": False, "message": "Erreur serveur"}), 500


@app.route("/api/start", methods=["POST", "OPTIONS"])
def api_start():
    if request.method == "OPTIONS":
        return jsonify({"ok": True})

    try:
        body = request.get_json(silent=True) or {}
        init_data = body.get("initData", "")

        if not init_data:
            return jsonify({"ok": False, "message": "initData manquant"}), 403
        if not verify_telegram_data(init_data):
            return jsonify({"ok": False, "message": "Données Telegram invalides."}), 403

        telegram_id = get_telegram_user_id(init_data)
        lang = get_telegram_lang(init_data)
        is_admin = telegram_id in ADMIN_IDS

        # ---- 1. Résultat déjà connu (cache) ----
        if not is_admin:
            completed = _get_completed(telegram_id)
            if completed:
                if completed["resultat"] == "gagne":
                    return jsonify({
                        "ok": True,
                        "alreadyWon": True,
                        "lang": lang,
                        "is_admin": is_admin,
                        "message": t("already_won_msg", lang),
                    }), 200
                else:
                    winning_1based = [c + 1 for c in completed["winning"]]
                    cases_str = ", ".join(str(c) for c in winning_1based)
                    return jsonify({
                        "ok": True,
                        "alreadyLost": True,
                        "winning": winning_1based,
                        "lang": lang,
                        "is_admin": is_admin,
                        "message": t("game_lost", lang, cases=cases_str),
                    }), 200

        # ---- 2. Reprise de partie en cours ----
        with GAMES_LOCK:
            existing = GAMES.get(telegram_id)
            if existing and existing["tries_left"] > 0:
                return jsonify({
                    "ok": True,
                    "resume": True,
                    "played": list(existing["played"]),
                    "tries_left": existing["tries_left"],
                    "lang": lang,
                    "is_admin": is_admin,
                    "choose_case": t("choose_case", lang),
                    "tries_left_text": t("tries_left", lang, n=existing["tries_left"]),
                }), 200

        # ---- 3. Non-admin : vérif Sheets ----
        if not is_admin:
            check = send_to_google({"action": "check", "telegram_id": telegram_id})

            if check.get("success") is False:
                return jsonify({"ok": False, "message": t("error_server", lang)}), 502

            if not check.get("registered"):
                return jsonify({
                    "ok": False,
                    "notRegistered": True,
                    "message": t("register_error_nom", lang),
                }), 403

            if check.get("alreadyPlayed"):
                resultat = check.get("resultat")
                if resultat == "gagne":
                    return jsonify({
                        "ok": True,
                        "alreadyWon": True,
                        "lang": lang,
                        "is_admin": is_admin,
                        "message": t("already_won_msg", lang),
                    }), 200
                if resultat == "perdu":
                    return jsonify({
                        "ok": True,
                        "alreadyLost": True,
                        "lang": lang,
                        "is_admin": is_admin,
                        "message": t("already_lost_msg", lang),
                    }), 200
                return jsonify({
                    "ok": False,
                    "message": t("already_played", lang),
                }), 409

        # ---- 4. Nouvelle partie ----
        winning = secrets.SystemRandom().sample(range(12), 4)
        with GAMES_LOCK:
            GAMES[telegram_id] = {
                "winning": winning,
                "tries_left": 3,
                "played": [],
                "is_admin": is_admin,
                "created_ts": time.time(),
                "date": datetime.now(timezone.utc).isoformat(),
            }

        return jsonify({
            "ok": True,
            "nb_cases": 12,
            "tries_left": 3,
            "lang": lang,
            "is_admin": is_admin,
            "choose_case": t("choose_case", lang),
            "tries_left_text": t("tries_left", lang, n=3),
        }), 200

    except Exception as e:
        logger.exception("api/start")
        return jsonify({"ok": False, "message": "Erreur serveur"}), 500


@app.route("/api/choose", methods=["POST", "OPTIONS"])
def api_choose():
    if request.method == "OPTIONS":
        return jsonify({"ok": True})

    try:
        body = request.get_json(silent=True) or {}
        init_data = body.get("initData", "")

        if not verify_telegram_data(init_data):
            return jsonify({"ok": False, "message": "Données Telegram invalides."}), 403

        telegram_id = get_telegram_user_id(init_data)
        lang = get_telegram_lang(init_data)

        try:
            case = int(body.get("case"))
            if not (0 <= case <= 11):
                raise ValueError
        except (TypeError, ValueError):
            return jsonify({"ok": False, "message": "Case invalide"}), 400

        # ---- Section critique sous verrou ----
        with GAMES_LOCK:
            partie = GAMES.get(telegram_id)
            if not partie:
                return jsonify({"ok": False, "message": "Aucune partie"}), 400
            if partie["tries_left"] <= 0:
                return jsonify({"ok": False, "message": "Plus d'essais"}), 400
            if case in partie["played"]:
                return jsonify({"ok": False, "message": "Case déjà jouée"}), 400

            partie["played"].append(case)
            partie["tries_left"] -= 1
            is_admin = partie.get("is_admin", False)
            won = case in partie["winning"]
            tries_left = partie["tries_left"]
            winning = list(partie["winning"])
            played = list(partie["played"])

            if won or tries_left == 0:
                GAMES.pop(telegram_id, None)

        # ---- Fin de la section critique ----
        if won:
            if not is_admin:
                _remember_completed(telegram_id, "gagne", winning, played)
                send_to_google({
                    "action": "result",
                    "telegram_id": telegram_id,
                    "resultat": "gagne",
                    "case_choisie": case,
                    "tentatives": played,
                    "lang": lang,
                    "date": datetime.now(timezone.utc).isoformat(),
                })
                notify_admin_async(
                    "NOUVEAU GAGNANT\n"
                    f"Telegram ID : {telegram_id}\n"
                    f"Case : {case + 1}\n"
                    f"Langue : {lang}"
                )
                claim_url = f"https://t.me/{BOT_USERNAME}?start=claim"
                send_telegram_message_async(
                    chat_id=telegram_id,
                    text="FÉLICITATIONS !\n\nVous avez gagné !\n\nCliquez ci-dessous pour réclamer votre lot.",
                    button_text="Réclamer mon lot",
                    button_url=claim_url,
                )
            return jsonify({
                "ok": True,
                "resultat": "gagne",
                "message": t("case_won", lang, n=case + 1),
            }), 200

        if tries_left == 0:
            if not is_admin:
                _remember_completed(telegram_id, "perdu", winning, played)
                send_to_google({
                    "action": "result",
                    "telegram_id": telegram_id,
                    "resultat": "perdu",
                    "tentatives": played,
                    "lang": lang,
                    "date": datetime.now(timezone.utc).isoformat(),
                })
            winning_1based = [c + 1 for c in winning]
            cases_str = ", ".join(str(c) for c in winning_1based)
            return jsonify({
                "ok": True,
                "resultat": "perdu",
                "winning": winning_1based,
                "message": t("game_lost", lang, cases=cases_str),
            }), 200

        return jsonify({
            "ok": True,
            "resultat": "en_cours",
            "tries_left": tries_left,
            "message": t("case_lost", lang, n=case + 1) + " " +
                       t("tries_left", lang, n=tries_left),
        }), 200

    except Exception as e:
        logger.exception("api/choose")
        return jsonify({"ok": False, "message": "Erreur serveur"}), 500


@app.route("/api/claim-intent", methods=["POST", "OPTIONS"])
def api_claim_intent():
    if request.method == "OPTIONS":
        return jsonify({"ok": True})

    try:
        body = request.get_json(silent=True) or {}
        init_data = body.get("initData", "")

        if not verify_telegram_data(init_data):
            return jsonify({"ok": False}), 403

        telegram_id = get_telegram_user_id(init_data)
        lang = get_telegram_lang(init_data)
        if not telegram_id:
            return jsonify({"ok": False}), 400

        # Anti-spam
        now = time.time()
        if now - CLAIM_INTENT_LAST.get(telegram_id, 0) < CLAIM_INTENT_COOLDOWN:
            return jsonify({"ok": False, "message": "Trop rapide"}), 429
        CLAIM_INTENT_LAST[telegram_id] = now

        # Vérification éligibilité
        info = send_to_google({"action": "get_player", "telegram_id": telegram_id})
        if info.get("success") is False:
            return jsonify({"ok": False}), 502
        if info.get("resultat") != "gagne":
            return jsonify({"ok": False, "message": t("not_eligible", lang)}), 403

        nom = info.get("nom_complet", "?")
        tel = info.get("telephone", "?")
        email = info.get("email", "?")

        notify_admin_async(
            "UN JOUEUR VEUT RÉCLAMER SON LOT\n\n"
            f"Nom : {nom}\n"
            f"Téléphone : {tel}\n"
            f"Email : {email}\n\n"
            f"Telegram ID : {telegram_id}\n\n"
            f"Il vient de cliquer sur Réclamer."
        )

        return jsonify({"ok": True}), 200

    except Exception as e:
        logger.exception("api/claim-intent")
        return jsonify({"ok": False}), 500


@app.route("/", methods=["GET"])
def home():
    return send_file("index.html")


@app.route("/health", methods=["GET"])
def health():
    return jsonify({"ok": True})


if __name__ == "__main__":
    logger.info("=" * 60)
    logger.info("FLASK DÉMARRE — Admins : %s", ADMIN_IDS)
    logger.info("Bot username : %s", BOT_USERNAME)
    logger.info("=" * 60)
    threading.Thread(target=start_telegram_thread, daemon=True).start()
    threading.Thread(target=_cleanup_loop, daemon=True).start()
    app.run(host="0.0.0.0", port=PORT, debug=False)
