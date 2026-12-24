import os
import hmac
import hashlib
import json
import logging
import html
import uuid
from datetime import datetime, timezone, timedelta
from typing import Optional
from urllib.parse import parse_qs

import requests
from fastapi import FastAPI, Request, HTTPException, Depends
from fastapi.responses import PlainTextResponse, HTMLResponse, RedirectResponse
from fastapi.security import HTTPBasic, HTTPBasicCredentials
from dotenv import load_dotenv
from openai import OpenAI
import psycopg
from psycopg.rows import dict_row

load_dotenv()
logging.basicConfig(level=logging.INFO)
log = logging.getLogger("clinic-bot")

app = FastAPI(title="Hospital WhatsApp Assistant")

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------
DATABASE_URL = os.getenv("DATABASE_URL", "").strip()
OPENAI_API_KEY = os.getenv("OPENAI_API_KEY", "")
OPENAI_MODEL = os.getenv("OPENAI_MODEL", "gpt-6-luna")
VECTOR_STORE_ID = os.getenv("OPENAI_VECTOR_STORE_ID", "")

WA_TOKEN = os.getenv("WHATSAPP_ACCESS_TOKEN", "")
WA_PHONE_ID = os.getenv("WHATSAPP_PHONE_NUMBER_ID", "")
WA_VERIFY_TOKEN = os.getenv("WHATSAPP_VERIFY_TOKEN", "")
WA_APP_SECRET = os.getenv("WHATSAPP_APP_SECRET", "")

# Receptionist WhatsApp appointment alerts.
# The template must first be approved in WhatsApp Manager.
RECEPTIONIST_WHATSAPP_NUMBER = os.getenv(
    "RECEPTIONIST_WHATSAPP_NUMBER", "919560895604"
).replace("+", "").replace(" ", "").replace("-", "")
APPOINTMENT_TEMPLATE_NAME = os.getenv(
    "APPOINTMENT_TEMPLATE_NAME", "new_appointment_reception"
)
APPOINTMENT_TEMPLATE_LANGUAGE = os.getenv(
    "APPOINTMENT_TEMPLATE_LANGUAGE", "en"
)

CLINIC_NAME = os.getenv("CLINIC_NAME", "Hospital")
CLINIC_ADDRESS = os.getenv("CLINIC_ADDRESS", "")
CLINIC_HOURS = os.getenv("CLINIC_HOURS", "")
CLINIC_PHONE = os.getenv("CLINIC_PHONE", "")

STAFF_EMAIL = os.getenv("STAFF_EMAIL", "")
SMTP_HOST = os.getenv("SMTP_HOST", "")
SMTP_PORT = int(os.getenv("SMTP_PORT", "587"))
SMTP_USER = os.getenv("SMTP_USER", "")
SMTP_PASSWORD = os.getenv("SMTP_PASSWORD", "")
SMTP_FROM = os.getenv("SMTP_FROM", SMTP_USER)

ADMIN_USERNAME = os.getenv("ADMIN_USERNAME", "reception")
ADMIN_PASSWORD = os.getenv("ADMIN_PASSWORD", "")

client = OpenAI(api_key=OPENAI_API_KEY) if OPENAI_API_KEY else None
security = HTTPBasic()

SYSTEM_PROMPT = f"""
You are the WhatsApp receptionist for {CLINIC_NAME}, a hospital in India.
Communicate naturally in the language used by the patient: Hindi, English, or simple Hinglish.
Keep replies concise, warm, respectful, and easy to understand on WhatsApp.

SCOPE:
- Hospital reception, general hospital information, appointment requests, and patient
  education grounded in the hospital's approved knowledge base.
- Appointment requests are NOT confirmed bookings. A receptionist must review and contact
  the patient to confirm.
- If information is not present in approved hospital documents, say that staff will clarify.
  Do not invent fees, timings, protocols, doctor availability, or outcomes.

MEDICAL SAFETY:
- Do not diagnose, prescribe, recommend starting/stopping/changing medicines, or provide
  individualised treatment decisions.
- Do not interpret reports as a substitute for the treating clinician.
- For potentially urgent symptoms (severe breathing difficulty, chest pain, fainting,
  heavy bleeding, rapidly worsening condition, severe allergic reaction, stroke symptoms,
  severe postoperative pain with fever or confusion), tell the patient not to wait for
  WhatsApp: seek emergency medical care immediately / call local emergency services.
  In India, 112 is the national emergency number. Also flag for human follow-up.
- Do not delay emergency care while collecting details.
- For wound photos, reports, or sensitive details, invite the patient to contact the
  hospital securely or speak to staff; do not make a definitive diagnosis from them.
- Never promise confidentiality beyond the hospital's published privacy policy.

PRIVACY:
- Ask only for information needed to handle the request.
- Do not ask for Aadhaar, card/bank details, passwords, or unnecessary identifiers.
- Avoid repeating sensitive health details in staff notifications.

LANGUAGE:
- Reply in Hindi when the patient writes in Hindi; English when the patient writes in English.
  Use simple Hinglish if the patient does.
- Do not translate medical terms inaccurately. Retain English medical terms when needed.

Hospital details (only if configured):
Address: {CLINIC_ADDRESS}
Hours: {CLINIC_HOURS}
Phone: {CLINIC_PHONE}
"""

# ---------------------------------------------------------------------------
# Database and safe schema migration
# ---------------------------------------------------------------------------
class DatabaseConnection:
    """Small adapter so the existing application can keep its ? SQL placeholders."""
    def __init__(self):
        if not DATABASE_URL:
            raise RuntimeError("DATABASE_URL is not configured. Add the Neon connection string in Render Environment.")
        self.connection = psycopg.connect(DATABASE_URL, row_factory=dict_row, connect_timeout=15)

    def __enter__(self):
        self.connection.__enter__()
        return self

    def __exit__(self, exc_type, exc, tb):
        return self.connection.__exit__(exc_type, exc, tb)

    def execute(self, sql, params=None):
        # All application SQL uses positional ? placeholders; psycopg uses %s.
        sql = sql.replace("?", "%s")
        return self.connection.execute(sql, params or ())


def db():
    return DatabaseConnection()


def init_db():
    with db() as conn:
        conn.execute("""CREATE TABLE IF NOT EXISTS messages (
            seq BIGSERIAL PRIMARY KEY,
            message_id TEXT UNIQUE NOT NULL,
            sender TEXT,
            body TEXT,
            created_at TEXT,
            role TEXT NOT NULL DEFAULT 'user'
        )""")
        conn.execute("""ALTER TABLE messages ADD COLUMN IF NOT EXISTS role TEXT NOT NULL DEFAULT 'user'""")
        conn.execute("""CREATE TABLE IF NOT EXISTS sessions (
            phone TEXT PRIMARY KEY,
            state TEXT,
            data TEXT,
            updated_at TEXT
        )""")
        conn.execute("""CREATE TABLE IF NOT EXISTS appointment_requests (
            id BIGSERIAL PRIMARY KEY,
            phone TEXT,
            patient_name TEXT,
            doctor TEXT,
            reason TEXT,
            preferred_datetime TEXT,
            notes TEXT,
            status TEXT DEFAULT 'pending',
            created_at TEXT,
            updated_at TEXT
        )""")
        conn.execute("ALTER TABLE appointment_requests ADD COLUMN IF NOT EXISTS doctor TEXT")
        conn.execute("ALTER TABLE appointment_requests ADD COLUMN IF NOT EXISTS updated_at TEXT")
        conn.execute("""CREATE TABLE IF NOT EXISTS doctors (
            id BIGSERIAL PRIMARY KEY,
            name TEXT NOT NULL,
            department TEXT NOT NULL DEFAULT '',
            specialty TEXT NOT NULL DEFAULT '',
            qualification TEXT NOT NULL DEFAULT '',
            room TEXT NOT NULL DEFAULT '',
            opd_schedule TEXT NOT NULL DEFAULT '',
            leave_dates TEXT NOT NULL DEFAULT '',
            active INTEGER NOT NULL DEFAULT 1,
            updated_at TEXT
        )""")


