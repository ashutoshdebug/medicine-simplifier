from __future__ import annotations

import asyncio
import logging
import json
import hashlib
import re
import unicodedata
from google import genai
from google.genai import types
from apify import Actor
from lingodotdev import LingoDotDevEngine


# Logging
logging.getLogger("apify_client").setLevel(logging.WARNING)
logging.getLogger("apify").setLevel(logging.WARNING)

# Safety Disclaimers for various languages
DISCLAIMERS = {
    "en": "Disclaimer: AI may error. Consult a doctor.",
    "es": "Descargo: La IA puede fallar. Consulte a un medico.",
    "fr": "Attention: L'IA peut faire des erreurs. Consultez un medecin.",
    "de": "Warnung: KI kann Fehler machen. Arzt konsultieren.",
    "ja": "免責事項：AIは誤る可能性があります。医師に相談してください。",
    "zh": "免责声明：AI可能会出错。请咨询医生。",
    "hi": "अस्वीकरण: AI त्रुटियां कर सकता है। डॉक्टर से सलाह लें|",
}

# Language Autonyms
LANG_NATIVE_NAMES = {
    "en": "English",
    "es": "Español",
    "fr": "Français",
    "de": "Deutsch",
    "ja": "日本語",
    "zh": "中文",
    "hi": "हिंदी",
}

# Pronunciation labels (Latin languages)
PRONUNCIATION_LABELS = {
    "es": "pronunciado",
    "fr": "prononcé",
    "de": "ausgesprochen",
}

# Small Utility helpers
def get_cache_key(medicine: str, lang: str) -> str:
    raw = f"{medicine.lower().strip()}_{lang}"
    return hashlib.md5(raw.encode("utf-8")).hexdigest()


def extract_json_safely(text: str) -> dict:
    if not text:
        return {}
    try:
        return json.loads(text)
    except Exception:
        pass
    text = text.replace("```json", "").replace("```", "")
    match = re.search(r"(\{.*\})", text, re.DOTALL)
    if match:
        try:
            return json.loads(match.group(1))
        except Exception:
            pass
    return {}


def split_name_and_suffix(s: str):
    s = s.strip()
    parts = s.split()
    digit_idx = None
    for i, t in enumerate(parts):
        if re.search(r"\d", t):
            digit_idx = i
            break
    if digit_idx is None:
        return s, ""
    name = " ".join(parts[:digit_idx]).strip()
    suffix = " ".join(parts[digit_idx:]).strip()
    return name or s, suffix


def clean_candidate(text: str) -> str:
    if not text:
        return ""
    text = text.replace("```", "").strip()
    lines = [l.strip() for l in text.splitlines() if l.strip()]
    return lines[-1].strip('"').strip("'") if lines else ""


# Script detection helpers
def contains_cjk(text: str) -> bool:
    return any("\u4e00" <= c <= "\u9fff" for c in text)


def contains_japanese(text: str) -> bool:
    return any(
        "\u3040" <= c <= "\u30ff" or "\u4e00" <= c <= "\u9fff"
        for c in text
    )


def contains_devanagari(text: str) -> bool:
    return any("\u0900" <= c <= "\u097f" for c in text)


def looks_like_prompt_echo(text: str) -> bool:
    bad_words = [
        "音译", "翻译", "不翻译", "名称", "此药", "品牌", "意思",
        "transliterate", "translate", "meaning", "name", ":",
        "prononcé", "pronunciado", "ausgesprochen"
    ]
    t = text.lower()
    return any(b in t for b in bad_words)


def valid_transliteration(candidate: str, original: str, lang: str) -> bool:
    cand = unicodedata.normalize("NFKC", candidate).strip("“”\"' ").strip()
    orig = unicodedata.normalize("NFKC", original)

    if not cand or cand.lower() == orig.lower():
        return False

    if looks_like_prompt_echo(cand):
        return False

    if lang == "zh":
        return contains_cjk(cand)

    if lang == "ja":
        return contains_japanese(cand)

    if lang == "hi":
        return contains_devanagari(cand)

    return cand.lower() != orig.lower()


