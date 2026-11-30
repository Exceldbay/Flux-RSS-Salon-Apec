import os
import json
from google import genai
from google.genai import errors as genai_errors, types
import time

MODEL_31 = os.getenv("GEMINI_MODEL_31", "gemini-3.1-flash-lite")
MODEL_38 = os.getenv("GEMINI_MODEL_38", "gemini-3.8-flash")
MODEL = MODEL_31
IA_PATCH_VERSION = "2026-11-30-timeout-3.1-3.8"

# Sécurité réseau :
# - aucune requête Gemini ne doit pouvoir bloquer indéfiniment le workflow ;
# - le 3.8 est volontairement plus court et utilise un niveau de réflexion LOW,
#   car il ne fait qu'un arbitrage senior sur 3 dossiers ;
# - si le 3.8 dépasse son délai, l'analyse 3.1 T3 est conservée.
GEMINI_TIMEOUT_31_MS = int(os.getenv("GEMINI_TIMEOUT_31_MS", "120000"))
GEMINI_TIMEOUT_38_MS = int(os.getenv("GEMINI_TIMEOUT_38_MS", "90000"))


def _appel_modele(client, modele, prompt):
    """Appel Gemini avec délai maximal explicite.

    Le workflow ne doit jamais rester bloqué sur generate_content().
    Le 3.8 reçoit en plus un thinking_level LOW pour limiter les latences
    observées sur ce modèle.
    """
    debut = time.time()

    if modele == MODEL_38:
        timeout_ms = GEMINI_TIMEOUT_38_MS
        config = types.GenerateContentConfig(
            response_mime_type="application/json",
            thinking_config=types.ThinkingConfig(thinking_level="LOW"),
            http_options=types.HttpOptions(timeout=timeout_ms),
        )
    else:
        timeout_ms = GEMINI_TIMEOUT_31_MS
        config = types.GenerateContentConfig(
            response_mime_type="application/json",
            http_options=types.HttpOptions(timeout=timeout_ms),
        )

    try:
        response = client.models.generate_content(
            model=modele,
            contents=prompt,
            config=config,
        )
    except Exception as exc:
        duree = round(time.time() - debut, 1)
        raise RuntimeError(
            f"{type(exc).__name__} après {duree}s "
            f"(timeout configuré={timeout_ms} ms) : {str(exc)[:700]}"
        ) from exc

    texte = (response.text or "").strip()
    if not texte:
        raise RuntimeError(
            f"Réponse Gemini vide après {round(time.time() - debut, 1)}s "
            f"(modèle={modele})"
        )

    if texte.startswith("```"):
        texte = texte.replace("```json", "").replace("```", "").strip()

    try:
        return json.loads(texte)
    except json.JSONDecodeError as exc:
        raise RuntimeError(
            f"JSON Gemini invalide après {round(time.time() - debut, 1)}s : "
            f"{texte[:500]}"
        ) from exc


def _normaliser_decision(data):
    decision = str(data.get("decision", "A_VERIFIER")).strip().upper()
    if decision not in {"PERTINENT", "A_VERIFIER", "NON_PERTINENT"}:
        decision = "A_VERIFIER"
    try:
        confiance = int(data.get("confiance", 0))
    except (TypeError, ValueError):
        confiance = 0
    return decision, max(0, min(100, confiance))


def _base_indisponible(message, modele=MODEL_31):
    return {"decision_ia":"IA_INDISPONIBLE","confiance_ia":0,"raison_ia":message,"modele_ia":modele}


def _contexte(resultat):
    return f"""
DONNÉES DE L'ÉVÉNEMENT
Titre : {resultat.get('titre','')}
Description : {resultat.get('description','')}
Source : {resultat.get('source','')}
URL : {resultat.get('url','')}
Département : {resultat.get('departement','')}
Année recherchée : {resultat.get('annee_recherchee','')}
Année détectée : {resultat.get('annee_detectee','')}
Événement détecté : {resultat.get('evenement_detecte','')}
Géographie vérifiée : {resultat.get('geographie_verifiee','')}
Score Python : {resultat.get('score_cible_apec', resultat.get('score',0))}
Signaux cible : {resultat.get('signaux_cible_apec','')}
Signaux supérieur : {resultat.get('signaux_superieur','')}
Signaux entreprises : {resultat.get('signaux_entreprise','')}
Signaux exclusion : {resultat.get('signaux_exclusion','')}
Titre page : {resultat.get('titre_page','')}
Description page : {resultat.get('description_page','')}
Date événement page : {resultat.get('date_evenement_page','')}
Lieu page : {resultat.get('lieu_page','')}
Organisateur page : {resultat.get('organisateur_page','')}
Preuve cible : {resultat.get('preuve_cible','')}
Public détecté : {resultat.get('public_cible','')}
Type événement : {resultat.get('type_evenement','')}
"""


