# -*- coding: utf-8 -*-
"""RPH (Rancangan Pengajaran Harian) module — full document generation & export.

Teachers enter lesson details, the AI (or an offline template) builds a
complete structured RPH, and the backend exports it as a professional A4 PDF
or Word document. Edits made in the preview are sent back and reflected in
the exported files.
"""
import io
import json
import os
import re
from datetime import datetime
from functools import wraps
from pathlib import Path
from uuid import uuid4

from flask import (
    Blueprint, render_template, request, session, redirect, url_for,
    jsonify, Response, flash,
)

from db import get_db, get_setting
from i18n import t
import userstore
import study_engine
from rph_doc import build_rph_pdf, build_rph_docx, RPH_SECTIONS, META_FIELDS
from ai_provider import (
    complete, configured, analyze_image, vision_configured,
    AIAuthError, AIRateLimitError, AITimeoutError,
)
from esig import save_signature_image, signature_path
from security import is_blocked, record

bp = Blueprint("rph", __name__, url_prefix="/rph")

_BASE = Path(__file__).resolve().parent
_TMP = Path(__import__("os").environ.get("TEACHFLOW_UPLOAD_ROOT", str(_BASE / "uploads"))) / "rph"
_TMP.mkdir(parents=True, exist_ok=True)
_IMG = _TMP / "images"
_IMG.mkdir(parents=True, exist_ok=True)

LANGS = {"en": "English", "ms": "Bahasa Malaysia", "ta": "Tamil"}
ALLOWED_IMG = (".jpg", ".jpeg", ".png", ".webp")
ALLOWED_DOC = (".pdf", ".docx", ".txt")
MAX_UPLOAD = 25 * 1024 * 1024  # 25 MB per-file cap for chat uploads

# RPH generation targets DeepSeek's stronger reasoning model (verified to
# support JSON mode). Scoped to RPH so other modules keep their model setting.
RPH_MODEL = os.environ.get("TEACHFLOW_RPH_MODEL", "deepseek-v4-pro")

# The full RPH schema the chat assistant must return as JSON.
_RPH_KEYS = [k for k, _, _ in RPH_SECTIONS]
_RPH_META = ["school", "teacher", "subject", "class", "sub_topic", "date", "day", "duration", "topic"]
_RPH_ALL = _RPH_META + _RPH_KEYS


def login_required(f):
    @wraps(f)
    def wrapper(*args, **kwargs):
        if "user_id" not in session:
            return redirect(url_for("auth.login"))
        return f(*args, **kwargs)
    return wrapper


def _teacher():
    u = userstore.get_by_id(session["user_id"])
    return {
        "name": (u or {}).get("name") or session.get("name") or "",
        "school": get_setting("school_name") or "SJK(T) Sepang",
    }


def _audit(action, details=""):
    """Append an audit-log entry for the current user (never fails the request)."""
    try:
        db = get_db()
        db.execute("INSERT INTO audit_logs (user_id, action, details, ip) VALUES (?,?,?,?)",
                   (session["user_id"], action, details, request.remote_addr or ""))
        db.commit()
        db.close()
    except Exception:
        pass


# Per-user AI rate limit (in-memory, per process): 30 calls per 5 minutes.
AI_RATE_LIMIT = 30
AI_RATE_WINDOW = 300


def _json_body():
    return request.get_json(silent=True) or {}


def _index_curriculum_file(path, filename, teacher_id):
    """Extract + chunk + embed a DSKP/curriculum file into rph_curriculum_chunks.

    Returns the number of chunks stored, or 0 on failure/empty text.
    """
    ext = Path(filename).suffix.lower()
    kind = {".pdf": "pdf", ".docx": "docx", ".txt": "txt"}.get(ext)
    if not kind:
        return 0
    try:
        pages = study_engine.extract_pages(path, kind)
    except Exception:
        return 0
    db = get_db()
    n = 0
    for page_no, text in pages:
        if not (text or "").strip():
            continue
        for i, chunk in enumerate(study_engine.chunk_text(text)):
            db.execute(
                "INSERT INTO rph_curriculum_chunks (teacher_id, source_name, page, idx, text, vec) VALUES (?,?,?,?,?,?)",
                (teacher_id, filename, page_no, i, chunk, study_engine.embed_text(chunk)),
            )
            n += 1
    db.commit()
    db.close()
    return n


def _retrieve_curriculum(query, teacher_id, top_k=5):
    """BM25/embedding retrieval over the teacher's uploaded curriculum chunks."""
    db = get_db()
    rows = db.execute(
        "SELECT source_name, page, text, vec FROM rph_curriculum_chunks WHERE teacher_id = ?",
        (teacher_id,),
    ).fetchall()
    db.close()
    if not rows:
        return []
    chunks = [{"text": r["text"], "source": r["source_name"], "page": r["page"], "vec": r["vec"]} for r in rows]
    return study_engine.retrieve_embedded(chunks, query, top_k=top_k)


# ---------------------------------------------------------------------------
# RPH generation
# ---------------------------------------------------------------------------
def _ai_rph(fields, lang):
    """Ask DeepSeek for a structured RPH JSON. Returns a dict or None."""
    from ai_provider import complete, configured
    if not configured():
        return None
    keys = [k for k, _, _ in RPH_SECTIONS]
    system = (
        "You are an expert Malaysian teacher writing a complete RPH "
        "(Rancangan Pengajaran Harian) aligned with KSSR/KSSM. "
        "Output ONLY valid JSON, no markdown, no commentary, with EXACTLY these keys: "
        + json.dumps(keys) +
        ". Rules: 'objectives', 'success_criteria', 'bbm' and 'emk' are arrays of strings; "
        "'activities' is an array of objects {step, time, detail}; every other key is a string. "
        "Never invent official curriculum standards (SK/SP); use teacher-provided references, and "
        "if unknown leave them blank or state 'to be confirmed'. "
        "Write ALL content in " + LANGS.get(lang, "English") + "."
    )
    user = "Lesson details: " + json.dumps(fields, ensure_ascii=False)
    try:
        raw = complete([{"role": "system", "content": system},
                        {"role": "user", "content": user}],
                       max_tokens=4000, temperature=0.3, json_mode=True,
                       model=RPH_MODEL)
    except Exception:
        return None
    return _parse_rph_json(raw)