def valid_phonetic(candidate: str, original: str) -> bool:
    if not candidate:
        return False
    if candidate.lower() == original.lower():
        return False
    if any(char.isdigit() for char in candidate):
        return False
    if "-" not in candidate and " " not in candidate:
        return False
    if len(candidate) > len(original) * 2:
        return False
    if looks_like_prompt_echo(candidate):
        return False
    return True


# Gemini transliteration fallback (strict)
async def gemini_transliterate(ai_client, name: str, target_lang: str) -> str:
    if not ai_client or target_lang not in ("zh", "ja", "hi"):
        return ""

    try:
        prompt = f"""
        Output ONLY the {target_lang} transliteration of the medicine name.
        No explanation.
        No punctuation.
        No quotes.
        No extra words.
        Name: {name}
"""
        response = ai_client.models.generate_content(
            model="gemini-2.5-flash",
            contents=prompt,
            config=types.GenerateContentConfig(
                response_mime_type="text/plain",
                temperature=0,
            ),
        )

        result = response.text.strip()
        return result if valid_transliteration(result, name, target_lang) else ""
    except Exception:
        return ""


async def gemini_phonetic(ai_client, name: str, target_lang: str) -> str:
    if not ai_client or target_lang not in PRONUNCIATION_LABELS:
        return ""

    try:
        prompt = f"""
        Provide a simple phonetic pronunciation for how a human would say this medicine name in {target_lang}.
        Rules:
        - Use syllable-based spelling with hyphens
        - Follow the phonetics and reading rules of {target_lang}
        - No IPA symbols
        - No explanation
        - No quotes
        - One line only
        Medicine name: {name}
"""
        response = ai_client.models.generate_content(
            model="gemini-2.5-flash",
            contents=prompt,
            config=types.GenerateContentConfig(
                response_mime_type="text/plain",
                temperature=0,
            ),
        )

        result = response.text.strip()
        return result if valid_phonetic(result, name) else ""
    except Exception:
        return ""


# Medicine name translation / transliteration
async def translate_medicine_name(engine, original_name, target_lang, ai_client=None):
    name_only, suffix = split_name_and_suffix(original_name)

    async def t(text):
        try:
            return str(await engine.localize_text(
                text,
                {
                    "source_locale": "en",
                    "target_locale": target_lang
                }
            ))
        except Exception:
            return ""

    candidates = [
        clean_candidate(await t(f"London\nParis\n{name_only}")),
        clean_candidate(await t(f"Transliterate only:\n{name_only}")),
        clean_candidate(await t(f'"{name_only}"')),
        clean_candidate(await t(f"Phonetic spelling only:\n{name_only}")),
    ]

    transliteration = None
    for c in candidates:
        if valid_transliteration(c, name_only, target_lang):
            transliteration = c
            break

    if not transliteration and ai_client:
        transliteration = await gemini_transliterate(
            ai_client, name_only, target_lang
        )

    if not transliteration:
        transliteration = name_only

    sep = " " if suffix else ""

    if target_lang in PRONUNCIATION_LABELS:
        label = PRONUNCIATION_LABELS[target_lang]
        phonetic = await gemini_phonetic(ai_client, name_only, target_lang)

        if valid_phonetic(phonetic, name_only):
            return f"{name_only}{sep}{suffix} ({label}: {phonetic})".strip()

        return f"{name_only}{sep}{suffix}".strip()

    if target_lang in ("zh", "ja", "hi"):
        return f"{transliteration}{sep}{suffix}".strip()

    return f"{name_only}{sep}{suffix}".strip()


