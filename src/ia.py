import json
import os
import re
import time
import unicodedata
from datetime import datetime

from google import genai
from google.genai import errors as genai_errors, types

MODEL_31 = os.getenv("GEMINI_MODEL_31", "gemini-3.1-flash-lite")
MODEL_38 = os.getenv("GEMINI_MODEL_38", "gemini-3.8-flash")
TIMEOUT_31_MS = int(os.getenv("GEMINI_TIMEOUT_31_MS", "90000"))
TIMEOUT_38_MS = int(os.getenv("GEMINI_TIMEOUT_38_MS", "90000"))

DEPARTEMENTS_CIBLES = {"16", "17", "19", "23", "79", "86", "87"}
DEPARTEMENTS_NOMS = {
    "16": "charente", "17": "charente-maritime", "19": "corrèze",
    "23": "creuse", "79": "deux-sèvres", "86": "vienne", "87": "haute-vienne",
}

# Villes servant uniquement à identifier le lieu réel quand le code postal
# ou le nom du département n'est pas présent sur la page.
VILLES_CIBLES = {
    "angouleme":"16", "cognac":"16", "soyaux":"16", "ruelle-sur-touvre":"16",
    "la rochelle":"17", "rochefort":"17", "saintes":"17", "royan":"17", "surgères":"17", "surgères":"17",
    "niort":"79", "bressuire":"79", "parthenay":"79", "thouars":"79",
    "poitiers":"86", "chatellerault":"86", "châtellerault":"86", "futuroscope":"86", "jaunay-marigny":"86",
    "limoges":"87", "panazol":"87", "isle":"87", "couzeix":"87",
    "brive-la-gaillarde":"19", "brive":"19", "tulle":"19", "ussel":"19",
    "gueret":"23", "guéret":"23", "aubusson":"23",
}

DEPARTEMENTS_FRANCAIS = {
    "01":"ain","02":"aisne","03":"allier","04":"alpes-de-haute-provence","05":"hautes-alpes",
    "06":"alpes-maritimes","07":"ardeche","08":"ardennes","09":"ariege","10":"aube","11":"aude",
    "12":"aveyron","13":"bouches-du-rhone","14":"calvados","15":"cantal","16":"charente",
    "17":"charente-maritime","18":"cher","19":"correze","23":"creuse","24":"dordogne","25":"doubs",
    "26":"drome","27":"eure","28":"eure-et-loir","29":"finistere","30":"gard","31":"haute-garonne",
    "32":"gers","33":"gironde","34":"herault","35":"ille-et-vilaine","36":"indre","37":"indre-et-loire",
    "38":"isere","39":"jura","40":"landes","41":"loir-et-cher","42":"loire","43":"haute-loire",
    "44":"loire-atlantique","45":"loiret","46":"lot","47":"lot-et-garonne","48":"lozere","49":"maine-et-loire",
    "50":"manche","51":"marne","52":"haute-marne","53":"mayenne","54":"meurthe-et-moselle","55":"meuse",
    "56":"morbihan","57":"moselle","58":"nievre","59":"nord","60":"oise","61":"orne","62":"pas-de-calais",
    "63":"puy-de-dome","64":"pyrenees-atlantiques","65":"hautes-pyrenees","66":"pyrenees-orientales","67":"bas-rhin",
    "68":"haut-rhin","69":"rhone","70":"haute-saone","71":"saone-et-loire","72":"sarthe","73":"savoie",
    "74":"haute-savoie","75":"paris","76":"seine-maritime","77":"seine-et-marne","78":"yvelines","79":"deux-sevres",
    "80":"somme","81":"tarn","82":"tarn-et-garonne","83":"var","84":"vaucluse","85":"vendee","86":"vienne",
    "87":"haute-vienne","88":"vosges","89":"yonne","90":"territoire-de-belfort","91":"essonne","92":"hauts-de-seine",
    "93":"seine-saint-denis","94":"val-de-marne","95":"val-doise",
}


def _norm(v):
    s = unicodedata.normalize("NFKD", str(v or "").lower())
    return "".join(c for c in s if not unicodedata.combining(c))


def _word(text, term):
    return re.search(r"(?<![a-z0-9])" + re.escape(_norm(term)) + r"(?![a-z0-9])", _norm(text)) is not None


