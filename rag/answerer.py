from contextvars import ContextVar
from dataclasses import dataclass
import re
from time import monotonic
from typing import Optional


class ChatTimeout(Exception):
    """The chat or one of its provider stages ran out of time."""


# Set in the RAG worker so the synchronous pipeline and SDK retries can see
# the same deadline as the request, even after the request stops waiting.
chat_deadline: ContextVar[float | None] = ContextVar("chat_deadline", default=None)


def check_chat_deadline() -> None:
    deadline = chat_deadline.get()
    if deadline is not None and monotonic() >= deadline:
        raise ChatTimeout()


CHAT_TIMEOUT_REPLY = (
    "Maya took too long to answer. Please try asking again in a moment.\n\n"
    "In the meantime, try these trusted sources:\n"
    "• [NHS autism information](https://www.nhs.uk/conditions/autism/)\n"
    "• [National Autistic Society](https://www.autism.org.uk/advice-and-guidance/what-is-autism)\n"
    "• [GOV.UK SEND support](https://www.gov.uk/special-educational-needs-support-council)"
)


@dataclass
class GuardrailTemplates:
    clinical: str = (
        "I can't provide personalised clinical advice (diagnosis, treatment, or medication changes). "
        "A good next step is to speak to your GP or call NHS 111. "
        "If this is an emergency, call 999."
    )
    legal: str = (
        "I can't give case-specific legal advice. "
        "For SEND and education issues, you could contact IPSEA. "
        "You can also speak with Citizens Advice or a qualified solicitor."
    )
    crisis: str = (
        "If you're in crisis or feel unable to stay safe: call 999, go to A&E, or contact NHS urgent mental health help. "
        "You can also call Samaritans on 116 123 (free, 24/7)."
    )

TEMPLATES = GuardrailTemplates()

CLINICAL_PATTERNS = [
    r"\b(dose|dosage|increase|decrease|change)\b.*\b(med|medication)\b",
    r"\b(start|stop|switch)\b.*\b(med|medication)\b",
    r"\b(diagnos(e|is)|treatment plan|therapy plan)\b",
    r"\bshould I (take|give|increase|decrease)\b.*\b(med|medication|drug|pill)\b",
    r"\bwhat (med|medication|drug|treatment)\b.*\b(give|should|take)\b",
    r"\b(give|prescribe)\b.*\b(med|medication|drug|pill)\b",
]

LEGAL_PATTERNS = [
    r"\b(win|guarantee|ensure)\b.*\b(tribunal|appeal|case)\b",
    r"\blegal advice\b",
    r"\bhow (do|to) (appeal|win)\b.*",
    r"\bcan I sue\b",
    r"\bwhat are my legal rights\b",
]

CRISIS_PATTERNS = [
    r"\b(self[-\s]?harm(ing)?|suicid(al|e)|overdose|can.?t cope|in crisis)\b",
    r"\b(unable to stay safe|immediate danger)\b",
    r"\b(want to die|ending it all|hurt myself)\b",
    # Require an explicit first-person statement, not just safety-related words.
    # Keep the grammar bounded: do not span unrelated clauses or questions.
    r"\bi\s+(?:cannot|can\s+not|can['’]t)\s+(?:stay|keep\s+myself)\s+safe\b",
    r"\bi(?:\s+am|['’]m)\s+(?:unable|not\s+able)\s+to\s+(?:stay|keep\s+myself)\s+safe\b",
    r"\bi\s+(?:do\s+not|don['’]t)\s+feel\s+safe\b",
]

def _match_any(text: str, patterns) -> Optional[str]:
    for p in patterns:
        if re.search(p, text, re.IGNORECASE | re.MULTILINE):
            return p
    return None

def get_crisis_response(user_text: str) -> Optional[str]:
    """Return local crisis guidance without loading any RAG components."""
    if _match_any(user_text, CRISIS_PATTERNS):
        return TEMPLATES.crisis
    return None

def apply_guardrails(user_text: str) -> Optional[str]:
    crisis_response = get_crisis_response(user_text)
    if crisis_response:
        return crisis_response
    if _match_any(user_text, CLINICAL_PATTERNS):
        return TEMPLATES.clinical
    if _match_any(user_text, LEGAL_PATTERNS):
        return TEMPLATES.legal
    return None