def _parse_rph_json(raw):
    text = (raw or "").strip()
    text = re.sub(r"^```(?:json)?\s*", "", text)
    text = re.sub(r"\s*```$", "", text)
    try:
        data = json.loads(text)
    except ValueError:
        m = re.search(r"\{.*\}", text, re.S)
        if not m:
            return None
        try:
            data = json.loads(m.group(0))
        except ValueError:
            return None
    if not isinstance(data, dict):
        return None
    return data


def _offline_rph(fields, lang):
    """Deterministic, complete RPH template when no API key is configured."""
    topic = fields.get("topic") or ""
    subject = fields.get("subject") or ""
    cls = fields.get("class") or ""
    T = {
        "en": {
            "sk": "Content standard related to %s." % topic,
            "sp": "Learning standard for %s appropriate to the class level." % topic,
            "objectives": ["By the end of the lesson, pupils will be able to state the key ideas about %s." % topic,
                           "By the end of the lesson, pupils will be able to apply %s in a simple task." % topic,
                           "By the end of the lesson, pupils will be able to explain %s in their own words." % topic],
            "success_criteria": ["Pupils can state at least 2 key points about %s." % topic,
                                 "Pupils can complete the given activity with minimal guidance."],
            "set_induksi": "Begin with a short question-and-answer session to activate prior knowledge about %s." % topic,
            "activities": [
                {"step": "Langkah 1", "time": "10 min", "detail": "Teacher introduces %s with examples and whole-class discussion." % topic},
                {"step": "Langkah 2", "time": "20 min", "detail": "Pupils work in groups on a guided activity about %s." % topic},
                {"step": "Langkah 3", "time": "20 min", "detail": "Groups present their findings; teacher clarifies misconceptions."},
                {"step": "Langkah 4", "time": "10 min", "detail": "Teacher summarises the lesson and links to the next lesson."},
            ],
            "bbm": ["Textbook", "Worksheets", "Whiteboard / projector"],
            "pak21": "Group work (Think-Pair-Share) to encourage collaboration.",
            "kbat": "Analysis and application questions during the main activity.",
            "emk": ["Values", "Language"],
            "pbd": "Observation and a short written task to assess understanding.",
            "remedial": "Pupils who struggle receive a simpler worksheet and one-to-one guidance.",
            "enrichment": "Pupils who finish early attempt an extension task with a higher-order question.",
            "reflection": "Review whether the objectives were met and note any adjustments for the next lesson.",
            "previous_knowledge": "Pupils have basic prior knowledge related to %s." % topic,
            "strategies": "Direct instruction combined with guided practice and collaborative group work.",
            "values": "Cooperation, responsibility and curiosity.",
        },
        "ms": {
            "sk": "Standard kandungan berkaitan dengan %s." % topic,
            "sp": "Standard pembelajaran bagi %s yang sesuai dengan tahap kelas." % topic,
            "objectives": ["Pada akhir pelajaran, murid dapat menyatakan idea utama tentang %s." % topic,
                           "Pada akhir pelajaran, murid dapat mengaplikasikan %s dalam tugasan ringkas." % topic,
                           "Pada akhir pelajaran, murid dapat menerangkan %s dengan perkataan sendiri." % topic],
            "success_criteria": ["Murid dapat menyatakan sekurang-kurangnya 2 perkara utama tentang %s." % topic,
                                 "Murid dapat menyiapkan aktiviti yang diberi dengan bimbingan minimum."],
            "set_induksi": "Mulakan dengan sesi soal jawab ringkas untuk mencungkil pengetahuan sedia ada tentang %s." % topic,
            "activities": [
                {"step": "Langkah 1", "time": "10 min", "detail": "Guru memperkenalkan %s dengan contoh dan perbincangan kelas." % topic},
                {"step": "Langkah 2", "time": "20 min", "detail": "Murid bekerja dalam kumpulan untuk aktiviti berpandu tentang %s." % topic},
                {"step": "Langkah 3", "time": "20 min", "detail": "Kumpulan membentangkan hasil; guru membetulkan salah faham."},
                {"step": "Langkah 4", "time": "10 min", "detail": "Guru merumus pelajaran dan mengaitkan dengan pelajaran seterusnya."},
            ],
            "bbm": ["Buku teks", "Lembaran kerja", "Papan putih / projektor"],
            "pak21": "Kerja berkumpulan (Think-Pair-Share) untuk menggalakkan kerjasama.",
            "kbat": "Soalan analisis dan aplikasi semasa aktiviti utama.",
            "emk": ["Nilai", "Bahasa"],
            "pbd": "Pemerhatian dan tugasan bertulis ringkas untuk menilai kefahaman.",
            "remedial": "Murid yang lemah menerima lembaran kerja ringkas dan bimbingan individu.",
            "enrichment": "Murid yang pantas menyiapkan tugasan lanjutan dengan soalan aras tinggi.",
            "reflection": "Semak sama ada objektif tercapai dan catat penambahbaikan untuk pelajaran seterusnya.",
            "previous_knowledge": "Murid telah mempunyai pengetahuan asas berkaitan %s." % topic,
            "strategies": "Pengajaran langsung digabungkan dengan latihan terbimbing dan kerja kumpulan kolaboratif.",
            "values": "Kerjasama, tanggungjawab dan rasa ingin tahu.",
        },
        "ta": {
            "sk": "%s தொடர்பான உள்ளடக்கத் தரம்." % topic,
            "sp": "வகுப்பு நிலைக்கு ஏற்ப %s க்கான கற்றல் தரம்." % topic,
            "objectives": ["பாட முடிவில் மாணவர்கள் %s பற்றிய முக்கிய கருத்துகளைக் கூற முடியும்." % topic,
                           "பாட முடிவில் மாணவர்கள் %s ஐ எளிய பணியில் பயன்படுத்த முடியும்." % topic,
                           "பாட முடிவில் மாணவர்கள் %s ஐத் தங்கள் சொற்களில் விளக்க முடியும்." % topic],
            "success_criteria": ["மாணவர்கள் %s பற்றி குறைந்தது 2 முக்கிய கருத்துகளைக் கூறலாம்." % topic,
                                 "மாணவர்கள் வழங்கப்பட்ட செயலை குறைந்த வழிகாட்டலுடன் முடிக்கலாம்."],
            "set_induksi": "%s பற்றிய முன் அறிவைத் தூண்ட குறுகிய கேள்வி-பதில் அமர்வுடன் தொடங்குங்கள்." % topic,
            "activities": [
                {"step": "படி 1", "time": "10 நிமி", "detail": "ஆசிரியர் %s ஐ எடுத்துக்காட்டுகளுடன் அறிமுகப்படுத்துகிறார்." % topic},
                {"step": "படி 2", "time": "20 நிமி", "detail": "மாணவர்கள் %s பற்றி குழுவாக வழிகாட்டப்பட்ட செயலைச் செய்கிறார்கள்." % topic},
                {"step": "படி 3", "time": "20 நிமி", "detail": "குழுக்கள் முடிவுகளை வழங்குகின்றன; ஆசிரியர் தவறுகளைத் திருத்துகிறார்."},
                {"step": "படி 4", "time": "10 நிமி", "detail": "ஆசிரியர் பாடத்தைச் சுருக்கி அடுத்த பாடத்துடன் இணைக்கிறார்."},
            ],
            "bbm": ["பாடநூல்", "பயிற்சித் தாள்கள்", "வெள்ளைப் பலகை / திரைப்படி"],
            "pak21": "ஒத்துழைப்பை ஊக்குவிக்க குழு செயல்பாடு (Think-Pair-Share).",
            "kbat": "முக்கிய செயலின்போது பகுப்பாய்வு மற்றும் பயன்பாட்டு கேள்விகள்.",
            "emk": ["மதிப்புகள்", "மொழி"],
            "pbd": "புரிதலை மதிப்பிட கவனிப்பு மற்றும் குறுகிய எழுத்துப் பணி.",
            "remedial": "பின்தங்கிய மாணவர்களுக்கு எளிய பயிற்சித் தாளும் தனி வழிகாட்டலும்.",
            "enrichment": "முன்னேறிய மாணவர்கள் உயர்நிலை கேள்வியுடன் கூடிய நீட்டிப்பு பணியைச் செய்கிறார்கள்.",
            "reflection": "குறிக்கோள்கள் எட்டப்பட்டதா எனச் சரிபார்த்து அடுத்த பாடத்திற்கான மாற்றங்களைக் குறிக்கவும்.",
            "previous_knowledge": "%s தொடர்பான அடிப்படை அறிவு மாணவர்களுக்கு ஏற்கனவே உள்ளது." % topic,
            "strategies": "நேரடி கற்பித்தல், வழிகாட்டப்பட்ட பயிற்சி மற்றும் குழு செயல்பாடு ஆகியவற்றின் கலவை.",
            "values": "ஒத்துழைப்பு, பொறுப்புணர்வு மற்றும் ஆர்வம்.",
        },
    }.get(lang) or {
        "sk": "Content standard related to %s." % topic,
        "sp": "Learning standard for %s appropriate to the class level." % topic,
        "objectives": ["By the end of the lesson, pupils will be able to state the key ideas about %s." % topic],
        "success_criteria": ["Pupils can state at least 2 key points about %s." % topic],
        "set_induksi": "Begin with a short Q&A to activate prior knowledge about %s." % topic,
        "activities": [{"step": "Step 1", "time": "10 min", "detail": "Introduce %s with examples." % topic}],
        "bbm": ["Textbook", "Worksheets"],
        "pak21": "Group work.",
        "kbat": "Analysis questions.",
        "emk": ["Values"],
        "pbd": "Observation and written task.",
        "remedial": "Simpler worksheet for struggling pupils.",
        "enrichment": "Extension task for fast finishers.",
        "reflection": "Review objective attainment.",
        "previous_knowledge": "Pupils have basic prior knowledge related to %s." % topic,
        "strategies": "Direct instruction and guided practice.",
        "values": "Cooperation and curiosity.",
    }
    return {
        "school": fields.get("school") or "SJK(T) Sepang",
        "teacher": fields.get("teacher") or "",
        "subject": subject,
        "class": cls,
        "sub_topic": fields.get("sub_topic") or "",
        "date": fields.get("date") or "",
        "day": fields.get("day") or "",
        "duration": fields.get("duration") or "60 minit",
        "topic": topic,
        **T,
    }