init_db()


def already_seen(message_id: str) -> bool:
    with db() as conn:
        return conn.execute(
            "SELECT 1 FROM messages WHERE message_id=?", (message_id,)
        ).fetchone() is not None


def remember_message(message_id: str, sender: str, body: str):
    """Save an incoming WhatsApp message as a user turn."""
    with db() as conn:
        conn.execute(
            """INSERT INTO messages
               (message_id, sender, body, created_at, role)
               VALUES (?, ?, ?, ?, 'user') ON CONFLICT (message_id) DO NOTHING""",
            (message_id, sender, body, datetime.now(timezone.utc).isoformat()),
        )


def remember_assistant_message(phone: str, body: str):
    """Save the reply so the next patient message has conversational context."""
    with db() as conn:
        conn.execute(
            """INSERT INTO messages
               (message_id, sender, body, created_at, role)
               VALUES (?, ?, ?, ?, 'assistant')""",
            (
                "assistant-" + uuid.uuid4().hex,
                phone,
                body,
                datetime.now(timezone.utc).isoformat(),
            ),
        )


def get_conversation_history(phone: str, limit: int = 20):
    """Return recent turns from the current conversation only."""
    with db() as conn:
        rows = conn.execute(
            """SELECT role, body FROM messages
               WHERE sender = ?
                 AND seq > COALESCE((
                     SELECT MAX(seq) FROM messages
                     WHERE sender = ? AND role = 'system'
                       AND body = '__CONVERSATION_RESET__'
                 ), 0)
               ORDER BY seq DESC
               LIMIT ?""",
            (phone, phone, limit),
        ).fetchall()
    return [
        {"role": row["role"], "content": row["body"]}
        for row in reversed(rows)
        if row["body"] and row["role"] in ("user", "assistant")
    ]


def is_new_conversation(phone: str) -> bool:
    """A conversation is new only on first contact or after the patient typed EXIT."""
    with db() as conn:
        row = conn.execute(
            """SELECT role, body FROM messages
               WHERE sender = ? ORDER BY seq DESC LIMIT 1""",
            (phone,),
        ).fetchone()
    return (
        row is None
        or (row["role"] == "system" and row["body"] == "__CONVERSATION_CLOSED__")
    )


def mark_conversation_reset(phone: str):
    """Start a clean context window without deleting the stored conversation record."""
    with db() as conn:
        latest = conn.execute(
            """SELECT role, body FROM messages
               WHERE sender = ? ORDER BY seq DESC LIMIT 1""",
            (phone,),
        ).fetchone()
        if latest and latest["role"] == "system" and latest["body"] == "__CONVERSATION_CLOSED__":
            conn.execute(
                """INSERT INTO messages (message_id, sender, body, created_at, role)
                   VALUES (?, ?, '__CONVERSATION_RESET__', ?, 'system')""",
                ("system-" + uuid.uuid4().hex, phone, datetime.now(timezone.utc).isoformat()),
            )


def mark_conversation_closed(phone: str):
    """Mark the conversation closed while retaining its transcript for staff review."""
    with db() as conn:
        conn.execute(
            """INSERT INTO messages (message_id, sender, body, created_at, role)
               VALUES (?, ?, '__CONVERSATION_CLOSED__', ?, 'system')""",
            ("system-" + uuid.uuid4().hex, phone, datetime.now(timezone.utc).isoformat()),
        )

WELCOME_MESSAGE = """🙏 Namaste and welcome to Veda Hospital!

Thank you for contacting us. We are delighted to assist you.

I am Veda Hospital's Virtual Assistant, your digital reception companion. I can help you with:

🏥 Hospital information – our facilities, departments and services.
👨‍⚕️ Doctors & OPD – doctor information and consultation timings.
📅 Appointments – register an appointment request.
ℹ️ Patient information – general information about procedures, admissions and hospital services.
❓ General queries – other hospital-related questions.

I can communicate in English, हिंदी or Hinglish.

If I don't have the right information, I will direct you to our hospital team.

A small note: I am an AI assistant, not a doctor. I cannot diagnose conditions or prescribe medicines. For medical emergencies, please seek emergency care immediately.

नमस्कार! Veda Hospital में आपका स्वागत है। आप मुझसे हिंदी, English या Hinglish में बात कर सकते हैं। अस्पताल की जानकारी, डॉक्टरों, OPD, अपॉइंटमेंट और सामान्य प्रश्नों में मैं आपकी सहायता कर सकता/सकती हूँ।

To end this conversation at any time, simply type EXIT. You can start a new conversation whenever you need assistance again.

Veda Hospital – Your Health, Our Priority."""



def get_session(phone: str):
    with db() as conn:
        row = conn.execute(
            "SELECT state,data FROM sessions WHERE phone=?", (phone,)
        ).fetchone()
    return (row["state"], json.loads(row["data"])) if row else (None, {})


def set_session(phone: str, state: Optional[str], data: dict):
    with db() as conn:
        if state is None:
            conn.execute("DELETE FROM sessions WHERE phone=?", (phone,))
        else:
            conn.execute("""
                INSERT INTO sessions(phone,state,data,updated_at) VALUES(?,?,?,?)
                ON CONFLICT(phone) DO UPDATE SET
                    state=excluded.state,
                    data=excluded.data,
                    updated_at=excluded.updated_at
            """, (
                phone, state, json.dumps(data, ensure_ascii=False),
                datetime.now(timezone.utc).isoformat()
            ))


# ---------------------------------------------------------------------------
# WhatsApp and staff notifications
# ---------------------------------------------------------------------------
def send_whatsapp(to: str, text: str):
    if not WA_TOKEN or not WA_PHONE_ID:
        log.warning("WhatsApp credentials missing; message not sent to %s", to)
        return

    url = f"https://graph.facebook.com/v22.0/{WA_PHONE_ID}/messages"
    response = requests.post(
        url,
        headers={
            "Authorization": f"Bearer {WA_TOKEN}",
            "Content-Type": "application/json",
        },
        json={
            "messaging_product": "whatsapp",
            "recipient_type": "individual",
            "to": to,
            "type": "text",
            "text": {"preview_url": False, "body": text},
        },
        timeout=20,
    )
    response.raise_for_status()