def preanalyser_geographie(r):
    """Filtre géographique unique et strict.

    La requête RSS n'est jamais considérée comme preuve du lieu.
    Priorité : code postal / département dans le lieu, puis ville connue.
    Une localisation explicitement hors cible est rejetée. Un lieu non prouvé
    reste AMBIGU, jamais artificiellement transformé en cible.
    """
    lieu = " ".join(str(r.get(k, "") or "") for k in ("lieu_page", "adresse_page", "lieu"))
    texte_evt = " ".join(str(r.get(k, "") or "") for k in ("titre_page", "titre", "description_page", "description"))
    l = _norm(lieu)
    t = _norm(texte_evt)

    cps = re.findall(r"(?<!\d)(\d{5})(?!\d)", l)
    for cp in cps:
        dep = cp[:2]
        if dep in DEPARTEMENTS_CIBLES:
            return {"decision":"GEO_CIBLE_CONFIRMEE","confiance":100,"preuve":f"code postal {cp}","departement":dep}
        return {"decision":"GEO_HORS_CIBLE","confiance":100,"preuve":f"code postal {cp}","departement":dep}

    for dep, nom in DEPARTEMENTS_FRANCAIS.items():
        if _word(l, nom):
            if dep in DEPARTEMENTS_CIBLES:
                return {"decision":"GEO_CIBLE_CONFIRMEE","confiance":95,"preuve":nom,"departement":dep}
            return {"decision":"GEO_HORS_CIBLE","confiance":100,"preuve":nom,"departement":dep}

    for ville, dep in VILLES_CIBLES.items():
        if _word(l, ville):
            return {"decision":"GEO_CIBLE_CONFIRMEE","confiance":90,"preuve":ville,"departement":dep}

    # Détection prudente d'une ville cible dans le titre/texte uniquement si
    # elle est précédée d'un marqueur de localisation.
    for ville, dep in VILLES_CIBLES.items():
        if re.search(r"(?:a|à|au|aux|sur|dans|vers)\s+" + re.escape(_norm(ville)) + r"\b", t):
            return {"decision":"GEO_CIBLE_CONFIRMEE","confiance":75,"preuve":ville,"departement":dep}

    # Un nom de département explicite dans le texte de l'événement peut aider,
    # mais il ne prime sur un lieu explicitement hors cible (déjà traité).
    for dep, nom in DEPARTEMENTS_FRANCAIS.items():
        if _word(t, nom):
            if dep in DEPARTEMENTS_CIBLES:
                return {"decision":"GEO_AMBIGUE","confiance":60,"preuve":nom,"departement":dep}
            return {"decision":"GEO_HORS_CIBLE","confiance":90,"preuve":nom,"departement":dep}

    dept_recherche = str(r.get("departement", "") or "").strip()
    if dept_recherche in DEPARTEMENTS_CIBLES:
        return {"decision":"GEO_AMBIGUE","confiance":20,"preuve":"département de recherche uniquement","departement":dept_recherche}
    return {"decision":"GEO_INCONNUE","confiance":0,"preuve":"aucune preuve de lieu","departement":""}


def _contexte(r):
    return json.dumps({
        "titre": r.get("titre_page") or r.get("titre"),
        "description": r.get("description_page") or r.get("description"),
        "extrait": r.get("extrait_page"),
        "date_evenement": r.get("date_evenement_page"),
        "lieu": r.get("lieu_page") or r.get("adresse_page") or r.get("lieu"),
        "organisateur": r.get("organisateur_page"),
        "source": r.get("source"),
        "url": r.get("url_finale") or r.get("url_reelle") or r.get("url"),
        "departement_recherche": r.get("departement"),
        "categorie": r.get("categorie"),
        "apec_fit_python": r.get("apec_fit_python"),
        "signaux_apec": r.get("signaux_apec"),
    }, ensure_ascii=False, indent=2)


def _call(model, prompt):
    key = os.getenv("GEMINI_API_KEY")
    if not key:
        raise RuntimeError("GEMINI_API_KEY absente")
    client = genai.Client(api_key=key)
    timeout = TIMEOUT_38_MS if model == MODEL_38 else TIMEOUT_31_MS
    kwargs = {
        "response_mime_type": "application/json",
        "http_options": types.HttpOptions(timeout=timeout),
    }
    if model == MODEL_38:
        kwargs["thinking_config"] = types.ThinkingConfig(thinking_level="LOW")
    response = client.models.generate_content(model=model, contents=prompt, config=types.GenerateContentConfig(**kwargs))
    text = (response.text or "").strip()
    text = re.sub(r"^```(?:json)?\s*|\s*```$", "", text, flags=re.I).strip()
    if not text:
        raise RuntimeError("réponse Gemini vide")
    return json.loads(text)