def _normalise_rph(data, fields):
    """Merge generated/edited content with meta fields and coerce types."""
    keys = [k for k, _, _ in RPH_SECTIONS]
    out = {
        "school": fields.get("school") or data.get("school") or "SJK(T) Sepang",
        "teacher": fields.get("teacher") or data.get("teacher") or "",
        "subject": fields.get("subject") or data.get("subject") or "",
        "class": fields.get("class") or data.get("class") or "",
        "sub_topic": fields.get("sub_topic") or data.get("sub_topic") or "",
        "date": fields.get("date") or data.get("date") or "",
        "day": fields.get("day") or data.get("day") or "",
        "duration": fields.get("duration") or data.get("duration") or "60 minit",
        "topic": fields.get("topic") or data.get("topic") or "",
    }
    for key, _, kind in RPH_SECTIONS:
        val = data.get(key)
        if kind == "list":
            if isinstance(val, str):
                val = [x for x in (v.strip() for v in val.split("\n")) if x]
            if not isinstance(val, list):
                val = []
            out[key] = val
        elif kind == "steps":
            steps = val if isinstance(val, list) else []
            clean = []
            for s in steps:
                if isinstance(s, dict):
                    clean.append({"step": s.get("step", ""), "time": s.get("time", ""),
                                  "teacher": s.get("teacher", ""), "student": s.get("student", ""),
                                  "detail": s.get("detail", "")})
                else:
                    clean.append({"step": "", "time": "", "teacher": "", "student": "", "detail": str(s)})
            out[key] = clean
        else:
            out[key] = str(val or "")
    return out


# ---------------------------------------------------------------------------
# Pages
# ---------------------------------------------------------------------------
@bp.route("/")
@login_required
def index():
    lang_code = session.get("lang", "en")
    db = get_db()
    chats = db.execute(
        "SELECT id, title, updated_at FROM rph_chats WHERE teacher_id = ? ORDER BY updated_at DESC",
        (session["user_id"],),
    ).fetchall()
    db.close()
    return render_template("rph_chat.html",
                           sections=RPH_SECTIONS, meta=META_FIELDS, lang_code=lang_code,
                           sections_json=json.dumps(RPH_SECTIONS),
                           meta_json=json.dumps(META_FIELDS),
                           teacher_json=json.dumps(_teacher()),
                           vision=vision_configured(),
                           is_admin=userstore.is_admin_role(session.get("role")),
                           chats=[dict(r) for r in chats])