def _prompt_t1(resultat):
    return f"""
Tu es analyste de veille événementielle Apec. Tu dois reconstruire humainement l'événement avant de décider.
Cible : cadres, managers, experts, dirigeants, jeunes diplômés Bac+3/Bac+5+, étudiants de l'enseignement supérieur proches du diplôme, masters, IAE, universités, écoles d'ingénieurs/commerce, grandes écoles, doctorants/docteurs, alumni et relations entreprises/recruteurs pour ces publics.
Zone : 16,17,19,23,79,86,87. Priorité : 2027.
{_contexte(resultat)}

Réponds UNIQUEMENT en JSON. Analyse qui est réellement visé, ce qui prouve l'intérêt Apec et ce qui manque. Ne jamais inventer.
{{
 "decision":"PERTINENT|A_VERIFIER|NON_PERTINENT",
 "confiance":0,
 "raison":"",
 "public_cible":"CADRES|JEUNES_DIPLOMES|BAC+5|BAC+3|ETUDIANTS_SUPERIEUR|GRAND_PUBLIC|LYCEENS|COLLEGIENS|JOB_ETUDIANT|INCONNU",
 "type_evenement":"RECRUTEMENT|CAREER|FORUM_ENTREPRISES|FORMATION_SUPERIEURE|ALUMNI|PORTES_OUVERTES_SUPERIEUR|JOB_DATING|SALON_EMPLOI|SALON_ETUDIANT|EVENEMENT_INDETERMINE|ARTICLE_EDITORIAL",
 "preuve_cible":"FORTE|MOYENNE|FAIBLE|ABSENTE",
 "preuve_decisive":"",
 "action_recommandee":""
}}
"""


def _prompt_t2(resultat, t1):
    return f"""
Tu es le contre-expert d'une veille Apec. Tu dois essayer de démontrer que l'analyse T1 est erronée ou trop optimiste avant de confirmer quoi que ce soit.
Cherche particulièrement : public lycée/collège, grand public, job étudiant, événement généraliste, article éditorial, date passée, hors géographie, absence de preuve, contradiction entre sources, et confusion entre étudiants et étudiants du supérieur.
Une simple absence du mot « cadre » n'est pas une exclusion si le contexte prouve un public qualifié.
{_contexte(resultat)}

ANALYSE T1
{json.dumps(t1, ensure_ascii=False)}

Réponds UNIQUEMENT en JSON :
{{
 "decision":"PERTINENT|A_VERIFIER|NON_PERTINENT",
 "confiance":0,
 "raison":"",
 "contre_argument_principal":"",
 "contradictions":"",
 "preuve_cible":"FORTE|MOYENNE|FAIBLE|ABSENTE",
 "public_cible":"CADRES|JEUNES_DIPLOMES|BAC+5|BAC+3|ETUDIANTS_SUPERIEUR|GRAND_PUBLIC|LYCEENS|COLLEGIENS|JOB_ETUDIANT|INCONNU",
 "type_evenement":"RECRUTEMENT|CAREER|FORUM_ENTREPRISES|FORMATION_SUPERIEURE|ALUMNI|PORTES_OUVERTES_SUPERIEUR|JOB_DATING|SALON_EMPLOI|SALON_ETUDIANT|EVENEMENT_INDETERMINE|ARTICLE_EDITORIAL"
}}
"""


def _prompt_t3(resultat, t1, t2):
    return f"""
Tu es l'arbitre final Gemini 3.1 d'une veille Apec. Tu dois TRANCHER, pas faire une moyenne.
Tu disposes de deux analyses contradictoires. Choisis la décision la mieux démontrée par les preuves. Si l'intérêt Apec est plausible mais insuffisamment prouvé, choisis A_VERIFIER. Pour PERTINENT, exige une preuve réelle du public ou de la relation entreprises/recrutement correspondant à la cible.
{_contexte(resultat)}

TOUR 1
{json.dumps(t1, ensure_ascii=False)}

TOUR 2 — CONTRE-ANALYSE
{json.dumps(t2, ensure_ascii=False)}

Réponds UNIQUEMENT en JSON :
{{
 "decision":"PERTINENT|A_VERIFIER|NON_PERTINENT",
 "confiance":0,
 "raison":"décision finale courte et factuelle",
 "preuve_decisive":"preuve qui justifie le choix",
 "contre_argument_principal":"principal élément qui pourrait faire douter",
 "public_final":"CADRES|JEUNES_DIPLOMES|BAC+5|BAC+3|ETUDIANTS_SUPERIEUR|GRAND_PUBLIC|LYCEENS|COLLEGIENS|JOB_ETUDIANT|INCONNU",
 "type_evenement_final":"RECRUTEMENT|CAREER|FORUM_ENTREPRISES|FORMATION_SUPERIEURE|ALUMNI|PORTES_OUVERTES_SUPERIEUR|JOB_DATING|SALON_EMPLOI|SALON_ETUDIANT|EVENEMENT_INDETERMINE|ARTICLE_EDITORIAL",
 "action_recommandee":""
}}
"""


