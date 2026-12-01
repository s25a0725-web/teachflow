# -*- coding: utf-8 -*-
"""TeachFlow RPH Premium — scenario test suite (no external AI calls).

Covers the scenarios from the master prompt §19: multiple subjects/years,
lesson durations, missing curriculum, incomplete instructions, one-section
edit, logo, PDF/Word export, signature workflow, mobile UI elements, and
API-failure handling.
"""
import io
import json
import os
import sys
import tempfile
from pathlib import Path

os.environ["TEACHFLOW_DB"] = os.path.join(tempfile.mkdtemp(), "t.db")
os.environ["TEACHFLOW_UPLOAD_ROOT"] = tempfile.mkdtemp()
os.environ["TEACHFLOW_USERS"] = os.path.join(tempfile.mkdtemp(), "u.json")
os.environ["TEACHFLOW_SECRET"] = "test"
os.environ["TEACHFLOW_CSRF"] = "0"
for k in ("DEEPSEEK_API_KEY", "TEACHFLOW_AI_KEY", "OPENAI_API_KEY", "VISION_API_KEY"):
    os.environ.pop(k, None)

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from app import app
import rph as rphmod
from rph_doc import RPH_SECTIONS

failures = []


def ok(name, cond, detail=""):
    print(("OK    " if cond else "FAIL  ") + name + (("  -> " + str(detail)) if detail and not cond else ""))
    if not cond:
        failures.append(name)


c = app.test_client()
c.post("/register", data={"email": "admin@p.com", "name": "Pengetua", "password": "secret123"})
c.post("/login", data={"email": "admin@p.com", "password": "secret123"})
c.post("/register", data={"email": "teacher@p.com", "name": "Guru Premium", "password": "secret123"})
c.post("/logout")
c.post("/login", data={"email": "teacher@p.com", "password": "secret123"})

ALL_SECTIONS = [k for k, _, _ in RPH_SECTIONS]

# --- 1. Subject/year scenarios (offline generation) -----------------------
def gen(subject, cls, topic, lang):
    r = c.post("/rph/generate", json={"subject": subject, "class": cls, "topic": topic,
                                      "duration": "60 minit", "lang": lang})
    return r.get_json()

scen = [
    ("Matematik Tahun 3", "Matematik", "Tahun 3", "Pecahan", "ms"),
    ("Bahasa Melayu Tahun 5", "Bahasa Melayu", "Tahun 5", "Karangan", "ms"),
    ("Sains Tahun 6", "Sains", "Tahun 6", "Fotosintesis", "ms"),
    ("English Year 4", "English", "Year 4", "Past Tense", "en"),
]
for label, subj, cls, topic, lang in scen:
    j = gen(subj, cls, topic, lang)
    ok(label + " generates", j.get("rph") is not None, j)
    ok(label + " has all sections", all(k in j.get("rph", {}) for k in ALL_SECTIONS), "missing")
    ok(label + " has meta", (j.get("rph", {}).get("subject") == subj), j.get("rph", {}).get("subject"))

# --- 2. Duration scenarios (validator + offline) --------------------------
ok("parse 60 minit", rphmod._parse_minutes("60 minit") == 60)
ok("parse 90 minutes", rphmod._parse_minutes("90 minutes") == 90)
r = c.post("/rph/generate", json={"subject": "Matematik", "class": "Tahun 3", "topic": "X",
                                  "duration": "90 minit", "lang": "ms"})
j = r.get_json()
ok("90min generation has quality", "quality" in j, j.keys())
# offline template activities sum to 60, so 90min should warn (honest check)
ok("90min QC reports duration mismatch", any("tidak padan" in w for w in j["quality"]["warnings"]),
   j["quality"]["warnings"])

# --- 3. Missing curriculum references ------------------------------------
ok("retrieve empty corpus", rphmod._retrieve_curriculum("pecahan", 99999) == [])
sys_prompt = rphmod._chat_system({}, "ms", [])
ok("no-curriculum prompt flags to-be-confirmed", "to be confirmed" in sys_prompt)

# --- 4. Incomplete instructions (offline fallback) ------------------------
r = c.post("/rph/chat/new", json={})
cid = r.get_json()["id"]
r = c.post(f"/rph/chat/{cid}/send", json={"message": "Jana RPH Matematik"})
j = r.get_json()
ok("incomplete instruction still returns rph", isinstance(j.get("rph"), dict) and j.get("rph"))
ok("offline reply present", bool(j.get("reply")))

# --- 5. One-section edit preserves the rest (coercion) --------------------
base = {k: ("X" if k != "kbat" else "old") for k in ALL_SECTIONS}
base.update({"objectives": ["o"], "success_criteria": ["s"], "bbm": ["b"], "emk": ["e"],
             "activities": [{"step": "1", "time": "30", "detail": "d"}]})
partial = {"kbat": "new KBAT"}
merged = rphmod._coerce_rph(partial, base)
ok("one-section edit only changes target", merged["kbat"] == "new KBAT" and merged["sk"] == "X", merged)