# ---------------------------------------------------------------------------
# Conversational RPH chat
# ---------------------------------------------------------------------------
def _parse_rph_json(raw):
    """Parse an AI JSON response into {reply, rph} or None."""
    text = (raw or "").strip()
    text = re.sub(r"^```(?:json)?\s*", "", text)
    text = re.sub(r"\s*```$", "", text)
    try:
        data = json.loads(text)
    except ValueError:
        m = re.search(r"\{.*\}", text, re.S)
        if not m:
            return None
        try:
            data = json.loads(m.group(0))
        except ValueError:
            return None
    if not isinstance(data, dict):
        return None
    return data


def _coerce_rph(data, base):
    """Merge AI output onto the existing RPH, coercing types per section kind."""
    out = dict(base or {})
    # meta fields (strings)
    for k in _RPH_META:
        if k in data and data[k] is not None:
            out[k] = str(data[k])
    # section fields
    for key, _, kind in RPH_SECTIONS:
        if key not in data:
            continue
        val = data[key]
        if kind == "list":
            if isinstance(val, list):
                out[key] = [str(x) for x in val]
            elif isinstance(val, str):
                out[key] = [x.strip() for x in val.split("\n") if x.strip()]
            else:
                out[key] = []
        elif kind == "steps":
            steps = val if isinstance(val, list) else []
            clean = []
            for s in steps:
                if isinstance(s, dict):
                    clean.append({"step": str(s.get("step", "")), "time": str(s.get("time", "")),
                                  "teacher": str(s.get("teacher", "")), "student": str(s.get("student", "")),
                                  "detail": str(s.get("detail", ""))})
                else:
                    clean.append({"step": "", "time": "", "teacher": "", "student": "", "detail": str(s)})
            out[key] = clean
        else:
            out[key] = str(val or "")
    return out


def _parse_minutes(text):
    m = re.search(r"(\d+)", str(text or ""))
    return int(m.group(1)) if m else None


def _activity_minutes(rph):
    total = 0
    for s in rph.get("activities") or []:
        if isinstance(s, dict):
            m = re.search(r"(\d+)", str(s.get("time") or ""))
            if m:
                total += int(m.group(1))
    return total


def _qc_rph(rph):
    """Deterministic quality checks. Returns a list of {ok, msg}.

    Honest by design: 'measurable objectives' and similar checks use heuristics,
    and curriculum standards are explicitly flagged as unverified.
    """
    checks = []

    def add(cond, msg):
        checks.append({"ok": bool(cond), "msg": msg})

    for key, label, kind in RPH_SECTIONS:
        val = rph.get(key)
        if kind == "list":
            has = isinstance(val, list) and len(val) > 0
        elif kind == "steps":
            has = isinstance(val, list) and len(val) > 0
        else:
            has = bool(str(val or "").strip())
        add(has, label)

    add(bool(str(rph.get("subject") or "").strip()), "Mata pelajaran diisi")
    add(bool(str(rph.get("class") or "").strip()), "Kelas diisi")
    add(bool(str(rph.get("topic") or "").strip()), "Topik diisi")

    objectives = rph.get("objectives") or []
    measurable = any(re.search(r"dapat|mampu|boleh|able to|\bcan\b|\bwill be able\b", str(o), re.I)
                     for o in objectives)
    add(measurable, "Objektif boleh diukur (heuristik kata kerja)")

    steps = rph.get("activities") or []
    add(all(isinstance(s, dict) and str(s.get("detail") or "").strip() for s in steps),
        "Setiap langkah aktiviti ada penerangan")

    dur = _parse_minutes(rph.get("duration"))
    total = _activity_minutes(rph)
    if dur is None:
        add(False, "Tempoh tidak boleh disahkan (tiada angka)")
    else:
        diff = abs(total - dur)
        if diff <= 5:
            add(True, "Jumlah masa aktiviti (%d min) selari dengan tempoh (%d min)" % (total, dur))
        else:
            add(False, "Jumlah masa aktiviti (%d min) tidak padan tempoh (%d min)" % (total, dur))

    add(bool(str(rph.get("pbd") or "").strip()), "Pentaksiran (PBD) diisi")
    add(bool(rph.get("bbm")), "BBM diisi")
    add(bool(str(rph.get("pak21") or "").strip()), "PAK21 diisi")
    add(bool(str(rph.get("kbat") or "").strip()), "KBAT diisi")
    add(bool(rph.get("emk")), "EMK diisi")

    checks.append({"ok": True, "msg": "SK/SP perlu disahkan terhadap dokumen rasmi (tidak disahkan automatik)", "note": True})
    return checks


def _qc_summary(rph):
    checks = _qc_rph(rph)
    passed = sum(1 for c in checks if c.get("ok") and not c.get("note"))
    total = sum(1 for c in checks if not c.get("note"))
    warnings = [c["msg"] for c in checks if not c.get("ok")]
    notes = [c["msg"] for c in checks if c.get("note")]
    return {"passed": passed, "total": total, "warnings": warnings, "notes": notes}


def _chat_system(current_rph, lang, curriculum=None):
    lang_name = LANGS.get(lang, "English")
    type_map = {}
    for key, _, kind in RPH_SECTIONS:
        if kind == "list":
            type_map[key] = "list of strings"
        elif kind == "steps":
            type_map[key] = "list of {step, time, teacher, student, detail}"
        else:
            type_map[key] = "string"
    schema_desc = json.dumps(
        {"meta": {k: "string" for k in _RPH_META}, "sections": type_map},
        ensure_ascii=False)
    if curriculum is None:
        curr_ctx = ""
    elif curriculum:
        refs = "\n".join("[%s p.%s] %s" % (c["source"], c["page"], c["text"][:600]) for c in curriculum[:5])
        curr_ctx = ("\n\nCURRICULUM REFERENCES (from the teacher's uploaded DSKP). Use these for SK/SP and "
                    "cite the source + page. Do not invent codes beyond these:\n" + refs)
    else:
        curr_ctx = ("\n\nNo matching curriculum reference was found in the teacher's uploaded DSKP. "
                    "Leave SK/SP blank or mark them 'to be confirmed'.")
    return (
        "You are an expert Malaysian teacher and RPH (Rancangan Pengajaran Harian) assistant. "
        "You hold a complete structured RPH and edit it through conversation. "
        "Respond ONLY with valid JSON (no markdown) of exactly this shape: "
        '{"reply": "<short natural-language confirmation, 1-3 sentences, in ' + lang_name + '>", '
        '"rph": <the FULL updated RPH object>}. '
        "The rph object must always contain EVERY key in this schema: " + json.dumps(_RPH_ALL, ensure_ascii=False) + ". "
        "Types: " + schema_desc + ". "
        "Each activity step must describe the teacher's actions (in 'teacher') and the students' "
        "actions (in 'student') separately, plus a short combined 'detail'. Avoid generic filler "
        "like 'teacher explains and students listen' — be specific and practical. "
        "Understand these instruction kinds: add, remove, edit, rewrite, replace, expand, shorten, "
        "translate, improve, rearrange, regenerate, change format. "
        "ONLY modify the section(s) the teacher asked about; keep all unrelated sections exactly as they are. "
        "When the teacher changes the duration, recalculate activity times so they sum exactly to the duration. "
        "Never invent official curriculum standards (SK/SP); use teacher-provided references, and if unknown "
        "leave them blank or state 'to be confirmed'. "
        "Never invent dates, names or results. "
        "Write content in " + lang_name + ". "
        "CURRENT RPH STATE:\n" + json.dumps(current_rph or {}, ensure_ascii=False) + curr_ctx
    )