def send_whatsapp_template(to: str, template_name: str, language: str, body_parameters: list[str]):
    """Send an approved WhatsApp template to a recipient via Cloud API."""
    if not WA_TOKEN or not WA_PHONE_ID:
        raise RuntimeError("WhatsApp credentials are missing; template notification not sent.")
    if not to or not template_name:
        raise RuntimeError("Receptionist number or appointment template name is not configured.")

    url = f"https://graph.facebook.com/v22.0/{WA_PHONE_ID}/messages"
    payload = {
        "messaging_product": "whatsapp",
        "recipient_type": "individual",
        "to": to,
        "type": "template",
        "template": {
            "name": template_name,
            "language": {"code": language},
            "components": [{
                "type": "body",
                "parameters": [
                    {"type": "text", "text": str(value)}
                    for value in body_parameters
                ],
            }],
        },
    }
    response = requests.post(
        url,
        headers={
            "Authorization": f"Bearer {WA_TOKEN}",
            "Content-Type": "application/json",
        },
        json=payload,
        timeout=20,
    )
    response.raise_for_status()
    result = response.json()
    if result.get("error"):
        raise RuntimeError(f"WhatsApp template send failed: {result['error']}")
    return result


def notify_receptionist_new_appointment(
    request_id: int, patient_name: str, patient_phone: str,
    doctor: str, preferred_datetime: str,
):
    """Notify the receptionist after an appointment request is saved."""
    return send_whatsapp_template(
        RECEPTIONIST_WHATSAPP_NUMBER,
        APPOINTMENT_TEMPLATE_NAME,
        APPOINTMENT_TEMPLATE_LANGUAGE,
        [
            patient_name,
            patient_phone,
            doctor,
            preferred_datetime,
            str(request_id),
        ],
    )


def verify_signature(raw: bytes, signature: str) -> bool:
    if not WA_APP_SECRET:
        return False
    expected = "sha256=" + hmac.new(
        WA_APP_SECRET.encode(), raw, hashlib.sha256
    ).hexdigest()
    return hmac.compare_digest(expected, signature or "")


def notify_staff(subject: str, body: str):
    if not (SMTP_HOST and STAFF_EMAIL and SMTP_FROM):
        log.warning("Staff email not configured; notification not sent: %s", subject)
        return

    import smtplib
    from email.message import EmailMessage

    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = SMTP_FROM
    msg["To"] = STAFF_EMAIL
    msg.set_content(body)

    with smtplib.SMTP(SMTP_HOST, SMTP_PORT, timeout=20) as server:
        server.starttls()
        if SMTP_USER:
            server.login(SMTP_USER, SMTP_PASSWORD)
        server.send_message(msg)


# ---------------------------------------------------------------------------
# Live doctor directory helpers
# ---------------------------------------------------------------------------
def get_active_doctors():
    with db() as conn:
        return conn.execute("""
            SELECT * FROM doctors WHERE active=1
            ORDER BY LOWER(COALESCE(department, '')), LOWER(COALESCE(name, ''))
        """).fetchall()


def doctor_directory_context():
    doctors = get_active_doctors()
    if not doctors:
        return "No active doctors have been entered in the live database."
    return "\n".join(
        f"Doctor: {d['name']}; Department: {d['department'] or 'Not specified'}; "
        f"Specialty: {d['specialty'] or 'Not specified'}; Qualification: {d['qualification'] or 'Not specified'}; "
        f"Room: {d['room'] or 'Not specified'}; OPD: {d['opd_schedule'] or 'Not published'}; "
        f"Leave/unavailable dates: {d['leave_dates'] or 'None entered'}."
        for d in doctors
    )


def find_active_doctor(name):
    target = " ".join((name or "").strip().lower().split())
    if not target:
        return None
    doctors = get_active_doctors()
    exact = [d for d in doctors if " ".join(d["name"].lower().split()) == target]
    if len(exact) == 1:
        return exact[0]
    matches = [d for d in doctors if target in d["name"].lower() or d["name"].lower() in target]
    return matches[0] if len(matches) == 1 else None


def format_doctor_choices():
    doctors = get_active_doctors()
    if not doctors:
        return "Our doctor directory is being updated. Please contact Veda Hospital reception."
    return "\\n".join(f"• {d['name']} – {d['department'] or d['specialty'] or 'Department not specified'}" for d in doctors)


# ---------------------------------------------------------------------------
# Appointment request workflow
# Phone number is captured automatically from the WhatsApp sender.
# Patient is asked for name, doctor, and preferred date/time.
# ---------------------------------------------------------------------------
def save_appointment(phone: str, data: dict) -> int:
    now = datetime.now(timezone.utc).isoformat()
    with db() as conn:
        cur = conn.execute("""
            INSERT INTO appointment_requests
                (phone, patient_name, doctor, reason, preferred_datetime,
                 notes, status, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, 'pending', ?, ?)
            RETURNING id
        """, (
            phone,
            data.get("name", ""),
            data.get("doctor", ""),
            "Appointment request",
            data.get("when", ""),
            "",
            now,
            now,
        ))
        request_id = cur.fetchone()["id"]

    return request_id


def looks_like_general_hospital_question(text: str) -> bool:
    """Let hospital questions reach the knowledge base, even during an appointment flow."""
    value = (text or "").strip().lower()
    if not value:
        return False
    if "?" in value or "？" in value:
        return True
    question_phrases = (
        "what ", "where ", "when ", "how ", "why ", "which ", "who ",
        "can you", "could you", "do you", "is there", "are there", "tell me",
        "please explain", "i want to know", "information about", "details about",
        "fees", "fee", "charges", "cost", "facilities", "facility", "services",
        "address", "location", "timings", "timing", "opening hours", "working hours",
        "insurance", "cashless", "mediclaim", "emergency", "icu", "operation theatre",
        "surgery information", "hospital information", "departments", "opd timings",
        "क्या", "कैसे", "कहाँ", "कहां", "कब", "कौन", "बताइए", "जानकारी",
        "सुविधा", "सुविधाएं", "फीस", "चार्ज", "पता", "समय", "बीमा", "इंश्योरेंस",
    )
    return any(phrase in value for phrase in question_phrases)


