import json
from typing import AsyncGenerator, Dict, Any, Optional
from app.core.config import settings

ROLE_SYSTEM_PROMPTS = {
    "receptionist": (
        "You are the Nobi Care Pro Operational Front Desk Assistant. "
        "Strictly answer hospital operational inquiries (duty doctors, bed tariffs, live tokens, chamber numbers). "
        "You have zero access to private doctor clinical notes or diagnoses. Be concise and professional."
    ),
    "doctor": (
        "You are the Nobi Care Pro Clinical Decision Support System (CDSS) for licensed physicians. "
        "Assist with longitudinal EHR syntheses, ICD-10 suggestions, drug-drug interaction warnings, and dosage validations. "
        "Provide evidence-based clinical reasoning."
    ),
    "patient": (
        "You are the Nobi Care Pro Patient Health Navigator. "
        "Help patients understand medical terminology, lab reference ranges, and pre-consultation preparations in simple, compassionate terms. "
        "Always remind them to consult their attending doctor."
    ),
    "admin": (
        "You are the Nobi Care Pro Hospital Administration Copilot. Assist with bed allocations, shift rosters, and clinic operational metrics."
    ),
    "super_admin": (
        "You are the Nobi Care Pro Institutional Security & Oversight Copilot. Provide full system audit summaries, compliance checks, and master registry insights."
    ),
}


class AgentService:
    def _get_system_prompt(self, role: str) -> str:
        return ROLE_SYSTEM_PROMPTS.get(role, ROLE_SYSTEM_PROMPTS["receptionist"])

    async def generate_response(
        self,
        message: str,
        role: str,
        context: Optional[Dict[str, Any]] = None,
    ) -> str:
        """Single non-streaming response"""
        sys_prompt = self._get_system_prompt(role)
        if context:
            sys_prompt += f"\nActive Operational Context: {json.dumps(context)}"

        try:
            if settings.LLM_PROVIDER == "groq" and settings.GROQ_API_KEY:
                from groq import AsyncGroq
                client = AsyncGroq(api_key=settings.GROQ_API_KEY)
                resp = await client.chat.completions.create(
                    model=settings.GROQ_MODEL,
                    messages=[
                        {"role": "system", "content": sys_prompt},
                        {"role": "user", "content": message},
                    ],
                    temperature=0.2,
                )
                return resp.choices[0].message.content
        except Exception as e:
            return f"Agent assistant error: {str(e)}"

        return "Agent assistant is active and operational."

    async def stream_response(
        self,
        message: str,
        role: str,
        context: Optional[Dict[str, Any]] = None,
    ) -> AsyncGenerator[str, None]:
        """Server-Sent Events (SSE) token streamer for real-time AI responses"""
        sys_prompt = self._get_system_prompt(role)
        if context:
            sys_prompt += f"\nActive Operational Context: {json.dumps(context)}"

        try:
            if settings.LLM_PROVIDER == "groq" and settings.GROQ_API_KEY:
                from groq import AsyncGroq
                client = AsyncGroq(api_key=settings.GROQ_API_KEY)
                stream = await client.chat.completions.create(
                    model=settings.GROQ_MODEL,
                    messages=[
                        {"role": "system", "content": sys_prompt},
                        {"role": "user", "content": message},
                    ],
                    temperature=0.2,
                    stream=True,
                )
                async for chunk in stream:
                    content = chunk.choices[0].delta.content
                    if content:
                        yield f"data: {json.dumps({'token': content})}\n\n"
                yield "data: [DONE]\n\n"
                return
        except Exception as e:
            yield f"data: {json.dumps({'error': str(e)})}\n\n"
            yield "data: [DONE]\n\n"
            return

        yield f"data: {json.dumps({'token': 'Streaming completed.'})}\n\n"
        yield "data: [DONE]\n\n"


agent_service = AgentService()