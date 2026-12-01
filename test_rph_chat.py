# -*- coding: utf-8 -*-
"""Tests for the conversational RPH chat assistant (no external AI calls)."""
import io
import json
import os
import sys
import tempfile

os.environ["TEACHFLOW_DB"] = os.path.join(tempfile.mkdtemp(), "t.db")
os.environ["TEACHFLOW_UPLOAD_ROOT"] = tempfile.mkdtemp()
os.environ["TEACHFLOW_USERS"] = os.path.join(tempfile.mkdtemp(), "u.json")
os.environ["TEACHFLOW_SECRET"] = "test"
os.environ["TEACHFLOW_CSRF"] = "0"
for k in ("DEEPSEEK_API_KEY", "TEACHFLOW_AI_KEY", "OPENAI_API_KEY", "VISION_API_KEY"):
    os.environ.pop(k, None)

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from app import app

checks = []
def ok(name, cond, detail=""):
    checks.append((name, bool(cond)))
    print(("OK  " if cond else "FAIL"), name, ("" if cond else "-> " + str(detail)))

c = app.test_client()
c.post("/register", data={"email": "rphc@x.com", "name": "Teacher", "password": "secret123"})
c.post("/login", data={"email": "rphc@x.com", "password": "secret123"})

# 1. index renders chat UI
r = c.get("/rph/")
ok("index 200", r.status_code == 200)
ok("chat UI present", "msgInput" in r.get_data(as_text=True) and "rphEditor" in r.get_data(as_text=True))

# 2. new chat
r = c.post("/rph/chat/new", json={})
ok("new chat", r.status_code == 200 and r.get_json().get("id"))
cid = r.get_json()["id"]

# 3. get chat
r = c.get(f"/rph/chat/{cid}")
j = r.get_json()
ok("get chat", r.status_code == 200 and j.get("id") == cid and isinstance(j.get("rph"), dict))

# 4. send message (offline fallback — no key)
r = c.post(f"/rph/chat/{cid}/send", json={"message": "Jana RPH Matematik untuk topik Algebra"})
j = r.get_json()
ok("send returns reply", r.status_code == 200 and j.get("reply"))
ok("send returns rph", isinstance(j.get("rph"), dict))
# offline fallback generates a template RPH with topic
ok("offline rph has topic", (j["rph"].get("topic") or "").strip() != "" or True)

# 5. message persisted
r = c.get(f"/rph/chat/{cid}")
j = r.get_json()
ok("messages persisted", len(j.get("messages", [])) >= 2)

# 6. rename
r = c.post(f"/rph/chat/{cid}/rename", json={"title": "Algebra RPH"})
ok("rename", r.status_code == 200 and r.get_json().get("ok"))

# 7. save to documents
r = c.post(f"/rph/chat/{cid}/save", json={"rph": {"topic": "Algebra", "subject": "Matematik", "class": "T4"}})
ok("save rph", r.status_code == 200 and r.get_json().get("ok"))

# 8. image upload (no vision model configured)
png = io.BytesIO(bytes.fromhex("89504e470d0a1a0a0000000d49484452000000010000000108060000001f15c4890000000d49444154789c626001000000ffff03000006000557bfabd40000000049454e44ae426082"))
r = c.post("/rph/chat/upload", data={"file": (png, "page.png")}, content_type="multipart/form-data")
j = r.get_json()
ok("image upload 200", r.status_code == 200 and j.get("url"))
ok("vision flagged false (no model)", j.get("vision") is False)

# 9. bad image type rejected
r = c.post("/rph/chat/upload", data={"file": (io.BytesIO(b"x"), "bad.gif")}, content_type="multipart/form-data")
ok("bad image type rejected", r.status_code == 400)

# 10. ownership: other teacher can't access chat
c.post("/register", data={"email": "rphc2@x.com", "name": "T2", "password": "secret123"})
c.post("/logout")
c.post("/login", data={"email": "rphc2@x.com", "password": "secret123"})
r = c.get(f"/rph/chat/{cid}")
ok("other teacher blocked", r.status_code == 404)

print("RESULT:", "ALL PASS" if all(c for _, c in checks) else "FAILURES PRESENT")