@bp.route("/chat/new", methods=["POST"])
@login_required
def chat_new():
    db = get_db()
    cur = db.execute(
        "INSERT INTO rph_chats (teacher_id, title, rph_json) VALUES (?,?,?)",
        (session["user_id"], t("rph_default_title", session.get("lang", "en")), "{}"),
    )
    db.commit()
    cid = cur.lastrowid
    db.close()
    return jsonify({"id": cid})


@bp.route("/chat/<int:cid>")
@login_required
def chat_get(cid):
    db = get_db()
    chat = db.execute(
        "SELECT id, title, rph_json FROM rph_chats WHERE id = ? AND teacher_id = ?",
        (cid, session["user_id"]),
    ).fetchone()
    if not chat:
        db.close()
        return jsonify({"error": "not_found"}), 404
    msgs = db.execute(
        "SELECT id, role, content, created_at FROM rph_chat_messages WHERE chat_id = ? ORDER BY id",
        (cid,),
    ).fetchall()
    db.close()
    rph = json.loads(chat["rph_json"] or "{}")
    return jsonify({
        "id": chat["id"], "title": chat["title"], "rph": rph,
        "messages": [{"id": m["id"], "role": m["role"], "content": m["content"],
                      "created_at": m["created_at"]} for m in msgs],
    })


@bp.route("/chat/<int:cid>/rename", methods=["POST"])
@login_required
def chat_rename(cid):
    title = (request.get_json(silent=True) or {}).get("title", "").strip()
    if not title:
        return jsonify({"error": "empty"}), 400
    db = get_db()
    db.execute("UPDATE rph_chats SET title = ? WHERE id = ? AND teacher_id = ?",
               (title[:120], cid, session["user_id"]))
    db.commit()
    db.close()
    return jsonify({"ok": True})


@bp.route("/chat/<int:cid>/delete", methods=["POST"])
@login_required
def chat_delete(cid):
    db = get_db()
    db.execute("DELETE FROM rph_chat_messages WHERE chat_id = ?", (cid,))
    db.execute("DELETE FROM rph_chats WHERE id = ? AND teacher_id = ?", (cid, session["user_id"]))
    db.commit()
    db.close()
    return jsonify({"ok": True})


@bp.route("/chat/clear", methods=["POST"])
@login_required
def chat_clear():
    db = get_db()
    db.execute(
        "DELETE FROM rph_chat_messages WHERE chat_id IN (SELECT id FROM rph_chats WHERE teacher_id = ?)",
        (session["user_id"],),
    )
    db.execute("DELETE FROM rph_chats WHERE teacher_id = ?", (session["user_id"],))
    db.commit()
    db.close()
    return jsonify({"ok": True})


@bp.route("/chat/<int:cid>/save", methods=["POST"])
@login_required
def chat_save(cid):
    """Persist the current RPH state into the saved rph_documents table."""
    payload = _json_body()
    rph = payload.get("rph") or {}
    db = get_db()
    chat = db.execute("SELECT id FROM rph_chats WHERE id = ? AND teacher_id = ?",
                      (cid, session["user_id"])).fetchone()
    if not chat:
        db.close()
        return jsonify({"error": "not_found"}), 404
    cur = db.execute(
        "INSERT INTO rph_documents (teacher_id, title, subject, class_name, rph_json) VALUES (?,?,?,?,?)",
        (session["user_id"], rph.get("topic") or "RPH", rph.get("subject") or "",
         rph.get("class") or "", json.dumps(rph, ensure_ascii=False)),
    )
    db.commit()
    rid = cur.lastrowid
    db.close()
    _audit("rph_save", "doc=%s" % rid)
    return jsonify({"ok": True, "id": rid})


