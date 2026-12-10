import base64
import json
import os
import urllib.error
import urllib.request
from io import BytesIO

from PIL import Image, ImageFilter

OPENAI_API_KEY = (os.environ.get("OPENAI_API_KEY") or "").strip()
OPENAI_MODEL = (os.environ.get("OPENAI_SOCIAL_MODEL") or os.environ.get("OPENAI_MODEL") or "gpt-4.1-mini").strip()
OPENAI_TIMEOUT = int(os.environ.get("OPENAI_TIMEOUT", "60"))

POLICY_CONTEXT = """
Use the latest publicly known platform rules as of 2026 for:
- Facebook Community Standards (Meta): no nudity/sexual exploitation, no graphic violence/gore, no hate speech, no bullying/harassment, no scams/fraud, no regulated goods violations, no dangerous acts, no misinformation that causes harm, respect intellectual property/privacy.
- WhatsApp: follows Meta rules; no illegal/abusive content, no exploitation, no harmful misinformation, no spam/scams; private messaging but content can be reported.
- TikTok Community Guidelines: no sexual exploitation/nudity involving minors ever; adult nudity/sexual activity restricted, no graphic violence, no hate/harassment, no dangerous activities, no illegal drugs/regulated goods promotion, no scams, no misleading AI/deepfake harm, copyright/IP rules.
Be conservative. If uncertain, mark Medium risk and explain what to verify.
"""


def _configured():
    return bool(OPENAI_API_KEY)


def _image_data_url(img, max_side=1280):
    work = img.copy()
    work.thumbnail((max_side, max_side), Image.LANCZOS)
    if work.mode not in ("RGB", "L"):
        if work.mode in ("RGBA", "LA") or (work.mode == "P" and "transparency" in work.info):
            bg = Image.new("RGBA", work.size, (255, 255, 255, 255))
            src = work.convert("RGBA")
            bg.paste(src, mask=src.split()[-1])
            work = bg.convert("RGB")
        else:
            work = work.convert("RGB")
    else:
        work = work.convert("RGB")
    buf = BytesIO()
    work.save(buf, format="JPEG", quality=85, optimize=True)
    b64 = base64.b64encode(buf.getvalue()).decode("ascii")
    return "data:image/jpeg;base64," + b64