def _appel31(prompt):
    api_key=os.getenv("GEMINI_API_KEY")
    if not api_key:
        return _base_indisponible("Clé GEMINI_API_KEY absente.")
    try:
        client=genai.Client(api_key=api_key)
        data=_appel_modele(client, MODEL_31, prompt)
        decision, confiance=_normaliser_decision(data)
        data.update({"decision_ia":decision,"confiance_ia":confiance,"raison_ia":data.get("raison", ""),"modele_ia":MODEL_31})
        return data
    except genai_errors.APIError as e:
        return _base_indisponible(f"Gemini 3.1 HTTP {getattr(e,'code','?')} : {str(getattr(e,'message',str(e)))[:500]}")
    except Exception as e:
        return _base_indisponible(
            f"Gemini 3.1 indisponible : {type(e).__name__} : "
            f"{str(e)[:700]}"
        )


def analyser_resultat_31(resultat):
    return _appel31(_prompt_t1(resultat))


def analyser_resultat_31_tour2(resultat, t1):
    return _appel31(_prompt_t2(resultat, t1))


def analyser_resultat_31_tour3(resultat, t1, t2):
    return _appel31(_prompt_t3(resultat, t1, t2))


def _prompt_38(resultat, dossier):
    return f"""
Tu es le responsable senior de veille Apec. Tu reçois un dossier déjà analysé trois fois par Gemini 3.1. Ton rôle est d'approfondir uniquement les trois meilleurs dossiers, de vérifier la solidité de la preuve et d'arbitrer.
Ne fabrique aucune information. Ne remplace pas mécaniquement le T3.

DOSSIER ÉVÉNEMENT
{_contexte(resultat)}

DOSSIER STRUCTURÉ 3.1
{json.dumps(dossier, ensure_ascii=False, indent=2)}

Décide : CONFIRMER si la décision T3 est solide ; RETROGRADER si elle est trop positive ou insuffisamment prouvée ; REJETER si elle est clairement fausse.
Retourne UNIQUEMENT :
{{
 "arbitrage":"CONFIRMER|RETROGRADER|REJETER",
 "decision_ia_38":"PERTINENT|A_VERIFIER|NON_PERTINENT",
 "confiance_ia_38":0,
 "raison_ia_38":"",
 "analyse_humaine_38":"résumé de ce que l'événement est réellement et pourquoi il compte ou non pour l'Apec",
 "action_recommandee_38":"",
 "preuve_38":"preuve principale utilisée"
}}
"""


def analyser_resultat_38(resultat, dossier):
    api_key=os.getenv("GEMINI_API_KEY")
    if not api_key:
        return {"modele_ia_38":MODEL_38,"decision_ia_38":"IA_INDISPONIBLE","confiance_ia_38":0,"raison_ia_38":"Clé GEMINI_API_KEY absente.","arbitrage_38":"AUCUN"}
    try:
        client=genai.Client(api_key=api_key)
        data=_appel_modele(client, MODEL_38, _prompt_38(resultat, dossier))
        arb=str(data.get("arbitrage","AUCUN")).upper()
        if arb not in {"CONFIRMER","RETROGRADER","REJETER"}: arb="AUCUN"
        decision, confiance=_normaliser_decision({"decision":data.get("decision_ia_38"),"confiance":data.get("confiance_ia_38",0)})
        return {"modele_ia_38":MODEL_38,"arbitrage_38":arb,"decision_ia_38":decision,"confiance_ia_38":confiance,"raison_ia_38":data.get("raison_ia_38", ""),"analyse_humaine_38":data.get("analyse_humaine_38", ""),"action_recommandee_38":data.get("action_recommandee_38", ""),"preuve_38":data.get("preuve_38", "")}
    except genai_errors.APIError as e:
        return {"modele_ia_38":MODEL_38,"decision_ia_38":"IA_INDISPONIBLE","confiance_ia_38":0,"raison_ia_38":f"Gemini 3.8 HTTP {getattr(e,'code','?')} : {str(getattr(e,'message',str(e)))[:500]}","arbitrage_38":"AUCUN"}
    except Exception as e:
        return {
            "modele_ia_38": MODEL_38,
            "decision_ia_38": "IA_INDISPONIBLE",
            "confiance_ia_38": 0,
            "raison_ia_38": (
                f"Gemini 3.8 indisponible : {type(e).__name__} : "
                f"{str(e)[:700]}. Décision Gemini 3.1 T3 conservée."
            ),
            "arbitrage_38": "AUCUN",
        }


def analyser_resultat(resultat):
    return analyser_resultat_31(resultat)