@bp.route("/chat/<int:cid>/send", methods=["POST"])
@login_required
def chat_send(cid):
    """Handle a teacher message: generate or edit the RPH conversationally.

    Returns JSON (not SSE) with the assistant reply and the full updated RPH,
    because we need the structured RPH back reliably for the live editor.
    The reply is rendered with a client-side typewriter effect.
    """
    payload = _json_body()
    message = (payload.get("message") or "").strip()
    image_notes = payload.get("image_notes") or ""
    if not message and not image_notes:
        return jsonify({"error": "empty"}), 400

    db = get_db()
    chat = db.execute(
        "SELECT id, rph_json FROM rph_chats WHERE id = ? AND teacher_id = ?",
        (cid, session["user_id"]),
    ).fetchone()
    if not chat:
        db.close()
        return jsonify({"error": "not_found"}), 404
    current_rph = json.loads(chat["rph_json"] or "{}") or {}

    # Capture recent conversation history (oldest -> newest) before appending
    # this turn, so the assistant has real conversational memory.
    prior = db.execute(
        "SELECT role, content FROM rph_chat_messages WHERE chat_id = ? ORDER BY id DESC LIMIT ?",
        (cid, 8)).fetchall()
    prior = list(reversed(prior))

    # Store the user message (with image note appended if present)
    user_content = message
    if image_notes:
        img_prefix = t("rph_img_analysis_prefix", session.get("lang", "en"))
        user_content = message + ("\n\n" + img_prefix + "\n" + image_notes if message else
                                  img_prefix + "\n" + image_notes)
    db.execute("INSERT INTO rph_chat_messages (chat_id, role, content) VALUES (?,?,?)",
               (cid, "user", user_content))
    db.commit()

    lang = session.get("lang", "en")
    reply = ""
    new_rph = current_rph

    cur_query = " ".join(filter(None, [message, str(current_rph.get("subject") or ""),
                                       str(current_rph.get("class") or ""),
                                       str(current_rph.get("topic") or "")]))
    curriculum = _retrieve_curriculum(cur_query, session["user_id"], top_k=5)

    if configured():
        rl_key = "rph_ai:%s" % session["user_id"]
        try:
            if is_blocked(rl_key, AI_RATE_LIMIT, AI_RATE_WINDOW):
                raise AIRateLimitError("local_limit")
            record(rl_key)
            messages = [{"role": "system", "content": _chat_system(current_rph, lang, curriculum)}]
            messages += [{"role": p["role"], "content": p["content"]} for p in prior]
            messages.append({"role": "user", "content": user_content})
            raw = complete(messages, max_tokens=4000, temperature=0.3, json_mode=True,
                           model=RPH_MODEL)
            parsed = _parse_rph_json(raw)
            if parsed and isinstance(parsed.get("rph"), dict):
                new_rph = _coerce_rph(parsed["rph"], current_rph)
                reply = str(parsed.get("reply") or t("rph_reply_updated", lang))
            elif parsed and parsed.get("reply"):
                reply = str(parsed["reply"])
                new_rph = _coerce_rph(parsed, current_rph)
            else:
                reply = t("rph_reply_error", lang)
        except AIAuthError:
            reply = t("rph_err_auth", lang)
        except AIRateLimitError:
            reply = t("rph_err_rate", lang)
        except AITimeoutError:
            reply = t("rph_err_timeout", lang)
        except Exception:
            reply = t("rph_err_generic", lang)
    else:
        # No key: offline fallback — generate a template RPH if none exists.
        if not current_rph or not current_rph.get("topic"):
            new_rph = _offline_rph({"topic": message, "subject": "", "class": "",
                                    "date": "", "day": "", "duration": "60 minit",
                                    "teacher": _teacher().get("name", ""), "school": _teacher().get("school", "")}, lang)
            reply = t("rph_offline_first", lang)
        else:
            reply = t("rph_offline_edit", lang)

    # Store assistant reply + updated state
    db.execute("INSERT INTO rph_chat_messages (chat_id, role, content) VALUES (?,?,?)",
               (cid, "assistant", reply))
    # Auto-title from topic on first real content
    title = new_rph.get("topic") or new_rph.get("subject")
    if title:
        db.execute("UPDATE rph_chats SET title = ? WHERE id = ?", (str(title)[:120], cid))
    db.execute("UPDATE rph_chats SET rph_json = ?, updated_at = datetime('now') WHERE id = ?",
               (json.dumps(new_rph, ensure_ascii=False), cid))
    db.commit()
    db.close()

    return jsonify({"reply": reply, "rph": new_rph, "quality": _qc_summary(new_rph)})


@bp.route("/chat/upload", methods=["POST"])
@login_required
def chat_upload():
    """Upload an image and (if a vision model is configured) analyse it."""
    f = request.files.get("file")
    if not f or not f.filename:
        return jsonify({"error": "no_file"}), 400
    ext = Path(f.filename).suffix.lower()
    f.seek(0, 2)
    size = f.tell()
    f.seek(0)
    if size > MAX_UPLOAD:
        return jsonify({"error": "too_large"}), 413
    if ext in ALLOWED_DOC:
        name = uuid4().hex + ext
        path = _IMG / name
        f.save(path)
        n = _index_curriculum_file(str(path), f.filename, session["user_id"])
        try:
            path.unlink(missing_ok=True)
        except OSError:
            pass
        if n == 0:
            return jsonify({"error": "no_text"}), 400
        return jsonify({"doc": True, "indexed": n, "name": f.filename})
    if ext not in ALLOWED_IMG:
        return jsonify({"error": "bad_type"}), 400
    name = uuid4().hex + ext
    f.save(_IMG / name)
    db = get_db()
    db.execute("INSERT INTO rph_images (teacher_id, name) VALUES (?,?)", (session["user_id"], name))
    db.commit()
    db.close()
    url = url_for("rph.chat_image", name=name)

    notes = ""
    vision_ok = False
    if vision_configured():
        import base64
        lang = session.get("lang", "en")
        data_url = "data:image/" + ext.lstrip(".") + ";base64," + base64.b64encode((_IMG / name).read_bytes()).decode()
        vprompt = {
            "en": "Analyse this image for RPH (lesson plan) context. Identify any topic, learning standard, question or activity. Give a brief summary.",
            "ms": "Analisis imej ini untuk konteks RPH (Rancangan Pengajaran Harian). Kenal pasti topik, standard pembelajaran, soalan, atau aktiviti yang berkaitan. Berikan ringkasan ringkas.",
            "ta": "RPH (பாடத் திட்டம்) சூழலுக்காக இந்தப் படத்தை பகுப்பாய்வு செய்யவும். தலைப்பு, கற்றல் தரம், கேள்வி அல்லது செயல்பாட்டை அடையாளம் காணவும். சுருக்கமான சுருக்கத்தை வழங்கவும்.",
        }.get(lang, "Analisis imej ini untuk konteks RPH (Rancangan Pengajaran Harian).")
        try:
            analysis = analyze_image(data_url, vprompt)
            if analysis:
                notes = analysis
                vision_ok = True
        except Exception:
            notes = ""
    return jsonify({"name": name, "url": url, "vision": vision_ok, "notes": notes})


@bp.route("/chat/image/<name>")
@login_required
def chat_image(name):
    from werkzeug.utils import secure_filename
    name = secure_filename(name)
    db = get_db()
    if userstore.is_admin_role(session.get("role")):
        ok_row = db.execute("SELECT id FROM rph_images WHERE name = ?", (name,)).fetchone()
    else:
        ok_row = db.execute("SELECT id FROM rph_images WHERE name = ? AND teacher_id = ?",
                            (name, session["user_id"])).fetchone()
    db.close()
    if not ok_row:
        return jsonify({"error": "not_found"}), 404
    return Response((_IMG / name).read_bytes(), mimetype="image/" + name.rsplit(".", 1)[-1].lower())


@bp.route("/curriculum", methods=["GET"])
@login_required
def curriculum_list():
    db = get_db()
    rows = db.execute(
        "SELECT source_name, COUNT(*) AS n_chunks, MAX(created_at) AS created_at "
        "FROM rph_curriculum_chunks WHERE teacher_id = ? GROUP BY source_name ORDER BY MAX(id) DESC",
        (session["user_id"],),
    ).fetchall()
    db.close()
    return jsonify({"sources": [dict(r) for r in rows]})