def strengthen_safety_flags(search_term: str, raw_text: str, safety_flags: dict) -> dict:
    if not isinstance(safety_flags, dict):
        safety_flags = {}

    safety_flags.setdefault("take_with_food", False)
    safety_flags.setdefault("avoid_alcohol", False)
    safety_flags.setdefault("may_cause_drowsiness", False)
    safety_flags.setdefault("pregnancy_warning", False)

    raw_lower = (raw_text or "").lower()
    med_lower = (search_term or "").lower()

    # Strong stomach/GI signals -> take_with_food
    if any(k in raw_lower for k in [
        "stomach", "intestinal", "ulcer", "bleeding", "gi", "gastrointestinal",
        "nausea", "take with food", "take with milk", "upset stomach"
    ]):
        safety_flags["take_with_food"] = True

    # Alcohol risk / bleeding / stomach risk
    if any(k in raw_lower for k in [
        "alcohol", "avoid alcohol", "limit alcohol", "stomach bleeding",
        "bleeding risk", "ulcer", "liver"
    ]):
        safety_flags["avoid_alcohol"] = True

    # STRICT drowsiness override (do not preserve Gemini false positives)
    strong_drowsy = any(k in raw_lower for k in [
        "drowsiness", "drowsy", "sleepiness", "sleepy", "sedation", "somnolence"
    ])
    safety_flags["may_cause_drowsiness"] = strong_drowsy

    # Pregnancy-related explicit signals
    if any(k in raw_lower for k in [
        "pregnancy", "pregnant", "breastfeeding", "third trimester",
        "trimester", "fetal", "foetus", "fetus", "unborn baby"
    ]):
        safety_flags["pregnancy_warning"] = True

    # Conservative medicine-class heuristic for common NSAIDs
    # Helps when snippets are incomplete
    if med_lower in {
        "advil", "ibuprofen", "motrin", "naproxen", "aleve", "diclofenac", "ketoprofen"
    }:
        safety_flags["take_with_food"] = True
        safety_flags["avoid_alcohol"] = True

        # Conservative: if pregnancy text is missing in weak snippets, still warn for common NSAIDs
        if not safety_flags["pregnancy_warning"]:
            safety_flags["pregnancy_warning"] = True

    return safety_flags