def _error(exc, model):
    msg = str(getattr(exc, "message", exc))[:900]
    up = msg.upper()
    if "429" in up or "QUOTA" in up or "RESOURCE_EXHAUSTED" in up:
        typ = "HTTP_429_QUOTA"
    elif "503" in up or "UNAVAILABLE" in up:
        typ = "HTTP_503_UNAVAILABLE"
    elif "504" in up or "DEADLINE" in up or "TIMEOUT" in up:
        typ = "TIMEOUT"
    elif "JSON" in up:
        typ = "JSON_INVALIDE"
    else:
        typ = "AUTRE"
    return {"modele": model, "erreur_ia_type": typ, "message": msg}


def _norm_decision(v):
    v = str(v or "A_VERIFIER").upper().strip()
    return v if v in {"PERTINENT","A_VERIFIER","NON_PERTINENT"} else "A_VERIFIER"


def _confidence(v):
    try: return max(0, min(100, int(v)))
    except Exception: return 0


def _prompt_38(r):
    return f"""Tu es l'analyste principal d'une veille Apec.
Analyse UN événement 2027 réel. Tu dois distinguer le fait de l'interprétation.

MISSIONS APEC À ÉVALUER INDÉPENDAMMENT :
1. évolution professionnelle des cadres et jeunes diplômés ;
2. recrutement de cadres ;
3. éclairage et animation du marché de l'emploi cadre.

RÈGLES :
- Analyse uniquement l'édition 2027.
- N'invente aucune entreprise, recruteur, public, date ou lieu.
- Une simple présence du mot « emploi », « étudiant » ou « entreprise » ne suffit pas.
- Une correspondance exacte avec un métier Apec n'est pas obligatoire.
- Un événement d'enseignement supérieur peut être pertinent seulement si son lien avec carrières, entreprises, recrutement, insertion ou jeunes diplômés est réellement démontré.
- Si le potentiel existe mais que la preuve manque : A_VERIFIER.
- Si l'événement est clairement hors périmètre : NON_PERTINENT.
- Si au moins une mission Apec est solidement démontrée : PERTINENT.
- Les éléments 2026 ou antérieurs ne servent jamais à justifier une décision 2027.

DOSSIER :
{_contexte(r)}

Retourne UNIQUEMENT ce JSON :
{{
  "resume":"",
  "type":"",
  "objectif":"",
  "public_reel":"",
  "entreprises_recruteurs":[],
  "date_2027":"",
  "lieu":"",
  "organisateur":"",
  "modalites":"",
  "mission_evolution":{"niveau":"FORTE|MOYENNE|FAIBLE|ABSENTE","analyse":"","preuves":[]},
  "mission_recrutement":{"niveau":"FORTE|MOYENNE|FAIBLE|ABSENTE","analyse":"","preuves":[]},
  "mission_marche":{"niveau":"FORTE|MOYENNE|FAIBLE|ABSENTE","analyse":"","preuves":[]},
  "opportunite_apec":{"niveau":"FORTE|MOYENNE|FAIBLE|ABSENTE","action":"","pourquoi":""},
  "ecarts_limites":[],
  "decision":"PERTINENT|A_VERIFIER|NON_PERTINENT",
  "confiance":0,
  "raison":"",
  "preuve_decisive":""
}}"""