@bp.route("/curriculum/delete", methods=["POST"])
@login_required
def curriculum_delete():
    name = (_json_body().get("source_name") or "").strip()
    if not name:
        return jsonify({"error": "empty"}), 400
    db = get_db()
    db.execute("DELETE FROM rph_curriculum_chunks WHERE teacher_id = ? AND source_name = ?",
               (session["user_id"], name))
    db.commit()
    db.close()
    return jsonify({"ok": True})


@bp.route("/generate", methods=["POST"])
@login_required
def generate():
    fields = _json_body()
    lang = fields.get("lang") or session.get("lang", "en")
    data = _ai_rph(fields, lang)
    if data:
        rph = _normalise_rph(data, fields)
        source = "ai"
    else:
        rph = _offline_rph(fields, lang)
        source = "offline"
    return jsonify({"rph": rph, "source": source, "quality": _qc_summary(rph)})


@bp.route("/regenerate", methods=["POST"])
@login_required
def regenerate():
    """Regenerate a single section in place."""
    fields = _json_body()
    lang = fields.get("lang") or session.get("lang", "en")
    rph = fields.get("rph") or {}
    section = fields.get("section")
    data = _ai_rph(fields, lang)
    if data and section in data:
        rph[section] = data[section]
        return jsonify({"ok": True, "value": data[section]})
    # offline fallback: regenerate from template for that section
    tmpl = _offline_rph(fields, lang)
    if section in tmpl:
        rph[section] = tmpl[section]
        return jsonify({"ok": True, "value": tmpl[section]})
    return jsonify({"error": "bad_section"}), 400


# ---------------------------------------------------------------------------
# Export
# ---------------------------------------------------------------------------
def _build_response(rph, fmt):
    uid = session["user_id"]
    name = "RPH_%s_%s" % (rph.get("subject") or "Pelajaran", datetime.now().strftime("%Y%m%d_%H%M%S"))
    stem = "".join(c if c.isalnum() or c in ("-", "_") else "_" for c in name)[:60] or "RPH"
    if fmt == "pdf":
        out = _TMP / (uuid4().hex + ".pdf")
        build_rph_pdf(rph, out)
        data = out.read_bytes()
        out.unlink(missing_ok=True)
        return Response(data, mimetype="application/pdf",
                        headers={"Content-Disposition": f"attachment; filename={stem}.pdf"})
    if fmt == "docx":
        out = _TMP / (uuid4().hex + ".docx")
        build_rph_docx(rph, out)
        data = out.read_bytes()
        out.unlink(missing_ok=True)
        return Response(data,
                        mimetype="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
                        headers={"Content-Disposition": f"attachment; filename={stem}.docx"})
    return jsonify({"error": "bad_format"}), 400


@bp.route("/export", methods=["POST"])
@login_required
def export():
    payload = _json_body()
    rph = _normalise_rph(payload.get("rph") or {}, payload.get("fields") or payload.get("rph") or {})
    return _build_response(rph, payload.get("format") or "pdf")


@bp.route("/save", methods=["POST"])
@login_required
def save():
    payload = _json_body()
    rph = _normalise_rph(payload.get("rph") or {}, payload.get("rph") or {})
    db = get_db()
    cur = db.execute(
        "INSERT INTO rph_documents (teacher_id, title, subject, class_name, rph_json) VALUES (?,?,?,?,?)",
        (session["user_id"], rph.get("topic") or "RPH", rph.get("subject") or "",
         rph.get("class") or "", json.dumps(rph, ensure_ascii=False)),
    )
    db.commit()
    rid = cur.lastrowid
    db.close()
    _audit("rph_save", "doc=%s" % rid)
    return jsonify({"ok": True, "id": rid})


@bp.route("/print/<int:rid>")
@login_required
def print_view(rid):
    db = get_db()
    row = db.execute(
        "SELECT rph_json FROM rph_documents WHERE id = ? AND teacher_id = ?",
        (rid, session["user_id"]),
    ).fetchone()
    db.close()
    if not row:
        return redirect(url_for("rph.index"))
    rph = json.loads(row["rph_json"])
    return render_template("rph_print.html", rph=rph, sections=RPH_SECTIONS, meta=META_FIELDS)


@bp.route("/documents")
@login_required
def documents():
    db = get_db()
    rows = db.execute(
        "SELECT id, title, subject, class_name, status, signed_at, created_at FROM rph_documents WHERE teacher_id = ? ORDER BY id DESC",
        (session["user_id"],),
    ).fetchall()
    db.close()
    return jsonify({"documents": [dict(r) for r in rows]})


@bp.route("/document/<int:rid>")
@login_required
def document_get(rid):
    db = get_db()
    row = db.execute("SELECT rph_json FROM rph_documents WHERE id = ? AND teacher_id = ?",
                     (rid, session["user_id"])).fetchone()
    db.close()
    if not row:
        return jsonify({"error": "not_found"}), 404
    return jsonify({"rph": json.loads(row["rph_json"] or "{}")})


@bp.route("/document/<int:rid>/delete", methods=["POST"])
@login_required
def document_delete(rid):
    db = get_db()
    db.execute("DELETE FROM rph_documents WHERE id = ? AND teacher_id = ?", (rid, session["user_id"]))
    db.commit()
    db.close()
    _audit("rph_delete", "doc=%s" % rid)
    return jsonify({"ok": True})


@bp.route("/document/<int:rid>/export", methods=["POST"])
@login_required
def document_export(rid):
    fmt = (_json_body().get("format") or "pdf")
    db = get_db()
    if userstore.is_admin_role(session.get("role")):
        row = db.execute("SELECT rph_json FROM rph_documents WHERE id = ?", (rid,)).fetchone()
    else:
        row = db.execute("SELECT rph_json FROM rph_documents WHERE id = ? AND teacher_id = ?",
                         (rid, session["user_id"])).fetchone()
    if not row:
        db.close()
        return jsonify({"error": "not_found"}), 404
    rph = json.loads(row["rph_json"] or "{}")
    rph["signatures"] = _signature_data(db, rid)
    db.close()
    _audit("rph_export", "doc=%s fmt=%s" % (rid, fmt))
    return _build_response(rph, fmt)


