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
            return str(await engine.localize_text(text, {"target_locale": target_lang}))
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


#                       Main Actor
# ------------------------------------------------------------
async def main() -> None:
    async with Actor:
        error_report = []

        actor_input = await Actor.get_input() or {}
        raw_input_name = actor_input.get("medicine_name", "Paracetamol")
        target_lang = actor_input.get("target_language", "en")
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

        search_term = raw_input_name
        if lingo_key:
            try:
                async with LingoDotDevEngine({"api_key": lingo_key}) as engine:
                    r = await engine.localize_text(
                        f"Medicine Name: {raw_input_name}",
                        {"target_locale": "en"},
                    )
                    search_term = str(r).split(":")[-1].strip(" .")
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
                    You are a pharmacist.
                    Create 5 short yet detailed dosage instructions for '{search_term}'.
                    Output JSON:
                    {{
                        "english_summary": ["..."],
                        "display_name": "{search_term}",
                        "safety_flags": {{
                            "take_with_food": bool,
                            "avoid_alcohol": bool,
                            "may_cause_drowsiness": bool,
                            "pregnancy_warning": bool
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
                            english_summary, {"target_locale": target_lang}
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
