import os
import json
import uuid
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
        speech = client.audio.speech.create(model="tts-1", voice="nova", input=testo[:900])
        b64 = base64.b64encode(speech.content).decode("utf-8")
        return f"data:audio/mp3;base64,{b64}"
    except Exception:
        return ""

@app.route("/")
def index():
    return render_template("index.html")

@app.route("/trascrivi_voce", methods=["POST"])
def trascrivi_voce():
    if "audio" not in request.files:
        return jsonify({"errore": "Audio mancante"}), 400
    f = request.files["audio"]
    mime = (f.mimetype or "").lower()
    orig = (f.filename or "").lower()
    ext = "mp4" if ("mp4" in mime or "aac" in mime or "m4a" in mime or orig.endswith((".mp4", ".m4a", ".aac"))) else ("ogg" if ("ogg" in mime or orig.endswith(".ogg")) else "webm")
    temp_path = f"/tmp/study_{uuid.uuid4().hex}.{ext}"
    f.save(temp_path)
    try:
        if os.path.getsize(temp_path) < 150:
            return jsonify({"errore": "Audio troppo breve"}), 400
        with open(temp_path, "rb") as af:
            tr = client.audio.transcriptions.create(model="whisper-1", file=af)
            return jsonify({"testo": (tr.text or "").strip()})
    except Exception as e:
        return jsonify({"errore": str(e)}), 500
    finally:
        if os.path.exists(temp_path):
            os.remove(temp_path)
@app.route("/file/<path:filename>")
def serve_file(filename):
    static_dir = os.path.join(app.root_path, "static")
    if os.path.exists(os.path.join(static_dir, filename)):
        return send_from_directory(static_dir, filename)
    return send_from_directory(app.root_path, filename)
@app.route("/favicon.ico")
def favicon():
    return serve_file("melisya_chiusa.png")
@app.route("/spiega", methods=["POST"])
def spiega():
    ok, piano, rimasti = check_allowance()
    if not ok:
        msg = "Hai esaurito le 4 domande gratuite da ospite! Registrati gratis o attiva Melisya Pro per studiare senza limiti." if piano == "guest" else "Hai raggiunto il limite giornaliero gratuito! Attiva Melisya Pro per spiegazioni e simulazioni illimitate."
        return jsonify({"errore": msg, "upgrade_required": True}), 403

    lingua_studio = (request.form.get("lingua_studio") or "Italian").strip()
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
        return jsonify({"errore": "Scrivi o detta una domanda, oppure carica una foto o un PDF."}), 400

    sys_prompt = (
        f"Sei Melisya, una tutor AI empatica, chiara e rigorosa. "
        f"Lingua in cui devi rispondere e insegnare: {lingua_studio}. "
        f"Materia: {materia}. Livello studente: {livello}. Modalità: {modalita}. "
        f"Regole didattiche:\n"
        f"- Rispondi interamente in {lingua_studio}.\n"
        f"- Se modalità è 'spiegazione': spiega il concetto o risolvi l'esercizio passo-passo con chiarezza, esempi concreti e struttura ordinata (senza simboli inutili per screen reader).\n"
        f"- Se modalità è 'mappa': scrivi in 'risposta' una brevissima introduzione di 1-2 frasi e compila obbligatoriamente l'oggetto 'mappa' con 'centro' (titolo + emoji) e 'nodi' (lista di 4-6 rami ciascuno con 'icona' emoji, 'titolo' breve e 'punti' lista di 2-3 parole chiave).\n"
        f"- Se modalità è 'interrogazione': poni UNA domanda d'esame/interrogazione mirata oppure valuta la risposta dello studente dando voto, punti forti e lacune.\n"
        f"- Restituisci SEMPRE e SOLO un JSON valido con queste 4 chiavi esatte:\n"
        f'  "risposta": "testo completo",\n'
        f'  "sintesi_vocale": "riassunto orale di 2-3 frasi chiare in {lingua_studio} da leggere ad alta voce",\n'
        f'  "mappa": null se modalita non e "mappa", altrimenti oggetto con chiavi "centro" e "nodi",\n'
        f'  "quiz": [] se modalita e "mappa" o "interrogazione", altrimenti lista di ESATTAMENTE 5 oggetti diversi tra loro (ciascuno con chiavi "domanda", "opzioni" di 3 scelte, "corretta" indice 0-2)'
    )

    user_content = []
    testo_totale = domanda or "Analizza il materiale allegato e aiutami a studiarlo."
    if testo_allegato:
        testo_totale += f"\n\nTesto estratto dal PDF:\n{testo_allegato}"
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
        mappa = parsed.get("mappa") if modalita == "mappa" else None
        quiz = [] if modalita in ("mappa", "interrogazione") else parsed.get("quiz", [])

        history.append({"role": "user", "content": testo_totale[:1000]})
        history.append({"role": "assistant", "content": risposta[:1200]})
        session["study_history"] = history[-8:]

        rimasti = record_usage()
        audio_url = genera_audio(sintesi)
        return jsonify({
            "risposta": risposta,
            "mappa": mappa,
            "quiz": quiz,
            "audio_url": audio_url,
            "rimasti": rimasti,
            "piano": piano
        })
    except Exception as e:
        return jsonify({"errore": f"Errore AI: {str(e)}"}), 500