@bp.route("/document/<int:rid>/resume", methods=["POST"])
@login_required
def document_resume(rid):
    db = get_db()
    row = db.execute("SELECT rph_json FROM rph_documents WHERE id = ? AND teacher_id = ?",
                     (rid, session["user_id"])).fetchone()
    if not row:
        db.close()
        return jsonify({"error": "not_found"}), 404
    rph_json = row["rph_json"] or "{}"
    rph = json.loads(rph_json)
    title = rph.get("topic") or rph.get("subject") or t("rph_default_title", session.get("lang", "en"))
    cur = db.execute("INSERT INTO rph_chats (teacher_id, title, rph_json) VALUES (?,?,?)",
                     (session["user_id"], str(title)[:120], rph_json))
    db.commit()
    cid = cur.lastrowid
    db.close()
    return jsonify({"ok": True, "id": cid})


# ---------------------------------------------------------------------------
# Signature & approval workflow
# ---------------------------------------------------------------------------
def _signer():
    u = userstore.get_by_id(session["user_id"])
    return {
        "id": session["user_id"],
        "name": (u or {}).get("name") or session.get("name") or "",
        "email": (u or {}).get("email") or "",
    }


def _signature_data(db, rid):
    sigs = db.execute(
        "SELECT role, signer_name, signature_file, sign_type, created_at FROM rph_signatures WHERE document_id = ? ORDER BY id",
        (rid,),
    ).fetchall()
    out = []
    for s in sigs:
        path = signature_path(s["signature_file"]) if s["signature_file"] else None
        out.append({"role": s["role"], "name": s["signer_name"], "type": s["sign_type"],
                    "file": path, "signed_at": s["created_at"]})
    return out


@bp.route("/document/<int:rid>/sign", methods=["POST"])
@login_required
def document_sign(rid):
    """Teacher signs their own RPH (draw/upload/typed). Never signs for others."""
    db = get_db()
    row = db.execute("SELECT id FROM rph_documents WHERE id = ? AND teacher_id = ?",
                     (rid, session["user_id"])).fetchone()
    if not row:
        db.close()
        return jsonify({"error": "not_found"}), 404
    payload = _json_body()
    sig_type = payload.get("type") or "typed"
    fname = None
    if sig_type in ("draw", "upload") and payload.get("signature"):
        fname = save_signature_image(payload["signature"])
        if not fname:
            db.close()
            return jsonify({"error": "bad_signature"}), 400
    s = _signer()
    cur = db.execute(
        "INSERT INTO rph_signatures (document_id, role, signer_id, signer_name, signer_email, signature_file, sign_type) VALUES (?,?,?,?,?,?,?)",
        (rid, "teacher", s["id"], s["name"], s["email"], fname, sig_type),
    )
    db.execute("UPDATE rph_documents SET signed_at = datetime('now') WHERE id = ?", (rid,))
    db.commit()
    sid = cur.lastrowid
    db.close()
    _audit("rph_sign", "doc=%s role=teacher" % rid)
    return jsonify({"ok": True, "id": sid, "file": fname,
                    "url": url_for("esig.file", name=fname) if fname else None})


@bp.route("/document/<int:rid>/submit", methods=["POST"])
@login_required
def document_submit(rid):
    db = get_db()
    row = db.execute("SELECT id FROM rph_documents WHERE id = ? AND teacher_id = ?",
                     (rid, session["user_id"])).fetchone()
    if not row:
        db.close()
        return jsonify({"error": "not_found"}), 404
    db.execute("UPDATE rph_documents SET status = 'submitted' WHERE id = ?", (rid,))
    db.commit()
    db.close()
    _audit("rph_submit", "doc=%s" % rid)
    return jsonify({"ok": True, "status": "submitted"})


@bp.route("/document/<int:rid>/approve", methods=["POST"])
@login_required
def document_approve(rid):
    """Approver (admin/pengetua) reviews, approves and signs."""
    if not userstore.is_admin_role(session.get("role")):
        return jsonify({"error": "forbidden"}), 403
    db = get_db()
    row = db.execute("SELECT id FROM rph_documents WHERE id = ?", (rid,)).fetchone()
    if not row:
        db.close()
        return jsonify({"error": "not_found"}), 404
    payload = _json_body()
    sig_type = payload.get("type") or "typed"
    fname = None
    if sig_type in ("draw", "upload") and payload.get("signature"):
        fname = save_signature_image(payload["signature"])
        if not fname:
            db.close()
            return jsonify({"error": "bad_signature"}), 400
    s = _signer()
    cur = db.execute(
        "INSERT INTO rph_signatures (document_id, role, signer_id, signer_name, signer_email, signature_file, sign_type) VALUES (?,?,?,?,?,?,?)",
        (rid, "approver", s["id"], s["name"], s["email"], fname, sig_type),
    )
    db.execute("UPDATE rph_documents SET status = 'approved', signed_at = datetime('now') WHERE id = ?", (rid,))
    db.commit()
    sid = cur.lastrowid
    db.close()
    _audit("rph_approve", "doc=%s" % rid)
    return jsonify({"ok": True, "id": sid, "status": "approved",
                    "url": url_for("esig.file", name=fname) if fname else None})


@bp.route("/document/<int:rid>/reject", methods=["POST"])
@login_required
def document_reject(rid):
    if not userstore.is_admin_role(session.get("role")):
        return jsonify({"error": "forbidden"}), 403
    db = get_db()
    row = db.execute("SELECT id FROM rph_documents WHERE id = ?", (rid,)).fetchone()
    if not row:
        db.close()
        return jsonify({"error": "not_found"}), 404
    db.execute("UPDATE rph_documents SET status = 'rejected' WHERE id = ?", (rid,))
    db.commit()
    db.close()
    _audit("rph_reject", "doc=%s" % rid)
    return jsonify({"ok": True, "status": "rejected"})


@bp.route("/document/<int:rid>/signatures")
@login_required
def document_signatures(rid):
    db = get_db()
    status = db.execute("SELECT status, signed_at FROM rph_documents WHERE id = ?", (rid,)).fetchone()
    is_owner = db.execute("SELECT id FROM rph_documents WHERE id = ? AND teacher_id = ?",
                          (rid, session["user_id"])).fetchone()
    if not status or (not is_owner and not userstore.is_admin_role(session.get("role"))):
        db.close()
        return jsonify({"error": "not_found"}), 404
    sigs = db.execute(
        "SELECT role, signer_name, signer_email, signature_file, sign_type, created_at "
        "FROM rph_signatures WHERE document_id = ? ORDER BY id",
        (rid,),
    ).fetchall()
    db.close()
    return jsonify({
        "status": status["status"] or "draft",
        "signed_at": status["signed_at"],
        "signatures": [dict(s) for s in sigs],
    })
