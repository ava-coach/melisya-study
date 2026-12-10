import os
import json
import base64
import urllib.parse
import urllib.request
import urllib.error
from datetime import datetime, timezone
from io import BytesIO
from flask import Flask, render_template, request, jsonify, session, send_from_directory
from openai import OpenAI
from pypdf import PdfReader

app = Flask(__name__)
app.secret_key = os.environ.get("FLASK_SECRET_KEY", "melisya_study_secret_2026")

client = OpenAI(api_key=os.environ.get("OPENAI_API_KEY", ""))
SUPABASE_URL = os.environ.get("SUPABASE_URL", "").rstrip("/")
SUPABASE_KEY = os.environ.get("SUPABASE_KEY", "")
FREE_DAILY_LIMIT = 6

def sb_request(path, method="GET", payload=None):
    if not SUPABASE_URL or not SUPABASE_KEY:
        return None
    url = SUPABASE_URL + path
    headers = {
        "apikey": SUPABASE_KEY,
        "Authorization": f"Bearer {SUPABASE_KEY}",
        "Content-Type": "application/json",
        "Prefer": "resolution=merge-duplicates,return=representation"
    }
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=8) as resp:
            raw = resp.read().decode("utf-8")
            return json.loads(raw) if raw else {}
    except urllib.error.HTTPError as e:
        err_body = e.read().decode("utf-8", errors="ignore")
        try:
            return json.loads(err_body)
        except Exception:
            return {"error": err_body or str(e)}
    except Exception as e:
        return {"error": str(e)}

def get_user_profile(user_id):
    if not user_id or not SUPABASE_URL:
        return {}
    res = sb_request(f"/rest/v1/user_profiles?id=eq.{user_id}", "GET")
    return res[0] if isinstance(res, list) and len(res) > 0 else {}

def check_allowance():
    user = session.get("user")
    oggi = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    if not user or not SUPABASE_URL:
        usati = int(session.get("study_guest_msgs", 0))
        if usati >= 4:
            return False, "guest", 0
        return True, "guest", 4 - usati

    prof = get_user_profile(user["id"])
    piano = prof.get("plan") or "free"
    if piano in ("pro", "family"):
        return True, piano, 999

    ultima_data = str(prof.get("last_active_date") or "")
    conteggio = int(prof.get("daily_count") or 0)
    if ultima_data != oggi:
        conteggio = 0
    if conteggio >= FREE_DAILY_LIMIT:
        return False, "free", 0
    return True, "free", FREE_DAILY_LIMIT - conteggio

def record_usage():
    user = session.get("user")
    oggi = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    if not user or not SUPABASE_URL:
        usati = int(session.get("study_guest_msgs", 0)) + 1
        session["study_guest_msgs"] = usati
        return max(0, 4 - usati)

    prof = get_user_profile(user["id"])
    piano = prof.get("plan") or "free"
    ultima_data = str(prof.get("last_active_date") or "")
    conteggio = int(prof.get("daily_count") or 0)
    if ultima_data != oggi:
        conteggio = 0
    nuovo = conteggio + 1
    sb_request("/rest/v1/user_profiles", "POST", {
        "id": user["id"],
        "email": user["email"],
        "daily_count": nuovo,
        "last_active_date": oggi
    })
    return 999 if piano in ("pro", "family") else max(0, FREE_DAILY_LIMIT - nuovo)

def genera_audio(testo):
    if not testo:
        return ""
    try:
        speech = client.audio.speech.create(model="tts-1", voice="nova", input=testo[:800])
        b64 = base64.b64encode(speech.content).decode("utf-8")
        return f"data:audio/mp3;base64,{b64}"
    except Exception:
        return ""

@app.route("/")
def index():
    return render_template("index.html")

@app.route("/file/<path:filename>")
def serve_file(filename):
    if os.path.exists(os.path.join("static", filename)):
        return send_from_directory("static", filename)
    return send_from_directory(".", filename)

