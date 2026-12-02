import json
import logging
from typing import AsyncGenerator, Dict, Any, Optional

from app.core.config import settings


logger = logging.getLogger(__name__)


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


NOT_SET_MESSAGE = (
    "AI chat is not set up for this role yet. Ask the hospital administrator to save a key."
)
ERROR_MESSAGE = "The AI assistant could not answer right now. Please try again."


class AgentService:
    def _get_system_prompt(self, role: str) -> str:
        return ROLE_SYSTEM_PROMPTS.get(role, ROLE_SYSTEM_PROMPTS["receptionist"])

    def _build_system_prompt(self, role: str, context: Optional[Dict[str, Any]]) -> str:
        sys_prompt = self._get_system_prompt(role)
        if context:
            sys_prompt += f"\nActive Operational Context: {json.dumps(context)}"
        return sys_prompt

    def _client(self, api_key: str, base_url: Optional[str]):
        from groq import AsyncGroq

        if base_url:
            return AsyncGroq(api_key=api_key, base_url=base_url)
        return AsyncGroq(api_key=api_key)

    async def generate_response(
        self,
        message: str,
        role: str,
        context: Optional[Dict[str, Any]] = None,
        api_key: Optional[str] = None,
        base_url: Optional[str] = None,
    ) -> str:
        """Single non-streaming response. The key comes from the admin page, passed in by the caller."""
        if not api_key:
            return NOT_SET_MESSAGE

        sys_prompt = self._build_system_prompt(role, context)

        try:
            client = self._client(api_key, base_url)
            resp = await client.chat.completions.create(
                model=settings.GROQ_MODEL,
                messages=[
                    {"role": "system", "content": sys_prompt},
                    {"role": "user", "content": message},
                ],
                temperature=0.2,
            )
            return resp.choices[0].message.content or ERROR_MESSAGE
        except Exception:
            logger.exception("AI chat request failed for role %s", role)
            return ERROR_MESSAGE

    async def stream_response(
        self,
        message: str,
        role: str,
        context: Optional[Dict[str, Any]] = None,
        api_key: Optional[str] = None,
        base_url: Optional[str] = None,
    ) -> AsyncGenerator[str, None]:
        """Server-Sent Events (SSE) token streamer. The key comes from the admin page, passed in by the caller."""
        if not api_key:
            yield f"data: {json.dumps({'error': NOT_SET_MESSAGE})}\n\n"
            yield "data: [DONE]\n\n"
            return

        sys_prompt = self._build_system_prompt(role, context)

        try:
            client = self._client(api_key, base_url)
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
                if not chunk.choices:
                    continue
                content = chunk.choices[0].delta.content
                if content:
                    yield f"data: {json.dumps({'token': content})}\n\n"
        except Exception:
            logger.exception("AI chat stream failed for role %s", role)
            yield f"data: {json.dumps({'error': ERROR_MESSAGE})}\n\n"

        yield "data: [DONE]\n\n"


agent_service = AgentService()