#                       Main Actor
# ------------------------------------------------------------
async def main() -> None:
    async with Actor:
        error_report = []

        actor_input = await Actor.get_input() or {}
        raw_input_name = actor_input.get("medicine_name", "Paracetamol")
        target_lang = actor_input.get("target_lang", "en")
        gemini_key = actor_input.get("gemini_api_key")
        lingo_key = actor_input.get("lingo_api_key")

        if not gemini_key:
            error_report.append("Missing Gemini API Key")
        if not lingo_key:
            error_report.append("Missing Lingo API Key")

        store = await Actor.open_key_value_store()
        cache_key = get_cache_key(raw_input_name, target_lang)

        cached = await store.get_value(cache_key)
        if cached and not cached.get("error_report"):
            await Actor.push_data(cached)
            return

        ai_client = genai.Client(api_key=gemini_key) if gemini_key else None

        # Detect user input language only if unknown / non-English medicine input
        search_term = raw_input_name
        if lingo_key:
            try:
                async with LingoDotDevEngine({"api_key": lingo_key}) as engine:
                    source_lang = "en"
                    try:
                        detected = await engine.recognize_locale(raw_input_name)
                        if detected:
                            source_lang = detected
                    except Exception:
                        source_lang = "en"

                    if source_lang != "en":
                        search_term = await engine.localize_text(
                            raw_input_name,
                            {
                                "source_locale": source_lang,
                                "target_locale": "en"
                            }
                        )
                    else:
                        search_term = raw_input_name
            except Exception:
                pass

        raw_text = ""
        source_url = "N/A"
        try:
            client = Actor.new_client()
            run = await client.actor("apify/google-search-scraper").call(
                run_input={
                    "queries": f"{search_term} dosage side effects drugs.com",
                    "resultsPerPage": 3,
                    "maxPagesPerQuery": 1,
                }
            )
            ds = await client.dataset(run["defaultDatasetId"]).list_items()
            fragments = []
            for item in ds.items:
                for r in item.get("organicResults", []):
                    fragments.append(r.get("description", ""))
                    if source_url == "N/A":
                        source_url = r.get("url", source_url)
            raw_text = "\n".join(fragments)[:8000]
        except Exception as e:
            error_report.append(f"Search error: {e}")

        english_summary = "Summary unavailable."
        display_name = search_term
        safety_flags = {}

        if ai_client and raw_text:
            try:
                response = ai_client.models.generate_content(
                    model="gemini-2.5-flash",
                    contents=f"""
You are a cautious pharmacist assistant.

Use ONLY the following scraped text from Drugs.com-related search results.
Do NOT use outside knowledge.
If information is missing, be conservative and do not invent facts.

Medicine: {search_term}

SCRAPED_TEXT:
{raw_text}

IMPORTANT:
- Focus only on the base medicine "{search_term}".
- Ignore PM/nighttime, Cold & Sinus, Migraine, and other combination or special formulations unless they are explicitly part of the requested medicine name.
- Do not mention product variants that are different from the requested medicine.
- Prefer guidance for the standard adult formulation when the source text is mixed.

TASK:
Create exactly 5 short but detailed patient-friendly English instructions for safe use.

IMPORTANT:
- Prefer general adult-safe guidance if the scraped text contains mixed information.
- Do NOT mix pediatric weight-based dosing with adult dosing unless clearly labeled.
- If the source text is ambiguous, mention the ambiguity instead of guessing.
- Keep instructions practical and medically cautious.

ALSO extract safety flags using these STRICT rules:

1. take_with_food:
   - true if the scraped text mentions stomach upset, stomach bleeding, GI irritation, ulcer risk,
     nausea reduction, or recommends taking with food/milk.
   - true if the medicine is described as potentially harmful to stomach/intestines.
   - false only if there is no such indication.

2. avoid_alcohol:
   - true if the scraped text mentions alcohol interaction, increased stomach bleeding risk,
     liver risk, dizziness, drowsiness, or says to limit/avoid alcohol.
   - true if alcohol would reasonably worsen listed serious side effects in the scraped text.
   - false only if there is no such indication.

3. may_cause_drowsiness:
   - true only if the scraped text explicitly mentions drowsiness, drowsy, sleepiness, sleepy, sedation, somnolence, or reduced alertness.
   - do NOT set true for dizziness alone.
   - do NOT set true for insomnia, sleep disturbance, nervousness, agitation, or hangover-like wording alone.
   - do NOT use PM/nighttime/cold/sinus variant effects unless those variants are explicitly part of the requested medicine name.
   - otherwise false.

4. pregnancy_warning:
   - true if the scraped text mentions pregnancy, breastfeeding caution, fetal risk,
     trimester warning, or avoiding use during pregnancy.
   - true if the medicine is an NSAID-like pain reliever and the scraped text references warnings
     that may affect pregnancy.
   - false only if there is no such indication.

OUTPUT JSON ONLY in exactly this format:
{{
  "english_summary": [
    "instruction 1",
    "instruction 2",
    "instruction 3",
    "instruction 4",
    "instruction 5"
  ],
  "display_name": "{search_term}",
  "safety_flags": {{
    "take_with_food": true,
    "avoid_alcohol": true,
    "may_cause_drowsiness": false,
    "pregnancy_warning": true
  }}
}}
""",
                    config=types.GenerateContentConfig(
                        response_mime_type="application/json"
                    ),
                )
                data = extract_json_safely(response.text)
                english_summary = "\n".join(data.get("english_summary", []))
                display_name = data.get("display_name", search_term)
                safety_flags = data.get("safety_flags", {})
                safety_flags = strengthen_safety_flags(search_term, raw_text, safety_flags)
            except Exception as e:
                error_report.append(f"Gemini error: {e}")

        translated_name = display_name
        instructions = []

        if lingo_key:
            try:
                async with LingoDotDevEngine({"api_key": lingo_key}) as engine:
                    translated_name = await translate_medicine_name(
                        engine, display_name, target_lang, ai_client
                    )
                    if english_summary != "Summary unavailable.":
                        r = await engine.localize_text(
                            english_summary,
                            {
                                "source_locale": "en",
                                "target_locale": target_lang
                            }
                        )
                        instructions = [
                            l.strip() for l in str(r).splitlines() if l.strip()
                        ]
            except Exception as e:
                error_report.append(f"Translation error: {e}")

        final_output = {
            "input_medicine": raw_input_name,
            "medicine_translated": translated_name,
            "patient_language": LANG_NATIVE_NAMES.get(target_lang, target_lang),
            "translated_instructions": instructions,
            "important_disclaimer": DISCLAIMERS.get(target_lang, DISCLAIMERS["en"]),
            "safety_flags": safety_flags,
            "source_url": source_url,
            "error_report": error_report,
        }

        await store.set_value(cache_key, final_output)
        await Actor.push_data(final_output)


if __name__ == "__main__":
    asyncio.run(main())