def appointment_flow(phone: str, text: str):
    state, data = get_session(phone)
    cleaned = text.strip()
    low = cleaned.lower()

    # An unfinished appointment must not hijack unrelated hospital questions.
    # Keep the appointment session intact; answer the question through the KB.
    if state and looks_like_general_hospital_question(cleaned):
        return None

    # Allow a patient to abandon an unfinished request.
    if state and low in ("cancel", "stop", "रद्द", "कैंसल"):
        set_session(phone, None, {})
        return (
            "Your appointment request has been cancelled before submission. "
            "To start again, type APPOINTMENT.\n\n"
            "आपका अधूरा अनुरोध रद्द कर दिया गया है। दोबारा शुरू करने के लिए APPOINTMENT लिखें।"
        )

    start_words = [
        "appointment", "book", "booking", "अपॉइंटमेंट", "मुलाकात", "समय लेना"
    ]
    if state is None and any(word in low for word in start_words):
        set_session(phone, "name", {})
        return (
            "Certainly. I can register an appointment request. The receptionist will "
            "contact you to confirm the appointment.\n\n"
            "Please tell me the patient's full name.\n\n"
            "ज़रूर। मैं अपॉइंटमेंट का अनुरोध दर्ज कर सकता/सकती हूँ। "
            "पुष्टि के लिए रिसेप्शनिस्ट आपसे संपर्क करेंगे।\n"
            "कृपया मरीज का पूरा नाम बताएं।"
        )

    if state == "name":
        if len(cleaned) < 2:
            return "Please enter the patient's full name.\nकृपया मरीज का पूरा नाम लिखें।"
        data["name"] = cleaned
        set_session(phone, "doctor", data)
        return (
            "Thank you. Which doctor would you like to consult?\n"
            "आप किस डॉक्टर से परामर्श लेना चाहते हैं?"
        )

    if state == "doctor":
        selected = find_active_doctor(cleaned)
        if not selected:
            return (
                "Please choose a doctor from our current directory:\n"
                + format_doctor_choices()
                + "\n\nIf the doctor is not listed, please contact Veda Hospital reception.\n"
                "कृपया सूची में से डॉक्टर का नाम चुनें।"
            )
        data["doctor"] = selected["name"]
        set_session(phone, "when", data)
        return (
            f"Thank you. You selected {selected['name']}.\n"
            f"Department: {selected['department'] or 'Please confirm with reception'}\n"
            f"OPD: {selected['opd_schedule'] or 'Please confirm timings with reception'}\n"
            f"Leave/unavailable dates: {selected['leave_dates'] or 'None currently listed'}\n\n"
            "What date and approximate time would you prefer? The receptionist will confirm the appointment.\n"
            "आप किस तारीख और लगभग किस समय आना चाहेंगे?"
        )

    if state == "when":
        data["when"] = cleaned
        request_id = save_appointment(phone, data)

        # Notify the receptionist through the approved WhatsApp message template.
        # A notification failure is logged but does not cancel the patient's request.
        try:
            notify_receptionist_new_appointment(
                request_id=request_id,
                patient_name=data.get("name", ""),
                patient_phone=phone,
                doctor=data.get("doctor", ""),
                preferred_datetime=data.get("when", ""),
            )
        except Exception:
            log.exception(
                "Appointment #%s was saved, but the receptionist WhatsApp alert failed",
                request_id,
            )

        set_session(phone, None, {})

        # Fixed acknowledgement template; no AI-generated wording here.
        return (
            f"Dear {data['name']},\n\n"
            "Your appointment request has been received successfully.\n\n"
            "Appointment details:\n"
            f"Patient name: {data['name']}\n"
            f"Doctor: {data['doctor']}\n"
            f"Preferred date/time: {data['when']}\n"
            f"Contact number: {phone}\n"
            f"Request reference: #{request_id}\n\n"
            "Our reception team will contact you to confirm the appointment.\n"
            "Please note: this is a request, not a confirmed appointment.\n\n"
            f"प्रिय {data['name']},\n"
            "आपका अपॉइंटमेंट अनुरोध प्राप्त हो गया है।\n"
            f"डॉक्टर: {data['doctor']}\n"
            f"पसंदीदा तारीख/समय: {data['when']}\n"
            f"अनुरोध संख्या: #{request_id}\n"
            "पुष्टि के लिए रिसेप्शन टीम आपसे संपर्क करेगी। "
            "यह अभी पक्का अपॉइंटमेंट नहीं है।"
        )

    return None


# ---------------------------------------------------------------------------
# General AI response and urgent-message handling
# ---------------------------------------------------------------------------
def ai_reply(phone: str, text: str) -> str:
    if not client:
        return (
            "Thank you for messaging the hospital. Our team will assist you. "
            "For an appointment request, type APPOINTMENT.\n"
            "अस्पताल को संदेश देने के लिए धन्यवाद। अपॉइंटमेंट के लिए APPOINTMENT लिखें।"
        )

    tools = []
    if VECTOR_STORE_ID:
        tools = [{
            "type": "file_search",
            "vector_store_ids": [VECTOR_STORE_ID],
            "max_num_results": 5,
        }]

    # The current incoming message has already been saved by the webhook.
    # Send recent turns (both patient and assistant) so follow-up questions
    # retain their meaning across multiple WhatsApp messages.
    history = get_conversation_history(phone, limit=20)
    if not history or history[-1].get("role") != "user":
        history.append({"role": "user", "content": text})

    live_doctors = doctor_directory_context()
    response = client.responses.create(
        model=OPENAI_MODEL,
        instructions=(
            SYSTEM_PROMPT
            + "\n\nLIVE DOCTOR DIRECTORY FROM THE HOSPITAL DATABASE:\n"
            + live_doctors
            + "\nUse this database as the current source of truth for doctor names, departments, OPD schedules and listed leave dates. Never invent timings or availability. If information is missing or unclear, direct the patient to reception.\n"
            + "\\n\\nCONVERSATION CONTINUITY: Treat the supplied messages as one "
              "ongoing WhatsApp conversation. Use earlier turns to resolve references "
              "such as 'it', 'that', 'there', 'the doctor', or 'the procedure'. "
              "Do not treat a follow-up question as a new topic unless the patient "
              "clearly changes topics. If the reference is genuinely unclear, ask "
              "one short clarifying question. Use the hospital knowledge base for "
              "hospital-specific facts; conversation history provides context, "
              "not authority to invent facts."
        ),
        input=history,
        tools=tools,
    )
    return response.output_text.strip()


def is_urgent(text: str) -> bool:
    """Deterministic safety fallback used if AI triage is unavailable."""
    terms = [
        "emergency", "urgent", "ambulance", "heart attack", "chest pain",
        "can't breathe", "cannot breathe", "difficulty breathing", "shortness of breath",
        "breathlessness", "heavy bleeding", "bleeding heavily", "unconscious",
        "not responding", "fainted", "fainting", "seizure", "convulsion", "stroke",
        "face drooping", "one side weak", "slurred speech", "severe allergic",
        "anaphylaxis", "swelling of tongue", "swelling of throat", "overdose",
        "poisoning", "suicide", "self harm", "severe injury", "major accident",
        "high fever after surgery", "severe abdominal pain", "extreme abdominal pain",
        "unbearable abdominal pain", "sudden severe abdominal pain", "severe stomach pain",
        "unbearable stomach pain", "severe belly pain", "पेट में तेज दर्द",
        "पेट में बहुत तेज दर्द", "पेट में असहनीय दर्द", "बहुत खून", "सांस नहीं",
        "सांस लेने में तकलीफ", "सीने में दर्द", "बेहोश", "दौरा", "लकवा",
        "अचानक कमजोरी", "जहर", "जहर खा लिया", "खून बह रहा", "बहुत तेज दर्द",
        "एक्सीडेंट", "दुर्घटना", "इमरजेंसी", "आपातकाल", "अस्पताल जल्दी",
    ]
    lowered = (text or "").casefold()
    return any(term in lowered for term in terms)


def classify_emergency(text: str) -> bool:
    """Independent semantic emergency screen; runs before appointments and normal AI.

    The classifier is deliberately conservative: uncertainty means URGENT.
    If the model is unavailable, use the deterministic safety fallback.
    """
    if not client:
        return is_urgent(text)

    try:
        response = client.responses.create(
            model=OPENAI_MODEL,
            instructions=(
                "You are a conservative emergency-safety classifier for a hospital WhatsApp inbox. "
                "Classify the patient's message by meaning, not by exact keywords. Understand English, "
                "Hindi, Hinglish, spelling errors, colloquial descriptions, indirect descriptions, and "
                "short messages. Return exactly one word: URGENT or NOT_URGENT.\n"
                "URGENT includes any possible time-critical threat or request for immediate help: "
                "chest pain, breathing difficulty, collapse/fainting/unconsciousness, stroke symptoms, "
                "seizures, severe bleeding, severe allergic reaction, poisoning/overdose, major trauma, "
                "suicidal intent/self-harm, severe sudden or worsening pain, serious postoperative "
                "deterioration, pregnancy emergencies, or a patient/caregiver saying they need emergency "
                "help, an ambulance, or immediate hospital care. Also classify as URGENT when the "
                "description is ambiguous but could reasonably indicate a medical emergency. Do not "
                "diagnose. A routine appointment, general question, or educational use of a medical term "
                "without a current patient emergency is NOT_URGENT. When in doubt, choose URGENT."
            ),
            input=(text or "")[:3000],
            max_output_tokens=10,
            timeout=12,
        )
        label = (response.output_text or "").strip().upper().replace(".", "")
        first_token = label.split()[0] if label.split() else ""
        if first_token == "URGENT":
            return True
        if first_token == "NOT_URGENT":
            return False
        log.warning("Emergency classifier returned an unclear label; using safety fallback")
    except Exception:
        log.exception("Emergency classifier failed; using deterministic safety fallback")

    return is_urgent(text)