def _call_openai(image_data_url):
    if not _configured():
        raise RuntimeError("OPENAI_API_KEY is not configured on the server.")
    prompt = f"""You are a strict social-media content safety reviewer.
Review the uploaded image for posting risk on Facebook, WhatsApp, and TikTok.
{POLICY_CONTEXT}

Return ONLY valid JSON (no markdown) with this exact shape:
{{
  "overall_risk": "Low|Medium|High",
  "summary": "short plain summary",
  "platforms": [
    {{"platform":"Facebook","risk":"Low|Medium|High","verdict":"Safe to post|Needs changes|Do not post","reasons":["..."],"policy_areas":["..."],"fixes":["..."]}},
    {{"platform":"WhatsApp","risk":"Low|Medium|High","verdict":"Safe to post|Needs changes|Do not post","reasons":["..."],"policy_areas":["..."],"fixes":["..."]}},
    {{"platform":"TikTok","risk":"Low|Medium|High","verdict":"Safe to post|Needs changes|Do not post","reasons":["..."],"policy_areas":["..."],"fixes":["..."]}}
  ],
  "detected_issues": ["..."],
  "safe_edit_suggestions": ["..."],
  "not_fixable_by_editing": ["..."],
  "confidence": 0-100,
  "confidence_label": "High confidence|Medium confidence|Low confidence"
}}

Rules:
- Judge the actual visible content.
- If there is sexual content involving minors, violence/gore, hate symbols, or illegal sexual content: mark High and say Do not post; put issue in not_fixable_by_editing.
- For borderline/adult/suggestive/graphic copyrighted logos/medical gore/drugs/weapons: be conservative.
- If image is normal/safe, Low risk is fine.
- Keep reasons/fixes specific and practical.
- Do not claim 100% guarantee."""
    payload = {
        "model": OPENAI_MODEL,
        "temperature": 0.1,
        "response_format": {"type": "json_object"},
        "messages": [
            {"role": "system", "content": "You analyze images for social media policy risk. Output strict JSON only."},
            {"role": "user", "content": [
                {"type": "text", "text": prompt},
                {"type": "image_url", "image_url": {"url": image_data_url, "detail": "high"}},
            ]},
        ],
    }
    req = urllib.request.Request(
        "https://api.openai.com/v1/chat/completions",
        data=json.dumps(payload).encode("utf-8"),
        headers={
            "Authorization": f"Bearer {OPENAI_API_KEY}",
            "Content-Type": "application/json",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=OPENAI_TIMEOUT) as resp:
            body = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        detail = e.read().decode("utf-8", errors="ignore")[:300]
        raise RuntimeError(f"OpenAI API error ({e.code}): {detail}") from e
    except Exception as e:
        raise RuntimeError(f"OpenAI request failed: {e}") from e

    content = (((body.get("choices") or [{}])[0]).get("message") or {}).get("content") or "{}"
    if isinstance(content, list):
        # some SDK shapes; join text parts
        content = "".join(part.get("text", "") for part in content if isinstance(part, dict))
    try:
        data = json.loads(content)
    except Exception:
        # try to salvage JSON object
        start = content.find("{")
        end = content.rfind("}")
        if start != -1 and end > start:
            data = json.loads(content[start:end+1])
        else:
            raise RuntimeError("AI returned an unreadable response.")
    return data


def _risk_to_verdict(risk):
    r = (risk or "").strip().lower()
    if r == "high":
        return "dangerous"
    if r == "medium":
        return "caution"
    return "safe"


def _normalize_platform(p):
    name = str(p.get("platform") or "Platform").strip() or "Platform"
    risk = str(p.get("risk") or "Medium").strip().title()
    if risk not in ("Low", "Medium", "High"):
        risk = "Medium"
    verdict = str(p.get("verdict") or ("Safe to post" if risk=="Low" else "Needs changes")).strip()
    reasons = [str(x).strip() for x in (p.get("reasons") or []) if str(x).strip()][:6]
    policies = [str(x).strip() for x in (p.get("policy_areas") or []) if str(x).strip()][:6]
    fixes = [str(x).strip() for x in (p.get("fixes") or []) if str(x).strip()][:6]
    return {"platform": name, "risk": risk, "verdict": verdict, "reasons": reasons, "policy_areas": policies, "fixes": fixes}


def analyze_social_policy(img, filename, raw_bytes=None):
    if img is None:
        return {
            "verdict": "info",
            "headline": "No image to inspect",
            "confidence": 0,
            "confidence_label": "No image",
            "summary": "Upload a supported image to run the AI social media policy pre-check.",
            "signals": [],
            "details": [],
            "disclaimer": "This is a best-effort AI pre-check, not a guarantee of platform approval.",
        }
    if not _configured():
        return {
            "verdict": "info",
            "headline": "AI policy check not configured",
            "confidence": 0,
            "confidence_label": "Setup required",
            "summary": "Add OPENAI_API_KEY on the server (Vercel env) to enable ChatGPT/OpenAI social policy checking.",
            "signals": [
                {"name": "Required env", "detail": "OPENAI_API_KEY is missing on server.", "tone": "warn"},
                {"name": "Optional env", "detail": "OPENAI_SOCIAL_MODEL (default: gpt-4.1-mini) can be set for the vision model.", "tone": "info"},
            ],
            "details": [
                {"label": "Feature", "value": "Social Media Policy Check (AI)"},
                {"label": "Platforms", "value": "Facebook, WhatsApp, TikTok"},
                {"label": "Status", "value": "Not configured"},
            ],
            "disclaimer": "This feature uses an AI vision model for pre-checking. Platform decisions are final and policies change.",
        }

    data = _call_openai(_image_data_url(img))
    overall = str(data.get("overall_risk") or "Medium").strip().title()
    if overall not in ("Low", "Medium", "High"):
        overall = "Medium"
    confidence = int(max(0, min(100, float(data.get("confidence") or 60))))
    conf_label = str(data.get("confidence_label") or ("High confidence" if confidence >= 80 else "Medium confidence" if confidence >= 55 else "Low confidence"))
    summary = str(data.get("summary") or "AI review completed.").strip()
    platforms = [_normalize_platform(p) for p in (data.get("platforms") or [])]
    # ensure all three present
    have = {p["platform"].lower() for p in platforms}
    for name in ["Facebook", "WhatsApp", "TikTok"]:
        if name.lower() not in have:
            platforms.append({"platform": name, "risk": overall, "verdict": "Needs review", "reasons": ["No platform-specific result returned."], "policy_areas": [], "fixes": []})
    platforms = platforms[:3]

    detected = [str(x).strip() for x in (data.get("detected_issues") or []) if str(x).strip()][:10]
    fixes = [str(x).strip() for x in (data.get("safe_edit_suggestions") or []) if str(x).strip()][:10]
    not_fixable = [str(x).strip() for x in (data.get("not_fixable_by_editing") or []) if str(x).strip()][:10]

    signals = []
    for p in platforms:
        tone = "good" if p["risk"] == "Low" else ("warn" if p["risk"] == "Medium" else "bad")
        reason = p["reasons"][0] if p["reasons"] else "No specific issue flagged."
        signals.append({"name": f"{p['platform']}: {p['risk']} risk", "detail": reason, "tone": tone})
    for issue in detected[:4]:
        signals.append({"name": "Detected issue", "detail": issue, "tone": "warn" if overall != "High" else "bad"})
    for nf in not_fixable[:3]:
        signals.append({"name": "Not safe to bypass", "detail": nf, "tone": "bad"})

    details = [
        {"label": "Overall risk", "value": overall},
        {"label": "Model", "value": OPENAI_MODEL},
        {"label": "Checked platforms", "value": "Facebook, WhatsApp, TikTok"},
    ]
    for p in platforms:
        details.append({"label": f"{p['platform']} verdict", "value": f"{p['verdict']} ({p['risk']} risk)"})
        if p.get("policy_areas"):
            details.append({"label": f"{p['platform']} policy areas", "value": ", ".join(p["policy_areas"][:5])})
        if p.get("fixes"):
            details.append({"label": f"{p['platform']} suggested fixes", "value": " | ".join(p["fixes"][:4])})
    if fixes:
        details.append({"label": "Safe edit suggestions", "value": " | ".join(fixes[:6])})
    if not_fixable:
        details.append({"label": "Do not bypass by editing", "value": " | ".join(not_fixable[:4])})

    verdict = _risk_to_verdict(overall)
    headline = {
        "Low": "Low policy risk (pre-check)",
        "Medium": "Possible policy risk - review before posting",
        "High": "High policy risk - do not post as-is",
    }.get(overall, "Policy pre-check result")

    return {
        "verdict": verdict,
        "headline": headline,
        "confidence": confidence,
        "confidence_label": conf_label,
        "summary": summary,
        "signals": signals or [{"name": "No obvious issues detected", "detail": "AI did not flag clear policy violations, but this is not a guarantee.", "tone": "good"}],
        "details": details,
        "disclaimer": (
            "Best-effort AI pre-check only (not legal advice, not platform approval). "
            "Facebook/WhatsApp/TikTok make final moderation decisions and policies change. "
            "If content may violate rules (especially minors/sexual exploitation, graphic violence, hate, illegal goods), do not post or try to bypass."
        ),
        "platforms": platforms,
        "detected_issues": detected,
        "safe_edit_suggestions": fixes,
        "not_fixable_by_editing": not_fixable,
        "model": OPENAI_MODEL,
        "filename": filename,
    }