# --- 6. Logo (create a tiny logo + setting, verify PDF embeds) ------------
branding = Path(os.environ["TEACHFLOW_UPLOAD_ROOT"]) / "branding"
branding.mkdir(parents=True, exist_ok=True)
from PIL import Image as PILImage
PILImage.new("RGB", (8, 8), (200, 40, 40)).save(branding / "logo.png")
from db import set_setting
set_setting("logo_filename", "logo.png")

import rph_doc
lp = rph_doc._logo_path()
ok("_logo_path resolves test logo", bool(lp) and lp.endswith("logo.png"), lp)
rph_sample = {k: "" for k in ALL_SECTIONS}
rph_sample.update({"school": "SJK(T) SEPANG", "teacher": "G", "subject": "Matematik", "class": "T3",
                   "topic": "Pecahan", "objectives": ["a"], "success_criteria": ["b"], "bbm": ["c"], "emk": ["d"],
                   "activities": [{"step": "1", "time": "30", "detail": "x"}, {"step": "2", "time": "30", "detail": "y"}]})
out = tempfile.mktemp(suffix=".pdf")
rph_doc.build_rph_pdf(rph_sample, out)
ok("logo PDF builds", open(out, "rb").read(4) == b"%PDF")

# --- 7. Signature + approval workflow -------------------------------------
r = c.post("/rph/save", json={"rph": rph_sample})
rid = r.get_json()["id"]
r = c.post(f"/rph/document/{rid}/sign", json={"type": "typed"})
ok("teacher sign", r.status_code == 200 and r.get_json().get("ok"))
r = c.post(f"/rph/document/{rid}/submit")
ok("submit", r.get_json().get("status") == "submitted")
r = c.post(f"/rph/document/{rid}/approve", json={"type": "typed"})
ok("teacher cannot approve", r.status_code == 403, r.status_code)
c.post("/logout"); c.post("/login", data={"email": "admin@p.com", "password": "secret123"})
r = c.post(f"/rph/document/{rid}/approve", json={"type": "typed"})
ok("admin approves", r.get_json().get("status") == "approved")
r = c.get(f"/rph/document/{rid}/signatures")
ok("two signatures", len(r.get_json()["signatures"]) == 2, r.get_json())

# --- 8. Saved docs list/resume/export/delete ------------------------------
c.post("/logout"); c.post("/login", data={"email": "teacher@p.com", "password": "secret123"})
r = c.get("/rph/documents")
ok("saved docs listed", len(r.get_json()["documents"]) >= 1)
r = c.post(f"/rph/document/{rid}/export", json={"format": "pdf"})
ok("saved doc PDF export", r.data[:4] == b"%PDF")
r = c.post(f"/rph/document/{rid}/export", json={"format": "docx"})
ok("saved doc Word export", r.data[:2] == b"PK")

# --- 9. Upload size cap ---------------------------------------------------
rphmod.MAX_UPLOAD = 10  # lower for test
r = c.post("/rph/chat/upload", data={"file": (io.BytesIO(b"x" * 100), "big.pdf")},
           content_type="multipart/form-data")
ok("oversize upload rejected 413", r.status_code == 413, r.status_code)
rphmod.MAX_UPLOAD = 25 * 1024 * 1024

# --- 10. Image ownership scoping ------------------------------------------
png_bytes = bytes.fromhex("89504e470d0a1a0a0000000d49484452000000010000000108060000001f15c4890000000d49444154789c626001000000ffff03000006000557bfabd40000000049454e44ae426082")
c.post("/logout"); c.post("/login", data={"email": "teacher@p.com", "password": "secret123"})
r = c.post("/rph/chat/upload", data={"file": (io.BytesIO(png_bytes), "page.png")},
           content_type="multipart/form-data")
img_name = r.get_json().get("name")
ok("image uploaded", bool(img_name))
c.post("/register", data={"email": "other@p.com", "name": "Lain", "password": "secret123"})
c.post("/logout"); c.post("/login", data={"email": "other@p.com", "password": "secret123"})
r = c.get(f"/rph/chat/image/{img_name}")
ok("other teacher blocked from image", r.status_code == 404, r.status_code)

# --- 11. Mobile UI elements present ---------------------------------------
c.post("/logout"); c.post("/login", data={"email": "teacher@p.com", "password": "secret123"})
html = c.get("/rph/").get_data(as_text=True)
ok("mobile tabs present", "tabChat" in html and "tabPreview" in html and "rphc-tabs" in html)

# --- 12. API failure handling (mocked) ------------------------------------
orig_configured = rphmod.configured
orig_complete = rphmod.complete
from ai_provider import AIRateLimitError
rphmod.configured = lambda: True
rphmod.complete = lambda *a, **k: (_ for _ in ()).throw(AIRateLimitError("rate_limited"))
r = c.post(f"/rph/chat/{cid}/send", json={"message": "edit kbat"})
j = r.get_json()
ok("rate-limit error surfaces as reply", "AI request limit" in (j.get("reply") or ""), j.get("reply"))
rphmod.configured = orig_configured
rphmod.complete = orig_complete

print()
if failures:
    print("FAILURES:", failures)
    sys.exit(1)
print("RESULT: ALL PASS")
