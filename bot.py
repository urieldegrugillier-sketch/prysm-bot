#!/usr/bin/env python3
"""
Prysm Bot — Une passe puis arrêt, lancé par GitHub Actions.
Lit le brain Prysm, demande des signaux pour les slots libres,
gère les confirmations Telegram avec boutons inline.
VERSION LIGHT : n'écrit jamais dans le journal Prysm, ne lit pas le compte MT5.
"""

import asyncio
import copy
import json
import logging
import math
import os
import re
import subprocess
import unicodedata
import sys
from datetime import datetime, timedelta

import httpx
from playwright.async_api import Page, TimeoutError as PWTimeout, async_playwright

# ============================================================
# CONFIGURATION — aucune valeur par défaut contenant un identifiant
# ============================================================
PRYSM_EMAIL    = os.environ["PRYSM_EMAIL"]
PRYSM_PASSWORD = os.environ["PRYSM_PASSWORD"]
TELEGRAM_TOKEN = os.environ["TELEGRAM_TOKEN"]
TELEGRAM_CHAT  = os.environ["TELEGRAM_CHAT"]

BALANCE       = float((os.environ.get("BALANCE") or "50000"))
RISK_PCT      = float((os.environ.get("RISK_PCT") or "0.5"))
DRY_RUN       = os.environ.get("DRY_RUN", "0") == "1"
MODE_CLICS    = (os.environ.get("MODE") or "") == "clics"
RELAIS_URL    = (os.environ.get("RELAIS_URL") or "").rstrip("/")
RELAIS_SECRET = os.environ.get("RELAIS_SECRET") or ""
DUREE_ALERTE_MIN = 120   # une alerte sans réponse reste valable 2 h
# Pause après un NON ou une alerte expirée (pas de nouvelle demande / crédit sur ce slot), selon le type de trade :
PAUSE_PAR_LETTRE = {"A": 30, "B": 90, "C": 180}   # A = scalp/short-term/news, B = intraday/intra-swing, C = swing/position (minutes)
PAUSE_APRES_REFUS_MIN = 90   # valeur par défaut si la lettre est inconnue
MAX_AGE_SHORT = int((os.environ.get("MAX_AGE_SHORT") or "90"))    # minutes
MAX_AGE_MID   = int((os.environ.get("MAX_AGE_MID") or "360"))   # minutes
MAX_AGE_LONG  = int((os.environ.get("MAX_AGE_LONG") or "1440"))  # minutes

SITE_URL = "https://prysmintelligence.app/"

# ============================================================
# LOGGING
# ============================================================
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
    stream=sys.stdout,
)
log = logging.getLogger("prysm_bot")

# ============================================================
# CONSTANTES DES PRESETS
# ============================================================

# Nom interne → nom affiché dans Prysm
PRESET_DISPLAY = {
    "scalping":    "Short-Term",
    "news_scalp":  "News",
    "intraday":    "Intraday",
    "intra_swing": "Intra-Swing",
    "swing":       "Swing",
    "position":    "Position",
}

# Timeframe indicatif pour le message Telegram
PRESET_TF = {
    "scalping":    "H1",
    "news_scalp":  "H1",
    "intraday":    "H4",
    "intra_swing": "H4",
    "swing":       "D1",
    "position":    "W1",
}

# Âge max accepté par type de preset (minutes)
MAX_AGE_PAR_PRESET = {
    "scalping":    MAX_AGE_SHORT,
    "news_scalp":  MAX_AGE_SHORT,
    "intraday":    MAX_AGE_MID,
    "intra_swing": MAX_AGE_MID,
    "swing":       MAX_AGE_LONG,
    "position":    MAX_AGE_LONG,
}

# Ordre de préférence des presets par slot
PREFS_A = ["scalping", "news_scalp"]                # Short-Term > News
PREFS_B = ["intraday", "intra_swing"]               # Intraday > Intra-Swing
PREFS_C = ["swing", "position"]                     # Swing > Position

# Taille de contrat par actif
CONTRAT = {
    "XAU/USD": 100,  # 100 onces par lot
    "BTC/USD": 1,    # 1 BTC par lot
}

# Définition des 4 slots : (actif, lettre, préférences)
SLOTS_DEF = [
    ("XAU/USD", "A", PREFS_A),
    ("XAU/USD", "B", PREFS_B),
    ("XAU/USD", "C", PREFS_C),
    ("BTC/USD", "A", PREFS_A),
    ("BTC/USD", "B", PREFS_B),
    ("BTC/USD", "C", PREFS_C),
]


def cle_slot(actif: str, lettre: str) -> str:
    """Convertit ('XAU/USD', 'A') → 'XAU_A'."""
    return actif.split("/")[0] + "_" + lettre


# ============================================================
# ÉTAT PERSISTANT (state.json)
# ============================================================

SLOT_VIDE = {
    "etat":          "LIBRE",   # LIBRE | ALERTÉ | OUVERT
    "preset":        None,
    "signal_id":     None,
    "direction":     None,
    "entry":         None,
    "tp":            None,
    "sl":            None,
    "lot":           None,
    "heure":         None,
    "heure_ouverture": None,
    "pe_signal":     None,      # PE d'origine du signal quand tu corriges le PE réellement rempli (/pe)
    "message_id":    None,
    "signaux_connus": [],       # IDs déjà envoyés — ne jamais ré-alerter
}

ETAT_DEFAUT = {
    "telegram_offset": 0,
    "slots": {
        "XAU_A": copy.deepcopy(SLOT_VIDE),
        "XAU_B": copy.deepcopy(SLOT_VIDE),
        "XAU_C": copy.deepcopy(SLOT_VIDE),
        "BTC_A": copy.deepcopy(SLOT_VIDE),
        "BTC_B": copy.deepcopy(SLOT_VIDE),
        "BTC_C": copy.deepcopy(SLOT_VIDE),
    },
}


def charger_etat() -> dict:
    """Charge state.json (copié par le workflow depuis la branche 'state')."""
    if os.path.exists("state.json"):
        try:
            with open("state.json", "r", encoding="utf-8") as f:
                data = json.load(f)
            # Compléter les clés manquantes sans écraser l'existant
            data.setdefault("telegram_offset", 0)
            data.setdefault("slots", {})
            for cle in ETAT_DEFAUT["slots"]:
                data["slots"].setdefault(cle, copy.deepcopy(SLOT_VIDE))
                for k, v in SLOT_VIDE.items():
                    data["slots"][cle].setdefault(k, copy.deepcopy(v))
            log.info("📂 État chargé depuis state.json")
            return data
        except Exception as e:
            log.warning(f"⚠️ Erreur lecture state.json : {e} — état vierge utilisé")
    else:
        log.info("📂 Aucun state.json — état vierge")
    return copy.deepcopy(ETAT_DEFAUT)


def sauvegarder_etat(etat: dict) -> None:
    """Écrit state.json (le workflow le committera sur la branche 'state')."""
    with open("state.json", "w", encoding="utf-8") as f:
        json.dump(etat, f, indent=2, ensure_ascii=False)
    log.info("💾 État sauvegardé dans state.json")


# noms intuitifs -> nom interne (les anciens noms marchent toujours)
ALIAS_COMMANDES = {
    "/pris": "/ouvrir", "/ouvert": "/ouvrir", "/entre": "/ouvrir",
    "/sortie": "/liberer", "/ferme": "/liberer", "/fermer": "/liberer", "/cloture": "/liberer", "/close": "/liberer",
    "/entree": "/pe", "/prix": "/pe", "/fill": "/pe",
    "/trade": "/info", "/detail": "/info", "/details": "/info",
    "/trades": "/etat", "/slots": "/etat", "/statut": "/etat", "/status": "/etat",
    "/pauses": "/reprendre", "/reprise": "/reprendre",
}

# menu affiché par Telegram quand on tape « / » (noms en minuscules sans accents)
MENU_TELEGRAM = [
    ("etat", "Voir mes 6 slots et les pauses"),
    ("trade", "Détails d'un trade (choisis le slot)"),
    ("entree", "Mon vrai prix d'entrée après un OUI (choisis le slot, puis envoie le prix)"),
    ("sortie", "J'ai fermé sur MT5 (choisis le slot, puis envoie le prix de sortie)"),
    ("pris", "J'ai pris un trade hors alerte : /pris XAU_A SELL 0.04 PE SL TP"),
    ("reprendre", "Annuler toutes les pauses"),
    ("test", "Envoyer 2 alertes d'exemple"),
    ("aide", "Liste des commandes"),
]

AIDE_COMMANDES = (
    "Que veux-tu faire ?\n"
    "\n"
    "👀 Voir mes trades : /etat\n"
    "🔎 Détails d'un trade : /trade (ou /trade XAU_A)\n"
    "ℹ️ /entree, /sortie et /trade tout seuls : le bot te propose les slots en boutons\n"
    "\n"
    "✅ J'ai dit OUI mais mon prix d'entrée est différent :\n"
    "   /entree XAU_A 3636.05\n"
    "   (refusé si hors SL-TP ou à plus de 1 % du signal ; ajoute « force » pour imposer)\n"
    "   ⚡ Plus rapide : réponds au message du signal avec /entree 3636.05 (pas besoin du slot)\n"
    "\n"
    "🔒 J'ai fermé un trade sur MT5 :\n"
    "   /sortie XAU_A 3599.5 (avec le prix de sortie, le journal Prysm est mis à jour)\n"
    "   /sortie XAU_A (sans prix : libère juste le slot)\n"
    "\n"
    "➕ J'ai pris un trade qui ne vient pas d'une alerte :\n"
    "   /pris XAU_A SELL 0.04 3632.91 3702 3565\n"
    "\n"
    "⏸️ Annuler les pauses : /reprendre\n"
    "🧪 Alertes d'exemple : /test\n"
    "\n"
    "Slots : XAU_A/B/C (gold), BTC_A/B/C (bitcoin)\n"
    "Les anciens noms marchent aussi : /ouvrir, /liberer, /pe, /info"
)


def mettre_en_pause(etat: dict, cle: str) -> None:
    """Évite de redemander (et de consommer) un signal sur ce slot juste après un refus / une expiration."""
    minutes = PAUSE_PAR_LETTRE.get(cle.split("_")[-1], PAUSE_APRES_REFUS_MIN)
    etat.setdefault("pauses", {})[cle] = (datetime.utcnow() + timedelta(minutes=minutes)).isoformat()