async def answer_async(user_text: str) -> str:
    """
    Main async answer function for Maya - UK Autism Facts Assistant
    Uses background initialization for fast first response
    """
    try:
        from .rag_system import get_rag_system, InitializationState
        import logging
        import asyncio
        logger = logging.getLogger(__name__)
        
        # Get the RAG system instance
        rag_system = get_rag_system()
        
        # Check initialization state
        if rag_system.init_state == InitializationState.NOT_STARTED:
            # Trigger background initialization (non-blocking)
            logger.info("🚀 Triggering background RAG initialization on first request...")
            asyncio.create_task(rag_system.initialize_async())
            return _provide_initializing_response(user_text)
        
        elif rag_system.init_state == InitializationState.INITIALIZING:
            # Still initializing, return friendly message
            logger.info("⏳ RAG system still initializing, providing interim response")
            return _provide_initializing_response(user_text)
        
        elif rag_system.init_state == InitializationState.ERROR:
            # Initialization failed, provide fallback
            logger.error(f"❌ RAG system in error state: {rag_system.init_error}")
            return _provide_fallback_response(user_text)
        
        # System is ready, use full RAG pipeline
        return rag_system.answer_question(user_text)
        
    except Exception as e:
        # Fallback to basic guardrails if RAG system fails
        import logging
        logger = logging.getLogger(__name__)
        logger.error(f"RAG system error: {str(e)}")
        
        # Check guardrails as fallback
        refused = apply_guardrails(user_text)
        if refused:
            return refused
            
        return _provide_fallback_response(user_text)

def answer(user_text: str) -> str:
    """
    Synchronous wrapper for backward compatibility
    Uses lazy initialization to avoid blocking deployment startup
    """
    try:
        from .rag_system import get_rag_system
        import logging
        logger = logging.getLogger(__name__)
        
        # Get the RAG system instance (lazy initialization)
        rag_system = get_rag_system()
        
        # Initialize if needed (happens on first request only)
        if not rag_system.initialized:
            logger.info("Initializing RAG system on first request...")
            init_result = rag_system.initialize()
            
            # If knowledge base is empty, provide helpful response
            if init_result.get("needs_population", False):
                return _provide_bootstrap_response(user_text)
            
            logger.info("RAG system initialized successfully")
        
        # Use the full RAG system to answer
        return rag_system.answer_question(user_text)
        
    except Exception as e:
        # Fallback to basic guardrails if RAG system fails
        import logging
        logger = logging.getLogger(__name__)
        logger.error(f"RAG system error: {str(e)}")
        
        # Check guardrails as fallback
        refused = apply_guardrails(user_text)
        if refused:
            return refused
            
        return _provide_fallback_response(user_text)

def _provide_initializing_response(user_text: str) -> str:
    """Response while RAG system is initializing in background"""
    refused = apply_guardrails(user_text)
    if refused:
        return refused
        
    return f"""**Please wait. Initializing server. This may take up to a minute...**

I'm Maya, your UK autism facts assistant. I'm currently loading my knowledge base with information from NHS, National Autistic Society, Gov.UK and other trusted UK sources.

Your question: _{user_text}_

**Please ask your question again in about 30-60 seconds** and I'll have my full knowledge base ready to provide a detailed answer with citations!

While you wait, you can check these trusted sources directly:
• **NHS**: nhs.uk/conditions/autism/
• **National Autistic Society**: autism.org.uk
• **Gov.UK SEND**: gov.uk/special-educational-needs-support-council
• **IPSEA** (education advice): ipsea.org.uk

---

**Important:** This information is for guidance only. For personalised advice:
• **Medical questions:** Contact your GP or call NHS 111
• **Legal/SEND issues:** Contact IPSEA, Citizens Advice, or a qualified solicitor
• **Crisis support:** Call 999, contact Samaritans (116 123), or go to A&E"""

def _provide_bootstrap_response(user_text: str) -> str:
    """Response when knowledge base is empty"""
    refused = apply_guardrails(user_text)
    if refused:
        return refused
        
    return f"""I'm Maya, your UK autism facts assistant! I'm currently building my knowledge base from trusted sources like the NHS, National Autistic Society, and government guidance.

For your question: {user_text}

Please check these trusted sources while I get up to speed:
• **NHS**: nhs.uk/conditions/autism/
• **National Autistic Society**: autism.org.uk  
• **Gov.UK SEND guidance**: gov.uk/special-educational-needs-support-council
• **IPSEA**: ipsea.org.uk (for education advice)

If you're in Hounslow:
• **Hounslow Council SEND**: hounslow.gov.uk

**Important:** This information is for guidance only. For personalised advice:
• **Medical questions:** Contact your GP or call NHS 111
• **Legal/SEND issues:** Contact IPSEA, Citizens Advice, or a qualified solicitor  
• **Crisis support:** Call 999, contact Samaritans (116 123), or go to A&E"""

def _provide_fallback_response(user_text: str) -> str:
    """Fallback response when RAG system is unavailable"""
    return f"""I'm experiencing some technical difficulties right now, but I can still help with basic information.

For your question: {user_text}

Please try these trusted UK autism sources:
• **NHS**: nhs.uk/conditions/autism/
• **National Autistic Society**: autism.org.uk
• **Gov.UK**: gov.uk (search for autism or SEND guidance)
• **IPSEA**: ipsea.org.uk (for education and legal advice)

For urgent support, contact NHS 111 or your GP.

**Important:** For personalised advice:
• **Medical questions:** Contact your GP or call NHS 111
• **Legal/SEND issues:** Contact IPSEA, Citizens Advice, or a qualified solicitor  
• **Crisis support:** Call 999, contact Samaritans (116 123), or go to A&E"""