@app.route("/auth/signup", methods=["POST"])
def auth_signup():
    data = request.get_json(silent=True) or {}
    email = (data.get("email") or "").strip().lower()
    password = data.get("password") or ""
    if not email or len(password) < 6:
        return jsonify({"errore": "Inserisci email valida e password di almeno 6 caratteri."}), 400
    res = sb_request("/auth/v1/signup", "POST", {"email": email, "password": password})
    user_obj = res.get("user") if isinstance(res, dict) and "user" in res else res
    if isinstance(user_obj, dict) and user_obj.get("id"):
        session["user"] = {"id": user_obj["id"], "email": email}
        sb_request("/rest/v1/user_profiles", "POST", {"id": user_obj["id"], "email": email, "plan": "free"})
        return jsonify({"ok": True, "user": session["user"], "plan": "free"})
    return jsonify({"errore": "Controlla la tua email o effettua l'accesso."}), 400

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
@app.route("/manifest.json")
def study_manifest():
    return jsonify({
        "name": "Melisya Study — Personal AI Tutor",
        "short_name": "Melisya Study",
        "start_url": "/",
        "display": "standalone",
        "background_color": "#ffffff",
        "theme_color": "#1d4ed8",
        "icons": [
            {"src": "/file/melisya_chiusa.png", "sizes": "192x192", "type": "image/png"},
            {"src": "/file/melisya_chiusa.png", "sizes": "512x512", "type": "image/png"}
        ]

    })
@app.route("/traduci_ui", methods=["POST"])
def traduci_ui():
    data = request.get_json(silent=True) or {}
    lingua = (data.get("lingua") or "").strip()
    testi = data.get("testi") or {}
    if not lingua or not isinstance(testi, dict):
        return jsonify({"errore": "Dati mancanti"}), 400
    try:
        prompt = (
            f"Traduci i valori di questo oggetto JSON in '{lingua}' mantenendo esattamente le stesse chiavi e le eventuali emoji iniziali. "
            f"Usa un tono naturale e chiaro per un'app didattica. Restituisci SOLO JSON valido.\n"
            f"{json.dumps(testi, ensure_ascii=False)}"
        )
        comp = client.chat.completions.create(
            model="gpt-4o-mini",
            messages=[{"role": "user", "content": prompt}],
            response_format={"type": "json_object"},
            temperature=0.2
        )
        tradotto = json.loads(comp.choices[0].message.content)
        return jsonify({"ok": True, "tradotto": tradotto})
    except Exception as e:
        return jsonify({"errore": str(e)}), 500
if __name__ == "__main__":
    port = int(os.environ.get("PORT", 5000))
    app.run(host="0.0.0.0", port=port)