@app.route("/spiega", methods=["POST"])
def spiega():
    ok, piano, rimasti = check_allowance()
    if not ok:
        msg = "Hai esaurito le 4 domande gratuite da ospite! Accedi gratis o attiva Melisya Pro su melisya.app per studiare senza limiti." if piano == "guest" else "Hai raggiunto il limite giornaliero gratuito! Attiva Melisya Pro per spiegazioni e simulazioni illimitate."
        return jsonify({"errore": msg, "upgrade_required": True}), 403

    materia = (request.form.get("materia") or "Generale").strip()
    livello = (request.form.get("livello") or "Scuola Superiore").strip()
    modalita = (request.form.get("modalita") or "spiegazione").strip()
    domanda = (request.form.get("domanda") or "").strip()

    testo_allegato = ""
    img_data_url = None

    if "file" in request.files and request.files["file"].filename:
        f = request.files["file"]
        fname = f.filename.lower()
        raw = f.read()
        if fname.endswith(".pdf"):
            try:
                reader = PdfReader(BytesIO(raw))
                pagine = [p.extract_text() or "" for p in reader.pages[:6]]
                testo_allegato = "\n".join(pagine)[:4500]
            except Exception:
                testo_allegato = "[PDF non leggibile]"
        elif fname.endswith((".png", ".jpg", ".jpeg", ".webp")):
            mime = "image/png" if fname.endswith(".png") else "image/jpeg"
            img_data_url = f"data:{mime};base64,{base64.b64encode(raw).decode('utf-8')}"

    if not domanda and not testo_allegato and not img_data_url:
        return jsonify({"errore": "Scrivi una domanda oppure carica una foto o un PDF degli appunti."}), 400

    sys_prompt = (
        f"Sei Melisya Study, una tutor didattica AI chiara, paziente e rigorosa. "
        f"Materia: {materia}. Livello studente: {livello}. Modalità: {modalita}. "
        f"Regole didattiche:\n"
        f"- Se modalità è 'spiegazione': spiega il concetto o risolvi l'esercizio passo-passo con linguaggio chiaro, esempi concreti e parole chiave evidenziate.\n"
        f"- Se modalità è 'mappa': crea una mappa concettuale strutturata a punti gerarchici facile da memorizzare.\n"
        f"- Se modalità è 'interrogazione': fai UNA domanda d'esame/interrogazione mirata sull'argomento o valuta la risposta dello studente dando un voto (es. 8/10), punti forti e cosa ripassare.\n"
        f"- Restituisci SEMPRE e SOLO un JSON valido con 3 chiavi:\n"
        f'  "risposta": testo completo ben formattato,\n'
        f'  "sintesi_vocale": riassunto orale di 2-3 frasi chiare da leggere ad alta voce,\n'
        f'  "quiz": [{{"domanda": "...", "opzioni": ["A", "B", "C"], "corretta": 0}}]'
    )

    user_content = []
    testo_totale = domanda or "Analizza il materiale allegato e aiutami a studiarlo."
    if testo_allegato:
        testo_totale += f"\n\nTesto estratto dal PDF dello studente:\n{testo_allegato}"
    user_content.append({"type": "text", "text": testo_totale})
    if img_data_url:
        user_content.append({"type": "image_url", "image_url": {"url": img_data_url}})

    history = session.get("study_history", [])[-6:]
    messages = [{"role": "system", "content": sys_prompt}] + history + [{"role": "user", "content": user_content}]

    try:
        comp = client.chat.completions.create(
            model="gpt-4o-mini",
            messages=messages,
            response_format={"type": "json_object"},
            temperature=0.5
        )
        parsed = json.loads(comp.choices[0].message.content)
        risposta = parsed.get("risposta", "")
        sintesi = parsed.get("sintesi_vocale", "")
        quiz = parsed.get("quiz", [])

        history.append({"role": "user", "content": testo_totale[:1000]})
        history.append({"role": "assistant", "content": risposta[:1200]})
        session["study_history"] = history[-8:]

        rimasti = record_usage()
        audio_url = genera_audio(sintesi)
        return jsonify({
            "risposta": risposta,
            "quiz": quiz,
            "audio_url": audio_url,
            "rimasti": rimasti,
            "piano": piano
        })
    except Exception as e:
        return jsonify({"errore": f"Errore AI: {str(e)}"}), 500

@app.route("/auth/login", methods=["POST"])
def auth_login():
    data = request.get_json(silent=True) or {}
    email = (data.get("email") or "").strip().lower()
    password = data.get("password") or ""
    res = sb_request("/auth/v1/token?grant_type=password", "POST", {"email": email, "password": password})
    if isinstance(res, dict) and res.get("access_token") and res.get("user"):
        uid = res["user"]["id"]
        session["user"] = {"id": uid, "email": email}
        prof = get_user_profile(uid)
        return jsonify({"ok": True, "user": session["user"], "plan": prof.get("plan") or "free"})
    return jsonify({"errore": "Email o password non corretti."}), 401

@app.route("/auth/logout", methods=["POST"])
def auth_logout():
    session.pop("user", None)
    return jsonify({"ok": True})

@app.route("/auth/me", methods=["GET"])
def auth_me():
    user = session.get("user")
    if not user:
        return jsonify({"authenticated": False})
    prof = get_user_profile(user["id"])
    return jsonify({"authenticated": True, "user": user, "plan": prof.get("plan") or "free"})

if __name__ == "__main__":
    port = int(os.environ.get("PORT", 5000))
    app.run(host="0.0.0.0", port=port)