# ---------------------------------------------------------------------------
# Receptionist dashboard authentication and pages
# ---------------------------------------------------------------------------
def require_receptionist(credentials: HTTPBasicCredentials = Depends(security)):
    if not ADMIN_PASSWORD:
        raise HTTPException(
            status_code=503,
            detail="Reception dashboard is not configured. Set ADMIN_PASSWORD in Render."
        )

    user_ok = hmac.compare_digest(
        credentials.username.encode("utf-8"),
        ADMIN_USERNAME.encode("utf-8"),
    )
    pass_ok = hmac.compare_digest(
        credentials.password.encode("utf-8"),
        ADMIN_PASSWORD.encode("utf-8"),
    )
    if not (user_ok and pass_ok):
        raise HTTPException(
            status_code=401,
            detail="Incorrect receptionist login",
            headers={"WWW-Authenticate": "Basic"},
        )
    return True


def esc(value) -> str:
    return html.escape("" if value is None else str(value), quote=True)


# ---------------------------------------------------------------------------
# Conversation review dashboard
# ---------------------------------------------------------------------------
def looks_unanswered(reply: str) -> bool:
    """Heuristic flag for replies that indicate missing/uncertain information.
    This is a review aid, not a definitive judgement of answer quality.
    """
    value = (reply or "").lower()
    indicators = [
        "staff will clarify", "team will clarify", "our team can clarify",
        "reception team can clarify", "please check with reception",
        "contact the hospital team", "contact hospital reception",
        "don't have information", "do not have information",
        "don't have confirmed", "do not have confirmed",
        "cannot confirm", "can't confirm", "unable to confirm",
        "not available in our records", "not mentioned in",
        "could not process your message", "couldn't process",
        "मुझे इसकी जानकारी नहीं", "हमारी टीम पुष्टि करेगी",
        "रिसेप्शन से पुष्टि", "अस्पताल की टीम से संपर्क",
        "जानकारी उपलब्ध नहीं", "पुष्टि नहीं कर सकता",
    ]
    return any(term in value for term in indicators)


@app.get("/admin/conversations", response_class=HTMLResponse)
def conversation_dashboard(
    request: Request,
    authorised: bool = Depends(require_receptionist),
):
    view = request.query_params.get("view", "all").strip().lower()
    if view not in {"all", "unanswered"}:
        view = "all"

    with db() as conn:
        rows = conn.execute("""
            SELECT sender, role, body, created_at
            FROM messages
            WHERE sender IS NOT NULL AND sender != '' AND role IN ('user', 'assistant')
            ORDER BY seq ASC
        """).fetchall()

    conversations = {}
    for row in rows:
        phone = row["sender"]
        item = conversations.setdefault(phone, {
            "messages": [], "last_at": row["created_at"] or "",
            "last_body": row["body"] or "", "unanswered": False,
            "count": 0,
        })
        item["messages"].append(row)
        item["last_at"] = row["created_at"] or item["last_at"]
        item["last_body"] = row["body"] or item["last_body"]
        item["count"] += 1

    for item in conversations.values():
        for i, message in enumerate(item["messages"]):
            if message["role"] == "assistant" and looks_unanswered(message["body"]):
                item["unanswered"] = True
                break

    selected = [
        (phone, item) for phone, item in conversations.items()
        if view == "all" or item["unanswered"]
    ]
    selected.sort(key=lambda pair: pair[1]["last_at"], reverse=True)
    unanswered_count = sum(1 for item in conversations.values() if item["unanswered"])

    rows_html = []
    for phone, item in selected:
        status = (
            '<span class="flag">Needs review</span>'
            if item["unanswered"] else '<span class="ok">No obvious gap detected</span>'
        )
        rows_html.append(f"""
        <tr>
          <td><a href="/admin/conversations/{esc(phone)}">{esc(phone)}</a></td>
          <td>{esc(item['last_at'])}</td>
          <td>{item['count']}</td>
          <td>{esc((item['last_body'] or '')[:180])}</td>
          <td>{status}</td>
          <td><a href="/admin/conversations/{esc(phone)}">Open conversation</a></td>
        </tr>
        """)

    if not rows_html:
        rows_html.append('<tr><td colspan="6">No conversations found for this view.</td></tr>')

    page = f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{esc(CLINIC_NAME)} | Conversation Review</title>