def analyser_resultat_38_analyste(r):
    try:
        d = _call(MODEL_38, _prompt_38(r))
        return {
            "modele_ia_38": MODEL_38,
            "decision_ia_38": _norm_decision(d.get("decision")),
            "confiance_ia_38": _confidence(d.get("confiance")),
            "raison_ia_38": d.get("raison", ""),
            "resume_evenement_38": d.get("resume", ""),
            "type_evenement_38": d.get("type", ""),
            "objectif_38": d.get("objectif", ""),
            "public_reel_38": d.get("public_reel", ""),
            "entreprises_recruteurs_38": ", ".join(d.get("entreprises_recruteurs", []) or []),
            "date_2027_38": d.get("date_2027", ""),
            "lieu_38": d.get("lieu", ""),
            "organisateur_38": d.get("organisateur", ""),
            "modalites_38": d.get("modalites", ""),
            "mission_apec_1_evolution": (d.get("mission_evolution") or {}).get("niveau", "ABSENTE"),
            "mission_apec_1_analyse": (d.get("mission_evolution") or {}).get("analyse", ""),
            "mission_apec_2_recrutement": (d.get("mission_recrutement") or {}).get("niveau", "ABSENTE"),
            "mission_apec_2_analyse": (d.get("mission_recrutement") or {}).get("analyse", ""),
            "mission_apec_3_eclairage": (d.get("mission_marche") or {}).get("niveau", "ABSENTE"),
            "mission_apec_3_analyse": (d.get("mission_marche") or {}).get("analyse", ""),
            "apec_opportunite_niveau": (d.get("opportunite_apec") or {}).get("niveau", "ABSENTE"),
            "apec_opportunite_action": (d.get("opportunite_apec") or {}).get("action", ""),
            "apec_opportunite_pourquoi": (d.get("opportunite_apec") or {}).get("pourquoi", ""),
            "apec_ecarts_limites": "; ".join(d.get("ecarts_limites", []) or []),
            "apec_preuve_decisive": d.get("preuve_decisive", ""),
            "erreur_ia_type": "",
        }
    except Exception as exc:
        e = _error(exc, MODEL_38)
        return {"modele_ia_38": MODEL_38, "decision_ia_38":"IA_INDISPONIBLE", "confiance_ia_38":0,
                "raison_ia_38":f"Gemini 3.8 indisponible : {e['message']}", "erreur_ia_type":e["erreur_ia_type"]}


def _prompt_31(candidats):
    dossiers=[]
    for i,r in enumerate(candidats,1):
        dossiers.append({
            "rang_source":i,
            "id":r.get("event_id"),
            "titre":r.get("titre_page") or r.get("titre"),
            "date":r.get("date_evenement_page") or r.get("date_2027_38"),
            "lieu":r.get("lieu_page") or r.get("lieu_38"),
            "source":r.get("source"),
            "apec_fit_python":r.get("apec_fit_python"),
            "decision_38":r.get("decision_ia_38"),
            "confiance_38":r.get("confiance_ia_38"),
            "resume_38":r.get("resume_evenement_38"),
            "missions":{
                "evolution":r.get("mission_apec_1_evolution"),
                "recrutement":r.get("mission_apec_2_recrutement"),
                "marche":r.get("mission_apec_3_eclairage")},
            "opportunite":r.get("apec_opportunite_niveau"),
            "preuve":r.get("apec_preuve_decisive"),
            "raison_38":r.get("raison_ia_38"),
            "limites":r.get("apec_ecarts_limites"),
        })
    return f"""Tu es l'ARBITRE FINAL de la veille Apec.
Gemini 3.8 a déjà analysé chaque événement. Gemini 3.1 ne refait PAS l'analyse complète : il compare les meilleurs dossiers et fixe le classement, le score et la pertinence finale.

Priorités : preuves concrètes, public cadre/jeunes diplômés, entreprises ou recruteurs réellement présents, lien avec les trois missions Apec, qualité de l'événement 2027 et solidité des informations.
Ne récompense pas un simple mot-clé. N'invente rien. Aucun score négatif.

DOSSIERS :
{json.dumps(dossiers, ensure_ascii=False, indent=2)}

Retourne UNIQUEMENT :
{{"classement":[{{"rang_source":1,"priorite":1,"decision_finale":"PERTINENT|A_VERIFIER|NON_PERTINENT","score_final":0,"raison_finale":"","preuve_decisive":""}}],"synthese":""}}"""


def arbitrer_top_31(candidats):
    if not candidats:
        return {"modele_arbitre_31":MODEL_31,"classement":[],"synthese":"Aucun candidat."}
    try:
        d = _call(MODEL_31, _prompt_31(candidats))
        classement=[]
        for x in d.get("classement",[]) or []:
            try: rang=int(x.get("rang_source"))
            except Exception: continue
            classement.append({
                "rang_source":rang,
                "priorite":max(1,int(x.get("priorite",rang))),
                "decision_finale":_norm_decision(x.get("decision_finale")),
                "score_final":max(0,min(100,int(x.get("score_final",0) or 0))),
                "raison_finale":x.get("raison_finale", ""),
                "preuve_decisive":x.get("preuve_decisive", ""),
            })
        return {"modele_arbitre_31":MODEL_31,"classement":classement,"synthese":d.get("synthese","")}
    except Exception as exc:
        e=_error(exc,MODEL_31)
        return {"modele_arbitre_31":MODEL_31,"classement":[],"synthese":f"Gemini 3.1 indisponible : {e['message']}","erreur_ia_type":e["erreur_ia_type"]}