def minutes_restantes(etat: dict, cle: str) -> str:
    """Temps de pause restant, ex. '25 min' ou '1 h 05'."""
    try:
        reste = datetime.fromisoformat(etat["pauses"][cle]) - datetime.utcnow()
        m = max(1, int(reste.total_seconds() // 60) + 1)
    except Exception:
        return "?"
    return f"{m // 60} h {m % 60:02d}" if m >= 60 else f"{m} min"


def en_pause(etat: dict, cle: str) -> bool:
    try:
        return datetime.utcnow() < datetime.fromisoformat((etat.get("pauses") or {}).get(cle))
    except Exception:
        return False


def liberer_slot(slot: dict, garder_alerte: bool = False) -> None:
    """Remet un slot à LIBRE en conservant signaux_connus.
    Si garder_alerte=True, mémorise l'alerte abandonnée (par message_id) pour accepter un OUI tardif."""
    connus = slot.get("signaux_connus", [])
    anciennes = slot.get("anciennes_alertes") or {}
    if garder_alerte and slot.get("message_id"):
        anciennes[str(slot["message_id"])] = {k: slot.get(k) for k in
            ("preset", "signal_id", "direction", "entry", "tp", "sl", "lot", "heure", "message_id")}
        for k in list(anciennes)[:-10]:
            anciennes.pop(k, None)
    slot.update(copy.deepcopy(SLOT_VIDE))
    slot["signaux_connus"] = connus
    slot["anciennes_alertes"] = anciennes
    slot["derniere_alerte"] = None


def nom_lisible_slot(cle: str, slot: dict) -> str:
    """Construit 'XAU A (Short-Term, SELL)' à partir de la clé et du slot."""
    actif_court = cle.split("_")[0]
    lettre      = cle.split("_")[1]
    preset_nom  = PRESET_DISPLAY.get(slot.get("preset", ""), slot.get("preset", ""))
    direction   = slot.get("direction", "")
    return f"{actif_court} {lettre} ({preset_nom}, {direction})"


# ============================================================
# TELEGRAM — API helpers
# ============================================================

async def tg_get(methode: str, params: dict | None = None) -> dict:
    """Appel API Telegram en GET."""
    url = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/{methode}"
    async with httpx.AsyncClient(timeout=15) as client:
        resp = await client.get(url, params=params or {})
        resp.raise_for_status()
        return resp.json()


async def tg_post(methode: str, payload: dict) -> dict:
    """Appel API Telegram en POST."""
    url = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/{methode}"
    async with httpx.AsyncClient(timeout=15) as client:
        resp = await client.post(url, json=payload)
        resp.raise_for_status()
        return resp.json()


# ============================================================
# TELEGRAM — traitement des updates
# ============================================================

def clavier_fermeture(cle: str) -> dict:
    """Boutons sous un message de fermeture auto (TP/SL détecté) : Annuler + reprendre sans attendre."""
    return {"inline_keyboard": [[
        {"text": "Annuler", "callback_data": f"annule_auto:{cle}"},
        {"text": "⏩ Pas d'attente", "callback_data": f"pause0:{cle}"}]]}


async def _maj_bouton_ferme(chat_id, msg_id, cle: str) -> None:
    """Remplace OUI/NON par le bouton 🔒 Fermé."""
    try:
        await tg_post("editMessageReplyMarkup", {
            "chat_id": chat_id, "message_id": msg_id,
            "reply_markup": {"inline_keyboard": [[
                {"text": "🔒 Fermé", "callback_data": f"ferme:{cle}"}]]},
        })
    except Exception as e:
        log.warning(f"⚠️ Impossible de modifier le message : {e}")


async def maj_menu_telegram(etat: dict) -> None:
    """Enregistre le menu des commandes (tapé « / » dans Telegram) quand il change."""
    signature = json.dumps(MENU_TELEGRAM, ensure_ascii=False)
    if etat.get("menu_commandes") == signature:
        return
    try:
        await tg_post("setMyCommands", {"commands": [{"command": c, "description": d[:256]} for c, d in MENU_TELEGRAM]})
        etat["menu_commandes"] = signature
        log.info("📋 Menu des commandes Telegram mis à jour")
    except Exception as e:
        log.warning(f"⚠️ Menu Telegram non mis à jour : {e}")


def cle_depuis_message(etat: dict, message_id) -> str | None:
    """Retrouve le slot lié à un message Telegram du bot (alerte du signal), pour « répondre » à ce message."""
    if not message_id:
        return None
    for cle, sl in etat.get("slots", {}).items():
        if sl.get("message_id") == message_id:
            return cle
    for cle, sl in etat.get("slots", {}).items():
        if str(message_id) in (sl.get("anciennes_alertes") or {}):
            return cle
    return None


async def traiter_updates_telegram(etat: dict) -> None:
    """
    Récupère les callback_query Telegram et met à jour l'état des slots.
    Gère : oui / non / ferme / confirme / annule.
    """
    offset = etat.get("telegram_offset", 0)
    ack_relais: int | None = None

    if RELAIS_URL:
        # Les updates arrivent via le relais Cloudflare (webhook Telegram) — getUpdates est alors inutilisable
        try:
            async with httpx.AsyncClient(timeout=15) as client:
                r = await client.get(f"{RELAIS_URL}/updates",
                                     headers={"Authorization": f"Bearer {RELAIS_SECRET}"})
                r.raise_for_status()
                res = {"result": r.json()}
        except Exception as e:
            log.error(f"❌ Erreur lecture relais : {e}")
            return
    else:
        try:
            res = await tg_get("getUpdates", {
                "offset": offset,
                "timeout": 0,
                "allowed_updates": json.dumps(["callback_query", "message"]),
            })
        except Exception as e:
            log.error(f"❌ Erreur getUpdates Telegram : {e}")
            return

    updates = res.get("result", [])
    if RELAIS_URL and updates:
        ack_relais = max(u["update_id"] for u in updates)
    if not updates and RELAIS_URL:
        log.info("📭 Aucun update (relais)")
        return
    if not updates:
        log.info("📭 Aucun update Telegram")
        try:
            info = (await tg_get("getWebhookInfo")).get("result", {})
            log.info(
                f"   ℹ️ Webhook='{info.get('url', '')}' | en attente={info.get('pending_update_count')} "
                f"| allowed={info.get('allowed_updates')} | dernière erreur={info.get('last_error_message')}"
            )
        except Exception as e:
            log.warning(f"   ⚠️ getWebhookInfo impossible : {e}")
        return

    log.info(f"📬 {len(updates)} update(s) Telegram reçu(s)")

    # Un message contenant plusieurs commandes (une par ligne) est éclaté en autant de commandes
    eclates = []
    for u in updates:
        m = u.get("message") or {}
        lignes = [l.strip() for l in (m.get("text") or "").splitlines() if l.strip().startswith("/")]
        if len(lignes) > 1:
            eclates.extend({**u, "message": {**m, "text": l}} for l in lignes)
        else:
            eclates.append(u)
    updates = eclates

    # --- Saisie guidée : « /entree » seul -> boutons des slots -> prix tapé ensuite ---
    def _norm_cmd(mot: str) -> str:
        c0 = "".join(c for c in unicodedata.normalize("NFD", mot.lower().split("@")[0]) if unicodedata.category(c) != "Mn")
        return ALIAS_COMMANDES.get(c0, c0)

    NOMS_CMD = {"/pe": "prix d'entrée réel", "/liberer": "sortie", "/info": "détails"}
    guides = []
    for u in updates:
        uid = u["update_id"]
        cbq = u.get("callback_query")
        m = u.get("message") or {}
        txt = (m.get("text") or "").strip()
        if cbq and (cbq.get("data") or "").startswith("cmd:"):
            _, c, cle = cbq["data"].split(":", 2)
            try:
                await tg_post("answerCallbackQuery", {"callback_query_id": cbq["id"]})
            except Exception:
                pass
            if c == "annuler":
                etat.pop("saisie_attendue", None)
                mm = cbq.get("message") or {}
                try:
                    await tg_post("editMessageText", {"chat_id": mm.get("chat", {}).get("id", TELEGRAM_CHAT),
                                                      "message_id": mm.get("message_id"), "text": "Annulé."})
                except Exception:
                    pass
                etat["telegram_offset"] = uid + 1
                continue
            if c in ("/pe", "/liberer"):
                etat["saisie_attendue"] = {"cmd": c, "cle": cle, "t": datetime.utcnow().isoformat()}
                invite = (f"{cle} : envoie le prix d'entrée réel (ex : 3636.05)" if c == "/pe"
                          else f"{cle} : envoie le prix de sortie (ex : 3599.5), ou « sans » pour libérer sans prix")
                try:
                    await tg_post("sendMessage", {"chat_id": TELEGRAM_CHAT, "text": invite,
                                                  "reply_markup": {"inline_keyboard": [[{"text": "❌ Annuler", "callback_data": "cmd:annuler:-"}]]}})
                except Exception:
                    pass
                etat["telegram_offset"] = uid + 1
                continue
            guides.append({"update_id": uid, "message": {"chat": {"id": TELEGRAM_CHAT}, "text": f"{c} {cle}"}})
            continue
        if cbq or str(m.get("chat", {}).get("id")) != str(TELEGRAM_CHAT) or not txt:
            guides.append(u)
            continue
        # --- Réponse à un message du bot : « /pe 3708.26 » (ou /entree, /sortie, /trade) sans taper le slot ---
        rep_to = m.get("reply_to_message") or {}
        if rep_to and txt.startswith("/"):
            mots = txt.split()
            c = _norm_cmd(mots[0])
            reste = mots[1:]
            est_prix = len(reste) == 1 and re.fullmatch(r"\d+(?:[.,]\d+)?", reste[0]) is not None
            if c == "/ouvrir" and est_prix:
                c = "/pe"                                  # « /pris 3708.26 » en réponse = prix d'entrée réel
            if c in NOMS_CMD and (not reste or est_prix):
                cle_r = cle_depuis_message(etat, rep_to.get("message_id"))
                if cle_r:
                    log.info(f"↩️ Réponse au message {rep_to.get('message_id')} → slot {cle_r} : {c} {' '.join(reste)}")
                    guides.append({**u, "message": {**m, "text": " ".join([c, cle_r] + reste)}})
                    continue
        att = etat.get("saisie_attendue")
        if att and txt.lower().strip(" /!.") in ("annuler", "annule", "stop", "cancel"):
            etat.pop("saisie_attendue", None)
            etat["telegram_offset"] = uid + 1
            try:
                await tg_post("sendMessage", {"chat_id": TELEGRAM_CHAT, "text": "Annulé."})
            except Exception:
                pass
            continue
        if att and not txt.startswith("/"):
            try:
                recent = (datetime.utcnow() - datetime.fromisoformat(att["t"])).total_seconds() < 600
            except Exception:
                recent = False
            val = txt.replace(",", ".")
            if recent and att["cmd"] == "/liberer" and val.lower() in ("sans", "non", "rien", "-"):
                etat.pop("saisie_attendue", None)
                guides.append({**u, "message": {**m, "text": f"/liberer {att['cle']}"}})
                continue
            try:
                float(val)
                ok_num = True
            except ValueError:
                ok_num = False
            if recent and ok_num:
                etat.pop("saisie_attendue", None)
                guides.append({**u, "message": {**m, "text": f"{att['cmd']} {att['cle']} {val}"}})
                continue
        if txt.startswith("/") and len(txt.split()) == 1 and _norm_cmd(txt) in NOMS_CMD:
            c = _norm_cmd(txt)
            ouverts = [(k, v) for k, v in etat["slots"].items() if v["etat"] == "OUVERT"]
            etat["telegram_offset"] = uid + 1
            if not ouverts:
                msg_txt, markup = "Aucun trade ouvert.", None
            else:
                msg_txt = {"/pe": "Quel trade ? (puis envoie ton prix d'entrée réel)",
                           "/liberer": "Quel trade as-tu fermé ? (puis envoie le prix de sortie)",
                           "/info": "Quel trade ?"}[c]
                markup = {"inline_keyboard": [[{
                    "text": f"{k} · {v.get('direction')} {v.get('lot', 0):.2f} @ {fmt_num(v.get('entry'))}",
                    "callback_data": f"cmd:{c}:{k}"}] for k, v in ouverts] + [[{"text": "❌ Annuler", "callback_data": "cmd:annuler:-"}]]}
            try:
                payload = {"chat_id": TELEGRAM_CHAT, "text": msg_txt}
                if markup:
                    payload["reply_markup"] = markup
                await tg_post("sendMessage", payload)
            except Exception as e:
                log.warning(f"⚠️ Choix de slot impossible : {e}")
            continue
        guides.append(u)
    updates = guides

    for upd in updates:
        etat["telegram_offset"] = upd["update_id"] + 1

        cb = upd.get("callback_query")
        if not cb:
            m = upd.get("message") or {}
            txt = (m.get("text") or "").strip()
            if str(m.get("chat", {}).get("id")) == str(TELEGRAM_CHAT) and txt.startswith("/"):
                parts = txt.split()
                # sans accents : /libérer = /liberer
                cmd = "".join(c for c in unicodedata.normalize("NFD", parts[0].lower().split("@")[0]) if unicodedata.category(c) != "Mn")
                cmd = ALIAS_COMMANDES.get(cmd, cmd)
                if cmd == "/ouvrir" and len(parts) == 3:
                    try:
                        float(parts[2].replace(",", "."))
                        cmd = "/pe"            # « /pris XAU_B 3726.05 » = corriger le prix d'entrée
                    except ValueError:
                        pass
                if cmd == "/liberer" and len(parts) > 1:
                    cle = parts[1].upper().replace("-", "_")
                    sl = etat["slots"].get(cle)
                    prix = None
                    if len(parts) > 2:
                        try:
                            prix = float(parts[2].replace(",", "."))
                        except ValueError:
                            prix = None
                    if sl and len(parts) > 2 and prix is None:
                        rep = f"Prix invalide : {parts[2]}\nExemple : /liberer {cle} 3599.5"
                    elif sl:
                        extra = ""
                        if prix is not None and sl["etat"] == "OUVERT" and sl.get("entry"):
                            sens = 1 if sl["direction"] == "BUY" else -1
                            pts = (prix - sl["entry"]) * sens
                            risque = abs(sl["entry"] - sl["sl"]) or 1e-9
                            taille = 100 if cle.startswith("XAU") else 1
                            snap = {k: sl.get(k) for k in ("direction", "entry", "sl", "tp", "lot", "heure", "signal_id", "preset")}
                            etat.setdefault("journal_a_cloturer", []).append(
                                {"cle": cle, "slot": snap, "sortie": prix, "essais": 0})
                            extra = (f"\nSortie {fmt_num(prix)} : {pts / risque:+.2f}R (≈{pts * sl['lot'] * taille:+.0f}$)"
                                     f"\nJournal Prysm mis à jour au prochain passage.")
                        elif prix is not None:
                            extra = "\n(aucun trade ouvert sur ce slot : journal non modifié)"
                        liberer_slot(sl)
                        sl["derniere_alerte"] = None
                        (etat.get("pauses") or {}).pop(cle, None)
                        rep = f"Slot {cle} libéré de force.{extra}"
                    else:
                        rep = f"Slot inconnu : {cle}"
                elif cmd == "/ouvrir" and len(parts) >= 7:
                    # /ouvrir XAU_A short-term SELL 0.04 3605.66 3667 3545
                    cle = parts[1].upper().replace("-", "_")
                    sl = etat["slots"].get(cle)
                    noms = {v.lower(): k for k, v in PRESET_DISPLAY.items()}
                    noms.update({k: k for k in PRESET_DISPLAY})
                    # preset facultatif : déduit de la lettre du slot (A scalping, B intraday, C swing)
                    if parts[2].lower() in noms:
                        preset, reste = noms[parts[2].lower()], parts[3:]
                    else:
                        preset, reste = {"A": "scalping", "B": "intraday", "C": "swing"}.get(cle[-1:]), parts[2:]
                    try:
                        direction = reste[0].upper()
                        lot_m, pe_m, sl_m, tp_m = (float(x.replace(",", ".")) for x in reste[1:5])
                        assert direction in ("BUY", "SELL") and preset and sl
                    except Exception:
                        sl = None
                    if not sl:
                        rep = "Format : /ouvrir XAU_A SELL 0.04 3605.66 3667 3545"
                    elif sl["etat"] == "OUVERT":
                        rep = f"Slot {cle} déjà occupé par un trade ouvert (utilise /liberer {cle} d'abord)."
                    else:
                        if sl["etat"] == "ALERTÉ" and sl.get("message_id"):
                            # une alerte en attente est remplacée par le trade déclaré
                            try:
                                await tg_post("editMessageReplyMarkup", {
                                    "chat_id": TELEGRAM_CHAT, "message_id": sl["message_id"],
                                    "reply_markup": {"inline_keyboard": [[
                                        {"text": "🔁 Remplacée", "callback_data": "noop"}]]},
                                })
                            except Exception:
                                pass
                        (etat.get("pauses") or {}).pop(cle, None)      # slot occupé : plus de pause à afficher
                        sl.update({"etat": "OUVERT", "preset": preset, "signal_id": None,
                                   "direction": direction, "entry": pe_m, "tp": tp_m, "sl": sl_m,
                                   "lot": lot_m, "heure": datetime.utcnow().isoformat(), "message_id": None})
                        sl["heure_ouverture"] = datetime.utcnow().isoformat()
                        file_journal_ouverture(etat, cle, sl)
                        actif_txt = "XAUUSD" if cle.startswith("XAU") else "BTC/USD"
                        try:
                            await tg_post("sendMessage", {
                                "chat_id": TELEGRAM_CHAT,
                                "text": (f"{actif_txt} {pastille(direction)} {direction} {lot_m:.2f}\nPE : {fmt_num(pe_m)}\n"
                                         f"SL : {fmt_num(sl_m)}\nTP : {fmt_num(tp_m)}\n"
                                         f"Slot {cle.split('_')[1]} · {PRESET_DISPLAY[preset]}"),
                                "reply_markup": {"inline_keyboard": [[
                                    {"text": "🔒 Fermé", "callback_data": f"ferme:{cle}"}]]},
                            })
                            rep = f"Slot {cle} ouvert à la main."
                        except Exception as e:
                            rep = f"Slot {cle} ouvert (envoi du bouton impossible : {e})"
                elif cmd == "/reprendre":
                    etat["pauses"] = {}
                    rep = "Pauses supprimées : tous les slots libres peuvent redemander un signal."
                elif cmd == "/test":
                    exemples = [("BTC/USD", "BUY", 0.47, 59039.03, 58420.0, 60465.0, "A", "Short-Term"),
                                ("XAUUSD", "SELL", 0.04, 3632.91, 3702.0, 3565.0, "B", "Intraday")]
                    for pre, d, lot_t, pe_t, sl_t, tp_t, let, nom in exemples:
                        try:
                            await tg_post("sendMessage", {
                                "chat_id": TELEGRAM_CHAT,
                                "text": (f"{pre} {pastille(d)} {d} {lot_t:.2f}\nPE : {fmt_num(pe_t)}\nSL : {fmt_num(sl_t)}\n"
                                         f"TP : {fmt_num(tp_t)}\nSlot {let} · {nom}\n🧪 Exemple, aucun effet"),
                                "reply_markup": {"inline_keyboard": [[
                                    {"text": "✅ OUI", "callback_data": "noop"},
                                    {"text": "❌ NON", "callback_data": "noop"}]]},
                            })
                        except Exception as e:
                            log.warning(f"⚠️ Envoi du test impossible : {e}")
                    rep = "Deux alertes d'exemple envoyées (BUY et SELL). Les boutons ne font rien."
                elif cmd == "/pe" and len(parts) > 2:
                    cle = parts[1].upper().replace("-", "_")
                    sl = etat["slots"].get(cle)
                    try:
                        pe_new = float(parts[2].replace(",", "."))
                    except ValueError:
                        pe_new = None
                    if not sl:
                        rep = f"Slot inconnu : {cle}\nExemple : /pe XAU_A 3636.05"
                    elif pe_new is None or pe_new <= 0:
                        rep = f"Prix invalide : {parts[2]}\nExemple : /pe {cle} 3636.05"
                    elif sl["etat"] not in ("OUVERT", "ALERTÉ") or not sl.get("entry"):
                        rep = f"{cle} : aucun trade ouvert (utilise /ouvrir d'abord)."
                    elif not (len(parts) > 3 and parts[3].lower() == "force") and not (
                            (sl["sl"] < pe_new < sl["tp"]) if sl["direction"] == "BUY" else (sl["tp"] < pe_new < sl["sl"])):
                        # PE hors de l'intervalle SL-TP = quasi sûrement une faute de frappe
                        rep = (f"PE {fmt_num(pe_new)} refusé : incohérent avec le {sl['direction']} de {cle} "
                               f"(SL {fmt_num(sl['sl'])}, TP {fmt_num(sl['tp'])}).\n"
                               f"Vérifie le prix, ou ajoute « force » à la fin pour l'imposer.")
                    elif not (len(parts) > 3 and parts[3].lower() == "force") and abs(
                            pe_new - (sl.get("pe_signal") or sl["entry"])) > (sl.get("pe_signal") or sl["entry"]) * 0.01:
                        ref = sl.get("pe_signal") or sl["entry"]
                        rep = (f"PE {fmt_num(pe_new)} refusé : trop loin du PE du signal ({fmt_num(ref)}, plus de 1 %).\n"
                               f"Vérifie le prix, ou ajoute « force » à la fin pour l'imposer.")
                    else:
                        ancien = sl["entry"]
                        if not sl.get("pe_signal"):
                            sl["pe_signal"] = ancien
                        sl["entry"] = pe_new
                        en_att = next((x for x in etat.get("journal_a_ouvrir", []) if x["cle"] == cle), None)
                        if en_att:
                            en_att["slot"]["entry"] = pe_new      # ligne pas encore créée : on y met directement le vrai PE
                        else:
                            etat.setdefault("journal_pe", []).append({
                                "cle": cle, "sid": sl.get("signal_id"), "direction": sl["direction"],
                                "ancien": ancien, "entry": pe_new})
                        actif_k = "XAU/USD" if cle.startswith("XAU") else "BTC/USD"
                        dist_sl = abs(pe_new - sl["sl"])
                        dist_tp = abs(pe_new - sl["tp"])
                        rep = f"{cle} : PE {fmt_num(ancien)} → {fmt_num(pe_new)}\nSL : {fmt_num(sl['sl'])}\nTP : {fmt_num(sl['tp'])}"
                        if dist_sl > 0:
                            try:
                                eurusd = await obtenir_eurusd()
                                r_eur = sl["lot"] * dist_sl * CONTRAT[actif_k] / eurusd
                                rep += f"\nRisque réel : {r_eur:.0f} € ({r_eur / BALANCE * 100:.2f} %) - R:R {dist_tp / dist_sl:.2f}"
                            except Exception as e:
                                log.warning(f"⚠️ Calcul du risque (/pe) impossible : {e}")
                                rep += f"\nR:R {dist_tp / dist_sl:.2f}"
                elif cmd == "/pe":
                    rep = "Exemple : /pe XAU_A 3636.05"
                elif cmd == "/info" and len(parts) > 1:
                    cle = parts[1].upper().replace("-", "_")
                    sl = etat["slots"].get(cle)
                    if not sl:
                        rep = f"Slot inconnu : {cle}\nExemple : /info BTC_A"
                    elif sl["etat"] == "LIBRE" or not sl.get("entry"):
                        rep = f"{cle} : LIBRE (aucun trade)"
                    else:
                        d = _paris(sl.get("heure_ouverture") or sl.get("heure"))          # AAAA-MM-JJTHH:MM, heure de Paris
                        quand = f"{d[8:10]}/{d[5:7]}/{d[0:4]} à {d[11:16]}"
                        titre = "XAUUSD" if cle.startswith("XAU") else "BTC/USD"
                        rep = (f"{titre} {pastille(sl['direction'])} {sl['direction']} {sl['lot']:.2f}\n"
                               f"PE : {fmt_num(sl['entry'])}\nSL : {fmt_num(sl['sl'])}\nTP : {fmt_num(sl['tp'])}\n"
                               f"Slot {cle.split('_')[-1]} · {PRESET_DISPLAY.get(sl.get('preset'), sl.get('preset'))}\n"
                               f"{'Pris' if sl['etat'] == 'OUVERT' else 'Alerté'} le {quand} ({sl['etat']})")
                elif cmd == "/info":
                    rep = "Exemple : /trade BTC_A"
                elif cmd == "/etat":
                    rep = "\n".join(
                        f"{k} : {v['etat']}" + (f" ({v.get('direction')} {v['lot']:.2f})" if v['etat'] != 'LIBRE' and v.get('lot') else "")
                        for k, v in etat["slots"].items())
                    pz = [k for k in (etat.get("pauses") or {}) if en_pause(etat, k) and etat["slots"].get(k, {}).get("etat") == "LIBRE"]
                    if pz:
                        rep += "\n⏸️ En pause :"
                        for k in pz:
                            rep += f"\n{k} : {minutes_restantes(etat, k)}"
                else:
                    rep = AIDE_COMMANDES
                log.info(f"⌨️ Commande : {txt}")
                try:
                    await tg_post("sendMessage", {"chat_id": TELEGRAM_CHAT, "text": rep})
                except Exception as e:
                    log.warning(f"⚠️ Réponse commande impossible : {e}")
            continue

        cb_id   = cb["id"]
        data    = cb.get("data", "")
        msg     = cb.get("message", {})
        msg_id  = msg.get("message_id")
        chat_id = msg.get("chat", {}).get("id")

        log.info(f"📲 Callback : {data}")
        if data == "noop":
            continue

        # Acquitter immédiatement pour supprimer le spinner
        try:
            await tg_post("answerCallbackQuery", {"callback_query_id": cb_id})
        except Exception:
            pass

        async def _maj_bouton(texte_bouton: str) -> None:
            try:
                await tg_post("editMessageReplyMarkup", {
                    "chat_id": chat_id, "message_id": msg_id,
                    "reply_markup": {"inline_keyboard": [[
                        {"text": texte_bouton, "callback_data": "noop"}]]},
                })
            except Exception as e:
                log.warning(f"⚠️ Impossible de modifier le message : {e}")

        if data.startswith("oui:"):
            cle  = data[4:]
            slot = etat["slots"].get(cle)
            if not slot:
                continue
            anciennes = slot.setdefault("anciennes_alertes", {})
            if slot["etat"] == "ALERTÉ" and slot.get("message_id") == msg_id:
                slot["etat"] = "OUVERT"
                slot["heure_ouverture"] = datetime.utcnow().isoformat()
                file_journal_ouverture(etat, cle, slot)
                log.info(f"✅ Slot {cle} → OUVERT")
                await _maj_bouton_ferme(chat_id, msg_id, cle)
            elif slot["etat"] == "LIBRE" and str(msg_id) in anciennes:
                slot.update(anciennes.pop(str(msg_id)))
                slot["etat"] = "OUVERT"
                slot["heure_ouverture"] = datetime.utcnow().isoformat()
                file_journal_ouverture(etat, cle, slot)
                log.info(f"⏰ OUI tardif accepté pour {cle} → OUVERT")
                await _maj_bouton_ferme(chat_id, msg_id, cle)
            else:
                log.info(f"ℹ️ OUI ignoré sur {cle} (alerte périmée ou slot occupé) — message marqué expiré")
                anciennes.pop(str(msg_id), None)
                await _maj_bouton("⌛ Expiré / slot occupé")

        elif data.startswith("non:"):
            cle  = data[4:]
            slot = etat["slots"].get(cle)
            if not slot:
                continue
            anciennes = slot.setdefault("anciennes_alertes", {})
            if slot["etat"] == "ALERTÉ" and slot.get("message_id") == msg_id:
                liberer_slot(slot)
                mettre_en_pause(etat, cle)
                log.info(f"❌ Slot {cle} → LIBRE (refusé, mis en pause)")
            elif slot.get("message_id") == msg_id and slot["etat"] == "OUVERT":
                log.info(f"ℹ️ NON ignoré : trade déjà ouvert sur {cle}")
                continue
            else:
                log.info(f"ℹ️ NON sur alerte périmée de {cle} — message nettoyé")
                anciennes.pop(str(msg_id), None)
            await _maj_bouton("❌ Refusé")

        elif data.startswith("annule_auto:"):
            cle  = data[len("annule_auto:"):]
            slot = etat["slots"].get(cle)
            f = (etat.get("fermetures_auto") or {}).get(cle)
            if not slot or not f or f.get("message_id") != msg_id:
                await _maj_bouton("⌛ Plus annulable")
                continue
            if slot["etat"] != "LIBRE":
                await _maj_bouton("⚠️ Slot déjà réoccupé")
                continue
            connus = slot.get("signaux_connus", [])
            slot.update(f["slot"])
            slot["etat"] = "OUVERT"
            slot["signaux_connus"] = connus
            (etat.get("pauses") or {}).pop(cle, None)
            etat.setdefault("journal_a_rouvrir", []).append(
                {"cle": cle, "sid": f.get("sid"), "direction": f.get("direction") or slot.get("direction"),
                 "entry": f["entry"]})
            ignores = etat.setdefault("signaux_ignores", [])
            for x in (f.get("sid"), f.get("prysm_id")):
                if x and x not in ignores:
                    ignores.append(x)
            del ignores[:-50]
            etat["fermetures_auto"].pop(cle, None)
            log.info(f"↩️ Fermeture automatique annulée : {cle} → OUVERT")
            await _maj_bouton("↩️ Annulé - slot réoccupé")

        elif data.startswith("pause0:"):
            cle = data[len("pause0:"):]
            f = (etat.get("fermetures_auto") or {}).get(cle)
            (etat.get("pauses") or {}).pop(cle, None)
            log.info(f"⏩ Pause supprimée sur {cle} (bouton « Pas d'attente »)")
            try:
                rangee = [{"text": "✅ Pause supprimée", "callback_data": "noop"}]
                if f and f.get("message_id") == msg_id:
                    rangee.insert(0, {"text": "Annuler", "callback_data": f"annule_auto:{cle}"})
                await tg_post("editMessageReplyMarkup", {
                    "chat_id": chat_id, "message_id": msg_id,
                    "reply_markup": {"inline_keyboard": [rangee]},
                })
            except Exception as e:
                log.warning(f"⚠️ Impossible de modifier le message : {e}")

        elif data.startswith("ferme:"):
            cle  = data[6:]
            slot = etat["slots"].get(cle)
            if slot and slot["etat"] == "OUVERT":
                nom = nom_lisible_slot(cle, slot)
                try:
                    await tg_post("sendMessage", {
                        "chat_id": TELEGRAM_CHAT,
                        "text": f"Confirmer la fermeture de {nom} ?",
                        "reply_markup": {
                            "inline_keyboard": [[
                                {"text": "✅ Oui, fermé", "callback_data": f"confirme:{cle}"},
                                {"text": "↩️ Annuler",   "callback_data": f"annule:{cle}"},
                            ]]
                        },
                    })
                except Exception as e:
                    log.error(f"❌ Envoi confirmation fermeture : {e}")

        elif data.startswith("confirme:"):
            cle  = data[9:]
            slot = etat["slots"].get(cle)
            if slot and slot["etat"] == "OUVERT":
                nom = nom_lisible_slot(cle, slot)
                liberer_slot(slot)
                log.info(f"🔓 Slot {cle} → LIBRE (fermé confirmé)")
                try:
                    await tg_post("sendMessage", {
                        "chat_id": TELEGRAM_CHAT,
                        "text": f"Slot {nom} libéré.",
                    })
                except Exception:
                    pass

        # "annule:" → ne rien faire


# ============================================================
# ARRONDI
# ============================================================

    if RELAIS_URL and ack_relais is not None:
        try:
            async with httpx.AsyncClient(timeout=15) as client:
                await client.post(f"{RELAIS_URL}/ack", json={"upto": ack_relais},
                                  headers={"Authorization": f"Bearer {RELAIS_SECRET}"})
        except Exception as e:
            log.warning(f"⚠️ Ack relais impossible : {e}")


def arrondir_niveau(actif: str, direction: str, valeur: float) -> float:
    """
    Or : à l'unité. BTC : à 5 près.
    BUY → floor (TP et SL vers le bas).
    SELL → ceil (TP et SL vers le haut : SL plus loin, TP plus proche du PE).
    PE n'est jamais arrondi.
    """
    if actif == "XAU/USD":
        if direction == "BUY":
            return float(math.floor(valeur))
        else:
            return float(math.ceil(valeur))
    else:  # BTC/USD
        if direction == "BUY":
            return float(math.floor(valeur / 5) * 5)
        else:
            return float(math.ceil(valeur / 5) * 5)


def pastille(direction: str) -> str:
    return "🟢" if str(direction).upper() == "BUY" else "🔴"


def fmt_num(n) -> str:
    """Affiche un float sans .0 inutile (ex : 3523.0 → '3523')."""
    if isinstance(n, float) and n == int(n):
        return str(int(n))
    return str(n)


# ============================================================
# CALCUL DU LOT
# ============================================================

async def obtenir_eurusd() -> float:
    """Taux EUR/USD via Frankfurter (BCE). Repli sur 1.16."""
    try:
        async with httpx.AsyncClient(timeout=10, follow_redirects=True) as client:
            resp = await client.get("https://api.frankfurter.dev/v1/latest?base=EUR&symbols=USD")
            resp.raise_for_status()
            taux = float(resp.json()["rates"]["USD"])
            log.info(f"💱 EUR/USD = {taux} (Frankfurter)")
            return taux
    except Exception as e:
        log.warning(f"⚠️ Frankfurter indisponible ({e}) — repli sur 1.16")
        return 1.16


def calculer_lot(
    actif: str, direction: str, entry: float, sl_r: float, eurusd: float
) -> tuple[float, float, float, float]:
    """
    Retourne (lot, risque_eur, risque_pct, lot_journal).
    lot = (BALANCE × RISK_PCT / 100) / (distance PE→SL × taille_contrat / eurusd)
    Arrondi au 0.01 le plus proche (pas systématiquement en dessous).
    Taille journal : or = lot × 100 ; BTC = lot tel quel.
    """
    risque_cible_eur = BALANCE * RISK_PCT / 100
    distance = abs(entry - sl_r)
    taille   = CONTRAT[actif]

    if distance == 0:
        return 0.01, 0.0, 0.0, (1.0 if actif == "XAU/USD" else 0.01)

    lot_exact = risque_cible_eur / (distance * taille / eurusd)
    lot = round(lot_exact, 2)
    if lot < 0.01:
        lot = 0.01

    risque_reel_eur = lot * distance * taille / eurusd
    risque_reel_pct = (risque_reel_eur / BALANCE) * 100
    lot_journal     = lot * 100 if actif == "XAU/USD" else lot

    return lot, risque_reel_eur, risque_reel_pct, lot_journal


# ============================================================
# CONNEXION PRYSM (conservée de l'original)
# ============================================================

async def est_connecte(page: Page) -> bool:
    """Vérifie si la session est active."""
    try:
        sign_in = page.get_by_role("button", name=re.compile(r"^sign\s*in$", re.I))
        if await sign_in.count() > 0 and await sign_in.first.is_visible(timeout=2000):
            return False
        btn = page.locator("button", has_text=re.compile(r"request signal", re.I))
        if await btn.count() > 0:
            return True
        # Le bouton « Request signal » peut s'afficher en retard : le bouton « Log out » prouve aussi la connexion
        deco = page.locator("button", has_text=re.compile(r"^\s*log\s*out\s*$", re.I))
        return await deco.count() > 0
    except Exception:
        return False


async def se_connecter(page: Page) -> bool:
    """Se connecte à Prysm Intelligence. Conserve la logique de l'original."""
    log.info("🔐 Connexion à Prysm Intelligence...")
    try:
        await page.goto(SITE_URL, wait_until="domcontentloaded", timeout=30_000)
        await page.wait_for_timeout(2000)

        nav_btn = page.locator("button, a", has_text=re.compile(r"^sign\s*in$", re.I)).first
        await nav_btn.click(timeout=10_000)
        await page.wait_for_timeout(1500)

        email_input = page.locator(
            'input[type="email"], input[name="email"], input[placeholder*="email" i]'
        ).first
        await email_input.fill(PRYSM_EMAIL)

        pwd_input = page.locator('input[type="password"], input[name="password"]').first
        await pwd_input.fill(PRYSM_PASSWORD)

        submit = page.locator(
            "button[type='submit'], button",
            has_text=re.compile(r"sign\s*in", re.I),
        ).last
        await submit.click(timeout=10_000)

        # Attendre jusqu'à 25 s que la connexion soit effective
        for _ in range(12):
            await page.wait_for_timeout(2000)
            if await est_connecte(page):
                log.info("✅ Connexion réussie")
                return True

        log.error("❌ Connexion échouée (ni 'Request signal' ni 'Log out' trouvés après login)")
        try:
            log.error(f"   URL : {page.url}")
            texte = (await page.inner_text("body")).replace("\n", " | ")
            log.error(f"   Texte de la page : {texte[:600]}")
            await page.screenshot(path="debug_login.png", full_page=True)
        except Exception as e_dbg:
            log.error(f"   Diagnostic impossible : {e_dbg}")
        return False

    except Exception as e:
        log.error(f"❌ Exception lors de la connexion : {e}")
        return False


# ============================================================
# LECTURE DU BRAIN — Setup Checklist
# ============================================================

async def lire_setup_checklist(page: Page, actif: str) -> dict[str, bool]:
    """
    Clique sur l'onglet de l'actif dans Agent Brain et lit la Setup Checklist.
    Retourne {preset_interne: fired} pour les presets connus.
    "fired" = une demande devrait aboutir (x/y fired présent dans le texte).
    Les prix du brain sont ignorés.
    """
    fired: dict[str, bool] = {p: False for p in PRESET_DISPLAY}

    try:
        # l'Agent brain se charge après le reste de la page : on attend l'onglet (jusqu'à 5 s)
        onglet = page.locator("button, [role='tab'], a").filter(has_text=re.compile(rf"^\s*{re.escape(actif)}\s*$"))
        try:
            await onglet.first.wait_for(state="visible", timeout=5000)
        except Exception:
            pass
        if await onglet.count() == 0:
            onglet = page.locator("button, [role='tab'], a", has_text=actif)
        if await onglet.count() > 0:
            await onglet.first.click()
            await page.wait_for_timeout(1500)
        else:
            log.warning(f"⚠️ Onglet {actif} introuvable dans l'Agent brain")

        texte = await page.inner_text("body")

        # On ne regarde que la section "SETUP CHECKLIST" (noms internes : scalping, news_scalp...)
        idx = texte.upper().find("SETUP CHECKLIST")
        zone = texte[idx:] if idx >= 0 else texte

        for cle, nom in PRESET_DISPLAY.items():
            # Ex. "scalping\n1H\n1/3 fired" -> fired si le premier nombre est > 0
            pattern = re.compile(
                rf"(?<![\w]){re.escape(cle)}\s*\S{{0,6}}\s*(\d+)\s*/\s*\d+\s*fired",
                re.IGNORECASE,
            )
            m = pattern.search(zone)
            if m and int(m.group(1)) > 0:
                fired[cle] = True
                log.info(f"   ✔ {nom} : fired ({m.group(1)})")
            else:
                log.info(f"   ✗ {nom} : non fired")

    except Exception as e:
        log.error(f"❌ Erreur lecture brain {actif} : {e}")

    return fired


# ============================================================
# PARSING DE L'ÂGE
# ============================================================

def parse_age_minutes(texte_age: str) -> int:
    """
    Convertit '58m ago', '2h ago', '30 seconds ago', '1 day ago' en minutes.
    Retourne 0 si le parsing échoue (considéré comme très récent).
    """
    s = texte_age.strip().lower()

    if re.search(r"\d+\s*s(?:ec)?", s):
        return 0

    m = re.search(r"(\d+)\s*m(?:in)?", s)
    if m:
        return int(m.group(1))

    m = re.search(r"(\d+)\s*h(?:our|r)?", s)
    if m:
        return int(m.group(1)) * 60

    m = re.search(r"(\d+)\s*d(?:ay)?", s)
    if m:
        return int(m.group(1)) * 1440

    return 0


# ============================================================
# DEMANDE DE SIGNAL
# ============================================================

async def _fermer_modal(page: Page) -> None:
    """Ferme la modal ouverte (Escape) et revient sur la page d'accueil si besoin."""
    try:
        await page.keyboard.press("Escape")
        await page.wait_for_timeout(500)
        if page.url.rstrip("/") != SITE_URL.rstrip("/"):
            await page.goto(SITE_URL, wait_until="domcontentloaded", timeout=20_000)
            await page.wait_for_timeout(1000)
    except Exception:
        pass


async def _cliquer_option(page: Page, libelle: str) -> bool:
    """Clique l'élément visible le plus petit dont le texte contient `libelle` (insensible à la casse)."""
    try:
        candidats = page.get_by_text(re.compile(rf"^\s*{re.escape(libelle)}\s*$", re.I))
        n = await candidats.count()
        if n == 0:
            candidats = page.get_by_text(re.compile(re.escape(libelle), re.I))
            n = await candidats.count()
        meilleur, taille = None, 10**9
        for i in range(n):
            el = candidats.nth(i)
            try:
                if not await el.is_visible():
                    continue
                t = len((await el.inner_text()).strip())
                if t < taille:
                    meilleur, taille = el, t
            except Exception:
                continue
        if meilleur is None:
            log.warning(f"   ⚠️ Option « {libelle} » introuvable dans la modal")
            return False
        await meilleur.click(timeout=5000)
        return True
    except Exception as e:
        log.warning(f"   ⚠️ Clic sur « {libelle} » impossible : {e}")
        return False


ACTIFS_BLOQUES: set[str] = set()   # actifs où Prysm répond "Active Signal Exists" pendant cette passe


async def demander_signal_preset(
    page: Page, actif: str, preset: str, signaux_connus: list[str]
) -> dict | None:
    """
    Ouvre la modal Request signal depuis la page d'accueil (repli /analyzer),
    sélectionne actif + preset, attend le résultat jusqu'à 30 s.
    Retourne un dict signal ou None (no setup / erreur / signal connu / trop ancien).
    """
    nom_preset = PRESET_DISPLAY[preset]
    log.info(f"📤 Demande signal — {actif} / {nom_preset}")

    # Repartir d'une page propre (évite les modales/résultats restés ouverts)
    try:
        await page.goto(SITE_URL, wait_until="domcontentloaded", timeout=20_000)
        await page.wait_for_timeout(1500)
    except Exception as e:
        log.warning(f"   ⚠️ Rechargement accueil impossible : {e}")

    # Ouvrir la modal — deux tentatives (accueil puis /analyzer en repli)
    modal_ouverte = False
    for tentative in range(2):
        try:
            if tentative == 1:
                log.info("   → Repli sur /analyzer")
                await page.goto(SITE_URL + "analyzer", wait_until="domcontentloaded", timeout=20_000)
                await page.wait_for_timeout(1000)

            btn = page.locator("button", has_text=re.compile(r"request signal", re.I)).first
            await btn.click(timeout=10_000)
            await page.wait_for_timeout(1500)
            modal_ouverte = True
            break
        except Exception as e:
            log.warning(f"   ⚠️ Tentative {tentative + 1} d'ouverture modal : {e}")

    if not modal_ouverte:
        log.error("   ❌ Impossible d'ouvrir la modal")
        return None

    # Sélectionner l'actif puis le preset
    await _cliquer_option(page, actif)
    await page.wait_for_timeout(500)
    await _cliquer_option(page, nom_preset)
    await page.wait_for_timeout(700)
    try:
        corps = (await page.inner_text("body")).replace("\n", " | ")
        k = corps.lower().find("run analysis")
        log.info(f"   🔎 Modal avant analyse : {corps[max(0, k - 500): k + 40]}")
    except Exception:
        pass

    # Lancer l'analyse
    try:
        run_btn = page.locator("button", has_text=re.compile(r"run analysis", re.I)).first
        await run_btn.click(timeout=10_000)
        log.info("   ▶️ Analyse lancée")
    except Exception as e:
        log.error(f"   ❌ Impossible de lancer l'analyse : {e}")
        await _fermer_modal(page)
        return None

    # Attendre le résultat (max 120 s, test toutes les 3 s)
    for _ in range(40):
        await page.wait_for_timeout(3000)
        texte = await page.inner_text("body")

        # Erreur connue ou pas de setup → essayer le preset suivant
        m_err = re.search(r"no valid setup|agent\s*crash|analysis\s*failed|something\s*went\s*wrong|scan\s*didn.t\s*complete|active\s*signal\s*exists", texte, re.I)
        if m_err:
            extrait = texte[max(0, m_err.start() - 80): m_err.end() + 200].replace("\n", " | ")
            log.info(f"   → Pas de setup valide ({nom_preset}) : {extrait}")
            if re.search(r"active\s*signal\s*exists", texte, re.I):
                ACTIFS_BLOQUES.add(actif)
            await _fermer_modal(page)
            return None

        # Bloc "Signal ready"
        if not re.search(r"signal ready", texte, re.I):
            continue

        # --- Extraire les données du signal ---

        # Lien href="/signals/<id>"
        sig_id: str | None = None
        lien = page.locator("a[href^='/signals/']").first
        if await lien.count() > 0:
            href = await lien.get_attribute("href") or ""
            m = re.match(r"/signals/(.+)", href)
            if m:
                sig_id = m.group(1).strip()

        # Dédoublonnage par ID
        if sig_id and sig_id in signaux_connus:
            log.info(f"   → Signal déjà connu ({sig_id}) — ignoré")
            await _fermer_modal(page)
            return None

        # Garde-fou : le résultat doit correspondre à l'actif et au preset demandés
        m_res = re.search(r"(XAUUSD|BTCUSD|US100)\s*[·•|-]\s*(\w+)", texte)
        if m_res:
            actif_res = m_res.group(1).upper()
            preset_res = m_res.group(2).lower()
            if actif_res != actif.replace("/", "").upper() or preset_res != preset.lower():
                log.warning(f"   ⚠️ Résultat pour {actif_res} · {preset_res} au lieu de {actif} · {preset} — ignoré")
                await _fermer_modal(page)
                return None

        # Direction
        # Le texte contient aussi les « Recent signals » (souvent des SELL) : on lit d'abord « Direction BUY/SELL »
        direction: str | None = None
        m_dir = re.search(r"Direction[\s\n:]*(BUY|SELL)\b", texte)
        if m_dir:
            direction = m_dir.group(1)
        elif re.search(r"\bSELL\b", texte):
            direction = "SELL"
        elif re.search(r"\bBUY\b", texte):
            direction = "BUY"

        def extraire_prix(label: str) -> float | None:
            pat = rf"{label}[\s\n:]*([0-9][0-9,]*\.?[0-9]*)"
            m2 = re.search(pat, texte, re.IGNORECASE)
            if m2:
                try:
                    return float(m2.group(1).replace(",", ""))
                except ValueError:
                    return None
            return None

        entry = extraire_prix("Entry")
        tp    = extraire_prix(r"TP") or extraire_prix("Take Profit")
        sl    = extraire_prix(r"SL") or extraire_prix("Stop Loss")

        # Contrôle par la géométrie des niveaux : BUY = SL < PE < TP ; SELL = TP < PE < SL (fait foi)
        if entry is not None and tp is not None and sl is not None:
            geo = "BUY" if sl < entry < tp else ("SELL" if tp < entry < sl else None)
            if geo and direction != geo:
                log.warning(f"   ⚠️ Direction lue « {direction} » corrigée en « {geo} » d'après PE/SL/TP ({entry}/{sl}/{tp})")
                direction = geo

        if direction is None or entry is None or tp is None or sl is None:
            log.warning("   ⚠️ Parsing signal incomplet")
            await _fermer_modal(page)
            return None

        # Statut ACTIVE obligatoire
        if not re.search(r"\bACTIVE\b", texte, re.I):
            log.info("   → Signal non ACTIVE — ignoré")
            await _fermer_modal(page)
            return None

        # Ancienneté ("58m ago", "2h ago", …)
        m_age = re.search(
            r"(\d+\s*(?:second|sec|min|hour|hr|h|m|day|week)s?\s*ago)",
            texte, re.IGNORECASE,
        )
        texte_age = m_age.group(1) if m_age else ""
        age_min   = parse_age_minutes(texte_age)

        # Vérifier l'âge maximum autorisé
        max_age = MAX_AGE_PAR_PRESET.get(preset, MAX_AGE_LONG)
        if age_min > max_age:
            log.info(f"   → Signal trop ancien ({age_min} min > {max_age} min) — ignoré")
            await _fermer_modal(page)
            return None

        await _fermer_modal(page)
        log.info(f"   ✅ Signal accepté : {direction} | Entry={entry} | Age={age_min} min")
        return {
            "id":        sig_id,
            "direction": direction,
            "entry":     entry,
            "tp":        tp,
            "sl":        sl,
            "age_min":   age_min,
            "preset":    preset,
        }

    log.info(f"   → Délai 120 s dépassé pour {nom_preset}")
    try:
        corps = (await page.inner_text("body")).replace("\n", " | ")
        log.info(f"   🔎 Page au moment du délai : {corps[:1800]}")
    except Exception:
        pass
    await _fermer_modal(page)
    return None


# ============================================================
# ENVOI DE L'ALERTE TELEGRAM
# ============================================================

async def envoyer_alerte(
    actif: str, lettre: str, preset: str, direction: str,
    entry: float, tp_r: float, sl_r: float,
    lot: float, risque_eur: float, risque_pct: float,
    rr: float, age_min: int, lot_journal: float,
) -> int | None:
    """Envoie l'alerte Telegram avec boutons ✅ OUI et ❌ NON. Retourne le message_id."""
    prefixe   = "XAUUSD" if actif == "XAU/USD" else "BTC/USD"
    tf        = PRESET_TF.get(preset, "")
    nom_preset = PRESET_DISPLAY.get(preset, preset)
    cle        = cle_slot(actif, lettre)

    texte = (
        f"{prefixe} {pastille(direction)} {direction} {lot:.2f}\n"
        f"PE : {fmt_num(entry)}\n"
        f"SL : {fmt_num(sl_r)}\n"
        f"TP : {fmt_num(tp_r)}\n"
        f"Slot {lettre} · {nom_preset}"
    )

    clavier = {
        "inline_keyboard": [[
            {"text": "✅ OUI", "callback_data": f"oui:{cle}"},
            {"text": "❌ NON", "callback_data": f"non:{cle}"},
        ]]
    }

    try:
        res = await tg_post("sendMessage", {
            "chat_id":      TELEGRAM_CHAT,
            "text":         texte,
            "reply_markup": clavier,
        })
        return res["result"]["message_id"]
    except Exception as e:
        log.error(f"❌ Erreur envoi alerte Telegram : {e}")
        return None


# ============================================================
# LOGIQUE PRINCIPALE — UNE PASSE
# ============================================================

# ============================================================
# FERMETURE AUTOMATIQUE (résultat Prysm) + JOURNAL
# ============================================================

def _num(txt: str) -> float:
    return float(txt.replace(",", ""))


def _paris(iso_utc: str | None) -> str:
    """ISO UTC naïf -> 'YYYY-MM-DDTHH:MM' en heure de Paris (champ datetime-local)."""
    from zoneinfo import ZoneInfo
    from datetime import timezone
    try:
        d = datetime.fromisoformat(iso_utc) if iso_utc else datetime.utcnow()
    except Exception:
        d = datetime.utcnow()
    return d.replace(tzinfo=timezone.utc).astimezone(ZoneInfo("Europe/Paris")).strftime("%Y-%m-%dT%H:%M")


def parser_carte_signal(texte: str) -> dict | None:
    t = re.sub(r"\s+", " ", texte)
    m = re.search(r"(XAUUSD|BTCUSD|US100)\s+Direction\s+(BUY|SELL)\s+\d+\s+Entry\s+([\d,\.]+)\s+TP\s+([\d,\.]+)\s+SL\s+([\d,\.]+)\s*(TP HIT|SL HIT|EXPIRED)?", t)
    if not m:
        return None
    return {"actif": m.group(1), "direction": m.group(2), "entry": _num(m.group(3)),
            "tp": _num(m.group(4)), "sl": _num(m.group(5)), "resultat": m.group(6)}


async def lire_resultats_signaux(page: Page) -> list[dict]:
    """Lit /signals : une entrée par signal (id, actif, direction, entry, tp, sl, résultat)."""
    await page.goto(SITE_URL + "signals", wait_until="domcontentloaded", timeout=20_000)
    await page.wait_for_timeout(2500)
    cartes = await page.evaluate("""() => [...document.querySelectorAll('a[href^="/signals/"]')].map(a => {
        let el = a;
        while (el.parentElement && el.parentElement.querySelectorAll('a[href^="/signals/"]').length === 1) el = el.parentElement;
        return {href: a.getAttribute('href'), text: el.innerText};
    })""")
    sortie, vus = [], set()
    for c in cartes:
        sid = c["href"].split("/signals/")[-1].strip()
        if sid in vus:
            continue
        vus.add(sid)
        d = parser_carte_signal(c["text"])
        if d:
            d["id"] = sid
            sortie.append(d)
    return sortie


def trouver_signal(cle: str, slot: dict, signaux: list[dict]) -> dict | None:
    if slot.get("signal_id"):
        for sg in signaux:
            if sg["id"] == slot["signal_id"]:
                return sg
    actif = "XAUUSD" if cle.startswith("XAU") else "BTCUSD"
    for sg in signaux:
        if sg["actif"] != actif or sg["direction"] != slot.get("direction"):
            continue
        tol = max(5.0, sg["entry"] * 0.0003)
        if (abs(sg["entry"] - (slot.get("pe_signal") or slot["entry"])) <= tol and abs(sg["tp"] - slot["tp"]) <= tol * 3
                and abs(sg["sl"] - slot["sl"]) <= tol * 3):
            return sg
    return None


def calcul_resultat(cle: str, slot: dict, issue: str) -> tuple[float, float, float]:
    """Retourne (sortie, R, P&L en $) avec les niveaux réellement posés (TP/SL du slot)."""
    entry, tp, sl, lot = slot["entry"], slot["tp"], slot["sl"], slot["lot"]
    sortie = tp if issue == "TP" else sl
    sens = 1 if slot["direction"] == "BUY" else -1
    pts = (sortie - entry) * sens
    risque = abs(entry - sl) or 1e-9
    taille = 100 if cle.startswith("XAU") else 1
    return sortie, pts / risque, pts * lot * taille


SEL_EDIT = 'button[aria-label="Edit trade"], button[title="Edit trade"]'


async def lire_lignes_journal(page: Page, max_pages: int = 6) -> list[dict]:
    """Lignes du journal sur toutes les pages : page (p), index du crayon (i), lien signal, entrée, sortie, ouvert ?"""
    await page.goto(SITE_URL + "journal", wait_until="domcontentloaded", timeout=20_000)
    await page.wait_for_timeout(2500)
    lignes, vus = [], set()
    for p in range(max_pages):
        brut = await page.evaluate("""(sel) => [...document.querySelectorAll(sel)].map((b, i) => {
            let el = b;
            for (let k = 0; k < 8 && el.parentElement; k++) {
                el = el.parentElement;
                if (el.querySelectorAll(sel).length === 1 && /XAUUSD|BTCUSD/.test(el.innerText)) break;
            }
            const a = el.querySelector('a[href^="/signals/"]');
            return {i, texte: el.innerText.replace(/\\s+/g, ' '), href: a ? a.getAttribute('href') : ''};
        })""", SEL_EDIT)
        signature = "|".join(b["texte"] for b in brut)
        if not brut or signature in vus:
            break
        vus.add(signature)
        for b in brut:
            m = re.search(r"(BUY|SELL)\s+([\d,\.]+)\s*→\s*([\d,\.]+|—)(.*)$", b["texte"])
            if not m:
                continue
            reste = m.group(4) or ""
            mi = re.search(r"\b(WIN|LOSS|BE|BREAKEVEN|OPEN)\b", reste)
            mr = re.search(r"(-?\d+(?:\.\d+)?)R\b", reste)
            mp = re.search(r"([+\-]\$[\d,\.]+)", reste)
            md = re.match(r"\s*([A-Z][a-z]{2}) (\d{1,2}), (\d{2})", b["texte"])
            try:
                dt = datetime.strptime(f"{md.group(1)} {md.group(2)} 20{md.group(3)}", "%b %d %Y") if md else None
            except Exception:
                dt = None
            lignes.append({"p": p, "i": b["i"], "sid": b["href"].split("/signals/")[-1] if b["href"] else "",
                           "direction": m.group(1), "entry": _num(m.group(2)),
                           "ouvert": m.group(3) == "—", "actif": "XAUUSD" if "XAUUSD" in b["texte"] else "BTCUSD",
                           "issue": mi.group(1) if mi else "", "r": mr.group(1) if mr else "",
                           "pnl": mp.group(1) if mp else "", "date": dt})
        suivant = page.get_by_role("button", name="Next page")
        if await suivant.count() == 0 or not await suivant.first.is_enabled():
            break
        await suivant.first.click(timeout=5_000)
        await page.wait_for_timeout(1200)
    return lignes


def trouver_ligne(lignes: list[dict], cle: str, sid: str | None, direction: str, entry: float) -> dict | None:
    for l in lignes:
        if sid and l["sid"] == sid:
            return l
    actif = "XAUUSD" if cle.startswith("XAU") else "BTCUSD"
    proches = [l for l in lignes if l["actif"] == actif and l["direction"] == direction
               and abs(l["entry"] - entry) <= max(1.5, entry * 0.0006)]
    return min(proches, key=lambda l: abs(l["entry"] - entry)) if proches else None


async def _editer_ligne(page: Page, index: int, champs: dict[str, str], p: int = 0) -> bool:
    """Va à la page p du journal, ouvre le crayon de la ligne, remplit/vide les champs (libellé -> valeur) et enregistre."""
    await page.goto(SITE_URL + "journal", wait_until="domcontentloaded", timeout=20_000)
    await page.wait_for_timeout(2500)
    for _ in range(p):
        await page.get_by_role("button", name="Next page").first.click(timeout=5_000)
        await page.wait_for_timeout(1200)
    await page.locator(SEL_EDIT).nth(index).click(timeout=8_000)
    await page.wait_for_timeout(900)
    for libelle, valeur in champs.items():
        await page.get_by_label(libelle, exact=True).fill(valeur)
    await page.get_by_role("button", name=re.compile(r"save changes", re.I)).click(timeout=8_000)
    await page.wait_for_timeout(1500)
    return await page.get_by_label("Position size", exact=True).count() == 0


async def ajouter_au_journal(page: Page, cle: str, slot: dict, sortie: float) -> bool:
    """Crée l'entrée via « Log trade » (seulement si Prysm n'en a pas déjà une)."""
    try:
        await page.goto(SITE_URL + "journal", wait_until="domcontentloaded", timeout=20_000)
        await page.wait_for_timeout(2000)
        await page.locator("button", has_text=re.compile(r"^\s*log trade\s*$", re.I)).first.click(timeout=8_000)
        await page.wait_for_timeout(800)
        actif = "XAUUSD" if cle.startswith("XAU") else "BTCUSD"
        taille = slot["lot"] * (100 if cle.startswith("XAU") else 1)
        await page.get_by_label("Asset", exact=True).fill(actif)
        await page.get_by_role("button", name=slot["direction"], exact=True).click()
        await page.get_by_label("Position size", exact=True).fill(str(round(taille, 2)))
        await page.get_by_label("Entry", exact=True).fill(str(slot["entry"]))
        if sortie is not None:
            await page.get_by_label("Exit", exact=True).fill(str(sortie))
        await page.get_by_label("Stop Loss", exact=True).fill(str(slot["sl"]))
        await page.get_by_label("Take Profit", exact=True).fill(str(slot["tp"]))
        await page.get_by_label("Opened at", exact=True).fill(_paris(slot.get("heure")))
        if sortie is not None:
            await page.get_by_label("Closed at", exact=True).fill(_paris(None))
        await page.get_by_label("Setup", exact=True).fill(f"{PRESET_DISPLAY.get(slot.get('preset'), slot.get('preset'))} (bot)")
        await page.get_by_role("button", name=re.compile(r"^\s*log trade\s*$", re.I)).last.click(timeout=8_000)
        await page.wait_for_timeout(2000)
        # vérification : on relit le journal et on cherche la ligne créée (le formulaire peut rester affiché)
        lignes = await lire_lignes_journal(page)
        tol = max(1.0, slot["entry"] * 0.0002)
        return any(l["actif"] == actif and l["direction"] == slot["direction"] and abs(l["entry"] - slot["entry"]) <= tol
                   for l in lignes)
    except Exception as e:
        log.warning(f"   ⚠️ Journal : ajout impossible ({e})")
        return False


async def journal_cloturer(page: Page, cle: str, slot: dict, sortie: float) -> str:
    """Journal à jour après une fermeture auto : 'deja' | 'maj' | 'ajoute' | 'echec'."""
    try:
        lignes = await lire_lignes_journal(page)
        l = trouver_ligne(lignes, cle, slot.get("signal_id"), slot["direction"], slot["entry"])
        if not l:
            # PE du signal ≠ prix réellement rempli : on prend la ligne OUVERTE la plus proche (tolérance 0,3 %)
            actif = "XAUUSD" if cle.startswith("XAU") else "BTCUSD"
            # on ne prend jamais une ligne liée à un AUTRE signal Prysm
            proches = [x for x in lignes if x["ouvert"] and x["actif"] == actif and x["direction"] == slot["direction"]
                       and (not x["sid"] or x["sid"] == slot.get("signal_id"))
                       and abs(x["entry"] - slot["entry"]) <= slot["entry"] * 0.003]
            l = min(proches, key=lambda x: abs(x["entry"] - slot["entry"])) if proches else None
        if l and not l["ouvert"]:
            return "deja"            # Prysm a déjà clôturé l'entrée
        if l and l["ouvert"]:
            ok = await _editer_ligne(page, l["i"], {"Exit": str(sortie), "Closed at": _paris(None)}, l.get("p", 0))
            return "maj" if ok else "echec"
        return "ajoute" if await ajouter_au_journal(page, cle, slot, sortie) else "echec"
    except Exception as e:
        log.warning(f"   ⚠️ Journal : mise à jour impossible ({e})")
        return "echec"


async def journal_rouvrir(page: Page, item: dict) -> bool:
    """Annulation : crayon -> vide la sortie (et l'heure de clôture) -> enregistrer = le trade redevient OPEN."""
    try:
        lignes = await lire_lignes_journal(page)
        l = trouver_ligne(lignes, item["cle"], item.get("sid"), item["direction"], item["entry"])
        if not l:
            log.warning("   ⚠️ Journal : entrée à rouvrir introuvable (rien à faire)")
            return True
        if l["ouvert"]:
            return True
        return await _editer_ligne(page, l["i"], {"Exit": "", "Closed at": ""}, l.get("p", 0))
    except Exception as e:
        log.warning(f"   ⚠️ Journal : réouverture impossible ({e})")
        return False


async def fermer_via_journal(page: Page, etat: dict, expires: set) -> None:
    """Libère les slots dont la ligne du journal Prysm est déjà clôturée (trade fermé sur MT5 puis noté dans le journal),
    et prévient une seule fois quand Prysm a expiré le signal d'un trade encore ouvert."""
    ouverts = [(c, sl) for c, sl in etat["slots"].items() if sl["etat"] == "OUVERT" and sl.get("entry")]
    if not ouverts:
        return
    try:
        lignes = await lire_lignes_journal(page)
    except Exception as e:
        log.warning(f"⚠️ Lecture du journal impossible : {e}")
        return
    for cle, slot in ouverts:
        try:
            debut = datetime.fromisoformat(slot["heure"]).date() - timedelta(days=1)
        except Exception:
            debut = None
        # signaux Prysm appartenant à un AUTRE slot (ouvert ou fermé récemment) : jamais utilisés pour celui-ci
        autres = set()
        for c2, s2 in etat["slots"].items():
            if c2 != cle and s2.get("signal_id"):
                autres.add(s2["signal_id"])
        for c2, f2 in (etat.get("fermetures_auto") or {}).items():
            if c2 != cle:
                autres.update(x for x in (f2.get("sid"), f2.get("prysm_id")) if x)
        cand = [l for l in lignes
                if (debut is None or l.get("date") is None or l["date"].date() >= debut or l["ouvert"])
                and (not l["sid"] or l["sid"] not in autres or l["sid"] == slot.get("signal_id"))]
        l = trouver_ligne(cand, cle, slot.get("signal_id"), slot["direction"], slot["entry"])
        if not l and slot.get("pe_signal"):
            l = trouver_ligne(cand, cle, slot.get("signal_id"), slot["direction"], slot["pe_signal"])
        actif_txt = "XAUUSD" if cle.startswith("XAU") else "BTC/USD"
        nom = nom_lisible_slot(cle, slot)
        if l and not l["ouvert"]:
            issue = l.get("issue") or "fermé"
            emoji = "✅" if issue == "WIN" else ("❌" if issue == "LOSS" else "➖")
            log.info(f"🏁 {cle} : clôturé dans le journal ({issue}) - fermeture automatique")
            texte = (f"{emoji} {actif_txt} {slot['direction']} {slot['lot']:.2f} - {issue} (journal)\n{nom}\n"
                     f"PE : {fmt_num(slot['entry'])}\nSL : {fmt_num(slot['sl'])}\nTP : {fmt_num(slot['tp'])}")
            mid = None
            try:
                res = await tg_post("sendMessage", {
                    "chat_id": TELEGRAM_CHAT, "text": texte,
                    "reply_markup": clavier_fermeture(cle),
                })
                mid = res["result"]["message_id"]
            except Exception as e:
                log.error(f"❌ Envoi notification fermeture (journal) : {e}")
            etat.setdefault("fermetures_auto", {})[cle] = {
                "slot": copy.deepcopy({k: v for k, v in slot.items() if k not in ("anciennes_alertes", "signaux_connus")}),
                "message_id": mid, "entry": slot["entry"], "exit": None, "journal": True,
                "sid": slot.get("signal_id") or l.get("sid"), "direction": slot["direction"],
            }
            liberer_slot(slot)
            mettre_en_pause(etat, cle)
        elif cle in expires and not slot.get("expire_notifie"):
            slot["expire_notifie"] = True
            log.info(f"⌛ {cle} : signal expiré chez Prysm, trade encore ouvert dans le journal - notification unique")
            try:
                await tg_post("sendMessage", {
                    "chat_id": TELEGRAM_CHAT,
                    "text": f"⌛ {actif_txt} {slot['direction']} {slot['lot']:.2f} - signal expiré chez Prysm\n{nom}\nSi ce trade est fermé, libère le slot (ou /liberer {cle} PRIX pour noter la sortie dans le journal).",
                    "reply_markup": {"inline_keyboard": [[{"text": "🔓 Libérer le slot", "callback_data": f"ferme:{cle}"}]]},
                })
            except Exception as e:
                log.warning(f"⚠️ Notification d'expiration impossible : {e}")


def file_journal_ouverture(etat: dict, cle: str, slot: dict) -> None:
    """À l'ouverture d'un trade : ligne OPEN à créer dans le journal Prysm (bouton « I took this trade »)."""
    etat.setdefault("journal_a_ouvrir", []).append({
        "cle": cle, "sid": slot.get("signal_id"),
        "slot": {k: slot.get(k) for k in ("direction", "entry", "sl", "tp", "lot", "heure", "preset", "signal_id")}})


async def journal_ouvrir(page: Page, item: dict) -> bool:
    """Crée la ligne OPEN : via « I took this trade » sur la page du signal (lien Prysm), sinon « Log trade »."""
    cle, slot, sid = item["cle"], item["slot"], item.get("sid")
    try:
        lignes = await lire_lignes_journal(page)
        if sid and any(l["sid"] == sid for l in lignes):
            return True
        actif = "XAUUSD" if cle.startswith("XAU") else "BTCUSD"
        if any(l["ouvert"] and l["actif"] == actif and l["direction"] == slot["direction"]
               and abs(l["entry"] - slot["entry"]) <= max(1.0, slot["entry"] * 0.0003) for l in lignes):
            return True              # une ligne OPEN correspondante existe déjà : pas de doublon
        if not sid:
            return await ajouter_au_journal(page, cle, slot, None)
        await page.goto(SITE_URL + f"signals/{sid}", wait_until="domcontentloaded", timeout=20_000)
        try:
            await page.wait_for_load_state("networkidle", timeout=15_000)    # le bouton réagit seulement une fois la page chargée
        except Exception:
            pass
        await page.wait_for_timeout(1500)
        # on attend le bouton OU la mention « In my journal » (signal déjà dans le journal : plus de bouton)
        try:
            await page.wait_for_function(
                "() => /I took this trade|In my journal/i.test(document.body.innerText)", timeout=20_000)
        except Exception:
            pass
        corps = await page.inner_text("body")
        if re.search(r"In my journal", corps, re.I) and not re.search(r"I took this trade", corps, re.I):
            log.info(f"   ℹ️ {cle} : le signal est déjà dans le journal Prysm")
            return True
        if not re.search(r"I took this trade", corps, re.I):
            log.warning(f"   ⚠️ {cle} : bouton « I took this trade » introuvable - ligne créée via « Log trade » (sans lien Prysm)")
            return await ajouter_au_journal(page, cle, slot, None)
        bouton = page.get_by_role("button", name=re.compile(r"I took this trade", re.I)).first
        # champs sans attribut type (= texte par défaut) : « input[type=text] » ne les attrape pas
        champs = page.locator("input:not([type]), input[type=text]")
        for _essai in range(4):
            if await champs.count() < 2:                     # formulaire pas encore ouvert
                await bouton.click(timeout=15_000)
            try:
                await champs.nth(1).wait_for(state="visible", timeout=6_000)
                break
            except Exception:
                await page.wait_for_timeout(2000)
        else:
            raise RuntimeError("formulaire « I took this trade » non ouvert")
        await page.wait_for_timeout(500)
        taille = slot["lot"] * (100 if cle.startswith("XAU") else 1)
        await champs.nth(0).fill(str(slot["entry"]))
        await champs.nth(1).fill(str(round(taille, 2)))
        await page.get_by_role("button", name=re.compile(r"add to journal", re.I)).first.click(timeout=8_000)
        for _verif in range(3):                 # la ligne peut mettre quelques secondes à apparaître
            await page.wait_for_timeout(2500)
            lignes = await lire_lignes_journal(page)
            if any(l["sid"] == sid for l in lignes):
                return True
        return False
    except Exception as e:
        log.warning(f"   ⚠️ Journal : création de la ligne {cle} impossible ({e})")
        try:
            corps = await page.inner_text("body")
            i = corps.find("Back")
            apercu = corps[i if i >= 0 else 0:][:500].replace("\n", " | ")
            log.warning(f"   ↳ page vue par le bot : {page.url} - {apercu}")
        except Exception:
            pass
        return False


async def journal_modifier_pe(page: Page, item: dict) -> bool:
    """Met le vrai PE sur la ligne du journal (après /pe)."""
    try:
        lignes = await lire_lignes_journal(page)
        l = trouver_ligne(lignes, item["cle"], item.get("sid"), item["direction"], item["ancien"])
        if not l:
            l = trouver_ligne(lignes, item["cle"], item.get("sid"), item["direction"], item["entry"])
        if not l:
            return False
        if abs(l["entry"] - item["entry"]) < 0.005:
            return True
        return await _editer_ligne(page, l["i"], {"Entry": str(item["entry"])}, l.get("p", 0))
    except Exception as e:
        log.warning(f"   ⚠️ Journal : maj du PE impossible ({e})")
        return False


async def journal_en_attente(page: Page, etat: dict) -> None:
    """Lignes à ouvrir, PE à corriger, réouvertures (après Annuler) et clôtures demandées par « /liberer SLOT PRIX »."""
    for item in list(etat.get("journal_a_ouvrir") or []):
        ok = await journal_ouvrir(page, item)
        item["essais"] = item.get("essais", 0) + 1
        if not ok and item["essais"] < 4:
            continue
        etat["journal_a_ouvrir"].remove(item)
        txt = (f"ajouté au journal (PE {fmt_num(item['slot']['entry'])}, lot {item['slot']['lot']:.2f})" if ok
               else "NON ajouté au journal (à faire à la main : « I took this trade »)")
        log.info(f"📒 {item['cle']} : {txt}")
        try:
            await tg_post("sendMessage", {"chat_id": TELEGRAM_CHAT, "text": f"📒 {item['cle']} {txt}."})
        except Exception:
            pass
    for item in list(etat.get("journal_pe") or []):
        ok = await journal_modifier_pe(page, item)
        item["essais"] = item.get("essais", 0) + 1
        if not ok and item["essais"] < 4:
            continue
        etat["journal_pe"].remove(item)
        txt = f"PE {fmt_num(item['entry'])} mis dans le journal" if ok else "PE NON mis à jour dans le journal (à faire à la main)"
        log.info(f"📒 {item['cle']} : {txt}")
        try:
            await tg_post("sendMessage", {"chat_id": TELEGRAM_CHAT, "text": f"📒 {item['cle']} : {txt}."})
        except Exception:
            pass
    for item in list(etat.get("journal_a_rouvrir") or []):
        if await journal_rouvrir(page, item):
            etat["journal_a_rouvrir"].remove(item)
            log.info("📒 Entrée du journal rouverte (fermeture annulée)")
    for item in list(etat.get("journal_a_cloturer") or []):
        statut = await journal_cloturer(page, item["cle"], item["slot"], item["sortie"])
        item["essais"] = item.get("essais", 0) + 1
        if statut == "echec" and item["essais"] < 4:
            log.warning(f"   ⚠️ Journal : clôture de {item['cle']} échouée (essai {item['essais']}/4)")
            continue
        etat["journal_a_cloturer"].remove(item)
        txt = {"maj": "journal mis à jour", "ajoute": "ligne ajoutée au journal",
               "deja": "ligne déjà clôturée, rien changé"}.get(statut, "journal NON mis à jour (à faire à la main)")
        log.info(f"📒 {item['cle']} : {txt}")
        try:
            await tg_post("sendMessage", {"chat_id": TELEGRAM_CHAT,
                                          "text": f"📒 {item['cle']} sortie {fmt_num(item['sortie'])} : {txt}."})
        except Exception:
            pass


async def verifier_fermetures(page: Page, etat: dict) -> None:
    """Libère les slots dont Prysm indique TP HIT / SL HIT, prévient sur Telegram et met le journal à jour."""
    # 0. journal : réouvertures (« Annuler ») et clôtures (« /liberer SLOT PRIX »)
    await journal_en_attente(page, etat)

    ouverts = [(c, sl) for c, sl in etat["slots"].items() if sl["etat"] == "OUVERT" and sl.get("entry")]
    if not ouverts:
        return
    expires: set = set()
    try:
        signaux = await lire_resultats_signaux(page)
    except Exception as e:
        log.warning(f"⚠️ Lecture des résultats Prysm impossible : {e}")
        signaux = []

    log.info(f"🔎 Résultats Prysm lus : {len(signaux)} signal(s) sur /signals")
    for cle, slot in ouverts:
        sg = trouver_signal(cle, slot, signaux)
        if not sg:
            log.info(f"   ❔ {cle} : aucun signal Prysm correspondant (entrée {slot.get('entry')}, {slot.get('direction')})")
            continue
        if sg["id"] in (etat.get("signaux_ignores") or []):
            log.info(f"   🙈 {cle} : signal Prysm {sg['id'][:8]} ignoré (fermeture annulée par toi)")
            continue
        if sg["resultat"] not in ("TP HIT", "SL HIT"):
            log.info(f"   ⏳ {cle} : signal trouvé, résultat = {sg['resultat'] or 'en cours'}")
            if sg["resultat"] == "EXPIRED":
                expires.add(cle)
            continue
        issue = "TP" if sg["resultat"] == "TP HIT" else "SL"
        sortie, r_mult, pnl = calcul_resultat(cle, slot, issue)
        log.info(f"🏁 {cle} : {sg['resultat']} (R={r_mult:+.2f}, ≈{pnl:+.0f}$) — fermeture automatique")

        statut_journal = await journal_cloturer(page, cle, slot, sortie)
        ok_journal = statut_journal != "echec"
        nom = nom_lisible_slot(cle, slot)
        actif_txt = "XAUUSD" if cle.startswith("XAU") else "BTC/USD"
        texte = (f"{'✅' if issue == 'TP' else '❌'} {actif_txt} {slot['direction']} {slot['lot']:.2f} - {sg['resultat']}\n"
                 f"{nom}\n"
                 f"PE : {fmt_num(slot['entry'])}\n"
                 f"SL : {fmt_num(slot['sl'])}\n"
                 f"TP : {fmt_num(slot['tp'])}")
        if not ok_journal:
            texte += "\n⚠️ Journal non mis à jour (à faire à la main)"
        mid = None
        try:
            res = await tg_post("sendMessage", {
                "chat_id": TELEGRAM_CHAT, "text": texte,
                "reply_markup": clavier_fermeture(cle),
            })
            mid = res["result"]["message_id"]
        except Exception as e:
            log.error(f"❌ Envoi notification fermeture : {e}")

        etat.setdefault("fermetures_auto", {})[cle] = {
            "slot": copy.deepcopy({k: v for k, v in slot.items() if k not in ("anciennes_alertes", "signaux_connus")}),
            "message_id": mid, "entry": slot["entry"], "exit": sortie, "journal": ok_journal,
            "sid": slot.get("signal_id"), "prysm_id": sg["id"], "direction": slot["direction"],
        }
        liberer_slot(slot)
        mettre_en_pause(etat, cle)

    await fermer_via_journal(page, etat, expires)


async def reouvrir_journal_seul(etat: dict) -> None:
    """Mode clics : après un « Annuler », connexion rapide à Prysm pour rouvrir la ligne du journal."""
    log.info("📒 Mise à jour du journal en attente - connexion à Prysm")
    async with async_playwright() as pw:
        args = ["--no-sandbox", "--disable-dev-shm-usage", "--disable-gpu"]
        try:
            browser = await pw.chromium.launch(headless=True, args=args)
        except Exception:
            # mode clics : le workflow n'installe pas Chromium -> on l'installe ici, seulement dans ce cas rare
            log.info("⬇️ Chromium absent (mode clics) - installation, environ 1 minute")
            await asyncio.to_thread(subprocess.run, ["playwright", "install", "--with-deps", "chromium"], check=False)
            browser = await pw.chromium.launch(headless=True, args=args)
        context = await browser.new_context(
            viewport={"width": 1280, "height": 800}, timezone_id="Europe/Paris", locale="en-US",
            user_agent=("Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"),
        )
        page = await context.new_page()
        try:
            if not await se_connecter(page):
                log.warning("⚠️ Connexion Prysm impossible - réouverture reportée au prochain run")
                return
            await journal_en_attente(page, etat)
        finally:
            await browser.close()


async def main() -> None:
    if DRY_RUN:
        log.info("🧪 MODE DRY_RUN — aucune demande de signal ni écriture d'état")

    # 1. Charger l'état persistant
    etat = charger_etat()

    # 2. Traiter les updates Telegram (confirmations, refus, fermetures)
    await maj_menu_telegram(etat)
    await traiter_updates_telegram(etat)

    if MODE_CLICS:
        log.info("⚡ Mode clics : pas de demande de signal")
        if (etat.get("journal_a_rouvrir") or etat.get("journal_a_cloturer") or etat.get("journal_a_ouvrir") or etat.get("journal_pe")) and not DRY_RUN:
            try:
                await reouvrir_journal_seul(etat)
            except Exception as e:
                log.warning(f"⚠️ Réouverture du journal impossible ce run ({e}) - réessai au prochain run complet")
        sauvegarder_etat(etat)
        return

    # 3. Abandonner les slots ALERTÉS sans confirmation (passage suivant = abandon)
    for cle, slot in etat["slots"].items():
        if slot["etat"] == "ALERTÉ":
            try:
                age_min = (datetime.utcnow() - datetime.fromisoformat(slot["heure"])).total_seconds() / 60
            except Exception:
                age_min = 9999
            if age_min < DUREE_ALERTE_MIN:
                log.info(f"⏳ Slot {cle} ALERTÉ depuis {age_min:.0f} min — en attente de ta réponse")
                continue
            log.info(f"🕐 Slot {cle} ALERTÉ sans réponse depuis {age_min:.0f} min → retour à LIBRE")
            liberer_slot(slot, garder_alerte=True)
            mettre_en_pause(etat, cle)
            if slot["anciennes_alertes"]:
                mid = list(slot["anciennes_alertes"])[-1]
                try:
                    await tg_post("editMessageReplyMarkup", {
                        "chat_id": TELEGRAM_CHAT, "message_id": int(mid),
                        "reply_markup": {"inline_keyboard": [[
                            {"text": "⌛ Expiré", "callback_data": "noop"}]]},
                    })
                    slot["anciennes_alertes"].pop(mid, None)
                except Exception as e:
                    log.warning(f"⚠️ Impossible de marquer l'alerte expirée : {e}")

    # 4. Identifier les slots libres à traiter selon le jour de la semaine
    jour        = datetime.utcnow().weekday()   # 0=lundi … 6=dimanche
    est_semaine = jour < 5
    log.info("📋 États des slots : " + " | ".join(
        f"{k}={v['etat']}" + (f"({v.get('preset')}/{v.get('direction')})" if v['etat'] != 'LIBRE' else "")
        for k, v in etat["slots"].items()))

    slots_a_traiter = []
    for actif, lettre, prefs in SLOTS_DEF:
        if actif == "XAU/USD" and not est_semaine:
            continue  # XAU/USD uniquement en semaine
        cle = cle_slot(actif, lettre)
        if etat["slots"][cle]["etat"] == "LIBRE":
            if en_pause(etat, cle):
                log.info(f"⏸️ Slot {cle} en pause (refus/expiration récente) — pas de demande de signal")
                continue
            slots_a_traiter.append((actif, lettre, prefs, cle))

    a_verifier = any(sl["etat"] == "OUVERT" for sl in etat["slots"].values()) or bool(etat.get("journal_a_rouvrir")) or bool(etat.get("journal_a_cloturer")) or bool(etat.get("journal_a_ouvrir")) or bool(etat.get("journal_pe"))
    if not slots_a_traiter and not a_verifier:
        log.info("✅ Aucun slot libre à traiter — fin de passe")
        sauvegarder_etat(etat)
        return

    log.info(f"🔍 {len(slots_a_traiter)} slot(s) libre(s) à traiter")

    # --- Mode DRY_RUN ---
    if DRY_RUN:
        lignes = []
        for actif, lettre, prefs, cle in slots_a_traiter:
            prefs_str = " > ".join(PRESET_DISPLAY[p] for p in prefs)
            lignes.append(f"• Slot {cle} ({actif}) : {prefs_str}")
        try:
            await tg_post("sendMessage", {
                "chat_id": TELEGRAM_CHAT,
                "text": "[TEST] Passe DRY_RUN\n" + "\n".join(lignes),
            })
        except Exception as e:
            log.error(f"❌ Telegram DRY_RUN : {e}")
        return  # Pas d'écriture d'état en DRY_RUN

    # 5. Récupérer le taux EUR/USD
    eurusd = await obtenir_eurusd()

    # 6. Lancer Playwright
    async with async_playwright() as pw:
        browser = await pw.chromium.launch(
            headless=True,
            args=["--no-sandbox", "--disable-dev-shm-usage", "--disable-gpu"],
        )
        context = await browser.new_context(
            viewport={"width": 1280, "height": 800},
            timezone_id="Europe/Paris",
            locale="en-US",
            user_agent=(
                "Mozilla/5.0 (X11; Linux x86_64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/120.0.0.0 Safari/537.36"
            ),
        )
        page = await context.new_page()

        if not await se_connecter(page):
            log.critical("🛑 Connexion impossible — arrêt")
            await browser.close()
            sauvegarder_etat(etat)
            sys.exit(1)

        # Fermetures automatiques (résultat Prysm) + journal
        await verifier_fermetures(page, etat)

        # retour sur l'accueil (l'Agent brain y est, pas sur /signals)
        try:
            await page.goto(SITE_URL, wait_until="domcontentloaded", timeout=20_000)
            await page.wait_for_timeout(2000)
        except Exception as e:
            log.warning(f"⚠️ Retour à l'accueil impossible : {e}")

        # Lecture du brain par actif (une seule fois par actif)
        checklist_cache: dict[str, dict[str, bool]] = {}

        for actif, lettre, prefs, cle in slots_a_traiter:
            if actif not in checklist_cache:
                log.info(f"📖 Lecture Setup Checklist — {actif}")
                checklist_cache[actif] = await lire_setup_checklist(page, actif)

            fired = checklist_cache[actif]
            slot  = etat["slots"][cle]

            # Choisir le premier preset fired dans l'ordre de préférence
            signal_accepte: dict | None = None
            for preset in prefs:
                if not fired.get(preset, False):
                    log.info(f"   {PRESET_DISPLAY[preset]} : non fired — ignoré")
                    continue

                if actif in ACTIFS_BLOQUES:
                    log.info(f"   {PRESET_DISPLAY[preset]} : ignoré (signal déjà actif sur {actif} côté Prysm)")
                    continue
                log.info(f"   Tentative : {PRESET_DISPLAY[preset]}")
                signal = await demander_signal_preset(
                    page, actif, preset, slot.get("signaux_connus", [])
                )
                if signal:
                    signal_accepte = signal
                    break

            if not signal_accepte:
                log.info(f"   Aucun signal valide pour le slot {cle}")
                continue

            # Arrondir TP et SL (PE jamais arrondi)
            tp_r = arrondir_niveau(actif, signal_accepte["direction"], signal_accepte["tp"])
            sl_r = arrondir_niveau(actif, signal_accepte["direction"], signal_accepte["sl"])

            # Calculer le lot et le risque réel
            lot, risque_eur, risque_pct, lot_journal = calculer_lot(
                actif, signal_accepte["direction"], signal_accepte["entry"], sl_r, eurusd
            )

            # R:R
            dist_tp = abs(signal_accepte["entry"] - tp_r)
            dist_sl = abs(signal_accepte["entry"] - sl_r)
            rr = dist_tp / dist_sl if dist_sl > 0 else 0.0

            # Envoyer l'alerte Telegram
            msg_id = await envoyer_alerte(
                actif, lettre, signal_accepte["preset"],
                signal_accepte["direction"], signal_accepte["entry"],
                tp_r, sl_r, lot, risque_eur, risque_pct, rr,
                signal_accepte["age_min"], lot_journal,
            )

            if msg_id:
                # Passer le slot à ALERTÉ et enregistrer l'ID
                slot.update({
                    "etat":       "ALERTÉ",
                    "preset":     signal_accepte["preset"],
                    "signal_id":  signal_accepte["id"],
                    "direction":  signal_accepte["direction"],
                    "entry":      signal_accepte["entry"],
                    "tp":         tp_r,
                    "sl":         sl_r,
                    "lot":        lot,
                    "heure":      datetime.utcnow().isoformat(),
                    "message_id": msg_id,
                })
                sig_id = signal_accepte.get("id")
                if sig_id and sig_id not in slot["signaux_connus"]:
                    slot["signaux_connus"].append(sig_id)
                log.info(f"🔔 Slot {cle} → ALERTÉ")
            else:
                log.error(f"❌ Échec envoi alerte — slot {cle} reste LIBRE")

        await browser.close()

    # 7. Sauvegarder l'état final
    sauvegarder_etat(etat)
    log.info("✅ Passe terminée")


if __name__ == "__main__":
    asyncio.run(main())