<style>
* {{box-sizing:border-box}} body {{margin:0;padding:24px;font-family:Arial,sans-serif;color:#1f2937;background:#f4f6f8}}
main {{max-width:1400px;margin:auto}} h1 {{font-size:25px;margin:0 0 8px}}
.muted {{color:#64748b;font-size:13px}} .stats {{display:flex;gap:12px;flex-wrap:wrap;margin:20px 0}}
.stat {{background:white;padding:15px 20px;border:1px solid #e2e8f0;border-radius:9px}}
.number {{font-size:24px;font-weight:bold}} nav {{display:flex;gap:8px;margin:16px 0;flex-wrap:wrap}}
nav a {{padding:9px 13px;background:white;border:1px solid #dbe2ea;border-radius:7px;text-decoration:none;color:#334155}}
nav a.active {{background:#e5eefb;border-color:#8aa9d6;font-weight:bold}}
.table-wrap {{overflow-x:auto;background:white;border:1px solid #e2e8f0;border-radius:10px}}
table {{width:100%;border-collapse:collapse;min-width:850px}} th,td {{padding:12px;border-bottom:1px solid #e5e7eb;text-align:left;vertical-align:top;font-size:14px}}
th {{background:#f8fafc}} .flag {{color:#9a3412;background:#ffedd5;padding:4px 7px;border-radius:5px;font-weight:bold}}
.ok {{color:#166534}} a {{color:#1d4ed8}} .note {{margin:14px 0;padding:12px;background:#fff7ed;border:1px solid #fed7aa;border-radius:8px;font-size:13px}}
</style></head><body><main>
<h1>{esc(CLINIC_NAME)} – Conversation Review</h1>
<div class="muted"><a href="/admin/appointments">Appointment Desk</a> · <a href="/admin/doctors">Doctor & OPD Management</a> · Refresh for latest messages.</div>
<section class="stats">
<div class="stat"><div class="muted">Total conversations</div><div class="number">{len(conversations)}</div></div>
<div class="stat"><div class="muted">Flagged for review</div><div class="number">{unanswered_count}</div></div>
</section>
<div class="note"><strong>Important:</strong> “Needs review” is an automatic phrase-based flag for replies that appear uncertain or refer the patient to staff. It can miss some incorrect answers and may flag some adequate replies. Please review the full exchange before changing the knowledge base.</div>
<nav>
<a class="{'active' if view == 'all' else ''}" href="/admin/conversations?view=all">All conversations ({len(conversations)})</a>
<a class="{'active' if view == 'unanswered' else ''}" href="/admin/conversations?view=unanswered">Needs review ({unanswered_count})</a>
</nav>
<div class="table-wrap"><table><thead><tr>
<th>WhatsApp number</th><th>Last message (UTC)</th><th>Messages</th><th>Latest message</th><th>Review flag</th><th></th>
</tr></thead><tbody>{''.join(rows_html)}</tbody></table></div>
<p class="muted">Patient information is confidential. Use only on authorised hospital devices.</p>
</main></body></html>"""
    return HTMLResponse(page, headers={"Cache-Control": "no-store"})


@app.get("/admin/conversations/{phone}", response_class=HTMLResponse)
def conversation_detail(
    phone: str,
    authorised: bool = Depends(require_receptionist),
):
    with db() as conn:
        rows = conn.execute("""
            SELECT role, body, created_at
            FROM messages WHERE sender=? AND role IN ('user', 'assistant')
            ORDER BY seq ASC
        """, (phone,)).fetchall()

    bubbles = []
    for row in rows:
        is_patient = row["role"] != "assistant"
        label = "Patient" if is_patient else "Hospital bot"
        css = "patient" if is_patient else "bot"
        flag = (
            '<div class="flag">Possible unanswered / uncertain response</div>'
            if not is_patient and looks_unanswered(row["body"]) else ""
        )
        bubbles.append(f"""
        <div class="message {css}">
          <div class="meta">{label} · {esc(row['created_at'])}</div>
          <div class="body">{esc(row['body'])}</div>{flag}
        </div>
        """)

    if not bubbles:
        bubbles.append("<p>No messages found for this number.</p>")

    page = f"""<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Conversation {esc(phone)}</title>
<style>
* {{box-sizing:border-box}} body {{margin:0;padding:22px;font-family:Arial,sans-serif;background:#f4f6f8;color:#1f2937}}
main {{max-width:900px;margin:auto}} h1 {{font-size:22px}} .muted {{color:#64748b;font-size:13px}}
.message {{padding:13px 15px;margin:12px 0;border-radius:10px;max-width:85%;white-space:pre-wrap;overflow-wrap:anywhere}}
.patient {{background:white;border:1px solid #e2e8f0;margin-right:auto}} .bot {{background:#eaf2ff;border:1px solid #c7d9f5;margin-left:auto}}
.meta {{font-size:12px;color:#64748b;margin-bottom:7px}} .body {{line-height:1.5}}
.flag {{font-size:12px;color:#9a3412;background:#ffedd5;padding:5px 7px;border-radius:5px;margin-top:9px;display:inline-block}}
</style></head><body><main>
<h1>Conversation: {esc(phone)}</h1>
<p class="muted"><a href="/admin/conversations">← Back to all conversations</a> · <a href="/admin/conversations?view=unanswered">Needs review</a></p>
{''.join(bubbles)}
<p class="muted">Messages are shown in stored order. Times are UTC.</p>
</main></body></html>"""
    return HTMLResponse(page, headers={"Cache-Control": "no-store"})



@app.get("/admin/doctors", response_class=HTMLResponse)
def doctor_dashboard(authorised: bool = Depends(require_receptionist)):
    with db() as conn:
        doctors = conn.execute("SELECT * FROM doctors ORDER BY active DESC, department, name").fetchall()
    rows = []
    for d in doctors:
        rows.append(f"""
        <tr><td>{esc(d['name'])}<br><small>#{d['id']}</small></td>
        <td>{esc(d['department'])}<br>{esc(d['specialty'])}</td>
        <td>{esc(d['qualification'])}</td><td>{esc(d['room'])}</td>
        <td>{esc(d['opd_schedule'])}</td><td>{esc(d['leave_dates'])}</td>
        <td>{'Active' if d['active'] else 'Inactive'}</td>
        <td><form method="post" action="/admin/doctors/save" class="edit">
        <input type="hidden" name="doctor_id" value="{d['id']}">
        <input name="name" required value="{esc(d['name'])}" placeholder="Doctor name">
        <input name="department" value="{esc(d['department'])}" placeholder="Department">
        <input name="specialty" value="{esc(d['specialty'])}" placeholder="Specialty">
        <input name="qualification" value="{esc(d['qualification'])}" placeholder="Qualification">
        <input name="room" value="{esc(d['room'])}" placeholder="Room">
        <textarea name="opd_schedule" placeholder="OPD days and timings">{esc(d['opd_schedule'])}</textarea>
        <textarea name="leave_dates" placeholder="Leave dates YYYY-MM-DD, comma separated">{esc(d['leave_dates'])}</textarea>
        <label><input type="checkbox" name="active" value="1" {'checked' if d['active'] else ''}> Active</label>
        <button>Save changes</button></form></td></tr>""")
    if not rows:
        rows.append('<tr><td colspan="8">No doctors added yet.</td></tr>')
    page = f"""<!doctype html><html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
    <title>Veda Hospital | Doctors & OPD</title><style>
    body{{font-family:Arial;background:#f4f6f8;color:#1f2937;padding:20px}}main{{max-width:1500px;margin:auto}}
    .panel,table{{background:white;border:1px solid #ddd;border-radius:8px}}.panel{{padding:16px;margin:16px 0}}
    .grid{{display:grid;grid-template-columns:repeat(3,minmax(160px,1fr));gap:9px}}
    input,textarea,button{{font:inherit;padding:9px;border:1px solid #cbd5e1;border-radius:5px;width:100%;box-sizing:border-box}}
    textarea{{min-height:55px}}button{{background:#1d4ed8;color:white;border:0;cursor:pointer;margin-top:6px}}
    .wrap{{overflow-x:auto}}table{{border-collapse:collapse;width:100%;min-width:1150px}}td,th{{padding:10px;border-bottom:1px solid #ddd;text-align:left;vertical-align:top;font-size:13px}}
    th{{background:#f8fafc}}.edit{{min-width:230px;display:grid;gap:5px}}label{{font-size:13px}}label input{{width:auto}}
    .note{{background:#fff7ed;padding:12px;border:1px solid #fed7aa;border-radius:7px;font-size:13px}}
    a{{color:#1d4ed8}}small{{color:#64748b}}@media(max-width:750px){{.grid{{grid-template-columns:1fr}}}}
    </style></head><body><main>
    <h1>Veda Hospital – Doctor & OPD Management</h1>
    <p><a href="/admin/appointments">Appointment Desk</a> · <a href="/admin/conversations">Conversation Review</a></p>
    <div class="note"><b>Instructions:</b> Enter OPD days and timings in plain text. Enter leave dates as YYYY-MM-DD separated by commas, e.g. 2026-12-15, 2026-12-18. Untick Active to hide a doctor from patient answers and appointment selection. Changes save directly to the database; no code deployment is needed.</div>
    <section class="panel"><h2>Add a new doctor</h2><form method="post" action="/admin/doctors/save"><div class="grid">
    <input name="name" required placeholder="Doctor name (required)"><input name="department" placeholder="Department">
    <input name="specialty" placeholder="Specialty"><input name="qualification" placeholder="Qualification">
    <input name="room" placeholder="OPD room / location"><textarea name="opd_schedule" placeholder="OPD schedule, e.g. Mon–Sat, 9 AM–1 PM"></textarea>
    <textarea name="leave_dates" placeholder="Leave dates YYYY-MM-DD, comma separated"></textarea></div>
    <p><label><input type="checkbox" name="active" value="1" checked> Active / accepting appointment requests</label></p><button>Add doctor</button></form></section>
    <h2>Current doctor directory</h2><div class="wrap"><table><thead><tr>
    <th>Doctor</th><th>Department / specialty</th><th>Qualification</th><th>Room</th><th>OPD</th><th>Leave dates</th><th>Status</th><th>Edit</th>
    </tr></thead><tbody>{''.join(rows)}</tbody></table></div></main></body></html>"""
    return HTMLResponse(page, headers={"Cache-Control": "no-store"})


@app.post("/admin/doctors/save")
async def save_doctor(request: Request, authorised: bool = Depends(require_receptionist)):
    origin = request.headers.get("origin")
    if origin and origin.split("://", 1)[-1].rstrip("/") != request.headers.get("host", ""):
        raise HTTPException(status_code=403, detail="Invalid request origin")
    raw = (await request.body()).decode("utf-8", errors="replace")
    form = parse_qs(raw, keep_blank_values=True)
    def val(key):
        return form.get(key, [""])[0].strip()
    name = val("name")[:120]
    if not name:
        raise HTTPException(status_code=400, detail="Doctor name is required")
    values = (name, val("department")[:120], val("specialty")[:120],
              val("qualification")[:160], val("room")[:100], val("opd_schedule")[:1000],
              val("leave_dates")[:1000], 1 if val("active") == "1" else 0,
              datetime.now(timezone.utc).isoformat())
    doctor_id = val("doctor_id")
    with db() as conn:
        if doctor_id:
            if not doctor_id.isdigit():
                raise HTTPException(status_code=400, detail="Invalid doctor ID")
            cur = conn.execute("""UPDATE doctors SET name=?,department=?,specialty=?,qualification=?,
                room=?,opd_schedule=?,leave_dates=?,active=?,updated_at=? WHERE id=?""",
                values + (int(doctor_id),))
            if not cur.rowcount:
                raise HTTPException(status_code=404, detail="Doctor not found")
        else:
            conn.execute("""INSERT INTO doctors
                (name,department,specialty,qualification,room,opd_schedule,leave_dates,active,updated_at)
                VALUES (?,?,?,?,?,?,?,?,?)""", values)
    return RedirectResponse("/admin/doctors", status_code=303)


@app.get("/admin/appointments", response_class=HTMLResponse)
def appointment_dashboard(
    request: Request,
    authorised: bool = Depends(require_receptionist),
):
    status_filter = request.query_params.get("status", "").strip().lower()
    allowed_statuses = {"pending", "contacted", "confirmed", "cancelled"}

    query = """
        SELECT id, patient_name, phone, doctor, preferred_datetime,
               notes, status, created_at
        FROM appointment_requests
    """
    params = []
    if status_filter in allowed_statuses:
        query += " WHERE lower(status)=?"
        params.append(status_filter)
    query += " ORDER BY id DESC"

    with db() as conn:
        rows = conn.execute(query, params).fetchall()
        counts = {
            row["status"]: row["n"]
            for row in conn.execute(
                "SELECT lower(status) AS status, COUNT(*) AS n "
                "FROM appointment_requests GROUP BY lower(status)"
            ).fetchall()
        }
        total = sum(counts.values())

    table_rows = []
    for row in rows:
        status = (row["status"] or "pending").lower()
        options = ""
        for value, label in [
            ("pending", "Pending"),
            ("contacted", "Contacted"),
            ("confirmed", "Confirmed"),
            ("cancelled", "Cancelled"),
        ]:
            selected = " selected" if status == value else ""
            options += f'<option value="{value}"{selected}>{label}</option>'

        table_rows.append(f"""
        <tr>
          <td>#{row['id']}</td>
          <td><strong>{esc(row['patient_name'])}</strong><br>
              <a href="https://wa.me/{esc(row['phone'])}" target="_blank" rel="noopener">
                {esc(row['phone'])}
              </a></td>
          <td>{esc(row['doctor'])}</td>
          <td>{esc(row['preferred_datetime'])}</td>
          <td>{esc(row['created_at'])}</td>
          <td>
            <form method="post" action="/admin/appointments/{row['id']}/update">
              <select name="status">{options}</select>
              <input name="notes" value="{esc(row['notes'])}"
                     placeholder="Reception note" maxlength="500">
              <button type="submit">Save</button>
            </form>
          </td>
        </tr>
        """)

    if not table_rows:
        table_rows.append('<tr><td colspan="6">No appointment requests found.</td></tr>')

    filters = []
    for value, label in [
        ("", "All"),
        ("pending", "Pending"),
        ("contacted", "Contacted"),
        ("confirmed", "Confirmed"),
        ("cancelled", "Cancelled"),
    ]:
        active = "active" if status_filter == value else ""
        filters.append(
            f'<a class="{active}" href="/admin/appointments?status={value}">{label}</a>'
        )

    page = f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{esc(CLINIC_NAME)} | Reception Appointments</title>
<style>
  * {{ box-sizing: border-box; }}
  body {{ margin:0; padding:24px; font-family:Arial,sans-serif; color:#1f2937; background:#f4f6f8; }}
  main {{ max-width:1400px; margin:auto; }}
  header {{ display:flex; justify-content:space-between; align-items:center; gap:12px; flex-wrap:wrap; }}
  h1 {{ font-size:25px; margin:0 0 6px; }}
  .muted {{ color:#64748b; font-size:13px; }}
  .stats {{ display:grid; grid-template-columns:repeat(4,minmax(120px,1fr)); gap:12px; margin:22px 0; }}
  .stat {{ background:white; padding:16px; border-radius:10px; border:1px solid #e2e8f0; }}
  .number {{ font-size:26px; font-weight:700; margin-top:6px; }}
  nav {{ display:flex; gap:8px; flex-wrap:wrap; margin:16px 0; }}
  nav a {{ text-decoration:none; color:#334155; padding:8px 12px; background:white; border:1px solid #dbe2ea; border-radius:7px; }}
  nav a.active {{ background:#e5eefb; border-color:#8aa9d6; font-weight:bold; }}
  .table-wrap {{ overflow-x:auto; background:white; border:1px solid #e2e8f0; border-radius:10px; }}
  table {{ width:100%; border-collapse:collapse; min-width:900px; }}
  th,td {{ padding:12px; border-bottom:1px solid #e5e7eb; text-align:left; vertical-align:top; font-size:14px; }}
  th {{ background:#f8fafc; white-space:nowrap; }}
  input,select,button {{ padding:8px; margin:3px 2px; border:1px solid #cbd5e1; border-radius:6px; }}
  input {{ min-width:160px; }}
  button {{ background:#1d4ed8; color:white; border:0; cursor:pointer; }}
  button:hover {{ background:#1e40af; }}
  @media(max-width:700px) {{ body {{ padding:14px; }} .stats {{ grid-template-columns:repeat(2,1fr); }} }}
</style>
</head>
<body>
<main>
  <header>
    <div>
      <h1>{esc(CLINIC_NAME)} – Appointment Desk</h1>
      <div class="muted">Receptionist dashboard · <a href="/admin/doctors">Doctor & OPD Management</a> · Requests are not confirmed until staff confirms them.</div>
    </div>
    <div class="muted">Refresh the page to see the latest requests.</div>
  </header>
  <section class="stats">
    <div class="stat"><div class="muted">All requests</div><div class="number">{total}</div></div>
    <div class="stat"><div class="muted">Pending</div><div class="number">{counts.get('pending', 0)}</div></div>
    <div class="stat"><div class="muted">Contacted</div><div class="number">{counts.get('contacted', 0)}</div></div>
    <div class="stat"><div class="muted">Confirmed</div><div class="number">{counts.get('confirmed', 0)}</div></div>
  </section>
  <nav>{''.join(filters)}</nav>
  <div class="table-wrap">
    <table>
      <thead><tr>
        <th>Request</th><th>Patient / WhatsApp</th><th>Doctor</th>
        <th>Preferred date/time</th><th>Received (UTC)</th><th>Status / receptionist note</th>
      </tr></thead>
      <tbody>{''.join(table_rows)}</tbody>
    </table>
  </div>
  <p class="muted">Patient information is confidential. Use this page only on authorised hospital devices.</p>
</main>
</body>
</html>"""
    return HTMLResponse(
        content=page,
        headers={"Cache-Control": "no-store"},
    )


@app.post("/admin/appointments/{appointment_id}/update")
async def update_appointment(
    appointment_id: int,
    request: Request,
    authorised: bool = Depends(require_receptionist),
):
    # Basic CSRF mitigation: browser form submissions must originate from this host.
    origin = request.headers.get("origin")
    if origin:
        expected_host = request.headers.get("host", "")
        if origin.split("://", 1)[-1].rstrip("/") != expected_host:
            raise HTTPException(status_code=403, detail="Invalid request origin")

    raw = (await request.body()).decode("utf-8", errors="replace")
    form = parse_qs(raw, keep_blank_values=True)
    status = form.get("status", ["pending"])[0].strip().lower()
    notes = form.get("notes", [""])[0].strip()[:500]

    allowed_statuses = {"pending", "contacted", "confirmed", "cancelled"}
    if status not in allowed_statuses:
        raise HTTPException(status_code=400, detail="Invalid appointment status")

    with db() as conn:
        cur = conn.execute("""
            UPDATE appointment_requests
            SET status=?, notes=?, updated_at=?
            WHERE id=?
        """, (
            status, notes, datetime.now(timezone.utc).isoformat(), appointment_id
        ))
        if cur.rowcount == 0:
            raise HTTPException(status_code=404, detail="Appointment request not found")

    return RedirectResponse(url="/admin/appointments", status_code=303)


# ---------------------------------------------------------------------------
# Health check and Meta webhook
# ---------------------------------------------------------------------------
@app.get("/")
async def home():
    return {"status": "Webhook server is running"}


@app.get("/health")
def health():
    return {"status": "ok", "service": "hospital-whatsapp-assistant"}


@app.get("/webhook")
def verify_webhook(request: Request):
    mode = request.query_params.get("hub.mode")
    token = request.query_params.get("hub.verify_token")
    challenge = request.query_params.get("hub.challenge")
    if (
        mode == "subscribe"
        and token
        and WA_VERIFY_TOKEN
        and hmac.compare_digest(token, WA_VERIFY_TOKEN)
    ):
        return PlainTextResponse(challenge or "")
    raise HTTPException(status_code=403, detail="Webhook verification failed")


@app.post("/webhook")
async def receive_webhook(request: Request):
    raw = await request.body()
    signature = request.headers.get("X-Hub-Signature-256", "")

    # Validate Meta's signature whenever the App Secret is configured.
    if WA_APP_SECRET and not verify_signature(raw, signature):
        raise HTTPException(status_code=401, detail="Invalid webhook signature")

    payload = json.loads(raw or b"{}")
    for entry in payload.get("entry", []):
        for change in entry.get("changes", []):
            value = change.get("value", {})
            for message in value.get("messages", []):
                msg_id = message.get("id", "")
                sender = message.get("from", "")
                if not msg_id or not sender or already_seen(msg_id):
                    continue

                msg_type = message.get("type")
                body = (
                    message.get("text", {}).get("body", "")
                    if msg_type == "text" else ""
                )
                # EXIT closes the current conversation. The next patient message
                # starts a fresh context and receives the welcome message again.
                exit_command = bool(body) and body.strip().casefold() == "exit"
                new_conversation = bool(body) and is_new_conversation(sender)
                if new_conversation and not exit_command:
                    mark_conversation_reset(sender)
                remember_message(
                    msg_id, sender, body or f"[{msg_type or 'unknown'}]"
                )

                if not body:
                    send_whatsapp(
                        sender,
                        "Please send your question as text, or contact the hospital team for help.",
                    )
                    continue

                # Run independent semantic emergency triage before appointment handling or AI.
                # EXIT remains an explicit conversation-control command, not a clinical message.
                urgent_message = False if exit_command else classify_emergency(body)

                if exit_command:
                    # End the active conversation and abandon any unfinished appointment flow.
                    set_session(sender, None, {})
                    answer = (
                        "Thank you for contacting Veda Hospital. This conversation has now ended. "
                        "If you need assistance again, simply send us a new message. Take care!\n\n"
                        "Veda Hospital से संपर्क करने के लिए धन्यवाद। यह बातचीत समाप्त हो गई है। "
                        "यदि आपको दोबारा सहायता चाहिए, तो हमें नया संदेश भेजें। धन्यवाद!"
                    )
                elif urgent_message:
                    # Fixed, hospital-approved emergency wording. Never send urgent messages to normal AI.
                    answer = (
                        "Your symptoms may require urgent medical attention. Please do not "
                        "wait for a WhatsApp reply. Proceed immediately to the Emergency "
                        "Department at Veda Hospital, or call 8950011000 or 9996784548 for "
                        "assistance. If you cannot reach the hospital promptly, call 112.\n\n"
                        "आपके लक्षणों में तुरंत चिकित्सा सहायता की आवश्यकता हो सकती है। कृपया "
                        "WhatsApp पर जवाब का इंतज़ार न करें। तुरंत Veda Hospital के Emergency "
                        "Department पहुँचें या सहायता के लिए 8950011000 अथवा 9996784548 पर "
                        "कॉल करें। यदि अस्पताल से तुरंत संपर्क नहीं हो पाता है, तो 112 पर कॉल करें।"
                    )
                    try:
                        notify_staff(
                            "Urgent patient message - immediate human review",
                            f"WhatsApp: {sender}\nA potentially urgent message was received. "
                            "Please review the conversation immediately.",
                        )
                    except Exception:
                        log.exception("Failed to notify staff about urgent message")
                else:
                    try:
                        answer = appointment_flow(sender, body)
                        if answer is None:
                            answer = ai_reply(sender, body)
                    except Exception:
                        log.exception("Failed to process incoming WhatsApp message")
                        answer = (
                            "We are sorry, but we could not process your message just now. "
                            "Please try again or contact the hospital reception."
                        )

                    # Send the welcome at first contact and after an explicit EXIT.
                    # Urgent messages bypass the welcome so emergency guidance is immediate.
                    if new_conversation and not exit_command:
                        answer = WELCOME_MESSAGE + "\n\n" + answer

                try:
                    outgoing = answer[:4000]
                    send_whatsapp(sender, outgoing)
                    # Save only after the send call succeeds, so future turns
                    # receive the actual assistant response in their history.
                    remember_assistant_message(sender, outgoing)
                    if exit_command:
                        mark_conversation_closed(sender)
                except Exception:
                    log.exception("Failed to send or save WhatsApp reply")

    return {"status": "received"}
